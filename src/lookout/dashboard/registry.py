"""What the Jobs page shows: every manifest's jobs with their launchd or systemd state, log tails, and settings, and
the checks behind switching a job on or off and saving its settings. It also finds the panels of every manifest. Each
row carries its `group`, the heading the page lists it under.

A job is addressed on the page as `<repo folder>/<job id>`, so two repos can both have a job called `poll`. Settings
are the fields a job's jobs.toml lists, each a dotted path into the job's JSON config. Saving checks every value
against its field's type and its `min` and `max` before writing anything, and rewrites the file atomically with
every other key kept. Standard library only, and Python 3.9 compatible.
"""

import json
import math
import time
from collections import namedtuple

from lookout import agents, jsonfile, machine, manifest
from lookout.agents import JobError

# Where the page finds manifests: the folders whose children are scanned, and the repos named outright.
Sources = namedtuple("Sources", "scan repos")

KIND_NAMES = {"bool": "yes or no", "int": "a whole number", "float": "a number", "list": "a list"}


def get_path(data, dotted):
    for key in dotted.split("."):
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def set_path(data, dotted, value):
    keys = dotted.split(".")
    for key in keys[:-1]:
        data = data.setdefault(key, {})
    data[keys[-1]] = value


def read_config(job):
    """The job's config, or None when it has none or the file is missing. Raises JobError when it isn't valid JSON."""
    if job.config is None:
        return None
    try:
        return json.loads(job.config.read_text())
    except FileNotFoundError:
        return None
    except ValueError as err:
        raise JobError(f"{job.rel(job.config)} isn't valid JSON ({err})") from None


def field_value(cfg, field):
    value = get_path(cfg, field.path)
    return field.default if value is None else value


def job_id(job):
    return f"{job.repo.name}/{job.id}"


def panel_id(panel):
    return f"{panel.repo.name}/{panel.id}"


def status(job, runner=None):
    states = agents.statuses(job, runner)
    logs = [job.rel(path) for path in job.logs]
    if len(logs) == 1:
        log_tail = agents.tail(job.logs[0])
    else:  # each log under its own heading, sharing the room
        log_tail = []
        for name, path in zip(logs, job.logs):
            log_tail += [f"== {name} =="] + (agents.tail(path, agents.LOG_LINES // len(logs)) or ["(empty)"])
    mtimes = [p.stat().st_mtime for p in job.logs if p.exists()]
    try:
        cfg, config_error = read_config(job), None
    except JobError as err:  # one hand-edit in progress shouldn't take the whole page down
        cfg, config_error = None, str(err)
    sections = [{"title": s.title, "note": s.note,
                 "fields": [{"path": f.path, "label": f.label, "kind": f.kind, "help": f.help, "default": f.default,
                             "min": f.min, "max": f.max,
                             "value": field_value(cfg, f) if cfg is not None else None} for f in s.fields]}
                for s in job.sections]
    config = job.rel(job.config) if job.config else None
    return {"id": job_id(job), "repo": job.repo.name, "group": job.group, "title": job.title, "about": job.about,
            "links": list(job.links), "install": agents.install_hint(job),
            "on": agents.is_on(states), "installed": all(s["installed"] for s in states), "agents": states,
            "log": ", ".join(logs), "log_tail": log_tail, "log_updated": max(mtimes) if mtimes else None,
            "activity": job.activity, "config": config,
            "config_missing": config is not None and cfg is None and not config_error,
            "config_error": config_error, "sections": sections}


def broken_status(error):
    """The one row a manifest that won't load gets, so it can't hide the jobs beside it."""
    repo = error.path.parent.name
    return {"id": f"{repo}/{manifest.FILE}", "repo": repo, "group": repo, "title": f"{repo}/{manifest.FILE}",
            "about": "This manifest can't be loaded, so none of its jobs are shown.", "links": [],
            "install": f"fix {error.path}", "on": False, "installed": False, "agents": [], "log": manifest.FILE,
            "log_tail": str(error).splitlines(), "log_updated": None, "activity": "Logged", "config": None,
            "config_missing": False, "config_error": None, "sections": []}


def config_status(error):
    """The row shown first when this machine's config.toml can't be read, since jobs can't be filtered by host."""
    row = broken_status(manifest.ManifestError(machine.config_path(), ""))
    row.update(id=f"lookout/{machine.FILE}", repo="lookout", group="lookout", title=machine.display(machine.config_path()),
               about="This machine's lookout config can't be read, so jobs aren't filtered by host.",
               install=f"fix {machine.display(machine.config_path())}", log=machine.FILE,
               log_tail=str(error).splitlines())
    return row


def _here():
    """(this machine's name, the ConfigError that stopped it from being read, or None)."""
    try:
        return machine.name(), None
    except machine.ConfigError as err:
        return machine.default_name(), err


def visible(job, here):
    """A job shows when it runs on this machine, or when it's still installed here after moving elsewhere, so it can
    be switched off. Switching it on is refused."""
    return machine.runs_on(job.hosts, here) or any(agents.installed(a) for a in job.agents)


def manifests(sources):
    """Each Manifest under the sources, or the ManifestError that stopped one."""
    return manifest.discover(sources.scan, sources.repos)


def all_status(sources, runner=None):
    """Every job on the page: each loadable manifest's jobs that aren't hidden, and one error row for each that
    isn't loadable, minus the jobs that run only on other machines. A config.toml that can't be read adds a row first."""
    here, config_error = _here()
    rows = [config_status(config_error)] if config_error else []
    for found in manifests(sources):
        if isinstance(found, manifest.ManifestError):
            rows.append(broken_status(found))
        else:
            rows += [status(job, runner) for job in found.jobs.values() if not job.hidden and visible(job, here)]
    return rows


def find(sources, qualified_id):
    """The Job addressed as `<repo folder>/<job id>`. Raises JobError when there isn't one. A hidden job can't be
    addressed, so the page's API can't switch off the page itself. A job that runs only on other machines can't be
    either, unless it's still installed here."""
    here, _ = _here()
    for found in manifests(sources):
        if not isinstance(found, manifest.ManifestError):
            for job in found.jobs.values():
                if job_id(job) == qualified_id and not job.hidden and visible(job, here):
                    return job
    raise JobError(f"no job named {qualified_id!r}")


def all_panels(sources):
    """Every panel of every manifest that loads that runs on this machine, in the order they're found."""
    here, _ = _here()
    return [p for found in manifests(sources) if not isinstance(found, manifest.ManifestError)
            for p in found.panels.values() if machine.runs_on(p.hosts, here)]


def find_panel(sources, qualified_id):
    """The Panel addressed as `<repo folder>/<panel id>`. Raises JobError when there isn't one."""
    for p in all_panels(sources):
        if panel_id(p) == qualified_id:
            return p
    raise JobError(f"no panel named {qualified_id!r}")


def set_on(sources, qualified_id, on, runner=None, sleep=time.sleep):
    """Turn a job's agents on or off and return its status."""
    job = find(sources, qualified_id)
    agents.set_on(job, on, runner, sleep)
    return status(job, runner)


def coerce(field, raw):
    """A form value as the field's type. Raises JobError naming the field."""
    kind, label = field.kind, field.label
    try:
        if kind == "bool":
            if isinstance(raw, bool):
                return raw
            raise ValueError
        if kind in ("int", "float"):
            if isinstance(raw, bool):
                raise ValueError
            value = float(str(raw).replace(",", "").strip())
            if not math.isfinite(value) or (kind == "int" and value != int(value)):
                raise ValueError
            return int(value) if kind == "int" else value
        if kind == "list":
            items = raw if isinstance(raw, list) else str(raw).splitlines()
            return [str(item).strip() for item in items if str(item).strip()]
    except (ValueError, TypeError, OverflowError):
        raise JobError(f"{label}: {raw!r} isn't {KIND_NAMES.get(kind, kind)}") from None
    raise JobError(f"{label}: unknown field type {kind}")


def check_range(field, value):
    """Raises JobError when a number is outside the field's min and max."""
    low, high = field.min, field.max
    if low is not None and high is not None and not low <= value <= high:
        raise JobError(f"{field.label} must be between {low:g} and {high:g}")
    elif low is not None and value < low:
        raise JobError(f"{field.label} can't be negative" if low == 0 else f"{field.label} must be at least {low:g}")
    elif high is not None and value > high:
        raise JobError(f"{field.label} can't be more than {high:g}")


def save_settings(sources, qualified_id, values, runner=None):
    """Write the given {dotted path: value} into the job's config, leaving every other key as it is on disk now. The
    page sends only the fields that were edited, so a change made elsewhere since the page loaded isn't undone. All
    values are checked before anything is written."""
    job = find(sources, qualified_id)
    if job.config is None:
        raise JobError(f"{job.title} has no settings")
    fields = {f.path: f for s in job.sections for f in s.fields}
    unknown = [p for p in values if p not in fields]
    if unknown:
        raise JobError(f"not a setting of {job.title}: {', '.join(unknown)}")
    coerced = {path: coerce(fields[path], raw) for path, raw in values.items()}
    for path, value in coerced.items():
        if fields[path].kind in ("int", "float"):
            check_range(fields[path], value)
    cfg = read_config(job)
    if cfg is None:
        raise JobError(f"{job.rel(job.config)} is missing; set the job up first")
    for dotted, value in coerced.items():
        set_path(cfg, dotted, value)
    jsonfile.save(job.config, cfg, sort_keys=False, ensure_ascii=False)
    return status(job, runner)
