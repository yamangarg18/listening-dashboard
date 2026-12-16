"""
One-time cleanup of article titles that contain line breaks, tabs or
repeated spaces (some sites wrap headlines in blank lines; the pipeline
used to store them as found). New titles are cleaned at ingestion.

    python clean_titles.py            dry run: count and show examples
    python clean_titles.py --apply    rewrite the affected titles

Covers the Main KB and the Ingestion Queue. Only the title changes.
"""

import sys
import time

from config import get_database_id
from logger import setup_logger
from notion_client import _format_rich_text, parse_page_properties, query_database, update_page
from parallel_client import clean_title

logger = setup_logger("clean_titles")


def main(apply: bool) -> None:
    for name in ("main_kb", "ingestion_queue"):
        pages = [parse_page_properties(p) for p in query_database(get_database_id(name))]
        todo = [(p["id"], p.get("Title") or "", clean_title(p.get("Title"))) for p in pages]
        todo = [(pid, old, new) for pid, old, new in todo if new and new != old]
        print(f"\n{name}: {len(todo)} of {len(pages)} titles need cleaning")
        for _, old, new in todo[:5]:
            print(f"  {old[:70]!r}\n    -> {new[:70]!r}")
        if not apply:
            continue
        failed = 0
        for pid, _, new in todo:
            try:
                update_page(pid, {"Title": {"title": _format_rich_text(new)}})
            except Exception as e:
                failed += 1
                logger.error(f"{pid}: {e}")
            time.sleep(0.34)
        print(f"{name}: cleaned {len(todo) - failed}, failed {failed}")
    if not apply:
        print("\nDry run: nothing changed. Re-run with --apply to rewrite these titles.")


if __name__ == "__main__":
    main("--apply" in sys.argv)
