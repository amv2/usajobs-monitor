"""The init wizard, saved profiles, and the decide command. All offline."""

import contextlib
import csv
from datetime import date
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from usajobs_monitor import api, cli, profiles
from usajobs_monitor.config import load_settings
from usajobs_monitor.series import find_series
from usajobs_monitor.tracking import decision_lines, load_decisions, normalize_status, save_decision
from usajobs_monitor.wizard import Cancelled, Wizard, render_profile


class FakeStore:
    def __init__(self):
        self.saved = {}

    def set(self, name, value):
        self.saved[name] = value


def scripted(answers, store=None, secrets=()):
    replies, said = iter(answers), []
    secret_replies = iter(secrets)
    wizard = Wizard(ask=lambda prompt: next(replies), say=said.append,
                    secret=lambda prompt: next(secret_replies), store=store)
    return wizard, said


# Answers in prompt order for an excepted-service veteran in Seattle.
EXCEPTED_VETERAN = [
    "3,4",                        # applicant types: excepted service + veteran
    "Department of Example",      # current agency
    "DOE-X",                      # other names
    "y",                          # interchange agreement?
    "",                           # interchange agency name (defaults to current agency)
    "Seattle, Washington; Tacoma, Washington",
    "40", "y",                    # radius, remote
    "13", "",                     # grade, locality (accept the guess)
    "2",                          # above_grade
    "budget analyst, program analyst",
    "finance", "3", "0343", "",   # series: pick 0505 from the finance list, then 0343
    "2,3",                        # email + discord
    "smtp.example.com", "2", "me@example.invalid", "",
    "y",                          # Word and Excel too
]


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def test_full_answers_write_a_valid_profile(self):
        wizard, said = scripted(EXCEPTED_VETERAN)
        answers = wizard.run()
        path = self.base / "p.toml"
        path.write_text(render_profile(answers))
        settings = load_settings(path, require_credentials=False)
        config = settings.config
        self.assertEqual(config["eligibility"]["presets"], ["excepted-fed", "veteran"])
        self.assertEqual(config["eligibility"]["service"], "excepted")
        self.assertEqual(config["eligibility"]["interchange_agency"], "Department of Example")
        self.assertEqual(config["eligibility"]["additional_hiring_paths"], ["vet"])
        self.assertEqual(config["profile"]["current_agency_terms"], ["Department of Example", "DOE-X"])
        self.assertEqual(config["search"]["locations"], ["Seattle, Washington", "Tacoma, Washington"])
        self.assertTrue(config["search"]["include_remote_jobs"])
        self.assertEqual(config["search"]["target_job_series"], ["0505", "0343"])
        self.assertEqual(config["target"]["resolved"]["locality_code"], "SEA")
        self.assertEqual(config["target"]["match"], "above_grade")
        self.assertEqual(config["report"]["formats"], ["docx", "xlsx", "html", "csv"])
        self.assertEqual(config["delivery"]["email"]["security"], "starttls")
        self.assertEqual(config["delivery"]["email"]["to_addresses"], ["me@example.invalid"])
        self.assertIn("discord", config["delivery"])
        self.assertTrue(any("developer.usajobs.gov" in line for line in said))
        self.assertTrue(any("interchange agreement" in line for line in said))

    def test_minimal_answers_and_no_secrets_in_profile(self):
        store = FakeStore()
        wizard, _ = scripted(["y", "me@example.invalid", "", "Denver, Colorado", "", "", "",
                              "", "budget", "", "", ""], store=store, secrets=["secret-key-value"])
        answers = wizard.run()
        text = render_profile(answers)
        self.assertEqual(store.saved, {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "secret-key-value"})
        self.assertNotIn("secret-key-value", text)
        self.assertNotIn("me@example.invalid", text)
        path = self.base / "p.toml"
        path.write_text(text)
        config = load_settings(path, require_credentials=False).config
        self.assertEqual(config["eligibility"]["presets"], ["public"])
        self.assertEqual(config["search"]["target_role_keywords"], ["Budget Analysis"])
        self.assertNotIn("target", config)
        self.assertEqual(config["report"]["formats"], ["html", "csv"])

    def test_webhook_channel_names_its_variable(self):
        answers = ["", "", "", "Denver, Colorado", "", "", "", "", "budget", "", "6", ""]
        wizard, said = scripted(answers)
        text = render_profile(wizard.run())
        self.assertIn("[delivery.webhook]", text)
        self.assertTrue(any("USAJOBS_WEBHOOK_URL" in line for line in said))
        path = self.base / "p.toml"
        path.write_text(text)
        config = load_settings(path, require_credentials=False).config
        self.assertEqual(config["delivery"]["webhook"]["url_env"], "USAJOBS_WEBHOOK_URL")

    def test_invalid_answers_are_asked_again(self):
        wizard, said = scripted(["0", "9,1", "", "Austin, Texas", "x", "10", "maybe", "n", "16", "",
                                 "data", "", "", ""])
        answers = wizard.run()
        self.assertEqual(answers.presets, ["disability"])  # "public" is implied by every other type
        self.assertEqual(answers.radius_miles, 10)
        self.assertIsNone(answers.grade)
        self.assertTrue(any("from the list" in line for line in said))

    def test_ctrl_d_cancels(self):
        def eof(prompt):
            raise EOFError
        with self.assertRaises(Cancelled):
            Wizard(ask=eof, say=lambda s: None).run()

    def test_series_lookup(self):
        self.assertEqual(find_series("0560"), [("0560", "Budget Analysis")])
        self.assertIn(("0505", "Financial Management"), find_series("finance"))
        self.assertEqual(find_series("12"), [])


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve() / "home"  # Windows temp paths can be 8.3 short names
        self.env = {profiles.HOME_VAR: str(self.home)}
        patch.dict(os.environ, {**self.env, "USAJOBS_KEYRING": "0"}).start()
        self.addCleanup(patch.stopall)

    def save(self, name, reports):
        folder = profiles.profiles_dir()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.toml").write_text(
            f'[paths]\nreports_dir = "{reports}"\n[search]\nlocations = ["Denver, Colorado"]\n'
            'target_role_keywords = ["budget"]\n[report]\nformats = ["html", "csv"]\n')

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_profile_flag_and_single_profile_fallback(self):
        self.save("alex", "alex/reports")
        code, out, _ = self.cli("check-config", "--profile", "alex")
        self.assertEqual(code, 0)
        self.assertIn(str(self.home / "profiles" / "alex" / "reports"), out)
        with patch.object(Path, "cwd", return_value=self.home):
            code, out, _ = self.cli("check-config")  # no ./usajobs-monitor.toml here, one saved profile
        self.assertEqual(code, 0)
        self.assertIn("alex.toml", out)

    def test_unknown_profile_names_the_saved_ones(self):
        self.save("alex", "alex/reports")
        code, _, err = self.cli("check-config", "--profile", "sam")
        self.assertEqual(code, 2)
        self.assertIn("alex", err)

    def test_profiles_lists_each(self):
        self.save("alex", "alex/reports")
        self.save("sam", "sam/reports")
        code, out, _ = self.cli("profiles")
        self.assertEqual(code, 0)
        self.assertIn("alex", out)
        self.assertIn("sam", out)

    def run_all(self, *argv, result=(0, {"run_id": "x"})):
        """``run --all`` with the search faked; returns the exit code, stderr and the profiles that ran."""
        ran = []

        def fake_run(settings, deliver=None, **kwargs):
            ran.append(settings.config_path.stem)
            return result
        with patch("usajobs_monitor.runner.run", fake_run), \
                patch.dict(os.environ, {"USAJOBS_EMAIL": "a@example.invalid", "USAJOBS_API_KEY": "k"}):
            code, _, err = self.cli("run", *argv)
        return code, err, ran

    def test_run_all_runs_each_profile_and_skips_a_shared_reports_folder(self):
        self.save("alex", "alex/reports")
        self.save("sam", "sam/reports")
        code, err, ran = self.run_all("--all", "--no-deliver")
        self.assertEqual((code, ran, err), (0, ["alex", "sam"], ""))
        self.save("sam", "alex/reports")
        self.save("lee", "lee/reports")
        code, err, ran = self.run_all("--all", "--no-deliver")
        self.assertEqual((code, ran), (2, ["lee"]))
        self.assertIn("Profile alex skipped: Profiles alex and sam share the reports folder", err)
        self.assertIn("Profile sam skipped", err)
        self.assertIn("2 of 3 profiles did not finish cleanly: alex, sam", err)

    def test_run_all_reports_a_bad_profile_and_runs_the_others(self):
        self.save("alex", "alex/reports")
        self.save("sam", "sam/reports")
        folder = profiles.profiles_dir()
        (folder / "bad.toml").write_text('[search]\nlocations = "Denver, Colorado"\ntarget_role_keywords = ["budget"]\n')
        (folder / "broken.toml").write_text("[search\n")
        code, err, ran = self.run_all("--all", "--no-deliver")
        self.assertEqual((code, ran), (2, ["alex", "sam"]))
        self.assertIn("Profile bad skipped: Config problems:\n  - search.locations: expected a list", err)
        self.assertIn("Profile broken skipped: Config problems:\n  - broken.toml: could not parse", err)
        self.assertIn("2 of 4 profiles did not finish cleanly: bad, broken", err)
        # The worst exit code wins: a failed search (1) does not hide a bad profile (2).
        code, err, _ = self.run_all("--all", "--no-deliver", result=(1, {"run_id": "x"}))
        self.assertEqual(code, 2)
        self.assertIn("4 of 4 profiles did not finish cleanly: alex, bad, broken, sam", err)

    def test_a_failed_run_says_why_on_stderr_without_exception_text(self):
        self.save("alex", "alex/reports")
        failure = {"stage": "search", "category": "api_http", "http_status": 401,
                   "detail": "The USAJOBS API answered HTTP 401 Unauthorized. Check USAJOBS_EMAIL and USAJOBS_API_KEY."}
        for argv in (("--profile", "alex"), ("--all",)):
            with self.subTest(argv=argv):
                code, err, _ = self.run_all(*argv, "--no-deliver",
                                            result=(1, {"run_id": "x", "search_failure": failure}))
                self.assertEqual(code, 1)
                self.assertIn(f"Run failed: {failure['detail']}", err)
                self.assertIn("To see the full error on screen, run: usajobs-monitor search --profile alex", err)

    def test_search_shows_the_reason_and_the_full_error_on_screen(self):
        from email.message import Message
        from urllib.error import HTTPError

        from usajobs_monitor import api

        def refused(settings, output):
            try:
                try:
                    raise HTTPError(api.USAJOBS_SEARCH_URL, 401, "Unauthorized", Message(), None)
                except HTTPError as exc:
                    raise RuntimeError("USAJOBS API returned HTTP 401: key k3y-2-hide for a@example.invalid") from exc
            except RuntimeError as exc:
                raise api.SearchFailed(1, 1) from exc
        self.save("alex", "alex/reports")
        with patch("usajobs_monitor.runner.run_search", refused), \
                patch.dict(os.environ, {"USAJOBS_EMAIL": "a@example.invalid", "USAJOBS_API_KEY": "k3y-2-hide"}):
            code, _, err = self.cli("search", "--profile", "alex")
        self.assertEqual(code, 1)
        self.assertIn("Search failed: The USAJOBS API answered HTTP 401 Unauthorized.", err)
        self.assertIn("SearchFailed: 1 of 1 searches failed", err)
        self.assertIn("RuntimeError: USAJOBS API returned HTTP 401: key <USAJOBS_API_KEY> for <USAJOBS_EMAIL>", err)
        self.assertNotIn("k3y-2-hide", err)

    def test_init_writes_into_the_profiles_folder(self):
        answers = iter(["", "Denver, Colorado", "", "", "", "budget analyst", "", "", ""])
        with patch("builtins.input", lambda prompt="": next(answers)):
            code, out, _ = self.cli("init", "--profile", "alex")
        self.assertEqual(code, 0, out)
        path = self.home / "profiles" / "alex.toml"
        settings = load_settings(path, require_credentials=False)
        self.assertEqual(settings.reports_dir, self.home / "profiles" / "alex" / "reports")
        code, _, err = self.cli("init", "--profile", "alex")
        self.assertEqual(code, 2)
        self.assertIn("--force", err)


class DecideTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.config = self.base / "usajobs-monitor.toml"
        self.config.write_text('[search]\nlocations = ["Denver, Colorado"]\ntarget_role_keywords = ["budget"]\n')
        (self.base / "reports").mkdir()
        (self.base / "reports" / "usajobs_job_history.json").write_text(json.dumps(
            {"jobs": {"812345600": {"title": "Budget Analyst", "agency": "Example Agency"}}}))
        self.decisions = self.base / "job_decisions.csv"
        # Offline: the decide list asks USAJOBS for each application's status, and marking a
        # job applied looks it up to save a copy (see test_announcements).
        for name, value in (("fetch_opening_status", {}), ("fetch_job", None)):
            patcher = patch.object(api, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*argv, "--config", str(self.config)])
        return code, out.getvalue(), err.getvalue()

    def test_mark_change_list_and_clear(self):
        code, out, err = self.cli("decide", "812345600", "not interested", "wrong", "series")
        self.assertEqual(code, 0, err)
        self.assertIn("Budget Analyst", out)
        decision = load_decisions(self.decisions)[0]["812345600"]
        self.assertEqual((decision["status"], decision["note"]), ("not_interested", "wrong series"))
        self.assertEqual((decision["title"], decision["agency"]), ("Budget Analyst", "Example Agency"))
        code, out, _ = self.cli("decide", "812345600", "applied")
        self.assertIn("was not_interested", out)
        code, out, _ = self.cli("decide")
        self.assertIn("812345600", out)
        self.assertIn("applied", out)
        self.cli("decide", "812345600", "clear")
        self.assertEqual(load_decisions(self.decisions)[0], {})

    def test_unknown_job_warns_and_bad_input_fails(self):
        code, _, err = self.cli("decide", "999999999", "watching")
        self.assertEqual(code, 0)
        self.assertIn("not in the last run", err)
        self.assertEqual(self.cli("decide", "abc", "applied")[0], 2)
        self.assertEqual(self.cli("decide", "999999999", "maybe")[0], 2)

    def test_existing_rows_and_columns_are_kept(self):
        self.decisions.write_text("control_number,status,note,my_column\n111,applied,first,keep me\n"
                                  "222,watching,,\n", encoding="utf-8")
        save_decision(self.decisions, "222", "not-interested", "later")
        with self.decisions.open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0], {"control_number": "111", "status": "applied", "note": "first", "my_column": "keep me",
                                   "title": "", "agency": "", "applied_on": "", "decided_on": ""})
        self.assertEqual(rows[1]["status"], "not_interested")
        self.assertEqual(rows[1]["note"], "later")

    def test_applied_date_survives_status_changes(self):
        save_decision(self.decisions, "111", "applied", "sent", "Budget Analyst", today=date(2026, 9, 1),
                      agency="Example Agency")
        save_decision(self.decisions, "111", "interview", "panel 10/3", today=date(2026, 9, 20))
        decision = load_decisions(self.decisions)[0]["111"]
        self.assertEqual(decision["status"], "interview")
        self.assertEqual(decision["applied_on"], "2026-09-01")
        self.assertEqual(decision["decided_on"], "2026-09-20")
        # Title and agency carry over when a later change can't look them up.
        self.assertEqual((decision["title"], decision["agency"]), ("Budget Analyst", "Example Agency"))
        save_decision(self.decisions, "111", "rejected", today=date(2026, 10, 1))
        decision = load_decisions(self.decisions)[0]["111"]
        self.assertEqual(decision["applied_on"], "2026-09-01")
        self.assertEqual(decision["note"], "panel 10/3")  # no new note keeps the old one

    def test_applied_date_for_older_files_and_backfill(self):
        # Written before applied_on existed: decided_on is the day it was marked applied.
        self.decisions.write_text("control_number,status,note,title,decided_on\n111,applied,,Analyst,2026-08-15\n"
                                  "222,applied,,,not a date\n", encoding="utf-8")
        decisions, warnings = load_decisions(self.decisions)
        self.assertEqual(warnings, [])
        self.assertEqual(decisions["111"]["applied_on"], "2026-08-15")
        self.assertEqual(decisions["222"]["applied_on"], "")
        save_decision(self.decisions, "111", "offer", today=date(2026, 10, 20))
        self.assertEqual(load_decisions(self.decisions)[0]["111"]["applied_on"], "2026-08-15")
        # Marking interview first leaves the application date unknown rather than guessing.
        save_decision(self.decisions, "333", "interview", today=date(2026, 10, 20))
        self.assertEqual(load_decisions(self.decisions)[0]["333"]["applied_on"], "")
        save_decision(self.decisions, "333", "interview", today=date(2026, 10, 20), applied_on=date(2026, 9, 2))
        self.assertEqual(load_decisions(self.decisions)[0]["333"]["applied_on"], "2026-09-02")

    def test_new_statuses_and_aliases(self):
        for alias, status in (("Interviewing", "interview"), ("offered", "offer"), ("not referred", "rejected"),
                              ("not-selected", "rejected"), ("withdrew", "withdrawn")):
            self.assertEqual(normalize_status(alias), status)
        code, out, err = self.cli("decide", "812345600", "rejected")
        self.assertEqual(code, 0, err)
        self.assertIn("hidden from the next run", out)
        code, _, err = self.cli("decide", "812345600", "applied", "--applied-on", "2026-10-02", "sent", "late")
        self.assertEqual(code, 0, err)
        decision = load_decisions(self.decisions)[0]["812345600"]
        self.assertEqual((decision["applied_on"], decision["note"]), ("2026-10-02", "sent late"))
        self.assertEqual(self.cli("decide", "812345600", "applied", "--applied-on", "10/2")[0], 2)

    def test_list_shows_days_waiting_and_stale_applications(self):
        self.decisions.write_text(
            "control_number,status,note,title,agency,applied_on,decided_on\n"
            "111,interview,panel,Budget Analyst,Example Agency,2026-08-01,2026-08-20\n"
            "222,applied,,Program Analyst,,2026-10-01,2026-10-01\n"
            "333,not_interested,wrong series,,,,2026-10-02\n"
            "444,rejected,,Auditor,,2026-07-01,2026-09-01\n", encoding="utf-8")
        lines = decision_lines(load_decisions(self.decisions)[0], date(2026, 10, 21))
        text = "\n".join(lines)
        self.assertEqual(lines[0], "1 applied, 1 interview, 1 rejected, 1 not interested")
        self.assertIn("Active applications:", text)
        self.assertLess(text.index("111"), text.index("222"))  # longest wait first
        self.assertIn("applied 2026-08-01 (81 days ago); last update 2026-08-20 (62 days ago); "
                      "NO UPDATE IN 62 DAYS; panel", text)
        self.assertIn("applied 2026-10-01 (20 days ago)", text)
        self.assertNotIn("NO UPDATE IN 20", text)
        self.assertLess(text.index("Other decisions:"), text.index("333"))
        self.assertIn("444", text.split("Other decisions:")[1])
        code, out, _ = self.cli("decide")
        self.assertEqual(code, 0)
        self.assertIn("Active applications:", out)

    def test_one_status_list_feeds_the_help_the_aliases_and_the_sets(self):
        from usajobs_monitor import tracking
        self.assertEqual(tracking.STATUS_HELP,
                         "applied, interview, offer, rejected, withdrawn, cancelled, watching, not_interested or clear")
        self.assertEqual(len(set(tracking.STATUS_ORDER)), len(tracking.STATUS_ORDER))
        for status in tracking.STATUS_ORDER:
            self.assertEqual(normalize_status(status), status)
        self.assertEqual(set(tracking.DECISION_ALIASES.values()), set(tracking.STATUS_ORDER) | {"clear"})
        self.assertLessEqual(tracking.HIDDEN_STATUSES | tracking.ACTIVE_STATUSES, set(tracking.STATUS_ORDER))

    def test_cancelled_status_keeps_the_application_and_hides_it(self):
        for alias in ("cancelled", "Canceled", "cancel", "posting cancelled"):
            self.assertEqual(normalize_status(alias), "cancelled")
        save_decision(self.decisions, "812345600", "applied", today=date(2026, 10, 24))
        code, out, err = self.cli("decide", "812345600", "cancelled", "agency", "cancelled", "11/4")
        self.assertEqual(code, 0, err)
        self.assertIn("as cancelled by agency (was applied)", out)
        self.assertIn("hidden from the next run", out)
        decision = load_decisions(self.decisions)[0]["812345600"]
        self.assertEqual((decision["status"], decision["applied_on"], decision["note"]),
                         ("cancelled", "2026-10-24", "agency cancelled 11/4"))
        lines = decision_lines(load_decisions(self.decisions)[0], date(2026, 11, 5))
        self.assertEqual(lines[0], "1 cancelled")
        self.assertNotIn("Active applications:", lines)
        self.assertIn("applied 2026-10-24; agency cancelled 11/4", lines[-1])

    def test_titles_are_saved_and_listed_with_a_plain_ampersand(self):
        (self.base / "reports" / "usajobs_job_history.json").write_text(json.dumps(
            {"jobs": {"812345600": {"title": "Management &amp; Program Analyst", "agency": "Budget &amp;amp; Finance"},
                      "812345700": {"title": "Budget &amp; Accounting Officer", "agency": ""}}}))
        code, out, err = self.cli("decide", "812345600", "watching")
        self.assertEqual(code, 0, err)
        self.assertIn("(Management & Program Analyst, Budget & Finance)", out)
        decision = load_decisions(self.decisions)[0]["812345600"]
        self.assertEqual((decision["title"], decision["agency"]), ("Management & Program Analyst", "Budget & Finance"))
        # Rows saved by hand or by an older version: decoded when read, and filled from history decoded.
        with self.decisions.open("a", encoding="utf-8") as f:
            f.write("812345800,not_interested,,Audit &amp; Review Lead,,,\n812345700,not_interested,,,,,\n")
        decisions = load_decisions(self.decisions)[0]
        self.assertEqual(decisions["812345800"]["title"], "Audit & Review Lead")
        code, out, _ = self.cli("decide")
        self.assertIn("Budget & Accounting Officer", out)
        self.assertNotIn("&amp;", out)

    def test_list_fills_missing_titles_from_history(self):
        self.decisions.write_text("control_number,status,note\n812345600,not_interested,\n", encoding="utf-8")
        code, out, _ = self.cli("decide")
        self.assertEqual(code, 0)
        self.assertIn("Budget Analyst, Example Agency", out)


if __name__ == "__main__":
    unittest.main()
