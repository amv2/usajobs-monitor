# usajobs-monitor config reference

Template: [examples/usajobs-monitor.example.toml](../examples/usajobs-monitor.example.toml). Worked example: [profiles/financial-management-dc.toml](../profiles/financial-management-dc.toml)

## Format

- **TOML** (`usajobs-monitor.toml`). Python 3.11+ reads it with the built-in `tomllib`, so there is no new dependency, and users get comments in their config.
- **JSON** with the same keys is also accepted, so an existing `usajobs_config.json` keeps working (see "Old keys" below).
- Pick a file with `--config PATH`, or a saved profile with `--profile NAME` (a file in the profiles folder; see the README's "Several profiles"). Default: `./usajobs-monitor.toml`, or your only saved profile when that file doesn't exist.
- `usajobs-monitor init` writes a new profile by asking questions.
- `usajobs-monitor check-config` validates the file and reports errors by path (for example `filters.watch_list.grades[0]: expected an integer`). Unknown keys produce a warning.

## How a posting is sorted

1. **Fetch**: every `target_role_keywords` + `search_only_keywords` entry is searched in every location (plus remote if enabled), above `salary_query_floor`.
2. **Review**: each posting collects zero or more failure reasons.
3. **Match**: no reasons.
4. **Watch list**: the *only* reason is pay, and the posting's grade range includes a `watch_list` grade at a `watch_list` pay plan.
5. **Near miss**: failed only on pay, eligibility route, or appointment type, and clears the near-miss pay and grade floors. Any **hard-no** reason (mismatch, executive, excluded series, another agency's internal posting, no role signal) keeps it off this list.
6. **Hidden**: anything marked `not_interested`, `rejected`, `withdrawn` or `cancelled` in the decisions file, whatever its list.

## Credentials (environment or keychain)

| Variable | Meaning |
|---|---|
| `USAJOBS_EMAIL` | The email you registered with USAJOBS. Sent as the `User-Agent` header, as the API requires. |
| `USAJOBS_API_KEY` | Your key from developer.usajobs.gov. |

A `[credentials]` block in the file still works for backward compatibility; `check-config` warns when it is used, and the environment variables win if both exist.

With the optional extra (`pip install "usajobs-monitor[keyring]"`), any credential or delivery secret can instead live in the OS keychain under the same variable name: `usajobs-monitor credentials set USAJOBS_API_KEY`. The order is environment variable, then keychain, then the file's `[credentials]` block. Keychain entries use the service `usajobs-monitor` and the variable name as the account; a custom `password_env` (or other `*_env`) name is looked up under that name. `USAJOBS_KEYRING=0` turns keychain lookups off. `usajobs-monitor credentials status --config PATH` shows where each value comes from without printing it.

## `[paths]`

| Key | Default | Meaning |
|---|---|---|
| `reports_dir` | `"reports"` | Where the reports (see `report.formats`), `usajobs_last_run.json` and run history go. |
| `decisions_file` | `"job_decisions.csv"` | Your decisions by control number. `applied`, `interview` and `offer` are applications in progress and `watching` is a job you're keeping an eye on; all four are flagged on every run. `not_interested`, `rejected`, `withdrawn` and `cancelled` (the agency cancelled the posting) postings are hidden on every run. Columns: `control_number,status,note`, plus `title`, `agency`, `applied_on` (the day you applied, kept through later status changes) and `decided_on` (the day of the latest change), which `usajobs-monitor decide` fills in and adds to the file if they're missing. Other columns are kept. A row marked `applied` with no `applied_on` uses its `decided_on`. Changing a status without a new note keeps the old note. `usajobs-monitor decide` with no arguments lists active applications with days waiting and marks any with no update in 30 days. |
| `resume_folder` | `""` | Optional. PDFs found here are listed in the briefing. |

Relative paths resolve against the config file's folder, not the current directory.

## `[profile]`

| Key | Default | Meaning |
|---|---|---|
| `current_agency` | `""` | Your current agency's name, used in report wording ("potential interchange route from …"). |
| `current_agency_terms` | `[]` | Names and acronyms that identify your agency in a posting. Internal postings ("fed-internal-search") from your agency count as eligible; from any other agency they are a hard no. |

## `[search]`

| Key | Default | Meaning |
|---|---|---|
| `locations` | required | USAJOBS location names, for example `"Arlington, Virginia"`. |
| `radius_miles` | `25` | Search radius around each location. |
| `include_remote_jobs` | `false` | Also run each keyword as a remote-only search. |
| `date_posted_days` | `14` | Only postings opened in the last N days. Match it to how often you run. |
| `salary_query_floor` | `0` | Minimum salary sent to the API. Cuts download volume; the real pay rule is in `[filters]`. |
| `target_role_keywords` | required | Searched, and each one found in a posting's text adds to its score. |
| `search_only_keywords` | `[]` | Searched only. Not relevance signals, because phrases like "human capital" appear in application boilerplate. |
| `role_title_terms` | `[]` | Words in the title that mark a relevant role. Strongest signal. |
| `target_job_series` | `[]` | Occupational series (4 digits, as strings) that mark a relevant role. |
| `target_agencies` | `[]` | Agencies to rank higher. Not a filter, and not a role signal on its own. |

Keywords, title terms and the exclusion phrases in `[filters]` match whole words, ignoring case and spacing: `finance` matches "Finance Officer" but not "Refinance", and a plural *s* is fine. End a term with `*` to match any ending (`financ*` matches finance and financial).

A posting with no title term, no target series and no target keyword fails with "no target role signal" (hard no).

## `[target]`

Optional. Computes the pay floors in `[filters]` from OPM's General Schedule table for one grade and locality pay area, so you don't type dollar figures. Only floors you leave out of `[filters]` are filled in. `check-config` prints the values it used.

| Key | Default | Meaning |
|---|---|---|
| `grade` | required | GS grade, 1 to 15. |
| `locality` | required | OPM locality pay area: a code (`"DCB"`, `"RUS"`), the full name, or words that identify one area (`"Seattle"`, `"Washington, DC"`). `usajobs-monitor pay-table` lists them. An ambiguous name like `"San"` is an error that lists the candidates. |
| `match` | `"at_grade"` | `at_grade` or `above_grade`; see below. |
| `year` | newest bundled | Pay table year. Bundled: 2026. Leaving it out follows new tables as they ship; `check-config` warns when the calendar year has no table yet. |
| `pay_plan` | `"GS"` | Only `GS` is supported. |

What it fills in, with `top(g)` = step 10 of grade *g* in your area, after the pay cap (`top(0)` = 0):

| Key | `at_grade` | `above_grade` |
|---|---|---|
| `salary_upper_must_exceed` | `top(grade − 1)`, at most cap − 1 | `top(grade)` |
| `min_gs_grade` | `grade` | not set |
| `near_miss_upper_salary_must_exceed` | `top(grade − 2)`, at most cap − 1 | `top(grade − 1)` |
| `near_miss_min_gs_grade` | `grade − 1` | `grade` |
| `watch_list` | not set | `pay_plans = ["GS", "GG"]`, `grades = [grade]` |

The cap − 1 limit matters where the cap flattens grades: in San Francisco GS-14 step 10 is already $197,200, so a floor of exactly the cap would shut out GS-15 postings. `grade = 15`, `locality = "DCB"`, `match = "above_grade"` reproduces the original hand-typed floors (197,200, 187,093, grade 15, GS/GG-15 watch list).

Rates are base × (1 + locality %), rounded to the nearest dollar, capped at Executive Schedule level IV, which is how OPM builds its tables. Sources for each year are listed inside `src/usajobs_monitor/paytables/gs-<year>.json` and printed by `pay-table`. 2026: [Executive Order 14368](https://public-inspection.federalregister.gov/2025-23844.pdf) Schedules 1, 5 and 9, checked against OPM's [2026 GS tables](https://www.opm.gov/policy-data-oversight/pay-leave/salaries-wages/2026/general-schedule/).

**Adding a year:** copy the newest `gs-<year>.json`, replace `year`, `effective`, `sources`, `pay_cap`, the `base` table (the Executive Order's Schedule 1) and each `percent` (Schedule 9; codes and names come from OPM's locality table list), then add a few published rows to `tests/test_paytables.py`.

## `[filters]`

**Salary and grade**

| Key | Default | Meaning |
|---|---|---|
| `salary_upper_must_exceed` | `0` | A match's posted *upper* salary must be above this. The GS pay cap (197,200 in 2026) shows only roles paying above GS-15. Hourly, biweekly and other rates are converted to annual pay first (2,087 hours a year). A posting with no salary listed fails this rule as "salary not posted", so it can still be a near miss or on the watch list; with `0` it passes. |
| `near_miss_upper_salary_must_exceed` | `0` | Near misses must top out above this. `0` turns the floor off. |
| `near_miss_min_gs_grade` | none | For GS-scale postings (GS, GG, GM, GL), the top grade must reach this for a near miss. Other pay plans are judged by pay alone. |
| `min_gs_grade` | none | For GS-scale postings, the top grade must reach this for a match. A posting below it fails the pay rule ("top grade GS-14 is below GS-15"), so it can still be a near miss or on the watch list. Other pay plans are judged by `salary_upper_must_exceed` alone. |
| `watch_list.pay_plans` | `[]` | Pay plans for the watch list, for example `["GS", "GG"]`. |
| `watch_list.grades` | `[]` | Grades for the watch list. A posting qualifies when its grade range includes one. Empty `watch_list` = no watch list. |

Every key in this table except `watch_list` under `at_grade` can come from `[target]` instead; a value you set here always wins.

**Exclusions** (all hard no)

| Key | Default | Meaning |
|---|---|---|
| `mismatch_terms` | `[]` | Whole words in the **title** that mark the wrong occupation (`nurse` also catches `nurses`). Announcement text is ignored, so boilerplate like "from doctors to nurses" does not exclude a budget job. |
| `mismatch_job_series` | `[]` | Any of these series on the posting excludes it. |
| `excluded_job_series` | `[]` | Excluded only when **every** series on the posting is in this list, so a posting that also hires under one of your series survives. |
| `exclude_senior_executive` | `true` | Drop SES and its equivalents (ES, SL, ST, IE, EP, EX, SN, FT, FB, FX, FJ, EV, SW, RX) and executive titles. |
| `excluded_pay_plans` | `[]` | Extra pay plans to treat as executive, for agency-specific plans such as FDIC `EM`/`EO` or FHFA `LL`. |
| `senior_executive_terms` | built-in | Title phrases that mark an executive role ("deputy director"…). Setting it replaces the built-in list. |
| `temporary_terms` | built-in | Title phrases that mark a temporary, term, NTE or detail role. Permanence is decided first from the posting's appointment-type code; these only catch what the code misses. Setting it replaces the built-in list. |

Temporary appointments and eligibility gaps are failures but **not** hard no, so they can still show as near misses.

## `[eligibility]`

| Key | Default | Meaning |
|---|---|---|
| `presets` | `[]` | Applicant types, below. They fill in the other keys; any key you set yourself wins, and their hiring paths are added to yours. |
| `service` | `"none"` | `competitive`, `excepted`, or `none` (not a federal employee). Excepted-service employees qualify for postings open to "fed-excepted". |
| `has_competitive_status` | `false` | Qualifies you for "fed-competitive" (merit promotion) postings. |
| `interchange_agency` | `""` | Set if your excepted-service agency has an OPM interchange agreement. Then postings that explicitly invite interchange applicants, or advertise special authorities, count as eligible unless the text denies interchange. A special-authorities badge alone also covers Schedule A, VRA and other authorities, so those matches carry a **VERIFY ELIGIBILITY** flag: check that the announcement accepts interchange candidates before applying. |
| `additional_hiring_paths` | `[]` | USAJOBS hiring-path codes you qualify for: `vet`, `mspouse`, `student`, `graduates`, `disability`, `fed-transition`, `nguard`, `native`, `overseas`, `peace`, `land` (the [USAJOBS code list](https://developer.usajobs.gov/General/Hiring-Paths)). Other values get a warning, since they never match. |

Postings open to the public always pass.

### Applicant-type presets

A preset says which hiring paths an applicant type can use. It doesn't prove you're eligible: each route has conditions that the announcement and your own records decide, so read "Who may apply" before applying. `check-config` lists what your presets filled in.

| Preset | Sets | Who it's for, and the conditions |
|---|---|---|
| `public` | nothing beyond the defaults | Anyone. Only announcements open to the public pass; federal-only (merit promotion) announcements don't. [USAJOBS](https://help.usajobs.gov/working-in-government/unique-hiring-paths/public) |
| `competitive-fed` | `service = "competitive"`, `has_competitive_status = true` | Current competitive-service employees with status, which comes from a career or career-conditional appointment (SF-50 block 34). Add your agency under `[profile]` so its internal postings count. [5 CFR 212.301](https://www.ecfr.gov/current/title-5/section-212.301) |
| `excepted-fed` | `service = "excepted"` | Current excepted-service employees. They generally can't apply to merit promotion postings unless their agency has an OPM interchange agreement; set `interchange_agency` if yours does, and the agreement's own conditions apply. [5 CFR 6.7](https://www.ecfr.gov/current/title-5/section-6.7), [USAJOBS](https://help.usajobs.gov/working-in-government/unique-hiring-paths/federal-employees) |
| `veteran` | adds `vet` | VEOA covers preference eligibles and veterans separated after 3 or more years of continuous active service under honorable conditions. It applies to merit promotion announcements open outside the agency's workforce, not to excepted-service positions. VRA and the 30% or more disabled authority have their own rules. 5 U.S.C. 3304(f), [OPM](https://www.opm.gov/fedshirevets/hiring-officials/strategic-recruitment-and-hiring/military-spouses-family-members/tabs/veterans-employment-opportunities-act/) |
| `military-spouse` | adds `mspouse` | Spouses of active-duty members, of members retired or separated with a 100% disability rating, and un-remarried widows or widowers of members killed on active duty. From January 1, 2029, active-duty spouses are limited to one appointment per permanent change of station. [5 CFR 315.612](https://www.ecfr.gov/current/title-5/section-315.612) |
| `student` | adds `student` | Pathways Internship: enrolled or accepted, at least half time, in a qualifying degree, certificate or career and technical program, for the whole internship. [5 CFR 362.202, 362.203](https://www.ecfr.gov/current/title-5/part-362) |
| `recent-graduate` | adds `graduates` | Pathways Recent Graduates: apply within 2 years of completing the qualifying program; veterans kept from applying by service get 2 years from discharge, up to 6 years after completion. [5 CFR 362.302](https://www.ecfr.gov/current/title-5/part-362) |
| `reinstatement` | `has_competitive_status = true` | Former employees who held a career or career-conditional appointment. Career tenure or veterans' preference means no time limit; otherwise reinstatement is limited to 3 years after separation. [5 CFR 315.401](https://www.ecfr.gov/current/title-5/section-315.401) |
| `disability` | adds `disability` | Schedule A for individuals with intellectual, severe physical or psychiatric disabilities, with proof of disability. [5 CFR 213.3102(u)](https://www.ecfr.gov/current/title-5/section-213.3102) |

When presets disagree, `excepted` beats `competitive` for `service` (an excepted-service employee who is also a veteran keeps the excepted-service route), `has_competitive_status` is true if any preset sets it, and hiring paths are combined.

## `[report]` and `[scoring]`

| Key | Default | Meaning |
|---|---|---|
| `report.title` | `"USAJOBS Job Monitor"` | Title on every report and on the fit notes. A blank title uses the default. The "Active filters" paragraph is generated from this config. |
| `report.formats` | `["docx", "xlsx"]` | Which reports to write: `html` (`usajobs_digest.html`, a self-contained page that opens in any browser), `csv` (`usajobs_jobs.csv`, every reviewed job with the list it landed on), `docx` (Word briefing), `xlsx` (Excel tracker). The default keeps older configs writing what they always did; `init` writes `["html", "csv"]`. |
| `report.closing_soon_days` | `3` | 1 to 14. A listed job closing within this many days (counting today) is flagged CLOSING SOON, and delivered messages open with a "Closing soon" list of those jobs, soonest first, labeled "closes today", "closes tomorrow" or the weekday. That list is not cut by `delivery.max_items`. Jobs you marked `applied`, `interview` or `offer` are left out. Set it to the longest gap between your runs plus a day or two, so one missed run still flags a deadline: 3 to 5 for a Monday/Wednesday/Friday schedule, 8 or more for weekly. |
| `report.applications` | `true` | List your applications in progress (`applied`, `interview` or `offer` in `paths.decisions_file`) on every run, even after a posting closes and leaves the search results. Delivered messages get a count near the top and a "Your applications" section at the end, and the HTML and Word reports get the same section: date applied, days waiting, last update, and a "no update in 30 days" mark. The Excel tracker gets an Applications sheet with every application, ended ones included. Notes never go to chat messages. With no applications nothing changes. `false` leaves them out everywhere. |
| `scoring.*` | see sample | Ranking weights and pay tiers. Optional; the defaults equal today's behavior. |

## `[delivery]`

Optional. Each `[delivery.<channel>]` table you add turns that channel on; with none, `run` reports delivery as `disabled` and reports stay in `paths.reports_dir`. Secrets are read **only** from environment variables or, with the `keyring` extra, the OS keychain under the same names: putting `password`, `webhook_url`, `topic`, `token`, `url` or `secret` in the file is an error that names the variable to set instead. `check-config` reports each channel as `ready` or says what's missing, without printing values.

| Key | Default | Meaning |
|---|---|---|
| `notify_on_failure` | `true` | When a run fails, send each channel a fixed notice with no attachments. `false` sends nothing for a failed run. |
| `max_attempts` | `3` | 1 to 5. Retries happen only when the server clearly did not take the message. |
| `timeout_seconds` | `30` | 1 to 120, per connection. |
| `max_items` | `5` | 1 to 25. Jobs listed per section (matches, watch list, new near misses). Chat messages also stop at the service's length limit and say how many more are in the reports. The webhook lists the same jobs. |
| `near_misses` | `"new"` | `"new"` lists only near misses that are new since the last run. `"all"` lists the top near misses every run (best AI fit first when `ai.rank` is on), so the AI notes reach you without opening a report. |

### `[delivery.email]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Set `false` to keep the table but stop sending. |
| `smtp_host` | required | Your provider's SMTP server, for example `smtp.fastmail.com` or `smtp.gmail.com`. |
| `security` | `"ssl"` | `ssl` (TLS from the start) or `starttls` (upgrade a plain connection). Certificates are always verified; there is no unencrypted mode. |
| `smtp_port` | `465` for `ssl`, `587` for `starttls` | |
| `username` | `""` | SMTP login. Empty means no login (a relay that doesn't need one). Env override: `USAJOBS_SMTP_USERNAME`. |
| `password_env` | `"USAJOBS_SMTP_PASSWORD"` | The variable holding the SMTP password (use an app password). Read only when `username` is set. |
| `from_address` | the username | Sender address. Env override: `USAJOBS_EMAIL_FROM`. |
| `to_addresses` | required | Up to 10 recipients. Env override: `USAJOBS_EMAIL_TO`, comma-separated. |
| `attach_reports` | `true` | Attach the reports listed in `report.formats`. The whole message must stay under 20 MiB; set `false` to send the summary only. |

### `[delivery.discord]` and `[delivery.slack]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | |
| `webhook_url_env` | `"USAJOBS_DISCORD_WEBHOOK_URL"` / `"USAJOBS_SLACK_WEBHOOK_URL"` | The variable holding the webhook URL. Discord URLs must be `https://discord.com/api/webhooks/…`; Slack URLs `https://hooks.slack.com/services/…`. Anything else is refused. |

Discord messages can't ping anyone (`@everyone` in a job title stays plain text) and links don't unfurl. Messages stop at 2,000 characters (Discord) or 3,500 (Slack).

### `[delivery.ntfy]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | |
| `server` | `"https://ntfy.sh"` | Your ntfy server. Must be `https://`. |
| `topic_env` | `"USAJOBS_NTFY_TOPIC"` | The variable holding the topic (1–64 letters, digits, `-` or `_`). On a public server the topic name is the only protection, so make it long and random. |
| `token_env` | `"USAJOBS_NTFY_TOKEN"` | Optional access token, sent as `Authorization: Bearer`. Left unset, no token is sent. |
| `priority` | `3` | 1 (min) to 5 (urgent). |

Tapping the notification opens the first listed job.

### `[delivery.webhook]`

Posts the run's results as JSON to a URL you choose, so another tool can take it from there: an n8n workflow (a Webhook trigger node set to POST), a Zapier "Catch Hook", a Home Assistant automation with a webhook trigger (`trigger.json.headline` holds the one-line summary), or your own script.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | |
| `url_env` | `"USAJOBS_WEBHOOK_URL"` | The variable holding the URL to POST to. Such URLs usually carry a token, so it's kept out of the file like the Discord and Slack URLs. It must be `https://`. Plain `http://` is accepted only for a server on this computer or your own network: `localhost`, a private address such as `192.168.1.20`, a name with no dot such as a Docker service (`http://n8n:5678/webhook/...`), or a name ending in `.local`, `.lan`, `.internal` or `.home.arpa`. Those requests skip `HTTPS_PROXY`. A user name or password in the URL is refused, and redirects are not followed. |
| `secret_env` | `"USAJOBS_WEBHOOK_SECRET"` | Optional. When this variable holds a value, every request is signed with it (see below). Left unset, requests are not signed. |

Each request is a `POST` with `Content-Type: application/json`. Any `2xx` answer counts as accepted. `429` and `5xx` answers and refused connections are retried with the same body, up to `delivery.max_attempts`; any other answer is a failure that isn't retried, and a timeout after sending is `unknown` and never resent, as with the other channels. A failed run sends the same document with `"status": "error"`, the fixed failure notice, and no counts or jobs (unless `notify_on_failure = false`).

#### The JSON document

```json
{
  "schema": "usajobs-monitor/run/v1",
  "run_id": "20261002T210000Z-1a2b3c4d5e6f",
  "profile": "budget-dc",
  "status": "ok",
  "preview": false,
  "generated_at": "2026-10-02T17:00:05-04:00",
  "finished_at": "2026-10-02T17:00:00-04:00",
  "headline": "USAJOBS — 2026-10-02 — 2 matches · 1 new · 1 closing soon",
  "message": null,
  "incomplete": false,
  "baseline": false,
  "settings": {"max_items": 5, "near_misses": "new"},
  "counts": {
    "jobs_reviewed": 270, "searches": 105, "matches": 2, "target_agency_matches": 1,
    "watch_list": 0, "near_misses": 3, "new_matches": 1, "new_watch_list": 0, "new_near_misses": 0,
    "closing_soon": 1, "applications_in_progress": 1, "dropped": 0
  },
  "postings": [
    {
      "control_number": "812345678",
      "title": "Budget Analyst",
      "agency": "Department of Example",
      "location": "Denver, Colorado",
      "grade": "GS-13",
      "pay_min": 104322,
      "pay_max": 135617,
      "close_date": "2026-10-04",
      "url": "https://www.usajobs.gov/job/812345678",
      "category": "match",
      "new": true,
      "closing_soon": true,
      "ai_fit": {"level": "possible", "note": "Your budget formulation work matches the specialized experience.", "main_gap": null}
    },
    {
      "control_number": "812349999",
      "title": "Program Analyst",
      "agency": "Example Administration",
      "location": "Multiple Locations",
      "grade": "GS-12 - 13",
      "pay_min": 86962,
      "pay_max": 135617,
      "close_date": "2026-10-16",
      "url": "https://www.usajobs.gov/job/812349999",
      "category": "match",
      "new": false,
      "closing_soon": false,
      "ai_fit": null
    }
  ],
  "applications": [
    {
      "control_number": "812300000",
      "title": "Management Analyst",
      "agency": "Department of Example",
      "status": "applied",
      "applied_on": "2026-09-01",
      "days_since_applied": 31,
      "last_update": "2026-09-01",
      "days_since_update": 31,
      "stale": true,
      "category": null,
      "url": "https://www.usajobs.gov/job/812300000"
    }
  ]
}
```

The body is sent as ASCII JSON, so characters such as `—` arrive as `\u2014`; any JSON parser reads them back. A posting or application value the run doesn't have is `null`, never a made-up `0` or `""`. Runs made before this channel existed have no `location`, `pay_min` or `pay_max`, so `deliver <run id>` sends `null` for them.

| Field | Meaning |
|---|---|
| `schema` | Always `"usajobs-monitor/run/v1"` for this layout. Fields may be added to v1; a change that would break a receiver gets a new version. |
| `run_id` | The run's folder name. Each channel sends a run at most once, but a receiver can use this to drop a repeat. |
| `profile` | The profile's name: its file name without `.toml` or `.json` (`budget-dc` for `--profile budget-dc`, `usajobs-monitor` for `./usajobs-monitor.toml`). |
| `status` | `"ok"`, or `"error"` for a failed run's notice. |
| `preview` | `true` only in the file `run --preview-delivery` writes. |
| `generated_at` | When this body was built. It's covered by the signature, so a receiver can refuse an old one replayed. |
| `finished_at` | When the run finished. |
| `headline` | The same one-line summary as the email subject. |
| `message` | For a failed run, the fixed failure notice (never error text); otherwise `null`. |
| `incomplete` | `true` when some searches failed, so jobs may be missing. |
| `baseline` | `true` on a run with no earlier history, when nothing can be flagged new. |
| `settings` | The `delivery.max_items` and `delivery.near_misses` used to pick `postings`. |
| `counts` | Totals for the whole run, not just the jobs listed: `jobs_reviewed`, `searches`, `matches`, `target_agency_matches`, `watch_list`, `near_misses`, `new_matches`, `new_watch_list`, `new_near_misses`, `closing_soon`, `applications_in_progress`, `dropped`. `null` for a failed run. |
| `postings` | The jobs the messages list: the first `max_items` matches, watch-list jobs and near misses (near misses only when new, unless `near_misses = "all"`), then any job closing soon that those left out (up to 25). Each job appears once, in that order. |
| `applications` | Up to 25 applications in progress (`applied`, `interview` or `offer` in your decisions file), longest wait first. Empty when `report.applications = false`. |

Each posting has `control_number`, `title`, `agency`, `location`, `grade` (as the posting shows it, for example `GS-13` or `GS-12 - 13`), `pay_min` and `pay_max` (whole dollars a year; hourly, biweekly and other rates are annualized the way the salary rules compare them, 2,087 hours a year for hourly pay), `close_date` (`YYYY-MM-DD`, the day the announcement shows), `url` (the USAJOBS announcement; any other link is left out), `category` (`match`, `watch` or `near_miss`), `new` (not in the last run), `closing_soon` (closes within `report.closing_soon_days`) and `ai_fit`. `ai_fit` is `null` without [fit notes](AI.md); otherwise `level` is `strong`, `possible`, `stretch` or `unlikely`, `note` is the first sentence of the note, and `main_gap` is the biggest gap it found, or `null`.

Each application has `control_number`, `title`, `agency`, `status`, `applied_on`, `days_since_applied`, `last_update`, `days_since_update`, `stale` (no update in 30 days or more), `category` (the list the posting is on in this run, or `null`) and `url`. The note you wrote in your decisions file is never sent.

#### Checking the signature

With `secret_env` set, each request carries `X-Usajobs-Monitor-Signature: sha256=<hex>`: the HMAC-SHA256 of the exact body bytes, keyed with the secret. Compute it over the raw body as received, before parsing (re-encoding the JSON changes the bytes), and compare in constant time. Header names are case-insensitive. In Python:

```python
import hashlib
import hmac

def verify(body: bytes, header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")
```

Pick a long random secret, for example the output of `python3 -c "import secrets; print(secrets.token_hex(32))"`, and give the receiver the same value.

`run --preview-delivery` writes the document to `webhook.json` in the run's `delivery-preview` folder, with `"preview": true`. It reads no secret, so it has no signature. To try your receiver with it, `curl -H "Content-Type: application/json" --data-binary @webhook.json "$USAJOBS_WEBHOOK_URL"` (that sends it, unsigned).

### Delivery records

Each channel writes `delivery-<channel>.json` into the run folder with `status` `sending`, `accepted`, `unknown` or `failed`. Anything but `failed` blocks a resend of that run to that channel. `usajobs-monitor deliver <run id>` retries only the channels that failed. The outcome of each run, with every channel's result, is in the run folder's `outcome.json` and in `usajobs_delivery_last_run.json` in `paths.reports_dir`.

## `[ai]` (optional AI add-on)

Off unless you set `fit_notes = true` or run `usajobs-monitor fit`. Needs `pip install "usajobs-monitor[ai]"` for the `anthropic` provider and for PDF resumes. [AI.md](AI.md) shows every way to set it up. The MCP server (`usajobs-monitor mcp`, `[mcp]` extra) needs no settings here.

| Key | Default | Meaning |
|---|---|---|
| `fit_notes` | `false` | Write `usajobs_fit_notes.md` with each run. |
| `rank` | `false` | With `fit_notes`, sort each list by fit level (strong, possible, not rated, stretch, unlikely), keeping the usual order within a level. Nothing is hidden. |
| `send_resume` | `false` | Must be `true` before your resume text goes to the provider. Without it, runs skip fit notes and `fit` only previews. |
| `resume` | `""` | Your resume: `.md`, `.txt`, `.docx` or `.pdf` (relative paths are from this file), or a folder of versions of it (the top level only; with more than 5, the 5 most recently changed are used and the run says how many were left out). Empty uses the resumes in `paths.resume_folder`. With several, each posting is judged by the version that fits it best, named next to the fit level. |
| `resume_choice` | `"all"` | With several resume versions, which ones go with each posting. `"all"`: every version, and the AI picks. `"match"`: the tool picks one version per posting on your computer (`resume_rules` first, then the version whose distinctive words best match the posting's title and qualifications) and sends only that one. Smaller prompts, and less of your resume leaves your computer. The wording pick is cautious: unless one version scores at least 1.5 times the next, that posting gets every version, as with `"all"`. |
| `resume_rules` | `{}` | Only with `resume_choice = "match"`: a table of version name = list of terms, checked in the order written. A 4-digit term matches the posting's job series; any other a whole word or phrase in its title (`*` matches any ending). Name a version by its short name in the reports, its file name, or its file name without the suffix. For example `Budget = ["0560", "budget"]`. |
| `provider` | `"anthropic"` | How the AI is reached; [AI.md](AI.md) explains each. `"claude-cli"`, `"codex-cli"`, `"gemini-cli"`: the Claude Code, OpenAI Codex or Gemini command-line tool, signed in with your subscription, run with its tools off. `"ollama"`: a local model. `"anthropic"`: the Claude API with an API key. `"openai"`: any service or local server with the OpenAI Chat Completions API (OpenAI, Gemini, OpenRouter, LM Studio and others; `base_url` below). `"command"`: any program (`command` below). `"package.module:factory"`: your own Python provider. All but `"anthropic"` and `"openai"` run code, so they also need `USAJOBS_ALLOW_AI_PROVIDER` in the environment set to the provider's name (`claude-cli`), the exact command line, or the factory path; a profile alone can't turn them on, and `check-config` prints the value to set. `"openai"` needs it only for a `base_url` that isn't a known service or on this computer. |
| `model` | `"claude-opus-5-5"` for `anthropic`, otherwise the tool's own default | The model name. Required for `ollama` (the model you pulled, for example `"llama3.1"`) and `openai` (a name the server knows, for example `"gpt-5"`). Not used with `command`. |
| `effort` | `"medium"`; not sent with `openai` | `low`, `medium`, `high`, `xhigh` or `max`. Higher is more thorough and costs more. With `openai` it's sent as `reasoning_effort` only when set; leave it out for models without reasoning. |
| `api_key_env` | `"ANTHROPIC_API_KEY"`; with `openai`, the service's usual variable (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, ...) | The variable (or keychain entry) holding the API key. A key in the file is an error. With `openai`, required for a service the tool doesn't know, and optional for a server on this computer. |
| `base_url` | `"https://api.openai.com/v1"` | Only for `provider = "openai"`: the API address, usually ending in `/v1`. [AI.md](AI.md#6-api-key-pay-per-use) lists them for Gemini, OpenRouter, Groq, Mistral and others. `https` only, except a server on this computer (`http://localhost:1234/v1` for LM Studio). An address that isn't a known service or on this computer also needs `USAJOBS_ALLOW_AI_PROVIDER` set to it. |
| `response_format` | `"json_schema"` | Only for `openai`: how the answer's shape is requested. `"json_object"` for services that only do plain JSON (DeepSeek, some local models), `"none"` to put the schema in the prompt only. |
| `command` | `[]` | Only for `provider = "command"`: the program and its arguments. It gets the prompt on standard input and must print the JSON answer. |
| `lists` | `["matches", "watch_list"]` | Which lists get notes; `"near_misses"` is also allowed. |
| `max_jobs` | `10` | At most this many postings per run (1–50), best first. With `rank`, set it at least as high as your usual match count so every match gets rated. |
| `timeout_seconds` | `120` | Per request to the provider (5–900). |

Notes are cached in `usajobs_fit_notes_cache.json` in `paths.reports_dir` for 45 days, keyed by posting, the resume text sent and model, so unchanged postings cost nothing on later runs. A failed note is reported in `fit_notes` and `search_warnings` in `usajobs_last_run.json` and never fails the run. An answer that isn't the JSON asked for is asked for once more; `fit_notes.retried` counts those postings, and each unreadable answer is kept in the run folder as `usajobs_fit_raw_<control number>.txt` (kept with the run's other files, never sent with your alerts).

## Old keys (current `usajobs_config.json`)

All current keys keep their meaning. Four move, and the old location is still read:

| Old | New |
|---|---|
| `credentials.email` / `api_key` | `USAJOBS_EMAIL` / `USAJOBS_API_KEY` env vars (file still accepted, with a warning) |
| `resume_folder` (top level) | `paths.resume_folder` |
| `user_profile.current_agency` | `profile.current_agency` |
| `filters.current_agency_terms` | `profile.current_agency_terms` |

`user_profile.home_zip` and `rounded_salary_benchmark` are ignored (unused today). To reproduce the current run exactly, add `excluded_pay_plans = ["EM", "EO", "LL"]` and `near_miss_min_gs_grade = 15`.
