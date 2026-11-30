"""The lookout command: list, check, install, uninstall, on, off, serve, and push.

    .venv/bin/lookout list                  each job in the repo's jobs.toml, on or off, with launchd's state
    .venv/bin/lookout check                 validate jobs.toml and the files it names
    .venv/bin/lookout install JOB [--off]   write the job's plists and start its agents (--off leaves them off)
    .venv/bin/lookout uninstall JOB         stop the job's agents and remove their plists
    .venv/bin/lookout on JOB | off JOB      switch an installed job's agents on or off
    .venv/bin/lookout serve --scan DIR      the Jobs page for every jobs.toml under DIR (--repo DIR, --port N)
    .venv/bin/lookout push --title T --message M --app NAME

Every command except serve and push takes --repo DIR; without it, the repo is the nearest folder at or above the
working directory that has a jobs.toml.
"""

import argparse
import json
import sys
from pathlib import Path

from lookout import agents, joblog, keychain, manifest, push
from lookout.dashboard import server

log = joblog.get("cli")


def _commands(job):
    """(where, command, base folder) for each command in the job whose relative .py arguments should exist."""
    if job.preflight:
        yield f"jobs.{job.id}.preflight", job.preflight, job.repo
    for agent in job.agents:
        yield f"jobs.{job.id}.agents.{agent.name}", agent.command, agent.cwd


def check(m):
    """(errors, warnings) for a loaded manifest. Errors are things that will fail; warnings are things that may
    just not be set up yet."""
    errors, warnings = [], []
    for job in m.jobs.values():
        for where, command, base in _commands(job):
            for arg in command[1:]:
                if arg.endswith(".py") and not Path(arg).is_absolute() and not (base / arg).exists():
                    errors.append(f"{where}: {arg} doesn't exist under {base}")
            if not Path(command[0]).exists():
                warnings.append(f"{where}: {command[0]} doesn't exist yet")
        if job.config is not None:
            if not job.config.exists():
                warnings.append(f"jobs.{job.id}.config: {job.rel(job.config)} doesn't exist yet")
            else:
                try:
                    json.loads(job.config.read_text())
                except (OSError, ValueError):
                    warnings.append(f"jobs.{job.id}.config: {job.rel(job.config)} isn't valid JSON")
        if job.push_app:
            for service in ("pushover-user", push.token_service(job.push_app)):
                if not keychain.exists(service):
                    warnings.append(f"jobs.{job.id}.push_app: Keychain item {service} is missing; "
                                    f"store it with: {keychain.store_hint(service)}")
    for panel in m.panels.values():
        if not panel.command.exists():
            warnings.append(f"panels.{panel.id}.command: {panel.command} doesn't exist")
    return errors, warnings


def _load(args):
    return manifest.load(args.repo or manifest.find_repo())


def _job(args):
    m = _load(args)
    try:
        return m.jobs[args.job]
    except KeyError:
        raise manifest.ManifestError(m.path, f"no job named {args.job!r}; the jobs are: "
                                             f"{', '.join(m.jobs) or 'none'}") from None


def cmd_list(args):
    m = _load(args)
    for job in m.jobs.values():
        states = agents.statuses(job)
        state = "on" if agents.is_on(states) else "off" if all(s["installed"] for s in states) else "not installed"
        print(f"{job.id}: {state}" + (" (hidden)" if job.hidden else ""))
        for s in states:
            detail = s.get("state") or ("loaded" if s["loaded"] else "not loaded")
            flags = (["disabled"] if s["disabled"] else []) + ([] if s["installed"] else ["no plist"])
            print(f"  {s['label']}: {detail}" + (f" ({', '.join(flags)})" if flags else ""))
    for panel in m.panels.values():
        print(f"panel {panel.id}: {panel.kind}")
    return 0


def cmd_check(args):
    m = _load(args)
    errors, warnings = check(m)
    for line in errors:
        log.error(line)
    for line in warnings:
        log.warning(line)
    if errors:
        return 1
    print(f"{m.path}: ok ({len(m.jobs)} job{'s' if len(m.jobs) != 1 else ''}"
          f"{f', {len(warnings)} warning' + ('s' if len(warnings) != 1 else '') if warnings else ''})")
    return 0


def cmd_install(args):
    job = _job(args)
    for plist in agents.install(job, start=not args.off):
        print(f"wrote {plist}")
    print(f"{job.id} is installed and {'off' if args.off else 'on'}")
    return 0


def cmd_uninstall(args):
    job = _job(args)
    agents.uninstall(job)
    print(f"{job.id} is uninstalled")
    return 0


def cmd_switch(args):
    job = _job(args)
    on = args.command == "on"
    agents.set_on(job, on)
    print(f"{job.id} is {'on' if on else 'off'}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="lookout", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", type=Path, help="the repo whose jobs.toml to use (default: the nearest one above "
                                                  "the working directory)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", parents=[common], help="each job, on or off, with launchd's state").set_defaults(run=cmd_list)
    sub.add_parser("check", parents=[common], help="validate jobs.toml and the files it names").set_defaults(run=cmd_check)
    p = sub.add_parser("install", parents=[common], help="write a job's plists and start its agents")
    p.add_argument("job")
    p.add_argument("--off", action="store_true", help="write the plists but leave the agents off")
    p.set_defaults(run=cmd_install)
    p = sub.add_parser("uninstall", parents=[common], help="stop a job's agents and remove their plists")
    p.add_argument("job")
    p.set_defaults(run=cmd_uninstall)
    for name in ("on", "off"):
        p = sub.add_parser(name, parents=[common], help=f"switch an installed job {name}")
        p.add_argument("job")
        p.set_defaults(run=cmd_switch)
    sub.add_parser("serve", help="serve the Jobs page (lookout serve --help)", add_help=False)
    sub.add_parser("push", help="send a Pushover notification (lookout push --help)", add_help=False)
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "push":  # its own flags, so argparse here never sees them
        return push.main(argv[1:])
    if argv and argv[0] == "serve":
        return server.main(argv[1:])
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except (manifest.ManifestError, agents.JobError) as err:
        log.error(str(err))
        return 1


if __name__ == "__main__":
    sys.exit(main())
