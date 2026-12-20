"""Tests for lookout.joblog. Synthetic names only. Every Job here pushes through a mock, never the Keychain."""

import contextlib
import datetime
import io
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lookout import joblog, keychain, push

STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d "
log = joblog.get("demo")


class JobCase(unittest.TestCase):
    def setUp(self):
        # push.send is what a Job without its own push reaches, so no test can touch the Keychain or Pushover.
        patcher = mock.patch.object(push, "send")
        self.send = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(keychain, "secret", side_effect=AssertionError("a test reached the Keychain"))
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log_path = Path(tmp.name) / "logs" / "demo.log"
        self.day = datetime.date(2026, 11, 20)
        self.push = mock.Mock()

    def job(self, **kwargs):
        kwargs.setdefault("push", self.push)
        kwargs.setdefault("log_hint", "tmp/demo.log")
        return joblog.Job("demo", self.log_path, title="Demo", today=lambda: self.day, **kwargs)

    def run_job(self, job, body):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = job.run(body)
        return code, out.getvalue(), err.getvalue()


class PlainModeTests(JobCase):
    def test_log_lines_go_to_stderr_with_tags_and_stdout_stays_empty(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            log.info("hello")
            log.warning("two\nlines")
            log.error("bad")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "hello\nwarning: two\nlines\nerror: bad\n")


class StampedTests(JobCase):
    def test_stamped_adds_the_timestamp_to_plain_lines_and_ends_with_the_block(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with joblog.stamped():
                log.info("hello")
                log.error("bad")
            log.warning("after")
        self.assertRegex(err.getvalue(), "^" + STAMP + "hello\n" + STAMP + "error: bad\nwarning: after\n$")


class JobModeTests(JobCase):
    def test_every_line_is_stamped_info_is_on_stdout_and_plain_mode_returns_after_the_run(self):
        def body():
            log.info("first\nsecond")
            print("product")
            log.warning("careful")

        code, out, err = self.run_job(self.job(), body)
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(sum(1 for line in lines if line == "product"), 1)
        stamped = [line for line in lines if line != "product"]
        self.assertEqual(len(stamped), 4)  # start, two info lines, end
        self.assertTrue(all(re.match("^" + STAMP, line) for line in stamped))
        self.assertTrue(stamped[0].endswith("demo start"))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertRegex(err, "^" + STAMP + "warning: careful\n$")
        after = io.StringIO()
        with contextlib.redirect_stderr(after):
            log.info("after")
        self.assertEqual(after.getvalue(), "after\n")

    def test_end_line_has_details_stop_reason_and_exit_code(self):
        job = self.job()
        job.details = ["2 things"]
        job.stop = "rate"
        code, out, err = self.run_job(job, lambda: 4)
        self.assertEqual(code, 4)
        self.assertRegex(out.splitlines()[-1], "^" + STAMP + r"demo end: 2 things, \d+\.\d s, stop: rate, exit 4$")

    def test_a_dry_run_says_so_on_both_lines(self):
        code, out, err = self.run_job(self.job(dry_run=True), lambda: None)
        lines = out.splitlines()
        self.assertEqual(code, 0)
        self.assertTrue(lines[0].endswith("demo start (dry run)"))
        self.assertRegex(lines[-1], r"exit 0 \(dry run\)$")

    def test_a_system_exit_message_is_an_error_without_a_push(self):
        def body():
            raise SystemExit("missing config")

        code, out, err = self.run_job(self.job(), body)
        self.assertEqual(code, 1)
        self.assertRegex(err, "^" + STAMP + "error: missing config\n$")
        self.assertRegex(out.splitlines()[-1], r"demo end: .*exit 1$")
        self.push.assert_not_called()
        self.send.assert_not_called()

    def test_a_system_exit_code_is_used_as_is(self):
        def body():
            raise SystemExit(3)

        code, out, err = self.run_job(self.job(), body)
        self.assertEqual(code, 3)
        self.assertEqual(err, "")


def boom():
    raise RuntimeError("boom\nsecond line")


class CrashTests(JobCase):
    def test_a_crash_is_logged_with_its_traceback_and_pushes_once_a_day(self):
        message = "RuntimeError: boom\nsee tmp/demo.log (or .1 after a rotation)"
        for _ in range(3):
            code, out, err = self.run_job(self.job(), boom)
            self.assertEqual(code, 1)
            self.assertRegex(err, "(?m)^" + STAMP + "error: demo crashed: RuntimeError: boom$")
            self.assertIn("Traceback (most recent call last):", err)
            self.assertIn("RuntimeError: boom\nsecond line", err)
            self.assertRegex(out.splitlines()[-1], r"stop: crash, exit 1$")
        self.push.assert_called_once_with("Demo crashed", message)
        self.send.assert_not_called()
        self.day += datetime.timedelta(days=1)
        self.run_job(self.job(), boom)
        self.assertEqual(self.push.call_count, 2)

    def test_a_failed_push_is_retried_on_the_next_crash(self):
        self.push.side_effect = [push.PushError("pushover said no"), None]
        _, _, err = self.run_job(self.job(), boom)
        self.assertRegex(err, r"warning: push failed for Demo crashed \(pushover said no\)")
        self.run_job(self.job(), boom)
        self.run_job(self.job(), boom)
        self.assertEqual(self.push.call_count, 2)

    def test_a_push_that_cannot_be_remembered_is_not_sent(self):
        with mock.patch.object(joblog.Job, "save_state", side_effect=OSError("disk full")):
            code, out, err = self.run_job(self.job(), boom)
        self.assertEqual(code, 1)
        self.assertIn("error: couldn't send or record the crash notice (OSError: disk full)", err)
        self.push.assert_not_called()

    def test_a_dry_run_crash_says_what_it_would_push_and_remembers_nothing(self):
        job = self.job(dry_run=True)
        code, out, err = self.run_job(job, boom)
        self.assertEqual(code, 1)
        self.assertIn("dry run, would push: Demo crashed: RuntimeError: boom | see tmp/demo.log", out)
        self.push.assert_not_called()
        self.assertFalse(job.state_path.exists())

    def test_a_job_without_its_own_push_uses_the_jobs_app_and_retries_a_missing_token(self):
        self.send.side_effect = [
            push.PushError("no Keychain password for service pushover-token-jobs and account demo; store it"), None]
        codes = []
        errs = []
        for _ in range(3):
            job = joblog.Job("demo", self.log_path, title="Demo", today=lambda: self.day)
            code, out, err = self.run_job(job, boom)
            codes.append(code)
            errs.append(err)
        self.assertEqual(codes, [1, 1, 1])
        self.assertIn("warning: push failed for Demo crashed (no Keychain password for service pushover-token-jobs",
                      errs[0])
        self.assertNotIn("push failed", errs[1])
        self.assertEqual(self.send.call_count, 2)
        message = f"RuntimeError: boom\nsee {self.log_path} (or .1 after a rotation)"
        self.assertEqual(self.send.call_args_list, [mock.call("Demo crashed", message, app="jobs")] * 2)


    def test_a_job_with_a_push_app_sends_its_crash_push_through_that_app(self):
        job = joblog.Job("demo", self.log_path, title="Demo", today=lambda: self.day, push_app="demo-app")
        code, out, err = self.run_job(job, boom)
        self.assertEqual(code, 1)
        message = f"RuntimeError: boom\nsee {self.log_path} (or .1 after a rotation)"
        self.send.assert_called_once_with("Demo crashed", message, app="demo-app")


class RotateTests(JobCase):
    def test_rotate_leaves_a_missing_or_small_log_and_moves_a_big_one_over_an_older_copy(self):
        self.log_path.parent.mkdir()
        with contextlib.redirect_stderr(io.StringIO()):
            joblog.rotate(self.log_path, limit=10)
            self.assertFalse(self.log_path.exists())
            self.log_path.write_text("small")
            joblog.rotate(self.log_path, limit=10)
            self.assertEqual(self.log_path.read_text(), "small")
            old = self.log_path.with_name("demo.log.1")
            old.write_text("older")
            self.log_path.write_text("x" * 11)
            joblog.rotate(self.log_path, limit=10)
        self.assertFalse(self.log_path.exists())
        self.assertEqual(old.read_text(), "x" * 11)

    def test_a_job_moves_a_big_log_aside_but_a_dry_run_leaves_it(self):
        self.log_path.parent.mkdir()
        self.log_path.write_text("x" * (joblog.ROTATE_LIMIT + 1))
        code, out, err = self.run_job(self.job(dry_run=True), lambda: 0)
        self.assertTrue(self.log_path.exists())
        code, out, err = self.run_job(self.job(), lambda: 0)
        self.assertFalse(self.log_path.exists())
        self.assertIn("moved the log aside to demo.log.1", out)


class QuietJobTests(JobCase):
    def test_a_quiet_job_ends_loudly_only_when_something_happened_or_on_the_first_run_of_the_day(self):
        def quiet(body):
            return self.run_job(self.job(quiet=True), body)

        code, out, err = quiet(lambda: 0)
        self.assertRegex(out, r"^" + STAMP + r"demo end: .*exit 0\n$")
        self.assertNotIn("start", out)
        self.assertEqual(quiet(lambda: 0)[1:], ("", ""))
        code, out, err = quiet(lambda: log.info("IP changed"))
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("IP changed", out)
        self.assertRegex(out.splitlines()[-1], r"demo end:")
        code, out, err = quiet(lambda: 2)
        self.assertEqual(code, 2)
        self.assertRegex(out, r"demo end: .*exit 2")
        self.day += datetime.timedelta(days=1)
        self.assertRegex(quiet(lambda: 0)[1], r"demo end: .*exit 0")
        self.assertEqual(quiet(lambda: 0)[1:], ("", ""))


if __name__ == "__main__":
    unittest.main()
