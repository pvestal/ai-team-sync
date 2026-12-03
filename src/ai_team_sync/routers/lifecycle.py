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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync import external_reviewer
from ai_team_sync import lifecycle as lc
from ai_team_sync.database import get_db
from ai_team_sync.models import (AgentMessage, CommitRecord, Decision, Delegation,
                                 ServiceRestart, Session)

router = APIRouter(prefix="/tickets", tags=["lifecycle"])

ECHO_URL = os.environ.get("ECHO_BRAIN_URL", "http://localhost:8309")
_SCAN = 200  # newest rows read per source; each state then shows at most MAX_ENTRIES_PER_STATE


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
        ruling = lc.find_ruling(await _ticket_envelope(ticket_id), str(body.operator_ruling_id))
        if ruling is None:
            _refuse(403, "no_operator_ruling",
                    f"Echo holds no operator ruling {body.operator_ruling_id} on ticket #{ticket_id}")
        if str(ruling.get("authority") or "") != "operator" or ruling.get("prohibition") is True:
            _refuse(403, "no_operator_ruling",
                    f"ruling {body.operator_ruling_id} is not an operator grant "
                    f"(authority {ruling.get('authority')!r}, prohibition {ruling.get('prohibition')!r})")
        payload["operator_ruling"] = lc.ruling_summary(ruling)
    if state == "deployed":
        restarts = []
        for rid in body.restart_ids:
            row = await db.get(ServiceRestart, rid)
            if row is None:
                _refuse(404, "unknown_restart", f"no restart record {rid}")
            restarts.append({"id": row.id, "unit": row.unit, "at": lc.iso(row.created_at),
                             "outcome": row.outcome, "session_id": row.session_id,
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

    decision = Decision(session_id=recorder.id, ticket_id=ticket_id,
                        title=f"lifecycle {state} {body.work_item}"[:500],
                        chosen=json.dumps(payload), reasoning=payload["evidence"],
                        files="[]", record_kind=lc.RECORD_KIND)
    db.add(decision)
    await db.commit()
    await db.refresh(decision)
    return {"ticket_id": ticket_id, "state": state, "label": lc.LABELS[state],
            **lc.record_entry(decision, recorder)}


def _message_entries(rows) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {"message_submitted": [], "message_surfaced": [],
                                            "message_acknowledged": []}
    for m in rows:
        base = {"source": f"ats message {m.id}", "message_kind": m.kind,
                "sender_session_id": m.sender_session_id, "sender_agent": m.sender_agent,
                "recipient_session_id": m.recipient_session_id,
                "recipient_agent": m.recipient_agent or None}
        out["message_submitted"].append({**base, "at": lc.iso(m.created_at)})
        if m.first_surfaced_at is not None:
            out["message_surfaced"].append({**base, "at": lc.iso(m.first_surfaced_at),
                                            "surface_count": m.surface_count,
                                            "channel": m.surfaced_channel or None})
        if m.acknowledged_at is not None:
            out["message_acknowledged"].append({**base, "at": lc.iso(m.acknowledged_at),
                                                "acknowledged_by": m.recipient_session_id})
    return out


async def _review_entries(db: AsyncSession, ticket_id: int) -> list[dict[str, Any]]:
    rows = (await db.execute(
        select(Delegation).where(Delegation.parent_task == str(ticket_id),
                                 Delegation.mode == "VERIFY",
                                 Delegation.effective_verdict != "")
        .order_by(Delegation.created_at.desc()).limit(_SCAN))).scalars().all()
    out = []
    for d in rows:
        try:
            sv = json.loads(d.structured_verdict or "{}")
        except ValueError:
            sv = {}
        reviewed = sv.get("reviewed") if isinstance(sv, dict) else None
        child = await db.get(Session, d.child_session_id) if d.child_session_id else None
        at = (child.completed_at if child is not None and child.completed_at else None) or d.closed_at
        entry = {"source": f"ats VERIFY delegation {d.id}", "at": lc.iso(at),
                 "verdict": d.effective_verdict, "reviewer_worker": d.delegated_worker,
                 "reviewer_session_id": d.child_session_id,
                 "requested_by_session_id": d.parent_session_id, "delegation_state": d.state}
        if isinstance(reviewed, dict):
            entry["revisions"] = [{"repo": str(reviewed.get("repo") or ""),
                                   "commit": str(reviewed.get("head_sha") or ""),
                                   "base": str(reviewed.get("base_sha") or "")}]
        out.append(entry)
    return out


@router.get("/{ticket_id}/lifecycle")
async def ticket_lifecycle(ticket_id: int, work_item: str | None = Query(None, max_length=80),
                           db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    if work_item is not None and not lc.WORK_ITEM.match(work_item):
        _refuse(422, "bad_work_item", "work_item must be a lowercase slug")
    found: dict[str, list[dict[str, Any]]] = {k: [] for k in lc.STATE_KEYS}
    records = (await db.execute(
        select(Decision).where(Decision.ticket_id == ticket_id,
                               Decision.record_kind == lc.RECORD_KIND)
        .order_by(Decision.created_at.desc()).limit(_SCAN))).scalars().all()
    work_items: set[str] = set()
    for d in records:
        try:
            payload = json.loads(d.chosen or "{}")
        except ValueError:
            continue
        state, item = payload.get("state"), payload.get("work_item")
        if state not in lc.RECORDED_STATES:
            continue
        work_items.add(str(item))
        if work_item and item != work_item:
            continue
        found[state].append(lc.record_entry(d, await db.get(Session, d.session_id)))
    messages = (await db.execute(
        select(AgentMessage).where(AgentMessage.ticket_id == ticket_id)
        .order_by(AgentMessage.created_at.desc()).limit(_SCAN))).scalars().all()
    for k, entries in _message_entries(messages).items():
        found[k] = entries
    found["review_completed"] = await _review_entries(db, ticket_id)
    states = []
    for key, label in lc.STATES:
        entries = sorted(found[key], key=lambda e: e.get("at") or "", reverse=True)
        states.append({
            "state": key, "label": label,
            "source_kind": ("ats_messages" if key.startswith("message_")
                            else "ats_verify_delegations" if key == "review_completed"
                            else "lifecycle_records"),
            "scope": "ticket" if key in lc.DERIVED_STATES else (work_item or "all work items"),
            "count": len(entries), "entries": entries[:lc.MAX_ENTRIES_PER_STATE],
            "recorded": bool(entries)})
    return {"ticket_id": ticket_id, "work_item": work_item,
            "work_items": sorted(work_items), "states": states,
            "rule": ("each state is shown only from its own evidence; a later state is never "
                     "inferred from an earlier one, and implementation progress is never "
                     "inferred from session activity, acknowledgements, locks or tests")}
