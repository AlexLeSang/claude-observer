#!/usr/bin/env python3
"""The one command the usage-reflection skill runs: a bounded `agent_telemetry.py report` over this project's plugin capture.

    reflect_report.py <view> [--limit N] [--since T] [--until T] [--change-date D] [--capture PATH] [--json]

Run it from the project directory. It finds the project home the way the /observer pane does (the main checkout,
also from a linked worktree), reads only the usage-observer plugin's own capture for that home, runs one report
view from a fixed list and prints a `source:` line first so every number can be cited. It never passes
`--all-projects`, never starts the receiver and refuses any file that does not start with plugin records.

Exit codes: 0 report printed; 2 bad arguments (unknown view); 3 nothing usable to report on (Python older than 3.10,
no kanban board for `tickets`, no capture, not a plugin capture, or a project label that matched none of the
capture's sessions).
Any other code is the report's own.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import NoReturn

from capture_paths import project_home
from safe_name import one_line, positive_int, printable_text

__all__ = ["project_home"]  # re-exported: the lookup is shared with agent_telemetry

VIEWS = (
    "sessions",
    "subagents",
    "models",
    "tickets",
    "context",
    "fixed-context",
    "skills",
    "plugins",
    "digest",
    "prompts",
    "personas",
    "friction",
    "value",
)
# `personas` is the old name of `subagents`, kept so existing calls still run; it is run, and
# printed in the `view:` line, as `subagents`.
VIEW_ALIASES = {"personas": "subagents"}
# The views that take a date window (`--since`/`--until`, passed to the report as given); the others read no time.
WINDOWED_VIEWS = ("sessions", "subagents", "models", "tickets", "digest", "prompts", "personas")
# A window bound is ISO-8601 text: it starts with a digit, then ASCII letters, digits and `:.+-` and a space, at most this long. The report
# parses it; this only keeps what is handed on as an argument plain.
WINDOW_VALUE_MAX = 64
# The views that print one JSON document with `--json` (named fields, no column width; a long subagent, model or tool name is still cut at 64 characters): the report's own
# `--json` is passed on for these only, and any other view with `--json` is refused (exit 2).
JSON_VIEWS = ("plugins", "subagents", "personas", "skills", "sessions")
# The one view that takes `--change-date D` (a UTC date or timestamp the report splits its sessions on), passed to the report as given.
CHANGE_DATE_VIEWS = ("value",)
CHANGE_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}):(\d{2})Z)?", re.ASCII)
WINDOW_VALUE = re.compile(r"[0-9][0-9A-Za-z:.+ -]*", re.ASCII)
MIN_PYTHON = (3, 10)
DEFAULT_LIMIT = 5
DEFAULT_CAPTURE = "logs/agent-telemetry.mod.jsonl"
MARKER_RECORDS = 5
MARKER_BYTES = 64 * 1024
REPORT_TIMEOUT_S = 300
# The tickets view reads transcripts for as long as this, then prints the rows it has with a note of how far it got.
# It must end before REPORT_TIMEOUT_S, which kills the report and so prints nothing.
TICKETS_SCAN_BUDGET_S = 240
BOM = b"\xef\xbb\xbf"
ASCII_DIGITS = re.compile(r"[0-9]+")
FILTER_LINE = re.compile(r"^project filter: .* -- kept (\d+) by label, (\d+) by session; dropped (\d+)", re.MULTILINE)


class Refusal(Exception):  # noqa: N818 - not an error condition: the message is what the user sees
    """Nothing usable to report on: the runner prints the message and exits with `code`."""

    def __init__(self, message: str, code: int = 3) -> None:
        super().__init__(message)
        self.code = code


def rotated_files(capture: Path) -> list[Path]:
    """`<capture>.N` files (N only ASCII digits: `str.isdigit` also accepts `²`, which `int` rejects), oldest
    (highest N) first."""
    prefix = capture.name + "."
    try:
        names = [
            p
            for p in capture.parent.iterdir()
            if p.name.startswith(prefix) and ASCII_DIGITS.fullmatch(p.name[len(prefix) :])
        ]
    except OSError:
        return []
    return sorted(names, key=lambda p: int(p.name[len(prefix) :]), reverse=True)


def _read_head(path: Path) -> bytes | None:
    """Up to MARKER_BYTES of a regular file, or None if it is not one (or vanished). A FIFO is not opened blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        size = 0
        while size < MARKER_BYTES:
            chunk = os.read(fd, MARKER_BYTES - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def head_state(path: Path) -> str:
    """`plugin` when the file's first records are all plugin records, `empty` for a zero-byte regular file, else
    `other` (not a regular file, torn or oversized first line, bad UTF-8, a record that is not JSON, not an object
    or not `"source": "mod"`). Only complete (newline-terminated) lines inside the first 64 KiB count."""
    head = _read_head(path)
    if head is None:
        return "other"
    if not head:
        return "empty"
    head = head.removeprefix(BOM)
    *complete, _unfinished = head.split(b"\n")
    records = 0
    for raw in complete:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
            return "other"
        if not isinstance(record, dict) or record.get("source") != "mod":
            return "other"
        records += 1
        if records == MARKER_RECORDS:
            break
    return "plugin" if records else "other"


def resolve_capture(home: Path, capture_arg: str | None) -> tuple[Path, str]:
    """(path to pass as `--source`, text for the `source:` line). Raises Refusal unless the live capture, or the
    rotated files when it is absent or empty, are plugin captures."""
    named = capture_arg if capture_arg is not None else DEFAULT_CAPTURE
    capture = Path(named) if Path(named).is_absolute() else home / named
    shown = one_line(named)  # the one place the text for a `source:` line is made: both scripts print it as it is
    live = head_state(capture) if (capture.exists() or capture.is_symlink()) else "absent"
    rotated = [(path, head_state(path)) for path in rotated_files(capture)]
    states = [live, *(state for _, state in rotated)]
    if "other" in states:
        which = "the capture" if live == "other" else "a rotated capture file (.N)"
        # No path in the text: it holds the home directory, and the output goes on to a model.
        raise Refusal(
            f"{which} is not a usage-observer plugin capture (its first records must be plugin records with "
            f'"source": "mod"), so no report was run. Pass the plugin capture with --capture PATH.'
        )
    if "plugin" not in states:
        raise Refusal(
            "no plugin capture found (nor a rotated .N file). Run this from the project directory; "
            "if the usage-observer plugin's `capture` option was customised, pass that path with --capture PATH."
        )
    return capture, shown


def report_argv(
    view: str,
    capture: Path,
    limit: int,
    board: Path | None,
    since: str | None = None,
    until: str | None = None,
    as_json: bool = False,
    change_date: str | None = None,
) -> list[str]:
    """The exact command line of the report: one fixed view, never `--all-projects`."""
    argv = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve().parent / "agent_telemetry.py"),
        "report",
        f"--{view}",
        "--all-projects-if-unlabelled",
        "--source",
        str(capture),
        "--limit",
        str(limit),
    ]
    if since is not None:
        argv += ["--since", since]
    if until is not None:
        argv += ["--until", until]
    if change_date is not None:
        argv += ["--change-date", change_date]
    if board is not None:
        argv += ["--board", str(board), "--scan-seconds", str(TICKETS_SCAN_BUDGET_S)]
    if as_json:
        argv.append("--json")
    if view == "digest":
        argv += ["--out", "-"]  # to stdout: the runner never writes a file
    return argv


def label_filter_kept_nothing(report: str) -> bool:
    """Whether the report's filter line says the label kept nothing (a + b == 0) from a non-empty capture (c > 0)."""
    found = FILTER_LINE.search(report)
    if found is None:
        return False
    by_label, by_session, dropped = (int(group) for group in found.groups())
    return by_label + by_session == 0 and dropped > 0


class _Parser(argparse.ArgumentParser):
    """Every usage error (a missing view, a view that looks like an option) lists the allowed views."""

    def error(self, message: str) -> NoReturn:
        self.exit(2, f"{self.format_usage()}{self.prog}: error: {message}\nallowed views: {', '.join(VIEWS)}\n")


def window_bound(text: str) -> str:
    """An argparse `type=` for `--since` and `--until`: plain ISO-8601 characters only (WINDOW_VALUE, at most
    WINDOW_VALUE_MAX), so nothing odd is handed on as an argument. Whether it is a date is the report's call."""
    if len(text) > WINDOW_VALUE_MAX or WINDOW_VALUE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(
            f"must be an ISO-8601 date or timestamp of at most {WINDOW_VALUE_MAX} characters, such as 2026-10-01 "
            "or 2026-10-01T10:00:00Z"
        )
    return text


def change_date_text(text: str) -> str:
    """An argparse `type=` for `--change-date`: exactly what the report accepts (`YYYY-MM-DD` or
    `YYYY-MM-DDTHH:MM:SSZ`, ASCII digits, a real UTC date), so a trailing newline, full-width digits, a lowercase `t`,
    an impossible date or an escape never reaches the report. The text is not echoed back. The same rule as the
    report's `parse_change_date`, kept here so the runner stays stdlib-only; a test compares the two."""
    message = "must be a UTC date such as 2026-10-15 or a UTC timestamp such as 2026-10-15T10:00:00Z, nothing else"
    found = CHANGE_DATE.fullmatch(text)
    if found is None:
        raise argparse.ArgumentTypeError(message)
    year, month, day, hour, minute, second = (int(part or 0) for part in found.groups())
    try:
        datetime(year, month, day, hour, minute, second)
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    return text


def run(
    view: str,
    limit: int,
    capture_arg: str | None,
    cwd: Path,
    since: str | None = None,
    until: str | None = None,
    as_json: bool = False,
    change_date: str | None = None,
) -> int:
    home = project_home(cwd)
    board: Path | None = None
    if view == "tickets":
        if not (home / "kanban" / "tasks").is_dir():
            raise Refusal("this project has no kanban board (its tasks directory is missing from the project home)")
        board = home / "kanban"
    capture, shown = resolve_capture(home, capture_arg)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        ran = subprocess.run(
            report_argv(view, capture, limit, board, since, until, as_json, change_date),
            cwd=home,
            env=env,
            capture_output=True,
            timeout=REPORT_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"the {view} report did not finish within {REPORT_TIMEOUT_S} seconds", file=sys.stderr)
        return 1
    # What a view printed is read by the model next: nothing a terminal or a model could take for a command
    # gets through, whichever name or value the view failed to clean.
    out = printable_text(ran.stdout.decode("utf-8", errors="replace"))
    # With --json the report prints its `project filter:` line on stderr, not in the document.
    err = printable_text(ran.stderr.decode("utf-8", errors="replace"))
    if ran.returncode == 0 and (label_filter_kept_nothing(out) or label_filter_kept_nothing(err)):
        raise Refusal(
            "the project label matched none of this capture's sessions, so the report would be empty "
            "(the label in .claude/settings.json, or the transcripts the session fallback reads, do not match "
            f"{shown})"
        )
    sys.stdout.write(f"source: {shown} view: --{view}\n{out}")
    sys.stdout.flush()
    sys.stderr.write(err)
    return ran.returncode


def option_refusal(args: argparse.Namespace) -> str | None:
    """Why the view does not take an option that was given (the caller exits 2), or None."""
    for flag, bound in (("--since", args.since), ("--until", args.until)):
        if bound is not None and args.view not in WINDOWED_VIEWS:
            return f"the {args.view} view takes no {flag}; the views with a date window are {', '.join(WINDOWED_VIEWS)}"
    if args.change_date is not None and args.view not in CHANGE_DATE_VIEWS:
        return f"the {args.view} view takes no --change-date; the view with a change date is {', '.join(CHANGE_DATE_VIEWS)}"
    if args.json and args.view not in JSON_VIEWS:
        return f"the {args.view} view takes no --json; the views with a JSON form are {', '.join(JSON_VIEWS)}"
    return None


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < MIN_PYTHON:
        found = ".".join(str(part) for part in sys.version_info[:3])
        print(
            f"Python {found} is too old: the report needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer, "
            "so no report was run. Run this with `python`, or `py -3`, if that is 3.10 or newer.",
            file=sys.stderr,
        )
        return 3
    # No abbreviations: `--lim` and `--cap` would run, but the plugin's recording of the call reads only the full options.
    parser = _Parser(description="Run one bounded usage report over this project's plugin capture.", allow_abbrev=False)
    parser.add_argument("view", help="one of: " + ", ".join(VIEWS))
    parser.add_argument(
        "--limit", type=positive_int, default=DEFAULT_LIMIT, help=f"rows per list (default {DEFAULT_LIMIT})"
    )
    parser.add_argument(
        "--since", type=window_bound, help="only requests at or after this ISO-8601 date or time (a date is 00:00 UTC)"
    )
    parser.add_argument(
        "--until", type=window_bound, help="only requests at or before this ISO-8601 date or time (a date is 00:00 UTC)"
    )
    parser.add_argument(
        "--change-date",
        type=change_date_text,
        help="the value view only: compare sessions before and after this UTC date (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ)",
    )
    parser.add_argument("--capture", help="the plugin capture, relative to the project home or absolute")
    parser.add_argument(
        "--json",
        action="store_true",
        help=f"print one JSON document, for the views {', '.join(JSON_VIEWS)} only",
    )
    args = parser.parse_args(argv)
    if args.view not in VIEWS:
        print(f"unknown view {args.view!r}; allowed views: {', '.join(VIEWS)}", file=sys.stderr)
        return 2
    refused = option_refusal(args)
    if refused is not None:
        print(refused, file=sys.stderr)
        return 2
    try:
        return run(
            VIEW_ALIASES.get(args.view, args.view),
            args.limit,
            args.capture,
            Path.cwd(),
            args.since,
            args.until,
            args.json,
            args.change_date,
        )
    except Refusal as refusal:
        print(str(refusal), file=sys.stderr)
        return refusal.code


if __name__ == "__main__":
    raise SystemExit(main())
