"""Delegation endpoints — bounded work handed between workers.

Every guard here protects one of two invariants: the parent keeps ownership,
and a mode narrows authority rather than decorating a record.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync import peer_identity, verdicts
from ai_team_sync.database import get_db
from ai_team_sync.delegation import MODES, READ_ONLY, VERIFY, prohibitions_for
from ai_team_sync.launch_spec import RoutingFailure, validate_resolution
from ai_team_sync.admission import ADMISSION_RECORD_KIND
from ai_team_sync.message_lifecycle import release_unread_ticket_messages
from ai_team_sync.models import CommitRecord, Decision, Delegation, FileActivity, ScopeLock, Session
from ai_team_sync.workers import registry

router = APIRouter(prefix="/delegations", tags=["delegations"])


class DelegationCreate(BaseModel):
    parent_session_id: str
    delegated_worker: str
    mode: str = READ_ONLY
    parent_task: str = ""
    repo_root: str = ""
    scope: list[str] = Field(default_factory=list)
    objective: str = ""
    acceptance: str = ""
    extra_prohibitions: list[str] = Field(default_factory=list)
    lease_minutes: int = 60
    # The absolute executable the caller resolved before spawning, and the
    # launch contract it used. Empty is accepted only for callers that do not
    # spawn anything (tests, tooling that records an already-finished exchange).
    resolved_binary: str = ""
    launch_spec_version: str = ""


class DelegationReturn(BaseModel):
    result_summary: str = ""
    evidence: dict = Field(default_factory=dict)
    # The CHILD submits its result. Exact id, not a worker name.
    actor_session_id: str = ""
    # Required for VERIFY (#3585): see verdicts.py for the shape and the rules.
    structured_verdict: dict | None = None


class DelegationClose(BaseModel):
    state: str = "closed"          # closed | rejected
    verdict: str = ""
    # Only the PARENT OWNER reconciles. Accepting a result is the owner's
    # judgement of evidence against acceptance criteria; a child that could
    # close its own delegation would be marking its own homework.
    actor_session_id: str = ""


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


def _as_dict(d: Delegation) -> dict:
    return {
        "id": d.id,
        # The invariant, spelled out in the field name.
        "parent_owner_session_id": d.parent_session_id,
        "parent_task": d.parent_task,
        "delegating_worker": d.delegating_worker,
        "delegated_worker": d.delegated_worker,
        # Same value, named for what it actually is. A reader deciding whether
        # to trust "Codex reviewed this" must compare these two, never read the
        # worker name alone.
        "requested_worker": d.delegated_worker,
        "resolved_binary": d.resolved_binary or None,
        "launch_spec_version": d.launch_spec_version or None,
        "mode": d.mode,
        "repo_root": d.repo_root,
        "scope": json.loads(d.scope or "[]"),
        "objective": d.objective,
        "acceptance": d.acceptance,
        "prohibitions": json.loads(d.prohibitions or "[]"),
        "child_session_id": d.child_session_id,
        "lease_expires_at": _aware(d.lease_expires_at).isoformat(),
        "state": d.state,
        "result_summary": d.result_summary,
        "evidence": json.loads(d.evidence or "{}"),
        "verdict": d.verdict,
        # The reviewer's structured verdict (#3585). effective_verdict is the
        # one that counts; verdict_code is what the reviewer reported.
        "verdict_code": d.verdict_code or None,
        "effective_verdict": d.effective_verdict or None,
        "structured_verdict": json.loads(d.structured_verdict) if d.structured_verdict else None,
        "created_at": _aware(d.created_at).isoformat(),
        "closed_at": _aware(d.closed_at).isoformat() if d.closed_at else None,
    }


async def open_delegations_for(db: AsyncSession, parent_session_id: str) -> list[Delegation]:
    rows = await db.execute(
        select(Delegation).where(Delegation.parent_session_id == parent_session_id,
                                 Delegation.state.in_(("open", "returned"))))
    return list(rows.scalars().all())


async def _is_a_delegated_child(db: AsyncSession, session_id: str) -> bool:
    row = await db.execute(
        select(Delegation.id).where(Delegation.child_session_id == session_id))
    return row.scalar_one_or_none() is not None


def _refuse_other_account(request: Request, session: Session | None, role: str) -> None:
    """Delegation state is changed only by the OS account that owns the session
    it belongs to (#2741): a foreign delegation pins another account's session
    open, and a foreign close/return revokes or advances another account's
    child. Session ids are public, so naming the right one proves nothing.

    Whatever the session's status: a delegation keeps belonging to the account
    that created its sessions after the parent is reaped (it can revive on its
    next heartbeat) or the child dies. Exempting non-live sessions let another
    account return a childless delegation under a reaped parent, or plant a
    forged result through a dead child (adversarial review round 5). For rows
    that never recorded a creator, cross_account's legacy rule applies instead.

    A session row that no longer exists establishes no owner, so nobody may
    change the delegation through it (round 6: a missing row skipped the check).
    """
    from ai_team_sync.routers.locks import cross_account

    if session is None:
        raise HTTPException(409, detail={
            "error": "session_missing",
            "message": (f"this delegation's {role} session no longer exists, so its "
                        f"owner cannot be established; the delegation is left as it is")})
    if cross_account(peer_identity.peer_uid_for_request(request), session, any_status=True):
        raise HTTPException(403, detail={
            "error": "session_not_yours",
            "message": f"the {role} session {session.id} belongs to another OS account",
            "session_id": session.id})


@router.post("", status_code=201)
async def create_delegation(body: DelegationCreate, request: Request,
                            db: AsyncSession = Depends(get_db)):
    if body.mode not in MODES:
        raise HTTPException(422, detail={"error": "bad_mode",
                                         "message": f"mode must be one of {MODES}"})
    if not body.acceptance.strip():
        raise HTTPException(
            422,
            detail={"error": "missing_acceptance",
                    "message": ("acceptance criteria are required: without them the "
                                "parent cannot reconcile what comes back, and "
                                "'it worked' becomes the acceptance test")})

    # Record-only callers may omit a binary for REGISTERED classes. This must
    # never be an alternate admission route for an unregistered worker. Refuse
    # before database access, row creation, child registration or spawn.
    if registry().registered(body.delegated_worker) is None:
        raise HTTPException(409, detail={
            "error": "unregistered_worker",
            "requested_worker": body.delegated_worker,
            "message": "unregistered worker: refusing delegation; no launch provenance created",
        })

    # Re-derive the routing rule server-side rather than trusting the caller's
    # pairing. A record may claim worker X only if the binary that was resolved
    # is X's. requested=codex + resolved=claude is a ROUTING FAILURE and must
    # never be stored as a satisfied Codex delegation (observed 2026-09-12).
    if body.resolved_binary:
        try:
            validate_resolution(body.delegated_worker, body.resolved_binary)
        except RoutingFailure as exc:
            raise HTTPException(
                409,
                detail={"error": "routing_failure",
                        "requested_worker": body.delegated_worker,
                        "resolved_binary": body.resolved_binary,
                        "message": str(exc)}) from exc

    parent = await db.get(Session, body.parent_session_id)
    if parent is None:
        raise HTTPException(404, detail={"error": "no_such_parent"})
    _refuse_other_account(request, parent, "parent")

    # Independent review (#3585): a VERIFY reviewer is never the same worker
    # class as the session that asked for the review (no Claude-on-Claude).
    # Classes come from the registry's label resolution, not from the text.
    if body.mode == VERIFY:
        parent_class = registry().registered(parent.agent)
        reviewer_class = registry().registered(body.delegated_worker)
        if parent_class is None or reviewer_class is None:
            # Fail closed: independence cannot be shown for an unknown class.
            raise HTTPException(409, detail={
                "error": "review_not_independent",
                "message": (f"a VERIFY review needs both worker classes registered to prove "
                            f"they differ; requesting session {parent.agent!r} or reviewer "
                            f"{body.delegated_worker!r} is not a registered class")})
        if parent_class.name == reviewer_class.name:
            raise HTTPException(409, detail={
                "error": "review_not_independent",
                "message": (f"a VERIFY review of {parent_class.name} work must be done by "
                            f"a different worker class; {body.delegated_worker} is the same "
                            f"class as the requesting session {parent.agent}"),
                "worker_class": parent_class.name})

    # delegation_depth = 1. A chain of workers 'collaborating' on one bug is a
    # chain in which nobody owns it.
    if await _is_a_delegated_child(db, parent.id):
        raise HTTPException(
            409,
            detail={"error": "recursive_delegation",
                    "message": ("this session is itself a delegated child; a child "
                                "may not delegate onward. Return to your parent.")})

    d = Delegation(
        parent_session_id=parent.id,
        parent_task=body.parent_task,
        delegating_worker=parent.agent,
        delegated_worker=body.delegated_worker,
        resolved_binary=body.resolved_binary,
        launch_spec_version=body.launch_spec_version,
        mode=body.mode,
        repo_root=body.repo_root or parent.repo_root,
        scope=json.dumps(body.scope),
        objective=body.objective,
        acceptance=body.acceptance,
        prohibitions=json.dumps(sorted(set(prohibitions_for(body.mode))
                                       | set(body.extra_prohibitions))),
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=body.lease_minutes),
    )
    db.add(d)
    await db.commit()
    await db.refresh(d)
    return _as_dict(d)


_SCAN_BATCH = 1000


@router.get("")
async def list_delegations(parent_session_id: str = "", state: str = "",
                           mode: str = "", effective_verdict: str = "", repository: str = "",
                           limit: int = 100, before: datetime | None = None,
                           before_id: str = "", db: AsyncSession = Depends(get_db)):
    """Newest first, ties broken by id. `repository` (#3591) matches the
    reviewed repository with its linked worktrees, wherever they live; `limit`
    caps a page at 1000; `before` + `before_id` (created_at and id of the last
    row of the previous page) return the next page, so a reader takes the
    whole history -- rows sharing a timestamp across a page boundary included
    -- instead of a silently cut window. `before` alone keeps strict-time
    semantics."""
    from ai_team_sync.git_utils import repository_of

    limit = max(1, min(int(limit or 100), 1000))
    stmt = select(Delegation)
    if before is not None:
        # Stored naive UTC; the cursor arrives as the ISO string _as_dict emitted.
        if before.tzinfo is not None:
            before = before.astimezone(timezone.utc).replace(tzinfo=None)
        if before_id:
            stmt = stmt.where(or_(Delegation.created_at < before,
                                  and_(Delegation.created_at == before,
                                       Delegation.id < before_id)))
        else:
            stmt = stmt.where(Delegation.created_at < before)
    if parent_session_id:
        stmt = stmt.where(Delegation.parent_session_id == parent_session_id)
    if state:
        stmt = stmt.where(Delegation.state == state)
    if mode:
        stmt = stmt.where(Delegation.mode == mode)
    if effective_verdict:
        stmt = stmt.where(Delegation.effective_verdict == effective_verdict)
    stmt = stmt.order_by(Delegation.created_at.desc(), Delegation.id.desc())
    if not repository:
        rows = await db.execute(stmt.limit(limit))
        return [_as_dict(d) for d in rows.scalars().all()]
    want = repository_of(repository)
    out = []
    stmt = stmt.add_columns(Session.repo_root).outerjoin(
        Session, Session.id == Delegation.parent_session_id)
    # Read in batches until the page is full or the table ends, so a short
    # page always means the history is exhausted (the `before` cursor relies
    # on that), never that the scan stopped early.
    offset, batch_size = 0, _SCAN_BATCH
    while len(out) < limit:
        batch = (await db.execute(stmt.offset(offset).limit(batch_size))).all()
        for d, parent_root in batch:
            # A reviewed worktree that was removed since no longer resolves; the
            # parent session recorded which repository the work belonged to.
            if want in (repository_of(d.repo_root), repository_of(parent_root)):
                out.append(_as_dict(d))
                if len(out) >= limit:
                    break
        if len(batch) < batch_size:
            break
        offset += batch_size
    return out


@router.get("/{delegation_id}")
async def get_delegation(delegation_id: str, db: AsyncSession = Depends(get_db)):
    d = await db.get(Delegation, delegation_id)
    if d is None:
        raise HTTPException(404, detail={"error": "no_such_delegation"})
    return _as_dict(d)


class ChildProof(BaseModel):
    child_session_id: str


@router.post("/{delegation_id}/verify-child")
async def verify_child(delegation_id: str, body: ChildProof, request: Request,
                       db: AsyncSession = Depends(get_db)):
    """Prove the caller IS this delegation's live child. Read-only.

    Ids are readable by anyone (GET above), so the credential is the child
    session's approval token, which only the launching parent ever saw. And
    'open' is not liveness: expiry is applied only on /return, so the lease and
    the child session's status are checked here as well.
    """
    d = await db.get(Delegation, delegation_id)
    if d is None:
        raise HTTPException(404, detail={"error": "no_such_delegation"})
    child = await db.get(Session, d.child_session_id) if d.child_session_id else None
    token = request.headers.get("X-ATS-Approval-Token", "")
    expected = (child.approval_token_hash or "") if child is not None else ""
    if (body.child_session_id != d.child_session_id or not token or not expected
            or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected)):
        raise HTTPException(403, detail={"error": "not_this_child"})
    if d.state != "open":
        raise HTTPException(409, detail={"error": "not_open", "state": d.state})
    if _aware(d.lease_expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(409, detail={"error": "lease_expired"})
    if child.status != "active":
        raise HTTPException(409, detail={"error": "child_not_active", "status": child.status})
    return {"delegation_id": d.id, "child_session_id": child.id, "mode": d.mode,
            "lease_expires_at": _aware(d.lease_expires_at).isoformat()}


@router.post("/{delegation_id}/return")
async def return_delegation(delegation_id: str, body: DelegationReturn, request: Request,
                            db: AsyncSession = Depends(get_db)):
    """The child returns evidence. This deliberately does not touch the parent."""
    d = await db.get(Delegation, delegation_id)
    if d is None:
        raise HTTPException(404, detail={"error": "no_such_delegation"})
    if d.mode == VERIFY and d.state != "open" and d.structured_verdict:
        # A recorded review verdict is final (#3585). The reviewer resubmitting
        # the same verdict gets the recorded result back; a different one is
        # refused. Same authority checks as a first submission.
        _refuse_other_account(request, await db.get(Session, d.child_session_id), "child")
        await _require_reviewer(db, d, body, request)
        return _replay_or_conflict(d, _normalized(body.structured_verdict))
    if d.state != "open":
        raise HTTPException(409, detail={"error": "not_open", "state": d.state})
    # Returned from the child's account; with no child yet, from the parent's.
    # Checked whatever either session's status is (see _refuse_other_account).
    # Skipping the check when there was no child let another account mark a
    # delegation returned and lock out the real child (review round 4).
    if d.child_session_id:
        _refuse_other_account(request, await db.get(Session, d.child_session_id), "child")
    else:
        _refuse_other_account(request, await db.get(Session, d.parent_session_id), "parent")
    if d.child_session_id and body.actor_session_id \
            and body.actor_session_id != d.child_session_id:
        raise HTTPException(
            403,
            detail={"error": "not_the_child",
                    "message": (f"only the delegated child ({d.child_session_id}) "
                                f"submits this result"),
                    "child_session_id": d.child_session_id})
    if _aware(d.lease_expires_at) <= datetime.now(timezone.utc):
        d.state = "expired"
        await db.commit()
        raise HTTPException(
            409,
            detail={"error": "lease_expired",
                    "message": ("the lease ran out; the parent must re-delegate "
                                "rather than accept work of unknown age")})

    # A VERIFY result is a structured verdict or it is not a result (#3585).
    # Validated before any field changes, so a refusal leaves the row open.
    stored_verdict = None
    if d.mode != VERIFY:
        if body.structured_verdict is not None:
            raise HTTPException(422, detail={
                "error": "verdict_not_a_review",
                "message": (f"only a VERIFY delegation carries a review verdict; this one "
                            f"is {d.mode}")})
    else:
        if body.structured_verdict is None:
            raise HTTPException(422, detail={
                "error": "verdict_required",
                "message": ("a VERIFY return must carry structured_verdict; a run with no "
                            "usable verdict is returned as verdict_code NO_RESULT, never as "
                            "success")})
        await _require_reviewer(db, d, body, request)
        stored_verdict = _normalized(body.structured_verdict)

    # open -> returned exactly once (#3585): compare-and-set on the state, so
    # two simultaneous returns cannot both write; the loser sees what won.
    values = {"state": "returned", "result_summary": body.result_summary,
              "evidence": json.dumps(body.evidence)}
    if stored_verdict is not None:
        values.update(verdict_code=stored_verdict["verdict_code"],
                      effective_verdict=stored_verdict["effective_verdict"],
                      structured_verdict=json.dumps(stored_verdict))
    won = await db.execute(update(Delegation).where(
        Delegation.id == d.id, Delegation.state == "open",
    ).values(**values).execution_options(synchronize_session=False))
    if not won.rowcount:
        await db.rollback()
        await db.refresh(d)
        if stored_verdict is not None and d.structured_verdict:
            return _replay_or_conflict(d, stored_verdict)
        raise HTTPException(409, detail={"error": "not_open", "state": d.state})
    await db.commit()
    await db.refresh(d)
    return _as_dict(d)


async def _require_reviewer(db: AsyncSession, d: Delegation, body: DelegationReturn,
                            request: Request) -> None:
    """Only the reviewer itself records a verdict: the exact child session,
    proven by that session's own capability (an OS-account check alone would let
    any same-account caller pre-empt the review with a PASS)."""
    child = await db.get(Session, d.child_session_id) if d.child_session_id else None
    token = request.headers.get("X-ATS-Approval-Token", "")
    if (child is None or body.actor_session_id != child.id or not token
            or not child.approval_token_hash
            or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(),
                                       child.approval_token_hash)):
        raise HTTPException(403, detail={
            "error": "not_the_reviewer",
            "message": ("a VERIFY verdict is recorded only by the delegation's child "
                        "session, with its own capability (X-ATS-Approval-Token)"),
            "child_session_id": d.child_session_id})


def _normalized(structured_verdict) -> dict:
    if structured_verdict is None:
        raise HTTPException(422, detail={"error": "verdict_required",
                                         "message": "structured_verdict is required"})
    try:
        return verdicts.normalize(structured_verdict)
    except verdicts.VerdictError as exc:
        raise HTTPException(422, detail={"error": "invalid_verdict",
                                         "message": str(exc)}) from exc


def _replay_or_conflict(d: Delegation, submitted: dict) -> dict:
    """A recorded verdict never changes: the same one is answered with the
    recorded result, a different one is refused naming what was recorded."""
    recorded = json.loads(d.structured_verdict)
    if recorded == submitted:
        return _as_dict(d)
    raise HTTPException(409, detail={
        "error": "verdict_conflict",
        "message": ("this delegation's review verdict is already recorded and final; a "
                    "different verdict is refused"),
        "recorded_effective_verdict": d.effective_verdict,
        "recorded_head_sha": (recorded.get("reviewed") or {}).get("head_sha")})


@router.post("/{delegation_id}/close")
async def close_delegation(delegation_id: str, body: DelegationClose, request: Request,
                           db: AsyncSession = Depends(get_db)):
    """The PARENT reconciles. Closing a child never advances the parent's own
    work — that is a separate, explicit act."""
    d = await db.get(Delegation, delegation_id)
    if d is None:
        raise HTTPException(404, detail={"error": "no_such_delegation"})
    if body.state not in ("closed", "rejected"):
        raise HTTPException(422, detail={"error": "bad_state"})
    _refuse_other_account(request, await db.get(Session, d.parent_session_id), "parent")
    if not body.actor_session_id:
        raise HTTPException(
            403,
            detail={"error": "no_actor",
                    "message": ("reconciling is an ownership act; identify the "
                                "session doing it (actor_session_id)")})
    if body.actor_session_id != d.parent_session_id:
        raise HTTPException(
            403,
            detail={"error": "not_the_owner",
                    "message": (f"delegation {d.id} is owned by session "
                                f"{d.parent_session_id}; {body.actor_session_id} "
                                f"cannot reconcile it"),
                    "parent_owner_session_id": d.parent_session_id})

    d.state = body.state
    d.verdict = body.verdict
    d.closed_at = datetime.now(timezone.utc)
    released = await _finish_unrun_child(db, d, body.state)
    await db.commit()
    await db.refresh(d)
    out = _as_dict(d)
    out["child_completed"] = released is not None
    out["child_released_locks"] = released or []
    return out


async def _finish_unrun_child(db: AsyncSession, d: Delegation, state: str) -> list[str] | None:
    """Complete a child that NEVER RAN when its parent closes or rejects the
    delegation (#3843). Returns the released lock patterns, or None when nothing
    was done.

    Such a child (still active, never heartbeated, no commit, no file activity,
    no decision) holds only the locks its creation took: an `ats delegate
    --dry-run` record, or a launcher that died before spawning. Nobody may hold
    its capability, so without this its lane stays blocked until the 4 h
    inactivity reaper (2026-12-02: e613e455 held 8 Studio paths and blocked an
    operator-authorized #2490 launch). A child that did run is never touched
    here: its supervisor finalizes it with its own capability. The caller has
    already been proven to be the delegation's parent, on its account.
    """
    if not d.child_session_id:
        return None
    child = await db.get(Session, d.child_session_id)
    if child is None or child.status != "active" or child.last_heartbeat is not None:
        return None
    # Work the child itself did. The server's own work-admission record, written
    # when the child row is created, is not the child's work.
    for model, extra in ((CommitRecord, None), (FileActivity, None),
                         (Decision, Decision.record_kind != ADMISSION_RECORD_KIND)):
        query = select(func.count()).select_from(model).where(model.session_id == child.id)
        did = await db.scalar(query.where(extra) if extra is not None else query)
        if did:
            return None
    locks = (await db.execute(select(ScopeLock).where(
        ScopeLock.session_id == child.id))).scalars().all()
    patterns = sorted(lock.pattern for lock in locks)
    for lock in locks:
        await db.delete(lock)
    child.status = "completed"
    child.completed_at = datetime.now(timezone.utc)
    child.summary = (f"completed with delegation {d.id} ({state}) by its parent: "
                     "the child never ran")
    await release_unread_ticket_messages(db, child.id)
    return patterns
