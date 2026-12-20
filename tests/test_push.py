"""Tests for lookout.push. The Keychain and the network are faked, so nothing here can push or read a secret."""

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
import urllib.error
from unittest import mock
from urllib.parse import parse_qs

from lookout import keychain, push
from support import pin


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


REAL_KEYCHAIN_SECRET = keychain.secret


class PushTests(unittest.TestCase):
    SECRETS = {"pushover-user": "user-key", "pushover-token-demo": "demo-token"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pin(self, "darwin", Path(tmp.name) / "config")
        patcher = mock.patch.object(keychain, "secret", side_effect=self.SECRETS.__getitem__)
        self.keychain = patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_request_carries_the_app_token_the_shared_user_key_and_trimmed_fields(self):
        sent = []

        def opener(request, timeout):
            sent.append((request, timeout))
            return FakeResponse(b'{"status":1,"request":"abc"}')
        push.send("T" * 300, "M" * 2000, "https://example.test/" + "u" * 600, "U" * 200, priority=1, app="demo",
                  opener=opener)
        request, timeout = sent[0]
        form = {k: v[0] for k, v in parse_qs(request.data.decode()).items()}
        self.assertEqual((request.full_url, timeout), (push.PUSHOVER_URL, 30))
        self.assertEqual((form["token"], form["user"], form["priority"]), ("demo-token", "user-key", "1"))
        self.assertEqual((len(form["title"]), len(form["message"]), len(form["url"]), len(form["url_title"])),
                         (250, 1024, 512, 100))

    def test_a_rejection_names_pushovers_reason_and_never_the_secrets(self):
        error = urllib.error.HTTPError(push.PUSHOVER_URL, 400, "Bad Request", {},
                                       io.BytesIO(b'{"status":0,"errors":["application token is invalid"]}'))
        self.addCleanup(error.close)
        with self.assertRaises(push.PushError) as caught:
            push.send("t", "m", app="demo", opener=mock.Mock(side_effect=error))
        self.assertIn("HTTP 400: application token is invalid", str(caught.exception))
        self.assertNotIn("demo-token", str(caught.exception))
        with mock.patch.object(push, "send", side_effect=push.PushError("nope")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(push.main(["--title", "t", "--message", "m", "--app", "demo"]), 1)
        self.assertIn("push: nope", err.getvalue())

    def test_the_app_is_required_so_no_caller_borrows_another_apps_token(self):
        with self.assertRaises(TypeError):
            push.send("t", "m")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            push.main(["--title", "t", "--message", "m"])

    def test_a_missing_keychain_entry_names_the_service_and_sends_nothing(self):
        opener = mock.Mock()
        missing = subprocess.CompletedProcess([], 44, stdout="", stderr="could not be found")
        with mock.patch.object(keychain, "secret", REAL_KEYCHAIN_SECRET), \
                mock.patch.object(keychain.subprocess, "run", return_value=missing):
            with self.assertRaises(push.PushError) as caught:
                push.send("t", "m", app="demo", opener=opener)
        self.assertIn("pushover-token-demo", str(caught.exception))
        self.assertIn("security add-generic-password", str(caught.exception))
        for secret in self.SECRETS.values():
            self.assertNotIn(secret, str(caught.exception))
        opener.assert_not_called()

    def test_a_dry_run_prints_the_fields_and_touches_neither_the_keychain_nor_the_network(self):
        opener = mock.Mock()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            push.send("Title", "Body", "https://example.test", app="demo", dry_run=True, opener=opener)
        opener.assert_not_called()
        self.keychain.assert_not_called()
        self.assertIn("would push for demo", out.getvalue())
        self.assertNotIn("token", out.getvalue())


if __name__ == "__main__":
    unittest.main()
