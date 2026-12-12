#!/usr/bin/env python3
"""The rollup ledger: one row of names and counts per session, kept after the capture and transcripts are gone.

`agent-telemetry.rollup.jsonl` sits next to the capture (0600 in the 0700 directory, kept out of git like the
capture). A row holds ids, names, counts, integer micro-dollars and UTC stamps only: no prompt, path, command, error
text or identity attribute. Every name passes `ledger_name`.

Two writers, one per-record function (`fold_record`):

- The appender folds each batch it has just written into the open sums of its sessions (`fold_batch`), kept in the
  open sidecar `agent-telemetry.rollup.open.jsonl`. A `session_end` record marks its entry ended; the close then
  puts the row into the ledger first and drops the entry from the sidecar after. An entry silent for
  `OPEN_SESSION_GRACE_HOURS` is closed as `killed`. The step reads no capture file, runs under a deadline and never
  raises.
- `backfill` builds a row for every session still in the capture (rotated files and live) and in the project's
  transcripts, and upserts it.

A row replaces the stored row of its session when its rank `(requests, end_rank, last)` is not lower, so running a
writer twice changes nothing and a fuller row is never overwritten by a thinner one. Session rows of a UTC week that
closed (`COLLAPSE_AFTER_DAYS` after the week) are folded into `kind: "week"` buckets of exact sums, never averages.

The sidecar write comes first and is never skipped: it is bounded (`MAX_OPEN` entries) and runs even past the
deadline. The close is the costly step (it reads and parses the whole ledger, then appends the new sessions when a held
lock and the file's shape allow it, else rewrites it whole; without flock it always rewrites) and is started only when the
ledger's size says it fits the time left (`STORE_SECONDS_PER_MIB`); otherwise it is deferred: the ended or silent
entries stay in the sidecar and the next fold of any session of the project finishes the store, so the final flush
(a short budget, carrying the `session_end`) keeps its batch. A lock another writer holds past the wait (or time gone
before or once it is held, a budget of 0 included) does not drop the batch either: it is appended to the spool `<ledger>.spool` (the batch's records, as
the capture holds them, one JSON line per batch under a short flock of the spool file) and the next fold of any session
of the project folds it first. The open sidecar records the id of each spool batch it folded, so a fold that ended
between the sidecar write and the spool clear never folds a batch twice. A full spool (`MAX_SPOOL_BYTES`) or an over-big
batch (`MAX_SPOOL_BATCH`) is the one case left that drops a batch (`rollup skipped: out of time`). A part that arrives for an entry already ended
(a resume, or a record after the end in one batch) folds into that same entry, which stays ended; the one row then holds
both runs. Over `MAX_OPEN` entries the most silent open ones are dropped first, then the most silent pending closes. A
rewrite keeps the ledger lines it cannot read as they were; the open entries it cannot read are dropped and counted in
the returned line.

A row may carry `project`: the first valid `project` label (`project_label`) an OTel event of the session named. A session
that never named one, a row written before the field, and a transcript-only session (the transcript directory does not
hold the label) have no field and read as unlabelled. The field is optional and additive, so `LEDGER_SCHEMA` stays 1.
A backfill by a previous plugin version drops the project label from each row it rebuilds from the capture; the
next backfill of a newer version restores it for the sessions the capture still holds.

A row may carry `model_effort`: per `model|effort` pair the loop iterations (main loop and subagents, no side request),
`output` tokens, `cost_micro`, the iterations with no cost (`uncosted`) and the `stops` (stop reason to count) of native
`step` records (a reason outside `STOPS` counts under `?`). A step adds a stop reason only, never an iteration (whether a prompt's steps duplicate its events cannot
be told per batch), so a plugin-only session has stops and no iterations. A session with no loop request and no stop
reason writes no field; a transcript-only session has none. Optional and additive like `project`: an old row or open
entry without it reads and folds.

Decided: `iterations` counts main-loop `api_request` events only (a native step record cannot be folded per batch);
`requests` is the main loop plus side requests, a subagent's requests go to `subagents[type].requests`; compactions
come from native records when the session has any, else from events; an `agent_spawn` is counted once per spawned
id, through the same `seen` window as requests; the writer takes a non-blocking flock on `<ledger>.lock`, polled
until the deadline.

Every count of an open entry stops at `INT_CAP` (a capped count reads "at least this many"): a sum past it would
make the reader drop the whole entry. The backfill exits 1 when it wrote nothing (an absent capture included),
else 0.

    python3 scripts/rollup_ledger.py backfill [--capture PATH] [--project-dir PATH] [--dry-run]
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import errno
import functools
import hashlib
import json
import math
import os
import re
import secrets
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_telemetry as at
import capture_exclude
import capture_paths
import otlp_values as ov
from regular_file import open_regular_fd
from safe_name import clean_name_or, subagent_label

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    import transcript_iterator as ti

try:
    import fcntl

    _HAS_FLOCK = True
except ImportError:  # pragma: no cover - Windows
    _HAS_FLOCK = False

LEDGER_SCHEMA = 1
LEDGER_FILE = capture_exclude.LEDGER_FILES[0].decode()
OPEN_FILE = capture_exclude.LEDGER_FILES[1].decode()
LOCK_SUFFIX = capture_exclude.LEDGER_SIDECARS[0].decode()
WRITING_SUFFIX = capture_exclude.LEDGER_SIDECARS[1].decode()
SPOOL_SUFFIX = capture_exclude.LEDGER_SIDECARS[2].decode()
MAX_SPOOL_BYTES = 4 * 1024 * 1024  # the spool of batches a busy lock kept back; a fuller one drops the new batch
MAX_SPOOL_BATCH = 1024 * 1024
SPOOL_WAIT_SECONDS = 0.05  # how long a spool lock (held for one append or one read) is waited for
MAX_APPLIED = 256  # spool batch ids the open sidecar remembers having folded
MAX_LEDGER_BYTES = 64 * 1024 * 1024
# 200 entries (`MAX_OPEN`) of the largest shape the fold can write (64 names of at most `MAX_NAME_BYTES` written bytes
# in every map, 64 pairs of eight stop names, a full `seen` window) are about 84 KB each, 16.8 MB in all, whatever the
# characters of the names (measured with ASCII, 2-byte-escape, 6-byte-escape and 12-byte-escape names): the read cap
# sits at 24 MiB, half as much again, or the writer could fill a file it can never read.
MAX_OPEN_BYTES = 24 * 1024 * 1024
# Seconds to parse, collapse and rewrite one MiB of ledger (kept at about twice the measured 0.10 to 0.14 s on ledgers
# of 1000 to 10000 rows): a close whose ledger will not fit the time left is deferred, not started. The parse alone
# (`_parse_lines`, measured at 0.14 to 0.19 s on the same sizes, 0.2 kept) is the part an append pays; the rest of
# `STORE_SECONDS_PER_MIB` (collapse, serialize, write: measured at about 0.03) is checked again before a rewrite.
STORE_SECONDS_PER_MIB = 0.25
APPEND_SECONDS_PER_MIB = 0.2
COLLAPSE_AFTER_DAYS = 365
OPEN_SESSION_GRACE_HOURS = 6
MAX_OPEN = 200
# Seconds kept back from the deadline when the unread spool is read for the later parts of a cut fold.
OVERFLOW_READ_MARGIN = 0.05
MAX_CLOSE_PER_CALL = 20
SEEN_IDS = 2000
SEEN_TOKEN_CHARS = 12
MAX_KEYS = 64  # distinct names per map of one row; more go under "?", so a hostile capture cannot grow a row
MAX_SESSION_CHARS = 128
RATE_DAYS = 7
SOURCES = ("otel", "plugin", "transcript", "ledger")
END_RANK = {"open": 0, "killed": 1, "ended": 2}
UNKNOWN = "?"
MAX_NAME_BYTES = 64  # a name as written (escaped): at most this, whatever its characters
MAIN = "main"
HIST_BOUNDS: dict[str, tuple[int, ...]] = {
    "cost_micro": (10000, 100000, 1000000, 5000000, 10000000, 25000000, 50000000, 100000000),
    "tokens": (10000, 100000, 1000000, 5000000, 10000000, 50000000, 100000000),
    "requests": (10, 50, 100, 500, 1000, 5000),
    "iterations": (10, 50, 100, 500, 1000, 5000),
    "peak_context": (50000, 100000, 200000, 500000, 1000000),
}
TOKEN_KEYS = ("fresh", "output", "cache_read", "cache_creation")
MAIN_SOURCES = ("repl_main_thread", "sdk")
AGENT_SOURCE_PREFIX = "agent:"
API_REQUEST = "api_request"
API_ERROR = "api_error"
TOOL_RESULT = "tool_result"
COMPACTION = "compaction"
# The stop reasons of a native step (`excerpt_project.STOPS`, equal by test; no import keeps the appender chain short).
STOPS = frozenset(
    {"end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal", "model_context_window_exceeded"}
)
_NAME_REFUSED = re.compile(r"[/\\@|\s\x00-\x1f\x7f-\x9f]")
_PLAIN_NAME = re.compile(
    r"[\x21\x23-\x7e]{1,64}"
)  # printable ASCII, no space and no `"` (2 bytes written): `clean_name` keeps it as it is
_SESSION_ID = re.compile(rf"[A-Za-z0-9._:-]{{1,{MAX_SESSION_CHARS}}}")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_WEEK = re.compile(r"\d{4}-\d{2}-\d{2}")


def ledger_path(capture: Path) -> Path:
    return capture.parent / LEDGER_FILE


def open_path(capture: Path) -> Path:
    return capture.parent / OPEN_FILE


# --- names, stamps, ids ------------------------------------------------------------------------------------------


def ledger_name(value: object) -> str:
    """A model, effort, subagent, plugin or failure-kind name as the ledger stores it: `safe_name.clean_name_or`,
    then the fixed `?` when the result holds `/`, `\\`, `@`, `|`, whitespace or a control character (a path, an
    address, a command, a key separator)."""
    name = clean_name_or(value, UNKNOWN)
    if _NAME_REFUSED.search(name):
        return UNKNOWN
    cut = _encoded_prefix(name)
    # A cut can leave a dangling joiner or half a flag, which `clean_name_or` trims: clean again, so the stored name is
    # a fixed point (a name `ledger_name` changes again would fail `is_ledger_name` and drop its whole open entry).
    return cut if cut == name else clean_name_or(cut, UNKNOWN)


def _encoded_prefix(name: str) -> str:
    """`name` cut to the longest prefix that is at most `MAX_NAME_BYTES` as the ledger writes it (`ensure_ascii`: a
    non-ASCII character is a 6-byte escape, 12 outside the basic plane, and a `"` is 2), so the size of a row or an
    open entry does not depend on the characters of its names."""
    if _PLAIN_NAME.fullmatch(name):
        return name
    used = 0
    for index, char in enumerate(name):
        used += len(json.dumps(char)) - 2
        if used > MAX_NAME_BYTES:
            return name[:index]
    return name


def is_ledger_name(name: str) -> bool:
    """Whether `ledger_name(name) == name`. Plain printable ASCII is decided by a pattern: the full rule costs about
    half a millisecond a name, and 200 hostile entries hold some 90000 names, which would hold a fold for a minute."""
    if _PLAIN_NAME.fullmatch(name):
        return not _NAME_REFUSED.search(name)
    return ledger_name(name) == name


def plugin_name(value: object) -> str:
    """A plugin id `name@source` as its `name`, through `ledger_name`. The split is at the last `@`, so a name part
    that itself holds `@` (an address) keeps it and becomes `?`; a first-`@` split would store the address's local
    part."""
    return ledger_name(value.rsplit("@", 1)[0] if isinstance(value, str) else value)


def session_id(value: object) -> str | None:
    """An opaque session id as the capture holds it (letters, digits, `.`, `_`, `:` and `-`, at most 128), else
    None: anything else is not an id the ledger keys on."""
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None


def stamp(value: object) -> str | None:
    """An ISO-8601 instant as `YYYY-MM-DDTHH:MM:SSZ` in UTC, or None. A stamp with no zone is UTC."""
    if not isinstance(value, str) or not value or len(value) > 64 or not value.isascii():
        return None
    try:
        when = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    try:
        return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, ValueError):
        return None


def _epoch(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def iso_of(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _count(value: object) -> int:
    number = ov.as_number(value)
    return 0 if number is None else int(number)


def _micro(cost: float | None) -> int:
    return 0 if cost is None else round(cost * 1e6)


def seen_token(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:SEEN_TOKEN_CHARS]


# --- the open entry and the per-record function ------------------------------------------------------------------


def new_entry(session: str) -> dict[str, Any]:
    """The open sums of one session: the fields of a session row plus `acc`, the parts the close combines."""
    return {
        "session": session,
        "first": None,
        "last": None,
        "requests": 0,
        "iterations": 0,
        "sub_iterations": 0,
        "side_requests": 0,
        "uncosted": 0,
        "cost_micro": 0,
        "side_cost_micro": 0,
        "sub_cost_micro": 0,
        "tokens": dict.fromkeys(TOKEN_KEYS, 0),
        "models": {},
        "efforts": {},
        "by_model_effort": {},
        "peak_context": None,
        "failed_calls": {},
        "subagents": {},
        "plugins": [],
        "acc": {"native_main": 0, "native_sub": 0, "event_main": 0, "event_sub": 0, "ended": False, "origins": {}},
    }


class Seen:
    """The once-per-key rule of a costed request: the build keeps every key, an open entry its newest `SEEN_IDS`
    tokens (`WindowSeen`)."""

    def __init__(self) -> None:
        self._keys: set[str] = set()

    def first(self, token: str) -> bool:
        """Whether `token` is new; it is kept either way."""
        if token in self._keys:
            return False
        self._keys.add(token)
        return True


class WindowSeen(Seen):
    """The newest `SEEN_IDS` tokens as one string of fixed-width tokens, oldest first."""

    def __init__(self, text: str) -> None:
        super().__init__()
        width = SEEN_TOKEN_CHARS
        self.tokens = [text[i : i + width] for i in range(0, len(text) - width + 1, width)][-SEEN_IDS:]
        self._keys = set(self.tokens)

    def first(self, token: str) -> bool:
        if token in self._keys:
            return False
        self.tokens.append(token)
        self._keys.add(token)
        if len(self.tokens) > SEEN_IDS:
            gone = self.tokens.pop(0)
            if gone not in self.tokens:
                self._keys.discard(gone)
        return True

    def text(self) -> str:
        return "".join(self.tokens)


def _bump(counts: dict[str, Any], name: str, by: int = 1) -> None:
    if name not in counts and len(counts) >= MAX_KEYS:
        name = UNKNOWN
    counts[name] = min(INT_CAP, counts.get(name, 0) + by)


def _add(counts: dict[str, Any], name: str, by: int) -> None:
    """Add `by` to a count of the open sums, held at `INT_CAP`: a sum past it would make the reader drop the whole
    entry, so a capped count reads "at least this many" instead."""
    counts[name] = min(INT_CAP, counts[name] + by)


def _slot(table: dict[str, Any], name: str, empty: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    if name not in table and len(table) >= MAX_KEYS:
        # a `model|effort` key keeps its `|`: every reader splits it, and the shape check refuses a key without one
        name = f"{UNKNOWN}|{UNKNOWN}" if "|" in name else UNKNOWN
    slot: dict[str, Any] = table.setdefault(name, empty())
    return slot


def _pair_slot(entry: dict[str, Any], model: str, effort: str) -> dict[str, Any]:
    """The `model_effort` slot of a pair; the map is created on first use, so an entry from before the field folds."""
    return _slot(
        entry.setdefault("model_effort", {}),
        f"{model}|{effort}",
        lambda: {"iterations": 0, "output": 0, "cost_micro": 0, "uncosted": 0, "stops": {}},
    )


def _origin(entry: dict[str, Any], group: str, origin: str) -> None:
    entry["acc"]["origins"].setdefault(group, origin)


def _stamp_of(entry: dict[str, Any], when: str | None) -> None:
    if when is None:
        return
    entry["first"] = when if entry["first"] is None else min(entry["first"], when)
    entry["last"] = when if entry["last"] is None else max(entry["last"], when)


def _fold_request(entry: dict[str, Any], attrs: dict[str, Any], seen: Seen) -> None:
    cost = ov.as_cost(attrs.get("cost_usd"))
    key = next((v for v in (attrs.get("request_id"), attrs.get("client_request_id")) if isinstance(v, str) and v), None)
    if key is not None and cost is not None and not seen.first(seen_token(key)):
        return  # the mirrored or repeated copy of a request already counted
    tokens = [_count(attrs.get(k)) for k in ov.API_TOKEN_KEYS]
    total = sum(tokens)
    micro = _micro(cost)
    raw_source = attrs.get("query_source")
    source = raw_source if isinstance(raw_source, str) else ""
    sub = source.startswith(AGENT_SOURCE_PREFIX)
    loop = sub or source in MAIN_SOURCES
    model = ledger_name(attrs.get("model"))
    effort = ledger_name(attrs.get("effort"))
    for name, value in zip(TOKEN_KEYS, tokens, strict=True):
        _add(entry["tokens"], name, value)
    _add(entry, "cost_micro", micro)
    _add(entry, "uncosted", cost is None)
    if loop:
        _bump(entry["models"], model)
        if attrs.get("effort") is not None:
            _bump(entry["efforts"], effort)
        pair = _pair_slot(entry, model, effort)
        _add(pair, "iterations", 1)
        _add(pair, "output", tokens[TOKEN_KEYS.index("output")])
        _add(pair, "cost_micro", micro)
        _add(pair, "uncosted", cost is None)
    if sub:
        _add(entry, "sub_iterations", 1)
        _add(entry, "sub_cost_micro", micro)
        kind = ledger_name(subagent_label(attrs.get("agent.name"), source.rsplit(":", 1)[-1] or UNKNOWN))
        slot = _slot(entry["subagents"], kind, lambda: {"spawns": 0, "requests": 0, "cost_micro": 0, "tokens": 0})
        _add(slot, "requests", 1)
        _add(slot, "cost_micro", micro)
        _add(slot, "tokens", total)
        _origin(entry, "subagents", "otel")
    else:
        _add(entry, "requests", 1)
        if loop:
            _add(entry, "iterations", 1)
        else:
            _add(entry, "side_requests", 1)
            _add(entry, "side_cost_micro", micro)
        slot = _slot(
            entry["by_model_effort"], f"{model}|{effort}", lambda: {"requests": 0, "cost_micro": 0, "tokens": 0}
        )
        _add(slot, "requests", 1)
        _add(slot, "cost_micro", micro)
        _add(slot, "tokens", total)
    for group in ("cost", "tokens", "cache", "models", "iterations"):
        _origin(entry, group, "otel")


def project_label(value: object) -> str | None:
    """A `project` attribute as the ledger stores it, or None: the label rules of `agent_telemetry.valid_label`
    (letters, digits, `.`, `_`, `-`, 1 to 64), on a string or a whole number as `ProjectFilter.keep` reads it. Any other
    text (a path, a newline, an escape, a huge string) is no label: it is never stored and never printed."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value) if isinstance(value, int) and abs(value) < 10**18 else value
    return text if isinstance(text, str) and at.valid_label(text) else None


def _fold_event(entry: dict[str, Any], name: str | None, attrs: dict[str, Any], seen: Seen) -> None:
    _stamp_of(entry, stamp(attrs.get("event.timestamp")))
    if "project" not in entry and (label := project_label(attrs.get("project"))) is not None:
        entry["project"] = label  # the first valid label of the session wins; an unlabelled session writes no field
    if name == API_REQUEST:
        _fold_request(entry, attrs, seen)
    elif name == API_ERROR or (name == TOOL_RESULT and str(attrs.get("success")).lower() != "true"):
        _bump(entry["failed_calls"], ledger_name(attrs.get("error_type")))
        _origin(entry, "failures", "otel")
    elif name == COMPACTION and str(attrs.get("success")).lower() != "false":
        _add(entry["acc"], "event_sub" if attrs.get("agent.name") else "event_main", 1)
        _origin(entry, "compactions", "otel")


def _fold_native(entry: dict[str, Any], record: dict[str, Any], seen: Seen) -> None:
    kind = record.get("kind")
    _stamp_of(entry, stamp(record.get("ts")))
    if kind == "session_end":
        entry["acc"]["ended"] = True
    elif kind == "step" and isinstance(record.get("stop"), str) and record["stop"]:
        pair = _pair_slot(entry, ledger_name(record.get("model")), ledger_name(record.get("effort")))
        stop = record["stop"]
        _bump(pair["stops"], stop if stop in STOPS else UNKNOWN)  # a stop is one of eight names: no free text
    elif kind == "compaction" and record.get("skip") is None:
        _add(entry["acc"], "native_sub" if record.get("agent") else "native_main", 1)
        _origin(entry, "compactions", "plugin")
    elif kind == "measure" and (tokens := ov.as_number(record.get("context_tokens"))) is not None:
        entry["peak_context"] = max(entry["peak_context"] or 0, int(tokens))
        _origin(entry, "context", "plugin")
    elif kind == "plugin_set" and isinstance(record.get("enabled"), list):
        names = {plugin_name(item) for item in record["enabled"][: MAX_KEYS * 4]}
        entry["plugins"] = sorted(set(entry["plugins"]) | names)[:MAX_KEYS]
        _origin(entry, "plugins", "plugin")
    elif kind == "agent_spawn":
        spawned = record.get("spawned")
        if isinstance(spawned, str) and spawned and not seen.first(seen_token("spawn\0" + spawned)):
            return
        # the same label as the requests of the agent (`_fold_request`), so a custom agent named `main` has one slot
        kind_name = ledger_name(subagent_label(record.get("subagent_type"), UNKNOWN))
        slot = _slot(entry["subagents"], kind_name, lambda: {"spawns": 0, "requests": 0, "cost_micro": 0, "tokens": 0})
        _add(slot, "spawns", 1)
        _origin(entry, "subagents", "plugin")


def record_items(record: dict[str, Any]) -> Iterator[tuple[str, Callable[[dict[str, Any], Seen], None]]]:
    """(session id, fold of one part) for every part of a capture record: each OTel log event of a wrapped record,
    else the native record itself. A part with no usable session id is left out."""
    payload = record.get("payload")
    if payload is not None:
        for name, attrs in ov.iter_log_events(payload):
            session = session_id(attrs.get("session.id"))
            if session is not None:
                yield session, functools.partial(_event_fold, name=name, attrs=attrs)
        return
    session = session_id(record.get("session"))
    if session is not None:
        yield session, functools.partial(_native_fold, record=record)


def _event_fold(entry: dict[str, Any], seen: Seen, *, name: str | None, attrs: dict[str, Any]) -> None:
    _fold_event(entry, name, attrs, seen)


def _native_fold(entry: dict[str, Any], seen: Seen, *, record: dict[str, Any]) -> None:
    _fold_native(entry, record, seen)


def is_session_end(record: dict[str, Any]) -> bool:
    return record.get("kind") == "session_end" and record.get("payload") is None


@functools.lru_cache(maxsize=1)
def plugin_version() -> str:
    """The version in the plugin manifest, through `ledger_name`; `?` when it cannot be read."""
    manifest = Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8")[: 1 << 16])
    except (OSError, ValueError):
        return UNKNOWN
    return ledger_name(data.get("version")) if isinstance(data, dict) else UNKNOWN


def end_of(entry: dict[str, Any], newest: float) -> str:
    """`ended` with a `session_end`, else `killed` when the newest record is more than the grace older than
    `newest` (or has no stamp), else `open`."""
    if entry["acc"]["ended"]:
        return "ended"
    last = entry["last"]
    if last is None or newest - _epoch(last) > OPEN_SESSION_GRACE_HOURS * 3600:
        return "killed"
    return "open"


def finish_row(entry: dict[str, Any], end: str) -> dict[str, Any]:
    """The session row of an entry: compactions chosen as `select_compactions` does (native records when the loop has
    any, else events), `acc`, `seen` and `open_since` dropped."""
    acc = entry["acc"]
    row = {key: value for key, value in entry.items() if key not in ("acc", "seen", "open_since")}
    row["compactions"] = acc["native_main"] or acc["event_main"]
    row["subagent_compactions"] = acc["native_sub"] or acc["event_sub"]
    row["sources"] = dict(sorted(acc["origins"].items()))
    row.update({"v": LEDGER_SCHEMA, "reader": plugin_version(), "kind": "session", "end": end})
    copy: dict[str, Any] = json.loads(row_bytes(row))  # a fresh copy, in the stored shape
    return copy


def row_bytes(row: dict[str, Any]) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


# --- the upsert rule and the weekly buckets ----------------------------------------------------------------------


def rank(row: dict[str, Any]) -> tuple[int, int, tuple[int, str]]:
    last = row.get("last")
    return (row["requests"], END_RANK.get(row.get("end", ""), -1), (0, "") if not isinstance(last, str) else (1, last))


def upsert_session(rows: list[dict[str, Any]], new: dict[str, Any]) -> list[dict[str, Any]]:
    """`rows` with `new` merged by its session id: it replaces the stored row when its rank is not lower, else the
    stored row stays. Pure: the input list is not changed."""
    out = list(rows)
    for index, row in enumerate(out):
        if row.get("kind") == "session" and row.get("session") == new["session"]:
            winner, other = (new, row) if rank(new) >= rank(row) else (row, new)
            if "project" not in winner and project_label(other.get("project")) is not None:
                winner = {**winner, "project": other["project"]}  # the label survives whichever row wins
            out[index] = winner
            return out
    out.append(new)
    return out


def week_of(last: str) -> str:
    """The UTC Monday (`YYYY-MM-DD`) of the ISO week holding `last`."""
    day = datetime.strptime(last[:10], "%Y-%m-%d").date()
    return (day - timedelta(days=day.weekday())).isoformat()


def week_closed(week: str, now: float) -> bool:
    start = datetime.strptime(week, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    return start + (7 + COLLAPSE_AFTER_DAYS) * 86400 <= now


def row_week_closed(row: dict[str, Any], now: float) -> bool:
    last = row.get("last")
    return isinstance(last, str) and week_closed(week_of(last), now)


def _hist_cell(metric: str, value: int) -> int:
    bounds = HIST_BOUNDS[metric]
    return next((i for i, bound in enumerate(bounds) if value <= bound), len(bounds))


def metric_add(metric: dict[str, Any] | None, name: str, value: int) -> dict[str, Any]:
    """`metric` (or an empty one) with one more value: exact integer sums, `sumsq` as a decimal string."""
    if metric is None:
        metric = {
            "n": 0,
            "sum": 0,
            "sumsq": "0",
            "min": value,
            "max": value,
            "hist": [0] * (len(HIST_BOUNDS[name]) + 1),
        }
    hist = list(metric["hist"])
    hist[_hist_cell(name, value)] += 1
    return {
        "n": metric["n"] + 1,
        "sum": metric["sum"] + value,
        "sumsq": str(int(metric["sumsq"]) + value * value),
        "min": min(metric["min"], value),
        "max": max(metric["max"], value),
        "hist": hist,
    }


def metric_merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    return {
        "n": a["n"] + b["n"],
        "sum": a["sum"] + b["sum"],
        "sumsq": str(int(a["sumsq"]) + int(b["sumsq"])),
        "min": min(a["min"], b["min"]),
        "max": max(a["max"], b["max"]),
        "hist": [x + y for x, y in zip(a["hist"], b["hist"], strict=True)],
    }


def variance_parts(metric: dict[str, Any]) -> tuple[int, int]:
    """The population variance as (numerator, denominator): `(n * sumsq - sum^2) / n^2`, in integers."""
    n = metric["n"]
    return n * int(metric["sumsq"]) - metric["sum"] * metric["sum"], n * n


BUCKET_KEY = ("week", "model", "effort", "subagent_type", "plugin_set")


def bucket_key(bucket: dict[str, Any]) -> tuple[str, ...]:
    return tuple(bucket[k] for k in BUCKET_KEY)


def merge_buckets(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Two buckets of one key as one: counts and sums added, `min` and `max` taken, exact and order-free."""
    if bucket_key(a) != bucket_key(b):
        raise ValueError("buckets of different keys")
    metrics = dict(a["metrics"])
    for name, metric in b["metrics"].items():
        metrics[name] = metric_merge(metrics[name], metric) if name in metrics else metric
    return {
        **a,
        "sessions": a["sessions"] + b["sessions"],
        "killed": a["killed"] + b["killed"],
        "origins": sorted(set(a["origins"]) | set(b["origins"])),
        "metrics": dict(sorted(metrics.items())),
    }


def _empty_bucket(key: tuple[str, ...], row: dict[str, Any]) -> dict[str, Any]:
    return {
        **dict(zip(BUCKET_KEY, key, strict=True)),
        "v": LEDGER_SCHEMA,
        "reader": plugin_version(),
        "kind": "week",
        "sessions": 1,
        "killed": int(row.get("end") == "killed"),
        "origins": sorted({v for v in (row.get("sources") or {}).values() if isinstance(v, str)}),
        "metrics": {},
    }


def session_buckets(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The buckets one closed-week session row feeds, from its stored fields only."""
    week = week_of(row["last"])
    # every name of a bucket key goes through the name rule again: a stored row is read back from disk
    plugin_set = "+".join(ledger_name(name) for name in row.get("plugins") or [])
    slices = _merged_parts(
        ((ledger_name(model), ledger_name(effort)), part)
        for name, part in (row.get("by_model_effort") or {}).items()
        for model, effort in [name.split("|", 1)]
    )
    if not slices:
        total = sum((row.get("tokens") or {}).values())
        cost = max(0, row.get("cost_micro", 0) - row.get("sub_cost_micro", 0))
        slices = {(UNKNOWN, UNKNOWN): {"requests": row["requests"], "cost_micro": cost, "tokens": total}}
    top = min(slices, key=lambda k: (-slices[k]["requests"], k))
    out: list[dict[str, Any]] = []
    for (model, effort), values in sorted(slices.items()):
        bucket = _empty_bucket((week, model, effort, MAIN, plugin_set), row)
        if (model, effort) == top:
            values["iterations"] = row.get("iterations", 0)
            if isinstance(row.get("peak_context"), int):
                values["peak_context"] = row["peak_context"]
        bucket["metrics"] = {m: metric_add(None, m, v) for m, v in sorted(values.items())}
        out.append(bucket)
    kinds = _merged_parts(((ledger_name(kind),), part) for kind, part in (row.get("subagents") or {}).items())
    for (kind,), values in sorted(kinds.items()):
        bucket = _empty_bucket((week, UNKNOWN, UNKNOWN, kind, plugin_set), row)
        bucket["metrics"] = {m: metric_add(None, m, v) for m, v in sorted(values.items())}
        out.append(bucket)
    return out


def _merged_parts(parts: Iterable[tuple[tuple[str, ...], dict[str, Any]]]) -> dict[tuple[str, ...], dict[str, int]]:
    """The `requests`, `cost_micro` and `tokens` of each part, added up by key: two stored names the name rule maps to
    one key (both `?`) feed one bucket of the session, never two."""
    out: dict[tuple[str, ...], dict[str, int]] = {}
    for key, part in parts:
        values = out.setdefault(key, dict.fromkeys(_SLICE_KEYS, 0))
        for name in _SLICE_KEYS:
            values[name] += part[name]
    return out


def collapse(rows: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """`rows` with every session row of a closed week folded into its week's buckets (whole weeks only: the test is
    per week, so a week is never folded in part), in a stable order: buckets by key, then sessions by `last`."""
    buckets: dict[tuple[str, ...], dict[str, Any]] = {}
    sessions: list[dict[str, Any]] = []
    for row in rows:
        if row.get("kind") == "week":
            key = bucket_key(row)
            buckets[key] = merge_buckets(buckets[key], row) if key in buckets else row
        elif row_week_closed(row, now):
            for bucket in session_buckets(row):
                key = bucket_key(bucket)
                buckets[key] = merge_buckets(buckets[key], bucket) if key in buckets else bucket
        else:
            sessions.append(row)
    sessions.sort(key=lambda r: (r.get("last") or "", r["session"]))
    return [buckets[key] for key in sorted(buckets)] + sessions


# --- files -------------------------------------------------------------------------------------------------------


def _read_capped_id(path: Path, cap: int) -> tuple[bytes | None, tuple[int, int, int] | None]:
    """`_read_capped`'s bytes with the (device, inode, size) of the file they were read from; None as the identity
    when the file is absent or unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return b"", None
    except OSError:
        return None, None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > cap:
            return None, None
        chunks = []
        left = cap + 1
        while left > 0 and (chunk := os.read(fd, min(left, 1 << 20))):
            chunks.append(chunk)
            left -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None, None
    finally:
        os.close(fd)
    if len(data) > cap:
        return None, None
    return data, (info.st_dev, info.st_ino, len(data))


def _read_capped(path: Path, cap: int) -> bytes | None:
    """The bytes of `path` when it is a regular file (not a link) of at most `cap` bytes; b"" when absent; None for
    any other state."""
    return _read_capped_id(path, cap)[0]


INT_CAP = 10**18  # a count above this is no count: a hostile line, dropped where it is read (a float cannot hold more)


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= INT_CAP


_COUNT_FIELDS = (
    "requests",
    "iterations",
    "sub_iterations",
    "side_requests",
    "uncosted",
    "cost_micro",
    "side_cost_micro",
    "sub_cost_micro",
)
_SLICE_KEYS = ("requests", "cost_micro", "tokens")
_SUBAGENT_KEYS = ("spawns", "requests", "cost_micro", "tokens")


def _counts(value: object, keys: tuple[str, ...] | None = None) -> bool:
    """A map of names to counts; with `keys`, exactly those names."""
    return (
        isinstance(value, dict)
        and all(_int(count) for count in value.values())
        and (keys is None or sorted(value) == sorted(keys))
    )


def _table(value: object, keys: tuple[str, ...]) -> bool:
    return isinstance(value, dict) and all(_counts(part, keys) for part in value.values())


_PAIR_KEYS = ("iterations", "output", "cost_micro", "uncosted")


def _pair_table(value: object) -> bool:
    """The `model_effort` map: names with a `|`, each slot the four counts and a map of stop reasons to counts."""
    return isinstance(value, dict) and all(
        "|" in name
        and isinstance(part, dict)
        and sorted(part) == sorted((*_PAIR_KEYS, "stops"))
        and all(_int(part[k]) for k in _PAIR_KEYS)
        and _counts(part["stops"])
        for name, part in value.items()
    )


def _valid_sums(row: dict[str, Any], *, whole: bool) -> bool:
    """The counts and maps of a session row (`whole` false: a field may be absent) or an open entry (`whole`: every
    field present) have the shapes the fold and the collapse use, so a hostile line is dropped where it is read and
    never raises in a later fold or collapse."""
    shapes: dict[str, Callable[[Any], bool]] = {
        **dict.fromkeys(_COUNT_FIELDS, _int),
        "tokens": lambda v: _counts(v, TOKEN_KEYS if whole else None),
        "models": _counts,
        "efforts": _counts,
        "failed_calls": _counts,
        "by_model_effort": lambda v: _table(v, _SLICE_KEYS) and all("|" in name for name in v),
        "subagents": lambda v: _table(v, _SUBAGENT_KEYS),
        "plugins": lambda v: isinstance(v, list) and all(isinstance(name, str) for name in v),
        "peak_context": lambda v: v is None or _int(v),
    }
    optional: dict[str, Callable[[Any], bool]] = {"model_effort": _pair_table}  # absent is fine in an entry too
    return all(shape(row[key]) if key in row else not whole for key, shape in shapes.items()) and all(
        shape(row[key]) for key, shape in optional.items() if key in row
    )


def _stamp_or_none(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(_STAMP.fullmatch(value)) and stamp(value) == value)


def _real_date(value: str) -> bool:
    """`YYYY-MM-DD` in ASCII digits and a real calendar day (no month 13, no Feb 30, no year 0000)."""
    if not value.isascii() or not _WEEK.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


_NAME_TABLES = ("by_model_effort", "models", "efforts", "failed_calls", "subagents")


def _origins_clean(origins: dict[Any, Any]) -> bool:
    """Every key of a group-to-origin map is a ledger name and every value one of `SOURCES`."""
    return all(
        isinstance(group, str) and is_ledger_name(group) and isinstance(origin, str) and origin in SOURCES
        for group, origin in origins.items()
    )


def _valid_session(row: dict[str, Any]) -> bool:
    sources = row.get("sources", {})
    return (
        session_id(row.get("session")) is not None
        and _int(row.get("requests"))
        and isinstance(row.get("end"), str)  # a list or a dict is unhashable: no `in` on it
        and row["end"] in END_RANK
        and all(_stamp_or_none(row.get(k)) for k in ("first", "last"))
        and _valid_sums(row, whole=False)
        and all(_int(row[k]) for k in ("compactions", "subagent_compactions") if k in row)
        and isinstance(sources, dict)
        and _origins_clean(sources)
        and _names_clean({**{key: {} for key in _NAME_TABLES}, "plugins": [], **row})
    )


def _valid_metric(name: object, metric: object) -> bool:
    if name not in HIST_BOUNDS or not isinstance(metric, dict):
        return False
    sumsq = metric.get("sumsq")
    hist = metric.get("hist")
    return (
        all(_int(metric.get(k)) for k in ("n", "sum", "min", "max"))
        and isinstance(sumsq, str)
        and sumsq.isascii()
        and sumsq.isdigit()
        and len(sumsq) <= 64
        and isinstance(hist, list)
        and len(hist) == len(HIST_BOUNDS[name]) + 1
        and all(_int(cell) for cell in hist)
    )


def _valid_week(row: dict[str, Any]) -> bool:
    metrics = row.get("metrics")
    return (
        all(isinstance(row.get(k), str) for k in BUCKET_KEY)
        and _real_date(row["week"])
        and _int(row.get("sessions"))
        and _int(row.get("killed"))
        and isinstance(row.get("origins"), list)
        and isinstance(metrics, dict)
        and all(_valid_metric(name, metric) for name, metric in metrics.items())
    )


def _parse_lines(data: bytes) -> tuple[list[dict[str, Any]], list[bytes], bool]:
    """The rows of ledger bytes, the lines that are not rows (not a JSON object, a newer `v`, a wrong type in a
    required field; verbatim, so a rewrite can keep them) and whether a newer `v` was seen."""
    rows: list[dict[str, Any]] = []
    unreadable: list[bytes] = []
    newer = False
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            unreadable.append(line)
            continue
        version = row.get("v") if isinstance(row, dict) else None
        if not isinstance(row, dict) or not _int(version) or version == 0:
            unreadable.append(line)
        elif version > LEDGER_SCHEMA:  # type: ignore[operator]  # an int, checked above
            unreadable.append(line)
            newer = True
        elif (row.get("kind") == "session" and _valid_session(row)) or (row.get("kind") == "week" and _valid_week(row)):
            rows.append(row)
        else:
            unreadable.append(line)
    return rows, unreadable, newer


def parse_rows(data: bytes) -> tuple[list[dict[str, Any]], int, bool]:
    """The rows of ledger bytes, the count of lines skipped (`_parse_lines`) and whether a newer `v` was seen."""
    rows, unreadable, newer = _parse_lines(data)
    return rows, len(unreadable), newer


@dataclasses.dataclass(frozen=True)
class LedgerRead:
    status: str  # "ok" | "absent" | "unreadable"
    sessions: tuple[dict[str, Any], ...] = ()  # kind "session" rows, newest last by `last`
    buckets: tuple[dict[str, Any], ...] = ()  # kind "week" rows, oldest first
    skipped: int = 0
    newer_schema: bool = False


def ledger_presence(path: Path) -> str:
    """`absent` when nothing is at `path` (the file or a directory above it is not there), `unreadable` when the
    file system will not say (EACCES on a directory above it, say: `os.path.lexists` reads that as absent), else
    `present`."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unreadable"
    return "present"


def read_ledger(capture: Path) -> LedgerRead:
    """The ledger next to `capture`. `absent` for no file; `unreadable` for a link, a directory or other non-regular
    file, a file over `MAX_LEDGER_BYTES`, one git tracks, or one the file system will not let it look at; else `ok` with the rows that read."""
    path = ledger_path(capture)
    presence = ledger_presence(path)
    if presence != "present":
        return LedgerRead(presence)
    data = _read_capped(path, MAX_LEDGER_BYTES)
    if data is None or capture_exclude.is_tracked(path):
        return LedgerRead("unreadable")
    rows, skipped, newer = parse_rows(data)
    sessions = sorted((r for r in rows if r["kind"] == "session"), key=lambda r: (r.get("last") or "", r["session"]))
    buckets = sorted((r for r in rows if r["kind"] == "week"), key=bucket_key)
    return LedgerRead("ok", tuple(sessions), tuple(buckets), skipped, newer)


def covered(read: LedgerRead, session: str, now: float | None = None) -> bool:
    """Whether the ledger holds a row for `session`. A session of a closed week is covered too (no row can be added
    any more): pass its `last` stamp's week through `week_covered`."""
    del now
    return any(row["session"] == session for row in read.sessions)


def week_covered(last: str | None, now: float) -> bool:
    """Whether a session whose newest stamp is `last` sits in a closed week (so it is covered without a row)."""
    return last is not None and stamp(last) is not None and week_closed(week_of(stamp(last) or ""), now)


def covered_through(read: LedgerRead) -> str | None:
    lasts = [row["last"] for row in read.sessions if isinstance(row.get("last"), str)]
    return max(lasts, default=None)


def figure_source(row: dict[str, Any], group: str) -> str:
    """The label of a figure served from a ledger row: always `ledger` (the row's `sources` keeps the origin)."""
    del row, group
    return "ledger"


class NoLockError(OSError):
    """`flock` itself failed (not busy: no locks on this file system, say), so no writer can be serialized."""


@contextlib.contextmanager
def _locked(path: Path, deadline: float, clock: Callable[[], float]) -> Iterator[bool]:
    """An exclusive flock on `<path>.lock`, waited for until `deadline`; yields whether it is held. A lock file that
    cannot be opened (a read-only directory) raises its `OSError`, and a `flock` that fails raises `NoLockError`:
    neither is a busy lock, so neither is "out of time"."""
    if not _HAS_FLOCK:  # pragma: no cover - Windows: no lock is the design there
        yield True
        return
    fd = os.open(path.with_name(path.name + LOCK_SUFFIX), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= deadline:
                    yield False
                    return
                time.sleep(0.01)
            except OSError as error:
                raise NoLockError(error.errno, str(error)) from error
        _sweep_stale_temps(path)
        yield True
    finally:
        os.close(fd)


STALE_TEMP_SECONDS = 600  # a rewrite takes well under a second: a temp file this old is a crashed writer's
_TEMP_NAME = re.compile(r"[0-9a-f]{8}")


def _sweep_stale_temps(path: Path) -> None:
    """With the lock held (so no writer is mid-rewrite): remove the temp files `_write_atomic` left when its writer
    was killed, `<name>.writing-<8 hex digits>` of the ledger and of the open sidecar, older than `STALE_TEMP_SECONDS`.
    Only a plain file of that exact name goes; a fresh one, a link, a directory and any other name stay. Best effort."""
    limit = time.time() - STALE_TEMP_SECONDS
    for name in {path.name, OPEN_FILE}:
        prefix = f"{name}{WRITING_SUFFIX}-"
        try:
            with os.scandir(path.parent) as entries:
                stale = [
                    entry.name
                    for entry in entries
                    if entry.name.startswith(prefix) and _TEMP_NAME.fullmatch(entry.name[len(prefix) :])
                ]
        except OSError:
            return
        for leftover in stale:
            temp = path.parent / leftover
            with contextlib.suppress(OSError):
                info = temp.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime < limit:
                    temp.unlink()


def _write_atomic(path: Path, text: str | bytes) -> None:
    """`text` replaces `path` at once: written to a temp file of this writer alone (`<path>.writing-<token>`, 0600,
    created new), then renamed over it. Two writers never share a temp file, whatever lock they hold."""
    while True:
        temp = path.with_name(f"{path.name}{WRITING_SUFFIX}-{secrets.token_hex(4)}")
        try:
            fd = os.open(
                temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
        except FileExistsError:  # a leftover of a crashed writer holds this token: take another
            continue
        break
    try:
        try:
            os.fchmod(fd, 0o600)
            data = text if isinstance(text, bytes) else text.encode("ascii")
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
        finally:
            os.close(fd)
        temp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def spool_path(capture: Path) -> Path:
    path = ledger_path(capture)
    return path.with_name(path.name + SPOOL_SUFFIX)


@contextlib.contextmanager
def _spool_locked(
    capture: Path, clock: Callable[[], float], *, create: bool, wait_until: float | None = None
) -> Iterator[int | None]:
    """The spool file opened (a link or a non-file is refused) with an exclusive flock waited for `SPOOL_WAIT_SECONDS`
    (or until `wait_until`, when given and later); yields its descriptor, or None when the lock stayed busy. The spool file is its own lock: it is never removed, only
    emptied. `FileNotFoundError` when it is absent and not to be created."""
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(spool_path(capture), flags | (os.O_CREAT if create else 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("spool is not a regular file")
        if _HAS_FLOCK:  # pragma: no branch - Windows: no lock is the design there
            until = clock() + SPOOL_WAIT_SECONDS
            if wait_until is not None:
                until = max(until, wait_until)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if clock() >= until:
                        yield None
                        return
                    time.sleep(0.002)
                except OSError as error:
                    raise NoLockError(error.errno, str(error)) from error
        yield fd
    finally:
        os.close(fd)


def spool_batch(capture: Path, records: list[dict[str, Any]], clock: Callable[[], float]) -> None:
    """Append the batch to the spool as one line. `_OutOfTime` when it cannot be kept: over `MAX_SPOOL_BATCH`, the spool
    full, or its lock busy past the short wait."""
    data = (json.dumps({"id": secrets.token_hex(8), "records": records}, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_SPOOL_BATCH:
        raise _OutOfTime
    with _spool_locked(capture, clock, create=True) as fd:
        if fd is None:
            raise _OutOfTime
        size = os.fstat(fd).st_size
        if size + len(data) > MAX_SPOOL_BYTES:
            raise _OutOfTime
        if size and os.pread(fd, 1, size - 1) != b"\n":  # a writer died mid-line: do not glue this batch to it
            data = b"\n" + data
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]


_BATCH_ID = re.compile(r"[0-9a-f]{16}")


def _spool_line(line: bytes) -> tuple[str, list[dict[str, Any]]] | None:
    """The id and records of one spool line, or None when it is not a batch."""
    try:
        batch = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(batch, dict):
        return None
    batch_id, records = batch.get("id"), batch.get("records")
    if not isinstance(batch_id, str) or not _BATCH_ID.fullmatch(batch_id) or not isinstance(records, list):
        return None
    return (batch_id, records) if all(isinstance(record, dict) for record in records) else None


def _take_spool(
    capture: Path, applied: Sequence[str], clock: Callable[[], float], deadline: float
) -> tuple[list[list[dict[str, Any]]], list[str], int, int, bool, bytes]:
    """What the spool holds: the record lists of the batches not folded before, the ids of every batch read, the byte
    count read (what `_release_spool` removes), how many lines were not a batch and whether the cap cut the read (a
    batch is left in the spool, so older parts of a session may still wait there) and the unread rest (its
    sessions are named lazily, `_later_sessions`: only a fold over `MAX_OPEN` needs them). At most `MAX_APPLIED` batches are
    read (the sidecar remembers no more ids, so a clear that fails must not leave an unremembered batch behind); the
    rest stays for the next fold. The spool lock (held for one append) is waited for until `deadline`. Nothing when the
    spool is absent or its lock stayed busy (the next fold takes it); a spool over `MAX_SPOOL_BYTES` is not read and
    counts as one bad line."""
    try:
        with _spool_locked(capture, clock, create=False, wait_until=deadline) as fd:
            if fd is None:
                return [], [], 0, 0, False, b""
            size = os.fstat(fd).st_size
            if size > MAX_SPOOL_BYTES:
                return [], [], size, 1, False, b""
            data = b""
            while len(data) < size and (chunk := os.pread(fd, size - len(data), len(data))):
                data += chunk
    except FileNotFoundError:
        return [], [], 0, 0, False, b""
    except OSError:  # a link, a non-file or no lock: the spool cannot be read, which must not stop the fold
        return [], [], 0, 1, False, b""
    return _parse_spool(data, applied)


def _parse_spool(
    data: bytes, applied: Sequence[str]
) -> tuple[list[list[dict[str, Any]]], list[str], int, int, bool, bytes]:
    """`_take_spool`'s result for the bytes read: stops at the `MAX_APPLIED`th batch, so the byte count is its end
    cut is True when a batch was left behind and the last element holds the bytes left behind."""
    batches: list[list[dict[str, Any]]] = []
    ids: list[str] = []
    bad = 0
    pos = 0
    cut = False
    while pos < len(data):
        newline = data.find(b"\n", pos)
        end = len(data) if newline < 0 else newline + 1
        line = data[pos:end]
        if line.strip():
            batch = _spool_line(line)
            if batch is None:
                bad += 1
            else:
                if len(ids) >= MAX_APPLIED:
                    cut = True
                    break  # this batch and the rest wait for the next fold
                ids.append(batch[0])
                if batch[0] not in applied:
                    batches.append(batch[1])
        pos = end
    return batches, ids, pos, bad, cut, data[pos:] if cut else b""


def _release_spool(capture: Path, consumed: int, clock: Callable[[], float]) -> None:
    """Remove the first `consumed` bytes from the spool (what `_take_spool` read); later batches stay. Never raises: a
    spool left whole is skipped by the next fold through the ids the sidecar holds."""
    if consumed <= 0:
        return
    try:
        with _spool_locked(capture, clock, create=False) as fd:
            if fd is None:
                return
            size = os.fstat(fd).st_size
            rest = os.pread(fd, size - consumed, consumed) if size > consumed else b""
            os.ftruncate(fd, 0)
            view = memoryview(rest)
            while view:  # O_APPEND: lands at the start of the emptied file; a short write continues
                view = view[os.write(fd, view) :]
    except OSError:
        pass


def _lines(rows: Iterable[dict[str, Any]]) -> str:
    return "".join(row_bytes(row) + "\n" for row in rows)


def ledger_text(rows: list[dict[str, Any]], unreadable: Sequence[bytes] = ()) -> bytes:
    """The ledger bytes of `rows`, then the lines the rewrite could not read, verbatim: a rewrite never erases a line
    it did not understand (a torn row, a row of a newer writer), so a reader still counts it as skipped."""
    return _lines(rows).encode("ascii") + b"".join(line + b"\n" for line in unreadable)


def write_rows(capture: Path, rows: list[dict[str, Any]], unreadable: Sequence[bytes] = ()) -> None:
    """The writer of a whole ledger: every row, then `unreadable` lines kept as they were, in one atomic rewrite. (The
    close may instead append new session rows to the end, `_append_rows`.)"""
    _write_atomic(ledger_path(capture), ledger_text(rows, unreadable))


@dataclasses.dataclass
class StoreCount:
    added: int = 0
    replaced: int = 0
    unchanged: int = 0
    skipped: int = 0


def store(
    rows: list[dict[str, Any]], new_rows: Iterable[dict[str, Any]], now: float, count: StoreCount
) -> list[dict[str, Any]]:
    """`rows` with each of `new_rows` upserted (a row of a closed week is not stored, counted in `skipped`), then
    collapsed."""
    for new in new_rows:
        if row_week_closed(new, now):
            count.skipped += 1
            continue
        before = next((r for r in rows if r.get("kind") == "session" and r.get("session") == new["session"]), None)
        rows = upsert_session(rows, new)
        after = next(r for r in rows if r.get("kind") == "session" and r.get("session") == new["session"])
        if before is None:
            count.added += 1
        elif after is before or row_bytes(after) == row_bytes(before):
            count.unchanged += 1
        else:
            count.replaced += 1
    return collapse(rows, now)


# --- the writer: fold at append, close at session end ------------------------------------------------------------


class _OutOfTime(Exception):  # noqa: N818 - a private signal
    pass


def _read_sidecar(
    capture: Path, clock: Callable[[], float], deadline: float
) -> tuple[dict[str, dict[str, Any]], int, list[str]]:
    """The open entries the fold can continue, how many lines were not one (dropped by the next write) and the spool
    batch ids the sidecar says it folded (its one `{"applied": [...]}` line). The deadline is checked before each
    entry, so a huge sidecar ends the step in time."""
    data = _read_capped(open_path(capture), MAX_OPEN_BYTES)
    if data is None:
        raise OSError("open sidecar unreadable")
    entries: dict[str, dict[str, Any]] = {}
    applied: list[str] = []
    dropped = 0
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        _check(clock, deadline)
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            entry = None
        ids = entry.get("applied") if isinstance(entry, dict) and list(entry) == ["applied"] else None
        if isinstance(ids, list) and all(isinstance(i, str) and _BATCH_ID.fullmatch(i) for i in ids):
            applied = ids[-MAX_APPLIED:]
        elif isinstance(entry, dict) and _valid_entry(entry):
            entries[entry["session"]] = entry
        else:
            dropped += 1
    return entries, dropped, applied


def _read_open(capture: Path, clock: Callable[[], float], deadline: float) -> tuple[dict[str, dict[str, Any]], int]:
    """`_read_sidecar` without the applied ids."""
    entries, dropped, _ = _read_sidecar(capture, clock, deadline)
    return entries, dropped


def _sidecar_text(entries: dict[str, dict[str, Any]], applied: Sequence[str]) -> str:
    tail = json.dumps({"applied": list(applied)[-MAX_APPLIED:]}, separators=(",", ":")) + "\n" if applied else ""
    return _lines(entries[k] for k in sorted(entries)) + tail


_ACC_COUNTS = ("native_main", "native_sub", "event_main", "event_sub")
_SEEN_TEXT = re.compile(rf"(?:[0-9a-f]{{{SEEN_TOKEN_CHARS}}})*")


def _valid_entry(entry: dict[str, Any]) -> bool:
    """An open entry the fold can continue: every field of `new_entry` in its shape (nested maps included), stamps
    in the stored form, the `seen` window as whole tokens, and every name already a ledger name. Anything else is
    dropped where it is read, so one hostile line never makes every later fold raise."""
    acc = entry.get("acc")
    seen = entry.get("seen")
    return (
        session_id(entry.get("session")) is not None
        and _valid_sums(entry, whole=True)
        and isinstance(acc, dict)
        and sorted(acc) == sorted((*_ACC_COUNTS, "ended", "origins"))
        and all(_int(acc[k]) for k in _ACC_COUNTS)
        and isinstance(acc["ended"], bool)
        and isinstance(acc["origins"], dict)
        and _origins_clean(acc["origins"])
        and isinstance(seen, str)
        and bool(_SEEN_TEXT.fullmatch(seen))
        and isinstance(entry.get("open_since"), str)
        and _stamp_or_none(entry["open_since"])
        and all(_stamp_or_none(entry.get(k)) for k in ("first", "last"))
        and _names_clean(entry)
        and ("project" not in entry or project_label(entry["project"]) == entry["project"])
    )


def _names_clean(entry: dict[str, Any]) -> bool:
    """Every name of a (shape-checked) entry is already a ledger name, so a planted path or address in the sidecar
    never reaches a row."""
    slices = [part for name in entry["by_model_effort"] for part in name.split("|", 1)]
    pairs = entry.get("model_effort", {})
    slices += [part for name in pairs for part in name.split("|", 1)]
    names = [*entry["models"], *entry["efforts"], *entry["failed_calls"], *entry["subagents"], *entry["plugins"]]
    names += [stop for part in pairs.values() for stop in part["stops"]]
    return all(is_ledger_name(name) for name in (*names, *slices))


def _silence(entry: dict[str, Any]) -> float:
    return _epoch(entry["last"] or entry["open_since"])


def fold_batch(
    capture: Path,
    records: list[dict[str, Any]],
    deadline: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    now: float | None = None,
) -> str | None:
    """Fold a written batch into the open sums, then close what is closed (see the module text). Returns None, or one
    line saying what was skipped or deferred. Never raises."""
    notes: list[str] = []  # what the fold counted before a failure: a lost close is said even when the store raised
    try:
        failure = _fold_batch(capture, records, deadline, clock, time.time() if now is None else now, notes)
    except _OutOfTime:
        failure = "rollup skipped: out of time"
    except NoLockError as error:
        failure = f"rollup skipped: no lock ({errno.errorcode.get(error.errno or 0, '?')})"
    except Exception as error:  # the appender's batch is already written: no failure here may cost it
        failure = f"rollup skipped ({type(error).__name__})"
    lines = [failure, *notes] if failure else notes
    return "; ".join(lines) or None


def _check(clock: Callable[[], float], deadline: float, seconds: float = 0.0) -> None:
    """Raise `_OutOfTime` unless `seconds` more fit before `deadline`."""
    if clock() + seconds >= deadline:
        raise _OutOfTime


def _fold_batch(
    capture: Path,
    records: list[dict[str, Any]],
    deadline: float,
    clock: Callable[[], float],
    now: float,
    notes: list[str],
) -> str | None:
    """The fold itself. The lines to report go into `notes`; the return value is None unless the fold failed. A batch
    with no time left is spooled, not dropped: the last flush of a session can get a budget of 0."""
    items = [(session, fold, is_session_end(record)) for record in records for session, fold in record_items(record)]
    if not items:
        return None
    try:
        with _locked(ledger_path(capture), deadline, clock) as held:
            if not held:
                raise _OutOfTime  # noqa: TRY301 - a busy lock is the same case as no time
            _check(clock, deadline)
            entries, dropped, applied = _read_sidecar(capture, clock, deadline)
            _fold_held(capture, entries, applied, items, now, clock, deadline, notes)
    except _OutOfTime:
        # The lock stayed busy, or the time was gone before the fold began (nothing was written): keep the batch.
        spool_batch(capture, records, clock)
        notes.append("rollup batch spooled: ledger busy or out of time; the next fold takes it")
        return None
    if dropped:
        notes.append(f"rollup dropped {dropped} unreadable open entries")
    return None


def _fold_held(
    capture: Path,
    entries: dict[str, dict[str, Any]],
    applied: list[str],
    items: list[tuple[str, Callable[[dict[str, Any], Seen], None], bool]],
    now: float,
    clock: Callable[[], float],
    deadline: float,
    notes: list[str],
) -> None:
    """With the ledger lock held: fold the spooled batches (not folded before) and this batch into `entries`, store what
    closed, write the sidecar (always) and clear the spool batches it now holds. Raises no `_OutOfTime`."""
    batches, spooled_ids, consumed, bad, cut, rest = _take_spool(capture, applied, clock, deadline)
    spooled = [
        (session, fold, is_session_end(record))
        for batch in batches
        for record in batch
        for session, fold in record_items(record)
    ]
    newest = _fold_items(entries, [*spooled, *items], now)
    # A cut read left older parts in the spool: a row stored now would be replaced or doubled by them (a late part
    # opens a new entry that closes killed), so the ended and silent closes wait; the sidecar below keeps the
    # entries, and the next fold adds the rest first. Only the open entries over `MAX_OPEN` are stored now (killed),
    # since the trim below would drop them unstored. The final flush is a fold like any other: a session it leaves
    # open closes in the next fold of the project, as when a store is deferred for time.
    in_part = 0
    if cut:
        closing, in_part = _overflow(entries, rest, frozenset(s for s, _, _ in items), clock, deadline, notes)
    else:
        closing = _closing(entries, newest)
    try:
        if closing:
            try:
                _store_closed(capture, [finish_row(entry, end) for entry, end in closing], now, clock, deadline)
            except _OutOfTime:
                notes.append("rollup close deferred: out of time")  # the entries stay, the next fold stores them
            else:
                for entry, _ in closing:
                    del entries[entry["session"]]
                if in_part:
                    notes.append(f"rollup stored {in_part} sessions in part over MAX_OPEN")
    finally:
        # Always, and past the deadline: the folded sums and any pending close must survive a store that failed
        # or ran out of time, and this write is bounded (`MAX_OPEN` entries).
        lost, lost_open = _trim(entries)
        if lost:
            notes.append(f"rollup lost {lost} pending closes over MAX_OPEN")
        if lost_open:
            notes.append(f"rollup lost {lost_open} open sessions over MAX_OPEN")
        _write_atomic(open_path(capture), _sidecar_text(entries, [*applied, *spooled_ids]))
        _release_spool(capture, consumed, clock)
    if bad:
        notes.append(f"rollup dropped {bad} unreadable spooled batches")


def _fold_items(
    entries: dict[str, dict[str, Any]],
    items: list[tuple[str, Callable[[dict[str, Any], Seen], None], bool]],
    now: float,
) -> str | None:
    """Fold every part into its open entry (a new one for an id with none; an entry whose `session_end` came is
    still open here, so a part after it, in this batch or a later one, joins it); the newest stamp seen."""
    seens: dict[str, WindowSeen] = {}
    newest: str | None = None
    for session, fold, _ends in items:
        entry = entries.get(session)
        if entry is None:
            entry = entries[session] = {**new_entry(session), "seen": "", "open_since": iso_of(now)}
            seens[session] = WindowSeen("")
        seen = seens.setdefault(session, WindowSeen(entry["seen"]))
        fold(entry, seen)
        entry["seen"] = seen.text()
        if entry["last"] is not None:
            newest = entry["last"] if newest is None else max(newest, entry["last"])
    return newest


def _closing(entries: dict[str, dict[str, Any]], newest: str | None) -> list[tuple[dict[str, Any], str]]:
    """The entries to store as rows, each with its end: every one a `session_end` closed (this batch or an earlier
    one whose store was deferred), the ones silent for the grace before `newest` (at most `MAX_CLOSE_PER_CALL`, the
    most silent first), then the most silent of the rest while more than `MAX_OPEN` would stay. Nothing leaves
    `entries` here: an entry leaves only after its row is stored."""
    closing: list[tuple[dict[str, Any], str]] = [
        (entry, "ended") for entry in sorted(entries.values(), key=lambda e: e["session"]) if entry["acc"]["ended"]
    ]
    rest = {k: e for k, e in entries.items() if not e["acc"]["ended"]}
    if newest is not None:
        limit = _epoch(newest) - OPEN_SESSION_GRACE_HOURS * 3600
        silent = sorted((e for e in rest.values() if _silence(e) < limit), key=lambda e: (_silence(e), e["session"]))
        for entry in silent[:MAX_CLOSE_PER_CALL]:
            closing.append((entry, "killed"))
            del rest[entry["session"]]
    while len(rest) > MAX_OPEN:
        oldest = min(rest.values(), key=lambda e: (_silence(e), e["session"]))
        closing.append((oldest, "killed"))
        del rest[oldest["session"]]
    return closing


def _later_sessions(rest: bytes, clock: Callable[[], float], deadline: float) -> frozenset[str] | None:
    """The session ids of the parts in the unread spool `rest`; None when the deadline came first."""
    later: set[str] = set()
    for line in rest.splitlines():
        if clock() >= deadline:
            return None
        batch = _spool_line(line)  # a blank or bad line names nothing
        later.update(session for record in (batch[1] if batch else []) for session, _ in record_items(record))
    return frozenset(later)


def _overflow(
    entries: dict[str, dict[str, Any]],
    rest: bytes,
    live: frozenset[str],
    clock: Callable[[], float],
    deadline: float,
    notes: list[str],
) -> tuple[list[tuple[dict[str, Any], str]], int]:
    """The closes of a fold that cut the spool: only the open entries `_trim` would drop, each ended `killed`. The
    sessions with no later part go first (the most silent first), because a session killed now and folded again later
    is replaced by its larger row, not summed. A later part is one in the unread `rest` or in `live`, the batch of
    this fold (its next call reopens the session). One with a later part is killed only when no other is left (the
    count of those is returned, for the note). Ended entries and silent ones wait for the fold that adds the rest.
    The rest is read until `OVERFLOW_READ_MARGIN` before `deadline`; when that is not enough the order is by silence
    alone (and `live`), with a note."""
    count = len(entries) - MAX_OPEN
    if count <= 0:
        return [], 0
    named = _later_sessions(rest, clock, deadline - OVERFLOW_READ_MARGIN)
    if named is None:
        notes.append("rollup later parts not checked")
    later = (named or frozenset()) | live
    pool = sorted(
        (e for e in entries.values() if not e["acc"]["ended"]),
        key=lambda e: (e["session"] in later, _silence(e), e["session"]),
    )
    chosen = pool[:count]
    return [(entry, "killed") for entry in chosen], sum(e["session"] in later for e in chosen)


def _trim(entries: dict[str, dict[str, Any]]) -> tuple[int, int]:
    """At most `MAX_OPEN` entries stay when the sidecar is written, whatever the store did: the most silent open ones
    go first, then the most silent pending closes, so a store that keeps failing never grows the file. Returns how
    many ended entries (pending closes, whose rows were never stored) and how many open ones were removed. One sort,
    not a minimum per entry dropped: 1000 entries took 6 s past the deadline."""
    surplus = len(entries) - MAX_OPEN
    if surplus <= 0:
        return 0, 0
    worst = sorted(entries.values(), key=lambda e: (e["acc"]["ended"], _silence(e), e["session"]))[:surplus]
    lost = sum(bool(e["acc"]["ended"]) for e in worst)
    for entry in worst:
        del entries[entry["session"]]
    return lost, surplus - lost


def _session_key(row: dict[str, Any]) -> tuple[str, str]:
    return (row.get("last") or "", row["session"])


def _appendable(rows: list[dict[str, Any]], unreadable: list[bytes], closed: list[dict[str, Any]], now: float) -> bool:
    """Whether appending `closed` after the file's bytes gives the bytes `ledger_text(store(rows, closed, now))` gives:
    every closed row is a new session id of an open week, the file holds nothing `collapse` would move or fold (no
    unreadable line, no session of a closed week, buckets unique and sorted, then sessions sorted), and the closed
    rows sort after the last stored session (the caller appends them sorted)."""
    if unreadable or not closed:
        return False
    ids = {row["session"] for row in closed}
    if len(ids) != len(closed) or any(row_week_closed(row, now) for row in closed):
        return False
    previous_bucket: tuple[str, ...] | None = None
    previous: tuple[str, str] | None = None
    for row in rows:
        if row.get("kind") == "week":
            key = bucket_key(row)
            if previous is not None or (previous_bucket is not None and key <= previous_bucket):
                return False
            previous_bucket = key
        else:
            if row["session"] in ids or row_week_closed(row, now):
                return False
            if previous is not None and _session_key(row) < previous:
                return False
            previous = _session_key(row)
    return previous is None or min(_session_key(row) for row in closed) > previous


def _append_rows(path: Path, text: bytes, after_newline: bool, expect: tuple[int, int, int] | None) -> bool:
    """`text` added at the end of `path` with `O_APPEND`, one `\n` first when the file does not end in one (a torn
    last line then stays a line of its own, which a reader skips). Needs the ledger lock the caller holds: only a
    rewrite replaces the file, so none runs while this does. False, nothing written, when the file opened is not the
    one `expect` (device, inode, size) names: a writer without the lock replaced or extended it after the parse, so
    the parsed rows are stale (an append would double a session that writer stored); None expects an absent ledger."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        info = os.fstat(fd)
        if expect is None:
            if info.st_size:
                return False
        elif (info.st_dev, info.st_ino, info.st_size) != expect:
            return False
        os.fchmod(fd, 0o600)
        size = info.st_size
        view = memoryview(text if after_newline else b"\n" + text)
        try:
            while view:
                view = view[os.write(fd, view) :]
        except BaseException:
            os.ftruncate(fd, size)  # a half-written tail would be a torn line: put the file back as it was
            raise
    finally:
        os.close(fd)
    return True


def _store_closed(
    capture: Path, closed: list[dict[str, Any]], now: float, clock: Callable[[], float], deadline: float
) -> None:
    """Upsert the closed rows into the ledger, with the ledger lock held: an append when every closed row is a new
    session that sorts after the stored ones and the file needs no collapse (`_appendable`), else one rewrite, none
    when the bytes would not change. Nothing is started when the ledger's size says the parse (and for a rewrite the
    rest) will not fit before `deadline` (`_OutOfTime`: the caller keeps the entries). Lines the parse cannot read
    stay in the file as they were."""
    path = ledger_path(capture)
    data, ident = _read_capped_id(path, MAX_LEDGER_BYTES)
    if data is None:
        raise OSError("ledger unreadable")
    mib = len(data) / (1024 * 1024)
    _check(clock, deadline, mib * APPEND_SECONDS_PER_MIB)
    rows, unreadable, newer = _parse_lines(data)
    if newer:
        raise ValueError("ledger written by a newer version")
    if _HAS_FLOCK and _appendable(rows, unreadable, closed, now):  # an append is only safe under a held lock
        text = _lines(sorted(closed, key=_session_key)).encode("ascii")
        if _append_rows(path, text, not data or data.endswith(b"\n"), ident):
            return
        # a writer without the lock changed the file since the parse: read it again and take the rewrite
        data = _read_capped(path, MAX_LEDGER_BYTES)
        if data is None:
            raise OSError("ledger unreadable")
        rows, unreadable, newer = _parse_lines(data)
        if newer:
            raise ValueError("ledger written by a newer version")
    _check(clock, deadline, mib * (STORE_SECONDS_PER_MIB - APPEND_SECONDS_PER_MIB))
    after = ledger_text(store(rows, closed, now, StoreCount()), unreadable)
    if data != after:
        _check(clock, deadline)
        _write_atomic(path, after)


# --- the backfill ------------------------------------------------------------------------------------------------


def build_capture_rows(capture: Path, now: float) -> tuple[dict[str, dict[str, Any]], int]:
    """Every session of the capture (rotated files and live, one pass) as an entry, and the unreadable line count."""
    import agent_tool_report as tr  # noqa: PLC0415 - only a backfill reads a capture whole; a flush never loads it

    skipped = tr.Skipped()
    entries: dict[str, dict[str, Any]] = {}
    seens: dict[str, Seen] = {}
    for record in tr.capture_records(capture, skipped):
        for session, fold in record_items(record):
            entry = entries.setdefault(session, new_entry(session))
            fold(entry, seens.setdefault(session, Seen()))
    del now
    return entries, skipped.lines


def build_row(entry: dict[str, Any], now: float) -> dict[str, Any]:
    """The backfill's row of an entry: `ended`, `killed` or `open` by `end_of` against now."""
    return finish_row(entry, end_of(entry, now))


def _transcript_entries(project_dir: Path, unreadable: list[int]) -> dict[str, dict[str, Any]]:
    import agent_tool_report as tr  # noqa: PLC0415 - only a backfill reads a capture whole; a flush never loads it
    import transcript_iterator as ti  # noqa: PLC0415 - only a backfill reads transcripts

    skipped = tr.Skipped()
    entries: dict[str, dict[str, Any]] = {}
    for context in ti.discover_transcripts(project_dir, skipped=skipped):
        session = session_id(context.session_id)
        if session is None:
            continue
        entry = entries.setdefault(session, new_entry(session))
        slot: dict[str, int] | None = None
        if context.kind == "subagent":
            # the label the fold gives the agent's requests (`_fold_request`)
            kind = ledger_name(subagent_label(context.agent_type, UNKNOWN))
            slot = _slot(entry["subagents"], kind, lambda: {"spawns": 0, "requests": 0, "cost_micro": 0, "tokens": 0})
            _add(slot, "spawns", 1)
            _origin(entry, "subagents", "transcript")
        for event in ti.iter_events(context, skipped):
            if isinstance(event, ti.ToolResultEvent) and event.is_error:
                _bump(entry["failed_calls"], UNKNOWN)
                _origin(entry, "failures", "transcript")
            elif isinstance(event, ti.AssistantMessageEvent):
                _fold_message(entry, event, slot)
    unreadable.append(skipped.lines)
    return entries


def _fold_message(entry: dict[str, Any], event: ti.AssistantMessageEvent, sub_slot: dict[str, int] | None) -> None:
    """One assistant message of a transcript: a request with no cost, to the subagent's slot when `sub_slot`."""
    _stamp_of(entry, stamp(event.timestamp))
    usage = event.usage or {}
    tokens = [
        _count(usage.get(k))
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    ]
    for name, value in zip(TOKEN_KEYS, tokens, strict=True):
        _add(entry["tokens"], name, value)
    _add(entry, "uncosted", 1)
    model = ledger_name(event.model)
    _bump(entry["models"], model)
    if sub_slot is not None:
        _add(entry, "sub_iterations", 1)
        _add(sub_slot, "requests", 1)
        _add(sub_slot, "tokens", sum(tokens))
    else:
        _add(entry, "requests", 1)
        _add(entry, "iterations", 1)
        part = _slot(
            entry["by_model_effort"], f"{model}|{UNKNOWN}", lambda: {"requests": 0, "cost_micro": 0, "tokens": 0}
        )
        _add(part, "requests", 1)
        _add(part, "tokens", sum(tokens))
    for group in ("tokens", "cache", "models", "iterations"):
        _origin(entry, group, "transcript")


def _merge_transcripts(entries: dict[str, dict[str, Any]], project_dir: Path) -> int:
    """Add the sessions only the transcripts hold to `entries`; for a session in both, the capture's entry stays
    and the figures only a transcript holds (failures, subagents) are filled from it. The unreadable line count."""
    counts: list[int] = []
    for session, extra in _transcript_entries(project_dir, counts).items():
        entry = entries.get(session)
        if entry is None:
            entries[session] = extra
            continue
        for field, group in (("failed_calls", "failures"), ("subagents", "subagents")):
            if not entry[field] and extra[field]:
                entry[field] = extra[field]
                entry["acc"]["origins"][group] = "transcript"
    return sum(counts)


def backfill(
    capture: Path, project_dir: Path | None, *, dry_run: bool = False, now: float | None = None
) -> tuple[StoreCount, int]:
    """Build and upsert a row for every session in the capture and the transcripts; (counts, unreadable inputs).
    `FileNotFoundError`, with no directory and no lock file made, when the capture's directory is absent (a mistyped
    path, say), or when neither the capture nor a rotated file of it is on disk and the transcripts give no session.
    With the directory there, transcript sessions are kept even when no capture file is (the data-loss warning asks
    for this backfill before the transcripts are cleaned up)."""
    if not capture.parent.is_dir():
        raise FileNotFoundError(errno.ENOENT, "no capture directory")
    when = time.time() if now is None else now
    entries, unreadable = build_capture_rows(capture, when)
    if project_dir is not None:
        unreadable += _merge_transcripts(entries, project_dir)
    if not entries and not capture.is_file() and not at.rotated_captures(capture):
        raise FileNotFoundError(errno.ENOENT, "no capture file")
    new_rows = [build_row(entries[s], when) for s in sorted(entries)]
    count = StoreCount()
    path = ledger_path(capture)
    if dry_run:
        data = _read_capped(path, MAX_LEDGER_BYTES)
        rows = parse_rows(data)[0] if data else []
        store(rows, new_rows, when, count)
        return count, unreadable + (data is None)
    with _locked(path, time.monotonic() + 60, time.monotonic) as held:
        if not held:
            raise OSError("ledger lock not held")
        data = _read_capped(path, MAX_LEDGER_BYTES)
        if data is None:
            raise OSError("ledger unreadable")
        rows, kept, newer = _parse_lines(data)
        if newer:
            raise ValueError("ledger written by a newer version")
        after = store(rows, new_rows, when, count)
        if data != ledger_text(after, kept):
            write_rows(capture, after, kept)
    return count, unreadable


# --- write rate --------------------------------------------------------------------------------------------------


def write_rate(capture: Path, now: float) -> tuple[float, float] | None:
    """Bytes written per day, and the span in seconds that average covers: `RATE_DAYS` days or more (an idle stretch
    since the newest file that closed before the window makes it longer). A file's mtime is when it last changed
    (for a rotated file, when it closed), so every byte of a file newer than the newest file that closed at or before
    the window's start was written after that file closed: those bytes are divided by the time since then (the window
    itself when no file closed that early). Bytes a file got before the window are never counted. None when there is
    no capture file at all."""
    files = []
    for path in [*at.rotated_captures(capture), capture]:
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append((info.st_mtime, info.st_size))
    if not files:
        return None
    window = RATE_DAYS * 86400
    closed = [mtime for mtime, _ in files if now - mtime >= window]
    since = max(closed) if closed else now - window
    total = sum(size for mtime, size in files if mtime > since)
    return total * 86400 / (now - since), now - since


# --- days left before data is deleted ----------------------------------------------------------------------------

UNROLLED_SCAN_FILES = 4  # capture files one call may read to find the first one with a session the ledger lacks
MAX_SETTINGS_BYTES = 4 * 1024 * 1024
MAX_PERIOD_DAYS = 1_000_000  # clamp of cleanupPeriodDays and the retention option: a larger one cannot overflow a date
MAX_DAYS_LEFT = MAX_PERIOD_DAYS  # clamp of every days figure `days_left` returns
MAX_SCAN_LINE = 16 * 1024 * 1024  # a capture line longer than this makes its file count as not covered
MAX_OPTION = 2**62  # clamp of the backups and size options, so the float arithmetic below stays finite
SETTINGS_SOURCES = ("managed", "local", "project", "user")  # precedence order, highest first


@dataclasses.dataclass(frozen=True)
class SettingsRead:
    """`cleanupPeriodDays` as the settings scopes give it. `source` names the scope kind that set it, else `unknown`
    with `cleanup_period_days` None; `detail` then says why (`unset`: no scope sets it, `unreadable`: a scope file
    could not be read, `invalid`: a scope holds a wrong type, 0 or a negative number) and `scope` which scope ended
    the search (empty for `unset`)."""

    cleanup_period_days: int | None
    source: str
    detail: str = ""
    scope: str = ""


@dataclasses.dataclass(frozen=True)
class Horizon:
    source: str  # "transcript" | "capture_age" | "capture_size"
    days_left: int | None  # whole days, rounded down, never negative; None when `reason` says it cannot be known
    reason: str  # "" | "unknown_setting" | "no_data" | "never"
    rolled_up: bool  # every session of the oldest item has a ledger row or sits in a closed week
    unrolled_days_left: int | None  # the same count for the oldest item not fully in the ledger; None when none


def managed_settings_path() -> Path:
    """Where the organization's managed settings file lives on this platform (the documented location)."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    if sys.platform == "win32":
        return Path("C:/Program Files/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


def settings_scopes(project: Path, config: Path) -> tuple[tuple[str, Path], ...]:
    """The settings files in precedence order (`SETTINGS_SOURCES`): managed, project-local, project, user."""
    return (
        ("managed", managed_settings_path()),
        ("local", project / ".claude" / "settings.local.json"),
        ("project", project / ".claude" / "settings.json"),
        ("user", config / "settings.json"),
    )


def _period(value: object) -> int | None:
    """A `cleanupPeriodDays` value as a whole number of days from 1 up (clamped to `MAX_PERIOD_DAYS`), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():  # also False for inf and nan
            return None
        value = int(value)
    if not isinstance(value, int) or value < 1:
        return None
    return min(value, MAX_PERIOD_DAYS)


def _settings_object(path: Path) -> dict[str, Any]:
    """The JSON object in a settings file; empty for a file that is not there (a dangling link too); OSError or
    ValueError for one that cannot be read as an object. A link to a regular file is followed (dotfile managers)."""
    try:
        fd = open_regular_fd(path, follow=True)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_SETTINGS_BYTES + 1)
    if len(data) > MAX_SETTINGS_BYTES:
        raise ValueError("settings file over the cap")
    try:
        parsed = json.loads(data)
    except RecursionError as error:
        raise ValueError("settings nested too deep") from error
    if not isinstance(parsed, dict):
        raise ValueError("settings are not an object")  # noqa: TRY004 - one error kind for every unreadable file
    return parsed


def read_settings(scopes: Sequence[tuple[str, Path]]) -> SettingsRead:
    """`cleanupPeriodDays` from the first scope (in the order given) that sets it. A scope that is absent or lacks the
    key is passed over; one that cannot be read, or holds a wrong type, 0 or a negative number, ends the search
    (a lower scope may be longer than what Claude Code uses). Never assumes a value when none is known."""
    for source, path in scopes:
        try:
            settings = _settings_object(path)
        except (OSError, ValueError):
            return SettingsRead(None, "unknown", "unreadable", source)
        if "cleanupPeriodDays" not in settings:
            continue
        days = _period(settings["cleanupPeriodDays"])
        if days is None:
            return SettingsRead(None, "unknown", "invalid", source)
        return SettingsRead(days, source)
    return SettingsRead(None, "unknown", "unset")


@dataclasses.dataclass(frozen=True)
class _CaptureFile:
    path: Path
    number: int  # 0 for the live file
    mtime: float
    size: int


def _capture_files(capture: Path) -> list[_CaptureFile]:
    """The rotated files (oldest first) and then the live file: regular files only."""
    files = []
    for path in at.rotated_captures(capture):
        try:
            info = path.stat()  # `rotated_captures` lists regular files (or links to one) only
        except OSError:
            continue
        files.append(_CaptureFile(path, int(path.name.rsplit(".", 1)[1]), info.st_mtime, info.st_size))
    try:
        live = capture.lstat()
    except OSError:
        return files
    if stat.S_ISREG(live.st_mode):
        files.append(_CaptureFile(capture, 0, live.st_mtime, live.st_size))
    return files


def _closed_week(mtime: float, now: float) -> bool:
    """Whether a file last changed in a UTC week that closed: no session of it can get a row any more."""
    try:
        return week_covered(iso_of(mtime), now)
    except (OverflowError, ValueError, OSError):
        return False


def _file_covered(path: Path, mtime: float, ids: frozenset[str], now: float) -> bool:
    """Whether every session in a capture file has a ledger row (`ids`), or the file's week closed (no read).
    A link, a FIFO, an overlong line or a record the fold cannot take leaves it not covered; a line that is blank, not
    JSON or not an object holds nothing to save (as the backfill)."""
    if _closed_week(mtime, now):
        return True
    try:
        fd = open_regular_fd(path, follow=False)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as handle:
        while True:
            line = handle.readline(MAX_SCAN_LINE + 1)
            if not line:
                return True
            if len(line) > MAX_SCAN_LINE:
                return False
            try:
                # decoded as `capture_lines` does (a stray byte becomes U+FFFD, the line is kept); a blank line is
                # not JSON: skipped below
                record = json.loads(line.decode("utf-8", "replace"))
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            try:
                found = [session for session, _ in record_items(record)]
            except Exception:  # a hostile record: unknown, so not covered
                return False
            if any(session not in ids for session in found):
                return False


def _walk_capture(files: list[_CaptureFile], ids: frozenset[str] | None, now: float) -> int | None:
    """The index of the first file (oldest first) that holds a session the ledger lacks; None when every file is
    covered. At most `UNROLLED_SCAN_FILES` files are read: the file after them is the answer unread (earlier than or
    equal to the truth). With no usable ledger (`ids` None) the first file is the answer, nothing is read."""
    for index, item in enumerate(files):
        if ids is None or index >= UNROLLED_SCAN_FILES:
            return index
        if not _file_covered(item.path, item.mtime, ids, now):
            return index
    return None


def _whole_days(seconds: float) -> int:
    """Seconds as whole days, rounded down, from 0 to `MAX_DAYS_LEFT`: the numbers a consumer gets stay bounded."""
    return min(MAX_DAYS_LEFT, max(0, math.floor(seconds / 86400)))


def _item(source: str, reason: str) -> Horizon:
    return Horizon(source, None, reason, False, None)


def _transcript_horizon(
    now: float, project_dir: Path | None, settings: SettingsRead, ids: frozenset[str] | None
) -> Horizon:
    found: list[tuple[float, str]] = []
    if project_dir is not None:
        import transcript_iterator as ti  # noqa: PLC0415 - only a backfill reads transcripts

        for context in ti.discover_transcripts(project_dir):
            try:
                info = context.transcript_path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                found.append((info.st_mtime, context.session_id))
    if not found:
        return _item("transcript", "no_data")
    period = _period(settings.cleanup_period_days)
    if period is None:
        return _item("transcript", "unknown_setting")
    found.sort()
    span = period * 86400

    def left(mtime: float) -> int:
        return _whole_days(mtime + span - now)

    def is_covered(item: tuple[float, str]) -> bool:
        return ids is not None and (item[1] in ids or _closed_week(item[0], now))

    first = next((item for item in found if not is_covered(item)), None)
    return Horizon("transcript", left(found[0][0]), "", is_covered(found[0]), None if first is None else left(first[0]))


def _age_horizon(files: list[_CaptureFile], index: int | None, now: float, retention_days: int) -> Horizon:
    if retention_days <= 0:  # as `prune_rotated`: no age limit
        return _item("capture_age", "never")
    span = min(retention_days, MAX_PERIOD_DAYS) * 86400

    def left(item: _CaptureFile) -> int:
        return _whole_days(item.mtime + span - now)

    return Horizon("capture_age", left(files[0]), "", index != 0, None if index is None else left(files[index]))


def _size_horizon(
    files: list[_CaptureFile], index: int | None, now: float, capture: Path, backups: int, max_bytes: int
) -> Horizon:
    if backups <= 0 or max_bytes <= 0:
        return _item("capture_size", "never")
    rate = write_rate(capture, now)
    if rate is None or rate[0] <= 0:
        return _item("capture_size", "never")
    per_day, cap = rate[0], float(min(max_bytes, MAX_OPTION))
    live = files[-1].size if files[-1].number == 0 else 0
    first_rotation = max(0.0, cap - live) / per_day

    def left(item: _CaptureFile) -> int:
        # the rotation that closes the live file comes first; each further one renumbers the file, which is lost
        # after the one that makes its number pass `backups`
        rotations = max(0, min(backups, MAX_OPTION) - item.number)
        return _whole_days((first_rotation + rotations * cap / per_day) * 86400)

    return Horizon("capture_size", left(files[0]), "", index != 0, None if index is None else left(files[index]))


def days_left(
    now: float,
    capture: Path,
    project_dir: Path | None,
    settings: SettingsRead,
    retention_days: int,
    backups: int,
    max_bytes: int,
) -> tuple[Horizon, ...]:
    """The days until the oldest transcript, capture file by age and capture file by size is deleted, in that order.
    `now` comes from the caller. Reads at most `UNROLLED_SCAN_FILES` capture files; deletes and moves nothing."""
    read = read_ledger(capture)
    ids = frozenset(row["session"] for row in read.sessions) if read.status == "ok" else None
    transcript = _transcript_horizon(now, project_dir, settings, ids)
    files = _capture_files(capture)
    if not files:
        return transcript, _item("capture_age", "no_data"), _item("capture_size", "no_data")
    index = _walk_capture(files, ids, now)
    return (
        transcript,
        _age_horizon(files, index, now, retention_days),
        _size_horizon(files, index, now, capture, backups, max_bytes),
    )


# --- command line ------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The rollup ledger: one row of names and counts per session.")
    sub = parser.add_subparsers(dest="command", required=True)
    fill = sub.add_parser("backfill", help="build rows for every session still on disk")
    fill.add_argument("--capture", help="capture file (default: the plugin capture)")
    fill.add_argument("--project-dir", help="Claude Code transcript directory (default: this project's)")
    fill.add_argument("--dry-run", action="store_true", help="count what would change, write nothing")
    args = parser.parse_args(argv)
    capture = Path(args.capture) if args.capture else capture_paths.default_plugin_capture()
    if args.project_dir:
        project_dir: Path | None = Path(args.project_dir)
    else:
        import agent_usage_report  # noqa: PLC0415  # the report module loads only for the CLI

        project_dir = agent_usage_report.default_project_dir()
    try:
        count, unreadable = backfill(capture, project_dir, dry_run=args.dry_run)
    except (OSError, ValueError) as error:
        print(f"rollup_ledger: backfill wrote nothing ({type(error).__name__})", file=sys.stderr)
        return 1
    prefix = "would add" if args.dry_run else "added"
    print(
        f"{prefix} {count.added}, replaced {count.replaced}, unchanged {count.unchanged}, "
        f"skipped {count.skipped} (closed weeks), unreadable {unreadable}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
