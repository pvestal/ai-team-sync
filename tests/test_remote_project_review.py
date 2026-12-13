"""External MCP contract for project creative and production reads."""

from __future__ import annotations

import base64
import hashlib
import json

import httpx
import pytest

from ai_team_sync.mcp import remote_readonly as rr
from tests.test_mcp_remote_readonly import HDRS, _call, serve

SEARCH = "search_project_records"
GET = "get_project_record"
SHOT = "5cd9b433-143e-431e-8bed-8a1f4a8c87d7"
OTHER = "8a04bf9c-79fe-47b4-b984-6c216d9f6049"
DIGEST = "a" * 64
ARGS = {"project_id": 42, "kind": "shot", "ids": [SHOT]}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def field(value, name="shot_description", role="stored_source"):
    return {"name": name, "role": role, "state": "available", "value": value,
            **({"text_sha256": sha(value)} if isinstance(value, str) else {})}


def record(id=SHOT, **changes):
    return {"kind": "shot", "id": id, "state": "available", "label": "Ashes, shot 6",
            "canon": "unclassified", "material": "authored", "revision_sha256": DIGEST,
            "source": "anime_production.shots",
            "links": [{"kind": "beat", "id": "3397", "relation": "realizes", "position": 3}],
            "fields": [], **changes}


def page(*rows, **changes):
    return {"project_id": 42, "version": 1, "records": list(rows), "next_cursor": None,
            **changes}


@pytest.fixture
def upstream(monkeypatch):
    class Echo:
        requests = []
        status = 200
        body = page(record())

        def handle(self, request):
            self.requests.append(request)
            return httpx.Response(self.status, json=self.body)

    echo = Echo()
    monkeypatch.setattr(rr, "ECHO_URL", "http://127.0.0.1:8309")
    monkeypatch.setattr(rr, "_inner_transport", httpx.MockTransport(echo.handle))
    monkeypatch.setattr(rr, "RATE_LIMITER", rr.RateLimiter())
    return echo


@pytest.fixture
def reviewer(monkeypatch):
    monkeypatch.setattr(rr, "_caller", lambda _: "oauth:tower-chatgpt")


async def tool(http, name, args):
    return (await _call(http, "tools/call", {"name": name, "arguments": args})).json()["result"]


def data(result):
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


async def test_tools_require_existing_reviewer_identity(upstream, monkeypatch):
    async with serve() as http:
        assert (await _call(http, "tools/list", headers={"Accept": HDRS["Accept"]})).status_code == 401
        assert (await tool(http, SEARCH, {"project_id": 42, "kind": "shot"}))["isError"]
        legacy = (await _call(http, "tools/list")).json()["result"]["tools"]
        assert not {SEARCH, GET} & {t["name"] for t in legacy}
        for caller in ("oauth:tower-chatgpt", "oauth:tower-claude"):
            monkeypatch.setattr(rr, "_caller", lambda _, caller=caller: caller)
            catalog = (await _call(http, "tools/list")).json()["result"]["tools"]
            project_tools = [t for t in catalog if t["name"] in (SEARCH, GET)]
            assert len(project_tools) == 2 and all(t["annotations"]["readOnlyHint"] for t in project_tools)
    assert upstream.requests == []


async def test_exact_batch_preserves_input_order_and_absence(upstream, reviewer):
    upstream.body = page(
        record(fields=[field("First line.\r\n\n Second line — with spaces.  ")]),
        {"kind": "shot", "id": OTHER, "state": "missing"},
    )
    async with serve() as http:
        result = data(await tool(http, GET, {**ARGS, "ids": [SHOT, OTHER]}))
    assert [row["state"] for row in result["records"]] == ["available", "missing"]
    item = result["records"][0]["fields"][0]
    assert item["value"] == "First line.\r\n\n Second line — with spaces.  "
    assert item["text_sha256"] == sha(item["value"])
    req, = upstream.requests
    assert req.method == "GET"
    assert req.url.path == "/api/story-bible/42/review/record"
    assert sorted(req.url.params.multi_items()) == sorted([("kind", "shot"), ("id", SHOT), ("id", OTHER)])
    assert "authorization" not in req.headers


async def test_search_passes_classification_association_and_cursor(upstream, reviewer):
    cursor_parts = ["e" * 16, 2, SHOT]
    cursor = base64.urlsafe_b64encode(json.dumps(cursor_parts, separators=(",", ":")).encode()).decode().rstrip("=")
    upstream.body = page(record(), next_cursor=cursor)
    args = {"project_id": 42, "kind": "shot", "canon": "unclassified", "material": "authored",
            "related_kind": "beat", "related_id": "3397", "limit": 1, "q": "Ashes"}
    async with serve() as http:
        result = data(await tool(http, SEARCH, args))
        next_cursor = result["next_cursor"]
        assert next_cursor == cursor
        upstream.body = page(record(OTHER))
        data(await tool(http, SEARCH, {**args, "cursor": next_cursor}))
    first, second = upstream.requests
    assert first.url.path == "/api/story-bible/42/review/search"
    assert first.url.params["related_id"] == "3397"
    assert first.url.params["material"] == "authored"
    assert second.url.params["cursor"] == next_cursor


@pytest.mark.parametrize("args", [
    {**ARGS, "ids": [SHOT, SHOT]}, {**ARGS, "ids": [SHOT, OTHER], "revision": "1"},
    {**ARGS, "field": "shot_description", "text_offset": 10},
    {**ARGS, "text_sha256": DIGEST}, {**ARGS, "ids": ["../../health"]},
    {**ARGS, "path": "/health"}, {**ARGS, "project_id": 0},
])
async def test_invalid_requests_never_reach_echo(upstream, reviewer, args):
    async with serve() as http:
        assert (await tool(http, GET, args))["isError"]
    assert upstream.requests == []


async def test_long_text_round_trip_and_revision_changed(upstream, reviewer):
    text = ("    Exact: café, 房間 and a line break\r\n" * 950) + " end  "
    upstream.body = page(record(fields=[field(text)]))
    args = {**ARGS, "field": "shot_description", "text_limit": 6000}
    combined = []
    offset = 0
    async with serve() as http:
        while offset is not None:
            call = {**args, "text_offset": offset}
            if offset:
                call["text_sha256"] = sha(text)
            payload = data(await tool(http, GET, call))
            output_field = payload["records"][0]["fields"][0]
            assert output_field["text_sha256"] == sha(text)
            assert output_field["text_page"]["offset"] == offset
            assert output_field["text_page"]["total_chars"] == len(text)
            combined.append(output_field["value"])
            offset = output_field["text_page"]["next_offset"]
        upstream.body = page(record(fields=[field(text + " changed")]))
        changed = await tool(http, GET, {**args, "text_offset": 6000, "text_sha256": sha(text)})
        assert changed["isError"] and "TEXT_REVISION_CHANGED" in changed["content"][0]["text"]
    assert "".join(combined) == text
    assert all("text_offset" not in request.url.params for request in upstream.requests)


@pytest.mark.parametrize("changes", [
    {"project_id": 24}, {"records": [record(OTHER)]},
    {"records": [record(fields=[field({"untyped": "blob"})])]},
    {"records": [record(output_path="/private/file.png")]},
    {"records": [record(fields=[{**field("wrong hash"), "text_sha256": DIGEST}])]},
])
async def test_untrusted_upstream_cannot_mix_scope_or_fields(upstream, reviewer, changes):
    upstream.body = page(record(), **changes)
    async with serve() as http:
        result = await tool(http, GET, ARGS)
    assert result["isError"]
    assert "INVALID_SOURCE_RESPONSE" in result["content"][0]["text"]
    assert "/private" not in result["content"][0]["text"]


PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(96))
ENCODED_PNG = base64.b64encode(PNG).decode()


@pytest.mark.parametrize("value", [
    "Reference: /private/photos/reference.png",
    PNG.hex(),
    "abcdefghijklmnopqrstuvwxyz" + ENCODED_PNG,
    ["data:image/png", ";base64,", ENCODED_PNG[:7], ENCODED_PNG[7:]],
    [ENCODED_PNG[i:i+6] for i in range(0, len(ENCODED_PNG), 6)],
    base64.b64encode(bytes(range(128, 152))).decode(),
])
async def test_export_guard_withholds_whole_unsafe_field(upstream, reviewer, value):
    upstream.body = page(record(fields=[field(value), field("Keep the approved angle.", "camera")]))
    async with serve() as http:
        result = data(await tool(http, GET, ARGS))
    restricted, camera = result["records"][0]["fields"]
    assert restricted["state"] == "withheld"
    assert "value" not in restricted and "text_sha256" not in restricted
    assert camera["value"] == "Keep the approved angle."


@pytest.mark.parametrize("interleaving", ["2026-12-01T10:00", "dusk"])
async def test_split_across_fields_cannot_be_reassembled(upstream, reviewer, interleaving):
    parts = [ENCODED_PNG[i:i+6] for i in range(0, len(ENCODED_PNG), 6)]
    pieces = [field(part, f"piece_{i}") for i, part in enumerate(parts)]
    pieces.insert(1, field(interleaving, "time_of_day"))
    upstream.body = page(record(fields=pieces))
    async with serve() as http:
        records = data(await tool(http, GET, ARGS))["records"]
    assert all("value" not in item and item["state"] == "withheld"
               for item in records[0]["fields"] if item["name"].startswith("piece_"))


async def test_script_review_emails_are_withheld_in_search_and_field_reads(upstream, reviewer):
    reviewer_address = "Review by synthetic.reviewer@example.test"
    row = record("script:7002", kind="review", label=reviewer_address,
                 fields=[field(reviewer_address, "reviewer", "metadata")])
    upstream.body = page(row)
    async with serve() as http:
        for name, args in (
            (SEARCH, {"project_id": 42, "kind": "review"}),
            (GET, {"project_id": 42, "kind": "review", "ids": ["script:7002"], "field": "reviewer"}),
        ):
            result = data(await tool(http, name, args))["records"][0]
            assert "label" not in result and "label" in result["withheld_metadata"]
            assert result["fields"][0]["state"] == "withheld"
            assert "value" not in result["fields"][0]


async def test_structured_fields_accept_their_retained_digest(upstream, reviewer):
    values = ["The first line.", "The next line."]
    checksum = sha(json.dumps(values, separators=(",", ":")))
    upstream.body = page(record(fields=[{**field(values, "dialogue"), "text_sha256": checksum}]))
    async with serve() as http:
        result = data(await tool(http, GET, {**ARGS, "field": "dialogue", "text_sha256": checksum}))
    assert result["records"][0]["fields"][0]["value"] == values


async def test_typed_evidence_digests_remain_available(upstream, reviewer):
    upstream.body = page(record(fields=[
        field(DIGEST, "artifact_sha256", "metadata"),
        field([DIGEST], "reference_sha256s", "metadata"),
        {"name": "source_image_sha256", "role": "metadata", "state": "missing"},
    ]))
    async with serve() as http:
        payload = data(await tool(http, GET, ARGS))
    items = payload["records"][0]["fields"]
    assert items[0]["value"] == DIGEST and items[1]["value"] == [DIGEST]
    assert items[2]["state"] == "missing"


async def test_h3_native_revision_and_continuation_identifiers(upstream, reviewer):
    draft = "clip_162d88544baa45e0b737f902"
    previous = "audit_3791_forest_continuation"
    upstream.body = page(record(draft, kind="h3", native_revision="1",
                                fields=[field([DIGEST], "revision_content_sha256s", "metadata"),
                                        field(previous, "predecessor_draft", "metadata"),
                                        field([draft], "successors_waiting_for_this_draft", "metadata"),
                                        field("author@example.test", "author", "metadata")],
                                links=[{"kind": "h3", "id": previous, "relation": "continues"}]))
    async with serve() as http:
        result = data(await tool(http, GET, {"project_id": 42, "kind": "h3",
                                           "ids": [draft], "revision": "1"}))["records"][0]
    assert result["native_revision"] == "1" and result["links"][0]["id"] == previous
    items = {item["name"]: item for item in result["fields"]}
    assert items["predecessor_draft"]["value"] == previous
    assert items["successors_waiting_for_this_draft"]["value"] == [draft]
    assert items["author"]["state"] == "withheld" and "value" not in items["author"]


async def test_missing_related_anchor_does_not_masquerade_as_a_result(upstream, reviewer):
    upstream.body = page(related_state="missing")
    args = {"project_id": 42, "kind": "shot", "related_kind": "beat", "related_id": "3397"}
    async with serve() as http:
        missing = data(await tool(http, SEARCH, args))
        assert missing["records"] == [] and missing["related_state"] == "missing"
        assert (await tool(http, SEARCH, {"project_id": 42, "kind": "shot"}))["isError"]


async def test_partial_reply_and_opaque_cursor_are_refused(upstream, reviewer):
    async with serve() as http:
        upstream.status = 206
        assert (await tool(http, GET, ARGS))["isError"]
        upstream.status = 200
        upstream.body = page(record(), next_cursor=ENCODED_PNG.rstrip("="))
        assert (await tool(http, SEARCH, {"project_id": 42, "kind": "shot"}))["isError"]


async def test_stored_compiled_executed_and_machine_fields_are_distinct(upstream, reviewer):
    roles = ["stored_source", "compiled_instruction", "executed_instruction", "machine_interpretation"]
    upstream.body = page(record(fields=[field("Raw source " + str(i), "prompt_" + str(i), role)
                                       for i, role in enumerate(roles)]))
    async with serve() as http:
        items = data(await tool(http, GET, ARGS))["records"][0]["fields"]
    assert [f["role"] for f in items] == roles


async def test_only_two_new_echo_reads_are_allowed():
    target = "http://127.0.0.1:8309/api/story-bible/42/review/"
    for suffix in ("record", "search"):
        assert rr.upstream_allowed("GET", httpx.URL(target + suffix))
        assert not rr.upstream_allowed("POST", httpx.URL(target + suffix))
    assert not rr.upstream_allowed("GET", httpx.URL(target + "render"))
