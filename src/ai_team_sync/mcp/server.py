"""MCP Server for ai-team-sync integration with Claude Code - Complete Edition."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

import httpx
from mcp.server import Server
from mcp.types import Tool, TextContent

from ai_team_sync.mcp import caller_context as caller_ctx
from ai_team_sync.session_target import (ownership_refusal,
                                         resolve_completion_target)
from ai_team_sync.session_marker import (
    derived_working_description,
    is_autoregistered,
)


# MCP Server instance
mcp_server = Server("ai-team-sync")
_MCP_INSTANCE_TOKEN = secrets.token_hex(4)

# Server URL from environment
SERVER_URL = os.environ.get("ATS_SERVER_URL", "http://localhost:8400")


def _response_error_message(response: httpx.Response) -> str:
    """Extract a useful refusal reason from an ATS JSON error response."""
    try:
        payload = response.json()
        detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("error") or detail)
        return str(detail)
    except Exception:  # noqa: BLE001
        return str(getattr(response, "text", "") or f"HTTP {response.status_code}")

# Session file for persistence
# Honors $ATS_STATE_DIR, so a delegated child launched with its own state
# directory cannot read or write its parent's pointers.
def _session_file() -> Path:
    from ai_team_sync import session_pointer as sp
    return sp.global_pointer_path()


def get_git_user() -> str:
    """Get git user name."""
    try:
        result = subprocess.run(
            ["git", "config", "user.name"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def get_git_branch(repo_root: str = "") -> str:
    """Current git branch of `repo_root` (#3841), else of this process's cwd."""
    if repo_root:
        from ai_team_sync.git_utils import repo_branch
        return repo_branch(repo_root)
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


def _ats_http(**kwargs) -> httpx.AsyncClient:
    """An HTTP client for ATS, never routed through an environment proxy.

    Every ATS request carries session capabilities in headers, and httpx
    forwards plain-HTTP headers to a proxy (Codex b20a177c S2). Classifying the
    host as loopback missed spellings such as 127.1 (confirmation 04946ace), and
    ATS is a local coordination server a proxy never legitimately fronts, so the
    environment is ignored for every ATS URL."""
    return httpx.AsyncClient(trust_env=False, **kwargs)


# Repo anchoring (ats-lockcheck-repo-anchoring-p01) is OPT-IN via the explicit
# repo_root tool argument. Deliberately NO cwd-derived default: on multi-repo
# boxes the MCP process cwd (~/Documents) is not the repo being locked, and a
# wrong anchor silently disables enforcement for the real repo (false negative
# — strictly worse than the cross-repo false positive this feature fixes).


def detect_agent() -> str:
    """Detect which AI agent is active.

    Honors ATS_AGENT (explicit override) first, then known env signatures.
    NOTE: Claude Code sets CLAUDECODE (no underscore) — the old CLAUDE_CODE-only
    check returned 'unknown', which is why concurrent sessions all showed as the
    git user with '(unknown)' (#1556). Mirrors cli._detect_agent.
    """
    from ai_team_sync import session_pointer as sp
    return sp.detect_agent()  # one detection (#2517)


def session_agent_label() -> str:
    """Per-session agent identity: base agent type + a short session token so two
    CONCURRENT sessions of the same agent are distinguishable (#1556) instead of
    collapsing to one 'claude-code'. Token from CLAUDE_CODE_SESSION_ID / ATS_SESSION.

    This server is spawned once per Claude process, so its own
    CLAUDE_CODE_SESSION_ID goes stale at the first /clear while every hook sees
    the rotated value. The lock guard self-excludes by string-matching the live
    hook cid against this label, so reading the environment directly made a
    session block its own edits (#2003). session_pointer.claude_session_id()
    prefers the cid the SessionStart hook published for this Claude process.
    """
    bound = caller_ctx.bound_caller()
    if bound is not None:
        return bound.agent_label

    from ai_team_sync import session_pointer as sp

    base = detect_agent()
    label = sp.agent_label(base)
    if base == "codex" and label == base and not os.environ.get("ATS_DELEGATION"):
        return f"codex:{_MCP_INSTANCE_TOKEN}"
    return label


# Identity of the session THIS MCP process started. A stdio MCP server is
# spawned once per agent session and lives as long as it, so in-process memory
# is the one identity no other agent can write — the property every file-based
# pointer lacks. Codex in particular has no CLAUDE_CODE_SESSION_ID and so no
# per-session pointer file; without this it could only fall back to the shared
# global file, which is exactly how it completed a delegated child's row on
# 2026-09-11 while reporting that its own session had completed.
_IN_PROCESS_SESSION_ID: str | None = None
# Every session this process opened -> its capability (#3593). One MCP process
# may hold several at once: two repositories or two tickets in one Claude
# session, and every parallel subagent of that session (they share this one
# stdio process). A single token slot let each start_session destroy the
# previous session's capability, so that session could no longer be completed,
# paused or resumed and was left to the reaper. _IN_PROCESS_SESSION_ID stays
# the DEFAULT target (the most recently opened); a tool that takes session_id
# may name any session in this map, and no other.
_IN_PROCESS_TOKENS: dict[str, str] = {}
# What this process learned about a session it holds, from ITS OWN results:
# "completed" after its own successful completion, "revoked" when the server
# refused the capability itself. Absent means open. A completed session's
# capability is KEPT: a completed sender may still readdress its unread direct
# message after turnover (routers/messages.readdress_message), and that
# authority is exactly its own capability. Non-open sessions are only never
# chosen as the default target while an open one remains, and only they are
# ever evicted (#3593 review r2, blocker 1).
_IN_PROCESS_STATE: dict[str, str] = {}
# Registered subagents (start_session with parent_session_id): child -> parent.
# The relationship is explicit registration context, never inferred from the
# Claude session id every subagent of one Claude session shares.
_IN_PROCESS_PARENT: dict[str, str] = {}
# Sessions a Claude Code SUBAGENT opened (#3677): session -> the subagent's
# agent id, as the ATS PreToolUse hook recorded it for that start_session call.
# Such a session is the subagent's own default (its agent pointer), never this
# process's default and never chosen as the next one.
_IN_PROCESS_AGENT: dict[str, str] = {}
# Why the last capability lookup for a session came back empty, for refusals
# that say WHY instead of a bare "missing".
_CAPABILITY_PROBLEMS: dict[str, str] = {}


def _default_session_id() -> str | None:
    bound = caller_ctx.bound_caller()
    return bound.default_session_id if bound is not None else _IN_PROCESS_SESSION_ID


def _set_default_session_id(session_id: str | None) -> None:
    global _IN_PROCESS_SESSION_ID
    bound = caller_ctx.bound_caller()
    if bound is not None:
        bound.default_session_id = session_id
    else:  # direct-call compatibility for the established unit-test seam
        _IN_PROCESS_SESSION_ID = session_id


def _tokens() -> dict[str, str]:
    bound = caller_ctx.bound_caller()
    return bound.tokens if bound is not None else _IN_PROCESS_TOKENS


def _states() -> dict[str, str]:
    bound = caller_ctx.bound_caller()
    return bound.states if bound is not None else _IN_PROCESS_STATE


def _parents() -> dict[str, str]:
    bound = caller_ctx.bound_caller()
    return bound.parents if bound is not None else _IN_PROCESS_PARENT


def _agent_sessions() -> dict[str, str]:
    bound = caller_ctx.bound_caller()
    return bound.agent_sessions if bound is not None else _IN_PROCESS_AGENT


def _capability_problems() -> dict[str, str]:
    bound = caller_ctx.bound_caller()
    return (bound.capability_problems if bound is not None
            else _CAPABILITY_PROBLEMS)


def _client_id() -> str | None:
    bound = caller_ctx.bound_caller()
    return bound.client_id if bound is not None else None


def _caller_agent() -> str | None:
    """Which agent of this client issued the current call (#3677): a Claude
    Code subagent id, '' for the main thread, None when not known. Known only
    when the ATS PreToolUse hook recorded this call's tool_use_id."""
    return caller_ctx.tool_caller()


def _caller_agent_session() -> str | None:
    """The session the CALLING SUBAGENT started (its agent pointer), or None.

    Only a session whose capability entry this caller context or this client's
    keyring holds -- in any state, so a subagent whose own session completed
    keeps acting as that completed session (and is refused there) instead of
    silently falling back to its parent's session. None for the main thread and
    for an unknown caller: they keep the process default."""
    agent = _caller_agent()
    if not agent:
        return None
    from ai_team_sync import session_pointer as sp
    cid = _client_id() or sp.claude_session_id()
    sid = sp.read_agent_pointer(cid, agent)
    if not sid:
        return None
    if sid in _tokens() or sid in _states():
        return sid
    try:
        if sid in sp.capability_entries(cid):
            return sid
    except sp.CapabilityStoreError:
        pass
    return None

# Tools whose `session_id` argument selects which of this process's own
# sessions acts. complete_session has its own targeting (session_target).
_IN_PROCESS_TARGETING_TOOLS = frozenset({
    "log_decision", "pause_session", "resume_session", "extend_scope",
    "readdress_message", "message_status", "send_message", "message_inbox",
    "acknowledge_message", "delete_lock", "reconcile_delegation", "ask_operator",
    "release_abandoned_session", "record_lifecycle", "transfer_locks"})


from ai_team_sync.abandoned_release import (  # noqa: E402
    KEEP_LABEL, RELEASE_LABEL, TICKETLESS_RELEASE_TICKET, keep_ruling, release_question_key,
    release_ruling)


def _release_question(target: dict, reason: str) -> str:
    """The operator's question, built from the target's LIVE facts (#3844). The
    server checks that the question he answered names this exact session."""
    idle = target.get("idle_seconds")
    silent = (f"silent {int(idle // 86400)} day(s) {int(idle % 86400 // 3600)} h"
              if isinstance(idle, (int, float)) else "silent for an unknown time")
    role = target.get("ticket_role") or "session"
    ticket = f" of ticket #{target['ticket_id']}" if target.get("ticket_id") else ""
    blocked = (f" While it stays {target.get('status')}, ticket #{target['ticket_id']} cannot "
               "get a new owner." if target.get("ticket_role") == "owner" else "")
    text = (f"An ATS {target.get('status')} {role}{ticket} looks abandoned: "
            f"{target.get('agent')}, {silent}, holding {target.get('lock_count', 0)} lock(s)."
            f"{blocked} Release completes it permanently and frees its locks and ticket "
            f"ownership; Keep leaves it as it is.")
    suffix = f" (session {target.get('id')})"
    room = 700 - len(text) - len(suffix) - len(" Requester's reason: ")
    if reason.strip() and room > 20:  # Echo takes at most 700 characters
        text += f" Requester's reason: {reason.strip()[:room]}"
    return (text + suffix)[-700:] if len(text + suffix) > 700 else text + suffix


async def _release_abandoned(client, oq, own: str, arguments: dict) -> str:
    target_id = str(arguments.get("target_session_id") or "")
    question_key = release_question_key(target_id)
    r = await client.get(f"{SERVER_URL}/api/sessions/{target_id}")
    if r.status_code != 200:
        return f"❌ No session {target_id} (HTTP {r.status_code})."
    target = r.json()
    qid = str(arguments.get("question_id") or "")
    if not qid:
        if target.get("status") not in ("active", "paused"):
            return f"❌ Session {target_id} is {target.get('status')}; nothing to release."
        # A ticketless session's release is recorded on the abandoned-session
        # release ticket; the server accepts no other (Codex a7fc47f5 B1).
        ticket = target.get("ticket_id") or TICKETLESS_RELEASE_TICKET
        ask = {"tower_task_id": ticket, "question_key": question_key,
               "question": _release_question(target, str(arguments.get("reason") or "")),
               "options": [
                   {"label": RELEASE_LABEL, "ruling": release_ruling(target_id)},
                   {"label": KEEP_LABEL, "ruling": keep_ruling(target_id)}],
               "context": {"project": "ATS coordination",
                           "detail": f"ticket #{ticket}; requested by session {own}"},
               "moments_blocked": 10 if target.get("ticket_role") == "owner" else 0}
        token = oq.delivery_token(_capability_for(own), own, ticket, question_key)
        resp = await client.post(f"{oq.ECHO_URL}/api/operator-questions",
                                 json=oq.ask_payload(own, ask, token), timeout=90.0)
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        if resp.status_code == 200 and isinstance(data, dict) and data.get("ok"):
            if data.get("delivery_token") == token:
                oq.remember(own, data["question_id"], token)
            return (oq.format_ask_result(resp.status_code, data)
                    + f"\nWhen he taps {RELEASE_LABEL}, call release_abandoned_session again with "
                      f"target_session_id={target_id} question_id={data['question_id']} "
                      "from this same session.")
        return oq.format_ask_result(resp.status_code, data)
    state = await client.get(f"{oq.ECHO_URL}/api/operator-questions/{qid}", timeout=30.0)
    if state.status_code != 200:
        return f"❌ Echo has no question {qid} (HTTP {state.status_code})."
    q = state.json()
    if q.get("question_key") != question_key:
        return f"❌ Question {qid} is not the release question for session {target_id}."
    token = oq.delivery_token(_capability_for(own), own, q.get("tower_task_id"), question_key)
    resp = await client.post(
        f"{SERVER_URL}/api/sessions/{target_id}/release-abandoned",
        json={"question_id": qid, "delivery_token": token, "requested_by_session_id": own},
        headers={"X-ATS-Approval-Token": _capability_for(own)}, timeout=60.0)
    if resp.status_code == 200:
        done = resp.json()
        return (f"✅ Session {target_id} released as abandoned on the operator's ruling: status "
                f"{done.get('status')}, {done.get('lock_count', 0)} lock(s) held. "
                f"Summary: {done.get('summary')}")
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        detail = resp.text
    if isinstance(detail, dict):
        detail = f"{detail.get('error')}: {detail.get('message')}"
    return f"❌ Not released (HTTP {resp.status_code}): {str(detail)[:500]}"


def _remember_in_process(session_id: str, token: str, *, make_default: bool = True,
                         parent: str | None = None, agent: str | None = None) -> None:
    """Record a session this process opened; by default make it the default
    target. A registered subagent (make_default=False) is added BESIDE the
    default and never replaces it. A session a Claude Code subagent opened
    (`agent`, #3677) never becomes the default, not even when there is none.
    Bounded like the keyring: past the cap the oldest NON-open session is
    dropped; an open one never is (the map grows)."""
    from ai_team_sync.session_pointer import APPROVAL_TOKEN_MAX

    tokens, states, parents = _tokens(), _states(), _parents()
    agents = _agent_sessions()
    problems = _capability_problems()
    tokens.pop(session_id, None)
    states.pop(session_id, None)
    parents.pop(session_id, None)
    agents.pop(session_id, None)
    problems.pop(session_id, None)
    if token:
        tokens[session_id] = token
    if parent:
        parents[session_id] = parent
    if agent:
        agents[session_id] = agent
    if make_default or (not agent and not _default_session_id()):
        _set_default_session_id(session_id)
    while len(tokens) > APPROVAL_TOKEN_MAX:
        victim = next((sid for sid in tokens
                       if sid in states and sid != _default_session_id()), None)
        if victim is None:
            break  # every held session is open: grow, never drop one
        tokens.pop(victim, None)
        states.pop(victim, None)
        parents.pop(victim, None)
        agents.pop(victim, None)


def _record_capability_state(session_id: str, state: str) -> str | None:
    """Mark a session completed/revoked in memory AND in this client's keyring.
    Monotone (revoked stays revoked). Returns a warning when the keyring could
    not record it; the in-memory mark stands either way."""
    states, tokens = _states(), _tokens()
    if states.get(session_id) != "revoked":
        if session_id in tokens:
            states[session_id] = state
    from ai_team_sync import session_pointer as sp
    try:
        sp.mark_capability_state(session_id, state, cid=_client_id())
    except sp.CapabilityStoreError as exc:
        return f"capability keyring not updated ({exc})"
    return None


def _retire_in_process(session_id: str) -> str | None:
    """Mark a session this process completed. Its capability stays (see
    _IN_PROCESS_STATE). If it was the default, the most recently opened session
    still open becomes the default -- never a registered subagent, which only
    ever acts when named; with none the default is left as it was, exactly as
    before #3593. Returns the default afterwards."""
    states, tokens, parents = _states(), _tokens(), _parents()
    agents = _agent_sessions()
    if states.get(session_id) != "revoked":
        states[session_id] = "completed"
    if _default_session_id() == session_id:
        still_open = [sid for sid in tokens
                      if sid not in states and sid not in parents
                      and sid not in agents]
        if still_open:
            _set_default_session_id(still_open[-1])
    return _default_session_id()


def _capability_for(session_id: str | None) -> str:
    """The capability for EXACTLY `session_id`: this process's own first, then
    this client's private keyring. Never another row's, never the pointer's
    session's in place of the named one. '' when none is held; the reason is
    kept for _missing_capability."""
    if not session_id:
        return ""
    states, tokens, problems = _states(), _tokens(), _capability_problems()
    if states.get(session_id) == "revoked":
        problems[session_id] = "the server refused this session's capability"
        return ""
    token = tokens.get(session_id)
    if token:
        return token
    from ai_team_sync import session_pointer as sp
    try:
        # A request-bound caller may use only its in-memory context and its
        # caller-keyed keyring. The delegated-capability file belongs to the
        # whole MCP process; start_session is the one proof/adoption boundary
        # that may copy it into the bound caller's context.
        token = sp.load_approval_token(
            session_id,
            cid=_client_id(),
            allow_delegated=caller_ctx.bound_caller() is None,
        )
    except sp.CapabilityStoreError as exc:
        problems[session_id] = f"capability keyring refused: {exc}"
        return ""
    if not token:
        problems[session_id] = (
            "neither this caller context nor this client's keyring holds it")
    return token


def _holds_capability(session_id: str | None) -> bool:
    return bool(_capability_for(session_id))


def _missing_capability(what: str, session_id: str | None) -> str:
    why = _capability_problems().get(session_id or "", "")
    return (f"❌ Session capability missing for {what} ({session_id or 'no session'})"
            + (f": {why}" if why else "") + ". Another session's capability is never "
            "used in its place; restart your ATS session/MCP client if it should be held.")


def _note_capability_refusal(session_id: str, response) -> None:
    """A 403 that names the capability itself means this token no longer
    authorizes its row: record it as revoked so it is never presented again."""
    try:
        if response.status_code == 403 and "capability" in response.text.lower():
            _record_capability_state(session_id, "revoked")
    except Exception:  # noqa: BLE001 — bookkeeping only
        pass


def resolve_identity() -> tuple[str | None, str]:
    """(session id, provenance) for this process.

    Goes through load_session_id() so the established injection seam still
    works, then asks the pointer layer WHERE that id lives. An id that matches
    no pointer file we can see did not come from shared state, so it is
    'explicit' — a caller handed it to us directly.
    """
    # A Claude Code subagent acts as the session IT started (#3677), never as
    # its parent's default by omission. Main thread and unknown callers keep
    # the process default below, exactly as before.
    own = _caller_agent_session()
    if own:
        return own, ("in_process" if own in _tokens() else "keyring")

    current = _default_session_id()
    if current:
        return current, "in_process"

    bound = caller_ctx.bound_caller()
    if bound is not None:
        try:
            from ai_team_sync import session_pointer as sp
            # Never inherit process $ATS_SESSION_ID here. A delegated caller
            # proves and adopts that row through start_session, which installs
            # the capability into THIS caller context. The env id alone is a
            # public selector shared by every client in this process.
            found = sp.read_session_pointer(bound.client_id)
        except Exception:
            found = None
        return (found, "per_session") if found else (None, "none")

    sid = load_session_id()
    if not sid:
        return None, "none"
    try:
        from ai_team_sync import session_pointer as sp
        found, source = sp.resolve_pointer_source()
    except Exception:
        return sid, "explicit"
    return sid, (source if found == sid else "explicit")


def mutation_refusal(session_id: str | None, source: str,
                     row: dict | None, my_label: str) -> str | None:
    """Why this mutation must NOT proceed, or None to allow it.

    Pure, so the rule is testable without a server. Fails CLOSED: anything it
    cannot prove is refused rather than attempted against a row that may belong
    to somebody else.
    """
    if not session_id:
        return ("No active session for this process. Start one (start_session) "
                "or set ATS_SESSION_ID; refusing to guess which session to mutate.")

    if source == "global":
        return ("Refusing to mutate: this session id came from the SHARED "
                f"pointer file, which names whichever session wrote it last "
                f"({session_id}), not necessarily yours. Start a session in "
                "this process, or set ATS_SESSION_ID explicitly.")

    if source in ("in_process", "explicit", "keyring"):
        # in_process: this process started it, nothing else can have written it.
        # explicit: it came from the caller, not from a file another agent shares.
        # keyring: the caller NAMED it and this client's private keyring holds
        # its capability (#3593) -- possession, not a pointer.
        return None

    # env / per_session: the id is process-local, but a process can be handed
    # (or inherit) an id naming another worker's row. Binding is by exact id;
    # this check only rejects a row that is plainly not ours.
    if row is None:
        return (f"Refusing to mutate: session {session_id} was not found on "
                "the server, so ownership cannot be established.")
    agent = str(row.get("agent") or "")
    if agent and my_label and agent != my_label:
        return (f"Refusing to mutate: session {session_id} belongs to "
                f"{agent}, not to {my_label}.")
    return None


def save_session_id(session_id: str):
    """Save the caller's default session selector.

    Request-bound callers write only their per-client pointer. Legacy direct
    callers retain the historical global-file compatibility path.
    """
    bound = caller_ctx.bound_caller()
    if bound is None:
        _session_file().write_text(session_id)
    try:
        from ai_team_sync import session_pointer as sp
        sp.save_pointer(session_id, cid=(bound.client_id if bound else None),
                        write_global=bound is None)
    except Exception:
        pass  # back-compat: global file alone still works for a single session


def load_session_id() -> str | None:
    """Load THIS session's active ID. Prefers the per-session pointer (Gap 3) and
    falls back to the legacy global file."""
    try:
        from ai_team_sync import session_pointer as sp
        bound = caller_ctx.bound_caller()
        sid = sp.resolve_pointer(cid=(bound.client_id if bound else None),
                                 allow_global=bound is None)
        if sid:
            return sid
    except Exception:
        pass
    if caller_ctx.bound_caller() is not None:
        return None
    f = _session_file()
    if f.exists():
        content = f.read_text().strip()
        return content if content else None
    return None


def clear_session_id():
    """Clear saved session ID."""
    bound = caller_ctx.bound_caller()
    if bound is not None:
        from ai_team_sync import session_pointer as sp
        sp.clear_pointer(cid=bound.client_id)
        return
    f = _session_file()
    if f.exists():
        f.unlink()


def format_conflict_guidance(conflicts: list[dict]) -> str:
    """Format conflict resolution guidance."""
    msg = "💡 **Resolution Options:**\n\n"

    has_exclusive = any(c.get("lock_mode") == "exclusive" for c in conflicts)

    if has_exclusive:
        msg += "**Option 1:** Request override permission\n"
        msg += "   Use: request_override tool with justification\n"
        msg += "   The exclusive lock owner must approve this request.\n\n"

        msg += "**Option 2:** Coordinate with lock owner\n"
        msg += "   Use: team_status to see who's working\n"
        msg += "   Contact them to discuss coordination\n\n"

        msg += "**Option 3:** Work on different scope\n"
        msg += "   Adjust your scope patterns to avoid overlap\n\n"
    else:
        msg += "**Advisory locks detected** - you can proceed but should coordinate:\n"
        msg += "   1. Check team_status to see who's working\n"
        msg += "   2. Log your decisions with log_decision\n"
        msg += "   3. Communicate with team members\n\n"

    return msg


# Which of THIS process's own sessions acts (#3593). One MCP process can hold
# several (two repositories, two tickets, parallel subagents of one Claude
# session); without it the most recently started one acts.
_OWN_SESSION_SCHEMA = {
    "type": "string",
    "description": (
        "Optional: the exact session to act as. Must be a session THIS caller context "
        "started (start_session returned it), or one whose capability this caller's "
        "private keyring holds; any other id is refused and no other session's "
        "capability is used in its place. Omit to act as this process's default "
        "session (the most recently started one that is not a registered subagent)."),
}

# Work admission (#3591): what kind of work a claim is. Optional; with a
# ticket_id the claim is "continue" by default.
# Descriptive, never constraining: a client that validates tool input against
# enums/required fields would refuse a malformed classification in every mode.
# ATS parses it per mode -- recorded in shadow, refused only in enforce.
_ADMISSION_SCHEMA = {
    "description": (
        "What this work is, stated at the claim. kind: continue (your ticket_id) | new "
        "(genuinely new; reason) | related (builds on related_to tickets) | duplicate "
        "(it IS duplicate_of: ATS redirects you there) | exception (operator-authorized; "
        "reason names the authorization). dispositions: one per candidate the brief "
        "surfaced -- ref '#3536' or 'branch:<name>', disposition continuation | duplicate | "
        "related | separate | superseded, and the evidence. Dispositions are claims: ATS "
        "records any that contradict what it observed. Similarity never blocks; only a "
        "declared duplicate, a ticketless governed claim with no kind, or a malformed "
        "classification can be refused, and only where the operator enabled enforcement. "
        "Fields: kind, reason, related_to (ticket ids), duplicate_of (ticket id), "
        "dispositions (list of {ref, disposition, evidence})."),
}


def format_admission(admission: dict | None) -> str:
    """One readable line (plus any would-refuse reasons) for a claim's verdict."""
    if not admission:
        return ""
    surfaced = admission.get("surfaced") or {}
    line = (f"Admission ({admission.get('mode')}): {admission.get('classification')}; "
            f"surfaced {len(surfaced.get('branches') or [])} unfinished branch(es), "
            f"{len(surfaced.get('overlaps') or [])} overlap candidate(s)")
    for name in ("branches", "overlaps"):
        status = surfaced.get(f"{name}_status")
        if status and status != "ok":
            line += f"; {name} {status}"
    line += "\n"
    review = admission.get("review") or {}
    if review.get("undispositioned"):
        line += "Not yet dispositioned: " + ", ".join(review["undispositioned"][:8]) + "\n"
    for c in review.get("contested") or []:
        line += f"⚠️ Contested: {c['ref']} claimed {c['claimed']}, but {c['observed']}\n"
    if review.get("unverifiable"):
        line += "Dispositioned but not observed by ATS: " + ", ".join(review["unverifiable"]) + "\n"
    if admission.get("invalid"):
        line += (f"⚠️ Malformed classification, recorded (enforcement would refuse it): "
                 f"{admission['invalid']}\n")
    if admission.get("hard_conflicts") and not admission.get("refused"):
        line += ("⚠️ Would be REFUSED under enforcement: "
                 + "; ".join(c.get("message", "") for c in admission.get("hard_conflicts") or [])
                 + "\n")
    return line


@mcp_server.list_tools()
async def list_tools() -> list[Tool]:
    """List available MCP tools."""
    return [
        Tool(
            name="send_message",
            description="Send a durable message to one active session (delivered to exactly that session, whatever its ticket role), or to your ticket's general mailbox (its live owner, or the next owner). Receipt needs acknowledgement.",
            inputSchema={"type": "object", "properties": {
                "recipient_session_id": {"type": "string"},
                "ticket_id": {"type": "integer", "minimum": 1},
                "body": {"type": "string", "minLength": 1, "maxLength": 4000},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["body"]},
        ),
        Tool(
            name="ask_operator",
            description=(
                "Ask the operator ONE decision you genuinely need, as one Telegram message with "
                "one button per option (#3774). His tap is recorded on the ticket as a current "
                "operator ruling (task_brief shows it) and comes back into THIS session's next "
                "turn. Refused if he already ruled on this question_key for this ticket, or it is "
                "already waiting. Blocks >= 10 moments: sent now; otherwise sent with his morning "
                "digest. Write it the way he reads: project and scene title, who and what act, the "
                "question in plain words, what each answer does; no shot numbers or ids in the "
                "text. info_only=true sends a no-button notice and records nothing."),
            inputSchema={"type": "object", "properties": {
                "tower_task_id": {"type": "integer", "minimum": 1},
                "question_key": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{1,79}$",
                                 "description": "Stable slug for this question on this ticket; a ruling on it blocks re-asking."},
                "question": {"type": "string", "minLength": 1, "maxLength": 700},
                "options": {"type": "array", "maxItems": 4, "items": {"type": "object", "properties": {
                    "label": {"type": "string", "maxLength": 40},
                    "ruling": {"type": "string", "maxLength": 400,
                               "description": "What choosing this means, recorded with the ruling."}},
                    "required": ["label"]}},
                "context": {"type": "object", "description": "project, scene, who, act (text or list), detail (text or list)"},
                "evidence": {"type": "array", "maxItems": 4, "items": {"type": "object", "properties": {
                    "path": {"type": "string", "description": "absolute path readable by Echo"},
                    "caption": {"type": "string"},
                    "media_type": {"type": "string", "enum": ["photo", "document"]}},
                    "required": ["path"]}},
                "moments_blocked": {"type": "integer", "minimum": 0},
                "info_only": {"type": "boolean"},
                "test": {"type": "boolean", "description": "Label it test and send it now."},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["tower_task_id", "question_key", "question"]},
        ),
        Tool(
            name="release_abandoned_session",
            description=(
                "Release an ABANDONED session (process gone, capability held by nobody) on the "
                "operator's own Telegram ruling (#3844). Step 1, without question_id: asks him "
                "'Release' / 'Keep' with the session's live facts. Step 2, after he taps Release: "
                "call again with question_id and ATS completes it, permanently: its locks and "
                "ticket ownership are freed, the release is recorded on it with his decision id. "
                "Refused if he answered anything else, or the session shows activity in the "
                "last 20 minutes. Paused sessions silent 30+ days are released automatically by "
                "the reaper; this is for the cases before that. Step 2 must come from the same "
                "session that asked."),
            inputSchema={"type": "object", "properties": {
                "target_session_id": {"type": "string", "pattern": "^[0-9a-f-]{36}$",
                                      "description": "The abandoned session to release."},
                "question_id": {"type": "string",
                                "description": "Step 2: the question id step 1 returned."},
                "reason": {"type": "string", "maxLength": 300,
                           "description": "Step 1: why you believe it is abandoned (shown to the operator)."},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["target_session_id"]},
        ),
        Tool(
            name="message_inbox",
            description="Read messages addressed to your current ATS session; messages remain pending until you acknowledge them.",
            inputSchema={"type": "object", "properties": {"session_id": _OWN_SESSION_SCHEMA}},
        ),
        Tool(
            name="acknowledge_message",
            description="Confirm that you received one message addressed to your current ATS session.",
            inputSchema={"type": "object", "properties": {
                "message_id": {"type": "string"},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["message_id"]},
        ),
        Tool(
            name="message_status",
            description="Check whether the recipient has acknowledged a message sent by your current ATS session.",
            inputSchema={"type": "object", "properties": {
                "message_id": {"type": "string"},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["message_id"]},
        ),
        Tool(
            name="readdress_message",
            description="As the original sender, move an unread direct message from an ended session to one active session. Preserves its ID and delivery history. A sender that has since completed keeps this authority; name it with session_id when it is no longer this process's default session.",
            inputSchema={"type": "object", "properties": {
                "message_id": {"type": "string"},
                "recipient_session_id": {"type": "string"},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["message_id", "recipient_session_id"]},
        ),
        # Original 8 tools
        Tool(
            name="start_session",
            description="Start a new working session with scope locks. Announces your work to the team and creates locks to prevent conflicts.",
            inputSchema={
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "File patterns to lock (e.g., ['src/**', 'backend/auth/**'])",
                    },
                    "description": {
                        "type": "string",
                        "description": "What you're working on",
                    },
                    "exclusive": {
                        "type": "boolean",
                        "description": "If true, blocks all overlapping work (use for critical changes)",
                        "default": False,
                    },
                    "parent_session_id": {
                        "type": "string",
                        "description": (
                            "Register this session as a SUBAGENT of that parent: pass "
                            "the parent's session id, which a parent hands to the "
                            "subagent it spawns. The subagent gets its own session and "
                            "capability; the parent keeps its capability, stays this "
                            "process's default and keeps the pointer, so the subagent "
                            "names session_id=<its own id> on later calls. The parent "
                            "must be an open session this process or client holds. "
                            "Locks are never transferred between them."),
                    },
                    "repo_root": {
                        "type": "string",
                        "description": "Absolute git root your scope patterns are relative to "
                                       "(e.g., '/srv/my-repo'). PASS THIS when working a "
                                       "specific repo: it anchors your locks so identical "
                                       "patterns in OTHER repos don't false-block anyone. "
                                       "Omit only for cross-repo/unscoped work (legacy "
                                       "match-everywhere).",
                    },
                    "ticket_id": {"type": "integer", "minimum": 1,
                                  "description": "Optional Tower ticket for handoff lineage; grants no task authority."},
                    "ticket_role": {"type": "string",
                                    "enum": ["owner", "contributor", "reviewer"],
                                    "description": (
                                        "Role on ticket_id. owner: the one accountable session; "
                                        "receives the ticket's general mailbox (refused, naming "
                                        "the current owner, if the ticket already has a live "
                                        "owner). contributor: works under an explicit scope "
                                        "(required); never receives ticket mail. reviewer: "
                                        "claims nothing. Omitted: owner if the ticket has no "
                                        "live owner; otherwise contributor when scope names "
                                        "files, reviewer when it does not.")},
                    "admission": _ADMISSION_SCHEMA,
                },
                "required": ["scope", "description"],
            },
        ),
        Tool(
            name="check_locks",
            description="Check if files are locked by other team members before editing. Returns lock status and who owns locks.",
            inputSchema={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "File paths to check (e.g., ['src/main.py', 'backend/auth.py'])",
                    },
                    "repo_root": {
                        "type": "string",
                        "description": "Absolute git root that RELATIVE paths belong to, so locks "
                                       "anchored to another repo do not match them. Absolute paths "
                                       "carry their own location. Omit = relative paths match every "
                                       "repo's locks (legacy). See docs/lock-readers.md.",
                    },
                },
                "required": ["paths"],
            },
        ),
        Tool(
            name="lock_ownership",
            description="Final integration ownership/conflict check: for each path, every live "
                        "session whose lock covers it (with mode), and whether a session other "
                        "than yours holds it. Worktrees count as their main checkout. Read-only.",
            inputSchema={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Repo-relative (or absolute) file paths to report on.",
                    },
                    "repo_root": {
                        "type": "string",
                        "description": "Absolute git root the paths belong to.",
                    },
                },
                "required": ["paths", "repo_root"],
            },
        ),
        Tool(
            name="whos_editing",
            description="Before editing, check who else is ACTIVELY editing these files right now (live presence + their intent). Use to self-coordinate: if someone is already in a file, pick another, wait, or coordinate. Distinct from check_locks (declared scope locks) — this is real-time 'who has hands on it now'.",
            inputSchema={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "File paths you're about to edit (e.g., ['src/auth/jwt.py'])",
                    },
                    "repo_root": {
                        "type": "string",
                        "description": "Absolute git root that RELATIVE paths belong to, so locks "
                                       "anchored to another repo do not match them. Absolute paths "
                                       "carry their own location. Omit = relative paths match every "
                                       "repo's locks (legacy). See docs/lock-readers.md.",
                    },
                },
                "required": ["paths"],
            },
        ),
        Tool(
            name="request_override",
            description="Request permission to work on files locked by another session. An exclusive lock requires its owner's approval.",
            inputSchema={
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "The lock pattern blocking you (e.g., 'backend/**')",
                    },
                    "justification": {
                        "type": "string",
                        "description": "Why you need access. Use keywords: urgent, security, hotfix, critical for faster approval.",
                    },
                },
                "required": ["pattern", "justification"],
            },
        ),
        Tool(
            name="check_pending_requests",
            description="Check if anyone is requesting permission to override your locks. Call this periodically to respond to requests.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="respond_to_request",
            description="Approve or deny an override request from another team member.",
            inputSchema={
                "type": "object",
                "properties": {
                    "request_id": {
                        "type": "string",
                        "description": "The override request ID to respond to",
                    },
                    "approved": {
                        "type": "boolean",
                        "description": "True to approve, False to deny",
                    },
                    "message": {
                        "type": "string",
                        "description": "Message to send with your response",
                    },
                },
                "required": ["request_id", "approved", "message"],
            },
        ),
        Tool(
            name="record_restart",
            description=(
                "Record that you restarted a SHARED service (a build server, a model "
                "runner, an API other agents depend on). Call this right after "
                "`systemctl restart`. A restart drops queued prompts, kills in-flight "
                "renders and deploys whatever is on disk, and it is invisible to every "
                "other session unless it is recorded here — team_status shows only a "
                "decision COUNT, never the content. Capture before/after numbers when "
                "you have them so 'did it help' is answerable later. GOVERNED units "
                "(restart_gate in operator.toml) are restarted with `ats safe-restart "
                "<unit> --reason ...`, which gates, drains and records on its own (#3580)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "unit": {
                        "type": "string",
                        "description": "systemd unit, e.g. 'my-api' ('.service' and case are normalized)",
                    },
                    "reason": {
                        "type": "string",
                        "description": "WHY it was bounced, and who authorized it",
                    },
                    "outcome": {
                        "type": "string",
                        "enum": ["completed", "failed", "in_progress"],
                        "description": "'completed' by default; 'failed' if it did not come back",
                        "default": "completed",
                    },
                    "old_pid": {"type": "integer", "description": "PID before the restart"},
                    "new_pid": {"type": "integer", "description": "PID after the restart"},
                    "before": {
                        "type": "object",
                        "description": "Measurements taken BEFORE (e.g. {'queue_depth': 0, 'ram_avail_gb': 22.7})",
                    },
                    "after": {
                        "type": "object",
                        "description": "Measurements taken AFTER, if already known",
                    },
                },
                "required": ["unit", "reason"],
            },
        ),
        Tool(
            name="recent_restarts",
            description=(
                "When was a shared service last bounced, by whom, and did it help? "
                "Check this BEFORE debugging a vanished prompt, a dead render or "
                "surprising code behaviour — a peer session may have just restarted "
                "the thing you are standing on."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "unit": {
                        "type": "string",
                        "description": "Optional: limit to one unit, e.g. 'my-api'",
                    },
                    "limit": {"type": "integer", "description": "Max rows (default 20)"},
                },
            },
        ),
        Tool(
            name="recent_file_activities",
            description=(
                "Observed file reads and edits reported by instrumented clients, "
                "with worker and full ATS session identity. Uninstrumented commands "
                "and agents are not represented."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Optional ATS session filter"},
                    "limit": {"type": "integer", "description": "Max rows (default 50)"},
                },
            },
        ),
        Tool(
            name="delegate",
            description=(
                "Hand a BOUNDED subproblem to another worker through ATS. You keep "
                "ownership of the parent task the whole time — this creates a child "
                "record, never a handoff, and you must reconcile what comes back "
                "before accepting it. mode is enforced, not advisory: READ_ONLY and "
                "VERIFY children cannot write files, commit, restart services, submit "
                "GPU work, or delegate onward. Requires acceptance criteria: without "
                "them you cannot judge the result and 'it worked' becomes the test."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "objective": {"type": "string", "description": "The ONE question or change."},
                    "acceptance": {"type": "string",
                                   "description": "What a satisfactory answer must contain."},
                    "mode": {"type": "string", "enum": ["READ_ONLY", "IMPLEMENT", "VERIFY"],
                             "description": "Authority envelope for the child. Start READ_ONLY."},
                    "task": {"type": "string", "description": "Parent task id, e.g. '2654'."},
                    "repo": {"type": "string", "description": "Absolute repo root."},
                    "scope": {"type": "array", "items": {"type": "string"},
                              "description": "Globs the child may edit. IMPLEMENT only."},
                    "worker": {"type": "string", "description": "Delegated worker (default claude-code)."},
                    "lease_minutes": {"type": "integer", "description": "Cap on the child's run."},
                },
                "required": ["objective", "acceptance"],
            },
        ),
        Tool(
            name="reconcile_delegation",
            description=(
                "Close the loop on a child delegation you own: ACCEPT it only after "
                "you have independently checked its claims against the acceptance "
                "criteria, or REJECT it. You cannot complete your own session while a "
                "child is unreconciled — you still own the task. Accepting is your "
                "judgement, not the child's report of success."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "delegation_id": {"type": "string"},
                    "state": {"type": "string", "enum": ["closed", "rejected"],
                              "description": "'closed' = accepted, 'rejected' = not satisfied."},
                    "verdict": {"type": "string",
                                "description": "What YOU verified, and how. Not a restatement of the child's claim."},
                    "session_id": {**_OWN_SESSION_SCHEMA, "description": (
                        "Optional: the parent session reconciling. Omitted, the "
                        "delegation's own parent acts when this process holds its "
                        "capability, else this process's default session.")},
                },
                "required": ["delegation_id", "state", "verdict"],
            },
        ),
        Tool(
            name="preflight",
            description=(
                "Before you spend real work — a render, a GPU canary, a migration, "
                "a bounded edit — ask whether this exact action has already been "
                "tried and what happened. Returns a disposition (CLEAR / CAUTION / "
                "STRONG_WARNING / INSUFFICIENT_EVIDENCE) with every citation behind "
                "it: failed approaches, operator rulings, prior sessions, failure "
                "clusters, and whether anything material changed since. ADVISORY: it "
                "changes nothing and does not block you. A STRONG_WARNING means "
                "somebody already bought that answer; read the citations before "
                "buying it again."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "objective": {"type": "string",
                                  "description": "The action you are about to take."},
                    "operation_type": {"type": "string",
                                       "enum": ["investigate", "edit", "test", "render",
                                                "gpu_canary", "service_restart",
                                                "migration", "other"]},
                    "repo_root": {"type": "string"},
                    "scope": {"type": "array", "items": {"type": "string"},
                              "description": "Path globs the action would touch."},
                    "task_id": {"type": "integer", "description": "Tower task id, if any."},
                    "entities": {"type": "object",
                                 "description": ("Structured specifics where known: "
                                                 "scene, shot, cast, method, lane, "
                                                 "model, subsystem, error_signature.")},
                },
                "required": ["objective"],
            },
        ),
        Tool(
            name="task_brief",
            description=(
                "The context packet for a piece of work: live blockers, prior ATS "
                "decisions, prior work in this scope, and recall from a memory service "
                "if one is configured, each "
                "line carrying its provenance (OBSERVATION / INFERRED / VERIFIED / "
                "OPERATOR_DECISION) and a citation you can check. Ask BEFORE "
                "investigating or spending a canary — it is how you find out a lane "
                "is already known to fail. start_session returns one automatically."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "objective": {"type": "string",
                                  "description": "What you are about to do, in a sentence."},
                    "repo_root": {"type": "string",
                                  "description": "Absolute git root, to scope decisions to this repo."},
                    "scope": {"type": "array", "items": {"type": "string"},
                              "description": "Path globs you expect to touch."},
                    "recall": {"type": "boolean",
                               "description": "Consult the configured memory service (default true)."},
                    "task_id": {"type": "integer", "minimum": 1,
                                "description": "Tower task id for exact rulings and ticket decisions."},
                    "resolve_task": {"type": "boolean",
                                     "description": ("Set false for broad governed "
                                                     "project/repository status; ATS will "
                                                     "not guess one ticket.")},
                },
                "required": ["objective"],
            },
        ),
        Tool(
            name="delegation_status",
            description=(
                "Read-only lifecycle view of one delegation: full delegation, parent "
                "and child session ids, mode, state, the child's EFFECTIVE authority, "
                "timestamps, and each session's status and lock count. Enough to "
                "verify a delegation without reading the database."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "delegation_id": {"type": "string", "description": "Full delegation id."},
                },
                "required": ["delegation_id"],
            },
        ),
        Tool(
            name="ats_version",
            description=(
                "Build identity of the ATS surfaces you are talking to: the commit "
                "this MCP process is running, the commit the REST service is running, "
                "and whether they MATCH. Call this before a contract test. An MCP "
                "server is spawned once per client session and keeps its tool catalog "
                "for that whole session, so a deploy made after your session started "
                "is invisible to you — which reads as 'the feature does not exist' "
                "rather than 'your process is old'."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="my_authority",
            description=(
                "What THIS worker may do: its capabilities, its edit/commit/close "
                "authority, and its concurrency cap. Ask before claiming scope or "
                "offering to close work — authority is declared server-side and is "
                "the same answer for every client. Pass `worker` to look up another "
                "worker instead (e.g. to decide who to hand a job to)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "worker": {
                        "type": "string",
                        "description": ("Worker NAME to look up (base authority only). "
                                        "Omit for yourself."),
                    },
                    "session_id": {
                        "type": "string",
                        "description": ("Full session id. Answers with EFFECTIVE authority, "
                                        "i.e. base narrowed by any delegation mode."),
                    },
                },
            },
        ),
        Tool(
            name="team_status",
            description="See what team members are currently working on. Shows active sessions and their scope.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="complete_session",
            description=(
                "Complete a session and release its locks. PASS session_id: it is "
                "authoritative for the call, is verified against this process's own "
                "pointer rather than silently replaced by it, and is echoed back with "
                "the prior and resulting status so you can see exactly which row "
                "changed. Omitting it is the legacy path — the session is resolved "
                "through the guarded pointer, which still refuses a shared/ambiguous "
                "one. You may only complete a session you own; a parent does not close "
                "its child's record and a child does not close its parent's."),
            inputSchema={
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Summary of what you accomplished",
                    },
                    "session_id": {
                        "type": "string",
                        "description": (
                            "The exact session to complete. Authoritative for this "
                            "call. If this process's own pointer names a DIFFERENT "
                            "live session, the call is refused rather than guessing. "
                            "Omit only for the legacy pointer-resolved path."),
                    },
                    "handoff": {
                        "type": "object",
                        "description": "Structured verdict for this session's ticket: delivered to the ticket's live owner, or the next owner.",
                        "properties": {
                            "verdict": {"type": "string"},
                            "blockers": {"type": "array", "items": {"type": "string"}},
                            "next_steps": {"type": "array", "items": {"type": "string"}},
                            "artifacts": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["verdict"],
                    },
                },
                "required": ["summary"],
            },
        ),
        Tool(
            name="log_decision",
            description="Log a design decision made during your session. Helps team understand why choices were made.",
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Decision title (e.g., 'Use JWT for auth')",
                    },
                    "chosen": {
                        "type": "string",
                        "description": "What was chosen",
                    },
                    "rejected": {
                        "type": "string",
                        "description": "What was rejected (optional)",
                    },
                    "reasoning": {
                        "type": "string",
                        "description": "Why this decision was made",
                    },
                    "recipient_session_id": {
                        "type": "string",
                        "description": "Optional exact peer session to notify and require acknowledgement from.",
                    },
                    "ticket_id": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Optional Tower ticket this decision is about, bound on the row "
                            "so a ticket-scoped query finds it without title search "
                            "(#2910). Omitted: your session's ticket, if it has one. "
                            "Naming a ticket other than your session's is refused."),
                    },
                    "session_id": _OWN_SESSION_SCHEMA,
                },
                "required": ["title", "chosen", "reasoning"],
            },
        ),

        # NEW: Phase 1 tools (Critical)
        Tool(
            name="pause_session",
            description="Pause your current session while keeping locks. Use when switching tasks temporarily.",
            inputSchema={
                "type": "object",
                "properties": {"session_id": _OWN_SESSION_SCHEMA},
            },
        ),
        Tool(
            name="resume_session",
            description="Resume a paused session. Reactivates your locks and session.",
            inputSchema={
                "type": "object",
                "properties": {"session_id": _OWN_SESSION_SCHEMA},
            },
        ),
        Tool(
            name="get_session_details",
            description="Get detailed information about your current session including locks, decisions, and commits.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="check_my_override_requests",
            description="Check status of override requests you've made (sent TO others).",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),

        # NEW: Phase 2 tools (High value)
        Tool(
            name="check_git_changes",
            description="Check uncommitted files in your session scope. Helps verify what will be committed.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="list_all_locks",
            description="List all active locks across the team. Shows overall coordination landscape.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),

        # NEW: Phase 3 tools (Nice to have)
        Tool(
            name="get_decision_history",
            description="Read cross-agent decisions on your ticket or repo by default; override with team_wide, ticket, repo, or session filters.",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_only": {"type": "boolean", "default": False},
                    "team_wide": {"type": "boolean", "default": False},
                    "repo_root": {"type": "string",
                                  "description": "Limit team decisions to this repo."},
                    "ticket_id": {"type": "integer", "minimum": 1},
                    "since": {"type": "string", "format": "date-time",
                              "description": "Only decisions at or after this ISO timestamp."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200,
                              "default": 30},
                },
            },
        ),
        Tool(
            name="ticket_lifecycle",
            description=(
                "Read-only. A ticket's coordination lifecycle (#3841): assignment proposed, "
                "message submitted/surfaced/acknowledged, assignment accepted, implementation "
                "started/completed, independent review, release authorized, deployed, verified "
                "live, operational acceptance. Each state shows its own evidence (time, who, "
                "responsible session, revisions, source) or 'not recorded'; nothing is inferred."),
            inputSchema={"type": "object", "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "work_item": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{0,79}$",
                              "description": "One work item (e.g. slice-b); omit for all."}},
                "required": ["ticket_id"]},
        ),
        Tool(
            name="record_lifecycle",
            description=(
                "Record ONE lifecycle state for a ticket's work item, as the responsible session "
                "(#3841). States: assignment_proposed (name the responsible), assignment_accepted, "
                "implementation_started, implementation_completed (both: your own session on the "
                "ticket, with revisions), release_authorized and operational_acceptance (cite the "
                "operator ruling id Echo holds on the ticket), deployed (revisions + record_restart "
                "ids), verified_live (revisions). Evidence is required: what proves it. Messages "
                "and reviews are read from ATS's own records and are never recorded here. Never "
                "record a state from session activity, acknowledgements, locks or tests alone."),
            inputSchema={"type": "object", "properties": {
                "ticket_id": {"type": "integer", "minimum": 1},
                "state": {"type": "string", "enum": [
                    "assignment_proposed", "assignment_accepted", "implementation_started",
                    "implementation_completed", "release_authorized", "deployed",
                    "verified_live", "operational_acceptance"]},
                "work_item": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{0,79}$"},
                "evidence": {"type": "string", "minLength": 1, "maxLength": 2000},
                "revisions": {"type": "array", "maxItems": 10, "items": {"type": "object", "properties": {
                    "repo": {"type": "string"}, "commit": {"type": "string", "pattern": "^[0-9a-f]{7,40}$"}},
                    "required": ["repo", "commit"]}},
                "responsible_session_id": {"type": "string"},
                "responsible": {"type": "string", "maxLength": 200},
                "operator_ruling_id": {"type": "string"},
                "restart_ids": {"type": "array", "maxItems": 10, "items": {"type": "string"}},
                "message_id": {"type": "string"},
                "delegation_id": {"type": "string"},
                "session_id": _OWN_SESSION_SCHEMA,
            }, "required": ["ticket_id", "state", "work_item", "evidence"]},
        ),
        Tool(
            name="pre_commit_check",
            description="Check if staged files have lock conflicts before committing.",
            inputSchema={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Paths to check (usually staged files)",
                    },
                    "repo_root": {
                        "type": "string",
                        "description": "Absolute git root of the repo being committed; places "
                                       "RELATIVE paths in it, so locks anchored to another repo do "
                                       "not match them. Absolute paths carry their own location. "
                                       "Omit = relative paths match every repo's locks (legacy).",
                    },
                },
                "required": ["paths"],
            },
        ),

        # NEW: Phase 4 tools (Polish)
        Tool(
            name="delete_lock",
            description="Remove a specific lock without completing the session. Use carefully.",
            inputSchema={
                "type": "object",
                "properties": {
                    "lock_id": {
                        "type": "string",
                        "description": "The lock ID to delete",
                    },
                    "session_id": {**_OWN_SESSION_SCHEMA, "description": (
                        "Optional: the session releasing its own lock. Omitted, the "
                        "lock's owner acts when this process holds that owner's "
                        "capability, else this process's default session.")},
                },
                "required": ["lock_id"],
            },
        ),
        Tool(
            name="extend_scope",
            description=(
                "Add file-glob patterns to your CURRENT session's scope mid-session, "
                "without starting a new session. Updates the board scope and creates "
                "enforceable locks for the new patterns. Use when your work grows into "
                "files outside the scope you declared at start_session."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Path globs to add (e.g. ['ai-team-sync/src/**']). Globs, not prose.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["advisory", "exclusive"],
                        "description": "Lock mode for the new patterns (default advisory).",
                    },
                    "admission": _ADMISSION_SCHEMA,
                    "session_id": _OWN_SESSION_SCHEMA,
                },
                "required": ["patterns"],
            },
        ),
        Tool(
            name="transfer_locks",
            description=(
                "Hand live locks from one of YOUR sessions to another ACTIVE session "
                "with no unprotected interval: the lock rows are re-pointed in one "
                "transaction, so the paths are held by the giver or the receiver at "
                "every moment, never by neither. Use this instead of completing a "
                "session (or deleting its lock) and re-taking the lock from the other "
                "session. Both sessions must be anchored to the same repository; the "
                "giver stays open and keeps its other locks. patterns omitted = every "
                "transferable lock the giver holds."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "to_session_id": {
                        "type": "string",
                        "description": "The ACTIVE session that receives the locks.",
                    },
                    "patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": ("Lock patterns to move, as the giver holds them. "
                                        "Omit to move every transferable lock."),
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why (recorded on each transferred lock).",
                    },
                    "session_id": _OWN_SESSION_SCHEMA,
                },
                "required": ["to_session_id"],
            },
        ),
        Tool(
            name="get_override_request_details",
            description="Get detailed information about a specific override request.",
            inputSchema={
                "type": "object",
                "properties": {
                    "request_id": {
                        "type": "string",
                        "description": "The override request ID",
                    },
                },
                "required": ["request_id"],
            },
        ),
    ]


# Tools that already surface the override inbox themselves — appending the
# piggyback nudge to these would just duplicate their own output.
_OVERRIDE_NUDGE_SKIP = {"check_pending_requests", "respond_to_request",
                        "get_override_request_details"}


def format_message_nudge(messages: list) -> str | None:
    """Pending messages are repeated until the recipient explicitly acknowledges."""
    if not messages:
        return None
    from ai_team_sync.external_reviewer import inbox_body
    lines = [f"📨 {len(messages)} ATS message(s) awaiting YOUR acknowledgement:"]
    for row in messages[:5]:
        lines.append(f"  • {row['id']} from {row['sender_agent']} "
                     f"(session {row['sender_session_id']}): {inbox_body(row, 500)}")
    lines.append("Use acknowledge_message after reading. Until then the sender sees it as unconfirmed.")
    return "\n".join(lines)


async def _incoming_message_nudge(client: httpx.AsyncClient,
                                  session_id: str | None) -> str | None:
    if not session_id:
        return None
    token = _capability_for(session_id)
    if not token:
        return None
    try:
        response = await client.get(
            f"{SERVER_URL}/api/sessions/{session_id}/messages",
            params={"exclude_surfaced_within_seconds": 30},
            headers={"X-ATS-Approval-Token": token}, timeout=2.0)
        response.raise_for_status()
        rows = response.json()
    except Exception:
        return None
    rows = rows if isinstance(rows, list) else []
    note = format_message_nudge(rows)
    if note:
        surface_id = f"mcp-{secrets.token_hex(16)}"
        for row in rows:
            try:
                await client.post(
                    f"{SERVER_URL}/api/messages/{row['id']}/surface",
                    json={"recipient_session_id": session_id,
                          "channel": "mcp_response", "surface_id": surface_id},
                    headers={"X-ATS-Approval-Token": token}, timeout=2.0)
            except Exception:
                pass
    return note


def format_override_nudge(requests: list, session_id: str) -> str | None:
    """One-line-per-request nudge when OTHER sessions are waiting on YOUR lock.

    Pure (unit-testable). Owner-side pending requests only; full ids so the
    holder can paste straight into respond_to_request. Returns None when quiet.
    """
    incoming = [
        r for r in (requests or [])
        if r.get("owner_session_id") == session_id
        and str(r.get("status", "")).lower() == "pending"
    ]
    if not incoming:
        return None
    lines = [f"⚠️ {len(incoming)} pending override request(s) awaiting YOUR response:"]
    for r in incoming:
        who = (f"{r.get('requester_agent') or 'unknown agent'} "
               f"(session {r.get('requester_session_id') or '?'}, "
               f"operator {r.get('requester_developer') or 'unknown'})")
        lines.append(
            f"  • {r.get('id')} — {who} wants '{r.get('conflicting_pattern', '?')}'"
        )
    lines.append("Respond with respond_to_request (approve/deny) — requests expire "
                 "after 15 minutes and the requester is stalled until you answer.")
    return "\n".join(lines)


def _fmt_age(seconds: float) -> str:
    """Compact age for display: '3m ago', '2h ago'."""
    seconds = max(0.0, float(seconds or 0))
    if seconds < 90:
        return f"{int(seconds)}s ago"
    if seconds < 5400:
        return f"{int(seconds // 60)}m ago"
    if seconds < 172800:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


#: How far back team_status looks for restarts. A bounce matters to a peer session
#: while its effects are still in play -- a vanished prompt, a reloaded deploy --
#: not forever, and an all-time list would bury today's under history.
RESTART_WINDOW_SECONDS = 6 * 3600


async def _recent_restarts_block(client: httpx.AsyncClient) -> str:
    """Render recent shared-service restarts for team_status (#2559).

    This is the half that makes recording worth anything. team_status prints only
    `Decisions: N` -- a count -- so a restart logged as a generic decision was
    invisible to every other session. "comfyui was bounced 3 minutes ago" is exactly
    what a session needs before it starts debugging why its prompt disappeared.

    Fails SILENT and empty: an older ats-server without /api/restarts must not break
    team_status, which is the tool sessions rely on to see each other at all.
    """
    try:
        resp = await client.get(f"{SERVER_URL}/api/restarts", params={"limit": 10})
        if resp.status_code != 200:
            return ""
        restarts = resp.json()
    except Exception:
        return ""

    recent = [r for r in restarts if (r.get("age_seconds") or 0) <= RESTART_WINDOW_SECONDS]
    if not recent:
        return ""

    out = "\n\U0001f501 Shared services restarted recently:\n"
    for r in recent:
        who = (f"{r['agent']} (session {r.get('session_id') or '?'}, "
               f"operator {r.get('developer') or 'unknown'})" if r.get("agent")
               else f"operator {r.get('developer') or 'unknown'} (unattributed session)")
        line = f"• {r['unit']} — {_fmt_age(r.get('age_seconds'))} by {who}"
        if r.get("outcome") == "failed":
            line += "  \u274c FAILED"
        elif r.get("outcome") == "in_progress":
            line += "  \u23f3 IN PROGRESS"
        elif r.get("outcome") and r.get("outcome") != "completed":
            # #3580 lease records: refused / authorized / aborted / timeout / unknown.
            # A 'refused' row is an attempt that did NOT restart anything.
            line += f"  [{r['outcome'].upper()}]"
        out += line + "\n"
        if r.get("reason"):
            out += f"  {r['reason'][:150]}\n"
    out += ("  (a restart drops queued prompts, kills in-flight renders, and deploys "
            "whatever is on disk)\n")
    return out


async def _incoming_override_nudge(client: httpx.AsyncClient, tool_name: str,
                                   session_id: str | None) -> str | None:
    """Piggyback layer (ats-override-push-p01): any ATS tool touch surfaces
    override requests pending ON this session, so a busy autonomous session
    hears about them without the operator relaying. Best-effort — never
    breaks the actual tool call."""
    if not session_id or tool_name in _OVERRIDE_NUDGE_SKIP:
        return None
    try:
        response = await client.get(
            f"{SERVER_URL}/api/override-requests",
            params={"session_id": session_id, "status": "pending"},
            timeout=2.0,
        )
        response.raise_for_status()
        requests = response.json()
    except Exception:
        return None
    return format_override_nudge(
        requests if isinstance(requests, list) else [], session_id)


@mcp_server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Handle MCP tool calls, then surface pending coordination requests."""
    try:
        context = caller_ctx.context_for_request(mcp_server, detect_agent())
    except LookupError:
        # Unit tests and internal callers invoke this decorated function without
        # an MCP RequestContext.  Production always has one.
        context = None
    except caller_ctx.CallerContextError as exc:
        return [TextContent(type="text", text=f"❌ {exc}")]

    # Which agent of this client issued the call (#3677). Bound only when the
    # request yields an answer, so an outer binding (tests, internal callers)
    # is never replaced by "unknown".
    try:
        agent = caller_ctx.tool_caller_for_request(mcp_server, context)
    except Exception:  # noqa: BLE001 — unknown caller is the pre-#3677 behaviour
        agent = None

    if context is None:
        if agent is None:
            return await _call_tool_with_nudges(name, arguments)
        with caller_ctx.bind_tool_caller(agent):
            return await _call_tool_with_nudges(name, arguments)
    with caller_ctx.bind_caller(context):
        if agent is None:
            return await _call_tool_with_nudges(name, arguments)
        with caller_ctx.bind_tool_caller(agent):
            return await _call_tool_with_nudges(name, arguments)


async def _call_tool_with_nudges(
        name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Execute one call while its caller ContextVar remains bound."""
    result = await _call_tool_impl(name, arguments)
    try:
        session_id, source = resolve_identity()
        if session_id and source != "global":
            async with _ats_http(timeout=2.0) as client:
                nudge = await _incoming_override_nudge(client, name, session_id)
                message_nudge = (None if name == "message_inbox" else
                                 await _incoming_message_nudge(client, session_id))
            if nudge:
                result = list(result) + [TextContent(type="text", text=nudge)]
            if message_nudge:
                result = list(result) + [TextContent(type="text", text=message_nudge)]
    except Exception:
        pass  # the nudge is advisory; the tool result must always go through
    return result


async def _delegation_child(client) -> str | None:
    """The child session this process is bound to, or None.

    A delegated child's authority over its OWN row is the delegation binding,
    not its label: ATS created that row for this delegation, which is exact
    where a name comparison is not (child_env writes the label, so comparing
    labels would compare the parent's own text with itself).
    """
    deleg_id = (os.environ.get("ATS_DELEGATION") or "").strip()
    if not deleg_id:
        return None
    try:
        r = await client.get(f"{SERVER_URL}/api/delegations/{deleg_id}")
        return r.json().get("child_session_id") if r.status_code == 200 else None
    except Exception:  # noqa: BLE001 — no binding proven; caller falls back to label
        return None


async def _prove_delegated_child(client) -> tuple[str, str] | None:
    """(child session id, its capability) when this delegated process proves it
    holds the row its delegation registered; None otherwise.

    The delegation/session pair is public (GET /api/delegations), so it names
    the child but proves nothing. Possession of the row's capability, which
    only the supervisor received and handed to this child privately, is the
    proof, and the server checks it.
    """
    from ai_team_sync import session_pointer as sp
    bound = await _delegation_child(client)
    env_sid = (os.environ.get("ATS_SESSION_ID") or "").strip()
    capability = sp.load_delegated_capability()
    if not (bound and bound == env_sid and capability and capability[0] == bound):
        return None
    try:
        probe = await client.get(
            f"{SERVER_URL}/api/sessions/{bound}/messages",
            params={"limit": 1},
            headers={"X-ATS-Approval-Token": capability[1]})
    except Exception:  # noqa: BLE001 — unproven means refused
        return None
    return (bound, capability[1]) if probe.status_code == 200 else None


async def _adopt_delegated_session() -> None:
    """A delegated child acts as the session its delegation registered from its
    FIRST tool call, without having to call start_session (#3800).

    Measured 2026-12-10 on 1033de7: a Codex IMPLEMENT child's first call
    (get_decision_history) answered "No active session", and its
    complete_session was refused for a missing capability, because only
    start_session installed the supervisor's capability into the caller's
    context. The child then finished through the command line or not at all.

    The same proof as start_session, for the same single caller: only the
    request caller this delegated process is bound to
    (caller_context.is_delegated_process_caller), only while that caller has no
    session of its own yet, and never again once that row was recorded
    completed or revoked here. Anything unproven changes nothing, so the call
    proceeds exactly as before.
    """
    if not (os.environ.get("ATS_DELEGATION") or "").strip():
        return
    if not caller_ctx.is_delegated_process_caller(caller_ctx.bound_caller()):
        return
    if _default_session_id():
        return
    env_sid = (os.environ.get("ATS_SESSION_ID") or "").strip()
    if not env_sid or _states().get(env_sid) or env_sid in _tokens():
        return
    try:
        async with _ats_http(timeout=5.0) as client:
            proven = await _prove_delegated_child(client)
    except Exception:  # noqa: BLE001 — adoption is never a reason to fail a call
        return
    # The proof awaited the server, and another call of this same caller may
    # have run meanwhile: adopted the row, even completed it (review 69e60e0a,
    # R1). Every condition is read again, and nothing is awaited between this
    # check and the installation, so a caller that already has a session, or
    # has recorded this row completed or revoked, is left exactly as it is.
    if not proven or proven[0] != env_sid:
        return
    if not caller_ctx.is_delegated_process_caller(caller_ctx.bound_caller()):
        return
    if _default_session_id() or _states().get(env_sid) or env_sid in _tokens():
        return
    _remember_in_process(*proven)


async def _call_tool_impl(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Handle MCP tool calls."""
    # start_session is itself the adoption for a delegated child: it runs the
    # proof once and answers from it. Adopting here as well would prove twice
    # in one call, and the two probes could disagree (review 69e60e0a, R2).
    if name != "start_session":
        await _adopt_delegated_session()
    # Identity AND where it came from. A read may use any of it; a mutation may
    # not use the shared pointer (see mutation_refusal).
    active_session_id, identity_source = resolve_identity()

    # Naming one of THIS process's own sessions selects it (#3593). Only a
    # session this process opened -- one whose capability it holds in memory --
    # can be named: anything else is refused here, so the argument can narrow
    # which of our own rows acts but never reach a row we did not open.
    # A session whose capability only this client's private keyring holds (an
    # MCP restart lost the in-memory copy) can be named too: possession of its
    # own capability is the proof, and the pointer is never consulted for it.
    named_session = ""
    if name in _IN_PROCESS_TARGETING_TOOLS:
        requested = str(arguments.get("session_id") or "").strip()
        named_session = requested
        if requested and requested != active_session_id:
            if requested in _tokens():
                source = "in_process"
            elif _holds_capability(requested):
                source = "keyring"
            else:
                why = _capability_problems().get(requested, "")
                return [TextContent(type="text", text=(
                    f"❌ Refusing to act as session {requested}: this caller context did not "
                    f"open it and holds no capability for it"
                    + (f" ({why})" if why else "") + ". Omit session_id to act as "
                    f"{active_session_id or '(no session)'}, or name a session this "
                    f"caller context started."))]
            active_session_id, identity_source = requested, source

    async def deny_mutation(client) -> str | None:
        """Refusal text for a session-mutating call, or None to proceed."""
        # A delegated child's authority is its exact DELEGATION BINDING plus
        # the child capability held by THIS caller context. The public binding
        # alone is not a credential and must never skip capability validation.
        deleg_id = (os.environ.get("ATS_DELEGATION") or "").strip()
        if deleg_id and active_session_id:
            try:
                r = await client.get(f"{SERVER_URL}/api/delegations/{deleg_id}")
                if r.status_code == 200 and \
                        r.json().get("child_session_id") == active_session_id and \
                        _holds_capability(active_session_id):
                    return None
            except Exception:
                pass  # fall through to the normal checks

        row = None
        if active_session_id and identity_source in ("env", "per_session"):
            try:
                r = await client.get(f"{SERVER_URL}/api/sessions/{active_session_id}")
                row = r.json() if r.status_code == 200 else None
            except Exception:
                row = None
        refusal = mutation_refusal(active_session_id, identity_source, row,
                                   session_agent_label())
        if refusal:
            return refusal
        if active_session_id and not _holds_capability(active_session_id):
            why = _capability_problems().get(active_session_id, "")
            return (f"Session capability missing for mutation ({active_session_id})"
                    + (f": {why}" if why else "")
                    + ". Caller metadata and a target session id do not grant "
                    "authority; restart this ATS session/MCP client if it should "
                    "hold the capability.")
        return None

    async with _ats_http(timeout=10.0) as client:
        # Liveness on ANY tool use (ats-sessionstart-orphan-adoption-p01): a
        # session that only ever talks through tools previously never
        # heartbeated, so live sessions looked orphaned on the board.
        # Fire-and-forget; a failed beat must never break the actual call.
        if active_session_id and _holds_capability(active_session_id):
            try:
                await client.post(
                    f"{SERVER_URL}/api/sessions/{active_session_id}/heartbeat")
            except Exception:
                pass

        try:
            if name == "ask_operator":
                from ai_team_sync import operator_questions as oq
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id or not _holds_capability(active_session_id):
                    return [TextContent(type="text", text=_missing_capability(name, active_session_id))]
                info_only = bool(arguments.get("info_only"))
                token = None if info_only else oq.delivery_token(
                    _capability_for(active_session_id), active_session_id,
                    arguments.get("tower_task_id"), arguments.get("question_key"))
                response = await client.post(f"{oq.ECHO_URL}/api/operator-questions",
                                             json=oq.ask_payload(active_session_id, arguments, token),
                                             timeout=90.0)
                try:
                    data = response.json()
                except ValueError:
                    data = response.text
                if (response.status_code == 200 and isinstance(data, dict) and data.get("ok")
                        and not info_only):
                    try:
                        if data.get("delivery_token") != token:
                            raise ValueError("Echo did not bind the question to this session's token")
                        oq.remember(active_session_id, data["question_id"], token)
                    except ValueError as exc:
                        return [TextContent(type="text", text=(
                            f"⚠ Question {data.get('question_id')} was filed with Echo, but its answer "
                            f"cannot come back to this session ({exc}); read the ruling with task_brief "
                            "after the operator answers."))]
                return [TextContent(type="text", text=oq.format_ask_result(
                    response.status_code, data, info_only=info_only))]
            if name == "release_abandoned_session":
                from ai_team_sync import operator_questions as oq
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id or not _holds_capability(active_session_id):
                    return [TextContent(type="text", text=_missing_capability(name, active_session_id))]
                return [TextContent(type="text", text=await _release_abandoned(
                    client, oq, active_session_id, arguments))]
            if (name == "send_message" or name == "message_inbox" or
                    name == "acknowledge_message" or name == "message_status" or
                    name == "readdress_message"):
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                token = _capability_for(active_session_id)
                if not token:
                    return [TextContent(type="text", text=_missing_capability(name, active_session_id))]
                headers = {"X-ATS-Approval-Token": token}
                if name == "send_message":
                    response = await client.post(f"{SERVER_URL}/api/messages", json={
                        "sender_session_id": active_session_id,
                        "recipient_session_id": arguments.get("recipient_session_id"),
                        "ticket_id": arguments.get("ticket_id"),
                        "body": arguments["body"]}, headers=headers)
                    if response.status_code != 201:
                        return [TextContent(type="text", text=f"❌ Message not sent ({response.status_code}): {response.text}")]
                    row = response.json()
                    target = (f"{row['recipient_agent']} (session {row['recipient_session_id']})"
                              if row['recipient_session_id'] else
                              f"the next owner of ticket #{row['ticket_id']}")
                    return [TextContent(type="text", text=(
                        f"📨 Message queued for {target}. Message ID: {row['id']}. "
                        "Delivery is unconfirmed until the recipient acknowledges it. "
                        "Use message_status to monitor."))]
                if name == "message_inbox":
                    from ai_team_sync.hooks.override_inbox import format_message_inbox, shown_messages

                    response = await client.get(
                        f"{SERVER_URL}/api/sessions/{active_session_id}/messages",
                        headers=headers)
                    response.raise_for_status()
                    rows = response.json()
                    note = format_message_inbox(rows)
                    if note:
                        surface_id = f"mcp-inbox-{secrets.token_hex(16)}"
                        for row in shown_messages(rows):
                            try:
                                await client.post(
                                    f"{SERVER_URL}/api/messages/{row['id']}/surface",
                                    json={"recipient_session_id": active_session_id,
                                          "channel": "mcp_inbox",
                                          "surface_id": surface_id},
                                    headers=headers)
                            except Exception:
                                pass
                    return [TextContent(type="text", text=(note or "📭 No pending ATS messages."))]
                if name == "acknowledge_message":
                    response = await client.post(
                        f"{SERVER_URL}/api/messages/{arguments['message_id']}/acknowledge",
                        json={"recipient_session_id": active_session_id}, headers=headers)
                    if response.status_code != 200:
                        return [TextContent(type="text", text=f"❌ Acknowledgement failed ({response.status_code}): {response.text}")]
                    return [TextContent(type="text", text=f"✅ Message {arguments['message_id']} acknowledged.")]
                if name == "readdress_message":
                    response = await client.post(
                        f"{SERVER_URL}/api/messages/{arguments['message_id']}/readdress",
                        json={"sender_session_id": active_session_id,
                              "recipient_session_id": arguments["recipient_session_id"]},
                        headers=headers)
                    if response.status_code != 200:
                        return [TextContent(type="text", text=(
                            f"❌ Readdress failed ({response.status_code}): {response.text}"))]
                    row = response.json()
                    return [TextContent(type="text", text=(
                        f"📨 Message {row['id']} readdressed from original session "
                        f"{row['original_recipient_session_id']} to "
                        f"{row['recipient_session_id']}. Receipt remains unconfirmed "
                        "until the new recipient acknowledges it."))]
                response = await client.get(
                    f"{SERVER_URL}/api/messages/{arguments['message_id']}",
                    params={"sender_session_id": active_session_id}, headers=headers)
                if response.status_code != 200:
                    return [TextContent(type="text", text=f"❌ Status unavailable ({response.status_code}): {response.text}")]
                row = response.json()
                state = "acknowledged" if row["acknowledged_at"] else "queued, unacknowledged"
                return [TextContent(type="text", text=f"Message {row['id']}: {state}.")]

            # Original tools
            if name == "start_session":
                scope = arguments["scope"]
                description = arguments["description"]
                exclusive = arguments.get("exclusive", False)
                ticket_id = arguments.get("ticket_id")

                # For a named task, obtain the exact authority packet before
                # creating a session or locks.  A timeout, unavailable Echo,
                # missing task, or identity mismatch is a refusal, never a
                # best-effort post-claim warning.
                prebuilt_brief = ""
                if ticket_id is not None:
                    try:
                        brief_resp = await client.post(
                            f"{SERVER_URL}/api/brief",
                            json={"objective": description,
                                  "repo_root": arguments.get("repo_root", ""),
                                  "scope": scope, "limit": 6,
                                  "task_id": ticket_id, "overlaps": True, "recall": False},
                            timeout=25,
                        )
                    except Exception as exc:  # noqa: BLE001
                        return [TextContent(type="text", text=(
                            f"❌ Session start refused for task {ticket_id}: "
                            f"exact task authority unavailable ({type(exc).__name__})"))]
                    if brief_resp.status_code >= 400:
                        return [TextContent(type="text", text=(
                            f"❌ Session start refused for task {ticket_id}: "
                            f"{_response_error_message(brief_resp)}"))]
                    prebuilt_brief = (brief_resp.json() or {}).get("rendered", "")
                    if not prebuilt_brief:
                        return [TextContent(type="text", text=(
                            f"❌ Session start refused for task {ticket_id}: "
                            "validated task brief was empty"))]

                # A delegated child already HAS its session: the wrapper registered
                # it against the delegation before spawning this process, and
                # ATS_SESSION_ID names it. Posting a new row here created an
                # unbound twin on every delegated Codex run (10 of 10 on
                # 2026-10-09). Codex children reach this tool because their
                # sandbox restricts files, not MCP calls.
                #
                # The delegation/session pair is public (GET /api/delegations), so
                # it names the child but proves nothing. Possession of the row's
                # capability, which only the supervisor received and handed to
                # this child privately, is the proof, and the server checks it.
                if (os.environ.get("ATS_DELEGATION") or "").strip():
                    env_sid = (os.environ.get("ATS_SESSION_ID") or "").strip()
                    proven = await _prove_delegated_child(client)
                    if not proven:
                        return [TextContent(type="text", text=(
                            "❌ Session start refused: this process is a delegated "
                            f"child (delegation {os.environ['ATS_DELEGATION']}) but "
                            "could not prove it holds session "
                            f"{env_sid or '(none)'} (binding or capability missing). "
                            "A delegated child never opens a second session; return "
                            "to your parent."))]
                    bound = proven[0]
                    _remember_in_process(*proven)
                    msg = (f"✅ Delegated session already open: {bound}\n"
                           f"Delegation: {os.environ['ATS_DELEGATION']}\n"
                           "No new session was created; this process acts as the "
                           "session its delegation registered.\n")
                    if scope:
                        msg += ("Requested scope was NOT claimed. A delegated child's "
                                "authority comes from its delegation; use extend_scope, "
                                "which applies that authority.\n")
                    if prebuilt_brief:
                        msg += "\n" + "-" * 60 + "\n" + prebuilt_brief
                    return [TextContent(type="text", text=msg)]

                # A REGISTERED SUBAGENT (#3593 ITEM 2): the parent names itself
                # explicitly. The child gets its own row and its own capability,
                # added beside the parent's; the parent stays this process's
                # default and keeps the pointer. Parent and child share one
                # Claude session id, so that id is never what tells them apart.
                parent_sid = str(arguments.get("parent_session_id") or "").strip()
                if parent_sid:
                    if _states().get(parent_sid) or not _holds_capability(parent_sid):
                        why = (f"this process recorded it as {_states()[parent_sid]}"
                               if _states().get(parent_sid) else
                               _capability_problems().get(parent_sid, "no capability held"))
                        return [TextContent(type="text", text=(
                            f"❌ Subagent session not started: parent {parent_sid} is not an "
                            f"open session this caller context or client holds ({why}). A "
                            "subagent registers under its own parent's session only."))]
                    try:
                        prow = await client.get(f"{SERVER_URL}/api/sessions/{parent_sid}")
                        pstatus = prow.json().get("status") if prow.status_code == 200 else None
                    except Exception:  # noqa: BLE001 — unknown parent is refused
                        pstatus = None
                    if pstatus not in ("active", "paused"):
                        return [TextContent(type="text", text=(
                            f"❌ Subagent session not started: parent {parent_sid} is "
                            f"{pstatus or 'not readable on the server'}, not open."))]

                from ai_team_sync import session_pointer as sp
                live_cid = _client_id() or sp.claude_session_id()

                # A CLAUDE CODE SUBAGENT (#3677). Every subagent shares this
                # client's id, pointer and MCP process, so without this a
                # subagent's start_session took the pointer and the default
                # from its parent (and could claim the parent's SessionStart
                # placeholder). Which agent is calling comes from Claude Code
                # itself: the PreToolUse hook recorded this call's tool_use_id
                # with the payload's agent_id. A subagent's session is its OWN
                # default (its agent pointer); the client pointer, the process
                # default and any placeholder stay the parent's. Without
                # parent_session_id it is linked to the process default when
                # that is an open session this client holds.
                caller_agent = _caller_agent() or ""
                implicit_parent = ""
                if caller_agent and not parent_sid:
                    candidate = (_default_session_id()
                                 or (sp.resolve_pointer(cid=live_cid, allow_global=False)
                                     if live_cid else None))
                    if candidate and not _states().get(candidate) \
                            and _holds_capability(candidate):
                        try:
                            crow = await client.get(f"{SERVER_URL}/api/sessions/{candidate}")
                            cstatus = (crow.json().get("status")
                                       if crow.status_code == 200 else None)
                        except Exception:  # noqa: BLE001 — unknown: no link, no refusal
                            cstatus = None
                        if cstatus in ("active", "paused"):
                            implicit_parent = candidate
                as_subagent = bool(parent_sid or caller_agent)
                link_parent = parent_sid or implicit_parent

                # SessionStart may already have registered a placeholder for
                # this exact client id. Capture its capability for adoption
                # below. A session capability authorizes only its own row.
                placeholder_session_id = (
                    sp.resolve_pointer(cid=live_cid, allow_global=False)
                    if live_cid and not as_subagent else None)
                try:
                    placeholder_approval_token = (
                        sp.load_approval_token(placeholder_session_id, cid=live_cid)
                        if placeholder_session_id else "")
                except sp.CapabilityStoreError:
                    placeholder_approval_token = ""
                placeholder_is_autoreg = False
                if placeholder_session_id:
                    try:
                        placeholder_row = await client.get(
                            f"{SERVER_URL}/api/sessions/{placeholder_session_id}")
                        placeholder_data = (placeholder_row.json()
                                            if placeholder_row.status_code == 200 else {})
                        placeholder_is_autoreg = (
                            placeholder_data.get("status") in ("active", "paused")
                            and is_autoregistered(placeholder_data.get("description")))
                    except Exception:
                        # Unknown is handled as an attempted lifecycle claim,
                        # never as permission to mint a silent sibling.
                        placeholder_is_autoreg = True
                if link_parent:
                    description = f"{description} [subagent of session {link_parent}]"
                elif caller_agent:
                    description = f"{description} [Claude Code subagent]"

                response = await client.post(
                    f"{SERVER_URL}/api/sessions",
                    json={
                        "developer": get_git_user(),
                        "agent": session_agent_label(),
                        "scope": scope,
                        "description": description,
                        # #3841: the branch of the repo this session works in;
                        # the MCP process's own cwd says nothing about it.
                        "branch": get_git_branch(str(arguments.get("repo_root") or "")),
                        "repo_root": arguments.get("repo_root", ""),
                        # #3841: the server records the link only with proof of
                        # the parent's capability (header below).
                        **({"parent_session_id": link_parent} if link_parent else {}),
                        "ticket_id": ticket_id,
                        "ticket_role": arguments.get("ticket_role") or None,
                        "auto_lock": True,
                        "lock_mode": "exclusive" if exclusive else "advisory",
                        "lifecycle_key": (live_cid if not as_subagent
                                          and (not placeholder_session_id
                                               or placeholder_is_autoreg) else None),
                        "adopt_session_id": (placeholder_session_id if not as_subagent
                                             and placeholder_is_autoreg else None),
                        # Forwarded exactly as given ({} stays {}), and only when
                        # given: MCP and the API judge one admission contract.
                        **({"admission": arguments["admission"]}
                           if "admission" in arguments else {}),
                    },
                    headers={
                        **({"X-ATS-Approval-Token": placeholder_approval_token}
                           if placeholder_approval_token and not as_subagent
                           and placeholder_is_autoreg else {}),
                        **({"X-ATS-Parent-Approval-Token": _capability_for(link_parent)}
                           if link_parent and _capability_for(link_parent) else {}),
                    },
                )

                if response.status_code in (409, 422):
                    detail = (response.json() or {}).get("detail")
                    if isinstance(detail, dict) and detail.get("error") in (
                            "admission_refused", "admission_invalid"):
                        return [TextContent(type="text", text=(
                            f"❌ Session not started (work admission): {detail.get('message')}\n"
                            f"structured: {json.dumps(detail)}"))]
                if response.status_code == 409:
                    error = response.json()
                    detail = error.get("detail")
                    if isinstance(detail, dict) and detail.get("error") == "ticket_owned":
                        # #3585: a refused ownership claim names the ticket's
                        # live owner (only that session), not a lock conflict.
                        msg = (f"❌ Cannot start session as owner: ticket "
                               f"#{detail.get('ticket_id')} already has a live owner")
                        if detail.get("owner_session_id"):
                            msg += (f": {detail.get('owner_agent') or 'unknown agent'} "
                                    f"(session {detail['owner_session_id']})")
                        msg += (".\nStart as ticket_role='contributor' with your files, or "
                                "'reviewer', or have the owner hand off.\n"
                                f"structured: {json.dumps(detail)}")
                        return [TextContent(type="text", text=msg)]
                    if isinstance(detail, dict) and detail.get("error") in (
                            "role_fixed_by_delegation", "delegation_ticket_mismatch"):
                        return [TextContent(type="text", text=(
                            f"❌ Cannot start session: {detail.get('message')}\n"
                            f"structured: {json.dumps(detail)}"))]
                    conflicts = (detail or {}).get("conflicts", []) \
                        if isinstance(detail, dict) else []
                    msg = f"❌ Cannot start session - conflicts detected:\n\n"
                    for c in conflicts:
                        msg += f"  • Pattern '{c['new_pattern']}' conflicts with '{c['existing_pattern']}'\n"
                        msg += (f"    Held by: {c.get('existing_agent') or 'unknown agent'} "
                                f"(session {c.get('session_id') or '?'}, "
                                f"operator {c['existing_developer']}; {c['lock_mode']} lock)\n\n")
                    msg += format_conflict_guidance(conflicts)
                    return [TextContent(type="text", text=msg)]

                response.raise_for_status()
                data = response.json()
                new_token = response.headers.get("X-ATS-Approval-Token", "")
                # ADDED beside any session this process already holds, never in
                # place of it (#3593). A subagent never takes the default or
                # the pointer: those stay its parent's.
                if not as_subagent:
                    save_session_id(data["id"])
                _remember_in_process(data["id"], new_token, make_default=not as_subagent,
                                     parent=link_parent or None,
                                     agent=caller_agent or None)
                agent_pointer_saved = bool(caller_agent) and sp.save_agent_pointer(
                    data["id"], live_cid or "", caller_agent)
                keyring_warning = ""
                try:
                    sp.save_approval_token(data["id"], new_token,
                                           cid=live_cid,
                                           parent_session_id=link_parent or None)
                except sp.CapabilityStoreError as exc:
                    keyring_warning = (
                        f"capability NOT saved to this client's keyring ({exc}); this MCP "
                        "process holds it in memory only, so hooks and a restarted MCP "
                        "process cannot act as this session")

                msg = f"✅ Session started!\n\n"
                if (placeholder_is_autoreg and placeholder_session_id
                        and data["id"] == placeholder_session_id):
                    msg += "(SessionStart lifecycle session claimed in place)\n"
                if keyring_warning:
                    msg += f"⚠️ {keyring_warning}; session start continued.\n"
                msg += f"Session ID: {data['id']}\n"
                if caller_agent:
                    msg += (f"Registered as THIS SUBAGENT's own session (Claude Code agent "
                            f"{caller_agent}"
                            + (f", subagent of session {link_parent}" if link_parent else "")
                            + "): this Claude session's pointer and default session are "
                            "unchanged. ")
                    if agent_pointer_saved:
                        msg += ("This subagent's ATS calls without session_id, and its "
                                "Edit/Write/Bash guards, now act as this session.\n")
                    else:
                        msg += ("Its agent pointer could NOT be saved, so name "
                                f"session_id={data['id']} on every call made as it.\n")
                elif parent_sid:
                    msg += (f"Registered as a SUBAGENT of session {parent_sid}: the parent "
                            f"stays this process's default session and keeps the pointer. "
                            f"Name session_id={data['id']} on every call made as this "
                            f"subagent (complete_session included).\n")
                if data.get("ticket_id") is not None:
                    msg += f"Ticket: #{data['ticket_id']}"
                    if data.get("ticket_role"):
                        msg += f" as {data['ticket_role']}"
                        owner = data.get("ticket_owner_session_id")
                        if data["ticket_role"] != "owner" and owner:
                            msg += f" (owner: session {owner})"
                    msg += "\n"
                msg += f"Scope: {', '.join(data['scope'])}\n"
                msg += f"Branch: {data['branch']}\n"
                msg += f"Locks created: {data['lock_count']}\n"
                msg += f"Mode: {'EXCLUSIVE (blocks all overlaps)' if exclusive else 'Advisory (warns on overlaps)'}\n"
                msg += format_admission(data.get("admission")) + "\n"
                msg += "Team has been notified. Use complete_session when done."

                # The claim IS the trigger for context (brief-on-claim). A worker
                # that starts with prior decisions, live blockers and recall is a
                # worker that does not re-derive them or re-run a lane already
                # known to fail. Named tasks were validated before mutation;
                # unnamed/general sessions retain the established best-effort
                # behavior and can exclude their newly-created own locks.
                if prebuilt_brief:
                    msg += "\n\n" + "-" * 60 + "\n" + prebuilt_brief
                else:
                    try:
                        brief_resp = await client.post(
                            f"{SERVER_URL}/api/brief",
                            json={"objective": description,
                                  "repo_root": arguments.get("repo_root", ""),
                                  "scope": scope, "limit": 6,
                                  "task_id": data.get("ticket_id"),
                                  "overlaps": True,
                                  # The session this brief is FOR. Without it the
                                  # brief lists back the locks this very call just
                                  # created, as BLOCKERS NOW (#2757).
                                  "session_id": data["id"]},
                            headers={"X-ATS-Approval-Token": new_token},
                            timeout=25,
                        )
                        brief_resp.raise_for_status()
                        rendered = (brief_resp.json() or {}).get("rendered", "")
                        if rendered:
                            msg += "\n\n" + "-" * 60 + "\n" + rendered
                    except Exception as exc:  # noqa: BLE001
                        msg += f"\n\n(no task brief: {type(exc).__name__})"

                return [TextContent(type="text", text=msg)]

            elif name == "lock_ownership":
                response = await client.get(
                    f"{SERVER_URL}/api/locks/ownership",
                    params={"paths": ",".join(arguments["paths"]),
                            "repo_root": arguments.get("repo_root", ""),
                            "session_id": active_session_id or ""},
                )
                response.raise_for_status()
                report = response.json()
                lines = [f"Ownership in {report['repo_root'] or '(no repo_root)'}:"]
                for r in report["paths"]:
                    flag = "CONFLICT" if r["conflict"] else "ok"
                    lines.append(f"{r['path']} [{flag}]")
                    for h in r["holders"]:
                        own = " (YOUR SESSION)" if h["session_id"] == active_session_id else ""
                        lines.append(f"   {h['mode']} — {h['agent']} (session {h['session_id']})"
                                     f"{own}; pattern {h['pattern']}")
                    if not r["holders"]:
                        lines.append("   no live lock covers it")
                lines.append("Another session holds at least one path." if report["conflict"]
                             else "No path is held by another session.")
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "check_locks":
                paths = arguments["paths"]
                response = await client.post(
                    f"{SERVER_URL}/api/locks/check",
                    json={"paths": paths,
                          "repo_root": arguments.get("repo_root", ""),
                          "session_id": active_session_id or ""},
                )
                response.raise_for_status()
                results = response.json()

                locked = [r for r in results if r["locked"]]
                if not locked:
                    return [TextContent(type="text", text="✅ No locks found. All files are available.")]

                msg = "🔒 Lock coverage:\n\n"
                foreign_exclusive = False
                for r in locked:
                    msg += f"{r['path']}\n"
                    for match in r.get("matches") or [r]:
                        own = bool(match.get("is_own"))
                        foreign_exclusive |= (match.get("mode") == "exclusive" and not own
                                              and not match.get("override_granted"))
                        who = ("YOUR SESSION" if own else
                               f"{match.get('agent') or 'unknown agent'} "
                               f"(session {match.get('session_id') or '?'})")
                        msg += (f"   {match.get('mode')} — {who}; "
                                f"operator {match.get('developer')}; "
                                f"pattern {match.get('pattern')}; "
                                f"lock {match.get('lock_id') or '?'}\n")
                        if match.get("override_granted"):
                            msg += "   Approved override for this session is active.\n"
                    if r.get("caller_identity_unresolved"):
                        msg += "   ⚠ Caller session unresolved; your own lock may appear as foreign.\n"
                    msg += "\n"
                if foreign_exclusive:
                    msg += "⛔ Another session holds an exclusive lock. Request an override."
                else:
                    msg += "No foreign exclusive lock found. Coordinate on foreign advisory locks."

                return [TextContent(type="text", text=msg)]

            elif name == "whos_editing":
                paths = arguments["paths"]
                response = await client.post(
                    f"{SERVER_URL}/api/presence/check",
                    json={"paths": paths, "exclude_developer": get_git_user(),
                          "exclude_agent": session_agent_label(),
                          "exclude_session_id": active_session_id or ""},
                )
                response.raise_for_status()
                results = response.json()

                # ALSO consult declared scope locks before claiming clearance.
                # /presence/check answers "who has hands on it in the last few
                # minutes" and NOTHING else -- its own docstring says "Live
                # presence only -- declared scope locks are a separate check".
                # Saying "Clear to go" off that alone is a false all-clear, and
                # it fired for real: on 2026-08-25 this returned clear for
                # scene_generation_ops_routes_regenerate.py while session
                # 0fd3a304 held an advisory lock on that exact path, and the
                # caller shipped the file's uncommitted contents in a restart.
                # A second session got the same clear for clip_depth_transfer.py
                # against two live locks. The presence store was [] both times.
                #
                # Presence is the weaker signal and can be empty for reasons the
                # caller cannot see (the hook not firing, a session that never
                # opened the file). Locks are DECLARED and durable. A tool whose
                # answer gates an edit has to consult the durable one.
                locked_rows: list[dict] = []
                try:
                    lock_resp = await client.post(
                        f"{SERVER_URL}/api/locks/check",
                        json={"paths": paths, "repo_root": arguments.get("repo_root", "")})
                    lock_resp.raise_for_status()
                    locked_rows = [r for r in lock_resp.json() if r.get("locked")]
                except Exception as _lk_err:  # noqa: BLE001
                    # Never let a lock-check failure turn into a silent clear:
                    # degrade to a NAMED unknown, not to "Clear to go".
                    return [TextContent(type="text", text=(
                        "⚠️ Live presence checked, but the scope-lock check "
                        f"failed ({_lk_err}). Cannot confirm this path is free "
                        "— run check_locks before editing."))]

                busy = [r for r in results if r["editors"]]
                if not busy and not locked_rows:
                    return [TextContent(
                        type="text",
                        text="✅ Nobody else is editing these files right now, "
                             "and no scope lock covers them. Clear to go.",
                    )]

                if locked_rows:
                    msg = "🔒 Declared scope lock(s) cover these paths:\n\n"
                    for r in locked_rows:
                        who = r.get("developer") or "unknown"
                        sess = str(r.get("session_id") or "")
                        msg += (f"   {r['path']}\n      {r.get('mode','advisory')}"
                                f" lock held by {who} (session {sess})"
                                f" via pattern {r.get('pattern')}\n")
                    if not busy:
                        msg += ("\nNobody has LIVE presence on them — a lock with "
                                "no presence still means an owner. Ask before "
                                "editing; do not read the quiet as free.\n")
                        return [TextContent(type="text", text=msg)]
                    msg += "\n"
                else:
                    msg = ""

                msg += "👤 Someone else is actively editing right now:\n\n"
                for r in busy:
                    msg += f"📝 {r['path']}\n"
                    for e in r["editors"]:
                        intent = f" — {e['intent']}" if e.get("intent") else ""
                        msg += f"   {e['developer']} ({e['agent']}){intent}\n"
                    msg += "\n"
                msg += "Consider editing a different file, waiting, or coordinating before you touch these."
                return [TextContent(type="text", text=msg)]

            elif name == "request_override":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session. Start a session first with start_session.")]

                pattern = arguments["pattern"]
                justification = arguments["justification"]

                response = await client.post(
                    f"{SERVER_URL}/api/override-requests",
                    json={
                        "requester_session_id": active_session_id,
                        "conflicting_pattern": pattern,
                        "justification": justification,
                    },
                )
                response.raise_for_status()
                data = response.json()

                # Check for auto-approval
                status = data.get("status", "pending")
                auto_decided = status in ("approved", "denied") and data.get("responded_at")

                if auto_decided:
                    if status == "approved":
                        msg = f"✅ Override request AUTO-APPROVED!\n\n"
                        msg += f"🤖 Reason: {data.get('response_message', 'Auto-approved based on policy')}\n"
                    else:
                        msg = f"❌ Override request AUTO-DENIED!\n\n"
                        msg += f"🤖 Reason: {data.get('response_message', 'Auto-denied based on policy')}\n"
                else:
                    msg = f"⏳ Override request sent (pending approval)...\n\n"

                msg += f"Request ID: {data['id']}\n"
                msg += f"Pattern: {data['conflicting_pattern']}\n"
                msg += (f"Owner: {data.get('owner_agent') or 'unknown agent'} "
                        f"(session {data.get('owner_session_id') or '?'}, "
                        f"operator {data['owner_developer']})\n")

                if not auto_decided:
                    msg += f"Expires: {data['expires_at']}\n\n"
                    msg += "An exclusive lock requires its owner's response.\n"
                    msg += "Use check_my_override_requests to monitor response.\n"
                    msg += ("If it EXPIRES unanswered and the lock is ADVISORY: proceed with a "
                            "tightly-scoped change + log_decision (visible to the holder); "
                            "escalate to the operator only as a last resort.")

                return [TextContent(type="text", text=msg)]

            elif name == "check_pending_requests":
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session. Start a session first.")]

                response = await client.get(
                    f"{SERVER_URL}/api/override-requests",
                    params={"session_id": active_session_id, "status": "pending"},
                )
                response.raise_for_status()
                requests = response.json()

                # The API returns rows where this session is requester OR owner;
                # 'pending requests TO YOU' means owner-side only (the requester
                # view is check_my_override_requests).
                requests = [r for r in requests
                            if r.get("owner_session_id") == active_session_id]

                if not requests:
                    return [TextContent(type="text", text="✅ No pending override requests.")]

                msg = f"📬 {len(requests)} pending override request(s) TO YOU:\n\n"
                for req in requests:
                    msg += f"Request ID: {req['id']}\n"
                    msg += (f"From: {req.get('requester_agent') or 'unknown agent'} "
                            f"(session {req.get('requester_session_id') or '?'}, "
                            f"operator {req['requester_developer']})\n")
                    msg += f"Pattern: {req['conflicting_pattern']}\n"
                    msg += f"Justification: {req['justification']}\n"
                    msg += f"Expires: {req['expires_at']}\n\n"

                msg += "Use respond_to_request to approve or deny."
                return [TextContent(type="text", text=msg)]

            elif name == "respond_to_request":
                if not active_session_id:
                    return [TextContent(type="text", text="❌ Start an ATS session before answering an override.")]
                token = (_capability_for(active_session_id)
                         or os.environ.get("ATS_APPROVAL_TOKEN", ""))
                if not token:
                    return [TextContent(type="text", text=(
                        "❌ This session has no owner approval capability. Start a new "
                        "ATS session before answering an override."))]
                request_id = arguments["request_id"]
                approved = arguments["approved"]
                message = arguments["message"]

                response = await client.post(
                    f"{SERVER_URL}/api/override-requests/{request_id}/respond",
                    json={"approved": approved, "message": message,
                          "actor_session_id": active_session_id or ""},
                    headers={"X-ATS-Approval-Token": token},
                )
                response.raise_for_status()
                data = response.json()

                status = "✅ APPROVED" if approved else "❌ DENIED"
                msg = f"{status} Override request response sent!\n\n"
                msg += f"Request ID: {data['id']}\n"
                msg += (f"Requester: {data.get('requester_agent') or 'unknown agent'} "
                        f"(session {data['requester_session_id']}, "
                        f"operator {data['requester_developer']})\n")
                msg += f"Your message: {message}\n\n"
                msg += "Requester has been notified."

                return [TextContent(type="text", text=msg)]

            elif name == "record_restart":
                payload = {
                    "unit": arguments["unit"],
                    "reason": arguments.get("reason", ""),
                    "outcome": arguments.get("outcome", "completed"),
                    "before": arguments.get("before") or {},
                    "after": arguments.get("after") or {},
                }
                for key in ("old_pid", "new_pid"):
                    if arguments.get(key) is not None:
                        payload[key] = arguments[key]
                # Attribute to this session when there is one, but a restart with no
                # session is still worth recording -- an out-of-band bounce is exactly
                # the kind that leaves everyone else confused.
                if active_session_id:
                    payload["session_id"] = active_session_id
                else:
                    payload["developer"] = get_git_user()

                response = await client.post(f"{SERVER_URL}/api/restarts", json=payload)
                if response.status_code == 404 and active_session_id:
                    # Stale pointer (reaped session) must not silently lose the record.
                    payload.pop("session_id", None)
                    payload["developer"] = get_git_user()
                    response = await client.post(f"{SERVER_URL}/api/restarts", json=payload)
                response.raise_for_status()
                rec = response.json()

                msg = f"\U0001f501 Recorded restart of {rec['unit']}\n\n"
                msg += f"Outcome: {rec['outcome']}\n"
                if rec.get("old_pid") or rec.get("new_pid"):
                    msg += f"PID: {rec.get('old_pid') or '?'} -> {rec.get('new_pid') or '?'}\n"
                if rec.get("reason"):
                    msg += f"Reason: {rec['reason']}\n"
                msg += "\nVisible to every other session via team_status."
                if not rec.get("after"):
                    msg += ("\nMeasure the effect once it settles and PATCH "
                            f"/api/restarts/{rec['id']} with `after` to answer 'did it help'.")
                return [TextContent(type="text", text=msg)]

            elif name == "recent_restarts":
                params: dict[str, Any] = {"limit": arguments.get("limit", 20)}
                if arguments.get("unit"):
                    params["unit"] = arguments["unit"]
                response = await client.get(f"{SERVER_URL}/api/restarts", params=params)
                response.raise_for_status()
                rows = response.json()

                if not rows:
                    scope = f" of {arguments['unit']}" if arguments.get("unit") else ""
                    return [TextContent(type="text", text=(
                        f"No recorded restarts{scope}.\n\n"
                        "NOTE: this means none were RECORDED, which is not the same as "
                        "none having happened -- restarts done outside ATS leave no trace."
                    ))]

                msg = f"\U0001f501 {len(rows)} recorded restart(s), newest first:\n\n"
                for r in rows:
                    msg += f"• {r['unit']} — {_fmt_age(r.get('age_seconds'))}"
                    msg += (f" by {r.get('agent') or 'unattributed'} "
                            f"(session {r.get('session_id') or '?'}, "
                            f"operator {r.get('developer') or 'unknown'})")
                    if r.get("outcome") != "completed":
                        msg += f"  [{r['outcome']}]"
                    msg += "\n"
                    if r.get("old_pid") or r.get("new_pid"):
                        msg += f"  PID {r.get('old_pid') or '?'} -> {r.get('new_pid') or '?'}\n"
                    if r.get("reason"):
                        msg += f"  {r['reason'][:200]}\n"
                    if r.get("before") or r.get("after"):
                        msg += f"  before={r.get('before')} after={r.get('after')}\n"
                    msg += "\n"
                return [TextContent(type="text", text=msg)]

            elif name == "recent_file_activities":
                params: dict[str, Any] = {"limit": arguments.get("limit", 50)}
                if arguments.get("session_id"):
                    params["session_id"] = arguments["session_id"]
                response = await client.get(f"{SERVER_URL}/api/file-activities", params=params)
                response.raise_for_status()
                rows = response.json()
                if not rows:
                    return [TextContent(type="text", text=(
                        "No instrumented file actions recorded for this filter. "
                        "This does not prove no files were read or edited."))]
                msg = f"📁 {len(rows)} observed file action(s), newest first:\n\n"
                for row in rows:
                    msg += (f"• {row['action']} {row['path']} — {row['agent']} "
                            f"(session {row['session_id']}, operator {row['developer']}) "
                            f"at {row['created_at']}\n")
                return [TextContent(type="text", text=msg)]

            elif name == "reconcile_delegation":
                # Reconciling is the PARENT's act (routers/delegations
                # close_delegation). With several sessions held, the parent is
                # the session the delegation itself names -- used when this
                # process holds that session's own capability -- never simply
                # whichever session started last (#3593).
                actor = active_session_id or ""
                if not named_session:
                    try:
                        dr = await client.get(
                            f"{SERVER_URL}/api/delegations/{arguments['delegation_id']}")
                        owner = (dr.json() or {}).get("parent_owner_session_id") \
                            if dr.status_code == 200 else None
                    except Exception:  # noqa: BLE001 — fall back to the default
                        owner = None
                    if owner and owner != actor and _holds_capability(owner):
                        actor = owner
                token = _capability_for(actor) if actor else ""
                response = await client.post(
                    f"{SERVER_URL}/api/delegations/{arguments['delegation_id']}/close",
                    json={"state": arguments["state"], "verdict": arguments["verdict"],
                          "actor_session_id": actor},
                    headers={"X-ATS-Approval-Token": token} if token else {})
                if response.status_code >= 400:
                    return [TextContent(type="text", text=f"Refused: {response.text}")]
                d = response.json()
                return [TextContent(type="text", text=(
                    f"Delegation {d['id']} {d['state'].upper()}.\n"
                    f"Your verdict: {d['verdict']}\n"
                    f"Parent owner unchanged: {d['parent_owner_session_id']} (you)."))]

            elif name == "delegate":
                import subprocess as _sp
                import sys as _sys
                from pathlib import Path as _Path

                # Delegating creates a child bound to a parent: a mutation, and
                # the parent must be THIS caller. Left to itself the `ats`
                # subprocess fell back to the shared pointer and recorded a
                # Codex controller's delegation under a Claude session
                # (74960483, 2026-10-08).
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]

                ats_bin = str(_Path(_sys.executable).parent / "ats")
                argv = [ats_bin, "delegate",
                        "--parent-session", active_session_id,
                        "--objective", arguments["objective"],
                        "--acceptance", arguments["acceptance"],
                        "--mode", arguments.get("mode", "READ_ONLY"),
                        "--worker", arguments.get("worker", "claude-code"),
                        "--lease-minutes", str(arguments.get("lease_minutes", 30))]
                if arguments.get("task"):
                    argv += ["--task", str(arguments["task"])]
                if arguments.get("repo"):
                    argv += ["--repo", arguments["repo"]]
                for pat in arguments.get("scope", []) or []:
                    argv += ["--scope", pat]

                lease = int(arguments.get("lease_minutes", 30))
                try:
                    proc = _sp.run(argv, capture_output=True, text=True,
                                   timeout=lease * 60 + 120)
                except _sp.TimeoutExpired:
                    return [TextContent(type="text",
                                        text="Delegation exceeded its lease and was abandoned. "
                                             "The child record stays open for you to reconcile.")]
                if proc.returncode != 0:
                    return [TextContent(type="text",
                                        text=f"Delegation refused:\n{proc.stderr.strip()}")]
                return [TextContent(
                    type="text",
                    text=(proc.stdout.strip() +
                          "\n\nYou still own the parent task. Verify the claims above "
                          "against the acceptance criteria before accepting them."))]

            elif name == "preflight":
                # Thin wrapper. Echo Brain owns the analysis so authority
                # ordering and evidence live in one place; ATS never decides a
                # disposition of its own.
                echo = os.environ.get("ECHO_BRAIN_URL", "http://localhost:8309")
                payload = {
                    "objective": arguments["objective"],
                    "requesting_worker": session_agent_label(),
                    "requesting_session": active_session_id or None,
                    "repo_root": arguments.get("repo_root", ""),
                    "tower_task_id": arguments.get("task_id"),
                    "operation_type": arguments.get("operation_type", "other"),
                    "declared_scope": arguments.get("scope", []),
                    "entities": arguments.get("entities", {}),
                }
                try:
                    r = await client.post(f"{echo}/api/preflight", json=payload, timeout=90)
                    r.raise_for_status()
                    d = r.json()
                except Exception as exc:  # noqa: BLE001
                    # Fail HONESTLY. An unavailable support service is unknown,
                    # never CLEAR — answering "go ahead" because the thing that
                    # would have warned you is down is the worst possible default.
                    return [TextContent(type="text", text=(
                        f"⚠ PREFLIGHT UNAVAILABLE ({type(exc).__name__}). This is NOT "
                        f"a CLEAR result: no history was checked. Echo Brain at {echo} "
                        f"did not answer. Proceed on your own judgement and operator "
                        f"rules, or retry."))]

                icon = {"CLEAR": "✅", "CAUTION": "⚠", "STRONG_WARNING": "⛔",
                        "INSUFFICIENT_EVIDENCE": "❔",
                        "ALREADY_COMPLETED": "🏁"}.get(d["disposition"], "•")
                lines = [f"{icon} {d['disposition']} — preflight {d['preflight_request_id']}",
                         "", f"  {d['recommended_next']}", ""]

                # LIVE TASK STATE, before any history. A closed task or one held
                # by another worker changes what the caller should do next more
                # than any amount of recall does, so it is not buried under the
                # evidence counts.
                ts = d.get("task_state") or None
                if ts:
                    lines += ["", f"  TOWER TASK #{ts.get('task_id')} "
                                  f"{ts.get('task_key') or ''}".rstrip(),
                              f"    status: {ts.get('status')}   gate: {ts.get('gate')}"
                              f"   priority: {ts.get('priority')}"]
                    if ts.get("is_closed"):
                        # The full verified_by is already in the recommendation
                        # above; repeating a 1KB JSON blob two lines later buries
                        # the rest of the block. Name the commit, point at it.
                        vb = ts.get("verified_by") or {}
                        commit = (vb.get("commit") if isinstance(vb, dict) else None)
                        lines.append(
                            f"    CLOSED — verified_by commit "
                            f"{str(commit)[:12] if commit else '(none recorded)'}"
                            f" (full evidence in the recommendation above)")
                    claim = ts.get("claim") or None
                    if claim and ts.get("claim_is_live"):
                        lines.append(f"    HELD BY: run {claim.get('run_id')} "
                                     f"({claim.get('state')}) {claim.get('executor')}, "
                                     f"lease until {claim.get('lease_expires_at')}")
                    if ts.get("recommendation"):
                        lines.append(f"    ruling: {ts['recommendation'][:200]}")
                    if ts.get("conflict_with_history"):
                        # Marker only. The full historical reading is already
                        # carried verbatim in the recommendation.
                        lines.append("    ⚠ live task state overrode the historical "
                                     "reading (see HISTORY ALSO SAYS above)")

                counts = d.get("evidence_by_authority") or {}
                if counts:
                    lines.append("  evidence by authority: " + ", ".join(
                        f"{k}={v}" for k, v in sorted(counts.items())))
                for label, key in (("OPERATOR RULINGS", "operator_decisions"),
                                   ("FAILED APPROACHES", "failed_approaches"),
                                   ("CHANGED SINCE", "change_since_evidence")):
                    items = d.get(key) or []
                    if items:
                        lines += ["", f"  {label}"]
                        for e in items[:4]:
                            lines.append(f"    [{e['authority_class']}] {e['citation']}")
                            if e.get("evidence_text"):
                                lines.append(f"        {e['evidence_text'][:160]}")
                if d.get("degraded_reason"):
                    lines += ["", f"  degraded: {d['degraded_reason']}"]
                lines += ["", "  Advisory. Nothing was changed; the decision is yours."]
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "task_brief":
                brief_session_id = load_session_id() or ""
                brief_headers = {}
                if brief_session_id:
                    brief_token = _capability_for(brief_session_id)
                    if brief_token:
                        brief_headers["X-ATS-Approval-Token"] = brief_token
                response = await client.post(
                    f"{SERVER_URL}/api/brief",
                    json={
                        "objective": arguments["objective"],
                        "repo_root": arguments.get("repo_root", ""),
                        "scope": arguments.get("scope", []),
                        "recall": arguments.get("recall", True),
                        "task_id": arguments.get("task_id"),
                        "resolve_task": arguments.get("resolve_task", True),
                        "session_id": brief_session_id,
                    },
                    headers=brief_headers,
                    timeout=30,
                )
                if response.status_code >= 400:
                    return [TextContent(type="text", text=(
                        "❌ Task brief refused: "
                        f"{_response_error_message(response)}"))]
                return [TextContent(type="text", text=response.json()["rendered"])]

            elif name == "delegation_status":
                did = arguments["delegation_id"]
                r = await client.get(f"{SERVER_URL}/api/delegations/{did}")
                if r.status_code != 200:
                    return [TextContent(type="text", text=f"❌ {r.text}")]
                d = r.json()

                async def _session(sid):
                    if not sid:
                        return None
                    sr = await client.get(f"{SERVER_URL}/api/sessions/{sid}")
                    return sr.json() if sr.status_code == 200 else None

                parent = await _session(d["parent_owner_session_id"])
                child = await _session(d.get("child_session_id"))
                eff = None
                if d.get("child_session_id"):
                    ar = await client.get(
                        f"{SERVER_URL}/api/authority/{d['child_session_id']}")
                    eff = ar.json() if ar.status_code == 200 else None

                def _line(label, sess):
                    if not sess:
                        return f"  {label}: (not found)"
                    return (f"  {label}: {sess['id']}\n"
                            f"      agent {sess['agent']}  status {sess['status']}  "
                            f"locks {sess.get('lock_count', '?')}")

                lines = [f"🔗 delegation {d['id']}",
                         f"   mode {d['mode']}   state {d['state']}",
                         f"   created {d['created_at']}   closed {d['closed_at'] or '-'}",
                         f"   lease expires {d['lease_expires_at']}", "",
                         _line("parent OWNER", parent),
                         _line("child       ", child)]
                if eff:
                    e, b = eff["effective_authority"], eff["base_authority"]
                    lines += ["", f"  child base authority     : edit={b['edit']} "
                                  f"commit={b['commit']} close={b['task_close']}",
                              f"  child EFFECTIVE authority: edit={e['edit']} "
                              f"commit={e['commit']} close={e['task_close']}"]
                    if eff.get("prohibitions"):
                        lines.append("  child may not: " + ", ".join(eff["prohibitions"]))
                if d.get("effective_verdict"):
                    sv = d.get("structured_verdict") or {}
                    lines += ["", f"  review verdict: {d['effective_verdict']}"
                                  f" (reported {d.get('verdict_code')})"]
                    if sv.get("mismatch"):
                        lines.append("  ⚠️ reported verdict differs from the items; the derived "
                                     "verdict above is the one that counts")
                    reviewed = sv.get("reviewed") or {}
                    if reviewed.get("head_sha"):
                        lines.append(f"  reviewed {reviewed.get('repo')} @ {reviewed['head_sha']}")
                    for item in sv.get("items") or []:
                        if item["status"] == "BLOCK":
                            lines.append(f"  BLOCK {item['item_id']} [{item['severity']}, "
                                         f"{item['claim_category']}] {item['citation'][:200]}")
                    if sv.get("reason"):
                        lines.append("  reason: " + sv["reason"][:300])
                if d.get("result_summary"):
                    lines += ["", "  result: " + d["result_summary"][:400]]
                if d.get("verdict"):
                    lines += ["", "  owner verdict: " + d["verdict"][:400]]
                lines += ["", "  Ownership never moved: the parent above owns the task."]
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "ats_version":
                from ai_team_sync.build_info import identity, summary_line
                mine = identity("ats-mcp")
                rest: dict | None = None
                try:
                    r = await client.get(f"{SERVER_URL}/api/version", timeout=5)
                    rest = r.json() if r.status_code == 200 else None
                except Exception:
                    rest = None

                lines = ["🏷  ATS build identity", "", "  " + summary_line(mine)]
                if rest:
                    lines.append("  " + summary_line(rest))
                    if rest.get("commit") != mine.get("commit"):
                        lines += ["", ("  ⚠ SKEW: this MCP process and the REST service are on "
                                       "DIFFERENT commits. Your tool catalog was fixed when this "
                                       "session started; restart your client session to pick up a "
                                       "newer deploy. Do not conclude a feature is missing.")]
                    else:
                        lines.append("\n  MCP and REST agree.")
                else:
                    lines.append("  ats-rest: unreachable (could not compare)")
                lines += ["", "  tools in this catalog: " + str(len(await list_tools()))]
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "my_authority":
                args = arguments or {}
                sid = (args.get("session_id") or "").strip()
                label = (args.get("worker") or "").strip()
                if not sid and not label:
                    sid = active_session_id or ""

                # A session id can be answered with EFFECTIVE authority, because
                # the server knows whether that session is a delegated child.
                # A bare worker name can only be answered with base authority.
                if sid:
                    resp = await client.get(f"{SERVER_URL}/api/authority/{sid}")
                    if resp.status_code == 200:
                        a = resp.json()
                        base, eff = a["base_authority"], a["effective_authority"]
                        d = a.get("delegation")
                        lines = [f"🪪 session {a['session_id']}",
                                 f"   agent {a['agent']}  →  worker '{a['worker']}'", ""]
                        if d:
                            lines += [f"  delegation : {d['delegation_id']}",
                                      f"  mode       : {d['mode']} ({d['state']})",
                                      f"  parent owner: {d['parent_owner_session_id']}", ""]
                        def _fmt(x):
                            return (f"edit={x['edit']} commit={x['commit']} "
                                    f"close={x['task_close']}")
                        lines += [f"  base authority     : {_fmt(base)}",
                                  f"  EFFECTIVE authority: {_fmt(eff)}"]
                        if a.get("narrowed"):
                            lines += ["", "  ⚠ NARROWED by the delegation mode. The effective "
                                          "row is what applies; base is what this worker could "
                                          "do outside this delegation."]
                        if a.get("prohibitions"):
                            lines += ["", "  you may not: " + ", ".join(a["prohibitions"])]
                        lines += ["", "  capabilities: " + ", ".join(a["capabilities"])]
                        return [TextContent(type="text", text="\n".join(lines))]

                label = label or detect_agent()
                response = await client.get(f"{SERVER_URL}/api/workers/{label}")
                response.raise_for_status()
                w = response.json()
                auth = w["authority"]
                edit = {"none": "NO — read-only", "claimed_scope": "yes, inside a claimed scope"}.get(
                    auth["edit"], auth["edit"])
                close = {"no": "NO", "yes": "yes",
                         "conditional": "only against satisfied acceptance evidence"}.get(
                    auth["task_close"], auth["task_close"])
                cap = w["concurrency"]
                lines = [
                    f"🪪 {label}  →  worker '{w['worker']}'  ({w['cost_class']})",
                    "",
                    f"  edit files : {edit}",
                    f"  commit     : {'yes' if auth['commit'] else 'NO'}",
                    f"  close work : {close}",
                    f"  concurrency: {cap if cap is not None else 'uncapped'}",
                    "",
                    "  capabilities: " + ", ".join(w["capabilities"]),
                ]
                if auth["edit"] == "none":
                    lines += ["", ("  A read-only worker registers UNSCOPED and attaches findings. "
                                   "Claiming scope is refused by the server, not by your client.")]
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "team_status":
                response = await client.get(
                    f"{SERVER_URL}/api/sessions",
                    params={"status": "active"},
                )
                response.raise_for_status()
                sessions = response.json()

                if not sessions:
                    return [TextContent(type="text", text="✅ No active sessions. Team is available.")]

                stale_n = sum(1 for s in sessions if s.get("is_stale"))
                header = f"👥 {len(sessions)} active session(s)"
                if stale_n:
                    header += f" — ⚠ {stale_n} look STALE (idle/ghost; their scope is NOT a live blocker)"
                msg = header + ":\n\n"
                for s in sessions:
                    scope = ", ".join(s["scope"]) if s["scope"] else "no scope"
                    idle = s.get("idle_seconds")
                    idle_txt = f"{int(idle // 60)}m" if isinstance(idle, (int, float)) else "?"
                    if s.get("is_stale"):
                        tag = (f"  ⚠ STALE (idle {idle_txt} — likely a ghost; treat its scope as "
                               f"non-blocking. Reap its locks via delete_lock(lock_id), or it "
                               f"auto-completes on the reaper's next sweep)")
                    else:
                        tag = f"  (active, idle {idle_txt})"
                    msg += (f"• {s['agent']} · session {s['id']} "
                            f"(operator {s['developer']}){tag}\n")
                    msg += f"  Scope: {scope}\n"
                    msg += f"  Branch: {s['branch']}\n"
                    msg += f"  Description: {s['description']}\n"
                    msg += f"  Locks: {s['lock_count']}  Decisions: {s['decision_count']}\n"
                    # Scope alone has always been printed as though it were the
                    # claim. For a session resurrected without some of its lanes
                    # that reads as authority it does not have, so name the gap
                    # here rather than letting "Scope: src/**  Locks: 0" be read
                    # as a live claim (#2760).
                    lost = s.get("locks_not_restored") or []
                    if lost:
                        shown = ", ".join(lost[:5]) + ("…" if len(lost) > 5 else "")
                        msg += (f"  ⚠ NOT restored after resurrection ({len(lost)}): {shown}"
                                f" — declared in scope, NOT held. Not a blocker for others;"
                                f" this session must re-take them.\n")
                    unc = s.get("uncommitted_in_scope") or []
                    if unc:
                        shown = ", ".join(unc[:5]) + ("…" if len(unc) > 5 else "")
                        msg += f"  ✎ Uncommitted in scope ({len(unc)}): {shown}\n"
                    msg += "\n"

                msg += await _recent_restarts_block(client)
                return [TextContent(type="text", text=msg)]

            elif name == "complete_session":
                summary = arguments["summary"]
                handoff = arguments.get("handoff")
                explicit_id = (arguments.get("session_id") or "").strip()

                # WHICH row, decided before anything is mutated. An explicit id is
                # authoritative; the pointer is a compatibility path. A pointer that
                # speaks for THIS caller and disagrees is a refusal, not a tiebreak
                # — guessing which of two live sessions was meant is exactly the
                # 2026-09-11 wrong-session completion.
                pointer_id, pointer_source = resolve_identity()
                default_pointer_id = pointer_id
                # A subagent's own session (#3677): completing it never clears
                # or moves the Claude session's pointer, which is its parent's.
                agent_own_session = _caller_agent_session()
                # This process's in-process identity is the SET of sessions it
                # opened (#3593). Naming one of them is not a disagreement with
                # another of them -- no guessing is involved -- so it is that
                # session's own pointer. Any other explicit id still meets the
                # conflict rule below against this process's default session.
                # The same holds for a session whose capability this client's
                # private keyring holds (e.g. after an MCP restart): possession
                # of its own capability, never the pointer, makes it ours.
                if explicit_id and explicit_id in _tokens():
                    pointer_id, pointer_source = explicit_id, "in_process"
                elif explicit_id and _holds_capability(explicit_id):
                    pointer_id, pointer_source = explicit_id, "in_process"

                # ORDER MATTERS, and a live canary is what taught us so. The
                # pointer-conflict rule used to run first, so naming a
                # nonexistent id, or another worker's id, was refused with a
                # CONFLICT message whose remedy reads "clear/point the pointer at
                # <that id> and retry" — advice that is wrong for a missing
                # session and actively dangerous for someone else's, since
                # following it would enable the very completion we forbid.
                # Existence and ownership are the more fundamental facts, so they
                # are settled first and the conflict rule speaks only about a row
                # the caller could legitimately complete.
                if explicit_id:
                    try:
                        rr = await client.get(f"{SERVER_URL}/api/sessions/{explicit_id}")
                        row = rr.json() if rr.status_code == 200 else None
                    except Exception:  # noqa: BLE001
                        row = None

                    deleg_child = await _delegation_child(client)
                    refusal = ownership_refusal(explicit_id, row,
                                                session_agent_label(),
                                                delegation_child_id=deleg_child)
                    if refusal:
                        return [TextContent(type="text", text=f"❌ {refusal}")]

                    live = None
                    if pointer_id and pointer_id != explicit_id:
                        try:
                            pr = await client.get(
                                f"{SERVER_URL}/api/sessions/{pointer_id}")
                            live = (pr.status_code == 200
                                    and pr.json().get("status") == "active")
                        except Exception:  # noqa: BLE001 — unknown stays LIVE
                            live = None

                    target = resolve_completion_target(
                        explicit_id=explicit_id, pointer_id=pointer_id,
                        pointer_source=pointer_source,
                        pointer_names_live_session=live)
                    if not target.ok:
                        return [TextContent(type="text", text=f"❌ {target.refusal}")]
                else:
                    # Legacy path: the pointer IS the candidate, so its own
                    # safety rule (never the shared file) must settle first.
                    target = resolve_completion_target(
                        explicit_id=None, pointer_id=pointer_id,
                        pointer_source=pointer_source)
                    if not target.ok:
                        return [TextContent(type="text", text=f"❌ {target.refusal}")]
                    try:
                        rr = await client.get(
                            f"{SERVER_URL}/api/sessions/{target.session_id}")
                        row = rr.json() if rr.status_code == 200 else None
                    except Exception:  # noqa: BLE001
                        row = None
                    refusal = ownership_refusal(
                        target.session_id, row, session_agent_label(),
                        delegation_child_id=await _delegation_child(client))
                    if refusal:
                        return [TextContent(type="text", text=f"❌ {refusal}")]

                prior_status = (row or {}).get("status")
                if prior_status in ("completed", "cancelled"):
                    # Terminal already. Re-PATCHing would re-stamp completed_at and
                    # re-emit the completion event to the memory clerk, inventing a
                    # second closure of one session. Report, mutate nothing.
                    return [TextContent(type="text", text=(
                        f"ℹ️  Session {target.session_id} is already {prior_status} "
                        f"(completed_at {(row or {}).get('completed_at')}). Nothing "
                        f"was changed.\n\n  existing summary: "
                        f"{((row or {}).get('summary') or '')[:300]}"))]

                if (handoff and target.session_id != active_session_id
                        and not _holds_capability(target.session_id)):
                    return [TextContent(type="text", text=(
                        "❌ A handoff must come from one of this caller context's own sessions."))]
                token = _capability_for(target.session_id)
                if not token:
                    return [TextContent(type="text", text=_missing_capability("completion", target.session_id))]
                headers = {"X-ATS-Approval-Token": token}
                response = await client.patch(
                    f"{SERVER_URL}/api/sessions/{target.session_id}",
                    json={"status": "completed", "summary": summary,
                          "handoff": handoff}, headers=headers,
                )
                if response.status_code >= 400:
                    _note_capability_refusal(target.session_id, response)
                    return [TextContent(type="text", text=(
                        f"❌ Completion refused for {target.session_id}: "
                        f"HTTP {response.status_code} {response.text[:400]}"))]
                after = response.json()

                lines = [
                    "✅ Session completed",
                    "",
                    f"  session    : {after.get('id')}",
                    f"  agent      : {after.get('agent')}",
                    f"  status     : {prior_status} → {after.get('status')}",
                    f"  completed  : {after.get('completed_at')}",
                    f"  targeted by: {target.source}",
                ]
                if target.conflict:
                    lines += ["", f"  ⚠ {target.conflict}"]
                from ai_team_sync.delegation import completion_locks_line
                locks_line = completion_locks_line(after.get("lock_handoff"),
                                                   released="All locks released.")
                lines += ["", f"  Summary: {summary}", "",
                          f"  {locks_line} Team has been notified."]

                # The capability is KEPT, in memory and in this client's file: a
                # completed sender may still readdress its unread direct message
                # after turnover (routers/messages.readdress_message). The
                # session only stops being the default while another open
                # session of this process remains (#3593).
                was_default = target.session_id == _default_session_id()
                held = was_default or target.session_id in _tokens()
                next_default = _retire_in_process(target.session_id) if held else None
                if next_default == target.session_id:
                    next_default = None
                # Completed, as this process's own result shows: the entry is
                # now evictable, and is never made open again.
                warning = _record_capability_state(target.session_id, "completed")
                if warning:
                    lines += ["", f"  ⚠ {warning}"]

                # Only drop the pointer when it was OUR session; clearing it after
                # completing some other row would strand this process's own id.
                # A subagent completing the session it started leaves both the
                # client pointer (its parent's) and its own agent pointer alone:
                # the agent pointer keeps naming the completed row, so a later
                # call from that subagent is refused there instead of silently
                # acting as the parent's session (#3677).
                if agent_own_session and target.session_id == agent_own_session:
                    pass
                elif not explicit_id or explicit_id == default_pointer_id:
                    clear_session_id()
                    # Another session this process opened is still live: it is
                    # now the default, so point this client's pointer at it
                    # rather than at the row just completed.
                    if was_default and next_default:
                        save_session_id(next_default)
                        lines += ["", f"  This process's default session is now {next_default}."]
                return [TextContent(type="text", text="\n".join(lines))]

            elif name == "log_decision":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session. Start a session first.")]

                title = arguments["title"]
                chosen = arguments["chosen"]
                rejected = arguments.get("rejected", "")
                reasoning = arguments["reasoning"]
                recipient_id = arguments.get("recipient_session_id")
                # #2910: an explicit ticket binding, validated here so a malformed
                # value is refused rather than silently dropped. The server derives
                # the session's ticket when none is given and refuses (409) one
                # that contradicts it; neither case writes a partial row.
                decision_ticket = arguments.get("ticket_id")
                if decision_ticket is not None and (
                        type(decision_ticket) is not int or decision_ticket < 1):
                    return [TextContent(type="text", text=(
                        f"❌ Decision NOT logged: ticket_id must be a positive integer, "
                        f"got {decision_ticket!r}"))]
                headers = {}
                if recipient_id:
                    token = _capability_for(active_session_id)
                    if not token:
                        return [TextContent(type="text", text=_missing_capability("addressed decision", active_session_id))]
                    headers["X-ATS-Approval-Token"] = token

                payload = {
                    "session_id": active_session_id,
                    "recipient_session_id": recipient_id,
                    "title": title,
                    "chosen": chosen,
                    "rejected": rejected,
                    "reasoning": reasoning,
                    "files": [],
                }
                if decision_ticket is not None:
                    payload["ticket_id"] = decision_ticket
                response = await client.post(
                    f"{SERVER_URL}/api/decisions", json=payload, headers=headers,
                )
                if response.status_code in (409, 422):
                    try:
                        why = response.json().get("detail")
                    except ValueError:
                        why = response.text[:300]
                    return [TextContent(type="text", text=(
                        f"❌ Decision NOT logged (HTTP {response.status_code}): {why}"))]
                response.raise_for_status()
                stored_ticket = response.json().get("ticket_id")

                msg = f"✅ Decision logged!\n\n"
                msg += f"Title: {title}\n"
                msg += f"Chosen: {chosen}\n"
                if rejected:
                    msg += f"Rejected: {rejected}\n"
                msg += f"Reasoning: {reasoning}\n"
                if stored_ticket is not None:
                    msg += f"Ticket: #{stored_ticket}\n"
                msg += "\nTeam can view this decision in session history."

                return [TextContent(type="text", text=msg)]

            # NEW TOOLS - Phase 1 (Critical)

            elif name == "pause_session":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session to pause.")]

                token = _capability_for(active_session_id)
                if not token:
                    return [TextContent(type="text", text=_missing_capability("pause", active_session_id))]

                response = await client.patch(
                    f"{SERVER_URL}/api/sessions/{active_session_id}",
                    json={"status": "paused"},
                    headers={"X-ATS-Approval-Token": token},
                )
                _note_capability_refusal(active_session_id, response)
                response.raise_for_status()
                data = response.json()

                msg = f"⏸️ Session paused!\n\n"
                msg += f"Session ID: {data['id']}\n"
                msg += f"Locks: {data['lock_count']} (retained)\n\n"
                msg += "Use resume_session to continue work."

                return [TextContent(type="text", text=msg)]

            elif name == "resume_session":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No session to resume.")]

                token = _capability_for(active_session_id)
                if not token:
                    return [TextContent(type="text", text=_missing_capability("resume", active_session_id))]

                response = await client.patch(
                    f"{SERVER_URL}/api/sessions/{active_session_id}",
                    json={"status": "active"},
                    headers={"X-ATS-Approval-Token": token},
                )
                _note_capability_refusal(active_session_id, response)
                response.raise_for_status()
                data = response.json()

                msg = f"▶️ Session resumed!\n\n"
                msg += f"Session ID: {data['id']}\n"
                msg += f"Scope: {', '.join(data['scope'])}\n"
                msg += f"Locks: {data['lock_count']}\n"

                return [TextContent(type="text", text=msg)]

            elif name == "get_session_details":
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session.")]

                response = await client.get(
                    f"{SERVER_URL}/api/sessions/{active_session_id}",
                )
                response.raise_for_status()
                data = response.json()

                scope = ", ".join(data["scope"]) if data["scope"] else "no scope"

                msg = f"📊 Session Details\n\n"
                msg += f"ID: {data['id']}\n"
                msg += f"Developer: {data['developer']}\n"
                msg += f"Agent: {data['agent']}\n"
                msg += f"Status: {data['status']}\n"
                msg += f"Branch: {data['branch']}\n"
                msg += f"Scope: {scope}\n"
                if data.get("ticket_id") is not None:
                    msg += f"Ticket: #{data['ticket_id']}\n"
                msg += f"Description: {data['description']}\n\n"
                msg += f"📈 Activity:\n"
                msg += f"  Locks: {data['lock_count']}\n"
                msg += f"  Decisions: {data['decision_count']}\n"
                msg += f"  Commits: {data['commit_count']}\n\n"
                msg += f"Started: {data['started_at']}\n"

                if data.get("summary"):
                    msg += f"Summary: {data['summary']}\n"

                return [TextContent(type="text", text=msg)]

            elif name == "check_my_override_requests":
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session.")]

                response = await client.get(
                    f"{SERVER_URL}/api/override-requests",
                    params={"session_id": active_session_id},
                )
                response.raise_for_status()
                requests = response.json()

                # Filter to only requests FROM this session (as requester)
                my_requests = [r for r in requests if r["requester_session_id"] == active_session_id]

                if not my_requests:
                    return [TextContent(type="text", text="✅ No override requests sent.")]

                msg = f"📤 {len(my_requests)} override request(s) you've sent:\n\n"
                for req in my_requests:
                    status_icon = {"pending": "⏳", "approved": "✅", "denied": "❌", "expired": "⌛"}
                    icon = status_icon.get(req["status"], "?")

                    msg += f"{icon} Request ID: {req['id']}\n"
                    msg += (f"   To: {req.get('owner_agent') or 'unknown agent'} "
                            f"(session {req['owner_session_id']}, "
                            f"operator {req['owner_developer']})\n")
                    msg += f"   Pattern: {req['conflicting_pattern']}\n"
                    msg += f"   Status: {req['status']}\n"

                    if req.get("response_message"):
                        msg += f"   Response: {req['response_message']}\n"

                    if req["status"] == "expired":
                        msg += ("   ⌛ Expired unanswered. If the lock is ADVISORY: proceed with a "
                                "tightly-scoped change + log_decision; or re-file request_override "
                                "if the holder is now active. Operator escalation = last resort.\n")

                    msg += "\n"

                return [TextContent(type="text", text=msg)]

            # NEW TOOLS - Phase 2 (High value)

            elif name == "check_git_changes":
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session.")]

                response = await client.get(
                    f"{SERVER_URL}/api/git/session/{active_session_id}/changes",
                )
                response.raise_for_status()
                data = response.json()

                # SessionChangesResponse returns uncommitted_files/
                # files_by_pattern/total_files. This read files_in_scope and
                # files_out_of_scope, which the endpoint has never sent, so
                # both were always [] and the tool always said "no changes" --
                # the same wiring mismatch already fixed once for
                # pre_commit_check (tests/test_mcp_pre_commit_check.py).
                # The endpoint filters BY scope, so there is no out-of-scope
                # list to render; the branch that claimed to show one is gone
                # rather than left reading a key nobody sends.
                in_scope = data.get("uncommitted_files", [])

                if not in_scope:
                    return [TextContent(type="text", text="✅ No uncommitted changes.")]

                msg = f"📝 {len(in_scope)} uncommitted file(s) in your scope:\n\n"
                for path in in_scope[:20]:  # Limit display
                    msg += f"  {path}\n"

                if len(in_scope) > 20:
                    msg += f"  ... and {len(in_scope) - 20} more\n"
                msg += "\n💡 Commit or stash before your session is reaped.\n"

                return [TextContent(type="text", text=msg)]

            elif name == "list_all_locks":
                response = await client.get(f"{SERVER_URL}/api/locks")
                response.raise_for_status()
                locks = response.json()

                if not locks:
                    return [TextContent(type="text", text="✅ No active locks.")]

                msg = f"🔒 {len(locks)} active lock(s):\n\n"
                for lock in locks:
                    mode_icon = "⛔" if lock["mode"] == "exclusive" else "⚠️"
                    msg += f"{mode_icon} {lock['pattern']} ({lock['mode']})\n"
                    msg += (f"   Holder: {lock.get('agent') or 'unknown agent'} "
                            f"(session {lock.get('session_id') or '?'})\n"
                            f"   Operator: {lock.get('developer', 'unknown')}\n")
                    # Surface the lock id so a stale/ghost lock is reapable via
                    # delete_lock(lock_id) without completing its (dead) session.
                    msg += f"   Lock ID: {lock['id']}  (reap: delete_lock)\n"
                    msg += f"   Expires: {lock['expires_at']}\n\n"

                return [TextContent(type="text", text=msg)]

            # NEW TOOLS - Phase 3 (Nice to have)

            elif name == "ticket_lifecycle":
                from ai_team_sync import lifecycle as lc
                params = {"work_item": arguments["work_item"]} if arguments.get("work_item") else {}
                response = await client.get(
                    f"{SERVER_URL}/api/tickets/{int(arguments['ticket_id'])}/lifecycle", params=params)
                if response.status_code != 200:
                    return [TextContent(type="text", text=f"❌ HTTP {response.status_code}: {response.text[:500]}")]
                return [TextContent(type="text", text=lc.format_lifecycle(response.json()))]
            elif name == "record_lifecycle":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                token = _capability_for(active_session_id)
                if not token:
                    return [TextContent(type="text", text=_missing_capability(name, active_session_id))]
                body = {k: arguments[k] for k in (
                    "state", "work_item", "evidence", "revisions", "responsible_session_id",
                    "responsible", "operator_ruling_id", "restart_ids", "message_id",
                    "delegation_id") if arguments.get(k) not in (None, "", [])}
                body["session_id"] = active_session_id
                response = await client.post(
                    f"{SERVER_URL}/api/tickets/{int(arguments['ticket_id'])}/lifecycle",
                    json=body, headers={"X-ATS-Approval-Token": token})
                if response.status_code == 201:
                    e = response.json()
                    return [TextContent(type="text", text=(
                        f"✅ Recorded {e['label']} for ticket #{e['ticket_id']} work item "
                        f"{e.get('work_item')} ({e.get('source')}, {e.get('at')})."))]
                try:
                    detail = response.json().get("detail")
                except (ValueError, AttributeError):
                    detail = response.text
                if isinstance(detail, dict):
                    detail = f"{detail.get('error')}: {detail.get('message')}"
                return [TextContent(type="text", text=f"❌ Not recorded (HTTP {response.status_code}): {str(detail)[:500]}")]
            elif name == "get_decision_history":
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session.")]

                params = {"limit": arguments.get("limit", 30)}
                if arguments.get("session_only"):
                    params["session_id"] = active_session_id
                elif arguments.get("ticket_id"):
                    params["ticket_id"] = arguments["ticket_id"]
                elif arguments.get("repo_root"):
                    params["repo_root"] = arguments["repo_root"]
                elif not arguments.get("team_wide"):
                    current = await client.get(
                        f"{SERVER_URL}/api/sessions/{active_session_id}")
                    if current.status_code == 200:
                        current_row = current.json()
                        if current_row.get("ticket_id") is not None:
                            params["ticket_id"] = current_row["ticket_id"]
                        elif current_row.get("repo_root"):
                            params["repo_root"] = current_row["repo_root"]
                if arguments.get("since"):
                    params["since"] = arguments["since"]
                response = await client.get(
                    f"{SERVER_URL}/api/decisions",
                    params=params,
                )
                response.raise_for_status()
                decisions = response.json()

                if not decisions:
                    return [TextContent(type="text", text="✅ No decisions logged yet.")]

                msg = f"📚 {len(decisions)} decision(s):\n\n"
                for d in decisions:
                    msg += f"**{d['title']}**\n"
                    msg += f"  Session: {d['session_id']}\n"
                    if d.get("ticket_id") is not None:
                        msg += f"  Ticket: #{d['ticket_id']}\n"
                    msg += f"  Chose: {d['chosen']}\n"
                    if d.get("rejected"):
                        msg += f"  Rejected: {d['rejected']}\n"
                    msg += f"  Reasoning: {d['reasoning']}\n"
                    msg += f"  Logged: {d['created_at']}\n\n"

                return [TextContent(type="text", text=msg)]

            elif name == "pre_commit_check":
                paths = arguments["paths"]

                # NOTE: the endpoint field is `staged_files` (NOT `paths`) and it
                # returns `blocking_locks`/`advisory_locks` with a `file` key. The old
                # code sent `paths` and read `blocked`/`warned`, so the argument was
                # silently dropped (server auto-detected staged files from ITS OWN cwd)
                # and the response never parsed — the tool always said "clear". Fixed.
                response = await client.post(
                    f"{SERVER_URL}/api/git/pre-commit-check",
                    json={"staged_files": paths,
                          "repo_root": arguments.get("repo_root", ""),
                          # Our own locks are not a reason we cannot commit
                          # (#2757); the server validates this against the
                          # requesting OS account before honouring it.
                          "session_id": load_session_id() or ""},
                )
                response.raise_for_status()
                data = response.json()

                blocked = data.get("blocking_locks", [])
                warned = data.get("advisory_locks", [])

                if not blocked and not warned:
                    return [TextContent(type="text", text="✅ All files clear for commit.")]

                msg = ""

                # The agent and session are the identity. One human runs many
                # agents, so the developer name alone cannot say whose lock this
                # is -- it stays as display, behind the identity (#2757).
                def _held_by(f: dict) -> str:
                    agent = f.get("agent") or "unknown agent"
                    sid = f.get("session_id") or ""
                    who = f"{agent} (session {sid})" if sid else agent
                    return f"{who}, developer {f['developer']}"

                if blocked:
                    msg += f"⛔ {len(blocked)} file(s) BLOCKED by exclusive locks:\n\n"
                    for f in blocked:
                        msg += f"  {f['file']}\n"
                        msg += f"    Locked by: {_held_by(f)} (pattern: {f['pattern']})\n"
                    msg += "\n❌ Commit will be blocked. Resolve conflicts first.\n\n"

                if warned:
                    msg += f"⚠️ {len(warned)} file(s) have advisory locks:\n\n"
                    for f in warned:
                        msg += f"  {f['file']}\n"
                        msg += f"    Locked by: {_held_by(f)} (pattern: {f['pattern']})\n"
                    msg += "\n💡 Commit allowed but coordinate with team.\n"

                # Carried from the server rather than restated, so there is one
                # wording for "this verdict may include your own locks".
                if data.get("caller_identity_unresolved"):
                    note = next((w for w in data.get("warnings", [])
                                 if w.startswith("caller identity unresolved")), "")
                    if note:
                        msg += f"\n⚠️ {note}\n"

                return [TextContent(type="text", text=msg)]

            # NEW TOOLS - Phase 4 (Polish)

            elif name == "delete_lock":
                lock_id = arguments["lock_id"]

                # Name this session as the actor: the server lets a live session
                # drop its OWN lock only when the caller says who it is (#3581).
                # An identity the mutation rule refuses (e.g. the shared pointer)
                # is never named; the call then acts as before, reaping only
                # locks of sessions that are no longer live.
                actor = "" if await deny_mutation(client) else (active_session_id or "")
                # The lock's OWN session acts when this process holds that
                # session's capability (#3593): with several sessions held, the
                # most recently started one is not the owner of every lock.
                # Only a session whose capability is held can be named, so this
                # never reaches a lock this process could not release as its
                # owner. A named session_id is used exactly as given.
                if not named_session:
                    try:
                        lr = await client.get(f"{SERVER_URL}/api/locks")
                        owner = next((str(lk.get("session_id") or "") for lk in
                                      (lr.json() if lr.status_code == 200 else [])
                                      if str(lk.get("id")) == str(lock_id)), "")
                    except Exception:  # noqa: BLE001 — fall back to the default
                        owner = ""
                    if owner and owner != actor and _states().get(owner) is None \
                            and _holds_capability(owner):
                        actor = owner
                token = _capability_for(actor) if actor else ""
                response = await client.delete(
                    f"{SERVER_URL}/api/locks/{lock_id}",
                    params={"actor_session_id": actor},
                    headers={"X-ATS-Approval-Token": token} if token else {})
                response.raise_for_status()

                msg = f"🗑️ Lock deleted!\n\n"
                msg += f"Lock ID: {lock_id}\n\n"
                msg += "⚠️ Other team members have been notified."

                return [TextContent(type="text", text=msg)]

            elif name == "transfer_locks":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session to transfer locks from. Run start_session first, or pass session_id.")]
                token = _capability_for(active_session_id)
                if not token:
                    return [TextContent(type="text", text=_missing_capability("transfer_locks", active_session_id))]
                tr = await client.post(
                    f"{SERVER_URL}/api/locks/transfer",
                    json={"from_session_id": active_session_id,
                          "to_session_id": arguments["to_session_id"],
                          "patterns": list(arguments.get("patterns") or []),
                          "reason": arguments.get("reason", "")},
                    headers={"X-ATS-Approval-Token": token},
                )
                _note_capability_refusal(active_session_id, tr)
                if tr.status_code != 200:
                    try:
                        detail = tr.json().get("detail")
                    except ValueError:
                        detail = tr.text
                    why = detail.get("message") if isinstance(detail, dict) else detail
                    return [TextContent(type="text", text=(
                        f"❌ Transfer refused (HTTP {tr.status_code}): {why}\n"
                        "Nothing was changed: every lock is still held by the session that held it."))]
                out = tr.json()
                msg = (f"✅ {len(out['transferred'])} lock(s) transferred from "
                       f"{out['from_session_id']} to {out['to_session_id']}"
                       + (f" in {out['repo_root']}" if out.get("repo_root") else "")
                       + " (one transaction; no path was unclaimed).\n")
                for t in out["transferred"]:
                    msg += f"  • moved {t['pattern']} ({t['mode']})\n"
                for m in out["merged"]:
                    msg += f"  • merged {m['pattern']} ({m['mode']}): the receiver already held it\n"
                for r in out["retained"]:
                    msg += f"  • kept {r['pattern']} ({r['mode']}): {r['why']}; still the giver's\n"
                msg += "The giving session stays open with its remaining locks."
                return [TextContent(type="text", text=msg)]

            elif name == "extend_scope":
                refusal = await deny_mutation(client)
                if refusal:
                    return [TextContent(type="text", text=f"❌ {refusal}")]
                if not active_session_id:
                    return [TextContent(type="text", text="❌ No active session. Run start_session first.")]

                patterns = arguments["patterns"]
                mode = arguments.get("mode", "advisory")

                # Locks FIRST, scope second (#2756): the board must never declare
                # a pattern this session was refused. The old order patched the
                # merged scope, then announced "Scope extended" over refused locks.
                created, refused, held = [], [], []
                admission_line = ""
                for pat in patterns:
                    lr = await client.post(
                        f"{SERVER_URL}/api/locks",
                        json={"session_id": active_session_id, "pattern": pat,
                              "reason": "extend_scope", "mode": mode,
                              **({"admission": arguments["admission"]}
                                 if "admission" in arguments else {})},
                    )
                    if lr.status_code in (200, 201):
                        created.append(pat)
                        try:
                            admission_line = admission_line or format_admission(
                                (lr.json() or {}).get("admission"))
                        except ValueError:
                            pass
                        continue
                    # Any refusal is reported and the loop continues, so a lock
                    # already taken for an earlier pattern is never hidden by a
                    # later pattern's error.
                    try:
                        body = lr.json()
                        detail = body.get("detail") if isinstance(body, dict) else body
                    except ValueError:
                        detail = lr.text
                    # This session already holds the lane live (#2765): nothing
                    # to take, nothing to report as an error. The lane is locked,
                    # so it belongs in the declared scope like a new one.
                    if lr.status_code == 409 and isinstance(detail, dict) \
                            and detail.get("error") == "lane_already_held":
                        held.append((pat, detail))
                        continue
                    why = str((detail.get("message") if isinstance(detail, dict) else detail)
                              or "refused")[:300]
                    refused.append((pat, lr.status_code,
                                    why if lr.status_code == 409 else f"HTTP {lr.status_code}: {why}"))

                # Merge only what was locked into the declared scope, de-duped.
                sess = await client.get(f"{SERVER_URL}/api/sessions/{active_session_id}")
                sess.raise_for_status()
                sess_data = sess.json()
                current = sess_data.get("scope") or []
                merged = list(dict.fromkeys([*current, *created, *(p for p, _d in held)]))
                if created or merged != current:
                    patch_body: dict[str, Any] = {"scope": merged}
                    # Adoption variant (ats-sessionstart-orphan-adoption-p01): a
                    # session taking real locks must not keep the placeholder
                    # description — a working session with 'auto-registered on
                    # SessionStart' reads as an orphan on the board (observed
                    # 2026-07-02, agent 4f5c927a). Derive a minimal honest one.
                    # Same dead-equality bug as the adoption path above: this compared
                    # against a bare prefix the hook never writes, so a session that
                    # took real locks kept reading as an unclaimed orphan forever.
                    if is_autoregistered(sess_data.get("description")):
                        patch_body["description"] = derived_working_description(merged)
                    patch = await client.patch(
                        f"{SERVER_URL}/api/sessions/{active_session_id}",
                        json=patch_body,
                    )
                    patch.raise_for_status()

                if not refused and not created and held:
                    msg = "✅ Already held: no new lock needed.\n\n"
                elif not refused:
                    msg = f"✅ Scope extended (+{len(created)} {mode} lock(s)).\n\n"
                elif created or held:
                    msg = (f"⚠️ Scope PARTIALLY extended: +{len(created)} {mode} lock(s), "
                           f"{len(held)} already held, {len(refused)} refused.\n\n"
                           if held else
                           f"⚠️ Scope PARTIALLY extended: +{len(created)} {mode} lock(s), "
                           f"{len(refused)} refused.\n\n")
                else:
                    msg = "❌ Scope NOT extended: every requested lock was refused.\n\n"
                msg += "Now covering:\n" + ("\n".join(f"  • {p}" for p in merged) or "  (nothing)") + "\n"
                if admission_line:
                    msg += admission_line
                if held:
                    msg += "\nAlready held by this session (no new lock taken):\n"
                    for pat, d in held:
                        line = (f"  • {pat}: {d.get('mode')} lock {d.get('lock_id')}, "
                                f"expires {d.get('expires_at')}")
                        if d.get("mode") != mode:
                            line += (f" (you asked for {mode}; mode NOT changed. To change "
                                     f"it, delete_lock {d.get('lock_id')} then extend_scope again)")
                        msg += line + "\n"
                if refused:
                    msg += "\nRefused — not locked and not added to your scope:\n"
                    msg += "\n".join(f"  • {p}: {why}" for p, _code, why in refused) + "\n"
                    if any(code == 409 for _p, code, _why in refused):
                        msg += "Coordinate with the holder or request_override."
                return [TextContent(type="text", text=msg)]

            elif name == "get_override_request_details":
                request_id = arguments["request_id"]

                response = await client.get(
                    f"{SERVER_URL}/api/override-requests/{request_id}",
                )
                response.raise_for_status()
                data = response.json()

                status_icon = {"pending": "⏳", "approved": "✅", "denied": "❌", "expired": "⌛"}
                icon = status_icon.get(data["status"], "?")

                msg = f"{icon} Override Request Details\n\n"
                msg += f"ID: {data['id']}\n"
                msg += (f"From: {data.get('requester_agent') or 'unknown agent'} "
                        f"(session {data['requester_session_id']}, "
                        f"operator {data['requester_developer']})\n")
                msg += (f"To: {data.get('owner_agent') or 'unknown agent'} "
                        f"(session {data['owner_session_id']}, "
                        f"operator {data['owner_developer']})\n")
                msg += f"Pattern: {data['conflicting_pattern']}\n"
                msg += f"Status: {data['status']}\n\n"
                msg += f"Justification:\n{data['justification']}\n\n"
                msg += f"Created: {data['created_at']}\n"

                if data.get("responded_at"):
                    msg += f"Responded: {data['responded_at']}\n"
                    msg += f"Response: {data.get('response_message', 'No message')}\n"
                else:
                    msg += f"Expires: {data['expires_at']}\n"

                return [TextContent(type="text", text=msg)]

            else:
                return [TextContent(type="text", text=f"❌ Unknown tool: {name}")]

        except httpx.HTTPStatusError as e:
            error_text = f"❌ HTTP Error: {e.response.status_code}\n{e.response.text}"

            # Add helpful guidance for common errors
            if e.response.status_code == 404:
                error_text += "\n\n💡 Resource not found. Check IDs or session status."
            elif e.response.status_code == 409:
                error_text += "\n\n💡 Conflict detected. Use team_status to see active sessions."
            elif e.response.status_code == 410:
                error_text += "\n\n💡 Resource expired. Request has timed out."

            return [TextContent(type="text", text=error_text)]
        except Exception as e:
            return [TextContent(type="text", text=f"❌ Error: {str(e)}")]


def create_mcp_server() -> Server:
    """Create and return the MCP server instance."""
    return mcp_server


async def main():
    """Run the MCP server."""
    from mcp.server.stdio import stdio_server

    async with stdio_server() as (read_stream, write_stream):
        await mcp_server.run(
            read_stream,
            write_stream,
            mcp_server.create_initialization_options(),
        )


def run() -> None:
    """Sync console-script entry point — the `ats-mcp` script targets this.

    The entry point must be sync: pointing it at the async `main` makes the wrapper
    call it and discard the coroutine ('coroutine was never awaited', exit 1), so the
    stdio server never starts.
    """
    asyncio.run(main())


if __name__ == "__main__":
    run()
