# lookout

launchd jobs from a `jobs.toml` manifest, Pushover pushes, and job logs for macOS scripts. A repo lists its
background jobs in one file; lookout installs them, switches them on and off, and checks the file and everything it
names.

Standard library only at runtime (the one exception is a vendored copy of [tomli](src/lookout/_vendor/README.md) for
reading TOML on Python 3.9 and 3.10). It runs on macOS's `/usr/bin/python3` (3.9).

## Install in another repo

Each repo that uses lookout gets its own gitignored `.venv`, built from `/usr/bin/python3`, with lookout installed
editable from a clone:

```sh
uv venv --python /usr/bin/python3 .venv && uv pip install --python .venv/bin/python -e ~/path/to/lookout
```

Add `.venv/` to the repo's `.gitignore`. Without uv:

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

[jobs.<id>]                        # id: [a-z0-9][a-z0-9-]*
title = "Deal watch"               # required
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
throttle = 60                      # optional ThrottleInterval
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

[panels.<id>]
kind = "blockyard"                 # the only kind
title = "Minecraft"
command = "minecraft/mc"           # repo-relative path to a Blockyard launcher
```

Placeholders work in every string: `{repo}` (the resolved repo path), `{python}`, and `{home}`. Write `{{` and `}}`
for a literal brace; any other name is an error. A relative `command[0]`, `log`, `cwd`, `config`, `logs`, or panel
`command` resolves against the repo. Other command items are passed as written, since the agent's WorkingDirectory is
its `cwd`. `command[0]` (and the first item of `preflight` and each `after_off` command) must be a path, not a bare
command name, so launchd never depends on its PATH to find it.

Unknown keys are errors, which catches typos. So are duplicate labels, a `config` or `logs` path that is absolute or
contains `..`, an agent with both or neither of `interval` and `keep_alive`, and an unknown field or panel kind.

`about`, `links`, `hidden`, `logs`, `activity`, `sections`, and `panels` are for [the Jobs page](#the-jobs-page).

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
checks the Keychain for the `listings` push app, then writes `io.github.example.listings.poll.plist` into
`~/Library/LaunchAgents` and starts it.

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

## Keychain items

Secrets live in the login Keychain under the macOS user's account and are never printed:

| Item | Holds |
| --- | --- |
| `pushover-user` | the Pushover user key, shared by every app |
| `pushover-token-<app>` | that app's API token, one per `push_app` |
| `pushover-token-jobs` | the shared `jobs` app, used for crash pushes by jobs with no `push_app` |

```sh
security add-generic-password -U -a "$USER" -s pushover-token-my-app -w
```

With `-w` last, `security` prompts for the value, so it stays out of shell history. `lookout install` refuses a job
whose push app is missing an item and prints these commands.

## CLI

Every command except `serve` and `push` takes `--repo DIR`; without it, the repo is the nearest folder above the working
directory that has a `jobs.toml`.

| Command | Does |
| --- | --- |
| `lookout list` | each job as on, off, or not installed, with each label and launchd's state |
| `lookout check` | validates `jobs.toml`. Errors: a manifest problem, or a relative `*.py` argument that's missing. Warnings: a missing executable, a config that's missing or isn't JSON, a missing Keychain item, a missing panel command. Exits 1 on errors |
| `lookout install JOB [--off]` | checks, then writes each agent's plist and starts the agents in listed order; `--off` leaves them disabled and unloaded |
| `lookout uninstall JOB` | stops the agents (last listed first) and removes their plists |
| `lookout on JOB`, `lookout off JOB` | switches an installed job's agents; off survives a restart |
| `lookout serve --scan DIR [--repo DIR] [--port N]` | serves [the Jobs page](#the-jobs-page) |
| `lookout push --title T --message M --app NAME` | sends a push; `--dry-run` prints what would go |

`install` checks everything before it touches launchd, so a mistake never stops a running agent. It refuses when:

1. the repo is a linked git worktree (agents run from the main checkout);
2. an agent's `{python}` is missing (the error names the command that builds the venv);
3. `push_app` is set and `pushover-user` or `pushover-token-<app>` is missing;
4. the `preflight` command exits non-zero (it runs from the repo, and its last line goes in the error).

## The Jobs page

A row's State and Schedule follow the job's last listed agent, so list helpers (a model server, a proxy) first: agents start in listed order and stop in reverse.

`lookout serve` serves a page at `http://localhost:8765/jobs` with every job from every `jobs.toml` it finds: an
on/off switch, launchd's state for each agent, the tail of its logs, and its settings.

```sh
.venv/bin/lookout serve --scan ~/Workspace --repo ~/elsewhere/repo --port 8765
```

`--scan DIR` reads `DIR/*/jobs.toml`, one level down, in folder-name order. `--repo DIR` names a repo outright. Both
repeat. Scanning skips linked git worktrees (a `.git` file instead of a folder), so a branch's copy of a manifest
never shows beside the real one. Everything is read again on every request, so an edit to a `jobs.toml` shows on the
next refresh. A manifest that doesn't load becomes one error row, with the error as its log, and the jobs beside it
still show. To keep the page running, declare it as a job in one repo's `jobs.toml` (`command = ["{python}", "-I",
"-m", "lookout", "serve", "--scan", "{repo}/.."]`, `keep_alive = true`, `hidden = true`) and `lookout install` it.

A job is addressed as `<repo folder>/<job id>`, so two repos can both have a job called `poll`. The page's
power switch runs the same code as `lookout on` and `lookout off`, including `after_off`.

**Settings.** A job with `config` and `sections` gets a Settings panel. Each field's `path` is a dotted path into
the config JSON, and a missing key shows the field's `default`. Saving checks every edited value first and writes
nothing if one fails: `bool` takes a yes or no, `int` a whole number, `float` a number, and `list` one entry per line.
`int` and `float` fields must be at least `min` (0 when not set) and at most `max`. The write is atomic and keeps every
other key in the file, including ones changed since the page loaded.

**Panels.** `[panels.<id>]` with `kind = "blockyard"` adds a Minecraft card that switches worlds through a
Blockyard launcher, the panel's `command`. The page runs its
`status --json`, `up`, `down`, and `down --cancel`. When more than one manifest declares one, the first found is used,
and with none the card doesn't appear.

The server answers only to `localhost` and `127.0.0.1` on its own port, and a change (power, settings, worlds) needs
the page's `X-Jobs: 1` header, so another site can't send one, even through a rebound hostname.

## Tests

```sh
.venv/bin/python -I -m unittest discover -s tests -v
```

Offline: launchctl, the Keychain, and the network are faked.
