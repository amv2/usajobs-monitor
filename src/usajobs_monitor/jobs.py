"""Field accessors and display helpers for USAJOBS ``MatchedObjectDescriptor`` records."""

from __future__ import annotations

import html
import re
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

# USAJOBS position offering type codes (data.usajobs.gov/api/codelist/positionofferingtypes)
PERMANENT_OFFERING_CODE = "15317"
NON_PERMANENT_OFFERING_CODES = {
    "15318": "Temporary", "15319": "Term", "15320": "Detail", "15321": "Temporary promotion",
    "15322": "Seasonal", "15323": "Summer", "15328": "Internship", "15522": "Intermittent",
}
GS_SCALE_PAY_PLANS = {"GS", "GG", "GM", "GL"}


def first_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                return item
    return {}


def details(job: dict[str, Any]) -> dict[str, Any]:
    return first_mapping(first_mapping(job.get("UserArea")).get("Details"))


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(as_text(v) for v in value)
    if isinstance(value, dict):
        return " ".join(as_text(v) for v in value.values())
    return str(value)


# Only the entities that turn up in copied or re-encoded text, each with its semicolon:
# html.unescape alone would also turn "&reg" in "Budget &regulatory" into a symbol.
_ENTITY = re.compile(r"&(?:amp|lt|gt|quot|apos|#\d{1,7}|#[xX][0-9a-fA-F]{1,6});")


def plain_text(value: Any) -> str:
    """A title or agency name with HTML entities decoded: "Budget &amp;amp; Finance" becomes
    "Budget & Finance". Plain text, including a bare "&", is returned as it is."""
    text = str(value or "")
    # Twice-encoded text ("&amp;amp;") needs more than one pass.
    for _ in range(3):
        decoded = _ENTITY.sub(lambda match: html.unescape(match.group(0)), text)
        if decoded == text:
            break
        text = decoded
    return text


def mapping_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def not_listed(value: str) -> str:
    return value if value else "Not listed"


def joined_unique(values: list[str], separator: str = ", ") -> str:
    unique = list(dict.fromkeys(value for value in (v.strip() for v in values) if value))
    return separator.join(unique)


def collect_text(job: dict[str, Any]) -> str:
    relevant = [
        job.get("PositionTitle"),
        job.get("OrganizationName"),
        job.get("DepartmentName"),
        job.get("QualificationSummary"),
        job.get("PositionSchedule"),
        job.get("PositionOfferingType"),
        job.get("JobGrade"),
        job.get("PositionLocationDisplay"),
        details(job),
    ]
    return re.sub(r"\s+", " ", as_text(relevant)).strip()


# Hours, days and pay periods per year, to compare any posted rate with an annual floor.
# 2,087 hours is OPM's standard for converting hourly to annual pay (5 U.S.C. 5504).
ANNUAL_MULTIPLIERS = {"PH": 2087.0, "PD": 261.0, "PW": 52.0, "BW": 26.0, "PM": 12.0}


def _amount(raw: Any) -> float | None:
    try:
        value = float(str(raw).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _annual_amounts(job: dict[str, Any], key: str) -> list[float]:
    """Each pay band's ``MinimumRange`` or ``MaximumRange`` as an annual amount, skipping blanks."""
    amounts: list[float] = []
    for band in job.get("PositionRemuneration", []) or []:
        if not isinstance(band, dict):
            continue
        amount = _amount(band.get(key))
        if amount is None:
            continue
        rate = str(band.get("RateIntervalCode") or "").strip().upper()
        amounts.append(amount * ANNUAL_MULTIPLIERS.get(rate, 1.0))
    return amounts


def salary_upper(job: dict[str, Any]) -> float | None:
    """The highest posted pay as an annual amount, or None when no pay is posted.

    Hourly, daily, weekly, biweekly and monthly bands are annualized so they can be
    compared with the annual salary floors. Missing pay is not $0: callers must decide
    what an unknown salary means."""
    maximums = _annual_amounts(job, "MaximumRange")
    return max(maximums) if maximums else None


def salary_lower(job: dict[str, Any]) -> float | None:
    """The lowest posted pay as an annual amount, or None when no minimum is posted."""
    minimums = _annual_amounts(job, "MinimumRange")
    return min(minimums) if minimums else None


def salary_display(job: dict[str, Any]) -> str:
    bands = []
    for band in job.get("PositionRemuneration", []) or []:
        if not isinstance(band, dict):
            continue
        minimum = _amount(band.get("MinimumRange"))
        maximum = _amount(band.get("MaximumRange"))
        rate = band.get("RateIntervalCode", "")
        if minimum or maximum:
            bands.append(f"${minimum or 0:,.0f} - ${maximum or 0:,.0f} {rate}".strip())
    return "; ".join(bands)


def job_category_codes(job: dict[str, Any]) -> list[str]:
    codes = []
    for category in mapping_list(job.get("JobCategory")):
        code = as_text(category.get("Code", "")).strip()
        if code:
            codes.append(code)
    return codes


def job_pay_plans(job: dict[str, Any]) -> list[str]:
    pay_plans: list[str] = []
    for category in mapping_list(job.get("JobGrade")):
        code = as_text(category.get("Code", "")).strip()
        if code:
            pay_plans.append(code)
    return pay_plans


def pay_plan_display(job: dict[str, Any]) -> str:
    return not_listed(joined_unique(job_pay_plans(job)))


def grade_display(job: dict[str, Any]) -> str:
    detail = details(job)
    low_grade = as_text(detail.get("LowGrade", "")).strip()
    high_grade = as_text(detail.get("HighGrade", "")).strip()
    if low_grade and high_grade:
        if low_grade == high_grade:
            return low_grade
        return f"{low_grade} - {high_grade}"
    return not_listed(low_grade or high_grade)


def grade_numbers(job: dict[str, Any]) -> list[int]:
    detail = details(job)
    numbers = []
    for key in ("LowGrade", "HighGrade"):
        try:
            numbers.append(int(as_text(detail.get(key)).strip()))
        except ValueError:
            continue
    return numbers


def promotion_potential_display(job: dict[str, Any]) -> str:
    """Use the advertised ceiling, never infer it from the hiring grade."""
    value = as_text(details(job).get("PromotionPotential")).strip()
    if not value:
        return "Not listed"
    if value.casefold() == "none":
        return "None (no promotion potential advertised)"
    pay_plan = pay_plan_display(job)
    if re.fullmatch(r"\d+(?:\.\d+)?|[IVX]+", value) and pay_plan != "Not listed" and "," not in pay_plan:
        return f"{pay_plan}-{value}"
    return value


def occupational_series_display(job: dict[str, Any]) -> str:
    series = []
    for category in mapping_list(job.get("JobCategory")):
        code = as_text(category.get("Code", "")).strip()
        name = as_text(category.get("Name", "")).strip()
        if code and name:
            series.append(f"{code} ({name})")
        elif code or name:
            series.append(code or name)
    return not_listed(joined_unique(series, "; "))


def series_label(job: dict[str, Any], code: str) -> str:
    for category in mapping_list(job.get("JobCategory")):
        if str(category.get("Code", "")).strip() == code:
            return str(
                category.get("Value")
                or category.get("Name")
                or category.get("Title")
                or category.get("Description")
                or ""
            ).strip()
    return ""


def job_url(job: dict[str, Any]) -> str:
    return str(job.get("PositionURI") or "")


def job_id(job: dict[str, Any]) -> str:
    """USAJOBS control number (the number in the job URL), else the agency position ID."""
    match = re.search(r"/(\d+)/?$", str(job.get("PositionURI") or ""))
    if match:
        return match.group(1)
    return str(job.get("PositionID") or job.get("PositionTitle") or "")


def day_of(value: Any) -> date | None:
    """The calendar day of a USAJOBS timestamp ("2026-11-30T23:59:59.9970"), or None. The time is
    dropped, not converted, so the day is the one the announcement shows."""
    try:
        return date.fromisoformat(str(value or "").partition("T")[0])
    except ValueError:
        return None


def close_date(job: dict[str, Any]) -> date | None:
    return day_of(job.get("ApplicationCloseDate"))


def open_date(job: dict[str, Any]) -> date | None:
    """The day the announcement opened to applications."""
    return day_of(job.get("PublicationStartDate") or job.get("PositionStartDate"))


def location_display(job: dict[str, Any]) -> str:
    value = job.get("PositionLocationDisplay")
    if value:
        return as_text(value)
    parts = []
    for location in job.get("PositionLocation", []) or []:
        city = location.get("CityName", "")
        state = location.get("CountrySubDivisionCode", "")
        parts.append(", ".join(p for p in [city, state] if p))
    return "; ".join(parts)


def agency_display(job: dict[str, Any]) -> str:
    return str(job.get("OrganizationName") or job.get("DepartmentName") or "Unknown")


# Posting details USAJOBS sends in UserArea.Details but doesn't document. TeleworkEligible and
# RemoteIndicator are JSON booleans, Relocation and DrugTestRequired are "True"/"False",
# SecurityClearance is text ("Not Required", "Secret"), TotalOpenings is a count or a word
# ("Few", "Many"), and TravelCode and AnnouncementClosingType are codes.
YES, NO, UNKNOWN = "yes", "no", "unknown"
NO_CLEARANCE = "Not required"
_NO_CLEARANCE_WORDS = {"not required", "none", "no", "not applicable", "n/a"}
# The USAJOBS travel categories, least travel first (the TravelPercentage search parameter's
# codes; TravelCode in results uses the same ones).
TRAVEL_LEVELS = ("Not required", "Occasional travel", "25% or less", "50% or less", "75% or less", "76% or greater")
TRAVEL_CODES = {"0": 0, "1": 1, "2": 2, "5": 3, "7": 4, "8": 5}
CLOSING_DATE, APPLICANT_CUT_OFF = "Closing date", "Applicant cut-off"
CLOSING_TYPES = {"01": CLOSING_DATE, "02": "Open continuous", "03": APPLICANT_CUT_OFF}


def _detail(job: dict[str, Any], key: str) -> Any:
    """``key`` from UserArea.Details, or from the posting itself when Details doesn't have it."""
    value = details(job).get(key)
    return job.get(key) if value is None else value


def _words(value: Any) -> str:
    return " ".join(as_text(value).split())


def yes_no(value: Any) -> str:
    """"yes" or "no" from a USAJOBS flag (true, "True", "Y"), else "unknown"."""
    if isinstance(value, bool):
        return YES if value else NO
    if not isinstance(value, (str, int, float)):
        return UNKNOWN
    word = _words(value).casefold()
    if word in ("true", "yes", "y", "1"):
        return YES
    if word in ("false", "no", "n", "0"):
        return NO
    return UNKNOWN


def travel_level(value: Any) -> int | None:
    """A travel code ("2") or category ("25% or Less") as its place in ``TRAVEL_LEVELS``, or None."""
    word = _words(value).casefold()
    if re.fullmatch(r"[0-9]+", word):
        return TRAVEL_CODES.get(str(int(word)))
    for index, label in enumerate(TRAVEL_LEVELS):
        if word == label.casefold():
            return index
    return None


def _clearance(job: dict[str, Any]) -> str:
    value = _words(_detail(job, "SecurityClearance"))[:80]
    return NO_CLEARANCE if value.casefold() in _NO_CLEARANCE_WORDS else value


def _openings(job: dict[str, Any]) -> int | str:
    value = _words(_detail(job, "TotalOpenings"))
    if re.fullmatch(r"[0-9]+", value):
        return int(value) or ""
    return value[:20].capitalize()


# A title is the only supervisory signal the search API gives: OPM titles supervisory
# positions "Supervisory ...", and "non-supervisory" says the opposite.
_SUPERVISORY_TITLE = re.compile(r"(?<!non-)(?<!non )\bsupervis(?:ory|ors?)\b", re.IGNORECASE)


def _supervisory(job: dict[str, Any]) -> str:
    flag = yes_no(_detail(job, "SupervisoryStatus"))
    if flag != UNKNOWN:
        return flag
    return YES if _SUPERVISORY_TITLE.search(as_text(job.get("PositionTitle"))) else NO


def _closing_type(job: dict[str, Any]) -> str:
    value = _words(_detail(job, "AnnouncementClosingType"))
    if re.fullmatch(r"[0-9]+", value):
        label = CLOSING_TYPES.get(value.zfill(2), "")
    else:
        label = next((name for name in CLOSING_TYPES.values()
                      if name.casefold() == value.casefold().replace("cutoff", "cut-off")), "")
    cap = _words(_detail(job, "AnnouncementClosingTypeOption"))
    if label == APPLICANT_CUT_OFF and re.fullmatch(r"[0-9]+", cap) and int(cap):
        label += f" ({int(cap)} applications)"
    return label


@dataclass(frozen=True)
class PostingDetails:
    """A posting's work arrangement and conditions, cleaned up.

    Flags are "yes", "no" or "unknown"; text is "" when the posting doesn't say.
    ``supervisory`` is never unknown: with no supervisory flag in the posting it comes
    from the title. ``openings`` is a count, a word USAJOBS uses ("Few", "Many"), or "".
    """

    telework: str
    remote: str
    clearance: str
    travel: str
    relocation: str
    supervisory: str
    openings: int | str
    drug_test: str
    closing_type: str

    def record(self) -> dict[str, Any]:
        """The details as JSON-ready values, for the run summary and the MCP tools."""
        return asdict(self)


def posting_details(job: dict[str, Any]) -> PostingDetails:
    travel = travel_level(_detail(job, "TravelCode"))
    return PostingDetails(
        telework=yes_no(_detail(job, "TeleworkEligible")),
        remote=yes_no(_detail(job, "RemoteIndicator")),
        clearance=_clearance(job),
        travel=TRAVEL_LEVELS[travel] if travel is not None else "",
        relocation=yes_no(_detail(job, "Relocation")),
        supervisory=_supervisory(job),
        openings=_openings(job),
        drug_test=yes_no(_detail(job, "DrugTestRequired")),
        closing_type=_closing_type(job),
    )


def flag_display(value: str) -> str:
    return {YES: "Yes", NO: "No"}.get(value, "Unknown")


def detail_cells(job: dict[str, Any]) -> list[Any]:
    """The posting details for the spreadsheet columns, in ``reports.DETAIL_COLUMNS`` order."""
    found = posting_details(job)
    return [flag_display(found.telework), flag_display(found.remote), not_listed(found.clearance),
            not_listed(found.travel), flag_display(found.relocation), flag_display(found.supervisory),
            found.openings if found.openings != "" else "Not listed", flag_display(found.drug_test),
            not_listed(found.closing_type)]


def details_display(job: dict[str, Any]) -> str:
    """One line for the reports: "Telework: Yes · Remote: No · Clearance: Secret · ..."."""
    found = posting_details(job)
    parts = [f"Telework: {flag_display(found.telework)}", f"Remote: {flag_display(found.remote)}",
             f"Clearance: {not_listed(found.clearance)}", f"Travel: {not_listed(found.travel)}",
             f"Supervisory: {flag_display(found.supervisory)}", f"Relocation paid: {flag_display(found.relocation)}",
             f"Openings: {found.openings if found.openings != '' else 'Not listed'}"]
    if found.drug_test == YES:
        parts.append("Drug test required")
    if found.closing_type and found.closing_type != CLOSING_DATE:
        parts.append(found.closing_type)
    return " · ".join(parts)


def posting_tags(job: dict[str, Any]) -> list[str]:
    """Short tags for delivered messages, only for details worth a glance:
    ["Remote", "Clearance: Secret", "Supervisory"]. Nothing for what is usual or unknown."""
    found = posting_details(job)
    tags = []
    if found.remote == YES:
        tags.append("Remote")
    elif found.telework == YES:
        tags.append("Telework")
    if found.clearance and found.clearance != NO_CLEARANCE:
        tags.append(f"Clearance: {found.clearance[:40]}")
    if found.travel and TRAVEL_LEVELS.index(found.travel) >= TRAVEL_LEVELS.index("25% or less"):
        tags.append(f"Travel: {found.travel}")
    # Most supervisory postings say so in the title already.
    if found.supervisory == YES and not _SUPERVISORY_TITLE.search(as_text(job.get("PositionTitle"))):
        tags.append("Supervisory")
    if found.relocation == YES:
        tags.append("Relocation paid")
    if found.closing_type.startswith(APPLICANT_CUT_OFF):
        tags.append(found.closing_type)
    return tags


def annual_pay_range(job: dict[str, Any]) -> tuple[int | None, int | None]:
    """The lowest and highest posted pay as annual amounts in whole dollars, each None
    when the posting doesn't list it. Hourly and other rates are annualized as in
    ``salary_upper``."""
    minimums: list[float] = []
    maximums: list[float] = []
    for band in job.get("PositionRemuneration", []) or []:
        if not isinstance(band, dict):
            continue
        rate = ANNUAL_MULTIPLIERS.get(str(band.get("RateIntervalCode") or "").strip().upper(), 1.0)
        for key, found in (("MinimumRange", minimums), ("MaximumRange", maximums)):
            amount = _amount(band.get(key))
            if amount is not None:
                found.append(amount * rate)
    return (round(min(minimums)) if minimums else None, round(max(maximums)) if maximums else None)
