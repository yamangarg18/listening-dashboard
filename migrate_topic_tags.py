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

    python migrate_topic_tags.py apply --confirm
        Deletes the old Topic Tags property, creates it again with only
        the approved tags, then writes each page's mapped tags from the
        backup. Safe to re-run: pages already written are skipped
        (logs/topic_tags_progress.txt).
"""

import csv
import json
import os
import sys
import time
from collections import Counter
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
MODEL_BATCH_SIZE = 100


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

    todo = [(pid, _new_tags_for(tags, mapping)) for pid, tags in backup.items() if pid not in done]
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
    elif command == "apply" and "--confirm" in sys.argv:
        apply()
    elif command == "apply":
        sys.exit("apply deletes and recreates the Topic Tags property. Re-run with --confirm after reviewing the plan.")
    else:
        sys.exit(__doc__)
