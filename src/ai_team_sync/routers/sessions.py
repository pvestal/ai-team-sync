"""Session CRUD endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value

from ai_team_sync.database import get_db
from ai_team_sync.background_tasks import replace_lifecycle_marker
from ai_team_sync import completion_events, external_reviewer
from ai_team_sync.models import AgentMessage, CommitRecord, Handoff, ScopeLock, Session
from ai_team_sync.message_lifecycle import append_delivery_event, release_unread_ticket_messages
from ai_team_sync.git_utils import uncommitted_for_scope
from ai_team_sync.notifications.dispatcher import dispatch
from ai_team_sync.schemas import (
    CommitCreate, CommitResponse, CompletionLockHandoff, LockTransfer,
    SessionCreate, SessionResponse, SessionUpdate,
)
from ai_team_sync.workers import registry
from ai_team_sync.delegation import effective_authority
from ai_team_sync.models import Delegation
from ai_team_sync.config import settings
from ai_team_sync import admission
from ai_team_sync import peer_identity
from ai_team_sync import ticket_roles
from ai_team_sync.repo_files import RepoContext
from ai_team_sync.scope_paths import (UnsafePath, canonical_claim, canonical_pattern,
                                      canonical_root)
from ai_team_sync.session_marker import is_autoregistered

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sessions", tags=["sessions"])


async def _queue_ticket_event(db: AsyncSession, session: Session, body: str) -> None:
    """Notify current same-account peers; each event addresses an exact session."""
    if session.ticket_id is None or session.creator_uid is None:
        return
    peers = (await db.execute(select(Session).where(
        Session.ticket_id == session.ticket_id,
        Session.creator_uid == session.creator_uid,
        Session.status == "active", Session.id != session.id,
    ))).scalars().all()
    for peer in peers:
        message = AgentMessage(
            sender_session_id=session.id, recipient_session_id=peer.id,
            original_recipient_session_id=peer.id, addressing_mode="session",
            sender_agent=session.agent, sender_developer=session.developer,
            recipient_agent=peer.agent, ticket_id=session.ticket_id,
            kind="event", body=body,
        )
        append_delivery_event(message, "assigned", peer.id, "ticket_event")
        db.add(message)


async def _claim_deferred_ticket_messages(
        db: AsyncSession, session: Session, *, claim_before: datetime) -> None:
    """Assign the ticket mailbox to the ticket's OWNER only (#3585).

    Contributors and reviewers never claim it. The owner takes the whole
    same-account pool: mail sent while it is live is routed to it at send time
    (ticket_roles.route_ticket_message), so anything still pooled was written
    while no owner was live. `claim_before` is kept for callers' signatures.
    """
    await ticket_roles.claim_pool(db, session)


async def _write_or_ticket_owned(db: AsyncSession, ticket_id: int | None,
                                 account_uid: int | None, *, commit: bool) -> None:
    """Flush or commit; the one-live-owner index refusing it is a 409 (#3585).

    The index can refuse at any flush, so every write that can make a session a
    live owner goes through here. The values are captured by the caller: after
    the rollback, reading them from the row would reload it outside the event
    loop. The 409 names the owner that won, as a guarded refusal does.
    """
    try:
        await (db.commit() if commit else db.flush())
    except IntegrityError as exc:
        if ("ux_sessions_live_lifecycle" in str(exc)
                or "sessions.creator_uid, sessions.lifecycle_key" in str(exc)):
            await db.rollback()
            raise HTTPException(409, detail={
                "error": "lifecycle_exists",
                "message": "this client lifecycle already has an active ATS session",
            }) from exc
        if not ticket_roles.is_owner_conflict(exc):
            raise
        await db.rollback()
        owner = await ticket_roles.live_owner(db, ticket_id, account_uid)
        raise HTTPException(409, detail=ticket_roles.owner_conflict_detail(
            ticket_id, owner)) from exc


async def bind_ticket_lineage(db: AsyncSession, session: Session,
                              ticket_id: int) -> None:
    """Late-bind handoff lineage only; never grants ``task_id`` close authority.

    Authorization belongs to the caller. This helper preserves the same ticket
    mailbox and peer-notification lifecycle as creation-time binding.
    """
    if session.ticket_id is not None and session.ticket_id != ticket_id:
        raise ValueError("session already has different ticket lineage")
    session.ticket_id = ticket_id
    await db.flush()
    await _claim_deferred_ticket_messages(
        db, session, claim_before=datetime.now(timezone.utc))
    await _queue_ticket_event(
        db, session,
        f"Session {session.id} ({session.agent}) resolved and bound to ticket "
        f"#{ticket_id}: {session.description}",
    )


def _session_liveness(s: Session) -> tuple[float | None, bool]:
    """Idle seconds since the session's most recent activity, and whether it is
    'stale' — silent past the heartbeat window (session_heartbeat_timeout_minutes,
    default 20m). Stale flags a suspected ghost in team_status WELL BEFORE the
    reaper auto-completes it (which is session_inactivity_hours, default 4h, for
    never-heartbeated clients), so its scope stops reading as a live blocker.

    Activity = newest of started_at, last_heartbeat, and its newest
    lock/decision/commit — the same signal the reaper uses
    (background_tasks.auto_complete_stale_sessions). Requires the locks/decisions/
    commits relationships to be loaded (list_sessions selectinloads them).
    """
    def _aware(dt):
        return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt

    times = [s.started_at, s.last_heartbeat]
    times += [x.created_at for x in (s.locks or [])]
    times += [x.created_at for x in (s.decisions or [])]
    times += [x.created_at for x in (s.commits or [])]
    aware = [_aware(t) for t in times if t]
    if not aware:
        return None, False
    idle = (datetime.now(timezone.utc) - max(aware)).total_seconds()
    is_stale = s.status == "active" and idle > settings.session_heartbeat_timeout_minutes * 60
    return idle, is_stale



def _uncommitted_in_scope(s: Session, cache: dict[str, list[str]] | None) -> list[str]:
    """ACTIVE session's uncommitted files that fall inside its scope.

    The active-only policy lives here rather than in the computation (#2554):
    reporting a live `git status` against a session completed hours ago would
    attribute whoever is dirty in that repo now to that session. What a
    completed session stranded is recorded at reap time instead — see
    background_tasks.auto_complete_stale_sessions — because it can only be
    known before the status flips.

    `cache` memoizes the git call per repo_root within one request — sessions
    frequently share a repo. Unanchored/legacy sessions ('' repo_root) return [].
    """
    if s.status != "active":
        return []
    scope = json.loads(s.scope) if s.scope else []
    return uncommitted_for_scope(getattr(s, "repo_root", "") or "", scope, cache)


def _parse_unresolved(raw: str) -> list[tuple[str, str]]:
    """The stored (pattern, reason) pairs of CURRENTLY UNHELD lanes.

    Tolerant by design — this is read on every session response, so garbage
    yields nothing rather than raising. Accepts the bare list-of-strings shape
    as well, so a row written before reasons were stored still reads.
    """
    raw = raw or ""
    try:
        parsed = json.loads(raw) if raw else []
    except _UNREADABLE_JSON:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[tuple[str, str]] = []
    for item in parsed:
        if isinstance(item, str):
            out.append((item, ""))
        elif isinstance(item, (list, tuple)) and item and isinstance(item[0], str):
            reason = item[1] if len(item) > 1 and isinstance(item[1], str) else ""
            out.append((item[0], reason))
    return out


def _merge_unresolved(existing: list[tuple[str, str]],
                      new: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Union, newest reason wins, original order preserved.

    ADDITIVE ON PURPOSE (#2760). `locks_not_restored` is CURRENT AUTHORITY
    STATE, not the outcome of the latest lifecycle event: once ATS knows a
    session does not hold a lane, that stays true until a LIVE lock proves
    otherwise. Replacing the field per resurrection meant an ordinary second
    cycle — reaped again holding nothing, so the reaper journals an empty list,
    so the heartbeat resolves `nothing_journalled` with no refusals — wrote []
    over a loss that was still real, and the lane silently became authority
    again. A cycle that adjudicated nothing must change nothing.
    """
    merged = dict(existing)
    merged.update(dict(new))
    order = [p for p, _ in existing] + [p for p, _ in new if p not in dict(existing)]
    seen, out = set(), []
    for pattern in order:
        if pattern not in seen:
            seen.add(pattern)
            out.append((pattern, merged[pattern]))
    return out


def _live_lock_patterns(s: Session) -> set[str]:
    """Patterns this session holds under a lock that is LIVE RIGHT NOW.

    Same liveness rule the board and every conflict check use
    (routers.locks._get_active_locks): unexpired, or exclusive and held by a
    live owner. An EXPIRED ADVISORY row must not count — it is invisible to
    GET /api/locks and blocks nobody, so treating it as proof of authority let
    a dead row clear a live loss and hand the scope fallback back to a session
    holding nothing.
    """
    return _live_patterns_of(s, s.locks or [])


def _live_patterns_of(s: Session, rows) -> set[str]:
    """_live_lock_patterns over explicitly supplied lock rows of session `s`
    (e.g. re-read inside the acquisition guard)."""
    from ai_team_sync.routers.locks import live_exclusive_owner

    def _aware(dt):
        return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt

    now = datetime.now(timezone.utc)
    held = set()
    for lk in rows:
        expires = _aware(getattr(lk, "expires_at", None))
        if (expires and expires > now) or (lk.mode == "exclusive" and live_exclusive_owner(s)):
            held.add(canonical_pattern(lk.pattern))
    return held


def _unrestored_state(s: Session) -> tuple[list[str], list[str]]:
    """(lanes, reasons) the session is known NOT to hold, parallel index for index.

    The subtraction is done on READ so that re-taking a lane stays an ordinary
    lock creation: nothing has to remember to clear a second field, and a missed
    write cannot leave the board claiming a lane is lost while its owner holds
    it. The locks table stays authoritative; this is durable negative knowledge
    that stops a historical `scope` from being mistaken for present authority.
    """
    # COMPARED CANONICALLY, because a lock and a loss are two spellings of the
    # same question. Raw string equality made a live 'src//**' fail to suppress
    # a 'src/**' loss although both canonicalise to the same coverage: the guard
    # granted (it consults live locks first) while the board went on telling the
    # owner the lane was unheld and had to be re-taken. Canonical equality is a
    # strict WIDENING of string equality — equal strings always share a
    # canonical form — so nothing that used to be suppressed stops being.
    #
    # ROOT-INDEPENDENT ON PURPOSE, and this is a correctness requirement rather
    # than a simplification. Passing the SESSION's repo_root here relativised an
    # absolute lock pattern, so a live '/repo/a.py' merged with a lost 'a.py'
    # and suppressed it — while the guard, which places patterns against the
    # FILE's root, does not relativise that lock when it runs with an empty root
    # and so grants nothing from it. The refusal vanished and `scope` alone let
    # the edit through: a REPORTING change that silently moved enforcement.
    # Canonicalising both sides against no root keeps this answer independent of
    # whichever root a reader happens to hold, so an absolute pattern and a
    # relative one never merge here.
    #
    # It deliberately does NOT reason about coverage between DIFFERENT globs:
    # 'src/*.py' and 'src/a*' stay distinct here, as they do everywhere else in
    # ATS (#2806 owns that question, and #2807 owns the broader-vs-narrower one).
    held = _live_lock_patterns(s)
    pairs = [(p, r) for p, r in _parse_unresolved(getattr(s, "locks_not_restored", ""))
             if canonical_pattern(p) not in held]
    return [p for p, _ in pairs], [r for _, r in pairs]


def _validated_scope(patterns: list[str]) -> list[str]:
    """Scope patterns put through the ORDINARY LOCK CONTRACT, or refused.

    THE ONE DOOR (#2760). A scope entry is authority-bearing twice over: it
    becomes ScopeLock rows, and hooks.pre_tool_use_lockcheck reads a scope
    pattern as a claim in its own right. So every supported write of one runs
    LockCreate's validator rather than restating its rules — which is why this
    is a shared function and not a second copy in each endpoint. Two doors that
    normalise differently is exactly what let 'src/** ' be stored verbatim by
    one and returned as the broader 'src/**' by the other.

    Raises HTTPException(400) so callers can validate BEFORE mutating anything.
    """
    from pydantic import ValidationError

    from ai_team_sync.schemas import LockCreate

    out = []
    for pattern in patterns:
        try:
            out.append(LockCreate(session_id="unassigned", pattern=pattern).pattern)
        except ValidationError as exc:
            raise HTTPException(400, detail={
                "error": "invalid_scope_pattern",
                "pattern": pattern,
                "message": (
                    f"{_first_error(exc)} Session scope creates locks and is read as a "
                    f"claim, so it must be path globs — put prose in `description`."),
            }) from exc
    return out


def _session_to_response(s: Session, uncommitted_cache: dict[str, list[str]] | None = None,
                         restoration: "RestorationOutcome | None" = None) -> SessionResponse:
    idle_seconds, is_stale = _session_liveness(s)
    last = _last_commit(s)
    return SessionResponse(
        restoration_outcome=restoration.outcome if restoration else OUTCOME_NOT_ATTEMPTED,
        restoration_reason=restoration.reason if restoration else "",
        restoration_detail=restoration.detail if restoration else "",
        locks_restored=list(restoration.restored) if restoration else [],
        # ALWAYS the durable state, never the event — on the resurrecting request
        # too. The caller that discards this body (the Stop hook, the MCP) must
        # not be the only thing that ever knew, and a later GET must not disagree
        # with the heartbeat that produced it. resurrect_session has already
        # merged this cycle's refusals in by the time any response is built, so
        # this is the same answer, minus whatever a live lock has since proven.
        locks_not_restored=_unrestored_state(s)[0],
        not_restored_reasons=_unrestored_state(s)[1],
        id=s.id,
        developer=s.developer,
        agent=s.agent,
        lifecycle_key=getattr(s, "lifecycle_key", None),
        scope=json.loads(s.scope) if s.scope else [],
        description=s.description,
        status=s.status,
        branch=s.branch,
        repo_root=getattr(s, "repo_root", "") or "",
        ticket_id=getattr(s, "ticket_id", None),
        ticket_role=getattr(s, "ticket_role", None),
        is_delegated=bool(getattr(s, "delegation_id", None)),
        started_at=s.started_at,
        completed_at=s.completed_at,
        last_heartbeat=s.last_heartbeat,
        summary=s.summary,
        lock_count=len(s.locks) if s.locks else 0,
        decision_count=(sum(1 for d in s.decisions if getattr(d, "record_kind", "") != "lifecycle")
                        if s.decisions else 0),
        commit_count=len(s.commits) if s.commits else 0,
        parent_session_id=getattr(s, "parent_session_id", None),
        last_commit=last.commit_hash if last else None,
        last_commit_at=last.created_at if last else None,
        idle_seconds=idle_seconds,
        is_stale=is_stale,
        auto_completed=bool(getattr(s, "auto_completed", False)),
        creator_uid=getattr(s, "creator_uid", None),
        uncommitted_in_scope=_uncommitted_in_scope(s, uncommitted_cache),
    )


async def _check_scope_conflicts(
    db: AsyncSession,
    new_patterns: list[str],
    current_developer: str,
    repo_root: str = "",
    exclude_session_id: str = "",
    requester_session_id: str = "",
    repo_ctx: RepoContext | None = None,
) -> list[dict]:
    """Check if new scope patterns conflict with existing active locks.

    `repo_root` anchors the check: locks held by sessions anchored to a
    DIFFERENT repo use patterns relative to that repo, so they cannot conflict
    with this session's patterns ('' on either side = legacy match-everywhere).
    `exclude_session_id` leaves out the requester's own locks: a session
    extending its own scope does not conflict with itself.

    Overlap is decided on the repository's real files when `repo_root` is a git
    checkout, else by a conservative literal-prefix test (#3581). In a governed
    repository a worktree root is the same repository as its main checkout, and
    each conflict carries `governed_repo`, which makes any overlap blocking.
    """
    from ai_team_sync.routers.locks import _get_active_locks
    from ai_team_sync.routers.override_requests import approved_override_lock_ids

    ctx = repo_ctx or RepoContext()
    # Same notion of a live lock as the board and the grant check (#2741).
    active_locks = await _get_active_locks(db)
    others = [(lock, owner, lock_repo_root) for lock, owner, lock_repo_root in active_locks
              if not (exclude_session_id and lock.session_id == exclude_session_id)]
    # One override read for every candidate, not one per live lock (#3750):
    # callers hold the database writer lock here.
    granted = await approved_override_lock_ids(
        db, requester_session_id, [lock for lock, _owner, _root in others])
    candidates = [c for c in others if c[0].id not in granted]

    # With a context warmed by warm_scope_conflicts, every overlap below is a
    # lookup; only a lock committed after the warm-up is computed here.
    def _decide():
        # Each pattern is placed by its OWN root (a worktree is its main
        # checkout; an absolute pattern is wherever it points) before comparing.
        governed = ctx.governed_root(repo_root)
        return governed, [
            (new_pattern, lock, owner)
            for new_pattern in new_patterns
            for lock, owner, lock_repo_root in candidates
            if ctx.overlap(new_pattern, repo_root, lock.pattern, lock_repo_root)]

    governed, hits = await asyncio.to_thread(_decide)
    return [{
        "new_pattern": new_pattern,
        "existing_pattern": lock.pattern,
        "existing_developer": owner.developer,
        "existing_agent": owner.agent,
        "lock_mode": lock.mode,
        "session_id": lock.session_id,
        "governed_repo": governed,
    } for new_pattern, lock, owner in hits]


async def warm_scope_conflicts(
    db: AsyncSession,
    new_patterns: list[str],
    *,
    repo_root: str = "",
    exclude_session_id: str = "",
    repo_ctx: RepoContext,
) -> None:
    """Decide, BEFORE the acquisition guard, the file overlaps that
    _check_scope_conflicts will ask under it (#3750).

    Overlap is the expensive part of a claim: every new pattern against every
    live lock, on file indexes built from every worktree of each repository
    (2026-11-15: 140 live locks, 278 anime-studio worktrees, 1.4-2.7 s). Under
    acquisition_guard that time is spent holding the SQLite writer lock, and
    every writer outside the guard -- heartbeats, file activities, delegations
    -- timed out at the driver's 5 s busy limit with `database is locked`.

    Nothing here decides anything. It reads which lanes are held now, without
    locks and without touching the request's identity map, and fills
    `repo_ctx`'s per-request overlap memo. The guarded check still re-reads the
    live locks and overrides inside the guard and makes the decision there; a
    lock committed after this read is simply computed there, as before. A
    failure of the computation only costs the speed-up (the guarded check meets
    it again for the locks still live); a failure of the read is the request's,
    as any other read before the guard."""
    if not new_patterns:
        return
    query = (select(ScopeLock.pattern, Session.repo_root).join(Session)
             .where(Session.status.in_(["active", "paused"])))
    if exclude_session_id:
        query = query.where(ScopeLock.session_id != exclude_session_id)
    with db.no_autoflush:
        held = set((await db.execute(query)).all())

    def _warm():
        repo_ctx.governed_root(repo_root)
        for new_pattern in new_patterns:
            for pattern, lock_repo_root in held:
                repo_ctx.overlap(new_pattern, repo_root, pattern, lock_repo_root)

    try:
        await asyncio.to_thread(_warm)
    except Exception:  # noqa: BLE001 -- an optimization; the guarded check decides
        logger.warning("scope-conflict warm-up failed; the check computes under the "
                       "guard instead", exc_info=True)


def stored_anchor(repo_root: object) -> object:
    """The repo_root a session is STORED with: a linked worktree's path becomes
    its project's main checkout (#3800).

    A lock is placed by its holder's stored root, and the readers are lexical
    (docs/lock-readers.md): they put the relative pattern under that exact
    string. Every guard asks about the MAIN checkout (the git hooks and the edit
    guard map a worktree to it before asking). So a session stored under a
    linked-worktree path -- a delegated child launched with `--repo <worktree>`,
    an MCP start_session given the worktree it works in -- held locks no guard
    could see, and could not hand them to a session anchored to the main
    checkout (the transfer needs identical stored anchors). Stored under the
    main checkout, both hold.

    Filesystem only, no subprocess (git_utils.shared_repo_root): only a root
    that IS a linked worktree is mapped; anything else, including '' and a path
    that does not exist, is returned unchanged."""
    if not isinstance(repo_root, str) or not repo_root.startswith("/"):
        return repo_root
    from ai_team_sync.git_utils import shared_repo_root

    # The string is inspected exactly as given (review e7c25f70): stripping
    # whitespace first inspected a different path than the one supplied, so a
    # nonexistent "<worktree> " mapped to the main checkout.
    mapped = shared_repo_root(repo_root)
    return mapped if mapped and mapped != repo_root.rstrip("/") else repo_root


def anchor_reader():
    """For one request: (query_forms, covered), how a caller and a lock are
    READ now that anchors are stored under the main checkout (#3800).

    The lexical readers are unchanged; they are handed more placements.

    * query_forms(path, caller_root): the query as given; the same relative
      path under the main checkout when the caller's root is a linked
      worktree; and, for an ABSOLUTE path inside a linked worktree, the same
      file under the main checkout (a relative lock held by a session that
      named that worktree used to cover that absolute path, and is stored
      under the main checkout now).
    * covered(queries, pattern, lock_root, owner): the as-given pairing first,
      exactly as before. Then, for a holder that is NOT identity-bound, every
      query form against the lock as stored and against the lock under its
      main checkout (a row stored under a worktree path before stored_anchor)
      and under every original root remembered by the holder. Remembered
      roots are placed lexically even if the checkout no longer exists.

    An identity-bound holder's lock uses only the as-given pairing. Its
    isolated worktree anchor is part of its authority (#2741)."""
    from ai_team_sync.git_utils import resolve_repo_roots
    from ai_team_sync.scope_paths import reader_covers, reader_lock, reader_query

    memo: dict[object, object] = {}

    def mapped(root):
        if root not in memo:
            memo[root] = stored_anchor(root)
        return memo[root]

    def query_forms(path, caller_root):
        query = reader_query(path, caller_root)
        forms = [query]
        if mapped(caller_root) != caller_root:
            forms.append(reader_query(path, mapped(caller_root)))
        if not query.raw and query.raw_path.strip().startswith("/"):
            # The lexical query has already normalized the path and kept the
            # trailing slash for directory forms such as "/." and "/..".
            absolute = query.absolute.rstrip("/") or "/"
            directory = query.absolute.endswith("/")
            try:
                # The resolver starts at the given path's parent. For a
                # directory query the directory itself might be the checkout.
                probe = os.path.join(absolute, ".git") if directory else absolute
                checkout, repository = resolve_repo_roots(probe)
            except (OSError, ValueError):
                checkout, repository = None, None
            if checkout and repository and checkout != repository \
                    and (absolute == checkout or absolute.startswith(checkout + "/")):
                translated = repository + absolute[len(checkout):]
                forms.append(reader_query(translated + ("/" if directory else ""), caller_root))
        return forms

    def covered(queries, pattern, lock_root, owner=None):
        as_stored = reader_lock(pattern, lock_root)
        if reader_covers(queries[0], as_stored):
            return True
        if owner is not None and (getattr(owner, "bound_uid", None) is not None
                                  or getattr(owner, "bound_worker", "")):
            return False
        forms = [as_stored]
        if mapped(lock_root) != lock_root:
            forms.append(reader_lock(pattern, mapped(lock_root)))
        if owner is not None:
            forms.extend(reader_lock(pattern, root) for root in owner.lock_placement_roots())
        return any(reader_covers(q, f) for q in queries for f in forms)

    return query_forms, covered


def refuse_unbacked_patterns(patterns: list[str], repo_root: str, ctx: RepoContext) -> None:
    """Refuse a NEW lock pattern that could never be honoured (#3581): 503 when
    the operator config is unreadable, 422 for an absolute pattern outside
    `repo_root`, and in a governed repository 422 for a pattern that names no
    real file or more than ATS_BROAD_CLAIM_LIMIT files (RepoContext.unbacked_reason).
    Synchronous: it runs git, so callers run it off the event loop. Existing
    locks are never re-judged.
    """
    for pattern in patterns:
        refusal = ctx.unbacked_reason(pattern, repo_root)
        if refusal is not None:
            status, error, message = refusal
            raise HTTPException(status, detail={
                "error": error, "message": message, "pattern": pattern,
                "repo_root": ctx.governed_root(repo_root) or (repo_root or "").rstrip("/")})


# Restoration outcome STATES. Every one of these used to render to a caller as
# an empty refusal string, so "this request was not a revival", "it was, and the
# reaper had banked nothing" and "it was, and it was refused" were the same
# answer (#2760).
OUTCOME_NOT_ATTEMPTED = "not_attempted"
OUTCOME_RESTORED = "restored"
OUTCOME_NOTHING_JOURNALLED = "nothing_journalled"
OUTCOME_REFUSED = "refused"
OUTCOME_CONCURRENT = "concurrent"

# Refusal reasons. STRUCTURAL and pattern-free, so a reason can go into the
# lifecycle marker without any glob ever reaching narrative text.
REFUSAL_OWNER_COMPLETED = "owner_completed"
REFUSAL_IDENTITY_BOUND = "identity_bound"
REFUSAL_UNIDENTIFIED_OWNER = "unidentified_owner"
REFUSAL_ANCHOR_MOVED = "anchor_moved"
REFUSAL_INVALID_JOURNAL = "invalid_journal"

# What an unreadable journal can raise from json.loads. RecursionError is NOT a
# ValueError (it subclasses RuntimeError): syntactically valid JSON nested ~10k
# levels deep raises it from the C scanner, and before #2814 it escaped the
# heartbeat as an HTTP 500 instead of this module's structured invalid_journal.
_UNREADABLE_JSON = (TypeError, ValueError, RecursionError)

# Why a single lane did not come back, when the journal itself was fine.
NOT_RESTORED_NEWER_HOLDER = "newer_holder"
NOT_RESTORED_EXPIRED = "expired"

# One in-process claim per session, so two heartbeats for the SAME session never
# reach the database write lock together (#2760 F2).
#
# THE COMPARE-AND-SET ALONE IS NOT ENOUGH ON THE DEPLOYED DATABASE. ATS runs
# SQLite in journal_mode=delete (whole-file locking, no WAL). The winner's
# transaction holds the write lock from its UPDATE through to COMMIT, so a second
# connection issuing the same UPDATE does not get a clean "0 rows matched" — it
# BLOCKS, then raises `database is locked` after the driver's busy timeout, which
# surfaces as HTTP 500 on the hottest endpoint in the system and stalls every
# other ATS write for the same interval. Measured: 5.03s, then OperationalError.
#
# So the loser is turned away BEFORE it opens a write: it finds the claim held
# and returns OUTCOME_CONCURRENT without touching the database. The CAS stays as
# the correctness backstop — it is what makes "at most one grant" true even for a
# caller that somehow bypasses this lock — while this is what makes contention
# CHEAP. The scope of the guarantee is one process, which is what
# deploy/ats-server.service runs; a second server process against the same file
# would fall back to the CAS and to SQLite's lock, and that is a database-mode
# question, not one this seam can answer (see #2764).
_RESTORATION_CLAIMS: dict[str, asyncio.Lock] = {}


def journal_names_locks(raw: str | None) -> bool:
    """Does this journal actually carry lock authority worth protecting?

    NOT the same question as "is the column non-empty". The reaper writes an
    envelope for EVERY session it completes, so a session that held no locks is
    journalled as `{"repo_root": "...", "locks": []}` — a perfectly non-empty
    string. Keying the PATCH refusal on truthiness therefore made every reaped
    session permanently heartbeat-only, breaking `ats session pause` and the
    pause_session / resume_session MCP tools, which answered 200 at HEAD, and
    telling the operator the session "still holds an unspent lock-restoration
    journal" when it held nothing at all.

    A journal that cannot be parsed counts as carrying authority. That is the
    same fail-closed direction restoration itself takes for malformed input: it
    refuses the whole journal rather than treating unreadable as empty, and the
    PATCH guard must not be the one place where garbage reads as "nothing here".
    """
    if not raw:
        return False
    try:
        envelope = json.loads(raw)
    except _UNREADABLE_JSON:
        return True
    if not isinstance(envelope, dict):
        return True
    entries = envelope.get("locks")
    if not isinstance(entries, list):
        return True
    return len(entries) > 0


def restoration_claim(session_id: str) -> asyncio.Lock:
    """The claim serialising restoration for one session.

    OWNED BY WHOEVER OWNS THE TRANSACTION, which is `heartbeat_session`. An
    earlier version acquired and released it inside `restore_reaped_locks`, and
    that was measured wrong: the restore had already issued its UPDATE and its
    INSERT, so the SQLite write lock was held from there until the caller's
    COMMIT — but the claim was released the moment the function returned. A
    contender arriving in that window found the claim free, issued its own
    compare-and-set, blocked on the write lock for the full driver busy timeout
    (5.01s measured) and died with `database is locked`, stalling every other
    ATS write with it. The protected region has to span the transaction, not
    the evaluation.

    Entries are never removed. Pruning them meant reading `Lock._waiters`, a
    CPython-private attribute, and popping the Lock object opened the same hole
    from the other side: a contender's `setdefault` would mint a fresh unlocked
    Lock and walk straight in. One small object per session that has reached
    restoration is the cheaper mistake.
    """
    return _RESTORATION_CLAIMS.setdefault(session_id, asyncio.Lock())

@dataclass
class RestorationOutcome:
    """What restoration did, in a form nothing has to parse out of prose."""

    outcome: str = OUTCOME_NOT_ATTEMPTED
    restored: list[str] = field(default_factory=list)
    not_restored: list[str] = field(default_factory=list)
    # PARALLEL to `not_restored`, index for index. A dict keyed by pattern
    # collapsed duplicates: a journal naming one lane twice with two different
    # outcomes produced two entries and one reason, and no caller could say
    # which reason belonged to which refusal.
    not_restored_reasons: list[str] = field(default_factory=list)
    reason: str = ""
    detail: str = ""

    @property
    def lost_the_claim(self) -> bool:
        """Another request holds the claim. THIS request restored nothing and
        must not narrate the one that did."""
        return self.outcome == OUTCOME_CONCURRENT


def _journalled_patterns(raw: str) -> list[str]:
    """The lane names a journal carries, read as tolerantly as possible.

    Used ONLY to record what a refusal leaves unheld (#2760). It must never
    raise and never guess: an unreadable journal yields [], because inventing a
    lane name would be worse than admitting we cannot name it. Nothing here
    grants anything — the grant path validates every entry through LockCreate
    separately.
    """
    try:
        envelope = json.loads(raw) if raw else {}
    except _UNREADABLE_JSON:
        return []
    if not isinstance(envelope, dict):
        return []
    entries = envelope.get("locks")
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries:
        if isinstance(entry, dict):
            pattern = entry.get("pattern")
            if isinstance(pattern, str) and pattern.strip():
                out.append(pattern)
    return out


def _refused(reason: str, detail: str, lanes: "list[str] | tuple[str, ...]" = ()) -> RestorationOutcome:
    """A refusal, carrying the lanes it leaves unheld where they are knowable.

    A REFUSAL IS NOT AN ABSENCE OF INFORMATION. The reaper already deleted these
    rows; refusing to give them back is precisely the moment ATS learns the
    session does not hold them. Reporting no lanes here is what let a refused
    resurrection read as an ordinary active session whose `scope` still named
    every lane (#2760). When the journal cannot be parsed the lanes genuinely
    are unknown, and `lanes` is empty — but the caller MERGES rather than
    replaces, so unknown never erases a loss recorded earlier.
    """
    lanes = [p for p in lanes if isinstance(p, str)]
    return RestorationOutcome(outcome=OUTCOME_REFUSED, reason=reason, detail=detail,
                              not_restored=list(lanes),
                              not_restored_reasons=[reason] * len(lanes))


async def restore_reaped_locks(
    db: AsyncSession, session: Session, *, was_auto_completed: bool,
) -> RestorationOutcome:
    """Re-take the lane the reaper took (#2760).

    RE-ACQUISITION, NOT REVIVAL. Every journalled pattern goes through the same
    overlap rule that refuses any other claim (`_check_scope_conflicts` +
    `blocking_conflict`, #2756), so a holder that arrived while this session was
    dead always wins and is never overwritten, stolen or duplicated.

    WHAT THE JOURNAL IS, EXACTLY. It is what the REAPER wrote on its way past,
    and it is never reconstructed from `session.scope`: scope is a declaration,
    a lock is a grant, and synthesising one from the other would hand a
    resurrected session authority it never had. That is a statement about this
    function's INPUT, not a guarantee about the column. `sessions.reaped_locks`
    is written by `auto_complete_stale_sessions` and by nothing else — no
    schema, no request body and no MCP tool exposes it — so the only way to put
    a pattern in it is direct database write access, and anyone holding that can
    insert a `scope_locks` row outright. There is no provenance here that they
    could not equally forge, and the deleted lock rows leave no history to audit
    against, so this code does not claim to verify one.

    ELIGIBILITY IS THE LOCK'S OWN EXPIRY, AND NOTHING ELSE. A restored lock is a
    NEW row, so it must satisfy the ordinary contract: an entry whose
    `expires_at` has already passed is not restored, whatever its mode. This
    deliberately does NOT mirror `check_expired_locks`'s live-owner exemption,
    which protects a lock whose owner never stopped being live — a reaped
    session is by the system's own verdict exactly not that. Mirroring it was
    measured re-minting an exclusive lock thirty days past its TTL, which
    `_get_active_locks` then counted live and the sweep then never collected,
    because resurrection had made the owner active a few lines earlier. Nothing
    here consults session status, so no mutation a caller already applied can
    influence the answer.

    THE ORIGINAL CLOCK COMES BACK WITH THE CLAIM. `created_at` is taken from the
    journal, never defaulted to now, because the reaper scores staleness as the
    max of started_at, last_heartbeat and the newest lock/commit/decision: a
    restored lock stamped `now` would buy the session a fresh inactivity window
    it had not earned.

    FIVE WHOLE-JOURNAL REFUSALS, each fail-closed, each granting nothing:

      1. `was_auto_completed` false — only the REAPER's guess is disprovable by
         a heartbeat. An owner who said done said done, and `update_session`
         empties the journal on its way out so there is nothing left to replay.
      2. `bound_worker` set — #2741 refuses an identity-bound resurrection
         outright. Enforced HERE as well as in the caller: an assertion written
         in the callee and enforced only by its caller is the shape that
         regressed this code in the first place.
      3. `creator_uid` NULL — `cross_account` degrades to "any identified
         account may" on rows predating caller-identity binding, so a heartbeat
         on one cannot be attributed. The underlying legacy gap is #2763.
      4. The anchor moved — a pattern means something only inside the repo it
         was authored against, and an ordinary session can be re-anchored by
         PATCH while it is dead.
      5. Any entry fails the ordinary lock contract — `LockCreate` validation, a
         real mode, a parseable expiry within `lock_ttl_hours`. Invalid input
         fails DETERMINISTICALLY and as a whole, rather than 500ing on an
         unexpected type or silently dropping what it could not read.

    CLAIMED, NOT READ. The in-process claim turns a second restorer away before
    it opens a write; the compare-and-set against the exact bytes read is the
    backstop that keeps "at most one grant" true regardless. A claim is consumed
    exactly once: a refusal after claiming leaves an EMPTY journal, never a
    half-consumed one, and a refusal BEFORE claiming leaves the journal intact
    for the legitimate attempt that may still come.

    Partial restoration remains legitimate for two reasons only — a newer holder
    took the lane, or the entry's own TTL elapsed — and each lane says which.
    """
    from pydantic import ValidationError
    from sqlalchemy import update as sa_update

    # Refusals 1-3 need no journal content. They do EMPTY the journal, because
    # an entry that may never be restored must not stay armed.
    if not was_auto_completed:
        await _disarm_journal(db, session)
        return _refused(REFUSAL_OWNER_COMPLETED,
                        "the reaper's guess is the only completion a heartbeat disproves")
    if getattr(session, "bound_worker", ""):
        await _disarm_journal(db, session)
        return _refused(REFUSAL_IDENTITY_BOUND,
                        "an identity-bound session's authority ended with it (#2741)")
    if getattr(session, "creator_uid", None) is None:
        # Defence in depth since #2763: the heartbeat's cross_account check now
        # refuses (403) every requester for such a row before restoration runs,
        # so this refusal is reached only by a caller that skips that check.
        # Name the lanes BEFORE disarming: after _disarm_journal the only record
        # that this session was stripped of them is gone (#2760).
        lanes = _journalled_patterns(session.reaped_locks or "")
        await _disarm_journal(db, session)
        return _refused(REFUSAL_UNIDENTIFIED_OWNER,
                        "session predates caller-identity binding (creator_uid unset); see #2763",
                        lanes)

    raw = session.reaped_locks or ""
    if not raw:
        return RestorationOutcome(outcome=OUTCOME_NOTHING_JOURNALLED)

    result = await db.execute(
        sa_update(Session)
        .where(Session.id == session.id, Session.reaped_locks == raw)
        .values(reaped_locks="")
        .execution_options(synchronize_session=False))
    if result.rowcount != 1:
        # Somebody else consumed this journal between our read and our write —
        # another PROCESS, since the claim excludes this one. This is the
        # backstop that keeps "at most one grant" true without that claim.
        #
        # The in-memory attribute is NOT cleared here. Clearing it before the
        # rowcount was checked left a LOSER holding a dirty ORM object, so any
        # caller that committed afterwards would flush a journal consumption it
        # had not won — the one write a losing contender must never perform.
        return RestorationOutcome(
            outcome=OUTCOME_CONCURRENT,
            detail="the journal was consumed by another restoration")
    session.reaped_locks = ""
    return await _grant_from_journal(db, session, raw)


async def _disarm_journal(db: AsyncSession, session: Session) -> None:
    """Empty the journal unconditionally. Used by the refusals that can never be
    followed by a legitimate restoration of the same entries."""
    from sqlalchemy import update as sa_update

    if not (session.reaped_locks or ""):
        return
    await db.execute(
        sa_update(Session).where(Session.id == session.id)
        .values(reaped_locks="").execution_options(synchronize_session=False))
    session.reaped_locks = ""


async def _grant_from_journal(
    db: AsyncSession, session: Session, raw: str,
) -> RestorationOutcome:
    """Validate a claimed journal whole, then grant what is still available.

    EVERY REFUSAL BELOW IS POST-CAS. `restore_reaped_locks` has already won the
    compare-and-set and emptied `sessions.reaped_locks` before calling this, so
    `raw` is the last copy of what this session held. A refusal here therefore
    ABANDONS restoration permanently, and each one records the journalled lanes
    as unresolved loss — otherwise the session comes back active, holding
    nothing, with `scope` still naming every lane and nothing to contradict it.
    That is a class invariant, not a property of any one refusal: a legacy row
    whose pattern the lock contract now rejects reaches it just as readily as a
    hand-edited journal. Where `raw` cannot be parsed the lane list is empty,
    which records nothing new and — because the caller MERGES — erases nothing.
    """
    from pydantic import ValidationError

    from ai_team_sync.schemas import LockCreate

    try:
        envelope = json.loads(raw)
    except _UNREADABLE_JSON:
        return _refused(REFUSAL_INVALID_JOURNAL, "journal is not readable JSON",
                        _journalled_patterns(raw))
    if not isinstance(envelope, dict):
        return _refused(REFUSAL_INVALID_JOURNAL, "journal envelope is not an object",
                        _journalled_patterns(raw))

    journalled_root = canonical_root(envelope.get("repo_root") or "")
    current_root = canonical_root(getattr(session, "repo_root", "") or "")
    if journalled_root != current_root:
        # The lanes are knowable here even though they are not grantable: the
        # envelope parsed, it simply describes another repo. Recording them keeps
        # the session from reading as though it still held them.
        return _refused(REFUSAL_ANCHOR_MOVED,
                        f"anchor moved since reap ({journalled_root or '<unanchored>'} -> "
                        f"{current_root or '<unanchored>'}); a pattern does not travel between repos",
                        _journalled_patterns(raw))

    entries = envelope.get("locks")
    if not isinstance(entries, list):
        return _refused(REFUSAL_INVALID_JOURNAL, "journal carries no lock list",
                        _journalled_patterns(raw))
    if not entries:
        return RestorationOutcome(outcome=OUTCOME_NOTHING_JOURNALLED)

    # VALIDATE EVERYTHING BEFORE GRANTING ANYTHING. A journal is all-or-nothing
    # on validity; only a live conflict or an elapsed expiry may reduce it.
    now = datetime.now(timezone.utc)
    ttl_ceiling = now + timedelta(hours=settings.lock_ttl_hours)
    validated: list[tuple[str, str, str, datetime, datetime | None]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return _refused(REFUSAL_INVALID_JOURNAL, "journal entry is not an object",
                            _journalled_patterns(raw))
        mode = entry.get("mode")
        if mode not in ("advisory", "exclusive"):
            return _refused(REFUSAL_INVALID_JOURNAL,
                            f"journal entry carries an unknown mode {mode!r}",
                            _journalled_patterns(raw))
        reason = entry.get("reason") or ""
        if not isinstance(reason, str):
            return _refused(REFUSAL_INVALID_JOURNAL, "journal entry reason is not text",
                            _journalled_patterns(raw))
        try:
            # The ordinary lock contract, applied exactly as POST /api/locks
            # applies it: a glob, not prose, within length.
            pattern = LockCreate(session_id=session.id, pattern=entry.get("pattern"),
                                 mode=mode, reason=reason).pattern
        except ValidationError as e:
            return _refused(REFUSAL_INVALID_JOURNAL,
                            f"journal entry fails the lock contract: {_first_error(e)}",
                            _journalled_patterns(raw))
        expires_at = _journal_time(entry.get("expires_at"))
        if expires_at is None:
            return _refused(REFUSAL_INVALID_JOURNAL,
                            "journal entry carries an unreadable expiry",
                            _journalled_patterns(raw))
        if expires_at > ttl_ceiling:
            # Only a hand-edited journal can hold one: a real lock's expiry comes
            # from the same TTL at creation. Restoration never mints time.
            return _refused(REFUSAL_INVALID_JOURNAL,
                            f"journal entry outlives lock_ttl_hours ({settings.lock_ttl_hours}h)",
                            _journalled_patterns(raw))
        created_at = _journal_time(entry.get("created_at"))
        if created_at is not None and created_at > now:
            return _refused(REFUSAL_INVALID_JOURNAL,
                            "journal entry claims to have been created in the future",
                            _journalled_patterns(raw))
        validated.append((pattern, mode, reason, expires_at, created_at))

    outcome = RestorationOutcome(outcome=OUTCOME_RESTORED)
    repo_ctx = RepoContext()
    for pattern, mode, reason, expires_at, created_at in validated:
        if expires_at <= now:
            outcome.not_restored.append(pattern)
            outcome.not_restored_reasons.append(NOT_RESTORED_EXPIRED)
            continue
        # THE SAME ANCHOR STRING create_lock PASSES, not the canonical form.
        # `_cross_repo` compares this against each holder's RAW `repo_root` with
        # nothing but an rstrip, so normalising only our side made restoration
        # the one claim path whose two halves disagreed: a session anchored
        # '/srv//B' had its newcomer's exclusive lock skipped as "another repo"
        # and was granted a lane POST /api/locks refuses with 409, leaving two
        # exclusive holders. Restoration must never grant what the ordinary door
        # would refuse for the same state. Canonicalisation stays where it
        # answers a different question — has the session moved away from the
        # repo its journal names — in the anchor gate above.
        # The ordinary door's pattern validation too (#3581): a lane that could
        # never be honoured, or is now too broad, is not re-granted.
        refusal = await asyncio.to_thread(
            repo_ctx.unbacked_reason, pattern, getattr(session, "repo_root", "") or "")
        if refusal is not None:
            outcome.not_restored.append(pattern)
            outcome.not_restored_reasons.append(refusal[1])
            continue
        conflicts = await _check_scope_conflicts(
            db, [pattern], session.developer,
            repo_root=getattr(session, "repo_root", "") or "",
            exclude_session_id=session.id, repo_ctx=repo_ctx)
        if blocking_conflict(conflicts, mode):
            outcome.not_restored.append(pattern)
            outcome.not_restored_reasons.append(NOT_RESTORED_NEWER_HOLDER)
            continue
        lock = ScopeLock(session_id=session.id, pattern=pattern, mode=mode,
                         reason=reason, expires_at=expires_at,
                         authority_bearing=False)
        if created_at is not None:
            # The ORIGINAL age, so restoring a lane cannot reset the reaper's
            # activity clock and buy the session an unearned window.
            lock.created_at = created_at
        db.add(lock)
        await db.flush()
        outcome.restored.append(pattern)
    return outcome


def _journal_time(value: object) -> datetime | None:
    """Parse a journalled ISO timestamp as UTC-aware, or None if unreadable."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


async def resurrect_session(db: AsyncSession, session: Session) -> RestorationOutcome:
    """Bring a REAPER-completed session back, with the lane it was stripped of.

    THE HEARTBEAT IS THE ONLY DOOR (#2760). Restoration used to be reachable
    from `PATCH /api/sessions/{id}` as well, and putting an authority-granting
    operation inside a multi-field mutator produced three separate defects that
    all had the same shape — the other fields are applied AFTER it. A single
    PATCH carrying `repo_root` re-anchored the session after restoration had
    conflict-checked against the old anchor, leaving it holding a lane in a
    namespace it never worked in; a single PATCH carrying `summary` overwrote
    the marker that recorded the restoration it had just performed; and a
    pause/resume pair never matched the completed->active shape at all, so it
    revived the session with no locks and left the journal armed. `update_session`
    now refuses any such transition with 409 and changes nothing.

    The caller refuses an OWNER-completed session before arriving here. This
    reads `auto_completed` BEFORE clearing it, so restoration sees the reaper's
    verdict rather than the state this function is about to write.

    The event is NOT dispatched here: a notification adapter must not run inside
    the write transaction that holds the database lock. The caller dispatches
    `session.resurrected` after the commit, with the outcome returned here. The
    authority (the lock rows) and the durable record that explains it (the
    summary marker) are written together, in one transaction, and only the
    telling of it is deferred.
    """
    # RESTORE BEFORE MUTATING. A contender that had already flipped
    # status/completed_at/auto_completed would have to COMMIT those columns, and
    # under journal_mode=delete that commit blocks on the winner's write lock and
    # raises `database is locked` — the very 500 this seam exists to avoid.
    # Measured: the loser was correctly refused the restoration and then died on
    # its own UPDATE. Restoration consults no session status by design, so
    # running it first changes none of its answers, and a contender now leaves
    # the row untouched.
    was_auto_completed = bool(getattr(session, "auto_completed", False))
    outcome = await restore_reaped_locks(db, session, was_auto_completed=was_auto_completed)
    if outcome.lost_the_claim:
        logger.info("session %s: restoration already claimed by a concurrent request",
                    session.id)
        return outcome

    # One live owner per ticket (#3585): a resurrecting owner whose ticket was
    # taken over while it was reaped comes back as a contributor.
    await ticket_roles.yield_ownership_if_taken(db, session)
    session.status = "active"
    session.completed_at = None
    session.auto_completed = False
    # WHAT IS STILL NOT HELD, written down rather than merely returned (#2760).
    # This request's caller may discard the response — the Stop hook and the MCP
    # both do — and `scope` still names the lane either way, so the only thing
    # that stops a refused lane reading as held authority is a durable record.
    # Written in the SAME transaction as the lock rows, so the board can never
    # see one without the other.
    #
    # MERGED, NOT REPLACED. This is authority STATE, not an event log: a lane
    # stays unheld until a live lock proves otherwise, and a lifecycle cycle that
    # adjudicated nothing must not erase what an earlier one established. Lanes
    # restored by THIS cycle are dropped from the carried state, because a lock
    # row now proves them held.
    # SUPPRESSION IS THE READER'S JOB, NOT A DELETION. An earlier version also
    # dropped every lane this cycle restored, which looked equivalent — the
    # read-side subtraction hides a lane while a live lock covers it — but it
    # threw the history away. Restoration deliberately does NOT mint a fresh TTL
    # (test_restoration_does_not_mint_a_fresh_ttl), so a restored lock carries
    # its ORIGINAL expiry and can die minutes later; with the pair deleted there
    # was then no negative state left, and `scope` alone granted the lane again
    # on a session holding nothing. Keeping the pair costs a row of JSON and
    # makes the loss reappear by itself the moment the proof expires.
    carried = _merge_unresolved(
        _parse_unresolved(getattr(session, "locks_not_restored", "")),
        list(zip(outcome.not_restored, outcome.not_restored_reasons)))
    session.locks_not_restored = json.dumps([[p, r] for p, r in carried])

    # The marker carries COUNTS AND AN OUTCOME ONLY. No pattern ever reaches
    # narrative text, so no glob syntax can terminate the marker early, break
    # #2445's de-duplication, or graft a fragment onto an operator's own words.
    if outcome.outcome == OUTCOME_REFUSED:
        note = f"[resurrected: locks not restored ({outcome.reason})]"
    elif outcome.outcome == OUTCOME_NOTHING_JOURNALLED:
        note = "[resurrected: no locks were journalled]"
    elif outcome.not_restored:
        note = (f"[resurrected: {len(outcome.restored)} lock(s) restored, "
                f"{len(outcome.not_restored)} not restored]")
    else:
        note = f"[resurrected: {len(outcome.restored)} lock(s) restored]"
    session.summary = replace_lifecycle_marker(session.summary, note)

    logger.warning(
        "session %s resurrected: it was auto-completed as silent but is alive "
        "(outcome: %s, restored: %d, not restored: %d)",
        session.id, outcome.outcome, len(outcome.restored), len(outcome.not_restored))
    return outcome


async def dispatch_resurrection(session: Session, outcome: RestorationOutcome) -> None:
    """Announce a resurrection AFTER its transaction committed.

    Kept out of the write transaction deliberately: `dispatch` can reach Slack
    or Telegram, and a webhook round-trip inside an open SQLite write
    transaction holds the whole-file lock for its duration.
    """
    await dispatch("session.resurrected", {
        "session_id": session.id,
        "developer": session.developer,
        "agent": session.agent,
        "outcome": outcome.outcome,
        # The patterns live HERE, where a consumer reads a list instead of
        # parsing prose.
        "locks_restored": outcome.restored,
        "locks_not_restored": outcome.not_restored,
        "not_restored_reasons": outcome.not_restored_reasons,
        "restoration_reason": outcome.reason,
        "restoration_detail": outcome.detail,
    })


def _first_error(exc) -> str:
    """The first pydantic message, flattened for a one-line refusal."""
    try:
        return str(exc.errors()[0].get("msg", exc))[:200]
    except Exception:
        return str(exc)[:200]


def blocking_conflict(conflicts: list[dict], requested_mode: str) -> dict | None:
    """The conflict that refuses a new claim, or None when the overlap is shared.

    Refused when an overlapping lock is exclusive, or when the request itself is
    exclusive and anything overlaps. Session creation and POST /api/locks apply
    this one rule (#2756). In a governed repository any overlap with another
    live session refuses, advisory included (#3581).
    """
    exclusive = [c for c in conflicts if c["lock_mode"] == "exclusive"]
    if exclusive:
        return exclusive[0]
    if requested_mode == "exclusive" and conflicts:
        return conflicts[0]
    governed = [c for c in conflicts if c.get("governed_repo")]
    if governed:
        return governed[0]
    return None


def _refuse_reanchor_with_live_locks(session: Session, body: SessionUpdate) -> None:
    """A lock pattern means a file only relative to its session's repo_root, so
    moving the root of a session holding live locks would re-point every lock
    with none of the acquisition checks (#3581). Refused (409); completing in the
    same request releases the locks, so that is allowed.

    DORMANT ROWS MOVE TOO (#2808). A ScopeLock carries no anchor of its own; it
    is read under its session's repo_root. An EXCLUSIVE row whose owner is
    paused and silent is not live (it blocks nobody, so a newer holder may take
    the lane), yet it is not gone either: one heartbeat makes it live again,
    under whatever root the session has then. Re-anchoring past such a row let
    it wake in another repo -- or, moved back, beside the newer holder -- having
    passed no conflict check in either place. Every row the session still holds
    therefore refuses the move, live or not; the sweep deletes a dead row within
    one interval, after which the move is allowed. (#2808's recorded option (a),
    re-run the conflict check against the new root, is subsumed: a session that
    may re-anchor holds no row left to check.)

    This is the pre-check on the rows as loaded, so a refusal applies no field.
    update_session repeats it on rows re-read INSIDE the acquisition guard (a
    lock committed meanwhile is seen), and start_session's lifecycle adoption,
    the other writer of an existing row's repo_root, runs the same rule there."""
    if body.repo_root is None or body.status == "completed":
        return
    detail = _reanchor_refusal(session, session.locks or [], body.repo_root)
    if detail is not None:
        raise HTTPException(409, detail=detail)


def _same_anchor(left: str | None, right: str | None) -> bool:
    return (left or "").rstrip("/") == (right or "").rstrip("/")


def _reanchor_refusal(session: Session, rows, new_root: str) -> dict | None:
    """The 409 detail refusing to move `session` (holding lock `rows`) to
    `new_root`, or None when the move re-points nothing (#3581, #2808)."""
    new_root = (new_root or "").rstrip("/")
    if _same_anchor(new_root, session.repo_root):
        return None
    held = sorted(_live_patterns_of(session, rows))
    dormant = sorted({canonical_pattern(lk.pattern) for lk in rows} - set(held))
    if not (held or dormant):
        return None
    counted = f"{len(held)} live lock(s)" + (
        f" and {len(dormant)} dormant lock row(s)" if dormant else "")
    return {
        "error": "repo_root_change_with_live_locks",
        "message": (f"session {session.id} holds {counted} anchored to "
                    f"{session.repo_root or '<unanchored>'}; release them (or complete the "
                    f"session) before re-anchoring to {new_root or '<unanchored>'}. "
                    f"No field of this request was applied."),
        "session_id": session.id,
        "locks": held,
        "dormant_locks": dormant}


def scope_conflict_detail(what: str, conflict: dict, conflicts: list[dict]) -> dict:
    """The 409 body for a refused claim; `what` names the refused object."""
    if conflict["lock_mode"] == "exclusive":
        mode_msg = f"exclusive lock '{conflict['existing_pattern']}'"
    elif conflict.get("governed_repo"):
        mode_msg = (f"advisory lock '{conflict['existing_pattern']}' (overlapping live "
                    f"ownership is refused in governed repo {conflict['governed_repo']})")
    else:
        mode_msg = f"existing lock '{conflict['existing_pattern']}' (you requested exclusive mode)"
    message = (f"Cannot create {what}: scope '{conflict['new_pattern']}' conflicts "
               f"with {mode_msg} held by {conflict['existing_developer']}")
    if conflict.get("governed_repo"):
        message += (f" in session {conflict['session_id']} ({conflict['existing_agent']}). "
                    f"Coordinate with that session or request_override")
    return {
        "error": "scope_conflict",
        "message": message,
        "conflicts": conflicts,
    }




async def _active_sessions_for_worker(db: AsyncSession, worker_name: str) -> int:
    """Active sessions governed by this worker class.

    Counted by RESOLVING each label, not by string match: 'claude-code:a1b2' and
    'claude-code:c3d4' are two sessions of one worker, and 'local:qwen3-30b' and
    'local:gpt-oss-20b' both draw on the same local budget.
    """
    rows = await db.execute(select(Session).where(Session.status == "active"))
    reg = registry()
    return sum(1 for s in rows.scalars().all()
               if reg.resolve_for_session(s)[0].name == worker_name)


def _authority_gate(body: SessionCreate, active_for_worker: int, worker=None,
                    binding_refusal: str | None = None) -> None:
    """Refuse a claim the worker has no authority to make. HTTPException or None.

    This is the half of coordination that cannot live in a client. The scope
    guard Claude Code runs is a PreToolUse hook; Codex has no hooks and a local
    worker has no client, so a client-side rule binds exactly one of the three.
    For unbound classes it is a guardrail, not access control — the label is
    unauthenticated. `worker` arrives already resolved against the connecting
    OS account for identity-bound classes, with `binding_refusal` saying why a
    bound class was not granted.
    """
    worker = worker or registry().resolve(body.agent)

    if body.scope and not worker.may_claim_scope:
        why = (f"{binding_refusal}, so it is treated as '{worker.name}' with edit authority 'none'"
               if binding_refusal else f"worker '{worker.name}' has edit authority 'none'")
        raise HTTPException(
            status_code=403,
            detail={
                "error": "worker_authority",
                "message": (
                    f"{why}, so it cannot claim "
                    f"scope {body.scope}. Register unscoped and attach findings to the task "
                    f"instead — reading, triaging and proposing need no claim."
                ),
                "worker": worker.as_dict(),
            },
        )

    if worker.concurrency is not None and active_for_worker >= worker.concurrency:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "worker_concurrency",
                "message": (
                    f"worker '{worker.name}' already has {active_for_worker} active "
                    f"session(s) and is capped at {worker.concurrency}"
                ),
                "limit": worker.concurrency,
                "worker": worker.as_dict(),
            },
        )


@router.post("", response_model=SessionResponse, status_code=201)
async def create_session(body: SessionCreate, request: Request, response: Response,
                         db: AsyncSession = Depends(get_db)):
    # Authority BEFORE conflicts: whether this worker may claim at all precedes
    # whether the claim collides with someone else's.
    #
    # Caller identity is established HERE and only here (#2741). An
    # identity-bound class is granted to this session only when the kernel says
    # the connection belongs to one of its accounts; anyone else naming it is
    # restricted. What was established is written to the row, so no later
    # request re-derives identity from the label.
    external = external_reviewer.external_session(body)
    if external and (not external_reviewer.reviewer_identity(body.agent, body.developer)
                     or body.scope or body.ticket_id is not None or body.task_id is not None
                     or body.delegation_id or body.adopt_session_id or body.lifecycle_key or body.repo_root):
        raise HTTPException(403, "External reviewer sessions are limited to addressed engineering notes")
    peer_uid = peer_identity.peer_uid_for_request(request)
    workers = registry()
    if external:
        worker, bound_uid, binding_refusal = workers.resolve(None), None, None
    else:
        worker, bound_uid, binding_refusal = workers.resolve_at_create(body.agent, peer_uid)
    lifecycle_candidate = None
    if body.lifecycle_key:
        lifecycle_candidate = (await db.execute(select(Session).where(
            Session.creator_uid == peer_uid,
            Session.lifecycle_key == body.lifecycle_key,
            Session.status.in_(("active", "paused")),
        ))).scalar_one_or_none()
    if not external:
        active_for_worker = (
            await _active_sessions_for_worker(db, worker.name)
            if worker.concurrency is not None else 0
        )
        if lifecycle_candidate is not None and worker.concurrency is not None:
            active_for_worker = max(0, active_for_worker - 1)
        _authority_gate(body, active_for_worker, worker, binding_refusal)

    # A bound session's claims are what a later grant is measured against, so
    # each must have exactly one meaning: an absolute root plus exact files or
    # 'dir/**' subtrees. Ambiguity is refused here, not interpreted later.
    bound = bound_uid is not None
    scope = list(body.scope)
    supplied_root = body.repo_root
    repo_root = supplied_root
    same_adoption_root = (lifecycle_candidate is not None
                          and lifecycle_candidate.id == body.adopt_session_id
                          and _same_anchor(supplied_root, lifecycle_candidate.repo_root))
    if not bound and not same_adoption_root:
        # #3800: a linked worktree is stored as its project's main checkout
        # (stored_anchor). NOT for an identity-bound session: its anchor is part
        # of what its claims mean (#2741) -- a grant to commit in its isolated
        # worktree is measured against that worktree, not the main checkout.
        repo_root = stored_anchor(supplied_root)
    if bound and scope:
        repo_root = canonical_root(body.repo_root)
        if not repo_root:
            raise HTTPException(422, detail={
                "error": "bound_claim_needs_repo_root",
                "message": "identity-bound claims are repo-relative; give an absolute repo_root"})
        try:
            scope = [canonical_claim(p) for p in body.scope]
        except UnsafePath as exc:
            raise HTTPException(422, detail={
                "error": "ambiguous_claim",
                "message": f"{exc}. Identity-bound claims name exact files or 'dir/**'."}) from exc

    # ONE AUTHORITY DOOR (#2760). `scope` is authority-bearing input twice over:
    # it becomes ScopeLock rows below, and the PreToolUse guard reads a scope
    # pattern as a claim in its own right. It therefore has to clear the SAME
    # contract POST /api/locks clears, by running LockCreate's validator rather
    # than by restating its rules here — two doors that normalise differently is
    # what let 'src/** ' be stored verbatim at creation, journalled with its
    # trailing space, and come back from restoration as the broader 'src/**'.
    #
    # Validated BEFORE the session row exists, so a refusal cannot leave a
    # session behind holding half-checked authority. `scope` is reused for both
    # writes (json.dumps below and the lock loop), so normalising it here is what
    # keeps session.scope and its locks spelling the same claim.
    if scope:
        scope = _validated_scope(scope)

    # A delegated child is narrowed by its mode on top of its worker class.
    # READ_ONLY that only decorated the record would be a note attached to a
    # worker which can still edit six files.
    delegation = None
    if body.delegation_id:
        delegation = await db.get(Delegation, body.delegation_id)
        if delegation is None:
            raise HTTPException(404, detail={"error": "no_such_delegation"})
        auth = effective_authority(worker, delegation.mode)
        if body.scope and auth.edit == "none":
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "delegation_authority",
                    "message": (
                        f"delegation {delegation.id} is {delegation.mode}, so this "
                        f"child cannot claim scope {body.scope}. Register unscoped, "
                        f"investigate, and return evidence to the parent."
                    ),
                    "mode": delegation.mode,
                    "prohibitions": json.loads(delegation.prohibitions or "[]"),
                },
            )

    if delegation is not None:
        # One child, set once, while open, by the account that owns the parent
        # (#2741). Re-pointing a delegation at another session used to strip the
        # mode's narrowing off the child it had named — reproduced as a READ_ONLY
        # child gaining task_close.
        if delegation.child_session_id or delegation.state != "open":
            raise HTTPException(409, detail={
                "error": "delegation_child_taken",
                "message": (f"delegation {delegation.id} is {delegation.state} and "
                            f"{'already has' if delegation.child_session_id else 'has no'} "
                            f"a child; a delegation's child is set once, while it is open"),
            })
        from ai_team_sync.routers.locks import cross_account
        parent = await db.get(Session, delegation.parent_session_id)
        if parent is None or parent.status not in ("active", "paused") \
                or cross_account(peer_uid, parent):
            raise HTTPException(403, detail={
                "error": "not_the_parents_account",
                "message": (f"only the account that owns delegation {delegation.id}'s live "
                            f"parent session may open its child"),
            })

    # A delegation child works its parent's ticket (#3585): it inherits the
    # parent's ticket, may not name another, and takes the role its mode fixes.
    ticket_id = body.ticket_id
    if delegation is not None and parent.ticket_id is not None:
        if ticket_id is not None and ticket_id != parent.ticket_id:
            raise HTTPException(409, detail={
                "error": "delegation_ticket_mismatch",
                "message": (f"delegation {delegation.id}'s parent works ticket "
                            f"#{parent.ticket_id}; its child cannot bind #{ticket_id}"),
                "parent_ticket_id": parent.ticket_id})
        ticket_id = parent.ticket_id

    # Check for scope conflicts BEFORE creating the session. Validation runs git
    # and reads no rows, so it precedes the acquisition guard; the conflict check
    # through the commit is one serialized step (#3581).
    locking = bool(body.auto_lock and scope)
    conflicts: list[dict] = []
    if locking:
        repo_ctx = RepoContext()
        await asyncio.to_thread(refuse_unbacked_patterns, scope, repo_root, repo_ctx)
        # The overlaps, too, outside the writer lock (#3750). No exclusion: an
        # adopted row is only known under the guard, and warming its own lanes
        # as well is harmless.
        await warm_scope_conflicts(db, scope, repo_root=repo_root, repo_ctx=repo_ctx)
    # Work admission (#3591): what the work is, decided before the claim exists.
    admitted = (await admission.admit(body.admission, ticket_id=ticket_id, repo_root=repo_root,
                                      scope=scope, objective=body.description,
                                      provided="admission" in body.model_fields_set)
                if locking else None)

    from ai_team_sync.routers.locks import acquisition_guard
    # The ticket-role decision reads who owns the ticket, so it shares the
    # acquisition guard with the insert: two sessions asking to own one ticket
    # get one owner and one 409 (#3585). The partial unique index is the backstop.
    guarded = external or locking or ticket_id is not None or body.lifecycle_key is not None
    async with (acquisition_guard(db) if guarded else contextlib.nullcontext()):
        adopted = None
        if external and await db.scalar(select(Session.id).where(
                Session.developer == body.developer, Session.status == "active").limit(1)):
            raise HTTPException(409, "This external reviewer already has a provisioned mailbox")
        if body.lifecycle_key:
            # Re-read while registration/claim insertion is serialized. The
            # partial unique index is the cross-process backstop.
            lifecycle_candidate = (await db.execute(select(Session).where(
                Session.creator_uid == peer_uid,
                Session.lifecycle_key == body.lifecycle_key,
                Session.status.in_(("active", "paused")),
            ).execution_options(populate_existing=True))).scalar_one_or_none()
            if body.adopt_session_id:
                if lifecycle_candidate is None or lifecycle_candidate.id != body.adopt_session_id:
                    raise HTTPException(409, detail={
                        "error": "lifecycle_session_mismatch",
                        "message": "the named lifecycle row is not this client's active row",
                    })
                token = request.headers.get("X-ATS-Approval-Token", "")
                expected = lifecycle_candidate.approval_token_hash or ""
                if not token or not expected or not hmac.compare_digest(
                        hashlib.sha256(token.encode()).hexdigest(), expected):
                    raise HTTPException(403, detail={
                        "error": "lifecycle_capability_required",
                        "message": "claiming a SessionStart row requires its capability",
                    })
                if lifecycle_candidate.agent != body.agent:
                    raise HTTPException(409, detail={
                        "error": "lifecycle_identity_mismatch",
                        "message": "start_session cannot change lifecycle agent identity",
                    })
                if not bound:
                    # Compare the legacy spelling against the fresh row before
                    # treating adoption as a move to the main checkout.
                    if _same_anchor(supplied_root, lifecycle_candidate.repo_root):
                        repo_root = supplied_root
                    elif same_adoption_root:
                        repo_root = stored_anchor(supplied_root)
                        if locking:
                            await asyncio.to_thread(refuse_unbacked_patterns, scope, repo_root, repo_ctx)
                if not is_autoregistered(lifecycle_candidate.description):
                    same_claim = (
                        json.loads(lifecycle_candidate.scope or "[]") == scope
                        and lifecycle_candidate.description == body.description
                        and (lifecycle_candidate.repo_root or "") == (repo_root or "")
                        and lifecycle_candidate.ticket_id == ticket_id
                        # #3841 (Codex b20a177c C1): a retry naming a different
                        # parent is a different claim, never the original row.
                        and (lifecycle_candidate.parent_session_id or None)
                        == ((body.parent_session_id or "").strip() or None)
                    )
                    if not same_claim:
                        raise HTTPException(409, detail={
                            "error": "lifecycle_already_claimed",
                            "message": "this lifecycle row was already claimed by start_session",
                        })
                    # Exact retry: the original claim already created its locks.
                    result = await db.execute(select(Session).where(
                        Session.id == lifecycle_candidate.id).options(
                            selectinload(Session.locks), selectinload(Session.decisions),
                            selectinload(Session.commits)))
                    session = result.scalar_one()
                    response.status_code = 200
                    response.headers["X-ATS-Approval-Token"] = token
                    return _session_to_response(session)
                adopted = lifecycle_candidate
                # The adopted row keeps its lock rows, and they are read under
                # the repo_root assigned below: the re-anchor rule applies here
                # too, on rows read inside this guard (#2808).
                held_rows = (await db.execute(select(ScopeLock).where(
                    ScopeLock.session_id == adopted.id))).scalars().all()
                moved = _reanchor_refusal(adopted, held_rows, repo_root or "")
                if moved is not None:
                    raise HTTPException(409, detail=moved)
            elif lifecycle_candidate is not None:
                raise HTTPException(409, detail={
                    "error": "lifecycle_exists",
                    "message": "this client lifecycle already has an active ATS session",
                    "session_id": lifecycle_candidate.id,
                })
        if locking:
            conflicts = await _check_scope_conflicts(
                db, scope, body.developer, repo_root=repo_root, repo_ctx=repo_ctx,
                exclude_session_id=adopted.id if adopted is not None else "")
            new_lock_mode = getattr(body, 'lock_mode', settings.lock_default_mode)
            conflict = blocking_conflict(conflicts, new_lock_mode)
            if conflict is not None:
                raise HTTPException(
                    status_code=409,
                    detail=scope_conflict_detail("session", conflict, conflicts),
                )
        try:
            ticket_role, ticket_owner_id = await ticket_roles.resolve_role(
                db, ticket_id=ticket_id, requested=body.ticket_role,
                delegation_mode=delegation.mode if delegation is not None else None,
                scope=scope, creator_uid=peer_uid)
        except ticket_roles.RoleRefused as exc:
            raise HTTPException(exc.status, detail=exc.detail) from exc

        parent_id = await _resolve_parent(db, request, body, delegation,
                                          self_id=adopted.id if adopted is not None else None)

        import secrets
        approval_token = (request.headers.get("X-ATS-Approval-Token", "")
                          if adopted is not None else secrets.token_urlsafe(32))
        if external:
            approval_token = external_reviewer.TOKEN_PREFIX + approval_token
        if adopted is None:
            session = Session(
                developer=body.developer,
                agent=body.agent,
                scope=json.dumps(scope),
                description=body.description,
                branch=body.branch,
                repo_root=repo_root,
                creator_uid=peer_uid,
                approval_token_hash=hashlib.sha256(approval_token.encode()).hexdigest(),
                lifecycle_key=body.lifecycle_key,
                bound_worker=worker.name if bound else "",
                bound_uid=bound_uid,
                task_id=body.task_id,
                ticket_id=ticket_id,
                ticket_role=ticket_role,
                delegation_id=delegation.id if delegation is not None else None,
                parent_session_id=parent_id,
            )
            db.add(session)
        else:
            # Preserve id, capability, timestamps, heartbeat and inbox ownership.
            session = adopted
            session.scope = json.dumps(scope)
            session.description = body.description
            session.branch = body.branch
            if bound or not _same_anchor(repo_root, session.repo_root):
                session.remembered_roots = None
            session.repo_root = repo_root
            session.bound_worker = worker.name if bound else ""
            session.bound_uid = bound_uid
            session.task_id = body.task_id
            session.ticket_id = ticket_id
            session.ticket_role = ticket_role
            session.delegation_id = delegation.id if delegation is not None else None
            session.parent_session_id = parent_id
        if not bound and repo_root != supplied_root:
            session.remember_lock_placement_roots(supplied_root)
        # Ensure session.id is populated; the owner index can refuse here.
        await _write_or_ticket_owned(db, ticket_id, peer_uid, commit=False)
        # An owner claims the ticket's pooled mail atomically with its creation
        # (#3585). The ticket is coordination metadata; this grants no task authority.
        await _claim_deferred_ticket_messages(db, session, claim_before=session.started_at)
        if delegation is not None:
            delegation.child_session_id = session.id

        # Auto-create scope locks from scope patterns. Only a bound session's
        # creation-time claims bear authority; see ScopeLock.authority_bearing.
        if locking:
            lock_mode = getattr(body, 'lock_mode', settings.lock_default_mode)
            for pattern in scope:
                lock = ScopeLock(session_id=session.id, pattern=pattern, mode=lock_mode,
                                 authority_bearing=bound)
                db.add(lock)

        await _queue_ticket_event(
            db, session,
            f"Session {session.id} ({session.agent}) started on ticket #{session.ticket_id}: "
            f"{session.description}",
        )

        if admitted is not None:
            await admission.record(db, session, admitted, scope)

        # Backstop for a second writer the in-process guard cannot see.
        await _write_or_ticket_owned(db, ticket_id, peer_uid, commit=True)

    # Advisory conflicts: warn via notification but allow
    for conflict in conflicts:
        await dispatch("lock.conflict", {
            "new_pattern": conflict["new_pattern"],
            "existing_pattern": conflict["existing_pattern"],
            "new_developer": body.developer,
            "existing_developer": conflict["existing_developer"],
            "existing_agent": conflict["existing_agent"],
        })

    # Reload with relationships
    result = await db.execute(
        select(Session)
        .where(Session.id == session.id)
        .options(selectinload(Session.locks), selectinload(Session.decisions), selectinload(Session.commits))
    )
    session = result.scalar_one()

    await dispatch("session.started", {
        "developer": session.developer,
        "agent": session.agent,
        "scope": body.scope,
        "description": session.description,
        "branch": session.branch,
        "session_id": session.id,
    })

    response.headers["X-ATS-Approval-Token"] = approval_token
    if adopted is not None:
        response.status_code = 200
    created = _session_to_response(session)
    created.ticket_owner_session_id = (session.id if ticket_role == ticket_roles.OWNER
                                       else ticket_owner_id)
    created.admission = admitted.as_dict() if admitted is not None else None
    return created


@router.get("", response_model=list[SessionResponse])
async def list_sessions(
    status: str | None = None,
    developer: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    query = select(Session).options(
        selectinload(Session.locks),
        selectinload(Session.decisions),
        selectinload(Session.commits),
    )
    if status:
        query = query.where(Session.status == status)
    if developer:
        query = query.where(Session.developer == developer)
    query = query.order_by(Session.started_at.desc())

    result = await db.execute(query)
    uncommitted_cache: dict[str, list[str]] = {}
    return [_session_to_response(s, uncommitted_cache) for s in result.scalars().all()]


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session(session_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Session)
        .where(Session.id == session_id)
        .options(selectinload(Session.locks), selectinload(Session.decisions), selectinload(Session.commits))
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, "Session not found")
    return _session_to_response(session)


def _refuse_foreign_change(request: Request, session: Session, body: SessionUpdate) -> None:
    """A session is changed by the OS account that created it, whatever its
    status (#2741) — including reviving or annotating one the reaper completed.

    Completing someone's session releases their locks, including exclusive ones
    a mutation grant checks for conflicts, so this is not cosmetic: without it a
    bound worker could clear another session's exclusive claim and then be
    granted the files it protected. Another account's silent session is left to
    the in-process reaper. A session whose creator was never identified (legacy
    rows, or a requester the kernel could not name) can be changed by NO account
    (#2763, cross_account): nobody can prove they created it.

    An identity-bound session is stricter: its authority ends with it (no
    reopening), its anchor is part of what its claims mean (not movable), and
    anything that raises what it may do comes from its bound account only.
    """
    from ai_team_sync.routers.locks import cross_account

    peer = peer_identity.peer_uid_for_request(request)
    if cross_account(peer, session, any_status=True):
        raise HTTPException(403, detail={
            "error": "session_not_yours",
            "message": (f"session {session.id} ({session.agent}) belongs to another OS account; "
                        f"it cannot be completed, revived or changed from here. Another "
                        f"account's silent session is left to the reaper."),
            "session_id": session.id})
    if not getattr(session, "bound_worker", ""):
        return
    if session.status == "completed" and body.status not in (None, "completed"):
        released = _operator_release_record(session)
        raise HTTPException(409, detail={
            "error": "bound_session_terminal",
            "message": (_terminal_message(session, "it is terminal") if released
                        else "an identity-bound session's authority ended with it; "
                             "start a new session")})
    if body.repo_root is not None and canonical_root(body.repo_root) != (session.repo_root or ""):
        raise HTTPException(409, detail={
            "error": "bound_session_anchor_fixed",
            "message": "an identity-bound session's repo_root is fixed at creation"})
    raises = ((body.status == "active" and session.status != "active")
              or body.scope is not None or body.description is not None)
    if raises and peer != session.bound_uid:
        raise HTTPException(403, detail={
            "error": "session_not_yours",
            "message": f"only the account bound to session {session.id} may change it"})


def _last_commit(s: Session):
    """The newest commit_records row for this session, or None (#3841)."""
    commits = s.commits or []
    return max(commits, key=lambda c: (c.created_at, c.id)) if commits else None


async def _resolve_parent(db: AsyncSession, request: Request, body: SessionCreate,
                          delegation, self_id: str | None = None) -> str | None:
    """Who the new session works under (#3841), proven -- never just claimed.

    Recorded ONLY when the caller presents the parent's own capability in
    X-ATS-Parent-Approval-Token and the parent is an open, non-external session.
    A delegated child is not linked from its delegation record alone: creating
    a delegation proves the OS account, not the parent session (Codex b20a177c
    S1); that lineage stays in the delegation record. The link grants nothing.
    """
    named = (body.parent_session_id or "").strip() or None
    if named is None:
        return None
    if delegation is not None and named != delegation.parent_session_id:
        raise HTTPException(422, "parent_session_id must match the delegation's parent")
    if self_id is not None and named == self_id:
        raise HTTPException(422, "A session cannot be its own parent")
    parent = await db.get(Session, named)
    if parent is None or parent.status not in ("active", "paused"):
        raise HTTPException(409, "Parent session is not open")
    if external_reviewer.reviewer_identity(parent.agent, parent.developer):
        # A messaging-only external reviewer capability proves nothing else (S3).
        raise HTTPException(403, "An external reviewer session cannot be a parent")
    token = request.headers.get("X-ATS-Parent-Approval-Token", "")
    expected = parent.approval_token_hash or ""
    if not token or not expected or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), expected):
        raise HTTPException(403, "The parent session's capability is required to register under it")
    return parent.id


def _operator_release_record(session: Session) -> dict | None:
    try:
        record = json.loads(getattr(session, "released_as_abandoned", "") or "{}")
    except ValueError:
        return None
    return record if isinstance(record, dict) and record.get("kind") == "operator" else None


def _terminal_message(session: Session, what: str) -> str:
    """Why a completed, non-reaped session cannot come back."""
    record = _operator_release_record(session) or {}
    if record:
        return (f"Session was released as abandoned by operator ruling "
                f"{record.get('decision_id')}; {what}. Its authority ended with the release: "
                "start a new session.")
    if what == "heartbeat refused":
        return ("Session was completed by its owner; heartbeat refused. "
                "Start a new session rather than reopening finished work.")
    return "Owner-completed session is terminal; start a new session"


def _require_session_capability(request: Request, session: Session) -> None:
    """A status transition belongs to this exact session, not another same-UID actor."""
    token = request.headers.get("X-ATS-Approval-Token", "")
    expected = session.approval_token_hash or ""
    if not token or not expected or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), expected):
        raise HTTPException(403, "Session capability is required for lifecycle mutation")


async def _handoff_completed_child_locks(
        db: AsyncSession, child: Session, request: Request) -> CompletionLockHandoff | None:
    """Attempt the delegation's lock transfer within the owner completion transaction."""
    from ai_team_sync.routers.locks import _move_locks

    if not child.delegation_id:
        return None
    parent_id = None
    try:
        # A refusal or a failed write must leave no partial transfer behind.
        # The acquisition guard held by update_session still protects completion.
        async with db.begin_nested():
            delegation = await db.get(Delegation, child.delegation_id)
            if delegation is None:
                return CompletionLockHandoff(reason="delegation_not_found")
            parent_id = delegation.parent_session_id
            if delegation.mode != "IMPLEMENT":
                return CompletionLockHandoff(parent_session_id=parent_id,
                                             reason="not_implement_delegation")
            result = await _move_locks(db, LockTransfer(
                from_session_id=child.id, to_session_id=parent_id,
                reason="delegated IMPLEMENT completed; handed to its parent",
            ), request)
            await db.flush()
    except HTTPException as exc:
        await db.refresh(child)
        reason = exc.detail.get("error", "transfer_refused") if isinstance(exc.detail, dict) \
            else "transfer_refused"
        return CompletionLockHandoff(parent_session_id=parent_id, reason=reason)
    except Exception:
        logger.exception("Delegated lock handoff failed during owner completion")
        await db.refresh(child)
        return CompletionLockHandoff(parent_session_id=parent_id, reason="handoff_failed")
    count = len(result.transferred) + len(result.merged)
    return CompletionLockHandoff(parent_session_id=parent_id, count=count,
                                 reason="" if count else "no_transferable_locks")


@router.patch("/{session_id}", response_model=SessionResponse)
async def update_session(session_id: str, body: SessionUpdate, request: Request,
                         db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Session)
        .where(Session.id == session_id)
        .options(selectinload(Session.locks), selectinload(Session.decisions), selectinload(Session.commits))
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, "Session not found")
    supplied_root = body.repo_root
    loaded_root = session.repo_root
    unbound_root_update = (supplied_root is not None
                           and session.bound_uid is None and not session.bound_worker)
    if unbound_root_update and not _same_anchor(supplied_root, loaded_root):
        body.repo_root = stored_anchor(supplied_root)
    _refuse_foreign_change(request, session, body)
    if body.status is not None or body.handoff is not None:
        _require_session_capability(request, session)

    # Explicit completion transfers unread ticket authority to the mailbox.
    # Reopening that same session would let it act beside a later claimant.
    # Reaper completion remains different: auto_completed is reversible by a
    # late heartbeat, and its unread mail was never released.
    if (session.status == "completed" and not session.auto_completed
            and body.status in ("active", "paused")):
        raise HTTPException(409, _terminal_message(session, "it is terminal"))

    # ONE DOOR (#2760). A session the reaper stripped carries an armed journal,
    # and the only path that may spend it is the heartbeat — the one signal that
    # actually proves the process alive. Refused HERE, before a single field is
    # applied, so the refusal is atomic: status, repo_root, summary, scope and
    # description are all left exactly as they were, and the journal stays armed
    # for the heartbeat that may still come.
    #
    # It is not enough to match completed->active. `paused` is a running state
    # reachable from `completed` by the same PATCH, and pause/resume are live
    # surfaces (cli.py `ats session pause`, mcp/server.py pause_session /
    # resume_session): reap -> PATCH paused -> PATCH active revived the session
    # with zero locks and left the journal armed for nobody, which is the exact
    # board state this ticket exists to kill.
    if (body.status is not None and body.status != session.status
            and body.status in ("active", "paused")
            and journal_names_locks(getattr(session, "reaped_locks", ""))):
        raise HTTPException(409, detail={
            "error": "restoration_requires_heartbeat",
            "message": (
                f"session {session.id} was completed by the reaper and still holds an "
                f"unspent lock-restoration journal; revive it with "
                f"POST /api/sessions/{session.id}/heartbeat, which is the only path that "
                f"restores its locks. No field of this request was applied."),
            "session_id": session.id,
            "requested_status": body.status})

    if body.status == "completed":
        # Ownership cannot be dropped while a child is still out. Completing
        # here would strand the child and leave the task owned by nobody —
        # the failure the delegation-is-not-handoff rule exists to prevent.
        from ai_team_sync.routers.delegations import open_delegations_for
        outstanding = await open_delegations_for(db, session.id)
        if outstanding:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "open_delegations",
                    "message": (
                        f"{len(outstanding)} child delegation(s) still open or awaiting "
                        f"reconciliation; close or reject them before releasing this "
                        f"session — you still own the task."
                    ),
                    "delegations": [d.id for d in outstanding],
                },
            )

    if body.handoff is not None:
        if body.status != "completed" or session.ticket_id is None:
            raise HTTPException(422, "Handoff requires completing a ticket-linked session")
        if session.status == "completed" and not session.auto_completed:
            raise HTTPException(409, "Session already completed; handoff is immutable")
        existing_handoff = (await db.execute(select(Handoff.id).where(
            Handoff.source_session_id == session.id))).scalar_one_or_none()
        if existing_handoff:
            raise HTTPException(409, "This session already recorded a handoff")

    # THE SAME DOOR AS CREATION (#2760). PATCH is the other supported writer of
    # an authority-bearing scope, and MCP extend_scope reaches it: extend_scope
    # takes its new locks through POST /api/locks (validated) and then writes the
    # MERGED scope back through here, so an unvalidated PATCH could persist a
    # spelling its own lock does not have. Validated up here, above every
    # mutation, so an invalid pattern leaves status, summary, scope, repo_root
    # and the lock rows exactly as they were.
    validated_scope = _validated_scope(list(body.scope)) if body.scope is not None else None
    _refuse_reanchor_with_live_locks(session, body)

    # Completing a ticket session is one serialized step with ticket-mail
    # delivery (#3585): the same acquisition guard is taken by ticket-mode
    # sends and by the owner's inbox claim, so a message can never be routed to
    # or claimed by this session after its unread mail was released.
    #
    # Every completion takes the guard, ticket-linked or not (#3537): it is also
    # what makes completion idempotent. The row loaded above may be stale, so the
    # guard re-reads it, and a session the OWNER already completed -- a PATCH
    # retry, a POST /complete retry, or the loser of two simultaneous requests --
    # changes nothing: no new completed_at (which is the event identity), no
    # second outbox event, ticket notice or completion dispatch. A reaped session
    # (auto_completed) is not owner-completed: the owner completing it is a new
    # account of the session and records its own event.
    from ai_team_sync.routers.locks import acquisition_guard
    # Every status change is serialized with the reaper's retirement (#2811),
    # not only completion: the checks above ran on the row as loaded.
    # Root updates share the guard with acquisition and transfer. Recheck any
    # move against fresh locks (#2808), and keep remembered roots added by a
    # concurrent transfer even if this PATCH keeps the same stored root.
    serialize = body.status is not None or body.repo_root is not None
    loaded_status = session.status
    already_completed = False
    lock_handoff = None
    async with (acquisition_guard(db) if serialize else contextlib.nullcontext()):
        # Under the guard the release query below reads after every send or
        # claim that committed while this request waited (SQLite: BEGIN
        # IMMEDIATE before the first read; PostgreSQL: per-statement snapshot).
        if body.status == "completed":
            current = (await db.execute(
                select(Session.status, Session.auto_completed)
                .where(Session.id == session.id))).one()
            already_completed = current.status == "completed" and not current.auto_completed
            if already_completed and body.handoff is not None:
                raise HTTPException(409, "Session already completed; handoff is immutable")
        if serialize:
            # The whole row (#2811): the reaper may have completed it since it
            # was loaded above. Writing auto_completed=False over the stale
            # loaded False is no change to the ORM, so the flush would leave the
            # reaper's True on an owner-completed row, and the stale lock list
            # would name rows the reaper already deleted.
            await db.refresh(session)
            if unbound_root_update and not _same_anchor(session.repo_root, loaded_root):
                body.repo_root = (supplied_root if _same_anchor(supplied_root, session.repo_root)
                                  else stored_anchor(supplied_root))
            if (body.repo_root is not None and body.status != "completed"
                    and not _same_anchor(body.repo_root, session.repo_root)):
                fresh = (await db.execute(select(ScopeLock).where(
                    ScopeLock.session_id == session.id))).scalars().all()
                moved = _reanchor_refusal(session, fresh, body.repo_root)
                if moved is not None:
                    raise HTTPException(409, detail=moved)
            if body.status is not None and body.status != "completed" \
                    and session.status != loaded_status:
                # Pause/resume decided on a status that no longer holds (e.g.
                # the reaper retired it meanwhile). Applying it would revive a
                # reaped row past the refusals above; a retry meets them with
                # the current row.
                raise HTTPException(409, detail={
                    "error": "session_status_changed",
                    "message": (f"session {session.id} is now {session.status} (was "
                                f"{loaded_status} when this request read it); nothing "
                                f"was applied. Retry against the current state."),
                    "session_id": session.id, "status": session.status})
        if validated_scope is not None:
            session.scope = json.dumps(validated_scope)
        if body.status is not None and not already_completed:
            if body.status == "paused" and session.status != "paused":
                # #3844: pausing is the holder acting -- including a reaped session
                # reopened straight into paused. The time counts as activity for the
                # paused-abandonment rule (Codex probe bc2b549a A4/A5).
                session.paused_at = datetime.now(timezone.utc)
            if body.status == "completed":
                lock_handoff = await _handoff_completed_child_locks(db, session, request)
                # The OWNER is speaking, so the reaper's guess stops being the live
                # account of this session — and its journal stops being replayable
                # (#2760). Before this, `auto_completed` was only ever cleared inside
                # the resurrect branch, so an owner completing a session the reaper
                # had already latched left the flag set: the heartbeat's
                # operator-completed refusal never fired, and a stray ping re-minted
                # an EXCLUSIVE lock from a journal written a whole work cycle
                # earlier, onto a session whose own summary said the lane was
                # released.
                session.auto_completed = False
                session.reaped_locks = ""
            elif session.status == "completed":
                # A reaped session reopened by PATCH: if its ticket gained another
                # owner meanwhile, it comes back as a non-owner (#3585). An owner
                # that appears between this check and the write is a 409, not a 500.
                await ticket_roles.yield_ownership_if_taken(db, session)
                reopened_ticket, reopened_account = session.ticket_id, session.creator_uid
                session.status = body.status
                await _write_or_ticket_owned(db, reopened_ticket, reopened_account,
                                             commit=False)
            session.status = body.status
            if body.status == "completed":
                session.completed_at = datetime.now(timezone.utc)
                await release_unread_ticket_messages(db, session.id)
                # The handoff has flushed; release only rows the child still owns.
                await db.execute(delete(ScopeLock).where(ScopeLock.session_id == session.id))
        if body.summary is not None:
            session.summary = body.summary
        if body.description is not None:
            session.description = body.description
        if body.repo_root is not None:
            # Anchor (or re-anchor) the session. Stored rstrip'd because
            # find_conflicts and the repo-anchoring comparisons are string equality
            # on this value — '/opt/anime-studio/' and '/opt/anime-studio' must not
            # read as two different repos.
            if unbound_root_update and session.bound_uid is None and not session.bound_worker:
                if not _same_anchor(body.repo_root, session.repo_root):
                    # A new anchor starts a new placement for future locks.
                    session.remembered_roots = None
                if body.repo_root != supplied_root:
                    session.remember_lock_placement_roots(supplied_root.rstrip("/"))
            session.repo_root = body.repo_root.rstrip("/")

        if body.handoff is not None:
            handoff = Handoff(
                ticket_id=session.ticket_id, source_session_id=session.id,
                verdict=body.handoff.verdict,
                blockers=json.dumps(body.handoff.blockers),
                next_steps=json.dumps(body.handoff.next_steps),
                artifacts=json.dumps(body.handoff.artifacts),
            )
            db.add(handoff)
            await db.flush()
            handoff_message = AgentMessage(
                sender_session_id=session.id, recipient_session_id=None,
                original_recipient_session_id=None, addressing_mode="ticket",
                sender_agent=session.agent, sender_developer=session.developer,
                recipient_agent="", ticket_id=session.ticket_id, kind="handoff",
                handoff_id=handoff.id,
                body=(f"Ticket #{session.ticket_id} handoff from {session.agent}:\n"
                      f"Verdict: {handoff.verdict}\n"
                      f"Blockers: {', '.join(body.handoff.blockers) or 'none'}\n"
                      f"Next steps: {', '.join(body.handoff.next_steps) or 'none'}\n"
                      f"Artifacts: {', '.join(body.handoff.artifacts) or 'none'}"),
            )
            db.add(handoff_message)
            # A live owner receives it now; otherwise it waits for the next owner.
            await ticket_roles.route_ticket_message(db, handoff_message, session)

        if body.status == "completed" and not already_completed:
            await _queue_ticket_event(
                db, session,
                f"Session {session.id} ({session.agent}) completed on ticket "
                f"#{session.ticket_id}. Summary: {session.summary or ''}",
            )
            # The Echo event joins this transaction (#3537): it is durable exactly
            # when the completion and its handoff are, and is delivered afterwards.
            await completion_events.record_completion(
                db, session, completion_events.OWNER_COMPLETED)

        await _write_or_ticket_owned(db, session.ticket_id, session.creator_uid, commit=True)
    if lock_handoff is not None:
        logger.info("Delegated lock handoff: child=%s parent=%s count=%d reason=%s",
                    session.id, lock_handoff.parent_session_id, lock_handoff.count,
                    lock_handoff.reason)
    if body.status == "completed" and session.ticket_id is not None:
        # After the commit: ticket mail a racing send addressed to this session
        # (or to an owner completing at the same moment) moves to the live
        # owner or back to the pool (#3585).
        if await ticket_roles.reconcile_ticket_mail(db, session.ticket_id,
                                                    session.creator_uid):
            await db.commit()
    await db.refresh(session)
    await db.refresh(session, ["locks"])

    if body.status == "completed" and not already_completed:
        # Support-staff intake, alongside the human-facing notification. Both
        # are after the commit, so neither can describe a state that did not land.
        # kick() only hurries the outbox; the background loop retries regardless.
        completion_events.kick()
        await dispatch("session.completed", {
            "developer": session.developer,
            "agent": session.agent,
            "branch": session.branch,
            "summary": session.summary or "",
            "session_id": session.id,
        })

    response = _session_to_response(session)
    response.lock_handoff = lock_handoff
    return response


@router.post("/{session_id}/complete", response_model=SessionResponse)
async def complete_session_alias(
    session_id: str, request: Request, body: SessionUpdate | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Alias for PATCH {status:'completed'} (#2517 failure 2).

    Agents guess this RESTful-looking path, got {"detail":"Not Found"}, and
    concluded ATS was down — then proceeded uncoordinated. Delegates to
    update_session so completion semantics (lock release, completed_at,
    session.completed dispatch) stay single-sourced.
    """
    patch = SessionUpdate(status="completed",
                          summary=(body.summary if body else None),
                          handoff=(body.handoff if body else None))
    return await update_session(session_id, patch, request, db)


# ---------------------------------------------------------------------------
# #3844: operator-authorized release of an explicitly abandoned session.
#
# A session whose process is gone and whose capability nobody holds can never be
# completed by anyone (every status change needs its own capability), and a
# PAUSED owner is never reaped before paused_abandonment_days, so its ticket can
# never get a new owner. This route completes such a session ONLY on the
# operator's own Telegram tap: the requester files a question through Echo
# (ask_operator, question_key "release-abandoned-<session id>", options
# "Release" / "Keep"), and the server reads the recorded answer from Echo itself
# with the question's delivery token. Echo records a tap only from the
# operator's chat, so no agent can supply this authority. The release is
# terminal (a heartbeat does not reopen it), journaled on the session, announced
# to the ticket, and emitted as a completion event.
# ---------------------------------------------------------------------------

from ai_team_sync.abandoned_release import (MIN_IDLE_MINUTES, RELEASE_LABEL,
                                            TICKETLESS_RELEASE_TICKET,
                                            release_question_key, release_ruling)

_QID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DELIVERY_TOKEN_RE = re.compile(r"^[0-9a-f]{48,128}$")


class AbandonedReleaseRequest(BaseModel):
    question_id: str
    delivery_token: str
    requested_by_session_id: str


async def operator_release_ruling(question_id: str, delivery_token: str) -> dict:
    """Echo's record of the operator's answer to one release question.

    Fails CLOSED: anything but a readable 200 refuses the release."""
    import httpx
    url = f"{completion_events.echo_url()}/api/operator-questions/{question_id}/answer"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
            r = await client.get(url, headers={"X-Operator-Question-Token": delivery_token})
    except httpx.HTTPError as exc:
        raise HTTPException(503, {
            "error": "operator_ruling_unavailable",
            "message": (f"Echo could not be asked for the operator's ruling "
                        f"({type(exc).__name__}); nothing was released.")})
    if r.status_code == 403:
        raise HTTPException(403, {
            "error": "operator_ruling_not_yours",
            "message": "Echo refused this question id / delivery token pair; nothing was released."})
    try:
        data = r.json() if r.status_code == 200 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(503, {
            "error": "operator_ruling_unavailable",
            "message": f"Echo answered HTTP {r.status_code} without a ruling; nothing was released."})
    return data


def release_ruling_problem(ruling: dict, target: Session, question_id: str) -> str | None:
    """Why this ruling does NOT authorize releasing `target`, or None when it does."""
    if ruling.get("question_id") != question_id:
        return "Echo returned a different question"
    if ruling.get("answered") is not True:
        return f"the operator has not answered question {question_id} yet"
    if ruling.get("question_key") != release_question_key(target.id):
        return (f"question {question_id} is not the release question for session {target.id} "
                f"(its key must be {release_question_key(target.id)})")
    if target.id not in str(ruling.get("question") or ""):
        return f"the question the operator answered does not name session {target.id}"
    expected_ticket = (target.ticket_id if target.ticket_id is not None
                       else TICKETLESS_RELEASE_TICKET)
    if ruling.get("tower_task_id") != expected_ticket:
        where = ("the ticket this session works" if target.ticket_id is not None
                 else "the abandoned-session release ticket (the session has none)")
        return (f"the ruling was recorded on ticket #{ruling.get('tower_task_id')}, not on "
                f"#{expected_ticket}, {where}")
    if ruling.get("answer") != RELEASE_LABEL:
        return f"the operator answered {ruling.get('answer')!r}, not {RELEASE_LABEL!r}"
    if ruling.get("ruling") != release_ruling(target.id):
        # The label alone is not the meaning he read (Codex probe bc2b549a A1).
        return ("the option he tapped did not carry the release meaning for this session "
                f"({str(ruling.get('ruling') or '')[:120]!r})")
    if not ruling.get("decision_id"):
        return "the ruling carries no decision id"
    return None


def _idle_seconds(s: Session) -> float | None:
    """Idle time from the reaper's activity signal (started_at, heartbeat, newest
    lock/commit/decision), leaving out the server's own work-admission record."""
    def _aware(dt):
        return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt
    # The pause is the holder acting, as the reaper counts it (Codex 459fc9f4 B2).
    times = [s.started_at, s.last_heartbeat, getattr(s, "paused_at", None)]
    times += [x.created_at for x in (s.locks or [])]
    times += [x.created_at for x in (s.decisions or [])
              if getattr(x, "record_kind", "") != admission.ADMISSION_RECORD_KIND]
    times += [x.created_at for x in (s.commits or [])]
    aware = [_aware(t) for t in times if t]
    if not aware:
        return None
    return (datetime.now(timezone.utc) - max(aware)).total_seconds()


async def _load_with_activity(db: AsyncSession, session_id: str) -> Session | None:
    return (await db.execute(
        select(Session).where(Session.id == session_id)
        .options(selectinload(Session.locks), selectinload(Session.decisions),
                 selectinload(Session.commits))
        .execution_options(populate_existing=True))).scalar_one_or_none()


def _releasable_or_refuse(target: Session) -> float:
    if target.status not in ticket_roles.LIVE_STATUSES:
        raise HTTPException(409, {
            "error": "not_releasable",
            "message": f"session {target.id} is {target.status}; only an active or paused "
                       "session can be released as abandoned",
            "session_id": target.id, "status": target.status})
    idle = _idle_seconds(target)
    floor = max(settings.session_heartbeat_timeout_minutes, MIN_IDLE_MINUTES)
    window = floor * 60
    if idle is None or idle <= window:
        raise HTTPException(409, {
            "error": "session_live",
            "message": (f"session {target.id} showed activity "
                        f"{'just now' if idle is None else f'{int(idle // 60)} min ago'}, inside "
                        f"the {floor}-min activity window; "
                        "a live session is never released as abandoned"),
            "session_id": target.id})
    return idle


@router.post("/{session_id}/release-abandoned", response_model=SessionResponse)
async def release_abandoned_session(session_id: str, body: AbandonedReleaseRequest,
                                    request: Request, db: AsyncSession = Depends(get_db)):
    """Complete an abandoned session on the operator's recorded Telegram ruling (#3844).

    The requester is an active session proving itself with its own capability
    (X-ATS-Approval-Token); the authority is the operator's tap, read from Echo.
    Refused, with nothing changed, when: the ruling is missing, unanswered, for
    another question, session or ticket, or not "Release"; Echo cannot be asked;
    the target is completed or shows activity inside the heartbeat window."""
    if not _QID_RE.match(body.question_id) or not _DELIVERY_TOKEN_RE.match(body.delivery_token):
        raise HTTPException(422, "question_id must be a UUID and delivery_token the question's hex token")
    requester = await db.get(Session, body.requested_by_session_id)
    if requester is None:
        raise HTTPException(404, "Requesting session not found")
    _require_session_capability(request, requester)
    if requester.status != "active":
        raise HTTPException(409, f"requesting session {requester.id} is {requester.status}")
    if external_reviewer.reviewer_identity(requester.agent, requester.developer):
        raise HTTPException(403, "an external reviewer session cannot release sessions")
    if requester.id == session_id:
        raise HTTPException(422, "a session cannot release itself; complete it instead")
    target = await _load_with_activity(db, session_id)
    if target is None:
        raise HTTPException(404, "Session not found")
    _releasable_or_refuse(target)

    # The ruling is read OUTSIDE the writer lock: a slow Echo never stalls ATS.
    ruling = await operator_release_ruling(body.question_id, body.delivery_token)
    problem = release_ruling_problem(ruling, target, body.question_id)
    if problem:
        raise HTTPException(403, {"error": "no_operator_ruling",
                                  "message": f"{problem}; nothing was released.",
                                  "session_id": target.id})

    from ai_team_sync.routers.locks import acquisition_guard
    async with acquisition_guard(db):
        # Decided again under the guard: activity that committed meanwhile wins.
        target = await _load_with_activity(db, session_id)
        try:
            idle = _releasable_or_refuse(target)
            # The ruling is checked again against the row as it is now: a ticket
            # assigned since the first check changes which ruling applies
            # (Codex 459fc9f4 B1).
            problem = release_ruling_problem(ruling, target, body.question_id)
            if problem:
                raise HTTPException(403, {"error": "no_operator_ruling",
                                          "message": f"{problem}; nothing was released.",
                                          "session_id": target.id})
        except HTTPException:
            await db.commit()  # ends the transaction only
            raise
        loaded_status, judged = target.status, target.last_heartbeat
        judged_ticket, judged_pause = target.ticket_id, getattr(target, "paused_at", None)
        now = datetime.now(timezone.utc)
        flipped = await db.execute(
            update(Session)
            .where(Session.id == target.id, Session.status == loaded_status,
                   Session.last_heartbeat.is_(None) if judged is None
                   else Session.last_heartbeat == judged,
                   Session.ticket_id.is_(None) if judged_ticket is None
                   else Session.ticket_id == judged_ticket,
                   Session.paused_at.is_(None) if judged_pause is None
                   else Session.paused_at == judged_pause)
            .values(status="completed", completed_at=now, auto_completed=False)
            .execution_options(synchronize_session=False))
        if flipped.rowcount != 1:
            await db.commit()
            raise HTTPException(409, {"error": "session_status_changed",
                                      "message": f"session {target.id} changed while being "
                                                 "released; nothing was applied. Retry.",
                                      "session_id": target.id})
        set_committed_value(target, "status", "completed")
        set_committed_value(target, "completed_at", now)
        set_committed_value(target, "auto_completed", False)
        released = (await db.execute(
            select(ScopeLock).where(ScopeLock.session_id == target.id))).scalars().all()
        record = {
            "kind": "operator", "released_at": now.isoformat(),
            "question_id": body.question_id, "decision_id": ruling.get("decision_id"),
            "answered_at": ruling.get("answered_at"), "tower_task_id": ruling.get("tower_task_id"),
            "requested_by_session_id": requester.id, "requested_by_agent": requester.agent,
            "idle_seconds": int(idle), "prior_status": loaded_status,
            "ticket_id": target.ticket_id, "ticket_role": target.ticket_role,
            "locks_released": [{"pattern": l.pattern, "mode": l.mode} for l in released]}
        for lock in released:
            await db.delete(lock)
        target.reaped_locks = ""  # terminal: nothing to restore
        target.released_as_abandoned = json.dumps(record)
        target.summary = replace_lifecycle_marker(
            target.summary,
            f"[released as abandoned: operator ruling {ruling.get('decision_id')}]")
        await release_unread_ticket_messages(db, target.id)
        await _queue_ticket_event(
            db, target,
            f"Session {target.id} ({target.agent}) on ticket #{target.ticket_id} was released "
            f"as abandoned by operator ruling {ruling.get('decision_id')} (question "
            f"{body.question_id}, requested by {requester.id}). It no longer owns or holds "
            "anything on this ticket.")
        # Echo's completion consumer knows two reasons; a release is the server
        # completing a session without its holder, i.e. a reap (marker says which).
        await completion_events.record_completion(db, target, completion_events.REAPED)
        await db.commit()
    if target.ticket_id is not None:
        if await ticket_roles.reconcile_ticket_mail(db, target.ticket_id, target.creator_uid):
            await db.commit()
    logger.warning("session %s released as abandoned by operator ruling %s (requested by %s)",
                   target.id, ruling.get("decision_id"), requester.id)
    completion_events.kick()
    from ai_team_sync.events import broadcast_event
    await broadcast_event(target.id, "session.released_as_abandoned", {
        "session_id": target.id, "decision_id": ruling.get("decision_id"),
        "requested_by_session_id": requester.id, "locks_released": len(released)})
    target = await _load_with_activity(db, target.id)
    return _session_to_response(target)


@router.post("/{session_id}/heartbeat", response_model=SessionResponse)
async def heartbeat_session(session_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Liveness ping: bump last_heartbeat to now. Cheap, idempotent, called often
    by a live client (e.g. a per-turn Stop hook). Gives the reaper a fast path to
    reclaim a dead session's locks instead of waiting the full inactivity window
    (see background_tasks.auto_complete_stale_sessions + Gap 1 doc).

    The stamp is a compare-and-set on the status this request loaded (#2811).
    A completion committed between the load and the stamp -- the reaper's or
    the owner's -- makes it miss, and the request decides again from the row as
    it now is (resurrect a reaped session, refuse an owner-completed one)
    instead of stamping a corpse and answering "active"."""
    for _ in range(_HEARTBEAT_ATTEMPTS):
        response = await _heartbeat_attempt(session_id, request, db)
        if response is not None:
            return response
    raise HTTPException(409, "Session status kept changing under this heartbeat; retry.")


_HEARTBEAT_ATTEMPTS = 3


async def _heartbeat_attempt(session_id: str, request: Request,
                             db: AsyncSession) -> "SessionResponse | None":
    """One load-decide-stamp pass. None when the stamp lost its compare-and-set,
    after rolling back, so the caller can decide again from the current row."""
    result = await db.execute(
        select(Session)
        .where(Session.id == session_id)
        .options(selectinload(Session.locks), selectinload(Session.decisions), selectinload(Session.commits))
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, "Session not found")
    loaded_status = session.status

    # Only the owning account proves a session alive (#2741). A heartbeat from
    # anyone else was reproduced moving a never-heartbeating session from the 4h
    # reaper window onto the 20-minute one, so the reaper released its exclusive
    # lock and a bound worker was granted the file. Resurrection included.
    from ai_team_sync.routers.locks import cross_account
    if cross_account(peer_identity.peer_uid_for_request(request), session, any_status=True):
        raise HTTPException(403, detail={
            "error": "session_not_yours",
            "message": (f"session {session.id} belongs to another OS account; only its "
                        f"owner's heartbeat proves it alive"),
            "session_id": session.id})

    # A heartbeat for a COMPLETED session is the highest-signal event this server
    # can receive, and it used to be written to the corpse and forgotten.
    # Observed live 2026-08-10: bc62c5e9 completed 03:39:55, heartbeated 03:43:49;
    # 3436c282 heartbeated 2h19m after completion. Two different meanings:
    #
    #   auto_completed  -> the REAPER guessed, and this ping disproves it. The
    #                      process is alive, so bring the session back with its
    #                      locks rather than forcing a new id that severs
    #                      continuity with the work already claimed against it.
    #   operator-completed -> the operator said done. A late hook from a dying
    #                      process must not reopen it; refuse and do NOT stamp,
    #                      so a corpse never looks alive.
    restoration = None
    claim = None
    if session.status == "completed":
        # An identity-bound session never comes back: its grants must not
        # outlive it, whoever completed it and whoever is pinging (#2741).
        if getattr(session, "bound_worker", ""):
            raise HTTPException(409, _terminal_message(session, "heartbeat refused")
                                if _operator_release_record(session) else
                                "Identity-bound session is completed; its authority ended with it. "
                                "Start a new session.")
        if not getattr(session, "auto_completed", False):
            raise HTTPException(409, _terminal_message(session, "heartbeat refused"))
        # THE CLAIM IS TAKEN HERE, by the handler that owns the transaction, and
        # held until that transaction has definitively committed or rolled back.
        # Restoration's writes and the commit that makes them real are one
        # protected region; splitting them left the SQLite write lock held with
        # the claim free, and a contender arriving there blocked for the driver's
        # full busy timeout and died with `database is locked` (#2760).
        claim = restoration_claim(session.id)
        if claim.locked():
            # A contender. It mutates nothing, writes nothing and takes no
            # database lock, so it cannot stall the winner or anything else.
            await db.rollback()
            session = (await db.execute(
                select(Session).where(Session.id == session_id).options(
                    selectinload(Session.locks), selectinload(Session.decisions),
                    selectinload(Session.commits)))).scalar_one()
            return _session_to_response(session, restoration=RestorationOutcome(
                outcome=OUTCOME_CONCURRENT,
                detail="another request holds this session's restoration claim"))
        await claim.acquire()

    from ai_team_sync.routers.locks import acquisition_guard
    try:
        # Restoration is an acquisition: its CAS, conflict check, insert and
        # commit run inside the same guard as POST /api/locks (#3581).
        async with (acquisition_guard(db) if claim is not None else contextlib.nullcontext()):
            if claim is not None:
                # Bring it back WITH ITS LOCKS, which is what this branch has always
                # claimed to do.
                restoration = await resurrect_session(db, session)

            now = datetime.now(timezone.utc)
            if claim is None:
                # #2811: stamp only the row whose status we decided on. The
                # restoration path above needs no CAS: the row is completed, the
                # reaper never touches it, and #2760's claim serializes revivals.
                stamped = await db.execute(
                    update(Session)
                    .where(Session.id == session.id, Session.status == loaded_status)
                    .values(last_heartbeat=now)
                    .execution_options(synchronize_session=False))
                if stamped.rowcount != 1:
                    await db.rollback()
                    return None
                set_committed_value(session, "last_heartbeat", now)
            else:
                session.last_heartbeat = now
            await db.commit()
        # Reload the lock collection explicitly: a CONCURRENT restorer in another
        # PROCESS may have granted the lane, and a response whose lock_count
        # predates that commit is the same false board state, one layer up.
        await db.refresh(session, ["locks"])
    except Exception:
        await db.rollback()
        raise
    finally:
        # Released only once the transaction is resolved, either way. A claim
        # leaked here would deadlock every later heartbeat for this session.
        if claim is not None:
            claim.release()

    if restoration is not None and not restoration.lost_the_claim:
        # After the commit, never inside it: a notification adapter can reach
        # Slack or Telegram, and a webhook round-trip inside an open SQLite
        # write transaction holds the whole-file lock for its duration.
        await dispatch_resurrection(session, restoration)
    return _session_to_response(session, restoration=restoration)


_COMMIT_HASH = re.compile(r"[0-9a-f]{40}")


@router.post("/{session_id}/commits", response_model=CommitResponse, status_code=201)
async def record_commit(
    session_id: str, body: CommitCreate, request: Request, response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Record a commit against a session. Called by hooks/post_commit.py.

    The hook shipped in the initial scaffold posting here, but the route was never
    written, so every commit 404'd silently and commit_count stayed 0. The reaper
    also reads max(CommitRecord.created_at) as activity, so a session that only
    committed looked idle -- which is why this is owner-only, like heartbeat (#2741).
    """
    if body.session_id != session_id:
        raise HTTPException(422, "body session_id does not match the path")
    commit_hash = body.commit_hash.strip().lower()
    if not _COMMIT_HASH.fullmatch(commit_hash):
        raise HTTPException(422, "commit_hash must be a 40-character hex SHA-1")

    session = await db.get(Session, session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    from ai_team_sync.routers.locks import acquisition_guard, cross_account
    if cross_account(peer_identity.peer_uid_for_request(request), session, any_status=True):
        raise HTTPException(403, detail={
            "error": "session_not_yours",
            "message": f"session {session.id} belongs to another OS account",
            "session_id": session.id})
    if session.status not in ("active", "paused"):
        raise HTTPException(409, f"Session is {session.status}; commit not recorded. "
                                 "Start a new session.")

    # Serialized with the reaper's retirement (#2811): a commit record is
    # activity, so it is either written while the session is live (and keeps
    # it live) or refused because the retirement committed first.
    async with acquisition_guard(db):
        await db.refresh(session, ["status"])
        if session.status not in ("active", "paused"):
            raise HTTPException(409, f"Session is {session.status}; commit not recorded. "
                                     "Start a new session.")
        existing = await db.scalar(select(CommitRecord).where(
            CommitRecord.session_id == session_id, CommitRecord.commit_hash == commit_hash))
        if existing:
            await db.commit()  # nothing written; ends the guarded transaction
            response.status_code = 200
            return existing

        record = CommitRecord(session_id=session_id, commit_hash=commit_hash,
                              message=body.message)
        db.add(record)
        await db.commit()
    await db.refresh(record)
    return record
