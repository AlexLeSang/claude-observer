---
name: usage-reflection
description: Answers questions about the user's own Claude usage from this project's captured telemetry - where spend or quota went, why a session was expensive, context fill and compaction, plugin, skill or hook overhead; what the plugin's cache line or a subagent alert means.
---

# Usage reflection

Answer from this project's own capture, through one runner. Never start the receiver, never read capture or log files yourself.

## Run a view

Run from the project directory, with the absolute plugin path, unquoted, view first:

`<python> -B ${CLAUDE_PLUGIN_ROOT}/scripts/reflect_report.py <view> [--limit N] [--json]`

`<python>` is `python3`; if that is missing or older than 3.10, `python`, then `py -3`. `--limit` defaults to 5 rows per list.

For `plugins`, `subagents`, `skills` and `sessions`, add `--json`: the view prints one JSON document (after the `source:` line) with a named field for each figure of the text view, no column width or row cap; a subagent, model or tool name over 64 characters ends in an ellipsis as in the text, but a skill name over 64 characters is cut at 64 with no ellipsis; in either case two long names that share their start can be one row (for skills, distinct long names merge into one row), while session ids are whole. Read it by its field names and quote a value as given; `null` is a figure that does not exist (the text shows `-`), a `message` field holds the one line the text prints for an empty view, and `--limit` there caps only the sessions of `subagents`, `skills` and `sessions`. Only those four views take `--json` (the runner exits 2 for the others).

For "this week", "since Monday" or any other period, add `--since T` and/or `--until T` after the view to the same command, instead of adding rows up by hand. `T` is an ISO-8601 date or time (`2026-10-01`, `2026-10-01T09:30:00Z`); a date alone means 00:00 UTC, so `--until 2026-10-08` leaves out most of that day; a value with no zone is UTC; both ends are inclusive. Only `sessions`, `subagents`, `models`, `tickets`, `prompts` and `digest` take them (the runner exits 2 for the other views). Name the window you passed in the answer (`sessions` and `models` print it on a `window:` line, `tickets` and `digest` in their heading; `subagents` and `prompts` print none), and quote the note when requests with no usable timestamp were kept in the window. `digest` without a window is the last 7 days. Pick views by the question:

| Question | Views | Read |
| --- | --- | --- |
| Where did spend or quota go, which session, subagent, model or ticket; which prompts cost the most (subagents they dispatched counted); which sessions carry a decision hint or cache misses (the blocks under `sessions`; subagent misses matched by token counts are a lower bound); what the last 7 days looked like; what failed calls, repeated failing calls, interrupted turns and the permission mode look like beside a session's cost, and how sessions before and after a date compare (friction, not quality) | `sessions`, `subagents`, `models`, `tickets` (only if the project has a kanban board), `prompts`, `digest`, `value` | `${CLAUDE_PLUGIN_ROOT}/skills/usage-reflection/references/spend.md` |
| Context fill, compaction, what is loaded before the first prompt | `context`, `fixed-context` | `${CLAUDE_PLUGIN_ROOT}/skills/usage-reflection/references/context.md` |
| Plugin, skill or hook overhead; which hook fails, which tool error keeps recurring | `skills`, `plugins`, `friction` | `${CLAUDE_PLUGIN_ROOT}/skills/usage-reflection/references/overhead.md` |

Read only the one reference file that matches the question, by its absolute path above, before you read the numbers: it lists the readings that mislead. Run only the views you need.

## Quota pace

For "how much of my five-hour or weekly quota is used, and is that ahead of the clock": run `python3 -B ${CLAUDE_PLUGIN_ROOT}/scripts/quota_report.py --pace` (same `<python>` rule; it reads no transcript and no capture). It prints used % next to elapsed % for each window from this machine's latest reading, with the reading's age. To see only the reading and its age, run `python3 -B ${CLAUDE_PLUGIN_ROOT}/scripts/quota_latest.py`. Say `stale` when the age is over 360 s, say a `reset` window has no current figure, and say `unknown` when no reading exists. Used above elapsed means the window is being spent faster than it runs; that is a reading, not a prediction. For the five-hour window it also prints one linear line ("at this pace you reach N% at reset / 100% at HH:MM UTC") with its backtest beside it: quote it only with that label and the backtest result (no method beat assuming no growth, and this pace overshot), say it is arithmetic and not a forecast, and say so when it prints "no line". Give no hours left of your own and never extrapolate further.

## The cache line and subagent alerts

For "what is the cache line under my prompt, how long is my cache warm, what does a cold return cost" and for "why did a subagent alert fire": run no view; these are live on the user's screen, not in a report. Explain from the line or alert text the user pastes, and only from it. `cache main 1h, 59m left, cold $1.00` is the lifetime in force, the time left and the estimated dollar price of a cold return; `URGENT` starts 1 minute before a 5-minute cache expires and 10 minutes before a 1-hour cache expires; `EXPIRED` keeps the price; `5m?` and `lifetime unknown: 5m assumed` mean the lifetime could not be read and 5 minutes is assumed. It is an estimate, not a bill, and it says nothing about whether returning is worth it. A subagent alert says one subagent passed its size limit (tokens) or its time limit (active hours); say whether the text calls the limit the default or the user's own, and that each alert fires at most once per subagent (a restart before the tally is saved can repeat it) and stops nothing. To change the limits, hand over to the `calibrate-alerts` skill. To turn the line or the alerts off, the plugin options are `cacheLine` and `subagentAlerts`. Never advise stopping a subagent or sending a keepalive.

## When the runner stops

- Exit 3 with a message saying no plugin capture was found, or that the file is not a plugin capture (the message names no path): the plugin's `capture` option may be customised. Ask the user for their capture path and pass `--capture PATH`, only a path the user gave you in this conversation, never one found in another project or by searching.
- Exit 3 because the project label matched none of the sessions, or there is no kanban board: say so and stop; do not try other files.
- Exit 2: the view is not one of the list above, or the report rejected an argument or the project label (the message on stderr says which).
- Any other code (for example 1 after a crash or timeout), or exit 3 saying Python is too old: quote stderr and stop.

## Answer rules

- Use only this project's data. The first output line, `source: <capture> view: --<view>`, names where each number came from; cite the view and source for every number.
- Without a project label the output has a `warning: --all-projects reads every project's data` line; the capture is already this project's, so it is not a finding. With a label it has `project filter: <label> -- kept N by label, M by session; dropped K` instead: the dropped records belong to other projects and are not counted.
- Lead with the findings that would change what the user does next. Each is a number, why it matters and one concrete action.
- Do not recommend a model or effort change: these views show what a setting spends, never whether its answers were better.
- A `sessions` hint line is quoted as printed, with its session label and the count of sessions it fires on; say what it counts, never what it means for the future.
- Say when a figure is partial, a lower bound (`$x+`, requests without cost) or unpriced, and when the current session is still growing.
- Quote a figure exactly as printed, with its unit and the scope of its row (the rows shown, or the whole capture); never round or restate it (`26.9K` is not `32K`, `21.5%` is not `20%`), and report a range as the range, never as its top figure. The reference file's "Units and scope" list says what each column counts.
