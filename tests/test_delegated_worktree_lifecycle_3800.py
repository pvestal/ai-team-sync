"""#3800: a delegated IMPLEMENT child finishes by itself.

Measured on the deployed 1033de7 with real Codex children (2026-12-10,
/opt/tower-evidence/ats_3800_delegated_worktree_lifecycle_2026_12_10/):

* the child's FIRST ATS MCP call answered "No active session" and its
  complete_session was refused for a missing capability, because only
  start_session installed the supervisor's capability into the caller;
* `ats session complete` and the MCP tool printed "locks released" for a child
  whose locks the server had just handed to its parent, and `ats delegate`
  printed nothing about a handoff the server had already done;
* a child that ran git from a script could not commit; one that ran `git add`
  and `git commit` directly could, from a linked worktree too. The packet now
  says which form to use.

The MCP tests drive the real tool implementation against the in-process app,
with the caller bound the way a real request binds it.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

import ai_team_sync.mcp.server as mcp
from ai_team_sync import cli
from ai_team_sync.delegation import completion_locks_line
from ai_team_sync.delegation_packet import IMPLEMENT_WORKING_RULES, build_child_packet
from ai_team_sync.mcp import caller_context as cc
from tests.test_delegated_start_session_adopts import (
    ROOT, _as_child, _bound_child, _rows, _wire)
from tests.test_hook_delivery_live import McpClient, live_ats  # noqa: F401

URL = "http://localhost:8400"
THREAD_A = "019a5f42-aaaa-7000-8000-00000000000a"
THREAD_B = "019a5f42-bbbb-7000-8000-00000000000b"


@pytest.fixture(autouse=True)
def _fresh_registry():
    cc.reset_context_registry_for_tests()
    yield
    cc.reset_context_registry_for_tests()


def _arrive(thread=THREAD_A):
    """The caller context a real request creates in a delegated MCP process:
    context_for_request builds it and binds the process to it, once."""
    context = cc.isolated_caller("codex:delegate", thread)
    cc._bind_delegated_process(context)
    return context


async def _call(context, name, arguments=None):
    with cc.bind_caller(context):
        return (await mcp.call_tool(name, arguments or {}))[0].text


async def _implement_child(transport, scope=("src/child.py",)):
    """Parent, IMPLEMENT delegation, and the lock-holding child row the
    supervisor registers. (delegation id, parent id, child id, child token)."""
    async with AsyncClient(transport=transport, base_url=URL) as c:
        parent = await c.post("/api/sessions", json={
            "developer": "tester", "agent": "claude-code:parent0", "scope": [],
            "repo_root": ROOT, "description": "parent", "auto_lock": False})
        assert parent.status_code == 201, parent.text
        deleg = await c.post("/api/delegations", json={
            "parent_session_id": parent.json()["id"], "delegated_worker": "codex",
            "mode": "IMPLEMENT", "objective": "edit", "acceptance": "done",
            "scope": list(scope)})
        assert deleg.status_code == 201, deleg.text
        child = await c.post("/api/sessions", json={
            "developer": "tester", "agent": "codex:delegate", "scope": list(scope),
            "repo_root": ROOT, "description": "delegated IMPLEMENT",
            "delegation_id": deleg.json()["id"]})
        assert child.status_code == 201, child.text
        return (deleg.json()["id"], parent.json()["id"], child.json()["id"],
                child.headers["X-ATS-Approval-Token"])


async def _locks_of(transport, session_id):
    async with AsyncClient(transport=transport, base_url=URL) as c:
        rows = (await c.get("/api/locks")).json()
    return sorted(row["pattern"] for row in rows if row["session_id"] == session_id)


async def _status(transport, session_id):
    return {row["id"]: row["status"] for row in await _rows(transport)}.get(session_id)


# --- the child acts as its delegated session from its first MCP call ---------

@pytest.mark.asyncio
async def test_first_call_of_the_delegated_caller_is_its_session(db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()

    first = await _call(context, "get_decision_history", {"limit": 3})

    assert "No active session" not in first
    assert context.default_session_id == child
    assert context.tokens == {child: token}


@pytest.mark.asyncio
async def test_child_completes_its_own_session_through_mcp_without_start_session(
        db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()

    done = await _call(context, "complete_session", {"summary": "child done"})

    assert "Session completed" in done, done
    assert await _status(transport, child) == "completed"


@pytest.mark.asyncio
async def test_implement_child_completion_says_where_its_locks_went(
        db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, parent, child, token = await _implement_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    assert await _locks_of(transport, child) == ["src/child.py"]
    context = _arrive()

    done = await _call(context, "complete_session", {"summary": "child done"})

    assert "Session completed" in done, done
    assert f"1 lock(s) handed to parent session {parent}" in done
    assert "All locks released" not in done
    assert await _locks_of(transport, parent) == ["src/child.py"]
    assert await _locks_of(transport, child) == []
    assert await _status(transport, parent) == "active"


@pytest.mark.asyncio
async def test_ordinary_completion_keeps_its_wording(db_engine, monkeypatch, tmp_path):
    _wire(monkeypatch, db_engine, tmp_path)
    context = cc.isolated_caller("codex", THREAD_A)          # not a delegated process
    started = await _call(context, "start_session", {
        "scope": [], "description": "an ordinary session", "repo_root": ROOT})
    assert "Session started" in started, started

    done = await _call(context, "complete_session", {"summary": "done"})

    assert "All locks released. Team has been notified." in done


@pytest.mark.asyncio
async def test_a_child_that_hands_nothing_over_is_told_why(db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)   # VERIFY child, no locks
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)

    done = await _call(_arrive(), "complete_session", {"summary": "review done"})

    assert "Session completed" in done
    assert "handed to parent session" not in done
    assert "Locks released" in done or "All locks released" in done


def test_real_stdio_child_finishes_itself_and_its_locks_reach_the_parent(
        live_ats, tmp_path):
    """The whole path a Codex IMPLEMENT child takes, with nothing simulated on
    the client side: a real ATS server, the supervisor's rows and capability
    file, and a real stdio MCP process that receives requests carrying a
    threadId as Codex sends them. No start_session, no parent action."""
    from pathlib import Path
    from ai_team_sync import session_pointer as sp

    url, http, base_env = live_ats
    root = str(tmp_path / "repo")
    parent = http.post("/api/sessions", json={
        "developer": "tester", "agent": "claude-code:parent0", "scope": [],
        "repo_root": root, "description": "parent", "auto_lock": False})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    deleg = http.post("/api/delegations", json={
        "parent_session_id": parent_id, "delegated_worker": "codex",
        "mode": "IMPLEMENT", "objective": "edit", "acceptance": "done",
        "scope": ["src/child.py"]})
    assert deleg.status_code == 201, deleg.text
    child = http.post("/api/sessions", json={
        "developer": "tester", "agent": "codex:delegate", "scope": ["src/child.py"],
        "repo_root": root, "description": "delegated IMPLEMENT",
        "delegation_id": deleg.json()["id"]})
    assert child.status_code == 201, child.text
    child_id, token = child.json()["id"], child.headers["X-ATS-Approval-Token"]

    state = tmp_path / "child-state"
    sp.save_delegated_capability(Path(state), child_id, token)
    env = dict(base_env, ATS_STATE_DIR=str(state), ATS_SERVER_URL=url,
               ATS_AGENT="codex:delegate", ATS_DELEGATION=deleg.json()["id"],
               ATS_SESSION_ID=child_id)
    for key in ("ATS_SESSION", "ATS_APPROVAL_TOKEN", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE"):
        env.pop(key, None)
    client = McpClient(env)

    def tool(name, arguments, thread=THREAD_A):
        result = client.request("tools/call", {
            "name": name, "arguments": arguments,
            "_meta": {"threadId": thread, "sessionId": "codex-host-3800"}})
        return "\n".join(part.get("text", "") for part in result["content"])

    try:
        first = tool("get_decision_history", {"limit": 3})
        intruder = tool("complete_session", {"summary": "not mine"}, thread=THREAD_B)
        done = tool("complete_session", {"summary": "child done"})
    finally:
        client.close()

    assert "No active session" not in first, first
    # A second client multiplexed into the delegated process is refused outright.
    assert "already bound to a different caller" in intruder, intruder
    assert "Session completed" in done, done
    assert f"1 lock(s) handed to parent session {parent_id}" in done, done
    rows = http.get("/api/locks").json()
    assert [(r["session_id"], r["pattern"]) for r in rows] == [(parent_id, "src/child.py")]
    assert http.get(f"/api/sessions/{child_id}").json()["status"] == "completed"
    assert http.get(f"/api/sessions/{parent_id}").json()["status"] == "active"


# --- and nobody else gets the process capability that way --------------------

@pytest.mark.asyncio
async def test_a_caller_the_process_is_not_bound_to_adopts_nothing(
        db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    never_arrived = cc.isolated_caller("codex:delegate", THREAD_A)

    first = await _call(never_arrived, "get_decision_history", {"limit": 3})
    done = await _call(never_arrived, "complete_session", {"summary": "x"})

    assert never_arrived.default_session_id is None and never_arrived.tokens == {}
    assert "Session completed" not in done
    assert await _status(transport, child) == "active"
    assert "No active session" in first


@pytest.mark.asyncio
async def test_a_second_caller_in_the_bound_process_adopts_nothing(
        db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    _arrive(THREAD_A)                                # the process is bound to A
    other = cc.isolated_caller("codex:delegate", THREAD_B)

    done = await _call(other, "complete_session", {"summary": "x"})

    assert other.default_session_id is None and other.tokens == {}
    assert "Session completed" not in done
    assert await _status(transport, child) == "active"
    with pytest.raises(cc.CallerContextError):       # and B can never be bound
        cc._bind_delegated_process(other)


@pytest.mark.asyncio
@pytest.mark.parametrize("handed", ["nothing", "wrong"])
async def test_without_the_real_capability_nothing_is_adopted(
        db_engine, monkeypatch, tmp_path, handed):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child,
              None if handed == "nothing" else "not-the-capability")
    context = _arrive()

    first = await _call(context, "get_decision_history", {"limit": 3})
    done = await _call(context, "complete_session", {"summary": "x"})

    assert "No active session" in first
    assert context.default_session_id is None and context.tokens == {}
    assert "Session completed" not in done
    assert await _status(transport, child) == "active"


@pytest.mark.asyncio
async def test_a_capability_for_another_session_is_not_adopted(
        db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    other_delegation, other_child, other_token = await _bound_child(transport)
    # The environment names this delegation's child; the file holds a real
    # capability, but for a different row.
    _as_child(monkeypatch, tmp_path, delegation_id, child, None)
    from pathlib import Path
    from ai_team_sync import session_pointer as sp
    sp.save_delegated_capability(Path(tmp_path), other_child, other_token)
    context = _arrive()

    await _call(context, "get_decision_history", {"limit": 3})

    assert context.default_session_id is None and context.tokens == {}


@pytest.mark.asyncio
async def test_a_completed_child_is_not_adopted_again(db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()
    assert "Session completed" in await _call(context, "complete_session", {"summary": "done"})
    assert context.states.get(child) == "completed"
    # Even with nothing left as this caller's default and the capability file
    # still on disk, the completed row is not installed a second time.
    context.default_session_id = None
    context.tokens.clear()

    later = await _call(context, "get_decision_history", {"limit": 3})

    assert context.default_session_id is None and context.tokens == {}
    assert "No active session" in later


@pytest.mark.asyncio
async def test_outside_a_delegated_process_nothing_changes(db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    from pathlib import Path
    from ai_team_sync import session_pointer as sp
    sp.save_delegated_capability(Path(tmp_path), child, token)   # file, but no ATS_DELEGATION
    monkeypatch.setenv("ATS_SESSION_ID", child)
    context = cc.isolated_caller("codex", THREAD_A)
    cc._bind_delegated_process(context)                           # no-op without the variable

    await _call(context, "get_decision_history", {"limit": 3})

    assert not cc.is_delegated_process_caller(context)
    assert context.tokens == {}


# --- what the clients say about the locks ------------------------------------

def test_completion_locks_line():
    assert completion_locks_line(None) == "Locks released."
    assert completion_locks_line(None, released="All locks released.") == "All locks released."
    handed = completion_locks_line({"parent_session_id": "P", "count": 2, "reason": ""})
    assert handed.startswith("2 lock(s) handed to parent session P")
    assert "released." in handed and not handed.startswith("Locks released")
    refused = completion_locks_line(
        {"parent_session_id": "P", "count": 0, "reason": "receiver_not_active"})
    assert refused == ("Locks released; none was handed to the delegation's parent "
                       "(receiver_not_active).")
    assert completion_locks_line({"parent_session_id": None, "count": 0, "reason": ""}) \
        == "Locks released; none was handed to the delegation's parent."
    # A count without a parent, or a non-integer count, never reads as a handoff.
    assert "handed to parent" not in completion_locks_line({"count": 3})
    assert "handed to parent" not in completion_locks_line(
        {"parent_session_id": "P", "count": True})


class _Reply:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _supervisor_sees(monkeypatch, child_status, locks):
    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            if url.endswith("/api/locks"):
                return _Reply(200, locks)
            return _Reply(200, {"id": "child", "status": child_status})

    monkeypatch.setattr(cli.httpx, "Client", _Client)
    return cli._already_handed_note(URL, "child", "parent")


def test_supervisor_reports_a_handoff_the_server_already_did(monkeypatch):
    note = _supervisor_sees(monkeypatch, "completed", [
        {"session_id": "parent", "pattern": "a.py",
         "reason": "[transferred from session child at 2026-12-10T19:27:25Z: ...]"},
        {"session_id": "parent", "pattern": "own.py", "reason": ""},
        {"session_id": "someone-else", "pattern": "b.py",
         "reason": "[transferred from session child at ...]"},
    ])
    assert note.startswith("1 lock(s) of the child are held by parent session parent")


def test_supervisor_does_not_call_unmarked_locks_released(monkeypatch):
    note = _supervisor_sees(monkeypatch, "completed", [
        {"session_id": "parent", "pattern": "own.py", "reason": ""}])
    assert note.startswith("note:") and "Check the parent's locks" in note
    assert "handed over when" not in note


def test_supervisor_says_nothing_for_a_child_that_is_still_live(monkeypatch):
    assert _supervisor_sees(monkeypatch, "active", []) == ""


# --- what the child is told ---------------------------------------------------

def _packet(mode):
    return build_child_packet(
        mode=mode, delegation={"id": "d1", "parent_task": "3800",
                               "delegating_worker": "claude-code", "prohibitions": []},
        objective="change one line", acceptance="committed", scope=["src/a.py"])


def test_implement_packet_says_how_to_commit_and_finish():
    packet = _packet("IMPLEMENT")
    for line in IMPLEMENT_WORKING_RULES:
        assert line in packet
    assert "git add -- <files>" in packet
    assert 'git commit -m "<message>" -- <files>' in packet
    assert "linked worktree" in packet
    assert "--no-verify" in packet
    assert "complete_session" in packet
    assert "Do not start another session" in packet


@pytest.mark.parametrize("mode", ["READ_ONLY", "VERIFY"])
def test_other_modes_are_not_told_to_commit(mode):
    packet = _packet(mode)
    assert "HOW TO FINISH THIS DELEGATION YOURSELF" not in packet
    assert "git commit -m" not in packet
