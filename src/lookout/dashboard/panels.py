"""Panels on the Jobs page: a card of items, each with an on/off switch, that a repo's own command reports and
switches. lookout appends a verb to the panel's `command` (the protocol is in the README):

    status                  print {"items": [...]} as JSON; the page waits for it
    on ITEM | on --all      switch on; runs in the background with its output appended to the panel's log
    off ITEM | off --all    switch off; the same
    cancel ITEM             call off a stop that is still cancellable; the page waits for it

Standard library only, and Python 3.9 compatible.
"""

import json
import subprocess
from datetime import datetime

from lookout import agents
from lookout.agents import JobError
from lookout.dashboard import registry

TIMEOUT = 60  # seconds a status or cancel gets
BUSY = (None, "starting", "stopping")
ITEM_DEFAULTS = {"url": None, "busy": None, "cancellable": False, "state": None, "problem": None,
                 "confirm_off": None}


class NeedsConfirm(JobError):
    """Switching off would interrupt something the panel's command asks about (an item's confirm_off)."""


def and_list(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


def _run(panel, *args):
    try:
        return subprocess.run([*panel.command, *args], cwd=panel.repo, capture_output=True, text=True,
                              timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise JobError(f"{panel.title} didn't answer within {TIMEOUT} seconds") from None
    except OSError as err:
        raise JobError(f"can't run {panel.command[0]}: {err}") from None


def _ask(panel, runner, *args):
    """What the command printed for these arguments. A failure raises JobError with its last error line."""
    result = (runner or (lambda *a: _run(panel, *a)))(*args)
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        message = lines[-1] if lines else f"{panel.title}'s command exited with {result.returncode}"
        raise JobError(message.removeprefix("error: "))
    return result.stdout


def items(panel, runner=None):
    """The items `status` reports, each with every key the page reads. Raises JobError when the command fails
    or its answer isn't the panel format."""
    try:
        data = json.loads(_ask(panel, runner, "status"))
    except ValueError as err:
        raise JobError(f"{panel.title}'s status wasn't JSON ({err})") from None
    raw = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise JobError(f"{panel.title}'s status has no items list")
    out, seen = [], set()
    for n, item in enumerate(raw, 1):
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("title"), str)
                and isinstance(item.get("on"), bool) and item.get("busy") in BUSY):
            raise JobError(f"{panel.title}'s status item {n} needs a string id and title, a true or false on, "
                           "and a busy of starting, stopping, or null")
        if item["id"] in seen:
            raise JobError(f"{panel.title}'s status lists {item['id']!r} twice")
        seen.add(item["id"])
        out.append({"id": item["id"], "title": item["title"], "on": item["on"],
                    **{key: item.get(key, default) for key, default in ITEM_DEFAULTS.items()}})
    return out


def status(panel, runner=None):
    """The panel as the page shows it: its items or the error that stopped them, and the tail of its log."""
    out = {"id": registry.panel_id(panel), "group": panel.group, "title": panel.title, "about": panel.about,
           "links": list(panel.links),
           "log": panel.rel(panel.log), "items": [], "error": None}
    try:
        out["items"] = items(panel, runner)
    except JobError as err:
        out["error"] = str(err)
    out["log_tail"] = agents.tail(panel.log)
    return out


def power(panel, item, on, force=False, runner=None, popen=subprocess.Popen):
    """Switch an item (every item, when item is None) on or off with the command's `on` or `off`, run in the
    background in its own session so restarting the page doesn't cut it off. Raises NeedsConfirm, unless
    forced, when an item it would switch off has a confirm_off question."""
    current = items(panel, runner)
    if item is not None and item not in {i["id"] for i in current}:
        raise JobError(f"{panel.title} has no item {item!r}")
    chosen = [i for i in current if item is None or i["id"] == item]
    busy = {}
    for i in chosen:
        if i["busy"]:
            busy.setdefault(i["busy"], []).append(i["title"])
    if busy:
        action, titles = next(iter(busy.items()))
        raise JobError(f"{and_list(titles)} {'is' if len(titles) == 1 else 'are'} already {action}")
    todo = [i for i in chosen if i["on"] != on]
    if not todo:
        return status(panel, runner)
    questions = [] if on else [i["confirm_off"] for i in todo if i["confirm_off"]]
    if questions and not force:
        raise NeedsConfirm(" ".join(questions))
    args = ["on" if on else "off", "--all" if item is None else item]
    panel.log.parent.mkdir(parents=True, exist_ok=True)
    with panel.log.open("a") as log:
        log.write(f"== {datetime.now():%a %-I:%M %p}: {panel.title} {' '.join(args)} ==\n")
        log.flush()
        popen([*panel.command, *args], cwd=panel.repo, stdin=subprocess.DEVNULL, stdout=log,
              stderr=subprocess.STDOUT, start_new_session=True)
    out = status(panel, runner)
    # The command may not report its run for a moment, so the answer shows the launched items busy.
    launched = {i["id"] for i in todo}
    for i in out["items"]:
        if i["id"] in launched and not i["busy"]:
            i["busy"], i["problem"] = ("starting" if on else "stopping"), None
    return out


def cancel(panel, item, runner=None):
    """Call off a stop that is still cancellable. The command refuses one that isn't."""
    if item not in {i["id"] for i in items(panel, runner)}:
        raise JobError(f"{panel.title} has no item {item!r}")
    _ask(panel, runner, "cancel", item)
    return status(panel, runner)
