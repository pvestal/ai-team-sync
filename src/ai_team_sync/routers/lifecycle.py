"""#3841 slice D: a ticket's coordination lifecycle (see ai_team_sync.lifecycle).

POST /api/tickets/{ticket_id}/lifecycle  one explicit, attributable state record,
                                         written by the responsible session with
                                         its own capability
GET  /api/tickets/{ticket_id}/lifecycle  all twelve states with their evidence,
                                         or "not recorded"
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync import external_reviewer
from ai_team_sync import lifecycle as lc
from ai_team_sync.database import get_db
from ai_team_sync.models import (AgentMessage, CommitRecord, Decision, Delegation,
                                 ServiceRestart, Session)

router = APIRouter(prefix="/tickets", tags=["lifecycle"])

ECHO_URL = os.environ.get("ECHO_BRAIN_URL", "http://localhost:8309")


class LifecycleRecord(BaseModel):
    session_id: str
    state: str
    work_item: str
    evidence: str
    revisions: list[dict[str, Any]] = []
    responsible_session_id: str | None = None
    responsible: str | None = None
    operator_ruling_id: str | None = None
    restart_ids: list[str] = []
    message_id: str | None = None
    delegation_id: str | None = None


def _refuse(status: int, error: str, message: str):
    raise HTTPException(status, {"error": error, "message": message})


def _require_capability(request: Request, session: Session) -> None:
    token = request.headers.get("X-ATS-Approval-Token", "")
    expected = session.approval_token_hash or ""
    if not token or not expected or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), expected):
        _refuse(403, "capability_required",
                "a lifecycle record is written by its session with that session's own capability")


async def _ticket_envelope(ticket_id: int) -> dict[str, Any]:
    """Echo's authoritative ticket envelope. Fails CLOSED."""
    import httpx
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
            r = await client.get(f"{ECHO_URL.rstrip('/')}/api/tower-tasks/{ticket_id}")
    except httpx.HTTPError as exc:
        _refuse(503, "echo_unavailable",
                f"Echo could not be asked for ticket #{ticket_id}'s operator rulings "
                f"({type(exc).__name__}); nothing was recorded")
    if r.status_code == 404:
        _refuse(404, "unknown_ticket", f"Echo has no ticket #{ticket_id}")
    try:
        env = r.json() if r.status_code == 200 else None
    except ValueError:
        env = None
    if not isinstance(env, dict):
        _refuse(503, "echo_unavailable",
                f"Echo answered HTTP {r.status_code} for ticket #{ticket_id}; nothing was recorded")
    return env


_FIELD_CAP = 300   # every string read from another record is capped (Codex 9e1e31a7 D4)
_ENTRY_STRING_CAP = 2000
_ENTRY_LIST_CAP = 20


def _bounded(value: Any, depth: int = 0) -> Any:
    """Every entry leaves this route bounded, whatever any stored record holds
    (Codex d7f7f1fa D4: an oversized restart unit inside a recorded state)."""
    if isinstance(value, str):
        return _cap(value, _ENTRY_STRING_CAP)
    if depth > 4:
        return "[nested too deep]"
    if isinstance(value, dict):
        return {str(k)[:80]: _bounded(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        out = [_bounded(v, depth + 1) for v in value[:_ENTRY_LIST_CAP]]
        if len(value) > _ENTRY_LIST_CAP:
            out.append(f"[+{len(value) - _ENTRY_LIST_CAP} more]")
        return out
    return value


def _cap(v: Any, n: int = _FIELD_CAP) -> Any:
    if v is None:
        return None
    text = str(v)
    return text if len(text) <= n else f"{text[:n]}… [+{len(text) - n} chars]"


def _title(state: str, work_item: str) -> str:
    return f"lifecycle {state} {work_item}"


@router.post("/{ticket_id}/lifecycle", status_code=201)
async def record_state(ticket_id: int, body: LifecycleRecord, request: Request,
                       db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    raw = body.model_dump()
    try:
        lc.validate_record(raw)
    except lc.LifecycleRefused as exc:
        _refuse(exc.status, exc.error, exc.message)
    if ticket_id < 1:
        _refuse(422, "bad_ticket", "ticket_id must be positive")
    recorder = await db.get(Session, body.session_id)
    if recorder is None:
        _refuse(404, "unknown_session", f"no session {body.session_id}")
    _require_capability(request, recorder)
    if recorder.status != "active":
        _refuse(409, "session_not_active", f"session {recorder.id} is {recorder.status}")
    if external_reviewer.reviewer_identity(recorder.agent, recorder.developer):
        _refuse(403, "external_reviewer",
                "an external reviewer's messaging identity does not record lifecycle states")

    state = body.state
    responsible = None
    if body.responsible_session_id:
        responsible = await db.get(Session, body.responsible_session_id)
        if responsible is None:
            _refuse(404, "unknown_session", f"no responsible session {body.responsible_session_id}")
    if state in ("assignment_accepted", "implementation_started", "implementation_completed"):
        # Only the session doing the work says it accepted, started or finished it.
        if responsible is not None and responsible.id != recorder.id:
            _refuse(403, "not_yours",
                    f"{state} is recorded by the responsible session itself, not on its behalf")
        if recorder.ticket_id != ticket_id or recorder.ticket_role not in ("owner", "contributor"):
            _refuse(409, "not_on_ticket",
                    f"{state} needs a session working ticket #{ticket_id} as owner or contributor "
                    f"(this one: ticket {recorder.ticket_id}, role {recorder.ticket_role})")
        responsible = recorder

    payload: dict[str, Any] = {
        "state": state, "work_item": body.work_item, "evidence": body.evidence.strip(),
        "revisions": [{"repo": str(r["repo"]).strip(), "commit": str(r["commit"])}
                      for r in body.revisions],
        "responsible_session_id": responsible.id if responsible is not None else None,
        "responsible": (body.responsible or "").strip()[:200] or (
            f"{responsible.agent} ({responsible.id})" if responsible is not None else None),
    }
    refs: dict[str, Any] = {}
    if body.message_id:
        msg = await db.get(AgentMessage, body.message_id)
        if msg is None or msg.ticket_id != ticket_id:
            _refuse(404, "unknown_message", f"no message {body.message_id} on ticket #{ticket_id}")
        refs["message_id"] = msg.id
    if body.delegation_id:
        d = await db.get(Delegation, body.delegation_id)
        if d is None:
            _refuse(404, "unknown_delegation", f"no delegation {body.delegation_id}")
        refs["delegation_id"] = d.id
    if refs:
        payload["refs"] = refs

    if state in lc.NEEDS_OPERATOR_RULING:
        ruling, bucket = lc.find_ruling(await _ticket_envelope(ticket_id), str(body.operator_ruling_id))
        problem = lc.ruling_grant_problem(ruling, bucket, str(body.operator_ruling_id), ticket_id)
        if problem:
            _refuse(403, "no_operator_ruling", problem)
        payload["operator_ruling"] = lc.ruling_summary(ruling)
    if state == "deployed":
        restarts = []
        for rid in body.restart_ids:
            row = await db.get(ServiceRestart, rid)
            if row is None:
                _refuse(404, "unknown_restart", f"no restart record {rid}")
            if row.outcome != "completed":
                # A restart that did not come back did not deploy anything (Codex 9e1e31a7 D3).
                _refuse(409, "restart_not_completed",
                        f"restart record {rid} ({row.unit}) has outcome {row.outcome!r}")
            restarts.append({"id": row.id, "unit": _cap(row.unit, 100), "at": lc.iso(row.created_at),
                             "outcome": _cap(row.outcome, 20), "session_id": row.session_id,
                             "old_pid": row.old_pid, "new_pid": row.new_pid})
        payload["restarts"] = restarts
    if state == "implementation_completed":
        # Evidence, not a gate: whether ATS's post-commit hook saw each commit.
        seen = {}
        for r in payload["revisions"]:
            hit = (await db.execute(
                select(CommitRecord.session_id).where(
                    CommitRecord.commit_hash.like(f"{r['commit']}%")).limit(1))).scalar_one_or_none()
            seen[r["commit"]] = hit
        payload["commits_recorded"] = seen

    from ai_team_sync.routers.locks import acquisition_guard
    async with acquisition_guard(db):
        # Decided again at write time: the writer may have completed while Echo
        # was being asked (Codex 9e1e31a7 D3).
        status = (await db.execute(select(Session.status).where(
            Session.id == recorder.id))).scalar_one_or_none()
        if status != "active":
            await db.commit()  # ends the transaction only
            _refuse(409, "session_not_active", f"session {recorder.id} is {status}")
        decision = Decision(session_id=recorder.id, ticket_id=ticket_id,
                            title=_title(state, body.work_item)[:500],
                            chosen=json.dumps(payload), reasoning=payload["evidence"],
                            files="[]", record_kind=lc.RECORD_KIND)
        db.add(decision)
        await db.commit()
    await db.refresh(decision)
    return {"ticket_id": ticket_id, "state": state, "label": lc.LABELS[state],
            **lc.record_entry(decision, recorder)}


async def _agent_of(db: AsyncSession, session_id: str | None, cache: dict) -> str | None:
    if not session_id:
        return None
    if session_id not in cache:
        row = await db.get(Session, session_id)
        cache[session_id] = row.agent if row is not None else None
    return cache[session_id]


async def _count_and_newest(db: AsyncSession, base, order_col):
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = (await db.execute(base.order_by(order_col.desc())
                             .limit(lc.MAX_ENTRIES_PER_STATE))).scalars().all()
    return total, rows


async def _recorded_states(db: AsyncSession, ticket_id: int, work_item: str | None,
                           agents: dict) -> dict[str, tuple[int, list[dict[str, Any]]]]:
    """Per state, filtered by work item IN THE QUERY (Codex 9e1e31a7 D1: a scan
    limit applied before the filter hid older evidence)."""
    out = {}
    for state in lc.RECORDED_STATES:
        base = select(Decision).where(Decision.ticket_id == ticket_id,
                                      Decision.record_kind == lc.RECORD_KIND)
        base = (base.where(Decision.title == _title(state, work_item)) if work_item
                else base.where(Decision.title.like(f"lifecycle {state} %")))
        total, rows = await _count_and_newest(db, base, Decision.created_at)
        entries = []
        for d in rows:
            entry = lc.record_entry(d, None)
            entry["recorded_by_agent"] = await _agent_of(db, d.session_id, agents)
            entries.append(entry)
        out[state] = (total, entries)
    return out


async def _message_states(db: AsyncSession, ticket_id: int,
                          agents: dict) -> dict[str, tuple[int, list[dict[str, Any]]]]:
    base = select(AgentMessage).where(AgentMessage.ticket_id == ticket_id)

    def common(m) -> dict[str, Any]:
        return {"source": f"ats message {m.id}", "message_kind": _cap(m.kind, 40),
                "sender_session_id": m.sender_session_id, "sender_agent": _cap(m.sender_agent, 120)}

    total, rows = await _count_and_newest(db, base, AgentMessage.created_at)
    submitted = [{**common(m), "at": lc.iso(m.created_at),
                  "recipient_session_id": m.original_recipient_session_id or m.recipient_session_id,
                  "addressing": _cap(m.addressing_mode, 20)} for m in rows]
    s_total, s_rows = await _count_and_newest(
        db, base.where(AgentMessage.first_surfaced_at.is_not(None)),
        func.coalesce(AgentMessage.last_surfaced_at, AgentMessage.first_surfaced_at))
    surfaced = []
    for m in s_rows:
        # The surface writer stores the LATEST recipient, time and channel
        # together (and keeps only the first time of the first surfacing), so the
        # entry pairs only what was written together: the latest surfacing
        # (Codex 9e1e31a7 D1, d7f7f1fa D1). An earlier surfacing to another
        # recipient keeps its time, stated without a recipient.
        to = m.surfaced_recipient_session_id
        latest = m.last_surfaced_at or m.first_surfaced_at
        entry = {**common(m), "at": lc.iso(latest),
                 "surfaced_to_session_id": to,
                 "surfaced_to_agent": await _agent_of(db, to, agents),
                 "surface_count": m.surface_count,
                 "channel": _cap(m.surfaced_channel, 80) or None}
        if m.last_surfaced_at is not None and m.first_surfaced_at != m.last_surfaced_at:
            entry["first_surfaced_at"] = lc.iso(m.first_surfaced_at)
            entry["first_surfaced_to"] = "not recorded (only the latest recipient is stored)"
        surfaced.append(entry)
    a_total, a_rows = await _count_and_newest(
        db, base.where(AgentMessage.acknowledged_at.is_not(None)), AgentMessage.acknowledged_at)
    acked = []
    for m in a_rows:
        # An acknowledged message cannot be readdressed (routers/messages.py), so
        # its recipient is the session that acknowledged it.
        acked.append({**common(m), "at": lc.iso(m.acknowledged_at),
                      "acknowledged_by": m.recipient_session_id,
                      "acknowledged_by_agent": await _agent_of(db, m.recipient_session_id, agents)})
    return {"message_submitted": (total, submitted), "message_surfaced": (s_total, surfaced),
            "message_acknowledged": (a_total, acked)}


async def _review_state(db: AsyncSession, ticket_id: int) -> tuple[int, list[dict[str, Any]]]:
    base = select(Delegation).where(Delegation.parent_task == str(ticket_id),
                                    Delegation.mode == "VERIFY",
                                    Delegation.effective_verdict.in_(lc.REVIEW_VERDICTS))
    total, rows = await _count_and_newest(db, base, Delegation.created_at)
    out = []
    for d in rows:
        try:
            sv = json.loads(d.structured_verdict or "{}")
        except ValueError:
            sv = {}
        reviewed = sv.get("reviewed") if isinstance(sv, dict) else None
        child = await db.get(Session, d.child_session_id) if d.child_session_id else None
        # The return's own time; rows returned before returned_at existed fall
        # back to the reviewer's completion or the close (Codex 9e1e31a7 D1).
        at = d.returned_at or (child.completed_at if child is not None else None) or d.closed_at
        entry = {"source": f"ats VERIFY delegation {d.id}", "at": lc.iso(at),
                 "time_source": ("returned_at" if d.returned_at else
                                 "reviewer completed" if child is not None and child.completed_at
                                 else "delegation closed" if d.closed_at else None),
                 "verdict": _cap(d.effective_verdict, 40),
                 "reviewer_worker": _cap(d.delegated_worker, 100),
                 "reviewer_session_id": d.child_session_id,
                 "requested_by_session_id": d.parent_session_id,
                 "delegation_state": _cap(d.state, 20)}
        if isinstance(reviewed, dict):
            entry["revisions"] = [{"repo": _cap(reviewed.get("repo") or ""),
                                   "commit": _cap(reviewed.get("head_sha") or "", 64),
                                   "base": _cap(reviewed.get("base_sha") or "", 64)}]
        out.append(entry)
    return total, out


@router.get("/{ticket_id}/lifecycle")
async def ticket_lifecycle(ticket_id: int, work_item: str | None = Query(None, max_length=80),
                           db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    if work_item is not None and not lc.WORK_ITEM.fullmatch(work_item):
        _refuse(422, "bad_work_item", "work_item must be a lowercase slug")
    agents: dict[str, str | None] = {}
    found: dict[str, tuple[int, list[dict[str, Any]]]] = {}
    found.update(await _recorded_states(db, ticket_id, work_item, agents))
    found.update(await _message_states(db, ticket_id, agents))
    found["review_completed"] = await _review_state(db, ticket_id)
    titles = (await db.execute(select(Decision.title).distinct().where(
        Decision.ticket_id == ticket_id, Decision.record_kind == lc.RECORD_KIND))).scalars().all()
    work_items = sorted({t.rsplit(" ", 1)[-1] for t in titles if t and t.count(" ") >= 2})
    states = []
    for key, label in lc.STATES:
        total, entries = found.get(key, (0, []))
        states.append({
            "state": key, "label": label,
            "source_kind": ("ats_messages" if key.startswith("message_")
                            else "ats_verify_delegations" if key == "review_completed"
                            else "lifecycle_records"),
            "scope": "ticket" if key in lc.DERIVED_STATES else (work_item or "all work items"),
            "count": total, "entries": [_bounded(e) for e in entries], "recorded": total > 0})
    return {"ticket_id": ticket_id, "work_item": work_item,
            "work_items": work_items[:50], "states": states,
            "rule": ("each state is shown only from its own evidence; a later state is never "
                     "inferred from an earlier one, and implementation progress is never "
                     "inferred from session activity, acknowledgements, locks or tests")}
