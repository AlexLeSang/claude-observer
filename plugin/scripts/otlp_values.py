"""The numeric and OTLP-log readers a ledger flush needs, split out of `agent_tool_report` so a flush does not load
the report module (and the transcript iterator behind it). `agent_tool_report` re-exports every name here, and the
refusal counter lives in this module only."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

API_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def _attr_value(value: object) -> Any:
    """Unwrap an OTLP AnyValue ({"stringValue": "x"} -> "x")."""
    if not isinstance(value, dict):
        return None
    return next(iter(value.values()), None)


def dicts(value: object) -> list[dict[str, Any]]:
    """The objects in a list, and nothing for a value that is not a list: an OTLP level a hostile or torn
    capture line gave another shape reads as empty instead of raising."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def otlp_attributes(value: object) -> dict[str, Any]:
    """`{key: unwrapped value}` for an OTLP attribute list, skipping any entry that is not an object with a
    string key; a missing or odd value reads as None."""
    return {a["key"]: _attr_value(a.get("value")) for a in dicts(value) if isinstance(a.get("key"), str)}


def sub_dict(value: dict[str, Any], key: str) -> dict[str, Any]:
    """`value[key]` when it is an object, else an empty dict."""
    inner = value.get(key)
    return inner if isinstance(inner, dict) else {}


# Largest value any numeric attribute may carry. A count, size, duration or percent
# above it is a corrupt or hostile record, not a measurement; a cost has its own, lower cap.
MAX_NUMBER = 1e15
MAX_COST_USD = 1e6

# Numbers that parsed but were refused (negative, non-finite, over the cap) since the last
# `reset_rejected()`. The report command prints a footer from it, so a dropped value is not silent.
_rejected = 0
# Fields refused through an `owner` (the dict a value was read from): (id(owner), field) -> owner. A
# report reads the same message field more than once (its prompt length, then its weight), and each
# read refuses it again, so a field is counted once per owner. The owner is kept here so its id is
# never reused by another dict while the run lasts.
_rejected_fields: dict[tuple[int, str], object] = {}


def reset_rejected() -> None:
    global _rejected  # noqa: PLW0603 - a per-process counter read by the report
    _rejected = 0
    _rejected_fields.clear()


def rejected_count() -> int:
    """How many values `as_number` has refused since the last `reset_rejected()`."""
    return _rejected


def forget_rejected_since(count: int) -> None:
    """Drops the refusals counted after `rejected_count()` returned `count`: a second pass over a subset of what a
    first pass read would count its refusals again."""
    global _rejected  # noqa: PLW0603 - a per-process counter read by the report
    _rejected = min(_rejected, count)


def _count_rejected(owner: object | None, field: str) -> None:
    global _rejected  # noqa: PLW0603 - a per-process counter read by the report
    if owner is not None:
        key = (id(owner), field)
        if key in _rejected_fields:
            return
        _rejected_fields[key] = owner
    _rejected += 1


def rejected_note(source: str = "capture") -> str | None:
    """A footer line for the report if `as_number` refused any value, else None. `source`
    is what the report read: `capture` (the default), `captures`, `transcripts` or `transcripts and capture`, so the note blames the
    right file."""
    if not _rejected:
        return None
    if source == "captures":
        # A mirrored event is read once per capture, so this counts readings, not distinct values.
        return (
            f"{_rejected:,} numeric reading(s) across the captures were negative, not finite or implausibly large "
            "and were left out of every total above (an event the plugin mirrored is read once per capture); "
            "a capture is corrupt or was posted to by something else."
        )
    if source == "transcripts":
        return (
            f"{_rejected:,} numeric value(s) in the transcripts were negative, not finite or implausibly large "
            "and were left out of every total above; a transcript is corrupt or was edited by something else."
        )
    if source == "transcripts and capture":
        return (
            f"{_rejected:,} numeric value(s) in the transcripts or the capture were negative, not finite or "
            "implausibly large and were left out of every total above; a transcript or the capture is corrupt or "
            "was edited by something else."
        )
    return (
        f"{_rejected:,} numeric value(s) in the capture were negative, not finite or implausibly large "
        "and were left out of every total above; the capture is corrupt or was posted to by something else."
    )


def as_number(value: object, cap: float = MAX_NUMBER, *, owner: object | None = None, field: str = "") -> float | None:
    """A numeric attribute, whether exported as a string (tool events), an int
    (proto3 JSON may string-encode those too) or a double; None if unreadable.

    Every attribute read through here (tokens, bytes, durations, percents, cost) is
    a non-negative quantity, so a negative, non-finite or over-`cap` value is refused
    as None and counted for `rejected_note`, instead of poisoning the totals. With `owner` (the
    dict the value came from) and `field`, a refusal is counted once per (owner, field) however
    often it is read."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str) and (not value.isascii() or "_" in value):
        return None  # float() would read "٣" or "1_0" as a number: an exporter writes neither
    try:
        number = float(value)  # type: ignore[arg-type]  # value is any object here; a TypeError or ValueError is caught below
    except OverflowError:  # an int too large for a float
        _count_rejected(owner, field)
        return None
    except (TypeError, ValueError):
        return None
    if math.isfinite(number) and 0 <= number <= cap:
        return number + 0.0  # -0.0 becomes 0.0
    _count_rejected(owner, field)
    return None


def as_cost(value: object) -> float | None:
    """`as_number` for a `cost_usd`, with the lower `MAX_COST_USD` cap."""
    return as_number(value, MAX_COST_USD)


def _event_name(record: Mapping[str, Any], attrs: Mapping[str, Any]) -> str | None:
    name = attrs.get("event.name")
    if isinstance(name, str):
        return name
    body = _attr_value(record.get("body"))
    if isinstance(body, str):
        return body.removeprefix("claude_code.")
    return None


def iter_log_events(payload: object) -> list[tuple[str | None, dict[str, Any]]]:
    """(event name, attributes) for every OTLP log record in a payload, with
    resource attributes merged underneath the record's own (as for metrics)."""
    out: list[tuple[str | None, dict[str, Any]]] = []
    if not isinstance(payload, dict):
        return out
    for resource in dicts(payload.get("resourceLogs")):
        resource_attrs = otlp_attributes(sub_dict(resource, "resource").get("attributes"))
        for scope in dicts(resource.get("scopeLogs")):
            for record in dicts(scope.get("logRecords")):
                attrs = {**resource_attrs, **otlp_attributes(record.get("attributes"))}
                out.append((_event_name(record, attrs), attrs))
    return out
