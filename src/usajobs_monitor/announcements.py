"""Keep your applications current: each announcement's status on USAJOBS, and a saved copy of it.

USAJOBS drops a posting from search once it closes, and the reports keep only the first part of
its qualifications. So when a job becomes an application (``decide N applied``, ``interview`` or
``offer``, or the next run for one recorded some other way), its full posting is saved in an
``announcements`` folder next to the decisions file: ``<control number>.json`` (the posting as
the Search API returned it) and ``<control number>.html`` (the same posting as a page to read).
A saved copy is never replaced (``report.save_announcements``).

The status (``report.application_status``) is the announcement's, not your application's:
"Accepting applications", "Applications under review", "Job canceled" and so on, from the
Historic JOA API, which needs no API key. Your recorded decision is never changed for you.

Neither step ever stops a run or a ``decide``: a problem is a warning.
"""

from __future__ import annotations

import html
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Mapping

from . import api
from .config import ConfigError, Settings, resolve_credentials
from .jobs import (as_text, details, first_mapping, grade_display, job_id, location_display, mapping_list,
                   occupational_series_display, pay_plan_display, plain_text, promotion_potential_display,
                   salary_display)
from .reports import HTML_STYLE
from .tracking import ACTIVE_STATUSES, applications

FOLDER_NAME = "announcements"
# Postings a run looks up for applications in progress with no saved copy, one Search API
# request each. The rest wait for the next run.
MAX_LOOKUPS = 5


def announcements_folder(settings: Settings) -> Path:
    """Saved announcements live next to the decisions file."""
    return settings.decisions_path.parent / FOLDER_NAME


def has_copy(folder: Path, number: str) -> bool:
    return (folder / f"{number}.json").is_file()


def opening_statuses(config: Mapping[str, Any], decisions: dict[str, dict[str, str]],
                     today: date) -> tuple[dict[str, dict[str, str]], list[str]]:
    """``(statuses, warnings)``: the USAJOBS status of each application in progress, by control
    number, one request each (at most ``api.MAX_STATUS_LOOKUPS``, longest wait first). Nothing
    is asked when ``report.application_status`` is off or no application is in progress. Never
    raises: a failure is a warning, keeping the statuses found before it, and the next run asks again."""
    if not config["report"]["application_status"]:
        return {}, []
    numbers = [app["control_number"] for app in applications(decisions, today) if app["active"]]
    if not numbers:
        return {}, []
    try:
        return api.fetch_opening_status(numbers), []
    except Exception as exc:  # noqa: BLE001 - a status check never stops a run
        # fetch_opening_status raises fixed text; anything else is named by its type only.
        why = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        found = dict(getattr(exc, "found", None) or {})
        which = "Some of your applications are" if found else "Your applications are"
        return found, [f"Application status: {why}. {which} listed without their USAJOBS status; "
                       "the next run checks again."]


def _known_closed(number: str, today: date, *sources: Mapping[str, Any]) -> bool:
    """A close date before today in the USAJOBS status or the run history. The search API
    lists only open postings, so looking a closed one up would find nothing."""
    for source in sources:
        closes = str((source.get(number) or {}).get("close_date") or "").partition("T")[0]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", closes) and closes < today.isoformat():
            return True
    return False


def save_copies(settings: Settings, decisions: dict[str, dict[str, str]], jobs: Mapping[str, dict[str, Any]],
                today: date, statuses: Mapping[str, Mapping[str, str]] | None = None,
                seen: Mapping[str, Any] | None = None) -> tuple[list[str], list[str]]:
    """Save every application's announcement that has no copy yet. ``jobs`` is this run's
    postings by control number; an application in progress that isn't among them is looked up
    on USAJOBS (at most ``MAX_LOOKUPS`` a run, skipping postings ``statuses`` or the run history
    ``seen`` show closed). Returns ``(control numbers saved, warnings)``; never raises."""
    if not settings.config["report"]["save_announcements"]:
        return [], []
    folder = announcements_folder(settings)
    saved: list[str] = []
    unreachable: list[str] = []
    lookups = 0
    for app in applications(decisions, today):
        number = app["control_number"]
        if has_copy(folder, number):
            continue
        job = jobs.get(number)
        if job is None:
            if (not app["active"] or lookups >= MAX_LOOKUPS
                    or _known_closed(number, today, statuses or {}, seen or {})):
                continue
            lookups += 1
            try:
                job = api.fetch_job(number, settings.config["credentials"], attempts=1)
            except Exception:  # noqa: BLE001 - the error text can echo the API response
                unreachable.append(number)
                continue
            if job is None:
                continue
        try:
            if save_copy(folder, job, today):
                saved.append(number)
        except OSError as exc:
            return saved, [f"Saved announcements: couldn't write to {folder} ({type(exc).__name__}); "
                           "the next run tries again."]
        except Exception as exc:  # noqa: BLE001 - one odd posting never stops a run
            return saved, [f"Saved announcements: couldn't save {number} ({type(exc).__name__}); "
                           "the next run tries again."]
    warnings = []
    if unreachable:
        warnings.append(f"Saved announcements: couldn't look up {', '.join(unreachable)} on USAJOBS; "
                        "the next run tries again.")
    return saved, warnings


def save_after_decide(settings: Settings, number: str, status: str, *, env: Mapping[str, str] | None = None,
                      today: date | None = None) -> tuple[str, bool]:
    """After ``decide N applied`` (or interview, offer): save the announcement if there is no
    copy yet. Returns ``(message, problem)``; the message is "" when there's nothing to say."""
    if (status not in ACTIVE_STATUSES or not settings.config["report"]["save_announcements"]
            or not number.isdigit()):
        return "", False
    folder = announcements_folder(settings)
    if has_copy(folder, number):
        return "", False
    config = dict(settings.config)
    try:
        resolve_credentials(config, env)
    except ConfigError:
        return ("No copy of the announcement was saved: the USAJOBS credentials aren't set here. "
                "The next run saves one.", True)
    try:
        job = api.fetch_job(number, config["credentials"], attempts=1)
    except Exception:  # noqa: BLE001 - the error text can echo the API response
        return "No copy of the announcement was saved: USAJOBS didn't answer. The next run tries again.", True
    if job is None:
        return ("No copy of the announcement was saved: USAJOBS search doesn't list it now "
                "(it lists open postings only).", True)
    try:
        save_copy(folder, job, today or date.today())
    except OSError as exc:
        return f"No copy of the announcement was saved: couldn't write to {folder} ({type(exc).__name__}).", True
    return f"Saved a copy of the announcement: {folder / f'{number}.html'}", False


def _write_new(path: Path, text: str) -> bool:
    """Write ``text`` to ``path`` unless the file exists, which is left as it is."""
    try:
        out = path.open("x", encoding="utf-8")
    except FileExistsError:
        return False
    try:
        with out:
            out.write(text)
    except BaseException:
        path.unlink(missing_ok=True)  # a half-written copy would never be replaced
        raise
    return True


def save_copy(folder: Path, job: Mapping[str, Any], saved_on: date) -> bool:
    """Save a Search API posting as ``<control number>.json`` and ``.html`` in ``folder``.
    An existing file is never replaced. Returns whether the JSON copy is new."""
    number = job_id(dict(job))
    if not number.isdigit():
        return False
    folder.mkdir(parents=True, exist_ok=True)
    record = {"control_number": number, "saved_on": saved_on.isoformat(), "source": "USAJOBS Search API",
              "url": f"https://www.usajobs.gov/job/{number}", "posting": job}
    text = json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    saved = _write_new(folder / f"{number}.json", text)
    _write_new(folder / f"{number}.html", announcement_html(job, saved_on))
    return saved


# Long text in the order USAJOBS shows it. Each key is looked up in UserArea.Details, then in
# the posting itself (QualificationSummary is at the top level).
TEXT_SECTIONS = (
    ("Summary", "JobSummary"),
    ("Duties", "MajorDuties"),
    ("Qualifications", "QualificationSummary"),
    ("Key requirements", "KeyRequirements"),
    ("Requirements", "Requirements"),
    ("Education", "Education"),
    ("How you will be evaluated", "Evaluations"),
    ("Required documents", "RequiredDocuments"),
    ("How to apply", "HowToApply"),
    ("What to expect next", "WhatToExpectNext"),
    ("Benefits", "Benefits"),
    ("Other information", "OtherInformation"),
)


def _clean(value: Any) -> str:
    return plain_text(as_text(value)).replace("\r\n", "\n").replace("\r", "\n").strip()


def _lines(text: str) -> str:
    return "<br>".join(html.escape(line.strip()) for line in text.split("\n"))


def _text_html(value: Any) -> str:
    """Paragraphs for text, a bulleted list for a list of several items; everything escaped."""
    if isinstance(value, list):
        items = [text for text in (_clean(item) for item in value) if text]
        if len(items) > 1:
            return ('<ul style="margin:0 0 8px;padding-left:20px">'
                    + "".join(f'<li style="{HTML_STYLE["fact"]}">{_lines(item)}</li>' for item in items) + "</ul>")
        value = items[0] if items else ""
    blocks = [block.strip() for block in re.split(r"\n\s*\n", _clean(value)) if block.strip()]
    return "".join(f'<p style="{HTML_STYLE["fact"]};margin:0 0 8px">{_lines(block)}</p>' for block in blocks)


def _names(value: Any) -> str:
    return ", ".join(dict.fromkeys(name for name in (_clean(item.get("Name")) for item in mapping_list(value)) if name))


def _apply_link(value: Any) -> str:
    """The first https link in ``ApplyURI`` (a list in the Search API, a string in older data)."""
    for url in value if isinstance(value, list) else [value]:
        url = str(url or "").strip()
        if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::443)?/\S*", url):
            return url
    return ""


def announcement_html(job: Mapping[str, Any], saved_on: date) -> str:
    """A self-contained page with the posting's facts and full text. All of it is escaped."""
    job = dict(job)
    detail = details(job)
    esc = html.escape
    number = job_id(job)
    title = _clean(job.get("PositionTitle")) or f"Control number {number}"
    agency = " / ".join(dict.fromkeys(part for part in (_clean(job.get("OrganizationName")),
                                                         _clean(detail.get("SubAgencyName")),
                                                         _clean(job.get("DepartmentName"))) if part))
    facts = [
        ("Agency", agency),
        ("Pay plan and grade", " ".join(dict.fromkeys((pay_plan_display(job), grade_display(job))))),
        ("Promotion potential", promotion_potential_display(job)),
        ("Occupational series", occupational_series_display(job)),
        ("Pay", salary_display(job) or "Not listed"),
        ("Location", location_display(job) or "Not listed"),
        ("Opens", _clean(job.get("PositionStartDate")).partition("T")[0]),
        ("Closes", _clean(job.get("ApplicationCloseDate")).partition("T")[0]),
        ("Who may apply", _clean(first_mapping(detail.get("WhoMayApply")).get("Name"))),
        ("Work schedule", _names(job.get("PositionSchedule"))),
        ("Appointment type", _names(job.get("PositionOfferingType"))),
        ("Announcement number", _clean(job.get("PositionID"))),
        ("Control number", number),
    ]
    links = [f'<a style="{HTML_STYLE["link"]}" href="https://www.usajobs.gov/job/{esc(number)}">View on USAJOBS</a>']
    apply = _apply_link(job.get("ApplyURI"))
    if apply:
        links.append(f'<a style="{HTML_STYLE["link"]}" href="{esc(apply, quote=True)}">Apply</a>')
    body = [f'<div style="{HTML_STYLE["wrap"]}">',
            f'<h1 style="{HTML_STYLE["h1"]}">{esc(title)}</h1>',
            f'<p style="{HTML_STYLE["muted"]}">Saved {esc(saved_on.isoformat())} from USAJOBS, which removes a '
            "posting after it closes. This copy is never updated.</p>",
            f'<div style="{HTML_STYLE["card"]};margin-top:16px">']
    body += [f'<p style="{HTML_STYLE["fact"]}"><b>{esc(label)}:</b> {esc(value)}</p>'
             for label, value in facts if value.strip()]
    body.append(f'<p style="{HTML_STYLE["fact"]}">{" · ".join(links)}</p></div>')
    for heading, key in TEXT_SECTIONS:
        content = _text_html(detail.get(key) if detail.get(key) else job.get(key))
        if content:
            body.append(f'<h2 style="{HTML_STYLE["h2"]}">{esc(heading)}</h2>{content}')
    body.append("</div>")
    return ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(title)}</title></head>"
            f'<body style="{HTML_STYLE["body"]}">' + "".join(body) + "</body></html>\n")
