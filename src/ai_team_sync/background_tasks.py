"""Background tasks for ai-team-sync server."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from ai_team_sync import completion_events
from ai_team_sync.config import settings
from ai_team_sync.database import get_db
from ai_team_sync.git_utils import uncommitted_for_scope
from ai_team_sync.admission import ADMISSION_RECORD_KIND
from ai_team_sync.models import (CommitRecord, Decision, Delegation, OverrideRequest,
                                 ScopeLock, Session)
from ai_team_sync.scope_paths import canonical_root
from ai_team_sync.events import broadcast_event

logger = logging.getLogger(__name__)

# Lifecycle bookkeeping the reaper/resurrect pair writes into `summary`. Matched so a
# NEW marker can REPLACE the previous one instead of appending to it (#2445).
#
# WHY REPLACE RATHER THAN APPEND. A long-running interactive session is routinely silent
# for longer than the heartbeat window (the operator is reading, or one tool call is
# slow), so reap -> heartbeat -> resurrect is the NORMAL cycle, not an edge. Each half
# used to append, so N cycles left N markers: measured 2026-08-14 over 1116 live rows,
# 16 sessions carried thrash, 55 resurrect events, worst single session 10 cycles, one
# with 281 characters of machine chatter before any handoff was written. `summary` is
# where a human writes the wrap note, and it was being consumed by bookkeeping.
#
# NOT SILENCED, DE-DUPLICATED: exactly one current marker survives, so #2554's contract
# that a reaped session SAYS SO still holds and its ABSENCE on a clean session still
# means something. The full history is already available as dispatched events
# (session.auto_completed / session.resurrected), which is the event log to read for
# per-cycle detail — a dedicated column would duplicate it.
#
# STRANDED is matched too because it is re-derived on every reap: the new note carries a
# fresh file list, so a stale one must not linger beside it.
# The body is machine-written and pattern-free BY CONTRACT (#2760): a marker
# carries counts and a refusal code, never a lock pattern, because a pattern is
# arbitrary fnmatch syntax and no amount of bracket-matching here makes prose a
# safe container for it. The structured fields on the heartbeat response and the
# session.resurrected event are where a pattern is read.
# The same holds for FILENAMES (#2810): the STRANDED marker carries a count, and
# the names are read from the session.auto_completed event.
_MARKER_START = r"\[(?:auto-completed|resurrected|STRANDED)\b"
# LEGACY (#2810). Rows written before that fix hold the old filename-bearing
# STRANDED marker, whose names may contain ']'. It is matched through the last
# ']' that is followed only by another marker or the end of the summary -- where
# the reaper always wrote it -- without crossing a line or a " [", so text after
# it that is not a marker stays the operator's. Anything else falls through to
# the first-']' form below, which is no worse than before.
_LEGACY_STRANDED = (r"\[STRANDED \d+ uncommitted file\(s\) in scope: "
                    r"(?:(?!\s\[)[^\n])*?\](?=\s*(?:" + _MARKER_START + r"|$))")
_LIFECYCLE_MARKER_RE = re.compile(
    r"\s*(?:" + _LEGACY_STRANDED + "|" + _MARKER_START + r"[^\]]*\])")


def replace_lifecycle_marker(summary: str | None, note: str) -> str:
    """Return `summary` with prior lifecycle markers dropped and `note` appended.

    Operator narrative is preserved verbatim; only the machine markers are rewritten.
    """
    base = _LIFECYCLE_MARKER_RE.sub("", summary or "").strip()
    return f"{base} {note}".strip() if base else note


async def check_expired_locks(db: AsyncSession) -> int:
    """Notify and DELETE expired locks. Returns the number swept.

    Rewritten 2026-06-24: the old version (a) had a real bug — it filtered with
    ``datetime.replace(minute=now.minute - 1)`` which raises ValueError at minute 0
    and is logically meaningless — and (b) only broadcast an event, never deleting
    the lock. Expired locks therefore accumulated as DB cruft forever. Now every
    lock with ``expires_at <= now`` is notified once and removed, so the board
    reflects reality and stale locks stop lingering (up to the 8h TTL was the
    symptom behind 'why are there stale locks').
    """
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(ScopeLock, Session).join(Session).where(ScopeLock.expires_at <= now)
    )
    # Except an EXCLUSIVE lock whose owner is still live (#2741): active, or
    # paused and not silent past the heartbeat window. A mutation grant treats
    # that lock as the owner's claim for as long as the owner lives; sweeping it
    # at the 8h TTL was reproduced turning a refusal into a grant within a
    # minute. An active owner that goes silent is completed by the reaper, which
    # releases it; a PAUSED owner is never reaped, so a silent paused owner's
    # expired exclusive lock is swept here rather than kept forever.
    from ai_team_sync.routers.locks import live_exclusive_owner

    expired = [(lock, session) for lock, session in result.all()
               if not (lock.mode == "exclusive" and live_exclusive_owner(session))]
    for lock, session in expired:
        await broadcast_event(session.id, "lock.expired", {
            "lock_id": lock.id,
            "pattern": lock.pattern,
            "mode": lock.mode,
            "expired_at": lock.expires_at.isoformat(),
        })
        await db.delete(lock)
    if expired:
        await db.commit()
    return len(expired)


async def expire_stale_override_requests(db: AsyncSession) -> int:
    """Flip pending override-requests past their response window to 'expired'.

    The model sets a 15-min ``expires_at`` but nothing ever enforced it, so a
    requester could wait forever on a dead request. Returns the number expired.
    """
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(OverrideRequest)
        .where(OverrideRequest.status == "pending")
        .where(OverrideRequest.expires_at <= now)
    )
    stale = list(result.scalars().all())
    for req in stale:
        req.status = "expired"
        req.responded_at = now
        await broadcast_event(req.requester_session_id, "override.expired", {
            "request_id": req.id,
            "conflicting_pattern": req.conflicting_pattern,
        })
    if stale:
        await db.commit()
    return len(stale)


async def auto_complete_stale_sessions(db: AsyncSession) -> int:
    """Auto-complete 'active' sessions that have gone silent, so their locks don't
    linger and hold the lane after the agent's process is gone.

    Activity = the most recent of: session.started_at, its newest lock/commit/decision,
    and last_heartbeat. Two windows:

    * FAST path — only for sessions that have EVER heartbeated (last_heartbeat set):
      if silent for > session_heartbeat_timeout_minutes (default 20), complete. A live
      client heartbeats every turn, so silence this long means the process is gone.
    * FALLBACK — sessions that never heartbeated (legacy/other clients): the
      session_inactivity_hours window (default 4h). So adding heartbeats is strictly
      never-worse: heartbeating sessions get fast cleanup, everything else behaves as
      a (shorter) version of before. See docs/product-gaps-reaper-and-scope.md Gap 1.
    """
    def _aware(dt):
        # SQLite returns tz-naive datetimes even for timezone=True columns; assume UTC.
        return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt

    from ai_team_sync.routers.locks import acquisition_guard

    now = datetime.now(timezone.utc)
    slow_cutoff = now - timedelta(hours=settings.session_inactivity_hours)
    fast_cutoff = now - timedelta(minutes=settings.session_heartbeat_timeout_minutes)
    paused_cutoff = now - timedelta(days=settings.paused_abandonment_days)

    async def judge(sess) -> tuple[bool, datetime]:
        last_lock = await db.scalar(
            select(func.max(ScopeLock.created_at)).where(ScopeLock.session_id == sess.id))
        last_commit = await db.scalar(
            select(func.max(CommitRecord.created_at)).where(CommitRecord.session_id == sess.id))
        # A work-admission record (#3591) is part of the claim, not evidence
        # that the worker is still active.
        last_decision = await db.scalar(
            select(func.max(Decision.created_at)).where(Decision.session_id == sess.id)
            .where(Decision.record_kind != ADMISSION_RECORD_KIND))
        last_activity = max(
            _aware(t) for t in
            (sess.started_at, last_lock, last_commit, last_decision, sess.last_heartbeat) if t)
        if sess.status == "paused":
            # #3844: a pause is deliberate, so the windows above never apply.
            # Only silence past paused_abandonment_days reads as abandoned, and
            # the pause itself is activity (Codex probe bc2b549a A4). An
            # identity-bound session is never completed automatically: a
            # heartbeat cannot bring it back, so the operator decides.
            if getattr(sess, "bound_worker", ""):
                return False, last_activity
            if sess.paused_at is not None:
                last_activity = max(last_activity, _aware(sess.paused_at))
            return last_activity < paused_cutoff, last_activity
        cutoff = fast_cutoff if sess.last_heartbeat is not None else slow_cutoff
        if await _short_window_child(sess):
            cutoff = fast_cutoff
        return last_activity < cutoff, last_activity

    async def _short_window_child(sess) -> bool:
        """Never heartbeated, delegation over, and resurrectable. An
        identity-bound session cannot be resurrected by a heartbeat (its
        authority ends at completion), so it keeps the 4 h window: a reap
        there could not be undone if the worker was alive (Codex 45dcfbde Q2)."""
        return (sess.last_heartbeat is None and not getattr(sess, "bound_worker", "")
                and await _delegation_over(sess))

    async def _delegation_over(sess) -> bool:
        """#3843: a delegated child that never heartbeated, whose delegation its
        parent closed or rejected or whose lease ran out, waits the heartbeat
        window (20 min) instead of the 4 h one. Nobody may hold its capability
        (its launcher is gone), and 4 h of held locks blocked an
        operator-authorized #2490 launch on 2026-12-02. It is completed by this
        reaper's own path -- journaled locks, completion events -- so a worker
        that was alive after all is resurrected by its first heartbeat."""
        delegation_id = getattr(sess, "delegation_id", None)
        if not delegation_id:
            return False
        d = await db.get(Delegation, delegation_id)
        if d is None:
            return False
        if d.state in ("closed", "rejected"):
            return True
        lease_end = _aware(d.lease_expires_at)
        return lease_end is not None and lease_end < now

    # Pass 1, unserialized reads only: who LOOKS idle, kept as plain values.
    from ai_team_sync import external_reviewer
    candidates = []
    for sess in (await db.execute(
            select(Session).where(Session.status.in_(("active", "paused"))))).scalars().all():
        if external_reviewer.reviewer_identity(sess.agent, sess.developer):
            # This provisioned sender has no engineering scope or process heartbeat.
            continue
        if (await judge(sess))[0]:
            candidates.append((sess.id, getattr(sess, "repo_root", "") or "", sess.scope))

    completed = 0
    # One `git status` per repo_root across the whole sweep, not per session —
    # sessions cluster on the same few repos.
    uncommitted_cache: dict[str, list[str]] = {}
    for session_id, repo_root, raw_scope in candidates:
        # LOOK BEFORE COMPLETING (#2554). Reaping drops the session's locks,
        # and anything it left dirty in a shared repo becomes unattributed:
        # the next session's `git add -A` sweeps it into an unrelated commit,
        # or a checkout destroys it. Measured 2026-08-23 on /opt/anime-studio
        # — four reaped sessions had left 10 uncommitted files (four real
        # fixes plus their passing tests) and NOTHING surfaced them.
        #
        # This has to happen BEFORE the status flip, because the answer is
        # unknowable afterwards: a live `git status` on a session completed
        # hours ago reports whoever is dirty in that repo NOW. It runs outside
        # the writer lock below, so a slow git call never stalls other writers.
        #
        # We still reap. Holding a dead session's locks is worse than
        # reaping it — the lane stays blocked for everyone. What changes is
        # that the stranded work is COUNTED in the summary and NAMED, verbatim,
        # in the stored completion event (durable) and on the live event (#2810).
        stranded: list[str] = []
        measured = False
        try:
            scope = json.loads(raw_scope) if raw_scope else []
            stranded = uncommitted_for_scope(repo_root, scope, uncommitted_cache)
            measured = True
        except Exception:  # noqa: BLE001 — never let the sweep die on a git call
            stranded = []

        # Pass 2, SERIALIZED (#2811). Retirement takes the same guard as every
        # lock grant, commit record, decision and owner completion: the
        # in-process acquisition lock plus the database writer lock (SQLite
        # BEGIN IMMEDIATE, PostgreSQL advisory xact lock). Under it the row and
        # its activity are read again and the verdict is decided and written in
        # one transaction, so any activity either committed before this read
        # (and keeps the session alive) or waits until after the commit (and
        # finds it completed and is refused). Pass 1's verdict is only a hint.
        async with acquisition_guard(db):
            sess = (await db.execute(
                select(Session).where(Session.id == session_id)
                .execution_options(populate_existing=True))).scalar_one_or_none()
            idle, last_activity = ((await judge(sess)) if sess is not None
                                   and sess.status in ("active", "paused") else (False, now))
            if not idle:
                # Nothing written: commit only ends the transaction and frees the
                # writer lock. Not rollback, which would expire every object the
                # caller holds in this session.
                await db.commit()
                continue
            heartbeated = sess.last_heartbeat is not None
            judged_status = sess.status

            # COMPARE-AND-SET (#2811), kept under the guard as defense in depth:
            # complete only the row that was judged -- still active, same
            # last_heartbeat -- and touch nothing (locks, journal, events) when
            # it misses.
            judged = sess.last_heartbeat
            flipped = await db.execute(
                update(Session)
                .where(Session.id == sess.id, Session.status == judged_status,
                       Session.last_heartbeat.is_(None) if judged is None
                       else Session.last_heartbeat == judged)
                .values(status="completed", completed_at=now, auto_completed=True)
                .execution_options(synchronize_session=False))
            if flipped.rowcount != 1:
                await db.commit()  # a zero-row UPDATE: ends the transaction only
                continue
            set_committed_value(sess, "status", "completed")
            set_committed_value(sess, "completed_at", now)
            set_committed_value(sess, "auto_completed", True)
            # Reap is reversible: a late heartbeat can restore this session's
            # locks and inbox. Keep unread ticket claims with it until its
            # capability holder explicitly completes it. Releasing on reap
            # would let a successor act before the original owner resurrects.
            # RELEASE THE LANE -- what the comment above has always claimed.
            # update_session deletes these on completion; the reaper sets
            # status directly on the model and so never did, which meant a
            # REAPED session (the common case for a dead agent, and exactly
            # when the lane matters) kept its locks for the full lock_ttl_hours
            # -- 8h by default. Observed 2026-08-25: session 9d4793db, reaped
            # 4.4h earlier, still held two advisory locks due to expire 9h out.
            released = (await db.execute(
                select(ScopeLock).where(ScopeLock.session_id == sess.id))).scalars().all()
            # Journal BEFORE deleting. The deletion is 06d91b9's fix and is NOT
            # weakened here: the rows still go, so the lane is genuinely free for
            # anyone else while the session is dead. What changes is that a
            # heartbeat disproving this reap can re-take what it took, under the
            # same overlap rule as any other claim (#2760).
            # authority_bearing is deliberately NOT journalled: it is only ever
            # true for an identity-bound session's creation claim, and such a
            # session is refused resurrection outright (#2741), so nothing here
            # can reconstitute a grant.
            # The ANCHOR travels with the claim (#2760 F4). A pattern means
            # something only inside the repo it was authored against, and an
            # ordinary session may be re-anchored by PATCH while it is dead, so
            # restoration compares this against the session's anchor at the time
            # and refuses a claim that would land in another namespace.
            sess.reaped_locks = json.dumps({
                "repo_root": canonical_root(getattr(sess, "repo_root", "") or ""),
                "locks": [
                    {"pattern": l.pattern, "mode": l.mode, "reason": l.reason or "",
                     "expires_at": _aware(l.expires_at).isoformat(),
                     # The ORIGINAL clock travels with the claim. A restored lock
                     # that took `created_at=now` would reset the activity score
                     # this very function computes (max of started_at,
                     # last_heartbeat and the newest lock/commit/decision), so
                     # restoring a lane would buy the session another full
                     # inactivity window it had not earned (#2760).
                     "created_at": _aware(l.created_at).isoformat()}
                    for l in released],
            })
            for lock in released:
                await db.delete(lock)
            # WHO completed it (auto_completed=True, set by the CAS above): a
            # later heartbeat on a reaper-completed session is proof this
            # decision was wrong and resurrects it; the same heartbeat on an
            # operator-completed session must not.
            if judged_status == "paused":
                # #3844: released as abandoned. Reversible like any reap (a
                # heartbeat from a live holder resurrects it), but it never
                # returns as its ticket's owner, so its unread general ticket
                # mail goes to the next owner now instead of waiting with it.
                reason = (f"paused and silent >{settings.paused_abandonment_days}d, "
                          "released as abandoned")
                sess.released_as_abandoned = json.dumps({
                    "kind": "paused_silence", "released_at": now.isoformat(),
                    "last_activity": last_activity.isoformat(),
                    "threshold_days": settings.paused_abandonment_days,
                    "ticket_id": sess.ticket_id, "ticket_role": sess.ticket_role})
                if sess.ticket_id is not None:
                    from ai_team_sync import ticket_roles
                    await ticket_roles.reconcile_ticket_mail(
                        db, sess.ticket_id, sess.creator_uid, holder_id=sess.id)
            elif heartbeated:
                reason = f"silent >{settings.session_heartbeat_timeout_minutes}m (heartbeat lost)"
            elif await _short_window_child(sess):
                # #3843 (Codex 45dcfbde Q3): say the window that actually applied.
                reason = (f"delegated child never heartbeated, delegation over, "
                          f"inactive >{settings.session_heartbeat_timeout_minutes}m")
            else:
                reason = f"inactive >{settings.session_inactivity_hours}h"
            note = f"[auto-completed: {reason}]"
            # A COUNT, never the names (#2810): a filename is arbitrary text,
            # and one containing ']' ended the marker early and grafted the rest
            # onto the summary. The names go on the events below, as a list.
            if stranded:
                note += f" [STRANDED {len(stranded)} uncommitted file(s) in scope]"
                logger.warning("session %s reaped with %d uncommitted file(s) in scope: %r",
                               sess.id, len(stranded), stranded)
            sess.summary = replace_lifecycle_marker(sess.summary, note)
            # A reaped session is a completed session: same v1 event, same
            # outbox, reason 'reaped' (#3537). It used to emit nothing. The
            # stranded names ride in it (#2810); a failed scope check omits them.
            await completion_events.record_completion(
                db, sess, completion_events.REAPED,
                uncommitted_in_scope=stranded if measured else None)
            await db.commit()
        # Told only once it is durable, and outside the writer lock.
        await broadcast_event(session_id, "session.auto_completed", {
            "session_id": session_id, "last_activity": last_activity.isoformat(),
            "reason": reason, "uncommitted_in_scope": stranded,
            "locks_released": len(released)})
        completed += 1
    if completed:
        completion_events.kick()
    return completed


async def run_cleanup_once(db: AsyncSession) -> dict[str, int]:
    """One sweep: expired locks + stale override-requests + stale sessions.

    Shared by the periodic loop AND the explicit startup sweep so a server restart
    immediately reclaims sessions/locks orphaned while it was down (a crashed server
    leaves every session 'active' in the DB; live clients re-heartbeat within a turn,
    dead ones are caught here on the way up instead of lingering)."""
    return {
        "locks_expired": await check_expired_locks(db),
        "override_requests_expired": await expire_stale_override_requests(db),
        "sessions_completed": await auto_complete_stale_sessions(db),
    }


async def run_startup_cleanup() -> dict[str, int]:
    """Explicit one-shot sweep at server startup (see run_cleanup_once)."""
    async for db in get_db():
        result = await run_cleanup_once(db)
        if any(result.values()):
            print(f"[ats] startup cleanup: {result}")
        return result
    return {}


async def cleanup_task_loop():
    """Background loop: sweep expired locks + stale override-requests + stale sessions."""
    while True:
        try:
            async for db in get_db():
                await run_cleanup_once(db)
        except Exception as e:
            print(f"Error in cleanup task: {e}")

        # Wait 1 minute before next check
        await asyncio.sleep(60)


async def completion_delivery_loop():
    """Background loop: deliver due completion events to Echo (#3537).

    Each pass sends what is due and reschedules failures with backoff, so Echo
    being down only delays events; the outbox keeps them.
    """
    while True:
        try:
            async for db in get_db():
                await completion_events.deliver_pending(db)
        except Exception as e:
            logger.warning("completion delivery pass failed: %s", e)
        await asyncio.sleep(30)


_LOOPS: set[asyncio.Task] = set()


async def start_background_tasks():
    """Run an immediate startup sweep, then start the periodic loops."""
    await run_startup_cleanup()
    for loop in (cleanup_task_loop, completion_delivery_loop):
        task = asyncio.create_task(loop())
        _LOOPS.add(task)
