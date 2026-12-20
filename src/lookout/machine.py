"""This machine's platform and lookout's per-machine config folder.

The folder is always `~/.config/lookout`, on macOS too, because launchd and systemd jobs don't see the shell's
environment: honoring `XDG_CONFIG_HOME` would let the CLI and a running job disagree about where secrets live.
Every platform branch in lookout goes through `is_mac`, so tests can pin one value.

Standard library only, and Python 3.9 compatible.
"""

import sys
from pathlib import Path

PLATFORM = sys.platform  # tests patch this


def is_mac():
    return PLATFORM == "darwin"


def config_dir():  # tests patch this
    return Path.home() / ".config" / "lookout"


def display(path):
    """The path for a message: `~/rest` when it's under the home folder, else as it is."""
    path = Path(path)
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)
