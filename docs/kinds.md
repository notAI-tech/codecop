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
| `sameness` | `kinds.sameness(check, held, compared=, differed=, basis=)`. `check`: `same_rows` (query), `same_matches` (regex, on a corpus), `same_final_state` (transaction, an invariant), `same_output`; `held` True/False/None (not compared); `basis` ≤ 120 chars ("40,000 generated strings, 161 matching"). |
| `runtime` | `{engine, version, settings{name: value}}`: the engine or language runtime and version; `settings` that move the numbers (`fsync: off`, `deadlock_timeout: 200ms`) are printed beside them. |
| `scale` | `{name, unit, points[], at}`: what it was measured at ("input size", "KB", [1..128], 128). |
| `schedule` | `{name: number or short text}`: a concurrent schedule (`sessions`, `operations`, `hot_rows`, `think_ms`, `on_error`, `invariant`). |
| `series[]` | Curves: `[{name, x_unit, y_unit, points[[x, y]]}]` (≤ 8 series, ≤ 64 points): time against input size. The generic page draws a dense table; a custom panel may draw the curve. |
| `inputs` | `{family, typical, observed}` short labels: where the inputs came from. |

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
  `agent_failed`, `budget_reached`, `sandbox_could_not_run`, `needs_production_fact` (not_judged),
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
engine is never offered. Files: `extract.py` (sites per language), `syntax.py` (parser, static check, rewrites, corpus),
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
  `lock_rows`, `timeout_s`, `sample_ms`, `pg_version`, `memory`, `shared_buffers`, `deadlock_timeout`, `catalog`.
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
  deadline; `fetch` options built elsewhere.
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
  `deadline_s` (10), `fix_timeout_s` (3), `hang_runs` (1), `min_gain` (1.3), `child_timeout_s` (600), `max_sites`
  (50000), `max_loop_hops` (3), `rust_workers` (4), `java_pool` (4), `cargo`, `java`. Measurements are cached per shape, runtime version and settings in
  `<out>/kinds/calls-measure.json`. `CODECOP_CONFIG=<file>` reads settings for a repository kept read-only.
- Kotlin is read by text (no Kotlin grammar is installed and discovery has no Kotlin language): clients built inside a
  `fun` (not `by lazy`, not a factory), `HttpRequest.newBuilder` without `.timeout`, `Thread.sleep`/`.execute()` in a
  `suspend fun` outside `withContext(Dispatchers.IO)`; Kotlin sites get no entry-point trace, so their gate is asked.
- Not built: replay of database clients and of library clients that need jars; sync database calls and `std::fs` in
  async code (file reads in async code are not flagged: measured in Python, they gain nothing); virtual threads are set
  aside.

## 10. Heat: how hot the code path is (every kind)

`cli/src/codecop/heat.py`. A kind proves a mechanism in CodeCop's own harness; heat says how often the code runs in production,
so findings are ranked and worded by how much they matter. Every finding gets `heat` (bundle `$defs.heat`): `level` hot
(>= 10,000 calls a day), warm (>= 100), cold (below), unknown; `calls_per_day` or a rough `range`; `confidence`; `source`;
`basis[]` (each source that said something, with its evidence: the console's "why"); `words`; `rank`. A kind does nothing:
`pipeline.run_kind` attaches heat after `verify` and orders the stage file by it; `codecop report` works it out again (facts may
have changed) and numbers each kind's findings in that order. Query findings get heat from their own measured executions;
their order is not changed.

Sources, strongest first (all are recorded):

1. **Yours, explicit**: `[heat.entries]` in codecop.toml: a route (`"POST /api/target/probe"`, path parameters in any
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
