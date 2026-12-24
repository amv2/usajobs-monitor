"""filters.current_agency, and the NEW flag for a posting that reaches your lists later. Offline."""

import unittest
from datetime import date

from usajobs_monitor.config import ConfigError, validate_config
from usajobs_monitor.reports import active_filters_text
from usajobs_monitor.review import review_job
from usajobs_monitor.tracking import build_view, is_watch_candidate, watch_list_label

from support import MINIMAL, validated

DAY_1, DAY_2, DAY_3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


def job(number="123456789", agency="Example Agency", low="14", high="14", plan="GG", series="0501",
        title="Budget Analyst", top_pay="180000"):
    """A GG-14 budget posting at Example Agency that pays less than ``config()`` asks for."""
    return {"PositionTitle": title, "DepartmentName": agency, "OrganizationName": agency,
            "PositionURI": f"https://www.usajobs.gov/job/{number}",
            "PositionRemuneration": [{"MinimumRange": "140000", "MaximumRange": top_pay, "RateIntervalCode": "PA"}],
            "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}], "JobGrade": [{"Code": plan}],
            "JobCategory": [{"Code": series, "Name": "Series"}],
            "ApplicationCloseDate": "2099-01-31T23:59:59.9970",
            "UserArea": {"Details": {"HiringPath": ["public"], "LowGrade": low, "HighGrade": high}}}


def config(**filters):
    return validated({"profile": {"current_agency": "Example Agency", "current_agency_terms": ["Example Agency"]},
                      "search": {"role_title_terms": ["budget"]}, "eligibility": {"presets": ["public"]},
                      "filters": {"salary_upper_must_exceed": 197200,
                                  "near_miss_upper_salary_must_exceed": 197200, **filters}})


OWN = {"min_grade": 14, "job_series": ["0301"]}


def watched(posting, **filters):
    settings = config(**filters)
    return is_watch_candidate(review_job(posting, settings), settings)


class WatchListTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertEqual(config()["filters"]["current_agency"], {})
        self.assertFalse(watched(job()))

    def test_own_agency_from_the_grade_up(self):
        for low, high, expected in [("13", "13", False), ("13", "14", True), ("14", "14", True), ("15", "15", True)]:
            with self.subTest(low=low, high=high):
                self.assertEqual(watched(job(low=low, high=high), current_agency=OWN), expected)

    def test_other_agencies_and_other_pay_scales_are_not_covered(self):
        self.assertFalse(watched(job(agency="Another Agency"), current_agency=OWN))
        self.assertFalse(watched(job(plan="AD"), current_agency=OWN))

    def test_only_pay_may_fail(self):
        self.assertFalse(watched(job(title="Budget Analyst (Temporary)"), current_agency=OWN,
                                 temporary_terms=["temporary"]))
        self.assertFalse(watched(job(), current_agency=OWN, excluded_job_series=["0501"]))

    def test_well_paid_posting_is_still_a_match(self):
        settings = config(current_agency=OWN)
        self.assertTrue(review_job(job(top_pay="230000"), settings).kept)

    def test_works_next_to_a_watch_list(self):
        filters = {"current_agency": OWN, "watch_list": {"pay_plans": ["GS"], "grades": [15]}}
        self.assertTrue(watched(job(), **filters))
        self.assertTrue(watched(job(agency="Another Agency", plan="GS", low="15", high="15"), **filters))
        self.assertFalse(watched(job(agency="Another Agency", plan="GS"), **filters))


class JobSeriesTests(unittest.TestCase):
    posting = {"title": "Program Specialist", "series": "0301"}

    def test_series_counts_at_your_agency_only(self):
        self.assertTrue(watched(job(**self.posting), current_agency=OWN))
        self.assertFalse(watched(job(**self.posting), current_agency={"min_grade": 14}))
        self.assertFalse(watched(job(**{**self.posting, "series": "0999"}), current_agency=OWN))
        settings = config(current_agency=OWN, salary_upper_must_exceed=0)
        self.assertFalse(review_job(job(agency="Another Agency", **self.posting), settings).kept)

    def test_series_counts_from_the_grade_up_only(self):
        settings = config(current_agency=OWN, salary_upper_must_exceed=0)
        self.assertTrue(review_job(job(**self.posting), settings).kept)
        self.assertFalse(review_job(job(low="12", high="13", **self.posting), settings).kept)


class WordingTests(unittest.TestCase):
    def test_label(self):
        grade_15 = {"pay_plans": ["GS", "GG"], "grades": [15]}
        self.assertEqual(watch_list_label(config()), "Watch list")
        self.assertEqual(watch_list_label(config(watch_list=grade_15)), "GS/GG-15 watch list")
        self.assertEqual(watch_list_label(config(current_agency=OWN)), "Your-agency watch list")
        self.assertEqual(watch_list_label(config(current_agency=OWN, watch_list=grade_15)),
                         "GS/GG-15 and your-agency watch list")

    def test_active_filters(self):
        text = "\n".join(active_filters_text(config(current_agency=OWN), "job_decisions.csv"))
        self.assertIn("Example Agency", text)
        self.assertIn("At your agency (Example Agency), GS and GG postings from grade 14 up", text)
        self.assertIn("job series 0301 also counts as relevant", text)
        both = config(current_agency={"min_grade": 14, "job_series": ["0301", "0343"]})
        self.assertIn("job series 0301 and 0343 also count as relevant",
                      "\n".join(active_filters_text(both, "job_decisions.csv")))
        self.assertNotIn("from grade", "\n".join(active_filters_text(config(), "job_decisions.csv")))


class ConfigTests(unittest.TestCase):
    def errors(self, value):
        with self.assertRaises(ConfigError) as caught:
            validate_config({**MINIMAL, "filters": {"current_agency": value}})
        return str(caught.exception)

    def warnings(self, value, terms=("Example Agency",)):
        _, found = validate_config({**MINIMAL, "profile": {"current_agency_terms": list(terms)},
                                    "filters": {"current_agency": value}})
        return [line for line in found if "filters.current_agency" in line]

    def test_errors_name_the_setting(self):
        for value, path in [("Example Agency", "filters.current_agency:"),
                            ({"min_grade": "14"}, "filters.current_agency.min_grade"),
                            ({"min_grade": 0}, "filters.current_agency.min_grade"),
                            ({"min_grade": 16}, "filters.current_agency.min_grade"),
                            ({"min_grade": 14, "job_series": ["301"]}, "filters.current_agency.job_series[0]"),
                            ({"min_grade": 14, "job_series": "0301"}, "filters.current_agency.job_series")]:
            with self.subTest(value=value):
                self.assertIn(path, self.errors(value))

    def test_warnings_when_the_rule_can_not_apply(self):
        self.assertEqual(self.warnings(OWN), [])
        self.assertIn("needs min_grade", self.warnings({"job_series": ["0301"]})[0])
        self.assertIn("current_agency_terms is empty", self.warnings(OWN, terms=())[0])
        self.assertTrue(self.warnings({**OWN, "grade": 14}))


class NewFlagTests(unittest.TestCase):
    """A posting is NEW the first time it reaches one of your lists, not the first time a run sees it."""

    def run_view(self, settings, history, day, posting=None, decisions=None):
        results = [review_job(posting or job(), settings), review_job(job("222222222", top_pay="230000"), settings)]
        return build_view(results, settings, history, decisions or {}, day, day.isoformat())

    def test_new_when_a_later_run_lists_it(self):
        first = self.run_view(config(), None, DAY_1)
        self.assertEqual(first.history["jobs"]["123456789"]["list"], "excluded")
        self.assertFalse(first.history["jobs"]["123456789"]["listed"])
        second = self.run_view(config(current_agency=OWN), first.history, DAY_2)
        self.assertIn("NEW", second.flags["123456789"])
        self.assertNotIn("NEW", second.flags.get("222222222", []))
        third = self.run_view(config(current_agency=OWN), second.history, DAY_3)
        self.assertNotIn("NEW", third.flags.get("123456789", []))

    def test_not_new_when_it_comes_back(self):
        first = self.run_view(config(current_agency=OWN), None, DAY_1)
        second = self.run_view(config(), first.history, DAY_2)
        self.assertEqual(second.history["jobs"]["123456789"]["list"], "excluded")
        third = self.run_view(config(current_agency=OWN), second.history, DAY_3)
        self.assertNotIn("NEW", third.flags.get("123456789", []))

    def test_history_from_an_earlier_version(self):
        first = self.run_view(config(current_agency=OWN), None, DAY_1)
        for entry in first.history["jobs"].values():
            del entry["listed"]
        second = self.run_view(config(current_agency=OWN), first.history, DAY_2)
        self.assertNotIn("NEW", second.flags.get("123456789", []))
        self.assertTrue(second.history["jobs"]["123456789"]["listed"])

    def test_your_agency_tag_only_on_the_watch_list(self):
        settings = config(current_agency=OWN, watch_list={"pay_plans": ["GS"], "grades": [15]})
        view = self.run_view(settings, None, DAY_1)
        self.assertEqual(view.flags["123456789"], ["YOUR AGENCY"])
        self.assertEqual(view.flags["222222222"], [])  # a match: no tag needed
        other = self.run_view(settings, None, DAY_1, job(agency="Another Agency", plan="GS", low="15", high="15"))
        self.assertEqual(other.flags["123456789"], [])

    def test_still_filtered_out_posting_is_not_new_again(self):
        first = self.run_view(config(), None, DAY_1)
        second = self.run_view(config(), first.history, DAY_2)
        self.assertNotIn("NEW", second.flags.get("123456789", []))


if __name__ == "__main__":
    unittest.main()
