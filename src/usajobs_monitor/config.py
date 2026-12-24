"""Load, validate and fill in defaults for a usajobs-monitor config file.

TOML and JSON use the same keys. Validation is hand-rolled so errors name the
exact setting (``filters.watch_list.grades[0]: expected an integer``) instead
of failing with a ``KeyError`` deep in a review. Credentials come from the
``USAJOBS_EMAIL`` / ``USAJOBS_API_KEY`` environment variables, or from the OS
keychain when the optional ``keyring`` extra is installed. A ``credentials``
block with values in the file is an error (it was a warning before 0.5).

Deprecated settings still work but each use adds a warning that names what to
do instead and ``DEPRECATED_REMOVAL``, the release that drops them
(docs/DEPRECATIONS.md lists them).
"""

from __future__ import annotations

import copy
import datetime
import ipaddress
import json
import os
import re
import shlex
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import keychain
from .jobs import TRAVEL_LEVELS

DEFAULT_CONFIG_NAME = "usajobs-monitor.toml"
PLACEHOLDER_VALUES = {"", "PUT_YOUR_USAJOBS_API_KEY_HERE", "PUT_YOUR_EMAIL_HERE"}
CREDENTIAL_ENV = {"email": "USAJOBS_EMAIL", "api_key": "USAJOBS_API_KEY"}
DEPRECATED_REMOVAL = "0.6"  # the release that removes what 0.5 deprecates
SERVICE_VALUES = ("competitive", "excepted", "none")

DEFAULT_TEMPORARY_TERMS = [
    "temporary promotion", "temporary appointment", "not-to-exceed", "not to exceed", "nte",
    "term appointment", "term-limited", "time-limited", "detail appointment", "detail opportunity",
    "detail assignment",
]
DEFAULT_SENIOR_EXECUTIVE_TERMS = [
    "senior executive service", "ses", "sl", "st", "executive director", "deputy director",
    "senior authority",
]
DEFAULT_SCORING = {
    "keyword": 1,
    "title": 3,
    "series": 2,
    "target_agency": 5,
    "above_salary_rule": 2,
    "pay_high": 2,  # upper pay at GS-14/15 levels
    "pay_mid": 1,  # upper pay at GS-13 levels
    "pay_tier_high": 185000,
    "pay_tier_mid": 155000,
}
DEFAULT_REPORT_TITLE = "USAJOBS Job Monitor"
CLOSING_SOON_DAYS = 3  # report.closing_soon_days: flag postings closing within this many days
KEEP_RUNS = 0  # report.keep_runs: run folders to keep in reports/runs; 0 keeps every one
# search.date_posted_days is sent to USAJOBS as DatePosted, which accepts 0 to 60.
DATE_POSTED_DAYS = 14
MAX_DATE_POSTED_DAYS = 60
REPORT_FORMATS = ("docx", "xlsx", "html", "csv", "ics")
DEFAULT_REPORT_FORMATS = ("docx", "xlsx")

# Delivery secrets live only in environment variables (or the keychain under
# the same names). Each channel names the variables it reads; the defaults below apply when a ``*_env`` key is left out.
DELIVERY_CHANNELS = ("email", "discord", "slack", "ntfy", "webhook")
DELIVERY_SECRET_ENV = {
    "email": {"password_env": "USAJOBS_SMTP_PASSWORD"},
    "discord": {"webhook_url_env": "USAJOBS_DISCORD_WEBHOOK_URL"},
    "slack": {"webhook_url_env": "USAJOBS_SLACK_WEBHOOK_URL"},
    "ntfy": {"topic_env": "USAJOBS_NTFY_TOPIC", "token_env": "USAJOBS_NTFY_TOKEN"},
    "webhook": {"url_env": "USAJOBS_WEBHOOK_URL", "secret_env": "USAJOBS_WEBHOOK_SECRET"},
}
# Secrets a channel uses only when their variable holds a value.
OPTIONAL_SECRET_ENV = {"token_env", "secret_env"}
SMTP_SECURITY = {"ssl": 465, "starttls": 587}
TARGET_MATCH_MODES = ("at_grade", "above_grade")
SUPERVISORY_CHOICES = ("any", "only", "exclude")  # filters.supervisory
# The optional AI add-on ([ai]); see fit.py. Nothing here is used unless asked for.
# Ready-made setups for AI command-line tools people already have, so a profile names
# the tool instead of spelling out its flags. Each runs with its file and shell tools
# off, because postings are untrusted text. ``ai.model``, when set, is added with the
# tool's model flag (``ollama`` needs one: it is the model to run). claude's --safe-mode
# also leaves out your CLAUDE.md, memory, plugins and MCP servers. ``signed_out`` (text
# the tool prints when its sign-in is missing or expired) and ``login`` are optional, and
# so are ``token_env`` (a variable the tool reads a long-lived sign-in token from: the
# keychain can supply it, for schedules) and ``token_login`` (the command that makes one).
AI_PRESETS: dict[str, dict[str, Any]] = {
    "claude-cli": {"program": "claude", "model_flag": "--model",
                   "args": ["-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                            "--no-session-persistence"],
                   # What claude prints when it can't sign in, and the command that fixes it.
                   "signed_out": ("failed to authenticate", "not logged in", "run /login"),
                   "login": "claude auth login",
                   # 'claude setup-token' prints a one-year token; claude reads it from this variable.
                   "token_env": "CLAUDE_CODE_OAUTH_TOKEN", "token_login": "claude setup-token"},
    "codex-cli": {"program": "codex", "model_flag": "--model",
                  "args": ["exec", "--sandbox", "read-only", "--skip-git-repo-check", "-"]},
    "gemini-cli": {"program": "gemini", "model_flag": "--model",
                   "args": ["--approval-mode", "plan", "-p", "Answer the request above."]},
    "ollama": {"program": "ollama", "model_flag": "", "args": ["run", "{model}", "--format", "json"]},
}
AI_PROVIDERS = ("anthropic", "openai", "command", *AI_PRESETS)
# The "openai" provider speaks the OpenAI Chat Completions API, which many services
# and local model servers offer. Known services, with the variable their key is
# usually kept in. Any other https server needs USAJOBS_ALLOW_AI_PROVIDER, because
# the profile picks where your resume and API key are sent.
OPENAI_DEFAULT_URL = "https://api.openai.com/v1"
OPENAI_KNOWN_HOSTS = {
    "api.openai.com": "OPENAI_API_KEY",
    "generativelanguage.googleapis.com": "GEMINI_API_KEY",
    "openrouter.ai": "OPENROUTER_API_KEY",
    "api.groq.com": "GROQ_API_KEY",
    "api.mistral.ai": "MISTRAL_API_KEY",
    "api.deepseek.com": "DEEPSEEK_API_KEY",
    "api.x.ai": "XAI_API_KEY",
    "api.together.xyz": "TOGETHER_API_KEY",
}
# Servers on this computer (LM Studio, Ollama, vLLM, llama.cpp). Plain http is
# allowed only for these; host.docker.internal is this computer seen from Docker.
OPENAI_LOCAL_HOSTS = ("localhost", "host.docker.internal")
OPENAI_FORMATS = ("json_schema", "json_object", "none")
# A model name, never something a tool could read as a flag.
AI_MODEL_NAME = r"[A-Za-z0-9][\w.:/@-]{0,99}"
AI_PROVIDER_PATH = r"[A-Za-z_][\w.]*:[A-Za-z_]\w*"  # or "package.module:factory" (deprecated)
# A profile can't run a program or import code on its own: the person running it must
# also name that program or factory here, outside the file. Shared profiles stay data.
AI_ALLOW_ENV = "USAJOBS_ALLOW_AI_PROVIDER"
AI_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AI_LISTS = ("matches", "watch_list", "near_misses")
AI_FIT_LEVELS = ("strong", "possible", "stretch", "unlikely")  # fit.FIT_LEVELS, best first
AI_RESUME_CHOICES = ("all", "match")  # see resume_choice.py
DEFAULT_AI_MODEL = "claude-opus-5-5"
DEFAULT_AI_KEY_ENV = "ANTHROPIC_API_KEY"


class ConfigError(Exception):
    """Raised with every problem found, each prefixed by its setting path."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("Config problems:\n" + "\n".join(f"  - {e}" for e in errors))


@dataclass(frozen=True)
class Settings:
    """A validated config plus the resolved file locations a run needs."""

    config: dict[str, Any]
    config_path: Path
    reports_dir: Path
    decisions_path: Path
    resume_folder: Path | None
    warnings: list[str] = field(default_factory=list)
    ai_resume: Path | None = None

    @property
    def history_path(self) -> Path:
        from .tracking import HISTORY_NAME
        return self.reports_dir / HISTORY_NAME


class _Checker:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, path: str, message: str) -> None:
        self.errors.append(f"{path}: {message}")

    def section(self, config: dict[str, Any], name: str) -> dict[str, Any]:
        value = config.get(name)
        if value is None:
            config[name] = {}
            return config[name]
        if not isinstance(value, dict):
            self.error(name, "expected a table/object")
            config[name] = {}
        return config[name]

    def unknown(self, section: dict[str, Any], path: str, known: set[str]) -> None:
        for key in section:
            if key not in known:
                self.warnings.append(f"{path}.{key}: unknown setting, ignored" if path else f"{key}: unknown setting, ignored")

    def string(self, section: dict[str, Any], key: str, path: str, default: str | None = None,
               choices: tuple[str, ...] | None = None) -> None:
        if key not in section or section[key] is None:
            if default is None:
                self.error(f"{path}.{key}", "required")
            else:
                section[key] = default
            return
        value = section[key]
        if not isinstance(value, str):
            self.error(f"{path}.{key}", "expected a string")
        elif choices and value not in choices:
            self.error(f"{path}.{key}", "expected one of " + ", ".join(f'"{c}"' for c in choices))

    def boolean(self, section: dict[str, Any], key: str, path: str, default: bool) -> None:
        if key not in section or section[key] is None:
            section[key] = default
        elif not isinstance(section[key], bool):
            self.error(f"{path}.{key}", "expected true or false")

    def number(self, section: dict[str, Any], key: str, path: str, default: float | None,
               integer: bool = False, required: bool = False) -> None:
        if key not in section or section[key] is None:
            if required:
                self.error(f"{path}.{key}", "required")
            section[key] = default
            return
        value = section[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (integer and not isinstance(value, int)):
            self.error(f"{path}.{key}", "expected an integer" if integer else "expected a number")
        elif value < 0:
            self.error(f"{path}.{key}", "must not be negative")

    def strings(self, section: dict[str, Any], key: str, path: str, default: list[str] | None,
                required: bool = False, pattern: str | None = None, hint: str = "") -> None:
        if key not in section or section[key] is None:
            if required:
                self.error(f"{path}.{key}", "required: a non-empty list of strings")
            section[key] = list(default or [])
            return
        value = section[key]
        if isinstance(value, str):
            self.error(f"{path}.{key}", "expected a list of strings, not a single string")
            return
        if not isinstance(value, list):
            self.error(f"{path}.{key}", "expected a list of strings")
            return
        if required and not value:
            self.error(f"{path}.{key}", "must not be empty")
        for index, item in enumerate(value):
            if not isinstance(item, str):
                self.error(f"{path}.{key}[{index}]", "expected a string")
            elif pattern and not re.fullmatch(pattern, item.strip()):
                self.error(f"{path}.{key}[{index}]", hint or f"does not match {pattern}")


def _migrate_old_keys(config: dict[str, Any], warnings: list[str]) -> None:
    """Read keys from their pre-package locations (the original usajobs_config.json),
    with a deprecation warning for each one used.

    New locations win when both are set. ``user_profile.home_zip`` and
    ``rounded_salary_benchmark`` were never used by the search and are dropped.
    """
    def table(name: str) -> dict[str, Any] | None:
        value = config.setdefault(name, {})
        return value if isinstance(value, dict) else None

    def deprecated(old: str, new: str = "") -> None:
        advice = f"use {new} instead" if new else "it was never used, so remove it"
        warnings.append(f"{old}: old key; {advice}. Old keys are deprecated and will be removed in "
                        f"{DEPRECATED_REMOVAL}")

    if "resume_folder" in config:
        deprecated("resume_folder", "paths.resume_folder")
        old = config.pop("resume_folder")
        if (paths := table("paths")) is not None:
            paths.setdefault("resume_folder", old)
    if "user_profile" in config:
        old_profile = config.pop("user_profile")
        if not isinstance(old_profile, dict) or not old_profile:
            deprecated("user_profile", "profile")
            old_profile = {}
        for key in old_profile:
            deprecated(f"user_profile.{key}", "profile.current_agency" if key == "current_agency" else "")
        if "current_agency" in old_profile and (profile := table("profile")) is not None:
            profile.setdefault("current_agency", old_profile["current_agency"])
    filters = config.get("filters")
    if isinstance(filters, dict) and "current_agency_terms" in filters:
        deprecated("filters.current_agency_terms", "profile.current_agency_terms")
        old = filters.pop("current_agency_terms")
        if (profile := table("profile")) is not None:
            profile.setdefault("current_agency_terms", old)


def file_credential_errors(credentials: Any) -> list[str]:
    """USAJOBS credentials come only from the environment or the keychain. A value
    in the file's ``credentials`` block was accepted with a warning until 0.5 and
    is an error now; empty and placeholder values are still allowed. Never
    includes a credential value."""
    if credentials is None:
        return []
    if not isinstance(credentials, dict):
        return ["credentials: expected a table/object"]
    return [f"credentials.{key}: read only from environment variables or the keychain since 0.5; remove it from "
            f"the file and set {var}, or save it in the keychain with: usajobs-monitor credentials set {var}"
            for key, var in CREDENTIAL_ENV.items()
            if str(credentials.get(key) or "").strip() not in PLACEHOLDER_VALUES]


def validate_config(raw: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return ``(config_with_defaults, warnings)`` or raise ``ConfigError``.

    Credentials in the file are refused here; ``resolve_credentials`` looks up the
    real ones in the environment and the keychain.
    """
    if not isinstance(raw, Mapping):
        raise ConfigError(["(top level): expected a table/object"])
    config = copy.deepcopy(dict(raw))
    check = _Checker()
    _migrate_old_keys(config, check.warnings)

    check.unknown(config, "", {"version", "credentials", "paths", "profile", "search", "filters",
                               "eligibility", "report", "scoring", "delivery", "target", "ai"})
    if "version" in config and config["version"] != 1:
        check.error("version", "only version 1 is supported")
    check.errors += file_credential_errors(config.get("credentials"))

    paths = check.section(config, "paths")
    check.unknown(paths, "paths", {"reports_dir", "decisions_file", "resume_folder"})
    check.string(paths, "reports_dir", "paths", "reports")
    check.string(paths, "decisions_file", "paths", "job_decisions.csv")
    check.string(paths, "resume_folder", "paths", "")

    profile = check.section(config, "profile")
    check.unknown(profile, "profile", {"current_agency", "current_agency_terms", "current_salary"})
    check.string(profile, "current_agency", "profile", "")
    check.strings(profile, "current_agency_terms", "profile", [])
    check.number(profile, "current_salary", "profile", None)
    if type(profile.get("current_salary")) in (int, float) and profile["current_salary"] == 0:
        check.error("profile.current_salary", "expected your annual salary in dollars, above 0; leave it out to turn "
                    "the pay comparison off")

    search = check.section(config, "search")
    check.unknown(search, "search", {"locations", "radius_miles", "include_remote_jobs", "date_posted_days",
                                     "salary_query_floor", "target_role_keywords", "search_only_keywords",
                                     "role_title_terms", "target_job_series", "target_agencies",
                                     "search_by_series", "search_by_agency", "target_agency_codes"})
    check.strings(search, "locations", "search", None, required=True)
    check.number(search, "radius_miles", "search", 25, integer=True)
    check.boolean(search, "include_remote_jobs", "search", False)
    check.number(search, "date_posted_days", "search", DATE_POSTED_DAYS, integer=True)
    days = search.get("date_posted_days")
    if isinstance(days, int) and not isinstance(days, bool) and days > MAX_DATE_POSTED_DAYS:
        check.error("search.date_posted_days",
                    f"expected 0 to {MAX_DATE_POSTED_DAYS}, the range the USAJOBS search accepts")
    check.number(search, "salary_query_floor", "search", 0)
    check.strings(search, "target_role_keywords", "search", None, required=True)
    check.strings(search, "search_only_keywords", "search", [])
    check.strings(search, "role_title_terms", "search", [])
    series_hint = 'expected a 4-digit series like "0510"'
    check.strings(search, "target_job_series", "search", [], pattern=r"\d{4}", hint=series_hint)
    check.strings(search, "target_agencies", "search", [])
    _check_extra_searches(check, search)

    filters = check.section(config, "filters")
    _check_target(check, config, filters)
    check.unknown(filters, "filters", {"salary_upper_must_exceed", "near_miss_upper_salary_must_exceed",
                                       "near_miss_min_gs_grade", "min_gs_grade", "watch_list", "mismatch_terms",
                                       "mismatch_job_series", "excluded_job_series", "exclude_senior_executive",
                                       "excluded_pay_plans", "senior_executive_terms", "temporary_terms",
                                       "require_telework", "require_remote", "exclude_clearances", "max_travel",
                                       "supervisory", "hide_reposts_of_not_interested", "excluded_agencies",
                                       "current_agency"})
    check.number(filters, "salary_upper_must_exceed", "filters", 0)
    check.number(filters, "near_miss_upper_salary_must_exceed", "filters", 0)
    check.number(filters, "near_miss_min_gs_grade", "filters", None, integer=True)
    check.number(filters, "min_gs_grade", "filters", None, integer=True)
    check.strings(filters, "mismatch_terms", "filters", [])
    check.strings(filters, "mismatch_job_series", "filters", [], pattern=r"\d{4}", hint=series_hint)
    check.strings(filters, "excluded_job_series", "filters", [], pattern=r"\d{4}", hint=series_hint)
    # Off by default. Whole names as USAJOBS shows them; a trailing "*" matches any ending.
    check.strings(filters, "excluded_agencies", "filters", [], pattern=r".*[^\W_].*",
                  hint='expected a department or agency name such as "Department of the Navy"')
    check.boolean(filters, "exclude_senior_executive", "filters", True)
    check.strings(filters, "excluded_pay_plans", "filters", [], pattern=r"[A-Za-z]{2}",
                  hint="expected a two-letter pay plan code like \"EM\"")
    check.strings(filters, "senior_executive_terms", "filters", DEFAULT_SENIOR_EXECUTIVE_TERMS)
    check.strings(filters, "temporary_terms", "filters", DEFAULT_TEMPORARY_TERMS)
    _check_posting_details(check, filters, search)
    # Off by default: twins and re-posts are only marked, never hidden, unless you ask.
    check.boolean(filters, "hide_reposts_of_not_interested", "filters", False)
    watch = filters.get("watch_list")
    if watch is None:
        filters["watch_list"] = {}
    elif not isinstance(watch, dict):
        check.error("filters.watch_list", "expected a table/object with pay_plans and grades")
        filters["watch_list"] = {}
    else:
        check.unknown(watch, "filters.watch_list", {"pay_plans", "grades"})
        check.strings(watch, "pay_plans", "filters.watch_list", [])
        grades = watch.get("grades")
        if grades is None:
            watch["grades"] = []
        elif not isinstance(grades, list):
            check.error("filters.watch_list.grades", "expected a list of integers")
        else:
            for index, grade in enumerate(grades):
                if isinstance(grade, bool) or not (isinstance(grade, int) or (isinstance(grade, str) and grade.strip().isdigit())):
                    check.error(f"filters.watch_list.grades[{index}]", "expected an integer")
        if bool(watch.get("pay_plans")) != bool(watch.get("grades")):
            check.warnings.append("filters.watch_list: needs both pay_plans and grades; the watch list stays empty")
    _check_current_agency(check, filters, config)

    eligibility = check.section(config, "eligibility")
    check.unknown(eligibility, "eligibility", {"presets", "service", "has_competitive_status", "interchange_agency",
                                               "additional_hiring_paths"})
    _check_presets(check, eligibility)
    check.string(eligibility, "service", "eligibility", "none", choices=SERVICE_VALUES)
    check.boolean(eligibility, "has_competitive_status", "eligibility", False)
    check.string(eligibility, "interchange_agency", "eligibility", "")
    check.strings(eligibility, "additional_hiring_paths", "eligibility", [])
    from .presets import HIRING_PATHS
    for index, path in enumerate(eligibility.get("additional_hiring_paths") or []):
        if isinstance(path, str) and path.strip().casefold() not in HIRING_PATHS:
            check.warnings.append(f"eligibility.additional_hiring_paths[{index}]: \"{path}\" is not a USAJOBS "
                                  "hiring path code (" + ", ".join(HIRING_PATHS) + "), so it never matches")

    report = check.section(config, "report")
    check.unknown(report, "report", {"title", "formats", "closing_soon_days", "applications", "keep_runs",
                                     "application_status", "save_announcements"})
    check.string(report, "title", "report", DEFAULT_REPORT_TITLE)
    if isinstance(report.get("title"), str) and not report["title"].strip():
        report["title"] = DEFAULT_REPORT_TITLE  # a blank title would leave the reports with no heading
    check.number(report, "closing_soon_days", "report", CLOSING_SOON_DAYS, integer=True)
    check.boolean(report, "applications", "report", True)
    check.number(report, "keep_runs", "report", KEEP_RUNS, integer=True)
    check.boolean(report, "application_status", "report", True)
    check.boolean(report, "save_announcements", "report", True)
    days = report.get("closing_soon_days")
    if isinstance(days, int) and not isinstance(days, bool) and not 1 <= days <= 14:
        check.error("report.closing_soon_days", "expected 1 to 14")
    if report.get("formats") is None:
        check.warnings.append(f'report.formats: not set, so {" and ".join(DEFAULT_REPORT_FORMATS)} are used for now. '
                              f'Set it explicitly: {json.dumps(list(DEFAULT_REPORT_FORMATS))} keeps these reports; '
                              f'the default changes to ["html", "csv"] in {DEPRECATED_REMOVAL}')
    check.strings(report, "formats", "report", list(DEFAULT_REPORT_FORMATS))
    formats = report.get("formats")
    if isinstance(formats, list) and all(isinstance(f, str) for f in formats):
        report["formats"] = formats = list(dict.fromkeys(f.strip().lower() for f in formats))
        if not formats:
            check.error("report.formats", "must name at least one of " + ", ".join(REPORT_FORMATS))
        for index, name in enumerate(formats):
            if name not in REPORT_FORMATS:
                check.error(f"report.formats[{index}]", "expected one of " + ", ".join(f'"{f}"' for f in REPORT_FORMATS))

    scoring = check.section(config, "scoring")
    check.unknown(scoring, "scoring", set(DEFAULT_SCORING))
    for key, default in DEFAULT_SCORING.items():
        check.number(scoring, key, "scoring", default)

    _check_delivery(check, config)
    _check_ai(check, config)

    if check.errors:
        raise ConfigError(check.errors)
    return config, check.warnings


def _check_posting_details(check: _Checker, filters: dict[str, Any], search: dict[str, Any]) -> None:
    """The optional telework, remote, clearance, travel and supervisory filters, all off by default.
    ``max_travel`` is stored as the USAJOBS category's own spelling."""
    check.boolean(filters, "require_telework", "filters", False)
    check.boolean(filters, "require_remote", "filters", False)
    check.strings(filters, "exclude_clearances", "filters", [], pattern=r"\S.*",
                  hint='expected clearance wording such as "Top Secret"')
    check.string(filters, "supervisory", "filters", "any", choices=SUPERVISORY_CHOICES)
    travel = filters.get("max_travel")
    if travel is None or travel == "":
        filters["max_travel"] = ""
    else:
        wanted = " ".join(travel.split()).casefold() if isinstance(travel, str) else None
        label = next((level for level in TRAVEL_LEVELS if level.casefold() == wanted), None)
        if label is None:
            check.error("filters.max_travel", "expected one of " + ", ".join(f'"{level}"' for level in TRAVEL_LEVELS))
        else:
            filters["max_travel"] = label
    if filters.get("require_remote") is True and search.get("include_remote_jobs") is False:
        check.warnings.append("filters.require_remote: search.include_remote_jobs is off, so only the remote jobs "
                              "your location searches happen to return can match")


def _check_current_agency(check: _Checker, filters: dict[str, Any], config: dict[str, Any]) -> None:
    """The optional own-agency rule: GS-scale postings at your current agency from ``min_grade`` up
    stay on the watch list whatever they pay. Off by default."""
    own = filters.get("current_agency")
    if own is None:
        filters["current_agency"] = {}
        return
    if not isinstance(own, dict):
        check.error("filters.current_agency", "expected a table/object with min_grade and job_series")
        filters["current_agency"] = {}
        return
    path = "filters.current_agency"
    check.unknown(own, path, {"min_grade", "job_series"})
    check.number(own, "min_grade", path, None, integer=True)
    grade = own.get("min_grade")
    if isinstance(grade, int) and not isinstance(grade, bool) and (grade == 0 or grade > 15):
        check.error(f"{path}.min_grade", "expected a GS grade, 1 to 15")
    check.strings(own, "job_series", path, [], pattern=r"\d{4}", hint='expected a 4-digit series like "0510"')
    if grade is None:
        if own["job_series"]:
            check.warnings.append(f"{path}: needs min_grade; the rule stays off")
    elif not (config.get("profile") or {}).get("current_agency_terms"):
        check.warnings.append(f"{path}: profile.current_agency_terms is empty, so no posting counts as your agency's")


def _check_extra_searches(check: _Checker, search: dict[str, Any]) -> None:
    """The optional searches by job series and by agency code. Both are off by default."""
    check.boolean(search, "search_by_series", "search", False)
    check.boolean(search, "search_by_agency", "search", False)
    check.strings(search, "target_agency_codes", "search", [], pattern=r"[A-Za-z0-9]{2,8}",
                  hint="expected a USAJOBS organization code (2 to 8 letters and digits), not an agency name; "
                       "docs/CONFIG_REFERENCE.md says where to look codes up")
    if search.get("search_by_series") is True and not search.get("target_job_series"):
        check.warnings.append("search.search_by_series: target_job_series is empty, so no job series searches run")
    if search.get("search_by_agency") is True and not search.get("target_agency_codes"):
        check.warnings.append("search.search_by_agency: target_agency_codes is empty, so no agency searches run. "
                              "They need USAJOBS organization codes, not the names in target_agencies; "
                              "docs/CONFIG_REFERENCE.md says where to look them up")


def _check_presets(check: _Checker, eligibility: dict[str, Any]) -> None:
    """Fill ``[eligibility]`` from ``presets``. Keys set in the file win."""
    from .presets import PRESETS, apply_presets

    names = eligibility.get("presets")
    if names is None:
        eligibility.pop("presets", None)
        return
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        check.error("eligibility.presets", "expected a list of preset names")
        eligibility.pop("presets")
        return
    clean = []
    for index, name in enumerate(names):
        key = str(name).strip().lower().replace("_", "-") if isinstance(name, str) else ""
        if key not in PRESETS:
            check.error(f"eligibility.presets[{index}]", "expected one of " + ", ".join(f'"{p}"' for p in PRESETS))
        elif key not in clean:
            clean.append(key)
    eligibility["presets"] = clean
    if len(clean) == len(names):
        eligibility["resolved_presets"] = apply_presets(clean, eligibility)


def _check_target(check: _Checker, config: dict[str, Any], filters: dict[str, Any]) -> None:
    """Turn ``[target]`` (a GS grade plus an OPM locality) into the dollar and grade
    floors in ``[filters]``. Only keys missing from ``[filters]`` are filled in, so
    hand-entered floors keep working exactly as before."""
    if config.get("target") is None:
        config.pop("target", None)
        return
    target = check.section(config, "target")
    check.unknown(target, "target", {"pay_plan", "grade", "locality", "year", "match"})
    check.string(target, "pay_plan", "target", "GS", choices=("GS",))
    check.string(target, "locality", "target")
    check.string(target, "match", "target", "at_grade", choices=TARGET_MATCH_MODES)
    from .paytables import MAX_GRADE, available_years, load_table

    grade = target.get("grade")
    if grade is None:
        check.error("target.grade", "required: a GS grade from 1 to 15")
    elif isinstance(grade, bool) or not isinstance(grade, int) or not 1 <= grade <= MAX_GRADE:
        check.error("target.grade", "expected a GS grade from 1 to 15")
    years = available_years()
    year = target.get("year")
    if year is None:
        target["year"] = year = years[-1]
        if datetime.date.today().year > year:
            check.warnings.append(f"target.year: no {datetime.date.today().year} pay table is bundled yet; "
                                  f"using {year}. Set target.year to silence this.")
    elif isinstance(year, bool) or not isinstance(year, int) or year not in years:
        check.error("target.year", "expected a bundled pay table year: " + ", ".join(map(str, years)))
    if any(e.startswith("target.") for e in check.errors):
        return
    table = load_table(year)
    try:
        code = table.find_locality(target["locality"])
    except LookupError as exc:
        check.error("target.locality", str(exc))
        return

    cap_minus_one = table.pay_cap - 1
    if target["match"] == "above_grade":
        # Matches pay more than the target grade can; target-grade GS postings
        # that fail only on pay go to the watch list.
        derived = {
            "salary_upper_must_exceed": table.top_of_grade(grade, code),
            "near_miss_upper_salary_must_exceed": table.top_of_grade(grade - 1, code),
            "near_miss_min_gs_grade": grade,
            "watch_list": {"pay_plans": ["GS", "GG"], "grades": [grade]},
        }
    else:
        # Matches reach the target grade: GS-scale postings by grade, other pay
        # plans by paying more than the top of the grade below. The pay cap can
        # flatten adjacent grades, so a floor never reaches the cap itself.
        derived = {
            "salary_upper_must_exceed": min(table.top_of_grade(grade - 1, code), cap_minus_one),
            "min_gs_grade": grade,
            "near_miss_upper_salary_must_exceed": min(table.top_of_grade(grade - 2, code), cap_minus_one),
            "near_miss_min_gs_grade": grade - 1 if grade > 1 else None,
        }
    applied = {}
    for key, value in derived.items():
        if filters.get(key) is None:
            filters[key] = copy.deepcopy(value)
            applied[key] = value
    target["resolved"] = {"locality_code": code, "locality_name": table.localities[code].name,
                          "pay_cap": table.pay_cap, "applied": applied,
                          "overridden": sorted(set(derived) - set(applied))}


def target_label(config: Mapping[str, Any]) -> str | None:
    """'GS-15 in Washington-Baltimore-Arlington, DC-MD-VA-WV-PA (2026 OPM pay table)', or None."""
    target = config.get("target") or {}
    resolved = target.get("resolved")
    if not resolved:
        return None
    return (f"{target['pay_plan']}-{target['grade']} in {resolved['locality_name']} "
            f"({target['year']} OPM pay table)")


def _check_delivery(check: _Checker, config: dict[str, Any]) -> None:
    """Types and defaults only. Addresses and secrets are checked at send time,
    after environment overrides, by ``delivery.check_channels``."""
    delivery = check.section(config, "delivery")
    check.unknown(delivery, "delivery", {"notify_on_failure", "max_attempts", "timeout_seconds",
                                         "max_items", "near_misses", "hide_fit_levels", *DELIVERY_CHANNELS})
    check.boolean(delivery, "notify_on_failure", "delivery", True)
    check.string(delivery, "near_misses", "delivery", "new", choices=("new", "all"))
    # Messages leave out postings the AI rated at these levels; the reports keep them.
    check.strings(delivery, "hide_fit_levels", "delivery", [])
    levels = delivery["hide_fit_levels"]
    for index, level in enumerate(levels if isinstance(levels, list) else []):
        if isinstance(level, str) and level not in AI_FIT_LEVELS:
            check.error(f"delivery.hide_fit_levels[{index}]",
                        "expected one of " + ", ".join(f'"{name}"' for name in AI_FIT_LEVELS))
    for key, default, low, high in (("max_attempts", 3, 1, 5), ("timeout_seconds", 30, 1, 120),
                                    ("max_items", 5, 1, 25)):
        check.number(delivery, key, "delivery", default, integer=True)
        value = delivery.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and not low <= value <= high:
            check.error(f"delivery.{key}", f"expected {low} to {high}")

    for name in DELIVERY_CHANNELS:
        if delivery.get(name) is None:
            continue
        path = f"delivery.{name}"
        channel = check.section(delivery, name)
        secret_keys = {key.removesuffix("_env") for key in DELIVERY_SECRET_ENV[name]}
        for key in secret_keys & set(channel):
            env_key = f"{key}_env"
            check.error(f"{path}.{key}", "secrets are read only from environment variables or the keychain; remove it and set "
                        + str(channel.get(env_key) or DELIVERY_SECRET_ENV[name][env_key]))
            del channel[key]
        known = {"enabled", *DELIVERY_SECRET_ENV[name]}
        if name == "email":
            known |= {"smtp_host", "smtp_port", "security", "username", "from_address", "to_addresses",
                      "attach_reports"}
        if name == "ntfy":
            known |= {"server", "priority"}
        check.unknown(channel, path, known - secret_keys)
        check.boolean(channel, "enabled", path, True)
        for env_key, default in DELIVERY_SECRET_ENV[name].items():
            check.string(channel, env_key, path, default)
            if isinstance(channel.get(env_key), str) and not keychain.NAME_PATTERN.fullmatch(channel[env_key]):
                check.error(f"{path}.{env_key}", "expected an environment variable name like USAJOBS_SMTP_PASSWORD")
        if name == "email":
            check.string(channel, "security", path, "ssl", choices=tuple(SMTP_SECURITY))
            check.string(channel, "smtp_host", path, "")
            check.number(channel, "smtp_port", path, SMTP_SECURITY.get(channel.get("security"), 465), integer=True)
            port = channel.get("smtp_port")
            if isinstance(port, int) and not isinstance(port, bool) and not 1 <= port <= 65535:
                check.error(f"{path}.smtp_port", "expected 1 to 65535")
            check.string(channel, "username", path, "")
            check.string(channel, "from_address", path, "")
            check.strings(channel, "to_addresses", path, [])
            check.boolean(channel, "attach_reports", path, True)
        if name == "ntfy":
            check.string(channel, "server", path, "https://ntfy.sh")
            check.number(channel, "priority", path, 3, integer=True)
            priority = channel.get("priority")
            if isinstance(priority, int) and not isinstance(priority, bool) and not 1 <= priority <= 5:
                check.error(f"{path}.priority", "expected 1 to 5")


def _check_ai(check: _Checker, config: dict[str, Any]) -> None:
    """Types and defaults for the optional AI add-on. Nothing is sent anywhere
    unless ``send_resume`` is true; the API key is read only from the environment
    or the keychain."""
    ai = check.section(config, "ai")
    path = "ai"
    if "api_key" in ai:
        check.error("ai.api_key", "secrets are read only from environment variables or the keychain; remove it and set "
                    + str(ai.get("api_key_env") or DEFAULT_AI_KEY_ENV))
        del ai["api_key"]
    check.unknown(ai, path, {"provider", "model", "effort", "api_key_env", "command", "resume", "resume_choice",
                             "resume_rules", "resume_is_master", "send_resume", "fit_notes", "rank", "lists",
                             "max_jobs", "timeout_seconds", "base_url", "response_format"})
    check.string(ai, "provider", path, "anthropic")
    provider = ai.get("provider")
    if isinstance(provider, str) and provider not in AI_PROVIDERS:
        if not re.fullmatch(AI_PROVIDER_PATH, provider):
            check.error("ai.provider", "expected " + ", ".join(f'"{name}"' for name in AI_PROVIDERS)
                        + ', or "package.module:factory"')
        else:
            check.warnings.append(f'ai.provider: Python factory providers ("package.module:factory") are deprecated '
                                  f'and will be removed in {DEPRECATED_REMOVAL}; use provider = "command" with a '
                                  "program that reads the prompt on standard input and prints the answer "
                                  "(docs/AI.md, option 7)")
    # The Claude API needs a model; the command-line tools use their own default unless one is set.
    check.string(ai, "model", path, DEFAULT_AI_MODEL if provider == "anthropic" else "")
    model = ai.get("model")
    if provider == "openai" and isinstance(model, str) and not re.fullmatch(AI_MODEL_NAME, model):
        check.error("ai.model", 'required with provider = "openai": the model name the server knows, for example '
                    '"gpt-5", "gemini-flash-latest" or "qwen3-8b"' if not model else
                    "expected a model name such as gpt-5 or llama3.1")
    if provider in AI_PRESETS and isinstance(model, str):
        if not model and not AI_PRESETS[provider]["model_flag"]:
            check.error("ai.model", f'required with provider = "{provider}": the model to run, for example "llama3.1"')
        elif model and not re.fullmatch(AI_MODEL_NAME, model):
            check.error("ai.model", "expected a model name such as gpt-5 or llama3.1")
    if provider in AI_PRESETS and ai.get("command"):
        check.error("ai.command", f'not used with provider = "{provider}"; use provider = "command" to run your own '
                    "command line")
    if provider == "openai":
        _check_openai(check, ai)
    else:
        for key in ("base_url", "response_format"):
            if ai.get(key):
                check.error(f"ai.{key}", 'only used with provider = "openai"')
        check.string(ai, "base_url", path, "")
        check.string(ai, "response_format", path, "")
        check.string(ai, "effort", path, "medium", choices=AI_EFFORTS)
        check.string(ai, "api_key_env", path, DEFAULT_AI_KEY_ENV)
    if isinstance(ai.get("api_key_env"), str) and ai["api_key_env"] and not keychain.NAME_PATTERN.fullmatch(ai["api_key_env"]):
        check.error("ai.api_key_env", "expected an environment variable name like ANTHROPIC_API_KEY")
    check.strings(ai, "command", path, [])
    if provider == "command" and not ai.get("command"):
        check.error("ai.command", 'required with provider = "command": the program and its arguments, as a list')
    check.string(ai, "resume", path, "")
    check.string(ai, "resume_choice", path, "all", choices=AI_RESUME_CHOICES)
    rules = ai.setdefault("resume_rules", {})
    if not isinstance(rules, dict):
        check.error("ai.resume_rules", 'expected a table: a resume version\'s name = ["0501", "budget", ...]')
        ai["resume_rules"] = {}
    for name in list(rules):
        check.strings(rules, name, "ai.resume_rules", [])
    if rules and ai.get("resume_choice") != "match":
        check.warnings.append('ai.resume_rules: used only with ai.resume_choice = "match"; ignored until then')
    check.boolean(ai, "resume_is_master", path, False)
    check.boolean(ai, "send_resume", path, False)
    check.boolean(ai, "fit_notes", path, False)
    check.boolean(ai, "rank", path, False)
    check.strings(ai, "lists", path, ["matches", "watch_list"])
    for index, name in enumerate(ai.get("lists") or []):
        if isinstance(name, str) and name not in AI_LISTS:
            check.error(f"ai.lists[{index}]", "expected one of " + ", ".join(f'"{n}"' for n in AI_LISTS))
    for key, default, low, high in (("max_jobs", 10, 1, 50), ("timeout_seconds", 120, 5, 900)):
        check.number(ai, key, path, default, integer=True)
        value = ai.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and not low <= value <= high:
            check.error(f"ai.{key}", f"expected {low} to {high}")
    if isinstance(provider, str) and ai_provider_allowance(ai) and not ai_provider_allowed(ai, os.environ):
        check.warnings.append(ai_provider_hint(ai) + "; until then runs skip fit notes and the fit command refuses")
    if provider == "command":
        check.warnings += claude_command_warnings([str(part) for part in ai.get("command") or []])
    if ai.get("fit_notes") is True and ai.get("send_resume") is not True:
        check.warnings.append("ai.fit_notes: needs ai.send_resume = true before your resume is sent to the "
                              "AI provider; runs skip fit notes until then")
    if ai.get("rank") is True and ai.get("fit_notes") is not True:
        check.warnings.append("ai.rank: needs ai.fit_notes = true; lists keep their usual order until then")
    if config["delivery"].get("hide_fit_levels") and ai.get("fit_notes") is not True:
        check.warnings.append("delivery.hide_fit_levels: postings get a fit level only with ai.fit_notes = true; "
                              "messages list every posting until then")


def _check_openai(check: _Checker, ai: dict[str, Any]) -> None:
    """``base_url``, key and output format for the OpenAI-compatible provider."""
    check.string(ai, "base_url", "ai", OPENAI_DEFAULT_URL)
    host = ""
    if isinstance(ai.get("base_url"), str):
        ai["base_url"] = ai["base_url"].strip().rstrip("/")
        problem = openai_url_problem(ai["base_url"])
        if problem:
            check.error("ai.base_url", problem)
        else:
            host = openai_host(ai["base_url"])
    check.string(ai, "response_format", "ai", "json_schema", choices=OPENAI_FORMATS)
    # Sent as reasoning_effort only when set: models without reasoning reject it.
    check.string(ai, "effort", "ai", "", choices=AI_EFFORTS)
    check.string(ai, "api_key_env", "ai", OPENAI_KNOWN_HOSTS.get(host, ""))
    if host and not ai.get("api_key_env") and not openai_is_local(host):
        check.error("ai.api_key_env", f"required with base_url on {host}: the environment variable (or keychain "
                    "entry) that holds its API key")


def openai_host(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def openai_is_local(host: str) -> bool:
    if host in OPENAI_LOCAL_HOSTS or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def openai_url_problem(url: str) -> str:
    """Why ``url`` can't be ``ai.base_url``, or "" when it can."""
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return "expected a URL such as https://api.openai.com/v1"
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host:
        return "expected a URL such as https://api.openai.com/v1"
    if parts.username or parts.password or parts.query or parts.fragment:
        return "expected a plain URL with no user name, password, ?query or #fragment; the key comes from api_key_env"
    if parts.scheme == "http" and not openai_is_local(host):
        return ("plain http is only allowed for a server on this computer (localhost); use https, which keeps "
                "your resume and API key private on the way")
    return ""


CLAUDE_SAFE_FLAGS = ("--tools", "--strict-mcp-config", "--no-session-persistence")


def claude_command_warnings(command: list[str]) -> list[str]:
    """Claude Code as the command provider: without these flags it can run tools on
    this computer while reading posting text from the internet, and it saves a
    transcript (with the resume) for every posting."""
    if not command or Path(command[0]).name.lower() not in ("claude", "claude.exe"):
        return []
    missing = [flag for flag in CLAUDE_SAFE_FLAGS if flag not in command]
    if "--tools" in command and command[command.index("--tools") + 1:command.index("--tools") + 2] != [""]:
        missing.insert(0, '--tools ""')
    if not missing:
        return []
    return ["ai.command runs Claude Code without " + ", ".join(missing) + '; add "--tools", "", '
            '"--strict-mcp-config", "--no-session-persistence" so it gets no tools or MCP servers and saves '
            "no transcripts (see the README)"]


def ai_preset_command(ai: Mapping[str, Any]) -> list[str]:
    """The command line a preset provider runs, with ``ai.model`` filled in."""
    preset = AI_PRESETS[str(ai["provider"])]
    model = str(ai.get("model") or "")
    args = [model if arg == "{model}" else arg for arg in preset["args"]]
    if model and preset["model_flag"]:
        # In one argument, so the name can't be read as a separate flag. Before a
        # trailing "-" (read the prompt from standard input), which ends the options.
        at = len(args) - 1 if args[-1:] == ["-"] else len(args)
        args.insert(at, f"{preset['model_flag']}={model}")
    return [preset["program"], *args]


def ai_provider_allowance(ai: Mapping[str, Any]) -> str:
    """The value ``USAJOBS_ALLOW_AI_PROVIDER`` must list before this provider runs, or ""
    for the built-in ``anthropic`` provider, which runs no local code, and for
    ``openai`` with a known service or a server on this computer."""
    provider = str(ai.get("provider") or "anthropic")
    if provider == "anthropic":
        return ""
    if provider == "openai":
        # Runs nothing here, but the profile picks the server, so an unknown one
        # must be allowed before it gets your resume and API key.
        url = str(ai.get("base_url") or OPENAI_DEFAULT_URL).rstrip("/")
        host = openai_host(url)
        return "" if host in OPENAI_KNOWN_HOSTS or openai_is_local(host) else url
    if provider == "command":
        # The whole command line, not just the program: allowing "python3" for one
        # setup must not let another profile run "python3 -c ...".
        command = [str(part) for part in ai.get("command") or []]
        return shlex.join(command) if command else "command"
    return provider


def ai_provider_allowed(ai: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    needed = ai_provider_allowance(ai)
    if not needed:
        return True
    value = str(env.get(AI_ALLOW_ENV) or "").strip()
    # One exact value, or several separated by commas. The whole value is checked
    # first so a single command line that contains a comma still works.
    return needed == value or needed in {item.strip() for item in value.split(",")}


def ai_provider_hint(ai: Mapping[str, Any]) -> str:
    needed = ai_provider_allowance(ai)
    provider = ai.get("provider")
    if provider == "openai":
        what = f"send your resume and API key to {openai_host(needed)}, which is not a known AI service"
    elif provider in AI_PRESETS:
        what = f"run {AI_PRESETS[str(provider)]['program']}, an AI tool on this computer"
    else:
        what = f"run {needed}" if provider == "command" else f"import and call {needed}"
    return (f"ai.provider would {what}. A profile can't do that by itself: if you trust it, set "
            f"{AI_ALLOW_ENV}={shlex.quote(needed)} in the environment (comma-separate several)")


def resolve_credentials(config: dict[str, Any], env: Mapping[str, str] | None = None) -> None:
    """Put credentials into ``config["credentials"]`` from the environment, then
    the keychain. Never from the file: ``file_credential_errors`` refuses that.

    Never includes a credential value in any message.
    """
    env = keychain.environment() if env is None else env
    errors = file_credential_errors(config.get("credentials"))
    if errors:
        raise ConfigError(errors)
    resolved = {}
    for key, var in CREDENTIAL_ENV.items():
        value = str(env.get(var) or "").strip()
        if value in PLACEHOLDER_VALUES:
            errors.append(f"credentials.{key}: missing; set the {var} environment variable"
                          + keychain.missing_hint(env, var))
        resolved[key] = value
    if errors:
        raise ConfigError(errors)
    config["credentials"] = resolved


def read_config_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError([f"{path}: config file not found. Copy examples/usajobs-monitor.example.toml and edit it."])
    data = path.read_bytes()
    try:
        if path.suffix.lower() == ".toml":
            import tomllib
            return tomllib.loads(data.decode("utf-8"))
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        # tomllib and json errors carry line/column but not file contents.
        raise ConfigError([f"{path.name}: could not parse ({type(exc).__name__}: {exc})"]) from None


def load_settings(path: Path | str, env: Mapping[str, str] | None = None, *,
                  require_credentials: bool = True, raw: Mapping[str, Any] | None = None) -> Settings:
    """Load ``path`` (or an already-parsed ``raw`` mapping that lives at ``path``)."""
    config_path = Path(path).expanduser().resolve()
    config, warnings = validate_config(read_config_file(config_path) if raw is None else raw)
    if require_credentials:
        resolve_credentials(config, env)
    base = config_path.parent

    def resolve(value: str) -> Path:
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else base / candidate

    paths = config["paths"]
    return Settings(
        config=config,
        config_path=config_path,
        reports_dir=resolve(paths["reports_dir"]),
        decisions_path=resolve(paths["decisions_file"]),
        resume_folder=resolve(paths["resume_folder"]) if paths["resume_folder"] else None,
        warnings=warnings,
        ai_resume=resolve(config["ai"]["resume"]) if config["ai"]["resume"] else None,
    )


def current_agency_terms(config: Mapping[str, Any]) -> list[str]:
    return list(config["profile"]["current_agency_terms"])


def current_salary(config: Mapping[str, Any]) -> float | None:
    """Your annual salary from ``profile.current_salary``, or None when the pay comparison is off."""
    return (config.get("profile") or {}).get("current_salary") or None


def scoring(config: Mapping[str, Any]) -> dict[str, float]:
    return dict(config["scoring"])
