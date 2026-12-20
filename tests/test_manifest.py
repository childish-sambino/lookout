"""Tests for lookout.manifest."""

import os
import tempfile
import unittest
from pathlib import Path

from lookout import manifest
from support import FIXTURE, REPO_NAME, RepoCase


class LoadTest(RepoCase):
    def test_a_full_manifest_expands_placeholders_and_resolves_paths_in_a_repo_with_a_space_and_an_ampersand(self):
        m = manifest.load(self.repo)
        python = self.repo / ".venv/bin/python"
        self.assertEqual((m.repo, m.path, m.label_prefix, m.python), (self.repo, self.repo / "jobs.toml",
                                                                       "test.lookout", python))
        self.assertEqual(list(m.jobs), ["watch", "solo"])

        watch = m.jobs["watch"]
        self.assertEqual((watch.title, watch.about, watch.push_app, watch.activity, watch.hidden),
                         ("Watch", "Polls {twice} a day.", "demo", "New mail", False))
        self.assertEqual(watch.preflight, (str(python), "-I", "scripts/watch.py", "preflight"))
        self.assertEqual(watch.config, self.repo / "data/watch/config.json")
        self.assertEqual(watch.logs, (self.repo / "tmp/watch/poll.log",))
        helper, poll = watch.agents
        self.assertEqual((helper.name, helper.label), ("helper", "test.lookout.helper"))
        self.assertEqual(helper.command, (str(self.repo / "tmp/helper/bin/serve"), "--port", "8101"))
        self.assertEqual((helper.keep_alive, helper.interval, helper.throttle), (True, None, 60))
        self.assertEqual(helper.env, {"HOME_DIR": str(Path.home()), "DATA": f"{self.repo}/tmp/helper/data",
                                      "PATH": "/usr/bin:/bin"})
        self.assertEqual(poll.command, (str(python), "-I", "scripts/watch.py", "poll"))
        self.assertEqual((poll.interval, poll.keep_alive, poll.cwd, poll.log),
                         (120, False, self.repo, self.repo / "tmp/watch/poll.log"))
        self.assertEqual(watch.agent("poll"), poll)
        with self.assertRaisesRegex(manifest.ManifestError, "no agent named 'nope'"):
            watch.agent("nope")
        self.assertEqual(watch.rel(poll.log), "tmp/watch/poll.log")
        self.assertEqual(watch.rel(Path("/elsewhere/x.log")), "/elsewhere/x.log")

        threshold, lookback, enabled, contacts = watch.sections[0].fields
        self.assertEqual((threshold.kind, threshold.default, threshold.min, threshold.max), ("float", 0.5, 0, 1))
        self.assertEqual((lookback.kind, lookback.default, lookback.min, lookback.max), ("int", 3, 0, None))
        self.assertEqual((enabled.min, contacts.default), (None, []))

        solo = m.jobs["solo"]
        self.assertEqual(solo.logs, (self.repo / "tmp/solo.log",))  # every agent's log by default
        self.assertEqual(solo.agents[0].cwd, self.repo / "tmp/app")
        self.assertEqual(solo.links, ({"label": "Open", "url": "http://localhost:1355"},))
        self.assertEqual(solo.after_off, (("/opt/tool/bin/node", f"{self.repo}/node_modules/.bin/portless", "proxy",
                                           "stop"),))
        rooms = m.panels["rooms"]
        self.assertEqual((rooms.title, rooms.about), ("Rooms", "Lights by room."))
        self.assertEqual(rooms.command, (str(self.repo / "bin/rooms"), "panel"))
        self.assertEqual(rooms.log, self.repo / "tmp/rooms/switch.log")
        self.assertEqual(rooms.rel(rooms.log), "tmp/rooms/switch.log")
        self.assertEqual(rooms.links, ({"label": "Open", "url": "http://localhost:9000/"},))
        self.assertEqual(manifest.job(self.repo, "solo"), solo)

    def test_a_group_comes_from_the_job_or_panel_then_the_repo_then_the_folder_name(self):
        m = manifest.load(self.repo)
        self.assertEqual((m.group, m.jobs["watch"].group, m.jobs["solo"].group, m.panels["rooms"].group),
                         (REPO_NAME,) * 4)

        text = FIXTURE.replace('label_prefix = "test.lookout"', 'label_prefix = "test.lookout"\ngroup = "Home"')
        text = text.replace('[jobs.solo]\ntitle = "Solo"', '[jobs.solo]\ntitle = "Solo"\ngroup = "Dev server"')
        (self.repo / "jobs.toml").write_text(text)
        m = manifest.load(self.repo)
        self.assertEqual((m.group, m.jobs["watch"].group, m.jobs["solo"].group, m.panels["rooms"].group),
                         ("Home", "Home", "Dev server", "Home"))

        (self.repo / "jobs.toml").write_text(text.replace('[panels.rooms]', '[panels.rooms]\ngroup = "Lights"'))
        self.assertEqual(manifest.load(self.repo).panels["rooms"].group, "Lights")

    def test_hosts_secrets_files_and_setup_load_and_a_job_without_them_runs_everywhere(self):
        text = FIXTURE.replace('[jobs.solo]\ntitle = "Solo"',
                               '[jobs.solo]\ntitle = "Solo"\nhosts = ["mac", "server"]\n'
                               'secrets = ["gmail-app-password", "duolingo-token-*"]\n'
                               'files = ["data/state.json", "data/kids"]')
        text = text.replace('[panels.rooms]\n', '[panels.rooms]\nhosts = ["mac"]\n')
        text = text.replace('label_prefix = "test.lookout"',
                            'label_prefix = "test.lookout"\nsetup = ["cd {x}", "uv pip install -e ../lookout"]')
        (self.repo / "jobs.toml").write_text(text)
        m = manifest.load(self.repo)
        watch, solo = m.jobs["watch"], m.jobs["solo"]
        self.assertEqual((watch.hosts, watch.secrets, watch.files), (None, (), ()))
        self.assertEqual((solo.hosts, solo.secrets), (("mac", "server"), ("gmail-app-password", "duolingo-token-*")))
        self.assertEqual(solo.files, (self.repo / "data/state.json", self.repo / "data/kids"))
        self.assertEqual(m.panels["rooms"].hosts, ("mac",))
        self.assertEqual(m.setup, ("cd {x}", "uv pip install -e ../lookout"))  # shell lines for the target, as written

    def test_a_manifest_without_a_setup_has_none(self):
        self.assertIsNone(manifest.load(self.repo).setup)

    def test_a_missing_job_or_manifest_is_a_manifest_error_naming_the_file(self):
        with self.assertRaisesRegex(manifest.ManifestError, "no job named 'nope'; the jobs are: watch, solo"):
            manifest.job(self.repo, "nope")
        with self.assertRaises(manifest.ManifestError) as caught:
            manifest.load(self.dir)
        self.assertTrue(str(caught.exception).startswith(str(self.dir / "jobs.toml")))


def doc(repo='[repo]\nlabel_prefix = "t"\n', job="", agent='command = ["{python}", "x.py"]\ninterval = 60', tail=""):
    return f'{repo}\n[jobs.a]\ntitle = "A"\n{job}\n[[jobs.a.agents]]\nname = "x"\n{agent}\nlog = "x.log"\n{tail}\n'


PANEL = '[panels.p]\ntitle = "P"\ncommand = ["bin/p"]\nlog = "p.log"\n'

BROKEN = [
    ("missing label_prefix", doc(repo="[repo]\n"), "label_prefix"),
    ("both interval and keep_alive", doc(agent='command = ["{python}", "x.py"]\ninterval = 60\nkeep_alive = true'),
     "jobs.a.agents[0]: set exactly one of interval and keep_alive"),
    ("neither interval nor keep_alive", doc(agent='command = ["{python}", "x.py"]'),
     "jobs.a.agents[0]: set exactly one of interval and keep_alive"),
    ("an unknown key", doc(agent='command = ["{python}", "x.py"]\nintervall = 60'), "jobs.a.agents[0].intervall"),
    ("an unknown placeholder", doc(agent='command = ["{pyhton}", "x.py"]\ninterval = 60'),
     "jobs.a.agents[0].command: unknown placeholder {pyhton}"),
    ("a config path that climbs out of the repo", doc(job='config = "../x.json"'), "jobs.a.config"),
    ("an absolute logs path", doc(job='logs = ["/var/log/x.log"]'), "jobs.a.logs"),
    ("a bare command name", doc(agent='command = ["python3", "x.py"]\ninterval = 60'),
     "jobs.a.agents[0].command[0]"),
    ("a duplicate agent", doc(tail='[[jobs.a.agents]]\nname = "x"\ncommand = ["{python}", "y.py"]\n'
                                   'interval = 60\nlog = "y.log"'), "already used by jobs.a"),
    ("an unknown field kind", doc(tail='[[jobs.a.sections]]\ntitle = "S"\n[[jobs.a.sections.fields]]\n'
                                       'path = "p"\nlabel = "P"\nkind = "string"'),
     "jobs.a.sections[0].fields[0].kind"),
    ("a leftover panel kind", doc(tail=PANEL + 'kind = "other"'), "panels.p.kind"),
    ("a panel command that's a string", doc(tail=PANEL.replace('["bin/p"]', '"bin/p"')),
     "panels.p.command: must be a non-empty list of strings"),
    ("a panel without a log", doc(tail=PANEL.replace('log = "p.log"\n', "")), "panels.p: missing required key 'log'"),
    ("a stray brace", doc(job='about = "oops }"'), "jobs.a.about: single '}'"),
    ("TOML that doesn't parse", doc(job="title = "), "isn't valid TOML"),
    ("hosts that's a string", doc(job='hosts = "mac"'), "jobs.a.hosts: must be a non-empty list of strings"),
    ("a capitalized host", doc(job='hosts = ["Mac"]'), "jobs.a.hosts: 'Mac' must be lowercase"),
    ("a panel with an empty hosts list", doc(tail=PANEL + "hosts = []"),
     "panels.p.hosts: must be a non-empty list of strings"),
    ("a wildcard in the middle of a secret", doc(job='secrets = ["a*b"]'), "jobs.a.secrets: 'a*b'"),
    ("a secret that climbs", doc(job='secrets = ["../x"]'), "jobs.a.secrets: '../x'"),
    ("an absolute files path", doc(job='files = ["/etc/x"]'), "jobs.a.files"),
    ("a files path that climbs", doc(job='files = ["../x"]'), "jobs.a.files"),
    ("a setup that's a string", doc(repo='[repo]\nlabel_prefix = "t"\nsetup = "x"\n'),
     "repo.setup: must be a non-empty list of strings"),
]


class BrokenTest(unittest.TestCase):
    def test_each_mistake_is_one_error_naming_the_file_and_the_key(self):
        for name, text, expected in BROKEN:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp).resolve()
                (repo / "jobs.toml").write_text(text)
                with self.assertRaises(manifest.ManifestError) as caught:
                    manifest.load(repo)
                self.assertTrue(str(caught.exception).startswith(f"{repo / 'jobs.toml'}: "), str(caught.exception))
                self.assertIn(expected, str(caught.exception))

    def test_the_minimal_manifest_the_broken_ones_are_built_from_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "jobs.toml").write_text(doc())
            self.assertEqual(list(manifest.load(tmp).jobs), ["a"])


class FindAndDiscoverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def repo(self, name, text=None, worktree=False):
        folder = self.dir / name
        folder.mkdir()
        (folder / "jobs.toml").write_text(doc() if text is None else text)
        if worktree:
            (folder / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        return folder

    def test_find_repo_walks_up_to_the_first_folder_with_a_manifest(self):
        folder = self.repo("one")
        deep = folder / "scripts" / "deeper"
        deep.mkdir(parents=True)
        self.assertEqual(manifest.find_repo(deep), folder)
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(deep)
        self.assertEqual(manifest.find_repo(), folder)
        with self.assertRaisesRegex(manifest.ManifestError, "no jobs.toml in this folder or any above it"):
            manifest.find_repo(self.dir)

    def test_discover_skips_linked_worktrees_and_lists_a_broken_manifest_next_to_a_good_one(self):
        self.repo("b-good")
        self.repo("a-broken", "[repo]\n")
        wt = self.repo("c-worktree", worktree=True)
        (self.dir / "d-no-manifest").mkdir()
        found = manifest.discover(scan=[self.dir])
        self.assertEqual([type(f).__name__ for f in found], ["ManifestError", "Manifest"])
        self.assertEqual(found[0].path, self.dir / "a-broken" / "jobs.toml")
        self.assertIn("label_prefix", str(found[0]))
        self.assertEqual(found[1].repo, self.dir / "b-good")
        # a worktree named outright is still read, and a repo found twice is listed once
        again = manifest.discover(scan=[self.dir], repos=[wt, self.dir / "b-good"])
        self.assertEqual([getattr(f, "repo", None) for f in again], [None, self.dir / "b-good", wt])


if __name__ == "__main__":
    unittest.main()
