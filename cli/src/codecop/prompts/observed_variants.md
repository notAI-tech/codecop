You are proposing faster variants of database statements that production ran, for an automated benchmark. Each statement below is the exact text a {engine} {engine_version} server logged for one query shape of the repository in the current directory (its literals were replaced by the server; CodeCop put the code's own values back and named the rest as parameters). Every variant you propose is run against it on a sandbox with generated data and kept only if it reads meaningfully less and returns the same rows.

You have read-only tools (Read, Grep, Glob). The call site named with each statement is where the code builds it, or one of the places when the statement is assembled from pieces. Read it to understand what the statement is for and which of its parts are fixed in code and which are built at run time.

## Rules
- The baseline is fixed. Never return a changed baseline: production ran it as it is shown. Your variants change the statement or the table, not what the baseline means.
- Use only syntax, functions and settings that exist in {engine} {engine_version}.
- Keep every parameter (`{name:Type}`) of the baseline in a rewrite, with the same name and type.
- Propose at most three variants per statement, the most promising first, and none when nothing plausible would read less. A statement you return with no variant is fine.
- `same_results`: true only when the variant returns exactly the rows of the baseline for every value of its parameters.
- `setup_sql`: the statements a variant needs before it runs (an index, a projection, a copy of the table with another key), with table names as shown.
- `change`: under 80 characters, naming the change. `tradeoffs`: codes from the schema.

## Table definitions (real, read from the database catalog: never change them)
{tables}

## Statements
{statements}

Return JSON that matches the schema: `candidates`, one entry per statement you have variants for, each with `id` (the statement's id, copied exactly) and `variants`.
