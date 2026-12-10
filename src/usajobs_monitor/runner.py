"""Run a search into an isolated folder, validate it, then publish it.

A failed run never publishes, never overwrites the last good reports, and
never puts raw errors or tracebacks into anything meant for delivery.
"""

from __future__ import annotations

import csv
import errno
import hashlib
import http
import io
import json
import os
import re
import shutil
import socket
import ssl
import stat
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.error import HTTPError, URLError
from uuid import uuid4

from . import announcements, api
from .config import ConfigError, Settings
from .jobs import job_id
from .locking import LockBusy, exclusive_lock
from .reports import (
    CSV_NAME,
    EXCEL_NAME,
    FORMAT_FILES,
    HTML_NAME,
    ICS_NAME,
    SUMMARY_NAME,
    WORD_NAME,
    report_files,
    resume_pdfs,
    summary_entry,
    write_csv,
    write_excel,
    write_html,
    write_word,
)
from .ics import write_ics
from .review import review_job, target_agency_hit
from .tracking import (HISTORY_NAME, UNREADABLE_SUFFIX, RunView, build_view, incomplete_text, load_decisions,
                       read_history, watch_list_label)

SUMMARY = SUMMARY_NAME
HISTORY = HISTORY_NAME
LOCK_NAME = ".usajobs-run.lock"
RUNS_DIR = "runs"
RUN_ID_PATTERN = r"\d{8}T\d{6}Z-[a-f0-9]{12}"  # UTC start time, then a random suffix
DELIVERY_LAST_RUN = "usajobs_delivery_last_run.json"
FAILURE_MESSAGE = (
    "The USAJOBS search or report validation did not complete successfully. "
    "Review the local run and verify USAJOBS credentials, network access, and report write access. "
    "No previous reports are attached."
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".usajobs-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_json(path: Path, data: dict) -> None:
    atomic_write(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


@contextmanager
def run_lock(reports: Path) -> Iterator[None]:
    with exclusive_lock(reports / LOCK_NAME, "Another usajobs-monitor run is active."):
        yield


def new_run_dir(reports: Path) -> Path:
    root = reports / RUNS_DIR
    root.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:12]
    result = root / run_id
    result.mkdir(mode=0o700)
    return result


def run_search(settings: Settings, output_dir: Path, *, today: date | None = None) -> dict[str, Any]:
    """Search, review, and write reports, summary and new history into ``output_dir``.

    Reads the last published history and the decisions file, and writes nothing
    outside ``output_dir`` except new copies of your applications' announcements
    (see ``announcements``), which are never replaced. Raises on any failure;
    callers decide what to record.
    """
    config = settings.config
    started_at = datetime.now().astimezone()
    output_dir.mkdir(parents=True, exist_ok=True)
    resumes = resume_pdfs(settings.resume_folder)
    failed_searches: list[str] = []
    extra_found: dict[str, Any] = {}
    jobs, calls, search_warnings = api.search_all_jobs(config, failures=failed_searches, extra=extra_found)
    results = [review_job(job, config) for job in jobs]
    decisions, decision_warnings = load_decisions(settings.decisions_path)
    history, history_state = read_history(settings.history_path)
    day = today or date.today()
    # The USAJOBS status of each application in progress; one request, never fails the run.
    statuses, status_warnings = (announcements.opening_statuses(config, decisions, day)
                                 if config["report"]["applications"] else ({}, []))
    view = build_view(results, config, history, decisions, day,
                      started_at.isoformat(timespec="seconds"), failed_searches, statuses=statuses)
    view.history_state = history_state
    saved_announcements, copy_warnings = announcements.save_copies(
        settings, decisions, {job_id(r.job): r.job for r in results}, day, statuses, view.history["jobs"])
    decision_warnings += status_warnings + copy_warnings
    if history_state == "unreadable":
        decision_warnings.append(f"Job history: {settings.history_path.name} could not be read. This run is a new "
                                 f"baseline; the file is kept as {settings.history_path.name}{UNREADABLE_SUFFIX} "
                                 "when this run publishes.")
    # Fit notes come before the reports so their levels can show in them and, with
    # ai.rank, reorder each list.
    fit_notes = {"status": "off"}
    if (config.get("ai") or {}).get("fit_notes"):
        from .fit import run_fit_notes  # the optional AI add-on; never fails the search
        fit_notes = run_fit_notes(settings, view, output_dir, today or date.today())
        if config["ai"].get("rank") and view.fits:
            view.rank_by_fit()
            fit_notes["ranked"] = True
    fit_warnings = [f"Fit notes: {fit_notes['message']}"] if fit_notes.get("message") else []
    # History keeps each listed posting's fit level, so a closing-soon reminder for one that has
    # aged out of the search window still has it (delivery.hide_fit_levels uses it).
    for number, level in view.fits.items():
        if number in view.history["jobs"]:
            view.history["jobs"][number]["fit_level"] = level
    files = report_files(config)
    word, excel = output_dir / WORD_NAME, output_dir / EXCEL_NAME
    if WORD_NAME in files:
        write_word(word, results, config, resumes, calls, view, settings.decisions_path.name)
    if EXCEL_NAME in files:
        write_excel(excel, results, config, resumes, calls, view, settings.decisions_path)
    if HTML_NAME in files:
        write_html(output_dir / HTML_NAME, results, config, calls, view, settings.decisions_path.name)
    if CSV_NAME in files:
        write_csv(output_dir / CSV_NAME, results, view)
    if ICS_NAME in files:
        write_ics(output_dir / ICS_NAME, config, view, today or date.today())
    (output_dir / HISTORY).write_text(json.dumps(view.history, indent=2, sort_keys=True), encoding="utf-8")

    target_agencies = config["search"].get("target_agencies", [])
    summary = {
        "status": "ok",
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "report_title": config["report"]["title"],
        "jobs_reviewed": len(results),
        "usajobs_searches": calls,
        "matches_after_final_filters": len(view.matches),
        "target_agency_matches": sum(target_agency_hit(r.job, target_agencies) for r in view.matches),
        "near_misses_reported": len(view.near),
        "watch_list_count": len(view.watch),
        "watch_list_label": watch_list_label(config),
        "search_warnings": ([incomplete_text(failed_searches)] if failed_searches else [])
                           + search_warnings + decision_warnings + fit_warnings,
        "incomplete": bool(failed_searches),
        "failed_searches": failed_searches,
        "fit_notes": fit_notes,
        "history_baseline": view.baseline,
        "history_status": history_state,
        "new_since_last_run": {
            "matches": view.new_count(view.matches),
            "watch_list": view.new_count(view.watch),
            "near_misses": view.new_count(view.near),
        },
        "closing_soon": view.closing_soon_count(),
        "closing_soon_days": view.closing_soon_days,
        "closing_soon_jobs": closing_soon_entries(view),
        "applications_in_progress": view.active_applications(),
        "announcements_saved": saved_announcements,
        "dropped_since_last_run": view.dropped,
        "hidden_not_interested": len(view.hidden),
        # filters.hide_reposts_of_not_interested: twins and re-posts of postings you marked not interested.
        "hidden_reposts_of_not_interested": len(view.hidden_reposts),
        "matches": [summary_entry(r, view) for r in view.matches],
        "watch_list": [summary_entry(r, view, with_reasons=True) for r in view.watch],
        "top_near_misses": [summary_entry(r, view, with_reasons=True) for r in view.near[:5]],
        # Every near miss the reports list, for decide --listed; the entries above are only the top five.
        "near_miss_control_numbers": [job_id(r.job) for r in view.near],
        "resume_count": len(resumes),
        "report_files": files,
    }
    if extra_found:
        summary["extra_searches"] = extra_search_counts(extra_found, view)
    _add_report_paths(summary, output_dir)
    (output_dir / SUMMARY).write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    return summary


def extra_search_counts(found: dict[str, Any], view: RunView) -> dict[str, Any]:
    """What the extra searches by job series and agency added: postings each kind
    returned, how many of them no keyword search returned (``new_unique``), and
    where those new ones landed after the usual filters."""
    new = found["new"]

    def added(results: list) -> int:
        return sum(api.posting_key(r.job) in new for r in results)

    counts: dict[str, Any] = {kind: len(found[kind]) for kind in api.KIND_LABELS if kind in found}
    counts.update(new_unique=len(new), requests=found["requests"],
                  new_on_lists={"matches": added(view.matches), "watch_list": added(view.watch),
                                "near_misses": added(view.near)})
    return counts


def extra_searches_line(summary: dict[str, Any]) -> str:
    """One line on what the extra searches added, or "" when they didn't run."""
    counts = summary.get("extra_searches")
    if not isinstance(counts, dict):
        return ""
    found = [f"{counts[kind]} by {label}" for kind, label in api.KIND_LABELS.items() if kind in counts]
    lists = counts.get("new_on_lists") or {}
    landed = (f"{lists.get('matches', 0)} {'match' if lists.get('matches') == 1 else 'matches'}, "
              f"{lists.get('watch_list', 0)} on the watch list, "
              f"{lists.get('near_misses', 0)} {'near miss' if lists.get('near_misses') == 1 else 'near misses'}")
    return (f"Extra searches: postings found {', '.join(found)}; {counts.get('new_unique', 0)} not found by "
            f"any keyword search ({landed}); {counts.get('requests', 0)} "
            f"{'request' if counts.get('requests') == 1 else 'requests'}.")


def closing_soon_entries(view: RunView) -> list[dict]:
    """Every listed posting that closes within the window, soonest first, with those older
    than the search window (``older_than_search_window``) after listed ones closing the same
    day. Delivery leads with these, so a deadline is not hidden by the per-section limit."""
    listed = [{**summary_entry(r, view), "list": name, "days_left": view.closing_days[job_id(r.job)]}
              for r, name in view.closing_soon()]
    return sorted(listed + [dict(entry) for entry in view.closing_from_history], key=lambda e: e["days_left"])


def _add_report_paths(summary: dict, folder: Path) -> None:
    """Point ``word_briefing`` / ``excel_tracker`` (and their newer siblings) at ``folder``."""
    for key, name in (("word_briefing", WORD_NAME), ("excel_tracker", EXCEL_NAME),
                      ("html_digest", HTML_NAME), ("csv_export", CSV_NAME), ("ics_calendar", ICS_NAME)):
        if name in summary_report_files(summary):
            summary[key] = str(folder / name)
        else:
            summary.pop(key, None)


class RunInvalid(ValueError):
    """A run's summary or reports failed a check. The message is fixed text, safe to record."""


def summary_report_files(summary: dict) -> list[str]:
    """The reports a run wrote."""
    files = summary.get("report_files")
    if (not isinstance(files, list) or not files or len(set(files)) != len(files)
            or any(name not in FORMAT_FILES.values() for name in files)):
        raise RunInvalid("The run's report list is invalid.")
    return files


ZIP_MEMBERS = {WORD_NAME: "word/document.xml", EXCEL_NAME: "xl/workbook.xml"}


def validate_report_file(path: Path) -> None:
    """Raise ``ValueError`` unless ``path`` is a readable report of its kind."""
    if path.name in ZIP_MEMBERS:
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise RunInvalid("Report ZIP integrity check failed.")
            ET.fromstring(archive.read("[Content_Types].xml"))
            ET.fromstring(archive.read(ZIP_MEMBERS[path.name]))
    elif path.name == HTML_NAME:
        if not path.read_text(encoding="utf-8").lstrip().lower().startswith("<!doctype html>"):
            raise RunInvalid("The HTML digest is not an HTML document.")
    elif path.name == CSV_NAME:
        header = next(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))), [])
        if header[:2] != ["List", "Score"]:
            raise RunInvalid("The CSV export has an unexpected header.")
    elif path.name == ICS_NAME:
        data = path.read_bytes()
        if not (data.startswith(b"BEGIN:VCALENDAR\r\n") and data.endswith(b"END:VCALENDAR\r\n")):
            raise RunInvalid("The calendar file is not an iCalendar file.")
    else:
        raise RunInvalid("Unknown report file.")


def validate_reports(run_dir: Path, started_at: datetime | None = None) -> dict:
    summary_path = run_dir / SUMMARY
    if summary_path.is_symlink():
        raise RunInvalid("Summary must be a regular file.")
    summary = json.loads(summary_path.read_text())
    if not isinstance(summary, dict) or summary.get("status") != "ok":
        raise RunInvalid("Search did not report success.")
    try:
        start = datetime.fromisoformat(summary["started_at"]).astimezone()
        finish = datetime.fromisoformat(summary["finished_at"]).astimezone()
    except (KeyError, TypeError, ValueError):
        raise RunInvalid("Run timestamps are missing or invalid.") from None
    for key in ("jobs_reviewed", "usajobs_searches", "matches_after_final_filters", "target_agency_matches"):
        if type(summary.get(key)) is not int or summary[key] < 0:
            raise RunInvalid("Run counts are missing or invalid.")
    if not isinstance(summary.get("matches"), list) or any(not isinstance(m, dict) for m in summary["matches"]):
        raise RunInvalid("Run matches are invalid.")
    if len(summary["matches"]) != summary["matches_after_final_filters"]:
        raise RunInvalid("Match count does not agree with report summary.")
    now = datetime.now(timezone.utc)
    if finish < start or finish.timestamp() > now.timestamp() + 2:
        raise RunInvalid("Invalid run timestamps.")
    if started_at is not None and start.timestamp() < started_at.timestamp() - 2:
        raise RunInvalid("Summary belongs to an earlier run.")
    for name in summary_report_files(summary):
        p = run_dir / name
        if p.is_symlink() or not p.is_file() or not p.stat().st_size:
            raise RunInvalid("A report is missing or is not a regular file.")
        if started_at is not None and p.stat().st_mtime < started_at.timestamp() - 2:
            raise RunInvalid("A report belongs to an earlier run.")
        validate_report_file(p)
    summary["started_at"] = start.isoformat(timespec="seconds")
    summary["finished_at"] = finish.isoformat(timespec="seconds")
    return summary


def prepare_manifest(run_dir: Path, summary: dict, *, failure: bool = False) -> dict:
    summary["run_id"] = run_dir.name
    files = [] if failure else summary_report_files(summary)
    if not failure:
        _add_report_paths(summary, run_dir)
    write_json(run_dir / SUMMARY, summary)
    manifest = {
        "version": 1, "run_id": run_dir.name, "status": summary["status"],
        "finished_at": summary["finished_at"], "summary_sha256": sha256(run_dir / SUMMARY),
        "attachments": [{"name": n, "sha256": sha256(run_dir / n)} for n in files],
        "failure_message": FAILURE_MESSAGE if failure else "", "preview_only": False,
    }
    write_json(run_dir / "manifest.json", manifest)
    return manifest


def publish_latest(run_dir: Path, reports: Path, summary: dict) -> None:
    # Publish JSON last, so its run_id marks a complete set of copied reports.
    for name in summary_report_files(summary):
        atomic_write(reports / name, (run_dir / name).read_bytes())
    # Job history drives NEW/dropped flags; it advances only with a validated run.
    history = run_dir / HISTORY
    if history.is_file() and not history.is_symlink():
        published = reports / HISTORY
        if summary.get("history_status") == "unreadable" and published.is_file() and not published.is_symlink():
            atomic_write(reports / (HISTORY + UNREADABLE_SUFFIX), published.read_bytes())
        atomic_write(published, history.read_bytes())
    # Fit notes (optional AI add-on) and their cache advance the same way.
    from .fit import FIT_CACHE_NAME, FIT_NOTES_NAME
    for name in (FIT_NOTES_NAME, FIT_CACHE_NAME):
        source = run_dir / name
        if source.is_file() and not source.is_symlink():
            atomic_write(reports / name, source.read_bytes())
    latest = dict(summary)
    _add_report_paths(latest, reports)
    write_json(reports / SUMMARY, latest)


def error_chain(exc: BaseException) -> list[BaseException]:
    """``exc`` and the errors behind it, outermost first, as a traceback shows them."""
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and not any(current is seen for seen in chain) and len(chain) < 10:
        chain.append(current)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return chain


def _is_timeout(error: BaseException) -> bool:
    reason = error.reason if isinstance(error, URLError) else None
    return isinstance(error, TimeoutError) or isinstance(reason, TimeoutError)


NETWORK_ERRORS = (URLError, ConnectionError, socket.gaierror, ssl.SSLError)


def _http_hint(code: int) -> str:
    if code in (401, 403):
        return "Check USAJOBS_EMAIL and USAJOBS_API_KEY."
    if code == 429:
        return "USAJOBS is limiting requests; try again later."
    if 500 <= code < 600:
        return "USAJOBS had a server problem; try again later."
    if 300 <= code < 400:
        return "USAJOBS redirected the request, which is never followed."
    return "USAJOBS refused the request; check the search settings."


def failure_reason(exc: BaseException, stage: str = "search") -> dict[str, Any]:
    """Why a run failed, as a category and a short detail that are safe to save.

    Built from exception types, HTTP status codes and our own fixed messages,
    never an exception's text: that can hold an API response, which might echo
    a credential. ``stage`` is search (searching and writing reports), check
    (validating them) or publish.
    """
    chain = error_chain(exc)
    searches = next((e for e in chain if isinstance(e, api.SearchFailed)), None)
    count = f"{searches.failed} of {searches.attempted} searches failed" if searches else ""
    reason: dict[str, Any] = {"stage": stage}
    http_error = next((e for e in chain if isinstance(e, HTTPError)), None)
    network = next((e for e in chain if isinstance(e, NETWORK_ERRORS)), None)
    if http_error is not None:
        code = int(http_error.code)
        try:
            phrase = " " + http.HTTPStatus(code).phrase
        except ValueError:
            phrase = ""
        reason.update(category="api_http", http_status=code,
                      detail=f"The USAJOBS API answered HTTP {code}{phrase}. {_http_hint(code)}")
    elif any(_is_timeout(e) for e in chain):
        reason.update(category="timeout", detail="A request to the USAJOBS API timed out. Check the network "
                                                 "connection, or try again later.")
    elif network is not None:
        cause = network.reason if isinstance(network, URLError) else network
        name = type(cause).__name__ if isinstance(cause, BaseException) else type(network).__name__
        reason.update(category="network", detail=f"Could not reach the USAJOBS API ({name}). Check the network "
                                                  "connection, DNS, proxy or firewall.")
    elif isinstance(exc, ConfigError):
        # Each error starts with the setting it is about; only those names are kept.
        settings = ", ".join(dict.fromkeys(error.split(":", 1)[0] for error in exc.errors)) or "unknown"
        reason.update(category="config", detail=f"The config could not be used ({settings}).")
    elif searches is not None:
        cause = chain[-1]  # the first error, behind any wrapping
        if isinstance(cause, ValueError):
            reason.update(category="api_response",
                          detail=f"The USAJOBS API sent a reply that could not be read ({type(cause).__name__}).")
        else:
            kind = "" if cause is searches else f" ({type(cause).__name__})"
            reason.update(category="search", detail=f"{count}{kind}.")
    elif isinstance(exc, RunInvalid):
        reason.update(category="report_check", detail=str(exc))
    elif isinstance(exc, OSError):
        code = errno.errorcode.get(exc.errno or 0, "")
        name = f" on {Path(exc.filename).name}" if isinstance(exc.filename, (str, os.PathLike)) else ""
        reason.update(category="file", detail=f"A local file could not be read or written "
                                              f"({type(exc).__name__}{' ' + code if code else ''}{name}).")
    elif stage == "check":
        reason.update(category="report_check", detail=f"A report failed its check ({type(exc).__name__}).")
    else:
        reason.update(category="unexpected", detail=f"Unexpected error ({type(exc).__name__}).")
    if count and reason["category"] != "search":
        reason["detail"] += f" {count}."
    return reason


def execute_search(settings: Settings) -> tuple[Path, bool]:
    reports = settings.reports_dir
    run_dir = new_run_dir(reports)
    started = datetime.now(timezone.utc)
    stage = "search"
    try:
        run_search(settings, run_dir)
        stage = "check"
        summary = validate_reports(run_dir, started)
        prepare_manifest(run_dir, summary)
        stage = "publish"
        publish_latest(run_dir, reports, summary)
        return run_dir, True
    except Exception as exc:  # noqa: BLE001
        # Raw API responses and tracebacks may contain sensitive data. The run
        # records a fixed failure message and a safe reason, never the exception
        # text. Delivered failure notices use only the manifest's fixed message.
        summary = {
            "status": "error", "started_at": started.isoformat(timespec="seconds"),
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "error": FAILURE_MESSAGE, "failure": failure_reason(exc, stage),
        }
        prepare_manifest(run_dir, summary, failure=True)
        write_json(reports / SUMMARY, summary)
        return run_dir, False


def select_run(reports: Path, run_id: str) -> Path:
    if not re.fullmatch(RUN_ID_PATTERN, run_id):
        raise ValueError("Invalid run identifier.")
    root = (reports / RUNS_DIR).resolve()
    candidate = root / run_id
    if candidate.is_symlink() or not candidate.is_dir() or candidate.resolve().parent != root:
        raise ValueError("Unknown run identifier.")
    return candidate


Deliver = Callable[[Path], dict[str, Any]]
DELIVERED_OK = ("disabled", "preview", "accepted", "already_accepted")


def recorded_failure(run_dir: Path) -> dict | None:
    """The safe reason a failed run saved in its summary, if it has one."""
    try:
        failure = json.loads((run_dir / SUMMARY).read_text(encoding="utf-8")).get("failure")
    except (OSError, ValueError, AttributeError):
        return None
    return failure if isinstance(failure, dict) else None


def _is_junction(path: Path) -> bool:
    return bool(getattr(os.path, "isjunction", lambda _: False)(path))  # Windows; Python 3.12+


def _real_folder(path: Path) -> bool:
    """A directory itself, not a symbolic link or junction to one."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode) and not _is_junction(path)
    except OSError:
        return False


def _delivery_settled(run_dir: Path) -> bool:
    """True unless this run's delivery is in progress, pending, uncertain or failed.

    Reads the delivery lock, each channel's ``delivery-<channel>.json`` and the
    run's ``outcome.json``. Anything unreadable counts as not settled.
    """
    lock = run_dir / ".delivery.lock"
    if os.path.lexists(lock):
        try:
            if not stat.S_ISREG(os.lstat(lock).st_mode):
                return False
            with exclusive_lock(lock, "A sender holds this run's delivery lock."):
                pass
        except (LockBusy, OSError):
            return False
    try:
        for ledger in run_dir.glob("delivery-*.json"):
            if ledger.is_symlink() or not ledger.is_file():
                return False
            if json.loads(ledger.read_text(encoding="utf-8")).get("status") != "accepted":
                return False
        outcome = run_dir / "outcome.json"
        if os.path.lexists(outcome):
            if outcome.is_symlink() or not outcome.is_file():
                return False
            if json.loads(outcome.read_text(encoding="utf-8")).get("delivery_status") not in DELIVERED_OK:
                return False
    except (OSError, ValueError, AttributeError):
        return False
    return True


def prune_runs(reports: Path, keep: int, current: str) -> dict[str, int]:
    """Delete the oldest run folders so ``keep`` remain: ``current`` and the newest others.

    Only real folders directly in ``reports/runs`` with a run's name are deleted.
    Symbolic links are never followed or removed, and nothing is deleted when the
    runs folder itself is a link. ``current`` is never deleted. A run whose
    delivery is pending, uncertain or failed is kept, so ``deliver <run id>``
    can still retry it. Returns how many folders were deleted, kept for
    delivery, and could not be deleted.
    """
    result = {"deleted": 0, "kept_for_delivery": 0, "errors": 0}
    root = reports / RUNS_DIR
    if keep < 1 or not _real_folder(root):
        return result
    try:
        with os.scandir(root) as entries:
            names = sorted((entry.name for entry in entries if re.fullmatch(RUN_ID_PATTERN, entry.name)
                            and entry.is_dir(follow_symlinks=False) and not entry.is_symlink()),
                           reverse=True)  # run names start with their UTC start time: newest first
    except OSError:
        result["errors"] += 1
        return result
    # Two runs can start in the same second, so the current one is set aside rather than found by sorting.
    for name in [name for name in names if name != current][keep - 1:]:
        folder = root / name
        if not _real_folder(folder):
            continue
        if not _delivery_settled(folder):
            result["kept_for_delivery"] += 1
            continue
        try:
            shutil.rmtree(folder)  # removes links inside the folder without following them
            result["deleted"] += 1
        except OSError:
            result["errors"] += 1
    return result


def keep_runs(settings: Settings) -> int:
    """``report.keep_runs``: how many run folders to keep; 0 keeps them all."""
    value = (settings.config.get("report") or {}).get("keep_runs") or 0
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def run(settings: Settings, deliver: Deliver | None = None, *, deliver_run: str | None = None) -> tuple[int, dict]:
    """Full run under the lock. Returns ``(exit_code, outcome)``.

    ``deliver`` sends or previews a run (see ``delivery.deliver``); without one,
    delivery is "disabled". A failed run's outcome says why in ``search_failure``.
    After a successful new run, ``report.keep_runs`` deletes the oldest run folders.
    Exit codes: 0 ok, 1 search failed, 2 delivery not confirmed.
    """
    reports = settings.reports_dir
    with run_lock(reports):
        if deliver_run:
            run_dir = select_run(reports, deliver_run)
            success = json.loads((run_dir / "manifest.json").read_text())["status"] == "ok"
        else:
            run_dir, success = execute_search(settings)
        channels: dict[str, Any] = {}
        if deliver is None:
            delivery_status, delivery_message = "disabled", ""
        else:
            try:
                delivery = deliver(run_dir)
                delivery_status = delivery.get("status", "unknown")
                delivery_message = delivery.get("message", "")
                channels = delivery.get("channels", {})
            except Exception:  # noqa: BLE001
                # Delivery may have reached the server before failing. Preserve
                # search success and require review before another send.
                delivery_status = "unknown"
                delivery_message = "Delivery status could not be confirmed. Review this run's delivery record before retrying."
        outcome = {"run_id": run_dir.name, "search_status": "ok" if success else "error",
                   "delivery_status": delivery_status, "delivery_message": delivery_message,
                   "delivery_channels": channels,
                   "run_directory": str(run_dir)}
        failure = None if success else recorded_failure(run_dir)
        if failure:
            outcome["search_failure"] = failure
        keep = keep_runs(settings)
        if success and not deliver_run and keep:
            try:
                outcome["runs_pruned"] = prune_runs(reports, keep, run_dir.name)
            except Exception:  # noqa: BLE001
                # Cleaning up old runs must never fail a run that worked.
                outcome["runs_pruned"] = {"deleted": 0, "kept_for_delivery": 0, "errors": 1}
        write_json(run_dir / "outcome.json", outcome)
        update_latest = not deliver_run
        if deliver_run:
            try:
                update_latest = (delivery_status != "preview"
                                 and json.loads((reports / SUMMARY).read_text()).get("run_id") == run_dir.name)
            except (OSError, ValueError, AttributeError):
                update_latest = False
        if update_latest:
            write_json(reports / DELIVERY_LAST_RUN, outcome)
    if not success:
        return 1, outcome
    return (0 if delivery_status in DELIVERED_OK else 2), outcome
