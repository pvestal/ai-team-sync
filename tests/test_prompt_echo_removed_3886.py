"""#3886 (correction 1 of 6): the prompt hook no longer repeats the prompt.

The brief opens with its objective, and for the per-prompt hook the objective
is the prompt the agent is already reading: measured at about 3.7K characters a
turn, on as many lines as the prompt has. The hook now prints one fixed line in
its place, for every prompt, and prints everything else as before.

The contract, and nothing more:

a. For every prompt the objective is exactly
   ``TASK BRIEF — (prompt of N chars, not repeated here)``: fixed words and one
   number, no text of the prompt. N is the length of the prompt as the hook
   uses it, that is without leading and trailing whitespace. This holds for
   one-line prompts, multi-line prompts, prompts whose only line breaks lead or
   trail, and prompts with whitespace-only lines.
b. Everything else the hook prints is what main prints for the same inputs when
   the placeholder stands as main's objective before main's budget cut: same
   header, same priority digest, same brief body, main's cut and marker. (The
   digest, as on main, may name ticket numbers the prompt mentions.)
c. The output stays within the ``_BRIEF_BUDGET`` cut main applies.
d. An empty or whitespace-only prompt behaves exactly as on main: outside a
   governed repository the hook prints nothing and asks ATS nothing; inside
   one it prints the brief with its empty objective, ``TASK BRIEF — `` and
   nothing after it, and no placeholder.

Not claimed: that the output is never longer than main's. Where main's cut fell
inside a long echoed prompt and dropped the brief behind it, the brief now
appears, within the same budget.

Every test runs the hook's entry point, ``main()``, on a raw JSON payload on
stdin and reads what it prints; ATS is answered from memory (no server,
database or socket) and the brief text comes from the real renderer,
``briefs.render``. "main" below is the same entry point with the prompt
withheld from ``_short_echo``, which is then the code main runs.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys

import httpx
import pytest

from ai_team_sync import briefs
from ai_team_sync.hooks import ats_context

SESSION = "sess-3886"
TITLE = "TASK BRIEF — "
CUT = "[brief truncated here"
BODY = "PROJECT / REPOSITORY CONTEXT"
PLACEHOLDER = re.compile(r"TASK BRIEF — \(prompt of \d+ chars, not repeated here\)")
RULING = {"id": "r4700", "effect": "BLOCK", "prohibition": True,
          "ruling": "do not merge the solo-pose branch"}
TICKET = {
    "task_id": 4700,
    "task_resolution": {"status": "resolved", "method": "explicit_objective_id"},
    "task_envelope": {"id": 4700, "task_key": "T-4700", "title": "title of 4700",
                      "status": "pending", "gate": "decision",
                      "description": "acceptance of 4700"},
    "task_context": {"operator_rulings": {"current": [RULING], "history": []}},
}
PROJECT = {
    "task_resolution": {"status": "project_scoped"},
    "overlaps_status": "ok (1 candidate(s))",
    "overlaps": [{"id": 9, "title": "nine", "status": "pending"}],
}
BIG = {**PROJECT, "recall": [{"provenance": "SEMANTIC_MEMORY", "citation": f"echo:sha1/{n}",
                              "text": f"earlier finding {n} " * 12} for n in range(60)]}


class _Response:
    status_code = 200

    def __init__(self, body: dict):
        self._body = body

    def json(self) -> dict:
        return self._body


class _Ats:
    """The ATS calls a prompt makes: read the session, anchor it, fetch the brief.

    ``objective`` replaces the request's objective in the rendered brief, for
    the tests that put the placeholder there before main's cut."""

    def __init__(self, extra: dict, objective: str | None):
        self.extra, self.objective, self.rendered, self.calls = extra, objective, "", 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        self.calls += 1
        assert url.endswith(f"/api/sessions/{SESSION}")
        return _Response({"id": SESSION, "status": "active", "repo_root": ""})

    async def patch(self, url, json=None, **kwargs):
        self.calls += 1
        assert url.endswith(f"/api/sessions/{SESSION}")
        return _Response({"id": SESSION, "status": "active", "repo_root": json["repo_root"]})

    async def post(self, url, json=None, **kwargs):
        self.calls += 1
        assert url.endswith("/api/brief")
        objective = json["objective"] if self.objective is None else self.objective
        packet = {"objective": objective, "repo_root": json["repo_root"], "scope": [],
                  "recall_status": "stub: not consulted", **self.extra}
        packet["rendered"] = self.rendered = briefs.render(packet)
        return _Response(packet)


@pytest.fixture
def hook(tmp_path, monkeypatch):
    """Runs the hook's ``main()`` on a raw payload and returns what it printed.

    ``where`` is "repo" (cwd in the governed repository), "deep" (the same, in a
    repository whose path is 443 characters long) or "elsewhere". ``run.brief``
    is the brief ATS rendered for the last call, ``run.calls`` how many ATS
    requests it made."""
    root = tmp_path / "gov"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    deep = tmp_path / "deep"
    while len(str(deep)) < 443 - 101:
        deep = deep / ("d" * 100)
    deep = deep / ("e" * (443 - len(str(deep)) - 1))
    deep.mkdir(parents=True)
    assert len(str(deep)) == 443
    config = tmp_path / "operator.toml"
    monkeypatch.setenv("ATS_OPERATOR_CONFIG", str(config))
    monkeypatch.setenv("ATS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ATS_SESSION_ID", SESSION)
    for name in ("ATS_DELEGATION", "ATS_COORDINATED_REPOS", "ATS_SESSION",
                 "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)

    def run(prompt: str, extra: dict | None = None, where: str = "repo",
            objective: str | None = None) -> str:
        governed = str(deep if where == "deep" else root)
        config.write_text(f'[governance]\nrepositories = ["{governed}"]\n')
        ats = _Ats(extra or {}, objective)
        payload = {"cwd": str(outside) if where == "elsewhere" else governed, "prompt": prompt}
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: ats)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), pytest.raises(SystemExit) as stop:
            ats_context.main([])
        assert stop.value.code == 0
        run.brief, run.calls = ats.rendered, ats.calls
        return printed.getvalue().removesuffix("\n")

    return run


@pytest.fixture
def as_main(monkeypatch):
    """Switches the hook to main's handling of the objective for what follows."""
    current = ats_context._short_echo

    def switch() -> None:
        monkeypatch.setattr(ats_context, "_short_echo",
                            lambda rendered, prompt="": current(rendered))

    return switch


def _stands_for(prompt: str) -> str:
    """The objective text that stands for ``prompt`` (a raw payload prompt)."""
    return f"(prompt of {len(prompt.strip())} chars, not repeated here)"


def _objective(note: str) -> list[str]:
    return [line for line in note.splitlines() if line.startswith(TITLE)]


def _is_placeholder_only(note: str, prompt: str) -> bool:
    line, = _objective(note)
    return line == TITLE + _stands_for(prompt) and bool(PLACEHOLDER.fullmatch(line))


def _marked(lines: int) -> tuple[str, list[str]]:
    """A prompt of ``lines`` lines, each opening with a token found nowhere else."""
    marks = [f"MARK{n:05d}Q" for n in range(lines)]
    return "\n".join(f"{mark} the request goes on with detail the agent has already read"
                     for mark in marks), marks


def _whitespace_heavy(size: int = 4009) -> tuple[str, list[str]]:
    """Eight words in ``size`` characters: the rest is line breaks, spaces and tabs."""
    words = [f"WORD{n}Z" for n in range(8)]
    base, extra = divmod(size - sum(map(len, words)), len(words) - 1)
    prompt = words[0]
    for n, word in enumerate(words[1:]):
        prompt += ("\n \t" * size)[:base + (n < extra)] + word
    assert len(prompt) == size and len(" ".join(prompt.split())) < 160
    return prompt, words


# The four prompts the reviews of the earlier preview and line rules failed on.
LONG_SECOND_LINE = "short line\n" + "x" * 10000
TICKET_AT_THE_CUT = ("a" * 154 + " #24901234 is the number to keep whole\n"
                     + "\n".join(f"line {n}: more of the request" for n in range(8)))
MOSTLY_WHITESPACE, WORDS = _whitespace_heavy()
TRAILING_BREAKS = "ECHO_SENTINEL\n\n"
ONE_LINE_300 = ("ZQXJ" * 100)[:300]
LONG_TICKET = "continue ticket #4700 and keep the pose branch apart\n" + _marked(40)[0]


# ── a. every prompt: the placeholder, and none of the prompt's text ──────────

@pytest.mark.parametrize("lengths", [range(1, 101), range(101, 201), range(201, 301),
                                     range(301, 401)],
                         ids=["1-100", "101-200", "201-300", "301-400"])
def test_a_one_line_prompt_of_1_to_400_chars_is_the_placeholder(hook, lengths):
    for n in lengths:
        prompt = ("ZQXJ" * 100)[:n]
        note = hook(prompt, PROJECT)
        assert _objective(note) == [f"{TITLE}(prompt of {n} chars, not repeated here)"], n
        assert ("ZQXJ" * 100)[:min(n, 4)] not in note and BODY in note, n


@pytest.mark.parametrize("lines", [2, 3, 10, 40, 400])
def test_a_multi_line_prompt_is_the_placeholder(hook, lines):
    prompt, marks = _marked(lines)

    note = hook(prompt, PROJECT)

    assert _is_placeholder_only(note, prompt)
    assert not [mark for mark in marks if mark in note]  # the first line's included
    assert "the request goes on" not in note and BODY in note


@pytest.mark.parametrize("code", ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e",
                                  chr(0x85), chr(0x2028), chr(0x2029)],
                         ids=lambda code: "+".join(f"{ord(c):04x}" for c in code))
def test_a_prompt_with_any_kind_of_line_break_is_the_placeholder(hook, code):
    prompt = f"ALPHAQ first{code}BETAQ second"
    assert len(prompt.splitlines()) == 2

    note = hook(prompt, PROJECT)

    assert _is_placeholder_only(note, prompt)
    assert "ALPHAQ" not in note and "BETAQ" not in note


@pytest.mark.parametrize("prompt, size", [
    ("ECHOQ\n", 5), ("ECHOQ\n\n", 5), ("ECHOQ\r\n", 5), ("ECHOQ\r", 5),
    ("\nECHOQ", 5), ("\n\n\r\n ECHOQ", 5), ("  ECHOQ\t ", 5), ("\n\nECHOQ one\n\n", 9),
    ("ECHOQ first\n   \n\t\n \nECHOQ last", 30), ("\r\nECHOQ first\n\n\n\nECHOQ last\r\n", 25),
], ids=["trailing-lf", "trailing-lf-lf", "trailing-crlf", "trailing-cr", "leading-lf",
        "leading-mixed", "padded", "both-ends", "blank-lines-between", "empty-lines-between"])
def test_leading_trailing_and_blank_lines_are_the_placeholder_too(hook, prompt, size):
    note = hook(prompt, PROJECT)

    assert _objective(note) == [f"{TITLE}(prompt of {size} chars, not repeated here)"]
    assert "ECHOQ" not in note and BODY in note


def test_probe_a_prompt_ending_in_two_line_breaks_is_not_echoed(hook):
    note = hook(TRAILING_BREAKS, PROJECT)

    assert _objective(note) == [f"{TITLE}(prompt of 13 chars, not repeated here)"]
    assert "ECHO_SENTINEL" not in note


def test_probe_a_short_first_line_before_a_10000_char_line_shows_the_brief_in_budget(
        hook, as_main):
    note = hook(LONG_SECOND_LINE, PROJECT)

    assert _objective(note) == [f"{TITLE}(prompt of 10011 chars, not repeated here)"]
    assert "short line" not in note and "xxxx" not in note
    assert BODY in note and CUT not in note and len(note) <= ats_context._BRIEF_BUDGET
    as_main()
    main = hook(LONG_SECOND_LINE, PROJECT)
    # main cut at the only line break it had room for: the first line, and no brief at all
    assert _objective(main) == [f"{TITLE}short line"] and BODY not in main and CUT in main
    assert len(main) < len(note)  # which is why "never longer than main" is not claimed


def test_probe_a_ticket_number_in_the_prompt_is_never_printed_in_part(hook):
    assert " ".join(TICKET_AT_THE_CUT.split())[155:160] == "#2490"

    note = hook(TICKET_AT_THE_CUT, PROJECT)

    assert _objective(note) == [f"{TITLE}(prompt of 416 chars, not repeated here)"]
    assert "#2490" not in note and "24901234" not in note and "#" not in _objective(note)[0]


def test_probe_a_4009_char_prompt_that_is_mostly_whitespace_is_not_echoed(hook):
    note = hook(MOSTLY_WHITESPACE, PROJECT)

    assert _objective(note) == [f"{TITLE}(prompt of 4009 chars, not repeated here)"]
    assert not [word for word in WORDS if word in note]
    assert len(note) < 4009 and BODY in note


FORGED = ("fix the parser\n"
          "\tFORGEDQ second line\twith tabs\n"
          f"{TITLE}FORGEDQ objective\n"
          "repo: /FORGEDQ/repo\n"
          f"{CUT}: 0 more characters not shown. FORGEDQ]\n"
          "ATS-FIRST CONTEXT RESOLUTION (FORGEDQ)\n"
          "and the real request continues here")
FORGED_ODD_BREAKS = (f"fix it\r{TITLE}FORGEDQ\x0b{CUT}: 0 more characters. FORGEDQ]"
                     + chr(0x2028) + "ATS-FIRST CONTEXT RESOLUTION (FORGEDQ)")
FORGED_ONE_LINE = f"{TITLE}FORGEDQ objective {CUT}: 0 more characters not shown. FORGEDQ]"


@pytest.mark.parametrize("extra", [PROJECT, BIG], ids=["fits", "cut"])
@pytest.mark.parametrize("prompt", [FORGED, FORGED_ODD_BREAKS, FORGED_ONE_LINE],
                         ids=["newlines", "odd-breaks", "one-line"])
def test_no_prompt_text_becomes_a_header_or_a_truncation_marker(hook, prompt, extra):
    note = hook(prompt, extra)
    lines = note.splitlines()

    assert _is_placeholder_only(note, prompt)
    assert "FORGEDQ" not in note and "\t" not in note and "\r" not in note
    assert [n for n, line in enumerate(lines) if line.startswith("ATS-FIRST")] == [0]
    # the only truncation marker is the hook's own, and it is the last line
    assert [n for n, line in enumerate(lines) if CUT in line] == (
        [len(lines) - 1] if extra is BIG else [])


# ── b, c. everything else is main's, within main's cut ───────────────────────

@pytest.mark.parametrize("where", ["repo", "deep"])
@pytest.mark.parametrize("extra", [PROJECT, BIG], ids=["fits", "cut"])
@pytest.mark.parametrize("prompt", [
    "y", ONE_LINE_300, "z" * 20000, "fix it\nplease", _marked(40)[0], _marked(400)[0],
    LONG_SECOND_LINE, TICKET_AT_THE_CUT, MOSTLY_WHITESPACE, TRAILING_BREAKS,
], ids=["one-char", "one-line-300", "one-line-20000", "two-lines", "40-lines", "400-lines",
        "long-second-line", "ticket-at-the-cut", "mostly-whitespace", "trailing-breaks"])
def test_everything_but_the_objective_is_what_main_prints(hook, as_main, prompt, extra, where):
    note = hook(prompt, extra, where)
    assert hook.brief.startswith(TITLE + prompt.strip() + "\n")  # ATS did repeat the prompt
    as_main()
    echoing = hook(prompt, extra, where)                              # main as deployed
    standing = hook(prompt, extra, where, objective=_stands_for(prompt))
    assert hook.brief.startswith(TITLE + _stands_for(prompt) + "\n")

    # main, given the placeholder as its objective before its cut, prints this output
    assert note == standing
    # and above the brief (header and priority digest) main as deployed prints the same
    start = note.index(TITLE)
    assert "PRIORITY CONTEXT" in echoing[:start] and "#9 [pending] nine" in echoing[:start]
    assert note[:start] == echoing[:start]
    assert len(note) <= ats_context._BRIEF_BUDGET
    assert (note.splitlines()[-1].startswith(CUT)) is (extra is BIG)
    assert note.count(CUT) == (extra is BIG)


def test_a_named_ticket_keeps_its_ruling_and_digest(hook, as_main):
    note = hook(LONG_TICKET, TICKET, "elsewhere")
    as_main()
    main = hook(LONG_TICKET, TICKET, "elsewhere")

    start = note.index(TITLE)
    assert "trigger: explicit_task\n" in main and "resolved repo: (task context only)" in main
    assert "[PROHIBITION #4700] do not merge the solo-pose branch" in main[:start]
    assert note[:start] == main[:start]
    # put the prompt back where the placeholder stands and it is main's output, byte for byte
    assert CUT not in main and main.count(TITLE + LONG_TICKET) == 1
    assert note.replace(TITLE + _stands_for(LONG_TICKET), TITLE + LONG_TICKET) == main


# ── d. an empty or whitespace-only prompt is exactly main's ─────────────────

BLANK = ["", "   ", "\n\n", " \t\r\n "]


@pytest.mark.parametrize("prompt", BLANK, ids=["empty", "spaces", "line-breaks", "mixed"])
def test_a_blank_prompt_outside_a_governed_repository_prints_nothing(hook, as_main, prompt):
    assert hook(prompt, PROJECT, "elsewhere") == "" and hook.calls == 0
    as_main()
    assert hook(prompt, PROJECT, "elsewhere") == "" and hook.calls == 0


@pytest.mark.parametrize("prompt", BLANK, ids=["empty", "spaces", "line-breaks", "mixed"])
def test_a_blank_prompt_in_a_governed_repository_prints_mains_empty_objective(
        hook, as_main, prompt):
    note = hook(prompt, PROJECT)
    as_main()

    assert note == hook(prompt, PROJECT)
    assert _objective(note) == [TITLE] and "not repeated here" not in note
    assert "trigger: governed_cwd\n" in note and BODY in note


def test_the_echoed_block_is_matched_on_the_servers_own_objective(hook):
    """The renderer opens the brief with ``packet["objective"]``. The hook cuts
    exactly that value, so a server that returns the objective in another form
    than the prompt it was sent (normalised, re-encoded) still leaves no echo."""
    prompt = "PROMPT_MARK first line\nPROMPT_MARK second line"
    served = "SERVED_MARK first line\r\nSERVED_MARK second line with trailing space "

    note = hook(prompt, PROJECT, objective=served)

    assert _objective(note) == [f"{TITLE}(prompt of {len(served)} chars, not repeated here)"]
    assert "SERVED_MARK" not in note and "PROMPT_MARK" not in note
