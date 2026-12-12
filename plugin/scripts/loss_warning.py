"""The data-loss warning: what the days-left figures of `rollup_ledger.days_left` mean for the user.

Pure python apart from `main`, the command line the plugin runs at session start. `warn` lines say data is deleted within `WARN_DAYS` days and its sessions are not all in
the rollup ledger; `info` lines say the same for data the ledger already holds (detail is lost, not history);
`unknown` lines say the setting could not be read. When no scope sets `cleanupPeriodDays` the figure uses Claude Code's
default of `DEFAULT_CLEANUP_DAYS` and says so, but only when a transcript exists to count. The managed settings file read is the single documented one (`rollup_ledger.managed_settings_path`): a
`managed-settings.d` drop-in directory, the macOS configuration profile and the Windows registry are not read, so a
`cleanupPeriodDays` set only there is not seen and the default is assumed. A line never holds a path, a session id or a project name: only fixed
words and whole numbers.
"""

from __future__ import annotations

import argparse
import dataclasses
import math
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import rollup_ledger as rl

if TYPE_CHECKING:
    from collections.abc import Sequence

WARN_DAYS = 10  # fewer days left than this warns: 11 and 10 do not, 9 does
DEFAULT_CLEANUP_DAYS = 30  # Claude Code's documented default when cleanupPeriodDays is not set

_LABELS = {
    "transcript": "the oldest Claude Code transcript",
    "capture_age": "the oldest capture file (retention by age)",
    "capture_size": "the oldest capture file (rotation by size)",
}
_FIXES = {
    "transcript": "raise cleanupPeriodDays in your Claude Code settings",
    "capture_age": "raise the retentionDays option",
    "capture_size": "raise the backups option",
}
_ROLLUP_COMMAND = "rollup_ledger.py backfill"  # a script of the plugin's scripts directory; no path is printed
_ROLLUP_FIX = f"run `{_ROLLUP_COMMAND}` (plugin README) to keep its sessions in the ledger"
_SCOPE_NAMES = frozenset(rl.SETTINGS_SOURCES)


@dataclasses.dataclass(frozen=True)
class Line:
    level: str  # "warn" | "info" | "unknown"
    text: str


def _days(count: int) -> str:
    count = min(max(count, 0), rl.MAX_DAYS_LEFT)
    return "1 day" if count == 1 else f"{count} days"


def _setting_unknown(settings: rl.SettingsRead) -> Line:
    scope = settings.scope if settings.scope in _SCOPE_NAMES else "a"
    what = "could not be read" if settings.detail == "unreadable" else "is not a whole number of days from 1 up"
    return Line(
        "unknown",
        f"transcript deletion date unknown: cleanupPeriodDays in the {scope} settings {what}",
    )


def _label(settings: rl.SettingsRead, source: str) -> str:
    if source == "transcript" and settings.source == "default":
        return f"{_LABELS[source]} (cleanupPeriodDays is not set; at the default of {DEFAULT_CLEANUP_DAYS} days)"
    return _LABELS[source]


def _line(item: rl.Horizon, settings: rl.SettingsRead) -> Line | None:
    if item.reason == "unknown_setting":
        return _setting_unknown(settings)
    if item.days_left is None:  # no data, or never deleted
        return None
    label = _label(settings, item.source)
    unrolled = item.unrolled_days_left
    if unrolled is not None and unrolled < WARN_DAYS:
        return Line(
            "warn",
            f"{label} is deleted in {_days(unrolled)} and holds sessions the ledger lacks: {_FIXES[item.source]} or {_ROLLUP_FIX}",
        )
    if item.rolled_up and item.days_left < WARN_DAYS:
        return Line(
            "info",
            f"{label} goes in {_days(item.days_left)}; its sessions are in the rollup ledger: detail is lost, not history",
        )
    return None


def lines_for(horizons: Sequence[rl.Horizon], settings: rl.SettingsRead) -> list[Line]:
    """The lines for the horizons `days_left` returned, in their order; empty when there is nothing to say."""
    return [line for item in horizons if (line := _line(item, settings)) is not None]


def effective_settings(settings: rl.SettingsRead) -> rl.SettingsRead:
    """`settings`, or the labelled default when no scope sets `cleanupPeriodDays` (a scope that is unreadable or invalid
    stays unknown: its figure is not guessed)."""
    if settings.cleanup_period_days is None and settings.detail == "unset":
        return rl.SettingsRead(DEFAULT_CLEANUP_DAYS, "default")
    return settings


def assess(
    now: float,
    capture: Path,
    project_dir: Path | None,
    scopes: Sequence[tuple[str, Path]],
    retention_days: int,
    backups: int,
    max_bytes: int,
) -> list[Line]:
    """Read the settings scopes, compute the horizons and return the lines. Deletes and moves nothing."""
    if not math.isfinite(now):
        return []
    settings = effective_settings(rl.read_settings(scopes))
    horizons = rl.days_left(now, capture, project_dir, settings, retention_days, backups, max_bytes)
    out = lines_for(horizons, settings)
    # The default is said only where it counts a transcript: with none on disk it changes no figure, so the line is noise.
    if settings.source == "default" and any(h.source == "transcript" and h.reason != "no_data" for h in horizons):
        out.append(
            Line(
                "info",
                f"cleanupPeriodDays is not set in any settings file: counted at the default of {DEFAULT_CLEANUP_DAYS} days",
            )
        )
    return out


def _whole(text: str) -> int:
    value = int(text)
    if not 0 <= value <= 36500:  # the plugin's option bound
        raise argparse.ArgumentTypeError("must be a whole number from 0 to 36500")
    return value


def main(argv: list[str] | None = None) -> int:
    """`python3 -B loss_warning.py --capture PATH [--retention-days N] [--backups N]`, run in the project directory.

    Prints one `level: text` line per line of `assess`, nothing when there is none. Any fault is exit 1 with nothing
    printed: the plugin shows no notice then, and the doctor says what is wrong. Writes and deletes nothing."""
    parser = argparse.ArgumentParser(prog="loss_warning.py")
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--retention-days", type=_whole, default=365)
    parser.add_argument("--backups", type=_whole, default=100)
    args = parser.parse_args(argv)
    try:
        import agent_usage_report  # noqa: PLC0415
        import doctor_checks  # noqa: PLC0415
        from agent_telemetry import DEFAULT_MAX_BYTES  # noqa: PLC0415

        lines = assess(
            time.time(),
            args.capture,
            agent_usage_report.default_project_dir(),
            rl.settings_scopes(Path.cwd(), doctor_checks.claude_config_dir()),
            args.retention_days,
            args.backups,
            DEFAULT_MAX_BYTES,
        )
    except Exception:  # a fault is no notice, never a traceback
        return 1
    for line in lines:
        sys.stdout.write(f"{line.level}: {line.text}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
