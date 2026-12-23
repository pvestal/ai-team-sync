"""#3844: an abandoned session can be released, without touching deliberate work.

2026-12-02: #3519's owner c4d2bc5c was paused, silent since 11-16, its process
gone and its capability held by nobody. The reaper never reaps a paused session
and every status change needs the session's own capability, so the ticket could
never get a new owner. Operator ruling 2026-12-02:

- controlled operator-authorized release of an explicitly abandoned session
  (POST /api/sessions/{id}/release-abandoned, on his recorded Telegram tap);
- supplemented by conservative automatic cleanup of long-abandoned PAUSED
  sessions (settings.paused_abandonment_days, through the reaper's own path);
- deliberate pauses, historical evidence and live work are preserved;
- an abandoned session never reclaims ticket ownership by sending a heartbeat.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from ai_team_sync import ticket_roles
from ai_team_sync.abandoned_release import release_ruling
from ai_team_sync.background_tasks import auto_complete_stale_sessions
from ai_team_sync.config import settings
from ai_team_sync.mcp import server as mcp_server
from ai_team_sync.models import ScopeLock, Session
from ai_team_sync.routers import sessions as sessions_router

TICKET = 3844
ROOT = "/srv/repo-3844"
QID = "0f1e2d3c-4b5a-4987-8a6b-5c4d3e2f1a0b"
TOKEN = "ab" * 32


@pytest.fixture(autouse=True)
def _no_live_echo(monkeypatch):
    monkeypatch.setenv("ATS_EMIT_COMPLETION", "0")
    monkeypatch.setenv("ECHO_BRAIN_URL", "http://127.0.0.1:9")


def auth(token):
    return {"X-ATS-Approval-Token": token}


async def _new(client, agent, *, ticket=TICKET, role=None, scope=(), expect=201):
    made = await client.post("/api/sessions", json={
        "developer": "pvestal", "agent": agent, "scope": list(scope), "repo_root": ROOT,
        "description": "work", "ticket_id": ticket, "ticket_role": role})
    assert made.status_code == expect, made.text
    if expect != 201:
        return made.json(), None
    return made.json(), made.headers["X-ATS-Approval-Token"]


async def _age(db_session, sid, *, days=0.0, minutes=0.0, heartbeat=True):
    then = datetime.now(timezone.utc) - timedelta(days=days, minutes=minutes)
    row = await db_session.get(Session, sid)
    row.started_at = then
    row.last_heartbeat = then if heartbeat else None
    if row.paused_at is not None:
        row.paused_at = then
    for lock in (await db_session.execute(
            select(ScopeLock).where(ScopeLock.session_id == sid))).scalars():
        lock.created_at = then
    await db_session.commit()


async def _row(db_session, sid):
    db_session.expire_all()
    return await db_session.get(Session, sid)


async def _paused_owner(client, db_session, days):
    owner, tok = await _new(client, "claude-code:beca25b1", role="owner")
    paused = await client.patch(f"/api/sessions/{owner['id']}", json={"status": "paused"},
                                headers=auth(tok))
    assert paused.status_code == 200 and paused.json()["status"] == "paused", paused.text
    await _age(db_session, owner["id"], days=days)
    return owner["id"], tok


# ---- automatic: long-abandoned paused sessions ------------------------------------

async def test_a_paused_owner_silent_past_the_threshold_is_released_reversibly(client, db_session):
    sid, _ = await _paused_owner(client, db_session, settings.paused_abandonment_days + 1)
    assert await auto_complete_stale_sessions(db_session) == 1
    row = await _row(db_session, sid)
    assert row.status == "completed" and row.auto_completed is True  # reversible, like any reap
    record = json.loads(row.released_as_abandoned)
    assert record["kind"] == "paused_silence" and record["ticket_role"] == "owner"
    assert record["threshold_days"] == settings.paused_abandonment_days
    assert (f"[auto-completed: paused and silent >{settings.paused_abandonment_days}d, "
            "released as abandoned]") in row.summary
    # The ticket can take a new owner.
    await _new(client, "claude-code:newowner", role="owner")


@pytest.mark.parametrize("age", [
    {"days": settings.paused_abandonment_days - 1},
    {"hours": settings.session_inactivity_hours + 1},   # past the active-session windows
])
async def test_a_deliberate_pause_inside_the_threshold_is_kept(client, db_session, age):
    owner, tok = await _new(client, "claude-code:pauser", role="owner")
    assert (await client.patch(f"/api/sessions/{owner['id']}", json={"status": "paused"},
                               headers=auth(tok))).status_code == 200
    days = age.get("days", 0) + age.get("hours", 0) / 24
    await _age(db_session, owner["id"], days=days)
    assert await auto_complete_stale_sessions(db_session) == 0
    assert (await _row(db_session, owner["id"])).status == "paused"
    await _new(client, "claude-code:other", role="owner", expect=409)


async def test_a_released_owner_does_not_reclaim_ownership_by_heartbeat(client, db_session):
    """Nobody has taken the ticket yet, and the heartbeat still does not make it owner."""
    sid, _ = await _paused_owner(client, db_session, settings.paused_abandonment_days + 1)
    assert await auto_complete_stale_sessions(db_session) == 1
    back = await client.post(f"/api/sessions/{sid}/heartbeat")
    assert back.status_code == 200, back.text
    assert back.json()["status"] == "active"           # the live holder is not cut off
    assert back.json()["ticket_role"] == "reviewer"    # it claims no files
    await _new(client, "claude-code:newowner", role="owner")


async def test_a_released_owner_reopened_by_patch_is_not_owner_either(client, db_session):
    sid, tok = await _paused_owner(client, db_session, settings.paused_abandonment_days + 1)
    assert await auto_complete_stale_sessions(db_session) == 1
    reopened = await client.patch(f"/api/sessions/{sid}", json={"status": "active"},
                                  headers=auth(tok))
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["ticket_role"] != "owner"


async def test_a_released_owners_unread_ticket_mail_goes_to_the_next_owner(client, db_session):
    sid, _ = await _paused_owner(client, db_session, settings.paused_abandonment_days + 1)
    sender, sender_tok = await _new(client, "codex:sender", role="reviewer")
    note = (await client.post("/api/messages", json={
        "sender_session_id": sender["id"], "ticket_id": TICKET, "body": "for the owner"},
        headers=auth(sender_tok))).json()
    assert note["recipient_session_id"] == sid      # a paused owner still owns
    await _age(db_session, sid, days=settings.paused_abandonment_days + 1)
    assert await auto_complete_stale_sessions(db_session) == 1
    new, new_tok = await _new(client, "claude-code:newowner", role="owner")
    inbox = (await client.get(f"/api/sessions/{new['id']}/messages", headers=auth(new_tok))).json()
    assert note["id"] in {m["id"] for m in inbox}


# ---- operator-authorized release ------------------------------------------------

def _ruling(target_id, **over):
    ruling = {"ok": True, "question_id": QID, "answered": True, "tower_task_id": TICKET,
              "question_key": f"release-abandoned-{target_id}",
              "question": f"An ATS paused owner looks abandoned ... (session {target_id})",
              "answer": "Release", "ruling": release_ruling(target_id),
              "answered_at": "2026-12-02T20:00:00+00:00",
              "decision_id": "dec-3844", "delivered": False}
    ruling.update(over)
    return ruling


@pytest.fixture
def echo(monkeypatch):
    calls = []

    class Echo:
        ruling = None

    async def fake(question_id, token):
        calls.append((question_id, token))
        return Echo.ruling
    monkeypatch.setattr(sessions_router, "operator_release_ruling", fake)
    Echo.calls = calls
    return Echo


async def _release(client, target, requester, token, qid=QID):
    return await client.post(f"/api/sessions/{target}/release-abandoned", json={
        "question_id": qid, "delivery_token": TOKEN, "requested_by_session_id": requester},
        headers=auth(token))


async def test_the_operators_release_completes_the_session_for_good(client, db_session, echo):
    owner, _ = await _new(client, "claude-code:beca25b1", role="owner", scope=["src/a.py"])
    await _age(db_session, owner["id"], days=2)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    done = await _release(client, owner["id"], requester["id"], req_tok)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed" and done.json()["lock_count"] == 0
    assert echo.calls == [(QID, TOKEN)]
    row = await _row(db_session, owner["id"])
    assert row.auto_completed is False and row.reaped_locks == ""
    record = json.loads(row.released_as_abandoned)
    assert record["kind"] == "operator" and record["decision_id"] == "dec-3844"
    assert record["question_id"] == QID and record["requested_by_session_id"] == requester["id"]
    assert [l["pattern"] for l in record["locks_released"]] and record["prior_status"] == "active"
    assert "[released as abandoned: operator ruling dec-3844]" in row.summary
    # Terminal: a late heartbeat does not reopen it, and says why.
    late = await client.post(f"/api/sessions/{owner['id']}/heartbeat")
    assert late.status_code == 409 and "operator ruling dec-3844" in late.text
    # The ticket takes a new owner.
    await _new(client, "claude-code:newowner", role="owner")


@pytest.mark.parametrize("change,why", [
    ({"answered": False}, "has not answered"),
    ({"answer": "Keep"}, "not 'Release'"),
    ({"ruling": "Keep it: nothing is released."}, "did not carry the release meaning"),
    ({"question_key": "release-abandoned-someone-else"}, "is not the release question"),
    ({"question": "release something"}, "does not name session"),
    ({"tower_task_id": 9999}, "recorded on ticket #9999"),
    ({"decision_id": None}, "no decision id"),
    ({"question_id": "11111111-2222-4333-8444-555555555555"}, "different question"),
])
async def test_anything_but_his_release_tap_releases_nothing(client, db_session, echo, change, why):
    owner, _ = await _new(client, "claude-code:beca25b1", role="owner")
    await _age(db_session, owner["id"], days=2)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"], **change)
    refused = await _release(client, owner["id"], requester["id"], req_tok)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["error"] == "no_operator_ruling" and why in refused.text
    row = await _row(db_session, owner["id"])
    assert row.status == "active" and not row.released_as_abandoned


async def test_a_live_session_is_never_released_and_echo_is_not_asked(client, db_session, echo):
    owner, _ = await _new(client, "claude-code:busy", role="owner")
    await _age(db_session, owner["id"], minutes=settings.session_heartbeat_timeout_minutes - 5)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    refused = await _release(client, owner["id"], requester["id"], req_tok)
    assert refused.status_code == 409 and refused.json()["detail"]["error"] == "session_live"
    assert echo.calls == []
    assert (await _row(db_session, owner["id"])).status == "active"


async def test_a_completed_session_is_not_releasable(client, db_session, echo):
    owner, tok = await _new(client, "claude-code:done", role="owner")
    assert (await client.patch(f"/api/sessions/{owner['id']}", json={"status": "completed"},
                               headers=auth(tok))).status_code == 200
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    refused = await _release(client, owner["id"], requester["id"], req_tok)
    assert refused.status_code == 409 and refused.json()["detail"]["error"] == "not_releasable"


async def test_the_requester_must_prove_itself_and_cannot_release_itself(client, db_session, echo):
    owner, owner_tok = await _new(client, "claude-code:beca25b1", role="owner")
    await _age(db_session, owner["id"], days=2)
    requester, _ = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    assert (await _release(client, owner["id"], requester["id"], "f" * 64)).status_code == 403
    assert (await _release(client, owner["id"], owner["id"], owner_tok)).status_code == 422
    assert echo.calls == []
    assert (await _row(db_session, owner["id"])).status == "active"


async def test_echo_unreachable_fails_closed(client, db_session):
    """The real ruling reader, against a closed port: nothing is released."""
    owner, _ = await _new(client, "claude-code:beca25b1", role="owner")
    await _age(db_session, owner["id"], days=2)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    refused = await _release(client, owner["id"], requester["id"], req_tok)
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["error"] == "operator_ruling_unavailable"
    assert (await _row(db_session, owner["id"])).status == "active"


def test_the_question_names_the_session_and_fits_echo():
    target = {"id": "c4d2bc5c-d423-4d78-8697-7baff6e085f8", "agent": "claude-code:beca25b1",
              "status": "paused", "ticket_role": "owner", "ticket_id": 3519,
              "idle_seconds": 16.7 * 86400, "lock_count": 0}
    text = mcp_server._release_question(target, "process gone since 11-16 " * 40)
    assert len(text) <= 700 and text.endswith("(session c4d2bc5c-d423-4d78-8697-7baff6e085f8)")
    assert "ticket #3519 cannot get a new owner" in text and "silent 16 day(s)" in text


# ---- Codex probe bc2b549a (run stopped by the provider before its verdict) ------------

async def test_a_fresh_pause_counts_as_activity(client, db_session):
    """A4: a session whose other activity is 31 days old pauses now; it is not swept."""
    owner, tok = await _new(client, "claude-code:longrun", role="owner")
    await _age(db_session, owner["id"], days=settings.paused_abandonment_days + 1, heartbeat=False)
    assert (await client.patch(f"/api/sessions/{owner['id']}", json={"status": "paused"},
                               headers=auth(tok))).status_code == 200
    assert (await _row(db_session, owner["id"])).paused_at is not None
    assert await auto_complete_stale_sessions(db_session) == 0
    assert (await _row(db_session, owner["id"])).status == "paused"


async def test_an_identity_bound_pause_is_never_swept_automatically(client, db_session):
    """A4: a bound session cannot be resurrected, so only the operator may release it."""
    sid, _ = await _paused_owner(client, db_session, settings.paused_abandonment_days + 1)
    row = await db_session.get(Session, sid)
    row.bound_worker = "fixture-worker"
    await db_session.commit()
    assert await auto_complete_stale_sessions(db_session) == 0
    assert (await _row(db_session, sid)).status == "paused"


async def test_the_ownership_check_reads_the_release_from_the_database(client, db_session):
    """A5: a heartbeat holding a copy read before the release must still demote."""
    owner, _ = await _new(client, "claude-code:beca25b1", role="owner")
    stale = await db_session.get(Session, owner["id"])
    db_session.expunge(stale)                       # the heartbeat's earlier copy
    row = await db_session.get(Session, owner["id"])
    row.released_as_abandoned = json.dumps({"kind": "paused_silence"})
    await db_session.commit()
    assert stale.released_as_abandoned in ("", None)  # the copy predates the release
    assert await ticket_roles.yield_ownership_if_taken(db_session, stale) is True
    assert stale.ticket_role == "reviewer"


async def test_a_reaped_session_reopened_into_pause_counts_the_pause(client, db_session):
    """A5's setup: a 31-day-old session is reaped, reopened by PATCH straight into
    paused, and swept again; the reopening pause must count as activity."""
    owner, tok = await _new(client, "claude-code:back", role="owner")
    await _age(db_session, owner["id"], days=settings.paused_abandonment_days + 1, heartbeat=False)
    assert await auto_complete_stale_sessions(db_session) == 1      # the 4 h rule
    reopened = await client.patch(f"/api/sessions/{owner['id']}", json={"status": "paused"},
                                  headers=auth(tok))
    assert reopened.status_code == 200 and reopened.json()["status"] == "paused", reopened.text
    assert (await _row(db_session, owner["id"])).paused_at is not None
    assert await auto_complete_stale_sessions(db_session) == 0



# ---- review a7fc47f5 (round 1): B1-B4 ------------------------------------------------

async def test_a_ticketless_session_is_released_only_on_the_release_ticket(client, db_session, echo):
    """B1: a ruling on an unrelated ticket must not release a ticketless session."""
    made = await client.post("/api/sessions", json={
        "developer": "pvestal", "agent": "claude-code:loose", "scope": [], "repo_root": ROOT,
        "description": "no ticket"})
    loose = made.json()["id"]
    await _age(db_session, loose, days=2)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(loose, tower_task_id=9999)
    refused = await _release(client, loose, requester["id"], req_tok)
    assert refused.status_code == 403 and "#3844, the abandoned-session release ticket" in refused.text
    echo.ruling = _ruling(loose, tower_task_id=3844)
    assert (await _release(client, loose, requester["id"], req_tok)).status_code == 200


async def test_twenty_minutes_of_quiet_are_required_whatever_the_heartbeat_window(
        client, db_session, echo, monkeypatch):
    """B2: a 10-minute heartbeat window must not shorten the release floor."""
    monkeypatch.setattr(settings, "session_heartbeat_timeout_minutes", 10)
    owner, _ = await _new(client, "claude-code:quiet15", role="owner")
    await _age(db_session, owner["id"], minutes=15)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    refused = await _release(client, owner["id"], requester["id"], req_tok)
    assert refused.status_code == 409 and refused.json()["detail"]["error"] == "session_live"
    assert "20-min" in refused.text and echo.calls == []


async def test_a_released_identity_bound_session_names_the_ruling_when_refused(
        client, db_session, echo):
    """B3: the bound-session refusals came first and said nothing of the release."""
    owner, owner_tok = await _new(client, "claude-code:bound", role="owner")
    row = await db_session.get(Session, owner["id"])
    row.bound_worker = "fixture-worker"
    await db_session.commit()
    await _age(db_session, owner["id"], days=2)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    assert (await _release(client, owner["id"], requester["id"], req_tok)).status_code == 200
    beat = await client.post(f"/api/sessions/{owner['id']}/heartbeat")
    assert beat.status_code == 409 and "operator ruling dec-3844" in beat.text
    reopen = await client.patch(f"/api/sessions/{owner['id']}", json={"status": "active"},
                                headers=auth(owner_tok))
    assert reopen.status_code == 409 and "operator ruling dec-3844" in reopen.text


async def test_a_pause_from_before_the_upgrade_starts_its_clock_at_the_upgrade(
        client, db_session):
    """B4: a legacy paused row has no pause time; the upgrade backfill gives it one."""
    from sqlalchemy import text
    from ai_team_sync.database import PAUSED_AT_BACKFILL_SQL
    sid, _ = await _paused_owner(client, db_session, settings.paused_abandonment_days + 1)
    row = await db_session.get(Session, sid)
    row.paused_at = None                       # as every pause before this release
    await db_session.commit()
    await db_session.execute(text(PAUSED_AT_BACKFILL_SQL))
    await db_session.commit()
    assert (await _row(db_session, sid)).paused_at is not None
    assert await auto_complete_stale_sessions(db_session) == 0
    assert (await _row(db_session, sid)).status == "paused"



async def test_a_session_paused_before_the_upgrade_can_be_released(client, db_session, echo):
    """2026-12-23: his Release on #3519 was refused twice as "changed while being released". SQLite's CURRENT_TIMESTAMP
    has no fraction; the guarded write compares the text SQLAlchemy writes, which has one, so it never matched."""
    from sqlalchemy import text
    from ai_team_sync.database import PAUSED_AT_BACKFILL_SQL, PAUSED_AT_FORMAT_SQL
    sid, _ = await _paused_owner(client, db_session, 5)
    later, _ = await _new(client, "claude-code:other", role="reviewer")
    await db_session.execute(text("UPDATE sessions SET paused_at = NULL WHERE id = :i"), {"i": sid})
    await db_session.execute(text(PAUSED_AT_BACKFILL_SQL))
    await db_session.execute(text("UPDATE sessions SET paused_at = datetime(paused_at, '-20 days') WHERE id = :i"), {"i": sid})
    await db_session.commit()
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(sid)
    stuck = await _release(client, sid, requester["id"], req_tok)
    assert stuck.status_code == 409 and "session_status_changed" in stuck.text      # what he met
    before = (await _row(db_session, sid)).paused_at
    for _ in range(2):                                                              # every start; the second changes nothing
        await db_session.execute(text(PAUSED_AT_FORMAT_SQL))
        await db_session.commit()
    assert (await _row(db_session, sid)).paused_at == before                        # same moment, other text
    assert (await _row(db_session, later["id"])).paused_at is None
    done = await _release(client, sid, requester["id"], req_tok)
    assert done.status_code == 200, done.text


# ---- confirmation 459fc9f4: B1, B2 (fixed without a further round, operator cap) ----

async def test_a_ticket_assigned_after_the_first_check_is_checked_again(client, db_session, monkeypatch):
    """B1: a ticketless session given a ticket between the ruling check and the
    guarded write is not released on the release-ticket ruling."""
    made = await client.post("/api/sessions", json={
        "developer": "pvestal", "agent": "claude-code:loose", "scope": [], "repo_root": ROOT,
        "description": "no ticket"})
    loose = made.json()["id"]
    await _age(db_session, loose, days=2)
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")

    async def ruling_then_adoption(question_id, token):
        row = await db_session.get(Session, loose)
        row.ticket_id = 3519                       # adopted onto a ticket meanwhile
        await db_session.commit()
        return _ruling(loose, tower_task_id=3844)
    monkeypatch.setattr(sessions_router, "operator_release_ruling", ruling_then_adoption)
    refused = await _release(client, loose, requester["id"], req_tok)
    assert refused.status_code == 403, refused.text
    assert "#3519" in refused.text
    assert (await _row(db_session, loose)).status == "active"


async def test_a_fresh_pause_blocks_a_release(client, db_session, echo, monkeypatch):
    """B2: a pause one minute ago is activity, whatever the heartbeat says."""
    monkeypatch.setattr(settings, "session_heartbeat_timeout_minutes", 10)
    owner, tok = await _new(client, "claude-code:pauser", role="owner")
    await _age(db_session, owner["id"], days=2)
    assert (await client.patch(f"/api/sessions/{owner['id']}", json={"status": "paused"},
                               headers=auth(tok))).status_code == 200
    requester, req_tok = await _new(client, "claude-code:asker", role="reviewer")
    echo.ruling = _ruling(owner["id"])
    refused = await _release(client, owner["id"], requester["id"], req_tok)
    assert refused.status_code == 409 and refused.json()["detail"]["error"] == "session_live"
    assert (await _row(db_session, owner["id"])).status == "paused"
