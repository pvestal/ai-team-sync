"""A delegated child keeps its caller context across requests (#3800).

Live 2026-12-03 (delegation 1bb28c74, Codex rollout 01a23ccd): the IMPLEMENT
child's first ai-team-sync call (check_locks) answered, and every later call
was refused with "MCP caller identity changed from 'codex' to
'codex:delegate'". `delegation.child_env` sets ATS_AGENT to
"<worker>:delegate", a delegated label is that bare base
(`session_pointer.agent_label`), and the identity-change check re-derived the
base by cutting the label at its first colon.

The existing delegated-process test used base "codex", the one spelling a real
child never has, so it could not see this.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_team_sync import session_pointer as sp
from ai_team_sync.mcp import caller_context as cc
from tests.test_hook_delivery_live import McpClient, live_ats  # noqa: F401

THREAD = "019a5f42-3800-7000-8000-000000000001"
HOST = "codex-host-session-3800"


@pytest.fixture(autouse=True)
def _fresh_registry(monkeypatch):
    for key in ("ATS_DELEGATION", "ATS_AGENT", "ATS_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    cc.reset_context_registry_for_tests()
    yield
    cc.reset_context_registry_for_tests()


_TRANSPORT = SimpleNamespace()   # one MCP transport, as in a child process


def _server(meta):
    return SimpleNamespace(request_context=SimpleNamespace(
        session=_TRANSPORT, meta=meta))


@pytest.mark.parametrize("worker", ["codex", "claude-code"])
def test_delegated_child_keeps_its_context_on_every_request(
        monkeypatch, worker):
    monkeypatch.setenv("ATS_DELEGATION", "delegation-3800")
    base = f"{worker}:delegate"
    meta = {"threadId": THREAD, "sessionId": HOST}

    first = cc.context_for_request(_server(meta), base)
    assert first.agent_label == base      # the delegated row's own label
    for _ in range(3):
        assert cc.context_for_request(_server(meta), base) is first


def test_metadata_free_delegated_child_keeps_its_context(monkeypatch):
    """The hook-published (legacy) path a Claude child takes."""
    monkeypatch.setenv("ATS_DELEGATION", "delegation-3800")
    monkeypatch.setattr(sp, "claude_session_id", lambda: THREAD)

    first = cc.context_for_request(_server(None), "claude-code:delegate")
    assert first.source == "legacy_hook"
    assert cc.context_for_request(_server(None), "claude-code:delegate") is first


@pytest.mark.parametrize("first_base,second_base", [
    ("codex:delegate", "codex"),
    ("codex", "codex:delegate"),
    ("codex:delegate", "claude-code:delegate"),
    ("codex", "claude-code"),
])
def test_a_real_base_change_is_still_refused(
        monkeypatch, first_base, second_base):
    if first_base.endswith(":delegate"):
        monkeypatch.setenv("ATS_DELEGATION", "delegation-3800")
    meta = {"threadId": THREAD, "sessionId": HOST}
    cc.context_for_request(_server(meta), first_base)
    with pytest.raises(cc.CallerContextError, match="caller identity changed"):
        cc.context_for_request(_server(meta), second_base)


def test_delegated_process_still_refuses_a_second_caller(monkeypatch):
    monkeypatch.setenv("ATS_DELEGATION", "delegation-3800")
    cc.context_for_request(_server({"threadId": THREAD, "sessionId": HOST}),
                           "codex:delegate")
    other = "019a5f42-3800-7000-8000-000000000002"
    with pytest.raises(cc.CallerContextError, match="delegated MCP process"):
        cc.context_for_request(_server({"threadId": other, "sessionId": HOST}),
                               "codex:delegate")


def test_real_stdio_delegated_child_is_not_refused_after_its_first_call(
        live_ats, tmp_path):
    """The live failure shape, through the real MCP SDK request path."""

    url, _http, base_env = live_ats
    state = tmp_path / "stdio-state"
    state.mkdir()
    env = dict(base_env, ATS_STATE_DIR=str(state), ATS_SERVER_URL=url,
               ATS_AGENT="codex:delegate", ATS_DELEGATION="delegation-3800")
    for key in ("ATS_SESSION_ID", "ATS_SESSION", "ATS_APPROVAL_TOKEN",
                "CLAUDE_CODE_SESSION_ID"):
        env.pop(key, None)
    client = McpClient(env)

    def tool(name, arguments):
        result = client.request("tools/call", {
            "name": name, "arguments": arguments,
            "_meta": {"threadId": THREAD, "sessionId": HOST},
        })
        return "\n".join(part.get("text", "") for part in result["content"])

    try:
        answers = [tool("check_locks", {"paths": ["src/a.py"],
                                        "repo_root": str(tmp_path)})
                   for _ in range(3)]
    finally:
        client.close()
    for text in answers:
        assert "caller identity changed" not in text, text
        assert "Lock coverage" in text or "No locks" in text or "🔓" in text, text


# Review aea322ee item 6: the fix is not specific to ":delegate". Any detected
# agent name containing a colon (ATS_AGENT is free-form; README documents
# "ollama:qwen2.5-coder") was refused after its first call on main, because the
# check cut the stored label at the first colon. The comparison is now the
# exact detected name, so the SAME caller keeps its context and any other
# name, including one main's cut would have confused with it, is refused.

def test_non_delegated_colon_label_keeps_its_context():
    meta = {"threadId": THREAD, "sessionId": HOST}
    first = cc.context_for_request(_server(meta), "ollama:qwen2.5-coder")
    assert cc.context_for_request(_server(meta), "ollama:qwen2.5-coder") is first


@pytest.mark.parametrize("second", ["ollama", "ollama:other-model", "codex",
                                    "ollama:qwen2.5-coder:x", "Ollama:qwen2.5-coder"])
def test_non_delegated_colon_label_change_is_refused(second):
    meta = {"threadId": THREAD, "sessionId": HOST}
    cc.context_for_request(_server(meta), "ollama:qwen2.5-coder")
    with pytest.raises(cc.CallerContextError, match="caller identity changed"):
        cc.context_for_request(_server(meta), second)
