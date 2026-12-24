"""Word briefing, Excel tracker, HTML digest, CSV export and the ``usajobs_last_run.json`` summary."""

from __future__ import annotations

import csv
import html
import io
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .jobs import (
    TRAVEL_LEVELS,
    agency_display,
    annual_pay_range,
    as_text,
    close_date,
    day_of,
    detail_cells,
    details_display,
    grade_display,
    job_id,
    job_url,
    location_display,
    occupational_series_display,
    open_date,
    pay_plan_display,
    posting_details,
    posting_tags,
    promotion_potential_display,
    salary_display,
    salary_upper,
)
from .config import current_salary, target_label
from .presets import preset_labels
from .reasons import code_of
from .reposts import HIDDEN_REPOSTS_LABEL
from .review import (OWN_AGENCY_FLAG, SENIOR_EXECUTIVE_PAY_PLANS, ReviewResult, applicant_label,
                     target_agency_hit)
from .tracking import (FIT_LABELS, STALE_DAYS, RunView, application_text, baseline_text, closes_in_text,
                       incomplete_text, near_miss_reason_text, status_label, watch_list_label)

WORD_NAME = "usajobs_briefing.docx"
EXCEL_NAME = "usajobs_tracker.xlsx"
HTML_NAME = "usajobs_digest.html"
CSV_NAME = "usajobs_jobs.csv"
ICS_NAME = "usajobs_calendar.ics"  # written by ics.py
SUMMARY_NAME = "usajobs_last_run.json"
FORMAT_FILES = {"docx": WORD_NAME, "xlsx": EXCEL_NAME, "html": HTML_NAME, "csv": CSV_NAME, "ics": ICS_NAME}
REPORT_LABELS = {WORD_NAME: "Word briefing", EXCEL_NAME: "Excel tracker", HTML_NAME: "HTML digest",
                 CSV_NAME: "CSV export", ICS_NAME: "iCalendar file"}
QUALIFICATION_CHARS = 2000


def format_timestamp(moment: datetime) -> str:
    """'Refreshed October 7, 2026 at 9:05 AM' without platform-specific strftime flags."""
    hour = moment.hour % 12 or 12
    meridiem = "AM" if moment.hour < 12 else "PM"
    return f"Refreshed {moment:%B} {moment.day}, {moment.year} at {hour}:{moment:%M} {meridiem}"


def resume_note(resumes: list[Path], rated: int = 0) -> str:
    """How many postings the AI compared with your resume, or "" when it compared none."""
    if not rated:
        return ""
    return (f"Resumes: the AI compared your resume{'s' if len(resumes) > 1 else ''} with {rated} posting{'s' if rated != 1 else ''}; "
            "see AI fit on each job and the fit notes.")


def source_credit(day: date) -> str:
    """The credit OPM's USAJOBS API terms encourage: USAJOBS as the source, the day the data was
    retrieved, and that this tool isn't endorsed by OPM. Each listed job links to its announcement."""
    return (f"Source: USAJOBS (usajobs.gov), retrieved {day:%B} {day.day}, {day.year}. "
            "Not affiliated with or endorsed by OPM or USAJOBS.")


def resume_pdfs(folder: Path | None) -> list[Path]:
    if folder is None or not folder.is_dir():
        return []
    pdfs = [path for path in folder.rglob("*") if path.is_file() and path.suffix.lower() == ".pdf"]
    return sorted(pdfs, key=lambda p: str(p).casefold())


def _money(value: Any) -> str:
    return f"${float(value or 0):,.0f}"


def pay_raise(job: dict[str, Any], current_pay: float | None) -> tuple[int, float] | None:
    """The raise at the posting's top pay over ``current_pay``: whole dollars, and a share of
    your pay (0.096 is 9.6%). Negative when the posting pays less. None when either is unknown."""
    upper = salary_upper(job)
    if not current_pay or upper is None:
        return None
    return round(upper - current_pay), round((upper - current_pay) / current_pay, 4)


def raise_text(job: dict[str, Any], current_pay: float | None) -> str:
    """'+$12,500 (+9.6%)', or "" when there is nothing to compare."""
    found = pay_raise(job, current_pay)
    if found is None:
        return ""
    dollars, share = found
    sign = "-" if dollars < 0 else "+"
    return f"{sign}${abs(dollars):,} ({sign}{abs(share):.1%})"


def _series_list(codes: list[str]) -> str:
    return ", ".join(codes)


def active_filters_text(config: dict[str, Any], decisions_name: str) -> list[str]:
    """Describe the filters actually in effect, one line per rule."""
    filters = config["filters"]
    search = config["search"]
    eligibility = config.get("eligibility") or {}
    lines = []

    salary = float(filters.get("salary_upper_must_exceed") or 0)
    line = (f"Compensation: posted upper salary must exceed {_money(salary)}." if salary
            else "Compensation: no minimum posted salary.")
    if filters.get("min_gs_grade"):
        line += f" GS-scale postings must also reach grade {filters['min_gs_grade']}."
    target = target_label(config)
    if target:
        line += f" Pay floors are set from your target, {target}."
    watch = watch_list_label(config)
    if watch != "Watch list":
        line += f" Postings that fail only this rule are shown on the {watch}."
    own_agency = filters.get("current_agency") or {}
    if own_agency.get("min_grade"):
        name = config["profile"].get("current_agency")
        line += (f" At your agency{f' ({name})' if name else ''}, GS and GG postings from grade "
                 f"{own_agency['min_grade']} up are on it whatever they pay")
        series = own_agency.get("job_series")
        if series:
            line += (f", and job series {_series_list(series[:-1])} and {series[-1]} also count as relevant"
                     if len(series) > 1
                     else f", and job series {series[0]} also counts as relevant")
        line += "."
    lines.append(line)

    routes = ["open to the public"]
    if config["profile"]["current_agency_terms"]:
        routes.append("internal to your current agency")
    if eligibility.get("service") == "excepted":
        routes.append("excepted-service employees")
    if eligibility.get("has_competitive_status"):
        routes.append("competitive status")
    if eligibility.get("interchange_agency"):
        routes.append(f"OPM interchange via {eligibility['interchange_agency']}, to verify "
                      "when a posting doesn't invite it")
    extra = eligibility.get("additional_hiring_paths") or []
    if extra:
        routes.append("additional hiring paths: " + ", ".join(extra))
    lines.append(f"Eligibility: a supported route for the {applicant_label(config)} is required ("
                 + "; ".join(routes) + "). Other special eligibilities are not assumed; "
                 "appointment-specific conditions still require verification.")
    if preset_labels(config):
        lines[-1] += " Applicant type: " + "; ".join(preset_labels(config)) + "."

    lines.append("Appointment type: temporary, term, NTE, detail, and other non-permanent appointment types "
                 "(USAJOBS appointment-type code, or the job title) are excluded.")

    plans = sorted(SENIOR_EXECUTIVE_PAY_PLANS) if filters["exclude_senior_executive"] else []
    plans += sorted({str(p).upper() for p in filters.get("excluded_pay_plans", [])} - set(plans))
    if plans:
        line = f"Pay plans excluded: {', '.join(plans)}."
        if filters["exclude_senior_executive"]:
            line += (" Titles naming senior executive roles are also excluded when the posting is not on a "
                     "numbered grade scale; a graded posting such as a GS-15 deputy director is screened as usual.")
        lines.append(line)

    excluded = filters.get("excluded_job_series") or []
    if excluded:
        lines.append(f"Occupational series: postings listed only under {_series_list(excluded)} are dropped; "
                     "a posting that also lists another series is kept.")

    agencies = [" ".join(name.split()) for name in filters.get("excluded_agencies") or [] if name.strip()]
    if agencies:
        lines.append(f"Agencies excluded: {', '.join(agencies)}. A posting is dropped when its department or hiring "
                     "agency has one of these names, ignoring case and punctuation.")

    signals = []
    if search.get("role_title_terms"):
        signals.append("a title term")
    if search.get("target_job_series"):
        signals.append(f"a target job series ({_series_list(search['target_job_series'])})")
    signals.append("a target keyword")
    line = "Relevance: a target role signal (" + ", ".join(signals) + ") is required"
    if search.get("target_agencies"):
        line += "; a target agency raises the ranking but is not enough on its own"
    line += "."
    if filters.get("mismatch_terms") or filters.get("mismatch_job_series"):
        line += " Obvious occupational mismatches are excluded by job title and job series, not announcement boilerplate."
    lines.append(line)

    details = posting_detail_filters_text(filters)
    if details:
        lines.append(details)

    near_floor = float(filters.get("near_miss_upper_salary_must_exceed") or 0)
    line = "Near misses: postings excluded only for salary, eligibility route, or appointment type"
    if near_floor:
        line += f" whose upper pay exceeds {_money(near_floor)}"
    if filters.get("near_miss_min_gs_grade"):
        line += f" (GS-scale postings must reach grade {filters['near_miss_min_gs_grade']})"
    line += (". Hard-no failures (mismatches, executive roles, excluded series"
             + (", excluded agencies" if agencies else "") + ", other agencies' internal postings, "
             "no role signal" + (", the posting-detail rules above" if details else "") + ") are never listed.")
    lines.append(line)

    lines.append(f"Your decisions: postings marked not interested, rejected, withdrawn or cancelled in {decisions_name} "
                 "are hidden; applied, interview, offer and watching postings are flagged.")
    if filters.get("hide_reposts_of_not_interested"):
        lines[-1] += (" Twins and re-posts of a job you marked not interested (the same organization, series, "
                      "grade range and title, and a shared location) are hidden too.")
    ai = config.get("ai") or {}
    if ai.get("rank") and ai.get("fit_notes") and ai.get("send_resume") is True:
        lines.append("AI ranking: within each list, postings the AI rated a stronger fit come first, "
                     "then unrated ones, then stretches and unlikely fits. Nothing is hidden, and the AI judges only "
                     "the minimum qualifications, not the assessment questionnaire.")
    return lines


def posting_detail_filters_text(filters: dict[str, Any]) -> str:
    """The telework, remote, clearance, travel and supervisory rules in effect, as one line, or ""."""
    rules = []
    if filters.get("require_remote"):
        rules.append("remote jobs only")
    elif filters.get("require_telework"):
        rules.append("telework eligible or remote jobs only")
    clearances = [term.strip() for term in filters.get("exclude_clearances") or [] if term.strip()]
    if clearances:
        rules.append("security clearances excluded: " + ", ".join(clearances))
    if filters.get("max_travel") in TRAVEL_LEVELS:
        rules.append(f"travel at most {filters['max_travel'].lower()}")
    if filters.get("supervisory") == "only":
        rules.append("supervisory positions only")
    elif filters.get("supervisory") == "exclude":
        rules.append("supervisory positions excluded")
    if not rules:
        return ""
    return ("Posting details: " + "; ".join(rules) + ". A detail the posting doesn't give never excludes it; "
            "supervisory status comes from the title (\"Supervisory ...\") when USAJOBS doesn't say.")


def add_job_paragraph(doc: Any, result: ReviewResult, view: RunView, *, reason: str = "", show_score: bool = False,
                      current_pay: float | None = None) -> None:
    job = result.job
    p = doc.add_paragraph()
    p.add_run(str(job.get("PositionTitle", "Untitled"))).bold = True
    flags = view.flag_text(result)
    if flags:
        p.add_run(f"  [{flags}]").bold = True
    if show_score:
        p.add_run(f"\nScore: {result.score}")
    p.add_run(f"\nAgency: {agency_display(job)}")
    p.add_run(f"\nPay plan: {pay_plan_display(job)}")
    p.add_run(f"\nGrade: {grade_display(job)}")
    p.add_run(f"\nPromotion potential / full performance level: {promotion_potential_display(job)}")
    p.add_run(f"\nOccupational series: {occupational_series_display(job)}")
    p.add_run(f"\nLocation: {location_display(job) or 'Not listed'}")
    p.add_run(f"\nSalary: {salary_display(job) or 'Not listed'}")
    if pay_change := raise_text(job, current_pay):
        p.add_run(f"\nRaise at max pay: {pay_change}")
    p.add_run(f"\nClose date: {job.get('ApplicationCloseDate', 'Not listed')}")
    p.add_run(f"\nDetails: {details_display(job)}")
    if view.your_status(result):
        p.add_run(f"\nYour status: {view.your_status(result)}")
    if view.same_job_text(result):
        p.add_run(f"\nSame job: {view.same_job_text(result)}")
    if view.fit_text(result):
        summary = view.fit_summaries.get(job_id(job), "")
        p.add_run(f"\nAI fit: {view.fit_text(result)}" + (f". {summary}" if summary else ""))
        if view.fit_gap_text(result):
            p.add_run(f"\nAI gaps: {view.fit_gap_text(result)}")
    if reason:
        p.add_run(f"\nWhy excluded: {reason}")
    p.add_run(f"\nUSAJOBS: {job_url(job)} (control number {job_id(job)})")
    if result.eligibility_basis:
        p.add_run(f"\nEligibility basis: {result.eligibility_basis}")


APPLICATIONS_NOTE = "Applications in progress from your decisions file, longest wait first."
CLOSING_HISTORY_NOTE = ("Posted more than search.date_posted_days days ago, so this run's search no longer returns "
                        "them. They are still open until the close date an earlier run saw.")
WAS_LISTED = {"match": "match", "watch": "watch list", "near_miss": "near miss"}


def closing_history_text(entry: dict[str, Any]) -> str:
    """"closes Fri Nov 27; match" for a CLOSING SOON posting older than the search window,
    with your status when you marked it watching."""
    closes = date.fromisoformat(entry["close_date"].partition("T")[0])
    parts = [closes_in_text(entry["days_left"], closes), WAS_LISTED.get(entry["list"], ""), entry["your_status"]]
    return "; ".join(part for part in parts if part)


def add_application_paragraph(doc: Any, app: dict[str, Any]) -> None:
    flags, facts = application_text(app)
    p = doc.add_paragraph()
    p.add_run(app["title"]).bold = True
    if flags:
        p.add_run(f"  [{', '.join(flags)}]").bold = True
    p.add_run("\n" + " · ".join(facts))
    if app["note"]:
        p.add_run(f"\nYour note: {app['note']}")
    p.add_run(f"\nUSAJOBS: {app['url']} (control number {app['control_number']})")


def write_word(path: Path, results: list[ReviewResult], config: dict[str, Any], resumes: list[Path], calls: int,
               view: RunView, decisions_name: str, now: datetime | None = None) -> None:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt

    now = now or datetime.now()
    watch_label = watch_list_label(config)
    current_pay = current_salary(config)
    target_agencies = [r for r in view.matches if target_agency_hit(r.job, config["search"].get("target_agencies", []))]
    doc = Document()
    section = doc.sections[0]
    section.top_margin = Inches(0.7)
    section.bottom_margin = Inches(0.7)
    section.left_margin = Inches(0.75)
    section.right_margin = Inches(0.75)
    doc.styles["Normal"].font.name = "Aptos"
    doc.styles["Normal"].font.size = Pt(10)

    title = doc.add_heading(config["report"]["title"], level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle = doc.add_paragraph(format_timestamp(now))
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc.add_heading("Summary", level=1)
    summary = doc.add_paragraph()
    summary.add_run(f"Jobs reviewed: {len(results)}").bold = True
    summary.add_run(f"\nUSAJOBS API searches run: {calls}")
    summary.add_run(f"\nMatches after final filters: {len(view.matches)}")
    summary.add_run(f"\nTarget-agency matches: {len(target_agencies)}")
    summary.add_run(f"\n{watch_label}: {len(view.watch)}")
    if view.baseline:
        summary.add_run(f"\nNew since last run: baseline run; {baseline_text(view.history_state)}")
    else:
        summary.add_run(f"\nNew since last run: {view.new_count(view.matches)} matches, "
                        f"{view.new_count(view.watch)} watch list, {view.new_count(view.near)} near misses")
    summary.add_run(f"\nClosing within {view.closing_soon_days} days: {view.closing_soon_count()}")
    summary.add_run(f"\nDropped since last run: {len(view.dropped)}")
    if view.failed_searches:
        summary.add_run(f"\n{incomplete_text(view.failed_searches)}").bold = True
    if view.hidden:
        summary.add_run(f"\nHidden by your decisions: {len(view.hidden)}")
    if view.hidden_reposts:
        summary.add_run(f"\n{HIDDEN_REPOSTS_LABEL}: {len(view.hidden_reposts)}")
    if note := resume_note(resumes, len(view.fits)):
        summary.add_run(f"\n{note}")

    if not view.matches:
        doc.add_paragraph(
            "No jobs remained after applying the final filters. The tracker still records reviewed, excluded, "
            "watch-list, and near-miss postings for transparency."
        )
    else:
        doc.add_heading("Top Matches", level=1)
        for result in view.matches[:10]:
            add_job_paragraph(doc, result, view, current_pay=current_pay)

    if watch_label != "Watch list" or view.watch:
        doc.add_heading(watch_label[:1].upper() + watch_label[1:].replace("watch list", "Watch List"), level=1)
        doc.add_paragraph(
            "Relevant postings at the watch-list pay plans and grades that passed every check except the salary rule. "
            "They are not matches; they are listed so strong openings at those grades are not missed."
        )
        if not view.watch:
            doc.add_paragraph("No postings qualified for the watch list in this run.")
        for result in view.watch:
            add_job_paragraph(doc, result, view, show_score=True, current_pay=current_pay)

    doc.add_heading("Near Misses", level=1)
    doc.add_paragraph(
        "Close calls excluded only for salary, eligibility route, or appointment type. Final filters are unchanged."
    )
    if not view.near:
        doc.add_paragraph("No near-miss postings met the reporting threshold.")
    for result in view.near:
        add_job_paragraph(doc, result, view, reason=near_miss_reason_text(result), show_score=True,
                          current_pay=current_pay)

    if view.closing_from_history:
        doc.add_heading("Closing Soon, Older Than the Search Window", level=1)
        doc.add_paragraph(CLOSING_HISTORY_NOTE)
        for entry in view.closing_from_history:
            doc.add_paragraph(f"{entry['title']} ({entry['agency']}): {closing_history_text(entry)}. {entry['url']}")

    if view.dropped:
        doc.add_heading("Dropped Since Last Run", level=1)
        for entry in view.dropped:
            label = {"match": "match", "watch": "watch list", "near_miss": "near miss"}.get(entry["list"], entry["list"])
            doc.add_paragraph(f"{entry['title']} ({entry['agency']}): was a {label}; {entry['reason']}. {entry['url']}")

    if view.active_applications():
        doc.add_heading("Your Applications", level=1)
        doc.add_paragraph(APPLICATIONS_NOTE)
        for app in view.active_applications():
            add_application_paragraph(doc, app)

    doc.add_heading("Active Filters", level=1)
    doc.add_paragraph("\n".join(active_filters_text(config, decisions_name)))
    doc.add_paragraph().add_run(source_credit(now.date())).italic = True

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


# Posting details (jobs.detail_cells) go after every other column, the annual pay and date
# columns included, so those keep their places: last on the Excel job sheets and in the CSV.
DETAIL_COLUMNS = [("Telework", 11), ("Remote", 10), ("Security Clearance", 22), ("Travel", 18),
                  ("Relocation Paid", 12), ("Supervisory", 12), ("Openings", 10), ("Drug Test", 10),
                  ("Closing Type", 22)]
EXCEL_HEADERS = [
    "Status", "Score", "Title", "Agency", "Department", "Pay Plan", "Grade",
    "Promotion Potential / Full Performance Level", "Occupational Series", "Location", "Salary",
    "Close Date", "USAJOBS URL", "Exclusion Reasons", "Eligibility Basis", "Flags", "Your Status", "Control Number",
    "AI Fit", "AI Gaps",
]
EXCEL_WIDTHS = [12, 8, 38, 32, 26, 16, 14, 38, 28, 30, 24, 16, 48, 52, 70, 22, 24, 16, 14, 50]
# Numbers and dates on the job sheets, so they sort and filter as numbers and dates.
PAY_COLUMNS = [("Min Annual Pay", 14), ("Max Annual Pay", 14)]
RAISE_COLUMNS = [("Raise at Max Pay", 14), ("Raise at Max Pay (%)", 12)]
NUMBER_FORMATS = {"Min Annual Pay": '"$"#,##0', "Max Annual Pay": '"$"#,##0',
                  "Raise at Max Pay": '+"$"#,##0;-"$"#,##0;"$"0', "Raise at Max Pay (%)": "+0.0%;-0.0%;0.0%",
                  "Open Date": "yyyy-mm-dd", "Close Date": "yyyy-mm-dd"}
# The CSV keeps its first columns as they were and adds these at the end.
CSV_EXTRA_HEADERS = ["Min Annual Pay", "Max Annual Pay", "Open Date", "Close Date (ISO)"]
# Spreadsheet apps read a cell that starts with one of these as a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def excel_row(status: str, result: ReviewResult, view: RunView, reasons: str) -> list[Any]:
    job = result.job
    return [
        status, result.score, job.get("PositionTitle", ""), job.get("OrganizationName", ""),
        job.get("DepartmentName", ""), pay_plan_display(job), grade_display(job),
        promotion_potential_display(job), occupational_series_display(job), location_display(job),
        salary_display(job), job.get("ApplicationCloseDate", ""), job_url(job), reasons,
        result.eligibility_basis, view.flag_text(result, same_job=True), view.your_status(result), job_id(job),
        view.fit_text(result), view.fit_gap_text(result),
    ]


def tracker_columns(current_pay: float | None) -> tuple[list[str], list[int]]:
    """Headers and widths of the Excel job sheets: ``EXCEL_HEADERS`` with annual pay (and the
    raise over your current pay, when set) after Salary, the open date before the close date,
    and the posting details (``DETAIL_COLUMNS``) at the end."""
    at = EXCEL_HEADERS.index("Salary") + 1
    extra = PAY_COLUMNS + (RAISE_COLUMNS if current_pay else []) + [("Open Date", 12)]
    return ([*EXCEL_HEADERS[:at], *(name for name, _ in extra), *EXCEL_HEADERS[at:],
             *(name for name, _ in DETAIL_COLUMNS)],
            [*EXCEL_WIDTHS[:at], *(width for _, width in extra), *EXCEL_WIDTHS[at:],
             *(width for _, width in DETAIL_COLUMNS)])


def tracker_row(status: str, result: ReviewResult, view: RunView, reasons: str,
                current_pay: float | None = None) -> list[Any]:
    """``excel_row`` laid out as ``tracker_columns``, with pay as numbers and dates as dates.
    A close date that isn't a date stays as posted."""
    job = result.job
    row = excel_row(status, result, view, reasons)
    closes = EXCEL_HEADERS.index("Close Date")
    row[closes] = close_date(job) or row[closes]
    extra: list[Any] = list(annual_pay_range(job))
    if current_pay:
        extra += pay_raise(job, current_pay) or (None, None)
    at = EXCEL_HEADERS.index("Salary") + 1
    return [*row[:at], *extra, open_date(job), *row[at:], *detail_cells(job)]


def _keep_text(ws: Any) -> None:
    """Store every string on the sheet as text, never as a formula.

    openpyxl writes a string that starts with "=" as a live formula, and Excel turns a text cell
    that starts with + - or @ into one when it is edited. Such cells are stored as plain strings
    with Excel's quote prefix (what typing a leading apostrophe does), so they show exactly as
    written and stay text."""
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"  # not "f" (formula) or "e" (an error code such as "#N/A")
                if cell.value.startswith(FORMULA_PREFIXES):
                    cell.quotePrefix = True


def add_sheet(wb: Any, title: str, color: str, rows: list[list[Any]], headers: list[str] = EXCEL_HEADERS,
              widths: list[int] = EXCEL_WIDTHS, first: bool = False) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws = wb.active if first else wb.create_sheet(title)
    ws.title = title
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=color)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for row in rows:
        ws.append(row)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    for index, header in enumerate(headers, start=1):
        if header in NUMBER_FORMATS:
            for (cell,) in ws.iter_rows(min_row=2, min_col=index, max_col=index):
                cell.number_format = NUMBER_FORMATS[header]
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    _keep_text(ws)


APPLICATION_HEADERS = ["Status", "Title", "Agency", "Applied On", "Days Since Applied", "Last Update",
                       "Days Since Update", f"No Update In {STALE_DAYS} Days", "In This Run", "Status On USAJOBS",
                       "Note", "USAJOBS URL", "Control Number"]
APPLICATION_WIDTHS = [20, 38, 32, 14, 12, 14, 12, 14, 16, 26, 40, 48, 16]


def application_row(app: dict[str, Any]) -> list[Any]:
    usajobs = app.get("usajobs_status") or {}
    return [status_label(app["status"]), app["title"], app["agency"], app["applied_on"], app["days_since_applied"],
            app["last_update"], app["days_since_update"], "Yes" if app["stale"] else "",
            LIST_LABELS.get(app["list"], "Not in results"), usajobs.get("status", ""), app["note"], app["url"],
            app["control_number"]]


def write_excel(path: Path, results: list[ReviewResult], config: dict[str, Any], resumes: list[Path], calls: int,
                view: RunView, decisions_path: Path, now: datetime | None = None) -> None:
    from openpyxl import Workbook

    now = now or datetime.now()
    wb = Workbook()
    current_pay = current_salary(config)
    headers, widths = tracker_columns(current_pay)

    def status(r: ReviewResult) -> str:
        # Near misses have their own sheet; on the Tracker sheet they stay with the excluded postings.
        label = list_status(r, view)
        return "Excluded" if label == "Near Miss" else label

    def row(label: str, r: ReviewResult, reasons: str) -> list[Any]:
        return tracker_row(label, r, view, reasons, current_pay)

    order = {"Match": 0, "Watch": 1, "Excluded": 2, "Hidden": 3}
    tracker = sorted(results, key=lambda r: (order[status(r)], -r.score, str(r.job.get("PositionTitle", ""))))
    add_sheet(wb, "Tracker", "1F4E78", [row(status(r), r, "; ".join(r.reasons)) for r in tracker], headers, widths,
              first=True)
    add_sheet(wb, "Watch List", "C55A11", [row("Watch", r, "; ".join(r.reasons)) for r in view.watch], headers, widths)
    add_sheet(wb, "Near Misses", "8064A2", [row("Near Miss", r, near_miss_reason_text(r)) for r in view.near],
              headers, widths)
    add_sheet(wb, "Dropped", "7F7F7F",
              [[e["title"], e["agency"], e["list"], day_of(e["close_date"]) or e["close_date"], e["reason"], e["url"],
                e["control_number"]] for e in view.dropped],
              headers=["Title", "Agency", "Was On", "Close Date", "Reason", "USAJOBS URL", "Control Number"],
              widths=[38, 32, 14, 16, 18, 48, 16])
    if view.applications:
        # Every application, in progress and ended, so the tracker keeps the whole record.
        add_sheet(wb, "Applications", "2E7D32", [application_row(app) for app in view.applications],
                  headers=APPLICATION_HEADERS, widths=APPLICATION_WIDTHS)

    summary = wb.create_sheet("Summary")
    note = resume_note(resumes, len(view.fits))
    summary_rows = [
        ("Report", config["report"]["title"]),
        ("Refreshed", now.isoformat(timespec="seconds")),
        ("Jobs reviewed", len(results)),
        ("USAJOBS API searches run", calls),
        ("Matches after final filters", len(view.matches)),
        (watch_list_label(config), len(view.watch)),
        ("Near misses reported", len(view.near)),
        ("New since last run", f"baseline run; {baseline_text(view.history_state)}" if view.baseline else
         f"{view.new_count(view.matches)} matches, {view.new_count(view.watch)} watch list, {view.new_count(view.near)} near misses"),
        ("Dropped since last run", len(view.dropped)),
        *([("Incomplete run", incomplete_text(view.failed_searches))] if view.failed_searches else []),
        ("Hidden by your decisions", len(view.hidden)),
        *([(HIDDEN_REPOSTS_LABEL, len(view.hidden_reposts))] if view.hidden_reposts else []),
        *([("Applications in progress", len(view.active_applications()))] if view.applications else []),
        *([("Resumes", note)] if note else []),
        ("Salary rule", f"Upper salary must exceed {_money(config['filters'].get('salary_upper_must_exceed'))}"),
        *([("Pay target", target_label(config))] if target_label(config) else []),
        ("Your decisions file", str(decisions_path)),
    ]
    for fact in summary_rows:
        summary.append(fact)
    _keep_text(summary)
    summary.column_dimensions["A"].width = 34
    summary.column_dimensions["B"].width = 90

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def first_sentence(note: str, limit: int = 300) -> str:
    """The opening sentence of an AI fit note, for short messages such as email."""
    return shorten(re.split(r"(?<=[.!?])(?<!\b[A-Z]\.)\s", " ".join(note.split()), maxsplit=1)[0], limit)


def shorten(value: str, limit: int) -> str:
    """``value`` cut at a word boundary to at most ``limit`` characters, with an ellipsis."""
    value = " ".join(value.split())
    if len(value) <= limit:
        return value
    return value[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def summary_entry(result: ReviewResult, view: RunView, *, with_reasons: bool = False) -> dict[str, Any]:
    job = result.job
    pay_min, pay_max = annual_pay_range(job)
    entry = {
        "title": job.get("PositionTitle", ""),
        "agency": job.get("OrganizationName", ""),
        "location": location_display(job),
        "url": job_url(job),
        "control_number": job_id(job),
        "score": result.score,
        "salary": salary_display(job),
        "pay_min": pay_min,
        "pay_max": pay_max,
        "pay_plan": pay_plan_display(job),
        "grade": grade_display(job),
        "promotion_potential": promotion_potential_display(job),
        "close_date": job.get("ApplicationCloseDate", ""),
        "eligibility_basis": result.eligibility_basis,
        "flags": view.flags.get(job_id(job), []),
        "your_status": view.your_status(result),
        "same_job": view.same_job_text(result),
        "ai_fit": view.fit_text(result),
        "ai_gaps": view.fit_gap_text(result),
        "ai_level": FIT_LABELS.get(view.fits.get(job_id(job), ""), ""),
        "ai_note": first_sentence(view.fit_summaries.get(job_id(job), "")),
        "ai_gap": shorten(view.fit_main_gaps.get(job_id(job), ""), 200),
        "qualification_summary": re.sub(r"\s+", " ", as_text(job.get("QualificationSummary"))).strip()[:QUALIFICATION_CHARS],
        "posting_details": posting_details(job).record(),
        "tags": posting_tags(job),
    }
    if with_reasons:
        entry["exclusion_reasons"] = [str(r) for r in result.reasons]
        entry["exclusion_codes"] = [code.value if (code := code_of(r)) else "" for r in result.reasons]
    return entry


def report_files(config: dict[str, Any]) -> list[str]:
    """File names for ``report.formats``, in a fixed order."""
    formats = config["report"]["formats"]
    return [name for fmt, name in FORMAT_FILES.items() if fmt in formats]


LIST_LABELS = {"match": "Match", "watch": "Watch", "near_miss": "Near Miss", "excluded": "Excluded", "hidden": "Hidden"}


def list_status(result: ReviewResult, view: RunView) -> str:
    """Match, Watch, Near Miss, Excluded or Hidden: the list a posting landed on."""
    return LIST_LABELS[view.list_of(result)]


def _csv_cell(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def csv_extra(job: dict[str, Any]) -> list[Any]:
    """The ``CSV_EXTRA_HEADERS`` values: annual pay in whole dollars, and dates as YYYY-MM-DD."""
    days = [open_date(job), close_date(job)]
    return [*annual_pay_range(job), *(day.isoformat() if day else "" for day in days)]


def write_csv(path: Path, results: list[ReviewResult], view: RunView) -> None:
    """Every reviewed posting, one row each, with the list it landed on."""
    order = {"Match": 0, "Watch": 1, "Near Miss": 2, "Excluded": 3, "Hidden": 4}
    rows = sorted(((list_status(r, view), r) for r in results),
                  key=lambda pair: (order[pair[0]], -pair[1].score, str(pair[1].job.get("PositionTitle", ""))))
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    # The original columns first, then annual pay and ISO dates, then the posting details.
    writer.writerow(["List", *EXCEL_HEADERS[1:], *CSV_EXTRA_HEADERS, *(name for name, _ in DETAIL_COLUMNS)])
    for status, result in rows:
        reasons = near_miss_reason_text(result) if status == "Near Miss" else "; ".join(map(str, result.reasons))
        values = [*excel_row(status, result, view, reasons), *csv_extra(result.job), *detail_cells(result.job)]
        writer.writerow([_csv_cell(v) for v in values])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(out.getvalue(), encoding="utf-8-sig")


HTML_STYLE = {
    "body": "margin:0;padding:24px 16px;background:#f4f5f7;font-family:-apple-system,'Segoe UI',Roboto,Helvetica,"
            "Arial,sans-serif;color:#1f2328;font-size:15px;line-height:1.45",
    "wrap": "max-width:760px;margin:0 auto",
    "card": "background:#ffffff;border:1px solid #d8dee4;border-radius:8px;padding:14px 16px;margin:0 0 12px",
    "h1": "font-size:22px;margin:0 0 4px",
    "h2": "font-size:17px;margin:24px 0 8px;padding-bottom:4px;border-bottom:2px solid #1f4e78",
    "muted": "color:#59636e;font-size:13px;margin:0",
    "title": "font-size:16px;font-weight:600;margin:0 0 6px",
    "flag": "display:inline-block;background:#fff1c2;color:#7a4a00;border-radius:4px;padding:0 6px;"
            "font-size:12px;font-weight:600;margin-left:6px",
    "fact": "margin:2px 0;font-size:14px",
    "link": "color:#0b5cad",
    "stat": "display:inline-block;margin:0 18px 6px 0",
}


def _safe_link(url: str) -> str:
    return url if re.match(r"https://[A-Za-z0-9.-]+/", url or "") else ""


def _html_job(result: ReviewResult, view: RunView, reason: str = "", current_pay: float | None = None) -> str:
    job = result.job
    esc = html.escape
    flags = "".join(f'<span style="{HTML_STYLE["flag"]}">{esc(flag)}</span>'
                    for flag in view.flags.get(job_id(job), []))
    pay_change = raise_text(job, current_pay)
    facts = [
        ("Agency", agency_display(job)),
        ("Grade", f"{pay_plan_display(job)} {grade_display(job)}".strip()),
        ("Promotion potential", promotion_potential_display(job)),
        ("Series", occupational_series_display(job)),
        ("Location", location_display(job) or "Not listed"),
        ("Salary", salary_display(job) or "Not listed"),
        *([("Raise at max pay", pay_change)] if pay_change else []),
        ("Closes", str(job.get("ApplicationCloseDate", "") or "Not listed").partition("T")[0]),
        ("Details", details_display(job)),
    ]
    if view.your_status(result):
        facts.append(("Your status", view.your_status(result)))
    if view.same_job_text(result):
        facts.append(("Same job", view.same_job_text(result)))
    if view.fit_text(result):
        summary = view.fit_summaries.get(job_id(job), "")
        facts.append(("AI fit", view.fit_text(result) + (f". {summary}" if summary else "")))
        if view.fit_gap_text(result):
            facts.append(("AI gaps", view.fit_gap_text(result)))
    if reason:
        facts.append(("Why excluded", reason))
    if result.eligibility_basis:
        facts.append(("Eligibility", result.eligibility_basis))
    parts = [f'<div style="{HTML_STYLE["card"]}"><p style="{HTML_STYLE["title"]}">'
             f'{esc(str(job.get("PositionTitle", "Untitled")))}{flags}</p>']
    parts += [f'<p style="{HTML_STYLE["fact"]}"><b>{esc(k)}:</b> {esc(str(v))}</p>' for k, v in facts]
    link = _safe_link(job_url(job))
    number = esc(job_id(job))
    parts.append(f'<p style="{HTML_STYLE["fact"]}">'
                 + (f'<a style="{HTML_STYLE["link"]}" href="{esc(link, quote=True)}">View on USAJOBS</a> · '
                    if link else "")
                 + f'control number {number}</p></div>')
    return "".join(parts)


def _html_dropped(entry: dict[str, Any]) -> str:
    esc = html.escape
    link = _safe_link(str(entry.get("url") or ""))
    return (f'<p style="{HTML_STYLE["fact"]}">{esc(entry["title"])} ({esc(entry["agency"])}): {esc(entry["reason"])}'
            + (f' · <a style="{HTML_STYLE["link"]}" href="{esc(link, quote=True)}">View on USAJOBS</a>' if link else "")
            + "</p>")


def _html_application(app: dict[str, Any]) -> str:
    esc = html.escape
    flags, facts = application_text(app)
    badges = "".join(f'<span style="{HTML_STYLE["flag"]}">{esc(flag)}</span>' for flag in flags)
    parts = [f'<div style="{HTML_STYLE["card"]}"><p style="{HTML_STYLE["title"]}">{esc(app["title"])}{badges}</p>',
             f'<p style="{HTML_STYLE["fact"]}">{esc(" · ".join(facts))}</p>']
    if app["note"]:
        parts.append(f'<p style="{HTML_STYLE["fact"]}"><b>Your note:</b> {esc(app["note"])}</p>')
    link = f'<a style="{HTML_STYLE["link"]}" href="{esc(app["url"], quote=True)}">View on USAJOBS</a>'
    parts.append(f'<p style="{HTML_STYLE["fact"]}">{link} · control number {esc(app["control_number"])}</p></div>')
    return "".join(parts)


def _html_closing_history(entry: dict[str, Any]) -> str:
    """One line for a CLOSING SOON posting older than the search window, with its link."""
    esc = html.escape
    link = _safe_link(entry["url"])
    return (f'<p style="{HTML_STYLE["fact"]}">{esc(entry["title"])} ({esc(entry["agency"])}): '
            f'{esc(closing_history_text(entry))}'
            + (f' · <a style="{HTML_STYLE["link"]}" href="{esc(link, quote=True)}">View on USAJOBS</a>' if link else "")
            + "</p>")


def write_html(path: Path, results: list[ReviewResult], config: dict[str, Any], calls: int, view: RunView,
               decisions_name: str, now: datetime | None = None) -> None:
    """A self-contained HTML digest of the whole run, readable in any browser or mail client."""
    now = now or datetime.now()
    esc = html.escape
    title = config["report"]["title"]
    watch_label = watch_list_label(config)
    current_pay = current_salary(config)
    stats = [("Matches", len(view.matches)), (watch_label, len(view.watch)), ("Near misses", len(view.near)),
             ("Closing soon", view.closing_soon_count()), ("Jobs reviewed", len(results)), ("Searches", calls)]
    body = [f'<div style="{HTML_STYLE["wrap"]}">',
            f'<h1 style="{HTML_STYLE["h1"]}">{esc(title)}</h1>',
            f'<p style="{HTML_STYLE["muted"]}">{esc(format_timestamp(now))}</p>',
            f'<div style="{HTML_STYLE["card"]};margin-top:16px">'
            + "".join(f'<span style="{HTML_STYLE["stat"]}"><b>{n}</b> {esc(label)}</span>' for label, n in stats)
            + "</div>"]
    if view.failed_searches:
        body.append(f'<p style="{HTML_STYLE["fact"]}"><b>{esc(incomplete_text(view.failed_searches))}</b></p>')
    if view.baseline:
        body.append(f'<p style="{HTML_STYLE["muted"]}">Baseline run: {esc(baseline_text(view.history_state))}.</p>')
    else:
        body.append(f'<p style="{HTML_STYLE["muted"]}">New since last run: {view.new_count(view.matches)} matches, '
                    f"{view.new_count(view.watch)} watch list, {view.new_count(view.near)} near misses. "
                    f"Dropped: {len(view.dropped)}. Hidden by your decisions: {len(view.hidden)}."
                    + (f" {esc(HIDDEN_REPOSTS_LABEL)}: {len(view.hidden_reposts)}." if view.hidden_reposts else "")
                    + "</p>")

    def section(heading: str, note: str, items: list[str], empty: str) -> None:
        body.append(f'<h2 style="{HTML_STYLE["h2"]}">{esc(heading)}</h2>')
        if note:
            body.append(f'<p style="{HTML_STYLE["muted"]};margin-bottom:8px">{esc(note)}</p>')
        body.extend(items or [f'<p style="{HTML_STYLE["muted"]}">{esc(empty)}</p>'])

    section("Matches", "", [_html_job(r, view, current_pay=current_pay) for r in view.matches],
            "No jobs met the final filters in this run.")
    if watch_label != "Watch list" or view.watch:
        watch_intro = "Relevant postings that failed only the pay rule."
        if any(OWN_AGENCY_FLAG in view.flags.get(job_id(r.job), []) for r in view.watch):
            watch_intro += f" {OWN_AGENCY_FLAG} marks the ones kept because they are at your agency."
        section(watch_label[:1].upper() + watch_label[1:], watch_intro,
                [_html_job(r, view, current_pay=current_pay) for r in view.watch],
                "No postings qualified for the watch list.")
    section("Near misses", "Excluded only for salary, eligibility route, or appointment type.",
            [_html_job(r, view, near_miss_reason_text(r), current_pay) for r in view.near],
            "No near-miss postings met the reporting threshold.")
    if view.closing_from_history:
        section("Closing soon, older than the search window", CLOSING_HISTORY_NOTE,
                [_html_closing_history(e) for e in view.closing_from_history], "")
    if view.dropped:
        section("Dropped since last run", "", [_html_dropped(e) for e in view.dropped], "")
    if view.active_applications():
        section("Your applications", APPLICATIONS_NOTE, [_html_application(a) for a in view.active_applications()], "")
    body.append(f'<h2 style="{HTML_STYLE["h2"]}">Active filters</h2>')
    body.extend(f'<p style="{HTML_STYLE["fact"]}">{esc(line)}</p>' for line in active_filters_text(config, decisions_name))
    body.append(f'<p style="{HTML_STYLE["muted"]};margin-top:24px">{esc(source_credit(now.date()))}</p>')
    body.append("</div>")
    page = ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(title)}</title></head>"
            f'<body style="{HTML_STYLE["body"]}">' + "".join(body) + "</body></html>\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")
