"""Regenerate the README's sample report from made-up postings.

Runs the real pipeline offline against the sample profile, with invented
agencies and control numbers, so nothing personal or real goes into the repo.
It runs twice, so the saved report is a follow-up run with NEW and CLOSING SOON
badges rather than a first (baseline) run. AI fit notes are on, but their
answers are canned below (no model is called and no resume is sent), and the
decisions file holds one invented application, so the picture also shows the
"AI fit" lines and the "Your applications" section:

    python scripts/make_sample_report.py
    # then, to refresh the picture (needs Chrome or Chromium), capture the top
    # of the page down to just above "Active filters" (about 2420 px):
    chromium --headless --hide-scrollbars --window-size=900,2420 \
        --screenshot=docs/sample/digest.png docs/sample/usajobs_digest.html
"""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from usajobs_monitor import api, fit, runner
from usajobs_monitor.config import load_settings
from usajobs_monitor.reports import HTML_NAME

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "sample"


def posting(number: int, title: str, agency: str, *, upper: int, plan: str = "GS", grade: str = "15",
            paths: tuple[str, ...] = ("public",), series: str = "0501", closes: str = "2099-01-30") -> dict:
    return {
        "PositionID": f"SAMPLE-{number}", "PositionURI": f"https://www.usajobs.gov/job/{number:09d}",
        "PositionTitle": title, "OrganizationName": agency, "DepartmentName": agency,
        "PositionLocationDisplay": "Washington, District of Columbia",
        "PositionRemuneration": [{"MinimumRange": str(upper - 40000), "MaximumRange": str(upper),
                                  "RateIntervalCode": "PA"}],
        "JobGrade": [{"Code": plan}], "JobCategory": [{"Code": series, "Name": "Sample series"}],
        "PositionOfferingType": [{"Code": "15317", "Name": "Permanent"}],
        "ApplicationCloseDate": f"{closes}T23:59:59",
        "UserArea": {"Details": {"HiringPath": list(paths), "LowGrade": grade, "HighGrade": grade,
                                 "PromotionPotential": grade, "TeleworkEligible": number % 2 == 1,
                                 "RemoteIndicator": False, "SecurityClearance": "Not Required", "TravelCode": "1",
                                 "Relocation": "False", "TotalOpenings": "1", "DrugTestRequired": "False",
                                 "AnnouncementClosingType": "01"}},
    }


JOBS = [
    posting(101, "Supervisory Budget Analyst", "Example Regulatory Commission", upper=221000, plan="SK", grade="16"),
    posting(102, "Financial Management Analyst", "Department of Example", upper=210500, plan="CT", grade="15",
            paths=("special-authorities",)),
    posting(103, "Budget Analyst", "Example Bureau of Statistics", upper=197200),
    posting(104, "Program Analyst (Term)", "Department of Example", upper=205000),
    posting(105, "Registered Nurse", "Example Health Service", upper=205000, series="0610"),
]
# Posted after the first run, so the second run flags it NEW; it closes in two days.
LATER = [posting(106, "Budget Officer", "Example Science Foundation", upper=203500,
                 closes=(date.today() + timedelta(days=2)).isoformat())]


def requirement(text: str, status: str) -> dict:
    return {"requirement": text, "status": status, "evidence": ""}


# Canned fit notes by posting title, shaped like a provider's answer.
FIT_NOTES = {
    "Supervisory Budget Analyst": {
        "fit": "strong", "summary": "Resume shows budget formulation and team leadership at the grade below.",
        "requirements": [requirement("Specialized experience at the next lower grade", "met"),
                         requirement("Supervising analysts", "met")]},
    "Financial Management Analyst": {
        "fit": "possible", "summary": "Strong financial analysis; audit-readiness work is not described.",
        "requirements": [requirement("Financial statement analysis", "met"),
                         requirement("Audit readiness and internal controls", "unclear")],
        "gaps": ["Audit readiness and internal controls"]},
    "Budget Officer": {
        "fit": "stretch", "summary": "Good budget background; no agency-wide budget office leadership shown.",
        "requirements": [requirement("Budget execution", "met"),
                         requirement("Directing an agency budget office", "missing")],
        "gaps": ["Directing an agency budget office"]},
    "Budget Analyst": {
        "fit": "strong", "summary": "Close match to current budget execution duties.",
        "requirements": [requirement("Budget execution", "met"), requirement("Appropriations law", "met")]},
}


class SampleProvider:
    """Answers with the canned note for the posting in the prompt."""

    def complete(self, system: str, prompt: str) -> str:
        title = next(title for title in FIT_NOTES if f"Title: {title}\n" in prompt)
        return json.dumps(FIT_NOTES[title])


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        profile = Path(folder) / "usajobs-monitor.toml"
        text = (ROOT / "profiles" / "financial-management-dc.toml").read_text(encoding="utf-8")
        text += ('\n[ai]\nprovider = "anthropic"\nresume = "resume.md"\nsend_resume = true\n'
                 "fit_notes = true\nrank = true\n")
        profile.write_text(text, encoding="utf-8")
        (Path(folder) / "resume.md").write_text("Sample resume. Never sent: the answers are canned.\n",
                                                encoding="utf-8")
        applied = (date.today() - timedelta(days=23)).isoformat()
        (Path(folder) / "job_decisions.csv").write_text(
            "control_number,status,note,title,agency,applied_on,decided_on\n"
            f"000000090,applied,sent the long-form resume,Senior Budget Analyst,Example Housing Agency,"
            f"{applied},{applied}\n", encoding="utf-8")
        settings = load_settings(profile, {"USAJOBS_EMAIL": "sample@example.invalid", "USAJOBS_API_KEY": "sample"})
        settings.config["report"]["formats"] = ["html"]
        settings.config["report"]["title"] = "Sample report (made-up postings)"
        # Offline: don't look the invented application up on USAJOBS.
        settings.config["report"]["application_status"] = False
        settings.config["report"]["save_announcements"] = False
        settings.config["eligibility"]["interchange_agency"] = "Example Agency"
        for jobs in (JOBS[:3] + JOBS[4:], JOBS + LATER):
            with mock.patch.object(api, "search_all_jobs", return_value=(jobs, 1, [])), \
                    mock.patch.object(fit, "make_provider", return_value=SampleProvider()):
                code, outcome = runner.run(settings)
            if code != 0:
                raise SystemExit(f"sample run failed: {outcome}")
        OUT.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(settings.reports_dir / HTML_NAME, OUT / HTML_NAME)
    print(f"wrote {OUT / HTML_NAME}")


if __name__ == "__main__":
    main()
