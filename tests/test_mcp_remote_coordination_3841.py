"""#3841 slice A: an engineering note to a session that cannot receive it is refused
explicitly (never a generic upstream error, never rerouted); message rows say which
delivery state they are in; ats_version reports when the process really started."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time

import httpx
import pytest

from ai_team_sync.mcp import remote_controls as rc
from ai_team_sync.mcp import remote_coordination as coord
from ai_team_sync.mcp import remote_readonly as rr
from ai_team_sync.mcp.remote_tower import BadArgument

BASE = "http://127.0.0.1:8400"
ACTOR = "oauth:tower-chatgpt"
SENDER = "14daf630-1f69-4608-8616-5adc83777dfc"
TARGET = "6bf35b97-c984-49ad-80b1-60b8eaaff270"
REQUEST = "70ab9fd5-a6b0-44df-805f-63cb21955170"
SECRET = "k" * 48
ARGS = {"recipient_session_id": TARGET, "kind": "coordination", "body": "please take #3791"}
# What get_session_details already shows a remote reviewer (remote_readonly._session_details).
SESSION_DETAIL_FIELDS = {"id", "agent", "developer", "status", "ticket_id", "ticket_role",
                         "is_delegated", "is_stale", "idle_seconds", "branch", "repo_root",
                         "description", "scope", "lock_count", "decision_count", "started_at",
                         "summary"}


class Ats(httpx.AsyncBaseTransport):
    """The ATS routes a note touches, with a scripted answer for the message POST."""

    def __init__(self, post_status=201, post_json=None, target=None, target_status=200):
        self.post_status, self.post_json, self.target = post_status, post_json, target
        self.target_status = target_status
        self.requests: list[tuple[str, str]] = []

    async def handle_async_request(self, request):
        self.requests.append((request.method, request.url.path))
        if request.url.path == f"/api/sessions/{SENDER}":
            return httpx.Response(200, json={"agent": "chatgpt-connector", "developer": ACTOR,
                                             "status": "active"})
        if request.url.path == f"/api/sessions/{TARGET}":
            if self.target is None:
                return httpx.Response(404, json={"detail": "Session not found"})
            return httpx.Response(self.target_status, json=self.target)
        if request.url.path == "/api/external-review/messages":
            body = json.loads(request.content)
            answer = self.post_json if self.post_json is not None else {
                "id": body["request_id"], "acknowledged_at": None, "first_surfaced_at": None,
                "surface_count": 0}
            return httpx.Response(self.post_status, json=answer)
        if request.url.path == "/api/external-review/inbox":
            return httpx.Response(200, json=self.post_json or [])
        return httpx.Response(200, json={"component": "ats-rest", "commit": "x"})


@pytest.fixture(autouse=True)
def sender(monkeypatch):
    monkeypatch.setattr(coord, "_sender", lambda actor: (SENDER, "test-sender-capability"))


async def send(ats: Ats):
    async with httpx.AsyncClient(transport=ats) as client:
        return await coord.send_note(client, BASE, ACTOR, dict(ARGS), REQUEST)


def posts(ats: Ats) -> list[str]:
    return [path for method, path in ats.requests if method == "POST"]


async def test_completed_recipient_is_refused_explicitly_and_never_rerouted():
    ats = Ats(post_status=409, post_json={"detail": coord.RECIPIENT_NOT_ACTIVE}, target={
        "status": "completed", "agent": "claude-code:832a4577", "ticket_id": 3791,
        "ticket_role": "owner", "ticket_owner_session_id": None, "is_stale": False,
        "idle_seconds": 7200.0, "completed_at": "2026-12-01T22:00:00",
        "last_heartbeat": "2026-12-01T21:59:00", "description": "PRIVATE description",
        "scope": ["PRIVATE/scope/**"]})
    with pytest.raises(BadArgument) as refused:
        await send(ats)
    text = str(refused.value)
    assert text.startswith("RECIPIENT_UNAVAILABLE ")
    detail = json.loads(text.split(" ", 1)[1])
    assert detail["recipient_session_id"] == TARGET
    assert detail["recipient_status"] == "completed" and detail["ticket_id"] == 3791
    assert detail["recorded"] is False and detail["rerouted"] is False
    assert "PRIVATE" not in text  # only the bounded identity fields, never description/scope
    # Review r1 (I2): nothing get_session_details does not already show this client.
    session_fields = {k for k in detail if k not in ("recipient_session_id", "recorded",
                                                     "rerouted", "next", "recipient_status")}
    assert session_fields <= SESSION_DETAIL_FIELDS
    assert "completed_at" not in text and "last_heartbeat" not in text
    assert "ticket_owner_session_id" not in text
    # Exactly one message POST, addressed to the named session: nothing went anywhere else.
    assert posts(ats) == ["/api/external-review/messages"]


@pytest.mark.parametrize("status", [500, 503])
async def test_failed_recipient_lookup_keeps_the_refusal(status):
    """Review r1 (C1): ATS already refused the note; a failing context lookup must not
    turn that into a generic upstream error."""
    ats = Ats(post_status=409, post_json={"detail": coord.RECIPIENT_NOT_ACTIVE},
              target={"detail": "unavailable"}, target_status=status)
    with pytest.raises(BadArgument) as refused:
        await send(ats)
    detail = json.loads(str(refused.value).split(" ", 1)[1])
    assert str(refused.value).startswith("RECIPIENT_UNAVAILABLE ")
    assert detail["recipient_status"] == "lookup_failed" and detail["recorded"] is False
    assert posts(ats) == ["/api/external-review/messages"]


async def test_unknown_recipient_is_reported_as_no_such_session():
    ats = Ats(post_status=409, post_json={"detail": coord.RECIPIENT_NOT_ACTIVE}, target=None)
    with pytest.raises(BadArgument) as refused:
        await send(ats)
    detail = json.loads(str(refused.value).split(" ", 1)[1])
    assert detail["recipient_status"] == "no_such_session" and detail["recorded"] is False
    assert posts(ats) == ["/api/external-review/messages"]


async def test_reused_request_id_is_a_named_conflict():
    ats = Ats(post_status=409, post_json={"detail": coord.REQUEST_ID_REUSED})
    with pytest.raises(BadArgument) as refused:
        await send(ats)
    assert str(refused.value).startswith("REQUEST_ID_CONFLICT ")
    assert ("GET", f"/api/sessions/{TARGET}") not in ats.requests


async def test_other_upstream_failures_stay_upstream_errors():
    ats = Ats(post_status=500, post_json={"detail": "boom"})
    with pytest.raises(httpx.HTTPStatusError):
        await send(ats)


async def test_first_send_is_only_submitted():
    receipt = json.loads((await send(Ats()))[0].text)
    assert receipt["outcome"] == "recorded" and receipt["delivery_state"] == "submitted"
    assert "accepted" in receipt["delivery_states"]["not_implied"]
    # Review r1 (C2): the label states what ATS stored, not what anyone has seen.
    assert "no surfacing record" in receipt["delivery_states"]["submitted"]
    assert "not yet shown" not in json.dumps(receipt)


async def test_exact_retry_reports_the_stored_delivery_state():
    ats = Ats(post_json={"id": REQUEST, "acknowledged_at": "2026-12-02T22:30:00",
                         "first_surfaced_at": "2026-12-02T22:29:00", "surface_count": 1})
    receipt = json.loads((await send(ats))[0].text)
    assert receipt["delivery_state"] == "acknowledged"


@pytest.mark.parametrize("row,state", [
    ({}, "submitted"),
    ({"surface_count": 0, "first_surfaced_at": None}, "submitted"),
    ({"surface_count": 2, "first_surfaced_at": "2026-12-02T22:29:00"}, "surfaced"),
    ({"surface_count": 0, "first_surfaced_at": "2026-12-02T22:29:00"}, "surfaced"),
    ({"surface_count": 1, "acknowledged_at": "2026-12-02T22:30:00"}, "acknowledged"),
])
def test_delivery_state_labels(row, state):
    assert coord.delivery_state(row) == state


async def test_inbox_rows_carry_their_delivery_state():
    rows = [{"id": TARGET, "body": "hello", "acknowledged_at": None, "first_surfaced_at": None,
             "surface_count": 0},
            {"id": REQUEST, "body": "seen", "acknowledged_at": None,
             "first_surfaced_at": "2026-12-02T22:29:00", "surface_count": 1}]
    async with httpx.AsyncClient(transport=Ats(post_json=rows)) as client:
        payload = json.loads((await coord.read_inbox(client, BASE, ACTOR, {"box": "sent"}))[0].text)
    assert [m["delivery_state"] for m in payload["messages"]] == ["submitted", "surfaced"]
    assert set(payload["delivery_states"]) >= {"submitted", "surfaced", "acknowledged"}


# ---- end to end through the MCP layer: error text, isError and the audit entry ----------

@contextlib.asynccontextmanager
async def serve(monkeypatch, tmp_path, ats: Ats):
    monkeypatch.setattr(rr, "ATS_URL", BASE)
    monkeypatch.setattr(rr, "_inner_transport", ats)
    monkeypatch.setattr(rr, "WRITE_RATE_LIMITER", rc.RateLimiter(per_minute={"write": 6}))
    monkeypatch.setattr(rr, "RATE_LIMITER", rc.RateLimiter(per_minute={"call": 1000, "db": 1000}))
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(rr, "AUDIT", rc.AuditLog(audit))
    app = rr.build_app({ACTOR: SECRET})
    async with app.manager.run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8402") as c:
            yield c, audit


async def call(c, name, arguments):
    r = await c.post("/mcp", headers={"Authorization": f"Bearer {SECRET}",
                                      "Accept": "application/json, text/event-stream",
                                      "Content-Type": "application/json"},
                     content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": name, "arguments": arguments}}))
    return r.json()["result"]


async def test_mcp_caller_sees_recipient_unavailable_not_a_generic_failure(monkeypatch, tmp_path):
    ats = Ats(post_status=409, post_json={"detail": coord.RECIPIENT_NOT_ACTIVE},
              target={"status": "completed", "agent": "claude-code:x", "ticket_id": 3791})
    async with serve(monkeypatch, tmp_path, ats) as (c, audit):
        result = await call(c, "send_engineering_note", {**ARGS, "request_id": REQUEST})
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "RECIPIENT_UNAVAILABLE" in text and "Upstream request failed" not in text
    entry = json.loads(audit.read_text().splitlines()[-1])
    assert entry["tool"] == "send_engineering_note" and entry["outcome"] == "bad_argument"
    assert entry["target"] == TARGET and "please take" not in audit.read_text()


async def test_mcp_refusal_survives_a_failed_lookup(monkeypatch, tmp_path):
    ats = Ats(post_status=409, post_json={"detail": coord.RECIPIENT_NOT_ACTIVE},
              target={"detail": "unavailable"}, target_status=503)
    async with serve(monkeypatch, tmp_path, ats) as (c, audit):
        result = await call(c, "send_engineering_note", {**ARGS, "request_id": REQUEST})
    text = result["content"][0]["text"]
    assert result["isError"] is True
    assert "RECIPIENT_UNAVAILABLE" in text and "lookup_failed" in text
    assert "Upstream request failed" not in text


async def test_mcp_caller_sees_submitted_on_success(monkeypatch, tmp_path):
    async with serve(monkeypatch, tmp_path, Ats()) as (c, audit):
        result = await call(c, "send_engineering_note", {**ARGS, "request_id": REQUEST})
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"])["delivery_state"] == "submitted"


# ---- ats_version start time ------------------------------------------------------------

def test_process_start_is_the_process_not_the_first_import():
    """Import build_info 1.5 s after the interpreter started: the reported start must
    be the interpreter's start, not the import (the remote MCP imports it lazily)."""
    code = ("import time; t0 = time.time(); time.sleep(1.5); "
            "from ai_team_sync import build_info as b; "
            "print(t0, b._PROCESS_STARTED, time.time())")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout.split()
    t0, started, imported = map(float, out)
    assert started <= t0 + 0.5, (t0, started)          # before the sleep, i.e. at launch
    assert imported - started >= 1.4                    # well before the import
    assert abs(started - time.time()) < 60
