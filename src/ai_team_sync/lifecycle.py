"""#3841 slice D: the coordination lifecycle of a ticket's work, from evidence only.

Twelve states, in order. Each answers with the records that prove it (time,
who, responsible session, revisions, source) or says "not recorded". A later
state is never inferred from an earlier one, and implementation progress is
never inferred from session activity, message acknowledgement, file locks or
test runs (operator ruling 2026-12-02).

Where the proof already lives in ATS it is read from there:
  message_submitted / surfaced / acknowledged  <- agent_messages receipts
  review_completed                            <- VERIFY delegations with a verdict
Everything else is an explicit record written by the responsible session
through POST /api/tickets/{id}/lifecycle, stored in the EXISTING decisions
table (record_kind "lifecycle"), not in new coordination infrastructure:
  assignment_proposed, assignment_accepted, implementation_started,
  implementation_completed, release_authorized, deployed, verified_live,
  operational_acceptance.
release_authorized and operational_acceptance must cite an operator ruling
that Echo holds on this ticket; deployed must cite the restart records.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

STATES: tuple[tuple[str, str], ...] = (
    ("assignment_proposed", "Assignment proposed"),
    ("message_submitted", "Coordination message submitted"),
    ("message_surfaced", "Message surfaced"),
    ("message_acknowledged", "Message acknowledged"),
    ("assignment_accepted", "Assignment accepted"),
    ("implementation_started", "Implementation started"),
    ("implementation_completed", "Implementation completed"),
    ("review_completed", "Independent review completed"),
    ("release_authorized", "Release authorized"),
    ("deployed", "Deployed"),
    ("verified_live", "Verified live"),
    ("operational_acceptance", "Operational acceptance completed"),
)
STATE_KEYS = tuple(k for k, _ in STATES)
LABELS = dict(STATES)
RECORD_KIND = "lifecycle"
RECORDED_STATES = frozenset({
    "assignment_proposed", "assignment_accepted", "implementation_started",
    "implementation_completed", "release_authorized", "deployed", "verified_live",
    "operational_acceptance"})
DERIVED_STATES = frozenset(STATE_KEYS) - RECORDED_STATES
NEEDS_REVISIONS = frozenset({
    "implementation_started", "implementation_completed", "release_authorized",
    "deployed", "verified_live"})
NEEDS_OPERATOR_RULING = frozenset({"release_authorized", "operational_acceptance"})
# A review is completed only with a real verdict; NO_RESULT is a run that
# produced none (Codex 9e1e31a7 D2).
REVIEW_VERDICTS = ("PASS", "PASS_WITH_CITATION", "BLOCK")

WORK_ITEM = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_EVIDENCE = 2000
MAX_ENTRIES_PER_STATE = 10


class LifecycleRefused(ValueError):
    def __init__(self, status: int, error: str, message: str):
        super().__init__(message)
        self.status, self.error, self.message = status, error, message


def validate_record(body: dict[str, Any]) -> None:
    """Shape rules that need no database. Raises LifecycleRefused."""
    state = body.get("state")
    if state not in RECORDED_STATES:
        derived = " (read from ATS's own records, never written)" if state in DERIVED_STATES else ""
        raise LifecycleRefused(422, "unknown_state",
                               f"state must be one of {sorted(RECORDED_STATES)}; got {state!r}{derived}")
    if not WORK_ITEM.fullmatch(str(body.get("work_item") or "")):
        raise LifecycleRefused(422, "bad_work_item",
                               "work_item must be a lowercase slug (e.g. slice-b), 1-80 characters")
    evidence = str(body.get("evidence") or "").strip()
    if not evidence or len(evidence) > MAX_EVIDENCE:
        raise LifecycleRefused(422, "bad_evidence",
                               f"evidence is required: what proves this state, 1-{MAX_EVIDENCE} characters")
    revisions = body.get("revisions") or []
    if not isinstance(revisions, list) or len(revisions) > 10:
        raise LifecycleRefused(422, "bad_revisions", "revisions must be a list of at most 10")
    for r in revisions:
        if (not isinstance(r, dict) or not COMMIT.fullmatch(str(r.get("commit") or ""))
                or not str(r.get("repo") or "").strip() or len(str(r.get("repo"))) > 200):
            raise LifecycleRefused(422, "bad_revisions",
                                   "each revision is {repo, commit} with a 7-40 hex commit")
    if state in NEEDS_REVISIONS and not revisions:
        raise LifecycleRefused(422, "revisions_required",
                               f"{state} needs the exact revision(s) it concerns")
    if state in NEEDS_OPERATOR_RULING and not _UUID.fullmatch(str(body.get("operator_ruling_id") or "")):
        raise LifecycleRefused(422, "operator_ruling_required",
                               f"{state} must cite the operator ruling (Echo decision id) that grants it")
    if state == "deployed":
        restarts = body.get("restart_ids") or []
        if (not isinstance(restarts, list) or not restarts or len(restarts) > 10
                or not all(_UUID.fullmatch(str(x)) for x in restarts)):
            raise LifecycleRefused(422, "restart_records_required",
                                   "deployed must cite the restart record(s) (record_restart ids)")
    if state == "assignment_proposed" and not (str(body.get("responsible") or "").strip()
                                               or body.get("responsible_session_id")):
        raise LifecycleRefused(422, "assignee_required",
                               "assignment_proposed must name who is responsible "
                               "(responsible_session_id or responsible)")


def find_ruling(envelope: dict[str, Any], ruling_id: str) -> tuple[dict[str, Any] | None, str]:
    """(ruling, bucket) for `ruling_id` in a ticket's Echo envelope; (None, "") if absent."""
    rulings = ((envelope.get("task_context") or {}).get("operator_rulings") or {})
    for bucket in ("current", "history"):
        for r in rulings.get(bucket) or []:
            if isinstance(r, dict) and str(r.get("id")) == ruling_id:
                return r, bucket
    return None, ""


def ruling_grant_problem(ruling: dict[str, Any] | None, bucket: str, ruling_id: str,
                         ticket_id: int) -> str | None:
    """Why this ruling does not grant a release / acceptance, or None when it does.

    Only a CURRENT operator approval counts: Echo projects a revoked or superseded
    ruling into history with prohibition=False whatever its effect (Codex 9e1e31a7
    D3), so history, BLOCK, WARN and NONE rulings never grant anything."""
    if ruling is None:
        return f"Echo holds no operator ruling {ruling_id} on ticket #{ticket_id}"
    if str(ruling.get("authority") or "") != "operator":
        return f"ruling {ruling_id} is not the operator's (authority {ruling.get('authority')!r})"
    if bucket != "current" or ruling.get("current") is not True or ruling.get("state") != "current":
        return f"ruling {ruling_id} is not current on ticket #{ticket_id} (state {ruling.get('state')!r})"
    if ruling.get("effect") != "ALLOW" or ruling.get("prohibition") is True:
        return f"ruling {ruling_id} is not an approval (effect {ruling.get('effect')!r})"
    return None


def ruling_summary(r: dict[str, Any]) -> dict[str, Any]:
    author = r.get("author") if isinstance(r.get("author"), dict) else {}
    source = r.get("source") if isinstance(r.get("source"), dict) else {}
    return {"id": str(r.get("id")), "effect": r.get("effect"), "state": r.get("state"),
            "authority": r.get("authority"), "created_at": r.get("created_at"),
            "author": author.get("name"), "authenticated": bool(author.get("authenticated")),
            "citation": str(source.get("citation") or "")[:200],
            "ruling": str(r.get("ruling") or "")[:300]}


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def record_entry(decision, recorder) -> dict[str, Any]:
    """One stored lifecycle record as a view entry."""
    try:
        payload = json.loads(decision.chosen or "{}")
    except ValueError:
        payload = {}
    entry = {"source": f"ats lifecycle record {decision.id}", "at": iso(decision.created_at),
             "recorded_by_session_id": decision.session_id,
             "recorded_by_agent": getattr(recorder, "agent", None)}
    for k in ("work_item", "responsible_session_id", "responsible", "revisions", "evidence",
              "operator_ruling", "restarts", "commits_recorded", "refs"):
        if payload.get(k) not in (None, "", [], {}):
            entry[k] = payload[k]
    return entry


def _sid(v: Any) -> str:
    return str(v or "?")[:8]


def _who(state: str, e: dict[str, Any]) -> str:
    """Who acted and who is responsible, per state (Codex 9e1e31a7 D4)."""
    if state == "message_submitted":
        return (f"from {e.get('sender_agent') or '?'} {_sid(e.get('sender_session_id'))} "
                f"to {_sid(e.get('recipient_session_id'))}")
    if state == "message_surfaced":
        return (f"to {e.get('surfaced_to_agent') or '?'} {_sid(e.get('surfaced_to_session_id'))}"
                + (f" via {e['channel']}" if e.get("channel") else ""))
    if state == "message_acknowledged":
        return f"by {e.get('acknowledged_by_agent') or '?'} {_sid(e.get('acknowledged_by'))}"
    if state == "review_completed":
        return (f"reviewer {e.get('reviewer_worker') or '?'} {_sid(e.get('reviewer_session_id'))} "
                f"for {_sid(e.get('requested_by_session_id'))}")
    return f"by {e.get('recorded_by_agent') or '?'} {_sid(e.get('recorded_by_session_id'))}"


def _revs(e: dict[str, Any]) -> str:
    revs = e.get("revisions") or []
    return ", ".join(f"{r.get('repo')}@{str(r.get('commit'))[:12]}" for r in revs[:3]) + (
        f" +{len(revs) - 3} more" if len(revs) > 3 else "")


def format_lifecycle(view: dict[str, Any], esc=lambda s: str(s)) -> str:
    """Concise text: one line per state (latest evidence), then its evidence line.
    `esc` makes stored free text safe for the surface printing it."""
    item = view.get("work_item")
    lines = [f"Ticket #{view.get('ticket_id')} coordination lifecycle "
             f"({'work item ' + esc(item) if item else 'all work items'}; recorded work items: "
             f"{', '.join(esc(w) for w in view.get('work_items') or []) or 'none'})"]
    for n, s in enumerate(view.get("states") or [], 1):
        state = s.get("state")
        entries = s.get("entries") or []
        if not entries:
            lines.append(f"{n:2d} · {s.get('label')}: not recorded")
            continue
        e = entries[0]
        parts = [esc(e.get("at") or "time not recorded"), esc(_who(state, e))]
        if e.get("responsible"):
            parts.append(f"responsible {esc(e['responsible'])}")
        if e.get("verdict"):
            parts.append(f"verdict {esc(e['verdict'])}")
        if e.get("work_item") and not item:
            parts.append(f"item {esc(e['work_item'])}")
        if e.get("revisions"):
            parts.append(f"rev {esc(_revs(e))}")
        if e.get("operator_ruling"):
            r = e["operator_ruling"]
            parts.append(f"ruling {esc(r.get('id'))} ({'authenticated' if r.get('authenticated') else 'not authenticated'})")
        if e.get("restarts"):
            parts.append("restarts " + ", ".join(esc(f"{x.get('unit')} {str(x.get('id'))[:8]}")
                                                 for x in e["restarts"][:3]))
        more = s.get("count", len(entries)) - 1
        lines.append(f"{n:2d} ✓ {s.get('label')}: " + " · ".join(parts)
                     + (f" [+{more} earlier]" if more > 0 else "")
                     + f" [{esc(e.get('source'))}]")
        if e.get("evidence"):
            ev = " ".join(str(e["evidence"]).split())
            lines.append(f"     evidence: {esc(ev[:200])}" + (f"… [+{len(ev) - 200} chars]" if len(ev) > 200 else ""))
    lines.append(f"Rule: {view.get('rule')}.")
    return "\n".join(lines)
