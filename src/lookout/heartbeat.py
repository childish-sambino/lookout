"""Ping a dead-man check with this machine's state, so an outside service alerts when the pings stop.

Usage:
    .venv/bin/lookout heartbeat [--dry-run]

Every log line starts with a local timestamp, as in a joblog.Job. It isn't wrapped in a Job, so it never pushes
when it fails or crashes: the outside service alerts when the pings stop.

The ping URL is the secret `healthcheck-url` (see keychain.py), for example a Healthchecks.io check's ping URL.
That URL is the credential, so it is never printed or logged; messages name only its host. The command POSTs a short
plain-text report (host, uptime, load, free disk, memory and swap, failed lookout units) that the service shows on
the check's dashboard.

It pings the success URL unless it finds a problem, then POSTs to <url>/fail, which makes the service alert, and puts
a `problems:` line first in the report. A problem is a root filesystem with under LOW_DISK_PERCENT free, memory with
under LOW_MEMORY_PERCENT available, swap more than HIGH_SWAP_PERCENT used, or a lookout unit that has stayed failed
for FAILED_UNIT_MINUTES across consecutive heartbeats. The service sends its own recovery notice when the next
success ping lands.

A job that fails once and recovers on its next run doesn't alert when it runs more often than every
FAILED_UNIT_MINUTES; a job on a longer interval stays failed until its next run, so one failure pages. A job that
exits non-zero on purpose (a mail provider's outage, say) already pushes through joblog, so only a unit that is still
failed an hour later counts as stuck. The first heartbeat that sees a unit failed records the time in
$XDG_STATE_HOME/lookout/heartbeat.json (~/.local/state/lookout/heartbeat.json by default). A unit that fails on every
run isn't listed as failed while it runs (it is active), so a recorded unit keeps its time while it is active or
activating and drops out only when it is inactive, meaning its last run succeeded. If that state can't be read, the
recorded units stay. Each run first waits a random 0 to SAMPLE_JITTER_MAX seconds, so it doesn't sample in lock-step
with a job on the same interval and always catch it mid-run. An unreadable state file is treated as empty. Where the
failed units can't be listed (macOS), the file is left alone.

A ping is idempotent, so it is retried on connection errors, timeouts, 5xx answers, and 429 (honoring Retry-After)
with capped exponential backoff and jitter. Exits 0 once a ping lands and 1 when the last attempt fails or the
secret is missing. --dry-run prints the report and which URL it would use, and touches neither the secret, the
network, nor the state file, and doesn't wait. Standard library only, and Python 3.9 compatible.
"""

import argparse
import http.client
import math
import os
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from lookout import agents, joblog, jsonfile, keychain, machine, systemd

log = joblog.get(__name__)

SECRET = "healthcheck-url"
LOW_DISK_PERCENT = 10  # free space on / below this reports the check as failed
LOW_MEMORY_PERCENT = 10  # MemAvailable below this share of MemTotal reports the check as failed
HIGH_SWAP_PERCENT = 50  # swap used above this share of SwapTotal reports the check as failed
FAILED_UNIT_MINUTES = 60  # a unit failed this long across heartbeats reports the check as failed
SAMPLE_JITTER_MAX = 90  # seconds; a run waits up to this long first, so it isn't in lock-step with a job's timer
ATTEMPTS = 5
BACKOFF_BASE = 2  # seconds before the second attempt; doubles each time
BACKOFF_CAP = 60
RETRY_AFTER_CAP = 120
TIMEOUT = 30
MAX_BODY = 10_000  # bytes; Healthchecks keeps up to 100 KB
GIB = 1024 ** 3


class HeartbeatError(Exception):
    pass


def gib(nbytes):
    return f"{nbytes / GIB:.1f} GiB"


def uptime_text(seconds):
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    return (f"{days}d " if days else "") + f"{hours}h {rest // 60}m"


def parse_meminfo(text):
    """{field: bytes} for the fields of /proc/meminfo's text (it reports kB)."""
    found = {}
    for line in (text or "").splitlines():
        match = re.match(r"^(\w+):\s+(\d+)\s*kB", line)
        if match:
            found[match.group(1)] = int(match.group(2)) * 1024
    return found


def memory_lines(meminfo):
    """The memory and swap lines for a parsed /proc/meminfo; nothing when it has no totals."""
    lines = []
    total, available = meminfo.get("MemTotal"), meminfo.get("MemAvailable")
    if total and available is not None:
        lines.append(f"memory: {gib(total - available)} used of {gib(total)}, {gib(available)} available")
    swap_total, swap_free = meminfo.get("SwapTotal"), meminfo.get("SwapFree")
    if swap_total is not None and swap_free is not None:
        lines.append(f"swap: {gib(swap_total - swap_free)} used of {gib(swap_total)}" if swap_total else "swap: none")
    return lines


def disk_info(path):
    """(free percent, free bytes, total bytes, device) for the filesystem under path, or None when it can't be read."""
    try:
        stat = os.statvfs(str(path))
        device = os.stat(str(path)).st_dev
    except OSError:
        return None
    total = stat.f_blocks * stat.f_frsize
    free = stat.f_bavail * stat.f_frsize
    return (100.0 * free / total if total else 0.0, free, total, device)


def disk_line(label, info):
    percent, free, total, _ = info
    return f"disk {label}: {percent:.0f}% free, {gib(free)} of {gib(total)}"


def parse_failed_units(text, is_lookout):
    """The names in `systemctl --user list-units --failed --plain --no-legend` output that is_lookout accepts."""
    names = []
    for line in (text or "").splitlines():
        fields = line.split()
        if fields and fields[0] in ("●", "*", "x"):
            fields = fields[1:]
        if fields and fields[0].endswith((".service", ".timer")) and is_lookout(fields[0]):
            names.append(fields[0])
    return names


def written_by_lookout(name, units=None):
    """Whether the user unit `name` is one lookout install wrote, which marks it with a header comment."""
    try:
        with open(str(Path(units or systemd.UNITS) / name)) as f:
            return f.readline().strip() == systemd.HEADER.strip()
    except OSError:
        return False


def failed_lookout_units(runner=None):
    """The failed lookout user units, or None on macOS and where systemd or its user manager can't answer."""
    if machine.is_mac():
        return None
    try:
        result = (runner or systemd.run)("systemctl", "--user", "list-units", "--failed", "--plain", "--no-legend")
    except agents.JobError:  # no systemctl: the report just leaves the line out
        return None
    if result.returncode != 0:
        return None
    return parse_failed_units(result.stdout, written_by_lookout)


def build_body(host, uptime=None, load=None, disks=(), meminfo=None, failed=None, problems=()):
    """The plain-text report. `disks` is [(label, info)]; `failed` is None when the units couldn't be listed;
    `problems` become a first line."""
    lines = ["problems: " + "; ".join(problems)] if problems else []
    lines.append(f"host: {host}")
    if uptime is not None:
        lines.append(f"uptime: {uptime_text(uptime)}")
    if load:
        lines.append("load: " + " ".join(f"{x:.2f}" for x in load))
    lines += [disk_line(label, info) for label, info in disks if info]
    lines += memory_lines(meminfo or {})
    if failed is not None:
        lines.append("failed units: " + (", ".join(failed) if failed else "none"))
    return "\n".join(lines)[:MAX_BODY]


def read_text(path):
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def state_path():
    """Where the first-seen times of failed units are kept."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "lookout" / "heartbeat.json"


def load_failed_since(path):
    """{unit: epoch seconds it was first seen failed} from the state file; empty when it is missing or unreadable,
    and an entry whose name isn't a unit name or whose value isn't a finite number is left out (names go to systemctl
    as arguments)."""
    try:
        data = jsonfile.load(path, {})
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    found = {}
    for name, when in data.items():
        if not systemd.UNIT_NAME.match(name) or name.startswith("-"):
            continue
        if isinstance(when, bool) or not isinstance(when, (int, float)):
            continue
        try:
            when = float(when)
        except OverflowError:  # an integer too big for a float
            continue
        if math.isfinite(when):
            found[name] = when
    return found


def inactive_units(names, runner=None):
    """The units among `names` that systemd reports as inactive, which means their last run succeeded. Empty when
    systemd can't answer, so the caller keeps what it has."""
    if not names:
        return set()
    try:
        result = (runner or systemd.run)("systemctl", "--user", "show", "-p", "Id", "-p", "ActiveState", *names)
    except agents.JobError:
        return set()
    if result.returncode != 0:
        return set()
    inactive = set()
    for block in (result.stdout or "").split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("ActiveState") == "inactive" and fields.get("Id") in names:
            inactive.add(fields["Id"])
    return inactive


def stuck_units(failed, path, now, save=True, runner=None):
    """["<unit> failed for N min", ...] for the units in `failed` that have stayed failed for FAILED_UNIT_MINUTES.
    Records when each was first seen failed in the state file. A recorded unit that isn't failed now stays recorded
    unless systemd reports it inactive, since a service that fails on every run is active while it runs. A timer
    is active whenever it is healthy, so a recorded timer drops out as soon as it isn't failed. Nothing is
    read or written when `failed` is None (the units couldn't be listed), or written when save is false."""
    if failed is None:
        return []
    before = load_failed_since(path)
    running = [name for name in before if name not in failed and name.endswith(".service")]
    gone = inactive_units(running, runner)
    after = {name: since for name, since in before.items() if name in running and name not in gone}
    after.update({name: min(before.get(name, now), now) for name in failed})
    if save and after != before:
        try:
            jsonfile.save(path, after)
        except OSError as err:
            log.warning(f"heartbeat: couldn't write {path}: {err}")
    minutes = {name: int((now - after[name]) // 60) for name in failed}
    return [f"{name} failed for {mins} min" for name, mins in minutes.items() if mins >= FAILED_UNIT_MINUTES]


def resource_problems(root, meminfo):
    """What is wrong with the root disk (disk_info's answer for /), memory, and swap."""
    problems = []
    if root is not None and root[0] < LOW_DISK_PERCENT:
        problems.append(f"root disk {root[0]:.0f}% free")
    total, available = meminfo.get("MemTotal"), meminfo.get("MemAvailable")
    if total and available is not None and 100.0 * available / total < LOW_MEMORY_PERCENT:
        problems.append(f"memory {100.0 * available / total:.0f}% available")
    swap_total, swap_free = meminfo.get("SwapTotal"), meminfo.get("SwapFree")
    if swap_total and swap_free is not None:
        used = 100.0 * (swap_total - swap_free) / swap_total
        if used > HIGH_SWAP_PERCENT:
            problems.append(f"swap {used:.0f}% used")
    return problems


def gather(proc=Path("/proc"), runner=None, home=None, state=None, now=None, save=True):
    """(report body, problems) for this machine. `state` is the state file's path and `now` the epoch seconds;
    save=False leaves the state file as it is."""
    uptime = None
    fields = read_text(proc / "uptime").split()
    if fields:
        try:
            uptime = float(fields[0])
        except ValueError:
            pass
    try:
        load = os.getloadavg()
    except (OSError, AttributeError):
        load = None
    root = disk_info("/")
    disks = [("/", root)]
    home_disk = disk_info(home or Path.home())
    if home_disk and (root is None or home_disk[3] != root[3]):
        disks.append(("~", home_disk))
    meminfo = parse_meminfo(read_text(proc / "meminfo"))
    failed = failed_lookout_units(runner)
    problems = resource_problems(root, meminfo)
    problems += stuck_units(failed, state or state_path(), time.time() if now is None else now, save, runner)
    body = build_body(socket.gethostname(), uptime, load, disks, meminfo, failed, problems)
    return body, problems


def ping_url(url, failing):
    """The URL to POST to: the success URL, or <url>/fail when the report found a problem."""
    if not failing:
        return url
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/fail"))


def valid_url(url):
    """Whether url is an http(s) URL with a host and no whitespace or control characters, which http.client refuses
    with an error that quotes the path."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and not re.search(r"[\s\x00-\x1f\x7f]", url)


def _retry_after(err):
    value = (err.headers.get("Retry-After") if err.headers else None) or ""
    return min(int(value), RETRY_AFTER_CAP) if value.strip().isdigit() else 0


def _scrub(text, url):
    """text with the URL, and the path and query that carry its secret, replaced by <url>."""
    text = str(text)
    parts = urlsplit(url)
    for secret in (url, parts.path, parts.query):
        if len(secret) > 1:
            text = text.replace(secret, "<url>")
    return text


def post(url, body, *, opener=urllib.request.urlopen, sleep=time.sleep, jitter=random.random):
    """POST body to url, retrying what can be retried. Raises HeartbeatError after the last attempt, or at once for
    an answer a retry can't change. Messages never contain the URL."""
    host = urlsplit(url).hostname or "the ping host"
    request = urllib.request.Request(url, data=body.encode(), headers={"User-Agent": "lookout-heartbeat/1.0",
                                                                         "Content-Type": "text/plain"})
    problem = ""
    for attempt in range(1, ATTEMPTS + 1):
        wait = 0
        try:
            with opener(request, timeout=TIMEOUT) as response:
                response.read()
        except urllib.error.HTTPError as err:
            err.close()
            if err.code != 429 and err.code < 500:
                raise HeartbeatError(f"{host} answered HTTP {err.code}, which a retry won't change") from None
            problem = f"{host} answered HTTP {err.code}"
            wait = _retry_after(err) if err.code == 429 else 0
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as err:
            reason = err.reason if isinstance(err, urllib.error.URLError) else err
            problem = f"{host} unreachable ({_scrub(reason, url)})"
        else:
            if attempt > 1:
                log.info(f"heartbeat: {host} answered on attempt {attempt}, after: {problem}")
            return attempt
        if attempt == ATTEMPTS:
            break
        delay = max(wait, min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (attempt - 1)) * (0.5 + jitter() / 2))
        log.warning(f"heartbeat: attempt {attempt} failed, {problem}; retrying in {delay:.0f} s")
        sleep(delay)
    raise HeartbeatError(f"{problem}; gave up after {ATTEMPTS} attempts")


def run(*, dry_run=False, proc=Path("/proc"), runner=None, opener=urllib.request.urlopen, sleep=time.sleep,
        jitter=random.random, state=None, now=None, spread=SAMPLE_JITTER_MAX):
    if dry_run:
        body, problems = gather(proc, runner, state=state, now=now, save=False)
        print(f"dry run, would POST to the {SECRET} secret's URL{' + /fail' if problems else ''}:\n{body}")
        return
    try:
        url = keychain.secret(SECRET).strip()
    except keychain.SecretError as err:
        raise HeartbeatError(str(err)) from None
    if not valid_url(url):
        raise HeartbeatError(f"the {SECRET} secret isn't an http(s) URL without spaces; store it with: {keychain.store_hint(SECRET)}")
    if spread:
        delay = jitter() * spread
        if sys.stderr.isatty():
            print(f"waiting {delay:.0f} s before sampling, so the sample doesn't line up with the jobs' timers",
                  file=sys.stderr)
        sleep(delay)
    body, problems = gather(proc, runner, state=state, now=now)
    post(ping_url(url, bool(problems)), body, opener=opener, sleep=sleep, jitter=jitter)
    if problems:
        log.error(f"heartbeat: reported the check as failed: {'; '.join(problems)}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="lookout heartbeat", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    with joblog.stamped():
        try:
            run(dry_run=args.dry_run)
        except HeartbeatError as err:
            log.error(f"heartbeat: {err}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
