"""Shared logging for scripts that run as launchd or systemd jobs.

Every script does `from lookout import joblog` and `log = joblog.get(__name__)`; importing this module configures
the one handler. Standard library only, and Python 3.9 compatible.

What goes where:
    print()      the command's output: what you run it to read or pipe, including a closing "Wrote X" line
    log.info     progress and status while working
    log.warning  something skipped while the run goes on
    log.error    a failure that ends with a non-zero exit
    sys.exit("message")   stays as it is; a Job logs its message as an error

Plain mode (the default): every log line goes to stderr. Info is the bare message, warnings read
"warning: msg", errors "error: msg". stdout carries only print() output.

Job mode (only while Job.run is going): every line starts with a local timestamp, info goes to stdout and warnings and
errors to stderr. launchd and systemd write both to one log file. Tracebacks follow their error line without a stamp.
Inside `with joblog.stamped():` lines get the same timestamp but all stay on stderr.

    job = joblog.Job("poll", log_path, title="Listing poll", push_app="my-app")
    sys.exit(job.run(body))

Job.run writes a start line, moves a log over about 1 MB aside to <log>.1, calls body, and writes
"<name> end: [details, ]N.N s, stop: <reason or none>, exit N". An exception is logged with its traceback,
exits 1, and pushes "<title> crashed" at most once a day, through the job's own push callable, else through its
push_app (the job's `push_app` in jobs.toml), else the shared "jobs" Pushover app (the secret
pushover-token-jobs). A failed push, or a missing token, is a
warning and is retried on the next crashing run. A push whose date can't be recorded isn't sent. The
once-a-day memory is a small JSON file next to the log (<log>.json). quiet=True drops the start line and
writes an end line only when something was logged, the exit was non-zero, or it's the first run of the day.
"""

import contextlib
import datetime
import functools
import json
import logging
import os
import sys
import time
from pathlib import Path

from lookout import jsonfile

ROTATE_LIMIT = 1_000_000
JOBS_APP = "jobs"  # the Pushover app for jobs without their own (secret pushover-token-jobs)

_active = None  # the Job whose run() is going
_stamping = False  # inside stamped()


class _Formatter(logging.Formatter):
    def format(self, record):
        tag = "error: " if record.levelno >= logging.ERROR else "warning: " if record.levelno >= logging.WARNING else ""
        lines = record.getMessage().splitlines() or [""]
        if _active is None and not _stamping:
            text = "\n".join([tag + lines[0]] + lines[1:])
        else:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S ", time.localtime(record.created))
            text = "\n".join(stamp + tag + line for line in lines)
        if record.exc_info:
            text += "\n" + self.formatException(record.exc_info)  # traceback lines stay unstamped
        return text


class _Handler(logging.Handler):
    def emit(self, record):
        # The stream is looked up per record so redirect_stdout/redirect_stderr capture it.
        try:
            stream = sys.stdout if _active is not None and record.levelno < logging.WARNING else sys.stderr
            stream.write(self.format(record) + "\n")
            stream.flush()
            if _active is not None:
                _active.logged += 1
        except Exception:
            self.handleError(record)


_BASE = logging.getLogger("lookout")
_BASE.setLevel(logging.INFO)
_BASE.propagate = False
if not any(getattr(h, "_joblog", False) for h in _BASE.handlers):
    _handler = _Handler()
    _handler.setFormatter(_Formatter())
    _handler._joblog = True
    _BASE.addHandler(_handler)


@contextlib.contextmanager
def stamped():
    """Start every log line with a local timestamp, as in job mode, without a Job's start and end lines, rotation,
    or crash push. Streams stay as in plain mode (everything to stderr)."""
    global _stamping
    previous, _stamping = _stamping, True
    try:
        yield
    finally:
        _stamping = previous


def get(name):
    return logging.getLogger("lookout." + name)


_log = get("joblog")


def _flat(message):
    return message.replace("\n", " | ")


def jobs_push(title, message, app=JOBS_APP):
    """Push through the shared jobs app, or through `app`. Raises push.PushError, including when a token
    is missing."""
    from lookout import push  # push imports joblog, so a top-level import would be circular

    push.send(title, message, app=app)


def failing(state, key, failed):
    """Count the runs in a row where one check failed, in state["failing"][key], and return the count (0 after a
    success). Gate an outage push on it, so a problem that clears on its own never reaches the phone. It counts
    runs, not clock time, so a Mac asleep between two failures doesn't look like a long outage."""
    runs = state.setdefault("failing", {})
    if failed:
        runs[key] = runs.get(key, 0) + 1
    else:
        runs.pop(key, None)
    return runs.get(key, 0)


def rotate(path, limit=ROTATE_LIMIT):
    """Move a log past limit bytes to <log>.1, replacing an older copy.

    launchd and systemd keep the moved file open, so the current run finishes in .1 and the next run starts a fresh log.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size > limit:
        os.replace(path, path.with_name(path.name + ".1"))
        _log.info(f"moved the log aside to {path.name}.1 ({size:,} bytes); the rest of this run writes there")


class Job:
    def __init__(self, name, log_path, *, title=None, push=None, push_app=None, log_hint=None,
                 today=datetime.date.today, dry_run=False, quiet=False):
        self.name = name  # the word in "<name> start", "<name> end: ...", "<name> crashed: ..."
        self.log_path = Path(log_path)
        self.title = title or name  # the crash push title is "<title> crashed"
        self.push = push  # (title, message) that sends a push and raises on failure; None uses push_app
        self.push_app = push_app  # the Pushover app for crash pushes when push is None; None is the shared jobs app
        self.log_hint = log_hint or str(log_path)  # how the push names the log
        self.today = today  # returns a datetime.date, for the once-a-day memory
        self.dry_run = dry_run
        self.quiet = quiet
        self.state_path = self.log_path.with_suffix(".json")
        self.details = []
        self.stop = None
        self.logged = 0

    def load_state(self):
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save_state(self, state):
        jsonfile.save(self.state_path, state, indent=None, sort_keys=False)

    def run(self, body):
        """Call body() as the job and return its exit code."""
        global _active
        previous, _active = _active, self
        self.logged = 0
        started = time.monotonic()
        dry = " (dry run)" if self.dry_run else ""
        try:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(line_buffering=True)  # so print output interleaves with log lines
            if not self.quiet:
                _log.info(f"{self.name} start{dry}")
            try:
                if not self.dry_run:
                    rotate(self.log_path)
                code = body() or 0
            except SystemExit as stop:
                if stop.code is None or isinstance(stop.code, int):
                    code = stop.code or 0
                else:
                    _log.error(str(stop.code))
                    code = 1
            except Exception as err:
                self.stop = "crash"
                code = 1
                self._crashed(err)
            elapsed = time.monotonic() - started
            due = self.quiet and not self.dry_run and self._first_today()
            if self.quiet and not (self.logged or code or due):
                return code
            parts = self.details + [f"{elapsed:.1f} s", f"stop: {self.stop or 'none'}", f"exit {code}"]
            _log.info(f"{self.name} end: " + ", ".join(parts) + dry)
            return code
        finally:
            _active = previous

    def _first_today(self):
        """True once per day: the first call on a date records it."""
        state = self.load_state()
        today = self.today().isoformat()
        if state.get("day_seen") == today:
            return False
        try:
            self.save_state(dict(state, day_seen=today))
        except OSError as err:
            _log.warning(f"couldn't record today's run ({err})")
        return True

    def _crashed(self, err):
        first = (str(err).splitlines() or [""])[0]
        _log.error(f"{self.name} crashed: {type(err).__name__}: {first}", exc_info=True)
        title = f"{self.title} crashed"
        message = f"{type(err).__name__}: {first}\nsee {self.log_hint} (or .1 after a rotation)"
        send = self.push or (functools.partial(jobs_push, app=self.push_app) if self.push_app else jobs_push)
        try:
            state, today = self.load_state(), self.today().isoformat()
            if state.get("crash_pushed") == today:
                return
            if self.dry_run:
                _log.info(f"dry run, would push: {title}: {_flat(message)}")
                return
            self.save_state(dict(state, crash_pushed=today))  # recorded first, so a push that can't be remembered never goes out
            try:
                send(title, message)
            except Exception as push_err:
                _log.warning(f"push failed for {title} ({push_err}); trying again next run")
                self.save_state(state)  # put the old date back so the next run tries again
                return
            _log.info(f"pushed: {title}: {_flat(message)}")
        except Exception as note_err:
            _log.error(f"couldn't send or record the crash notice ({type(note_err).__name__}: {note_err})")
