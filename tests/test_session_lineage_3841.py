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


async def test_a_delegation_record_alone_does_not_link_a_parent():
    """Review r1 S1: creating a delegation proves the OS account, not the parent
    session, so a delegated child is linked only with the parent's capability."""
    delegation = SimpleNamespace(parent_session_id="p" * 8)
    body = SimpleNamespace(parent_session_id=None)
    assert await sessions_router._resolve_parent(None, None, body, delegation) is None
    body = SimpleNamespace(parent_session_id="q" * 8)
    with pytest.raises(HTTPException) as refused:
        await sessions_router._resolve_parent(None, None, body, delegation)
    assert refused.value.status_code == 422


async def test_an_external_reviewer_capability_is_never_parent_proof(client):
    """Review r1 S3: a messaging-only external capability is refused in the parent
    header by the global guard, and an external session cannot be a parent."""
    ext = await client.post("/api/sessions", json={
        "agent": "chatgpt-connector", "developer": "oauth:tower-chatgpt"})
    assert ext.status_code == 201, ext.text
    before = await _count(client)
    r = await _start(client, "claude-code:child", parent_session_id=ext.json()["id"],
                     headers={"X-ATS-Parent-Approval-Token": ext.headers["X-ATS-Approval-Token"]})
    assert r.status_code == 403, r.text
    assert await _count(client) == before


# ---- SessionStart placeholder claims (review r1 C1) --------------------------------------

async def _placeholder(client, key, agent="claude-code:cccc3841"):
    from ai_team_sync.session_marker import AUTOREG_DESCRIPTION
    r = await client.post("/api/sessions", json={
        "developer": "patrick", "agent": agent, "scope": [],
        "description": AUTOREG_DESCRIPTION, "lifecycle_key": key})
    assert r.status_code == 201, r.text
    return r.json()["id"], {"X-ATS-Approval-Token": r.headers["X-ATS-Approval-Token"]}


def _claim(key, pid, **extra):
    return {"developer": "patrick", "agent": "claude-code:cccc3841", "scope": [],
            "description": "real work", "lifecycle_key": key, "adopt_session_id": pid, **extra}


async def test_a_placeholder_cannot_be_adopted_as_its_own_child(client):
    pid, token = await _placeholder(client, "lifecycle-3841-self")
    r = await client.post("/api/sessions", json=_claim("lifecycle-3841-self", pid,
                                                       parent_session_id=pid),
                          headers={**token, "X-ATS-Parent-Approval-Token":
                                   token["X-ATS-Approval-Token"]})
    assert r.status_code == 422, r.text
    assert (await client.get(f"/api/sessions/{pid}")).json()["parent_session_id"] is None


async def test_a_claim_retry_naming_another_parent_is_not_the_original_claim(client):
    pid, token = await _placeholder(client, "lifecycle-3841-retry")
    first = await client.post("/api/sessions", json=_claim("lifecycle-3841-retry", pid),
                              headers=token)
    assert first.status_code in (200, 201), first.text
    exact = await client.post("/api/sessions", json=_claim("lifecycle-3841-retry", pid),
                              headers=token)
    assert exact.status_code == 200, "an exact retry still returns the original row"
    other, other_token = await _open(client, "claude-code:other-parent")
    changed = await client.post(
        "/api/sessions", json=_claim("lifecycle-3841-retry", pid, parent_session_id=other),
        headers={**token, "X-ATS-Parent-Approval-Token": other_token})
    assert changed.status_code == 409, changed.text
    assert changed.json()["detail"]["error"] == "lifecycle_already_claimed"
    unknown = await client.post(
        "/api/sessions", json=_claim("lifecycle-3841-retry", pid,
                                     parent_session_id="6bf35b97-c984-49ad-80b1-60b8eaaff270"),
        headers=token)
    assert unknown.status_code == 409, unknown.text
    assert (await client.get(f"/api/sessions/{pid}")).json()["parent_session_id"] is None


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


def test_an_inherited_git_dir_cannot_redirect_the_branch(tmp_path, monkeypatch):
    """Review r1 C2: GIT_DIR in the environment made git answer for another repo."""
    from ai_team_sync.git_utils import repo_branch
    _repo(tmp_path / "main", "main")
    _repo(tmp_path / "work", "feat/work")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "main" / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "main"))
    assert repo_branch(str(tmp_path / "work")) == "feat/work"
    assert get_git_branch(str(tmp_path / "work")) == "feat/work"


def test_the_delegate_launcher_sends_the_childs_repo_branch():
    """Review r1 C2: a delegated child started with no branch."""
    import inspect
    from ai_team_sync import cli
    source = inspect.getsource(cli)
    child_post = source[source.index('"agent": f"{worker}:delegate"'):]
    child_post = child_post[:child_post.index("})")]
    assert '"branch": _repo_branch(repo or "")' in child_post


@pytest.mark.parametrize("url", ["http://localhost:8400", "http://127.0.0.1:8400",
                                 "http://[::1]:8400", "http://127.1:8400",
                                 "http://2130706433:8400", "http://localhost.:8400",
                                 "http://ats.example:8400"])
async def test_ats_is_never_reached_through_an_env_proxy(monkeypatch, url):
    """Review r1 S2 + confirmation 04946ace: httpx forwards plain-HTTP headers
    (session capabilities) to an environment proxy; no ATS URL spelling may use one."""
    from ai_team_sync.mcp import server as mcp_server
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr(mcp_server, "SERVER_URL", url)
    async with mcp_server._ats_http(timeout=1.0) as c:
        assert c.trust_env is False


def test_delegate_without_repo_ignores_an_inherited_git_dir(tmp_path, monkeypatch):
    """Confirmation 04946ace C2: with --repo omitted, `ats delegate` discovered the
    repository through inherited GIT_DIR/GIT_WORK_TREE and recorded the wrong
    checkout and branch for the child."""
    import json as _json
    import httpx as _httpx
    from click.testing import CliRunner
    from ai_team_sync import cli, launch_spec

    _repo(tmp_path / "main", "main")
    _repo(tmp_path / "work", "feat/work")
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "main" / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "main"))
    posts = []

    def handler(request):
        if request.method == "POST" and request.url.path == "/api/delegations":
            return _httpx.Response(201, json={"id": "d-lineage", "mode": "VERIFY",
                                              "lease_expires_at": "2026-12-03T00:00:00Z"})
        if request.method == "POST" and request.url.path == "/api/sessions":
            posts.append(_json.loads(request.content))
            return _httpx.Response(201, json={"id": "child-lineage"},
                                   headers={"X-ATS-Approval-Token": "cap"})
        return _httpx.Response(200, json={})

    real_client = _httpx.Client
    monkeypatch.setattr(cli.httpx, "Client",
                        lambda *a, **k: real_client(transport=_httpx.MockTransport(handler),
                                                    base_url="http://localhost:8400"))
    monkeypatch.setattr(launch_spec, "validate_launchable",
                        lambda worker, mode, repo=None: (None, "/usr/bin/codex"))
    monkeypatch.setattr(cli, "_server_url", lambda: "http://localhost:8400")

    def no_spawn(*a, **k):  # stop right after the child exists; nothing is launched
        raise launch_spec.RoutingFailure("test: no worker")
    monkeypatch.setattr(launch_spec, "build_launch", no_spawn)
    # Not --dry-run: since #3843 a dry run creates no child session at all.
    CliRunner().invoke(cli.cli, [
        "delegate", "--worker", "codex", "--mode", "VERIFY", "--parent-session", "p-lineage",
        "--objective", "review", "--acceptance", "verdict"])
    assert posts and posts[0]["repo_root"] == str((tmp_path / "work").resolve())
    assert posts[0]["branch"] == "feat/work"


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
