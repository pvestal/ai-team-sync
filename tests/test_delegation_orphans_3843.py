"""#3843: a delegation must never leave a live child that nobody can finish.

2026-12-02: `ats delegate --dry-run` created child e613e455 holding 8 Studio
locks with a capability nobody kept; rejecting the delegation left it live and
blocked an operator-authorized #2490 launch."""

from __future__ import annotations

import json

import httpx
import pytest
from click.testing import CliRunner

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


@pytest.mark.parametrize("state", ["rejected", "closed"])
async def test_closing_a_delegation_completes_a_child_that_never_ran(client, state):
    parent = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    assert await _locks_of(client, child) == ["src/a.py", "src/b.py"]

    r = await _close(client, delegation, parent, state)
    assert r.status_code == 200, r.text
    assert r.json()["child_completed"] is True
    assert r.json()["child_released_locks"] == ["src/a.py", "src/b.py"]
    row = (await client.get(f"/api/sessions/{child}")).json()
    assert row["status"] == "completed" and "never ran" in row["summary"]
    assert await _locks_of(client, child) == []
    # The parent is untouched.
    assert (await client.get(f"/api/sessions/{parent}")).json()["status"] == "active"


async def test_the_released_lane_can_be_claimed_again(client):
    parent = await _parent(client)
    delegation, _, _ = await _delegation_with_child(client, parent)
    assert (await _close(client, delegation, parent)).status_code == 200
    _, again, _ = await _delegation_with_child(client, parent)  # identical scope
    assert await _locks_of(client, again) == ["src/a.py", "src/b.py"]


async def test_a_child_that_heartbeated_is_left_to_its_supervisor(client):
    parent = await _parent(client)
    delegation, child, token = await _delegation_with_child(client, parent)
    hb = await client.post(f"/api/sessions/{child}/heartbeat",
                           headers={"X-ATS-Approval-Token": token})
    assert hb.status_code in (200, 204), hb.text
    r = await _close(client, delegation, parent)
    assert r.status_code == 200 and r.json()["child_completed"] is False
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"
    assert await _locks_of(client, child) == ["src/a.py", "src/b.py"]


async def test_a_child_that_committed_is_left_to_its_supervisor(client):
    parent = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    c = await client.post(f"/api/sessions/{child}/commits",
                          json={"session_id": child, "commit_hash": "c" * 40, "message": "m"})
    assert c.status_code == 201, c.text
    r = await _close(client, delegation, parent)
    assert r.status_code == 200 and r.json()["child_completed"] is False
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"


async def test_only_the_parent_can_close_and_so_release(client):
    parent = await _parent(client)
    other = await _parent(client)
    delegation, child, _ = await _delegation_with_child(client, parent)
    r = await _close(client, delegation, other)
    assert r.status_code == 403, r.text
    assert (await client.get(f"/api/sessions/{child}")).json()["status"] == "active"
    assert await _locks_of(client, child) == ["src/a.py", "src/b.py"]


# ---- the CLI: --dry-run never leaves its child live ---------------------------------------

def test_dry_run_completes_its_child_with_the_childs_own_capability(monkeypatch):
    from ai_team_sync import cli, launch_spec

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.headers),
                      json.loads(request.content or b"null")))
        if request.method == "POST" and request.url.path == "/api/delegations":
            return httpx.Response(201, json={"id": "d-3843", "mode": "IMPLEMENT",
                                             "lease_expires_at": "2026-12-03T00:00:00Z"})
        if request.method == "POST" and request.url.path == "/api/sessions":
            return httpx.Response(201, json={"id": "child-3843"},
                                  headers={"X-ATS-Approval-Token": "child-capability"})
        if request.method == "PATCH" and request.url.path == "/api/sessions/child-3843":
            return httpx.Response(200, json={"id": "child-3843", "status": "completed"})
        return httpx.Response(200, json={})

    real_client = httpx.Client
    monkeypatch.setattr(cli.httpx, "Client",
                        lambda *a, **k: real_client(transport=httpx.MockTransport(handler),
                                                    base_url="http://localhost:8400"))
    monkeypatch.setattr(launch_spec, "validate_launchable",
                        lambda worker, mode, repo=None: (None, "/usr/bin/codex"))
    monkeypatch.setattr(cli, "_server_url", lambda: "http://localhost:8400")

    result = CliRunner().invoke(cli.cli, [
        "delegate", "--worker", "codex", "--mode", "IMPLEMENT", "--parent-session", "p-3843",
        "--repo", ROOT, "--scope", "src/a.py", "--objective", "implement x",
        "--acceptance", "tests pass", "--dry-run"])
    assert result.exit_code == 0, result.output
    patches = [c for c in calls if c[0] == "PATCH"]
    assert len(patches) == 1, calls
    _, path, headers, body = patches[0]
    assert path == "/api/sessions/child-3843"
    assert body["status"] == "completed"
    assert headers["x-ats-approval-token"] == "child-capability"
    printed = json.loads(result.stdout[result.stdout.index("{"):])
    assert printed["child_session"] == "child-3843" and printed["child_completed"] is True
    assert "child-capability" not in result.stdout  # the capability is used, never printed
