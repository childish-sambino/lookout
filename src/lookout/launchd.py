"""The macOS backend: a launchd agent per jobs.toml agent, written to ~/Library/LaunchAgents.

`install` stops any running copy, waits until it has exited (bootstrap fails until then), writes the plist,
re-enables the label (a disabled label blocks a bootstrap), and starts it. `agents` is the module the CLI and the
Jobs page call; it checks everything it can before it calls in here, and chooses between this backend and
`systemd` by platform.

Standard library only, and Python 3.9 compatible.
"""

import os
import plistlib
import re
import subprocess
import time
from pathlib import Path

from lookout import agents, manifest

AGENTS = Path.home() / "Library" / "LaunchAgents"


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


def loaded(label, runner=None):
    return (runner or run)("launchctl", "print", f"{domain()}/{label}").returncode == 0


def wait_gone(label, runner=None, sleep=time.sleep):
    """bootout returns before the job has exited, and a bootstrap fails until it has."""
    for _ in range(60):
        if not loaded(label, runner):
            return
        sleep(0.5)


def installed(agent):
    return plist_path(agent.label).exists()


def install(job, *, start=True, runner=None, sleep=time.sleep):
    """Write the job's plists and start each agent in listed order, replacing any running copy. With start=False
    the agents stay disabled and unloaded. Returns the plist paths."""
    runner = runner or run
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
                raise agents.JobError(f"couldn't start {agent.label}: {(result.stderr or result.stdout).strip()}")
        else:
            result = runner("launchctl", "disable", f"{domain()}/{agent.label}")
            if result.returncode != 0:
                raise agents.JobError(f"couldn't keep {agent.label} off: "
                                      f"{(result.stderr or result.stdout).strip()}")
        plists.append(plist)
    return plists


def uninstall(job, *, runner=None, sleep=time.sleep):
    """Stop each agent, last listed first, and remove its plist."""
    runner = runner or run
    for agent in reversed(job.agents):
        runner("launchctl", "bootout", f"{domain()}/{agent.label}")
        wait_gone(agent.label, runner, sleep)
        plist_path(agent.label).unlink(missing_ok=True)


def switch(job, on, *, runner=None, sleep=time.sleep):
    """Turn a job's agents on or off. Off survives a restart (launchctl disable); on needs the plists installed.
    Agents start in listed order and stop in reverse."""
    runner = runner or run
    if on:
        for agent in job.agents:  # enabled even when the job isn't installed, so its install command can load it
            runner("launchctl", "enable", f"{domain()}/{agent.label}")
        missing = [a.label for a in job.agents if not installed(a)]
        if missing:
            raise agents.JobError(f"{', '.join(missing)} isn't installed; run: {agents.install_hint(job)}")
        for agent in job.agents:
            if loaded(agent.label, runner):
                continue
            result = runner("launchctl", "bootstrap", domain(), str(plist_path(agent.label)))
            if result.returncode != 0:
                raise agents.JobError(f"couldn't start {agent.label}: {(result.stderr or result.stdout).strip()}")
    else:
        for agent in reversed(job.agents):
            result = runner("launchctl", "disable", f"{domain()}/{agent.label}")
            if result.returncode != 0:
                raise agents.JobError(f"couldn't disable {agent.label}, so it would come back at login: "
                                      f"{(result.stderr or result.stdout).strip()}")
            runner("launchctl", "bootout", f"{domain()}/{agent.label}")
            wait_gone(agent.label, runner, sleep)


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
