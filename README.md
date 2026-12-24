# usajobs-monitor

A scheduled job search for [USAJOBS](https://www.usajobs.gov) that does the filtering a keyword search can't. You describe the jobs you want and the hiring paths you qualify for in one config file, and each run gives you a short list of postings worth reading, a watch list, and the near misses, with a reason for every job it set aside.

> **Status:** early, but complete for everyday use. Search, filtering, tracking, reports, delivery (email, Discord, Slack, ntfy, webhooks), GitHub Actions and Docker are in. An optional AI add-on rates your resume against each job and lists stronger fits first. See [Release history](#release-history).

## What a report looks like

![The HTML digest from a sample follow-up run: three matches with NEW, CLOSING SOON and VERIFY ELIGIBILITY badges and AI fit levels, a GS/GG-15 watch list, a near miss with the check it failed, and an application in progress](https://raw.githubusercontent.com/amv2/usajobs-monitor/main/docs/sample/digest.png)

This is the HTML digest from [a sample run](https://github.com/amv2/usajobs-monitor/blob/main/docs/sample/usajobs_digest.html) with made-up postings, agencies and application. The AI fit lines appear only if you turn on the optional [fit notes](#resume-fit-notes); in the sample they're canned, not written by a model. [`scripts/make_sample_report.py`](https://github.com/amv2/usajobs-monitor/blob/main/scripts/make_sample_report.py) regenerates it offline.

## Quickstart

About five minutes once you have an API key. Needs Python 3.11 or newer and [pipx](https://pipx.pypa.io/stable/installation/).

```bash
# 1. Get a free API key: https://developer.usajobs.gov/apirequest/ (it's emailed to you)
pipx install usajobs-monitor                  # step 2 covers pip, uv and installing from source

export USAJOBS_EMAIL="you@example.com"        # the address you registered with
export USAJOBS_API_KEY="paste-your-key-here"

usajobs-monitor init --profile me                      # six questions, writes your profile
usajobs-monitor check-config --profile me              # confirm credentials and see the pay floors
usajobs-monitor run --preview-delivery --profile me    # search now; alerts are written, not sent
```

Open `usajobs_digest.html` in `me/reports` inside your [profiles folder](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md#several-profiles). Then read the near misses: each one names the checks it failed, which is the fastest way to tune your profile. To run it automatically, see [step 7](#7-run-it-on-a-schedule). The numbered sections below cover each step in detail.

## What it does

- **Searches USAJOBS through the official API.** It runs every search in your profile, reads every page of results (500 per page, up to 10 pages), and warns you when a search was cut off.
- **Filters out what boilerplate hides.** Keyword searches return lots of noise. This tool checks the structured fields instead:
  - temporary and term jobs, from the appointment-type code rather than the title
  - senior executive roles, from the pay plan (SES and equivalents, plus any pay plans you list), or from an executive title such as "deputy director" when the posting has no numbered grade (a GS-15 deputy director is still screened)
  - wrong occupations, from whole words in the title together with the job series
  - excluded job series, but only when *every* series on the posting is excluded
  - departments and agencies you never want to see, by their full name (off by default)
  - telework, remote work, security clearance, travel and supervisory duties, if you ask (off by default; every report shows these details either way)
- **Screens eligibility.** It checks whether you can actually apply: open to the public, internal to your current agency, competitive status, excepted service, interchange agreements (postings that don't say whether they accept them are flagged **VERIFY ELIGIBILITY**, and ones that refuse them are set aside), special hiring authorities, and any extra hiring paths you list.
- **Sorts results into tiers:**
  - **Matches** pass every check.
  - **Watch list** jobs fail only on posted salary, at a grade you've chosen to keep an eye on, everywhere or at your own agency.
  - **Near misses** fail only on pay, hiring path or a temporary appointment. A job that fails one check is shown as "Only failed check: …"; one that fails several ("2 failed checks: …") is shown only when its relevance score is 5 or more. The closest calls come first (fewest failed checks, then highest score), up to 15. Hard-no failures (wrong occupation, executive role, another agency's internal posting) never appear here.
- **Remembers between runs.** Each job is flagged **NEW** the first time it reaches one of your lists, even if an earlier run had filtered it out, and **CLOSING SOON** when it closes within [`report.closing_soon_days`](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#report-and-scoring) days (3 by default), and jobs that disappeared are noted. A job posted twice under two control numbers, or re-posted later, is marked with the other posting's number and your decision on it. You can record a decision (applied, not interested, watching) so a job stops nagging you, and each run lists your applications in progress with how long they've waited.
- **Runs safely on a schedule.** Each run works in its own folder and publishes reports only after they pass validation. A lock stops two runs from overlapping, and a failed run never overwrites the last good report or puts raw errors in anything that gets sent to you.
- **Delivers results where you'll see them.** Email through any SMTP server with the reports attached, a short digest to Discord, Slack or ntfy, or the results as JSON to a webhook for n8n, Zapier, Home Assistant or your own script. A retry never sends the same run twice.
- **Optional AI help, off by default.** Each run can add short notes comparing your resume with each match (a fit level, gaps, resume wording to fix) and list stronger fits first without hiding any job, using a subscription you already have through the Claude Code, Codex or Gemini command-line tools, a local model with Ollama, or an API key. [docs/AI.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/AI.md) compares the options. With the `mcp` extra, an AI assistant such as Claude Desktop can search and screen postings through your profile. Nothing in the core needs either one, and your resume is sent only when you turn that on.
- **Sets itself up.** `usajobs-monitor init` asks a few questions and writes your profile, with starting eligibility for your applicant type: current federal employee, excepted service, veteran, military spouse, student, recent graduate, former federal employee, Schedule A, or the general public.

Output is your choice of an HTML digest (`usajobs_digest.html`), a CSV of every job reviewed (`usajobs_jobs.csv`), a Word briefing (`usajobs_briefing.docx`), an Excel tracker (`usajobs_tracker.xlsx`) and a [calendar file](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#calendar-file) (`usajobs_calendar.ics`) of closing dates and application follow-ups to import into your calendar app, plus a `usajobs_last_run.json` summary. Profiles written by `init` use HTML and CSV. A profile without [`report.formats`](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#report-and-scoring) still gets Word and Excel, with a warning: that default becomes HTML and CSV in 0.6. The Excel tracker and the CSV give each job's annual pay range as numbers and its open and close dates as dates, so you can sort and filter by them; set [`profile.current_salary`](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#profile) to also see the raise each job's top pay would mean. Every report links each job to its official announcement, and the HTML and Word reports and the email digest end with a line naming USAJOBS as the source and the day the data was retrieved.

## Requirements

- Python 3.11 or newer
- A free USAJOBS API key (next section)
- macOS, Linux or Windows

## 1. Get a USAJOBS API key

1. Go to the [USAJOBS developer site](https://developer.usajobs.gov/) and choose **Request an API Key** (the form is at <https://developer.usajobs.gov/apirequest/>).
2. Enter your name, email address and a short description such as "personal job search alerts".
3. USAJOBS emails you the key. It usually arrives within a few minutes but can take longer.

Keep two things: the **key** and the **email address you registered with**. The API requires both on every request (the email is sent as the `User-Agent` header), so use the same address you signed up with.

Don't paste the key into the config file or any file you might commit. Step 3 shows where it goes.

## 2. Install

The package is on [PyPI](https://pypi.org/project/usajobs-monitor/). [pipx](https://pipx.pypa.io/) installs it as a command in its own environment:

```bash
pipx install usajobs-monitor
```

Add optional extras in brackets, for example `pipx install "usajobs-monitor[keyring]"` for the system keychain (step 3), `[ai]` for resume fit notes (a CLI or local model needs only `[pdf]`, for a PDF resume) or `[mcp]` for the MCP server (step 8). To add an extra later, run `pipx install --force` with the new list. `pipx upgrade usajobs-monitor` updates it. Settings that are going away, and the release that removes each, are listed in [docs/DEPRECATIONS.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/DEPRECATIONS.md); `check-config` warns about any your profile uses.

With [uv](https://docs.astral.sh/uv/): `uv tool install usajobs-monitor`. With plain pip, use a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install usajobs-monitor
```

**From source**, to follow `main` or to contribute:

```bash
git clone https://github.com/amv2/usajobs-monitor.git
cd usajobs-monitor
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e .
```

Prefer containers? Skip the Python setup and see [Docker](#docker) under step 7.

Check the install:

```bash
usajobs-monitor --help
```

## 3. Add your credentials

Set them as environment variables (or save them in your keychain, below). The tool reads `USAJOBS_EMAIL` and `USAJOBS_API_KEY`. They can't go in a config file: since 0.5 a `[credentials]` block with values is an error that names the variable to set instead.

macOS / Linux (add to `~/.zshrc`, `~/.bashrc` or a file you `source` before running):

```bash
export USAJOBS_EMAIL="you@example.com"
export USAJOBS_API_KEY="paste-your-key-here"
```

Windows (PowerShell, saved for your user account):

```powershell
[Environment]::SetEnvironmentVariable("USAJOBS_EMAIL", "you@example.com", "User")
[Environment]::SetEnvironmentVariable("USAJOBS_API_KEY", "paste-your-key-here", "User")
```

Open a new terminal afterwards so the variables are picked up.

### Or keep them in your system keychain

Instead of environment variables, you can store credentials in your operating system's encrypted vault: Keychain on macOS, Credential Manager on Windows, or Secret Service (GNOME Keyring, KWallet) on Linux. Install the optional extra, then save each value. You're prompted for it and nothing is shown as you type:

```bash
pipx install --force "usajobs-monitor[keyring]"    # from source: pip install -e ".[keyring]"
usajobs-monitor credentials set USAJOBS_EMAIL
usajobs-monitor credentials set USAJOBS_API_KEY
usajobs-monitor credentials status          # where each one comes from; never prints values
```

The same command stores delivery secrets from [step 6](#6-get-results-delivered), for example `usajobs-monitor credentials set USAJOBS_SMTP_PASSWORD`, and `credentials status --profile me` lists the ones your profile needs. `credentials delete NAME` removes one.

How it fits together:

- **An environment variable always wins.** The keychain is only read for a variable that isn't set, so existing setups keep working unchanged.
- Entries are saved under the service name `usajobs-monitor`, with the variable name as the account, so you can also see or remove them in Keychain Access or Credential Manager.
- To pipe a value in from a password manager or script, use `--stdin`, which reads the first line: `your-password-cli get usajobs-key | usajobs-monitor credentials set USAJOBS_API_KEY --stdin`.
- [GitHub Actions](#github-actions) doesn't use the keychain; it keeps reading repository secrets.
- Set `USAJOBS_KEYRING=0` to stop the tool from reading the keychain. Without the extra installed, or on a computer with no keychain service (a headless server, for example), the tool simply uses environment variables.
- On macOS, if you recreate the virtual environment or upgrade Python, macOS may ask once whether Python can use the saved item. Choose **Always Allow**.

## 4. Create your profile

Your profile is one config file. The quickest way to make one is the setup wizard:

```bash
usajobs-monitor init
```

It asks six things: your API key (and offers to save it in your keychain if the `keyring` extra is installed), who you're applying as, where you want to work, your target GS grade, the kind of work (keywords plus a job series picker that understands words like "budget" or "finance"), and how you want results. It saves the profile in your profiles folder (see [Several profiles](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md#several-profiles)) and tells you the next two commands to run. Use `init --config path/to/file.toml` to write the file somewhere else. The wizard never writes a credential into the profile.

To start from a file instead, download one of the two in the repo:

- [`profiles/financial-management-dc.toml`](https://github.com/amv2/usajobs-monitor/blob/main/profiles/financial-management-dc.toml) is a ready-made profile for financial management roles in the Washington, DC area.
- [`examples/usajobs-monitor.example.toml`](https://github.com/amv2/usajobs-monitor/blob/main/examples/usajobs-monitor.example.toml) is the commented template with every section.

```bash
mkdir -p ~/usajobs
curl -o ~/usajobs/usajobs-monitor.toml https://raw.githubusercontent.com/amv2/usajobs-monitor/main/profiles/financial-management-dc.toml
```

Edit your copy, then validate it:

```bash
usajobs-monitor check-config --config ~/usajobs/usajobs-monitor.toml
```

`check-config` names the exact setting that's wrong (for example `filters.watch_list.grades[0]: expected an integer`) instead of failing halfway through a run, and warns about keys it doesn't recognize. Optional settings you leave out get defaults. Without `--config`, the tool looks for `./usajobs-monitor.toml`.

Profile details live in [docs/PROFILES.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md):

- [Config sections and the settings people change first](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md#config-sections)
- [Pay floors from a GS grade](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md#pay-floors-from-a-gs-grade)
- [Applicant types](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md#applicant-types)
- [Several profiles](https://github.com/amv2/usajobs-monitor/blob/main/docs/PROFILES.md#several-profiles)
- [Every key and its default](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md)

## 5. Run it

```bash
# Quick search: write reports straight to paths.reports_dir (or --output-dir), without run isolation
usajobs-monitor search --profile me

# Full run: build reports in an isolated run folder, validate them, publish, then deliver (step 6)
usajobs-monitor run --profile me
```

These examples use the profile `me` that `init` wrote in the Quickstart. For a profile file kept somewhere else, such as the one from step 4, use `--config ~/usajobs/usajobs-monitor.toml` in place of `--profile me`.

Reports land in `paths.reports_dir`, next to your config file unless you give an absolute path. The run also keeps `usajobs_job_history.json` there; that's how it knows what's new next time. Each `run` keeps a complete copy of itself in `runs/<run id>/` as well; set [`report.keep_runs`](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#report-and-scoring) to delete old ones.

To record what you did about a job, use its control number (the number at the end of the job's USAJOBS link):

```bash
usajobs-monitor decide 812345600 applied "submitted 10/14"
usajobs-monitor decide 812349900 not_interested     # hidden from every later run
usajobs-monitor decide                              # list your decisions and active applications
```

`applied`, `interview` and `offer` are applications in progress: every run lists them under "Your applications" with how long they've waited and what USAJOBS says about the posting, and saves a copy of each announcement before USAJOBS takes it down. `watching` flags a job on every run. `not_interested`, `rejected`, `withdrawn` and `cancelled` hide it from later runs. Decisions live in a CSV file you can also edit by hand.

[docs/DECISIONS.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/DECISIONS.md) covers every status, decisions for many postings at once (`decide --listed`), re-posted and twin announcements, and how to turn the USAJOBS lookups off.

## 6. Get results delivered

A run can send its results by email (any SMTP server), Discord, Slack, [ntfy](https://ntfy.sh) push notifications, or a webhook that hands them as JSON to a tool such as n8n, Zapier or Home Assistant. Add a `[delivery.<channel>]` table for each one you want; with none, reports simply stay in `paths.reports_dir` (a synced folder such as iCloud Drive, OneDrive or Dropbox works for reading them on your phone).

```toml
[delivery.email]
smtp_host     = "smtp.fastmail.com"   # or smtp.gmail.com, smtp.office365.com, ...
security      = "ssl"                 # "ssl" (port 465) or "starttls" (port 587)
username      = "you@example.com"
to_addresses  = ["you@example.com"]

[delivery.discord]                    # the webhook URL comes from the environment
```

Email carries a short digest that reads well on a phone, with your reports attached. Discord, Slack and ntfy get the same digest, cut to fit, and the webhook gets the same jobs as JSON.

**Secrets go in environment variables or your keychain**, like your API key: `USAJOBS_SMTP_PASSWORD` for email, `USAJOBS_DISCORD_WEBHOOK_URL` for Discord, and so on. A password or webhook URL in the config file is an error, so a config you share or commit can't leak one.

Check your setup, then look at the messages before sending anything:

```bash
usajobs-monitor check-config --profile me    # says "ready" or what's missing, per channel
usajobs-monitor run --preview-delivery --profile me
```

`--preview-delivery` writes every message into the run's `delivery-preview` folder without reading any secret or sending anything. After that, a plain `usajobs-monitor run` searches and sends. A failed run sends only a short fixed notice, never error text, and a retry never sends the same run twice.

[docs/DELIVERY.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/DELIVERY.md) has the variable for each channel, what each message contains, and how failures, retries and exit codes work. Every key is in the [config reference](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#delivery).

## 7. Run it on a schedule

New postings usually go up on weekdays, and many close within a week or two, so a run every Monday, Wednesday and Friday morning is a good start. With cron on Linux or macOS (`crontab -e`):

```cron
# 7:00 AM Monday, Wednesday, Friday
0 7 * * 1,3,5  . $HOME/.usajobs_env && /home/you/.local/bin/usajobs-monitor run --profile me >> /home/you/usajobs-cron.log 2>&1
```

Schedulers don't read your shell profile, so use the full path that `which usajobs-monitor` prints, and put the `export` lines from steps 3 and 6 in `~/.usajobs_env` (protect it with `chmod 600`). [docs/SCHEDULING.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/SCHEDULING.md) has the details, plus launchd on macOS (which catches up on a run missed while the laptop slept) and Task Scheduler on Windows.

### Docker

The repository includes a `Dockerfile` and a `compose.example.yaml`. The image has a small built-in scheduler, so one long-running container searches and delivers on the days and times you pick, with no cron on the host. Profiles, reports and decisions live in a `./data` folder, and credentials come from a `.env` file. Setup: [docs/DOCKER.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/DOCKER.md).

### GitHub Actions

No computer to leave on? The included workflow searches and delivers on GitHub's servers on a schedule. **Use a private copy** of the repository: your profile, decisions file and reports describe your job search, and the workflow won't run in a public repository at all. Setup: [docs/GITHUB_ACTIONS.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/GITHUB_ACTIONS.md).

## 8. Optional: AI fit notes and an MCP server

Everything above works without AI. **[docs/AI.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/AI.md) walks through every way to add it**, with what each needs:

| Way | What you need | Profile setting |
|---|---|---|
| Claude app (chat with your search over MCP) | Claude subscription + desktop app or Claude Code | none; see [MCP server](#mcp-server) |
| Claude Code CLI | Claude subscription + `claude` command | `provider = "claude-cli"` (runs it with every tool off) |
| ChatGPT via OpenAI Codex CLI | ChatGPT plan + `codex` command | `provider = "codex-cli"` |
| Gemini CLI | Google account + `gemini` command | `provider = "gemini-cli"` |
| Local model (Ollama) | Ollama + a model; nothing leaves your computer | `provider = "ollama"`, `model = "llama3.1"` |
| Claude API key (pay per use) | Key from the Claude Console | `provider = "anthropic"` (the default) |
| OpenAI, Gemini, OpenRouter or other API keys | Key from that service | `provider = "openai"`, `model = "gpt-5"`, `base_url` for non-OpenAI services |
| LM Studio or another local model server | The server running; nothing leaves your computer | `provider = "openai"`, `base_url = "http://localhost:1234/v1"` |
| Any other program | That program | `provider = "command"` |

### Resume fit notes

For each match (and watch-list job, by default), a model reads the posting's qualifications and duties next to your resume and writes a short note: each required qualification marked met, unclear or not shown on your resume, a fit level (strong, possible, stretch or unlikely), gaps, and wording to change so an HR specialist gives you credit. The fit level and an "AI gaps" line show on each job in the reports and alerts, as in the [sample report](#what-a-report-looks-like). With `rank = true`, stronger fits come first; nothing is hidden.

```bash
pipx install --force "usajobs-monitor[ai]"    # needed only for a PDF resume or the Claude API; keep your other extras in the list
```

```toml
[ai]
provider    = "claude-cli"  # or codex-cli, gemini-cli, ollama, anthropic or openai (API key), command
resume      = "resume.md"   # .md, .txt, .docx or .pdf, or a folder of versions; relative to this file
send_resume = true          # required: without it your resume never leaves your computer
fit_notes   = true          # add notes to every run
rank        = true          # optional: stronger fits first
```

Every provider except `anthropic` and `openai` runs a program on your computer, so you also allow it once outside the profile, for example `export USAJOBS_ALLOW_AI_PROVIDER=claude-cli`; a profile someone shares with you can't start a program by itself. `usajobs-monitor fit 812345600 --preview` shows exactly what would be sent for one posting, and sends nothing.

**Privacy.** Your resume is read on your computer. It goes to the provider only when `ai.send_resume = true`, and only with postings from your own search; with Ollama or a local model server, nothing leaves your computer. Fit notes are written by a model, so read the announcement before you rely on them. [docs/AI.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/AI.md) covers each provider's setup and terms, ranking, caching, and several resume versions.

### MCP server

`usajobs-monitor mcp` serves three read-only tools (`search_jobs`, `screen_eligibility` and `explain_match`) over the [Model Context Protocol](https://modelcontextprotocol.io), so an assistant such as Claude can search with your filters and explain why a job was set aside. It needs the `mcp` extra, never changes your decisions or history, and never reads your resume. [Setup for Claude and other apps](https://github.com/amv2/usajobs-monitor/blob/main/docs/AI.md#1-claude-app-desktop-or-claude-code).

## Keeping secrets out of the repo

Your API key is tied to your email address. Your profile, decisions file and reports describe your job search and your eligibility. None of it belongs in version control.

**What's safe to commit:** code, tests, docs, `examples/usajobs-monitor.example.toml` and the de-personalized files in `profiles/`.

**What never is** (in a public repository): your own config, your resume, `.env` files, `job_decisions.csv` (and its `.bak` copy), `usajobs_job_history.json`, `announcements/` (copies of the jobs you applied to), `reports/` (including the run folders and delivery previews) and logs.

The repo's `.gitignore` already covers the defaults:

```gitignore
# Personal configuration and credentials
usajobs-monitor.toml
config.json
config.toml
*.local.json
*.local.toml
usajobs_config.json
.env
.env.*
*_env

# Your search data
job_decisions.csv
job_decisions.csv.bak
usajobs_job_history.json
usajobs_fit_notes*
announcements/
resume.*
reports/
runs/
previews/
*.log

# Python
.venv/
__pycache__/
*.egg-info/
```

Good habits:

- **Keep your profile outside the repo.** The profiles folder that `init` writes to already is; a file in a folder such as `~/usajobs/`, passed with `--config`, works too. Then nothing personal can be committed by accident, whatever the `.gitignore` says.
- **Keep credentials in environment variables or your keychain**, never in the profile. The tool reads `USAJOBS_EMAIL` and `USAJOBS_API_KEY`, delivery secrets (SMTP password, webhook URLs, ntfy topic) and the AI provider's API key only from the environment or the keychain (with the `keyring` extra). The config file can't hold any of them: a value there is an error that names the variable to set instead.
- **Check before your first push:** `git status --ignored` lists what's being ignored, and `git ls-files` lists what's tracked. Your config and data files should appear only in the first.
- **Add a secret scanner** if you contribute often. [gitleaks](https://github.com/gitleaks/gitleaks) works as a pre-commit hook, and GitHub's secret scanning and push protection can be turned on under the repository's **Settings → Code security**.
- **The tool never logs your key.** Errors name the setting that's missing or wrong, not its value. If you report a bug, paste `check-config` output rather than your config file.

**If you commit a key by mistake:** treat it as exposed even if you delete the commit straight away, since forks, clones and caches may already have it. Request a new key from the [USAJOBS developer site](https://developer.usajobs.gov/apirequest/), switch to it, and contact USAJOBS through the developer site to retire the old one. Then remove the file from history with [`git filter-repo`](https://github.com/newren/git-filter-repo) and force-push.

## How a run works

1. Load and validate the profile, then read credentials from the environment, falling back to the keychain.
2. Run each search (every keyword in every location, plus the optional searches by [job series and agency](https://github.com/amv2/usajobs-monitor/blob/main/docs/CONFIG_REFERENCE.md#searching-by-job-series-and-agency)), paging through every result. Network errors, rate limits (HTTP 429) and server errors are retried with backoff. If a search still fails, the run carries on without it and is marked incomplete: the digest and reports name the failed searches, and nothing is reported as dropped. If more than half of the keyword searches fail, the whole run fails instead (the optional series and agency searches don't count toward that).
3. Remove duplicates across searches by control number.
4. Review each job: hiring-path eligibility, temporary appointment, executive pay plan or title, occupation fit, excluded series, target role signal, and salary. Each failed check is recorded with a reason.
5. Sort jobs into matches, watch list and near misses, and score the matches.
6. Compare with the last run's history to flag NEW, CLOSING SOON and dropped jobs, and hide anything you marked not interested. A job older than `search.date_posted_days` leaves the search results while it is still open, so it stays tracked from history until its close date passes.
7. Write the reports into a fresh run folder, validate them, record file hashes in a manifest, and only then publish them to `paths.reports_dir`.
8. Deliver to each configured channel after checking the reports still match the manifest's hashes, and record each channel's result in the run folder.
9. With `report.keep_runs` set, delete the oldest run folders beyond it, keeping any whose delivery is pending or failed.

## Release history

Each release's notes are on the [releases page](https://github.com/amv2/usajobs-monitor/releases).

| Release | Highlights |
|---|---|
| [v0.1.0](https://github.com/amv2/usajobs-monitor/releases/tag/v0.1.0) | Package layout, structured reason codes, config validation, generic profiles, tests, cross-platform lock. Grade-based targeting with OPM locality pay tables. SMTP email, Discord/Slack/ntfy delivery with a send ledger. GitHub Actions workflow, optional OS keychain secrets via `keyring`. `init` wizard, applicant-type presets, multiple profiles, `decide` command, HTML/CSV outputs. Optional AI add-on: résumé fit notes and an MCP server. The core never requires AI. |
| [v0.2.0](https://github.com/amv2/usajobs-monitor/releases/tag/v0.2.0) | Docker image and compose example with a built-in scheduler. AI fit ranking (strong, possible, stretch, unlikely) with an "AI gaps" line, several resume versions with the best one named per job, resume-first prompt caching, and ready-made providers for the Claude Code, Codex and Gemini CLIs and Ollama ([docs/AI.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/AI.md)) |
| [v0.3.0](https://github.com/amv2/usajobs-monitor/releases/tag/v0.3.0) | Closing-soon alerts with a configurable window, application tracking (interview, offer, rejected, withdrawn, application dates, days waiting), shorter per-job fit lines in email, and installing from PyPI with `pipx` |
| [v0.3.1](https://github.com/amv2/usajobs-monitor/releases/tag/v0.3.1) | Runs survive a single failed search (marked incomplete, failed searches named, nothing reported dropped), a security policy with private vulnerability reporting, and weekly CI with a dependency audit |
| [v0.3.2](https://github.com/amv2/usajobs-monitor/releases/tag/v0.3.2) | Looking up one posting by control number (`fit` and the MCP `screen_eligibility` and `explain_match` tools) finds that exact posting, not an unrelated one or none |
| [v0.4.0](https://github.com/amv2/usajobs-monitor/releases/tag/v0.4.0) | A built-in provider for OpenAI-compatible APIs (OpenAI, Gemini, OpenRouter, LM Studio and others) and an option to send each posting only the resume version that fits it (`resume_choice = "match"`) |
| [v0.4.1](https://github.com/amv2/usajobs-monitor/releases/tag/v0.4.1) | A `cancelled` status for postings the agency cancels after you apply (hidden like `withdrawn`, applied date kept), and titles with `&` saved and shown correctly |
| [v0.4.2](https://github.com/amv2/usajobs-monitor/releases/tag/v0.4.2) | `mismatch_terms` accept `*` and ignore spacing like the other term lists, search results are de-duplicated by control number, a blank report title uses the default, and an internal clean-up that removes unused code without changing any report |
| [v0.4.3](https://github.com/amv2/usajobs-monitor/releases/tag/v0.4.3) | The `claude-cli` provider says when the Claude Code CLI is signed out (or its sign-in expired), names `claude auth login`, and stops after the first posting instead of trying each one |
| [v0.4.4](https://github.com/amv2/usajobs-monitor/releases/tag/v0.4.4) | Every run lists your applications in progress (date applied, days waiting, last update, a 30-day no-update mark) in delivered messages and the HTML and Word reports, even after a posting closes, with an Applications sheet in the Excel tracker (`report.applications`) |
| [v0.4.5](https://github.com/amv2/usajobs-monitor/releases/tag/v0.4.5) | A fit note whose answer can't be read is asked for once more, and the unreadable answer is kept in the run folder (`usajobs_fit_raw_<control number>.txt`, never sent) so the cause can be found |
| [v0.5.0](https://github.com/amv2/usajobs-monitor/releases/tag/v0.5.0) | Decisions for many postings at once (`decide --listed`), each application's status on USAJOBS and a saved copy of its announcement, posting details (telework, remote, clearance, travel, supervisory) with optional filters, twin and re-post detection, optional searches by job series and agency, a webhook channel, an optional calendar file, number and date columns in the Excel tracker, clearer failure reasons, run-folder cleanup (`report.keep_runs`), and Python 3.15 support with a lighter PDF reader. USAJOBS credentials in the config file are now an error |
| [v0.5.1](https://github.com/amv2/usajobs-monitor/releases/tag/v0.5.1) | An optional filter that drops postings from departments or agencies you never want to see (`filters.excluded_agencies`, whole names as USAJOBS shows them, `*` for any ending) |
| [v0.5.2](https://github.com/amv2/usajobs-monitor/releases/tag/v0.5.2) | An optional setting for a long master resume (`ai.resume_is_master`): fit notes judge the experience it shows without counting its length, or a posting's page limit, against it, and say what a tailored version should lead with |
| [v0.5.3](https://github.com/amv2/usajobs-monitor/releases/tag/v0.5.3) | The `claude-cli` provider can use a one-year token from `claude setup-token`, saved in the keychain as `CLAUDE_CODE_OAUTH_TOKEN`, so scheduled runs keep writing fit notes after a `claude auth login` sign-in runs out; `check-config` and `credentials status` show whether the token is found |
| [v0.5.4](https://github.com/amv2/usajobs-monitor/releases/tag/v0.5.4) | An optional rule that keeps your own agency's postings on the watch list from the grade you choose, whatever they pay (`filters.current_agency`); with an OPM interchange agreement set, competitive-service postings that don't mention one are kept and flagged VERIFY ELIGIBILITY instead of dropped; NEW marks the first time a posting reaches one of your lists; the Docker image uses Python 3.15 |

### Possible next

Ideas, not promises:

- Each year's GS pay tables, once OPM publishes them.
- Fixes and small improvements that come out of issues and real runs.

Suggestions are welcome as [issues](https://github.com/amv2/usajobs-monitor/issues).

## Contributing

Issues and pull requests are welcome. Install the package first (the tests import it), then run them:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[ai,mcp,keyring]"   # the extras are optional; tests that need them skip without them
python -m unittest discover -s tests
```

Without installing, `PYTHONPATH=src python -m unittest discover -s tests` works too. The [tests workflow](https://github.com/amv2/usajobs-monitor/blob/main/.github/workflows/tests.yml) runs the same suite on Python 3.11 to 3.15, on Linux and Windows, for every pull request and once a week against the latest dependencies. Pull requests also run `ruff check --select E4,E7,E9,F` (unused imports and real mistakes, not style); the weekly run adds `pip-audit` on the installed dependencies.

Releases are cut as described in [docs/RELEASING.md](https://github.com/amv2/usajobs-monitor/blob/main/docs/RELEASING.md).

Please don't attach real configs, decisions files or reports to issues. Use the sample profile, or redact your copy first.

Found a security problem? Please report it privately as described in [SECURITY.md](https://github.com/amv2/usajobs-monitor/blob/main/SECURITY.md), not in a public issue.

## License

MIT, copyright 2026 amv2. See [LICENSE](https://github.com/amv2/usajobs-monitor/blob/main/LICENSE).

This project isn't affiliated with or endorsed by USAJOBS or the U.S. Office of Personnel Management. It uses the public [USAJOBS API](https://developer.usajobs.gov/) under its terms of use.
