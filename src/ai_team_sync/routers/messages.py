"""Durable messages between exact ATS sessions.

Writing, reading, and acknowledging require the actor session's capability.
An HTTP response that listed a message is not a receipt: only an explicit
acknowledgement marks it seen by the recipient agent.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
from typing import Literal
from uuid import UUID
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictInt, field_serializer, field_validator
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_team_sync import peer_identity, ticket_roles
from ai_team_sync.database import get_db
from ai_team_sync.events import broadcast_event
from ai_team_sync import external_reviewer
from ai_team_sync.models import AgentMessage, Handoff, Session
from ai_team_sync.message_lifecycle import append_delivery_event
from ai_team_sync.routers.locks import acquisition_guard, cross_account

router = APIRouter(tags=["messages"])


class MessageCreate(BaseModel):
    sender_session_id: str
    recipient_session_id: str | None = None
    ticket_id: StrictInt | None = Field(default=None, gt=0)
    body: str = Field(min_length=1, max_length=4000)


class MessageAck(BaseModel):
    recipient_session_id: str


class ExternalNote(BaseModel):
    model_config = {"extra": "forbid"}
    sender_session_id: UUID
    recipient_session_id: UUID
    request_id: UUID
    kind: Literal["coordination", "review_finding"]
    body: str = Field(min_length=1, max_length=3000)


class ExternalInbox(BaseModel):
    model_config = {"extra": "forbid"}
    session_id: UUID
    with_session_id: UUID | None = None
    box: Literal["incoming", "sent", "conversation"] = "incoming"
    pending_only: bool = False
    limit: StrictInt = Field(default=10, ge=1, le=20)


class ExternalAck(BaseModel):
    model_config = {"extra": "forbid"}
    session_id: UUID
    message_id: UUID


class MessageSurface(BaseModel):
    recipient_session_id: str
    channel: str = Field(min_length=1, max_length=80)
    surface_id: str = Field(min_length=1, max_length=100)


class MessageReaddress(BaseModel):
    sender_session_id: str
    recipient_session_id: str


class MessageResponse(BaseModel):
    id: str
    sender_session_id: str
    recipient_session_id: str | None
    original_recipient_session_id: str | None
    addressing_mode: str
    delivery_history: list[dict]
    ticket_id: int | None
    kind: str
    handoff_id: str | None
    sender_agent: str
    sender_developer: str
    recipient_agent: str
    body: str
    created_at: datetime
    acknowledged_at: datetime | None
    first_surfaced_at: datetime | None
    last_surfaced_at: datetime | None
    surface_count: int
    surfaced_recipient_session_id: str | None
    surfaced_channel: str

    model_config = {"from_attributes": True}

    @field_validator("delivery_history", mode="before")
    @classmethod
    def parse_history(cls, value):
        return json.loads(value or "[]") if isinstance(value, str) else value

    @field_serializer("body")
    def render_external_text(self, body: str) -> str:
        # Older live clients can render message bodies verbatim. Quote at the
        # HTTP boundary as well, without changing the durable replay payload.
        if external_reviewer.reviewer_identity(self.sender_agent, self.sender_developer):
            return external_reviewer.quoted_body(body)
        return body


async def _actor(session_id: str, request: Request, db: AsyncSession,
                 *, require_active: bool = True, external: bool = False) -> Session:
    session = await db.get(Session, session_id)
    if (session is None or (require_active and session.status != "active")
            or cross_account(peer_identity.peer_uid_for_request(request), session)):
        raise HTTPException(403, "Active actor session owned by caller is required")
    if external_reviewer.external_session(session) != external:
        raise HTTPException(403, "Sender capability is scoped to a different operation")
    header = external_reviewer.CAPABILITY_HEADER if external else "X-ATS-Approval-Token"
    token = request.headers.get(header, "")
    expected = session.approval_token_hash or ""
    if not token or not expected or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), expected):
        raise HTTPException(403, "Actor session capability is required")
    return session


@router.post("/external-review/messages", response_model=MessageResponse, status_code=201)
async def send_external_note(body: ExternalNote, request: Request, db: AsyncSession = Depends(get_db)):
    sender = await _actor(str(body.sender_session_id), request, db, external=True)
    if not external_reviewer.reviewer_identity(sender.agent, sender.developer):
        raise HTTPException(403, "External reviewer identity required")
    try:
        text = external_reviewer.clean_body(body.body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    target = str(body.recipient_session_id)
    if target == sender.id:
        raise HTTPException(422, "Recipient must be another session")
    request_id = str(body.request_id)
    async with acquisition_guard(db):
        existing = await db.get(AgentMessage, request_id)
        if existing:
            if (existing.sender_session_id, existing.original_recipient_session_id,
                    existing.kind, existing.body) != (sender.id, target, body.kind, text):
                raise HTTPException(409, "Request ID already used for different content")
            return existing
        recipient = await db.get(Session, target)
        if recipient is None or recipient.status != "active":
            raise HTTPException(409, "Recipient session is not active")
        row = AgentMessage(
            id=request_id, sender_session_id=sender.id, recipient_session_id=target,
            original_recipient_session_id=target, addressing_mode="session",
            ticket_id=recipient.ticket_id, kind=body.kind, sender_agent=sender.agent,
            sender_developer=sender.developer, recipient_agent=recipient.agent, body=text,
        )
        append_delivery_event(row, "assigned", target, "external_review_note")
        db.add(row)
        await db.commit()
    await db.refresh(row)
    await broadcast_event(target, "message.received", {"message_id": row.id})
    return row


@router.post("/external-review/inbox", response_model=list[MessageResponse])
async def read_external_inbox(body: ExternalInbox, request: Request, db: AsyncSession = Depends(get_db)):
    reviewer = await _actor(str(body.session_id), request, db, external=True)
    if not external_reviewer.reviewer_identity(reviewer.agent, reviewer.developer):
        raise HTTPException(403, "External reviewer identity required")
    incoming = AgentMessage.recipient_session_id == reviewer.id
    sent = AgentMessage.sender_session_id == reviewer.id
    if body.with_session_id:
        peer = str(body.with_session_id)
        incoming = and_(incoming, AgentMessage.sender_session_id == peer)
        sent = and_(sent, AgentMessage.recipient_session_id == peer)
    filters = {"incoming": incoming, "sent": sent, "conversation": or_(incoming, sent)}
    query = select(AgentMessage).where(filters[body.box])
    if body.pending_only:
        query = query.where(AgentMessage.acknowledged_at.is_(None))
    rows = await db.execute(query.order_by(AgentMessage.created_at.desc(), AgentMessage.id.desc()).limit(body.limit))
    return rows.scalars().all()


@router.post("/messages", response_model=MessageResponse, status_code=201)
async def send_message(body: MessageCreate, request: Request,
                       db: AsyncSession = Depends(get_db)):
    sender = await _actor(body.sender_session_id, request, db)
    if bool(body.recipient_session_id) == bool(body.ticket_id):
        raise HTTPException(422, "Choose one recipient session or next session on a ticket")
    if sender.id == body.recipient_session_id:
        raise HTTPException(400, "Recipient must be another session")
    recipient = None
    if body.recipient_session_id:
        recipient = await db.get(Session, body.recipient_session_id)
        if recipient is None:
            raise HTTPException(404, "Recipient session not found")
        if recipient.status != "active":
            raise HTTPException(409, "Recipient session is not active")
    elif sender.ticket_id != body.ticket_id:
        raise HTTPException(403, "Sender must be linked to the deferred message ticket")
    row = AgentMessage(
        sender_session_id=sender.id,
        recipient_session_id=recipient.id if recipient else None,
        original_recipient_session_id=recipient.id if recipient else None,
        addressing_mode="session" if recipient else "ticket",
        ticket_id=body.ticket_id or (recipient.ticket_id if recipient else None),
        sender_agent=sender.agent, sender_developer=sender.developer,
        recipient_agent=recipient.agent if recipient else "", body=body.body,
    )
    if recipient:
        # Addressed mail keeps its exact recipient whatever that session's
        # ticket role (#3585): never rerouted to the owner, never pooled.
        append_delivery_event(row, "assigned", recipient.id, "direct_send")
    db.add(row)
    ticket_mode = not recipient
    # Ticket-mode delivery and an owner's completion are serialized by the same
    # acquisition guard (#3585), so a send never reads an owner that is midway
    # through completing.
    async with (acquisition_guard(db) if ticket_mode else contextlib.nullcontext()):
        if ticket_mode:
            # Ticket-mode mail goes to the ticket's live owner now, or waits in
            # the pool for the next owner. Contributors and reviewers never get it.
            recipient = await ticket_roles.route_ticket_message(db, row, sender)
        await db.commit()
    if ticket_mode and await ticket_roles.reconcile_ticket_mail(
            db, row.ticket_id, sender.creator_uid):
        # The owner this send read completed (or lost ownership) before the
        # send committed: the message moved to the live owner or the pool.
        await db.commit()
    await db.refresh(row)
    if ticket_mode:
        recipient = await db.get(Session, row.recipient_session_id) \
            if row.recipient_session_id else None
    if recipient:
        await broadcast_event(recipient.id, "message.received", {"message_id": row.id})
    return row


@router.post("/messages/{message_id}/readdress", response_model=MessageResponse)
async def readdress_message(message_id: str, body: MessageReaddress, request: Request,
                            db: AsyncSession = Depends(get_db)):
    """The original sender may move one unread direct message after turnover.

    A new recipient cannot adopt an old inbox by naming its session ID. The
    sender's exact session capability authorizes the change, even if that
    sender session has since completed but its capability remains available.
    """
    await _actor(body.sender_session_id, request, db, require_active=False)
    row = await db.get(AgentMessage, message_id)
    if row is None or row.sender_session_id != body.sender_session_id:
        raise HTTPException(404, "Message not found in this session outbox")
    if row.addressing_mode != "session" or row.acknowledged_at is not None:
        raise HTTPException(409, "Only an unread direct message can be readdressed")
    old_id = row.recipient_session_id
    old = await db.get(Session, old_id) if old_id else None
    if old is None or old.status != "completed":
        raise HTTPException(409, "Original recipient must have ended")
    recipient = await db.get(Session, body.recipient_session_id)
    if recipient is None or recipient.status != "active":
        raise HTTPException(409, "New recipient must be active")
    if recipient.id in (old_id, body.sender_session_id):
        raise HTTPException(400, "New recipient must be another session")
    if (old.creator_uid is None or old.creator_uid != recipient.creator_uid
            or old.developer != recipient.developer
            or old.ticket_id != recipient.ticket_id
            or (old.repo_root or "") != (recipient.repo_root or "")
            or old.agent.split(":", 1)[0] != recipient.agent.split(":", 1)[0]):
        raise HTTPException(403, "New recipient does not match the ended recipient context")
    moved = await db.execute(update(AgentMessage).where(
        AgentMessage.id == message_id,
        AgentMessage.recipient_session_id == old_id,
        AgentMessage.acknowledged_at.is_(None),
    ).values(recipient_session_id=recipient.id, recipient_agent=recipient.agent)
      .execution_options(synchronize_session=False))
    if not moved.rowcount:
        raise HTTPException(409, "Message changed during readdress")
    if not json.loads(row.delivery_history or "[]"):
        append_delivery_event(row, "assigned", old_id, "legacy_direct_send",
                              at=row.created_at)
    row.original_recipient_session_id = row.original_recipient_session_id or old_id
    append_delivery_event(row, "released", old_id, "sender_readdress")
    append_delivery_event(row, "assigned", recipient.id, "sender_readdress")
    row.recipient_session_id = recipient.id
    row.recipient_agent = recipient.agent
    await db.commit()
    await db.refresh(row)
    await broadcast_event(recipient.id, "message.received", {"message_id": row.id})
    return row


@router.get("/tickets/{ticket_id}/handoffs")
async def ticket_handoffs(ticket_id: int, db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(Handoff).where(
        Handoff.ticket_id == ticket_id).order_by(Handoff.created_at, Handoff.id)
    )).scalars().all()
    linked = (await db.execute(select(AgentMessage).where(
        AgentMessage.handoff_id.in_([row.id for row in rows])
    ))).scalars().all() if rows else []
    messages = {message.handoff_id: message for message in linked}
    return [{"id": row.id, "ticket_id": row.ticket_id,
             "source_session_id": row.source_session_id,
             "recipient_session_id": row.recipient_session_id,
             "verdict": row.verdict, "blockers": json.loads(row.blockers),
             "next_steps": json.loads(row.next_steps),
             "artifacts": json.loads(row.artifacts),
             "message_id": messages[row.id].id if row.id in messages else None,
             "acknowledged_at": (messages[row.id].acknowledged_at
                                 if row.id in messages else None),
             "created_at": row.created_at} for row in rows]


@router.get("/sessions/{session_id}/messages", response_model=list[MessageResponse])
async def message_inbox(session_id: str, request: Request,
                        pending_only: bool = True,
                        exclude_surfaced_within_seconds: int = Query(0, ge=0, le=300),
                        limit: int = Query(20, ge=1, le=100),
                        db: AsyncSession = Depends(get_db)):
    reader = await _actor(session_id, request, db)
    # The ticket's owner (and only the owner) collects pool mail that raced its
    # own start (#3585). A contributor's or reviewer's read claims nothing.
    # The claim runs under the acquisition guard, re-reading the owner's own
    # row there, so it cannot land after a concurrent completion released mail.
    if reader.ticket_role == ticket_roles.OWNER and reader.ticket_id is not None:
        async with acquisition_guard(db):
            await db.refresh(reader, ["status", "ticket_role"])
            if await ticket_roles.claim_pool(db, reader):
                await db.commit()
            else:
                await db.rollback()  # release the writer lock now, not at teardown
    query = select(AgentMessage).where(AgentMessage.recipient_session_id == session_id)
    if pending_only:
        query = query.where(AgentMessage.acknowledged_at.is_(None))
    if exclude_surfaced_within_seconds:
        cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=exclude_surfaced_within_seconds)
        query = query.where(
            (AgentMessage.last_surfaced_at.is_(None))
            | (AgentMessage.last_surfaced_at < cutoff))
    rows = (await db.execute(query.order_by(AgentMessage.created_at, AgentMessage.id)
                             .limit(limit))).scalars().all()
    return rows


@router.post("/messages/{message_id}/surface", response_model=MessageResponse)
async def surface_message(message_id: str, body: MessageSurface, request: Request,
                          db: AsyncSession = Depends(get_db)):
    """Record rendering into a recipient turn without acknowledging receipt.

    ``surface_id`` identifies one hook invocation. Retrying that invocation is
    idempotent, while a later prompt records another attempt. Messages survive
    a crash between rendering and this write and are surfaced again later.
    """
    await _actor(body.recipient_session_id, request, db)
    row = await db.get(AgentMessage, message_id)
    if row is None or row.recipient_session_id != body.recipient_session_id:
        raise HTTPException(404, "Message not found in this session inbox")
    if row.last_surface_id != body.surface_id:
        now = datetime.now(timezone.utc)
        surfaced = await db.execute(update(AgentMessage).where(
            AgentMessage.id == message_id,
            AgentMessage.recipient_session_id == body.recipient_session_id,
            AgentMessage.last_surface_id != body.surface_id,
        ).values(
            first_surfaced_at=func.coalesce(AgentMessage.first_surfaced_at, now),
            last_surfaced_at=now,
            surface_count=AgentMessage.surface_count + 1,
            surfaced_recipient_session_id=body.recipient_session_id,
            surfaced_channel=body.channel,
            last_surface_id=body.surface_id,
        ).execution_options(synchronize_session=False))
        if surfaced.rowcount:
            await db.commit()
            await db.refresh(row)
    return row


@router.post("/messages/{message_id}/acknowledge", response_model=MessageResponse)
async def acknowledge_message(message_id: str, body: MessageAck, request: Request,
                              db: AsyncSession = Depends(get_db)):
    await _actor(body.recipient_session_id, request, db)
    return await _acknowledge_inbox(db, message_id, body.recipient_session_id)


@router.post("/external-review/acknowledge")
async def acknowledge_external_note(body: ExternalAck, request: Request, db: AsyncSession = Depends(get_db)):
    reviewer = await _actor(str(body.session_id), request, db, external=True)
    if not external_reviewer.reviewer_identity(reviewer.agent, reviewer.developer):
        raise HTTPException(403, "External reviewer identity required")
    row = await _acknowledge_inbox(db, str(body.message_id), reviewer.id)
    return {"id": row.id, "acknowledged_at": row.acknowledged_at}


async def _acknowledge_inbox(db: AsyncSession, message_id: str, recipient_session_id: str) -> AgentMessage:
    row = await db.get(AgentMessage, message_id)
    if row is None or row.recipient_session_id != recipient_session_id:
        raise HTTPException(404, "Message not found in this session inbox")
    if row.acknowledged_at is None:
        acked = await db.execute(update(AgentMessage).where(
            AgentMessage.id == message_id,
            AgentMessage.recipient_session_id == recipient_session_id,
            AgentMessage.acknowledged_at.is_(None),
        ).values(acknowledged_at=datetime.now(timezone.utc))
          .execution_options(synchronize_session=False))
        if not acked.rowcount:
            raise HTTPException(409, "Message changed before acknowledgement")
        await db.commit()
        await db.refresh(row)
    return row


@router.get("/messages/{message_id}", response_model=MessageResponse)
async def message_status(message_id: str, sender_session_id: str, request: Request,
                         db: AsyncSession = Depends(get_db)):
    await _actor(sender_session_id, request, db, require_active=False)
    row = await db.get(AgentMessage, message_id)
    if row is None or row.sender_session_id != sender_session_id:
        raise HTTPException(404, "Message not found in this session outbox")
    return row
