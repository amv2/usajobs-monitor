"""Offline checks for the opt-in searches by job series and agency code, with the API mocked."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from usajobs_monitor import api, cli, runner, tools
from usajobs_monitor.config import ConfigError, load_settings, validate_config

from support import validated

ENV = {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k"}
PROFILE = {"search": {"locations": ["Denver, Colorado"], "target_role_keywords": ["budget analyst"],
                      "role_title_terms": ["budget"], "salary_query_floor": 90000,
                      "target_job_series": ["0560", "0501"], "target_agency_codes": ["xx01", " XX01 ", "YY"],
                      "search_by_series": True, "search_by_agency": True},
           "filters": {"salary_upper_must_exceed": 100000},
           "eligibility": {"presets": ["public"]},
           "report": {"formats": ["html", "csv"]}}


def posting(number, title, series, pay=150000):
    return {"PositionTitle": title, "OrganizationName": "Department of Example",
            "PositionURI": f"https://www.usajobs.gov/job/{number}",
            "JobCategory": [{"Code": series, "Name": "Example series"}],
            "PositionRemuneration": [{"MinimumRange": "80000", "MaximumRange": str(pay)}],
            "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}],
            "JobGrade": [{"Code": "GS"}], "ApplicationCloseDate": "2099-01-31T23:59:59.9970",
            "UserArea": {"Details": {"HiringPath": ["public"], "LowGrade": "12", "HighGrade": "13"}}}


def payload(*jobs, total=None):
    return {"SearchResult": {"SearchResultCountAll": len(jobs) if total is None else total,
                             "SearchResultItems": [{"MatchedObjectDescriptor": job} for job in jobs]}}


KEYWORD_JOB = posting(1, "Budget Analyst", "0560")
BOTH_JOB = posting(2, "Budget Analyst", "0560")
SERIES_ONLY_MATCH = posting(3, "Financial Specialist", "0501")  # no keyword or title term: the series is its signal
SERIES_ONLY_LOW_PAY = posting(4, "Financial Specialist", "0501", pay=95000)
AGENCY_ONLY_OTHER_ROLE = posting(5, "IT Specialist", "2210")  # no role signal: a hard no


def by_search(params, email, api_key):
    """What USAJOBS returns for each kind of search in these tests."""
    if params.get("Keyword"):
        return payload(KEYWORD_JOB, BOTH_JOB)
    if params.get("JobCategoryCode"):
        return payload(BOTH_JOB, SERIES_ONLY_MATCH, SERIES_ONLY_LOW_PAY)
    if params.get("Organization"):
        return payload(SERIES_ONLY_MATCH, AGENCY_ONLY_OTHER_ROLE)
    raise AssertionError(f"unexpected search {params}")


def numbers(jobs):
    return [api.posting_key(job) for job in jobs]


class ConfigTests(unittest.TestCase):
    def test_off_by_default(self):
        search = validated()["search"]
        self.assertEqual((search["search_by_series"], search["search_by_agency"], search["target_agency_codes"]),
                         (False, False, []))

    def test_agency_names_are_not_codes(self):
        with self.assertRaises(ConfigError) as caught:
            validated({"search": {"target_agency_codes": ["Department of Example"]}})
        self.assertIn("search.target_agency_codes[0]", str(caught.exception))
        self.assertIn("not an agency name", str(caught.exception))
        with self.assertRaises(ConfigError):
            validated({"search": {"search_by_series": "yes"}})

    def test_turning_one_on_without_codes_warns(self):
        _, warnings = validate_config({"search": {"locations": ["X"], "target_role_keywords": ["y"],
                                                  "search_by_series": True, "search_by_agency": True,
                                                  "target_agencies": ["Department of Example"]}})
        self.assertTrue(any(w.startswith("search.search_by_series: target_job_series is empty") for w in warnings))
        self.assertTrue(any(w.startswith("search.search_by_agency: target_agency_codes is empty") for w in warnings))
        self.assertFalse(any("unknown setting" in w for w in warnings))

    def test_codes_sent_are_cleaned_and_joined(self):
        self.assertEqual(api.extra_search_codes(validated(PROFILE)["search"]),
                         {"series": "0560;0501", "agency": "XX01;YY"})
        off = validated({"search": {**PROFILE["search"], "search_by_series": False}})["search"]
        self.assertEqual(api.extra_search_codes(off), {"agency": "XX01;YY"})


class SearchTests(unittest.TestCase):
    def config(self, **search):
        config = validated({**PROFILE, "search": {**PROFILE["search"], **search}})
        return {**config, "credentials": {"email": "e", "api_key": "k"}}

    def search(self, config, fetch=by_search, failures=None):
        extra = {}
        with mock.patch.object(api, "fetch_usajobs", side_effect=fetch) as fake:
            jobs, calls, warnings = api.search_all_jobs(config, failures=failures, extra=extra)
        return jobs, calls, extra, [c.args[0] for c in fake.call_args_list]

    def test_off_sends_only_keyword_searches_and_records_nothing(self):
        config = self.config(search_by_series=False, search_by_agency=False)
        jobs, calls, extra, sent = self.search(config)
        self.assertEqual((numbers(jobs), calls, extra), (["1", "2"], 1, {}))
        self.assertTrue(all("JobCategoryCode" not in p and "Organization" not in p for p in sent))

    def test_extra_searches_share_the_keyword_search_parameters(self):
        _, _, _, sent = self.search(self.config(include_remote_jobs=True))
        keyword_local, keyword_remote, series_local, series_remote, agency_local, agency_remote = sent
        shared = {"Radius": 25, "DatePosted": 14, "RemunerationMinimumAmount": 90000,
                  "ResultsPerPage": api.RESULTS_PER_PAGE, "Page": 1}
        self.assertEqual(series_local, {**shared, "JobCategoryCode": "0560;0501", "LocationName": "Denver, Colorado"})
        self.assertEqual(series_remote, {**shared, "JobCategoryCode": "0560;0501", "RemoteIndicator": "true"})
        self.assertEqual(agency_local, {**shared, "Organization": "XX01;YY", "LocationName": "Denver, Colorado"})
        self.assertEqual(agency_remote, {**shared, "Organization": "XX01;YY", "RemoteIndicator": "true"})
        self.assertEqual(keyword_local, {**shared, "Keyword": "budget analyst", "LocationName": "Denver, Colorado"})
        self.assertEqual(keyword_remote, {**shared, "Keyword": "budget analyst", "RemoteIndicator": "true"})

    def test_results_merge_into_one_pool_deduped_by_control_number(self):
        jobs, calls, extra, _ = self.search(self.config())
        self.assertEqual((numbers(jobs), calls), (["1", "2", "3", "4", "5"], 3))
        self.assertEqual(extra, {"series": {"2", "3", "4"}, "agency": {"3", "5"}, "new": {"3", "4", "5"},
                                 "requests": 2})

    def test_codes_are_combined_so_requests_grow_with_places_not_codes(self):
        series = [f"{code:04d}" for code in range(301, 313)]
        config = self.config(target_job_series=series, search_by_agency=False, include_remote_jobs=True,
                             locations=["Denver, Colorado", "Boise, Idaho", "Reno, Nevada"])
        _, _, extra, sent = self.search(config)
        series_searches = [p for p in sent if "JobCategoryCode" in p]
        self.assertEqual(len(series_searches), 4)  # three locations and remote, for twelve series
        self.assertEqual(series_searches[0]["JobCategoryCode"], ";".join(series))
        self.assertEqual(extra["requests"], 4)

    def test_extra_searches_read_every_page(self):
        def paged(params, email, api_key):
            if params.get("JobCategoryCode"):
                return payload(posting(10 + params["Page"], "Financial Specialist", "0501"), total=2)
            return payload()

        jobs, calls, extra, sent = self.search(self.config(search_by_agency=False), fetch=paged)
        self.assertEqual([p["Page"] for p in sent if "JobCategoryCode" in p], [1, 2])
        self.assertEqual((numbers(jobs), calls, extra["requests"], extra["new"]), (["11", "12"], 3, 2, {"11", "12"}))

    def test_a_failed_extra_search_is_named_and_the_rest_still_run(self):
        def failing(params, email, api_key):
            if params.get("JobCategoryCode"):
                raise RuntimeError("USAJOBS API returned HTTP 500: body")
            return by_search(params, email, api_key)

        failures = []
        jobs, _, extra, _ = self.search(self.config(), fetch=failing, failures=failures)
        self.assertEqual(failures, ["'job series 0560, 0501' (Denver, Colorado)"])
        self.assertEqual((numbers(jobs), extra["series"], extra["agency"]), (["1", "2", "3", "5"], set(), {"3", "5"}))

    def test_failed_extra_searches_never_fail_the_run_on_their_own(self):
        # The more-than-half rule (#57) counts keyword searches only: here 2 of 3 requests fail,
        # but the one keyword search worked, so the run goes on, incomplete.
        def extras_fail(params, email, api_key):
            if params.get("JobCategoryCode") or params.get("Organization"):
                raise RuntimeError("USAJOBS API returned HTTP 500: body")
            return by_search(params, email, api_key)

        failures = []
        jobs, _, extra, _ = self.search(self.config(), fetch=extras_fail, failures=failures)
        self.assertEqual(len(failures), 2)
        self.assertEqual((numbers(jobs), extra["new"]), (["1", "2"], set()))

    def test_failed_keyword_searches_fail_the_run_before_the_extra_searches(self):
        def keywords_fail(params, email, api_key):
            if params.get("Keyword"):
                raise RuntimeError("USAJOBS API returned HTTP 503: body")
            return by_search(params, email, api_key)

        with self.assertRaises(api.SearchFailed) as caught:
            self.search(self.config(), fetch=keywords_fail, failures=[])
        self.assertEqual((caught.exception.failed, caught.exception.attempted), (1, 1))
        self.assertIsInstance(caught.exception.__cause__, RuntimeError)
        with mock.patch.object(api, "fetch_usajobs", side_effect=keywords_fail) as fake, \
                self.assertRaises(api.SearchFailed):
            api.search_all_jobs(self.config(), failures=[], extra={})
        self.assertTrue(all("Keyword" in c.args[0] for c in fake.call_args_list))  # no extra search was sent

    def test_ad_hoc_keyword_tool_search_runs_only_that_keyword(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = load_settings(Path(folder) / "p.toml", env=ENV, raw=PROFILE)
            with mock.patch.object(api, "fetch_usajobs", side_effect=by_search) as fake:
                tools.search_jobs(settings, keyword="accountant")
            self.assertEqual([c.args[0].get("Keyword") for c in fake.call_args_list], ["accountant"])
            with mock.patch.object(api, "fetch_usajobs", side_effect=by_search) as fake:
                out = tools.search_jobs(settings, include_excluded=True)
            self.assertEqual(len(fake.call_args_list), 3)
            self.assertEqual(out["jobs_reviewed"], 5)


class RunSummaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(api, "fetch_usajobs", side_effect=by_search).start()

    def settings(self, profile=PROFILE):
        return load_settings(self.base / "p.toml", env=ENV, raw=profile)

    def test_summary_counts_what_the_extra_searches_added(self):
        summary = runner.run_search(self.settings(), self.base / "out")
        self.assertEqual(summary["extra_searches"], {
            "series": 3, "agency": 2, "new_unique": 3, "requests": 2,
            "new_on_lists": {"matches": 1, "watch_list": 0, "near_misses": 1}})
        # The extra postings went through the same filters: the series-only posting is a
        # match, the low-paid one a near miss, and the other occupation is excluded.
        self.assertEqual(sorted(m["control_number"] for m in summary["matches"]), ["1", "2", "3"])
        self.assertEqual(summary["jobs_reviewed"], 5)
        self.assertEqual(summary["usajobs_searches"], 3)
        saved = json.loads((self.base / "out" / runner.SUMMARY).read_text())
        self.assertEqual(saved["extra_searches"]["new_unique"], 3)
        self.assertEqual(runner.extra_searches_line(summary),
                         "Extra searches: postings found 3 by job series, 2 by agency; 3 not found by any keyword "
                         "search (1 match, 0 on the watch list, 1 near miss); 2 requests.")

    def test_summary_has_no_extra_searches_when_they_are_off(self):
        profile = {**PROFILE, "search": {**PROFILE["search"], "search_by_series": False, "search_by_agency": False}}
        summary = runner.run_search(self.settings(profile), self.base / "out")
        self.assertNotIn("extra_searches", summary)
        self.assertEqual(runner.extra_searches_line(summary), "")

    def test_line_names_only_the_kinds_that_ran(self):
        line = runner.extra_searches_line({"extra_searches": {
            "series": 1, "new_unique": 0, "requests": 1,
            "new_on_lists": {"matches": 0, "watch_list": 0, "near_misses": 2}}})
        self.assertEqual(line, "Extra searches: postings found 1 by job series; 0 not found by any keyword search "
                               "(0 matches, 0 on the watch list, 2 near misses); 1 request.")


class CommandOutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.config = self.base / "usajobs-monitor.toml"
        self.config.write_text('[search]\nlocations = ["Denver, Colorado"]\ntarget_role_keywords = ["budget analyst"]\n'
                               'role_title_terms = ["budget"]\ntarget_job_series = ["0560", "0501"]\n'
                               'target_agency_codes = ["XX01"]\nsearch_by_series = true\nsearch_by_agency = true\n'
                               '[eligibility]\npresets = ["public"]\n[report]\nformats = ["html", "csv"]\n')
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict("os.environ", ENV).start()
        mock.patch.object(api, "fetch_usajobs", side_effect=by_search).start()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*argv, "--config", str(self.config)])
        return code, out.getvalue(), err.getvalue()

    def test_search_prints_one_line_on_the_extra_searches(self):
        code, out, err = self.cli("search", "--output-dir", str(self.base / "out"))
        self.assertEqual(code, 0, err)
        lines = [line for line in out.splitlines() if line.startswith("Extra searches:")]
        self.assertEqual(len(lines), 1)
        self.assertIn("3 not found by any keyword search", lines[0])

    def test_run_keeps_json_on_stdout_and_prints_the_line_on_stderr(self):
        code, out, err = self.cli("run", "--no-deliver")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["search_status"], "ok")
        self.assertIn("Extra searches: postings found 3 by job series, 2 by agency", err)

    def test_check_config_counts_the_extra_searches(self):
        code, out, err = self.cli("check-config")
        self.assertEqual(code, 0, err)
        self.assertIn("Extra searches per run: 2 (by job series (0560, 0501) and by agency (XX01), "
                      "each x 1 locations)", out)


if __name__ == "__main__":
    unittest.main()
