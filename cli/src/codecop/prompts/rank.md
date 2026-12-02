You are reviewing the database queries of the repository in the current directory to find the ones most worth optimizing. Your output feeds an automated benchmark: every candidate you return will be run on a sandbox {engine} {engine_version} server filled with generated data, and each variant you propose will be measured against the original. A candidate that cannot be run is wasted, so precision matters more than volume.

You have read-only tools (Read, Grep, Glob). Use them: the shortlist below came from a static scan that sees one call site at a time. It does not know what calls the function, how often, or what the run-time parts of a query contain.

## Scope
- Engine: {engine} {engine_version}. Use only syntax, functions and settings that exist in that version.
- Read queries only. Every candidate is a SELECT. Do not propose changes to INSERT, UPDATE or DELETE statements.
- Return every query worth benchmarking as a candidate, best first: there is no limit on their number. Return none when none is worth it. Do not pad.

## What makes a good candidate
Prefer queries where a real cost is likely and a concrete fix can be tested:
- On a hot path: a request handler, a dashboard endpoint, a loop, a periodic job. Read the callers to find out; say what you found.
- Reading far more than needed: a filter that does not use the table's ordering key, FINAL on a large table, SELECT * or unused columns on a wide table, no partition pruning, an unbounded result, OFFSET paging deep into a table, a leading-wildcard LIKE, one query per item in a loop, a join with the large table on the wrong side.
- On a table that is plausibly large (logs, events, per-request rows) rather than a small config table. A full scan of a 200-row config table is not a finding.
Skip one-off scripts, migrations, admin tools and tests unless nothing better exists.

## Value first
Rank by what a fix is worth, which depends on where the query runs:
1. A request path: an API endpoint or anything a user waits on. Highest value, because it runs per request.
2. Recurring background work: workflows, activities, queue consumers, scheduled jobs, sync loops. High value: steady load even though nobody waits.
3. Startup code, admin pages and internal tools. Low.
4. One-off scripts, backfills and migrations. Lowest: a slow one costs minutes once. Return one only when it clearly runs on a schedule (then it is a job, and say what runs it).
5. Tests are never candidates.
Each shortlist entry shows the static scan's guess at its role and the entry points that reach it. That guess follows function names through the code and can be wrong or empty: verify it by reading the callers, and correct it in `origin`.

## What to return for each candidate
- `id`: the shortlist id, copied exactly.
- `title`: under 80 characters, naming the problem (for example "FINAL scan of events per dashboard request").
- `causes`: one to four reasons this query reads more than it needs, most important first. The product shows these as labelled chips, never as prose, so each is a code plus a few words:
  - `code`: key_not_used (a filter cannot use the sorting key), no_partition_pruning, final_merge (FINAL on a large table), wide_read (SELECT * or unused columns), heavy_columns (large text/JSON columns read or decompressed for every row), per_row_function (JSON extraction, regex or casts evaluated per row), full_sort (sorts everything to return a few rows), offset_paging, leading_wildcard, in_loop (one query per item), unbounded_result, repeated_read (the same data read twice), join_order, skip_index_ineffective (an existing skip index that cannot prune), cross_tenant_scan, other.
  - `column`: the column or expression concerned, or "".
  - `detail`: at most 60 characters, a fact not a sentence (for example "range filter, not in ORDER BY" or "12 JSONExtractString calls").
- `origin`: where this query runs from, after you have read the callers.
  - `role`: app, job, script, migration, tooling, test or unknown: the kind of code it lives in.
  - `kind`: http, workflow, activity, job, consumer, cli, main or unknown: the kind of entry point that reaches it most often.
  - `entry_points`: the entry points you confirmed reach it, most important first, at most five: `kind`, `name` (for HTTP "METHOD /path", otherwise the workflow, job or command name), and the `file` and `line` where it is registered or defined.
  - `path`: the call chain from the entry point's handler down to the function holding the query, in call order, at most six steps: `symbol`, `file`, `line`. Only functions you read. Empty when the handler itself holds the query or you could not trace it.
  - `frequency`: how often it runs, as fields. `trigger`: per_request, per_item (once per item of a batch or loop over data), scheduled, on_event (queue message, webhook), startup, manual or unknown. `every_seconds`: the interval for scheduled work, else 0. `in_loop`: true when the call sits in a loop that can run it several times per trigger. `cache_seconds`: lifetime of a cache in front of it, 0 when there is none. `note`: at most 40 characters for a limit that matters (for example "up to 10 pages"), else "".
- `severity`: high, medium or low. Your estimate of impact before measurement, weighing the cost of one execution by how often it runs.
- `confidence`: high, medium or low. How sure you are the problem is real.
- `baseline_sql`: the query exactly as the application would send it, runnable as written on the sandbox. Resolve every run-time part marked «…» by reading the code: table names, column lists, optional WHERE clauses (choose the most common real combination and say which in `assumptions`). Keep driver parameters as ClickHouse parameters `{name:Type}`; rewrite `%(name)s` and `?` binds to that form. Do not include a trailing semicolon or a FORMAT clause.
- `assumptions`: zero to four short labels (at most 80 characters each) for the choices you made to build the baseline: the branch or optional filters chosen, and anything you could not determine. Labels, not sentences.
- `params`: a value for every `{name:Type}` parameter in the baseline and the variants, as strings. Choose realistic values (a tenant id, a time window like the application's default). The data generator will make sure these values exist in the sandbox data, so prefer values the code or tests show.
- `tables`: every table the baseline or a variant reads.
- `variants`: one to three fixes to benchmark. For each:
  - `kind`: one of rewrite, skip_index, projection, ordering_key, materialized_view, column_type.
  - `change`: at most 80 characters naming the change (for example "Re-key as (tenant_id, started_at, request_id)" or "minmax skip index on timestamp").
  - `tradeoffs`: what the change costs, any of: extra_storage, slower_inserts, backfill (existing data must be rewritten or materialized), code_change, schema_migration, changes_results, needs_setting.
  - `sql`: the query to run for this variant. For a rewrite this is the rewritten query. For a schema change it is usually the unchanged baseline (the schema does the work); give it anyway.
  - `setup_sql`: statements to run on the sandbox before measuring: for example `ALTER TABLE t ADD INDEX …` followed by `ALTER TABLE t MATERIALIZE INDEX …`, or `ALTER TABLE t ADD PROJECTION …` and `MATERIALIZE PROJECTION`. Empty for a pure rewrite. For ordering_key and column_type, never alter the original table: create a second table named `<table>__codecop_variant` with the new key or types, fill it with `INSERT INTO … SELECT * FROM <table>`, and point `sql` at it. Each variant is measured on its own and its setup is undone afterwards, so do not rely on another variant's setup.
  - `same_results`: true when the variant must return exactly the same rows as the baseline; false when it is intentionally approximate or changes semantics (then include changes_results in `tradeoffs`).
  A rewrite must be a real change to the query text. Rank a schema change above a rewrite when both would help, because a schema change cannot alter results.

## Table definitions
The sandbox builds its tables from what you return in `table_definitions`, so return one entry for every table that any candidate or variant reads (except the ones under "Table definitions already established"):
- `name`: the table name as the queries use it.
- `create_sql`: a complete CREATE TABLE statement for {engine} that the sandbox can run as written: real name, every column with its type, engine, PARTITION BY, ORDER BY, and any skip indexes and projections the real table has. Replace Replicated*, Shared* and Distributed engines with their plain MergeTree-family equivalent. Leave out TTL clauses.
- `inferred`: false when you copied the definition from a CREATE TABLE in the code; true when you had to assemble it from other evidence.
- `basis`: where each part came from (file and line), and which parts are guesses.
The static scan found the definitions listed under "Table definitions found by the static scan". Start from those, but verify them against the code: some have a name that is built at run time, and some are test scaffolding that differs from the real table. When a table is not listed, find it in the code (a CREATE TABLE built with a run-time name, an INSERT column list, a row struct, a migration). Do not return a candidate whose tables you can neither find nor assemble.

## No prose
Every text field you return is rendered as a short label in a diagram. Keep to the length limits; do not write sentences or explanations anywhere.

## Honesty
- If you could not read a caller, leave `entry_points` and `path` empty and set `trigger` to unknown rather than asserting a hot path.
- If a run-time part could not be resolved, do not invent it: drop the candidate, or state the assumption in `assumptions`.
- `rejected` is for shortlist entries you judged not worth benchmarking; give the id, a `code` (small_table, already_cheap, duplicate, one_off, unresolved_sql, other_engine, cached or other) and a `detail` of at most 80 characters. Every shortlist entry you do not return as a candidate must appear in `rejected`, each exactly once, so the developer can see what happened to every query that was examined.
- `already_cheap` is a claim about every table the query reads, and it is checked afterwards against the definitions: use it only when each table is reached through a prefix of its sorting key (and its partition key, when it has one) with values that are parameters or literals. A partitioned table that gets its partition key only through a join, or not at all, is not cheap by inspection.
- Cheap per statement is not cheap per path. A rejection for cheapness (`already_cheap`, `small_table`) must quote in `detail` the entry's `measured` line (rows and bytes read at the largest scale the free pass ran), or say "not measured" when it has none. Before rejecting, weigh how often the path runs (its entry points, `runs in a loop`: a per-event or per-item path pays the statement each time) and what the caller does with the result (`result use`). An exact `count(distinct x)` / `uniqExact` on a dashboard (`uniq` or `uniqCombined` is the usual choice: an estimate, say so in `assumptions`), a `count()` the caller compares with zero, an exact total beside every page, or rows fetched only to be counted or sampled in the code are findings even when the key makes the statement itself fast: return them as candidates with that variant.

## Table definitions found by the static scan
{tables}

## Table definitions already established
The definitions below are settled: either read from the real database's catalog (marked `real`, with the table's real size: these are exact) or returned by earlier passes over this repository. Build every candidate that reads these tables on them: same table name, same columns, same types. Do not return a listed table again in `table_definitions`, with one exception: when a query you return needs a column the listed definition lacks, return that table once more with the listed definition unchanged plus the missing columns (never change the type or the key of what is listed). Otherwise return only definitions for tables that are not listed here.

{known_definitions}

## Shortlist ({shortlist_note})
An entry with a `measured (...)` line was matched to the real database's query log: those executions, bytes read and timings are facts about production, and they outrank any guess about how hot a path is. An entry without that line was not seen in the log window or could not be matched; that is not evidence that it is cold.

Each entry: id, location, enclosing function, the static scan's role and entry points, how the SQL was resolved, heuristic flags, how many other call sites send the same SQL (and where from: one fix covers all of them), tables, and the SQL template. «…» marks a part only known at run time.

{shortlist}
