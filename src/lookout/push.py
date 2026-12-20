"""Send a push notification to the user's phone through Pushover.

Usage:
    .venv/bin/lookout push --title T --message M --app NAME [--url U] [--url-title UT] [--priority -1|0|1] [--dry-run]

From Python:
    from lookout import push
    push.send("Title", "Message", url="https://example.com", app="NAME")

The app name is required, so a new caller can't push with another app's token by accident.

Each app has its own Pushover application token, and the user key is shared. Both are secrets (see keychain.py):
in the login keychain under the macOS user's account name on macOS, or in ~/.config/lookout/secrets on Linux, and
never printed. On macOS:
    security add-generic-password -U -a "$USER" -s pushover-user -w            (the Pushover user key)
    security add-generic-password -U -a "$USER" -s pushover-token-<app> -w     (that app's API token)
With -w last, `security` prompts for the value, so it never lands in shell history. On Linux, the same names go
in with `keychain.store_hint(name)`: .venv/bin/lookout secret set <name>.

Exits 1 with a short message when Pushover rejects the request or a secret is missing. --dry-run prints
what would be sent and touches neither the secrets nor the network. Standard library only.
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode

from lookout import joblog, keychain

log = joblog.get(__name__)

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
USER_SERVICE = "pushover-user"


class PushError(Exception):
    pass


def token_service(app):
    return f"pushover-token-{app}"


def _secret(service):
    try:
        return keychain.secret(service)
    except keychain.SecretError as err:
        raise PushError(str(err)) from None


def _errors(raw):
    try:
        return "; ".join(json.loads(raw).get("errors") or []) or "no reason given"
    except (ValueError, AttributeError, TypeError):
        return "no reason given"


def build_form(title, message, url=None, url_title=None, priority=0):
    """The request fields without the secrets, cut to Pushover's length limits."""
    form = {"title": title[:250], "message": message[:1024], "priority": str(priority)}
    if url:
        form["url"] = url[:512]
        if url_title:
            form["url_title"] = url_title[:100]
    return form


def send(title, message, url=None, url_title=None, priority=0, *, app, dry_run=False,
         opener=urllib.request.urlopen):
    """Push one notification. Raises PushError when a secret is missing or Pushover says no."""
    form = build_form(title, message, url, url_title, priority)
    if dry_run:
        print(f"dry run, would push for {app}: {json.dumps(form)}")
        return
    form = dict(form, token=_secret(token_service(app)), user=_secret(USER_SERVICE))
    request = urllib.request.Request(PUSHOVER_URL, data=urlencode(form).encode(),
                                     headers={"User-Agent": f"{app}/1.0"})
    try:
        with opener(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as err:
        raise PushError(f"Pushover answered HTTP {err.code}: {_errors(err.read())}") from None
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise PushError(f"Pushover unreachable ({err})") from None
    try:
        answer = json.loads(body)
    except ValueError:
        raise PushError("Pushover sent an answer that isn't JSON") from None
    if answer.get("status") != 1:
        raise PushError(f"Pushover refused the push: {_errors(body)}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="lookout push", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--title", required=True)
    parser.add_argument("--message", required=True)
    parser.add_argument("--url")
    parser.add_argument("--url-title")
    parser.add_argument("--priority", type=int, choices=[-1, 0, 1], default=0)
    parser.add_argument("--app", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        send(args.title, args.message, args.url, args.url_title, args.priority, app=args.app, dry_run=args.dry_run)
    except PushError as err:
        log.error(f"push: {err}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
