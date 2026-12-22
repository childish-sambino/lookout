# lookout

launchd and systemd jobs from a `jobs.toml` manifest, a local Jobs page, Pushover pushes, and job logs. A repo lists
its background jobs in one file; lookout installs them (as launchd agents on macOS, as systemd user units on Linux),
switches them on and off, and checks the file and everything it names.

Standard library only at runtime (the one exception is a vendored copy of [tomli](src/lookout/_vendor/README.md) for
reading TOML on Python 3.9 and 3.10). It runs on macOS's `/usr/bin/python3` (3.9) and on Linux with Python 3.9 or
newer.

## Install in another repo

Each repo that uses lookout gets its own gitignored `.venv`, built on uv's own Python 3.9, with lookout installed
editable from a clone. uv's build carries a current OpenSSL; macOS's `/usr/bin/python3` has LibreSSL 2.8.3, which some
servers refuse:

```sh
uv venv --managed-python --python 3.9 .venv && uv pip install --python .venv/bin/python -e ~/path/to/lookout
```

Add `.venv/` to the repo's `.gitignore`. Without uv (and with the LibreSSL limit):

```sh
/usr/bin/python3 -m venv .venv && .venv/bin/python -m pip install -U pip && .venv/bin/python -m pip install -e ~/path/to/lookout
```

The `pip install -U pip` matters because the pip that ships with `/usr/bin/python3` is older than 21.2 and can't do
PEP 660 editable installs.

Run scripts with `.venv/bin/python -I scripts/x.py` and the CLI as `.venv/bin/lookout`. `pip install --user` doesn't
work for this: `python3 -I` turns off user site-packages, so a user install can't be seen. A venv keeps its own
site-packages under `-I`. Installing into Homebrew's Python is blocked by PEP 668 and dropped by every Homebrew
upgrade.

## Writing a jobs.toml

One file per repo, at the repo root.

```toml
[repo]
label_prefix = "io.github.example.myrepo"  # required; an agent's label is <label_prefix>.<agent name>
python = ".venv/bin/python"                # optional; this default is what {python} expands to
group = "Houses"                           # optional; the Jobs page heading for this repo's jobs and panels
                                           # (default: the repo folder's name)
setup = ["test -x .venv/bin/python || uv venv --managed-python --python 3.9 .venv",
         "uv pip install --python .venv/bin/python -e ../lookout"]  # optional; shell lines `lookout deploy` runs on
                                           # the target from the repo folder to build its venv (this is the default)

[jobs.<id>]                        # id: [a-z0-9][a-z0-9-]*
title = "Deal watch"               # required
group = "Houses"                   # optional; a heading of its own for this job (default: the repo's group)
about = "..."                      # optional, shown on the Jobs page
push_app = "my-app"                # optional; Pushover app for the job's pushes and crash pushes (none = shared "jobs")
preflight = ["{python}", "-I", "scripts/x.py", "preflight"]  # optional; run from the repo before anything stops
busy = ["{python}", "-I", "scripts/x.py", "busy"]  # optional; exits 0 while a deploy mustn't restart the job
config = "data/x/config.json"      # optional; the JSON file the settings edit (repo-relative, no "..")
logs = ["tmp/x/poll.log"]          # optional; logs shown on the page (default: every agent's log)
activity = "Polled"                # optional; label for the last-activity column (default "Logged")
hidden = false                     # optional; true keeps the job off the page
links = [{ label = "Open", url = "http://..." }]               # optional
after_off = [["/abs/cmd", "arg"]]  # optional; commands run after the agents stop
hosts = ["mac", "server"]          # optional; the machines the job runs on (default: all); see Hosts
secrets = ["gmail-app-password", "duolingo-token-*"]  # optional; secrets `lookout deploy` copies (a trailing * is a prefix)
files = ["data/state.json"]        # optional; gitignored files or folders `lookout deploy` seeds (repo-relative, no "..")

[[jobs.<id>.agents]]               # one or more, listed in start order (stopped in reverse)
name = "poll"                      # required: [a-z0-9][a-z0-9-]*
command = ["{python}", "-I", "scripts/x.py", "poll"]  # required; command[0] must be a path
interval = 120                     # exactly one of interval (seconds) ...
# keep_alive = true                # ... or keep_alive
throttle = 60                      # optional; launchd ThrottleInterval, or systemd RestartSec for keep_alive
log = "tmp/x/poll.log"             # required; stdout and stderr
cwd = "."                          # optional; defaults to the repo
env = { PATH = "..." }             # optional; PATH defaults to /opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin

[[jobs.<id>.sections]]
title = "Search criteria"          # required
note = "..."                       # optional

[[jobs.<id>.sections.fields]]
path = "requirements.max_price"    # dotted path into the config JSON
label = "Price cap ($)"
kind = "int"                       # bool | int | float | list
help = "..."                       # optional
default = 0                        # optional; what the job uses when the key is missing
min = 0                            # optional; int and float fields default to min 0
max = 1                            # optional

[panels.<id>]                      # id: [a-z0-9][a-z0-9-]*
title = "Rooms"                    # required
about = "..."                      # optional, shown above the log
command = ["bin/rooms"]            # required; command[0] must be a path. lookout appends a verb (see Panels)
log = "tmp/rooms.log"              # required; on and off runs append their output here
links = [{ label = "Open", url = "http://..." }]   # optional; always shown on the panel's row
hosts = ["mac"]                    # optional; the machines whose Jobs page shows the panel (default: all)
```

Placeholders work in every string: `{repo}` (the resolved repo path), `{python}`, and `{home}`. Write `{{` and `}}`
for a literal brace; any other name is an error. A relative `command[0]`, `log`, `cwd`, `config`, `logs`, or a panel's
`command[0]` and `log` resolves against the repo. Other command items are passed as written, since the agent's
WorkingDirectory is its `cwd`. `command[0]` (and the first item of `preflight`, `busy`, each `after_off` command, and a panel's
`command`) must be a path, not a bare command name, so launchd and systemd never depend on their PATH to find it.

Unknown keys are errors, which catches typos. So are duplicate labels, a `config`, `logs`, or `files` path that is
absolute or contains `..`, an agent with both or neither of `interval` and `keep_alive`, an unknown field kind, a
`hosts` entry that isn't a lowercase machine name, and a `secrets` entry that isn't a secret name (optionally ending in
`*`). `[repo] setup` lines are shell commands for another machine, so placeholders in them stay as written.

`group`, `about`, `links`, `hidden`, `logs`, `activity`, `sections`, and `panels` are for [the Jobs page](#the-jobs-page).

### A worked example

```toml
[repo]
label_prefix = "io.github.example.listings"

[jobs.poll]
title = "Listing poll"
about = "Checks the feed every 15 minutes and pushes new matches."
push_app = "listings"
preflight = ["{python}", "-I", "scripts/poll.py", "preflight"]
config = "data/poll/config.json"
logs = ["tmp/poll.log"]
activity = "Polled"

[[jobs.poll.agents]]
name = "poll"
command = ["{python}", "-I", "scripts/poll.py", "run"]
interval = 900
log = "tmp/poll.log"

[[jobs.poll.sections]]
title = "Criteria"

[[jobs.poll.sections.fields]]
path = "max_price"
label = "Price cap ($)"
kind = "int"

[[jobs.poll.sections.fields]]
path = "notify.new"
label = "Push new matches"
kind = "bool"
default = true
```

`.venv/bin/lookout check` validates it. `.venv/bin/lookout install poll` runs `scripts/poll.py preflight` first,
checks the secrets for the `listings` push app, then, on macOS, writes `io.github.example.listings.poll.plist` into
`~/Library/LaunchAgents` and starts it. On Linux it writes `io.github.example.listings.poll.service` and `.timer` into
`~/.config/systemd/user` instead (see [Running on Linux](#running-on-linux)).

## Using push and joblog

```python
import sys
from pathlib import Path

from lookout import joblog, manifest, push

push.send("Title", "Message", url="https://example.com", app="my-app")  # raises push.PushError

REPO = Path(__file__).resolve().parent.parent
JOB = manifest.job(REPO, "poll")          # the job's entry in jobs.toml
LOG = JOB.agent("poll").log               # a Path
log = joblog.get(__name__)

def body():
    log.info("checking")
    return 0

sys.exit(joblog.Job("poll", LOG, title=JOB.title, log_hint=JOB.rel(LOG), push_app=JOB.push_app).run(body))
```

- `joblog.get(name)` returns a logger. Plain mode (outside a job) writes bare lines to stderr; `print()` stays for a
  command's own output.
- `Job(...).run(body)` stamps every line, writes the start and end lines (`<name> end: ..., exit N`), moves a log over
  about 1 MB aside to `<log>.1`, and turns an exception into a logged traceback, exit 1, and one `<title> crashed`
  push a day. The push goes through a callable passed as `push=` when there is one, else the job's `push_app`, else
  the shared `jobs` app. `quiet=True` writes an end line only when something happened or on the first run of the day.
- `joblog.failing(state, key, failed)` counts the runs in a row where a check failed, so an outage push can wait for
  a few in a row.
- `joblog.rotate(path)` does the same log move for scripts that don't use `Job`.
- `jsonfile.load(path, default)` and `jsonfile.save(path, obj)` read and write JSON atomically, keeping a file's mode.

A `push` skill for Claude Code sessions is in [skills/push](skills/push/SKILL.md). It covers when to push, the CLI, and adding an
app. A repo can link it into its own `.claude/skills/`.

## Secrets

Secrets are never printed, and each is stored by name:

| Name | Holds |
| --- | --- |
| `pushover-user` | the Pushover user key, shared by every app |
| `pushover-token-<app>` | that app's API token, one per `push_app` |
| `pushover-token-jobs` | the shared `jobs` app, used for crash pushes by jobs with no `push_app` |
| `healthcheck-url` | the ping URL of a dead-man check, read by [`lookout heartbeat`](#dead-man-check) |

On macOS they live in the login Keychain under the macOS user's account:

```sh
security add-generic-password -U -a "$USER" -s pushover-token-my-app -w
```

With `-w` last, `security` prompts for the value, so it stays out of shell history.

On Linux each is one file in `~/.config/lookout/secrets`: the folder is mode 0700 and each file 0600, written
atomically. Reading a file that isn't owned by you or that any group or other bit can reach is refused, the way ssh
treats keys. A name is letters, digits, dots, underscores, and hyphens, starting with a letter or digit.

```sh
.venv/bin/lookout secret set pushover-token-my-app      # prompts, or reads stdin when it's piped
.venv/bin/lookout secret list pushover-               # the stored names that start with a prefix
```

Piping moves a value from one machine to another without printing it (the repo's venv has to exist on the
server first; see the runbook below):

```sh
security find-generic-password -a "$USER" -s pushover-user -w | ssh -i ~/.config/lookout/deploy_ed25519 <user>@<address> 'cd workspace/<repo> && .venv/bin/lookout secret set pushover-user'
```

`lookout install` refuses a job whose push app is missing a secret and prints the command that stores it. The
config folder is always `~/.config/lookout`, even when `XDG_CONFIG_HOME` is set, because launchd and systemd jobs
don't see the shell's environment.

## Running on Linux

lookout installs a job's agents as systemd user units, so they run as an ordinary user, with no root and no
`/etc`. It needs:

- systemd 240 or newer (Debian 12 and Raspberry Pi OS bookworm ship 252);
- lingering for the user (`sudo loginctl enable-linger <user>`); without it, jobs stop at logout and don't start after
  a reboot, so `lookout install` refuses until it's on;
- [uv](https://docs.astral.sh/uv/) to build each repo's venv, and rsync to copy the repos.

What each part of a jobs.toml agent becomes:

| jobs.toml | systemd |
| --- | --- |
| `command`, `cwd` | `ExecStart=` (every argument quoted) and `WorkingDirectory=` |
| `interval = N` | a `.service` plus a `.timer` with `OnActiveSec=1s` (runs at install and after a reboot, like launchd's RunAtLoad), `OnUnitActiveSec=Ns`, and `AccuracySec=1s`; a timer never starts a second copy of a running service |
| `keep_alive = true` | a `.service` with `Restart=always`, `StartLimitIntervalSec=0` (systemd would otherwise give up after 5 starts in 10 seconds, which launchd never does), and `WantedBy=default.target` |
| `throttle` | `RestartSec=` for a keep_alive agent (10 seconds when unset); ignored for an interval agent, since the timer spaces the runs |
| `env` | `Environment=` lines, with `PATH` defaulting to the same value as on macOS |
| `log` | `StandardOutput=append:` and `StandardError=append:` |

`lookout on` and `off` enable and disable the timer (or the service), so a job stays off across reboots, and `lookout
list` and the Jobs page read `systemctl --user show`. A unit that fails to start never runs Python, so a job's own
crash push can't report it.

`lookout deploy` ([below](#deploying-to-another-machine)) does the following for you. To prepare a fresh Debian or
Ubuntu server for it, run [scripts/bootstrap-debian.sh](scripts/bootstrap-debian.sh) once as the login user (it uses
sudo), from the clone on the machine you deploy from:

```sh
ssh -i ~/.config/lookout/deploy_ed25519 <user>@<host> 'bash -s' -- --timezone America/Chicago < scripts/bootstrap-debian.sh
```

It installs rsync, git (for a repo that depends on a package from git), and the other packages lookout's jobs need,
uv, turns lingering on, adds a swapfile when there is no swap, and turns on unattended upgrades (the distribution's
default updates, security fixes included) with a reboot window. Unless told not to, it also makes ssh key-only (only
when `~/.ssh/authorized_keys` already has a key `ssh-keygen` can read and sshd allows public-key login, so it can't
lock you out) and turns on a firewall that allows ssh. It is safe to run again: each step says what it did or that it
was already done, and a second run changes nothing. Apt and installer output goes to
`~/.cache/lookout-bootstrap/`.

| Option | Does |
| --- | --- |
| `--timezone ZONE` | sets the timezone (default: unchanged) |
| `--swap SIZE` | the swapfile size when the machine has no active swap (default `2G`; `0` skips swap) |
| `--reboot-time HH:MM` | when unattended upgrades may reboot (default `03:30`) |
| `--chromium` | also installs the system libraries Playwright's Chromium needs |
| `--cloudflared` | also installs `cloudflared` from Cloudflare's apt repository, for [a tunnel run as a job](docs/server.md#publishing-the-jobs-page-behind-a-sign-in), and lets unattended upgrades update it (a running tunnel uses the new binary from its next restart) |
| `--rclone` | also installs `rclone`, for [the backup](docs/server.md#backups) |
| `--no-harden` | skips the ssh and firewall changes |

By hand, the rest of the setup is, in this order (the secrets go in after the venv exists, since `lookout secret set` runs from it):

```sh
# 1. On the server, once: run the bootstrap script above (or turn lingering on and install uv and rsync yourself).
mkdir -p ~/workspace
# 2. From the Mac, for lookout and for each repo, copy the code and the config:
cd ~/path/to/repo
git ls-files -z --cached --others --exclude-standard \
  | rsync -a --from0 --files-from=- -e "ssh -i ~/.config/lookout/deploy_ed25519" ./ <user>@<host>:workspace/<repo>/
rsync -a -e "ssh -i ~/.config/lookout/deploy_ed25519" data/<config>.json <user>@<host>:workspace/<repo>/data/
# 3. On the server, build the repo's venv (this is what puts `lookout` in .venv/bin):
cd ~/workspace/<repo> && uv venv --managed-python --python 3.9 .venv && uv pip install --python .venv/bin/python -e ../lookout
# 4. From the Mac, for each secret:
security find-generic-password -a "$USER" -s <name> -w \
  | ssh -i ~/.config/lookout/deploy_ed25519 <user>@<host> 'cd workspace/<repo> && .venv/bin/lookout secret set <name>'
# 5. On the server:
.venv/bin/lookout install <job>
```

[docs/server.md](docs/server.md) covers the rest of running jobs on a server: choosing a host, moving jobs without
running them twice, backups to Google Drive, publishing the Jobs page behind a sign-in, and rebuilding from nothing.

## Hosts

A machine has a name, and a job or panel with a `hosts` list runs only on the machines it names. A job without one
runs everywhere, as before. A machine's name is the `name` in `~/.config/lookout/config.toml`; with none, a Mac is
named `mac` and a Linux machine is unnamed (jobs with a `hosts` list don't install there until it has a name). The same
file lists the machines `lookout deploy` reaches and the extra names the Jobs page answers to:

```toml
name = "mac"                                   # this machine, for jobs.toml `hosts` (default: "mac" on macOS)
known_hosts = ["mac"]                          # other machines' names a `hosts` list may use; a deploy adds the
                                               # deploying machine's name here on the target

[serve]
allowed_hosts = ["server.example.ts.net"]      # extra names the Jobs page answers to, e.g. through tailscale serve

[hosts.server]                                 # a machine `lookout deploy server` reaches
address = "203.0.113.10"                       # or its Tailscale name
user = "jobs"
key = "~/.config/lookout/deploy_ed25519"       # the default
port = 22                                      # the default
workspace = "~/workspace"                      # where the repos sit side by side (the default)
```

What `hosts` changes:

- `lookout install JOB` and `lookout on JOB` refuse a job that runs elsewhere (`lookout off` and `uninstall` always
  work, so a job moved to another machine can still be stopped here). `lookout install --all` installs every job that
  runs here, hidden ones included, prints `skipped <id>` for the rest, and goes on after a failure.
- `lookout list` marks a job `(runs on server)`. `lookout check` warns about a host that isn't this machine, a
  `[hosts.<name>]`, or in `known_hosts`, and about a job that runs elsewhere but is still installed here.
- The Jobs page leaves out a job or panel that doesn't run here. A job that moved away but is still installed here
  stays listed so it can be switched off.

## Deploying to another machine

`lookout deploy HOST` copies a repo (and lookout itself) to a Linux machine over SSH and installs the repo's jobs that
run there (the jobs with no `hosts` list, and those naming HOST; `--job ID`, repeatable, limits it to some). The
remote layout mirrors the Mac's sibling-repo layout: `~/workspace/lookout`, `~/workspace/<repo>`. A deploy is meant to
be repeated. It never turns an installed job on or off and never replaces a job's own state files. A job that is on
gets reinstalled to pick up the new code, which stops a run in progress, just as `lookout install` does. It does these
in order, and everything that can refuse does so before the first remote call:

1. Load and check the repo's `jobs.toml`; a linked git worktree and any check error refuse, and so does a `--job`
   that isn't in the repo or doesn't run on HOST.
2. Refuse a job that is on here (any one of its agents loaded and not disabled) and would also run on HOST: one with
   no `hosts` list (give it `hosts = ["mac"]` to keep it here, or `lookout off` it to move it) or one whose `hosts`
   leaves this machine out. A job whose `hosts` names both machines is meant to run on both. `--off` skips this check.
3. Collect the secrets of the jobs being deployed: `pushover-user` and the job's push token (required when it has a
   `push_app`), the shared jobs push token (optional), every exact `secrets` entry (required), and each `prefix*`
   entry's matches. A missing required name refuses with the command that stores it.
4. Probe the target (`ssh HOST sh -s`): it must be Linux with uv, rsync, and lingering on for the user. The probe also
   reports whether the repo is already there and which seeds exist.
5. rsync lookout, then the repo, sending `git ls-files --cached --others --exclude-standard` minus a root-level
   `data/`, `.venv/`, and `tmp/` and minus every job's seeds (the `config` and `files` paths, whichever job owns
   them). Files deleted here are removed there on the next deploy (from the list sent last time); nothing the target
   made itself and no seed is touched.
6. Seed the deployed jobs' `config` and `files`, each only when the target doesn't have it yet (a folder that exists
   there is skipped whole), so a redeploy never replaces the live state the server has kept.
7. Run the repo's `[repo] setup` on the target (default: build a Python 3.9 venv with uv and install `../lookout`
   into it).
8. Run `lookout _receive` there with one JSON payload on stdin: the target is named `HOST` in its config (and
   records this machine's name in `known_hosts`), the secrets are stored (mode 0600, existing ones kept), and each
   job is installed. A job that was already installed there is reinstalled in the state it was in, so an on job
   restarts with the new code and an off job stays off; only a job installed for the first time starts, unless
   `--off`. Switch an existing one with `lookout on` or `lookout off` on the target.

Secret values are read only after every refusal has passed, travel only on that one stdin, and are never on a command
line or in any output. Personal data never travels with the code: `data/`, `.venv/`, `tmp/`, and anything gitignored
stay where they are, except the config and `files` a job names.

A deploy stops and starts every job it installs, and replaces the code under the rest of the repo's jobs. A job that runs for hours (a session that lasts the trading day, say) can refuse that with a `busy` command in jobs.toml. Before anything is copied, deploy runs it on the target, in the repo's copy there, for every job of the repo that has one, whichever jobs are being deployed. Exit 0 means the job is mid-run, and the deploy stops with the command's last line as the reason. Exit 1 means it may be restarted. Any other exit also stops the deploy, since it couldn't tell; that happens once when the copy on the target predates the command, and `--force` while the job is idle gets past it.

Deploy copies the working tree, not the last commit. So it refuses when the repo or the lookout clone has uncommitted changes to tracked files, which would otherwise reach the target half-done, whether the edit is yours or another session's. Commit them or set them aside, or pass `--allow-dirty`. Untracked files that aren't ignored are copied either way.

| Flag | Does |
| --- | --- |
| `--job ID` | deploys only that job and its seeds and secrets (repeatable) |
| `--off` | installs the jobs added now off, and skips the on-here check; jobs already installed there keep their state |
| `--overwrite-files` | replaces the target's copy of the deployed jobs' `config` and `files`; needs `--job` once the repo is on the target, so it replaces only the named jobs' files (a file another job also lists included) |
| `--update-secrets` | replaces secrets the target already has |
| `--force` | skips the jobs' `busy` commands |
| `--allow-dirty` | deploys even with uncommitted changes to tracked files |
| `--when-idle` | stages the deploy: copies now, and the target applies it once the repo's jobs are idle (below) |
| `--not-before HH:MM` | with `--when-idle`, which it implies: not before the next time the local clock reads this |
| `--dry-run` | prints every command, with secret values hidden, and runs none |

### Staging a deploy for later

A job that is busy refuses a deploy, and waiting for it means keeping the deploying machine awake. `lookout deploy HOST --when-idle` splits the deploy in two so that machine can leave. It makes every check a deploy makes, copies the code to a folder of its own under `.staged/<repo>/` in the target's workspace, beside the live folders, stores any new secrets, seeds the files the target lacks, and hands the target the rest: the job list, the setup commands, and the jobs' `busy` commands. Nothing that is running is touched.

The target applies it. A job there runs `lookout apply-staged` every minute. Once none of the repo's `busy` commands says its job is mid-run (and the time has come, with `--not-before`), it copies the staged code over the live folders, runs the setup, and installs the jobs, which is how every deploy ends. It pushes through the jobs app when a stage is applied and when one fails. A stage that fails, or is cut off partway by a crash or a reboot, is kept, marked, pushed, and not tried again. A `busy` command that exits with anything but 0 or 1, or doesn't answer in a minute, is no answer: the stage waits, and a push says it is stuck. If another repo's deploy brought a newer lookout after the stage was made, the stage's older copy of lookout is left out.

The target's [Jobs page](#the-jobs-page) shows a line above the jobs for each stage and what it is waiting for, in red when it failed. `lookout staged HOST` lists what is staged there and what each is waiting for, and `lookout staged HOST --cancel REPO` drops one. A newer stage of a repo replaces the older, and an ordinary deploy drops what is staged before it copies anything. While a stage is being applied, which takes seconds, a deploy or another stage of that repo is refused. A repo's first deploy can't be staged, and neither can `--overwrite-files`, `--force`, or the repo that holds the job below: applying it would stop the job that is applying it.

The target needs the timer once. Give one repo that is deployed there a job like this, and deploy that repo the ordinary way, always:

```toml
[jobs.staged-deploys]
title = "Staged deploys"
about = "Applies a deploy staged with --when-idle once the repo's jobs are idle."
hidden = true
hosts = ["server"]

[[jobs.staged-deploys.agents]]
name = "staged-deploys"
command = ["{python}", "-I", "-m", "lookout", "apply-staged"]
interval = 60
log = "tmp/staged-deploys.log"
```

The target needs a user with `sudo loginctl enable-linger <user>` done once, [uv](https://docs.astral.sh/uv/) and
`rsync` installed (the [bootstrap script](#running-on-linux) does all three), and the public half of the deploy key in `~/.ssh/authorized_keys`. Deploy calls the `ssh` binary
with `IdentitiesOnly=yes` and `ForwardAgent=no`, offering only the one key, so no agent reaches the server.

Give each job that stays on the Mac `hosts = ["mac"]`, so deploying its repo leaves it behind. To move a job to the
server:

1. Add `hosts = ["server"]` to the job.
2. `lookout off <job>` on the Mac (or `lookout uninstall <job>`), so it doesn't run in both places.
3. `lookout deploy server --job <id> --off`, and add `--overwrite-files` if the job carries state in `files` so the
   server starts from the Mac's newest copy. Other jobs of the repo aren't touched, and their state files aren't
   replaced, except a file both jobs list (a shared config, say), which takes the Mac's copy.
4. `ssh -i ~/.config/lookout/deploy_ed25519 <user>@<address> 'cd workspace/<repo> && .venv/bin/lookout on <job>'`.

## CLI

Every command except `secret`, `serve`, `push`, and `heartbeat` takes `--repo DIR`; without it, the repo is the nearest folder above the working
directory that has a `jobs.toml`.

| Command | Does |
| --- | --- |
| `lookout list` | each job as on, off, or not installed, with each label and its launchd or systemd state |
| `lookout check` | validates `jobs.toml`. Errors: a manifest problem, a `config.toml` that can't be read, or a relative `*.py` argument that's missing. Warnings: a missing executable, a config that's missing or isn't JSON, a missing secret (push or `secrets`), a missing `files` path, an unknown `hosts` name, a job that runs elsewhere but is installed here. Exits 1 on errors |
| `lookout install JOB [--off]` | checks, then writes each agent's plist (macOS) or units (Linux) and starts the agents in listed order; `--off` leaves them disabled and stopped |
| `lookout install --all [--off]` | the same for every job that runs on this machine (see [Hosts](#hosts)), skipping the others |
| `lookout uninstall JOB` | stops the agents (last listed first) and removes their plists or units |
| `lookout on JOB`, `lookout off JOB` | switches an installed job's agents; off survives a restart |
| `lookout secret set NAME`, `lookout secret list [PREFIX]` | stores a secret in `~/.config/lookout/secrets` (Linux; on macOS use `security`), prompting for the value or reading it from stdin; lists the stored names (on macOS, the Keychain's) |
| `lookout deploy HOST [--job ID] [--off] [--overwrite-files] [--update-secrets] [--force] [--allow-dirty] [--when-idle] [--not-before HH:MM] [--dry-run]` | copies the repo and lookout to HOST and installs its jobs there; see [Deploying to another machine](#deploying-to-another-machine) |
| `lookout staged [HOST] [--cancel REPO]` | lists the deploys staged on this machine, or on HOST, and what each waits for; `--cancel` drops one |
| `lookout apply-staged` | applies every staged deploy whose jobs are idle; a timer on the target runs it (see [Staging a deploy for later](#staging-a-deploy-for-later)) |
| `lookout serve --scan DIR [--repo DIR] [--port N]` | serves [the Jobs page](#the-jobs-page) |
| `lookout push --title T --message M --app NAME` | sends a push; `--dry-run` prints what would go |
| `lookout heartbeat [--dry-run]` | pings the `healthcheck-url` secret's URL with this machine's state; see [Dead-man check](#dead-man-check) |

`install` checks everything before it touches launchd or systemd, so a mistake never stops a running agent. It refuses when:

1. the job's `hosts` list leaves this machine out;
2. the repo is a linked git worktree (agents run from the main checkout);
3. an agent's `{python}` is missing (the error names the command that builds the venv);
4. `push_app` is set and `pushover-user` or `pushover-token-<app>` is missing;
5. the `preflight` command exits non-zero (it runs from the repo, and its last line goes in the error).

## Dead-man check

If the machine dies or its timers stop, nothing on it can say so. `lookout heartbeat` pings an outside
[Healthchecks.io](https://healthchecks.io) check (or any compatible service) that alerts when the pings stop, and
Healthchecks can send that alert to the phone through its Pushover integration.

1. Make a free check with a period of 10 minutes and a grace time of 20 minutes, and add its Pushover integration.
2. Store its ping URL as the secret `healthcheck-url`. The URL is the credential, so lookout never prints or logs it
   and names only its host. On the machine that runs the job: `.venv/bin/lookout secret set healthcheck-url`
   (on macOS, `security add-generic-password -U -a "$USER" -s healthcheck-url -w`). A job that lists the name in
   `secrets` has `lookout deploy` copy it from the deploying machine's store, so storing it once on the Mac is enough.
3. Add a job that runs it every 5 minutes. `hidden` keeps it off the Jobs page:

```toml
[jobs.heartbeat]
title = "Heartbeat"
hidden = true
hosts = ["server"]
secrets = ["healthcheck-url"]

[[jobs.heartbeat.agents]]
name = "heartbeat"
command = ["{python}", "-I", "-m", "lookout", "heartbeat"]
interval = 300
log = "tmp/heartbeat.log"
```

Each ping is a POST whose text body shows on the check's dashboard: the host name, uptime, load average, free disk on
`/` and on the home folder's filesystem, memory and swap use, and the names of any failed lookout systemd units (left
out on macOS). The ping goes to the success URL unless the report finds a problem. Then it pings `<url>/fail`, which
makes Healthchecks alert, and the report starts with a `problems:` line. The problems are a root disk with under 10%
free, memory with under 10% available, swap more than 50% used, and a lookout unit that has stayed failed for 60
minutes across consecutive heartbeats. A job that fails once and recovers on its next run doesn't alert when it
runs more often than every 60 minutes; a job on a longer interval stays failed until its next run, so one failure
pages. A job that exits non-zero on purpose already pushes on its own. The first sighting of a failed unit is kept in
`$XDG_STATE_HOME/lookout/heartbeat.json` (`~/.local/state/lookout/heartbeat.json` by default). A unit that fails on
every run is active, not failed, while it runs, so a recorded unit keeps its time while systemd reports it active or
activating and drops out only when it is inactive (its last run succeeded). Each run first waits a random 0 to 90
seconds so it doesn't sample in lock-step with a job on the same interval. Healthchecks sends a recovery notice when
the next success ping lands.

A ping is tried up to 5 times, retrying connection errors, timeouts, 5xx answers, and 429 (honoring `Retry-After`),
and the command exits 1 when the last attempt fails. `--dry-run` prints the report without reading the secret, waiting,
touching the network, or writing the state file.

## The Jobs page

A row's State and Schedule follow the job's last listed agent, so list helpers (a model server, a proxy) first: agents start in listed order and stop in reverse.

`lookout serve` serves a page at `http://localhost:8765/jobs` with every job from every `jobs.toml` it finds: an
on/off switch, the service manager's state for each agent, the tail of its logs, and its settings.

```sh
.venv/bin/lookout serve --scan ~/Workspace --repo ~/elsewhere/repo --port 8765
```

`--scan DIR` reads `DIR/*/jobs.toml`, one level down, in folder-name order. `--repo DIR` names a repo outright. Both
repeat. Scanning skips linked git worktrees (a `.git` file instead of a folder), so a branch's copy of a manifest
never shows beside the real one. The page loads lookout's own code once, so when it runs as a job it stops as soon as the package's files change (a deploy, a pull, an upgrade) and its `keep_alive` agent starts it again on the new code; started from a terminal, it keeps running. Everything else is read again on every request, so an edit to a `jobs.toml` shows on the
next refresh. A manifest that doesn't load becomes one error row, with the error as its log, and the jobs beside it
still show. To keep the page running, declare it as a job in one repo's `jobs.toml` (`command = ["{python}", "-I",
"-m", "lookout", "serve", "--scan", "{repo}/.."]`, `keep_alive = true`, `hidden = true`) and `lookout install` it.

The page lists jobs and panels under group headings, in alphabetical order. A repo's jobs and panels share one
group, named by `group` under `[repo]` or else by the repo folder's name. A job or a panel with its own `group` sits
under that heading instead, so one repo can hold unrelated jobs and two repos can share a heading.

A job is addressed as `<repo folder>/<job id>`, so two repos can both have a job called `poll`. The page's
power switch runs the same code as `lookout on` and `lookout off`, including `after_off`.

**Settings.** A job with `config` and `sections` gets a Settings panel. Each field's `path` is a dotted path into
the config JSON, and a missing key shows the field's `default`. Saving checks every edited value first and writes
nothing if one fails: `bool` takes a yes or no, `int` a whole number, `float` a number, and `list` one entry per line.
`int` and `float` fields must be at least `min` (0 when not set) and at most `max`. The write is atomic and keeps every
other key in the file, including ones changed since the page loaded.

**Panels.** A panel is a card of items, each with an on/off switch, that a repo's own command reports and switches.
lookout appends a verb to the panel's `command` and runs it from the repo without a shell:

| Appended | Does | How lookout runs it |
| --- | --- | --- |
| `status` | prints `{"items": [...]}` as JSON and changes nothing | on every refresh, waiting up to 60 seconds |
| `on ITEM`, `on --all` | switches one item, or every item, on | in the background, in its own session, output appended to `log` |
| `off ITEM`, `off --all` | switches one item, or every item, off | the same |
| `cancel ITEM` | calls off a stop while the item reports `cancellable` | waiting up to 60 seconds |

Each item:

| Key | Required | Meaning |
| --- | --- | --- |
| `id` | yes | a string, unique in the panel; what `on`, `off`, and `cancel` get |
| `title` | yes | plain text |
| `on` | yes | true or false |
| `busy` | no | `"starting"` or `"stopping"` while a run is under way, else null; the item's switch waits until it clears |
| `cancellable` | no | true while a stop can still be called off |
| `state` | no | the State column's text; "On" or "Off" when missing |
| `problem` | no | shown in red in place of `state`, such as why the last run failed |
| `confirm_off` | no | a sentence the page shows before switching the item off |
| `url` | no | a link on the title |

A failing `status` or `cancel` exits non-zero, and the page shows its last stderr line (else stdout) without a leading
`error: `. Before an `on` or `off`, lookout refuses an item that's `busy`, runs nothing when every chosen item is
already in that state, and asks first when an item it would switch off has `confirm_off`. The answer to a switch shows
the launched items as busy; after that the page shows what `status` says, so a command whose runs take a while should
report them as `busy`. Every panel of every manifest gets a card above the jobs, in the order the manifests are found,
addressed as `<repo folder>/<panel id>`.

The server answers only to `localhost` and `127.0.0.1` on its own port, and a change (power, settings, panel switches) needs
the page's `X-Jobs: 1` header, so another site can't send one, even through a rebound hostname.

**From another machine.** The page binds `127.0.0.1` only. For a server, tunnel to it: `ssh -i ~/.config/lookout/deploy_ed25519 -L 8765:127.0.0.1:8765
<user>@<address>`, then open `http://localhost:8765/jobs` (the browser sends `Host: localhost:8765`, so no change is needed).
Over Tailscale, `tailscale serve --bg http://127.0.0.1:8765` publishes the page at the machine's tailnet name, and
`[serve] allowed_hosts = ["<name>.ts.net"]` in `~/.config/lookout/config.toml` makes the page accept that `Host` (and
its `https://` origin for changes); read once at startup, so restart the page after editing it (a `config.toml` the page can't read doesn't stop it: it
shows a config error row and accepts only the local names). Jobs and panels with a
`hosts` list that leaves the machine out are not shown.

## Tests

```sh
.venv/bin/python -I -m unittest discover -s tests -v
```

Offline: launchctl, systemctl, the Keychain, and the network are faked. CI runs them on Ubuntu and macOS, on Python
3.9 and 3.12 (`.github/workflows/tests.yml`).
