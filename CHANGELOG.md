# Changelog

## [Unreleased]

### Added
- **Wake-up of open Claude Code sessions for ATS messages (#3966).** New Stop hooks
  (`ai_team_sync.hooks.inbox_wake`) deliver a never-shown message at the end of the
  turn it arrived in, or by one bounded wake-up while the session sits idle, using
  the existing inbox, surface receipts (`claude_stop`, `claude_async_rewake`),
  heartbeat and session identity. Open interactive sessions only; one delivery per
  message; at most 20 idle wakes per session per hour (first released as 4, which
  held notes for up to an hour; the limit is now read on every poll, also from
  `~/.config/ai-team-sync/inbox-wake.max-per-hour`); exited sessions are never
  resumed and no permission changes. Opt-in:
  `scripts/install-claude-hooks.py --inbox-wake on|off` (a deploy keeps the current
  state). The prompt hook retires the waiter when the operator types and leaves
  the inbox alone on a turn the wake itself started; "one copy per prompt until
  acknowledged" is unchanged. See [docs/inbox-wake.md](docs/inbox-wake.md).
- **Restart safety gate (#3580).** `ats safe-restart <unit>` takes a lease (one
  active lease per unit, enforced by the database), asks the service to drain,
  waits until its in-flight, active-job and GPU-queue probes are clear, renews the
  lease and drain while `systemctl` and verification run, re-checks both just
  before issuing the restart, and records every attempt and outcome. An eager
  sweeper settles expired leases. Unavailable, slow or malformed probes, and
  governed units without configured evidence, refuse. `--bootstrap` covers the
  first load of a service's drain middleware. New `[restart_gate]` table in
  `operator.toml` (upgrade every ATS install before adding it: older builds
  reject unknown tables). `pre_tool_use_restart_guard.py` blocks raw service
  control of governed units from an agent's Bash tool as defense in depth. It is
  not an OS boundary: see `docs/restart-gate.md`.

### Fixed
- **`ats safe-restart` drains first, then waits (#3744).** The acquire probe
  needed zero requests and zero jobs in flight before the drain could even
  start, so a busy service never restarted (2026-11-15: 177 `tower-echo-brain`
  attempts refused, all at the acquire probe). On a unit with a drain, in-flight
  requests and jobs now read `drainable` at acquire; `/drain` stops new
  admissions and waits up to `drain_wait_s`; the restart is still authorized
  only by a final round with nothing in flight, and a timeout names what held
  it. Unknown evidence, a busy GPU queue, another lease's drain, and units
  without a drain still refuse at acquire. After a drain times out the unit
  cools down for 4 x `drain_wait_s` (no new drain; a lease only on a clear
  round), so a retry loop cannot hold a busy service drained. Server-side; old
  and new `ats safe-restart` clients both work.
- **A deeply nested restoration journal is `invalid_journal`, not HTTP 500
  (#2814).** `RecursionError` from `json.loads` is caught at every journal
  parse site.
- **Re-anchoring is refused while ANY lock row is held (#2808)**, live or
  dormant (`dormant_locks` in the 409), so a paused owner's exclusive row cannot
  wake under another repository root.
- **A session whose creator was never identified is foreign to every
  requester (#2763)**: no account can heartbeat, resurrect or change it; it
  stays readable.
- **`log_decision` takes `ticket_id` (#2910)**: bound on the row, derived
  from the session's ticket when omitted, refused when it contradicts it.
- **The test suite's worker registry is CI's (#2762)**: `tests/conftest.py`
  points `ATS_WORKERS_CONFIG` at an empty file, so the workstation's
  `~/.config/ai-team-sync/workers.toml` no longer changes what the suite means.
- **Docs: the glob-intersection limit of lock overlap (#2806)** is stated in
  `docs/lock-readers.md` with its measurements.
- **Every session keeps its own capability: a second `start_session` no
  longer destroys the first one's (#3593).** The client capability file held
  one `{session_id, token}` pair, rewritten in place and keyed by `cid[:8]`, and
  the MCP server one in-process token, so a second session in the same Claude
  process (a second repository, a second ticket, a parallel subagent) left the
  first one impossible to complete, pause, or release its own locks, and the
  reaper took it (observed 2026-10-15 and 2026-10-22). Capabilities now live in
  a per-client keyring, `<state>/.ats_capabilities/<full client id>.json`
  (directory 0700, file 0600), one entry per session with its state (`open`,
  `completed`, `revoked`) and an optional `parent`; every update runs under an
  exclusive flock (a lock that cannot be taken is an error, never an unlocked
  write) and is written temp-file + fsync + rename. A malformed keyring is
  refused, never read as empty and overwritten. Only non-open entries are ever
  evicted; when all are open the keyring grows. Pointers are keyed by the FULL
  client id too, so two Claude sessions sharing eight characters no longer share
  state; the old eight-character files are read only, as a migration path, and
  a legacy capability is used only for the session the file itself names.
  Operations that name a session use exactly that session's capability, from
  memory or the keyring, and never the pointer's: `complete_session`,
  `pause_session`, `resume_session`, `log_decision`, `extend_scope`, the
  message tools, `delete_lock` and `reconcile_delegation` take `session_id`;
  `delete_lock` and `reconcile_delegation` act as the lock's / delegation's own
  session when this client holds its capability. `ats session pause` gains
  `--session-id`, and `ats session complete --session-id` accepts any session
  whose capability this shell holds. A missing or revoked capability is refused
  explicitly. Completing a session keeps its capability (a completed sender may
  still readdress an unread direct message). Server-side checks are unchanged.
- **Registered subagents (#3593).** `start_session(parent_session_id=...)`
  registers a subagent: its own session and capability, recorded with its
  parent, added beside the parent's. The parent stays the MCP process's default
  and keeps the pointer; the subagent names `session_id` on its calls. The
  parent must be an open session this client holds. Locks are never
  transferred, and completing either one leaves the other's capability,
  pointer and locks as they were.
- **Parallel subagents of one Claude session can edit under their own locks
  (#3593).** They share one cid and one per-session pointer, so the edit guard
  judged subagent A's edit as whichever session the pointer named. When the
  pointer session holds no covering lock, a live lock held by a SIBLING grants
  the edit and is not reported as a foreign conflict. A sibling is an ACTIVE
  session whose label is exactly this Claude session's canonical label
  (`claude-code:<cid8>`, string equality, never containment) AND whose own
  capability this Claude session's keyring holds: the label alone is the shared
  cid8, which a colliding or forged row can carry. The base is fixed and the
  cid comes from the hook payload; no environment variable (such as
  `ATS_AGENT`) chooses what the rule matches. Scope still never grants.
- **Locks anchored to a linked worktree count as their main checkout in the
  edit guard.** The guard maps a worktree file to the main checkout's root but
  compared a lock's recorded root as a string, so a lock taken with
  `repo_root=<worktree>` could never satisfy it, and a foreign one was skipped
  as "another repository" although the server calls it a conflict.
- **A submodule checked out inside a linked worktree is its own repository.**
  Its gitdir lives under the worktree's admin dir
  (`<main>/.git/worktrees/<id>/modules/<name>`), and treating any
  `/.git/worktrees/` segment as a linked worktree mapped it to the main
  checkout. Only `<main>/.git/worktrees/<id>` itself is a linked worktree now.
- **A heartbeat racing a reaper sweep can no longer leave the answer and the row
  disagreeing (#2811).** Both sides wrote unconditionally after deciding from an
  earlier read. A heartbeat that loaded an active session before the reaper
  completed it answered 200 "active" over a completed row with its locks
  deleted; a sweep that judged a session silent before a heartbeat landed
  reaped a session that had just proved it was alive. Reproduced on a
  file-backed SQLite in both orders and under unforced concurrency. The
  reaper's completion is now a compare-and-set on `status='active'` and the
  `last_heartbeat` it judged, applied before any lock is journalled or deleted;
  the ordinary heartbeat stamps with a compare-and-set on the status it loaded
  and, when that misses, decides again from the current row (a reaped session
  is resurrected with its locks, an owner-completed one is refused 409).
- **Retiring a session is atomic with every kind of activity, not only the
  heartbeat (#2811).** A lock granted 201 after the reaper had judged the
  session idle was journalled and deleted with the session; a commit record or
  decision in the same gap was accepted onto a retired session; a pause that
  loaded the row before a reap revived it with zero locks; an owner completing
  a just-reaped session left it marked reaper-completed. The reaper now decides
  each retirement under the same guard as lock grants (in-process acquisition
  lock plus the database writer lock), re-reading the row and its activity
  there, so activity either commits first and keeps the session alive or waits
  and is refused. Commit records, decisions and every session status change
  take that guard and re-check the current row; a decision on a session that is
  not active or paused is now refused 409, as commits already were. The
  app-wide liveness touch stamps only rows that are still active. The
  `git status` for stranded work runs before the guard, not inside it.
- **Naming a project in a prompt no longer moves or blocks an anchored session
  (incident 2026-10-14).** The ATS-first prompt hook treated any governed project
  name as a project switch, so "Do not change anime-studio" in a GO prompt
  blocked a session anchored to the ATS repository and the GO never reached it.
  Per operator ruling 2026-10-14, a project named in prompt text is context
  routing only: it never blocks or re-anchors an anchored session (claimed or
  placeholder). When the prompt reaches ATS (it names exactly one governed
  project, names a ticket, or the worker's cwd is in a governed repository) and
  names a project other than the session's anchor, the worker gets an advisory
  naming the structured switch, `start_session` with `repo_root`. A prompt that
  names several governed projects and nothing else governed resolves no target:
  it stays generic, as before, and gets no ATS context and no advisory. Only a
  cwd inside a different governed
  repository still refuses a session that holds work. Which prompts reach ATS
  at all is unchanged. Cross-project authority is enforced by the operation
  guards; `docs/commit-guard.md` tabulates, per operation, what checks it and
  what is partial or documented only (for example, the edit guard fails open
  when ATS is down), and `tests/test_cross_project_operations.py` exercises each
  one against a real ATS and real git hooks.
- **The edit guard now checks NotebookEdit.** It read only `tool_input.file_path`,
  but NotebookEdit names its file `notebook_path`, so every notebook edit passed
  unchecked.
- **Commits and merges need the committer's own claim.** In a governed
  repository, the pre-commit and pre-merge-commit guards now also refuse a path
  the identified committing session holds no live lock on (the edit guard's
  `claim_check`), failing closed if ATS cannot be read. Unidentified committers
  keep the old rule (exclusive locks only); the audited override still applies.
- **Reading a task brief no longer claims the ticket (D3, operator ruling
  2026-10-14).** `POST /api/brief` (and the MCP `task_brief` tool and the
  ATS-first prompt hook, which call it) used to bind the caller's session to the
  resolved ticket, including a ticket guessed from prose, and take that ticket's
  queued handoffs. A brief is now a read: `session_linkage` reports `not_bound`
  (with `claim_with`), `already_bound` or `bound_to_other_ticket` and changes
  nothing; a session bound to another ticket can read without a 409. Claiming a
  ticket and its mailbox happens only through `start_session(ticket_id=...)`.
- **Governed repositories refuse conflicting live ownership (#3581).** Overlap was
  `fnmatch(a, b) or fnmatch(b, a)`, which called `frontend/*/X.vue` and
  `frontend/src/**` disjoint, and advisory locks shared, so two live sessions held
  `frontend/**` and `frontend/components/OperatorPromptEditor.vue` and both edited
  the file. Overlap is now decided on the repository's real files (union of the
  edit hook's and `locks/check`'s readers; conservative literal-prefix algebra when
  there is no checkout). In repositories listed in `operator.toml`, with worktrees
  resolved to their main checkout, session creation, `POST /api/locks` and
  `extend_scope` answer 409 on any overlap with another live session's lock,
  advisory included (approved overrides and a session's own locks still pass), and
  422 for a glob matching no file, a new file whose directory does not exist, a bare
  directory, or a pattern over `ATS_BROAD_CLAIM_LIMIT` (default 200) files. Existing
  live locks are not revoked. New read-only `GET /api/locks/ownership` and MCP
  `lock_ownership` report who holds each path. After review: each pattern is placed
  by its own lock's root (or where an absolute pattern points) before comparing; a
  path through an in-repo symlink is the file it reaches; an absolute pattern
  outside an anchored session's `repo_root` is refused 422; a session holding live
  locks cannot be re-anchored (409); check-insert-commit is serialized in process
  and by the database writer lock; an unreadable operator config refuses anchored
  acquisitions (503); lane restoration applies the same validation. Details:
  `docs/lock-readers.md`.
- **Lock readers compare where a path actually is (#2761).** `POST /api/locks/check`
  and `POST /api/git/pre-commit-check` matched the raw path against the raw
  repo-relative pattern and skipped locks by a string compare of roots, so an
  absolute path in a repository was never covered by that repository's own
  exclusive lock and pre-commit returned `can_proceed: true` over it. Both readers
  now place each path and each lock once per request, purely lexically (no
  filesystem I/O), and compare with `fnmatch`: anchored locks are compared in
  absolute space, unanchored legacy locks still match in every repository (and are
  never hidden by a caller `repo_root`), a rootless relative caller keeps the legacy
  conservative answer, and input that cannot be placed (NUL, a non-absolute root,
  `..` escapes) falls back to the pre-#2761 rule instead of raising. Placement
  only adds coverage: a lock the pre-#2761 rule reported is still reported unless
  it is an anchored lock of another repository, and a directory-form query
  (`src/`, `src/.`) keeps its trailing `/`, so `src/**` still covers it. A
  generated base-vs-candidate differential test pins both. When several
  locks cover a path, `locks/check` reports an exclusive one. MCP `whos_editing` now
  accepts and forwards `repo_root`. Contract and truth table: `docs/lock-readers.md`.
- **A lock is refused where a session would be (#2756, Gap 4).** `POST /api/locks`
  inserted unconditionally, so a session could lay an exclusive lock over another
  live session's claim that `start_session` would have refused, and
  `extend_scope`'s refusal branch was dead code. `create_lock` now applies session
  creation's own overlap check and refusal rule — one rule, shared, excluding the
  session's own locks — and answers 409 `scope_conflict` naming the holder.
  Repo anchoring and advisory sharing are unchanged. `extend_scope` now takes
  locks before declaring scope, adds only granted patterns, and reports
  `NOT extended` / `PARTIALLY extended` with each refusal instead of "Scope
  extended". The #2741 grant tests that relied on the old unconditional insert
  now write the foreign lock row directly; their grant assertions are unchanged.

### Added
- **The worker ATS names is the worker that actually ran.** `delegate` used one
  hardcoded command line, so `--worker codex` created a row labelled
  `codex:delegate`, applied Codex's authority envelope, and then ran the CLAUDE
  binary. Proven live on two delegations by process tree while `/usr/bin/codex`
  sat installed and unused; both closed as satisfied Codex work. Replaced by a
  per-worker launch specification owning the binary, the prompt convention AND
  the per-mode enforcement flags — swapping only the binary would have handed
  Claude's `--disallowedTools` to Codex, where they mean nothing, silently
  decaying READ_ONLY into a promise. A worker/mode pair with no enforcement
  mapping fails closed *before* anything is spawned, so a refused routing leaves
  no delegation row and no orphan child session. The absolute executable is
  resolved in the parent and stored as `delegations.resolved_binary` alongside
  `requested_worker`; the server re-derives the pairing from the registry, so
  requested=codex + resolved=claude is a 409 that stores nothing. Identity is
  deliberately NOT taken from the child's self-report: `child_env` injects
  `ATS_AGENT`, so that would compare the parent's own text with itself.
- **A delegated worker inherits the task's authority, not just history.** When a
  delegation names a Tower task, the packet now carries that task's canonical
  envelope — id, key, project, status, gate, claim, operator ruling,
  `verified_by`, and the full description holding the acceptance criteria and
  prohibited approaches — rendered *before* the objective, because a worker that
  reads the objective first starts solving. It stays a separate block from the
  context brief: the envelope is current binding authority, the brief is prior
  history with per-line provenance. A closed task renders an explicit
  already-closed warning with its closure evidence. A task named explicitly
  whose envelope cannot be fetched refuses the delegation before any record
  exists. Every worker receives a byte-identical packet, so authority is
  worker-independent by construction.
- **Preflight answers about the live task, not only its history.** With
  `task_id`, the Tower task is read before any evidence is gathered. A finished
  task returns the new `ALREADY_COMPLETED` disposition carrying `verified_by`; a
  live claim or a blocking gate returns `CAUTION` naming the holder or the gate;
  an unknown id fails closed persisting nothing. Live state outranks recall when
  they disagree, and the conflict is shown rather than silently resolved.
- **`complete_session` completes the session you name.** It accepts an
  authoritative `session_id` and returns the row, agent, prior→resulting status,
  timestamp and how the target was chosen. Existence and ownership settle before
  any pointer question, so a missing session is refused as missing and another
  worker's as theirs. Only a pointer that speaks for *this* caller can refuse a
  mismatch; the shared `~/.ats_session` never can, which is what lets a
  delegated child complete itself while the global file still names its parent.
  Omitting the id is the legacy path, unchanged and still refusing the shared
  pointer, but now reporting the resolved id. A terminal session is reported,
  not re-patched, because the endpoint is not idempotent.
- **`scripts/proof_context.sh`** — what code a live proof actually exercises:
  both repo HEADs, the deployed ATS commit with pid and start time, the
  echo-brain process against its last commit, and every live `ats-mcp` with its
  spawn time. Written after two proofs ran against code that was not the code
  under test: a bare `pipx install --force` skipped the build stamp, and a stdio
  MCP server kept its spawn-time build so a session closure exercised the old
  handler after the new one was deployed.

### Changed
- **VERIFY is verification-capable, non-authoritative, non-implementation.**
  Operator ruling 2026-09-12, second coordination tranche. `d685142` repaired
  READ_ONLY and deliberately left VERIFY on plan mode as a named gap. Measuring it
  found the gap was worse than recorded: plan mode refused every ATS and Echo Brain
  call as expected, AND across **three** independent runs the child declined the
  shell writes *itself* rather than the harness denying them — it even declined to
  run the unmodified CI command `python3 -m pytest -q`, because pytest writes
  `__pycache__`. So the mode whose purpose is to RUN verification could not run it,
  and the filesystem guarantee it appeared to give was the model's own compliance.
  Plan mode also left `Task`/`Agent` available, so the subagent escape was open.
  VERIFY now gets a real shell, and containment is environmental because a shell
  can write files and no tool list can honestly say otherwise. Two existing
  mechanisms, neither invented here: Claude Code's own Bash sandbox (bubblewrap +
  seccomp) declared with `failIfUnavailable` so a host without a backend REFUSES
  rather than running unconfined and `allowUnsandboxedCommands: false` so the
  per-call escape hatch is rejected; plus a disposable linked git worktree as the
  writable working directory. Measured: a write aimed at the lead tree fails at the
  kernel with `Read-only file system`. VERIFY's coordination reads and denial list
  are IDENTICAL to READ_ONLY's — one answer to "what may a delegated child read",
  asserted as set algebra so the only difference is `Bash`.
  The sandbox's writable set is the working directory plus the system temp root,
  and that edge is not hypothetical: the first containment measurement put the
  fixture lead repo in the temp root alongside the worktree and the child wrote
  into it with exit 0. The supervisor now REFUSES to launch when the lead
  repository is inside the temp root, rather than launching something contained
  only in appearance.
  READ_ONLY is unchanged, pinned as the exact token sequence `d685142` shipped.
  Codex READ_ONLY and Codex VERIFY are untouched: their containment is Codex's own
  `--sandbox read-only` runtime, so they get no Claude settings and no worktree.
- **A VERIFY child reviews the lead's ACTUAL result, and can prove it.** The lead's
  result is usually still uncommitted when review happens, so `git worktree add
  <rev>` alone would reproduce the commit and silently drop the work under review.
  The supervisor replays the tracked diff, copies untracked files, and writes a
  manifest carrying the base commit, the diff hash and a per-file sha256 comparison
  against the lead — placed in the child's packet ahead of the objective, so the
  child can check the claim instead of trusting it. A diff that does not apply
  cleanly is a refusal, because a partially reproduced result makes an invalid
  review look valid. The worktree is DETACHED, so a commit in it advances no
  branch, and teardown prunes it to unreachable; `git push` needs a network the
  sandbox denies. Teardown joins session finalization as the supervisor's duty on
  every terminal outcome, including a refused environment and a spawn that never
  ran.
- **READ_ONLY bounds the work product, not the coordination plane.** Operator
  ruling 2026-09-12, after a Codex-led canary. Claude READ_ONLY was
  `--permission-mode plan`, which refuses EVERY MCP call including pure reads —
  measured verbatim: `Cannot call mcp__ai-team-sync__my_authority while in plan
  mode.` The child launched as the right binary, received the full Tower Task
  envelope, did useful analysis, and then could not read its own authority, its
  own session, its delegation state, or the decision history it was delegated to
  consult. So the implementation equated "cannot mutate the repository" with
  "cannot participate in coordination", and the delegated lifecycle could not
  complete. Plan mode was also never a no-write guarantee: it writes a plan file
  under `~/.claude/plans/`.
  Replaced with a capability split: `--tools Read,Grep,Glob` (an allow-list of
  BUILT-INS, so an unlisted one is absent rather than refused — and absent "in
  subagents as well as here", which closes the spawn-a-subagent-to-write escape),
  `--permission-prompts none` (anything unlisted is denied automatically, so the
  policy is fail-closed rather than dependent on nobody answering a prompt), a
  per-tool MCP allow-list for the six ATS reads plus Echo Brain's canonical
  `get_tower_task`, and an explicit deny-list as a second lock and a readable
  contract. Bash is gone by design: it is the single path to `git commit`, `git
  push` and `echo > file`, and a command-prefix allow-list is pattern matching on
  a composable shell rather than a boundary.
  Mutability was determined by INSPECTING each handler, never by reading a tool
  name, and the names mislead in both directions: `check_locks` and `whos_editing`
  are POSTs whose handlers issue no write at all, while `delegate` issues no HTTP
  whatsoever and shells out to `ats delegate` — recursive delegation, which
  READ_ONLY prohibits. A name-based or verb-based allow-list would have let that
  one through.
  `VERIFY` deliberately keeps plan mode and therefore keeps the same coordination
  limitation: it is the one mode that must run tests, so it needs a shell. Named
  as a known remaining gap rather than silently widened. Codex enforcement is
  untouched — its own `--sandbox read-only` runtime, not harness flags.
- **The supervisor finalizes the child session, unconditionally.** The launcher
  already closed the exact child on clean exit, non-zero exit and lease expiry, so
  the preferred architecture was already the observed behaviour — but it was not
  deterministic. Two orphan paths are now closed: `subprocess.run` raising
  anything other than `TimeoutExpired` (a spawn that never started, an OSError, a
  signal) propagated and skipped finalization entirely, leaving the child session
  ACTIVE with its delegation open; and the result POST and the session close were
  sequential in one unguarded block, so a refused or unreachable `/return` left
  the session open. A child that failed to START cannot clean up after itself.
  Child self-close is removed from the READ_ONLY acceptance requirements rather
  than re-enabled: `complete_session` is a coordination mutation the launch spec
  denies, and delegation correctness must not depend on a model remembering to
  call it. The child packet never asked for it, and a test now holds that. The
  parent session is untouched on every terminal outcome.
- **Frontier close authority is model-neutral: `codex` joins `claude-code` in the
  conditional `task_close` class.** Operator ruling 2026-09-12. The Codex-led
  lead-worker canary stopped correctly before selecting work, because the
  deployed registry gave Claude `conditional` and Codex `no` — so the lifecycle
  under test was unprovable by anyone but Claude, which is a property of the
  client rather than of the work. One registry value changed; there is
  deliberately NO Codex-specific closure policy, because the conditions
  (ownership, Tower Task envelope, acceptance criteria, blocking gates,
  verification, closure evidence, CI) live on the shared conditional path both
  workers already read. Conditional is still not a yes: `may_close_task` remains
  the unconditional question and answers NO for both, and the acceptance evidence
  decides at the gate. Unchanged by design — `local`, `default` and `restricted`
  stay at `no`; no worker is unconditional; and no delegation mode grants closing
  to a child, since `effective_authority` is a rank-keyed intersection and every
  mode envelope caps `task_close` at `no`, so a READ_ONLY or VERIFY child of a
  conditional parent still closes nothing. A future worker such as Cursor
  resolves to `default` and gets no close authority by arriving.
  The pre-ruling Codex test could not have caught this either way: it asserted
  only `may_close_task`, which reads False for `no` and `conditional` alike, so
  the class is now asserted by value across the whole registry table.

### Added
- **Delegation-authority hardening.** `GET /api/authority/{session_id}` and a
  delegation-aware `my_authority` report `base_authority`, the delegation
  `mode`, and the `effective_authority` intersection separately — reporting only
  the base is how a READ_ONLY child was told it could edit and commit.
  `delegation_status` gives the whole lifecycle (full delegation/parent/child
  ids, state, mode, child effective authority, timestamps, per-session status
  and lock counts) so a delegation can be verified without reading the database.
  `docs/authority-model.md` writes down the policy for every mutation surface.

### Fixed
- **A delegated child could not act on its own row.** `agent_label` appended a
  cid suffix, so a child whose ATS row says `claude-code:delegate` computed
  `claude-code:delegate:<cid8>` and failed the ownership check on itself. Under
  a delegation the label takes no suffix, and the mutation guard now accepts an
  exact delegation binding (this session IS that delegation's child) as
  authority in its own right, rather than comparing names.
- **Explicit-id surfaces had no authorization.** `reconcile_delegation` is now
  owner-bound (only the parent, and an unidentified actor is refused), returning
  a result is child-bound, `delete_lock` refuses a lock held by a live
  heartbeating session while keeping the ghost-reap path open, and
  `respond_to_request` only accepts the session the request is addressed to.
  `record_restart` stays intentionally global and session-optional.

### Added
- **Build identity and MCP catalog parity** (`build_info.py`, `GET /api/version`,
  `ats_version` MCP tool, `scripts/deploy.sh`, `scripts/check_mcp_parity.py`).
  A stdio MCP server is spawned once per client session and holds its tool
  catalog for that session's whole life, so `pipx install --force` updates REST
  (restarted) and leaves every running client on the old catalog. Observed
  2026-09-11: an independent Codex session whose MCP started 13:45:39 reported
  that delegation "was not testable — the catalog exposes no delegation
  operations" while REST had served `/api/delegations` since 14:01:58. Neither
  surface could state its own revision, so staleness was indistinguishable from
  a missing feature.
  Both surfaces now report commit, version, package path, pid and process start.
  `ats_version` fetches both and names a SKEW explicitly, telling the caller to
  restart its session rather than conclude a feature is absent. `deploy.sh`
  stamps the commit into the package before install, so the installed copy
  carries the revision it was built from. `check_mcp_parity.py` spawns the
  INSTALLED entrypoint and fails when its catalog is missing a tool this
  checkout registers, or when installed MCP and running REST disagree on commit.

### Fixed
- **Machine-facing MCP output no longer truncates ids.** `start_session`,
  `pause_session`, `resume_session`, `get_session_details`, lock creation,
  `reconcile_delegation` and the mutation-guard refusals returned 8-character
  prefixes, so recovering a canonical id meant scraping the database. Full ids
  now; CLI terminal display still abbreviates, which is display, not interface.

### Fixed
- **Cross-agent session identity: one agent could redirect another's mutations**
  through the shared `~/.ats_session` pointer. Proven live 2026-09-11: a Codex
  parent delegated a READ_ONLY subtask; the delegated Claude's SessionStart wrote
  the shared pointer; the Codex parent has no CLAUDE_CODE_SESSION_ID and so no
  per-session pointer, resolved through the shared file, and its
  `complete_session` completed the CHILD's row — reporting "All locks released"
  while the parent stayed active holding its lock.
  Three changes. (1) `session_pointer.resolve_pointer_source()` returns WHERE an
  id came from, and `mcp.mutation_refusal()` refuses any session-mutating call
  whose identity resolved through the shared file, fails closed when identity is
  absent, and refuses an explicit binding that names another worker's row.
  (2) The MCP remembers the session THIS process started in memory, which is the
  one identity no other agent can write. (3) A delegated child is launched with
  its own `ATS_STATE_DIR` and with `ATS_SESSION_ID` set to the child row ATS
  already created, so it adopts that exact session and registers no second
  placeholder. Every hardcoded `~/.ats_session` path now resolves through
  `session_pointer`, so that isolation is real rather than nominal.
  The global pointer is still written and still read for back-compat; it is no
  longer accepted as proof of identity for a mutation. `record_restart` stays
  ungated deliberately: it creates a new row and is session-optional, and #2559
  has a test that a stale pointer must not lose the record.

### Added
- **Delegation as a first-class ATS object** (`delegation.py`, `models.Delegation`,
  `/api/delegations`, `ats delegate`, `delegate` MCP tool). One invariant:
  DELEGATION IS NOT HANDOFF. The parent keeps ownership for the whole life of the
  child, nothing in the child's lifecycle writes to the parent, and a parent with
  open children cannot be completed (409) — completing there would strand the
  child and leave the task owned by nobody.
  A mode is a SAFETY PROPERTY, not an audit label. READ_ONLY and VERIFY children
  cannot write files, commit, restart services, submit GPU work, mutate task
  state, or delegate onward; IMPLEMENT writes only inside its declared scope and
  still cannot close the parent's task. Enforced in three places: authority is
  the INTERSECTION of worker registry and mode (a mode can never grant what the
  worker lacks, or delegation becomes the escalation path around the registry),
  the server refuses a scope claim from a read-only child, and the launcher
  applies the harness's own restrictions (`--permission-mode plan`,
  `--disallowedTools`) so it is not honour-system.
  Recursive delegation is refused at depth 1: a chain of workers collaborating
  on one bug is a chain in which nobody owns it. Acceptance criteria are
  required, because without them the parent cannot reconcile what comes back.
  Leases expire, and an expired lease stops accepting evidence rather than
  taking work of unknown age.
  The child receives a freshly built packet (contract + prohibitions +
  brief-on-claim), never the parent's conversation — one worker's intermediate
  reasoning must not contaminate the next, and the exchange stays reproducible
  from the record alone.

### Added
- **Task-claim context packet** (`briefs.py`, `POST /api/brief`, `task_brief` MCP
  tool, and returned automatically by `start_session`). The claim is the trigger:
  a worker starts with live blockers, prior ATS decisions, prior work in its
  scope, and Echo Brain recall, instead of re-deriving them or re-running a lane
  already known to fail. Three rules the tests hold. Provenance is CARRIED, not
  flattened — OBSERVATION / INFERRED / VERIFIED / OPERATOR_DECISION, read from
  Echo's own `payload.trust` rather than guessed, and nothing is promoted here,
  because promotion needs an artifact. Every line carries a citation the reader
  can check (an `ats:decision/<id>`, a memory's file path); the first live run
  cited `echo:mem/qdrant/echo_memory` on every line, which is present, uniform
  and useless, so the digest fallback exists. Recall is best-effort: Echo Brain
  or ollama being down degrades the packet, never the claim.
  Ranking is a local embedding pass (`nomic-embed-text`, the resident model)
  across every section, because filtering decisions by repo is not relevance —
  before it, a two-body-contact objective surfaced an OAuth decision and a
  watchdog timer; after it, the top four are the contact canary that located the
  failure at identity binding. Compression is deterministic dedup, authority
  ordering and a character budget: a generative summariser would be a second
  place for a model to invent a fact, and would load a model the residency
  policy keeps evicted.

### Added
- **Worker capability + authority registry** (`workers.py`, `GET /api/workers`,
  `my_authority` MCP tool, example at `deploy/workers.toml`). A worker is a
  CLASS with declared capabilities (what it is good at, for routing) and
  declared authority (what it may do, enforced on claim) — two separate
  questions, because a local model can be capable of proposing a patch and have
  no authority to commit one. Labels resolve by stripping one ':'-segment at a
  time, so 'claude-code:fb0bb6bf' and 'local:qwen3-30b' both find their class.
  Enforced SERVER-side in `create_session`: a worker with edit authority 'none'
  is refused when it claims scope (403) and may register unscoped, and a worker
  class with a concurrency cap is refused a session beyond it (409). That
  placement is the point — the scope guard Claude Code runs is a PreToolUse
  hook, Codex has no hook mechanism and a local worker has no client, so a
  client-side rule would bind exactly one of the three. It is a guardrail, not
  access control: the API is unauthenticated by design, so this stops a worker
  exceeding its role by accident, not by intent.
  An UNREGISTERED label keeps pre-registry rights and is logged by name, so
  adding the registry cannot break a client that predates it (the VS Code
  extension and older CLI builds post agent="unknown"). `ATS_STRICT_WORKERS=1`
  drops unregistered workers to read-only once the fleet is registered.

### Fixed
- **Hooks were blind inside git worktrees**: both `pre_tool_use_lockcheck` and
  `post_tool_use_presence` found the repo root by walking up for a `.git`
  DIRECTORY. A linked worktree's `.git` is a FILE, so the walk sailed past the
  worktree root to the nearest ancestor that had one (on this box, the
  operator's `~/Documents`, itself a repo). Every edit from a worktree reported
  a path prefixed with the worktree's directory name and anchored to an
  unrelated repo, so `find_conflicts` saw no owner and the claim guard's
  coordinated-root gate never fired — the guards failed open for exactly the
  isolated-workspace flow the worktree skills encourage. Both now share
  `git_utils.resolve_repo_roots`, which returns the worktree root (paths stay
  repo-relative, one key per file in every checkout) and the SHARED repo root
  (locks and coordinated-repo gating bind across a project's worktrees).
  Submodules, whose `.git` file is also a pointer, anchor to themselves. A
  `.git` DIRECTORY now has to contain HEAD to count: `~/Documents/.git` on
  this box holds only `info/`, so git calls it "not a git repository" while
  an isdir() check captured every loose file underneath it.

### Added
- **Session liveness heartbeat (reaper Gap 1)**: nullable `Session.last_heartbeat`,
  `POST /api/sessions/{id}/heartbeat`, and a client `session_heartbeat.py` hook
  (wire as a per-turn `Stop` hook — tool-agnostic). A session that heartbeats and
  then goes silent for `session_heartbeat_timeout_minutes` (default 20) is reaped
  fast and its locks released, instead of a dead Claude process holding the lane.
  Sessions that never heartbeat keep the (now shorter) fallback window — never-worse.
- **Explicit startup cleanup sweep**: the server runs one lock/override/session sweep
  immediately on startup (`run_startup_cleanup`), so a restart promptly reclaims
  sessions/locks orphaned while it was down.
- **Override-inbox hook** (`override_inbox.py`, wire as `UserPromptSubmit`): injects
  pending override requests targeting your locks into the turn context, so the unlock
  handshake no longer needs polling or a human relay. Owner-only, fail-open.
- `last_heartbeat` is now surfaced on `SessionResponse` (diagnose phantom-active rows).
- Integration test for the `extend_scope` MCP tool (routes the MCP httpx client into
  the in-process ASGI app — the previously-missing harness).
- **Multi-agent identity**: `ATS_AGENT` env var explicitly sets the agent for any
  tool (e.g. `ATS_AGENT=codex`, `ATS_AGENT=ollama:<model>`); best-effort Codex
  auto-detection via `CODEX_*` env signature.
- **`ats decision list --all`**: read the whole team's decision log, not just the
  active session's.
- `AGENTS.md` contributor guide; tests for agent detection and decision listing.

### Fixed
- Checked-in service and setup paths now preserve the localhost-only ATS default
  instead of reintroducing `0.0.0.0` on reinstall.
- Stale agent/MCP gap docs now reflect the current Claude Code hook/MCP coverage
  and the remaining Codex/other-agent enforcement gap.
- **`pre_commit_check` MCP tool was a silent no-op**: it sent `{"paths": ...}` while
  the endpoint reads `staged_files`, and parsed `blocked`/`warned` while the endpoint
  returns `blocking_locks`/`advisory_locks`. The argument was dropped (server
  auto-detected staged files from its own cwd) and the response never matched, so it
  always reported "clear". Now wired correctly and tested end-to-end.
- **`whos_editing` was blind to a concurrent same-developer session**: presence was
  keyed by developer name (so two sessions of one git user clobbered each other) and
  exclusion was by developer. Presence is now keyed by `(developer, agent)`,
  `whos_editing` excludes by session via `exclude_agent`, and the presence hook emits
  a per-session agent label (from the PostToolUse `session_id`). A parallel session of
  the same person is now visible.

### Changed
- **Reaper fallback window** for non-heartbeating sessions cut from 12h to 4h
  (`session_inactivity_hours`), so dead lanes don't sit parked all day.
- **Security:** `ATS_HOST` now defaults to `127.0.0.1` (was `0.0.0.0`); the write
  API is unauthenticated and should not bind all interfaces by default.
- `uvicorn` no longer runs with `reload=True` in production (`ats-server`).

### Removed
- Dropped a bundled, environment-specific `vision-qa` MCP plugin from the public
  package (it belonged to a private deployment).

## [0.2.0] - 2026-03-27

### Added
- **Overlap detection at session start**: System now detects scope conflicts BEFORE creating sessions
- **Exclusive lock mode**: New `--exclusive` flag for session start to block all overlapping work
- **Bidirectional pattern matching**: Detects conflicts when patterns overlap in either direction
- **Better error messages**: Clear 409 responses explaining exactly which locks conflict
- **Conflict documentation**: Added `examples/conflict-scenarios.md` with real-world examples

### Fixed
- **Critical bug**: Advisory locks now properly warn about overlaps (previously allowed silently)
- **Exclusive mode enforcement**: Exclusive lock requests are blocked by ANY existing lock
- **Lock mode propagation**: Session `lock_mode` parameter now properly applied to created locks

### Changed
- Updated README with lock mode documentation and examples
- CLI now shows clear error messages for lock conflicts

## [0.1.0] - 2026-03-27

### Added
- Initial release
- Session management with scope-based locking
- Advisory lock mode (default)
- Decision logging
- Team status visibility
- Slack/Telegram notifications
- VS Code extension
- GitHub Action for PR enrichment
