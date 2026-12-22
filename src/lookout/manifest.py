"""Read and check a repo's jobs.toml: the launchd or systemd jobs it runs, the settings the Jobs page edits, and its
panels.

The schema is in the README. `load(repo)` returns a Manifest of frozen dataclasses, with every placeholder expanded
and every path resolved, or raises ManifestError. Parsing is tomllib on Python 3.11+ and the vendored tomli before
that. Standard library only.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

try:
    import tomllib
except ImportError:  # Python before 3.11
    from lookout._vendor import tomli as tomllib

FILE = "jobs.toml"
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
DEFAULT_PYTHON = ".venv/bin/python"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SECRET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\*?$")  # a secret name, or a prefix ending in *
FIELD_KINDS = ("bool", "int", "float", "list")


class ManifestError(Exception):
    """A problem with a jobs.toml. The message starts with the file's path; `path` holds it."""

    def __init__(self, path, message):
        self.path = Path(path)
        super().__init__(f"{path}: {message}")


def _relative(repo, path):
    """The path relative to the repo when it's inside it, else the path as a string."""
    try:
        return str(Path(path).relative_to(repo))
    except ValueError:
        return str(path)


@dataclass(frozen=True)
class Field:
    path: str
    label: str
    kind: str
    help: str
    default: object
    min: Optional[float]
    max: Optional[float]


@dataclass(frozen=True)
class Section:
    title: str
    note: str
    fields: Tuple[Field, ...]


@dataclass(frozen=True)
class Agent:
    name: str
    label: str
    command: Tuple[str, ...]
    cwd: Path
    log: Path
    env: Dict[str, str]
    interval: Optional[int]
    keep_alive: bool
    throttle: Optional[int]


@dataclass(frozen=True)
class Job:
    repo: Path
    id: str
    title: str
    group: str
    about: str
    push_app: Optional[str]
    preflight: Tuple[str, ...]
    config: Optional[Path]
    logs: Tuple[Path, ...]
    activity: str
    hidden: bool
    links: tuple
    after_off: Tuple[Tuple[str, ...], ...]
    agents: Tuple[Agent, ...]
    sections: Tuple[Section, ...]
    python: Path
    hosts: Optional[Tuple[str, ...]] = None  # None: every machine
    secrets: Tuple[str, ...] = ()  # names (or `prefix*`) the job needs on a machine it's deployed to
    files: Tuple[Path, ...] = ()  # gitignored files or folders the job needs on a new machine
    busy: Tuple[str, ...] = ()  # a command that exits 0 while the job mustn't be restarted, 1 when it may be

    def agent(self, name):
        for agent in self.agents:
            if agent.name == name:
                return agent
        raise ManifestError(self.repo / FILE, f"jobs.{self.id} has no agent named {name!r}")

    def rel(self, path):
        return _relative(self.repo, path)


@dataclass(frozen=True)
class Panel:
    repo: Path
    id: str
    title: str
    group: str
    about: str
    command: Tuple[str, ...]
    log: Path
    links: tuple
    hosts: Optional[Tuple[str, ...]] = None  # None: every machine

    def rel(self, path):
        return _relative(self.repo, path)


@dataclass(frozen=True)
class Manifest:
    repo: Path
    path: Path
    label_prefix: str
    group: str
    python: Path
    jobs: Dict[str, Job]
    panels: Dict[str, Panel]
    setup: Optional[Tuple[str, ...]] = None  # shell lines that build the venv on a deploy target; None: the default


def expand(text, values, fail):
    """text with {name} replaced from values; {{ and }} are literal braces. fail(message) raises on anything else."""
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "{":
            if text.startswith("{{", i):
                out.append("{")
                i += 2
                continue
            end = text.find("}", i)
            if end == -1:
                fail(f"unclosed '{{' in {text!r}")
            name = text[i + 1:end]
            if name not in values:
                fail(f"unknown placeholder {{{name}}} in {text!r}; use {', '.join('{' + k + '}' for k in values)}")
            out.append(values[name])
            i = end + 1
        elif c == "}":
            if not text.startswith("}}", i):
                fail(f"single '}}' in {text!r}; write '}}}}' for a literal brace")
            out.append("}")
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


class _Reader:
    """Typed reads from one manifest's tables, each failing with the file and the dotted key."""

    def __init__(self, path, repo, python=None):
        self.path = path
        self.repo = repo
        self.values = {"repo": str(repo), "home": str(Path.home())}
        if python is not None:
            self.values["python"] = str(python)

    def fail(self, where, message):
        raise ManifestError(self.path, f"{where}: {message}" if where else message)

    def table(self, value, where, allowed):
        if not isinstance(value, dict):
            self.fail(where, "must be a table")
        unknown = sorted(set(value) - set(allowed))
        if unknown:
            self.fail(f"{where}.{unknown[0]}" if where else unknown[0],
                      f"unknown key {unknown[0]!r}; known keys: {', '.join(allowed)}")
        return value

    def expand(self, text, where):
        return expand(text, self.values, lambda message: self.fail(where, message))

    def string(self, table, key, where, *, required=False, default=None, pattern=None, expand=True):
        here = f"{where}.{key}" if where else key
        if key not in table:
            if required:
                self.fail(where, f"missing required key {key!r}")
            return default
        value = table[key]
        if not isinstance(value, str) or not value:
            self.fail(here, "must be a non-empty string")
        if expand:
            value = self.expand(value, here)
        if pattern and not pattern.match(value):
            self.fail(here, f"{value!r} must be lowercase letters, digits, and hyphens, starting with a letter or digit")
        return value

    def boolean(self, table, key, where, default=False):
        here = f"{where}.{key}"
        value = table.get(key, default)
        if not isinstance(value, bool):
            self.fail(here, "must be true or false")
        return value

    def integer(self, table, key, where, *, default=None):
        here = f"{where}.{key}"
        value = table.get(key, default)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            self.fail(here, "must be a positive whole number")
        return value

    def strings(self, table, key, where, *, required=False, expand=True):
        """A non-empty list of strings, expanded unless expand is false."""
        here = f"{where}.{key}"
        if key not in table:
            if required:
                self.fail(where, f"missing required key {key!r}")
            return None
        value = table[key]
        if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
            self.fail(here, "must be a non-empty list of strings")
        return [self.expand(item, here) if expand else item for item in value]

    def hosts(self, table, key, where):
        """None when absent, else a tuple of machine names."""
        names = self.strings(table, key, where)
        if names is None:
            return None
        for name in names:
            if not NAME.match(name):
                self.fail(f"{where}.{key}", f"{name!r} must be lowercase letters, digits, and hyphens, starting "
                                            "with a letter or digit")
        return tuple(names)

    def resolve(self, text):
        """A path resolved against the repo when it's relative."""
        path = Path(text)
        return path if path.is_absolute() else self.repo / path

    def inside(self, text, where):
        """A repo-relative path with no '..'. Absolute paths and '..' are errors."""
        path = Path(text)
        if path.is_absolute() or ".." in path.parts:
            self.fail(where, f"{text!r} must be relative to the repo and have no '..'")
        return self.repo / path

    def command(self, items, where):
        """A command whose first item is a path (relative ones resolve against the repo), the rest as written."""
        if "/" not in items[0]:
            self.fail(f"{where}[0]", f"{items[0]!r} must be a path (relative to the repo, or absolute), "
                                     "not a bare command name")
        return (str(self.resolve(items[0])), *items[1:])


AGENT_KEYS = ("name", "command", "interval", "keep_alive", "throttle", "log", "cwd", "env")
FIELD_KEYS = ("path", "label", "kind", "help", "default", "min", "max")
JOB_KEYS = ("title", "group", "about", "push_app", "preflight", "config", "logs", "activity", "hidden", "links",
            "after_off", "agents", "sections", "hosts", "secrets", "files", "busy")
PANEL_KEYS = ("title", "group", "about", "command", "log", "links", "hosts")


def _field(r, raw, where):
    t = r.table(raw, where, FIELD_KEYS)
    kind = r.string(t, "kind", where, required=True)
    if kind not in FIELD_KINDS:
        r.fail(f"{where}.kind", f"unknown kind {kind!r}; use {', '.join(FIELD_KINDS)}")
    numeric = kind in ("int", "float")
    default = t.get("default")
    if default is not None:
        ok = {"bool": isinstance(default, bool),
              "int": isinstance(default, int) and not isinstance(default, bool),
              "float": isinstance(default, (int, float)) and not isinstance(default, bool),
              "list": isinstance(default, list)}[kind]
        if not ok:
            r.fail(f"{where}.default", f"must be a {kind} value to match kind {kind!r}")
    limits = {}
    for key in ("min", "max"):
        value = t.get(key)
        if value is not None and (not numeric or isinstance(value, bool) or not isinstance(value, (int, float))):
            r.fail(f"{where}.{key}", "is only for int and float fields, and must be a number")
        limits[key] = value
    if numeric and limits["min"] is None:
        limits["min"] = 0
    if limits["min"] is not None and limits["max"] is not None and limits["min"] > limits["max"]:
        r.fail(f"{where}.min", "is above max")
    return Field(path=r.string(t, "path", where, required=True, expand=False),
                 label=r.string(t, "label", where, required=True), kind=kind,
                 help=r.string(t, "help", where, default=""), default=default, min=limits["min"], max=limits["max"])


def _section(r, raw, where):
    t = r.table(raw, where, ("title", "note", "fields"))
    raw_fields = t.get("fields", [])
    if not isinstance(raw_fields, list):
        r.fail(f"{where}.fields", "must be an array of tables")
    fields = tuple(_field(r, f, f"{where}.fields[{i}]") for i, f in enumerate(raw_fields))
    return Section(title=r.string(t, "title", where, required=True), note=r.string(t, "note", where, default=""),
                   fields=fields)


def _agent(r, raw, where, label_prefix):
    t = r.table(raw, where, AGENT_KEYS)
    name = r.string(t, "name", where, required=True, pattern=NAME)
    command = r.command(r.strings(t, "command", where, required=True), f"{where}.command")
    interval = r.integer(t, "interval", where)
    keep_alive = r.boolean(t, "keep_alive", where)
    if (interval is None) == (not keep_alive):
        r.fail(where, "set exactly one of interval and keep_alive")
    env = t.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        r.fail(f"{where}.env", "must be a table of strings")
    cwd = r.string(t, "cwd", where, default=".")
    return Agent(name=name, label=f"{label_prefix}.{name}", command=command,
                 cwd=r.resolve(cwd),
                 log=r.resolve(r.string(t, "log", where, required=True)),
                 env={k: r.expand(v, f"{where}.env.{k}") for k, v in env.items()},
                 interval=interval, keep_alive=keep_alive, throttle=r.integer(t, "throttle", where))


def _links(r, raw, where):
    if not isinstance(raw, list):
        r.fail(where, "must be an array of {label, url} tables")
    out = []
    for i, link in enumerate(raw):
        here = f"{where}[{i}]"
        t = r.table(link, here, ("label", "url"))
        out.append({"label": r.string(t, "label", here, required=True), "url": r.string(t, "url", here, required=True)})
    return tuple(out)


def _job(r, job_id, raw, label_prefix, python, group):
    where = f"jobs.{job_id}"
    if not NAME.match(job_id):
        r.fail(where, f"job id {job_id!r} must be lowercase letters, digits, and hyphens")
    t = r.table(raw, where, JOB_KEYS)
    raw_agents = t.get("agents")
    if not isinstance(raw_agents, list) or not raw_agents:
        r.fail(f"{where}.agents", "needs at least one [[jobs.<id>.agents]] table")
    agents = tuple(_agent(r, a, f"{where}.agents[{i}]", label_prefix) for i, a in enumerate(raw_agents))
    raw_sections = t.get("sections", [])
    if not isinstance(raw_sections, list):
        r.fail(f"{where}.sections", "must be an array of tables")
    sections = tuple(_section(r, s, f"{where}.sections[{i}]") for i, s in enumerate(raw_sections))
    paths = [f.path for s in sections for f in s.fields]
    for path in paths:
        if paths.count(path) > 1:
            r.fail(f"{where}.sections", f"setting {path!r} is listed twice")
    config = r.string(t, "config", where)
    logs = r.strings(t, "logs", where)
    after_off = t.get("after_off", [])
    if not isinstance(after_off, list):
        r.fail(f"{where}.after_off", "must be a list of commands")
    preflight = r.strings(t, "preflight", where)
    secrets = r.strings(t, "secrets", where) or []
    for name in secrets:
        if not SECRET.match(name):
            r.fail(f"{where}.secrets", f"{name!r} must be letters, digits, dots, underscores, and hyphens, "
                                       "starting with a letter or digit, and may end in * to match a prefix")
    files = r.strings(t, "files", where) or []
    busy = r.strings(t, "busy", where)
    return Job(
        repo=r.repo, id=job_id, title=r.string(t, "title", where, required=True),
        group=r.string(t, "group", where, default=group), about=r.string(t, "about", where, default=""),
        push_app=r.string(t, "push_app", where, pattern=NAME),
        preflight=r.command(preflight, f"{where}.preflight") if preflight else (),
        config=r.inside(config, f"{where}.config") if config else None,
        logs=tuple(r.inside(p, f"{where}.logs") for p in logs) if logs else tuple(a.log for a in agents),
        activity=r.string(t, "activity", where, default="Logged"), hidden=r.boolean(t, "hidden", where),
        links=_links(r, t["links"], f"{where}.links") if "links" in t else (),
        after_off=tuple(r.command(r.strings({"c": c}, "c", f"{where}.after_off[{i}]", required=True),
                                  f"{where}.after_off[{i}]") for i, c in enumerate(after_off)),
        agents=agents, sections=sections, python=python, hosts=r.hosts(t, "hosts", where),
        secrets=tuple(secrets), files=tuple(r.inside(f, f"{where}.files") for f in files),
        busy=r.command(busy, f"{where}.busy") if busy else ())


def _panel(r, panel_id, raw, group):
    where = f"panels.{panel_id}"
    if not NAME.match(panel_id):
        r.fail(where, f"panel id {panel_id!r} must be lowercase letters, digits, and hyphens")
    t = r.table(raw, where, PANEL_KEYS)
    return Panel(repo=r.repo, id=panel_id, title=r.string(t, "title", where, required=True),
                 group=r.string(t, "group", where, default=group), about=r.string(t, "about", where, default=""),
                 command=r.command(r.strings(t, "command", where, required=True), f"{where}.command"),
                 log=r.resolve(r.string(t, "log", where, required=True)),
                 links=_links(r, t["links"], f"{where}.links") if "links" in t else (),
                 hosts=r.hosts(t, "hosts", where))


def _tables(r, data, key):
    """The (id, table) pairs under a top-level key such as `jobs`."""
    value = data.get(key, {})
    if not isinstance(value, dict):
        r.fail(key, "must be a table")
    return value.items()


def load(repo):
    """The repo's jobs.toml, validated. Raises ManifestError (its message starts with the file) on any problem."""
    repo = Path(repo).resolve()
    path = repo / FILE
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ManifestError(path, "no jobs.toml here") from None
    except (OSError, UnicodeDecodeError) as err:
        raise ManifestError(path, f"can't read it ({err})") from None
    except tomllib.TOMLDecodeError as err:
        raise ManifestError(path, f"isn't valid TOML ({err})") from None
    r = _Reader(path, repo)
    r.table(data, "", ("repo", "jobs", "panels"))
    head = r.table(data.get("repo", {}), "repo", ("label_prefix", "python", "group", "setup"))
    label_prefix = r.string(head, "label_prefix", "repo", required=True)
    group = r.string(head, "group", "repo", default=repo.name)  # the heading its jobs and panels sit under
    python = r.resolve(r.string(head, "python", "repo", default=DEFAULT_PYTHON))  # {python} isn't defined yet here
    r.values["python"] = str(python)
    setup = r.strings(head, "setup", "repo", expand=False)  # remote shell lines, so {repo} would be the wrong path
    jobs = {job_id: _job(r, job_id, raw, label_prefix, python, group) for job_id, raw in _tables(r, data, "jobs")}
    panels = {pid: _panel(r, pid, raw, group) for pid, raw in _tables(r, data, "panels")}
    seen = {}
    for job in jobs.values():
        for agent in job.agents:
            if agent.label in seen:
                r.fail(f"jobs.{job.id}.agents", f"label {agent.label} is already used by jobs.{seen[agent.label]}")
            seen[agent.label] = job.id
    return Manifest(repo=repo, path=path, label_prefix=label_prefix, group=group, python=python, jobs=jobs,
                    panels=panels, setup=tuple(setup) if setup else None)


def job(repo, job_id):
    """One job from the repo's manifest."""
    m = load(repo)
    try:
        return m.jobs[job_id]
    except KeyError:
        raise ManifestError(m.path, f"no job named {job_id!r}; the jobs are: {', '.join(m.jobs) or 'none'}") from None


def find_repo(start=None):
    """The nearest folder at or above `start` (the working directory) that has a jobs.toml."""
    here = Path(start or os.getcwd()).resolve()
    for folder in (here, *here.parents):
        if (folder / FILE).is_file():
            return folder
    raise ManifestError(here / FILE, "no jobs.toml in this folder or any above it; run from a repo that has one, "
                                     "or pass --repo")


def is_worktree(repo):
    """True for a linked git worktree, whose .git is a file."""
    return (Path(repo) / ".git").is_file()


def discover(scan=(), repos=()):
    """Every manifest under the scan folders (`<dir>/*/jobs.toml`, by folder name, skipping linked worktrees), then
    each named repo. Each is a Manifest or the ManifestError that stopped it, so one bad file hides no other."""
    folders = []
    for directory in scan:
        directory = Path(directory)
        if directory.is_dir():
            folders += [p for p in sorted(directory.iterdir(), key=lambda p: p.name)
                        if (p / FILE).is_file() and not is_worktree(p)]
    folders += [Path(r) for r in repos]
    found, seen = [], set()
    for folder in folders:
        folder = folder.resolve()
        if folder in seen:
            continue
        seen.add(folder)
        try:
            found.append(load(folder))
        except ManifestError as err:
            found.append(err)
    return found
