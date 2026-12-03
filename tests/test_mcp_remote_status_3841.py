"""#3841 slice B: the remote team_status is a bounded board that shows who works
under whom, on what branch and at what commit; get_session_details carries the
same lineage. Nothing is cut silently: every cut says how much and where the rest is."""

from __future__ import annotations

import json

import httpx
import pytest

from ai_team_sync.mcp import remote_coordination as coord
from ai_team_sync.mcp import remote_readonly as rr
from ai_team_sync.mcp.remote_tower import BadArgument
from tests.test_mcp_remote_readonly import Recorder, _call, serve

LONG = "delegated IMPLEMENT for task 2490: " + "x" * 5000
PARENT = "19f02ec5-8189-4215-a114-a9c81e932dd5"


class Detailed(Recorder):
    def __init__(self, detail):
        super().__init__()
        self.detail = detail

    async def handle_async_request(self, request):
        if request.url.path.startswith("/api/sessions/"):
            self.requests.append(request)
            return httpx.Response(200, json=self.detail)
        return await super().handle_async_request(request)


@pytest.fixture
def ats(monkeypatch):
    monkeypatch.setattr(rr, "ATS_URL", "http://127.0.0.1:8400")
    monkeypatch.setattr(rr, "ECHO_URL", "http://127.0.0.1:8309")
    rec = Detailed({})
    monkeypatch.setattr(rr, "_inner_transport", rec)
    return rec


async def _text(name, arguments):
    async with serve() as http:
        r = await _call(http, "tools/call", {"name": name, "arguments": arguments})
    result = r.json()["result"]
    assert result["isError"] is False, result
    return result["content"][0]["text"]


async def test_team_status_shows_lineage_and_bounds_each_entry(ats):
    ats.sessions = [
        {"id": "child", "agent": "codex:delegate", "ticket_id": 2490, "ticket_role": "contributor",
         "is_delegated": True, "idle_seconds": 120, "description": LONG,
         "parent_session_id": PARENT, "branch": "fix/2490-operator-cdt-chain",
         "last_commit": "2f64d3f1f0123456789abcdef0123456789abcd", "last_commit_at": "2026-12-03T01:10:00",
         "lock_count": 8, "scope": [f"packages/p{i}.py" for i in range(12)]},
        {"id": "plain", "agent": "claude-code", "description": "short work"},
    ]
    text = await _text("team_status", {})
    # The header line is unchanged (existing readers depend on it).
    assert "- codex:delegate session child ticket #2490 (idle 2m, contributor, delegated)" in text
    assert (f"parent {PARENT} · branch fix/2490-operator-cdt-chain · "
            "last commit 2f64d3f1f012 at 2026-12-03T01:10:00 · 8 lock(s)") in text
    # The 5 KB brief becomes an excerpt that says what was cut and where it is.
    assert "x" * 300 not in text
    assert "chars: get_session_details]" in text
    assert "packages/p7.py … [+4 more: get_session_details]" in text and "packages/p8.py" not in text
    # A session without lineage gets no empty lineage line.
    plain = text[text.index("session plain"):]
    assert plain.splitlines()[1].strip() == "short work"
    assert len(text) < 2000


async def test_session_details_carries_lineage_and_a_bounded_description(ats):
    ats.detail = {"id": "child", "agent": "codex:delegate", "status": "active",
                  "parent_session_id": PARENT, "branch": "fix/2490-operator-cdt-chain",
                  "last_commit": "2f64d3f1f0123456789abcdef0123456789abcd",
                  "last_commit_at": "2026-12-03T01:10:00", "commit_count": 3,
                  "description": "y" * 9000, "completed_at": "PRIVATE-TS",
                  "last_heartbeat": "PRIVATE-HB"}
    text = await _text("get_session_details", {"session_id": "child"})
    assert f"parent_session_id: {PARENT}" in text
    assert "branch: fix/2490-operator-cdt-chain" in text
    assert "last_commit: 2f64d3f1f0123456789abcdef0123456789abcd" in text
    assert "commit_count: 3" in text
    assert "y" * 4001 not in text and "[+5000 chars: truncated for this tool]" in text
    # Fields the remote surface never showed stay hidden.
    assert "PRIVATE" not in text


async def test_a_malformed_recipient_lookup_still_refuses_plainly(monkeypatch):
    """#3841 residual (Codex 94c6590e): a 200 with a JSON array raised AttributeError."""
    monkeypatch.setattr(coord, "_sender", lambda actor: ("14daf630-1f69-4608-8616-5adc83777dfc", "cap"))

    def handler(request):
        if request.url.path.endswith("14daf630-1f69-4608-8616-5adc83777dfc"):
            return httpx.Response(200, json={"agent": "chatgpt-connector",
                                             "developer": "oauth:tower-chatgpt", "status": "active"})
        if request.url.path.startswith("/api/sessions/"):
            return httpx.Response(200, json=["not", "a", "session"])
        return httpx.Response(409, json={"detail": coord.RECIPIENT_NOT_ACTIVE})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(BadArgument) as refused:
            await coord.send_note(client, "http://127.0.0.1:8400", "oauth:tower-chatgpt",
                                  {"recipient_session_id": "6bf35b97-c984-49ad-80b1-60b8eaaff270",
                                   "kind": "coordination", "body": "x"},
                                  "70ab9fd5-a6b0-44df-805f-63cb21955170")
    detail = json.loads(str(refused.value).split(" ", 1)[1])
    assert detail["recipient_status"] == "lookup_failed" and detail["recorded"] is False
