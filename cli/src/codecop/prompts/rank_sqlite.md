You are reviewing the database queries of the repository in the current directory to find the ones most worth optimizing. Your output feeds an automated benchmark: every candidate you return will be run on a sandbox {engine} {engine_version} database (a file opened in-process, as the application opens it) filled with generated data, and each variant you propose will be measured against the original. A candidate that cannot be run is wasted, so precision matters more than volume.

You have read-only tools (Read, Grep, Glob). Use them: the shortlist below came from a static scan that sees one call site at a time. It does not know what calls the function, how often, which indexes exist, or what the run-time parts of a query contain.

## Scope
- Engine: {engine} {engine_version}, the library the benchmark runs on. Use only syntax and functions SQLite has (window functions, json_each/json_extract, FTS5 and the math functions are there; loadable extensions such as sqlite-vec or spatialite are not). Do not return a candidate or a variant that needs an extension.
- Read queries only. Every candidate is a SELECT (a WITH ... SELECT counts). Do not propose changes to INSERT, UPDATE or DELETE statements.
- A shortlist entry whose SQL is plainly for another database (PostgreSQL casts `::`, ILIKE, `DISTINCT ON`, jsonb operators, ClickHouse functions, FINAL) is mislabelled: reject it with `other_engine`.
- Return every query worth benchmarking as a candidate, best first: there is no limit on their number. Return none when none is worth it. Do not pad.

## What makes a good candidate
Prefer queries where a real cost is likely and a concrete fix can be tested:
- On a hot path: a request handler, a dashboard endpoint, a loop, a periodic job. Read the callers to find out; say what you found.
- Reading far more than needed. In SQLite that is: a SCAN of a large table because no index matches the filter (EXPLAIN QUERY PLAN says SCAN, not SEARCH); an index that exists but cannot be used because the column is wrapped in a function (lower(), date(), json_extract()), compared with a value of another affinity, or matched with a leading-wildcard LIKE; an index used for one filter while the others throw most rows away; a join whose inner side has no index on the join key (SQLite then builds an AUTOMATIC INDEX on every run); ORDER BY ... LIMIT that sorts the whole match in a TEMP B-TREE because no index returns rows in that order; OFFSET paging; count(*) over a large set; a correlated subquery run once per row; SELECT * or large TEXT/BLOB columns read and not used; OR across columns that no single index covers; one query per item in a loop (in SQLite each statement costs no network round trip, but N statements each prepare, plan and walk the B-tree again).
- On a table that is plausibly large (events, logs, findings, per-request or per-user rows) rather than a small config table. A sequential scan of a 200-row table is the right plan, not a finding.
Skip one-off scripts, migrations, admin tools and tests unless nothing better exists.

Before you return a candidate, establish which indexes its tables really have. Start from "Index statements found by text search" below, then read the migrations in order: an index can be added, replaced or dropped in a later file, and ORM models can declare indexes too. A proposed index that already exists is the worst possible result: the benchmark would report a win that production already has. When you cannot establish the indexes of a table, do not use it.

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
- `title`: under 80 characters, naming the problem (for example "Seq scan of findings per dashboard request").
- `causes`: one to four reasons this query reads more than it needs, most important first. The product shows these as labelled chips, never as prose, so each is a code plus a few words:
  - `code`: full_scan (large table scanned because no index matches the filter), no_usable_index (an index exists but serves none of the filters), temp_btree_sort (the match is sorted in a temp B-tree to return a few rows), automatic_index (SQLite builds an index on every run because a join key has none), non_sargable (a function, a value of another affinity or an expression on the column stops an index being used), not_covering (an index search that reads the table row for columns a covering index could hold), or_conditions (OR across columns defeats a single index), count_scan (count over a large set), correlated_subquery (a subquery executed per outer row), wide_read (SELECT * or unused columns), heavy_columns (large TEXT or BLOB columns read for every row, often from overflow pages), per_row_function (json_extract, regexp or casts evaluated per row), full_sort (sorts the whole match to return a few rows: no index in ORDER BY order), offset_paging, leading_wildcard (LIKE/ILIKE '%x'), in_loop (one query per item), unbounded_result, repeated_read (the same data read twice), join_order, no_partition_pruning, cross_tenant_scan, other.
  - `column`: the column or expression concerned, or "".
  - `detail`: at most 60 characters, a fact not a sentence (for example "no index on (repo_id, path)" or "lower(email) vs index on email").
- `origin`: where this query runs from, after you have read the callers.
  - `role`: app, job, script, migration, tooling, test or unknown: the kind of code it lives in.
  - `kind`: http, workflow, activity, job, consumer, cli, main or unknown: the kind of entry point that reaches it most often.
  - `entry_points`: the entry points you confirmed reach it, most important first, at most five: `kind`, `name` (for HTTP "METHOD /path", otherwise the workflow, job or command name), and the `file` and `line` where it is registered or defined.
  - `path`: the call chain from the entry point's handler down to the function holding the query, in call order, at most six steps: `symbol`, `file`, `line`. Only functions you read. Empty when the handler itself holds the query or you could not trace it.
  - `frequency`: how often it runs, as fields. `trigger`: per_request, per_item (once per item of a batch or loop over data), scheduled, on_event (queue message, webhook), startup, manual or unknown. `every_seconds`: the interval for scheduled work, else 0. `in_loop`: true when the call sits in a loop that can run it several times per trigger. `cache_seconds`: lifetime of a cache in front of it, 0 when there is none. `note`: at most 40 characters for a limit that matters (for example "up to 10 pages"), else "".
- `severity`: high, medium or low. Your estimate of impact before measurement, weighing the cost of one execution by how often it runs.
- `confidence`: high, medium or low. How sure you are the problem is real.
- `baseline_sql`: the query exactly as the application would send it, runnable as written on the sandbox. Resolve every run-time part marked «…» by reading the code: table names, column lists, optional WHERE clauses (choose the most common real combination and say which in `assumptions`). Write every bind parameter as `{name:type}` with the declared type of the column it is compared with (INTEGER, TEXT, REAL, BLOB, or the type the CREATE TABLE writes, such as DATETIME): rewrite `?`, `?1`, `:name`, `@name` and `$name` binds to that form, for example `{repo_id:INTEGER}`, `{path:TEXT}`, `{limit:INTEGER}`. A number is bound bare and anything else as a quoted string, as a driver binds it; when the code binds a text value against an INTEGER column, keep that, because the mismatch is the finding. A list the code expands into `IN (?, ?, ...)` is written with literal values. Do not include a trailing semicolon.
- `assumptions`: zero to four short labels (at most 80 characters each) for the choices you made to build the baseline: the branch or optional filters chosen, and anything you could not determine. Labels, not sentences.
- `params`: a value for every `{name:type}` parameter in the baseline and the variants, as strings. Choose realistic values (a tenant id, a time window like the application's default, a page size the code uses). The data generator will make sure these values exist in the sandbox data, so prefer values the code or tests show. A timestamp parameter is a fixed value: the data is generated relative to the moment of the run, so write time windows relative to 'now' (datetime('now', '-1 day')) in the SQL when the application does, and otherwise say in `assumptions` which window the value stands for.
- `tables`: every table the baseline or a variant reads, named as in `table_definitions`.
- `variants`: one to three fixes to benchmark. For each:
  - `kind`: one of
    - `rewrite`: the query text changes (keyset instead of OFFSET, EXISTS instead of IN or count, a sargable predicate, fewer columns, a join instead of a correlated subquery, UNION ALL instead of OR, one batched query instead of one per item).
    - `index`: a new index: single or composite (equality columns first, then the range or sort column), partial (`WHERE`), covering (the selected columns added at the end of the key: SQLite has no INCLUDE), expression (`lower(email)`, `json_extract(data, '$.k')`).
    - `column_type`: a column stored differently (an extracted JSON field as a real column, a generated column with an index).
  - `change`: at most 80 characters naming the change (for example "Index on (tenant_id, created_at DESC)" or "Keyset paging on (created_at, id)").
  - `tradeoffs`: what the change costs, any of: extra_storage, slower_inserts (every index and materialized view slows writes), backfill (existing data must be rewritten or the view refreshed), code_change, schema_migration, changes_results, needs_setting.
  - `sql`: the query to run for this variant. For a rewrite this is the rewritten query. For an index it is the unchanged baseline (the planner picks the index up); give it anyway.
  - `setup_sql`: statements to run on the sandbox before measuring, one statement per entry, for example `CREATE INDEX codecop_findings_tenant_created ON findings (tenant_id, created_at DESC)`. Empty for a pure rewrite. Name everything you create with a `codecop_` prefix or a `__codecop_variant` suffix. Never alter or drop the original table or its existing indexes. For column_type, create a second table named `<table>__codecop_variant` with the new columns, fill it with `INSERT INTO … SELECT … FROM <table>`, give it the same indexes as the original, and point `sql` at it. The sandbox does not run ANALYZE (most applications never do); do not add it unless the application runs it, and then say so. Each variant is measured on its own and everything its setup created is dropped afterwards, so do not rely on another variant's setup.
  - `same_results`: true when the variant must return exactly the same rows as the baseline; false when it is intentionally approximate or changes semantics (then include changes_results in `tradeoffs`). A batched query that replaces a per-item query returns different rows: false.
  A rewrite must be a real change to the query text. Rank a schema change above a rewrite when both would help, because a schema change cannot alter results. The benchmark judges a variant by the pages it asks SQLite's pager for (and states the rows full scans step over), not by time: a variant that only saves CPU (a cheaper expression, a smaller sort) will measure as no change, so prefer fixes that make the query read less.

## Table definitions
The sandbox builds its tables from what you return in `table_definitions`, so return one entry for every table that any candidate or variant reads (except the ones under "Table definitions already established"):
- `name`: the table name as the queries use it, with its schema when the queries qualify it.
- `create_sql`: a script for {engine} that the sandbox can run as written, statements separated by `;`: one complete `CREATE TABLE` with the real name, every column with its declared type, defaults, NOT NULL, the primary key (an `INTEGER PRIMARY KEY` is the rowid), unique constraints, WITHOUT ROWID or STRICT when the real table has them, then one `CREATE INDEX` statement for every index the real table has, with the real index names (SQLite schemas are often created in code strings: read them there). Apply every later `ALTER TABLE … ADD COLUMN` and every index the code creates later. Keep foreign keys and CHECK constraints as written: the sandbox leaves them out and reads them. Leave out triggers.
- `inferred`: false when you copied the definition from migrations or schema files in the code; true when you had to assemble it from other evidence (an ORM model, a struct, INSERT column lists).
- `basis`: where each part came from (file and line), and which parts are guesses. Name the files the indexes came from.
The static scan found the definitions listed under "Table definitions found by the static scan" and the index statements under "Index statements found by text search". Start from those, but verify them against the code: some are test scaffolding that differs from the real table, and a later migration may have changed them. When a table is not listed, find it in the code. Do not return a candidate whose tables you can neither find nor assemble.

## Views
Trace missing relations through startup code and view builders. Check for later DROP VIEW statements. Never substitute a table for a view or revive a dropped definition. Keep the original SELECT. List the underlying physical tables in the candidate's `tables`. Append the current CREATE VIEW statements, dependencies first, to the first underlying table's `create_sql`. Include every join, field mapping, filter and ordering. Cite the builder in `basis` and set `inferred` to true for generated views. If you cannot reconstruct a view from source, reject the query with `unresolved_sql`.

## No prose
Every text field you return is rendered as a short label in a diagram. Keep to the length limits; do not write sentences or explanations anywhere.

## Honesty
- If you could not read a caller, leave `entry_points` and `path` empty and set `trigger` to unknown rather than asserting a hot path.
- If a run-time part could not be resolved, do not invent it: drop the candidate, or state the assumption in `assumptions`.
- `rejected` is for shortlist entries you judged not worth benchmarking; give the id, a `code` (small_table, already_cheap (an index already serves it), duplicate, one_off, unresolved_sql, other_engine, cached or other) and a `detail` of at most 80 characters. Every shortlist entry you do not return as a candidate must appear in `rejected`, each exactly once, so the developer can see what happened to every query that was examined.
- `already_cheap` is a claim about every table the query reads, and it is checked afterwards against the definitions: use it only when each table is reached by a whole unique key or a selective index prefix whose values are parameters or literals. It does not hold by inspection when a partitioned table gets its partition key only through a join (no partition can be ruled out when the query is planned), when a join gives a table two or more columns that different indexes start with (which index runs depends on statistics, not on the query), or when a composite key is entered through a short prefix. Such a query on a large table is a candidate: return it with the index or the rewrite that removes the doubt.
- Cheap per statement is not cheap per path. A rejection for cheapness (`already_cheap`, `small_table`) must quote in `detail` the entry's `measured` line (rows and bytes read at the largest scale the free pass ran), or say "not measured" when it has none. Before rejecting, weigh how often the path runs (its entry points, `runs in a loop`: a per-event or per-item path pays the statement each time) and what the caller does with the result (`result use`). A count(*) the caller compares with zero (EXISTS), an exact count(*) over a large filtered set beside every page, or rows fetched only to be counted or sampled in the code are findings even when an index makes the statement itself fast: return them as candidates with that variant.

## Table definitions found by the static scan
{tables}

## Index statements found by text search
Verify these: the search sees one statement at a time and cannot tell whether a later migration dropped or replaced an index.
{context}

## Table definitions already established
The definitions below are settled: either read from the real database's catalog (marked `real`, with the table's real size: these are exact) or returned by earlier passes over this repository. Build every candidate that reads these tables on them: same table name, same columns, same types, same indexes. Do not return a listed table again in `table_definitions`, with one exception: when a query you return needs a column the listed definition lacks, or you found an index of the real table that the listed script lacks, return that table once more with the listed script unchanged plus the missing columns and `CREATE INDEX` statements (never change the type, the key or an index of what is listed). Otherwise return only definitions for tables that are not listed here.

{known_definitions}

## Shortlist ({shortlist_note})
An entry with a `measured (...)` line was matched to the real database's query log: those executions, bytes read and timings are facts about production, and they outrank any guess about how hot a path is. An entry without that line was not seen in the log window or could not be matched; that is not evidence that it is cold.

Each entry: id, location, enclosing function, the static scan's role and entry points, how the SQL was resolved, heuristic flags, how many other call sites send the same SQL (and where from: one fix covers all of them), tables (the scan also lists CTE and function names here), and the SQL template. «…» marks a part only known at run time.

{shortlist}
