"""Tests for lookout.agents. launchctl, the Keychain, and the preflight command are all faked."""

import contextlib
import io
import plistlib
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from lookout import agents, keychain, launchd, manifest
from support import RepoCase, completed

PRINT_LOADED = """gui/501/test.lookout.poll = {
\tactive count = 0
\tpath = /Users/example/Library/LaunchAgents/test.lookout.poll.plist
\tstate = not running

\tprogram = /usr/bin/python3
\tdefault environment = {
\t\tPATH => /usr/bin:/bin
\t}

\truns = 12
\tlast exit code = 5
\tendpoints = {
\t}
\tevent triggers = {
\t\ttest.lookout.poll.268435477 => {
\t\t\tstate = active
\t\t}
\t}
}
"""
PRINT_DISABLED = """disabled services = {
\t"com.docker.helper" => enabled
\t"test.lookout.poll" => disabled
\t"test.lookout.helper" => disabled
}
"""
WATCH = {"test.lookout.helper", "test.lookout.poll"}


class FakeLaunchctl:
    """Records launchctl calls and keeps which labels are loaded."""

    def __init__(self, loaded=()):
        self.loaded = set(loaded)
        self.disabled = set()
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args[1:])
        verb, target = args[1], args[-1]
        label = target.rsplit("/", 1)[-1].removesuffix(".plist")
        code = 0
        out = ""
        if verb == "print":
            code = 0 if label in self.loaded else 113
            out = PRINT_LOADED if code == 0 else ""
        elif verb == "print-disabled":
            out = "disabled services = {\n" + "".join(f'\t"{d}" => disabled\n' for d in self.disabled) + "}\n"
        elif verb == "bootout":
            self.loaded.discard(label)
        elif verb == "bootstrap":
            self.loaded.add(label)
        elif verb == "disable":
            self.disabled.add(label)
        elif verb == "enable":
            self.disabled.discard(label)
        return subprocess.CompletedProcess(args, code, out, "")

    def verbs(self, verb):
        """The labels each `verb` call named, in order."""
        return [c[-1].rsplit("/", 1)[-1].removesuffix(".plist") for c in self.calls if c[0] == verb]


class SlowExit(FakeLaunchctl):
    """launchd's bootout returns at once, but the job keeps showing as loaded for a few checks while it exits."""

    def __init__(self, loaded=()):
        super().__init__(loaded)
        self.exiting = {}
        self.early_bootstraps = []

    def __call__(self, *args):
        verb, label = args[1], args[-1].rsplit("/", 1)[-1].removesuffix(".plist")
        if verb == "bootout" and label in self.loaded:
            self.exiting[label] = 3
        if verb == "print" and self.exiting.get(label):
            self.exiting[label] -= 1
            return subprocess.CompletedProcess(args, 0, PRINT_LOADED, "")
        if verb == "bootstrap" and self.exiting.get(label):
            self.early_bootstraps.append(label)
        return super().__call__(*args)


def no_sleep(seconds):
    pass


class AgentCase(RepoCase):
    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(launchd, "AGENTS", self.launch_agents),
                        mock.patch.object(keychain, "exists", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manifest = manifest.load(self.repo)
        self.watch = self.manifest.jobs["watch"]
        self.solo = self.manifest.jobs["solo"]
        self.preflight = mock.Mock(return_value=completed())

    def install(self, job, runner, **kwargs):
        return agents.install(job, runner=runner, sleep=no_sleep, preflight_run=self.preflight, **kwargs)

    def plist(self, label):
        return plistlib.loads((self.launch_agents / f"{label}.plist").read_bytes())

    def install_plists(self):
        self.launch_agents.mkdir()
        for label in WATCH:
            (self.launch_agents / f"{label}.plist").write_text("")


class LaunchdTest(AgentCase):
    def setUp(self):
        super().setUp()
        self.install_plists()

    def test_launchctl_print_reads_the_service_not_its_nested_triggers(self):
        self.assertEqual(launchd.parse_print(PRINT_LOADED), {"state": "not running", "runs": 12, "last_exit": "5"})

    def test_disabled_labels_are_read_from_print_disabled(self):
        runner = lambda *a: subprocess.CompletedProcess(a, 0, PRINT_DISABLED, "")  # noqa: E731
        self.assertEqual(launchd.disabled_labels(runner), WATCH)

    def test_turning_off_disables_so_it_stays_off_after_a_restart_and_stops_the_last_agent_first(self):
        fake = FakeLaunchctl(loaded=WATCH)
        states = agents.set_on(self.watch, False, runner=fake, sleep=no_sleep)
        self.assertEqual(fake.disabled, WATCH)
        self.assertEqual(fake.loaded, set())
        self.assertEqual(fake.verbs("bootout"), ["test.lookout.poll", "test.lookout.helper"])
        self.assertFalse(agents.is_on(states))

    def test_turning_on_starts_the_first_listed_agent_before_the_one_that_needs_it(self):
        fake = FakeLaunchctl()
        fake.disabled = set(WATCH)
        states = agents.set_on(self.watch, True, runner=fake, sleep=no_sleep)
        self.assertEqual(fake.verbs("bootstrap"), ["test.lookout.helper", "test.lookout.poll"])
        self.assertTrue(agents.is_on(states))

    def test_turning_on_skips_an_agent_that_is_already_loaded(self):
        fake = FakeLaunchctl(loaded={"test.lookout.helper"})
        agents.set_on(self.watch, True, runner=fake, sleep=no_sleep)
        self.assertEqual(fake.verbs("bootstrap"), ["test.lookout.poll"])

    def test_turning_on_an_uninstalled_job_enables_it_and_names_the_install_command(self):
        fake = FakeLaunchctl()
        fake.disabled = {"test.lookout.solo"}
        with self.assertRaises(agents.JobError) as err:
            agents.set_on(self.solo, True, runner=fake, sleep=no_sleep)
        self.assertIn("lookout install solo", str(err.exception))
        self.assertEqual(fake.disabled, set())  # so that install command can load it
        self.assertEqual(fake.verbs("bootstrap"), [])


class InstallTest(AgentCase):
    def test_a_job_installs_all_its_agents_with_real_paths_and_starts_them_enabled(self):
        fake = FakeLaunchctl()
        fake.disabled = set(WATCH)  # turned off on the page earlier
        plists = self.install(self.watch, fake)
        self.assertEqual(plists, [self.launch_agents / f"{label}.plist" for label in
                                  ("test.lookout.helper", "test.lookout.poll")])
        poll = self.plist("test.lookout.poll")
        self.assertEqual(poll["ProgramArguments"], [str(self.repo / ".venv/bin/python"), "-I", "scripts/watch.py",
                                                    "poll"])
        self.assertEqual(poll["WorkingDirectory"], str(self.repo))
        self.assertEqual(fake.disabled, set())
        self.assertEqual(fake.loaded, WATCH)
        self.assertEqual(fake.verbs("bootstrap"), ["test.lookout.helper", "test.lookout.poll"])
        self.assertTrue((self.repo / "tmp/helper").is_dir())  # the log folders, which launchd won't create

    def test_reinstalling_waits_for_the_old_copy_to_exit_before_starting(self):
        fake = SlowExit(loaded=WATCH)
        self.install(self.watch, fake)
        self.assertEqual(fake.early_bootstraps, [])
        self.assertEqual(fake.loaded, WATCH)

    def test_off_writes_the_plists_and_leaves_the_agents_disabled_and_unloaded(self):
        fake = FakeLaunchctl()
        self.install(self.watch, fake, start=False)
        self.assertTrue(all((self.launch_agents / f"{label}.plist").exists() for label in WATCH))
        self.assertEqual(fake.disabled, WATCH)
        self.assertEqual(fake.loaded, set())
        self.assertEqual(fake.verbs("bootstrap"), [])

    def test_a_failed_bootstrap_is_reported_with_launchds_reason(self):
        class Refuses(FakeLaunchctl):
            def __call__(self, *args):
                if args[1] == "bootstrap":
                    return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5: Input/output error")
                return super().__call__(*args)

        with self.assertRaisesRegex(agents.JobError, "couldn't start test.lookout.helper: Bootstrap failed"):
            self.install(self.watch, Refuses())

    def test_installing_off_fails_loudly_when_launchd_wont_disable_so_nothing_starts_at_next_login(self):
        class WontDisable(FakeLaunchctl):
            def __call__(self, *args):
                if args[1] == "disable":
                    return subprocess.CompletedProcess(args, 1, "", "Could not disable")
                return super().__call__(*args)

        with self.assertRaisesRegex(agents.JobError, "couldn't keep test.lookout.helper off: Could not disable"):
            self.install(self.watch, WontDisable(), start=False)

    def test_uninstall_stops_the_last_agent_first_and_removes_the_plists(self):
        fake = SlowExit(loaded=WATCH)
        self.install(self.watch, FakeLaunchctl())
        agents.uninstall(self.watch, runner=fake, sleep=no_sleep)
        self.assertEqual(fake.verbs("bootout"), ["test.lookout.poll", "test.lookout.helper"])
        self.assertEqual(fake.loaded, set())
        self.assertEqual(list(self.launch_agents.glob("*.plist")), [])


class RefusalTest(AgentCase):
    """A broken config must never stop a running agent: every refusal comes before the first launchctl call."""

    def refused(self, job=None, pattern=""):
        fake = FakeLaunchctl(loaded=WATCH)
        with self.assertRaisesRegex(agents.JobError, pattern):
            self.install(job or self.watch, fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.loaded, WATCH)
        self.assertFalse(self.launch_agents.exists())

    def test_a_failing_preflight_names_the_job_and_its_last_line_and_shows_the_rest(self):
        self.preflight.return_value = completed(1, "checking\n", "starting\nset the Gmail address in config.json\n\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.refused(pattern="^watch preflight failed: set the Gmail address in config.json$")
        self.assertEqual(out.getvalue(), "checking\n")
        self.assertIn("starting", err.getvalue())
        args, kwargs = self.preflight.call_args
        self.assertEqual(args[0], [str(self.repo / ".venv/bin/python"), "-I", "scripts/watch.py", "preflight"])
        self.assertEqual(kwargs["cwd"], str(self.repo))

    def test_a_preflight_that_cant_be_run_is_a_refusal_not_a_traceback(self):
        self.preflight.side_effect = FileNotFoundError(2, "No such file or directory")
        self.refused(pattern="^watch preflight couldn't run .*No such file")

    def test_a_missing_push_token_lists_what_to_store(self):
        keychain.exists.side_effect = lambda service: service != "pushover-token-demo"
        self.refused(pattern=r"(?s)missing pushover-token-demo.*security add-generic-password -U -a \"\$USER\" "
                             r"-s pushover-token-demo -w")
        self.preflight.assert_not_called()

    def test_a_push_secret_anyone_else_can_read_refuses_with_the_fix(self):
        keychain.exists.side_effect = keychain.SecretError("x must be private to you; fix it with: chmod 600 x")
        self.refused(pattern="watch pushes with the demo app, but x must be private to you; fix it with: chmod 600 x")

    def test_a_missing_venv_python_names_the_command_that_builds_it(self):
        (self.repo / ".venv/bin/python").unlink()
        self.refused(pattern="python is missing.*uv venv --managed-python --python 3.9")

    def test_a_linked_worktree_is_refused(self):
        (self.repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        self.refused(pattern="linked git worktree")

    def test_a_job_that_does_not_use_the_venv_python_installs_without_it(self):
        (self.repo / ".venv/bin/python").unlink()
        fake = FakeLaunchctl()
        self.install(self.solo, fake)
        self.assertEqual(fake.loaded, {"test.lookout.solo"})


class RenderTest(AgentCase):
    def test_a_keep_alive_agent_has_absolute_paths_its_env_over_the_default_path_and_its_throttle(self):
        info = plistlib.loads(launchd.render(self.watch.agent("helper")))
        self.assertEqual(info["Label"], "test.lookout.helper")
        self.assertEqual(info["ProgramArguments"], [str(self.repo / "tmp/helper/bin/serve"), "--port", "8101"])
        self.assertEqual(info["WorkingDirectory"], str(self.repo))
        self.assertEqual(info["EnvironmentVariables"]["PATH"], "/usr/bin:/bin")  # the agent's own PATH wins
        self.assertEqual(info["EnvironmentVariables"]["HOME_DIR"], str(Path.home()))
        self.assertTrue(info["RunAtLoad"])
        self.assertIs(info["KeepAlive"], True)
        self.assertNotIn("StartInterval", info)
        self.assertEqual(info["ThrottleInterval"], 60)
        log = str(self.repo / "tmp/helper/serve.log")
        self.assertEqual((info["StandardOutPath"], info["StandardErrorPath"]), (log, log))
        self.assertIn("&", log)

    def test_an_interval_agent_gets_the_default_path_and_no_keep_alive_or_throttle(self):
        info = plistlib.loads(launchd.render(self.watch.agent("poll")))
        self.assertEqual(info["ProgramArguments"][0], str(self.repo / ".venv/bin/python"))
        self.assertEqual(info["StartInterval"], 120)
        self.assertNotIn("KeepAlive", info)
        self.assertNotIn("ThrottleInterval", info)
        self.assertEqual(info["EnvironmentVariables"], {"PATH": manifest.DEFAULT_PATH})

    def test_install_hint_writes_the_home_folder_as_a_tilde_and_quotes_the_rest(self):
        home = Path.home()
        with mock.patch.object(Path, "home", return_value=self.dir):
            self.assertEqual(agents.install_hint(self.watch), f"cd ~/'{self.repo.name}' && .venv/bin/lookout "
                                                              "install watch")
        with mock.patch.object(Path, "home", return_value=home):
            self.assertEqual(agents.install_hint(self.watch),
                             f"cd '{self.repo}' && .venv/bin/lookout install watch")


class GroupedJobTest(AgentCase):
    def setUp(self):
        super().setUp()
        self.install_plists()
        (self.launch_agents / "test.lookout.solo.plist").write_text("")

    def stops(self, fake):
        return [call for call in fake.calls if call[-2:] == ("proxy", "stop")]

    def test_a_jobs_agents_go_off_and_on_together(self):
        fake = FakeLaunchctl(loaded=WATCH)
        self.assertFalse(agents.is_on(agents.set_on(self.watch, False, runner=fake, sleep=no_sleep)))
        self.assertEqual((fake.disabled, fake.loaded), (WATCH, set()))
        self.assertTrue(agents.is_on(agents.set_on(self.watch, True, runner=fake, sleep=no_sleep)))
        self.assertEqual((fake.disabled, fake.loaded), (set(), WATCH))

    def test_turning_a_job_off_also_runs_its_after_off_command_once_and_on_leaves_it_be(self):
        fake = FakeLaunchctl(loaded={"test.lookout.solo"})
        agents.set_on(self.solo, False, runner=fake, sleep=no_sleep)
        stops = self.stops(fake)
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0][0], str(self.repo / "node_modules/.bin/portless"))
        self.assertEqual(fake.loaded, set())
        agents.set_on(self.solo, True, runner=fake, sleep=no_sleep)
        self.assertEqual(len(self.stops(fake)), 1)

    def test_an_after_off_command_that_fails_is_reported_with_the_job_still_off(self):
        class StopFails(FakeLaunchctl):
            def __call__(self, *args):
                if args[-2:] == ("proxy", "stop"):
                    return subprocess.CompletedProcess(args, 1, "", "permission denied")
                return super().__call__(*args)

        fake = StopFails(loaded={"test.lookout.solo"})
        with self.assertRaisesRegex(agents.JobError, "Solo is off, but portless proxy stop failed: permission denied"):
            agents.set_on(self.solo, False, runner=fake, sleep=no_sleep)
        self.assertEqual(fake.disabled, {"test.lookout.solo"})
        self.assertEqual(fake.loaded, set())

    def test_a_disable_that_fails_is_an_error_so_the_job_never_comes_back_at_login(self):
        class DisableFails(FakeLaunchctl):
            def __call__(self, *args):
                if args[1] == "disable":
                    return subprocess.CompletedProcess(args, 1, "", "denied")
                return super().__call__(*args)

        with self.assertRaisesRegex(agents.JobError, "couldn't disable test.lookout.poll, so it would come back"):
            agents.set_on(self.watch, False, runner=DisableFails(loaded=WATCH), sleep=no_sleep)

    def test_status_reports_each_agent_from_its_plist_and_launchd(self):
        self.install(self.watch, FakeLaunchctl())
        fake = FakeLaunchctl(loaded={"test.lookout.poll"})
        helper, poll = agents.statuses(self.watch, fake)
        self.assertEqual((helper["installed"], helper["loaded"], helper["keep_alive"]), (True, False, True))
        self.assertEqual((poll["loaded"], poll["interval_s"], poll["runs"], poll["last_exit"]),
                         (True, 120, 12, "5"))

    def test_tail_reads_the_end_of_a_log_and_nothing_from_a_missing_one(self):
        log = self.repo / "tmp/raceiq.log"
        log.parent.mkdir(exist_ok=True)
        log.write_text("".join(f"line {i}\n" for i in range(100)))
        self.assertEqual(agents.tail(log, 3), ["line 97", "line 98", "line 99"])
        self.assertEqual(agents.tail(self.repo / "tmp/none.log"), [])


if __name__ == "__main__":
    unittest.main()
