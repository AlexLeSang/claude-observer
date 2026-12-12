# claude-observer

<img src="assets/logo.svg" alt="usage-observer logo: an eye whose iris is a usage ring" width="96">

`usage-observer` is a Claude Code plugin that records what your sessions spend (models, tokens, cost,
context fill, tools, subagents, skills, plugins) as names, sizes and counts, into a file inside your own
project. It then turns that file into reports that help you decide how to use Claude well: which models,
subagents, skills and plugins are worth their token cost. While you work, the plugin also draws a status line
(a modeline) under the prompt that shows how long your prompt caches stay warm and what returning to a cold one
would cost, and it can tell you in the transcript when one subagent runs far longer or larger than its limits (set from your own
past subagents once calibrated). The plugin itself sends nothing off your machine.

- **Local only.** The plugin opens no port and makes no network call. The capture stays in the project's
  `logs/` directory and is kept out of git. Output you ask Claude about through the skills goes to the model
  like other session text (see "Ask Claude" and "Privacy").
- **Metadata only.** The plugin's own records carry names, sizes, counts and token usage, never prompt text,
  tool input or tool output. Events that Claude Code emits are mirrored and filtered by attribute name; see
  "Privacy".
- **Standard library only.** The bundled scripts need Python 3.10 or newer and nothing else.

## Install

You need Claude Code 2.1.287 or newer (older versions ignore the plugin's hooks module without a message, so nothing is captured), Python 3.10 or
newer, and `git`.

```bash
claude plugin marketplace add alexlesang/claude-observer                 # once per machine
claude plugin install usage-observer@usage-observer --scope project      # in each project, from its root
```

`--scope project` turns the plugin on for this project in `.claude/settings.json`, which you can commit. It does
not carry the marketplace: a teammate still runs `marketplace add` once on their machine (or adds the
marketplace to the project's settings). The install may print "1 userConfig option not yet set". That is not a failure:
the default capture path, `logs/agent-telemetry.mod.jsonl`, works without setting it.

Without a ref, `marketplace add` follows the repository's default branch, `stable`, which carries released
versions only (`main` is development). To pin a release or pick a branch, add a ref after `#`:

```bash
claude plugin marketplace add alexlesang/claude-observer#usage-observer--v0.9.0
```

Update with `claude plugin update usage-observer@usage-observer`, then `/reload-plugins`.

## Use

Start a new Claude Code session in the project (or run `/reload-plugins` in an open one) and work as usual.
The plugin writes its records every few seconds and at session end:

```bash
ls -l logs/agent-telemetry.mod.jsonl     # mode -rw------- (0600), in the main checkout's logs/
```

If nothing appears, `claude --debug` logs every skipped hook, and the plugin shows a toast when writing
fails or no Python is found. See "Where the plugin does not run" for sessions that never capture.

### The `/observer` pane

In a session, `/observer` opens a pane with two tabs. *This session* shows this session's tokens by model, cache hit
rate, cost, context fill, subagents and most used tools. *Project* shows the tool report over this project's
capture and a usage report over this project's session transcripts.

<img src="assets/observer-pane.png" alt="The /observer pane's Project tab over a synthetic capture: tool calls, context cost and permission decisions per tool, then usage by role, model family and dispatch shape" width="640">

*The Project tab over the synthetic capture of the examples below; every number is invented.*

### The status line (cache line)

The plugin draws one status line of its own (seen as a row above your own `statusLine` with
`fullscreenLayout` on, on Claude Code 2.1.322 only; only the terminal was checked).
It is on by default and shows each prompt cache's lifetime, the time left and the dollar price of a cold return, for
the main session and up to three subagents:

```text
cache main 1h, 59m left, cold $1.00 | sub1 5m, 2:10 left
```

- A subagent that is still warm shows no price. Once a cache is within its last minute (a 5-minute cache) or last
  10 minutes (a 1-hour cache), the time reads `URGENT 0:55 left`; once it has expired, `EXPIRED`, and the cold price
  stays on the line. More than three subagents collapse into `+N more`, and the line is cut to about 120
  characters.
- The cold price is an estimate: the request's whole prompt and its last output, priced as a fresh cache write at
  the table rate of the model. A model the plugin has no price for shows `$?`.
- The lifetime (5 minutes or 1 hour) is read again after every step from the end of the session transcript, because
  it can drop from 1 hour to 5 minutes mid-session. The line never shows more time than there is: an unknown
  lifetime counts as 5 minutes (`5m?`, with the words `lifetime unknown: 5m assumed`), and while a cache is on
  5 minutes and you are at or past a plan limit it says `past plan limit: 5m cache`. A reason sits on the cache it comes from: main's right after main, a subagent's
  in brackets after that subagent (or after `+N more` when it is folded there). Before the first request it reads `cache: no request yet`.
- The text is built from fixed words, the labels `main` and `sub1`, `sub2`, ..., and numbers; no prompt text, path,
  id or model name reaches it. It only observes: it never pings, never calls the network and never stops a
  subagent.
- To turn it off, set the `cacheLine` plugin option to `false`. It is designed to apply to a running session without
  a reload, but that is not yet confirmed on a live session; whether the row then clears from the screen is
  UNVERIFIED.

What was seen on Claude Code 2.1.322 with `fullscreenLayout` on (other versions and settings were not checked): the
harness puts a warning glyph and the plugin's name in front of the line, and the line sits on its own row above your
`statusLine`, both visible while you type and during a streaming turn. Both are hidden in the detailed transcript view and while a dialog such as
`/help` is open.

### Subagent alerts

The plugin tells you when a subagent passes a size limit (tokens used) or a time limit (active time), each alert at
most once per subagent (a restart before the tally is saved can repeat it), as one line in the transcript and one in the `/observer` pane. Until you calibrate, the limits are 10,000,000 tokens
and 2 hours. Ask Claude to run the `calibrate-alerts` skill to set limits from your own past subagents (it needs at
least 100 of them, and it writes `alert-calibration.json` next to the capture only after you agree to the numbers).
Turn the alerts off with the `subagentAlerts` plugin option. Like the cache line, the alerts only observe.

### Ask Claude: the `usage-reflection` skill

Ask about your own usage in plain words ("why was that session expensive?", "which plugin costs me the
most?") and the bundled `usage-reflection` skill runs the right report and explains the numbers. The skill
runs the report inside your Claude session, so the output (session ids, plugin, skill and subagent names,
costs) goes to the model like any other session text.

### Report views, by hand

From the project directory, with `<plugin root>` being
`~/.claude/plugins/cache/usage-observer/usage-observer/<version>/`. Find the newest installed version with:

```bash
ls -d ~/.claude/plugins/cache/usage-observer/usage-observer/*/ | grep -E '/[0-9.]+/$' | sort -V | tail -1
```

(`sort -V` puts `0.10.0` after `0.5.0`; the `grep` skips any folder not named like a version.) Then run:

```bash
python3 -B <plugin root>/scripts/reflect_report.py sessions
python3 -B <plugin root>/scripts/reflect_report.py digest
```

The views are:

| View | Shows |
| --- | --- |
| `sessions` | One row per session: cost, tokens, cache hit rate, models and effort, peak context, compactions; under the table, decision hint lines (cache reads short of the cache, gaps longer than the cache lifetime, a low cache-read share, a large side-request or subagent share of cost), each naming what it counted (tokens, gaps, a share or a cost), never an outcome; then a "Cache misses" block: requests that read short of the previous request's cache read plus write, by loop (main thread, one per subagent id), with what each miss followed (a model switch, a gap past the cache lifetime, an effort change, else unexplained). Subagent requests without an id are matched to a native step by their token counts; that row is labelled a lower bound and kept out of the totals |
| `subagents` | Usage per subagent type: tokens, cost, iterations, tool use |
| `prompts` | Costliest prompts with the cost of the subagents each one dispatched rolled up; subagent cost that cannot be tied to a prompt is shown apart, with coverage |
| `friction` | Failing hook executions per hook and recurring tool error signatures (names and error kinds, never error text); transcripts name the plugin behind a failed hook run |
| `models` | Model and effort comparison: iterations, output tokens, cost, stop reasons; for sessions whose capture records are gone, the rollup ledger's per-pair figures in a separate "Ledger floor" block, never added to the table |
| `tickets` | Cost per ticket; needs a task board of Markdown files in the project (`plugin/README.md` names the folder); without one it exits 3 with a message saying so |
| `context` | Context fill over time and what each compaction re-created |
| `fixed-context` | What every request carries before your prompt: system prompt, tools, attachments |
| `skills` | Skill activations and each skill's load overhead |
| `plugins` | Loaded plugins, session cost with and without each, hook overhead |
| `value` | Friction signals beside each session's cost: failed calls per 100 by kind, repeated failing calls, interrupted turns and a permission-mode label, grouped by model, subagent type and size band, with an optional before/after split at a date (`--change-date`). Friction, not quality: no score, no command text or path |
| `digest` | A Markdown summary of the last 7 days, printed to the terminal; it also counts sessions whose capture records are gone, from the rollup ledger |

Quota pace is a separate script: `python3 -B <plugin root>/scripts/quota_report.py --pace` shows, per rate-limit
window, the percent used next to the percent of the window that has elapsed, from the latest reading on this
machine (`scripts/quota_latest.py` prints that reading with its age). For the five-hour window it adds one plain linear
line, "at this pace you reach N% at reset / 100% at HH:MM UTC", labelled as arithmetic and not a prediction, with the
backtest result printed beside it: on 37 five-hour windows no method beat assuming no growth, and this pace overshot.

The same views are flags of `python3 -B <plugin root>/scripts/agent_telemetry.py report` (`--sessions`, `--prompts`, `--friction`, `--value`; `--json` applies to `--plugins`, `--subagents`, `--skills`, `--sessions`, `--friction`, `--prompts`, `--iterations`, `--unused` and `--value` only; `--sessions --json` must be the only view given, and `--tickets --json` and `--digest --json` exit 2).

`personas` is an older name of `subagents` and gives the same output. The first output line names the capture each number came from. A line saying `--all-projects reads every
project's data in the capture` only means no project label was found, so the whole file is read; the file is
already this project's own. Every view takes `--limit N` for the rows per list. Each view measures cost, not
outcome: a cheaper model is not a better one.

### Example output

Every number below is invented: the outputs come from the real report commands run over a synthetic capture of seven
made-up sessions in a made-up project (`demo-app`), with made-up plugins. The first line of each names the capture it
read.

`sessions`, the first block (the legend, decision hints and cache misses follow it in the real output):

<!-- example: sessions -->
```text
source: logs/agent-telemetry.mod.jsonl view: --sessions
project filter: demo-app -- kept 78 by label, 142 by session; dropped 0
Per-session summary (one row per session, most recent first; 2 older sessions not shown, raise --limit; total covers every session)
  session   started           reqs  iters  sub    cost     tokens  cache%  side%  side$%  hook$%  peak  compact  models                effort
  sess-d07  2026-10-07 09:41    10     10    2   $1.30    247,400   84.2%     0%      0%    0.0%   21%        0  sonnet-5-5,haiku-4-5  medium
  sess-d06  2026-10-06 16:02     6      6    0   $0.17    158,900   81.9%     0%      0%    0.0%   18%        0  haiku-4-5             low
  sess-d05  2026-10-05 15:22     9      9    2   $4.40    187,000   83.2%     0%      0%    0.0%   17%        0  opus-5-5,sonnet-5-5   high
  sess-d04  2026-10-05 10:02     9      9    0   $1.25    290,200   84.3%     0%      0%    0.0%   26%        0  sonnet-5-5            medium
  sess-d03  2026-10-04 08:16    17     17    3   $3.25    498,200   79.8%     0%      0%    0.0%   27%        1  sonnet-5-5,haiku-4-5  medium
  -------------------------------------------------------------------------------------------------------------------------------------------
  total     7 sessions          78     78   16  $18.21  2,027,500   83.0%     0%      0%    0.0%     -        1
```

`plugins`, the cost comparison (the real output also lists every loaded plugin, its hooks and its skills):

<!-- example: plugins -->
```text
source: logs/agent-telemetry.mod.jsonl view: --plugins
project filter: demo-app -- kept 78 by label, 145 by session; dropped 0

Session cost with and without each plugin (mean per session)
plugin                              with  without     tok_with  tok_without  usd_with  usd_without
--------------------------------------------------------------------------------------------------
demo-formatter                         7        0            -            -         -            -
demo-linter                            4        3      332,750      232,167      3.87         0.91
demo-notes                             4        3      324,100      243,700      1.97         3.44
A correlation, not the plugin's own cost: sessions differ in length and task. A group needs 3 sessions or the means show -.
```

`fixed-context`, the first block (then the system prompt sections, context blocks and the largest tool
descriptions):

<!-- example: fixed-context -->
```text
source: logs/agent-telemetry.mod.jsonl view: --fixed-context
project filter: demo-app -- kept 62 by label, 127 by session; dropped 0
Fixed context per session (most recent first; 2 older sessions not shown, raise --limit)
  session   started           system  context   tools  attach   fixed   ~tok  input  fixed%
  sess-d07  2026-10-07 09:40   6,300    2,200   7,300       0  15,800  3,950  4,400     90%
  sess-d06  2026-10-06 16:00   5,900    2,200  10,300       0  18,400  4,600  5,600     82%
  sess-d05  2026-10-05 15:20   5,500    2,200   9,000       0  16,700  4,175  3,100    135%
  sess-d04  2026-10-05 10:00   5,700    2,200  11,800       0  19,700  4,925  6,100     81%
  sess-d03  2026-10-04 08:15   5,800    2,200  11,000       0  19,000  4,750  4,600    103%
  Sizes are characters, about four per token. tools = listed tool descriptions (deferred ones left out);
  attach = main-loop attachments before its first request ended; fixed = system + context + tools + attach;
  ~tok = fixed / 4; input = the first request's input tokens (fresh + cache read + cache creation);
  fixed% = ~tok over input
```

`digest`, whole:

<!-- example: digest -->
```text
project filter: demo-app -- kept 78 by label, 142 by session; dropped 0
# Usage digest: 2026-10-01 00:00 UTC to 2026-10-08 00:00 UTC

Generated <time of the run>.

## Totals

- Sessions: 7; model requests: 78 (78 loop, 0 side)
- Cost: $18.21; tokens: 2,027,500; cache read share: 83.0%
- Side requests: 0% of requests, 0% of cost
- Models (loop requests): `sonnet-5-5`, `haiku-4-5`, `opus-5-5`; effort: `medium`, `high`, `low`
- Compactions: 1
- sources: otel (7 sessions)

## Costliest sessions (top 5 of 7)

| session | started | cost | tokens | cache | models | effort |
| --- | --- | --- | --- | --- | --- | --- |
| `sess-d02` | 2026-10-02 13:33 | $4.62 | 296,700 | 84% | `opus-5-5`, `sonnet-5-5`, `haiku-4-5` | `high` |
| `sess-d05` | 2026-10-05 15:22 | $4.40 | 187,000 | 83% | `opus-5-5`, `sonnet-5-5` | `high` |
| `sess-d03` | 2026-10-04 08:16 | $3.25 | 498,200 | 80% | `sonnet-5-5`, `haiku-4-5` | `medium` |
| `sess-d01` | 2026-10-01 09:01 | $3.22 | 349,100 | 85% | `sonnet-5-5`, `haiku-4-5` | `high` |
| `sess-d07` | 2026-10-07 09:41 | $1.30 | 247,400 | 84% | `sonnet-5-5`, `haiku-4-5` | `medium` |

## Worth a look

- `sess-d03`: compacted 1 time
```

## Bug reports and the doctor

Before you attach anything to an issue, run the doctor. It reads your setup and your capture, changes nothing
in them, and reports each check as `ok`, `warn`, `fail`, `unknown` or `info` (a check that could not run is
`unknown`, never `ok`). It is a script in the plugin, plus a thin skill that runs it. The script uses no model
and sends nothing anywhere. If you run it through the skill, the check lines it prints (never the excerpt) appear
in your Claude session, and so go to the API.

From the project directory, with `<plugin root>` as in "Report views, by hand":

```bash
python3 -B <plugin root>/scripts/doctor.py                      # checks, then writes the excerpt
python3 -B <plugin root>/scripts/doctor.py --json               # the same, as one JSON object
python3 -B <plugin root>/scripts/doctor.py --excerpt-lines 20   # records in the excerpt (default 10, at most 50)
python3 -B <plugin root>/scripts/doctor.py --out /tmp/doctor-excerpt.md   # write the excerpt there (never overwrites)
python3 -B <plugin root>/scripts/doctor.py --capture PATH       # a capture other than the plugin's
```

Or ask Claude to run the `doctor` skill ("run the usage-observer doctor"). The skill runs the script, relays
the checks and tells you to read the excerpt yourself; it never opens the capture or the excerpt. Exit code 0
means every check passed, 1 a `warn` or `fail` (or the checks could not be loaded, which also prints a message),
3 an `unknown`, 2 a bad argument or a Python older than 3.10 (with a message). Put `--out` outside your project:
a file inside it, such as `excerpt.md`, is not ignored by git and `git add -A` would commit it.

The checks:

- your Claude Code version against the plugin's minimum;
- that Python 3.10 or newer is found, by the same probe order the plugin uses;
- the capture file: present, mode, writable, age;
- that git ignores the capture;
- whether the session is a cloud session or WSL, where the plugin captures nothing;
- whether the capture still holds any content or identity attributes (counts only);
- disk use at the write rate of the last 7 days or more (the line names the days), and whether the age limit or the rotated-file cap deletes first
  (`info` only; it shows the default 365 days and 100 files, not your plugin options).
- whether data is deleted within 10 days and its sessions are not all in the rollup ledger (`data-loss`: the oldest
  Claude Code transcript, the oldest capture file by age and by the file cap), with the fix named; it deletes nothing.

Then it builds the excerpt: a copy of the end of your capture, scrubbed and checked again, cut down to shape
and failure information (record counts, the Claude Code version, models, the latest records with numeric and
enum fields only), with your own names for sessions, plugins, MCP servers, skills and subagents replaced by
stable pseudonyms such as `skill-1`, and times cut to the minute. It is written to a private file (mode 0600)
and only the file's path is printed. If the check on the scrubbed copy is not clean, no excerpt is produced.

Caveats. The doctor is advisory and never says "clean": the scrub finds key-style spellings only, and the
excerpt is built from a fixed list of fields, which is a design and not a guarantee. A name, a path or other
text can still get through. Open the excerpt, read all of it, and paste it into the issue only if you are
happy with every line. The `--keep` flag leaves the scrubbed, unprojected working copy on disk; never share it.

## Privacy

- **What is captured.** One JSON line per event: session start and end, turns, model requests (model, token
  counts by type, cost), tool calls (tool name, outcome, sizes), skill activations, subagent dispatches (type,
  model, sizes), compactions, context and prompt sizes, the origin kind of each submitted prompt (`composer`,
  `sdk`, `task-notification`, `scheduled-trigger`, `peer` or `other`), hook time, the account's rate-limit
  percentages with their reset times, and the OpenTelemetry events Claude Code itself emits, mirrored.
- **What is never captured by the plugin's own records.** Prompt text, tool input, tool output, a subagent's
  prompt or description, a hook's command or output, and no part of a prompt's origin beyond its kind. The
  reports `prompts` and `friction` add none: they name prompts by session, time and id, never by text, and tool
  errors by tool name and error kind, never by error text. The `sessions` hints and cache-miss block print counts,
  token sums, dollars and shortened session ids only. The `prompt_submit` record holds the origin kind and
  nothing else of the prompt. Identity attributes of the mirrored events (email,
  account and organization ids, repository owner, name and URL) are dropped by name.
- **Where it goes.** `logs/agent-telemetry.mod.jsonl` in the project's main checkout, created mode 0600 in a
  0700 directory, rotated at 100 MiB. A rotated file is deleted once its newest record is 365 days old (the
  `retentionDays` option, `0` for no age limit), and at most 100 rotated files are kept, about 10.5 GB (the
  `backups` option, `0` for no cap). If git does not already ignore it, the plugin adds it to the repository's
  local `.git/info/exclude` (never a tracked file). Change the path with the `capture` plugin option.
- **The rollup ledger.** Next to the capture, `agent-telemetry.rollup.jsonl` keeps one row per session after the
  capture is deleted, with its open sidecar `agent-telemetry.rollup.open.jsonl`. A row holds names and counts
  only: session id, project label, model, effort, subagent type, plugin names, the error types of failed calls, token and request
  counts, cost and UTC times, and per model and effort the loop iterations, output tokens, cost and stop reasons;
  no prompt, path, command, error text or identity attribute. Both files are 0600 and kept out of git like the
  capture.
- **One file outside the project.** The newest rate-limit reading (percentages and reset times only: no session,
  project, path, hostname, username, email or text) is also written to `~/.claude/observer/quota-latest.json`,
  mode 0600, one per machine, with a `quota-latest.json.lock` sidecar. `scripts/quota_latest.py` and
  `quota_report.py --pace` read it; neither runs `claude` or opens a socket.
- **Reports read more than the capture.** Some views also open this project's session transcripts under
  `~/.claude/projects/`, and your Claude settings files, to name subagents and plugins (`friction` also reads
  transcripts to name the plugin behind a failed hook run, and refuses a transcript that is a symlink or not a
  regular file). The views in the table above and `report --sessions`, `--prompts` and `--friction` print counts and names
  (the runner's first line also names the capture file's path), never prompt text, tool input or output, or error text.
  The exception is `report --failures`: it joins failed tool calls to the transcripts and prints each call's tool
  input and error text, so treat its output like session text. `--reasoning` and `--value` read transcripts too but
  print counts and labels only (`--tools` reads only the capture). None of these sends anything anywhere.
- **The status line and the alerts read during the session.** After a model step the plugin reads the end of the
  session transcript (and a subagent's own transcript) with `tail -c`, only to find the cache lifetime of the last
  response; it keeps just `5m`, `1h` or `unknown`, and the text read is not stored, logged or written. At session
  start it reads `alert-calibration.json` next to the capture (a regular file of at most 64 KiB that git does not track; only its numbers
  are used). Its counts live in Claude Code's own state and store, not in the capture. What it shows on screen
  is the fixed words, labels and numbers described above, and a dollar figure. `SECURITY.md` lists each call.
- **Scrubbing is a filter, not a guarantee.** Records are cleaned by attribute name, in key-style spellings.
  An attribute under another name is kept, so the capture can hold whatever else Claude Code puts in its
  events, and free text that holds a value in an unusual shape is written as it is. Names you chose (session
  ids, plugin and marketplace ids, MCP server names, custom skill and subagent names) stay in the capture
  and identify your work even though they are not content. Treat the capture as private, and read anything
  you share.

### Collected and never collected

By the plugin's own records (one JSON line each, in the project's `logs/agent-telemetry.mod.jsonl`):

| Item | Collected? | Where it is stored |
| --- | --- | --- |
| Session id, start and end, Claude Code version, model, interactive flag, surface | yes | capture |
| Model requests: model, effort, token counts by type, stop reason, tool names, thinking length | yes | capture |
| Tool calls: tool name, ids, duration, error and denied flags, input and result sizes | yes | capture |
| Skill name and subagent type of a call | yes, cleaned and capped at 64 characters | capture |
| MCP server name of a tool (the part of `mcp__<server>__<tool>` between the underscores) | yes, as the tool name gives it: not cleaned and not capped | capture |
| A plugin skill file the plugin's own skill read (relative name) and the report view it ran | yes, name only | capture |
| Subagent dispatch: shape, type, provider, models, prompt and description sizes, a task number when the description starts with one | yes | capture |
| Context, system prompt sections and attachments: names and sizes | yes | capture |
| Compactions: trigger, size before and after, usage | yes | capture |
| Context fill, cost, rate-limit percentages and reset times | yes | capture; the newest rate-limit reading also in `~/.claude/observer/quota-latest.json` |
| Enabled plugin ids, loaded plugin names, versions and the events they hook | yes | capture |
| Time spent in hook chains per event and tool | yes, sums only | capture |
| Origin kind of each submitted prompt | yes, kind only | capture |
| Claude Code's own OpenTelemetry events | yes, minus the dropped names | capture |
| Prompt text, tool input, tool output, in the plugin's own records | never | not stored |
| A subagent's prompt or description | never (size and task number only) | not stored |
| A hook's command or output | never | not stored |
| Account email, ids, organization id, repository owner, name and URL | never | dropped by name, in the plugin and again in the appender |
| File contents, the plugin's install directory | never | not stored |
| Anything sent over a network | never | no network call exists |
| An OpenTelemetry attribute under a name the plugin does not drop | possible | capture |

The full list of recorded attributes and what the plugin calls in Claude Code is in
[`plugin/README.md`](plugin/README.md).

## Limitations and non-goals

**Limitations** (what the plugin cannot do or cannot promise):

- **It measures cost, not outcome.** A cheaper model is not a better one; no view says which answer was right.
- **The scrub is a filter by attribute name, not a guarantee.** An attribute under a name the plugin does not know
  is kept, and the names you chose (session ids, plugin, skill and subagent names) stay in the capture.
- **Estimates can be partial.** A request without a cost is left out and a note says how many; read the figure as "at least". The
  `skills` view prices from a static price table; a model missing from it stays unpriced.
- **The quota pace line is arithmetic, not a forecast.** On the 37 five-hour windows tested, no method beat
  assuming no growth.
- **Records not yet flushed are lost if the session is killed.** Records are buffered in memory (the newest 2,000)
  and written every 5 seconds and at session end.
- **Some sessions capture nothing:** cloud sessions, Desktop WSL sessions, claude.ai chat, and any machine without
  Python 3.10 or newer (see "Where the plugin does not run").
- **History is bounded.** The capture keeps 365 days by default, fewer if the 100 rotated files fill first (at
  about 100 MB a day that is about 105 days); the doctor prints which limit applies at your write rate. Older
  sessions survive only as names and counts in the rollup ledger. Views that read session transcripts lose them
  sooner: Claude Code deletes transcripts after its `cleanupPeriodDays` setting (30 days by default); raise it to
  keep them longer.
- **Data-loss warning.** When less than 10 days are left before Claude Code deletes the oldest transcript, or the
  capture deletes its oldest file by age or by the file cap, and the sessions in it are not all in the rollup
  ledger, the doctor's `data-loss` line says so. The session-start notice (shown at most once a day) and one `Data
  loss` line on the `/observer` pane say it too. If no settings file sets `cleanupPeriodDays`, Claude Code deletes
  transcripts after 30 days and the warning counts at 30 and says so (when a transcript exists); a setting it
  cannot read gives an `unknown` line, never a guess. Of the managed settings only the one documented file
  (`/etc/claude-code/managed-settings.json` on Linux) is read: a `managed-settings.d` drop-in directory, the macOS
  configuration profile and the Windows registry are not, so a `cleanupPeriodDays` set only there is not seen and the
  default of 30 counts. It names the fix: raise `cleanupPeriodDays`, `retentionDays` or
  `backups`, or run the rollup backfill. It prints no path or session id and deletes nothing.
- **Platforms:** Linux first. macOS and Windows are not tested.
- **One machine, one project at a time.** The capture lives in each project's own `logs/`; nothing combines
  machines or teammates.

**Non-goals** (things it will not do):

- It does not send anything off your machine: no network call, no telemetry about the plugin's own use.
- It does not record prompt text, tool input or tool output in the plugin's own records. The mirrored OpenTelemetry events are filtered by attribute name only: an attribute under a name the plugin does not know is kept.
- It does not alter an event or a result: every hook passes the event on unchanged. It does do work around a call, and a session end waits for the final write to finish (at least 200 ms allowed); the delay is not measured here.
- It does not judge outcomes, rank people, or tell you to switch models or effort.
- It is not a billing record. Cost comes from Claude Code's own per-request figure.

### Where the plugin does not run

- **claude.ai chat** runs no plugin hooks, so nothing is captured there. Only the `usage-reflection` skill
  applies, and it has no capture to read: it can explain report output you paste in, not produce a report.
- **Cowork** is unverified: nobody has confirmed that the plugin loads or captures there.
- **Cloud sessions (Claude Code on the web)** write no capture. The plugin shows one toast, `capture is off
  in cloud sessions`. Cloud is detected by `CLAUDE_CODE_REMOTE=true`; exporting that variable locally turns
  capture off in that session.
- **Claude Code Desktop in a WSL session:** Anthropic's docs say plugins are not available there, so the
  plugin never loads: no capture, no toast.
- **VS Code extension, `claude -p`, the SDK:** hooks run and the capture is written, but the `/observer` pane
  is not drawn.
- **Organisation policy:** if your organisation restricts which marketplaces or plugins may be installed, an
  administrator has to allow `usage-observer` first; a plugin that never loads cannot say so.

## Uninstall

```bash
claude plugin uninstall usage-observer@usage-observer --scope project    # in each project you installed it in
claude plugin marketplace remove usage-observer                           # once per machine, optional
```

To only pause it, `claude plugin disable usage-observer@usage-observer --scope project`. Uninstalling leaves
your captures in place: delete `logs/agent-telemetry.mod.jsonl` and its rotated `.N` files by hand if you no
longer want them, and the lines the plugin added to `.git/info/exclude` are harmless to keep.

## Similar projects

Several community and Anthropic tools also measure Claude Code usage, and many of them do it well.
claude-observer focuses on per-session decisions: fixed-context and plugin overhead, subagents, and model
and effort, with all data kept in the project's own `logs/`.

- [ccusage](https://github.com/ccusage/ccusage): CLI reports of tokens and cost by day, session and 5-hour block.
- [claude-hud](https://github.com/jarrodwatts/claude-hud) and
  [ccstatusline](https://github.com/sirmalloc/ccstatusline): live status lines for context, limits and cost.
- [session-report](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/session-report)
  (Anthropic): a point-in-time HTML report from transcripts.
- [Claude-Code-Usage-Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor): a live monitor of
  the 5-hour window.
- [codeburn](https://github.com/getagentseal/codeburn) and
  [Splunk token-meter](https://github.com/splunk/token-meter): local tools for cost across several coding agents (codeburn's desktop and menu bar apps send anonymous telemetry by default; its CLI sends nothing).
- [cc-token-usage](https://github.com/LokiQ0713/cc-token-usage): a local CLI and HTML dashboard over transcripts, with
  efficiency figures such as output ratio and cost per turn.
- [Vibe Coding Tracker](https://github.com/Mai0313/VibeCodingTracker): a local TUI and CLI for tokens and cost across
  several coding agents (release builds check for and install updates in the background; `VCT_OFFLINE=1` turns that off).
- [ai-usage-mcp](https://github.com/MohitBansal321/ai-usage-mcp): a local MCP server and CLI that prices prompt-cache
  breaks, keeps history past Claude Code's transcript cleanup in a local database, and checks its figures with a second,
  independent reader.
- [claude-code-otel](https://github.com/ColeMurray/claude-code-otel),
  [Dash0](https://github.com/dash0hq/dash0-agent-plugin),
  [Opik](https://github.com/comet-ml/opik-claude-code-plugin) and
  [Langfuse](https://langfuse.com/resources/engineering/claude-code-usage-cost-tracking): send traces or metrics to an
  observability backend rather than keeping local files.

Claude Code's own `/usage` (last 24 hours or 7 days), `/context` (the current session) and `/insights`
(recent sessions) are the baseline; claude-observer keeps a longer, per-project history.

## Contributing

Issues and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Release notes are in
[CHANGELOG.md](CHANGELOG.md).

Before a release the maintainer runs five checks: correctness, code quality, privacy, supply chain and
compatibility with Claude Code. The supply-chain scanners and the compatibility run need network access (the
compatibility run runs four Claude Code builds: it downloads the minimum, stable and latest builds into a scratch
directory and runs the installed one without changing it). The CI workflows pin Claude Code by version and integrity
hash, and the weekly supply-chain workflow pins the scanners by sha256; the release-time runs are not pinned: the
scanner run uses whatever scanners are on the path (the operator records their versions), and the compatibility run looks up the
stable and latest builds at run time and checks each against its manifest's sha256. The privacy check over real captures is run by the maintainer by
hand; no agent opens a capture.

## License

MIT, see [LICENSE](LICENSE).
