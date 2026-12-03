// The spend-budget alert of the status line: the window's spend so far (the script's answer at session start plus the
// positive steps of `session.measure` cost readings) against the budget, as one text segment of the cache line. Pure:
// no engine call, no capture read. The text holds fixed words, the window word and dollar amounts, nothing else.

import { WINDOWS, type BudgetWindow } from './spendBudget'

export const WARN_PERCENT = 80
const MICRO = 1_000_000
const MAX_ROLLOVER_STEPS = 1000

// What `spend_budget.py status` prints: one JSON line. `start` and `end` are the window's instants in seconds.
export type SpendStatus = { window: BudgetWindow; amountMicros: number; spendMicros: number; start: number; end: number }

// The status line, or undefined for anything else: wrong version, an unknown window, a non-integer, a zero or
// negative amount (a percentage of it cannot be taken), a negative spend, or a window that does not run forward.
export function parseStatus(text: unknown): SpendStatus | undefined {
  if (typeof text !== 'string') return undefined
  let raw: unknown
  try {
    raw = JSON.parse(text.trim())
  } catch {
    return undefined
  }
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return undefined
  const o = raw as Record<string, unknown>
  const { window, amount_micros: amount, spend_micros: spend, start, end } = o
  if (o.v !== 1 || typeof window !== 'string' || !WINDOWS.includes(window)) return undefined
  if (typeof amount !== 'number' || !Number.isSafeInteger(amount) || amount <= 0) return undefined
  if (typeof spend !== 'number' || !Number.isSafeInteger(spend) || spend < 0) return undefined
  if (typeof start !== 'number' || typeof end !== 'number' || !Number.isFinite(start) || !Number.isFinite(end) || !(end > start)) return undefined
  return { window: window as BudgetWindow, amountMicros: amount, spendMicros: spend, start, end }
}

// `$12.35` for 12,345,000 micro-dollars: to the cent, half up, in integers (spend_budget.py `dollars_text`).
export function dollarsText(micros: number): string {
  const cents = (BigInt(micros) + 5000n) / 10_000n
  return `$${cents / 100n}.${String(cents % 100n).padStart(2, '0')}`
}

// The segment for `spend` of `amount` micro-dollars: none under 80%; `budget 84% $42.10 of $50.00 week` from 80% up to
// 100%; `OVER budget $51.20 of $50.00 week` from 100%. Integer arithmetic, so the edges are exact. An amount of 0 or
// less, or a spend that is not a whole number, gives none.
export function budgetSegment(spendMicros: number, amountMicros: number, window: BudgetWindow): string | undefined {
  if (!Number.isSafeInteger(amountMicros) || amountMicros <= 0 || !Number.isSafeInteger(spendMicros) || spendMicros < 0) return undefined
  const spend = BigInt(spendMicros)
  const amount = BigInt(amountMicros)
  const tail = `${dollarsText(spendMicros)} of ${dollarsText(amountMicros)} ${window}`
  if (spend >= amount) return `OVER budget ${tail}`
  if (spend * 100n >= BigInt(WARN_PERCENT) * amount) return `budget ${(spend * 100n) / amount}% ${tail}`
  return undefined
}

// The first instant (seconds) of the window after the one that starts at `startSeconds`, from calendar dates in the
// machine's zone, never by adding a fixed number of seconds (a week across a daylight-saving change is 167 or 169 hours).
export function nextWindowStart(startSeconds: number, window: BudgetWindow): number {
  const at = new Date(startSeconds * 1000)
  const [y, m, d] = [at.getFullYear(), at.getMonth(), at.getDate()]
  const next = window === 'day' ? new Date(y, m, d + 1) : window === 'week' ? new Date(y, m, d + 7) : new Date(y, m + 1, 1)
  return next.getTime() / 1000
}

// The window's running sum. Lifecycle (each edge has a test in plugin/tests/spendAlert.test.ts):
//   status (base and sum): `begin` sets it, `clear` drops it, a new session and a compaction keep it, a rollover
//   restarts the sum at 0 and moves the window on.
//   last (the previous cost reading of the session): `newSession` forgets it, everything else keeps it.
export class SpendTracker {
  private status: { window: BudgetWindow; amount: number; sum: number; end: number } | undefined
  private last: number | undefined

  get isActive(): boolean {
    return this.status !== undefined
  }

  // The script's answer: the sum starts at its spend. A window that already ended restarts at 0 on the next `advance`.
  begin(status: SpendStatus): void {
    this.status = { window: status.window, amount: status.amountMicros, sum: status.spendMicros, end: status.end }
  }

  clear(): void {
    this.status = undefined
  }

  // A new conversation: its first reading is a baseline, not a step.
  newSession(): void {
    this.last = undefined
  }

  // Restarts the sum at 0 when `nowSeconds` is past the window's end, moving the window on until it holds the moment.
  advance(nowSeconds: number): void {
    const s = this.status
    if (s === undefined) return
    if (!Number.isFinite(nowSeconds)) return
    if (nowSeconds < s.end) return
    s.sum = 0
    // A calendar that cannot answer (an instant out of range) or a window start that is absurdly far behind leaves no
    // budget rather than a loop: the steps are bounded.
    for (let steps = 0; nowSeconds >= s.end; steps++) {
      const next = nextWindowStart(s.end, s.window)
      if (steps >= MAX_ROLLOVER_STEPS || !Number.isFinite(next) || !(next > s.end)) {
        this.status = undefined
        return
      }
      s.end = next
    }
  }

  // A `session.measure` reading of the session's running cost in dollars. The first reading and any drop are a new
  // baseline and add nothing; a rise adds its step. Without a status the reading is only remembered.
  measure(usd: unknown): void {
    if (typeof usd !== 'number' || !Number.isFinite(usd) || usd < 0) return
    const micros = Math.round(usd * MICRO)
    if (this.last !== undefined && micros > this.last && this.status !== undefined) this.status.sum = Math.min(Number.MAX_SAFE_INTEGER, this.status.sum + micros - this.last)
    this.last = micros
  }

  segment(): string | undefined {
    const s = this.status
    return s === undefined ? undefined : budgetSegment(s.sum, s.amount, s.window)
  }
}
