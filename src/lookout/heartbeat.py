"""Ping a dead-man check with this machine's state, so an outside service alerts when the pings stop.

Usage:
    .venv/bin/lookout heartbeat [--dry-run]

Every log line starts with a local timestamp, as in a joblog.Job. It isn't wrapped in a Job, so it never pushes
when it fails or crashes: the outside service alerts when the pings stop.

The ping URL is the secret `healthcheck-url` (see keychain.py), for example a Healthchecks.io check's ping URL.
That URL is the credential, so it is never printed or logged; messages name only its host. The command POSTs a short
plain-text report (host, uptime, load, free disk, memory and swap, failed lookout units) that the service shows on
the check's dashboard.

It always pings the success URL. It never reports a failed unit as a failure, because a job that exits non-zero on
purpose (a mail provider's outage, say) already pushes through joblog and mustn't page. The one exception is a root
filesystem with under LOW_DISK_PERCENT free, which POSTs to <url>/fail, since a full disk silently stops every job.

A ping is idempotent, so it is retried on connection errors, timeouts, 5xx answers, and 429 (honoring Retry-After)
with capped exponential backoff and jitter. Exits 0 once a ping lands and 1 when the last attempt fails or the
secret is missing. --dry-run prints the report and which URL it would use, and touches neither the secret nor the
network. Standard library only, and Python 3.9 compatible.
"""

import argparse
import http.client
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

from lookout import agents, joblog, keychain, machine, systemd

log = joblog.get(__name__)

SECRET = "healthcheck-url"
LOW_DISK_PERCENT = 5  # free space on / below this reports the check as failed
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


def build_body(host, uptime=None, load=None, disks=(), meminfo=None, failed=None):
    """The plain-text report. `disks` is [(label, info)]; `failed` is None when the units couldn't be listed."""
    lines = [f"host: {host}"]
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


def gather(proc=Path("/proc"), runner=None, home=None):
    """(report body, free percent of / or None) for this machine."""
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
    body = build_body(socket.gethostname(), uptime, load, disks, parse_meminfo(read_text(proc / "meminfo")),
                      failed_lookout_units(runner))
    return body, (root[0] if root else None)


def ping_url(url, root_free_percent):
    """The URL to POST to: the success URL, or <url>/fail when / is nearly full."""
    if root_free_percent is None or root_free_percent >= LOW_DISK_PERCENT:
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
        jitter=random.random):
    body, root_free = gather(proc, runner)
    if dry_run:
        failing = root_free is not None and root_free < LOW_DISK_PERCENT
        print(f"dry run, would POST to the {SECRET} secret's URL{' + /fail' if failing else ''}:\n{body}")
        return
    try:
        url = keychain.secret(SECRET).strip()
    except keychain.SecretError as err:
        raise HeartbeatError(str(err)) from None
    if not valid_url(url):
        raise HeartbeatError(f"the {SECRET} secret isn't an http(s) URL without spaces; store it with: {keychain.store_hint(SECRET)}")
    target = ping_url(url, root_free)
    post(target, body, opener=opener, sleep=sleep, jitter=jitter)
    if target != url:
        log.error(f"heartbeat: the root disk has under {LOW_DISK_PERCENT}% free; reported the check as failed")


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
