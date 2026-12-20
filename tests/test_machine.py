"""Tests for lookout.machine: this machine's name, the config file, and which jobs run here."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lookout import machine
from support import pin

HOSTS = """\
name = "mac"

[serve]
allowed_hosts = ["server.example.ts.net"]

[hosts.server]
address = "203.0.113.10"
user = "jobs"
"""


class ConfigCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.config = pin(self, "linux", self.dir / "config")
        self.file = self.config / "config.toml"

    def write(self, text):
        self.config.mkdir(parents=True, exist_ok=True)
        self.file.write_text(text)


class NameTest(ConfigCase):
    def test_with_no_file_a_mac_is_named_mac_and_a_linux_machine_has_no_name(self):
        self.assertIsNone(machine.name())
        with mock.patch.object(machine, "PLATFORM", "darwin"):
            self.assertEqual(machine.name(), "mac")
        self.assertEqual(machine.load(), machine.Config(None, (), {}, ()))

    def test_an_explicit_name_wins(self):
        self.write('name = "pi"\n')
        self.assertEqual(machine.name(), "pi")
        with mock.patch.object(machine, "PLATFORM", "darwin"):
            self.assertEqual(machine.name(), "pi")

    def test_runs_on(self):
        self.assertTrue(machine.runs_on(None, None))
        self.assertFalse(machine.runs_on(("server",), None))
        self.assertFalse(machine.runs_on(("server",), "mac"))
        self.assertTrue(machine.runs_on(("mac", "server"), "mac"))
        self.write('name = "server"\n')
        self.assertTrue(machine.runs_here(("server",)))
        self.assertFalse(machine.runs_here(("mac",)))

    def test_known_hosts_are_this_machine_and_every_target(self):
        self.write(HOSTS)
        self.assertEqual(machine.known_hosts(), {"mac", "server"})


class LoadTest(ConfigCase):
    def test_a_full_file_loads_with_defaults_filled_in(self):
        self.write(HOSTS)
        config = machine.load()
        self.assertEqual((config.name, config.allowed_hosts), ("mac", ("server.example.ts.net",)))
        server = config.targets["server"]
        self.assertEqual((server.address, server.user, server.port, server.workspace), ("203.0.113.10", "jobs", 22,
                                                                                         "workspace"))
        self.assertEqual(server.key, Path(os.path.expanduser("~/.config/lookout/deploy_ed25519")))
        self.assertEqual(machine.allowed_hosts(), ("server.example.ts.net",))
        self.assertEqual(machine.target("server"), server)

    def test_a_workspace_loses_its_tilde_and_an_absolute_one_stays(self):
        for given, expected in (("~/jobs/ws", "jobs/ws"), ("/srv/ws", "/srv/ws"), ("ws", "ws")):
            with self.subTest(given):
                self.write(HOSTS + f'workspace = "{given}"\nkey = "/keys/deploy"\nport = 2222\n')
                server = machine.load().targets["server"]
                self.assertEqual((server.workspace, server.key, server.port), (expected, Path("/keys/deploy"), 2222))

    def test_each_mistake_is_an_error_that_starts_with_the_file_and_names_the_key(self):
        host = '[hosts.server]\naddress = "203.0.113.10"\nuser = "jobs"\n'
        cases = [("a name with a capital and a space", 'name = "Mac Mini"\n', "name"),
                 ("an unknown top-level key", 'colour = "red"\n', "colour"),
                 ("an unknown host key", host + 'passwd = "x"\n', "hosts.server.passwd"),
                 ("a workspace that climbs", host + 'workspace = "../x"\n', "hosts.server.workspace"),
                 ("a workspace with a space", host + 'workspace = "a b"\n', "hosts.server.workspace"),
                 ("no user", '[hosts.server]\naddress = "203.0.113.10"\n', "hosts.server: missing required key 'user'"),
                 ("an IPv6 address", host.replace("203.0.113.10", "::1"), "hosts.server.address"),
                 ("an address that looks like an option", host.replace("203.0.113.10", "-oProxyCommand=x"),
                  "hosts.server.address"),
                 ("a port out of range", host + "port = 70000\n", "hosts.server.port"),
                 ("allowed hosts with a slash", '[serve]\nallowed_hosts = ["a/b"]\n', "serve.allowed_hosts"),
                 ("TOML that doesn't parse", "name = \n", "isn't valid TOML")]
        for label, text, expected in cases:
            with self.subTest(label):
                self.write(text)
                with self.assertRaises(machine.ConfigError) as caught:
                    machine.load()
                self.assertTrue(str(caught.exception).startswith(f"{self.file}: "), str(caught.exception))
                self.assertIn(expected, str(caught.exception))

    def test_a_workspace_part_or_known_host_that_could_pass_as_an_option_or_isnt_a_name_is_refused(self):
        host = '[hosts.server]\naddress = "203.0.113.10"\nuser = "jobs"\n'
        for text, expected in ((host + 'workspace = "-oProxyCommand=x"\n', "hosts.server.workspace"),
                               (host + 'workspace = "a/-b"\n', "hosts.server.workspace"),
                               ('known_hosts = "mac"\n', "known_hosts"), ('known_hosts = ["Mac"]\n', "known_hosts")):
            with self.subTest(text[-30:]):
                self.write(text)
                with self.assertRaisesRegex(machine.ConfigError, expected):
                    machine.load()

    def test_known_hosts_lists_other_machines_a_hosts_list_may_name(self):
        self.write('name = "server"\nknown_hosts = ["mac", "pi"]\n')
        self.assertEqual(machine.known_hosts(), {"server", "mac", "pi"})

    def test_an_unknown_host_names_the_known_ones(self):
        self.write(HOSTS)
        with self.assertRaisesRegex(machine.ConfigError, "no host named 'pi'; the hosts in it are: server"):
            machine.target("pi")


class EnsureNameTest(ConfigCase):
    def test_no_file_gets_the_name_in_a_private_folder(self):
        machine.ensure_name("server")
        self.assertEqual(self.file.read_text(), 'name = "server"\n')
        self.assertEqual(os.stat(self.config).st_mode & 0o777, 0o700)
        self.assertEqual(machine.name(), "server")

    def test_a_file_with_only_a_table_gets_the_line_prepended_and_still_loads(self):
        self.write('[hosts.pi]\naddress = "203.0.113.11"\nuser = "jobs"\n')
        machine.ensure_name("server")
        self.assertTrue(self.file.read_text().startswith('name = "server"\n[hosts.pi]'))
        config = machine.load()
        self.assertEqual((config.name, config.targets["pi"].address), ("server", "203.0.113.11"))

    def test_the_same_name_changes_nothing(self):
        self.write('name = "server"\n')
        before = os.stat(self.file).st_mtime_ns
        machine.ensure_name("server")
        self.assertEqual(os.stat(self.file).st_mtime_ns, before)

    def test_another_name_is_refused_and_the_file_is_left_alone(self):
        self.write('name = "mac"\n# mine\n')
        before = self.file.read_bytes()
        with self.assertRaisesRegex(machine.ConfigError, "this machine is named mac, not server"):
            machine.ensure_name("server")
        self.assertEqual(self.file.read_bytes(), before)


class EnsurePeerTest(ConfigCase):
    def test_a_peer_is_recorded_once_ahead_of_any_table(self):
        self.write('name = "server"\n[hosts.pi]\naddress = "203.0.113.11"\nuser = "jobs"\n')
        machine.ensure_peer("mac")
        self.assertTrue(self.file.read_text().startswith('known_hosts = ["mac"]\nname = "server"\n[hosts.pi]'))
        before = self.file.read_bytes()
        machine.ensure_peer("mac")
        machine.ensure_peer(None)
        machine.ensure_peer("pi")  # a deploy target is already known
        machine.ensure_peer("server")
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(machine.load().known, ("mac",))

    def test_a_list_that_is_already_there_is_extended_in_place_or_left_for_a_person_to_edit(self):
        self.write('name = "server"\nknown_hosts = ["pi"]  \n# mine\n')
        machine.ensure_peer("mac")
        self.assertEqual(self.file.read_text(), 'name = "server"\nknown_hosts = ["pi", "mac"]\n# mine\n')
        self.write('known_hosts = [\n  "pi",\n]\n')
        before = self.file.read_bytes()
        with self.assertRaisesRegex(machine.ConfigError, 'add "mac" to it by hand'):
            machine.ensure_peer("mac")
        self.assertEqual(self.file.read_bytes(), before)

    def test_an_empty_list_is_not_given_a_second_key(self):
        self.write("known_hosts = []\n")
        machine.ensure_peer("mac")
        self.assertEqual(machine.load().known, ("mac",))


if __name__ == "__main__":
    unittest.main()
