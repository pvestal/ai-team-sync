"""CLI entry point for ai-team-sync (ats command)."""

from __future__ import annotations

from ai_team_sync.git_utils import repo_branch as _repo_branch
import json
import os
import subprocess

import click
import httpx

DEFAULT_SERVER = "http://localhost:8400"


def _repo_root() -> str | None:
    """Git repo root of the current directory, or None if not in a repo.

    Inherited GIT_* variables (GIT_DIR, GIT_WORK_TREE, ...) are dropped so they
    cannot select another checkout (#3841, Codex confirmation 04946ace C2)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True,
            env=env,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def _canonical_repo_root() -> str:
    """The repository the current directory belongs to, as ATS anchors it: the
    MAIN checkout, also from inside a linked worktree (commit_guard.repo_roots),
    so a session started in any worktree of a project gets the anchor the guards
    and the MCP start_session use. '' outside a work tree.

    Inherited GIT_* variables are dropped, as in _repo_root."""
    from ai_team_sync.hooks.commit_guard import repo_roots

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        roots = repo_roots(env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    return roots[1] if roots else ""


def _own_sessions_anchored_to(root: str) -> list[dict]:
    """This client's own ACTIVE sessions anchored to `root`: sessions whose
    capability its keyring holds open. [] when the client or the keyring is
    unknown (a plain shell holds none) or ATS cannot be read."""
    from ai_team_sync import session_pointer as sp
    from ai_team_sync.git_utils import shared_repo_root

    held = sp.open_capability_sessions()
    if not held or not root:
        return []
    try:
        with httpx.Client(timeout=10) as c:
            r = c.get(f"{_server_url()}/api/sessions", params={"status": "active"})
        rows = r.json() if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return []
    rows = rows if isinstance(rows, list) else rows.get("sessions", [])
    return [s for s in rows if s.get("id") in held and s.get("repo_root")
            and shared_repo_root(str(s["repo_root"]).rstrip("/")) == root]


def _finalize_child(server: str, child_id: str, token: str, summary: str) -> str | None:
    """Complete a delegated child with its own capability (#3843).

    Returns None only when ATS answered 200 with the session completed; any
    other answer (a redirect, a refusal, an unreadable body, a transport
    error) is returned as the problem, never reported as success."""
    try:
        with httpx.Client(timeout=30) as c:
            r = c.patch(f"{server}/api/sessions/{child_id}",
                        json={"status": "completed", "summary": summary},
                        headers={"X-ATS-Approval-Token": token})
    except httpx.HTTPError as exc:
        return type(exc).__name__
    if r.status_code != 200:
        return f"HTTP {r.status_code}"
    try:
        status = r.json().get("status")
    except ValueError:
        return "unreadable reply"
    return None if status == "completed" else f"session still {status!r}"


def _handoff_child_locks(server: str, child_id: str, parent_session: str,
                         token: str) -> tuple[int, str]:
    """Hand a finished IMPLEMENT child's live locks to its parent in one
    transaction (#3913), with the child's own capability. If the child already
    completed, the server handled its locks during completion (#3800).

    The server moves locks only between sessions with IDENTICAL stored anchors.
    A child launched with --repo <linked worktree> is anchored to that project's
    main checkout (#3800), as its parent is, so the handoff holds for it too.

    (locks now held by the parent, problem). A problem never stops
    finalization, which gives the server another opportunity to hand off."""
    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(f"{server}/api/locks/transfer",
                       json={"from_session_id": child_id, "to_session_id": parent_session,
                             "reason": "delegated IMPLEMENT finished; handed to its parent"},
                       headers={"X-ATS-Approval-Token": token})
    except httpx.HTTPError as exc:
        return 0, type(exc).__name__
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
            if r.status_code == 409 and isinstance(detail, dict) \
                    and detail.get("error") == "giver_not_live":
                return 0, ""  # Completion may already have moved the locks.
            why = detail.get("message") if isinstance(detail, dict) else str(detail)
        except ValueError:
            why = r.text
        return 0, f"HTTP {r.status_code}: {str(why)[:300]}"
    try:
        body = r.json()
        return len(body.get("transferred") or []) + len(body.get("merged") or []), ""
    except ValueError:
        return 0, "unreadable reply"


def _already_handed_note(server: str, child_id: str, parent_session: str) -> str:
    """What to tell the supervisor's reader when the transfer found nothing to
    move, or '' when there is nothing to say (#3800).

    A child whose session is completed before the supervisor's transfer has
    had its locks dealt with at that completion; `ats delegate` then printed
    nothing, so its output did not say where the delegated files' locks were.

    Read-only, and it reports evidence only (review 69e60e0a, R6): the child's
    status, and how many of the parent's locks carry the server's mark
    "transferred from session <child>". It does not say WHEN or by which route
    such a lock was transferred (an earlier explicit transfer writes the same
    mark), nor who completed the child. A lock merged into one the parent
    already held carries no mark, so zero is reported as "check", never as
    "released". Nothing here can raise: a note must not stand between the
    child's exit and its finalization.
    """
    try:
        with httpx.Client(timeout=15) as c:
            child = c.get(f"{server}/api/sessions/{child_id}")
            body = child.json() if child.status_code == 200 else None
            if not isinstance(body, dict) or body.get("status") != "completed":
                return ""
            locks = c.get(f"{server}/api/locks")
            rows = locks.json() if locks.status_code == 200 else None
        if not isinstance(rows, list):
            return ""
        mark = f"transferred from session {child_id}"
        held = sum(1 for row in rows if isinstance(row, dict)
                   and row.get("session_id") == parent_session
                   and isinstance(row.get("reason"), str) and mark in row["reason"])
    except Exception:  # noqa: BLE001 — advisory text only
        return ""
    if held:
        return (f"{held} lock(s) held by parent session {parent_session} are marked as "
                f"transferred from the child session {child_id}.")
    return (f"note: the child session {child_id} was already completed when the supervisor "
            f"tried to hand its locks over, and none of parent session {parent_session}'s "
            f"locks is marked as transferred from it. They may have been released at that "
            f"completion or merged into locks the parent already held: check the parent's "
            f"locks before committing the child's work.")


def _reject_delegation(server: str, delegation_id: str, parent_session: str,
                       verdict: str) -> bool:
    """Close a delegation as rejected by its parent; True when ATS confirmed (#3843)."""
    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(f"{server}/api/delegations/{delegation_id}/close",
                       json={"state": "rejected", "verdict": verdict,
                             "actor_session_id": parent_session})
    except httpx.HTTPError:
        return False
    return r.status_code == 200


def _load_team_config() -> dict:
    """Load .ai-team-sync.toml from repo root if it exists."""
    from ai_team_sync.config import load_team_config
    root = _repo_root()
    if root:
        from pathlib import Path
        return load_team_config(Path(root))
    return {}


def _server_url() -> str:
    env = os.environ.get("ATS_SERVER_URL")
    if env:
        return env
    team = _load_team_config()
    return team.get("server", {}).get("url", DEFAULT_SERVER)


def _get_developer() -> str:
    """Get developer name from env, team config, or git config."""
    name = os.environ.get("ATS_DEVELOPER")
    if name:
        return name
    team = _load_team_config()
    toml_name = team.get("developer", {}).get("name")
    if toml_name:
        return toml_name
    try:
        result = subprocess.run(
            ["git", "config", "user.name"], capture_output=True, text=True, check=True
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def _get_branch() -> str:
    """Get current git branch."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


def _detect_agent() -> str:
    """Detect which AI agent is active from environment hints.

    Resolution order:
      1. ATS_AGENT explicit override — the reliable path for ANY agent
         (e.g. ATS_AGENT=codex, ATS_AGENT=ollama:qwen2.5-coder). Set this in
         the agent's environment when it lacks a stable auto-detect signature.
      2. Known auto-detected env signatures.
      3. "unknown".
    """
    # #2517: this was a rotted copy — it missed CLAUDECODE (no underscore),
    # so `ats session start` from a Claude Code shell registered 'unknown'.
    # One detection now lives in session_pointer; keep this name for callers.
    from ai_team_sync import session_pointer as sp
    return sp.detect_agent()


def _own_session_hint(resp: httpx.Response) -> str:
    """For a scope_conflict whose holder is one of THIS client's own sessions
    (#3913): what to do instead. The server's "coordinate with that session or
    request_override" is advice about somebody else's claim. '' otherwise."""
    try:
        detail = resp.json().get("detail")
        if not isinstance(detail, dict) or detail.get("error") != "scope_conflict":
            return ""
        from ai_team_sync import session_pointer as sp

        held = sp.open_capability_sessions()
        mine = [c for c in detail.get("conflicts") or [] if c.get("session_id") in held]
    except Exception:  # noqa: BLE001 — a hint must never mask the refusal
        return ""
    if not mine:
        return ""
    lines = ["The holder is one of your own sessions. You do not need a second session "
             "for the same files:"]
    for c in mine[:5]:
        sid, pat = c["session_id"], c.get("existing_pattern") or "PATTERN"
        lines.append(f"  session {sid} holds '{pat}'")
        lines.append(f"    work under it:      ats lock add PATTERN --session-id {sid}")
        lines.append(f"    or hand it over:    ats lock transfer '{pat}' --from {sid} "
                     f"--to <session>   (no unclaimed interval)")
    return "\n".join(lines)


def _api(method: str, path: str, **kwargs) -> httpx.Response:
    url = f"{_server_url()}/api{path}"
    with httpx.Client(timeout=10) as client:
        resp = getattr(client, method)(url, **kwargs)
        if resp.status_code >= 400:
            click.echo(f"Error {resp.status_code}: {resp.text}", err=True)
            hint = _own_session_hint(resp)
            if hint:
                click.echo(hint, err=True)
            raise SystemExit(1)
        return resp


@click.group()
def cli():
    """ai-team-sync: Change management for AI-assisted teams."""
    pass


# --- Session commands ---

@cli.group()
def session():
    """Manage working sessions."""
    pass


@session.command("start")
@click.option("--scope", "-s", multiple=True, required=True, help="Scope glob pattern (repeatable)")
@click.option("--desc", "-d", default="", help="Description of what you're working on")
@click.option("--agent", "-a", default=None, help="Agent name (auto-detected if omitted)")
@click.option("--no-lock", is_flag=True, help="Don't auto-create scope locks")
@click.option("--exclusive", is_flag=True, help="Create exclusive locks (block overlapping sessions)")
def session_start(scope, desc, agent, no_lock, exclusive):
    """Start a new working session and announce scope to the team."""
    lock_mode = "exclusive" if exclusive else "advisory"

    try:
        # #2517: the label MUST carry the live Claude session token — the lock
        # guard attributes sessions by matching the hook cid against it. A bare
        # label here created rows the guard read as "another ACTIVE session",
        # self-blocking the caller and worsening on every re-register.
        from ai_team_sync import session_pointer as sp
        resp = _api("post", "/sessions", json={
            "developer": _get_developer(),
            "agent": sp.agent_label(agent) if agent else sp.agent_label(),
            "scope": list(scope),
            "description": desc,
            "branch": _get_branch(),
            "auto_lock": not no_lock,
            "lock_mode": lock_mode,
            # #3913: without the anchor the session is "unanchored legacy" and
            # its repo-relative patterns match the same path in EVERY
            # repository. The MCP start_session has always sent it.
            "repo_root": _canonical_repo_root(),
        })
    except SystemExit:
        # Error already printed by _api
        raise
    data = resp.json()
    click.echo(f"Session started: {data['id']}")
    click.echo(f"  Developer: {data['developer']}")
    click.echo(f"  Scope: {', '.join(data['scope'])}")
    click.echo(f"  Branch: {data['branch']}")
    click.echo(f"  Repository: {data.get('repo_root') or '<unanchored: not in a git work tree>'}")
    if data.get("lock_count"):
        click.echo(f"  Locks created: {data['lock_count']}")

    # Save session ID for other commands
    _save_active_session(data["id"])
    token = resp.headers.get("X-ATS-Approval-Token", "")
    # ADDED to the keyring beside any capability already held (#3593): a
    # second `ats session start` never invalidates the first session's.
    try:
        sp.save_approval_token(data["id"], token, cid=data["id"])
        sp.save_approval_token(data["id"], token)
    except sp.CapabilityStoreError as exc:
        click.echo(f"error: session {data['id']} was created, but its capability could "
                   f"not be saved ({exc}); this shell cannot pause or complete it.", err=True)
        raise SystemExit(1)


def _session_capability(sid: str) -> str:
    """The capability for EXACTLY `sid` (#3593), or an explicit refusal. Never
    another session's, and never an empty header sent in hope."""
    from ai_team_sync import session_pointer as sp
    try:
        token = sp.load_approval_token(sid, cid=sid) or sp.load_approval_token(sid)
    except sp.CapabilityStoreError as exc:
        click.echo(f"Capability keyring refused for session {sid}: {exc}", err=True)
        raise SystemExit(1)
    if not token:
        click.echo(f"No capability for session {sid} is held by this client; another "
                   f"session's capability is never used in its place.", err=True)
        raise SystemExit(1)
    return token


def _holds_capability(sid: str) -> bool:
    from ai_team_sync import session_pointer as sp
    try:
        return bool(sp.load_approval_token(sid, cid=sid) or sp.load_approval_token(sid))
    except sp.CapabilityStoreError:
        return False


@session.command("pause")
@click.option("--session-id", default="", help=(
    "The exact session to pause; it must be one whose capability this client "
    "holds. Omit to pause the pointer's session."))
def session_pause(session_id):
    """Pause the current session (keeps locks)."""
    sid = session_id or _load_active_session()
    if not sid:
        click.echo("No active session. Start one with: ats session start", err=True)
        raise SystemExit(1)
    token = _session_capability(sid)
    _api("patch", f"/sessions/{sid}", json={"status": "paused"},
         headers={"X-ATS-Approval-Token": token})
    click.echo(f"Session {sid[:8]}... paused (locks retained)")


@session.command("complete")
@click.option("--summary", "-m", default=None, help="Session summary")
@click.option("--session-id", default="", help=(
    "The exact session to complete. Authoritative: refused if this process's own "
    "pointer names a different LIVE session. Omit for the legacy pointer path."))
def session_complete(summary, session_id):
    """Complete a session, release locks, notify team.

    Parity with the MCP tool: targeting is part of the contract, not a CLI
    convenience, so a worker can name the session it means from either surface.
    """
    from ai_team_sync import session_pointer as sp
    from ai_team_sync.session_target import resolve_completion_target

    pointer_id, pointer_source = sp.resolve_pointer_source()
    default_pointer_id = pointer_id
    # A session whose own capability this client holds is this client's own
    # (#3593): naming it is not a disagreement with the pointer, which only
    # selects a default. Any other explicit id still meets the conflict rule.
    if session_id and pointer_id != session_id and _holds_capability(session_id):
        pointer_id, pointer_source = session_id, "per_session"
    live = None
    if session_id and pointer_id and pointer_id != session_id:
        try:
            with httpx.Client(timeout=10) as c:
                r = c.get(f"{_server_url()}/api/sessions/{pointer_id}")
            live = r.status_code == 200 and r.json().get("status") == "active"
        except Exception:  # noqa: BLE001 — unknown stays LIVE, fail closed
            live = None

    target = resolve_completion_target(
        explicit_id=session_id or None, pointer_id=pointer_id,
        pointer_source=pointer_source, pointer_names_live_session=live)
    if not target.ok:
        click.echo(target.refusal, err=True)
        raise SystemExit(1)
    if target.conflict:
        click.echo(f"note: {target.conflict}", err=True)
    sid = target.session_id

    if summary is None:
        summary = click.prompt("Session summary (what did you accomplish?)", default="")

    token = _session_capability(sid)
    resp = _api("patch", f"/sessions/{sid}",
                json={"status": "completed", "summary": summary},
                headers={"X-ATS-Approval-Token": token})
    after = resp.json()
    # The capability is deliberately KEPT: a completed sender may still
    # readdress its unread direct message (routers/messages.readdress_message).
    # It is marked completed, which only makes it evictable (#3593).
    for cid in (sid, None):
        try:
            sp.mark_capability_state(sid, sp.CAP_COMPLETED, cid=cid)
        except sp.CapabilityStoreError as exc:
            click.echo(f"note: capability keyring not updated ({exc})", err=True)
    # Only drop the pointer when it was OUR session; clearing it after completing
    # some other row would strand this process's own id.
    if not session_id or session_id == default_pointer_id:
        _clear_active_session()
    from ai_team_sync.delegation import completion_locks_line
    click.echo(f"Session completed: {after.get('id')} "
               f"(agent {after.get('agent')}, status {after.get('status')}, "
               f"completed_at {after.get('completed_at')}). "
               f"{completion_locks_line(after.get('lock_handoff'))}")


@session.command("list")
@click.option("--all", "show_all", is_flag=True, help="Show all sessions, not just active")
def session_list(show_all):
    """List active sessions across the team."""
    params = {} if show_all else {"status": "active"}
    resp = _api("get", "/sessions", params=params)
    sessions = resp.json()

    if not sessions:
        click.echo("No active sessions.")
        return

    for s in sessions:
        scope = ", ".join(s["scope"]) if s["scope"] else "no scope"
        status_icon = {"active": "*", "paused": "||", "completed": "ok"}.get(s["status"], "?")
        click.echo(f"  [{status_icon}] {s['developer']} ({s['agent']}) — {scope}")
        if s["description"]:
            click.echo(f"      {s['description']}")
        click.echo(f"      branch: {s['branch']}  locks: {s['lock_count']}  decisions: {s['decision_count']}")


# --- Lock commands ---

@cli.group()
def lock():
    """Manage scope locks."""
    pass


@lock.command("check")
@click.argument("paths", nargs=-1, required=True)
def lock_check(paths):
    """Check if paths conflict with any active locks."""
    resp = _api("post", "/locks/check", json={"paths": list(paths)})
    results = resp.json()

    any_locked = False
    for r in results:
        if r["locked"]:
            any_locked = True
            icon = "BLOCKED" if r["mode"] == "exclusive" else "WARNING"
            why = f' — "{r["reason"]}"' if r.get("reason") else ""
            holder = f"{r.get('agent') or 'unknown agent'} (session {r.get('session_id') or '?'}, operator {r['developer']})"
            click.echo(f"  [{icon}] {r['path']} — locked by {holder} (pattern: {r['pattern']}){why}")
        else:
            click.echo(f"  [ok] {r['path']}")

    if any_locked:
        raise SystemExit(1)


@lock.command("add")
@click.argument("pattern")
@click.option("--mode", type=click.Choice(["advisory", "exclusive"]), default="advisory",
              help="advisory (warn on overlap) or exclusive (block overlap)")
@click.option("--reason", default="", help="Why this path is locked (shown to anyone it blocks)")
@click.option("--session-id", default="", help=(
    "The exact session to attach the lock to; it must be one whose capability this "
    "client holds. Omit to use the pointer's session, or, when that one is anchored "
    "to another repository, this client's one session anchored here."))
def lock_add(pattern, mode, reason, session_id):
    """Add a scope lock to the current session.

    PATTERN must be a path glob (e.g. 'src/**', 'pkg/foo.py'), not prose — put the
    description in --reason. The server rejects prose patterns.

    A pattern is relative to its session's repository (#3913). Run from a
    checkout of a different repository than the pointer's session is anchored
    to, the lock goes to this client's session anchored HERE when there is
    exactly one, and is refused otherwise: it would claim the path in the wrong
    repository and leave this one unclaimed.
    """
    if session_id:
        if not _holds_capability(session_id):
            click.echo(f"No capability for session {session_id} is held by this client; "
                       f"a lock is attached only to one of its own sessions.", err=True)
            raise SystemExit(1)
        sid = session_id
    else:
        sid = _own_active_session()
        if not sid:
            click.echo("No active session. Start one first with: ats session start", err=True)
            raise SystemExit(1)
        sid = _session_for_this_repository(sid, pattern)
    resp = _api("post", "/locks", json={
        "session_id": sid, "pattern": pattern, "mode": mode, "reason": reason,
    })
    lock = resp.json()
    why = f" — {reason}" if reason else ""
    click.echo(f"Locked {lock['pattern']} ({lock['mode']}){why}")


def _own_active_session() -> str | None:
    """The session a lock is attached to when none is named: this client's OWN.

    $ATS_SESSION_ID and the per-client pointer are this client's. The shared
    ~/.ats_session names whichever session on the box wrote it last (another
    client of the same OS account), so it counts only when this client holds
    that session's capability; otherwise the command is refused rather than
    claim files for somebody else's session (review 44eef7d0, finding on claim e)."""
    from ai_team_sync import session_pointer as sp

    try:
        sid, source = sp.resolve_pointer_source()
    except Exception:  # noqa: BLE001
        sid, source = None, ""
    if sid and source in ("env", "per_session"):
        return sid
    if not sid:
        try:
            with open(_session_file()) as f:
                sid = f.read().strip() or None
        except OSError:
            sid = None
    if not sid:
        return None
    # A Claude/Codex client is judged by ITS OWN keyring. (The CLI also files
    # each capability under the session's own id for plain shells, which have
    # no client id; that store is shared by every client of the account, so it
    # proves nothing about which client owns the session.)
    client = (sp.claude_session_id() or "").strip()
    owned = sid in sp.open_capability_sessions(client) if client else _holds_capability(sid)
    if owned:
        return sid
    click.echo(
        f"Refused: the only session pointer is the shared one, and it names {sid}, a "
        f"session this client holds no capability for (another client of this account "
        f"wrote it last). A lock is attached only to one of your own sessions: pass "
        f"--session-id, or start a session (ats session start).", err=True)
    raise SystemExit(1)


def _session_for_this_repository(pointer_sid: str, pattern: str) -> str:
    """The session a lock taken in the current directory belongs to (#3913).

    `pointer_sid` when it is unanchored (legacy), when the current directory is
    not in a git work tree, or when both name the same repository. Otherwise
    this client's ONE active session anchored here, announced; with none or
    several, an explicit refusal that names the choices."""
    from ai_team_sync.git_utils import shared_repo_root

    here = _canonical_repo_root()
    if not here:
        return pointer_sid
    try:
        with httpx.Client(timeout=10) as c:
            r = c.get(f"{_server_url()}/api/sessions/{pointer_sid}")
        anchored = str((r.json() or {}).get("repo_root") or "") if r.status_code == 200 else ""
    except (httpx.HTTPError, ValueError):
        anchored = ""
    anchored = shared_repo_root(anchored.rstrip("/")) if anchored else ""
    if not anchored or anchored == here:
        return pointer_sid
    mine = [s for s in _own_sessions_anchored_to(here) if s.get("id") != pointer_sid]
    if len(mine) == 1:
        click.echo(f"note: the pointer's session {pointer_sid} is anchored to {anchored}; "
                   f"using this client's session {mine[0]['id']} anchored to {here}.", err=True)
        return mine[0]["id"]
    click.echo(
        f"Refused: the pointer's session {pointer_sid} is anchored to {anchored}, but this "
        f"directory belongs to {here}.\nA lock pattern is relative to its session's "
        f"repository, so '{pattern}' would be claimed in {anchored} and stay unclaimed here.",
        err=True)
    if mine:
        click.echo("This client holds several sessions anchored here; name one:", err=True)
        for s in mine:
            click.echo(f"  ats lock add {pattern} --session-id {s['id']}"
                       f"   # {s.get('branch') or '-'}: {(s.get('description') or '')[:60]}",
                       err=True)
    else:
        click.echo(f"This client holds no session anchored to {here}. Start one from this "
                   f"checkout (ats session start -s {pattern} -d ...), or pass --session-id "
                   f"for one of your own sessions.", err=True)
    raise SystemExit(1)


@lock.command("transfer")
@click.argument("patterns", nargs=-1)
@click.option("--from", "from_session", default="", help=(
    "The session giving up the locks; this client must hold its capability. "
    "Omit for the pointer's session."))
@click.option("--to", "to_session", required=True, help="The ACTIVE session receiving them.")
@click.option("--reason", default="", help="Why (recorded on each transferred lock).")
def lock_transfer(patterns, from_session, to_session, reason):
    """Hand live locks to another session with no unprotected interval (#3913).

    PATTERNS are the lock patterns to move; none = every transferable lock the
    giving session holds. Both sessions must be anchored to the same repository.
    The locks are re-pointed in one transaction: the paths are never unclaimed,
    unlike completing a session and re-taking its locks from another.
    """
    giver = from_session or _load_active_session()
    if not giver:
        click.echo("No session to transfer from: pass --from, or start a session.", err=True)
        raise SystemExit(1)
    token = _session_capability(giver)
    url = f"{_server_url()}/api/locks/transfer"
    with httpx.Client(timeout=30) as client:
        resp = client.post(url, json={
            "from_session_id": giver, "to_session_id": to_session,
            "patterns": list(patterns), "reason": reason,
        }, headers={"X-ATS-Approval-Token": token})
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = resp.text
        message = detail.get("message") if isinstance(detail, dict) else detail
        click.echo(f"Transfer refused ({resp.status_code}): {message}", err=True)
        raise SystemExit(1)
    out = resp.json()
    click.echo(f"Transferred {len(out['transferred'])} lock(s) from {out['from_session_id']} "
               f"to {out['to_session_id']}"
               + (f" in {out['repo_root']}" if out.get("repo_root") else "") + ".")
    for t in out["transferred"]:
        click.echo(f"  moved   {t['pattern']} ({t['mode']})")
    for m in out["merged"]:
        click.echo(f"  merged  {m['pattern']} ({m['mode']}) — the receiver already held it")
    for r in out["retained"]:
        click.echo(f"  kept    {r['pattern']} ({r['mode']}) — {r['why']}; still the giver's")


@lock.command("list")
def lock_list():
    """List all active scope locks."""
    resp = _api("get", "/locks")
    locks = resp.json()

    if not locks:
        click.echo("No active locks.")
        return

    for l in locks:
        why = f"  reason: {l['reason']}" if l.get("reason") else ""
        click.echo(f"  {l['pattern']} ({l['mode']}) — {l.get('developer', '?')}  expires: {l['expires_at']}{why}")


def _default_db_path() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if url.startswith("sqlite") and ":///" in url:
        return url.split(":///", 1)[1]
    return os.path.expanduser("~/.local/share/ai-team-sync/ats.db")


@lock.command("preflight-deploy")
@click.option("--db", "db_path", default=None,
              help="ATS SQLite database, opened read-only (default: $DATABASE_URL, "
                   "else ~/.local/share/ai-team-sync/ats.db)")
def lock_preflight_deploy(db_path):
    """Before deploying #3581: list live locks its placement makes repo-wide or
    broad, or that no edit guard can honour. Reads only; changes no lock.
    Exits 1 when any is found."""
    from ai_team_sync.repo_files import live_lock_rows, placement_hazards

    path = db_path or _default_db_path()
    rows = live_lock_rows(path)
    hazards = placement_hazards(rows)
    click.echo(f"{len(rows)} live lock(s) in {path} (read-only); {len(hazards)} hazard(s).")
    for h in hazards:
        click.echo(f"  [{h['hazard']}] session {h['session_id']} ({h['agent']}) "
                   f"{h['mode']} '{h['pattern']}' anchored {h['repo_root'] or '<unanchored>'}")
        click.echo(f"      {h['detail']}")
    if hazards:
        raise SystemExit(1)


# --- Decision commands ---

@cli.group()
def decision():
    """Log design decisions."""
    pass


@decision.command("log")
@click.argument("title")
@click.option("--chosen", "-c", required=True, help="What was chosen")
@click.option("--rejected", "-r", default=None, help="What was rejected")
@click.option("--reason", default="", help="Why this choice was made")
@click.option("--files", "-f", multiple=True, help="Affected files")
def decision_log(title, chosen, rejected, reason, files):
    """Log a design decision made during the current session."""
    sid = _load_active_session()
    if not sid:
        click.echo("No active session. Start one first.", err=True)
        raise SystemExit(1)

    _api("post", "/decisions", json={
        "session_id": sid,
        "title": title,
        "chosen": chosen,
        "rejected": rejected,
        "reasoning": reason,
        "files": list(files),
    })
    click.echo(f"Decision logged: {title}")


@decision.command("list")
@click.option("--all", "show_all", is_flag=True,
              help="Show the whole team's decision log, not just the active session's")
def decision_list(show_all):
    """List recent decisions.

    Defaults to the active session's decisions; pass --all to read the
    team-wide log (what other agents have decided) regardless of your session.
    """
    sid = None if show_all else _load_active_session()
    params = {"session_id": sid} if sid else {}
    resp = _api("get", "/decisions", params=params)
    decisions = resp.json()

    if not decisions:
        click.echo("No decisions logged.")
        return

    for d in decisions:
        click.echo(f"  {d['title']}")
        click.echo(f"    Chose: {d['chosen']}")
        if d.get("rejected"):
            click.echo(f"    Rejected: {d['rejected']}")
        if d.get("reasoning"):
            click.echo(f"    Why: {d['reasoning']}")


# --- Status commands ---

@cli.command()
def status():
    """Show your active session and any conflicts."""
    sid = _load_active_session()
    if not sid:
        click.echo("No active session. Start one with: ats session start -s 'src/**' -d 'description'")
        return

    resp = _api("get", f"/sessions/{sid}")
    s = resp.json()
    click.echo(f"Active session: {s['id'][:8]}...")
    click.echo(f"  Scope: {', '.join(s['scope'])}")
    click.echo(f"  Branch: {s['branch']}")
    click.echo(f"  Locks: {s['lock_count']}  Decisions: {s['decision_count']}  Commits: {s['commit_count']}")


@cli.command()
def team():
    """Show all active sessions across the team."""
    resp = _api("get", "/sessions", params={"status": "active"})
    sessions = resp.json()

    if not sessions:
        click.echo("No one is currently working.")
        return

    click.echo(f"{len(sessions)} active session(s):\n")
    for s in sessions:
        scope = ", ".join(s["scope"]) if s["scope"] else "no scope"
        click.echo(f"  {s['developer']} ({s['agent']})")
        click.echo(f"    Scope: {scope}")
        click.echo(f"    Branch: {s['branch']}")
        click.echo(f"    Locks: {s['lock_count']}  Decisions: {s['decision_count']}")
        click.echo()


# --- Hooks management ---

@cli.group()
def hooks():
    """Manage git hooks for ai-team-sync."""
    pass


@hooks.command("install")
@click.argument("repo", required=False, default=".")
@click.option("--hook", "hook_names", multiple=True,
              help="Hook to install (repeatable). Default: pre-commit pre-merge-commit. "
                   "Also: prepare-commit-msg, post-commit, post-checkout.")
@click.option("--python", "python", default=None,
              help="Interpreter the hooks run (default: this one).")
@click.option("--force", is_flag=True, hidden=True,
              help="Accepted for compatibility; install never overwrites a foreign hook.")
def hooks_install(repo, hook_names, python, force):
    """Install ATS git hooks for REPO (default: current directory).

    Hooks go to the COMMON git dir, so every worktree of the repository is
    covered. An existing hook is never clobbered: a guard hook is preserved as
    <hook>.ats-chained and runs first; a post hook is only appended to.
    Idempotent. What the guards cover and cannot cover: docs/commit-guard.md.
    """
    from ai_team_sync import git_hook_install as ghi

    try:
        report = ghi.install(repo, tuple(hook_names) or ghi.DEFAULT_HOOKS, python)
    except ghi.InstallError as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)
    for line in report.lines():
        click.echo(line)
    if report.skipped:
        raise SystemExit(2)


@hooks.command("uninstall")
@click.argument("repo", required=False, default=".")
def hooks_uninstall(repo):
    """Remove ATS git hooks from REPO and restore any hook they chained."""
    from ai_team_sync import git_hook_install as ghi

    try:
        actions = ghi.uninstall(repo)
    except ghi.InstallError as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)
    if actions:
        for line in actions:
            click.echo(line)
    else:
        click.echo("No ai-team-sync hooks found.")


# --- Session file helpers ---

def _session_file() -> str:
    # Through session_pointer so $ATS_STATE_DIR isolates a delegated child.
    try:
        from ai_team_sync import session_pointer as sp
        return str(sp.global_pointer_path())
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".ats_session")


def _save_active_session(session_id: str):
    with open(_session_file(), "w") as f:
        f.write(session_id)
    # #2517: the global file names whichever session wrote it last, so with two
    # concurrent sessions `ats status` flapped between "no active session" and
    # someone else's id. The per-cid pointer (session_pointer) is authoritative
    # when a Claude session id is known; the global file stays for hookless use.
    try:
        from ai_team_sync import session_pointer as sp
        sp.save_pointer(session_id)
    except Exception:
        pass


def _load_active_session() -> str | None:
    try:
        from ai_team_sync import session_pointer as sp
        sid = sp.resolve_pointer()
        if sid:
            return sid
    except Exception:
        pass
    try:
        with open(_session_file()) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def _clear_active_session():
    try:
        os.remove(_session_file())
    except FileNotFoundError:
        pass
    # #2517: also drop the per-cid pointer, or `ats status` keeps resolving the
    # session that was just completed (the pointer outliving the row is the
    # same stale-identity class the save/load wiring fixed).
    try:
        from ai_team_sync import session_pointer as sp
        sp.clear_pointer()
    except Exception:
        pass


@cli.command()
def init():
    """Set up ai-team-sync for this repo. Creates .ai-team-sync.toml and validates the server."""
    root = _repo_root()
    if not root:
        click.echo("Not inside a git repository. Run this from your project root.", err=True)
        raise SystemExit(1)

    click.echo("ai-team-sync setup\n")

    # Gather settings
    server_url = click.prompt("Server URL", default=DEFAULT_SERVER)
    git_name = "unknown"
    try:
        result = subprocess.run(
            ["git", "config", "user.name"], capture_output=True, text=True, check=True
        )
        git_name = result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    dev_name = click.prompt("Your name", default=git_name)
    lock_mode = click.prompt("Default lock mode", default="advisory", type=click.Choice(["advisory", "exclusive"], case_sensitive=False))

    # Write config
    config_path = os.path.join(root, ".ai-team-sync.toml")
    toml_content = f"""# ai-team-sync team configuration
# Commit this file so your team shares the same settings.

[server]
url = "{server_url}"

[developer]
name = "{dev_name}"

[locks]
default_mode = "{lock_mode}"
"""
    with open(config_path, "w") as f:
        f.write(toml_content)
    click.echo(f"\nWrote {config_path}")

    # Validate server connection
    click.echo(f"\nConnecting to {server_url}...")
    try:
        with httpx.Client(timeout=5) as client:
            resp = client.get(f"{server_url}/health")
            if resp.status_code == 200:
                click.echo("  Server is running.\n")
            else:
                click.echo(f"  Server returned {resp.status_code} — check the URL.\n", err=True)
    except httpx.ConnectError:
        click.echo("  Could not connect. Start the server with: ats-server\n", err=True)
    except Exception as e:
        click.echo(f"  Connection failed: {e}\n", err=True)

    # Show quick start
    click.echo("Ready! Here's how to use it:\n")
    click.echo("  # Tell your team what you're working on")
    click.echo("  ats session start -s 'src/auth/**' -d 'Refactoring auth module'")
    click.echo()
    click.echo("  # See what everyone is doing")
    click.echo("  ats team")
    click.echo()
    click.echo("  # Check if a file is locked by a teammate")
    click.echo("  ats lock check src/auth/login.py")
    click.echo()
    click.echo("  # Log why the AI chose a particular approach")
    click.echo("  ats decision log 'Chose X over Y' -c 'X' -r 'Y' --reason 'because...'")
    click.echo()
    click.echo("  # Finish up — releases locks, notifies team")
    click.echo("  ats session complete -m 'Done, auth refactored'")
    click.echo()
    click.echo(f"  # Web dashboard (if server is running)")
    click.echo(f"  open {server_url}/dashboard")


# ---------------------------------------------------------------------------
# delegate — bounded worker-to-worker work, through ATS rather than a raw shell
# ---------------------------------------------------------------------------

class _SpawnRefused(RuntimeError):
    """The child must not be spawned, but its records already exist.

    Raised inside the spawn block so one finalization path serves every
    terminal outcome: a refused spawn leaves no orphan for the same reason a
    crashed one does not.
    """


@cli.command("delegate")
@click.option("--task", "parent_task", default="", help="Parent task id this serves, e.g. 2654")
@click.option("--parent-session", default="", help="Delegating session id (default: your current one)")
@click.option("--worker", default="claude-code", help="Worker to delegate to")
@click.option("--mode", type=click.Choice(["READ_ONLY", "IMPLEMENT", "VERIFY"]),
              default="READ_ONLY", help="Authority envelope granted to the child")
@click.option("--scope", "-s", multiple=True, help="Scope glob (repeatable); IMPLEMENT only")
@click.option("--repo", default="", help="Absolute repo root")
@click.option("--objective", "-o", required=True, help="The ONE question or change")
@click.option("--acceptance", "-a", required=True, help="What a satisfactory answer must contain")
@click.option("--lease-minutes", default=30, show_default=True)
@click.option("--dry-run", is_flag=True, help="Create the record and print the child packet; launch nothing")
@click.option("--review-tests", default="", help=(
    "VERIFY only: pytest selection (one shell-quoted string) that ATS runs on the "
    "reviewed commit inside the kernel sandbox BEFORE the child launches; the log, "
    "exit status and manifest go into the child's packet and the delegation's "
    "evidence (#3656)"))
@click.option("--review-repo", default="",
              help="Tree whose repository --review-tests runs in (default: --repo), for a "
                   "change whose acceptance needs another repository's tests")
@click.option("--review-sha", default="HEAD", show_default=True,
              help="Commit (in --review-repo) that --review-tests runs on")
@click.option("--review-base", default="",
              help="Also run --review-tests on this base commit and diff the failures")
@click.option("--review-timeout", default=30, show_default=True,
              help="Minutes allowed per --review-tests run")
def delegate(parent_task, parent_session, worker, mode, scope, repo, objective,
             acceptance, lease_minutes, dry_run, review_tests, review_repo,
             review_sha, review_base, review_timeout):
    """Delegate a bounded subproblem to another worker.

    The delegating worker keeps ownership throughout: this creates a CHILD
    record, never a handoff. The child is launched with the mode's own harness
    restrictions and receives a freshly built packet — the parent's conversation
    is deliberately NOT inherited, so one worker's intermediate reasoning cannot
    contaminate the next, and the exchange stays reproducible from the record.
    """
    import sys
    from ai_team_sync.launch_spec import (SPEC_VERSION, RoutingFailure,
                                          build_launch, validate_launchable)
    from ai_team_sync.briefs import fetch_tower_task_envelope
    from ai_team_sync.delegation_packet import build_child_packet

    server = _server_url()
    parent_session = parent_session or (_load_active_session() or "")
    if not parent_session:
        click.echo("No parent session. Run `ats session start` first.", err=True)
        sys.exit(1)
    repo = repo or (_repo_root() or "")

    # Resolve the launcher BEFORE creating any record. Two reasons, both learned
    # the hard way. A worker that cannot be launched must leave no delegation row
    # and no child session behind for a spawn that never happened. And the binary
    # is resolved HERE, in the parent, because that is the one identity value the
    # child cannot influence -- child_env force-sets ATS_AGENT, so the child's own
    # answer to "who are you" is just the parent's label read back.
    try:
        _spec, resolved_binary = validate_launchable(worker, mode, repo=repo)
    except RoutingFailure as exc:
        click.echo(f"delegation refused (routing failure): {exc}", err=True)
        sys.exit(3)

    # The CURRENT task's authority, fetched before anything is created so a
    # missing envelope costs no records. A delegation that NAMES a task and then
    # launches without its acceptance criteria is worse than one with no task at
    # all: the packet still says "parent task: 2649", so the child reasonably
    # assumes the constraints arrived with it and reconstructs them when they
    # did not. That reconstruction is the failure this whole path exists to end.
    task_envelope_text = ""
    if parent_task:
        task_envelope_text, envelope_error = fetch_tower_task_envelope(parent_task)
        if envelope_error:
            click.echo(
                f"delegation refused (no task authority): task {parent_task!r} was "
                f"named explicitly but its envelope could not be fetched — "
                f"{envelope_error}. Refusing to launch a child that would have to "
                f"reconstruct the acceptance criteria. Drop --task to delegate "
                f"without task authority, or fix the id / Echo Brain.", err=True)
            sys.exit(4)

    # Review tests run BEFORE any record exists (#3656): a run that cannot be
    # made trustworthy costs no delegation row or child session, and the
    # minutes the tests take are not charged to the child's lease. The reviewer
    # cannot run them itself -- Codex's read-only sandbox denies every socket
    # family, so the sandbox's private PostgreSQL cannot start inside it -- so
    # ATS runs them, on the exact commit, inside the kernel sandbox, and the
    # child receives the raw result instead of the implementer's numbers.
    review = None
    if review_tests:
        import shlex
        from ai_team_sync import review_runner as _rr
        if mode != "VERIFY":
            click.echo("delegation refused: --review-tests feeds a VERIFY review; "
                       f"this delegation is {mode}", err=True)
            sys.exit(2)
        review_repo = review_repo or repo
        if not review_repo:
            click.echo("delegation refused: --review-tests needs --repo or "
                       "--review-repo (the tree whose commit is tested)", err=True)
            sys.exit(2)
        try:
            selection = shlex.split(review_tests)
        except ValueError as exc:
            click.echo(f"delegation refused: --review-tests is not a valid shell-"
                       f"quoted selection: {exc}", err=True)
            sys.exit(2)
        try:
            review = _rr.run_for_review(
                review_repo, review_sha, selection, base_rev=review_base or None,
                timeout_s=review_timeout * 60, out=lambda m: click.echo(m, err=True))
        except (_rr.ReviewRunError, OSError, subprocess.SubprocessError) as exc:
            click.echo(f"delegation refused (review tests not run): {exc}", err=True)
            sys.exit(5)
        click.echo(review.packet_text(), err=True)

    with httpx.Client(timeout=30) as c:
        resp = c.post(f"{server}/api/delegations", json={
            "parent_session_id": parent_session, "parent_task": parent_task,
            "delegated_worker": worker, "mode": mode, "repo_root": repo,
            "scope": list(scope), "objective": objective, "acceptance": acceptance,
            "lease_minutes": lease_minutes,
            # Truth about the spawn, sent so the SERVER can re-derive whether
            # this record is allowed to claim `worker` at all.
            "resolved_binary": resolved_binary,
            "launch_spec_version": SPEC_VERSION,
        })
        if resp.status_code >= 400:
            click.echo(f"delegation refused: {resp.text}", err=True)
            sys.exit(2)
        d = resp.json()

        # #3843: a dry run launches nothing, so it creates no child session and
        # therefore can leave no live session and no lock behind.
        child_id, child_approval_token = None, ""
        if not dry_run:
            try:
                child = c.post(f"{server}/api/sessions", json={
                    "developer": _get_developer(), "agent": f"{worker}:delegate",
                    # A READ_ONLY/VERIFY child claims nothing; the server refuses it anyway.
                    "scope": list(scope) if mode == "IMPLEMENT" else [],
                    "description": f"delegated {mode} for task {parent_task or '-'}: {objective}",
                    # #3800: the launch directory is sent as it is. The SERVER
                    # stores a linked worktree under its project's main checkout
                    # for an ordinary child and leaves an identity-bound child
                    # anchored to its isolated worktree (#2741). Mapping it here,
                    # before the server has decided whether the child is bound,
                    # moved a bound child's anchor (review e7c25f70).
                    "repo_root": repo, "delegation_id": d["id"],
                    # #3841: the branch the child works on, read from its own repo.
                    "branch": _repo_branch(repo or ""),
                })
            except httpx.HTTPError as exc:
                # The child may have been committed with its reply lost (Codex
                # 45dcfbde Q4). Reject the delegation so the reaper's short
                # window applies to whatever exists, instead of the lease.
                _reject_delegation(server, d["id"], parent_session,
                                   f"child creation failed: {type(exc).__name__}")
                click.echo(f"child session not confirmed ({type(exc).__name__}); "
                           f"delegation {d['id']} rejected.", err=True)
                sys.exit(2)
            if child.status_code >= 400:
                _reject_delegation(server, d["id"], parent_session,
                                   f"child creation refused: HTTP {child.status_code}")
                click.echo(f"child session refused: {child.text}", err=True)
                sys.exit(2)
            child_id = child.json()["id"]
            child_approval_token = child.headers.get("X-ATS-Approval-Token", "")
            # #3843: the child is finalized on EVERY exit from here on -- a launch
            # that fails to build, Ctrl-C during the run, an exception or
            # sys.exit -- not only after a run that returns normally. click runs
            # close callbacks however the command ends; once the normal path
            # below has made its one attempt this is a no-op (a refused attempt
            # is reported there, never blindly repeated).
            child_state = {"attempted": False}

            def _finalize_on_exit() -> None:
                if child_state["attempted"]:
                    return
                child_state["attempted"] = True
                problem = _finalize_child(server, child_id, child_approval_token,
                                          f"delegated {mode}: launcher exited before "
                                          "finalizing")
                if problem:
                    click.echo(f"WARNING: child session {child_id} was NOT finalized "
                               f"({problem}); it will be reaped on inactivity.", err=True)

            click.get_current_context().call_on_close(_finalize_on_exit)

        brief = ""
        try:
            b = c.post(f"{server}/api/brief", json={
                "objective": objective, "repo_root": repo,
                "scope": list(scope), "limit": 6,
                "task_id": int(parent_task) if parent_task else None,
                # The authoritative envelope directly above already renders
                # exact context. Keep it structured in the brief response but
                # do not repeat it in the child prompt.
                "render_task_context": not bool(parent_task)}, timeout=40)
            brief = (b.json() or {}).get("rendered", "")
        except Exception as exc:  # noqa: BLE001
            brief = f"(no brief: {type(exc).__name__})"

    # A Claude VERIFY child gets a SHELL, so its containment cannot be a tool
    # list. It runs in a disposable linked worktree holding the lead's exact
    # result, with everything outside that worktree read-only to its shell at the
    # kernel level (see verify_worktree.__doc__ and _CLAUDE_VERIFY).
    #
    # Codex VERIFY deliberately gets NO worktree: its containment is its own
    # `--sandbox read-only` runtime, which already denies writes, and this repair
    # is not allowed to change Codex behaviour.
    verify_env = None
    verify_error = ""
    if worker == "claude-code" and mode == "VERIFY":
        from ai_team_sync import verify_worktree as _vw
        try:
            verify_env = _vw.create(repo, d["id"])
            click.echo(verify_env.manifest_text, err=True)
        except _vw.VerifyEnvironmentError as exc:
            # Fail closed. An uncontained VERIFY child, or one reviewing a
            # partially reproduced result, yields a verdict nobody should rely
            # on — worse than a refused delegation.
            verify_error = f"verification environment refused: {exc}"
            click.echo(verify_error, err=True)

    packet = build_child_packet(
        mode=mode, delegation=d, objective=objective, acceptance=acceptance,
        scope=list(scope), task_envelope_text=task_envelope_text, brief=brief,
        verify_env_text=(verify_env.manifest_text if verify_env else ""),
        review_tests_text=(review.packet_text() if review else ""))

    if dry_run:
        # #3843: nothing will run, so the record is closed as a dry run straight
        # away by its parent; there is no child to finalize.
        closed = None
        try:
            with httpx.Client(timeout=30) as c:
                closed = c.post(f"{server}/api/delegations/{d['id']}/close",
                                json={"state": "rejected",
                                      "verdict": "dry run: packet printed, nothing launched",
                                      "actor_session_id": parent_session})
        except httpx.HTTPError as exc:
            click.echo(f"WARNING: dry-run delegation {d['id']} was not closed "
                       f"({type(exc).__name__}); it holds no session or lock.", err=True)
        if closed is not None and closed.status_code != 200:
            click.echo(f"WARNING: dry-run delegation {d['id']} was not closed "
                       f"(HTTP {closed.status_code}); it holds no session or lock.", err=True)
        click.echo(json.dumps({"delegation": d, "child_session": None,
                               "delegation_closed": bool(closed is not None
                                                         and closed.status_code == 200),
                               "packet": packet}, indent=2))
        return

    # THE defect this replaced: `argv = ["claude", "-p", packet, ...]` ran Claude
    # for every worker, so `--worker codex` produced a Claude run recorded as a
    # Codex review (proven live 2026-09-12, delegations 82fb4676 / 5c04aa74).
    # build_launch picks the binary AND the enforcement flags together, because
    # swapping only the binary would hand Claude's --disallowedTools to Codex,
    # where they mean nothing and READ_ONLY would decay to a promise.
    # The child's environment is computed BEFORE the command line, because for
    # some workers it IS part of the command line: Codex starts its MCP servers
    # from its own config, whose env block replaces rather than extends what it
    # inherits, so the isolation vars have to ride in as -c overrides.
    from ai_team_sync.delegation import child_env as _child_env
    env = _child_env(dict(os.environ), delegation_id=d["id"],
                     child_session_id=child_id, worker=worker)
    from pathlib import Path as _Path
    from ai_team_sync import session_pointer as _sp
    capability_dir = _Path(env["ATS_STATE_DIR"])

    launch = build_launch(worker, mode, packet, repo=repo, child_env=env)
    argv = launch.argv
    # The child's proof for verify-child is the 0600 capability file written
    # below, never env: Codex forwards its MCP env as -c arguments, which
    # /proc/<pid>/cmdline exposes to every local process.
    click.echo(f"launching {worker} via {launch.resolved_binary} "
               f"({mode}, lease {lease_minutes}m)...", err=True)
    launch_error = verify_error
    output, failure = "", True
    try:
        if verify_error:
            raise _SpawnRefused(verify_error)
        # The child acts as child_id; without this capability it could only
        # read. It exists only while the child runs: written here, removed in
        # the finally below on every exit, KeyboardInterrupt included.
        _sp.save_delegated_capability(capability_dir, child_id, child_approval_token)
        # The packet goes on stdin (never argv: E2BIG at 128 KiB per string),
        # and `input=` closes stdin after writing, so the non-interactive child
        # never waits on it.
        # cwd is the verification worktree for a Claude VERIFY child, and the
        # parent's cwd otherwise. It is what makes the sandbox's writable root
        # the disposable tree rather than the lead's.
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=lease_minutes * 60, env=env,
                              input=launch.stdin,
                              cwd=(str(verify_env.path) if verify_env else None))
        output, failure = proc.stdout.strip(), (proc.returncode != 0)
    except _SpawnRefused:
        pass                      # already reported; records still get finalized
    except subprocess.TimeoutExpired:
        output, failure = "", True
        launch_error = "lease expired"
        click.echo("child exceeded its lease", err=True)
    except Exception as exc:  # noqa: BLE001 — a spawn that never ran is still terminal
        # Previously only TimeoutExpired was caught, so an OSError or a signal
        # propagated and skipped finalization, leaving the child session ACTIVE
        # with its delegation open. A child that failed to start cannot clean up
        # after itself.
        output, failure = "", True
        launch_error = f"{type(exc).__name__}: {exc}"
        click.echo(f"child did not run: {launch_error}", err=True)
    finally:
        _sp.delete_delegated_capability(capability_dir)

    # FINALIZATION IS THE SUPERVISOR'S DUTY, on every terminal outcome.
    # The child is never required to close itself for the delegation to be
    # correct. Under READ_ONLY it cannot: complete_session is a coordination
    # MUTATION and the launch spec denies it. After a crash there is no child
    # left to ask. The session close is also independent of the result POST —
    # the two were sequential in one block, so a failed return left the child
    # session open forever.
    return_state = "return_not_attempted"
    # A VERIFY result is the child's structured verdict; an empty, failed or
    # malformed run becomes NO_RESULT, never a pass (#3585).
    structured_verdict = None
    if mode == "VERIFY":
        from ai_team_sync.verdicts import from_child_output
        structured_verdict = from_child_output(output, launch_error=launch_error,
                                               exit_ok=not failure)
    effective_verdict = None
    with httpx.Client(timeout=30) as c:
        try:
            payload = {
                "result_summary": output[:20000] or f"(no result: {launch_error})",
                "evidence": {"exit_ok": not failure, "child_session_id": child_id,
                             "launch_error": launch_error or None},
                "actor_session_id": child_id,
            }
            if review is not None:
                # What ATS ran for this review, attached to the record so the
                # parent and later readers see the same evidence the child got.
                payload["evidence"]["review_tests"] = review.evidence()
            if structured_verdict is not None:
                payload["structured_verdict"] = structured_verdict
            # The child's own capability: only the reviewer records a verdict.
            ret = c.post(f"{server}/api/delegations/{d['id']}/return", json=payload,
                         headers={"X-ATS-Approval-Token": child_approval_token})
            return_state = (ret.json().get("state") if ret.status_code < 400
                            else "return_refused")
            if ret.status_code < 400:
                effective_verdict = ret.json().get("effective_verdict")
        except Exception as exc:  # noqa: BLE001
            return_state = f"return_error: {type(exc).__name__}"
        if mode == "IMPLEMENT" and scope and parent_session and not failure:
            # #3913: the child's claims go to the parent atomically, so the
            # delegated files are never unclaimed between the child finishing
            # and the parent reviewing or committing them.
            moved, handoff_problem = _handoff_child_locks(
                server, child_id, parent_session, child_approval_token)
            if handoff_problem:
                click.echo(f"note: could not confirm the handoff to parent session "
                           f"{parent_session} ({handoff_problem}). Check the parent's "
                           f"locks before committing the child's work.", err=True)
            elif moved:
                click.echo(f"{moved} lock(s) of the child handed to parent session "
                           f"{parent_session} (no unclaimed interval); the parent holds "
                           f"them until it releases them or completes.", err=True)
            else:
                handed = _already_handed_note(server, child_id, parent_session)
                if handed:
                    click.echo(handed, err=True)
        problem = _finalize_child(server, child_id, child_approval_token,
                                  f"delegated {mode}: {objective[:120]}")
        # Set only once the attempt returned (Codex 45dcfbde C3): a Ctrl-C while
        # the PATCH is in flight leaves this False, so the exit guard tries once.
        child_state["attempted"] = True
        if problem:
            # Loud, because an unfinalized child IS the orphan condition and must
            # not be discoverable only by reading the board later.
            click.echo(f"WARNING: child session {child_id} was NOT finalized "
                       f"({problem}) — it will be reaped on "
                       f"inactivity rather than closed by its supervisor.",
                       err=True)

    # Teardown belongs to the supervisor for the same reason finalization does:
    # it must happen on every terminal outcome, including the ones where the
    # child never ran. A commit made in the worktree was detached, so removing it
    # leaves nothing reachable from any ref.
    verify_removed = None
    if verify_env is not None:
        from ai_team_sync import verify_worktree as _vw
        verify_removed = _vw.remove(verify_env.repo_root, verify_env.path)
        click.echo(f"verification worktree "
                   f"{'removed' if verify_removed else 'NOT REMOVED'}: "
                   f"{verify_env.path}", err=True)

    click.echo(json.dumps({
        "delegation_id": d["id"],
        "state": return_state,
        "mode": mode,
        # Requested identity and the binary that actually ran, never collapsed
        # into one "worker" field a reader would have to trust.
        "requested_worker": worker,
        "resolved_binary": launch.resolved_binary,
        "launch_spec_version": launch.spec_version,
        "parent_still_owns": d["parent_owner_session_id"],
        "child_session_id": child_id,
        # What the VERIFY child actually reviewed, and whether its scratch tree
        # is gone. Reported rather than assumed, so a reader can check both.
        "verify_worktree": (str(verify_env.path) if verify_env else None),
        "verify_base_commit": (verify_env.base_commit if verify_env else None),
        "verify_worktree_removed": verify_removed,
        # What ATS ran before this review (#3656), or null when none was asked.
        "review_tests": (review.evidence() if review else None),
        # The recorded verdict (#3585): what counts is effective_verdict.
        "effective_verdict": effective_verdict,
        "structured_verdict": structured_verdict,
        "result": output,
        "verify_before_accepting": d["acceptance"],
    }, indent=2))


@cli.command("review-tests", context_settings={"ignore_unknown_options": True})
@click.option("--repo", required=True, help="A tree of the repository under review")
@click.option("--sha", default="HEAD", show_default=True, help="Commit to test")
@click.option("--base", default="", help="Also run on this base commit and diff the failures")
@click.option("--timeout", "timeout_min", default=30, show_default=True,
              help="Minutes allowed per run")
@click.option("--json", "as_json", is_flag=True, help="Print the evidence JSON instead")
@click.argument("selection", nargs=-1, type=click.UNPROCESSED, required=True)
def review_tests_cmd(repo, sha, base, timeout_min, as_json, selection):
    """Run a pytest SELECTION on one commit inside the kernel sandbox (#3656).

    Exactly what `ats delegate --review-tests` runs before a VERIFY child, printed
    as the block that child receives. Exit: the tested commit's pytest status,
    124 when it timed out, 5 when the run was refused (no profile, bad commit,
    or the isolation probe failed).
    """
    import sys
    from ai_team_sync import review_runner as _rr
    try:
        review = _rr.run_for_review(repo, sha, list(selection), base_rev=base or None,
                                    timeout_s=timeout_min * 60,
                                    out=lambda m: click.echo(m, err=True))
    except (_rr.ReviewRunError, OSError, subprocess.SubprocessError) as exc:
        click.echo(f"review tests refused: {exc}", err=True)
        sys.exit(5)
    click.echo(json.dumps(review.evidence(), indent=2) if as_json else review.packet_text())
    head = review.head
    sys.exit(124 if head.timed_out else (1 if head.exit_code is None else head.exit_code))


@cli.command("safe-restart")
@click.argument("unit")
@click.option("--reason", required=True, help="Why this governed unit must restart now")
@click.option("--session-id", default="", help="ATS session to attribute (default: your current one)")
@click.option("--bootstrap", is_flag=True, help=(
    "FIRST load of the in-flight middleware only: gate on GPU queues, active jobs and "
    "established connections instead of the (not yet loaded) drain"))
def safe_restart_cmd(unit, reason, session_id, bootstrap):
    """Restart a GOVERNED unit under a lease: refuse while requests, jobs or GPU
    queues are in flight; drain; restart; verify; record attempt and outcome (#3580)."""
    from ai_team_sync.safe_restart import run_safe_restart

    raise SystemExit(run_safe_restart(
        unit, reason, server=_server_url(),
        session_id=session_id or _load_active_session(),
        developer=_get_developer(), bootstrap=bootstrap, out=click.echo))


if __name__ == "__main__":
    cli()
