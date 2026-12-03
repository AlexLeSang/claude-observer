#!/usr/bin/env python3
"""Outcomes per ticket, to judge a model or effort change by what it produced, not by what it cost.

    agent_eval_report.py [--since T] [--until T] [--json] [--board DIR] [--capture PATH]

For every ticket that reached `done` inside the window (the time of its first move to `done` in the board's
`activity.jsonl`; `--since`/`--until` are inclusive ISO-8601 timestamps, none means no bound):

- done without reopen: no later move out of `done` in that history;
- reviewer findings per round: the majors and minors of each review round, read from the `Verdict:` line of the
  reviewer's final message, as the tickets view reads it (`agent_ticket_report`: the ticket's review-phase sessions
  and runs, oldest first, numbered R1, R2, ...; parallel reviewers of one round each count as a round). No handoff file
  is read: review results live in the ticket's notes and in the reviewer's final message;
- rounds to no open major: the first round of the clean run that ends the reviews (the last round decides: a
  later round with majors, or a gap in the round numbers, restarts it; none when the last round has majors);
- the crew's model mix: the models and efforts of the ticket's rows in the tickets view
  (`reflect_report.py tickets`, `agent_ticket_report.build_report`), whole ticket, not only the window. Tickets
  are grouped by their most used model and effort.

Nothing is dropped silently: a review round whose final message has no readable `Verdict:` line makes its
ticket `unparsed` (its rounds-to-clean is then unknown) and is counted; so are tickets with no review round,
undated moves and torn board-history lines. The board history is opened through `regular_file.open_regular` (no
FIFO, no link) and read up to a byte cap; names that come from a capture go through `safe_name.clean_name_or`.
File names and paths are never printed.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_iteration_report import format_table, plural
from agent_ticket_report import (
    UNKNOWN_STATUS,
    TicketReport,
    TicketRow,
    is_unattributed,
    read_board,
    ticket_sort_key,
)
from agent_usage_report import parse_timestamp as _parse_iso
from capture_paths import project_home
from regular_file import open_regular
from safe_name import clean_name_or, one_line, printable_text

MAX_HISTORY_BYTES: Final[int] = 64 * 1024 * 1024  # the board's activity log is read up to here
MAX_HISTORY_LINE_BYTES: Final[int] = 1024 * 1024  # a longer line is torn, not parsed
MAX_VERDICT_LINE_CHARS: Final[int] = 2000  # a longer verdict line is read up to here
MAX_BLANKS_AFTER_HEADING: Final[int] = 2  # `## Verdict`, then at most this many blank lines, then the text
_NUMBER_WORDS: Final[dict[str, int]] = {
    word: value
    for value, words in enumerate(
        [
            "no none zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
        ]
    )
    for word in words.split()
}
_COUNT: Final[str] = rf"(?:[0-9]{{1,4}}(?![0-9])|{'|'.join(sorted(_NUMBER_WORDS, key=len, reverse=True))})"
# The closed list of verdict phrasings that are read (the whole text of the verdict line must match, nothing is
# guessed): an optional one-word verdict (`PASS.`, `FIX,`, `clean:`; PASS and clean need 0 majors, FIX needs more), then either `<n> majors[, <m> minors]` or
# `MAJORS <n>[, MINORS <m>]` (the structured form `Verdict: MAJORS <n>, MINORS <m>`). Counts are one to four ASCII
# digits or a number word up to twelve (`no`, `none`, `zero` are 0). Anything else is unknown, never a count.
_AND: Final[str] = r"(?:\s*[,;]\s*|\.\s+|\s+)(?:and\s+)?"
_CLOSED_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?P<lead>pass|fix|clean)\s*[.,:]\s*)?"
    rf"(?:(?P<n1>{_COUNT})\s+majors?(?:{_AND}(?P<m1>{_COUNT})\s+minors?)?"
    r"|majors?\s*[:=]?\s*(?P<n2>[0-9]{1,4})(?![0-9])(?:\s*,\s*minors?\s*[:=]?\s*(?P<m2>[0-9]{1,4})(?![0-9]))?)"
    r"\s*\.?",
    re.IGNORECASE,
)
_VERDICT_RE: Final[re.Pattern[str]] = re.compile(r"^[#*|\s]*verdict\b[*\s]*:?[*\s]*(?P<rest>.*)$", re.IGNORECASE)
_WORD: Final[str] = "verdict"
_BREAK_RE: Final[re.Pattern[str]] = re.compile(
    r"[\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]"
)  # `str.splitlines` ends a line here
_EDGE: Final[str] = "*`| \t"  # markdown and table marks around the verdict text


def _count(text: str) -> int:
    lowered = text.lower()
    return _NUMBER_WORDS[lowered] if lowered in _NUMBER_WORDS else int(text)


def _verdict_texts(lines: list[str]) -> list[str | None]:
    """The text of every `Verdict` line, in order; None stands for a statement that cannot be read (a bare
    `## Verdict` heading with nothing under it, or a line longer than MAX_VERDICT_LINE_CHARS: such a line is never
    cut and read, it is unknown). A bare heading takes the first line under it instead (after at most
    MAX_BLANKS_AFTER_HEADING blank lines). Each statement is one line: nothing after it can change what it says."""
    out: list[str | None] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        at += 1
        found = _VERDICT_RE.match(line)
        if not found:
            continue
        if len(line) > MAX_VERDICT_LINE_CHARS:
            out.append(None)
            continue
        rest = found["rest"].strip()
        if rest:
            out.append(rest)
            continue
        blanks = 0
        while at < len(lines) and not lines[at].strip() and blanks < MAX_BLANKS_AFTER_HEADING:
            at += 1
            blanks += 1
        if at >= len(lines) or len(lines[at]) > MAX_VERDICT_LINE_CHARS or _BREAK_RE.search(lines[at]):
            out.append(None)
            continue
        out.append(lines[at].strip())
        at += 1
    return out


def _read_one(said: str | None) -> tuple[int, int | None] | None:
    """One verdict statement as (majors, minors), or None when it is not in the closed list in full."""
    if not said:
        return None
    found = _CLOSED_RE.fullmatch(said.strip(_EDGE))
    if found is None:
        return None
    major = _count(found["n1"] or found["n2"])
    lead = (found["lead"] or "").lower()
    if (lead == "fix" and major == 0) or (lead in ("pass", "clean") and major > 0):
        return None  # the lead word contradicts the count
    minor = found["m1"] or found["m2"]
    return major, None if minor is None else _count(minor)


_SPELL: Final[re.Pattern[str]] = re.compile(r"\?*".join(f"[{c}?]" for c in _WORD))


def _disguised(line: str) -> bool:
    """True when the line could spell the word through placeholders: ASCII punctuation, digits and spaces are
    dropped, every non-ASCII character becomes `?` and may stand for any letter (a zero-width or soft-hyphen mark,
    a look-alike or fullwidth letter), and ASCII letters must then show `verdict` in order. Fails closed: the
    line must also hold an ASCII letter, so a line with no ASCII letter at all is not matched."""
    squashed = "".join(c if c.isascii() else "?" for c in line.casefold() if not (c.isascii() and not c.isalpha()))
    return squashed.strip("?") != "" and _SPELL.search(squashed) is not None  # a line of only `?` is no spelling


def parse_verdict(text: str) -> tuple[int, int | None] | None:
    """(majors, minors) of the `Verdict` line of a reviewer's final message, or None (UNKNOWN) when it cannot be read
    unambiguously. FAILS CLOSED: only a line that matches the closed list in full is read (see `_CLOSED_RE`; the
    structured form is `Verdict: MAJORS <n>, MINORS <m>`), so a round with an unclear verdict is never clean and
    never no-open-major. Minors is None when the line gives no minors count. A line over MAX_VERDICT_LINE_CHARS, a
    lead word that contradicts the count (`PASS, 3 majors`, `FIX, 0 majors`) and a later `Verdict` line that reads
    differently or not at all are all None, as is any line that holds the word `verdict` and is not a readable `Verdict` line (or holds another line break). Only `Verdict` lines are read, never the lines between them."""
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").split("\n")
    # Fail closed by design: the lines are cut on "\n" only, and a line that holds any other line break (what
    # `str.splitlines` would cut at) and the word is unknown, since a second statement could hide behind the break.
    # Every line that holds the word `verdict`, whatever comes before it, must be a `Verdict` line this reads.
    for line in lines:
        folded = line.casefold()
        if _WORD not in folded and _disguised(line):
            return None  # the word spelled with look-alikes, marks or splits is a mention that cannot be read
        if _WORD in folded and (_BREAK_RE.search(line) or not _VERDICT_RE.match(line)):
            return None
    said = _verdict_texts(lines)
    if not said:
        return None
    first = _read_one(said[0])
    if first is None or any(_read_one(later) != first for later in said[1:]):
        return None
    return first


# --- review rounds (from the tickets view) -------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Round:
    """One review round of a ticket: the majors and minors its `Verdict:` line gave. `minors` is None when the
    line gives no minors count."""

    majors: int
    minors: int | None


@dataclasses.dataclass
class Reviews:
    reviews: dict[str, dict[int, Round]] = dataclasses.field(default_factory=dict)  # ticket -> round -> Round
    unparsed: Counter[str] = dataclasses.field(default_factory=Counter)  # ticket -> rounds with no readable result
    rounds: int = 0  # review rounds seen
    unknown: int = 0  # review rounds whose final message has no readable verdict (never counted clean)


def read_reviews(rows: dict[str, TicketRow] | None) -> Reviews:
    """The review rounds of every ticket row of the tickets view, numbered 1, 2, ... in the order the view
    gives them (oldest first). A round with no readable `Verdict:` line (the view holds None) is added to
    `unparsed` for its ticket, never counted clean. No view (None) means no rounds at all."""
    out = Reviews()
    for ticket, row in (rows or {}).items():
        for number, found in enumerate(row.review_rounds, start=1):
            out.rounds += 1
            if found.verdict is None:
                out.unparsed[ticket] += 1
                out.unknown += 1
            else:
                out.reviews.setdefault(ticket, {})[number] = Round(found.verdict[0], found.verdict[1])
    return out


def _read_capped(path: Path, root: Path, cap: int) -> bytes | None:
    """Up to `cap` bytes of a regular, non-link file under `root`, else None."""
    fd = open_regular(path, root)
    if fd is None:
        return None
    try:
        chunks: list[bytes] = []
        size = 0
        while size < cap:
            chunk = os.read(fd, min(cap - size, 64 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


# --- the board's history ---------------------------------------------------------------------

DONE: Final[str] = "done"
_FRACTION_RE: Final[re.Pattern[str]] = re.compile(r"(\.[0-9]{6})[0-9]+")
_MAX_TICKET_ID: Final[int] = 99999  # ids are one to five digits everywhere


def parse_timestamp(text: object) -> datetime | None:
    """An ISO-8601 stamp as aware UTC, else None. The board writes nanoseconds, which Python 3.10 cannot read,
    so the fraction is cut to microseconds first."""
    return _parse_iso(_FRACTION_RE.sub(r"\1", text)) if isinstance(text, str) else None


@dataclasses.dataclass
class History:
    present: bool = False  # the activity log could be read at all
    first_done: dict[str, datetime | None] = dataclasses.field(default_factory=dict)  # None: no usable stamp
    reopened: set[str] = dataclasses.field(default_factory=set)  # a move out of `done` after the first `done`
    torn: int = 0  # lines that are not a usable move event (the log's other actions are not counted)
    truncated: bool = False  # the log is longer than MAX_HISTORY_BYTES


def _transition(event: dict[str, object]) -> tuple[str, str, str] | None:
    """(ticket, from, to) of a `move` event, else None when the event is torn. Statuses are lower-cased."""
    ticket = event.get("task_id")
    detail = event.get("detail")
    if type(ticket) is not int or not 0 < ticket <= _MAX_TICKET_ID or not isinstance(detail, str):
        return None
    parts = [part.strip().lower() for part in detail.split(" -> ")]
    return (str(ticket), parts[0], parts[1]) if len(parts) == 2 and all(parts) else None


def read_history(board: Path) -> History:
    """Each ticket's first move to `done` and whether it was moved out of `done` afterwards, from
    `<board>/activity.jsonl`, in file order."""
    out = History()
    raw = _read_capped(board / "activity.jsonl", board, MAX_HISTORY_BYTES + 1)
    if raw is None:
        return out
    out.present = True
    out.truncated = len(raw) > MAX_HISTORY_BYTES
    lines = raw[:MAX_HISTORY_BYTES].split(b"\n")
    if out.truncated and lines.pop().strip():
        out.torn += 1  # the line the cap cut
    for line in lines:
        if not line.strip():
            continue
        event = _event(line)
        if event is None:
            out.torn += 1
        elif event.get("action") == "move":
            moved = _transition(event)
            if moved is None:
                out.torn += 1
                continue
            ticket, before, after = moved
            if after == DONE and ticket not in out.first_done:
                out.first_done[ticket] = parse_timestamp(event.get("timestamp"))
            elif before == DONE and after != DONE and ticket in out.first_done:
                out.reopened.add(ticket)
    return out


def _event(line: bytes) -> dict[str, object] | None:
    if len(line) > MAX_HISTORY_LINE_BYTES:
        return None
    try:
        event = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


# --- one row per ticket --------------------------------------------------------------------

UNKNOWN_MIX: Final[str] = "?"
MODEL_PREFIX: Final[str] = "claude-"
NONE: Final[str] = "-"


@dataclasses.dataclass
class TicketEval:
    ticket: str
    status: str
    reopened: bool
    rounds: dict[int, Round]
    unparsed: int  # review rounds of the ticket that gave no result
    rounds_to_clean: int | None  # first round of the final clean run; None when unknown
    models: dict[str, int]
    efforts: dict[str, int]

    @property
    def mix(self) -> str:
        """The most used model and effort, `?` for a part the tickets view does not have."""
        return f"{_top(self.models)}/{_top(self.efforts)}"


@dataclasses.dataclass
class Group:
    mix: str
    tickets: int = 0
    reopened: int = 0
    clean_rounds_sum: int = 0
    clean_rounds_n: int = 0  # tickets with a known rounds-to-clean
    majors: int = 0
    minors: int = 0  # rounds that gave no minors count add nothing
    unparsed_tickets: int = 0


@dataclasses.dataclass
class EvalReport:
    since: str | None
    until: str | None
    tickets: list[TicketEval]
    groups: list[Group]
    history: History
    reviews: Reviews
    undated: int  # tickets whose first `done` has no usable time (kept by the window)
    no_review_file: int  # tickets of the window with no review round at all
    tickets_view: str | None  # why the model mix is missing, else None


def _top(counts: dict[str, int]) -> str:
    """The most used name, ties by name, without the `claude-` prefix; `?` when there is none."""
    if not counts:
        return UNKNOWN_MIX
    name = min(counts, key=lambda key: (-counts[key], key))
    return name.removeprefix(MODEL_PREFIX)


def _cleaned(counts: dict[str, int]) -> dict[str, int]:
    """Counts by name, each name through the name cleaner (names that clean to one add up), most used first."""
    merged: Counter[str] = Counter()
    for name, count in counts.items():
        merged[clean_name_or(name)] += count
    return dict(sorted(merged.items(), key=lambda item: (-item[1], item[0])))


def rounds_to_clean(rounds: dict[int, Round], unparsed: int) -> int | None:
    """The first round of the clean run that ends the review: the last round decides. None when the last round
    has majors, no round is known, or a review round gave no readable verdict (a round that might have had majors is then
    unknown). The run walks back over consecutive round numbers while the earlier round has 0 majors."""
    if unparsed or not rounds:
        return None
    last = max(rounds)
    if rounds[last].majors:
        return None
    first = last
    while first - 1 in rounds and rounds[first - 1].majors == 0:
        first -= 1
    return first


def view_rows(report: TicketReport) -> dict[str, TicketRow]:
    """The tickets view's rows by ticket id, without the `(unattributed...)` rows."""
    return {row.ticket: row for row in report.rows if not is_unattributed(row.ticket)}


def build_eval(
    history: History,
    reviews: Reviews,
    rows: dict[str, TicketRow] | None,
    statuses: dict[str, str],
    window: tuple[datetime | None, datetime | None, str | None, str | None] = (None, None, None, None),
    tickets_view: str | None = None,
) -> EvalReport:
    """The tickets that reached `done` inside the window (`since`, `until`, inclusive; a first `done` with no
    usable time is kept and counted) with their outcomes and crew, and the same grouped by crew mix."""
    since, until, since_raw, until_raw = window
    chosen = [
        ticket
        for ticket, at in history.first_done.items()
        if at is None or ((since is None or at >= since) and (until is None or at <= until))
    ]
    evals = []
    for ticket in sorted(chosen, key=ticket_sort_key):
        row = (rows or {}).get(ticket)
        rounds = reviews.reviews.get(ticket, {})
        unparsed = reviews.unparsed[ticket]
        evals.append(
            TicketEval(
                ticket=ticket,
                status=statuses.get(ticket, UNKNOWN_STATUS),
                reopened=ticket in history.reopened,
                rounds=dict(sorted(rounds.items())),
                unparsed=unparsed,
                rounds_to_clean=rounds_to_clean(rounds, unparsed),
                models=_cleaned(dict(row.models)) if row else {},
                efforts=_cleaned(dict(row.efforts)) if row else {},
            )
        )
    groups: dict[str, Group] = {}
    for found in evals:
        group = groups.setdefault(found.mix, Group(found.mix))
        group.tickets += 1
        group.reopened += found.reopened
        group.unparsed_tickets += found.unparsed > 0
        if found.rounds_to_clean is not None:
            group.clean_rounds_sum += found.rounds_to_clean
            group.clean_rounds_n += 1
        group.majors += sum(r.majors for r in found.rounds.values())
        group.minors += sum(r.minors or 0 for r in found.rounds.values())
    return EvalReport(
        since=since_raw,
        until=until_raw,
        tickets=evals,
        groups=sorted(groups.values(), key=lambda g: (-g.tickets, g.mix)),
        history=history,
        reviews=reviews,
        undated=sum(1 for ticket in chosen if history.first_done[ticket] is None),
        no_review_file=sum(1 for e in evals if not e.rounds and not e.unparsed),
        tickets_view=tickets_view,
    )


# --- output ----------------------------------------------------------------------------------


def _window(report: EvalReport) -> str:
    parts = []
    if report.since is not None:
        parts.append(f"since {one_line(report.since)}")
    if report.until is not None:
        parts.append(f"until {one_line(report.until)}")
    return " ".join(parts) or "no window"


def _rounds_text(found: TicketEval) -> str:
    shown = [f"R{n} {r.majors}/{'?' if r.minors is None else r.minors}" for n, r in found.rounds.items()]
    if found.unparsed:
        shown.append(f"{found.unparsed} unparsed")
    return ", ".join(shown) or "no review round"


def _clean_text(found: TicketEval) -> str:
    if found.unparsed:
        return "?"
    return NONE if found.rounds_to_clean is None else str(found.rounds_to_clean)


def _group_row(group: Group) -> list[str]:
    mean = f"{group.clean_rounds_sum / group.clean_rounds_n:.1f}" if group.clean_rounds_n else NONE
    return [
        group.mix,
        f"{group.tickets:,}",
        f"{group.tickets - group.reopened:,}",
        f"{group.reopened:,}",
        mean,
        f"{group.clean_rounds_n:,}",
        f"{group.majors:,}",
        f"{group.minors:,}",
        f"{group.unparsed_tickets:,}",
    ]


def _notes(report: EvalReport) -> list[str]:
    unparsed = sum(1 for e in report.tickets if e.unparsed)
    notes = []
    if not report.history.present:
        notes.append("  no board history (activity.jsonl) could be read: no ticket is known to be done")
    if report.history.truncated:
        notes.append("  the board history is longer than the read cap: the newest events are not read")
    if report.history.torn:
        notes.append(f"  {plural(report.history.torn, 'board history line')} not usable (torn or not a move) left out")
    if report.undated:
        notes.append(f"  {plural(report.undated, 'ticket')} done at no usable time: the window kept them")
    if unparsed:
        notes.append(
            f"  {plural(unparsed, 'ticket')} with a review round that gave no result (no Verdict line with a majors "
            "count in the reviewer's final message): its rounds to clean is unknown (?)"
        )
    if report.no_review_file:
        notes.append(f"  {plural(report.no_review_file, 'ticket')} with no review round")
    if report.reviews.unknown:
        notes.append(
            f"  {plural(report.reviews.unknown, 'review round')} with an unknown verdict: never counted clean, "
            "never no-open-major"
        )
    if report.tickets_view:
        notes.append(f"  no model mix: {printable_text(report.tickets_view)}")
    return notes


LEGEND: Final[list[str]] = [
    "  reopen = moved out of done after its first done; rounds = R<round> majors/minors from the reviewers' final messages",
    "  (? = no minors count; parallel reviewers each count as a round); clean = first round of the final run of",
    "  rounds with 0 majors, so the last round decides (- none, ? = a review round gave no readable verdict;",
    "  only an exact verdict line is read (`Verdict: MAJORS <n>, MINORS <m>`), else the round is unknown, never clean);",
    "  mix = most used model/effort of the ticket's tickets-view row (whole ticket, not only the window);",
    "  ? = no row",
]


def format_report(report: EvalReport) -> str:
    """The table: a summary line, one row per ticket, one row per crew mix, the notes."""
    tickets = report.tickets
    reopened = sum(1 for e in tickets if e.reopened)
    head = (
        f"Ticket outcomes ({_window(report)}): {plural(len(tickets), 'ticket')} done, "
        f"{len(tickets) - reopened} without reopen, {reopened} reopened"
    )
    blocks = [[head]]
    if tickets:
        per_ticket = format_table(
            ["ticket", "status", "reopen", "rounds", "clean", "mix"],
            [
                [f"#{e.ticket}", e.status, "yes" if e.reopened else "no", _rounds_text(e), _clean_text(e), e.mix]
                for e in tickets
            ],
            left=1,
            text=(1, 2, 3, 5),
        )
        per_mix = format_table(
            ["mix", "tickets", "no reopen", "reopened", "avg clean", "n clean", "majors", "minors", "unparsed"],
            [_group_row(g) for g in report.groups],
            left=1,
        )
        blocks = [[head, *per_ticket, *LEGEND], ["By crew mix (most used model/effort)", *per_mix]]
    notes = _notes(report)
    if notes:
        blocks.append(["Notes", *notes])
    return "\n\n".join("\n".join(block) for block in blocks)


def to_json(report: EvalReport) -> str:
    """The same as a JSON document: window, summary counts, one object per ticket and per crew mix."""
    tickets = report.tickets
    document = {
        "window": {"since": report.since, "until": report.until},
        "summary": {
            "tickets": len(tickets),
            "done_without_reopen": sum(1 for e in tickets if not e.reopened),
            "reopened": sum(1 for e in tickets if e.reopened),
            "unparsed_tickets": sum(1 for e in tickets if e.unparsed),
            "no_review_round": report.no_review_file,
            "undated_done": report.undated,
            "history_present": report.history.present,
            "history_truncated": report.history.truncated,
            "history_torn_lines": report.history.torn,
            "review_rounds": report.reviews.rounds,
            "review_rounds_unknown": report.reviews.unknown,
        },
        "tickets_view": report.tickets_view,
        "tickets": [
            {
                "ticket": e.ticket,
                "status": e.status,
                "done_without_reopen": not e.reopened,
                "rounds": [{"round": n, "majors": r.majors, "minors": r.minors} for n, r in e.rounds.items()],
                "unparsed_review_rounds": e.unparsed,
                "rounds_to_clean": e.rounds_to_clean,
                "mix": e.mix,
                "models": e.models,
                "efforts": e.efforts,
            }
            for e in tickets
        ],
        "groups": [
            {
                "mix": g.mix,
                "tickets": g.tickets,
                "done_without_reopen": g.tickets - g.reopened,
                "reopened": g.reopened,
                "rounds_to_clean_sum": g.clean_rounds_sum,
                "rounds_to_clean_n": g.clean_rounds_n,
                "majors": g.majors,
                "minors": g.minors,
                "unparsed_tickets": g.unparsed_tickets,
            }
            for g in report.groups
        ],
    }
    return printable_text(json.dumps(document, indent=2))


# --- the command ------------------------------------------------------------------------------

SCAN_SECONDS: Final[float] = 240.0  # the transcript scan budget of the tickets view, as `reflect_report.py` gives it


def load_tickets_view(
    home: Path, cwd: Path, capture_arg: str | None, board: dict[str, str]
) -> tuple[TicketReport | None, str | None]:
    """The tickets view's report for this project (the one `reflect_report.py tickets` prints, as rows), or
    (None, why not). It reads the project's plugin capture only, found and checked the way `reflect_report.py`
    does, and never starts anything. The capture is not cut to the window: a ticket's crew is the whole ticket's."""
    # Imported here: the report modules load only when a view is asked for.
    import agent_session_report as session_report  # noqa: PLC0415  # the report modules load only when a view is asked for
    import agent_telemetry as telemetry  # noqa: PLC0415  # the report modules load only when a view is asked for
    import agent_ticket_report as ticket_report  # noqa: PLC0415  # the report modules load only when a view is asked for
    import agent_usage_report as usage_report  # noqa: PLC0415  # the report modules load only when a view is asked for
    import reflect_report  # noqa: PLC0415  # the report modules load only when a view is asked for

    try:
        capture, _ = reflect_report.resolve_capture(home, capture_arg)
    except reflect_report.Refusal as refusal:
        return None, str(refusal)
    label = telemetry.project_label_from_settings(cwd)
    project_filter = telemetry.ProjectFilter(label, None) if label else None
    project_dir = project_filter.project_dir if project_filter else usage_report.default_project_dir()
    loaded = session_report.load_capture(capture, project_filter)
    return ticket_report.build_report(loaded, project_dir, board, budget_seconds=SCAN_SECONDS), None


def main(argv: list[str] | None = None, cwd: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Outcomes per ticket done in a window, by crew model mix.")
    parser.add_argument("--since", help="ISO-8601 start of the window (inclusive)")
    parser.add_argument("--until", help="ISO-8601 end of the window (inclusive)")
    parser.add_argument("--json", action="store_true", help="print a JSON document instead of the table")
    parser.add_argument("--board", help="the kanban directory (default: kanban in the project home)")
    parser.add_argument("--capture", help="the plugin capture, relative to the project home or absolute")
    args = parser.parse_args(argv)
    since, until = parse_timestamp(args.since), parse_timestamp(args.until)
    for flag, raw, parsed in (("--since", args.since, since), ("--until", args.until, until)):
        if raw is not None and parsed is None:
            print(f"{flag} {one_line(raw)!r} is not an ISO-8601 timestamp", file=sys.stderr)
            return 2
    if since is not None and until is not None and since > until:
        print("--since is after --until", file=sys.stderr)
        return 2
    here = cwd or Path.cwd()
    home = project_home(here)
    board = Path(args.board) if args.board else home / "kanban"
    statuses = read_board(board)
    view, why = load_tickets_view(home, here, args.capture, statuses)
    rows = view_rows(view) if view else None
    report = build_eval(
        read_history(board),
        read_reviews(rows),
        rows,
        statuses,
        (since, until, args.since, args.until),
        why,
    )
    sys.stdout.write((to_json(report) if args.json else printable_text(format_report(report))) + "\n")
    return 0 if report.history.present else 3


if __name__ == "__main__":
    sys.exit(main())
