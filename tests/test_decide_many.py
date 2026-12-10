"""decide with several control numbers, and decide --listed for everything a run listed. All offline."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from usajobs_monitor import api, cli, runner, tracking
from usajobs_monitor.config import load_settings
from usajobs_monitor.tracking import load_decisions, save_decisions

RUN_ID = "20261209T120000Z-0123456789ab"


def entry(number, title, **extra):
    return {"control_number": number, "title": title, "agency": "Example Agency", **extra}


SUMMARY = {
    "status": "ok", "run_id": RUN_ID, "started_at": "2026-12-09T12:00:00+00:00",
    "matches": [entry("100", "Budget Analyst"), entry("101", "Budget &amp; Program Officer")],
    "watch_list": [entry("200", "Supervisory Budget Analyst")],
    "top_near_misses": [entry("300", "Program Analyst")],
    "near_miss_control_numbers": ["300", "301"],
    "near_misses_reported": 2,
    "closing_soon_jobs": [entry("101", "Budget Officer", list="match")],
    "applications_in_progress": [entry("900", "Not listed: an application")],
}


class DecideManyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Resolved, as the settings resolve their paths: on Windows the temporary folder
        # can be a short (8.3) name that resolving expands.
        self.base = Path(self.temp.name).resolve()
        self.config = self.base / "usajobs-monitor.toml"
        # Saving announcements and asking USAJOBS for statuses are tested with decide in
        # test_announcements; here they are off, and the API must not be called.
        self.config.write_text('[search]\nlocations = ["Denver, Colorado"]\ntarget_role_keywords = ["budget"]\n'
                               '[report]\nformats = ["html", "csv"]\napplication_status = false\n'
                               'save_announcements = false\n')
        for name in ("fetch_job", "fetch_opening_status"):
            patch.object(api, name, side_effect=AssertionError(f"decide called api.{name}")).start()
        self.addCleanup(patch.stopall)
        self.reports = self.base / "reports"
        self.reports.mkdir()
        (self.reports / "usajobs_job_history.json").write_text(json.dumps({"jobs": {
            "100": {"title": "Budget Analyst", "agency": "Example Agency"},
            "301": {"title": "Auditor", "agency": "Other Agency"}}}))
        self.write_summary(SUMMARY)
        self.decisions = self.base / "job_decisions.csv"
        self.backup = self.base / "job_decisions.csv.bak"

    def write_summary(self, summary, folder=None):
        path = (folder or self.reports) / runner.SUMMARY
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary))

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["decide", *argv, "--config", str(self.config)])
        return code, out.getvalue(), err.getvalue()

    def statuses(self):
        return {number: d["status"] for number, d in load_decisions(self.decisions)[0].items()}

    def test_words_split_into_numbers_status_and_note(self):
        split = cli.split_decide_words
        self.assertEqual(split(["812345600", "applied", "sent", "10/14"]), (["812345600"], "applied", ["sent", "10/14"]))
        self.assertEqual(split(["111", " 222 ", "333", "not_interested", "3", "roles"]),
                         (["111", "222", "333"], "not_interested", ["3", "roles"]))
        self.assertEqual(split(["not interested"]), ([], "not interested", []))
        self.assertEqual(split(["111", "222"]), (["111", "222"], None, []))
        self.assertEqual(split([]), ([], None, []))

    def test_several_numbers_get_one_status_and_note(self):
        code, out, err = self.cli("111", "100", "301", "111", "not_interested", "wrong", "series")
        self.assertEqual(code, 0, err)
        decisions = load_decisions(self.decisions)[0]
        self.assertEqual(list(decisions), ["111", "100", "301"])  # a repeated number is recorded once
        self.assertEqual({d["note"] for d in decisions.values()}, {"wrong series"})
        self.assertEqual((decisions["301"]["title"], decisions["301"]["agency"]), ("Auditor", "Other Agency"))
        self.assertIn("3 recorded, 0 skipped, 1 unknown", out)
        self.assertIn("not in the last run's history", err)
        self.assertIn("111", err)
        self.assertIn("hidden from the next run", out)
        self.assertFalse(self.backup.exists())  # there was no earlier file to keep
        code, _, err = self.cli("100", "301", "watching", "--note", "pay is close")
        self.assertEqual(code, 0, err)
        decisions = load_decisions(self.decisions)[0]
        self.assertEqual((decisions["100"]["status"], decisions["100"]["note"]), ("watching", "pay is close"))
        self.assertEqual(decisions["111"]["status"], "not_interested")

    def test_single_number_reads_and_writes_as_before(self):
        self.decisions.write_text("control_number,status,note\n100,watching,\n", encoding="utf-8")
        code, out, err = self.cli("100", "applied", "--applied-on", "2026-10-02", "sent", "late")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"Marked 100 (Budget Analyst, Example Agency) as applied (was watching). "
                              f"Saved in {self.decisions}.\n")
        self.assertEqual(err, "")
        decision = load_decisions(self.decisions)[0]["100"]
        self.assertEqual((decision["applied_on"], decision["note"]), ("2026-10-02", "sent late"))
        self.assertEqual(self.backup.read_text(encoding="utf-8"), "control_number,status,note\n100,watching,\n")
        code, out, _ = self.cli("555", "clear")
        self.assertEqual((code, out), (0, "555 had no decision; nothing changed.\n"))
        self.assertIn("100,watching", self.backup.read_text(encoding="utf-8"))  # nothing written, backup kept

    def test_listed_records_every_listed_posting_except_some(self):
        code, out, err = self.cli("--listed", "not_interested", "--except", "100", "999", "--note", "not my series")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.statuses(), dict.fromkeys(["101", "200", "300", "301"], "not_interested"))
        decisions = load_decisions(self.decisions)[0]
        self.assertEqual({d["note"] for d in decisions.values()}, {"not my series"})
        self.assertEqual(decisions["101"]["title"], "Budget & Program Officer")  # from the run, decoded
        self.assertEqual(decisions["301"]["title"], "Auditor")  # a near miss named by number: from history
        self.assertIn(f"Run {RUN_ID} listed 5 postings (2 matches, 1 on the watch list, 2 near misses).", out)
        self.assertIn("left out with --except", out)
        self.assertIn("4 recorded, 1 skipped, 1 unknown", out)
        self.assertIn("didn't list: 999", err)
        self.assertNotIn("900", out)  # applications in progress aren't a list

    def test_except_before_the_status_and_note_words(self):
        code, out, err = self.cli("--listed", "--except", "100,101", "not_interested", "dod,", "roles")
        self.assertEqual(code, 0, err)
        self.assertEqual(set(self.statuses()), {"200", "300", "301"})
        self.assertEqual({d["note"] for d in load_decisions(self.decisions)[0].values()}, {"dod, roles"})
        code, out, err = self.cli("--listed", "watching", "--except", "200", "301", "--dry-run", "pay, maybe")
        self.assertEqual(code, 0, err)
        self.assertIn("Would mark as watching (2):", out)  # 100 and 101, left out above
        self.assertIn("300          Program Analyst, Example Agency: marked not interested; --force replaces it", out)

    def test_dry_run_writes_nothing(self):
        code, out, err = self.cli("--listed", "not_interested", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Would mark as not interested (5):", out)
        self.assertIn("Dry run: nothing was saved.", out)
        self.assertFalse(self.decisions.exists())
        original = "control_number,status,note\n200,applied,\n"
        self.decisions.write_text(original, encoding="utf-8")
        for argv in (("--listed", "not_interested", "--dry-run", "--force"), ("100", "101", "watching", "--dry-run"),
                     ("200", "clear", "--dry-run"), ("100", "applied", "--dry-run")):
            code, out, err = self.cli(*argv)
            self.assertEqual(code, 0, err)
            self.assertIn("Dry run: nothing was saved.", out)
        self.assertEqual(self.decisions.read_text(encoding="utf-8"), original)
        self.assertFalse(self.backup.exists())

    def test_listed_skips_decided_postings_unless_forced(self):
        self.decisions.write_text("control_number,status,note\n100,applied,sent\n101,interview,\n200,watching,\n"
                                  "300,offer,\n301,not_interested,old\n", encoding="utf-8")
        code, out, err = self.cli("--listed", "not_interested")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.statuses(), {"100": "applied", "101": "interview", "200": "watching", "300": "offer",
                                           "301": "not_interested"})
        self.assertIn("marked applied; --force replaces it", out)
        self.assertIn("marked watching; --force replaces it", out)
        self.assertIn("already not interested", out)
        self.assertIn("0 recorded, 5 skipped, 0 unknown. Nothing changed.", out)
        self.assertFalse(self.backup.exists())
        code, out, err = self.cli("--listed", "watching", "--force", "--except", "100")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.statuses(), {"100": "applied", "101": "watching", "200": "watching", "300": "watching",
                                           "301": "watching"})
        self.assertIn("(match; was interview)", out)
        decision = load_decisions(self.decisions)[0]["301"]
        self.assertEqual(decision["note"], "old")  # no new note keeps the old one

    def test_one_write_per_command_with_a_backup_of_the_file_before_it(self):
        original = "control_number,status,note,my_column\n100,watching,,keep me\n"
        self.decisions.write_text(original, encoding="utf-8")
        writes = []
        real = tracking._write_decision_rows
        with patch.object(tracking, "_write_decision_rows", side_effect=lambda *a: writes.append(1) or real(*a)):
            self.assertEqual(self.cli("--listed", "not_interested")[0], 0)
            self.assertEqual(len(writes), 1)
            self.assertEqual(self.backup.read_text(encoding="utf-8"), original)
            after_first = self.decisions.read_text(encoding="utf-8")
            self.assertEqual(self.cli("111", "222", "333", "applied")[0], 0)
            self.assertEqual(len(writes), 2)
            self.assertEqual(self.backup.read_text(encoding="utf-8"), after_first)
        self.assertIn("keep me", self.decisions.read_text(encoding="utf-8"))

    def test_save_decisions_clears_several_and_writes_nothing_when_none_had_one(self):
        self.decisions.write_text("control_number,status,note\n111,applied,\n", encoding="utf-8")
        previous = save_decisions(self.decisions, ["222", "333"], "clear")
        self.assertEqual(previous, {"222": None, "333": None})
        self.assertFalse(self.backup.exists())
        previous = save_decisions(self.decisions, ["111", "222"], "clear")
        self.assertEqual(previous["111"]["status"], "applied")
        self.assertEqual(load_decisions(self.decisions)[0], {})
        with self.assertRaises(ValueError):
            save_decisions(self.decisions, ["111", "abc"], "applied")

    def test_another_run_and_unusable_runs(self):
        older = dict(SUMMARY, run_id="20261201T120000Z-00000000000a", matches=[entry("400", "Analyst")],
                     watch_list=[], closing_soon_jobs=[], near_misses_reported=7,
                     top_near_misses=[entry(str(n), "Near") for n in range(500, 505)])
        del older["near_miss_control_numbers"]  # written before the full list was recorded
        self.write_summary(older, self.reports / "runs" / older["run_id"])
        code, out, err = self.cli("--listed", "not_interested", "--run", older["run_id"])
        self.assertEqual(code, 0, err)
        self.assertEqual(set(self.statuses()), {"400", "500", "501", "502", "503", "504"})
        self.assertIn("Only 5 of its 7 near misses are named", out)
        code, _, err = self.cli("--listed", "not_interested", "--run", "20261201T120000Z-00000000000b")
        self.assertEqual(code, 2)
        self.assertIn("no run", err)
        self.write_summary({"status": "error", "run_id": RUN_ID})
        code, _, err = self.cli("--listed", "not_interested")
        self.assertEqual(code, 2)
        self.assertIn("did not finish", err)
        (self.reports / runner.SUMMARY).unlink()
        code, _, err = self.cli("--listed", "not_interested")
        self.assertEqual(code, 2)
        self.assertIn("no run yet", err)

    def test_mistakes_are_refused_before_anything_is_written(self):
        for argv, message in ((("--listed", "clear"), "doesn't clear"),
                              (("--listed", "100", "not_interested"), "not control numbers"),
                              (("--listed",), "give a status"),
                              (("--listed", "maybe"), "unknown status"),
                              (("100", "applied", "--except", "101"), "go with --listed"),
                              (("100", "applied", "--force"), "go with --listed"),
                              (("not_interested",), "before the status"),
                              (("100", "101"), "give a status"),
                              (("100", "101", "maybe"), "unknown status"),
                              (("abc", "applied"), "control number is the number"),
                              (("100", "applied", "--note", "a", "b"), "not both")):
            code, _, err = self.cli(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(message, err, argv)
        self.assertFalse(self.decisions.exists())


def posting(number, title, pay):
    return {"PositionTitle": title, "OrganizationName": "Department of Example",
            "PositionURI": f"https://www.usajobs.gov/job/{number}",
            "PositionRemuneration": [{"MinimumRange": "90000", "MaximumRange": str(pay)}],
            "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}],
            "JobGrade": [{"Code": "GS"}], "ApplicationCloseDate": "2099-01-31T23:59:59.9970",
            "UserArea": {"Details": {"HiringPath": ["public"], "LowGrade": "12", "HighGrade": "13"}}}


PROFILE = """
[search]
locations = ["Denver, Colorado"]
target_role_keywords = ["budget analyst"]
[filters]
salary_upper_must_exceed = 100000
[eligibility]
presets = ["public"]
[report]
formats = ["csv"]
"""


class ListedAfterARunTests(unittest.TestCase):
    """A real run's summary names every near miss, not only the five the digest shows."""

    def test_listed_hides_everything_the_run_listed(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = Path(temp.name) / "profile.toml"
        config.write_text(PROFILE)
        jobs = [posting(111111111, "Budget Analyst", 150000)]
        jobs += [posting(222222200 + n, f"Budget Analyst {n}", 95000) for n in range(7)]
        patch.object(api, "search_all_jobs", return_value=(jobs, 1, [])).start()
        self.addCleanup(patch.stopall)
        settings = load_settings(config, {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k"})
        self.assertTrue(runner.execute_search(settings)[1])
        summary = json.loads((settings.reports_dir / runner.SUMMARY).read_text())
        self.assertEqual(len(summary["top_near_misses"]), 5)
        self.assertEqual(len(summary["near_miss_control_numbers"]), 7)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["decide", "--listed", "not_interested", "--except", "222222206", "--config", str(config)])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("listed 8 postings (1 match, 7 near misses)", out.getvalue())
        self.assertEqual(len(load_decisions(settings.decisions_path)[0]), 7)
        self.assertTrue(runner.execute_search(settings)[1])
        summary = json.loads((settings.reports_dir / runner.SUMMARY).read_text())
        self.assertEqual(summary["matches"], [])
        self.assertEqual(summary["near_miss_control_numbers"], ["222222206"])
        self.assertEqual(summary["hidden_not_interested"], 7)


if __name__ == "__main__":
    unittest.main()
