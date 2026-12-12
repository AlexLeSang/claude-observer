#!/usr/bin/env python3
"""The `report --value` view: the table, the `--json` document and the before/after split (parts A and B).

Built on `agent_value_report` (the readers and the join). Only closed labels and counts are printed: a
session id, a model or subagent name (cleaned), a permission-mode label, a source name and numbers. No command
text, path, prompt, tool input or output, or error text is ever read into a value this module prints.

Part B (design D6): `--change-date D` (`YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SSZ`, UTC, nothing else) puts each session
on one side by its whole span: before when every stamp is earlier than D, after when its first stamp is at or later,
and a session with a stamp on each side (first earlier than D, last at or later) is excluded and counted. A session
with no readable stamp is excluded and counted separately. A session's stamps are those of its cost requests and
of the calls of the source its failure figures came from. Each side prints its session count and, per signal, the
median and the spread (p25-p75 by linear interpolation between order statistics, and min-max); a side or signal with
fewer than `MIN_SIDE` values prints `too few`. The split is correlational: a median that moves inside the spread
is not a finding.
"""

from __future__ import annotations

import dataclasses
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_subagent_report as sub
import agent_value_report as vr
from agent_iteration_report import format_table, plural, unreadable_notes
from safe_name import clean_name_or

if TYPE_CHECKING:
    from collections.abc import Callable

MIN_SIDE = 5  # sessions (and values of one signal) a side needs before it prints a median (D6, a recommended bar)
TOO_FEW = "too few"
SESSION_LIMIT = 20
ID_WIDTH = 12
RATE_MARK = "*"

_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_STAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z", re.ASCII)


# --- part B: date, split, spread ----------------------------------------------------------------


def parse_change_date(text: str) -> datetime:
    """`YYYY-MM-DD` (00:00 UTC) or `YYYY-MM-DDTHH:MM:SSZ`, ASCII digits only. ValueError for anything else: no
    offset, no fraction, no space, no other separator, no impossible date."""
    for pattern in (_DATE, _STAMP):
        found = pattern.fullmatch(text)
        if found:
            try:
                year, month, day, hour, minute, second = (int(part) for part in (*found.groups(), 0, 0, 0)[:6])
                return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
            except ValueError as error:
                raise ValueError(f"not a date: {text!r}") from error
    raise ValueError(f"not YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ: {text!r}")


BEFORE, AFTER, SPANNING, UNDATED = "before", "after", "spanning", "undated"


def side_of(row: vr.SessionValue, date: datetime) -> str:
    """Where one session falls: the spanning test first (a stamp on each side), then its first stamp."""
    if row.first is None or row.last is None:
        return UNDATED
    if row.first < date <= row.last:
        return SPANNING
    return BEFORE if row.first < date else AFTER


def percentile(ordered: list[float], q: float) -> float:
    """The `q` quantile (0 to 1) of an ascending list by linear interpolation between order statistics."""
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


@dataclasses.dataclass(frozen=True)
class Spread:
    n: int
    median: float | None = None
    p25: float | None = None
    p75: float | None = None
    low: float | None = None
    high: float | None = None

    @property
    def too_few(self) -> bool:
        return self.n < MIN_SIDE


def spread(values: list[float]) -> Spread:
    """Count, median, quartiles and range; the figures are None below `MIN_SIDE` values (printed `too few`)."""
    if len(values) < MIN_SIDE:
        return Spread(len(values))
    ordered = sorted(values)
    return Spread(
        len(ordered),
        percentile(ordered, 0.5),
        percentile(ordered, 0.25),
        percentile(ordered, 0.75),
        ordered[0],
        ordered[-1],
    )


def _kind_rate(kind: str) -> Callable[[vr.SessionValue], float | None]:
    return lambda r: r.shown_rate(kind)


# (JSON key, label, value of one session or None, decimals): every figure a side compares, cost included.
SIGNALS: list[tuple[str, str, Callable[[vr.SessionValue], float | None], int]] = [
    ("cost", "cost (USD)", lambda r: r.cost, 2),
    ("failed_per_100", "failed calls per 100", lambda r: r.shown_rate(), 1),
    ("exit_per_100", "exit failures per 100", _kind_rate("exit"), 1),
    ("timeout_per_100", "timeouts per 100", _kind_rate("timeout"), 1),
    ("error_per_100", "tool errors per 100", _kind_rate("error"), 1),
    ("repeated", "repeated failing calls", lambda r: r.repeated, 1),
    ("interrupts", "interrupted turns", lambda r: r.interrupts, 1),
    ("iterations_per_prompt", "iterations per prompt", lambda r: r.iterations_per_prompt, 1),
    ("calls_per_prompt", "calls per prompt", lambda r: r.calls_per_prompt, 1),
    ("compactions", "compactions", lambda r: r.compactions, 1),
]


@dataclasses.dataclass
class Side:
    name: str
    sessions: int
    spreads: dict[str, Spread]


@dataclasses.dataclass
class Split:
    date: datetime
    before: Side
    after: Side
    spanning: int
    undated: int


def build_side(name: str, rows: list[vr.SessionValue]) -> Side:
    spreads = {}
    for key, _, value, _ in SIGNALS:
        values = [v for v in (value(r) for r in rows) if v is not None]
        # A side below the bar prints no median for any signal, whatever one signal holds.
        spreads[key] = spread(values) if len(rows) >= MIN_SIDE else Spread(len(values))
    return Side(name, len(rows), spreads)


def split_sessions(rows: list[vr.SessionValue], date: datetime) -> Split:
    placed: dict[str, list[vr.SessionValue]] = {BEFORE: [], AFTER: [], SPANNING: [], UNDATED: []}
    for row in rows:
        placed[side_of(row, date)].append(row)
    return Split(
        date,
        build_side(BEFORE, placed[BEFORE]),
        build_side(AFTER, placed[AFTER]),
        len(placed[SPANNING]),
        len(placed[UNDATED]),
    )


# --- text ----------------------------------------------------------------------------------


def _num(value: float | None, decimals: int = 1) -> str:
    return "-" if value is None else f"{value:.{decimals}f}"


def _count(value: int | None) -> str:
    return "-" if value is None else str(value)


def _name(value: str) -> str:
    return clean_name_or(value)


HEADER = [
    "session",
    "cost",
    "src",
    "calls",
    "failed",
    "per 100",
    "exit",
    "timeout",
    "error",
    "repeated",
    "interrupts",
    "iter/prompt",
    "calls/prompt",
    "compact",
    "mode",
    "model",
    "subagents",
    "size",
]


def _row(r: vr.SessionValue) -> list[str]:
    rate = _num(r.shown_rate())
    mark = RATE_MARK if r.rate_label and rate != "-" else ""
    return [
        _name(r.session)[:ID_WIDTH],
        "-" if r.cost is None else f"${r.cost:.2f}",
        r.source,
        str(r.figures.calls) if r.signals_side else "-",
        str(r.figures.failed) if r.figures.source != vr.NO_SOURCE else "-",
        rate + mark,
        *(_num(r.shown_rate(kind)) for kind in (sub.EXIT, sub.TIMEOUT, sub.ERROR)),
        _count(r.repeated),
        _count(r.interrupts),
        _num(r.iterations_per_prompt),
        _num(r.calls_per_prompt),
        _count(r.compactions),
        r.mode,
        _name(r.model),
        _name(r.subagents),
        r.band,
    ]


GROUP_HEADER = [
    "group",
    "sessions",
    "cost",
    "calls",
    "exit/100",
    "timeout/100",
    "error/100",
    "repeated",
    "kind unknown",
]


def _group_row(g: vr.Group) -> list[str]:
    return [
        _name(g.label),
        str(g.sessions),
        f"${g.cost:.2f}" if g.cost_sessions else "-",
        str(g.calls),
        *(_num(g.rate(kind)) for kind in (sub.EXIT, sub.TIMEOUT, sub.ERROR)),
        str(g.repeated),
        str(g.kind_unknown_sessions),
    ]


def _cell(spread_: Spread, decimals: int) -> str:
    if spread_.too_few:
        return f"{TOO_FEW} (n {spread_.n})"
    return (
        f"{_num(spread_.median, decimals)} (p25-p75 {_num(spread_.p25, decimals)}-{_num(spread_.p75, decimals)}, "
        f"min-max {_num(spread_.low, decimals)}-{_num(spread_.high, decimals)}, n {spread_.n})"
    )


def format_split(split: Split) -> list[str]:
    rows = [
        [label, _cell(split.before.spreads[key], d), _cell(split.after.spreads[key], d)] for key, label, _, d in SIGNALS
    ]
    table = format_table(
        ["signal", f"before (n {split.before.sessions})", f"after (n {split.after.sessions})"],
        rows,
        left=1,
        text=(1, 2),
    )
    stamp = split.date.strftime("%Y-%m-%dT%H:%M:%SZ")
    return [
        f"Before and after {stamp} (UTC): {plural(split.before.sessions, 'session')} before, "
        f"{plural(split.after.sessions, 'session')} at or after; {split.spanning} spanning, excluded"
        + (f"; {split.undated} with no readable timestamp, excluded" if split.undated else ""),
        (
            "Correlational: a median that moves inside the spread is not a finding; a side or figure with fewer than "
            f"{MIN_SIDE} sessions prints `{TOO_FEW}`."
        ),
        *table,
    ]


def _notes(report: vr.ValueReport) -> list[str]:
    notes = unreadable_notes(report.unreadable, report.unreadable_transcripts, report.symlinked_transcripts)
    if report.unattributed:
        notes.append(f"  {plural(report.unattributed, 'record')} with no usable session id left out (never matched)")
    if report.unusable_transcripts:
        notes.append(f"  {plural(report.unusable_transcripts, 'transcript')} with an unusable session name left out")
    return ["Notes", *notes] if notes else []


def format_report(report: vr.ValueReport, limit: int | None = None, split: Split | None = None) -> str:
    """The text view. The caveat and the scope line print first, an empty report included."""
    lines = ["Value signals per session (friction, not quality; no combined score)", *vr.preamble(report)]
    shown = report.sessions[: limit or SESSION_LIMIT]
    if report.sessions:
        older = len(report.sessions) - len(shown)
        note = f"; {plural(older, 'older session')} not shown, raise --limit" if older else ""
        table = format_table(HEADER, [_row(r) for r in shown], left=1, text=(2, 14, 15, 16, 17))
        lines += ["", f"One row per session, newest first{note}", *table]
        lines.append(
            f"  {RATE_MARK} {vr.UNKNOWN_KIND_LABEL}: a transcript knows only is_error, so denied calls are included "
            f"and its kind columns are -; per-100 figures print - below {vr.MIN_RATE_CALLS} counted calls"
        )
        for axis in vr.AXES:
            lines += [
                "",
                f"By {axis}",
                *format_table(GROUP_HEADER, [_group_row(g) for g in vr.group_sessions(report.sessions, axis)], left=1),
            ]
    else:
        lines += ["", "No sessions found."]
    if split is not None:
        lines += ["", *format_split(split)]
    notes = _notes(report)
    return "\n".join([*lines, *(["", *notes] if notes else [])])


# --- JSON -------------------------------------------------------------------------------------


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def _row_json(r: vr.SessionValue) -> dict[str, Any]:
    figures = r.figures
    return {
        "session": _name(r.session),
        "cost": _round(r.cost),
        "cost_side": r.cost_side,
        "signals_side": r.signals_side,
        "source": r.source,
        "calls": figures.calls,
        "denied": figures.denied,
        "failed": figures.failed,
        "failed_per_100": _round(r.shown_rate()),
        "failed_per_100_label": r.rate_label or None,
        "kinds": None if figures.kinds is None else dict(figures.kinds),
        "kinds_per_100": {k: _round(r.shown_rate(k)) for k in vr.KINDS},
        "repeated": r.repeated,
        "repeat_basis": r.repeat_basis,
        "interrupts": r.interrupts,
        "mode": r.mode,
        "iterations_per_prompt": _round(r.iterations_per_prompt),
        "calls_per_prompt": _round(r.calls_per_prompt),
        "compactions": r.compactions,
        "model": _name(r.model),
        "subagents": _name(r.subagents),
        "size_band": r.band,
        "first": None if r.first is None else r.first.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last": None if r.last is None else r.last.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _group_json(g: vr.Group) -> dict[str, Any]:
    return {
        "label": _name(g.label),
        "sessions": g.sessions,
        "cost_sessions": g.cost_sessions,
        "cost": _round(g.cost),
        "calls": g.calls,
        "kind_calls": g.kind_calls,
        "failed": dict(g.failed),
        "per_100": {k: _round(g.rate(k)) for k in vr.KINDS},
        "kind_unknown_sessions": g.kind_unknown_sessions,
        "repeated": g.repeated,
    }


def _spread_json(s: Spread) -> dict[str, Any]:
    return {
        "n": s.n,
        "too_few": s.too_few,
        "median": _round(s.median),
        "p25": _round(s.p25),
        "p75": _round(s.p75),
        "min": _round(s.low),
        "max": _round(s.high),
    }


def _side_json(side: Side) -> dict[str, Any]:
    return {
        "sessions": side.sessions,
        "too_few": side.sessions < MIN_SIDE,
        "signals": {k: _spread_json(v) for k, v in side.spreads.items()},
    }


def report_json(report: vr.ValueReport, limit: int | None = None, split: Split | None = None) -> dict[str, Any]:
    """The view as one JSON-ready document: the text's figures with named fields, `null` where the text prints `-`."""
    shown = report.sessions[: limit or SESSION_LIMIT]
    return {
        "view": "value",
        "caveat": vr.CAVEAT,
        "scope": {
            "matched": report.matched,
            "cost_only": report.cost_only,
            "signals_only": report.signals_only,
            "sessions": report.union,
            "failure_sources": {label: report.sources.get(label, 0) for label in (*vr.SOURCES, vr.NO_SOURCE)},
            "native_turn_sessions": report.native_turn_sessions,
            "min_calls_for_a_rate": vr.MIN_RATE_CALLS,
            "line": vr.scope_line(report),
        },
        "sessions": {
            "total": report.union,
            "not_shown": report.union - len(shown),
            "rows": [_row_json(r) for r in shown],
        },
        "groups": {axis: [_group_json(g) for g in vr.group_sessions(report.sessions, axis)] for axis in vr.AXES},
        "change_date": None
        if split is None
        else {
            "date": split.date.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "min_per_side": MIN_SIDE,
            "before": _side_json(split.before),
            "after": _side_json(split.after),
            "spanning": split.spanning,
            "undated": split.undated,
        },
        "unattributed_records": report.unattributed,
        "unusable_transcripts": report.unusable_transcripts,
        "unreadable_lines": report.unreadable,
        "unreadable_transcript_lines": report.unreadable_transcripts,
        "symlinked_transcripts": report.symlinked_transcripts,
    }
