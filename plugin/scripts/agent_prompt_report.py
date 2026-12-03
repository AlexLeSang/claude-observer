#!/usr/bin/env python3
"""Costliest prompts, with the cost of the subagents each prompt dispatched rolled up.

    scripts/agent_telemetry.py report --prompts [--json] [--limit N] [--since T] [--until T]

A subagent's `api_request` carries the `prompt.id` current when it ran, which for a background subagent is
a later prompt than the one that dispatched it. This view charges each request to its *owner* prompt:

- a request without `agent_id` belongs to its own `prompt.id` (main-loop cost);
- a request with `agent_id` belongs to the prompt of the root `agent_spawn` (made from the main loop) reached
  by following `spawned == agent_id`, then each spawn's `agent` (the parent), upward.

Everything that cannot be tied that way (no `agent_id`, no spawn record for the agent, a chain that breaks above
a known spawn or loops, a spawn with no prompt, a request with no prompt.id) is put in the session's *untied*
row and in no prompt: it is never guessed onto a prompt. Coverage, tied subagent cost over all subagent-like
cost, is printed for the whole capture and for sessions on Claude Code 2.1.310 and later (the first version
that puts `agent_id` on a request) side by side, never the overall figure alone.

Two checks are printed: the partition (owner totals plus untied equal the deduplicated request sum, within float rounding) and
the measure agreement (that sum against the session's last `measure.cost_usd`, counted within $0.01, never an
assertion), also with the requests stamped after the last measure taken off (the measure is written before the
last requests arrive), a reset series read at its peak, and cost before capture named. A prompt is named by the first 8 characters of its session id, its start time and the first 8
characters of its prompt id (`--json`: the full ids). The view prints no prompt text, subagent description or
type name, tool text, error text or path.

Standard library only, plus the sibling report modules.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import pairwise
from typing import TYPE_CHECKING, Any

import agent_tool_report as tr
from agent_context_fill import text_of
from agent_iteration_report import unreadable_note, with_unreadable
from agent_usage_report import parse_timestamp
from safe_name import clean_name

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from agent_telemetry import ProjectFilter

DEFAULT_LIMIT = 10
MEASURE_TOLERANCE_USD = 0.01
CARRIED_COST_USD = 0.05  # a first measure this far above the requests before it: cost the capture never saw
PARTITION_TOLERANCE_USD = 1e-9  # absolute floor of the partition check; the check is also relative to the sum
PARTITION_TOLERANCE_REL = 1e-9  # float error grows with the sum: 300 requests of $1e6 each differ by about 1e-8
NOTIFY_GAP_MS = 2000.0  # a prompt starting this soon after a background subagent finished is likely its notification
MAX_CHAIN = 32
AGENT_ID_FROM = (2, 1, 310)  # the first Claude Code version that puts agent_id on api_request
AGENT_ID_FROM_TEXT = "2.1.310"
VERSION_RE = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}")
AGENT_SOURCE_PREFIX = "agent:"
UNKNOWN = "unknown"
FLAGGED_SHOWN = 10
MEASURE_NOT_CHECKED = "not checked: no measure kept"

# Why a request is in a session's untied row.
NO_ID = "no_id"  # subagent-like, but no agent_id on the request
NO_SPAWN = "no_spawn"  # agent_id with no agent_spawn in its session
PARTIAL = "partial"  # the spawn chain breaks above a known spawn, or loops
NO_PROMPT = "no_prompt"  # the root spawn has no prompt
NO_PROMPT_ID = "no_prompt_id"  # a main-loop request without a prompt.id
CAUSES = (NO_ID, NO_SPAWN, PARTIAL, NO_PROMPT, NO_PROMPT_ID)
CAUSE_TEXT = {
    NO_SPAWN: "no agent_spawn for the agent",
    PARTIAL: "spawn chain breaks or loops",
    NO_PROMPT: "root spawn has no prompt",
    NO_PROMPT_ID: "main-loop request without a prompt.id",
}


@dataclass
class Request:
    prompt: str | None
    agent: str | None
    cost: float
    like: bool  # agent_id, agent.name or an `agent:` query source
    stamp: datetime | None


@dataclass
class Spawn:
    parent: str | None
    prompt: str | None
    background: bool


@dataclass
class Session:
    version: str = UNKNOWN
    requests: list[Request] = field(default_factory=list)
    spawns: dict[str, Spawn] = field(default_factory=dict)
    root_spawns: list[tuple[str | None, bool]] = field(default_factory=list)  # (prompt, background) per dispatch
    measures: list[tuple[datetime | None, float]] = field(default_factory=list)
    starts: dict[str, datetime] = field(default_factory=dict)  # prompt id -> its user_prompt time
    origins: dict[str, str] = field(default_factory=dict)  # prompt id -> recorded origin kind
    done: list[tuple[datetime, str | None]] = field(default_factory=list)  # subagent_completed (time, agent_id)


@dataclass
class Capture:
    sessions: dict[str, Session] = field(default_factory=lambda: defaultdict(Session))
    unparsed: int = 0
    mirrored: int = 0  # api_request repeats (same request id) dropped
    uncosted: int = 0  # api_request with no usable cost, left out


@dataclass
class PromptRow:
    session: str
    prompt: str
    start: datetime | None
    main: float = 0.0
    sub: float = 0.0
    dispatched: int = 0
    background: int = 0
    label: str = ""

    @property
    def owner(self) -> float:
        return self.main + self.sub


@dataclass
class SessionRow:
    session: str
    version: str
    total: float = 0.0
    owner: float = 0.0
    untied: float = 0.0
    untied_n: int = 0
    untied_by: Counter[str] = field(default_factory=Counter)
    like: float = 0.0
    like_n: int = 0
    tied: float = 0.0
    tied_n: int = 0
    last_measure: float | None = None
    tail_usd: float = 0.0  # costed requests stamped after the last measure
    tail_n: int = 0
    measure_reset: bool = False  # the measure series fell by more than the tolerance
    carried_usd: float | None = None  # first measure minus the requests before it, when above CARRIED_COST_USD

    @property
    def coverage(self) -> float | None:
        return _ratio(self.tied, self.like)


@dataclass
class Result:
    prompts: list[PromptRow]
    sessions: list[SessionRow]
    depths: Counter[int]
    versions: dict[str, tuple[int, int, int]]  # version -> (sessions, subagent-like requests, with agent_id)
    differs_n: int  # requests whose prompt.id is not their owner's
    differs_usd: float
    partition_off: list[str]
    windowed: bool


def _ratio(part: float, whole: float) -> float | None:
    return None if whole <= 0 else part / whole


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{100.0 * value:.1f}%"


def _usd(value: float) -> str:
    return f"${value:.2f}"


def _s(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _stamp(*values: object) -> datetime | None:
    for value in values:
        if isinstance(value, str):
            parsed = parse_timestamp(value)
            if parsed is not None:
                return parsed
    return None


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split(".")) if VERSION_RE.fullmatch(version) else ()


def has_agent_id(version: str) -> bool:
    """Whether a session on `version` is expected to carry `agent_id` (unknown versions are not)."""
    key = version_key(version)
    return bool(key) and key >= AGENT_ID_FROM


def short(value: str) -> str:
    return (clean_name(value) or "?")[:8]


def full(value: str) -> str:
    """An id for the JSON view: uncut (bounded by a digest only past 4 name caps), so two ids that share their
    first 64 characters stay two rows."""
    return text_of(value, cut=False)


def read(source: Path, project_filter: ProjectFilter | None = None) -> Capture:
    """The capture's sessions: costed requests (deduplicated), agent spawns, prompt times and origins, measures."""
    out = Capture()
    skipped = tr.Skipped()
    seen: set[tuple[str, str]] = set()
    held: list[tuple[bool, str, dict[str, Any]]] = []  # filtered native records in file order, see `_native`
    for record in tr.capture_records(source, skipped):
        if "payload" in record:
            for name, attrs in tr.iter_log_events(record.get("payload")):
                _event(out, seen, name, attrs, record, project_filter)
        else:
            _native(out, record, project_filter, held)
    placed = {session for kept, session, _ in held if kept} | set(out.sessions)
    for _, session, record in held:  # file order, so a tie between measures goes to the one written last
        if session in placed:  # a labelled record put its session in `placed`
            _NATIVE_HANDLERS[record["kind"]](out.sessions[session], record)
    out.unparsed = skipped.lines
    return out


def _event(
    out: Capture,
    seen: set[tuple[str, str]],
    name: str | None,
    attrs: dict[str, Any],
    record: dict[str, Any],
    project_filter: ProjectFilter | None,
) -> None:
    session = _s(attrs.get("session.id"))
    if session is None or name not in ("api_request", "user_prompt", "subagent_completed"):
        return
    if project_filter is not None and not project_filter.keep(attrs):
        return
    state = out.sessions[session]
    stamp = _stamp(attrs.get("event.timestamp"), record.get("ts"))
    if name == "user_prompt":
        prompt = _s(attrs.get("prompt.id"))
        if prompt is not None and stamp is not None:
            state.starts.setdefault(prompt, stamp)
    elif name == "subagent_completed":
        if stamp is not None:
            state.done.append((stamp, _s(attrs.get("agent_id"))))
    else:
        cost = tr.as_cost(attrs.get("cost_usd"))
        if cost is None:
            out.uncosted += 1
            return
        key = _s(attrs.get("request_id")) or _s(attrs.get("client_request_id"))
        if key is not None:
            if (session, key) in seen:
                out.mirrored += 1
                return
            seen.add((session, key))
        source = attrs.get("query_source")
        agent = _s(attrs.get("agent_id"))
        like = (
            agent is not None
            or _s(attrs.get("agent.name")) is not None
            or (isinstance(source, str) and source.startswith(AGENT_SOURCE_PREFIX))
        )
        state.requests.append(Request(_s(attrs.get("prompt.id")), agent, cost, like, stamp))


_NATIVE_KINDS = ("session_start", "agent_spawn", "measure", "prompt_submit")


def _native(
    out: Capture,
    record: dict[str, Any],
    project_filter: ProjectFilter | None,
    held: list[tuple[bool, str, dict[str, Any]]],
) -> None:
    """Take a native record, or hold it until the request records have chosen the sessions the filter keeps.

    Native records carry no `project` label, and the transcript directory knows nothing of a worktree or sandbox
    run, so asking the filter about the session alone dropped every measure of such a session. A record with a
    label is decided by it; one without is kept when its session kept a request or a
    labelled record; `read` applies both after the pass, in file order.
    """
    session = _s(record.get("session"))
    kind = record.get("kind")
    if session is None or kind not in _NATIVE_KINDS:
        return
    if project_filter is None:
        _NATIVE_HANDLERS[kind](out.sessions[session], record)
    elif record.get("project") is not None:
        if project_filter.keep({"session.id": session, "project": record["project"]}):
            held.append((True, session, record))
    else:
        held.append((False, session, record))


def _native_session_start(state: Session, record: dict[str, Any]) -> None:
    version = record.get("version")
    if isinstance(version, str) and VERSION_RE.fullmatch(version):
        state.version = version


def _native_agent_spawn(state: Session, record: dict[str, Any]) -> None:
    parent, prompt, background = _s(record.get("agent")), _s(record.get("prompt")), record.get("background") is True
    if parent is None and record.get("denied") is not True:
        state.root_spawns.append((prompt, background))
    spawned = _s(record.get("spawned"))
    if spawned is not None:
        state.spawns.setdefault(spawned, Spawn(parent, prompt, background))


def _native_measure(state: Session, record: dict[str, Any]) -> None:
    cost = tr.as_cost(record.get("cost_usd"))
    if cost is not None:
        state.measures.append((_stamp(record.get("ts")), cost))


def _native_prompt_submit(state: Session, record: dict[str, Any]) -> None:
    prompt, origin = _s(record.get("prompt")), _s(record.get("origin"))
    if prompt is not None and origin is not None:
        state.origins.setdefault(prompt, origin)


_NATIVE_HANDLERS: dict[str, Callable[[Session, dict[str, Any]], None]] = {
    "session_start": _native_session_start,
    "agent_spawn": _native_agent_spawn,
    "measure": _native_measure,
    "prompt_submit": _native_prompt_submit,
}


def owner_of(spawns: dict[str, Spawn], agent: str) -> tuple[str, str | None, int]:
    """(status, owner prompt, chain depth) of a request made by `agent`. `tied`: the root spawn names the
    prompt; `partial`: the chain breaks above a known spawn or loops (the last prompt seen is a nested spawn's,
    so it is no owner); `none`: no spawn for the agent; `no_prompt`: the root spawn has no prompt."""
    current = agent
    seen: set[str] = set()
    last: Spawn | None = None
    for depth in range(1, MAX_CHAIN + 1):
        spawn = spawns.get(current)
        if spawn is None or current in seen:
            return ("partial", None, depth - 1) if last is not None else ("none", None, 0)
        seen.add(current)
        last = spawn
        if spawn.parent is None:
            return ("tied", spawn.prompt, depth) if spawn.prompt is not None else ("no_prompt", None, depth)
        current = spawn.parent
    return "partial", None, MAX_CHAIN


def _within(stamp: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if stamp is None:  # cannot be compared: kept, as the other views do
        return True
    return (since is None or stamp >= since) and (until is None or stamp <= until)


def _label(state: Session, prompt: str, start: datetime | None) -> str:
    origin = state.origins.get(prompt)
    if origin is not None:  # recorded: the 2 s rule is only the fallback for captures written before the record
        return "notification" if origin == "task-notification" else ""
    if start is not None:
        for done, agent in state.done:
            spawn = state.spawns.get(agent) if agent is not None else None
            if spawn is None or not spawn.background:  # only a background subagent's completion queues a notification
                continue
            if 0 <= (start - done).total_seconds() * 1000.0 <= NOTIFY_GAP_MS:
                return "likely notification"
    return ""


@dataclass
class _Totals:
    """What `build` sums across sessions."""

    depths: Counter[int] = field(default_factory=Counter)
    versions: dict[str, list[int]] = field(default_factory=lambda: defaultdict(lambda: [0, 0, 0]))
    differs_n: int = 0
    differs_usd: float = 0.0
    partition_off: list[str] = field(default_factory=list)


class _SessionBuild:
    """The rows of one session, charged request by request."""

    def __init__(self, sid: str, state: Session, totals: _Totals) -> None:
        self.sid = sid
        self.state = state
        self.totals = totals
        self.row = SessionRow(sid, state.version)
        self.by_prompt: dict[str, PromptRow] = {}
        self.first_seen: dict[str, datetime] = {}

    def prompt_row(self, prompt: str) -> PromptRow:
        if prompt not in self.by_prompt:
            self.by_prompt[prompt] = PromptRow(self.sid, prompt, self.state.starts.get(prompt))
        return self.by_prompt[prompt]

    def charge(self, request: Request) -> None:
        row = self.row
        row.total += request.cost
        if request.stamp is not None and request.prompt is not None:
            self.first_seen[request.prompt] = min(request.stamp, self.first_seen.get(request.prompt, request.stamp))
        if request.like:
            row.like += request.cost
            row.like_n += 1
        version_row = self.totals.versions[self.state.version]
        if request.like:
            version_row[1] += 1
        if request.agent is not None:
            version_row[2] += 1
        cause = self._own(request)
        if cause is not None:
            row.untied_by[cause] += 1
            row.untied += request.cost
            row.untied_n += 1

    def _own(self, request: Request) -> str | None:
        """Charge `request` to its owner prompt and return None, or return why it is untied."""
        if request.agent is None:
            if request.like:
                return NO_ID
            if request.prompt is None:
                return NO_PROMPT_ID
            self.prompt_row(request.prompt).main += request.cost
            self.row.owner += request.cost
            return None
        status, owner, depth = owner_of(self.state.spawns, request.agent)
        self.totals.depths[depth] += 1
        if status == "tied" and owner is not None:
            self.prompt_row(owner).sub += request.cost
            self.row.owner += request.cost
            self.row.tied += request.cost
            self.row.tied_n += 1
            if owner != request.prompt:
                self.totals.differs_n += 1
                self.totals.differs_usd += request.cost
            return None
        return {"none": NO_SPAWN, "partial": PARTIAL}.get(status, NO_PROMPT)

    def _measure_context(self, requests: list[Request]) -> None:
        """The requests after the last measure (the tail), and the cost before the first one that the capture missed."""
        row = self.row
        dated = [(stamp, cost) for stamp, cost in self.state.measures if stamp is not None]
        if not dated:
            return
        last_stamp = max(stamp for stamp, _ in dated)
        tail = [r for r in requests if r.stamp is not None and r.stamp > last_stamp]
        row.tail_n = len(tail)
        row.tail_usd = sum((r.cost for r in tail), 0.0)
        first_stamp, first_cost = min(dated, key=lambda m: m[0])
        before = sum(r.cost for r in requests if r.stamp is not None and r.stamp <= first_stamp)
        carried = round(first_cost - before, 9)  # float noise must not tip the limit
        if carried > CARRIED_COST_USD:
            row.carried_usd = carried

    def finish(self, requests: list[Request], *, windowed: bool) -> None:
        state, row = self.state, self.row
        for prompt, spawned_bg in ((p, bg) for p, bg in state.root_spawns if p is not None):
            if prompt in self.by_prompt:
                self.by_prompt[prompt].dispatched += 1
                self.by_prompt[prompt].background += spawned_bg
        for prompt, item in self.by_prompt.items():
            item.start = item.start or self.first_seen.get(prompt)
            item.label = _label(state, prompt, item.start)
        if not windowed and state.measures:
            row.last_measure, row.measure_reset = _last_measure(state.measures)
            self._measure_context(requests)
        if not math.isclose(
            sum(r.cost for r in requests),
            row.owner + row.untied,
            rel_tol=PARTITION_TOLERANCE_REL,
            abs_tol=PARTITION_TOLERANCE_USD,
        ):
            self.totals.partition_off.append(self.sid)
        self.totals.versions[state.version][0] += 1


def build(capture: Capture, since: datetime | None = None, until: datetime | None = None) -> Result:
    windowed = since is not None or until is not None
    prompts: list[PromptRow] = []
    sessions: list[SessionRow] = []
    totals = _Totals()
    for sid, state in capture.sessions.items():
        requests = [r for r in state.requests if _within(r.stamp, since, until)]
        if not requests:
            continue
        built = _SessionBuild(sid, state, totals)
        for request in requests:
            built.charge(request)
        built.finish(requests, windowed=windowed)
        prompts.extend(built.by_prompt.values())
        sessions.append(built.row)
    prompts.sort(key=lambda p: (-p.owner, p.start or datetime.max.replace(tzinfo=timezone.utc), p.session, p.prompt))
    return Result(
        prompts,
        sessions,
        totals.depths,
        {v: (c[0], c[1], c[2]) for v, c in totals.versions.items()},
        totals.differs_n,
        totals.differs_usd,
        totals.partition_off,
        windowed,
    )


def _last_measure(measures: list[tuple[datetime | None, float]]) -> tuple[float, bool]:
    """(the session's measure cost, whether the series reset).

    "Last" is the latest stamp; among equal or undated stamps the one written last. The cost is cumulative, so a
    series that falls by more than MEASURE_TOLERANCE_USD from one measure to the next has reset (an engine that
    restarted its total): then the highest measure is taken, not the latest, and the session is flagged. A fall
    inside the tolerance is noise and the latest still wins.
    """
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    ordered = [m[1][1] for m in sorted(enumerate(measures), key=lambda m: (m[1][0] or oldest, m[0]))]
    reset = any(a - b > MEASURE_TOLERANCE_USD for a, b in pairwise(ordered))
    return (max(ordered) if reset else ordered[-1]), reset


def _when(stamp: datetime | None) -> str:
    return "?" if stamp is None else stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _version_order(version: str) -> tuple[int, tuple[int, ...]]:
    return (version == UNKNOWN, version_key(version))


def _coverage_groups(result: Result) -> tuple[SessionRow, SessionRow]:
    """(all sessions, sessions on Claude Code 2.1.310 and later) summed."""
    everything, recent = SessionRow("", "all"), SessionRow("", AGENT_ID_FROM_TEXT)
    for row in result.sessions:
        for target in (everything, recent) if has_agent_id(row.version) else (everything,):
            target.like += row.like
            target.like_n += row.like_n
            target.tied += row.tied
            target.tied_n += row.tied_n
            target.untied += row.untied
            target.untied_n += row.untied_n
            target.total += row.total
            target.untied_by.update(row.untied_by)
    return everything, recent


def _delta(row: SessionRow) -> float:
    """What the requests sum to, less the measure (a measured row only)."""
    return row.owner + row.untied - (row.last_measure or 0.0)


def _unexplained(row: SessionRow) -> float:
    """The residual left after the tail and the cost before capture."""
    return round(_delta(row) - row.tail_usd + (row.carried_usd or 0.0), 9) + 0.0  # no -0.00 from float noise


def _agreement(result: Result) -> tuple[int, int, list[tuple[SessionRow, float]], int]:
    """(within the tolerance, checked, the rows outside it with their delta, within it once the tail is taken off)."""
    checked = [r for r in result.sessions if r.last_measure is not None]
    outside = [(r, _delta(r)) for r in checked if abs(_delta(r)) > MEASURE_TOLERANCE_USD]
    adjusted = sum(
        1
        for r in checked
        if abs(_delta(r)) <= MEASURE_TOLERANCE_USD or abs(_delta(r) - r.tail_usd) <= MEASURE_TOLERANCE_USD
    )
    return len(checked) - len(outside), len(checked), outside, adjusted


def _explained(row: SessionRow) -> str:
    """The residual split of an outside row: the named causes, then what stays unexplained."""
    parts = []
    if row.measure_reset:
        parts.append("measure reset")
    if row.tail_n:
        parts.append(f"after the last measure: {_usd(row.tail_usd)} ({row.tail_n} requests)")
    if row.carried_usd is not None:
        parts.append(f"cost before capture: {_usd(row.carried_usd)}")
    parts.append(f"unexplained: {_usd(_unexplained(row))}")
    return "; ".join(parts)


def _untied_text(row: SessionRow) -> str:
    parts = []
    for cause in CAUSES:
        if row.untied_by[cause]:
            text = _no_id_label(row.version) if cause == NO_ID else CAUSE_TEXT[cause]
            parts.append(f"{text}: {row.untied_by[cause]}")
    return "; ".join(parts)


def _no_id_label(version: str) -> str:
    if version == "all":
        return f"no agent_id (Claude Code before {AGENT_ID_FROM_TEXT} or unknown version)"
    key = version_key(version)
    if key and key < AGENT_ID_FROM:
        return f"no agent_id (Claude Code before {AGENT_ID_FROM_TEXT})"
    if not key:
        return "no agent_id (version unknown)"
    return "no agent_id"


def _measure_lines(result: Result) -> list[str]:
    """The measure agreement lines of the Checks block."""
    if result.windowed:
        return ["  measure agreement: not checked in a --since/--until window (the measure is cumulative)"]
    within, checked, outside, adjusted = _agreement(result)
    out: list[str] = []
    if checked == 0:
        out.append(f"  measure agreement: {MEASURE_NOT_CHECKED}")
    else:
        out.append(
            f"  measure agreement: {within} of {checked} sessions within ${MEASURE_TOLERANCE_USD:.2f} of the last measure cost"
        )
        out.append(
            f"  measure agreement, tail-adjusted: {adjusted} of {checked} sessions within ${MEASURE_TOLERANCE_USD:.2f}"
            " (the requests stamped after the last measure taken off)"
        )
        resets = sum(1 for r in result.sessions if r.measure_reset)
        if resets:
            out.append(f"  measure reset: {resets} sessions (the highest measure is used)")
    for row, delta in sorted(outside, key=lambda o: -abs(o[1]))[:FLAGGED_SHOWN]:
        out.append(
            f"    outside: {short(row.session)} requests differ from the measure by {_usd(delta)}; {_explained(row)}"
        )
    if len(outside) > FLAGGED_SHOWN:
        out.append(f"    ... and {len(outside) - FLAGGED_SHOWN} more outside")
    return out


def format_table(result: Result, capture: Capture, limit: int) -> str:
    out: list[str] = []
    ranked = result.prompts
    if not result.sessions:
        return with_unreadable("no costed requests found: nothing to rank", capture.unparsed)
    out.append(
        f"Costliest prompts by owner cost (the prompt's own requests plus the requests of the subagents it dispatched): "
        f"{len(ranked)} prompts, top {min(limit, len(ranked))}"
        + ("" if ranked else "; no prompt owns any cost (every costed request is untied)")
    )
    header = (
        "session",
        "start (UTC)",
        "prompt",
        "owner $",
        "main $",
        "subagent $",
        "sub share",
        "subagents",
        "bg",
        "label",
    )
    rows = [header]
    rows.extend(
        (
            short(item.session),
            _when(item.start),
            short(item.prompt),
            _usd(item.owner),
            _usd(item.main),
            _usd(item.sub),
            _pct(_ratio(item.sub, item.owner)),
            str(item.dispatched),
            str(item.background),
            item.label,
        )
        for item in ranked[:limit]
    )
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    for index, line in enumerate(rows):
        out.append(
            "  ".join(
                cell.ljust(widths[i]) if i in (0, 1, 2, 9) else cell.rjust(widths[i]) for i, cell in enumerate(line)
            ).rstrip()
        )
        if index == 0:
            out.append("  ".join("-" * w for w in widths))
    everything, recent = _coverage_groups(result)
    out += [
        "",
        "Subagent-like cost (an agent_id, an agent name or an agent: query source) and what ties it to a prompt",
    ]
    out.append(
        f"  subagent-like cost: {_usd(everything.like)} = {_pct(_ratio(everything.like, everything.total))} of request cost "
        f"{_usd(everything.total)}"
    )
    out.append(
        f"  all sessions: coverage {_pct(everything.coverage)} ({everything.tied_n} of {everything.like_n} requests tied, "
        f"{_usd(everything.tied)} of {_usd(everything.like)} subagent-like cost)"
    )
    recent_sessions = sum(1 for r in result.sessions if has_agent_id(r.version))
    out.append(
        f"  sessions on Claude Code {AGENT_ID_FROM_TEXT} and later ({recent_sessions} sessions): coverage "
        f"{_pct(recent.coverage)} ({recent.tied_n} of {recent.like_n} requests tied, "
        f"{_usd(recent.tied)} of {_usd(recent.like)})"
    )
    out.append(f"  tied row: {_usd(everything.tied)} ({everything.tied_n} requests)")
    out.append(
        f"  untied row: {_usd(everything.untied)} ({everything.untied_n} requests); subagent-like part "
        f"{_pct(_ratio(everything.like - everything.tied, everything.like))} of subagent-like cost; "
        f"{_untied_text(everything) or 'none'}"
    )
    out.append(
        "  spawn chain depth of subagent requests (0 = no spawn recorded; a broken or promptless chain counts the spawns found): "
        + (", ".join(f"{d}={n}" for d, n in sorted(result.depths.items())) or "none")
    )
    sub_like = everything.like
    out.append(
        f"  {result.differs_n} requests ({_pct(_ratio(result.differs_usd, sub_like))} of subagent-like cost) carry a prompt.id "
        "other than their owner's: grouping by prompt.id would charge them to another prompt"
    )
    out.append("per Claude Code version (sessions / subagent-like requests / with agent_id):")
    for version in sorted(result.versions, key=_version_order):
        s, like_n, ids = result.versions[version]
        out.append(f"  {version}: {s} / {like_n} / {ids}")
    out += ["", "Sessions with an untied row (largest first)"]
    untied_sessions = sorted((r for r in result.sessions if r.untied_n), key=lambda r: (-r.untied, r.session))
    out.append(f"  {len(untied_sessions)} of {len(result.sessions)} sessions have untied cost")
    for row in untied_sessions[:limit]:
        out.append(
            f"  {short(row.session)}  v{row.version}  untied {_usd(row.untied)} ({row.untied_n} requests)  "
            f"coverage {_pct(row.coverage)}  {_untied_text(row)}"
        )
    out += ["", "Checks"]
    if result.partition_off:
        out.append(
            f"  partition: FAILED in {len(result.partition_off)} sessions (owner totals + untied differ from the request sum)"
        )
    else:
        out.append(
            f"  partition: owner totals + untied = deduplicated request sum in all {len(result.sessions)} sessions"
        )
    out.extend(_measure_lines(result))
    out.append(
        f"  mirrored requests counted once: {capture.mirrored}; "
        f"requests without a usable cost left out: {capture.uncosted}"
    )
    if capture.unparsed:
        out.append(f"  {unreadable_note(capture.unparsed)}")
    return "\n".join(out)


JSON_DIGITS = 6  # decimal places of every float in --json: dollars and shares, not binary sum noise


def _rounded(value: Any) -> Any:
    """`value` with every float rounded to JSON_DIGITS places (ints, bools, strings and None pass through)."""
    if isinstance(value, float):
        return round(value, JSON_DIGITS) + 0.0  # + 0.0: a tiny negative rounds to -0.0, which must not print
    if isinstance(value, dict):
        return {key: _rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item) for item in value]
    return value


def to_json(result: Result, capture: Capture, limit: int) -> str:
    everything, recent = _coverage_groups(result)
    within, checked, outside, adjusted = _agreement(result)

    def group(row: SessionRow) -> dict[str, Any]:
        return {
            "subagent_like_usd": row.like,
            "subagent_like_requests": row.like_n,
            "tied_usd": row.tied,
            "tied_requests": row.tied_n,
            "coverage": row.coverage,
            "untied_usd": row.untied,
            "untied_requests": row.untied_n,
        }

    body = {
        "prompts": [
            {
                "session": full(p.session),
                "start": None if p.start is None else _when(p.start),
                "prompt": full(p.prompt),
                "owner_usd": p.owner,
                "main_usd": p.main,
                "subagent_usd": p.sub,
                "subagent_share": _ratio(p.sub, p.owner),
                "subagents": p.dispatched,
                "background": p.background,
                "label": p.label or None,
            }
            for p in result.prompts[:limit]
        ],
        "prompt_count": len(result.prompts),
        "coverage": {"all": group(everything), f"from_{AGENT_ID_FROM_TEXT}": group(recent)},
        "sessions": [
            {
                "session": full(r.session),
                "version": r.version,
                "request_usd": r.total,
                "owner_usd": r.owner,
                **group(r),
                "untied_causes": {c: r.untied_by[c] for c in CAUSES if r.untied_by[c]},
                "last_measure_usd": r.last_measure,
                "tail_usd": r.tail_usd,
                "tail_requests": r.tail_n,
                "measure_reset": r.measure_reset,
                "cost_before_capture_usd": r.carried_usd,
            }
            for r in sorted(result.sessions, key=lambda r: (-r.untied, r.session))[:limit]
        ],
        "versions": {
            v: {"sessions": s, "subagent_like_requests": n, "with_agent_id": i}
            for v, (s, n, i) in sorted(result.versions.items(), key=lambda kv: _version_order(kv[0]))
        },
        "depths": {str(d): n for d, n in sorted(result.depths.items())},
        "prompt_id_differs": {"requests": result.differs_n, "usd": result.differs_usd},
        "checks": {
            "partition_failed_sessions": len(result.partition_off),
            "measure_sessions_within_tolerance": None if result.windowed else within,
            "measure_sessions_tail_adjusted_within": None if result.windowed else adjusted,
            "measure_sessions_checked": None if result.windowed else checked,
            "measure_reset_sessions": None if result.windowed else sum(1 for r in result.sessions if r.measure_reset),
            "measure_note": MEASURE_NOT_CHECKED if checked == 0 and not result.windowed else None,
            "measure_outside": []
            if result.windowed
            else [
                {
                    "session": full(r.session),
                    "delta_usd": d,
                    "tail_usd": r.tail_usd,
                    "tail_requests": r.tail_n,
                    "unexplained_usd": _unexplained(r),
                }
                for r, d in outside
            ],
        },
        "unparsed_lines": capture.unparsed,
        "mirrored_requests": capture.mirrored,
        "uncosted_requests": capture.uncosted,
    }
    return json.dumps(_rounded(body), indent=2, allow_nan=False)
