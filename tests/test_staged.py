"""Tests for staged deploys: `deploy --when-idle` here, and `stage` and `apply_all` on the target. ssh, rsync, and
the target's commands are faked with runners that record each call."""

import contextlib
import datetime
import io
import json
import os
import stat
import subprocess
import time
from unittest import mock

import lookout
from lookout import cli, deploy, staged
from test_deploy import MANIFEST, PROBE, DeployCase, FakeRunner, ReceiveCase, put

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 3, 2, 18, 0, tzinfo=UTC)
BUSY = ["{python}", "-I", "scripts/a.py", "busy"]
THERE = PROBE.replace("repo=no", "repo=yes")


class StageHereTest(DeployCase):
    """The deploying machine's half. The xbox job has a `busy` command, which a staged deploy doesn't ask here."""

    manifest_text = MANIFEST.replace('files = ["data/xbox"]\n', f'files = ["data/xbox"]\nbusy = {json.dumps(BUSY)}\n')

    def test_the_code_goes_beside_the_live_folders_and_the_target_is_handed_the_stage(self):
        self.runner = FakeRunner(probe=THERE)
        self.assertEqual(self.deploy(when_idle=True, not_before="2026-03-02T21:05:00Z", stage_id="s1"), 0)
        probe, copies, last = self.runner.calls[0], self.runner.calls[1:3], self.runner.calls[-1]
        # The stage's own folder is made and nothing else there is removed: an older stage stays whole until the
        # target has taken this one.
        self.assertIn("\nmkdir -p workspace/.staged/homeroom/s1\n", probe[1])
        self.assertNotIn("rm ", probe[1])
        self.assertNotIn("scripts/a.py busy", probe[1])   # nothing running is touched, so nobody is asked
        self.assertEqual([call[0][-1].split(":")[1] for call in copies],
                         ["workspace/.staged/homeroom/s1/lookout/", "workspace/.staged/homeroom/s1/homeroom/"])
        # Seeds still go to the live repo, only where it lacks them; the setup waits for the target to apply.
        self.assertEqual(self.runner.kinds()[3], "seed")
        self.assertTrue(self.runner.call("seed")[0][-1].endswith(":workspace/homeroom/"))
        self.assertEqual(len(self.runner.calls), 5)
        self.assertTrue(last[0][-1].endswith("cd workspace/homeroom && exec .venv/bin/lookout _stage"))
        request = json.loads(last[1])
        self.assertTrue(staged.valid(request))
        self.assertEqual((request["id"], request["repo"], request["not_before"], request["payload"]["jobs"]),
                         ("s1", "homeroom", "2026-03-02T21:05:00Z", ["duo", "xbox"]))
        self.assertEqual(request["busy"], [["xbox", [".venv/bin/python", "-I", "scripts/a.py", "busy"]]])
        self.assertEqual(request["setup"], list(deploy.default_setup("lookout")))
        self.assertIn("pushover-token-demo", request["payload"]["secrets"])
        self.assertIn("staged homeroom on server", self.out)

    def test_a_first_deploy_and_one_that_overwrites_state_cant_be_staged(self):
        with self.assertRaisesRegex(deploy.DeployError, "first deploy can't be staged"):
            self.deploy(when_idle=True)
        self.assertEqual(self.runner.kinds(), ["probe"])
        self.runner = FakeRunner(probe=THERE)
        with self.assertRaisesRegex(deploy.DeployError, "can't be staged"):
            self.deploy(when_idle=True, overwrite_files=True, only=["duo"])
        self.assertEqual(self.runner.calls, [])
        with self.assertRaisesRegex(deploy.DeployError, "pick one"):
            self.deploy(when_idle=True, force=True)

    def test_each_stage_gets_an_id_of_its_own_that_is_a_plain_folder_name(self):
        self.runner = FakeRunner(probe=THERE)
        self.deploy(when_idle=True)
        first = json.loads(self.runner.calls[-1][1])["id"]
        self.runner = FakeRunner(probe=THERE)
        self.deploy(when_idle=True)
        second = json.loads(self.runner.calls[-1][1])["id"]
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")

    def test_the_repo_whose_job_applies_staged_deploys_cant_be_staged_itself(self):
        put(self.repo, "jobs.toml", self.manifest_text.replace('"scripts/a.py", "xbox"]', '"-m", "lookout", "apply-staged"]'))
        with self.assertRaisesRegex(deploy.DeployError, "xbox is the job that applies staged deploys"):
            self.deploy(when_idle=True, allow_dirty=True)
        self.assertEqual(self.runner.calls, [])

    def test_while_a_stage_is_being_applied_nothing_else_is_deployed_or_staged(self):
        for staging in (True, False):
            self.runner = FakeRunner(probe=THERE + "busy=xbox 1 \nstaged=yes\napplying=yes\n")
            with self.assertRaisesRegex(deploy.DeployError, "being applied on server right now"):
                self.deploy(when_idle=staging)
            self.assertEqual(self.runner.kinds(), ["probe"])

    def test_an_ordinary_deploy_drops_what_is_staged_before_it_copies_anything(self):
        self.runner = FakeRunner(probe=THERE + "busy=xbox 1 \nstaged=yes\n")
        self.assertEqual(self.deploy(), 0)
        drop = self.runner.calls[1]
        self.assertEqual(drop[0][-1], 'rm -f "$HOME/.config/lookout/staged/homeroom.json" && '
                                      "rm -rf workspace/.staged/homeroom")
        self.assertTrue(self.runner.kinds()[2].startswith("copy "))
        self.runner = FakeRunner(probe=THERE + "busy=xbox 1 \n")   # nothing staged, so no such step
        self.deploy()
        self.assertTrue(self.runner.kinds()[1].startswith("copy "))

    def test_the_probe_says_whether_a_stage_waits_and_whether_it_is_being_applied(self):
        home = self.dir / "home"
        path = put(home, ".config/lookout/staged/homeroom.json", '{\n  "id": "s1"\n}\n')
        script = deploy.probe_script(str(self.dir / "ws"), str(self.dir / "ws" / "homeroom"))

        def probe():
            out = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True, check=True,
                                 env={"HOME": str(home), "PATH": "/usr/bin:/bin"}).stdout
            found = deploy.parse_probe(out)
            return found.get("staged"), found.get("applying")
        self.assertEqual(probe(), ("yes", None))
        path.write_text('{\n  "applying": "2026-03-02T18:00:00Z",\n  "id": "s1"\n}\n')
        self.assertEqual(probe(), ("yes", "yes"))
        path.write_text('{\n  "applying": "2026-03-02T18:00:00Z",\n  "failed": "setup failed",\n  "id": "s1"\n}\n')
        self.assertEqual(probe(), ("yes", None))
        path.unlink()
        self.assertEqual(probe(), (None, None))

    def test_a_target_whose_lookout_has_no_stage_command_says_to_deploy_directly_once(self):
        self.runner = FakeRunner(probe=THERE, fail={"setup": 2})   # the fake files the _stage call under "setup"
        with self.assertRaisesRegex(deploy.DeployError, "predates staged deploys"):
            self.deploy(when_idle=True)

    def test_not_before_is_the_next_time_the_local_clock_reads_it(self):
        now = datetime.datetime(2026, 3, 2, 13, 30)
        with mock.patch.dict("os.environ", {"TZ": "America/Chicago"}):
            time.tzset()
            self.addCleanup(time.tzset)
            self.assertEqual(cli.not_before("15:05", now), "2026-03-02T21:05:00Z")
            self.assertEqual(cli.not_before("09:00", now), "2026-03-03T15:00:00Z")
            # The clocks go forward on March 8, 2026: 9:00 the next morning is an hour sooner than a fixed offset says.
            self.assertEqual(cli.not_before("09:00", datetime.datetime(2026, 3, 7, 13, 30)), "2026-03-08T14:00:00Z")
        with self.assertRaisesRegex(deploy.DeployError, "HH:MM"):
            cli.not_before("soon", now)


class Target:
    """The target's commands: records each call, and answers `busy` with the code set for it."""

    def __init__(self, busy=1, fail=None):
        self.busy, self.fail, self.calls = busy, fail or {}, []

    def __call__(self, argv, **kwargs):
        kind = ("copy" if argv[0] == "rsync" else "setup" if argv[0] == "sh" else
                "receive" if argv[-1] == "_receive" else "busy")
        self.calls.append((kind, list(argv), kwargs))
        return subprocess.CompletedProcess(argv, self.busy if kind == "busy" else self.fail.get(kind, 0), "", "")

    def kinds(self):
        return [kind for kind, _, _ in self.calls]


class StageThereTest(ReceiveCase):
    """The target's half, as Linux with the file backend for secrets."""

    def setUp(self):
        super().setUp()
        put(self.repo, ".venv/bin/lookout")
        self.pushed = []
        # A target's lookout is a plain copy with no .git, which is where these commands run.
        self.plain = self.workspace / "lookout-copy"
        put(self.plain, "src/lookout/__init__.py")
        self.assertEqual(self.plain.parent, self.workspace)

    def request(self, **changes):
        base = {"id": "s1", "payload": self.payload_for(), "repo": "homeroom",
                "setup": ["uv pip install -e ../lookout"],
                "busy": [["xbox", [".venv/bin/python", "-I", "scripts/a.py", "busy"]]], "not_before": None}
        base.update(changes)
        return base

    def stage(self, **changes):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = staged.stage(self.request(**changes), self.workspace, NOW)
        self.out = out.getvalue()
        return code

    def apply(self, target, now=NOW):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return staged.apply_all(self.workspace, now, runner=target,
                                    notify=lambda title, message: self.pushed.append(title))

    def test_staging_stores_the_secrets_now_and_keeps_the_rest_in_a_private_file_without_them(self):
        self.assertEqual(self.stage(), 0)
        self.assertEqual((self.secrets / "gmail-app-password").read_text().strip(), "g")
        path = self.config_dir / "staged" / "homeroom.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        kept = json.loads(path.read_text())
        self.assertEqual((kept["payload"]["secrets"], kept["staged_at"]), ({}, "2026-03-02T18:00:00Z"))
        self.assertEqual(list(staged.pending()), ["homeroom"])
        self.assertIn("staged 2026-03-02T18:00:00Z, waiting", staged.describe(staged.pending()["homeroom"]))
        with self.assertRaisesRegex(deploy.DeployError, "bad staged deploy"):
            staged.stage(self.request(busy=[["xbox", "rm -rf"]]), self.workspace, NOW)
        for bad in ({"repo": "../homeroom"}, {"id": ".."}, {"id": "a/b"}):
            with self.assertRaisesRegex(deploy.DeployError, "bad staged deploy"):
                staged.stage(self.request(**bad), self.workspace, NOW)

    def test_a_stage_waits_while_a_job_is_busy_or_gives_no_answer_and_is_applied_once_idle(self):
        self.stage()
        put(self.workspace, ".staged/homeroom/s1/homeroom/jobs.toml")
        for code, why in ((0, "xbox is busy"), (2, "can't tell whether xbox is busy (its busy command exited 2)")):
            target = Target(busy=code)
            self.assertEqual(self.apply(target), 0)
            self.assertEqual(target.kinds(), ["busy"])
            self.assertEqual(staged.pending()["homeroom"]["waiting"], why)
        self.assertEqual(self.pushed, ["Staged deploy of homeroom is stuck"])   # no answer would wait for good
        self.pushed.clear()
        self.assertEqual((target.calls[0][2]["cwd"], target.calls[0][2]["timeout"]), (str(self.repo), 60))
        target = Target()
        self.assertEqual(self.apply(target), 1)
        self.assertEqual(target.kinds(), ["busy", "copy", "copy", "setup", "receive"])
        copy = target.calls[1]
        self.assertEqual(copy[1][-2:], [f"{self.workspace}/.staged/homeroom/s1/homeroom/",
                                        f"{self.workspace}/homeroom/"])
        self.assertEqual(copy[2]["input"], "jobs.toml\n")   # only the files the stage lists
        self.assertIn("uv pip install -e ../lookout", target.calls[3][2]["input"])
        receive = target.calls[4]
        self.assertEqual((receive[1], receive[2]["cwd"]), ([str(self.repo / ".venv/bin/lookout"), "_receive"],
                                                           str(self.repo)))
        self.assertEqual(json.loads(receive[2]["input"])["jobs"], ["duo", "xbox"])
        self.assertEqual(receive[2]["env"][staged.APPLYING], "s1")
        self.assertEqual((staged.pending(), self.pushed), ({}, ["Deployed homeroom"]))
        self.assertFalse((self.workspace / ".staged" / "homeroom" / "s1").exists())
        self.assertEqual(self.apply(Target()), 0)

    def test_a_stage_cut_off_partway_is_marked_failed_and_pushed_and_never_applied_twice(self):
        self.stage()

        def dies(argv, **kwargs):
            if argv[0] == "sh":
                raise OSError("no sh")
            return subprocess.CompletedProcess(argv, 1 if argv[-1] == "busy" else 0, "", "")
        self.assertEqual(self.apply(dies), 0)
        self.assertIn("OSError while applying", staged.pending()["homeroom"]["failed"])
        # A run that died outright leaves the stage marked as being applied; the next run finds it.
        staged._write(dict(self.request(), staged_at="2026-03-02T18:00:00Z", applying="2026-03-02T18:00:00Z"))
        target = Target()
        self.assertEqual(self.apply(target), 0)
        self.assertEqual(target.calls, [])
        self.assertIn("cut off while being applied", staged.pending()["homeroom"]["failed"])
        self.assertEqual(self.pushed, ["Staged deploy of homeroom failed"] * 2)

    def test_a_newer_stage_that_arrives_during_a_check_or_an_apply_is_left_whole(self):
        self.stage()
        newer = dict(self.request(id="s2"), staged_at="2026-03-02T18:30:00Z")

        class Restaged(Target):
            def __call__(inner, argv, **kwargs):
                if argv[-1] == "busy":
                    staged._write(newer)   # the laptop staged again while this run was asking
                return super().__call__(argv, **kwargs)
        target = Restaged(busy=0)
        self.assertEqual(self.apply(target), 0)
        self.assertEqual(staged.pending()["homeroom"], newer)   # no "waiting" written over it
        staged._write(dict(self.request(), staged_at="2026-03-02T18:00:00Z"))

        class RestagedLate(Target):
            def __call__(inner, argv, **kwargs):
                if argv[-1] == "_receive":
                    staged._write(newer)
                return super().__call__(argv, **kwargs)
        put(self.workspace, ".staged/homeroom/s2/homeroom/jobs.toml")
        self.assertEqual(self.apply(RestagedLate()), 1)
        self.assertEqual(staged.pending()["homeroom"], newer)
        self.assertTrue((self.workspace / ".staged/homeroom/s2/homeroom/jobs.toml").exists())

    def test_staging_again_clears_the_older_copies_and_is_refused_while_one_is_being_applied(self):
        self.stage()
        put(self.workspace, ".staged/homeroom/s1/homeroom/jobs.toml")
        put(self.workspace, ".staged/homeroom/s2/homeroom/jobs.toml")
        self.stage(id="s2")
        self.assertEqual([path.name for path in (self.workspace / ".staged/homeroom").iterdir()], ["s2"])
        staged._write(dict(staged.pending()["homeroom"], applying="2026-03-02T18:00:00Z"))
        with self.assertRaisesRegex(deploy.DeployError, "being applied right now"):
            self.stage(id="s3")
        self.assertEqual(staged.pending()["homeroom"]["id"], "s2")

    def test_a_lookout_deployed_after_the_stage_was_made_is_not_put_back(self):
        self.stage()
        record = put(self.config_dir, "deployed/lookout.files", "src/lookout/new.py\n")
        later = (NOW + datetime.timedelta(minutes=5)).timestamp()
        os.utime(str(record), (later, later))
        target = Target()
        self.assertEqual(self.apply(target, NOW + datetime.timedelta(minutes=10)), 1)
        self.assertEqual([call[1][-1] for call in target.calls if call[0] == "copy"], [f"{self.workspace}/homeroom/"])
        self.assertEqual(list(json.loads(target.calls[-1][2]["input"])["trees"]), ["homeroom"])

    def test_a_stage_with_a_time_is_left_alone_until_then(self):
        self.stage(not_before="2026-03-02T21:05:00Z")
        target = Target()
        self.assertEqual(self.apply(target), 0)
        self.assertEqual(target.calls, [])
        self.assertEqual(self.apply(target, NOW + datetime.timedelta(hours=4)), 1)

    def test_a_stage_that_fails_is_kept_marked_pushed_once_and_not_tried_again(self):
        self.stage()
        target = Target(fail={"setup": 1})
        self.assertEqual(self.apply(target), 0)
        self.assertEqual(target.kinds(), ["busy", "copy", "copy", "setup"])
        self.assertIn("setup failed", staged.pending()["homeroom"]["failed"])
        self.assertIn("failed: setup failed", staged.describe(staged.pending()["homeroom"]))
        self.assertEqual(self.apply(Target()), 0)
        self.assertEqual(self.pushed, ["Staged deploy of homeroom failed"])

    def test_an_ordinary_deploy_and_a_cancel_drop_what_was_staged(self):
        self.stage()
        put(self.workspace, ".staged/homeroom/s1/homeroom/jobs.toml")
        with mock.patch.dict("os.environ", {staged.APPLYING: "s1"}):   # its own apply's receive leaves it be
            self.receive(self.payload_for())
        self.assertEqual(list(staged.pending()), ["homeroom"])
        self.receive(self.payload_for())
        self.assertIn("dropped the deploy that was staged for homeroom", self.out)
        self.assertEqual(staged.pending(), {})
        self.assertFalse((self.workspace / ".staged" / "homeroom").exists())
        self.stage()
        with mock.patch.object(lookout, "__file__", str(self.plain / "src" / "lookout" / "__init__.py")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["staged"]), 0)
            self.assertEqual(cli.main(["staged", "--cancel", "homeroom"]), 0)
            self.assertEqual(cli.main(["staged"]), 0)
        self.assertEqual([line.split(",")[0] for line in out.getvalue().splitlines()],
                         ["homeroom: staged 2026-03-02T18:00:00Z", "dropped the deploy staged for homeroom",
                          "nothing is staged"])

    def test_a_cancel_that_names_a_path_removes_nothing(self):
        put(self.repo, "data/keep.json", "{}")
        for name in ("../homeroom", "..", ".", str(self.repo), "homeroom/data"):
            with self.assertRaisesRegex(deploy.DeployError, "isn't a repo's folder name"):
                staged.discard(name, self.workspace)
        with mock.patch.object(lookout, "__file__", str(self.plain / "src" / "lookout" / "__init__.py")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["staged", "--cancel", "../homeroom"]), 1)
        self.assertTrue((self.repo / "data/keep.json").exists())

    def test_the_timers_command_applies_what_is_staged_from_a_lookout_that_is_not_a_git_checkout(self):
        self.stage()
        calls = []

        def idle(argv, **kwargs):
            calls.append(argv[0])
            return subprocess.CompletedProcess(argv, 1 if argv[-1] == "busy" else 0, "", "")
        with mock.patch.object(lookout, "__file__", str(self.plain / "src" / "lookout" / "__init__.py")), \
                mock.patch.object(subprocess, "run", idle), mock.patch.object(staged, "_push", lambda *a: None), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(staged.workspace(), self.workspace)
            self.assertEqual(cli.main(["apply-staged"]), 0)
        self.assertEqual(calls[-1], str(self.repo / ".venv/bin/lookout"))
        self.assertEqual(staged.pending(), {})

    def test_the_hidden_stage_command_reads_the_stage_from_stdin(self):
        with mock.patch.object(lookout, "__file__", str(self.plain / "src" / "lookout" / "__init__.py")), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(self.request()))), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["_stage"]), 0)
        self.assertEqual(staged.pending()["homeroom"]["id"], "s1")
