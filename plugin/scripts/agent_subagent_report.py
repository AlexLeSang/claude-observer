#!/usr/bin/env python3
"""Usage per subagent for `agent_telemetry.py report --subagents`.

A *subagent* is the agent type a request ran as: `main` for the main loop, else
the subagent type (`Explore`, `Plan`, `general-purpose`, a custom agent's
name). It comes from the usage-observer plugin's native `agent_type` or the
OTel `agent.name`; the *source* column says where the type is defined
(`built-in`, `custom`, ... from `query_source` and `subagent_completed`).
Claude Code exposes no output style or system-prompt identity, so those are
not subagents here, and only the type name is read: never a system prompt,
message text or identity attribute.

The rollup ledger (`rollup_ledger.py`) keeps one row per session after the capture is gone, with per subagent type
spawns, requests, cost and tokens, but no median iterations, tool calls, failed calls or per-model split. Its requests,
cost and tokens equal this view's iterations, cost and tokens for otel requests, but a spawn is not a run, and the
view adds none of its figures from the ledger. The view counts the ledger sessions
the capture no longer holds (through `ledger_view`, none under a project filter) and says in Notes that its figures
cover the capture only.

The runs, iterations and tool calls are the ones of `--iterations`
(agent_iteration_report.py); this view regroups them by subagent, with the
model split taken per request rather than per run.

A failed tool call is also split by cause, from fields the capture already has and
never from tool output or error text: `exit` (a shell tool failed, usually a nonzero
exit status, which is often expected: a search with no match, a test run that fails
on purpose), `denied` (refused by permissions), `timeout`, `error` (any other tool
failure) and `unknown` (a failure whose capture record names no cause).
"""

from __future__ import annotations

import dataclasses
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_iteration_report as ir
import agent_tool_report as tr
import ledger_view as lv
from agent_context_fill import text_of

if TYPE_CHECKING:
    from collections.abc import Callable

LEDGER_FIGURES = (
    "the ledger keeps per subagent type spawns, requests, cost and tokens, but no median iterations, tool calls, "
    "failed calls or per-model split, and the view adds none of its figures"
)
LEGEND_WIDTH = 100
SOURCE_LABELS = ("otel", "plugin")
DEFAULT_SESSION_LIMIT = 20
DEFAULT_TOOL_LIMIT = 5
NO_SOURCE = "-"
MAIN_SOURCE = "-"

EXIT = "exit"
DENIED = "denied"
TIMEOUT = "timeout"
ERROR = "error"
UNKNOWN = "unknown"
CAUSES = (EXIT, DENIED, TIMEOUT, ERROR, UNKNOWN)
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
NO_CAUSE = "?"  # what the loader leaves for an `error_type` it could not read
_NOT_ALNUM = re.compile(r"[^a-z]+")


@dataclasses.dataclass(frozen=True)
class LedgerContext:
    """What the view knows about the rollup ledger: the ledger sessions the capture lacks (counted, never added) and
    the raw sessions per source label (`otel`, `plugin`) for the legend line."""

    found: lv.LedgerSessions
    sources: dict[str, int] = dataclasses.field(default_factory=dict)


def session_sources(capture: ir.Capture, runs: list[ir.Run]) -> dict[str, int]:
    """Sessions of `runs` per source label: `otel` when the capture holds an `api_request` event of the session, else
    `plugin` (native records only)."""
    eventful = {r.session for r in capture.requests}
    counts = Counter("otel" if s in eventful else "plugin" for s in {run.session for run in runs})
    return {label: counts[label] for label in SOURCE_LABELS if counts[label]}


def _ledger_notes(report: ir.IterationReport, ledger: LedgerContext | None) -> list[str]:
    """The Notes lines about the ledger, built from the rows `ledger_sessions` kept (in the window, not in the
    capture), so a window never counts a session it cut."""
    if ledger is None:
        return []
    found = ledger.found
    out = []
    status = lv.status_note(found, any_session=bool(report.runs), adds_rows=False)
    if status:
        out.append(f"  {status}")
    if found.rows:
        out.append(
            f"  figures cover the capture only: {_plural(len(found.rows), 'ledger session')} not counted "
            f"({LEDGER_FIGURES})"
        )
    return out


def _plural(count: int, word: str) -> str:
    return ir.plural(count, word)


def _empty(report: ir.IterationReport, text: str, ledger: LedgerContext | None) -> str:
    notes = [
        *ir.unreadable_notes(report.unreadable, report.unreadable_transcripts, report.symlinked_transcripts),
        *_ledger_notes(report, ledger),
    ]
    return "\n\n".join([text, "\n".join(["Notes", *notes])]) if notes else text


def cause_of(call: ir.Call) -> str:
    """Why a failed tool call failed, from its tool name and `error_type` alone (the native `error` and
    `denied` flags arrive as `error` and `denied`): never from output or error text. Order matters:
    a refusal and a timeout are told apart before a shell tool's failure is read as a nonzero exit."""
    given = (call.error_type or "").strip()
    kind = _NOT_ALNUM.sub("", given.lower())
    if "denied" in kind or "permission" in kind:
        return DENIED
    if "timeout" in kind or "timedout" in kind:
        return TIMEOUT
    if not given.replace(
        NO_CAUSE, ""
    ).strip():  # empty or only loader `?`s (and spaces between them); a cause with no letters (`404`) is still a cause
        return UNKNOWN
    if call.tool in SHELL_TOOLS and (kind == "error" or "shellerror" in kind or "exit" in kind):
        return EXIT
    return ERROR


def failure_causes(runs: list[ir.Run]) -> dict[str, dict[str, int]]:
    """Failed tool calls per subagent type per cause; every subagent of `runs` has a row, every cause a key."""
    out: dict[str, Counter[str]] = defaultdict(Counter)
    for run in runs:
        out[run.agent_type].update(cause_of(call) for call in run.calls if not call.success)
    return {agent: {cause: counts[cause] for cause in CAUSES} for agent, counts in out.items()}


@dataclasses.dataclass
class Totals:
    runs: int = 0
    iterations: int = 0
    tokens: float = 0.0
    cost: float = 0.0
    costed: int = 0
    tool_calls: int = 0
    failures: int = 0
    flagged: int = 0
    counts: list[int] = dataclasses.field(default_factory=list)

    def add(self, run: ir.Run) -> None:
        self.runs += 1
        self.iterations += run.iterations
        self.tokens += run.tokens
        self.cost += run.cost
        self.costed += run.costed
        self.tool_calls += run.tool_calls
        self.failures += run.failures
        self.flagged += run.flagged
        self.counts.append(run.iterations)


# The main loop's flagged cell: a main-loop run is a whole prompt, its median is tiny next to a long working
# session, so the count says nothing there.
NO_FLAG = "-"


def _int(value: float) -> str:
    return f"{round(value):,}"


def _cost(cost: float, costed: int) -> str:
    return f"${cost:.2f}" if costed else "-"


def _per_iteration(cost: float, costed: int) -> str:
    return f"${cost / costed:.4f}" if costed else "-"


def _order(totals: dict[str, Totals]) -> list[str]:
    return sorted(totals, key=lambda k: (-totals[k].iterations, k))


def _totals_by(runs: list[ir.Run], key: Callable[[ir.Run], str]) -> dict[str, Totals]:
    out: dict[str, Totals] = defaultdict(Totals)
    for run in runs:
        out[key(run)].add(run)
    return out


def _subagent_block(runs: list[ir.Run], sources: dict[str, str]) -> list[str]:
    totals = _totals_by(runs, lambda r: r.agent_type)
    rows = []
    for subagent in _order(totals):
        t = totals[subagent]
        rows.append(
            [
                subagent,
                MAIN_SOURCE if subagent == ir.MAIN else sources.get(subagent, NO_SOURCE),
                f"{t.runs:,}",
                f"{t.iterations:,}",
                f"{statistics.median(t.counts):g}",
                f"{t.tool_calls:,}",
                f"{t.failures:,}",
                _int(t.tokens),
                _cost(t.cost, t.costed),
                _per_iteration(t.cost, t.costed),
                NO_FLAG if subagent == ir.MAIN else f"{t.flagged:,}",
            ]
        )
    header = [
        "subagent",
        "source",
        "runs",
        "iters",
        "median",
        "tools",
        "failed",
        "tokens",
        "cost",
        "cost/iter",
        "flagged",
    ]
    return [
        (
            f"By subagent type (flagged: >= {ir.FLAG_MIN_ITERATIONS} iterations and >= {ir.FLAG_MEDIAN_FACTOR}x "
            f"the median of its subagent type; {NO_FLAG} for main, whose runs are whole prompts of very different "
            "length)"
        ),
        *ir.format_table(header, rows, left=2),
    ]


def _model_uses(runs: list[ir.Run]) -> tuple[dict[tuple[str, str], ir.ModelUse], list[tuple[str, str]]]:
    """(subagent, model) -> use, per request, and the keys most iterations first."""
    uses: dict[tuple[str, str], ir.ModelUse] = defaultdict(ir.ModelUse)
    for run in runs:
        for model, use in run.model_use.items():
            total = uses[(run.agent_type, model)]
            total.iterations += use.iterations
            total.tokens += use.tokens
            total.cost += use.cost
            total.costed += use.costed
    return uses, sorted(uses, key=lambda k: (-uses[k].iterations, k))


def _model_block(runs: list[ir.Run]) -> list[str]:
    uses, keys = _model_uses(runs)
    rows = [
        [
            subagent,
            model,
            f"{uses[(subagent, model)].iterations:,}",
            _int(uses[(subagent, model)].tokens),
            _cost(uses[(subagent, model)].cost, uses[(subagent, model)].costed),
            _per_iteration(uses[(subagent, model)].cost, uses[(subagent, model)].costed),
        ]
        for subagent, model in keys
    ]
    return [
        "By subagent and model (per request)",
        *ir.format_table(["subagent", "model", "iters", "tokens", "cost", "cost/iter"], rows, left=2),
    ]


def _tool_counts(runs: list[ir.Run]) -> tuple[dict[str, Counter[str]], dict[str, Counter[str]]]:
    """Calls and failed calls per subagent per tool."""
    calls: dict[str, Counter[str]] = defaultdict(Counter)
    failures: dict[str, Counter[str]] = defaultdict(Counter)
    for run in runs:
        for call in run.calls:
            calls[run.agent_type][call.tool] += 1
            failures[run.agent_type][call.tool] += not call.success
    return calls, failures


def _tool_block(runs: list[ir.Run], limit: int) -> list[str]:
    calls, failures = _tool_counts(runs)
    if not calls:
        return ["Tool usage per subagent: none"]
    rows = []
    hidden = 0
    for subagent in sorted(calls, key=lambda p: (-sum(calls[p].values()), p)):
        ordered = sorted(calls[subagent].items(), key=lambda item: (-item[1], item[0]))
        hidden += max(0, len(ordered) - limit)
        rows += [[subagent, tool, f"{n:,}", f"{failures[subagent][tool]:,}"] for tool, n in ordered[:limit]]
    lines = [
        f"Tool usage per subagent (top {limit} tools each)",
        *ir.format_table(["subagent", "tool", "calls", "failed"], rows, left=2),
    ]
    if hidden:
        lines.append(f"  ... {hidden:,} more tool rows (raise --limit)")
    return lines


def _cause_block(runs: list[ir.Run]) -> list[str]:
    causes = failure_causes(runs)
    totals = _totals_by(runs, lambda r: r.agent_type)
    rows = [
        [subagent, f"{totals[subagent].failures:,}", *(f"{causes[subagent][c]:,}" for c in CAUSES)]
        for subagent in _order(totals)
        if totals[subagent].failures
    ]
    title = (
        "Failed tool calls per subagent by cause (exit = a shell tool failed, usually a nonzero exit status, often on "
        "purpose; denied = refused by permissions; timeout; error = any other tool failure; unknown = the capture "
        "names no cause)"
    )
    if not rows:
        return ["Failed tool calls per subagent by cause: none"]
    return [title, *ir.format_table(["subagent", "failed", *CAUSES], rows, left=1)]


def _session_totals(
    runs: list[ir.Run], limit: int
) -> tuple[list[str], int, dict[tuple[str, str], Totals], list[tuple[str, str]]]:
    """The newest `limit` session labels, how many sessions there are, and the totals per (session, subagent)."""
    shown, total = ir.session_lines(runs, limit)
    keep = set(shown)
    totals: dict[tuple[str, str], Totals] = defaultdict(Totals)
    for run in runs:
        if run.session in keep:  # the whole id: sessions that share a label prefix stay apart
            totals[(run.session, run.agent_type)].add(run)
    keys = sorted(totals, key=lambda k: (shown.index(k[0]), -totals[k].iterations, k[1]))
    return shown, total, totals, keys


def _session_block(runs: list[ir.Run], limit: int) -> list[str]:
    shown, total, totals, keys = _session_totals(runs, limit)
    rows = [
        [
            tr.session_label(session),
            subagent,
            f"{t.runs:,}",
            f"{t.iterations:,}",
            f"{t.tool_calls:,}",
            _int(t.tokens),
            _cost(t.cost, t.costed),
        ]
        for (session, subagent), t in ((k, totals[k]) for k in keys)
    ]
    older = f"; {total - len(shown):,} older not shown, raise --limit" if total > len(shown) else ""
    return [
        f"By session and subagent (most recent first{older})",
        *ir.format_table(["session", "subagent", "runs", "iters", "tools", "tokens", "cost"], rows, left=2),
    ]


def format_report(report: ir.IterationReport, limit: int | None = None, ledger: LedgerContext | None = None) -> str:
    if not report.has_requests:
        return _empty(report, "No model requests found.", ledger)
    runs = report.runs
    if not runs:
        return _empty(report, "No loop iterations found.", ledger)
    total = Totals()
    for run in runs:
        total.add(run)
    blocks = [
        [
            (
                "Usage per subagent type (subagent type = the agent type a request ran as, `main` for the main loop; run = "
                "the main loop answering one prompt, or one subagent)"
            ),
            (
                f"  subagents {len({r.agent_type for r in runs}):,}, runs {total.runs:,}, iterations "
                f"{total.iterations:,}, tool calls {total.tool_calls:,}, tokens {_int(total.tokens)}, "
                f"cost {_cost(total.cost, total.costed)}"
            ),
        ],
        _subagent_block(runs, report.subagent_sources),
        _model_block(runs),
        _tool_block(runs, limit or DEFAULT_TOOL_LIMIT),
        _cause_block(runs),
        _session_block(runs, limit or DEFAULT_SESSION_LIMIT),
    ]
    if ledger is not None and ledger.sources:
        blocks[-1].append(lv.sessions_legend(ledger.sources, LEGEND_WIDTH))
    notes = []
    if report.uncosted:
        notes.append(f"  {report.uncosted:,} iterations without cost (left out of cost and cost/iter)")
    if report.unmatched_requests:
        notes.append(
            f"  {report.unmatched_requests:,} subagent requests without a transcript match "
            "(counted in runs with agent id ?)"
        )
    if report.unattributed_calls:
        notes.append(f"  {report.unattributed_calls:,} tool calls not attributed to a subagent")
    notes += ir.unreadable_notes(report.unreadable, report.unreadable_transcripts, report.symlinked_transcripts)
    notes += _ledger_notes(report, ledger)
    if notes:
        blocks.append(["Notes", *notes])
    return "\n\n".join("\n".join(block) for block in blocks)


def _usd(cost: float, costed: int) -> float | None:
    return round(cost, 6) if costed else None


def _usd_per_iteration(cost: float, costed: int) -> float | None:
    return round(cost / costed, 6) if costed else None


def _label(value: str) -> str:
    """A session id of the document (also applied to the model and tool names the loader already cut): cleaned, never cut."""
    return text_of(value, cut=False)


def report_json(
    report: ir.IterationReport, limit: int | None = None, ledger: LedgerContext | None = None
) -> dict[str, Any]:
    """The subagent view as one JSON-ready document: what the wide text carries, with named fields. A row per
    subagent type (runs, iterations, median iterations, tool calls, failed calls split by cause, tokens, cost, cost per
    iteration, flagged runs, its models and every tool it called), the newest `limit` sessions (default
    `DEFAULT_SESSION_LIMIT`) with a not-shown count, and the counts of the text's Notes. Subagent names are the cleaned
    labels the text view prints; model and tool names are cleaned and cut at 64 characters with an ellipsis, as in the
    text view (the loader does it, so two long names that share their first 63 characters merge); session ids are
    cleaned and not cut; no cap applies to the number of tools. Null
    where the text prints `-`. `ledger` (null when the caller passes none) is the rollup ledger's status, how many of
    its sessions the capture lacks (`sessions`, counted and never added to a figure) and the raw sessions per source
    label (`sources`)."""
    runs = report.runs
    totals = _totals_by(runs, lambda r: r.agent_type)
    causes = failure_causes(runs)
    uses, use_keys = _model_uses(runs)
    calls, failures = _tool_counts(runs)
    rows = []
    for subagent in _order(totals):
        t = totals[subagent]
        rows.append(
            {
                "subagent": text_of(subagent),
                "source": MAIN_SOURCE if subagent == ir.MAIN else report.subagent_sources.get(subagent, NO_SOURCE),
                "runs": t.runs,
                "iterations": t.iterations,
                "median_iterations": statistics.median(t.counts),
                "tool_calls": t.tool_calls,
                "failed": t.failures,
                "failed_by_cause": causes[subagent],
                "tokens": round(t.tokens),
                "cost": _usd(t.cost, t.costed),
                "cost_per_iteration": _usd_per_iteration(t.cost, t.costed),
                "flagged": None if subagent == ir.MAIN else t.flagged,
                "models": [
                    {
                        "model": _label(model),
                        "iterations": uses[(agent, model)].iterations,
                        "tokens": round(uses[(agent, model)].tokens),
                        "cost": _usd(uses[(agent, model)].cost, uses[(agent, model)].costed),
                        "cost_per_iteration": _usd_per_iteration(
                            uses[(agent, model)].cost, uses[(agent, model)].costed
                        ),
                    }
                    for agent, model in use_keys
                    if agent == subagent
                ],
                "tools": [
                    {"tool": _label(tool), "calls": n, "failed": failures[subagent][tool]}
                    for tool, n in sorted(calls[subagent].items(), key=lambda item: (-item[1], item[0]))
                ],
            }
        )
    shown, session_total, session_totals, session_keys = _session_totals(runs, limit or DEFAULT_SESSION_LIMIT)
    overall = Totals()
    for run in runs:
        overall.add(run)
    if not report.has_requests:
        message: str | None = "No model requests found."
    elif not runs:
        message = "No loop iterations found."
    else:
        message = None
    return {
        "view": "subagents",
        "message": message,
        "totals": {
            "subagents": len(totals),
            "runs": overall.runs,
            "iterations": overall.iterations,
            "tool_calls": overall.tool_calls,
            "tokens": round(overall.tokens),
            "cost": _usd(overall.cost, overall.costed),
        },
        "subagents": rows,
        "sessions": {
            "total": session_total,
            "not_shown": session_total - len(shown),
            "rows": [
                {
                    "session": _label(session),
                    "subagent": text_of(subagent),
                    "runs": session_totals[(session, subagent)].runs,
                    "iterations": session_totals[(session, subagent)].iterations,
                    "tool_calls": session_totals[(session, subagent)].tool_calls,
                    "tokens": round(session_totals[(session, subagent)].tokens),
                    "cost": _usd(session_totals[(session, subagent)].cost, session_totals[(session, subagent)].costed),
                }
                for session, subagent in session_keys
            ],
        },
        "uncosted_iterations": report.uncosted,
        "unmatched_requests": report.unmatched_requests,
        "unattributed_calls": report.unattributed_calls,
        "unreadable_lines": report.unreadable,
        "unreadable_transcript_lines": report.unreadable_transcripts,
        "symlinked_transcripts": report.symlinked_transcripts,
        "ledger": None if ledger is None else {**lv.status_json(ledger.found), "sources": ledger.sources},
    }
