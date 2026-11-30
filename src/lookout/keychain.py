"""Read generic passwords from the macOS login Keychain, under the macOS user's account name.

A value is never printed or logged. `exists` checks for an item without reading it.
"""

import functools
import getpass
import subprocess

SECURITY = "/usr/bin/security"


class SecretError(Exception):
    pass


def store_hint(service):
    """The command that stores a password. With -w last, `security` prompts, so the value stays out of shell history."""
    return f'security add-generic-password -U -a "$USER" -s {service} -w'


@functools.lru_cache(maxsize=None)
def secret(service):
    """The generic password for service under the macOS user's account. Raises SecretError when it's missing."""
    account = getpass.getuser()
    result = subprocess.run([SECURITY, "find-generic-password", "-a", account, "-s", service, "-w"],
                            capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        raise SecretError(f"no Keychain password for service {service} and account {account}; "
                          f"store it with: {store_hint(service)}")
    return result.stdout.strip()


def exists(service):
    """Whether the item is in the Keychain. The value isn't read, so nothing is returned or printed."""
    result = subprocess.run([SECURITY, "find-generic-password", "-a", getpass.getuser(), "-s", service],
                            capture_output=True, text=True)
    return result.returncode == 0
