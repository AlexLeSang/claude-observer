#!/usr/bin/env python3
"""Model and effort comparison for `agent_telemetry.py report --models`.

The operator chooses a model and an effort level per session. This view puts
them side by side: for every model x effort pair, the loop iterations, output
tokens, cost and stop reasons, first over the whole capture and then per
session (the unit of comparison). Outcome is not measured, so it shows what a
setting spends, not whether its answers were better.

Sources, the same as `report --sessions` (it reuses that loader):

- `claude_code.api_request` events: model, `effort`, output tokens and cost,
  for loop requests only (`repl_main_thread`, `sdk`, `agent:*`). Side requests
  (titles, hook prompts, summaries) are left out, so a cheap model that titles
  a session is not compared with the one that ran it; `--sessions` shows their
  share.
- the usage-observer plugin's native `step` records, for prompts with no loop
  event (no cost), and for stop reasons.

Stop reasons exist only on native steps: the OTLP event has none. They are
counted from every native step, including those of prompts that also have
events, so the stop column can cover requests the other columns count from
events. Without the plugin capture it shows `-`.

The rollup ledger (`rollup_ledger.py`) keeps one row per session after the capture is gone, with a
`by_model_effort` map (requests, cost and tokens per `model|effort`, side requests included). The view never adds
those figures to its tables: it prints them as a separate "Ledger floor" block, from the ledger sessions the capture
no longer holds only (through `ledger_view`, none under a project filter), so a session is in one place and never
counted twice. The floor has no output tokens per model and effort and no stop reasons. A ledger without such
sessions, or an absent one, leaves the view unchanged apart from the Notes line that counts them.

Nothing is read from transcripts, and no prompt text, tool text, identity
attribute (`user.*`, `organization.id`, `vcs.*`) or project label is printed.
"""

from __future__ import annotations

import dataclasses
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_session_report as sr
import agent_tool_report as tr
import ledger_view as lv
from agent_iteration_report import as_int, format_table, plural, unreadable_note, with_unreadable
from agent_usage_report import first_key, instant_key
from safe_name import model_label

if TYPE_CHECKING:
    from agent_telemetry import ProjectFilter

NONE = sr.NONE
UNSET = "unset"
MAX_STOPS = 3  # stop reasons listed per row, most common first

Key = tuple[str, str]  # model, effort


# --- aggregation -----------------------------------------------------------------


@dataclasses.dataclass
class Group:
    """Loop requests of one model x effort pair."""

    iterations: int = 0
    output: float = 0.0
    cost: float = 0.0
    uncosted: int = 0
    stops: Counter[str] = dataclasses.field(default_factory=Counter)

    @property
    def costed(self) -> int:
        return self.iterations - self.uncosted

    def add(self, request: sr.Request) -> None:
        self.iterations += 1
        self.output += request.tokens[1]
        if request.cost is None:
            self.uncosted += 1
        else:
            self.cost += request.cost

    def merge(self, other: Group) -> None:
        self.iterations += other.iterations
        self.output += other.output
        self.cost += other.cost
        self.uncosted += other.uncosted
        self.stops.update(other.stops)


@dataclasses.dataclass
class SessionGroups:
    session: str
    first: str = ""
    last: str = ""
    groups: dict[Key, Group] = dataclasses.field(default_factory=dict)

    def group(self, request: sr.Request) -> Group:
        key = (request.model, request.effort or UNSET)
        return self.groups.setdefault(key, Group())


@dataclasses.dataclass
class ModelReport:
    sessions: list[SessionGroups]
    unreadable: int = 0
    sources: dict[str, int] = dataclasses.field(default_factory=dict)  # raw sessions per label (otel, plugin)
    ledger: lv.LedgerSessions | None = None  # the ledger sessions the capture lacks: counted, never added

    @property
    def totals(self) -> dict[Key, Group]:
        out: dict[Key, Group] = {}
        for session in self.sessions:
            for key, group in session.groups.items():
                out.setdefault(key, Group()).merge(group)
        return out

    @property
    def uncosted(self) -> int:
        return sum(g.uncosted for s in self.sessions for g in s.groups.values())

    @property
    def stops(self) -> int:
        return sum(sum(g.stops.values()) for s in self.sessions for g in s.groups.values())


def build_report(capture: sr.Capture, ledger: lv.LedgerSessions | None = None) -> ModelReport:
    prompts = sr.event_prompts(capture)
    sessions: dict[str, SessionGroups] = {}

    def entry(request: sr.Request) -> SessionGroups:
        return sessions.setdefault(request.session, SessionGroups(request.session))

    for request in capture.requests:
        if request.loop:
            _count(entry(request), request)
    for step in capture.steps:
        # A prompt that has loop events is counted from them; its steps only add stop reasons.
        group = entry(step)
        if (step.session, step.prompt) not in prompts:
            _count(group, step)
        elif step.timestamp:
            _stamp(group, step)
        if step.stop:
            group.group(step).stops[step.stop] += 1
    ordered = sorted(sessions.values(), key=lambda s: (instant_key(s.last), s.session), reverse=True)
    eventful = {r.session for r in capture.requests if r.event}
    sources = Counter("otel" if s.session in eventful else "plugin" for s in ordered if _has_data(s))
    return ModelReport(ordered, capture.unreadable, {k: sources[k] for k in ("otel", "plugin") if sources[k]}, ledger)


def _has_data(session: SessionGroups) -> bool:
    return any(g.iterations or g.stops for g in session.groups.values())


def _stamp(session: SessionGroups, request: sr.Request) -> None:
    session.first = min(session.first or request.timestamp, request.timestamp, key=first_key)
    session.last = max(session.last, request.timestamp, key=instant_key)


def _count(session: SessionGroups, request: sr.Request) -> None:
    session.group(request).add(request)
    if request.timestamp:
        _stamp(session, request)


# --- formatting ------------------------------------------------------------------


def _name(model: str) -> str:
    return model.removeprefix(sr.MODEL_PREFIX)


def _cost(group: Group) -> str:
    return f"${group.cost:.2f}" if group.costed else NONE


def _per_iteration(group: Group) -> str:
    return f"${group.cost / group.costed:.3f}" if group.costed else NONE


def _stops(stops: Counter[str]) -> str:
    """`tool_use 12, end_turn 3`, most common first; `-` when there are none."""
    ordered = sorted(stops.items(), key=lambda item: (-item[1], item[0]))
    shown = [f"{name} {count:,}" for name, count in ordered[:MAX_STOPS]]
    if len(ordered) > MAX_STOPS:
        shown.append(f"+{len(ordered) - MAX_STOPS} more")
    return ", ".join(shown) or NONE


def _metrics(group: Group) -> list[str]:
    return [
        f"{group.iterations:,}",
        as_int(group.output),
        as_int(group.output / group.iterations) if group.iterations else NONE,
        _cost(group),
        _per_iteration(group),
        _stops(group.stops),
    ]


def _order(keys: list[Key]) -> list[Key]:
    return sorted(keys, key=lambda k: (_name(k[0]), k[1]))


TOTAL_HEADER = ["model", "effort", "sessions", "iters", "output", "out/iter", "cost", "$/iter", "stops"]
SESSION_HEADER = ["session", "started", "model", "effort", "iters", "output", "out/iter", "cost", "$/iter", "stops"]
LEGEND = [
    "  iters = loop requests (main loop and subagents); out/iter = output tokens per iteration; $/iter = cost per",
    "  costed iteration; stops = stop reasons of native steps (plugin capture only), most common first",
]


def _total_block(report: ModelReport) -> list[str]:
    totals = report.totals
    seen: Counter[Key] = Counter()
    for session in report.sessions:
        seen.update(k for k, g in session.groups.items() if g.iterations or g.stops)
    rows = [
        [_name(model), effort, f"{seen[(model, effort)]:,}", *_metrics(totals[(model, effort)])]
        for model, effort in _order([k for k, g in totals.items() if g.iterations or g.stops])
    ]
    table = format_table(TOTAL_HEADER, rows, left=2, text=(8,))
    return ["By model and effort (every session in the capture, loop requests)", *table, *LEGEND]


def _session_block(report: ModelReport, limit: int | None) -> list[str]:
    shown = report.sessions[: limit or sr.DEFAULT_SESSION_LIMIT]
    rows = []
    for session in shown:
        keys = _order([k for k, g in session.groups.items() if g.iterations or g.stops])
        for model, effort in keys:
            rows.append(
                [
                    tr.session_label(session.session),
                    tr.when_label(session.first),
                    _name(model),
                    effort,
                    *_metrics(session.groups[(model, effort)]),
                ]
            )
    hidden = len(report.sessions) - len(shown)
    older = f"; {plural(hidden, 'older session')} not shown, raise --limit" if hidden else ""
    table = format_table(SESSION_HEADER, rows, left=4, text=(9,))
    return [f"Per session (most recent first{older})", *table]


LEGEND_WIDTH = 100
LEDGER_FIGURES = (
    "ledger rows without model_effort (written before 0.9.0, or from a transcript only) keep no output tokens per model and effort and no stop reasons, and their "
    "per-model figures include side requests (rows with model_effort exclude side requests)"
)
FLOOR_HEADER = ["model", "effort", "sessions", "requests", "tokens", "cost"]
FLOOR_TITLE = "Ledger floor (sessions outside the capture, by model and effort; side requests included)"


def _floor_pairs(rows: tuple[dict[str, Any], ...]) -> dict[tuple[str, str], list[int]]:
    """Sessions, requests, cost_micro and tokens per (model, effort) from the `by_model_effort` of ledger rows. The
    rows are the ones the capture lacks, so nothing is counted twice. A row without the map (written before it)
    adds nothing; a malformed entry is skipped (the reader already drops hostile rows)."""
    out: dict[tuple[str, str], list[int]] = {}
    for row in rows:
        table = row.get("by_model_effort")
        if not isinstance(table, dict):
            continue
        for name, part in table.items():
            if not (isinstance(name, str) and "|" in name and isinstance(part, dict)):
                continue
            model, effort = (model_label(x) for x in name.split("|", 1))  # a ledger key is hostile text
            raw = [part.get(k) for k in ("requests", "cost_micro", "tokens")]
            values = [v for v in raw if isinstance(v, int) and not isinstance(v, bool)]
            if len(values) != len(raw):
                continue
            slot = out.setdefault((model, effort), [0, 0, 0, 0])
            slot[0] += 1
            for i, v in enumerate(values, 1):
                slot[i] += v
    return out


def _floor_block(report: ModelReport) -> list[str]:
    found = report.ledger
    pairs = _floor_pairs(found.rows) if found is not None else {}
    if not pairs:
        return []
    rows = [
        [_name(model), effort, f"{n:,}", f"{requests:,}", as_int(tokens), f"${micro / 1_000_000:.2f}"]
        for (model, effort), (n, requests, micro, tokens) in sorted(
            pairs.items(), key=lambda kv: (_name(kv[0][0]), kv[0][1])
        )
    ]
    return [FLOOR_TITLE, *format_table(FLOOR_HEADER, rows, left=2)]


def _ledger_notes(report: ModelReport) -> list[str]:
    """The Notes lines about the ledger: how many of its sessions are not counted here, and its own status. Built
    from the rows `ledger_sessions` kept (those in the window and not in the capture), so a window never counts a
    session it cut."""
    found = report.ledger
    if found is None:
        return []
    out = []
    status = lv.status_note(found, any_session=bool(report.sessions), adds_rows=False)
    if status:
        out.append(f"  {status}")
    if found.rows:
        count = plural(len(found.rows), "ledger session")
        out.append(f"  figures cover the capture only: {count} not counted ({LEDGER_FIGURES})")
    return out


def format_report(report: ModelReport, limit: int | None = None) -> str:
    unreadable = report.unreadable
    report = dataclasses.replace(report, sessions=[s for s in report.sessions if _has_data(s)])
    if not report.sessions:
        text = with_unreadable("No loop requests found.", unreadable)
        notes = _ledger_notes(report)
        floor = _floor_block(report)
        if not notes and not floor:
            return text
        if unreadable:  # `text` already ends in a Notes block: the ledger notes join it, the floor follows
            return "\n\n".join(["\n".join([text, *notes]), *(["\n".join(floor)] if floor else [])])
        head = [text, *(["\n".join(floor)] if floor else [])]
        return "\n\n".join([*head, *(["\n".join(["Notes", *notes])] if notes else [])])
    blocks = [_total_block(report), _session_block(report, limit)]
    if report.sources:
        blocks[1].append(lv.sessions_legend(report.sources, LEGEND_WIDTH))
    floor = _floor_block(report)
    if floor:
        blocks.append(floor)
    notes = []
    if report.uncosted:
        notes.append(f"  {plural(report.uncosted, 'iteration')} without cost (left out of cost and $/iter)")
    if not report.stops:
        notes.append("  stop reasons need the plugin capture (step records); none found")
    if report.unreadable:
        notes.append(f"  {unreadable_note(report.unreadable)}")
    notes.extend(_ledger_notes(report))
    if notes:
        blocks.append(["Notes", *notes])
    return "\n\n".join("\n".join(block) for block in blocks)


def load_capture(capture: Path, project_filter: ProjectFilter | None = None) -> sr.Capture:
    return sr.load_capture(capture, project_filter)
