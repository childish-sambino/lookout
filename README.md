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

[jobs.<id>]                        # id: [a-z0-9][a-z0-9-]*
title = "Deal watch"               # required
group = "Houses"                   # optional; a heading of its own for this job (default: the repo's group)
about = "..."                      # optional, shown on the Jobs page
push_app = "my-app"                # optional; Pushover app for the job's pushes and crash pushes (none = shared "jobs")
preflight = ["{python}", "-I", "scripts/x.py", "preflight"]  # optional; run from the repo before anything stops
config = "data/x/config.json"      # optional; the JSON file the settings edit (repo-relative, no "..")
logs = ["tmp/x/poll.log"]          # optional; logs shown on the page (default: every agent's log)
activity = "Polled"                # optional; label for the last-activity column (default "Logged")
hidden = false                     # optional; true keeps the job off the page
links = [{ label = "Open", url = "http://..." }]               # optional
after_off = [["/abs/cmd", "arg"]]  # optional; commands run after the agents stop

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
```

Placeholders work in every string: `{repo}` (the resolved repo path), `{python}`, and `{home}`. Write `{{` and `}}`
for a literal brace; any other name is an error. A relative `command[0]`, `log`, `cwd`, `config`, `logs`, or a panel's
`command[0]` and `log` resolves against the repo. Other command items are passed as written, since the agent's
WorkingDirectory is its `cwd`. `command[0]` (and the first item of `preflight`, each `after_off` command, and a panel's
`command`) must be a path, not a bare command name, so launchd and systemd never depend on their PATH to find it.

Unknown keys are errors, which catches typos. So are duplicate labels, a `config` or `logs` path that is absolute or
contains `..`, an agent with both or neither of `interval` and `keep_alive`, and an unknown field kind.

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
security find-generic-password -a "$USER" -s pushover-user -w | ssh <host> 'cd workspace/<repo> && .venv/bin/lookout secret set pushover-user'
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

By hand, in this order (the secrets go in after the venv exists, since `lookout secret set` runs from it):

```sh
# 1. On the server, once: lingering on (as root: loginctl enable-linger <user>), uv and rsync installed.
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

## CLI

Every command except `secret`, `serve`, and `push` takes `--repo DIR`; without it, the repo is the nearest folder above the working
directory that has a `jobs.toml`.

| Command | Does |
| --- | --- |
| `lookout list` | each job as on, off, or not installed, with each label and its launchd or systemd state |
| `lookout check` | validates `jobs.toml`. Errors: a manifest problem, or a relative `*.py` argument that's missing. Warnings: a missing executable, a config that's missing or isn't JSON, a missing secret. Exits 1 on errors |
| `lookout install JOB [--off]` | checks, then writes each agent's plist (macOS) or units (Linux) and starts the agents in listed order; `--off` leaves them disabled and stopped |
| `lookout uninstall JOB` | stops the agents (last listed first) and removes their plists or units |
| `lookout on JOB`, `lookout off JOB` | switches an installed job's agents; off survives a restart |
| `lookout secret set NAME`, `lookout secret list [PREFIX]` | stores a secret in `~/.config/lookout/secrets` (Linux; on macOS use `security`), prompting for the value or reading it from stdin; lists the stored names |
| `lookout serve --scan DIR [--repo DIR] [--port N]` | serves [the Jobs page](#the-jobs-page) |
| `lookout push --title T --message M --app NAME` | sends a push; `--dry-run` prints what would go |

`install` checks everything before it touches launchd or systemd, so a mistake never stops a running agent. It refuses when:

1. the repo is a linked git worktree (agents run from the main checkout);
2. an agent's `{python}` is missing (the error names the command that builds the venv);
3. `push_app` is set and `pushover-user` or `pushover-token-<app>` is missing;
4. the `preflight` command exits non-zero (it runs from the repo, and its last line goes in the error).

## The Jobs page

A row's State and Schedule follow the job's last listed agent, so list helpers (a model server, a proxy) first: agents start in listed order and stop in reverse.

`lookout serve` serves a page at `http://localhost:8765/jobs` with every job from every `jobs.toml` it finds: an
on/off switch, the service manager's state for each agent, the tail of its logs, and its settings.

```sh
.venv/bin/lookout serve --scan ~/Workspace --repo ~/elsewhere/repo --port 8765
```

`--scan DIR` reads `DIR/*/jobs.toml`, one level down, in folder-name order. `--repo DIR` names a repo outright. Both
repeat. Scanning skips linked git worktrees (a `.git` file instead of a folder), so a branch's copy of a manifest
never shows beside the real one. Everything is read again on every request, so an edit to a `jobs.toml` shows on the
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

## Tests

```sh
.venv/bin/python -I -m unittest discover -s tests -v
```

Offline: launchctl, systemctl, the Keychain, and the network are faked. CI runs them on Ubuntu and macOS, on Python
3.9 and 3.12 (`.github/workflows/tests.yml`).
