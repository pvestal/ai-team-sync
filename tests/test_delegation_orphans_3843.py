"""#3843: a delegation must never leave a live child that nobody can finish.

2026-12-02: `ats delegate --dry-run` created child e613e455 holding 8 Studio
locks with a capability nobody kept; rejecting the delegation left it live and
blocked an operator-authorized #2490 launch.

The guarantees, after review c6d7618f:
- a dry run creates no child session (so no session, no lock) and closes its
  own delegation;
- a launched child is finalized by its launcher on every exit, with completion
  counted only when ATS confirms it;
- a child whose launcher vanished (no heartbeat ever) is reaped on the 20-min
  window once its delegation is closed, rejected or out of lease, through the
  reaper's own path, so a worker that was alive after all comes back on its
  first heartbeat. Closing a delegation itself never completes a child.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from click.testing import CliRunner
from sqlalchemy import select

from ai_team_sync.background_tasks import auto_complete_stale_sessions
from ai_team_sync.config import settings
from ai_team_sync.models import Delegation, ScopeLock, Session

ROOT = "/srv/repo-3843"


async def _parent(client):
    r = await client.post("/api/sessions", json={
        "developer": "tester", "agent": "claude-code:parent3843", "scope": [],
        "repo_root": ROOT, "description": "parent", "auto_lock": False})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _delegation_with_child(client, parent, scope=("src/a.py", "src/b.py")):
    d = await client.post("/api/delegations", json={
        "parent_session_id": parent, "delegated_worker": "codex", "mode": "IMPLEMENT",
        "repo_root": ROOT, "scope": list(scope), "objective": "implement",
        "acceptance": "tests"})
    assert d.status_code == 201, d.text
    child = await client.post("/api/sessions", json={
        "developer": "tester", "agent": "codex:delegate", "scope": list(scope),
        "repo_root": ROOT, "description": "delegated IMPLEMENT",
        "delegation_id": d.json()["id"]})
    assert child.status_code == 201, child.text
    return d.json()["id"], child.json()["id"], child.headers["X-ATS-Approval-Token"]


async def _locks_of(client, sid):
    return sorted(l["pattern"] for l in (await client.get("/api/locks")).json()
                  if l["session_id"] == sid)


async def _close(client, delegation, actor, state="rejected"):
    return await client.post(f"/api/delegations/{delegation}/close",
                             json={"state": state, "actor_session_id": actor})


async def _age(db_session, sid, minutes):
    """Make a session (and the locks its creation took) `minutes` old."""
    then = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    row = await db_session.get(Session, sid)
    row.started_at = then
    for lock in (await db_session.execute(
            select(ScopeLock).where(ScopeLock.session_id == sid))).scalars():
        lock.created_at = then
    await db_session.commit()


PAST_WINDOW = settings.session_heartbeat_timeout_minutes + 5


# ---- server: closing never completes a child; the reaper does, on the short window ----

async def test_closing_a_delegation_never_completes_its_child(client):
    parent = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    r = await _close(client, delegation, parent)
    assert r.status_code == 200, r.text
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"
    assert await _locks_of(client, child) == ["src/a.py", "src/b.py"]


@pytest.mark.parametrize("over", ["rejected", "closed", "lease_expired"])
async def test_an_unheartbeated_child_of_an_over_delegation_is_reaped_on_the_short_window(
        client, db_session, over):
    parent = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    if over == "lease_expired":
        d = await db_session.get(Delegation, delegation)
        d.lease_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await db_session.commit()
    else:
        assert (await _close(client, delegation, parent, over)).status_code == 200
    await _age(db_session, child, PAST_WINDOW)

    assert await auto_complete_stale_sessions(db_session) == 1
    db_session.expire_all()
    row = await db_session.get(Session, child)
    assert row.status == "completed" and row.auto_completed is True
    assert await _locks_of(client, child) == []
    # The parent is untouched.
    assert (await client.get(f"/api/sessions/{parent}")).json()["status"] == "active"


async def test_a_child_of_an_open_delegation_keeps_the_long_window(client, db_session):
    parent = await _parent(client)
    _, child, _ = await _delegation_with_child(client, parent)
    await _age(db_session, child, PAST_WINDOW)
    assert await auto_complete_stale_sessions(db_session) == 0
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"


async def test_a_reaped_child_that_was_alive_comes_back_on_its_first_heartbeat(
        client, db_session):
    """Review c6d7618f Q2: a worker can be running before its first ATS call. The
    reaper's completion is resurrectable; a heartbeat brings the child and its
    lane back."""
    parent = await _parent(client)
    delegation, child, token = await _delegation_with_child(client, parent)
    assert (await _close(client, delegation, parent)).status_code == 200
    await _age(db_session, child, PAST_WINDOW)
    assert await auto_complete_stale_sessions(db_session) == 1
    hb = await client.post(f"/api/sessions/{child}/heartbeat",
                           headers={"X-ATS-Approval-Token": token})
    assert hb.status_code in (200, 204), hb.text
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"
    assert await _locks_of(client, child) == ["src/a.py", "src/b.py"]


# ---- the CLI ------------------------------------------------------------------------------

def _cli_harness(monkeypatch, handler):
    from ai_team_sync import cli, launch_spec
    real_client = httpx.Client
    monkeypatch.setattr(cli.httpx, "Client",
                        lambda *a, **k: real_client(transport=httpx.MockTransport(handler),
                                                    base_url="http://localhost:8400"))
    monkeypatch.setattr(launch_spec, "validate_launchable",
                        lambda worker, mode, repo=None: (None, "/usr/bin/codex"))
    monkeypatch.setattr(cli, "_server_url", lambda: "http://localhost:8400")
    return cli


def _ats(calls, patch_reply=None):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"null")
        calls.append((request.method, request.url.path, dict(request.headers), body))
        if request.method == "POST" and request.url.path == "/api/delegations":
            return httpx.Response(201, json={"id": "d-3843", "mode": "IMPLEMENT",
                                             "lease_expires_at": "2026-12-03T00:00:00Z"})
        if request.method == "POST" and request.url.path == "/api/sessions":
            return httpx.Response(201, json={"id": "child-3843"},
                                  headers={"X-ATS-Approval-Token": "child-capability"})
        if request.method == "PATCH" and request.url.path == "/api/sessions/child-3843":
            return patch_reply or httpx.Response(200, json={"id": "child-3843",
                                                             "status": "completed"})
        if request.url.path == "/api/delegations/d-3843/close":
            return httpx.Response(200, json={"id": "d-3843", "state": body["state"]})
        return httpx.Response(200, json={})
    return handler


ARGS = ["delegate", "--worker", "codex", "--mode", "IMPLEMENT", "--parent-session", "p-3843",
        "--repo", ROOT, "--scope", "src/a.py", "--objective", "implement x",
        "--acceptance", "tests pass"]


def test_dry_run_creates_no_child_and_closes_its_delegation(monkeypatch):
    calls = []
    cli = _cli_harness(monkeypatch, _ats(calls))
    result = CliRunner().invoke(cli.cli, [*ARGS, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert not [c for c in calls if c[0] == "POST" and c[1] == "/api/sessions"], calls
    assert not [c for c in calls if c[0] == "PATCH"], calls
    closes = [c for c in calls if c[1] == "/api/delegations/d-3843/close"]
    assert len(closes) == 1
    assert closes[0][3]["state"] == "rejected" and closes[0][3]["actor_session_id"] == "p-3843"
    printed = json.loads(result.stdout[result.stdout.index("{"):])
    assert printed["child_session"] is None and printed["delegation_closed"] is True


def _patches(calls):
    return [c for c in calls if c[0] == "PATCH" and c[1] == "/api/sessions/child-3843"]


def test_a_launch_that_fails_to_build_still_finalizes_the_child(monkeypatch):
    """Review c6d7618f C3: build_launch re-resolves the executable after the child
    exists; a RoutingFailure there skipped finalization."""
    from ai_team_sync import launch_spec
    calls = []
    cli = _cli_harness(monkeypatch, _ats(calls))

    def broken(*a, **k):
        raise launch_spec.RoutingFailure("codex vanished from PATH")
    monkeypatch.setattr(launch_spec, "build_launch", broken)
    result = CliRunner().invoke(cli.cli, ARGS)
    assert result.exit_code != 0
    patches = _patches(calls)
    assert len(patches) == 1, calls
    assert patches[0][3]["status"] == "completed"
    assert patches[0][2]["x-ats-approval-token"] == "child-capability"
    assert "child-capability" not in result.output


def test_ctrl_c_during_the_run_still_finalizes_the_child(monkeypatch, tmp_path):
    """Review c6d7618f C3: KeyboardInterrupt escaped the spawn handlers."""
    from ai_team_sync import launch_spec
    calls = []
    cli = _cli_harness(monkeypatch, _ats(calls))
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(launch_spec, "build_launch", lambda *a, **k: type(
        "L", (), {"argv": ["true"], "resolved_binary": "/usr/bin/codex",
                  "cwd": None, "stdin": None})())

    real_run = subprocess.run

    def interrupted(argv, *a, **k):
        if argv == ["true"]:  # the worker launch, not the CLI's own git calls
            raise KeyboardInterrupt
        return real_run(argv, *a, **k)
    monkeypatch.setattr(subprocess, "run", interrupted)
    CliRunner().invoke(cli.cli, ARGS)
    patches = _patches(calls)
    assert len(patches) == 1, calls
    assert patches[0][3]["status"] == "completed"


@pytest.mark.parametrize("reply,problem", [
    (httpx.Response(307, headers={"location": "/elsewhere"}), "HTTP 307"),
    (httpx.Response(200, json={"id": "child-3843", "status": "active"}), "session still 'active'"),
    (httpx.Response(409, json={"detail": "x"}), "HTTP 409"),
])
def test_completion_counts_only_when_ats_confirms_it(monkeypatch, reply, problem):
    """Review c6d7618f C1: a non-followed redirect was reported as completion."""
    from ai_team_sync import cli
    calls = []
    _cli_harness(monkeypatch, _ats(calls, patch_reply=reply))
    assert cli._finalize_child("http://localhost:8400", "child-3843", "child-capability",
                               "s") == problem


def test_confirmed_completion_is_no_problem(monkeypatch):
    from ai_team_sync import cli
    calls = []
    _cli_harness(monkeypatch, _ats(calls))
    assert cli._finalize_child("http://localhost:8400", "child-3843", "child-capability",
                               "s") is None


# ---- confirmation 45dcfbde (C3, Q2, Q3, Q4), fixed without a further round ----------------

def test_ctrl_c_during_the_final_patch_still_finalizes_the_child(monkeypatch, tmp_path):
    """C3: 'attempted' was set before the PATCH, so a Ctrl-C mid-request left the
    child active and the exit guard silent."""
    from ai_team_sync import launch_spec
    calls, state = [], {"patches": 0}
    base = _ats(calls)

    def handler(request):
        if request.method == "PATCH":
            state["patches"] += 1
            if state["patches"] == 1:
                calls.append(("PATCH", request.url.path, dict(request.headers),
                              json.loads(request.content)))
                raise KeyboardInterrupt
        return base(request)
    cli = _cli_harness(monkeypatch, handler)
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(launch_spec, "build_launch", lambda *a, **k: type(
        "L", (), {"argv": ["true"], "resolved_binary": "/usr/bin/codex",
                  "cwd": None, "stdin": None})())
    CliRunner().invoke(cli.cli, ARGS)
    patches = _patches(calls)
    assert len(patches) == 2, calls          # interrupted attempt, then the guard's
    assert all(p[3]["status"] == "completed" for p in patches)


async def test_an_identity_bound_child_keeps_the_long_window(client, db_session):
    """Q2: a bound session cannot be resurrected by a heartbeat, so a 20-min reap
    of a still-running bound worker could not be undone."""
    parent = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    row = await db_session.get(Session, child)
    row.bound_worker = "codex-bound"
    await db_session.commit()
    assert (await _close(client, delegation, parent)).status_code == 200
    await _age(db_session, child, PAST_WINDOW)
    assert await auto_complete_stale_sessions(db_session) == 0
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"


async def test_a_short_window_reap_states_the_window_that_applied(client, db_session):
    """Q3: a 25-min reap was recorded as 'inactive >4h'."""
    parent = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    assert (await _close(client, delegation, parent)).status_code == 200
    await _age(db_session, child, PAST_WINDOW)
    assert await auto_complete_stale_sessions(db_session) == 1
    db_session.expire_all()
    summary = (await db_session.get(Session, child)).summary
    assert "delegation over" in summary and "4h" not in summary, summary


@pytest.mark.parametrize("failure", ["timeout", "refused"])
def test_a_failed_child_creation_rejects_its_delegation(monkeypatch, failure):
    """Q4: a create reply lost after commit (or a refusal) left the delegation open,
    so the reaper's short window waited for the lease."""
    calls = []
    base = _ats(calls)

    def handler(request):
        if request.method == "POST" and request.url.path == "/api/sessions":
            calls.append(("POST", request.url.path, dict(request.headers),
                          json.loads(request.content)))
            if failure == "timeout":
                raise httpx.ReadTimeout("reply lost", request=request)
            return httpx.Response(409, json={"detail": "scope_conflict"})
        return base(request)
    cli = _cli_harness(monkeypatch, handler)
    result = CliRunner().invoke(cli.cli, ARGS)
    assert result.exit_code == 2, result.output
    closes = [c for c in calls if c[1] == "/api/delegations/d-3843/close"]
    assert len(closes) == 1 and closes[0][3]["state"] == "rejected"
    assert closes[0][3]["actor_session_id"] == "p-3843"
    assert not _patches(calls)
