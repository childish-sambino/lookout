"""The Jobs page: http://localhost:8765/jobs shows the background jobs of every jobs.toml it finds, each with an
on/off switch and its settings, and the Minecraft worlds of the first `blockyard` panel (through that panel's
launcher).

    lookout serve --scan DIR [--scan DIR ...] [--repo DIR ...] [--port N]

--scan DIR reads `<DIR>/*/jobs.toml` (skipping linked git worktrees), and --repo DIR names one repo. Both are read
again on every request, so an edit to a jobs.toml shows on the next refresh. Standard library only.
"""

import argparse
import json
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from lookout.agents import JobError
from lookout.dashboard import blockyard, registry
from lookout.dashboard.registry import Sources

PORT = 8765
PAGE_DIR = Path(__file__).resolve().parent
STATIC = PAGE_DIR / "static"
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".woff2": "font/woff2"}


def hosts(port):
    return {f"localhost:{port}", f"127.0.0.1:{port}"}


def request_ok(headers, port=PORT):
    """Job changes start and stop launchd agents and rewrite config files, so they only come from this page: the
    custom header can't be sent cross-site without a CORS preflight, which this server never answers."""
    origin = headers.get("Origin")
    return (host_ok(headers, port) and headers.get("X-Jobs") == "1"
            and (origin is None or origin in {f"http://{h}" for h in hosts(port)}))


def host_ok(headers, port=PORT):
    """The jobs page shows log tails and deal contacts, so it answers only to this Mac's own names: a page on another
    site that rebinds its domain to 127.0.0.1 still sends its own Host."""
    return headers.get("Host") in hosts(port)


def static_file(rel):
    """(bytes, content type) for a file under static/, or None. Only the types the page uses, and nothing outside."""
    path = (STATIC / rel).resolve()
    if path.suffix not in STATIC_TYPES or not path.is_relative_to(STATIC.resolve()) or not path.is_file():
        return None
    return path.read_bytes(), STATIC_TYPES[path.suffix]


def make_handler(sources, port=PORT, runner=None):
    """The request handler for these sources, answering to localhost on `port`. `runner` replaces launchctl."""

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
            if not host_ok(self.headers, port):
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
                elif path == "/api/jobs/minecraft":
                    panel = registry.panel(sources, "blockyard")
                    if panel is None:
                        self.send("not found", "text/plain", 404)
                        return
                    try:
                        self.send(json.dumps(blockyard.minecraft_status(panel)), "application/json")
                    except JobError as e:
                        self.send(json.dumps({"ok": False, "error": str(e)}), "application/json")
                else:
                    self.send("not found", "text/plain", 404)
            except Exception as e:
                traceback.print_exc()
                self.send(f"error: {e}", "text/plain", 500)

        def do_POST(self):
            if not request_ok(self.headers, port):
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
                elif path == "/api/jobs/minecraft":
                    panel = registry.panel(sources, "blockyard")
                    if panel is None:
                        self.send("not found", "text/plain", 404)
                        return
                    name = None if body.get("all") else body.get("name", "")
                    if body.get("cancel"):
                        if name is None:
                            raise ValueError("Cancel one world at a time")
                        data = blockyard.minecraft_cancel(panel, name)
                    else:
                        data = blockyard.minecraft_power(panel, name, bool(body.get("on")), bool(body.get("force")))
                    out = {"ok": True, "minecraft": data}
                else:
                    self.send("not found", "text/plain", 404)
                    return
                self.send(json.dumps(out), "application/json")
            except blockyard.PlayersOnline as e:
                self.send(json.dumps({"ok": False, "error": str(e), "online": e.names}), "application/json")
            except (JobError, ValueError) as e:
                self.send(json.dumps({"ok": False, "error": str(e)}), "application/json")
            except Exception as e:
                traceback.print_exc()
                self.send(json.dumps({"ok": False, "error": f"error: {e}"}), "application/json", 500)

    return Handler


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
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
    # The host guard needs the bound port, which differs from args.port when that is 0.
    httpd.RequestHandlerClass = make_handler(Sources(args.scan, args.repo), httpd.server_port)
    print(f"Jobs page at http://localhost:{httpd.server_port}/jobs (Ctrl-C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
