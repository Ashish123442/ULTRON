"""ULTRON: keep the linked accounts up to date.

Calls the server's own sync routes, so it behaves like a manual sync.
"""
import json
import logging
import os
import threading
import time
import urllib.request

from openjarvis.core.config import DEFAULT_CONFIG_DIR

logger = logging.getLogger(__name__)

BASE = "http://127.0.0.1:%s/v1/connectors" % os.environ.get("ULTRON_PORT", "8000")
MAIN = ("gmail", "gcalendar", "gcontacts", "gdrive", "google_tasks")
EVERY = 15 * 60      # seconds between automatic syncs
FIRST = 60           # wait after start-up
FRESH = 5 * 60       # no refresh before a question if synced this recently
_last_ok = {}
_started = False


def _log(message):
    logger.info("ULTRON autosync: %s", message)
    try:
        with open(os.path.join(str(DEFAULT_CONFIG_DIR), "autosync.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def _call(path, method="GET", timeout=10):
    req = urllib.request.Request(BASE + path, method=method, data=b"" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def _sync_one(connector_id, wait):
    """Start one main-account sync and wait up to `wait` seconds. True if finished."""
    end = time.time() + wait
    try:
        _call("/%s/sync" % connector_id, "POST", timeout=min(10, wait))
        while time.time() < end:
            time.sleep(1)
            status = _call("/%s/sync" % connector_id, timeout=10)
            if status.get("state") != "syncing":
                if status.get("state") == "error" or status.get("error"):
                    _log("%s error: %s" % (connector_id, status.get("error")))
                    return False
                _last_ok[connector_id] = time.time()
                _log("%s ok, %s new" % (connector_id, status.get("new_items_synced")))
                return True
        _log("%s still syncing after %ss" % (connector_id, wait))
    except Exception as exc:
        _log("%s failed: %s" % (connector_id, exc))
    return False


def _sync_extras():
    try:
        _call("/google-accounts/sync-all", "POST", timeout=10)
        _log("extra accounts: sync started")
    except Exception as exc:
        _log("extra accounts failed: %s" % exc)


def refresh_now(connector_id="gmail", wait=25):
    """Called before a "latest"/"today" question. Never waits longer than about `wait`."""
    if time.time() - _last_ok.get(connector_id, 0) < FRESH:
        return
    _sync_one(connector_id, wait)
    if connector_id == "gmail":
        _sync_extras()


def _loop():
    time.sleep(FIRST)
    while True:
        for connector_id in MAIN:
            _sync_one(connector_id, 600)
        _sync_extras()
        time.sleep(EVERY)


def start_autosync():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, name="ultron-autosync", daemon=True).start()
    _log("started")
