// The per-project spend budget file as the mod reads it: `spend-budget.json` in the directory of the capture,
// `{"v": 1, "amount": 50, "window": "week"}`. The Python reader (scripts/spend_budget.py, `read_budget`) answers the
// same on every input of one shared table (plugin/tests/spendBudgetInputs.ts). Any wrong state is no budget:
// `undefined`, never an error.
//
// Not called by the mod at run time: the budget is read by the Python script (`spend_budget.py status`), and the mod
// gets its answer. `loadBudget` and `parseBudget` are kept as the TypeScript twin of that reader (spec B5, parity):
// the shared table pins that both give the same answer on every input. The window names and the types are used.

export const BUDGET_FILE = 'spend-budget.json'
export const MAX_BUDGET_BYTES = 65536
export const MAX_BUDGET_AMOUNT = 1e9
// The file is one flat object: a deeper nesting is refused by both readers (Python's parser gives up at a depth where
// JavaScript's does not), so they agree by this scan and not by each parser's own limit.
export const MAX_BUDGET_DEPTH = 16

export type BudgetWindow = 'day' | 'week' | 'month'
export type Budget = { amount: number; window: BudgetWindow }

export const WINDOWS: readonly string[] = ['day', 'week', 'month']

// The size of `text` as UTF-8 bytes: the file cap counts bytes, not UTF-16 units.
export function utf8Length(text: string): number {
  let bytes = 0
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i)
    if (c < 0x80) bytes += 1
    else if (c < 0x800) bytes += 2
    else if (c >= 0xd800 && c <= 0xdbff && i + 1 < text.length && text.charCodeAt(i + 1) >= 0xdc00 && text.charCodeAt(i + 1) <= 0xdfff) {
      bytes += 4
      i++
    } else bytes += 3
  }
  return bytes
}

// Whether `text` nests brackets deeper than MAX_BUDGET_DEPTH outside strings (spend_budget.py `too_deep` is the same scan).
export function tooDeep(text: string): boolean {
  let depth = 0
  let inString = false
  let escaped = false
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (inString) {
      if (escaped) escaped = false
      else if (c === '\\') escaped = true
      else if (c === '"') inString = false
    } else if (c === '"') inString = true
    else if (c === '[' || c === '{') {
      if (++depth > MAX_BUDGET_DEPTH) return true
    } else if (c === ']' || c === '}') depth--
  }
  return false
}

// The budget the file's text holds: `v` 1, `amount` a JSON number above 0 and at most 1e9, `window` one of the three
// words or absent (week). A window that is present and not one of them is no budget: a typo never budgets the wrong period.
export function parseBudget(text: unknown): Budget | undefined {
  if (typeof text !== 'string' || utf8Length(text) > MAX_BUDGET_BYTES || tooDeep(text)) return undefined
  let raw: unknown
  try {
    raw = JSON.parse(text)
  } catch {
    return undefined
  }
  if (typeof raw !== 'object' || raw === null) return undefined
  const own = (key: string): unknown => (Object.prototype.hasOwnProperty.call(raw, key) ? (raw as Record<string, unknown>)[key] : undefined)
  if (own('v') !== 1) return undefined
  const amount = own('amount')
  if (typeof amount !== 'number' || !(amount > 0 && amount <= MAX_BUDGET_AMOUNT)) return undefined
  const window = Object.prototype.hasOwnProperty.call(raw, 'window') ? own('window') : 'week'
  if (!WINDOWS.includes(window as string)) return undefined
  return { amount, window: window as BudgetWindow }
}

// What `loadBudget` needs of the engine: the stat of the file (`kind` is what a link leads to, `isLink` says the path
// itself is one), a read, and whether git tracks the file.
export type BudgetIo = {
  stat: (path: string) => Promise<{ kind?: unknown; isLink?: unknown; size?: unknown }>
  read: (path: string) => Promise<unknown>
  isTracked: () => Promise<boolean>
}

// The budget in `dir`, or undefined: a missing file, a link, a directory or other non-file, a file past the cap, a
// tracked file, a failed stat, read or git question, or an invalid body. The guards are the calibration file's.
export async function loadBudget(io: BudgetIo, dir: string): Promise<Budget | undefined> {
  try {
    const path = `${dir}/${BUDGET_FILE}`
    const stat = await io.stat(path)
    if (stat.kind !== 'file' || stat.isLink !== false) return undefined
    if (typeof stat.size !== 'number' || !(stat.size <= MAX_BUDGET_BYTES)) return undefined
    const text = await io.read(path)
    // Python refuses a file with a byte order mark; an engine that decodes the read may strip it, and the text then
    // holds fewer bytes than the file (invalid bytes only ever make the text longer). A shorter text is no budget.
    if (typeof text === 'string' && utf8Length(text) < stat.size) return undefined
    const budget = parseBudget(text)
    if (budget === undefined || (await io.isTracked())) return undefined
    return budget
  } catch {
    return undefined
  }
}
