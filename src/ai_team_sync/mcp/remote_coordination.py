"""Write bounded external-review notes through the existing ATS message API."""

import json
import os
from pathlib import Path
import re
import stat
import uuid

from mcp.types import TextContent, Tool, ToolAnnotations

from ai_team_sync.external_reviewer import (
    ACK_PATH, CAPABILITY_HEADER, INBOX_PATH, MESSAGE_PATH, REVIEWERS, TOKEN_PREFIX,
)
from .remote_tower import BadArgument, _tool, scrub

TOOL = Tool(
    name="send_engineering_note",
    description="Send an attributable engineering coordination note or review finding to an active ATS session.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                idempotentHint=True, openWorldHint=False),
    inputSchema={
        "type": "object", "additionalProperties": False,
        "required": ["recipient_session_id", "request_id", "kind", "body"],
        "properties": {
            "recipient_session_id": {"type": "string", "format": "uuid", "maxLength": 36},
            "request_id": {"type": "string", "format": "uuid", "maxLength": 36,
                           "description": "Reuse this ID for an exact retry."},
            "kind": {"type": "string", "enum": ["coordination", "review_finding"]},
            "body": {"type": "string", "minLength": 1, "maxLength": 3000},
        },
    },
)
INBOX_TOOL = _tool(
    "engineering_messages",
    "Read your own ATS inbox, sent notes with delivery status, or conversation history.",
    {
        "box": {"type": "string", "enum": ["incoming", "sent", "conversation"]},
        "with_session_id": {"type": "string", "format": "uuid", "maxLength": 36},
        "pending_only": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
    },
)
ACK_TOOL = Tool(
    name="acknowledge_engineering_message",
    description="Acknowledge one message in your authenticated ATS inbox.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                idempotentHint=True, openWorldHint=False),
    inputSchema={"type": "object", "additionalProperties": False, "required": ["message_id"],
                 "properties": {"message_id": {"type": "string", "format": "uuid", "maxLength": 36}}},
)


def _sender(actor: str) -> tuple[str, str]:
    state = Path(os.environ.get("ATS_STATE_DIR") or Path.home() / ".local/state/ats-mcp-remote")
    name = REVIEWERS[actor].removesuffix("-connector") + "-ats-sender.json"
    with os.fdopen(os.open(state / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("External ATS sender credential must be a private regular file")
        record = json.loads(stream.read(2048))
    token = record["token"]
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or not 32 <= len(token) <= 128 \
            or not token.isascii() or not token.isprintable():
        raise ValueError("Invalid external ATS sender capability")
    return str(uuid.UUID(record["session_id"])), token


async def _bound_sender(client, base: str, actor: str) -> tuple[str, str]:
    sender, token = _sender(actor)
    identity = await client.get(f"{base}/api/sessions/{sender}")
    identity.raise_for_status()
    row = identity.json()
    if (row.get("agent"), row.get("developer"), row.get("status")) != (REVIEWERS[actor], actor, "active"):
        raise PermissionError("Configured ATS sender does not match this external reviewer")
    return sender, token


# The two 409 details ATS's external-note route raises (routers/messages.py).
RECIPIENT_NOT_ACTIVE = "Recipient session is not active"
REQUEST_ID_REUSED = "Request ID already used for different content"
# Only fields get_session_details already shows the same client (review r1, I2): the
# refusal must not widen what a remote reviewer can read about a session.
_RECIPIENT_FIELDS = ("status", "agent", "ticket_id", "ticket_role", "is_stale", "idle_seconds")

# #3841: what each delivery_state proves, and what none of them proves.
# Each label states what ATS has STORED, not what a reader has seen (review r1, C2):
# reading a note through this connector returns its body without writing a record.
DELIVERY_STATES = {
    "submitted": "recorded in ATS; ATS holds no surfacing record for it yet",
    "surfaced": "ATS recorded it surfaced into the recipient session (surface_count times)",
    "acknowledged": "ATS recorded the recipient's acknowledgement (acknowledged_at)",
    "not_implied": "none of these means the recipient accepted the work or did it",
}


def delivery_state(row: dict) -> str:
    """submitted / surfaced / acknowledged, from the message row ATS stores."""
    if row.get("acknowledged_at"):
        return "acknowledged"
    if row.get("first_surfaced_at") or (row.get("surface_count") or 0) > 0:
        return "surfaced"
    return "submitted"


def _detail(response) -> str:
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 -- a non-JSON 409 is just "unknown"
        return ""
    return detail if isinstance(detail, str) else ""


async def _recipient_state(client, base: str, target: str) -> dict:
    """What ATS records about an addressed session that cannot receive a note.

    ATS has already refused the note; this lookup only adds context, so its own
    failure must never turn that definite refusal into a generic upstream error
    (review r1, C1).
    """
    try:
        response = await client.get(f"{base}/api/sessions/{target}")
        if response.status_code == 404:
            return {"recipient_status": "no_such_session"}
        response.raise_for_status()
        row = response.json()
        if not isinstance(row, dict):  # #3841 residual: not the declared SessionResponse
            return {"recipient_status": "lookup_failed"}
    except Exception:  # noqa: BLE001 -- context lookup only; the refusal stands
        return {"recipient_status": "lookup_failed"}
    state = {key: row.get(key) for key in _RECIPIENT_FIELDS if row.get(key) is not None}
    state["recipient_status"] = state.pop("status", "unknown")
    return state


async def send_note(client, base: str, actor: str, args: dict, request_id: str) -> list[TextContent]:
    target = str(uuid.UUID(args["recipient_session_id"]))
    body = args["body"].strip()
    if not body:
        raise ValueError("Engineering note is empty")
    sender, token = await _bound_sender(client, base, actor)
    response = await client.post(
        f"{base}{MESSAGE_PATH}",
        headers={CAPABILITY_HEADER: token},
        json={
            "sender_session_id": sender, "recipient_session_id": target,
            "request_id": request_id, "kind": args["kind"], "body": body,
        },
    )
    if response.status_code == 409:
        detail = _detail(response)
        if detail == RECIPIENT_NOT_ACTIVE:
            # #3841: say plainly that the addressed session cannot receive the
            # note, with what ATS knows about it. Nothing is recorded and the
            # note is never routed to any other session on the caller's behalf.
            raise BadArgument("RECIPIENT_UNAVAILABLE " + json.dumps({
                "recipient_session_id": target, **await _recipient_state(client, base, target),
                "recorded": False, "rerouted": False,
                "next": "find the current owner with team_status or tower_task, then send to that session",
            }))
        if detail == REQUEST_ID_REUSED:
            raise BadArgument("REQUEST_ID_CONFLICT " + json.dumps({
                "request_id": request_id, "recorded": False,
                "next": "this request_id already carries a different note; use a new request_id",
            }))
    response.raise_for_status()
    receipt = response.json()
    message = str(uuid.UUID(receipt["id"]))
    if message != request_id:
        raise RuntimeError("ATS message receipt does not match the request")
    return [TextContent(type="text", text=json.dumps({
        "actor": actor, "target": target, "request_id": request_id,
        "message_id": message, "outcome": "recorded",
        # An exact retry returns the stored row, which may already be surfaced
        # or acknowledged; a first send is only "submitted".
        "delivery_state": delivery_state(receipt), "delivery_states": DELIVERY_STATES,
    }))]


_INBOX_FIELDS = (
    "id", "sender_agent", "sender_developer", "sender_session_id", "recipient_agent",
    "recipient_session_id", "kind", "body", "created_at", "acknowledged_at",
    "first_surfaced_at", "last_surfaced_at", "surface_count",
)
_NOTE_URL = re.compile(r"https?://[^\s<>\x22]+", re.IGNORECASE)
_REPO_URL = re.compile(
    r"https://github\.com/pvestal/(?:anime-studio|ai-team-sync|tower-echo-brain)"
    r"(?:/(?:commit|pull|issues)/[0-9a-f]+)?/?"
)


def _external_body(body: str) -> str:
    text = scrub(body)
    return _NOTE_URL.sub(lambda match: match[0] if _REPO_URL.fullmatch(match[0]) else "<link>", text)


async def read_inbox(client, base: str, actor: str, args: dict) -> list[TextContent]:
    session, token = await _bound_sender(client, base, actor)
    response = await client.post(f"{base}{INBOX_PATH}", headers={CAPABILITY_HEADER: token},
                                 json={**args, "session_id": session})
    response.raise_for_status()
    rows = [{key: row.get(key) for key in _INBOX_FIELDS} for row in response.json()]
    for row in rows:
        text = _external_body(row["body"])
        row["body"] = text[:1500]
        row["body_truncated"] = len(text) > 1500
        row["delivery_state"] = delivery_state(row)
    return [TextContent(type="text", text=json.dumps({"actor": actor, "session_id": session,
                                                     "messages": rows,
                                                     "delivery_states": DELIVERY_STATES}))]


async def acknowledge_note(client, base: str, actor: str, args: dict) -> list[TextContent]:
    message_id = str(uuid.UUID(args["message_id"]))
    session, token = await _bound_sender(client, base, actor)
    response = await client.post(f"{base}{ACK_PATH}", headers={CAPABILITY_HEADER: token},
                                 json={"message_id": message_id, "session_id": session})
    response.raise_for_status()
    receipt = response.json()
    if receipt.get("id") != message_id or not receipt.get("acknowledged_at"):
        raise RuntimeError("ATS did not confirm this acknowledgment")
    return [TextContent(type="text", text=json.dumps({
        "actor": actor, "message_id": message_id, "acknowledged_at": receipt["acknowledged_at"],
    }))]
