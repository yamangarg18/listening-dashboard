"""
Read-only check of how the current analysis prompt rates recent articles.

Re-analyzes the most recently discovered Main KB articles with the current
prompt and compares the share rated High with the ratings already stored.
Changes nothing in Notion and sends no email.

    python check_signal_rate.py [N]     (default N = 100)
"""

import sys
from collections import Counter

from config import TOPIC, get_database_id
from notion_client import parse_page_properties, query_database
from openai_client import analyze_articles_batched
from parallel_client import clean_title


def main(n: int) -> None:
    pages = [parse_page_properties(p) for p in query_database(get_database_id("main_kb"))]
    pages.sort(key=lambda p: p.get("Discovered Date") or p.get("created_time") or "", reverse=True)
    sample = pages[:n]
    articles = [
        {
            "title": p.get("Title", ""),
            "url": p.get("URL", ""),
            "publish_date": p.get("Published Date"),
            "source_name": p.get("Source Name", ""),
            "excerpt_text": p.get("Raw Summary", "") or p.get("One-Line Summary", ""),
        }
        for p in sample
    ]
    analyses = analyze_articles_batched(articles, TOPIC)
    pairs = [(p, a) for p, a in zip(sample, analyses) if a]

    old = Counter(p.get("Signal Level") for p, _ in pairs)
    new = Counter(a.get("signal_level") for _, a in pairs)
    total = len(pairs)
    print(f"\nArticles re-rated: {total} (most recent by Discovered Date)")
    for level in ("High", "Medium", "Low"):
        print(f"  {level:<7} stored: {old.get(level, 0):>4} ({old.get(level, 0) / max(total, 1):.0%})   "
              f"new prompt: {new.get(level, 0):>4} ({new.get(level, 0) / max(total, 1):.0%})")
    downgraded = [(p, a) for p, a in pairs if a.get("signal_downgraded")]
    print(f"\nDowngraded from High by the code check: {len(downgraded)}")
    for p, a in downgraded:
        print(f"  - {clean_title(p.get('Title'))[:90]}  [{a.get('article_type')}, {a.get('high_criterion')}]")
    print("\nStill High:")
    for p, a in pairs:
        if a.get("signal_level") == "High":
            print(f"  - {clean_title(p.get('Title'))[:90]}  [{a.get('article_type')}, {a.get('high_criterion')}]")
    print("\nNothing in Notion was changed.")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 100)
