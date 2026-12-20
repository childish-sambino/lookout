---
name: push
description: Send a push notification to the user's phone right away through Pushover. Use when a script or session needs to reach the user now: a time-sensitive alert, an unattended job that failed or needs a human, or an event a background loop was watching for. Also use to add a new app (its own Pushover token) to the sender.
argument-hint: [title and message]
---

# Push to the user's phone

lookout's `push` module sends one Pushover notification. Unattended jobs run through `joblog.Job` push their crashes at most once a day, through their own app (when the script passes `push_app=JOB.push_app` to `joblog.Job`) or else the shared `jobs` app (see lookout's README).

From a shell, in any repo whose `.venv` has lookout installed:

    .venv/bin/lookout push --title "Backup failed" --message "Nightly sync exited 1 after 3 retries" --app backup [--url URL] [--url-title TEXT] [--priority -1|0|1] [--dry-run]

From Python:

    from lookout import push
    push.send("Backup failed", "Nightly sync exited 1 after 3 retries", app="backup")

The app name is required in both forms, so a new caller can't push with another app's token by accident. `send` raises `push.PushError` when Pushover rejects the request or a Keychain entry is missing. The CLI prints a short error and exits 1. `--dry-run` prints what would be sent and touches neither the Keychain nor the network, so use it to check wording. Priority -1 is quiet, 0 is normal, and 1 bypasses the user's quiet hours. Titles are cut at 250 characters and messages at 1,024.

A job's app is its `push_app` in `jobs.toml`. `lookout install` refuses a job whose app is missing a Keychain item and prints the command to add it.

On iOS, tapping a push opens the Pushover app, not the URL; the URL shows there as a link under its `--url-title`, so reaching the page takes a second tap. Give the link a title that says where it goes ("Listing", "Build log").

## When to push

Push when the user has to act soon: a time-sensitive alert, an unattended job that failed or needs a human, or an event a background loop was watching for. Send each event once, and make the message say what happened and what to do, since it is read on a lock screen.

Don't push routine progress, results that can wait for the next session report, or anything with secrets or more personal data than the push needs. A push goes through a third party and sits on the lock screen.

## Keychain entries

Both live in the login keychain under the macOS user's account (`$USER`), and neither is printed or pasted into chat:
- `pushover-user`: the Pushover user key, shared by every app.
- `pushover-token-<app>`: that app's API token, one per app.
- `pushover-token-jobs`: the shared app for unattended jobs without their own `push_app`.

With `-w` last, `security` prompts for the value, so it never lands in shell history:

    security add-generic-password -U -a "$USER" -s pushover-user -w
    security add-generic-password -U -a "$USER" -s pushover-token-<app> -w

On Linux the same names are files in `~/.config/lookout/secrets`; store each with `.venv/bin/lookout secret set <name>`, which prompts for the value, or reads it from stdin when piped.

## The shared jobs app

1. At pushover.net, use "Create an Application/API Token" and name it Jobs.
2. Store its token: `security add-generic-password -U -a "$USER" -s pushover-token-jobs -w`.
3. Check it with `.venv/bin/lookout push --title "Jobs test" --message "The jobs app works." --app jobs`.

Until the token is stored, a crashing job logs `warning: push failed ... no Keychain password for service pushover-token-jobs ...` and tries again on its next crashing run, still at most one push a day. A job gets its own app by setting `push_app` in `jobs.toml` and passing `push_app=JOB.push_app` to `joblog.Job`, or by passing a `push` callable to `joblog.Job`.

## Adding an app

1. At pushover.net, use "Create an Application/API Token" and name it for the app.
2. Store its token as `pushover-token-<app>` with the command above.
3. Pass `--app <app>` to the CLI, or `app="<app>"` to `push.send`, or set `push_app = "<app>"` on the job in `jobs.toml` and pass `push_app=JOB.push_app` to `joblog.Job`. The app name also goes in the request's User-Agent.
