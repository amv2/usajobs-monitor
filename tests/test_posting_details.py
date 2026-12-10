"""Telework, remote, clearance, travel and supervisory details: parsing, filters, and every output. Offline."""

import copy
import csv
import io
import json
from datetime import datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest import mock

from openpyxl import load_workbook

from usajobs_monitor import api, delivery, runner, tools, tracking
from usajobs_monitor.config import ConfigError, load_settings, validate_config
from usajobs_monitor.digest import build_digest, plain_text
from usajobs_monitor.jobs import (TRAVEL_LEVELS, PostingDetails, detail_cells, details_display, posting_details,
                                  posting_tags)
from usajobs_monitor.reasons import HARD_NO, Code
from usajobs_monitor.reports import (CSV_NAME, DETAIL_COLUMNS, EXCEL_HEADERS, EXCEL_NAME, HTML_NAME, WORD_NAME,
                                     active_filters_text, summary_entry)
from usajobs_monitor.review import review_job

from support import MINIMAL, validated

# UserArea.Details as the live Search API sends them: TeleworkEligible and RemoteIndicator are JSON
# booleans, the other flags "True"/"False" strings, TravelCode and AnnouncementClosingType codes,
# TotalOpenings a count or a word, and no supervisory flag at all.
LIVE_DETAILS = {"HiringPath": ["public"], "LowGrade": "13", "HighGrade": "13", "TeleworkEligible": True,
                "RemoteIndicator": False, "SecurityClearance": "Secret", "TravelCode": "1", "Relocation": "False",
                "TotalOpenings": "Few", "DrugTestRequired": "False", "AnnouncementClosingType": "01",
                "AnnouncementClosingTypeOption": "01", "ServiceType": "01"}


def job(number="123456789", title="Budget Analyst", **details):
    """A posting that matches the CONFIG below unless a detail filter excludes it."""
    return {"PositionTitle": title, "OrganizationName": "Department of Example",
            "PositionURI": f"https://www.usajobs.gov/job/{number}",
            "PositionRemuneration": [{"MinimumRange": "90000", "MaximumRange": "150000", "RateIntervalCode": "PA"}],
            "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}], "JobGrade": [{"Code": "GS"}],
            "ApplicationCloseDate": "2099-01-31T23:59:59.9970",
            "UserArea": {"Details": {"HiringPath": ["public"], "LowGrade": "13", "HighGrade": "13", **details}}}


def config(**filters):
    return validated({"search": {"role_title_terms": ["budget"]}, "eligibility": {"presets": ["public"]},
                      "filters": filters})


class ParsingTests(unittest.TestCase):
    def test_live_values_become_clean_values(self):
        found = posting_details(job(**LIVE_DETAILS))
        self.assertEqual(found, PostingDetails(telework="yes", remote="no", clearance="Secret",
                                               travel="Occasional travel", relocation="no", supervisory="no",
                                               openings="Few", drug_test="no", closing_type="Closing date"))
        self.assertEqual(json.loads(json.dumps(found.record()))["openings"], "Few")

    def test_missing_details_are_unknown(self):
        found = posting_details({"PositionTitle": "Budget Analyst"})
        self.assertEqual((found.telework, found.remote, found.relocation, found.drug_test), ("unknown",) * 4)
        self.assertEqual((found.clearance, found.travel, found.openings, found.closing_type), ("", "", "", ""))
        self.assertEqual(found.supervisory, "no")
        self.assertEqual(posting_details({"UserArea": []}).telework, "unknown")

    def test_flags_in_other_spellings(self):
        cases = [(True, "yes"), (False, "no"), ("True", "yes"), ("false", "no"), ("Y", "yes"), ("N", "no"),
                 (" yes ", "yes"), (1, "yes"), (0, "no"), ("", "unknown"), (None, "unknown"), ("maybe", "unknown"),
                 ([], "unknown"), ({"x": 1}, "unknown")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(posting_details(job(TeleworkEligible=value, Relocation=value)).telework, expected)
                self.assertEqual(posting_details(job(Relocation=value)).relocation, expected)

    def test_travel_codes_and_words(self):
        cases = [("0", "Not required"), ("1", "Occasional travel"), ("2", "25% or less"), (5, "50% or less"),
                 ("07", "75% or less"), ("8", "76% or greater"), ("25% or Less", "25% or less"),
                 ("Occasional  Travel", "Occasional travel"), ("3", ""), ("lots", ""), ("", ""), (None, "")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(posting_details(job(TravelCode=value)).travel, expected)

    def test_clearance_text(self):
        cases = [("Secret", "Secret"), ("  Top   Secret ", "Top Secret"), ("Not Required", "Not required"),
                 ("None", "Not required"), ("Q Access Authorization", "Q Access Authorization"), ("", ""),
                 (None, "")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(posting_details(job(SecurityClearance=value)).clearance, expected)

    def test_openings(self):
        cases = [("1", 1), ("12", 12), ("FEW", "Few"), ("Many", "Many"), ("0", ""), ("", ""), (None, ""), (3, 3),
                 ("²", "²")]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(posting_details(job(TotalOpenings=value)).openings, expected)

    def test_closing_type(self):
        cases = [({"AnnouncementClosingType": "02"}, "Open continuous"),
                 ({"AnnouncementClosingType": "3", "AnnouncementClosingTypeOption": "50"},
                  "Applicant cut-off (50 applications)"),
                 ({"AnnouncementClosingType": "Applicant Cut-Off"}, "Applicant cut-off"),
                 ({"AnnouncementClosingType": "03", "AnnouncementClosingTypeOption": "03x"}, "Applicant cut-off"),
                 ({"AnnouncementClosingType": "09"}, ""), ({}, "")]
        for values, expected in cases:
            with self.subTest(values=values):
                self.assertEqual(posting_details(job(**values)).closing_type, expected)

    def test_supervisory_from_flag_then_title(self):
        cases = [("Supervisory Budget Analyst", None, "yes"), ("Budget Office Supervisor", None, "yes"),
                 ("Non-Supervisory Budget Analyst", None, "no"), ("Budget Analyst", None, "no"),
                 ("Budget Analyst", "Y", "yes"), ("Supervisory Budget Analyst", "N", "no")]
        for title, flag, expected in cases:
            with self.subTest(title=title, flag=flag):
                extra = {} if flag is None else {"SupervisoryStatus": flag}
                self.assertEqual(posting_details(job(title=title, **extra)).supervisory, expected)

    def test_fields_outside_details_are_read(self):
        posting = {"PositionTitle": "Budget Analyst", "TeleworkEligible": "true", "SupervisoryStatus": "Yes"}
        found = posting_details(posting)
        self.assertEqual((found.telework, found.supervisory), ("yes", "yes"))

    def test_details_line_and_cells(self):
        posting = job(title="Supervisory Budget Analyst", TeleworkEligible=False, RemoteIndicator=True,
                      SecurityClearance="Top Secret", TravelCode="5", Relocation="True", TotalOpenings="2",
                      DrugTestRequired="True", AnnouncementClosingType="02")
        self.assertEqual(details_display(posting),
                         "Telework: No · Remote: Yes · Clearance: Top Secret · Travel: 50% or less · "
                         "Supervisory: Yes · Relocation paid: Yes · Openings: 2 · Drug test required · Open continuous")
        self.assertEqual(detail_cells(posting), ["No", "Yes", "Top Secret", "50% or less", "Yes", "Yes", 2, "Yes",
                                                 "Open continuous"])
        self.assertEqual(details_display({"PositionTitle": "Analyst"}),
                         "Telework: Unknown · Remote: Unknown · Clearance: Not listed · Travel: Not listed · "
                         "Supervisory: No · Relocation paid: Unknown · Openings: Not listed")
        self.assertEqual(len(detail_cells({})), len(DETAIL_COLUMNS))

    def test_tags_only_where_they_help(self):
        self.assertEqual(posting_tags(job(**LIVE_DETAILS)), ["Telework", "Clearance: Secret"])
        self.assertEqual(posting_tags(job(TeleworkEligible=True, RemoteIndicator=True, TravelCode="2",
                                          Relocation="True", AnnouncementClosingType="03",
                                          AnnouncementClosingTypeOption="25", SupervisoryStatus="Y")),
                         ["Remote", "Travel: 25% or less", "Supervisory", "Relocation paid",
                          "Applicant cut-off (25 applications)"])
        # Nothing for the usual or the unknown, or for a title that already says supervisory.
        quiet = job(title="Supervisory Budget Analyst", TeleworkEligible=False, RemoteIndicator=False,
                    SecurityClearance="Not Required", TravelCode="1", Relocation="False", DrugTestRequired="True")
        self.assertEqual(posting_tags(quiet), [])
        self.assertEqual(posting_tags({}), [])


class FilterTests(unittest.TestCase):
    def codes(self, posting, **filters):
        return [reason.code for reason in review_job(posting, config(**filters)).reasons]

    def test_filters_are_off_by_default(self):
        defaults = config()["filters"]
        self.assertEqual({key: defaults[key] for key in ("require_telework", "require_remote", "exclude_clearances",
                                                          "max_travel", "supervisory")},
                         {"require_telework": False, "require_remote": False, "exclude_clearances": [],
                          "max_travel": "", "supervisory": "any"})
        heavy = job(title="Supervisory Budget Analyst", TeleworkEligible=False, RemoteIndicator=False,
                    SecurityClearance="Top Secret", TravelCode="8")
        self.assertTrue(review_job(heavy, config()).kept)

    def test_require_telework(self):
        self.assertEqual(self.codes(job(TeleworkEligible=False, RemoteIndicator=False), require_telework=True),
                         [Code.NO_TELEWORK])
        reason = review_job(job(TeleworkEligible=False), config(require_telework=True)).reasons[0]
        self.assertEqual(reason, "not telework eligible")
        # A remote job meets it, whatever its telework flag; an unknown flag never excludes.
        for posting in (job(TeleworkEligible=False, RemoteIndicator=True), job(TeleworkEligible=True), job()):
            self.assertEqual(self.codes(posting, require_telework=True), [])

    def test_require_remote(self):
        self.assertEqual(self.codes(job(RemoteIndicator=False, TeleworkEligible=True), require_remote=True),
                         [Code.NOT_REMOTE])
        for posting in (job(RemoteIndicator=True), job(RemoteIndicator="maybe"), job()):
            self.assertEqual(self.codes(posting, require_remote=True), [])

    def test_exclude_clearances_match_fragments_ignoring_case(self):
        for clearance in ("Secret", "Top Secret", "TOP SECRET/SCI"):
            with self.subTest(clearance=clearance):
                result = review_job(job(SecurityClearance=clearance), config(exclude_clearances=["secret"]))
                self.assertEqual([r.code for r in result.reasons], [Code.EXCLUDED_CLEARANCE])
                self.assertIn(clearance, result.reasons[0])
        # Whole words: "q" is not the q in "required", and "secret" is not "secretariat".
        for clearance in ("Not Required", "Confidential", "Secretariat badge", "", None):
            with self.subTest(clearance=clearance):
                self.assertEqual(self.codes(job(SecurityClearance=clearance), exclude_clearances=["Secret", "Q "]), [])
        for term in ("q", "Q access", "q acc*"):
            with self.subTest(term=term):
                self.assertEqual(self.codes(job(SecurityClearance="Q Access Authorization"), exclude_clearances=[term]),
                                 [Code.EXCLUDED_CLEARANCE])

    def test_max_travel_is_ordered(self):
        allowed = {"0": [], "1": [], "2": [Code.TRAVEL], "8": [Code.TRAVEL], "3": [], "": []}
        for travel_code, expected in allowed.items():
            with self.subTest(travel_code=travel_code):
                self.assertEqual(self.codes(job(TravelCode=travel_code), max_travel="occasional travel"), expected)
        reason = review_job(job(TravelCode="7"), config(max_travel="25% or less")).reasons[0]
        self.assertEqual(reason, "travel required: 75% or less (your limit: 25% or less)")
        self.assertEqual(self.codes(job(TravelCode="8"), max_travel="76% or greater"), [])

    def test_supervisory_only_or_exclude(self):
        boss, analyst = job(title="Supervisory Budget Analyst"), job(title="Budget Analyst")
        self.assertEqual(self.codes(boss, supervisory="exclude"), [Code.SUPERVISORY])
        self.assertEqual(self.codes(analyst, supervisory="exclude"), [])
        self.assertEqual(self.codes(analyst, supervisory="only"), [Code.NOT_SUPERVISORY])
        self.assertEqual(self.codes(boss, supervisory="only"), [])
        self.assertEqual(self.codes(job(title="Budget Analyst", SupervisoryStatus="Y"), supervisory="only"), [])

    def test_detail_failures_are_hard_no_so_never_near_misses(self):
        for code in (Code.NO_TELEWORK, Code.NOT_REMOTE, Code.EXCLUDED_CLEARANCE, Code.TRAVEL, Code.SUPERVISORY,
                     Code.NOT_SUPERVISORY):
            self.assertIn(code, HARD_NO)
        settings = config(require_remote=True, salary_upper_must_exceed=200000)
        results = [review_job(job("1", RemoteIndicator=False), settings), review_job(job("2"), settings)]
        near = tracking.near_misses(results)
        self.assertEqual([tracking.job_id(r.job) for r in near], ["2"])  # unknown remote, failing only pay
        view = tracking.build_view(results, settings, None, {}, datetime(2026, 12, 1).date(), "m")
        entry = summary_entry(results[0], view, with_reasons=True)
        self.assertEqual(entry["exclusion_codes"], ["salary", "not_remote"])


class ConfigTests(unittest.TestCase):
    def test_values_are_checked_and_travel_is_normalized(self):
        filters = config(max_travel="  25%  OR less", exclude_clearances=["Top Secret"], supervisory="exclude",
                         require_telework=True)["filters"]
        self.assertEqual((filters["max_travel"], filters["supervisory"]), ("25% or less", "exclude"))
        with self.assertRaises(ConfigError) as caught:
            config(require_telework="yes", require_remote=1, exclude_clearances=["", 3], max_travel="sometimes",
                   supervisory="Only")
        errors = "\n".join(caught.exception.errors)
        for expected in ("filters.require_telework: expected true or false", "filters.require_remote: expected true",
                         "filters.exclude_clearances[0]: expected clearance wording",
                         "filters.exclude_clearances[1]: expected a string",
                         'filters.max_travel: expected one of "Not required", "Occasional travel"',
                         'filters.supervisory: expected one of "any", "only", "exclude"'):
            self.assertIn(expected, errors)
        for bad in ({"exclude_clearances": "Secret"}, {"max_travel": 25}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                config(**bad)
        self.assertEqual(len(TRAVEL_LEVELS), 6)

    def test_require_remote_without_remote_searches_warns(self):
        raw = copy.deepcopy(MINIMAL)
        raw["filters"] = {"require_remote": True}
        raw["report"] = {"formats": ["html", "csv"]}  # set, so validation has no formats warning
        self.assertTrue(any(w.startswith("filters.require_remote:") for w in validate_config(raw)[1]))
        raw["search"]["include_remote_jobs"] = True
        self.assertEqual(validate_config(raw)[1], [])

    def test_active_filters_describe_the_rules(self):
        text = "\n".join(active_filters_text(config(), "d.csv"))
        self.assertNotIn("Posting details", text)
        self.assertNotIn("posting-detail", text)
        text = "\n".join(active_filters_text(config(require_telework=True, exclude_clearances=["Top Secret"],
                                                     max_travel="25% or less", supervisory="only"), "d.csv"))
        for expected in ("Posting details: telework eligible or remote jobs only; security clearances excluded: "
                         "Top Secret; travel at most 25% or less; supervisory positions only.",
                         "never excludes it", "the posting-detail rules above) are never listed"):
            self.assertIn(expected, text)
        self.assertIn("Posting details: remote jobs only.",
                      "\n".join(active_filters_text(config(require_remote=True, require_telework=True), "d.csv")))


PROFILE = """
version = 1
[search]
locations = ["Denver, Colorado"]
target_role_keywords = ["budget analyst"]
[filters]
salary_upper_must_exceed = 100000
exclude_clearances = ["top secret"]
[eligibility]
presets = ["public"]
[report]
formats = ["docx", "xlsx", "html", "csv"]
[delivery.email]
smtp_host = "smtp.example.com"
username = "me@example.invalid"
to_addresses = ["me@example.invalid"]
"""


class OutputTests(unittest.TestCase):
    def assert_after_older_columns(self, header):
        """The detail columns, in order, last: after every column the reports had before them,
        the annual pay and date columns included."""
        names = [name for name, _ in DETAIL_COLUMNS]
        self.assertEqual(header[-len(names):], names)
        self.assertGreater(header.index(names[0]), header.index("AI Gaps"))
        self.assertGreater(header.index(names[0]), header.index("Max Annual Pay"))
        self.assertTrue(set(EXCEL_HEADERS).isdisjoint(names))

    def test_details_reach_every_report_and_the_message(self):
        jobs = [job("111111111", **{**LIVE_DETAILS, "RemoteIndicator": True, "TotalOpenings": "3"}),
                job("222222222", SecurityClearance="Top Secret", TeleworkEligible=True)]
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(api, "search_all_jobs", return_value=(jobs, 1, [])):
            path = Path(folder) / "profile.toml"
            path.write_text(PROFILE)
            settings = load_settings(path, {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k"})
            code, outcome = runner.run(settings, lambda run_dir: delivery.deliver(run_dir, settings, dry_run=True))
            self.assertEqual(code, 0, outcome)
            run = Path(outcome["run_directory"])

            summary = json.loads((run / runner.SUMMARY).read_text())
            match = summary["matches"][0]
            self.assertEqual([m["control_number"] for m in summary["matches"]], ["111111111"])
            self.assertEqual(match["tags"], ["Remote", "Clearance: Secret"])
            self.assertEqual((match["posting_details"]["remote"], match["posting_details"]["openings"]), ("yes", 3))

            rows = list(csv.reader(io.StringIO((run / CSV_NAME).read_text(encoding="utf-8-sig"))))
            self.assert_after_older_columns(rows[0])
            by_number = {row[rows[0].index("Control Number")]: dict(zip(rows[0], row)) for row in rows[1:]}
            self.assertEqual(by_number["111111111"]["Remote"], "Yes")
            self.assertEqual(by_number["111111111"]["Openings"], "3")
            self.assertEqual(by_number["222222222"]["Security Clearance"], "Top Secret")
            self.assertEqual(by_number["222222222"]["List"], "Excluded")
            self.assertIn("excluded security clearance (Top Secret)", by_number["222222222"]["Exclusion Reasons"])

            sheet = load_workbook(run / EXCEL_NAME)["Tracker"]
            header = [cell.value for cell in sheet[1]]
            self.assert_after_older_columns(header)
            values = dict(zip(header, [cell.value for cell in sheet[2]]))
            self.assertEqual((values["Telework"], values["Travel"], values["Openings"]), ("Yes", "Occasional travel", 3))

            self.assertIn("<b>Details:</b> Telework: Yes · Remote: Yes · Clearance: Secret", (run / HTML_NAME).read_text(encoding="utf-8"))
            with zipfile.ZipFile(run / WORD_NAME) as archive:
                self.assertIn("Details: Telework: Yes · Remote: Yes", archive.read("word/document.xml").decode())

            eml = next(run.rglob("email.eml"))
            body = BytesParser(policy=policy.default).parsebytes(eml.read_bytes()).get_body(
                preferencelist=("plain",)).get_content()
            self.assertIn("closes Jan 31, 2099 · Remote · Clearance: Secret", body)

    def test_message_tags_are_checked_and_optional(self):
        manifest = {"status": "ok", "run_id": "r"}
        entry = {"title": "Budget Analyst", "agency": "Example", "grade": "13", "close_date": "2099-01-31",
                 "url": "https://www.usajobs.gov/job/1"}
        summary = {"matches_after_final_filters": 1, "jobs_reviewed": 1, "usajobs_searches": 1,
                   "target_agency_matches": 0, "near_misses_reported": 0, "matches": [entry]}
        finished = datetime(2026, 12, 1, 9)
        self.assertIn("Example · 13 · closes Jan 31, 2099\n", plain_text(build_digest(manifest, summary, finished)))
        entry["tags"] = ["Remote", 7, "", {"x": 1}, "Supervisory"]
        self.assertIn("closes Jan 31, 2099 · Remote · Supervisory\n",
                      plain_text(build_digest(manifest, summary, finished)))
        entry["tags"] = "Remote"
        self.assertIn("closes Jan 31, 2099\n", plain_text(build_digest(manifest, summary, finished)))

    def test_mcp_posting_record_has_details(self):
        record = tools.posting(job(**LIVE_DETAILS))
        self.assertEqual(record["posting_details"]["telework"], "yes")
        self.assertEqual(record["posting_details"]["travel"], "Occasional travel")


if __name__ == "__main__":
    unittest.main()
