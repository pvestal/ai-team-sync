"""Git status endpoints for session change tracking."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync.database import get_db
from ai_team_sync.git_utils import (
    files_match_patterns,
    get_repo_root,
    get_uncommitted_files,
    uncommitted_for_scope,
)
from ai_team_sync.models import Session

router = APIRouter(prefix="/git", tags=["git"])


class SessionChangesResponse(BaseModel):
    """Uncommitted changes within a session's scope."""

    session_id: str
    scope_patterns: list[str]
    uncommitted_files: list[str]
    files_by_pattern: dict[str, list[str]]
    total_files: int


@router.get("/session/{session_id}/changes", response_model=SessionChangesResponse)
async def get_session_changes(session_id: str, db: AsyncSession = Depends(get_db)):
    """Get uncommitted git changes that fall within this session's scope."""
    # Get session
    result = await db.execute(select(Session).where(Session.id == session_id))
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, "Session not found")

    scope_patterns = json.loads(session.scope) if session.scope else []
    if not scope_patterns:
        return SessionChangesResponse(
            session_id=session_id,
            scope_patterns=[],
            uncommitted_files=[],
            files_by_pattern={},
            total_files=0,
        )

    # Anchor to the SESSION's repo, not the ATS server's cwd. get_repo_root()
    # with no argument resolves from Path.cwd() -- wherever ats-server happened
    # to be launched -- so a session working in any other repo was answered
    # about the wrong tree, which reads as a false all-clear. session.repo_root
    # was loaded above and never read; #2554 added it and uncommitted_for_scope
    # for the reaper, and this endpoint is the same question.
    if (session.repo_root or "").strip():
        all_matching = uncommitted_for_scope(session.repo_root, scope_patterns)
        files_by_pattern = files_match_patterns(all_matching, scope_patterns)
    else:
        # Legacy session with no repo_root: keep the cwd behaviour rather than
        # returning silence to a caller that may well be in the right repo.
        uncommitted = get_uncommitted_files(get_repo_root())
        files_by_pattern = files_match_patterns(uncommitted, scope_patterns)
        all_matching = list({f for files in files_by_pattern.values() for f in files})

    return SessionChangesResponse(
        session_id=session_id,
        scope_patterns=scope_patterns,
        uncommitted_files=all_matching,
        files_by_pattern=files_by_pattern,
        total_files=len(all_matching),
    )


class PreCommitCheckRequest(BaseModel):
    """Request to check if staged files conflict with active locks."""

    staged_files: list[str] | None = None  # If None, auto-detect from git
    # Caller's git root: places RELATIVE staged paths in that repository
    # (docs/lock-readers.md). Absolute paths carry their own location; '' leaves
    # relative paths on the legacy match-everywhere rule.
    repo_root: str = ""
    # The caller's own session, so its own locks do not block its own commit
    # (#2757). A CLAIM, not proof: honoured only when the requesting OS account
    # owns it. Omit it and the server resolves the caller itself.
    session_id: str = ""


class PreCommitCheckResponse(BaseModel):
    """Result of pre-commit lock check."""

    can_proceed: bool
    warnings: list[str]
    blocking_locks: list[dict]
    advisory_locks: list[dict]
    # True when no session could be established for this caller, so the verdict
    # is the conservative one and may count the caller's own locks (#2757).
    caller_identity_unresolved: bool = False
    caller_session_id: str | None = None


@router.post("/pre-commit-check", response_model=PreCommitCheckResponse)
async def pre_commit_check(
    body: PreCommitCheckRequest, request: Request, db: AsyncSession = Depends(get_db)
):
    """
    Check if staged files conflict with active locks.

    Used by pre-commit hook to warn/block commits.

    A session is never blocked by its OWN locks (#2757). Which session is asking
    comes from the #2741 identity boundary via caller_session.resolve_caller_session
    -- the same resolver the task brief uses, so one verdict rule, not two. A
    caller that cannot be resolved keeps the full conservative answer and is told
    so in caller_identity_unresolved.
    """
    from ai_team_sync.caller_session import resolve_caller_session
    from ai_team_sync.git_utils import get_staged_files
    from ai_team_sync.routers.locks import _get_active_locks
    from ai_team_sync.routers.override_requests import approved_override_for_lock
    from ai_team_sync.scope_paths import reader_covers, reader_lock, reader_query

    caller = await resolve_caller_session(db, request=request, session_id=body.session_id)

    # Get staged files
    if body.staged_files is None:
        repo_root = get_repo_root()
        staged_files = get_staged_files(repo_root)
    else:
        staged_files = body.staged_files
    caller_repo_root = body.repo_root or (get_repo_root() if body.staged_files is None else "")

    if not staged_files:
        return PreCommitCheckResponse(
            can_proceed=True, warnings=[], blocking_locks=[], advisory_locks=[],
            caller_identity_unresolved=caller.unresolved,
            caller_session_id=caller.session_id,
        )

    # Get active locks
    active_locks = await _get_active_locks(db)

    blocking_locks = []
    advisory_locks = []
    warnings = []

    # The caller's own locks are left out of the VERDICT. Coverage itself is
    # unchanged -- /api/locks/check still reports them, because what covers a
    # path does not depend on who asks (docs/lock-readers.md).
    from ai_team_sync.routers.sessions import anchor_reader

    # A linked worktree is also read as its main checkout (#3800).
    lock_forms, query_forms = anchor_reader()
    locks = [(lock, owner, lock_forms(lock.pattern, lock_repo_root, owner))
             for lock, owner, lock_repo_root in active_locks
             if not caller.owns(lock)]
    for file in staged_files:
        queries = query_forms(file, caller_repo_root)
        for lock, owner, forms in locks:
            if any(reader_covers(q, f) for q in queries for f in forms):
                if await approved_override_for_lock(db, caller.session_id or "", lock):
                    continue
                # The agent and session are the identity; the developer name is
                # shared by every agent one human runs, so it is display only.
                lock_info = {
                    "file": file,
                    "pattern": lock.pattern,
                    "developer": owner.developer,
                    "agent": owner.agent,
                    "session_id": lock.session_id,
                    "mode": lock.mode,
                }
                held_by = f"{owner.agent} (session {lock.session_id}, {owner.developer})"

                if lock.mode == "exclusive":
                    blocking_locks.append(lock_info)
                    warnings.append(
                        f"BLOCKED: {file} matches exclusive lock '{lock.pattern}' held by {held_by}"
                    )
                else:
                    advisory_locks.append(lock_info)
                    warnings.append(
                        f"WARNING: {file} matches advisory lock '{lock.pattern}' held by {held_by}"
                    )

    if caller.unresolved and (blocking_locks or advisory_locks):
        warnings.append(caller.note())

    can_proceed = len(blocking_locks) == 0

    return PreCommitCheckResponse(
        can_proceed=can_proceed,
        warnings=warnings,
        blocking_locks=blocking_locks,
        advisory_locks=advisory_locks,
        caller_identity_unresolved=caller.unresolved,
        caller_session_id=caller.session_id,
    )
