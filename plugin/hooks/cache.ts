// The cache tracker: for the main session and each subagent, one record with
// the lifetime in force, the expiry, the cold-return price, and from them a state and the values a
// line would show. Pure and clock-free: every time is a number of seconds the caller passes in, and
// the lifetime comes from a reader the caller passes per step (lifetime.ts). It draws nothing and
// calls no engine API; the status line is slice 2.
//
// Held per cache: the loop's key, a first-seen number, the lifetime class, the expiry, the price in
// cents and whether the lifetime is assumed. No path, id (the key is an opaque map key and is not in a
// view), model name, prompt, tool text or subagent description.

import { coldReturnCents, formatCents, usdToCents } from './prices'
import type { Lifetime } from './lifetime'

export const MAIN_KEY = 'main'
export function agentKey(agentId: string): string {
  return `agent:${agentId}`
}

type Life = '5m' | '1h'
const TTL_SECONDS: Record<Life, number> = { '5m': 300, '1h': 3600 }
const MAX_TTL_SECONDS = 3600
// The most stale begins of unstopped subagents kept: the oldest go first.
const MAX_STALE_BEGINS = 200
// Urgent from this long before expiry, on the cache's own lifetime (D4).
const URGENT_LEAD_SECONDS: Record<Life, number> = { '5m': 60, '1h': 600 }
// The repaint period of the idle clock (D5): every shown value is for the next repaint.
export const REPAINT_SECONDS = 5
// The plan-limit window percentage at which the reason can show (D8 C).
const PLAN_LIMIT_PERCENT = 100

type CacheState = 'warm' | 'urgent' | 'expired'

// Warm, urgent (at most the lead left) or expired (`now` at or past the expiry). A pure function of
// (expiry, lifetime, now).
export function cacheState(expiry: number, life: Life, now: number): CacheState {
  if (now >= expiry) return 'expired'
  return expiry - now <= URGENT_LEAD_SECONDS[life] ? 'urgent' : 'warm'
}

// Whole minutes from 10 minutes up, otherwise m:ss; never rounds up.
export function formatLeft(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds))
  if (whole >= 600) return `${Math.floor(whole / 60)}m`
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`
}

export type StepUsage = {
  input_tokens: unknown
  output_tokens: unknown
  cache_read_input_tokens: unknown
  cache_creation_input_tokens: unknown
  model?: unknown
  speed?: unknown
}

type Cache = {
  isMain: boolean
  order: number
  life: Life
  isAssumed: boolean
  // A resumed session's seed: expired whatever the clock says, no lifetime known.
  isSeed: boolean
  expiry: number
  // The end of the latest step that wrote this cache: the drop of an unstopped subagent counts from it too.
  lastEndAt: number
  priceCents: number | undefined
  // When a subagent's stop was seen; a stopped one is dropped once its cache expires.
  stoppedAt: number | undefined
  // The subagent's `sub<N>` label (subLabels.ts), set by the line's adapter; never an id.
  label: string | undefined
}

export type Reason = 'plan-limit' | 'unknown'

// What a line would show for one cache at one repaint instant. Labels and numbers only.
export type CacheView = {
  isMain: boolean
  // First-seen order among the caches of this session (the label is `label`).
  order: number
  // `5m`, `1h`, `5m?` (assumed), or undefined for a resume seed.
  lifeLabel: '5m' | '1h' | '5m?' | undefined
  // The state at the next repaint: `now` plus the margin.
  state: CacheState
  // The real expiry, and the moment urgent starts, in seconds.
  expiresAt: number
  urgentAt: number
  // Shown seconds left: expiry - now - margin, floored; 0 once expired.
  secondsLeft: number
  // `59m left`, `4:10 left`, `URGENT 1:00 left` or `EXPIRED`.
  timeText: string
  // `$0.63`, or `$?` for a model the table does not list.
  priceText: string
  // `past plan limit: 5m cache` or `lifetime unknown: 5m assumed` applies (the line's wording is slice 2's).
  reason: Reason | undefined
  isStopped: boolean
  // `sub<N>` for a subagent whose label is known; undefined for main and for an unlabelled subagent.
  label: string | undefined
}

export class CacheTracker {
  private caches = new Map<string, Cache>()
  // Per loop, the earliest time seen for its next request: the previous step's end, the prompt's
  // submission or the parent's spawn call. Absent means the loop is not tracked until its next step.
  private begins = new Map<string, number>()
  private reads = new Map<string, number>()
  // Loops whose cache was dropped: the begin is kept (a running subagent's next step still needs it) but marked stale
  // (a spawn's or resume's noteBegin replaces it). Value: when the stale begin is pruned, one lifetime after the drop
  // of a stopped subagent; `Infinity` for an unstopped one (bounded by count, MAX_STALE_BEGINS).
  private staleBegins = new Map<string, number>()
  // When each subagent's stop was seen: a read in flight when it came must not wipe it, and a first read that
  // lands after the stop has no cache yet to carry it.
  private stops = new Map<string, number>()
  // A subagent's begin while it has no cache (a spawn that has not stepped, a step while the line was off, a first
  // step in flight): never stepping and never stopping must not keep it for ever. Value: when it is pruned, one longest
  // lifetime after the begin (a cache begun then is expired whatever its lifetime).
  private idleBegins = new Map<string, number>()
  // True once the main loop's turn is over: only then does a prompt's time replace the noted begin.
  private isMainIdle = false
  private readCount = 0
  private nextOrder = 0
  private maxPercent: number | undefined

  // A new session: nothing carries over.
  reset(): void {
    this.caches.clear()
    this.begins.clear()
    this.reads.clear()
    this.staleBegins.clear()
    this.stops.clear()
    this.idleBegins.clear()
    this.isMainIdle = false
    this.maxPercent = undefined
    this.nextOrder = 0
  }

  // The latest `session.measure`'s windows (percent used each). Not a lifetime: it changes only
  // whether the reason can show (D8 C); one that is not a finite number is ignored.
  setMeasure(percents: readonly unknown[]): void {
    let highest: number | undefined
    for (const p of percents) {
      if (typeof p === 'number' && Number.isFinite(p) && (highest === undefined || p > highest)) highest = p
    }
    this.maxPercent = highest
  }

  // The loop's next request begins no earlier than `at`; the earliest time noted since the last step wins.
  noteBegin(key: string, at: number): void {
    if (!Number.isFinite(at)) return
    // A begin left by a dropped cache is stale: the new one replaces it. So is a begin that predates the loop's stop
    // (the old step end): the first begin noted after the stop is a resume's and the resume's first step is warm from
    // it; later ones leave it, the earliest since the stop wins.
    const begin = this.begins.get(key)
    const stop = this.stops.get(key)
    if (begin === undefined || this.staleBegins.has(key) || (stop !== undefined && begin <= stop)) {
      this.begins.set(key, at)
      this.staleBegins.delete(key)
      this.markIdleBegin(key, at)
    }
  }

  // A subagent's begin with no cache behind it is pruned an hour on; one with a cache has the cache's own drop.
  private markIdleBegin(key: string, at: number): void {
    if (key !== MAIN_KEY && !this.caches.has(key)) this.idleBegins.set(key, at + MAX_TTL_SECONDS)
    else this.idleBegins.delete(key)
  }

  // The main loop's turn finished: nothing is in flight, so the next prompt starts the next request.
  turnEnded(): void {
    this.isMainIdle = true
  }

  // A prompt entered the main session. While a turn runs (a step may be in flight, the prompt queued) the
  // earliest begin stays: moving it forward would show more time than there is. Once the turn has ended, or
  // when no begin is known, the prompt's time is the next request's begin, and the finished turn's last step
  // end no longer says when it begins.
  promptSubmitted(at: number): void {
    if (!Number.isFinite(at)) return
    if (this.begins.has(MAIN_KEY) && !this.isMainIdle) return
    this.begins.set(MAIN_KEY, at)
    this.isMainIdle = false
  }

  // A step of the loop `key` ended at `endAt`. `usage` is the response's (null: no response, nothing
  // changes); `readLifetime` is read once, after the step, and is the lifetime's only source. A step
  // whose begin was never seen leaves the loop untracked until its next one.
  async stepEnd(key: string, endAt: number, usage: StepUsage | null, readLifetime: () => Promise<Lifetime>): Promise<void> {
    if (!Number.isFinite(endAt)) return
    // A step of the main loop means a turn is running.
    if (key === MAIN_KEY) this.isMainIdle = false
    const begin = this.begins.get(key)
    // The next request begins no earlier than this step's end.
    this.begins.set(key, endAt)
    this.staleBegins.delete(key)
    this.markIdleBegin(key, endAt)
    // A step after the stop, response or not, is a resumed run: the stop no longer holds, so an older read that
    // lands later cannot mark the run stopped.
    this.clearStopBefore(key, endAt)
    if (usage === null || begin === undefined) return
    const mine = ++this.readCount
    this.reads.set(key, mine)
    // A step in flight protects the cache it will rewrite from a paint's drop: its end counts as the latest
    // step end, and a stop seen before it (a resumed run) no longer holds.
    const live = this.caches.get(key)
    if (live !== undefined) {
      live.lastEndAt = Math.max(live.lastEndAt, endAt)
    }
    let read: Lifetime
    try {
      read = await readLifetime()
    } catch {
      read = 'unknown'
    }
    // A newer step of this loop, or a reset, took over while the read ran.
    if (this.reads.get(key) !== mine) return
    // This read has settled: the key no longer holds its cache back from a paint's drop.
    this.reads.delete(key)
    const isAssumed = read === 'unknown'
    const life: Life = read === '1h' ? '1h' : '5m'
    const isFast = usage.speed === 'fast'
    const priceCents = coldReturnCents(
      usage.model,
      {
        input: usage.input_tokens,
        cacheRead: usage.cache_read_input_tokens,
        cacheWrite: usage.cache_creation_input_tokens,
        output: usage.output_tokens,
      },
      life,
      isFast,
    )
    const before = this.caches.get(key)
    // The key has a cache now: its own drop bounds the begin.
    this.idleBegins.delete(key)
    // A stop seen at or after this step's end still holds; a later step (a resumed run) clears it.
    const stop = this.stops.get(key)
    const isStopped = stop !== undefined && stop >= endAt
    if (!isStopped) this.stops.delete(key)
    this.caches.set(key, {
      isMain: key === MAIN_KEY,
      order: before?.order ?? this.nextOrder++,
      life,
      isAssumed,
      isSeed: false,
      expiry: Math.min(begin, endAt) + TTL_SECONDS[life],
      lastEndAt: endAt,
      priceCents,
      stoppedAt: isStopped ? stop : undefined,
      label: before?.label,
    })
  }

  // A stop seen before `endAt` is over: the loop ran again after it.
  private clearStopBefore(key: string, endAt: number): void {
    const stop = this.stops.get(key)
    if (stop !== undefined && stop < endAt) this.stops.delete(key)
    const cache = this.caches.get(key)
    if (cache?.stoppedAt !== undefined && cache.stoppedAt < endAt) cache.stoppedAt = undefined
  }

  // The loop's cache is not kept (the line is off): its begin stays, so the first step after a switch back on is
  // tracked. A read in flight for it is dropped.
  forget(key: string): void {
    this.caches.delete(key)
    this.reads.delete(key)
    this.stops.delete(key)
    // A begin the step above left unmarked (the cache existed then) gets its idle mark now, so it is pruned.
    const begin = this.begins.get(key)
    if (begin !== undefined && !this.staleBegins.has(key)) this.markIdleBegin(key, begin)
  }

  // The label the shared numbering gave this subagent (only `sub` and digits is kept). A cache that is
  // not tracked yet or is the main one takes none.
  setLabel(key: string, label: string | undefined): void {
    const cache = this.caches.get(key)
    if (cache === undefined || cache.isMain) return
    cache.label = label !== undefined && /^sub[1-9][0-9]{0,6}$/.test(label) ? label : undefined
  }

  // The engine said the subagent stopped. With a cache it stays until the cache expires (a resumed run can read it).
  // With a first read in flight the stop is kept for
  // the read to land on. With neither there is nothing to carry: no stop is kept and the begin goes stale (pruned
  // after the shortest lifetime, as nothing was cached).
  subagentStopped(key: string, at: number): void {
    if (key === MAIN_KEY || !Number.isFinite(at)) return
    const cache = this.caches.get(key)
    if (cache !== undefined && !cache.isMain) {
      this.stops.set(key, at)
      cache.stoppedAt = at
      return
    }
    if (this.reads.has(key)) {
      this.stops.set(key, at)
      return
    }
    if (this.begins.has(key)) {
      this.staleBegins.set(key, at + TTL_SECONDS['5m'])
      this.idleBegins.delete(key)
    }
  }

  // D12: a resumed or forked session whose input says its prompt cache is likely expired shows the
  // main cache as expired with the engine's own price; anything else (false, absent, not a boolean)
  // shows nothing. The caller passes the classic SessionStart input's two fields.
  seedResume(fields: { prompt_cache_likely_expired?: unknown; estimated_cache_write_usd?: unknown }): void {
    if (fields.prompt_cache_likely_expired !== true) return
    this.caches.set(MAIN_KEY, {
      isMain: true,
      order: this.nextOrder++,
      life: '5m',
      isAssumed: false,
      isSeed: true,
      expiry: -Infinity,
      lastEndAt: -Infinity,
      priceCents: usdToCents(fields.estimated_cache_write_usd),
      stoppedAt: undefined,
      label: undefined,
    })
  }

  // A stale begin goes one lifetime after its drop, and an idle one an hour after it was noted, so the maps do not
  // grow with the subagents. A running subagent's stale begin has no time (`Infinity`): its next step still needs it,
  // however long the steps are apart; those are bounded by count, the oldest dropped first.
  private pruneBegins(now: number): void {
    for (const [key, until] of this.staleBegins) {
      if (now >= until) {
        this.staleBegins.delete(key)
        this.begins.delete(key)
      }
    }
    // A subagent's begin that never got a cache is pruned an hour after it was noted (see `idleBegins`).
    for (const [key, until] of this.idleBegins) {
      if (now >= until) {
        this.idleBegins.delete(key)
        this.begins.delete(key)
      }
    }
    for (const key of this.staleBegins.keys()) {
      if (this.staleBegins.size <= MAX_STALE_BEGINS) break
      this.staleBegins.delete(key)
      this.begins.delete(key)
    }
  }

  // The moment a cache that was last written at `lastEndAt` and expires at `expiry` has been dead for a whole lifetime.
  private static heldUntil(cache: Cache): number {
    return Math.max(cache.expiry, cache.lastEndAt) + TTL_SECONDS[cache.life]
  }

  // The caches a line would show at `now`, main first and then in first-seen order; the ordering and
  // the cap of the line are slice 2's. A stopped subagent whose cache has expired is gone, and so is an unstopped one expired for a whole lifetime more (the map's bound; deleting while iterating a Map is safe).
  view(now: number, margin: number = REPAINT_SECONDS): CacheView[] {
    if (!Number.isFinite(now) || !Number.isFinite(margin)) return []
    const out: CacheView[] = []
    this.pruneBegins(now)
    for (const [key, cache] of this.caches) {
      // A stopped subagent whose cache has expired is gone; so is an unstopped one (its stop never signalled)
      // once a whole lifetime has passed since both its expiry and its latest step end (a step after a long gap
      // writes an already-expired cache, which the paint right after it must still show). Both leave the maps
      // too, so a session with many subagents does not grow without bound, and a later spawn's begin counts.
      const isGone = !cache.isMain && (cache.stoppedAt !== undefined ? now >= cache.expiry : now >= CacheTracker.heldUntil(cache))
      // A read in flight will rewrite this cache, so a gone-looking one is hidden, not dropped (its last step's read
      // may land after the stop). A read that never settles holds it only until a whole lifetime past its expiry.
      if (isGone && this.reads.has(key) && now < CacheTracker.heldUntil(cache)) continue
      if (isGone) {
        this.caches.delete(key)
        this.stops.delete(key)
        this.reads.delete(key)
        // The begin stays, marked stale, so a running subagent's next step is still tracked (EXPIRED). A stopped one's
        // is pruned a lifetime on (`pruneBegins`); an unstopped one's stays until its next step or a count bound.
        if (this.begins.has(key)) this.staleBegins.set(key, cache.stoppedAt !== undefined ? now + TTL_SECONDS[cache.life] : Infinity)
        continue
      }
      const state = cache.isSeed ? 'expired' : cacheState(cache.expiry, cache.life, now + margin)
      const secondsLeft = state === 'expired' ? 0 : Math.max(0, Math.floor(cache.expiry - now - margin))
      const left = formatLeft(secondsLeft)
      let reason: Reason | undefined
      if (cache.isAssumed) reason = 'unknown'
      else if (!cache.isSeed && cache.life === '5m' && this.maxPercent !== undefined && this.maxPercent >= PLAN_LIMIT_PERCENT) {
        reason = 'plan-limit'
      }
      out.push({
        isMain: cache.isMain,
        order: cache.order,
        lifeLabel: cache.isSeed ? undefined : cache.isAssumed ? '5m?' : cache.life,
        state,
        expiresAt: cache.expiry,
        urgentAt: cache.expiry - URGENT_LEAD_SECONDS[cache.life],
        secondsLeft,
        timeText: state === 'expired' ? 'EXPIRED' : state === 'urgent' ? `URGENT ${left} left` : `${left} left`,
        priceText: formatCents(cache.priceCents),
        reason,
        isStopped: cache.stoppedAt !== undefined,
        label: cache.label,
      })
    }
    return out.sort((a, b) => Number(b.isMain) - Number(a.isMain) || a.order - b.order)
  }
}
