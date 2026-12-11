# Running on GitHub Actions

No computer to leave on? GitHub can run the monitor on its own servers. The repository includes a workflow, [`.github/workflows/usajobs-monitor.yml`](../.github/workflows/usajobs-monitor.yml), that searches and delivers on a schedule, and you can also start it by hand. A run takes a few minutes, well inside the free Actions minutes a private repository gets each month.

**Use a private copy.** Your profile describes your eligibility and possibly your current agency, and your decisions file and reports describe your job search. Anything in a public repository is public. The workflow won't run in a public repository at all, so forking this repo (forks of a public repo stay public) isn't enough.

## Setup

1. **Make a private copy.** The easiest way: on this repository's GitHub page, choose **Use this template → Create a new repository**, pick **Private**, and create it. That copies the code, including the workflow, into a private repository of your own with a fresh history.

   Or create a new **private** repository with no README and push this code to it:

   ```bash
   git clone https://github.com/amv2/usajobs-monitor.git my-usajobs
   cd my-usajobs
   git remote set-url origin https://github.com/YOU/my-usajobs.git
   git push -u origin main
   ```

   You can also use **Import repository** on GitHub, which copies a public repo into a new private one.

2. **Add your profile** as `search/usajobs-monitor.toml`, starting from `examples/usajobs-monitor.example.toml`. Paths in it are relative to the `search` folder, so with the defaults the decisions file is `search/job_decisions.csv` and reports go to `search/reports` on the runner. If you list résumés, put them in a folder under `search/` and point `paths.resume_folder` at it. The `.gitignore` excludes these file names so they can't be committed by accident in a public clone, so add them on purpose:

   ```bash
   git add -f search/usajobs-monitor.toml search/job_decisions.csv
   git commit -m "Add my search profile"
   git push
   ```

   Uploading them with **Add file → Upload files** on GitHub works too. To keep the profile somewhere else in the repository, set a repository variable named `USAJOBS_CONFIG` to its path.

3. **Add your secrets** under **Settings → Secrets and variables → Actions → New repository secret**. `USAJOBS_EMAIL` and `USAJOBS_API_KEY` are required; add the delivery secrets for the channels in your profile, with the same names as in [DELIVERY.md](DELIVERY.md#secrets): `USAJOBS_SMTP_PASSWORD`, `USAJOBS_SMTP_USERNAME`, `USAJOBS_EMAIL_FROM`, `USAJOBS_EMAIL_TO`, `USAJOBS_DISCORD_WEBHOOK_URL`, `USAJOBS_SLACK_WEBHOOK_URL`, `USAJOBS_NTFY_TOPIC`, `USAJOBS_NTFY_TOKEN`, `USAJOBS_WEBHOOK_URL` and `USAJOBS_WEBHOOK_SECRET`. For AI fit notes, add your provider's API key too (see **AI fit notes** below). Secrets never appear in logs. The workflow passes only these names, so leave `password_env`, `api_key_env` and the other `*_env` settings at their defaults.

4. **Try it.** Open the **Actions** tab, enable workflows if GitHub asks, pick **usajobs-monitor**, choose **Run workflow** and set mode to `preview`. That searches and writes the messages as files without sending anything. Download the run's `usajobs-reports-…` artifact to see the reports and the `delivery-preview` folder. Then run it again with mode `send`.

After that it runs on its own.

## Good to know

- **Schedule.** The default is 12:00 UTC on Monday, Wednesday and Friday, which is 7 AM Eastern in winter and 8 AM in summer. GitHub schedules are always in UTC; change the `cron:` line in the workflow file to pick other days or times. Scheduled runs can start several minutes late, and GitHub runs schedules only from the default branch.
- **Seen jobs are kept in the Actions cache.** Each run restores the previous run's job history, so NEW and dropped flags work as they do on your own computer, and saves the updated history for the next run. GitHub deletes a cache nobody has used for 7 days, so after a longer gap the next run starts a new baseline: the report says there's no earlier history, and nothing is flagged NEW until the run after it. Nothing is committed back to your repository.
- **AI fit notes.** The workflow can write them with the `anthropic` provider, or `openai` with an online service; the other providers need your own computer. Set up `[ai]` in your profile as in [AI.md](AI.md) and commit your resume under `search/` (the `.gitignore` excludes `resume.*`, so use `git add -f`). Then add a repository variable named `USAJOBS_EXTRAS` set to `ai`, which installs the Claude API client and PDF resume reading (it takes any extras, comma-separated), and a secret with your key: `ANTHROPIC_API_KEY`, or for `openai` the key variable [docs/AI.md](AI.md) lists for your service, such as `OPENAI_API_KEY` or `GEMINI_API_KEY`. Notes are kept in the Actions cache with the job history, so each run sends only postings it hasn't rated yet; after a gap of more than 7 days they're written again.
- **Reports are kept as run artifacts** for 30 days. Set a repository variable `USAJOBS_REPORT_DAYS` to change that (GitHub's limit is 90 days for private repositories).
- **Decisions.** Edit `search/job_decisions.csv` in the repository (GitHub's web editor is fine) and the next run picks it up.
- **Saved announcements** go to `search/announcements` on the runner, which isn't kept after the run. To keep copies, mark applications with `decide` on your own computer, or set `report.save_announcements = false` in the workflow's profile so runs don't look postings up for nothing.
- **Failures.** A run that fails to search or deliver fails the workflow, and GitHub emails you about failed runs by default. Re-running a failed workflow searches again rather than resending the old run.
- **Inactivity.** GitHub can disable scheduled workflows after 60 days with no repository activity; its documentation says this applies to public repositories. If it happens, re-enable the workflow from the **Actions** tab.
