"""ULTRON: what is new in the inbox, across every linked Google account.

"New" means it arrived since the last briefing or the last newest-email question.
Urgent means Gmail marked it important, you starred it, it is from a sender you
named, or (outside Promotions and Social) it uses one of the urgent words.
Names and words are in ~/.openjarvis/mail_rules.json.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from openjarvis.core.config import DEFAULT_CONFIG_DIR

logger = logging.getLogger(__name__)

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
STATE = Path(str(DEFAULT_CONFIG_DIR)) / "mail_seen.json"
RULES = Path(str(DEFAULT_CONFIG_DIR)) / "mail_rules.json"
FIRST_DAYS = 3
LIMIT = 200  # most new emails looked at per account
DEFAULT_RULES = {
    "senders": [],
    "keywords": ["urgent", "interview", "job application", "your application",
                 "payment due", "overdue", "security alert", "sign-in detected",
                 "new sign-in", "deadline", "action required"],
}
_lock = threading.Lock()


def _load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path, data):
    try:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        logger.warning("ULTRON mail: could not save %s", path, exc_info=True)


def _rules():
    if not RULES.exists():
        _save(RULES, DEFAULT_RULES)
    rules = _load(RULES, DEFAULT_RULES)
    return {k: [str(v).lower() for v in rules.get(k, DEFAULT_RULES[k])] for k in DEFAULT_RULES}


def _accounts():
    """Return (name, call) pairs where call(fn) runs fn(token) for that account."""
    from openjarvis import ultron_assist as ua
    from openjarvis.connectors.google_auth import call_with_refresh
    from openjarvis.ultron_accounts import list_accounts

    name = "main"
    try:
        profile = ua._g(lambda t: ua._api_get(t, GMAIL + "/profile"))
        name = profile.get("emailAddress", "").split("@")[0].lower() or "main"
    except Exception:
        logger.warning("ULTRON mail: main account name unavailable", exc_info=True)
    out = [(name, ua._g)]
    for acct in list_accounts():
        path = str(Path(acct["folder"]) / "gmail.json")
        out.append((acct.get("label", "extra"),
                    lambda fn, p=path: call_with_refresh(fn, p)))
    return out


def _message(token, mid):
    from openjarvis import ultron_assist as ua

    m = ua._api_get(token, GMAIL + "/messages/" + mid,
                    [("format", "metadata"), ("metadataHeaders", "From"),
                     ("metadataHeaders", "Subject")])
    h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
    frm = h.get("from", "")
    return {"from": frm, "sender": ua._clean_sender(frm),
            "subject": (h.get("subject") or "(no subject)")[:90],
            "labels": m.get("labelIds", []), "snippet": m.get("snippet", ""),
            "ts": int(m.get("internalDate", 0)) // 1000}


def _fetch(call, query, limit):
    from openjarvis import ultron_assist as ua

    def run(token):
        ids, page = [], None
        while len(ids) < limit:
            params = {"q": query, "maxResults": min(100, limit - len(ids))}
            if page:
                params["pageToken"] = page
            data = ua._api_get(token, GMAIL + "/messages", params)
            ids += [m["id"] for m in data.get("messages", [])]
            page = data.get("nextPageToken")
            if not page:
                break
        with ThreadPoolExecutor(max_workers=8) as ex:
            return {"items": list(ex.map(lambda i: _message(token, i), ids))}

    return call(run)["items"]


def _is_urgent(msg, rules):
    labels = set(msg["labels"])
    if labels & {"IMPORTANT", "STARRED"}:
        return True
    if any(s in msg["from"].lower() for s in rules["senders"] if s):
        return True
    if labels & {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL"}:
        return False
    text = (msg["subject"] + " " + msg["snippet"]).lower()
    return any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in rules["keywords"] if w)


def check(only=None, want_newest=False):
    """Look for new mail and remember what was seen. Returns a dict."""
    with _lock:
        state = _load(STATE, {})
        seen = state.get("seen", {})
        rules = _rules()
        result = {"urgent": [], "other": [], "newest": [], "failed": [], "checked": [], "capped": []}
        for name, call in _accounts():
            if only and name != only:
                continue
            started = int(time.time())
            since = int(seen.get(name, started - FIRST_DAYS * 86400))
            try:
                items = _fetch(call, "in:inbox after:%d" % since, LIMIT)
                newest = _fetch(call, "in:inbox", 1) if want_newest else []
            except Exception:
                logger.warning("ULTRON mail: %s could not be checked", name, exc_info=True)
                result["failed"].append(name)
                continue
            for msg in items:
                msg["account"] = name
                result["urgent" if _is_urgent(msg, rules) else "other"].append(msg)
            for msg in newest:
                msg["account"] = name
                result["newest"].append(msg)
            if len(items) >= LIMIT:
                result["capped"].append(name)
            result["checked"].append(name)
            seen[name] = started
        for key in ("urgent", "other", "newest"):
            result[key].sort(key=lambda m: m["ts"], reverse=True)
        if result["checked"]:
            state["seen"] = seen
            new = [_line(m) for m in result["other"]]
            old = [x for x in state.get("rest", []) if x not in new]
            state["rest"] = (new + old)[:100]
            _save(STATE, state)
    return result


def _line(m):
    return "%s: %s (account %s)" % (m["sender"], m["subject"], m["account"])


def _counts(items):
    out = {}
    for m in items:
        out[m["account"]] = out.get(m["account"], 0) + 1
    return ", ".join("%d on %s" % (n, a) for a, n in out.items())


def _numbered(lines):
    return "\n".join("  %d. %s" % (i, l) for i, l in enumerate(lines, 1))


def report(result):
    """Facts for the model: every urgent email, then counts."""
    parts = []
    if result["urgent"]:
        parts.append("NEW URGENT OR IMPORTANT EMAIL (%d), newest first:\n%s"
                     % (len(result["urgent"]), _numbered([_line(m) for m in result["urgent"]])))
    else:
        parts.append("NEW URGENT OR IMPORTANT EMAIL: none.")
    if result["other"]:
                more = "\n\n%d more. Say read the rest again to hear them." % len(rest[15:]) if rest[15:] else ""
                     % (len(result["other"]), _counts(result["other"])))
    if result["newest"]:
        parts.append("NEWEST EMAIL OVERALL: " + _line(max(result["newest"], key=lambda m: m["ts"])))
    if result["failed"]:
        parts.append("Could not check: %s." % ", ".join(result["failed"]))
    if result["capped"]:
        parts.append("Only the newest %d were looked at on: %s." % (LIMIT, ", ".join(result["capped"])))
    return "\n".join(parts)


def section():
    result = check()
    if not result["checked"]:
        raise RuntimeError("no email account could be checked")
    return report(result)


def spoken():
    result = check()
    if not result["checked"]:
        raise RuntimeError("no email account could be checked")
    parts = []
    urgent = result["urgent"]
    if urgent:
        parts.append("You have %d new urgent or important email%s." % (len(urgent), "" if len(urgent) == 1 else "s"))
        parts += ["From %s, on %s: %s." % (m["sender"], m["account"], m["subject"].rstrip(".!?")) for m in urgent]
    else:
        parts.append("No new urgent email.")
    if result["other"]:
        parts.append("Other new email: %s. Say read the rest to hear them." % _counts(result["other"]))
    if result["failed"]:
        parts.append("I could not check %s." % ", ".join(result["failed"]))
    return " ".join(parts)


_REST_RE = re.compile(r"^\W*(?:ultron\W+)?(?:please\s+)?(?:read|tell)\s+(?:me\s+)?(?:the\s+)?(?:rest|others|other (?:ones|e-?mails))\b", re.I)
_ASK_RE = re.compile(
    r"\b(?:latest|newest|most recent|new|unread|urgent|important)\b.{0,30}\b(?:e-?mails?|mails?|inbox)\b"
    r"|\bcheck\b.{0,15}\b(?:e-?mails?|mail|inbox)\b",
    re.I,
)
_OTHER_RE = re.compile(r"\b(?:from|about|to|send|write|draft|reply|delete|remove|compose|calendar)\b", re.I)


def _answer(result):
    """The finished reply for an email question, written without the model."""
    parts = []
    if result["newest"]:
        m = max(result["newest"], key=lambda x: x["ts"])
        when = time.strftime("%a %d %b at %H:%M", time.localtime(m["ts"]))
        parts.append("Your newest email, sir, is from %s on account %s, received %s: %s."
                     % (m["sender"], m["account"], when, m["subject"].rstrip(".!?")))
    if result["urgent"]:
        parts.append("New urgent or important email (%d):\n%s"
                     % (len(result["urgent"]), _numbered([_line(x) for x in result["urgent"]])))
    else:
        parts.append("No new urgent email.")
    if result["other"]:
        parts.append("Other new email: %s. Say read the rest to hear them." % _counts(result["other"]))
    if result["failed"]:
        parts.append("I could not check %s." % ", ".join(result["failed"]))
    return "\n\n".join(parts)


def question(text, plain=False):
    """Return facts for a general email question, or None for anything else."""
    if _REST_RE.search(text):
        with _lock:
            state = _load(STATE, {})
            rest = state.get("rest", [])
            if not rest:
                return "There are no more new emails to read."
            state["rest"] = rest[15:]
            _save(STATE, state)
        more = "\n%d more. He can say 'read the rest' again." % len(rest[15:]) if rest[15:] else ""
        return "THE OTHER NEW EMAILS:\n" + _numbered(rest[:15]) + more
    if not _ASK_RE.search(text) and not re.search(r"\b(?:latest|newest)\b", text, re.I):
        return None
    from openjarvis.agents.orchestrator import _ultron_pick_account

    name, remaining = _ultron_pick_account(text, Path(str(DEFAULT_CONFIG_DIR)))
    remaining = re.sub(r"\b(?:from|on|in)\s+(?:all|my)\b", "", remaining, flags=re.I)
    if not _ASK_RE.search(remaining) or _OTHER_RE.search(remaining):
        return None  # a sender or topic search: the normal lookup handles it
    result = check(only=name, want_newest=True)
    if not result["checked"]:
        return None
    return _answer(result) if plain else report(result)
