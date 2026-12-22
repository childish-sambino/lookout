"""Tests for lookout.deploy. ssh and rsync are faked with a runner that records each call; the repos are real git
checkouts in a temp workspace, and nothing reaches the network, the Keychain, or the real ~/.config/lookout."""

import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lookout import agents, cli, deploy, keychain, launchd, machine
from support import completed, pin
from test_agents import FakeLaunchctl

SECRET = "tok-9f8e7d6c"

MANIFEST = """\
[repo]
label_prefix = "test.deploy"

[jobs.duo]
title = "Duo"
push_app = "demo"
hosts = ["server"]
config = "data/config.json"
secrets = ["gmail-app-password", "duolingo-token-*"]
files = ["data/state.json"]

[[jobs.duo.agents]]
name = "duo"
command = ["{python}", "-I", "scripts/a.py"]
interval = 300
log = "tmp/duo.log"

[jobs.xbox]
title = "Xbox"
hosts = ["server"]
files = ["data/xbox"]

[[jobs.xbox.agents]]
name = "xbox"
command = ["{python}", "-I", "scripts/a.py", "xbox"]
interval = 600
log = "tmp/xbox.log"

[jobs.local]
title = "Local"
hosts = ["mac"]

[[jobs.local.agents]]
name = "local"
command = ["{python}", "-I", "scripts/a.py", "local"]
keep_alive = true
log = "tmp/local.log"
"""

HOSTS = """\
[hosts.server]
address = "203.0.113.10"
user = "jobs"
key = "/keys/deploy_ed25519"

[hosts.pi]
address = "203.0.113.11"
user = "jobs"
"""

PROBE = "os=Linux\nuv=/home/jobs/.local/bin/uv\nrsync=/usr/bin/rsync\nlinger=yes\nuser=jobs\nrepo=no\n"


def git_init(folder):
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q"], cwd=str(folder), check=True)


def put(root, rel, text=""):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class FakeRunner:
    """Records (argv, input, capture) for each call. The probe (the one captured call) answers `probe`; a call whose
    description is in `fail` exits with that code."""

    def __init__(self, probe=PROBE, fail=None):
        self.probe = probe
        self.fail = fail or {}
        self.calls = []

    def __call__(self, argv, input=None, capture=False):
        self.calls.append((list(argv), input, capture))
        kind = self.kind(argv, capture)
        return subprocess.CompletedProcess(argv, self.fail.get(kind, 0), self.probe if capture else "", "")

    @staticmethod
    def kind(argv, capture=False):
        if argv[0] == "rsync":
            return "seed" if "--ignore-existing" in argv or "-r" in argv else "copy " + argv[-1].split(":")[1]
        if capture:
            return "probe"
        return "receive" if argv[-1].endswith("lookout _receive") else "setup"

    def kinds(self):
        return [self.kind(argv, capture) for argv, _, capture in self.calls]

    def call(self, kind):
        return next(c for c in self.calls if self.kind(c[0], c[2]) == kind)


class RepoFixture(unittest.TestCase):
    """A temp workspace with a lookout clone and a homeroom-like repo, both real git checkouts, and a config folder
    that lists two deploy targets."""

    manifest_text = MANIFEST

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.config_dir = pin(self, "darwin", self.dir / "config")
        self.config_dir.mkdir()
        (self.config_dir / "config.toml").write_text(HOSTS)
        self.workspace = self.dir / "workspace"
        self.clone = self.workspace / "lookout"
        self.repo = self.workspace / "homeroom"
        for folder in (self.clone, self.repo):
            git_init(folder)
        put(self.clone, "pyproject.toml", "[project]\n")
        put(self.clone, "src/lookout/cli.py")
        put(self.clone, ".gitignore", "*.egg-info/\n")
        put(self.clone, "src/lookout.egg-info/PKG-INFO")
        put(self.repo, "jobs.toml", self.manifest_text)
        put(self.repo, "scripts/a.py")
        put(self.repo, "notes.txt")
        put(self.repo, ".gitignore", ".venv/\n")
        put(self.repo, ".venv/bin/python")
        put(self.repo, "data/config.json", "{}")
        put(self.repo, "data/state.json", "{}")
        put(self.repo, "data/xbox/state.json", "{}")
        put(self.repo, "tmp/a.log")


class DeployCase(RepoFixture):
    """The local half: the Keychain and launchd are faked, and the runner records every ssh and rsync call."""

    def setUp(self):
        super().setUp()
        self.stored = {"pushover-user": "u", "pushover-token-demo": SECRET, "gmail-app-password": "g",
                       "duolingo-token-a": "t1", "duolingo-token-b": "t2"}
        self.launchctl = FakeLaunchctl()
        for patcher in (mock.patch.object(deploy, "lookout_root", return_value=self.clone),
                        mock.patch.object(keychain, "exists", side_effect=lambda n: n in self.stored),
                        mock.patch.object(keychain, "secret", side_effect=lambda n: self.stored[n]),
                        mock.patch.object(keychain, "names",
                                          side_effect=lambda p="": sorted(n for n in self.stored if n.startswith(p))),
                        mock.patch.object(launchd, "AGENTS", self.dir / "LaunchAgents"),
                        mock.patch.object(launchd, "run", self.launchctl)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runner = FakeRunner()

    def deploy(self, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                self.code = deploy.deploy(self.repo, kwargs.pop("host", "server"), runner=self.runner, **kwargs)
            finally:
                self.out, self.err = out.getvalue(), err.getvalue()
        return self.code

    def payload(self):
        return json.loads(self.runner.call("receive")[1])


class TreeFilesTest(DeployCase):
    def test_it_lists_tracked_and_unignored_files_and_leaves_out_what_the_target_builds_or_owns(self):
        put(self.repo, "scripts/.gitignore", "skip.py\n")
        put(self.repo, "scripts/skip.py")
        put(self.repo, "gone.txt")
        subprocess.run(["git", "add", "gone.txt", "jobs.toml"], cwd=str(self.repo), check=True)
        (self.repo / "gone.txt").unlink()
        files = deploy.tree_files(self.repo)
        self.assertEqual(files, [".gitignore", "jobs.toml", "notes.txt", "scripts/.gitignore", "scripts/a.py"])

    def test_a_folder_that_is_not_a_git_checkout_is_refused(self):
        with self.assertRaisesRegex(deploy.DeployError, "isn't a git checkout"):
            deploy.tree_files(self.dir / "config")

    def test_a_file_with_a_newline_in_its_name_is_refused(self):
        put(self.repo, "a\nb.txt")
        with self.assertRaisesRegex(deploy.DeployError, "newline"):
            deploy.tree_files(self.repo)


class DeployTest(DeployCase):
    def test_the_calls_go_probe_lookout_repo_seeds_setup_receive_over_the_deploy_key(self):
        self.assertEqual(self.deploy(), 0)
        self.assertEqual(self.runner.kinds(), ["probe", "copy workspace/lookout/", "copy workspace/homeroom/", "seed",
                                               "setup", "receive"])
        for argv, _, _ in self.runner.calls:
            shell = " ".join(argv)
            self.assertIn("-i /keys/deploy_ed25519", shell)
            for option in ("IdentitiesOnly=yes", "ForwardAgent=no", "BatchMode=yes", "StrictHostKeyChecking=accept-new"):
                self.assertIn(option, shell)
        probe = self.runner.call("probe")
        self.assertEqual(probe[0][-3:], ["jobs@203.0.113.10", "sh", "-s"])
        self.assertIn("mkdir -p workspace", probe[1])
        copy = self.runner.call("copy workspace/homeroom/")
        self.assertEqual(copy[0][-1], "jobs@203.0.113.10:workspace/homeroom/")
        self.assertEqual(copy[1].splitlines(), [".gitignore", "jobs.toml", "notes.txt", "scripts/a.py"])
        seed = self.runner.call("seed")
        self.assertIn("--ignore-existing", seed[0])
        self.assertEqual(seed[1].splitlines(), ["data/config.json", "data/state.json", "data/xbox"])
        self.assertIn("copying lookout (3 files)\ncopying homeroom (4 files)\n", self.out)
        self.assertIn("deployed homeroom to server", self.out)

    def test_only_the_jobs_for_that_host_are_sent_and_the_payload_has_the_trees_and_flags(self):
        self.deploy()
        payload = self.payload()
        self.assertEqual((payload["host"], payload["peer"], payload["jobs"], payload["start_new"],
                          payload["update_secrets"]), ("server", "mac", ["duo", "xbox"], True, False))
        self.assertEqual(payload["seeds"], ["data/config.json", "data/state.json", "data/xbox"])
        self.assertEqual(sorted(payload["trees"]), ["homeroom", "lookout"])
        self.assertEqual(payload["trees"]["lookout"], [".gitignore", "pyproject.toml", "src/lookout/cli.py"])

    def test_every_secret_the_jobs_name_is_sent_once_in_the_receive_input_and_nowhere_else(self):
        self.deploy()
        payload = self.payload()
        self.assertEqual(payload["secrets"], {"pushover-user": "u", "pushover-token-demo": SECRET,
                                              "gmail-app-password": "g", "duolingo-token-a": "t1",
                                              "duolingo-token-b": "t2"})
        for argv, text, _ in self.runner.calls:
            self.assertNotIn(SECRET, " ".join(argv))
            if self.runner.kind(argv) != "receive":
                self.assertNotIn(SECRET, text or "")
        self.assertEqual(self.runner.call("receive")[1].count(SECRET), 1)
        self.assertNotIn(SECRET, self.out + self.err)

    def test_the_receive_call_runs_lookout_from_the_remote_repo(self):
        self.deploy()
        self.assertEqual(self.runner.call("receive")[0][-1],
                         "cd workspace/homeroom && exec .venv/bin/lookout _receive")

    def test_a_missing_required_secret_is_refused_by_name_before_any_remote_call(self):
        del self.stored["gmail-app-password"]
        with self.assertRaisesRegex(deploy.DeployError, "gmail-app-password: security add-generic-password"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])

    def test_a_missing_optional_secret_and_an_unmatched_prefix_are_warnings(self):
        for name in ("duolingo-token-a", "duolingo-token-b"):
            del self.stored[name]
        self.deploy()
        self.assertIn("no secret matches duolingo-token-*", self.err)
        self.assertIn("pushover-token-jobs isn't stored", self.err)
        self.assertNotIn("duolingo", json.dumps(self.payload()["secrets"]))

    def test_a_job_for_another_host_is_left_out_and_with_no_job_for_the_host_nothing_runs(self):
        with self.assertRaisesRegex(deploy.DeployError, "no job in .* runs on pi"):
            self.deploy(host="pi")
        self.assertEqual(self.runner.calls, [])
        with self.assertRaisesRegex(machine.ConfigError, "no host named 'nowhere'"):
            self.deploy(host="nowhere")

    def test_a_job_pinned_to_the_server_but_still_on_here_would_run_twice_so_it_is_refused(self):
        (self.dir / "LaunchAgents").mkdir()
        (self.dir / "LaunchAgents" / "test.deploy.duo.plist").write_text("")
        self.launchctl.loaded = {"test.deploy.duo"}
        with self.assertRaisesRegex(deploy.DeployError, r"duo is on here and would also run on the target; turn it "
                                                        r"off here \(lookout off duo\), or deploy with --off"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])
        self.runner = FakeRunner()
        self.assertEqual(self.deploy(start=False), 0)
        self.assertFalse(self.payload()["start_new"])

    def test_a_job_with_no_hosts_that_is_on_here_is_refused_with_the_fix_unless_off(self):
        (self.repo / "jobs.toml").write_text(MANIFEST.replace('hosts = ["server"]\nconfig', "config"))
        (self.dir / "LaunchAgents").mkdir()
        (self.dir / "LaunchAgents" / "test.deploy.duo.plist").write_text("")
        self.launchctl.loaded = {"test.deploy.duo"}
        with self.assertRaisesRegex(deploy.DeployError, r'add hosts = \["mac"\] to the job to keep it here'):
            self.deploy()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.deploy(start=False), 0)

    def test_a_job_with_one_agent_of_two_loaded_still_counts_as_on_here(self):
        helper = ('[[jobs.duo.agents]]\nname = "helper"\ncommand = ["{python}", "-I", "scripts/a.py", "helper"]\n'
                  'keep_alive = true\nlog = "tmp/helper.log"\n\n[jobs.xbox]')
        (self.repo / "jobs.toml").write_text(MANIFEST.replace("[jobs.xbox]", helper))
        (self.dir / "LaunchAgents").mkdir()
        (self.dir / "LaunchAgents" / "test.deploy.helper.plist").write_text("")  # duo's other agent isn't installed
        self.launchctl.loaded = {"test.deploy.helper"}
        with self.assertRaisesRegex(deploy.DeployError, "duo is on here"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])

    def test_a_job_that_stays_here_by_hosts_isnt_guarded_and_a_job_on_both_machines_is_allowed(self):
        (self.dir / "LaunchAgents").mkdir()
        (self.dir / "LaunchAgents" / "test.deploy.local.plist").write_text("")
        self.launchctl.loaded = {"test.deploy.local"}
        self.assertEqual(self.deploy(), 0)  # `local` runs on mac only, so it isn't deployed or guarded
        both = MANIFEST.replace('hosts = ["server"]\nconfig', 'hosts = ["mac", "server"]\nconfig')
        (self.repo / "jobs.toml").write_text(both)
        (self.dir / "LaunchAgents" / "test.deploy.duo.plist").write_text("")
        self.launchctl.loaded = {"test.deploy.duo"}
        self.runner = FakeRunner()
        self.assertEqual(self.deploy(), 0)  # duo names both machines, so running on both is what it declares

    def test_deploying_a_second_job_sends_only_it_and_replaces_only_its_files_leaving_the_first_job_alone(self):
        self.runner = FakeRunner(probe=PROBE.replace("repo=no", "repo=yes"))
        self.deploy(only=["xbox"], overwrite_files=True)
        self.assertEqual(self.payload()["jobs"], ["xbox"])
        seed = self.runner.call("seed")
        self.assertEqual(seed[1].splitlines(), ["data/xbox"])
        self.assertNotIn("--ignore-existing", seed[0])
        for argv, text, _ in self.runner.calls:
            if self.runner.kind(argv) != "receive":  # which lists every seed as protected, so none is pruned
                self.assertNotIn("data/state.json", text or "")  # duo's live files
                self.assertNotIn("data/config.json", text or "")
        self.assertEqual(self.payload()["secrets"], {"pushover-user": "u"})  # duo's own secrets aren't sent again

    def test_overwrite_files_without_a_job_is_refused_once_the_repo_is_there_but_allowed_on_the_first_deploy(self):
        self.runner = FakeRunner(probe=PROBE.replace("repo=no", "repo=yes"))
        with self.assertRaisesRegex(deploy.DeployError, "--overwrite-files needs --job, so it can't replace another "
                                                        "job's live state"):
            self.deploy(overwrite_files=True)
        self.assertEqual(self.runner.kinds(), ["probe"])
        self.runner = FakeRunner()  # repo=no: nothing of it is there yet
        self.assertEqual(self.deploy(overwrite_files=True), 0)
        self.assertNotIn("--ignore-existing", self.runner.call("seed")[0])

    def test_a_job_that_isnt_in_the_repo_or_doesnt_run_on_the_host_is_refused_before_any_call(self):
        with self.assertRaisesRegex(deploy.DeployError, "no job named 'nope' in .*; the jobs are: duo, xbox, local"):
            self.deploy(only=["nope"])
        with self.assertRaisesRegex(deploy.DeployError, "local doesn't run on server"):
            self.deploy(only=["local"])
        self.assertEqual(self.runner.calls, [])

    def test_a_seed_the_server_already_has_is_not_copied_again_unless_overwritten_for_its_job(self):
        self.runner = FakeRunner(probe=PROBE + "have=data/xbox\nhave=data/state.json\n")
        self.deploy()
        probe = self.runner.call("probe")[1]
        self.assertIn("test -e workspace/homeroom/data/xbox && echo have=data/xbox", probe)
        self.assertEqual(self.runner.call("seed")[1].splitlines(), ["data/config.json"])
        self.runner = FakeRunner(probe=PROBE.replace("repo=no", "repo=yes") + "have=data/xbox\n")
        self.deploy(only=["xbox"], overwrite_files=True)
        self.assertEqual(self.runner.call("seed")[1].splitlines(), ["data/xbox"])
        self.runner = FakeRunner(probe=PROBE + "have=data/xbox\nhave=data/state.json\nhave=data/config.json\n")
        self.deploy()
        self.assertNotIn("seed", self.runner.kinds())  # nothing left to copy

    def test_seed_paths_stay_out_of_the_tree_copy_and_travel_as_protected_paths(self):
        put(self.repo, "local-state.json", "{}")  # untracked and not ignored, so git would list it
        text = MANIFEST.replace('files = ["data/state.json"]', 'files = ["data/state.json", "local-state.json"]')
        (self.repo / "jobs.toml").write_text(text)
        self.deploy()
        copy = self.runner.call("copy workspace/homeroom/")[1].splitlines()
        self.assertNotIn("local-state.json", copy)
        self.assertIn("local-state.json", self.runner.call("seed")[1].splitlines())
        self.assertIn("local-state.json", self.payload()["seeds"])
        self.assertEqual(deploy.tree_files(self.repo, skip=["data/xbox", "notes.txt"]),
                         [".gitignore", "jobs.toml", "local-state.json", "scripts/a.py"])

    def test_a_target_without_lingering_is_refused_with_the_command_and_nothing_is_copied(self):
        self.runner = FakeRunner(probe=PROBE.replace("linger=yes", "linger=no"))
        with self.assertRaisesRegex(deploy.DeployError, "sudo loginctl enable-linger jobs"):
            self.deploy()
        self.assertEqual(self.runner.kinds(), ["probe"])

    def test_a_target_without_uv_rsync_or_linux_is_refused_with_how_to_fix_it(self):
        for probe, expected in ((PROBE.replace("uv=/home/jobs/.local/bin/uv", "uv="), "install uv on server"),
                                (PROBE.replace("rsync=/usr/bin/rsync", "rsync="), "sudo apt install rsync"),
                                (PROBE.replace("Linux", "Darwin"), "targets Linux")):
            with self.subTest(expected):
                self.runner = FakeRunner(probe=probe)
                with self.assertRaisesRegex(deploy.DeployError, expected):
                    self.deploy()
                self.assertEqual(self.runner.kinds(), ["probe"])

    def test_an_unreachable_target_and_a_failed_step_are_errors_naming_the_step_and_the_host(self):
        self.runner = FakeRunner(fail={"probe": 255})
        with self.assertRaisesRegex(deploy.DeployError, "can't reach server"):
            self.deploy()
        self.runner = FakeRunner(fail={"copy workspace/homeroom/": 23})
        with self.assertRaisesRegex(deploy.DeployError, r"copying homeroom failed on server \(exit 23\)"):
            self.deploy()
        self.assertEqual(self.runner.kinds()[-1], "copy workspace/homeroom/")  # nothing after it ran

    def test_overwrite_files_drops_ignore_existing(self):
        self.deploy(overwrite_files=True)
        seed = self.runner.call("seed")[0]
        self.assertNotIn("--ignore-existing", seed)
        self.assertIn("-r", seed)

    def test_update_secrets_and_off_reach_the_payload(self):
        self.deploy(update_secrets=True, start=False)
        payload = self.payload()
        self.assertEqual((payload["update_secrets"], payload["start_new"]), (True, False))

    def test_a_seed_that_isnt_here_is_a_warning_and_is_dropped(self):
        (self.repo / "data/state.json").unlink()
        self.deploy()
        self.assertIn("data/state.json doesn't exist here", self.err)
        self.assertEqual(self.runner.call("seed")[1].splitlines(), ["data/config.json", "data/xbox"])

    def test_the_default_setup_builds_the_venv_and_a_repos_own_lines_are_used_as_written(self):
        self.deploy()
        setup = self.runner.call("setup")
        self.assertEqual(setup[0][-3:], ["jobs@203.0.113.10", "sh", "-s"])
        self.assertIn("cd workspace/homeroom\n", setup[1])
        self.assertIn("test -x .venv/bin/python || uv venv --managed-python --python 3.9 .venv\n"
                      "uv pip install --python .venv/bin/python -e ../lookout\n", setup[1])
        self.assertTrue(setup[1].startswith("set -e\nexport PATH="))
        text = MANIFEST.replace('label_prefix = "test.deploy"',
                                'label_prefix = "test.deploy"\nsetup = ["uv venv .venv", "uv pip install -e ../{x}"]')
        (self.repo / "jobs.toml").write_text(text)
        self.runner = FakeRunner()
        self.deploy()
        self.assertTrue(self.runner.call("setup")[1].endswith("uv venv .venv\nuv pip install -e ../{x}\n"))

    def test_dry_run_prints_every_step_without_running_any_and_hides_the_secrets(self):
        self.assertEqual(self.deploy(dry_run=True), 0)
        self.assertEqual(self.runner.calls, [])
        self.assertIn("<hidden>", self.out)
        self.assertIn("rsync -a --files-from=- -e", self.out)
        self.assertIn("lookout _receive", self.out)
        for value in (SECRET, "t1", "gmail"):
            self.assertNotIn(f'"{value}"', self.out)
        self.assertNotIn(SECRET, self.out + self.err)

    def test_a_manifest_with_an_error_is_refused_before_any_remote_call(self):
        (self.repo / "scripts/a.py").unlink()
        with self.assertRaisesRegex(deploy.DeployError, "jobs.duo.agents.duo: scripts/a.py doesn't exist"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])

    def test_a_linked_worktree_is_refused(self):
        (self.repo / ".git").rename(self.dir / "moved-git")
        (self.repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        with self.assertRaisesRegex(deploy.DeployError, "linked git worktree"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])

    def test_the_cli_runs_deploy_and_reports_a_refusal(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["deploy", "pi", "--repo", str(self.repo), "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("error: ", err.getvalue())
        self.assertIn("runs on pi", err.getvalue())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["deploy", "server", "--repo", str(self.repo), "--dry-run"]), 0)


class BusyTest(DeployCase):
    """A job with a `busy` command is asked on the target, in the probe, before anything is copied."""

    manifest_text = MANIFEST.replace('files = ["data/xbox"]\n',
                                     'files = ["data/xbox"]\nbusy = ["{python}", "-I", "scripts/a.py", "busy"]\n')
    THERE = PROBE.replace("repo=no", "repo=yes")

    def test_the_probe_asks_in_the_repo_with_a_repo_relative_command_even_when_another_job_is_deployed(self):
        self.runner = FakeRunner(probe=self.THERE + "busy=xbox 1 \n")
        self.assertEqual(self.deploy(only=["duo"]), 0)
        probe = self.runner.call("probe")[1]
        self.assertIn("if test -d workspace/homeroom; then out=$(cd workspace/homeroom && .venv/bin/python -I "
                      "scripts/a.py busy 2>&1 </dev/null); echo \"busy=xbox $? ", probe)
        self.assertEqual(self.runner.kinds()[-1], "receive")

    def test_the_probes_line_carries_the_commands_exit_code_and_its_last_line(self):
        repo = self.dir / "there"
        put(repo, "say.sh", "echo first\necho 'in a session since 9:25'\nexit \"$1\"\n")
        for code in (0, 1, 3):
            script = deploy.probe_script(str(self.dir / "ws"), str(repo), busy=[("xbox", ["sh", "say.sh", str(code)])])
            out = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True, check=True).stdout
            self.assertEqual(deploy.parse_probe(out)["busy"], [("xbox", code, "in a session since 9:25")])
        script = deploy.probe_script(str(self.dir / "ws"), str(self.dir / "nowhere"), busy=[("xbox", ["sh", "say.sh"])])
        out = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True, check=True).stdout
        self.assertEqual(deploy.parse_probe(out)["busy"], [])  # a first deploy has nothing to ask

    def test_a_busy_job_stops_the_deploy_before_anything_is_copied(self):
        self.runner = FakeRunner(probe=self.THERE + "busy=xbox 0 in a session since 9:25\n")
        with self.assertRaisesRegex(deploy.DeployError, "xbox is busy on server: in a session since 9:25. A deploy "
                                                        "would restart it partway, so deploy when it's done, or with "
                                                        "--force"):
            self.deploy(only=["duo"])
        self.assertEqual(self.runner.kinds(), ["probe"])

    def test_an_answer_that_is_neither_yes_nor_no_stops_the_deploy_too(self):
        self.runner = FakeRunner(probe=self.THERE + "busy=xbox 2 invalid choice: 'busy'\n")
        with self.assertRaisesRegex(deploy.DeployError, r"couldn't tell whether xbox is busy on server: its busy "
                                                        r"command exited 2 \(invalid choice: 'busy'\). If the copy "
                                                        "there predates the command, deploy once with --force"):
            self.deploy()
        self.assertEqual(self.runner.kinds(), ["probe"])

    def test_force_doesnt_ask(self):
        self.runner = FakeRunner(probe=self.THERE)
        self.assertEqual(self.deploy(force=True), 0)
        self.assertNotIn("busy", self.runner.call("probe")[1])

    def test_check_names_a_busy_script_that_doesnt_exist(self):
        (self.repo / "jobs.toml").write_text(self.manifest_text.replace('"scripts/a.py", "busy"', '"scripts/b.py"'))
        with self.assertRaisesRegex(deploy.DeployError, r"jobs.xbox.busy: scripts/b.py doesn't exist"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])


class DirtyTest(DeployCase):
    """Deploy copies the working tree, so uncommitted changes to tracked files stop it before any call."""

    def commit(self, folder):
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "all"]):
            subprocess.run(["git", *args], cwd=str(folder), check=True)

    def test_an_edit_or_a_deletion_of_a_tracked_file_in_the_repo_or_the_clone_is_refused_and_named(self):
        self.commit(self.repo)
        self.commit(self.clone)
        self.assertEqual(self.deploy(), 0)  # both clean; the fixture's untracked data and logs don't count
        put(self.repo, "scripts/a.py", "half an edit")
        (self.repo / "notes.txt").unlink()
        with self.assertRaisesRegex(deploy.DeployError, r"homeroom has uncommitted changes \(notes.txt, scripts/a.py\)"
                                                        r".* or deploy with --allow-dirty"):
            self.deploy()
        self.runner = FakeRunner()
        self.assertEqual(self.deploy(allow_dirty=True), 0)
        self.commit(self.repo)
        put(self.clone, "src/lookout/cli.py", "half an edit")
        self.runner = FakeRunner()
        with self.assertRaisesRegex(deploy.DeployError, r"lookout has uncommitted changes \(src/lookout/cli.py\)"):
            self.deploy()
        self.assertEqual(self.runner.calls, [])

    def test_a_new_file_that_isnt_tracked_yet_still_deploys(self):
        self.commit(self.repo)
        put(self.repo, "scripts/new.py")
        self.assertEqual(self.deploy(), 0)
        self.assertIn("scripts/new.py", self.runner.call("copy workspace/homeroom/")[1])


class HelpersTest(DeployCase):
    def test_the_ssh_and_rsync_commands_use_the_key_port_and_user_of_the_target(self):
        target = machine.target("server")
        self.assertEqual(deploy.ssh_command(target),
                         ["ssh", "-i", "/keys/deploy_ed25519", "-o", "IdentitiesOnly=yes", "-o", "ForwardAgent=no",
                          "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20", "-p", "22",
                          "jobs@203.0.113.10"])
        self.assertEqual(deploy.rsync_shell(target), "ssh -i /keys/deploy_ed25519 -o IdentitiesOnly=yes -o "
                                                     "ForwardAgent=no -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o "
                                                     "ConnectTimeout=20 -p 22")

    def test_the_probe_creates_the_workspace_and_the_setup_stops_at_the_first_failure(self):
        self.assertTrue(deploy.probe_script("a b").endswith("mkdir -p 'a b'\n"))
        script = deploy.setup_script("workspace/my repo", ["one", "two"])
        self.assertEqual(script.splitlines()[0], "set -e")
        self.assertIn("cd 'workspace/my repo'", script)


class RootTest(RepoFixture):
    def test_lookout_root_is_the_clone_above_src(self):
        with mock.patch.object(deploy.lookout, "__file__", str(self.clone / "src/lookout/__init__.py")):
            (self.clone / ".git").mkdir(exist_ok=True)
            self.assertEqual(deploy.lookout_root(), self.clone)
            (self.clone / "pyproject.toml").unlink()
            with self.assertRaisesRegex(deploy.DeployError, "isn't installed from a git clone"):
                deploy.lookout_root()


class ReceiveCase(RepoFixture):
    """The target's half: it runs as Linux against the real file backend in a temp config folder, with no config
    yet, and agents.install is a mock."""

    def setUp(self):
        super().setUp()
        pin(self, "linux", self.config_dir)
        (self.config_dir / "config.toml").unlink()
        for name in ("install", "installed", "statuses"):
            patcher = mock.patch.object(agents, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.installed.return_value = False  # nothing is installed on this machine yet
        self.secrets = self.config_dir / "secrets"

    def payload_for(self, **changes):
        base = {"host": "server", "peer": "mac", "jobs": ["duo", "xbox"], "start_new": True,
                "trees": {"homeroom": ["jobs.toml"], "lookout": []}, "seeds": ["data/config.json", "data/xbox"],
                "secrets": {"pushover-user": "u", "gmail-app-password": "g"}, "update_secrets": False}
        base.update(changes)
        return base

    def receive(self, payload):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                self.code = deploy.receive(payload, self.repo)
            finally:
                self.out, self.err = out.getvalue(), err.getvalue()
        return self.code


class ReceiveTest(ReceiveCase):
    def test_a_fresh_machine_is_named_gets_private_secrets_and_every_job_installed_with_start(self):
        self.assertEqual(self.receive(self.payload_for()), 0)
        self.assertEqual((self.config_dir / "config.toml").read_text(), 'known_hosts = ["mac"]\nname = "server"\n')
        for name, value in (("pushover-user", "u"), ("gmail-app-password", "g")):
            path = self.secrets / name
            self.assertEqual((path.read_text(), stat.S_IMODE(os.stat(path).st_mode)), (value, 0o600))
        self.assertEqual(stat.S_IMODE(os.stat(self.secrets).st_mode), 0o700)
        self.assertEqual([(c.args[0].id, c.kwargs) for c in self.install.call_args_list],
                         [("duo", {"start": True}), ("xbox", {"start": True})])
        self.assertIn("secrets: stored gmail-app-password, pushover-user\n", self.out)
        self.assertIn("duo is installed and on", self.out)
        self.assertNotIn('"u"', self.out + self.err)

    def test_an_existing_secret_is_kept_unless_update_secrets_and_off_installs_off(self):
        keychain.store("pushover-user", "old")
        self.receive(self.payload_for(start_new=False))
        self.assertEqual(keychain.secret("pushover-user"), "old")
        self.assertIn("stored gmail-app-password; kept pushover-user", self.out)
        self.assertIn("duo is installed and off", self.out)
        self.assertEqual(self.install.call_args.kwargs, {"start": False})
        self.receive(self.payload_for(update_secrets=True))
        self.assertEqual(keychain.secret("pushover-user"), "u")

    def test_one_job_failing_to_install_is_reported_and_the_rest_still_install(self):
        self.install.side_effect = [agents.JobError("couldn't start duo"), None]
        self.assertEqual(self.receive(self.payload_for()), 1)
        self.assertEqual(self.install.call_count, 2)
        self.assertIn("error: duo: couldn't start duo", self.err)
        self.assertIn("xbox is installed and on", self.out)

    def test_a_job_already_installed_keeps_its_on_or_off_state_and_only_a_new_one_follows_off(self):
        self.installed.side_effect = lambda agent: agent.label in ("test.deploy.duo", "test.deploy.xbox")
        states = {"test.deploy.duo": False, "test.deploy.xbox": True}  # duo was switched off there, xbox is on
        self.statuses.side_effect = lambda job: [{"loaded": states[a.label], "disabled": not states[a.label]}
                                                 for a in job.agents]
        self.receive(self.payload_for(start_new=False))
        self.assertEqual([(c.args[0].id, c.kwargs["start"]) for c in self.install.call_args_list],
                         [("duo", False), ("xbox", True)])  # xbox stays on although new jobs would start off
        self.assertIn("duo is installed and off (kept as it was)", self.out)
        self.install.reset_mock()
        self.installed.side_effect = lambda agent: agent.label == "test.deploy.duo"
        self.receive(self.payload_for(start_new=True))
        self.assertEqual([(c.args[0].id, c.kwargs["start"]) for c in self.install.call_args_list],
                         [("duo", False), ("xbox", True)])  # duo isn't started by a plain deploy; the new xbox is

    def test_the_deploying_machine_is_recorded_so_hosts_naming_it_are_known_here(self):
        self.receive(self.payload_for())
        self.assertEqual(machine.known_hosts(), {"server", "mac"})
        self.receive(self.payload_for(peer=None))  # an unnamed deployer adds nothing and breaks nothing

    def test_a_machine_already_named_something_else_is_refused_before_any_secret_is_stored(self):
        (self.config_dir / "config.toml").write_text('name = "mac"\n')
        with self.assertRaisesRegex(machine.ConfigError, "this machine is named mac, not server"):
            self.receive(self.payload_for())
        self.assertFalse(self.secrets.exists())
        self.install.assert_not_called()

    def test_a_payload_of_the_wrong_shape_is_refused_without_echoing_it(self):
        for bad in ({"host": "server"}, self.payload_for(secrets={"a": 1}), self.payload_for(host="Bad Host"),
                    self.payload_for(trees={"../x": []}), self.payload_for(start_new="yes"), self.payload_for(peer="Bad Peer"), self.payload_for(seeds="x"), [], "x"):
            with self.subTest(str(bad)[:30]), self.assertRaisesRegex(deploy.DeployError, "^bad deploy payload$"):
                self.receive(bad)
        self.assertFalse(self.secrets.exists())

    def test_the_hidden_receive_command_reads_the_payload_from_stdin_and_exits_1_on_bad_json(self):
        for text, code, expected in ((json.dumps(self.payload_for()), 0, "duo is installed and on"),
                                     ("{not json", 1, "bad deploy payload")):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    mock.patch.object(cli.sys, "stdin", io.StringIO(text)):
                self.assertEqual(cli.main(["_receive", "--repo", str(self.repo)]), code)
            self.assertIn(expected, out.getvalue() + err.getvalue())

    def test_receive_never_prunes_a_seed_even_one_an_older_deploy_listed(self):
        put(self.workspace, "homeroom/state.json")
        put(self.workspace, "homeroom/old.py")
        self.receive(self.payload_for(trees={"homeroom": ["state.json", "old.py"]}))
        self.receive(self.payload_for(trees={"homeroom": ["jobs.toml"]}, seeds=["state.json"]))
        self.assertEqual((self.workspace / "homeroom/state.json").exists(), True)
        self.assertEqual((self.workspace / "homeroom/old.py").exists(), False)

    def test_receive_prunes_what_the_last_deploy_sent_and_this_one_did_not(self):
        put(self.workspace, "homeroom/old.py")
        self.receive(self.payload_for(trees={"homeroom": ["old.py", "jobs.toml"]}))
        self.assertTrue((self.workspace / "homeroom/old.py").exists())
        self.receive(self.payload_for(trees={"homeroom": ["jobs.toml"]}))
        self.assertIn("pruned 1 file from homeroom", self.out)
        self.assertFalse((self.workspace / "homeroom/old.py").exists())


class PruneTest(RepoFixture):
    def setUp(self):
        super().setUp()
        pin(self, "linux", self.config_dir)
        self.record = self.config_dir / "deployed" / "homeroom.files"

    def test_removed_files_and_their_empty_folders_go_and_the_new_list_is_recorded(self):
        deploy.prune(self.workspace, "homeroom", ["old/deep/old.py", "keep.py", "old/other.py"])
        put(self.workspace, "homeroom/old/deep/old.py")
        put(self.workspace, "homeroom/old/other.py")
        put(self.workspace, "homeroom/keep.py")
        self.assertEqual(deploy.prune(self.workspace, "homeroom", ["keep.py", "old/other.py"]), 1)
        self.assertFalse((self.repo / "old/deep").exists())  # the file's emptied folder went with it
        self.assertTrue((self.repo / "old/other.py").exists())  # and old/ stayed, since it still holds a file
        self.assertEqual(self.record.read_text().splitlines(), ["keep.py", "old/other.py"])

    def test_files_the_target_made_itself_and_files_never_sent_are_left_alone(self):
        deploy.prune(self.workspace, "homeroom", ["a.py"])
        for rel in (".venv/x", "data/y", "tmp/z.log", "never-sent.py"):
            put(self.repo, rel)
        self.assertEqual(deploy.prune(self.workspace, "homeroom", []), 0)
        for rel in (".venv/x", "data/y", "tmp/z.log", "never-sent.py"):
            self.assertTrue((self.repo / rel).exists(), rel)

    def test_a_seed_is_never_pruned_even_if_an_older_deploy_listed_it(self):
        deploy.prune(self.workspace, "homeroom", ["a.py", "state.json", "kids/a.json", "gone.py"])
        for rel in ("a.py", "state.json", "kids/a.json", "gone.py"):
            put(self.repo, rel)
        self.assertEqual(deploy.prune(self.workspace, "homeroom", ["a.py"], protect=["state.json", "kids"]), 1)
        self.assertEqual([(rel, (self.repo / rel).exists()) for rel in ("a.py", "state.json", "kids/a.json", "gone.py")],
                         [("a.py", True), ("state.json", True), ("kids/a.json", True), ("gone.py", False)])

    def test_paths_that_would_leave_the_tree_are_ignored(self):
        outside = put(self.workspace, "escape.txt")
        etc = put(self.dir, "etc-passwd")
        self.record.parent.mkdir(parents=True)
        self.record.write_text(f"../escape.txt\n{etc}\nlink/escape.txt\n")
        (self.repo).mkdir(exist_ok=True)
        (self.repo / "link").symlink_to(self.workspace)
        self.assertEqual(deploy.prune(self.workspace, "homeroom", []), 0)
        self.assertTrue(outside.exists() and etc.exists())


if __name__ == "__main__":
    unittest.main()
