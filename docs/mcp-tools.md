# MCP tools

The complete tool surface ai-team-sync exposes to an MCP client (Claude Code,
Codex, or anything else that speaks stdio MCP). Generated against the live
registry; if this list and your client disagree, see
[Build identity and catalog staleness](#build-identity-and-catalog-staleness)
before concluding a tool is missing.

**Security note.** These tools call a local HTTP service that is unauthenticated
by design and expected to be loopback-bound. Anything a tool refuses is a
coordination guardrail — it stops a worker exceeding its role by accident and
makes roles declared and inspectable. It is not an access-control boundary, and
nothing here should be treated as one.

## Sessions

| Tool | Effect | Notes |
|---|---|---|
| `start_session` | mutates | Declares scope and takes advisory locks. Returns a context brief when one is available. Pass `repo_root` so patterns anchor to a repo and `ticket_id` when working a Tower ticket. `ticket_role` (`owner` / `contributor` / `reviewer`, #3585): one live owner per ticket per OS account receives the ticket's general mailbox; a contributor needs an explicit scope; a reviewer claims nothing. Omitted: owner if the ticket has no live owner; otherwise contributor when files are named, reviewer when none are. A refused owner claim names the ticket's live owner. See docs/collaboration-contract.md. `parent_session_id` registers a subagent of an open session this client holds (#3593; see below). |
| `complete_session` | mutates | Pass `session_id` to select the target; it is not an authority grant. The id is echoed back with the prior and resulting status, so you can see which row changed. Omitting it uses this caller's default selector. Releases locks. A ticket-linked session may attach a structured `handoff`; it goes to the ticket's live owner, or the next owner. Refused while a child delegation is still open, and refused on a session you do not own. |
| `pause_session` / `resume_session` | mutates | Pauses work while keeping locks. Optional `session_id` names one of this caller context's own sessions. |
| `extend_scope` | mutates | Adds patterns to the current session mid-flight. Optional `session_id` names one of this caller context's own sessions. |
| `transfer_locks` | mutates | Hands live locks from one of this caller context's own sessions (`session_id`, default the current one) to another ACTIVE session (`to_session_id`) anchored to the same repository, in one transaction: the lock rows are re-pointed, so the paths are never unclaimed. Use it instead of completing a session and re-taking its locks elsewhere. `patterns` omitted moves every transferable lock; the giver stays open. Authority-bearing creation-time claims are never transferred. Any refusal changes nothing. REST: `POST /api/locks/transfer`; CLI: `ats lock transfer`. |
| `get_session_details` | reads | Locks, decisions and commits for your session. |
| `team_status` | reads | Who is active, their scope, and staleness. |

Session-mutating tools act on *your* session. The MCP server binds Codex's
`threadId` and `sessionId` request metadata, the transport session, immutable
agent label, default selector, and capability set into one request-scoped caller
context. Concurrent threads may share one MCP process without sharing mutable
caller state. Malformed, conflicting, or changing metadata is refused rather
than guessed. Metadata selects the isolated caller bucket; it grants no
authority. Exact possession of the target session's capability (or an explicit
validated delegation binding) is still required.

`complete_session` accepts an explicit `session_id`. The server verifies that
exact session's capability before changing its lifecycle or releasing its
locks and unread ticket mail; another session's valid capability cannot close
it. Existence and ownership are checked first, and only then is a pointer that
speaks for *this* caller allowed to refuse a mismatch. See
[Authority model](authority-model.md).

One caller context may hold several sessions at once — two repositories or two
tickets in one client, or a parent and its subagents (#3593). Each keeps its own
capability, in the caller context and in that caller's private keyring
(`<state>/.ats_capabilities/<client id>.json`). The pointer is only the DEFAULT
selector: the most recently started session that is not a registered subagent.
Tools that act as a session accept `session_id` naming any session whose
capability this caller holds,
use exactly that session's capability, and refuse any other id — another
session's capability is never used in its place. `delete_lock` and
`reconcile_delegation` act as the lock's or delegation's own session when its
capability is held. Completing a session keeps its capability, because a
completed sender may still `readdress_message` an unread direct message; if the
completed session was the default, the most recently started open session that
is not a subagent becomes the default.

A **subagent** registers with `start_session(parent_session_id=<parent>)`, the
id its parent hands it. It gets its own session and capability; the parent
stays the default and keeps the pointer, and the subagent passes its own
`session_id` on every later call. Nothing is inferred from the shared Claude
session id, and no lock moves between parent and subagent.

**Claude Code subagents are recognised without that argument (#3677).** Claude
Code puts `agent_id` in every hook payload fired inside a subagent and sends
each MCP call's `tool_use_id` as `_meta["claudecode/toolUseId"]`. The
`pre_tool_use_ats_caller` PreToolUse hook (matcher `mcp__ai-team-sync__.*`,
installed by `scripts/install-claude-hooks.py`) records tool_use_id -> agent_id
in `<state>/.ats_tool_callers/`, and the MCP server reads it for that call. A
`start_session` issued by a subagent then:

- never moves the Claude session's pointer or this process's default, and never
  claims the parent's SessionStart placeholder;
- is linked to the process default as its parent (when that is an open session
  this client holds), unless `parent_session_id` names one;
- is recorded as THAT subagent's own session in its agent pointer
  (`<state>/.ats_agent_pointers/<client id>/<agent id>`). The subagent's later
  calls without `session_id` act as it, including after it completes (they are
  then refused there rather than falling back to the parent's session), and
  the edit and Bash guards resolve it from the hook payload's `agent_id`.

The main thread's calls, and calls with no hook record (hook not installed, an
older client, Codex), are UNKNOWN and keep the behaviour above: a second plain
`start_session` becomes the default. Unknown is never read as "main thread".

## Locks and presence

| Tool | Effect | Notes |
|---|---|---|
| `check_locks` | reads | Ask before editing. Anchored by repo so identical patterns in different repos do not collide. |
| `lock_ownership` | reads | Final integration check: every live holder covering each path, with modes and whether another session owns it. Worktrees resolve to their shared checkout. |
| `list_all_locks` | reads | Every active lock, with ids so a stale one can be reaped. |
| `whos_editing` | reads | Live presence: who has these files open right now. |
| `recent_file_activities` | reads | File reads and edits actually reported by instrumented clients, attributed to an ATS session. Absence is not proof of no activity. |
| `delete_lock` | mutates | Owner-bound. Refused while the holder is active and heartbeating; a lock left by a silent session stays reapable. |
| `pre_commit_check` | reads | Do staged files collide with someone's lock. |
| `check_git_changes` | reads | Uncommitted files inside your declared scope. |

## Decisions and overrides

| Tool | Effect | Notes |
|---|---|---|
| `log_decision` | mutates | Records what was chosen and why, for later readers. Optional `ticket_id` binds the decision to a Tower ticket on the row (#2910): omitted, the session's own ticket is used; a ticket contradicting the session's is refused and nothing is written. Optional `session_id` names one of this caller context's own sessions. |
| `get_decision_history` | reads | Cross-agent decisions on your current ticket or repo by default; supports `team_wide`, `ticket_id`, `repo_root`, `session_id`, and `since` filters. |
| `release_abandoned_session` | mutates | Release an abandoned session (process gone, capability held by nobody) on the operator's own Telegram ruling (#3844). Step 1 asks him "Release" / "Keep" with the session's live facts; step 2, after his tap, has ATS complete it permanently: locks and ticket ownership freed, his decision id recorded on the session. ATS reads the tap from Echo itself and accepts only the "Release" option carrying the canonical release meaning for that session; refused for a session active in the last 20 minutes. Step 2 must come from the session that asked. Paused sessions silent 30+ days (not identity-bound) are released automatically by the reaper. Not on the remote surface. |
| `ticket_lifecycle` | reads | A ticket's coordination lifecycle (#3841): twelve states from assignment proposed to operational acceptance, each with its own evidence (time, who, responsible session, revisions, source) or "not recorded". Message states come from message receipts, independent review from VERIFY delegations with a verdict, everything else from explicit lifecycle records. Nothing is inferred from session activity, acknowledgements, locks or tests. Also on the remote read-only surface. |
| `record_lifecycle` | mutates | Record one lifecycle state for a ticket's work item as the responsible session, with evidence (#3841). Accepted/started/completed only by a session working the ticket as owner or contributor, about its own work; started/completed/release/deployed/verified need revisions; `release_authorized` and `operational_acceptance` must cite an operator ruling Echo holds on the ticket (checked; fails closed); `deployed` must cite `record_restart` ids. Stored as decisions with record kind `lifecycle`. Not on the remote surface. |
| `request_override` | mutates | Ask the lock holder for permission to cross their claim. |
| `respond_to_request` | mutates | Owner-bound: only the session the request is addressed to may answer. |
| `check_pending_requests` / `check_my_override_requests` / `get_override_request_details` | reads | Inbox and status. |

## Addressed messages

| Tool | Effect | Notes |
|---|---|---|
| `send_message` | mutates | Address one active ATS session by `recipient_session_id` (delivered to exactly that session, whatever its ticket role), or your `ticket_id`'s general mailbox: the ticket's live owner receives it now, otherwise the next owner when it starts. Returns a message ID; queueing is not delivery. |
| `message_inbox` | reads | Shows pending messages for this exact session, with sender and message IDs. |
| `acknowledge_message` | mutates | Persist receipt of one message addressed to this session. Other sessions cannot acknowledge it. |
| `ask_operator` | mutates | Ask the operator ONE decision through Echo's Telegram (#3774): one message, one button per option, each option's meaning printed. Files as this caller's own session (capability required). His tap is recorded on the ticket as a current operator ruling (task_brief shows it) and is printed into this session's next turn by the prompt hook (Claude and Codex). Refused when he already ruled on that `question_key` for the ticket or it is already waiting. Blocks >= 10 moments or `test`: sent now; otherwise with the morning digest. `info_only` sends a no-button notice and records nothing. Not on the remote read-only surface. |
| `message_status` | reads | Sender checks whether its message has an `acknowledged_at` receipt. |
| `readdress_message` | mutates | Original sender moves one unread direct message from a completed session to an active recipient with the same OS owner, developer, worker class, ticket, and repo. The message ID and sender stay the same; `original_recipient_session_id` and `delivery_history` show the transfer. The recipient must acknowledge it. |

The Claude and Codex `UserPromptSubmit` paths show pending addressed messages in
the next ordinary turn, including prompts unrelated to ATS. A fresh MCP process
also shows them in `message_inbox` and on ATS MCP responses. Surfacing records
delivery telemetry but is never an acknowledgement; only
`acknowledge_message` confirms receipt. All paths require the recipient
session's saved capability. A client
that created its ATS session before capability persistence cannot recover that
secret from the server: at a safe pause, finish that ATS session, refresh the MCP
client, start a new ATS session, and have the sender address its new session ID.
Unread exact-session messages are not silently retargeted. Their original sender
can use `readdress_message` after the recipient ends; ATS records the original
and new assignment on the same message and retains one receipt. If the original
sender capability is unavailable too, send a new ticket-addressed handoff and
record the prior message ID in its body. A ticket message goes to the ticket's
live same-account owner, or waits for the next one (#3585); contributors and
reviewers never receive it. If the owner explicitly completes with its own
capability while the message is unread, ATS returns the message to the ticket
for the next owner to claim; it keeps the same ID and assignment history. Reaping leaves unread ticket mail assigned because a late heartbeat can
resurrect the original session. A paused session keeps its locks and mail but
cannot read or acknowledge until resumed; it is not reaped. An explicit
completion is terminal and releases locks and unread ticket claims. General
ticket mail belongs to the ticket's owner (#3585): it is addressed to the live
owner when sent, an owner claims what waited in the pool when it starts and
whenever it reads its inbox, and contributors and reviewers never claim it. Reading the inbox is not a receipt: only an authenticated
acknowledgment persists one logical receipt, and acknowledged mail is never
released or readdressed. Ticket event copies sent to current active peers are
direct session notifications, not ticket-pool instructions. Historical event
messages addressed to ghost session `93cc6040` remain unchanged, as do
other historically stranded direct messages; this repair does not recover the
old backlog. The Claude hook reports
a missing capability instead of silently hiding its inbox. No message appears
in the hook when an authenticated inbox is empty, and an unavailable ATS server
never blocks a prompt.

### Session states and message authority

| State | Inbox and locks | Reaper and turnover |
|---|---|---|
| `active` | Own capability reads and acknowledges inbox; held locks are live. | Silence may reap it. Only a ticket's owner claims ticket mail: when it starts and whenever it reads its inbox (#3585). |
| `paused` | Inbox reads and acknowledgments are refused; locks stay held. | No automatic reap while paused. Owner capability may resume or complete it. |
| `completed` by owner | Inbox reads and acknowledgments are refused; locks are released. | Terminal. Unread ticket claims return to the pool; direct mail stays addressed. Heartbeat cannot resurrect it. |
| `completed` by reaper (`auto_completed=true`) | Inbox reads and acknowledgments are refused; locks are journaled and released. | Unread mail stays assigned. A late same-account heartbeat can resurrect the session and restore eligible locks, with the same inbox; a resurrected owner whose ticket gained another live owner returns as a non-owner and its unread ticket mail moves to that owner (#3585). Its capability holder may explicitly complete it instead, releasing unread ticket claims. |

`SessionUpdate.status` accepts only `active`, `paused`, and `completed`.
Unknown status text is rejected. Ticket claims require the creating account of
the message's sender; messages whose sender account is unknown are not claimed
across that boundary. An ACK always belongs to the current recipient and is
stored once on the original message row. Reading, including a hook display,
never counts as an ACK.

## Delegation

See [Delegation](delegation.md) for the full contract.

| Tool | Effect | Notes |
|---|---|---|
| `delegate` | mutates | Hands a bounded subproblem to another worker. You keep the task. Records the requested worker and the binary actually resolved at spawn; an unsupported worker/mode fails closed. With `task`, the child inherits that Tower task's authority envelope. |
| `delegation_status` | reads | Whole lifecycle: ids, mode, state, the child's effective authority, lock counts, and for VERIFY the structured review verdict (effective verdict derived from the items, reported code, reviewed SHA, BLOCK items). |
| `reconcile_delegation` | mutates | Owner-bound: only the parent accepts or rejects. |
| `my_authority` | reads | What you may do, base and effective. |

## Context and preflight

See [Context and preflight](context-and-preflight.md).

| Tool | Effect | Notes |
|---|---|---|
| `task_brief` | reads | Context packet for a piece of work, every line citation-bearing. |
| `preflight` | reads (records its own analysis) | Has this action already been tried, and what happened. Advisory. Pass `task_id` and the live Tower task is read first: a finished task returns `ALREADY_COMPLETED` with its closure evidence rather than a generic `CLEAR`. |

## Shared services

| Tool | Effect | Notes |
|---|---|---|
| `record_restart` | mutates | A restart is invisible to other sessions unless recorded. Deliberately session-optional. |
| `recent_restarts` | reads | Check before debugging something that "just broke". |

## Build identity and catalog staleness

| Tool | Effect | Notes |
|---|---|---|
| `ats_version` | reads | Commit and version of the MCP process *and* the REST service, and whether they agree. |

A stdio MCP server is spawned once per client session and holds its tool catalog
for that session's whole life. Redeploying ai-team-sync updates the REST service,
which restarts, and leaves every already-running client on its old catalog.

That means a client started before a deploy will not see tools added by it, and
the honest-looking conclusion — "this tool does not exist" — is wrong.

- Call `ats_version` first. It reports both revisions and says SKEW explicitly.
- On skew, restart the client session rather than debugging the server.
- Validate new tools from a **fresh** client, never from a long-running one.
- `scripts/check_mcp_parity.py` checks the installed entrypoint against the
  checkout, asserts every registered tool appears in this document, and fails if
  either disagrees.
- `scripts/proof_context.sh` prints what is actually deployed — both repo HEADs,
  the running ATS commit, and every live MCP process with its spawn time —
  before you claim a behaviour was proven.
- Deploy with `scripts/deploy.sh`. A bare `pipx install --force` does not stamp
  the build, so `ats_version` keeps reporting the previous commit.
