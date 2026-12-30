"""OrchestratorAgent — multi-turn agent with tool-calling loop.

Supports two modes:

- **function_calling** (default): Uses OpenAI-format tool definitions and
  parses ``tool_calls`` from the engine response.
- **structured**: Uses a THOUGHT/TOOL/INPUT/FINAL_ANSWER text format
  (like ReAct) with a canonical system prompt from the orchestrator
  prompt registry.  This is the format used by the SFT/GRPO training
  pipelines, making the Orchestrator a distinctive trainable agent type.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
from typing import Any, Callable, List, Optional

from openjarvis.agents._stubs import AgentContext, AgentResult, ToolUsingAgent
from openjarvis.core.events import EventBus
from openjarvis.core.registry import AgentRegistry
from openjarvis.core.types import Message, Role, ToolCall, ToolResult
from openjarvis.engine._stubs import InferenceEngine
from openjarvis.tools._stubs import BaseTool

logger = logging.getLogger(__name__)


# ULTRON tool gate: a small model calls tools on trivial messages, so tools
# are attached only when the user's message contains one of these words.
_ULTRON_TOOL_WORDS = (
    "search", "look up", "lookup", "google", "browse", "web", "internet",
    "online", "website", "url", "http", "news", "weather", "run", "running",
    "execute", "code", "coding", "program", "script", "python", "calculate",
    "compute", "file", "folder", "directory", "read", "open", "command",
    "terminal", "shell", "cmd", "powershell", "tool",
    # linked accounts (email, calendar, contacts, drive, notes, code hosting)
    "email", "mail", "gmail", "inbox", "message", "attachment", "find",
    "who sent", "sent me", "calendar", "event", "meeting", "appointment",
    "schedule", "agenda", "contact", "phone number", "drive", "document",
    "doc", "sheet", "spreadsheet", "task", "reminder", "github", "repo",
    "repository", "notion", "note", "outlook", "dropbox", "slack",
    "obsidian", "knowledge", "my data", "my account",
)
_ULTRON_TOOL_RE = re.compile(
    r"\b(?:" + "|".join(w.replace(" ", r"\s*") for w in _ULTRON_TOOL_WORDS)
    + r")(?:s|es|ing|ed)?\b",
    re.IGNORECASE,
)


def _ultron_wants_tools(text: str) -> bool:
    return bool(_ULTRON_TOOL_RE.search(text or ""))


def _ultron_add_knowledge_tool(tools):
    """Give the chat agent the knowledge_search tool when synced data exists."""
    try:
        have = set()
        for t in (tools or []):
            try:
                have.add(str(t.spec.name))
            except Exception:
                pass
        if "knowledge_search" in have:
            return tools
        from pathlib import Path

        from openjarvis.core.config import DEFAULT_CONFIG_DIR

        db = Path(DEFAULT_CONFIG_DIR) / "knowledge.db"
        if not db.exists():
            return tools
        from openjarvis.connectors.retriever import TwoStageRetriever
        from openjarvis.connectors.store import KnowledgeStore
        from openjarvis.tools.knowledge_search import KnowledgeSearchTool

        store = KnowledgeStore(str(db))
        return list(tools or []) + [KnowledgeSearchTool(retriever=TwoStageRetriever(store))]
    except Exception:
        logger.warning("ULTRON: could not attach knowledge_search", exc_info=True)
        return tools


# ---- ULTRON direct lookup: code searches linked accounts, the model only summarises ----
_ULTRON_GROUPS = (
    ("email", re.compile(r"\b(?:e-?mails?|mails?|gmail|inbox)\b", re.I), "(kc.source LIKE '%mail%' OR kc.source = 'outlook')"),
    ("calendar", re.compile(r"\b(?:calendar|events?|meetings?|appointments?|agenda|schedule)\b", re.I), "kc.source LIKE '%calendar%'"),
    ("contact", re.compile(r"\b(?:contacts?|phone\s*numbers?)\b", re.I), "kc.source LIKE '%contact%'"),
    ("drive", re.compile(r"\b(?:drive|documents?|docs?|sheets?|spreadsheets?)\b", re.I), "kc.source LIKE '%drive%'"),
)
_ULTRON_LATEST_RE = re.compile(r"\b(?:latest|last|newest|most\s+recent|recent|recently|new)\b", re.I)
_ULTRON_STOP = frozenset((
    "a an the and or of to in on at for from by with about any all me my mine i you your is are was were be been do does did "
    "have has had can could would should will what whats which who whom whose when where why how find show get tell give check "
    "look see search please hey hi hello ultron sir mr singh there that this these those it its into out up down over under "
    "latest last newest most recent recently new newly one ones some one first second today tomorrow yesterday week month year "
    "email emails mail mails gmail inbox message messages sent send received receive got read calendar event events meeting "
    "meetings appointment appointments agenda schedule contact contacts phone number numbers drive document documents doc docs "
    "sheet sheets spreadsheet spreadsheets saying says said regarding re fw fwd"
).split())


def _ultron_fmt_time(ts):
    try:
        from datetime import datetime

        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt.astimezone().strftime("%a %d %b %Y %H:%M")
    except Exception:
        return str(ts)


def _ultron_ts_key(ts):
    """Sortable UTC value for a timestamp string (handles mixed time zones)."""
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _ultron_clean_sender(author):
    """Sender name without the address (addresses are redacted anyway)."""
    try:
        cleaned = re.sub(r"\s*<[^>]*>", "", author or "").strip().strip('"')
        return cleaned or (author or "")
    except Exception:
        return author or ""


ULTRON_MAIN_ACCOUNT = "ashish1zn06@gmail.com"
_ULTRON_GOOGLE_SOURCES = ("gmail", "gcalendar", "gdrive", "gcontacts", "google_tasks")


def _ultron_account_of(meta, source):
    """Which Google account an item came from; untagged Google items are the main account."""
    if source not in _ULTRON_GOOGLE_SOURCES:
        return "-"
    try:
        import json

        data = json.loads(meta) if isinstance(meta, str) else (meta or {})
        return data.get("account") or ULTRON_MAIN_ACCOUNT
    except Exception:
        return ULTRON_MAIN_ACCOUNT


def _ultron_fix_link(url, account):
    """Open Gmail links in the right Google account (extra accounts are not /u/0)."""
    if url and account not in ("-", ULTRON_MAIN_ACCOUNT) and "/mail/u/0/" in url:
        return url.replace("/mail/u/0/", "/mail/u/" + account + "/")
    return url


_ULTRON_FROM_RE = re.compile(
    r"\bfrom\s+(.+?)(?:\s+(?:about|regarding|re|on|with|saying|containing|that)\s+(.+))?$", re.I
)


def _ultron_words(s):
    return [t for t in re.findall(r"\w+", (s or "").lower()) if len(t) > 1 and t not in _ULTRON_STOP]


_ULTRON_GENERIC = set(
    "latest newest last recent most new email emails mail mails message messages inbox "
    "gmail account my the a an is was are what whats which show me find get give tell "
    "check read open hi hey ultron please can could you i did do have has receive "
    "received got any of on in for at to and sir".split()
)


def _ultron_account_key(value):
    """'Ashish1zn06@gamil.com' -> 'ashish1zn' (no domain, dots or trailing digits)."""
    local = (value or "").lower().split("@")[0]
    return re.sub(r"[^a-z0-9]", "", local).rstrip("0123456789")


def _ultron_pick_account(text, config_dir):
    """Return (account_name or None, text with the account wording removed)."""
    import difflib

    names = []
    main = _ultron_account_of("{}", "gmail").split("@")[0].lower()
    if main:
        names.append(main)
    extra = config_dir / "connectors" / "accounts"
    if extra.is_dir():
        names += sorted(p.name.lower() for p in extra.iterdir() if p.is_dir())
    for m in re.finditer(r"[A-Za-z0-9._+-]+(?:@[A-Za-z0-9.-]+)?", text):
        key = _ultron_account_key(m.group(0).strip("."))
        if len(key) < 6:
            continue
        before = text[: m.start()]
        if re.search(r"\b(from|by)\s+$", before, re.I):
            continue  # "from someone@..." means the sender, not the account
        for name in names:
            ratio = difflib.SequenceMatcher(None, key, _ultron_account_key(name)).ratio()
            if ratio >= 0.85:
                before = re.sub(
                    r"(\b(on|in|for|at|of|from)\s+)?(\b(my|the)\s+)?$", "", before, flags=re.I
                )
                after = re.sub(
                    r"^(\s*(e-?mail\s+|gmail\s+)?(account|inbox))?", "", text[m.end():], flags=re.I
                )
                return name, " ".join((before + " " + after).split())
    return None, text


def _ultron_direct_lookup(text):
    """Return a results block for account questions, or None to use the normal path."""
    try:
        group = None
        for name, rx, clause in _ULTRON_GROUPS:
            if rx.search(text or ""):
                group = (name, clause)
                break
        if group is None:
            return None
        from pathlib import Path

        from openjarvis.core.config import DEFAULT_CONFIG_DIR

        db = Path(DEFAULT_CONFIG_DIR) / "knowledge.db"
        if not db.exists():
            return None
        import sqlite3
        from datetime import datetime, timezone

        name, clause = group
        account_name, text = _ultron_pick_account(text or "", Path(DEFAULT_CONFIG_DIR))
        if account_name:
            clause = "(%s) AND ultron_acct(kc.metadata, kc.source) = '%s'" % (
                clause, account_name.replace("'", "''"))
        latest = bool(_ULTRON_LATEST_RE.search(text))
        if latest or re.search(r"\btoday\b", text, re.I):
            from openjarvis.ultron_autosync import refresh_now

            refresh_now("gcalendar" if name == "calendar" else "gmail")
        m = _ULTRON_FROM_RE.search((text or "").strip().rstrip("?.! "))
        sender = _ultron_words(m.group(1))[:3] if m else []
        topic = _ultron_words(m.group(2))[:4] if (m and m.group(2)) else []
        if sender:
            terms = topic
        else:
            terms = _ultron_words(text)[:6]
            if (latest or account_name) and all(t.lower() in _ULTRON_GENERIC for t in terms):
                terms = []
        cols = "kc.doc_id, kc.title, kc.author, kc.timestamp, kc.url, substr(kc.content,1,400), kc.source, kc.metadata"
        row_limit = 600 if latest else 80
        conn = sqlite3.connect(str(db), timeout=10)
        conn.create_function(
            "ultron_acct", 2,
            lambda meta, source: _ultron_account_of(meta, source or "").split("@")[0].lower())
        try:
            rows = []
            if sender or terms:
                for joiner in (" AND ", " OR "):
                    parts = []
                    if sender:
                        parts.append("author : (" + joiner.join('"%s"' % t for t in sender) + ")")
                    if terms:
                        parts.append("(" + " OR ".join('"%s"' % t for t in terms) + ")")
                    q = " AND ".join(parts)
                    rows = conn.execute(
                        "SELECT " + cols + ", abs(bm25(knowledge_fts)) AS score FROM knowledge_fts "
                        "JOIN knowledge_chunks kc ON knowledge_fts.rowid = kc.rowid "
                        "WHERE knowledge_fts MATCH ? AND kc.deleted_at IS NULL AND " + clause +
                        " ORDER BY " + ("julianday(kc.timestamp) DESC" if latest else "score DESC") + " LIMIT " + str(row_limit),
                        (q,),
                    ).fetchall()
                    if rows:
                        break
            else:
                if name == "calendar":
                    now = datetime.now(timezone.utc).isoformat()
                    rows = conn.execute(
                        "SELECT " + cols + ", 0 FROM knowledge_chunks kc WHERE kc.deleted_at IS NULL AND "
                        + clause + " AND julianday(kc.timestamp) >= julianday(?) ORDER BY julianday(kc.timestamp) ASC LIMIT 40",
                        (now,),
                    ).fetchall()
                if not rows:
                    rows = conn.execute(
                        "SELECT " + cols + ", 0 FROM knowledge_chunks kc WHERE kc.deleted_at IS NULL AND "
                        + clause + " ORDER BY julianday(kc.timestamp) DESC LIMIT 200"
                    ).fetchall()
        finally:
            conn.close()

        seen = set()
        items = []
        for doc_id, title, author, ts, url, content, source, meta, _score in rows:
            key = doc_id or url or title
            if key in seen:
                continue
            seen.add(key)
            items.append((title or "", author or "", ts or "", url or "", (content or ""), source or "", _ultron_account_of(meta, source or "")))
        if latest or (not terms and not sender):
            if name == "calendar" and not terms and not sender:
                pass
            else:
                items.sort(key=lambda r: _ultron_ts_key(r[2]), reverse=True)
        limit = 1 if (latest and sender) else (3 if latest else 4)
        if latest and not terms and name != "calendar" and not re.search(r"\b(e?-?mails|messages)\b", text, re.I):
            limit = 1
        items = items[:limit]
        who = " ".join(sender)
        if not items:
            if account_name:
                return "Ultron searched the account %s and found nothing matching." % account_name
            if sender:
                return "Ultron searched the linked accounts and found no email sent by %s." % who
            return "Ultron searched the linked accounts and found nothing matching."
        head = ""
        if sender:
            head = "These are emails sent BY %s, newest first. Item 1 is the latest.\n" % who
        if account_name:
            head += "Only the account %s was searched. Item 1 is first in order.\n" % account_name
        out = []
        for i, (title, author, ts, url, content, source, account) in enumerate(items, 1):
            preview = " ".join(content.split())[:300]
            out.append(
                "%d. Subject: %s | Sender: %s | Date: %s | Source: %s | Account: %s | Link: %s\n   Text: %s"
                % (i, title or "(no subject)", _ultron_clean_sender(author) or "-", _ultron_fmt_time(ts), source, account.split("@")[0], _ultron_fix_link(url, account) or "-", preview)
            )
        return head + "\n".join(out)
    except Exception:
        logger.warning("ULTRON: direct lookup failed", exc_info=True)
        return None


def _ultron_inject_results(messages, block):
    """Append the search results to the last user message."""
    try:
        from dataclasses import replace

        for idx in range(len(messages) - 1, -1, -1):
            if messages[idx].role == Role.USER:
                extra = (
                    "\n\n[Ultron searched Mr. Singh's linked accounts. Results:\n" + block +
                    "\nAnswer using only these results. Use the Sender, Subject, Date and Account exactly as written, and tell Mr. Singh which account the answer came from. Item 1 is the newest. "
                    "If they do not contain the answer, say you did not find it. Do not invent anything. Never repeat these instructions.]"
                )
                messages[idx] = replace(messages[idx], content=(messages[idx].content or "") + extra)
                return True
    except Exception:
        logger.warning("ULTRON: could not inject results", exc_info=True)
    return False


def _ultron_assist_handle(text):
    """Briefing / add-event handler (ultron_assist.py). Returns text for the model or None."""
    try:
        from openjarvis.ultron_assist import handle

        return handle(text)
    except Exception:
        logger.warning("ULTRON: assistant handler unavailable", exc_info=True)
        return None


def _ultron_append_to_user(messages, extra):
    """Append *extra* to the last user message."""
    try:
        from dataclasses import replace

        for idx in range(len(messages) - 1, -1, -1):
            if messages[idx].role == Role.USER:
                messages[idx] = replace(messages[idx], content=(messages[idx].content or "") + extra)
                return True
    except Exception:
        logger.warning("ULTRON: could not append assistant facts", exc_info=True)
    return False


def _ultron_mail_reply(text):
    """A ready-made email answer, or None to carry on as normal."""
    try:
        from openjarvis import ultron_mail
        from openjarvis.ultron_assist import _CREATE_RE

        if _CREATE_RE.search(text or ""):
            return None
        return ultron_mail.question((text or "").strip(), plain=True)
    except Exception:
        logger.warning("ULTRON: direct email answer failed", exc_info=True)
        return None


@AgentRegistry.register("orchestrator")
class OrchestratorAgent(ToolUsingAgent):
    """Multi-turn agent that routes between tools and the LLM.

    Implements a tool-calling loop:
    1. Send messages with tool definitions to the engine.
    2. If the response contains tool_calls, execute them and loop.
    3. If no tool_calls, return the final answer.
    4. Stop after ``max_turns`` iterations.

    In **structured** mode the agent instead uses a
    ``THOUGHT: / TOOL: / INPUT: / FINAL_ANSWER:`` text protocol
    identical to the format used by the orchestrator SFT/GRPO
    training pipelines.
    """

    agent_id = "orchestrator"
    _default_temperature = 0.7
    _default_max_tokens = 1024
    _default_max_turns = 10

    def __init__(
        self,
        engine: InferenceEngine,
        model: str,
        *,
        tools: Optional[List[BaseTool]] = None,
        bus: Optional[EventBus] = None,
        max_turns: Optional[int] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        mode: str = "function_calling",
        system_prompt: Optional[str] = None,
        prompt_builder: Optional[Any] = None,
        parallel_tools: bool = True,
        interactive: bool = False,
        confirm_callback=None,
        capability_policy: Optional[Any] = None,
        agent_id: Optional[str] = None,
        rate_limiter: Optional[Any] = None,
        before_tool_call: Optional[Callable[[str, dict[str, Any]], bool]] = None,
    ) -> None:
        tools = _ultron_add_knowledge_tool(tools)
        super().__init__(
            engine,
            model,
            tools=tools,
            bus=bus,
            max_turns=max_turns,
            temperature=temperature,
            max_tokens=max_tokens,
            interactive=interactive,
            confirm_callback=confirm_callback,
            prompt_builder=prompt_builder,
            capability_policy=capability_policy,
            agent_id=agent_id,
            rate_limiter=rate_limiter,
        )
        self._mode = mode
        self._system_prompt = system_prompt
        self._parallel_tools = parallel_tools
        self._before_tool_call = before_tool_call

    def run(
        self,
        input: str,
        context: Optional[AgentContext] = None,
        **kwargs: Any,
    ) -> AgentResult:
        if self._mode == "structured":
            return self._run_structured(input, context, **kwargs)
        return self._run_function_calling(input, context, **kwargs)

    # ------------------------------------------------------------------
    # Governance hook
    # ------------------------------------------------------------------

    @staticmethod
    def _governance_denial(tool_name: str, reason: str) -> ToolResult:
        return ToolResult(
            tool_name=tool_name,
            content=(
                f"[Governance] Tool '{tool_name}' was not approved ({reason}). "
                "Adjust your plan and try a different approach."
            ),
            success=False,
        )

    def _check_tool_allowed(self, tc: ToolCall) -> Optional[ToolResult]:
        """Call before_tool_call hook if set.

        Returns None to allow execution, or a denial ToolResult to inject
        instead of running the tool. Invalid arguments and hook failures deny
        execution so a governance integration cannot fail open.
        """
        if self._before_tool_call is None:
            return None

        try:
            tool_args = json.loads(tc.arguments) if tc.arguments else {}
        except (json.JSONDecodeError, TypeError):
            return self._governance_denial(tc.name, "invalid tool arguments")
        if not isinstance(tool_args, dict):
            return self._governance_denial(tc.name, "tool arguments are not an object")

        try:
            allowed = self._before_tool_call(tc.name, tool_args)
        except Exception:
            logger.exception("before_tool_call hook failed for tool %s", tc.name)
            return self._governance_denial(tc.name, "governance check failed")
        if allowed:
            return None
        return self._governance_denial(tc.name, "policy denied the call")

    # ------------------------------------------------------------------
    # Structured mode (THOUGHT/TOOL/INPUT/FINAL_ANSWER)
    # ------------------------------------------------------------------

    def _run_structured(
        self,
        input: str,
        context: Optional[AgentContext] = None,
        **kwargs: Any,
    ) -> AgentResult:
        self._emit_turn_start(input)

        # Build system prompt
        if self._system_prompt:
            sys_prompt = self._system_prompt
        else:
            from openjarvis.learning.intelligence.orchestrator.prompt_registry import (
                build_system_prompt,
            )

            sys_prompt = build_system_prompt(tools=self._tools)

        messages = self._build_messages(input, context, system_prompt=sys_prompt)

        all_tool_results: list[ToolResult] = []
        turns = 0

        for _turn in range(self._max_turns):
            turns += 1

            if self._loop_guard:
                messages = self._loop_guard.compress_context(messages)

            result = self._generate(messages)
            content = result.get("content", "")

            parsed = self._parse_structured_response(content)

            # FINAL_ANSWER -> done
            if parsed["final_answer"]:
                self._emit_turn_end(turns=turns)
                return AgentResult(
                    content=parsed["final_answer"],
                    tool_results=all_tool_results,
                    turns=turns,
                )

            # TOOL -> execute
            if parsed["tool"]:
                messages.append(Message(role=Role.ASSISTANT, content=content))

                tool_call = ToolCall(
                    id=f"orch_{turns}",
                    name=parsed["tool"],
                    arguments=self._normalize_structured_tool_input(
                        parsed["tool"],
                        parsed["input"],
                    ),
                )
                denial = self._check_tool_allowed(tool_call)
                if denial is not None:
                    tool_result = denial
                else:
                    tool_result = self._executor.execute(tool_call)
                all_tool_results.append(tool_result)

                if tool_result.success:
                    observation = f"Observation: {tool_result.content}"
                else:
                    observation = (
                        f"Observation: Tool '{tool_result.tool_name}' failed: "
                        f"{tool_result.content}"
                    )
                messages.append(Message(role=Role.USER, content=observation))
                continue

            # Neither -> treat content as final answer
            self._emit_turn_end(turns=turns)
            return AgentResult(
                content=content,
                tool_results=all_tool_results,
                turns=turns,
            )

        # Max turns exceeded
        return self._max_turns_result(all_tool_results, turns)

    def _normalize_structured_tool_input(
        self,
        tool_name: str,
        raw_input: str,
    ) -> str:
        """Map unambiguous structured text input to a string parameter."""
        if not raw_input:
            return "{}"

        try:
            parsed_input = json.loads(raw_input)
        except json.JSONDecodeError:
            invalid_json = True
            string_value = raw_input
        else:
            invalid_json = False
            if isinstance(parsed_input, dict):
                return raw_input
            # INPUT is a text protocol. A non-object JSON value such as 42,
            # true, null, or [1, 2] may still be the intended text for a tool's
            # string parameter. Quoted JSON strings are decoded to remove only
            # their surrounding quotes; other values retain their source text.
            string_value = parsed_input if isinstance(parsed_input, str) else raw_input

        tool_spec = None
        for candidate in reversed(self._tools):
            candidate_spec = candidate.spec
            if candidate_spec.name == tool_name:
                tool_spec = candidate_spec
                break
        if tool_spec is None:
            return raw_input

        parameters = tool_spec.parameters
        parameter_container_type = parameters.get("type")
        if parameter_container_type not in (None, "object"):
            return raw_input

        properties = parameters.get("properties", {})
        required = parameters.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            return raw_input

        if len(required) == 1 and required[0] in properties:
            parameter_name = required[0]
        elif not required and len(properties) == 1:
            parameter_name = next(iter(properties))
        else:
            return raw_input

        parameter_schema = properties[parameter_name]
        if not isinstance(parameter_schema, dict):
            return raw_input
        parameter_type = parameter_schema.get("type")
        accepts_string = parameter_type == "string" or (
            isinstance(parameter_type, list) and "string" in parameter_type
        )
        if not accepts_string:
            return raw_input

        allow_object_text = (
            tool_spec.metadata.get("structured_allow_object_text") is True
        )
        starts_like_object = raw_input.lstrip("\ufeff \t\r\n").startswith("{")
        if invalid_json and starts_like_object and not allow_object_text:
            return raw_input

        return json.dumps({parameter_name: string_value})

    @staticmethod
    def _parse_structured_response(text: str) -> dict:
        """Parse THOUGHT/TOOL/INPUT/FINAL_ANSWER from model output."""
        result = {
            "thought": "",
            "tool": "",
            "input": "",
            "final_answer": "",
        }

        thought_match = re.search(
            r"THOUGHT:\s*(.+?)(?=\nTOOL:|\nFINAL[_ ]?ANSWER:|\Z)",
            text,
            re.DOTALL | re.IGNORECASE,
        )
        if thought_match:
            result["thought"] = thought_match.group(1).strip()

        final_match = re.search(
            r"FINAL[_ ]?ANSWER:\s*(.+)",
            text,
            re.DOTALL | re.IGNORECASE,
        )
        if final_match:
            result["final_answer"] = final_match.group(1).strip()
            return result

        tool_match = re.search(r"TOOL:\s*(.+)", text, re.IGNORECASE)
        if tool_match:
            result["tool"] = tool_match.group(1).strip()

        input_match = re.search(
            r"INPUT:\s*(.+?)(?=\nTHOUGHT:|\nTOOL:|\nFINAL|\Z)",
            text,
            re.DOTALL | re.IGNORECASE,
        )
        if input_match:
            result["input"] = input_match.group(1).strip()

        return result

    # ------------------------------------------------------------------
    # Function-calling mode (original behaviour)
    # ------------------------------------------------------------------

    def _run_function_calling(
        self,
        input: str,
        context: Optional[AgentContext] = None,
        **kwargs: Any,
    ) -> AgentResult:
        self._emit_turn_start(input)

        # ULTRON direct answer: email lists are written by code, not the model.
        from openjarvis.ultron_send import reply as _ultron_send
        _ultron_sent = _ultron_send(input)
        if _ultron_sent:
            self._emit_turn_end(turns=1, content_length=len(_ultron_sent))
            return AgentResult(content=_ultron_sent, tool_results=[], turns=1)
        from openjarvis.ultron_tidy import reply as _ultron_tidy
        _ultron_tidied = _ultron_tidy(input)
        if _ultron_tidied:
            self._emit_turn_end(turns=1, content_length=len(_ultron_tidied))
            return AgentResult(content=_ultron_tidied, tool_results=[], turns=1)
        from openjarvis.ultron_draft import reply as _ultron_draft
        _ultron_drafted = _ultron_draft(input)
        if _ultron_drafted:
            self._emit_turn_end(turns=1, content_length=len(_ultron_drafted))
            return AgentResult(content=_ultron_drafted, tool_results=[], turns=1)
        _ultron_reply = _ultron_mail_reply(input)
        if _ultron_reply:
            self._emit_turn_end(turns=1, content_length=len(_ultron_reply))
            return AgentResult(content=_ultron_reply, tool_results=[], turns=1)

        # Build initial messages
        messages = self._build_messages(
            input,
            context,
            system_prompt=self._system_prompt,
        )

        # Get OpenAI-format tool definitions
        openai_tools = self._executor.get_openai_tools() if self._tools else []
        # ULTRON tool gate: offer tools only when the message asks for them.
        if openai_tools and not _ultron_wants_tools(input):
            openai_tools = []
        # ULTRON direct lookup: code searches linked accounts, model only summarises.
        _ultron_extra = _ultron_assist_handle(input)
        if _ultron_extra and _ultron_append_to_user(messages, _ultron_extra):
            openai_tools = []
        else:
            _ultron_block = _ultron_direct_lookup(input)
            if _ultron_block is not None and _ultron_inject_results(messages, _ultron_block):
                openai_tools = []

        all_tool_results: list[ToolResult] = []
        turns = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0

        for _turn in range(self._max_turns):
            turns += 1

            if self._loop_guard:
                messages = self._loop_guard.compress_context(messages)

            # Build generate kwargs
            gen_kwargs: dict[str, Any] = {}
            if openai_tools:
                gen_kwargs["tools"] = openai_tools

            result = self._generate(messages, **gen_kwargs)

            # Accumulate token usage
            usage = result.get("usage", {})
            total_prompt_tokens += usage.get("prompt_tokens", 0)
            total_completion_tokens += usage.get("completion_tokens", 0)

            content = result.get("content", "")
            raw_tool_calls = result.get("tool_calls", [])

            # No tool calls -> check continuation, then final answer
            if not raw_tool_calls:
                content = self._check_continuation(result, messages)
                content = self._strip_think_tags(content)
                self._emit_turn_end(turns=turns, content_length=len(content))
                return AgentResult(
                    content=content,
                    tool_results=all_tool_results,
                    turns=turns,
                    metadata={
                        "prompt_tokens": total_prompt_tokens,
                        "completion_tokens": total_completion_tokens,
                        "total_tokens": total_prompt_tokens + total_completion_tokens,
                    },
                )

            # Build ToolCall objects from raw dicts
            tool_calls = [
                ToolCall(
                    id=tc.get("id", f"call_{i}"),
                    name=tc.get("name", ""),
                    arguments=tc.get("arguments", "{}"),
                )
                for i, tc in enumerate(raw_tool_calls)
            ]

            # Append assistant message with tool calls
            messages.append(
                Message(
                    role=Role.ASSISTANT,
                    content=content,
                    tool_calls=tool_calls,
                )
            )

            # Execute each tool (with loop guard check) and append results
            if self._parallel_tools and len(tool_calls) > 1:
                # Governance callbacks often wrap stateful policy engines and
                # are not assumed to be thread-safe. Evaluate them in request
                # order before dispatching the approved tool work in parallel.
                results_map: dict[int, tuple[ToolCall, ToolResult]] = {}
                approved_calls: list[ToolCall] = []
                for tc in tool_calls:
                    denial = self._check_tool_allowed(tc)
                    if denial is None:
                        approved_calls.append(tc)
                    else:
                        results_map[id(tc)] = (tc, denial)

                def _exec_tool(tc: ToolCall) -> tuple:
                    if self._loop_guard:
                        verdict = self._loop_guard.check_call(
                            tc.name,
                            tc.arguments,
                        )
                        if verdict.blocked:
                            return tc, ToolResult(
                                tool_name=tc.name,
                                content=f"Loop guard: {verdict.reason}",
                                success=False,
                            )
                    return tc, self._executor.execute(tc)

                if approved_calls:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=len(approved_calls),
                    ) as pool:
                        futures = {
                            pool.submit(_exec_tool, tc): tc for tc in approved_calls
                        }
                        for future in concurrent.futures.as_completed(futures):
                            tc_orig = futures[future]
                            results_map[id(tc_orig)] = future.result()

                # Append results in original order
                for tc in tool_calls:
                    _, tool_result = results_map[id(tc)]
                    all_tool_results.append(tool_result)
                    messages.append(
                        Message(
                            role=Role.TOOL,
                            content=tool_result.content,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                    )
            else:
                # Sequential execution
                for tc in tool_calls:
                    # Governance hook check before execution
                    denial = self._check_tool_allowed(tc)
                    if denial is not None:
                        all_tool_results.append(denial)
                        messages.append(
                            Message(
                                role=Role.TOOL,
                                content=denial.content,
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                        continue

                    # Loop guard check before execution
                    if self._loop_guard:
                        verdict = self._loop_guard.check_call(
                            tc.name,
                            tc.arguments,
                        )
                        if verdict.blocked:
                            tool_result = ToolResult(
                                tool_name=tc.name,
                                content=f"Loop guard: {verdict.reason}",
                                success=False,
                            )
                            all_tool_results.append(tool_result)
                            messages.append(
                                Message(
                                    role=Role.TOOL,
                                    content=tool_result.content,
                                    tool_call_id=tc.id,
                                    name=tc.name,
                                )
                            )
                            continue

                    tool_result = self._executor.execute(tc)
                    all_tool_results.append(tool_result)

                    # Append tool response message
                    messages.append(
                        Message(
                            role=Role.TOOL,
                            content=tool_result.content,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                    )

        # Max turns exceeded
        final_content = self._strip_think_tags(content) if content else ""
        self._emit_turn_end(turns=turns, max_turns_exceeded=True)
        return AgentResult(
            content=final_content or "Maximum turns reached without a final answer.",
            tool_results=all_tool_results,
            turns=turns,
            metadata={
                "max_turns_exceeded": True,
                "prompt_tokens": total_prompt_tokens,
                "completion_tokens": total_completion_tokens,
                "total_tokens": total_prompt_tokens + total_completion_tokens,
            },
        )


__all__ = ["OrchestratorAgent"]


# ULTRON: the model must not claim email actions.
from openjarvis.ultron_guard import install as _ultron_guard  # noqa: E402

_ultron_guard(OrchestratorAgent)
