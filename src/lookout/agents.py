"""Install, remove, and switch the launchd agents a jobs.toml declares.

`install` renders each agent's plist from the manifest and checks everything it can before it touches launchd, so a
broken config never stops a running agent. Then, for each agent in listed order, it stops any running copy, waits
until it has exited (bootstrap fails until then), writes the plist, re-enables the label (a disabled label blocks a
bootstrap), and starts it.

Standard library only, and Python 3.9 compatible.
"""

import os
import plistlib
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from lookout import keychain, manifest

AGENTS = Path.home() / "Library" / "LaunchAgents"
LOG_LINES = 40


class JobError(Exception):
    pass


def run(*args):
    return subprocess.run(args, capture_output=True, text=True)


def domain():
    return f"gui/{os.getuid()}"


def plist_path(label):
    return AGENTS / f"{label}.plist"


def render(agent):
    """The agent's plist as bytes."""
    env = {"PATH": manifest.DEFAULT_PATH}
    env.update(agent.env)
    info = {
        "Label": agent.label,
        "ProgramArguments": list(agent.command),
        "WorkingDirectory": str(agent.cwd),
        "EnvironmentVariables": env,
        "RunAtLoad": True,
    }
    if agent.keep_alive:
        info["KeepAlive"] = True
    else:
        info["StartInterval"] = agent.interval
    if agent.throttle:
        info["ThrottleInterval"] = agent.throttle
    info["StandardOutPath"] = info["StandardErrorPath"] = str(agent.log)
    return plistlib.dumps(info)


def install_hint(job):
    """The command that installs the job, with the home folder written as ~."""
    try:
        where = "~/" + shlex.quote(str(job.repo.relative_to(Path.home())))
    except ValueError:
        where = shlex.quote(str(job.repo))
    return f"cd {where} && .venv/bin/lookout install {job.id}"


def loaded(label, runner=None):
    return (runner or run)("launchctl", "print", f"{domain()}/{label}").returncode == 0


def wait_gone(label, runner=None, sleep=time.sleep):
    """bootout returns before the job has exited, and a bootstrap fails until it has."""
    for _ in range(60):
        if not loaded(label, runner):
            return
        sleep(0.5)


def _last_line(*texts):
    for text in texts:
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return "no output"


def _check(job, preflight_run):
    """Everything install can refuse over, before launchd is touched."""
    if manifest.is_worktree(job.repo):
        raise JobError(f"{job.repo} is a linked git worktree. Agents run from the main checkout, so install "
                       "from there once the change is merged.")
    for agent in job.agents:
        if agent.command[0] == str(job.python) and not Path(job.python).exists():
            raise JobError(f"{job.python} is missing, and {agent.label} runs with it. Build the venv: "
                           "uv venv --managed-python --python 3.9 .venv && "
                           "uv pip install --python .venv/bin/python -e <path to lookout>")
    if job.push_app:
        services = ["pushover-user", f"pushover-token-{job.push_app}"]
        missing = [s for s in services if not keychain.exists(s)]
        if missing:
            raise JobError(f"{job.id} pushes with the {job.push_app} app, and the Keychain is missing "
                           f"{', '.join(missing)}. Store each with:\n  " +
                           "\n  ".join(keychain.store_hint(s) for s in missing))
    if job.preflight:
        try:
            result = preflight_run(list(job.preflight), cwd=str(job.repo), capture_output=True, text=True)
        except OSError as error:
            raise JobError(f"{job.id} preflight couldn't run {job.preflight[0]}: {error}") from None
        sys.stdout.write(result.stdout or "")
        sys.stderr.write(result.stderr or "")
        if result.returncode != 0:
            raise JobError(f"{job.id} preflight failed: {_last_line(result.stderr, result.stdout)}")


def install(job, *, start=True, runner=None, sleep=time.sleep, preflight_run=subprocess.run):
    """Write the job's plists and start each agent in listed order, replacing any running copy. With start=False
    the agents stay disabled and unloaded. Returns the plist paths."""
    runner = runner or run
    _check(job, preflight_run)
    plists = []
    for agent in job.agents:
        agent.log.parent.mkdir(parents=True, exist_ok=True)  # launchd won't start a job whose log folder is missing
        runner("launchctl", "bootout", f"{domain()}/{agent.label}")
        wait_gone(agent.label, runner, sleep)
        plist = plist_path(agent.label)
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(render(agent))
        runner("launchctl", "enable", f"{domain()}/{agent.label}")
        if start:
            result = runner("launchctl", "bootstrap", domain(), str(plist))
            if result.returncode != 0:
                raise JobError(f"couldn't start {agent.label}: {(result.stderr or result.stdout).strip()}")
        else:
            result = runner("launchctl", "disable", f"{domain()}/{agent.label}")
            if result.returncode != 0:
                raise JobError(f"couldn't keep {agent.label} off: {(result.stderr or result.stdout).strip()}")
        plists.append(plist)
    return plists


def uninstall(job, *, runner=None, sleep=time.sleep):
    """Stop each agent, last listed first, and remove its plist."""
    runner = runner or run
    for agent in reversed(job.agents):
        runner("launchctl", "bootout", f"{domain()}/{agent.label}")
        wait_gone(agent.label, runner, sleep)
        plist_path(agent.label).unlink(missing_ok=True)


PRINT_FIELDS = {"state": r"^\tstate = (.+)$", "pid": r"^\tpid = (\d+)$", "runs": r"^\truns = (\d+)$",
                "last_exit": r"^\tlast exit code = (.+)$"}


def parse_print(text):
    """The top-level fields of `launchctl print` for one service (nested blocks are indented further)."""
    out = {}
    for key, pattern in PRINT_FIELDS.items():
        m = re.search(pattern, text, re.M)
        if m:
            out[key] = int(m.group(1)) if key in ("pid", "runs") else m.group(1).strip()
    return out


def disabled_labels(runner=None):
    text = (runner or run)("launchctl", "print-disabled", domain()).stdout
    return {m.group(1) for m in re.finditer(r'"([^"]+)" => (?:disabled|true)', text)}


def agent_status(label, disabled, runner=None):
    runner = runner or run
    plist = plist_path(label)
    status = {"label": label, "installed": plist.exists(), "disabled": label in disabled, "loaded": False}
    if plist.exists():
        try:
            info = plistlib.loads(plist.read_bytes())
            status["interval_s"] = info.get("StartInterval")
            status["keep_alive"] = bool(info.get("KeepAlive"))
        except (OSError, plistlib.InvalidFileException):
            pass
    result = runner("launchctl", "print", f"{domain()}/{label}")
    if result.returncode == 0:
        status["loaded"] = True
        status.update(parse_print(result.stdout))
    return status


def statuses(job, runner=None):
    """launchd's view of each of the job's agents, in listed order."""
    runner = runner or run
    disabled = disabled_labels(runner)
    return [agent_status(agent.label, disabled, runner) for agent in job.agents]


def is_on(agent_statuses):
    """True when every agent is loaded and not disabled."""
    return all(a["loaded"] and not a["disabled"] for a in agent_statuses)


def tail(path, lines=LOG_LINES):
    """The last lines of a log, read from its end so a big log costs nothing."""
    try:
        with Path(path).open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 64 * 1024))
            return f.read().decode(errors="replace").splitlines()[-lines:]
    except OSError:
        return []


def set_on(job, on, runner=None, sleep=time.sleep):
    """Turn a job's agents on or off and return their statuses. Off survives a restart (launchctl disable); on
    needs the plists installed. Agents start in listed order and stop in reverse."""
    runner = runner or run
    if on:
        for agent in job.agents:  # enabled even when the job isn't installed, so its install command can load it
            runner("launchctl", "enable", f"{domain()}/{agent.label}")
        missing = [a.label for a in job.agents if not plist_path(a.label).exists()]
        if missing:
            raise JobError(f"{', '.join(missing)} isn't installed; run: {install_hint(job)}")
        for agent in job.agents:
            if loaded(agent.label, runner):
                continue
            result = runner("launchctl", "bootstrap", domain(), str(plist_path(agent.label)))
            if result.returncode != 0:
                raise JobError(f"couldn't start {agent.label}: {(result.stderr or result.stdout).strip()}")
    else:
        for agent in reversed(job.agents):
            result = runner("launchctl", "disable", f"{domain()}/{agent.label}")
            if result.returncode != 0:
                raise JobError(f"couldn't disable {agent.label}, so it would come back at login: "
                               f"{(result.stderr or result.stdout).strip()}")
            runner("launchctl", "bootout", f"{domain()}/{agent.label}")
            wait_gone(agent.label, runner, sleep)
        for command in job.after_off:  # the agents are already off, so a failure here only reports
            try:
                result = runner(*command)
                problem = (result.stderr or result.stdout).strip() if result.returncode != 0 else None
            except OSError as err:
                problem = str(err)
            if problem:
                shown = " ".join(Path(arg).name for arg in command[1:])  # past the interpreter, short names
                raise JobError(f"{job.title} is off, but {shown} failed: {problem}")
    return statuses(job, runner)
