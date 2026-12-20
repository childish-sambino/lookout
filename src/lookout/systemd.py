"""The Linux backend: systemd user units, written to ~/.config/systemd/user.

An interval agent is a `.service` plus a `.timer` that starts it right away and then every interval after the last
start; a keep_alive agent is a `.service` that restarts forever. `install` checks everything it can before it stops
or writes anything: every unit renders, lingering is on (without it, jobs stop at logout and don't start after a
reboot), and the user manager answers. `agents` is the module the CLI and the Jobs page call, and it chooses between
this backend and `launchd` by platform.

Standard library only, and Python 3.9 compatible.
"""

import getpass
import os
import re
import subprocess
from pathlib import Path

from lookout import agents, manifest

UNITS = Path.home() / ".config" / "systemd" / "user"  # tests patch this
DEFAULT_THROTTLE = 10  # launchd's default ThrottleInterval, in seconds
UNIT_NAME = re.compile(r"^[A-Za-z0-9:_.-]+$")
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SHOW = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "MainPID",
        "ExecMainCode", "ExecMainStatus", "ExecMainExitTimestampMonotonic", "NRestarts")
HEADER = "# Written by lookout install from jobs.toml; the next install replaces it.\n"


def run(*args):
    """Run a command, with the user manager's runtime folder set so `systemctl --user` works from a bare SSH
    command."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        return subprocess.run(args, capture_output=True, text=True, env=env)
    except FileNotFoundError:
        raise agents.JobError(f"systemd isn't available on this machine: {args[0]} isn't installed") from None


def systemctl(runner, *args):
    return runner("systemctl", "--user", *args)


def service_path(label):
    return UNITS / f"{label}.service"


def timer_path(label):
    return UNITS / f"{label}.timer"


def switch_unit(agent):
    """The unit that's enabled and disabled: the timer for an interval agent, else the service."""
    return f"{agent.label}.service" if agent.keep_alive else f"{agent.label}.timer"


def _control(text):
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def quote(arg):
    """One ExecStart word. `%%` stops specifier expansion and `$$` stops variable expansion. The first word is safe
    from ExecStart's `-@:+!` prefixes only because a command's first item is an absolute path (see `render`):
    systemd strips the quotes before it looks for a prefix."""
    if _control(arg):
        raise agents.JobError(f"a control character in {arg!r} can't go in a systemd unit")
    if arg == ";":
        raise agents.JobError("a lone ';' argument can't go in a systemd unit: systemd reads it as a command "
                              "separator")
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def env_line(key, value):
    """An Environment= line. It doesn't expand `$`."""
    if not ENV_KEY.match(key):
        raise agents.JobError(f"{key!r} isn't an environment variable name a systemd unit can carry")
    if _control(value):
        raise agents.JobError(f"a control character in the value of {key} can't go in a systemd unit")
    return 'Environment="' + f"{key}={value}".replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def path_value(path):
    """A path for WorkingDirectory= or append:, which take the rest of the line, so spaces and `&` pass as written."""
    text = str(path)
    if _control(text):
        raise agents.JobError(f"a control character in {text!r} can't go in a systemd unit")
    return text.replace("%", "%%")


def render(agent):
    """{path: text} for the agent's service, plus its timer when it runs on an interval."""
    label = agent.label
    if not UNIT_NAME.match(label) or len(label) > 240:
        raise agents.JobError(f"{label!r} can't be a systemd unit name: use letters, digits, and : _ . - up to "
                              "240 characters")
    if any(c in agent.command[0] for c in "'\"\\"):
        raise agents.JobError(f"{agent.command[0]!r} can't be a systemd executable path: systemd rejects quotes and "
                              "backslashes in it")
    env = {"PATH": manifest.DEFAULT_PATH}
    env.update(agent.env)
    log = path_value(agent.log)
    lines = [HEADER + "[Unit]", f"Description=lookout {label}"]
    if agent.keep_alive:
        lines.append("StartLimitIntervalSec=0")  # launchd never gives up restarting, and neither should this
    lines += ["", "[Service]", "Type=simple",
              "ExecStart=" + " ".join(quote(c) for c in agent.command),
              f"WorkingDirectory={path_value(agent.cwd)}"]
    lines += [env_line(k, v) for k, v in env.items()]
    lines += [f"StandardOutput=append:{log}", f"StandardError=append:{log}"]
    if agent.keep_alive:
        lines += ["Restart=always", f"RestartSec={agent.throttle or DEFAULT_THROTTLE}", "",
                  "[Install]", "WantedBy=default.target"]
    files = {service_path(label): "\n".join(lines) + "\n"}
    if not agent.keep_alive:
        files[timer_path(label)] = "\n".join([
            HEADER + "[Unit]", f"Description=lookout {label} every {agent.interval} s", "",
            # OnActiveSec fires once the timer starts, at install and after a reboot, like launchd's RunAtLoad;
            # AccuracySec keeps a 60-second interval from smearing across systemd's default minute.
            "[Timer]", "OnActiveSec=1s", f"OnUnitActiveSec={agent.interval}s", "AccuracySec=1s", "",
            "[Install]", "WantedBy=timers.target"]) + "\n"
    return files


def installed(agent):
    return service_path(agent.label).exists() and (agent.keep_alive or timer_path(agent.label).exists())


def precheck(job, runner):
    """Everything install can refuse over once the common checks pass, before anything is stopped or written.
    Returns each agent's rendered files, in listed order."""
    rendered = [render(agent) for agent in job.agents]
    user = getpass.getuser()

    def lingering():
        result = runner("loginctl", "show-user", user, "--property=Linger", "--value")
        return result.returncode == 0 and (result.stdout or "").strip() == "yes"

    if not lingering():
        runner("loginctl", "enable-linger", user)
        if not lingering():
            raise agents.JobError(f"lingering is off for {user}, so jobs would stop at logout and not start after a "
                                  f"reboot. Turn it on with: sudo loginctl enable-linger {user}")
    result = systemctl(runner, "show-environment")
    if result.returncode != 0:
        raise agents.JobError(f"can't reach the systemd user manager: {(result.stderr or result.stdout).strip()}")
    return rendered


def _problem(result):
    return (result.stderr or result.stdout).strip()


def install(job, *, start=True, runner=None, sleep=None):
    """Write the job's units and start each agent in listed order, replacing any running copy. With start=False the
    agents stay disabled and stopped. Returns the paths written."""
    runner = runner or run
    rendered = precheck(job, runner)
    written = []
    for agent, files in zip(job.agents, rendered):
        label = agent.label
        agent.log.parent.mkdir(parents=True, exist_ok=True)  # systemd won't create the log's folder
        # Two calls: one with both names can fail on the one that isn't loaded. stop waits for the process to exit.
        systemctl(runner, "stop", f"{label}.timer")
        systemctl(runner, "stop", f"{label}.service")
        if agent.keep_alive and timer_path(label).exists():  # it used to be an interval agent
            systemctl(runner, "disable", f"{label}.timer")
            timer_path(label).unlink()
        elif not agent.keep_alive and _was_keep_alive(label):  # its old [Install] link would still start it at boot
            systemctl(runner, "disable", f"{label}.service")
        UNITS.mkdir(parents=True, exist_ok=True)
        for path, text in files.items():
            path.write_text(text)
            written.append(path)
        systemctl(runner, "daemon-reload")
        unit = switch_unit(agent)
        if start:
            result = systemctl(runner, "enable", "--now", unit)
            if result.returncode != 0:
                raise agents.JobError(f"couldn't start {label}: {_problem(result)}")
        else:
            result = systemctl(runner, "disable", unit)
            if result.returncode != 0:
                raise agents.JobError(f"couldn't keep {label} off: {_problem(result)}")
    return written


def _was_keep_alive(label):
    try:
        return re.search(r"^Restart=always$", service_path(label).read_text(), re.M) is not None
    except OSError:
        return False


def uninstall(job, *, runner=None, sleep=None):
    """Stop each agent, last listed first, and remove its units."""
    runner = runner or run
    for agent in reversed(job.agents):
        systemctl(runner, "disable", "--now", switch_unit(agent))
        if not agent.keep_alive:
            systemctl(runner, "stop", f"{agent.label}.service")
        service_path(agent.label).unlink(missing_ok=True)
        timer_path(agent.label).unlink(missing_ok=True)
    systemctl(runner, "daemon-reload")
    for agent in job.agents:
        systemctl(runner, "reset-failed", f"{agent.label}.service")


def switch(job, on, *, runner=None, sleep=None):
    """Turn a job's agents on or off. Off survives a reboot (disable --now); on needs the units installed. Agents
    start in listed order and stop in reverse."""
    runner = runner or run
    if on:
        missing = [a.label for a in job.agents if not installed(a)]
        if missing:
            raise agents.JobError(f"{', '.join(missing)} isn't installed; run: {agents.install_hint(job)}")
        for agent in job.agents:
            result = systemctl(runner, "enable", "--now", switch_unit(agent))
            if result.returncode != 0:
                raise agents.JobError(f"couldn't start {agent.label}: {_problem(result)}")
    else:
        for agent in reversed(job.agents):
            if not installed(agent):
                continue
            result = systemctl(runner, "disable", "--now", switch_unit(agent))
            if result.returncode != 0:
                raise agents.JobError(f"couldn't disable {agent.label}, so it would come back after a restart: "
                                      f"{_problem(result)}")
            if not agent.keep_alive:  # a run in progress ends the way launchd's bootout ends it
                systemctl(runner, "stop", f"{agent.label}.service")


def parse_show(text):
    """`systemctl show` output for several units as {unit name: {property: value}}."""
    blocks = {}
    for chunk in re.split(r"\n\s*\n", text or ""):
        props = {}
        for line in chunk.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                props[key] = value
        if "Id" in props:
            blocks[props["Id"]] = props
    return blocks


def _read(path):
    try:
        return path.read_text()
    except OSError:
        return ""


def agent_status(agent, blocks):
    label = agent.label
    is_installed = installed(agent)
    svc = blocks.get(f"{label}.service", {})
    sw = blocks.get(switch_unit(agent), {})
    status = {"label": label, "installed": is_installed,
              "disabled": is_installed and sw.get("UnitFileState") != "enabled",
              "loaded": sw.get("ActiveState") in ("active", "activating", "reloading")}
    if is_installed:
        found = re.search(r"^OnUnitActiveSec=(\d+)s$", _read(timer_path(label)), re.M)
        status["interval_s"] = int(found.group(1)) if found else None
        status["keep_alive"] = re.search(r"^Restart=always$", _read(service_path(label)), re.M) is not None
    if svc.get("LoadState") == "loaded":
        status["state"] = "running" if svc.get("SubState") == "running" else "not running"
        if svc.get("MainPID", "0").isdigit() and int(svc["MainPID"]) > 0:
            status["pid"] = int(svc["MainPID"])
        if svc.get("ExecMainExitTimestampMonotonic", "") in ("", "0"):
            status["last_exit"] = "(never exited)"
        elif svc.get("ExecMainCode") == "1":  # CLD_EXITED
            status["last_exit"] = svc.get("ExecMainStatus", "")
        else:
            status["last_exit"] = f"signal {svc.get('ExecMainStatus', '')}"
        # systemd clears ExecMain* when it restarts a service, so a crash loop shows "(never exited)" while the new
        # copy runs. NRestarts is what remains, so it stands in for launchd's last exit code.
        restarts = int(svc["NRestarts"]) if svc.get("NRestarts", "").isdigit() else 0
        if agent.keep_alive and restarts > 0 and status["last_exit"] == "(never exited)":
            status["last_exit"] = f"restarted {restarts} time{'s' if restarts != 1 else ''}"
    return status


def statuses(job, runner=None):
    """systemd's view of each of the job's agents, in listed order."""
    runner = runner or run
    units = []
    for agent in job.agents:
        units.append(f"{agent.label}.service")
        if not agent.keep_alive:
            units.append(f"{agent.label}.timer")
    try:
        result = systemctl(runner, "show", "--property=" + ",".join(SHOW), *units)
        blocks = parse_show(result.stdout) if result.returncode == 0 else {}
    except agents.JobError:  # no systemd here: install and on say so; the status is just "not loaded"
        blocks = {}
    return [agent_status(agent, blocks) for agent in job.agents]
