"""Fixtures shared by the tests: a repo folder whose name has a space and an ampersand, with a jobs.toml that
exercises two jobs, a two-agent job, settings, and a panel."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lookout import keychain, machine, systemd

REPO_NAME = "my repo & co"

FIXTURE = """\
# A manifest for the tests.
[repo]
label_prefix = "test.lookout"

[jobs.watch]
title = "Watch"
about = "Polls {{twice}} a day."
push_app = "demo"
preflight = ["{python}", "-I", "scripts/watch.py", "preflight"]
config = "data/watch/config.json"
logs = ["tmp/watch/poll.log"]
activity = "New mail"

[[jobs.watch.agents]]
name = "helper"
command = ["tmp/helper/bin/serve", "--port", "8101"]
keep_alive = true
throttle = 60
log = "tmp/helper/serve.log"
env = { HOME_DIR = "{home}", DATA = "{repo}/tmp/helper/data", PATH = "/usr/bin:/bin" }

[[jobs.watch.agents]]
name = "poll"
command = ["{python}", "-I", "scripts/watch.py", "poll"]
interval = 120
log = "tmp/watch/poll.log"

[[jobs.watch.sections]]
title = "What counts"

[[jobs.watch.sections.fields]]
path = "threshold"
label = "Threshold"
kind = "float"
help = "0 to 1"
default = 0.5
max = 1

[[jobs.watch.sections.fields]]
path = "lookback_days"
label = "Look back (days)"
kind = "int"
default = 3

[[jobs.watch.sections.fields]]
path = "notify.enabled"
label = "Push"
kind = "bool"
default = true

[[jobs.watch.sections.fields]]
path = "contacts"
label = "Contacts"
kind = "list"
default = []

[jobs.solo]
title = "Solo"
links = [{ label = "Open", url = "http://localhost:1355" }]
after_off = [["/opt/tool/bin/node", "{repo}/node_modules/.bin/portless", "proxy", "stop"]]

[[jobs.solo.agents]]
name = "solo"
command = ["/opt/tool/bin/bun", "run", "dev"]
cwd = "tmp/app"
keep_alive = true
log = "tmp/solo.log"

[panels.rooms]
title = "Rooms"
about = "Lights by room."
command = ["bin/rooms", "panel"]
log = "tmp/rooms/switch.log"
links = [{ label = "Open", url = "http://localhost:9000/" }]
"""


def pin(case, platform, config_dir):
    """Make the test run as `platform` ("darwin" or "linux") with lookout's config folder at config_dir, so nothing
    reads the real ~/.config/lookout. Returns config_dir."""
    for patcher in (mock.patch.object(machine, "PLATFORM", platform),
                    mock.patch.object(machine, "config_dir", return_value=config_dir)):
        patcher.start()
        case.addCleanup(patcher.stop)
    keychain.secret.cache_clear()
    case.addCleanup(keychain.secret.cache_clear)
    return config_dir


class RepoCase(unittest.TestCase):
    """A temp repo with the fixture manifest, a stand-in venv python, and its own LaunchAgents and systemd user unit
    folders. It runs as macOS; a test that wants Linux calls pin again."""

    manifest_text = FIXTURE

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.repo = self.dir / REPO_NAME
        self.repo.mkdir()
        (self.repo / "jobs.toml").write_text(self.manifest_text)
        (self.repo / ".venv/bin").mkdir(parents=True)
        (self.repo / ".venv/bin/python").write_text("")
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/watch.py").write_text("")
        self.launch_agents = self.dir / "LaunchAgents"
        self.units = self.dir / "systemd-user"
        patcher = mock.patch.object(systemd, "UNITS", self.units)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config_dir = pin(self, "darwin", self.dir / "config")


def completed(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)
