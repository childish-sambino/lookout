"""Tests for lookout.keychain's file backend and the `lookout secret` command. The real Keychain and the real
~/.config/lookout are never touched."""

import contextlib
import io
import os
import pathlib
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lookout import cli, keychain, machine
from support import pin


class SecretsCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.config = pin(self, "linux", self.dir / "config")
        self.secrets = self.config / "secrets"


class FileBackendTest(SecretsCase):
    def test_a_stored_secret_round_trips_in_a_private_folder_and_file_with_no_temp_file_left(self):
        keychain.store("pushover-user", "u-123\n")
        self.assertEqual(keychain.secret("pushover-user"), "u-123")
        self.assertEqual(stat.S_IMODE(os.stat(self.secrets).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.secrets / "pushover-user").st_mode), 0o600)
        self.assertEqual(os.listdir(self.secrets), ["pushover-user"])
        self.assertTrue(keychain.exists("pushover-user"))
        self.assertFalse(keychain.exists("pushover-token-demo"))

    def test_storing_again_replaces_the_value_and_the_cached_read(self):
        keychain.store("api-key", "one")
        self.assertEqual(keychain.secret("api-key"), "one")
        keychain.store("api-key", "two")
        self.assertEqual(keychain.secret("api-key"), "two")

    def test_a_file_anyone_else_can_read_is_refused_without_showing_its_value(self):
        keychain.store("api-key", "s3cret-value")
        os.chmod(self.secrets / "api-key", 0o644)
        with self.assertRaises(keychain.SecretError) as caught:
            keychain.secret("api-key")
        self.assertIn("chmod 600", str(caught.exception))
        self.assertNotIn("s3cret-value", str(caught.exception))

    def test_exists_flags_a_file_anyone_else_can_read_without_reading_it(self):
        keychain.store("api-key", "s3cret-value")
        os.chmod(self.secrets / "api-key", 0o640)
        with mock.patch.object(pathlib.Path, "open", side_effect=AssertionError("read")):
            with self.assertRaisesRegex(keychain.SecretError, "chmod 600"):
                keychain.exists("api-key")
        os.chmod(self.secrets / "api-key", 0o600)
        self.assertTrue(keychain.exists("api-key"))

    def test_a_file_owned_by_someone_else_is_refused(self):
        keychain.store("api-key", "s3cret-value")
        with mock.patch.object(keychain.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(keychain.SecretError, "must be private to you"):
                keychain.secret("api-key")

    def test_a_missing_or_empty_secret_names_the_command_that_stores_it(self):
        with self.assertRaises(keychain.SecretError) as caught:
            keychain.secret("duolingo-token-a")
        self.assertIn(".venv/bin/lookout secret set duolingo-token-a", str(caught.exception))
        self.secrets.mkdir(parents=True)
        (self.secrets / "blank").write_text("\n")
        os.chmod(self.secrets / "blank", 0o600)
        with self.assertRaisesRegex(keychain.SecretError, "no secret blank"):
            keychain.secret("blank")

    def test_names_that_could_leave_the_folder_are_refused_everywhere_and_nothing_is_written(self):
        for name in ("../x", "a/b", ".hidden", ""):
            for call in (lambda n: keychain.store(n, "v"), keychain.secret, keychain.exists):
                with self.subTest(name=name), self.assertRaisesRegex(keychain.SecretError, "isn't a secret name"):
                    call(name)
        self.assertFalse(self.secrets.exists() and os.listdir(self.secrets))
        self.assertEqual(os.listdir(self.config) if self.config.exists() else [], [])

    def test_an_empty_value_is_refused(self):
        with self.assertRaises(keychain.SecretError):
            keychain.store("api-key", " \n")
        self.assertFalse(keychain.exists("api-key"))

    def test_a_failed_write_leaves_no_temp_file_and_no_secret(self):
        with mock.patch.object(keychain.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                keychain.store("api-key", "v")
        self.assertEqual(os.listdir(self.secrets), [])

    def test_names_lists_the_matching_stored_secrets_and_skips_temp_files(self):
        for name in ("duolingo-token-a", "duolingo-token-b", "pushover-user"):
            keychain.store(name, "v")
        (self.secrets / ".tmp-abc").write_text("half written")
        self.assertEqual(keychain.names("duolingo-token-"), ["duolingo-token-a", "duolingo-token-b"])
        self.assertEqual(keychain.names(), ["duolingo-token-a", "duolingo-token-b", "pushover-user"])

    def test_the_store_command_and_where_differ_by_platform(self):
        self.assertEqual(keychain.store_hint("api-key"), ".venv/bin/lookout secret set api-key")
        self.assertEqual(keychain.where(), machine.display(self.secrets))
        with mock.patch.object(machine, "PLATFORM", "darwin"):
            self.assertEqual(keychain.store_hint("api-key"),
                             'security add-generic-password -U -a "$USER" -s api-key -w')
            self.assertEqual(keychain.where(), "the Keychain")
            with self.assertRaisesRegex(keychain.SecretError, "security add-generic-password"):
                keychain.store("api-key", "v")


DUMP = """\
keychain: "/Users/example/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    0x00000007 <blob>="duolingo-token-a"
    "acct"<blob>="example"
    "svce"<blob>="duolingo-token-a"
keychain: "/Users/example/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>="example"
    "svce"<blob>="pushover-user"
keychain: "/Users/example/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>="someone-else"
    "svce"<blob>="duolingo-token-b"
keychain: "/Users/example/Library/Keychains/login.keychain-db"
version: 512
class: "inet"
attributes:
    "acct"<blob>="example"
    "svce"<blob>="duolingo-token-c"
keychain: "/Users/example/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>="example"
    "svce"<blob>=0x6475 "du\\000"
"""


class DumpTest(unittest.TestCase):
    def test_only_the_users_generic_passwords_with_a_readable_name_come_back(self):
        self.assertEqual(keychain.parse_dump(DUMP, "example"), ["duolingo-token-a", "pushover-user"])
        self.assertEqual(keychain.parse_dump(DUMP, "example", "duolingo-"), ["duolingo-token-a"])

    def test_names_on_the_mac_runs_dump_keychain_without_asking_for_values(self):
        pin(self, "darwin", Path("/nonexistent"))
        done = mock.Mock(returncode=0, stdout=DUMP.encode())
        with mock.patch.object(keychain.subprocess, "run", return_value=done) as run, \
                mock.patch.object(keychain.getpass, "getuser", return_value="example"):
            self.assertEqual(keychain.names("pushover-"), ["pushover-user"])
        self.assertEqual(run.call_args[0][0], [keychain.SECURITY, "dump-keychain"])


class SecretCommandTest(SecretsCase):
    def run_cli(self, *argv, stdin="", tty=False):
        out, err = io.StringIO(), io.StringIO()
        stream = io.StringIO(stdin)
        stream.isatty = lambda: tty
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(cli.sys, "stdin", stream):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_set_reads_a_piped_value_stores_it_and_never_prints_it(self):
        code, out, err = self.run_cli("secret", "set", "demo", stdin="s3cret\n")
        self.assertEqual(code, 0)
        self.assertEqual(keychain.secret("demo"), "s3cret")
        self.assertIn("stored demo in ", out)
        self.assertNotIn("s3cret", out + err)

    def test_set_prompts_when_stdin_is_a_terminal(self):
        with mock.patch.object(cli.getpass, "getpass", return_value="typed\n") as prompt:
            code, out, err = self.run_cli("secret", "set", "demo", tty=True)
        self.assertEqual(code, 0)
        prompt.assert_called_once_with("demo: ")
        self.assertEqual(keychain.secret("demo"), "typed")
        self.assertNotIn("typed", out + err)

    def test_set_with_nothing_on_stdin_exits_1_and_stores_nothing(self):
        code, out, err = self.run_cli("secret", "set", "demo", stdin="")
        self.assertEqual(code, 1)
        self.assertFalse(keychain.exists("demo"))

    def test_set_on_macos_points_at_the_keychain(self):
        with mock.patch.object(machine, "PLATFORM", "darwin"):
            code, out, err = self.run_cli("secret", "set", "demo", stdin="s3cret\n")
        self.assertEqual(code, 1)
        self.assertIn("security add-generic-password", err)
        self.assertNotIn("s3cret", out + err)

    def test_list_prints_the_names_one_per_line(self):
        for name in ("a-1", "a-2", "b-1"):
            keychain.store(name, "v")
        code, out, err = self.run_cli("secret", "list", "a-")
        self.assertEqual((code, out), (0, "a-1\na-2\n"))


if __name__ == "__main__":
    unittest.main()
