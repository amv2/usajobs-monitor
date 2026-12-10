"""Config validation, defaults, old-key compatibility, deprecation warnings, and credentials
from the environment."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from usajobs_monitor import cli
from usajobs_monitor.config import (
    DEFAULT_SCORING,
    DEFAULT_TEMPORARY_TERMS,
    ConfigError,
    current_salary,
    load_settings,
    resolve_credentials,
    validate_config,
)

ROOT = Path(__file__).resolve().parent.parent
MINIMAL = {"search": {"locations": ["Arlington, Virginia"], "target_role_keywords": ["budget analyst"]}}
KEY = "k3y-value-that-must-not-leak"


class ValidationTests(unittest.TestCase):
    def errors(self, raw):
        with self.assertRaises(ConfigError) as caught:
            validate_config(raw)
        return caught.exception.errors

    def test_minimal_config_gets_defaults(self):
        config, warnings = validate_config(MINIMAL)
        self.assertEqual([w.split(":")[0] for w in warnings], ["report.formats"])  # see FormatsDefaultTests
        self.assertEqual(config["search"]["radius_miles"], 25)
        self.assertEqual(config["search"]["search_only_keywords"], [])
        self.assertEqual(config["filters"]["watch_list"], {})
        self.assertEqual(config["filters"]["near_miss_upper_salary_must_exceed"], 0)
        self.assertIsNone(config["filters"]["near_miss_min_gs_grade"])
        self.assertEqual(config["filters"]["excluded_pay_plans"], [])
        self.assertTrue(config["filters"]["exclude_senior_executive"])
        self.assertEqual(config["filters"]["temporary_terms"], DEFAULT_TEMPORARY_TERMS)
        self.assertEqual(config["eligibility"]["service"], "none")
        self.assertEqual(config["scoring"], DEFAULT_SCORING)
        self.assertEqual(config["paths"]["reports_dir"], "reports")
        self.assertEqual(config["report"]["title"], "USAJOBS Job Monitor")

    def test_defaults_the_code_reads_without_a_fallback(self):
        # review, reports, tracking and delivery read these straight from the validated config.
        config, _ = validate_config(MINIMAL)
        self.assertEqual(config["profile"]["current_agency_terms"], [])
        self.assertEqual((config["report"]["formats"], config["report"]["closing_soon_days"]), (["docx", "xlsx"], 3))
        self.assertEqual({key: config["delivery"][key] for key in
                          ("timeout_seconds", "max_items", "near_misses", "notify_on_failure", "max_attempts",
                           "hide_fit_levels")},
                         {"timeout_seconds": 30, "max_items": 5, "near_misses": "new", "notify_on_failure": True,
                          "max_attempts": 3, "hide_fit_levels": []})
        # A value left empty in the file gets the default too.
        config, _ = validate_config({**MINIMAL, "scoring": {"title": None}, "report": {"closing_soon_days": None},
                                     "filters": {"exclude_senior_executive": None}})
        self.assertEqual(config["scoring"], DEFAULT_SCORING)
        self.assertEqual(config["report"]["closing_soon_days"], 3)
        self.assertTrue(config["filters"]["exclude_senior_executive"])

    def test_input_is_not_mutated(self):
        raw = json.loads(json.dumps(MINIMAL))
        validate_config(raw)
        self.assertEqual(raw, MINIMAL)

    def test_required_keys_named_by_path(self):
        self.assertEqual(self.errors({}), ["search.locations: required: a non-empty list of strings",
                                           "search.target_role_keywords: required: a non-empty list of strings"])

    def test_type_errors_name_the_exact_setting(self):
        raw = {"search": {**MINIMAL["search"], "radius_miles": "35", "target_job_series": ["0501", "510"],
                          "locations": "Arlington, Virginia"},
               "filters": {"watch_list": {"pay_plans": ["GS"], "grades": ["fifteen"]},
                           "exclude_senior_executive": "yes"},
               "eligibility": {"service": "public"}}
        self.assertEqual(sorted(self.errors(raw)), sorted([
            "search.locations: expected a list of strings, not a single string",
            "search.radius_miles: expected an integer",
            'search.target_job_series[1]: expected a 4-digit series like "0510"',
            "filters.exclude_senior_executive: expected true or false",
            "filters.watch_list.grades[0]: expected an integer",
            'eligibility.service: expected one of "competitive", "excepted", "none"',
        ]))

    def test_current_salary_is_optional_and_positive(self):
        config, _ = validate_config(MINIMAL)
        self.assertIsNone(config["profile"]["current_salary"])
        self.assertIsNone(current_salary(config))
        config, _ = validate_config({**MINIMAL, "profile": {"current_salary": 120000}})
        self.assertEqual(current_salary(config), 120000)
        for bad, message in ((0, "expected your annual salary in dollars, above 0"), (-5, "must not be negative"),
                             ("120,000", "expected a number"), (True, "expected a number")):
            with self.subTest(value=bad):
                errors = self.errors({**MINIMAL, "profile": {"current_salary": bad}})
                self.assertEqual(len(errors), 1, errors)
                self.assertTrue(errors[0].startswith(f"profile.current_salary: {message}"), errors)

    def test_date_posted_days_is_the_range_usajobs_accepts(self):
        for days in (0, 60):
            config, _ = validate_config({"search": {**MINIMAL["search"], "date_posted_days": days}})
            self.assertEqual(config["search"]["date_posted_days"], days)
        self.assertEqual(validate_config(MINIMAL)[0]["search"]["date_posted_days"], 14)
        self.assertEqual(self.errors({"search": {**MINIMAL["search"], "date_posted_days": 61}}),
                         ["search.date_posted_days: expected 0 to 60, the range the USAJOBS search accepts"])
        self.assertEqual(self.errors({"search": {**MINIMAL["search"], "date_posted_days": -1}}),
                         ["search.date_posted_days: must not be negative"])

    def test_unknown_keys_warn(self):
        _, warnings = validate_config({**MINIMAL, "filtres": {}, "search": {**MINIMAL["search"], "radius": 5}})
        self.assertIn("filtres: unknown setting, ignored", warnings)
        self.assertIn("search.radius: unknown setting, ignored", warnings)

    def test_blank_report_title_uses_the_default(self):
        for blank in ("", "   ", None):
            with self.subTest(title=blank):
                config, warnings = validate_config({**MINIMAL, "report": {"title": blank, "formats": ["html"]}})
                self.assertEqual((config["report"]["title"], warnings), ("USAJOBS Job Monitor", []))
        config, _ = validate_config({**MINIMAL, "report": {"title": " Budget jobs "}})
        self.assertEqual(config["report"]["title"], " Budget jobs ")

    def test_keep_runs_defaults_to_keeping_every_run(self):
        config, _ = validate_config(MINIMAL)
        self.assertEqual(config["report"]["keep_runs"], 0)
        config, warnings = validate_config({**MINIMAL, "report": {"keep_runs": 30, "formats": ["html"]}})
        self.assertEqual((config["report"]["keep_runs"], warnings), (30, []))
        for bad, message in ((-1, "must not be negative"), (2.5, "expected an integer"),
                             (True, "expected an integer"), ("30", "expected an integer")):
            with self.subTest(keep_runs=bad):
                self.assertEqual(self.errors({**MINIMAL, "report": {"keep_runs": bad}}),
                                 [f"report.keep_runs: {message}"])

    def test_old_json_layout_still_loads(self):
        raw = {
            "credentials": {"email": "PUT_YOUR_EMAIL_HERE", "api_key": "PUT_YOUR_USAJOBS_API_KEY_HERE"},
            "resume_folder": "/tmp/resumes",
            "user_profile": {"home_zip": "00000", "current_agency": "Example Agency", "rounded_salary_benchmark": 1},
            "search": {**MINIMAL["search"], "radius_miles": 35, "include_remote_jobs": False, "date_posted_days": 14,
                       "salary_query_floor": 120000, "target_agencies": []},
            "filters": {"salary_upper_must_exceed": 197200, "current_agency_terms": ["EXA"],
                        "temporary_terms": [" nte "], "senior_executive_terms": [" ses "], "mismatch_terms": []},
            "eligibility": {"service": "excepted", "has_competitive_status": False,
                            "interchange_agency": "Example Agency", "additional_hiring_paths": []},
        }
        config, warnings = validate_config(raw)
        self.assertEqual(config["paths"]["resume_folder"], "/tmp/resumes")
        self.assertEqual(config["profile"], {"current_agency": "Example Agency", "current_agency_terms": ["EXA"],
                                             "current_salary": None})
        self.assertNotIn("current_agency_terms", config["filters"])
        self.assertEqual(config["filters"]["temporary_terms"], [" nte "])
        # Each old key still works, with a deprecation warning naming its new home and the removal release.
        removal = ". Old keys are deprecated and will be removed in 0.6"
        self.assertEqual([w for w in warnings if not w.startswith("report.formats:")], [
            "resume_folder: old key; use paths.resume_folder instead" + removal,
            "user_profile.home_zip: old key; it was never used, so remove it" + removal,
            "user_profile.current_agency: old key; use profile.current_agency instead" + removal,
            "user_profile.rounded_salary_benchmark: old key; it was never used, so remove it" + removal,
            "filters.current_agency_terms: old key; use profile.current_agency_terms instead" + removal,
        ])

    def test_new_keys_win_over_old_ones_and_warn_only_for_old_ones(self):
        raw = {**MINIMAL, "report": {"formats": ["html"]}, "paths": {"resume_folder": "new"},
               "profile": {"current_agency": "New Agency"}, "resume_folder": "old",
               "user_profile": {"current_agency": "Old Agency"}}
        config, warnings = validate_config(raw)
        self.assertEqual((config["paths"]["resume_folder"], config["profile"]["current_agency"]), ("new", "New Agency"))
        self.assertEqual([w.split(":")[0] for w in warnings], ["resume_folder", "user_profile.current_agency"])
        _, warnings = validate_config({**MINIMAL, "report": {"formats": ["html"]}, "user_profile": {}})
        self.assertEqual(warnings, ["user_profile: old key; use profile instead. Old keys are deprecated and will be "
                                    "removed in 0.6"])
        # The same config without the old keys gets no warnings.
        _, warnings = validate_config({k: v for k, v in raw.items() if k not in ("resume_folder", "user_profile")})
        self.assertEqual(warnings, [])

    def test_shipped_examples_validate(self):
        for path in [ROOT / "examples" / "usajobs-monitor.example.toml", ROOT / "profiles" / "financial-management-dc.toml"]:
            with self.subTest(path=path.name):
                settings = load_settings(path, require_credentials=False)
                # The samples use the newest bundled pay table, which warns once a newer year starts.
                self.assertEqual([w for w in settings.warnings if not w.startswith("target.year:")], [])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_toml_and_relative_paths(self):
        path = self.folder / "usajobs-monitor.toml"
        path.write_text('[paths]\nreports_dir = "out"\n\n[search]\nlocations = ["Arlington, Virginia"]\n'
                        'target_role_keywords = ["budget"]\n')
        settings = load_settings(path, {"USAJOBS_EMAIL": "me@example.com", "USAJOBS_API_KEY": KEY})
        self.assertEqual(settings.reports_dir, self.folder.resolve() / "out")
        self.assertEqual(settings.decisions_path, self.folder.resolve() / "job_decisions.csv")
        self.assertEqual(settings.history_path, self.folder.resolve() / "out" / "usajobs_job_history.json")
        self.assertIsNone(settings.resume_folder)
        self.assertEqual(settings.config["credentials"], {"email": "me@example.com", "api_key": KEY})

    def test_json_config_loads(self):
        path = self.folder / "config.json"
        path.write_text(json.dumps(MINIMAL))
        settings = load_settings(path, require_credentials=False)
        self.assertEqual(settings.config["search"]["locations"], ["Arlington, Virginia"])

    def test_missing_and_unparseable_files(self):
        with self.assertRaises(ConfigError):
            load_settings(self.folder / "nope.toml", require_credentials=False)
        bad = self.folder / "bad.toml"
        bad.write_text(f'api_key = "{KEY}"\n[search\n')
        with self.assertRaises(ConfigError) as caught:
            load_settings(bad, require_credentials=False)
        self.assertNotIn(KEY, str(caught.exception))


class CredentialTests(unittest.TestCase):
    ENV = {"USAJOBS_EMAIL": "env@example.com", "USAJOBS_API_KEY": KEY}

    def test_credentials_in_the_file_are_an_error(self):
        raw = {**MINIMAL, "credentials": {"email": "file@example.com", "api_key": KEY}}
        with self.assertRaises(ConfigError) as caught:
            validate_config(raw)
        self.assertEqual(caught.exception.errors, [
            "credentials.email: read only from environment variables or the keychain since 0.5; remove it from the "
            "file and set USAJOBS_EMAIL, or save it in the keychain with: usajobs-monitor credentials set USAJOBS_EMAIL",
            "credentials.api_key: read only from environment variables or the keychain since 0.5; remove it from the "
            "file and set USAJOBS_API_KEY, or save it in the keychain with: usajobs-monitor credentials set "
            "USAJOBS_API_KEY",
        ])
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn("file@example.com", str(caught.exception))
        # The environment doesn't make it acceptable, and resolve_credentials refuses it on its own too.
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ConfigError):
            load_settings(Path(folder) / "p.json", self.ENV, raw=raw)
        with self.assertRaises(ConfigError):
            resolve_credentials({"credentials": {"api_key": KEY}}, self.ENV)

    def test_same_keys_as_the_old_warning(self):
        # Only a real email or api_key value counts. Placeholders and blanks (the original
        # template) and any other key in the block load as before.
        for credentials, failing in [({"api_key": KEY}, ["credentials.api_key"]),
                                     ({"email": "file@example.com", "api_key": " "}, ["credentials.email"]),
                                     ({"email": "PUT_YOUR_EMAIL_HERE", "api_key": "PUT_YOUR_USAJOBS_API_KEY_HERE"}, []),
                                     ({"email": "", "note": "kept elsewhere"}, []), ({}, [])]:
            with self.subTest(credentials=credentials):
                raw = {**MINIMAL, "report": {"formats": ["html"]}, "credentials": credentials}
                if failing:
                    with self.assertRaises(ConfigError) as caught:
                        validate_config(raw)
                    self.assertEqual([e.split(":")[0] for e in caught.exception.errors], failing)
                else:
                    self.assertEqual(validate_config(raw)[1], [])
        with self.assertRaises(ConfigError) as caught:
            validate_config({**MINIMAL, "credentials": "secret"})
        self.assertEqual(caught.exception.errors, ["credentials: expected a table/object"])

    def test_check_config_names_the_alternatives_without_the_value(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "p.toml"
            path.write_text('[credentials]\nemail = "PUT_YOUR_EMAIL_HERE"\napi_key = "' + KEY + '"\n\n[search]\n'
                            'locations = ["Arlington, Virginia"]\ntarget_role_keywords = ["budget"]\n')
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict("os.environ", {**self.ENV, "USAJOBS_KEYRING": "0"}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["check-config", "--config", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("credentials.api_key: read only from environment variables or the keychain", err.getvalue())
        self.assertIn("usajobs-monitor credentials set USAJOBS_API_KEY", err.getvalue())
        self.assertNotIn("credentials.email", err.getvalue())
        self.assertNotIn(KEY, out.getvalue() + err.getvalue())

    def test_environment_only(self):
        config = {}
        resolve_credentials(config, self.ENV)
        self.assertEqual(config["credentials"], {"email": "env@example.com", "api_key": KEY})

    def test_missing_or_placeholder_credentials_fail_without_values(self):
        config = {"credentials": {"email": "PUT_YOUR_EMAIL_HERE", "api_key": ""}}
        with self.assertRaises(ConfigError) as caught:
            resolve_credentials(config, {"USAJOBS_EMAIL": " "})
        self.assertEqual(caught.exception.errors, [
            "credentials.email: missing; set the USAJOBS_EMAIL environment variable",
            "credentials.api_key: missing; set the USAJOBS_API_KEY environment variable",
        ])


class FormatsDefaultTests(unittest.TestCase):
    """report.formats keeps defaulting to docx and xlsx, with a warning, until 0.6."""

    WARNING = ('report.formats: not set, so docx and xlsx are used for now. Set it explicitly: ["docx", "xlsx"] '
               'keeps these reports; the default changes to ["html", "csv"] in 0.6')

    def test_missing_formats_warn_and_keep_the_old_default(self):
        for report in (None, {}, {"title": "Jobs"}, {"formats": None}):
            with self.subTest(report=report):
                config, warnings = validate_config({**MINIMAL, "report": report})
                self.assertEqual(config["report"]["formats"], ["docx", "xlsx"])
                self.assertEqual(warnings, [self.WARNING])

    def test_formats_set_explicitly_do_not_warn(self):
        for formats in (["docx", "xlsx"], ["html", "csv"], ["csv"]):
            with self.subTest(formats=formats):
                config, warnings = validate_config({**MINIMAL, "report": {"formats": formats}})
                self.assertEqual((config["report"]["formats"], warnings), (formats, []))

    def test_check_config_prints_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "p.json"
            path.write_text(json.dumps(MINIMAL))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict("os.environ", {"USAJOBS_KEYRING": "0"}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["check-config", "--config", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("warning: " + self.WARNING, err.getvalue())


if __name__ == "__main__":
    unittest.main()
