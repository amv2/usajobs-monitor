"""The optional calendar file (``report.formats = [..., "ics"]``): closing dates and follow-ups.

An iCalendar file (RFC 5545) that any calendar app can import. It holds an all-day
event on the closing date of each match, watch-list posting and posting you marked
``watching``, and a follow-up reminder for each application in progress, ``STALE_DAYS``
after you applied. Each event's UID is built from the control number and the kind of
event, so importing a later run's file updates those events instead of adding copies.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .jobs import close_date, job_id, job_url, plain_text
from .tracking import ACTIVE_STATUSES, STALE_DAYS, RunView, iso_date, watch_list_label

PRODUCT_ID = "-//usajobs-monitor//Closing dates and follow-ups//EN"
# A fixed, domain-like end for every UID. ".invalid" is reserved, so it can't clash with a real domain.
UID_DOMAIN = "usajobs-monitor.invalid"
LINE_OCTETS = 75  # RFC 5545 3.1: content lines are folded at 75 octets, not counting the line break
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def escape_text(value: str) -> str:
    """``value`` as an iCalendar TEXT value (RFC 5545 3.3.11): backslash, semicolon and
    comma escaped, line breaks written as ``\\n``, and other control characters dropped."""
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    value = re.sub(r"\r\n|\r|\n", r"\\n", value)
    return CONTROL_CHARS.sub("", value)


def fold(line: str) -> str:
    """``line`` folded into pieces of at most 75 octets, each after the first starting with
    a space (RFC 5545 3.1). A multi-byte character is never split."""
    pieces: list[str] = []
    current, size = "", 0
    for char in line:
        width = len(char.encode("utf-8"))
        # The space that starts a continuation line counts toward its 75 octets.
        if size + width > LINE_OCTETS - (1 if pieces else 0):
            pieces.append(current)
            current, size = "", 0
        current += char
        size += width
    pieces.append(current)
    return "\r\n ".join(pieces)


def event_uid(control_number: str, kind: str) -> str:
    """The same UID on every run for the same posting and kind of event."""
    return f"{re.sub(r'[^A-Za-z0-9.-]', '-', control_number)}-{kind}@{UID_DOMAIN}"


def _summary(prefix: str, title: str, agency: str) -> str:
    title = " ".join(title.split())
    agency = " ".join(agency.split())
    return f"{prefix}: {title} ({agency})" if agency else f"{prefix}: {title}"


def _event(uid: str, day: date, summary: str, description: str, stamp: str) -> list[str]:
    """An all-day event that doesn't mark you busy."""
    return [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{stamp}",
        f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
        f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
        f"SUMMARY:{escape_text(summary)}",
        f"DESCRIPTION:{escape_text(description)}",
        "TRANSP:TRANSPARENT",
        "END:VEVENT",
    ]


def closing_events(config: dict[str, Any], view: RunView, today: date) -> list[dict[str, Any]]:
    """Closing dates of matches, watch-list postings and postings you marked watching,
    today or later. A posting with an application in progress gets a follow-up instead
    (when ``report.applications`` is on), as it gets no CLOSING SOON flag."""
    found: dict[str, dict[str, Any]] = {}
    watch_label = watch_list_label(config)
    for label, items in (("Match", view.matches), (watch_label, view.watch)):
        for result in items:
            job = result.job
            number = job_id(job)
            found.setdefault(number, {"number": number, "day": close_date(job), "label": label,
                                      "title": plain_text(job.get("PositionTitle")),
                                      "agency": plain_text(job.get("OrganizationName") or job.get("DepartmentName")),
                                      "url": job_url(job)})
    # Run history has every posting this run reviewed, and recent ones it no longer finds.
    seen = view.history.get("jobs", {})
    for number, decision in view.decisions.items():
        entry = seen.get(number)
        if decision["status"] != "watching" or number in found or not entry:
            continue
        closes = iso_date(entry.get("close_date"))
        found[number] = {"number": number, "day": date.fromisoformat(closes) if closes else None,
                         "label": "Marked watching", "title": decision.get("title") or plain_text(entry.get("title")),
                         "agency": decision.get("agency") or plain_text(entry.get("agency")),
                         "url": str(entry.get("url") or "")}
    applied = {number for number, decision in view.decisions.items() if decision["status"] in ACTIVE_STATUSES}
    # date.max would leave no day for the event to end on.
    return [event for number, event in found.items()
            if event["day"] is not None and today <= event["day"] < date.max and number not in applied]


def follow_up_events(view: RunView) -> list[dict[str, Any]]:
    """A reminder ``STALE_DAYS`` after each application in progress, when the date you applied is known."""
    events = []
    for app in view.active_applications():
        applied = iso_date(app["applied_on"])
        # A mistyped year near 9999 has no date STALE_DAYS later (and a day after that) to put it on.
        if applied and date.fromisoformat(applied) < date.max - timedelta(days=STALE_DAYS):
            events.append({**app, "day": date.fromisoformat(applied) + timedelta(days=STALE_DAYS)})
    return events


def calendar_text(config: dict[str, Any], view: RunView, today: date, now: datetime | None = None) -> str:
    """The whole calendar, with CRLF line endings. With nothing to add it has no events."""
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    events = []
    for event in closing_events(config, view, today):
        title = event["title"] or f"Control number {event['number']}"
        description = "\n".join(part for part in (event["label"], f"Control number {event['number']}", event["url"])
                                if part)
        events.append((event["day"], event_uid(event["number"], "closes"),
                       _summary("Closes", title, event["agency"]), description))
    for app in follow_up_events(view):
        description = "\n".join([
            f"You applied on {app['applied_on']}. If there's been no news since, check the status in your "
            "USAJOBS account or contact the hiring agency.",
            f"Control number {app['control_number']}", app["url"]])
        events.append((app["day"], event_uid(app["control_number"], "follow-up"),
                       _summary("Follow up", app["title"], app["agency"]), description))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODUCT_ID}", "CALSCALE:GREGORIAN",
             f"X-WR-CALNAME:{escape_text(config['report']['title'])}"]
    for day, uid, summary, description in sorted(events):
        lines += _event(uid, day, summary, description, stamp)
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)


def write_ics(path: Path, config: dict[str, Any], view: RunView, today: date, now: datetime | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(calendar_text(config, view, today, now).encode("utf-8"))
