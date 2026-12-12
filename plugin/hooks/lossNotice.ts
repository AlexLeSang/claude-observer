// The data-loss notice: at session start `scripts/loss_warning.py` is asked whether Claude Code transcripts or the
// capture's files are deleted within days and are not all in the rollup ledger. Each `warn:` line it prints is a notice;
// the first is toasted at most once a day (a stamp in $.store) and shown on the /observer pane. Nothing here throws, and
// any failure (no Python, a timeout, a non-zero exit, hostile output or a refused store) is no notice. The text is
// fixed words and whole numbers from the script, cleaned again here; no path or project name is printed.

export const LOSS_KEY_PREFIX = 'loss-notice:'
export const DAY_MS = 86_400_000
const LOSS_TIMEOUT_MS = 10_000
const MAX_OUTPUT = 20_000
const MAX_LINE = 300
const WARN_PREFIX = 'warn: '
// Anything outside printable ASCII is shown as a space: the text is fixed English words and whole numbers, so an
// allowlist drops controls, invisible and format characters, lone surrogates and every look-alike at once. The u flag
// makes an astral character one match.
const UNDRAWN = /[^\x20-\x7e]/gu

type Ran = { exitCode: number; stdout: string; isStdoutTruncated?: boolean }

export type LossDeps = {
  run: (argv: string[], options: { cwd: string; timeoutMs: number }) => Promise<Ran>
  store: { get: (key: string) => Promise<unknown>; set: (key: string, value: unknown) => Promise<void> }
  // false: nothing was shown (already shown in this process), so the notice is not stamped.
  toast: (text: string) => boolean | void
  now: () => number
}

export type LossArgs = {
  python: readonly string[]
  root: string
  home: string
  capture: string
  retentionDays: number
  backups: number
}

export function lossCommand(args: LossArgs): string[] {
  return [
    ...args.python,
    '-B',
    `${args.root}/scripts/loss_warning.py`,
    '--capture',
    args.capture,
    '--retention-days',
    String(args.retentionDays),
    '--backups',
    String(args.backups),
  ]
}

// The `warn: ` lines of the script's output, cleaned and cut. Output is data: never trusted to be a string.
export function parseLossWarnings(stdout: unknown): string[] {
  if (typeof stdout !== 'string') return []
  const out: string[] = []
  for (const line of stdout.slice(0, MAX_OUTPUT).split('\n')) {
    if (!line.startsWith(WARN_PREFIX)) continue
    const text = line.slice(WARN_PREFIX.length).replace(UNDRAWN, ' ').trim().slice(0, MAX_LINE)
    if (text !== '') out.push(text)
  }
  return out
}

// One line for the pane and the toast: the first warning, and how many more there are.
export function lossSummary(warnings: readonly string[]): string | undefined {
  if (warnings.length === 0) return undefined
  const more = warnings.length - 1
  // The count comes first: the pane cuts a line to its width, and the count must survive the cut.
  return more === 0 ? warnings[0] : `${warnings.length} warnings, run the doctor: ${warnings[0]}`
}

// True when no notice was stamped in the last day. A stamp that is not a finite number, or lies in the future (a
// clock set back, a hand-edited store), counts as no stamp: it must not silence the notice for good.
export function isNoticeDue(stamp: unknown, now: number): boolean {
  if (!Number.isFinite(stamp) || (stamp as number) > now) return true
  return now - (stamp as number) >= DAY_MS
}

// Returns the pane's line, or undefined when there is nothing to say. The toast goes out at most once a day.
export async function lossNotice(deps: LossDeps, args: LossArgs): Promise<string | undefined> {
  try {
    const ran = await deps.run(lossCommand(args), { cwd: args.home, timeoutMs: LOSS_TIMEOUT_MS })
    if (ran.exitCode !== 0 || ran.isStdoutTruncated === true) return undefined
    const line = lossSummary(parseLossWarnings(ran.stdout))
    if (line === undefined) return undefined
    const key = LOSS_KEY_PREFIX + args.capture
    let stamp: unknown
    try {
      stamp = await deps.store.get(key)
    } catch {
      // An unreadable stamp: the notice is due.
    }
    const now = deps.now()
    if (isNoticeDue(stamp, now)) {
      // Toast first: a toast that throws is not shown, so it is not stamped and the next session tries again.
      let isShown = false
      try {
        isShown = deps.toast(line) !== false
      } catch {
        // A refused toast: the pane still has the line.
      }
      // A clock that is not a number is never stamped: the stamp would hide the notice for good.
      if (isShown && Number.isFinite(now)) {
        try {
          await deps.store.set(key, now)
        } catch {
          // A refused store: the notice shows again next session, which is better than none.
        }
      }
    }
    return line
  } catch {
    return undefined
  }
}
