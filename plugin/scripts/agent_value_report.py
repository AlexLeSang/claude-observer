#!/usr/bin/env python3
"""Value-side signals next to each session's cost (readers for `report --value`, part A).

Every signal is friction, never quality: the readers count what the capture and the
transcripts already hold (failed tool calls, repeated failing calls, interrupted turns, the permission
mode label, iterations per prompt) and put it beside the session's cost. No score is built and no
rejection count is kept.

Sources and rules:

- Failure figures of a session come from ONE source, in this order: the plugin's native `tool` records,
  then the OTel mirror's `tool_result` events, then the transcripts' tool results. The sources are never
  summed. A transcript knows only `is_error`: its failures have no kind and include denied calls.
- Kinds (exit, timeout, error, unknown) come from `agent_subagent_report.cause_of`; a denied call is
  excluded from numerator and denominator. Repeated failing calls are `agent_iteration_report`'s
  signatures (3 or more failures of one signature in one run), computed over a capture cut to the
  chosen source, so a session is never counted twice.
- Interrupted turns: native `turn` records whose `reason` is exactly `aborted`, no text is matched;
  a session with no native `turn` record has none (`None`, printed `-`).
- Permission mode: the OTel `tool_decision` attribute `permission_mode`, else the transcript key
  `permissionMode`. `bypass` only when every value is `bypassPermissions`, `other` when any value is
  another mode, `unknown` when there is none. Only the label survives: the raw value is never stored.
- Join: signals meet cost by exact session id only; the report counts matched, cost-only and
  signals-only sessions. No time or project proximity is used.

Nothing printed here carries a command, path, prompt, tool input or output or error text; the transcripts
are read only for result flags and the mode key.
"""

from __future__ import annotations

import dataclasses
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_iteration_report as ir
import agent_session_report as sr
import agent_subagent_report as sub
import agent_tool_report as tr
import transcript_iterator as ti
from agent_context_fill import text_of
from agent_usage_report import instant_key, parse_timestamp

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import datetime

    from agent_telemetry import ProjectFilter

NATIVE = "native"
MIRROR = "mirror"
TRANSCRIPT = "transcript"
NO_SOURCE = "-"
SOURCES = (NATIVE, MIRROR, TRANSCRIPT)

KINDS = (sub.EXIT, sub.TIMEOUT, sub.ERROR, sub.UNKNOWN)
UNKNOWN_KIND_LABEL = "all failures, kind unknown"
MIN_RATE_CALLS = 20  # a rate per 100 calls is shown only from this many counted calls (D5, a recommended bar)

ABORTED = "aborted"
BYPASS_VALUE = "bypassPermissions"
BYPASS = "bypass"
OTHER = "other"
UNKNOWN = "unknown"
MODE_LABELS = (BYPASS, OTHER, UNKNOWN)
TRANSCRIPT_MODE_KEY = "permissionMode"

NO_GROUP = "-"
MIXED = "mixed"
BAND_SMALL, BAND_LARGE = 20, 100
BANDS = ("under 20", "20-99", "100 or more")
AXIS_MODEL, AXIS_SUBAGENT, AXIS_SIZE = "model", "subagent type", "size band"
AXES = (AXIS_MODEL, AXIS_SUBAGENT, AXIS_SIZE)

CAVEAT = (
    "Task mix differs between sessions, so these numbers compare friction, not quality: "
    "a model or setting with more failed calls may have been given harder work."
)


# --- what the capture says: interrupts and permission mode ---------------------------------


@dataclasses.dataclass
class ModeSeen:
    """Which kinds of permission-mode value a session carried: only two flags, never the value."""

    bypass: bool = False
    other: bool = False


def note_mode(seen: dict[str, ModeSeen], session: str, value: object) -> None:
    """File one permission-mode value of a session. Only a non-empty string is a value; a number, null
    or empty string carries no mode and is not read as bypass or as another mode."""
    if not isinstance(value, str) or not value:
        return
    flags = seen.setdefault(session, ModeSeen())
    if value == BYPASS_VALUE:
        flags.bypass = True
    else:
        flags.other = True


def mode_label(seen: ModeSeen | None) -> str:
    """`bypass` only when every value is bypass, `other` when any value is another mode, else `unknown`."""
    if seen is None or not (seen.bypass or seen.other):
        return UNKNOWN
    return OTHER if seen.other else BYPASS


@dataclasses.dataclass
class CaptureSignals:
    turns: Counter[str] = dataclasses.field(default_factory=Counter)  # native `turn` records per session
    aborted: Counter[str] = dataclasses.field(default_factory=Counter)  # ... of which reason == aborted
    modes: dict[str, ModeSeen] = dataclasses.field(default_factory=dict)  # from OTel `tool_decision`
    unattributed: int = 0  # records that name no usable session id: counted, never guessed
    unreadable: int = 0  # capture lines that were not JSON objects


def _session_id(value: object) -> str | None:
    """A session id as the other readers write it, None when the record has none (not a string, or empty)."""
    if not isinstance(value, str) or not value:
        return None
    return text_of(value, cut=False)


def load_iteration_capture(capture: Path, project_filter: ProjectFilter | None = None) -> ir.Capture:
    """`ir.load_capture` with the same session-id rule as `_session_id`: a native `tool` record whose session
    is not a non-empty string is read by the iteration reader as the text of its value, so its call is given an
    empty session here and counts as unattributed, never matched to a session by the text of a number."""
    out = ir.load_capture(capture, project_filter)
    raw = [
        r.get("session")
        for r in tr.capture_records(capture, tr.Skipped())
        if r.get("kind") == "tool" and _keeps(project_filter, r.get("session"))
    ]
    out.native_calls = [
        c if _session_id(s) is not None else dataclasses.replace(c, session="")
        for c, s in zip(out.native_calls, raw, strict=True)
    ]
    return out


def _keeps(project_filter: ProjectFilter | None, session: object) -> bool:
    return project_filter is None or project_filter.keep({"session.id": session})


def load_signals(capture: Path, project_filter: ProjectFilter | None = None) -> CaptureSignals:
    """Native `turn` records and OTel `tool_decision` events of the capture that pass `project_filter`."""
    out = CaptureSignals()
    skipped = tr.Skipped()
    for record in tr.capture_records(capture, skipped):
        if record.get("kind") == "turn":
            if not _keeps(project_filter, record.get("session")):
                continue
            session = _session_id(record.get("session"))
            if session is None:
                out.unattributed += 1
                continue
            out.turns[session] += 1
            if record.get("reason") == ABORTED:
                out.aborted[session] += 1
            continue
        for name, attrs in tr.iter_log_events(record.get("payload")):
            if name != tr.TOOL_DECISION or (project_filter is not None and not project_filter.keep(attrs)):
                continue
            session = _session_id(attrs.get("session.id"))
            if session is None:
                out.unattributed += 1
            else:
                note_mode(out.modes, session, attrs.get("permission_mode"))
    out.unreadable = skipped.lines
    return out


# --- what the transcripts say: result flags and the mode key ------------------------------


@dataclasses.dataclass
class TranscriptSignals:
    results: dict[str, dict[str, bool]] = dataclasses.field(default_factory=dict)  # session -> tool_use_id -> is_error
    modes: dict[str, ModeSeen] = dataclasses.field(default_factory=dict)
    unusable: int = 0  # transcript files whose name is not a usable session id: never matched, never guessed
    skipped: tr.Skipped = dataclasses.field(default_factory=tr.Skipped)


def read_transcript_signals(
    dirs: Iterable[Path],
    need_results: Callable[[str], bool],
    need_mode: Callable[[str], bool],
) -> TranscriptSignals:
    """Result flags (`is_error` per tool_use id) and the `permissionMode` key of the transcripts of sessions
    that still need them (the capture already answered the others). A subagent transcript belongs to its
    parent session folder. A file whose session id is not printable text is counted and left out."""
    out = TranscriptSignals()
    for directory in dirs:
        for context in ti.discover_transcripts(directory, skipped=out.skipped):
            session = context.session_id
            if not session or text_of(session, cut=False) != session:
                out.unusable += 1
                continue
            if need_results(session):
                flags = out.results.setdefault(session, {})
                for event in ti.iter_events(context, out.skipped):
                    if isinstance(event, ti.ToolResultEvent):
                        flags[event.tool_use_id] = flags.get(event.tool_use_id, False) or event.is_error
            if need_mode(session):
                for record in ti.read_jsonl(context.transcript_path, context.root):
                    note_mode(out.modes, session, record.get(TRANSCRIPT_MODE_KEY))
    return out


# --- failure figures of one session ----------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Figures:
    """One session's failed-call figures from one source."""

    source: str
    calls: int  # calls with a result, denied ones included (the size of the session)
    denied: int  # native and mirror only: a transcript cannot tell a denied call from a failed one
    counted: int  # the denominator: calls - denied
    failed: int  # failed calls among `counted`
    kinds: dict[str, int] | None  # failed calls per kind; None for a transcript (no kind)


def native_or_mirror_figures(source: str, calls: list[ir.Call]) -> Figures:
    kinds = dict.fromkeys(KINDS, 0)
    denied = 0
    for call in calls:
        if call.success:
            continue
        cause = sub.cause_of(call)
        if cause == sub.DENIED:
            denied += 1
        else:
            kinds[cause] += 1
    return Figures(source, len(calls), denied, len(calls) - denied, sum(kinds.values()), kinds)


def transcript_figures(results: dict[str, bool]) -> Figures:
    """Every `is_error` result is a failure, denied ones included: the rate is `UNKNOWN_KIND_LABEL`."""
    return Figures(TRANSCRIPT, len(results), 0, len(results), sum(results.values()), None)


NO_FIGURES = Figures(NO_SOURCE, 0, 0, 0, 0, None)


@dataclasses.dataclass
class SessionValue:
    """One session of the union: its cost (None without a cost side) and its signals."""

    session: str
    cost_side: bool = False
    signals_side: bool = False
    cost: float | None = None
    figures: Figures = NO_FIGURES
    repeated: int | None = None  # None: no run boundary (a transcript-only session) or no source
    repeat_basis: str = "-"  # `input`, `size`, `mixed` (several repeats on both) or `-` (no repeat)
    interrupts: int | None = None  # None: no native `turn` record
    mode: str = UNKNOWN
    iterations_per_prompt: float | None = None
    calls_per_prompt: float | None = None
    compactions: int | None = None
    model: str = NO_GROUP
    subagents: str = NO_GROUP
    band: str = BANDS[0]
    first: datetime | None = (
        None  # earliest and latest readable stamp of the session's cost requests and chosen-source calls
    )
    last: datetime | None = None

    @property
    def source(self) -> str:
        return self.figures.source

    @property
    def rate_label(self) -> str:
        """`all failures, kind unknown` for a transcript-only session, else empty."""
        return UNKNOWN_KIND_LABEL if self.figures.source == TRANSCRIPT else ""

    def rate(self, kind: str | None = None) -> float | None:
        """Failed calls per 100 counted calls of `kind` (all failures when None), without the size floor.
        None when there is nothing to divide by, or a kind is asked of a source that has none."""
        figures = self.figures
        if figures.counted == 0:
            return None
        if kind is None:
            return 100 * figures.failed / figures.counted
        if figures.kinds is None:
            return None
        return 100 * figures.kinds[kind] / figures.counted

    def shown_rate(self, kind: str | None = None) -> float | None:
        """`rate` with the size floor: `-` (None) below `MIN_RATE_CALLS` counted calls (denied calls excluded,
        the same denominator as the rate and as the group rows)."""
        return self.rate(kind) if self.figures.counted >= MIN_RATE_CALLS else None


def size_band(calls: int) -> str:
    if calls < BAND_SMALL:
        return BANDS[0]
    return BANDS[1] if calls < BAND_LARGE else BANDS[2]


# --- the report --------------------------------------------------------------------------------


@dataclasses.dataclass
class ValueReport:
    sessions: list[SessionValue]
    matched: int = 0
    cost_only: int = 0
    signals_only: int = 0
    sources: dict[str, int] = dataclasses.field(default_factory=dict)  # sessions per failure source (union)
    native_turn_sessions: int = 0
    unattributed: int = 0  # records with no usable session id, left out
    unusable_transcripts: int = 0
    unreadable: int = 0
    unreadable_transcripts: int = 0
    symlinked_transcripts: int = 0

    @property
    def union(self) -> int:
        return len(self.sessions)

    @property
    def cost_total(self) -> float:
        return sum(s.cost or 0.0 for s in self.sessions)


def _ids(calls: Iterable[ir.Call]) -> dict[str, list[ir.Call]]:
    out: dict[str, list[ir.Call]] = defaultdict(list)
    for call in calls:
        if call.session and call.session != "?":
            out[call.session].append(call)
    return out


def _unattributed_calls(*lists: Iterable[ir.Call]) -> int:
    return sum(1 for calls in lists for c in calls if not c.session or c.session == "?")


def _cut_to_source(capture: ir.Capture, native: set[str], mirror: set[str]) -> ir.Capture:
    """The capture with each session's failure figures from one source: a native session drops its mirrored
    results, and a mirror-only session drops its native steps (they would hide its results from `build_report`,
    which prefers native records per prompt) when it has OTel loop requests to build its runs from."""
    mirror_only = mirror - native
    looped = {r.session for r in capture.requests if r.agent_type is not None}
    return dataclasses.replace(
        capture,
        otel_calls=[c for c in capture.otel_calls if c.session not in native],
        steps=[s for s in capture.steps if not (s.session in mirror_only and s.session in looped)],
    )


def _repeat_basis(bases: set[str]) -> str:
    if not bases:
        return "-"
    return next(iter(bases)) if len(bases) == 1 else "mixed"


def _group_runs(report: ir.IterationReport) -> dict[str, list[ir.Run]]:
    out: dict[str, list[ir.Run]] = defaultdict(list)
    for run in report.runs:
        out[run.session].append(run)
    return out


def _subagents_label(runs: list[ir.Run]) -> str:
    if not runs:
        return NO_GROUP
    types = sorted({run.agent_type for run in runs if run.agent_type != ir.MAIN})
    return "main" if not types else "main+" + "+".join(types)


def _model_label(models: Counter[str]) -> str:
    if not models:
        return NO_GROUP
    return next(iter(models)) if len(models) == 1 else MIXED


def build_value_report(
    cost_capture: sr.Capture,
    iteration_capture: ir.Capture,
    signals: CaptureSignals,
    project_dir: Path | None,
) -> ValueReport:
    """Join the value signals to the cost of each session by exact id. `cost_capture` and
    `iteration_capture` are the same capture read by `agent_session_report` and `agent_iteration_report`
    (cut to the same window if the caller cuts one); `project_dir` is where the transcripts are."""
    cost = {s.session: s for s in sr.build_report(cost_capture).sessions}
    native = _ids(iteration_capture.native_calls)
    mirror = _ids(iteration_capture.otel_calls)
    unattributed = signals.unattributed + _unattributed_calls(
        iteration_capture.native_calls, iteration_capture.otel_calls
    )

    transcripts = read_transcript_signals(
        tr.transcript_dirs(project_dir),
        need_results=lambda s: s not in native and s not in mirror,
        need_mode=lambda s: s not in signals.modes,
    )

    cut = _cut_to_source(iteration_capture, set(native), set(mirror))
    iteration = ir.build_report(cut, project_dir)
    runs = _group_runs(iteration)
    repeats: dict[str, list[ir.Repeat]] = defaultdict(list)
    for repeat in iteration.repeats:
        repeats[repeat.run.session].append(repeat)

    ids = (
        set(cost)
        | set(native)
        | set(mirror)
        | {s for s, flags in transcripts.results.items() if flags}
        | set(signals.turns)
        | set(signals.modes)
    )
    ids |= set(transcripts.modes)
    rows = [
        _session_row(s, cost.get(s), native, mirror, transcripts, signals, runs.get(s, []), repeats.get(s, []))
        for s in ids
    ]
    # Sessions with a cost side first, newest first like `--sessions`; the rest by id.
    rows.sort(
        key=lambda r: (r.cost_side, instant_key(cost[r.session].last) if r.session in cost else (0.0, ""), r.session),
        reverse=True,
    )

    report = ValueReport(
        rows,
        unattributed=unattributed,
        unusable_transcripts=transcripts.unusable,
        # the three loads read the same file, so each counts the same torn lines: one count, not their sum
        unreadable=max(signals.unreadable, iteration_capture.unreadable, cost_capture.unreadable),
        unreadable_transcripts=transcripts.skipped.lines + iteration.unreadable_transcripts,
        symlinked_transcripts=transcripts.skipped.links,
    )
    report.matched = sum(r.cost_side and r.signals_side for r in rows)
    report.cost_only = sum(r.cost_side and not r.signals_side for r in rows)
    report.signals_only = sum(r.signals_side and not r.cost_side for r in rows)
    report.sources = dict(Counter(r.source for r in rows))
    report.native_turn_sessions = sum(r.interrupts is not None for r in rows)
    return report


def _chosen_calls(
    source: str, session: str, native: dict[str, list[ir.Call]], mirror: dict[str, list[ir.Call]]
) -> list[ir.Call]:
    """The calls of the source the failure figures came from (a transcript result carries no stamp)."""
    if source == NATIVE:
        return native[session]
    return mirror[session] if source == MIRROR else []


def _span(cost: sr.Session | None, calls: list[ir.Call]) -> tuple[datetime | None, datetime | None]:
    """First and last readable instant (UTC) of the session's cost requests and the calls of its chosen source;
    None, None when nothing readable carries a stamp."""
    stamps = [] if cost is None else [cost.first, cost.last]
    moments = [m for m in (parse_timestamp(s) for s in [*stamps, *(c.timestamp for c in calls)]) if m is not None]
    return (min(moments), max(moments)) if moments else (None, None)


def _figures_of(
    session: str,
    native: dict[str, list[ir.Call]],
    mirror: dict[str, list[ir.Call]],
    transcripts: TranscriptSignals,
) -> Figures:
    """Native, else mirror, else transcript: the first source the session has, never a sum."""
    if session in native:
        return native_or_mirror_figures(NATIVE, native[session])
    if session in mirror:
        return native_or_mirror_figures(MIRROR, mirror[session])
    if transcripts.results.get(session):
        return transcript_figures(transcripts.results[session])
    return NO_FIGURES


def _session_row(
    session: str,
    cost: sr.Session | None,
    native: dict[str, list[ir.Call]],
    mirror: dict[str, list[ir.Call]],
    transcripts: TranscriptSignals,
    signals: CaptureSignals,
    runs: list[ir.Run],
    repeats: list[ir.Repeat],
) -> SessionValue:
    figures = _figures_of(session, native, mirror, transcripts)
    seen = signals.modes.get(session)
    if seen is None or not (seen.bypass or seen.other):
        seen = transcripts.modes.get(session)  # the capture carries no mode: the transcript key
    turns = signals.turns.get(session, 0)
    row = SessionValue(
        session,
        cost_side=cost is not None,
        signals_side=figures.source != NO_SOURCE or turns > 0 or seen is not None,
        cost=None if cost is None else cost.cost,
        figures=figures,
        interrupts=signals.aborted.get(session, 0) if turns else None,
        mode=mode_label(seen),
        compactions=None if cost is None else cost.compactions,
        model=NO_GROUP if cost is None else _model_label(cost.models),
        subagents=_subagents_label(runs),
        band=size_band(figures.calls),
    )
    row.first, row.last = _span(cost, _chosen_calls(figures.source, session, native, mirror))
    if figures.source in (NATIVE, MIRROR):
        row.repeated = len(repeats)
        row.repeat_basis = _repeat_basis({r.basis for r in repeats})
    prompts = sum(1 for run in runs if run.agent_type == ir.MAIN)
    if prompts:
        row.iterations_per_prompt = sum(run.iterations for run in runs) / prompts
        if figures.source != NO_SOURCE:
            row.calls_per_prompt = figures.calls / prompts
    return row


# --- grouping and the lines every run prints --------------------------------------------------


@dataclasses.dataclass
class Group:
    axis: str
    label: str
    sessions: int = 0
    cost_sessions: int = 0
    cost: float = 0.0
    calls: int = 0
    kind_calls: int = 0  # counted calls of the sessions that know their kinds
    failed: dict[str, int] = dataclasses.field(default_factory=lambda: dict.fromkeys(KINDS, 0))
    kind_unknown_sessions: int = 0  # transcript-only sessions: no kind, left out of `failed`
    repeated: int = 0

    def rate(self, kind: str) -> float | None:
        """Failed calls per 100 of the group's kind-known calls, `-` (None) below `MIN_RATE_CALLS`."""
        if self.kind_calls < MIN_RATE_CALLS:
            return None
        return 100 * self.failed[kind] / self.kind_calls


def _axis_label(row: SessionValue, axis: str) -> str:
    if axis == AXIS_MODEL:
        return row.model
    return row.subagents if axis == AXIS_SUBAGENT else row.band


def group_sessions(rows: list[SessionValue], axis: str) -> list[Group]:
    """Sessions pooled by one axis: model (`mixed` for several), subagent type (`main` or `main+<types>`),
    or size band. A session with several models is compared only with `mixed`."""
    if axis not in AXES:
        raise ValueError(f"unknown axis {axis!r}")
    groups: dict[str, Group] = {}
    for row in rows:
        group = groups.setdefault(label := _axis_label(row, axis), Group(axis, label))
        group.sessions += 1
        if row.cost is not None:
            group.cost_sessions += 1
            group.cost += row.cost
        figures = row.figures
        group.calls += figures.calls
        if figures.kinds is not None:
            group.kind_calls += figures.counted
            for kind, count in figures.kinds.items():
                group.failed[kind] += count
        elif figures.source == TRANSCRIPT:
            group.kind_unknown_sessions += 1
        group.repeated += row.repeated or 0
    order = {b: i for i, b in enumerate(BANDS)} if axis == AXIS_SIZE else {}
    return sorted(groups.values(), key=lambda g: (order.get(g.label, 0), g.label))


def scope_line(report: ValueReport) -> str:
    """Matched, cost-only and signals-only session counts and where the failure figures came from."""
    source_part = ", ".join(f"{label} {report.sources.get(label, 0)}" for label in (*SOURCES, NO_SOURCE))
    return (
        f"scope: {report.matched} matched, {report.cost_only} cost-only, {report.signals_only} signals-only "
        f"({report.union} sessions, joined by exact session id); failure figures from {source_part} "
        f"(- = none); interrupts from native turn records for {report.native_turn_sessions} of {report.union}"
    )


def preamble(report: ValueReport) -> list[str]:
    """The caveat and the scope line: printed on every run, an empty report included."""
    return [CAVEAT, scope_line(report)]
