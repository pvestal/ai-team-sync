"""Scope lock management endpoints."""

from __future__ import annotations

import asyncio
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync import peer_identity
from ai_team_sync.database import get_db
from ai_team_sync.models import ScopeLock, Session
from ai_team_sync.notifications.dispatcher import dispatch
from ai_team_sync.repo_files import RepoContext
from ai_team_sync.scope_paths import (canonical_pattern, covers_real, lock_file_matcher,
                                      reader_covers, reader_lock, reader_query)
from ai_team_sync.schemas import (
    LockCheckRequest,
    LockCheckResult,
    LockMatch,
    LockCreate,
    LockResponse,
    LockTransfer,
    LockTransferResult,
)

router = APIRouter(prefix="/locks", tags=["locks"])


# ── acquisition is one step: check, insert, commit (#3581) ────────────────
# One in-process lock, not one per repository: a request in one repository can
# conflict with an unanchored legacy lock or an absolute pattern held from
# another root, so a per-repository key would not be sound. Keyed by event loop
# because an asyncio.Lock is bound to the loop it first waits on.
_ACQUISITION_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = \
    weakref.WeakKeyDictionary()
_PG_ACQUISITION_KEY = 0x41545333  # 'ATS3'


async def _take_database_writer_lock(db: AsyncSession) -> None:
    """Across processes: the acquiring transaction holds the database's writer
    lock BEFORE it reads the live locks, until its commit or rollback."""
    conn = await db.connection()
    if conn.dialect.name == "postgresql":
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                           {"key": _PG_ACQUISITION_KEY})
    elif conn.dialect.name == "sqlite":
        raw = await conn.get_raw_connection()
        # Already in a write transaction means the writer lock is already held
        # (or, on a shared in-memory test connection, cannot be taken twice).
        if not raw.driver_connection.in_transaction:
            await conn.exec_driver_sql("BEGIN IMMEDIATE")


@asynccontextmanager
async def acquisition_guard(db: AsyncSession):
    """Serialize lock acquisition so concurrent overlapping requests get one 201
    and the rest 409. Commit inside the block; a refusal rolls back first."""
    loop = asyncio.get_running_loop()
    lock = _ACQUISITION_LOCKS.setdefault(loop, asyncio.Lock())
    async with lock:
        await _take_database_writer_lock(db)
        try:
            yield
        except BaseException:
            await db.rollback()
            raise


def _lock_to_response(lock: ScopeLock, developer: str | None = None,
                      agent: str | None = None,
                      repo_root: str = "") -> LockResponse:
    return LockResponse(
        id=lock.id,
        session_id=lock.session_id,
        pattern=lock.pattern,
        reason=lock.reason or "",
        mode=lock.mode,
        created_at=lock.created_at,
        expires_at=lock.expires_at,
        developer=developer,
        agent=agent,
        repo_root=repo_root,
    )


async def _get_active_locks(db: AsyncSession) -> list[tuple[ScopeLock, Session, str]]:
    """Return all live locks with their OWNING SESSION and that session's
    repo_root ('' = unanchored legacy session).

    The owner is carried, not just its developer name: a verdict reader has to
    know WHICH SESSION holds a lock to leave the caller's own out (#2757), and
    the shared human name cannot answer that.

    Live = unexpired, or EXCLUSIVE and held by a live owner (#2741): the TTL
    sweep keeps those, and a lock that still blocks a mutation grant must not be
    invisible to the board and to every other client's conflict check.
    """
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(ScopeLock, Session, Session.developer, Session.repo_root)
        .join(Session)
        .where(or_(ScopeLock.expires_at > now, ScopeLock.mode == "exclusive"))
        .where(Session.status.in_(["active", "paused"]))
    )
    return [(lock, owner, repo_root) for lock, owner, developer, repo_root in result.all()
            if _aware(lock.expires_at) > now or live_exclusive_owner(owner)]


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def live_exclusive_owner(owner: Session) -> bool:
    """Whether `owner` still holds its exclusive locks past their TTL: active,
    or paused and not silent past the heartbeat window."""
    if owner.status == "active":
        return True
    return owner.status == "paused" and not _owner_is_stale(owner)


def _cross_repo(caller_repo_root: str, lock_repo_root: str) -> bool:
    """A lock's repo-relative pattern only means something inside its own repo.
    Skip the lock when BOTH sides are anchored and to different repos; if either
    side is unanchored (''), fall back to legacy match-everywhere behavior
    (conservative — never lose protection during the transition)."""
    a = (caller_repo_root or "").rstrip("/")
    b = (lock_repo_root or "").rstrip("/")
    return bool(a) and bool(b) and a != b


def lane_key(pattern: str, repo_root: str) -> str:
    """The lane a pattern names for a session: its canonical form under the
    session's anchor, so 'src/**' and './src/**' are one lane (#2765)."""
    return canonical_pattern(pattern, repo_root or "")


async def _own_lane_rows(db: AsyncSession, session: Session,
                         pattern: str) -> tuple[list[ScopeLock], list[ScopeLock]]:
    """This session's rows for the lane `pattern` names (#2765), as
    (live, replaceable): live = unexpired, strongest first; replaceable = expired
    and not authority-bearing. An expired row never blocks a re-claim, and an
    authority-bearing row is never this door's to rewrite or remove."""
    now = datetime.now(timezone.utc)
    lane = lane_key(pattern, session.repo_root)
    rows = (await db.execute(
        select(ScopeLock).where(ScopeLock.session_id == session.id))).scalars().all()
    same = [r for r in rows if lane_key(r.pattern, session.repo_root) == lane]
    live = sorted((r for r in same if _aware(r.expires_at) > now),
                  key=lambda r: (r.mode == "exclusive", bool(r.authority_bearing),
                                 _aware(r.expires_at)),
                  reverse=True)
    replaceable = [r for r in same
                   if _aware(r.expires_at) <= now and not r.authority_bearing]
    return live, replaceable


def _lane_already_held_detail(session: Session, live: list[ScopeLock],
                              requested_mode: str) -> dict:
    """The 409 body for a re-claim of a lane the session already holds live."""
    held = live[0]
    expires = _aware(held.expires_at).isoformat()
    message = (f"Session {session.id} already holds '{held.pattern}' as {held.mode} "
               f"(lock {held.id}, expires {expires}). Nothing was changed.")
    if requested_mode != held.mode:
        message += (f" You asked for {requested_mode}; the mode was NOT changed. To change "
                    f"it, delete_lock {held.id} and claim the lane again.")
    if held.authority_bearing:
        message += (" This row is the session's creation-time authority-bearing claim: "
                    "deleting it gives up that authority, and no lock made through "
                    "POST /api/locks can restore it.")
    return {
        "error": "lane_already_held",
        "message": message,
        "lock_id": held.id,
        "pattern": held.pattern,
        "mode": held.mode,
        "expires_at": expires,
        "requested_mode": requested_mode,
        "authority_bearing": bool(held.authority_bearing),
        "held": [{"lock_id": r.id, "pattern": r.pattern, "mode": r.mode,
                  "expires_at": _aware(r.expires_at).isoformat()} for r in live],
    }


@router.post("", response_model=LockResponse, status_code=201)
async def create_lock(body: LockCreate, request: Request, db: AsyncSession = Depends(get_db)):
    # Verify session exists and is active
    result = await db.execute(select(Session).where(Session.id == body.session_id))
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(404, "Session not found")
    if session.status not in ("active", "paused"):
        raise HTTPException(400, "Session is not active")
    if cross_account(peer_identity.peer_uid_for_request(request), session):
        raise HTTPException(403, detail={
            "error": "session_not_yours",
            "message": (f"session {session.id} belongs to another OS account; "
                        f"locks are attached to a session by the account that owns it"),
            "session_id": session.id})

    # Session creation's overlap rule, applied to every lock (#2756), and its
    # governed-repository pattern validation (#3581).
    from ai_team_sync.routers.sessions import (
        _check_scope_conflicts, blocking_conflict, refuse_unbacked_patterns,
        scope_conflict_detail, warm_scope_conflicts)

    repo_ctx = RepoContext()
    await asyncio.to_thread(refuse_unbacked_patterns, [body.pattern],
                            session.repo_root or "", repo_ctx)
    # Decide the overlaps now, outside the writer lock; the guarded check below
    # re-reads the live locks and looks the answers up (#3750).
    await warm_scope_conflicts(db, [body.pattern], repo_root=session.repo_root or "",
                               exclude_session_id=session.id, repo_ctx=repo_ctx)
    # Work admission (#3591) at a session's first claim. Sessions begin
    # auto-registered and unscoped, so extend_scope is the usual first claim;
    # start_session's admission is not the only door.
    from ai_team_sync import admission
    from ai_team_sync.session_marker import is_autoregistered

    admitted = None
    if not await admission.already_admitted(db, session.id):
        objective = body.reason or ("" if is_autoregistered(session.description)
                                    else session.description or "")
        admitted = await admission.admit(
            body.admission, ticket_id=session.ticket_id, repo_root=session.repo_root or "",
            scope=[body.pattern], objective=objective,
            provided="admission" in body.model_fields_set)
    async with acquisition_guard(db):
        await db.refresh(session)
        if session.status not in ("active", "paused"):
            raise HTTPException(400, "Session is not active")
        live_twins, expired_twins = await _own_lane_rows(db, session, body.pattern)
        if live_twins:
            raise HTTPException(409, detail=_lane_already_held_detail(
                session, live_twins, body.mode))
        conflicts = await _check_scope_conflicts(
            db, [body.pattern], session.developer, repo_root=session.repo_root or "",
            exclude_session_id=session.id, requester_session_id=session.id,
            repo_ctx=repo_ctx)
        conflict = blocking_conflict(conflicts, body.mode)
        if conflict is not None:
            raise HTTPException(409, detail=scope_conflict_detail("lock", conflict, conflicts))

        # A lock made here coordinates; it never bears authority (#2741). A mutation
        # grant is measured only against a bound session's creation-time claims, so
        # a caller cannot manufacture the claim that would authorize it.
        lock = ScopeLock(
            session_id=body.session_id, pattern=body.pattern, mode=body.mode,
            reason=body.reason, authority_bearing=False,
        )
        # The new row replaces this session's expired rows for the lane (#2765),
        # in the same commit, so the lane is never held twice. Authority-bearing
        # rows are not this door's to remove; _own_lane_rows leaves them out.
        for twin in expired_twins:
            await db.delete(twin)
        db.add(lock)
        if admitted is not None:
            await admission.record(db, session, admitted, [body.pattern])
        await db.commit()
    await db.refresh(lock)
    response = _lock_to_response(lock, developer=session.developer, agent=session.agent,
                                 repo_root=session.repo_root or "")
    response.admission = admitted.as_dict() if admitted is not None else None
    return response


def _transfer_refusal(status: int, error: str, message: str, **extra) -> HTTPException:
    return HTTPException(status, detail={"error": error, "message": message, **extra})


@router.post("/transfer", response_model=LockTransferResult)
async def transfer_locks(body: LockTransfer, request: Request,
                         db: AsyncSession = Depends(get_db)):
    """Hand live locks from one session to another with no unprotected interval
    (#3913).

    Before this, the only way to move a claim was to complete the holder (or
    delete its lock) and re-take it from the other session: between the two
    calls the path was nobody's, and a third session could take it. Here the
    rows are re-pointed inside the acquisition guard, so every reader sees the
    path held by the giver or by the receiver, never by neither.

    Rules:
    * the giver authorizes with ITS capability -- a transfer gives up a claim,
      as completing does; same OS account for both sessions (#2741);
    * giver active or paused; receiver ACTIVE (a claim is handed to a live
      session, not parked on one that is not working);
    * IDENTICAL stored repository anchors: a lock is placed by its holder's
      anchor and answers callers that ask with it, so a session anchored to a
      linked-worktree path and one anchored to that project's main checkout
      cannot hand locks to each other in either direction, and nothing is
      ever carried into another repository;
    * authority-bearing rows (an identity-bound session's creation-time
      claims) are not transferable: asked for by pattern, the whole call is
      refused; with no patterns, they are left with the giver and reported;
    * neither session is identity-bound (#2741): such a holder's locks are
      read under its own anchor only, so moving one changes whom it answers;
    * all or nothing: any refusal changes no row.
    """
    from ai_team_sync.git_utils import shared_repo_root
    from ai_team_sync.routers.sessions import _require_session_capability
    from ai_team_sync.scope_paths import canonical_root

    if body.from_session_id == body.to_session_id:
        raise _transfer_refusal(422, "same_session",
                                "from_session_id and to_session_id are the same session")
    giver = await db.get(Session, body.from_session_id)
    receiver = await db.get(Session, body.to_session_id)
    if giver is None or receiver is None:
        missing = body.from_session_id if giver is None else body.to_session_id
        raise _transfer_refusal(404, "session_not_found", f"session {missing} is not known to ATS",
                                session_id=missing)
    peer = peer_identity.peer_uid_for_request(request)
    for s in (giver, receiver):
        if cross_account(peer, s, any_status=True):
            raise _transfer_refusal(
                403, "session_not_yours",
                f"session {s.id} belongs to another OS account; locks move only between "
                f"sessions of the account making the request", session_id=s.id)
    _require_session_capability(request, giver)
    for s in (giver, receiver):
        if s.bound_uid is not None or s.bound_worker:
            # Confirmation 318f3ba6: a lock is READ differently for an
            # identity-bound holder (as stored only, #2741). Moving a lock
            # across that difference changes which callers it answers, even
            # between identical stored anchors, and a bound session's claims
            # are what its mutation grants are measured against.
            raise _transfer_refusal(
                409, "identity_bound_session",
                f"session {s.id} is identity-bound ({s.bound_worker or 'bound'}); locks are "
                f"not transferred to or from an identity-bound session. Its claims are "
                f"part of its authority and are read under its own anchor. Nothing was "
                f"transferred", session_id=s.id)

    def _stored(s: Session) -> str:
        return canonical_root(s.repo_root or "")

    def _roots() -> tuple[str, str]:
        return _stored(giver), _stored(receiver)

    async with acquisition_guard(db):
        await db.refresh(giver)
        await db.refresh(receiver)
        if giver.status not in ("active", "paused"):
            raise _transfer_refusal(
                409, "giver_not_live",
                f"session {giver.id} is '{giver.status}'; its locks were already released, "
                f"so there is nothing to transfer", session_id=giver.id)
        if receiver.status != "active":
            raise _transfer_refusal(
                409, "receiver_not_active",
                f"session {receiver.id} is '{receiver.status}', not active; a claim is handed "
                f"only to a session that is working. Resume it or name another session",
                session_id=receiver.id)
        giver_root, receiver_root = _roots()
        # A lock is PLACED by its holder's stored root: every reader puts the
        # relative pattern under that exact string, and a caller is answered for
        # the root IT asks with. Moving a row between two different stored roots
        # therefore always changes who the lock answers to:
        #   * main checkout -> linked-worktree anchor: the commit guard, which
        #     asks about the main checkout, stops seeing it (review 44eef7d0);
        #   * linked-worktree anchor -> main checkout: a caller asking with the
        #     linked worktree as its root, blocked until then, is cleared
        #     (confirmation bfb28337).
        # So a transfer needs IDENTICAL stored roots. Two sessions of one
        # project anchored differently (one to a linked-worktree path, as a
        # delegated child launched with --repo <worktree> is) are refused, and
        # told which anchor each has.
        if giver_root != receiver_root:
            giver_main = shared_repo_root(giver_root) if giver_root else ""
            receiver_main = shared_repo_root(receiver_root) if receiver_root else ""
            if giver_root and receiver_root and giver_main == receiver_main:
                odd = receiver if receiver_main != receiver_root else giver
                odd_root = receiver_root if odd is receiver else giver_root
                raise _transfer_refusal(
                    409, ("receiver_anchored_to_linked_worktree" if odd is receiver
                          else "giver_anchored_to_linked_worktree"),
                    f"session {odd.id} is anchored to the linked worktree {odd_root}, the "
                    f"other session to its repository {giver_main}. A lock is placed by "
                    f"its holder's anchor and answers callers that ask with that anchor, so "
                    f"moving it between the two would stop it protecting the file from one "
                    f"side or the other. Nothing was transferred. Transfer between sessions "
                    f"that are both anchored to {giver_main} (start_session with repo_root "
                    f"{giver_main}; `ats session start` anchors there from any worktree)",
                    from_repo_root=giver_root, to_repo_root=receiver_root)
            raise _transfer_refusal(
                409, "different_repository",
                f"session {giver.id} is anchored to {giver_root or '<unanchored>'} and "
                f"session {receiver.id} to {receiver_root or '<unanchored>'}. A lock "
                f"pattern is relative to its session's repository, so it cannot be "
                f"carried into another one; transfer to a session anchored to "
                f"{giver_root or 'the same (unanchored) scope'}",
                from_repo_root=giver_root, to_repo_root=receiver_root)

        now = datetime.now(timezone.utc)
        rows = (await db.execute(
            select(ScopeLock).where(ScopeLock.session_id == giver.id))).scalars().all()
        live = [r for r in rows if _aware(r.expires_at) > now or r.mode == "exclusive"]
        wanted = [lane_key(p, giver_root) for p in body.patterns]
        if wanted:
            by_lane: dict[str, list[ScopeLock]] = {}
            for r in live:
                by_lane.setdefault(lane_key(r.pattern, giver_root), []).append(r)
            missing_lanes = [p for p, lane in zip(body.patterns, wanted) if lane not in by_lane]
            if missing_lanes:
                raise _transfer_refusal(
                    409, "pattern_not_held",
                    f"session {giver.id} holds no live lock on: {', '.join(missing_lanes)}. "
                    f"Nothing was transferred",
                    patterns=missing_lanes,
                    held=sorted({r.pattern for r in live}))
            chosen = [r for lane in dict.fromkeys(wanted) for r in by_lane[lane]]
            bearing = [r for r in chosen if r.authority_bearing]
            if bearing:
                raise _transfer_refusal(
                    409, "authority_bearing_not_transferable",
                    f"these locks are session {giver.id}'s creation-time authority-bearing "
                    f"claims and cannot be transferred: "
                    f"{', '.join(sorted({r.pattern for r in bearing}))}. Nothing was "
                    f"transferred", patterns=sorted({r.pattern for r in bearing}))
            retained_rows: list[ScopeLock] = []
        else:
            chosen = [r for r in live if not r.authority_bearing]
            retained_rows = [r for r in live if r.authority_bearing]

        theirs = (await db.execute(
            select(ScopeLock).where(ScopeLock.session_id == receiver.id))).scalars().all()
        their_live: dict[str, list[ScopeLock]] = {}
        for r in theirs:
            if _aware(r.expires_at) > now or r.mode == "exclusive":
                their_live.setdefault(lane_key(r.pattern, receiver_root), []).append(r)

        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        note = f"transferred from session {giver.id} at {stamp}"
        if body.reason.strip():
            note += f": {body.reason.strip()[:300]}"
        transferred, merged = [], []
        for row in chosen:
            lane = lane_key(row.pattern, giver_root)
            twins = their_live.get(lane, [])
            strong = next((t for t in twins if t.mode == "exclusive" or row.mode != "exclusive"),
                          None)
            if strong is not None:
                # The receiver already covers the lane at least as strongly: one
                # row per lane per session (#2765), so the giver's is dropped.
                merged.append({"pattern": row.pattern, "mode": row.mode,
                               "kept_lock_id": strong.id})
                await db.delete(row)
                continue
            if any(t.authority_bearing for t in twins):
                raise _transfer_refusal(
                    409, "receiver_holds_authority_lane",
                    f"session {receiver.id} holds '{row.pattern}' as an authority-bearing "
                    f"advisory claim, which a transferred exclusive lock may not replace. "
                    f"Nothing was transferred", pattern=row.pattern)
            for twin in twins:  # weaker, not authority-bearing: replaced by the moved row
                await db.delete(twin)
            row.session_id = receiver.id
            row.reason = f"{row.reason} [{note}]" if row.reason else f"[{note}]"
            their_live[lane] = [row]
            transferred.append({"lock_id": row.id, "pattern": row.pattern, "mode": row.mode})

        # Declared scope follows the locks, so the board shows who holds what.
        import json as _json

        moved = [t["pattern"] for t in transferred] + [m["pattern"] for m in merged]
        moved_lanes = {lane_key(p, giver_root) for p in moved}
        try:
            giver_scope = [p for p in (_json.loads(giver.scope) if giver.scope else [])
                           if lane_key(p, giver_root) not in moved_lanes]
            receiver_scope = list(_json.loads(receiver.scope) if receiver.scope else [])
        except (TypeError, ValueError):
            giver_scope, receiver_scope = None, None
        if giver_scope is not None:
            have = {lane_key(p, receiver_root) for p in receiver_scope}
            for p in moved:
                if lane_key(p, receiver_root) not in have:
                    receiver_scope.append(p)
                    have.add(lane_key(p, receiver_root))
            giver.scope = _json.dumps(giver_scope)
            receiver.scope = _json.dumps(receiver_scope)
        await db.commit()

    return LockTransferResult(
        from_session_id=giver.id, to_session_id=receiver.id, repo_root=receiver_root,
        transferred=transferred, merged=merged,
        retained=[{"lock_id": r.id, "pattern": r.pattern, "mode": r.mode,
                   "why": "authority-bearing creation-time claim"} for r in retained_rows])


@router.get("", response_model=list[LockResponse])
async def list_locks(db: AsyncSession = Depends(get_db)):
    locks = await _get_active_locks(db)
    return [_lock_to_response(lock, developer=owner.developer, agent=owner.agent,
                              repo_root=owner.repo_root or "")
            for lock, owner, _root in locks]


@router.post("/check", response_model=list[LockCheckResult])
async def check_locks(body: LockCheckRequest, request: Request,
                      db: AsyncSession = Depends(get_db)):
    """Which live lock covers each path. Lexical, per docs/lock-readers.md: each
    path and each lock is placed once per request, then compared with fnmatch."""
    from ai_team_sync.caller_session import resolve_caller_session
    from ai_team_sync.routers.override_requests import approved_override_for_lock

    caller = await resolve_caller_session(db, request=request, session_id=body.session_id)
    active_locks = await _get_active_locks(db)
    results = []

    from ai_team_sync.routers.sessions import anchor_reader

    # A linked worktree is also read as its main checkout (#3800).
    query_forms, covered = anchor_reader()
    for path in body.paths:
        queries = query_forms(path, body.repo_root)
        hits = [(lock, owner) for lock, owner, lock_repo_root in active_locks
                if covered(queries, lock.pattern, lock_repo_root, owner)]
        if not hits:
            results.append(LockCheckResult(
                path=path, locked=False, caller_identity_unresolved=caller.unresolved))
            continue
        matches = []
        for lock, owner in hits:
            matches.append(LockMatch(
                lock_id=lock.id, session_id=lock.session_id, agent=owner.agent,
                developer=owner.developer, mode=lock.mode, pattern=lock.pattern,
                reason=lock.reason or "", is_own=caller.owns(lock),
                override_granted=await approved_override_for_lock(
                    db, caller.session_id or "", lock)))
        # Keep the legacy top-level fields, choosing a foreign exclusive claim first.
        lock, owner = next((h for h in hits if h[0].mode == "exclusive"
                            and not caller.owns(h[0])),
                           next((h for h in hits if not caller.owns(h[0])), hits[0]))
        results.append(LockCheckResult(
            path=path,
            locked=True,
            lock_id=lock.id,
            session_id=lock.session_id,
            developer=owner.developer,
            agent=owner.agent,
            mode=lock.mode,
            pattern=lock.pattern,
            reason=lock.reason or "",
            matches=matches,
            caller_identity_unresolved=caller.unresolved,
        ))

    # Dispatch conflict notifications for any exclusive locks hit
    conflicts = [r for r in results if r.locked and r.mode == "exclusive"]
    if conflicts:
        await dispatch("lock.conflict", {
            "paths": [c.path for c in conflicts],
            "developer": conflicts[0].developer,
            "pattern": conflicts[0].pattern,
        })

    return results


def _owner_is_stale(owner: Session) -> bool:
    """A GHOST still marked active — silent past the heartbeat window.

    Completing a session releases its locks, so a lock whose owner is properly
    finished is already gone. The lock that actually needs reaping belongs to a
    session that LOOKS active and is not, which is what list_all_locks surfaces
    lock ids for. Keep that path open; a genuinely live session heartbeats.
    """
    from datetime import datetime, timezone
    from ai_team_sync.config import settings

    def _aware(dt):
        return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt

    last = _aware(owner.last_heartbeat) or _aware(owner.started_at)
    if last is None:
        return False
    idle = (datetime.now(timezone.utc) - last).total_seconds()
    return idle > settings.session_heartbeat_timeout_minutes * 60


def cross_account(peer_uid: int | None, owner: Session, *, any_status: bool = False) -> bool:
    """Is a request from `peer_uid` reaching into a LIVE session another OS
    account created? (#2741) With any_status=True, into such a session in any
    status — for callers whose ownership outlives the session being live.

    A session id is not a secret — team_status lists them — so naming one proves
    nothing. The creating account is the one owner fact the kernel vouches for.

    No staleness exception across accounts. A session that merely went quiet
    for the heartbeat window was reproduced being completed, re-anchored or
    stripped of its exclusive lock by another account, which was then granted
    the file. Another account's ghost is the in-process reaper's to collect;
    a same-account ghost stays reapable exactly as before.

    OWNER NEVER IDENTIFIED (creator_uid NULL: rows older than #2741, or a session
    created by a requester the kernel could not name) -- EVERY requester is
    foreign (#2763). No account can prove it created such a row, so none may
    heartbeat, resurrect, change or act through it. This used to fall through to
    "any identified, non-bound account may", which let another OS account
    heartbeat a reaped legacy row back to active. Measured 2026-11-15 on the live
    database: 1680 NULL-creator rows, ALL completed (199 reaped), none holding a
    lock or a restoration journal, newest started 2026-09-13 -- so the rows this
    makes inert are history, and they stay readable.
    """
    if not any_status and owner.status not in ("active", "paused"):
        return False
    creator = getattr(owner, "creator_uid", None)
    if creator is None:
        return True
    return peer_uid != creator


@router.get("/ownership")
async def lock_ownership(repo_root: str = "", paths: str = "", session_id: str = "",
                         db: AsyncSession = Depends(get_db)):
    """The final integration ownership/conflict check (#3581).

    For each comma-separated path, the live sessions whose locks cover it, and
    `conflict` when one of them is not `session_id`. Coverage is the union of
    the edit hook's reader and /api/locks/check's, and a worktree root is the
    same repository as its main checkout. Read-only.
    """
    wanted = [p.strip() for p in paths.split(",") if p.strip()]
    if not wanted:
        raise HTTPException(422, "paths is required (comma-separated repo-relative paths)")
    from ai_team_sync.routers.sessions import anchor_reader

    ctx = RepoContext()
    query_forms, anchored_cover = anchor_reader()
    active_locks = await _get_active_locks(db)

    def _report():
        placed_locks = [(lock, owner, lock_root, ctx.place(lock.pattern, lock_root))
                        for lock, owner, lock_root in active_locks]
        results = []
        for path in wanted:
            placed = ctx.place(path, repo_root)
            ident, rel = placed if placed else ("", canonical_pattern(path, repo_root))
            index = ctx.index(ident) if ident else None
            real = (index.names.get(rel) or index.resolve(rel)) if index else rel
            holders = []
            for lock, owner, lock_root, lock_placed in placed_locks:
                if placed is None or lock_placed is None:
                    covered = anchored_cover(query_forms(path, repo_root), lock.pattern,
                                             lock_root, owner)
                else:
                    lock_ident, lock_rel = lock_placed
                    if ident and lock_ident and ident != lock_ident:
                        continue  # another repository's lock
                    matcher = lock_file_matcher(lock_rel, ident or lock_ident)
                    covered = matcher(rel) or (index is not None and covers_real(
                        lock_rel, real, index, ident, matcher))
                if covered:
                    holders.append({
                        "session_id": lock.session_id, "agent": owner.agent,
                        "developer": owner.developer, "pattern": lock.pattern,
                        "mode": lock.mode, "lock_id": lock.id, "repo_root": lock_root or ""})
            results.append({
                "path": path, "relative": rel, "real": real, "holders": holders,
                "conflict": any(h["session_id"] != session_id for h in holders)})
        return results

    results = await asyncio.to_thread(_report)
    return {"repo_root": repo_root, "session_id": session_id,
            "conflict": any(r["conflict"] for r in results), "paths": results}


@router.delete("/{lock_id}", status_code=204)
async def delete_lock(lock_id: str, request: Request, actor_session_id: str = "",
                      db: AsyncSession = Depends(get_db)):
    """Owner-bound, with the reap path kept open.

    A lock held by a LIVE session is that session's claim and nobody else's to
    drop. A lock left behind by a session that is no longer active is exactly
    what delete_lock exists to clear, so that stays allowed — reaping a corpse's
    lane is the documented use. An actor that does not identify itself can still
    reap a dead lock and still cannot touch a live one.
    """
    result = await db.execute(select(ScopeLock).where(ScopeLock.id == lock_id))
    lock = result.scalar_one_or_none()
    if not lock:
        raise HTTPException(404, "Lock not found")

    owner = await db.get(Session, lock.session_id)
    if owner is not None and owner.status == "active" and not _owner_is_stale(owner) \
            and actor_session_id != lock.session_id:
        raise HTTPException(
            403,
            detail={
                "error": "lock_not_yours",
                "message": (f"lock {lock.id} is held by ACTIVE session "
                            f"{lock.session_id} ({owner.agent}). Coordinate or "
                            f"request_override; a live claim is not reapable."),
                "owner_session_id": lock.session_id,
            })
    if owner is not None and cross_account(peer_identity.peer_uid_for_request(request), owner):
        raise HTTPException(
            403,
            detail={
                "error": "lock_not_yours",
                "message": (f"lock {lock.id} belongs to a live session of another OS "
                            f"account; naming its session id does not make it yours."),
                "owner_session_id": lock.session_id,
            })
    await db.delete(lock)
    await db.commit()
