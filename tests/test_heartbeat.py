"""Tests for lookout.heartbeat. The secret, the network, systemctl, and /proc are faked, so nothing here can ping."""

import contextlib
import http.client
import io
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from lookout import cli, heartbeat, joblog, keychain, manifest, systemd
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
                body, root_free = heartbeat.gather(proc, runner, home=Path(tmp))
        self.assertEqual(calls, [("systemctl", "--user", "list-units", "--failed", "--plain", "--no-legend")])
        self.assertIn("uptime: 1d 2h 3m", body)
        self.assertIn("memory: 1.0 GiB used of 2.0 GiB, 1.0 GiB available", body)
        self.assertIn("failed units: io.example.jobs.poll.service", body.splitlines())
        self.assertNotIn("other-thing", body)
        self.assertGreater(root_free, 0)

    def test_macos_skips_the_failed_unit_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            pin(self, "darwin", Path(tmp) / "config")
            body, _ = heartbeat.gather(Path(tmp) / "no-proc", runner=mock.Mock(side_effect=AssertionError))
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

    def run_heartbeat(self, opener, root_free=50.0, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(heartbeat, "gather", return_value=("host: box", root_free)):
            try:
                heartbeat.run(opener=opener, sleep=self.sleeps.append, jitter=lambda: 1.0, **kwargs)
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

    def test_a_root_disk_under_the_threshold_pings_the_fail_url_and_one_at_it_does_not(self):
        opener = FakeOpener(None, None)
        self.run_heartbeat(opener, root_free=heartbeat.LOW_DISK_PERCENT - 0.1)
        self.run_heartbeat(opener, root_free=heartbeat.LOW_DISK_PERCENT)
        self.assertEqual([r.full_url for r in opener.requests], [URL + "/fail", URL])

    def test_a_nearly_full_home_disk_on_another_device_is_reported_but_never_fails_the_check(self):
        root = (60.0, 30 * heartbeat.GIB, 50 * heartbeat.GIB, 1)
        home = (1.0, 1 * heartbeat.GIB, 100 * heartbeat.GIB, 2)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(heartbeat, "disk_info", side_effect=lambda path: root if str(path) == "/" else home):
            pin(self, "darwin", Path(tmp) / "config")
            body, root_free = heartbeat.gather(Path(tmp) / "no-proc", home=Path(tmp))
        self.assertIn("disk ~: 1% free, 1.0 GiB of 100.0 GiB", body.splitlines())
        self.assertEqual(heartbeat.ping_url(URL, root_free), URL)

    def test_the_fail_url_keeps_the_query_and_a_trailing_slash_is_dropped(self):
        low = heartbeat.LOW_DISK_PERCENT - 1
        self.assertEqual(heartbeat.ping_url("https://hc.example.com/ping/slug?create=1", low),
                         "https://hc.example.com/ping/slug/fail?create=1")
        self.assertEqual(heartbeat.ping_url("https://hc.example.com/ping/abc/", low),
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

    def test_the_cli_routes_heartbeat_and_exits_1_when_the_secret_is_missing(self):
        del self.secrets[heartbeat.SECRET]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(heartbeat, "gather", return_value=("host: box", 50.0)):
            code = cli.main(["heartbeat"])
            dry = cli.main(["heartbeat", "--dry-run"])
        self.assertEqual((code, dry), (1, 0))
        self.assertIn("lookout secret set healthcheck-url", err.getvalue())
        self.assertIn("host: box", out.getvalue())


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
