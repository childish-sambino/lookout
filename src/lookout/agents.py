"""Install, remove, and switch the agents a jobs.toml declares: launchd agents on macOS, systemd user units on Linux.

`install` checks everything it can before it touches the service manager, so a broken config never stops a running
agent. Then, for each agent in listed order, the platform's backend (`launchd` or `systemd`) stops any running copy,
writes its file or files, and starts the agent. This module holds what the two share (the refusal checks, what
turning a job off also runs, log tails, and the install hint); both backends export `run`, `install`, `uninstall`,
`switch`, `statuses`, and `installed`.

Standard library only, and Python 3.9 compatible.
"""

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from lookout import keychain, machine, manifest

LOG_LINES = 40


class JobError(Exception):
    pass


def install_hint(job):
    """The command that installs the job, with the home folder written as ~."""
    try:
        where = "~/" + shlex.quote(str(job.repo.relative_to(Path.home())))
    except ValueError:
        where = shlex.quote(str(job.repo))
    return f"cd {where} && .venv/bin/lookout install {job.id}"


def _last_line(*texts):
    for text in texts:
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return "no output"


def refuse_elsewhere(job):
    """Raises JobError when the job's `hosts` list leaves this machine out."""
    if job.hosts is None:
        return
    try:
        here = machine.name()
    except machine.ConfigError as err:
        raise JobError(str(err)) from None
    if machine.runs_on(job.hosts, here):
        return
    message = f"{job.id} runs on {', '.join(job.hosts)}, and this machine is {here or 'unnamed'}"
    if here is None:
        message += '; name it with name = "..." in ~/.config/lookout/config.toml'
    raise JobError(message)


def _check(job, preflight_run):
    """Everything install can refuse over, before the service manager is touched."""
    refuse_elsewhere(job)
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
        try:
            missing = [s for s in services if not keychain.exists(s)]
        except keychain.SecretError as err:
            raise JobError(f"{job.id} pushes with the {job.push_app} app, but {err}") from None
        if missing:
            raise JobError(f"{job.id} pushes with the {job.push_app} app, and {keychain.where()} is missing "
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


def backend():
    """The module that drives this platform's service manager."""
    if machine.is_mac():
        from lookout import launchd
        return launchd
    from lookout import systemd
    return systemd


def install(job, *, start=True, runner=None, sleep=time.sleep, preflight_run=subprocess.run):
    """Write the job's unit files and start each agent in listed order, replacing any running copy. With
    start=False the agents stay disabled and stopped. Returns the paths written."""
    _check(job, preflight_run)
    return backend().install(job, start=start, runner=runner, sleep=sleep)


def uninstall(job, *, runner=None, sleep=time.sleep):
    """Stop each agent, last listed first, and remove its files."""
    backend().uninstall(job, runner=runner, sleep=sleep)


def statuses(job, runner=None):
    """The service manager's view of each of the job's agents, in listed order."""
    return backend().statuses(job, runner)


def installed(agent):
    return backend().installed(agent)


def _after_off(job, runner):
    for command in job.after_off:  # the agents are already off, so a failure here only reports
        try:
            result = runner(*command)
            problem = (result.stderr or result.stdout).strip() if result.returncode != 0 else None
        except OSError as err:
            problem = str(err)
        if problem:
            shown = " ".join(Path(arg).name for arg in command[1:])  # past the interpreter, short names
            raise JobError(f"{job.title} is off, but {shown} failed: {problem}")


def set_on(job, on, runner=None, sleep=time.sleep):
    """Turn a job's agents on or off and return their statuses. Off survives a restart; on needs the job installed.
    Agents start in listed order and stop in reverse. Off always works, so a job moved to another machine can still be
    stopped here; on is refused for a job whose `hosts` leaves this machine out."""
    if on:
        refuse_elsewhere(job)
    b = backend()
    runner = runner or b.run
    b.switch(job, on, runner=runner, sleep=sleep)
    if not on:
        _after_off(job, runner)
    return b.statuses(job, runner)
