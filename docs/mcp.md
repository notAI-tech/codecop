# CodeCop over MCP: ten tools for a coding agent

A coding agent (Claude Code, Cursor, Codex, any [MCP](https://modelcontextprotocol.io) client) sees ten tools, the same
names in two places: `codecop mcp`, a local server that is part of the CLI, and the CodeCop server's endpoint
(`POST /api/v1/mcp`).

| Tool | Arguments | What |
|---|---|---|
| `what_to_prove` | `ref` or `pr_number`; default the working tree | One list per change in two parts. **Checks**: each changed screen, query, loop, model call or other code, with the states it must show and its `words`. **Questions** (the console's subtitle "Check again"): at most 5 pointed questions on the changed lines (`check`: Event loop, Pattern, Time limit, In a loop, Filters, Case, Long run), each with `why`, `cost`, `answer_form`, `answer_with` (the `prove` call to fill in) and `source` ("From CodeCop's rules" or "Reworded by your agent"); the header says "2 asked of 9 possible · Picked by your agent · $0.26". A row tagged Optional cannot fail the pull-request check. One count line, in rows: "N of M done · A approved · K open", and "X problems fixed · Y left". No rows is a normal result: "Nothing to check in this change, which is fine", with one line of what was looked at. A write asks "touches only the rows it should" (an update, a delete) or "writes once, not per item" (an insert); a changed line that writes a value from the request into SQL text (`format!`, an f-string, a template string; the value traced to a request accessor, a handler's parameter or a local read from one; never a constant, a number parsed first, a name in a table position or a tagged `sql` template) is one row "value pasted into SQL: bind it", state "value bound, not pasted", which CodeCop reads again when run (Problem found while the value is still pasted); a new or changed query is always a normal row and "A new query's timings" applies to it whether or not CodeCop can read the statement: one it could not read whole (a builder or a template it could not follow) asks for the statement as the app sends it first (below), and when that cannot be had the agent measures the sizes and names what grows; a skipped one reads "Not measured: <reason>" (open under Required until a person approves it) and the pull-request comment names every new query not measured. Only a string that merely looks like SQL, not known to reach a database, may be Optional. A new or edited read carries its limit ask ("Holds up to", below); a row with a recorded load and a limit the code has carries `load`, the pair in one line. `expected`: the expected values recorded for the change's files, and at most 3 missing ones (below). |
| `prove` | `item`; `state`; `answer` + `found` + `because`; `skip`; `approved` + `user_confirmed`; `file` (your own recording) | One of three things with a row. Answer it: `prove {item}` and CodeCop runs it (Shown, or Problem found; a new read at three sizes in its sandbox, below); a query row's statement as the app sends it, `answer: {sql}` (or `{sql: "", why}` when it cannot be had); a question's `answer` in its form (an unknown field is refused with the list, a missing one named), or a new query's sizes `{grows, statement: prepared\|literal, command, sizes: [{size, rows: {table: n}, data: generated\|fixture\|copy, runs, p50_ms, p95_ms, rows_returned, result_bytes, temp_bytes, plan}]}` from which CodeCop computes the limit: Claimed, or Problem found when the limit is below the expected value (CodeCop runs a pattern again on your two texts where it can: Shown or Problem found). On a check row you read instead of running: `answer: {ran: "no", at: "path:line"}` with `found` and `because`, recorded as "Read, not run: path:line" (a skip: done, never proven). Skip it: `skip` with the reason (it does not apply, or you could not run it): the row reads Skipped and counts as done, never as proven; a skipped Required answer reads Blocker recorded and stays open until a person approves it. Or your user's approval (only after asking): Approved, never proven. `found` (nothing, fixed, left) + `because` alone: what checking it led to, never proof; `item` may be `path:symbol` for a problem you found on your own. Answers the row's new words. |
| `check_query` | `sql` and/or `at`, `candidates`; or `intent` / `spec` for a new query; `id` to read an ask again, `cancel`; `effort`, `wait_s` | Measures one SQL statement and your alternatives with a same-rows check; with `intent` and no `sql`, what you need to write a new query well (the earlier `plan_query`). See "check_query" below. |
| `request_review` | `pr_number` (a draft is enough) or `ref` (a branch with no pull request); `id` to read it; `budget_usd`, `confirm` | A review of a change's lines on the server (a pull request's, or a branch's against the default branch): problems it can prove, questions in place of doubtful findings. Reading it gives the proof counts and each row without proof with its reason. Paid: a preview with the estimate first, started only with `confirm` and a budget. |
| `context` | `files`, `tables` | Before editing: the notes about them, what went wrong there before (from the repository's fix history, with the fixes), the expected values recorded for them and what the change adds with none (below), what earlier reviews said, the open problems there and the known table sizes, in one compact answer that says what it looked at. |
| `inbox` | `files`, `pr_number`, `limit` | What waits for this caller: CodeCop's open checks and questions, the results of reviews it asked for, replies to its reports. Also says who the caller is. |
| `answer` | `id`, and one of `size`, `no_limit`, `yes`, `intended`, `not_a_problem` with `reason`; `evidence` path:line; `commit` | Answers one inbox item. An answer citing a line CodeCop can read settles by itself; a size is measured by the next scan; a reason stays Claimed until a person accepts it. |
| `note` | `kind`, `about`, `title`, `text`; or `id` with `text`, `retire`, `restore`, `keep`; or `kind: expect` with `item`, `item_kind`, `path`, `expected` (lines), `source` | Saves what the code cannot tell the next person. Kept as Claimed until a person accepts it. Expected values: below. With no scan and no server, the local tool keeps notes in CodeCop's state directory for the repository, never in the checkout. |
| `report` | `kind`, `title`, `body` to send; `id` to read; `id` with `body` or `close` to reply | Tells CodeCop it looks wrong (a wrong result, a failed review, an idea, a question) and reads the reply. |
| `scan` | `id`; `budget_usd`, `confirm`, `parts`, `paths` | The full repository scan: its state, what it proved, what it did not check, its "Could be smaller" list (at most 15 places the repository could lose code, each with a task to hand a coding agent: the files, the action, the lines expected to go, and "the repository's tests still pass"; read from code, never counted as findings), and a preview of running it. Paid: started only with `confirm` and a budget. |

Every tool answer ends with one line saying how many items wait in the inbox ("Inbox: 2 waiting. Read with `inbox`.",
or "Inbox: nothing waiting."). Nothing runs until someone chooses it: connecting an agent starts no job, and the two
paid tools answer a preview with the estimate for this repository first.

What becomes a check row: code the change wrote. A query row is a statement the change adds or edits; a loop row is a
new loop, a loop whose statement the change edits, or a new call inside a loop that reaches a statement (it now runs
once per item). Counted in the coverage line, not listed: a statement whose text the base already has (moved,
re-indented, or only an argument or a name around it changed), a read of one row by its id, a loop where only another
line of its body changed, an unchanged statement reached through a new call outside a loop behind a helper or a
write (it runs once more per call; a read is listed when the changed function calls the reading function itself, at
most 3, or when the calling function is marked hot in `[heat.entries]`; every one with `all`), and a call that replaces one the base
made at the same place (a rename, other arguments), a statement that reads no table (a lock, a function call), and
files that say in their first lines that a tool writes them. Screen rows for the same component and elements in several
files are one row ("and 8 more like it"); a screen whose only changed elements are other listed components is named on
their rows.

A screen row asks "works" and the states its changed lines add or alter, the ones they touch most first, up to 3 more
(`[prove] screen_states_max`): a new or changed empty branch or empty text (empty), an error branch, catch or error prop
(error), a loading, skeleton, pending or disabled-while-fetching (loading), truncation, a width or newly shown user text
(long text), key handlers, focus calls or a dialog or popover opening (keyboard), and a new condition on a permission,
a role or a flag (`<name> off`: the screen without it). A state the change did not touch is not asked; what the
component could show anyway (it waits on a request, draws a list) is a hint under "Also worth a look".

Who picks the questions: your own coding agent when one is installed the way scans find one (`[prove] agent_pick`,
true or false; `CODECOP_PROVE_REFINE=off` turns it off for a run). It makes one read-only pass (Read, Grep, Glob, confined
to the repository: a read outside it is refused; the diff in its prompt; no edits, nothing run) over the possible
questions and returns at most 5 of them, each kept, reworded (a concrete size, the file:line) or dropped with a reason;
it cannot add any. A rewording that is not a question of its kind, or that carries a long unbroken token, a secret's
shape or several lines, is dropped for CodeCop's own words. The pick is stable for the change (a question whose code
changed stays listed and answerable, "No longer raised: the code changed"); your agent picks again when new possible
questions appear, at most 6 times a change, and its picks together are capped at `[prove] agent_pick_max_usd` ($2 a
change, a guard against a runaway). The list says the cost in one line ("Picked by your agent · $0.26"). A possible
question backed by CodeCop's own analysis (a slow regex shape) is kept by rule. `prove` never starts the pick. In the
pull-request check the same pass is made by the model your organisation set up in CodeCop ("Picked by CodeCop's
model"; capped at $1 a change, in the job's spend), unless your agent's pick for the same base and head commit
came with the change (`codecop prove push`): then that pick stands and no model is asked. With no model set up the
check picks in CodeCop's own order ("Picked by CodeCop's rules").

Filters questions are raised only by that pass, never by a rule: when the change touches a list handler, a query or
filter type or a request builder (a text test: at least two added lines naming a filter, `finding_filter` and
`findingFilter` included, in one such file that is not a test, an example or a script; a change without one costs
nothing), it makes one more read-only pass (same reads, its first call capped at $0.50, its cost in the same line)
that follows each filter to the line where rows are compared and asks at most three questions, each citing a line. The
pass is handed where the change touches filters, file by file (each file's added lines that name a filter), so a change
of any size is covered; a change that touches filters in more than 8 files may spend more on this pass (10 cents a file,
up to twice the cap, never above $2 a change). The
answer: `{filter, compared_at (path:line or "nowhere"), compares, value, rows_without, rows_with, result (as intended |
fixed | left), found}`; `result` and `found` say what it led to, so no outer `found` is needed. `[prove] agent_pick =
false` (or no agent): no Filters questions.

Case questions are raised the same way, only by that pass: when the change adds code (at least three added lines of
code, not imports or brackets, in source files that are not tests, examples, scripts or generated), the
same call (one call when both gates are on, about $0.25 a change) also looks for an input or situation the new logic gets
wrong (a value, an empty or missing field, a second call, an item at the boundary, two requests at once), a call in the
changed code that fails midway (labelled "Case: a call that fails") and a request value that reaches a read or a write
without the check its neighbours apply ("Case: who may call it"). At most three, each citing a line the change touched
and naming the input, what the code does with it and what it should do; when unsure it asks nothing, and most changes
get none. Questions from the pass take the free slots first; the Questions stay at most five. The answer: `{input, now
(what the code does now, with path:line), should, result (as intended | fixed | left), why, test (a test you added or ran
that shows it, or "none")}`; `as intended` and `left` need a reason in `why`, and `fixed` on code that did not change is
flagged. Case is not in the default Required answers.

A Long run question is raised by rule, for code the change wrote: a job, task, activity or message handler that runs
under a time limit for the whole run (a Celery, RQ, Dramatiq or Airflow limit, a Temporal activity timeout, a queue's
redelivery limit such as NATS `ack_wait` or an SQS visibility timeout, a route's `maxDuration`, or a timeout the code
puts around a whole job or batch) and reaches a loop over a set that is not fixed, with a network, model, database,
storage or subprocess call per item, whose results are held until the loop ends (a list or map filled in the loop and
read after it; `[prove] long_run_held = false` asks about any such loop). It reads: "This runs under a 1 hour limit (file:line) and keeps its results only when it
finishes: at the limit the whole run is lost, and a retry starts from zero. Save as it goes, or stop before the limit
and keep what is done?" A wait with a time limit the change adds for such a job (a Celery result's `get(timeout=)`) is
asked from the caller's side. One a unit. Its two numbers are asked as expected values (how many items one run gets,
how long one item takes); once both are recorded CodeCop sets them against the limit ("4,000 items × 2 s each ≈ 2.2 h,
against a 1 h time limit: over it"): under the limit the question closes itself with that line (Shown), over it the
row reads Problem found and the pull-request comment names it. The answer: `{keeps (saves each item | resumes | stops
before the limit | input capped | limit above the worst case), at (path:line), worst_case}`. Whether the loop saves as
it goes is not read from names; that is the answer. Long run is not in the default Required answers.

When you answer a question, CodeCop runs it itself where it can and records its own result beside yours: a Pattern
on your two texts and, timed, on long near misses: yours (a Pattern answer names the part of its near miss to repeat
and the time at two lengths) and those it makes from the pattern (Shown when its run agrees;
Problem found, with its figures, when it does not). A Time limit answer gets a note of what CodeCop read at the line
you cite. Event loop and In a loop answers stay Claimed: CodeCop does not time the repository's code for them, and the
result says so.

`[prove]` in codecop.toml, seven keys: `base` (the base ref), `check_again` (true: ask questions), `agent_pick`,
`agent_pick_max_usd` (2.0), `required` (default `["query_figures"]`: which unanswered asks can fail the pull-request
check when proof is required: `query_figures` a new query's timings (its sizes, "Holds up to"), `event_loop`, `pattern`, `timeout`, `per_item`, `filter`,
`case`, `long_run`; a
new or edited query's timings are asked whether or not they are listed, the list only decides whether a missing answer
can fail the check) and
`scratch_globs` (untracked files you make while checking your own work, not part of the change) and `sizes_where`
(`"hosted"`, the default, or `"local"`: where `prove` runs a new read's three sizes while signed in, below).

### Could be smaller (hints on a change)

After Checks and Questions, `what_to_prove` may add a small "Could be smaller" part (`could_be_smaller`): at most 5
hints, never rows, never Required, no answer needed. Only two things are said, both read from code:

- a NEW function at least 80% the same as an existing one, or as another new one: "this new function `x` is 84% the
  same as `y` at path:line: call or extend it; about 24 lines" (the share is of the new function's 6-token shingles
  found in the other; a function more than twice its size, or a copy declared on purpose, is never the other one);
- a NEW export nothing reads: no caller, and its name nowhere else in the repository (tracked and untracked files,
  templates and configs included).

Remove or reuse the code and the hint is gone on the next call. What exists is read from the call graph a scan or an
earlier call wrote (kept per commit in CodeCop's state directory; built once when there is none: seconds on a large
repository); the changed files are parsed again each time. `[prove] smaller = false` turns it off.

When the read-only pass that raises Filters and Case questions runs for the change, the same call (no call of its
own, the same cap) may add up to 3 "not needed" hints on lines the change added: a parameter or option no caller passes
(or every caller passes the same value), a function that only forwards, a defensive branch the caller's guarantee makes
unreachable, an extra fetch of something the caller already holds, and the change's restating or narrating comments
and commented-out code as one hint with a line count. CodeCop hands the pass the call sites it reads, the forwarders and
the added comment lines, and checks each answer before showing it: the cited line must be one the change added, a
parameter must agree with every call site (one that passes it, one that cannot be read whole or a spread argument drops
it), and public API, framework hooks, trait or interface methods, tests and names read in a config or registry are left
alone. Without the pass (no agent, `agent_pick = false`, no model on a pull request) there are none;
`[prove] smaller_unneeded = false` leaves them out.

Each hint has an id (`cs_…`). Decline one with the reason, `prove {item: "cs_…", skip: "<why>"}`, and it does not come
back for those lines. Once a hint listed for the change is gone from the code, the part says so once: "Could be smaller:
3 hints, 2 taken, about 31 lines removed". On the pull request the hints are one count line: "This change could be about
N lines smaller · [view]" (the link opens the change page) while one remains, the "taken" count instead once one was
taken in the job's own record of the change. It never fails the check.

### Expected values ("Expected")

A small record per thing that grows or is bounded, kept in CodeCop (not in the code; the pull-request comment links to it):
the item (a table, an API, a job, a query, a list, an input), where it is (`path`: a file or `file#symbol`), and one or more
lines `<what>: <number with unit>`, each with its source and date. Exact numbers, not buckets:

    photos per album: up to 100,000 (user, 2026-12-12)       how much: the count or size of what grows, per driver
    export API: 5 calls at once (guess, 2026-12-12)           how often / at once
    export API: 2 s (code: api/export.py:40)                  must fit in: a time or size budget, read from code

Recorded with `note {kind: "expect", item, item_kind, path, expected: ["<what>: <number with unit>", ...], source}`;
`source: "user"` only when your user gave the numbers in this session, else `developer` (the default), which reads "guess"
until a person confirms it on the Knowledge page. A guess never replaces a confirmed number of the same `what`, and never
removes a Required answer. A second note on the same item adds lines to its record.

While `codecop mcp` is connected to a console (signed in, not `--no-remote`), `what_to_prove`, `prove` (a new query's
sizes) and `context` also read the expected values the console holds for the repository's project (one read, kept for
`[mcp] remote_refresh_s`). Per item and `what`: a value confirmed here (said by your user) wins over a console guess, a
value confirmed on the console wins over a guess here; otherwise the one recorded here. A value taken from the console
says so on its "Recorded" line ("(from the console: <what>)"). Not signed in or `--no-remote`: no request. A console
that cannot be read changes nothing; the list's notes say so once.

`context` (and `what_to_prove`, under `expected`) names at most 3 missing expected values per change, for the major items
it adds: a new table (a CREATE TABLE, a migration's create_table, a new model or entity), a new route, a new job or consumer (a queue
subject too), a new outbound call or client (an HTTP or gRPC client, a request to a URL in the code), a new cache or
background refresh (a cache built, work on a timer), a new query with no expected value to size it, a new list screen.
`what_to_prove` carries the same lines, so they are named even when `context` was never called. Each line says what to ask your user in one question and
what CodeCop read in the code near it (a timeout, a page size or cap, a LIMIT, a concurrency, a memory limit; a table's
stated size). Ask once, for all of them together.

Limit vs load: where a row's file has a recorded load and the code has a limit on that path, the row carries the pair in
one line, with the arithmetic only when both numbers are known ("50 items × 250 ms each, 16 at once ≈ 1 s, against a 1 s
time limit: no room left").

### A new query's limit ("Holds up to")

**The statement first.** CodeCop reads a statement put together from pieces: string constants, `static`/lazy constants,
`format!` with named constants, and a function that builds one statement in a builder (a struct whose text field reaches
the database call, or sqlx's QueryBuilder): its pushes and appends in order, helpers and methods that return a builder,
a function or closure that takes it as `&mut`, a loop's first round (no separator), `?` kept as bound values. A function
that returns a builder and is called inside another such function is a piece of that statement (read there, its arguments
bound); the outermost one is listed. A constant re-exported from another crate of the workspace is found by its name. A piece an
`if` adds is an optional filter and is left out (bound to made-up values it would match nothing and hide what the statement
reads); an `else` arm is another variant. Where CodeCop still cannot read it whole, the row says what it could not follow
in plain words and asks for the statement as the app sends it: `prove {item, answer: {sql: "<the statement>"}}`, got from
a tiny unit test or a debug print that calls the builder with typical arguments, or the app's query log, or put together by
reading; the hint names the library's own way where CodeCop knows it (SQLAlchemy `stmt.compile(...)`, Kysely
`.compile().sql`, Knex `.toSQL()`, xorm `ShowSQL`, Django `str(qs.query)`, ...). CodeCop checks it is one read it can parse
and plausibly this code's (the names it did read are in it), keeps it (Claimed, sent with `prove push` so the
pull-request check reads it too) and uses it for everything after. A condition built before the query behind an `if`
(an ORM's `builder.Cond`, a list of filters) that the reader followed is kept: the statement is read with every optional
filter on. A piece it could not follow at all is read as no condition, so the tables and what grows are still named, and
only the statement is asked. When the statement cannot be had, the agent measures the sizes and names what grows in
`grows`; CodeCop computes the limit from those numbers (Claimed).

A new or edited read asks for its sizes instead of one timing:

- **What grows**, read by CodeCop from the statement and the indexes the repository declares (SQL, Prisma, TypeORM,
  SQLAlchemy): a table reached by a unique key is one row; by the leading column of an index, rows per that value grow; with
  no usable index, rows in the table; an IN list, `= ANY($n)` or `unnest($n)` adds the list's length; GROUP BY, DISTINCT
  and windows add unique values; json/array aggregation makes the result's bytes grow; two joins fanning out from one row
  multiply. Your agent may correct it in `grows`. Nothing grows (unique keys, an index-ordered LIMIT): no sizes are asked.
- **Three sizes**, the largest at the expected value (else a default ladder, and the missing expected value is named), the
  other tables kept at the same rows. One size is enough at a confirmed expected value when it is 100× under the budget.
- **The answer**: per size the rows counted per table, where the data came from, runs, p50, p95, rows returned, result
  bytes, temp bytes and the plan's main step; the statement as the app sends it (prepared or literal) and the command.
  Refused with the reason: a p95 over twice the p50 (run that size again), rows counted under the size claimed, sizes not
  growing, the largest under 10× the smallest.
- **The limit is CodeCop's**, never the agent's: on the median, interpolated when a size is already over the budget, flat
  when the growth between the last two sizes is under 0.3, else extrapolated from the largest size at least linearly;
  never across a change of the plan's shape (join kind, aggregate kind, index or full scan): "unsure, measure a fourth
  size". The result's bytes are held to their own budget the same way; the lower limit wins.
- **Budgets**: 100 ms for a query that runs per request or per item (in a loop), 1 s elsewhere, 50 MB of result; a `must
  fit in` value recorded for the query wins. `[prove] query_ms_hot`, `query_ms`, `query_result_mb`; hosted: the settings
  proof.query_ms_hot and proof.query_ms (Advanced).
- **CodeCop runs the sizes itself** on `prove {item}` (a new query's `answer_with`; and in the pull-request check, for up
  to `[prove] ci_sizes_max` rows, also when the agent skipped them) where it can, on ClickHouse and PostgreSQL: the tables from the repository's DDL and migrations, the growing table
  at each size with generated rows that all match the statement's fixed filters (a column compared with one value holds it
  on every row; a grouped column gets about 20 rows per value; a ClickHouse JSON column gets the paths the statement reads;
  every value it compares with `=`, `IN` or `= ANY`, lists included, is then taken from the rows made, a list holding
  `[prove] sizes_list_len` (50) of them), run in the engine's container (one warm-up, five runs). Only the SQL runs, in the container. Bounded by `[prove]
  sizes_max_rows` (4,000,000: larger sizes are scaled down and the limit above them is "estimated beyond what was run"),
  `sizes_max_gb` (3), `sizes_max_s` (420) and `sizes_timeout_s` (60 per statement). The row then reads Shown (or Problem
  found) with "CodeCop ran 3 sizes in its sandbox". Where it cannot (no container runtime, an engine it has no sandbox for,
  no table definition, a list's length as what grows, a statement that still finds none of the rows made for it, with the
  filter that matched nothing named where CodeCop can tell), it says why in plain words and you measure them (Claimed).
- **Where the sizes run.** Not signed in, or `codecop mcp --no-remote`: on this machine, in Docker or Podman. Signed in
  (`codecop login`): on CodeCop's runner by default, whether or not the repository is connected to the console and
  whether or not it was ever scanned; `[prove] sizes_where = "local"` keeps them on this machine. What is sent to the
  console: the statement as measured, its tables' definitions (the `CREATE TABLE` text CodeCop read from the
  repository's schema files), how the rows are generated, the sizes, the run's bounds and the row's limit (expected
  value, budgets) (`schemas/sizes.schema.json`). No repository code, no other file, no row of a real database. The
  runner measures it in a fresh sandbox with no network and sends back what each size read, used and took; the limit and
  its words are computed on this machine as for a local run, and the record (Shown, by CodeCop) says it ran on
  CodeCop's runner. The connected repository of the same name owns the ask; with none it is the organisation's. The
  console's bounds apply (assist.sizes_max_rows, sizes_max_gb, sizes_max_seconds, sizes_statement_seconds), and
  assist.enabled off refuses it. `prove` waits up to about 45 s: when the runner is not done it answers "Measuring on
  CodeCop's runner; call prove for this row again to get the result", keeps the ask with the row, and the next `prove`
  of the row or `what_to_prove` picks the result up (the same statement and sizes are never sent twice while one is
  running). No runner online, a refusal or an error: the sizes run on this machine and the answer says "Measured on
  this machine: CodeCop's runner could not take it (reason)"; with no container runtime either, the row reads why, with
  both reasons. The pull-request check measures inside its own job, as before.
- **What CodeCop's own run rests on**: what each size reads and uses, as the engine counts it (ClickHouse: rows and
  bytes read, peak memory and CPU time from its query log; PostgreSQL: rows, pages hit or read as bytes, sort and hash
  memory and whether it spilled, from `EXPLAIN (ANALYZE, BUFFERS)`). How it grows is read from rows and bytes read, not
  from time; the limit is the smallest of where bytes read pass the read budget (`[prove] query_read_mb_hot` 100 MB on a
  request or per-item path, `query_read_mb` 1 GB elsewhere; hosted: proof.query_read_mb_hot / proof.query_read_mb),
  where memory passes `[prove] query_memory_mb` (hosted: proof.query_memory_mb; unset: 2 GB on ClickHouse, whose
  GROUP BY holds its groups in memory and whose memory moves 10-30% between identical runs, 50 MB on PostgreSQL; a value
  you set applies to every engine) and where time passes its budget.
  In the pull-request check, the console's Advanced settings also set how many new queries are measured per check
  (proof.ci_sizes_max, 3), the largest size (proof.sizes_max_rows, 4,000,000 rows) and what the model's pick of the
  questions may spend (proof.pick_usd, $1; 0: CodeCop's own order); they reach `codecop ci proofs` as `--query-memory-mb`,
  `--sizes-max` and `--sizes-max-rows`. Time is the fastest run (its
  CPU time where the engine counts it); time alone finds a problem only past twice its budget, and between one and two
  times the row says it is close to its time limit without failing. The row reads "`name`: holds up to about 1,200,000
  rows per shop (what it reads passes 1 GB there): at 5,000,000 rows per shop it reads 4 GB and uses 7 MB (budget 1 GB
  read, 50 MB memory); time 500 ms. Expected: ... Problem found."
- **The row reads** (an answer you measured) "`name`: holds up to about 32 names per call (3 / 30 / 300 → 0.10 / 1.1 / 10.6 s; p50 passes the 1 s
  budget there). Expected: names per call: 300 (user). Problem found." Problem found when the limit is below the expected
  value; "Holds to 8× the expected size." above it.
- "A new query's timings" in Required answers is this answer.

Settings, people, secrets, connections and deletes are not tools. They are done in the console, the API and the CLI; a
tool that meets one says so with the console link.

## Local and hosted

| Tool | Local: `codecop mcp` in the repository | Hosted: `https://<your server>/api/v1/mcp` |
|---|---|---|
| `what_to_prove`, `prove` | the working tree or the commit checked out: lists the change, runs a row (Shown), records an answer, a skip or an approval, attaches your recording (Claimed) | a pushed change (`pr_number` or `ref`): the list the server holds, sent by `codecop prove push` or made by the pull-request check; `prove` records an answer, a skip, an approval, or an uploaded recording (by its SHA-256) as Claimed. The server runs nothing from these tools, and says so when no list is stored |
| `check_query` | a warm sandbox on this laptop, on the out dir's scan | the warm sandbox of the runner that holds the last full scan |
| `context` | the out dir's last scan: notes, the statements in a file with what was measured, loops, a table's facts; `at` for one statement; no arguments: what to work on first, by measured production load | the project: notes, open findings, earlier pull-request reviews, table sizes |
| `inbox`, `answer` | the last scan's checks and open questions | the project's checks and questions, review results, replies to reports, your blockers that were answered, questions on your changes, your claims a person rejected |
| `note` | one file in `.codecop-learnings/` (with no scan: CodeCop's state dir); while connected, also the project's notes in the same call (`where: "local"` keeps it here) | the project's notes |
| `scan` | reads the last local scan (proven fixes, what was not asked, the Could be smaller list); never starts one | reads the hosted scan (its Could be smaller list too); previews and, confirmed, starts one |
| `request_review`, `report` | forwarded to the server when signed in | yes |

`codecop mcp` never touches the network for a local form. When you are signed in (`codecop login`, or `CODECOP_TOKEN`)
the same ten names also reach the server: a tool with both forms uses the local scan, and the server with
`where: "hosted"`, with an argument only the server's form takes (`project`, `confirm`, ...), or when the directory has no
scan; `inbox` shows both. Only the tool's arguments go to the server; nothing from the out dir is sent. `--no-remote`,
or `remote = false` under `[mcp]` in codecop.toml, turns this off. `--org` and `--project` set the defaults; the project
defaults to the console project of this repository.

Which console repository this checkout is: `repo = "<owner/name>"` under `[mcp]` in codecop.toml, or
`codecop mcp --repo <owner/name>`; without it, the origin remote's owner/name (with no origin, the directory's name). The
automatic upload names the repository so, the hosted tools' project is found from it (with no local scan too), and a
server tool that takes `repo` gets it. The console matches owner/name, name, or the part after the slash, without case.
When no connected repository or several match, the upload is refused and the agent's next answer (also in the
structured answer's `console`) lists the names the console has that your token may see, and says to set `[mcp] repo`.

The local forms read `inventory.json`, `findings.json`, `db_match.json`, `db_catalog.json`, `advisor.json`,
`patterns.json`, `scenarios.json` and `agent_plan.json`, and re-read them when a new scan rewrites them. `check_query`
runs statements only in a sandbox on this laptop, on generated data (and, only where a connection is opted in, plans or
runs the statement read-only on a real database: see "Real database").

`codecop prove push` (signed in, in the checkout) sends a change's list, its records and the recordings they cite to the
server for the commit checked out, so the pull request and the console show the same list. Sent: each item's id,
kind, place, name, states and a hash of the code; the records (a statement you gave as the app sends it is one); the
recordings; the expected values recorded on this machine for the change's files and items (into the project's expect
notes, merged per item, each line keeping its source, so the pull-request comment never says "Missing" for a value your
user gave). Not sent: statement text CodeCop read, or any code beyond the lines a record already cites. `--dry-run` prints
what would go.

While `codecop mcp` is connected to a console (signed in, not `--no-remote`), the same goes there by itself: after each
`prove` that records something (an answer, a skip, an approval, a recording attached with `prove {item, state, file}`)
and after `what_to_prove`, in the background, and once more when the agent's session ends. The change is named by its
branch, marked as made with uncommitted edits when it was. What the console already holds is not sent again. When a send
fails (the console is away, the repository is not connected there), the agent's next answer says so in one line and the
next `prove` or `what_to_prove` tries again. `[mcp] push = false` turns this off; `--no-remote` sends nothing.

Size limits: a recording over `[prove] recording_max_mb` (500 MB) is refused when it is attached; the console takes one
recording up to its setting `proof.recording_max_mb` (500 MB by default, at most 1,000) and one upload of the list and
records up to `proof.upload_max_mb` (64 MB). Above them the answer names the limit and asks for a shorter clip (a
smaller window or a lower frame rate does the same); the row reads Stale on the console until a file it can take arrives.

## Set up

First steps in Claude Code:

1. Install the CLI: `pipx install codecop`.
2. Install the plugin, inside Claude Code: `/plugin marketplace add notAI-tech/codecop`, then
   `/plugin install codecop@codecop`. Or, without the plugin, run inside the repository
   `claude mcp add codecop -- codecop mcp` and `codecop skill install`.
3. Build as usual: the agent calls the tools on your working tree. No scan and no console are needed.
4. Optionally `codecop login` (or `CODECOP_TOKEN`): the same local server then also reaches the console (below).

The plugin brings the local server and the skill. Its server is `codecop mcp`, started in the directory the session
runs in, over stdio (with no arguments it serves that repository and its out dir, kept in CodeCop's state dir outside
the repository). It declares only the local server, not the hosted endpoint: signed in, the local server already
forwards the hosted tools, uploads your proof, reads the console's expected values and measures on CodeCop's runner, and
a second server would list the same ten tool names twice. In `/mcp` it shows as `plugin:codecop:codecop`. Use the plugin
or `claude mcp add`, not both: a server added with exactly `claude mcp add codecop -- codecop mcp` is the same command,
and Claude Code starts it once (the one you added wins); one added another way (`--print-config`, other arguments, the
hosted URL under the name `codecop`) is a second server with the same tools, so remove it (`claude mcp remove codecop`).

When the `codecop` command is not on Claude Code's PATH, the plugin looks where pipx and uv install it, then runs the
CLI from PyPI with `uvx` or `pipx run` if either is installed. With none of them, `/mcp` shows the server failed with
"The command line tool is not installed: install it with pipx (or install uv), then restart Claude Code." Claude Code
replaces the command's own name in that error, so the full line, with `pipx install codecop`, is in the server's log
(`claude --debug`).

A scan is optional; it adds what was measured on the whole repository:

```sh
codecop scan                         # a person starts it; with a pull (codecop db pull) for production load
codecop mcp --print-config           # the JSON to paste, for other clients
```

The sandbox needs Docker or Podman. An agent often starts `codecop mcp` with a short PATH (`/usr/bin:/bin`); CodeCop
also looks where they install themselves (`/opt/podman/bin`, `/usr/local/bin`, `/opt/homebrew/bin`, `~/.docker/bin`,
Docker Desktop's and Rancher Desktop's folders). Elsewhere, set `CODECOP_CONTAINER_RUNTIME` to the program's full path in
the server's `env`.

For other clients, `--print-config` prints the snippet for Claude Code (`.mcp.json` in the repository) or Cursor (`.cursor/mcp.json`):

```json
{"mcpServers": {"codecop": {"type": "stdio", "command": "/path/to/codecop", "args": ["mcp", "/repo", "--out", "/repo/.codecop"]}}}
```

### Skill

The tools answer; the `codecop` skill tells the agent when to call them: `context` before editing, `what_to_prove` and
`prove` after writing a change that touches a screen, a query, a loop or a model call (no rows: nothing to prove),
`request_review` on a draft with the user's budget, `inbox` and `answer` when an answer says something waits, `note` and
`report`; how to read what comes back (only Fixed and Shown are proof; Claimed is not; a trade-off is never a win) and
the budget rule. One file, `skills/codecop/SKILL.md` (shipped in
the CLI package), served by the server:

| Route | What |
|---|---|
| `/skill/SKILL.md` | The skill (Claude Code format). `?download=1` sends it as an attachment. |
| `/skill/AGENTS.md` | The same guidance as a section between `<!-- codecop:begin … -->` and `<!-- codecop:end -->`, for agents that read AGENTS.md or rules files (Codex, Cursor, Gemini and others). |
| `/skill/install.txt` | One paragraph to paste into any agent: fetch the skill, add the MCP server. |

```sh
codecop skill install                  # ~/.claude/skills/codecop/SKILL.md (--project: ./.claude/skills/codecop/)
codecop skill install --agents-md      # also add or update the CodeCop section of ./AGENTS.md
curl -fsSL https://<your server>/skill/SKILL.md --create-dirs -o ~/.claude/skills/codecop/SKILL.md
```

Both are idempotent: the CLI replaces its own file and its own section, nothing else in AGENTS.md. In Claude Code the
plugin brings the local MCP server and the skill in one install (Set up, above).

`codecop mcp [path] --out <dir>` runs the server on stdin and stdout. `path` (default `.`) is the repository: when it is a git
checkout, every answer says how many commits HEAD moved since the scan.

## The older tool names

Before the ten, `codecop mcp` listed one tool per question. Only the ten are listed now; the older local names still
answer when an agent calls them:

| The ten | The older local tools it covers |
|---|---|
| `context` | `priorities` (no arguments), `statement` (`at`), `table` (`tables`), `call_patterns` and `learnings` (`files`), `findings` |
| `check_query` | `check_query`, `plan_query` (`intent`), `result` (`id`), `sandbox` (`sandbox: status\|up\|down`) |
| `inbox` | `checks`, the open questions of `learnings {questions: true}` |
| `answer` | `check_answer` |
| `note` | `learn` |
| `scan` | `findings {state: fixed}`, `not_asked` |
| not covered (older names only) | `project`, `project_update`, `exec_level`, `hunt`, `likely` |

A table's answer in `context` holds real rows and size, indexes, the definition in code, the statements that read it by
measured load with their state, and the table changes proposed with their read gain, insert cost and state.
It also gives column statistics (distinct values, null share, width, order correlation: from the warm sandbox's
generated rows, `[generated sandbox]`, or a pull's `pg_stats` aggregates, `[pulled real-database facts]`; none for a table
under `small_table_rows`), and each index with the statements of the last scan whose measured plan used it. Never values.

## check_query: while the agent writes

One tool, four uses, each with a CLI twin. Every question becomes one stored **ask** (`<out>/assist/asks/ask_<id>.json`,
in the form `schemas/ask.schema.json` describes, ready to upload unchanged); the tool and the CLI are views of it.

| Use (the older tool name) | CLI | Arguments | Answers |
|---|---|---|---|
| `check_query` | `codecop check "SQL" [--at file:line] [--candidate SQL]... [--index DDL]... [--effort] [--wait S]` | `sql` and/or `at`; `candidates` (each a statement or `{sql, setup: [CREATE INDEX ...], note}`); `effort`; `wait_s` | The verdict first, the statement to use, evidence as ratios and rows read, caveats, the ask id. |
| `plan_query` | `codecop plan "intent" [--spec spec.json] [--candidate SQL]... [--writer caller\|codecop]` | `intent`, `spec` {from, fields, filter, sort, page}, `candidates`, `writer`, `effort`, `wait_s` | Without candidates (default mode): the tables, columns, indexes, sizes and access paths needed to write one, and a statement the rules wrote from the spec (not measured). With candidates: measured like `check_query`. |
| `result` | `codecop asks [ID] [--wait S] [--cancel]` | `id`, `wait_s`, `cancel`; none: this session's asks | One ask (waiting for its measurement up to `wait_s`), or the list. |
| `sandbox` | `codecop sandbox status\|up\|down` | `action` | Warm or not, the tables loaded and at what scale, what is still warming, when it stops, what is allowed. |

**Local or hosted.** Locally these run on this laptop, on the out dir's scan. The server's `check_query` answers the
same questions on the server (it reads an ask again with `id`, or cancels it); on the command line `--hosted` on `codecop check`, `codecop plan`,
`codecop asks` and `codecop sandbox status|up|down`; in the console the "Check a query" panel on a finding and under a
call site's SQL; in the API `POST /orgs/{org}/asks` and `/repos/{id}/sandbox` (schemas/management-api.md).

| | Local (`codecop mcp`) | Hosted (the server's `check_query`, `--hosted`) |
|---|---|---|
| Data | the out dir's last scan, generated on this laptop | the last full scan of the default branch, on the runner that holds it (its saved test data when it matches, else generated) |
| check, plan, result, sandbox | yes | yes; the ask record is the same (`schemas/ask.schema.json`) |
| plan_query `writer = codecop` | yes, agent spend (estimate) | refused: hosted checks never spend on an agent |
| Real database (`[assist.real_db]`) | when opted in | no |
| Cost | no agent, nothing spent | no agent, nothing spent; a warm sandbox takes one running job of the organisation until it idles out (`assist.idle_minutes`), and yields to queued work |
| Settings | `[assist]` in codecop.toml | the console's "Query check" settings (`assist.*`) |

A hosted ask needs a full scan of the default branch; with none it says so and starts nothing.

**Effort.** `instant`: parse, the repository's schema (a table or a qualified column the definitions do not have makes it
"Could not be judged" with the reason), the problem shapes the rules name (`[claimed]`: OFFSET paging, every column read,
a filter or a sort no index serves, the last scan's causes), the table facts, and the state the last scan gave the same
statement, said as the scan's. No sandbox run; well under a second. `quick`: on the warm sandbox, the statement (the
scan's runnable form when the scan measured it, else your text with each placeholder typed from its column and given a
value the generated rows hold), then up to `max_candidates` candidates: yours, the variants the last scan measured for
it, the index advisor's; each with the scan's same-rows check (ties and LIMIT rules included) and, for an index that
reads less, its insert cost. Where the calling code only tests whether rows exist, the yes/no form too. `auto`
(default): instant at once, quick when it lands within `wait_s`, else the id (`wait_s: 0` returns the id at once). The server answers one request at
a time over stdio: a call that waits holds the next one, so an agent that wants to keep working passes `wait_s: 0` and
reads the id with `check_query {id}` later.

**Verdicts** are the product's states: Verified better (Fixed), Trade-off (reads less, costs inserts, memory or CPU over
a limit), Nothing to gain, Needs another fix, Could not be judged. A candidate that was not measured, returns other rows,
changes results by design, or whose sameness was not shown, is never called better. Evidence is rows and pages read as
ratios of your statement's, never sandbox milliseconds. An instant answer is never better than "Could not be judged".
These are the words a tool answer prints. People see them as: Fixed, a trade-off named by its cost ("Faster · inserts 1.3× slower"; "Faster here, slower elsewhere" only when no cost is known),
"Nothing to fix", "Problem found, no fix yet" and "Couldn't test"; use those words with a person.

**plan_query writer.** `caller` (the default, `[assist] plan_writer`): the calling agent writes candidates and CodeCop's
rules add theirs; nothing is spent on an agent. `codecop`: CodeCop's own agent (the agent runner and run budget of a
scan) writes up to three; each call is capped at `max_call_usd` and the MCP session at `session_budget_usd` (estimates,
shown on the ask). The mode selected is the one that runs: `codecop` with `codecop_writer_allowed = false` is refused,
not switched.

**The warm sandbox.** `codecop sandbox up` (or `check_query {sandbox: "up"}`, or the first quick ask when `sandbox_warm =
"on_demand"`) starts a keeper process for the out dir. It starts the engine's sandbox container (labelled with the keeper
as owner; PostgreSQL publishes no port, ClickHouse only on 127.0.0.1), loads the tables the last scan loaded at its
largest scale, each at the row count the scan measured on, from the scan's stored definitions and profile, keyed as the
bench keys its loads, and then measures queued asks one at a time. While it warms, `check_query` answers at instant and
returns the id. It removes its container and volume on `codecop sandbox down`, after `sandbox_idle_s` with no ask, on
SIGTERM, or when it fails; a keeper killed outright leaves a container whose owner is gone, which `status`, `down` and
the next sandbox start of any CodeCop run remove. Each ask's setup (an index) is dropped after its candidate. Loading
takes time: about six minutes for a 15-table PostgreSQL scan whose largest tables hold 300,000 wide rows (measured on a
laptop with podman); `sandbox_tables` keeps fewer warm.

**Real database.** Off unless a connection `codecop db` knows is opted in:

```toml
[assist.real_db.postgres]          # the connection's name, as `codecop db check` lists it
mode = "plan"                      # off (default) | plan (EXPLAIN, never executed) | execute (read-only run)
env_file = ".env.readonly"         # optional; else the environment
```

Then a quick ask also plans (or runs) the statement there, PostgreSQL only: one statement, parsed with the SQL parser and
re-rendered from its tree; SELECT (or EXPLAIN of a SELECT) only; nothing that writes, locks, sets or calls a function off
the built-in allow-list; a read-only session and a READ ONLY transaction that is rolled back; `real_statement_timeout_s`,
`real_lock_timeout_s` and `real_row_cap`; a statement with parameters gets only its generic plan (PostgreSQL 16+). What
comes back is node types, table and index names, row counts, buffers and the server's time: never a row, a predicate or
a value. Every statement sent is in `db_audit.jsonl` with the ask id. Nothing from a real database is called a win.

### Settings (`[assist]` in codecop.toml)

| Key | Default | What |
|---|---|---|
| `enabled` | true | Agents may ask at all |
| `default_effort` · `max_effort` | auto · quick | What a call gets when it names none; the highest level (this version builds instant and quick) |
| `wait_s` · `wait_s_max` | 20 · 60 | How long a call blocks for the quick result; the longest any call may block |
| `max_candidates` | 6 | Candidates measured in one ask (yours first) |
| `max_sql_chars` | 20000 | A longer statement is refused |
| `runs` | 0 | Timed runs of a statement at quick; 0: the last scan's |
| `insert_rows` · `insert_rounds` | 0 · 0 | An index's insert-cost measurement (rows per side, rounds); 0: the last scan's |
| `resources` | false | CPU and memory runs at quick |
| `statement_timeout_s` · `call_seconds` | 30 · 120 | One statement in the sandbox; sandbox time of one ask (later candidates are not run, and said) |
| `plan_writer` · `codecop_writer_allowed` · `writer_model` | caller · true · sonnet | plan_query's default writer; whether `codecop` may be selected; its model |
| `max_call_usd` · `session_budget_usd` · `writer_est_usd` | 1 · 5 · 0.15 | Agent spend of one call and one MCP session at most, and the estimate shown before a call (all estimates) |
| `sandbox_warm` | on_demand | on_demand, or off (instant only) |
| `sandbox_idle_s` · `sandbox_start_timeout_s` · `sandbox_poll_s` | 1800 · 600 · 0.2 | Idle stop; start limit; how often the keeper and a waiting call look |
| `sandbox_tables` | all | Tables to keep warm: all the last scan loaded, or a list |
| `keep_days` | 90 | Ask records older than this are removed when asks are listed |
| `small_table_rows` | 1000 | Below this, no column statistics |
| `real_statement_timeout_s` · `real_lock_timeout_s` · `real_row_cap` | 5 · 2 · 10000 | Limits on the real database |

## The server's endpoint

The server has one MCP endpoint, `POST /api/v1/mcp` (streamable HTTP, stateless, JSON answers, a bearer token). It
lists the ten tools to every caller, whatever the role. Each tool calls the management API with the same token, so
scopes, roles, the project restriction, the rate limit and the audit trail are the API's: a viewer reads, a developer
answers, notes, reports and starts what the organisation's budget rules allow.

Ways in:

- Through `codecop mcp` once you are signed in (above).
- Directly over HTTP, with a token in the `Authorization` header (`codecop mcp --print-config --http` prints this):

```json
{"mcpServers": {"codecop": {"type": "http", "url": "https://<your server>/api/v1/mcp", "headers": {"Authorization": "Bearer <token>"}}}}
```

In Claude Code the same, as one line:

```sh
claude mcp add --transport http codecop https://<your server>/api/v1/mcp --header "Authorization: Bearer <token>"
```

- Directly over HTTP with OAuth, no token to copy: `claude mcp add --transport http codecop https://<your server>/api/v1/mcp`.
  The endpoint answers 401 with `WWW-Authenticate: Bearer resource_metadata=…`; the client finds the authorization server
  (`/.well-known/oauth-protected-resource/api/v1/mcp`, `/.well-known/oauth-authorization-server`), registers itself
  (`/oauth/register`, public client, PKCE S256), and opens `/oauth/authorize` in the browser. You sign in, pick the
  organisation (or one project in it) and approve. The client gets an access token limited to that organisation, and a
  refresh token that rotates on every use (a reused one ends the grant). Its scopes are those of a `codecop login`: the
  developer set, and the admin scopes only where you are an admin (the consent page says where); every call cuts them to
  your role at that moment, so a person who is no longer an admin loses them at once. Over OAuth, secrets (credentials,
  tokens, share links), people and deletes are refused with 403 `console_only` whatever the token carries: they stay in
  the console. Settings > General lists these clients and revokes them; so does `DELETE /api/v1/me/oauth-grants/{id}`.
  Server settings: `CODECOP_OAUTH_ACCESS_MINUTES` (60), `CODECOP_OAUTH_REFRESH_DAYS` (90), `CODECOP_OAUTH_CODE_SECONDS`
  (300), `CODECOP_OAUTH_RATE_LIMIT` (600 requests a minute to `/oauth/*` per client id; per address for registration),
  `CODECOP_OAUTH_MAX_REDIRECT_URIS` (20).

Transport: one JSON-RPC message per POST (a batch answers the JSON-RPC error -32600, a body that is not JSON -32700);
`GET` and `DELETE` on the endpoint answer 405 (no server-sent event stream, no sessions to end).

### ChatGPT

In ChatGPT, add a custom MCP server (Plugins, the plus button, "Add custom MCP server"): the URL is
`https://<your server>/api/v1/mcp`, authentication OAuth. ChatGPT registers itself (`/oauth/register`) with the redirect
`https://chatgpt.com/connector_platform_oauth_redirect` (CodeCop sends the `iss` parameter of RFC 9207, which this
redirect needs), sends `resource` on authorize and token, and uses PKCE S256. You approve on the consent page as above.
For ChatGPT (an OAuth client or user agent that names ChatGPT or OpenAI) the server lists, after the ten, `search`
({query} -> {results: [{id, title, url}]}) and `fetch` ({id} -> {id, title, text, url, metadata}) in the shapes ChatGPT's
deep research and company knowledge call, each answered as JSON text and as `structuredContent`; they wrap `/search` and
the finding, table, run and overview reads. Both stay callable for any client. Tools that spend money
(`request_review`, `scan`) answer a preview with the estimate first and act only with `confirm: true` and a budget.
Sources, read 2026-12-06: developers.openai.com/api/docs/mcp (search and fetch), developers.openai.com/plugins/deploy/connect-chatgpt
(adding the server), developers.openai.com/plugins/build/auth (redirect URI, PKCE, `resource`).

### Codex

In `~/.codex/config.toml`: `[mcp_servers.codecop]` with `url = "https://<your server>/api/v1/mcp"`, then
`codex mcp login codecop` signs in through the browser (`--no-browser` prints the link; paste the redirect URL back).
Or skip OAuth with `bearer_token_env_var = "CODECOP_TOKEN"`. Codex waits 10 s for startup and 60 s per tool call by
default (`startup_timeout_sec`, `tool_timeout_sec`). Source, read 2026-12-06: Codex's MCP page (learn.chatgpt.com/docs/extend/mcp).

### Clients

The same two servers in each client's own form: local is `codecop mcp` over stdio (run from the repository), hosted is
the HTTP endpoint with OAuth sign-in or a bearer token. `<url>` is `https://<your server>/api/v1/mcp`.

| Client | Local | Hosted |
|---|---|---|
| Claude Code | `claude mcp add codecop -- codecop mcp` | `claude mcp add --transport http codecop <url>` (OAuth in the browser), or add `--header "Authorization: Bearer <token>"` |
| Codex CLI | `codex mcp add codecop -- codecop mcp` | in `~/.codex/config.toml`: `[mcp_servers.codecop]`, `url = "<url>"`, then `codex mcp login codecop` (OAuth in the browser); or `bearer_token_env_var = "CODECOP_TOKEN"` (the token is read from that environment variable) |
| Cursor | `.cursor/mcp.json`: what `codecop mcp --print-config` prints | `.cursor/mcp.json`: what `codecop mcp --print-config --http` prints |
| VS Code | `code --add-mcp '{"name":"codecop","type":"stdio","command":"codecop","args":["mcp"]}'` | `code --add-mcp '{"name":"codecop","type":"http","url":"<url>","headers":{"Authorization":"Bearer <token>"}}'` |
| Gemini CLI | `gemini mcp add codecop codecop mcp` | `gemini mcp add --transport http codecop <url> --header "Authorization: Bearer <token>"` |
| Zed | settings file, `"context_servers": {"codecop": {"command": "codecop", "args": ["mcp"], "env": {}}}` | settings file, `"context_servers": {"codecop": {"url": "<url>", "headers": {"Authorization": "Bearer <token>"}}}` |

Each form follows the client's own documentation (Claude Code `claude mcp add --help`; Codex "Configure with the CLI" and
"Configure with config.toml"; VS Code's MCP configuration reference; Gemini CLI `gemini mcp add`; Zed's MCP page). The
Cursor row rests on `--print-config`, as above. A client not listed takes the JSON that `--print-config` prints.

Roles are the API's. A `codecop login` or OAuth sign-in can do what your role allows, checked on every call: read,
answer checks, add notes (stored Claimed; a person accepts them in the console), send reports, and start a review or a
scan with a budget and `confirm`. An organisation token with the "Coding agent (MCP)" access on Settings > Tokens
carries the developer set. State words are the ones people see (plain.py): Fixed, Problem found, no fix yet, Couldn't
test, Nothing to fix (a saving too small to matter: Nothing to fix · too small to matter, its cost still said), and a
trade-off named by its cost (Faster · inserts 1.3× slower).

`[mcp]` settings in codecop.toml: `remote` (true), `repo` ("": origin's owner/name), `push` (true), `remote_timeout_s` (60), `remote_list_timeout_s` (5),
`remote_refresh_s` (300), `max_chars` (16000: the most one
`context` answer holds). Server settings: `CODECOP_MCP` (on), `CODECOP_MCP_FULL_TOOLS` (off), `CODECOP_MCP_MAX_CHARS`
(16000), `CODECOP_MCP_LIMIT` (15), `CODECOP_MCP_MAX_LIMIT` (100), `CODECOP_MCP_LOG_LINES` (80).

### The full tool set (off by default)

Before the ten, the endpoint listed about fifty `console_*` tools: the whole console, one tool per task. They are still
in the server, and listed after the ten when it runs with `CODECOP_MCP_FULL_TOOLS=1`; a call to one while it is off
answers "Unknown tool" with the ten names. Among them are tools that change settings or place repositories (admin only,
checked against the role on every call); that is why they are no longer shown to a coding agent by default. Over OAuth,
secrets, people, connections and deletes are refused with 403 `console_only` whatever the token carries.

### report: talking back to CodeCop

When a result looks wrong, a scan or review failed, a table definition is missing, or the agent has an idea or a
question, it sends a report and reads our answer later (the console calls these tickets):

```
report kind="problem" title="Finding looks wrong: the index exists" body="…" finding_id=12
report id=7        # the thread, with CodeCop's answer
report id=7 body="Confirmed on the next scan." close=true
```

States: `open` → `answered` → `planned` → `implemented` (set by CodeCop once the change is deployed and live) →
`fixed`, or `review` or `declined`; `closed` when the asker is done (a reply opens it again). The same from a terminal: `codecop ticket new|list|show|reply`; from the API: `/api/v1/orgs/{org}/tickets`;
in the console: Help > Tickets. Limits: `CODECOP_TICKETS_MAX_BODY_CHARS` (20000) and
`CODECOP_TICKETS_PER_ORG_PER_DAY` (200). Never put secrets, connection strings or production rows in a ticket.

## What an agent is told

Every line names its basis: `[production]` (the pulled query log or catalog), `[sandbox]` (measured on generated data)
or `[claimed]` (a rule, the code or an agent; not measured). Sandbox figures are ratios of a change against today, never
milliseconds or sizes: a sandbox absolute is not a production figure, and agents repeat the numbers they are given.
When the sandbox was graded off against production the answer says "not judged" and the ratio is direction only.

A local evidence answer names its source (out dir, files, scan commit and age) and the rules: nothing is a win unless
the sandbox verified it (same rows, reads less), a trade-off is not a win, an estimate is not a saving. States read
Fixed, Needs another fix, Not judged, Nothing to gain, Not examined in a tool answer; a person sees the last three
judged ones as "Problem found, no fix yet", "Couldn't test" and "Nothing to fix" (terminal, report and console).
For proof rows: proven means CodeCop ran it (Shown, Fixed); Claimed (the agent's answer or recording) is recorded, not
proven; Skipped is a row skipped with its reason (it counts as done, never as proven; the strip counts skips);
Blocker recorded is a Required answer that was skipped (open until a person approves it); Approved is a person's word, never proof. The last line of
every answer is the inbox count.

## Not in scope

No settings, people, secrets, connections or deletes; no proving on a pushed branch from the server yet; no starting a
prove job from MCP (`codecop scan --sandbox hosted`), no thorough level (two
sizes, CodeCop's agent at check time), no diff input, no writes in `check_query`, no code map or free-text "ask"
(measured evidence changes an agent's verdict; a generic code map does not).

The server speaks the MCP stdio transport with the `initialize` handshake (revisions 2024-11-05 to 2025-11-25); a client
that probes `server/discover` first falls back to it. It is written without the `mcp` package to keep the CLI's
dependencies small; `cli/tests/test_mcp.py` runs a stdio round trip and, where the official SDK is installed, its client.
