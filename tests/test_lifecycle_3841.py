"""#3841 slice D: a ticket's coordination lifecycle, from evidence only.

Operator ruling 2026-12-02: distinguish twelve states (assignment proposed ...
operational acceptance); every state has attributable evidence, timestamps,
responsible ownership and relevant revisions; implementation progress is never
inferred from session activity, message acknowledgement, file locks or tests;
the lifecycle is exposed through concise read-only connector tools; no
competing coordination infrastructure (records live in the decisions table).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from ai_team_sync import lifecycle as lc
from ai_team_sync.mcp import remote_readonly as rr
from ai_team_sync.models import Decision, Delegation, Session
from tests.test_collab_s1_verdicts import item, verdict
from ai_team_sync.routers import lifecycle as lifecycle_router

TICKET = 3841
ROOT = "/srv/repo-3841d"
SHA = "7323a13d1" + "0" * 31
RULING = "0f1e2d3c-4b5a-4987-8a6b-5c4d3e2f1a0b"


@pytest.fixture(autouse=True)
def _no_live_echo(monkeypatch):
    monkeypatch.setenv("ATS_EMIT_COMPLETION", "0")
    monkeypatch.setattr(lifecycle_router, "ECHO_URL", "http://127.0.0.1:9")


def auth(token):
    return {"X-ATS-Approval-Token": token}


async def _new(client, agent, *, ticket=TICKET, role="owner", scope=()):
    made = await client.post("/api/sessions", json={
        "developer": "pvestal", "agent": agent, "scope": list(scope), "repo_root": ROOT,
        "description": "work", "ticket_id": ticket, "ticket_role": role})
    assert made.status_code == 201, made.text
    return made.json()["id"], made.headers["X-ATS-Approval-Token"]


async def _record(client, sid, token, state, *, ticket=TICKET, expect=201, **extra):
    body = {"session_id": sid, "state": state, "work_item": "slice-b",
            "evidence": f"{state} evidence", **extra}
    r = await client.post(f"/api/tickets/{ticket}/lifecycle", json=body, headers=auth(token))
    assert r.status_code == expect, r.text
    return r.json()


async def _view(client, ticket=TICKET, **params):
    r = await client.get(f"/api/tickets/{ticket}/lifecycle", params=params)
    assert r.status_code == 200, r.text
    return {s["state"]: s for s in r.json()["states"]}, r.json()


async def test_twelve_states_in_order_and_nothing_recorded_by_default(client):
    states, raw = await _view(client)
    assert [s["state"] for s in raw["states"]] == list(lc.STATE_KEYS)
    assert [s["label"] for s in raw["states"]] == [
        "Assignment proposed", "Coordination message submitted", "Message surfaced",
        "Message acknowledged", "Assignment accepted", "Implementation started",
        "Implementation completed", "Independent review completed", "Release authorized",
        "Deployed", "Verified live", "Operational acceptance completed"]
    assert not any(s["recorded"] for s in states.values())


async def test_activity_locks_acks_and_commits_never_imply_progress(client):
    """The operator's rule: none of these is implementation progress."""
    owner, owner_tok = await _new(client, "claude-code:owner", scope=["src/a.py"])
    sender, sender_tok = await _new(client, "codex:sender", role="reviewer")
    note = (await client.post("/api/messages", json={
        "sender_session_id": sender, "ticket_id": TICKET, "body": "please implement"},
        headers=auth(sender_tok))).json()
    assert (await client.post(f"/api/messages/{note['id']}/surface", json={
        "recipient_session_id": owner, "surface_id": "s-1", "channel": "mcp_inbox"},
        headers=auth(owner_tok))).status_code == 200
    assert (await client.post(f"/api/messages/{note['id']}/acknowledge", json={
        "recipient_session_id": owner}, headers=auth(owner_tok))).status_code == 200
    committed = await client.post(f"/api/sessions/{owner}/commits", json={
        "session_id": owner, "commit_hash": SHA, "message": "work"}, headers=auth(owner_tok))
    assert committed.status_code in (200, 201), committed.text
    await client.post(f"/api/sessions/{owner}/heartbeat")
    states, _ = await _view(client)
    for derived in ("message_submitted", "message_surfaced", "message_acknowledged"):
        assert states[derived]["recorded"], derived
    surfaced = states["message_surfaced"]["entries"][0]
    assert surfaced["channel"] == "mcp_inbox" and surfaced["surfaced_to_session_id"] == owner
    assert states["message_acknowledged"]["entries"][0]["acknowledged_by"] == owner
    for state in ("assignment_accepted", "implementation_started", "implementation_completed",
                  "review_completed", "release_authorized", "deployed", "verified_live",
                  "operational_acceptance", "assignment_proposed"):
        assert not states[state]["recorded"], state


async def test_the_responsible_session_records_its_own_work_with_revisions(client):
    owner, tok = await _new(client, "claude-code:owner")
    await _record(client, owner, tok, "assignment_accepted")
    await _record(client, owner, tok, "implementation_started",
                  revisions=[{"repo": "ai-team-sync", "commit": "9e12b8b"}])
    await _record(client, owner, tok, "implementation_completed",
                  revisions=[{"repo": "ai-team-sync", "commit": "7323a13"}])
    states, raw = await _view(client)
    done = states["implementation_completed"]["entries"][0]
    assert done["recorded_by_session_id"] == owner and done["responsible_session_id"] == owner
    assert done["revisions"] == [{"repo": "ai-team-sync", "commit": "7323a13"}]
    assert done["at"] and done["source"].startswith("ats lifecycle record ")
    assert done["commits_recorded"] == {"7323a13": None}   # stated, not gated
    assert raw["work_items"] == ["slice-b"]
    # Another work item's records stay out of a filtered view.
    await _record(client, owner, tok, "implementation_started", work_item="slice-d",
                  revisions=[{"repo": "ai-team-sync", "commit": "7323a13"}])
    only_b, _ = await _view(client, work_item="slice-b")
    assert only_b["implementation_started"]["count"] == 1


@pytest.mark.parametrize("state,extra,status,error", [
    ("message_surfaced", {}, 422, "unknown_state"),             # read from receipts only
    ("review_completed", {}, 422, "unknown_state"),             # read from VERIFY delegations only
    ("implementation_completed", {}, 422, "revisions_required"),
    ("deployed", {"revisions": [{"repo": "r", "commit": "7323a13"}]}, 422, "restart_records_required"),
    ("release_authorized", {"revisions": [{"repo": "r", "commit": "7323a13"}]}, 422,
     "operator_ruling_required"),
    ("operational_acceptance", {}, 422, "operator_ruling_required"),
    ("assignment_proposed", {}, 422, "assignee_required"),
    ("implementation_started", {"revisions": [{"repo": "r", "commit": "not-hex"}]}, 422, "bad_revisions"),
])
async def test_a_state_without_its_evidence_is_refused(client, state, extra, status, error):
    owner, tok = await _new(client, "claude-code:owner")
    refused = await _record(client, owner, tok, state, expect=status, **extra)
    assert refused["detail"]["error"] == error


async def test_only_the_working_session_says_it_started_or_finished(client):
    owner, owner_tok = await _new(client, "claude-code:owner")
    reviewer, rev_tok = await _new(client, "codex:reviewer", role="reviewer")
    elsewhere, else_tok = await _new(client, "claude-code:other", ticket=9999)
    rev = [{"repo": "r", "commit": "7323a13"}]
    assert (await _record(client, reviewer, rev_tok, "implementation_completed", expect=409,
                          revisions=rev))["detail"]["error"] == "not_on_ticket"
    assert (await _record(client, elsewhere, else_tok, "implementation_started", expect=409,
                          revisions=rev))["detail"]["error"] == "not_on_ticket"
    assert (await _record(client, owner, owner_tok, "implementation_completed", expect=403,
                          revisions=rev, responsible_session_id=reviewer)
            )["detail"]["error"] == "not_yours"
    bad = await client.post(f"/api/tickets/{TICKET}/lifecycle", json={
        "session_id": owner, "state": "assignment_accepted", "work_item": "slice-b",
        "evidence": "x"}, headers=auth("f" * 64))
    assert bad.status_code == 403


async def test_deployed_cites_real_restart_records(client):
    owner, tok = await _new(client, "claude-code:owner")
    rev = [{"repo": "ai-team-sync", "commit": "7323a13"}]
    missing = await _record(client, owner, tok, "deployed", expect=404, revisions=rev,
                            restart_ids=["11111111-2222-4333-8444-555555555555"])
    assert missing["detail"]["error"] == "unknown_restart"
    restart = (await client.post("/api/restarts", json={
        "unit": "ats-server", "session_id": owner, "reason": "release",
        "old_pid": 1, "new_pid": 2})).json()
    await _record(client, owner, tok, "deployed", revisions=rev, restart_ids=[restart["id"]])
    states, _ = await _view(client)
    entry = states["deployed"]["entries"][0]
    assert entry["restarts"][0]["id"] == restart["id"] and entry["restarts"][0]["unit"] == "ats-server"


def _envelope(*rulings):
    return {"id": TICKET, "task_context": {"operator_rulings": {"current": list(rulings),
                                                                "history": []}}}


async def test_release_authorization_cites_an_operator_ruling_echo_holds(client, monkeypatch):
    owner, tok = await _new(client, "claude-code:owner")
    rev = [{"repo": "ai-team-sync", "commit": "7323a13"}]
    ruling = {"id": RULING, "authority": "operator", "effect": "ALLOW", "state": "current",
              "current": True, "prohibition": False, "ruling": "Release slice B at 7323a13",
              "author": {"type": "human", "name": "Patrick (operator)", "authenticated": True},
              "source": {"citation": "telegram callback 1"}, "created_at": "2026-12-03T01:50:00Z"}

    async def env_with(*rs):
        async def fake(ticket_id):
            return _envelope(*rs)
        return fake
    monkeypatch.setattr(lifecycle_router, "_ticket_envelope", await env_with())
    assert (await _record(client, owner, tok, "release_authorized", expect=403, revisions=rev,
                          operator_ruling_id=RULING))["detail"]["error"] == "no_operator_ruling"
    monkeypatch.setattr(lifecycle_router, "_ticket_envelope",
                        await env_with({**ruling, "authority": "agent"}))
    assert (await _record(client, owner, tok, "release_authorized", expect=403, revisions=rev,
                          operator_ruling_id=RULING))["detail"]["error"] == "no_operator_ruling"
    monkeypatch.setattr(lifecycle_router, "_ticket_envelope", await env_with(ruling))
    await _record(client, owner, tok, "release_authorized", revisions=rev, operator_ruling_id=RULING)
    states, _ = await _view(client)
    cited = states["release_authorized"]["entries"][0]["operator_ruling"]
    assert cited["id"] == RULING and cited["authenticated"] is True
    assert cited["citation"] == "telegram callback 1"


async def test_echo_unreachable_records_nothing(client):
    owner, tok = await _new(client, "claude-code:owner")
    refused = await _record(client, owner, tok, "operational_acceptance", expect=503,
                            operator_ruling_id=RULING)
    assert refused["detail"]["error"] == "echo_unavailable"
    states, _ = await _view(client)
    assert not states["operational_acceptance"]["recorded"]


async def test_independent_reviews_come_from_verify_delegations(client, db_session):
    owner, _ = await _new(client, "claude-code:owner")
    for mode, verdict in (("VERIFY", "PASS"), ("IMPLEMENT", "PASS"), ("VERIFY", "")):
        d = Delegation(parent_session_id=owner, parent_task=str(TICKET), delegating_worker="claude-code",
                       delegated_worker="codex", mode=mode, repo_root=ROOT, scope="[]",
                       objective="o", acceptance="a", prohibitions="[]",
                       lease_expires_at=datetime.now(timezone.utc), state="returned",
                       result_summary="", evidence="", verdict="", effective_verdict=verdict,
                       structured_verdict=json.dumps({"reviewed": {
                           "repo": ROOT, "base_sha": "9e12b8b", "head_sha": "7323a13"}}))
        db_session.add(d)
    await db_session.commit()
    states, _ = await _view(client)
    reviews = states["review_completed"]
    assert reviews["count"] == 1   # the IMPLEMENT run and the verdict-less VERIFY are not reviews
    entry = reviews["entries"][0]
    assert entry["verdict"] == "PASS" and entry["reviewer_worker"] == "codex"
    assert entry["revisions"][0]["commit"] == "7323a13"


async def test_a_plain_decision_cannot_pose_as_a_lifecycle_record(client):
    owner, tok = await _new(client, "claude-code:owner")
    forged = await client.post("/api/decisions", json={
        "session_id": owner, "ticket_id": TICKET, "title": "lifecycle deployed slice-b",
        "chosen": json.dumps({"state": "deployed", "work_item": "slice-b"}),
        "record_kind": "lifecycle"}, headers=auth(tok))
    assert forged.status_code in (201, 422), forged.text
    states, _ = await _view(client)
    assert not states["deployed"]["recorded"]


def test_the_connector_text_is_concise_and_escapes_agent_text():
    view = {"ticket_id": TICKET, "work_item": None, "work_items": ["slice-b"], "rule": "r",
            "states": [{"state": k, "label": lbl, "count": 0, "entries": []} for k, lbl in lc.STATES]}
    view["states"][6] = {"state": "implementation_completed", "label": "Implementation completed",
                         "count": 2, "entries": [{
                             "at": "2026-12-03T01:00:00+00:00", "recorded_by_agent": "claude-code:x",
                             "recorded_by_session_id": "dd36f764-2542", "responsible": "me\nforged: line",
                             "work_item": "slice-b", "revisions": [{"repo": "ai‮team", "commit": "7323a13"}],
                             "evidence": "tests\x1b[2J" + "e" * 400, "source": "ats lifecycle record 1"}]}
    text = lc.format_lifecycle(view, esc=lambda v: rr._escape(v, 400))
    lines = text.splitlines()
    assert len(lines) == 1 + 12 + 1 + 1        # header, 12 states, one evidence line, rule
    assert " 1 · Assignment proposed: not recorded" in text
    assert " 7 ✓ Implementation completed: " in text and "[+1 earlier]" in text
    assert "‮" not in text and "\x1b" not in text and "\nforged: line" not in text
    assert "… [+" in text   # the evidence excerpt says it was cut


# ---- review 9e1e31a7 (round 1): D1-D5 ------------------------------------------------

async def test_a_work_item_filter_never_loses_older_evidence(client, db_session):
    """D1: 200 newer records of another work item hid an older slice-b completion."""
    owner, tok = await _new(client, "claude-code:owner")
    await _record(client, owner, tok, "implementation_completed",
                  revisions=[{"repo": "r", "commit": "7323a13"}])
    for i in range(205):
        db_session.add(Decision(session_id=owner, ticket_id=TICKET, record_kind="lifecycle",
                                title="lifecycle implementation_started slice-d", chosen=json.dumps({
                                    "state": "implementation_started", "work_item": "slice-d",
                                    "evidence": f"e{i}", "revisions": []}), reasoning="e", files="[]"))
    await db_session.commit()
    only_b, raw = await _view(client, work_item="slice-b")
    assert only_b["implementation_completed"]["recorded"] is True
    everything, _ = await _view(client)
    assert everything["implementation_started"]["count"] == 205     # a true count
    assert len(everything["implementation_started"]["entries"]) == lc.MAX_ENTRIES_PER_STATE
    assert set(raw["work_items"]) == {"slice-b", "slice-d"}


async def test_a_surfacing_keeps_the_recipient_it_was_surfaced_to(client):
    """D1: a readdress after surfacing must not rewrite who it was surfaced to."""
    a, a_tok = await _new(client, "claude-code:alpha", role="contributor", scope=["x.py"])
    b, _ = await _new(client, "claude-code:beta", role="reviewer")
    sender, sender_tok = await _new(client, "codex:sender", role="reviewer")
    note = (await client.post("/api/messages", json={
        "sender_session_id": sender, "recipient_session_id": a,
        "body": "for alpha"}, headers=auth(sender_tok))).json()     # takes alpha's ticket
    assert (await client.post(f"/api/messages/{note['id']}/surface", json={
        "recipient_session_id": a, "surface_id": "s-a", "channel": "mcp_inbox"},
        headers=auth(a_tok))).status_code == 200
    # The surfaced-to recipient ends without acknowledging, so the sender readdresses.
    assert (await client.patch(f"/api/sessions/{a}", json={"status": "completed"},
                               headers=auth(a_tok))).status_code == 200
    moved = await client.post(f"/api/messages/{note['id']}/readdress", json={
        "sender_session_id": sender, "recipient_session_id": b}, headers=auth(sender_tok))
    assert moved.status_code == 200, moved.text
    states, _ = await _view(client)
    assert states["message_surfaced"]["entries"][0]["surfaced_to_session_id"] == a


async def test_a_review_carries_its_return_time_and_no_result_is_not_a_review(client):
    """D1 + D2: a returned verdict has its own time; NO_RESULT never counts."""
    parent, _ = await _new(client, "claude-code:owner")
    for structured in ({"verdict_code": "NO_RESULT", "reason": "nothing came back"},
                       verdict("BLOCK", item("1", severity="material_correctness",
                                             category="behavior"))):
        d = (await client.post("/api/delegations", json={
            "parent_session_id": parent, "delegated_worker": "codex", "mode": "VERIFY",
            "parent_task": str(TICKET), "acceptance": "per-item verdict"})).json()
        made = await client.post("/api/sessions", json={
            "developer": "pvestal", "agent": "codex:delegate", "scope": [],
            "delegation_id": d["id"]})
        child, child_tok = made.json()["id"], made.headers["X-ATS-Approval-Token"]
        ret = await client.post(f"/api/delegations/{d['id']}/return", json={
            "result_summary": "see verdict", "actor_session_id": child,
            "structured_verdict": structured}, headers=auth(child_tok))
        assert ret.status_code == 200, ret.text
    states, _ = await _view(client)
    review = states["review_completed"]
    assert review["count"] == 1 and review["entries"][0]["verdict"] == "BLOCK"
    entry = review["entries"][0]
    assert entry["at"] and entry["time_source"] == "returned_at"
    assert entry["requested_by_session_id"] == parent


@pytest.mark.parametrize("change,why", [
    ({"state": "history", "current": False, "effect": "BLOCK"}, "is not current"),
    ({"state": "history", "current": False}, "is not current"),
    ({"effect": "WARN"}, "is not an approval"),
    ({"effect": "BLOCK", "prohibition": True}, "is not an approval"),
])
async def test_only_a_current_operator_approval_authorizes(client, monkeypatch, change, why):
    """D3: Echo puts revoked rulings in history with prohibition=False."""
    owner, tok = await _new(client, "claude-code:owner")
    ruling = {"id": RULING, "authority": "operator", "effect": "ALLOW", "state": "current",
              "current": True, "prohibition": False, "ruling": "r",
              "author": {"name": "Patrick (operator)", "authenticated": True}, **change}
    bucket = "history" if change.get("state") == "history" else "current"

    async def env(ticket_id):
        return {"task_context": {"operator_rulings": {
            "current": [ruling] if bucket == "current" else [],
            "history": [ruling] if bucket == "history" else []}}}
    monkeypatch.setattr(lifecycle_router, "_ticket_envelope", env)
    for state in ("release_authorized", "operational_acceptance"):
        refused = await _record(client, owner, tok, state, expect=403, operator_ruling_id=RULING,
                                revisions=[{"repo": "r", "commit": "7323a13"}])
        assert why in refused["detail"]["message"]


async def test_a_failed_restart_is_not_a_deployment(client):
    owner, tok = await _new(client, "claude-code:owner")
    failed = (await client.post("/api/restarts", json={
        "unit": "ats-server", "session_id": owner, "reason": "release", "outcome": "failed"})).json()
    refused = await _record(client, owner, tok, "deployed", expect=409,
                            revisions=[{"repo": "r", "commit": "7323a13"}], restart_ids=[failed["id"]])
    assert refused["detail"]["error"] == "restart_not_completed"


async def test_a_writer_that_completed_during_the_echo_lookup_records_nothing(
        client, db_session, monkeypatch):
    owner, tok = await _new(client, "claude-code:owner")

    async def env(ticket_id):
        row = await db_session.get(Session, owner)
        row.status = "completed"
        await db_session.commit()
        return {"task_context": {"operator_rulings": {"current": [{
            "id": RULING, "authority": "operator", "effect": "ALLOW", "state": "current",
            "current": True, "prohibition": False}], "history": []}}}
    monkeypatch.setattr(lifecycle_router, "_ticket_envelope", env)
    refused = await _record(client, owner, tok, "release_authorized", expect=409,
                            operator_ruling_id=RULING, revisions=[{"repo": "r", "commit": "7323a13"}])
    assert refused["detail"]["error"] == "session_not_active"
    states, _ = await _view(client)
    assert not states["release_authorized"]["recorded"]


async def test_a_commit_with_a_trailing_newline_is_refused(client):
    owner, tok = await _new(client, "claude-code:owner")
    refused = await _record(client, owner, tok, "implementation_started", expect=422,
                            revisions=[{"repo": "r", "commit": "7defa73\n"}])
    assert refused["detail"]["error"] == "bad_revisions"


async def test_values_read_from_other_records_are_capped(client, db_session):
    """D4: a 2 MiB reviewed.repo made the response exceed the connector's byte cap."""
    owner, _ = await _new(client, "claude-code:owner")
    db_session.add(Delegation(
        parent_session_id=owner, parent_task=str(TICKET), delegating_worker="claude-code",
        delegated_worker="codex", mode="VERIFY", repo_root=ROOT, scope="[]", objective="o",
        acceptance="a", prohibitions="[]", lease_expires_at=datetime.now(timezone.utc),
        state="returned", result_summary="", evidence="", verdict="", effective_verdict="PASS",
        returned_at=datetime.now(timezone.utc),
        structured_verdict=json.dumps({"reviewed": {"repo": "r" * (2 * 1024 * 1024),
                                                    "head_sha": "7323a13"}})))
    await db_session.commit()
    r = await client.get(f"/api/tickets/{TICKET}/lifecycle")
    assert r.status_code == 200 and len(r.content) < 20_000


def test_the_text_names_who_is_responsible_for_each_derived_state():
    """D4: the surfaced line named the sender; review lines omitted the requester."""
    view = {"ticket_id": TICKET, "work_item": None, "work_items": [], "rule": "r",
            "states": [{"state": k, "label": lbl, "count": 0, "entries": []} for k, lbl in lc.STATES]}
    view["states"][2] = {"state": "message_surfaced", "label": "Message surfaced", "count": 1,
                         "entries": [{"at": "t", "sender_agent": "codex:sender",
                                      "sender_session_id": "aaaaaaaa-1", "surfaced_to_agent": "claude-code:alpha",
                                      "surfaced_to_session_id": "bbbbbbbb-2", "channel": "mcp_inbox",
                                      "source": "ats message m"}]}
    view["states"][7] = {"state": "review_completed", "label": "Independent review completed",
                         "count": 1, "entries": [{"at": "t", "verdict": "PASS", "reviewer_worker": "codex",
                                                  "reviewer_session_id": "cccccccc-3",
                                                  "requested_by_session_id": "dddddddd-4",
                                                  "source": "ats VERIFY delegation d"}]}
    text = lc.format_lifecycle(view)
    assert "to claude-code:alpha bbbbbbbb via mcp_inbox" in text
    assert "reviewer codex cccccccc for dddddddd" in text


async def test_lifecycle_records_never_crowd_out_decisions(client):
    """D5: decision history and decision counts are for decisions."""
    owner, tok = await _new(client, "claude-code:owner")
    plain = await client.post("/api/decisions", json={
        "session_id": owner, "ticket_id": TICKET, "title": "use the decisions table",
        "chosen": "reuse"}, headers=auth(tok))
    assert plain.status_code == 201, plain.text
    await _record(client, owner, tok, "assignment_accepted")
    history = (await client.get("/api/decisions", params={"ticket_id": TICKET, "limit": 1})).json()
    assert [d["title"] for d in history] == ["use the decisions table"]
    kinds = (await client.get("/api/decisions", params={"ticket_id": TICKET,
                                                         "record_kind": "lifecycle"})).json()
    assert len(kinds) == 1
    assert (await client.get(f"/api/sessions/{owner}")).json()["decision_count"] == 1



# ---- confirmation d7f7f1fa: D1, D4 (fixed without a further round, operator cap) ----

async def test_a_resurfaced_message_pairs_each_recipient_with_its_own_time(client):
    """D1: surfaced to alpha, readdressed, surfaced to beta: beta never gets alpha's time."""
    a, a_tok = await _new(client, "claude-code:alpha", role="contributor", scope=["x.py"])
    b, b_tok = await _new(client, "claude-code:beta", role="reviewer")
    sender, sender_tok = await _new(client, "codex:sender", role="reviewer")
    note = (await client.post("/api/messages", json={
        "sender_session_id": sender, "recipient_session_id": a, "body": "for alpha"},
        headers=auth(sender_tok))).json()
    first = (await client.post(f"/api/messages/{note['id']}/surface", json={
        "recipient_session_id": a, "surface_id": "s-a", "channel": "mcp_inbox"},
        headers=auth(a_tok))).json()
    assert (await client.patch(f"/api/sessions/{a}", json={"status": "completed"},
                               headers=auth(a_tok))).status_code == 200
    assert (await client.post(f"/api/messages/{note['id']}/readdress", json={
        "sender_session_id": sender, "recipient_session_id": b},
        headers=auth(sender_tok))).status_code == 200
    second = (await client.post(f"/api/messages/{note['id']}/surface", json={
        "recipient_session_id": b, "surface_id": "s-b", "channel": "codex_hook"},
        headers=auth(b_tok))).json()
    states, _ = await _view(client)
    entry = states["message_surfaced"]["entries"][0]
    assert entry["surfaced_to_session_id"] == b and entry["channel"] == "codex_hook"
    assert entry["at"].startswith(second["last_surfaced_at"][:19])
    assert entry["first_surfaced_at"].startswith(first["first_surfaced_at"][:19])
    assert entry["first_surfaced_to"].startswith("not recorded")


async def test_an_oversized_stored_restart_unit_stays_bounded(client, db_session):
    """D4: a 2 MiB restart unit copied into a deployed record must not reach the connector whole."""
    owner, tok = await _new(client, "claude-code:owner")
    restart = await client.post("/api/restarts", json={
        "unit": "ats-server", "session_id": owner, "reason": "release"})
    rid = restart.json()["id"]
    from ai_team_sync.models import ServiceRestart
    row = await db_session.get(ServiceRestart, rid)
    row.unit = "u" * (2 * 1024 * 1024)          # as Codex's probe stored it
    await db_session.commit()
    await _record(client, owner, tok, "deployed", revisions=[{"repo": "r", "commit": "7323a13"}],
                  restart_ids=[rid])
    # an older record written before the cap, carrying the whole value
    db_session.add(Decision(session_id=owner, ticket_id=TICKET, record_kind="lifecycle",
                            title="lifecycle deployed slice-old", chosen=json.dumps({
                                "state": "deployed", "work_item": "slice-old", "evidence": "e",
                                "restarts": [{"id": rid, "unit": "v" * (2 * 1024 * 1024)}]}),
                            reasoning="e", files="[]"))
    await db_session.commit()
    r = await client.get(f"/api/tickets/{TICKET}/lifecycle")
    assert r.status_code == 200 and len(r.content) < 60_000, len(r.content)
