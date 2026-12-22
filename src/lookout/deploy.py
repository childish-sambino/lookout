"""Copy a repo and the lookout clone to another machine over SSH and install the repo's jobs there.

`deploy` runs here. It checks everything it can before any remote call, probes the target, copies the code with
rsync, seeds the files a job needs (the first time only, unless asked), runs the repo's setup commands to build its
venv, and then runs `lookout _receive` on the target with one JSON payload on stdin: the secret values, which never
appear on a command line or in any output, plus the file lists and the job ids. `receive` is that remote half:
it names the machine, prunes files deleted here, stores the secrets, and installs the jobs.

A deploy never changes whether a job that's already installed on the target is on or off, and never overwrites a
job's own state files: `files` and `config` are seeded only when the target lacks them, unless `--overwrite-files` is
given together with `--job`.

Standard library only, and Python 3.9 compatible.
"""

import json
import os
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

import lookout
from lookout import agents, joblog, keychain, machine, manifest, push

log = joblog.get("deploy")

EXCLUDED_ROOTS = ("data", ".venv", "tmp")  # never copied: personal data and what the target builds itself
REMOTE_PATH = 'export PATH="$HOME/.local/bin:$PATH"'  # a non-interactive SSH shell on Debian doesn't read ~/.profile
HIDDEN = "<hidden>"


class DeployError(Exception):
    pass


def run(argv, input=None, capture=False):
    """The default runner: one command, with `input` on its stdin."""
    return subprocess.run(argv, input=input, text=True, capture_output=capture)


def ssh_command(target):
    """The ssh command for the target, ending at user@address. It calls the ssh binary, not a shell alias, offers
    only the deploy key, and turns agent forwarding off, so nothing of this machine's ssh agent reaches the server."""
    return ["ssh", "-i", str(target.key), "-o", "IdentitiesOnly=yes", "-o", "ForwardAgent=no", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20", "-p", str(target.port),
            f"{target.user}@{target.address}"]


def rsync_shell(target):
    """The value of rsync's -e: the ssh command without the destination."""
    return shlex.join(ssh_command(target)[:-1])


def _under(rel, paths):
    """Whether rel is one of the paths or inside one of them."""
    parts = PurePosixPath(rel).parts
    return any(parts[:len(PurePosixPath(p).parts)] == PurePosixPath(p).parts for p in paths)


def tree_files(root, skip=()):
    """The repo's files to copy, relative to it and sorted: what git tracks plus what it doesn't ignore, minus
    anything under a root-level data/, .venv/, or tmp/, minus the `skip` paths and anything inside them (the seeds,
    which are copied on their own terms), and minus paths deleted but still in the index."""
    root = Path(root)
    result = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=str(root),
                            capture_output=True)
    if result.returncode != 0:
        raise DeployError(f"{root} isn't a git checkout")
    files = set()
    for raw in result.stdout.decode(errors="surrogateescape").split("\0"):
        if (not raw or PurePosixPath(raw).parts[0] in EXCLUDED_ROOTS or _under(raw, skip)
                or not os.path.lexists(str(root / raw))):
            continue
        if "\n" in raw:
            raise DeployError(f"{root / raw!r} has a newline in its name, which the file list can't carry")
        files.add(raw)
    return sorted(files)


def _destination(target, dest):
    return f"{target.user}@{target.address}:{dest}/"


def rsync_tree(target, root, dest, files):
    """(argv, input) that copies the file list into dest on the target."""
    return (["rsync", "-a", "--files-from=-", "-e", rsync_shell(target), f"{root}/", _destination(target, dest)],
            "\n".join(files) + "\n")


def rsync_seed(target, root, dest, paths, overwrite):
    """(argv, input) that copies files and folders the target may already have. -r is needed because -a doesn't
    imply it with --files-from. Without `overwrite`, anything already there stays as the target has it."""
    argv = ["rsync", "-a", "-r", "--files-from=-"] + ([] if overwrite else ["--ignore-existing"])
    argv += ["-e", rsync_shell(target), f"{root}/", _destination(target, dest)]
    return argv, "\n".join(paths) + "\n"


def remote_dir(target, folder):
    return f"{target.workspace}/{folder}"


def probe_script(workspace, remote_repo=None, seeds=(), busy=(), stage=None):
    """A POSIX sh script that prints what the target has: its OS, uv, rsync, lingering, and user, `repo=yes` when the
    repo's folder is already there, and `have=<path>` for each seed that already exists. For each (job id, command)
    in `busy` it runs the command in the repo, when the repo is there, and prints `busy=<id> <exit code> <the last
    line it wrote>`. When the repo has a staged deploy waiting it prints `staged=yes`, and `applying=yes` when that
    one is being applied right now. It then makes the workspace folder, and the `stage` folder when one is named,
    where a staged deploy's copies go."""
    lines = [REMOTE_PATH,
             'echo "os=$(uname -s)"',
             'echo "uv=$(command -v uv || true)"',
             'echo "rsync=$(command -v rsync || true)"',
             'echo "linger=$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null || true)"',
             'echo "user=$(id -un)"']
    if remote_repo:
        lines.append(f'test -d {shlex.quote(remote_repo)} && echo "repo=yes" || echo "repo=no"')
        for seed in seeds:
            lines.append(f"test -e {shlex.quote(remote_repo + '/' + seed)} && echo {shlex.quote('have=' + seed)} "
                         "|| true")
        for job_id, argv in busy:
            lines.append(f"if test -d {shlex.quote(remote_repo)}; then "
                         f"out=$(cd {shlex.quote(remote_repo)} && {shlex.join(argv)} 2>&1 </dev/null); "
                         f'echo "busy={job_id} $? $(printf \'%s\\n\' "$out" | tail -n 1)"; fi')
        lines.append(f'f={_staged_file(remote_repo)}; if test -e "$f"; then echo "staged=yes"; '
                     'grep -q \'"applying"\' "$f" && ! grep -q \'"failed"\' "$f" && echo "applying=yes"; fi; true')
    lines.append(f"mkdir -p {shlex.quote(workspace)}")
    if stage:
        lines.append(f"mkdir -p {shlex.quote(stage)}")
    return "\n".join(lines) + "\n"


def _staged_file(remote_repo):
    """The target's file for the repo's staged deploy, for a shell to expand. A repo's folder name has no character
    a shell reads."""
    return f'"$HOME/.config/lookout/staged/{PurePosixPath(remote_repo).name}.json"'


def setup_script(remote_repo, commands):
    return "set -e\n" + REMOTE_PATH + "\n" + f"cd {shlex.quote(remote_repo)}\n" + "\n".join(commands) + "\n"


def default_setup(lookout_folder):
    return ("test -x .venv/bin/python || uv venv --managed-python --python 3.9 .venv",
            f"uv pip install --python .venv/bin/python -e ../{lookout_folder}")


def lookout_root():
    """The lookout clone's folder: the repo root above src/."""
    root = Path(lookout.__file__).resolve().parents[2]
    if not (root / "pyproject.toml").is_file() or not (root / ".git").exists():
        raise DeployError("lookout isn't installed from a git clone, so deploy can't copy it; install it editable "
                          "from a clone")
    return root


def parse_probe(text):
    """The probe's `key=value` lines as a dict, with every `have=` path gathered under "have" and every `busy=`
    answer under "busy" as (job id, exit code, last line)."""
    found = {"have": [], "busy": []}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if key == "have" and sep:
            found["have"].append(value)
        elif key == "busy" and sep:
            job_id, _, rest = value.partition(" ")
            code, _, said = rest.partition(" ")
            found["busy"].append((job_id, int(code) if code.isdigit() else -1, said.strip()))
        elif sep:
            found[key.strip()] = value.strip()
    return found


def _last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def _secret_names(jobs):
    """(required, optional, wildcards): the secret names the deployed jobs need, as lists of names, and the
    `prefix*` entries."""
    required, optional, wildcards = [], [], []

    def add(into, name):
        if name not in into:
            into.append(name)

    for job in jobs:
        if job.push_app:
            add(required, "pushover-user")
            add(required, push.token_service(job.push_app))
        else:
            add(optional, "pushover-user")
            add(optional, push.token_service(joblog.JOBS_APP))
        for entry in job.secrets:
            add(wildcards if entry.endswith("*") else required, entry)
    optional = [n for n in optional if n not in required]
    return required, optional, wildcards


def _present(name):
    try:
        return keychain.exists(name)
    except keychain.SecretError as err:
        raise DeployError(str(err)) from None


def plan_secrets(jobs):
    """The secret names to send. Raises DeployError naming every missing required one with the command that stores
    it; a missing optional one, or a `prefix*` that matches nothing, is a warning."""
    required, optional, wildcards = _secret_names(jobs)
    missing = [n for n in required if not _present(n)]
    if missing:
        raise DeployError("these secrets are missing from " + keychain.where() + ", and the jobs need them:\n  " +
                          "\n  ".join(f"{n}: {keychain.store_hint(n)}" for n in missing))
    names = list(required)
    for name in optional:
        if _present(name):
            names.append(name)
        else:
            log.warning(f"{name} isn't stored, so jobs on the target can't push with it")
    for entry in wildcards:
        matched = keychain.names(entry[:-1])
        if not matched:
            log.warning(f"no secret matches {entry}")
        names += [n for n in matched if n not in names]
    return names


def _seed_paths(job):
    """The job's config and files as repo-relative POSIX strings."""
    return [PurePosixPath(job.rel(path)).as_posix() for path in ([job.config] if job.config else []) + list(job.files)]


def _seeds(repo, jobs):
    """Each job's config and files, once each; one that isn't here is a warning."""
    seeds = []
    for job in jobs:
        for rel in _seed_paths(job):
            if "\n" in rel:
                raise DeployError(f"jobs.{job.id}: {rel!r} has a newline in its name")
            if rel in seeds:
                continue
            if not (repo / rel).exists():
                log.warning(f"jobs.{job.id}: {rel} doesn't exist here, so it isn't copied")
                continue
            seeds.append(rel)
    return seeds


def _on_here(job):
    """Whether any of the job's agents is loaded and not disabled, so a half-installed job still counts."""
    return any(s["loaded"] and not s["disabled"] for s in agents.statuses(job))


def guard_duplicates(jobs):
    """Refuses a job that's on here and would also run on the target: one with no `hosts` list, or one pinned to
    other machines than this one. A job whose `hosts` names this machine as well is meant to run on both."""
    here = machine.name()
    for job in jobs:
        if machine.runs_on(job.hosts, here) and job.hosts is not None:
            continue
        if not _on_here(job):
            continue
        if job.hosts is None:
            fix = f'add hosts = ["{here or "mac"}"] to the job to keep it here, or turn it off here (lookout off {job.id})'
        else:
            fix = f"turn it off here (lookout off {job.id})"
        raise DeployError(f"{job.id} is on here and would also run on the target; {fix}, or deploy with --off")


def _busy_commands(m, host):
    """(job id, command) for each of the repo's jobs on `host` that has a `busy` command, with the command's first
    item relative to the repo when it's inside it. Every such job is asked, not just the ones being deployed, since
    the copy replaces the code all of them are running."""
    return [(job.id, [PurePosixPath(job.rel(job.busy[0])).as_posix(), *job.busy[1:]])
            for job in m.jobs.values() if job.busy and machine.runs_on(job.hosts, host)]


def guard_busy(answers, host):
    """Refuses when a job's `busy` command said it is mid-run (exit 0), or didn't give a plain no (exit 1)."""
    for job_id, code, said in answers:
        if code == 0:
            raise DeployError(f"{job_id} is busy on {host}{': ' + said if said else ''}. A deploy would restart it "
                              "partway, so deploy when it's done, or with --force")
        if code != 1:
            raise DeployError(f"couldn't tell whether {job_id} is busy on {host}: its busy command exited {code}"
                              f"{' (' + said + ')' if said else ''}. If the copy there predates the command, "
                              "deploy once with --force while the job is idle")


def guard_clean(folders):
    """Refuses when a checkout has changes to tracked files that aren't committed. Deploy copies the working tree,
    so an edit in progress, yours or another session's, would go to the target half-done. Untracked files are
    copied as before."""
    for folder in folders:
        result = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=str(folder),
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise DeployError(f"{folder} isn't a git checkout")
        changed = [line[3:] for line in result.stdout.splitlines()]
        if changed:
            more = f", and {len(changed) - 5} more" if len(changed) > 5 else ""
            raise DeployError(f"{folder} has uncommitted changes ({', '.join(changed[:5])}{more}). Deploy copies the "
                              "working tree, so commit them or set them aside first, or deploy with --allow-dirty")


def _show(argv, input=None):
    print(shlex.join(argv))
    if input is not None:
        print("  stdin:\n" + "".join("    " + line + "\n" for line in input.splitlines()), end="")


def pick_jobs(m, host, only):
    """The jobs to deploy: the ones that run on host, limited to `only` (job ids) when it's given. An id that isn't
    in the repo or doesn't run on host is an error."""
    runnable = [j for j in m.jobs.values() if machine.runs_on(j.hosts, host)]
    for job_id in only:
        if job_id not in m.jobs:
            raise DeployError(f"no job named {job_id!r} in {m.path}; the jobs are: {', '.join(m.jobs) or 'none'}")
        if job_id not in [j.id for j in runnable]:
            raise DeployError(f"{job_id} doesn't run on {host} (its hosts are {', '.join(m.jobs[job_id].hosts)})")
    jobs = [j for j in runnable if not only or j.id in only]
    if not jobs:
        raise DeployError(f"no job in {m.path} runs on {host}")
    return jobs


def deploy(repo, host, *, only=(), start=True, overwrite_files=False, update_secrets=False, dry_run=False,
           force=False, allow_dirty=False, when_idle=False, not_before=None, stage_id=None, runner=run):
    """Copy the repo (and lookout) to `host` and install the repo's jobs that run there (just those in `only`, when
    given). Jobs already installed on the host keep their on or off state; `start` says whether the ones added now
    start. A seed (a job's config or file) that the host already has isn't copied again unless `overwrite_files`,
    which needs `only` once the repo is on the host. A job of the repo whose `busy` command says it is mid-run stops
    the deploy before anything is copied, unless `force`, and so do uncommitted changes to tracked files in the
    repo or the lookout clone, unless `allow_dirty`. Every other refusal that can be made here comes before
    the first remote call. Returns 0.

    With `when_idle` nothing running is touched: the code is copied beside the live folders and the host applies
    it itself once none of the repo's jobs is busy, and not before `not_before` (a UTC "YYYY-MM-DDTHH:MM:SSZ")
    when that is given. See staged.py."""
    from lookout import cli, staged  # both import this module
    if when_idle and overwrite_files:
        raise DeployError("--overwrite-files replaces a job's live state, so it can't be staged; deploy it directly "
                          "while the job is idle")
    if when_idle and force:
        raise DeployError("--force restarts a busy job now and --when-idle waits for it; pick one")
    repo = Path(repo).resolve()
    m = manifest.load(repo)
    if manifest.is_worktree(m.repo):
        raise DeployError(f"{m.repo} is a linked git worktree; deploy from the main checkout")
    target = machine.target(host)
    clone = lookout_root()
    for folder in (m.repo.name, clone.name):
        if not machine.FOLDER.match(folder) or folder in (".", ".."):
            raise DeployError(f"{folder!r} can't be a folder on {host}: use letters, digits, dots, underscores, "
                              "and hyphens, not starting with a hyphen")
    jobs = pick_jobs(m, host, list(only))
    if when_idle:
        for job in m.jobs.values():
            if machine.runs_on(job.hosts, host) and any(staged.AGENT in agent.command for agent in job.agents):
                raise DeployError(f"{job.id} is the job that applies staged deploys on {host}, and applying its own "
                                  f"repo would stop it partway; deploy {m.repo.name} without --when-idle")
    errors, warnings = cli.check(m)
    for line in warnings:
        log.warning(line)
    if errors:
        raise DeployError("jobs.toml has errors:\n  " + "\n  ".join(errors))
    if start:
        guard_duplicates(jobs)
    if not allow_dirty:
        guard_clean((m.repo, clone))
    secret_names = plan_secrets(jobs)
    seeds = _seeds(m.repo, jobs)
    every_seed = sorted({rel for job in m.jobs.values() for rel in _seed_paths(job)})  # no deploy replaces these
    trees = {clone.name: tree_files(clone), m.repo.name: tree_files(m.repo, skip=every_seed)}
    setup = m.setup or default_setup(clone.name)
    remote_repo = remote_dir(target, m.repo.name)
    ssh = ssh_command(target)
    payload = {"host": host, "peer": machine.name(), "jobs": [j.id for j in jobs], "start_new": start,
               "trees": trees, "seeds": every_seed, "secrets": {}, "update_secrets": update_secrets}
    asks = () if force or when_idle else _busy_commands(m, host)
    stage_id = stage_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)
    staging = f"{target.workspace}/{staged.TREES}/{m.repo.name}/{stage_id}" if when_idle else None
    probe = ("probe", ssh + ["sh", "-s"], probe_script(target.workspace, remote_repo, seeds, asks, staging), True)
    receive = ssh + [f"cd {shlex.quote(remote_repo)} && exec .venv/bin/lookout {'_stage' if when_idle else '_receive'}"]
    request = {"id": stage_id, "payload": payload, "repo": m.repo.name, "setup": list(setup),
               "busy": [[job_id, argv] for job_id, argv in _busy_commands(m, host)], "not_before": not_before}

    def steps(seeds_to_copy, drop_staged=False):
        found = []
        if drop_staged:  # this deploy is newer than what is staged, which must not be applied over it
            found.append(("dropping the staged deploy", ssh + [
                f"rm -f {_staged_file(remote_repo)} && "
                f"rm -rf {shlex.quote(target.workspace + '/' + staged.TREES + '/' + m.repo.name)}"], None))
        for folder, root in ((clone.name, clone), (m.repo.name, m.repo)):
            argv, text = rsync_tree(target, root, f"{staging}/{folder}" if when_idle else remote_dir(target, folder),
                                    trees[folder])
            found.append((f"copying {folder}", argv, text))
        if seeds_to_copy:
            argv, text = rsync_seed(target, m.repo, remote_repo, seeds_to_copy, overwrite_files)
            found.append(("seeding files", argv, text))
        if not when_idle:  # a staged deploy's setup runs on the host, when it is applied
            found.append(("setup", ssh + ["sh", "-s"], setup_script(remote_repo, setup)))
        return found

    if dry_run:
        print("# a seed the host already has is left out, and --overwrite-files without --job is refused once the "
              "repo is on the host; the probe tells which")
        for label, argv, text in [probe[:3]] + steps(seeds):
            _show(argv, f"({len(text.splitlines())} file names)" if label.startswith("copying ") else text)
        shown = dict(payload, secrets={n: HIDDEN for n in secret_names}, trees={t: f"{len(f)} files"
                                                                                for t, f in trees.items()})
        _show(receive, json.dumps(dict(request, payload=shown) if when_idle else shown, indent=2))
        return 0

    def must(label, result):
        if result.returncode != 0:
            raise DeployError(f"{label} failed on {host} (exit {result.returncode})")

    result = runner(probe[1], input=probe[2], capture=True)
    if result.returncode != 0:
        raise DeployError(f"can't reach {host}: {_last_line(result.stderr)}")
    found = parse_probe(result.stdout)
    if found.get("os") != "Linux":
        raise DeployError(f"{host} reports {found.get('os') or 'no operating system'}; deploy targets Linux")
    if not found.get("uv"):
        raise DeployError(f"install uv on {host}, e.g. curl -LsSf https://astral.sh/uv/install.sh | sh")
    if not found.get("rsync"):
        raise DeployError(f"install rsync on {host}: sudo apt install rsync")
    if found.get("linger") != "yes":
        user = found.get("user") or target.user
        raise DeployError(f"turn on lingering on {host}: sudo loginctl enable-linger {user}")
    guard_busy(found["busy"], host)
    if found.get("applying") == "yes":
        raise DeployError(f"a staged deploy of {m.repo.name} is being applied on {host} right now; try again in a "
                          "minute")
    if when_idle and found.get("repo") != "yes":
        raise DeployError(f"{m.repo.name} isn't on {host} yet, and a first deploy can't be staged; deploy it directly")
    if overwrite_files and not only and found.get("repo") == "yes":
        raise DeployError("--overwrite-files needs --job, so it can't replace another job's live state")
    to_copy = seeds if overwrite_files else [seed for seed in seeds if seed not in found["have"]]

    for label, argv, text in steps(to_copy, drop_staged=not when_idle and found.get("staged") == "yes"):
        if label.startswith("copying "):
            print(f"{label} ({len(trees[label[len('copying '):]])} files)")
        else:
            print(label)
        must(label, runner(argv, input=text))
    payload["secrets"] = {name: keychain.secret(name) for name in secret_names}  # read only now, and sent on stdin
    if when_idle:
        result = runner(receive, input=json.dumps(request))
        if result.returncode != 0:
            raise DeployError(f"staging failed on {host} (exit {result.returncode}). If the lookout there predates "
                              "staged deploys, deploy once without --when-idle while the jobs are idle")
        print(f"staged {m.repo.name} on {host}; `lookout staged {host}` shows it")
        return 0
    must("receive", runner(receive, input=json.dumps(payload)))
    print(f"deployed {m.repo.name} to {host}")
    return 0


def _list_of_strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def valid_payload(payload):
    """Whether the payload has exactly the keys and types deploy sends. Nothing in it is echoed on failure."""
    if not isinstance(payload, dict) or set(payload) != {"host", "peer", "jobs", "start_new", "trees", "seeds",
                                                         "secrets", "update_secrets"}:
        return False
    trees, secrets, peer = payload["trees"], payload["secrets"], payload["peer"]
    return (isinstance(payload["host"], str) and bool(manifest.NAME.match(payload["host"]))
            and (peer is None or (isinstance(peer, str) and bool(manifest.NAME.match(peer))))
            and _list_of_strings(payload["jobs"]) and _list_of_strings(payload["seeds"])
            and isinstance(payload["start_new"], bool) and isinstance(payload["update_secrets"], bool)
            and isinstance(trees, dict) and all(machine.FOLDER.match(t) and t not in (".", "..")
                                                and _list_of_strings(f) for t, f in trees.items())
            and isinstance(secrets, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                  for k, v in secrets.items()))


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(temp, str(path))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def prune(workspace, tree, files, protect=()):
    """Remove the files the last deploy of `tree` sent that this one didn't, and then the folders they leave empty,
    and record this deploy's list. Only paths that stay inside the tree are touched, so files the target made itself
    (.venv, data, tmp) are never removed, and neither is anything in `protect` (the seeds) or inside it. Returns the
    number of files removed."""
    record = machine.config_dir() / "deployed" / f"{tree}.files"
    try:
        old = set(record.read_text().splitlines())
    except OSError:
        old = set()
    root = Path(workspace) / tree
    real_root = Path(os.path.realpath(str(root)))
    removed = 0
    for rel in sorted(old - set(files)):
        pure = PurePosixPath(rel)
        if not rel or pure.is_absolute() or ".." in pure.parts or _under(rel, protect):
            continue
        path = root / pure
        real_parent = Path(os.path.realpath(str(path.parent)))
        if real_root not in (real_parent, *real_parent.parents):
            continue
        if path.is_symlink() or path.is_file():
            path.unlink()
            removed += 1
            folder = path.parent
            while folder != root:
                try:
                    folder.rmdir()
                except OSError:
                    break
                folder = folder.parent
    _atomic_write(record, "".join(f"{f}\n" for f in files))
    return removed


def store_secrets(payload):
    """Store a payload's secrets, keeping any this machine already has unless the payload says to replace them."""
    stored, kept = [], []
    for name in sorted(payload["secrets"]):
        if keychain.exists(name) and not payload["update_secrets"]:
            kept.append(name)
        else:
            keychain.store(name, payload["secrets"][name])
            stored.append(name)
    if stored or kept:
        print("secrets: " + "; ".join(part for part in (f"stored {', '.join(stored)}" if stored else "",
                                                        f"kept {', '.join(kept)}" if kept else "") if part))


def receive(payload, repo):
    """The target's half of a deploy: name the machine, prune, store the secrets, and install the jobs. Returns 1
    when a job failed to install, else 0."""
    if not valid_payload(payload):
        raise DeployError("bad deploy payload")
    machine.ensure_name(payload["host"])
    try:
        machine.ensure_peer(payload["peer"])
    except machine.ConfigError as err:  # only a convenience for `lookout check`, so it doesn't stop the deploy
        log.warning(str(err))
    repo = Path(repo)
    for tree, files in payload["trees"].items():
        removed = prune(repo.parent, tree, files, payload["seeds"] if tree == repo.name else ())
        if removed:
            print(f"pruned {removed} file{'s' if removed != 1 else ''} from {tree}")
    from lookout import staged  # it imports this module
    if staged.discard(repo.name, repo.parent):  # this deploy is newer than anything staged for the repo
        print(f"dropped the deploy that was staged for {repo.name}")
    store_secrets(payload)
    m = manifest.load(repo)
    failed = False
    for job_id in payload["jobs"]:
        try:
            if job_id not in m.jobs:
                raise agents.JobError(f"no job named {job_id!r} in {m.path}")
            job = m.jobs[job_id]
            existing = all(agents.installed(a) for a in job.agents)
            # A job that's already here keeps its on or off state; only a job added now follows --off.
            start = agents.is_on(agents.statuses(job)) if existing else payload["start_new"]
            agents.install(job, start=start)
            print(f"{job_id} is installed and {'on' if start else 'off'}" + (" (kept as it was)" if existing else ""))
        except agents.JobError as err:
            log.error(f"{job_id}: {err}")
            failed = True
    return 1 if failed else 0
