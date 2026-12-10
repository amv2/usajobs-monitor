"""Missing and non-annual pay: unposted pay is unknown, not $0."""

import unittest

from usajobs_monitor import review, tracking
from datetime import date

from usajobs_monitor.jobs import annual_pay_range, close_date, open_date, salary_display, salary_lower, salary_upper
from usajobs_monitor.reasons import Code

from support import validated


def job(bands, plan="GS", low="14", high="14"):
    return {"PositionTitle": "Budget Analyst", "OrganizationName": "Smithsonian Institution",
            "JobGrade": [{"Code": plan}], "UserArea": {"Details": {"HiringPath": ["public"],
                                                                     "LowGrade": low, "HighGrade": high}},
            "PositionOfferingType": [{"Code": "15317"}], "PositionRemuneration": bands}


def config(floor, min_grade=None):
    return validated({"search": {"target_role_keywords": ["budget"], "target_agencies": []},
                      "filters": {"salary_upper_must_exceed": floor, "min_gs_grade": min_grade, "current_agency_terms": [],
                                  "temporary_terms": [], "mismatch_terms": [], "senior_executive_terms": []},
                      "eligibility": {"service": "competitive", "has_competitive_status": True}})


class SalaryUpperTests(unittest.TestCase):
    def test_missing_or_blank_pay_is_none(self):
        for bands in ([], None, [{"MaximumRange": ""}], [{"MaximumRange": "N/A"}], [{"MaximumRange": "0"}]):
            self.assertIsNone(salary_upper({"PositionRemuneration": bands}), bands)
        self.assertIsNone(salary_upper({}))

    def test_rates_are_annualized(self):
        self.assertEqual(salary_upper(job([{"MaximumRange": "50.00", "RateIntervalCode": "PH"}])), 50 * 2087)
        self.assertEqual(salary_upper(job([{"MaximumRange": "5,000", "RateIntervalCode": "BW"}])), 130000)
        self.assertEqual(salary_upper(job([{"MaximumRange": "150000", "RateIntervalCode": "PA"}])), 150000)

    def test_lowest_minimum_is_annualized_too(self):
        bands = [{"MinimumRange": "40.00", "MaximumRange": "50.00", "RateIntervalCode": "PH"},
                 {"MinimumRange": "90,000", "MaximumRange": "120000", "RateIntervalCode": "PA"}]
        self.assertEqual(salary_lower(job(bands)), 40 * 2087)
        self.assertEqual(salary_upper(job(bands)), 120000)
        for bands in ([], [{"MinimumRange": "", "MaximumRange": "100000"}], [{"MinimumRange": "0"}]):
            self.assertIsNone(salary_lower({"PositionRemuneration": bands}), bands)

    def test_annual_pay_range_is_the_rounded_lowest_and_highest(self):
        # One implementation for the spreadsheets (#54) and the run summary and webhook (#66).
        bands = [{"MinimumRange": "40.15", "MaximumRange": "50.00", "RateIntervalCode": "PH"},
                 {"MinimumRange": "90,000", "MaximumRange": "120000", "RateIntervalCode": "PA"}]
        self.assertEqual(annual_pay_range(job(bands)), (round(40.15 * 2087), 120000))
        self.assertEqual(annual_pay_range(job([{"MinimumRange": "", "MaximumRange": "100000"}])), (None, 100000))
        self.assertEqual(annual_pay_range({}), (None, None))

    def test_display_tolerates_text(self):
        self.assertEqual(salary_display(job([{"MinimumRange": "N/A", "MaximumRange": "100", "RateIntervalCode": "PA"}])),
                         "$0 - $100 PA")


class PostingDateTests(unittest.TestCase):
    def test_open_and_close_days_drop_the_time(self):
        posting = {"PublicationStartDate": "2026-11-02T00:00:00.0000", "ApplicationCloseDate": "2026-11-30T23:59:59.9970"}
        self.assertEqual((open_date(posting), close_date(posting)), (date(2026, 11, 2), date(2026, 11, 30)))
        self.assertEqual(open_date({"PositionStartDate": "2026-11-03"}), date(2026, 11, 3))
        self.assertEqual((open_date({}), close_date({"ApplicationCloseDate": "next week"})), (None, None))


class MissingSalaryReviewTests(unittest.TestCase):
    def test_no_floor_keeps_unposted_pay(self):
        result = review.review_job(job([]), config(0))
        self.assertNotIn(Code.SALARY, [r.code for r in result.reasons])
        self.assertTrue(result.kept, result.reasons)

    def test_floor_marks_unposted_pay_unconfirmed(self):
        result = review.review_job(job([]), config(150000))
        self.assertEqual([r.code for r in result.reasons], [Code.SALARY])
        self.assertIn("salary not posted", result.reasons[0])
        self.assertNotIn("$0", result.reasons[0])
        self.assertTrue(tracking.clears_near_miss_floor(result.job, 140000, None))

    def test_grade_rule_still_applies_without_pay(self):
        result = review.review_job(job([], low="11", high="12"), config(150000, min_grade=14))
        self.assertEqual(len(result.reasons), 1)
        self.assertIn("top grade GS-12 is below GS-14", result.reasons[0])

    def test_grade_rule_applies_with_no_floor(self):
        result = review.review_job(job([], low="11", high="12"), config(0, min_grade=14))
        self.assertIn("below GS-14", result.reasons[0])

    def test_hourly_pay_compared_as_annual(self):
        result = review.review_job(job([{"MaximumRange": "80", "RateIntervalCode": "PH"}], plan="WG"), config(150000))
        self.assertTrue(result.kept, result.reasons)


if __name__ == "__main__":
    unittest.main()
