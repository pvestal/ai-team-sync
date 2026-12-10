"""The packet a delegated child receives: its objective, its limits, its authority.

WHY THIS IS ITS OWN MODULE
--------------------------
Packet assembly used to be an inline join inside `cli.delegate`, wrapped in
four HTTP calls, so the only way to find out what a child actually received was
to read the argv of a running process. It was tested by nobody. The one thing
this system most needs to be sure of -- that a worker was told the constraints
before it acted -- was the one thing with no test.

Pulled out here so the packet is a value that can be asserted on, and so the
same text demonstrably reaches every worker. `build_launch` takes the packet as
an opaque string, so Claude and Codex receive byte-identical authority; that is
a property a test can hold, not a convention to remember.

TWO KINDS OF AUTHORITY, DELIBERATELY NOT MERGED
-----------------------------------------------
  TOWER TASK ENVELOPE — what THIS task is and what done means. Current, binding,
      fetched fresh per delegation from Echo Brain.
  BRIEF — what has been tried, decided and ruled BEFORE. Historical, carrying
      its own provenance per line (OBSERVATION / INFERRED / VERIFIED /
      OPERATOR_DECISION).

They are additive and are rendered as separate blocks. Collapsing them would
let a prior session's reading be mistaken for the current task's definition of
done, which is the exact confusion the provenance labels exist to prevent.

The envelope is placed BEFORE the objective on purpose: a worker that reads the
objective first will start solving, and the acceptance criteria it must be
judged against should not arrive after it has already chosen an approach.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence


class MissingTaskAuthority(RuntimeError):
    """A task was named by explicit id and its envelope could not be fetched.

    Fails the delegation rather than launching. A child that was told it is
    working task #2649 but never received #2649's acceptance criteria will
    reconstruct them, and reconstructed authority is the failure this whole
    path exists to end. Launching without it would be silently worse than
    launching without a task id at all, because the packet still NAMES the task
    and the child reasonably assumes the constraints came with it.
    """


# What an IMPLEMENT child has to know to finish WITHOUT its parent (#3800).
# Measured 2026-12-10 with real Codex children: one that ran `git add` and
# `git commit` as direct shell commands committed from a linked worktree; one
# that ran git from a Python script got "index.lock: Read-only file system" and
# left its work for the parent to commit. A sandboxed worker's direct git
# commands are the only ones allowed to write the repository's git directory
# (the worker's own command rules decide that, not ATS), and they are also the
# only ones under which the commit guard hook can reach ATS. So the packet says
# which form to use instead of leaving the child to find out. Nothing here
# widens what a child may write: hooks, git config and other branches stay as
# the sandbox leaves them.
IMPLEMENT_WORKING_RULES: tuple[str, ...] = (
    "HOW TO FINISH THIS DELEGATION YOURSELF",
    "  - Your ATS session already exists: the delegation registered it and it",
    "    holds the locks on your SCOPE. The ATS tools act as that session from",
    "    your first call. Do not start another session.",
    "  - Commit your own work on the branch checked out where you were launched,",
    "    whether that is a main checkout or a linked worktree. Run",
    "        git add -- <files>",
    "        git commit -m \"<message>\" -- <files>",
    "    as plain shell commands (each on its own, or joined with &&). Do not run",
    "    git from a script or another program, and never with --no-verify: only",
    "    direct git commands may write the repository's git directory, and the",
    "    commit guard has to run.",
    "  - If a direct git commit is refused, quote the refusal exactly, leave the",
    "    change uncommitted and say which files belong to which commit.",
    "  - When the work is done, call the ATS tool complete_session with a one-line",
    "    summary. Your locks pass to the delegating session at that moment when",
    "    the transfer rules allow it; otherwise they are released.",
)


def build_child_packet(*, mode: str, delegation: Mapping[str, Any],
                       objective: str, acceptance: str,
                       scope: Sequence[str] = (),
                       task_envelope_text: str = "",
                       brief: str = "",
                       verify_env_text: str = "",
                       review_tests_text: str = "") -> str:
    """The full packet text for a delegated child.

    Worker-independent by construction: nothing here branches on who will run
    it. That is what makes "Claude and Codex receive the same authority" a
    structural property rather than a promise.
    """
    parent_task = delegation.get("parent_task") or ""
    lines: list[str] = [
        f"DELEGATED TASK — mode {mode}",
        f"delegation: {delegation.get('id')}",
        f"parent task: {parent_task or '(none)'} — owned by "
        f"{delegation.get('delegating_worker')}, NOT by you.",
    ]

    if task_envelope_text:
        lines += [
            "",
            "=" * 60,
            "TASK AUTHORITY — the current, binding definition of this task.",
            "This is not background. Your work is judged against the acceptance",
            "criteria below, and the prohibitions below are not negotiable.",
            "=" * 60,
            task_envelope_text,
            "=" * 60,
        ]

    if verify_env_text:
        # WHERE the child is working and WHAT it is looking at, before the
        # objective. A VERIFY child that starts reviewing without knowing it is
        # in a disposable worktree cannot tell an escaped write from a normal
        # one, and cannot tell a faithful reproduction from a stale checkout.
        # The manifest carries a per-file hash comparison so this is checkable.
        lines += ["", verify_env_text.rstrip()]

    if review_tests_text:
        # Test evidence ATS produced on the exact commit under review (#3656),
        # before the objective for the same reason as the manifest above: the
        # reviewer should know what has been executed, by whom, before it starts
        # judging. It is a separate block from any implementer-quoted numbers
        # in the objective, so the two can be compared rather than conflated.
        lines += ["", review_tests_text.rstrip()]

    lines += [
        "",
        "OBJECTIVE", f"  {objective}",
        "", "ACCEPTANCE — your answer is judged against this", f"  {acceptance}",
        "", "SCOPE", "  " + (", ".join(scope) if scope else "(none — claim nothing)"),
        "", "YOU MAY NOT",
        *[f"  - {p}" for p in (delegation.get("prohibitions") or [])],
        "", "Return findings with file:line citations. Do not report success you "
        "have not demonstrated; the parent verifies your claims independently.",
    ]

    if task_envelope_text:
        lines += [
            "",
            "If the TASK AUTHORITY above and this OBJECTIVE disagree, say so "
            "plainly and stop; do not silently pick one.",
        ]

    if mode == "IMPLEMENT":
        lines += ["", *IMPLEMENT_WORKING_RULES]

    if mode == "VERIFY":
        # The supervisor records the verdict from this block alone (#3585);
        # prose is kept as the summary but never read as the verdict.
        from ai_team_sync.verdicts import CONTRACT_TEXT
        lines += ["", CONTRACT_TEXT]

    lines += ["", "-" * 60, brief]
    return "\n".join(lines)
