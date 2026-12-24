"""Turn a validated run into the messages each delivery channel sends.

Everything here reads only the run's manifest and summary. A failed run's
message uses the manifest's fixed failure text, never the summary's contents,
so exception text cannot reach a delivered message.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from urllib.parse import urlsplit, urlunsplit

from .config import CLOSING_SOON_DAYS
from .reports import (CSV_NAME, EXCEL_NAME, HTML_NAME, HTML_STYLE, ICS_NAME, REPORT_LABELS, SUMMARY_NAME, WORD_NAME,
                      shorten, source_credit)
from .tracking import (ACTIVE_STATUSES, FIT_LABELS, STALE_DAYS, STILL_LISTED, application_text, baseline_text,
                       closes_in_text, incomplete_text, iso_date)

# File name -> (MIME type, the ZIP member an Office file must contain, or "").
ATTACHMENT_TYPES = {
    WORD_NAME: ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "word/document.xml"),
    EXCEL_NAME: ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xl/workbook.xml"),
    HTML_NAME: ("text/html", ""),
    CSV_NAME: ("text/csv", ""),
    ICS_NAME: ("text/calendar", ""),
}
PREVIEW_FROM = "usajobs-monitor@example.invalid"
PREVIEW_TO = "recipient@example.invalid"


@dataclass
class Item:
    title: str
    details: list[str]
    url: str = ""


@dataclass
class Section:
    heading: str
    items: list[Item] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    intro: str = ""


@dataclass
class Digest:
    subject: str
    ok: bool
    run_id: str
    finished: datetime
    paragraphs: list[str]
    sections: list[Section]
    # How it was built, for channels that send the run's data rather than this text.
    max_items: int = 5
    near_misses: str = "new"
    hide_fit_levels: tuple[str, ...] = ()
    preview: bool = False


def text(value: object, default: str = "Not listed") -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return default
    value = " ".join(str(value).split())[:1000]
    return value or default


def count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def job_url(value: object) -> str:
    """Only plain USAJOBS announcement links, with query and fragment removed."""
    if not isinstance(value, str):
        return ""
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.hostname != "www.usajobs.gov"
                or url.username or url.password or url.port not in (None, 443)
                or not re.fullmatch(r"/(?:job/|GetJob/ViewDetails/)\d+/?", url.path)):
            return ""
        return urlunsplit(("https", "www.usajobs.gov", url.path, "", ""))
    except ValueError:
        return ""


def close_date(value: object) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        # The announcement's own calendar date, as written: the time is dropped, not converted.
        day = datetime.fromisoformat(value.partition("T")[0])
        return f"{day:%b} {day.day}, {day.year}"
    except (TypeError, ValueError):
        return text(value)


def grade(entry: dict) -> str:
    value = text(entry.get("grade"))
    pay_plan = text(entry.get("pay_plan"), "")
    if pay_plan and re.fullmatch(r"[\d\s–-]+", value):
        # "NH-04", as postings and the AI notes write it.
        return f"{pay_plan}-" + re.sub(r"\b(\d)\b", r"0\1", value)
    return value


def _entries(summary: dict, key: str) -> list[dict]:
    value = summary.get(key)
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _numbers(value: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", value)]


def _item(entry: dict, *, eligibility: bool = True, shared: frozenset[str] = frozenset()) -> Item:
    title = text(entry.get("title"))
    flags = [f for f in entry.get("flags", []) if isinstance(f, str)] if isinstance(entry.get("flags"), list) else []
    if flags:
        title += f" [{', '.join(text(f) for f in flags)}]"
    # One line of facts keeps each job short enough to scan on a phone.
    facts = [text(entry.get("agency")), grade(entry)]
    promotion = text(entry.get("promotion_potential"), "")
    if (promotion and not promotion.lower().startswith(("none", "not listed"))
            and _numbers(promotion) != _numbers(facts[-1])):
        facts[-1] += f" (promotes to {promotion})"
    facts.append(f"closes {close_date(entry.get('close_date'))}")
    # Short posting-detail tags ("Remote", "Clearance: Secret"); the summary leaves out what is usual.
    tags = entry.get("tags") if isinstance(entry.get("tags"), list) else []
    facts += [text(tag)[:60] for tag in tags[:6] if isinstance(tag, str) and tag.strip()]
    level = text(entry.get("ai_level"), "")
    if level:
        facts.insert(0, f"{level} fit")
    details = [" · ".join(facts)]
    if eligibility:
        details.append(f"Eligibility: {text(entry.get('eligibility_basis'))}")
    if entry.get("your_status"):
        details.append(f"Your status: {text(entry.get('your_status'))}")
    # Twins and re-posts: the same job under another control number.
    if entry.get("same_job"):
        details.append(f"Same job: {text(entry.get('same_job'))}")
    # Notes usually open with strengths, so a low rating shows its main gap instead.
    if level in ("Stretch", "Unlikely") and entry.get("ai_gap"):
        details.append(f"Main gap: {text(entry.get('ai_gap'))}")
    elif entry.get("ai_note"):
        details.append(f"AI note: {text(entry.get('ai_note'))}")
    elif entry.get("ai_fit") and not level:
        details.append(f"AI fit: {text(entry.get('ai_fit'))}")
    reasons = [text(r) for r in _reasons(entry) if r not in shared]
    if reasons:
        details.append(("Also excluded: " if shared else "Why excluded: ") + "; ".join(reasons[:3]))
    return Item(title, details, job_url(entry.get("url")))


def _reasons(entry: dict) -> list[str]:
    reasons = entry.get("exclusion_reasons")
    return [r for r in reasons if isinstance(r, str)] if isinstance(reasons, list) else []


CLOSING_SOON_LIMIT = 25
CLOSING_SOON_HEADING = "Closing soon (not yet applied)"


def _closing_item(entry: dict, watch_label: str) -> Item:
    """One short line per closing posting: how soon, which list, and the basics."""
    title = text(entry.get("title"))
    flags = [text(f) for f in entry.get("flags", []) if isinstance(f, str) and f != "CLOSING SOON"] \
        if isinstance(entry.get("flags"), list) else []
    if flags:
        title += f" [{', '.join(flags)}]"
    try:
        closes = date.fromisoformat(str(entry.get("close_date")).partition("T")[0])
        days = count(entry.get("days_left"))
        when = closes_in_text(days, closes) + (f" ({closes:%b} {closes.day})" if days <= 1 else "")
    except ValueError:
        when = f"closes {close_date(entry.get('close_date'))}"
    facts = [when]
    listed = {"match": "Match", "watch": watch_label, "near_miss": "Near miss"}.get(entry.get("list"))
    if listed:
        facts.append(listed)
    level = text(entry.get("ai_level"), "")
    if level:
        facts.append(f"{level} fit")
    facts.append(text(entry.get("agency")))
    # From the run history: the search no longer returns the posting, so there is no grade to show.
    facts.append("older than the search window" if entry.get("older_than_search_window") is True else grade(entry))
    return Item(title, [" · ".join(facts)], job_url(entry.get("url")))


APPLICATIONS_LIMIT = 25
APPLICATIONS_HEADING = "Your applications"


def _days(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _application_item(entry: dict) -> Item:
    """One application in progress: status and how long it has waited, the announcement's
    status on USAJOBS, then your note (email only)."""
    status = entry.get("status")
    number = entry.get("control_number")
    usajobs = entry.get("usajobs_status")
    flags, facts = application_text({
        "status": status if status in ACTIVE_STATUSES else "",
        "control_number": number if isinstance(number, str) and number.isdigit() else "",
        "agency": text(entry.get("agency"), ""),
        "applied_on": iso_date(entry.get("applied_on")),
        "days_since_applied": _days(entry.get("days_since_applied")),
        "last_update": iso_date(entry.get("last_update")),
        "days_since_update": _days(entry.get("days_since_update")),
        "stale": entry.get("stale") is True,
        "list": entry.get("list") if entry.get("list") in STILL_LISTED else "",
        "usajobs_status": {"status": text(usajobs.get("status"), "")[:100]} if isinstance(usajobs, dict) else {},
    })
    title = text(entry.get("title")) + (f" [{', '.join(flags)}]" if flags else "")
    details = [" · ".join(facts)]
    if text(entry.get("note"), ""):
        details.append(f"Your note: {text(entry.get('note'))}")
    return Item(title, details, job_url(entry.get("url")))


def _excluded_section(heading: str, entries: list[dict]) -> Section:
    """A watch list or near-miss section. A reason every listed job shares is said once, above the jobs."""
    shared = frozenset.intersection(*(frozenset(_reasons(e)) for e in entries)) if len(entries) > 1 else frozenset()
    section = Section(heading, [_item(e, eligibility=False, shared=shared) for e in entries])
    if shared:
        section.intro = "Every job below was excluded for: " + "; ".join(text(r) for r in _reasons(entries[0]) if r in shared)
    return section


NOTICE_CHARS = 160
# A folder path up to its last part: "/Users/me/resumes/a.pdf" -> "a.pdf".
FOLDERS = re.compile(r"(?<![\w.:/\\])(?:~|[A-Za-z]:)?[/\\](?:[^\s/\\]+[/\\])+(?=[^\s/\\])")


def _notice(value: object) -> str:
    """A recorded message cut to one short sentence, without the folders in any path."""
    value = shorten(FOLDERS.sub("", text(value, "")), NOTICE_CHARS)
    return value if not value or value.endswith((".", "…", "?", "!")) else value + "."


def _fit_notes_line(fit: object) -> str:
    """One line when fit notes could not be written for some or all postings, else empty."""
    if not isinstance(fit, dict) or fit.get("status") not in ("partial", "error"):
        return ""
    written, failed, postings = count(fit.get("notes")), count(fit.get("failed")), count(fit.get("postings"))
    if postings > written:
        line = f"Fit notes: {postings - written} of {postings} could not be written"
    elif failed:  # a summary from before "postings" was recorded
        line = f"Fit notes: {failed} could not be written"
    else:
        line = "Fit notes could not be written"
    reason = _notice(fit.get("message")).removesuffix(".")
    return line + (f" ({reason})." if reason else ".")


def _warnings_line(summary: dict, skip: tuple[str, ...]) -> str:
    """How many warnings the run recorded and the first one, leaving out any said elsewhere."""
    warnings = summary.get("search_warnings")
    warnings = [text(w, "") for w in warnings if isinstance(w, str)] if isinstance(warnings, list) else []
    warnings = [w for w in warnings if w and not (skip and w.startswith(skip))]
    if not warnings:
        return ""
    if len(warnings) == 1:
        return f"1 warning: {_notice(warnings[0])}"
    return f"{len(warnings)} warnings. The first: {_notice(warnings[0])} The rest are in {SUMMARY_NAME}."


def _hidden(entry: dict, levels: Collection[str]) -> bool:
    """Left out of the message for its AI fit level. A posting you recorded a decision for always shows."""
    return bool(levels) and text(entry.get("ai_level"), "").lower() in levels and not entry.get("your_status")


def _hidden_line(entries: list[dict], levels: Collection[str]) -> str:
    """'4 unlikely fits not shown (see the reports).' for the entries ``_hidden`` leaves out."""
    counts = Counter(text(e.get("ai_level"), "").lower() for e in entries if _hidden(e, levels))
    if not counts:
        return ""
    parts = [f"{counts[level]} {level}" for level in FIT_LABELS if counts[level]]
    listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"{listed} {'fit' if sum(counts.values()) == 1 else 'fits'} not shown (see the reports)."


def _shown(entries: list[dict], levels: Collection[str]) -> tuple[list[dict], list[str]]:
    """The entries to list, and the line counting those left out by fit level (if any)."""
    line = _hidden_line(entries, levels)
    return [e for e in entries if not _hidden(e, levels)], [line] if line else []


def build_digest(manifest: dict, summary: dict, finished: datetime, *, max_items: int = 5,
                 near_misses: str = "new", hide_fit_levels: Collection[str] = (), preview: bool = False) -> Digest:
    """The message for one run. Postings rated at a level in ``hide_fit_levels`` are left
    out of the lists, with a count line; the subject and counts still include them."""
    day = finished.date().isoformat()
    sections: list[Section] = []
    if manifest["status"] == "error":
        subject = f"USAJOBS — {day} — run failed"
        failure = text(manifest.get("failure_message"), "The search or report generation did not complete.")
        paragraphs = [failure, "Review the local run and rerun the search. No reports are attached."]
    else:
        matches = summary["matches_after_final_filters"]
        watch_count = count(summary.get("watch_list_count"))
        watch_label = text(summary.get("watch_list_label"), "Watch list")
        new = summary.get("new_since_last_run") if isinstance(summary.get("new_since_last_run"), dict) else {}
        new_total = sum(count(new.get(key)) for key in ("matches", "watch_list", "near_misses"))
        subject = f"USAJOBS — {day} — {matches} {'match' if matches == 1 else 'matches'}"
        if watch_count:
            subject += f" · {watch_count} watch"
        near_count = count(summary.get("near_misses_reported"))
        if near_misses == "all" and near_count:
            subject += f" · {near_count} near {'miss' if near_count == 1 else 'misses'}"
        if new_total:
            subject += f" · {new_total} new"
        closing = _entries(summary, "closing_soon_jobs")
        if closing:
            subject += f" · {len(closing)} closing soon"
        failed = summary.get("failed_searches")
        failed = [text(f) for f in failed] if summary.get("incomplete") is True and isinstance(failed, list) else []
        if failed:
            subject += " · incomplete"
        # Problems lead: fit notes that could not be written, then the run's warnings,
        # less any already said below.
        fit_line = _fit_notes_line(summary.get("fit_notes"))
        skip = (("Fit notes: ",) if fit_line else ()) + (("Incomplete run:",) if failed else ())
        paragraphs = [line for line in (fit_line, _warnings_line(summary, skip)) if line]
        paragraphs += [
            f"Reviewed {summary['jobs_reviewed']} jobs across {summary['usajobs_searches']} searches.",
            f"Matches: {matches}. Target-agency matches: {summary['target_agency_matches']}. "
            + (f"{watch_label}: {watch_count}. " if watch_count or watch_label != "Watch list" else "")
            + f"Near misses reported: {summary['near_misses_reported']}.",
        ]
        if failed:
            paragraphs.append(incomplete_text(failed))
        if summary.get("history_baseline") is True:
            paragraphs.append(f"New since last run: this is a baseline run; "
                              f"{baseline_text(str(summary.get('history_status') or 'missing'))}.")
        elif new:
            dropped = summary.get("dropped_since_last_run")
            paragraphs.append(
                f"New since last run: {count(new.get('matches'))} matches, {count(new.get('watch_list'))} watch list, "
                f"{count(new.get('near_misses'))} near misses. "
                f"Closing within {count(summary.get('closing_soon_days')) or CLOSING_SOON_DAYS} days: "
                f"{count(summary.get('closing_soon'))}. "
                f"Dropped since last run: {len(dropped) if isinstance(dropped, list) else 0}."
            )
        applications = _entries(summary, "applications_in_progress")
        if applications:
            stale = sum(e.get("stale") is True for e in applications)
            paragraphs.append(f"Applications in progress: {len(applications)}"
                              + (f" ({stale} with no update in {STALE_DAYS} days or more)" if stale else "") + ".")
        if matches == 0:
            paragraphs.append("No jobs met the final filters in this run.")
        else:
            paragraphs.append("Review eligibility and deadlines before applying.")

        # Each list leaves out the fit levels in hide_fit_levels and says how many it left out.
        levels = frozenset(hide_fit_levels)
        # Deadlines lead, uncapped by max_items, so a posting low in its list still shows.
        if closing:
            shown, hidden = _shown(closing, levels)
            section = Section(CLOSING_SOON_HEADING,
                              [_closing_item(e, watch_label) for e in shown[:CLOSING_SOON_LIMIT]])
            if len(shown) > CLOSING_SOON_LIMIT:
                section.lines.append(f"{len(shown) - CLOSING_SOON_LIMIT} more in the reports.")
            section.lines += hidden
            sections.append(section)
        entries = _entries(summary, "matches")
        if entries:
            shown, hidden = _shown(entries, levels)
            section = Section("Matches", [_item(e) for e in shown[:max_items]])
            if len(shown) > max_items:
                section.lines.append(f"{len(shown) - max_items} more in the reports.")
            section.lines += hidden
            sections.append(section)
        watch = _entries(summary, "watch_list")
        if watch:
            shown, hidden = _shown(watch, levels)
            section = _excluded_section(f"{watch_label} (fails only the pay rule)", shown[:max_items])
            section.lines += hidden
            sections.append(section)
        near = _entries(summary, "top_near_misses")
        if near_misses == "all":
            if near:
                ranked = isinstance(summary.get("fit_notes"), dict) and summary["fit_notes"].get("ranked") is True
                shown, hidden = _shown(near, levels)
                section = _excluded_section("Near misses (best AI fit first)" if ranked else "Near misses",
                                            shown[:max_items])
                # The summary keeps only the top near misses; the rest are counted here.
                more = count(summary.get("near_misses_reported")) - len(section.items) - (len(near) - len(shown))
                if more > 0:
                    section.lines.append(f"{more} more in the reports.")
                section.lines += hidden
                sections.append(section)
        else:
            new_near = [e for e in near if isinstance(e.get("flags"), list) and "NEW" in e["flags"]]
            if new_near:
                shown, hidden = _shown(new_near, levels)
                section = _excluded_section("New near misses", shown[:max_items])
                section.lines += hidden
                sections.append(section)
        dropped = _entries(summary, "dropped_since_last_run")
        if dropped:
            sections.append(Section("Dropped since last run", lines=[
                f"{text(d.get('title'))} ({text(d.get('agency'))}): {text(d.get('reason'))}" for d in dropped[:10]]))
        # Last, so new jobs and deadlines lead; the count line above always shows.
        if applications:
            section = Section(APPLICATIONS_HEADING, [_application_item(e) for e in applications[:APPLICATIONS_LIMIT]])
            if len(applications) > APPLICATIONS_LIMIT:
                section.lines.append(f"{len(applications) - APPLICATIONS_LIMIT} more in the reports.")
            sections.append(section)
    if preview:
        subject = f"PREVIEW — {subject}"
        paragraphs.insert(0, "Local preview only. This message has not been sent.")
    return Digest(subject, manifest["status"] == "ok", manifest["run_id"], finished, paragraphs, sections,
                  max_items=max_items, near_misses=near_misses,
                  hide_fit_levels=tuple(level for level in FIT_LABELS if level in hide_fit_levels), preview=preview)


def plain_text(digest: Digest, note: str = "") -> str:
    lines = [digest.subject, "", *digest.paragraphs, *([note] if note else [])]
    for section in digest.sections:
        lines.extend(["", section.heading.upper()])
        if section.intro:
            lines.append(section.intro)
        for item in section.items:
            lines.extend(["", item.title, *item.details])
            if item.url:
                lines.append(item.url)
        lines.extend(section.lines)
    if digest.ok:
        lines.extend(["", source_credit(digest.finished.date())])
    lines.extend(["", f"Run: {digest.run_id}"])
    return "\n".join(lines) + "\n"


def html_text(digest: Digest, note: str = "") -> str:
    """The email's HTML part: the same digest, styled inline so mail clients keep the look."""
    style = HTML_STYLE
    esc = html.escape
    parts = ['<!doctype html><html><head><meta charset="utf-8">'
             '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
             f'<body style="{style["body"]}">', f'<div style="{style["wrap"]}">',
             f'<h1 style="{style["h1"]}">{esc(digest.subject)}</h1>']
    parts.extend(f'<p style="{style["fact"]}">{esc(p)}</p>' for p in [*digest.paragraphs, *([note] if note else [])])
    for section in digest.sections:
        parts.append(f'<h2 style="{style["h2"]}">{esc(section.heading)}</h2>')
        if section.intro:
            parts.append(f'<p style="{style["muted"]};margin-bottom:8px">{esc(section.intro)}</p>')
        for item in section.items:
            parts.append(f'<div style="{style["card"]}"><h3 style="{style["title"]}">{esc(item.title)}</h3><ul style="margin:0;padding-left:18px">')
            parts.extend(f'<li style="{style["fact"]}">{esc(d)}</li>' for d in item.details)
            parts.append("</ul>")
            if item.url:
                parts.append(f'<p style="{style["fact"]}"><a style="{style["link"]}" '
                             f'href="{esc(item.url, quote=True)}">View announcement</a></p>')
            parts.append("</div>")
        parts.extend(f'<p style="{style["fact"]}">{esc(line)}</p>' for line in section.lines)
    if digest.ok:
        parts.append(f'<p style="{style["muted"]};margin-top:16px">{esc(source_credit(digest.finished.date()))}</p>')
    parts.append(f'<p style="{style["muted"]}">Run: {esc(digest.run_id)}</p></div></body></html>')
    return "".join(parts)


def email_message(digest: Digest, attachments: list[tuple[str, bytes]], *, sender: str,
                  recipients: list[str]) -> tuple[EmailMessage, str]:
    labels = [REPORT_LABELS[name] for name, _ in attachments]
    note = ""
    if labels:
        listed = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
        note = f"The {listed} {'is' if len(labels) == 1 else 'are'} attached."
    body = plain_text(digest, note)
    message = EmailMessage(policy=policy.SMTP)
    message["Subject"] = digest.subject
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message["Date"] = format_datetime(digest.finished)
    run_digest = hashlib.sha256(digest.run_id.encode()).hexdigest()
    domain = sender.rpartition("@")[2] or "usajobs-monitor.invalid"
    # One fixed Message-ID per run lets mail servers and clients spot a repeat.
    message["Message-ID"] = f"<usajobs-monitor.{run_digest}@{domain}>"
    message.set_content(body)
    message.add_alternative(html_text(digest, note), subtype="html")
    day = digest.finished.date().isoformat()
    for name, data in attachments:
        stem, suffix = os.path.splitext(name)
        maintype, subtype = ATTACHMENT_TYPES[name][0].split("/")
        if maintype == "text":
            message.add_attachment(data.decode("utf-8"), subtype=subtype, filename=f"{stem}_{day}{suffix}")
        else:
            message.add_attachment(data, maintype=maintype, subtype=subtype, filename=f"{stem}_{day}{suffix}")
    return message, body


def chat_text(digest: Digest, *, limit: int, link: str = "{url}", bold: str = "{}", heading: str = "{}",
              escape=lambda s: s) -> str:
    """A short digest for chat: headline, counts, and one entry per listed job.

    ``link``, ``bold`` and ``heading`` are format strings for the target's markup
    (Discord wraps links in ``<>`` to skip previews). Sections that don't fit
    under ``limit`` characters are counted at the end instead.
    """
    out = "\n".join([bold.format(escape(digest.subject)), *(escape(p) for p in digest.paragraphs)])
    footer = f"\nRun: {escape(digest.run_id)}"
    budget = limit - len(footer) - 60  # room for the "more entries" line
    skipped = 0
    # Chat has little room, so a job listed under Closing soon is not repeated below it.
    closing = {i.url for s in digest.sections if s.heading == CLOSING_SOON_HEADING for i in s.items if i.url}
    for section in digest.sections:
        items = [i for i in section.items if section.heading == CLOSING_SOON_HEADING or i.url not in closing]
        if section.items and not items and not section.lines:
            continue
        entries = [escape(section.intro)] if section.intro else []
        for item in items:
            # Your notes stay out of chat, which may be a shared channel.
            facts = [d for d in item.details if not d.startswith(("Promotion", "Your status", "Your note"))]
            line = f"• {escape(item.title)} — " + "; ".join(escape(f) for f in facts)
            if item.url:
                line += "\n  " + link.format(url=item.url)
            entries.append(line)
        entries.extend(escape(line) for line in section.lines)
        added = 0
        for entry in entries:
            head = "" if added else "\n\n" + heading.format(escape(section.heading))
            if len(out) + len(head) + len(entry) + 1 > budget:
                skipped += 1
                continue
            out += head + "\n" + entry
            added += 1
    if skipped:
        out += f"\n\n{skipped} more entries are in the reports."
    return (out + footer)[:limit]


# --- the webhook's JSON document --------------------------------------------

RUN_SCHEMA = "usajobs-monitor/run/v1"
# Summary list -> the posting's category in the document.
CATEGORIES = {"matches": "match", "watch_list": "watch", "top_near_misses": "near_miss"}


def _known(value: object) -> str | None:
    """Cleaned text, or None when the run didn't record it."""
    value = text(value, "")
    return None if not value or value.casefold() == "not listed" else value


def _amount(value: object) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def _flags(entry: dict) -> list[str]:
    flags = entry.get("flags")
    return [f for f in flags if isinstance(f, str)] if isinstance(flags, list) else []


def _posting(entry: dict, category: str) -> dict:
    """One posting with plain values: None where the run has nothing to say."""
    level = text(entry.get("ai_level"), "")
    flags = _flags(entry)
    return {
        "control_number": _known(entry.get("control_number")),
        "title": _known(entry.get("title")),
        "agency": _known(entry.get("agency")),
        "location": _known(entry.get("location")),
        "grade": _known(grade(entry)) if _known(entry.get("pay_plan")) else _known(entry.get("grade")),
        "pay_min": _amount(entry.get("pay_min")),
        "pay_max": _amount(entry.get("pay_max")),
        "close_date": iso_date(entry.get("close_date")) or None,
        "url": job_url(entry.get("url")) or None,
        "category": category,
        "new": "NEW" in flags,
        "closing_soon": "CLOSING SOON" in flags,
        "ai_fit": {"level": level.lower(), "note": _known(entry.get("ai_note")),
                   "main_gap": _known(entry.get("ai_gap"))} if level else None,
    }


def _postings(summary: dict, max_items: int, near_misses: str, hide_fit_levels: Collection[str] = ()) -> list[dict]:
    """The postings the messages list: each list's first ``max_items`` (near misses only when
    new, unless ``near_misses`` is "all"), then any posting closing soon that those left out.
    As in the messages, postings at a level in ``hide_fit_levels`` are left out first."""
    levels = frozenset(hide_fit_levels)
    chosen: list[dict] = []
    seen: set[str] = set()

    def add(entry: dict, category: str) -> None:
        number = text(entry.get("control_number"), "")
        if number and number in seen:
            return
        seen.add(number)
        chosen.append(_posting(entry, category))

    for key, category in CATEGORIES.items():
        entries = _entries(summary, key)
        if key == "top_near_misses" and near_misses != "all":
            entries = [e for e in entries if "NEW" in _flags(e)]
        for entry in _shown(entries, levels)[0][:max_items]:
            add(entry, category)
    for entry in _shown(_entries(summary, "closing_soon_jobs"), levels)[0][:CLOSING_SOON_LIMIT]:
        if entry.get("list") in CATEGORIES.values():
            add(entry, entry["list"])
    return chosen


def _application(entry: dict) -> dict:
    """An application in progress. Your own note stays out: the receiving tool may share it."""
    status = entry.get("status")
    return {
        "control_number": _known(entry.get("control_number")),
        "title": _known(entry.get("title")),
        "agency": _known(entry.get("agency")),
        "status": status if status in ACTIVE_STATUSES else None,
        "applied_on": iso_date(entry.get("applied_on")) or None,
        "days_since_applied": _days(entry.get("days_since_applied")),
        "last_update": iso_date(entry.get("last_update")) or None,
        "days_since_update": _days(entry.get("days_since_update")),
        "stale": entry.get("stale") is True,
        "category": entry.get("list") if entry.get("list") in STILL_LISTED else None,
        "url": job_url(entry.get("url")) or None,
    }


def run_document(digest: Digest, manifest: dict, summary: dict, *, profile: str = "") -> dict:
    """The run as versioned JSON for tools such as n8n, Zapier or Home Assistant.

    It lists the same postings as the messages, under the same ``delivery.max_items``
    and ``delivery.near_misses`` rules. A failed run carries only the fixed failure
    notice, never the summary's contents."""
    document: dict = {
        "schema": RUN_SCHEMA,
        "run_id": digest.run_id,
        "profile": profile or None,
        "status": "ok" if digest.ok else "error",
        "preview": digest.preview,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "finished_at": digest.finished.isoformat(timespec="seconds"),
        "headline": digest.subject,
        "message": None,
        "incomplete": False,
        "baseline": False,
        "settings": {"max_items": digest.max_items, "near_misses": digest.near_misses,
                     "hide_fit_levels": list(digest.hide_fit_levels)},
        "counts": None,
        "postings": [],
        "applications": [],
    }
    if not digest.ok:
        document["message"] = text(manifest.get("failure_message"),
                                   "The search or report generation did not complete.")
        return document
    new = summary.get("new_since_last_run") if isinstance(summary.get("new_since_last_run"), dict) else {}
    applications = _entries(summary, "applications_in_progress")
    document.update(
        incomplete=summary.get("incomplete") is True,
        baseline=summary.get("history_baseline") is True,
        counts={
            "jobs_reviewed": count(summary.get("jobs_reviewed")),
            "searches": count(summary.get("usajobs_searches")),
            "matches": count(summary.get("matches_after_final_filters")),
            "target_agency_matches": count(summary.get("target_agency_matches")),
            "watch_list": count(summary.get("watch_list_count")),
            "near_misses": count(summary.get("near_misses_reported")),
            "new_matches": count(new.get("matches")),
            "new_watch_list": count(new.get("watch_list")),
            "new_near_misses": count(new.get("near_misses")),
            "closing_soon": count(summary.get("closing_soon")),
            "applications_in_progress": len(applications),
            "dropped": len(_entries(summary, "dropped_since_last_run")),
        },
        postings=_postings(summary, digest.max_items, digest.near_misses, digest.hide_fit_levels),
        applications=[_application(e) for e in applications[:APPLICATIONS_LIMIT]],
    )
    return document
