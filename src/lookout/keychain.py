"""Secrets by name: generic passwords in the macOS login Keychain under the macOS user's account name, or on Linux
one file per name in `~/.config/lookout/secrets` (folder 0700, files 0600).

A value is never printed or logged, and never put in an exception message. `exists` checks for a secret without
reading it. The file backend reads a file only when it's owned by the user and no group or other bit is set, the
way ssh treats keys.
"""

import functools
import getpass
import os
import re
import stat
import subprocess
import tempfile

from lookout import machine

SECURITY = "/usr/bin/security"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class SecretError(Exception):
    pass


def secrets_dir():
    return machine.config_dir() / "secrets"


def where():
    """Where secrets are kept on this machine, for messages."""
    return "the Keychain" if machine.is_mac() else machine.display(secrets_dir())


def store_hint(service):
    """The command that stores a secret. On macOS, with -w last, `security` prompts, so the value stays out of shell
    history; on Linux, `lookout secret set` prompts."""
    if machine.is_mac():
        return f'security add-generic-password -U -a "$USER" -s {service} -w'
    return f".venv/bin/lookout secret set {service}"


def _checked(service):
    if not NAME.match(service):
        raise SecretError(f"{service!r} isn't a secret name: use letters, digits, dots, underscores, and hyphens")
    return secrets_dir() / service


def _check_private(path, info):
    """Raises SecretError unless the file is owned by the user and no group or other bit is set."""
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SecretError(f"{machine.display(path)} must be private to you; "
                          f"fix it with: chmod 600 {machine.display(path)}")


@functools.lru_cache(maxsize=None)
def secret(service):
    """The secret named service. Raises SecretError when it's missing or, on Linux, when its file isn't private."""
    if machine.is_mac():
        account = getpass.getuser()
        result = subprocess.run([SECURITY, "find-generic-password", "-a", account, "-s", service, "-w"],
                                capture_output=True, text=True)
        if result.returncode != 0 or not result.stdout.strip():
            raise SecretError(f"no Keychain password for service {service} and account {account}; "
                              f"store it with: {store_hint(service)}")
        return result.stdout.strip()
    path = _checked(service)
    missing = SecretError(f"no secret {service} in {where()}; store it with: {store_hint(service)}")
    try:
        with path.open() as f:
            _check_private(path, os.fstat(f.fileno()))
            value = f.read().strip()
    except OSError:
        raise missing from None
    if not value:
        raise missing
    return value


def exists(service):
    """Whether the secret is stored. The value isn't read, so nothing is returned or printed. On Linux a file that
    isn't private to the user raises SecretError, the same as reading it would."""
    if machine.is_mac():
        result = subprocess.run([SECURITY, "find-generic-password", "-a", getpass.getuser(), "-s", service],
                                capture_output=True, text=True)
        return result.returncode == 0
    path = _checked(service)
    try:
        info = os.stat(str(path))
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    _check_private(path, info)
    return True


def store(service, value):
    """Write the secret on Linux: atomically, into a 0700 folder, as a 0600 file."""
    if machine.is_mac():
        raise SecretError(f"on macOS, store it in the Keychain: {store_hint(service)}")
    path = _checked(service)
    if not value.strip():
        raise SecretError(f"the value for {service} is empty")
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(str(folder), 0o700)
    fd, temp = tempfile.mkstemp(dir=str(folder), prefix=".tmp-")  # created 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, str(path))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    secret.cache_clear()


def parse_dump(text, account, prefix=""):
    """The service names of the generic passwords for `account` in `security dump-keychain` output, sorted. Each item
    starts at a `keychain:` line. A name `security` prints as hex has no quoted form here, so it's left out."""
    found = set()
    for block in re.split(r"^keychain: ", text, flags=re.M):
        acct = re.search(r'^\s+"acct"<blob>="(.*)"$', block, re.M)
        svce = re.search(r'^\s+"svce"<blob>="(.*)"$', block, re.M)
        if (re.search(r'^class: "genp"$', block, re.M) and acct and svce and acct.group(1) == account
                and svce.group(1).startswith(prefix)):
            found.add(svce.group(1))
    return sorted(found)


def names(prefix=""):
    """The stored secret names that start with prefix, sorted."""
    if machine.is_mac():
        result = subprocess.run([SECURITY, "dump-keychain"], capture_output=True)  # attributes only, no -d
        if result.returncode != 0 and not result.stdout:
            raise SecretError("couldn't list the Keychain's items with `security dump-keychain`")
        return parse_dump(result.stdout.decode(errors="replace"), getpass.getuser(), prefix)
    try:
        found = os.listdir(str(secrets_dir()))
    except OSError:
        return []
    return sorted(n for n in found if NAME.match(n) and n.startswith(prefix))
