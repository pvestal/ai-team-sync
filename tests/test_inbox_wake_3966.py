"""#3966: ATS messages reach an OPEN Claude Code session at turn end and while it is idle.

What is held here: one delivery per message whatever races, no delivery of a message ATS already
recorded as shown, a bounded number of idle wakes, one waiter per session, no claim once the owning
Claude Code process is gone, nothing at all for headless or delegated runs, and an installer switch
that adds and removes exactly its own entries."""
from __future__ import annotations

import importlib.util
import io
import json
import threading
import uuid
from pathlib import Path

import pytest

from ai_team_sync.hooks import inbox_wake as iw

SESSION = "11111111-2222-4333-8444-555555555555"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-claude-hooks.py"


def _message(**change) -> dict:
    row = {"id": str(uuid.uuid4()), "sender_agent": "chatgpt-connector", "sender_developer": "oauth:tower-chatgpt",
           "sender_session_id": "s-1", "kind": "coordination", "body": "please look at the wake-up test",
           "acknowledged_at": None, "first_surfaced_at": None, "surface_count": 0}
    row.update(change)
    return row


class FakeATS:
    """The three existing endpoints the hooks use, with the calls recorded."""

    def __init__(self, rows=None, inbox_status=200):
        self.rows, self.inbox_status, self.calls = list(rows or []), inbox_status, []

    def Client(self, **_kw):            # stands in for httpx.Client
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, **kw):
        self.calls.append(("GET", url.split("/api/")[1], kw.get("params")))
        return type("R", (), {"status_code": self.inbox_status, "json": lambda _s: list(self.rows)})()

    def post(self, url, **kw):
        path = url.split("/api/")[1]
        self.calls.append(("POST", path, kw.get("json")))
        if path.endswith("/surface"):
            for row in self.rows:
                if row["id"] in path:
                    row["surface_count"] += 1
                    row["first_surfaced_at"] = row["first_surfaced_at"] or "now"
        return type("R", (), {"status_code": 200, "json": lambda _s: {}})()

    def surfaced(self):
        return [(c[1].split("/")[1], c[2]["channel"]) for c in self.calls if c[0] == "POST" and c[1].endswith("/surface")]

    def beats(self):
        return len([c for c in self.calls if c[0] == "POST" and c[1].endswith("/heartbeat")])


@pytest.fixture
def session(tmp_path, monkeypatch):
    """An open interactive session with an ATS identity; the test names it, nothing is inherited."""
    for name in ("ATS_INBOX_WAKE", "ATS_DELEGATION", "ATS_INBOX_WAKE_ENTRYPOINTS", "ATS_INBOX_WAKE_MAX_PER_HOUR",
                 "ATS_INBOX_WAKE_POLL_S", "ATS_INBOX_WAKE_MAX_IDLE_S", "ATS_INBOX_WAKE_HEARTBEAT_S"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setattr(iw, "_identity", lambda payload: (SESSION, "capability", "cid"))
    monkeypatch.setattr(iw, "owner", lambda: (4242, "100"))
    alive = {"yes": True}
    monkeypatch.setattr(iw, "owner_alive", lambda who: alive["yes"])
    return alive


def _use(monkeypatch, ats):
    import httpx
    monkeypatch.setattr(httpx, "Client", ats.Client)
    return ats


class Clock:
    """Time that moves only when the waiter sleeps, so a four-hour wait is a few loop turns."""

    def __init__(self, on_sleep=None):
        self.now, self.sleeps, self.on_sleep = 1_000_000.0, 0, on_sleep

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep(self)


# ── which messages, and how often ────────────────────────────────────────────────────────────────

def test_only_messages_ats_never_recorded_as_shown_are_delivered():
    shown = _message(surface_count=1, first_surfaced_at="2026-12-22T00:00:00")
    acked = _message(acknowledged_at="2026-12-22T00:00:00")
    fresh = _message()
    assert iw.never_shown([shown, acked, fresh, "junk", {}]) == [fresh]


def test_a_message_is_claimed_by_exactly_one_of_many_racing_hooks(session):
    message, won = str(uuid.uuid4()), []
    start = threading.Barrier(24)

    def race():
        start.wait()
        if iw.claim(SESSION, message, iw.WAKE_CHANNEL):
            won.append(1)
    threads = [threading.Thread(target=race) for _ in range(24)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(won) == 1
    assert iw.claim(SESSION, message, iw.STOP_CHANNEL) is False        # and never again, on any channel
    assert iw.claim(SESSION, "not-a-message-id", iw.STOP_CHANNEL) is False


def test_the_wake_allowance_counts_one_hour_and_forgets_older_wakes(session):
    for minutes in (0, 10, 20, 30):
        iw.record_wake(SESSION, now=1_000_000.0 + 60 * minutes)
    assert iw.wakes_in_window(SESSION, now=1_000_000.0 + 31 * 60) == 4
    assert iw.wakes_in_window(SESSION, now=1_000_000.0 + 61 * 60) == 3     # the first one is an hour old
    assert iw.wakes_in_window(SESSION, now=1_000_000.0 + 5 * 3600) == 0


# ── turn end ─────────────────────────────────────────────────────────────────────────────────────

def test_turn_end_delivers_a_new_message_once_and_records_the_receipt(session, monkeypatch):
    fresh, shown = _message(), _message(surface_count=2, first_surfaced_at="earlier")
    ats = _use(monkeypatch, FakeATS([fresh, shown]))
    out = io.StringIO()
    assert iw.stop({"session_id": "cid", "stop_hook_active": False}, out) == 0
    answer = json.loads(out.getvalue())
    assert answer["decision"] == "block"
    assert fresh["id"] in answer["reason"] and shown["id"] not in answer["reason"]
    assert "not from the operator" in answer["reason"]
    assert ats.surfaced() == [(fresh["id"], "claude_stop")]
    # the next turn end has nothing new: no second block, no second receipt
    again = io.StringIO()
    assert iw.stop({"session_id": "cid", "stop_hook_active": False}, again) == 0
    assert again.getvalue() == "" and len(ats.surfaced()) == 1


def test_turn_end_never_blocks_twice_in_a_row(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([_message()]))
    out = io.StringIO()
    assert iw.stop({"session_id": "cid", "stop_hook_active": True}, out) == 0
    assert out.getvalue() == "" and ats.calls == []


@pytest.mark.parametrize("setup", ["headless", "delegated", "switched_off", "disabled_file", "no_identity"])
def test_nothing_happens_outside_an_open_interactive_session(session, monkeypatch, tmp_path, setup):
    if setup == "headless":
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    elif setup == "delegated":
        monkeypatch.setenv("ATS_DELEGATION", "d-1")
    elif setup == "switched_off":
        monkeypatch.setenv("ATS_INBOX_WAKE", "0")
    elif setup == "disabled_file":
        (tmp_path / "config" / "ai-team-sync").mkdir(parents=True)
        (tmp_path / "config" / "ai-team-sync" / "inbox-wake.disabled").write_text("")
    else:
        monkeypatch.setattr(iw, "_identity", lambda payload: None)
    ats = _use(monkeypatch, FakeATS([_message()]))
    out, clock = io.StringIO(), Clock()
    assert iw.stop({"session_id": "cid"}, out) == 0
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert out.getvalue() == "" and ats.calls == [] and clock.sleeps == 0


# ── idle ─────────────────────────────────────────────────────────────────────────────────────────

def test_an_idle_session_is_woken_once_for_a_message_that_arrives(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([]))
    fresh = _message()

    def arrive(clock):
        if clock.sleeps == 3:
            ats.rows.append(fresh)
    clock, err = Clock(arrive), io.StringIO()
    assert iw.wait({"session_id": "cid"}, err, sleep=clock.sleep, clock=clock.time) == 2
    assert fresh["id"] in err.getvalue() and "while this session was idle" in err.getvalue()
    assert ats.surfaced() == [(fresh["id"], "claude_async_rewake")]
    assert ats.beats() == 1 and iw.wakes_in_window(SESSION, clock.time()) == 1
    # a later waiter and a turn-end hook see the same message again and leave it alone
    fresh.update(surface_count=0, first_surfaced_at=None)        # even if ATS had lost the receipt
    quiet = Clock()
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_IDLE_S", "100")
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=quiet.sleep, clock=quiet.time) == 0
    out = io.StringIO()
    assert iw.stop({"session_id": "cid"}, out) == 0 and out.getvalue() == ""
    assert len(ats.surfaced()) == 1


def test_the_heartbeat_keeps_going_while_the_session_waits_and_the_waiter_ends_by_itself(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([]))
    clock = Clock()
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    waited = clock.time() - 1_000_000.0
    assert iw.MAX_IDLE_S <= waited < iw.MAX_IDLE_S + 2 * iw.POLL_S          # ended at its own deadline
    assert ats.beats() >= int(iw.MAX_IDLE_S // iw.HEARTBEAT_S) - 1            # one beat every four minutes
    assert ats.surfaced() == []


def test_with_the_allowance_used_a_new_message_stays_pending_and_wakes_nobody(session, monkeypatch):
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_PER_HOUR", "2")
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_IDLE_S", "600")
    ats = _use(monkeypatch, FakeATS([_message()]))
    clock = Clock()
    iw.record_wake(SESSION, clock.time() - 60)
    iw.record_wake(SESSION, clock.time() - 30)
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert ats.surfaced() == [] and not list((iw.state_dir(SESSION) / "claims").glob("*"))
    # the turn-end hook still delivers it: the allowance bounds wakes, not delivery
    out = io.StringIO()
    iw.stop({"session_id": "cid"}, out)
    assert json.loads(out.getvalue())["decision"] == "block"


def test_the_default_allowance_does_not_hold_ordinary_coordination(session, monkeypatch):
    """2026-12-22, live: four wakes in eight minutes used the old allowance of 4 and a note waited an hour."""
    monkeypatch.delenv("ATS_INBOX_WAKE_MAX_PER_HOUR", raising=False)
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_IDLE_S", "600")
    assert iw.wake_limit() == 20
    ats = _use(monkeypatch, FakeATS([_message()]))
    clock = Clock()
    for ago in (480, 360, 240, 120):
        iw.record_wake(SESSION, clock.time() - ago)
    err = io.StringIO()
    assert iw.wait({"session_id": "cid"}, err, sleep=clock.sleep, clock=clock.time) == 2
    assert len(ats.surfaced()) == 1


def test_a_changed_limit_reaches_a_waiter_that_is_already_running(session, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_PER_HOUR", "2")
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_IDLE_S", "600")
    ats = _use(monkeypatch, FakeATS([_message()]))
    clock = Clock()
    iw.record_wake(SESSION, clock.time() - 60)
    iw.record_wake(SESSION, clock.time() - 30)
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:                      # held for two polls, then the limit is raised
            folder = tmp_path / "config" / "ai-team-sync"
            folder.mkdir(parents=True)
            (folder / "inbox-wake.max-per-hour").write_text("20\n")
        clock.sleep(seconds)
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=sleep, clock=clock.time) == 2
    assert len(slept) == 3 and len(ats.surfaced()) == 1
    (tmp_path / "config" / "ai-team-sync" / "inbox-wake.max-per-hour").write_text("not a number")
    assert iw.wake_limit() == 2                  # an unreadable file falls back to the environment


def test_a_newer_waiter_or_a_typed_prompt_retires_the_waiter_before_it_claims(session, monkeypatch):
    for how in ("newer_waiter", "prompt"):
        ats = _use(monkeypatch, FakeATS([]))
        fresh = _message()

        def interrupt(clock, how=how, ats=ats, fresh=fresh):
            if clock.sleeps == 2:
                iw.take_waiter(SESSION) if how == "newer_waiter" else iw.retire_waiter(SESSION)
                ats.rows.append(fresh)
        clock = Clock(interrupt)
        assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
        assert clock.sleeps == 2 and ats.surfaced() == []


def test_a_waiter_whose_claude_code_process_is_gone_claims_nothing(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([]))
    fresh = _message()

    def killed(clock):
        if clock.sleeps == 2:
            session["yes"] = False
            ats.rows.append(fresh)
    clock = Clock(killed)
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert ats.surfaced() == [] and not (iw.state_dir(SESSION) / "claims").exists()


def test_a_completed_ats_session_ends_the_waiter_and_an_unreachable_server_does_not(session, monkeypatch):
    gone = _use(monkeypatch, FakeATS([_message()], inbox_status=403))
    clock = Clock()
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert clock.sleeps == 1 and gone.surfaced() == []

    class Down(FakeATS):
        def get(self, url, **kw):
            raise OSError("connection refused")
    monkeypatch.setenv("ATS_INBOX_WAKE_MAX_IDLE_S", "200")
    _use(monkeypatch, Down())
    clock = Clock()
    assert iw.wait({"session_id": "cid"}, io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert clock.sleeps == 10                                              # it kept waiting to its deadline


def test_any_fault_leaves_the_session_as_it_was(session, monkeypatch, capsys):
    monkeypatch.setattr(iw, "_identity", lambda payload: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert iw.main(["stop"]) == 0 and iw.main(["wait"]) == 0 and iw.main(["nonsense"]) == 0
    assert capsys.readouterr().out == ""


def test_the_owner_is_the_claude_code_process_and_a_reused_pid_is_not_it(monkeypatch):
    import os
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    me = iw.owner()
    assert me and me[0] == os.getpid() and iw.owner_alive(me)
    assert not iw.owner_alive((me[0], "1"))                                # same pid, another process
    monkeypatch.setenv("CLAUDE_PID", "1")
    assert iw.owner() is None
    monkeypatch.delenv("CLAUDE_PID")
    assert iw.owner() is None


# ── the prompt hook ──────────────────────────────────────────────────────────────────────────────

def test_a_typed_prompt_retires_the_waiter_and_still_shows_every_unacknowledged_message(session, monkeypatch, capsys):
    """The existing rule stands: one copy per prompt until the message is acknowledged (#2907), including a
    message the turn-end hook delivered a moment ago."""
    from ai_team_sync import session_pointer as sp
    from ai_team_sync.hooks import override_inbox as oi
    just_delivered = _message(surface_count=1, first_surfaced_at="a second ago")
    ats = _use(monkeypatch, FakeATS([just_delivered]))
    monkeypatch.setattr(oi, "_resolve_session_id", lambda cid="": SESSION)
    monkeypatch.setattr(sp, "load_approval_token", lambda session_id, cid=None, **kw: "capability")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cid", "prompt": "hello"})))
    mine = iw.take_waiter(SESSION)
    with pytest.raises(SystemExit) as done:
        oi.main()
    assert done.value.code == 0
    asked = [c for c in ats.calls if c[0] == "GET" and c[1].endswith("/messages")]
    assert asked and asked[0][2] is None                                   # the whole pending inbox, as before
    assert just_delivered["id"] in capsys.readouterr().out
    assert not iw.is_waiter(SESSION, mine)


def test_a_wake_turn_does_not_repeat_older_unacknowledged_messages(session, monkeypatch, capsys):
    """UserPromptSubmit also fires on the turn a wake starts. The wake delivered the new message; the
    reminders of older ones stay with the operator's own prompts."""
    from ai_team_sync import session_pointer as sp
    from ai_team_sync.hooks import override_inbox as oi
    older = _message(surface_count=1, first_surfaced_at="earlier", body="an older unacknowledged note")
    monkeypatch.setattr(oi, "_resolve_session_id", lambda cid="": SESSION)
    monkeypatch.setattr(sp, "load_approval_token", lambda session_id, cid=None, **kw: "capability")
    for prompt, repeated in ((f"<task-notification>\n<summary>Stop hook feedback</summary>\n... {iw.WAKE_NOTE_MARK} ...", False),
                             ("what is the status?", True),
                             ("<task-notification>\n<summary>Background command finished</summary>", True)):
        ats = _use(monkeypatch, FakeATS([older]))
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cid", "prompt": prompt})))
        with pytest.raises(SystemExit):
            oi.main()
        shown = capsys.readouterr().out
        assert (older["id"] in shown) is repeated
        assert bool([c for c in ats.calls if c[1].endswith("/messages")]) is repeated


# ── the installer switch ─────────────────────────────────────────────────────────────────────────

def _installer():
    spec = importlib.util.spec_from_file_location("install_claude_hooks", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stop_commands(settings: dict) -> list[str]:
    return [hook["command"] for group in settings["hooks"].get("Stop", []) for hook in group["hooks"]]


def test_the_installer_adds_and_removes_exactly_its_own_entries(tmp_path):
    module = _installer()
    path = tmp_path / "settings.json"
    mine = [{"type": "command", "command": "python3 echo-ambient.py --mode session-end", "timeout": 10},
            {"type": "command", "command": "/venv/bin/python -m ai_team_sync.hooks.session_heartbeat", "timeout": 5}]
    path.write_text(json.dumps({"model": "x", "permissions": {"allow": ["Bash(ls:*)"]},
                                "hooks": {"Stop": [{"hooks": mine}], "PreCompact": [{"hooks": [{"type": "command", "command": "c.sh"}]}]}}))
    module.install(path, "/venv/bin/python")                               # a deploy: wake-up untouched
    kept = json.loads(path.read_text())
    assert _stop_commands(kept) == [h["command"] for h in mine]

    module.install(path, "/venv/bin/python", "on")
    on = json.loads(path.read_text())
    assert _stop_commands(on) == [h["command"] for h in mine] + [
        "/venv/bin/python -m ai_team_sync.hooks.inbox_wake stop", "/venv/bin/python -m ai_team_sync.hooks.inbox_wake wait"]
    stop, wait = on["hooks"]["Stop"][0]["hooks"][-2:]
    assert "asyncRewake" not in stop and "async" not in stop
    assert wait["asyncRewake"] is True and wait["async"] is True and wait["timeout"] > 4 * 3600
    start = on["hooks"]["SessionStart"][-1]["hooks"][-1]
    assert start == wait and str(on["hooks"]["SessionStart"]).count("inbox_wake") == 1
    assert on["model"] == "x" and on["permissions"] == {"allow": ["Bash(ls:*)"]} and on["hooks"]["PreCompact"] == kept["hooks"]["PreCompact"]
    before = path.read_text()
    module.install(path, "/venv/bin/python", "on")                          # idempotent
    module.install(path, "/venv/bin/python")                               # and a later deploy keeps it on
    assert path.read_text() == before

    module.install(path, "/venv/bin/python", "off")
    assert json.loads(path.read_text()) == kept


def test_the_installer_switch_works_where_there_was_no_stop_hook(tmp_path):
    module = _installer()
    path = tmp_path / "settings.json"
    path.write_text("{}")
    module.install(path, "/venv/bin/python", "on")
    assert len(_stop_commands(json.loads(path.read_text()))) == 2
    module.install(path, "/venv/bin/python", "off")
    assert "Stop" not in json.loads(path.read_text())["hooks"]
    with pytest.raises(ValueError):
        module.install(path, "/venv/bin/python", "sometimes")


# ── a session that is just opening ───────────────────────────────────────────────────────────────
def _start(source="startup"):
    return {"hook_event_name": "SessionStart", "source": source, "session_id": "cid"}


def test_a_new_session_is_woken_before_its_first_turn_once_its_registration_lands(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([_message()]))
    answers = [None, None, None, (SESSION, "capability", "cid")]
    monkeypatch.setattr(iw, "_identity", lambda payload: answers.pop(0) if len(answers) > 1 else answers[0])
    clock, err = Clock(), io.StringIO()
    assert iw.wait(_start(), err, sleep=clock.sleep, clock=clock.time) == 2
    assert "please look at the wake-up test" in err.getvalue()
    assert [channel for _id, channel in ats.surfaced()] == [iw.WAKE_CHANNEL]


def test_a_session_that_never_registers_ends_the_opening_waiter_quietly(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([_message()]))
    monkeypatch.setattr(iw, "_identity", lambda payload: None)
    clock = Clock()
    assert iw.wait(_start(), io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert ats.calls == [] and clock.sleeps <= iw.START_IDENTITY_S + 1


def test_a_compaction_starts_no_waiter_because_a_turn_may_be_running(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([_message()]))
    clock = Clock()
    assert iw.wait(_start("compact"), io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert ats.calls == [] and clock.sleeps == 0


def test_a_prompt_typed_while_the_session_registers_keeps_the_opening_waiter_away(session, monkeypatch):
    ats = _use(monkeypatch, FakeATS([_message()]))
    seen = {"n": 0}

    def identity(payload):
        seen["n"] += 1
        if seen["n"] < 3:
            return None
        if seen["n"] == 3:
            iw.retire_waiter(SESSION)      # his prompt arrived first
        return (SESSION, "capability", "cid")
    monkeypatch.setattr(iw, "_identity", identity)
    clock = Clock()
    assert iw.wait(_start(), io.StringIO(), sleep=clock.sleep, clock=clock.time) == 0
    assert ats.calls == []


def test_a_resumed_session_listens_again_despite_its_old_waiter_file(session, monkeypatch):
    import os
    _use(monkeypatch, FakeATS([_message()]))
    iw.retire_waiter(SESSION)
    old = iw.state_dir(SESSION) / "waiter"
    os.utime(old, (1, 1))
    clock = Clock()
    assert iw.wait(_start("resume"), io.StringIO(), sleep=clock.sleep, clock=clock.time) == 2
