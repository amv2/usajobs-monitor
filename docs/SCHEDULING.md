# Running on a schedule

New postings usually go up on weekdays, and many close within a week or two, so a run every Monday, Wednesday and Friday morning is a good start. Every option below runs the same command. Use the full path to `usajobs-monitor` so the scheduler doesn't depend on your shell setup. pipx and uv put it in `~/.local/bin` (`C:\Users\you\.local\bin` on Windows), and a virtual environment has it in `.venv/bin`. `which usajobs-monitor` (macOS/Linux) or `where usajobs-monitor` (Windows) prints it, with the virtual environment active if you use one.

To run it in a container instead, see [DOCKER.md](DOCKER.md); to run it on GitHub's servers with no computer left on, see [GITHUB_ACTIONS.md](GITHUB_ACTIONS.md).

## Linux and macOS: cron

Run `crontab -e` and add:

```cron
# 7:00 AM Monday, Wednesday, Friday
0 7 * * 1,3,5  . $HOME/.usajobs_env && /home/you/.local/bin/usajobs-monitor run --profile me >> /home/you/usajobs-cron.log 2>&1
```

cron doesn't read your shell profile, so put the `export` lines for your credentials ([README step 3](../README.md#3-add-your-credentials)) and delivery secrets ([DELIVERY.md](DELIVERY.md#secrets)) in `~/.usajobs_env` and protect that file with `chmod 600 ~/.usajobs_env`. If you stored everything in the macOS keychain instead, drop the `. $HOME/.usajobs_env &&` part. The keychain is readable while you're logged in. On Linux, cron jobs usually can't reach Secret Service, so keep using the env file there.

## macOS: launchd

cron works on macOS, but launchd also catches up on a run missed while the laptop was asleep. Save this as `~/Library/LaunchAgents/com.usajobs-monitor.plist`, replacing the paths:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.usajobs-monitor</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string><string>-c</string>
    <string>. "$HOME/.usajobs_env" &amp;&amp; /Users/you/.local/bin/usajobs-monitor run --profile me</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
  </array>
  <key>StandardOutPath</key><string>/Users/you/usajobs-launchd.log</string>
  <key>StandardErrorPath</key><string>/Users/you/usajobs-launchd.log</string>
</dict>
</plist>
```

Load it with `launchctl load ~/Library/LaunchAgents/com.usajobs-monitor.plist`. With credentials in the keychain you can drop `. "$HOME/.usajobs_env" &amp;&amp;` from the command.

## Windows: Task Scheduler

```powershell
$action  = New-ScheduledTaskAction -Execute "C:\Users\you\.local\bin\usajobs-monitor.exe" `
           -Argument "run --profile me"
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Wednesday,Friday -At 7am
Register-ScheduledTask -TaskName "usajobs-monitor" -Action $action -Trigger $trigger
```

The task picks up the user environment variables you set for your credentials and delivery secrets, and runs as you, so it can also read credentials saved with `usajobs-monitor credentials set`.
