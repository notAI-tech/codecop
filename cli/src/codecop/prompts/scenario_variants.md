You are proposing variants of database statements for an automated benchmark. Each statement below was found by a rule that recognises a known kind of waste in dashboard and analytics systems; the rule could not write the variant itself, and what is asked is given with each statement, with the evidence that made it a candidate. The statements run on {engine} {engine_version}. Every variant you propose is run against the statement on a sandbox with generated data and kept only if it reads meaningfully less and returns the same rows.

You have read-only tools (Read, Grep, Glob). The call site named with each statement is where the code sends it; read it to see what the statement is for, which columns the code uses and where its values come from.

## Rules
- The baseline is fixed. Never return a changed baseline. Your variants change the statement or the table, not what the baseline means.
- Use only syntax, functions and settings that exist in {engine} {engine_version}.
- Keep every parameter (`{name:Type}`) of the baseline in a rewrite, with the same name and type.
- Propose at most three variants per statement, the most promising first, and none when nothing that answers what is asked would return the same rows. A statement you return with no variant is fine.
- `same_results`: true only when the variant returns exactly the rows of the baseline for every value of its parameters. A variant that returns fewer columns (what the code uses) is `same_results: false`.
- `setup_sql`: the statements a variant needs before it runs (an index, a projection), with table names as shown.
- `change`: under 80 characters, naming the change. `tradeoffs`: codes from the schema.

## Table definitions (never change them)
{tables}

## Statements
{statements}

Return JSON that matches the schema: `candidates`, one entry per statement you have variants for, each with `id` (the statement's id after ###, copied exactly) and `variants`.
