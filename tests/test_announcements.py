"""Keeping applications current: the announcement's USAJOBS status, and a saved copy of it. All offline."""

import contextlib
import io
import json
import os
from datetime import date, datetime, timezone
from email.message import Message
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from usajobs_monitor import announcements, api, cli, runner, tracking
from usajobs_monitor.config import ConfigError, load_settings, validate_config
from usajobs_monitor.digest import build_digest, chat_text, plain_text
from usajobs_monitor.reports import HTML_NAME

from test_outputs import PROFILE, posting

TODAY = date(2026, 11, 23)
MINIMAL = {"search": {"locations": ["Arlington, Virginia"], "target_role_keywords": ["budget analyst"]}}
CREDENTIALS = {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k", "USAJOBS_KEYRING": "0"}


def decision(status, applied_on="2026-11-01", title="Budget Analyst"):
    return {"status": status, "note": "", "title": title, "agency": "Example Agency",
            "applied_on": applied_on, "decided_on": applied_on}


def answer(payload):
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = (
        payload if isinstance(payload, bytes) else json.dumps(payload).encode())
    return response


def full_posting(number=812345600, title="Budget Analyst"):
    job = posting(number, title, 150000)
    job["UserArea"]["Details"].update({
        "JobSummary": "Lead the budget office.\n\nReports to the director.",
        "MajorDuties": ["Formulate the budget.", "Brief <b>leaders</b> & staff."],
        "Requirements": "U.S. citizenship.", "Education": "None required.",
        "Evaluations": "Resume review.", "HowToApply": "Apply online by the closing date.",
        "KeyRequirements": ["Background check", "Financial disclosure"],
        "WhoMayApply": {"Name": "United States Citizens", "Code": "15514"}})
    job.update({"QualificationSummary": "One year of specialized experience at GS-12. " * 80,
                "PositionID": "EX-26-001", "PositionStartDate": "2026-11-01T00:00:00",
                "ApplyURI": ["https://www.usajobs.gov:443/GetJob/ViewDetails/812345600?PostingChannelID="]})
    return job


class StatusLookupTests(unittest.TestCase):
    def fetch(self, outcomes, numbers=("812345600", "812345700")):
        with mock.patch.object(api, "urlopen", side_effect=outcomes) as urlopen:
            try:
                return api.fetch_opening_status(list(numbers)), urlopen
            except RuntimeError as exc:
                return exc, urlopen

    def test_one_request_per_number_without_a_key(self):
        # The API answers HTTP 400 to a list of control numbers, so each is its own request.
        first = {"paging": {"metadata": {"totalCount": 2}}, "data": [
            {"usajobsControlNumber": 999, "positionOpeningStatus": "Job closed"},  # not asked for
            {"usajobsControlNumber": 812345600, "positionOpeningStatus": "Applications  under review",
             "positionOpenDate": "2026-10-01T00:00:00", "positionCloseDate": "2026-10-15T23:59:59",
             "positionExpireDate": "1900-01-01T00:00:00"}]}
        second = {"data": [{"usajobsControlNumber": 812345700, "positionOpeningStatus": None}]}
        found, urlopen = self.fetch([answer(first), answer(second)])
        self.assertEqual(found, {"812345600": {"status": "Applications under review", "open_date": "2026-10-01",
                                               "close_date": "2026-10-15", "expire_date": ""}})
        self.assertEqual([c.args[0].full_url for c in urlopen.call_args_list],
                         ["https://data.usajobs.gov/api/historicjoa?USAJOBSControlNumbers=812345600",
                          "https://data.usajobs.gov/api/historicjoa?USAJOBSControlNumbers=812345700"])
        for call in urlopen.call_args_list:
            self.assertIsNone(call.args[0].get_header("Authorization-key"))
            self.assertNotIn("@", call.args[0].get_header("User-agent"))
            self.assertEqual(call.kwargs["timeout"], api.STATUS_TIMEOUT)

    def test_at_most_the_cap_and_each_number_once(self):
        numbers = [str(812345600 + i) for i in range(api.MAX_STATUS_LOOKUPS + 3)]
        found, urlopen = self.fetch([answer({"data": []})] * api.MAX_STATUS_LOOKUPS,
                                    numbers=[numbers[0], *numbers])
        self.assertEqual(found, {})
        self.assertEqual([c.args[0].full_url.rpartition("=")[2] for c in urlopen.call_args_list],
                         numbers[:api.MAX_STATUS_LOOKUPS])

    def test_failures_are_fixed_text_and_never_retried(self):
        error = HTTPError(api.HISTORIC_JOA_URL, 503, "x", Message(), io.BytesIO(b"secret body"))
        for outcome, expected in ((error, "HTTP 503"), (URLError("down"), "Unable to reach"),
                                  (TimeoutError(), "Unable to reach"), (answer(b"<html>"), "JSON"),
                                  (answer({"data": "x"}), "data list"), (answer([]), "data list")):
            result, urlopen = self.fetch([outcome])
            self.assertIsInstance(result, api.StatusLookupError)
            self.assertIn(expected, str(result))
            self.assertNotIn("secret", str(result))
            self.assertEqual((urlopen.call_count, result.found), (1, {}))

    def test_a_failure_stops_the_rest_and_keeps_what_was_found(self):
        ok = answer({"data": [{"usajobsControlNumber": 812345600, "positionOpeningStatus": "Job closed"}]})
        result, urlopen = self.fetch([ok, TimeoutError()], numbers=("812345600", "812345700", "812345800"))
        self.assertIsInstance(result, api.StatusLookupError)
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(list(result.found), ["812345600"])

    def test_no_numbers_no_request(self):
        found, urlopen = self.fetch([], numbers=["", "abc"])
        self.assertEqual((found, urlopen.call_count), ({}, 0))


class OpeningStatusTests(unittest.TestCase):
    decisions = {"1": decision("applied"), "2": decision("interview"), "3": decision("rejected"),
                 "4": decision("watching")}

    def test_asks_only_for_applications_in_progress(self):
        with mock.patch.object(api, "fetch_opening_status", return_value={"1": {"status": "Job closed"}}) as fetch:
            found = announcements.opening_statuses(validate_config(MINIMAL)[0], self.decisions, TODAY)
        self.assertEqual(found, ({"1": {"status": "Job closed"}}, []))
        self.assertEqual(sorted(fetch.call_args.args[0]), ["1", "2"])

    def test_off_or_nothing_in_progress_asks_nothing(self):
        off = validate_config({**MINIMAL, "report": {"application_status": False}})[0]
        with mock.patch.object(api, "fetch_opening_status") as fetch:
            self.assertEqual(announcements.opening_statuses(off, self.decisions, TODAY), ({}, []))
            self.assertEqual(announcements.opening_statuses(validate_config(MINIMAL)[0],
                                                            {"3": decision("rejected")}, TODAY), ({}, []))
        fetch.assert_not_called()

    def test_a_failure_is_a_warning(self):
        config = validate_config(MINIMAL)[0]
        for error, said in ((RuntimeError("Unable to reach the USAJOBS Historic JOA API (URLError)"), "URLError"),
                            (KeyError("odd"), "KeyError")):
            with mock.patch.object(api, "fetch_opening_status", side_effect=error):
                found, warnings = announcements.opening_statuses(config, self.decisions, TODAY)
            self.assertEqual(found, {})
            self.assertIn(said, warnings[0])
            self.assertIn("the next run checks again", warnings[0])

    def test_a_failure_partway_keeps_the_statuses_found(self):
        error = api.StatusLookupError("Unable to reach the USAJOBS Historic JOA API (TimeoutError)",
                                      {"1": {"status": "Job closed"}})
        with mock.patch.object(api, "fetch_opening_status", side_effect=error):
            found, warnings = announcements.opening_statuses(validate_config(MINIMAL)[0], self.decisions, TODAY)
        self.assertEqual(found, {"1": {"status": "Job closed"}})
        self.assertIn("TimeoutError). Some of your applications are listed without", warnings[0])

    def test_settings_default_on_and_are_checked(self):
        report = validate_config(MINIMAL)[0]["report"]
        self.assertIs(report["application_status"], True)
        self.assertIs(report["save_announcements"], True)
        for key in ("application_status", "save_announcements"):
            with self.assertRaises(ConfigError) as caught:
                validate_config({**MINIMAL, "report": {key: "yes"}})
            self.assertTrue(any(f"report.{key}" in e for e in caught.exception.errors))


class StatusTextTests(unittest.TestCase):
    def apps(self, statuses, decisions=None):
        decisions = decisions or {"100": decision("applied"), "200": decision("interview"),
                                  "300": decision("cancelled")}
        return {a["control_number"]: a for a in tracking.applications(decisions, TODAY, statuses=statuses)}

    def test_status_is_shown_and_your_decision_is_left_alone(self):
        apps = self.apps({"100": {"status": "Applications under review"}})
        self.assertEqual(apps["100"]["status"], "applied")
        flags, facts = tracking.application_text(apps["100"])
        self.assertEqual(flags, ["APPLIED"])
        self.assertEqual(facts[-1], "USAJOBS: applications under review")
        self.assertEqual(tracking.application_text(apps["200"])[1][-1], "applied Nov 1 (22 days ago)")

    def test_a_canceled_job_suggests_the_decide_command(self):
        apps = self.apps({"200": {"status": "Job canceled"}, "300": {"status": "Job canceled"}})
        flags, facts = tracking.application_text(apps["200"])
        self.assertEqual(flags, ["INTERVIEW", "JOB CANCELED"])
        self.assertEqual(facts[-1], "USAJOBS: job canceled (to record that: usajobs-monitor decide 200 cancelled)")
        self.assertEqual(tracking.normalize_status("cancelled"), "cancelled")
        # Already recorded as cancelled: no flag, no suggestion.
        self.assertEqual(tracking.application_text(apps["300"]),
                         (["CANCELLED"], ["Example Agency", "applied Nov 1 (22 days ago)", "USAJOBS: job canceled"]))

    def test_decide_list(self):
        decisions = {"100": decision("applied"), "200": decision("offer")}
        lines = tracking.decision_lines(decisions, TODAY, statuses={"100": {"status": "Job canceled"},
                                                                    "200": {"status": "Position filled"}})
        text = "\n".join(lines)
        self.assertIn("applied 2026-11-01 (22 days ago); USAJOBS: job canceled (to record that: "
                      "usajobs-monitor decide 100 cancelled)", text)
        self.assertIn("USAJOBS: position filled", text)
        self.assertNotIn("USAJOBS", "\n".join(tracking.decision_lines(decisions, TODAY)))

    def test_digest_and_chat(self):
        apps = [a for a in self.apps({"200": {"status": "Job canceled"}}).values() if a["active"]]
        summary = {"jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 0,
                   "target_agency_matches": 0, "near_misses_reported": 0, "applications_in_progress": apps}
        digest = build_digest({"status": "ok", "run_id": "run"}, summary, datetime(2026, 11, 23, tzinfo=timezone.utc))
        item = next(i for i in digest.sections[-1].items if i.url.endswith("/200"))
        self.assertEqual(item.title, "Budget Analyst [INTERVIEW, JOB CANCELED]")
        self.assertIn("USAJOBS: job canceled (to record that: usajobs-monitor decide 200 cancelled)", item.details[0])
        self.assertIn("usajobs-monitor decide 200 cancelled", plain_text(digest))
        self.assertIn("JOB CANCELED", chat_text(digest, limit=2000))

    def test_digest_entries_are_checked(self):
        summary = {"jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 0,
                   "target_agency_matches": 0, "near_misses_reported": 0, "applications_in_progress": [
                       {"title": "A", "status": "applied", "control_number": "1; rm -rf /",
                        "usajobs_status": {"status": "Job   canceled\n" + "x" * 500}},
                       {"title": "B", "status": "applied", "usajobs_status": ["Job canceled"]}]}
        items = build_digest({"status": "ok", "run_id": "run"}, summary,
                             datetime(2026, 11, 23, tzinfo=timezone.utc)).sections[-1].items
        self.assertEqual(items[0].title, "A [APPLIED, JOB CANCELED]")
        self.assertNotIn("to record that", items[0].details[0])  # no control number to suggest
        self.assertLess(len(items[0].details[0]), 200)
        self.assertEqual(items[1].title, "B [APPLIED]")


class SavedCopyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name) / "announcements"

    def test_json_and_a_readable_escaped_page(self):
        job = full_posting(title="Analyst <script>alert(1)</script>")
        self.assertTrue(announcements.save_copy(self.folder, job, TODAY))
        record = json.loads((self.folder / "812345600.json").read_text(encoding="utf-8"))
        self.assertEqual((record["control_number"], record["saved_on"]), ("812345600", "2026-11-23"))
        self.assertEqual(record["posting"], job)  # everything, including the full qualifications
        page = (self.folder / "812345600.html").read_text(encoding="utf-8")
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertNotIn("<script>", page)
        self.assertIn("Analyst &lt;script&gt;", page)
        self.assertIn("Brief &lt;b&gt;leaders&lt;/b&gt; &amp; staff.", page)
        for text in ("Department of Example", "GS 12 - 13", "$90,000 - $150,000", "2026-11-01", "2099-01-31",
                     "United States Citizens", "EX-26-001", "Lead the budget office.", "Formulate the budget.",
                     "Financial disclosure", "U.S. citizenship.", "Resume review.", "Apply online by the closing date.",
                     "https://www.usajobs.gov/job/812345600"):
            self.assertIn(text, page)
        self.assertEqual(page.count("One year of specialized experience"), 80)  # not cut at 2,000 characters
        self.assertIn('href="https://www.usajobs.gov:443/GetJob/ViewDetails/812345600?PostingChannelID="', page)

    def test_only_https_links(self):
        job = {**full_posting(), "ApplyURI": ["javascript:alert(1)"]}
        announcements.save_copy(self.folder, job, TODAY)
        page = (self.folder / "812345600.html").read_text(encoding="utf-8")
        self.assertNotIn("javascript", page)
        self.assertNotIn(">Apply<", page)

    def test_an_existing_copy_is_never_replaced(self):
        self.folder.mkdir()
        (self.folder / "812345600.json").write_text("mine", encoding="utf-8")
        self.assertFalse(announcements.save_copy(self.folder, full_posting(), TODAY))
        self.assertEqual((self.folder / "812345600.json").read_text(encoding="utf-8"), "mine")
        self.assertTrue((self.folder / "812345600.html").is_file())  # the missing page is added
        (self.folder / "812345600.html").write_text("mine too", encoding="utf-8")
        announcements.save_copy(self.folder, full_posting(title="Changed"), TODAY)
        self.assertEqual((self.folder / "812345600.html").read_text(encoding="utf-8"), "mine too")

    def test_no_control_number_no_copy(self):
        self.assertFalse(announcements.save_copy(self.folder, {"PositionTitle": "x"}, TODAY))
        self.assertFalse(self.folder.exists())


class RunTests(unittest.TestCase):
    """A full run with the search, the status lookup and the posting lookup mocked."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Resolved, as the settings resolve their paths: on Windows the temporary folder
        # can be a short (8.3) name that resolving expands.
        self.base = Path(self.temp.name).resolve()
        self.folder = self.base / "announcements"
        jobs = [full_posting(111111111, "In This Run")]
        mock.patch.object(api, "search_all_jobs", return_value=(jobs, 1, [])).start()
        self.status = mock.patch.object(api, "fetch_opening_status", return_value={
            "111111111": {"status": "Accepting applications", "close_date": "2099-01-31"},
            "222222222": {"status": "Job canceled", "close_date": "2026-01-15"},
            "333333333": {"status": "Applications under review", "close_date": ""}}).start()
        self.lookup = mock.patch.object(api, "fetch_job", side_effect=lambda number, *a, **k: (
            full_posting(int(number), "Looked Up") if number == "333333333" else None)).start()
        self.addCleanup(mock.patch.stopall)
        rows = ["111111111,applied", "222222222,interview", "333333333,applied", "444444444,rejected",
                "555555555,watching"]
        (self.base / "job_decisions.csv").write_text(
            "control_number,status,note,title,agency,applied_on,decided_on\n"
            + "".join(f"{row},,Title {n},Example Agency,2026-11-01,2026-11-01\n" for n, row in enumerate(rows)),
            encoding="utf-8")

    def run_once(self, report=""):
        path = self.base / "profile.toml"
        path.write_text(PROFILE.format(formats=json.dumps(["html"])).replace("[report]\n", f"[report]\n{report}"))
        settings = load_settings(path, {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k"})
        folder, ok = runner.execute_search(settings)
        self.assertTrue(ok)
        return folder, json.loads((folder / runner.SUMMARY).read_text())

    def test_status_in_reports_and_copies_saved(self):
        folder, summary = self.run_once()
        self.assertEqual(sorted(self.status.call_args.args[0]), ["111111111", "222222222", "333333333"])
        shown = {a["control_number"]: a["usajobs_status"].get("status") for a in summary["applications_in_progress"]}
        self.assertEqual(shown, {"111111111": "Accepting applications", "222222222": "Job canceled",
                                 "333333333": "Applications under review"})
        page = (folder / HTML_NAME).read_text()
        self.assertIn("USAJOBS: job canceled (to record that: usajobs-monitor decide 222222222 cancelled)", page)
        self.assertIn("JOB CANCELED", page)
        # Your decisions are never changed.
        self.assertIn("222222222,interview", (self.base / "job_decisions.csv").read_text())
        # In this run: saved from the results. Not in it: looked up, unless it has closed.
        self.assertEqual(sorted(summary["announcements_saved"]), ["111111111", "333333333"])
        self.assertEqual([c.args[0] for c in self.lookup.call_args_list], ["333333333"])
        self.assertEqual(self.lookup.call_args.kwargs, {"attempts": 1})
        self.assertIn("In This Run", (self.folder / "111111111.html").read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()),
                         ["111111111.html", "111111111.json", "333333333.html", "333333333.json"])
        # The next run finds the copies and leaves them be.
        before = (self.folder / "111111111.json").read_text(encoding="utf-8")
        self.lookup.reset_mock()
        _, summary = self.run_once()
        self.assertEqual((summary["announcements_saved"], self.lookup.call_count), ([], 0))
        self.assertEqual((self.folder / "111111111.json").read_text(encoding="utf-8"), before)

    def test_a_failed_status_check_is_a_warning_not_a_failure(self):
        self.status.side_effect = RuntimeError("Unable to reach the USAJOBS Historic JOA API (URLError)")
        self.lookup.side_effect = RuntimeError("USAJOBS API returned HTTP 500: body")
        _, summary = self.run_once()
        self.assertEqual([a["usajobs_status"] for a in summary["applications_in_progress"]], [{}, {}, {}])
        warnings = "\n".join(summary["search_warnings"])
        self.assertIn("Application status: Unable to reach the USAJOBS Historic JOA API (URLError)", warnings)
        self.assertIn("couldn't look up 222222222, 333333333 on USAJOBS", warnings)  # no close dates known
        self.assertNotIn("body", warnings)
        self.assertEqual(summary["announcements_saved"], ["111111111"])

    def test_lookups_per_run_are_capped(self):
        rows = "".join(f"{900000000 + n},applied,,,,2026-11-01,2026-11-01\n" for n in range(8))
        with (self.base / "job_decisions.csv").open("a", encoding="utf-8") as f:
            f.write(rows)
        self.run_once()
        self.assertEqual(self.lookup.call_count, announcements.MAX_LOOKUPS)

    def test_both_can_be_switched_off(self):
        _, summary = self.run_once("application_status = false\nsave_announcements = false\n")
        self.status.assert_not_called()
        self.lookup.assert_not_called()
        self.assertFalse(self.folder.exists())
        self.assertEqual(summary["announcements_saved"], [])
        self.assertNotIn("USAJOBS:", json.dumps(summary["applications_in_progress"]))

    def test_no_status_check_when_applications_are_not_listed(self):
        self.run_once("applications = false\n")
        self.status.assert_not_called()
        self.assertTrue((self.folder / "111111111.json").is_file())  # copies don't depend on the list


class DecideTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Resolved, as the settings resolve their paths: on Windows the temporary folder
        # can be a short (8.3) name that resolving expands.
        self.base = Path(self.temp.name).resolve()
        self.config = self.base / "usajobs-monitor.toml"
        self.config.write_text('[search]\nlocations = ["Denver, Colorado"]\ntarget_role_keywords = ["budget"]\n')
        self.folder = self.base / "announcements"
        self.lookup = mock.patch.object(api, "fetch_job", return_value=full_posting()).start()
        self.status = mock.patch.object(api, "fetch_opening_status", return_value={}).start()
        mock.patch.dict(os.environ, CREDENTIALS).start()
        self.addCleanup(mock.patch.stopall)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*argv, "--config", str(self.config)])
        return code, out.getvalue(), err.getvalue()

    def test_marking_applied_saves_a_copy_once(self):
        code, out, err = self.cli("decide", "812345600", "applied", "sent")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Saved a copy of the announcement: {self.folder / '812345600.html'}", out)
        self.assertEqual(self.lookup.call_args.args[0], "812345600")
        self.assertEqual(self.lookup.call_args.args[1], {"email": "me@example.invalid", "api_key": "k"})
        self.assertTrue((self.folder / "812345600.json").is_file())
        self.lookup.reset_mock()
        code, out, _ = self.cli("decide", "812345600", "interview")
        self.assertEqual(code, 0)
        self.assertNotIn("copy", out)
        self.lookup.assert_not_called()

    def test_other_statuses_and_the_switch_save_nothing(self):
        for status in ("watching", "not_interested", "rejected", "clear"):
            self.assertEqual(self.cli("decide", "812345600", status)[0], 0)
        self.config.write_text(self.config.read_text() + "[report]\nsave_announcements = false\n")
        self.assertEqual(self.cli("decide", "812345600", "applied")[0], 0)
        self.lookup.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_problems_are_warnings_and_the_decision_is_kept(self):
        for name in ("USAJOBS_EMAIL", "USAJOBS_API_KEY"):
            os.environ.pop(name)
        code, out, err = self.cli("decide", "812345600", "applied")
        self.assertEqual(code, 0)
        self.assertIn("Marked 812345600 as applied", out)
        self.assertIn("warning: No copy of the announcement was saved: the USAJOBS credentials aren't set here", err)
        self.lookup.assert_not_called()
        os.environ.update(CREDENTIALS)
        self.lookup.side_effect = RuntimeError("USAJOBS API returned HTTP 500: body")
        code, _, err = self.cli("decide", "812345600", "offer")
        self.assertEqual(code, 0)
        self.assertIn("USAJOBS didn't answer", err)
        self.assertNotIn("body", err)
        self.lookup.side_effect, self.lookup.return_value = None, None
        self.assertIn("doesn't list it now", self.cli("decide", "812345600", "interview")[2])
        self.assertFalse(self.folder.exists())

    def test_several_numbers_save_each_copy_once_and_other_statuses_ask_nothing(self):
        self.lookup.side_effect = lambda number, *args, **kwargs: full_posting(int(number))
        reports = self.base / "reports"
        reports.mkdir()
        (reports / runner.SUMMARY).write_text(json.dumps({
            "status": "ok", "run_id": "20261209T120000Z-0123456789ab",
            "matches": [{"control_number": "812345600", "title": "Budget Analyst"},
                        {"control_number": "812345700", "title": "Budget Officer"}]}))
        code, out, err = self.cli("decide", "--listed", "not_interested")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("2 recorded", out)
        self.lookup.assert_not_called()
        self.status.assert_not_called()
        self.assertEqual(self.cli("decide", "812345600", "812345700", "applied", "--dry-run")[0], 0)
        self.lookup.assert_not_called()
        code, out, err = self.cli("decide", "812345600", "812345700", "applied")
        self.assertEqual(code, 0, err)
        self.assertEqual([c.args[0] for c in self.lookup.call_args_list], ["812345600", "812345700"])
        self.assertEqual(out.count("Saved a copy of the announcement"), 2)
        self.assertTrue((self.folder / "812345700.json").is_file())
        self.lookup.reset_mock()
        self.assertEqual(self.cli("decide", "812345600", "812345700", "interview")[0], 0)
        self.lookup.assert_not_called()  # both have copies

    def test_several_numbers_look_up_at_most_five_and_stop_at_a_problem(self):
        self.lookup.side_effect = lambda number, *args, **kwargs: full_posting(int(number))
        numbers = [str(812345601 + n) for n in range(7)]
        code, out, err = self.cli("decide", *numbers, "applied")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.lookup.call_count, announcements.MAX_LOOKUPS)
        self.assertIn("The next runs save copies of the other 2 announcements.", out)
        self.lookup.reset_mock()
        self.lookup.side_effect = RuntimeError("USAJOBS API returned HTTP 500")
        code, out, err = self.cli("decide", *numbers, "interview")
        self.assertEqual(code, 0)
        self.assertEqual(self.lookup.call_count, 1)
        self.assertEqual(err.count("USAJOBS didn't answer"), 1)
        self.assertIn("The next run saves a copy of the other announcement.", out)

    def test_list_shows_the_usajobs_status(self):
        self.cli("decide", "812345600", "applied")
        self.cli("decide", "812345700", "watching")
        self.status.return_value = {"812345600": {"status": "Job canceled"}}
        code, out, err = self.cli("decide")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status.call_args.args[0], ["812345600"])
        self.assertIn("USAJOBS: job canceled (to record that: usajobs-monitor decide 812345600 cancelled)", out)
        self.status.side_effect = RuntimeError("Unable to reach the USAJOBS Historic JOA API (URLError)")
        code, out, err = self.cli("decide")
        self.assertEqual(code, 0)
        self.assertIn("Active applications:", out)
        self.assertIn("warning: Application status: Unable to reach", err)
        self.config.write_text(self.config.read_text() + "[report]\napplication_status = false\n")
        self.status.reset_mock()
        self.assertEqual(self.cli("decide")[0], 0)
        self.status.assert_not_called()


if __name__ == "__main__":
    unittest.main()
