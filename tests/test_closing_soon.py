"""CLOSING SOON: the configurable window, jobs with an application in progress, urgency wording, and the digest's lead section."""

import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from usajobs_monitor import reports, runner, tracking
from usajobs_monitor.config import ConfigError, validate_config
from usajobs_monitor.digest import build_digest, chat_text
from usajobs_monitor.reasons import Code, Reason

from test_search_filters import SALARY, WATCH_CONFIG, result

MINIMAL = {"search": {"locations": ["Arlington, Virginia"], "target_role_keywords": ["budget analyst"]}}
FRIDAY = date(2026, 10, 16)


def view(results, days=None, decisions=None):
    config = {**WATCH_CONFIG, "report": {**WATCH_CONFIG["report"], "closing_soon_days": days}} if days else WATCH_CONFIG
    return tracking.build_view(results, config, None, decisions or {}, FRIDAY, "run")


class WindowTests(unittest.TestCase):
    def test_default_window_boundaries(self):
        jobs = [result(f"closes +{n}", [], number=n + 1, close=f"2026-10-{16 + n}") for n in (0, 1, 3, 4)]
        found = view(jobs)
        self.assertEqual(found.closing_days, {"1": 0, "2": 1, "4": 3})
        self.assertNotIn("CLOSING SOON", found.flags["5"])
        self.assertEqual(found.closing_soon_count(), 3)
        self.assertEqual(found.closing_soon_days, 3)

    def test_already_closed_missing_or_unparsable_dates_are_not_flagged(self):
        jobs = [result("closed", [], number=1, close="2026-10-15"), result("blank", [], number=2),
                result("garbage", [], number=3)]
        jobs[1].job["ApplicationCloseDate"] = ""
        jobs[2].job["ApplicationCloseDate"] = "next week"
        self.assertEqual(view(jobs).closing_days, {})

    def test_custom_window(self):
        jobs = [result("closes +4", [], number=1, close="2026-10-20"), result("closes +6", [], number=2, close="2026-10-22")]
        self.assertEqual(view(jobs, days=5).closing_days, {"1": 4})
        self.assertEqual(view(jobs, days=5).closing_soon_days, 5)

    def test_applied_jobs_are_not_flagged_but_watching_jobs_are(self):
        decisions = {"1": {"status": "applied", "note": ""}, "2": {"status": "watching", "note": ""}}
        jobs = [result("applied", [], number=1, close="2026-10-17"), result("watching", [], number=2, close="2026-10-17")]
        found = view(jobs, decisions=decisions)
        self.assertEqual(found.flags["1"], ["APPLIED"])
        self.assertEqual(found.flags["2"], ["CLOSING SOON", "WATCHING"])
        self.assertEqual(found.closing_soon_count(), 1)

    def test_interview_and_offer_jobs_are_not_flagged(self):
        decisions = {"1": {"status": "interview", "note": ""}, "2": {"status": "offer", "note": ""}}
        jobs = [result("interview", [], number=1, close="2026-10-17"), result("offer", [], number=2, close="2026-10-17")]
        found = view(jobs, decisions=decisions)
        self.assertEqual(found.flags["1"], ["INTERVIEW"])
        self.assertEqual(found.flags["2"], ["OFFER"])
        self.assertEqual(found.closing_soon_count(), 0)

    def test_soonest_first_across_lists_once_each(self):
        jobs = [result("match +3", [], number=1, close="2026-10-19", score=9),
                result("watch +0", [SALARY], number=2, close="2026-10-16"),
                result("match +1", [], number=3, close="2026-10-17", score=1)]
        found = view(jobs)
        self.assertEqual([(r.job["PositionTitle"], name) for r, name in found.closing_soon()],
                         [("watch +0", "watch"), ("match +1", "match"), ("match +3", "match")])

    def test_urgency_wording(self):
        self.assertEqual(tracking.closes_in_text(0, FRIDAY), "closes today")
        self.assertEqual(tracking.closes_in_text(1, date(2026, 10, 17)), "closes tomorrow")
        self.assertEqual(tracking.closes_in_text(3, date(2026, 10, 19)), "closes Mon Oct 19")


class ConfigTests(unittest.TestCase):
    def test_default_and_range(self):
        config, _ = validate_config(MINIMAL)
        self.assertEqual(config["report"]["closing_soon_days"], 3)
        config, _ = validate_config({**MINIMAL, "report": {"closing_soon_days": 14}})
        self.assertEqual(config["report"]["closing_soon_days"], 14)
        for bad in (0, 15, 2.5, "3", True):
            with self.assertRaises(ConfigError) as caught:
                validate_config({**MINIMAL, "report": {"closing_soon_days": bad}})
            self.assertTrue(any("report.closing_soon_days" in e for e in caught.exception.errors), bad)


class DigestTests(unittest.TestCase):
    def digest(self, found, **summary):
        base = {"jobs_reviewed": 10, "usajobs_searches": 2, "matches_after_final_filters": len(found.matches),
                "target_agency_matches": 0, "near_misses_reported": 0, "watch_list_label": "GS-15 watch list",
                "new_since_last_run": {"matches": 0}, "closing_soon_days": found.closing_soon_days,
                "closing_soon": found.closing_soon_count(), "closing_soon_jobs": runner.closing_soon_entries(found),
                "matches": []}
        manifest = {"status": "ok", "run_id": "run"}
        return build_digest(manifest, {**base, **summary}, datetime(2026, 10, 16, 17, tzinfo=timezone.utc), max_items=1)

    def test_closing_section_leads_and_ignores_max_items(self):
        jobs = [result(f"job {n}", [], number=n, close=f"2026-10-{16 + n}", score=10 - n) for n in (1, 2, 3)]
        found = view(jobs, decisions={"9": {"status": "applied", "note": ""}})
        digest = self.digest(found, matches=runner.closing_soon_entries(found))
        self.assertIn("3 closing soon", digest.subject)
        first = digest.sections[0]
        self.assertEqual(first.heading, "Closing soon (not yet applied)")
        self.assertEqual(len(first.items), 3)
        self.assertEqual(first.items[0].details[0].split(" · ")[:2], ["closes tomorrow (Oct 17)", "Match"])
        self.assertTrue(first.items[1].details[0].startswith("closes Sun Oct 18 · Match"))
        self.assertTrue(first.items[2].details[0].startswith("closes Mon Oct 19 · Match"))
        self.assertNotIn("CLOSING SOON", first.items[0].title)
        chat = chat_text(digest, limit=2000)
        self.assertIn("closing soon", chat.lower())
        # Chat lists each job once; email keeps the full entry in its own section too.
        self.assertEqual(chat.count("https://www.usajobs.gov/job/1"), 1)
        self.assertEqual(sum(i.url.endswith("/job/1") for s in digest.sections for i in s.items), 2)
        # A section left with nothing new to say is dropped from chat.
        only = self.digest(found, matches=runner.closing_soon_entries(found)[:1])
        self.assertNotIn("__Matches__", chat_text(only, limit=2000, heading="__{}__"))

    def test_no_closing_jobs_no_section(self):
        digest = self.digest(view([result("later", [], number=1)]))
        self.assertNotIn("closing soon", digest.subject)
        self.assertFalse(any(s.heading.startswith("Closing soon") for s in digest.sections))

    def test_old_summaries_still_build(self):
        manifest = {"status": "ok", "run_id": "run"}
        summary = {"jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 0,
                   "target_agency_matches": 0, "near_misses_reported": 0, "new_since_last_run": {"matches": 0},
                   "closing_soon": 2}
        digest = build_digest(manifest, summary, datetime(2026, 10, 16, 17, tzinfo=timezone.utc))
        self.assertTrue(any("Closing within 3 days: 2" in p for p in digest.paragraphs))



class SearchWindowTests(unittest.TestCase):
    """A posting older than search.date_posted_days leaves the search results while it is still open."""

    def run_on(self, day, results, history, decisions=None):
        return tracking.build_view(results, WATCH_CONFIG, history, decisions or {}, day, f"run-{day}")

    def test_thirty_day_posting_is_tracked_until_it_closes(self):
        # Posted Nov 1, open 30 days; the search asks for the last 14 days only.
        posting = result("thirty-day match", [], number=7, posted="2026-11-01", close="2026-11-30")
        first = self.run_on(date(2026, 11, 1), [posting], None)
        seen = self.run_on(date(2026, 11, 14), [posting], first.history)
        self.assertEqual([r.job["PositionTitle"] for r in seen.matches], ["thirty-day match"])
        # Day 15: past the search window, so missing from the results, but still open.
        aged = self.run_on(date(2026, 11, 15), [], seen.history)
        self.assertEqual(aged.dropped, [])
        self.assertEqual(aged.closing_soon_count(), 0)
        # Three days before it closes: a CLOSING SOON alert, from history.
        later = self.run_on(date(2026, 11, 20), [], aged.history)
        self.assertEqual(later.dropped, [])
        soon = self.run_on(date(2026, 11, 27), [], later.history)
        self.assertEqual(soon.dropped, [])
        self.assertEqual(soon.closing_soon_count(), 1)
        entries = runner.closing_soon_entries(soon)
        self.assertEqual([(e["control_number"], e["list"], e["days_left"]) for e in entries], [("7", "match", 3)])
        self.assertIs(entries[0]["older_than_search_window"], True)
        self.assertEqual(entries[0]["title"], "thirty-day match")
        # The day after it closes it is reported dropped, as closed.
        closed = self.run_on(date(2026, 12, 1), [], soon.history)
        self.assertEqual([(d["control_number"], d["reason"]) for d in closed.dropped], [("7", "closed")])
        self.assertEqual(closed.closing_soon_count(), 0)

    def test_history_records_the_posting_date(self):
        found = self.run_on(date(2026, 11, 14), [result("m", [], number=1, posted="2026-11-01")], None)
        self.assertEqual(found.history["jobs"]["1"]["posted_date"], "2026-11-01T00:00:00.0000")

    def test_posting_past_its_close_date_is_dropped_as_before(self):
        seen = self.run_on(date(2026, 11, 14), [result("m", [], number=1, posted="2026-10-20", close="2026-11-14")], None)
        gone = self.run_on(date(2026, 11, 15), [], seen.history)
        self.assertEqual([(d["control_number"], d["reason"]) for d in gone.dropped], [("1", "closed")])
        self.assertEqual(gone.closing_from_history, [])

    def test_posting_gone_inside_the_window_is_still_no_longer_listed(self):
        # Posted 4 days before it vanished: taken down early, not aged out.
        seen = self.run_on(date(2026, 11, 14), [result("m", [], number=1, posted="2026-11-10", close="2026-11-17")], None)
        gone = self.run_on(date(2026, 11, 15), [], seen.history)
        self.assertEqual([(d["control_number"], d["reason"]) for d in gone.dropped], [("1", "no longer listed")])
        self.assertEqual(gone.closing_soon_count(), 0)
        later = self.run_on(date(2026, 11, 16), [], gone.history)
        self.assertEqual((later.dropped, later.closing_soon_count()), ([], 0))

    def test_old_history_without_close_or_posting_dates(self):
        def entry(number, title, close):
            return {"first_seen": "2026-11-01", "last_seen": "2026-11-14", "last_seen_run": "old", "list": "match",
                    "title": title, "agency": "Agency", "close_date": close,
                    "url": f"https://www.usajobs.gov/job/{number}"}

        history = {"version": 1, "run_marker": "old", "updated": "2026-11-14",
                   "jobs": {"1": entry(1, "no close date", ""), "2": entry(2, "open, no posting date", "2026-11-17T23:59:59")}}
        found = self.run_on(date(2026, 11, 15), [], history)
        # No close date: reported dropped, as before. A future close date: still open.
        self.assertEqual([(d["control_number"], d["reason"]) for d in found.dropped], [("1", "no longer listed")])
        self.assertEqual([(e["control_number"], e["days_left"]) for e in found.closing_from_history], [("2", 2)])
        self.assertEqual(found.history["jobs"]["1"]["last_seen_run"], "old")
        self.assertEqual(found.history["jobs"]["2"]["last_seen_run"], "run-2026-11-15")
        # Let go 45 days after it was last seen, as before.
        self.assertNotIn("1", self.run_on(date(2026, 12, 30), [], found.history).history["jobs"])

    def test_open_posting_stays_in_history_past_the_usual_45_days(self):
        posting = result("long", [], number=1, posted="2026-10-01", close="2027-03-31")
        seen = self.run_on(date(2026, 10, 14), [posting], None)
        aged = self.run_on(date(2026, 10, 15), [], seen.history)
        winter = self.run_on(date(2026, 12, 30), [], aged.history)
        self.assertEqual(winter.dropped, [])
        self.assertIn("1", winter.history["jobs"])
        spring = self.run_on(date(2027, 3, 28), [], winter.history)
        self.assertEqual([e["control_number"] for e in spring.closing_from_history], ["1"])
        closed = self.run_on(date(2027, 4, 1), [], spring.history)
        self.assertEqual([(d["control_number"], d["reason"]) for d in closed.dropped], [("1", "closed")])
        self.assertNotIn("1", closed.history["jobs"])

    def test_which_postings_get_closing_soon_from_history(self):
        near = Reason(Code.SALARY, "posted upper salary $150,000 does not exceed $197,200")
        postings = [result("match", [], number=1), result("watch", [SALARY], number=2),
                    result("near miss", [near], number=3, low="13", high="13"),
                    result("watched near miss", [near], number=4, low="13", high="13"),
                    result("applied", [], number=5), result("interview", [], number=6), result("offer", [], number=7),
                    result("not interested", [], number=8), result("closes later", [], number=9, close="2026-11-25")]
        for r in postings:
            r.job["PublicationStartDate"] = "2026-11-01T00:00:00"
            if r.job["ApplicationCloseDate"].startswith("2026-12-31"):
                r.job["ApplicationCloseDate"] = "2026-11-17T23:59:59"
        decisions = {"4": {"status": "watching", "note": "ask about telework"}, "5": {"status": "applied", "note": ""},
                     "6": {"status": "interview", "note": ""}, "7": {"status": "offer", "note": ""},
                     "8": {"status": "not_interested", "note": ""}}
        seen = self.run_on(date(2026, 11, 14), postings, None, decisions)
        self.assertEqual(seen.closing_soon_count(), 4)
        found = self.run_on(date(2026, 11, 15), [], seen.history, decisions)
        self.assertEqual(found.dropped, [])
        self.assertEqual([(e["control_number"], e["list"], e["flags"]) for e in found.closing_from_history],
                         [("1", "match", ["CLOSING SOON"]), ("2", "watch", ["CLOSING SOON"]),
                          ("4", "near_miss", ["CLOSING SOON", "WATCHING"])])
        self.assertEqual(found.closing_from_history[2]["your_status"], "watching (ask about telework)")
        self.assertEqual(found.closing_soon_count(), 3)

    def test_incomplete_run_still_alerts_for_postings_past_the_window(self):
        seen = self.run_on(date(2026, 11, 14), [result("m", [], number=1, posted="2026-11-01", close="2026-11-17")], None)
        partial = tracking.build_view([], WATCH_CONFIG, seen.history, {}, date(2026, 11, 15), "run-2", ["'x' (y)"])
        self.assertEqual(partial.dropped, [])
        self.assertEqual([e["control_number"] for e in partial.closing_from_history], ["1"])

    def test_fit_level_from_history_is_kept_and_hide_fit_levels_applies(self):
        seen = self.run_on(date(2026, 11, 14),
                           [result("aged match", [], number=1, posted="2026-11-01", close="2026-11-27"),
                            result("aged watched", [], number=3, posted="2026-11-01", close="2026-11-27")], None)
        seen.history["jobs"]["1"]["fit_level"] = "unlikely"  # as run_search records it after fit notes
        seen.history["jobs"]["3"]["fit_level"] = "unlikely"
        decisions = {"3": {"status": "watching", "note": ""}}
        listed = result("listed match", [], number=2, close="2026-11-27", posted="2026-11-20")
        found = self.run_on(date(2026, 11, 25), [listed], seen.history, decisions)
        self.assertEqual(found.history["jobs"]["1"]["fit_level"], "unlikely")  # carried while it is open
        entries = runner.closing_soon_entries(found)
        self.assertEqual([(e["control_number"], e.get("ai_level", "")) for e in entries],
                         [("2", ""), ("1", "Unlikely"), ("3", "Unlikely")])
        summary = {"jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 1,
                   "target_agency_matches": 0, "near_misses_reported": 0, "new_since_last_run": {"matches": 1},
                   "closing_soon_days": 3, "closing_soon": found.closing_soon_count(), "closing_soon_jobs": entries,
                   "matches": []}
        digest = build_digest({"status": "ok", "run_id": "run"}, summary,
                              datetime(2026, 11, 25, 17, tzinfo=timezone.utc), hide_fit_levels=["unlikely"])
        section = next(s for s in digest.sections if s.heading.startswith("Closing soon"))
        # The one you marked watching always shows; the other is counted, and the subject counts all three.
        self.assertEqual([i.title.split(" [")[0] for i in section.items], ["listed match", "aged watched"])
        self.assertIn("1 unlikely fit not shown (see the reports).", section.lines)
        self.assertIn("3 closing soon", digest.subject)

    def test_digest_and_reports_show_postings_past_the_window(self):
        listed = result("listed match", [], number=2, close="2026-11-27", posted="2026-11-20")
        seen = self.run_on(date(2026, 11, 14),
                           [result("aged match", [], number=1, posted="2026-11-01", close="2026-11-27")], None)
        found = self.run_on(date(2026, 11, 25), [listed], seen.history)
        entries = runner.closing_soon_entries(found)
        self.assertEqual([e["control_number"] for e in entries], ["2", "1"])  # listed first on the same day
        summary = {"jobs_reviewed": 1, "usajobs_searches": 1, "matches_after_final_filters": 1,
                   "target_agency_matches": 0, "near_misses_reported": 0, "new_since_last_run": {"matches": 1},
                   "closing_soon_days": 3, "closing_soon": found.closing_soon_count(), "closing_soon_jobs": entries,
                   "dropped_since_last_run": found.dropped, "matches": []}
        digest = build_digest({"status": "ok", "run_id": "run"}, summary,
                              datetime(2026, 11, 25, 17, tzinfo=timezone.utc))
        self.assertIn("2 closing soon", digest.subject)
        self.assertTrue(any("Closing within 3 days: 2. Dropped since last run: 0." in p for p in digest.paragraphs))
        aged = digest.sections[0].items[1]
        self.assertEqual(aged.title, "aged match")
        self.assertEqual(aged.details, ["closes Fri Nov 27 · Match · Agency · older than the search window"])
        self.assertEqual(aged.url, "https://www.usajobs.gov/job/1")
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "digest.html"
            reports.write_html(page, [listed], WATCH_CONFIG, 1, found, "job_decisions.csv")
            text = page.read_text()
            self.assertIn("Closing soon, older than the search window", text)
            self.assertIn("aged match (Agency): closes Fri Nov 27; match", text)
            self.assertIn('href="https://www.usajobs.gov/job/1"', text)
            from docx import Document
            word = Path(folder) / "briefing.docx"
            reports.write_word(word, [listed], WATCH_CONFIG, [], 1, found, "job_decisions.csv")
            paragraphs = [p.text for p in Document(str(word)).paragraphs]
            self.assertIn("Closing within 3 days: 2", "\n".join(paragraphs))
            self.assertIn("aged match (Agency): closes Fri Nov 27; match. https://www.usajobs.gov/job/1", paragraphs)


if __name__ == "__main__":
    unittest.main()
