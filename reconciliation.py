"""
Stage 2 — Reconciliation.
Reads Ingestion Queue + Main KB → OpenAI → update Notion.
Implemented in Chunk 11.
"""

import time
from datetime import datetime, timezone, timedelta
from typing import List

from notion_client import (
    get_database_property_types,
    query_database,
    parse_page_properties,
    create_page,
    build_page_properties,
    update_page,
    archive_page,
    _format_rich_text,
)
from config import get_database_id, TOPIC
from openai_client import analyze_articles_batched
from parallel_client import _normalize_url, clean_title
from escalation import check_and_escalate
from topic_tags import clean_topic_tags
from entities import EntityIndex, RELATION_PROPERTY, entity_names
from config import load_database_ids
from logger import setup_logger

logger = setup_logger("reconciliation")

IST = timezone(timedelta(hours=5, minutes=30))


def _sanitize_multi_select(values: List[str]) -> List[str]:
    """Remove commas from multi-select option names (Notion doesn't allow commas in select options)."""
    return [v.replace(",", "") for v in values]


# Key Entities and Topic Tags were open-ended Notion multi-selects. Every new
# name became a permanent select option until the Main KB schema hit Notion's
# size limit ("database schema has exceeded the maximum size"), after which
# any page adding a new option was rejected.
# - Key Entities is now a Text property (comma-separated names).
# - Topic Tags stays a multi-select but only takes tags from the fixed list
#   in topic_tags.py, so it never gains new options.
# The pipeline reads each property's type at the start of a run and writes
# to match.
LIST_TEXT_PROPERTIES = ("Key Entities", "Topic Tags")


def _names_to_text(names: List[str]) -> str:
    """
    Join names as comma-separated text, matching how Notion converts a
    multi-select to text ("A,B"). Commas are stripped from each name first
    so the text splits back cleanly. Duplicates are dropped
    case-insensitively, keeping the first spelling.
    """
    return ",".join(_dedupe_names(names))


def _dedupe_names(names: List[str]) -> List[str]:
    seen = set()
    result = []
    for name in _sanitize_multi_select(names):
        name = name.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            result.append(name)
    return result


def _names_from_property(value) -> List[str]:
    """Read a list property back as names, whether stored as text or as tags."""
    if isinstance(value, list):
        return [str(v) for v in value]
    if not value:
        return []
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _list_property_value(names: List[str], prop_type: str, prop_name: str = "") -> dict:
    """Build the Notion value for a list of names in a text or multi-select property."""
    if prop_name == "Topic Tags":
        # Only approved tags, so the multi-select never gains new options.
        names = clean_topic_tags(names)
    if prop_type == "multi_select":
        return {"multi_select": [{"name": n} for n in _dedupe_names(names)]}
    return {"rich_text": _format_rich_text(_names_to_text(names))}


def _infer_source_type(source_name: str) -> str:
    """
    Infer source type from domain name.
    Returns: News, Blog, Academic, Social Media, Forum, Government, or Other
    """
    if not source_name:
        return "Other"

    source_lower = source_name.lower()

    academic = ["arxiv", "ieee", "scholar", "nature", "science", "springer",
                "wiley", "acm", "researchgate", "ssrn", "pubmed", "biorxiv"]
    social = ["linkedin", "twitter", "x.com", "reddit", "facebook", "instagram"]
    forum = ["hackernews", "ycombinator", "stackoverflow", "quora", "slashdot"]
    gov = ["gov", "pib", "niti", "dpiit", "whitehouse", "europa", "congress"]
    blog = ["medium", "substack", "wordpress", "blogger", "ghost", "hashnode"]

    # Check TLD first — "gov", "edu", "org", "mil" domains are government/academic/org, not news
    tld = source_lower.split(".")[-1] if "." in source_lower else ""
    if tld in ("gov", "edu", "mil"):
        return "Government"
    if tld in ("org",):
        return "Academic"

    # Check specific domains (these take priority over keyword matches)
    news = ["reuters", "bloomberg", "techcrunch", "bbc", "cnn", "nytimes",
            "wsj", "ft", "economictimes", "scmp", "politico", "businessinsider",
            "theverge", "wired", "arstechnica", "cnbc", "forbes", "guardian",
            "washingtonpost", "apnews", "aljazeera", "newsroom"]
    for domain in news:
        if domain in source_lower:
            return "News"

    for domain in academic:
        if domain in source_lower:
            return "Academic"
    for domain in social:
        if domain in source_lower:
            return "Social Media"
    for domain in forum:
        if domain in source_lower:
            return "Forum"
    for domain in gov:
        if domain in source_lower:
            return "Government"
    for domain in blog:
        if domain in source_lower:
            return "Blog"

    return "Other"


def run_reconciliation() -> dict:
    """
    Execute Stage 2: process all entries in the Ingestion Queue.

    Returns:
        Dict with reconciliation summary:
        {
            "queue_entries": int,
            "analyzed": int,
            "new_entries": int,
            "updated_entries": int,
            "archived_from_queue": int,
            "errors": list[str],
        }
    """
    iq_id = get_database_id("ingestion_queue")
    main_kb_id = get_database_id("main_kb")

    property_types = get_database_property_types(main_kb_id)
    list_types = {name: property_types.get(name, "rich_text") for name in LIST_TEXT_PROPERTIES}
    logger.info(f"Main KB list property types: {list_types}")

    # Link articles to the Entities database once it exists (set up by
    # migrate_entities.py); until then only the Key Entities text is written.
    entity_index = None
    entities_db_id = load_database_ids().get("entities")
    if entities_db_id and property_types.get(RELATION_PROPERTY) == "relation":
        entity_index = EntityIndex(entities_db_id)

    # Step 1: Read Ingestion Queue
    raw_pages = query_database(iq_id)
    parsed_entries = [parse_page_properties(p) for p in raw_pages]

    if not parsed_entries:
        logger.info("Ingestion Queue is empty — nothing to reconcile")
        return {
            "queue_entries": 0,
            "analyzed": 0,
            "new_entries": 0,
            "updated_entries": 0,
            "archived_from_queue": 0,
            "errors": [],
        }

    logger.info(f"Found {len(parsed_entries)} entries in Ingestion Queue")

    # Step 2: Prepare articles for OpenAI
    articles_for_ai = []
    for entry in parsed_entries:
        articles_for_ai.append({
            "title": entry.get("Title", ""),
            "url": entry.get("URL", ""),
            "publish_date": entry.get("Published Date"),
            "source_name": entry.get("Source Name", ""),
            "excerpt_text": entry.get("Raw Summary", ""),
        })

    # Step 3: Analyze with OpenAI
    analyses = analyze_articles_batched(articles_for_ai, TOPIC)
    analyzed_count = sum(1 for a in analyses if a is not None)
    logger.info(f"OpenAI returned {analyzed_count} analyses for {len(articles_for_ai)} articles")

    # Step 4: Pair analyses with queue entries. analyze_articles_batched
    # returns one slot per article (None where analysis failed), already
    # matched on article number, so position i belongs to entry i.
    paired = []
    for i, entry in enumerate(parsed_entries):
        if i < len(analyses) and analyses[i] is not None:
            paired.append((entry, analyses[i]))
        else:
            logger.warning(f"No analysis for entry {i} ({entry.get('Title', 'unknown')}) — skipping")
            paired.append((entry, None))

    # Step 5: Read Main KB for URL matching
    existing_pages = query_database(main_kb_id)
    existing_parsed = [parse_page_properties(p) for p in existing_pages]

    url_lookup = {}
    for ep in existing_parsed:
        url = ep.get("URL")
        if url:
            url_lookup[_normalize_url(url)] = ep

    logger.info(f"Main KB has {len(url_lookup)} entries for URL matching")

    # Step 6: Process each entry
    successfully_processed_ids = []
    new_entries = 0
    updated_entries = 0
    errors = []

    for entry, analysis in paired:
        entry_id = entry.get("id")
        url = entry.get("URL", "")
        normalized_url = _normalize_url(url) if url else None

        if analysis is None:
            errors.append(f"Entry '{entry.get('Title', 'unknown')}' has no analysis — skipped")
            continue

        try:
            if normalized_url and normalized_url in url_lookup:
                # --- Update existing entry ---
                existing_entry = url_lookup[normalized_url]
                existing_id = existing_entry["id"]

                changes = []
                if existing_entry.get("Signal Level") != analysis.get("signal_level"):
                    changes.append(
                        f"Signal: {existing_entry.get('Signal Level')} → {analysis.get('signal_level')}"
                    )
                if existing_entry.get("Category") != analysis.get("category"):
                    changes.append(
                        f"Category: {existing_entry.get('Category')} → {analysis.get('category')}"
                    )

                old_log = existing_entry.get("Change Log", "") or ""
                timestamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
                new_log_entry = f"[{timestamp}] {'; '.join(changes)}" if changes else ""
                updated_log = f"{old_log}\n{new_log_entry}".strip() if new_log_entry else old_log

                update_props = {
                    "Signal Level": {"select": {"name": analysis.get("signal_level", "Low")}},
                    "Category": {"select": {"name": analysis.get("category", "Other")}},
                    "Confidence Score": {"number": analysis.get("confidence_score", 0.5)},
                    "Half-Life Class": {"select": {"name": analysis.get("half_life_class", "Discourse")}},
                    "Dedup Status": {"select": {"name": "Updated"}},
                    "Last Updated": {"date": {"start": datetime.now(IST).isoformat()}},
                }

                if new_log_entry:
                    update_props["Change Log"] = {
                        "rich_text": [{"type": "text", "text": {"content": updated_log}}]
                    }

                new_names = {
                    "Key Entities": entity_names(analysis.get("key_entities")),
                    "Topic Tags": analysis.get("topic_tags", []),
                }
                for prop_name, names in new_names.items():
                    merged = _names_from_property(existing_entry.get(prop_name)) + names
                    update_props[prop_name] = _list_property_value(merged, list_types[prop_name], prop_name)
                if entity_index:
                    linked = list(existing_entry.get(RELATION_PROPERTY) or [])
                    for pid in entity_index.ids_for(analysis.get("key_entities")):
                        if pid not in linked:
                            linked.append(pid)
                    update_props[RELATION_PROPERTY] = {"relation": [{"id": pid} for pid in linked[:100]]}

                update_page(existing_id, update_props)
                time.sleep(0.35)
                updated_entries += 1
                successfully_processed_ids.append(entry_id)
                logger.info(f"Updated existing entry: {existing_entry.get('Title', 'unknown')[:50]}")
            else:
                # --- Create new entry in Main KB ---
                discovered = entry.get("Discovered Date") or datetime.now(IST).isoformat()
                props = build_page_properties(
                    title=clean_title(entry.get("Title") or analysis.get("title")) or "Untitled",
                    url=url or None,
                    rich_text_fields={
                        "Source Name": entry.get("Source Name", ""),
                        "Raw Summary": entry.get("Raw Summary", ""),
                        "One-Line Summary": analysis.get("one_line_summary", ""),
                        "Why It Matters": analysis.get("why_it_matters", ""),
                    },
                    select_fields={
                        "Source Type": _infer_source_type(entry.get("Source Name", "")),
                        "Signal Level": analysis.get("signal_level", "Low"),
                        "Category": analysis.get("category", "Other"),
                        "Retrieval Method": entry.get("Retrieval Method", ""),
                        "Search Cycle": entry.get("Search Cycle", ""),
                        "Decay Status": "Active",
                        "Half-Life Class": analysis.get("half_life_class", "Discourse"),
                        "Dedup Status": "New",
                    },
                    multi_select_fields={
                        "Framework Mapping": _sanitize_multi_select(analysis.get("framework_mapping", [])),
                    },
                    date_fields={
                        "Published Date": entry.get("Published Date"),
                        "Discovered Date": discovered,
                        "Last Updated": datetime.now(IST).isoformat(),
                    },
                    number_fields={
                        "Confidence Score": analysis.get("confidence_score", 0.5),
                        "Priority Score": 0,
                    },
                    checkbox_fields={
                        "Seen By User": False,
                        "Extract Content": False,
                    },
                )
                props["Key Entities"] = _list_property_value(entity_names(analysis.get("key_entities")), list_types["Key Entities"])
                if entity_index:
                    props[RELATION_PROPERTY] = {"relation": [{"id": pid} for pid in entity_index.ids_for(analysis.get("key_entities"))]}
                props["Topic Tags"] = _list_property_value(analysis.get("topic_tags", []), list_types["Topic Tags"], "Topic Tags")
                create_page(main_kb_id, props)
                time.sleep(0.35)
                new_entries += 1
                successfully_processed_ids.append(entry_id)
                logger.info(f"Created new entry: {entry.get('Title', 'unknown')[:50]}")
        except Exception as e:
            logger.error(f"Failed to process entry '{entry.get('Title', 'unknown')}': {e}")
            errors.append(f"Entry '{entry.get('Title', 'unknown')}': {e}")
            continue

    # Escalation: send emails for high-signal entries
    entries_for_escalation = []
    for queue_entry, analysis in paired:
        if queue_entry.get("id") in successfully_processed_ids and analysis is not None:
            merged = {**analysis}
            merged["title"] = clean_title(queue_entry.get("Title") or analysis.get("title"))
            merged["url"] = queue_entry.get("URL", "")
            merged["source_name"] = queue_entry.get("Source Name", "")
            merged["publish_date"] = queue_entry.get("Published Date")
            entries_for_escalation.append(merged)

    escalation_count = check_and_escalate(entries_for_escalation)
    logger.info(f"Escalation: sent {escalation_count} high-signal alerts")

    # Step 7: Archive processed queue entries
    archived_from_queue = 0
    for entry_id in successfully_processed_ids:
        try:
            archive_page(entry_id)
            time.sleep(0.35)
            archived_from_queue += 1
        except Exception as e:
            logger.error(f"Failed to archive queue entry {entry_id}: {e}")
            errors.append(f"Archive failed for {entry_id}: {e}")

    # Step 8: Log summary and return
    summary = {
        "queue_entries": len(parsed_entries),
        "analyzed": analyzed_count,
        "new_entries": new_entries,
        "updated_entries": updated_entries,
        "archived_from_queue": archived_from_queue,
        "escalations_sent": escalation_count,
        "errors": errors,
    }

    logger.info(
        f"Reconciliation complete: {new_entries} new, {updated_entries} updated, "
        f"{archived_from_queue} archived, {len(errors)} errors"
    )

    return summary


if __name__ == "__main__":
    print("Running Stage 2 Reconciliation manually...")
    print("Make sure Ingestion Queue has entries (run ingestion.py first).\n")

    summary = run_reconciliation()

    print(f"\n{'='*60}")
    print(f"RECONCILIATION SUMMARY")
    print(f"{'='*60}")
    print(f"Queue entries:        {summary['queue_entries']}")
    print(f"Analyzed by OpenAI:   {summary['analyzed']}")
    print(f"New in Main KB:       {summary['new_entries']}")
    print(f"Updated in Main KB:   {summary['updated_entries']}")
    print(f"Archived from queue:  {summary['archived_from_queue']}")
    if summary['errors']:
        print(f"Errors:               {len(summary['errors'])}")
        for e in summary['errors']:
            print(f"  - {e}")
    print(f"{'='*60}")
