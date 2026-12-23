#!/usr/bin/env python3
"""Install the deterministic ATS Claude hooks in precedence order."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import tempfile
from pathlib import Path
from typing import Any

AUTOSTART_MODULE = "ai_team_sync.hooks.session_autostart"
CONTEXT_MODULE = "ai_team_sync.hooks.ats_context"
INBOX_MODULE = "ai_team_sync.hooks.override_inbox"
CALLER_MODULE = "ai_team_sync.hooks.pre_tool_use_ats_caller"
# #3966: delivery of ATS messages to an open session at turn end and while idle. Opt-in: a deploy
# leaves these entries exactly as it finds them ("keep"); "on" and "off" are explicit operator steps.
WAKE_MODULE = "ai_team_sync.hooks.inbox_wake"
# The waiter ends by itself after ATS_INBOX_WAKE_MAX_IDLE_S (default 4 h); the hook timeout is its backstop.
WAKE_WAIT_TIMEOUT_S = 4 * 3600 + 300
INBOX_WAKE_MODES = ("keep", "on", "off")
# The ATS MCP server's tools as Claude Code names them (server "ai-team-sync").
ATS_MCP_TOOL_MATCHER = "mcp__ai-team-sync__.*"


def _operator_config_declares_repositories() -> bool:
    # The installer runs under system python3 without ai_team_sync installed;
    # load the stdlib-only parser from source so there is one strict reading.
    source = Path(__file__).resolve().parents[1] / "src" / "ai_team_sync" / "operator_config.py"
    spec = importlib.util.spec_from_file_location("_ats_operator_config", source)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    previous = os.environ.pop("ATS_COORDINATED_REPOS", None)
    try:
        return bool(module.governed_repositories())
    except module.OperatorConfigError:
        return False
    finally:
        if previous is not None:
            os.environ["ATS_COORDINATED_REPOS"] = previous


def _without_modules(groups: list[dict[str, Any]], modules: set[str]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for group in groups:
        copy = dict(group)
        copy["hooks"] = [
            hook
            for hook in group.get("hooks", [])
            if not any(f"-m {module}" in str(hook.get("command") or "") for module in modules)
        ]
        if copy["hooks"] or any(key != "hooks" for key in copy):
            cleaned.append(copy)
    return cleaned


def _prepend(
    settings: dict[str, Any], event: str, hooks: list[dict[str, Any]], modules: set[str]
) -> None:
    events = settings.setdefault("hooks", {})
    groups = _without_modules(list(events.get(event) or []), modules)
    # An unfiltered group runs for every occurrence of the event. Keep the ATS
    # gate in one such group so a matcher cannot silently omit a governed turn.
    target = next((group for group in groups if not group.get("matcher")), None)
    if target is None:
        target = {"hooks": []}
        groups.insert(0, target)
    else:
        groups.remove(target)
        groups.insert(0, target)
    target["hooks"] = hooks + list(target.get("hooks") or [])
    events[event] = groups


def _install_matched(
    settings: dict[str, Any], event: str, matcher: str, hooks: list[dict[str, Any]],
    modules: set[str]
) -> None:
    """Put `hooks` in the `event` group whose matcher is exactly `matcher`,
    after removing every earlier copy of `modules` from that event. Idempotent."""
    events = settings.setdefault("hooks", {})
    before = list(events.get(event) or [])
    groups = _without_modules(before, modules)
    # A group that held nothing but an earlier copy of these modules goes too.
    groups = [group for group in groups
              if group.get("hooks") or set(group) - {"hooks", "matcher"}
              or group in before]
    target = next((group for group in groups if group.get("matcher") == matcher), None)
    if target is None:
        target = {"matcher": matcher, "hooks": []}
        groups.append(target)
    target["hooks"] = hooks + list(target.get("hooks") or [])
    events[event] = groups


def _set_inbox_wake(settings: dict[str, Any], python: str, mode: str) -> None:
    """Add ("on") or remove ("off") the entries of hooks/inbox_wake: turn end and waiter under Stop, and the
    waiter under SessionStart, so a newly opened session listens before its first turn. "keep" changes nothing.
    Every other hook stays where it is, in its order. Idempotent."""
    if mode not in INBOX_WAKE_MODES:
        raise ValueError(f"inbox wake mode must be one of {INBOX_WAKE_MODES}")
    if mode == "keep":
        return
    events = settings.setdefault("hooks", {})
    # "async" is implied by "asyncRewake"; it is written out so that a client which does not
    # know "asyncRewake" still runs the waiter in the background instead of waiting on it.
    waiter = {"type": "command", "command": f"{python} -m {WAKE_MODULE} wait",
              "timeout": WAKE_WAIT_TIMEOUT_S, "async": True, "asyncRewake": True}
    turn_end = {"type": "command", "command": f"{python} -m {WAKE_MODULE} stop", "timeout": 10}
    for event, entries in (("Stop", [turn_end, waiter]), ("SessionStart", [dict(waiter)])):
        groups = _without_modules(list(events.get(event) or []), {WAKE_MODULE})
        if mode == "on":
            target = next((group for group in groups if not group.get("matcher")), None)
            if target is None:
                target = {"hooks": []}
                groups.append(target)
            target["hooks"] = list(target.get("hooks") or []) + entries
        if groups:
            events[event] = groups
        else:
            events.pop(event, None)


def install(settings_path: Path, python: str, inbox_wake: str = "keep") -> None:
    settings_path = Path(settings_path)
    if settings_path.exists():
        settings = json.loads(settings_path.read_text())
    else:
        settings = {}
    if not isinstance(settings, dict):
        raise ValueError(f"{settings_path} must contain one JSON object")

    # Governed repository paths are machine-local operator policy shared by
    # every ATS client. Do not duplicate or expose them in Claude settings --
    # but drop the legacy copy only once operator.toml declares repos, or the
    # claim guard silently turns off on this deploy.
    environment = settings.get("env")
    if isinstance(environment, dict) and "ATS_COORDINATED_REPOS" in environment:
        if not _operator_config_declares_repositories():
            raise ValueError(
                f"{settings_path} still sets ATS_COORDINATED_REPOS and no valid operator "
                "config declares governed repositories; move them to "
                "~/.config/ai-team-sync/operator.toml ([governance] repositories) first"
            )
        environment.pop("ATS_COORDINATED_REPOS")

    start_groups = list(settings.setdefault("hooks", {}).get("SessionStart") or [])
    startup_echo = ""
    for group in start_groups:
        for hook in group.get("hooks", []):
            command = str(hook.get("command") or "")
            if "echo-ambient.py" in command and "--mode session-start" in command:
                startup_echo = command
                break
        if startup_echo:
            break
    if startup_echo:
        for group in start_groups:
            group["hooks"] = [
                hook
                for hook in group.get("hooks", [])
                if str(hook.get("command") or "") != startup_echo
            ]
        settings["hooks"]["SessionStart"] = start_groups

    _prepend(
        settings,
        "SessionStart",
        [
            {
                "type": "command",
                "command": f"{python} -m {AUTOSTART_MODULE}",
                "timeout": 8,
                "statusMessage": "Registering and resolving session with ai-team-sync...",
            }
        ],
        {AUTOSTART_MODULE},
    )
    prompt_groups = list(settings.setdefault("hooks", {}).get("UserPromptSubmit") or [])
    supplement_command = ""
    for group in prompt_groups:
        for hook in group.get("hooks", []):
            command = str(hook.get("command") or "")
            if f"-m {CONTEXT_MODULE}" in command and "--supplement-command" in command:
                try:
                    parts = shlex.split(command)
                    supplement_command = parts[parts.index("--supplement-command") + 1]
                except (ValueError, IndexError):
                    pass
            elif "echo-ambient.py" in command and "--mode hook" in command:
                supplement_command = command
                break
        if supplement_command:
            break
    if supplement_command:
        for group in prompt_groups:
            group["hooks"] = [
                hook
                for hook in group.get("hooks", [])
                if str(hook.get("command") or "") != supplement_command
            ]
        settings["hooks"]["UserPromptSubmit"] = prompt_groups
    elif startup_echo:
        # A startup-only Echo installation must also move behind ATS. Echo's
        # prompt mode consumes the UserPromptSubmit payload and emits the same
        # supplemental packet at the correct point in the ordering contract.
        supplement_command = startup_echo.replace("--mode session-start", "--mode hook")

    context_command = f"{python} -m {CONTEXT_MODULE} --agent claude-code"
    if supplement_command:
        context_command += (
            " --supplement-command " + shlex.quote(supplement_command) + " --supplement-timeout 90"
        )
    _prepend(
        settings,
        "UserPromptSubmit",
        [
            {
                "type": "command",
                "command": context_command,
                "timeout": 120,
            },
            {
                "type": "command",
                "command": f"{python} -m {INBOX_MODULE}",
                "timeout": 5,
            },
        ],
        {CONTEXT_MODULE, INBOX_MODULE},
    )

    # #3677: record which agent (main thread or a Claude Code subagent) issues
    # each ATS MCP call, so a subagent's start_session never takes its parent's
    # pointer. It never blocks; a missing record is the pre-#3677 behaviour.
    _install_matched(
        settings,
        "PreToolUse",
        ATS_MCP_TOOL_MATCHER,
        [
            {
                "type": "command",
                "command": f"{python} -m {CALLER_MODULE}",
                "timeout": 5,
            }
        ],
        {CALLER_MODULE},
    )

    _set_inbox_wake(settings, python, inbox_wake)

    rendered = json.dumps(settings, indent=2) + "\n"
    if settings_path.exists() and settings_path.read_text() == rendered:
        return
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{settings_path.name}.", dir=settings_path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, settings_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings", type=Path, default=Path.home() / ".claude" / "settings.json")
    parser.add_argument("--python", required=True)
    parser.add_argument("--inbox-wake", choices=INBOX_WAKE_MODES, default="keep",
                        help="#3966: on = add the turn-end and idle wake-up hooks (Stop, SessionStart), off = remove them, "
                             "keep (default) = leave them as they are")
    args = parser.parse_args()
    install(args.settings, args.python, args.inbox_wake)
    print(f"ATS Claude hooks installed in {args.settings}"
          + ("" if args.inbox_wake == "keep" else f" (inbox wake-up: {args.inbox_wake})"))


if __name__ == "__main__":
    main()
