"""What the report views share to read the rollup ledger past the raw data (the readers of the durable history).

The ledger (`rollup_ledger.py`) keeps one row per session after the capture or the transcripts are gone. A view asks
`ledger_sessions` for the rows its raw data no longer holds, labels them `ledger` (the row's stored origin stays in
`origin`), and prints one `legend_line` under its table. The ledger is untrusted input: `read_ledger` skips and counts
the lines it cannot read, and `agent_session_report.with_ledger` skips and counts a row it cannot build. The
sessions view is tested over a torn line, a non-object, a path as a session id, wrong-typed, over-large and
unhashable fields, and an impossible date.
"""

from __future__ import annotations

import dataclasses
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rollup_ledger as rl

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

LEDGER = "ledger"
UNAVAILABLE = "ledger unavailable"
PROJECT_FILTERED_NOTE = (
    "ledger rows left out under a project filter (this view does not read the ledger when filtered); "
    "the all-projects view adds them"
)
COUNT_ONLY_PROJECT_FILTERED_NOTE = (
    "ledger rows left out under a project filter (this view does not read the ledger when filtered); "
    "the all-projects view counts them"
)
UNLABELLED_NOTE = (
    "{count} ledger session{s} with no project label left out under the project filter; the all-projects view adds them"
)
MIXED_LEGEND = "sources: mixed (see --json)"
LEGEND_PREFIX = "sources: "


@dataclasses.dataclass(frozen=True)
class LedgerSessions:
    """The ledger sessions a view may add to its raw ones, and what it must say about the ledger."""

    status: str  # "ok" | "absent" | "unreadable" | "project_filtered" (no ledger row is added under a project filter)
    rows: tuple[dict[str, Any], ...] = ()
    skipped: int = 0  # ledger lines that could not be read
    newer_schema: bool = False  # a row was written by a newer version and was left out
    undated: int = 0  # rows with no usable first stamp, left out of a window
    unlabelled: int = 0  # rows with no project label, left out of a project's view (only counted with `project`)

    @property
    def killed(self) -> int:
        return sum(row.get("end") == "killed" for row in self.rows)

    @property
    def open(self) -> int:
        return sum(row.get("end") == "open" for row in self.rows)

    @property
    def unavailable(self) -> bool:
        """The ledger could not be used at all (as opposed to being used in part, or being empty)."""
        return self.status == "unreadable"


def _first_epoch(row: dict[str, Any]) -> float | None:
    first = row.get("first")
    if not isinstance(first, str) or rl.stamp(first) is None:
        return None
    return datetime.strptime(first, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def capture_session_ids(capture: Path) -> set[str]:
    """Every session id any record of the capture names (whatever the event kind), as the ledger writer reads them."""
    import agent_tool_report as tr  # noqa: PLC0415  # imported when called: it imports this module's dependencies

    return {session for record in tr.capture_records(capture) for session, _ in rl.record_items(record)}


def _row_label(row: dict[str, Any], project: str, project_sessions: Collection[str]) -> str | None:
    """The project a row belongs to: its own label, else `project` when the filter owns its session, else None."""
    label = rl.project_label(row.get("project"))
    return project if label is None and row["session"] in project_sessions else label


def ledger_sessions(
    capture: Path,
    raw_ids: Collection[str],
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    project_filtered: bool = False,
    project: str | None = None,
    project_sessions: Collection[str] = (),
) -> LedgerSessions:
    """The ledger sessions of the capture's directory that are not among `raw_ids` (every session id the raw data
    holds, before any window: a session still on disk is read from the disk) and whose first stamp lies in the
    window (a session counts whole in the window it started in; a row with no first stamp counts only when no bound
    is given). One ledger serves a whole capture, which may hold several projects (Open question 7 of the design).
    Under a project filter a view that passes the filter's label as `project` gets the rows that carry that label;
    a row with no label (written before the field, or of a session that never named one) is left out and counted in
    `unlabelled`; a row with no label whose session is in `project_sessions` (the sessions the project filter owns by
    their transcripts) is kept, as the filter keeps an unlabelled data point of such a session. A view that passes only `project_filtered` adds no row, whatever `raw_ids` holds, and the ledger is
    not read (only looked for: no file, nothing to leave out)."""
    if project_filtered and project is None:
        presence = rl.ledger_presence(rl.ledger_path(capture))
        return LedgerSessions("project_filtered" if presence == "present" else presence)
    read = rl.read_ledger(capture)
    if read.status != "ok":
        return LedgerSessions(read.status)
    windowed = since is not None or until is not None
    low = None if since is None else since.timestamp()
    high = None if until is None else until.timestamp()
    rows: list[dict[str, Any]] = []
    undated = unlabelled = 0
    newest = {row["session"]: index for index, row in enumerate(read.sessions)}  # `sessions` is oldest first
    for index, row in enumerate(read.sessions):
        if newest[row["session"]] != index or row["session"] in raw_ids:  # a repeated session id counts once
            continue
        first = _first_epoch(row)
        if first is None:
            undated += windowed
            if windowed:
                continue
        elif (low is not None and first < low) or (high is not None and first > high):
            continue
        if project is not None:
            label = _row_label(row, project, project_sessions)
            if label != project:
                unlabelled += label is None
                continue
        rows.append(row)
    return LedgerSessions("ok", tuple(rows), read.skipped, read.newer_schema, undated, unlabelled)


def status_note(found: LedgerSessions, *, any_session: bool, adds_rows: bool = True) -> str | None:
    """The line a text view prints about the ledger itself, or None. An unusable ledger always says so; an absent one
    only when the view found nothing else (so an empty answer is never taken for an empty history); an ok one says
    what it could not read and which rows are a floor. A view that only counts the ledger rows, never adds their
    figures (`adds_rows=False`), gets the wording without "the all-projects view adds them" and without the
    "at least" and "so far" floors, which speak of figures it does not print."""
    if found.status == "absent":
        return None if any_session else f"{UNAVAILABLE}: no history file yet"
    if found.status == "unreadable":
        return f"{UNAVAILABLE}: the history file cannot be read"
    if found.status == "project_filtered":
        return PROJECT_FILTERED_NOTE if adds_rows else COUNT_ONLY_PROJECT_FILTERED_NOTE
    parts = []
    if found.unlabelled:
        parts.append(UNLABELLED_NOTE.format(count=found.unlabelled, s="" if found.unlabelled == 1 else "s"))
    if found.newer_schema:
        parts.append(f"{UNAVAILABLE} in part: some rows were written by a newer version")
    if found.skipped:
        parts.append(f"{found.skipped} ledger line{'s' if found.skipped != 1 else ''} not read")
    if found.killed:
        parts.append(
            f"{found.killed} ledger session{'s' if found.killed != 1 else ''} without a session end{': at least' if adds_rows else ''}"
        )
    if found.open:
        parts.append(
            f"{found.open} ledger session{'s' if found.open != 1 else ''} still open when built{': so far' if adds_rows else ''}"
        )
    return "; ".join(parts) or None


def status_json(found: LedgerSessions) -> dict[str, Any]:
    """The `ledger` object of a --json document; `unlabelled` appears only when a project view left rows out."""
    return {
        "status": found.status,
        "sessions": len(found.rows),
        "skipped": found.skipped,
        "newer_schema": found.newer_schema,
        "killed": found.killed,
        "open": found.open,
        **({"unlabelled": found.unlabelled} if found.unlabelled else {}),
    }


def legend_line(parts: Iterable[tuple[str, str]], width: int) -> str:
    """One `sources:` line for a table: each part is (label, what it covers). The line is `sources: mixed (see
    --json)` when the full line would be wider than the table (`width`); a label outside the four is refused."""
    items = list(parts)
    for label, _ in items:
        if label not in rl.SOURCES:
            raise ValueError(f"not a source label: {label!r}")
    line = LEGEND_PREFIX + ", ".join(f"{label} ({what})" for label, what in items)
    return line if len(line) <= width else MIXED_LEGEND


def plural_sessions(count: int) -> str:
    return f"{count:,} session{'' if count == 1 else 's'}"


def sessions_legend(counts: Mapping[str, int], width: int) -> str:
    """The `sources:` line every report view prints under its table, from sessions per source label: each label says
    how many sessions it covers ("otel (3 sessions)"). The one place the wording is made, so no view words it its own
    way; `width` is the width the line must fit (see `legend_line`)."""
    return legend_line([(label, plural_sessions(n)) for label, n in counts.items()], width)


EARLIEST_EPOCH = 946684800  # 2000-01-01: a first stamp before it, or past tomorrow, is garbage for the oldest day
LEDGER_HISTORY = "views read it past transcript cleanup"


def ledger_line(capture: Path) -> str:
    """One short line about the ledger beside `capture`, for the pane and the doctor: how many sessions it holds (the
    session rows; weeks folded into totals are named, not counted: a bucket holds one count per model or subagent
    type a session used, so their sum is not a session count) and the oldest day, and that the views read it
    after Claude Code has deleted the transcripts. An absent or unusable ledger says so instead, in the words of
    `status_note`. Never raises: any fault reads as unavailable. The ledger is untrusted: a row with no usable
    first stamp, or one before 2000 or after tomorrow, adds to the count but not to the oldest day; a session id that
    repeats counts once; lines that could not be read are counted in the line."""
    try:
        read = rl.read_ledger(capture)
        if read.status == "absent":
            return f"{UNAVAILABLE}: no history file yet"
        if read.status != "ok":
            return f"{UNAVAILABLE}: the history file cannot be read"
        ids = {row["session"] for row in read.sessions}
        now = time.time()
        days = [
            datetime.fromtimestamp(first, timezone.utc).strftime("%Y-%m-%d")
            for row in read.sessions
            if (first := _first_epoch(row)) is not None and EARLIEST_EPOCH <= first <= now + 86400
        ]
        days += [str(row["week"]) for row in read.buckets]
        oldest = f", oldest {min(days)}" if days else ""
        folded = "; older weeks kept as totals" if read.buckets else ""
        unread = f"; {read.skipped} line{'s' if read.skipped != 1 else ''} not read" if read.skipped else ""
        return f"ledger: {plural_sessions(len(ids))}{oldest}{folded}{unread}; {LEDGER_HISTORY}"
    except Exception:
        return f"{UNAVAILABLE}: the history file cannot be read"


def main(argv: list[str] | None = None) -> int:
    """`python3 -B ledger_view.py --capture PATH`: prints `ledger_line`. For the pane, which runs it by argv."""
    import argparse  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="ledger_view.py")
    parser.add_argument("--capture", required=True, type=Path)
    args = parser.parse_args(argv)
    sys.stdout.write(ledger_line(args.capture) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
