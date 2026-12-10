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

import asyncio
import hashlib
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner
from httpx import AsyncClient

import ai_team_sync.mcp.server as mcp
from ai_team_sync import cli, launch_spec
from ai_team_sync.delegation import completion_locks_line
from ai_team_sync.delegation_packet import IMPLEMENT_WORKING_RULES, build_child_packet
from ai_team_sync.mcp import caller_context as cc
from tests.test_delegated_start_session_adopts import (
    ROOT, _as_child, _bound_child, _rows, _wire)
from tests.test_delegation_orphans_3843 import ARGS, _ats, _cli_harness
from tests.test_hook_delivery_live import McpClient, live_ats  # noqa: F401
from tests.test_multi_worktree_sessions_3913 import (  # noqa: F401  (fixtures)
    ATS, Rest, _delegated_child, _git, _run, governing_ats, world)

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


@pytest.mark.asyncio
async def test_a_slow_first_call_does_not_undo_a_completion_made_meanwhile(
        db_engine, monkeypatch, tmp_path):
    """Review 69e60e0a R1. Two calls of the same caller both find no session;
    one's proof is still in flight while the other adopts and COMPLETES the
    row. When the slow one resumes it must not install the row again or erase
    the recorded completion."""
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()
    real_proof, in_flight, release = mcp._prove_delegated_child, asyncio.Event(), asyncio.Event()
    order = []

    async def proof(client):
        order.append(len(order))
        result = await real_proof(client)
        if order[-1] == 0:                           # the first caller: hold its good answer
            in_flight.set()
            await release.wait()
        return result

    monkeypatch.setattr(mcp, "_prove_delegated_child", proof)
    slow = asyncio.create_task(_call(context, "get_decision_history", {"limit": 3}))
    await in_flight.wait()
    done = await _call(context, "complete_session", {"summary": "child done"})
    assert "Session completed" in done, done
    assert context.states.get(child) == "completed"
    release.set()
    await slow

    assert context.states.get(child) == "completed"
    assert await _status(transport, child) == "completed"
    assert len(order) == 2


@pytest.mark.asyncio
async def test_a_slow_first_call_does_not_replace_an_adoption_made_meanwhile(
        db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()
    real_proof, in_flight, release = mcp._prove_delegated_child, asyncio.Event(), asyncio.Event()
    installs = []
    real_remember = mcp._remember_in_process

    async def proof(client):
        result = await real_proof(client)
        if not in_flight.is_set():
            in_flight.set()
            await release.wait()
        return result

    def remember(*args, **kwargs):
        installs.append(args[0])
        return real_remember(*args, **kwargs)

    monkeypatch.setattr(mcp, "_prove_delegated_child", proof)
    monkeypatch.setattr(mcp, "_remember_in_process", remember)
    slow = asyncio.create_task(_call(context, "get_decision_history", {"limit": 3}))
    await in_flight.wait()
    await _call(context, "get_decision_history", {"limit": 3})
    release.set()
    await slow

    assert installs == [child]                       # installed once, by whichever finished first
    assert context.tokens == {child: token} and context.default_session_id == child


@pytest.mark.asyncio
async def test_start_session_proves_once_and_answers_from_that_proof(
        db_engine, monkeypatch, tmp_path):
    """Review 69e60e0a R2: as at 1033de7, one start_session is one proof. A
    second probe in the same call could disagree with the first."""
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()
    real_proof, proofs = mcp._prove_delegated_child, []

    async def proof(client):
        proofs.append(1)
        # Every proof after the first fails, as a transient server error would.
        return await real_proof(client) if len(proofs) == 1 else None

    monkeypatch.setattr(mcp, "_prove_delegated_child", proof)

    started = await _call(context, "start_session", {
        "scope": [], "description": "delegated child", "repo_root": ROOT})

    assert len(proofs) == 1
    assert f"Delegated session already open: {child}" in started, started
    assert context.tokens == {child: token} and context.default_session_id == child


@pytest.mark.asyncio
async def test_start_session_refusal_text_is_the_base_text(db_engine, monkeypatch, tmp_path):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, None)      # no capability handed
    context = _arrive()

    refused = await _call(context, "start_session", {
        "scope": [], "description": "delegated child", "repo_root": ROOT})

    assert refused == (
        "❌ Session start refused: this process is a delegated "
        f"child (delegation {delegation_id}) but "
        "could not prove it holds session "
        f"{child} (binding or capability missing). "
        "A delegated child never opens a second session; return "
        "to your parent.")
    assert context.tokens == {} and context.default_session_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["proof raises", "client raises"])
async def test_a_failing_adoption_changes_nothing_and_the_call_goes_on(
        db_engine, monkeypatch, tmp_path, failure):
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)
    context = _arrive()
    if failure == "proof raises":
        async def proof(client):
            raise RuntimeError("server went away")
        monkeypatch.setattr(mcp, "_prove_delegated_child", proof)
    else:
        real_http, opened = mcp._ats_http, []

        def http(**kwargs):
            opened.append(1)
            if len(opened) == 1:                     # the adoption's own client
                raise OSError("cannot open")
            return real_http(**kwargs)
        monkeypatch.setattr(mcp, "_ats_http", http)

    first = await _call(context, "get_decision_history", {"limit": 3})

    assert "No active session" in first               # the answer 1033de7 gave
    assert context.tokens == {} and context.default_session_id is None
    assert context.states == {}
    assert await _status(transport, child) == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["READ_ONLY", "VERIFY", "IMPLEMENT"])
async def test_adoption_gives_what_start_session_gives_in_every_mode(
        db_engine, monkeypatch, tmp_path, mode):
    """The automatic adoption leaves the caller with exactly the state an
    explicit start_session leaves it with: the same session, the same single
    capability, nothing else."""
    transport = _wire(monkeypatch, db_engine, tmp_path)
    delegation_id, child, token = await _bound_child(transport, mode=mode)
    _as_child(monkeypatch, tmp_path, delegation_id, child, token)

    automatic = _arrive(THREAD_A)
    await _call(automatic, "get_decision_history", {"limit": 3})
    cc.reset_context_registry_for_tests()
    explicit = _arrive(THREAD_B)
    await _call(explicit, "start_session", {
        "scope": [], "description": "delegated child", "repo_root": ROOT})

    for field in ("default_session_id", "tokens", "states", "parents", "agent_sessions"):
        assert getattr(automatic, field) == getattr(explicit, field), field
    assert automatic.tokens == {child: token}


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
    assert completion_locks_line("handed", released="X") == "X"          # not a dict
    handed = completion_locks_line({"parent_session_id": "P", "count": 2, "reason": ""})
    assert handed == ("2 lock(s) handed to parent session P, which holds them now; "
                      "any other lock of this session was released.")
    assert completion_locks_line(
        {"parent_session_id": "P", "count": 0, "reason": "receiver_not_active"}) \
        == "Locks released; none was handed to the delegation's parent (receiver_not_active)."
    assert completion_locks_line({"parent_session_id": None, "count": 0, "reason": ""}) \
        == "Locks released; none was handed to the delegation's parent."


UNREADABLE = "The server's reply does not say where this session's locks went; check the lock list."


@pytest.mark.parametrize("reply", [
    {"count": 1, "parent_session_id": True},          # review 69e60e0a R5: a parent that is not a string
    {"count": 1, "parent_session_id": 7},
    {"count": 1, "parent_session_id": ["P"]},
    {"count": 1, "parent_session_id": ""},
    {"count": 1, "parent_session_id": "   "},
    {"count": 3},                                     # a count with no parent
    {"count": True, "parent_session_id": "P"},
    {"count": "2", "parent_session_id": "P"},
    {"count": -1, "parent_session_id": "P"},
    {"count": 1.0, "parent_session_id": "P"},
    {"count": 0, "parent_session_id": 7},
    {"count": 0, "parent_session_id": "P", "reason": {"x": 1}},
    {"parent_session_id": "P"},
    {},
])
def test_a_reply_of_another_shape_is_never_read_as_an_outcome(reply):
    line = completion_locks_line(reply)
    assert line == UNREADABLE
    assert "handed to parent" not in line and "released" not in line


class _Reply:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _supervisor_sees(monkeypatch, child, locks, child_status=200, locks_status=200):
    """cli._already_handed_note against a stubbed server: `child` and `locks`
    are the JSON bodies (or an exception json() raises)."""
    calls = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            calls.append(("GET", url))
            if url.endswith("/api/locks"):
                return _Reply(locks_status, locks)
            return _Reply(child_status, child)

        def __getattr__(self, name):                 # any other verb is a failure
            raise AssertionError(f"the note must only read: {name}")

    monkeypatch.setattr(cli.httpx, "Client", _Client)
    return cli._already_handed_note(URL, "child", "parent"), calls


DONE = {"id": "child", "status": "completed"}
MARK = "[transferred from session child at 2026-12-10T19:27:25Z: ...]"


def test_supervisor_reports_the_marked_locks_and_nothing_about_when(monkeypatch):
    note, calls = _supervisor_sees(monkeypatch, DONE, [
        {"session_id": "parent", "pattern": "a.py", "reason": MARK},
        {"session_id": "parent", "pattern": "own.py", "reason": ""},
        {"session_id": "parent", "pattern": "odd.py", "reason": None},
        {"session_id": "someone-else", "pattern": "b.py", "reason": MARK},
        "not a row",
    ])
    assert note == ("1 lock(s) held by parent session parent are marked as transferred "
                    "from the child session child.")
    # Review 69e60e0a R6: an earlier explicit transfer writes the same mark, so
    # the note names the mark and never the moment or the route.
    for claim in ("when the child completed", "at completion", "handed them over",
                  "completed its own session"):
        assert claim not in note
    assert [verb for verb, _url in calls] == ["GET", "GET"]


def test_supervisor_does_not_call_unmarked_locks_released(monkeypatch):
    note, _calls = _supervisor_sees(monkeypatch, DONE, [
        {"session_id": "parent", "pattern": "own.py", "reason": ""}])
    assert note.startswith("note: the follow-up lookup showed child session child as completed,")
    assert "check the parent's locks before committing" in note
    assert "may have been released" in note            # a possibility, not a fact
    assert "completed its own session" not in note     # who completed it is not known here


@pytest.mark.parametrize("transfer_status,transfer_body", [
    pytest.param(200, {"transferred": [], "merged": []}, id="completed-after-transfer"),
    pytest.param(409, {"detail": {"error": "giver_not_live"}}, id="completed-before-transfer"),
])
def test_supervisor_reports_completion_at_lookup(monkeypatch, tmp_path,
                                                 transfer_status, transfer_body):
    calls = []
    base_handler = _ats([])
    child_path = "/api/sessions/child-3843"

    def handler(request):
        call = request.method, request.url.path
        calls.append(call)
        if call == ("POST", "/api/delegations"):
            return httpx.Response(201, json={"id": "d-3843", "acceptance": "tests pass",
                                             "parent_owner_session_id": "p-3843"})
        if call == ("POST", "/api/locks/transfer"):
            return httpx.Response(transfer_status, json=transfer_body)
        if call == ("GET", child_path):
            return httpx.Response(200, json={"status": "completed"})
        if call == ("GET", "/api/locks"):
            return httpx.Response(200, json=[])
        return base_handler(request)

    _cli_harness(monkeypatch, handler)
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(launch_spec, "build_launch", lambda *args, **kwargs: SimpleNamespace(
        argv=["true"], stdin=None, resolved_binary="/usr/bin/true", spec_version=1))

    result = CliRunner().invoke(cli.cli, ARGS)

    assert result.exit_code == 0, result.output
    assert calls[-4:] == [("POST", "/api/locks/transfer"), ("GET", child_path),
                          ("GET", "/api/locks"), ("PATCH", child_path)]
    assert result.stderr.splitlines()[-1] == (
        "note: the follow-up lookup showed child session child-3843 as completed, "
        "and none of parent session p-3843's locks is marked as transferred from it. "
        "The child's locks may have been released or merged into locks the parent already held. "
        "Please check the parent's locks before committing the child's work.")


@pytest.mark.parametrize("child", [
    None, [], "completed", 7,                          # review 69e60e0a R6: 200 with JSON that is no object
    {"status": "active"}, {"status": None}, {},
    ValueError("not json"), RuntimeError("anything"),
])
def test_supervisor_note_is_silent_and_never_raises_on_an_unreadable_child(monkeypatch, child):
    note, _calls = _supervisor_sees(monkeypatch, child, [
        {"session_id": "parent", "pattern": "a.py", "reason": MARK}])
    assert note == ""


@pytest.mark.parametrize("locks,status", [
    (None, 200), ({"locks": []}, 200), ("x", 200), ([], 500),
    (ValueError("not json"), 200), (RuntimeError("anything"), 200)])
def test_supervisor_note_is_silent_on_an_unreadable_lock_list(monkeypatch, locks, status):
    note, _calls = _supervisor_sees(monkeypatch, DONE, locks, locks_status=status)
    assert note == ""


def test_supervisor_note_survives_a_client_that_cannot_connect(monkeypatch):
    class _Down:
        def __init__(self, *a, **k):
            raise OSError("no route")

    monkeypatch.setattr(cli.httpx, "Client", _Down)
    assert cli._already_handed_note(URL, "child", "parent") == ""


def test_supervisor_says_nothing_for_a_child_that_is_still_live(monkeypatch):
    note, calls = _supervisor_sees(monkeypatch, {"id": "child", "status": "active"}, [])
    assert note == "" and len(calls) == 1              # the lock list is not even read


# --- the command line, against a real server and real worktrees ---------------

def test_cli_child_in_a_linked_worktree_commits_completes_and_its_lock_reaches_the_parent(world):
    """The delegated worktree lifecycle end to end with the installed commit
    guard: the child, launched in a linked worktree, commits its authorized
    file, completes its OWN session, and the parent holds the lock afterwards.
    The parent does nothing between the delegation and the check."""
    rest = Rest(world)
    parent = world.start(world.worktrees["echo-wt1"], "src/a.py")
    child, env = _delegated_child(world, rest, parent, "echo-wt2", ["src/b.py"])
    env = dict(env, ATS_SESSION_ID=child)
    path = world.worktrees["echo-wt2"] / "src/b.py"
    path.write_text(path.read_text() + "# delegated\n")
    _git(world.worktrees["echo-wt2"], "add", "--", "src/b.py", env=env)
    commit = _git(world.worktrees["echo-wt2"], "commit", "-m", "delegated b", "--",
                  "src/b.py", env=env, check=False)
    assert commit.returncode == 0, commit.stderr
    assert world.row("select session_id from commit_records") == [(child,)]

    done = _run([*ATS, "session", "complete", "-m", "child done"],
                world.worktrees["echo-wt2"], env, check=False)

    assert done.returncode == 0, done.stderr
    assert f"1 lock(s) handed to parent session {parent}" in done.stdout
    assert "Locks released." not in done.stdout
    assert world.session(child)["status"] == "completed"
    assert world.session(parent)["status"] == "active"
    assert world.locks(parent) == ["src/a.py", "src/b.py"] and world.locks(child) == []


def test_cli_ordinary_completion_text_is_unchanged(world):
    session = world.start(world.worktrees["echo-wt1"], "src/a.py")
    done = world.ats("session", "complete", "--session-id", session, "-m", "done",
                     cwd=world.worktrees["echo-wt1"])
    row = world.session(session)
    assert done.stdout == (
        f"Session completed: {session} (agent {row['agent']}, status completed, "
        f"completed_at {row['completed_at']}). Locks released.\n")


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


# sha256 of the packets 1033de7 builds for the same arguments (computed on a
# checkout of 1033de7 with the _packet() call below).
BASE_PACKET_SHA256 = {
    "READ_ONLY": "adce769573ce12607b46685248e3ae4ee2f775eb3d4d79c4f58cb72b49b1d653",
    "VERIFY": "57c7fde90faa077d47081d04d3734065c7c243483e02cf2ab25c4157847f01df",
    "IMPLEMENT": "fabb84af9d456b1c5c1942bbca1244cca407fe73f5a6f79cc48b7a5570861a01",
}


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.parametrize("mode", ["READ_ONLY", "VERIFY"])
def test_other_modes_get_the_packet_they_got_before_byte_for_byte(mode):
    packet = _packet(mode)
    assert _sha(packet) == BASE_PACKET_SHA256[mode]
    assert "HOW TO FINISH THIS DELEGATION YOURSELF" not in packet
    assert "git commit -m" not in packet


def test_the_rules_are_the_only_addition_and_sit_just_before_the_brief_separator():
    packet = _packet("IMPLEMENT")
    block = "\n".join(["", *IMPLEMENT_WORKING_RULES])
    separator = "\n".join(["", "-" * 60, ""])
    assert packet.endswith("\n" + block + "\n" + separator)
    assert packet.count(block) == 1
    # Without the block it is the packet 1033de7 built.
    assert _sha(packet.replace("\n" + block, "", 1)) == BASE_PACKET_SHA256["IMPLEMENT"]
