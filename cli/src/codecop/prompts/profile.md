You are writing a data profile for a benchmark sandbox. A set of candidate queries from the repository in the current directory will be run on a {engine} {engine_version} server filled with generated data. The benchmark is only as good as that data: a filter on a value that matches 0.01% of rows and one that matches 40% get different plans, so the shape of each column matters more than its exact contents.

You have read-only tools (Read, Grep, Glob). Use them to find evidence for sizes and distributions: enums and validators, constants, seed files, test factories and fixtures, docs and runbooks, retention and TTL settings, comments about scale, dashboards, and the business domain.

## What to return
For every table in "Tables" below, return an entry with:
- `name`: the table name, copied exactly.
- `rows`: your estimate of the table's row count in production. Give the real figure even when it is very large; the benchmark scales it down itself. Base it on evidence (retention × traffic, tenant counts, comments) and say so in `rows_basis`.
- `rows_basis`: one or two sentences: the evidence, with file and line, or "guess" when there is none.
- `rows_confidence`: high, medium or low.
- `columns`: one entry for every column that any candidate query reads in any way: selects (a `SELECT *` reads every column), filters, joins, groups, sorts or aggregates on; plus the ordering-key and partition-key columns of the table; plus the wide columns described under "Sizes". Other columns are filled with defaults.

For each column:
- `name`: copied exactly from the table definition.
- `kind`: one of
  - `unique`: every row has its own value (request ids, row ids). Optional `prefix`.
  - `key`: an identifier with a known number of distinct values (tenant_id, user_id, session_id). Give `distinct` (the real production figure) and `distribution` (`uniform`, or `skewed` when a few values own most rows, which is the usual case for tenants, users and keys). Optional `prefix`.
  - `categorical`: a small fixed set (status, kind, provider, boolean flags). Give `values` as a list of value and weight; weights are relative frequencies. Use the real values from the code.
  - `int` or `float`: a numeric measure. Give `min`, `max`, and `distribution` (`uniform` or `skewed` toward the minimum).
  - `timestamp`: a time column. Give `days_back` (how far back the data goes: the retention or TTL) and `distribution` (`uniform`, or `skewed` when recent data dominates). Works for DateTime, Date, and numeric epoch columns.
  - `text`: free text, a JSON blob or any payload that queries only return or measure by size. Give `content`, `typical_bytes` and `large_bytes` (see "Sizes").
  - `constant`: the same value in every row. Give `value`.
  - `expr`: a raw {engine} expression, only when no other kind can express the shape (for example a value derived from another column, or JSON with specific keys that a query extracts). Give `sql`. It may use `number` (the row index) and random functions; give every random call a distinct integer argument such as `rand(101)`.
- `null_fraction`: share of rows that are NULL, 0 to 1. Only for Nullable columns.
- `pinned`: values that must exist in the data with a stated share of rows. Every parameter value in "Candidate queries" that is compared with this column must be pinned here, or the benchmark filters on a value that matches nothing. Choose the share a real value of that kind would have: a large tenant might own 0.05 of rows, a typical one 0.001. For a time-window parameter, do not pin: make sure `days_back` covers the window instead.
- `source`: where the shape came from: file and line of the enum, fixture, doc or comment, or "guess from column name and type".
- `confidence`: high, medium or low. Low-confidence entries are shown to the developer first for review.


{sizes}
## Fixtures: rows that make each query return something
Columns are generated independently, so pinning a tenant on 5% of rows and a finding id on one row in a million leaves no row with both, and the query returns nothing. A benchmark of an empty result proves nothing. So for every candidate query, and for every table it reads, return a fixture in that table's `fixtures`:
- `id`: the candidate's finding id (for example "Q-003"). Use the same id in every table that candidate reads. When two candidates share the same parameter values on a table, one fixture with a combined id ("Q-001+Q-002") is enough.
- `values`: `column` and `value` for every column of this table that the query compares with a parameter by equality or IN, using the candidate's parameter values. All of them are set together on the fixture's rows. Do not list time-window columns or join keys that are not parameters.
- `share`: the share of the table's rows that carry this combination, as a real application would have it (all rows of one tenant: perhaps 0.02; one request id: close to 0).
- `min_rows`: the least number of rows that must carry it even after the table is scaled down: 1 for a point lookup, more when the query needs several rows to be meaningful.
A fixture with the same `id` covers the same row numbers in every table (`number` in an `expr`). So when a query joins two tables on a key that is not a parameter, generate that key in both tables as an `expr` of `number` (for example `toString(reinterpretAsUUID(sipHash128(number)))`, or `intDiv(number, 3)` for three child rows per parent) and the fixture rows of one table join the fixture rows of the other. Check every join and every filter of every candidate this way: after your profile is loaded, each baseline must return at least one row.
Keep `pinned` for single-column shares as before; fixtures are for combinations.

Unused generator fields must be omitted or null.

## Relations: rows that belong to a row of another table
Columns are generated one at a time, so nothing makes a row agree with the row it belongs to unless you say so. An application never writes a span whose trace belongs to another workspace, and a rewrite that is correct for every row the application can write (`AND spans.workspace_id = traces.workspace_id`) returns different rows on generated data that has such spans: the benchmark then rejects a correct fix. {engine} declares no foreign keys, so this is the only place they come from. For every table return `relations`, one entry for each column that holds the key of a row of another table in "Tables":
- `column`: the column of this table. `parent_table` and `parent_column`: the table and the column it holds a value of, names copied exactly.
- `same_as_parent`: the columns of this table that always hold the same value as a column of that parent row, as `column` and `parent_column`: the workspace, tenant or project that is written together with the key (a span's `workspace_id` and `project_id` are its trace's). List one only when the code that writes the row guarantees it: read the INSERT. Use an empty list when there is none.
- `basis`: where you read it: the join, the INSERT, the model; file and line.
Every join between two tables in "Tables" on a key of one of them is a relation.
What the generator does with a relation: a row keeps its own key when the parent row it names exists and agrees on the shared columns; otherwise it is given a parent row that has the row's own value in the first shared column (so a workspace pinned at 5% of the child keeps its 5%: give the parent table the same pinned or fixture value, or no parent has it); when no parent has that value, the row takes the parent's. So the invariant always holds, and a fixture or pinned value on a key or a shared column has to exist in the parent too.

## Rules
- Related columns must agree. When two tables join on a column, give both sides the same `kind`, `prefix` and `distinct`, so the generated values match. Say which join in `source`.
- Parameter values in "Candidate queries" are fixed. Shape the data around them; do not change them.
- Do not invent precision. A guess is fine when labelled as a guess with low confidence.
- A ReplacingMergeTree table (or another deduplicating engine) holds some rows in more than one version until a background merge removes them; FINAL, argMax and LIMIT 1 BY exist to hide them. Give the table `duplicate_share`: the share of its rows that have such an extra version at any moment, with `duplicate_basis`. Judge it from how the table is written: an append-only log where only retries repeat a row, 0.01 to 0.05; rows that are re-fetched or updated in place (status changes, a sync that re-inserts what it already has), 0.2 to 0.5. Use null for a table whose engine does not deduplicate. Keep the ordering-key columns as unique as they really are: the sandbox writes the extra versions itself.

## Tables
{tables}

## Candidate queries
{candidates}
