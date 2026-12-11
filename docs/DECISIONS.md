# Tracking jobs and applications

Each run remembers which postings it has shown you, flags new and closing-soon ones, and notes the ones that disappeared. What it can't know is what you did about a job. You record that with `usajobs-monitor decide`: applications, jobs to keep an eye on, and jobs you never want to see again. Start with the [README quickstart](../README.md#quickstart) if you haven't run the tool yet.

## Recording a decision

To record a decision, use the control number (the number at the end of the job's USAJOBS link):

```bash
usajobs-monitor decide 812345600 applied "submitted 10/14"
usajobs-monitor decide 812345600 applied --applied-on 2026-10-14   # record a past application date
usajobs-monitor decide 812345600 interview "phone screen 11/3"
usajobs-monitor decide 812349900 not_interested     # hidden from every later run
usajobs-monitor decide 812345600 cancelled "agency cancelled the posting 11/4"
usajobs-monitor decide 812349900 clear              # undo
usajobs-monitor decide                              # list your decisions and active applications
```

Status is one of:

- `applied`, `interview` or `offer`: an application in progress. It's flagged on every run and left out of the "Closing soon" list.
- `watching`: a job you're keeping an eye on. It's flagged on every run.
- `not_interested`, `rejected` or `withdrawn`: hidden from every later run (`not interested`, `not-interested` and `ni` work too).
- `cancelled`: the agency cancelled the posting after you applied. Hidden like `withdrawn`, but it records that the agency ended it, not you (`canceled` works too). Your applied date is kept, and a re-posted job comes back under a new control number.

## Re-posted and twin announcements

A decision belongs to one control number, but agencies often post a job twice at once (one announcement open to the public, one for federal employees) or re-post it later under a new number. Runs mark these, "also posted as #812345602" or "re-posted (earlier #812345600, you marked it not interested)", when the organization, series, grade range, title and a location all match. Set [`filters.hide_reposts_of_not_interested = true`](CONFIG_REFERENCE.md#filters) to hide them like the posting you marked not interested.

## Your applications

`decide` with no arguments counts your decisions by status, then lists active applications with how many days ago you applied and marks any with no update in 30 days. Every run lists them too, under "Your applications" at the end of the delivered message and in the HTML and Word reports, even after a posting closes and drops out of the search results; the Excel tracker gets an Applications sheet with every application, ended ones included. USAJOBS doesn't share your application's status, so that is only as current as what you record with `decide`. Set `report.applications = false` to leave it out. Decisions live in `paths.decisions_file`, a CSV you can also edit by hand (`decide` adds the `title`, `agency`, `applied_on` and `decided_on` columns when it writes):

```csv
control_number,status,note
812345600,applied,submitted 10/14
812349900,not_interested,
```

## Many postings at once

To record the same decision for several postings, list their control numbers before the status. To pass on everything a run listed except a few, use `--listed`:

```bash
usajobs-monitor decide 812349900 812349901 812349902 not_interested "wrong series"
usajobs-monitor decide --listed not_interested --except 812345600 812345700 --dry-run   # show what would change
usajobs-monitor decide --listed not_interested --except 812345600 812345700 --note "not this round"
```

`--listed` applies the status to every posting the latest run listed: its matches, watch list and near misses (closing-soon postings are on one of those lists). It skips postings you've already decided (applied, interview, offer, watching or any other status), so an application can't be hidden by accident; `--force` replaces those decisions too. `--except` leaves postings out (separate the numbers with spaces or commas), `--run` takes an earlier run's folder name from `reports/runs` instead of the latest run, and `--dry-run` prints what would change without saving anything. A note, after the status or with `--note`, goes on every posting. Runs made before `--listed` existed record only their top five near misses, so for those it leaves the other near misses alone and says so. `decide` prints what it recorded, what it skipped and why, and any number it didn't recognize.

Each `decide` that changes your decisions writes the file once and keeps the version before the change next to it as `job_decisions.csv.bak` (one copy, replaced by the next change). To undo a bulk change, copy it back.

## Keeping applications current

Two things keep your applications current, and both can be turned off:

- **The announcement's status on USAJOBS.** Each application in progress shows what USAJOBS says about the job itself, such as "USAJOBS: applications under review" or "USAJOBS: job canceled", in "Your applications" and in the `decide` list. That's the job's status, not your application's. When the job was canceled, it suggests the command to record that (`usajobs-monitor decide 812345600 cancelled`); your decision is never changed for you. It's one request per application in progress (at most 10 a run) to USAJOBS's Historic JOA API, which needs no API key; if one fails, the run goes on without the rest. USAJOBS doesn't document how quickly this data is updated. Turn it off with `report.application_status = false`.
- **A saved copy of the announcement.** USAJOBS drops a posting once it closes, so when you mark a job `applied`, `interview` or `offer`, its full announcement is saved in an `announcements` folder next to your decisions file: `812345600.html` to read in a browser (duties, qualifications, requirements, how to apply and the rest) and `812345600.json` with everything USAJOBS sent. Each run saves any application still missing one, while its posting is open. A saved copy is never replaced. Turn it off with `report.save_announcements = false`.
