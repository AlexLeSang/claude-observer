#!/usr/bin/env python3
"""Listed-versus-activated view for `agent_telemetry.py report --unused`.

Every skill and plugin that is listed in context, with how often it was activated in a window and what its
listing costs in fixed context per session. It supplies numbers only; it never says what to unload.

What is listed, and where each number comes from:

- Plugins: the `plugin_loaded` events of the window (the plugin report's reader), plus the plugins enabled in
  the user and project settings. `loaded` is the sessions of the window that loaded one.
- Skills: the `SKILL.md` files of the enabled or loaded plugins' install directories, the user's skills
  directory and the project's, read locally; a plugin's skill is named `plugin:skill`. A skill that was
  activated in the window but has no file here is listed too, with no cost.
- Activations: the `skill_activated` events (the skill report's reader, so a redacted name is recovered the
  same way, transcripts included), cut to the window by their timestamp; an undated one is kept and counted.
  A plugin's count is the activations whose name starts with `plugin:` (or that carry its `plugin.name`).
- Cost: an ESTIMATE, not a capture measurement. The capture records the skill listing only as one total per
  session, so each skill's share is its listing line (`- name: description`, the name, the description and
  four characters of framing) at about four characters per token (`CHARS_PER_TOKEN`). A plugin's cost is the
  sum of its skills'; its hooks and tool descriptions are not in it (`report --fixed-context` sizes those).
  The measured total (the main loop's `skill_listing` attachments of the window, mean per session) is shown
  next to it so the estimate can be checked.

Rows sort never-activated first, by cost descending, then the activated ones by activations. A printed name is
cleaned by `safe_name.clean_name` (the rule every report applies).

MCP servers (`kind` `mcp`, their own table) come from the plugin's native records only; OTLP never names a server:

- Listed: a server is listed in a session when a `tool_describe` record of that session carries its `mcp_server`
  (any `deferred` value). A server that is configured but offers no tool never appears. The denominator is the
  sessions of the window with any `tool_describe` record that names a server.
- Called: the `tool` records with that `mcp_server`, main loop and subagents, failed (`error`) and denied
  included; `failed` counts the errored or denied ones. The server name is the recorded field, never parsed again
  from the tool name.
- Cost: MEASURED, not estimated: per session the `chars` of the server's non-deferred tool definitions (the last
  record of a tool wins), averaged over the sessions that list it, at `CHARS_PER_TOKEN`. A deferred tool is
  counted apart: it is not sent until loaded.
- Unused: zero calls in the window and listed in at least `MIN_SESSIONS` sessions; a server listed in fewer
  is shown as having too few sessions to say. Engine tools (no `mcp_server`) are not in this table.
- The window cuts both record kinds by their `ts`; an undated record is kept and counted.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_fixed_context_report as fixed_report
import agent_plugin_report as plugin_report
import agent_skill_report as skill_report
import agent_tool_report as tr
import regular_file as rf
from agent_iteration_report import plural, unreadable_notes, with_unreadable
from agent_usage_report import parse_timestamp
from safe_name import clean_name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from datetime import datetime

    from agent_telemetry import ProjectFilter

CHARS_PER_TOKEN = 4
FRAMING_CHARS = 4  # "- " before the name and ": " before the description
SKILL_FILE_BYTES = 64 * 1024  # a real SKILL.md header is far smaller; the rest of a big file is not read
MAX_SKILL_DIRS = 500  # skill folders read per directory
SKILL = "skill"
PLUGIN = "plugin"
MCP = "mcp"
MIN_SESSIONS = 3  # an MCP server listed in fewer sessions than this is never called unused
STATUS_UNUSED = "unused"
STATUS_FEW = "too few sessions"
COST_BASIS = "estimate: listing line (name and description) at 4 characters per token, per session"
EMPTY_MESSAGE = "No skills or plugins found: no installed plugins, no skill files and no activations."
MCP_INTRO = (
    "A server is listed in a session when one of its tools was described there; a server that offers no tool never "
    "appears. Cost is measured (non-deferred definitions, 4 characters per token), per session that lists it. "
    f"Unused: no calls in a window where it was listed in at least {MIN_SESSIONS} sessions."
)
INTRO = (
    "Cost is an estimate: each skill's listing line (name and description) at about 4 characters per token, "
    "per session that lists it; a plugin's cost is its skills' sum. This view gives numbers only."
)


@dataclasses.dataclass
class Row:
    name: str
    kind: str
    activations: int = 0
    sessions: int = 0  # sessions with an activation
    loaded: int | None = None  # plugins: sessions that loaded it
    tokens: float | None = None  # estimated, per session; None when no file here sizes it
    failed: int = 0  # MCP servers: calls that errored or were denied
    deferred: int = 0  # MCP servers: tools that wait behind ToolSearch
    measured: bool = False  # `tokens` is a capture measurement (MCP servers), not an estimate


@dataclasses.dataclass
class UnusedReport:
    rows: list[Row]
    since: str | None = None
    until: str | None = None
    measured_sessions: int = 0
    measured_tokens: float = 0.0  # mean per session
    undated: int = 0
    unreadable: int = 0
    mcp_sessions: int = 0  # sessions of the window with a tool definition that names a server
    mcp_undated: int = 0  # MCP records with no usable timestamp, kept by a window
    mcp_bad_chars: int = 0  # non-deferred definitions whose `chars` was present but refused, costed as 0


# --- local skill files ------------------------------------------------------------


def _frontmatter(path: Path) -> dict[str, str] | None:
    """`name` and `description` of a SKILL.md's frontmatter; None when the file cannot be read as a regular
    file. A continuation line (indented) extends the value; quotes around a one-line value are dropped."""
    try:
        fd = rf.open_regular(path)
        if fd is None:
            return None
        with os.fdopen(fd, "rb") as handle:
            text = handle.read(SKILL_FILE_BYTES).decode("utf-8", "replace").removeprefix("\ufeff")
    except OSError:
        return None
    lines = text.splitlines()
    fields: dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return fields
    key: str | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line[:1] in (" ", "\t") and key is not None:
            fields[key] = f"{fields[key]} {line.strip()}".strip()
        elif ":" in line:
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) > 1:
                value = value[1:-1]
            fields[key] = "" if value in (">", "|", ">-", "|-") else value
        else:
            key = None
    return fields


def _scan_skills(directory: Path, prefix: str) -> dict[str, float]:
    """name -> estimated listing tokens of every `<directory>/<folder>/SKILL.md`; a plugin's `prefix` is
    `plugin:`."""
    found: dict[str, float] = {}
    try:
        folders = sorted(p for p in directory.iterdir() if p.is_dir() and not p.is_symlink())[:MAX_SKILL_DIRS]
    except OSError:
        return found
    for folder in folders:
        fields = _frontmatter(folder / "SKILL.md")
        if fields is None:
            continue
        name = prefix + (clean_name(fields.get("name")) or clean_name(folder.name) or "?")
        chars = len(name) + len(fields.get("description", "")) + FRAMING_CHARS
        found[name] = chars / CHARS_PER_TOKEN
    return found


# --- activations ------------------------------------------------------------------


def _in_window(timestamp: str | None, since: datetime | None, until: datetime | None) -> bool | None:
    """True or False for a dated timestamp; None when it cannot be compared (kept, counted by the caller)."""
    if since is None and until is None:
        return True
    stamp = parse_timestamp(timestamp)
    if stamp is None:
        return None
    return (since is None or stamp >= since) and (until is None or stamp <= until)


def _plugin_event_fold(
    project_filter: ProjectFilter | None, since: datetime | None, until: datetime | None
) -> tuple[Callable[[dict[str, Any]], None], dict[str, Counter[str | None]]]:
    """`(take, counts)`: `take(record)` adds one capture record to `counts`, plugin -> session (None: an event with
    no session id) -> activations, from the `skill_activated` events that carry a `plugin.name`."""
    counts: dict[str, Counter[str | None]] = defaultdict(Counter)

    def take(record: dict[str, Any]) -> None:
        for name, attrs in tr.iter_log_events(record.get("payload")):
            plugin = clean_name(attrs.get("plugin.name"))
            if name != skill_report.SKILL_ACTIVATED or plugin is None:
                continue
            if project_filter is not None and not project_filter.keep(attrs):
                continue
            kept = _in_window(attrs.get("event.timestamp"), since, until)
            if kept is False:
                continue
            session = attrs.get("session.id")
            counts[plugin][None if session is None else str(session)] += 1

    return take, counts


def _plugin_activations(
    final: list[tuple[str, str | None]],
    from_events: dict[str, Counter[str | None]],
) -> tuple[Counter[str], dict[str, set[str]]]:
    """plugin -> activations and sessions, from the final activations (windowed) by the `plugin:` prefix of
    their name, so a plugin skill that only a native record names counts too. An event that carries a
    `plugin.name` but a name with no prefix is counted by the event. Within one session the larger of the two
    counts wins, so an activation seen both ways is not counted twice; the sessions then add up, so a mix
    across sessions does not undercount."""
    by_session: dict[str, Counter[str | None]] = defaultdict(Counter)
    for name, session in final:
        prefix, colon, _ = name.partition(":")
        plugin = clean_name(prefix) if colon else None
        if plugin is not None:
            by_session[plugin][session] += 1
    for plugin, seen in from_events.items():
        for session, count in seen.items():
            by_session[plugin][session] = max(by_session[plugin][session], count)
    counts: Counter[str] = Counter()
    sessions: dict[str, set[str]] = defaultdict(set)
    for plugin, per_session in by_session.items():
        counts[plugin] = sum(per_session.values())
        sessions[plugin] = {session for session in per_session if session is not None}
    return counts, sessions


def _measured_listing(
    loaded: fixed_report.Capture, since: datetime | None, until: datetime | None
) -> tuple[int, float]:
    """(sessions, mean tokens per session) of the main loop's `skill_listing` attachments in the window."""
    chars: Counter[str] = Counter()
    for session, raw in loaded.sessions.items():
        for attachment in raw.attachments:
            main_listing = attachment.type == "skill_listing" and attachment.agent is None
            if main_listing and _in_window(attachment.ts, since, until) is not False:
                chars[session] += attachment.chars
    if not chars:
        return 0, 0.0
    return len(chars), sum(chars.values()) / len(chars) / CHARS_PER_TOKEN


# --- MCP servers ------------------------------------------------------------------


@dataclasses.dataclass
class _Server:
    chars: dict[str, dict[str, int]] = dataclasses.field(default_factory=lambda: defaultdict(dict))  # session -> tool
    deferred: set[str] = dataclasses.field(default_factory=set)  # tool names
    called: set[str] = dataclasses.field(default_factory=set)  # sessions
    calls: int = 0
    failed: int = 0


_FILTER_COUNTERS = ("kept_by_label", "kept_by_session", "dropped")


@contextlib.contextmanager
def _counts_kept(project_filter: ProjectFilter | None) -> Iterator[None]:
    """Leave the project filter's summary counters as they were: an extra pass over the capture must not
    change the kept and dropped counts the summary line prints for the one pass that counts."""
    held = {name: getattr(project_filter, name) for name in _FILTER_COUNTERS if hasattr(project_filter, name)}
    try:
        yield
    finally:
        for name, value in held.items():
            setattr(project_filter, name, value)


def _mcp_servers(
    capture: Path, project_filter: ProjectFilter | None, since: datetime | None, until: datetime | None
) -> tuple[dict[str, _Server], int, int, int]:
    """(server -> its listed and called numbers, sessions with any server-named definition, undated records,
    non-deferred definitions whose `chars` was refused).

    Reads `tool_describe` and `tool` records; the recorded `mcp_server` (cleaned) is the key on both sides, so a
    server's listing and its calls always meet. A definition with no session id cannot be counted as a listed
    session and is left out; a call with none still counts as a call. The project filter's counters are put
    back afterwards, see `_counts_kept`."""
    take, finish = _mcp_fold(project_filter, since, until)
    with _counts_kept(project_filter):
        for record in tr.capture_records(capture):
            take(record)
    return finish()


def _file_mcp(server: _Server, kind: str, record: dict[str, Any], session: str | None, seen: set[str]) -> int:
    """File one definition or call on its server; the number of `chars` values that were refused (0 or 1)."""
    if kind == "tool":
        server.calls += 1
        server.failed += record.get("error") is True or record.get("denied") is True
        if session is not None:
            server.called.add(session)
        return 0
    if session is None:
        return 0
    tool = tr.as_str(record.get("tool")) or "?"
    chars = 0
    refused = 0
    if record.get("deferred") is True:
        server.deferred.add(tool)
    elif record.get("chars") is not None:
        number = tr.as_number(record.get("chars"))
        refused = number is None
        chars = int(number or 0)
    server.chars[session][tool] = chars
    seen.add(session)
    return refused


def _mcp_fold(
    project_filter: ProjectFilter | None, since: datetime | None, until: datetime | None
) -> tuple[Callable[[dict[str, Any]], None], Callable[[], tuple[dict[str, _Server], int, int, int]]]:
    """`(take, finish)`: `take(record)` files one capture record; `finish()` returns what `_mcp_servers` returns."""
    servers: dict[str, _Server] = defaultdict(_Server)
    seen: set[str] = set()
    undated = 0
    bad_chars = 0

    def take(record: dict[str, Any]) -> None:
        nonlocal undated, bad_chars
        kind = record.get("kind")
        if kind not in ("tool_describe", "tool") or not isinstance(record.get("mcp_server"), str):
            return
        session = tr.as_str(record.get("session"))
        if project_filter is not None and not project_filter.keep({"session.id": record.get("session")}):
            return
        kept = _in_window(tr.as_str(record.get("ts")), since, until)
        if kept is False:
            return
        undated += kept is None
        bad_chars += _file_mcp(servers[clean_name(record["mcp_server"]) or "?"], kind, record, session, seen)

    def finish() -> tuple[dict[str, _Server], int, int, int]:
        return servers, len(seen), undated, bad_chars

    return take, finish


def _mcp_rows(servers: dict[str, _Server]) -> list[Row]:
    rows = []
    for name, server in servers.items():
        listed = len(server.chars)
        cost = sum(sum(tools.values()) for tools in server.chars.values())
        tokens = cost / listed / CHARS_PER_TOKEN if listed else 0.0
        rows.append(
            Row(name, MCP, server.calls, len(server.called), listed, tokens, server.failed, len(server.deferred), True)
        )
    return rows


def mcp_status(row: Row, min_sessions: int = MIN_SESSIONS) -> str:
    """ "unused", "too few sessions" or "" for an MCP row."""
    if row.activations > 0:
        return ""
    return STATUS_UNUSED if (row.loaded or 0) >= min_sessions else STATUS_FEW


# --- the report ------------------------------------------------------------------


def _sort_key(row: Row) -> tuple[bool, float, float, str]:
    used = row.activations > 0
    return (used, -(row.activations if used else 0), -(row.tokens or 0.0), row.name)


def _read_capture(
    capture: Path, project_filter: ProjectFilter | None, since: datetime | None, until: datetime | None
) -> tuple[
    skill_report.SkillEvents,
    plugin_report.PluginEvents,
    dict[str, Counter[str | None]],
    tuple[dict[str, _Server], int, int, int],
    fixed_report.Capture,
]:
    """The five readings of the capture the report joins, from one read of it: each record is parsed once and
    handed to every reading in turn. The skill reading is the one that counts for the project filter's summary; the
    others put its counters back after each record, as a pass of their own would have (see `_counts_kept`)."""
    take_skill, finish_skill = skill_report.event_fold(project_filter)
    take_plugin, finish_plugin = plugin_report.event_fold(project_filter)
    take_activation, event_activations = _plugin_event_fold(project_filter, since, until)
    take_mcp, finish_mcp = _mcp_fold(project_filter, since, until)
    take_fixed, finish_fixed = fixed_report.capture_fold(project_filter)
    skipped = tr.Skipped()
    for record in tr.capture_records(capture, skipped):
        take_skill(record)
        with _counts_kept(project_filter):
            take_plugin(record)
            take_activation(record)
            take_mcp(record)
            take_fixed(record)
    return (
        finish_skill(skipped.lines),
        finish_plugin(skipped.lines),
        event_activations,
        finish_mcp(),
        finish_fixed(skipped.lines),
    )


def build_report(
    capture: Path,
    project_filter: ProjectFilter | None,
    claude_dir: Path,
    project_root: Path | None,
    since: datetime | None,
    until: datetime | None,
    since_raw: str | None = None,
    until_raw: str | None = None,
    transcript_dir: Path | None = None,
) -> UnusedReport:
    """Load, join and sort. `claude_dir` and `project_root` are the local places the plugin registry,
    settings and skill files are read from; `transcript_dir` is the project's transcript directory, read only
    to recover a redacted skill name (None reads none, and such an activation stays `custom_skill`)."""
    events, plugin_events, event_activations, mcp_result, listing = _read_capture(capture, project_filter, since, until)
    skill_report.recover_names(events, transcript_dir)
    local = plugin_report.load_local(claude_dir, project_root)

    loaded: dict[str, set[str]] = defaultdict(set)
    for load in plugin_events.loads:
        if _in_window(load.timestamp, since, until) is not False:
            loaded[clean_name(load.name) or "?"].add(load.session or "?")

    skills: dict[str, float] = {}
    plugin_cost: dict[str, float] = {}
    listed_plugins = set(loaded) | {clean_name(name) or "?" for name in local.enabled}
    for installed in local.installed:
        name = clean_name(installed.name) or "?"
        if name in listed_plugins and installed.install_path is not None:
            found = _scan_skills(installed.install_path / "skills", f"{name}:")
            skills.update(found)
            plugin_cost[name] = sum(found.values())  # per name: a second scope's install is the same listing
    skills.update(_scan_skills(claude_dir / "skills", ""))
    if project_root is not None:
        skills.update(_scan_skills(project_root / ".claude" / "skills", ""))

    acts: Counter[str] = Counter()
    used_in: dict[str, set[str]] = defaultdict(set)
    for activation in events.activations:
        kept = _in_window(activation.timestamp, since, until)
        if kept is False:
            continue
        acts[activation.name] += 1
        if activation.session is not None:
            used_in[activation.name].add(activation.session)
    plugin_acts, plugin_sessions = _plugin_activations(
        [(a.name, a.session) for a in events.activations if _in_window(a.timestamp, since, until) is not False],
        event_activations,
    )
    skill_undated = sum(1 for a in events.activations if _in_window(a.timestamp, since, until) is None)

    rows = [Row(n, SKILL, acts[n], len(used_in[n]), None, t) for n, t in skills.items()]
    rows += [Row(n, SKILL, c, len(used_in[n])) for n, c in acts.items() if n not in skills]
    for name in sorted(listed_plugins):
        rows.append(
            Row(
                name,
                PLUGIN,
                plugin_acts[name],
                len(plugin_sessions[name]),
                len(loaded[name]),
                plugin_cost.get(name),
            )
        )
    mcp, mcp_sessions, mcp_undated, mcp_bad_chars = mcp_result
    rows += _mcp_rows(mcp)
    rows.sort(key=_sort_key)
    measured_sessions, measured_tokens = _measured_listing(listing, since, until)
    return UnusedReport(
        rows,
        since_raw if since is not None else None,
        until_raw if until is not None else None,
        measured_sessions,
        measured_tokens,
        skill_undated,
        max(events.unreadable, plugin_events.unreadable),
        mcp_sessions,
        mcp_undated,
        mcp_bad_chars,
    )


# --- output ----------------------------------------------------------------------


def _never(report: UnusedReport, kind: str) -> tuple[int, float]:
    rows = [r for r in report.rows if r.kind == kind and r.activations == 0]
    return len(rows), sum(r.tokens or 0.0 for r in rows)


def _count(value: float) -> str:
    return f"{value:,.0f}"


def _window_text(report: UnusedReport) -> str:
    window = " ".join(
        part
        for part in (
            f"since {report.since}" if report.since else "",
            f"until {report.until}" if report.until else "",
        )
        if part
    )
    return f", {window}" if window else ", whole capture"


def _share(row: Row, sessions: int) -> str:
    return f"{(row.loaded or 0) * 100 / sessions:.0f}%" if sessions else "-"


def _mcp_lines(report: UnusedReport, rows: list[Row]) -> list[str]:
    body = [
        [
            r.name,
            str(r.loaded),
            _share(r, report.mcp_sessions),
            str(r.sessions),
            str(r.activations),
            str(r.failed),
            _count(r.tokens or 0.0),
            str(r.deferred),
            mcp_status(r),
        ]
        for r in rows
    ]
    header = ["server", "listed", "share", "called", "calls", "failed", "tok/session", "deferred", "status"]
    return [
        "MCP servers listed in context" + _window_text(report),
        MCP_INTRO,
        "",
        *_table(header, body, left=(0, 8)),
    ]


def format_report(report: UnusedReport) -> str:
    if not report.rows:
        return with_unreadable(EMPTY_MESSAGE, report.unreadable)
    mcp_rows = [r for r in report.rows if r.kind == MCP]
    other_rows = [r for r in report.rows if r.kind != MCP]
    lines: list[str] = []
    if other_rows:
        title = "Skills and plugins listed in context" + _window_text(report)
        header = ["name", "kind", "acts", "sessions", "loaded", "~tok/session"]
        body = [
            [
                r.name,
                r.kind,
                str(r.activations),
                str(r.sessions),
                "-" if r.loaded is None else str(r.loaded),
                "?" if r.tokens is None else _count(r.tokens),
            ]
            for r in other_rows
        ]
        lines = [title, INTRO, ""]
        lines += _table(header, body)
        skills, skill_tokens = _never(report, SKILL)
        plugins, plugin_tokens = _never(report, PLUGIN)
        lines += [
            "",
            (
                f"Never activated in the window: {plural(skills, 'skill')} ({_count(skill_tokens)} tokens per session), "
                f"{plural(plugins, 'plugin')} ({_count(plugin_tokens)} tokens per session)."
            ),
        ]
        if report.measured_sessions:
            lines.append(
                f"Measured: the skill listing attachment averaged {_count(report.measured_tokens)} tokens per session "
                f"over {plural(report.measured_sessions, 'session')} (report --fixed-context)."
            )
    if mcp_rows:
        lines += ["", *_mcp_lines(report, mcp_rows)] if lines else _mcp_lines(report, mcp_rows)
    notes = []
    if report.undated:
        notes.append(
            f"  {report.undated} {'activation has' if report.undated == 1 else 'activations have'} "
            "no usable timestamp, so the window kept them."
        )
    if report.mcp_undated:
        notes.append(
            f"  {report.mcp_undated} MCP {'record has' if report.mcp_undated == 1 else 'records have'} "
            "no usable timestamp, so the window kept them."
        )
    if report.mcp_bad_chars:
        notes.append(
            f"  {report.mcp_bad_chars} MCP tool {'definition' if report.mcp_bad_chars == 1 else 'definitions'} had a "
            "chars value that could not be read and was costed as 0."
        )
    notes += unreadable_notes(report.unreadable)
    unused = sum(mcp_status(r) == STATUS_UNUSED for r in mcp_rows)
    if report.unreadable and unused:
        notes.append(
            f"  {unused} MCP {'server' if unused == 1 else 'servers'} read as unused while capture lines were "
            "unreadable; a torn call line may hide a call."
        )
    if notes:
        lines += ["", "Notes", *notes]
    return "\n".join(lines)


def _table(header: list[str], rows: list[list[str]], left: tuple[int, ...] = (0, 1)) -> list[str]:
    """Columns in `left` are left-aligned, the others right-aligned."""
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    out = []
    for row in [header, *rows]:
        cells = [c.ljust(w) if i in left else c.rjust(w) for i, (c, w) in enumerate(zip(row, widths, strict=True))]
        out.append(("  " + "  ".join(cells)).rstrip())
    return out


def _json_row(r: Row) -> dict[str, Any]:
    if r.kind == MCP:
        return {
            "name": r.name,
            "kind": r.kind,
            "calls": r.activations,
            "failed_calls": r.failed,
            "sessions_called": r.sessions,
            "sessions_listed": r.loaded,
            "tokens_per_session": None if r.tokens is None else round(r.tokens, 1),
            "estimate": not r.measured,
            "deferred_tools": r.deferred,
            "status": mcp_status(r),
        }
    return {
        "name": r.name,
        "kind": r.kind,
        "activations": r.activations,
        "sessions_activated": r.sessions,
        "sessions_loaded": r.loaded,
        "tokens_per_session": None if r.tokens is None else round(r.tokens, 1),
        "estimate": True,
    }


def report_json(report: UnusedReport) -> dict[str, Any]:
    skills, skill_tokens = _never(report, SKILL)
    plugins, plugin_tokens = _never(report, PLUGIN)
    return {
        "window": {"since": report.since, "until": report.until},
        "cost_basis": COST_BASIS,
        "rows": [_json_row(r) for r in report.rows],
        "never_activated": {
            "skills": skills,
            "skill_tokens_per_session": round(skill_tokens, 1),
            "plugins": plugins,
            "plugin_tokens_per_session": round(plugin_tokens, 1),
        },
        "measured_listing": {
            "sessions": report.measured_sessions,
            "tokens_per_session": round(report.measured_tokens, 1),
        },
        "mcp_denominator_sessions": report.mcp_sessions,
        "mcp_min_sessions": MIN_SESSIONS,
        "undated_mcp_records": report.mcp_undated,
        "unreadable_mcp_chars": report.mcp_bad_chars,
        "undated_activations": report.undated,
        "unreadable_lines": report.unreadable,
    }
