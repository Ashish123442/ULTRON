"""Ultron assistant actions: live briefing and calendar event creation.

``handle(text)`` is called by the orchestrator for every user message. It returns
``None`` for ordinary messages. For a briefing request, an "add this to my
calendar" request, or an undo, it does the work in code (Google Calendar, Tasks
and Gmail through the account already linked in Settings > Accounts, plus the
free Open-Meteo weather service) and returns a block of facts for the model to
phrase. The small local model never decides what to create or delete.

Rules:
- Creating an event needs a title, a date and a time. If one is missing Ultron
  asks for it; nothing is created from a guess about the date.
- Deleting always needs a spoken "yes" after Ultron has asked, and only for the
  event Ultron created last.
- Nothing is sent to anyone: invitations are not supported.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from openjarvis import ultron_mail

logger = logging.getLogger(__name__)

TZ_NAME = "Africa/Johannesburg"
LATITUDE, LONGITUDE, PLACE = -27.7578, 29.9318, "Newcastle"  # change here to move the weather

_CAL = "https://www.googleapis.com/calendar/v3"
_TASKS = "https://tasks.googleapis.com/tasks/v1"
_GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
_METEO = "https://api.open-meteo.com/v1/forecast"
_TIMEOUT = 15.0

# ---------------------------------------------------------------------------
# Google access (shared token, refreshed automatically on 401)
# ---------------------------------------------------------------------------


def _cred_path() -> str:
    from openjarvis.connectors.oauth import resolve_google_credentials
    from openjarvis.core.config import DEFAULT_CONFIG_DIR

    return str(
        resolve_google_credentials(
            str(Path(DEFAULT_CONFIG_DIR) / "connectors" / "gcalendar.json")
        )
    )


def _g(api_fn, *args, **kwargs):
    from openjarvis.connectors.google_auth import call_with_refresh

    return call_with_refresh(api_fn, _cred_path(), *args, **kwargs)


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _api_get(token: str, url: str, params: Any = None) -> Dict[str, Any]:
    r = httpx.get(url, headers=_auth(token), params=params, timeout=_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _api_post(token: str, url: str, body: Dict[str, Any]) -> Dict[str, Any]:
    r = httpx.post(url, headers=_auth(token), json=body, timeout=_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _api_delete(token: str, url: str) -> Dict[str, Any]:
    r = httpx.delete(url, headers=_auth(token), timeout=_TIMEOUT)
    if r.status_code not in (200, 204, 404, 410):
        r.raise_for_status()
    return {"status": r.status_code}


def _why(exc: Exception) -> str:
    """A short, safe reason for a failed call."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        try:
            msg = exc.response.json().get("error", {}).get("message", "")
        except Exception:
            msg = ""
        if code in (401, 403):
            return "Google refused access (%s). %s" % (code, msg[:140])
        return "Google returned an error (%s). %s" % (code, msg[:140])
    if isinstance(exc, httpx.RequestError):
        return "could not reach the internet"
    return str(exc)[:160] or exc.__class__.__name__


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now().astimezone()


def _day_name(d: date) -> str:
    return d.strftime("%A %d %B %Y").replace(" 0", " ")


def _clock(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def _parse_dt(s: str, tz) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Reading: calendar, tasks, mail, weather
# ---------------------------------------------------------------------------


def _calendars(token: str) -> List[Dict[str, Any]]:
    items = _api_get(token, f"{_CAL}/users/me/calendarList").get("items", [])
    out = []
    for c in items:
        if c.get("hidden"):
            continue
        if c.get("primary") or c.get("selected"):
            out.append(c)
    return out or [{"id": "primary", "summary": "Calendar"}]


def _events_between(token: str, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for cal in _calendars(token):
        cid = cal.get("id", "primary")
        try:
            data = _api_get(
                token,
                f"{_CAL}/calendars/{quote(cid, safe='')}/events",
                {
                    "timeMin": start.isoformat(),
                    "timeMax": end.isoformat(),
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "maxResults": 50,
                },
            )
        except httpx.HTTPStatusError as exc:
            if cal.get("primary") or cid == "primary" or exc.response.status_code == 401:
                raise  # the main calendar must not fail silently
            continue  # another calendar being unreadable should not break the briefing
        birthday_cal = "addressbook" in cid or "birthday" in (cal.get("summary", "").lower())
        for ev in data.get("items", []):
            if ev.get("status") == "cancelled":
                continue
            ev["_cal"] = cal.get("summaryOverride") or cal.get("summary", "")
            ev["_birthday"] = birthday_cal or ev.get("eventType") == "birthday"
            events.append(ev)
    return events


def _event_start(ev: Dict[str, Any], tz) -> Tuple[Optional[datetime], bool]:
    st = ev.get("start", {})
    if "dateTime" in st:
        return _parse_dt(st["dateTime"], tz), False
    if "date" in st:
        try:
            d = datetime.strptime(st["date"], "%Y-%m-%d")
            return d.replace(tzinfo=tz), True
        except ValueError:
            return None, True
    return None, False


def _fmt_event(ev: Dict[str, Any], tz, with_day: bool = False) -> str:
    start, all_day = _event_start(ev, tz)
    title = ev.get("summary") or "(no title)"
    if ev.get("_birthday") and "birthday" not in title.lower():
        title += " (birthday)"
    when = ""
    if start is not None:
        day = start.strftime("%a %d %b").replace(" 0", " ") + " " if with_day else ""
        if all_day:
            when = day + "all day"
        else:
            end = _parse_dt(ev.get("end", {}).get("dateTime", ""), tz)
            when = day + _clock(start) + ("-" + _clock(end) if end else "")
    loc = ev.get("location")
    return "%s: %s%s" % (when or "?", title, " (at %s)" % loc.split(",")[0] if loc else "")


def _section_calendar(token: str, start: datetime, end: datetime, label: str) -> str:
    tz = start.tzinfo
    evs = _events_between(token, start, end)
    evs.sort(key=lambda e: (_event_start(e, tz)[0] or start, not _event_start(e, tz)[1]))
    multi_day = (end - start) > timedelta(days=1, hours=1)
    lines = [_fmt_event(e, tz, with_day=multi_day) for e in evs]
    if not lines:
        return "%s: nothing scheduled." % label
    return "%s:\n%s" % (label, "\n".join("  %d. %s" % (i, l) for i, l in enumerate(lines, 1)))


def _section_tasks(token: str, today: date) -> str:
    lists = _api_get(token, f"{_TASKS}/users/@me/lists", {"maxResults": 20}).get("items", [])
    overdue, due_today, soon, undated = [], [], [], []
    for tl in lists:
        data = _api_get(
            token,
            f"{_TASKS}/lists/{quote(tl['id'], safe='')}/tasks",
            {"showCompleted": "false", "showHidden": "false", "maxResults": 100},
        )
        for t in data.get("items", []):
            title = (t.get("title") or "").strip()
            if not title or t.get("status") == "completed":
                continue
            due = t.get("due")
            if not due:
                undated.append(title)
                continue
            try:
                dd = datetime.strptime(due[:10], "%Y-%m-%d").date()
            except ValueError:
                undated.append(title)
                continue
            if dd < today:
                overdue.append("%s (was due %s)" % (title, dd.strftime("%d %b").lstrip("0")))
            elif dd == today:
                due_today.append(title)
            elif dd <= today + timedelta(days=7):
                soon.append("%s (due %s)" % (title, dd.strftime("%a %d %b").replace(" 0", " ")))
    parts = []
    if overdue:
        parts.append("  Overdue: " + "; ".join(overdue[:6]))
    if due_today:
        parts.append("  Due today: " + "; ".join(due_today[:8]))
    if soon:
        parts.append("  Due in the next 7 days: " + "; ".join(soon[:6]))
    if undated:
        parts.append("  On the list with no date: " + "; ".join(undated[:5]) + (" (and %d more)" % (len(undated) - 5) if len(undated) > 5 else ""))
    return "TASKS:\n" + "\n".join(parts) if parts else "TASKS: nothing open."


def _clean_sender(frm: str) -> str:
    m = re.match(r'\s*"?([^"<]+?)"?\s*<', frm or "")
    return (m.group(1) if m else (frm or "").split("@")[0]).strip() or "unknown sender"


def _section_mail(token: str) -> str:
    data = _api_get(
        token,
        f"{_GMAIL}/messages",
        {"q": "is:unread in:inbox category:primary newer_than:3d", "maxResults": 6},
    )
    ids = [m["id"] for m in data.get("messages", [])]
    total = data.get("resultSizeEstimate", len(ids))
    if not ids:
        return "UNREAD EMAIL (main inbox, last 3 days): none."

    def one(mid: str) -> str:
        m = _api_get(
            token,
            f"{_GMAIL}/messages/{mid}",
            [("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject")],
        )
        h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
        return "%s: %s" % (_clean_sender(h.get("from", "")), (h.get("subject") or "(no subject)")[:90])

    with ThreadPoolExecutor(max_workers=6) as ex:
        lines = list(ex.map(one, ids))
    return "UNREAD EMAIL (main inbox, last 3 days): about %d unread. Newest:\n%s" % (
        total,
        "\n".join("  %d. %s" % (i, l) for i, l in enumerate(lines, 1)),
    )


_WMO = (
    ((0,), "clear"), ((1, 2), "mostly clear"), ((3,), "overcast"), ((45, 48), "foggy"),
    ((51, 53, 55, 56, 57), "drizzle"), ((61, 63, 65, 66, 67), "rain"), ((71, 73, 75, 77, 85, 86), "snow"),
    ((80, 81, 82), "showers"), ((95, 96, 99), "thunderstorms"),
)


def _wmo(code: Any) -> str:
    for codes, name in _WMO:
        if code in codes:
            return name
    return "mixed conditions"


def _section_weather() -> str:
    r = httpx.get(
        _METEO,
        params={
            "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": TZ_NAME, "forecast_days": 1,
            "current": "temperature_2m,weather_code",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        },
        timeout=_TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    d, c = j["daily"], j.get("current", {})
    return "WEATHER (%s): now %s°C; today %s, high %s°C, low %s°C, chance of rain %s%%." % (
        PLACE, round(c.get("temperature_2m", 0)), _wmo(d["weather_code"][0]),
        round(d["temperature_2m_max"][0]), round(d["temperature_2m_min"][0]),
        d.get("precipitation_probability_max", ["?"])[0],
    )


def _safe(label: str, fn, *args) -> str:
    try:
        return fn(*args)
    except Exception as exc:
        logger.warning("ULTRON briefing: %s failed", label, exc_info=True)
        return "%s: unavailable (%s)." % (label, _why(exc))


def build_briefing(now: Optional[datetime] = None, full: bool = True, scope: str = "today") -> str:
    """Return the facts for a briefing. ``scope`` is today, tomorrow or week."""
    now = now or _now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if scope == "tomorrow":
        start, end, label = midnight + timedelta(days=1), midnight + timedelta(days=2), "TOMORROW'S CALENDAR"
    elif scope == "week":
        start, end, label = midnight, midnight + timedelta(days=7), "CALENDAR FOR THE NEXT 7 DAYS"
    else:
        start, end, label = midnight, midnight + timedelta(days=1), "TODAY'S CALENDAR"

    jobs: Dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        jobs["cal"] = ex.submit(_safe, "CALENDAR", lambda: _g(lambda t: _section_calendar(t, start, end, label)))
        if full:
            jobs["soon"] = ex.submit(
                _safe, "COMING UP",
                lambda: _g(lambda t: _section_calendar(t, midnight + timedelta(days=1), midnight + timedelta(days=8), "COMING UP IN THE NEXT 7 DAYS (including birthdays)")),
            )
            jobs["tasks"] = ex.submit(_safe, "TASKS", lambda: _g(lambda t: _section_tasks(t, now.date())))
            jobs["mail"] = ex.submit(_safe, "EMAIL", ultron_mail.section)
            jobs["wx"] = ex.submit(_safe, "WEATHER", _section_weather)
        res = {k: f.result() for k, f in jobs.items()}
    head = "%s, %s." % (_day_name(now.date()), _clock(now))
    order = ("wx", "cal", "soon", "tasks", "mail") if full else ("cal",)
    return head + "\n\n" + "\n\n".join(res[k] for k in order if k in res)


# ---------------------------------------------------------------------------
# Understanding "add this to my calendar"
# ---------------------------------------------------------------------------

_WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2,
             "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4,
             "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
_MONTHS = {"january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4,
           "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
           "september": 9, "sep": 9, "sept": 9, "october": 10, "oct": 10, "november": 11, "nov": 11,
           "december": 12, "dec": 12}
_MON = "|".join(sorted(_MONTHS, key=len, reverse=True))
_WD = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))

_CREATE_RE = re.compile(
    r"\b(?:add|create|schedule|book|put|set\s*up|make|diarize|diarise)\b.*\b(?:calendar|diary|event|meeting|appointment|reminder)\b"
    r"|^\W*(?:ultron[\W]+)?(?:schedule|book)\s+(?!for\b|today\b|tomorrow\b|me\b)\w+"
    r"|\bremind\s+me\s+(?:to|about|of)\b",
    re.I,
)
_UNDO_RE = re.compile(r"\b(?:undo|cancel|delete|remove)\s+(?:that|this|it|the\s+last|the\s+event|the\s+meeting|the\s+appointment)\b|\bundo\b", re.I)
_YES_RE = re.compile(r"^\W*(?:yes|yeah|yep|yup|confirm|do\s+it|go\s+ahead)(?:[,.\s]+(?:please|delete(?:\s+it)?|remove(?:\s+it)?|do\s+it|go\s+ahead))?\W*$", re.I)
_BRIEF_RE = re.compile(
    r"\b(?:morning\s+(?:brief(?:ing)?|update|report|summary)|daily\s+(?:brief(?:ing)?|summary|update)|brief\s+me|briefing|"
    r"give\s+me\s+(?:my|the)\s+(?:day|rundown|run\s*down)|start\s+my\s+day)\b",
    re.I,
)
_DAY_RE = re.compile(
    r"\b(?:what(?:'?s|\s+is|\s+do\s+i\s+have)?\s+(?:on|happening|planned|up|do\s+i\s+have)|anything\s+(?:on|happening|planned)|"
    r"what\s+have\s+i\s+got|do\s+i\s+have\s+anything)\b.*\b(?:today|tomorrow|this\s+week|the\s+week|week|calendar|schedule|agenda|diary|day)\b"
    r"|\bmy\s+(?:schedule|agenda|calendar|diary)\s+(?:for\s+)?(?:today|tomorrow|this\s+week)\b"
    r"|\b(?:today'?s|tomorrow'?s)\s+(?:schedule|agenda|calendar|events|meetings)\b",
    re.I,
)

_TPRE = r"(?:\b(?:at|from|to|until|till)\s+|@\s*|-\s*)?"
_TIME_RE = re.compile(
    _TPRE + r"\b(\d{1,2})(?:[:h.]([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b"
    r"|" + _TPRE + r"\b(\d{1,2})[:h]([0-5]\d)\b(?!\s*(?:a|p)\.?m)"
    r"|(?:\bat\s+)\b(\d{1,2})(?![\d:/.-])(?!\s*(?:st|nd|rd|th|january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec|people|minutes|mins|hours|hrs|days|weeks))"
    r"|\b(noon|midday)\b",
    re.I,
)
_DURATION_RE = re.compile(
    r"\bfor\s+(?:(an?|half\s+an?)\s+hour|(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m)\b)",
    re.I,
)


def _resolve_hour(h: int, mer: Optional[str], colon_24h: bool) -> Tuple[int, str]:
    """Return (hour24, assumption note)."""
    if mer:
        mer = mer.lower().replace(".", "")
        if mer.startswith("a"):
            return (0 if h == 12 else h), ""
        return (h if h == 12 else h + 12), ""
    if colon_24h or h > 12 or h == 0:
        return h, ""
    if h == 12:
        return 12, "assuming 12 noon"
    if h >= 7:
        return h, "assuming %d in the morning" % h
    return h + 12, "assuming %d in the afternoon" % h


def parse_event_request(text: str, now: datetime) -> Dict[str, Any]:
    """Parse a create-event message into title, start, end and anything missing."""
    t = text or ""
    spans: List[Tuple[int, int]] = []
    today = now.date()
    d: Optional[date] = None
    bad_date = False

    def take(m: "re.Match[str]") -> None:
        spans.append(m.span())

    low = t.lower()
    m = re.search(r"\bday\s+after\s+tomorrow\b", low)
    if m:
        d = today + timedelta(days=2); take(m)
    if d is None:
        m = re.search(r"\btomorrow\b", low)
        if m:
            d = today + timedelta(days=1); take(m)
    if d is None:
        m = re.search(r"\b(?:today|tonight)\b", low)
        if m:
            d = today; take(m)
    if d is None:
        m = re.search(r"\bin\s+(\d{1,3})\s+(day|days|week|weeks)\b", low)
        if m:
            n = int(m.group(1)) * (7 if m.group(2).startswith("w") else 1)
            d = today + timedelta(days=n); take(m)
    if d is None:
        m = re.search(r"\b(?:(?:on|next|this|coming)\s+)?(%s)\b" % _WD, low)
        if m:
            ahead = (_WEEKDAYS[m.group(1)] - today.weekday()) % 7 or 7
            d = today + timedelta(days=ahead); take(m)
    if d is None:
        m = re.search(r"\b(?:on\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(%s)\b(?:,?\s+(\d{4}))?" % _MON, low)
        mo, dd, yy = (None, None, None)
        if m:
            dd, mo, yy = int(m.group(1)), _MONTHS[m.group(2)], m.group(3)
        else:
            m = re.search(r"\b(?:on\s+)?(%s)\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?" % _MON, low)
            if m:
                mo, dd, yy = _MONTHS[m.group(1)], int(m.group(2)), m.group(3)
        if m is None:
            m = re.search(r"(?<![:\d])\b(?:on\s+)?(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b(?![:\d])(?!\s*[ap]\.?m)", low)
            if m:
                dd, mo, yy = int(m.group(1)), int(m.group(2)), m.group(3)
        if m:
            take(m)
            try:
                year = int(yy) + (2000 if yy and len(yy) == 2 else 0) if yy else today.year
                d = date(year, mo, dd)
                if not yy and d < today:
                    d = date(year + 1, mo, dd)
            except (ValueError, TypeError):
                bad_date = True

    # times: first is the start; a second one after from/to/until/- is the end
    times: List[Tuple[int, int, str]] = []
    for tm in _TIME_RE.finditer(t):
        h = mi = None
        note = ""
        if tm.group(1):
            h, mi = int(tm.group(1)), int(tm.group(2) or 0)
            if not (1 <= h <= 12):
                continue
            h, note = _resolve_hour(h, tm.group(3), False)
        elif tm.group(4):
            h, mi = int(tm.group(4)), int(tm.group(5))
            if h > 23:
                continue
            h, note = _resolve_hour(h, None, tm.group(4).startswith("0") and len(tm.group(4)) == 2)
        elif tm.group(6):
            h, mi = int(tm.group(6)), 0
            if not (1 <= h <= 23):
                continue
            h, note = _resolve_hour(h, None, False)
        elif tm.group(7):
            h, mi, note = 12, 0, ""
        if h is not None:
            times.append((h, mi, note))
            take(tm)
    dur_min = 60
    dm = _DURATION_RE.search(t)
    if dm:
        take(dm)
        if dm.group(1):
            dur_min = 30 if dm.group(1).lower().startswith("half") else 60
        else:
            n = float(dm.group(2))
            dur_min = int(n * 60) if dm.group(3).lower().startswith("h") else int(n)
        dur_min = max(5, min(dur_min, 24 * 60))
    all_day = bool(re.search(r"\ball[\s-]*day\b", low))
    if all_day:
        m = re.search(r"\ball[\s-]*day\b", low)
        take(m)

    # title: remove what we recognised, then the request words
    mask = [False] * len(t)
    for a, b in spans:
        for i in range(a, b):
            mask[i] = True
    title = "".join(" " if mask[i] else ch for i, ch in enumerate(t))
    title = re.sub(r"\b(?:from|until|till|to|-)\s*$", " ", title, flags=re.I)
    title = re.sub(r"\b(?:hey\s+)?ultron\b[,:]?", " ", title, flags=re.I)
    title = re.sub(r"\b(?:please|kindly|can\s+you|could\s+you|would\s+you|i\s+want\s+you\s+to|i\s+need\s+you\s+to|i'd\s+like\s+you\s+to)\b", " ", title, flags=re.I)
    title = re.sub(r"\b(?:event|entry|reminder|appointment|meeting)\s+(?:called|named|titled)\b", " ", title, flags=re.I)
    title = re.sub(r"\b(?:add|create|schedule|book|put|set\s*up|make|diarize|diarise)\b\s*(?:in|me|us)?\s*(?:an?\s+|the\s+|my\s+)?(?:new\s+)?(?:(?:event|entry)\s*(?:called|named|titled|for|about|:)?)?", " ", title, count=1, flags=re.I)
    title = re.sub(r"\bremind\s+me\s+(?:to|about|of)\b", " ", title, flags=re.I)
    title = re.sub(r"\b(?:to|on|in|into|onto)\s+(?:my\s+|the\s+)?(?:google\s+)?(?:calendar|diary|schedule)\b", " ", title, flags=re.I)
    title = re.sub(r"\b(?:on|at|for|from|until|till|by|in|to|the)\s*$", " ", title.strip(), flags=re.I)
    title = re.sub(r"^\s*(?:on|at|for|from|until|till|by|in|to|that)\b", " ", title.strip(), flags=re.I)
    title = re.sub(r"\s+", " ", title).strip(" ,.:;-!?\"'")
    title = title[:1].upper() + title[1:] if title else ""

    if not all_day and not times and re.search(r"\bbirthday\b", low) and d:
        all_day = True

    missing: List[str] = []
    if len(title) < 2:
        missing.append("what the event should be called")
    if d is None:
        missing.append("a valid date" if bad_date else "the date")
    if not all_day and not times:
        missing.append("the time")

    start = end = None
    notes: List[str] = []
    problem = ""
    if not missing:
        tz = now.tzinfo
        if all_day:
            start = datetime.combine(d, datetime.min.time(), tzinfo=tz)
            end = start + timedelta(days=1)
        else:
            h, mi, note = times[0]
            if note:
                notes.append(note)
            start = datetime.combine(d, datetime.min.time(), tzinfo=tz).replace(hour=h, minute=mi)
            if len(times) > 1:
                h2, m2, _n = times[1]
                end = start.replace(hour=h2, minute=m2)
                if end <= start:
                    end = end + timedelta(hours=12) if end + timedelta(hours=12) > start else start + timedelta(minutes=dur_min)
            else:
                end = start + timedelta(minutes=dur_min)
            if start < now - timedelta(minutes=5):
                problem = "that time has already passed"
    return {
        "title": title, "date": d, "all_day": all_day, "start": start, "end": end,
        "missing": missing, "notes": notes, "problem": problem,
    }


# ---------------------------------------------------------------------------
# Creating and (with a yes) deleting the last event
# ---------------------------------------------------------------------------


def _state_path() -> Path:
    from openjarvis.core.config import DEFAULT_CONFIG_DIR

    return Path(DEFAULT_CONFIG_DIR) / "ultron_last_event.json"


def _load_state() -> Dict[str, Any]:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    try:
        _state_path().write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        logger.warning("ULTRON: could not save last-event state", exc_info=True)


def _describe(start: datetime, end: datetime, all_day: bool) -> str:
    if all_day:
        return "%s, all day" % _day_name(start.date())
    return "%s, %s to %s" % (_day_name(start.date()), _clock(start), _clock(end))


def create_event(req: Dict[str, Any]) -> str:
    body: Dict[str, Any] = {"summary": req["title"]}
    if req["all_day"]:
        body["start"] = {"date": req["start"].date().isoformat()}
        body["end"] = {"date": req["end"].date().isoformat()}
    else:
        body["start"] = {"dateTime": req["start"].isoformat(), "timeZone": TZ_NAME}
        body["end"] = {"dateTime": req["end"].isoformat(), "timeZone": TZ_NAME}
    try:
        created = _g(lambda t: _api_post(t, f"{_CAL}/calendars/primary/events", body))
    except Exception as exc:
        logger.warning("ULTRON: event creation failed", exc_info=True)
        return (
            "EVENT NOT CREATED. Reason: %s\nTell Mr. Singh plainly that the event was NOT added and why. "
            "Do not say it was added." % _why(exc)
        )
    when = _describe(req["start"], req["end"], req["all_day"])
    _save_state({"id": created.get("id", ""), "title": req["title"], "when": when,
                 "created": _now().timestamp(), "pending_delete": 0})
    note = ("Note: %s." % "; ".join(req["notes"])) if req["notes"] else ""
    return (
        "EVENT CREATED on Mr. Singh's Google Calendar.\nTitle: %s\nWhen: %s\n%s\n"
        "Confirm in one or two sentences what you added (title, day, date and time). "
        "%sTell him he can say 'undo that' to remove it."
        % (req["title"], when, note, "Mention the note about the time. " if note else "")
    )


def _handle_undo(now: datetime) -> Optional[str]:
    st = _load_state()
    if not st.get("id") or now.timestamp() - st.get("created", 0) > 6 * 3600:
        return None
    st["pending_delete"] = now.timestamp()
    _save_state(st)
    return ("Mr. Singh asked to remove the last event Ultron created: '%s' (%s).\n"
            "Ask him one short question: should you delete it? He must answer 'yes' to confirm. Do NOT say it is deleted yet."
            % (st.get("title", ""), st.get("when", "")))


def _handle_yes(now: datetime) -> Optional[str]:
    st = _load_state()
    if not st.get("id") or not st.get("pending_delete") or now.timestamp() - st["pending_delete"] > 180:
        return None
    try:
        _g(lambda t: _api_delete(t, f"{_CAL}/calendars/primary/events/{quote(st['id'], safe='')}"))
    except Exception as exc:
        return "The event was NOT deleted. Reason: %s\nTell Mr. Singh it was not deleted." % _why(exc)
    title, when = st.get("title", ""), st.get("when", "")
    _save_state({})
    return "EVENT DELETED from Mr. Singh's Google Calendar: '%s' (%s). Confirm in one sentence." % (title, when)


# ---------------------------------------------------------------------------
# Spoken morning briefing (used by the start-up greeting)
# ---------------------------------------------------------------------------

_WMO_ADJ = {
    "clear": "clear", "mostly clear": "mostly clear", "overcast": "overcast", "foggy": "foggy",
    "drizzle": "drizzly", "rain": "rainy", "snow": "snowy", "showers": "showery",
    "thunderstorms": "stormy", "mixed conditions": "mixed",
}


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def _list_names(names: List[str], limit: int = 3) -> str:
    shown = names[:limit]
    more = len(names) - len(shown)
    text = ", ".join(shown[:-1]) + (" and " if len(shown) > 1 else "") + shown[-1] if shown else ""
    return text + (", and %d more" % more if more > 0 else "")


def _spoken_weather() -> str:
    r = httpx.get(
        _METEO,
        params={
            "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": TZ_NAME, "forecast_days": 1,
            "current": "temperature_2m",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        },
        timeout=_TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    d, now_t = j["daily"], j.get("current", {}).get("temperature_2m")
    adj = _WMO_ADJ.get(_wmo(d["weather_code"][0]), "mixed")
    out = "Right now it is %d degrees in %s. " % (round(now_t), PLACE) if now_t is not None else ""
    out += "Today looks %s, with a high of %d and a low of %d." % (adj, round(d["temperature_2m_max"][0]), round(d["temperature_2m_min"][0]))
    chance = (d.get("precipitation_probability_max") or [0])[0] or 0
    if chance >= 30:
        out += " There is a %d percent chance of rain." % chance
    return out


def _spoken_calendar(token: str, now: datetime) -> str:
    tz = now.tzinfo
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    evs = _events_between(token, midnight, midnight + timedelta(days=1))
    evs.sort(key=lambda e: (_event_start(e, tz)[0] or midnight, not _event_start(e, tz)[1]))
    items: List[str] = []
    for e in evs:
        st, all_day = _event_start(e, tz)
        title = e.get("summary") or "an event"
        if all_day:
            items.append("%s, all day" % title)
            continue
        end = _parse_dt(e.get("end", {}).get("dateTime", ""), tz)
        if end is not None and end < now:
            continue  # already over
        items.append("at %s, %s" % (_clock(st), title) if st else title)
    if not items:
        return "Your calendar is clear for the rest of today."
    shown = items[:6]
    more = len(items) - len(shown)
    return "You have %d %s on today: %s%s." % (
        len(items), _plural(len(items), "thing", "things"), "; ".join(shown),
        "; and %d more" % more if more > 0 else "")


def _spoken_upcoming(token: str, now: datetime) -> str:
    tz = now.tzinfo
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    evs = _events_between(token, midnight + timedelta(days=1), midnight + timedelta(days=4))
    evs.sort(key=lambda e: _event_start(e, tz)[0] or midnight)
    items: List[str] = []
    for e in evs:
        st, all_day = _event_start(e, tz)
        if st is None:
            continue
        title = e.get("summary") or "an event"
        day = st.strftime("%A")
        items.append("%s, %s" % (day, title) if all_day else "%s at %s, %s" % (day, _clock(st), title))
    if not items:
        return ""
    return "Coming up: %s." % "; ".join(items[:3])


def _spoken_tasks(token: str, today: date) -> str:
    lists = _api_get(token, f"{_TASKS}/users/@me/lists", {"maxResults": 20}).get("items", [])
    overdue: List[str] = []
    due_today: List[str] = []
    for tl in lists:
        data = _api_get(
            token, f"{_TASKS}/lists/{quote(tl['id'], safe='')}/tasks",
            {"showCompleted": "false", "showHidden": "false", "maxResults": 100},
        )
        for t in data.get("items", []):
            title = (t.get("title") or "").strip()
            due = t.get("due")
            if not title or t.get("status") == "completed" or not due:
                continue
            try:
                dd = datetime.strptime(due[:10], "%Y-%m-%d").date()
            except ValueError:
                continue
            if dd < today:
                overdue.append(title)
            elif dd == today:
                due_today.append(title)
    parts = []
    if due_today:
        parts.append("You have %d %s due today: %s." % (len(due_today), _plural(len(due_today), "task", "tasks"), _list_names(due_today)))
    if overdue:
        parts.append("%d %s overdue: %s." % (len(overdue), _plural(len(overdue), "task is", "tasks are"), _list_names(overdue)))
    return " ".join(parts)


def _spoken_mail(token: str) -> str:
    data = _api_get(
        token, f"{_GMAIL}/messages",
        {"q": "is:unread in:inbox category:primary newer_than:3d", "maxResults": 5},
    )
    ids = [m["id"] for m in data.get("messages", [])]
    if not ids:
        return ""
    total = max(data.get("resultSizeEstimate", len(ids)), len(ids))

    def sender(mid: str) -> str:
        m = _api_get(token, f"{_GMAIL}/messages/{mid}", [("format", "metadata"), ("metadataHeaders", "From")])
        h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
        return _clean_sender(h.get("from", ""))

    with ThreadPoolExecutor(max_workers=5) as ex:
        names = list(ex.map(sender, ids))
    uniq = list(dict.fromkeys(names))[:3]
    return "You have %s unread %s in your main inbox, the latest from %s." % (
        "one" if total == 1 else "about %d" % total, _plural(total, "email", "emails"), _list_names(uniq))


def spoken_briefing(now: Optional[datetime] = None) -> str:
    """A short spoken briefing for the start-up greeting. Empty when nothing could be read."""
    now = now or _now()

    def job(fn, *args):
        try:
            return fn(*args), None
        except Exception as exc:
            logger.warning("ULTRON spoken briefing: %s failed", getattr(fn, "__name__", "part"), exc_info=True)
            return "", exc

    with ThreadPoolExecutor(max_workers=5) as ex:
        f_wx = ex.submit(job, _spoken_weather)
        f_cal = ex.submit(job, lambda: _g(lambda t: _spoken_calendar(t, now)))
        f_up = ex.submit(job, lambda: _g(lambda t: _spoken_upcoming(t, now)))
        f_tasks = ex.submit(job, lambda: _g(lambda t: _spoken_tasks(t, now.date())))
        f_mail = ex.submit(job, ultron_mail.spoken)
        wx, wx_err = f_wx.result()
        cal, cal_err = f_cal.result()
        up, _e1 = f_up.result()
        tasks, _e2 = f_tasks.result()
        mail, _e3 = f_mail.result()
    if cal_err is not None:
        if not (wx or up or tasks or mail):
            return ""  # probably offline or not signed in: stay quiet rather than complain at start-up
        cal = "I could not read your calendar just now."
    parts = [p for p in (wx, cal, up, tasks, mail) if p]
    if not parts:
        return ""
    return " ".join(["Today is %s." % now.strftime("%A, %d %B").replace(" 0", " ")] + parts)


# ---------------------------------------------------------------------------
# Entry point used by the orchestrator
# ---------------------------------------------------------------------------

_HEADER = "\n\n[Ultron checked Mr. Singh's linked Google account. Facts:\n%s\n"
_RULES_BRIEF = (
    "Give Mr. Singh a spoken morning briefing in your own voice, section by section, in the order given. "
    "Keep every time, title and name exactly as written. Skip nothing, but keep each section short. "
    "If a section says 'unavailable', say that part could not be checked. Do not invent anything.]"
)
_RULES_PLAIN = "Answer using only these facts. Keep times and titles exactly as written. Do not invent anything.]"


_RULES_MAIL = (
    "Tell him every urgent or important email listed, sender and subject, skipping none. "
    "Then give the counts and the newest email if listed. Do not invent anything.]"
)


def handle(text: str) -> Optional[str]:
    """Return text to append to the user's message, or None for normal chat."""
    try:
        t = (text or "").strip()
        if not t:
            return None
        now = _now()
        if _YES_RE.match(t):
            block = _handle_yes(now)
            return (_HEADER % block + "Answer in one or two sentences.]") if block else None
        if _UNDO_RE.search(t) and len(t) < 80 and not _CREATE_RE.search(t):
            block = _handle_undo(now)
            if block:
                return _HEADER % block + "Answer in one or two sentences.]"
        if _CREATE_RE.search(t):
            req = parse_event_request(t, now)
            if not re.search(r"\b(?:calendar|diary)\b", t, re.I) and req["date"] is None and not req["start"] and "the time" in req["missing"] and "the date" in req["missing"]:
                return None  # sounds like ordinary chat, not a calendar request
            if req["missing"] or req["problem"]:
                if req["problem"]:
                    ask = "%s. Ask whether he means a later time or another day." % req["problem"].capitalize()
                else:
                    ask = "Still needed: %s. Ask him only for that, in one short question." % " and ".join(req["missing"])
                got = []
                if req["title"]:
                    got.append("title '%s'" % req["title"])
                if req["date"]:
                    got.append("date %s" % _day_name(req["date"]))
                block = "NOT CREATED YET. So far: %s.\n%s" % (", ".join(got) or "nothing", ask)
                return _HEADER % block + "Do not say anything was added.]"
            return _HEADER % create_event(req) + "]"
        mail_facts = None if _CREATE_RE.search(t) else ultron_mail.question(t)
        if mail_facts:
            return _HEADER % mail_facts + _RULES_MAIL
        if _BRIEF_RE.search(t):
            return _HEADER % build_briefing(now, full=True) + _RULES_BRIEF
        if _DAY_RE.search(t) and not re.search(r"\b(?:news|tv|television|netflix|f1|formula|race|game|match|movie|movies|weather)\b", t, re.I):
            low = t.lower()
            scope = "tomorrow" if "tomorrow" in low else ("week" if re.search(r"\bweek\b", low) else "today")
            return _HEADER % build_briefing(now, full=False, scope=scope) + _RULES_PLAIN
        return None
    except Exception:
        logger.warning("ULTRON: assistant handler failed", exc_info=True)
        return None
