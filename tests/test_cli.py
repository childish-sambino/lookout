"""Tests for lookout.cli. launchctl and the Keychain are faked."""

import contextlib
import io
import subprocess
import unittest
from unittest import mock

from lookout import cli, keychain, launchd, manifest
from support import RepoCase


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
