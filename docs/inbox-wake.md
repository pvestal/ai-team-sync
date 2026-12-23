# Waking an open Claude Code session for an ATS message (#3966)

An ATS message addressed to a Claude Code session used to be shown only when that session was already
acting: at the operator's next prompt, in the reply of an ATS tool call, or on an explicit
`message_inbox` call. A note sent to a session that sat idle waited for the operator to type.

`ai_team_sync.hooks.inbox_wake` adds two deliveries, for **open interactive sessions only**:

| When | How | Receipt channel |
|---|---|---|
| The turn ends and a never-shown message is pending | the `Stop` hook answers `decision: block` with the note; the session takes one more turn | `claude_stop` |
| The session is idle and a message arrives | a background `Stop` hook (`asyncRewake`) exits 2 with the note; Claude Code starts one turn | `claude_async_rewake` |
| A session has just been opened (startup, resume, clear) and a message arrives before he types | the same background hook, registered under `SessionStart`; it waits up to 30 s for the session to be registered in ATS | `claude_async_rewake` |

It uses the existing inbox, surface receipts, heartbeat and session identity. There is no server change.

## Switching it on and off

```bash
# on: adds two entries under Stop and one under SessionStart in ~/.claude/settings.json; every other setting is left as it is
python3 scripts/install-claude-hooks.py --python ~/.local/share/pipx/venvs/ai-team-sync/bin/python --inbox-wake on
# off: removes exactly those entries
python3 scripts/install-claude-hooks.py --python ~/.local/share/pipx/venvs/ai-team-sync/bin/python --inbox-wake off
```

`scripts/deploy.sh` runs the installer without the switch, which keeps whatever is there. A session
reads its hooks when it starts, so the change applies to sessions started afterwards.

Immediate off switch that needs no settings edit and takes effect in running sessions within one poll:
`touch ~/.config/ai-team-sync/inbox-wake.disabled` (remove the file to switch back on), or
`ATS_INBOX_WAKE=0` in the environment of a session.

## Rules

- **Open sessions only.** Interactive Claude Code (`CLAUDE_CODE_ENTRYPOINT=cli`). Headless `claude -p`
  runs, delegated children and subagents are left alone. Exited sessions are never resumed.
- **One delivery per message.** A message is claimed with an exclusive file per (session, message)
  before it is delivered, and only messages ATS has no surface receipt for qualify. A message that was
  already shown keeps its existing reminders (next prompt, ATS tool replies) until it is acknowledged.
- **Bounded wakes.** At most 20 idle wakes per session in any hour by default. The bound exists to stop
  two agents waking each other without end; it is meant never to be met by ordinary coordination (the
  first value, 4, was used up in eight minutes on 2026-12-22 and held notes for up to an hour). The limit
  is read on every poll: write a number into `~/.config/ai-team-sync/inbox-wake.max-per-hour` and every
  running waiter uses it within 20 seconds. A message over the allowance stays pending and is delivered
  at the next turn end or prompt. To release a session that is being held now, empty
  `~/.ats_inbox_wake/<ATS session id>/wakes.json` (write `[]`).
- **One waiter.** Every turn end starts a waiter; the newest retires the older ones, and the prompt
  hook retires it when the operator types.
- **No orphan.** Claude Code ends the waiter on a normal exit. After a kill the waiter notices that its
  owning process is gone at its next poll and ends without claiming anything.
- **Heartbeat.** While it waits, the waiter sends the session's ATS heartbeat every four minutes, so an
  open idle session is not reaped and can still be addressed.
- **Bounded lifetime.** The waiter ends by itself after `ATS_INBOX_WAKE_MAX_IDLE_S` (default 4 hours).
  After that the session is silent and is reaped like any other until its next turn.
- **No new authority.** A woken session has the permissions it had. It stops at a permission prompt as
  before. The note names its sender and says it is not from the operator.

## Where it does not reach (verified 2026-12-22, Claude Code 2.1.356)

- A session waiting at a **permission prompt** or interrupted with Escape has no waiter until its next
  turn ends: a note sent meanwhile stays pending and no model call is made.
- A session idle for longer than the waiter's lifetime, an exited session and a killed session are not
  woken. Their notes stay pending, or are refused once ATS has reaped the session, as before.
- On a turn the wake started, the prompt hook does not repeat older unacknowledged messages; those
  reminders stay with the operator's own prompts ("one copy per prompt until acknowledged").
- If the hook timeout ends the waiter, nothing is shown and no turn starts.

## Settings read from the environment

| Variable | Default | Meaning |
|---|---|---|
| `ATS_INBOX_WAKE` | on | `0` switches both hooks off |
| `ATS_INBOX_WAKE_MAX_PER_HOUR` | 20 | idle wakes per session per hour; the file `inbox-wake.max-per-hour` in `~/.config/ai-team-sync/` overrides it and is read live |
| `ATS_INBOX_WAKE_MAX_IDLE_S` | 14400 | how long a waiter lives after a turn |
| `ATS_INBOX_WAKE_POLL_S` | 20 | seconds between inbox reads while idle |
| `ATS_INBOX_WAKE_HEARTBEAT_S` | 240 | seconds between heartbeats while idle |
| `ATS_INBOX_WAKE_ENTRYPOINTS` | `cli` | Claude Code entry points that count as open interactive sessions |

## What it costs

One inbox read at each turn end, and one every 20 seconds per idle open session, all on loopback. A
model call happens only when a never-shown message is delivered: one turn per delivery.

## State

`~/.ats_inbox_wake/<ATS session id>/` holds the claim files, the waiter token and the wake times of
that session. Directories untouched for two weeks are removed when a waiter starts.
