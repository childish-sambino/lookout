"""The Minecraft card on the Jobs page: worlds switched through a Blockyard launcher, which is a `blockyard` panel's
`command` in jobs.toml. Every function takes the Panel first and runs `panel.command` with Blockyard's `status
--json`, `up`, `down`, and `down --cancel`. Standard library only, and Python 3.9 compatible.
"""

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

from lookout import agents
from lookout.agents import JobError

STOP_WARNING = 30  # seconds players get, in game, when a world is stopped while they're on it


def and_list(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


class PlayersOnline(JobError):
    def __init__(self, worlds, names):
        self.names = names
        titles = [re.sub("§.", "", t) for t in worlds]
        super().__init__(f"{and_list(names)} {'is' if len(names) == 1 else 'are'} playing on {and_list(titles)}")


def _blockyard(panel, *args):
    try:
        return subprocess.run([str(panel.command), *args], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise JobError("Blockyard didn't answer within 60 seconds") from None
    except OSError as err:
        raise JobError(f"can't run {panel.command}: {err}") from None


def _ask(panel, runner, *args):
    """What Blockyard printed for these arguments. A failure raises JobError with its last error line."""
    result = (runner or (lambda *a: _blockyard(panel, *a)))(*args)
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        raise JobError((lines[-1] if lines else f"Blockyard exited with {result.returncode}").removeprefix("error: "))
    return result.stdout


def blockyard_status(panel, runner=None):
    """Every world with whether it runs, who's on, and any run in progress, as `blockyard status --json` reports it."""
    try:
        return json.loads(_ask(panel, runner, "status", "--json"))
    except ValueError as err:
        raise JobError(f"Blockyard's status wasn't JSON ({err})") from None


def minecraft_status(panel, runner=None):
    """The status plus the tail of the log that runs started from here write to, with its path shortened to ~."""
    raw = blockyard_status(panel, runner)
    raw["log_tail"] = agents.tail(Path(raw["log"]))
    raw["log"] = raw["log"].replace(str(Path.home()), "~", 1)
    return raw


def minecraft_power(panel, name, on, force=False, runner=None, popen=subprocess.Popen):
    """Start or stop a world (every world, when name is None) with `up` or `down` in the background; the page follows
    along through the status. Stopping with players on raises PlayersOnline unless forced, which warns them in game
    first."""
    raw = blockyard_status(panel, runner)
    if name is not None and name not in {w["name"] for w in raw["worlds"]}:
        raise JobError(f"no world named {name!r}")
    chosen = [w for w in raw["worlds"] if name is None or w["name"] == name]
    busy = {}
    for w in chosen:
        if w["busy"]:
            busy.setdefault(w["busy"], []).append(re.sub("§.", "", w["title"]))
    if busy:
        action, titles = next(iter(busy.items()))
        raise JobError(f"{and_list(titles)} {'is' if len(titles) == 1 else 'are'} already {action}")
    todo = [w for w in chosen if w["running"] != on]
    if not todo:
        return minecraft_status(panel, runner)
    which = ["--all"] if name is None else [name]
    if on:
        action, args = "starting", ["up", *which]
    else:
        online = sorted({p for w in todo for p in w["online"]})
        if online and not force:
            raise PlayersOnline([w["title"] for w in todo if w["online"]], online)
        action, args = "stopping", ["down", *which, *(["--warn", str(STOP_WARNING)] if online else [])]
    log_path = Path(raw["log"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as log:
        log.write(f"== {datetime.now():%a %-I:%M %p}: blockyard {' '.join(args)} ==\n")
        log.flush()
        # Its own session, so restarting the Jobs server doesn't cut a stop off halfway.
        popen([str(panel.command), *args], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
              start_new_session=True)
    out = minecraft_status(panel, runner)
    # The run's own file appears a moment after it starts, so show the launched worlds busy until it does.
    launched = {w["name"] for w in todo}
    for w in out["worlds"]:
        if w["name"] in launched and not w["busy"]:
            w["busy"], w["failed"] = action, None
    return out


def minecraft_cancel(panel, name, runner=None):
    """Call off a stop that is still in its in-game countdown."""
    if name not in {w["name"] for w in blockyard_status(panel, runner)["worlds"]}:
        raise JobError(f"no world named {name!r}")
    _ask(panel, runner, "down", name, "--cancel")
    return minecraft_status(panel, runner)
