"""ULTRON: stop the language model claiming it did something to your email.

Real email actions are answered by code and never reach the model. So if the
model's own reply reads like one of those answers, it is invented.
"""
from __future__ import annotations

import dataclasses
import re
import threading

_local = threading.local()

_CLAIM_RE = re.compile(
    r"Draft saved on account|It has not been sent|Not sent yet, sir|Sent, sir\b"
    r"|\b(?:Starred|Archived|Marked as read), sir"
    r"|\b(?:Archive|Star|Mark) these\b.{0,12}\bsir\?"
    r"|\bI(?:'ve| have)\s+(?:now\s+|just\s+|already\s+)?(?:sent|drafted|saved|archived|starred|deleted)\b"
    r".{0,40}\b(?:e-?mails?|drafts?|reply|message)\b",
    re.I,
)
_HIDDEN = "(An email matter was handled here.)"
_SAFE = ("I did not do anything with your email, sir. Nothing was drafted, sent or changed. "
         "To act, say for example: draft a reply to Kiasha saying I will call tomorrow.")


def install(agent_class):
    """Wrap the agent once: hide old email answers from the model, check new ones."""
    if getattr(agent_class, "_ultron_guarded", False):
        return
    agent_class._ultron_guarded = True
    build, run = agent_class._build_messages, agent_class.run

    def guarded_build(self, *args, **kwargs):
        _local.model_used = True
        messages = build(self, *args, **kwargs)
        for i, m in enumerate(messages[:-1]):
            role = getattr(m.role, "value", m.role)
            if role == "assistant" and _CLAIM_RE.search(m.content or ""):
                messages[i] = dataclasses.replace(m, content=_HIDDEN)
        return messages

    def guarded_run(self, *args, **kwargs):
        _local.model_used = False
        result = run(self, *args, **kwargs)
        if _local.model_used and _CLAIM_RE.search(result.content or ""):
            result.content = _SAFE
        return result

    agent_class._build_messages, agent_class.run = guarded_build, guarded_run
