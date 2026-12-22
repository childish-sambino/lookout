"""Tests for lookout.dashboard: the page's job rows and settings, the panels, the host guard, and the routes.
launchctl is faked, the server listens on an ephemeral port, and nothing is pushed."""

import contextlib
import http.client
import io
import json
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lookout import agents, cli, launchd, machine, manifest, staged
from lookout.dashboard import panels, registry, server
from lookout.dashboard.registry import JobError, Sources
from support import FIXTURE, REPO_NAME, RepoCase, pin
from test_agents import FakeLaunchctl, no_sleep

# The fixture plus two more settings: a bounded hour, and a number with only a floor.
EXTRA_FIELDS = """\
[[jobs.watch.sections.fields]]
path = "notify.hour"
label = "Hour"
kind = "int"
default = 5
max = 23

[[jobs.watch.sections.fields]]
path = "gap"
label = "Gap"
kind = "float"
min = 0.5

"""
SETTINGS_MANIFEST = FIXTURE.replace("[jobs.solo]", EXTRA_FIELDS + "[jobs.solo]")

OTHER_MANIFEST = """\
[repo]
label_prefix = "test.other"

[jobs.watch]
title = "Other watch"

[[jobs.watch.agents]]
name = "poll"
command = ["/usr/bin/true"]
interval = 60
log = "tmp/poll.log"

[jobs.quiet]
title = "Quiet"
hidden = true

[[jobs.quiet.agents]]
name = "quiet"
command = ["/usr/bin/true"]
keep_alive = true
log = "tmp/quiet.log"

[panels.rooms]
title = "Other rooms"
command = ["bin/rooms"]
log = "tmp/rooms.log"
"""

# Fields the page's script reads from each job.
ROW_KEYS = {"id", "repo", "group", "title", "about", "links", "install", "on", "installed", "agents", "log", "log_tail",
            "log_updated", "activity", "config", "config_missing", "config_error", "sections"}


class DashboardCase(RepoCase):
    """A temp workspace folder holding the fixture repo, with launchd faked."""

    manifest_text = SETTINGS_MANIFEST

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(launchd, "AGENTS", self.launch_agents)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sources = Sources((), (self.repo,))
        self.fake = FakeLaunchctl()
        self.cfg = self.repo / "data/watch/config.json"
        self.cfg.parent.mkdir(parents=True)
        self.original = {"anchor": {"name": "Somewhere"}, "lookback_days": 7, "notify": {"enabled": False},
                         "keep": ["a", "b"]}
        self.cfg.write_text(json.dumps(self.original))

    def add_repo(self, name, text):
        folder = self.dir / name
        folder.mkdir()
        (folder / "jobs.toml").write_text(text)
        return folder

    def save(self, values, job="watch"):
        return registry.save_settings(self.sources, f"{REPO_NAME}/{job}", values, self.fake)


class SettingsTest(DashboardCase):
    def test_saving_changes_only_the_given_settings_and_keeps_every_other_key(self):
        self.save({"lookback_days": "1,000", "notify.enabled": True, "threshold": "0.75"})
        saved = json.loads(self.cfg.read_text())
        self.assertEqual(saved["lookback_days"], 1000)
        self.assertEqual(saved["threshold"], 0.75)
        self.assertTrue(saved["notify"]["enabled"])
        self.assertEqual(saved["anchor"], {"name": "Somewhere"})
        self.assertEqual(saved["keep"], ["a", "b"])

    def test_missing_keys_show_the_default_the_job_uses_and_a_value_in_the_file_wins(self):
        out = registry.status(registry.find(self.sources, f"{REPO_NAME}/watch"), self.fake)
        values = {f["path"]: f["value"] for s in out["sections"] for f in s["fields"]}
        self.assertEqual(values["threshold"], 0.5)  # missing from the file, so the field's default
        self.assertEqual(values["lookback_days"], 7)  # in the file
        self.assertFalse(values["notify.enabled"])  # an explicit false beats the default of true
        self.assertEqual(values["notify.hour"], 5)

    def test_a_config_that_isnt_json_is_reported_on_its_job_only(self):
        self.cfg.write_text('{"lookback_days": 7,')
        rows = {row["id"]: row for row in registry.all_status(self.sources, self.fake)}
        self.assertIn("isn't valid JSON", rows[f"{REPO_NAME}/watch"]["config_error"])
        self.assertIsNone(rows[f"{REPO_NAME}/solo"]["config_error"])
        with self.assertRaises(JobError):
            self.save({"lookback_days": "1"})

    def test_a_missing_config_is_flagged_and_cant_be_saved_into(self):
        self.cfg.unlink()
        row = registry.status(registry.find(self.sources, f"{REPO_NAME}/watch"), self.fake)
        self.assertTrue(row["config_missing"])
        with self.assertRaisesRegex(JobError, "is missing"):
            self.save({"lookback_days": "1"})

    def test_one_bad_value_writes_nothing(self):
        before = self.cfg.read_text()
        for values in ({"lookback_days": "10", "notify.hour": "four"}, {"lookback_days": "3.5"},
                       {"lookback_days": "-1"}, {"anchor.name": "Elsewhere"}, {"threshold": "nan"},
                       {"gap": "inf"}, {"lookback_days": "1e400"}, {"notify.enabled": "yes"}):
            with self.assertRaises(JobError):
                self.save(values)
        self.assertEqual(self.cfg.read_text(), before)

    def test_each_numeric_field_is_held_to_its_own_min_and_max(self):
        before = self.cfg.read_text()
        for values, message in (({"threshold": "1.5"}, "Threshold must be between 0 and 1"),
                                ({"notify.hour": "24"}, "Hour must be between 0 and 23"),
                                ({"notify.hour": "-1"}, "Hour must be between 0 and 23"),
                                ({"lookback_days": "-3"}, "Look back (days) can't be negative"),
                                ({"gap": "0.25"}, "Gap must be at least 0.5")):
            with self.assertRaises(JobError) as refused:
                self.save(values)
            self.assertEqual(str(refused.exception), message)
        self.assertEqual(self.cfg.read_text(), before)
        self.save({"threshold": "1", "notify.hour": "23", "lookback_days": "0", "gap": "0.5"})
        saved = json.loads(self.cfg.read_text())
        self.assertEqual((saved["threshold"], saved["notify"]["hour"], saved["gap"]), (1, 23, 0.5))
        fields = registry.status(registry.find(self.sources, f"{REPO_NAME}/watch"), self.fake)["sections"]
        self.assertEqual({f["path"]: (f["min"], f["max"]) for s in fields for f in s["fields"]
                          if f["kind"] in ("int", "float")},
                         {"threshold": (0, 1), "lookback_days": (0, None), "notify.hour": (0, 23), "gap": (0.5, None)})

    def test_contacts_come_from_a_textarea_one_per_line(self):
        self.save({"contacts": "Pat Agent\n\n  @titleco.example  \n"})
        self.assertEqual(json.loads(self.cfg.read_text())["contacts"], ["Pat Agent", "@titleco.example"])

    def test_settings_for_a_job_without_a_config_are_refused(self):
        with self.assertRaisesRegex(JobError, "Solo has no settings"):
            self.save({"anything": "1"}, job="solo")

    def test_an_unknown_job_is_refused(self):
        with self.assertRaisesRegex(JobError, "no job named"):
            registry.save_settings(self.sources, "nowhere/watch", {}, self.fake)
        with self.assertRaisesRegex(JobError, "no job named"):
            registry.save_settings(self.sources, "watch", {}, self.fake)  # the bare id isn't an address


class RowsTest(DashboardCase):
    def setUp(self):
        super().setUp()
        self.add_repo("other", OTHER_MANIFEST)
        self.sources = Sources((self.dir,), ())

    def rows(self):
        return {row["id"]: row for row in registry.all_status(self.sources, self.fake)}

    def test_a_row_has_every_field_the_page_reads(self):
        row = self.rows()[f"{REPO_NAME}/watch"]
        self.assertEqual(set(row), ROW_KEYS)
        self.assertEqual((row["repo"], row["group"]), (REPO_NAME, REPO_NAME))
        self.assertEqual(row["install"], f"cd '{self.repo}' && .venv/bin/lookout install watch")
        self.assertEqual(row["config"], "data/watch/config.json")
        self.assertEqual(row["log"], "tmp/watch/poll.log")
        self.assertEqual(row["activity"], "New mail")
        self.assertEqual([a["label"] for a in row["agents"]], ["test.lookout.helper", "test.lookout.poll"])
        self.assertEqual((row["on"], row["installed"]), (False, False))
        self.assertEqual(self.rows()[f"{REPO_NAME}/solo"]["links"], [{"label": "Open", "url": "http://localhost:1355"}])

    def test_panels_are_addressed_by_repo_folder_and_panel_id(self):
        self.assertEqual([registry.panel_id(p) for p in registry.all_panels(self.sources)],
                         [f"{REPO_NAME}/rooms", "other/rooms"])
        self.assertEqual(registry.find_panel(self.sources, "other/rooms").title, "Other rooms")
        with self.assertRaisesRegex(JobError, "no panel named 'rooms'"):
            registry.find_panel(self.sources, "rooms")  # the bare id isn't an address

    def test_two_repos_with_the_same_job_id_list_under_distinct_ids(self):
        self.assertEqual(sorted(self.rows()), ["my repo & co/solo", "my repo & co/watch", "other/watch"])

    def test_switching_one_repos_job_touches_only_its_labels(self):
        self.launch_agents.mkdir()
        for label in ("test.lookout.helper", "test.lookout.poll", "test.other.poll"):
            (self.launch_agents / f"{label}.plist").write_text("")
        self.fake.loaded = {"test.lookout.helper", "test.lookout.poll", "test.other.poll"}
        out = registry.set_on(self.sources, "other/watch", False, self.fake, no_sleep)
        self.assertFalse(out["on"])
        self.assertEqual(self.fake.disabled, {"test.other.poll"})
        self.assertEqual(self.fake.loaded, {"test.lookout.helper", "test.lookout.poll"})
        self.assertEqual({c[-1].rsplit("/", 1)[-1] for c in self.fake.calls if c[0] in ("disable", "bootout")},
                         {"test.other.poll"})

    def test_a_broken_manifest_is_one_error_row_next_to_the_good_jobs(self):
        broken = self.add_repo("broken", 'label_prefix = "x"\n[jobs.oops\n')
        rows = registry.all_status(self.sources, self.fake)
        self.assertEqual([r["id"] for r in rows],
                         ["broken/jobs.toml", "my repo & co/watch", "my repo & co/solo", "other/watch"])
        row = rows[0]
        self.assertEqual(set(row), ROW_KEYS)
        self.assertEqual((row["on"], row["installed"], row["sections"], row["agents"]), (False, False, [], []))
        self.assertEqual(row["group"], "broken")
        self.assertEqual(row["install"], f"fix {broken / 'jobs.toml'}")
        self.assertIn("isn't valid TOML", "\n".join(row["log_tail"]))
        with self.assertRaisesRegex(JobError, "no job named"):
            registry.set_on(self.sources, "broken/jobs.toml", True, self.fake)

    def test_hidden_jobs_arent_listed(self):
        self.assertNotIn("other/quiet", self.rows())
        self.assertEqual(len(self.rows()), 3)

    def test_a_hidden_job_cant_be_switched_through_the_api(self):
        with self.assertRaisesRegex(JobError, "no job named"):
            registry.set_on(self.sources, "other/quiet", False, self.fake)
        self.assertEqual(self.fake.calls, [])

    def pin_to_server(self):
        text = SETTINGS_MANIFEST.replace('[jobs.solo]\ntitle = "Solo"', '[jobs.solo]\ntitle = "Solo"\nhosts = ["server"]')
        (self.repo / "jobs.toml").write_text(text.replace('[panels.rooms]\n', '[panels.rooms]\nhosts = ["server"]\n'))

    def test_a_job_that_runs_only_elsewhere_is_absent_until_it_is_installed_here_and_then_cant_be_switched_on(self):
        self.pin_to_server()
        self.assertNotIn(f"{REPO_NAME}/solo", self.rows())
        with self.assertRaisesRegex(JobError, "no job named"):
            registry.find(self.sources, f"{REPO_NAME}/solo")
        self.launch_agents.mkdir()
        (self.launch_agents / "test.lookout.solo.plist").write_text("")
        self.assertIn(f"{REPO_NAME}/solo", self.rows())
        with self.assertRaisesRegex(JobError, "solo runs on server, and this machine is mac"):
            registry.set_on(self.sources, f"{REPO_NAME}/solo", True, self.fake)
        self.assertEqual([c for c in self.fake.calls if c[0] in ("bootstrap", "enable")], [])
        self.fake.loaded = {"test.lookout.solo"}
        self.assertFalse(registry.set_on(self.sources, f"{REPO_NAME}/solo", False, self.fake, no_sleep)["on"])

    def test_a_panel_that_runs_only_elsewhere_is_absent(self):
        self.pin_to_server()
        self.assertEqual([registry.panel_id(p) for p in registry.all_panels(self.sources)], ["other/rooms"])

    def test_a_config_the_page_cant_read_is_the_first_row_and_the_jobs_still_list(self):
        self.config_dir.mkdir()
        (self.config_dir / "config.toml").write_text('colour = "red"\n')
        rows = registry.all_status(self.sources, self.fake)
        self.assertEqual([r["id"] for r in rows][:2], ["lookout/config.toml", f"{REPO_NAME}/watch"])
        self.assertEqual(set(rows[0]), ROW_KEYS)
        self.assertIn("unknown key 'colour'", "\n".join(rows[0]["log_tail"]))
        self.assertEqual(len(rows), 4)

    def test_each_log_shows_under_its_own_heading(self):
        text = SETTINGS_MANIFEST.replace('logs = ["tmp/watch/poll.log"]',
                                         'logs = ["tmp/watch/poll.log", "tmp/helper/serve.log"]')
        (self.repo / "jobs.toml").write_text(text)
        (self.repo / "tmp/helper").mkdir(parents=True)
        (self.repo / "tmp/helper/serve.log").write_text("".join(f"serve {i}\n" for i in range(100)))
        row = self.rows()[f"{REPO_NAME}/watch"]
        self.assertEqual(row["log_tail"][0], "== tmp/watch/poll.log ==")
        self.assertEqual(row["log_tail"][1], "(empty)")
        self.assertEqual(row["log_tail"][2], "== tmp/helper/serve.log ==")
        self.assertEqual(row["log_tail"][-1], "serve 99")
        self.assertEqual(len(row["log_tail"]), 2 + 1 + agents.LOG_LINES // 2)
        self.assertEqual(row["log"], "tmp/watch/poll.log, tmp/helper/serve.log")


class Panels(RepoCase):
    """The Jobs page switches a panel's items through its command's `status`, `on`, `off`, and `cancel`."""

    def setUp(self):
        super().setUp()
        self.panel = manifest.load(self.repo).panels["rooms"]
        self.log = self.repo / "tmp/rooms/switch.log"
        self.popen = mock.Mock()

    def item(self, name, on=False, **extra):
        return {"id": name, "title": name.title(), "on": on, **extra}

    def runner(self, *items, fail=None):
        """A stand-in for the panel command: `status` reports these items, and anything else fails as asked."""
        def run(*args):
            if args == ("status",):
                return subprocess.CompletedProcess(args, 0, json.dumps({"items": list(items)}), "")
            return subprocess.CompletedProcess(args, 1 if fail else 0, "", fail or "")

        return run

    def test_switching_off_an_item_that_asks_first_is_refused_until_forced(self):
        run = self.runner(self.item("garage", on=True, confirm_off="Ash is in the garage."))
        with self.assertRaises(panels.NeedsConfirm) as refused:
            panels.power(self.panel, "garage", False, runner=run, popen=self.popen)
        self.assertEqual(str(refused.exception), "Ash is in the garage.")
        self.popen.assert_not_called()
        self.assertFalse(self.log.exists())
        out = panels.power(self.panel, "garage", False, force=True, runner=run, popen=self.popen)
        self.assertEqual(self.popen.call_args.args[0], [str(self.repo / "bin/rooms"), "panel", "off", "garage"])
        self.assertEqual(self.popen.call_args.kwargs["cwd"], self.repo)
        self.assertTrue(self.popen.call_args.kwargs["start_new_session"])
        self.assertEqual(out["items"][0]["busy"], "stopping")
        self.assertTrue(self.log.read_text().startswith("== "))
        self.assertIn("Rooms off garage ==", self.log.read_text())

    def test_the_all_switch_asks_for_every_item_it_would_switch_off_and_only_acts_on_those(self):
        run = self.runner(self.item("garage", on=True, confirm_off="Ash is in the garage."),
                          self.item("porch", on=True, confirm_off="Fern is on the porch."),
                          self.item("attic"), self.item("den", on=True))
        with self.assertRaises(panels.NeedsConfirm) as refused:
            panels.power(self.panel, None, False, runner=run, popen=self.popen)
        self.assertEqual(str(refused.exception), "Ash is in the garage. Fern is on the porch.")
        out = panels.power(self.panel, None, False, force=True, runner=run, popen=self.popen)
        self.assertEqual(self.popen.call_args.args[0][-2:], ["off", "--all"])
        self.assertEqual([i["busy"] for i in out["items"]], ["stopping", "stopping", None, "stopping"])
        run = self.runner(self.item("garage", on=True, confirm_off="Ash is in the garage."), self.item("attic"))
        out = panels.power(self.panel, None, True, runner=run, popen=self.popen)  # switching on never asks
        self.assertEqual(self.popen.call_args.args[0][-2:], ["on", "--all"])
        self.assertEqual([i["busy"] for i in out["items"]], [None, "starting"])

    def test_an_item_already_stopping_is_refused(self):
        run = self.runner(self.item("garage", on=True, busy="stopping"))
        with self.assertRaisesRegex(JobError, "Garage is already stopping"):
            panels.power(self.panel, "garage", True, runner=run, popen=self.popen)
        self.popen.assert_not_called()

    def test_an_item_that_is_already_in_the_asked_state_launches_nothing(self):
        run = self.runner(self.item("garage", on=True), self.item("porch"))
        panels.power(self.panel, "garage", True, runner=run, popen=self.popen)
        panels.power(self.panel, "porch", False, runner=run, popen=self.popen)
        self.popen.assert_not_called()

    def test_a_late_cancel_reports_the_commands_reason(self):
        run = self.runner(self.item("garage"), fail="error: Too late to cancel: Garage is already off\n")
        with self.assertRaises(JobError) as late:
            panels.cancel(self.panel, "garage", runner=run)
        self.assertEqual(str(late.exception), "Too late to cancel: Garage is already off")

    def test_cancelling_an_unknown_item_is_refused_before_asking_the_command_to_cancel(self):
        asked = []
        run = self.runner(self.item("garage"))

        def spy(*args):
            asked.append(args)
            return run(*args)

        with self.assertRaisesRegex(JobError, "Rooms has no item 'nope'"):
            panels.cancel(self.panel, "nope", runner=spy)
        self.assertEqual(asked, [("status",)])

    def test_a_status_that_isnt_the_panel_format_is_the_panels_error(self):
        for name, stdout, expected in (
                ("not JSON", "garage: on", "wasn't JSON"),
                ("no items", '{"rooms": []}', "has no items list"),
                ("no on", '{"items": [{"id": "garage", "title": "Garage"}]}', "item 1 needs"),
                ("a busy that isn't one", '{"items": [{"id": "g", "title": "G", "on": true, "busy": "paused"}]}',
                 "item 1 needs"),
                ("a repeated id", json.dumps({"items": [self.item("garage"), self.item("garage")]}),
                 "lists 'garage' twice")):
            with self.subTest(name):
                run = lambda *args, text=stdout: subprocess.CompletedProcess(args, 0, text, "")
                out = panels.status(self.panel, run)
                self.assertIn(expected, out["error"])
                self.assertEqual(out["items"], [])

    def test_a_status_has_every_key_the_page_reads_and_the_logs_tail(self):
        self.log.parent.mkdir(parents=True)
        self.log.write_text("== Mon 9:00 AM: Rooms on garage ==\nstarted\n")
        out = panels.status(self.panel, self.runner(self.item("garage")))
        self.assertEqual(set(out), {"id", "group", "title", "about", "links", "log", "log_tail", "items", "error"})
        self.assertEqual(out["group"], REPO_NAME)
        self.assertEqual(set(out["items"][0]),
                         {"id", "title", "on", "url", "busy", "cancellable", "state", "problem", "confirm_off"})
        self.assertEqual(out["log"], "tmp/rooms/switch.log")
        self.assertEqual(out["log_tail"], ["== Mon 9:00 AM: Rooms on garage ==", "started"])

    def test_a_command_that_cant_run_is_the_panels_error(self):
        self.assertIn("can't run", panels.status(self.panel)["error"])  # bin/rooms doesn't exist in the temp repo


class HostGuard(unittest.TestCase):
    """Job changes start and stop launchd agents, so only the Jobs page itself may send them."""

    ok = {"Host": "localhost:8765", "X-Jobs": "1", "Origin": "http://localhost:8765"}

    def test_the_page_itself_is_allowed(self):
        self.assertTrue(server.request_ok(self.ok))
        self.assertTrue(server.request_ok({"Host": "127.0.0.1:8765", "X-Jobs": "1"}))  # same-origin fetch, no Origin

    def test_cross_site_and_rebound_requests_are_refused(self):
        for change in ({"X-Jobs": None}, {"X-Jobs": "0"}, {"Origin": "http://evil.example:8765"}, {"Origin": "null"},
                       {"Host": "evil.example:8765"}, {"Host": None}):
            headers = {k: v for k, v in {**self.ok, **change}.items() if v is not None}
            self.assertFalse(server.request_ok(headers), change)

    def test_the_port_is_the_one_the_server_listens_on(self):
        self.assertFalse(server.host_ok({"Host": "localhost:8765"}, port=9100))
        self.assertTrue(server.request_ok({"Host": "localhost:9100", "X-Jobs": "1", "Origin": "http://localhost:9100"},
                                          port=9100))
        self.assertFalse(server.request_ok({"Host": "localhost:9100", "X-Jobs": "1", "Origin": "http://localhost:8765"},
                                           port=9100))


class AllowedHosts(unittest.TestCase):
    """Through `tailscale serve` the page's own name is a configured host, and its changes come from an https origin."""

    name = "server.example.ts.net"
    headers = {"Host": name, "X-Jobs": "1", "Origin": f"https://{name}"}

    def test_a_configured_host_and_its_https_origin_are_accepted(self):
        self.assertTrue(server.request_ok(self.headers, allowed=(self.name,)))
        self.assertTrue(server.host_ok({"Host": self.name}, allowed=(self.name,)))

    def test_without_the_config_the_same_request_is_refused(self):
        self.assertFalse(server.request_ok(self.headers))
        self.assertFalse(server.host_ok({"Host": self.name}))

    def test_an_allowed_host_with_a_foreign_origin_is_refused(self):
        self.assertFalse(server.request_ok({**self.headers, "Origin": "https://evil.example"}, allowed=(self.name,)))


class StaticFiles(unittest.TestCase):
    def test_only_the_page_assets_under_static_are_served(self):
        css, kind = server.static_file("ui.css")
        self.assertIn(b"--lapis", css)
        self.assertEqual(kind, "text/css; charset=utf-8")
        self.assertEqual(server.static_file("fonts/pixelify-sans.woff2")[1], "font/woff2")
        for path in ("../jobs.html", "../../dashboard/server.py", "fonts/OFL-pixelify-sans.txt", "nope.css",
                     "/etc/passwd"):
            self.assertIsNone(server.static_file(path), path)

    def test_a_file_of_a_served_type_outside_static_isnt_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            static = Path(tmp) / "static"
            static.mkdir()
            (static / "ok.css").write_text("a{}")
            (Path(tmp) / "secret.css").write_text("b{}")
            with mock.patch.object(server, "STATIC", static):
                self.assertEqual(server.static_file("ok.css")[0], b"a{}")
                self.assertIsNone(server.static_file("../secret.css"))


class Routes(DashboardCase):
    def setUp(self):
        super().setUp()
        self.start()

    def start(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        self.port = httpd.server_port  # the handler has to know it, so it's attached once the port is bound
        httpd.RequestHandlerClass = server.make_handler(self.sources, self.port, self.fake)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

    def ask(self, method, path, host=None, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            data = json.dumps(body or {}).encode() if method == "POST" else None
            conn.request(method, path, body=data, headers={"Host": host or f"localhost:{self.port}", **(headers or {})})
            response = conn.getresponse()
            return response.status, response.getheader("Location"), response.read()
        finally:
            conn.close()

    def post(self, path, body):
        status, _, raw = self.ask("POST", path, headers={"X-Jobs": "1"}, body=body)
        return status, json.loads(raw)

    def test_every_route_refuses_a_foreign_host(self):
        for path in ("/", "/jobs", "/api/jobs", "/api/panels", "/api/staged", "/static/ui.css"):
            self.assertEqual(self.ask("GET", path, host=f"evil.example:{self.port}")[0], 403, path)

    def test_posts_without_the_pages_header_get_403_and_never_reach_the_jobs(self):
        with mock.patch.object(registry, "set_on") as set_on, \
                mock.patch.object(registry, "save_settings") as save_settings, \
                mock.patch.object(panels, "power") as power, \
                mock.patch.object(panels, "cancel") as cancel:
            for path in ("/api/jobs/power", "/api/jobs/settings", "/api/panels/power", "/api/panels/cancel"):
                self.assertEqual(self.ask("POST", path)[0], 403, path)  # no X-Jobs
                self.assertEqual(self.ask("POST", path, headers={"X-Jobs": "1", "Origin": "http://evil.example"})[0],
                                 403, path)
                self.assertEqual(self.ask("POST", path, host=f"evil.example:{self.port}",
                                          headers={"X-Jobs": "1"})[0], 403, path)
            for mocked in (set_on, save_settings, power, cancel):
                mocked.assert_not_called()

    def test_a_staged_deploy_is_listed_with_what_it_waits_for_and_nothing_it_would_run(self):
        with mock.patch.object(machine, "config_dir", return_value=self.dir / "config"):
            self.assertEqual(json.loads(self.ask("GET", "/api/staged")[2]), [])
            stage = {"id": "s1", "repo": "homeroom", "setup": ["uv pip install -e ../lookout"],
                     "busy": [["duo", [".venv/bin/python", "busy.py"]]], "not_before": None,
                     "staged_at": "2026-03-02T18:00:00Z", "waiting": "duo is busy",
                     "payload": {"host": "server", "peer": "mac", "jobs": ["duo"], "start_new": True,
                                 "trees": {"homeroom": ["jobs.toml"]}, "seeds": [], "secrets": {},
                                 "update_secrets": False}}
            staged._write(stage)
            (self.dir / "config" / "staged" / "junk.json").write_text("not a stage")
            status, _, raw = self.ask("GET", "/api/staged")
            self.assertEqual((status, json.loads(raw)), (200, [
                {"repo": "homeroom", "staged_at": "2026-03-02T18:00:00Z", "failed": False, "state": "duo is busy"}]))
            staged._write(dict(stage, failed="setup failed (exit 1)"))
            self.assertEqual(json.loads(self.ask("GET", "/api/staged")[2])[0],
                             {"repo": "homeroom", "staged_at": "2026-03-02T18:00:00Z", "failed": True,
                              "state": "failed: setup failed (exit 1)"})
        page = self.ask("GET", "/jobs")[2].decode()
        self.assertIn('id="staged"', page)
        self.assertIn('fetch("/api/staged")', page)

    def test_the_old_dashboard_address_lands_on_the_jobs_page(self):
        status, location, _ = self.ask("GET", "/?w=maze")
        self.assertEqual((status, location), (302, "/jobs"))
        status, _, body = self.ask("GET", "/jobs")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Jobs</title>", body)

    def test_static_files_and_unknown_paths(self):
        self.assertEqual(self.ask("GET", "/static/ui.css")[0], 200)
        self.assertEqual(self.ask("GET", "/static/../server.py")[0], 404)
        self.assertEqual(self.ask("GET", "/nope")[0], 404)
        self.assertEqual(self.ask("POST", "/api/jobs/nope", headers={"X-Jobs": "1"})[0], 404)

    def test_the_job_list_is_read_again_on_every_request(self):
        _, _, raw = self.ask("GET", "/api/jobs")
        self.assertEqual([r["id"] for r in json.loads(raw)], [f"{REPO_NAME}/watch", f"{REPO_NAME}/solo"])
        (self.repo / "jobs.toml").write_text(SETTINGS_MANIFEST.replace('title = "Solo"', 'title = "Solo"\nhidden = true'))
        _, _, raw = self.ask("GET", "/api/jobs")
        self.assertEqual([r["id"] for r in json.loads(raw)], [f"{REPO_NAME}/watch"])

    def test_the_power_switch_answers_with_the_job_and_refuses_an_uninstalled_one(self):
        status, out = self.post("/api/jobs/power", {"id": f"{REPO_NAME}/watch", "on": True})
        self.assertEqual(status, 200)
        self.assertFalse(out["ok"])
        self.assertIn("isn't installed", out["error"])
        self.launch_agents.mkdir()
        for label in ("test.lookout.helper", "test.lookout.poll"):
            (self.launch_agents / f"{label}.plist").write_text("")
        status, out = self.post("/api/jobs/power", {"id": f"{REPO_NAME}/watch", "on": True})
        self.assertTrue(out["ok"])
        self.assertTrue(out["job"]["on"])
        self.assertEqual(self.fake.loaded, {"test.lookout.helper", "test.lookout.poll"})

    def test_settings_save_through_the_route_and_a_bad_value_is_an_error_not_a_crash(self):
        status, out = self.post("/api/jobs/settings", {"id": f"{REPO_NAME}/watch", "values": {"lookback_days": "9"}})
        self.assertTrue(out["ok"])
        self.assertEqual(json.loads(self.cfg.read_text())["lookback_days"], 9)
        status, out = self.post("/api/jobs/settings", {"id": f"{REPO_NAME}/watch", "values": {"threshold": "2"}})
        self.assertEqual((status, out["ok"]), (200, False))
        self.assertIn("between 0 and 1", out["error"])

    def test_the_panel_routes_run_each_panels_command_and_ask_before_switching_off(self):
        code, _, raw = self.ask("GET", "/api/panels")  # declared in the manifest, but the command isn't there
        self.assertEqual(code, 200)
        found = json.loads(raw)
        self.assertEqual([p["id"] for p in found], [f"{REPO_NAME}/rooms"])
        self.assertIn("can't run", found[0]["error"])
        command = self.repo / "bin/rooms"
        command.parent.mkdir()
        garage = {"id": "garage", "title": "Garage", "on": True, "confirm_off": "Ash is in the garage."}
        (command.parent / "status.json").write_text(json.dumps({"items": [garage]}))
        command.write_text('#!/bin/sh\n[ "$2" = status ] && cat "$(dirname "$0")/status.json"\n')
        command.chmod(0o755)
        code, _, raw = self.ask("GET", "/api/panels")
        self.assertEqual(code, 200)
        self.assertEqual([i["id"] for i in json.loads(raw)[0]["items"]], ["garage"])
        power = f"{REPO_NAME}/rooms"
        self.assertEqual(self.post("/api/panels/power", {"id": power, "item": "nope", "on": True})[1],
                         {"ok": False, "error": "Rooms has no item 'nope'"})
        self.assertEqual(self.post("/api/panels/power", {"id": "other/rooms", "item": "garage", "on": True})[1],
                         {"ok": False, "error": "no panel named 'other/rooms'"})
        self.assertEqual(self.post("/api/panels/power", {"id": power, "item": "garage", "on": False})[1],
                         {"ok": False, "error": "Ash is in the garage.", "confirm": True})
        self.assertFalse((self.repo / "tmp/rooms/switch.log").exists())
        (self.repo / "jobs.toml").write_text(SETTINGS_MANIFEST.split("[panels.rooms]")[0])
        self.assertEqual(json.loads(self.ask("GET", "/api/panels")[2]), [])


class ServeCommand(unittest.TestCase):
    def test_serve_hands_its_flags_to_the_server(self):
        with mock.patch.object(server, "main", return_value=0) as main:
            self.assertEqual(cli.main(["serve", "--scan", "/ws", "--port", "9000"]), 0)
        main.assert_called_once_with(["--scan", "/ws", "--port", "9000"])

    def test_serve_still_starts_when_config_toml_is_broken_and_accepts_only_local_names(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = pin(self, "darwin", Path(tmp.name) / "config")
        config.mkdir()
        (config / "config.toml").write_text('colour = "red"\n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(server, "make_handler", return_value=BaseHTTPRequestHandler) as make, \
                mock.patch.object(server.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt):
            code = server.main(["--repo", tmp.name, "--port", "0"])
        self.assertEqual(code, 0)
        self.assertEqual(make.call_args.kwargs["allowed"], ())
        self.assertIn("unknown key 'colour'", err.getvalue())

    def test_serve_needs_somewhere_to_look(self):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(server, "ThreadingHTTPServer") as httpd:
            server.main([])
        self.assertEqual(stop.exception.code, 2)
        httpd.assert_not_called()


class CodeWatchTest(unittest.TestCase):
    def test_the_signature_changes_when_a_package_file_is_edited_added_or_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp)
            (package / "sub").mkdir()
            (package / "a.py").write_text("one")
            (package / "sub" / "b.py").write_text("two")
            (package / "notes.txt").write_text("not code")
            first = server.code_signature(package)
            (package / "notes.txt").write_text("still not code")
            self.assertEqual(server.code_signature(package), first)
            (package / "sub" / "b.py").write_text("three")
            edited = server.code_signature(package)
            (package / "c.py").write_text("")
            added = server.code_signature(package)
            (package / "a.py").unlink()
            self.assertEqual(len({first, edited, added, server.code_signature(package)}), 4)

    def test_the_server_is_shut_down_at_the_first_look_that_finds_new_code_and_not_before(self):
        looks = iter(["v1", "v1", "v1", "v2", "v2"])
        httpd, stopped = mock.Mock(), mock.Mock()
        stopped.wait.return_value = False
        with contextlib.redirect_stdout(io.StringIO()) as out:
            server.stop_when_code_changes(httpd, stopped, signature=lambda: next(looks), interval=7)
        self.assertEqual(stopped.wait.call_args_list, [mock.call(7)] * 3)
        httpd.shutdown.assert_called_once_with()
        self.assertIn("lookout's code changed on disk", out.getvalue())

    def test_a_server_that_is_stopping_anyway_ends_the_watch_without_a_shutdown(self):
        httpd, stopped = mock.Mock(), mock.Mock()
        stopped.wait.return_value = True
        server.stop_when_code_changes(httpd, stopped, signature=lambda: "v1")
        httpd.shutdown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
