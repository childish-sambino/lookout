"""A deploy that is copied now and switched over later, by the target itself.

`lookout deploy HOST --when-idle` copies the code beside the live folders, not over them, and hands the target a
stage: the same payload a deploy ends with, the repo's setup commands, and its jobs' `busy` commands. Nothing that
is running is touched, so the deploying machine can leave. On the target a timer runs `lookout apply-staged` every
minute. When none of the repo's jobs says it is busy, and not before the stage's time when it has one, that copies
the staged code over the live folders, runs the setup, and runs `lookout _receive`, which is how every deploy ends.
It pushes when a stage is applied and when one fails.

`stage` is the target's half of the staging and `apply_all` the timer's. A stage is one JSON file per repo in
~/.config/lookout/staged, private to the user since it holds commands this machine will run; secrets are stored
when the stage arrives and are never written into it. A newer stage of a repo replaces the older, and so does an
ordinary deploy. A stage that fails is kept, marked, and not tried again.

Standard library only, and Python 3.9 compatible.
"""

import datetime
import json
import os
import shutil
import subprocess
from pathlib import Path

import lookout
from lookout import deploy, joblog, machine

log = joblog.get("staged")

FOLDER = "staged"   # under the config folder: <repo>.json
TREES = ".staged"   # under the workspace: <repo>/<stage id>/<tree>/, the staged copies
STAMP = "%Y-%m-%dT%H:%M:%SZ"
APPLYING = "LOOKOUT_APPLYING_STAGE"  # the id of the stage whose apply is running `_receive`, in its environment
AGENT = "apply-staged"               # the argument that marks the timer's own agent
BUSY_TIMEOUT = 60                    # seconds a `busy` command gets to answer


def folder():
    return machine.config_dir() / FOLDER


def workspace():
    """The folder that holds the lookout clone and every deployed repo, from where this lookout is. A target's copy
    of lookout is not a git checkout, so nothing about git is asked."""
    return Path(lookout.__file__).resolve().parents[3]


def _name(repo):
    """The repo's name, refused unless it is one plain folder name, since it becomes part of paths that are
    deleted."""
    if not isinstance(repo, str) or not machine.FOLDER.match(repo) or repo in (".", ".."):
        raise deploy.DeployError(f"{repo!r} isn't a repo's folder name")
    return repo


def trees(workspace, repo, stage_id=None):
    """Where a repo's staged copies are kept on the target: every stage's, or one stage's."""
    root = Path(workspace) / TREES / _name(repo)
    return root / _name(stage_id) if stage_id else root


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def valid(stage):
    """Whether a stage has the keys and types `deploy` sends."""
    if not isinstance(stage, dict) or not {"id", "payload", "repo", "setup", "busy", "not_before"} <= set(stage):
        return False
    busy, before = stage["busy"], stage["not_before"]
    return (deploy.valid_payload(stage["payload"])
            and all(isinstance(stage[key], str) and bool(machine.FOLDER.match(stage[key]))
                    and stage[key] not in (".", "..") for key in ("repo", "id"))
            and stage["repo"] in stage["payload"]["trees"] and _strings(stage["setup"])
            and isinstance(busy, list) and all(isinstance(ask, list) and len(ask) == 2 and isinstance(ask[0], str)
                                               and _strings(ask[1]) and ask[1] for ask in busy)
            and (before is None or _moment(before) is not None))


def _moment(text):
    try:
        return datetime.datetime.strptime(text, STAMP).replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def _read(repo):
    """The repo's stage as its file has it now, or None."""
    try:
        stage = json.loads((folder() / f"{_name(repo)}.json").read_text())
    except (OSError, ValueError):
        return None
    return stage if valid(stage) and stage["repo"] == repo else None


def _write(stage):
    path = folder() / f"{stage['repo']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    deploy._atomic_write(path, json.dumps(stage, indent=2, sort_keys=True) + "\n")
    os.chmod(str(path), 0o600)


def _mark(stage, **changes):
    """Write the stage with `changes`, unless its file now holds another stage (a newer one, or none after a cancel
    or a deploy), which is left as it is. Returns the stage written, or None."""
    now = _read(stage["repo"])
    if not now or now["id"] != stage["id"]:
        return None
    marked = dict(stage, **changes)
    _write(marked)
    return marked


def stage(request, workspace, now):
    """The target's half of `deploy --when-idle`: store the secrets now, keep the rest for `apply_all`, and clear
    away the copies of any stage this one replaces. Its own copies are already in place. Returns 0."""
    if not valid(request):
        raise deploy.DeployError("bad staged deploy")
    old = _read(request["repo"])
    if old and old.get("applying") and not old.get("failed"):
        raise deploy.DeployError(f"a staged deploy of {request['repo']} is being applied right now; stage again in "
                                 "a minute")
    payload = request["payload"]
    deploy.store_secrets(payload)
    kept = {name: request[name] for name in ("id", "payload", "repo", "setup", "busy", "not_before")}
    kept.update(payload=dict(payload, secrets={}, update_secrets=False), staged_at=now.strftime(STAMP))
    _write(kept)
    root = trees(workspace, request["repo"])
    for other in (root.iterdir() if root.is_dir() else ()):
        if other.name != request["id"]:
            shutil.rmtree(str(other), ignore_errors=True)
    when = f"not before {request['not_before']}, and " if request["not_before"] else ""
    print(f"staged {request['repo']}: it is applied {when}when none of its jobs is busy")
    return 0


def pending(warn=True):
    """Every stage waiting here, by repo name. A file that isn't a stage is left out, and named in the log unless
    `warn` is off."""
    found = {}
    for path in sorted(folder().glob("*.json")):
        stage = _read(path.stem) if machine.FOLDER.match(path.stem) else None
        if stage:
            found[path.stem] = stage
        elif warn:
            log.warning(f"{path.name} in {folder()} isn't a staged deploy this lookout can read")
    return found


def summary():
    """What the Jobs page shows of each stage here: its repo, when it was staged, what it is waiting for, and
    whether it failed. Nothing of the payload or the commands it holds."""
    return [{"repo": name, "staged_at": stage.get("staged_at"), "failed": bool(stage.get("failed")),
             "state": _state(stage)} for name, stage in pending(warn=False).items()]


def discard(repo, workspace):
    """Drop a repo's stage and every staged copy of it. Returns whether there was one. A stage whose own apply is
    running this (through `_receive`) is left for that apply to finish with."""
    stage = _read(_name(repo))
    if stage and os.environ.get(APPLYING) == stage["id"]:
        return False
    path = folder() / f"{repo}.json"
    had = path.exists()
    if had:
        path.unlink()
    shutil.rmtree(str(trees(workspace, repo)), ignore_errors=True)
    return had


def describe(stage):
    """One line on a stage, for `lookout staged`."""
    return f"{stage['repo']}: staged {stage.get('staged_at', 'at an unknown time')}, {_state(stage)}"


def _state(stage):
    if stage.get("failed"):
        return f"failed: {stage['failed']}"
    if stage.get("applying"):
        return "being applied"
    return stage.get("waiting") or "waiting for the next check"


def _busy(stage, repo, runner):
    """Why the stage can't be applied yet, or None. A `busy` command that exits 0 says its job is mid-run, 1 that
    it isn't, and anything else, or no answer in a minute, is not an answer, so the stage waits."""
    env = dict(os.environ, PATH=str(Path.home() / ".local" / "bin") + os.pathsep + os.environ.get("PATH", ""))
    for job_id, argv in stage["busy"]:
        try:
            code = runner(argv, cwd=str(repo), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=BUSY_TIMEOUT).returncode
        except (OSError, subprocess.SubprocessError) as err:
            return f"can't tell whether {job_id} is busy ({type(err).__name__})"
        if code == 0:
            return f"{job_id} is busy"
        if code != 1:
            return f"can't tell whether {job_id} is busy (its busy command exited {code})"
    return None


def _current(stage, payload):
    """The payload with any tree left out that an ordinary deploy has sent here since the stage was made. The
    lookout clone is shared by every repo, so another repo's deploy can have brought a newer one, and this stage's
    copy would put the older one back."""
    staged_at = _moment(stage.get("staged_at"))
    keep = {}
    for tree, files in payload["trees"].items():
        record = machine.config_dir() / "deployed" / f"{tree}.files"
        try:
            newer = (tree != stage["repo"] and staged_at is not None
                     and record.stat().st_mtime > staged_at.timestamp())
        except OSError:
            newer = False
        if newer:
            log.info(f"{stage['repo']}: {tree} was deployed after this was staged, so the staged copy is left out")
        else:
            keep[tree] = files
    return dict(payload, trees=keep)


def _apply(stage, workspace, runner):
    """Copy the staged code over the live folders, run the setup, and install the jobs. Returns None, or what
    failed."""
    repo, payload = Path(workspace) / stage["repo"], _current(stage, stage["payload"])
    source = trees(workspace, stage["repo"], stage["id"])
    for tree, files in sorted(payload["trees"].items()):
        copied = runner(["rsync", "-a", "--files-from=-", f"{source / tree}/", f"{Path(workspace) / tree}/"],
                        input="\n".join(files) + "\n", text=True)
        if copied.returncode != 0:
            return (f"copying {tree} failed (exit {copied.returncode}); some of the new code may be in place and "
                    "the jobs were not restarted")
    if stage["setup"]:
        built = runner(["sh", "-s"], input=deploy.setup_script(str(repo), stage["setup"]), text=True)
        if built.returncode != 0:
            return f"setup failed (exit {built.returncode}); the new code is in place and the jobs were not restarted"
    received = runner([str(repo / ".venv" / "bin" / "lookout"), "_receive"], cwd=str(repo),
                      input=json.dumps(payload), text=True, env=dict(os.environ, **{APPLYING: stage["id"]}))
    if received.returncode != 0:
        return f"installing the jobs failed (exit {received.returncode}); the new code is in place"
    return None


def _push(title, message):
    from lookout import push
    try:
        joblog.jobs_push(title, message)
    except push.PushError as err:
        log.warning(f"couldn't push ({err})")


def apply_all(workspace, now, runner=None, notify=None):
    """Apply every stage that is due and whose jobs are idle. Returns the number applied.

    A stage is marked as being applied before anything changes, so one that is cut off partway (a crash, a reboot)
    is found on a later run, marked failed, and pushed, and is never applied twice. Every write and delete checks
    that the file still holds the same stage, so a newer stage, a cancel, or an ordinary deploy that arrives in
    between is left alone."""
    runner, notify = runner or subprocess.run, notify or _push
    applied = 0
    for name, stage in pending().items():
        if stage.get("failed"):
            continue
        if stage.get("applying"):
            problem = "it was cut off while being applied; some of the new code may be in place"
            if _mark(stage, failed=problem):
                log.error(f"{name}: {problem}")
                notify(f"Staged deploy of {name} failed", f"{problem}. See `lookout staged` on {_here()}.")
            continue
        before = _moment(stage["not_before"]) if stage["not_before"] else None
        repo = Path(workspace) / name
        missing = not (repo / ".venv" / "bin" / "lookout").exists()
        if before and now < before:
            waiting = f"waiting until {stage['not_before']}"
        else:
            waiting = None if missing else _busy(stage, repo, runner)
        if waiting:
            if stage.get("waiting") != waiting and _mark(stage, waiting=waiting):
                log.info(f"{name}: {waiting}")
                if waiting.startswith("can't tell"):   # it would wait for good, so say so once
                    notify(f"Staged deploy of {name} is stuck", f"{waiting}. See `lookout staged` on {_here()}.")
            continue
        stage = _mark(stage, applying=now.strftime(STAMP))
        if not stage:
            continue
        try:
            problem = (f"{name} isn't deployed here yet, and a first deploy can't be staged" if missing
                       else _apply(stage, workspace, runner))
        except (OSError, subprocess.SubprocessError) as err:
            problem = f"{type(err).__name__} while applying; some of the new code may be in place"
        if problem:
            log.error(f"{name}: {problem}")
            _mark(stage, failed=problem)
            notify(f"Staged deploy of {name} failed", f"{problem}. See `lookout staged` on {_here()}.")
            continue
        current = _read(name)
        if current and current["id"] == stage["id"]:
            (folder() / f"{name}.json").unlink()
        shutil.rmtree(str(trees(workspace, name, stage["id"])), ignore_errors=True)
        log.info(f"{name}: applied the deploy staged {stage.get('staged_at')}")
        notify(f"Deployed {name}", f"The deploy staged {stage.get('staged_at')} was applied.")
        applied += 1
    return applied


def _here():
    return machine.name() or "the target"
