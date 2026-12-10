"""The optional calendar file: which events it holds, RFC 5545 text rules, stable UIDs, and delivery."""

import json
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from usajobs_monitor import api, delivery, ics, runner, tracking
from usajobs_monitor.config import load_settings, validate_config
from usajobs_monitor.reports import HTML_NAME, ICS_NAME, report_files

from support import validated
from test_outputs import JOBS, PROFILE
from test_search_filters import SALARY, WATCH_CONFIG, result

TODAY = date(2026, 11, 23)
NOW = datetime(2026, 11, 23, 12, 30, tzinfo=timezone.utc)
UID = "{}@usajobs-monitor.invalid"


def decision(status, applied_on="", title="", agency=""):
    return {"status": status, "note": "", "title": title, "agency": agency,
            "applied_on": applied_on, "decided_on": applied_on or "2026-11-01"}


RESULTS = [
    result("Budget Analyst", [], number=1, close="2026-12-04"),                                # match
    result("Supervisory Budget Analyst", [SALARY], number=2, close="2026-12-01"),              # watch list
    result("Budget Officer", [SALARY], number=3, low="14", high="14", close="2026-12-02", score=6),  # near miss
    result("Program Analyst", ["internal-to-agency posting outside current agency"], number=4, close="2026-12-08"),
    result("Budget Analyst", [], number=6, close="2026-12-05"),                                # match, applied
    result("Budget Analyst", [], number=9, close="2026-11-22"),                                # match, already closed
    result("Analyst, Budget; Finance \\ Ops", [], number=10, close="2026-12-04"),
]
DECISIONS = {
    "4": decision("watching"),
    "5": decision("watching"),                     # not in this run, still open per history
    "11": decision("watching"),                    # not in this run, closed per history
    "6": decision("applied", "2026-11-01", "Budget Analyst", "Agency"),
    "7": decision("interview"),                    # no date applied, so no follow-up date
    "8": decision("rejected", "2026-10-01"),       # ended, so no follow-up
}
HISTORY = {"run_marker": "earlier", "jobs": {
    number: {"title": f"Older posting {number}", "agency": "Agency", "close_date": f"{closes}T23:59:59.9970",
             "url": f"https://www.usajobs.gov/job/{number}", "last_seen": "2026-11-20", "list": "match",
             "last_seen_run": "earlier"}
    for number, closes in (("5", "2026-12-10"), ("11", "2026-11-20"))}}


def view(results=RESULTS, decisions=DECISIONS, config=WATCH_CONFIG, today=TODAY):
    return tracking.build_view(results, config, HISTORY, decisions, today, "run")


def events(text):
    """Each VEVENT as {property (with its parameters): value}, after unfolding."""
    found, current = [], None
    for line in text.replace("\r\n ", "").split("\r\n"):
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            found.append(current)
            current = None
        elif current is not None:
            name, _, value = line.partition(":")
            current[name] = value
    return found


def by_uid(text):
    return {event["UID"]: event for event in events(text)}


class CalendarEventTests(unittest.TestCase):
    def setUp(self):
        self.text = ics.calendar_text(WATCH_CONFIG, view(), TODAY, NOW)

    def test_matches_watch_list_watching_and_follow_ups_only(self):
        self.assertEqual(set(by_uid(self.text)), {UID.format(uid) for uid in (
            "1-closes", "2-closes", "4-closes", "5-closes", "10-closes", "6-follow-up")})

    def test_closing_date_events(self):
        found = by_uid(self.text)
        match = found[UID.format("1-closes")]
        self.assertEqual(match["SUMMARY"], "Closes: Budget Analyst (Agency)")
        self.assertEqual((match["DTSTART;VALUE=DATE"], match["DTEND;VALUE=DATE"]), ("20261204", "20261205"))
        self.assertEqual(match["DESCRIPTION"], "Match\\nControl number 1\\nhttps://www.usajobs.gov/job/1")
        self.assertTrue(found[UID.format("2-closes")]["DESCRIPTION"].startswith("GS/GG-15 watch list\\n"))
        self.assertTrue(found[UID.format("4-closes")]["DESCRIPTION"].startswith("Marked watching\\n"))
        older = found[UID.format("5-closes")]
        self.assertEqual((older["SUMMARY"], older["DTSTART;VALUE=DATE"]), ("Closes: Older posting 5 (Agency)", "20261210"))
        self.assertIn("https://www.usajobs.gov/job/5", older["DESCRIPTION"])

    def test_follow_up_is_the_no_update_threshold_after_applying(self):
        follow_up = by_uid(self.text)[UID.format("6-follow-up")]
        self.assertEqual(tracking.STALE_DAYS, 30)
        self.assertEqual((follow_up["DTSTART;VALUE=DATE"], follow_up["DTEND;VALUE=DATE"]), ("20261201", "20261202"))
        self.assertEqual(follow_up["SUMMARY"], "Follow up: Budget Analyst (Agency)")
        self.assertTrue(follow_up["DESCRIPTION"].startswith("You applied on 2026-11-01."))
        self.assertTrue(follow_up["DESCRIPTION"].endswith("\\nhttps://www.usajobs.gov/job/6"))

    def test_report_applications_off_leaves_out_follow_ups(self):
        config = validated({"filters": WATCH_CONFIG["filters"], "report": {"applications": False}})
        uids = set(by_uid(ics.calendar_text(config, view(config=config), TODAY, NOW)))
        self.assertNotIn(UID.format("6-follow-up"), uids)
        self.assertNotIn(UID.format("6-closes"), uids)  # applied, so no deadline either, as with CLOSING SOON
        self.assertIn(UID.format("1-closes"), uids)

    def test_dates_at_the_end_of_the_calendar_are_skipped_not_fatal(self):
        decisions = {"1": decision("applied", "9999-12-20")}
        text = ics.calendar_text(WATCH_CONFIG, view(results=[result("t", [], number=2, close="9999-12-31")],
                                                    decisions=decisions), TODAY, NOW)
        self.assertNotIn("BEGIN:VEVENT", text)

    def test_events_are_in_date_order(self):
        days = [event["DTSTART;VALUE=DATE"] for event in events(self.text)]
        self.assertEqual(days, sorted(days))

    def test_empty_calendar_when_nothing_qualifies(self):
        text = ics.calendar_text(WATCH_CONFIG, view(results=[], decisions={}), TODAY, NOW)
        self.assertNotIn("BEGIN:VEVENT", text)
        self.assertEqual(text, "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//usajobs-monitor//Closing dates and "
                               "follow-ups//EN\r\nCALSCALE:GREGORIAN\r\nX-WR-CALNAME:USAJOBS Job Monitor\r\n"
                               "END:VCALENDAR\r\n")


class CalendarFormatTests(unittest.TestCase):
    def setUp(self):
        self.text = ics.calendar_text(WATCH_CONFIG, view(), TODAY, NOW)

    def test_structure_and_crlf_line_endings(self):
        self.assertTrue(self.text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:"))
        self.assertTrue(self.text.endswith("\r\nEND:VCALENDAR\r\n"))
        self.assertIsNone(re.search(r"(?<!\r)\n|\r(?!\n)", self.text))
        self.assertEqual(self.text.count("BEGIN:VEVENT"), self.text.count("END:VEVENT"))
        for event in events(self.text):
            for name in ("UID", "DTSTAMP", "DTSTART;VALUE=DATE", "DTEND;VALUE=DATE", "SUMMARY", "DESCRIPTION"):
                self.assertIn(name, event)
            self.assertEqual(event["DTSTAMP"], "20261123T123000Z")

    def test_dtstamp_is_utc(self):
        eastern = datetime(2026, 11, 23, 2, 30, tzinfo=timezone(timedelta(hours=-5)))
        text = ics.calendar_text(WATCH_CONFIG, view(), TODAY, eastern)
        self.assertEqual({event["DTSTAMP"] for event in events(text)}, {"20261123T073000Z"})

    def test_text_is_escaped(self):
        self.assertEqual(ics.escape_text('a\\b;c,d\ne\r\nf\rg: "h"\x07\ti'), 'a\\\\b\\;c\\,d\\ne\\nf\\ng: "h"\ti')
        self.assertEqual(by_uid(self.text)[UID.format("10-closes")]["SUMMARY"],
                         "Closes: Analyst\\, Budget\\; Finance \\\\ Ops (Agency)")

    def test_lines_fold_at_75_octets_without_splitting_a_character(self):
        line = "SUMMARY:" + "Résumé review — 予算分析官 " * 10
        folded = ics.fold(line)
        pieces = folded.encode("utf-8").split(b"\r\n")
        self.assertGreater(len(pieces), 1)
        for index, piece in enumerate(pieces):
            self.assertLessEqual(len(piece), 75)
            piece.decode("utf-8")  # fails if a character was split between lines
            if index:
                self.assertTrue(piece.startswith(b" "))
        self.assertEqual(folded.replace("\r\n ", ""), line)
        self.assertEqual(ics.fold("x" * 74 + "é"), "x" * 74 + "\r\n é")
        self.assertEqual(ics.fold("x" * 75), "x" * 75)
        self.assertEqual(ics.fold("x" * 76), "x" * 75 + "\r\n x")
        self.assertEqual(ics.fold("x" * 150), "x" * 75 + "\r\n " + "x" * 74 + "\r\n x")

    def test_every_line_of_a_long_calendar_fits(self):
        long = [result("Supervisory Interdisciplinary Financial Management and Budget Policy Analyst " * 3,
                       [], number=12, close="2026-12-04")]
        text = ics.calendar_text(WATCH_CONFIG, view(results=long), TODAY, NOW)
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        self.assertIn("Closes: " + long[0].job["PositionTitle"].strip(), by_uid(text)[UID.format("12-closes")]["SUMMARY"])

    def test_uids_are_stable_across_runs(self):
        later = date(2026, 11, 25)
        text = ics.calendar_text(WATCH_CONFIG, view(today=later), later, datetime(2026, 11, 25, 9, tzinfo=timezone.utc))
        self.assertEqual(set(by_uid(text)), set(by_uid(self.text)))
        self.assertNotEqual(events(text)[0]["DTSTAMP"], events(self.text)[0]["DTSTAMP"])
        self.assertEqual(ics.event_uid("812345600", "closes"), "812345600-closes@usajobs-monitor.invalid")
        self.assertEqual(ics.event_uid("ABC 12/3", "closes"), "ABC-12-3-closes@usajobs-monitor.invalid")


class CalendarRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        patch.object(api, "search_all_jobs", return_value=(JOBS, 1, [])).start()
        self.addCleanup(patch.stopall)

    def settings(self, formats):
        path = self.base / "profile.toml"
        path.write_text(PROFILE.format(formats=json.dumps(formats)))
        return load_settings(path, {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k"})

    def test_off_by_default_and_accepted_in_formats(self):
        base = {"search": {"locations": ["X"], "target_role_keywords": ["y"]}}
        self.assertNotIn(ICS_NAME, report_files(validate_config(base)[0]))
        config, _ = validate_config({**base, "report": {"formats": ["html", " ICS "]}})
        self.assertEqual(config["report"]["formats"], ["html", "ics"])
        self.assertEqual(report_files(config), [HTML_NAME, ICS_NAME])

    def test_run_writes_validates_publishes_and_attaches_the_calendar(self):
        settings = self.settings(["html", "ics"])
        code, outcome = runner.run(settings, lambda run_dir: delivery.deliver(run_dir, settings, dry_run=True))
        self.assertEqual(code, 0, outcome)
        folder = Path(outcome["run_directory"])
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual([a["name"] for a in manifest["attachments"]], [HTML_NAME, ICS_NAME])
        published = json.loads((settings.reports_dir / runner.SUMMARY).read_text())
        self.assertEqual(published["ics_calendar"], str(settings.reports_dir / ICS_NAME))
        self.assertEqual((settings.reports_dir / ICS_NAME).read_bytes(), (folder / ICS_NAME).read_bytes())
        self.assertIn(UID.format("111111111-closes"), by_uid((folder / ICS_NAME).read_bytes().decode()))

        message = BytesParser(policy=policy.default).parsebytes(next(folder.rglob("email.eml")).read_bytes())
        attachments = {part.get_content_type(): part for part in message.iter_attachments()}
        self.assertEqual(sorted(attachments), ["text/calendar", "text/html"])
        self.assertTrue(attachments["text/calendar"].get_filename().endswith(".ics"))
        self.assertIn(UID.format("111111111-closes"), attachments["text/calendar"].get_content())
        self.assertIn("HTML digest and iCalendar file are attached",
                      message.get_body(preferencelist=("plain",)).get_content())

    def test_not_written_or_attached_unless_listed(self):
        settings = self.settings(["html"])
        code, outcome = runner.run(settings, lambda run_dir: delivery.deliver(run_dir, settings, dry_run=True))
        self.assertEqual(code, 0, outcome)
        folder = Path(outcome["run_directory"])
        self.assertFalse((folder / ICS_NAME).exists())
        message = BytesParser(policy=policy.default).parsebytes(next(folder.rglob("email.eml")).read_bytes())
        self.assertEqual([part.get_content_type() for part in message.iter_attachments()], ["text/html"])

    def test_uids_match_between_two_runs(self):
        settings = self.settings(["ics"])
        first, ok = runner.execute_search(settings)
        self.assertTrue(ok)
        second, ok = runner.execute_search(settings)
        self.assertTrue(ok)
        uids = [list(by_uid((folder / ICS_NAME).read_bytes().decode())) for folder in (first, second)]
        self.assertEqual(uids[0], uids[1])
        self.assertTrue(uids[0])

    def test_a_calendar_with_no_events_still_validates(self):
        patch.object(api, "search_all_jobs", return_value=([], 1, [])).start()
        settings = self.settings(["ics"])
        folder, ok = runner.execute_search(settings)
        self.assertTrue(ok)
        self.assertNotIn("BEGIN:VEVENT", (folder / ICS_NAME).read_text())
        self.assertEqual(len(delivery.validated_run(folder).attachments), 1)

    def test_a_damaged_calendar_is_refused(self):
        path = self.base / ICS_NAME
        path.write_bytes(b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n")
        with self.assertRaises(runner.RunInvalid) as caught:
            runner.validate_report_file(path)
        # Like the other report checks (#57), the fixed message is the run's saved failure reason.
        self.assertEqual(runner.failure_reason(caught.exception, "check"),
                         {"stage": "check", "category": "report_check",
                          "detail": "The calendar file is not an iCalendar file."})


if __name__ == "__main__":
    unittest.main()
