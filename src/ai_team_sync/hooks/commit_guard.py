"""Shared core of the ATS git-hook guards (pre-commit, pre-merge-commit) and the
Bash PreToolUse write guard (#3581 part B).

WHAT THIS LAYER IS. The Claude PreToolUse edit guard (pre_tool_use_lockcheck)
only sees Edit/Write/MultiEdit/NotebookEdit. Shell writes and whole-tree git
operations reach the working tree without it: on 2026-10-13 a `git merge`
changed five files another live session had claimed. These guards ask ATS the
same question at two more choke points -- the commit, and the Bash command --
using the server's own lock reader, POST /api/locks/check.

WHAT IT IS NOT. A git hook runs only when git runs it: `--no-verify`, a
fast-forward merge, cherry-pick/revert/rebase picks, `git am`, and any write
that never becomes a commit are outside it. docs/commit-guard.md lists every
layer's coverage and its residual bypasses. Nothing here claims to cover every
filesystem write.

THE RULE, per resolved path inside a GOVERNED repository
(operator_config.governed_repositories):

* the committing session is identified  -> another live session's lock of ANY
  mode covering the path refuses, and so does a path the committing session
  holds no live lock on (its own claim, the edit guard's claim_check; operator
  ruling 2026-10-14: a commit or merge needs the committer's own authority);
* no session can be identified (a human) -> only another session's EXCLUSIVE
  lock refuses; advisory holders are printed;
* ATS unreachable                        -> refuse (fail closed).

Outside governed repositories the legacy behaviour stays: exclusive refuses,
advisory warns, ATS unreachable allows.

An approved override (override_granted) clears only that lock, exactly as the
edit guard does.
"""

from __future__ import annotations

import datetime as _dt
import getpass
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

OVERRIDE_ENV = "ATS_COMMIT_GUARD_OVERRIDE"
AUDIT_LOG_ENV = "ATS_COMMIT_GUARD_AUDIT_LOG"
TAG = "[ats-commit-guard]"


class GuardUnavailable(RuntimeError):
    """ATS could not be asked, so no verdict exists."""


# --- repository placement -------------------------------------------------

def _git(args: list[str], cwd: str | os.PathLike | None = None,
         check: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=check, env=env)


def repo_roots(cwd: str | os.PathLike | None = None,
               env: dict | None = None) -> tuple[str, str] | None:
    """(worktree toplevel, canonical repo root) for the checkout containing `cwd`.

    The canonical root is the MAIN checkout, derived from
    `git rev-parse --git-common-dir`: a linked worktree's common dir is
    <main>/.git, so sessions working in any worktree of a project anchor to one
    root -- the one ATS stores as session.repo_root and the operator lists as
    governed. None outside a work tree (or for a bare repository).
    """
    out = _git(["rev-parse", "--path-format=absolute", "--show-toplevel",
                "--git-common-dir"], cwd=cwd, env=env)
    if out.returncode != 0:
        return None
    lines = [line for line in out.stdout.splitlines() if line.strip()]
    if len(lines) != 2:
        return None
    top, common = (os.path.realpath(line.strip()) for line in lines)
    if os.path.basename(common) == ".git":
        root = os.path.dirname(common)
    else:
        # A separate git dir (`git init --separate-git-dir`) or a bare repo with a
        # work tree: the toplevel is the only checkout path there is.
        root = top
    return top, root


def governed(root: str) -> bool:
    """Whether `root` is operator-governed. An unreadable operator config raises
    OperatorConfigError: the callers refuse rather than guess."""
    from ai_team_sync.operator_config import governed_repositories

    return os.path.realpath(root).rstrip("/") in governed_repositories()


# --- who is asking ----------------------------------------------------------

@dataclass
class Identity:
    """Who the guard believes is acting. COOPERATIVE, NOT AUTHENTICATED: every
    source below is a value the acting process (or another process of the same
    OS account) can set. See docs/commit-guard.md, "Identity"."""

    session_id: str | None
    # agent | per_session | env_held | env | delegated | none
    source: str
    conflict: str = ""       # non-empty: $ATS_SESSION_ID contradicts the pointer

    @property
    def self_asserted(self) -> bool:
        """An identity that came only from the environment / a capability file,
        with no pointer behind it, so the caller validates it with
        identity_problem() before trusting it."""
        return self.source in ("env", "delegated", "env_held")


def resolve_identity(cid: str | None = None, agent_id: str | None = None) -> Identity:
    """The acting ATS session, local sources only (#3581 review finding 1).

    An identity REMOVES that session's locks from the verdict, so a process
    that inherits or sets another session's id -- the lock holder's -- would
    pass. Order therefore differs from session_pointer.resolve_pointer, where
    $ATS_SESSION_ID always wins:

    0. Inside a Claude Code SUBAGENT (`agent_id`, from the hook payload) whose
       start_session recorded its own session, that agent pointer wins
       (#3677): the per-client pointer is the parent's.
    1. When a Claude session id is known (the hook payload's, else
       $CLAUDE_CODE_SESSION_ID / the live-cid record) and its per-session
       pointer ~/.ats_session_<client id> exists, the POINTER wins. A different
       $ATS_SESSION_ID is a conflict -- the caller refuses and names both --
       UNLESS it names a session this same Claude session's own keyring holds
       OPEN (`env_held`, #3677): a git hook cannot tell which subagent of the
       Claude session is committing, so a subagent may say which of the Claude
       session's own sessions it is. Self-asserted, so still validated.
    2. Otherwise $ATS_SESSION_ID, then a delegated child's capability file --
       both self-asserted, so the caller must validate them with
       identity_problem() before trusting them.
    3. The shared ~/.ats_session is never used: it names whichever session on
       the box wrote it last.
    """
    from ai_team_sync import session_pointer as sp

    env = (os.environ.get("ATS_SESSION_ID") or "").strip()
    cid = (cid or sp.claude_session_id() or "").strip()
    agent = (agent_id or "").strip()
    if cid:
        pointer, source, whose = "", "", ""
        if agent:
            pointer = sp.read_agent_pointer(cid, agent) or ""
            # Stricter than the per-client pointer: an agent pointer counts
            # only when it names a session whose own capability this Claude
            # session's keyring holds, so a stray or planted file can never
            # make another client's session "mine".
            try:
                if pointer and pointer not in sp.held_capability_sessions(cid):
                    pointer = ""
            except Exception:  # noqa: BLE001 — unreadable keyring: not proven
                pointer = ""
            source, whose = "agent", f"this subagent's own ATS pointer ({cid[:8]}/{agent}"
        if not pointer:
            # Full-id pointer, or a pre-#3593-r2 eight-character one (read only).
            pointer = sp.read_session_pointer(cid) or ""
            source, whose = "per_session", f"this Claude session's own ATS pointer ({cid[:8]}"
        if pointer:
            conflict = ""
            if env and env != pointer:
                if env in sp.open_capability_sessions(cid):
                    return Identity(env, "env_held")
                conflict = (f"$ATS_SESSION_ID={env} contradicts {whose} -> {pointer}), and "
                            f"it is not a session this Claude session's keyring holds open. "
                            f"An inherited or borrowed session id would remove that "
                            f"session's locks from the verdict; unset ATS_SESSION_ID or "
                            f"fix the pointer.")
            return Identity(pointer, source, conflict)
    if env:
        return Identity(env, "env")
    delegated = sp.load_delegated_capability()
    if delegated:
        return Identity(delegated[0], "delegated")
    return Identity(None, "none")


def identify_session() -> tuple[str | None, str]:
    """(session id, source) without validation; kept for callers that only
    display it. Guards use resolve_identity() + identity_problem()."""
    ident = resolve_identity()
    return ident.session_id, ident.source


def identity_problem(ident: Identity, results: list[dict], timeout: float = 5.0,
                     governed_repo: bool = False) -> str:
    """Why `ident` must not be trusted, or '' when it may be.

    Checks against existing endpoints:

    * ownership -- /api/locks/check, asked WITH this session id, sets
      caller_identity_unresolved when the server's #2741 boundary
      (routers/locks.cross_account: the kernel's uid for this loopback socket vs
      the session's creator_uid) refuses the claim, or the id is unknown;
    * liveness -- GET /api/sessions/<id> must say status 'active';
    * creator -- the same read's creator_uid must be this process's uid. A NULL
      creator_uid (a legacy row from before #2741, which cross_account accepts
      for an ordinary account) is unverified, and refused in a governed repo.

    Raises GuardUnavailable when the liveness read fails in transport."""
    sid = ident.session_id
    if not sid:
        return ""
    if any(r.get("caller_identity_unresolved") for r in results):
        return (f"ATS does not accept session {sid} as one owned by this OS account "
                f"(unknown id, or created by another account)")
    try:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{server_url()}/api/sessions/{sid}")
    except Exception as exc:
        raise GuardUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code == 404:
        return f"session {sid} is not known to ATS"
    if resp.status_code != 200:
        raise GuardUnavailable(f"GET /api/sessions/{sid} returned {resp.status_code}")
    body = resp.json() or {}
    status = str(body.get("status", ""))
    if status != "active":
        return f"session {sid} is '{status}', not active"
    creator = body.get("creator_uid")
    if creator is None:
        if governed_repo:
            return (f"session {sid} is a legacy row with no recorded creator (pre-#2741), "
                    f"so its ownership cannot be verified")
    elif creator != os.getuid():
        return f"session {sid} was created by another OS account (uid {creator})"
    return ""


# --- asking ATS ---------------------------------------------------------------

def server_url() -> str:
    return os.environ.get("ATS_SERVER_URL", "http://localhost:8400").rstrip("/")


def check_paths(paths: list[str], repo_root: str, session_id: str | None,
                timeout: float = 5.0) -> list[dict]:
    """POST /api/locks/check for repo-relative `paths` placed in `repo_root`.

    Raises GuardUnavailable on any transport or protocol failure; never returns
    a partial answer."""
    try:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{server_url()}/api/locks/check", json={
                "paths": paths, "repo_root": repo_root, "session_id": session_id or ""})
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:  # transport, HTTP status, JSON
        raise GuardUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(data, list) or len(data) != len(paths):
        raise GuardUnavailable("unexpected /api/locks/check response shape")
    return data


@dataclass
class Holder:
    path: str
    session_id: str
    agent: str
    mode: str
    pattern: str
    reason: str = ""

    def line(self) -> str:
        why = f' -- "{self.reason}"' if self.reason else ""
        return (f"  {self.path} -- {self.mode} lock '{self.pattern}' held by "
                f"{self.agent} (session {self.session_id}){why}")


@dataclass
class Verdict:
    blocking: list[Holder] = field(default_factory=list)
    advisory: list[Holder] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blocking


def foreign_holders(results: list[dict], my_session_id: str | None,
                    sibling_ids: set[str] | None = None) -> list[Holder]:
    """Every OTHER session's lock in a /api/locks/check answer.

    Own locks are recognised by the server (is_own, which it grants only to a
    session the requesting OS account owns) or by exact session id. A lock held
    by a SIBLING (sibling_ids: this Claude session's own sessions, see
    held_siblings) is not another session's either -- the edit guard's #3593
    rule. Agent label text is never matched by containment (#2893): the old
    cid8-substring fallback is gone. Locks with an approved override for this
    caller are not foreign obstacles."""
    siblings = sibling_ids or set()
    out: list[Holder] = []
    for result in results:
        path = str(result.get("path", ""))
        for match in result.get("matches") or []:
            sid = str(match.get("session_id", ""))
            if match.get("is_own") or (my_session_id and sid == my_session_id):
                continue
            if sid and sid in siblings:
                continue
            if match.get("override_granted"):
                continue
            out.append(Holder(path=path, session_id=sid, agent=str(match.get("agent", "")),
                              mode=str(match.get("mode", "")),
                              pattern=str(match.get("pattern", "")),
                              reason=str(match.get("reason", "") or "")))
    return out


def held_siblings(cid: str | None, my_session_id: str | None,
                  sessions: list) -> tuple[str, set[str], set[str]]:
    """(sibling label, held, sibling ids) for this Claude session (#3593/#3677).

    A sibling is an ACTIVE session whose label is exactly 'claude-code:<cid8>'
    AND whose own capability this Claude session's private keyring holds: the
    Claude session itself, its registered subagents, and its other sessions.
    Every subagent shares the Claude session's id and the git hook's
    environment, so a commit guard cannot tell which of them is committing; a
    lock one of them holds is therefore never "another session's" to it -- the
    same rule the edit guard applies. ('', set(), set()) when no usable Claude
    session id is known (a human's shell), inside a delegated child, or when
    the keyring is unreadable (no proven sibling, no exemption)."""
    from ai_team_sync import session_pointer as sp
    from ai_team_sync.hooks.pre_tool_use_lockcheck import (canonical_sibling_label,
                                                           sibling_session_ids)

    cid = (cid or "").strip()
    label = canonical_sibling_label(cid)
    if not label:
        return "", set(), set()
    try:
        held = sp.held_capability_sessions(cid)
    except Exception:  # noqa: BLE001 — unreadable keyring: no sibling is trusted
        return label, set(), set()
    return label, held, sibling_session_ids(sessions, label, my_session_id) & held


def fetch_sessions(timeout: float = 5.0) -> list:
    """GET /api/sessions. Raises GuardUnavailable on any read failure."""
    try:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            s = client.get(f"{server_url()}/api/sessions")
            s.raise_for_status()
            sessions = s.json()
    except Exception as exc:  # transport, HTTP status, JSON
        raise GuardUnavailable(f"{type(exc).__name__}: {exc}") from exc
    return sessions if isinstance(sessions, list) else sessions.get("sessions", [])


def own_claim_gaps(paths: list[str], repo_root: str, session_id: str,
                   timeout: float = 5.0, *, sibling_label: str = "",
                   held_session_ids: set[str] | None = None) -> list[tuple[str, str]]:
    """(path, reason) for each path `session_id` holds no live lock on.

    The same decision the edit guard makes (claim_check over GET /api/sessions
    and GET /api/locks), including its sibling rule when `sibling_label` and
    `held_session_ids` are given. Raises GuardUnavailable on any read failure."""
    from ai_team_sync.hooks.pre_tool_use_lockcheck import claim_check

    try:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            s = client.get(f"{server_url()}/api/sessions")
            s.raise_for_status()
            lk = client.get(f"{server_url()}/api/locks")
            lk.raise_for_status()
            sessions, locks = s.json(), lk.json()
    except Exception as exc:  # transport, HTTP status, JSON
        raise GuardUnavailable(f"{type(exc).__name__}: {exc}") from exc
    sessions = sessions if isinstance(sessions, list) else sessions.get("sessions", [])
    locks = locks if isinstance(locks, list) else locks.get("locks", [])
    gaps = []
    for path in paths:
        ok, reason = claim_check(path, repo_root, session_id, "", sessions, locks,
                                 sibling_label=sibling_label,
                                 held_session_ids=held_session_ids)
        if not ok:
            gaps.append((path, reason))
    return gaps


def verdict(holders: list[Holder], *, governed_repo: bool, identified: bool) -> Verdict:
    """Apply the rule in the module docstring to foreign holders."""
    v = Verdict()
    for h in holders:
        if h.mode == "exclusive" or (governed_repo and identified):
            v.blocking.append(h)
        else:
            v.advisory.append(h)
    return v


# --- which of this client's sessions commits here (#3913) -----------------------

def committing_session(pointer_sid: str | None, root: str, paths: list[str],
                       sessions: list, locks: list, sibling_ids: set[str]) -> str | None:
    """The session a commit of `paths` in repository `root` is recorded against.

    One Claude session may hold several ATS sessions, one per repository it
    works in, and its single pointer names only the one started last. The
    commit belongs to the session that holds the claim on the committed paths:

    1. the pointer's session, when it is not anchored to another repository and
       holds a live lock covering at least one committed path;
    2. else the sibling (`sibling_ids`: this Claude session's other ACTIVE
       sessions whose capability its keyring holds -- held_siblings) holding
       live locks on the most committed paths, one anchored to `root` first;
    3. else, when the pointer's session is anchored to another repository, the
       single sibling anchored to `root`;
    4. else the pointer's session, as before.

    Pure function of its inputs. It selects among sessions that are already
    this client's own; it never makes another client's session "mine"."""
    from ai_team_sync.hooks.pre_tool_use_lockcheck import _covered_by, _shared_root

    by_id = {str(s.get("id", "")): s for s in sessions or []}

    def anchor(sid: str) -> str:
        raw = str((by_id.get(sid) or {}).get("repo_root") or "").rstrip("/")
        return _shared_root(raw) if raw else ""

    def covered(sid: str) -> int:
        return sum(1 for p in paths if _covered_by(p, root, {sid}, locks))

    pointer_elsewhere = bool(pointer_sid) and bool(anchor(pointer_sid)) \
        and anchor(pointer_sid) != root
    if pointer_sid and not pointer_elsewhere and covered(pointer_sid):
        return pointer_sid
    ranked = sorted(((covered(sid), anchor(sid) == root, sid)
                     for sid in sibling_ids if sid != pointer_sid), reverse=True)
    if ranked and ranked[0][0] > 0:
        return ranked[0][2]
    if pointer_elsewhere or not pointer_sid:
        here = [sid for _n, is_here, sid in ranked if is_here]
        if len(here) == 1:
            return here[0]
    return pointer_sid


# --- git maintenance after the commit (#3913) ---------------------------------

CHECKOUT_LIVE, CHECKOUT_GONE, CHECKOUT_UNKNOWN = "live", "gone", "unknown"


def checkout_state(pointer: str) -> str:
    """Whether the checkout a worktree registration points at exists, as far as
    THIS account can tell.

    'gone' only when the kernel says the path is absent (ENOENT/ENOTDIR). A
    path this account may not look at (EACCES on a parent directory: another
    account's private directory) is 'unknown', never 'gone': treating
    "cannot see" as "missing" is exactly how `git worktree prune` deleted three
    live registrations on 2026-12-10 (review 44eef7d0, maintenance finding)."""
    if not pointer or not os.path.isabs(pointer):
        return CHECKOUT_UNKNOWN  # a relative path proves nothing from here
    try:
        os.lstat(pointer)
        return CHECKOUT_LIVE
    except (FileNotFoundError, NotADirectoryError):
        # Absent as named. Still only 'gone' if the nearest existing ancestor is
        # one this account can search; otherwise the absence is not proven.
        parent = os.path.dirname(pointer.rstrip("/"))
        while parent and parent != "/" and not os.path.lexists(parent):
            parent = os.path.dirname(parent)
        return CHECKOUT_GONE if os.access(parent or "/", os.X_OK) else CHECKOUT_UNKNOWN
    except OSError:
        return CHECKOUT_UNKNOWN


def maintenance_blockers(common_dir: str | os.PathLike) -> list[tuple[str, str, str, str]]:
    """(worktree id, owning account, checkout path, checkout state) for each
    linked-worktree metadata directory under `<common_dir>/worktrees` that this
    account cannot write.

    git runs its automatic maintenance after the commit is complete (and, in
    git 2.43, before the post-commit hook). `git gc`
    expires reflogs of every worktree, which needs a lock file inside each
    `worktrees/<id>/` directory; one directory another account created without
    group write makes that step fail with "cannot lock ref 'worktrees/<id>/HEAD'
    ... Permission denied / fatal: failed to run reflog / error: task 'gc'
    failed" on every commit, although the commit itself succeeded.

    The state is checkout_state() of the path the entry's `gitdir` file names:
    live, gone, or unknown. Never raises."""
    out: list[tuple[str, str, str, str]] = []
    try:
        entries = sorted(os.scandir(os.path.join(common_dir, "worktrees")),
                         key=lambda e: e.name)
    except OSError:
        return out
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if os.access(entry.path, os.W_OK | os.X_OK):
                continue
            uid = entry.stat(follow_symlinks=False).st_uid
        except OSError:
            continue
        try:
            import pwd

            owner = pwd.getpwuid(uid).pw_name
        except (KeyError, ImportError):
            owner = f"uid {uid}"
        checkout, state = "", CHECKOUT_UNKNOWN
        try:
            # Git appends one LF to the pathname. Preserve every other byte,
            # including whitespace in the pathname itself.
            pointer = os.fsdecode(Path(entry.path, "gitdir").read_bytes().removesuffix(b"\n"))
            if "\x00" in pointer:
                pointer = ""
            if pointer and not os.path.isabs(pointer):
                # git resolves a RELATIVE backlink from the registration
                # directory itself (worktree.useRelativePaths), never from the
                # working directory of whoever reads it (confirmation bfb28337).
                # It is JOINED and handed to the kernel as it is; collapsing
                # `..` lexically names a different file when a component before
                # it is a symlink, and a live checkout then read as gone
                # (confirmation 318f3ba6).
                pointer = os.path.join(os.getcwd(), entry.path, pointer)
            checkout = os.path.dirname(pointer) if pointer else ""
            state = checkout_state(pointer)
            if state == CHECKOUT_LIVE:
                checkout = os.path.realpath(checkout)  # what the kernel reached, for display
        except OSError:
            pass  # unreadable: not proven anything
        out.append((entry.name, owner, checkout, state))
    return out


def maintenance_note(commit_hash: str, common_dir: str, root: str,
                     blockers: list[tuple[str, str, str, str]]) -> str:
    """What to print after a commit when git's maintenance cannot succeed.

    The repair names exact directories, and only those whose checkout is
    PROVEN gone. It never says `git worktree prune`: run by the owning account,
    prune also deletes the registration of every LIVE worktree that account
    cannot see (a checkout under another account's private directory looks
    missing to it). Measured 2026-12-10 on /opt/tower-echo-brain: pruning two
    stale entries as the service account removed three live registrations as
    well; they had to be rebuilt by hand."""
    worktrees = os.path.join(common_dir, "worktrees")
    owners = ", ".join(sorted({b[1] for b in blockers}))
    gone = [b for b in blockers if b[3] == CHECKOUT_GONE]
    live = [b for b in blockers if b[3] == CHECKOUT_LIVE]
    unknown = [b for b in blockers if b[3] == CHECKOUT_UNKNOWN]
    lines = [
        f"{TAG} commit {commit_hash[:8]} SUCCEEDED and is in the repository. Separately, "
        f"git's automatic maintenance (gc) cannot write {len(blockers)} linked-worktree "
        f"metadata director{'y' if len(blockers) == 1 else 'ies'} under {worktrees} "
        f"owned by {owners}.",
        f"{TAG} Any \"cannot lock ref 'worktrees/...'\", \"failed to run reflog\" or "
        f"\"task 'gc' failed\" lines printed with this commit are that MAINTENANCE "
        f"failure, not a commit failure: do not retry or amend the commit.",
    ]
    if gone:
        names = " ".join(b[0] for b in gone[:8]) + (
            f" (+{len(gone) - 8} more)" if len(gone) > 8 else "")
        lines.append(
            f"{TAG} Repair ({len(gone)} stale: the checkout is gone): the owning account "
            f"deletes exactly these directories in {worktrees}: {names}")
    for name, owner, checkout, _state in live[:8]:
        lines.append(
            f"{TAG} Repair ({name}: a live checkout at {checkout or '?'}): {owner} gives "
            f"the group write access to that ONE directory, or removes its worktree "
            f"(`git worktree remove`).")
    for name, owner, checkout, _state in unknown[:8]:
        lines.append(
            f"{TAG} NOT a deletion candidate ({name}): this account cannot see "
            f"{checkout or 'its checkout'}, so whether it still exists is unknown. "
            f"{owner}, who can see it, decides: write access for the group on that ONE "
            f"directory if it is in use, `git worktree remove` if it is not.")
    lines.append(
        f"{TAG} Do NOT run `git worktree prune` as another account (it also deletes the "
        f"registrations of live worktrees that account cannot see), and do not chmod "
        f"the repository.")
    return "\n".join(lines)


# --- is this hook the build the server is? (#3913) ----------------------------

def runtime_skew(timeout: float = 2.0) -> str:
    """'' when this hook process and the ATS server are the same build, or when
    either cannot say; otherwise one line naming both and the remedy.

    The git hooks of a governed repository run from the interpreter that
    `ats hooks install` wrote into them. That install is not the one
    `scripts/deploy.sh` reinstalls unless deploy refreshes it too: on
    2026-12-10 the hooks had been a 2026-11-10 copy for a month, so guard rules
    released since then (#3677's sibling rule) were absent exactly where a
    commit is judged. Never raises."""
    try:
        import httpx

        from ai_team_sync import build_info

        mine = build_info.identity("git-hook")
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{server_url()}/api/version")
        theirs = resp.json() if resp.status_code == 200 else {}
    except Exception:  # noqa: BLE001 — a notice must never fail a commit
        return ""
    a, b = str(mine.get("commit") or ""), str(theirs.get("commit") or "")
    if not a or not b or "unknown" in (a, b) or a == b:
        return ""
    if mine.get("revision_source") != "stamp" or theirs.get("revision_source") != "stamp":
        return ""  # a development checkout on either side says nothing about a deploy
    return (f"{TAG} WARNING: this git hook runs ATS build {a} "
            f"({mine.get('package_path')}), but the ATS server is build {b}. Guard rules "
            f"released since {a} are not applied to this commit. Refresh the hook runtime: "
            f"scripts/deploy.sh in the ATS checkout (it reinstalls the git-hook runtime), "
            f"or `ats hooks install` to point the hooks at the current install.")


# --- override audit -----------------------------------------------------------

def audit_log_path() -> Path:
    override = (os.environ.get(AUDIT_LOG_ENV) or "").strip()
    if override:
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "ai-team-sync" / "commit-guard-audit.log"


def record_override(*, hook: str, reason: str, repo_root: str, paths: list[str],
                    session_id: str | None, would_block: list[Holder] | None,
                    note: str = "") -> Path | None:
    """Append one JSON line per override. Returns the log path, or None when it
    could not be written (the override still proceeds; the warning says so)."""
    path = audit_log_path()
    try:
        user = getpass.getuser()
    except Exception:
        user = str(os.getuid())
    entry = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "hook": hook, "reason": reason, "repo_root": repo_root, "cwd": os.getcwd(),
        "user": user, "session_id": session_id or "", "paths": paths[:200],
        "would_block": [h.__dict__ for h in (would_block or [])],
        "note": note,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        return path
    except OSError:
        return None


# --- the git-hook entry point -----------------------------------------------

def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def run_git_guard(hook: str, paths: list[str], cwd: str | None = None) -> int:
    """Shared body of pre-commit and pre-merge-commit. Returns the exit code."""
    from ai_team_sync.operator_config import OperatorConfigError

    paths = sorted({p for p in paths if p})
    if not paths:
        return 0
    roots = repo_roots(cwd)
    if roots is None:
        return 0
    _top, root = roots
    override = (os.environ.get(OVERRIDE_ENV) or "").strip()
    ident = resolve_identity()
    sid = ident.session_id

    skew = runtime_skew()
    if skew:
        _err(skew)

    if ident.conflict:
        if override:
            return _override(hook, override, root, paths, sid, None,
                             note=f"identity conflict: {ident.conflict}")
        _err(f"\n{TAG} REFUSED ({hook}): {ident.conflict}")
        return 1

    try:
        is_governed = governed(root)
    except OperatorConfigError as exc:
        if override:
            return _override(hook, override, root, paths, sid, None,
                             note=f"operator config invalid: {exc}")
        _err(f"\n{TAG} REFUSED ({hook}): the ATS operator config is invalid, so this "
             f"guard cannot tell whether {root} is governed:\n  {exc}\n"
             f"Fix ~/.config/ai-team-sync/operator.toml, or bypass with "
             f"{OVERRIDE_ENV}=<reason> (audited).")
        return 1

    try:
        results = check_paths(paths, root, sid)
        problem = identity_problem(ident, results, governed_repo=is_governed)
        if problem:
            if ident.self_asserted and is_governed and not override:
                _err(f"\n{TAG} REFUSED ({hook}) in governed repository {root}: the "
                     f"committing identity came from the environment "
                     f"(${'ATS_SESSION_ID' if ident.source == 'env' else 'delegated capability'}"
                     f") and is not valid: {problem}.\nUnset it, or commit from the "
                     f"session that owns it.")
                return 1
            # Not trusted: judge as an unidentified committer, with a fresh answer
            # (the invalid id may still have been honoured for is_own).
            _err(f"{TAG} note: ignoring session identity ({problem}); judging as an "
                 f"unidentified committer.")
            sid = None
            results = check_paths(paths, root, None)
    except GuardUnavailable as exc:
        if override:
            return _override(hook, override, root, paths, sid, None,
                             note=f"ATS unreachable: {exc}")
        if not is_governed:
            return 0  # legacy: coordination never wedges an ungoverned repo
        _err(f"\n{TAG} REFUSED ({hook}): {root} is an ATS-governed repository and the "
             f"ATS server at {server_url()} could not be asked ({exc}).\n"
             f"This guard fails closed. Start the server, or bypass with "
             f"{OVERRIDE_ENV}=<reason> (printed and audited) or "
             f"`git commit --no-verify` (unaudited).")
        return 1

    # This Claude session's own sessions (#3593 rule, extended here by #3677):
    # its subagents share its id and this hook's environment, so the commit
    # guard cannot tell which of them commits. A lock one of them holds is
    # not another session's, exactly as in the edit guard. A failed read only
    # withholds the exemption (stricter), it never grants anything.
    from ai_team_sync import session_pointer as sp

    sibling_label, held, siblings = "", set(), set()
    cid = (sp.claude_session_id() or "").strip()
    if cid:
        try:
            sibling_label, held, siblings = held_siblings(cid, None, fetch_sessions())
        except GuardUnavailable:
            sibling_label, held, siblings = "", set(), set()

    holders = foreign_holders(results, sid, siblings)
    v = verdict(holders, governed_repo=is_governed, identified=bool(sid))
    # Visible, never blocking: which of these paths another session of this
    # same Claude session holds (a parallel subagent, the parent).
    sibling_lines = sorted({
        f"  {r.get('path')} -- {m.get('mode')} lock '{m.get('pattern')}' held by "
        f"{m.get('agent')} (session {m.get('session_id')})"
        for r in results for m in (r.get("matches") or [])
        if str(m.get("session_id", "")) in siblings
        and str(m.get("session_id", "")) != (sid or "") and not m.get("is_own")})
    if sibling_lines:
        _err(f"{TAG} note ({hook}): these paths are held by another session of this "
             f"same Claude session; not another session's lock, not blocking:")
        for line in sibling_lines:
            _err(line)
    if override:
        return _override(hook, override, root, paths, sid, v.blocking)

    if v.advisory:
        _err(f"\n{TAG} WARNING ({hook}): these paths overlap another session's live "
             f"advisory lock:")
        for h in v.advisory:
            _err(h.line())
    if v.ok and is_governed and sid:
        try:
            gaps = own_claim_gaps(paths, root, sid, sibling_label=sibling_label,
                                  held_session_ids=held)
        except GuardUnavailable as exc:
            _err(f"\n{TAG} REFUSED ({hook}): could not read ATS sessions/locks to check "
                 f"session {sid}'s own claim in {root} ({exc}). This guard fails closed.")
            return 1
        if gaps:
            _err(f"\n{TAG} REFUSED ({hook}) for session {sid} in {root}: it holds no "
                 f"claim on {len(gaps)} path(s):")
            for path, reason in gaps:
                _err(f"  {path} -- {reason}")
            _err("Work in this repository through a session anchored here that holds "
                 "locks on these files (start_session with repo_root and scope), or "
                 f"bypass with {OVERRIDE_ENV}=<reason> (printed and audited).")
            return 1
    if v.ok:
        return 0
    who = (f"session {sid}" if sid else
           "an unidentified committer (no ATS session; only EXCLUSIVE locks refuse)")
    _err(f"\n{TAG} REFUSED ({hook}) for {who} in {root}:")
    for h in v.blocking:
        _err(h.line())
    _err("Coordinate with the holder (ats lock check / request_override), or bypass "
         f"with {OVERRIDE_ENV}=<reason> (printed and audited).")
    return 1


def _override(hook: str, reason: str, root: str, paths: list[str], sid: str | None,
              blocking: list[Holder] | None, note: str = "") -> int:
    log = record_override(hook=hook, reason=reason, repo_root=root, paths=paths,
                          session_id=sid, would_block=blocking, note=note)
    _err(f"\n{TAG} OVERRIDE ({hook}) in {root}: {OVERRIDE_ENV}={reason!r}")
    for h in blocking or []:
        _err("  bypassed:" + h.line())
    if note:
        _err(f"  note: {note}")
    _err(f"  audit: {log}" if log else "  audit: COULD NOT WRITE the audit log")
    return 0


# --- path sets ------------------------------------------------------------------

def staged_paths(cwd: str | None = None) -> list[str]:
    """Index vs HEAD (vs the empty tree before the first commit), renames split
    into their delete and add halves: removing a claimed path is a change to it."""
    out = _git(["diff", "--cached", "--name-only", "--no-renames", "-z"], cwd=cwd)
    if out.returncode != 0:
        raise GuardUnavailable(f"git diff --cached failed: {out.stderr.strip()}")
    return [p for p in out.stdout.split("\0") if p]


def merge_heads(cwd: str | None = None) -> list[str]:
    """Commits named in MERGE_HEAD (several for an octopus). Present while a
    conflicted merge is being concluded by `git commit`; git 2.43 has NOT yet
    written it when pre-merge-commit runs (measured), so there the staged set
    is the merge's effect."""
    out = _git(["rev-parse", "--git-path", "MERGE_HEAD"], cwd=cwd)
    if out.returncode != 0:
        return []
    path = out.stdout.strip()
    if cwd and not os.path.isabs(path):
        path = os.path.join(cwd, path)
    try:
        return [line.strip() for line in Path(path).read_text().splitlines() if line.strip()]
    except OSError:
        return []


def merge_incoming_paths(cwd: str | None = None) -> list[str]:
    """Paths the merged side(s) changed since the merge base (HEAD...MERGE_HEAD).
    Three-dot on purpose: two-dot would also list paths changed only on the
    current branch, which the merge does not touch."""
    paths: set[str] = set()
    for head in merge_heads(cwd):
        out = _git(["diff", "--name-only", "--no-renames", "-z", f"HEAD...{head}"], cwd=cwd)
        if out.returncode == 0:
            paths.update(p for p in out.stdout.split("\0") if p)
    return sorted(paths)
