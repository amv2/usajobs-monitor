"""Command line: ``usajobs-monitor init | run | deliver | search | decide | fit | mcp | check-config |
profiles | credentials | pay-table``."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

from . import __version__
from .config import DEFAULT_CONFIG_NAME, ConfigError, load_settings


def _print_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)


def cmd_check_config(args: argparse.Namespace) -> int:
    settings = load_settings(args.config, require_credentials=False)
    _print_warnings(settings.warnings)
    try:
        from .config import resolve_credentials
        resolve_credentials(dict(settings.config))
        credentials = "found"
    except ConfigError as exc:
        credentials = "missing (" + "; ".join(exc.errors) + ")"
    search = settings.config["search"]
    keywords = len(search["target_role_keywords"]) + len(search["search_only_keywords"])
    per_keyword = len(search["locations"]) + (1 if search["include_remote_jobs"] else 0)
    print(f"Config OK: {settings.config_path}")
    print(f"  Credentials: {credentials}")
    print(f"  Searches per run: {keywords * per_keyword} ({keywords} keywords x {per_keyword} locations)")
    from .api import KIND_LABELS, extra_search_codes
    extra = extra_search_codes(search)
    if extra:
        kinds = " and ".join(f"by {KIND_LABELS[kind]} ({codes.replace(';', ', ')})" for kind, codes in extra.items())
        print(f"  Extra searches per run: {len(extra) * per_keyword} ({kinds}, each x {per_keyword} locations)")
    print(f"  Reports folder: {settings.reports_dir}")
    print(f"  Decisions file: {settings.decisions_path}"
          + ("" if settings.decisions_path.is_file() else " (not created yet)"))
    from .config import target_label
    target = target_label(settings.config)
    if target:
        resolved = settings.config["target"]["resolved"]
        print(f"  Pay target: {target}")
        for key, value in resolved["applied"].items():
            shown = f"${value:,}" if isinstance(value, int) and "salary" in key else json.dumps(value)
            print(f"    filters.{key} = {shown}")
        for key in resolved["overridden"]:
            print(f"    filters.{key}: set in your config, so the target value is not used")
    eligibility = settings.config["eligibility"]
    from .presets import preset_labels
    if preset_labels(settings.config):
        print(f"  Applicant type: {'; '.join(preset_labels(settings.config))}")
        for key, value in eligibility.get("resolved_presets", {}).items():
            print(f"    eligibility.{key} = {json.dumps(value)}")
    from .reports import REPORT_LABELS, report_files
    print("  Reports: " + ", ".join(REPORT_LABELS[name] for name in report_files(settings.config)))
    print("  " + _ai_status(settings))
    from .delivery import check_channels
    channels = check_channels(settings.config)
    if not channels:
        print("  Delivery: none configured (reports stay in the reports folder)")
    for name, state in channels:
        print(f"  Delivery {name}: {state}")
    return 0


def _ai_status(settings) -> str:
    """One line on the optional AI add-on. Reads the resume's name, never its text."""
    ai = settings.config["ai"]
    if not ai["fit_notes"]:
        return "AI fit notes: off"
    from .resume_text import ResumeError, find_resumes
    try:
        resume = ", ".join(path.name for path in find_resumes(settings.ai_resume, settings.resume_folder))
    except ResumeError as exc:
        resume = f"not found ({exc})"
    provider = f"{ai['provider']} {ai['model']}" if ai["model"] and ai["provider"] != "command" else ai["provider"]
    sending = "allowed" if ai["send_resume"] else "not allowed (set ai.send_resume = true)"
    line = f"AI fit notes: on ({provider}); resume: {resume}; sending it to the provider: {sending}"
    if ai["resume_choice"] == "match" and "," in resume:
        line += "; one version per posting where one clearly fits (ai.resume_choice = \"match\")"
    from .config import AI_ALLOW_ENV, ai_provider_allowance, ai_provider_allowed
    if not ai_provider_allowed(ai, os.environ):
        line += f"; this computer: not allowed yet (set {AI_ALLOW_ENV}={shlex.quote(ai_provider_allowance(ai))})"
    if ai["provider"] == "openai":
        from .config import openai_host, openai_is_local
        host = openai_host(ai["base_url"])
        line += f"; server: {host}"
        if openai_is_local(host) and not ai["api_key_env"]:
            return line + " (on this computer, no API key)"
    if ai["provider"] in ("anthropic", "openai"):
        from . import keychain
        line += f"; {ai['api_key_env']}: " + ("found" if keychain.environment().source(ai["api_key_env"]) else "missing")
    from .config import AI_PRESETS
    preset = AI_PRESETS.get(ai["provider"]) or {}
    if preset.get("token_env"):
        from . import keychain
        source = keychain.environment().source(preset["token_env"])
        line += f"; {preset['token_env']}: " + (f"found ({source})" if source
                                                 else f"not set, so it uses {preset['program']}'s own sign-in")
    return line


def cmd_search(args: argparse.Namespace) -> int:
    from .runner import run_search

    settings = load_settings(args.config)
    _print_warnings(settings.warnings)
    output = (args.output_dir or settings.reports_dir).resolve()
    try:
        summary = run_search(settings, output)
    except Exception as exc:  # noqa: BLE001
        from .runner import error_chain, failure_reason
        # The reason, then each error's text for troubleshooting. That text can quote
        # the API's reply, so it is shown on screen only (runs save just the reason),
        # with the credentials replaced by their names.
        print(f"Search failed: {failure_reason(exc)['detail']}", file=sys.stderr)
        credentials = settings.config.get("credentials") or {}
        for error in error_chain(exc):
            text = str(error)
            for key, name in (("api_key", "USAJOBS_API_KEY"), ("email", "USAJOBS_EMAIL")):
                if credentials.get(key):
                    text = text.replace(credentials[key], f"<{name}>")
            print(f"  {type(error).__name__}: {text}", file=sys.stderr)
        return 1
    print(f"Reviewed {summary['jobs_reviewed']} jobs across {summary['usajobs_searches']} USAJOBS searches.")
    print(f"Matches: {summary['matches_after_final_filters']}  Watch list: {summary['watch_list_count']}  "
          f"Near misses: {summary['near_misses_reported']}")
    from .runner import extra_searches_line
    if line := extra_searches_line(summary):
        print(line)
    for warning in summary["search_warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    from .reports import REPORT_LABELS
    for name in summary["report_files"]:
        print(f"{REPORT_LABELS[name]}: {output / name}")
    fit_notes = summary.get("fit_notes") or {}
    if fit_notes.get("file"):
        print(f"Fit notes ({fit_notes['notes']}, {fit_notes['from_cache']} reused): {output / fit_notes['file']}")
    return 0


def _deliverer(settings, preview: bool):
    from .delivery import deliver
    return lambda run_dir: deliver(run_dir, settings, dry_run=preview)


def cmd_run(args: argparse.Namespace) -> int:
    if args.all:
        return _run_all(args)
    from .runner import run

    settings = load_settings(args.config)
    _print_warnings(settings.warnings)
    try:
        code, outcome = run(settings, None if args.no_deliver else _deliverer(settings, args.preview_delivery))
    except Exception as exc:  # noqa: BLE001
        # Do not echo config, credentials, remote errors, or raw exception text.
        print(f"usajobs-monitor run stopped ({type(exc).__name__}). Check local configuration and run artifacts.",
              file=sys.stderr)
        return 2
    print(json.dumps(outcome, indent=2))
    failure = outcome.get("search_failure") or {}
    if failure.get("detail"):
        # The saved reason only: exception text can quote the API's reply.
        which = (f"--profile {args.profile}" if getattr(args, "profile", None)
                 else f"--config {shlex.quote(str(args.config))}")
        print(f"Run failed: {failure['detail']}\n"
              f"To see the full error on screen, run: usajobs-monitor search {which}", file=sys.stderr)
    _print_extra_searches(outcome)
    return code


def _profile_problems(saved: list[tuple[str, Path]]) -> dict[str, str]:
    """Each profile that can't run, with why: its config is invalid, or it shares
    a reports folder with another profile (their history and decisions would mix)."""
    problems: dict[str, str] = {}
    folders: dict[Path, list[str]] = {}
    for name, path in saved:
        try:
            folders.setdefault(load_settings(path, require_credentials=False).reports_dir, []).append(name)
        except ConfigError as exc:
            problems[name] = str(exc)
        except OSError as exc:
            problems[name] = f"{path.name} could not be read ({type(exc).__name__})."
    for reports, names in folders.items():
        if len(names) > 1:
            for name in names:
                problems[name] = (f"Profiles {' and '.join(names)} share the reports folder {reports}; give each its "
                                  "own paths.reports_dir so their history and decisions stay separate.")
    return problems


def _print_extra_searches(outcome: dict) -> None:
    """The run's line on its extra searches, on standard error so standard output stays JSON."""
    from .runner import SUMMARY, extra_searches_line
    if outcome.get("search_status") != "ok":
        return
    try:
        line = extra_searches_line(json.loads((Path(outcome["run_directory"]) / SUMMARY).read_text(encoding="utf-8")))
    except (KeyError, OSError, ValueError, TypeError, AttributeError):
        return
    if line:
        print(line, file=sys.stderr)


def _run_all(args: argparse.Namespace) -> int:
    """Run every saved profile in turn; the exit code is the worst one. A profile
    that can't run is reported and skipped, and the others still run."""
    from . import profiles

    saved = profiles.list_profiles()
    if not saved:
        print(f"No saved profiles in {profiles.profiles_dir()}. Create one with: usajobs-monitor init", file=sys.stderr)
        return 2
    problems = _profile_problems(saved)
    worst = 0
    failed: list[str] = []
    for name, path in saved:
        print(f"== {name} ==")
        if name in problems:
            print(f"Profile {name} skipped: {problems[name]}", file=sys.stderr)
            code = 2
        else:
            try:
                code = cmd_run(argparse.Namespace(**{**vars(args), "all": False, "config": path, "profile": name}))
            except ConfigError as exc:
                print(f"Profile {name}: {exc}", file=sys.stderr)
                code = 2
        if code:
            failed.append(name)
        worst = max(worst, code)
    if failed:
        print(f"run --all: {len(failed)} of {len(saved)} profiles did not finish cleanly: {', '.join(failed)}",
              file=sys.stderr)
    return worst


def cmd_profiles(args: argparse.Namespace) -> int:
    from . import profiles

    saved = profiles.list_profiles()
    print(f"Profiles folder: {profiles.profiles_dir()}"
          + ("" if os.environ.get(profiles.HOME_VAR) else f" (set {profiles.HOME_VAR} to move it)"))
    if not saved:
        print("  No profiles yet. Create one with: usajobs-monitor init")
    for name, path in saved:
        try:
            settings = load_settings(path, require_credentials=False)
            search = settings.config["search"]
            detail = f"{len(search['locations'])} locations, {len(search['target_role_keywords'])} keywords"
        except ConfigError as exc:
            detail = f"{len(exc.errors)} config problems; run check-config --profile {name}"
        print(f"  {name:<20} {detail}  ({path.name})")
    return 0


def split_decide_words(words: list[str]) -> tuple[list[str], str | None, list[str]]:
    """``decide``'s words as ``(control numbers, status, note words)``. The control numbers
    are the all-digit words before the first other word, which is the status; every word
    after the status is the note. A status is never all digits, so
    ``decide 111 222 not_interested 3 roles`` reads as two numbers, a status and a note."""
    numbers = []
    for index, word in enumerate(words):
        if not word.strip().isdigit():
            return numbers, word, words[index + 1:]
        numbers.append(word.strip())
    return numbers, None, []


def _except_numbers(values: list[str]) -> tuple[list[str], list[str]]:
    """``--except 111 222,333 not_interested ...`` as ``(numbers, words after them)``. --except takes
    every word after it, so the first that isn't a control number starts the status or note."""
    numbers: list[str] = []
    for index, value in enumerate(values):
        parts = [part.strip() for part in value.split(",") if part.strip()]
        if not parts or not all(part.isdigit() for part in parts):
            return numbers, values[index:]
        numbers += parts
    return numbers, []


def _is_status(word: str) -> bool:
    from .tracking import normalize_status

    try:
        normalize_status(word)
    except ValueError:
        return False
    return True


def _list_decisions(settings) -> int:
    """``decide`` with no arguments."""
    from datetime import date

    from .jobs import plain_text
    from .tracking import decision_lines, load_decisions, load_history

    path = settings.decisions_path
    decisions, warnings = load_decisions(path)
    _print_warnings(warnings)
    if not decisions:
        print(f"No decisions yet in {path}.")
    # Rows saved before title and agency were stored: fill them from recent run history.
    seen_jobs = (load_history(settings.history_path) or {}).get("jobs") or {}
    for number, decision in decisions.items():
        for key in ("title", "agency"):
            decision[key] = decision.get(key) or plain_text((seen_jobs.get(number) or {}).get(key))
    for line in decision_lines(decisions, date.today(), statuses=_usajobs_statuses(settings, decisions)):
        print(line)
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    from datetime import date

    from .jobs import plain_text
    from .tracking import CONTROL_NUMBER_HELP, STATUS_HELP, load_history, normalize_status

    if (args.exceptions or args.run or args.force) and not args.listed:
        print("decide: --except, --run and --force go with --listed", file=sys.stderr)
        return 2
    settings = load_settings(args.config, require_credentials=False)
    exceptions, rest = _except_numbers(args.exceptions)
    words = [*args.words, *rest]
    if not words and not args.listed:
        return _list_decisions(settings)
    numbers, word, note_words = split_decide_words(words)
    if word is None:
        print(f"decide: give a status: {STATUS_HELP}", file=sys.stderr)
        return 2
    if not _is_status(word):
        problem = f"unknown status \"{word}\"; use {STATUS_HELP}" if numbers or args.listed else CONTROL_NUMBER_HELP
        print(f"decide: {problem}", file=sys.stderr)
        return 2
    status = normalize_status(word)
    if args.listed and numbers:
        print("decide: --listed takes a status, not control numbers; leave postings out with --except",
              file=sys.stderr)
        return 2
    if not args.listed and not numbers:
        print("decide: put the control numbers before the status (decide 812345600 applied), "
              "or use --listed for every posting the latest run listed", file=sys.stderr)
        return 2
    if args.listed and status == "clear":
        print("decide: --listed doesn't clear decisions; name them instead: decide <control number> ... clear",
              file=sys.stderr)
        return 2
    if args.note is not None and note_words:
        print("decide: give the note with --note or after the status, not both", file=sys.stderr)
        return 2
    note = args.note if args.note is not None else " ".join(note_words)
    try:
        applied_on = date.fromisoformat(args.applied_on) if args.applied_on else None
    except ValueError:
        print("decide: --applied-on takes a date like 2026-10-14", file=sys.stderr)
        return 2
    seen_jobs = (load_history(settings.history_path) or {}).get("jobs") or {}

    def known(number: str, details: dict[str, str]) -> dict[str, str]:
        """``details`` with title and agency filled from run history where it has none."""
        seen = seen_jobs.get(number) or {}
        return {**details, "control_number": number,
                **{key: details.get(key) or plain_text(seen.get(key)) for key in ("title", "agency")}}

    if not args.listed:
        numbers = list(dict.fromkeys(numbers))
        if len(numbers) == 1 and not args.dry_run:
            return _decide_one(settings, known(numbers[0], {}), status, note, applied_on)
        postings = [known(number, {}) for number in numbers]
        unknown = [number for number in numbers if number not in seen_jobs]
        return _decide_many(args, settings, postings, status, note, applied_on, set(), unknown,
                            "not in the last run's history, so check them against their USAJOBS links")
    try:
        summary, run_name = _run_summary(settings.reports_dir, args.run)
    except ValueError as exc:
        print(f"decide: {exc}", file=sys.stderr)
        return 2
    postings = [known(p["control_number"], p) for p in _listed_in_run(summary, run_name)]
    listed = {p["control_number"] for p in postings}
    unknown = [number for number in dict.fromkeys(exceptions) if number not in listed]
    return _decide_many(args, settings, postings, status, note, applied_on, set(exceptions), unknown,
                        "--except names postings that run didn't list")


def _decide_one(settings, posting: dict[str, str], status: str, note: str, applied_on) -> int:
    """One control number: one decision, said in a sentence. A new application's
    announcement is saved (see ``announcements``)."""
    from .tracking import HIDDEN_STATUSES, save_decision, status_label

    path = settings.decisions_path
    number, title, agency = posting["control_number"], posting["title"], posting["agency"]
    try:
        previous = save_decision(path, number, status, note, title, agency=agency, applied_on=applied_on)
    except ValueError as exc:
        print(f"decide: {exc}", file=sys.stderr)
        return 2
    label = f"{number} ({title}, {agency})" if title else number
    if status == "clear":
        print(f"Cleared the decision for {label}." if previous else f"{label} had no decision; nothing changed.")
    else:
        print(f"Marked {label} as {status_label(status)}"
              + (f" (was {previous.get('status')})" if previous else "") + f". Saved in {path}.")
        if status in HIDDEN_STATUSES:
            print("It is hidden from the next run's lists.")
        _save_announcement(settings, number, status)
    if not title:
        print("warning: this control number is not in the last run's history; check it against the USAJOBS link.",
              file=sys.stderr)
    return 0


def _run_summary(reports: Path, run_id: str | None) -> tuple[dict, str]:
    """The summary of the latest run, or of ``run_id`` from ``reports/runs``, and a name for it."""
    from .runner import SUMMARY, select_run

    if run_id and run_id != "latest":
        try:
            path = select_run(reports, run_id) / SUMMARY
        except ValueError:
            raise ValueError(f"no run \"{run_id}\" in {reports / 'runs'}; use a run folder name from there") from None
    else:
        path = reports / SUMMARY
    try:
        summary = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"no run yet in {reports}, so nothing is listed; run usajobs-monitor run first") from None
    except (OSError, ValueError):
        raise ValueError(f"{path} could not be read") from None
    if not isinstance(summary, dict):
        raise ValueError(f"{path} could not be read")
    name = f"Run {summary['run_id']}" if isinstance(summary.get("run_id"), str) else "The latest run"
    if summary.get("status") != "ok":
        raise ValueError(f"{name} did not finish, so it listed nothing; pick an earlier run with --run "
                         f"(run folder names are in {reports / 'runs'})")
    return summary, name


LIST_COUNTS = {"match": ("match", "matches"), "watch": ("on the watch list",) * 2,
               "near_miss": ("near miss", "near misses"), "closing_soon": ("closing soon",) * 2}


def _listed_in_run(summary: dict, run_name: str) -> list[dict[str, str]]:
    """The run's listed postings, after a line saying how many there are of each kind."""
    from .tracking import listed_postings

    postings = listed_postings(summary)
    counts = {name: sum(p["list"] == name for p in postings) for name in LIST_COUNTS}
    parts = [f"{count} {LIST_COUNTS[name][count != 1]}" for name, count in counts.items() if count]
    print(f"{run_name} listed {len(postings)} {'posting' if len(postings) == 1 else 'postings'}"
          + (f" ({', '.join(parts)})." if parts else "."))
    reported = summary.get("near_misses_reported")
    if type(reported) is int and reported > counts["near_miss"]:
        print(f"Only {counts['near_miss']} of its {reported} near misses are named in its summary (runs before "
              "decide --listed recorded only the top five); the others are left as they are.")
    return postings


def _decide_many(args: argparse.Namespace, settings, postings: list[dict[str, str]], status: str, note: str,
                 applied_on, exceptions: set[str], unknown: list[str], unknown_why: str) -> int:
    """Record one status for several postings with a single write, or with --dry-run only
    say what would change. With --listed, postings you already decided are skipped unless
    --force, and ``exceptions`` (--except) are left out. New applications' announcements
    are saved, as for one posting."""
    from .tracking import HIDDEN_STATUSES, LIST_NAMES, backup_path, load_decisions, save_decisions, status_label

    path = settings.decisions_path
    decisions, warnings = load_decisions(path)
    _print_warnings(warnings)
    record: list[dict[str, str]] = []
    skipped: list[tuple[dict[str, str], str]] = []
    for posting in postings:
        number = posting["control_number"]
        decision = decisions.get(number)
        if number in exceptions:
            skipped.append((posting, "left out with --except"))
        elif not number.isdigit():
            skipped.append((posting, "no USAJOBS control number"))
        elif args.listed and decision and not args.force:
            skipped.append((posting, f"already {status_label(status)}" if decision["status"] == status
                            else f"marked {status_label(decision['status'])}; --force replaces it"))
        else:
            record.append(posting)
    had_file = path.is_file()
    previous: dict[str, dict[str, str] | None] = {p["control_number"]: decisions.get(p["control_number"])
                                                  for p in record}
    if record and not args.dry_run:
        try:
            previous = save_decisions(path, [p["control_number"] for p in record], status, note,
                                      {p["control_number"]: p for p in record}, applied_on=applied_on)
        except ValueError as exc:
            print(f"decide: {exc}", file=sys.stderr)
            return 2
    if status == "clear":
        skipped += [(p, "had no decision") for p in record if not previous.get(p["control_number"])]
        record = [p for p in record if previous.get(p["control_number"])]

    def line(posting: dict[str, str]) -> str:
        what = ", ".join(part for part in (posting["title"], posting["agency"]) if part)
        return f"  {posting['control_number']:<12} {what or '(no title saved)'}"

    done = "cleared" if status == "clear" else "recorded"
    if record:
        verb = ("Would clear" if args.dry_run else "Cleared") if status == "clear" else (
            ("Would mark" if args.dry_run else "Marked") + f" as {status_label(status)}")
        print(f"{verb} ({len(record)}):")
        for posting in record:
            was = previous.get(posting["control_number"])
            extra = [LIST_NAMES[posting["list"]]] if posting.get("list") in LIST_NAMES else []
            if was and status != "clear":
                extra.append(f"was {was.get('status')}")
            print(line(posting) + (f" ({'; '.join(extra)})" if extra else ""))
    if skipped:
        print(f"Skipped ({len(skipped)}):")
        for posting, reason in skipped:
            print(f"{line(posting)}: {reason}")
    if unknown:
        print(f"warning: {unknown_why}: {', '.join(unknown)}", file=sys.stderr)
    counts = f"{len(record)} {done}, {len(skipped)} skipped, {len(unknown)} unknown"
    if args.dry_run:
        print(f"{counts}. Dry run: nothing was saved.")
    elif record:
        kept = f"; the previous version is {backup_path(path).name}" if had_file else ""
        print(f"{counts}. Saved in {path}{kept}.")
        if status in HIDDEN_STATUSES:
            print("They are hidden from the next run's lists.")
        _save_announcements(settings, [p["control_number"] for p in record], status)
    else:
        print(f"{counts}. Nothing changed.")
    return 0


def _usajobs_statuses(settings, decisions: dict) -> dict:
    """Each application's announcement status on USAJOBS, for the ``decide`` list."""
    from datetime import date

    from .announcements import opening_statuses
    statuses, warnings = opening_statuses(settings.config, decisions, date.today())
    _print_warnings(warnings)
    return statuses


def _save_announcement(settings, number: str, status: str) -> bool:
    """A job that just became an application: save its announcement if there's no copy yet.
    Returns False when that failed (the next run tries again)."""
    from .announcements import save_after_decide
    message, problem = save_after_decide(settings, number, status)
    if message:
        print(f"warning: {message}" if problem else message, file=sys.stderr if problem else sys.stdout)
    return not problem


def _save_announcements(settings, numbers: list[str], status: str) -> None:
    """Several jobs that just became applications (``decide 111 222 applied``): save the
    announcements with no copy yet, one USAJOBS request each, at most ``MAX_LOOKUPS`` of them
    and stopping at the first problem. Runs save the rest. Other statuses ask nothing."""
    from .announcements import MAX_LOOKUPS, announcements_folder, has_copy
    from .tracking import ACTIVE_STATUSES

    if status not in ACTIVE_STATUSES or not settings.config["report"]["save_announcements"]:
        return
    folder = announcements_folder(settings)
    missing = [number for number in numbers if number.isdigit() and not has_copy(folder, number)]
    tried = 0
    for number in missing[:MAX_LOOKUPS]:
        tried += 1
        if not _save_announcement(settings, number, status):
            break
    left = len(missing) - tried
    if left:
        print("The next run saves a copy of the other announcement." if left == 1 else
              f"The next runs save copies of the other {left} announcements.")


def cmd_init(args: argparse.Namespace) -> int:
    from . import keychain, profiles
    from .wizard import Cancelled, Wizard, render_profile, write_profile

    print("usajobs-monitor setup. Press Enter to accept the [default]; Ctrl-C cancels without saving.")
    try:
        if args.config is not None:
            path, reports_dir, decisions = Path(args.config), "reports", "job_decisions.csv"
        else:
            name = args.profile
            while not name:
                try:
                    name = profiles.check_name(input("Profile name [default]: ").strip() or "default")
                except ValueError as exc:
                    print(f"  {exc}")
            name = profiles.check_name(name)
            path = profiles.profiles_dir() / f"{name}.toml"
            reports_dir, decisions = f"{name}/reports", f"{name}/job_decisions.csv"
        if path.exists() and not args.force:
            print(f"{path} already exists. Pass --force to replace it, or pick another name.", file=sys.stderr)
            return 2
        import getpass
        wizard = Wizard(secret=getpass.getpass, store=keychain.default_store())
        answers = wizard.run()
    except (Cancelled, KeyboardInterrupt, EOFError):
        print("\nCancelled; nothing was saved.", file=sys.stderr)
        return 130
    except (ValueError, keychain.KeychainError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    write_profile(path, render_profile(answers, reports_dir=reports_dir, decisions_file=decisions), force=args.force)
    print(f"\nSaved {path}")
    settings = load_settings(path, require_credentials=False)
    _print_warnings(settings.warnings)
    flag = f"--config {path}" if args.config is not None else f"--profile {path.stem}"
    print("Next:")
    print(f"  usajobs-monitor check-config {flag}          # confirm credentials and see the pay floors")
    print(f"  usajobs-monitor run --preview-delivery {flag}  # search now; alerts are written, not sent")
    return 0


def cmd_fit(args: argparse.Namespace) -> int:
    """Fit notes for one posting, printed as Markdown."""
    from .fit import FitError, build_prompt, fit_note, make_provider, render_note, system_prompt
    from .resume_choice import load_resume_set
    from .resume_text import ResumeError
    from .tools import review_posting

    settings = load_settings(args.config)
    _print_warnings(settings.warnings)
    ai = settings.config["ai"]
    try:
        resumes = load_resume_set(args.resume or settings.ai_resume, settings.resume_folder, ai)
        result, tier = review_posting(settings, args.control_number)
    except (ResumeError, ValueError) as exc:  # includes tools.ToolInputError
        print(f"fit: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"fit: {exc}", file=sys.stderr)
        return 1
    label = tier.replace("_", " ")
    pick = resumes.pick(result.job)
    if args.preview:
        sent = (f"the {pick.name} version ({pick.reason})" if pick.name
                else ", ".join(path.name for path in resumes.paths))
        print(f"Nothing was sent. This is what ai.provider = \"{ai['provider']}\" would receive for {sent}:\n")
        print(f"--- system ---\n{system_prompt(ai['resume_is_master'])}\n\n"
              f"--- user ---\n{build_prompt(result, pick.text, label)}")
        return 0
    if ai["send_resume"] is not True:
        print("fit: your resume is only sent to the AI provider when the config sets ai.send_resume = true. "
              "Run with --preview to see exactly what would be sent.", file=sys.stderr)
        return 2
    try:
        note = fit_note(result, pick.text, make_provider(ai), label, pick.names, master=ai["resume_is_master"])
    except FitError as exc:
        print(f"fit: {exc}", file=sys.stderr)
        return 1
    job = result.job
    print(f"# {job.get('PositionTitle', '')}, {job.get('OrganizationName', '')}\n")
    print(f"{label.capitalize()} · control number {args.control_number.strip()} · {job.get('PositionURI', '')}\n")
    if pick.name:
        note = {**note, "resume_used": pick.name, "resume_reason": pick.reason}
    print(render_note(note))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve

    try:
        serve(args.config)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def cmd_deliver(args: argparse.Namespace) -> int:
    from .runner import SUMMARY, run

    settings = load_settings(args.config)
    _print_warnings(settings.warnings)
    run_id = args.run_id
    try:
        if run_id == "latest":
            run_id = json.loads((settings.reports_dir / SUMMARY).read_text()).get("run_id") or ""
        code, outcome = run(settings, _deliverer(settings, args.preview), deliver_run=run_id)
    except Exception as exc:  # noqa: BLE001
        print(f"usajobs-monitor deliver stopped ({type(exc).__name__}). Check the run identifier and run folder.",
              file=sys.stderr)
        return 2
    print(json.dumps(outcome, indent=2))
    return code


CREDENTIAL_NAMES = ("USAJOBS_EMAIL", "USAJOBS_API_KEY")


def _credential_names(config_path: Path) -> list[tuple[str, bool]]:
    """``(variable, required)`` for the API credentials and each enabled channel's secrets."""
    from .config import AI_PRESETS, DELIVERY_CHANNELS, DELIVERY_SECRET_ENV, OPTIONAL_SECRET_ENV

    names = [(name, True) for name in CREDENTIAL_NAMES]
    if not config_path.is_file():
        return names
    config = load_settings(config_path, require_credentials=False).config
    delivery = config.get("delivery") or {}
    for channel in DELIVERY_CHANNELS:
        settings = delivery.get(channel)
        if isinstance(settings, dict) and settings.get("enabled", True):
            names += [(settings[key], key not in OPTIONAL_SECRET_ENV) for key in DELIVERY_SECRET_ENV[channel]]
    ai = config["ai"]
    if ai["provider"] in ("anthropic", "openai") and ai["api_key_env"] and (ai["fit_notes"] or ai["send_resume"]):
        names.append((ai["api_key_env"], False))
    token_env = (AI_PRESETS.get(ai["provider"]) or {}).get("token_env")
    if token_env and (ai["fit_notes"] or ai["send_resume"]):
        names.append((token_env, False))
    return names


def cmd_credentials(args: argparse.Namespace) -> int:
    from . import keychain

    try:
        if args.action == "status":
            env = keychain.environment()
            print(f"Keychain: {keychain.backend_description()}")
            for name, required in _credential_names(args.config):
                source = env.source(name)
                if source == "environment":
                    label = "set in the environment"
                    if env.store is not None and env.store.get(name):
                        label += " (also in the keychain; the environment wins)"
                elif source == "keychain":
                    label = "stored in the keychain"
                else:
                    label = "missing" if required else "not set (optional)"
                print(f"  {name}: {label}")
            return 0
        name = keychain.check_name(args.name)
        store = keychain.default_store()
        if store is None:
            print(f"No keychain available: {keychain.backend_description()}.", file=sys.stderr)
            return 2
        if args.action == "delete":
            print(f"Removed {name} from the keychain." if store.delete(name) else f"{name} was not in the keychain.")
            return 0
        if args.stdin:
            value = sys.stdin.readline().strip()
        else:
            import getpass
            value = getpass.getpass(f"{name} (input hidden): ").strip()
        if not value:
            print("Nothing entered; the keychain was not changed.", file=sys.stderr)
            return 2
        store.set(name, value)
        print(f"Saved {name} to the keychain.")
        if str(os.environ.get(name) or "").strip():
            print(f"warning: {name} is also set in the environment, which wins over the keychain.", file=sys.stderr)
        return 0
    except keychain.KeychainError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def cmd_pay_table(args: argparse.Namespace) -> int:
    from .paytables import MAX_GRADE, STEPS, available_years, load_table

    try:
        table = load_table(args.year or available_years()[-1])
        code = table.find_locality(args.locality) if args.locality else None
    except LookupError as exc:
        print(f"pay-table: {exc}", file=sys.stderr)
        return 2
    if code is None:
        print(f"OPM locality pay areas, {table.year} (use the code or name as target.locality):")
        for area in sorted(table.localities.values(), key=lambda a: a.name):
            print(f"  {area.code:<4} {area.percent:>6}%  {area.name}")
    else:
        area = table.localities[code]
        print(f"{table.year} GS pay, {area.name} ({code}, locality {area.percent}%), "
              f"limited to ${table.pay_cap:,}")
        print("Grade " + "".join(f"{'Step ' + str(step):>10}" for step in range(1, STEPS + 1)))
        for grade in range(1, MAX_GRADE + 1):
            print(f"GS-{grade:<3}" + "".join(f"{table.rate(grade, step, code):>10,}" for step in range(1, STEPS + 1)))
    print("Sources: " + "; ".join(table.sources))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="usajobs-monitor", description="Scheduled, filtered USAJOBS search.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def config_options(p: argparse.ArgumentParser) -> None:
        which = p.add_mutually_exclusive_group()
        which.add_argument("--config", type=Path, default=None,
                           help=f"config file, TOML or JSON (default: ./{DEFAULT_CONFIG_NAME}, "
                                "or your only saved profile)")
        which.add_argument("--profile", help="a saved profile's name (see usajobs-monitor profiles)")

    def add(name: str, help_text: str, func) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        config_options(p)
        p.set_defaults(func=func)
        return p

    init = sub.add_parser("init", help="Answer a few questions and write a search profile.",
                          description="Answer a few questions and write a search profile. Without --config the "
                                      "profile is saved in the profiles folder (see usajobs-monitor profiles).")
    init_to = init.add_mutually_exclusive_group()
    init_to.add_argument("--profile", help="name for the new profile (asked if left out)")
    init_to.add_argument("--config", type=Path, default=None, help="write the profile to this file instead")
    init.add_argument("--force", action="store_true", help="replace an existing profile")
    init.set_defaults(func=cmd_init, resolve_config=False)

    run = add("run", "Search, validate the reports in an isolated run folder, publish them, then deliver them.",
              cmd_run)
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--preview-delivery", action="store_true",
                      help="write the messages into the run folder instead of sending them")
    mode.add_argument("--no-deliver", action="store_true", help="skip delivery for this run")
    run.add_argument("--all", action="store_true", help="run every saved profile, one after another")
    deliver = add("deliver", "Send (or preview) an earlier run again. Channels that already accepted it are skipped.",
                  cmd_deliver)
    deliver.add_argument("run_id", help='a run folder name from reports/runs, or "latest"')
    deliver.add_argument("--preview", action="store_true", help="write the messages instead of sending them")
    search = add("search", "Search and write reports directly, without run isolation.", cmd_search)
    search.add_argument("--output-dir", type=Path, help="write reports here instead of paths.reports_dir")
    add("check-config", "Validate the config and report what a run would do. Never prints credentials.", cmd_check_config)
    decide = add("decide", "Record what you did about a job: applied, interview, offer, watching, or rejected, "
                           "withdrawn, cancelled (the agency cancelled the posting) and not_interested (hidden "
                           "from later runs), with an optional note. Name several control numbers to record the "
                           "same decision for all of them, or use --listed for every posting a run listed. With no "
                           "arguments, list your applications with days waiting, then your other decisions.",
                 cmd_decide)
    decide.usage = ("%(prog)s [options] CONTROL_NUMBER [CONTROL_NUMBER ...] STATUS [NOTE ...]\n"
                    "       %(prog)s [options] --listed STATUS [NOTE ...]\n"
                    "       %(prog)s [--config CONFIG | --profile PROFILE]")
    from .tracking import STATUS_ORDER
    decide.add_argument("words", nargs="*", metavar="CONTROL_NUMBER ... STATUS NOTE ...",
                        help="one or more control numbers (the number in each job's USAJOBS link), then the "
                             "status: " + ", ".join(STATUS_ORDER) + ", or clear to remove it; then an optional "
                             "note, e.g. \"referred, interview 11/3\"")
    decide.add_argument("--note", metavar="TEXT", help="the note, instead of note words after the status")
    decide.add_argument("--applied-on", metavar="YYYY-MM-DD",
                        help="the day you applied, for an application made before you started tracking it "
                             "(otherwise the day you first mark it applied)")
    decide.add_argument("--listed", action="store_true",
                        help="record the status for every posting the latest run listed (matches, watch list, "
                             "near misses), skipping any you have already decided")
    decide.add_argument("--except", dest="exceptions", metavar="N", nargs="+", action="extend", default=[],
                        help="with --listed: leave these control numbers out")
    decide.add_argument("--run", metavar="RUN_ID",
                        help="with --listed: use this run (a folder name in reports/runs) instead of the latest")
    decide.add_argument("--force", action="store_true",
                        help="with --listed: also replace decisions you already made (applied, watching, ...)")
    decide.add_argument("--dry-run", action="store_true", help="say what would change, without saving anything")
    fit = add("fit", "AI fit notes comparing your resume with one posting (needs the ai extra and "
                     "ai.send_resume = true; --preview shows what would be sent, without sending).", cmd_fit)
    fit.add_argument("control_number", help="the number in the job's USAJOBS link")
    fit.add_argument("--resume", type=Path, help="this resume instead of ai.resume")
    fit.add_argument("--preview", action="store_true", help="print the prompt instead of sending it")
    add("mcp", "Serve search_jobs, screen_eligibility and explain_match to an MCP client over standard "
               "input/output (needs the mcp extra).", cmd_mcp)
    profiles = sub.add_parser("profiles", help="List saved profiles.", description="List saved profiles.")
    profiles.set_defaults(func=cmd_profiles)
    credentials = sub.add_parser(
        "credentials", help="Store or check credentials in the OS keychain. Never prints a secret.",
        description="Store or check credentials in the OS keychain (macOS Keychain, Windows Credential "
                    "Manager, Linux Secret Service). Needs the keyring extra. Environment variables win "
                    "over the keychain. Never prints a secret.")
    credentials.set_defaults(func=cmd_credentials)
    actions = credentials.add_subparsers(dest="action", required=True)
    status = actions.add_parser("status", help="show where each credential comes from, without values")
    config_options(status)
    store = actions.add_parser("set", help="save a secret; prompts without echoing")
    store.add_argument("name", help="the variable name, for example USAJOBS_API_KEY")
    store.add_argument("--stdin", action="store_true", help="read the value from the first line of standard input")
    remove = actions.add_parser("delete", help="remove a saved secret")
    remove.add_argument("name", help="the variable name, for example USAJOBS_API_KEY")
    pay = sub.add_parser("pay-table", help="List OPM locality areas, or show one area's GS pay table.",
                         description="List OPM locality areas, or show one area's GS pay table.")
    pay.add_argument("locality", nargs="?", help='an OPM locality code or name, e.g. "DCB" or "Seattle"')
    pay.add_argument("--year", type=int, help="pay table year (default: the newest bundled)")
    pay.set_defaults(func=cmd_pay_table)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if extra:
        # Note words after an option (decide 1 applied --applied-on DATE sent late) are left over
        # instead of joining the words before the option.
        if getattr(args, "func", None) is not cmd_decide or any(word.startswith("-") for word in extra):
            parser.error("unrecognized arguments: " + " ".join(extra))
        args.words = [*args.words, *extra]
    try:
        if hasattr(args, "profile") and getattr(args, "resolve_config", True):
            from . import profiles
            try:
                args.config = profiles.resolve(args.config, args.profile, Path(DEFAULT_CONFIG_NAME))
            except (FileNotFoundError, ValueError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
        return args.func(args)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
