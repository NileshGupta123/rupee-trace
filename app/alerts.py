"""Alerts for new exceptions, sent to Telegram and/or ntfy.sh.

Finance should not have to open the dashboard to learn that something is wrong.
After every reconciliation run, if the run found exceptions that were not there
before, a short message goes out through every configured channel: a Telegram
chat (Bot API) and/or an ntfy.sh topic (a plain HTTP POST, no account needed).

Rules:
- An alert is only sent when something is new. Running the same checks again
  on the same data sends nothing.
- The first run for a month sends one summary, not one message per exception.
- A channel problem never breaks reconciliation. The result is reported as a
  status string and the run carries on.
- The bot token and the ntfy topic are secrets. It is read from the environment and never logged
  or returned.
"""

from __future__ import annotations

import logging
import os
from typing import Iterable, Optional

import httpx

from app.config import settings
from app.reconcile import PRIORITY_RANK, Issue, rs

# httpx logs full request URLs at INFO level, and the Telegram URL contains the token.
logging.getLogger("httpx").setLevel(logging.WARNING)

TELEGRAM_TIMEOUT_SECONDS = 8
TOP_ITEMS_IN_MESSAGE = 5
MAX_MESSAGE_CHARS = 3500  # Telegram allows 4096


def telegram_configured() -> bool:
    """True when both the bot token and the chat id are set."""
    return bool(settings.telegram_bot_token and settings.telegram_chat_id)


def ntfy_configured() -> bool:
    """True when an ntfy topic is set."""
    return bool(settings.ntfy_topic)


def alerts_configured() -> bool:
    """True when at least one alert channel is set up."""
    return telegram_configured() or ntfy_configured()


def send_telegram(text: str) -> str:
    """Send one plain text message. Returns 'sent', 'not_configured' or 'failed: <reason>'."""
    if not telegram_configured():
        return "not_configured"
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    try:
        response = httpx.post(
            url,
            json={
                "chat_id": settings.telegram_chat_id,
                "text": text[:MAX_MESSAGE_CHARS],
                "disable_web_page_preview": True,
            },
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as error:
        # Only the error type is reported: the message of an httpx error can contain the URL.
        return f"failed: {type(error).__name__}"
    if response.status_code != 200:
        return f"failed: HTTP {response.status_code}"
    return "sent"


def send_ntfy(text: str) -> str:
    """Send one message to the ntfy topic. Returns 'sent', 'not_configured' or 'failed: <reason>'."""
    if not ntfy_configured():
        return "not_configured"
    url = f"{settings.ntfy_server}/{settings.ntfy_topic}"
    try:
        response = httpx.post(
            url,
            content=text[:MAX_MESSAGE_CHARS].encode("utf-8"),
            headers={"Title": "RupeeTrace alert", "Priority": "high"},
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as error:
        return f"failed: {type(error).__name__}"
    if response.status_code != 200:
        return f"failed: HTTP {response.status_code}"
    return "sent"


def send_alert(text: str) -> str:
    """Send through every configured channel. 'sent' if at least one delivered."""
    results = []
    if telegram_configured():
        results.append(send_telegram(text))
    if ntfy_configured():
        results.append(send_ntfy(text))
    if not results:
        return "not_configured"
    if "sent" in results:
        return "sent"
    return results[0]


def _top_lines(issues: Iterable[Issue]) -> list[str]:
    ranked = sorted(
        issues, key=lambda i: (PRIORITY_RANK.get(i.priority, 9), -i.amount_paise, i.issue_type)
    )
    lines = []
    for number, issue in enumerate(ranked[:TOP_ITEMS_IN_MESSAGE], start=1):
        where = issue.order_id or issue.payment_id or "-"
        lines.append(f"{number}. {issue.issue_type} {rs(issue.amount_paise)} ({where})")
    return lines


def build_alert(
    period: str, new_issues: list[Issue], total_issues: int, first_run: bool, balanced: bool
) -> str:
    """Compose the message text."""
    high = [i for i in new_issues if i.priority == "HIGH"]
    money = sum(i.amount_paise for i in new_issues)
    if first_run:
        headline = f"First check of {period} found {len(new_issues)} exceptions worth {rs(money)}"
        headline += f" ({len(high)} high priority)."
    else:
        headline = (
            f"{len(new_issues)} new exceptions in {period} worth {rs(money)} "
            f"({len(high)} high priority). {total_issues} open in total."
        )
    lines = ["RupeeTrace alert", headline, "Biggest:"]
    lines += _top_lines(high or new_issues)
    lines.append("Totals tie out." if balanced else "WARNING: the totals do not tie out.")
    base = os.getenv("RENDER_EXTERNAL_URL", "")
    if base:
        lines.append(f"Open: {base}")
    return "\n".join(lines)


def alert_for_run(
    period: str,
    issues: list[Issue],
    previous_keys: set,
    balanced: bool,
) -> str:
    """Decide whether this run deserves an alert and send it. Returns a status string."""
    if not alerts_configured():
        return "not_configured"
    first_run = not previous_keys
    new = [i for i in issues if (i.issue_type, i.order_id, i.payment_id) not in previous_keys]
    if first_run:
        if not new:
            return "nothing_new"
    elif not any(i.priority == "HIGH" for i in new):
        return "nothing_new"
    text = build_alert(period, new, len(issues), first_run, balanced)
    return send_alert(text)


def send_test_message() -> str:
    """Used by the test endpoint so the connection can be checked on demand."""
    return send_alert("RupeeTrace test alert: the alert connection works.")