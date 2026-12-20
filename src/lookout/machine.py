"""This machine's platform, name, and lookout's per-machine config.

The config folder is always `~/.config/lookout`, on macOS too, because launchd and systemd jobs don't see the shell's
environment: honoring `XDG_CONFIG_HOME` would let the CLI and a running job disagree about where secrets and the
machine's name live. Every platform branch in lookout goes through `is_mac`, so tests can pin one value.

`config.toml` in that folder holds this machine's `name` (what a jobs.toml `hosts` list matches), `known_hosts` (other
machines' names that a `hosts` list may use, which a deploy records on its target), the `[serve]` host names the Jobs
page answers to, and a `[hosts.<name>]` table for each machine `lookout deploy` reaches. A machine with no `name` is
"mac" on macOS and unnamed on Linux.

Standard library only, and Python 3.9 compatible.
"""

import os
import re
import sys
import tempfile
from collections import namedtuple
from pathlib import Path

from lookout import manifest

PLATFORM = sys.platform  # tests patch this
FILE = "config.toml"
USER = re.compile(r"^[a-z_][a-z0-9_-]*$")
ADDRESS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")  # hostnames and IPv4; no ":" so rsync can't misread it
FOLDER = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*$")  # workspace parts and repo folder names; no leading "-"
DEFAULT_KEY = "~/.config/lookout/deploy_ed25519"
DEFAULT_WORKSPACE = "workspace"
TOP_KEYS = ("name", "known_hosts", "serve", "hosts")
SERVE_KEYS = ("allowed_hosts",)
TARGET_KEYS = ("address", "user", "key", "port", "workspace")

Target = namedtuple("Target", "name address user key port workspace")
Config = namedtuple("Config", "name allowed_hosts targets known")


class ConfigError(Exception):
    """A problem with config.toml. The message starts with the file's path; `path` holds it."""

    def __init__(self, path, message):
        self.path = Path(path)
        super().__init__(f"{path}: {message}")


def is_mac():
    return PLATFORM == "darwin"


def config_dir():  # tests patch this
    return Path.home() / ".config" / "lookout"


def config_path():
    return config_dir() / FILE


def display(path):
    """The path for a message: `~/rest` when it's under the home folder, else as it is."""
    path = Path(path)
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def _table(path, value, where, allowed):
    if not isinstance(value, dict):
        raise ConfigError(path, f"{where}: must be a table" if where else "must be a table")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ConfigError(path, f"{where + '.' if where else ''}{unknown[0]}: unknown key {unknown[0]!r}; known "
                                f"keys: {', '.join(allowed)}")
    return value


def _text(path, table, key, where, pattern=None, hint="", required=False):
    here = f"{where}.{key}" if where else key
    if key not in table:
        if required:
            raise ConfigError(path, f"{where}: missing required key {key!r}")
        return None
    value = table[key]
    if not isinstance(value, str) or not value:
        raise ConfigError(path, f"{here}: must be a non-empty string")
    if pattern is not None and not pattern.match(value):
        raise ConfigError(path, f"{here}: {value!r} must be {hint}")
    return value


def _workspace(path, text, here):
    """The workspace as a path relative to the remote home, or an absolute one. A leading `~/` is dropped."""
    shown = text
    if text.startswith("~/"):
        text = text[2:]
    parts = [p for p in text.split("/") if p]
    if not parts or any(p in (".", "..") or not FOLDER.match(p) for p in parts):
        raise ConfigError(path, f"{here}: {shown!r} must be folder names made of letters, digits, dots, "
                                "underscores, and hyphens, with no '..'")
    return ("/" if text.startswith("/") else "") + "/".join(parts)


def _target(path, name, raw):
    where = f"hosts.{name}"
    if not manifest.NAME.match(name):
        raise ConfigError(path, f"{where}: host name {name!r} must be lowercase letters, digits, and hyphens")
    t = _table(path, raw, where, TARGET_KEYS)
    address = _text(path, t, "address", where, ADDRESS, "a host name or IPv4 address", required=True)
    user = _text(path, t, "user", where, USER, "a lowercase login name", required=True)
    key = _text(path, t, "key", where) or DEFAULT_KEY
    port = t.get("port", 22)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(path, f"{where}.port: must be a whole number from 1 to 65535")
    workspace = _text(path, t, "workspace", where) or DEFAULT_WORKSPACE
    return Target(name=name, address=address, user=user, key=Path(os.path.expanduser(key)), port=port,
                  workspace=_workspace(path, workspace, f"{where}.workspace"))


def load():
    """This machine's config. Config(None, (), {}) when there's no file; raises ConfigError on any problem."""
    path = config_path()
    try:
        data = manifest.tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config(None, (), {}, ())
    except (OSError, UnicodeDecodeError) as err:
        raise ConfigError(path, f"can't read it ({err})") from None
    except manifest.tomllib.TOMLDecodeError as err:
        raise ConfigError(path, f"isn't valid TOML ({err})") from None
    _table(path, data, "", TOP_KEYS)
    name = _text(path, data, "name", "", manifest.NAME, "lowercase letters, digits, and hyphens")
    known = data.get("known_hosts", [])
    if not isinstance(known, list) or not all(isinstance(n, str) and manifest.NAME.match(n) for n in known):
        raise ConfigError(path, "known_hosts: must be a list of machine names (lowercase letters, digits, hyphens)")
    allowed = []
    if "serve" in data:
        serve = _table(path, data["serve"], "serve", SERVE_KEYS)
        raw = serve.get("allowed_hosts", [])
        if not isinstance(raw, list) or not all(isinstance(h, str) and h and not re.search(r"[/\s]", h) for h in raw):
            raise ConfigError(path, "serve.allowed_hosts: must be a list of host names with no '/' or spaces")
        allowed = raw
    hosts = data.get("hosts", {})
    if not isinstance(hosts, dict):
        raise ConfigError(path, "hosts: must be a table")
    targets = {n: _target(path, n, raw) for n, raw in hosts.items()}
    return Config(name, tuple(allowed), targets, tuple(known))


def default_name():
    return "mac" if is_mac() else None


def name():
    """This machine's name for `hosts` lists: the config's, else "mac" on macOS, else None."""
    return load().name or default_name()


def runs_on(hosts, host):
    """Whether a job or panel with this `hosts` list (None means every machine) runs on the machine named host."""
    return hosts is None or (host is not None and host in hosts)


def runs_here(hosts):
    return runs_on(hosts, name())


def allowed_hosts():
    return load().allowed_hosts


def targets():
    return load().targets


def target(host):
    found = targets().get(host)
    if found is None:
        known = ", ".join(sorted(targets())) or "none"
        raise ConfigError(config_path(), f"no host named {host!r}; the hosts in it are: {known}")
    return found


def known_hosts():
    """Every name a `hosts` list may use here: this machine's own, each deploy target's, and `known_hosts`."""
    names = set(targets()) | set(load().known)
    if name() is not None:
        names.add(name())
    return names


def _write(path, text):
    """Replace config.toml atomically, then check it still loads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(str(path.parent), 0o700)
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(temp, str(path))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    load()


def _read(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def ensure_name(host):
    """Name this machine `host` in config.toml, for the remote end of a deploy. A different name already there is
    an error."""
    path = config_path()
    current = load()
    if current.name == host:
        return
    if current.name is not None:
        raise ConfigError(path, f"this machine is named {current.name}, not {host}")
    # a top-level key before any table is always valid TOML
    _write(path, f'name = "{host}"\n' + _read(path))


def ensure_peer(peer):
    """Record in `known_hosts` that a machine named `peer` exists (the one that deployed here), so a jobs.toml
    `hosts` list naming it isn't flagged by `lookout check`. Does nothing when it's already known."""
    if peer is None or peer in known_hosts():
        return
    path = config_path()
    old = _read(path)
    if not re.search(r"^known_hosts\s*=", old, re.M):
        _write(path, f'known_hosts = ["{peer}"]\n' + old)
        return
    line = re.compile(r"^known_hosts\s*=\s*\[[^\]\n]*\][ \t]*$", re.M)
    if not line.search(old):
        raise ConfigError(path, f'known_hosts: add "{peer}" to it by hand')
    names = ", ".join(f'"{n}"' for n in (*load().known, peer))
    _write(path, line.sub(lambda _: f"known_hosts = [{names}]", old, count=1))
