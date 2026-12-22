"""The Jobs page: http://localhost:8765/jobs shows the background jobs of every jobs.toml it finds, each with an
on/off switch and its settings, and every panel's items, which the panel's own command reports and switches.

    lookout serve --scan DIR [--scan DIR ...] [--repo DIR ...] [--port N]

--scan DIR reads `<DIR>/*/jobs.toml` (skipping linked git worktrees), and --repo DIR names one repo. Both are read
again on every request, so an edit to a jobs.toml shows on the next refresh. Standard library only.

The page loads lookout's code once, so after a deploy or an upgrade replaces that code it would read newer
jobs.toml files with old rules. Run as a job (no terminal), it stops when the package's files change, and its
keep_alive agent starts it again on the new code.
"""

import argparse
import json
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from lookout import machine, staged
from lookout.agents import JobError
from lookout.dashboard import panels, registry
from lookout.dashboard.registry import Sources

PORT = 8765
PAGE_DIR = Path(__file__).resolve().parent
STATIC = PAGE_DIR / "static"
PACKAGE = PAGE_DIR.parent
CODE_CHECK = 30  # seconds between looks at the package's files
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".woff2": "font/woff2"}


def hosts(port, allowed=()):
    return {f"localhost:{port}", f"127.0.0.1:{port}"} | set(allowed)


def request_ok(headers, port=PORT, allowed=()):
    """Job changes start and stop launchd or systemd agents and rewrite config files, so they only come from this
    page: the custom header can't be sent cross-site without a CORS preflight, which this server never answers."""
    origin = headers.get("Origin")
    origins = {f"http://{h}" for h in hosts(port, allowed)} | {f"https://{h}" for h in allowed}
    return host_ok(headers, port, allowed) and headers.get("X-Jobs") == "1" and (origin is None or origin in origins)


def host_ok(headers, port=PORT, allowed=()):
    """The jobs page shows log tails and deal contacts, so it answers only to this machine's own names and the
    configured allowed_hosts: a page on another site that rebinds its domain to 127.0.0.1 still sends its own Host."""
    return headers.get("Host") in hosts(port, allowed)


def static_file(rel):
    """(bytes, content type) for a file under static/, or None. Only the types the page uses, and nothing outside."""
    path = (STATIC / rel).resolve()
    if path.suffix not in STATIC_TYPES or not path.is_relative_to(STATIC.resolve()) or not path.is_file():
        return None
    return path.read_bytes(), STATIC_TYPES[path.suffix]


def make_handler(sources, port=PORT, runner=None, allowed=()):
    """The request handler for these sources, answering to localhost on `port` and the `allowed` host names.
    `runner` replaces the commands that drive launchd or systemd."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, body, kind="text/html; charset=utf-8", code=200, headers=()):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not host_ok(self.headers, port, allowed):
                self.send("refused", "text/plain", 403)
                return
            path = urlparse(self.path).path
            try:
                if path == "/":
                    self.send("", "text/plain", 302, headers=[("Location", "/jobs")])
                elif path == "/jobs":
                    self.send((PAGE_DIR / "jobs.html").read_text())
                elif path.startswith("/static/"):
                    found = static_file(path[len("/static/"):])
                    self.send(found[0], found[1]) if found else self.send("not found", "text/plain", 404)
                elif path == "/api/jobs":
                    self.send(json.dumps(registry.all_status(sources, runner)), "application/json")
                elif path == "/api/staged":
                    self.send(json.dumps(staged.summary()), "application/json")
                elif path == "/api/panels":
                    self.send(json.dumps([panels.status(p) for p in registry.all_panels(sources)]), "application/json")
                else:
                    self.send("not found", "text/plain", 404)
            except Exception as e:
                traceback.print_exc()
                self.send(f"error: {e}", "text/plain", 500)

        def do_POST(self):
            if not request_ok(self.headers, port, allowed):
                self.send(json.dumps({"ok": False, "error": "refused"}), "application/json", 403)
                return
            path = urlparse(self.path).path
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if path == "/api/jobs/power":
                    out = {"ok": True, "job": registry.set_on(sources, body.get("id", ""), bool(body.get("on")), runner)}
                elif path == "/api/jobs/settings":
                    out = {"ok": True, "job": registry.save_settings(sources, body.get("id", ""),
                                                                      body.get("values") or {}, runner)}
                elif path == "/api/panels/power":
                    found = registry.find_panel(sources, body.get("id", ""))
                    item = None if body.get("all") is True else body.get("item")
                    if item is not None and not isinstance(item, str):
                        raise ValueError("Name one item, or send all")
                    if item is None and body.get("all") is not True:
                        raise ValueError("Name one item, or send all")
                    out = {"ok": True, "panel": panels.power(found, item, bool(body.get("on")), bool(body.get("force")))}
                elif path == "/api/panels/cancel":
                    found = registry.find_panel(sources, body.get("id", ""))
                    out = {"ok": True, "panel": panels.cancel(found, body.get("item", ""))}
                else:
                    self.send("not found", "text/plain", 404)
                    return
                self.send(json.dumps(out), "application/json")
            except panels.NeedsConfirm as e:
                self.send(json.dumps({"ok": False, "error": str(e), "confirm": True}), "application/json")
            except (JobError, ValueError) as e:
                self.send(json.dumps({"ok": False, "error": str(e)}), "application/json")
            except Exception as e:
                traceback.print_exc()
                self.send(json.dumps({"ok": False, "error": f"error: {e}"}), "application/json", 500)

    return Handler


def code_signature(package=PACKAGE):
    """The path, size, and modified time of every .py file in the lookout package: what differs once the code this
    process loaded has been replaced on disk."""
    found = []
    for path in sorted(Path(package).rglob("*.py")):
        try:
            info = path.stat()
        except OSError:  # removed between the listing and the look
            continue
        found.append((str(path), info.st_size, info.st_mtime_ns))
    return tuple(found)


def stop_when_code_changes(httpd, stopped, signature=code_signature, interval=CODE_CHECK):
    """Shut the server down once the package's files differ from what they were when this began. `stopped.wait`
    paces the looks and ends them early when it returns True."""
    loaded = signature()
    while not stopped.wait(interval):
        if signature() != loaded:
            print("lookout's code changed on disk, so the page is stopping; its keep_alive agent starts it again "
                  "with the new code", flush=True)
            httpd.shutdown()
            return


def main(argv=None):
    parser = argparse.ArgumentParser(prog="lookout serve", description="Serve the Jobs page.")
    parser.add_argument("--scan", action="append", default=[], type=Path, metavar="DIR",
                        help="read DIR/*/jobs.toml (repeatable); linked git worktrees are skipped")
    parser.add_argument("--repo", action="append", default=[], type=Path, metavar="DIR",
                        help="read DIR/jobs.toml (repeatable)")
    parser.add_argument("--port", type=int, default=PORT, help=f"the port on localhost (default {PORT})")
    args = parser.parse_args(argv)
    if not args.scan and not args.repo:
        parser.error("give at least one --scan DIR or --repo DIR")
    try:
        allowed = machine.allowed_hosts()
    except machine.ConfigError as err:  # the page still starts, since a keep_alive job would crash-loop; it shows the error
        print(f"warning: {err}; only localhost names are accepted", file=sys.stderr)
        allowed = ()
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
    # The host guard needs the bound port, which differs from args.port when that is 0.
    httpd.RequestHandlerClass = make_handler(Sources(args.scan, args.repo), httpd.server_port, allowed=allowed)
    print(f"Jobs page at http://localhost:{httpd.server_port}/jobs (Ctrl-C to stop)", flush=True)
    stopped = threading.Event()
    if not sys.stdout.isatty():  # in a terminal, the person who started it decides when it restarts
        threading.Thread(target=stop_when_code_changes, args=(httpd, stopped), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopped.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
