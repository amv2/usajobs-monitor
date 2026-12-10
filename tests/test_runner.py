"""Offline checks for isolated report runs, publishing, the lock, and the delivery hook."""

from datetime import datetime, timedelta, timezone
from email.message import Message
import io
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
import zipfile

from usajobs_monitor import api, runner
from usajobs_monitor.config import ConfigError, Settings
from usajobs_monitor.locking import exclusive_lock


OFFICE_REPORTS = (runner.WORD_NAME, runner.EXCEL_NAME)


def make_reports(folder, *, when=None):
    when = when or datetime.now(timezone.utc)
    for name, member in zip(OFFICE_REPORTS, ("word/document.xml", "xl/workbook.xml")):
        with zipfile.ZipFile(folder / name, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types />")
            archive.writestr(member, "<document />")
    summary = {"status": "ok", "started_at": when.isoformat(), "finished_at": when.isoformat(),
               "jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 0,
               "target_agency_matches": 0, "near_misses_reported": 1, "matches": [], "resume_count": 0,
               "report_files": list(OFFICE_REPORTS)}
    (folder / runner.SUMMARY).write_text(json.dumps(summary))
    return summary


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.reports = self.base / "reports"
        self.reports.mkdir()
        self.settings = Settings(config={}, config_path=self.base / "usajobs-monitor.toml",
                                 reports_dir=self.reports, decisions_path=self.base / "job_decisions.csv",
                                 resume_folder=None)

    def search(self, side_effect):
        return patch.object(runner, "run_search", side_effect=side_effect)

    def test_success_publishes_complete_run_and_manifest_hashes(self):
        with self.search(lambda settings, out: make_reports(out)):
            folder, success = runner.execute_search(self.settings)
        self.assertTrue(success)
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual(manifest["summary_sha256"], runner.sha256(folder / runner.SUMMARY))
        self.assertEqual(len(manifest["attachments"]), 2)
        self.assertEqual(json.loads((self.reports / runner.SUMMARY).read_text())["run_id"], folder.name)
        for name in OFFICE_REPORTS:
            self.assertEqual((self.reports / name).read_bytes(), (folder / name).read_bytes())

    def test_raw_fit_answers_stay_in_the_run_folder(self):
        from usajobs_monitor.fit import save_bad_answers

        def child(settings, out):
            summary = make_reports(out)
            save_bad_answers(out, "1", ["synthetic unreadable answer"])
            return summary

        with self.search(child):
            folder, success = runner.execute_search(self.settings)
        self.assertTrue(success)
        self.assertTrue((folder / "usajobs_fit_raw_1.txt").is_file())
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertNotIn("usajobs_fit_raw_1.txt", [entry["name"] for entry in manifest["attachments"]])
        self.assertEqual(list(self.reports.glob("usajobs_fit_raw_*")), [])
        for summary in (folder / runner.SUMMARY, self.reports / runner.SUMMARY):
            self.assertNotIn("synthetic unreadable answer", summary.read_text())

    def test_history_published_only_with_successful_run(self):
        def child(settings, out):
            make_reports(out)
            (out / runner.HISTORY).write_text('{"jobs": {"1": {}}}')
        with self.search(child):
            runner.execute_search(self.settings)
        self.assertEqual(json.loads((self.reports / runner.HISTORY).read_text()), {"jobs": {"1": {}}})

        def failing(settings, out):
            (out / runner.HISTORY).write_text('{"jobs": {}}')
            raise RuntimeError("search failed")
        with self.search(failing):
            _, success = runner.execute_search(self.settings)
        self.assertFalse(success)
        self.assertEqual(json.loads((self.reports / runner.HISTORY).read_text()), {"jobs": {"1": {}}})

    def test_failure_does_not_reuse_successful_old_files_or_leak_error_text(self):
        make_reports(self.reports)
        original = (self.reports / OFFICE_REPORTS[0]).read_bytes()
        with self.search(RuntimeError("secret API body")):
            folder, success = runner.execute_search(self.settings)
        self.assertFalse(success)
        self.assertEqual((self.reports / OFFICE_REPORTS[0]).read_bytes(), original)
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual(manifest["attachments"], [])
        self.assertEqual(json.loads((self.reports / runner.SUMMARY).read_text())["status"], "error")
        for path in (folder / runner.SUMMARY, folder / "manifest.json", self.reports / runner.SUMMARY):
            self.assertNotIn("secret", path.read_text())

    def test_failed_search_summary_with_traceback_is_replaced(self):
        def child(settings, out):
            (out / runner.SUMMARY).write_text(json.dumps({"status": "error", "traceback": "secret frame"}))
            raise RuntimeError("boom")
        with self.search(child):
            folder, success = runner.execute_search(self.settings)
        self.assertFalse(success)
        self.assertNotIn("secret", (folder / runner.SUMMARY).read_text())

    def test_partial_generation_is_failure(self):
        def child(settings, out):
            make_reports(out)
            (out / OFFICE_REPORTS[1]).unlink()
        with self.search(child):
            folder, success = runner.execute_search(self.settings)
        self.assertFalse(success)
        self.assertEqual(json.loads((folder / "manifest.json").read_text())["attachments"], [])

    def test_stale_success_summary_rejected(self):
        make_reports(self.reports, when=datetime.now(timezone.utc) - timedelta(days=1))
        with self.assertRaises(ValueError):
            runner.validate_reports(self.reports, datetime.now(timezone.utc))

    def test_corrupt_docx_rejected(self):
        make_reports(self.reports)
        (self.reports / OFFICE_REPORTS[0]).write_bytes(b"not a zip")
        with self.assertRaises(zipfile.BadZipFile):
            runner.validate_reports(self.reports)

    def test_run_selection_rejects_path_escape_and_symlink(self):
        with self.assertRaises(ValueError):
            runner.select_run(self.reports, "../elsewhere")
        folder = runner.new_run_dir(self.reports)
        target = self.base / "outside"
        target.mkdir()
        folder.rmdir()
        folder.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            runner.select_run(self.reports, folder.name)

    def test_overlap_rejected(self):
        with runner.run_lock(self.reports):
            with self.assertRaises(RuntimeError):
                with runner.run_lock(self.reports):
                    pass
        with runner.run_lock(self.reports):
            pass  # released after the first holder exits

    def test_malformed_summary_becomes_safe_failure(self):
        for bad in ([], {"status": "ok", "started_at": None}):
            def child(settings, out):
                (out / runner.SUMMARY).write_text(json.dumps(bad))
            with self.subTest(summary=bad), self.search(child):
                folder, success = runner.execute_search(self.settings)
            self.assertFalse(success)
            self.assertEqual(json.loads((folder / "manifest.json").read_text())["attachments"], [])

    def test_run_without_delivery_hook_reports_disabled(self):
        with self.search(lambda settings, out: make_reports(out)):
            code, outcome = runner.run(self.settings)
        self.assertEqual(code, 0)
        self.assertEqual((outcome["search_status"], outcome["delivery_status"]), ("ok", "disabled"))
        self.assertEqual(json.loads((self.reports / runner.DELIVERY_LAST_RUN).read_text()), outcome)

    def test_failed_search_exit_code(self):
        with self.search(RuntimeError("x")):
            code, outcome = runner.run(self.settings)
        self.assertEqual((code, outcome["search_status"]), (1, "error"))

    def test_delivery_exception_records_new_outcome_without_losing_search_success(self):
        folder = runner.new_run_dir(self.reports)

        def deliver(run_dir):
            raise RuntimeError("sensitive remote data")
        with patch.object(runner, "execute_search", return_value=(folder, True)):
            code, _ = runner.run(self.settings, deliver)
        self.assertEqual(code, 2)
        outcome = json.loads((self.reports / runner.DELIVERY_LAST_RUN).read_text())
        self.assertEqual(outcome["search_status"], "ok")
        self.assertEqual(outcome["delivery_status"], "unknown")
        self.assertEqual(outcome["run_id"], folder.name)
        self.assertNotIn("sensitive", json.dumps(outcome))

    def test_retry_older_run_preserves_latest_search_delivery_pointer(self):
        folder = runner.new_run_dir(self.reports)
        runner.prepare_manifest(folder, make_reports(folder))
        (self.reports / runner.SUMMARY).write_text(json.dumps({"run_id": "newer-run"}))
        latest = self.reports / runner.DELIVERY_LAST_RUN
        latest.write_text('{"run_id": "newer-run"}')
        before = latest.read_bytes()
        code, _ = runner.run(self.settings, lambda run_dir: {"status": "accepted"}, deliver_run=folder.name)
        self.assertEqual(code, 0)
        self.assertEqual(latest.read_bytes(), before)


SECRET = "SECRET-KEY-0000"  # stands in for a credential an API reply might echo


def refused(code):
    """What urlopen raises when USAJOBS answers ``code``, with a reply that quotes the key."""
    def opener(request, timeout):
        raise HTTPError(api.USAJOBS_SEARCH_URL, code, "error", Message(), io.BytesIO(f"bad key {SECRET}".encode()))
    return opener


def failed_searches(cause):
    """``SearchFailed`` as search_all_jobs raises it, with ``cause`` behind it."""
    try:
        try:
            raise RuntimeError(f"USAJOBS API said {SECRET}") from cause
        except RuntimeError as exc:
            raise api.SearchFailed(3, 3) from exc
    except api.SearchFailed as exc:
        return exc


class FailureReasonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.reports = Path(self.temp.name) / "reports"
        self.settings = Settings(config={}, config_path=Path(self.temp.name) / "usajobs-monitor.toml",
                                 reports_dir=self.reports, decisions_path=Path(self.temp.name) / "d.csv",
                                 resume_folder=None)

    def test_bad_api_key_records_the_http_status_but_never_the_reply(self):
        config = {"credentials": {"email": "user@example.invalid", "api_key": SECRET},
                  "search": {"target_role_keywords": ["budget"], "locations": ["Denver, Colorado"]}}
        with patch.object(api, "urlopen", refused(401)), \
                patch.object(runner, "run_search", lambda settings, out: api.search_all_jobs(config, failures=[])):
            code, outcome = runner.run(self.settings)
        self.assertEqual((code, outcome["search_status"]), (1, "error"))
        failure = outcome["search_failure"]
        self.assertEqual((failure["category"], failure["http_status"], failure["stage"]), ("api_http", 401, "search"))
        self.assertIn("HTTP 401 Unauthorized", failure["detail"])
        self.assertIn("USAJOBS_API_KEY", failure["detail"])
        self.assertIn("1 of 1 searches failed", failure["detail"])
        run_dir = Path(outcome["run_directory"])
        self.assertEqual(json.loads((run_dir / runner.SUMMARY).read_text())["failure"], failure)
        self.assertEqual(json.loads((self.reports / runner.SUMMARY).read_text())["failure"], failure)
        self.assertEqual(json.loads((self.reports / runner.DELIVERY_LAST_RUN).read_text())["search_failure"], failure)
        # Delivered failure notices read only the manifest's fixed message.
        manifest = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual(manifest["failure_message"], runner.FAILURE_MESSAGE)
        # Its run id, hash and time are random or a clock reading, so may hold the digits by chance.
        fixed = {key: value for key, value in manifest.items() if key not in ("run_id", "summary_sha256", "finished_at")}
        self.assertNotIn("401", json.dumps(fixed))
        for path in self.reports.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_text(errors="replace"), path.name)

    def test_each_kind_of_failure_gets_a_category_and_no_exception_text(self):
        cases = [
            (failed_searches(HTTPError(api.USAJOBS_SEARCH_URL, 503, SECRET, Message(), None)), "api_http",
             "HTTP 503 Service Unavailable. USAJOBS had a server problem"),
            (failed_searches(HTTPError(api.USAJOBS_SEARCH_URL, 429, SECRET, Message(), None)), "api_http",
             "try again later"),
            (failed_searches(URLError(socket.timeout(SECRET))), "timeout", "timed out"),
            (failed_searches(TimeoutError(SECRET)), "timeout", "timed out"),
            (failed_searches(URLError(ConnectionRefusedError(SECRET))), "network", "(ConnectionRefusedError)"),
            (failed_searches(URLError(socket.gaierror(SECRET))), "network", "(gaierror)"),
            (failed_searches(json.JSONDecodeError(SECRET, SECRET, 0)), "api_response", "(JSONDecodeError)"),
            (api.SearchFailed(2, 3), "search", "2 of 3 searches failed."),
            (ConfigError([f"credentials.api_key: missing {SECRET}", f"report.formats[0]: {SECRET}"]), "config",
             "(credentials.api_key, report.formats[0])"),
            (runner.RunInvalid("A report is missing or is not a regular file."), "report_check",
             "A report is missing"),
            (PermissionError(13, SECRET, str(Path(self.temp.name) / "usajobs_job_history.json")), "file",
             "(PermissionError EACCES on usajobs_job_history.json)"),
            (KeyError(SECRET), "unexpected", "Unexpected error (KeyError)."),
        ]
        for exc, category, detail in cases:
            with self.subTest(category=category, detail=detail):
                reason = runner.failure_reason(exc)
                self.assertEqual(reason["category"], category)
                self.assertIn(detail, reason["detail"])
                self.assertNotIn(SECRET, json.dumps(reason))
                self.assertNotIn(self.temp.name, json.dumps(reason))
        self.assertEqual(runner.failure_reason(zipfile.BadZipFile(SECRET), "check")["category"], "report_check")

    def test_a_failed_validation_names_its_fixed_message_and_stage(self):
        def child(settings, out):
            make_reports(out)
            (out / OFFICE_REPORTS[1]).unlink()
        with patch.object(runner, "run_search", side_effect=child):
            code, outcome = runner.run(self.settings)
        self.assertEqual(code, 1)
        self.assertEqual(outcome["search_failure"], {"stage": "check", "category": "report_check",
                                                     "detail": "A report is missing or is not a regular file."})

    def test_older_failed_run_without_a_reason_still_delivers(self):
        folder = runner.new_run_dir(self.reports)
        runner.prepare_manifest(folder, {"status": "error", "finished_at": datetime.now(timezone.utc).isoformat(),
                                         "error": runner.FAILURE_MESSAGE}, failure=True)
        code, outcome = runner.run(self.settings, lambda run_dir: {"status": "accepted"}, deliver_run=folder.name)
        self.assertEqual(code, 1)
        self.assertNotIn("search_failure", outcome)


def run_folder(reports, day, *, delivery=None, ledgers=None):
    """An older run folder, named for a day in January 2026."""
    folder = reports / runner.RUNS_DIR / f"202601{day:02d}T120000Z-{day:012x}"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text("{}")
    if delivery is not None:
        (folder / "outcome.json").write_text(json.dumps({"delivery_status": delivery}))
    for channel, status in (ledgers or {}).items():
        (folder / f"delivery-{channel}.json").write_text(status if status.startswith("{") or status == "not json"
                                                         else json.dumps({"status": status}))
    return folder


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.reports = self.base / "reports"
        self.runs = self.reports / runner.RUNS_DIR

    def settings(self, report=None):
        return Settings(config={"report": report} if report is not None else {},
                        config_path=self.base / "usajobs-monitor.toml", reports_dir=self.reports,
                        decisions_path=self.base / "d.csv", resume_folder=None)

    def remaining(self):
        return sorted(path.name for path in self.runs.iterdir())

    def test_keeps_the_newest_runs_and_never_the_current_one(self):
        folders = [run_folder(self.reports, day, delivery="accepted") for day in range(1, 6)]
        result = runner.prune_runs(self.reports, 2, folders[-1].name)
        self.assertEqual(result, {"deleted": 3, "kept_for_delivery": 0, "errors": 0})
        self.assertEqual(self.remaining(), [folders[3].name, folders[4].name])
        # The current run is kept, and counted, even when its name sorts oldest (a clock set back).
        oldest = run_folder(self.reports, 1, delivery="accepted")
        runner.prune_runs(self.reports, 2, oldest.name)
        self.assertEqual(self.remaining(), [oldest.name, folders[4].name])
        runner.prune_runs(self.reports, 1, oldest.name)
        self.assertEqual(self.remaining(), [oldest.name])

    def test_keeps_runs_whose_delivery_is_pending_uncertain_or_failed(self):
        kept = [
            run_folder(self.reports, 1, ledgers={"email": "sending"}),
            run_folder(self.reports, 2, ledgers={"discord": "failed", "slack": "accepted"}),
            run_folder(self.reports, 3, ledgers={"ntfy": "unknown"}),
            run_folder(self.reports, 4, delivery="unknown"),
            run_folder(self.reports, 5, delivery="failed"),
            run_folder(self.reports, 6, ledgers={"email": "not json"}),
            run_folder(self.reports, 7, ledgers={"email": "[]"}),
        ]
        gone = [run_folder(self.reports, 8, delivery="accepted", ledgers={"email": "accepted", "slack": "accepted"}),
                run_folder(self.reports, 9, delivery="disabled"),
                run_folder(self.reports, 10, delivery="preview"),
                run_folder(self.reports, 11)]  # never delivered: stopped before its outcome was written
        current = run_folder(self.reports, 12, delivery="disabled")
        result = runner.prune_runs(self.reports, 1, current.name)
        self.assertEqual(result, {"deleted": len(gone), "kept_for_delivery": len(kept), "errors": 0})
        self.assertEqual(self.remaining(), sorted(f.name for f in [*kept, current]))

    def test_keeps_a_run_while_a_sender_holds_its_delivery_lock(self):
        busy = run_folder(self.reports, 1, delivery="accepted")
        current = run_folder(self.reports, 2)
        with exclusive_lock(busy / ".delivery.lock", "busy"):
            self.assertEqual(runner.prune_runs(self.reports, 1, current.name)["kept_for_delivery"], 1)
        self.assertTrue(busy.is_dir())
        self.assertEqual(runner.prune_runs(self.reports, 1, current.name)["deleted"], 1)
        self.assertFalse(busy.exists())
        odd = run_folder(self.reports, 1, delivery="accepted")
        (odd / ".delivery.lock").mkdir()  # not a lock file: never opened, and the run is kept
        self.assertEqual(runner.prune_runs(self.reports, 1, current.name)["kept_for_delivery"], 1)

    def test_touches_only_real_run_folders_and_never_follows_links(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("not the tool's")
        old = run_folder(self.reports, 1, delivery="accepted")
        (old / "linked.txt").symlink_to(outside / "keep.txt")
        linked_run = self.runs / "20250101T000000Z-aaaaaaaaaaaa"
        linked_run.symlink_to(outside, target_is_directory=True)
        others = [self.runs / "notes", self.runs / "20250101T000000Z-NOTAHEXNAME", self.runs / "2025-01-01"]
        for folder in others:
            folder.mkdir()
        (self.runs / "20250102T000000Z-bbbbbbbbbbbb").write_text("a file, not a folder")
        current = run_folder(self.reports, 2)
        result = runner.prune_runs(self.reports, 1, current.name)
        self.assertEqual(result, {"deleted": 1, "kept_for_delivery": 0, "errors": 0})
        self.assertFalse(old.exists())
        self.assertEqual((outside / "keep.txt").read_text(), "not the tool's")
        self.assertTrue(linked_run.is_symlink())
        self.assertTrue(all(folder.is_dir() for folder in others))
        self.assertTrue((self.runs / "20250102T000000Z-bbbbbbbbbbbb").is_file())

    def test_a_linked_runs_folder_is_left_alone(self):
        elsewhere = self.base / "elsewhere"
        self.reports = self.base / "linked-reports"
        self.reports.mkdir()
        self.runs = elsewhere / runner.RUNS_DIR
        folders = [run_folder(elsewhere, day, delivery="accepted") for day in (1, 2, 3)]
        (self.reports / runner.RUNS_DIR).symlink_to(self.runs, target_is_directory=True)
        self.assertEqual(runner.prune_runs(self.reports, 1, folders[-1].name)["deleted"], 0)
        self.assertTrue(all(folder.is_dir() for folder in folders))

    def test_run_prunes_only_after_a_successful_new_run(self):
        old = [run_folder(self.reports, day, delivery="accepted") for day in (1, 2)]
        with patch.object(runner, "run_search", side_effect=RuntimeError("down")):
            code, outcome = runner.run(self.settings({"keep_runs": 1}))
        self.assertEqual(code, 1)
        self.assertNotIn("runs_pruned", outcome)
        self.assertEqual(len(self.remaining()), 3)
        with patch.object(runner, "run_search", side_effect=lambda settings, out: make_reports(out)):
            code, outcome = runner.run(self.settings({"keep_runs": 1}))
        self.assertEqual(code, 0)
        self.assertEqual(outcome["runs_pruned"], {"deleted": 3, "kept_for_delivery": 0, "errors": 0})
        self.assertEqual(self.remaining(), [outcome["run_id"]])
        self.assertTrue(all(not folder.exists() for folder in old))
        # Delivering an earlier run again prunes nothing.
        older = run_folder(self.reports, 3, delivery="accepted")
        runner.prepare_manifest(older, make_reports(older))
        runner.run(self.settings({"keep_runs": 1}), lambda run_dir: {"status": "accepted"}, deliver_run=older.name)
        self.assertEqual(len(self.remaining()), 2)

    def test_a_cleanup_problem_never_fails_the_run(self):
        with patch.object(runner, "run_search", side_effect=lambda settings, out: make_reports(out)), \
                patch.object(runner, "prune_runs", side_effect=RuntimeError("unexpected")):
            code, outcome = runner.run(self.settings({"keep_runs": 1}))
        self.assertEqual((code, outcome["search_status"]), (0, "ok"))
        self.assertEqual(outcome["runs_pruned"], {"deleted": 0, "kept_for_delivery": 0, "errors": 1})

    def test_default_keeps_every_run(self):
        old = [run_folder(self.reports, day, delivery="accepted") for day in (1, 2, 3)]
        for report in (None, {"keep_runs": 0}):
            with self.subTest(report=report), \
                    patch.object(runner, "run_search", side_effect=lambda settings, out: make_reports(out)):
                code, outcome = runner.run(self.settings(report))
            self.assertEqual(code, 0)
            self.assertNotIn("runs_pruned", outcome)
        self.assertTrue(all(folder.is_dir() for folder in old))
        self.assertEqual(len(self.remaining()), 5)


if __name__ == "__main__":
    unittest.main()
