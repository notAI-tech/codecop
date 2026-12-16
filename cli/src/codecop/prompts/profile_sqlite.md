You are writing a data profile for a benchmark sandbox. A set of candidate queries from the repository in the current directory will be run on a {engine} {engine_version} database filled with generated data. The benchmark is only as good as that data: how many pages a SCAN or a SEARCH reads depends on how many rows match each value and how wide the rows are, so a filter on a value that matches 0.01% of rows and one that matches 40% read very different amounts. The shape of each column matters more than its exact contents.

You have read-only tools (Read, Grep, Glob). Use them to find evidence for sizes and distributions: enums and validators, constants, seed files, test factories and fixtures, docs and runbooks, retention jobs, comments about scale, dashboards, and the business domain.

## What to return
For every table in "Tables" below, return an entry with:
- `name`: the table name, copied exactly.
- `rows`: your estimate of the table's row count in production. Give the real figure even when it is very large; the benchmark scales it down itself. Base it on evidence (retention × traffic, tenant counts, comments) and say so in `rows_basis`.
- `rows_basis`: one or two sentences: the evidence, with file and line, or "guess" when there is none.
- `rows_confidence`: high, medium or low.
- `columns`: one entry for every column that any candidate query filters, joins, groups, sorts or aggregates on, plus every column of the primary key, of a unique constraint, of any index, and of the partition key. Columns you do not list are left NULL (or take their DEFAULT), or get a neutral value (0, '', the current time) when they are NOT NULL. Also list every column a candidate selects (a `SELECT *` selects all), and the wide columns described under "Sizes", so that rows have their real width.

For each column:
- `name`: copied exactly from the table definition.
- `kind`: one of
  - `unique`: every row has its own value (ids, request ids). Optional `prefix`. Use this for a single-column primary key (an INTEGER PRIMARY KEY is the rowid) or unique column.
  - `key`: an identifier with a known number of distinct values (tenant_id, user_id, session_id). Give `distinct` (the real production figure) and `distribution` (`uniform`, or `skewed` when a few values own most rows, which is the usual case for tenants, users and keys). Optional `prefix`.
  - `categorical`: a small fixed set (status, kind, provider, booleans, enum types). Give `values` as a list of value and weight; weights are relative frequencies. Use the real values from the code; a boolean is 0 or 1.
  - `int` or `float`: a numeric measure. Give `min`, `max`, and `distribution` (`uniform` or `skewed` toward the minimum).
  - `timestamp`: a time column. Give `days_back` (how far back the data goes: the retention) and `distribution` (`uniform`, or `skewed` when recent data dominates). A column with INTEGER affinity gets epoch seconds; any other gets 'YYYY-MM-DD HH:MM:SS' text, as CURRENT_TIMESTAMP writes it. Check the write path, serializers and tests for the units. For epoch milliseconds or microseconds, use `int` with bounds spanning the candidate windows in the stored units, including rows outside each window. Cite the conversion in `source`. For other formats such as RFC 3339 with a zone, use `expr`.
  - `text`: free text, a JSON blob or any payload that queries only return or measure by size. Give `content`, `typical_bytes` and `large_bytes` (see "Sizes"). 
  - `constant`: the same value in every row. Give `value`. For a JSON column write the JSON text.
  - `expr`: a raw SQLite expression, only when no other kind can express the shape (a value derived from another column's generator, JSON with specific keys that a query extracts, a time in another format). Give `sql`. Use only `number` (zero-based integer row index) and `codecop_total_rows` (integer row count across all batches). For a fraction use `1.0 * number / codecop_total_rows`. Never use subqueries, table names or other columns. It is not cast (the column's affinity applies), and it must not be NULL for a NOT NULL column. For randomness use `codecop_hash(number, <seed of your own>)` (a non-negative integer) or `codecop_u(number, <seed>)` (a number in [0, 1)): do not use `random()`, so that the data is the same on every run. Examples: `json_object('severity', CASE codecop_hash(number, 7) % 2 WHEN 0 THEN 'low' ELSE 'high' END, 'score', number % 100)`, `'file-' || (number % 5000) || '.go'`, `number / 3` (three child rows per parent), `(unixepoch() - codecop_hash(number, 9) % 2592000) * 1000` (epoch milliseconds over 30 days).
- `null_fraction`: share of rows that are NULL, 0 to 1. Ignored for NOT NULL columns.
- `pinned`: values that must exist in the data with a stated share of rows. Every parameter value in "Candidate queries" that is compared with this column must be pinned here, or the benchmark filters on a value that matches nothing. Choose the share a real value of that kind would have: a large tenant might own 0.05 of rows, a typical one 0.001. For a time-window parameter, do not pin: make sure `days_back` covers the window instead. For a list in `IN (...)`, pin each element.
- `source`: where the shape came from: file and line of the enum, fixture, doc or comment, or "guess from column name and type".
- `confidence`: high, medium or low. Low-confidence entries are shown to the developer first for review.

{sizes}
## The rowid
An `INTEGER PRIMARY KEY` (AUTOINCREMENT or not) that you do not list is numbered by SQLite: 1, 2, 3 … in load order, which is not `number` (that starts at 0). So whenever such a column is a join key or appears in a query, list it, as `unique` or as an `expr` of `number`: then `number` in a child table's foreign key means the same row as in the parent.

## Uniqueness
The load uses `INSERT OR IGNORE`: a row that collides with a primary key or unique index is dropped, silently shrinking the table. So:
- A single-column primary key or unique column must be `unique` (or an `expr` that is unique per `number`).
- For a composite unique key, make at least one of its columns `unique`, or derive the columns from `number` so that no two rows agree on all of them (for example `number % 500` and `number / 500`).
- Never pin a value on, or put a fixture value into, a column that is unique on its own with a share that covers more than one row; give it `min_rows` 1 and a share close to 0.

## Fixtures: rows that make each query return something
Columns are generated independently, so pinning a tenant on 5% of rows and a finding id on one row in a million leaves no row with both, and the query returns nothing. A benchmark of an empty result proves nothing. So for every candidate query, and for every table it reads, return a fixture in that table's `fixtures`:
- `id`: the candidate's finding id (for example "Q-003"). Use the same id in every table that candidate reads. When two candidates share the same parameter values on a table, one fixture with a combined id ("Q-001+Q-002") is enough.
- `values`: `column` and `value` for every column of this table that the query compares with a parameter or a literal by equality, IN or `= ANY`, using the candidate's parameter values (for an array parameter, one of its elements). All of them are set together on the fixture's rows. Do not list time-window columns or join keys that are not parameters. Values are text: a JSON value is its JSON text, a boolean is 1 or 0, and the value `NULL` makes the column NULL on those rows (for `deleted_at IS NULL`).
- `share`: the share of the table's rows that carry this whole combination, as a real application would have it (all rows of one tenant, or of one tenant and subscriber pair: perhaps 0.02; one request id: close to 0). The fixture is what gives a multi-column scope its size: two columns pinned at 0.02 each overlap on only 0.0004 of the rows, so a query scoped by tenant and subscriber needs a fixture with those two values and the share the scope really has, in every table the query reads. A share close to 0 is right only when the combination identifies a single row.
- `min_rows`: the least number of rows that must carry it even after the table is scaled down: 1 for a point lookup, more when the query needs several rows to be meaningful (a page of 50 needs at least 50; an OFFSET 1000 query needs more than 1000).
A fixture with the same `id` covers the same row numbers in every table (`number` in an `expr`): its first `min_rows` rows are guaranteed in every table, the rest of its share is spread over the table. Tables differ in size, so the guaranteed rows are the ones that join for certain. `min_rows` is per table: the first `min_rows` row numbers of the fixture carry its values in that table. Give a table as many as the query needs there (a page of 20 needs 20 in the table being listed), and only 1 where the query expects a single match per key (a lookup guarded by `HAVING count(DISTINCT …) = 1`, a unique column). So when a query joins two tables on a key that is not a parameter, generate that key in both tables as an `expr` of `number` (for example `'k' || number`, or `number / 3` for three child rows per parent) and the fixture rows of one table join the fixture rows of the other. Check every join and every filter of every candidate this way, including literal conditions such as `status = 'open'` or `deleted_at IS NULL` (keep `null_fraction` and categorical weights compatible with them on the fixture rows: put the literal in the fixture's `values`). After your profile is loaded, each baseline must return at least one row.
Keep `pinned` for single-column shares as before; fixtures are for combinations.

Unused generator fields must be omitted or null.

## Relations: rows that belong to a row of another table
Columns are generated one at a time, so nothing makes a row agree with the row it belongs to unless you say so. An application never writes a feed whose category belongs to another user, and a rewrite that is correct for every row the application can write (`AND feeds.user_id = categories.user_id`) returns different rows on generated data that has such feeds: the benchmark then rejects a correct fix. So for every table return `relations`, one entry for each column that holds the key of a row of another table in "Tables":
- `column`: the column of this table. `parent_table` and `parent_column`: the table and the column it holds a value of, names copied exactly.
- `same_as_parent`: the columns of this table that always hold the same value as a column of that parent row, as `column` and `parent_column`: the denormalised owner or tenant that is written together with the key (a feed's `user_id` is its category's `user_id`; a task's `tenant_id` is its run's). List one only when the code that writes the row guarantees it: read the INSERT or the ORM model. The author of a comment is not the author of its post. Use an empty list when there is none.
- `basis`: where you read it: the foreign key, the join, the INSERT; file and line.
- `absent_value` is optional for a relationship that has no declared foreign key. Set it only when the code explicitly uses a non-NULL value to mean no parent, such as `"0"`. Cite the code in `basis` and generate that value at a realistic rate. SQL NULL is already preserved. Omit relationships with other exceptions and explain the limitation in the column source.

The sandbox reads declared foreign keys automatically. Add shared columns when a write guarantees them. For undeclared links, check the write path before inferring a relationship from a join. The sandbox keeps matching child keys, then tries parents with matching shared columns, then selects from the available parents. Include any required fixture and pinned keys in the parent too. CodeCop checks the generated rows after loading.

## Rules
- Related columns must agree. When two tables join on a column, give both sides the same `kind`, `prefix` and `distinct`, so the generated values match. Say which join in `source`.
- Parameter values in "Candidate queries" are fixed. Shape the data around them; do not change them.
- Do not invent precision. A guess is fine when labelled as a guess with low confidence.
- A soft-delete or status column that most queries filter on (`deleted_at IS NULL`, `status = 'active'`) decides whether a partial index pays off: give it the real share.

## Tables
{tables}

## Candidate queries
{candidates}
