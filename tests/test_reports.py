"""Generated report text, plus an offline end-to-end run that must pass validation."""

import csv
from datetime import date, datetime
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import zipfile

from openpyxl import load_workbook

from usajobs_monitor import api, reports, runner, tracking
from usajobs_monitor.config import load_settings
from usajobs_monitor.digest import build_digest, html_text, plain_text
from usajobs_monitor.reasons import Reason, Code
from usajobs_monitor.reports import active_filters_text, format_timestamp
from usajobs_monitor.review import ReviewResult
from usajobs_monitor.tracking import watch_list_label

from support import validated

ROOT = Path(__file__).resolve().parent.parent
ENV = {"USAJOBS_EMAIL": "e@example.com", "USAJOBS_API_KEY": "key"}


def sample_settings(folder: Path):
    raw = (ROOT / "profiles" / "financial-management-dc.toml").read_text()
    path = folder / "usajobs-monitor.toml"
    path.write_text(raw)
    return load_settings(path, ENV)


class FilterTextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = sample_settings(Path(temp.name))
        self.config = self.settings.config

    def test_text_comes_from_config(self):
        text = "\n".join(active_filters_text(self.config, "job_decisions.csv"))
        self.assertIn("must exceed $197,200", text)
        self.assertIn("GS/GG-15 watch list", text)
        self.assertIn("competitive-service profile", text)
        self.assertIn("0905, 0510, 0511", text)
        self.assertIn("EM, EO", text)
        self.assertIn("excluded when the posting is not on a numbered grade scale", text)
        self.assertIn("grade 15", text)
        self.assertIn("job_decisions.csv", text)
        self.assertNotIn("Regulatory Commission", text)
        self.assertNotIn("accounting", text)

    def test_text_follows_a_different_profile(self):
        config = {**self.config,
                  "filters": {**self.config["filters"], "excluded_job_series": [], "watch_list": {},
                              "exclude_senior_executive": False, "excluded_pay_plans": [],
                              "near_miss_min_gs_grade": None, "salary_upper_must_exceed": 0},
                  "eligibility": {"service": "excepted", "has_competitive_status": False,
                                  "interchange_agency": "Example Agency", "additional_hiring_paths": ["vet"]}}
        text = "\n".join(active_filters_text(config, "d.csv"))
        self.assertIn("no minimum posted salary", text)
        self.assertIn("Example Agency excepted-service profile", text)
        self.assertIn("additional hiring paths: vet", text)
        for absent in ("watch list", "Occupational series", "Pay plans excluded", "grade 15"):
            self.assertNotIn(absent, text)

    def test_watch_list_label(self):
        self.assertEqual(watch_list_label(self.config), "GS/GG-15 watch list")
        self.assertEqual(watch_list_label({"filters": {"watch_list": {"pay_plans": ["NH"], "grades": [3, 4]}}}),
                         "NH-3/4 watch list")
        self.assertEqual(watch_list_label({"filters": {}}), "Watch list")

    def test_portable_timestamp(self):
        self.assertEqual(format_timestamp(datetime(2026, 10, 7, 9, 5)), "Refreshed October 7, 2026 at 9:05 AM")
        self.assertEqual(format_timestamp(datetime(2026, 1, 1, 0, 30)), "Refreshed January 1, 2026 at 12:30 AM")
        self.assertEqual(format_timestamp(datetime(2026, 1, 1, 12, 0)), "Refreshed January 1, 2026 at 12:00 PM")


def posting(number, title, *, upper="210000", plan="GS", grade="15", paths=("public",), series="0501"):
    return {"MatchedObjectDescriptor": {
        "PositionID": f"P-{number}", "PositionURI": f"https://www.usajobs.gov/job/{number}",
        "PositionTitle": title, "OrganizationName": "Department of the Treasury",
        "PositionRemuneration": [{"MinimumRange": "150000", "MaximumRange": upper, "RateIntervalCode": "PA"}],
        "JobGrade": [{"Code": plan}], "JobCategory": [{"Code": series, "Name": "Series"}],
        "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}],
        "ApplicationCloseDate": "2099-01-01T23:59:59",
        "UserArea": {"Details": {"HiringPath": list(paths), "LowGrade": grade, "HighGrade": grade}},
    }}


class EndToEndTests(unittest.TestCase):
    def test_offline_run_publishes_valid_reports(self):
        items = [
            posting(1, "Supervisory Budget Analyst", plan="SK", grade="16"),  # match
            posting(2, "Budget Analyst", upper="197200"),  # watch: GS-15, salary only
            posting(3, "Financial Analyst", upper="220000", plan="EM", grade="00"),  # excluded pay plan
            posting(4, "Registered Nurse", series="0610"),  # mismatch
            posting(5, "Budget Officer", upper="220000", plan="CT", paths=("fed-competitive",)),  # match via status
        ]
        page = {"SearchResult": {"SearchResultCountAll": len(items), "SearchResultItems": items}}
        with tempfile.TemporaryDirectory() as folder:
            settings = sample_settings(Path(folder))
            with mock.patch.object(api, "fetch_usajobs", return_value=page) as fetch:
                code, outcome = runner.run(settings)
            self.assertEqual(code, 0, outcome)
            searches = len(settings.config["search"]["locations"]) * (
                len(settings.config["search"]["target_role_keywords"]) + len(settings.config["search"]["search_only_keywords"]))
            self.assertEqual(fetch.call_count, searches)

            reports = settings.reports_dir
            summary = json.loads((reports / runner.SUMMARY).read_text())
            self.assertEqual(summary["jobs_reviewed"], 5)
            self.assertEqual(sorted(m["control_number"] for m in summary["matches"]), ["1", "5"])
            self.assertEqual([w["control_number"] for w in summary["watch_list"]], ["2"])
            self.assertEqual(summary["watch_list"][0]["exclusion_codes"], ["salary"])
            self.assertTrue(summary["history_baseline"])
            self.assertTrue((reports / runner.HISTORY).is_file())
            with zipfile.ZipFile(reports / "usajobs_briefing.docx") as docx:
                body = docx.read("word/document.xml").decode()
            self.assertIn("USAJOBS Financial Management Monitor", body)
            self.assertIn("GS/GG-15 Watch List", body)
            self.assertNotIn("Regulatory Commission", body)

            # Second run: same postings, so nothing NEW; history carries over.
            with mock.patch.object(api, "fetch_usajobs", return_value=page):
                code, _ = runner.run(settings)
            summary = json.loads((reports / runner.SUMMARY).read_text())
            self.assertEqual((code, summary["history_baseline"], summary["new_since_last_run"]["matches"]),
                             (0, False, 0))
            self.assertEqual(summary["history_status"], "found")

            # A corrupt history file is reported and kept aside, not silently replaced.
            (reports / runner.HISTORY).write_text("{not json", encoding="utf-8")
            with mock.patch.object(api, "fetch_usajobs", return_value=page):
                code, _ = runner.run(settings)
            summary = json.loads((reports / runner.SUMMARY).read_text())
            self.assertEqual((code, summary["history_baseline"], summary["history_status"]), (0, True, "unreadable"))
            self.assertTrue(any("could not be read" in w for w in summary["search_warnings"]))
            self.assertEqual((reports / (runner.HISTORY + ".unreadable")).read_text(), "{not json")
            self.assertIn('"jobs"', (reports / runner.HISTORY).read_text())
            with zipfile.ZipFile(reports / "usajobs_briefing.docx") as docx:
                self.assertIn("couldn", docx.read("word/document.xml").decode())


# Text that spreadsheet apps would run as a formula, in every field a posting, your decisions file or the AI fills.
FORMULAS = ['=HYPERLINK("http://example.invalid","click")', "=1+1", "+1+1", "-1+1", "@SUM(A1)", "\t=1+1", "\r=1+1"]
CREDIT = "Source: USAJOBS (usajobs.gov), retrieved November 23, 2026. Not affiliated with or endorsed by OPM or USAJOBS."


def tracked(number, title, *, agency="Example Agency", reasons=(), pay=("90000", "120000")):
    job = {"PositionTitle": title, "OrganizationName": agency, "DepartmentName": "Department of Example",
           "PositionURI": f"https://www.usajobs.gov/job/{number}", "JobGrade": [{"Code": "GS"}],
           "PositionRemuneration": [{"MinimumRange": pay[0], "MaximumRange": pay[1], "RateIntervalCode": "PA"}],
           "PublicationStartDate": "2026-11-02T00:00:00.0000", "ApplicationCloseDate": "2026-11-30T23:59:59.9970",
           "UserArea": {"Details": {"LowGrade": "13", "HighGrade": "14"}}}
    return ReviewResult(job=job, kept=not reasons, reasons=list(reasons), score=5)


class ReportFileTests(unittest.TestCase):
    """The Excel tracker, CSV, HTML and Word reports written straight from a run's view."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.now = datetime(2026, 11, 23, 9, 5)

    def write(self, profile=None, title="Budget jobs"):
        config = validated({"profile": profile or {}, "report": {"title": title}})
        results = [tracked(111, FORMULAS[0], agency="=1+1"),
                   tracked(222, "Budget Analyst", pay=("", "")),
                   tracked(333, "-Budget Officer", reasons=[Reason(Code.SALARY, "=too low")])]
        decisions = {"111": {"status": "applied", "note": "@note", "title": "+title", "agency": "-agency",
                             "applied_on": "2026-11-20", "decided_on": "2026-11-20"}}
        view = tracking.build_view(results, config, None, decisions, date(2026, 11, 23), "run-1")
        view.fits = {"111": "strong"}
        view.fit_gaps = {"111": "=gap"}
        view.fit_summaries = {"111": "-summary"}
        view.dropped = [{"title": "\t=dropped", "agency": "+agency", "list": "match", "reason": "closed",
                         "close_date": "2026-11-20T23:59:59.9970", "url": "https://www.usajobs.gov/job/999",
                         "control_number": "999"}]
        paths = {name: self.folder / name for name in reports.FORMAT_FILES.values()}
        reports.write_excel(paths[reports.EXCEL_NAME], results, config, [], 1, view, Path("d.csv"), self.now)
        reports.write_csv(paths[reports.CSV_NAME], results, view)
        reports.write_html(paths[reports.HTML_NAME], results, config, 1, view, "d.csv", self.now)
        reports.write_word(paths[reports.WORD_NAME], results, config, [Path("a.pdf")], 1, view, "d.csv", self.now)
        return paths

    def test_excel_text_never_becomes_a_formula(self):
        path = self.write(title="=1+1 jobs")[reports.EXCEL_NAME]
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.startswith("xl/worksheets/"):
                    self.assertIsNone(re.search(r"<f[ >]", archive.read(name).decode()), name)
        book = load_workbook(path)
        self.assertEqual(book.sheetnames, ["Tracker", "Watch List", "Near Misses", "Dropped", "Applications", "Summary"])
        seen = set()
        for sheet in book:
            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str):
                        self.assertEqual(cell.data_type, "s", (sheet.title, cell.coordinate, cell.value))
                        risky = cell.value.startswith(reports.FORMULA_PREFIXES)
                        self.assertEqual(cell.quotePrefix, risky, (sheet.title, cell.coordinate, cell.value))
                        seen.add(cell.value)
        # Shown exactly as written: no apostrophe or other mark added to the text.
        self.assertLessEqual({FORMULAS[0], "=1+1", "-Budget Officer", "=too low", "=gap", "\t=dropped", "+agency",
                              "+title", "=1+1 jobs"}, seen)

    def test_excel_pay_and_dates_are_numbers_and_dates(self):
        book = load_workbook(self.write()[reports.EXCEL_NAME])
        sheet = book["Tracker"]
        headers = [cell.value for cell in sheet[1]]
        self.assertEqual(headers[headers.index("Salary"):headers.index("Close Date") + 1],
                         ["Salary", "Min Annual Pay", "Max Annual Pay", "Open Date", "Close Date"])
        self.assertNotIn("Raise at Max Pay", headers)
        rows = {row[headers.index("Control Number")].value: row for row in sheet.iter_rows(min_row=2)}

        def cell(number, header):
            return rows[number][headers.index(header)]

        self.assertEqual((cell("111", "Min Annual Pay").value, cell("111", "Max Annual Pay").value), (90000, 120000))
        self.assertEqual(cell("111", "Max Annual Pay").number_format, '"$"#,##0')
        self.assertEqual(cell("111", "Open Date").value, datetime(2026, 11, 2))
        self.assertEqual(cell("111", "Close Date").value, datetime(2026, 11, 30))
        self.assertEqual(cell("111", "Close Date").number_format, "yyyy-mm-dd")
        self.assertIsNone(cell("222", "Max Annual Pay").value)  # pay not posted is blank, not $0
        dropped = book["Dropped"]
        self.assertEqual(dropped.cell(2, 4).value, datetime(2026, 11, 20))
        facts = dict(book["Summary"].iter_rows(values_only=True))
        self.assertTrue(facts["Resumes"].startswith("Resumes: the AI compared your resume with 1 posting;"))

    def test_raise_over_current_salary_when_set(self):
        paths = self.write({"current_salary": 100000})
        sheet = load_workbook(paths[reports.EXCEL_NAME])["Tracker"]
        headers = [cell.value for cell in sheet[1]]
        self.assertEqual(headers[headers.index("Max Annual Pay") + 1:headers.index("Open Date")],
                         ["Raise at Max Pay", "Raise at Max Pay (%)"])
        row = next(r for r in sheet.iter_rows(min_row=2) if r[headers.index("Control Number")].value == "111")
        dollars, share = row[headers.index("Raise at Max Pay")], row[headers.index("Raise at Max Pay (%)")]
        self.assertEqual((dollars.value, share.value), (20000, 0.2))
        self.assertEqual(share.number_format, "+0.0%;-0.0%;0.0%")
        self.assertIn("Raise at max pay:</b> +$20,000 (+20.0%)", paths[reports.HTML_NAME].read_text())
        with zipfile.ZipFile(paths[reports.WORD_NAME]) as archive:
            self.assertIn("Raise at max pay: +$20,000 (+20.0%)", archive.read("word/document.xml").decode())
        self.assertEqual(reports.raise_text(tracked(1, "x").job, 150000), "-$30,000 (-20.0%)")
        self.assertEqual(reports.raise_text(tracked(1, "x", pay=("", "")).job, 150000), "")

    def test_no_raise_without_current_salary(self):
        paths = self.write()
        self.assertNotIn("Raise at max pay", paths[reports.HTML_NAME].read_text())
        with zipfile.ZipFile(paths[reports.WORD_NAME]) as archive:
            self.assertNotIn("Raise at max pay", archive.read("word/document.xml").decode())

    def test_csv_keeps_its_columns_and_adds_numbers_at_the_end(self):
        path = self.write({"current_salary": 100000})[reports.CSV_NAME]
        rows = list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))
        width = len(reports.EXCEL_HEADERS)
        # Then the posting details (#65), which come after these.
        self.assertEqual(rows[0], ["List", *reports.EXCEL_HEADERS[1:],
                                   "Min Annual Pay", "Max Annual Pay", "Open Date", "Close Date (ISO)",
                                   *(name for name, _ in reports.DETAIL_COLUMNS)])
        row = next(r for r in rows if r[rows[0].index("Control Number")] == "111")
        self.assertEqual(row[rows[0].index("Close Date")], "2026-11-30T23:59:59.9970")
        self.assertEqual(row[rows[0].index("Title")], "'" + FORMULAS[0])
        self.assertEqual(row[width:width + 4], ["90000", "120000", "2026-11-02", "2026-11-30"])
        unposted = next(r for r in rows if r[rows[0].index("Control Number")] == "222")
        self.assertEqual(unposted[width:width + 2], ["", ""])

    def test_reports_credit_usajobs_and_link_each_job(self):
        paths = self.write()
        page = paths[reports.HTML_NAME].read_text()
        self.assertIn(CREDIT, page)
        for number in ("111", "222", "333", "999"):
            self.assertIn(f'href="https://www.usajobs.gov/job/{number}"', page)
        with zipfile.ZipFile(paths[reports.WORD_NAME]) as archive:
            document = archive.read("word/document.xml").decode()
        self.assertIn(CREDIT, document)
        self.assertNotIn("on file", document)

    def test_digest_credits_usajobs_on_a_good_run_only(self):
        summary = {"jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 0,
                   "target_agency_matches": 0, "near_misses_reported": 0, "matches": []}
        finished = datetime(2026, 11, 23, 9, 5)
        good = build_digest({"status": "ok", "run_id": "r1"}, summary, finished)
        self.assertIn(CREDIT, plain_text(good))
        self.assertIn(CREDIT, html_text(good))
        self.assertTrue(plain_text(good).endswith(CREDIT + "\n\nRun: r1\n"))
        failed = build_digest({"status": "error", "run_id": "r2"}, {}, finished)
        self.assertNotIn("Source: USAJOBS", plain_text(failed) + html_text(failed))


class ReasonTests(unittest.TestCase):
    def test_reason_is_readable_text_with_a_code(self):
        reason = Reason(Code.SALARY, "posted upper salary $1 does not exceed $2")
        self.assertEqual(reason, "posted upper salary $1 does not exceed $2")
        self.assertIs(reason.code, Code.SALARY)
        self.assertEqual(json.dumps([reason]), '["posted upper salary $1 does not exceed $2"]')
        self.assertEqual("; ".join([reason, reason]).count("posted"), 2)


if __name__ == "__main__":
    unittest.main()
