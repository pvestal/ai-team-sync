"""#3913: one Claude session, several ATS sessions, several linked worktrees.

The 2026-12-10 incident, end to end: real git repositories with linked
worktrees, the real ATS app on loopback with a temporary SQLite DB, the real
`ats` CLI and the real git hooks, each run as the subprocess a Claude Bash tool
would run.

Two governed repositories, `echo` and `studio`, each with one linked worktree.
The governed repositories live under ~/.cache (the edit guard skips /tmp).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ai_team_sync import git_hook_install as ghi
from tests.test_commit_guard_live import _cache_dir
import socket
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
CID = "cccccccc-0000-0000-0000-000000000003"
CID_OTHER = "dddddddd-0000-0000-0000-000000000004"
ATS = [sys.executable, "-c", "from ai_team_sync.cli import cli; cli()"]


def _run(args, cwd, env, check=True):
    done = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    if check:
        assert done.returncode == 0, f"{args}\n{done.stdout}\n{done.stderr}"
    return done


def _git(repo, *args, env, check=True):
    return _run(["git", *args], repo, env, check=check)


class World:
    def __init__(self, url, client, db, base, tmp_path):
        self.url, self.client, self.db, self.base = url, client, db, base
        self.base_env = {k: v for k, v in os.environ.items()
                         if not k.startswith(("ATS_", "CLAUDE", "GIT_"))}
        self.base_env.update(
            PYTHONPATH=str(SOURCE), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@t", ATS_DEVELOPER="pvestal")
        self.repos, self.worktrees = {}, {}
        for name in ("echo", "studio"):
            repo = base / name
            _git(base, "init", "-q", "-b", "main", str(repo), env=self.base_env)
            (repo / "src").mkdir()
            for rel in ("src/a.py", "src/b.py", "src/shared.py"):
                (repo / rel).write_text(f"# {name} {rel} v1\n")
            _git(repo, "add", ".", env=self.base_env)
            _git(repo, "commit", "-qm", "init", env=self.base_env)
            ghi.install(repo, ("pre-commit", "pre-merge-commit", "post-commit"),
                        python=sys.executable)
            self.repos[name] = os.path.realpath(repo)
            for wt in ("wt1", "wt2"):
                path = base / f"{name}-{wt}"
                _git(repo, "worktree", "add", "-q", "-b", f"fix/{name}-{wt}", str(path),
                     env=self.base_env)
                self.worktrees[f"{name}-{wt}"] = path
        config = self.config = tmp_path / "operator.toml"
        self.govern(self.repos.values())
        self.state = tmp_path / "state"
        self.state.mkdir(mode=0o700)
        self.base_env.update(ATS_SERVER_URL=url, ATS_OPERATOR_CONFIG=str(config),
                             ATS_STATE_DIR=str(self.state),
                             ATS_COMMIT_GUARD_AUDIT_LOG=str(tmp_path / "audit.log"))

    def govern(self, roots):
        """Which repositories the operator governs, for the server and the hooks."""
        listed = ", ".join(f'"{r}"' for r in roots)
        self.config.write_text(f"[governance]\nrepositories = [{listed}]\n")

    def env(self, cid=CID, **extra):
        e = dict(self.base_env, ATS_AGENT="claude-code")
        if cid:
            e["CLAUDE_CODE_SESSION_ID"] = cid
        e.update(extra)
        return e

    def ats(self, *args, cwd, cid=CID, check=True, **extra):
        return _run([*ATS, *args], cwd, self.env(cid, **extra), check=check)

    def start(self, cwd, *scope, cid=CID, check=True):
        args = ["session", "start", "-d", "work"]
        for s in scope:
            args += ["-s", s]
        done = self.ats(*args, cwd=cwd, cid=cid, check=check)
        if done.returncode != 0:
            return done
        return done.stdout.split("Session started: ", 1)[1].split()[0]

    def edit_commit(self, wt, rel, cid=CID, text="v2", **extra):
        path = self.worktrees[wt] / rel
        path.write_text(path.read_text() + f"# {text}\n")
        env = self.env(cid, **extra)
        _git(self.worktrees[wt], "add", rel, env=env)
        return _git(self.worktrees[wt], "commit", "-m", f"change {rel}", env=env, check=False)

    def row(self, sql, *params):
        with sqlite3.connect(self.db) as con:
            return con.execute(sql, params).fetchall()

    def session(self, sid):
        return self.client.get(f"/api/sessions/{sid}").json()

    def locks(self, sid):
        return sorted(l["pattern"] for l in self.client.get("/api/locks").json()
                      if l["session_id"] == sid)


@pytest.fixture
def governing_ats(tmp_path):
    """tests.test_hook_delivery_live.live_ats, with the SERVER reading the same
    operator config the hooks read (tmp_path/operator.toml, written by World):
    the server's own governed-repository rules (#3581: a claim must name real
    files) apply to the test repositories as they do to the real ones."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    (tmp_path / "operator.toml").write_text("[governance]\nrepositories = []\n")
    # os.environ as conftest left it: ECHO_BRAIN_URL is the tripwire and
    # ATS_EMIT_COMPLETION=0, so this server sends nothing toward Echo (#3537).
    env = dict(os.environ, PYTHONPATH=str(SOURCE),
               ATS_OPERATOR_CONFIG=str(tmp_path / "operator.toml"),
               DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'ats.db'}",
               SLACK_WEBHOOK_URL="", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
    assert env.get("ATS_EMIT_COMPLETION") == "0"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import uvicorn; from ai_team_sync.server import app; "
         f"uvicorn.run(app, host='127.0.0.1', port={port}, proxy_headers=False, log_level='error')"],
        cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                pytest.fail("temporary ATS server exited during startup")
            try:
                if httpx.get(url + "/health", timeout=0.2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        else:
            pytest.fail("temporary ATS server did not become healthy")
        with httpx.Client(base_url=url, timeout=30) as client:
            yield url, client, env
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.fixture
def world(governing_ats, tmp_path):
    url, client, server_env = governing_ats
    base = Path(tempfile.mkdtemp(prefix="ats-3913-", dir=_cache_dir()))
    try:
        yield World(url, client, server_env["DATABASE_URL"].split(":///", 1)[1], base, tmp_path)
    finally:
        subprocess.run(["chmod", "-R", "u+rwX", str(base)], check=False)
        shutil.rmtree(base, ignore_errors=True)


# --- the incident ---------------------------------------------------------------

def test_cli_session_started_in_a_linked_worktree_is_anchored_to_its_repository(world):
    """`ats session start` from a linked worktree records the canonical (main
    checkout) repository, as the MCP start_session does."""
    sid = world.start(world.worktrees["echo-wt1"], "src/a.py")
    assert world.session(sid)["repo_root"] == world.repos["echo"]


def test_same_path_in_two_repositories_is_not_a_conflict(world):
    """Sessions in different repositories that name the same relative path do
    not hold each other's files: an exclusive claim on studio's src/a.py leaves
    echo's src/a.py free."""
    world.start(world.worktrees["studio-wt1"], "src/a.py", cid=CID_OTHER)
    sid = world.start(world.worktrees["echo-wt1"], "src/a.py")
    done = world.edit_commit("echo-wt1", "src/a.py")
    assert done.returncode == 0, done.stderr
    assert "WARNING" not in done.stderr, done.stderr
    assert world.row("select count(*) from commit_records where session_id=?", sid) == [(1,)]


def test_incident_sequence_commit_in_first_repo_after_starting_a_session_in_the_second(world):
    """The 2026-12-10 sequence: start a session in an echo worktree, then one in
    a studio worktree (the pointer moves), then commit the echo work. The lock
    holder is this Claude session's own other session: not refused, and the
    commit is recorded against the session that holds the echo locks."""
    echo_sid = world.start(world.worktrees["echo-wt1"], "src/a.py")
    studio_sid = world.start(world.worktrees["studio-wt1"], "src/b.py")
    done = world.edit_commit("echo-wt1", "src/a.py")
    assert done.returncode == 0, done.stderr
    assert world.row("select session_id from commit_records") == [(echo_sid,)], studio_sid
    assert world.locks(echo_sid) == ["src/a.py"]


def test_a_new_package_that_exists_only_in_the_worktree_can_be_claimed_and_committed(world):
    """An anchored session is refused a pattern that names no real file or
    directory (#3581). A directory created in a linked worktree counts: the
    work is claimed where it is done, without touching the main checkout."""
    wt = world.worktrees["echo-wt1"]
    (wt / "newpkg").mkdir()
    (wt / "newpkg" / "mod.py").write_text("x = 1\n")
    sid = world.start(wt, "newpkg/mod.py")
    assert world.session(sid)["repo_root"] == world.repos["echo"]
    env = world.env(CID)
    _git(wt, "add", "newpkg/mod.py", env=env)
    done = _git(wt, "commit", "-m", "new package", env=env, check=False)
    assert done.returncode == 0, done.stderr
    assert not (Path(world.repos["echo"]) / "newpkg").exists()
    # A path that exists nowhere is still refused, and says where it looked.
    refused = world.start(wt, "nowhere/else.py", check=False)
    assert not isinstance(refused, str), "a pattern naming nothing was accepted"
    assert refused.returncode != 0 and "nowhere" in refused.stderr
    assert world.repos["echo"] in refused.stderr


def test_two_independent_sessions_commit_non_conflicting_work_in_two_worktrees(world):
    """Two different Claude sessions, two worktrees of ONE repository, different
    files: both commit, neither sees the other."""
    a = world.start(world.worktrees["echo-wt1"], "src/a.py", cid=CID)
    b = world.start(world.worktrees["echo-wt2"], "src/b.py", cid=CID_OTHER)
    one = world.edit_commit("echo-wt1", "src/a.py", cid=CID)
    two = world.edit_commit("echo-wt2", "src/b.py", cid=CID_OTHER)
    assert one.returncode == 0, one.stderr
    assert two.returncode == 0, two.stderr
    assert sorted(world.row("select session_id from commit_records")) == sorted([(a,), (b,)])


def test_genuine_conflict_between_two_worktrees_of_one_repository_stays_protected(world):
    """The same file in two worktrees of one repository is one file to merge
    later: another Claude session's claim on it refuses the commit."""
    world.start(world.worktrees["echo-wt1"], "src/shared.py", cid=CID)
    other = world.start(world.worktrees["echo-wt2"], "src/b.py", cid=CID_OTHER)
    done = world.edit_commit("echo-wt2", "src/shared.py", cid=CID_OTHER)
    assert done.returncode != 0
    assert "REFUSED" in done.stderr and "src/shared.py" in done.stderr, done.stderr
    assert world.row("select count(*) from commit_records where session_id=?", other) == [(0,)]


def test_a_second_session_on_a_file_this_client_already_claims_is_refused_with_what_to_do(world):
    """An anchored session start in a governed repository is refused over a
    live claim on the same file, as the MCP start_session always was. When the
    holder is the caller's own session the refusal says how to proceed; when it
    is another client's, it does not offer that client's session."""
    first = world.start(world.worktrees["echo-wt1"], "src/a.py")
    again = world.start(world.worktrees["echo-wt2"], "src/a.py", check=False)
    assert not isinstance(again, str) and again.returncode != 0
    assert "scope_conflict" in again.stderr and first in again.stderr
    assert "The holder is one of your own sessions" in again.stderr
    assert f"ats lock add PATTERN --session-id {first}" in again.stderr
    assert f"ats lock transfer 'src/a.py' --from {first}" in again.stderr
    other = world.start(world.worktrees["echo-wt2"], "src/a.py", cid=CID_OTHER, check=False)
    assert not isinstance(other, str) and other.returncode != 0
    assert "scope_conflict" in other.stderr and "one of your own sessions" not in other.stderr


def test_lock_add_from_another_repository_goes_to_the_session_anchored_here(world):
    """`ats lock add` used to attach to the pointer's session whatever
    repository the command ran in, claiming the path in the wrong repository.
    With one own session anchored here it goes there, and says so."""
    echo_sid = world.start(world.worktrees["echo-wt1"], "src/a.py")
    studio_sid = world.start(world.worktrees["studio-wt1"], "src/b.py")
    done = world.ats("lock", "add", "src/shared.py", cwd=world.worktrees["echo-wt1"])
    assert "Locked src/shared.py" in done.stdout
    assert echo_sid in done.stderr and world.repos["studio"] in done.stderr
    assert world.locks(studio_sid) == ["src/b.py"]
    assert world.locks(echo_sid) == ["src/a.py", "src/shared.py"]


def test_lock_add_from_a_repository_with_no_own_session_is_refused_with_the_reason(world):
    studio_sid = world.start(world.worktrees["studio-wt1"], "src/b.py")
    done = world.ats("lock", "add", "src/shared.py", cwd=world.worktrees["echo-wt1"], check=False)
    assert done.returncode != 0
    assert world.repos["studio"] in done.stderr and world.repos["echo"] in done.stderr
    assert "ats session start" in done.stderr and "--session-id" in done.stderr
    assert world.locks(studio_sid) == ["src/b.py"]


def test_lock_add_with_several_own_sessions_here_names_them(world):
    one = world.start(world.worktrees["echo-wt1"], "src/a.py")
    two = world.start(world.worktrees["echo-wt2"], "src/b.py")
    world.start(world.worktrees["studio-wt1"], "src/b.py")
    done = world.ats("lock", "add", "src/shared.py", cwd=world.worktrees["echo-wt1"], check=False)
    assert done.returncode != 0
    assert one in done.stderr and two in done.stderr
    ok = world.ats("lock", "add", "src/shared.py", "--session-id", one,
                   cwd=world.worktrees["echo-wt1"])
    assert "Locked src/shared.py" in ok.stdout
    assert world.locks(one) == ["src/a.py", "src/shared.py"]


# --- ownership transfer -----------------------------------------------------------

class Rest:
    """Sessions made over REST, as an MCP client makes them: the capability
    comes back in the response header."""

    def __init__(self, world):
        self.world, self.tokens = world, {}

    def session(self, agent, repo, scope=(), **extra):
        made = self.world.client.post("/api/sessions", json={
            "developer": "pvestal", "agent": agent, "scope": list(scope),
            "repo_root": self.world.repos[repo] if repo in self.world.repos else repo,
            "description": "work", **extra})
        assert made.status_code == 201, made.text
        self.tokens[made.json()["id"]] = made.headers["X-ATS-Approval-Token"]
        return made.json()["id"]

    def transfer(self, giver, receiver, patterns=(), token=None, reason=""):
        return self.world.client.post("/api/locks/transfer", json={
            "from_session_id": giver, "to_session_id": receiver,
            "patterns": list(patterns), "reason": reason},
            headers={"X-ATS-Approval-Token": self.tokens[giver] if token is None else token})

    def patch(self, sid, status):
        done = self.world.client.patch(f"/api/sessions/{sid}", json={"status": status},
                                       headers={"X-ATS-Approval-Token": self.tokens[sid]})
        assert done.status_code == 200, done.text

    def lock_rows(self, sid):
        return {l["pattern"]: l for l in self.world.client.get("/api/locks").json()
                if l["session_id"] == sid}


def test_transfer_repoints_the_same_lock_rows_and_only_the_named_ones(world):
    rest = Rest(world)
    giver = rest.session("claude-code:aaaaaaaa", "echo", ["src/a.py", "src/b.py"])
    receiver = rest.session("claude-code:bbbbbbbb", "echo", ["src/shared.py"])
    before = rest.lock_rows(giver)
    done = rest.transfer(giver, receiver, ["src/a.py"], reason="handing the fix over")
    assert done.status_code == 200, done.text
    body = done.json()
    assert [t["pattern"] for t in body["transferred"]] == ["src/a.py"]
    after = rest.lock_rows(receiver)
    # The SAME row: re-pointed, never deleted and re-created.
    assert after["src/a.py"]["id"] == before["src/a.py"]["id"]
    assert after["src/a.py"]["created_at"] == before["src/a.py"]["created_at"]
    assert giver in after["src/a.py"]["reason"] and "handing the fix over" in after["src/a.py"]["reason"]
    assert sorted(rest.lock_rows(giver)) == ["src/b.py"]
    assert sorted(after) == ["src/a.py", "src/shared.py"]
    assert world.session(giver)["status"] == "active"
    assert world.session(giver)["scope"] == ["src/b.py"]
    assert world.session(receiver)["scope"] == ["src/shared.py", "src/a.py"]


def test_transfer_leaves_no_interval_in_which_a_third_session_can_take_the_path(world):
    """Two other sessions ask for the path exclusively in a tight loop while the
    lock is handed back and forth, until at least 40 requests have overlapped at
    least 30 transfers. None is ever granted. (Completing the holder and
    re-taking the lock from the other session grants it: see the next test.)"""
    import threading

    rest = Rest(world)
    a = rest.session("claude-code:aaaaaaaa", "echo", ["src/shared.py"], lock_mode="exclusive")
    b = rest.session("claude-code:bbbbbbbb", "echo")
    intruders = [rest.session(f"claude-code:eeeeeee{i}", "echo") for i in range(2)]
    stop, granted, asked = threading.Event(), [], []

    def intruder(sid):
        with httpx.Client(base_url=world.url, timeout=30) as client:
            while not stop.is_set():
                r = client.post("/api/locks", json={"session_id": sid,
                                                    "pattern": "src/shared.py",
                                                    "mode": "exclusive", "reason": "probe"})
                asked.append(r.status_code)
                if r.status_code == 201:
                    granted.append(r.json())
                    return

    threads = [threading.Thread(target=intruder, args=(sid,)) for sid in intruders]
    for thread in threads:
        thread.start()
    transfers, deadline = 0, time.monotonic() + 90
    try:
        holder, other = a, b
        while (transfers < 30 or len(asked) < 40) and time.monotonic() < deadline:
            done = rest.transfer(holder, other, ["src/shared.py"])
            assert done.status_code == 200, done.text
            holder, other = other, holder
            transfers += 1
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=60)
    assert granted == [], f"another session took the path during a transfer: {granted}"
    assert transfers >= 30 and len(asked) >= 40, (transfers, len(asked))
    assert set(asked) == {409}, set(asked)
    assert sorted(rest.lock_rows(holder)) == ["src/shared.py"]
    assert rest.lock_rows(holder)["src/shared.py"]["mode"] == "exclusive"


def test_the_old_way_complete_then_retake_leaves_the_path_unclaimed(world):
    """The 2026-12-10 workaround, for contrast: after the holder completes, the
    path is nobody's until the other session re-takes it."""
    rest = Rest(world)
    a = rest.session("claude-code:aaaaaaaa", "echo", ["src/shared.py"], lock_mode="exclusive")
    third = rest.session("claude-code:eeeeeeee", "echo")
    rest.patch(a, "completed")
    taken = world.client.post("/api/locks", json={
        "session_id": third, "pattern": "src/shared.py", "mode": "exclusive", "reason": "probe"})
    assert taken.status_code == 201


def test_transfer_changes_who_may_commit(world):
    """Two different Claude sessions in two worktrees. Before the transfer the
    receiver's commit of the file is refused; after it the receiver commits and
    the giver is refused."""
    giver = world.start(world.worktrees["echo-wt1"], "src/shared.py", cid=CID)
    receiver = world.start(world.worktrees["echo-wt2"], "src/b.py", cid=CID_OTHER)
    refused = world.edit_commit("echo-wt2", "src/shared.py", cid=CID_OTHER)
    assert refused.returncode != 0 and "REFUSED" in refused.stderr
    moved = world.ats("lock", "transfer", "src/shared.py", "--from", giver, "--to", receiver,
                      "--reason", "receiver finishes it", cwd=world.worktrees["echo-wt1"], cid=CID)
    assert "Transferred 1 lock(s)" in moved.stdout and "moved   src/shared.py" in moved.stdout
    env = world.env(CID_OTHER)
    done = _git(world.worktrees["echo-wt2"], "commit", "-m", "shared", env=env, check=False)
    assert done.returncode == 0, done.stderr
    assert world.row("select session_id from commit_records") == [(receiver,)]
    late = world.edit_commit("echo-wt1", "src/shared.py", cid=CID)
    assert late.returncode != 0 and "REFUSED" in late.stderr


@pytest.mark.parametrize("case", ["no_capability", "wrong_capability", "other_repository",
                                  "receiver_completed", "receiver_paused", "pattern_not_held",
                                  "giver_completed", "same_session"])
def test_transfer_refusals_change_nothing_and_say_why(world, case):
    rest = Rest(world)
    giver = rest.session("claude-code:aaaaaaaa", "echo", ["src/a.py", "src/b.py"])
    receiver = rest.session("claude-code:bbbbbbbb", "echo")
    studio = rest.session("claude-code:bbbbbbbb", "studio")
    target, patterns, token = receiver, ["src/a.py"], None
    expect, error = 409, ""
    if case == "no_capability":
        token, expect = "", 403
    elif case == "wrong_capability":
        token, expect = rest.tokens[receiver], 403
    elif case == "other_repository":
        target, error = studio, "different_repository"
    elif case == "receiver_completed":
        rest.patch(receiver, "completed")
        error = "receiver_not_active"
    elif case == "receiver_paused":
        rest.patch(receiver, "paused")
        error = "receiver_not_active"
    elif case == "pattern_not_held":
        patterns, error = ["src/a.py", "src/shared.py"], "pattern_not_held"
    elif case == "giver_completed":
        rest.patch(giver, "completed")
        error = "giver_not_live"
    elif case == "same_session":
        target, expect, error = giver, 422, "same_session"
    done = rest.transfer(giver, target, patterns, token=token)
    assert done.status_code == expect, done.text
    if error:
        detail = done.json()["detail"]
        assert detail["error"] == error and detail["message"]
    if case != "giver_completed":
        assert sorted(rest.lock_rows(giver)) == ["src/a.py", "src/b.py"]
    assert rest.lock_rows(receiver) == {} and rest.lock_rows(studio) == {}


def test_transfer_onto_a_lane_the_receiver_already_holds_leaves_one_row(world):
    """One live row per lane per session (#2765): when the receiver already
    holds the lane at least as strongly, the giver's row is dropped in the same
    transaction and reported as merged. (Reachable only outside a governed
    repository: a governed one refuses the overlapping claim in the first place.)"""
    world.govern([])
    rest = Rest(world)
    giver = rest.session("claude-code:aaaaaaaa", "echo", ["src/a.py", "src/b.py"])
    receiver = rest.session("claude-code:aaaaaaaa", "echo")
    also = world.client.post("/api/locks", json={
        "session_id": receiver, "pattern": "src/a.py", "mode": "advisory",
        "reason": "also here"})
    assert also.status_code == 201, also.text
    done = rest.transfer(giver, receiver)
    assert done.status_code == 200, done.text
    assert [m["pattern"] for m in done.json()["merged"]] == ["src/a.py"]
    assert [t["pattern"] for t in done.json()["transferred"]] == ["src/b.py"]
    rows = rest.lock_rows(receiver)
    assert sorted(rows) == ["src/a.py", "src/b.py"]
    assert rows["src/a.py"]["id"] == also.json()["id"]
    assert rest.lock_rows(giver) == {}
    assert world.row("select count(*) from scope_locks where pattern='src/a.py'") == [(1,)]


# --- completion and recovery ---------------------------------------------------------

def test_completing_one_session_releases_only_its_own_locks(world):
    """One Claude session, three ATS sessions. Completing the first releases
    its own remaining lock and nothing else: not its siblings' locks, and not a
    lock it had already handed over."""
    first = world.start(world.worktrees["echo-wt1"], "src/a.py", "src/shared.py")
    second = world.start(world.worktrees["echo-wt2"], "src/b.py")
    studio = world.start(world.worktrees["studio-wt1"], "src/b.py")
    world.ats("lock", "transfer", "src/shared.py", "--from", first, "--to", second,
              cwd=world.worktrees["echo-wt1"])
    done = world.ats("session", "complete", "--session-id", first, "-m", "a.py done",
                     cwd=world.worktrees["echo-wt1"])
    assert "Session completed" in done.stdout
    assert world.locks(first) == []
    assert world.locks(second) == ["src/b.py", "src/shared.py"]
    assert world.locks(studio) == ["src/b.py"]
    assert world.session(second)["status"] == "active"
    # The work still open in the second worktree commits under its own session.
    ok = world.edit_commit("echo-wt2", "src/shared.py")
    assert ok.returncode == 0, ok.stderr
    assert world.row("select session_id from commit_records") == [(second,)]


def _age_and_reap(world, sid, minutes=600):
    """What an interruption looks like to ATS: no heartbeat for `minutes`, then
    the reaper's sweep (run once against the same database)."""
    import datetime as dt

    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)) \
        .strftime("%Y-%m-%d %H:%M:%S.%f")
    with sqlite3.connect(world.db) as con:
        con.execute("update sessions set last_heartbeat=?, started_at=? where id=?",
                    (old, old, sid))
        # Taking a lock is activity too; the interruption began after the claim.
        con.execute("update scope_locks set created_at=? where session_id=?", (old, sid))
    env = dict(world.base_env, DATABASE_URL=f"sqlite+aiosqlite:///{world.db}",
               SLACK_WEBHOOK_URL="", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
    _run([sys.executable, "-c",
          "import asyncio; from ai_team_sync.background_tasks import run_startup_cleanup; "
          "asyncio.run(run_startup_cleanup())"], world.base, env)


def test_an_interrupted_session_recovers_its_locks_and_commits(world):
    """A session silent past the reaper's window is completed and its locks
    released. Its next heartbeat brings it and its locks back, and its commit
    goes through, recorded against it."""
    rest = Rest(world)
    sid = rest.session("claude-code:cccccccc", "echo", ["src/a.py"])
    _age_and_reap(world, sid)
    assert world.session(sid)["status"] == "completed" and world.locks(sid) == []
    beat = world.client.post(f"/api/sessions/{sid}/heartbeat",
                             headers={"X-ATS-Approval-Token": rest.tokens[sid]})
    assert beat.status_code == 200, beat.text
    assert beat.json()["status"] == "active" and beat.json()["locks_restored"] == ["src/a.py"]
    assert world.locks(sid) == ["src/a.py"]
    done = world.edit_commit("echo-wt1", "src/a.py", cid=None, ATS_SESSION_ID=sid)
    assert done.returncode == 0, done.stderr
    assert world.row("select session_id from commit_records") == [(sid,)]


def test_an_interrupted_session_does_not_take_back_a_path_another_session_claimed(world):
    """While the interrupted session was gone another session claimed its file
    exclusively. Recovery restores the session but not that lock, says so, and the recovered
    session's commit of the file is refused."""
    rest = Rest(world)
    sid = rest.session("claude-code:cccccccc", "echo", ["src/a.py", "src/b.py"])
    _age_and_reap(world, sid)
    other = rest.session("claude-code:dddddddd", "echo", ["src/a.py"], lock_mode="exclusive")
    beat = world.client.post(f"/api/sessions/{sid}/heartbeat",
                             headers={"X-ATS-Approval-Token": rest.tokens[sid]})
    assert beat.status_code == 200, beat.text
    assert beat.json()["locks_restored"] == ["src/b.py"]
    assert beat.json()["locks_not_restored"] == ["src/a.py"]
    assert world.locks(other) == ["src/a.py"]
    done = world.edit_commit("echo-wt1", "src/a.py", cid=None, ATS_SESSION_ID=sid)
    assert done.returncode != 0 and "REFUSED" in done.stderr and other in done.stderr


# --- delegation ------------------------------------------------------------------------

def _delegated_child(world, rest, parent, wt, scope, anchor="worktree", **session_extra):
    """An IMPLEMENT delegation and its child's environment as `ats delegate`
    gives it: no Claude session, its own capability file, ATS_DELEGATION set.
    anchor="worktree": launched with --repo <linked worktree>, so the child is
    anchored to that path; anchor="main": launched with --repo <main checkout>."""
    import json

    worktree = (os.path.realpath(world.worktrees[wt]) if anchor == "worktree"
                else world.repos[wt.split("-")[0]])
    made = world.client.post("/api/delegations", json={
        "parent_session_id": parent, "delegated_worker": "codex", "mode": "IMPLEMENT",
        "repo_root": worktree, "scope": list(scope), "objective": "implement",
        "acceptance": "tests"})
    assert made.status_code == 201, made.text
    child = rest.session("codex:delegate", worktree, scope, delegation_id=made.json()["id"],
                         **{"description": "delegated IMPLEMENT", **session_extra})
    state = world.base / f"child-state-{child[:8]}"
    state.mkdir(mode=0o700)
    (state / ".ats_delegated_capability").write_text(json.dumps(
        {"session_id": child, "token": rest.tokens[child]}))
    env = dict(world.base_env, ATS_AGENT="codex:delegate", ATS_DELEGATION=made.json()["id"],
               ATS_STATE_DIR=str(state))
    return child, env


def test_a_delegated_child_commits_its_authorized_work_under_its_own_session(world):
    """The implementing agent commits, and the commit is attributed to it: not
    to its parent, and nobody commits on its behalf."""
    rest = Rest(world)
    parent = world.start(world.worktrees["echo-wt1"], "src/a.py")
    child, env = _delegated_child(world, rest, parent, "echo-wt2", ["src/b.py"])
    path = world.worktrees["echo-wt2"] / "src/b.py"
    path.write_text(path.read_text() + "# delegated\n")
    _git(world.worktrees["echo-wt2"], "add", "src/b.py", env=env)
    done = _git(world.worktrees["echo-wt2"], "commit", "-m", "delegated b", env=env, check=False)
    assert done.returncode == 0, done.stderr
    assert world.row("select session_id from commit_records") == [(child,)]
    # Outside its authorization the child is refused: the parent's file.
    path = world.worktrees["echo-wt2"] / "src/a.py"
    path.write_text(path.read_text() + "# not delegated\n")
    _git(world.worktrees["echo-wt2"], "add", "src/a.py", env=env)
    refused = _git(world.worktrees["echo-wt2"], "commit", "-m", "a", env=env, check=False)
    assert refused.returncode != 0 and "REFUSED" in refused.stderr
    assert world.row("select count(*) from commit_records") == [(1,)]


def test_a_finished_child_hands_its_locks_to_the_parent_which_then_commits(world):
    """When the child cannot commit (a read-only .git in its sandbox, #3800),
    the parent commits its work. The child's locks go to the parent in one
    transaction before the child is completed, so the files are claimed
    throughout, and the parent's commit is the parent's."""
    from ai_team_sync import cli

    rest = Rest(world)
    parent = world.start(world.worktrees["echo-wt1"], "src/a.py")
    child, _env = _delegated_child(world, rest, parent, "echo-wt2", ["src/b.py"], anchor="main")
    assert world.session(child)["repo_root"] == world.repos["echo"]
    moved, problem = cli._handoff_child_locks(world.url, child, parent, rest.tokens[child])
    assert (moved, problem) == (1, "")
    assert world.locks(parent) == ["src/a.py", "src/b.py"] and world.locks(child) == []
    assert cli._finalize_child(world.url, child, rest.tokens[child], "done") is None
    assert world.locks(parent) == ["src/a.py", "src/b.py"]
    done = world.edit_commit("echo-wt2", "src/b.py")
    assert done.returncode == 0, done.stderr
    assert world.row("select session_id from commit_records") == [(parent,)]


def test_delegate_hands_the_childs_locks_over_before_completing_it(monkeypatch, tmp_path):
    """The supervisor's order of calls for a finished IMPLEMENT child: the
    transfer, with the child's capability, then the completion."""
    import subprocess as sp_mod

    from click.testing import CliRunner

    from ai_team_sync import launch_spec
    from tests.test_delegation_orphans_3843 import ARGS, _ats, _cli_harness

    calls = []
    cli = _cli_harness(monkeypatch, _ats(calls))
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(launch_spec, "build_launch", lambda *a, **k: type(
        "L", (), {"argv": ["true"], "resolved_binary": "/usr/bin/codex",
                  "cwd": None, "stdin": None})())
    real_run = sp_mod.run

    def worker(argv, *a, **k):
        if argv == ["true"]:
            return sp_mod.CompletedProcess(argv, 0, stdout="implemented", stderr="")
        return real_run(argv, *a, **k)
    monkeypatch.setattr(sp_mod, "run", worker)
    CliRunner().invoke(cli.cli, ARGS)
    order = [(m, path) for m, path, _h, _b in calls
             if path == "/api/locks/transfer" or (m == "PATCH" and path.endswith("child-3843"))]
    assert order == [("POST", "/api/locks/transfer"), ("PATCH", "/api/sessions/child-3843")], calls
    transfer = next(c for c in calls if c[1] == "/api/locks/transfer")
    assert transfer[3]["from_session_id"] == "child-3843"
    assert transfer[3]["to_session_id"] == "p-3843"
    assert transfer[2]["x-ats-approval-token"] == "child-capability"


# --- git maintenance after a commit -------------------------------------------------------

def _break_worktree_metadata(world, repo="echo", wt="wt2"):
    """What the Echo service account left behind on 2026-11-03 and 11-10: a
    linked worktree whose checkout is gone and whose metadata directory this
    account cannot write. (A test cannot create files as another account; a
    directory without owner write is refused by the kernel the same way.)"""
    admin = Path(world.repos[repo]) / ".git" / "worktrees" / f"{repo}-{wt}"
    shutil.rmtree(world.worktrees[f"{repo}-{wt}"])
    os.chmod(admin, 0o555)
    # Enough loose objects that git's automatic gc actually runs (it samples
    # one object directory): the real repository had 29,620.
    blobs = world.base / "blobs"
    blobs.mkdir(exist_ok=True)
    names = []
    for i in range(1500):
        (blobs / f"{i}").write_text(f"loose object {i}\n")
        names.append(str(blobs / f"{i}"))
    subprocess.run(["git", "hash-object", "-w", "--stdin-paths"], cwd=world.repos[repo],
                   input="\n".join(names) + "\n", env=world.env(CID), capture_output=True,
                   text=True, check=True)
    return admin


def test_commit_that_succeeds_before_a_maintenance_failure_is_reported_as_a_success(world):
    """git runs gc after the commit exists. With an unwritable worktree
    metadata directory, gc fails on every commit ("failed to run reflog",
    "task 'gc' failed") while git commit exits 0. ATS says which is which."""
    sid = world.start(world.worktrees["echo-wt1"], "src/a.py")
    admin = _break_worktree_metadata(world)
    env = world.env(CID)
    _git(world.repos["echo"], "config", "gc.auto", "1", env=env)
    # Newer git defaults to a maintenance strategy that does not run gc here, and
    # may detach it, where its errors are never seen.
    for key, value in (("maintenance.strategy", "gc"), ("gc.autoDetach", "false"),
                       ("maintenance.autoDetach", "false")):
        _git(world.repos["echo"], "config", key, value, env=env)
    done = world.edit_commit("echo-wt1", "src/a.py")
    # The real git failure, reproduced: maintenance failed, after the commit.
    assert "failed to run reflog" in done.stderr or "task 'gc' failed" in done.stderr, done.stderr
    assert "Permission denied" in done.stderr
    # The commit succeeded and is intact.
    assert done.returncode == 0
    head = _git(world.worktrees["echo-wt1"], "rev-parse", "HEAD", env=env).stdout.strip()
    assert _git(world.worktrees["echo-wt1"], "log", "-1", "--pretty=%s",
                env=env).stdout.strip() == "change src/a.py"
    assert _git(world.worktrees["echo-wt1"], "status", "--porcelain", "--untracked-files=no",
                env=env).stdout == ""
    _git(world.worktrees["echo-wt1"], "fsck", "--connectivity-only", head, env=env)
    assert world.row("select session_id, commit_hash from commit_records") == [(sid, head)]
    # And ATS said so, as the last word after git's maintenance errors.
    said = done.stderr
    assert f"commit {head[:8]} SUCCEEDED" in said
    assert "MAINTENANCE failure, not a commit failure" in said
    assert f"deletes exactly these directories in {admin.parent}: {admin.name}" in said
    assert "Do NOT run `git worktree prune` as another account" in said
    assert "do not chmod" in said
    assert said.index("Permission denied") < said.index("SUCCEEDED")


def test_no_maintenance_notice_when_worktree_metadata_is_writable(world):
    world.start(world.worktrees["echo-wt1"], "src/a.py")
    done = world.edit_commit("echo-wt1", "src/a.py")
    assert done.returncode == 0, done.stderr
    assert "SUCCEEDED" not in done.stderr and "task 'gc' failed" not in done.stderr


def test_maintenance_completes_after_the_stale_entry_alone_is_removed(world):
    """The repair is the owner deleting its one stale metadata directory, not a
    permission change on the repository and not a prune. Afterwards gc
    completes, and every other worktree is still registered."""
    world.start(world.worktrees["echo-wt1"], "src/a.py")
    admin = _break_worktree_metadata(world)
    env = world.env(CID)
    _git(world.repos["echo"], "config", "gc.auto", "1", env=env)
    broken = _git(world.repos["echo"], "gc", "--auto", env=env, check=False)
    assert broken.returncode != 0 and "Permission denied" in broken.stderr
    before = _git(world.repos["echo"], "worktree", "list", env=env).stdout
    # As the owning account (here: the owner's write bit restored): that ONE directory.
    os.chmod(admin, 0o755)
    shutil.rmtree(admin)
    after = _git(world.repos["echo"], "worktree", "list", env=env).stdout
    assert str(world.worktrees["echo-wt1"]) in after
    assert len(after.splitlines()) == len(before.splitlines()) - 1
    fixed = _git(world.repos["echo"], "gc", "--auto", env=env, check=False)
    assert fixed.returncode == 0 and "Permission denied" not in fixed.stderr, fixed.stderr
    done = world.edit_commit("echo-wt1", "src/a.py")
    assert done.returncode == 0 and "task 'gc' failed" not in done.stderr, done.stderr
    assert "SUCCEEDED" not in done.stderr


def test_prune_by_an_account_that_cannot_see_a_live_worktree_would_delete_its_registration(world):
    """Why the repair never says `git worktree prune`: to an account that
    cannot traverse a live worktree's parent directory (another account's
    private scratch directory) the checkout looks missing, and prune removes
    its registration. Reproduced with one account by taking the search bit off
    the parent. Measured live on 2026-12-10: three registrations lost this way."""
    env = world.env(CID)
    private = world.base / "private"
    private.mkdir()
    _git(world.repos["echo"], "worktree", "add", "-q", "--detach", str(private / "scratch"),
         env=env)
    assert _git(world.repos["echo"], "worktree", "prune", "--dry-run", "-v",
                env=env).stderr.strip() == ""
    os.chmod(private, 0o000)
    try:
        would = _git(world.repos["echo"], "worktree", "prune", "--dry-run", "-v", env=env)
    finally:
        os.chmod(private, 0o755)
    assert "Removing worktrees/scratch" in would.stdout + would.stderr


def test_maintenance_note_tells_a_stale_entry_from_a_live_one(tmp_path):
    from ai_team_sync.hooks import commit_guard as cg

    common = tmp_path / "repo" / ".git"
    live_checkout = tmp_path / "live-wt"
    live_checkout.mkdir()
    (live_checkout / ".git").write_text("gitdir: x\n")
    for name, pointer in (("stale-one", tmp_path / "gone" / ".git"),
                          ("live-one", live_checkout / ".git"), ("writable", tmp_path / "w")):
        admin = common / "worktrees" / name
        admin.mkdir(parents=True)
        (admin / "gitdir").write_text(f"{pointer}\n")
    for name in ("stale-one", "live-one"):
        os.chmod(common / "worktrees" / name, 0o555)
    try:
        blockers = cg.maintenance_blockers(common)
        note = cg.maintenance_note("abcdef1234", str(common), str(tmp_path / "repo"), blockers)
    finally:
        for name in ("stale-one", "live-one"):
            os.chmod(common / "worktrees" / name, 0o755)
    assert [(b[0], b[3]) for b in blockers] == [("live-one", "live"), ("stale-one", "gone")]
    assert "commit abcdef12 SUCCEEDED" in note
    assert f"deletes exactly these directories in {common / 'worktrees'}: stale-one" in note
    assert f"Repair (live-one: a live checkout at {live_checkout})" in note
    assert "Do NOT run `git worktree prune` as another account" in note


# --- pure rules ----------------------------------------------------------------------------

def _s(sid, root, agent="claude-code:cccccccc"):
    return {"id": sid, "repo_root": root, "agent": agent, "status": "active"}


def _l(sid, pattern, root):
    return {"session_id": sid, "pattern": pattern, "repo_root": root}


@pytest.mark.parametrize("pointer,siblings,locks,paths,expected", [
    # the pointer's session holds the claim here
    ("p", {"p", "s"}, [_l("p", "src/a.py", "/r/echo")], ["src/a.py"], "p"),
    # the pointer moved to another repository; the sibling here holds the claim
    ("q", {"q", "s"}, [_l("s", "src/a.py", "/r/echo"), _l("q", "src/a.py", "/r/studio")],
     ["src/a.py"], "s"),
    # same repository, the sibling holds the claim and the pointer's session does not
    ("p", {"p", "s"}, [_l("s", "src/a.py", "/r/echo"), _l("p", "src/b.py", "/r/echo")],
     ["src/a.py"], "s"),
    # two siblings each hold part: the one holding more of the commit
    ("q", {"q", "s", "t"}, [_l("s", "src/a.py", "/r/echo"), _l("t", "src/b.py", "/r/echo"),
                            _l("t", "src/c.py", "/r/echo")],
     ["src/a.py", "src/b.py", "src/c.py"], "t"),
    # nobody holds a claim; the pointer is elsewhere; one sibling is anchored here
    ("q", {"q", "s"}, [], ["src/a.py"], "s"),
    # nobody holds a claim and the pointer's session is anchored here
    ("p", {"p", "s"}, [], ["src/a.py"], "p"),
    # no pointer at all (it was cleared when the last-started session completed)
    (None, {"s"}, [_l("s", "src/a.py", "/r/echo")], ["src/a.py"], "s"),
    # no sibling here and the pointer elsewhere: the pointer's session, as before
    ("q", {"q"}, [], ["src/a.py"], "q"),
])
def test_committing_session_rule(pointer, siblings, locks, paths, expected):
    from ai_team_sync.hooks.commit_guard import committing_session

    sessions = [_s("p", "/r/echo"), _s("s", "/r/echo"), _s("t", "/r/echo"),
                _s("q", "/r/studio")]
    assert committing_session(pointer, "/r/echo", paths, sessions, locks, siblings) == expected


@pytest.mark.parametrize("mine,theirs,warns", [
    ({"commit": "f3307ff", "revision_source": "stamp"},
     {"commit": "d6831fa", "revision_source": "stamp"}, True),
    ({"commit": "d6831fa", "revision_source": "stamp"},
     {"commit": "d6831fa", "revision_source": "stamp"}, False),
    ({"commit": "abc1234", "revision_source": "git"},
     {"commit": "d6831fa", "revision_source": "stamp"}, False),
    ({"commit": "unknown", "revision_source": "unavailable"},
     {"commit": "d6831fa", "revision_source": "stamp"}, False),
])
def test_runtime_skew_names_both_builds_only_for_two_different_deployed_builds(
        monkeypatch, mine, theirs, warns):
    import httpx

    from ai_team_sync import build_info
    from ai_team_sync.hooks import commit_guard as cg

    monkeypatch.setattr(build_info, "identity",
                        lambda component: {**mine, "package_path": "/opt/x/ai_team_sync"})

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url): return httpx.Response(200, json=theirs)

    monkeypatch.setattr(httpx, "Client", Client)
    line = cg.runtime_skew()
    assert bool(line) is warns
    if warns:
        assert "f3307ff" in line and "d6831fa" in line and "scripts/deploy.sh" in line


def test_runtime_skew_is_silent_when_the_server_cannot_be_asked(monkeypatch):
    from ai_team_sync.hooks import commit_guard as cg

    monkeypatch.setenv("ATS_SERVER_URL", "http://127.0.0.1:9")
    assert cg.runtime_skew(timeout=0.2) == ""


# --- the MCP surface -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_transfer_locks_moves_the_callers_locks_and_reports_a_refusal(
        db_engine, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    import ai_team_sync.mcp.server as mcp
    from ai_team_sync.database import get_db
    from ai_team_sync.server import create_app

    app = create_app()
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)

    class _ASGIClient:
        def __init__(self, *a, **k):
            self._c = AsyncClient(transport=transport, base_url="http://localhost:8400")

        async def __aenter__(self):
            return self._c

        async def __aexit__(self, *exc):
            await self._c.aclose()

    monkeypatch.setattr(mcp.httpx, "AsyncClient", _ASGIClient)
    async with AsyncClient(transport=transport, base_url="http://localhost:8400") as c:
        made = await c.post("/api/sessions", json={
            "developer": "patrick", "agent": "claude-code", "scope": ["src/a/**", "src/b/**"],
            "auto_lock": True})
        giver, token = made.json()["id"], made.headers["X-ATS-Approval-Token"]
        receiver = (await c.post("/api/sessions", json={
            "developer": "patrick", "agent": "codex", "scope": []})).json()["id"]
    monkeypatch.setattr(mcp, "_IN_PROCESS_SESSION_ID", giver)
    monkeypatch.setattr(mcp, "_IN_PROCESS_TOKENS", {giver: token})

    text = (await mcp.call_tool("transfer_locks", {
        "to_session_id": receiver, "patterns": ["src/a/**"], "reason": "handing over"}))[0].text
    assert "1 lock(s) transferred" in text and "moved src/a/**" in text
    async with AsyncClient(transport=transport, base_url="http://localhost:8400") as c:
        held = {(l["session_id"], l["pattern"]) for l in (await c.get("/api/locks")).json()}
    assert held == {(receiver, "src/a/**"), (giver, "src/b/**")}

    text = (await mcp.call_tool("transfer_locks", {
        "to_session_id": receiver, "patterns": ["src/zzz/**"]}))[0].text
    assert "Transfer refused" in text and "holds no live lock" in text
    assert "Nothing was changed" in text
    async with AsyncClient(transport=transport, base_url="http://localhost:8400") as c:
        held = {(l["session_id"], l["pattern"]) for l in (await c.get("/api/locks")).json()}
    assert held == {(receiver, "src/a/**"), (giver, "src/b/**")}


# --- which install the git hooks run -------------------------------------------------------

def test_hook_runtimes_reports_the_interpreter_each_repositorys_hooks_run(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    one, two, bare = tmp_path / "one", tmp_path / "two", tmp_path / "no-hooks"
    for repo in (one, two, bare):
        subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
    ghi.install(one, ("pre-commit", "post-commit"), python="/opt/shared venv/bin/python")
    ghi.install(two, ("pre-commit",), python="/opt/shared venv/bin/python")
    ghi.install(two, ("pre-merge-commit",), python=sys.executable)
    found = ghi.hook_runtimes([str(one), str(two), str(bare), str(tmp_path / "missing")])
    assert found == {"/opt/shared venv/bin/python": [str(one), str(two)],
                     sys.executable: [str(two)]}


def test_deploy_refreshes_and_verifies_every_git_hook_runtime():
    """The deploy script brings each install the governed repositories' hooks
    run to the deployed commit and stops if one does not report it."""
    text = (ROOT / "scripts" / "deploy.sh").read_text()
    assert "ai_team_sync.git_hook_install --runtimes" in text
    assert '--force-reinstall --no-deps .' in text
    assert 'if [ "${GOT}" != "${COMMIT}" ]; then' in text
    assert "readlink" not in text       # never decided by the resolved executable
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / "deploy.sh")]).returncode == 0


def test_post_commit_never_raises_whatever_the_server_or_git_does(monkeypatch, tmp_path):
    """The commit already exists when this hook runs; a traceback after it
    would read as a failed commit. Every failure inside ends as exit 0."""
    from ai_team_sync.hooks import post_commit

    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ATS_SESSION_ID", "explicit")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(post_commit, "_head", lambda: ("c" * 40, "msg"))

    def explode(*a, **k):
        raise RuntimeError("anything")

    for target in ("_attributed_session", "_common_dir", "_session_id"):
        with monkeypatch.context() as m:
            m.setattr(post_commit, target, explode)
            with pytest.raises(SystemExit) as done:
                post_commit.main()
            assert done.value.code == 0, target

    class OddClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, *a, **k): return None        # no status_code at all
        def get(self, *a, **k): raise RuntimeError("odd transport")

    monkeypatch.setattr(post_commit.httpx, "Client", OddClient)
    with pytest.raises(SystemExit) as done:
        post_commit.main()
    assert done.value.code == 0


# --- review 44eef7d0 (Codex, BLOCK): one test per demonstrated finding ----------------------

def _precommit(world, root, path, session_id=""):
    """The advisory check an agent can ask before committing, with the root IT
    works in (the route the confirmation review used)."""
    done = world.client.post("/api/git/pre-commit-check", json={
        "staged_files": [path], "repo_root": root, "session_id": session_id})
    assert done.status_code == 200, done.text
    return done.json()["can_proceed"]


def _check(world, root, path):
    done = world.client.post("/api/locks/check", json={"paths": [path], "repo_root": root})
    assert done.status_code == 200, done.text
    return done.json()[0]["locked"]


def _store_under(world, sid, root):
    """A session row as it was stored before #3800: under a linked-worktree path."""
    with sqlite3.connect(world.db) as con:
        con.execute("update sessions set repo_root=? where id=?", (root, sid))


def test_a_session_given_a_linked_worktree_is_stored_under_the_main_checkout(world):
    """#3800. Whatever client names a linked worktree as repo_root (MCP
    start_session, a delegated child launched with --repo <worktree>), the
    session is stored under that project's main checkout: at creation, and when
    an existing session is re-anchored."""
    rest = Rest(world)
    worktree = os.path.realpath(world.worktrees["echo-wt2"])
    given = rest.session("codex:delegate", worktree, ["src/b.py"])
    assert world.session(given)["repo_root"] == world.repos["echo"]
    assert rest.lock_rows(given)["src/b.py"]["repo_root"] == world.repos["echo"]
    late = rest.session("claude-code:bbbbbbbb", "")
    moved = world.client.patch(f"/api/sessions/{late}", json={"repo_root": worktree})
    assert moved.status_code == 200, moved.text
    assert world.session(late)["repo_root"] == world.repos["echo"]
    # Not a linked worktree: stored as given.
    assert world.session(rest.session("claude-code:bbbbbbbb", "studio"))["repo_root"] \
        == world.repos["studio"]
    assert world.session(rest.session("claude-code:bbbbbbbb", "/nowhere/at/all"))["repo_root"] \
        == "/nowhere/at/all"


def test_a_worktree_launched_child_protects_its_file_and_hands_it_to_its_parent(world):
    """#3800, with reviews 44eef7d0 and bfb28337 in mind. A child launched in a
    linked worktree holds its lock where every caller is answered: a third
    party is refused whether it asks with the main checkout or with the linked
    worktree as its root, before the handoff and after it, and its commit is
    refused by the installed hook. The handoff to the parent succeeds."""
    from ai_team_sync import cli

    rest = Rest(world)
    worktree = os.path.realpath(world.worktrees["echo-wt2"])
    parent = world.start(world.worktrees["echo-wt1"], "src/a.py")
    child, _env = _delegated_child(world, rest, parent, "echo-wt2", ["src/b.py"],
                                   lock_mode="exclusive")
    assert world.session(child)["repo_root"] == world.repos["echo"]
    third = rest.session("claude-code:dddddddd", worktree)
    for root in (world.repos["echo"], worktree):
        assert _precommit(world, root, "src/b.py", third) is False, root
        assert _check(world, root, "src/b.py") is True, root
    assert cli._handoff_child_locks(world.url, child, parent, rest.tokens[child]) == (1, "")
    assert world.locks(parent) == ["src/a.py", "src/b.py"] and world.locks(child) == []
    for root in (world.repos["echo"], worktree):
        assert _precommit(world, root, "src/b.py", third) is False, root
        assert _check(world, root, "src/b.py") is True, root
    world.start(world.worktrees["studio-wt1"], "src/a.py", cid=CID_OTHER)
    refused = world.edit_commit("echo-wt2", "src/b.py", cid=CID_OTHER)
    assert refused.returncode != 0 and "REFUSED" in refused.stderr, refused.stderr


def test_a_lock_still_stored_under_a_worktree_path_answers_every_caller(world):
    """A row from before #3800 (stored under a linked-worktree path). Read under
    the main checkout, it answers a caller asking with the worktree root, as it
    did, AND callers asking about the main checkout, which it did not: the
    installed hook now refuses a third party's commit of that file."""
    rest = Rest(world)
    worktree = os.path.realpath(world.worktrees["echo-wt2"])
    legacy = rest.session("codex:delegate", "echo", ["src/b.py"], lock_mode="exclusive")
    _store_under(world, legacy, worktree)
    assert world.session(legacy)["repo_root"] == worktree
    third = rest.session("claude-code:dddddddd", "echo")
    for root in (worktree, world.repos["echo"]):
        assert _check(world, root, "src/b.py") is True, root
        assert _precommit(world, root, "src/b.py", third) is False, root
    assert _check(world, world.repos["studio"], "src/b.py") is False
    world.start(world.worktrees["studio-wt1"], "src/a.py", cid=CID_OTHER)
    refused = world.edit_commit("echo-wt1", "src/b.py", cid=CID_OTHER)
    assert refused.returncode != 0 and "REFUSED" in refused.stderr and legacy in refused.stderr


@pytest.mark.parametrize("direction", ["worktree_to_main", "main_to_worktree"])
def test_transfer_between_differently_stored_anchors_is_refused_and_nothing_moves(
        world, direction):
    """Reviews 44eef7d0 and bfb28337: a transfer needs IDENTICAL stored anchors.
    Rows stored under a worktree path can still exist (sessions older than
    #3800); they neither give nor take locks across the difference."""
    rest = Rest(world)
    worktree = os.path.realpath(world.worktrees["echo-wt2"])
    main = rest.session("claude-code:cccccccc", "echo", ["src/a.py"])
    legacy = rest.session("codex:delegate", "echo", ["src/b.py"], lock_mode="exclusive")
    _store_under(world, legacy, worktree)
    giver, receiver, pattern, error = (
        (legacy, main, "src/b.py", "giver_anchored_to_linked_worktree")
        if direction == "worktree_to_main"
        else (main, legacy, "src/a.py", "receiver_anchored_to_linked_worktree"))
    refused = rest.transfer(giver, receiver, [pattern])
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error"] == error
    assert world.repos["echo"] in refused.json()["detail"]["message"]
    assert sorted(rest.lock_rows(legacy)) == ["src/b.py"]
    assert sorted(rest.lock_rows(main)) == ["src/a.py"]


def test_a_transfer_between_identically_anchored_sessions_keeps_every_caller_blocked(world):
    """What a transfer may do: between two sessions with the same stored
    anchor, a third caller is refused before and after, whichever root it asks
    with."""
    rest = Rest(world)
    worktree = os.path.realpath(world.worktrees["echo-wt2"])
    giver = rest.session("claude-code:aaaaaaaa", "echo", ["src/shared.py"], lock_mode="exclusive")
    receiver = rest.session("claude-code:bbbbbbbb", "echo")
    third = rest.session("claude-code:dddddddd", "echo")
    before = [_precommit(world, r, "src/shared.py", third) for r in (world.repos["echo"], worktree)]
    assert rest.transfer(giver, receiver, ["src/shared.py"]).status_code == 200
    after = [_precommit(world, r, "src/shared.py", third) for r in (world.repos["echo"], worktree)]
    assert before == [False, False] and after == [False, False]
    world.start(world.worktrees["echo-wt1"], "src/a.py", cid=CID_OTHER)
    refused = world.edit_commit("echo-wt1", "src/shared.py", cid=CID_OTHER)
    assert refused.returncode != 0 and "REFUSED" in refused.stderr and receiver in refused.stderr


def test_lock_add_refuses_the_shared_pointer_of_another_client(world):
    """Finding on claim e. Client A starts a session; that also writes the
    shared pointer. Client B, with no session of its own, runs `ats lock add`
    in the same repository: refused, and nothing is attached to A's session."""
    theirs = world.start(world.worktrees["echo-wt1"], "src/a.py", cid=CID)
    assert (world.state / ".ats_session").read_text().strip() == theirs
    done = world.ats("lock", "add", "src/b.py", cwd=world.worktrees["echo-wt2"],
                     cid=CID_OTHER, check=False)
    assert done.returncode != 0
    assert "shared" in done.stderr and theirs in done.stderr and "--session-id" in done.stderr
    assert world.locks(theirs) == ["src/a.py"]
    # --session-id for a session this client holds no capability for: refused too.
    named = world.ats("lock", "add", "src/b.py", "--session-id", "not-a-session-of-mine",
                      cwd=world.worktrees["echo-wt2"], cid=CID_OTHER, check=False)
    assert named.returncode != 0 and world.locks(theirs) == ["src/a.py"]
    # The owner itself still adds through its own pointer.
    own = world.ats("lock", "add", "src/b.py", cwd=world.worktrees["echo-wt1"], cid=CID)
    assert "Locked src/b.py" in own.stdout and world.locks(theirs) == ["src/a.py", "src/b.py"]


@pytest.mark.parametrize("content", ["[]", '"text"', "7", "null", "{", ""])
def test_a_malformed_delegated_capability_file_never_makes_a_hook_raise(world, content):
    """Finding on claim f. The file is valid JSON of the wrong shape (or not
    JSON): the loader answers None, and the post-commit hook, run as git runs
    it, exits 0 without a traceback."""
    state = world.base / "child-state"
    state.mkdir(mode=0o700)
    (state / ".ats_delegated_capability").write_text(content)
    env = dict(world.base_env, ATS_AGENT="codex:delegate", ATS_DELEGATION="d-1",
               ATS_STATE_DIR=str(state))
    loaded = _run([sys.executable, "-c",
                   "from ai_team_sync import session_pointer as sp; "
                   "print(sp.load_delegated_capability())"], world.base, env)
    assert loaded.stdout.strip() == "None"
    hook = _run([sys.executable, "-m", "ai_team_sync.hooks.post_commit"],
                world.worktrees["echo-wt1"], env, check=False)
    assert hook.returncode == 0 and "Traceback" not in hook.stderr, hook.stderr


def test_a_checkout_this_account_cannot_see_is_never_a_deletion_candidate(tmp_path):
    """Maintenance finding. "Cannot see" is not "gone": the notice gives no
    deletion instruction for a registration whose checkout lies under a
    directory this account may not search."""
    from ai_team_sync.hooks import commit_guard as cg

    common = tmp_path / "repo" / ".git"
    private = tmp_path / "private"
    (private / "live-wt").mkdir(parents=True)
    (private / "live-wt" / ".git").write_text("gitdir: x\n")
    admin = common / "worktrees" / "hidden"
    admin.mkdir(parents=True)
    (admin / "gitdir").write_text(f"{private / 'live-wt' / '.git'}\n")
    gone = common / "worktrees" / "really-gone"
    gone.mkdir()
    (gone / "gitdir").write_text(f"{tmp_path / 'nothing' / '.git'}\n")
    os.chmod(admin, 0o555)
    os.chmod(gone, 0o555)
    os.chmod(private, 0o000)
    try:
        assert cg.checkout_state(str(private / "live-wt" / ".git")) == "unknown"
        assert cg.checkout_state(str(private / "absent" / ".git")) == "unknown"
        assert cg.checkout_state(str(tmp_path / "nothing" / ".git")) == "gone"
        blockers = cg.maintenance_blockers(common)
        note = cg.maintenance_note("abcdef1234", str(common), str(tmp_path / "repo"), blockers)
    finally:
        for path in (private, admin, gone):
            os.chmod(path, 0o755)
    assert [(b[0], b[3]) for b in blockers] == [("hidden", "unknown"), ("really-gone", "gone")]
    deletion = next(line for line in note.splitlines() if "deletes exactly" in line)
    assert deletion.rstrip().endswith(": really-gone")
    assert "NOT a deletion candidate (hidden)" in note


def test_a_relative_backlink_is_resolved_from_the_registration_not_from_the_callers_directory(
        tmp_path, monkeypatch):
    """Confirmation bfb28337, finding 4. git resolves a relative `gitdir`
    backlink from the registration directory. Read from the hook's working
    directory instead, a live checkout looked gone and was named for deletion."""
    from ai_team_sync.hooks import commit_guard as cg

    common = tmp_path / "repo" / ".git"
    checkout = tmp_path / "wts" / "live-relative"
    checkout.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: x\n")
    admin = common / "worktrees" / "live-relative"
    admin.mkdir(parents=True)
    relative = os.path.relpath(checkout / ".git", admin)
    assert not os.path.isabs(relative)
    (admin / "gitdir").write_text(relative + "\n")
    gone = common / "worktrees" / "gone-relative"
    gone.mkdir()
    (gone / "gitdir").write_text(os.path.relpath(tmp_path / "wts" / "absent" / ".git", gone) + "\n")
    elsewhere = tmp_path / "somewhere" / "else"
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(elsewhere)                 # the hook's cwd is not the registration
    assert not os.path.lexists(relative)         # ...from where the backlink does not resolve
    os.chmod(admin, 0o555)
    os.chmod(gone, 0o555)
    try:
        blockers = cg.maintenance_blockers(common)
        note = cg.maintenance_note("abcdef1234", str(common), str(tmp_path / "repo"), blockers)
    finally:
        os.chmod(admin, 0o755)
        os.chmod(gone, 0o755)
    assert [(b[0], b[3]) for b in blockers] == [("gone-relative", "gone"),
                                                ("live-relative", "live")]
    assert blockers[1][2] == str(checkout)
    deletion = next(line for line in note.splitlines() if "deletes exactly" in line)
    assert deletion.rstrip().endswith(": gone-relative")
    assert cg.checkout_state("relative/path/.git") == "unknown"


def test_runtime_kind_tells_two_virtualenvs_apart_although_they_share_one_executable(tmp_path):
    """Finding on claim g. Every venv's bin/python resolves to the same base
    interpreter; the environment is its sys.prefix."""
    made = []
    for name in ("pipx-like", "shared-hook-venv"):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / name)],
                       check=True)
        made.append(str(tmp_path / name / "bin" / "python"))
    assert os.path.realpath(made[0]) == os.path.realpath(made[1])
    kinds = subprocess.run(
        [made[0], "-c",
         "import sys; from ai_team_sync import git_hook_install as g; "
         "print(g.runtime_kind(sys.argv[1]), g.runtime_kind(sys.argv[2]), "
         "g.runtime_kind(sys.argv[3]))", made[0], made[1], str(tmp_path / "missing" / "python")],
        capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(SOURCE)), check=True)
    assert kinds.stdout.split() == ["same", "separate", "missing"]


def _deploy_hook_step(tmp_path, hook_reports, kind="separate", pipx_reports="abc1234",
                      listed=True):
    """The git-hook-runtime step of scripts/deploy.sh, run as deploy.sh runs it
    (set -euo pipefail), against stand-in interpreters."""
    text = (ROOT / "scripts" / "deploy.sh").read_text()
    step = text[text.index('PIPX_PYTHON="${HOME}'):text.index("# Harness behavior is part of")]
    home = tmp_path / "home"
    pipx = home / ".local/share/pipx/venvs/ai-team-sync/bin"
    pipx.mkdir(parents=True)
    hook = tmp_path / "hookvenv" / "bin" / "python"
    hook.parent.mkdir(parents=True)
    log = tmp_path / "hook-calls.log"
    hook.write_text(f"#!/bin/sh\necho \"$*\" >> {log}\n"
                    f"case \"$1\" in -c) echo {hook_reports} ;; esac\n")
    runtimes = f"printf '%s\\t%s\\t%s\\n' {hook} /opt/a,/opt/b {kind}" if listed else ":"
    (pipx / "python").write_text(
        f"#!/bin/sh\ncase \"$1\" in -c) echo {pipx_reports} ;; *) {runtimes} ;; esac\n")
    for script in (hook, pipx / "python"):
        script.chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nCOMMIT=abc1234\n{step}\necho REACHED-NEXT-STEP"],
        capture_output=True, text=True, env={"HOME": str(home), "PATH": os.environ["PATH"]})
    return done, (log.read_text() if log.exists() else "")


def test_deploy_stops_when_a_hook_runtime_does_not_report_the_deployed_commit(tmp_path):
    done, calls = _deploy_hook_step(tmp_path, hook_reports="f3307ff")
    assert done.returncode != 0 and "REACHED-NEXT-STEP" not in done.stdout
    assert "reports build f3307ff, expected abc1234" in done.stderr
    assert "-m pip install --quiet --force-reinstall --no-deps ." in calls


def test_deploy_reinstalls_a_separate_runtime_and_verifies_the_pipx_one_too(tmp_path):
    done, calls = _deploy_hook_step(tmp_path, hook_reports="abc1234")
    assert done.returncode == 0 and "REACHED-NEXT-STEP" in done.stdout, done.stderr
    assert "-m pip install" in calls and "-> abc1234" in done.stdout
    same, calls = _deploy_hook_step(tmp_path / "same", hook_reports="f3307ff", kind="same")
    assert same.returncode != 0 and "pip install" not in calls      # verified, not reinstalled
    missing, _ = _deploy_hook_step(tmp_path / "missing", hook_reports="abc1234", kind="missing")
    assert missing.returncode != 0 and "cannot be executed" in missing.stderr


def test_deploy_stops_when_the_pipx_install_itself_is_stale(tmp_path):
    """Confirmation bfb28337, finding 5. The hooks are all on the shared venv
    and it is current; the pipx install is stale. Deploy must not continue,
    and must not continue either when no hook runtime is listed at all."""
    done, _ = _deploy_hook_step(tmp_path, hook_reports="abc1234", pipx_reports="stale-pipx")
    assert done.returncode != 0 and "REACHED-NEXT-STEP" not in done.stdout
    assert "pipx install" in done.stderr and "reports build stale-pipx, expected abc1234" in done.stderr
    none, _ = _deploy_hook_step(tmp_path / "none", hook_reports="abc1234",
                                pipx_reports="stale-pipx", listed=False)
    assert none.returncode != 0 and "REACHED-NEXT-STEP" not in none.stdout
    ok, _ = _deploy_hook_step(tmp_path / "ok", hook_reports="abc1234", listed=False)
    assert ok.returncode == 0 and "pipx install -> abc1234" in ok.stdout


def _deploy_remote_step(tmp_path, active_before, active_after, skip=False):
    """The remote-MCP step of scripts/deploy.sh under `set -euo pipefail`, with
    a stand-in systemctl that records what it was asked."""
    text = (ROOT / "scripts" / "deploy.sh").read_text()
    step = text[text.index('REMOTE_MCP_UNIT="${ATS_REMOTE_MCP_UNIT'):
                text.index("echo\necho \"NOTE: a running client")]
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    log, state = tmp_path / "systemctl.log", tmp_path / "restarted"
    (bindir / "systemctl").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        f"case \"$*\" in\n"
        f"  *restart*) touch {state}; exit 0 ;;\n"
        f"  *is-active*) if [ -e {state} ]; then exit {0 if active_after else 3}; "
        f"else exit {0 if active_before else 3}; fi ;;\n"
        "esac\n")
    (bindir / "systemctl").chmod(0o755)
    (bindir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "sleep").chmod(0o755)
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    if skip:
        env["ATS_DEPLOY_SKIP_REMOTE_MCP"] = "1"
    done = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nCOMMIT=abc1234\n{step}\necho REACHED-NEXT-STEP"],
        capture_output=True, text=True, env=env)
    return done, (log.read_text() if log.exists() else "")


def test_deploy_restarts_the_remote_mcp_and_stops_if_it_does_not_come_back(tmp_path):
    """#3800. The remote MCP reports the build it loaded; a deploy that leaves
    it running leaves it answering as the previous build (measured 2026-12-10:
    f16e0dc beside a ceede6a server)."""
    ok, calls = _deploy_remote_step(tmp_path / "ok", active_before=True, active_after=True)
    assert ok.returncode == 0 and "REACHED-NEXT-STEP" in ok.stdout, ok.stderr
    assert "--user restart ats-mcp-remote" in calls and "restarted, loads abc1234" in ok.stdout
    dead, calls = _deploy_remote_step(tmp_path / "dead", active_before=True, active_after=False)
    assert dead.returncode != 0 and "REACHED-NEXT-STEP" not in dead.stdout
    assert "did not come back" in dead.stderr and "restart" in calls
    absent, calls = _deploy_remote_step(tmp_path / "absent", active_before=False,
                                        active_after=False)
    assert absent.returncode == 0 and "restart" not in calls and "not active" in absent.stdout
    skipped, calls = _deploy_remote_step(tmp_path / "skip", active_before=True,
                                         active_after=True, skip=True)
    assert skipped.returncode == 0 and "restart" not in calls and "NOT restarted" in skipped.stdout
