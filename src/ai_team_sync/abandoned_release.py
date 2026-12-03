"""#3844: the operator's release question, one canonical wording for both sides.

The MCP tool files the question with these exact option rulings, and the server
accepts a tap only on the option whose label AND recorded meaning are these
(Codex probe bc2b549a A1: a "Release" label beside another meaning must not
release anything).
"""
from __future__ import annotations

RELEASE_LABEL = "Release"
# Activity this recent always refuses an operator release, whatever the
# configured heartbeat window (Codex a7fc47f5 B2).
MIN_IDLE_MINUTES = 20
# A session with no ticket is released only on a ruling recorded on this ticket
# (#3844, the abandoned-session release ticket), never on one the requester
# picks (Codex a7fc47f5 B1).
TICKETLESS_RELEASE_TICKET = 3844
KEEP_LABEL = "Keep"


def release_question_key(session_id: str) -> str:
    return f"release-abandoned-{session_id}"


def release_ruling(session_id: str) -> str:
    return (f"Release ATS session {session_id} as abandoned: complete it permanently "
            "and free its locks and ticket ownership.")


def keep_ruling(session_id: str) -> str:
    return f"Leave ATS session {session_id} as it is."
