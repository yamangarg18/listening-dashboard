"""
One-time backfill of the Entities database from Main KB "Key Entities" text.
Run inside the pipeline container. See entities.py for the design.

    python migrate_entities.py setup
        Creates the "Entities" database under the Listening Dashboard page
        (Name, Type) and the two-way relation Main KB "Entities" <->
        Entities "Articles". Saves its ID as "entities" in
        database_ids.json. Safe to re-run. Adds columns; changes no rows.

    python migrate_entities.py plan [--min-mentions N]
        Reads every article's Key Entities, merges spelling variants,
        drops countries and generic terms, and classifies each entity's
        type with the model. Changes nothing in Notion. Writes
        logs/entities_plan.json and prints counts and the top entities.
        Default N = 1: every entity gets a page, matching how new articles
        are handled. Use N = 2 to skip entities mentioned only once.

    python migrate_entities.py apply --confirm
        Creates the planned entity pages, then links each article to its
        entities. Resumes where it stopped (logs/entities_progress.txt).
"""

import json
import os
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

import httpx

from config import LISTENING_DASHBOARD_PAGE_ID, get_database_id, load_database_ids, save_database_ids
from entities import (
    ALIASES_PROPERTY, BACK_RELATION_PROPERTY, ENTITY_TYPES, NAME_PROPERTY, RELATION_PROPERTY, TYPE_PROPERTY,
    EntityIndex, entity_key, entity_names, is_specific,
)
from logger import setup_logger
from notion_client import get_database_property_types, parse_page_properties, query_database, update_database, update_page

logger = setup_logger("migrate_entities")

OUT_DIR = "logs"
PLAN_FILE = os.path.join(OUT_DIR, "entities_plan.json")
PROGRESS_FILE = os.path.join(OUT_DIR, "entities_progress.txt")
CLASSIFY_BATCH = 120


def setup() -> None:
    ids = load_database_ids()
    if not ids.get("entities"):
        from setup_notion import create_database
        db_id = create_database(LISTENING_DASHBOARD_PAGE_ID, "Entities", {
            NAME_PROPERTY: {"title": {}},
            TYPE_PROPERTY: {"select": {"options": [{"name": t} for t in ENTITY_TYPES]}},
            ALIASES_PROPERTY: {"rich_text": {}},
        })
        ids["entities"] = db_id
        save_database_ids(ids)
        print(f"Created Entities database: {db_id}")
    else:
        print(f"Entities database already set up: {ids['entities']}")
    if get_database_property_types(ids["entities"]).get(ALIASES_PROPERTY) != "rich_text":
        update_database(ids["entities"], {ALIASES_PROPERTY: {"rich_text": {}}})
        print(f"Added '{ALIASES_PROPERTY}' to Entities")

    main_kb = get_database_id("main_kb")
    if get_database_property_types(main_kb).get(RELATION_PROPERTY) != "relation":
        update_database(main_kb, {RELATION_PROPERTY: {"relation": {
            "database_id": ids["entities"],
            "type": "dual_property",
            "dual_property": {"synced_property_name": BACK_RELATION_PROPERTY},
        }}})
        print(f"Added Main KB '{RELATION_PROPERTY}' <-> Entities '{BACK_RELATION_PROPERTY}' relation")
    else:
        print(f"Main KB '{RELATION_PROPERTY}' relation already exists")


def _classify(entities: List[dict]) -> None:
    """Fill entity["type"] using the model, 120 names per call, 4 at a time."""
    from openai_client import client

    schema = {
        "type": "object",
        "properties": {"entities": {"type": "array", "items": {
            "type": "object",
            "properties": {"number": {"type": "integer"}, "type": {"type": "string", "enum": ENTITY_TYPES}},
            "required": ["number", "type"], "additionalProperties": False,
        }}},
        "required": ["entities"], "additionalProperties": False,
    }
    system = ("Classify each named entity from a Physical AI / robotics news knowledge base. "
              "Use the example headline for context. Types: " + "; ".join(ENTITY_TYPES) + ".")

    def run(batch: List[dict]) -> None:
        lines = [f"{n}. {e['name']} (e.g. in: {e['example'][:100]})" for n, e in enumerate(batch, 1)]
        for attempt in range(3):
            try:
                r = client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": "\n".join(lines)}],
                    response_format={"type": "json_schema", "json_schema": {"name": "entity_types", "strict": True, "schema": schema}},
                    temperature=0, max_tokens=6000,
                )
                for item in json.loads(r.choices[0].message.content or "{}").get("entities", []):
                    if 1 <= item.get("number", 0) <= len(batch):
                        batch[item["number"] - 1]["type"] = item["type"]
                return
            except Exception as e:
                logger.warning(f"Classify batch failed (attempt {attempt + 1}): {e}")
                time.sleep(5 * (attempt + 1))

    batches = [entities[i:i + CLASSIFY_BATCH] for i in range(0, len(entities), CLASSIFY_BATCH)]
    logger.info(f"Classifying {len(entities)} entities in {len(batches)} batches")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(run, batches))


def plan(min_mentions: int) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    pages = [parse_page_properties(p) for p in query_database(get_database_id("main_kb"))]

    spellings: Dict[str, Counter] = defaultdict(Counter)
    page_keys: Dict[str, List[str]] = {}
    example: Dict[str, str] = {}
    for page in pages:
        keys = []
        for name in entity_names(page.get("Key Entities")):
            if not is_specific(name):
                continue
            key = entity_key(name)
            spellings[key][name] += 1
            example.setdefault(key, " ".join(str(page.get("Title", "")).split()))
            if key not in keys:
                keys.append(key)
        page_keys[page["id"]] = keys

    # Merge acronyms into their full names ("BIS" -> "Bureau of Industry and
    # Security") when the acronym is itself a listed entity.
    stop = {"of", "and", "for", "the", "on", "in", "de"}
    merge_into: Dict[str, str] = {}
    for key in list(spellings):
        words = [w for w in key.split() if w not in stop]
        if len(words) >= 3:
            acronym = "".join(w[0] for w in words)
            if acronym in spellings and acronym != key and acronym not in merge_into:
                merge_into[acronym] = key
    for short, full in merge_into.items():
        spellings[full].update(spellings.pop(short))
    for pid, keys in page_keys.items():
        mapped = []
        for k in keys:
            k = merge_into.get(k, k)
            if k not in mapped:
                mapped.append(k)
        page_keys[pid] = mapped

    mentions = Counter(k for keys in page_keys.values() for k in keys)
    print(f"\nArticles: {len(pages)}   distinct entities: {len(mentions)}")
    for n in (1, 2, 3, 5, 10):
        print(f"  mentioned in >= {n:>2} articles: {sum(1 for c in mentions.values() if c >= n):>6}")

    chosen = [k for k, c in mentions.items() if c >= min_mentions]
    def display_name(k):
        # Prefer the most common spelling that is not the bare acronym.
        names = [n for n, _ in spellings[k].most_common()]
        full = [n for n in names if entity_key(n) == k]
        return (full or names)[0]

    entities = [{"key": k, "name": display_name(k), "mentions": mentions[k],
                 "aliases": [n for n, _ in spellings[k].most_common(6) if n != display_name(k)],
                 "example": example.get(k, ""), "type": "Other"} for k in chosen]
    entities.sort(key=lambda e: -e["mentions"])
    _classify(entities)

    plan_data = {
        "min_mentions": min_mentions,
        "entities": {e["key"]: {"name": e["name"], "type": e["type"], "mentions": e["mentions"], "aliases": e["aliases"]} for e in entities},
        "pages": {pid: [k for k in keys if mentions[k] >= min_mentions] for pid, keys in page_keys.items()},
    }
    with open(PLAN_FILE, "w") as f:
        json.dump(plan_data, f, ensure_ascii=False)

    linked = sum(1 for keys in plan_data["pages"].values() if keys)
    types = Counter(e["type"] for e in entities)
    print(f"\nPlan (entities mentioned in >= {min_mentions} articles): {len(entities)} entity pages, "
          f"{linked} of {len(pages)} articles get at least one link")
    print("By type: " + ", ".join(f"{t} {types.get(t, 0)}" for t in ENTITY_TYPES))
    print("\nTop 40 entities:")
    for e in entities[:40]:
        print(f"  {e['mentions']:>5}  {e['name']}  [{e['type']}]")
    merged = sorted(((k, s) for k, s in spellings.items() if len(s) > 1 and k in plan_data["entities"]),
                    key=lambda ks: -mentions[ks[0]])[:15]
    if merged:
        print("\nExamples of spellings merged into one entity:")
        for k, s in merged:
            print(f"  {' | '.join(n for n, _ in s.most_common(4))}")
    print(f"\nSaved {PLAN_FILE}. Nothing in Notion was changed.")


def _retry(fn, *args):
    for attempt in range(1, 6):
        try:
            return fn(*args)
        except (httpx.HTTPStatusError, httpx.TransportError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if (status is not None and status != 429 and status < 500) or attempt == 5:
                raise
            time.sleep(2 ** attempt)


def apply() -> None:
    if not os.path.exists(PLAN_FILE):
        sys.exit(f"{PLAN_FILE} is missing. Run 'plan' first.")
    ids = load_database_ids()
    main_kb = get_database_id("main_kb")
    if not ids.get("entities") or get_database_property_types(main_kb).get(RELATION_PROPERTY) != "relation":
        sys.exit("Run 'setup' first.")
    with open(PLAN_FILE) as f:
        plan_data = json.load(f)

    index = EntityIndex(ids["entities"])
    todo = [(k, e) for k, e in plan_data["entities"].items() if k not in index.ids]
    logger.info(f"Creating {len(todo)} entity pages ({len(plan_data['entities']) - len(todo)} already exist)")
    for i, (key, e) in enumerate(todo, 1):
        _retry(index.get_or_create, e["name"], e["type"], e.get("aliases", []))
        if i % 250 == 0:
            logger.info(f"Entity pages: {i}/{len(todo)}")

    done = set()
    if os.path.exists(PROGRESS_FILE):
        with open(PROGRESS_FILE) as f:
            done = {line.strip() for line in f if line.strip()}
    pages = [(pid, keys) for pid, keys in plan_data["pages"].items() if keys and pid not in done]
    logger.info(f"Linking {len(pages)} articles ({len(done)} already done)")
    failed = 0
    with open(PROGRESS_FILE, "a") as progress:
        for i, (pid, keys) in enumerate(pages, 1):
            rel = [{"id": index.ids[k]} for k in keys if k in index.ids][:100]
            try:
                _retry(update_page, pid, {RELATION_PROPERTY: {"relation": rel}})
                progress.write(pid + "\n")
                progress.flush()
            except Exception as e:
                failed += 1
                logger.error(f"Article {pid} failed: {e}")
            time.sleep(0.34)
            if i % 250 == 0:
                logger.info(f"Progress: {i}/{len(pages)} articles, {failed} failed")
    logger.info(f"Done: {len(pages) - failed} articles linked, {failed} failed. Re-run 'apply --confirm' to retry failures.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "setup":
        setup()
    elif cmd == "plan":
        n = int(sys.argv[sys.argv.index("--min-mentions") + 1]) if "--min-mentions" in sys.argv else 1
        plan(n)
    elif cmd == "apply" and "--confirm" in sys.argv:
        apply()
    elif cmd == "apply":
        sys.exit("apply creates entity pages and writes links to every article. Re-run with --confirm after reviewing the plan.")
    else:
        sys.exit(__doc__)
