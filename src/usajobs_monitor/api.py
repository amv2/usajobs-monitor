"""USAJOBS Search API client: one request with retry, full paging, and the multi-search fan-out.
Also the Historic JOA API's announcement status, for your applications."""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from . import __version__, net
from .jobs import job_id, plain_text

USAJOBS_SEARCH_URL = "https://data.usajobs.gov/api/search"
RESULTS_PER_PAGE = 500  # USAJOBS Search API maximum
MAX_PAGES_PER_SEARCH = 10
REQUEST_TIMEOUT = 45
MAX_ATTEMPTS = 4
BACKOFF_SECONDS = 2.0
MAX_RETRY_AFTER = 60.0


def urlopen(request: Request, timeout: float):
    """No redirects: urllib would forward the Authorization-Key header to the new location."""
    return net.open_url(request, timeout)


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    return isinstance(exc, (URLError, TimeoutError))


def _retry_delay(exc: Exception, attempt: int) -> float:
    if isinstance(exc, HTTPError):
        header = exc.headers.get("Retry-After") if exc.headers is not None else None
        try:
            return min(max(float(str(header).strip()), 0.0), MAX_RETRY_AFTER)
        except (TypeError, ValueError):
            pass
    return BACKOFF_SECONDS * (2 ** (attempt - 1))


def fetch_usajobs(params: dict[str, Any], email: str, api_key: str, *,
                  attempts: int = MAX_ATTEMPTS) -> dict[str, Any]:
    """GET one search page, retrying network errors, HTTP 429 and 5xx with backoff."""
    clean_params = {k: v for k, v in params.items() if v not in (None, "")}
    url = f"{USAJOBS_SEARCH_URL}?{urlencode(clean_params)}"
    request = Request(url, headers={"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": api_key})
    for attempt in range(1, attempts + 1):
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError) as exc:
            if attempt < attempts and _retryable(exc):
                time.sleep(_retry_delay(exc, attempt))
                continue
            if isinstance(exc, HTTPError):
                body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
                raise RuntimeError(f"USAJOBS API returned HTTP {exc.code}: {body[:500]}") from exc
            raise RuntimeError(f"Unable to reach USAJOBS API: {exc}") from exc
    raise AssertionError("unreachable")


def api_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return payload.get("SearchResult", {}).get("SearchResultItems", []) or []


DISPLAY_FIELDS = ("PositionTitle", "OrganizationName", "DepartmentName")


def descriptor(item: dict[str, Any]) -> dict[str, Any]:
    """The posting record, with entity-encoded names ("&amp;") decoded so reports, history
    and saved decisions show "&" (the HTML report escapes it again on output)."""
    job = item.get("MatchedObjectDescriptor", {}) or {}
    for key in DISPLAY_FIELDS:
        value = job.get(key)
        if isinstance(value, str) and "&" in value:
            job[key] = plain_text(value)
    return job


def result_count_all(payload: dict[str, Any]) -> int:
    try:
        return int(payload.get("SearchResult", {}).get("SearchResultCountAll", 0) or 0)
    except (TypeError, ValueError):
        return 0


def fetch_all_pages(
    params: dict[str, Any], email: str, api_key: str, max_pages: int = MAX_PAGES_PER_SEARCH
) -> tuple[list[dict[str, Any]], int, str]:
    """Fetch every result page for one search; return items, calls, and any truncation warning."""
    items: list[dict[str, Any]] = []
    calls = 0
    page = 1
    while True:
        payload = fetch_usajobs({**params, "ResultsPerPage": RESULTS_PER_PAGE, "Page": page}, email, api_key)
        calls += 1
        page_items = api_items(payload)
        items.extend(page_items)
        total = result_count_all(payload)
        if not page_items or len(items) >= total:
            return items, calls, ""
        if page >= max_pages:
            return items, calls, f"{search_label(params)}: fetched {len(items)} of {total} results (page cap {max_pages})"
        page += 1


# The opt-in searches by occupational series and by agency, with no keyword, so a
# posting in a target series or at a target agency is fetched even when its text
# misses every keyword: (kind, the setting that turns it on, the setting with its
# codes, the USAJOBS parameter). USAJOBS takes several codes in one parameter,
# separated by semicolons, so each kind is one search per location however many
# codes it lists.
EXTRA_SEARCHES = (
    ("series", "search_by_series", "target_job_series", "JobCategoryCode"),
    ("agency", "search_by_agency", "target_agency_codes", "Organization"),
)
KIND_LABELS = {"series": "job series", "agency": "agency"}


def extra_search_codes(search: dict[str, Any]) -> dict[str, str]:
    """The codes each turned-on extra search sends, semicolon-separated, by kind
    ("series", "agency"). A kind that is off, or has no codes, is left out."""
    codes = {}
    for kind, switch, setting, _ in EXTRA_SEARCHES:
        values = dict.fromkeys(str(code).strip().upper() for code in search.get(setting) or [] if str(code).strip())
        if search.get(switch) and values:
            codes[kind] = ";".join(values)
    return codes


def posting_key(job: dict[str, Any]) -> str:
    """The control number, as in history and decisions. An agency's announcement number
    (PositionID) is not unique across USAJOBS, so it can't tell two postings apart."""
    return job_id(job) or str(job.get("PositionURI") or "")


def search_label(params: dict[str, Any]) -> str:
    label = params.get("Keyword") or "search"
    for kind, _, _, parameter in EXTRA_SEARCHES:
        if params.get(parameter):
            label = f"{KIND_LABELS[kind]} {params[parameter].replace(';', ', ')}"
    where = params.get("LocationName") or ("remote" if params.get("RemoteIndicator") else "all locations")
    return f"'{label}' ({where})"


class SearchFailed(RuntimeError):
    """Too many of a run's searches failed for its results to be useful."""

    def __init__(self, failed: int, attempted: int):
        super().__init__(f"{failed} of {attempted} searches failed")
        self.failed, self.attempted = failed, attempted


def search_all_jobs(config: dict[str, Any], *, failures: list[str] | None = None,
                    extra: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Run every keyword in every location (plus remote if enabled), then the
    extra searches by job series and agency if turned on; dedupe by control number.

    Without ``failures`` the first failed search raises. With it, a search that
    still fails after its retries is skipped and its label appended, so one bad
    search doesn't cost the whole run. If more than half of the keyword searches
    fail (an outage, or bad credentials), it raises ``SearchFailed`` instead, so the
    run fails and sends its failure notice rather than an empty digest. Its cause
    is the last search's error, so the run can say why (an HTTP status, a timeout).
    That rule counts keyword searches only, and is checked before the extra
    searches run: those are opt-in additions, so a failed one is named in
    ``failures`` (the run is incomplete) but never fails the run on its own.

    With ``extra`` (an empty dict), the extra searches record what they found:
    under each kind that ran ("series", "agency") the keys of every posting it
    returned, under "new" the keys of those no keyword search returned, and
    under "requests" how many requests they made. It stays empty when they're off.
    """
    credentials = config["credentials"]
    search = config["search"]
    seen: set[str] = set()
    jobs: list[dict[str, Any]] = []
    warnings: list[str] = []
    calls = 0

    base_params = {
        "Radius": search.get("radius_miles"),
        "DatePosted": search.get("date_posted_days"),
        "RemunerationMinimumAmount": search.get("salary_query_floor") or None,
    }

    attempted = 0
    errors: list[Exception] = []

    def collect(params: dict[str, Any], found: set[str] | None = None) -> None:
        nonlocal calls, attempted
        keyword = found is None  # the extra searches pass the set they fill
        attempted += keyword
        if failures is None:
            items, used, warning = fetch_all_pages(params, credentials["email"], credentials["api_key"])
        else:
            try:
                items, used, warning = fetch_all_pages(params, credentials["email"], credentials["api_key"])
            except (RuntimeError, ValueError) as exc:
                # The error text can echo the API response, so only the search is named.
                failures.append(search_label(params))
                if keyword:
                    errors.append(exc)
                return
        calls += used
        if warning:
            warnings.append(warning)
        for item in items:
            job = descriptor(item)
            key = posting_key(job)
            if found is not None:
                found.add(key)
            if key not in seen:
                seen.add(key)
                jobs.append(job)

    def everywhere(params: dict[str, Any], found: set[str] | None = None) -> None:
        """One search in each location, plus a remote-only one if enabled."""
        for location in search["locations"]:
            collect({**base_params, **params, "LocationName": location}, found)
        if search.get("include_remote_jobs"):
            collect({**base_params, **params, "RemoteIndicator": "true"}, found)

    # search_only_keywords widen the fetch but are not relevance signals; their
    # phrases (e.g. "human capital office") are common in application boilerplate.
    for keyword in search["target_role_keywords"] + search.get("search_only_keywords", []):
        everywhere({"Keyword": keyword})
    if len(errors) * 2 > attempted:
        raise SearchFailed(len(errors), attempted) from errors[-1]

    codes = extra_search_codes(search)
    from_keywords, keyword_calls = set(seen), calls
    found_by: dict[str, set[str]] = {kind: set() for kind in codes}
    for kind, _, _, parameter in EXTRA_SEARCHES:
        if kind in codes:
            everywhere({parameter: codes[kind]}, found_by[kind])
    if extra is not None and codes:
        extra.update(found_by, new=set().union(*found_by.values()) - from_keywords, requests=calls - keyword_calls)
    return jobs, calls, warnings


def fetch_job(control_number: str, credentials: dict[str, str], *,
              attempts: int = MAX_ATTEMPTS) -> dict[str, Any] | None:
    """One posting by its control number (the number in its USAJOBS link), or None."""
    number = str(control_number).strip()
    if not number.isdigit():
        raise ValueError("a control number is the number in the job's USAJOBS link, e.g. 812345600")
    # The search API has no control-number filter (it ignores ControlNumber and returns
    # unrelated postings), but a keyword search for the number finds the posting. Ask for
    # the largest page so other postings that mention the number can't push it off page 1.
    payload = fetch_usajobs({"Keyword": number, "ResultsPerPage": RESULTS_PER_PAGE},
                            credentials["email"], credentials["api_key"], attempts=attempts)
    jobs = [descriptor(item) for item in api_items(payload)]
    return next((job for job in jobs if job_id(job) == number), None)


# The Historic JOA API (developer.usajobs.gov/api-reference/get-api-historicjoa): every
# announcement, open or closed, with its position opening status. It needs no API key.
HISTORIC_JOA_URL = "https://data.usajobs.gov/api/historicjoa"
STATUS_TIMEOUT = 20
# The API takes one control number a request (a list answers HTTP 400), so one lookup asks
# for at most this many announcements, in the order given.
MAX_STATUS_LOOKUPS = 10
# A placeholder the API uses for a date it doesn't have ("1900-01-01T00:00:00").
_NO_DATE_BEFORE = "2000"


class StatusLookupError(RuntimeError):
    """A status request failed. ``found`` holds the statuses answered before it."""

    def __init__(self, message: str, found: dict[str, dict[str, str]]):
        super().__init__(message)
        self.found = found


def _joa_date(value: Any) -> str:
    """``YYYY-MM-DD`` from the API's date-time, or "" for a missing or placeholder date."""
    day = str(value or "").strip().partition("T")[0]
    return day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day >= _NO_DATE_BEFORE else ""


def fetch_opening_status(control_numbers: list[str]) -> dict[str, dict[str, str]]:
    """Each announcement's position opening status ("Accepting applications", "Applications
    under review", "Job canceled", ...) and dates, keyed by control number.

    The API answers one control number a request, so this asks for each in turn, at most
    ``MAX_STATUS_LOOKUPS`` of them, with one try and a short timeout each so a slow API doesn't
    hold up a run. The first failure stops it: raises ``StatusLookupError`` (fixed text, never
    the response) carrying the statuses found before it. Announcements the API doesn't know
    are left out."""
    numbers = [n for n in (str(x).strip() for x in control_numbers) if n.isdigit()]
    found: dict[str, dict[str, str]] = {}
    for number in list(dict.fromkeys(numbers))[:MAX_STATUS_LOOKUPS]:
        try:
            status = _opening_status(number)
        except RuntimeError as exc:
            raise StatusLookupError(str(exc), found) from None
        if status:
            found[number] = status
    return found


def _opening_status(number: str) -> dict[str, str] | None:
    """One announcement's status and dates from the Historic JOA API, or None if it doesn't
    know the control number. Raises ``RuntimeError`` with fixed text on failure."""
    url = f"{HISTORIC_JOA_URL}?{urlencode({'USAJOBSControlNumbers': number})}"
    request = Request(url, headers={"User-Agent": f"usajobs-monitor/{__version__}", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=STATUS_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"USAJOBS Historic JOA API returned HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Unable to reach the USAJOBS Historic JOA API ({type(exc).__name__})") from None
    except ValueError:
        raise RuntimeError("The USAJOBS Historic JOA API did not answer with JSON") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise RuntimeError("The USAJOBS Historic JOA API answered without a data list")
    for item in data:
        if not isinstance(item, dict):
            continue
        status = item.get("positionOpeningStatus")
        if str(item.get("usajobsControlNumber") or "").strip() == number and isinstance(status, str) and status.strip():
            return {"status": " ".join(status.split()),
                    "open_date": _joa_date(item.get("positionOpenDate")),
                    "close_date": _joa_date(item.get("positionCloseDate")),
                    "expire_date": _joa_date(item.get("positionExpireDate"))}
    return None
