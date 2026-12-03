#!/usr/bin/env python3
"""A per-project spend budget: the file `spend-budget.json`, its window maths, and the commands that set it.

    spend_budget.py set --amount N [--window day|week|month] [--capture PATH]
    spend_budget.py clear [--capture PATH]
    spend_budget.py [report] [--capture PATH]   one line per window: the spend against the budget, newest first
    spend_budget.py status [--capture PATH]     the current window's spend as one JSON line (what the mod reads)

The file sits in the directory of the project's capture, beside `alert-calibration.json`:
`{"v": 1, "amount": 50, "window": "week"}` (US dollars; the window defaults to week). It is read only when it is a
regular file of at most 64 KiB, not a link and not tracked by git (a cloned repository must not set your budget); any
other state means no budget, with no error. The mod's TypeScript reader (`plugin/hooks/spendBudget.ts`) answers the
same on one shared table of inputs (`plugin/tests/spendBudgetInputs.ts`).

Spend is the capture's `cost_usd` of `api_request` rows, each request once, in integer micro-dollars: a floor, as a
request with no recorded cost adds nothing. With no budget (or an amount too small to hold a micro-dollar) the report and
`status` print nothing and exit 0; a capture that cannot be read prints one fixed line and exits 1.

A window is `[start, next start)` in the machine's local time: the local midnight of the day, of the Monday on or
before it, or of the first of the month. Starts come from calendar dates, never from adding 24 hours or 7 days of
seconds, so a week across a daylight-saving change is 167 or 169 hours. An instant exactly on a start belongs to the
new window.

Exit codes: 0 done; 1 a refused or failed write, or a capture that cannot be read;
2 bad arguments; 3 Python older than 3.10.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import secrets
import stat
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import agent_tool_report as tr
import capture_exclude
from agent_usage_report import parse_timestamp
from capture_paths import project_home
from reflect_report import DEFAULT_CAPTURE, MIN_PYTHON
from safe_name import printable_text

if TYPE_CHECKING:
    from collections.abc import Iterable

BUDGET_FILE = "spend-budget.json"
MAX_BUDGET_BYTES = 64 * 1024
MAX_AMOUNT = 1e9
MAX_DEPTH = 16  # the file is one flat object: a deeper nesting is refused by both readers, not left to each parser
WINDOWS = ("day", "week", "month")
DEFAULT_WINDOW = "week"
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?", re.ASCII)
TRACKED_HINT = (
    f"{BUDGET_FILE} is tracked by git, so the budget ignores it "
    "(a cloned repository could set your budget): run `git rm --cached` on it, then set it again"
)
# git refuses a repository another user owns, so it cannot say whether the file is tracked: the budget is ignored to
# be safe (the reader fails closed the same way), and the cure is git's own `safe.directory`, not `git rm --cached`.
REFUSED_HINT = (
    f"git refuses this repository as owned by another user, so the budget would ignore {BUDGET_FILE} "
    "(git cannot say whether it is tracked): after checking who owns it, trust the repository with "
    "`git config --global --add safe.directory <repository path>`"
)
TIMEOUT_HINT = f"git did not answer in time, so it is not known whether {BUDGET_FILE} is tracked; run this again"
MIN_AMOUNT = Decimal("0.000001")  # one micro-dollar: a smaller amount reads back as no budget


@dataclass(frozen=True)
class Budget:
    amount: float
    window: str


def _reject_constant(name: str) -> NoReturn:
    """`NaN` and `Infinity` are not JSON: JavaScript's parser refuses them, so this one does too."""
    raise ValueError(name)


def too_deep(text: str) -> bool:
    """Whether `text` nests brackets deeper than MAX_DEPTH (outside strings): Python's parser gives up at a depth where
    JavaScript's does not, so the readers agree by refusing early (the TypeScript `tooDeep` is the same scan)."""
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif char in "]}":
            depth -= 1
    return False


def _object_of(raw: bytes) -> dict[str, Any] | None:
    """The JSON object `raw` holds, or None (too big, too deep, not JSON, not an object)."""
    if len(raw) > MAX_BUDGET_BYTES:
        return None
    # Invalid UTF-8 becomes U+FFFD, as the mod's text arrives: both readers then see the same characters.
    text = raw.decode("utf-8", errors="replace")
    # Each invalid sequence (a lone bad byte, or a cut-off character of up to 3 bytes) became one 3-byte U+FFFD, so the
    # decoded text can pass the cap in bytes while the raw bytes did not. The mod counts the decoded text, so the cap holds for both here: a file of at most 64 KiB whose text, read as
    # UTF-8 with replacement, is also at most 64 KiB.
    if len(text.encode("utf-8")) > MAX_BUDGET_BYTES or too_deep(text):
        return None
    try:
        # parse_int=float: an integer of more than 4300 digits in an unrelated key is a ValueError for Python's int()
        # and a number for JavaScript's parser; as a float it reads as inf, like JavaScript's, and `v` and `amount`
        # compare the same (an integer up to 1e9 is exact as a float).
        body = json.loads(text, parse_constant=_reject_constant, parse_int=float)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def parse_budget(raw: bytes) -> Budget | None:
    """The budget a file's bytes hold, or None for anything wrong (the TypeScript `parseBudget` answers the same)."""
    body = _object_of(raw)
    if body is None:
        return None
    version = body.get("v")
    if isinstance(version, bool) or not isinstance(version, (int, float)) or version != 1:  # 1.0 is 1 in JSON
        return None
    amount = body.get("amount")
    # NaN fails the comparison too; an int too big for a float compares exactly, so nothing here overflows
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount <= MAX_AMOUNT:
        return None
    window = body.get("window", DEFAULT_WINDOW)  # present and not a word (null, 7, "Week") is no budget
    if window not in WINDOWS:
        return None
    return Budget(float(amount), window)


def read_budget(capture: Path) -> Budget | None:
    """The budget file next to `capture`, or None when it is absent, not a regular file, a link, over 64 KiB, tracked
    by git, or not valid."""
    path = capture.parent / BUDGET_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        raw = os.read(fd, MAX_BUDGET_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    budget = parse_budget(raw)
    if budget is None or capture_exclude.is_tracked(path):
        return None
    return budget


@dataclass(frozen=True)
class Window:
    kind: str
    start_date: date  # the local date the window starts on
    start: float  # instants, seconds since the epoch
    end: float


def _instant(day: date, zone: tzinfo | None) -> float:
    """The instant of local midnight of `day`. At a daylight-saving gap the midnight does not exist and this is the
    instant the clock would have shown it (the first valid time after it); at an overlap the first occurrence."""
    midnight = datetime(day.year, day.month, day.day)
    return (midnight if zone is None else midnight.replace(tzinfo=zone)).timestamp()


def _first_day(day: date, kind: str) -> date:
    if kind == "day":
        return day
    if kind == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1)


def _next_day(first: date, kind: str) -> date:
    if kind == "day":
        return first + timedelta(days=1)
    if kind == "week":
        return first + timedelta(days=7)
    return date(first.year + (first.month == 12), first.month % 12 + 1, 1)


def window_of(moment: float, kind: str, zone: tzinfo | None = None) -> Window:
    """The window of `kind` holding the instant `moment` (seconds since the epoch) in `zone` (the machine's when None).
    Raises ValueError for an unknown kind or an instant the calendar cannot hold (NaN, out of range)."""
    if kind not in WINDOWS:
        raise ValueError(f"unknown window {kind!r}")
    try:
        first = _first_day(datetime.fromtimestamp(moment, zone).date(), kind)
        return Window(kind, first, _instant(first, zone), _instant(_next_day(first, kind), zone))
    except (OverflowError, OSError, ValueError) as error:  # NaN is a ValueError, a huge instant an OverflowError
        raise ValueError("instant out of range") from error


def previous_window(window: Window, zone: tzinfo | None = None) -> Window:
    """The window just before `window`."""
    return window_of(window.start - 1, window.kind, zone)


# ---- spend: the capture's cost figure, summed per window ---------------------------------------------------------

MICRO = 1_000_000
HISTORY = 4  # the current window and the three before it
WARN_PERCENT = 80
UNREADABLE_LINE = "spend budget: the capture cannot be read, so no spend is shown"


def micros_of(dollars: float) -> int:
    """Whole micro-dollars of a dollar figure."""
    return round(dollars * MICRO)


def dollars_text(micros: int) -> str:
    """`$12.35` for 12,345,000 micro-dollars: to the cent, rounded half up, in integers (no float rounding)."""
    cents = (micros + 5000) // 10_000
    return f"${cents // 100}.{cents % 100:02d}"


def budget_micros(budget: Budget) -> int | None:
    """The amount in micro-dollars, or None when it is too small to hold one (1e-9 reads as a valid amount and rounds
    to 0): a percentage of it cannot be taken, so such a budget is treated as no budget, never divided by."""
    amount = micros_of(budget.amount)
    return amount if amount > 0 else None


def percent_of(spend: int, amount: int) -> int:
    """`floor(spend / amount * 100)` in integers; `amount` is above 0."""
    return spend * 100 // amount


def alert_level(spend: int, amount: int) -> str:
    """`over` from 100% of the amount, `warn` from 80% and under 100%, else `none`: the edges are exact in integers."""
    if spend >= amount:
        return "over"
    return "warn" if spend * 100 >= WARN_PERCENT * amount else "none"


def _events(record: dict[str, Any]) -> list[tuple[str | None, dict[str, Any]]]:
    """(event name, attributes) of a capture row: the mod's own shape (`kind` otel) or the receiver's (`payload`)."""
    if record.get("kind") == "otel":
        attrs = record.get("attributes")
        name = record.get("event")
        if isinstance(attrs, dict):
            return [(name if isinstance(name, str) else attrs.get("event.name"), attrs)]
        return []
    return tr.iter_log_events(record.get("payload"))


def _id_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def read_spend(capture: Path) -> list[tuple[float, int]]:
    """(instant, micro-dollars) of every costed `api_request` row of the capture and its rotated files: a repeat of a
    (session, request id) is the mirrored copy and counts once; a row with no readable cost, or whose `ts` cannot be
    read, is left out. An absent capture is no spend. Raises OSError when the capture exists but cannot be read."""
    if capture.exists() and not capture.is_file():
        raise OSError(errno.EISDIR, "not a regular file")
    rows: list[tuple[float, int]] = []
    seen: set[tuple[str, str]] = set()
    for record in tr.capture_records(capture):
        raw_stamp = record.get("ts")
        stamp = parse_timestamp(raw_stamp) if isinstance(raw_stamp, str) else None
        for name, attrs in _events(record):
            cost = tr.as_cost(attrs.get("cost_usd")) if name == tr.API_REQUEST else None
            if cost is None or stamp is None:
                continue  # left out before the request id is taken: a later readable copy must still count
            key = _id_text(attrs.get("request_id")) or _id_text(attrs.get("client_request_id"))
            if key is not None:
                request = (_id_text(attrs.get("session.id")) or "", key)
                if request in seen:
                    continue
                seen.add(request)
            rows.append((stamp.timestamp(), micros_of(cost)))
    return rows


def spend_in(rows: Iterable[tuple[float, int]], window: Window) -> int:
    """Micro-dollars of the rows whose instant is in `[start, end)`."""
    return sum(cost for moment, cost in rows if window.start <= moment < window.end)


def window_line(window: Window, spend: int, amount: int) -> str:
    """`week 2026-11-23: $42.10 of $50.00 (84%)`, with ` OVER` from 100%."""
    line = (
        f"{window.kind} {window.start_date.isoformat()}: {dollars_text(spend)} of {dollars_text(amount)} "
        f"({percent_of(spend, amount)}%)"
    )
    return line + " OVER" if alert_level(spend, amount) == "over" else line


def report_lines(
    budget: Budget, rows: Iterable[tuple[float, int]], now: float, zone: tzinfo | None = None
) -> list[str]:
    """The report: one line for the current window and each of the three before it, newest first; none for an amount
    that holds no micro-dollar. Pure: it prints and reads nothing."""
    amount = budget_micros(budget)
    if amount is None:
        return []
    held = list(rows)
    window = window_of(now, budget.window, zone)
    lines = []
    for _ in range(HISTORY):
        lines.append(window_line(window, spend_in(held, window), amount))
        window = previous_window(window, zone)
    return lines


def status_line(
    budget: Budget, rows: Iterable[tuple[float, int]], now: float, zone: tzinfo | None = None
) -> str | None:
    """The one JSON line the mod reads: the window word, the amount and the spend so far in micro-dollars, and the
    window's start and end instants (seconds); None for an amount that holds no micro-dollar. Fixed keys, numbers and
    one word: no path and no id."""
    amount = budget_micros(budget)
    if amount is None:
        return None
    window = window_of(now, budget.window, zone)
    body = {
        "v": 1,
        "window": budget.window,
        "amount_micros": amount,
        "spend_micros": spend_in(rows, window),
        "start": window.start,
        "end": window.end,
    }
    return json.dumps(body)


def _amount_arg(text: str) -> float:
    """A plain decimal in dollars, from one micro-dollar to 1e9 (a 5000-digit run, a sign, an exponent or a non-ASCII digit
    is refused)."""
    if not _DECIMAL.fullmatch(text):
        raise argparse.ArgumentTypeError(f"must be a plain number of dollars, got {text[:40]!r}")
    if not MIN_AMOUNT <= Decimal(text) <= Decimal(10**9):
        raise argparse.ArgumentTypeError("must be at least 0.000001 and at most 1000000000")
    return float(text)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, f"{self.format_usage()}{self.prog}: error: {message}\n")


def _build_parser() -> _Parser:
    parser = _Parser(description="A per-project spend budget.", allow_abbrev=False)
    parser.add_argument("--capture", help="the plugin capture, relative to the project home or absolute")
    sub = parser.add_subparsers(dest="command", parser_class=_Parser)  # none given: the report
    sub.add_parser("report", help="the spend against the budget per window (the default)", allow_abbrev=False)
    sub.add_parser("status", help="the current window's spend as one JSON line", allow_abbrev=False)
    put = sub.add_parser("set", help="write the budget file", allow_abbrev=False)
    put.add_argument("--amount", type=_amount_arg, required=True, help="US dollars per window")
    put.add_argument("--window", choices=WINDOWS, default=DEFAULT_WINDOW)
    sub.add_parser("clear", help="remove the budget file", allow_abbrev=False)
    return parser


def _refusal(path: Path, tracked_check: bool = True) -> str | None:
    """Why `path` must not be written or removed: a link, a directory or other non-file, or a file git tracks."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        # any other failure of the lstat propagates: the caller reports it and writes nothing. An absent file can
        # still be listed in the index, and a repository git refuses would make the reader ignore it once written.
        return _git_refusal(path) if tracked_check else None
    if stat.S_ISLNK(info.st_mode):
        return "it is a symbolic link; remove the link and run this again"
    if not stat.S_ISREG(info.st_mode):
        return "it is not a regular file"
    return _git_refusal(path) if tracked_check else None


def _git_refusal(path: Path) -> str | None:
    """The reason git's answer about `path` forbids touching it, naming the right cure: `git rm --cached` for a
    tracked file, `safe.directory` for a repository git refuses. Anything but a plain "no" fails closed, as the reader
    does."""
    state = capture_exclude.tracked_state(path)
    if state == "refused":
        return REFUSED_HINT
    if state == "timeout":
        return TIMEOUT_HINT
    if state == "tracked":
        return TRACKED_HINT
    return None


def _number(value: float) -> int | float:
    return int(value) if value.is_integer() else value


def write_budget(capture: Path, amount: float, window: str) -> str:
    """Writes the file atomically and keeps it out of git; returns what was written. Raises OSError for a refusal or a
    failed write, leaving nothing behind."""
    target = capture.parent / BUDGET_FILE
    if reason := _refusal(target):
        raise OSError(errno.EPERM, reason)
    body = {"v": 1, "amount": _number(amount), "window": window}
    temp = capture.parent / f".{BUDGET_FILE}.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(temp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(target)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    if warning := capture_exclude.ensure_excluded(target, sidecars=False, what="spend budget"):
        print(printable_text(warning), file=sys.stderr)
    micros = micros_of(amount)  # the report's rounding: the same cents, half up, in integers
    shown = f"${micros // MICRO}.{micros % MICRO:06d}" if micros < 10_000 else dollars_text(micros)  # tiny: not $0.00
    return f"wrote {BUDGET_FILE}: {shown} per {window}"


def clear_budget(capture: Path) -> str:
    """Removes the file; returns what happened. Raises OSError for a link, a directory or a tracked file."""
    target = capture.parent / BUDGET_FILE
    if reason := _refusal(target):
        raise OSError(errno.EPERM, reason)
    try:
        target.unlink()
    except FileNotFoundError:
        return f"no {BUDGET_FILE}: nothing to clear"
    return f"removed {BUDGET_FILE}"


def _spend_output(capture: Path, command: str, now: float | None, zone: tzinfo | None) -> int:
    """Prints the report or the status; 0 with nothing printed when there is no budget."""
    budget = read_budget(capture)
    if budget is None:
        return 0
    try:
        rows = read_spend(capture)
        moment = time.time() if now is None else now
        if command == "status":
            line = status_line(budget, rows, moment, zone)
            lines = [] if line is None else [line]
        else:
            lines = report_lines(budget, rows, moment, zone)
    except (OSError, ValueError):  # an unreadable capture; an instant the calendar cannot hold
        print(UNREADABLE_LINE)
        return 1
    for line in lines:
        print(line)
    return 0


def main(argv: list[str] | None = None, now: float | None = None, zone: tzinfo | None = None) -> int:
    if sys.version_info < MIN_PYTHON:
        print("this needs Python 3.10 or newer.", file=sys.stderr)
        return 3
    args = _build_parser().parse_args(argv)
    named = args.capture if args.capture is not None else DEFAULT_CAPTURE
    capture = Path(named) if Path(named).is_absolute() else project_home(Path.cwd()) / named
    if args.command in (None, "report", "status"):
        return _spend_output(capture, args.command or "report", now, zone)
    try:
        if args.command == "set":
            print(write_budget(capture, args.amount, args.window))
        else:
            print(clear_budget(capture))
    except OSError as error:
        verb = "write" if args.command == "set" else "remove"
        print(f"cannot {verb} {BUDGET_FILE}: {printable_text(error.strerror or 'error')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
