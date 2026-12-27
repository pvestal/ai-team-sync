"""A conversation that holds two ATS sessions receives both inboxes, and a notice records a
surface receipt only for the messages it printed."""
import uuid

from ai_team_sync import session_pointer as sp
from ai_team_sync.hooks import override_inbox as oi


def _row(n, shown=0):
    return {"id": str(uuid.UUID(int=n)), "sender_agent": "a", "sender_developer": "d", "sender_session_id": "s",
            "kind": "coordination", "body": f"body-{n}", "surface_count": shown,
            "first_surfaced_at": "x" if shown else None}


def test_never_shown_messages_are_printed_before_old_reminders_and_only_those_are_recorded():
    rows = [_row(n, shown=1) for n in range(12)] + [_row(n) for n in range(12, 15)]
    shown = oi.shown_messages(rows)
    assert [r["body"] for r in shown[:3]] == ["body-12", "body-13", "body-14"] and len(shown) == oi.SHOWN
    note = oi.format_message_inbox(rows)
    assert all(r["body"] in note for r in shown) and "body-11" not in note and "5 more not shown" in note


def test_the_other_open_sessions_of_this_conversation_are_read_and_subagents_are_not(monkeypatch):
    entries = {"current": {"state": sp.CAP_OPEN, "parent": None}, "older": {"state": sp.CAP_OPEN, "parent": None},
               "child": {"state": sp.CAP_OPEN, "parent": "current"}, "done": {"state": "completed", "parent": None}, "orphan": {"state": sp.CAP_OPEN, "parent": None}}
    monkeypatch.setattr(sp, "agent_pointer_sessions", lambda cid: {"orphan"})
    monkeypatch.setattr(sp, "capability_entries", lambda cid: entries)
    monkeypatch.setattr(sp, "load_approval_token", lambda sid, cid=None: f"t-{sid}")
    assert oi.other_held_sessions("c", "current") == [("older", "t-older")]


def test_a_wake_notice_names_the_session_to_acknowledge_on():
    from ai_team_sync.hooks import inbox_wake as iw
    assert "pass session_id=older" in iw.note([_row(1)], woke=True, session_id="older")
