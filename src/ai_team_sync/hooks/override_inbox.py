#!/usr/bin/env python3
"""UserPromptSubmit hook: surface pending override requests INTO the owner's turn.

The override handshake was the one coordination step that still needed active
attention: when another session calls request_override on YOUR lock, nothing pushed
that into your loop — you only saw it if you happened to call check_pending_requests,
or a human relayed the Slack/Telegram alert. Claude Code has no inbound interrupt
mid-session, but UserPromptSubmit fires at the start of every turn and its stdout is
injected into the agent's context. So this hook turns the last poll-only item into a
passive one: each turn, if requests are waiting on YOU, you're told — with the IDs to
respond_to_request.

Owner-only: shows requests where this session is the lock OWNER (incoming), not ones
you sent. ATS_SESSION_ID is an explicit ATS row id; ATS_SESSION is a client
session key and must resolve through its per-session pointer.

Wire (~/.claude/settings.json):
  "UserPromptSubmit": [{ "hooks": [{ "type": "command",
    "command": "<ats-venv>/bin/python -m ai_team_sync.hooks.override_inbox" }] }]

Always fail-OPEN and exit 0 (never block a prompt). No requests / server down / error
=> no output, exit 0.
"""
from __future__ import annotations

import os
import json
import sys
import uuid
from pathlib import Path

# Resolved through session_pointer so $ATS_STATE_DIR isolates a process
# that was launched with its own state directory (a delegated child). A
# hardcoded ~ path would reach into the parent's pointers regardless.
def _session_file() -> Path:
    try:
        from ai_team_sync import session_pointer as sp
        return sp.global_pointer_path()
    except Exception:
        return Path.home() / ".ats_session"


def _resolve_session_id(cid: str = "") -> str | None:
    sid = (os.environ.get("ATS_SESSION_ID") or "").strip()
    if sid:
        return sid
    if cid:
        from ai_team_sync import session_pointer as sp
        return sp.resolve_pointer(cid, allow_global=False)
    try:
        return _session_file().read_text().strip() or None
    except Exception:
        return None


def format_inbox(requests: list, session_id: str) -> str | None:
    """Render incoming pending override requests (this session as OWNER) into a
    one-block context note, or None if there are none. Pure — unit-testable."""
    incoming = [
        r for r in (requests or [])
        if r.get("owner_session_id") == session_id
        and str(r.get("status", "")).lower() == "pending"
    ]
    if not incoming:
        return None
    lines = [f"ATS: {len(incoming)} override request(s) awaiting YOUR response "
             f"(another session wants to work in a path you locked):"]
    for r in incoming:
        rid = str(r.get("id", ""))  # full id — paste-ready for respond_to_request
        who = r.get("requester_developer") or "unknown"
        pat = r.get("conflicting_pattern", "?")
        why = (r.get("justification") or "").strip()
        why = f" — {why[:80]}" if why else ""
        lines.append(f"  - [{rid}] {who} wants '{pat}'{why}")
    lines.append("Respond with respond_to_request (approve/deny), or ignore to let it "
                 "auto-expire (15m).")
    return "\n".join(lines)


SHOWN = 10


def shown_messages(rows: list[dict]) -> list[dict]:
    """The messages one notice prints: never-shown first, then oldest. Callers record a surface
    receipt for exactly these, never for a message the notice left out."""
    return sorted(rows, key=lambda r: bool(r.get("first_surfaced_at") or r.get("surface_count")))[:SHOWN]


def other_held_sessions(cid: str, primary: str) -> list[tuple[str, str]]:
    """(session id, capability) of the other open sessions this conversation itself holds. A
    conversation that started a second session still receives the first one's mail. Sessions
    registered for a subagent (a parent link or a subagent pointer) keep their own mail."""
    from ai_team_sync import session_pointer as sp
    try:
        subagents = sp.agent_pointer_sessions(cid)
        held = [sid for sid, entry in sp.capability_entries(cid).items()
                if sid != primary and sid not in subagents
                and entry["state"] == sp.CAP_OPEN and not entry["parent"]]
        pairs = [(sid, sp.load_approval_token(sid, cid)) for sid in held]
    except sp.CapabilityStoreError:
        return []
    return [(sid, token) for sid, token in pairs if token]


def format_message_inbox(rows: list[dict]) -> str | None:
    """One copy per prompt; no message disappears before explicit acknowledgement."""
    if not rows:
        return None
    from ai_team_sync.external_reviewer import inbox_body
    lines = [f"ATS: {len(rows)} message(s) addressed to this session:"]
    for row in shown_messages(rows):
        lines.append(f"- Message {row['id']} from {row['sender_agent']} "
                     f"(session {row['sender_session_id']}): {inbox_body(row)}")
    if len(rows) > SHOWN:
        lines.append(f"{len(rows) - SHOWN} more not shown; acknowledge these, then read message_inbox again.")
    lines.append("Acknowledge each after reading with ATS acknowledge_message; "
                 "the sender otherwise sees delivery as unconfirmed.")
    return "\n".join(lines)


def format_missing_capability(session_id: str) -> str:
    """A pre-capability client cannot read or acknowledge this exact inbox."""
    return (f"ATS inbox unavailable for session {session_id}: no saved session "
            "capability. At a safe pause, finish this ATS session, refresh the "
            "MCP client, and start a new ATS session. Ask senders to address the "
            "new session; old messages remain unacknowledged.")


def _surface_other_sessions(server: str, cid: str, primary: str, payload: dict) -> None:
    try:
        import httpx
        with httpx.Client(timeout=2) as client:
            for other, token in other_held_sessions(cid, primary):
                headers = {"X-ATS-Approval-Token": token}
                response = client.get(f"{server}/api/sessions/{other}/messages", headers=headers)
                rows = response.json() if response.status_code == 200 else []
                note = format_message_inbox(rows if isinstance(rows, list) else [])
                if not note:
                    continue
                print(f"ATS: also held by this conversation, session {other} "
                      f"(pass session_id={other} to read or acknowledge):\n{note}")
                sys.stdout.flush()
                surface_id = f"claude-prompt-{payload.get('turn_id') or payload.get('prompt_id') or uuid.uuid4()}"
                for row in shown_messages(rows):
                    client.post(f"{server}/api/messages/{row['id']}/surface",
                                json={"recipient_session_id": other, "channel": "claude_user_prompt_submit",
                                      "surface_id": surface_id}, headers=headers)
    except Exception:
        pass  # best-effort: a later prompt retries


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    cid = str(payload.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
              or os.environ.get("ATS_SESSION") or "")
    session_id = _resolve_session_id(cid)
    if not session_id:
        sys.exit(0)
    woken = False
    try:
        # #3966: a turn is starting, so the idle waiter of this session (hooks/inbox_wake) stands down;
        # mail that arrives during the turn is delivered by the turn-end hook.
        from ai_team_sync.hooks import inbox_wake
        inbox_wake.retire_waiter(session_id)
        woken = inbox_wake.WAKE_NOTE_MARK in str(payload.get("prompt") or "")
    except Exception:
        pass
    server = os.environ.get("ATS_SERVER_URL", "http://localhost:8400")
    try:
        import httpx
        with httpx.Client(timeout=2) as client:
            requests = client.get(
                f"{server}/api/override-requests",
                params={"session_id": session_id, "status": "pending"},
            ).json()
            from ai_team_sync import session_pointer as sp
            try:
                token = sp.load_approval_token(session_id, cid)
            except sp.CapabilityStoreError as exc:
                print(f"ATS: capability keyring refused ({exc}).", file=sys.stderr)
                token = ""
            messages = []
            missing_capability = False
            if token and woken:
                # #3966: this turn was started by the wake-up hook, which has just delivered the new
                # message. Reminders of older unacknowledged messages belong to the operator's own
                # prompts, not to every wake.
                pass
            elif token:
                response = client.get(
                    f"{server}/api/sessions/{session_id}/messages",
                    headers={"X-ATS-Approval-Token": token})
                if response.status_code == 200:
                    messages = response.json()
            else:
                response = client.get(f"{server}/api/sessions/{session_id}")
                missing_capability = (response.status_code == 200
                                      and response.json().get("status") == "active")
    except Exception:
        sys.exit(0)  # best-effort: never block the prompt
    note = format_inbox(requests if isinstance(requests, list) else [], session_id)
    if note:
        print(note)  # stdout -> injected into the agent's turn context
    message_note = format_message_inbox(messages if isinstance(messages, list) else [])
    if message_note:
        print(message_note)
        sys.stdout.flush()
        surface_id = f"claude-prompt-{payload.get('turn_id') or payload.get('prompt_id') or uuid.uuid4()}"
        try:
            import httpx
            with httpx.Client(timeout=2) as client:
                for row in shown_messages(messages):
                    client.post(
                        f"{server}/api/messages/{row['id']}/surface",
                        json={"recipient_session_id": session_id,
                              "channel": "claude_user_prompt_submit",
                              "surface_id": surface_id},
                        headers={"X-ATS-Approval-Token": token})
        except Exception:
            pass  # a later prompt retries; surfacing never fabricates receipt
    if missing_capability:
        print(format_missing_capability(session_id))
    if not woken:
        _surface_other_sessions(server, cid, session_id, payload)
    # #3774: the operator's Telegram answers to THIS session's own ask_operator questions.
    # Only a client holding this session's capability may read them (a forged or stale
    # ATS_SESSION_ID has no token), each question is read with its own delivery secret, and
    # an answer is acknowledged to Echo only after it was printed and flushed.
    if token:
        try:
            from ai_team_sync import operator_questions as oq
            oq.surface_for_prompt(session_id, token)
        except Exception:
            pass  # best-effort: an unacknowledged answer is shown again on the next prompt
    sys.exit(0)


if __name__ == "__main__":
    main()
