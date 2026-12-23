"""ULTRON: extra Google accounts.

Each extra account lives in its own folder under
~/.openjarvis/connectors/accounts/<label>/ with one credentials file per
Google service, so signing in with another address never replaces the main one.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List

import httpx

from openjarvis.connectors.oauth import _CONNECTORS_DIR, save_tokens

logger = logging.getLogger(__name__)

ACCOUNTS_DIR = Path(str(_CONNECTORS_DIR)) / "accounts"

# service id -> (module, class). Small services first, Gmail last.
SERVICES = {
    "gcontacts": ("openjarvis.connectors.gcontacts", "GContactsConnector"),
    "google_tasks": ("openjarvis.connectors.google_tasks", "GoogleTasksConnector"),
    "gcalendar": ("openjarvis.connectors.gcalendar", "GCalendarConnector"),
    "gdrive": ("openjarvis.connectors.gdrive", "GDriveConnector"),
    "gmail": ("openjarvis.connectors.gmail", "GmailConnector"),
}


def label_from_email(email: str) -> str:
    local = email.split("@")[0].strip().lower()
    label = re.sub(r"[^a-z0-9._-]", "", local)
    return label or "account"


def fetch_email(access_token: str) -> str:
    resp = httpx.get(
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        headers={"Authorization": "Bearer " + access_token},
        timeout=30.0,
    )
    resp.raise_for_status()
    email = (resp.json().get("emailAddress") or "").strip().lower()
    if not email:
        raise RuntimeError("Google did not say which account this is")
    return email


def save_account_from_payload(payload: Dict[str, Any]):
    email = fetch_email(payload.get("access_token", ""))
    label = label_from_email(email)
    folder = ACCOUNTS_DIR / label
    folder.mkdir(parents=True, exist_ok=True)
    for service in SERVICES:
        save_tokens(str(folder / (service + ".json")), dict(payload))
    meta = {
        "email": email,
        "label": label,
        "added": datetime.now(timezone.utc).isoformat(),
    }
    (folder / "account.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return email, label


def list_accounts() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not ACCOUNTS_DIR.exists():
        return out
    for meta in sorted(ACCOUNTS_DIR.glob("*/account.json")):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        data["folder"] = str(meta.parent)
        out.append(data)
    return out


class AccountConnector:
    """Wraps a normal Google connector so it syncs one extra account.

    It has its own connector_id (for example "gmail:sahil.s.singh06") so the
    sync checkpoint is separate, and it stamps every item with the account.
    """

    def __init__(self, inner: Any, service: str, email: str, label: str) -> None:
        self._inner = inner
        self.service = service
        self.email = email
        self.label = label
        self.connector_id = service + ":" + label

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def _last_cursor(self):
        return getattr(self._inner, "_last_cursor", None)

    def _tag(self, doc: Any) -> None:
        try:
            md = doc.metadata if isinstance(doc.metadata, dict) else {}
            md["account"] = self.email
            md["account_label"] = self.label
            doc.metadata = md
        except Exception:
            logger.debug("Could not tag document with account", exc_info=True)

    def sync(self, *, since=None, cursor=None) -> Iterator[Any]:
        for doc in self._inner.sync(since=since, cursor=cursor):
            self._tag(doc)
            yield doc


def build_connectors(acct: Dict[str, Any]) -> List[AccountConnector]:
    folder = Path(acct["folder"])
    result: List[AccountConnector] = []
    for service, (module_name, class_name) in SERVICES.items():
        path = folder / (service + ".json")
        if not path.exists():
            continue
        cls = getattr(importlib.import_module(module_name), class_name)
        inner = cls(credentials_path=str(path))
        result.append(
            AccountConnector(inner, service, acct.get("email", ""), acct.get("label", ""))
        )
    return result
