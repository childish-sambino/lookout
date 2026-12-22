"""Tests for scripts/bootstrap-debian.sh. It can't run for real here (it needs a Debian server and sudo), so these
check that it parses and that bad input and --help stop before anything that touches the system."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bootstrap-debian.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "bash isn't installed")
class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.touched = self.dir / "touched"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name in ("sudo", "apt-get", "curl", "loginctl", "timedatectl", "ufw", "systemctl"):
            stub = bin_dir / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.touched}"\nexit 1\n')
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", HOME=str(self.dir))

    def run_script(self, *args):
        return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True, env=self.env,
                              stdin=subprocess.DEVNULL)

    def test_the_script_parses(self):
        result = subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_help_lists_every_option_and_touches_nothing(self):
        for flag in ("-h", "--help"):
            result = self.run_script(flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            for option in ("--timezone", "--swap", "--reboot-time", "--chromium", "--cloudflared", "--rclone",
                           "--no-harden"):
                self.assertIn(option, result.stdout)
        self.assertFalse(self.touched.exists())
        self.assertFalse((self.dir / ".cache").exists())

    def test_bad_options_are_refused_before_any_command_runs(self):
        for args in (["--bogus"], ["--swap"], ["--swap", "lots"], ["--reboot-time", "25:99"], ["--timezone"]):
            result = self.run_script(*args)
            self.assertNotEqual(result.returncode, 0, args)
            self.assertIn("bootstrap: error:", result.stderr)
        self.assertFalse(self.touched.exists())
        self.assertFalse((self.dir / ".cache").exists())


if __name__ == "__main__":
    unittest.main()
