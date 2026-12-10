"""#3800: delegated-agent repository anchoring, and the findings of its review.

Reviews: e7c25f70 (Codex, BLOCK, on ceede6a..16eec98) and the final #3913
confirmation 318f3ba6 (BLOCK on two items that live in the same code). One test
per demonstrated finding, in-process against the real app (conftest `client`),
plus real git where a finding needs it.
"""
from __future__ import annotations

import os
import subprocess

import pytest
from sqlalchemy import update

from ai_team_sync.models import Session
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
