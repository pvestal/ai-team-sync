"""#3841 slice C: ATS records who a session works under (proven, never just
claimed), the branch of the repo it works in, and its latest recorded commit,
so a remote reviewer can see lineage without reading descriptions."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from ai_team_sync.mcp.server import get_git_branch
from ai_team_sync.routers import sessions as sessions_router
from tests.test_subagent_identity_3677 import AGENT_A, _row, _start_as, _call_as, wired  # noqa: F401

HASH_A = "a" * 40
HASH_B = "b" * 40


async def _start(client, agent, **extra):
    headers = extra.pop("headers", {})
    r = await client.post("/api/sessions", json={
        "developer": "pvestal", "agent": agent, "scope": [], "auto_lock": False, **extra},
        headers=headers)
    return r


async def _open(client, agent):
    r = await _start(client, agent)
    assert r.status_code == 201, r.text
    return r.json()["id"], r.headers["X-ATS-Approval-Token"]


async def _count(client):
    return len((await client.get("/api/sessions")).json())


# ---- parent link: proven by the parent's capability ------------------------------------

async def test_parent_link_is_recorded_with_the_parents_capability(client):
    parent, parent_token = await _open(client, "claude-code:parent")
    r = await _start(client, "claude-code:child", parent_session_id=parent,
                     headers={"X-ATS-Parent-Approval-Token": parent_token})
    assert r.status_code == 201, r.text
    child = r.json()["id"]
    assert r.json()["parent_session_id"] == parent
    assert (await client.get(f"/api/sessions/{child}")).json()["parent_session_id"] == parent
    # The parent's own row is untouched: top-level, unless it was proven otherwise.
    assert (await client.get(f"/api/sessions/{parent}")).json()["parent_session_id"] is None


@pytest.mark.parametrize("case", ["missing", "wrong", "other_sessions"])
async def test_a_parent_cannot_be_claimed_without_its_capability(client, case):
    parent, _ = await _open(client, "claude-code:parent")
    _, other_token = await _open(client, "claude-code:bystander")
    headers = {"missing": {},
               "wrong": {"X-ATS-Parent-Approval-Token": "not-the-capability"},
               "other_sessions": {"X-ATS-Parent-Approval-Token": other_token}}[case]
    before = await _count(client)
    r = await _start(client, "claude-code:impostor", parent_session_id=parent, headers=headers)
    assert r.status_code == 403, r.text
    assert await _count(client) == before  # nothing was created


async def test_the_childs_own_capability_header_is_not_parent_proof(client):
    parent, _ = await _open(client, "claude-code:parent")
    before = await _count(client)
    _, own = await _open(client, "claude-code:other")
    r = await _start(client, "claude-code:impostor", parent_session_id=parent,
                     headers={"X-ATS-Approval-Token": own})
    assert r.status_code == 403
    assert await _count(client) == before + 1  # only the "other" session above


@pytest.mark.parametrize("state", ["unknown", "completed"])
async def test_a_parent_must_be_open(client, state):
    if state == "unknown":
        parent, token = "6bf35b97-c984-49ad-80b1-60b8eaaff270", "x" * 43
    else:
        parent, token = await _open(client, "claude-code:parent")
        done = await client.patch(f"/api/sessions/{parent}", json={"status": "completed"},
                                  headers={"X-ATS-Approval-Token": token})
        assert done.status_code == 200, done.text
    r = await _start(client, "claude-code:child", parent_session_id=parent,
                     headers={"X-ATS-Parent-Approval-Token": token})
    assert r.status_code == 409, r.text


async def test_sessions_without_a_parent_stay_top_level(client):
    sid, _ = await _open(client, "claude-code:solo")
    assert (await client.get(f"/api/sessions/{sid}")).json()["parent_session_id"] is None


async def test_a_delegated_child_takes_its_delegations_parent():
    delegation = SimpleNamespace(parent_session_id="p" * 8)
    body = SimpleNamespace(parent_session_id=None)
    assert await sessions_router._resolve_parent(None, None, body, delegation) == "p" * 8
    body = SimpleNamespace(parent_session_id="q" * 8)
    with pytest.raises(HTTPException) as refused:
        await sessions_router._resolve_parent(None, None, body, delegation)
    assert refused.value.status_code == 422


# ---- latest recorded commit ------------------------------------------------------------

async def test_last_commit_is_the_newest_recorded_commit(client):
    sid, _ = await _open(client, "claude-code:committer")
    row = (await client.get(f"/api/sessions/{sid}")).json()
    assert row["last_commit"] is None and row["last_commit_at"] is None
    for h in (HASH_A, HASH_B):
        r = await client.post(f"/api/sessions/{sid}/commits",
                              json={"session_id": sid, "commit_hash": h, "message": "m"})
        assert r.status_code == 201, r.text
    row = (await client.get(f"/api/sessions/{sid}")).json()
    assert row["commit_count"] == 2 and row["last_commit"] == HASH_B
    assert row["last_commit_at"] is not None
    listed = {s["id"]: s for s in (await client.get("/api/sessions?status=active")).json()}
    assert listed[sid]["last_commit"] == HASH_B


# ---- branch of the repo the session works in ---------------------------------------------

def _repo(path, branch):
    path.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)
    run("init", "-q", "-b", branch)
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")


def test_branch_is_read_from_the_named_repo(tmp_path):
    _repo(tmp_path / "repo", "feat/lineage")
    assert get_git_branch(str(tmp_path / "repo")) == "feat/lineage"


def test_unreadable_repo_gives_no_branch(tmp_path):
    assert get_git_branch(str(tmp_path / "missing")) == ""
    (tmp_path / "plain").mkdir()
    assert get_git_branch(str(tmp_path / "plain")) in ("",)  # not a git repo


# ---- end to end through the MCP start_session a subagent uses --------------------------

@pytest.mark.asyncio
async def test_mcp_subagent_session_is_linked_on_the_server_with_its_repo_branch(wired, tmp_path):
    repo = tmp_path / "repo"
    _repo(repo, "feat/sub")
    parent = await _start_as(wired, None, "coordinator", ["src/parent.py"], repo)
    text = await _call_as(wired, AGENT_A, "start_session", description="worker A",
                          scope=["src/a.py"], repo_root=str(repo))
    child = text.split("Session ID: ")[1].split()[0]
    row = await _row(wired, child)
    assert row["parent_session_id"] == parent
    assert row["branch"] == "feat/sub"
    assert (await _row(wired, parent))["parent_session_id"] is None
