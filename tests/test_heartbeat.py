"""Tests for lookout.heartbeat. The secret, the network, systemctl, and /proc are faked, so nothing here can ping."""

import contextlib
import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from lookout import agents, cli, heartbeat, joblog, keychain, manifest, systemd
from support import completed, pin

URL = "https://hc.example.com/0b7f6c2e-1111-4222-8333-444455556666"

MEMINFO = """\
MemTotal:        2048000 kB
MemFree:          100000 kB
MemAvailable:    1024000 kB
SwapTotal:       2097152 kB
SwapFree:        2097152 kB
"""

LIST_FAILED = """\
io.example.jobs.poll.service loaded failed failed lookout poll
io.example.jobs.poll.timer   loaded failed failed lookout poll every 60 s
other-thing.service          loaded failed failed not written by lookout
"""


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"OK"


def http_error(code, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError(URL, code, "no", headers, io.BytesIO(b""))


class FakeOpener:
    """Answers each call with the next item: an exception to raise, or None for a 200."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse()


class BodyTests(unittest.TestCase):
    def test_the_report_has_host_uptime_load_disks_memory_swap_and_failed_units(self):
        body = heartbeat.build_body("box", 93784, (0.5, 0.25, 0.1),
                                    [("/", (42.0, 5 * heartbeat.GIB, 12 * heartbeat.GIB, 1)),
                                     ("~", (80.0, 40 * heartbeat.GIB, 50 * heartbeat.GIB, 2))],
                                    heartbeat.parse_meminfo(MEMINFO), ["a.service"])
        self.assertEqual(body.splitlines(), [
            "host: box", "uptime: 1d 2h 3m", "load: 0.50 0.25 0.10",
            "disk /: 42% free, 5.0 GiB of 12.0 GiB", "disk ~: 80% free, 40.0 GiB of 50.0 GiB",
            "memory: 1.0 GiB used of 2.0 GiB, 1.0 GiB available", "swap: 0.0 GiB used of 2.0 GiB",
            "failed units: a.service"])

    def test_problems_lead_the_report(self):
        body = heartbeat.build_body("box", problems=["root disk 8% free", "memory 6% available"])
        self.assertEqual(body.splitlines(), ["problems: root disk 8% free; memory 6% available", "host: box"])

    def test_what_this_machine_cant_report_is_left_out(self):
        self.assertEqual(heartbeat.build_body("box").splitlines(), ["host: box"])

    def test_only_units_lookout_wrote_count_as_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)
            (units / "io.example.jobs.poll.service").write_text(systemd.HEADER + "[Unit]\n")
            (units / "io.example.jobs.poll.timer").write_text(systemd.HEADER + "[Unit]\n")
            (units / "other-thing.service").write_text("[Unit]\nDescription=someone else's\n")
            failed = heartbeat.parse_failed_units(
                LIST_FAILED, lambda name: heartbeat.written_by_lookout(name, units))
        self.assertEqual(failed, ["io.example.jobs.poll.service", "io.example.jobs.poll.timer"])

    def test_gather_reads_proc_and_asks_systemctl_for_failed_user_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, units = Path(tmp) / "proc", Path(tmp) / "units"
            proc.mkdir()
            units.mkdir()
            (proc / "uptime").write_text("93784.12 180000.00\n")
            (proc / "meminfo").write_text(MEMINFO)
            (units / "io.example.jobs.poll.service").write_text(systemd.HEADER + "[Unit]\n")
            calls = []

            def runner(*args):
                calls.append(args)
                return completed(0, LIST_FAILED)
            pin(self, "linux", Path(tmp) / "config")
            with mock.patch.object(systemd, "UNITS", units):
                body, problems = heartbeat.gather(proc, runner, home=Path(tmp), state=Path(tmp) / "state.json", now=0)
        self.assertEqual(calls, [("systemctl", "--user", "list-units", "--failed", "--plain", "--no-legend")])
        self.assertIn("uptime: 1d 2h 3m", body)
        self.assertIn("memory: 1.0 GiB used of 2.0 GiB, 1.0 GiB available", body)
        self.assertIn("failed units: io.example.jobs.poll.service", body.splitlines())
        self.assertNotIn("other-thing", body)

    def test_macos_skips_the_failed_unit_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            pin(self, "darwin", Path(tmp) / "config")
            body, _ = heartbeat.gather(Path(tmp) / "no-proc", runner=mock.Mock(side_effect=AssertionError),
                                       state=Path(tmp) / "state.json", now=0)
        self.assertNotIn("failed units", body)


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pin(self, "linux", Path(tmp.name) / "config")
        self.secrets = {heartbeat.SECRET: URL}
        patcher = mock.patch.object(keychain, "secret", side_effect=self.secret)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.proc = Path(tmp.name)  # no uptime or meminfo here
        self.sleeps = []

    def secret(self, name):
        if name not in self.secrets:
            raise keychain.SecretError(f"no secret {name} in ~/.config/lookout/secrets; store it with: "
                                       f"{keychain.store_hint(name)}")
        return self.secrets[name]

    def run_heartbeat(self, opener, problems=(), **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(heartbeat, "gather", return_value=("host: box", list(problems))):
            try:
                heartbeat.run(opener=opener, sleep=self.sleeps.append, jitter=lambda: 1.0,
                              **{"spread": 0, **kwargs})
                code = 0
            except heartbeat.HeartbeatError as err_:
                joblog.get("heartbeat").error(f"heartbeat: {err_}")
                code = 1
        return code, out.getvalue() + err.getvalue()

    def test_a_ping_posts_the_report_to_the_secret_url(self):
        opener = FakeOpener(None)
        code, output = self.run_heartbeat(opener)
        request = opener.requests[0]
        self.assertEqual((code, request.full_url, request.get_method(), request.data),
                         (0, URL, "POST", b"host: box"))
        self.assertEqual(output, "")

    def test_a_problem_pings_the_fail_url_and_logs_it_without_the_url(self):
        opener = FakeOpener(None, None)
        _, output = self.run_heartbeat(opener, problems=["root disk 8% free", "memory 6% available"])
        self.run_heartbeat(opener)
        self.assertEqual([r.full_url for r in opener.requests], [URL + "/fail", URL])
        self.assertIn("root disk 8% free; memory 6% available", output)
        self.assertNotIn("0b7f6c2e", output)

    def test_a_nearly_full_home_disk_on_another_device_is_reported_but_never_fails_the_check(self):
        root, home = disk(60.0, device=1), disk(1.0, device=2)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(heartbeat, "disk_info", side_effect=lambda path: root if str(path) == "/" else home):
            pin(self, "darwin", Path(tmp) / "config")
            body, problems = heartbeat.gather(Path(tmp) / "no-proc", home=Path(tmp), state=Path(tmp) / "s.json", now=0)
        self.assertIn("disk ~: 1% free, 5.0 GiB of 100.0 GiB", body.splitlines())
        self.assertEqual(problems, [])

    def test_the_fail_url_keeps_the_query_and_a_trailing_slash_is_dropped(self):
        self.assertEqual(heartbeat.ping_url("https://hc.example.com/ping/slug?create=1", True),
                         "https://hc.example.com/ping/slug/fail?create=1")
        self.assertEqual(heartbeat.ping_url("https://hc.example.com/ping/abc/", True),
                         "https://hc.example.com/ping/abc/fail")

    def test_retries_on_the_errors_a_ping_can_recover_from_then_succeeds_and_says_so(self):
        opener = FakeOpener(urllib.error.URLError("temporary failure"), http_error(503), http_error(429, "7"),
                            TimeoutError("timed out"), None)
        code, output = self.run_heartbeat(opener)
        self.assertEqual((code, len(opener.requests)), (0, 5))
        self.assertEqual(self.sleeps, [2, 4, 8, 16])  # the 429's Retry-After of 7 is under its 8 s backoff
        self.assertIn("answered on attempt 5", output)

    def test_http_client_errors_are_retried_like_a_dropped_connection(self):
        opener = FakeOpener(http.client.IncompleteRead(b"par"), http.client.BadStatusLine("\n"), None)
        code, output = self.run_heartbeat(opener)
        self.assertEqual((code, len(opener.requests)), (0, 3))
        self.assertIn("answered on attempt 3", output)

    def test_retry_after_longer_than_the_backoff_wins_and_is_capped(self):
        opener = FakeOpener(http_error(429, "30"), http_error(429, "99999"), None)
        self.run_heartbeat(opener)
        self.assertEqual(self.sleeps, [30, heartbeat.RETRY_AFTER_CAP])

    def test_gives_up_after_the_last_attempt_with_exit_1(self):
        opener = FakeOpener(*[http_error(502)] * heartbeat.ATTEMPTS)
        code, output = self.run_heartbeat(opener)
        self.assertEqual((code, len(opener.requests), len(self.sleeps)), (1, heartbeat.ATTEMPTS, heartbeat.ATTEMPTS - 1))
        self.assertIn("gave up after 5 attempts", output)

    def test_a_4xx_answer_is_not_retried(self):
        opener = FakeOpener(http_error(404))
        code, output = self.run_heartbeat(opener)
        self.assertEqual((code, len(opener.requests), self.sleeps), (1, 1, []))
        self.assertIn("HTTP 404", output)

    def test_the_url_never_reaches_the_output_even_when_an_error_carries_it(self):
        opener = FakeOpener(*[urllib.error.URLError(f"cannot reach {URL}")] * heartbeat.ATTEMPTS)
        code, output = self.run_heartbeat(opener)
        self.assertEqual(code, 1)
        self.assertIn("hc.example.com", output)
        self.assertNotIn(URL, output)
        self.assertNotIn("0b7f6c2e", output)

    def test_a_path_an_http_client_error_quotes_is_scrubbed_too(self):
        path = "/0b7f6c2e-1111-4222-8333-444455556666"
        invalid = http.client.InvalidURL(f"URL can't contain control characters. {path!r} (found at least ' ')")
        code, output = self.run_heartbeat(FakeOpener(*[invalid] * heartbeat.ATTEMPTS))
        self.assertEqual(code, 1)
        self.assertIn("hc.example.com", output)
        self.assertNotIn("0b7f6c2e", output)

    def test_a_missing_secret_exits_1_with_the_command_that_stores_it(self):
        del self.secrets[heartbeat.SECRET]
        opener = FakeOpener()
        code, output = self.run_heartbeat(opener)
        self.assertEqual((code, opener.requests), (1, []))
        self.assertIn("lookout secret set healthcheck-url", output)

    def test_a_secret_that_isnt_a_url_is_refused_without_echoing_it(self):
        self.secrets[heartbeat.SECRET] = "not-a-url-but-secret-12345"
        code, output = self.run_heartbeat(FakeOpener())
        self.assertEqual(code, 1)
        self.assertNotIn("secret-12345", output)

    def test_a_secret_with_a_space_or_control_character_is_refused_before_any_request_and_never_echoed(self):
        for stored in ("https://hc.example.com/SECRET-UUID tail", "https://hc.example.com/SECRET-UUID\x07tail"):
            self.secrets[heartbeat.SECRET] = stored
            opener = FakeOpener()
            code, output = self.run_heartbeat(opener)
            self.assertEqual((code, opener.requests), (1, []))
            self.assertNotIn("SECRET-UUID", output)

    def test_dry_run_prints_the_report_and_reads_no_secret(self):
        del self.secrets[heartbeat.SECRET]
        opener = FakeOpener()
        code, output = self.run_heartbeat(opener, dry_run=True)
        self.assertEqual((code, opener.requests), (0, []))
        self.assertIn("host: box", output)
        self.assertNotIn("/fail", output)

    def test_dry_run_with_a_problem_says_it_would_post_to_fail(self):
        code, output = self.run_heartbeat(FakeOpener(), problems=["swap 80% used"], dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("+ /fail", output)

    def test_a_real_run_waits_a_random_spread_before_sampling_and_a_dry_run_does_not(self):
        order = []
        opener = FakeOpener(None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(
                heartbeat, "gather", side_effect=lambda *a, **k: order.append("gather") or ("host: box", [])):
            heartbeat.run(opener=opener, sleep=lambda s: order.append(("sleep", s)), jitter=lambda: 0.5, spread=90)
            heartbeat.run(dry_run=True, sleep=lambda s: order.append(("sleep", s)), jitter=lambda: 0.5, spread=90)
        self.assertEqual(order, [("sleep", 45.0), "gather", "gather"])

    def test_the_cli_routes_heartbeat_and_exits_1_when_the_secret_is_missing(self):
        del self.secrets[heartbeat.SECRET]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(heartbeat, "gather", return_value=("host: box", [])):
            code = cli.main(["heartbeat"])
            dry = cli.main(["heartbeat", "--dry-run"])
        self.assertEqual((code, dry), (1, 0))
        self.assertIn("lookout secret set healthcheck-url", err.getvalue())
        self.assertIn("host: box", out.getvalue())


def disk(percent, device=1):
    return (percent, 5 * heartbeat.GIB, 100 * heartbeat.GIB, device)


class ThresholdTests(unittest.TestCase):
    """gather with a fake /proc/meminfo and a fake root disk, so each threshold is hit exactly."""

    def problems(self, root_percent=50.0, meminfo=None):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            proc.mkdir()
            if meminfo is not None:
                (proc / "meminfo").write_text(meminfo)
            pin(self, "darwin", Path(tmp) / "config")  # no unit listing
            with mock.patch.object(heartbeat, "disk_info", side_effect=lambda path: disk(root_percent)):
                body, problems = heartbeat.gather(proc, home=Path(tmp), state=Path(tmp) / "state.json", now=0)
        return body, problems

    @staticmethod
    def meminfo(available_kb=1_000_000, swap_total_kb=1_000_000, swap_free_kb=1_000_000):
        return (f"MemTotal: 10000000 kB\nMemAvailable: {available_kb} kB\n"
                f"SwapTotal: {swap_total_kb} kB\nSwapFree: {swap_free_kb} kB\n")

    def test_a_root_disk_just_under_the_threshold_fails_and_one_at_it_does_not(self):
        self.assertEqual(self.problems(heartbeat.LOW_DISK_PERCENT - 0.1)[1], ["root disk 10% free"])
        self.assertEqual(self.problems(heartbeat.LOW_DISK_PERCENT)[1], [])

    def test_memory_just_under_the_threshold_fails_and_at_it_does_not(self):
        body, problems = self.problems(meminfo=self.meminfo(available_kb=999_999))
        self.assertEqual(problems, ["memory 10% available"])
        self.assertEqual(body.splitlines()[0], "problems: memory 10% available")
        self.assertEqual(self.problems(meminfo=self.meminfo(available_kb=1_000_000))[1], [])

    def test_swap_over_the_threshold_fails_at_it_does_not_and_no_swap_never_does(self):
        self.assertEqual(self.problems(meminfo=self.meminfo(swap_free_kb=499_999))[1], ["swap 50% used"])
        self.assertEqual(self.problems(meminfo=self.meminfo(swap_free_kb=500_000))[1], [])
        self.assertEqual(self.problems(meminfo=self.meminfo(swap_total_kb=0, swap_free_kb=0))[1], [])

    def test_a_machine_without_meminfo_fields_skips_the_memory_checks(self):
        self.assertEqual(self.problems(meminfo="")[1], [])
        self.assertEqual(self.problems()[1], [])

    def test_every_problem_is_listed_in_one_line(self):
        body, problems = self.problems(5.0, self.meminfo(available_kb=100_000, swap_free_kb=0))
        self.assertEqual(problems, ["root disk 5% free", "memory 1% available", "swap 100% used"])
        self.assertEqual(body.splitlines()[0],
                         "problems: root disk 5% free; memory 1% available; swap 100% used")


class StuckUnitTests(unittest.TestCase):
    UNIT = "io.example.jobs.poll.service"
    MINUTE = 60

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state" / "heartbeat.json"

    def saved(self):
        return json.loads(self.path.read_text())

    @staticmethod
    def show(**states):
        """A runner answering `systemctl show` with the given {unit: ActiveState}; the calls are kept on .calls."""
        calls = []

        def runner(*args):
            calls.append(args)
            blocks = [f"Id={name}\nActiveState={state}\n" for name, state in states.items() if name in args]
            return completed(0, "\n".join(blocks))
        runner.calls = calls
        return runner

    def test_the_first_sighting_records_the_time_and_does_not_fail(self):
        self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 1000), [])
        self.assertEqual(self.saved(), {self.UNIT: 1000})

    def test_a_unit_failed_for_the_whole_window_fails_and_one_minute_short_does_not(self):
        heartbeat.stuck_units([self.UNIT], self.path, 1000)
        window = heartbeat.FAILED_UNIT_MINUTES * self.MINUTE
        self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 1000 + window - self.MINUTE), [])
        self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 1000 + window + 15 * self.MINUTE),
                         [f"{self.UNIT} failed for 75 min"])
        self.assertEqual(self.saved(), {self.UNIT: 1000})  # the window keeps counting from the first sighting

    def test_a_unit_seen_inactive_drops_out_so_a_later_failure_starts_a_new_window(self):
        heartbeat.stuck_units([self.UNIT], self.path, 1000)
        runner = self.show(**{self.UNIT: "inactive"})
        self.assertEqual(heartbeat.stuck_units([], self.path, 2000, runner=runner), [])
        self.assertEqual(self.saved(), {})
        self.assertEqual(runner.calls, [("systemctl", "--user", "show", "-p", "Id", "-p", "ActiveState", self.UNIT)])
        self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 1000 + 2 * 3600), [])
        self.assertEqual(self.saved(), {self.UNIT: 1000 + 2 * 3600})

    def test_a_unit_that_is_mid_run_keeps_its_first_seen_time(self):
        for state in ("active", "activating", "deactivating"):
            heartbeat.stuck_units([self.UNIT], self.path, 1000)
            heartbeat.stuck_units([], self.path, 2000, runner=self.show(**{self.UNIT: state}))
            self.assertEqual(self.saved(), {self.UNIT: 1000})
            self.path.unlink()

    def test_a_failing_job_that_is_mid_run_when_sampled_still_alerts_after_an_hour(self):
        # A job on the heartbeat's own interval is active at nearly every sample and failed in only a few.
        heartbeat.stuck_units([self.UNIT], self.path, 0)
        runner = self.show(**{self.UNIT: "active"})
        found = []
        for minute in range(5, 76, 5):
            failed_now = [self.UNIT] if minute in (35, 75) else []
            found = heartbeat.stuck_units(failed_now, self.path, minute * self.MINUTE, runner=runner)
            if minute < 75:
                self.assertEqual(found, [])
        self.assertEqual(found, [f"{self.UNIT} failed for 75 min"])

    def test_when_systemd_cant_answer_the_recorded_units_stay(self):
        heartbeat.stuck_units([self.UNIT], self.path, 1000)
        no_bus = lambda *args: completed(1, "", "no bus")  # noqa: E731
        for runner in (no_bus, mock.Mock(side_effect=agents.JobError("no systemctl"))):
            heartbeat.stuck_units([], self.path, 2000, runner=runner)
            self.assertEqual(self.saved(), {self.UNIT: 1000})

    def test_several_failed_units_are_tracked_apart(self):
        old, new = "io.example.jobs.a.service", "io.example.jobs.b.service"
        heartbeat.stuck_units([old], self.path, 0)
        found = heartbeat.stuck_units([old, new], self.path, 2 * 3600)
        self.assertEqual(found, [f"{old} failed for 120 min"])
        self.assertEqual(self.saved(), {old: 0, new: 2 * 3600})

    def test_a_corrupt_or_odd_state_file_is_treated_as_empty(self):
        self.path.parent.mkdir(parents=True)
        for text in ("{not json", "[1, 2]", '{"a": "yesterday", "b": true}', "",
                     '{"a": NaN, "b": Infinity, "c": -Infinity, "d": 1e999, "e": 1' + "0" * 400 + "}"):
            self.path.write_text(text)
            self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 5000), [])
            self.assertEqual(self.saved(), {self.UNIT: 5000})

    def test_a_recorded_timer_drops_out_once_it_isnt_failed_since_a_healthy_timer_is_active(self):
        timer = self.UNIT.rsplit(".", 1)[0] + ".timer"
        heartbeat.stuck_units([timer], self.path, 1000)
        runner = self.show(**{timer: "active"})
        self.assertEqual(heartbeat.stuck_units([], self.path, 2000, runner=runner), [])
        self.assertEqual(self.saved(), {})
        self.assertEqual(runner.calls, [])

    def test_state_entries_that_arent_unit_names_never_reach_systemctl(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"bad\u0000name.service": 1000, "--all": 1000, "a b.service": 1000}))
        runner = self.show()
        self.assertEqual(heartbeat.stuck_units([], self.path, 2000, runner=runner), [])
        self.assertEqual(runner.calls, [])

    def test_a_failed_list_that_couldnt_be_read_leaves_the_state_alone(self):
        heartbeat.stuck_units([self.UNIT], self.path, 1000)
        before = self.path.read_text()
        self.assertEqual(heartbeat.stuck_units(None, self.path, 10 ** 6), [])
        self.assertEqual(self.path.read_text(), before)
        gone = self.path.parent / "never.json"
        heartbeat.stuck_units(None, gone, 10 ** 6)
        self.assertFalse(gone.exists())

    def test_save_false_writes_nothing(self):
        self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 1000, save=False), [])
        self.assertFalse(self.path.exists())

    def test_an_unwritable_state_file_warns_instead_of_crashing(self):
        with mock.patch.object(heartbeat.jsonfile, "save", side_effect=PermissionError("denied")), \
                self.assertLogs(heartbeat.log, "WARNING"):
            self.assertEqual(heartbeat.stuck_units([self.UNIT], self.path, 1000), [])

    def test_the_state_file_follows_xdg_state_home_and_defaults_under_home(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/srv/state"}):
            self.assertEqual(heartbeat.state_path(), Path("/srv/state/lookout/heartbeat.json"))
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": ""}), \
                mock.patch.object(Path, "home", return_value=Path("/h")):
            self.assertEqual(heartbeat.state_path(), Path("/h/.local/state/lookout/heartbeat.json"))


class StuckUnitGatherTests(unittest.TestCase):
    """The whole path: systemctl lists a failed unit, gather tracks it across heartbeats, and the ping reports it."""

    def test_a_unit_failed_across_heartbeats_puts_a_problems_line_first_and_posts_to_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            units, state = Path(tmp) / "units", Path(tmp) / "state.json"
            units.mkdir()
            (units / "io.example.jobs.poll.service").write_text(systemd.HEADER + "[Unit]\n")
            pin(self, "linux", Path(tmp) / "config")
            runner = lambda *args: completed(0, LIST_FAILED)  # noqa: E731
            opener = FakeOpener(None, None)
            with mock.patch.object(systemd, "UNITS", units), \
                    mock.patch.object(keychain, "secret", return_value=URL), \
                    mock.patch.object(heartbeat, "disk_info", return_value=disk(50.0)):
                for now in (1000, 1000 + 75 * 60):
                    with contextlib.redirect_stderr(io.StringIO()):
                        heartbeat.run(proc=Path(tmp) / "no-proc", runner=runner, opener=opener,
                                      sleep=lambda s: None, state=state, now=now)
                dry = io.StringIO()
                with contextlib.redirect_stdout(dry):
                    heartbeat.run(dry_run=True, proc=Path(tmp) / "no-proc", runner=runner, state=state, now=10 ** 6)
            self.assertEqual(json.loads(state.read_text()), {"io.example.jobs.poll.service": 1000})
        self.assertEqual([r.full_url for r in opener.requests], [URL, URL + "/fail"])
        self.assertEqual(opener.requests[1].data.decode().splitlines()[0],
                         "problems: io.example.jobs.poll.service failed for 75 min")
        self.assertNotIn("problems:", opener.requests[0].data.decode())
        self.assertIn("+ /fail", dry.getvalue())

    def test_gather_asks_systemctl_whether_a_recorded_unit_that_isnt_failed_is_still_running(self):
        unit = "io.example.jobs.poll.service"
        with tempfile.TemporaryDirectory() as tmp:
            units, state = Path(tmp) / "units", Path(tmp) / "state.json"
            units.mkdir()
            (units / unit).write_text(systemd.HEADER + "[Unit]\n")
            pin(self, "linux", Path(tmp) / "config")
            answers = {"list-units": LIST_FAILED, "show": f"Id={unit}\nActiveState=active\n"}
            runner = lambda *args: completed(0, answers[args[2]])  # noqa: E731
            with mock.patch.object(systemd, "UNITS", units):
                heartbeat.gather(Path(tmp) / "no-proc", runner, state=state, now=1000)
                answers["list-units"] = ""
                heartbeat.gather(Path(tmp) / "no-proc", runner, state=state, now=2000)
                self.assertEqual(json.loads(state.read_text()), {unit: 1000})
                answers["show"] = f"Id={unit}\nActiveState=inactive\n"
                heartbeat.gather(Path(tmp) / "no-proc", runner, state=state, now=3000)
                self.assertEqual(json.loads(state.read_text()), {})

    def test_a_dry_run_never_creates_the_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            units, state = Path(tmp) / "units", Path(tmp) / "state" / "heartbeat.json"
            units.mkdir()
            (units / "io.example.jobs.poll.service").write_text(systemd.HEADER + "[Unit]\n")
            pin(self, "linux", Path(tmp) / "config")
            with mock.patch.object(systemd, "UNITS", units), contextlib.redirect_stdout(io.StringIO()):
                heartbeat.run(dry_run=True, proc=Path(tmp) / "no-proc", runner=lambda *args: completed(0, LIST_FAILED),
                              state=state, now=1000)
            self.assertFalse(state.exists())


class ManifestExampleTest(unittest.TestCase):
    def test_the_readme_job_loads(self):
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
        block = readme.split("## Dead-man check")[1].split("```toml\n")[1].split("```")[0]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "jobs.toml").write_text('[repo]\nlabel_prefix = "io.example.srv"\n\n' + block)
            job = manifest.load(Path(tmp)).jobs["heartbeat"]
        self.assertEqual((job.hidden, job.secrets, job.agents[0].interval), (True, (heartbeat.SECRET,), 300))


if __name__ == "__main__":
    unittest.main()
