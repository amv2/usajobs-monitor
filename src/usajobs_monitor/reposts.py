"""Recognize one job posted more than once: twins and re-posts.

Agencies often post one job twice at the same time under two control numbers (one
announcement open to the public, one for current federal employees), or post it again
under a new control number after the first one closes. Each looks new, and a decision
you made on one doesn't apply to the other.

Two postings are the same job here only when their fingerprints match exactly: the same
organization, occupational series, pay plan and grade range, and title (ignoring case,
spacing and punctuation), with at least one location in common. A *twin* is open at the
same time under another control number; a *re-post* opens after an earlier posting
closed, within ``REPOST_WINDOW_DAYS``. Nothing is merged: each posting keeps its own
control number, decision and history entry, and only gets a note naming the other.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping

from .jobs import as_text, details, job_category_codes, job_id, job_pay_plans, mapping_list, plain_text

# A re-post must open within this many days of the earlier posting's close date.
REPOST_WINDOW_DAYS = 180
# Run history's key for postings that left its "jobs" list but could still be re-posted.
EARLIER_POSTINGS = "earlier_postings"
# Earlier postings worth remembering that long: ones a run listed or hid, or that you decided on.
REMEMBERED_LISTS = {"match", "watch", "near_miss", "hidden"}
# What an earlier posting keeps; the facts come from ``posting_facts``.
FACT_FIELDS = ("announcement", "organization_code", "series", "grade", "locations", "posted_date")
EARLIER_FIELDS = ("title", "agency", "list", "first_seen", "last_seen", "close_date", *FACT_FIELDS)
# A posting can list hundreds of locations; this many (in sorted order) is enough to compare.
MAX_LOCATIONS = 25
HIDDEN_REPOSTS_LABEL = "Hidden as twins or re-posts of jobs you marked not interested"


@dataclass(frozen=True)
class Link:
    """Another posting of the same job: a "twin" open at the same time, or the earlier
    posting this one is a "repost" of."""

    kind: str
    control_number: str


def _grade(value: Any) -> str:
    text = as_text(value).strip().upper()
    return str(int(text)) if text.isdigit() else text


def grade_range(job: dict[str, Any]) -> str:
    """'GS 12-13': the pay plans and the lowest and highest grade ('GS 13' when they're equal)."""
    plans = "/".join(sorted({plan.upper() for plan in job_pay_plans(job)}))
    grades = [_grade(details(job).get(key)) for key in ("LowGrade", "HighGrade")]
    return f"{plans} {'-'.join(dict.fromkeys(g for g in grades if g))}".strip()


def location_names(job: dict[str, Any]) -> list[str]:
    """The posting's location names, each once, sorted, at most ``MAX_LOCATIONS``."""
    names: dict[str, str] = {}
    for place in mapping_list(job.get("PositionLocation")):
        city = ", ".join(part for part in (as_text(place.get("CityName")).strip(),
                                           as_text(place.get("CountrySubDivisionCode")).strip()) if part)
        name = as_text(place.get("LocationName")).strip() or city
        if name:
            names.setdefault(_place_key(name), name)
    if not names and as_text(job.get("PositionLocationDisplay")).strip():
        display = as_text(job.get("PositionLocationDisplay")).strip()
        names[_place_key(display)] = display
    return [names[key] for key in sorted(names)][:MAX_LOCATIONS]


def posting_facts(job: dict[str, Any]) -> dict[str, Any]:
    """What run history keeps about a posting so a twin or re-post of it can be recognized:
    its announcement number (``PositionID``), organization code, series, grade range,
    locations and the day it was posted. ``posted_date`` is also what tracking's
    ``open_beyond_window`` reads, so the history has one posting-date key."""
    return {
        "announcement": as_text(job.get("PositionID")).strip(),
        "organization_code": as_text(details(job).get("OrganizationCodes")).strip(),
        "series": sorted(set(job_category_codes(job))),
        "grade": grade_range(job),
        "locations": location_names(job),
        "posted_date": as_text(job.get("PublicationStartDate")).strip(),
    }


def title_key(value: Any) -> str:
    """A title with case, spacing and punctuation ignored: 'Budget Analyst, GS-13' -> 'budget analyst gs 13'."""
    return " ".join(re.findall(r"[^\W_]+", plain_text(value).casefold()))


def _place_key(value: Any) -> str:
    return " ".join(str(value).casefold().split())


def _strings(value: Any) -> list[str]:
    return [str(item) for item in value if isinstance(item, (str, int))] if isinstance(value, list) else []


def fingerprint(entry: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    """A history entry's same-job key: organization, series, grade range and title. None when the
    entry lacks any of them, as entries written before these facts were recorded do."""
    title = title_key(entry.get("title"))
    organization = str(entry.get("organization_code") or "").strip().upper()
    if not organization and title_key(entry.get("agency")):
        organization = "name: " + title_key(entry.get("agency"))
    series = ",".join(sorted(_strings(entry.get("series"))))
    grade = str(entry.get("grade") or "").strip()
    if not (title and organization and series and grade):
        return None
    return organization, series, grade, title


def _share_location(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """At least one location in common, or neither lists any."""
    first = {_place_key(name) for name in _strings(one.get("locations"))}
    second = {_place_key(name) for name in _strings(other.get("locations"))}
    return bool(first & second) or not (first or second)


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "").partition("T")[0])
    except ValueError:
        return None


def _relation(posting: Mapping[str, Any], earlier: Mapping[str, Any], today: date) -> str:
    """How a history entry missing from this run relates to a posting in it: "repost" when it
    closed before the posting opened (within the window), else "twin", as the two were open
    at the same time. A posting cancelled and re-posted before its recorded close date reads
    as a twin. No close date: no link."""
    closed = _day(earlier.get("close_date"))
    if closed is None:
        return ""
    opened = _day(posting.get("posted_date")) or today
    if closed < opened:
        return "repost" if (opened - closed).days <= REPOST_WINDOW_DAYS else ""
    return "twin"


def current_entries(jobs: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """This run's postings in the shape of history entries, by control number."""
    return {job_id(job): {"title": str(job.get("PositionTitle") or ""),
                                "agency": str(job.get("OrganizationName") or ""),
                                "close_date": str(job.get("ApplicationCloseDate") or ""),
                                **posting_facts(job)} for job in jobs}


def find_links(current: Mapping[str, Mapping[str, Any]], known: Mapping[str, Mapping[str, Any]],
               today: date) -> dict[str, list[Link]]:
    """Twins and re-posts of each posting in ``current`` (this run, as history entries) among
    ``current`` and ``known`` (earlier history entries): twins first, then re-posts, most
    recently closed first. Postings with no link are left out."""
    entries = {number: entry for number, entry in {**known, **current}.items() if isinstance(entry, Mapping)}
    groups: dict[tuple[str, str, str, str], list[str]] = {}
    for number, entry in entries.items():
        key = fingerprint(entry)
        if key:
            groups.setdefault(key, []).append(number)
    links: dict[str, list[Link]] = {}
    for number, entry in current.items():
        key = fingerprint(entry)
        found = []
        for other in groups.get(key, []) if key else []:
            if other == number or not _share_location(entry, entries[other]):
                continue
            kind = "twin" if other in current else _relation(entry, entries[other], today)
            if kind:
                found.append(Link(kind, other))
        if found:
            closed = {link.control_number: str(entries[link.control_number].get("close_date") or "")
                      for link in found}
            twins = sorted((link for link in found if link.kind == "twin"), key=lambda link: link.control_number)
            reposts = sorted((link for link in found if link.kind == "repost"),
                             key=lambda link: (closed[link.control_number], link.control_number), reverse=True)
            links[number] = twins + reposts
    return links


def _history_entries(history: Mapping[str, Any] | None) -> dict[str, Any]:
    """Every posting a history file knows: its earlier postings, then its jobs (which win)."""
    known: dict[str, Any] = {}
    for key in (EARLIER_POSTINGS, "jobs"):
        part = (history or {}).get(key)
        if isinstance(part, Mapping):
            known.update(part)
    return known


def same_job_links(jobs: Iterable[dict[str, Any]], history: Mapping[str, Any] | None,
                   today: date) -> dict[str, list[Link]]:
    """Twins and re-posts of this run's postings, among themselves and the run history."""
    return find_links(current_entries(jobs), _history_entries(history), today)


def earlier_postings(history: Mapping[str, Any] | None, jobs: Mapping[str, Any],
                     decisions: Mapping[str, Any], today: date) -> dict[str, dict[str, Any]]:
    """The new history's earlier postings: postings no longer in its ``jobs`` that a re-post
    could still follow. Kept are those a run listed or hid, or that you made a decision on,
    until ``REPOST_WINDOW_DAYS`` after they closed (or were last seen, with no close date).
    Entries without the facts to recognize them are not kept."""
    kept: dict[str, dict[str, Any]] = {}
    for number, entry in _history_entries(history).items():
        if number in jobs or not isinstance(entry, Mapping) or fingerprint(entry) is None:
            continue
        if entry.get("list") not in REMEMBERED_LISTS and number not in decisions:
            continue
        ended = _day(entry.get("close_date")) or _day(entry.get("last_seen"))
        if ended is None or (today - ended).days > REPOST_WINDOW_DAYS:
            continue
        kept[number] = {key: entry[key] for key in EARLIER_FIELDS if key in entry}
    return kept


def links_text(links: Iterable[Link], statuses: Mapping[str, str]) -> str:
    """'also posted as #812345602' for a twin and 're-posted (earlier #812345600, you marked it
    not interested)' for a re-post, joined with "; ". ``statuses`` holds the readable
    decision on each linked posting you decided on."""
    parts = []
    for link in links:
        marked = f"you marked it {statuses[link.control_number]}" if statuses.get(link.control_number) else ""
        if link.kind == "twin":
            parts.append(f"also posted as #{link.control_number}" + (f" ({marked})" if marked else ""))
        else:
            parts.append(f"re-posted (earlier #{link.control_number}" + (f", {marked}" if marked else "") + ")")
    return "; ".join(parts)
