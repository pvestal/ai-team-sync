"""#3800: delegated-agent repository anchoring, and the findings of its review.

Reviews: e7c25f70 (Codex, BLOCK, on ceede6a..16eec98) and the final #3913
confirmation 318f3ba6 (BLOCK on two items that live in the same code). One test
per demonstrated finding, in-process against the real app (conftest `client`),
plus real git where a finding needs it.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest
from sqlalchemy import update

from ai_team_sync.models import ScopeLock, Session
from ai_team_sync.repo_files import RepoContext
from ai_team_sync.routers.sessions import stored_anchor
from tests.test_caller_identity_2741 import (  # noqa: F401  (fixtures)
    EXEC_UID, OTHER_UID, _create, _sid, _worktree_pair, bound_registry, fresh_registry, peer)


async def _check(client, root, path):
    done = await client.post("/api/locks/check", json={"paths": [path], "repo_root": root})
    assert done.status_code == 200, done.text
    return done.json()[0]["locked"]


async def _precommit(client, root, path, session_id=""):
    done = await client.post("/api/git/pre-commit-check", json={
        "staged_files": [path], "repo_root": root, "session_id": session_id})
    assert done.status_code == 200, done.text
    return done.json()["can_proceed"]


async def _stored(client, sid):
    return (await client.get(f"/api/sessions/{sid}")).json()["repo_root"]


# --- e7c25f70 (a): an absolute path inside the worktree is still answered -------------------

async def test_an_absolute_path_in_the_worktree_is_covered_by_the_sessions_relative_lock(
        client, peer, tmp_path):
    """Before #3800 the session was stored under the worktree, so its relative
    lock covered `<worktree>/src/a.py`. Stored under the main checkout, it
    still does, whatever root the caller gives."""
    main, wt, other_wt = _worktree_pair(tmp_path)
    holder = await _sid(client, peer, OTHER_UID, "claude-code:holder", ["src/a.py"],
                        repo_root=wt, lock_mode="exclusive")
    assert await _stored(client, holder) == main
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    for root in (main, wt, other_wt, ""):
        assert await _check(client, root, f"{wt}/src/a.py") is True, root
        assert await _precommit(client, root, f"{wt}/src/a.py", third) is False, root
    for root in (main, wt, other_wt):
        assert await _check(client, root, "src/a.py") is True, root
    assert await _check(client, main, f"{main}/src/a.py") is True
    # a file the lock does not name, and the same relative path in another repository
    assert await _check(client, main, f"{wt}/src/zzz.py") is False
    assert await _check(client, str(tmp_path / "elsewhere"), "src/a.py") is False


# --- e7c25f70 (b): identity-bound sessions are exactly as before ------------------------------

async def test_an_identity_bound_session_keeps_the_worktree_it_named(client, bound_registry,
                                                                     peer, tmp_path):
    main, wt, _ = _worktree_pair(tmp_path)
    bound = await _sid(client, peer, EXEC_UID, "echo-executor:run", ["src/**"], repo_root=wt)
    unbound = await _sid(client, peer, OTHER_UID, "codex:delegate", repo_root=wt)
    assert await _stored(client, bound) == wt
    assert await _stored(client, unbound) == main


async def test_a_bound_holders_lock_is_read_as_stored_only(client, bound_registry, peer,
                                                           tmp_path):
    """A bound holder anchored to the main checkout: a caller asking with a
    linked-worktree root and a relative path was NOT answered by it before, and
    is not now. A bound holder anchored to its worktree answers that worktree's
    callers, as before, and not the main checkout's."""
    main, wt, _ = _worktree_pair(tmp_path)
    await _sid(client, peer, EXEC_UID, "echo-executor:main", ["src/**"], repo_root=main)
    assert await _check(client, main, "src/a.py") is True
    assert await _check(client, wt, "src/a.py") is False

    main2, wt2, _ = _worktree_pair(tmp_path / "second")
    await _sid(client, peer, EXEC_UID, "echo-executor:wt", ["src/**"], repo_root=wt2)
    assert await _check(client, wt2, "src/a.py") is True
    assert await _check(client, main2, "src/a.py") is False


def test_delegate_sends_the_launch_directory_and_lets_the_server_decide(monkeypatch, tmp_path):
    """The CLI mapped the worktree to the main checkout before the server knew
    whether the child is identity-bound, which moved a bound child's anchor."""
    import subprocess as sp_mod

    from click.testing import CliRunner

    from ai_team_sync import launch_spec
    from tests.test_delegation_orphans_3843 import _ats, _cli_harness

    main, wt, _ = _worktree_pair(tmp_path)
    calls = []
    cli = _cli_harness(monkeypatch, _ats(calls))
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir(mode=0o700)
    monkeypatch.setattr(launch_spec, "build_launch", lambda *a, **k: type(
        "L", (), {"argv": ["true"], "resolved_binary": "/usr/bin/codex",
                  "cwd": None, "stdin": None})())
    real_run = sp_mod.run
    monkeypatch.setattr(sp_mod, "run", lambda argv, *a, **k: (
        sp_mod.CompletedProcess(argv, 0, stdout="done", stderr="") if argv == ["true"]
        else real_run(argv, *a, **k)))
    CliRunner().invoke(cli.cli, [
        "delegate", "--worker", "codex", "--mode", "IMPLEMENT", "--parent-session", "p-3843",
        "--repo", wt, "--scope", "src/a.py", "--objective", "x", "--acceptance", "y"])
    child = next(body for m, path, _h, body in calls if m == "POST" and path == "/api/sessions")
    assert child["repo_root"] == wt
    assert not hasattr(cli, "_anchor_for")


# --- e7c25f70 (c): only the exact string of an actual linked worktree is mapped ----------------

def test_stored_anchor_inspects_the_path_exactly_as_given(tmp_path):
    main, wt, _ = _worktree_pair(tmp_path)
    assert stored_anchor(wt) == main
    assert stored_anchor(wt + "/") == main
    assert stored_anchor(main) == main
    for other in (wt + " ", " " + wt, wt + "\n", wt + "/src", str(tmp_path / "missing"),
                  "relative/path", "", None, 7):
        assert stored_anchor(other) == other, repr(other)
    assert not os.path.exists(wt + " ")


# --- e7c25f70 (e): an absolute pattern in a repository nested inside a checkout ---------------

def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout.strip()


def test_an_absolute_pattern_in_a_repository_nested_in_a_checkout_is_refused(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    (main / "src").mkdir()
    (main / "src" / "a.py").write_text("a\n")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "base")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "--detach", str(linked))
    nested = linked / "vendor" / "other-project"          # somebody else's repository
    nested.mkdir(parents=True)
    _git(nested, "init", "-q", "-b", "main")
    (nested / "lib.py").write_text("x\n")

    ctx = RepoContext()
    refused = ctx.unbacked_reason(f"{nested}/lib.py", str(main))
    assert refused is not None and refused[1] == "pattern_outside_repo_root"
    for where in (main, linked):                           # the repository's own files, either checkout
        assert ctx.unbacked_reason(f"{where}/src/a.py", str(main)) is None
    refused = RepoContext().unbacked_reason(str(tmp_path / "unrelated" / "x.py"), str(main))
    assert refused is not None and refused[1] == "pattern_outside_repo_root"


# --- 318f3ba6 item 1: no transfer to or from an identity-bound session --------------------------

@pytest.mark.parametrize("direction", ["to_bound", "from_bound"])
async def test_a_transfer_involving_an_identity_bound_session_is_refused(
        client, bound_registry, peer, db_session, tmp_path, direction):
    """A legacy unbound session still stored under the worktree path and a
    bound session anchored to the same path have IDENTICAL stored anchors. A
    bound holder's lock is read as stored only, so moving the lock would drop
    its main-checkout reading and clear a caller asking about the main
    checkout. Refused; that caller stays blocked."""
    main, wt, _ = _worktree_pair(tmp_path)
    # Both sessions belong to ONE account (a transfer needs that); only the
    # executor-class label is identity-bound.
    legacy = await _sid(client, peer, EXEC_UID, "claude-code:legacy", ["src/a.py"],
                        repo_root=main, lock_mode="exclusive")
    assert (await client.get(f"/api/sessions/{legacy}")).json().get("bound_worker", "") in ("", None)
    await db_session.execute(update(Session).where(Session.id == legacy).values(repo_root=wt))
    await db_session.commit()
    bound = await _sid(client, peer, EXEC_UID, "echo-executor:run", ["src/b.py"], repo_root=wt)
    assert await _stored(client, legacy) == wt == await _stored(client, bound)
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    assert await _precommit(client, main, "src/a.py", third) is False

    giver, receiver = (legacy, bound) if direction == "to_bound" else (bound, legacy)
    peer["uid"] = EXEC_UID
    refused = await client.post("/api/locks/transfer", json={
        "from_session_id": giver, "to_session_id": receiver},
        headers={"X-ATS-Approval-Token": client.session_tokens[giver]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error"] == "identity_bound_session"
    holders = {(l["session_id"], l["pattern"]) for l in (await client.get("/api/locks")).json()}
    assert (legacy, "src/a.py") in holders and (bound, "src/a.py") not in holders
    assert await _precommit(client, main, "src/a.py", third) is False


# --- 318f3ba6 item 4: a relative backlink through a symlink and `..` -----------------------------

def test_a_relative_backlink_through_a_symlink_reaches_what_the_kernel_reaches(tmp_path,
                                                                               monkeypatch):
    """`sym/../wt/.git` with `sym` a symlink: collapsed lexically it names an
    absent path beside the registration; the kernel follows the symlink first
    and reaches a live checkout. It must read as live and never be named for
    deletion."""
    from ai_team_sync.hooks import commit_guard as cg

    common = tmp_path / "repo" / ".git"
    admin = common / "worktrees" / "live-link"
    admin.mkdir(parents=True)
    far = tmp_path / "far"
    (far / "deep").mkdir(parents=True)
    checkout = far / "wt"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: x\n")
    (admin / "sym").symlink_to(far / "deep")
    (admin / "gitdir").write_text("sym/../wt/.git\n")
    assert os.path.lexists(admin / "sym" / ".." / "wt" / ".git")
    assert not os.path.lexists(os.path.normpath(admin / "sym" / ".." / "wt" / ".git"))
    monkeypatch.chdir(tmp_path)
    os.chmod(admin, 0o555)
    try:
        blockers = cg.maintenance_blockers(common)
        note = cg.maintenance_note("abcdef1234", str(common), str(tmp_path / "repo"), blockers)
    finally:
        os.chmod(admin, 0o755)
    assert [(b[0], b[3]) for b in blockers] == [("live-link", "live")]
    assert blockers[0][2] == str(checkout)
    assert "deletes exactly" not in note


# --- 2d822979 item A: directory queries keep their directory form ----------------------------

@pytest.mark.parametrize("suffix", ["/", "/.", "/child/..", "/. "])
async def test_3800_a_absolute_worktree_directory_keeps_recursive_lock_coverage(
        client, peer, tmp_path, suffix):
    main, wt, other_wt = _worktree_pair(tmp_path)
    await _sid(client, peer, OTHER_UID, "claude-code:holder", ["src/**"],
               repo_root=wt, lock_mode="exclusive")
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    for root in (main, wt, other_wt, ""):
        query = f"{wt}/src{suffix}"
        assert await _check(client, root, query)
        assert not await _precommit(client, root, query, third)
    assert not await _check(client, main, f"{wt}/src")


# --- 2d822979 item C: ordinary roots keep their trailing slashes -------------------------------

async def test_3800_c_only_a_linked_worktree_root_is_rewritten(client, peer, tmp_path):
    main, wt, _ = _worktree_pair(tmp_path)
    for original in (main + "/", main + "//", wt + "/src/", str(tmp_path / "missing") + "/", "/"):
        assert stored_anchor(original) == original
    assert stored_anchor(wt + "/") == main
    holder = await _sid(client, peer, OTHER_UID, "codex:delegate", repo_root=main + "/")
    assert await _stored(client, holder) == main + "/"


# --- 2d822979 item E: Git registrations alone do not establish membership ---------------------

def test_3800_e_a_replacement_repository_at_a_registered_worktree_is_refused(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    (main / "a.py").write_text("base\n")
    _git(main, "add", "a.py")
    _git(main, "commit", "-qm", "base")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "--detach", str(linked))
    assert RepoContext().unbacked_reason(str(linked / "a.py"), str(main)) is None

    linked.rename(tmp_path / "moved")
    linked.mkdir()
    _git(linked, "init", "-q", "-b", "main")
    (linked / "a.py").write_text("different repository\n")
    assert f"worktree {linked}" in _git(main, "worktree", "list", "--porcelain")
    refused = RepoContext().unbacked_reason(str(linked / "a.py"), str(main))
    assert refused is not None and refused[1] == "pattern_outside_repo_root"


# --- 2d822979 item 1: transfer compares the stored anchors ----------------------------------

async def test_3800_item_1_transfer_refuses_whitespace_difference_between_stored_anchors(
        client, peer, db_session, tmp_path):
    main, wt, _ = _worktree_pair(tmp_path)
    giver = await _sid(client, peer, OTHER_UID, "codex:delegate", ["src/a.py"],
                       repo_root=main, lock_mode="exclusive")
    await db_session.execute(update(Session).where(Session.id == giver).values(repo_root=wt))
    await db_session.commit()
    receiver = await _sid(client, peer, OTHER_UID, "claude-code:receiver", repo_root=wt + " ")
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    assert await _stored(client, giver) == wt and await _stored(client, receiver) == wt + " "
    assert not await _precommit(client, main, "src/a.py", third)

    refused = await client.post("/api/locks/transfer", json={
        "from_session_id": giver, "to_session_id": receiver},
        headers={"X-ATS-Approval-Token": client.session_tokens[giver]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error"] == "different_repository"
    assert not await _precommit(client, main, "src/a.py", third)


async def test_3800_item_1_transfer_refuses_lane_merge_that_would_lose_directory_coverage(
        client, peer, db_session, tmp_path):
    main, _, _ = _worktree_pair(tmp_path)
    giver = await _sid(client, peer, OTHER_UID, "codex:delegate", ["src/future/"], repo_root=main)
    receiver = await _sid(client, peer, OTHER_UID, "claude-code:receiver", ["src/future"],
                          repo_root=main)
    await db_session.execute(update(ScopeLock).where(
        ScopeLock.session_id.in_([giver, receiver])).values(mode="exclusive"))
    await db_session.commit()
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    assert not await _precommit(client, main, "src/future/", third)

    refused = await client.post("/api/locks/transfer", json={
        "from_session_id": giver, "to_session_id": receiver},
        headers={"X-ATS-Approval-Token": client.session_tokens[giver]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error"] == "lane_coverage_mismatch"
    assert not await _precommit(client, main, "src/future/", third)


# --- 2d822979 item 4: preserve the backlink's path bytes ------------------------------------

@pytest.mark.parametrize("backlink, expected", [
    (b" leading/.git\n", "live"),
    (b"checkout/.git \n", "live"),
    (b"checkout/.git\n\n", "live"),
    (b"checkout/.git\r\n", "live"),
    (b"\n", "unknown"),
    (b"checkout/.git\x00\n", "unknown"),
])
def test_3800_item_4_maintenance_preserves_link_path_whitespace(
        tmp_path, monkeypatch, backlink, expected):
    from ai_team_sync.hooks import commit_guard as cg

    common = tmp_path / ".git"
    admin = common / "worktrees" / "backlink"
    admin.mkdir(parents=True)
    if expected == "live":
        path = admin / os.fsdecode(backlink.removesuffix(b"\n"))
        path.parent.mkdir()
        path.touch()
    (admin / "gitdir").write_bytes(backlink)
    real_access = os.access

    def access(path, mode):
        if os.fspath(path) == str(admin) and mode == os.W_OK | os.X_OK:
            return False
        return real_access(path, mode)

    monkeypatch.setattr(cg.os, "access", access)
    blockers = cg.maintenance_blockers(common)
    assert [(b[0], b[3]) for b in blockers] == [("backlink", expected)]
    assert "deletes exactly" not in cg.maintenance_note("abcdef1234", str(common),
                                                       str(tmp_path), blockers)


# --- H: a delegated child keeps its lanes protected when it completes ------------------------

async def _implement_child(client, peer, parent, repo_root, scope):
    response = await client.post("/api/delegations", json={
        "parent_session_id": parent, "delegated_worker": "codex", "mode": "IMPLEMENT",
        "repo_root": repo_root, "scope": scope, "objective": "implement", "acceptance": "tests"})
    assert response.status_code == 201, response.text
    return await _sid(client, peer, OTHER_UID, "codex:delegate", scope,
                      repo_root=repo_root, delegation_id=response.json()["id"])


@pytest.mark.parametrize("method, suffix", [("PATCH", ""), ("POST", "/complete")])
async def test_3800_h_owner_completion_hands_live_locks_to_delegation_parent(
        client, peer, tmp_path, db_session, caplog, method, suffix):
    from datetime import datetime, timedelta, timezone

    main, wt, _ = _worktree_pair(tmp_path)
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent",
                        ["src/shared.py", "src/parent.py"], repo_root=main)
    child = await _implement_child(client, peer, parent, wt,
                                   ["src/a.py", "src/shared.py", "src/parent.py", "src/expired.py"])
    before = (await client.get("/api/locks")).json()
    child_locks = {row["pattern"]: row["id"] for row in before
                   if row["session_id"] == child}
    parent_lock = next(row["id"] for row in before if row["session_id"] == parent
                       and row["pattern"] == "src/parent.py")
    # This lane already exists on both sessions. Model an exclusive child
    # claim without requiring the acquisition API to admit an overlap.
    await db_session.execute(update(ScopeLock).where(
        ScopeLock.id.in_([child_locks["src/shared.py"], parent_lock])).values(mode="exclusive"))
    await db_session.execute(update(ScopeLock).where(
        ScopeLock.id == child_locks["src/expired.py"]).values(
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await db_session.commit()
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    assert not await _precommit(client, main, "src/shared.py", third)

    caplog.set_level("INFO", logger="ai_team_sync.routers.sessions")
    route = f"/api/sessions/{child}{suffix}"
    denied = await client.request(method, route, json={"status": "completed"},
                                  headers={"X-ATS-Approval-Token": client.session_tokens[parent]})
    assert denied.status_code == 403, denied.text
    completed = await client.request(method, route, json={"status": "completed"},
                                     headers={"X-ATS-Approval-Token": client.session_tokens[child]})
    assert completed.status_code == 200, completed.text
    assert not await _precommit(client, main, "src/shared.py", third)
    body = completed.json()
    assert body["status"] == "completed" and body["lock_count"] == 0
    assert body["scope"] == ["src/expired.py"]
    assert body["lock_handoff"]["parent_session_id"] == parent
    assert body["lock_handoff"]["count"] == 3
    parent_state = (await client.get(f"/api/sessions/{parent}")).json()
    assert set(parent_state["scope"]) == {"src/a.py", "src/shared.py", "src/parent.py"}
    rows = (await client.get("/api/locks")).json()
    assert {(row["session_id"], row["pattern"], row["id"]) for row in rows} == {
        (parent, "src/a.py", child_locks["src/a.py"]),
        (parent, "src/shared.py", child_locks["src/shared.py"]),
        (parent, "src/parent.py", parent_lock),
    }
    assert all(child in row["reason"] for row in rows if row["id"] != parent_lock)
    assert any(child in message and parent in message for message in caplog.messages)


@pytest.mark.parametrize(("parent_change", "reason"), [
    ({"status": "paused"}, "receiver_not_active"),
    ({"repo_root": "/different-checkout"}, "different_repository"),
    ({"creator_uid": EXEC_UID}, "session_not_yours"),
    ({"bound_uid": OTHER_UID}, "identity_bound_session"),
])
async def test_3800_h_owner_completion_releases_locks_if_transfer_is_refused(
        client, peer, db_session, tmp_path, parent_change, reason):
    main, wt, _ = _worktree_pair(tmp_path)
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent", repo_root=main)
    child = await _implement_child(client, peer, parent, wt, ["src/a.py"])
    await db_session.execute(update(Session).where(Session.id == parent).values(**parent_change))
    await db_session.commit()

    completed = await client.patch(f"/api/sessions/{child}", json={"status": "completed"},
                                   headers={"X-ATS-Approval-Token": client.session_tokens[child]})
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"
    assert completed.json()["lock_handoff"] == {"parent_session_id": parent, "count": 0,
                                                "reason": reason}
    assert not (await client.get("/api/locks")).json()


async def test_3800_h_a_refusal_rolls_back_an_in_progress_handoff(
        client, peer, db_session, tmp_path, monkeypatch):
    from ai_team_sync.routers import locks

    main, wt, _ = _worktree_pair(tmp_path)
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent", repo_root=main)
    child = await _implement_child(client, peer, parent, wt, ["src/a.py"])
    move = locks._move_locks

    async def fail_after_moving(db, body, request):
        await move(db, body, request)
        await db.flush()
        raise RuntimeError("handoff failed")

    monkeypatch.setattr(locks, "_move_locks", fail_after_moving)
    completed = await client.patch(f"/api/sessions/{child}", json={"status": "completed"},
                                   headers={"X-ATS-Approval-Token": client.session_tokens[child]})
    assert completed.status_code == 200, completed.text
    assert completed.json()["scope"] == ["src/a.py"]
    assert completed.json()["lock_handoff"]["reason"] == "handoff_failed"
    assert not (await client.get("/api/locks")).json()
    assert (await client.get(f"/api/sessions/{parent}")).json()["scope"] == []


def test_3800_h_supervisor_does_not_report_failed_transfer_for_a_completed_child(monkeypatch):
    import httpx

    from tests.test_delegation_orphans_3843 import _cli_harness

    def already_completed(request):
        assert request.url.path == "/api/locks/transfer"
        return httpx.Response(409, json={"detail": {"error": "giver_not_live",
                                                   "message": "already completed"}})

    cli = _cli_harness(monkeypatch, already_completed)
    assert cli._handoff_child_locks("http://localhost:8400", "child", "parent", "token") == (0, "")


# --- Independent review of 35e4a82: preserve the original lexical placement ---

@pytest.fixture
def real_worktrees(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    for name in ("src/a.py", "src/b.py", "sub/f.py"):
        file = main / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("pass\n")
    _git(main, "add", "-A")
    _git(main, "commit", "-qm", "base")
    worktree = tmp_path / "linked"
    second = tmp_path / "linked-second"
    for checkout in (worktree, second):
        _git(main, "worktree", "add", "-q", "--detach", str(checkout))
    return str(main), str(worktree), str(second)


@pytest.mark.parametrize("spelling", ["subdirectory", "nested-repo", "removed-worktree"])
async def test_p1_check_keeps_the_original_worktree_placement(
        client, peer, real_worktrees, spelling):
    main, worktree, _ = real_worktrees
    pattern = "sub/f.py" if spelling == "nested-repo" else "src/a.py"
    holder = await _sid(client, peer, OTHER_UID, "claude-code:holder", [pattern],
                        repo_root=worktree)
    assert await _stored(client, holder) == main
    assert await _check(client, main, pattern)
    if spelling == "subdirectory":
        root, path = f"{worktree}/src", "a.py"
    else:
        if spelling == "nested-repo":
            _git(f"{worktree}/sub", "init", "-q", "-b", "main")
        else:
            _git(main, "worktree", "remove", worktree)
        root, path = "", f"{worktree}/{pattern}"
    assert await _check(client, root, path)


async def test_p1_precommit_keeps_the_original_worktree_placement(client, peer, real_worktrees):
    main, worktree, _ = real_worktrees
    await _sid(client, peer, OTHER_UID, "claude-code:holder", ["src/a.py"],
               repo_root=worktree, lock_mode="exclusive")
    third = await _sid(client, peer, OTHER_UID, "claude-code:third", repo_root=main)
    assert not await _precommit(client, main, "src/a.py", third)
    assert not await _precommit(client, f"{worktree}/src", "a.py", third)


async def test_p1_ownership_fallback_keeps_the_removed_worktrees_placement(
        client, peer, real_worktrees):
    main, worktree, _ = real_worktrees
    holder = await _sid(client, peer, OTHER_UID, "claude-code:holder", ["src/a.py"],
                        repo_root=worktree)
    _git(main, "worktree", "remove", worktree)
    response = await client.get("/api/locks/ownership", params={
        "repo_root": main, "paths": f"{worktree}/src/a.py"})
    assert response.status_code == 200, response.text
    assert [row["session_id"] for row in response.json()["paths"][0]["holders"]] == [holder]


async def test_p1_create_and_patch_remember_roots_as_stored_on_the_base(
        client, peer, db_session, real_worktrees):
    main, worktree, second = real_worktrees
    created = await _sid(client, peer, OTHER_UID, "claude-code:created", repo_root=worktree + "/")
    patched = await _sid(client, peer, OTHER_UID, "claude-code:patched", repo_root=worktree)
    moved = await client.patch(f"/api/sessions/{patched}", json={"repo_root": second + "/"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["repo_root"] == main
    assert json.loads((await db_session.get(Session, created)).remembered_roots) == [worktree + "/"]
    assert set(json.loads((await db_session.get(Session, patched)).remembered_roots)) == {
        worktree, second}


async def test_p1_completion_handoff_preserves_the_original_worktree_placement(
        client, peer, real_worktrees):
    main, worktree, _ = real_worktrees
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent", repo_root=main)
    child = await _implement_child(client, peer, parent, worktree, ["src/a.py"])
    completed = await client.patch(f"/api/sessions/{child}", json={"status": "completed"},
                                   headers={"X-ATS-Approval-Token": client.session_tokens[child]})
    assert completed.status_code == 200, completed.text
    assert completed.json()["lock_handoff"]["count"] == 1
    assert await _check(client, main, "src/a.py")
    assert await _check(client, f"{worktree}/src", "a.py")


async def test_p1_explicit_transfer_unions_both_worktree_placements(client, peer, real_worktrees):
    main, worktree, second = real_worktrees
    giver = await _sid(client, peer, OTHER_UID, "claude-code:giver", ["src/a.py"],
                       repo_root=worktree)
    receiver = await _sid(client, peer, OTHER_UID, "claude-code:receiver", ["src/b.py"],
                           repo_root=second)
    transfer = await client.post("/api/locks/transfer", json={
        "from_session_id": giver, "to_session_id": receiver},
        headers={"X-ATS-Approval-Token": client.session_tokens[giver]})
    assert transfer.status_code == 200, transfer.text
    assert await _check(client, main, "src/a.py")
    assert await _check(client, f"{worktree}/src", "a.py")
    assert await _check(client, f"{second}/src", "b.py")


async def test_p1_bound_holder_does_not_remember_or_read_an_extra_root(
        client, bound_registry, peer, db_session, real_worktrees):
    main, worktree, second = real_worktrees
    holder = await _sid(client, peer, EXEC_UID, "echo-executor:run", ["src/a.py"],
                        repo_root=worktree)
    row = await db_session.get(Session, holder)
    assert row.remembered_roots is None
    # Even an old or invalid row with a value cannot extend a bound lock's placement.
    row.remembered_roots = json.dumps([second])
    await db_session.commit()
    assert await _stored(client, holder) == worktree
    assert await _check(client, f"{worktree}/src", "a.py")
    assert not await _check(client, main, "src/a.py")
    assert not await _check(client, f"{second}/src", "a.py")


@pytest.mark.parametrize("invalid", ["", "{", '{"root": "invalid"}', '["/wrong", 7]'])
async def test_p1_invalid_remembered_roots_leave_the_stored_placement_readable(
        client, peer, db_session, real_worktrees, invalid):
    main, worktree, _ = real_worktrees
    holder = await _sid(client, peer, OTHER_UID, "claude-code:holder", ["src/a.py"],
                        repo_root=worktree)
    row = await db_session.get(Session, holder)
    assert row.remembered_roots is not None
    row.remembered_roots = invalid
    await db_session.commit()
    assert await _check(client, main, "src/a.py")
    assert not await _check(client, f"{worktree}/src", "a.py")
    assert not await _check(client, "/wrong/src", "a.py")


async def test_item_2_patch_can_repeat_a_legacy_worktree_root_with_live_locks(
        client, peer, db_session, real_worktrees):
    main, worktree, _ = real_worktrees
    holder = await _sid(client, peer, OTHER_UID, "claude-code:holder", ["src/a.py"], repo_root=main)
    await db_session.execute(update(Session).where(Session.id == holder).values(repo_root=worktree))
    await db_session.commit()
    answer = await client.patch(f"/api/sessions/{holder}", json={"repo_root": worktree + "/"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["repo_root"] == worktree
    assert answer.json()["lock_count"] == 1


async def test_item_2_lifecycle_adoption_and_retry_accept_the_legacy_worktree_root(
        client, peer, db_session, real_worktrees):
    from ai_team_sync.session_marker import AUTOREG_DESCRIPTION

    main, worktree, _ = real_worktrees
    key = "lifecycle-3800-legacy"
    agent = "claude-code:holder"
    holder = await _sid(client, peer, OTHER_UID, agent, ["src/a.py"], repo_root=main,
                        description=AUTOREG_DESCRIPTION, lifecycle_key=key)
    await db_session.execute(update(Session).where(Session.id == holder).values(repo_root=worktree))
    await db_session.commit()
    claim = {"developer": "t", "agent": agent, "scope": [], "repo_root": worktree,
             "description": "claimed", "lifecycle_key": key, "adopt_session_id": holder}
    headers = {"X-ATS-Approval-Token": client.session_tokens[holder]}
    for _ in range(2):
        answer = await client.post("/api/sessions", json=claim, headers=headers)
        assert answer.status_code == 200, answer.text
        assert answer.json()["id"] == holder
        assert answer.json()["repo_root"] == worktree
        assert answer.json()["lock_count"] == 1


# --- The owner-completion handoff does not apply to these completion paths ---

async def test_t_reaping_an_implement_child_releases_its_locks(
        client, peer, db_session, real_worktrees):
    from ai_team_sync.background_tasks import auto_complete_stale_sessions
    from tests.test_abandoned_sessions_3844 import _age

    main, worktree, _ = real_worktrees
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent", repo_root=main)
    child = await _implement_child(client, peer, parent, worktree, ["src/a.py"])
    assert await _check(client, main, "src/a.py")
    await _age(db_session, child, days=2)
    assert await auto_complete_stale_sessions(db_session) == 1
    row = await db_session.get(Session, child, populate_existing=True)
    assert row.status == "completed" and row.auto_completed
    assert (await client.get(f"/api/sessions/{parent}")).json()["scope"] == []
    assert not await _check(client, main, "src/a.py")


async def test_t_releasing_an_abandoned_implement_child_releases_its_locks(
        client, peer, db_session, real_worktrees, monkeypatch):
    from ai_team_sync.abandoned_release import TICKETLESS_RELEASE_TICKET
    from ai_team_sync.routers import sessions
    from tests.test_abandoned_sessions_3844 import _age, _release, _ruling

    main, worktree, _ = real_worktrees
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent", repo_root=main)
    child = await _implement_child(client, peer, parent, worktree, ["src/a.py"])
    assert await _check(client, main, "src/a.py")
    await _age(db_session, child, days=2)

    async def operator_ruling(_question_id, _delivery_token):
        return _ruling(child, tower_task_id=TICKETLESS_RELEASE_TICKET)

    monkeypatch.setattr(sessions, "operator_release_ruling", operator_ruling)
    released = await _release(client, child, parent, client.session_tokens[parent])
    assert released.status_code == 200, released.text
    assert released.json()["status"] == "completed"
    assert (await client.get(f"/api/sessions/{parent}")).json()["scope"] == []
    assert not await _check(client, main, "src/a.py")


async def test_t_owner_completion_of_a_verify_child_releases_its_locks(
        client, peer, db_session, real_worktrees):
    main, worktree, _ = real_worktrees
    parent = await _sid(client, peer, OTHER_UID, "claude-code:parent", repo_root=main)
    delegation = await client.post("/api/delegations", json={
        "parent_session_id": parent, "delegated_worker": "codex", "mode": "VERIFY",
        "repo_root": worktree, "scope": [], "objective": "verify", "acceptance": "tests"})
    assert delegation.status_code == 201, delegation.text
    child = await _sid(client, peer, OTHER_UID, "codex:delegate", repo_root=worktree,
                       delegation_id=delegation.json()["id"])
    # VERIFY cannot declare edit scope. Seed a live row so the mode gate is exercised.
    db_session.add(ScopeLock(session_id=child, pattern="src/a.py", mode="advisory"))
    await db_session.commit()
    assert await _check(client, main, "src/a.py")
    completed = await client.patch(f"/api/sessions/{child}", json={"status": "completed"},
                                   headers={"X-ATS-Approval-Token": client.session_tokens[child]})
    assert completed.status_code == 200, completed.text
    assert completed.json()["lock_handoff"] == {
        "parent_session_id": parent, "count": 0, "reason": "not_implement_delegation"}
    assert (await client.get(f"/api/sessions/{parent}")).json()["scope"] == []
    assert not await _check(client, main, "src/a.py")
