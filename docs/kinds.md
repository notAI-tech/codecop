# Kinds of finding: the contract

CodeCop finds more than slow SQL. A **finding** has a **kind**: `query` (a database statement, everything CodeCop did before),
`regex`, `transaction`, and room for more. Every kind goes through the same flow: discover call sites, rules, the agent
under one run budget, a sandbox verifier, the four outcome states, the bundle, the console, `codecop mcp`. This page is
what a kind must provide and where it plugs in. You should not need to read the plumbing to add a kind.

Code: `cli/src/codecop/kinds/` (contract and registry `__init__.py`, runner `pipeline.py`, the test kind `testkind.py`).
Bundle: `schemas/run_bundle.schema.json` (`$defs.proof`, `$defs.proof_measure`, `findings[].kind|harm|proof|fix`,
`findings.kinds`, `inventory.kinds`).

## 1. The finding

A finding of your kind is a dict in `findings.json` `findings[]`. Build it with `kinds.finding(...)`; the pipeline gives
it its id (`R-001`: your prefix) and, when you leave `origin` out, its origin from your call site's trace.

| Field | Type | Meaning |
|---|---|---|
| `kind` | str | Your kind's name, `^[a-z][a-z0-9_]{1,23}$`. Absent means `query`. |
| `id` | str | The call site's stable id (`kinds.site_id(kind, file, symbol, text)`): the same site keeps it across runs. It is the finding's key in the console (fingerprint). Unique per run. |
| `finding` | str | Given by the pipeline: `<prefix>-NNN`. |
| `title` | str ≤ 200 | One line, no prose paragraphs. |
| `severity` | `high` `medium` `low` | |
| `confidence` | `high` `medium` `low` | |
| `status` | str | `verified` when fixed, else `unverified` (set by `kinds.finding`). |
| `summary` | str ≤ 300 | Optional one line. |
| `harm` | `speed` `correctness` `both` | Absent: `speed`. **correctness** = a wrong result under concurrency (lost update, duplicate, deadlock, busy error). It is its own cause: never mix it into a speed-up, never require it to be "fixed". Shown with its own chip. |
| `site` | `{file, line, symbol}` | Where the code is. |
| `tables` | list | `[]` unless the kind touches tables (a transaction may name them). |
| `outcome` | `{state, reason, from, evidence, next_step?}` | Build with `kinds.outcome(...)` (§3). |
| `proof` | object | How it was verified (§2). Required for `fixed`; send what you measured for every other state too. |
| `fix` | `{change, before, after}` | Optional. `change` a code (`possessive_quantifier`), `before`/`after` short texts (≤ 4000), drawn as a diff. |
| `origin` | object | Optional; filled from the site's trace (`role`, `kind` of the nearest entry point, `entry_points[{kind,name,file,line,hops}]`, `verified`, `loop`). |
| anything else | | Your own fields for your custom panels (`extra=` in `kinds.finding`). Keep them numbers, codes and short labels; never customer strings or rows. |

## 2. The proof unit

`kinds.proof(source=..., measures=[...], same=..., runtime=..., scale=..., schedule=..., series=..., inputs=...)`:

| Field | Meaning |
|---|---|
| `schema_version` | `1` |
| `source` | `sandbox` (sandbox-verified) · `production` (measured in production) · `claimed` (rules or the agent; nothing measured) |
| `measures[]` | `kinds.measure(name, unit, before, after, better="lower"|"higher", of=None, spread_before=(lo, hi), spread_after=(lo, hi), runs=N, verdict=True)`. `ratio` = after / before (None when before is 0). `of`: the whole a count is out of (1,067 of 1,600). `verdict=False`: shown, not judged (tail latency, lock-wait share). Put the measure the verdict rests on **first**: lists show it. |
| `sameness` | `kinds.sameness(check, held, compared=, differed=, basis=, mode=, rtol=, atol=, max_diff=)` (`mode` exact or tolerance; a tolerance is never worded exact). `check`: `same_rows` (query), `same_matches` (regex, on a corpus), `same_final_state` (transaction, an invariant), `same_output`; `held` True/False/None (not compared); `basis` ≤ 120 chars ("40,000 generated strings, 161 matching"). |
| `runtime` | `{engine, version, settings{name: value}}`: the engine or language runtime and version; `settings` that move the numbers (`fsync: off`, `deadlock_timeout: 200ms`) are printed beside them. |
| `scale` | `{name, unit, points[], at}`: what it was measured at ("input size", "KB", [1..128], 128). |
| `schedule` | `{name: number or short text}`: a concurrent schedule (`sessions`, `operations`, `hot_rows`, `think_ms`, `on_error`, `invariant`). |
| `series[]` | Curves: `[{name, x_unit, y_unit, points[[x, y]]}]` (≤ 8 series, ≤ 64 points): time against input size. The generic page draws a dense table; a custom panel may draw the curve. |
| `inputs` | `{family, typical, observed}` short labels: where the inputs came from. |
| `level` | How it was proven: `replay` (CodeCop's own harness calls the library on generated inputs; no line of the repository runs), `snippet`, `function` (later levels). Printed "Proven by: ...". |
| `sized_by` | `{key, typical, max, judged_at, source, ref, question, about}`: the size the proof was judged at and where it came from: `note` (a learning, `ref` its id), `code` (a line, `ref` `file:line`), `default` (a stated default: the finding is "sized by assumption", never high severity, with the open `question`). See section 9c. |

Rules that hold for every kind: nothing is `fixed` unless measured; a fix whose sameness check failed is a trade-off
(`blocked`, `fix_results_differ`), never fixed; a gain inside the spread of the repeated runs is not a gain; no
customer string or row is stored (corpus and schedules are generated).

Query findings get `kind: query`, `harm: speed` and a `proof` built from their own fields (`kinds.query_proof`: best
variant at the largest scale, `read_rows`, `read_bytes`, `duration_ms` not judged, `same_rows`). Their old fields are
untouched; old bundles have no proof and still render.

## 3. States and reasons

The four states are shared: `fixed`, `blocked` (always shown "Needs another fix"; never write the word "blocked"),
`not_judged` ("Could not be judged"), `nothing_to_gain`. A reason is either

- a **generic** code (no prefix), usable by every kind, in `kinds.GENERIC_REASONS`: `verified` (fixed),
  `no_gain_measured`, `fix_results_differ`, `no_variant_proposed` (blocked), `not_asked`, `agent_no_answer`,
  `agent_failed`, `budget_reached`, `sandbox_could_not_run`, `internal_error` (CodeCop failed on the item;
  `evidence.error_id` in errors.log), `needs_production_fact`, `exec_level` (needs a higher proof
  level than the one in effect), `exec_refused` (a fork, or the run tried the network or a write outside its scratch),
  `exec_could_not_run` (the detail in `evidence.code`: `cannot_lift`, `dependency_missing`, `import_failed`,
  `inputs_not_generatable`, `not_deterministic`, `timeout`, `out_of_memory`, `needs_network`, `input_too_large`,
  `runtime_not_available`, `other`) (not_judged),
  `already_cheap_measured` (nothing_to_gain); or
- your **own** code, prefixed `<kind>.`: `regex.input_bounded` (nothing_to_gain, "Bounded: worst case …"),
  `transaction.schedule_not_reproduced`, ...

`kinds.outcome(kind, state, reason, source=..., evidence={...}, next_step="")` raises `ContractError` for an unknown
state, an unprefixed own code, or a code used under another state. `evidence` is numbers and codes (the worst case of a
bounded regex: `{"worst_case_ms": 26.7, "input_bound": 2000}`).

**Words**: your `Kind.reasons = {"regex.input_bounded": ("nothing_to_gain", "bounded: worst case shown")}` and
`Kind.measures = {"match_ms": ("time per call", "ms")}` (report.html, hand-off, MCP). The console keeps its own words
for the shared codes; a code it does not know yet is shown as its own text (`input bounded`), so nothing breaks.

## 4. The CLI registry

```python
# cli/src/codecop/kinds/regex.py
from . import Kind, register, finding, outcome, proof, measure, sameness

@register
class Regex(Kind):
    name, label, one, prefix = "regex", "Regexes", "regex", "R"
    reasons = {"regex.input_bounded": ("nothing_to_gain", "bounded: worst case shown")}
    measures = {"match_ms": ("time per call", "ms")}
    items_per_call = 20                    # agent questions per call
    cost_per_item_usd = (0.03, 0.06)      # first-run prior; the ledger learns it

    def discover(self, ctx): ...           # -> [{file, line, language, symbol, text?, ...your fields}]
    def rules(self, ctx, sites): ...       # -> [{id (the site's id), ask: bool, ...}]
    def questions(self, ctx, cands): ...   # -> [ctx.item(c["id"], label=..., file=..., line=..., path=bool, score=..., why=...)]
    def ask(self, ctx, cands, runner): ... # one or more runner.run(prompt, schema, ctx.root) calls; ctx.remember(key, answer)
    def verify(self, ctx, cands): ...      # -> [finding(...)]  (the sandbox verifier)
    def report_html(self, ctx, found): ... # optional: an extra report.html section (else a generic table)
    def handoff(self, f): ...              # optional: hand-off text (else kinds.handoff_text)
```

Then add `from . import regex  # noqa: F401` to `_load_builtin()` in `kinds/__init__.py`. Registration checks the name,
the prefix (one or two capitals, not Q/O/SB/SC/G/J, not another kind's) and the reasons, and adds your question kind
`kind_<name>` to the run budget (`budget.KINDS`, `STEP_OF`, `KIND_LABEL`, `NEXT_STEP` = `ask_agent_about_<name>`,
`ITEMS_PER_CALL`, `STEP_COST`).

What each hook gets (`ctx`, a `kinds.Context`): `root` (the repository), `out_dir`, `kind`, `settings` (your
`[kinds.<name>]` table of codecop.toml), `inventory`, `sites()` (your inventory section's sites), `run` (the scan's
`budget.Run`, None without an agent), `verdicts` (the per-item answer store, `verdicts.Store`), `no_agent`, `fresh`,
`by_lang` (discover only: `{language: [relative paths]}` of the files discovery read), `say(text)`.

- **discover** runs inside `codecop discover` / the scan's discover stage. Return raw sites; do not read files outside
  `ctx.by_lang`. Discovery traces your sites with the query sites' call graph and copies back `role`, `role_basis`,
  `origins[]` (entry points, hops), `origin_count`, `loop_context[]`, `loop_count`, `loop_summary`, `is_test`. They are
  written to `inventory.kinds.<name>` = `{schema_version, sites, summary{sites, tests, by_language, by_role,
  on_request_path, in_loop}}`, never to `call_sites` (no query count changes). Give `id` yourself
  (`kinds.site_id(...)`) or let the pipeline make one from file, symbol and `text`.
- **rules** is cheap and free: no agent, no sandbox. A candidate keeps its site's `file`, `line`, `symbol`, `role`,
  `origins`, `loop_summary` (copied when absent). Mark what rules cannot judge (`ask: True`).
- **questions** returns budget items for what the agent should judge; skip items already answered
  (`ctx.answer(key) is not None`). They join the scan's one queue and plan, in value order, under the one budget; over
  budget, only the chosen ones are passed to `ask`, the rest stay "not asked yet" with their estimate.
- **ask** gets only the chosen candidates and a runner that already goes through the run budget and ledger (each call
  is recorded under step `kind_<name>`; a call is refused when the budget is reached: catch nothing, the pipeline does).
  Store each answer per item: `key = ctx.answer_key(text, runtime=..., version=..., prompt_version=...)`,
  `ctx.remember(key, {...})`, read with `ctx.answer(key)` (honours `--fresh`). A re-run never pays for an item again.
- **verify** returns findings; `pipeline.check` requires `kind`, `id` and a valid `outcome.state`. A candidate the agent
  was not asked about ends `not_judged` / `not_asked`.

The scan (`codecop scan`) runs every kind whose `default_on` is true (`hidden` kinds never by default), after the query
pipeline's proof and before the report; `--only regex` runs only that (`--only query,regex`, `--skip transaction`;
`query` is the database pipeline). `[kinds.<name>] enabled = false` in codecop.toml turns a kind off. Each kind writes
`<out>/kinds/<name>.json` (`{kind, sites, candidates, asked, findings, summary}`); `codecop report` appends the findings
to `findings.json` and writes `findings.kinds`. A failing kind is reported and the scan continues.

`codecop mcp` serves every kind: the `findings` tool lists findings of any kind (`kind`, `state`), and `statement` answers
a finding id or a `file:line` of any kind with its state, harm, proof and hand-off (your `handoff` hook when you have one).

## 5. The console

A bundle with findings of any kind is shown by the console with nothing to register: the findings list gets a
switch per kind, and a finding's page renders its proof (measures with the runs' spread, sameness, scale or schedule,
runtime and settings), the fix, where it runs and the hand-off. The console is a hosted service
(https://app.codecop.dev) and is not part of this repository.

## 6. How to test

- CLI: `cli/tests/test_kinds.py` shows the pattern with the test kind (`testkind`: markers `codecop-test-kind: name
  before=40 after=10 [ask] [differs] [race]` in a source file): discover records the sites with entry points and loops,
  `codecop scan --only testkind --budget 5` asks once through the run budget with a fake runner
  (`monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: fake)`), a second scan asks nothing, `--no-agent` leaves the
  item `not_asked`, the bundle carries `inventory.kinds` and the findings, `codecop mcp` answers. Copy it for your kind.
  Run: `PYTHONPATH=cli/src cli/.venv/bin/python -m pytest -q -m "not sandbox" cli/tests/test_kinds.py`.
- Contract errors are `kinds.ContractError`; test the ones your kind can hit.

## 7. The regex kind (`cli/src/codecop/kinds/regex/`)

A regex is a finding only when it is verified slow **on its own engine** (CPython `re`, Node/V8, `java.util.regex`, Go
`regexp`, Rust `regex` / `fancy-regex`), runs on a server, request or job path (tests, scripts, tooling and browser-only
code are set aside, counted in `<out>/kinds/regex-set-aside.json`), and its input is not shown to be bounded (a cut
before the call ends it `nothing_to_gain` / `regex.input_bounded` with the worst case at the bound). Swapping to a linear
engine is never offered. Client code is set aside by file and framework (`kinds/clientcode.py`, shared with the calls kind):
built or bundled output (dist/, build/, out/, .next/, minified files, a bundler's runtime header), plain JS under public/,
static/, assets/ or www/ (served to browsers), paths the ignore files list (.gitignore at any level, the root
.prettierignore and .eslintignore), packages that depend on react-native or expo, and front-end trees (client/, frontend/,
ui/, ...) whatever entry point the trace guessed into them.

**Input source** (`inputs.py`): a verified backtracking fix counts as Fixed only on text of meaningful size. The text's
source is read from the call (the expression the pattern runs on, the function's name, the site's entry points): a setting
or constant, an error's text, a short field (a domain, a name, a URL ...), request or file text (on a request, job or
consumer path, or read from a request or a file), or unknown. The size judged at: an `expect` learning (`text_chars`,
about the entry point, the function, the file or the repository), else the class's size (`[kinds.regex] input_chars`:
setting 256, short field 256, error text 2,048), else the `expect` default with an open question. The saving there is
read off the measured curves; under `[blockers] negligible_saved_ms` it is a **Low value fix** (`nothing_to_gain` /
`negligible_gain`, with `evidence.matters_from` in characters); error text, which runs only when something failed, uses
`[kinds.regex] error_path_ms` (default 50) instead. Text of unknown origin is sized by assumption: `not_judged` /
`needs_production_fact` with the open question, never a headline win.

Files: `extract.py` (sites per language), `syntax.py` (parser, static check, rewrites, corpus),
`harness.py` + `engines/` (one small program per engine, run in a child with a hard timeout; Go, Java and Rust are built
once into `~/.cache/codecop/regex-engines`, Rust offline), `measure.py` (curves, fit, same matches, compile cost).

| Check | Engines | Measured | Rule-made fix |
|---|---|---|---|
| `backtracking` | Python, Node, Java, fancy-regex | growth of attack families (prefix + pump × n + suffix) up to `max_input_bytes`; `time_at_size` at the stated size, `growth_slope` | possessive repeat, lookbehind guard, disjoint branch (Python ≥ 3.11 for possessive) |
| `bounded_count` | Rust | `.find_iter(s).count()` compared with a constant: count every match against the first N | `.take(N).count()` |
| `unicode_boundary` | Rust | all `\b` patterns of a file on 256 KB of ASCII with one `é` (`table_ms`), pure ASCII shown not judged | `(?-u:\b)` per pattern; patterns that match differently stay out |
| `compile_per_call` | Go, Java, Node, Rust | `time_per_call` compiled each call against compiled once (a `Regex::new` in a `get_or_init`/`Lazy::new` closure is compiled once) | compile once (`LazyLock` in Rust) |
| `backtracking` + `restart_skip` | Python, Node | a search that restarts at every opener and re-reads the same run, where no pattern can fix it: the curve of the helper on three or more input families (openers only; one closer at the end; a stopper then a closer; the static families), plus ordinary text (`ordinary_ms`, shown) | **a helper function**: the pattern unchanged, a scan that skips the starts that must fail (`finditer_skip`, with `sub_skip`/`findall_skip`/`search_skip` for the call) |
| `backtracking` (`lookahead_scan`) | Python, Node, Java | a lookahead that reads to the end at every start (`(?=.*?X)` in a searched pattern) with text where X is absent | none by rule: the agent |
| `table` | Python, Go | a table of patterns run one after another on the same text (`for p in T: p.search(text)`): `table_text_ms` on ordinary text at `table_sizes` | a required-literal prefilter (`required_literal_prefilter`), or, CPython only, the text folded once instead of `re.I` (`fold_once`) |
| `word_loop` | Python | one pattern per word built in a loop (`for w in W: s = re.sub(rf"\b{w}\b", r, s)`): `words_ms` on ordinary text | one alternation, longest first, with a lookup (`one_alternation`) |
| `bounded_count` (Python, Node) | Python, Node | `len(p.findall(s)) > N`, `if p.findall(s)`, `(s.match(/x/g) \|\| []).length > N` | stop at the first N (`islice(finditer)`, `search`, `countUpTo`) |
| `fold_keywords` | CPython | a `re.I` alternation of plain keywords on ordinary text with none of them in it | the pattern without the flag on the text folded once |

**Fix kinds.** A fix is a pattern, a change to the call (the pattern stays), or a helper function (`regex.fix_kind`:
`pattern`, `call shape`, `helper function`). A helper is run in CodeCop's own harness from the exact text the hand-off shows
(`code` + `entry` in the request; Python: only `re`/`regex` importable, plain builtins; Node: CodeCop's helper only) and
compared with the original as match objects (span and the original's groups). Nothing is fixed unless every result is the
same and the gain is beyond the spread; a helper that is slower on ordinary text by more than `typical_cost_ms` is a
trade-off (`regex.costs_on_ordinary_text`, Needs another fix).

**Restart skip, why it is exact** (`syntax.restart_plan`): the pattern is a bounded opener (at least one character, no
lookbehind) + an unbounded run of one character class + the rest, no back-reference. If a start fails, every later start
whose run begins inside that start's run, before the run's stopper, fails too (its run stops only where the earlier one
could, and the rest depends on the position only). A later run counts too when the way to it is forced (fixed-width
opener, and every run before it followed by something that must start with a character the run cannot take). Not for
Rust or Go (linear engines) nor Java.

**Required literals** (`syntax.required_literals`): five rules on CodeCop's own tree (a literal run; a sequence takes its
best part; an alternation is the union, none if a branch has none; a repeat with minimum ≥ 1 passes through; classes,
dot, lookarounds and back-references give nothing). Case-insensitive literals are looked for in the text folded with
U+0130, U+0131, U+017F and U+212A mapped first (the characters a case flag matches an ASCII letter with that `lower()`
leaves alone). Never for Rust (the crate already does it) nor V8 (slower): measured.

**The same-result check** adds, to the generated corpus, its strings with one representative of every alphabet class
(`syntax.alphabet_classes`: characters every leaf of both patterns treats alike, such as a non-ASCII digit) put at each
position (`class_strings`, 20,000). Automata equivalence and all short strings were measured worse and are not used.

What rules cannot fix (verified slow, no same-matching rewrite or helper, no bound seen) is one agent question per site
(`items_per_call` 4, prompt `regex-2`): up to three candidates, each a `pattern` for the same engine, a `code` function
`def fixed(text)` (Python engines; it may call the original pattern as `PAT`), or nothing, and whether the input is
bounded, with `path:line`. The prompt says what the call uses, why it is slow and which rule fixes were tried and where they
differed. Every candidate is measured like any other; answers to the earlier prompt (`regex-1`) still count. A bound
counts only when the cited line exists and cuts or checks a length (its outcome says `from: claimed`). `[kinds.regex]`
settings: `max_input_bytes` (128 KB), `budget_ms` (1000, one run over it stops a curve), `timeout_s` (10, hard kill),
`runs` (5), `slow_ms` (100), `bounded_ok_ms`, `corpus_size` (2000), `class_strings` (20000), `families`, `typical_bytes`
(256 KB), `compile_calls`, `compile_min_ms`, `restart_skip` (true), `typical_cost_ms` (1.0), `table_sizes` ([4096,
65536, 262144]: the verdict is at the largest, where a saving is far above `min_gain_ms` and does not flip with load), `plant_every` (4096: one string a pattern matches planted in ordinary text), `min_gain_ms` (1.0), `literal_min`
(3), `workers`, `python` (the interpreter that is the engine), `config_tables` (patterns in JSON/YAML files the code
names). Measurements are kept in `<out>/kinds/regex-measure.json`: a re-run measures nothing it measured before.
## 8. The transaction kind (locks and contention)

`cli/src/codecop/kinds/transaction/`. A finding is a place where concurrent sessions make code slow or **wrong**; `harm`
is `correctness` for lost updates, duplicates and failed writes, `speed` for waits, `both` for deadlocks. Nothing of
the repository runs: only its SQL statements, on generated rows, in the sandbox.

- **Discover** (`shapes.py`, text only): transaction blocks per language (Go `BeginTx`..`Commit` and closures, Rust
  `begin()`..`commit()` and `transaction(|c| ..)`, Python `with transaction.atomic()` / `session.begin()` /
  `@transaction.atomic` / `execute("BEGIN ..")`, TS/JS `$transaction` and `.transaction(async tx => ..)`, Java/Kotlin
  `@Transactional` and `TransactionTemplate`), their SQLite begin mode and isolation, what runs inside (HTTP, RPC, LLM,
  sleep, publish, subprocess, storage; one call away in the same file too), the calls that hand the transaction on;
  SQLite opens with their WAL, busy timeout and `_txlock`; ORM read-modify-write (`obj.n += 1; obj.save()`).
- **Rules** (`rules.py`) link a block to the query call sites inside it and classify: `queue_claim`, `poll_then_mark`,
  `read_modify_write`, `call_in_transaction`, `lock_order`, `fk_without_index` (pulled catalog first, else the
  repository's DDL; only when the parent is deleted), `sqlite_deferred_begin`, `sqlite_no_wal_timeout`. Counts of what
  was already safe go to `<out>/kinds/transaction_rules.json`. Two transactions locking tables in opposite orders across
  files are asked (`ask`): can they run at once?
- `row_lock_order` (`rows_order.py`): one write that locks many rows of a table in the caller's list order, an
  `UPDATE / DELETE ... WHERE key IN (<list>)` / `= ANY(<array>)`, or an upsert of many rows in one transaction (a multi-row
  VALUES, `unnest`, one upsert per item of a loop). Sessions draw `list_size` keys (10 by default: many, never one) from
  `lock_rows_many` (100) hot rows, in random order before the fix and sorted with it; deadlocks counted, every transaction must
  commit once (retried). PostgreSQL locks an IN list in its plan's order (an index scan sorts the keys), so the list form
  usually shows nothing: that is the measured answer (`transaction.not_reproduced`), not an assumption.
- **Verify** (`plan.py`, `bind.py`, `scenarios.py`, `schedule.py`, `measure.py`): the statements are bound to generated
  rows (`statements: extracted`; placeholders mapped to the columns they are compared with, every candidate row made to
  satisfy the filters) or modelled on the same tables (`statements: modelled`, with why). N sessions run them before and
  with the fix (PostgreSQL in a labelled container, fsync off and printed; SQLite in-process), runs interleaved, the
  worker curve at 1, 2 and N for scenarios that need two workers. Verdicts rest on counts and throughput ratios beyond the
  spread (`min_gain`); tail latencies and lock-wait shares are `verdict: False`. A call inside a transaction rests on
  `lock_hold_ms` (the lock held per transaction, beyond the spread) with `lock_wait_ms` before the fix above 2 ms (someone
  waited for it; else `transaction.not_reproduced`): its throughput gain followed the machine's load; a fix measured
  slower beyond the spread is still no win. `same_final_state`: the fix keeps the
  invariant a serial run keeps (or the same final rows per seed). A correctness fix that is slower on the same work is
  `transaction.fix_costs_throughput` (a trade-off), except on SQLite, whose throughput follows its busy handler and the machine's load.
- **Extra fields**: `scenario`, `engine`, `tables`, `shape{form, begin_line, end_line, steps[]}`, `lanes{before, after}`
  (measured segments run/wait/call/error/dup), `workers{measure, points[{n, before, after}], production}`, `invariant`,
  `assumptions[]`, `tradeoff`, `statements`, `production` (the sampled watch's counts when `db_locks.json` was pulled).
- **Settings** `[kinds.transaction]`: `sandbox`, `max_scenarios`, `runs`, `sessions`, `poll_sessions`, `operations`,
  `think_ms`, `call_ms`, `work_ms`, `hot_rows`, `items`, `batch`, `workers`, `min_gain`, `parents`, `children`,
  `lock_rows`, `timeout_s`, `sample_ms`, `pg_version`, `memory`, `shared_buffers`, `deadlock_timeout`, `catalog`,
  `max_seconds` (600: the schedules in all; one not started by then is "not run"), `modelled_seconds` (45: schedules
  on modelled statements, shown and never judged, run after every schedule that can be judged, within this),
  `beside_bench` (true: its own sandbox measures beside the engines' benches instead of in their turn; a scan that asks
  nothing starts it before the first look).
- **Production evidence**: `codecop db pull --watch-locks` (opt-in; `realdb/locks.py`): `pg.locks.*` sampled
  (`db_pull.watch_samples`, `watch_interval_ms`) and `ch.locks.*` once, aggregates only, into `db_locks.json`.

## 9. The calls kind (outbound calls: client per call, blocking in async, no timeout)

`cli/src/codecop/kinds/calls/`. A finding is an outbound call whose shape wastes time or can hang. Nothing of the
repository runs: discovery lifts the call's library, verb and literal arguments, and CodeCop's own small harness replays
that shape on the right runtime against a **stand-in server** CodeCop starts on 127.0.0.1 (`standin.py`: HTTP and TLS with
its own certificate made by `openssl`, a delaying relay that simulates a round trip including the TCP handshake, a
listener that never answers, a RESP server for Redis). URLs, hosts, credentials and commands are never replayed.

| Scenario | Harm | Measured (verdict first) | Fixed when |
|---|---|---|---|
| `client_per_call` (httpx/aiohttp/requests sessions, `requests.<verb>` in a per-item loop, redis-py, boto3 S3; Node `http(s).Agent`, `axios.create`, ioredis; Go `http.Transport`; Rust `reqwest::Client`, `reqwest::get` in a loop, `redis::Client`; Java/Kotlin `java.net.http.HttpClient`) | speed | `connections_opened`, `tls_handshakes` (counts the stand-in keeps), `time_per_call` at `rtt_ms`; `time_per_call_loopback` shown, not judged | connections drop, the time ratio clears `min_gain` with disjoint spreads, bodies hash the same, **and** the call repeats |
| `blocking_in_async` (Python `time.sleep`, `requests`/sync `httpx`, `urlopen`, `subprocess.*`, `os.system` in `async def`; Node `execSync`/`spawnSync`/`pbkdf2Sync`/`scryptSync` in async functions; Rust `std::thread::sleep` and `std::process::Command` `.output()`/`.status()` in `async fn` or async blocks on a tokio runtime of `rust_workers` threads; Java `Thread.sleep` and blocking I/O inside `CompletableFuture.supplyAsync/runAsync` without an executor (the common pool, `java_pool` threads)) | speed | `loop_stall_ms` (a heartbeat's longest lateness with `handlers` concurrent handlers), `handlers_wall_ms` shown | the stall drops at least `handlers/2` times beyond the spread, same outputs, **and** other work shares the loop |
| `calls_in_loop` (Python: an awaited call of an httpx / aiohttp client, a sync session call, or an OpenAI / Anthropic SDK call per item of a loop; an embeddings call per text, where the API takes a list; TS/JS: `await fetch` / `await axios.<verb>` per item) | speed | `loop_wall_ms` (`loop_items` calls one after another against at most `loop_bound` in flight, or one batched embeddings call), `requests_sent` (verdict for a batch), `peak_in_flight` and `connections_opened` shown | the time ratio clears `min_gain` with disjoint spreads, the answers hashed in item order are the same; judged at the item count of a note, the code (`range(N)`, `xs[:N]`), else a default ("sized by assumption", with from how many items it matters) |
| `no_timeout` (`requests` and `urlopen` without `timeout`; Go `http.Get`/`DefaultClient`/`http.Client{}` without `Timeout`; Node `fetch` without `signal`, `http.request` without `timeout`, `axios.<verb>` without `timeout`; Rust `reqwest::get` and a `reqwest::Client` without `.timeout`/`.read_timeout`; Java `HttpRequest.newBuilder` without `.timeout`, `openConnection` without `setReadTimeout`; OkHttp is not flagged: its defaults are 10 s) | correctness (worded "Can hang: no timeout") | `returned_by_deadline` against the never-answering listener, `seconds_until_return` shown | as written still waiting at `deadline_s`, with `fix_timeout_s` the call returns an error within it |

- **Gate.** Reuse only matters when the call repeats; a stall only matters when the loop is shared. The code shows it
  when the site is in a per-item loop (same function, or a caller's loop at most `max_loop_hops` calls up that is not in
  a script), or reached from an HTTP, consumer, job, workflow or activity entry point. Otherwise one agent question per
  site (`items_per_call` 6), answered with a `path:line` that must exist; unanswered stays `not_asked` /
  `agent_no_answer` (could not be judged) with the measured proof attached; "runs once" / "nothing else on the loop"
  cited ends `nothing_to_gain` (`calls.runs_once`, `calls.loop_not_shared`).
- **Set aside** (counted in `<out>/kinds/calls-rules.json`): tests, scripts, migrations, examples, tools and CLI paths;
  code reached only from a command-line entry; browser code (front-end trees, `'use client'`); clients built at module
  level, on `self`/a struct, in a module global, behind a guard, in a start-up or cached function, returned by a factory,
  built with per-call cookies, auth, certificates or proxies, built only on a cache miss, Node agents built not to reuse
  on purpose (`keepAlive: false`, `maxCachedSessions: 0`); JS/TS without a traced server entry or a server path (a
  front-end `src/lib/apis/` client is not a server); retry, poll and pagination loops; blocking calls inside a
  lambda or nested sync function (`run_in_executor`, `to_thread`); `sleep(0)`; calls passing `**kwargs`; a process-wide
  `socket.setdefaulttimeout`; Go clients whose transport has a response-header timeout or whose file sets a context
  deadline; `fetch` options built elsewhere; client code by file and framework (`kinds/clientcode.py`: built or bundled
  output, static files under public/ and the like, ignore-file paths, react-native or expo packages, even under a server
  directory); development tools by path (`dev-proxy/`, `dev_server/`, `local-dev/`).
- **Client per call, more shapes.** An OpenAI or Anthropic SDK client is replayed as the httpx client it builds inside (the
  SDK's own set-up not counted: a lower bound, said in the proof). A SQLAlchemy engine, an asyncpg or psycopg pool built per
  call is measured as one new database connection per call in the dbconn kind's PostgreSQL sandbox (`SELECT 1` on a new
  connection against a reused one; trust auth on loopback: a lower bound); an SQLite engine and a single `connect` are set
  aside (the second is the dbconn kind's `connection_per_task`). A boto3 client or session per call is built per call against
  once in the exec container (section 11) with the real boto3 at the repository's pin, made-up credentials and no request
  (`kinds/standin_builds.py`). Set aside as built per call on purpose: a key, base URL or credential taken from the function's
  parameters (a client per tenant or caller); an async client or pool in a file that starts an event loop per task, a pool in
  a file that runs a process per task (the dbconn kind's pool guard). A comment on or above the constructor that says it is
  built per call on purpose (or per request with a reason) ends `nothing_to_gain` / `calls.per_call_on_purpose`, and the scan
  writes a `decision` learning (a fixed template) that keeps that answer when the comment moves; a person's `decision` or
  `ruled_out` note about the function or file that says so does the same.
- **Calls in a loop, independence.** A loop's calls are measured only when the code shows them independent: a call whose
  arguments use a value an earlier turn set (a cursor, a token, a running total, the previous answer), a loop that stops at a
  result (`break` / `return`), a loop that sleeps between calls (paced on purpose), and writes (POST, PUT, PATCH, DELETE, or a
  method set elsewhere) end `not_judged` / `calls.independence_not_shown_flag_only` with the reason (Flagged, "Noticed"), never
  a win. Retry, poll and pagination loops and `async for` over a stream are set aside. The fix's bound is a setting; the
  upstream's rate limit decides it in production.
- **Timeout not visible** (`calls.timeout_not_visible`, not judged, a risk flag): a Go `http.Client{}` without `Timeout` whose
  transport is built by a dependency's package, passed in by the caller or read from a field (`transport.py`, following a
  wrapping RoundTripper's `underlying`/`next`/`base` field): its timeouts are not in the code read, so it is never a verified hang.
- **One finding per function**: sites of the same scenario in the same function with the same outcome are one finding,
  the sites listed in `calls.sites`. A client per call whose measured saving per call is under `[blockers]
  negligible_saved_ms` is a Low value fix (`negligible_gain`). A verified "no timeout" is worded as a guard against hangs,
  not a speed gain.
- **Not judged**: `calls.no_stand_in` (database drivers, pgx, go-redis, Prisma, boto3 services other than S3, hyper and ureq
  clients, OkHttp, Apache HttpClient, RestTemplate, WebClient, Reactor chains and Kotlin coroutines: no stand-in or no
  harness without downloading their jars), `calls.runtime_not_available` (the runtime or library is missing; `codecop doctor`
  lists CPython with its HTTP libraries, Node, Go, Rust and the JDK). A Python library the interpreter lacks is installed
  once into CodeCop's cache at the version the repository pins (`provision`); `axios` and `ioredis` likewise with npm at the
  package.json range. The Rust harness is built once with `cargo build --offline` (reqwest with rustls, tokio, redis must
  be in the local cargo cache) and the Java one with `javac` (JDK only, no Maven). The stand-in's TLS uses a small CA of its
  own and a leaf for 127.0.0.1 (rustls refuses a self-signed CA as the server's certificate); its RESP server answers
  `HELLO` in RESP2 and `INFO`, and its HTTP server answers S3 `GetObject` for boto3 (path style, made-up credentials).
  Measured: `axios.create()` per call reuses Node's global keep-alive agent (20 calls, 1 connection), so it ends
  `calls.already_shared`, never fixed. Measured without a gain: `calls.already_shared` (a shape that already reuses its connections),
  `calls.has_default_timeout`; no gain beyond the spread is `no_gain_measured` (Needs another fix).
- **Verdicts do not move with machine load**: they rest on counts (connections, handshakes), the mechanism (stalls
  `handlers/2` times shorter, a call returning by the deadline) and time ratios beyond the measured spread at a simulated
  round trip; a test runs them beside a CPU burner on every core.
- **Extra fields** (`calls`): `scenario`, `call`, `runtime`, `runtime_label`, `function`, `gate{basis, by, evidence}`,
  `conns`, `handshakes`, `per_call`, `stall`, `wall`, `timeline{before, after: spans, stalls}`, `deadline_s`,
  `fix_timeout_s`, `before`, `after`, `not_replayed`. The console draws connections per call,
  the event-loop timeline with its stall, and the deadline timeline.
- **Settings** `[kinds.calls]`: `python`, `node`, `go`, `provision` (true), `calls` (20), `runs` (5), `rtt_ms` (20),
  `loopback_runs` (3), `tls` (true), `handlers` (20), `call_ms` (50), `heartbeat_ms` (5), `block_runs` (3),
  `deadline_s` (10), `fix_timeout_s` (3), `hang_runs` (1), `min_gain` (1.3), `loop_items` (20), `loop_bound` (8), `loop_runs` (3),
  `embed_item_ms` (1.0: the stand-in embeddings API's time per input, kept in the batch), `batch_max` (2048), `child_timeout_s` (600), `max_sites`
  (50000), `max_loop_hops` (3), `rust_workers` (4), `java_pool` (4), `cargo`, `java`. Measurements are cached per shape, runtime version and settings in
  `<out>/kinds/calls-measure.json`. `CODECOP_CONFIG=<file>` reads settings for a repository kept read-only.
- Kotlin is read by text (no Kotlin grammar is installed and discovery has no Kotlin language): clients built inside a
  `fun` (not `by lazy`, not a factory), `HttpRequest.newBuilder` without `.timeout`, `Thread.sleep`/`.execute()` in a
  `suspend fun` outside `withContext(Dispatchers.IO)`; Kotlin sites get no entry-point trace, so their gate is asked.
- Not built: replay of database clients and of library clients that need jars; sync database calls and `std::fs` in
  async code (file reads in async code are not flagged: measured in Python, they gain nothing); virtual threads are set
  aside.

## 9a. The dbconn kind (database connections: timeouts, pool limits, a connection per task)

`cli/src/codecop/kinds/dbconn/`. Discovery finds where a database client or pool is built (SQLAlchemy `create_engine` /
`create_async_engine`, asyncpg, psycopg and its pools, Go `pgxpool` / `pgx.Connect` / `database/sql` with `pq`, `pgx` or
bun's `pgdriver`, node-postgres `Pool` / `Client`, postgres.js, Prisma, the ClickHouse JS client) and reads the call's own
options; the repository (code, SQL, YAML, TOML, JSON, `.prisma`; never `.env` files) is searched for `statement_timeout`
(or a driver's own: asyncpg `command_timeout`, node-postgres `query_timeout`), `lock_timeout`,
`idle_in_transaction_session_timeout` and ClickHouse `max_execution_time`; where each was found (up to 5 places) is kept
on each site as `repo_settings`.

| Scenario | Harm | Outcome |
|---|---|---|
| `no_statement_timeout` (a PostgreSQL client, no statement timeout anywhere) | correctness ("Can hang") | Needs another fix, `dbconn.no_statement_timeout`, `from: claimed`, the missing settings listed |
| `no_max_execution_time` (ClickHouse; a client `request_timeout` gives up, the server goes on) | correctness | Needs another fix, `dbconn.no_max_execution_time` |
| `unbounded_pool` (Go `database/sql` without `SetMaxOpenConns` in its file) | correctness | Needs another fix, `dbconn.unbounded_pool` |
| `connection_per_task` (SQLAlchemy `NullPool` in a file with tasks or routes; a driver `connect` inside a function on a request or job path) | speed | measured: `SELECT 1` on a new connection each time against one reused connection (`calls` 40, `runs` 5) in the transaction kind's PostgreSQL sandbox, trust auth on loopback (a lower bound: production adds TLS, a password exchange and the network); `verified` when every run's per-call time is beyond the other side's spread by `min_gain` |

The first three are risk findings: nothing is measured, they are never wins. Set aside: tests and test support,
scripts, migrations, command-line tools, and a connection opened and closed in the same function (a health check of
another database). SQLite's busy timeout and WAL are the transaction kind's (`sqlite_no_wal_timeout`). Settings
`[kinds.dbconn]`: `calls`, `runs`, `min_gain`, `max_sites`, `max_call_lines`.

## 9b. The dbshape kind (statement shapes the bench measured)

`cli/src/codecop/shapes/` (the rules) and `cli/src/codecop/kinds/dbshape/` (the findings). The rules run inside the query
pipeline's bench, as a hook on the sandbox each load group built (like the yes/no reads): no sandbox of their own, no
agent. Each plan ends in one of the four states with a reason of `shapes.REASONS`; `<out>/shapes.json` holds plans,
measurements per scale and outcomes; the kind turns every plan into a finding (`dbshape.<reason>`). The rank prompt's
shortlist entries carry what these rules measured (`shape measured:`), the free pass's measured baseline, the loop the
path runs it in and what the callers do with the result.

A large tenant: the generated data spreads a tenant's or a parent's rows over many values, so counts, deep pages and
per-parent deletes look cheap. Counts, keyset and substring measurements first make `bulk_share` (0.25) of the main
table match the statement's equality filters (an UPDATE in a transaction that is rolled back; ANALYZE inside it), and
say so (`forced`).

| Rule | Detected | Proof | Never |
|---|---|---|---|
| `count` total | `SELECT count(*)` (or over a GROUP BY subquery) beside a page in the same function, or handed on as a total | the capped form `count(*) FROM (... LIMIT cap + 1)`: reads before and after, the exact total and the planner's estimate (its error) | fixed: above the cap it is `count_capped_tradeoff`, within it `count_total_within_cap` |
| `count` distinct | PostgreSQL `count(DISTINCT x)` alone | `count(*) FROM (SELECT DISTINCT x ...) WHERE x IS NOT NULL`: the same number, faster beyond the spread | |
| `count` uniq | ClickHouse `count(distinct x)` / `uniqExact` | `uniq(x)`: the largest relative error, memory and time | fixed: `estimate_tradeoff` at best |
| `count` length / sample | `result_use` `length` (`len(rows)`) or `sample` (`random.sample(rows, k)`) in every caller that uses the rows | `count(*)` in the database (same number, one row sent); the same-size uniform sample in the database (`row_number() OVER (ORDER BY random())`): every row one of the statement's, as many as the code keeps | a sample that costs more server time is `sample_tradeoff` |
| `substring` | `ILIKE` / `LIKE` / `lower(col) LIKE` with a leading wildcard, in statement text or in the code (SQLAlchemy `.ilike(f"%..")`, Django `__icontains`, Prisma `contains`, Drizzle `ilike`, `'%' \|\| $1 \|\| '%'`, `"%" + q + "%"`) | a trigram GIN index (`CREATE EXTENSION pg_trgm`): the same rows for a rare needle from the column, fewer pages; the insert side (rows into a copy with the table's indexes, with the index, plus the pending-list flush) over `trigram_max_insert_ratio` is `trigram_costs_inserts` | SQLite, ClickHouse (flagged; ClickHouse's ngram skip index is the scenarios' rule) |
| `keyset` | `ORDER BY ... LIMIT ... OFFSET` on plain columns in one direction, a unique tiebreaker (the primary key, added when missing) | both forms on an index (the tenant's key, then the order): the same rows at `keyset_depths` of the filtered rows, fewer pages at the deepest; a walk over every page (a chunk loop in a caller) as the whole walk | fixed when the OFFSET comes from a request path's caller: `keyset_page_number_api` |
| `bulkwrite` | `DELETE` / `UPDATE` without LIMIT over a range (retention), or an equality on a parent key of a table that grows per parent (events, history, scores, spans, ...) | `bulk_share` of the table made to match; the single statement against the same work in `bulk_batch`-row key ranges: the same final state (hash), the longest single statement at most half, WAL and total time kept | fixed under `bulk_min_ms`: `bulk_write_short` |

Settings `[shapes]` in codecop.toml (`enabled`, and every key of `shapes.DEFAULTS`).

## 9c. The loop kind (event-loop stalls: body-sized work on a shared loop)

`cli/src/codecop/kinds/loop/`. A finding is a library call that decodes, parses, serialises, hashes or compresses what a
request carries (`codecs.py`: base64 and hex, `json`, `hashlib`/`hmac`, `zlib`/`gzip`/`bz2`/`lzma`, `csv`, `yaml.safe_load`,
`xml.etree`, pydantic `model_validate[_json]` and `TypeAdapter.validate_*`, `bcrypt` and a passlib bcrypt context) inside an
`async def`, where it stops the event loop for every other request. Proof level `replay`: CodeCop's child
(`run_codec.py`) calls the same library on generated payloads (`payloads.py`, seeded); no line of the repository runs and no
string of it is an input (a pydantic body is a stand-in model of the same size, said in the proof). Heavy libraries (Pillow,
pypdf, BeautifulSoup, pandas, tiktoken, openpyxl) are listed and end `loop.heavy_library` until the exec image.

- **Discover** (`extract.py`, `ast`): the call's argument holds the request in the same function: a parameter, `await
  request.body()` / `.json()` / `.read()` / `.form()` / websocket `receive_*()`, a field or item of one, what a codec made of
  one, a loop variable over one (`in_loop`). A parameter is request data only when the function is itself an entry point
  (an HTTP, websocket or tool route by `rules/entry_points.toml`, hops 0) and the parameter is what a client sends (a body,
  form, file or query value: not `Depends`/`Security`, a session, background tasks, a header, cookie or path value, or an
  int, float or bool); a `Request`, `WebSocket` or `UploadFile` parameter counts through its reads. The rest is set aside
  as "not request data". Level b: a call to a sync helper of the repository (same file, or imported from another module of
  it) with one request argument, where the helper hashes a password (pbkdf2, scrypt, bcrypt, a passlib/pwdlib/argon2
  hasher), runs a codec or loops over the argument: the helper is lifted (`lift.py`) and run by the `loop_helper` template
  in the exec container (section 11), with the operating system's randomness and bcrypt's salt seeded per call so the
  outputs compare. A length check of the same value before the call that raises or returns (`if len(data) > MAX`) is kept as
  the site's `bound` with its line. Set aside: inside a lambda or nested function passed to `to_thread` /
  `run_in_executor` / `run_in_threadpool` ("already offloaded"), a start-up function, and the calls kind's path and role rules
  (tests, scripts, tools, code reached only from a command line). Sync `def` handlers are not sites (the framework runs them
  in a thread pool).
- **Sizes** (`expected.py`): the codec's key (`body_bytes`, `text_chars`, `file_bytes`; password hashing has none: the cost
  factor is the code's `gensalt(rounds=)` or passlib's `bcrypt__rounds`, else the library's 12) from a note about the entry
  point, the function, the file or the repository; else the code (the bound, a module constant or settings field named as a
  body, upload or text limit used in the file, `client_max_body_size` of a proxy config in the repository); else
  `[expect.defaults]`. Requests in flight (`concurrency`, 20) and worker processes (`workers`, 4) come from a note or the
  default. The curve has four sizes (a small one, the typical, a point between, the largest); the verdict is judged at the
  **largest** known size: one large request stalls every other.
- **Measure**: per size, `handlers` concurrent handlers doing the call on the loop, in a thread (`asyncio.to_thread`) and in
  a process pool made once and warmed (`process_pool`); a heartbeat task measures the loop's lateness (`heartbeat_ms`).
  `loop_stall_ms` (the longest lateness) is the verdict measure; `stall_per_request_ms` (one call alone, the fastest of five:
  the work's own cost, not the machine's load), `loop_p99_ms` and `handlers_wall_ms` are shown. Above `max_inflight_bytes`
  of payload at one size fewer handlers run (memory). The results' hash is compared on and off the loop (exact).
- **Verdict**: one call alone under `stall_matters_ms` at the largest size is `loop.stall_below_threshold` (with the size it
  starts to matter from: measured on the curve, or estimated past it in proportion), or `loop.input_bounded` when the size is
  the code's bound. Otherwise the thread is tried first, then the process pool: a fix must cut the longest stall at least
  handlers/2 times beyond the spread with the same hash; a thread that does not (the call holds the GIL) is kept and said, and
  the process pool is the fix. A fix whose handlers' wall time grows over `wall_cost_max` times is `loop.offload_costs_more`
  (a trade-off: Needs another fix); none that cuts it is `no_gain_measured`. The gate is the calls kind's: an HTTP, consumer,
  job, workflow or activity entry point shares the loop; otherwise one agent question with a `path:line`
  (`loop.loop_not_shared` when cited). Never `high` when sized by assumption.
- **Settings** `[kinds.loop]`: `stall_matters_ms` (10), `sizes` (4), `runs` (3), `heartbeat_ms` (5), `process_pool` (true),
  `wall_cost_max` (2.0), `bcrypt_rounds` (12), `max_size_bytes` (64 MB), `max_inflight_bytes` (64 MB), `child_timeout_s`,
  `max_sites`, `max_loop_hops`, `python`, `provision` (pydantic, bcrypt and PyYAML are installed into CodeCop's cache at the
  repository's pin, like the calls kind's HTTP libraries). Cached in `<out>/kinds/loop-measure.json`.
- Extra fields (`loop`): `call`, `function`, `arg`, `in_loop`, `gate`, `bound`, `fix` (thread | process), `thread_cut`,
  `judged_at`, `handlers`, `workers`, `call_ms`, `matters_from`, `curve[]`, `timeline`, `thread`, `process`.

### Node (`node_extract.py`, `node_codecs.py`, `run_node_loop.js`, `node_measure.py`)

In Node every function of a request runs on the one event loop, async or not. Sites (tree-sitter, TypeScript and
JavaScript): **always slow** (slow by design, the cost factor decides, not the input): `crypto.pbkdf2Sync`, `crypto.scryptSync`
(outside an `async` function: inside one they are the calls kind's), `hashSync` / `compareSync` of `bcryptjs` and `bcrypt-ts`;
any call in a function reached from an HTTP entry point counts, at the cost factor the code states (`genSaltSync(n)` in the
call or the file, pbkdf2's iterations, scrypt's `N`), else the library's default (said). **Size-dependent**: `JSON.parse`,
`JSON.stringify`, `Buffer.from(x, 'base64'|'base64url'|'hex')`, `zlib.*Sync` of what a client sent, `fs.readFileSync` /
`fs.writeFileSync` (sized by `file_bytes`). The request-data rule: the argument holds, in the same function, `req.body`,
`ctx.request.body`, `await request.json()` / `.text()` / `.arrayBuffer()` / `.formData()`, Hono's `c.req.json()` /
`c.req.valid(...)`, a NestJS `@Body()` parameter, or a value assigned from one; and the function is the entry point (an
HTTP origin in the same file at most one hop away: a handler a wrapper exports). A site in a front-end-looking tree that is
reached from an HTTP entry in a server file (`app/api/**/route.ts`, `pages/api`, `*.server.ts`) is server code. Set aside:
module level, start-up functions, worker-thread files, the native `bcrypt` package (`loop.runtime_not_available`: its
compiled addon needs an install script; CodeCop installs with scripts off).

Measure (replay, CodeCop's Node child, Node on PATH or `[kinds.loop] node`): per size, `handlers` concurrent handlers do the
call as written (`setImmediate`, the sync call), with the same API's asynchronous form (`crypto.pbkdf2`, `zlib.gzip`,
`fs.promises.readFile`, the bcrypt package's `hash`/`compare`), and in a `worker_threads` pool made once and warmed; a
timer every `heartbeat_ms` is the trivial concurrent task (its longest and p99 lateness), and `monitorEventLoopDelay`
records the loop's delay (shown). Salts are fixed per run so outputs hash the same. The verdict is the Python one, with the
async form tried first, then the worker pool. Measured: `bcrypt-ts`'s async `hash` runs in chunks on the same thread and
stalls the loop as long as `hashSync`; only a worker cuts it. `JSON.parse` in a worker gains nothing (the parsed object is
copied back on the loop).

## 9d. The setup kind (built or parsed on every call)

`cli/src/codecop/kinds/setup/`. A finding is something built, or a config file parsed, inside a function on every call
where one build per process would serve: a pydantic `TypeAdapter`, a Jinja2 `Template` (or `Environment().from_string`), a
JSON-schema validator (`Draft*Validator`, `validator_for`, and `jsonschema.validate`, which checks the schema each call),
`string.Template`, and `json.load` / `yaml.safe_load` / `tomllib.load` / `configparser.read` of a fixed path. Proof level
`replay` with a stand-in of the same shape: a template of the code's length and tag counts, a schema of the same property
count and depth (no `$ref`: nothing is fetched), a type made of builtins, a generated file of the repository file's size and
format (its size is read, never its content). `calls` calls building each time against once (a file: parsed once, one
`os.stat` per call so a change is seen), runs interleaved; `time_per_call` decides, `allocated_bytes_per_call` (the peak
traced in one call) is shown; outputs hashed (exact).

- **Set aside**: module level, on `self`, behind a guard, in a cached or start-up function (the calls kind's client rules).
  A build whose argument is a parameter is `setup.varies_per_call` (Needs another fix: a cache keyed by it); one whose
  argument is the repository's own class or value (a model class, a `Settings()` of the file, a template or schema
  constant) is proven at level b: the constructor as written is lifted with the class or constant it names (`lift.py`) and
  the `setup_build` template builds it on every call against once in the exec container (section 11), each followed by one
  use on a generated input (a value from the type's own JSON schema, the template's own variables). An
  `Environment(loader=...)` is `exec_could_not_run` / `cannot_lift` (its cost is the templates it reads).
- **Models, tokenizers, encodings** (`kinds/standin_builds.py`): `tiktoken.get_encoding` / `encoding_for_model`,
  `onnxruntime.InferenceSession`, `AutoTokenizer.from_pretrained` loaded inside a function are proven with a stand-in of the
  same class built in the exec container with the real library at the repository's pin (an encoding of 100,000 ranks under
  its own name, a generated 4-layer model of about 4 MB, a generated 30,000-word tokenizer; nothing downloaded, the hub
  libraries offline): a **lower bound** of the repository's load. tiktoken caches an encoding by name, so a per-call
  `get_encoding` measures as `setup.already_shared`. Loaders of torch-sized libraries (transformers models and pipelines,
  sentence-transformers, spaCy, Whisper) are not installed: `not_judged` / `setup.model_not_replayed_flag_only` (Flagged), with
  the move to start-up as the next step. `[kinds.setup] model_calls` (20) builds per run.
- **Verdict**: fixed when the time drops by `min_gain` beyond the spread and by at least `min_saved_ms`, same outputs, and
  the function repeats (the calls kind's gate, else one agent question; `setup.runs_once` when cited). Building each time as
  cheap as once is `setup.already_shared` (the library caches: measured); a saving under `min_saved_ms` is
  `already_cheap_measured`.
- **Settings** `[kinds.setup]`: `calls` (200), `runs` (5), `min_saved_ms` (0.2), `min_gain` (1.3), `child_timeout_s`,
  `max_sites`, `max_loop_hops`, `python`, `provision`. Cached in `<out>/kinds/setup-measure.json`.

The harness children of the calls, loop and setup kinds get an allowlisted environment (`PATH`, `LANG`, `LC_ALL`, `TMPDIR`,
`SYSTEMROOT`, `TZ`, `HOME` set to CodeCop's cache, plus the harness's own variables): never the shell's keys or tokens.

## 9e. The resultset kind (whole results read into memory)

`cli/src/codecop/kinds/resultset/`. A finding is a read that brings every row of its result into the process where the
caller needs a part (a count, the first row, the first n) or could take the rows a batch at a time, or a whole table handed
out in one response. Proof level `replay`.

- **Discover** (`extract.py`): DB-API / aiosqlite `.fetchall()`, SQLAlchemy `.all()` on what `execute()` / `scalars()` /
  `mappings()` / `unique()` / `query()` returns, Tortoise `await Model.all()` / `.filter(...)`, asyncpg `await conn.fetch("SELECT
  ...")`, Prisma `findMany(` without `take`; not when the statement (the chain, or the variable passed to `execute`) already has
  a limit. The use is read in the same function: `count` (only `len(rows)` as a value), `first` (only `rows[0]`), `slice`
  (`rows[:n]`), `loop` (one `for` and nothing else; no `break`/`return`, no per-row write, await, attribute change or append:
  streaming would hold the connection or keep the rows anyway), `filter` (a comprehension with `if`, `filter()`, a loop that
  breaks), `export` (json.dumps, a response, a CSV writer, a DataFrame), `returned`.
- **Rules**: the calls kind's path and role set-asides; a yes/no test is the yes/no kind's; `returned` is the caller's unless
  the function is an HTTP entry (then `endpoint`: no pages); `export` outside a request is set aside; a fetch with no read
  statement linked in the query inventory (same file, between the function's start and the fetch) is set aside.
- **Sizes**: the table's rows from a note (`rows` about `table:<name>`), the pulled catalog, the profile, else the default
  (sized by assumption, an open question); times the share of the table the bench measured the same statement returning
  (result rows over table rows at its largest scale); a read with no WHERE is the whole table; otherwise the read's rows are
  asked (`rows` about the function).
- **Measure** (`run_resultset.py`): a generated table of the read's row shape (the statement's columns, or the table's:
  count and widths) in the PostgreSQL sandbox (the transaction kind's) when the read's engine is PostgreSQL, else SQLite;
  read as written (every row, then the use) and as the fix (`count(*)`, `LIMIT 1`, `LIMIT n`, a server-side cursor read in
  `batch` rows). Per mode: `peak_client_bytes` (tracemalloc in the reading process: the verdict), `rows_received`,
  `bytes_received`, `client_ms`; the caller's result hashed (exact). Above `max_rows` the largest measured size is scaled
  to the plausible one, said in the proof. Raw rows: ORM objects hold more, so the memory is a lower bound.
- **Verdict**: fixed when the result is the same and, at the plausible size, the peak memory drops by `min_saved_bytes` or
  the client time by `min_saved_ms` beyond the spread; under the line `resultset.saving_below_line` (a low value fix, with
  "matters from ~N rows"). `filter` (`resultset.use_not_equal`) and `export` / `endpoint` (`resultset.api_change`, Needs
  another fix) are never wins: Flagged risks with the memory held at the plausible size and "matters from ~N rows".
  A finding sized by assumption is never high severity.
- **Settings** `[kinds.resultset]`: `min_saved_bytes` (8 MB), `min_saved_ms` (10), `max_rows` (1,000,000), `sizes` (3),
  `runs` (3), `batch` (2000), `child_timeout_s`, `max_sites`, `pg_version`. Cached in `<out>/kinds/resultset-measure.json`.
- Not built: following `returned` rows to the caller's use (resultuse.py follows yes/no tests only); Django querysets (lazy);
  a ClickHouse or MySQL read is measured on SQLite (the client-side cost; said).

## 9f. The rls kind (row-level security policies) and the Supabase clients

`cli/src/codecop/kinds/rls/`, with discovery's `discover/postgrest.py`, `orm_ts_supabase.py`, `orm_py_supabase.py` and
`supabase_sql.py`. For Supabase (and any PostgreSQL project with `CREATE POLICY` in its SQL); Neon is plain PostgreSQL
(`@neondatabase/serverless` tagged templates and connection strings were already read).

- **Statements from the clients**: supabase-js and supabase-py chains (`from/table`, `select` with embedded resources,
  filters, `or()`, `textSearch`, `order`, `range`, `count`, `head`, writes, `rpc`) are written as the SQL PostgREST runs,
  modelled on PostgREST's query builder (embeds as `LEFT JOIN LATERAL` with JSON aggregation, `= ANY` lists, the
  separate count of `count: 'exact'`, the `max_rows` cap of `supabase/config.toml`, 1000 by default). Approximate where
  `postgrest.py` says (the outer JSON wrapper, a write body read through `json_populate_recordset`); every site's
  `orm.notes` says what applies.
- **Schema**: every `.sql` file in migration order (`supabase/migrations`: a file the Supabase CLI would skip is skipped
  when the directory follows the CLI's `<digits>_<name>.sql` names); `CREATE TABLE IF NOT EXISTS` of a table already there
  does nothing; a seed file's rows are never statements or data. The sandbox stubs `auth.users`, `auth.uid()`,
  `auth.jwt()`, `auth.role()`, `auth.email()` as Supabase defines them, the roles, and `storage` when a policy names it.
- **Rules** (`lint.py`; from Supabase's linter splinter, PostgreSQL License, where they fit): `initplan` (splinter 0003
  auth_rls_initplan), `function_initplan` (a repository function without arguments called per row), `subquery_index`
  and `owner_index` (the policy filters a table on columns no index leads with), `recursion` (a policy whose subquery reads
  its own table: harm correctness, a Risk), noticed only: `per_row_function`, `permissive` (splinter 0006), `duplicate_index`
  (splinter 0009).
- **Verify**: per guarded table, a throwaway PostgreSQL with the table, the tables and functions its policies read, its
  policies and generated rows at each of `sizes` (users own rows round robin; the statements run as the first user, as
  PostgREST runs them: `SET LOCAL ROLE authenticated` and `request.jwt.claims`). The statements are the application's own
  (SELECT for SELECT/ALL policies, UPDATE / DELETE for theirs, run-time parts bound to the user's id or a value of the
  user's rows, writes rolled back), else one modelled list read capped at `max_rows` (a gain there is only noticed: the
  application never sends it). Fixed: same rows by hash, the verdict
  measure (pages or rows read for an index, time for a rewritten policy) beyond `min_gain` and the spread at the largest
  size, and over the Low value fix threshold; under it `negligible_gain` with the size it would matter from. INSERT
  policies are not measured.
- **Settings** `[kinds.rls]`: `sizes` ([10000, 100000]), `users` (100), `other_share` (0.1), `runs` (5), `max_tables` (30),
  `max_statements` (4), `max_tables_per_env` (12), `max_rows` (1000), `min_gain` (0.8), `pg_version`, `memory`,
  `shared_buffers`.

## 9g. Turso / libSQL and Hasura / Nhost (discovery only; existing engines)

- **Turso / libSQL** runs on the SQLite engine (in-process sandbox). Read: `@libsql/client` `execute` / `batch` (a
  string or `{ sql, args }`), Python `libsql_client` / `libsql_experimental` / `libsql`, Rust `libsql` and
  `libsql_client` (`Statement::with_args`), Drizzle (`drizzle-orm/libsql`, `sqliteTable`) and Prisma with
  `@prisma/adapter-libsql` (the schema's `sqlite` provider). A Deno `deno.json` import map counts as a manifest.
- **Hasura / Nhost** (`discover/hasura.py`) runs on PostgreSQL. Only with Hasura metadata (`metadata/databases/<db>/tables/*.yaml`
  or the older `metadata/tables.yaml`). GraphQL operations (`gql` / `graphql` templates, `gql(...)`, template literals
  that start with `query` / `mutation` / `subscription` / `fragment`, `.graphql` / `.gql` files; fragments by name across
  the repository) are written as the SQL Hasura compiles: reads with `where` (`_eq`, `_in`, `_gt`, `_like`, `_is_null`,
  `_and` / `_or` / `_not`, a relationship as `EXISTS`), `order_by`, `limit` / `offset`, object and array relationships as
  `LEFT OUTER JOIN LATERAL`, `_by_pk`, `_aggregate`; `insert` / `insert_one` (with `on_conflict`), `update` (`_set`,
  `_inc`, `_by_pk`), `delete`. Tables, columns and keys come from the SQL migrations (`migrations/<db>/*/up.sql`), names
  and relationships from the metadata. The row filter and column presets of the role `user` (or a table's one role) are
  added to the statement, as Hasura adds them; this is not row-level security, so the rls kind does not apply. Not
  written (counted with a reason): actions, remote schemas and functions, `distinct_on`, aggregate filters, nested
  inserts, `update_many`; a typed client that builds operations without GraphQL text is not read.

## 10. Heat: how hot the code path is (every kind)

`cli/src/codecop/heat.py`. A kind proves a mechanism in CodeCop's own harness; heat says how often the code runs in production,
so findings are ranked and worded by how much they matter. Every finding gets `heat` (bundle `$defs.heat`): `level` hot
(>= 10,000 calls a day), warm (>= 100), cold (below), unknown; `calls_per_day` or a rough `range`; `confidence`; `source`;
`basis[]` (each source that said something, with its evidence: the console's "why"); `words`; `rank`. A kind does nothing:
`pipeline.run_kind` attaches heat after `verify` and orders the stage file by it; `codecop report` works it out again (facts may
have changed) and numbers each kind's findings in that order. Query findings get heat from their own measured executions;
their order is not changed.

Sources, strongest first (all are recorded):

1. **Yours, explicit**: an active `expect` learning with `calls_per_day` (basis user or production) about an entry point,
   a symbol or a finding; and `[heat.entries]` in codecop.toml (which wins over a note): a route (`"POST /api/target/probe"`, path parameters in any
   spelling), a job, queue or activity name, `file:symbol`, `file:line`, or a finding id -> calls per day or `"hot"`,
   `"warm"`, `"cold"`. Console marks (a finding or an entry point, on the finding page; API `.../heat-marks`; `codecop heat
   mark`) are stored on the server, audited and applied to the stored findings and every later upload.
2. **Measured**: the pulled workload (`<out>/db_match.json` from `codecop db pull`, or `[heat] workload = [...]`). A statement
   located to a call site with N executions a day (the window, or the days since PostgreSQL's statistics reset) says the
   function holding it runs at least N times a day, unless the statement is in a loop of that function. Propagated along
   the call graph discovery built: the finding's own function, then a function on the path to its entry point (a kind's site
   keeps `origins[].path`), then a statement reached from the same entry point alone. A statement matched to several sites
   is split evenly (low confidence, never hot).
3. **Yours, counts**: per-route or per-handler request counts in one neutral format, `{"schema": "codecop-heat-counts/1",
   "window_hours": 24, "source": "...", "counts": [{"target": "GET /api/users/{id}", "count": 120345}]}` (or a CSV
   `target,count,window_hours`), listed under `[heat] counts`. `codecop heat import` makes it from an access log (common and
   combined formats), an OpenTelemetry trace export (OTLP JSON: server and consumer spans by `http.route`, `rpc.method`,
   `messaging.destination.name`, `code.function`) or an APM CSV (a route or name column and a count column).
4. **Inferred** (rules, free): the entry point's kind (HTTP route warm; consumer warm; admin, set-up, OAuth, version,
   probe and test routes cold; health checks and middleware warm; command-line, start-up and test code cold), a schedule the
   code declares (a cron text, `@every`, a `Schedule{Every: ...}` block on the path, APScheduler/Celery/`schedule`
   intervals, `setInterval`), a forever loop's sleep in a job (a module constant is read; a local backoff never is), a per-item
   loop (more often, by an unknown number), a cache-miss-only branch (colder), many entry points. A background entry point
   whose rate the code does not state keeps the finding unknown, whatever a command-line path beside it says.
5. **The agent**: one question per verified finding the sources above leave unknown, "how often does this run and from
   where?", through the run budget and ledger (step `kind_heat`, `[heat] ask`, `items_per_call`), answered per finding in
   the verdict store (a re-run never pays again). An answer without a `path:line` that exists is ignored.

Rules: **no hot label rests on a guess**: only a measured rate, your figure or a schedule the code declares makes a finding
hot; an inferred range or an agent's answer stops at warm. Ranking: proven gain (state fixed) first, then heat × gain on a
log scale (log10 calls a day + log10 of the gain in the kind's own unit: ms saved per call, else the measured ratio).
Unknown sorts between warm and cold. A correctness harm (a call that can hang, a lost update) counts at least as much as
unknown heat: the damage is per occurrence (one hang holds a worker for good), so coldness never hides it; it is still
worded "runs rarely". Wording: a cold finding stays verified and reads "Runs rarely: <basis>"; a hot one shows its per-day
effect only as an estimate with its basis ("Hot: about 1.2 M calls/day × 47 ms saved per call ≈ 15.7 h/day (an estimate)
(...)"), never as a measured saving.

`codecop heat show` works heat out again over an out dir (`--workload` for a pull kept elsewhere) and prints the source mix
and each kind's order; `codecop heat ask` asks the agent question outside a scan; `codecop heat import` writes the counts file.
The console shows the heat chip with its "why" on each row, a heat filter and order, and the panel and the mark
form on the finding page.

## Flagged, and from what size a saving matters

`findings.json` `flagged` lists, first class beside the verified fixes, what is worth a look and is not a verified win
(`cli/src/codecop/flagged.py`): **Risk** (can hang, no limit on connections, a lost update, a bulk write with no batched
proof here, a loop whose item count is not known), **Matters in production (est.)**, **Measured, not a win** (a trade-off,
a variant not faster yet whose estimate grows toward a saving), **Low value fix** (a verified saving under the threshold
at the plausible size), **Noticed, not proven**. Each item has its evidence, its estimate and one next step (answer a
question, add a size, accept a trade-off, run a larger check). Items are ordered by estimated impact at the size
production plausibly reaches: heat (log10 of calls a day, or the heat level's weight) plus log10(1 + ms saved per run at
that size); a correctness harm counts at least 1.

`outcome.evidence.matters_from` (statement findings) and `worth.matters_from` (loop members) say from what size a low
value or not-yet saving reaches the worth threshold (`cli/src/codecop/mattersfrom.py`): the saving's growth fitted on the
sizes the bench measured (rows read saved, else bytes read saved, else time saved; log-log, an exponent over 1.3 is solved
as linear and said), solved for `negligible_saved_ms` (or `negligible_scheduled_s_per_day` for a scheduled statement).
One size measured gives no estimate; an exponent under 0.15 does not grow with the table; past `projection_max_factor`
times the measured size it is not estimated. A loop's estimate is linear in its items. Only a production size somebody
read or gave (the real catalog, a person's `expect` note) can turn it into "matters in production (est.)", which is
still not a verified win. A size nobody gave becomes an open question (`questions.json`, kind `worth`).

## 11. Proof levels and the exec container

Three levels; the lowest that can prove a finding is used and the proof says which (`proof.level`, shown "Proven by"):
`replay` (CodeCop's harness calls the library on generated inputs; no line of the repository runs), `snippet` (lines
lifted from the repository by `lift.py`, run by a CodeCop template), `function` (later). The setting `[exec] level` is
`replay` | `snippets` (the default) | `functions`, from, highest first: `codecop scan --exec-level`, `CODECOP_EXEC_LEVEL`
(a hosted job: the console's Code execution settings), the user's own config (`codecop exec level`, or `[exec]` in the file
`CODECOP_CONFIG` names), the default. A `codecop.toml` in the checkout can lower it (and lower the limits), never raise it,
and never set the image, the runtime or the index. A fork pull request and a `prove` job are `replay`.

**Lifting** (`lift.py`, `ast` only): the wanted definitions and what they use, to `lift_max_depth` files away; standard
library and third-party imports are kept as imports, a name from another repository module is lifted from that module's
file (`mod.Name` becomes `Name`); no module of the repository is imported. Refused as `cannot_lift`: an unresolved name,
a whole repository module used as a value, two definitions under one name, I/O on import (a module constant or class body
that opens, connects or starts a program) or in the lifted helper, a star import, over `lift_max_lines`.

**The container** (`exec.py`, `exec_harness/`): the stock official Python image (`[exec] image`), a sibling container with
no network, a read-only root, no capabilities, no new privileges, user 65534, CPU / memory / pids / wall-time limits, a
size-capped `/work` in memory, nothing of the host mounted. Its input is CodeCop's harness and the snippet (a tar in
environment chunks; env and key files are refused by name). The harness parent is PID 1: it makes itself non-dumpable,
reads and deletes its nonce, starts the child (the only process that runs repository code) in its own process group with
stdout and stderr on `/dev/null`, reads the child's answer from a pipe, compares outputs (`equal.py`: exact first; within
`[equal] rtol`/`atol` is counted the same but always stored and shown as tolerance; `exact_only` turns it off) and prints
one result line with the nonce: numbers, hashes and codes from fixed lists, checked again against a schema. An audit hook in
the child counts network calls, writes outside `/work` and programs started; any network call or outside write refuses the
run (`exec_refused`); the container's own limits enforce them regardless.

**Packages**: before a run, the top-level packages the snippet imports are installed, wheels only (no install script runs),
at the version the repository's requirements, pyproject or lock file states, else the latest, into a cache volume keyed by
package==version and image (`[exec] cache_volume`), so the next scan installs nothing. Only that install container has
network; the run container mounts the cache read-only and has none. A package that cannot be installed this way ends the
finding `exec_could_not_run` / `dependency_missing`.

Settings `[exec]`: `level`, `image`, `runtime` (a stronger container runtime such as `runsc`; hosted runners use their own
sandbox runtime), `cpus` (2), `memory` (4g), `pids` (256), `timeout_s` (300), `max_seconds` (1800) and `max_runs` (200)
per scan (then `budget_reached`), `scratch_size`, `max_input_mb`, `max_result_kb`, `install` (true), `install_timeout_s`,
`install_max_mb` (pip's temporary space), `install_retry_days`, `index_url`, `lift_max_lines` (400), `lift_max_depth` (3);
`[equal]`: `rtol`, `atol`, `exact_only`. Each run appends to `<out>/exec_audit.jsonl`; `<out>/kinds/executions.json` sums
them. `codecop exec doctor | selftest | level`; MCP tool `exec_level` (read only).

Hosted: the scan container never runs repository code. The CLI there asks the runner's Docker filter for the exec
container (label `codecop.isolated=1`, `codecop.exec=1`): the filter forces no network, a read-only root, no capabilities,
user 65534 and the job's limits, and allows only the stock `python` image. The install step (label `codecop.install=1`)
runs only CodeCop's pip program (one requirement, a name and an exact version or none, an https index, a `/cache` target)
on the job's own install network `qj-<job>-pip`, with only its cache volume; a fork pull request's job has no install
network. The cache volume is the job's (removed with it).
