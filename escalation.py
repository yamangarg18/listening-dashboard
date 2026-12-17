"""
Email escalation on high-signal detection.
Sends immediate email alert when Stage 2 detects major events.
Implemented in Chunk 12.
"""

import difflib
import re
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from config import SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, ESCALATION_TO_EMAIL, TOPIC
from logger import setup_logger

logger = setup_logger("escalation")


def _build_email_body(entry: dict, topic: str) -> str:
    """Format the email body from entry data."""
    return f"""---
HIGH SIGNAL ALERT — {topic}
---

Title: {entry.get('title', 'Unknown')}
Category: {entry.get('category', 'Unknown')}
Signal Level: {entry.get('signal_level', 'Unknown')}
Confidence: {entry.get('confidence_score', 'N/A')}

Summary:
{entry.get('one_line_summary', 'No summary available.')}

Why It Matters:
{entry.get('why_it_matters', 'No assessment available.')}

Source: {entry.get('source_name', 'Unknown')}
Published: {entry.get('publish_date', 'Unknown')}
URL: {entry.get('url', 'No URL')}

---
Listening Pipeline — Automated Alert
"""


def send_plain_email(subject: str, body: str) -> bool:
    """
    Send a plain-text email to ESCALATION_TO_EMAIL. Never raises:
    email failures are logged and returned as False.
    """
    if not all([SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, ESCALATION_TO_EMAIL]):
        logger.warning(
            "SMTP not fully configured — skipping email. "
            "Set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, ESCALATION_TO_EMAIL in .env"
        )
        return False

    msg = MIMEMultipart()
    msg["From"] = str(SMTP_USER)
    msg["To"] = str(ESCALATION_TO_EMAIL)
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    try:
        with smtplib.SMTP(str(SMTP_HOST), int(SMTP_PORT), timeout=30) as server:  # type: ignore[arg-type]
            server.starttls()
            server.login(str(SMTP_USER), str(SMTP_PASSWORD))
            server.send_message(msg)
        return True
    except Exception as e:
        logger.error(f"Failed to send email '{subject[:60]}': {e}")
        return False


def send_escalation_email(entry: dict) -> bool:
    """
    Send an email alert for a high-signal entry.

    Args:
        entry: Dict with entry details. Expected keys:
            - "title": str
            - "one_line_summary": str
            - "why_it_matters": str
            - "url": str
            - "category": str
            - "signal_level": str
            - "confidence_score": float
            - "source_name": str (optional)
            - "publish_date": str (optional)

    Returns:
        True if email was sent successfully, False if it failed.
        Does NOT raise exceptions — failures are logged and returned
        as False. Email failures should never crash the pipeline.
    """
    title = " ".join(str(entry.get("title") or "Unknown").split())
    subject = f"🔴 HIGH SIGNAL: {title[:80]}"
    if send_plain_email(subject, _build_email_body(entry, TOPIC)):
        logger.info(f"Escalation email sent: {entry.get('title', 'Unknown')[:50]}")
        return True
    return False


# Entities too broad to show that two articles cover the same story.
GENERIC_ENTITIES = {
    "ai", "artificial intelligence", "physical ai", "embodied ai", "robotics", "robots", "robot",
    "humanoid robots", "humanoids", "autonomous vehicles", "drones", "government", "startups",
    "us", "usa", "united states", "america", "china", "india", "japan", "south korea", "korea",
    "taiwan", "singapore", "europe", "eu", "european union", "uk", "united kingdom", "germany",
    "france", "uae", "middle east", "global",
}
SAME_STORY_TITLE_SIMILARITY = 0.75


def _entity_key(name: str) -> str:
    key = re.sub(r"[^a-z0-9 ]", " ", str(name).lower())
    key = re.sub(r"\b(inc|ltd|llc|corp|corporation|co|plc|gmbh|ag|sa)\b", " ", key)
    return " ".join(key.split())


def _specific_entities(entry: dict) -> set:
    names = entry.get("key_entities") or []
    if isinstance(names, str):
        names = names.split(",")
    keys = {_entity_key(n) for n in names}
    return {k for k in keys if k and k not in GENERIC_ENTITIES}


def _same_story(a: dict, b: dict) -> bool:
    """
    Same category and a shared specific entity, or titles at least 75% similar.
    (Two different China export-control stories scored 61%, two copies of
    one Path Robotics story 88%.)
    """
    if a.get("category") == b.get("category") and _specific_entities(a) & _specific_entities(b):
        return True
    ta, tb = str(a.get("title", "")).lower(), str(b.get("title", "")).lower()
    return bool(ta and tb) and difflib.SequenceMatcher(None, ta, tb).ratio() >= SAME_STORY_TITLE_SIMILARITY


def group_same_story(entries: list) -> list:
    """
    Group alerts that report the same story (e.g. one launch covered by
    three sites). Returns lists of entries, the highest-confidence first.
    Grouping is transitive: if A matches B and B matches C, all three go
    together.
    """
    parent = list(range(len(entries)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            if _same_story(entries[i], entries[j]):
                parent[find(i)] = find(j)

    groups: dict = {}
    for i, entry in enumerate(entries):
        groups.setdefault(find(i), []).append(entry)
    ordered = [sorted(g, key=lambda e: -(e.get("confidence_score") or 0)) for g in groups.values()]
    return sorted(ordered, key=lambda g: entries.index(g[0]))


def _send_group_email(group: list) -> bool:
    primary, others = group[0], group[1:]
    title = " ".join(str(primary.get("title") or "Unknown").split())
    subject = f"🔴 HIGH SIGNAL: {title[:80]}"
    body = _build_email_body(primary, TOPIC)
    if others:
        subject += f" (+{len(others)} more source{'s' if len(others) > 1 else ''})"
        lines = [f"- {' '.join(str(e.get('title', '')).split())[:120]} — {e.get('source_name', '')}\n  {e.get('url', '')}" for e in others]
        body += "\nAlso reported by:\n" + "\n".join(lines) + "\n"
    if send_plain_email(subject, body):
        logger.info(f"Escalation email sent: {title[:50]}" + (f" (+{len(others)} sources)" if others else ""))
        return True
    return False


def check_and_escalate(entries_with_analyses: list) -> int:
    """
    Send one email per High-signal story. Articles in the same batch that
    report the same story are grouped into a single email listing every
    source.

    Returns:
        Number of escalation emails sent successfully.
    """
    high_signal = [e for e in entries_with_analyses if e.get("signal_level") == "High"]
    groups = group_same_story(high_signal)
    logger.info(f"Found {len(high_signal)} high-signal entries in {len(groups)} stories")

    sent = sum(1 for group in groups if _send_group_email(group))
    logger.info(f"Sent {sent} escalation emails")
    return sent


if __name__ == "__main__":
    from config import SMTP_HOST, SMTP_USER, SMTP_PASSWORD, ESCALATION_TO_EMAIL

    missing = []
    if not SMTP_HOST:
        missing.append("SMTP_HOST")
    if not SMTP_USER:
        missing.append("SMTP_USER")
    if not SMTP_PASSWORD:
        missing.append("SMTP_PASSWORD")
    if not ESCALATION_TO_EMAIL:
        missing.append("ESCALATION_TO_EMAIL")

    if missing:
        print(f"Missing SMTP config: {missing}")
        print("Set these in .env to test email sending.")
        print("\nTesting email body building only...\n")

    print("Test 1: Build email body...")
    test_entry = {
        "title": "TEST: Physical AI Startup Raises $50M Series B",
        "one_line_summary": "A stealth Physical AI startup raised $50M in Series B funding.",
        "why_it_matters": "Signals growing investor confidence in Physical AI commercialization.",
        "url": "https://techcrunch.com/physical-ai-series-b",
        "category": "Funding",
        "signal_level": "High",
        "confidence_score": 0.92,
        "source_name": "techcrunch.com",
        "publish_date": "2026-04-02",
    }

    body = _build_email_body(test_entry, "Physical AI")
    print(body)
    print("\n  Email body: PASSED")

    print("\nTest 2: check_and_escalate filtering...")
    mixed_entries = [
        {**test_entry, "signal_level": "High"},
        {**test_entry, "title": "Minor Update", "signal_level": "Low"},
        {**test_entry, "title": "Medium News", "signal_level": "Medium"},
        {**test_entry, "title": "Another High Signal", "signal_level": "High"},
    ]

    if not missing:
        print("  Sending test emails (2 high-signal entries)...")
        count = check_and_escalate(mixed_entries)
        print(f"  Emails sent: {count}")
        print(f"  Expected: 2 (only High signal entries)")
        print(f"  Check your inbox at {ESCALATION_TO_EMAIL}!")
    else:
        high_count = sum(1 for e in mixed_entries if e.get("signal_level") == "High")
        print(f"  Would send {high_count} emails (SMTP not configured for actual send)")

    print("\nAll escalation tests completed!")
