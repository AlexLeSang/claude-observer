// The appender's flags that come from the plugin's options and the flush's time budget.

// The capture's retention defaults: agent_telemetry.py's DEFAULT_RETENTION_DAYS and DEFAULT_BACKUPS, and the
// `retentionDays` and `backups` defaults of plugin.json, all pinned equal by a test.
export const DEFAULT_RETENTION_DAYS = 365
export const DEFAULT_BACKUPS = 100
// The largest value either option takes; anything above falls back to the default.
export const MAX_OPTION = 36500
// What the appender gets of its timeout for each step after the write: the git-exclude step ends this long before the
// timeout, for the interpreter start and exit, and the rollup step 300 ms before that, so the exclude step keeps a
// share. A step with no time left is skipped, and the next session's flush does it instead.
export const EXCLUDE_MARGIN_MS = 700
export const ROLLUP_MARGIN_MS = 1000

// An option that must be a whole number from 0 to MAX_OPTION: a number, or a string of digits (an option may arrive
// as text). Anything else (absent, negative, a fraction, text, too large) is the default; 0 keeps its meaning.
export function wholeOption(value: unknown, fallback: number): number {
  let parsed: number
  if (typeof value === 'number') parsed = value
  else if (typeof value === 'string' && /^[0-9]{1,6}$/.test(value)) parsed = Number(value)
  else return fallback
  return Number.isInteger(parsed) && parsed >= 0 && parsed <= MAX_OPTION ? parsed : fallback
}

// Seconds from the appender's start, with three decimals, by which a step must end: the append timeout less `margin`,
// never below 0.
function budget(appendMs: number, margin: number): string {
  return (Math.max(0, appendMs - margin) / 1000).toFixed(3)
}

// The flags after `--out <capture>`, on every flush.
export function appendFlags(appendMs: number, retentionDays: number, backups: number): string[] {
  return [
    '--retention-days',
    String(retentionDays),
    '--backups',
    String(backups),
    '--rollup-budget',
    budget(appendMs, ROLLUP_MARGIN_MS),
    '--exclude-budget',
    budget(appendMs, EXCLUDE_MARGIN_MS),
  ]
}
