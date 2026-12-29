"""ULTRON: mark as read, star or archive email from one sender. Never deletes.

Ultron lists what matches first and changes it only if the very next message
is "yes", within three minutes.
"""
from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from openjarvis import ultron_mail
from openjarvis.core.config import DEFAULT_CONFIG_DIR

logger = logging.getLogger(__name__)

PENDING = Path(str(DEFAULT_CONFIG_DIR)) / "tidy_pending.json"
LIMIT = 50  # most emails changed per account in one go
WAIT = 180

# action: (extra search, labels to add, labels to remove, question, done)
ACTIONS = {
    "read": ("is:unread", [], ["UNREAD"], "Mark these as read", "Marked as read"),
    "star": ("-is:starred", ["STARRED"], [], "Star these", "Starred"),
    "archive": ("in:inbox", [], ["INBOX"], "Archive these", "Archived"),
}

_LEAD = r"^\W*(?:(?:hey\s+)?ultron\W+)?(?:(?:please|can you|could you)\s+)*"
_WHAT = (r"(?P<which>(?:(?:all|the|my|of|unread|new|latest|last|newest)\s+)*)"
         r"(?:e-?mails?|mails?|messages?)\s+from\s+(?P<who>.+?)")
_FORMS = [
    (re.compile(_LEAD + r"(?P<verb>archive|star)\s+" + _WHAT + r"\W*$", re.I), None),
    (re.compile(_LEAD + r"mark\s+" + _WHAT + r"\s+as\s+read\W*$", re.I), "read"),
    (re.compile(_LEAD + r"mark\s+as\s+read\s+" + _WHAT + r"\W*$", re.I), "read"),
]
_YES_RE = re.compile(r"^\W*(?:yes|yeah|yep|yup|confirm|do it|go ahead)(?:\W+(?:please|do it|go ahead))?\W*$", re.I)
_NO_RE = re.compile(r"^\W*(?:no|nope|cancel|stop|don'?t)(?:\W+(?:thanks|thank you))?\W*$", re.I)


def parse(text):
    """Return None, or (action, latest_only, name, account)."""
    for pattern, action in _FORMS:
        m = pattern.match((text or "").strip())
        if not m:
            continue
        action = action or m.group("verb").lower()
        who, account = m.group("who").strip(" .,!?"), ""
        on = re.search(r"\s+on\s+(?:my\s+)?(?:account\s+)?([a-z0-9._-]+)(?:\s+account)?$", who, re.I)
        if on:
            account, who = on.group(1).lower(), who[:on.start()]
        latest = bool(re.search(r"\b(?:latest|last|newest)\b", m.group("which"), re.I))
        return action, latest, who.strip(), account
    return None


def _find(token, words, extra, latest):
    from openjarvis import ultron_assist as ua

    query = "from:(%s) -from:me -in:drafts %s" % (" ".join(words), "" if latest else extra)
    data = ua._api_get(token, ultron_mail.GMAIL + "/messages",
                       {"q": query.strip(), "maxResults": 10 if latest else LIMIT})
    out = []

    def details(item):
        return item, ua._api_get(token, ultron_mail.GMAIL + "/messages/" + item["id"],
                                 [("format", "metadata"), ("metadataHeaders", "From"),
                                  ("metadataHeaders", "Subject")])

    with ThreadPoolExecutor(max_workers=8) as ex:
        fetched = list(ex.map(details, data.get("messages", [])))  # newest first
    for item, m in fetched:
        head = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
        if not all(w in head.get("from", "").lower() for w in words):
            continue
        out.append({"id": item["id"], "ts": int(m.get("internalDate", 0)) // 1000,
                    "sender": ua._clean_sender(head.get("from", "")),
                    "subject": (head.get("subject") or "(no subject)")[:70]})
        if latest:
            break
    return {"items": out, "more": bool(data.get("nextPageToken")) and not latest}


def _modify(token, ids, add, remove):
    r = httpx.post(ultron_mail.GMAIL + "/messages/batchModify",
                   headers={"Authorization": "Bearer " + token},
                   json={"ids": ids, "addLabelIds": add, "removeLabelIds": remove},
                   timeout=30.0)
    r.raise_for_status()  # success has an empty body
    return {}


def _ask(action, latest, who, account):
    words = re.findall(r"[a-z0-9@._-]+", who.lower())
    if not words or words[0] in ("him", "her", "them", "me", "everyone", "anyone"):
        return "Tell me who the email is from, sir."
    extra, _add, _remove, question, _done = ACTIONS[action]
    found, failed, more, checked = [], [], [], 0
    for name, call in ultron_mail._accounts():
        if account and account not in name:
            continue
        try:
            hit = call(lambda t: _find(t, words, extra, latest))
        except Exception:
            logger.warning("ULTRON tidy: %s could not be searched", name, exc_info=True)
            failed.append(name)
            continue
        checked += 1
        found += [dict(x, account=name) for x in hit["items"]]
        if hit["more"]:
            more.append(name)
    note = " I could not check %s." % ", ".join(failed) if failed else ""
    if account and not checked and not failed:
        return "I have no account called %s, sir." % account
    found.sort(key=lambda x: x["ts"], reverse=True)
    if latest:
        found = found[:1]
    if not found:
        return "I found nothing from %s that needs that, sir.%s" % (who, note)
    ids = {}
    for x in found:
        ids.setdefault(x["account"], []).append(x["id"])
    PENDING.write_text(json.dumps({"action": action, "ids": ids, "time": time.time()}),
                       encoding="utf-8")
    lines = ["%d. %s: %s (%s, account %s)" % (i, x["sender"], x["subject"],
             time.strftime("%d %b %Y", time.localtime(x["ts"])), x["account"])
             for i, x in enumerate(found[:10], 1)]
    out = "%s, sir? %d email%s:\n\n%s" % (question, len(found), "" if len(found) == 1 else "s", "\n".join(lines))
    if len(found) > 10:
        out += "\n\nand %d more." % (len(found) - 10)
    if more:
        out += "\n\nOnly the newest %d per account are included (%s has more)." % (LIMIT, ", ".join(more))
    return out + "\n\nSay yes to do it, or no to cancel.%s" % note


def _do(pending):
    _extra, add, remove, _question, done = ACTIONS[pending["action"]]
    calls = dict(ultron_mail._accounts())
    good, failed = [], []
    for name, ids in pending["ids"].items():
        try:
            calls[name](lambda t: _modify(t, ids, add, remove))
            good.append("%d on %s" % (len(ids), name))
        except Exception:
            logger.warning("ULTRON tidy: %s could not be changed", name, exc_info=True)
            failed.append(name)
    out = "%s, sir: %s." % (done, ", ".join(good)) if good else "Nothing was changed, sir."
    return out + (" It failed on %s." % ", ".join(failed) if failed else "")


def reply(text):
    """Return the finished answer for a tidy request or its yes/no, else None."""
    try:
        try:
            pending = json.loads(PENDING.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = None
        if pending is not None:
            PENDING.unlink(missing_ok=True)  # any message ends the question
            if time.time() - pending.get("time", 0) <= WAIT:
                if _YES_RE.match(text or ""):
                    return _do(pending)
                if _NO_RE.match(text or ""):
                    return "Cancelled, sir. Nothing was changed."
        request = parse(text)
        return _ask(*request) if request else None
    except Exception:
        logger.warning("ULTRON tidy failed", exc_info=True)
        return "Something went wrong with that email request, sir. Please check Gmail before trying again."
