# Getting results delivered

A run can send its results by email (any SMTP server), Discord, Slack, [ntfy](https://ntfy.sh) push notifications, or a webhook that hands them as JSON to a tool such as n8n, Zapier or Home Assistant. Add a `[delivery.<channel>]` table for each one you want; with none, reports simply stay in `paths.reports_dir` (a synced folder such as iCloud Drive, OneDrive or Dropbox works for reading them on your phone).

```toml
[delivery.email]
smtp_host     = "smtp.fastmail.com"   # or smtp.gmail.com, smtp.office365.com, ...
security      = "ssl"                 # "ssl" (port 465) or "starttls" (port 587)
username      = "you@example.com"
to_addresses  = ["you@example.com"]

[delivery.discord]                    # the webhook URL comes from the environment

[delivery.ntfy]
server = "https://ntfy.sh"
```

## What each channel gets

Email carries a short digest with each report in `report.formats` attached. The digest has the counts and one compact entry per listed job: its AI fit level when fit notes are on, agency, grade, closing date, the first sentence of the AI note (plus the main gap for Stretch and Unlikely fits), why a near miss was excluded, and a link, so it reads well on a phone; the full notes stay in the reports. Discord, Slack and ntfy get the same digest, cut to fit the service's length limit. The webhook gets the same jobs as a [versioned JSON document](CONFIG_REFERENCE.md#deliverywebhook) with pay, location, AI fit and your applications in progress, optionally signed so the receiver can check it came from you. Near misses are listed only when new, unless you set `delivery.near_misses = "all"`. To keep low fits out of your messages, set `delivery.hide_fit_levels = ["unlikely"]`: each list then says how many it left out, and the reports keep them. If fit notes could not be written or the run recorded a warning, the message opens with a line saying so. Every key is in the [config reference](CONFIG_REFERENCE.md#delivery).

## Secrets

**Secrets go in environment variables or your keychain**, like your API key ([README step 3](../README.md#3-add-your-credentials)). A password or webhook URL in the config file is an error, so a config you share or commit can't leak one.

| Variable | Used by |
|---|---|
| `USAJOBS_SMTP_PASSWORD` | Email, when `username` is set. Use an app password, not your account password. |
| `USAJOBS_DISCORD_WEBHOOK_URL` | Discord (Server settings → Integrations → Webhooks) |
| `USAJOBS_SLACK_WEBHOOK_URL` | Slack (an app with incoming webhooks) |
| `USAJOBS_NTFY_TOPIC` | ntfy. Anyone who knows a topic on the public server can read it, so pick a long random one. |
| `USAJOBS_NTFY_TOKEN` | ntfy, optional access token for a protected topic |
| `USAJOBS_WEBHOOK_URL` | Webhook: the URL to POST to, for example an n8n or Home Assistant webhook. `https://`, or `http://` only on your own network. |
| `USAJOBS_WEBHOOK_SECRET` | Webhook, optional. Signs each request (`X-Usajobs-Monitor-Signature`) so the receiver can check it. |
| `USAJOBS_SMTP_USERNAME`, `USAJOBS_EMAIL_FROM`, `USAJOBS_EMAIL_TO` | Optional. Override the email addresses, so a config in a shared repository needs none. `USAJOBS_EMAIL_TO` takes a comma-separated list. |

Each channel can read a different variable name instead, for example `password_env = "FASTMAIL_APP_PASSWORD"`.

## Try it before sending

Check your setup, then look at the messages before sending anything:

```bash
usajobs-monitor check-config --profile me    # says "ready" or what's missing, per channel
usajobs-monitor run --preview-delivery --profile me
```

`--preview-delivery` runs the search and writes every message format (`email.eml`, `email.txt`, `discord.json`, `slack.json`, `ntfy.json`, `webhook.json`) into the run's `delivery-preview` folder without reading any secret or sending anything. After that, a plain `usajobs-monitor run` searches and sends.

## How delivery behaves

- **A failed run never sends reports.** If the search (more than half of its searches) or report validation fails, each channel gets a short fixed notice and no attachments, never error text. Set `delivery.notify_on_failure = false` to skip the notice.
- **Why it failed stays on your computer.** `run` prints a short reason on standard error, such as `The USAJOBS API answered HTTP 401 Unauthorized. Check USAJOBS_EMAIL and USAJOBS_API_KEY.`, and saves it in the run's `outcome.json`. To see the full error on screen, run `usajobs-monitor search --profile <name>` (or `--config <file>`). [More in the config reference](CONFIG_REFERENCE.md#why-a-run-failed).
- **Nothing is sent twice.** Each channel records its result in the run folder (`delivery-email.json` and so on). Once a channel has accepted a run, or might have (a connection dropped mid-send), it won't send that run again. Only failures that prove nothing went out, such as a refused connection or a temporary rejection, are retried, up to `delivery.max_attempts` times.
- **"Accepted" means the server took the message.** It doesn't prove it reached your inbox or phone.
- **Retry a delivery without searching again** with `usajobs-monitor deliver <run id>` (or `deliver latest`). Channels that already accepted the run are skipped. If a channel says acceptance is uncertain, check whether the message arrived; to send it anyway, delete that channel's `delivery-<channel>.json` from the run folder and retry.
- `run` exits with 0 when the search worked and every channel accepted (or none is configured), 1 when the search failed, and 2 when delivery wasn't confirmed. Schedulers can alert on a non-zero exit.
