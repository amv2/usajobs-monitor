"""Tiers (matches, watch list, near misses), decisions, and run-to-run history."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import CLOSING_SOON_DAYS
from .jobs import (GS_SCALE_PAY_PLANS, close_date, grade_numbers, job_id, job_pay_plans, job_url, plain_text,
                   salary_upper)
from .reasons import Code, code_of, is_hard_no
from .reposts import EARLIER_POSTINGS, Link, earlier_postings, links_text, posting_facts, same_job_links
from .review import OWN_AGENCY_FLAG, VERIFY_ELIGIBILITY_FLAG, ReviewResult, needs_eligibility_check, own_agency_rule

HISTORY_NAME = "usajobs_job_history.json"
# Every decision status, in the order ``decide`` counts and names them. Add a status here,
# then give it aliases, and a place in HIDDEN_STATUSES or ACTIVE_STATUSES if it belongs there.
STATUS_ORDER = ("applied", "interview", "offer", "rejected", "withdrawn", "cancelled", "watching", "not_interested")
DECISION_STATUSES = set(STATUS_ORDER)
# Postings with these statuses are hidden from later runs: you passed on them, or the application is over
# (``cancelled`` is the agency cancelling the posting, ``withdrawn`` is you pulling out).
HIDDEN_STATUSES = {"not_interested", "rejected", "withdrawn", "cancelled"}
# How a status reads in reports and ``decide`` messages, where it isn't just the status with spaces.
STATUS_LABELS = {"not_interested": "not interested", "cancelled": "cancelled by agency"}
# Applications still in progress: flagged on every run, listed under "Your applications" in the
# digest and reports, and listed by ``decide`` with days waiting.
ACTIVE_STATUSES = {"applied", "interview", "offer"}
# Applications that are over. They stay in the Excel tracker's Applications sheet.
ENDED_STATUSES = {"rejected", "withdrawn", "cancelled"}
STALE_DAYS = 30
HISTORY_KEEP_DAYS = 45
NEAR_MISS_LIMIT = 15
FIT_LABELS = {"strong": "Strong", "possible": "Possible", "stretch": "Stretch", "unlikely": "Unlikely"}
# Ranking order: postings the AI did not rate sit between "possible" and "stretch",
# so a missing note neither lifts a posting nor buries it.
FIT_RANK = {"strong": 0, "possible": 1, "": 2, "stretch": 3, "unlikely": 4}


def near_misses(results: list[ReviewResult], limit: int = NEAR_MISS_LIMIT) -> list[ReviewResult]:
    # Failures that can never become a fit are not near misses.
    excluded = [r for r in results if not r.kept and not any(is_hard_no(reason) for reason in r.reasons)]
    candidates = [r for r in excluded if r.score >= 5 or len(r.reasons) == 1]
    # Closest calls first: fewest failed checks, then strongest relevance score.
    return sorted(
        candidates,
        key=lambda r: (len(r.reasons), -r.score, str(r.job.get("PositionTitle", ""))),
    )[:limit]


def near_miss_reason_text(result: ReviewResult) -> str:
    if len(result.reasons) == 1:
        return f"Only failed check: {result.reasons[0]}"
    return f"{len(result.reasons)} failed checks: " + "; ".join(result.reasons)


def clears_near_miss_floor(job: dict[str, Any], pay_floor: float, min_gs_grade: int | None) -> bool:
    """GS-scale postings must reach ``min_gs_grade`` when it is set (special rates can
    push a lower grade past the pay floor); other pay systems are judged by upper pay alone. Unposted pay passes: the posting
    is already excluded for it, and a near miss is where a reader can check it."""
    if min_gs_grade and {plan.upper() for plan in job_pay_plans(job)} & GS_SCALE_PAY_PLANS:
        numbers = grade_numbers(job)
        if numbers and max(numbers) < int(min_gs_grade):
            return False
    upper = salary_upper(job)
    return pay_floor <= 0 or upper is None or upper > pay_floor


def watch_list_label(config: dict[str, Any]) -> str:
    """'GS/GG-15 watch list' from filters.watch_list, 'GS/GG-15 and your-agency watch list' with
    filters.current_agency too, or a plain 'Watch list'."""
    filters = config.get("filters") or {}
    watch = filters.get("watch_list") or {}
    plans = [str(p).upper() for p in watch.get("pay_plans", [])]
    grades = [str(g).strip() for g in watch.get("grades", [])]
    own_agency = bool((filters.get("current_agency") or {}).get("min_grade"))
    if plans and grades:
        return f"{'/'.join(plans)}-{'/'.join(grades)}{' and your-agency' if own_agency else ''} watch list"
    return "Your-agency watch list" if own_agency else "Watch list"


def is_watch_candidate(result: ReviewResult, config: dict[str, Any]) -> bool:
    """Relevant postings that failed only the salary rule and are at a watch-list pay plan and
    grade, or at your own agency from ``filters.current_agency.min_grade`` up."""
    watch = config["filters"].get("watch_list") or {}
    pay_plans = {str(plan).upper() for plan in watch.get("pay_plans", [])}
    grades = {int(grade) for grade in watch.get("grades", [])}
    if result.kept or len(result.reasons) != 1 or code_of(result.reasons[0]) is not Code.SALARY:
        return False
    if own_agency_rule(result.job, config):
        return True
    if not pay_plans & {plan.upper() for plan in job_pay_plans(result.job)}:
        return False
    numbers = grade_numbers(result.job)
    return bool(numbers) and any(min(numbers) <= grade <= max(numbers) for grade in grades)


def hidden_as_repost(number: str, links: list[Link], decisions: dict[str, dict[str, str]]) -> bool:
    """With ``filters.hide_reposts_of_not_interested``: whether a twin or re-post of a posting you
    marked not interested is hidden like it. Not when you made a decision on this posting itself,
    or are following another posting of the same job (applied, interview, offer or watching)."""
    if number in decisions:
        return False
    statuses = {decisions[link.control_number]["status"] for link in links if link.control_number in decisions}
    return "not_interested" in statuses and not statuses & (ACTIVE_STATUSES | {"watching"})


def iso_date(value: Any) -> str:
    """A ``YYYY-MM-DD`` date from a hand-edited cell, or "" when it isn't one."""
    text = str(value or "").strip().partition("T")[0]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def _applied_on(row: dict[str, Any]) -> str:
    """The date you applied. Files written before ``applied_on`` existed only have
    ``decided_on``, which for a row still marked applied is the day you applied."""
    applied = iso_date(row.get("applied_on"))
    if not applied and str(row.get("status") or "").strip().lower() == "applied":
        applied = iso_date(row.get("decided_on"))
    return applied


def load_decisions(path: Path) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Read your decisions (applied, interview, not interested, ...), keyed by control number."""
    decisions: dict[str, dict[str, str]] = {}
    warnings: list[str] = []
    if not path.is_file():
        return decisions, warnings
    with path.open(newline="", encoding="utf-8-sig") as f:
        for line, row in enumerate(csv.DictReader(f), start=2):
            number = str(row.get("control_number") or "").strip()
            status = _status_key(str(row.get("status") or ""))
            if not number and not status:
                continue
            if not number.isdigit() or status not in DECISION_STATUSES:
                warnings.append(f"{path.name} line {line}: needs a numeric control_number and a status of "
                                + ", ".join(sorted(DECISION_STATUSES)))
                continue
            decisions[number] = {"status": status, "note": str(row.get("note") or "").strip(),
                                 "title": plain_text(row.get("title")).strip(),
                                 "agency": plain_text(row.get("agency")).strip(),
                                 "applied_on": _applied_on(row), "decided_on": iso_date(row.get("decided_on"))}
    return decisions, warnings


DECISION_ALIASES = {"not_interested": "not_interested", "not": "not_interested", "no": "not_interested",
                    "ni": "not_interested", "hide": "not_interested", "watch": "watching", "watching": "watching",
                    "applied": "applied", "apply": "applied",
                    "interview": "interview", "interviewing": "interview", "interviewed": "interview",
                    "offer": "offer", "offered": "offer",
                    "rejected": "rejected", "reject": "rejected", "not_referred": "rejected",
                    "not_selected": "rejected",
                    "withdrawn": "withdrawn", "withdraw": "withdrawn", "withdrew": "withdrawn",
                    "cancelled": "cancelled", "canceled": "cancelled", "cancel": "cancelled",
                    "posting_cancelled": "cancelled", "posting_canceled": "cancelled",
                    "clear": "clear", "remove": "clear", "undo": "clear"}
STATUS_HELP = ", ".join(STATUS_ORDER) + " or clear"
DECISION_COLUMNS = ["control_number", "status", "note", "title", "agency", "applied_on", "decided_on"]


def status_label(status: str) -> str:
    """"not interested", "cancelled by agency", or the status itself."""
    return STATUS_LABELS.get(status, status.replace("_", " "))


def _status_key(value: str) -> str:
    """A status as typed ("Not interested", "not-interested") in the form the lists above use."""
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def normalize_status(value: str) -> str:
    """'not interested', 'not-interested' and 'NI' all mean not_interested; 'clear' removes a decision."""
    key = _status_key(value)
    if key not in DECISION_ALIASES:
        raise ValueError(f"unknown status \"{value}\"; use {STATUS_HELP}")
    return DECISION_ALIASES[key]


CONTROL_NUMBER_HELP = "the control number is the number in the job's USAJOBS link, e.g. 812345600"
BACKUP_SUFFIX = ".bak"


def backup_path(path: Path) -> Path:
    """``job_decisions.csv.bak``: the decisions file as it was before ``decide`` last changed it."""
    return path.with_name(path.name + BACKUP_SUFFIX)


def _read_decision_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """The file's columns (with any of ours it lacks added) and its rows, as written."""
    columns = list(DECISION_COLUMNS)
    if not path.is_file():
        return columns, []
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        columns = list(reader.fieldnames or columns)
        rows = [dict(row) for row in reader]
    for required in DECISION_COLUMNS:
        if required not in columns:
            columns.append(required)
    return columns, rows


def _write_decision_rows(path: Path, columns: list[str], rows: list[dict[str, str]]) -> None:
    """Replace the file in one step, keeping the version it replaces as ``backup_path(path)``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(rows)
    if path.is_file():
        backup = backup_path(path)
        copy = backup.with_name(f".{backup.name}.tmp")
        copy.write_bytes(path.read_bytes())
        copy.replace(backup)
    tmp.replace(path)


def save_decisions(path: Path, numbers: Sequence[str], status: str, note: str = "",
                   jobs: Mapping[str, Mapping[str, Any]] | None = None, today: date | None = None,
                   applied_on: date | None = None) -> dict[str, dict[str, str] | None]:
    """Add, replace or (with status "clear") remove the decision row for each control
    number, keeping the file's other rows and columns. The file is read once and written
    once, and the version it replaces is kept as ``<file>.bak``; clearing numbers that have
    no decision writes nothing. Returns each number's replaced row, or None.

    ``jobs`` gives each number's ``title`` and ``agency`` where known. ``decided_on`` is the
    day of the latest change. ``applied_on`` is set the day a job is marked applied and
    carried over through later changes (interview, rejected, ...). Pass ``applied_on`` for
    an application made before you started tracking it. With no new note, the previous
    note is kept."""
    numbers = list(dict.fromkeys(str(number).strip() for number in numbers))
    if not all(number.isdigit() for number in numbers):
        raise ValueError(CONTROL_NUMBER_HELP)
    status = normalize_status(status)
    columns, rows = _read_decision_rows(path)
    previous: dict[str, dict[str, str] | None] = dict.fromkeys(numbers)
    kept = []
    for row in rows:
        number = str(row.get("control_number") or "").strip()
        if number in previous:
            previous[number] = row
        else:
            kept.append(row)
    if not numbers or (status == "clear" and not any(previous.values())):
        return previous
    if status != "clear":
        today = today or date.today()
        for number in numbers:
            old = previous[number] or {}
            job = (jobs or {}).get(number) or {}
            applied = applied_on.isoformat() if applied_on else _applied_on(old)
            if not applied and status == "applied":
                applied = today.isoformat()
            row = {"control_number": number, "status": status,
                   "note": note.strip() or str(old.get("note") or ""),
                   "title": plain_text(job.get("title") or old.get("title")),
                   "agency": plain_text(job.get("agency") or old.get("agency")),
                   "applied_on": applied, "decided_on": today.isoformat()}
            kept.append({key: value for key, value in row.items() if key in columns})
    _write_decision_rows(path, columns, kept)
    return previous


def save_decision(path: Path, number: str, status: str, note: str = "", title: str = "",
                  today: date | None = None, agency: str = "", applied_on: date | None = None) -> dict[str, str] | None:
    """Add, replace or (with status "clear") remove one decision row; see ``save_decisions``.
    Returns the row it replaced."""
    number = number.strip()
    return save_decisions(path, [number], status, note, {number: {"title": title, "agency": agency}},
                          today=today, applied_on=applied_on)[number]


LIST_NAMES = {"match": "match", "watch": "watch list", "near_miss": "near miss", "closing_soon": "closing soon"}


def listed_postings(summary: Mapping[str, Any]) -> list[dict[str, str]]:
    """Every posting a run listed, from its ``usajobs_last_run.json``: matches, the watch
    list and near misses in report order, then any closing-soon posting not already named.
    Each is ``{"control_number", "title", "agency", "list"}``. Runs that predate
    ``near_miss_control_numbers`` name only their top five near misses."""
    found: dict[str, dict[str, str]] = {}

    def add(entry: Any, name: str) -> None:
        details = entry if isinstance(entry, Mapping) else {"control_number": entry}
        number = str(details.get("control_number") or "").strip()
        if number and number not in found:
            found[number] = {"control_number": number, "title": plain_text(details.get("title")).strip(),
                             "agency": plain_text(details.get("agency")).strip(),
                             "list": name if name in LIST_NAMES else "closing_soon"}

    def items(key: str) -> list[Any]:
        value = summary.get(key)
        return value if isinstance(value, list) else []

    for key, name in (("matches", "match"), ("watch_list", "watch"), ("top_near_misses", "near_miss"),
                      ("near_miss_control_numbers", "near_miss")):
        for entry in items(key):
            add(entry, name)
    for entry in items("closing_soon_jobs"):
        add(entry, str(entry.get("list") or "") if isinstance(entry, Mapping) else "")
    return list(found.values())


UNREADABLE_SUFFIX = ".unreadable"


def read_history(path: Path) -> tuple[dict[str, Any] | None, str]:
    """``(history, state)`` where state is "found", "missing" or "unreadable".

    A missing file is a normal first run (or an evicted Actions cache). An unreadable
    one is not, so runs say so instead of quietly starting over."""
    if not path.exists():
        return None, "missing"
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "unreadable"
    if not isinstance(history, dict) or not isinstance(history.get("jobs"), dict):
        return None, "unreadable"
    return history, "found"


def load_history(path: Path) -> dict[str, Any] | None:
    return read_history(path)[0]


def baseline_text(state: str, history_name: str = HISTORY_NAME) -> str:
    """Why a run is a baseline, for reports and the digest."""
    if state == "unreadable":
        return (f"the earlier history file couldn't be read, so this run starts over and nothing is flagged NEW "
                f"(the unreadable copy is kept as {history_name}{UNREADABLE_SUFFIX})")
    return "there is no earlier history yet, so nothing is flagged NEW"


def incomplete_text(failed: list[str]) -> str:
    """Why an incomplete run's lists may be short."""
    shown = ", ".join(failed[:5]) + (f" and {len(failed) - 5} more" if len(failed) > 5 else "")
    return (f"Incomplete run: {len(failed)} {'search' if len(failed) == 1 else 'searches'} failed after retries "
            f"({shown}). Postings only those searches find are missing from this run, and nothing is "
            "reported as dropped. The next run searches them again.")


def decision_text(decision: Mapping[str, str] | None) -> str:
    """Your decision with its note and application date, "applied (GS-14; applied 2026-09-01)", or ""."""
    if not decision:
        return ""
    label = status_label(decision["status"])
    details = [decision["note"]] if decision.get("note") else []
    # Kept after an application ends (rejected, withdrawn, cancelled), so the history stays complete.
    if decision.get("applied_on"):
        details.append(f"applied {decision['applied_on']}")
    return f"{label} ({'; '.join(details)})" if details else label


@dataclass
class RunView:
    matches: list[ReviewResult]
    watch: list[ReviewResult]
    near: list[ReviewResult]
    hidden: list[ReviewResult]
    dropped: list[dict[str, Any]]
    flags: dict[str, list[str]]
    decisions: dict[str, dict[str, str]]
    baseline: bool
    history: dict[str, Any]
    history_state: str = "missing"
    # AI fit level by control number, filled in by the optional fit notes.
    fits: dict[str, str] = field(default_factory=dict)
    # With several resume versions, the one the AI judged each posting by.
    fit_resumes: dict[str, str] = field(default_factory=dict)
    # The AI's two- or three-sentence summary, for the Word and HTML reports.
    fit_summaries: dict[str, str] = field(default_factory=dict)
    # Requirements the resume does not show or shows unclearly, as one line.
    fit_gaps: dict[str, str] = field(default_factory=dict)
    # The first requirement the resume does not show (or shows unclearly), for short messages.
    fit_main_gaps: dict[str, str] = field(default_factory=dict)
    # The AI's own level when its requirement checklist lowered it.
    fit_lowered: dict[str, str] = field(default_factory=dict)
    # Days until each CLOSING SOON posting closes (0 = closes today).
    closing_days: dict[str, int] = field(default_factory=dict)
    closing_soon_days: int = CLOSING_SOON_DAYS
    # CLOSING SOON postings from earlier runs that are older than the search window, so not in
    # this run's results (see ``closing_beyond_window``), soonest first.
    closing_from_history: list[dict[str, Any]] = field(default_factory=list)
    # Searches that failed after their retries; non-empty means an incomplete run.
    failed_searches: list[str] = field(default_factory=list)
    # Your applications (see ``applications``), empty when report.applications is off.
    applications: list[dict[str, Any]] = field(default_factory=list)
    # Twins and re-posts of each posting, by control number (see reposts.py).
    same_job: dict[str, list[Link]] = field(default_factory=dict)
    # Postings hidden as twins or re-posts of ones you marked not interested
    # (filters.hide_reposts_of_not_interested), counted apart from ``hidden``.
    hidden_reposts: list[ReviewResult] = field(default_factory=list)

    def list_of(self, result: ReviewResult) -> str:
        """The list a posting landed on: "hidden", "match", "watch" or "near_miss", else "excluded"."""
        for name, items in (("hidden", [*self.hidden, *self.hidden_reposts]), ("match", self.matches),
                            ("watch", self.watch), ("near_miss", self.near)):
            if any(r is result for r in items):
                return name
        return "excluded"

    def fit_text(self, result: ReviewResult) -> str:
        number = job_id(result.job)
        label = FIT_LABELS.get(self.fits.get(number, ""), "")
        if not label:
            return ""
        notes = []
        if self.fit_lowered.get(number):
            notes.append(f"AI said {FIT_LABELS.get(self.fit_lowered[number], self.fit_lowered[number])}")
        if self.fit_resumes.get(number):
            notes.append(f"resume: {self.fit_resumes[number]}")
        return f"{label} ({'; '.join(notes)})" if notes else label

    def fit_gap_text(self, result: ReviewResult) -> str:
        return self.fit_gaps.get(job_id(result.job), "")

    def same_job_text(self, result: ReviewResult) -> str:
        """'also posted as #812345602' or 're-posted (earlier #812345600, you marked it not
        interested)': other postings of the same job, or "" when there are none."""
        links = self.same_job.get(job_id(result.job), [])
        return links_text(links, {link.control_number: status_label(self.decisions[link.control_number]["status"])
                                  for link in links if link.control_number in self.decisions})

    def rank_by_fit(self) -> None:
        """Sort each list by AI fit level, keeping the current order within a level.
        Nothing is removed: low fits move to the bottom of their list."""
        def key(result: ReviewResult) -> int:
            return FIT_RANK.get(self.fits.get(job_id(result.job), ""), FIT_RANK[""])

        self.matches = sorted(self.matches, key=key)
        self.watch = sorted(self.watch, key=key)
        self.near = sorted(self.near, key=key)

    def flag_text(self, result: ReviewResult, *, same_job: bool = False) -> str:
        """"NEW, CLOSING SOON", followed with ``same_job`` by other postings of the same job:
        "NEW; also posted as #812345602"."""
        text = ", ".join(self.flags.get(job_id(result.job), []))
        linked = self.same_job_text(result) if same_job else ""
        return "; ".join(part for part in (text, linked) if part)

    def your_status(self, result: ReviewResult) -> str:
        return decision_text(self.decisions.get(job_id(result.job)))

    def new_count(self, items: list[ReviewResult]) -> int:
        return sum("NEW" in self.flags.get(job_id(r.job), []) for r in items)

    def closing_soon(self) -> list[tuple[ReviewResult, str]]:
        """Listed postings flagged CLOSING SOON with the list each is on, soonest first.
        Postings older than the search window are in ``closing_from_history``."""
        seen: set[str] = set()
        found = []
        for name, items in (("match", self.matches), ("watch", self.watch), ("near_miss", self.near)):
            for r in items:
                number = job_id(r.job)
                if number in self.closing_days and number not in seen:
                    seen.add(number)
                    found.append((r, name))
        return sorted(found, key=lambda pair: self.closing_days[job_id(pair[0].job)])

    def closing_soon_count(self) -> int:
        return len(self.closing_soon()) + len(self.closing_from_history)

    def active_applications(self) -> list[dict[str, Any]]:
        """Applications in progress, longest wait first."""
        return [app for app in self.applications if app["active"]]


# Lists whose postings are reported dropped when they leave the results.
REPORTED_LISTS = ("match", "watch", "near_miss")


def was_listed(entry: Mapping[str, Any]) -> bool:
    """Whether a history entry was ever on one of your lists, or hidden by a decision. An entry
    from before 0.5.4 has no ``listed`` value, so only the list of its last run tells."""
    return bool(entry.get("listed")) or entry.get("list") in (*REPORTED_LISTS, "hidden")
# Lists that keep their CLOSING SOON alert once a posting is older than the search window,
# along with postings you marked watching.
CLOSING_HISTORY_LISTS = ("match", "watch")


def _day(value: Any) -> date | None:
    """The date an ISO date or USAJOBS timestamp ("2026-11-30T23:59:59.9970") starts with, or None."""
    try:
        return date.fromisoformat(str(value or "").partition("T")[0])
    except ValueError:
        return None


def open_beyond_window(entry: Mapping[str, Any], today: date, posted_days: int | None) -> bool:
    """Whether a posting from history that is missing from this run's results is still open and
    left them only because it is older than the search window (``search.date_posted_days``).

    Its recorded close date must not have passed. One that left while still inside the window
    was taken down or no longer fits the searches, so it is reported dropped as before. History
    written before posting dates were recorded has none; there a future close date is enough."""
    closes = _day(entry.get("close_date"))
    if closes is None or closes < today:
        return False
    posted = _day(entry.get("posted_date"))
    if posted is None or posted_days is None:
        return True
    # A day early, since the search's cut-off time of day and time zone aren't documented.
    return (today - posted).days >= posted_days - 1


def closing_beyond_window(previous: Mapping[str, Any], numbers: set[str], decisions: dict[str, dict[str, str]],
                          today: date, window: int) -> list[dict[str, Any]]:
    """CLOSING SOON entries, soonest first, for postings in ``numbers`` (still open, but older than
    the search window) that close within ``window`` days: matches, watch-list postings, and any
    you marked watching. As for listed postings, an application in progress needs no reminder,
    and postings you hid stay hidden. Each entry holds what history recorded about the posting."""
    found = []
    for number in numbers:
        entry = previous[number]
        decision = decisions.get(number)
        status = decision["status"] if decision else ""
        closes = _day(entry.get("close_date"))
        if (closes is None or (closes - today).days > window or status in ACTIVE_STATUSES | HIDDEN_STATUSES
                or (entry.get("list") not in CLOSING_HISTORY_LISTS and status != "watching")):
            continue
        found.append({
            "control_number": number,
            "title": str(entry.get("title") or ""),
            "agency": str(entry.get("agency") or ""),
            "url": str(entry.get("url") or ""),
            "close_date": str(entry.get("close_date") or ""),
            "list": str(entry.get("list") or ""),
            "days_left": (closes - today).days,
            "flags": ["CLOSING SOON", *([status.upper()] if status else [])],
            "your_status": decision_text(decision),
            # The AI fit level from the last run that listed it, so delivery.hide_fit_levels applies.
            "ai_level": FIT_LABELS.get(str(entry.get("fit_level") or ""), ""),
            "older_than_search_window": True,
        })
    return sorted(found, key=lambda e: (e["days_left"], e["control_number"]))


def build_view(results: list[ReviewResult], config: dict[str, Any], history: dict[str, Any] | None,
               decisions: dict[str, dict[str, str]], today: date, run_marker: str,
               failed_searches: list[str] | None = None,
               statuses: Mapping[str, Mapping[str, str]] | None = None) -> RunView:
    """Sort a run's results into lists and compare them with the last run's history.

    ``failed_searches`` marks an incomplete run: postings those searches would have
    found are missing, so nothing is reported dropped, and the last run's postings
    carry its marker forward so the next full run can still report them dropped.
    ``statuses`` is each application's announcement status on USAJOBS (see ``applications``).

    A posting older than ``search.date_posted_days`` leaves the results while it is
    still open. It is not reported dropped until its recorded close date passes, and
    a match, watch-list posting or one you marked watching still gets CLOSING SOON.
    """
    partial = bool(failed_searches)
    hidden_ids = {number for number, d in decisions.items() if d["status"] in HIDDEN_STATUSES}
    # Twins and re-posts: the same job under other control numbers, in this run or its history.
    same_job = same_job_links([r.job for r in results], history, today)
    repost_ids = ({number for number, links in same_job.items() if hidden_as_repost(number, links, decisions)}
                  if config["filters"].get("hide_reposts_of_not_interested") else set())
    hidden = [r for r in results if job_id(r.job) in hidden_ids]
    hidden_reposts = [r for r in results if job_id(r.job) in repost_ids]
    hidden_ids |= repost_ids
    visible = [r for r in results if job_id(r.job) not in hidden_ids]
    matches = sorted((r for r in visible if r.kept), key=lambda r: r.score, reverse=True)
    watch = sorted((r for r in visible if is_watch_candidate(r, config)), key=lambda r: -r.score)
    watch_ids = {id(r) for r in watch}
    filters = config["filters"]
    near_floor = float(filters.get("near_miss_upper_salary_must_exceed") or 0)
    min_grade = filters.get("near_miss_min_gs_grade")
    near = near_misses([r for r in visible if id(r) not in watch_ids
                        and clears_near_miss_floor(r.job, near_floor, min_grade)])

    lists: dict[str, str] = {}
    for name, items in (("match", matches), ("watch", watch), ("near_miss", near)):
        for r in items:
            lists.setdefault(job_id(r.job), name)

    previous = (history or {}).get("jobs", {})
    baseline = history is None
    window = config["report"]["closing_soon_days"]
    flags: dict[str, list[str]] = {}
    closing_days: dict[str, int] = {}
    for r in results:
        number = job_id(r.job)
        tags = []
        if not baseline and (number not in previous
                             or (number in lists and not was_listed(previous[number]))):
            tags.append("NEW")
        if lists.get(number) == "watch" and own_agency_rule(r.job, config):
            tags.append(OWN_AGENCY_FLAG)
        if needs_eligibility_check(r):
            tags.append(VERIFY_ELIGIBILITY_FLAG)
        closes = close_date(r.job)
        decision = decisions.get(number)
        # A posting with an application in progress needs no deadline reminder.
        if (closes is not None and 0 <= (closes - today).days <= window
                and not (decision and decision["status"] in ACTIVE_STATUSES)):
            tags.append("CLOSING SOON")
            closing_days[number] = (closes - today).days
        if decision and decision["status"] not in HIDDEN_STATUSES:
            tags.append(decision["status"].upper())
        flags[number] = tags

    current_ids = {job_id(r.job) for r in results}
    previous_marker = (history or {}).get("run_marker")
    # Missing from this run only because they are older than the search window: still open.
    posted_days = (config.get("search") or {}).get("date_posted_days")
    still_open = {number for number, entry in previous.items()
                  if number not in current_ids and open_beyond_window(entry, today, posted_days)}
    dropped = []
    for number, entry in previous.items():
        if (not partial and number not in current_ids and number not in still_open
                and entry.get("list") in REPORTED_LISTS
                and entry.get("last_seen_run") == previous_marker and number not in hidden_ids):
            closes = _day(entry.get("close_date"))
            dropped.append({**{k: entry.get(k, "") for k in ("title", "agency", "list", "close_date", "url")},
                            "control_number": number,
                            "reason": "closed" if closes is not None and closes < today else "no longer listed"})

    jobs: dict[str, Any] = {}
    for number, entry in previous.items():
        if number in current_ids:
            continue
        last_seen = _day(entry.get("last_seen"))
        if last_seen is None:
            continue
        # Carry the marker forward so a later full run can still report the posting dropped:
        # after an incomplete run, or while it is open but older than the search window,
        # which keeps it in history until its close date passes.
        tracked = entry.get("last_seen_run") == previous_marker and (partial or number in still_open)
        if (today - last_seen).days <= HISTORY_KEEP_DAYS or (tracked and number in still_open):
            if tracked:
                entry = {**entry, "last_seen_run": run_marker}
            jobs[number] = entry
    for r in results:
        number = job_id(r.job)
        earlier = previous.get(number, {})
        listed = number in hidden_ids or number in lists or was_listed(earlier)
        jobs[number] = {
            "first_seen": earlier.get("first_seen", today.isoformat()),
            "last_seen": today.isoformat(),
            "last_seen_run": run_marker,
            "list": "hidden" if number in hidden_ids else lists.get(number, "excluded"),
            # Whether any run has shown it to you, so it is NEW only the first time.
            "listed": listed,
            "title": str(r.job.get("PositionTitle", "")),
            "agency": str(r.job.get("OrganizationName", "")),
            "close_date": str(r.job.get("ApplicationCloseDate", "")),
            "url": job_url(r.job),
            # Announcement number, organization, series, grade, locations and posted_date. The posting
            # date also tells a posting that aged out of the search window from one taken down early.
            **posting_facts(r.job),
        }
    new_history = {"version": 1, "run_marker": run_marker, "updated": today.isoformat(), "jobs": jobs}
    new_history[EARLIER_POSTINGS] = earlier_postings(history, jobs, decisions, today)
    in_run = {number: jobs[number]["list"] for number in current_ids}
    apps = (applications(decisions, today, jobs, in_run, statuses=statuses)
            if config["report"]["applications"] else [])
    return RunView(matches, watch, near, hidden, dropped, flags, decisions, baseline, new_history,
                   same_job=same_job, hidden_reposts=hidden_reposts,
                   closing_days=closing_days, closing_soon_days=window,
                   closing_from_history=closing_beyond_window(previous, still_open, decisions, today, window),
                   failed_searches=list(failed_searches or []), applications=apps)


def closes_in_text(days: int, closes: date) -> str:
    """How soon a CLOSING SOON posting closes: today, tomorrow, or the weekday and date."""
    if days <= 0:
        return "closes today"
    if days == 1:
        return "closes tomorrow"
    return f"closes {closes:%a %b} {closes.day}"


def _days_since(value: str, today: date) -> int | None:
    """Days from ``value`` to ``today``, or None when it isn't a date or is in the future (a typo)."""
    try:
        days = (today - date.fromisoformat(value)).days
    except ValueError:
        return None
    return days if days >= 0 else None


def applications(decisions: dict[str, dict[str, str]], today: date, jobs: Mapping[str, Any] | None = None,
                 in_run: Mapping[str, str] | None = None, stale_days: int = STALE_DAYS,
                 statuses: Mapping[str, Mapping[str, str]] | None = None) -> list[dict[str, Any]]:
    """Every decision that is an application: those in progress first, longest wait first
    (unknown application dates last), then ended ones, latest change first.

    Your decisions file is the only record of your application: USAJOBS doesn't share it, and a
    posting leaves the search results when it closes. ``jobs`` (run history) fills in a title
    or agency the file doesn't have, and ``in_run`` names the list each posting is on in this
    run. ``stale`` marks an application in progress with no update in ``stale_days``.
    ``statuses`` (from ``api.fetch_opening_status``) is the announcement's own status on
    USAJOBS, such as "Applications under review" or "Job canceled", by control number."""
    jobs = jobs or {}
    in_run = in_run or {}
    statuses = statuses or {}
    found = []
    for number, decision in decisions.items():
        status = decision["status"]
        if status not in ACTIVE_STATUSES | ENDED_STATUSES:
            continue
        seen = jobs.get(number) or {}
        applied_on = decision.get("applied_on") or ""
        last_update = decision.get("decided_on") or ""
        updated = _days_since(last_update, today)
        found.append({
            "control_number": number,
            "status": status,
            "active": status in ACTIVE_STATUSES,
            "title": decision.get("title") or plain_text(seen.get("title")).strip() or f"Control number {number}",
            "agency": decision.get("agency") or plain_text(seen.get("agency")).strip(),
            "applied_on": applied_on,
            "days_since_applied": _days_since(applied_on, today),
            "last_update": last_update,
            "days_since_update": updated,
            "stale": status in ACTIVE_STATUSES and updated is not None and updated >= stale_days,
            "note": decision.get("note") or "",
            "list": in_run.get(number, ""),
            "url": f"https://www.usajobs.gov/job/{number}",
            "usajobs_status": dict(statuses.get(number) or {}),
        })
    active = sorted((a for a in found if a["active"]), key=lambda a: (a["applied_on"] or "9999", a["control_number"]))
    ended = sorted((a for a in found if not a["active"]), key=lambda a: (a["last_update"], a["control_number"]),
                   reverse=True)
    return active + ended


STILL_LISTED = {"match": "still listed as a match", "watch": "still on the watch list",
                "near_miss": "still listed as a near miss"}


def _short_date(value: str, days: int | None) -> str:
    """"Nov 13", with the year when it isn't this year's (or the day count is unknown)."""
    day = date.fromisoformat(value)
    if days is not None and (day + timedelta(days=days)).year == day.year:
        return f"{day:%b} {day.day}"
    return f"{day:%b} {day.day}, {day.year}"


def _ago(days: int) -> str:
    return "today" if days == 0 else "1 day ago" if days == 1 else f"{days} days ago"


def usajobs_status_text(app: Mapping[str, Any]) -> str:
    """"USAJOBS: applications under review" from the announcement's status, or "" without one.
    When USAJOBS says the job was canceled and the application is still in progress, this says
    how to record it; your decision is never changed for you."""
    found = app.get("usajobs_status")
    status = " ".join(str(found.get("status") or "").split()) if isinstance(found, Mapping) else ""
    if not status:
        return ""
    text = f"USAJOBS: {status[:1].lower()}{status[1:]}"
    if usajobs_canceled(app) and str(app.get("control_number") or "").isdigit():
        text += f" (to record that: usajobs-monitor decide {app['control_number']} cancelled)"
    return text


def usajobs_canceled(app: Mapping[str, Any]) -> bool:
    """USAJOBS says the announcement was canceled, and you haven't recorded that yet."""
    found = app.get("usajobs_status")
    status = str(found.get("status") or "").lower() if isinstance(found, Mapping) else ""
    return "cancel" in status and app.get("status") in ACTIVE_STATUSES


def application_text(app: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """``(flags, facts)`` for one application in the digest and reports, for example
    ``(["APPLIED", "NO UPDATE IN 34 DAYS"], ["Agency", "applied Oct 20 (34 days ago)", "still listed as a match"])``.
    The note is left to the caller: chat messages leave it out."""
    days = app.get("days_since_applied")
    updated = app.get("days_since_update")
    flags = [str(app.get("status") or "").upper()]
    if app.get("stale") and updated is not None:
        flags.append(f"NO UPDATE IN {updated} DAYS")
    if usajobs_canceled(app):
        flags.append("JOB CANCELED")
    facts = [app["agency"]] if app.get("agency") else []
    if app.get("applied_on"):
        when = _short_date(app["applied_on"], days)
        facts.append(f"applied {when} ({_ago(days)})" if days is not None else f"applied {when}")
    else:
        facts.append("applied date unknown (record it with decide --applied-on)")
    if app.get("last_update") and app["last_update"] != app.get("applied_on") and updated is not None:
        facts.append(f"last update {_short_date(app['last_update'], updated)} ({_ago(updated)})")
    if app.get("list") in STILL_LISTED:
        facts.append(STILL_LISTED[app["list"]])
    if usajobs_status_text(app):
        facts.append(usajobs_status_text(app))
    return [flag for flag in flags if flag], facts


def decision_lines(decisions: dict[str, dict[str, str]], today: date, stale_days: int = STALE_DAYS,
                   statuses: Mapping[str, Mapping[str, str]] | None = None) -> list[str]:
    """``decide`` with no arguments: counts by status, then active applications with
    days since applying and since the last update (marked when there's been none in
    ``stale_days``) and, with ``statuses``, the announcement's status on USAJOBS, then
    everything else."""
    if not decisions:
        return []
    counts = {status: 0 for status in STATUS_ORDER}
    for decision in decisions.values():
        counts[decision["status"]] += 1
    lines = [", ".join(f"{count} {status.replace('_', ' ')}" for status, count in counts.items() if count)]

    def label(number: str, decision: dict[str, str]) -> str:
        what = ", ".join(part for part in (decision.get("title", ""), decision.get("agency", "")) if part)
        return f"{number:<12} {decision['status']:<15}" + (what or "(no title saved)")

    # Longest wait first; unknown application dates last.
    active = [app for app in applications(decisions, today, stale_days=stale_days, statuses=statuses)
              if app["active"]]
    if active:
        lines += ["", "Active applications:"]
    for app in active:
        number, decision = app["control_number"], decisions[app["control_number"]]
        applied, updated = app["days_since_applied"], app["days_since_update"]
        if applied is not None:
            facts = [f"applied {app['applied_on']} ({applied} days ago)"]
        elif app["applied_on"]:
            facts = [f"applied {app['applied_on']}"]  # a date in the future
        else:
            facts = ["applied date unknown (record it with --applied-on)"]
        if updated is not None and app["last_update"] != app["applied_on"]:
            facts.append(f"last update {app['last_update']} ({updated} days ago)")
        if app["stale"]:
            facts.append(f"NO UPDATE IN {updated} DAYS")
        if usajobs_status_text(app):
            facts.append(usajobs_status_text(app))
        if decision["note"]:
            facts.append(decision["note"])
        lines += [label(number, decision), " " * 13 + "; ".join(facts)]
    others = [(n, d) for n, d in decisions.items() if d["status"] not in ACTIVE_STATUSES]
    if others:
        lines += ["", "Other decisions:"]
    for number, decision in others:
        extra = [f"applied {decision['applied_on']}"] if decision.get("applied_on") else []
        if decision["note"]:
            extra.append(decision["note"])
        lines.append(label(number, decision) + (f"  {'; '.join(extra)}" if extra else ""))
    return lines
