"""ULTRON: send a reply, only after showing it and hearing "send it".

"Send a reply to Kiasha saying I will call tomorrow" shows the whole email.
It goes only if the very next message is "send it", within three minutes.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from pathlib import Path

from openjarvis import ultron_draft, ultron_mail
from openjarvis.core.config import DEFAULT_CONFIG_DIR

logger = logging.getLogger(__name__)

PENDING = Path(str(DEFAULT_CONFIG_DIR)) / "send_pending.json"
TIDY = Path(str(DEFAULT_CONFIG_DIR)) / "tidy_pending.json"
WAIT = 180

_START_RE = re.compile(
    r"^\W*(?:(?:hey\s+)?ultron\W+)?(?:(?:please|can you|could you)\s+)*"
    r"send\s+(?:a\s+|an\s+)?(?:reply|response|e-?mail)\s+(?:to|for)\s+",
    re.I,
)
_GO_RE = re.compile(r"^\W*(?:ultron\W+)?send it\W*$", re.I)
_MAYBE_RE = re.compile(r"^\W*(?:yes|yeah|yep|ok|okay|sure|go ahead|do it|send)\b.{0,20}$", re.I)


def parse(text):
    """Return None, or (name, account, body)."""
    start = _START_RE.match((text or "").strip())
    if not start:
        return None
    return ultron_draft.parse("draft a reply to " + text.strip()[start.end():])


def _preview(who, account, body):
    words = re.findall(r"[a-z0-9@._-]+", who.lower())
    if not words or not body or words[0] in ("him", "her", "them", "that", "it", "this"):
        return ("Tell me who and what, sir. For example: "
                "send a reply to Kiasha saying I will call tomorrow.")
    best, failed = None, []
    for name, call in ultron_mail._accounts():
        if account and account not in name:
            continue
        try:
            hit = call(lambda t: ultron_draft._newest_from(t, words))
        except Exception:
            logger.warning("ULTRON send: %s could not be searched", name, exc_info=True)
            failed.append(name)
            continue
        if hit and (best is None or hit["ts"] > best["ts"]):
            best = dict(hit, account=name)
    note = " I could not check %s." % ", ".join(failed) if failed else ""
    if best is None:
        return "I found no email from %s, sir, so there is nothing to send.%s" % (who, note)
    mail, address, subject, written = ultron_draft._build(best["head"], body)
    PENDING.write_text(json.dumps({
        "account": best["account"], "thread": best["thread"], "address": address,
        "raw": base64.urlsafe_b64encode(mail.as_bytes()).decode("ascii"),
        "time": time.time()}), encoding="utf-8")
    when = time.strftime("%a %d %b %Y at %H:%M", time.localtime(best["ts"]))
    return re.sub(r"\n+", "\n\n", (
        "Not sent yet, sir. Please check it.\nFrom account: %s\nTo: %s\nSubject: %s\n"
        "Replying to their email of %s.\n%s\nType send it to send. Anything else cancels.%s"
    ) % (best["account"], address, subject, when, written.strip(), note))


def _send(pending):
    from openjarvis import ultron_assist as ua

    call = dict(ultron_mail._accounts())[pending["account"]]
    payload = {"raw": pending["raw"], "threadId": pending["thread"]}
    call(lambda t: ua._api_post(t, ultron_mail.GMAIL + "/messages/send", payload))
    return "Sent, sir, to %s from %s." % (pending["address"], pending["account"])


def reply(text):
    """Return the finished answer for a send request or "send it", else None."""
    try:
        try:
            pending = json.loads(PENDING.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = None
        PENDING.unlink(missing_ok=True)  # any message ends the question
        go = bool(_GO_RE.match(text or ""))
        request = parse(text)
        fresh = pending is not None and time.time() - pending.get("time", 0) <= WAIT
        if not (go or request or (fresh and _MAYBE_RE.match(text or ""))):
            return None
        TIDY.unlink(missing_ok=True)  # a later "yes" must not act on an older list
        if request:
            return _preview(*request)
        if not fresh:
            return "Nothing is waiting to be sent, sir. Ask me to send the reply again."
        if not go:
            return "I did not send it, sir. To send, ask again and then type send it."
        try:
            return _send(pending)
        except Exception:
            logger.warning("ULTRON send failed", exc_info=True)
            return ("Sending failed or was interrupted, sir. Check the Sent folder on %s "
                    "before trying again." % pending.get("account", "that account"))
    except Exception:
        logger.warning("ULTRON send failed", exc_info=True)
        return "Something went wrong before sending, sir. Nothing was sent."
