"""Twins and re-posts: one job under several control numbers, recognized from fixtures, offline."""

import copy
import csv
import io
import json
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from usajobs_monitor import api, delivery, digest, reposts, runner, tracking
from usajobs_monitor.config import ConfigError, load_settings
from usajobs_monitor.reports import CSV_NAME, EXCEL_NAME, HTML_NAME, WORD_NAME
from usajobs_monitor.review import review_job

from support import validated

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "same_job_postings.json").read_text())
TWIN_A, TWIN_B, OTHER_GRADE, OTHER_PLACE, OTHER_OFFICE, REPOST = (
    "812345601", "812345602", "812345603", "812345604", "812345605", "812345606")
EARLIER = "812300007"
EARLIER_RUN_DAY = date(2026, 9, 29)
TODAY = date(2026, 11, 10)
CONFIG = validated({"search": {"locations": ["Denver, Colorado"],
                               "target_role_keywords": ["budget analyst", "financial analyst"]},
                    "eligibility": {"presets": ["competitive-fed"]}})
HIDING = validated({**{key: CONFIG[key] for key in ("search", "eligibility")},
                    "filters": {"hide_reposts_of_not_interested": True}})


def jobs(name):
    """The fixture's search page ``name`` as the run sees it: one record per posting."""
    return [api.descriptor(item) for item in api.api_items(copy.deepcopy(FIXTURE[name]))]


def results(name, config=CONFIG):
    return [review_job(job, config) for job in jobs(name)]


def by_number(items):
    return {r.job["PositionURI"].rsplit("/", 1)[1]: r for r in items}


def view(name="this_run", *, history=None, decisions=None, config=CONFIG, today=TODAY, marker="run-2", found=None):
    return tracking.build_view(found if found is not None else results(name, config), config, history,
                               decisions or {}, today, marker)


def earlier_history(decisions=None):
    """History written by a run that saw the earlier Financial Analyst posting while it was open."""
    return view("earlier_run", decisions=decisions, today=EARLIER_RUN_DAY, marker="run-1").history


class FingerprintTests(unittest.TestCase):
    def test_facts_come_from_the_api_fields(self):
        job = jobs("this_run")[0]
        self.assertEqual(reposts.posting_facts(job), {
            "announcement": "EX-27-1001-DE", "organization_code": "EX00/EX01", "series": ["0560"],
            "grade": "GS 12-13", "locations": ["Denver, Colorado"], "posted_date": "2026-11-02T00:00:00.0000"})

    def test_grade_range_and_locations_are_compared_as_text(self):
        job = {"JobGrade": [{"Code": "nh"}], "UserArea": {"Details": {"LowGrade": "04", "HighGrade": "04"}},
               "PositionLocation": [{"CityName": "Boise", "CountrySubDivisionCode": "Idaho"},
                                    {"LocationName": "Boise, Idaho"}, {"LocationName": "Anywhere in the U.S."}]}
        self.assertEqual(reposts.grade_range(job), "NH 4")
        self.assertEqual(reposts.location_names(job), ["Anywhere in the U.S.", "Boise, Idaho"])
        self.assertEqual(reposts.location_names({"PositionLocationDisplay": "Multiple Locations"}),
                         ["Multiple Locations"])

    def test_title_ignores_case_spacing_and_punctuation_only(self):
        self.assertEqual(reposts.title_key("FINANCIAL  ANALYST."), reposts.title_key("Financial Analyst"))
        self.assertEqual(reposts.title_key("Budget &amp; Program Analyst"), "budget program analyst")
        self.assertNotEqual(reposts.title_key("Supervisory Budget Analyst"), reposts.title_key("Budget Analyst"))

    def test_history_from_before_these_facts_has_no_fingerprint(self):
        entry = FIXTURE["history_from_0_4_5"]["jobs"][EARLIER]
        self.assertIsNone(reposts.fingerprint(entry))
        self.assertIsNone(reposts.fingerprint({"title": "Budget Analyst", "series": "0560", "grade": "GS 12"}))

    def test_agency_name_stands_in_for_a_missing_organization_code(self):
        entry = {"title": "Budget Analyst", "agency": "Example Agency", "series": ["0560"], "grade": "GS 12-13"}
        self.assertEqual(reposts.fingerprint(entry)[0], "name: example agency")
        self.assertNotEqual(reposts.fingerprint(entry), reposts.fingerprint({**entry, "organization_code": "EX00"}))


class TwinTests(unittest.TestCase):
    def test_twins_name_each_other_and_near_twins_are_left_alone(self):
        found = view()
        texts = {number: found.same_job_text(r) for number, r in by_number(found.matches).items()}
        self.assertEqual(texts, {TWIN_A: "also posted as #812345602", TWIN_B: "also posted as #812345601",
                                 OTHER_GRADE: "", OTHER_PLACE: "", OTHER_OFFICE: "", REPOST: ""})
        self.assertEqual(found.same_job[TWIN_A], [reposts.Link("twin", TWIN_B)])

    def test_your_decision_on_the_twin_is_named(self):
        found = view(decisions={TWIN_A: {"status": "applied", "note": "", "applied_on": "2026-11-03"}})
        listed = by_number(found.matches)
        self.assertEqual(found.same_job_text(listed[TWIN_B]), "also posted as #812345601 (you marked it applied)")
        self.assertEqual(found.flag_text(listed[TWIN_A], same_job=True), "APPLIED; also posted as #812345602")
        self.assertEqual(found.flag_text(listed[TWIN_A]), "APPLIED")
        self.assertEqual(found.your_status(listed[TWIN_B]), "")

    def test_history_keeps_what_recognizes_a_posting(self):
        entry = view().history["jobs"][TWIN_B]
        self.assertEqual((entry["announcement"], entry["organization_code"], entry["series"], entry["grade"],
                          entry["locations"], entry["posted_date"]),
                         ("EX-27-1001-MP", "EX00/EX01", ["0560"], "GS 12-13", ["Denver, Colorado"],
                          "2026-11-02T00:00:00.0000"))
        self.assertEqual(entry["title"], "Budget Analyst")

    def test_a_twin_from_history_still_open_is_a_twin(self):
        first = view()
        # The next run no longer returns twin B (it aged out of the search window), but it is still open.
        later = view(history=first.history, found=[r for r in results("this_run") if TWIN_B not in r.job["PositionURI"]],
                     today=date(2026, 11, 20), marker="run-3")
        self.assertEqual(later.same_job_text(by_number(later.matches)[TWIN_A]), "also posted as #812345602")
        # The posting date both features read is one history key, so twin B is also not reported dropped
        # (it is older than search.date_posted_days and still open) and stays in the history.
        self.assertEqual(later.dropped, [])
        self.assertEqual(later.history["jobs"][TWIN_B]["posted_date"], "2026-11-02T00:00:00.0000")


class RepostTests(unittest.TestCase):
    def test_repost_names_the_earlier_posting_and_your_decision(self):
        decisions = {EARLIER: {"status": "not_interested", "note": ""}}
        found = view(history=earlier_history(decisions), decisions=decisions)
        repost = by_number(found.matches)[REPOST]
        self.assertEqual(found.same_job_text(repost), "re-posted (earlier #812300007, you marked it not interested)")
        self.assertEqual(found.same_job[REPOST], [reposts.Link("repost", EARLIER)])
        # Off by default: the re-post is still listed, and new under its own control number.
        self.assertEqual(found.flags[REPOST], ["NEW"])
        self.assertEqual(found.hidden_reposts, [])

    def test_repost_without_a_decision(self):
        found = view(history=earlier_history())
        self.assertEqual(found.same_job_text(by_number(found.matches)[REPOST]), "re-posted (earlier #812300007)")

    def test_repost_must_open_within_the_window(self):
        earlier = {"title": "Financial Analyst", "organization_code": "EX00/EX01", "series": ["0501"],
                   "grade": "GS 13", "locations": ["Denver, Colorado"], "close_date": "2026-09-30T23:59:59"}
        for posted, expected in (("2027-03-29", [reposts.Link("repost", "1")]), ("2027-03-30", []),
                                 ("2026-09-15", [reposts.Link("twin", "1")])):
            with self.subTest(posted=posted):
                links = reposts.find_links({"2": {**earlier, "close_date": "2099-01-01", "posted_date": posted}},
                                           {"1": earlier}, date(2027, 4, 1))
                self.assertEqual(links.get("2", []), expected)
        no_close = {key: value for key, value in earlier.items() if key != "close_date"}
        self.assertEqual(reposts.find_links({"2": {**earlier, "posted_date": "2026-11-02"}}, {"1": no_close},
                                            TODAY), {})

    def test_history_written_before_this_version_still_works(self):
        old = copy.deepcopy(FIXTURE["history_from_0_4_5"])
        found = view(history=old)
        self.assertEqual(found.same_job_text(by_number(found.matches)[REPOST]), "")
        self.assertEqual(found.same_job_text(by_number(found.matches)[TWIN_A]), "also posted as #812345602")
        self.assertEqual(found.history["jobs"][EARLIER], old["jobs"][EARLIER])
        self.assertEqual(found.history["jobs"][REPOST]["grade"], "GS 13")
        self.assertEqual(found.history[reposts.EARLIER_POSTINGS], {})
        self.assertFalse(found.baseline)


class EarlierPostingsTests(unittest.TestCase):
    def test_a_posting_is_remembered_after_it_leaves_the_history(self):
        decisions = {EARLIER: {"status": "not_interested", "note": ""}}
        first = earlier_history(decisions)
        others = [r for r in results("this_run") if REPOST not in r.job["PositionURI"]]
        # 52 days after it was last seen: out of the history's job list, kept as an earlier posting.
        second = view(history=first, decisions=decisions, found=others, today=date(2026, 11, 20), marker="run-2")
        self.assertNotIn(EARLIER, second.history["jobs"])
        remembered = second.history[reposts.EARLIER_POSTINGS][EARLIER]
        self.assertEqual((remembered["title"], remembered["list"], remembered["grade"], remembered["announcement"]),
                         ("FINANCIAL ANALYST", "hidden", "GS 13", "EX-26-0907-DE"))
        self.assertNotIn("url", remembered)
        # Re-posted 148 days after it closed: still recognized.
        repost = results("this_run")[-1]
        repost.job["PublicationStartDate"] = "2027-02-25T00:00:00.0000"
        third = view(history=second.history, decisions=decisions, found=[*others, repost], today=date(2027, 3, 1),
                     marker="run-3")
        self.assertEqual(third.same_job_text(repost), "re-posted (earlier #812300007, you marked it not interested)")
        self.assertIn(EARLIER, third.history[reposts.EARLIER_POSTINGS])
        # 181 days after it closed, it is forgotten.
        fourth = view(history=third.history, decisions=decisions, found=others, today=date(2027, 3, 30),
                      marker="run-4")
        self.assertNotIn(EARLIER, fourth.history[reposts.EARLIER_POSTINGS])

    def test_only_listed_hidden_or_decided_postings_are_remembered(self):
        facts = {"title": "Budget Analyst", "organization_code": "EX00", "series": ["0560"], "grade": "GS 12",
                 "close_date": "2026-10-01", "last_seen": "2026-09-20"}
        history = {"jobs": {"1": {**facts, "list": "excluded"}, "2": {**facts, "list": "excluded"},
                            "3": {**facts, "list": "near_miss"}, "4": {**facts, "list": "match"},
                            "5": {"title": "Budget Analyst", "list": "match", "close_date": "2026-10-01"}},
                   reposts.EARLIER_POSTINGS: {"6": {**facts, "list": "watch"}, "7": "not an entry"}}
        kept = reposts.earlier_postings(history, {"4": {}}, {"2": {"status": "rejected"}}, TODAY)
        self.assertEqual(sorted(kept), ["2", "3", "6"])


class HideRepostsTests(unittest.TestCase):
    NOT_INTERESTED = {TWIN_A: {"status": "not_interested", "note": ""}}

    def test_off_by_default(self):
        self.assertIs(CONFIG["filters"]["hide_reposts_of_not_interested"], False)
        found = view(decisions=self.NOT_INTERESTED)
        self.assertEqual([job["PositionTitle"] for job in (r.job for r in found.hidden)], ["Budget Analyst"])
        twin = by_number(found.matches)[TWIN_B]
        self.assertEqual(found.same_job_text(twin), "also posted as #812345601 (you marked it not interested)")

    def test_twin_of_a_not_interested_posting_is_hidden_and_counted_apart(self):
        found = view(decisions=self.NOT_INTERESTED, config=HIDING)
        self.assertEqual(list(by_number(found.hidden)), [TWIN_A])
        self.assertEqual(list(by_number(found.hidden_reposts)), [TWIN_B])
        self.assertEqual(sorted(by_number(found.matches)), [OTHER_GRADE, OTHER_PLACE, OTHER_OFFICE, REPOST])
        self.assertEqual(found.history["jobs"][TWIN_B]["list"], "hidden")
        self.assertEqual(found.list_of(found.hidden_reposts[0]), "hidden")

    def test_repost_of_a_not_interested_posting_is_hidden(self):
        decisions = {EARLIER: {"status": "not_interested", "note": ""}}
        found = view(history=earlier_history(decisions), decisions=decisions, config=HIDING)
        self.assertEqual(list(by_number(found.hidden_reposts)), [REPOST])
        self.assertEqual(found.hidden, [])

    def test_rejected_is_not_carried_over(self):
        decisions = {EARLIER: {"status": "rejected", "note": "", "applied_on": "2026-09-10"}}
        found = view(history=earlier_history(decisions), decisions=decisions, config=HIDING)
        self.assertEqual(found.hidden_reposts, [])
        self.assertEqual(found.same_job_text(by_number(found.matches)[REPOST]),
                         "re-posted (earlier #812300007, you marked it rejected)")

    def test_your_own_decision_or_a_followed_posting_keeps_it_listed(self):
        link = [reposts.Link("twin", "1"), reposts.Link("repost", "2")]
        cases = [({"1": "not_interested"}, True), ({"1": "not_interested", "2": "rejected"}, True),
                 ({"1": "not_interested", "2": "applied"}, False), ({"1": "not_interested", "2": "watching"}, False),
                 ({"1": "not_interested", "3": "watching"}, False), ({"1": "rejected"}, False), ({}, False)]
        for statuses, hidden in cases:
            with self.subTest(statuses=statuses):
                decisions = {number: {"status": status, "note": ""} for number, status in statuses.items()}
                self.assertIs(tracking.hidden_as_repost("3", link, decisions), hidden)
        found = view(decisions={**self.NOT_INTERESTED, TWIN_B: {"status": "watching", "note": ""}}, config=HIDING)
        self.assertEqual(found.hidden_reposts, [])
        self.assertIn(TWIN_B, by_number(found.matches))

    def test_setting_is_validated(self):
        with self.assertRaises(ConfigError) as caught:
            validated({"filters": {"hide_reposts_of_not_interested": "yes"}})
        self.assertIn("filters.hide_reposts_of_not_interested: expected true or false", str(caught.exception))


PROFILE = """
version = 1
[search]
locations = ["Denver, Colorado"]
target_role_keywords = ["budget analyst", "financial analyst"]
[filters]
hide_reposts_of_not_interested = {hide}
[eligibility]
presets = ["competitive-fed"]
[report]
formats = ["docx", "xlsx", "html", "csv"]
[delivery.email]
smtp_host = "smtp.example.com"
username = "me@example.invalid"
to_addresses = ["me@example.invalid"]
"""


class OutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        patch.object(api, "search_all_jobs", return_value=(jobs("this_run"), 1, [])).start()
        self.addCleanup(patch.stopall)

    def run_once(self, hide=False, decisions=""):
        path = self.base / "profile.toml"
        path.write_text(PROFILE.format(hide=str(hide).lower()))
        if decisions:
            (self.base / "job_decisions.csv").write_text("control_number,status,note\n" + decisions)
        settings = load_settings(path, {"USAJOBS_EMAIL": "me@example.invalid", "USAJOBS_API_KEY": "k"})
        code, outcome = runner.run(settings, lambda run_dir: delivery.deliver(run_dir, settings, dry_run=True))
        self.assertEqual(code, 0, outcome)
        folder = Path(outcome["run_directory"])
        return folder, json.loads((folder / runner.SUMMARY).read_text())

    @staticmethod
    def office_text(path):
        with zipfile.ZipFile(path) as archive:
            return "".join(archive.read(n).decode("utf-8") for n in archive.namelist() if n.endswith(".xml"))

    def test_same_job_note_reaches_every_output(self):
        folder, summary = self.run_once()
        notes = {entry["control_number"]: entry["same_job"] for entry in summary["matches"]}
        self.assertEqual((notes[TWIN_A], notes[TWIN_B], notes[OTHER_GRADE]),
                         ("also posted as #812345602", "also posted as #812345601", ""))
        self.assertEqual(summary["hidden_reposts_of_not_interested"], 0)
        self.assertIn("Same job: also posted as #812345602", self.office_text(folder / WORD_NAME))
        self.assertIn("also posted as #812345602", self.office_text(folder / EXCEL_NAME))
        self.assertIn("<b>Same job:</b> also posted as #812345602", (folder / HTML_NAME).read_text())
        rows = {row["Control Number"]: row for row in
                csv.DictReader(io.StringIO((folder / CSV_NAME).read_text(encoding="utf-8-sig")))}
        self.assertEqual(rows[TWIN_B]["Flags"], "also posted as #812345601")
        self.assertEqual(rows[OTHER_PLACE]["Flags"], "")
        eml = next(folder.rglob("email.eml"))
        body = BytesParser(policy=policy.default).parsebytes(eml.read_bytes()).get_body(
            preferencelist=("plain",)).get_content()
        self.assertIn("Same job: also posted as #812345601", body)
        finished = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
        chat = digest.chat_text(digest.build_digest({"status": "ok", "run_id": "r"}, summary, finished), limit=3500)
        self.assertIn("Same job: also posted as #812345602", chat)

    def test_hidden_twin_is_counted_on_its_own_line(self):
        self.run_once()  # a first run, so the second isn't a baseline
        folder, summary = self.run_once(hide=True, decisions=f"{TWIN_A},not_interested,\n")
        self.assertEqual((summary["hidden_not_interested"], summary["hidden_reposts_of_not_interested"]), (1, 1))
        self.assertNotIn(TWIN_B, [entry["control_number"] for entry in summary["matches"]])
        label = reposts.HIDDEN_REPOSTS_LABEL
        self.assertIn(f"{label}: 1", self.office_text(folder / WORD_NAME))
        self.assertIn(label, self.office_text(folder / EXCEL_NAME))
        page = (folder / HTML_NAME).read_text()
        self.assertIn(f"Hidden by your decisions: 1. {label}: 1.", page)
        self.assertIn("Twins and re-posts of a job you marked not interested", page)
        rows = {row["Control Number"]: row for row in
                csv.DictReader(io.StringIO((folder / CSV_NAME).read_text(encoding="utf-8-sig")))}
        self.assertEqual((rows[TWIN_B]["List"], rows[TWIN_B]["Flags"]),
                         ("Hidden", "also posted as #812345601 (you marked it not interested)"))
        self.assertEqual(rows[TWIN_A]["List"], "Hidden")


if __name__ == "__main__":
    unittest.main()
