"""Tests for lookout.cli. launchctl and the Keychain are faked."""

import contextlib
import io
import subprocess
import unittest
from unittest import mock

from lookout import cli, keychain, launchd, manifest
from support import FIXTURE, RepoCase
from test_agents import FakeLaunchctl


class CliCase(RepoCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(keychain, "exists", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class CheckTest(CliCase):
    def test_a_script_that_was_renamed_is_an_error_and_a_missing_executable_is_a_warning(self):
        errors, warnings = cli.check(manifest.load(self.repo))
        self.assertEqual(errors, [])
        self.assertIn(f"jobs.watch.agents.helper: {self.repo / 'tmp/helper/bin/serve'} doesn't exist yet", warnings)
        self.assertIn("jobs.watch.config: data/watch/config.json doesn't exist yet", warnings)
        self.assertIn(f"panels.rooms.command: {self.repo / 'bin/rooms'} doesn't exist yet", warnings)

        (self.repo / "scripts/watch.py").rename(self.repo / "scripts/watcher.py")
        errors, _ = cli.check(manifest.load(self.repo))
        self.assertEqual(errors, [f"jobs.watch.preflight: scripts/watch.py doesn't exist under {self.repo}",
                                  f"jobs.watch.agents.poll: scripts/watch.py doesn't exist under {self.repo}"])
        code, out, err = self.run_cli("check", "--repo", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("error: jobs.watch.preflight: scripts/watch.py doesn't exist", err)

    def test_a_config_that_is_not_json_and_missing_push_items_are_warnings(self):
        (self.repo / "data/watch").mkdir(parents=True)
        (self.repo / "data/watch/config.json").write_text("{not json")
        keychain.exists.side_effect = lambda service: service == "pushover-user"
        errors, warnings = cli.check(manifest.load(self.repo))
        self.assertEqual(errors, [])
        self.assertIn("jobs.watch.config: data/watch/config.json isn't valid JSON", warnings)
        self.assertTrue(any("pushover-token-demo is missing from the Keychain" in w for w in warnings))
        self.assertFalse(any("pushover-user is missing" in w for w in warnings))

    def test_a_push_secret_anyone_else_can_read_is_a_warning_with_the_fix_not_a_missing_one(self):
        keychain.exists.side_effect = keychain.SecretError("~/.config/lookout/secrets/pushover-user must be private "
                                                           "to you; fix it with: chmod 600 ~/x")
        errors, warnings = cli.check(manifest.load(self.repo))
        self.assertEqual(errors, [])
        self.assertIn("jobs.watch.push_app: ~/.config/lookout/secrets/pushover-user must be private to you; fix it "
                      "with: chmod 600 ~/x", warnings)

    def test_a_manifest_that_does_not_parse_is_one_error_line_and_exit_1(self):
        (self.repo / "jobs.toml").write_text("[repo]\n")
        code, out, err = self.run_cli("check", "--repo", str(self.repo))
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"error: {self.repo / 'jobs.toml'}: repo: missing required key 'label_prefix'\n")


# The fixture with `solo` pinned to the server and `watch`'s preflight dropped (it would run the stand-in python).
SERVER_JOB = FIXTURE.replace('preflight = ["{python}", "-I", "scripts/watch.py", "preflight"]\n', "").replace(
    '[jobs.solo]\ntitle = "Solo"', '[jobs.solo]\ntitle = "Solo"\nhosts = ["server"]')


class HostsTest(CliCase):
    manifest_text = SERVER_JOB

    def setUp(self):
        super().setUp()
        self.fake = FakeLaunchctl()
        for patcher in (mock.patch.object(launchd, "AGENTS", self.launch_agents),
                        mock.patch.object(launchd, "run", self.fake)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_installing_a_job_pinned_to_another_machine_is_refused_before_launchd_is_touched(self):
        code, out, err = self.run_cli("install", "solo", "--repo", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("solo runs on server, and this machine is mac", err)
        self.assertEqual(self.fake.calls, [])

    def test_install_all_installs_what_runs_here_and_skips_the_rest(self):
        code, out, err = self.run_cli("install", "--all", "--repo", str(self.repo))
        self.assertEqual(code, 0, err)
        self.assertIn("skipped solo: runs on server", out)
        self.assertIn("watch is installed and on", out)
        self.assertEqual(self.fake.loaded, {"test.lookout.helper", "test.lookout.poll"})

    def test_install_all_goes_on_after_a_job_fails_and_exits_1(self):
        (self.repo / ".venv/bin/python").unlink()  # watch can't run without its venv
        text = SERVER_JOB.replace('hosts = ["server"]\n', "")
        (self.repo / "jobs.toml").write_text(text)
        code, out, err = self.run_cli("install", "--all", "--repo", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("error: watch: ", err)
        self.assertIn("solo is installed and on", out)

    def test_a_job_and_all_together_or_neither_is_a_usage_error(self):
        for argv in (("install", "watch", "--all"), ("install",)):
            with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                cli.main(list(argv) + ["--repo", str(self.repo)])
            self.assertEqual(caught.exception.code, 2)

    def test_list_marks_a_job_that_runs_elsewhere(self):
        self.fake.loaded = set()
        code, out, err = self.run_cli("list", "--repo", str(self.repo))
        self.assertIn("solo: not installed (runs on server)", out)
        self.assertNotIn("watch: not installed (runs on", out)

    def test_check_warns_about_a_host_nobody_knows_and_a_job_installed_where_it_no_longer_runs(self):
        (self.repo / "jobs.toml").write_text(SERVER_JOB.replace('hosts = ["server"]', 'hosts = ["sever"]'))
        errors, warnings = cli.check(manifest.load(self.repo))
        self.assertEqual(errors, [])
        self.assertIn("jobs.solo.hosts: 'sever' isn't this machine (mac) or a host in ~/.config/lookout/config.toml",
                      warnings)
        self.launch_agents.mkdir()
        (self.launch_agents / "test.lookout.solo.plist").write_text("")
        _, warnings = cli.check(manifest.load(self.repo))
        self.assertIn("jobs.solo: runs on sever but is installed here; remove it with: lookout uninstall solo",
                      warnings)

    def test_check_knows_the_deploy_targets_and_panels_with_hosts_are_checked_too(self):
        (self.config_dir).mkdir()
        (self.config_dir / "config.toml").write_text('[hosts.server]\naddress = "203.0.113.10"\nuser = "jobs"\n')
        text = SERVER_JOB.replace('[panels.rooms]\n', '[panels.rooms]\nhosts = ["mac", "pi"]\n')
        (self.repo / "jobs.toml").write_text(text)
        _, warnings = cli.check(manifest.load(self.repo))
        self.assertEqual([w for w in warnings if ".hosts" in w],
                         ["panels.rooms.hosts: 'pi' isn't this machine (mac) or a host in "
                          "~/.config/lookout/config.toml"])

    def test_a_server_that_was_deployed_to_knows_the_mac_without_a_stub_for_it(self):
        self.config_dir.mkdir()
        (self.config_dir / "config.toml").write_text('name = "server"\n')
        (self.repo / "jobs.toml").write_text(SERVER_JOB.replace('hosts = ["server"]', 'hosts = ["mac"]'))
        _, warnings = cli.check(manifest.load(self.repo))
        self.assertTrue(any("'mac' isn't this machine (server)" in w for w in warnings))
        (self.config_dir / "config.toml").write_text('name = "server"\nknown_hosts = ["mac"]\n')
        _, warnings = cli.check(manifest.load(self.repo))
        self.assertFalse(any(".hosts" in w for w in warnings))

    def test_a_config_that_does_not_parse_is_a_check_error_and_a_command_error(self):
        self.config_dir.mkdir()
        (self.config_dir / "config.toml").write_text('colour = "red"\n')
        errors, _ = cli.check(manifest.load(self.repo))
        self.assertEqual(len(errors), 1)
        self.assertIn("colour", errors[0])
        code, out, err = self.run_cli("list", "--repo", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("unknown key 'colour'", err)


class SecretsAndFilesTest(CliCase):
    manifest_text = FIXTURE.replace('[jobs.solo]\ntitle = "Solo"', '[jobs.solo]\ntitle = "Solo"\n'
                                    'secrets = ["gmail-app-password", "duolingo-token-*", "kept"]\n'
                                    'files = ["data/state.json", "data/kids"]')

    def test_check_warns_for_a_missing_exact_secret_an_unmatched_prefix_and_a_missing_file(self):
        (self.repo / "data/kids").mkdir(parents=True)
        keychain.exists.side_effect = lambda name: name in ("kept", "pushover-user", "pushover-token-demo")
        with mock.patch.object(keychain, "names", return_value=[]) as names:
            errors, warnings = cli.check(manifest.load(self.repo))
        names.assert_called_once_with("duolingo-token-")
        self.assertEqual(errors, [])
        self.assertIn("jobs.solo.secrets: gmail-app-password is missing from the Keychain; store it with: "
                      'security add-generic-password -U -a "$USER" -s gmail-app-password -w', warnings)
        self.assertIn("jobs.solo.secrets: no secret matches duolingo-token-*", warnings)
        self.assertIn("jobs.solo.files: data/state.json doesn't exist here", warnings)
        self.assertFalse(any("kept" in w or "data/kids" in w for w in warnings))

    def test_a_matching_prefix_is_quiet(self):
        with mock.patch.object(keychain, "names", return_value=["duolingo-token-a"]):
            _, warnings = cli.check(manifest.load(self.repo))
        self.assertFalse(any("duolingo" in w for w in warnings))


class CommandTest(CliCase):
    def test_list_shows_each_job_with_launchds_state(self):
        launchctl = mock.Mock(return_value=subprocess.CompletedProcess([], 113, "", ""))
        with mock.patch.object(launchd, "AGENTS", self.launch_agents), mock.patch.object(launchd, "run", launchctl):
            code, out, err = self.run_cli("list", "--repo", str(self.repo))
        self.assertEqual(code, 0)
        self.assertIn("watch: not installed\n  test.lookout.helper: not loaded (not installed)\n", out)
        self.assertIn("panel rooms: Rooms", out)

    def test_an_unknown_job_names_the_ones_there_are(self):
        code, out, err = self.run_cli("install", "nope", "--repo", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("error: ", err)
        self.assertIn("no job named 'nope'; the jobs are: watch, solo", err)

    def test_a_refused_install_exits_1_with_the_reason(self):
        (self.repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        launchctl = mock.Mock()
        with mock.patch.object(launchd, "run", launchctl):
            code, out, err = self.run_cli("install", "solo", "--repo", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("linked git worktree", err)
        launchctl.assert_not_called()

    def test_push_hands_its_flags_to_the_push_command(self):
        code, out, err = self.run_cli("push", "--title", "T", "--message", "M", "--app", "demo", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("dry run, would push for demo", out)


if __name__ == "__main__":
    unittest.main()
