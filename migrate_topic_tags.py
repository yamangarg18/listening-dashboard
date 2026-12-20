"""
One-time migration of Main KB "Topic Tags" to the fixed vocabulary in
topic_tags.py.

Why: Topic Tags had 2,660 free-text options (~304 KB), which pushed the
Main KB schema past Notion's size limit, so any page adding a new option
was rejected. Notion will not accept a new 72-option property while the
schema is over the limit, so the old property must be deleted first; the
plan step therefore backs up every page's tags before anything changes.

Usage (inside the pipeline container, with the scheduler stopped):

    python migrate_topic_tags.py plan
        Reads every Main KB page. Changes nothing in Notion. Writes:
          logs/topic_tags_backup.json   page id -> old tags (the backup)
          logs/topic_tag_mapping.json   old tag -> approved tags
          logs/topic_tag_mapping.csv    the same, with usage counts, to review

    python migrate_topic_tags.py retag
        Re-tags every page from its content (title, one-line summary, why
        it matters, key entities) with the model, choosing 1-5 approved
        tags. Changes nothing in Notion. Writes logs/topic_tags_retag.json
        and resumes from it if interrupted. Old tags often carried no
        topic (Robotics, Physical AI, Funding...), so mapping them alone
        left 29% of pages untagged and regions sparse.

    python migrate_topic_tags.py apply --confirm
        Deletes the old Topic Tags property, creates it again with only
        the approved tags, then writes each page's tags: the re-tagged ones
        where available, else the mapped old tags from the backup. Safe to re-run: pages already written are skipped
        (logs/topic_tags_progress.txt).
"""

import csv
import json
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

import httpx

from config import get_database_id
from logger import setup_logger
from notion_client import (
    get_database_property_types,
    parse_page_properties,
    query_database,
    update_database,
    update_page,
)
from topic_tags import TOPIC_TAGS, clean_topic_tags, map_by_rules

logger = setup_logger("migrate_topic_tags")

PROPERTY = "Topic Tags"
OUT_DIR = "logs"
BACKUP_FILE = os.path.join(OUT_DIR, "topic_tags_backup.json")
MAPPING_FILE = os.path.join(OUT_DIR, "topic_tag_mapping.json")
MAPPING_CSV = os.path.join(OUT_DIR, "topic_tag_mapping.csv")
PROGRESS_FILE = os.path.join(OUT_DIR, "topic_tags_progress.txt")
RETAG_FILE = os.path.join(OUT_DIR, "topic_tags_retag.json")
MODEL_BATCH_SIZE = 100
RETAG_BATCH_SIZE = 25
RETAG_WORKERS = 4


def _map_with_model(tags: List[str]) -> Dict[str, List[str]]:
    """Ask the model to map tags the rules did not cover. Unmatched -> []."""
    from openai_client import client

    schema = {
        "type": "object",
        "properties": {
            "mappings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "old_tag": {"type": "string"},
                        "new_tags": {"type": "array", "items": {"type": "string", "enum": TOPIC_TAGS}},
                    },
                    "required": ["old_tag", "new_tags"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["mappings"],
        "additionalProperties": False,
    }
    system = (
        "You map free-text topic tags from a Physical AI / robotics news knowledge base onto a fixed "
        "list of approved tags. For each old tag return 0 to 3 approved tags that mean the same thing "
        "or are a clear parent topic. Return an empty list when nothing fits or the tag is too generic "
        "to be useful (for example 'AI', 'Robotics', 'Physical AI', 'Funding', 'Research', 'Policy'). "
        "Never invent tags. Return every old tag exactly as given.\n\nApproved tags: " + "; ".join(TOPIC_TAGS)
    )
    result: Dict[str, List[str]] = {}
    for start in range(0, len(tags), MODEL_BATCH_SIZE):
        batch = tags[start:start + MODEL_BATCH_SIZE]
        logger.info(f"Model mapping batch {start // MODEL_BATCH_SIZE + 1}/{(len(tags) - 1) // MODEL_BATCH_SIZE + 1}")
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": "Old tags:\n" + "\n".join(batch)},
            ],
            response_format={"type": "json_schema", "json_schema": {"name": "tag_mapping", "strict": True, "schema": schema}},
            temperature=0,
            max_tokens=8000,
        )
        content = response.choices[0].message.content or "{}"
        returned = {m["old_tag"]: clean_topic_tags(m["new_tags"], limit=3) for m in json.loads(content).get("mappings", [])}
        for tag in batch:
            result[tag] = returned.get(tag, [])
        time.sleep(1)
    return result


def plan() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    db = get_database_id("main_kb")
    pages = [parse_page_properties(p) for p in query_database(db)]

    backup = {}
    counts: Counter = Counter()
    for page in pages:
        tags = page.get(PROPERTY) or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        backup[page["id"]] = tags
        counts.update(tags)

    with open(BACKUP_FILE, "w") as f:
        json.dump(backup, f, ensure_ascii=False, indent=1)

    mapping: Dict[str, List[str]] = {}
    unmapped = []
    for tag in counts:
        mapped = map_by_rules(tag)
        mapping[tag] = mapped
        if not mapped and tag.strip().lower() not in _dropped():
            unmapped.append(tag)
    by_rules = sum(1 for t in counts if mapping[t])

    model_map = _map_with_model(sorted(unmapped)) if unmapped else {}
    mapping.update(model_map)
    by_model = sum(1 for t in model_map if model_map[t])

    with open(MAPPING_FILE, "w") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=1, sort_keys=True)
    with open(MAPPING_CSV, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["uses", "old_tag", "new_tags"])
        for tag, n in counts.most_common():
            w.writerow([n, tag, "; ".join(mapping[tag]) or "(dropped)"])

    new_counts: Counter = Counter()
    empty_pages = 0
    for tags in backup.values():
        new = _new_tags_for(tags, mapping)
        new_counts.update(new)
        empty_pages += not new

    print(f"\nPages: {len(pages)}   old distinct tags: {len(counts)}")
    print(f"Mapped by rules: {by_rules}   by model: {by_model}   dropped/unmatched: {len(counts) - by_rules - by_model}")
    print(f"Pages that would have no tag after migration: {empty_pages}")
    print("\nTop 40 old tags and where they go:")
    for tag, n in counts.most_common(40):
        print(f"{n:>6}  {tag}  ->  {', '.join(mapping[tag]) or '(dropped)'}")
    print("\nApproved tags by number of articles after migration:")
    for tag in TOPIC_TAGS:
        print(f"{new_counts.get(tag, 0):>6}  {tag}")
    print(f"\nBackup: {BACKUP_FILE}\nFull mapping to review: {MAPPING_CSV}")
    print("Nothing in Notion was changed.")


def _clip(value, limit: int) -> str:
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    return " ".join(str(value or "").split())[:limit]


def _retag_batch(batch: List[dict]) -> Dict[str, List[str]]:
    """Tag one batch of pages. Results are matched by article number."""
    from openai_client import client

    schema = {
        "type": "object",
        "properties": {
            "articles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "article_number": {"type": "integer"},
                        "tags": {"type": "array", "items": {"type": "string", "enum": TOPIC_TAGS}},
                    },
                    "required": ["article_number", "tags"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["articles"],
        "additionalProperties": False,
    }
    system = (
        "You tag articles in a Physical AI / robotics intelligence knowledge base. For each article "
        "choose 1 to 5 tags from the approved list, most relevant first. Include a region tag whenever "
        "the article is clearly about a specific country or region. Use only approved tags.\n\n"
        "Approved tags: " + "; ".join(TOPIC_TAGS)
    )
    lines = []
    for n, page in enumerate(batch, 1):
        lines.append(
            f"Article {n}:\nTitle: {_clip(page.get('Title'), 200)}\n"
            f"Summary: {_clip(page.get('One-Line Summary'), 300)}\n"
            f"Why it matters: {_clip(page.get('Why It Matters'), 300)}\n"
            f"Entities: {_clip(page.get('Key Entities'), 200)}\n"
            f"Source: {_clip(page.get('Source Name'), 80)}"
        )
    for attempt in range(1, 4):
        try:
            response = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "system", "content": system}, {"role": "user", "content": "\n---\n".join(lines)}],
                response_format={"type": "json_schema", "json_schema": {"name": "article_tags", "strict": True, "schema": schema}},
                temperature=0,
                max_tokens=4000,
            )
            items = json.loads(response.choices[0].message.content or "{}").get("articles", [])
            break
        except Exception as e:
            if attempt == 3:
                logger.error(f"Retag batch failed after 3 attempts: {e}")
                return {}
            time.sleep(5 * attempt)
    by_number = {}
    for item in items:
        num = item.get("article_number")
        if isinstance(num, int) and 1 <= num <= len(batch) and num not in by_number:
            by_number[num] = clean_topic_tags(item.get("tags", []))
    return {batch[n - 1]["id"]: tags for n, tags in by_number.items() if tags}


def retag() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    pages = [parse_page_properties(p) for p in query_database(get_database_id("main_kb"))]
    results: Dict[str, List[str]] = {}
    if os.path.exists(RETAG_FILE):
        with open(RETAG_FILE) as f:
            results = json.load(f)
    todo = [p for p in pages if p["id"] not in results]
    batches = [todo[i:i + RETAG_BATCH_SIZE] for i in range(0, len(todo), RETAG_BATCH_SIZE)]
    logger.info(f"Re-tagging {len(todo)} pages in {len(batches)} batches ({len(results)} already done)")

    lock = threading.Lock()
    finished = [0]

    def run(batch):
        tagged = _retag_batch(batch)
        with lock:
            results.update(tagged)
            finished[0] += 1
            if finished[0] % 20 == 0 or finished[0] == len(batches):
                with open(RETAG_FILE, "w") as f:
                    json.dump(results, f, ensure_ascii=False)
                logger.info(f"Batches done: {finished[0]}/{len(batches)}")

    with ThreadPoolExecutor(max_workers=RETAG_WORKERS) as pool:
        list(pool.map(run, batches))
    with open(RETAG_FILE, "w") as f:
        json.dump(results, f, ensure_ascii=False)

    counts: Counter = Counter(t for tags in results.values() for t in tags)
    missing = [p for p in pages if not results.get(p["id"])]
    print(f"\nPages: {len(pages)}   re-tagged: {len(pages) - len(missing)}   without tags: {len(missing)}")
    if missing:
        print("Pages without tags keep their mapped old tags on apply (or stay empty). Re-run 'retag' to retry them.")
    print("\nApproved tags by number of articles:")
    for tag in TOPIC_TAGS:
        print(f"{counts.get(tag, 0):>6}  {tag}")
    print("\nSample of 15 re-tagged articles:")
    for page in pages[:: max(1, len(pages) // 15)][:15]:
        print(f"  {_clip(page.get('Title'), 70)}\n      -> {', '.join(results.get(page['id'], [])) or '(none)'}")
    print(f"\nSaved: {RETAG_FILE}. Nothing in Notion was changed.")


def _dropped():
    from topic_tags import DROPPED_TAGS
    return DROPPED_TAGS


def _new_tags_for(old_tags: List[str], mapping: Dict[str, List[str]]) -> List[str]:
    combined: List[str] = []
    for tag in old_tags:
        combined.extend(mapping.get(tag, []))
    return clean_topic_tags(combined)


def _with_retry(fn, *args, attempts: int = 5):
    for attempt in range(1, attempts + 1):
        try:
            return fn(*args)
        except (httpx.HTTPStatusError, httpx.TransportError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            retryable = status is None or status == 429 or status >= 500
            if not retryable or attempt == attempts:
                raise
            time.sleep(2 ** attempt)


def apply() -> None:
    for path in (BACKUP_FILE, MAPPING_FILE):
        if not os.path.exists(path):
            sys.exit(f"{path} is missing. Run 'plan' first.")
    with open(BACKUP_FILE) as f:
        backup: Dict[str, List[str]] = json.load(f)
    with open(MAPPING_FILE) as f:
        mapping: Dict[str, List[str]] = json.load(f)

    db = get_database_id("main_kb")
    done = set()
    if os.path.exists(PROGRESS_FILE):
        with open(PROGRESS_FILE) as f:
            done = {line.strip() for line in f if line.strip()}

    if not done:
        types = get_database_property_types(db)
        if PROPERTY in types:
            logger.info(f"Deleting old '{PROPERTY}' property (backup: {BACKUP_FILE})")
            _with_retry(update_database, db, {PROPERTY: None})
        logger.info(f"Creating '{PROPERTY}' with {len(TOPIC_TAGS)} approved options")
        _with_retry(update_database, db, {PROPERTY: {"multi_select": {"options": [{"name": t} for t in TOPIC_TAGS]}}})

    retagged: Dict[str, List[str]] = {}
    if os.path.exists(RETAG_FILE):
        with open(RETAG_FILE) as f:
            retagged = json.load(f)
    logger.info(f"Using re-tagged tags for {sum(1 for p in backup if retagged.get(p))} pages, mapped old tags for the rest")

    todo = [
        (pid, clean_topic_tags(retagged.get(pid) or []) or _new_tags_for(tags, mapping))
        for pid, tags in backup.items()
        if pid not in done
    ]
    todo = [(pid, tags) for pid, tags in todo if tags]
    logger.info(f"Writing tags to {len(todo)} pages ({len(done)} already done)")

    failed = 0
    with open(PROGRESS_FILE, "a") as progress:
        for i, (pid, tags) in enumerate(todo, 1):
            try:
                _with_retry(update_page, pid, {PROPERTY: {"multi_select": [{"name": t} for t in tags]}})
                progress.write(pid + "\n")
                progress.flush()
            except Exception as e:
                failed += 1
                logger.error(f"Page {pid} failed: {e}")
            time.sleep(0.34)
            if i % 250 == 0:
                logger.info(f"Progress: {i}/{len(todo)} pages, {failed} failed")

    logger.info(f"Done: {len(todo) - failed} pages written, {failed} failed. Re-run 'apply --confirm' to retry failures.")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "plan":
        plan()
    elif command == "retag":
        retag()
    elif command == "apply" and "--confirm" in sys.argv:
        apply()
    elif command == "apply":
        sys.exit("apply deletes and recreates the Topic Tags property. Re-run with --confirm after reviewing the plan.")
    else:
        sys.exit(__doc__)
