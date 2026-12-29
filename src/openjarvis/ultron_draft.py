"""ULTRON: save a reply as a Gmail draft. Nothing is ever sent.

"Draft a reply to Kiasha saying I'll call tomorrow" finds the newest email from
that name on any linked account and saves a draft in the same conversation.
The words after "saying" are used exactly; the model does not write them.
The sign-off is "signature" in ~/.openjarvis/mail_rules.json.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

from openjarvis import ultron_mail

logger = logging.getLogger(__name__)

SIGNATURE = "Regards,\nSahil"

_START_RE = re.compile(
    r"^\W*(?:(?:hey\s+)?ultron\W+)?(?:(?:please|can you|could you)\s+)*"
    r"(?:(?:draft|write|compose|prepare|create)\s+(?:me\s+)?(?:a\s+|an\s+)?(?:reply|response|e-?mail)\s+(?:to|for)"
    r"|(?:draft\s+)?reply\s+to)\s+",
    re.I,
)
_SPLIT_RE = re.compile(
    r"\s*[,.]?\s+(?:and\s+)?(?:saying|say|that says|telling (?:him|her|them))(?:\s+that)?\b\s*[:,]?\s*"
    r"|\s*:\s*",
    re.I,
)
_HELP = ("Tell me who and what, sir. For example: "
         "draft a reply to Kiasha saying I will call tomorrow.")


def parse(text):
    """Return None (not a draft request), or (name, account, body)."""
    text = (text or "").strip()
    start = _START_RE.match(text)
    if not start:
        return None
    parts = _SPLIT_RE.split(text[start.end():], maxsplit=1)
    who = parts[0].strip(" .,!?")
    body = parts[1].strip(" \"'") if len(parts) > 1 else ""
    account = ""
    on = re.search(r"\s+on\s+(?:my\s+)?(?:account\s+)?([a-z0-9._-]+)(?:\s+account)?$", who, re.I)
    if on:
        account, who = on.group(1).lower(), who[:on.start()]
    who = re.sub(r"(?:['’]s)?\s+(?:(?:last|latest|newest)\s+)?(?:e-?mail|message)$", "", who, flags=re.I)
    who = re.sub(r"^(?:the\s+)?(?:(?:last|latest|newest)\s+)?(?:e-?mail|message)\s+from\s+", "", who, flags=re.I)
    if body:
        body = body[0].upper() + body[1:]
        if body[-1] not in ".!?":
            body += "."
    return who.strip(), account, body


def _newest_from(token, words):
    from openjarvis import ultron_assist as ua

    found = ua._api_get(token, ultron_mail.GMAIL + "/messages",
                        {"q": "from:(%s) -from:me -in:drafts" % " ".join(words), "maxResults": 10})
    for item in found.get("messages", []):  # Gmail lists newest first
        msg = ua._api_get(
            token, ultron_mail.GMAIL + "/messages/" + item["id"],
            [("format", "metadata")] + [("metadataHeaders", h) for h in
                                        ("From", "Reply-To", "Subject", "Message-ID", "References")])
        head = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
        if all(w in head.get("from", "").lower() for w in words):
            return {"head": head, "thread": msg.get("threadId"),
                    "ts": int(msg.get("internalDate", 0)) // 1000}
    return {}


def _build(head, body):
    name, _ = parseaddr(head.get("from", ""))
    reply_name, address = parseaddr(head.get("reply-to") or head.get("from", ""))
    first = re.match(r"[^\W\d_][\w'’-]*", name.strip())
    signature = ultron_mail._load(ultron_mail.RULES, {}).get("signature", SIGNATURE)
    text = "%s,\n\n%s\n\n%s\n" % ("Hi " + first.group(0) if first else "Hi", body, signature)
    subject = " ".join((head.get("subject") or "(no subject)").split())
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    mail = EmailMessage()
    mail["To"] = formataddr((reply_name, address))
    mail["Subject"] = subject
    mid = head.get("message-id", "").strip()
    if mid:
        mail["In-Reply-To"] = mid
        mail["References"] = " ".join((head.get("references", "") + " " + mid).split())
    mail.set_content(text)
    return mail, address, subject, text


def reply(text):
    """Return the finished answer for a draft request, or None for anything else."""
    request = parse(text)
    if request is None:
        return None
    who, account, body = request
    words = re.findall(r"[a-z0-9@._-]+", who.lower())
    if not words or not body or words[0] in ("him", "her", "them", "that", "it", "this"):
        return _HELP
    try:
        from openjarvis import ultron_assist as ua

        best, failed, checked = None, [], []
        for name, call in ultron_mail._accounts():
            if account and account not in name:
                continue
            try:
                hit = call(lambda t: _newest_from(t, words))
            except Exception:
                logger.warning("ULTRON draft: %s could not be searched", name, exc_info=True)
                failed.append(name)
                continue
            checked.append(name)
            if hit and (best is None or hit["ts"] > best["ts"]):
                best = dict(hit, account=name, call=call)
        note = " I could not check %s." % ", ".join(failed) if failed else ""
        if best is None:
            if not checked and not failed:
                return "I have no account called %s, sir." % account
            return "I found no email from %s, sir, so nothing was drafted.%s" % (who, note)
        mail, address, subject, written = _build(best["head"], body)
        raw = base64.urlsafe_b64encode(mail.as_bytes()).decode("ascii")
        payload = {"message": {"raw": raw, "threadId": best["thread"]}}
        best["call"](lambda t: ua._api_post(t, ultron_mail.GMAIL + "/drafts", payload))
        when = time.strftime("%a %d %b at %H:%M", time.localtime(best["ts"]))
        return re.sub(r"\n+", "\n\n", "Draft saved on account %s, sir. It has not been sent.\n\n"
                "To: %s\nSubject: %s\nReplying to their email of %s.\n\n%s%s"
                % (best["account"], address, subject, when, written, note))
    except Exception:
        logger.warning("ULTRON draft failed", exc_info=True)
        return "I could not save that draft, sir. Nothing was sent. Please check Gmail drafts before retrying."
