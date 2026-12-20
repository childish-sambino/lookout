"""Tests for lookout.systemd. systemctl and loginctl are faked; the one real-systemd test runs only where
systemd-analyze exists."""

import dataclasses
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lookout import agents, keychain, manifest, systemd
from support import RepoCase, completed, pin

HELPER = "test.lookout.helper"
POLL = "test.lookout.poll"

# `systemctl --user show` for a running keep_alive service, an interval service that last exited 1 with its timer
# active, and a unit that doesn't exist. The properties come in systemd's order, not the requested one.
SHOW = """\
Type=simple
MainPID=4242
ExecMainCode=0
ExecMainStatus=0
Id=test.lookout.helper.service
LoadState=loaded
ActiveState=active
SubState=running
UnitFileState=enabled
ExecMainExitTimestampMonotonic=0

Type=simple
MainPID=0
ExecMainCode=1
ExecMainStatus=1
Id=test.lookout.poll.service
LoadState=loaded
ActiveState=inactive
SubState=dead
UnitFileState=static
ExecMainExitTimestampMonotonic=913884312

Id=test.lookout.poll.timer
LoadState=loaded
ActiveState=active
SubState=waiting
UnitFileState=enabled
MainPID=0
ExecMainCode=0
ExecMainStatus=0
ExecMainExitTimestampMonotonic=0
"""
SHOW_NOT_FOUND = """\
Id=test.lookout.helper.service
LoadState=not-found
ActiveState=inactive
SubState=dead
UnitFileState=
MainPID=0
ExecMainCode=0
ExecMainStatus=0
ExecMainExitTimestampMonotonic=0
"""


class FakeSystemctl:
    """Records systemctl and loginctl calls and keeps which units are active and enabled. `linger` is what
    `loginctl show-user` reports; enable-linger turns it on unless `linger_fails`."""

    def __init__(self, active=(), enabled=(), linger="yes", linger_fails=False, manager_up=True):
        self.active = set(active)
        self.enabled = set(enabled)
        self.linger = linger
        self.linger_fails = linger_fails
        self.manager_up = manager_up
        self.exec_info = {}  # unit name -> overrides for its show properties
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "loginctl":
            return self.loginctl(args)
        verb, units = args[2], [a for a in args[3:] if not a.startswith("--")]
        flags = [a for a in args[3:] if a.startswith("--")]
        out = ""
        code, err = 0, ""
        if verb == "enable":
            self.enabled.update(units)
            if "--now" in flags:
                self.active.update(units)
        elif verb == "disable":
            self.enabled.difference_update(units)
            if "--now" in flags:
                self.active.difference_update(units)
        elif verb == "stop":
            self.active.difference_update(units)
        elif verb == "show-environment":
            if not self.manager_up:
                code, err = 1, "Failed to connect to bus: No medium found"
        elif verb == "show":
            out = "\n".join(self.show_block(unit) for unit in units)
        return subprocess.CompletedProcess(args, code, out, err)

    def loginctl(self, args):
        if args[1] == "show-user":
            return subprocess.CompletedProcess(args, 0, self.linger + "\n", "")
        if args[1] == "enable-linger":
            if self.linger_fails:
                return subprocess.CompletedProcess(args, 1, "", "Interactive authentication required.")
            self.linger = "yes"
        return subprocess.CompletedProcess(args, 0, "", "")

    def show_block(self, unit):
        loaded = (systemd.UNITS / unit).exists()
        props = {"Id": unit, "LoadState": "loaded" if loaded else "not-found",
                 "ActiveState": "active" if unit in self.active else "inactive",
                 "SubState": "running" if unit in self.active and unit.endswith(".service") else "dead",
                 "UnitFileState": "enabled" if unit in self.enabled else "disabled",
                 "MainPID": "4242" if unit in self.active and unit.endswith(".service") else "0",
                 "ExecMainCode": "0", "ExecMainStatus": "0", "ExecMainExitTimestampMonotonic": "0"}
        props.update(self.exec_info.get(unit, {}))
        return "".join(f"{k}={v}\n" for k, v in props.items())

    def verbs(self, verb):
        """The unit names each systemctl call of `verb` named, in order, one per name."""
        return [name for c in self.calls if c[0] == "systemctl" and c[2] == verb
                for name in c[3:] if not name.startswith("--")]

    def calls_of(self, verb):
        return [c[3:] for c in self.calls if c[0] == "systemctl" and c[2] == verb]

    def mutating(self):
        """Every call that changes a unit or the manager."""
        return [c for c in self.calls if c[0] == "loginctl" and c[1] == "enable-linger"
                or c[0] == "systemctl" and c[2] in ("stop", "enable", "disable", "daemon-reload")]


def sections(text):
    """A unit file as {section name: [(key, value), ...]}; comments and blank lines are dropped."""
    out, current = {}, None
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        if line.startswith("["):
            current = out.setdefault(line.strip("[]"), [])
        else:
            key, _, value = line.partition("=")
            current.append((key, value))
    return out


def values(section, key):
    return [v for k, v in section if k == key]


class SystemdCase(RepoCase):
    def setUp(self):
        super().setUp()
        pin(self, "linux", self.config_dir)
        for patcher in (mock.patch.object(keychain, "exists", return_value=True),
                        mock.patch.object(systemd.getpass, "getuser", return_value="jobs")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manifest = manifest.load(self.repo)
        self.watch = self.manifest.jobs["watch"]
        self.solo = self.manifest.jobs["solo"]
        self.preflight = mock.Mock(return_value=completed())

    def install(self, job, runner, **kwargs):
        return agents.install(job, runner=runner, sleep=None, preflight_run=self.preflight, **kwargs)

    def unit(self, name):
        return (self.units / name).read_text()

    def with_agent(self, job, name, **changes):
        """The job with one agent's fields replaced."""
        return dataclasses.replace(job, agents=tuple(dataclasses.replace(a, **changes) if a.name == name else a
                                                     for a in job.agents))


class RenderTest(SystemdCase):
    def test_a_keep_alive_service_quotes_its_command_and_restarts_forever_without_a_timer(self):
        files = systemd.render(self.watch.agent("helper"))
        self.assertEqual(list(files), [self.units / f"{HELPER}.service"])
        unit = sections(files[self.units / f"{HELPER}.service"])
        self.assertEqual(values(unit["Unit"], "StartLimitIntervalSec"), ["0"])
        service = unit["Service"]
        self.assertEqual(values(service, "ExecStart"), [f'"{self.repo}/tmp/helper/bin/serve" "--port" "8101"'])
        self.assertIn("&", str(self.repo))
        self.assertIn(" ", str(self.repo))
        self.assertEqual(values(service, "WorkingDirectory"), [str(self.repo)])
        log = str(self.repo / "tmp/helper/serve.log")
        self.assertEqual(values(service, "StandardOutput"), [f"append:{log}"])
        self.assertEqual(values(service, "StandardError"), [f"append:{log}"])
        # The agent's own PATH replaces the default, and its other variables follow it.
        self.assertEqual(values(service, "Environment"),
                         ['"PATH=/usr/bin:/bin"', f'"HOME_DIR={Path.home()}"', f'"DATA={self.repo}/tmp/helper/data"'])
        self.assertEqual((values(service, "Restart"), values(service, "RestartSec")), (["always"], ["60"]))
        self.assertEqual(values(unit["Install"], "WantedBy"), ["default.target"])

    def test_a_keep_alive_service_without_a_throttle_waits_launchds_default_before_restarting(self):
        agent = dataclasses.replace(self.watch.agent("helper"), throttle=None)
        service = sections(systemd.render(agent)[self.units / f"{HELPER}.service"])["Service"]
        self.assertEqual(values(service, "RestartSec"), [str(systemd.DEFAULT_THROTTLE)])

    def test_an_interval_agent_is_a_plain_service_started_by_a_timer_that_also_fires_at_start(self):
        files = systemd.render(self.watch.agent("poll"))
        self.assertEqual(list(files), [self.units / f"{POLL}.service", self.units / f"{POLL}.timer"])
        unit = sections(files[self.units / f"{POLL}.service"])
        self.assertNotIn("Install", unit)
        self.assertEqual(values(unit["Service"], "Restart"), [])
        self.assertEqual(values(unit["Unit"], "StartLimitIntervalSec"), [])
        self.assertEqual(values(unit["Service"], "Environment"), [f'"PATH={manifest.DEFAULT_PATH}"'])
        timer = sections(files[self.units / f"{POLL}.timer"])
        self.assertEqual(timer["Timer"], [("OnActiveSec", "1s"), ("OnUnitActiveSec", "120s"),
                                          ("AccuracySec", "1s")])
        self.assertEqual(values(timer["Install"], "WantedBy"), ["timers.target"])

    def test_quote_escapes_what_systemd_would_expand(self):
        self.assertEqual(systemd.quote('a b%c$d"e\\f'), '"a b%%c$$d\\"e\\\\f"')

    def test_what_a_unit_cant_carry_is_refused_and_an_install_with_any_of_it_changes_nothing(self):
        helper = self.watch.agent("helper")
        cases = {
            "a newline in an argument": self.with_agent(self.watch, "helper", command=helper.command + ("a\nb",)),
            "a lone semicolon": self.with_agent(self.watch, "helper", command=helper.command + (";",)),
            "a quote in the executable": self.with_agent(self.watch, "helper", command=('/opt/a"b/serve',)),
            "a single quote in the executable": self.with_agent(self.watch, "helper", command=("/opt/a'b/serve",)),
            "a backslash in the executable": self.with_agent(self.watch, "helper", command=("/opt/a\\b/serve",)),
            "a bad environment name": self.with_agent(self.watch, "helper", env={"BAD-KEY": "x"}),
            "a control character in a value": self.with_agent(self.watch, "helper", env={"A": "x\x01"}),
            "a label systemd can't name": self.with_agent(self.watch, "helper", label="has space"),
        }
        for name, job in cases.items():
            with self.subTest(name):
                fake = FakeSystemctl(active={f"{HELPER}.service"})
                with self.assertRaises(agents.JobError):
                    self.install(job, fake)
                self.assertEqual(fake.mutating(), [])
                self.assertEqual(fake.active, {f"{HELPER}.service"})
                self.assertFalse(self.units.exists())

    def test_a_semicolon_inside_an_argument_is_fine(self):
        helper = self.watch.agent("helper")
        agent = dataclasses.replace(helper, command=helper.command + ("a;b",))
        text = systemd.render(agent)[self.units / f"{HELPER}.service"]
        self.assertIn('"a;b"', text)


class InstallTest(SystemdCase):
    def test_a_job_installs_its_units_in_listed_order_enabling_each_after_a_reload(self):
        fake = FakeSystemctl()
        written = self.install(self.watch, fake)
        self.assertEqual(written, [self.units / f"{HELPER}.service", self.units / f"{POLL}.service",
                                   self.units / f"{POLL}.timer"])
        self.assertEqual(fake.verbs("enable"), [f"{HELPER}.service", f"{POLL}.timer"])
        self.assertTrue(all("--now" in c for c in fake.calls_of("enable")))
        sequence = [c[2] for c in fake.calls if c[0] == "systemctl" and c[2] in ("daemon-reload", "enable")]
        self.assertEqual(sequence, ["daemon-reload", "enable", "daemon-reload", "enable"])
        self.assertEqual(fake.enabled, {f"{HELPER}.service", f"{POLL}.timer"})
        self.assertEqual(fake.active, {f"{HELPER}.service", f"{POLL}.timer"})
        self.assertTrue((self.repo / "tmp/helper").is_dir())  # the log folders, which systemd won't create
        self.assertTrue((self.repo / "tmp/watch").is_dir())

    def test_a_running_copy_is_stopped_timer_first_before_its_units_are_written(self):
        fake = FakeSystemctl(active={f"{POLL}.timer", f"{POLL}.service"})
        self.install(self.watch, fake)
        stops = [c[3] for c in fake.calls if c[0] == "systemctl" and c[2] == "stop"]
        self.assertEqual(stops, [f"{HELPER}.timer", f"{HELPER}.service", f"{POLL}.timer", f"{POLL}.service"])

    def test_off_writes_the_units_and_leaves_them_disabled_and_stopped(self):
        fake = FakeSystemctl()
        self.install(self.watch, fake, start=False)
        self.assertTrue(all((self.units / name).exists() for name in
                            (f"{HELPER}.service", f"{POLL}.service", f"{POLL}.timer")))
        self.assertEqual(fake.verbs("disable"), [f"{HELPER}.service", f"{POLL}.timer"])
        self.assertEqual((fake.enabled, fake.active, fake.verbs("enable")), (set(), set(), []))

    def test_a_failed_start_is_reported_with_systemds_reason(self):
        class Refuses(FakeSystemctl):
            def __call__(self, *args):
                if args[0] == "systemctl" and args[2] == "enable":
                    return subprocess.CompletedProcess(args, 1, "", "Failed to enable unit: Access denied")
                return super().__call__(*args)

        with self.assertRaisesRegex(agents.JobError, f"couldn't start {HELPER}: Failed to enable unit"):
            self.install(self.watch, Refuses())

    def test_installing_off_fails_loudly_when_systemd_wont_disable(self):
        class WontDisable(FakeSystemctl):
            def __call__(self, *args):
                if args[0] == "systemctl" and args[2] == "disable":
                    return subprocess.CompletedProcess(args, 1, "", "denied")
                return super().__call__(*args)

        with self.assertRaisesRegex(agents.JobError, f"couldn't keep {HELPER} off: denied"):
            self.install(self.watch, WontDisable(), start=False)

    def test_an_agent_that_became_keep_alive_loses_its_old_timer(self):
        self.install(self.solo, FakeSystemctl())
        interval = self.with_agent(self.solo, "solo", keep_alive=False, interval=30)
        self.install(interval, FakeSystemctl())
        label = "test.lookout.solo"
        self.assertTrue((self.units / f"{label}.timer").exists())
        fake = FakeSystemctl()
        self.install(self.solo, fake)
        self.assertFalse((self.units / f"{label}.timer").exists())
        self.assertEqual(fake.verbs("disable"), [f"{label}.timer"])

    def test_an_agent_that_became_an_interval_agent_loses_its_old_boot_start(self):
        self.install(self.solo, FakeSystemctl())
        interval = self.with_agent(self.solo, "solo", keep_alive=False, interval=30)
        fake = FakeSystemctl()
        self.install(interval, fake)
        self.assertEqual(fake.verbs("disable"), ["test.lookout.solo.service"])

    def test_uninstall_stops_the_last_agent_first_and_removes_every_unit_after_one_reload(self):
        self.install(self.watch, FakeSystemctl())
        fake = FakeSystemctl(active={f"{HELPER}.service", f"{POLL}.timer"})
        agents.uninstall(self.watch, runner=fake)
        self.assertEqual(fake.verbs("disable"), [f"{POLL}.timer", f"{HELPER}.service"])
        self.assertTrue(all("--now" in c for c in fake.calls_of("disable")))
        self.assertEqual(fake.verbs("stop"), [f"{POLL}.service"])
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertEqual(len(fake.calls_of("daemon-reload")), 1)
        self.assertEqual(fake.verbs("reset-failed"), [f"{HELPER}.service", f"{POLL}.service"])


class RefusalTest(SystemdCase):
    """A broken box must never stop a running agent: every refusal comes before the first stop or write."""

    def test_lingering_that_stays_off_refuses_before_anything_changes(self):
        fake = FakeSystemctl(active={f"{HELPER}.service"}, linger="no", linger_fails=True)
        with self.assertRaisesRegex(agents.JobError, "sudo loginctl enable-linger jobs"):
            self.install(self.watch, fake)
        self.assertEqual([c for c in fake.mutating() if c[0] != "loginctl"], [])
        self.assertEqual(fake.active, {f"{HELPER}.service"})
        self.assertFalse(self.units.exists())

    def test_lingering_that_the_user_can_turn_on_is_turned_on_and_the_install_goes_ahead(self):
        fake = FakeSystemctl(linger="no")
        self.install(self.watch, fake)
        self.assertEqual(fake.linger, "yes")
        self.assertEqual([c[1:] for c in fake.calls if c[0] == "loginctl" and c[1] == "enable-linger"],
                         [("enable-linger", "jobs")])
        self.assertEqual(fake.verbs("enable"), [f"{HELPER}.service", f"{POLL}.timer"])

    def test_a_user_manager_that_cant_be_reached_refuses_with_its_reason(self):
        fake = FakeSystemctl(manager_up=False)
        with self.assertRaisesRegex(agents.JobError, "can't reach the systemd user manager: Failed to connect"):
            self.install(self.watch, fake)
        self.assertEqual([c for c in fake.mutating()], [])
        self.assertFalse(self.units.exists())


class MissingSystemdTest(SystemdCase):
    def test_a_machine_without_systemctl_refuses_with_a_message_not_a_traceback_and_writes_nothing(self):
        with mock.patch.object(systemd.subprocess, "run", side_effect=FileNotFoundError(2, "No such file")):
            with self.assertRaisesRegex(agents.JobError, "systemd isn't available on this machine: loginctl"):
                agents.install(self.watch, sleep=None, preflight_run=self.preflight)
            self.assertFalse(self.units.exists())
            self.install(self.watch, FakeSystemctl())  # so a switch has something to switch
            with self.assertRaisesRegex(agents.JobError, "systemd isn't available on this machine: systemctl"):
                agents.set_on(self.watch, False)
            self.assertFalse(any(s["loaded"] for s in agents.statuses(self.watch)))  # the page and list still load


class SwitchTest(SystemdCase):
    def setUp(self):
        super().setUp()
        self.install(self.watch, FakeSystemctl())

    def test_off_disables_the_last_agent_first_stops_a_run_in_progress_and_runs_after_off_once(self):
        self.install(self.solo, FakeSystemctl())
        fake = FakeSystemctl(active={f"{HELPER}.service", f"{POLL}.timer", f"{POLL}.service"})
        agents.set_on(self.watch, False, runner=fake, sleep=None)
        self.assertEqual(fake.verbs("disable"), [f"{POLL}.timer", f"{HELPER}.service"])
        self.assertTrue(all("--now" in c for c in fake.calls_of("disable")))
        self.assertEqual(fake.verbs("stop"), [f"{POLL}.service"])
        self.assertEqual(fake.active, set())

        fake = FakeSystemctl(active={"test.lookout.solo.service"})
        agents.set_on(self.solo, False, runner=fake, sleep=None)
        stops = [c for c in fake.calls if c[-2:] == ("proxy", "stop")]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0][1], str(self.repo / "node_modules/.bin/portless"))
        agents.set_on(self.solo, True, runner=fake, sleep=None)
        self.assertEqual(len([c for c in fake.calls if c[-2:] == ("proxy", "stop")]), 1)

    def test_on_enables_the_first_listed_agent_before_the_one_that_needs_it(self):
        fake = FakeSystemctl()
        states = agents.set_on(self.watch, True, runner=fake, sleep=None)
        self.assertEqual(fake.verbs("enable"), [f"{HELPER}.service", f"{POLL}.timer"])
        self.assertTrue(agents.is_on(states))

    def test_on_for_an_uninstalled_job_names_the_install_command_and_enables_nothing(self):
        fake = FakeSystemctl()
        with self.assertRaises(agents.JobError) as err:
            agents.set_on(self.solo, True, runner=fake, sleep=None)
        self.assertIn("lookout install solo", str(err.exception))
        self.assertEqual(fake.verbs("enable"), [])
        self.assertEqual(fake.calls, [])

    def test_a_disable_that_fails_is_an_error_so_the_job_never_comes_back_after_a_reboot(self):
        class DisableFails(FakeSystemctl):
            def __call__(self, *args):
                if args[0] == "systemctl" and args[2] == "disable":
                    return subprocess.CompletedProcess(args, 1, "", "denied")
                return super().__call__(*args)

        with self.assertRaisesRegex(agents.JobError, f"couldn't disable {POLL}, so it would come back"):
            agents.set_on(self.watch, False, runner=DisableFails(), sleep=None)


class StatusTest(SystemdCase):
    def setUp(self):
        super().setUp()
        self.install(self.watch, FakeSystemctl())

    def runner(self, text, code=0):
        return mock.Mock(return_value=subprocess.CompletedProcess([], code, text, ""))

    def test_the_running_service_and_the_idle_one_are_read_from_one_show_call(self):
        runner = self.runner(SHOW)
        helper, poll = systemd.statuses(self.watch, runner)
        self.assertEqual(runner.call_count, 1)
        args = runner.call_args[0]
        self.assertEqual(args[:3], ("systemctl", "--user", "show"))
        self.assertEqual(args[4:], (f"{HELPER}.service", f"{POLL}.service", f"{POLL}.timer"))
        self.assertEqual((helper["installed"], helper["disabled"], helper["loaded"], helper["keep_alive"]),
                         (True, False, True, True))
        self.assertEqual((helper["state"], helper["pid"], helper["last_exit"]), ("running", 4242, "(never exited)"))
        self.assertEqual((poll["loaded"], poll["disabled"], poll["interval_s"], poll["keep_alive"]),
                         (True, False, 120, False))
        self.assertEqual((poll["state"], poll["last_exit"]), ("not running", "1"))
        self.assertNotIn("pid", poll)

    def test_a_unit_systemd_doesnt_know_is_not_loaded_and_has_no_state(self):
        helper = systemd.statuses(self.watch, self.runner(SHOW_NOT_FOUND))[0]
        self.assertEqual((helper["loaded"], helper["disabled"]), (False, True))
        self.assertNotIn("state", helper)
        shutil.rmtree(self.units)
        helper = systemd.statuses(self.watch, self.runner(SHOW_NOT_FOUND))[0]
        self.assertEqual((helper["installed"], helper["loaded"], helper["disabled"]), (False, False, False))

    def test_a_show_that_fails_reports_every_agent_not_loaded(self):
        states = systemd.statuses(self.watch, self.runner("", code=1))
        self.assertEqual([(s["installed"], s["loaded"]) for s in states], [(True, False), (True, False)])

    def test_a_service_killed_by_a_signal_reports_it(self):
        text = SHOW.replace("ExecMainCode=1\nExecMainStatus=1", "ExecMainCode=2\nExecMainStatus=9")
        self.assertEqual(systemd.statuses(self.watch, self.runner(text))[1]["last_exit"], "signal 9")

    def test_a_keep_alive_service_that_systemd_keeps_restarting_reports_it_in_place_of_never_exited(self):
        text = SHOW.replace("Type=simple\nMainPID=4242", "Type=simple\nNRestarts=3\nMainPID=4242", 1)
        helper, poll = systemd.statuses(self.watch, self.runner(text))
        self.assertEqual(helper["last_exit"], "restarted 3 times")
        self.assertEqual(poll["last_exit"], "1")  # an interval agent's own exit code is untouched
        once = text.replace("NRestarts=3", "NRestarts=1")
        self.assertEqual(systemd.statuses(self.watch, self.runner(once))[0]["last_exit"], "restarted 1 time")
        self.assertEqual(systemd.statuses(self.watch, self.runner(SHOW))[0]["last_exit"], "(never exited)")

    def test_a_fake_systemctl_flow_reports_on_after_install_and_off_after_off(self):
        fake = FakeSystemctl()
        self.install(self.watch, fake)
        self.assertTrue(agents.is_on(agents.statuses(self.watch, fake)))
        self.assertFalse(agents.is_on(agents.set_on(self.watch, False, runner=fake, sleep=None)))


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("systemd-analyze"), "needs systemd-analyze")
class RealSystemdTest(RepoCase):
    def test_the_rendered_units_verify_against_real_systemd(self):
        for name in (".venv/bin/python", "tmp/helper/bin/serve"):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)
        watch = manifest.load(self.repo).jobs["watch"]
        with tempfile.TemporaryDirectory() as out:
            paths = []
            for agent in watch.agents:
                for path, text in systemd.render(agent).items():
                    target = Path(out) / path.name
                    target.write_text(text)
                    paths.append(str(target))
            result = subprocess.run(["systemd-analyze", "--user", "verify"] + paths, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
