# Changelog

All notable changes to the `usage-observer` plugin. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions are the `version` in
`plugin/.claude-plugin/plugin.json`; release tags are `usage-observer--vX.Y.Z`.

## [Unreleased]

## [0.9.1] - 2026-12-27

Prices for Claude Opus 5.6 and Claude Sonnet 5.6, and a crash of `report --value` inside a running session. The report
views price when they run, so usage you already recorded on these models is priced as soon as you update.

One stored figure needs care: `quota_readings.py add` saves a price-weighted total with each reading, and 0.9.0 left the
5.6 models out of it. If you recorded readings in a week with 5.6 usage, the quota points and forecast of that week can
be wrong after the update. Delete those lines from `~/.claude/observer/quota-readings.jsonl` and record them again with
the same percentages and reset and `--ts` set to the original time (the transcripts must still be on disk), or take two
new readings next week.

### Fixed

- Claude Opus 5.6 and Claude Sonnet 5.6 had no price row. The usage, reasoning, skill-overhead, quota-share and
  cache-miss figures left their requests out, so totals that include them were too low, and the cache line showed `$?`
  as the cold-return price. Both are now priced at the published rates (the same as the 5.5 models), and Opus 5.6 in
  fast mode at twice the standard rate.
- `report --value` no longer ends with a traceback when a record is added to the capture while it is read, as happens
  inside a running session. The counts on its `project filter:` line are smaller: a second read that counted native
  tool records again is gone.

## [0.9.0] - 2026-12-12

History that outlives the capture, per-session friction next to cost, a warning before data is deleted, and
much faster report views on a large capture. No record shape was removed or changed: existing captures keep
working. Rotated captures are now kept for 365 days and up to 100 files; the `retentionDays` and `backups` options
set both.

### Added

- The doctor reads the `retentionDays` and `backups` options from the settings files, prints an `options` line, and
  says when a saved value is not a whole number from 0 to 36500 and the default is used instead; its disk and data-loss
  lines use the values the plugin uses.
- `report --value`: per session, failed calls per 100 by kind, repeated failing calls, interrupted turns (native
  `turn` records) and a permission-mode label beside its cost, grouped by model, subagent type and size band, with the
  caveat (friction, not quality), no score, and matched, cost-only and signals-only counts on every run. `--json`
  prints one document; `--change-date D` (UTC) compares sessions before and at or after a date with median and spread
  per side, excluding sessions that span it and printing `too few` under 5. The `usage-reflection` skill cites it.
- A rollup ledger, `agent-telemetry.rollup.jsonl` next to the capture: one row per session of names and counts
  only (models, efforts, subagent types, plugins, the error types of failed calls, token and request counts, cost, UTC times),
  kept after the capture is deleted. The plugin folds each written batch into it and closes a session's row at
  session end; `rollup_ledger.py backfill` builds rows for the sessions still in the capture (the data-loss warning
  names the command; plugin README, "Keeping history"). A batch that finds the ledger lock busy is spooled and folded by
  the next flush instead of dropped. Closed weeks are
  folded into weekly buckets of exact sums. The file is 0600 and kept out of git like the capture.
- `report --sessions` also lists sessions whose capture records are gone, read from the rollup ledger. Each row
  in `--json` names its `source` (`otel`, `plugin` or `ledger`), the text prints one `sources:` line, and an
  unreadable ledger says `ledger unavailable` instead of an empty history. A ledger row now stores its session's
  project label, so `--project` adds that project's ledger sessions and counts the unlabelled older ones it leaves out.
  A ledger row also stores, per model and effort, the loop iterations, output tokens, cost and stop reasons; `report
  --models` reads the requests, cost and tokens of each pair for the ledger sessions the capture lacks and prints them
  as a separate "Ledger floor" block, never added to its tables; no report reads the rest yet.
- `report --digest` also counts sessions whose capture records are gone, read from the rollup ledger, and closes its
  totals with one `sources:` line. A figure a ledger row does not hold prints `-`, never 0. Under `--project` no
  ledger row is added.
- `report --models`, `--subagents`, `--tickets`, `--tools`, `--friction` and `--reasoning` each print one note under
  the table when the ledger holds sessions the view cannot count: `figures cover the capture only: N ledger sessions
  not counted`, with what a ledger row lacks for that view (`--reasoning` says capture and transcripts). Nothing is
  added to their figures. `--subagents` and `--friction` carry the same count in a `ledger` object in `--json`.
  Sessions a transcript already shows are not counted as missing.
- The `/observer` pane's Project tab and the doctor carry one `ledger:` line: the number of sessions in the rollup
  ledger and the oldest day, or `ledger unavailable` when the file is absent or unreadable. The doctor's line is
  `info`, never a failure.
- Every report view that reads sessions ends with the same `sources:` legend wording, or `sources: mixed (see
  --json)` when the full line would be wider than the table.
- A data-loss warning: the doctor's `data-loss` line, a notice at session start (shown at most once a day) and one
  `Data loss` line on the `/observer` pane say when less than 10 days are left before Claude Code deletes the oldest
  transcript, or the capture deletes its oldest file by age or by the file cap, and the sessions in it are not all in
  the rollup ledger. It names the fix (raise `cleanupPeriodDays`, `retentionDays` or `backups`, or run the rollup
  backfill). When no settings file sets `cleanupPeriodDays`, Claude Code deletes transcripts after 30 days, and the
  warning counts at 30 and says so; a setting it cannot read gives an `unknown` line, not a guess. Data the ledger
  already holds gets a softer line: detail is lost, not history. It prints no path or session id and deletes nothing.
- Plugin options `retentionDays` (default 365, `0` for no age limit) and `backups` (default 100, `0` for no cap).
- The doctor prints a `disk` line: disk use at the last 7 days' write rate, and whether the age limit or the
  rotated-file cap deletes first.

### Fixed

- `report --sessions --project <name>` keeps a history row that has no project label when the project's own
  transcripts hold that session, as it already did for a live data point; it used to leave such a row out.
- The ledger writer removes the `.writing-<token>` temp files that killed rewrites left behind, once they are older
  than 10 minutes, while it holds the ledger lock; a flush no longer loads the report modules it does not use.
- Report views on a large capture are much faster; at 1 GB and more they timed out at 300 s. Loading a capture
  file is about 7 times faster: text that is plain printable ASCII skips the per-character cleaning, and the check for invisible
  code points is a binary search. Each capture line is now parsed once instead of twice, `--unused` reads the
  capture once instead of five times, and a windowed `--digest` reads it once instead of twice. The output is the
  same, except for the line below.
- A windowed `report --digest` prints the true `project filter: ... kept` counts. 0.8.0 read the capture twice and
  printed every count doubled.
- `report --context` no longer slows down with the square of the number of compactions: each compaction finds the
  request after it by a binary search instead of a scan of every request. The output is the same.
- The plugin report and the You-should-know check in `--iterations` split a plugin id at its last `@`, as the ledger
  does; a name part that holds an `@` shows as `?` instead of an address's local part.
- A capture rotation suffix longer than 18 digits is ignored instead of crashing the capture readers.
- The `/observer` pane's alert hint shows printable ASCII only: any other character becomes a space.
- A session's last flush with no time left for the ledger keeps its batch for the next flush instead of dropping
  it, so the session still closes as ended. `rollup_ledger.py backfill` exits 1 when it wrote nothing, and a capture
  path whose directory does not exist no longer creates that directory.
- The ledger writer caps its running sums so a very large total no longer makes it drop an open session, and
  `rollup_ledger.py backfill` keeps sessions that only have a transcript, with no capture file.
- `report --value` counts a torn capture line once, and its per-session failure rate counts only the calls
  that were counted (not denied ones), so a row and its group row agree.

### Changed

- Rotated capture files are kept for 365 days (was 90) and up to 100 files (was 60), about 10.5 GB at most.
- Every flush, not only the final one, passes the appender the time it has left for its git-exclude and ledger
  steps, so neither can outlast the plugin's append timeout.

## [0.8.0] - 2026-12-03

A per-project spend budget with an alert on the cache line, new views and `--json` output for the model to read,
date windows on the sessions and models views, and a stricter name cleaner in every view. No record shape was
removed or changed: existing captures keep working.

### Added

- The status line shows a spend-budget alert while the cache line is on: `budget 84% $42.10 of $50.00 week` from 80% of the
  per-project budget and `OVER budget ...` from 100%. The spend comes from `spend_budget.py status` at session start
  plus the session's cost readings.
- `report --unused` lists each skill and plugin listed in context with its activations in the `--since`/`--until` window and its fixed-context cost per session (an estimate from the listing line, next to the measured listing total), never-activated first, as a table or `--json`. It gives numbers only.
- The doctor lists every install scope (user, project, local) that holds usage-observer for the project with its
  version, warns when they differ or one is older than the running install, and prints the fix command per scope without
  running it.
- `report --subagents` splits each subagent type's failed tool calls into nonzero exit, permission refusal, timeout, tool error and unknown, as a table and in the new `--json` output.
- `agent_eval_report.py` compares ticket outcomes by the crew's model and effort mix: per ticket done in a window, whether
  it was reopened, the reviewer findings per round and the rounds to clean, as a table or `--json`.
- `--since` and `--until` on `report --sessions` and `report --models` and on the `reflect_report.py` runner for
  `sessions`, `subagents`, `models`, `tickets`, `prompts` and `digest` (the other views exit 2). The views print a
  `window:` line and count requests kept for want of a timestamp. A windowed `--models` keeps the stop reasons of a step
  with no request to pair, and an unpaired step in a window no longer counts as a request.
- `--json` on `report --plugins`, `--subagents` (and `--personas`), `--skills` and `--sessions`: one document with a list
  per block, named fields, numbers as numbers and null where the text prints a dash, so the model no longer reads the
  widest tables by column. The `reflect_report.py` runner passes it for the same views, and the usage-reflection skill
  points at it. `--sessions --json` stands alone.
- `report --unused` also lists MCP servers: sessions that listed each server and sessions that called it, calls, failed
  calls, measured characters per session and deferred tools. A server counts as unused only with no call in a window
  where it was listed in at least 3 sessions. Refused character values and unreadable lines are counted in a note.
- `spend_budget.py set --amount 50 --window week` writes the per-project spend budget (`clear` removes it); with no
  command it prints the spend of the current window and the three before it, and `status` prints one JSON line for the
  status line. The spend is a floor: a request that recorded no cost is missing from it.
- The tool record's `report_views` lists every report view a Bash command chains, in order (at most 16); `report_view`
  stays the first. Before this, only the first view was recorded. The scan after a runner stops at a stretch of more
  than 4096 chars after the runner, so a command with a longer stretch records no view.

### Fixed

- The name cleaners (usage views, skill and agent names) drop more invisible code points, so a hidden sentence cannot
  reach the model: the Braille blank, the Hangul and Khmer fillers, the Mongolian variation selectors, the tag
  characters, the variation selectors outside an emoji, 38 Duployan letters with an empty glyph and a few more. A ZWJ or
  ZWNJ between two ordinary characters (Persian, Hindi, emoji sequences) and the tag characters of a subdivision flag
  stay; a tab, NBSP, other space or U+2028 becomes one space instead of being deleted, and a cut that ends on a space
  shows the word and an ellipsis, with no space before it. The tool, ticket, context, quota and friction views and the capture key search run on the same cleaner.
  Unassigned code points are still kept (see SECURITY.md).
- The cache line shows a resumed subagent's first step as warm: a begin noted after a stop is the resume's own, and
  several begins after one stop keep the resume's begin instead of moving it forward. A blank notice no longer shows a
  toast, and a notice toast is printable ASCII only.
- The plugin shows every `agent_telemetry:` warning from an appender run that exited 0 (a stuck rotation claim, rotate,
  prune and lock warnings), not only the git notice.
- The capture maintenance tools (`scrub_capture.py`, the doctor excerpt and content check, the
  appender's claim release) open a path without blocking and check that it is a regular file, so a FIFO, device or
  socket at the capture name no longer hangs them. A FIFO at `.git/info/exclude` now warns, and a rotation claim that
  stays stuck warns once.
- The doctor excerpt works under a strict umask: its work dir and files are private under any umask, and a copy swapped
  after the check is caught by its change time as well. A repository git refuses as dubious ownership gets the
  `safe.directory` advice, with a path placeholder, instead of a `git rm --cached` hint. A manifest, install record or
  content report nested too deeply is unreadable, not a crash.
- The tickets view marks a transcript read cut short by the size cap or an error with a gap, so an older Verdict is not
  read as final; its active column is right-aligned and its effort column left-aligned.
- Report minors: a freeze, projects or readings file removed between the look and the open is missing, not "not a
  regular file"; a symlink loop at those paths is not a crash on Python 3.10 to 3.12; `--prompts` and `--friction` word
  unreadable lines and symlinked transcripts like the other views, and `--prompts --json` prints session and prompt ids
  uncut; the iterations and subagents By-session rows group by the whole session id; the plugin, skill, tool,
  iteration and reasoning reports order timestamps by instant; a `? ?` cause is unknown, like `??`; the navigation
  report keeps one leading slash and counts its unreadable lines; the context budget `--json` row names its transcript
  without the project folder; the settings no-label error cleans the paths it prints; a project path over 200 units
  finds its worktree sibling folders; the gap hint reads the split as whole tokens.
- The capture exclude and the tracked check match a non-ASCII file name on a case-folding repository (the exclude
  pattern can no longer miss a fold, and the tracked check fails closed).
- The usage-reflection skill references state the unit of each figure (iterations are not requests, a sum over rows is
  not per session), the scope of each view and a rule to quote a figure and a range whole.
- `report --subagents` shows a dash instead of a flagged count on the main-loop row: a main-loop run is a whole prompt, so
  its median is tiny and the count said nothing; the legend says so, and subagent rows are unchanged.
- The usage views clean every name they print (model, tool, plugin, hook, session, folder and quota keys) at print
  time, so a control or look-alike character in a capture cannot reach your terminal, and long names that differ only
  after the cut stay apart.
- The tickets view no longer times out with no output on a project with a very large transcript history: the scan has a
  time budget (`--scan-seconds`), degrades with a progress note, and says how many subagent transcripts it left unread.
- The report scripts no longer hang on a FIFO, device or link at an operator-file path (quota readings, project
  groups, plugin report, `--freeze`).
- The report readers strip a leading BOM, keep the first record of such a file, and count lines they could not read;
  the capture views print an unreadable-lines note instead of changing totals silently.
- A timestamp with no zone counts as UTC in every report reader, so results no longer depend on the `TZ` of the shell.
- The coverage report and `agent_alert_calibration.py` show skipped lines and dropped records, survive a deeply nested
  line, and clean the session id; a turn time out of bounds counts as no turn record, so the step span is used.
- `report --prompts` explains why its two prompt measures disagree and checks the figure under the project filter.
- The usage views count symlinked transcripts and cut-short reads instead of leaving them out silently: a project of
  links says how many it left out (table and `--json`), and `--failures` with no failing call names the links.
- `report --iterations --json` keeps the full session id, and its main-loop row shows a dash for the flagged count by
  agent type. `report --subagents --json` carries `unattributed_calls`, and a run of question marks from the loader is an
  unknown cause, not an error. `report --unused` never counts fewer activations for a plugin than it has sessions.
- The doctor lists an install scope whose record is unrecognised or unreadable as unknown, not info. Its copy check and
  excerpt read the file through the held work directory, so a path swapped for a link cannot change what is checked, and
  the excerpt model pattern names the Fable and Mythos ids.
- The exclude installer upgrades a stored broad `.scrub-*` block, narrows the leftover patterns to the real 8-character
  tokens so `<capture>.scrub-notes.md` is no longer hidden, creates the file through a checked directory and refuses a
  linked `.git/info`.
- Project settings files are read only when you own them, they are not group- or world-writable and they are under
  1 MiB; the no-label error names a settings file skipped for its mode.
- The navigation report counts `sed` and `head` spans correctly (option clusters, ranges that end before they start,
  reads that print no line) and no longer slows on tens of thousands of reads of one file.
- A dated model id is read only when its tail is ASCII digits, so look-alike digits no longer pick a price row.
- The tickets view shows rounds per ticket and findings per round; its total row shows a dash, not a blank, under
  findings.
- Report views order and label sessions by the parsed instant, not the raw timestamp text, and an unreadable stamp is
  never first or last while a readable one exists.
- The cache-misses report gives an agent-loop gap with no earlier split the missing request's own split. The cache line
  keeps no stop when there is nothing to carry, prunes begins of subagents with no cache, and clears its read slots on a
  new session and when switched off.
- Rotation skips, with a warning, when it cannot create its claim, instead of rotating unguarded.

### Changed

- The documentation records what a live capture shows: a step record's usage carries no `speed` key (the skill-overhead
  report stays a lower bound), pre-2.1.310 subagent requests are not re-keyed by token match (the match fails its
  thresholds), and the extra cheap cache misses of some sessions are keyless subagent-loop pairs, not side requests.

## [0.7.0] - 2026-11-18

A cache line that shows how long each prompt cache stays warm and what a cold return costs, and alerts for runaway
subagents, both on by default and both only observing. Captures no longer keep the full text of tool and API errors.
No record shape was removed or changed: existing captures keep working.

### Added

- A cache line, the plugin's own status line under the prompt (seen as a row above your own `statusLine` with `fullscreenLayout` on; only the terminal was checked): for
  the main session and up to three subagents, how long each prompt cache stays warm and what a cold return costs
  (`cache main 1h, 59m left, cold $1.00 | sub1 5m, 2:10 left`). A cache turns urgent (`URGENT 0:55 left`) 1 minute
  before a 5-minute cache expires and 10 minutes before a 1-hour cache expires, and reads `EXPIRED` with the price
  after. The lifetime is read again after every step, so a drop from 1 hour to 5 minutes is followed; an unknown
  lifetime counts as 5 minutes, and while a cache is on 5 minutes and you are at or past a plan limit the line says so. It is on by default; the `cacheLine`
  option turns it off. It is built from fixed words, the labels `main` and `sub<N>`, and numbers only, and it only
  observes. On Claude Code 2.1.322 with `fullscreenLayout` on, the harness puts a warning glyph and the plugin's name in front of it and hides
  it in the detailed transcript view and under a dialog; that the option applies without a reload, and that the row
  then clears, is designed but not verified on a live session.
- Subagent alerts: one line in the transcript and one in the `/observer` pane when a subagent passes a size limit
  (tokens used) or a time limit (active time), each alert at most once per subagent (a restart before the tally is saved can repeat it). Until calibrated the limits are 10,000,000
  tokens and 2 hours. The `subagentAlerts` option turns them off. Nothing is stopped, killed or sent.
- The `calibrate-alerts` skill and `scripts/agent_alert_calibration.py` show what other limits would have flagged
  among your own past subagents and, after you agree to the numbers, write `alert-calibration.json` next to the
  capture (0600; it needs at least 100 past subagents). A timestamp without a zone counts as UTC, and values that are
  impossible (a percentile outside 1 to under 100, fewer than 0.1 hour, or a size limit below 1 token) are ignored.
  The doctor gains a check of that file (a huge number does not crash it), and the Project tab a hint when the
  alerts still use the defaults or an old calibration.
- The `usage-reflection` skill explains the cache line and the subagent alerts from the text you paste, and hands
  limit changes to `calibrate-alerts`.
- The plugin reads the end of the session transcript (and a subagent's own) after a model step, only to find the
  cache lifetime; it keeps the class `5m`, `1h` or `unknown` and nothing of the text. `SECURITY.md` and the plugin
  README list every engine call and file read.
- The reports that price usage know Claude Fable 5.2 and Claude Mythos 5.2 ($8 per million input tokens, $0.20 for
  cache reads). The usage and quota reports also price their fast mode at twice the standard rate. Before this, their
  messages were listed as models without a price and left out of every total.

### Fixed

- The cache line no longer holds up the step that triggered it: the transcript tail read now runs in the background,
  and a transcript path that is not a regular file (a FIFO, a directory) is not read.
- An `alert-calibration.json` that git tracks is ignored: the alert limits stay at the defaults, `/doctor` warns, and
  `scripts/agent_alert_calibration.py --write` refuses a tracked file or a symbolic link. The check runs `git ls-files`
  once per session start, only when a regular file is there.
- The plugin now passes `claude plugin validate --strict` on Claude Code 2.1.323, and its hooks load on 2.1.287, the
  declared minimum.
- The mirror and the appender now drop the OTel `error` attribute (the full error message of a failed tool
  call or API error, which Claude Code adds when `OTEL_LOG_TOOL_DETAILS` is set) by name, like the other content
  attributes. The `error_type` attribute and the plugin's own boolean `error` field stay. `/doctor` now flags older captures that hold `error` entries; run
  `scripts/scrub_capture.py` to remove them.
- Cross-file dedupe no longer crashes on a transcript line whose token count is an integer too large for a
  float; the count ranks as 0.
- The report scripts that read a subagent's description file (`*.meta.json`) now refuse a FIFO, a link or an
  oversized file instead of hanging, following the link or crashing, and the ticket report reads transcripts without
  following a session or subagents folder swapped for a link. A subagent with no agent id counts as the main loop in
  the iteration, token and context reports too.
- `reflect_report.py` prints a `--capture` path escaped, so control characters in it cannot reach your terminal, and
  its refusal for a missing task board no longer prints an absolute path.
- The reasoning report now prices a fast-mode message at twice the standard rate on the models that have fast mode
  (Fable 5.2, Mythos 5.2, Opus 5.5, Opus 5 and Opus 4.8), as the usage and quota reports already did. Its estimated
  reasoning cost was half the real figure on those messages.
- The cache-miss report now prices a miss at twice the standard figure when the request that missed ran in fast mode
  (its `api_request` `speed` is exactly `fast`, on a model that has fast mode); its dollar figure was half the real one
  on those misses.
- The skill-overhead report now says, under its table, that it prices every request at the standard rate, so its
  dollar figures are a lower bound on a fast-mode request (the plugin's step record documents no speed). The figures
  themselves are unchanged.

## [0.6.0] - 2026-11-05

New views for deciding how to use Claude: your costliest prompts, failing hooks and tool errors, per-session decision
hints with a cache-miss breakdown, and a quota pace line. The plugin records two new things, each prompt's origin kind
and the latest rate-limit reading, and never their text. No record shape was removed or changed: existing captures
keep working.

### Added

- `report --prompts` (and a `prompts` view for the `usage-reflection` skill) ranks your costliest prompts with the
  cost of the subagents each one dispatched rolled up, instead of charging a background subagent to whatever you
  typed next. Subagent cost that cannot be tied to a prompt is shown apart, with coverage, a per-version table and
  two checks. `--json` prints the same figures with full ids; it never prints prompt text.
- The plugin records the origin kind of each submitted prompt (`composer`, `sdk`, `task-notification`,
  `scheduled-trigger`, `peer` or `other`; never the prompt or the rest of its origin) as a `prompt_submit`
  record, so a prompt you did not type can be labelled.
- `report --friction` lists failing hook executions per hook and recurring tool error signatures (tool name and
  error kind, never error text), and reads your transcripts to name the plugin behind each failed hook run and to
  compare its count with the capture's. A transcript that cannot be read, or that ends on a cut-off line, is
  counted and noted, never skipped silently. `--json` prints the same figures and `--limit N` caps the signature
  table.
- `report --sessions` prints decision hints under the table: cache reads short of the cache, gaps longer than the
  cache lifetime, a low cache-read share, and a large side-request or subagent share of cost. Each hint says what
  it counted.
- The plugin records the account's rate-limit percentages and reset times in `~/.claude/observer/quota-latest.json`
  (percentages and times only). `scripts/quota_latest.py` prints them with their age and `scripts/quota_report.py
  --pace` shows used share against elapsed share of each window. For the five-hour window it adds one plain linear
  line, labelled as arithmetic ("at this pace you reach N% at reset / 100% at HH:MM UTC"), with the backtest result
  beside it: on 37 five-hour windows no method beat assuming no growth, and this pace overshot, so on them it was worse
  than no growth. It prints "no line" where the arithmetic would be wrong.

- `report --sessions` ends with a "Cache misses" block: requests that read short of the previous request's cache
  read plus write, per loop (the main thread, and one loop per subagent `agent_id`), with what each miss followed (a
  model switch, a gap past the cache lifetime, an effort change, else unexplained), counts, tokens and an estimated
  dollar shortfall. A subagent request without an `agent_id` is matched to the one native step with the same token
  counts within 120 seconds; those misses are labelled a lower bound and kept out of the totals, and requests that
  match no step are counted as not attributable.

### Changed

- `report --json` is refused (exit 2) when `--sessions`, `--tickets` or `--digest` would override the view.

- The `sessions` hint block says when a session has a subagent compaction, because the hints excuse every loop of
  such a session and the cache-miss block only that agent.

### Fixed

- `report --friction` refuses a transcript that is a symlink or not a regular file (a FIFO no longer hangs it) and
  counts it as unreadable. An error count it cannot read now counts as unreadable instead of being skipped silently.
- The plugin's install check names every script the appender imports (`quota_latest.py`, `instant_util.py` and
  `safe_name.py` were missing), so a partial install is reported.
- `report --sessions` counts a mirrored request once, not twice.
- `quota_report.py --pace` counts elapsed time and the linear line from the time of the reading, not from now, and
  `--json` output of `report --prompts` rounds its figures to six places.
- The `prompts` spawn-depth legend states that a broken chain counts the spawns found.

## [0.5.0] - 2026-10-31

First public release, under the MIT license. Numbering stays at 0.x for now; 1.0.0 will come with a
compatibility promise for the record shapes and the report flags. The `stable` branch carries released
versions and is the repository's default branch, so `claude plugin marketplace add` without a ref follows
releases. No record shape was removed: existing captures keep working.

### Added

- A `doctor` skill and script for bug reports. It checks your setup and your capture without changing
  them (Claude Code and Python versions, the capture file, whether git ignores it, cloud or WSL, leftover
  content or identity attributes) and writes a short excerpt of recent records to a private file for you
  to read and paste. The excerpt keeps names, counts and timings only, with your own names replaced by
  pseudonyms. Run `python3 -B <plugin root>/scripts/doctor.py` or ask Claude to run the `doctor` skill.
- Cloud sessions (Claude Code on the web) capture nothing. The plugin shows one toast, and `/observer`
  still registers.
- The capture is kept out of git. If git does not already ignore it, the plugin adds it to the
  repository's local `.git/info/exclude`. No tracked file is changed. If that fails, a toast tells you.
- The `digest` view prints its Markdown summary to the terminal and writes no file.
- MIT `LICENSE`, in the repository and in the installed plugin.

### Changed

- 'Persona' is now 'subagent type', Claude Code's own word, in the reports and the `usage-reflection`
  skill. The new view is `subagents`; the old `personas` view and flag still work as aliases with the
  same output.
- Stricter capture scrub. Content attributes (prompt, response, tool input and output) and identity
  attributes (email, account and organization ids, repository owner, name and URL) are now also dropped
  when they are nested inside a value, written in another letter case, or spelled with escapes or
  invisible characters. A capture line that cannot be read is replaced by a marker.
- Skill and subagent type names are cleaned and capped at 64 characters, so a capture cannot inject
  terminal escapes or extra lines into a report.
- Side requests made by a prompt hook are labelled in the `sessions` and iteration reports, with their
  share of cost.

### Fixed

- Reports find their session transcripts for projects with non-ASCII or very long paths. The project
  folder name now matches Claude Code's.
- Reports no longer crash on a corrupt or cut-off capture line, invalid UTF-8 or huge numbers. They
  count such lines and say so in a note.
- The project label is read only from a `.claude/settings.json` that you own and that is not group- or
  world-writable.
- The `plugins` view no longer counts headless runs without a model request as sessions.
- The `digest` view marks a session cut by the time window as clipped instead of misreporting it.
- A session resumed after a crash records its start again.

### Removed

- The legacy OTLP receiver and its service installer. The plugin mirrors Claude Code's OTel events
  in-process and does not need the OTel export. Reports and the scrub still read captures the receiver
  wrote.

### Known caveats

- The capture scrub works by attribute name. It is a filter, not a guarantee: an attribute under
  another name is kept, and free text in an unusual shape is written as it is. Treat the capture as
  private and read anything you share.
- The `doctor` excerpt, which you may paste into an issue, copies numbers as written in your capture
  (integers up to 10^12, and up to 12 digits inside model and version strings). Only a program running
  as you could plant a number there. Read the excerpt before pasting.

## Earlier versions

0.1.0 to 0.4.0: pre-public development; not published.
