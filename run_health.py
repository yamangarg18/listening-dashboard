"""
Run status and failure alerts.

The pipeline once ran out of OpenAI credits and failed every cycle for 8
days without anyone noticing, and later printed "SUCCESS" while 75% of
articles failed to save. This module turns a run summary into an honest
status and emails the escalation address when scheduled runs go wrong.

Statuses:
  success  everything processed
  partial  some articles failed (errors listed in the summary)
  failed   a stage crashed, or there was work and nothing was saved

Alerts (scheduled runs only, see scheduler.py):
  - "failed" always alerts; "partial" alerts only when failures are
    significant (PARTIAL_ALERT_MIN_ERRORS and PARTIAL_ALERT_MIN_SHARE).
  - While a problem continues, at most one alert per REPEAT_ALERT_HOURS.
  - The first good run afterwards sends one "recovered" email.
  State is kept under "alert_state" in state.json.
"""

from datetime import datetime, timedelta, timezone
from typing import List, Tuple

from config import load_state, save_state
from logger import setup_logger

logger = setup_logger("run_health")

PARTIAL_ALERT_MIN_ERRORS = 3
PARTIAL_ALERT_MIN_SHARE = 0.10
REPEAT_ALERT_HOURS = 6

SUCCESS, PARTIAL, FAILED = "success", "partial", "failed"


def classify_cycle(summary: dict) -> Tuple[str, List[str]]:
    """Return (status, problems) for a run_search_cycle() summary."""
    if summary.get("error"):
        return FAILED, [str(summary["error"])]
    rec = summary.get("reconciliation") or {}
    errors = [str(e) for e in rec.get("errors") or []]
    queued = rec.get("queue_entries", 0) or 0
    saved = (rec.get("new_entries", 0) or 0) + (rec.get("updated_entries", 0) or 0)
    if queued and not saved:
        return FAILED, [f"{queued} queued articles, none saved"] + errors
    if errors:
        return PARTIAL, errors
    return SUCCESS, []


def classify_brief(summary: dict) -> Tuple[str, List[str]]:
    """Return (status, problems) for a run_daily_brief() summary."""
    errors = [str(e) for e in summary.get("errors") or []]
    if not summary.get("brief_generated"):
        return FAILED, errors or ["Brief was not generated"]
    if errors:
        return PARTIAL, errors
    return SUCCESS, []


def is_significant(status: str, problems: List[str], workload: int) -> bool:
    """Whether a status deserves an alert email."""
    if status == FAILED:
        return True
    if status == PARTIAL:
        return len(problems) >= PARTIAL_ALERT_MIN_ERRORS and len(problems) >= PARTIAL_ALERT_MIN_SHARE * max(workload, 1)
    return False


def _format_problems(problems: List[str], limit: int = 8) -> str:
    lines = [f"- {p[:300]}" for p in problems[:limit]]
    if len(problems) > limit:
        lines.append(f"- ... and {len(problems) - limit} more")
    return "\n".join(lines)


def report_run(run_name: str, status: str, problems: List[str], workload: int = 0, now: datetime = None) -> str:
    """
    Decide whether to email about a scheduled run, send it, and update
    alert state. Returns "alerted", "recovered", "suppressed" or "none".
    Never raises: alerting must not break the scheduler.
    """
    try:
        from escalation import send_plain_email

        now = now or datetime.now(timezone.utc)
        state = load_state()
        alert = state.get("alert_state") or {}
        significant = is_significant(status, problems, workload)

        if significant:
            last = alert.get("last_sent")
            recent = last and now - datetime.fromisoformat(last) < timedelta(hours=REPEAT_ALERT_HOURS)
            alert.update({"active": True, "since": alert.get("since") or now.isoformat()})
            if recent:
                state["alert_state"] = alert
                save_state(state)
                logger.warning(f"{run_name} {status}; alert suppressed (one already sent in the last {REPEAT_ALERT_HOURS}h)")
                return "suppressed"
            label = "FAILED" if status == FAILED else "PARTLY FAILED"
            body = (
                f"{run_name} {label} at {now.astimezone(timezone(timedelta(hours=5, minutes=30))):%Y-%m-%d %H:%M} IST.\n\n"
                f"Problems ({len(problems)}):\n{_format_problems(problems)}\n\n"
                f"Failing articles stay in the Ingestion Queue and are retried next cycle.\n"
                f"You will get at most one alert every {REPEAT_ALERT_HOURS} hours while this continues, "
                f"and one email when it recovers.\n\n---\nListening Pipeline — Run Alert"
            )
            if send_plain_email(f"⚠️ Listening pipeline: {run_name} {label.lower()}", body):
                alert["last_sent"] = now.isoformat()
            state["alert_state"] = alert
            save_state(state)
            return "alerted"

        if status == SUCCESS and alert.get("active"):
            body = (
                f"{run_name} succeeded at {now.astimezone(timezone(timedelta(hours=5, minutes=30))):%Y-%m-%d %H:%M} IST.\n"
                f"Problems had been reported since {alert.get('since', 'unknown')} (UTC).\n\n---\nListening Pipeline — Run Alert"
            )
            send_plain_email(f"✅ Listening pipeline recovered: {run_name}", body)
            state["alert_state"] = {}
            save_state(state)
            return "recovered"
        return "none"
    except Exception as e:
        logger.error(f"Run alert handling failed: {e}")
        return "none"
