#!/usr/bin/env python3
"""Post-commit hook: records the commit against the session that holds the
claim on it, and says plainly when git's own maintenance will fail afterwards.

git runs this hook after the commit object and the branch are written and
after its automatic maintenance (gc) was attempted (measured, git 2.43:
maintenance output precedes this hook's). So this hook has the last word on
what happened. Nothing here can fail the commit.
"""

from __future__ import annotations

import os
import subprocess
import sys

import httpx

SERVER = os.environ.get("ATS_SERVER_URL", "http://localhost:8400")


def _session_id() -> str | None:
    """This agent's own session, or None.

    Recording a commit is a mutation, and commit time counts as liveness for
    the reaper, so the shared ~/.ats_session is refused like every other
    mutation refuses it: it names whichever session on the box wrote it last.
    """
    from ai_team_sync import session_pointer as sp

    session_id, source = sp.resolve_pointer_source()
    if source in ("env", "per_session"):
        return session_id
    # A delegated child has no pointer: its identity is the capability file its
    # supervisor wrote for it, the source the pre-commit guard already accepts
    # (commit_guard.resolve_identity, "delegated"). Without this its commits
    # passed the guard and were recorded against nobody (#3913).
    delegated = sp.load_delegated_capability()
    return delegated[0] if delegated else None


def _head() -> tuple[str, str]:
    hash_result = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    )
    msg_result = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"], capture_output=True, text=True, check=True
    )
    return hash_result.stdout.strip(), msg_result.stdout.strip()


def _committed_paths() -> list[str]:
    """Paths the commit at HEAD changed against its first parent (every path
    for a root commit), renames split into their two halves."""
    out = subprocess.run(
        ["git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r",
         "--no-renames", "-z", "HEAD"], capture_output=True, text=True)
    return [p for p in out.stdout.split("\0") if p] if out.returncode == 0 else []


def _attributed_session(pointer_sid: str | None, root: str) -> str | None:
    """The session this commit is recorded against (#3913): of this Claude
    session's own sessions, the one holding the claim on the committed paths
    (commit_guard.committing_session). Any failure keeps the pointer's."""
    from ai_team_sync import session_pointer as sp
    from ai_team_sync.hooks import commit_guard as cg

    cid = (sp.claude_session_id() or "").strip()
    if not cid:
        return pointer_sid
    try:
        with httpx.Client(timeout=5) as client:
            sessions = client.get(f"{SERVER}/api/sessions")
            locks = client.get(f"{SERVER}/api/locks")
            sessions.raise_for_status()
            locks.raise_for_status()
            sessions, locks = sessions.json(), locks.json()
        sessions = sessions if isinstance(sessions, list) else sessions.get("sessions", [])
        locks = locks if isinstance(locks, list) else locks.get("locks", [])
        _label, _held, siblings = cg.held_siblings(cid, None, sessions)
        if pointer_sid and pointer_sid not in siblings and not any(
                str(s.get("id", "")) == pointer_sid for s in sessions):
            return pointer_sid
        return cg.committing_session(pointer_sid, root, _committed_paths(), sessions,
                                     locks, siblings)
    except Exception:  # noqa: BLE001 — attribution must never fail a commit
        return pointer_sid


def _common_dir() -> str:
    out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def main():
    """Never fails and never raises: the commit already exists, and a traceback
    after it would read as a failed commit."""
    try:
        _record_and_report()
    except Exception:  # noqa: BLE001
        pass
    sys.exit(0)


def _record_and_report() -> None:
    from ai_team_sync.hooks import commit_guard as cg

    try:
        commit_hash, message = _head()
    except subprocess.CalledProcessError:
        return

    pointer_sid = _session_id()
    try:
        roots = cg.repo_roots()
    except Exception:  # noqa: BLE001
        roots = None
    root = roots[1] if roots else ""
    session_id = _attributed_session(pointer_sid, root) if root else pointer_sid

    if session_id:
        try:
            with httpx.Client(timeout=5) as client:
                resp = client.post(f"{SERVER}/api/sessions/{session_id}/commits", json={
                    "session_id": session_id,
                    "commit_hash": commit_hash,
                    "message": message,
                })
            if getattr(resp, "status_code", 500) < 300 and session_id != pointer_sid:
                print(f"{cg.TAG} commit {commit_hash[:8]} recorded for session {session_id}, "
                      f"which holds the claim on these paths in {root}"
                      + (f" (the pointer names {pointer_sid})." if pointer_sid else "."),
                      file=sys.stderr)
        except Exception:  # noqa: BLE001 — server down, odd reply: the commit stands
            pass

    # Last, so the final lines of a commit whose maintenance failed say what
    # the git errors above them mean.
    try:
        common = _common_dir()
        blockers = cg.maintenance_blockers(common) if common else []
        if blockers:
            print(cg.maintenance_note(commit_hash, common, root or os.getcwd(), blockers),
                  file=sys.stderr)
    except Exception:  # noqa: BLE001 — a notice must never fail a commit
        pass


if __name__ == "__main__":
    main()
