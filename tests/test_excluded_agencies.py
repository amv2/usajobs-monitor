"""filters.excluded_agencies: departments and hiring agencies that are a hard no. Offline."""

import copy
import unittest
from datetime import date

from usajobs_monitor import tracking
from usajobs_monitor.config import ConfigError, validate_config
from usajobs_monitor.reasons import HARD_NO, Code
from usajobs_monitor.reports import active_filters_text, summary_entry
from usajobs_monitor.review import review_job

from support import MINIMAL, validated

TODAY = date(2026, 12, 1)
# The Department of Defense example in docs/CONFIG_REFERENCE.md. USAJOBS lists a military
# department's postings under its own DepartmentName, so all four are named.
DOD = ["Department of Defense", "Department of the Army", "Department of the Navy", "Department of the Air Force"]


def job(number="123456789", department="Department of Example", organization="Example Agency", top_pay="150000"):
    """A GS-13 budget posting open to the public: a match under ``config()`` unless a filter excludes it."""
    return {"PositionTitle": "Budget Analyst", "DepartmentName": department, "OrganizationName": organization,
            "PositionURI": f"https://www.usajobs.gov/job/{number}",
            "PositionRemuneration": [{"MinimumRange": "90000", "MaximumRange": top_pay, "RateIntervalCode": "PA"}],
            "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}], "JobGrade": [{"Code": "GS"}],
            "ApplicationCloseDate": "2099-01-31T23:59:59.9970",
            "UserArea": {"Details": {"HiringPath": ["public"], "LowGrade": "13", "HighGrade": "13"}}}


def config(**filters):
    return validated({"search": {"role_title_terms": ["budget"]}, "eligibility": {"presets": ["public"]},
                      "filters": filters})


def reasons(posting, agencies):
    return review_job(posting, config(excluded_agencies=agencies)).reasons


def excluded(posting, agencies):
    return [reason.code for reason in reasons(posting, agencies)] == [Code.EXCLUDED_AGENCY]


class MatchingTests(unittest.TestCase):
    def test_department_name_matches_exactly(self):
        for department in DOD:
            with self.subTest(department=department):
                found = reasons(job(department=department), DOD)
                self.assertEqual([r.code for r in found], [Code.EXCLUDED_AGENCY])
                self.assertEqual(found[0], f"excluded agency: {department}")
        self.assertEqual(reasons(job(department="Department of the Treasury"), DOD), [])

    def test_case_spacing_and_punctuation_are_ignored(self):
        for entry in ("department of the navy", "DEPARTMENT OF THE NAVY", "Department of the  Navy.",
                      "  Department-of-the-Navy ", "Department of the Navy,"):
            with self.subTest(entry=entry):
                self.assertTrue(excluded(job(department="Department of the Navy"), [entry]))
        # The posting's own spelling varies too; the reason names it as posted, spacing tidied.
        found = reasons(job(department="Department of the  Navy."), ["Department of the Navy"])
        self.assertEqual(found, ["excluded agency: Department of the Navy."])
        self.assertTrue(excluded(job(department="Department of Health &amp; Human Services"),
                                 ["Department of Health & Human Services"]))

    def test_part_of_a_name_does_not_match_without_a_star(self):
        posting = job(department="Department of the Navy", organization="Defense Logistics Agency")
        for entry in ("Navy", "the Navy", "Department of the", "Department of the Nav", "Defense"):
            with self.subTest(entry=entry):
                self.assertFalse(excluded(posting, [entry]))
        # "Department of Defense" is not "Department of Defense Education Activity".
        self.assertFalse(excluded(job(organization="Department of Defense Education Activity"),
                                  ["Department of Defense"]))

    def test_trailing_star_matches_any_ending(self):
        for organization in ("Defense Logistics Agency", "Defense Finance and Accounting Service",
                             "Defense Information Systems Agency"):
            with self.subTest(organization=organization):
                self.assertTrue(excluded(job(organization=organization), ["Defense *"]))
                self.assertTrue(excluded(job(organization=organization), ["defense*"]))
        # It is still anchored at the start of the name.
        for organization in ("Missile Defense Agency", "Department of Defense Education Activity"):
            with self.subTest(organization=organization):
                self.assertFalse(excluded(job(organization=organization), ["Defense *"]))
        for department in ("Department of the Navy", "Department of the Navy, Example Command"):
            with self.subTest(department=department):
                self.assertTrue(excluded(job(department=department), ["Department of the Navy*"]))

    def test_organization_name_matches_too(self):
        posting = job(department="Department of Defense", organization="Defense Logistics Agency")
        self.assertEqual(reasons(posting, ["Defense Logistics Agency"]), ["excluded agency: Defense Logistics Agency"])
        # When both names match, the reason names the department.
        self.assertEqual(reasons(posting, ["Defense Logistics Agency", "Department of Defense"]),
                         ["excluded agency: Department of Defense"])

    def test_missing_names_never_match(self):
        posting = job()
        del posting["DepartmentName"]
        posting["OrganizationName"] = None
        self.assertEqual(reasons(posting, ["Defense *"]), [])

    def test_empty_list_changes_nothing(self):
        self.assertEqual(config()["filters"]["excluded_agencies"], [])
        for agencies in (None, []):
            with self.subTest(agencies=agencies):
                settings = config() if agencies is None else config(excluded_agencies=agencies)
                for department in DOD:
                    self.assertTrue(review_job(job(department=department), settings).kept)
                self.assertEqual(active_filters_text(settings, "d.csv"), active_filters_text(config(), "d.csv"))
        self.assertNotIn("Agencies excluded", "\n".join(active_filters_text(config(), "d.csv")))


class TierTests(unittest.TestCase):
    def test_never_a_near_miss_or_watch_list_entry_even_failing_only_on_pay(self):
        self.assertIn(Code.EXCLUDED_AGENCY, HARD_NO)
        self.assertEqual(Code.EXCLUDED_AGENCY.value, "excluded_agency")
        pay = {"salary_upper_must_exceed": 200000, "watch_list": {"pay_plans": ["GS"], "grades": [13]}}
        postings = [job("1", department="Department of the Army"), job("2", department="Department of Example")]
        # Without the filter, both fail only on pay, so both are on the watch list or near misses.
        before = tracking.build_view([review_job(p, config(**pay)) for p in postings], config(**pay), None, {},
                                     TODAY, "m")
        self.assertEqual(sorted(tracking.job_id(r.job) for r in before.watch + before.near), ["1", "2"])
        settings = config(**pay, excluded_agencies=DOD)
        results = [review_job(p, settings) for p in postings]
        view = tracking.build_view(results, settings, None, {}, TODAY, "m")
        self.assertEqual([tracking.job_id(r.job) for r in view.watch + view.near + view.matches], ["2"])
        self.assertEqual(tracking.near_misses(results[:1]), [])
        entry = summary_entry(results[0], view, with_reasons=True)
        self.assertEqual(entry["exclusion_codes"], ["salary", "excluded_agency"])
        self.assertEqual(entry["exclusion_reasons"][1], "excluded agency: Department of the Army")

    def test_applications_still_listed(self):
        decisions = {"1": {"status": "applied", "note": "", "title": "Budget Analyst", "agency": "",
                           "applied_on": "2026-11-20", "decided_on": "2026-11-20"}}
        posting = job("1", department="Department of the Air Force")
        settings = config(excluded_agencies=DOD)
        view = tracking.build_view([review_job(posting, settings)], settings, None, decisions, TODAY, "m")
        self.assertEqual(view.matches, [])
        apps = view.active_applications()
        self.assertEqual([(a["control_number"], a["status"]) for a in apps], [("1", "applied")])
        self.assertEqual(apps[0]["list"], "excluded")
        self.assertIn("APPLIED", view.flags["1"])


class ConfigAndReportTests(unittest.TestCase):
    def test_bad_values_are_named(self):
        with self.assertRaises(ConfigError) as caught:
            config(excluded_agencies=["", "  ", 3, "*", "Department of the Navy"])
        errors = caught.exception.errors
        hint = 'expected a department or agency name such as "Department of the Navy"'
        for expected in (f"filters.excluded_agencies[0]: {hint}", f"filters.excluded_agencies[1]: {hint}",
                         "filters.excluded_agencies[2]: expected a string", f"filters.excluded_agencies[3]: {hint}"):
            self.assertIn(expected, errors)
        self.assertEqual(len(errors), 4)
        for bad, message in (("Department of Defense", "expected a list of strings, not a single string"),
                             ({"name": "Department of Defense"}, "expected a list of strings"), (5, "expected a list")):
            with self.subTest(bad=bad), self.assertRaises(ConfigError) as caught:
                config(excluded_agencies=bad)
            self.assertIn(f"filters.excluded_agencies: {message}", caught.exception.errors[0])

    def test_known_setting_with_no_warning(self):
        raw = copy.deepcopy(MINIMAL)
        raw["filters"] = {"excluded_agencies": DOD}
        raw["report"] = {"formats": ["html", "csv"]}  # set, so validation has no formats warning
        settings, warnings = validate_config(raw)
        self.assertEqual((settings["filters"]["excluded_agencies"], warnings), (DOD, []))

    def test_active_filters_line(self):
        lines = active_filters_text(config(excluded_agencies=["Department of Defense", " Department of the  Army ",
                                                              "Defense *"]), "d.csv")
        line = next(line for line in lines if line.startswith("Agencies excluded:"))
        expected = "Agencies excluded: Department of Defense, Department of the Army, Defense *. "
        self.assertTrue(line.startswith(expected), line)
        self.assertIn("department or hiring agency", line)
        near = next(line for line in lines if line.startswith("Near misses:"))
        self.assertIn("excluded series, excluded agencies,", near)
        self.assertNotIn("excluded agencies", "\n".join(active_filters_text(config(), "d.csv")))


if __name__ == "__main__":
    unittest.main()
