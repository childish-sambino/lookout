"""The lookout command: list, check, install, uninstall, on, off, deploy, secret, serve, push, and heartbeat.

    .venv/bin/lookout list                  each job in the repo's jobs.toml, on or off, with its agents' state
    .venv/bin/lookout check                 validate jobs.toml and the files it names
    .venv/bin/lookout install JOB [--off]   write the job's units and start its agents (--off leaves them off)
    .venv/bin/lookout install --all         the same for every job that runs on this machine (its `hosts`)
    .venv/bin/lookout uninstall JOB         stop the job's agents and remove their units
    .venv/bin/lookout on JOB | off JOB      switch an installed job's agents on or off
    .venv/bin/lookout deploy HOST           copy the repo and lookout to HOST and install its jobs there
    .venv/bin/lookout staged [HOST]         the deploys staged here, or on HOST, and what each waits for
                                            (--job ID, --off, --overwrite-files, --update-secrets, --force,
                                            --allow-dirty, --dry-run)
    .venv/bin/lookout secret set NAME       store a secret in ~/.config/lookout/secrets (Linux; the value is
                                            prompted for, or read from stdin when it's piped)
    .venv/bin/lookout secret list [PREFIX]  the stored secret names
    .venv/bin/lookout serve --scan DIR      the Jobs page for every jobs.toml under DIR (--repo DIR, --port N)
    .venv/bin/lookout push --title T --message M --app NAME
    .venv/bin/lookout heartbeat             ping the dead-man check URL stored as the secret healthcheck-url

Every command except secret, serve, push, and heartbeat takes --repo DIR; without it, the repo is the nearest folder
at or above the working directory that has a jobs.toml.
"""

import argparse
import datetime
import getpass
import json
import shlex
import sys
import time
from pathlib import Path

from lookout import agents, deploy, heartbeat, joblog, keychain, machine, manifest, push, staged
from lookout.dashboard import server

log = joblog.get("cli")


def _commands(m):
    """(where, command, base folder) for each command in the manifest whose relative .py arguments should exist."""
    for job in m.jobs.values():
        if job.preflight:
            yield f"jobs.{job.id}.preflight", job.preflight, job.repo
        if job.busy:
            yield f"jobs.{job.id}.busy", job.busy, job.repo
        for agent in job.agents:
            yield f"jobs.{job.id}.agents.{agent.name}", agent.command, agent.cwd
    for panel in m.panels.values():
        yield f"panels.{panel.id}.command", panel.command, panel.repo


def check(m):
    """(errors, warnings) for a loaded manifest. Errors are things that will fail; warnings are things that may
    just not be set up yet."""
    errors, warnings = [], []
    for where, command, base in _commands(m):
        for arg in command[1:]:
            if arg.endswith(".py") and not Path(arg).is_absolute() and not (base / arg).exists():
                errors.append(f"{where}: {arg} doesn't exist under {base}")
        if not Path(command[0]).exists():
            warnings.append(f"{where}: {command[0]} doesn't exist yet")
    try:
        here, known = machine.name(), machine.known_hosts()
    except machine.ConfigError as err:
        errors.append(str(err))
        here = machine.default_name()
        known = {here} if here else set()
    config_file = "~/.config/lookout/config.toml"
    for kind, item in [("jobs", j) for j in m.jobs.values()] + [("panels", p) for p in m.panels.values()]:
        for name in (item.hosts or ()):
            if name not in known:
                warnings.append(f"{kind}.{item.id}.hosts: {name!r} isn't this machine ({here or 'unnamed'}) or a "
                                f"host in {config_file}")
    for job in m.jobs.values():
        if not machine.runs_on(job.hosts, here) and any(agents.installed(a) for a in job.agents):
            warnings.append(f"jobs.{job.id}: runs on {', '.join(job.hosts)} but is installed here; remove it with: "
                            f"lookout uninstall {job.id}")
        for entry in job.secrets:
            try:
                if entry.endswith("*"):
                    if not keychain.names(entry[:-1]):
                        warnings.append(f"jobs.{job.id}.secrets: no secret matches {entry}")
                elif not keychain.exists(entry):
                    warnings.append(f"jobs.{job.id}.secrets: {entry} is missing from {keychain.where()}; store it "
                                    f"with: {keychain.store_hint(entry)}")
            except keychain.SecretError as err:
                warnings.append(f"jobs.{job.id}.secrets: {err}")
        for path in job.files:
            if not path.exists():
                warnings.append(f"jobs.{job.id}.files: {job.rel(path)} doesn't exist here")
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
                try:
                    found = keychain.exists(service)
                except keychain.SecretError as err:
                    warnings.append(f"jobs.{job.id}.push_app: {err}")
                    continue
                if not found:
                    warnings.append(f"jobs.{job.id}.push_app: {service} is missing from {keychain.where()}; "
                                    f"store it with: {keychain.store_hint(service)}")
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
    here = machine.name()
    for job in m.jobs.values():
        states = agents.statuses(job)
        state = "on" if agents.is_on(states) else "off" if all(s["installed"] for s in states) else "not installed"
        elsewhere = "" if machine.runs_on(job.hosts, here) else f" (runs on {', '.join(job.hosts)})"
        print(f"{job.id}: {state}" + (" (hidden)" if job.hidden else "") + elsewhere)
        for s in states:
            detail = s.get("state") or ("loaded" if s["loaded"] else "not loaded")
            flags = (["disabled"] if s["disabled"] else []) + ([] if s["installed"] else ["not installed"])
            print(f"  {s['label']}: {detail}" + (f" ({', '.join(flags)})" if flags else ""))
    for panel in m.panels.values():
        print(f"panel {panel.id}: {panel.title}")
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


def _install_one(job, off):
    for path in agents.install(job, start=not off):
        print(f"wrote {path}")
    print(f"{job.id} is installed and {'off' if off else 'on'}")


def cmd_install(args):
    if not args.all:
        _install_one(_job(args), args.off)
        return 0
    here = machine.name()
    failed = False
    for job in _load(args).jobs.values():  # hidden jobs too
        if not machine.runs_on(job.hosts, here):
            print(f"skipped {job.id}: runs on {', '.join(job.hosts)}")
            continue
        try:
            _install_one(job, args.off)
        except agents.JobError as err:
            log.error(f"{job.id}: {err}")
            failed = True
    return 1 if failed else 0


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


def cmd_secret_set(args):
    name = args.name
    if machine.is_mac():
        raise keychain.SecretError(f"on macOS secrets live in the Keychain; store it with: "
                                   f"{keychain.store_hint(name)}")
    value = getpass.getpass(f"{name}: ") if sys.stdin.isatty() else sys.stdin.read()
    keychain.store(name, value.rstrip("\r\n"))
    print(f"stored {name} in {keychain.where()}")
    return 0


def cmd_secret_list(args):
    for name in keychain.names(args.prefix):
        print(name)
    return 0


def not_before(clock, now=None):
    """The next time this machine's clock reads HH:MM, as the UTC stamp a stage carries. `now` is a local time
    without a zone; the local zone's rules for the day in question apply, so a clock change in between is right."""
    now = now or datetime.datetime.now()
    try:
        hour, minute = (int(part) for part in clock.split(":"))
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        raise deploy.DeployError(f"--not-before takes a local time as HH:MM, not {clock!r}") from None
    if at <= now:
        at += datetime.timedelta(days=1)
    return time.strftime(staged.STAMP, time.gmtime(time.mktime(at.timetuple())))


def cmd_deploy(args):
    return deploy.deploy(args.repo or manifest.find_repo(), args.host, only=args.job, start=not args.off,
                         overwrite_files=args.overwrite_files, update_secrets=args.update_secrets,
                         dry_run=args.dry_run, force=args.force,
                         allow_dirty=args.allow_dirty, when_idle=args.when_idle or args.not_before is not None,
                         not_before=not_before(args.not_before) if args.not_before is not None else None)


def cmd_stage(args):
    try:
        request = json.load(sys.stdin)
    except ValueError:
        raise deploy.DeployError("bad staged deploy") from None
    return staged.stage(request, deploy.lookout_root().parent, datetime.datetime.now(datetime.timezone.utc))


def cmd_apply_staged(args):
    staged.apply_all(deploy.lookout_root().parent, datetime.datetime.now(datetime.timezone.utc))
    return 0


def cmd_staged(args):
    if args.host:
        target = machine.target(args.host)
        repo = (args.repo or manifest.find_repo()).resolve().name
        remote = f"cd {shlex.quote(deploy.remote_dir(target, repo))} && exec .venv/bin/lookout staged"
        if args.cancel:
            remote += f" --cancel {shlex.quote(args.cancel)}"
        return deploy.run(deploy.ssh_command(target) + [remote]).returncode
    if args.cancel:
        had = staged.discard(args.cancel, deploy.lookout_root().parent)
        print(f"dropped the deploy staged for {args.cancel}" if had else f"nothing is staged for {args.cancel}")
        return 0
    found = staged.pending()
    for stage in found.values():
        print(staged.describe(stage))
    if not found:
        print("nothing is staged")
    return 0


def cmd_receive(args):
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        raise deploy.DeployError("bad deploy payload") from None
    return deploy.receive(payload, args.repo or manifest.find_repo())


def build_parser():
    parser = argparse.ArgumentParser(prog="lookout", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", type=Path, help="the repo whose jobs.toml to use (default: the nearest one above "
                                                  "the working directory)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", parents=[common], help="each job, on or off, with its agents' state").set_defaults(run=cmd_list)
    sub.add_parser("check", parents=[common], help="validate jobs.toml and the files it names").set_defaults(run=cmd_check)
    p = sub.add_parser("install", parents=[common], help="write a job's units and start its agents")
    p.add_argument("job", nargs="?")
    p.add_argument("--all", action="store_true", help="install every job that runs on this machine, skipping the rest")
    p.add_argument("--off", action="store_true", help="write the units but leave the agents off")
    p.set_defaults(run=cmd_install)
    p = sub.add_parser("uninstall", parents=[common], help="stop a job's agents and remove their units")
    p.add_argument("job")
    p.set_defaults(run=cmd_uninstall)
    for name in ("on", "off"):
        p = sub.add_parser(name, parents=[common], help=f"switch an installed job {name}")
        p.add_argument("job")
        p.set_defaults(run=cmd_switch)
    p = sub.add_parser("deploy", parents=[common], help="copy the repo and lookout to another machine and install "
                                                         "its jobs there")
    p.add_argument("host", help="a [hosts.<name>] in ~/.config/lookout/config.toml")
    p.add_argument("--job", action="append", default=[], metavar="ID",
                   help="deploy only this job and its files (repeatable); the default is every job that runs there")
    p.add_argument("--off", action="store_true",
                   help="install the jobs added now off; jobs already installed there keep their state")
    p.add_argument("--overwrite-files", action="store_true",
                   help="replace the target's copy of each deployed job's config and files (needs --job once the repo is "
                        "there)")
    p.add_argument("--update-secrets", action="store_true", help="replace secrets the target already has")
    p.add_argument("--allow-dirty", action="store_true",
                   help="deploy even when the repo or the lookout clone has uncommitted changes to tracked files")
    p.add_argument("--force", action="store_true",
                   help="deploy without asking the jobs' `busy` commands, even if that cuts one off mid-run")
    p.add_argument("--when-idle", action="store_true",
                   help="copy the code beside the live folders and let the target apply it once none of the repo's "
                        "jobs is busy, so this machine doesn't have to wait")
    p.add_argument("--not-before", metavar="HH:MM",
                   help="with --when-idle (which it implies), don't apply before the next time the local clock "
                        "reads this")
    p.add_argument("--dry-run", action="store_true", help="print the commands without running any (secrets hidden)")
    p.set_defaults(run=cmd_deploy)
    p = sub.add_parser("staged", parents=[common], help="the deploys staged on this machine, or on a host, and what "
                                                         "each is waiting for")
    p.add_argument("host", nargs="?", help="a [hosts.<name>] in ~/.config/lookout/config.toml")
    p.add_argument("--cancel", metavar="REPO", help="drop the deploy staged for this repo")
    p.set_defaults(run=cmd_staged)
    sub.add_parser("apply-staged", help="apply every staged deploy whose jobs are idle; a timer on the target runs "
                                        "this").set_defaults(run=cmd_apply_staged)
    secret = sub.add_parser("secret", help="store and list secrets (stored in ~/.config/lookout/secrets on Linux)")
    secret_sub = secret.add_subparsers(dest="secret_command", required=True)
    p = secret_sub.add_parser("set", help="store a secret, prompting for its value or reading it from stdin")
    p.add_argument("name")
    p.set_defaults(run=cmd_secret_set)
    p = secret_sub.add_parser("list", help="print the stored secret names, one per line")
    p.add_argument("prefix", nargs="?", default="")
    p.set_defaults(run=cmd_secret_list)
    sub.add_parser("serve", help="serve the Jobs page (lookout serve --help)", add_help=False)
    sub.add_parser("push", help="send a Pushover notification (lookout push --help)", add_help=False)
    sub.add_parser("heartbeat", help="ping a dead-man check URL with this machine's state (lookout heartbeat --help)",
                   add_help=False)
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "push":  # its own flags, so argparse here never sees them
        return push.main(argv[1:])
    if argv and argv[0] == "serve":
        return server.main(argv[1:])
    if argv and argv[0] == "heartbeat":
        return heartbeat.main(argv[1:])
    if argv and argv[0] in ("_receive", "_stage"):  # the target's half of a deploy; kept out of --help
        receiver = argparse.ArgumentParser(prog=f"lookout {argv[0]}")
        receiver.add_argument("--repo", type=Path)
        args = receiver.parse_args(argv[1:])
        args.run = cmd_receive if argv[0] == "_receive" else cmd_stage
    else:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.command == "install" and bool(args.job) == args.all:
            parser.error("name one job, or pass --all")
    try:
        return args.run(args)
    except (manifest.ManifestError, agents.JobError, keychain.SecretError, machine.ConfigError,
            deploy.DeployError) as err:
        log.error(str(err))
        return 1


if __name__ == "__main__":
    sys.exit(main())
