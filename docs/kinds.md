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
| `harm` | `speed` `correctness` `both` `cost` | Absent: `speed`. **cost** = tokens a provider's prompt cache could reuse, paid for again on every call; an estimate from the code's text, shown with its own chip ("Cost (est.)") and never counted as a speed-up or a bug. **correctness** = a wrong result, measured: under concurrency (lost update, duplicate, deadlock, busy error), or a read the client cuts at its row cap with the table's size stated above the cap (dbshape; none while the size is a question). Shown and counted as "Correctness bug", apart from verified fixes. A kind (`Kind.fails_at_scale`) or a rule (`Kind.rule_harm`, picked by the finding's `rule`) may instead show it as **"Fails at scale"**: an error that appears only past a size the sandbox reached, such as a statement the driver refuses past its bind-parameter ceiling; the finding states that size, and it is counted apart from fixes and from correctness bugs (`kinds.fails_at_scale`). It is its own cause: never mix it into a speed-up, never require it to be "fixed". Shown with its own chip. |
| `rule` | str | Optional: the kind's rule that made the finding. A rule's own harm words (`Kind.rule_harm`) come before the kind's. |
| `only_at_scale` | bool | Optional: on a Good practice row, the sub-label "For high throughput" (the fix matters under a high rate); never a harm. A rule in `Kind.throughput_rules` carries it too. |
| `site` | `{file, line, symbol}` | Where the code is. |
| `tables` | list | `[]` unless the kind touches tables (a transaction may name them). |
| `outcome` | `{state, reason, from, evidence, next_step?}` | Build with `kinds.outcome(...)` (§3). |
| `proof` | object | How it was verified (§2). Required for `fixed`; send what you measured for every other state too. |
| `fix` | `{change, before, after, words}` | Optional. `change` a code (`possessive_quantifier`), `before`/`after` short texts (≤ 4000), drawn as a diff; `words` the fix in plain words (alone when no idiom is known for the site). Optional `options`: ranked alternatives `{id, title, why, tradeoffs, fits_when, words, before, after, recommended}` (at most 6, one recommended); `fix` itself is the recommended one. The console shows them as a Fix options panel (each copies as its own hand-off), the hand-off numbers them ("Apply option N"), the API returns them in the finding's detail. |
| `worth` | `{level, why, signal}` | Optional: `high` or `low`, set by a kind that rates it (`Kind.worth(ctx, findings)`, called once heat is known). `low` = real, but likely not worth doing first; `why` says so in plain words. Still a finding, counted in every count; listed after the others (`heat.rank_key`, the report, the console's "N more, lower value" line, the API's order and its `worth` field). Absent or any other value: high. |
| `origin` | object | Optional; filled from the site's trace (`role`, `kind` of the nearest entry point, `entry_points[{kind,name,file,line,hops}]`, `verified`, `loop`). |
| anything else | | Your own fields for your custom panels (`extra=` in `kinds.finding`). Keep them numbers, codes and short labels; never customer strings or rows. |

## 2. The proof unit

`kinds.proof(source=..., measures=[...], same=..., runtime=..., scale=..., schedule=..., series=..., inputs=...)`:

| Field | Meaning |
|---|---|
| `schema_version` | `1` |
| `source` | `sandbox` (sandbox-verified) · `production` (measured in production) · `claimed` (rules or the agent; nothing measured) |
| `measures[]` | `kinds.measure(name, unit, before, after, better="lower"|"higher", of=None, spread_before=(lo, hi), spread_after=(lo, hi), runs=N, verdict=True)`. `ratio` = after / before (None when before is 0). `of`: the whole a count is out of (1,067 of 1,600). `verdict=False`: shown, not judged (tail latency, lock-wait share). Put the measure the verdict rests on **first**: lists show it. |
| `sameness` | `kinds.sameness(check, held, compared=, differed=, basis=, mode=, rtol=, atol=, max_diff=)` (`mode` exact or tolerance; a tolerance is never worded exact). `check`: `same_rows` (query), `same_matches` (regex, on a corpus), `same_final_state` (transaction, an invariant), `same_schema` (migration, the catalog), `same_output`; `held` True/False/None (not compared); `basis` ≤ 120 chars ("40,000 generated strings, 161 matching"). |
| `runtime` | `{engine, version, settings{name: value}}`: the engine or language runtime and version; `settings` that move the numbers (`fsync: off`, `deadlock_timeout: 200ms`) are printed beside them. |
| `scale` | `{name, unit, points[], at}`: what it was measured at ("input size", "KB", [1..128], 128). |
| `schedule` | `{name: number or short text}`: a concurrent schedule (`sessions`, `operations`, `hot_rows`, `think_ms`, `on_error`, `invariant`). |
| `series[]` | Curves: `[{name, x_unit, y_unit, points[[x, y]]}]` (≤ 8 series, ≤ 64 points): time against input size. The generic page draws a dense table; a custom panel may draw the curve. |
| `inputs` | `{family, typical, observed}` short labels: where the inputs came from. |
| `level` | How it was proven: `replay` (CodeCop's own harness calls the library on generated inputs; no line of the repository runs), `snippet`, `function` (later levels). Printed "Proven by: ...". |
| `sized_by` | `{key, typical, max, judged_at, source, ref, question, about}`: the size the proof was judged at and where it came from: `note` (a learning, `ref` its id), `code` (a line, `ref` `file:line`), `default` (a stated default: the finding is "sized by assumption", never high severity, with the open `question`), `catalog` (the real catalog's row count), `profile` (the data profile's row count, when it came from the real catalog or the user; an inferred count is `default`). See section 9c. |

Rules that hold for every kind: nothing is `fixed` unless measured; a fix whose sameness check failed is a trade-off
(`blocked`, `fix_results_differ`), never fixed; a gain inside the spread of the repeated runs is not a gain; no
customer string or row is stored (corpus and schedules are generated).

Query findings get `kind: query`, `harm: speed` and a `proof` built from their own fields (`kinds.query_proof`: best
variant at the largest scale, `read_rows`, `read_bytes`, `duration_ms` not judged, `same_rows`). Their old fields are
untouched; old bundles have no proof and still render.

## 3. States and reasons

The four states are shared: `fixed`, `blocked` (always shown "Problem found, no fix yet"; never write the word
"blocked"), `not_judged` ("Couldn't test"), `nothing_to_gain` ("Nothing to fix", or by its reason: "Already fast",
"Rarely runs", "Too small to matter", "Covered by the same fix", "Already has an index"). Hand-off texts, MCP answers
and the API's `labels` keep the older words ("Needs another fix", "Could not be judged", "Nothing to gain", "Low value
fix"); where this document says one of those, a person sees the new one. A reason is either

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
`query` is the database pipeline). `--parts database` or `--parts code` picks one of the scan's two parts (`scanparts.py`,
one table `KIND_PART`): `database` is what is proven on the database sandbox (`query`, `dbshape`, `transaction`, `dbconn`,
`rls`, `migration`, `scale`, `resultset`, the database hunt and its replica prover), `code` what is proven without it (`regex`,
`calls`, `loop`, `setup`, the general and checklist hunts and the general prover, whose findings sit in the
transaction stage with scenario `general`). `--only/--skip` narrow a part further; the default is both. A `code` scan
builds no sandbox database and no test data. `--plan` shows each part's questions and estimate and, with both, the
budget's split between them (one queue in value order). The report (`findings.json` `parts`) says per part: ran, from an
earlier scan of the same `--out` (kept, never paid again), or not run (nothing looked for). `[kinds.<name>] enabled =
false` in codecop.toml turns a kind off. Each kind writes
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
`[kinds.regex] error_path_ms` (default 50) instead. A fix judged at the default length (text of unknown origin, and request
or file text no note or line sizes) is sized by assumption: `not_judged` / `needs_production_fact` with the open question
and the length from which it matters, never a win and never high severity. Such a finding is shown as a **Possible fix**
(every kind with a size question: results in memory, regex, event-loop stalls): measured, same results, at a size nobody
stated. It is never counted with the proven fixes; its one line says the measured threshold and what is not known
("stalls about 100 ms from about 16K characters; the real size is not known"), and answering the size question
(`codecop learn expect`) makes the next scan call it proven or too small to matter. Content shipped in the repository
(a file under `content/` that reads MDX, or whose pattern looks for a JSX component tag) is not outside text and is set
aside. One finding per pattern: the same pattern in several places is one finding with its places (`regex.sites`). A
saving is never carried past the largest length measured, a search that restarts at every position is titled "search
restart", and a loop of patterns is one alternation only when the loop is a yes/no test (nothing reads the word or the
match).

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
- `row_lock_order` (`rows_order.py`): an upsert of many rows in one transaction, in the caller's list order (a multi-row
  VALUES, `unnest`, one upsert per item of a loop). Sessions draw `list_size` keys (10 by default: many, never one) from
  `lock_rows_many` (100) hot rows, in random order before the fix and sorted with it; deadlocks counted, every transaction must
  commit once (retried). One `UPDATE / DELETE ... WHERE key IN (<list>)` / `= ANY(<array>)` is not a candidate: PostgreSQL
  locks its rows in the plan's order (an index scan sorts the keys), and the sandbox's deadlocks on that form came from
  small seq-scanned copies, not production plans (counted as `row_lock_order.one_statement_plan_order`). Not a candidate
  either when a lock is taken first (FOR UPDATE on a lease or parent row, an advisory lock, a lease claimed by
  compare-and-set; in the function, or by every caller found by name before it calls), or when a value the statement is
  sent with was sorted before it (in the function, or by the repository function that returned it). `lock_order` drops a
  transaction the same way when the lock comes before its first update, and two updates sent with the same arguments
  (one row, not two).
- `check_then_insert` (`check_insert.py`, PostgreSQL): in one function a keyed read with no lock, the code testing what
  it found, then an INSERT into the same table writing every column the read compares with a value. Not a candidate
  when a unique index or the primary key covers those columns (or some of them and other columns the insert writes; a
  partial unique index only when the inserted row meets its condition),
  the code catches a unique violation after the insert, a lock (FOR UPDATE, an advisory lock, LOCK TABLE) is taken
  before the insert, the block is serializable or repeatable read, or the read is a count. An upsert (ON CONFLICT DO
  NOTHING, get_or_create) is safe only when a unique key covers the checked columns (its own conflict target counts; a
  key whose other columns the insert may write as NULL does not: NULLs never conflict); Prisma's upsert always is.
  Sessions draw one of `hot_rows` fresh keys each round, run the repository's read and, finding nothing, its insert
  `check_gap_ms` later; duplicates are rows per key beyond one that the read's own conditions select. Two fixes are
  measured and both shown, neither chosen: a unique index on the key (partial on the read's conditions) with
  `ON CONFLICT DO NOTHING`, a schema decision; an advisory lock on the key before the read, in one transaction.
- `next_number` (`next_number.py`, PostgreSQL): "last number + 1". A read of the highest value of a column (`max(..)`,
  or `ORDER BY <col> DESC LIMIT 1`) whose function adds one, and the column written: by a write of the table in the
  same function, or the function's result assigned to the column where the table is written; or a BEFORE INSERT
  trigger that sets the column from `SELECT max(..) + 1 INTO v`. Not a candidate when an advisory lock, LOCK TABLE, a
  sequence, or a row lock on another table (a counter) is taken, the code retries the unique error in a loop, or the
  column has neither a unique key nor a name that says it is a number. A FOR UPDATE on the last-number read itself is no
  guard: two creates lock the same last row in turn and compute the same number, and the first create has no row to
  lock. A Django helper handed the model and the field (`model.objects...order_by(f"-{field}").first()` + 1) is read
  through each call that names a model. Sessions create rows at once (the repository's
  read or trigger, `check_gap_ms` to the write); failed creates (unique errors) and rows sharing a number are counted
  (`failed_writes`). Two fixes measured, neither chosen: a sequence, and a counter row raised and read in one
  statement. Creates that fail with one session are a replay the read cannot see, not judged.
- `next_number_cliff`: the same code past a size, no concurrency: a text column read in text order (the first number
  with one more digit sorts below the last one), or SQL `lpad(n, w)` that cuts a longer number. The table is seeded up
  to the cliff (at most `cliff_rows` rows), then `cliff_creates` creates run one at a time; the fix is a sequence
  started past the highest number (and an `lpad` that keeps longer numbers whole). Harm `correctness` for now.
- `act_without_claim` (`claim.py`, PostgreSQL, SQLite, MongoDB): the one-row form of `poll_then_mark`. A function assigns
  a variable from a one-row keyed read (on that line, or through the helper function holding the read), tests its status
  field against literals, then, in the function or in the one function of the file it hands the variable to, acts (a
  send, a notification, a charge, a transfer, an outbound call) and writes the status only after. Not a candidate when a
  conditional update or findAndModify, a lock or a status write comes before the act, or the act carries an idempotency
  key. `claim_sessions` sessions (2) work the same `claim_rounds` items (10), the second `second_ms` (100) after the
  first; the act is a `send_ms` (200) pause. Counted: items acted on more than once. The fix claims first (a conditional
  `UPDATE ... WHERE id = :id AND status NOT IN (...)`, or findAndModify with the status in the query) and acts only when it changed the
  row. The real send time and whether a second request comes are assumptions the finding states. MongoDB runs on the
  engine's sandbox, one mongosh session per CodeCop session.
- `check_then_debit` (`checked_debit.py`, PostgreSQL): a keyed read of a value with no lock, a line testing what it read
  (compared, or handed to a check), then an UPDATE of the same table `SET x = x - <value>` whose WHERE does not test x.
  Not a candidate when a lock or a strict isolation comes first or the table checks the column (`CHECK (x >= 0)`). Each
  row starts at one debit; sessions read a fresh row's value by its key each round and, when it covers the debit (the
  application's check, modelled as `x >= amount`), run the repository's write `check_gap_ms` later. Counted
  (`over_limit`): debits past each row's value. Two fixes measured: the guard in the write (`AND x >= amount`, no row
  changed meaning not enough) and the row locked before the read.
- `read_modify_write` also reads objects loaded elsewhere: a Python ORM object that is an annotated parameter or reached
  through a loaded object's relationship (`for item in order.items: item.product.stock -= n`), changed from its own
  value and saved there; an UPDATE keyed by an object's id writing a value computed from that object's own field
  (through locals) when the function does not read it. Skipped when a caller takes a lock or a strict isolation, or
  nothing calls it. ORM candidates run the load and the save the ORM sends, by the row's key. A read inside a callback
  handed to a transaction helper that sets RepeatableRead or Serializable is already safe.
- **Verify** (`plan.py`, `bind.py`, `scenarios.py`, `schedule.py`, `measure.py`): the statements are bound to generated
  rows (`statements: extracted`; placeholders mapped to the columns they are compared with, every candidate row made to
  satisfy the filters) or modelled on the same tables (`statements: modelled`, with why). N sessions run them before and
  with the fix (PostgreSQL in a labelled container, fsync off and printed; SQLite in-process), runs interleaved, the
  worker curve at 1, 2 and N for scenarios that need two workers. Verdicts rest on counts and throughput ratios beyond the
  spread (`min_gain`); tail latencies and lock-wait shares are `verdict: False`. A call inside a transaction rests on
  `lock_hold_ms` (the lock held per transaction, beyond the spread) with `lock_wait_ms` before the fix above 2 ms (someone
  waited for it; else `transaction.not_reproduced`): its throughput gain followed the machine's load; a fix measured
  slower beyond the spread is still no win. `same_final_state`: the fix keeps the
  invariant a serial run keeps (or the same final rows per seed). A count that shows the problem in some runs before
  the fix and not in every one is not judged (`transaction.not_repeated`): runs of the fix that show none may only have
  drawn the quiet ones. A correctness fix that is slower on the same work is
  `transaction.fix_costs_throughput` (a trade-off), except on SQLite, whose throughput follows its busy handler and the machine's load.
- **Extra fields**: `scenario`, `engine`, `tables`, `shape{form, begin_line, end_line, steps[]}`, `lanes{before, after}`
  (measured segments run/wait/call/error/dup), `workers{measure, points[{n, before, after}], production}`, `invariant`,
  `assumptions[]`, `tradeoff`, `statements`, `production` (the sampled watch's counts when `db_locks.json` was pulled).
- **Settings** `[kinds.transaction]`: `sandbox`, `max_scenarios`, `runs`, `sessions`, `poll_sessions`, `operations`,
  `think_ms`, `call_ms`, `work_ms`, `hot_rows`, `check_gap_ms`, `items`, `batch`, `workers`, `min_gain`, `parents`, `children`,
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
| `calls_in_loop` (Python: an awaited call of an httpx / aiohttp client, a sync session call, or an OpenAI / Anthropic SDK call per item of a loop; an embeddings call per text, where the API takes a list; TS/JS: `await fetch` / `await axios.<verb>` per item, and the other HTTP libraries, HTTP instances and SDK clients below; Go: a blocking `net/http` or resty call per item) | speed | `loop_wall_ms` (`loop_items` calls one after another against at most `loop_bound` in flight, or one batched embeddings call), `requests_sent` (verdict for a batch), `peak_in_flight` and `connections_opened` shown | the time ratio clears `min_gain` with disjoint spreads, the answers hashed in item order are the same; judged at the item count of a note, the code (`range(N)`, `xs[:N]`), else a default ("sized by assumption", with from how many items it matters) |
| `no_timeout` (`requests` and `urlopen` without `timeout`; Go `http.Get`/`DefaultClient`/`http.Client{}` without `Timeout`; Node `fetch` without `signal`, `http.request` without `timeout`, `axios.<verb>` without `timeout`; Rust `reqwest::get` and a `reqwest::Client` without `.timeout`/`.read_timeout`; Java `HttpRequest.newBuilder` without `.timeout`, `openConnection` without `setReadTimeout`; OkHttp is not flagged: its defaults are 10 s) | correctness (worded "Can hang: no timeout") | `returned_by_deadline` against the never-answering listener, `seconds_until_return` shown | as written still waiting at `deadline_s`, with `fix_timeout_s` the call returns an error within it |

- **Gate.** Reuse only matters when the call repeats; a stall only matters when the loop is shared. The code shows it
  when the site is in a per-item loop (same function, or a caller's loop at most `max_loop_hops` calls up that is not in
  a script), or reached from an HTTP, consumer, job, workflow or activity entry point. Otherwise one agent question per
  site (`items_per_call` 6), answered with a `path:line` that must exist; unanswered stays `not_asked` /
  `agent_no_answer` (could not be judged) with the measured proof attached; "runs once" / "nothing else on the loop"
  cited ends `nothing_to_gain` (`calls.runs_once`, `calls.loop_not_shared`).
- **Severity** follows the time one run loses, never the scenario: a client per call or a stall is high from 100 ms, medium
  from 20 ms, else low (a stall whose duration is a stated stand-in is never high). A call without a timeout loses no measured
  time: medium, and low when the runtime gives up by itself. Node's `fetch` does (undici's documented defaults: 300 s without
  response headers, 300 s between body chunks), so its finding says where the harness stopped watching, not "forever".
- **Set aside** (counted in `<out>/kinds/calls-rules.json`): tests, scripts, migrations, examples, tools and CLI paths;
  code reached only from a command-line entry (see "Tool-shaped paths" below for what is no longer set aside); browser code (front-end trees, `'use client'`); clients built at module
  level, on `self`/a struct, in a module global, behind a guard, in a start-up or cached function, returned by a factory,
  built with per-call cookies, auth, certificates or proxies, built only on a cache miss, Node agents built not to reuse
  on purpose (`keepAlive: false`, `maxCachedSessions: 0`); JS/TS without a traced server entry or a server path (a
  front-end `src/lib/apis/` client is not a server); retry, poll and pagination loops, and a loop whose
  every turn that does not fail leaves it (a `return` or `break` on the success path: a failover over endpoints, not one
  turn per item); a call without a timeout whose wait the caller bounds (a `withTimeout`-style wrapper or a
  `Promise.race` against a timer around the call or its function, `asyncio.wait_for` around the thread it runs in);
  blocking calls inside a
  lambda or nested sync function (`run_in_executor`, `to_thread`); `sleep(0)`; calls passing `**kwargs`; a process-wide
  `socket.setdefaulttimeout`; Go clients whose transport has a response-header timeout or whose file sets a context
  deadline; `fetch` options built elsewhere; client code by file and framework (`kinds/clientcode.py`: built or bundled
  output, static files under public/ and the like, ignore-file paths, react-native or expo packages, even under a server
  directory); development tools by path (`dev-proxy/`, `dev_server/`, `local-dev/`).
- **Tool-shaped paths** (`rules.one_off_path`, `rules.set_aside`; shared by the loop and setup kinds). A directory only
  named like tooling (`tools`, `scripts`, `cli`, `bin`, `dev`, `hack`) is not one-off for code that a route, an MCP tool, a
  consumer, a job, a workflow or an activity reaches (traced without a guess, the entry not itself sample code), nor,
  traced or not, when it sits inside a directory of request code (`routes/tools/`, `api/scripts/`; `request_tools`). Build
  scripts, migrations, seeds, examples, demos, benchmarks, docs and tests stay set aside whatever reaches them. A role of
  `script` or `tooling` that discovery gave from what reaches the code (only programs under an examples or scripts
  directory) in a file whose own path says nothing is not a set-aside by itself: sample programs show one way to call
  library code, not how it runs, so they are not counted as its entries; a program of the repository's own (`pkg/cli.py`,
  `__main__`) still makes it "reached only from a program's start". That last set-aside does not apply when the program's
  start serves in a loop in its own code (`while True`, reading stdin line by line, `serve_forever`, a listener,
  `setInterval`): a server written by hand (`rules.long_running`).
- **Reached through a helper** (`syncinasync.hop_sites`; Python and Node; scenario `blocking_in_async`): a sleep, a child
  process or a synchronous HTTP call that an `async` function reaches through synchronous functions of the repository
  (the rules of section 9c, "Blocking work that is not a codec"). One finding per file and blocking line (or per class
  whose methods block), with the calls on the way in `calls.reached`. Replayed like the direct call. A sleep of a literal
  length is its own duration and takes the measured verdict; any other, here or written in the async function itself, is
  replayed at the stated `call_ms`, so where the gate holds (the code or the agent shows the loop is shared) it ends
  `good_practice` (not judged; shown as "Good practice": same results and the loop free when fixed, the right way to
  write it at any duration), never fixed, never a possible fix, no size question. With no gate it is `not_asked`.
- **A client the tables do not list** (`unlisted.py`, Python; scenario `client_per_call`): recognised by shape, not by
  name: built in a function and not kept (the client set-asides above), its class imported from a third-party package,
  opened on a place (an argument that is a path, a directory, a URL, a host or a model name), and that argument not made
  from the function's parameters or locals (the same place every call). No stand-in exists, so it ends
  `calls.no_stand_in`, on the Flagged list ("Noticed") when the code shows the function repeating (an entry point, or a
  long-running program's start that reaches it), never measured.
- **A sync client inside `async def`** (`syncinasync.py`, Python; scenario `blocking_in_async`): a method of an LLM SDK's
  sync client (`OpenAI()`, `AzureOpenAI()`, `Anthropic()`, also through a wrapper that is handed it), a verb of a
  `requests.Session` or `httpx.Client` held on `self`, at module level or as a typed parameter, a boto3 client's service
  call. Replayed as the blocking HTTP call the client makes inside (said in the proof's settings); the call's duration is a
  stated stand-in, so the finding is never high. A call handed to a thread (`asyncio.to_thread(client.x, ...)`) is not a site.
  A call `self.m()` where `m` is abstract in the class (`@abstractmethod`, or a body that only raises `NotImplementedError`)
  is followed to the implementations in its subclasses when they are few (`[discover.origins] max_abstract_overrides`, 4);
  the gate takes an entry point as reaching the site through one such hop and names it ("through one of N implementations").
- **A call per item on an SDK object** (`sdkloop.py`, Python): `for id in ids: self.api.get_thing(id)`, where the object is
  built with a class imported from a package (not the standard library, the repository, a database, cache or queue driver,
  or an HTTP or LLM library the rules above replay) whose name says client (`...Client`, `...Api`, `...SDK`) or whose
  arguments carry an API's settings (a URL, a key, a token, a region). It is read on `self` (in the class that builds it
  and the classes derived from it, in any file), at module level or in a local. Never measured and never a win:
  `calls.independence_not_shown_flag_only` (Flagged, "Noticed") with the loop, the call and where the items come from.
- **One call away** (`onehop.py`, Python): a loop whose body calls a function or method of the repository that itself makes
  an outbound call (an HTTP verb, an SDK method, a Google API request or a client call handed to a thread) is a
  `calls_in_loop` site, measured like a direct one when its library has a stand-in; a helper that opens a mail or
  file-transfer connection (`imaplib` / `aioimaplib`, `smtplib` / `aiosmtplib`, `poplib`, `ftplib`: built there, or obtained
  from a same-file function whose return annotation names one and closed again in the helper) is a `client_per_call` site.
  An IMAP or SMTP connection is measured: the standard library's `imaplib` / `smtplib` against the stand-in's mail server
  (log in, select and one fetch per item, or one message per item; a connection per item against one connection, at
  `rtt_ms`, the fetched bodies or the server's replies hashed in item order). There is no TLS, so the saving is a lower
  bound. POP3 and FTP have no stand-in (`calls.no_stand_in`). A `calls.no_stand_in` finding that runs once per item of a
  loop is on the Flagged list (Noticed) with the loop as its evidence. Exactly one call is followed and the finding names
  the helper and the line. The helper is tied by name: same file or imported, a method of the same class, or the one
  helper of that name in the repository when the name is not a built-in type's method or a generic one; test files are
  never helpers; an async helper that is not awaited where it is called is gathered or handed on, not a site.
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
- **Calls in a loop, through the client object** (a module per language: `inloop_node.py`, `inloop_go.py`, `inloop_py.py`).
  *Node*: `got`, `ky`, `node-fetch` / `cross-fetch`, undici (`fetch`, `request`), `superagent`, `ofetch`, called directly, as
  `<lib>.<verb>`, or with a chain on the call (`await got(url).json()`); an **HTTP instance** made by the library's own factory
  (`got.extend`, `ky.create`, `axios.create`, `superagent.agent`, `ofetch.create`, undici's `new Pool / Client / Agent`) kept in a
  variable, a module constant or a `this.` field, or a parameter or field typed as one (`AxiosInstance`, `Got`, `KyInstance`). HTTP
  reads are replayed with Node's own `fetch` (the proof is the waiting one after another, the same for every library). An **SDK
  client** is an object built with `new C(...)` (or typed `C`) where `C` comes from a package (not a file of the repository, a
  Node built-in, or a database, cache, queue or browser driver) and its name says client (`...Client`, `...Api`, `...SDK`) or
  its options carry an API's settings (a key, a base URL, an endpoint, a region, a token): any method awaited on it per item is
  a site, never measured (whether it writes and what the service takes at once is not in the code): Flagged,
  `calls.independence_not_shown_flag_only`. *Go*: `http.Get/Head/Post/PostForm`, `http.DefaultClient.<verb>`, `x.Do(req)` where
  `req` comes from `http.NewRequest[WithContext]` in the same function (whatever `x`'s type: a wrapper or an interface), `x.Get(...)`
  where `x` is declared an `http.Client` in the file, and resty request chains (`x.R()...Get(...)`; replayed as net/http, which
  resty wraps); a range or counted `for` is per item, a bare or condition-only `for` is a retry, poll or pagination loop; a call
  inside a `go func` or a function literal is already concurrent (not a site); `return` / `break` inside `if err != nil` is the
  error path, not a loop that stops at a result. Replayed by the Go harness: one after another against a semaphore of
  `loop_bound` on one client. *Python*: a client that arrives typed rather than built where it is used: a parameter
  (`client: httpx.AsyncClient`, also `Optional[...]`, `X | None`, a quoted annotation), a class attribute annotation, or
  `self.x = <typed parameter>` in `__init__`. Module-level `requests.<verb>` in a loop stays the `client_per_call` shape.
- **Timeout not visible** (`calls.timeout_not_visible`, not judged, a risk flag): a Go `http.Client{}` without `Timeout` whose
  transport is built by a dependency's package, passed in by the caller or read from a field (`transport.py`, following a
  wrapping RoundTripper's `underlying`/`next`/`base` field): its timeouts are not in the code read, so it is never a verified hang.
- **One finding per function**: sites of the same scenario in the same function with the same outcome are one finding,
  the sites listed in `calls.sites`. A client per call whose measured saving per call is under `[blockers]
  negligible_saved_ms` is a Low value fix (`negligible_gain`). So is one client built per call (not per item of a loop)
  whose saving without the simulated round trip (the loopback runs) is under `client_matters_ms`: one connection set-up
  per call, and the rest of the figure is the round trip CodeCop simulates, not the upstream's. A client that only sends
  requests to a URL the function is given (no base URL; the URL parameter, parsed or rebuilt without text of the code) is
  set aside: each call may go to another host. A call without a timeout is a guard, never Fixed and never above low: the
  harness watched it wait, nothing was lost in the measurement. It is `calls.no_timeout_flag_only` (not judged, Flagged
  as a risk), or `calls.own_limit_flag_only` where the runtime gives up by itself after a documented limit; one finding
  per library and repository with its sites listed (`calls.sites`: file, line, function). Not reported at all: a `fetch`
  that is a parameter or a local of the file, `fetch(new URL(..., import.meta.url))` (a file shipped with the code), a
  browser source (a relative URL given to fetch, the page, storage, `keepalive`; an editor plugin or a browser
  extension; a standalone or minified bundle), and a function whose callers, followed by name up to two calls, all bound
  the wait (a `Promise.race` against a timer, a timeout wrapper, `Effect.timeout`). Where the body is a file or a stream
  the fix bounds the wait for the headers, never the whole transfer. A client whose options come from the function's
  parameters, its locals or the object's state, and a database engine built and disposed in the same function, are built
  per call on purpose: no shared client is offered.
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
  `calls.has_default_timeout`; no gain beyond the spread is `already_cheap_measured` (Nothing to gain: no problem was measured).
- **Verdicts do not move with machine load**: they rest on counts (connections, handshakes), the mechanism (stalls
  `handlers/2` times shorter, a call returning by the deadline) and time ratios beyond the measured spread at a simulated
  round trip; a test runs them beside a CPU burner on every core.
- **Extra fields** (`calls`): `scenario`, `call`, `runtime`, `runtime_label`, `function`, `gate{basis, by, evidence}`,
  `conns`, `handshakes`, `per_call`, `stall`, `wall`, `timeline{before, after: spans, stalls}`, `deadline_s`,
  `fix_timeout_s`, `before`, `after`, `not_replayed`. The console draws connections per call,
  the event-loop timeline with its stall, and the deadline timeline.
- **Settings** `[kinds.calls]`: `python`, `node`, `go`, `provision` (true), `calls` (20), `runs` (5), `rtt_ms` (20),
  `loopback_runs` (3), `tls` (true), `handlers` (20), `call_ms` (50), `heartbeat_ms` (5), `block_runs` (3),
  `deadline_s` (10), `fix_timeout_s` (3), `hang_runs` (1), `min_gain` (1.3), `client_matters_ms` (10), `loop_items` (20), `loop_bound` (8), `loop_runs` (3),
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
bun's `pgdriver`, GORM `gorm.Open` in a file with the PostgreSQL driver, node-postgres `Pool` / `Client`, postgres.js, Prisma, the ClickHouse JS client; Java and Rust below) and
reads the call's own options; the repository (code, SQL, YAML, TOML, JSON, `.prisma`; never `.env` files) is searched for `statement_timeout`
(or a driver's own: asyncpg `command_timeout`, node-postgres `query_timeout`), `lock_timeout`,
`idle_in_transaction_session_timeout` and ClickHouse `max_execution_time`; where each was found (up to 5 places) is kept
on each site as `repo_settings`.

| Scenario | Harm | Outcome |
|---|---|---|
| `no_statement_timeout` (a PostgreSQL client, no statement timeout anywhere) | correctness ("Can hang") | Could not be judged, `dbconn.no_statement_timeout`, `from: claimed`, the missing settings listed |
| `no_max_execution_time` (ClickHouse; a client `request_timeout` gives up, the server goes on) | correctness | Could not be judged, `dbconn.no_max_execution_time` |
| `unbounded_pool` (Go `database/sql`, or GORM over it, without `SetMaxOpenConns` in its file) | correctness | Could not be judged, `dbconn.unbounded_pool` |
| `no_pool_wait_timeout` (a pool that waits for a free connection with no time limit: deadpool built without `wait_timeout` / `timeouts`, HikariCP with `connectionTimeout` 0) | correctness | Could not be judged, `dbconn.no_pool_wait_timeout` |
| `connection_per_task` (SQLAlchemy `NullPool` in a file with tasks or routes; a driver `connect` inside a function on a request or job path; Java `DriverManager.getConnection` or a `HikariDataSource` built in a method, Rust `PgConnection::connect`, `tokio_postgres::connect` or a pool built in a function, on a request or job path) | speed | measured: `SELECT 1` on a new connection each time against one reused connection (`calls` 40, `runs` 5) in the transaction kind's PostgreSQL sandbox, trust auth on loopback (a lower bound: production adds TLS, a password exchange and the network); `verified` when every run's per-call time is beyond the other side's spread by `min_gain` |

The first four are risk findings: nothing is measured, they are never wins and never "Problem found, no fix yet" (that
state needs a measured problem: `kinds.outcome` refuses `blocked` from a claim). Set aside: tests and test support,
scripts, migrations, command-line tools, and a connection opened and closed in the same function (a health check of
another database). SQLite's busy timeout and WAL are the transaction kind's (`sqlite_no_wal_timeout`). Settings
`[kinds.dbconn]`: `calls`, `runs`, `min_gain`, `max_sites`, `max_call_lines`.

**Java** (`java.py`, tree-sitter and Spring's configuration files): `new HikariDataSource(...)`, `DriverManager.getConnection(...)`,
and a `spring.datasource.url` (or `jdbc-url` / `jdbcUrl`) of PostgreSQL or ClickHouse in an `application*` / `bootstrap*`
properties or YAML file (a URL taken from the environment counts when the build files name one JDBC driver). The engine is
the call's own URL, else the file's driver, else the build's (pom.xml, build.gradle) when it names one. HikariCP is bounded by
default (10 connections, 30 s wait): its pool is no finding unless `connectionTimeout` is 0. A statement bound in Java's words
counts as the repository's timeout: `setQueryTimeout`, `socketTimeout`, a JPA `query.timeout`, a Spring transaction
`default-timeout`, MyBatis `defaultStatementTimeout` (searched in `.java`, `.kt`, `.properties`, `.xml`, YAML and Gradle files).
A connection per task: `DriverManager.getConnection` in a method (not a bean, `main`, or a set-up, migration or health-check
method), or a pool built in a method that neither returns it, keeps it on the object nor guards it. Users, passwords and the
arguments after a JDBC URL are cut out of what is kept. **Rust** (`rust.py`, tree-sitter): sqlx `PgPoolOptions::new()...` /
`PgPool::connect*` / `Pool::<Postgres>::connect*`, `PgConnection::connect*`, `tokio_postgres::connect`, `postgres::Client::connect`,
deadpool (`Pool::builder(manager)`, `config.create_pool(...)`), bb8 (`Pool::builder()` with a PostgreSQL manager). sqlx and
bb8 are bounded by default (10 connections, 30 s wait); deadpool sets no timeout unless told to. A constructor in a function
that is not a constructor, a start-up function or a factory (the calls kind's Rust rules), nor a migration or health check, is
built per call; `#[cfg(test)]` modules are skipped. The measured proof is the kind's own (a new connection per statement
against one reused, in the PostgreSQL sandbox): the cost of the connection, not of the driver. Not read: MySQL and other
engines, Kotlin sources, c3p0 / DBCP / Tomcat pools, R2DBC, diesel's own `PgConnection::establish`, r2d2.

**Django** (`django.py`): a settings module (not a test one) that assigns `DATABASES = {...}` for PostgreSQL (the ENGINE, a
`postgres://` URL default of `env.db(..)` / `dj_database_url`, or a URL from the environment when the requirements name
psycopg) is a `connection_per_task` site: Django connects and closes on every request unless `CONN_MAX_AGE` (or, from 5.1,
`"pool"` in `OPTIONS`) is set. Not a site when `CONN_MAX_AGE` / `conn_max_age=` or a pooling backend package appears in the
code or config, or a pooler (PgBouncer, PgCat, Odyssey, Supavisor, a `pooler.` host, port 6432) in a config or compose file
(never `.env`); SQLite, MySQL and others are not sites. Same measurement and words; the fix is the setting. The site raises
only `connection_per_task` (no statement-timeout risk from settings alone).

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
| `count` distinct / tally | `result_use` `distinct` (`new Set(rows.map(r => r.x)).size`, `len({r.x for r in rows})`, a Prisma `distinct: [x]` read only counted) or `tally` (a loop, `forEach`, `reduce`, `sum(...)` or `Counter(...)` that only adds 1 or a column per row to counters or maps keyed by columns, `if (r.c)` / `if (r.s === "x")` allowed), as the rows' only use (`discover/reductions.py`); a page walk is the whole walk; `const [a, { data: b }] = await Promise.all([...])` followed per element | the code's reduction replayed on the statement's rows against `SELECT DISTINCT` / `GROUP BY` over the union of the keys (`shapes/reduce.py`): the same numbers (integers exactly, other numbers within 1e-9, said), rows and bytes sent, reads and time; the fix words name the client's form (Prisma `groupBy` / `$queryRaw`, Drizzle `countDistinct` / `groupBy`, a database function with `.rpc()` on Supabase) | fixed when the client caps the read (Supabase `max_rows`): above the cap `aggregate_client_cap_cuts_answer` with both numbers, or `aggregate_cap_needs_rows_per_key` when the rows were made to match one key |
| `substring` | `ILIKE` / `LIKE` / `lower(col) LIKE` with a leading wildcard, in statement text or in the code (SQLAlchemy `.ilike(f"%..")`, Django `__icontains`, Prisma `contains`, Drizzle `ilike`, `'%' \|\| $1 \|\| '%'`, `"%" + q + "%"`) | a trigram GIN index (`CREATE EXTENSION pg_trgm`): the same rows for a rare needle from the column, fewer pages; the insert side (rows into a copy with the table's indexes, with the index, plus the pending-list flush) over `trigram_max_insert_ratio` is `trigram_costs_inserts` | SQLite, ClickHouse (flagged; ClickHouse's ngram skip index is the scenarios' rule) |
| `substring` not LIKE | `instr(col, x) > 0`, `strpos(col, x) > 0`, `position(x IN col) > 0`, `col GLOB '*x*'` (a GLOB parameter built with a leading `*` in the code) | none: no index on the column answers these; the flag says so, gives the fix in words (LIKE with a trigram index on PostgreSQL, or a table that records the reference) and asks the user's agent (a check) | measured or fixed on any engine. Not a site: a search over a subquery capped by its own LIMIT (also for LIKE) |
| `fulltext` | `to_tsvector(<cfg>, <expr>) @@ ...` in statement text or code (same-file constants put into `${NAME}`), whose expression, normalised (whitespace, casts, qualifiers, `coalesce(x, '')`), matches no GIN index expression found by the text search of the repository or in the table definition, and no stored `tsvector` column's expression | when the expression can be indexed (a config, immutable functions, no subquery, no parameter): `CREATE INDEX ... USING gin (to_tsvector(<cfg>, <expr>))`, a rare word of the column, the same rows, fewer pages; the insert side as for trigram. Otherwise flagged with the query's and the nearest index's expressions and a check; one arm of an OR whose other arms have indexes is said | fixed when it is one arm of an OR (`fulltext_or_other_arms`) |
| `together` | two or more one-table SELECTs on one path (a function, and the functions it calls directly, ordered by the call's line) with the same WHERE and the same values (a callee's parameters put back to the call's arguments, one assignment in the caller) that differ only in the columns, or counts that differ only in a FILTER or a literal condition; reads in an early-return branch, or in a block opened after the first read (a fallback), are another path; PostgreSQL only | the reads as written against one statement (`SELECT a, b, c`; `count(*) FILTER (WHERE ...)` per count) on the most common filter value: the same values per original, round trips N -> 1, pages and server time (loopback: a lower bound) | fixed off every request (middleware: reached at hop 0 from `together_every_request_routes` routes), a per-item loop or a schedule (a Low value fix); any verdict when an INSERT, DELETE, an UPDATE of a later read's column, or a call that writes the table lies between the reads (the group is split there; nothing left: `together_write_between`) |
| `keyset` | `ORDER BY ... LIMIT ... OFFSET` on plain columns in one direction, a unique tiebreaker (the primary key, added when missing) | both forms on an index (the tenant's key, then the order): the same rows at `keyset_depths` of the filtered rows, fewer pages at the deepest; a walk over every page (a chunk loop in a caller) as the whole walk. A chunk-loop walk with no ORDER BY: ordered by the primary key, the whole walk compared as a set of rows | fixed when the OFFSET comes from a request path's caller: `keyset_page_number_api`; any verdict when the walking loop also writes the paged table (not judged) |
| `bulkwrite` | `DELETE` / `UPDATE` without LIMIT over a range (retention), or an equality on a parent key of a table that grows per parent (events, history, scores, spans, ...) | `bulk_share` of the table made to match; the single statement against the same work in `bulk_batch`-row key ranges: the same final state (hash), the longest single statement at most half, WAL and total time kept | fixed under `bulk_min_ms`: `bulk_write_short` |
| `capped` | a Supabase (PostgREST) read the client cuts at `max_rows` (the `capped at max_rows N` note) whose code asks for no fewer rows: no `.range()` / `.limit()` at or under the cap, no `.single()`, `.maybeSingle()` or `head: true`; not a page walk, not rows only counted or reduced (the `count` rule's), not an equality on a unique key, not a table every insert of which is one row from a request | `count(*)` of the statement as the client sends it and without the cap: the rows the code gets against the rows that match. One finding per table, its reads listed (`places`). The query finding of such a read is not "already cheap": `needs_production_fact` with `client_cap` | fixed: the fix changes the answer on purpose. Cap not reached: `client_cap_not_reached`, no finding. Above it: `client_cap_needs_table_size` (not judged, the size check), then with a stated size `client_cap_cuts_rows` (a problem found) or `client_cap_table_within` |
| `capped` job | a capped read (either source above) on a repeated path: a `sweep` on a schedule the code declares (heat's schedule, or a pg_cron job that posts to a Supabase edge function, directly or through a SQL function) whose rows the function works one by one, with no filter on a value of the run and no write that takes rows out of its filter; or a `cursor` sync pull that reads past a cursor it is given and hands back a cursor from the clock, not from the rows it read. Not a site: a page or a component that polls a list | the read run `job_runs` times (10) over the sandbox's rows, in a transaction rolled back with triggers off; the cursor form changes `job_arrivals` rows (10) between runs past the clock (the clock: the table's latest value). Rows never processed (in their current version), rows read twice; then the fix's form the same way (pages in key order to a short page; the cursor from the last row read). Its own finding per table | as `capped`: the size question until a size is stated, then a problem found; never fixed |
| `tenancy` | the owner's rule first: per account column (a reference named like a tenant, organization, workspace, household, or an owner where each user's rows are their own) whose tables' statements mostly filter by it (directly, by a join, or through a parent row that carries it), one question (`tenancy_rule_proposed`, a `scope` check) listing the optional scopes, the set-aside paths (scripts, migrations, admin paths, a staff or role branch, time or status sweeps, public pages and webhooks, jobs that do not serve one account) and the statements that would break it. A yes is a `decision` learning whose value holds the rule; a no is never asked again. After a yes: a statement on a must-filter table without the column on a path not set aside (`lacks`), a lookup by the other columns of a unique key that includes it (`subset`), a write by an id the request gives in a function that holds the account (`by_id_write`), a unique key without it holding a value copied from a parent whose key is per account (`key`) | the statement bound as account A's request (another account's row, or a shared name), rows of other accounts counted; then with the column added (and, for `key`, in the key too): 0, and account A's own requests return the same rows | before the owner's yes: a finding. Reads by id alone (an ownership test usually follows), lookups by a secret or external key, filters built in a variable or a helper, a function that holds the account by a parameter is not set aside as a job. Never fixed: the fix changes the answer on purpose (`tenancy_other_account_rows`, a problem found) |

Settings `[shapes]` in codecop.toml (`enabled`, and every key of `shapes.DEFAULTS`).

## 9c. The loop kind (event-loop stalls: body-sized work on a shared loop)

`cli/src/codecop/kinds/loop/`. A finding is a library call that decodes, parses, serialises, hashes or compresses what a
request carries (`codecs.py`: base64 and hex, `json`, `hashlib`/`hmac`, `zlib`/`gzip`/`bz2`/`lzma`, `csv`, `yaml.safe_load`,
`xml.etree`, pydantic `model_validate[_json]` and `TypeAdapter.validate_*`, `bcrypt` and a passlib bcrypt context) inside an
`async def`, where it stops the event loop for every other request. Proof level `replay`: CodeCop's child
(`run_codec.py`) calls the same library on generated payloads (`payloads.py`, seeded); no line of the repository runs and no
string of it is an input (a pydantic body is a stand-in model of the same size, said in the proof). Heavy libraries (Pillow,
pypdf, BeautifulSoup, pandas, tiktoken, openpyxl) are listed and end `loop.heavy_library` until the exec image, except
`PIL.Image.open` (`heavy.py`): reached in an `async def` directly or through sync helpers (`blocking.py` `cpu`, no other
call of the same cause in the file), it is replayed in the exec container by a program of CodeCop's own (proof level
`replay`, Pillow at the repository's pin) on a generated photo-like JPEG, through the same heartbeat, thread and process
pool; the same result is the hash of the decoded pixels. What is replayed follows what the code does with the image: the
header only (`Image.open` whose result is discarded or read for `size` / `format` / `mode`), else the decode, with the
code's `draft(mode, box)` when it calls one (the box it states, else the largest reduction draft allows: 1/8, a lower
bound for any box). Only the entry call is replayed, never the code's later resizes or encodes: the stall is a lower bound,
said in the summary. Sized by `image_pixels`: a note, a pixel or megapixel cap the code states and the opening file uses
(a constant or a settings field, `Field(default=...)` read), else 12 MP by assumption (a possible fix with the size
question, never fixed). Rider: when an async caller hands the same variable first to another function that reaches the
same opener, `evidence.decoded_twice` (and the summary) say "decoded twice on this path"; no finding of its own.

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
- **Bytes from elsewhere** (Python): the argument may also be what an awaited download hands back (the awaited call, or the
  function it hands to a thread runner, is named for a download, an attachment, a blob, media or a file's content) or a
  file read (`.read_bytes()` / `.read_text()`), in any async function. It is sized by the cap the code states: a length
  check before the call (`if len(x) > N: raise | return | continue`, `N` a literal, a module constant or a constant
  imported from another module of the repository), said in the summary. With no stated cap nothing is measured:
  `needs_production_fact` (Flagged, "Noticed") with "size unknown" and the open question (`file_bytes`).
- **Verdict**: one call alone under `stall_matters_ms` at the largest size is `loop.stall_below_threshold` (with the size it
  starts to matter from: measured on the curve, or estimated past it in proportion), or `loop.input_bounded` when the size is
  the code's bound. Otherwise the thread is tried first, then the process pool: a fix must cut the longest stall at least
  handlers/2 times beyond the spread with the same hash; a thread that does not (the call holds the GIL) is kept and said, and
  the process pool is the fix. A fix whose handlers' wall time grows over `wall_cost_max` times is `loop.offload_costs_more`
  (a trade-off: Needs another fix); none that cuts it is `no_gain_measured`. The gate is the calls kind's: an HTTP, consumer,
  job, workflow or activity entry point shares the loop; otherwise one agent question with a `path:line`
  (`loop.loop_not_shared` when cited). A database call reached from an async function no entry point runs on a shared loop ends `nothing_to_gain` (`loop.session_not_shared_loop`): a sync handler may run it on a private loop, and handing its sync session to another thread is not a fix. Never `high` when sized by assumption.
- **Settings** `[kinds.loop]`: `stall_matters_ms` (10), `sizes` (4), `runs` (3), `heartbeat_ms` (5), `process_pool` (true),
  `wall_cost_max` (2.0), `bcrypt_rounds` (12), `max_size_bytes` (64 MB), `max_image_pixels` (100 MP),
  `max_inflight_bytes` (64 MB), `child_timeout_s`,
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

### Blocking work that is not a codec (`blocking.py`, `node_blocking.py`, `wide.py`)

Inside `async def` (Python) or an `async` function (Node): a call that is not awaited and waits or computes on the loop's
thread, written there or reached through synchronous functions of the repository, `blocking_max_depth` (3) calls down.

| Family | What blocks | Where it goes |
|---|---|---|
| sleep, process, http | `time.sleep`; `subprocess.run` / `check_output` / `call`, `os.system`, `Popen(...).communicate()`; `requests.*` / `httpx.*` / `urlopen`, a verb on a held `requests.Session` / `httpx.Client`; Node `execSync` / `execFileSync` / `spawnSync` | the calls kind (`blocking_in_async`, "Reached through a helper" in section 9): replayed. Written in the async function itself they were already its sites |
| db | `sqlite3.connect` and a statement on its connection, a DB-API `connect` (psycopg2, psycopg, pymysql, MySQLdb, duckdb), a sync SQLAlchemy / SQLModel `Session` | flagged |
| file | `open(path)` of a path that is not a literal, `Path.read_text` / `read_bytes` / `write_*`, `shutil.copy*`; Node `fs.readFileSync` / `writeFileSync` / `appendFileSync` / `copyFileSync` through a helper | flagged when per item of a loop; one read or write is set aside (`flag_single_file`) |
| tree | `os.walk`, `glob.glob`, `Path.rglob`, `shutil.copytree` / `rmtree`; Node `readdirSync` / `cpSync` / `rmSync` with `recursive: true` | flagged |
| lock | a blocking `acquire()` on a `threading` lock, `with lock:` held across an `await`, `queue.Queue.get()`, `threading.Event.wait()` | flagged |
| threads | `concurrent.futures.as_completed` / `wait`, `with ThreadPoolExecutor(...)`, `Thread.join()` | flagged |
| cpu | an image, PDF or document library's entry call recognised by its import (Pillow `Image.open`, pypdf, PyMuPDF, pdfplumber, pdf2image, OpenCV, pytesseract, pandas readers, openpyxl, python-docx, python-pptx); Node: a package call that parses or optimises a whole document with no asynchronous form (svgo, papaparse, `csv-parse/sync`, xlsx, cheerio, node-html-parser, jpeg-js) | flagged |

- **How a call is tied to a function of the repository** (Python): a name of the same file or imported from a module of
  the repository; `self.m()` / `Class.m()`, through same-file and imported base classes; a receiver whose class the code
  states (`x = Class(...)`, a parameter's annotation, `self.x = Class(...)`, `self.x = param` with an annotated parameter);
  a method only one class of the repository defines (never a built-in type's method name, never on the result of a call,
  never on a receiver built by or typed as an imported package's class), for `self.m()` at any depth and for another
  receiver only at the async function's own call; and, there only, a receiver named for the class (`self.store.read()` and a
  class `StoreClient` that defines `read`). Node: top-level functions of the same file or of a file it imports.
- **Not a site**: an awaited call; a call inside a lambda or nested function (run elsewhere); a call under a build-once
  guard (`if x is None:`, `if not x:`, `if k not in cache:`) or in an `except` branch; a cached or start-up function, or
  one that returns early on a time check (`if now < self._next_run: return`: it runs at most once per interval);
  `time.sleep` under 10 ms; a Node worker-thread file. With no entry point behind it: a Python site in a file that
  starts itself (`if __name__ == "__main__"`, a shebang) is that program's own loop and is set aside, any other `async
  def` stays (it is written to share a loop somebody runs; the finding says no entry point was traced); a Node site is
  set aside (every Node function is on the loop, a server's and a command's alike) unless its file is in a directory of
  request code (`routes/`, `api/`, `handlers/`, `controllers/`, a `route.ts`).
- **Per item**: a file read or write counts when it runs once per item of a `for` or a comprehension over a collection
  (not in the expression the loop iterates, not in a `while`, not in a loop that leaves at its first turn). A directory
  removed outside any loop (`shutil.rmtree`, `fs.rmSync`) is set aside: it runs when something is deleted, a rare path.
- **Outcome**: `loop.blocking_flag_only` (not judged; Flagged, "Noticed"): the summary says what blocks ("The event loop
  waits while this runs; other requests wait too"), where (`file:line` of the blocking call and the calls on the way), why
  it was not measured (its time is the database's, the files', the lock holder's, the library's) and the fix in the
  code's own idiom: the async form of the same function when one sits next to it (`x_async`, `ax`), else
  `asyncio.to_thread` / `run_in_executor` / `run_in_threadpool` as the file already does, a non-blocking acquire for a
  lock; Node: a worker thread for a library call, `fs.promises`, an asynchronous child process. Nothing here is replayed
  or run, so nothing here is ever a fix. One finding per file and cause (`also[]` lists the other calls); with
  `flag_per_file` (the default) the flags of one file are one finding titled "N blocking calls in async code" whose
  `loop.sites[]` (`line`, `function`, `what`, `code`, sorted by line; `sites_total`) the console, the pull-request
  comment and the MCP text list beneath it; consecutive sites of one function with the same cause are one entry with
  their lines ("lines 374, 376, 385 duplicate_check: ...").
- Settings `[kinds.loop]`: `blocking_max_depth` (3; the sites handed to the calls kind always follow 3), `flag_single_file`
  (false: one file read or write outside a loop is set aside; true flags it), `flag_per_file` (true), `flag_sites_max`
  (200 sites kept on the finding), `flag_sites_listed` (50 listed in text, then "+N more"). Extra fields (`loop`): `family`,
  `through` (`name`, `file`, `line`, `via`, `twin`), `path[]`, `blocks_at`, `also[]`, `fix_words`, `code`, `by_file`,
  `sites[]`, `sites_total`.
- Not covered: a sync Node handler (not `async`) that calls a helper; methods of Node classes; a method called on an
  object whose class the code does not state and whose name several classes define; Python sinks inside `except`.

A helper of the repository (level `snippet`, section 11): a handler that passes what a client sent, as the one argument,
to a synchronous function declared at the top level of the same file or of a file it imports (a relative path, or a path
alias a tsconfig states), whose body parses, serialises or loops over that parameter (`JSON.parse`, `JSON.stringify`,
`Buffer.from`, `zlib.*Sync`, `for ... of`, `.length`, `.split` / `.map` / `.replace` / ... on it). The function is lifted
(`lift_node.py`) and run by the `loop_helper` template in the Node exec image: `handlers` concurrent handlers call it on the
event loop and in a `worker_threads` pool made once and warmed, with the same heartbeat, sizes and verdict; every handler's
output is compared on and off the loop. A helper that hashes a password is not one of these (its call is already an
always-slow site, replayed).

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
  A build whose argument is a parameter is `setup.varies_per_call` (Could not be judged: a cache keyed by it, not measured); one whose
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
  `max_sites`, `max_loop_hops`, `python`, `node`, `provision`. Cached in `<out>/kinds/setup-measure.json`.

### Node (`node_extract.py`, `node_measure.py`, `run_node_setup.js`)

Sites (tree-sitter, TypeScript and JavaScript), inside a function: a zod or Joi schema with an object in it (`z.object({...})`,
`Joi.object({...})`: the outermost expression, without the `.parse(...)` at its end), `ajv.compile(schema)`, `new
Intl.NumberFormat / DateTimeFormat / Collator / PluralRules / RelativeTimeFormat / ListFormat / Segmenter / DisplayNames`,
`Handlebars.compile(src)`, `ejs.compile(src)`, and `JSON.parse(fs.readFileSync(P))` / `JSON.parse(await readFile(P))` /
js-yaml `load` / yaml `parse` of a fixed path (a literal, a module constant, `path.join(__dirname, ...)`). `new RegExp(...)` in
a function is the regex kind's `compile_per_call`; an agent or a Redis, Prisma or database client built in a function is the
calls kind's `client_per_call`. Proof level `replay`, the Python rule: CodeCop's Node child builds a stand-in of the same shape
(a schema of the same property count and depth, the same Intl class with or without options, a template of the same length
and tag counts, a generated file of the same size) on every call against once (a file: parsed once, one `fs.statSync` per
call), `calls` calls, runs interleaved, outputs compared outside the timing; the verdict is `setup_verdict`. Libraries are
installed once into CodeCop's cache with npm at the repository's package.json range, scripts off. An argument that is a
parameter is `setup.varies_per_call`; a schema or template defined in another file is not replayed (`exec_level`, could not
be judged: Node has no lifting). Set aside: module level, on `this`, behind a guard, a start-up function, a factory that
returns the build, a memoised callback (`useMemo`, `memoize`, `once`, `cache`), browser code, and the calls kind's path rules
(JS/TS without a traced server entry or a server path). A callback of `map` / `forEach` / `filter` counts as a per-item loop.

Measured (Node 26, each library's current release; the reason most Node sites end "Nothing to fix"): an Intl formatter
costs 0.005 to 0.04 ms to build, a zod or Joi schema of a few properties 0.005 to 0.07 ms, an EJS template 0.01 ms, a
Handlebars template 0.15 ms: all under `min_saved_ms`, so `already_cheap_measured`. What does cost: `ajv.compile` with a new
`Ajv` per call (2 to 4 ms) or with a schema literal per call on a shared instance (0.5 ms, and Ajv's cache grows by one
entry per call); the same schema object on a shared instance is answered from Ajv's cache (nothing to gain). A YAML file of
20 KB is 0.8 ms per call with js-yaml and 9 ms with yaml; a JSON file needs about 40 KB to pass 0.2 ms.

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
- **Node, Go, Java, Rust** (`node.py`, `golang.py`, `java.py`, `rustlang.py`; text read by `braces.py`: comments and string
  contents blanked, brackets paired, the function around the read, the variable the rows are bound to and every later mention
  of it). The uses, the rules, the sizes, the proof and the verdict are the same as Python's; only the reads and the fix's words
  (`words.py`) are per library:

  | Language | Reads | Not a site (already bounded) |
  |---|---|---|
  | Node / TypeScript | TypeORM `.getMany()` / `.getRawMany()`, `.find(` / `.findBy(` on a repository, a manager or an entity class (no argument or an options object, never a callback); Sequelize `Model.findAll(`; Kysely `.execute()` on a `.selectFrom(` chain; an awaited or returned Drizzle `.select(..).from(..)` or Knex `knex('table')...` chain; pg `await pool.query(` of a SELECT (`res.rows`, `{ rows }`, mysql2's `[rows]`); postgres.js ``await sql`select ...` ``; Prisma `findMany` (as before) | `take:` / `limit:`, `.limit(` / `.take(` / `.first(` / `.offset(` on the chain or on the builder's variable earlier in the function, `LIMIT` in the text |
  | Go | GORM `.Find(&rows)` (not into a declared single struct); sqlx `.Select(&rows, query)` / `.SelectContext`; pgx `pgx.CollectRows`; `for rows.Next() { list = append(list, ..) }` (database/sql, pgx, sqlx rows read into a slice); ent `.Query()....All(ctx)`; bun `NewSelect()....Scan(ctx, &slice)`; pop `.All(&rows)` | `.Limit(` / `.Offset(` / `.Paginate(`, `LIMIT` in the query text (the query variable is followed to its assignment) |
  | Java | JPA `.getResultList()`; Spring Data `.findAll(..)` and derived finders on a repository whose result is declared a list; jOOQ `.fetch()` / `.fetchInto(` / `.fetchMaps()` on a select chain; MyBatis `sqlSession.selectList(` and a `...Mapper` call whose result is declared a List; JdbcTemplate `.query(` / `.queryForList(`; `while (rs.next()) { list.add(..) }` | a Pageable / PageRequest / RowBounds argument, `PageHelper.startPage(` before a mapper call, `setMaxResults`, `.limit(`, `LIMIT` in the text |
  | Rust | sqlx `.fetch_all(` (the `query!` / `query_as!` / `query_scalar!` macros are read as statements by discovery); rusqlite `.collect(` of a `query_map` / `query_and_then` (on the chain, or on the rows a `let` above bound); Diesel `.load(` / `.get_results(` of a select; SeaORM `find()....all(db)` | `LIMIT` in the text, `.limit(` / `.paginate(` |

  Uses in each language's own words: a count (`.length`, `len(rows)`, `.size()`, `.len()`), the first row (`[0]`, `.get(0)`,
  `.first()`, `.into_iter().next()`), the first n (`.slice(0, n)`, `[:n]`, `.subList(0, n)`, `.stream().limit(n)`,
  `.iter().take(n)`), one loop (`for .. of`, `.forEach`, `range`, the enhanced `for`, `for .. in`) with the same per-row write /
  await / append set-aside, a filter in the process (`.filter(`, `.stream().filter(`, `.iter().filter(`, a loop that breaks),
  a response (`res.json`, `c.JSON` / an encoder, `ResponseEntity` / a model attribute, `Json(..)`), a return. A site with no
  select of the query inventory in its function is set aside like Python's; only Node code needs a traced server entry.
  The proof is the same replay: CodeCop's Python client reads a generated table of the read's row shape, so the rows and
  bytes received are the engine's and the memory is that client's, not the repository's runtime (said in the proof's inputs).
- **Go, returned rows** (`gofollow.py`, at the rules pass): a Go read whose function returns the slice is followed up the
  functions the shared trace found between the read and its entry points (`origins[].path`; paths the call graph guessed
  are not followed), at most 3 calls, through functions that hand the slice on (also as a new slice with one item appended
  per row), to the call whose function uses it. The candidate is that call, with the entry points that reach it;
  `stmt_file` / `stmt_line` name the statement. Uses there: `count` (`len(xs)`; not a `make` capacity), `first`, `slice`,
  `export` (handed to a response or an encoder, also inside a literal or a response struct), `returned`, `value`. A
  statement, or the fragment the caller hands in, with `LIMIT` is bounded. Not followed: callers the trace did not list
  (5 entry points per site), a slice kept in a struct field, rows scanned by a helper that takes `rows`.
- **TypeScript, returned rows to a response** (`handed.py`, at the rules pass): a read whose function returns its rows is
  read at the callers the query inventory's `result_use` lists (calls that hand the rows on unchanged, up to
  `result_use_hops`). When a caller is an HTTP entry traced for the read (same hops; same file, or the route's method is
  its name) and the rows, a branch of a ternary over them, or a `.map(..)` / `.sort(..)` of them reach a response
  (`Response.json`, `res.json`, `.send`), the candidate is that call, use `export` (a whole table in one response, the same
  risk and `bounds.low_value` gate). One candidate per statement. A caller that slices, filters, counts or hands in a limit,
  page or cursor is not one.
- **Rules**: the calls kind's path and role set-asides; a yes/no test is the yes/no kind's; `returned` is the caller's unless
  the function is an HTTP entry (then `endpoint`: no pages); `export` outside a request is set aside; a fetch with no read
  statement linked in the query inventory (same file, between the function's start and the fetch) is set aside, and so is
  one whose linked statement has a top-level `LIMIT` (a query held in a constant: the call's own text has none) or is an
  aggregate with no `GROUP BY` (`SELECT count() ..`: one row by its shape).
  A whole list in one response is a low value fix, not a risk, when its read is small by `bounds.py`: an owner or
  foreign-key equality, a reference table, an export route, or every table of the read filled by hand (each INSERT
  discovery found is one row from an HTTP entry, none in a loop, a job, a consumer, an import or a start-up; not a
  growing table; no foreign key to a table written from a loop or a job; a table with no INSERT found is not small).
  When a paged form of the same read sits beside it (the function's name with a page word), the finding names it and
  asks which one the client calls. Go: rows handed to a helper that returns at most an error (`if err := fill(ctx, xs);
  err != nil`) are filled in place and stay the same list.
- **Sizes**: the table's rows from a note (`rows` about `table:<name>`), the pulled catalog, the profile, else the default
  (sized by assumption, an open question); times the share of the table the bench measured the same statement returning
  (result rows over table rows at its largest scale); a read with no WHERE is the whole table; otherwise the read's rows are
  asked (`rows` about the function). A read the table's own definition bounds is set aside, never sized at a table size
  (`bounds.py`): a unique key whose every column the read fixes by equality or a CHECK limits to listed values (a one-row
  table, a lookup by key). An exact row count test (`len(rows) != 1`) uses the rows as a whole: LIMIT 1 would hide a second row.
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
  A size nobody stated (the default) is never a win: `needs_production_fact` (not judged) with the open question and the
  numbers measured at the assumed size, said to be an assumption (`winrules.py`).
- **Settings** `[kinds.resultset]`: `min_saved_bytes` (8 MB), `min_saved_ms` (10), `max_rows` (1,000,000), `sizes` (3),
  `runs` (3), `batch` (2000), `child_timeout_s`, `max_sites`, `pg_version`. Cached in `<out>/kinds/resultset-measure.json`.
- Not built: following `returned` rows to the caller's use in any language but Go and TypeScript (TypeScript: only to a response):
  a repository or service method that returns its rows is the caller's, so layered applications mostly end set aside; Django
  querysets (lazy); a ClickHouse or MySQL read is measured on SQLite (the client-side cost; said); a measurement in the
  repository's own runtime (Node, Go, the JVM, Rust: the replay is the Python client); a builder kept in a variable and
  awaited later (Drizzle, Knex), Kotlin, Mongo-style `find`, tokio-postgres `query`, Kysely's raw `` sql`..`.execute() ``,
  a mapper not named `...Mapper`, rows handed out through a channel or a callback.

**Bodies held in memory** (`bodies.py`, `run_bodies.py`, `run_bodies.js`; a second family of this kind). One shape: a
whole upload or download is read into memory and then copied, unchanged, to a sink (a file write, an object-store put,
another request). Sources are read from the framework's types, never from a variable's name: Python `await f.read()` on
a parameter annotated `UploadFile`, `.content` of a `requests` / `httpx` response (the module, or a session or client
made in the same function); Node `file.buffer` in a file that sets up multer `memoryStorage()`,
`Buffer.from(await x.arrayBuffer())`, `Buffer.concat(...)` bound to a name. The sink may be one call away (a function of
the same file in Python, also through `asyncio.to_thread`; a repository function found by name in Node); every other use
of the value must be its length. A body that is parsed, hashed, returned or handed on whole is not a site, and nothing is
claimed about a missing size limit (limits live in middleware and proxies this does not trace). Proof, level `replay`: a
generated body copied whole and in chunks, each mode in its own process, at two sizes; `peak_client_bytes` (Python:
tracemalloc; Node: live memory after a forced collection, so no time is reported) and the hash of what the sink received.
The size is the cap the code states (a constant named as an upload, file or body limit, with its unit: `..._MB`; multer's
`limits.fileSize`) or a note (`file_bytes`); with neither the finding is Flagged (`needs_production_fact`, an open
question), never a win. The framework has received the upload already, so the saving is the handler's copy: a lower
bound. Settings: `body_max_bytes` (256 MB; a larger cap is scaled, said), `body_chunk_bytes` (1 MB), `node`.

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
- **What the SQL does not define**: a table no SQL file creates (made in the dashboard) is built from the columns its
  policies, the functions they call and the application's statements name (`evidence.inferred_tables`); a defined table
  gets the columns those statements read and it lacks. A policy that still does not build (it calls a function defined
  nowhere) is left out and named (`evidence.left_out_policies`): the table's other policies are measured, and that
  policy's own fix is `rls.policy_not_built`. Tables are built in quoted mixed case as written. Under `max_tables`, the
  tables the application reads most go first.
- **One finding per helper**: `initplan`, `function_initplan` and `per_row_function` findings with the same calls are
  one finding listing every policy and table (`policies`, `evidence.members` with each one's outcome); it carries the
  most telling member's outcome (a win, then results that differ, then a measured no gain). An argument that is a
  constant or `auth.uid()` (wrapped or not) is no column argument: such a call can be hoisted; the sole argument of
  `= ANY (...)` is hoisted as `ARRAY(SELECT unnest(f(..)))`.
- **Settings** `[kinds.rls]`: `sizes` ([10000, 100000]), `users` (100), `other_share` (0.1), `runs` (5), `max_tables` (30),
  `max_statements` (4), `max_tables_per_env` (12), `max_rows` (1000), `min_gain` (0.8), `pg_version`, `memory`,
  `shared_buffers`, `max_seconds` (1800: the stage's sandbox time; past it no statement is started, what was measured
  at every size is judged and the rest is `rls.not_run`; 0: no bound), `statement_timeout_s` (60, each statement run
  as the user; a policy helper that slow is said, not measured).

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

## 9h. The migration kind (migrations that lock a table)

`cli/src/codecop/kinds/migration/`. A finding is a schema migration of the change under review that makes writers, or
readers and writers, of a table wait while it runs. PostgreSQL. One finding per migration file and table.

- **Which migrations**: only those of the change. In a pull-request scan (`--changed-since`) the migration files the
  diff adds or changes; `since = "<ref>"` gives the same on any scan; `latest = N` judges the N newest files of each
  directory instead (0 by default, so a scan with no diff judges none). Earlier migrations are counted as sites and
  never reported: they have already run.
- **Sources** (`sources.py`, text only; no SQL is rendered by running the repository): `.sql` files under a migrations
  directory in file-name order (Prisma `migrations/<name>/migration.sql`, golang-migrate `.up.sql`, goose and dbmate
  (the up half), Flyway `V1__name.sql`, Drizzle, a plain directory); Alembic `op.create_index`, `add_column` with a
  server default, `alter_column` (`type_`, `nullable=False`), `create_foreign_key`, `create_check_constraint`,
  `execute("...")` read with `ast`; Django `AddIndex` and `RunSQL`; Rails `add_index`. A call that is not read is
  `migration.not_readable`, never guessed. A directory whose files are mostly MySQL or SQLite is `migration.other_engine`.
- **Rules** (`rules.py`, about PostgreSQL, each with its safe form written by rule; no agent): `CREATE [UNIQUE] INDEX`
  without `CONCURRENTLY`; `ADD FOREIGN KEY` and `ADD CHECK` without `NOT VALID` (safe: add `NOT VALID`, then `VALIDATE
  CONSTRAINT` in a later step); `SET NOT NULL` (safe: a `CHECK (c IS NOT NULL) NOT VALID`, validate it, set NOT NULL,
  drop the check); `ADD COLUMN` with a default computed per row such as `gen_random_uuid()` (safe: add without it, set
  the default, fill in batches by primary key until no row is left); no safe form by rule: `ALTER COLUMN TYPE`, a
  serial, identity or stored generated column. `ADD COLUMN ... DEFAULT now()` or a constant does not rewrite and is not
  a hit. Set aside: a table the same file, or another migration of the same change, creates.
- **Measure** (`lab.py`, the transaction kind's PostgreSQL sandbox): the schema before the file (the earlier `.sql`
  files of its directory replayed in order; for Alembic, Django and Rails the table as the product builds it from the
  repository's definitions), the touched tables filled with generated rows (a new foreign key's parent gets rows the
  children reference), then on a copy of that database each time (flushed with `sync` before it is timed): one warm-up
  run, and `runs` runs of the file as its tool applies it and of the safe form, while `probes` sessions per table keep
  updating one row and reading one row (by primary key). `write_wait_ms` (the verdict) and `read_wait_ms` are the
  longest time one of those statements took while the migration ran, the median over the runs; `migration_ms` is shown
  and never judged (the safe form takes longer in total).
- **Same result**: the catalog of both copies read inside the server (columns and defaults, constraints with their
  validity, index definitions, enum labels, triggers, row counts) must be equal and no index left invalid. A catalog
  that is empty or could not be read does not hold (`migration.schema_not_compared`): never a win.
- **Verdict** (`judge.py`): no fixed pass or fail on one size. The wait is measured at two or more sizes, its growth
  is fitted and solved for the row count at which it reaches `blocked_threshold_ms`: "writes wait about N ms at X rows;
  a problem from about Y rows" (`evidence.matters_from`, the shared object, with the measured points). With the
  table's real size (the pulled catalog, or `codecop learn expect <table> --rows N`) the sizes measured are that size
  and a quarter of it: at or over the threshold there and the safe form ran, left the same schema and cut the wait by
  `min_gain` it is Fixed; under it `migration.small_table`. Without a real size it is `migration.size_not_known`: a
  Flagged risk with the estimate and an open question for the rows, never high severity. A wait that does not grow is
  `migration.wait_stays_short`. "Writes wait" when reads were not held up (a plain index build), "reads and writes
  wait" when they were (a rewrite, or any ACCESS EXCLUSIVE lock held to the end of the file's transaction).
- **The tool's transaction**: most tools apply a file in one transaction and `CREATE INDEX CONCURRENTLY` cannot run in
  one. The fix says where it goes in that tool's own way (its own Prisma migration, goose `NO TRANSACTION`, dbmate
  `transaction:false`, Alembic `autocommit_block`, Django `atomic = False` with `AddIndexConcurrently`, Rails
  `disable_ddl_transaction!`); for a runner that is not known it is `migration.tool_unknown` (Problem found, no fix
  yet). A `VALIDATE` goes in a later migration file with any tool.
- **Settings** `[kinds.migration]`: `sizes` ([250000, 1000000]), `max_rows` (2,000,000), `runs` (3),
  `blocked_threshold_ms` (1000), `min_gain` (0.5), `since`, `latest` (0), `max_files` (20), `parent_rows`, `probes` (2),
  `think_ms`, `idle_s`, `batch_rows`, `statement_timeout_s`, `projection_max_factor`, `pg_version`, `memory`,
  `shared_buffers`.
- Not built: MySQL; `ADD UNIQUE` / `ADD PRIMARY KEY` constraints; `lock_timeout` advice; a fallback to the product's
  schema when an earlier `.sql` migration does not apply (`migration.history_did_not_apply`); migrations written as
  code beyond the calls above (Knex, TypeORM, GORM AutoMigrate).

## 9i. The scale kind (statements that fail past a size)

`cli/src/codecop/kinds/scale/`. Its harm is "Fails at scale" (`Kind.fails_at_scale`): counted apart from fixes and from
correctness bugs, and it stands while the fix waits on its review. The finding states the size where it breaks.

- **Rule `bind_ceiling`** (`bindlimit.py`): an id list sent with one bound value per id (SQLAlchemy `in_`, Tortoise
  `__in`, Drizzle `inArray`) built from a read with no limit in the same function (`rows.map(r => r.id)`,
  `values_list("id", flat=True)`, a comprehension over the rows), or the ids of the batch the function writes. Set aside:
  reads keyed to one parent row (an `_id` or object equality that is not a tenant key; a filter added only in a branch is
  optional), reads filtered by ids on their own primary key, a set of another table's key, test code, drivers that bind
  on the client, drivers no program confirms.
- **Ceilings**: `rules/bindlimits.toml`, one row per driver path (asyncpg and what sits on it, psycopg 3, node-postgres,
  postgres.js, Neon HTTP, Drizzle on each). The driver comes from the manifests and the Drizzle adapter imports.
- **Proof** (`measure.py`, `runners/bind_py.py`, `runners/bind_node.mjs`): the PostgreSQL sandbox (and Neon's open-source
  HTTP proxy for Neon HTTP), the driver at the version the repository names installed into CodeCop's cache, two tenants
  whose read returns ceiling - k and ceiling - k + 1 ids (k: the statement's other values, read from the code) and a third
  past both (`above_rows`). Fixed (`scale.refused_fixed_same_rows`) when the statement is refused at ceiling - k + 1 and
  the fixed form (one array parameter, or the read as a subquery) returns the IN form's rows below and runs past it;
  `scale.not_refused` when the driver took the list. Settings `[kinds.scale]`: `provision`, `python`, `node`,
  `above_rows`, `timeout_s`, `max_sites`, `neon_image`, `pg_version`, `memory`.

### Rule `longrun`: long work in one transaction under a stated limit

- **Rule `longrun`** (`kinds/scale/longrun.py`, `limits.py`): a per-item loop that reaches a write, over a set that
  grows (a query with no LIMIT and not scoped to one owner by `col = <value>`; or rows of a file the path reads: a CSV,
  a sheet, a form upload), held by one transaction (Python `transaction.atomic`, `.begin()`, `.transaction()`, an
  atomic decorator, Django `ATOMIC_REQUESTS` on a request path; TypeScript `.$transaction(async ..)`,
  `.transaction(..)`) in the loop's function or a caller, up to `max_call_depth` calls up. Of several such loops in one
  transaction, the one with the most writes stands for it.
- **Stated limits** (`limits.py`): Celery `soft_time_limit` / `time_limit` on a task of the call path (else the
  settings' task limit); gunicorn `--timeout` (else its 30 s default when gunicorn is started) on a request path; a
  route's `maxDuration` or vercel.json; the `timeout` of a Prisma interactive transaction (else Prisma's 5 s default);
  PostgreSQL `transaction_timeout`. `statement_timeout` and the idle-in-transaction timeout do not stop a busy loop
  and are not used. A unit with no stated limit stays a candidate, never measured, never shown.
- **Measured** (`harness.py`) in the transaction kind's PostgreSQL sandbox, CodeCop's sessions over TCP: the loop's
  statements per item in one transaction at `sizes`; the slope is the time per item. The largest run again, terminated
  at half its duration: rows kept (0 in one transaction). The same work committing every `checkpoint_every` items with
  its position saved: what it keeps; uninterrupted, both forms leave the same rows (`same_final_state`).
- **Outcome**: `scale.fails_at_scale` (Problem found, no fix yet), harm `correctness` with the kind's own words
  "Fails at scale" (`Scale.rule_harm["longrun"]`, `HARM_BY_RULE[("scale", "longrun")]`: counted apart from fixes and correctness bugs). The crossing size is an estimate
  (limit / time per item), shown at the sandbox's round trip and with `assumed_extra_round_trip_ms` more per
  statement. The checkpointed form is a trade-off (readers see a half-applied run), never a fix. A row cap the code
  states that keeps the run under its limit at the slower estimate: `scale.bounded` (Nothing to gain).
- **Settings** `[kinds.scale]`: `sizes` ([200, 800, 2000]), `seed_rows` (2000), `checkpoint_every` (250),
  `assumed_extra_round_trip_ms` (1.0), `max_seconds` (240), `max_unit_seconds` (60), `max_call_depth` (6),
  `max_units` (40), `gunicorn_default_timeout_s` (30), `prisma_interactive_timeout_ms` (5000), `pg_version`, `memory`.
- Not built: statements an ORM adds on its own (validation queries) are not seen, so the time per item is a floor;
  the faster single-transaction form (bulk writes) is not proven here; RQ, BullMQ, Kubernetes deadlines; a position
  saved only after the loop (form b of the design); languages other than Python and TypeScript/JavaScript.

## 9j. The llm kind (model calls: output limits, prompt cache)

`cli/src/codecop/kinds/llm/`. It reads how the code calls a model API. Nothing runs: every finding is a flag
(`not_judged`, reason `llm.<rule>_flag_only`), shown under Noticed or Risk, never as a fix. A client built per call is
the calls kind's. Model calls in a loop, embeddings sent one text at a time and a sync client in async code are this
kind's (below). When both kinds run, a measured finding beats a flag: where the calls kind replays the same loop or
blocking call on its stand-in, this kind skips the line (`measured_by_calls` in its coverage counts); where the calls kind
cannot measure it (no stand-in for the library, independence not shown), it leaves the line to this kind (counted in
`calls-rules.json` as `loop_or_async_reported_by_llm`).

- **Loops and async code** (`batching.py`, rules `serial_calls`, `sync_in_async`, `embed_one_by_one`, harm speed).
  `loop_reading` reads one loop around one request, from the shared trace's `loop_context` (loops up to
  `serial_loop_hops` calls up; a loop that calls the request's function by a distinctive name through an object the
  trace could not resolve is added). It finds the loop's call toward the request and says whether the turns already
  overlap (gather, a pool, `Promise.all`, a callback per item, goroutines, `buffer_unordered`, parallel streams), whether
  a turn reads an earlier reply (a name written from the reply, through assignments and appends, read by the loop's
  header, the code before the call or the call's arguments, and not set afresh first), whether the loop stops at a
  result, reads a stream, is a retry or fallback path, or is paced by a sleep. Also set aside: a loop run as a worker pool
  (async workers pulling a shared index, or a function handed to a pool or fan-out up to `pool_hops` callers up), a call
  through a lock or a lane of one (a mutex, `Semaphore(1)`, an acquire whose definition says one at a time, a comment
  saying one at a time on purpose), startup, health and smoke probes, a loop that starts the call without waiting
  (`void f()`, `create_task`, `go f()`), agent step loops, and image embeddings. A wrapper's callers (an agent or
  orchestrator layer between the loop and the request) are read as loops too, and a turn that writes into an object
  the next turn reads through the called function depends on it. `serial_calls` flags the rest, one finding
  per loop, with bounded concurrency as the first option (`concurrency_limit`, sized from the provider's rate limit).
  `embed_one_by_one` flags a loop whose embeddings request carries one text (`embed_query`, Ollama's
  `/api/embeddings`, `input=[text]`, one string) to an API that takes a list, unless a comment says one input per request
  on purpose; Titan's single `inputText` is never flagged. The fix sends a list chunked at the provider's documented
  maximum (`clients.EMBED`, with source and date; `embedding_max_inputs` per provider, `embedding_default_inputs` where
  no count is documented). `sync_in_async` follows the event-loop kind's call ties (Python) from each `async def`
  through up to `sync_hops` synchronous repository functions to a model call that is not awaited and not moved to a
  thread; in Rust, `reqwest::blocking` or `ureq` inside an `async fn`. Embeddings calls the request readers do not list
  (LangChain, LlamaIndex, Spring AI, the Vercel AI SDK, `/embeddings` and `/api/embed` posts, a repository's own
  embedder interface) are added as embedding sites for these rules only; an in-process model is not a request.
  Not read: a model call reached through a function passed as a value, a vector store's embedding callback, calls
  across languages (a page calling a desktop backend), Java/Kotlin and Go blocking calls in async code.

- **Calls nobody waits for** (`offline.py`, rules `batch_api` (harm cost) and `handler_inline` (harm speed), flags).
  `batch_api` reads each loop `batching.py` read (and an eval run's loops, which the other rules set aside) for who waits
  on it, from its function and its callers: a person on an HTTP route, a chat or bot handler or a UI write; nobody on a
  queue consumer, a task, a workflow, a schedule, a worker's folder, a hand-off to a queue, or a command run over a
  dataset, including a command that CI or cron runs (scheduled workflows, crontab, Kubernetes CronJobs, through one
  shell script and the package's console scripts). A job a person watches (progress, heartbeat, server-sent events)
  and code of a desktop or mobile app (an Electron, Tauri, Capacitor or React Native package) are a person waiting. When the code does not settle it (a command run by hand, progress reported, both paths, no caller) the
  finding asks. The request's provider (a host, an SDK, a key's name; an OpenAI client whose base URL comes from
  configuration) is checked against `clients.BATCH` (batch API per request type, discount, window, minimum, whether a
  cancelled batch keeps finished results, with source and date): no batch is suggested for a provider without one or
  without a discount (DeepSeek's own API, where its off-peak price is named instead; Together chat; Fireworks; a
  self-hosted model; embeddings where the batch API does not take them), nor for Bedrock over a short fixed list.
  A loop that reads an earlier reply, stops at a result, measures latency or hands each result on is not a candidate.
  Every suggestion asks how long the job may take (expect key `batch_hours`, `0` = a person waits; below
  `batch_min_hours` no batch); a gateway the code names asks whether it forwards batch endpoints (`batch_gateway`). The
  fix: submit, poll, cancel at the deadline, keep what the provider keeps, run the rest with bounded concurrency. A loop
  that also runs its calls one at a time is one finding: the batch first when nobody waits, else second.
  `handler_inline` flags a non-streamed model call reached inline from a web handler that is long (an output limit of
  `inline_long_tokens` or more, reasoning, a timeout of `inline_long_seconds` or more, calls in a loop), when the
  repository already runs a queue or worker system (Celery, RQ, Dramatiq, arq, NATS JetStream, Temporal, BullMQ and
  similar, SQS, Kafka consumers, or the repository's own stored job queue: a worker that claims jobs from a table or
  store in a polling loop); fixes: move it to the workers and return a job id, or stream it. Not flagged: a handler
  that already enqueues the work, or a chat or ask handler whose only length is one call's output limit. A loop counts
  when it is on the handler's path or in a request handler's own file.
  Not read: loops the shared trace does not reach (calls more than `serial_loop_hops` up), in-memory queues.

- **Discovery** (`extract.py` for Python, `node_extract.py` for TypeScript/JavaScript, `rust_extract.py` for Rust,
  `java_extract.py` for Java and Kotlin). It finds:
  - SDK chains (OpenAI chat and responses, Anthropic messages, Gemini `generate_content`, Mistral `chat.complete`),
    LiteLLM and Ollama functions; an SDK method handed as a callable to a helper (`retry(client.messages.create,
    **kwargs)`) is a request made of the helper call's other arguments, and the stop reason counts as checked when that
    helper checks it
  - Vercel AI SDK functions imported from `ai`
  - Claude Agent SDK requests (`query(...)`, and `client.query(...)` on a `ClaudeSDKClient` in Python): the CLI the SDK
    runs sends them. The options give the model, the system prompt (a preset's `append` after the CLI's own prompt),
    thinking (`thinking`, `max_thinking_tokens` / `maxThinkingTokens`, `effort`), structured output and the output limit,
    which the CLI reads from `env` (`CLAUDE_CODE_MAX_OUTPUT_TOKENS`). The CLI caches its prompts by itself
  - LangChain requests: `invoke`/`stream`/`batch` on a runnable holding a LangChain chat model, through `|` chains,
    `with_structured_output` and `create_agent`
  - raw HTTP calls, recognised by an argument that is an endpoint URL (the URL ends at the model path:
    `/chat/completions`, `/v1/messages`, `/v1/responses`, `:generateContent`, Ollama's `/api/chat`; an app's own
    `/api/chat/sessions` is not one) or by a payload shaped like a model request; never a GET. A call whose value is
    text shown to a person (inside a template string or a string joined with `+`, or in a JSX expression of the same
    function: a code example) is not a request. A request object built first is a site where it is sent. Gemini's REST model comes from the URL
    (`/models/<name>:generateContent`); Gemini's Interactions endpoint (`.../interactions`, `input` as the prompt) is
    read as a Gemini request
  - Rust: a `serde_json::json!` body or a struct literal shaped like a model request (fields set later with
    `body["max_tokens"] = ..` or `.insert(..)` included), sent where it is built or by a function it is handed to;
    builders of LLM crates (async-openai `*Args`, chained or on a variable across statements; rig agents; genai
    `exec_chat`). A configured model or limit read as a field (`self.config.model`, `params.max_tokens`) takes the
    code's default: a struct literal's initialiser of that field or its `#[serde(default = "f")]`. A reply handed back
    (the response, its text, or the text with its stats) is followed to the callers, up to five hops; a stop-reason
    check or a parse in any function on that path counts for the callers after it. Methods are tied to calls by the
    receiver's declared type (field, parameter, `let`, a method's return type), a trait object to every impl of the trait
  - callers of a wrapper, when the wrapper's system prompt, messages, limit, model or config object is a parameter; a
    wrapper method is tied to its callers by the declared type of the object it is called on (also a field of a declared
    type: `ctx.llm` with `ctx: Context`), across workspace packages too. A caller that hands its own parameters on to the
    wrapper is followed to its callers, up to three hops; a wrapper that only hands on `**kwargs` is read from its
    callers' keyword arguments. A config object handed in by the caller (`types.GenerateContentConfig(...)`) gives the
    limit and options. A message list the caller hands in (also copied by the wrapper: `list(messages)`,
    `[...messages]`) is read with its roles, so the system prompt the caller writes is the request's head and is not
    listed again as a prompt of its own. A check of why the reply stopped inside the wrapper covers its callers; a
    parse inside the wrapper decides what a cut reply does unless the caller parses it too
  - system prompts written away from the request. A short `system:` text in an object with no request field beside it,
    or whose fields are all short texts (`{system: "System", user: "User"}`, a UI label map), is not a prompt
  - Go (`go_extract.py`, same site shape): go-openai `CreateChatCompletion[Stream]`, openai-go `Chat.Completions.New` /
    `Responses.New`, anthropic-sdk-go and go-anthropic `Messages`, genai `GenerateContent` (also through an interface
    held for tests) and the older `GenerativeModel`, and net/http POSTs (the site is the `Do(req)` that sends it). The
    request is read from struct and map literals, fields set after them, `option.WithJSONSet` / `SetExtraFields`, a
    repository function or method that builds it, `append`ed message lists, message helpers, `fmt.Sprintf`,
    `strings.Builder`, package constants and `//go:embed` files; a receiver field (`c.model`) is what the package's
    constructor sets when that is fixed text. Wrappers are followed up to four hops (an unexported `do`/`once` method
    often sits between the exported one and the SDK); a method is tied by its receiver's type, by an interface of the
    repository that declares it (one site per implementation), or by a name no other method has. A request in a retry
    closure is judged by what the enclosing function does with the reply it hands out; `if err := json.Unmarshal(...);
    err != nil { return ..., err }` (or a parse helper of the repository, or a retry loop that ends in an error) is
    `fails`, an ignored or tolerated error `default`. A limit clamped with the builtin `min(want, room)` reads as its
    fixed argument (an upper bound); a default set for an empty value (`if x <= 0 { x = d }`) does not replace a fixed
    one; a parameter whose fields the function sets (`agent.MaxTokens = n`) reads those fields; the reply's text stored
    in a field of the value handed back (`result.Text = msg.Content; return result`) is handed back to the caller.
  - Java and Kotlin (`java_extract.py`, same site shape): openai-java `chat().completions().create[Streaming]` and
    `responses().create`, anthropic-java `messages().create`, Google GenAI `models.generateContent`, openai-kotlin
    `chatCompletion(s)`, Spring AI `ChatClient` chains (`.call().content()`; `.entity(..)` is structured output and the
    parse is the SDK's) and `chatModel.call(prompt)`, LangChain4j `chat`/`generate` on a chat model and the methods of an
    interface built by `AiServices` (a method returning a type other than text is structured), and HTTP POSTs (OkHttp,
    java.net.http, WebClient/RestClient, RestTemplate, Ktor, a body written to an `HttpURLConnection`'s output stream with
    the URL from `URL(u).openConnection()`) to a model path or with a model-shaped JSON body; a Spring AI prompt spec held
    in a variable and sent later, and an AI service reached through an accessor (`agent().answer(..)`) or a `var` built
    by `AiServices.builder(..)`. The request
    is read from builder chains and builder calls made later on the same variable (also in an `if`), Kotlin named
    arguments and `apply { }` / DSL blocks, maps and JSON objects, setters, message lists and helpers, text blocks and
    Kotlin templates, `String.format` / `.formatted`, StringBuilder appends, constants of any class of the repository, and
    configuration getters with a default (`config.get("model", DEFAULT)`). A configured value read as a field
    (`options.maxTokens`) takes the default its declared type gives it, also through a type argument of the class
    (`class A : Plugin<AOptions>`). Wrappers are followed up to four hops, tied by the receiver's declared type, an
    interface or base class of the repository that declares the method (one site per implementation; a receiver bound to
    `new Impl(..)` keeps only that implementation), a static import, or a name no other function has; a request read only
    from fields the constructor sets from its parameters is followed to the callers that build the object
    (`new Executor(chat, builder).run()`), also through a method of the same object that calls it (`execute()` ->
    `runRound()`), whose fields stay bound to the builder's arguments. A class handed to the structured-output option (`outputConfig(T.class)`) means
    the SDK parses the reply: a cut reply fails there. A parse that throws in a wrapper reads as `default` at a caller
    that catches it and goes on.

  A prompt is read as a list of parts: text written in the code, values that change per call, and expressions it could
  not follow. A message list handed through a helper (trimmed or compacted, `out = prepare(conv)`) is read as the list it
  was handed. A model name or text read from the environment with a default in the code (`os.getenv("M", "x")`,
  `process.env.M ?? "x"`), a settings object's field default, or a config object imported through re-exports reads as
  that default: it is the same on every call. For the model only, the code's default also stands for a configured
  value: a parameter's default, `config.get("model", "x")`, `model or DEFAULT`, `cfg.model || DEFAULT`, the first of a
  fixed list the code falls back along, and the first value a parameter's declared type allows (`model: Model`,
  `type Model = typeof A | typeof B`). A model that is a parameter (or a field of a parameter object) of a function
  returning the closure that sends the request is read from that function's callers outside tests, when they all pass
  the same one. Configuration read from a file at a fixed path (`config = load_config()`, `yaml.safe_load(...)`), values
  derived only from it, and today's date formatted without a time of day are the same on every call of a run: they
  neither change per call nor count as fixed text. A choice between two values
  (`c ? T + extra : T`) reads as the fixed text both begin with, then a part that changes. A value set afresh in a loop
  (`prompt = build(x)` in a retry loop) reads as what it is set to; only one built from itself across turns is a
  changing part. Text loaded at run time (files picked per request, settings rows) is not
  counted. Coverage in `kinds/llm-rules.json`: requests by how they were found, prompts read and not read, system
  prompts, calls through a wrapper, and sites set aside, by reason. The kind's count is of model requests judged: prompts
  written apart from a request are not counted, and the requests set aside are counted on the coverage line, so the two
  add up to every request found.

  Hold-out 7 additions, by language:
  - Python: a request body built by a method of the repository named for it (`params = await self._build_payload(p)`, then
    `**params` or `json=params`) is read from the dict it returns; a URL held in the object (`self.endpoint["base_url"]`,
    `self.api_url`, a class attribute) is read from the class and its same-file bases and subclasses; `with_raw_response` /
    `with_streaming_response` chains; google.generativeai `generate_content[_async]`; boto3 bedrock-runtime `converse` /
    `converse_stream`, also bound by `functools.partial`. A `messages.create(**params)` whose dict holds no model field is
    not a request (a messaging SDK). A wrapper method is tied to `x.name(...)` when x is named for a model client and only
    one function of that name sends a request; a base class's `self.hook()` to each subclass's hook. A wrapper that
    returns the reply's text hands it to its callers' parses. `json.loads(resp["body"].read())` is the envelope; a
    function named for JSON that itself sends a model request is not a parse; `tool_choice="auto"`/`"none"` asks for no
    structure.
  - Go: langchaingo (`GenerateContent`, `Call`, `llms.GenerateFromSinglePrompt`; its `llms.With...` options give the
    limit, model and JSON mode), Bifrost's `ChatCompletion[Stream]Request` / `Responses[Stream]Request` and Ollama's Go
    `client.Chat`. A POST helper of the repository whose method, URL or body its callers hand in is read at each call. A
    stop-reason check in a function on the way back to a caller counts for that caller. The parse of the HTTP body as read
    is the envelope's.
  - Rust: a stop-reason check counts only for the text reply: one taken only for a tool call (inside `if has_tool_calls`,
    or together with a tool block), or reached only after a non-empty text was returned, does not cover it;
    `.is_truncated()` is a check. A request serialised for a log line, wrapped in `Ok(..)` or changed through `&mut` is not
    sent there. A body built and handed back is reported at each send of a caller (a fallback resend is its own site).
    Speech, image, transcription and embedding request types are media requests.
  - Java/Kotlin: quarkus-langchain4j `@RegisterAiService` interfaces are AI services; Ktor `preparePost(url) { setBody(b) }`,
    with `accept(ContentType.Text.EventStream)` as streamed; a base-URL setting plus `/messages` or `/responses` is a
    request when the body's declared type is named for a model request; a body built in a local
    (`RequestBody.create(gson.toJson(obj), JSON)`) is read as the object, Gson `add("options", inner)` as a nested field;
    a getter of a field with a declared default reads that default; a parse helper called on a field or local of a
    repository class is followed into it.
  - TypeScript/JavaScript: Ollama's `/api/generate` is a model path; a URL in an options object handed to a repository's
    HTTP helper (`execute({url, method: "POST", body})`), a path joined as its own argument, and a URL kept in a closure's
    outer function count; a body built by a local arrow function is read at the call that sends it; a validation schema
    builder (`z.object({messages: ...})`, yup, joi, valibot, TypeBox) is not a request. A pick from a constant table of a
    few short fixed texts (`LABEL[mode]`) is one of a few fixed values, not a part that changes per call. When the sending
    function's only caller parses the text it hands back, a cut reply's consequence is that parse's.
- **Not read** (`unread.py`, the `coverage` hook of a kind): files of a language no reader of this kind reads (`READ`:
  Python, TypeScript/JavaScript, Go, Rust, Java, Kotlin) that import a model SDK of that language or name a model endpoint or a model request
  body, counted per language and library. One compact line after the kind's counts on the console, in report.html and
  in the coverage table ("not read: Ruby 12 files use a model API (ruby-openai 10, HTTP 2)"); the files are in
  `kinds/llm.json` under `coverage`. A reader for a new language adds it to `READ`.
- **Not followed** (`unread.frameworks`): in the languages that are read, model calls made through a library the readers
  do not follow, an agent framework or a host's SDK that sends the request itself (LangGraph and deepagents, LangChain
  and OpenAI agents, CrewAI, AutoGen, Pydantic AI, LlamaIndex, Mastra, Spring AI chains the reader could not tie to a
  client, ...), and calls on a model client the reader cannot place (`ctx.llm.generate(prompt)` on a client a plugin
  host hands in). Counted by library as calls and files, on the same line ("model calls not followed: LangGraph /
  deepagents 9 calls (3 files)"); a call within a few lines of a request a reader found is that request. Go libraries
  (langchaingo, Bifrost, Eino models), LangChain4j query transformers, and a POST in a file that names a model endpoint
  that no reader tied to a request ("HTTP to a model API", every read language) are counted too. Requests whose provider
  a multi-provider library picks at run time are counted as "provider chosen at run time". Each call is also listed, one
  entry per site, in `kinds/llm.json` under `coverage.not_followed_sites`: `{file, line, reason, library}`, reason one of
  `framework`, `http`, `unknown client`, `provider chosen at run time`: the work list for a stage that reads what the
  readers could not.
- **Set aside** (`llm.set_aside`, its own rule, not the calls kind's): tests and test support, sample paths
  (examples, demos, docs, notebooks, benchmarks, evals), eval, smoke-test and demo scripts outside test folders (a file
  named for an eval anywhere, a script in a scripts/tools/bin folder named first for a test, smoke test, check,
  benchmark or demo, or with smoke, benchmark or evaluation anywhere in its name), requests for an embedding, an image or speech (read in the request's lines, or an output setting
  such as `responseModalities` / `speech_config` just before it in the same function; their callers too), migrations
  and seeds, built, static or ignored files (also a committed build of the repository's own sources: a JS file ending
  in a sourcemap comment, or a plain JS file of `bundle_min_lines` lines or more outside the src/ tree that a bundler
  config in its folder or the one above builds), a raw HTTP request to the app's own API (a relative URL, or the path of
  the route the file itself serves: a proxy, whatever the path looks like), and a system prompt written at module level
  (its findings are those of the request that sends it). A file named as an example (`example_02.py`) is an example anywhere, and a script named first for
  a comparison (`compare_models.py`) is an eval script. The coverage line counts every request set aside, by reason. A model call costs
  money and can be cut wherever it runs, so the calls kind's server-path set-asides do not apply: a call in a script,
  a command, a worker, a client app, at module level, or with no server entry point traced is judged.
- **An output limit is not a finding by itself.** It is flagged only by what a cut reply does next, and only when the
  code neither reads why the reply stopped nor hands the reply back:
  - `limit_fails`: the reply is parsed with no handler, or the handler raises
  - `limit_default`: the handler falls back to a default with no error
  - `limit_cut`: the text is used as complete, without streaming, under a limit above `short_cap_tokens`
  - `reasoning_cap`: a request that reasons (a reasoning option set and not off, or, with no option turning it off, a
    reasoning model or a model in `thinks_by_default`) under `reasoning_cap_tokens`. Reasoning models are recognised by
    family and version, later versions included. `thinks_by_default` holds the models that think when the request sets
    no thinking option (by default Claude 5 and later, Fable and Mythos: the provider's docs say they run adaptive
    thinking when `thinking` is omitted, and that thinking counts toward `max_tokens`). A request whose sending function
    turns thinking off (Ollama `think: false`, `enable_thinking: False`, a thinking budget of 0, reasoning effort "none",
    thinking disabled) does not reason. With the model not known, a wrapper file that already detects a cut or
    reasoning-emptied reply (a stop-reason comparison, a reasoning-exhausted check) raises no reasoning_cap (counted).
  - A stop reason read where the reply comes back counts for every caller: in the wrapper's sending function or a
    function of its file that calls it (`completeChat` checking `finish_reason === "length"` after `post`).

- **`json_from_text`** (harm correctness, setting `json_from_text`, on by default): the reply's text is parsed as JSON
  (`json.loads`, `JSON.parse`, `json.Unmarshal`, `serde_json::from_str`, or a helper of the repository named for getting
  JSON out of text), possibly after cutting it out of fences or prose, and the request asks for no structured output: no
  JSON-schema or JSON reply format (`response_format`, `output_config.format`, `responseSchema` / `responseMimeType`, an
  Ollama `format`, a schema or "json"), no forced tool call (`tool_choice`, a function-calling mode that requires a call), no SDK helper that
  parses into a schema. Tools offered without forcing one do not count as structured output. Read from the request's
  fields, with the request's own lines (and the wrapper's, and a config-building function of the same file the call
  hands in) as a backstop. A Java/Kotlin send whose chat model the framework builds from configuration counts as
  structured when application*.properties / .yml set JSON mode (Spring AI `spring.ai.*.chat.options.response-format`
  or `format: json`, langchain4j / quarkus-langchain4j `...chat-model.response-format=json_object`), unless the send's
  file builds its model in code (`OpenAiChatModel.builder()`). The parse is the one after the request that
  reads the reply's text (the name it was kept in or its text, one assignment back); tool-call arguments are not; for a
  raw HTTP request, the argument must read the reply out of the body (`choices`, `content[...]`, `candidates`, ...), not
  the body or a stream line; a parse of the whole raw HTTP body is the envelope, not the reply. The finding says what a
  bad parse does (the limit rules' reading: it fails, or goes on with a default) and where the parse is; a parse in a
  wrapper is one finding at the wrapper for its callers, a parse in a caller is one finding at the request nearest above
  it, however many paths reach it, listing every request it reads (`requests`). A reply handed back through any number
  of functions is followed too (`replyflow.py`): a function returns the reply when a value it returns is set from a
  request it sends or from a call of such a function (through locals, fields, multiple returns, `json.Unmarshal(x, &out)`,
  interface or trait implementations, and a value's class or constructor-declared type; Python, TypeScript, Go, Rust,
  Java and Kotlin); a parse of such a call's value, also one wrapped around the call (`readValue(ask(), T.class)`), is
  one finding at the parse. Parses in several callers of one shared send (a wrapper that hands its reply back, each
  caller parsing it) are one finding at the send, the fix's place (ask for structured output there), listing each parse
  as a caller with what a bad parse does there; a parse alone on its send keeps its own finding. Only what functions return and what is assigned from it is followed, never a value handed
  in as an argument, so depth is unbounded and noise stays low. Coverage counts these parses (`json_parsed_further`).
  Calls written inside macros (Rust `macro_rules!` bodies) are not read. Not a finding: a parse of one event frame of a
  streamed reply (its function, or the helper it calls, reads `data:` lines, `[DONE]` or a stream reader), and, from the
  agent stage, a parse of a request whose sending function asks for JSON mode or a schema on some branch.
- **A model the code does not name** (configuration or a gateway picks it; `depends.py`). The model is read from, in
  order: the user's answer (an `expect` learning with key `model` about the sending function, the caller's function,
  their files or the repository; docs/learnings.md "expected values"), then the code; otherwise it is unknown and coverage
  counts it (`model_unknown`, `model_from_answer` in `kinds/llm-rules.json`). With an unknown model, `reasoning_cap` and
  `cache_unused` are raised as "depends on the model" (low severity, reason `llm.depends_on_model`, never a confirmed
  issue) only when both hold: (i) the repository supports a model where the issue applies (model ids in its code or in
  example configuration files named so, `*.example.yaml`, `config.sample.json`; `.env*` files are never read; for the cache
  rule, a Claude model or `cache_control` written in the code), and (ii) a sibling path shows the authors handle it
  (another request path marks `cache_control`: a function whose body writes it, called from that path or one hop down
  through a function whose name is unique; or the code sets a reasoning effort or thinking option somewhere). For
  `reasoning_cap` also a cap above `short_cap_tokens` (a probe's tiny cap is not judged on a guess) and no forced tool
  call, and for the cache rule
  a prefix of at least `min_cache_tokens`. Each such finding names an open question, one per sending function (never per
  caller): "Which model does <file>#<function> send to?", listed in `<out>/questions.json` with the command that answers
  it. After an answer the rules run on that model as usual and the finding says "Model from your answer".
  A request sent through a library that picks the provider from the model it is handed at run time (the Vercel AI SDK,
  a LangChain or LangChain4j chat model, LiteLLM) raises `cache_unused` as "depends on the provider" (same reason and
  question) when the repository can send to Anthropic (a Claude model named, or an Anthropic provider package used) and
  the fixed prefix reaches the smallest minimum of the Claude models it names; no sibling path is asked for.

  The stop reason counts as checked only when it is tested in a condition, and not when it is compared only with a
  refusal, a tool call or a filter. Logging it is not a check. Handing it to a function of the repository that tests it
  is a check. Returning the reply (also in a tuple, or a stream's final message: `return stream.get_final_message()`), or
  returning the text together with why it stopped, hands it back: the caller's code decides.
- **One finding per fix in a wrapper** (`_group`): callers of one wrapper with the same issue from the same cause are one
  finding at the wrapper's send line, with its callers listed (`llm.callers`: file, line, function, rule, cap, model;
  shown under the finding, and in the hand-off as one line per caller). The wrapper's own finding at that line joins it.
  The cause: for the limit rules, the missing check of why the reply stopped (the wrapper holds the reply, whatever cap
  each caller passes; the finding takes the worst caller's rule and says what a cut reply does at each, e.g. "3 callers:
  2 fail, 1 goes on with a default"); for `reasoning_cap`, the cap; for the cache rules, the prompt's text. A caller
  whose own call writes the reasoning cap (its number is in the call's text), or whose prompt differs, keeps a finding
  of its own at the caller, and so does a lone caller of a wrapper with no finding of its own.
  One caller line can call several requests (an interface method with an implementation per provider): each request is
  its own candidate (they are never dropped as duplicates of the line), so each wrapper's finding lists that caller with
  what a cut reply does there. Lone callers at one line with the same issue are one finding listing each request
  (`llm.requests`: file, line, function, provider, model, cap, rule) with its own consequence, under the worst rule.
  A prompt-order finding grouped at two wrappers with the same callers and the same prompt is one finding listing both
  sends (the fix is where the callers build the prompt). Every finding of the kind has its own id: a second one with an
  id already taken (two sends read from one site) gets its place added to the id.
- **Room** (`room.py`): the output a request asks for is estimated from the code. Sources: the structured reply's
  schema (a JSON schema, a zod object, a pydantic class; `string_field_tokens` per string without `maxLength`). Without
  a schema, the larger of a size the prompt states in plain English units ("3-8 lines", "at most 50 words") and a JSON
  example the prompt shows, in a prompt that names JSON; with an example, only a size on a line that names one of its
  fields counts (other sizes describe what the prompt talks about). Sizes stated field by field add up, since each field
  is written: on a line naming an example's field, `reply (max 1500 characters)`, `name (string, max 120)`, and a list
  after a heading (`Max lengths: name 120, description 2000`); a field with no unit takes the unit another field states,
  else characters. Other sizes are alternatives and the largest counts. A request that forces one tool (a `tool_choice`, a
  function-calling mode that requires a call, or a single tool whose call the code reads back) is sized from that tool's
  parameter schema (Go reader). The example may be near-JSON (single quotes, bare keys,
  trailing commas, placeholders such as `"..."`, `<string>`, `string|null`, `true/false`). It is read like a schema,
  and a string longer than `string_field_tokens` is sized by the example. An array has a bound only from `maxItems`
  or from digits after "max", "<=", "≤", "up to" or "at most", in its description or next to its key in the prompt.
  An output limit of at least `room_factor` times the estimate, or of at least `ample_cap_tokens` whatever the
  estimate for a request that does not think, is not flagged; it is counted in coverage as `limits_with_room`. A reply
  bound to a schema or JSON mode that is cut fails its parse, so it is never `limit_cut` (unless a reasoning model spends
  the cap first). A cap of at most `probe_cap_tokens` (16) is a probe (a key or connectivity check): no limit finding. A
  streamed reply whose own parse reads frames is not `limit_fails` or `limit_default`. The stop reason compared with the
  limit's value (`stop_reason != "max_tokens"`, `finish_reason == Some("length")`, a match arm) in the send's function or
  a function of its file it calls reads why the reply stopped; a check tied to a tool call only leaves the text reply
  unchecked, and the finding says so. A request that thinks (as for `reasoning_cap`) spends its thinking from the same limit, so
  `reasoning_cap_tokens` of a larger limit are not room for the reply (a limit at most that is `reasoning_cap`'s). There is no estimate, and the limit rules apply, for an array with no bound, free text, a JSON
  example with such an array, or a schema that was not read.
- A leading part set once per conversation or session (the user's language, a stored system prompt or persona read
  from a record) keeps the prefix the same on every call of that conversation: not `cache_order`.
- **Prompt cache** (harm `cost`, measures `cached_prefix_tokens` and `fixed_tokens`; tokens counted with tiktoken's
  `o200k_base` encoding, exact for OpenAI models and close for Anthropic and Gemini. Without tiktoken or its encoding
  file, they are estimated: characters / `chars_per_token`, and characters of scripts such as CJK /
  `wide_chars_per_token`. The proof says which was used):
  - `cache_order`: the first part is one that changes per call, and moving it after the fixed text would give at least
    `min_cache_tokens` cached and `min_gain_tokens` more
  - `cache_unused`: an Anthropic request with a fixed prefix (tool definitions, then the system prompt) of at least the
    model's minimum cacheable length and no `cache_control`. The minimum by model is `anthropic_min_cache_tokens`
    (patterns and token counts from Anthropic's prompt caching docs, first match wins; `min_cache_tokens` otherwise).
    Also raised, unsized, for an Anthropic request with no `cache_control` sent once per round of a tool loop that adds
    the model's turn and the tool results to the messages it sends (`cacheloop.py`; the loop from the shared loop
    analysis, at least 3 rounds or unbounded): every round resends the whole conversation
- **Fix** (`fixes.py`): written for the site's language and API (`language`, `api`, `how`; the Rust reader's `form` tells
  an SDK builder from raw JSON): the check of why the reply stopped (`finish_reason`, `stop_reason`, `finishReason`,
  `FinishReason`, a Responses `status`), the line that writes a reasoning cap with the number raised, `cache_control` on
  the system prompt. Where no idiom is known (another crate or gateway, a reply struct the reader cannot see), `fix.words`
  says it in plain words and no code is given. Shown as "Read from code, not tested" with harm "Wrong or cut reply"
  (console `HARM_BY_KIND["llm"]`), never "couldn't test": nothing was tried.
- **Fix options** (`remedies.py`, `fix.options`): a `limit_*` or `reasoning_cap` finding carries 2-4 ranked remedies,
  one recommended from the site's facts: what a cut reply does, the reply's kind (free text, JSON in text, a schema, a
  tool call), the estimate above, the cap, the model's max output (`model_max_output`, from the providers' model pages;
  unknown models get no number), thinking and the provider. Free text whose size is not stated: continue the reply
  (append the partial reply as an assistant turn and ask to continue in a user turn, at most `continue_rounds`; never a
  prefilled last assistant turn, which Claude 4.6 and later models reject with a 400), raise the cap, ask for shorter
  output; a cap at most `long_text_cap_tokens` reads as short by design and raising it comes first. A stated size:
  raise the cap to the estimate x `room_factor` (plus the thinking share), said as a number. JSON: raise the cap, split
  the work into smaller calls (first when the estimate is above the model's max output), continue then parse (not for a
  tool call or a schema-bound reply, which cannot be continued), structured output (said plainly not to stop a cut).
  Thinking: lower the effort; for `reasoning_cap`, a thinking budget of its own where the API has one
  (`thinking_budget_models`). A free-text reply shown straight to a person (the text reaches an HTTP response, from a
  route handler or a handler signature, or a UI write such as Streamlit; read in the site's function and in the
  functions that call it by name, up to `shown_hops` away, a name called from more than `shown_caller_limit` places
  linking nothing): show the person the reply was cut (the stop check plus a `truncated` flag) and offer Continue as
  their action, never an automatic continuation, which silently changes what they read. A request that sets structured
  output on one branch only (an `if` or a ternary around `responseMimeType` and its kin): continuing is never the first
  option, and it says it fits the free-text path only. Snippets exist for Python and TypeScript SDKs (OpenAI chat and
  Responses, Anthropic, Gemini), Go (openai-go, go-openai, anthropic-sdk-go, genai: continuation; structured output
  except anthropic-sdk-go) and Rust (async-openai's chat builder; a `serde_json::json!` body sent with reqwest, OpenAI and
  Anthropic shapes; structured output also for a Gemini body); elsewhere the option is plain words. `fix` itself is the
  recommended option.
- **JSON fix options** (`json_from_text`): structured output, one forced report tool, or the text parse kept with a
  schema check and one repair turn, ranked by the model's support: `structured_output_models` /
  `no_structured_output_models` (Anthropic's structured outputs page, OpenAI's Structured Outputs guide and model pages,
  Gemini's structured output page); a forced tool is left out for the models Anthropic's define-tools and errors pages
  list as rejecting a forced `tool_choice` (`no_forced_tool_models`: Fable and Mythos 5.1 and 5.2, Opus 5.5, Sonnet 5.5)
  and, with thinking on, for models that take manual extended thinking (`manual_thinking_models`, from the extended
  thinking page; adaptive thinking takes a forced tool, which then skips thinking).
- **Timeouts and retries** (timeouts.py; harm correctness with each rule's own words, setting `timeouts`, on by default).
  For each request's send line: which client sends it, its timeout and its retries (the library's documented default
  unless the code sets them in the constructor, on the call, or as a context deadline), and the code's own retries
  around it (a loop that retries, a retry decorator such as tenacity or backoff, a retry helper the call is handed to)
  in the sending function and its callers up to `retry_hops` away. Defaults known (SDK sources and docs, checked
  2026-12-09): OpenAI SDK (Python, Node, Java) and Anthropic SDK (Python, TS) 600 s and 2 retries; anthropic-sdk-go 10
  min and 2 retries; openai-go no timeout but the context's, 2 retries; go-openai no timeout, no retries; google-genai
  (Python) none; LangChain ChatOpenAI and ChatAnthropic no timeout (they pass None) and 2 retries; Vercel AI SDK 2 retries
  over fetch; botocore 60 s read and 2 retries; LiteLLM 600 s; requests, urllib, axios, Go net/http, reqwest and
  java.net.http none; httpx 5 s of inactivity; aiohttp 300 s; Node fetch 300 s to headers and between chunks;
  reqwest::blocking 30 s; OkHttp 10 s. More clients in clients.py, each with its own defaults (a wrapper's often differ
  from the SDK it wraps): Groq and Together SDKs 60 s / 2 retries (Together Python: version not read, so not known);
  Mistral SDKs 300 s per chat call, no retries; Cohere 300 s / 2; ollama (Python none, JS over fetch), no retries;
  @google/genai and the Go genai SDK no timeout and no retries unless set, java-genai no timeout and 5 attempts;
  @google/generative-ai none; LangChain ChatGoogleGenerativeAI no timeout and 6 attempts, ChatGroq none / 2, ChatOllama
  none, ChatMistralAI 120 s / 5 attempts, ChatBedrock(Converse) botocore's; the Claude Agent SDK's CLI 600 s per
  attempt to the first byte and 10 retries (`API_TIMEOUT_MS`, `CLAUDE_CODE_MAX_RETRIES` in `env`); langchaingo (openai,
  anthropic, ollama) none; Bifrost 300 s / 0; aws-sdk Bedrock Runtime (Go none, Rust 3.1 s connect only, Java 30 s
  read; 3 attempts); resty, ureq, ollama-rs, openai-api-rs none; anthropic-sdk-java 10 min / 2; azure-ai-openai 60 s / 3;
  langchain4j 1.x OpenAi/Anthropic/GoogleAiGemini/Ollama ChatModel 60 s read / 2 (other providers, streaming models and
  0.x: not known); Spring AI 2.x over openai-java 60 s / 3 and anthropic-java 60 s / 2, 1.x a RetryTemplate of 10
  attempts (`spring.ai.retry.max-attempts`) with Spring Boot's client timeout (not known); quarkus-langchain4j 2.x 10 s;
  Ktor CIO 15 s, OkHttp engine 10 s, with HttpTimeout installed none; RestTemplate and WebClient none; ky 10 s; got none.
  A framework's version and provider are read from the build files (pom.xml, build.gradle, libs.versions.toml) and its
  properties from application*.properties/yml. A client known but whose default timeout is not (a version, provider or
  engine not checked) is counted as "client read, default timeout not known" and never flagged; any other client is
  counted as not read, never guessed.
  - `timeout_none`: no effective timeout. A timeout written as a name is read from the file: a constant's value, or no
    timeout when an attribute is None unless configured (`self._t = t if t > 0 else None` with a default of 0). Read as
    set: a client a repository function hands out whose body sets `.timeout(` (reqwest; a function picking among such
    clients is read through them), the client built nearest above the send in its own function, `asyncio.wait_for`
    spanning lines, and a deadline around every caller of the sending function (asyncio.wait_for / asyncio.timeout, a Go
    context with a timeout). A Go request's context is followed up its callers (`deadline_hops`, through helpers that wrap
    it): set when every path sets context.WithTimeout/WithDeadline (a runner wrapping each call); a path from
    context.Background()/TODO() or a request's own context, or a path not read, keeps the finding. A send handed as a value
    to a function whose loop waits on each item under asyncio.wait_for (a stream read chunk by chunk) is bounded there.
    Also set: `asyncio.wait_for(call(...), 30)` with the timeout positional, and a Rust `timeout(d, call)` when the file
    imports tokio's (`use tokio::time::timeout`). A retry option written as a constant in capitals (`maxRetries:
    MODEL_CALL_MAX_RETRIES`) is read from its number, in the file or in the one other file that assigns it. A retry
    handler that checks a transient/retriable marker tells errors apart.
    An httpx `AsyncClient(...)` built in the file (imported by name) is read like `httpx.AsyncClient(...)`. An abort signal counts only when a timer is on it (AbortSignal.timeout, setTimeout + abort):
    the caller's cancel signal handed on bounds nothing; a timer helper handed a named value (`withTimeout(CHAT_TIMEOUT_MS,
    signal)`) is read through the name. A framework whose defaults are not known (Spring AI) runs on the SDK client the
    repository builds: when every OpenAI/Anthropic Java SDK client built in product code sets a read timeout the file
    states, that is the timeout.
  - `timeout_waiting`: one attempt's bound above `person_wait_seconds` (the library's default, or a timeout the code
    sets; the finding shows it times the client's attempts and the code's own retries), except a reply streamed under a
    timeout the code chose or handed an abort signal (a stop button); a library default on a plain stream still leaves the
    stall before the first token), and a person waits (a route, a Java/Kotlin controller reached
    through its services, an Electron IPC handler (`ipcMain.handle("channel", ...)` or a wrapper of it), a handler
    signature, a chat or bot message handler, a UI write, or a command-line tool's entry: a click/typer command, an
    argparse `main`, a call under `if __name__ == "__main__":`, a package.json `bin` or node-shebang file, a commander
    action, a cobra command, a clap or `src/main.rs` main, a Java/Kotlin main; in the function or a caller up to
    `wait_hops` away). A command-line path that loops over a dataset or a set of files and prints nothing per item is a
    batch, not a wait (`cli_waits` false turns the command-line case off). Where none is seen, nothing is flagged and
    the coverage line counts it.
  - `timeout_short`: a timeout below what a non-streamed reply at the output limit takes at `output_tokens_per_second`
    (`assumed_reply_tokens` with no limit).
  - `retry_stacked`: the code's own retry around a client that retries by default, or own retries nesting on one call
    path (retries in two different callers are two paths, never multiplied together); the finding shows the attempts
    multiplied and the worst-case wait.
  - `retry_unsafe`: the code's own retry with no wait or a fixed wait, or retrying every error (a catch-all with no check
    of the status or the error's kind; tenacity with no `retry=`). Not a retry: a loop over items (`for x in items`, Go
    `range` over a collection) that goes on to the next one after a failure, and a loop whose call's own error check leaves
    it (a tool loop's turns, a conversation loop). A fallback over providers, models, keys or URLs is not
    judged here (each attempt is a different request); it still counts in a stacked chain.
  Fix options (2-3, ranked, with the client's own snippet): a timeout on the client, streaming with a read timeout per
  chunk, a deadline from the caller; for retries one layer only (`max_retries=0` on the client inside the code's own
  retry, or the SDK's retries alone), retrying only 429 / 5xx / overloaded / timeouts with jittered exponential backoff
  that honours retry-after. The coverage line says how many send lines had their client read, how many set a timeout in
  code, use a default or have none, how many own retries were found, and which were not read and why.
- **Tags** (`finding.tags`): `area` "Model calls"; `rule` (for example "Fails at output limit", "Prompt cache: fixed
  text after changing text"); `impact` correctness / cost / speed / reliability; `evidence` "read from code".
- Settings `[kinds.llm]`: `json_from_text` (true or false), `chars_per_token` and `wide_chars_per_token` (the estimate without tiktoken), `min_cache_tokens`, `min_gain_tokens`,
  `anthropic_min_cache_tokens` (a list of [pattern, tokens]), `thinks_by_default` (a list of patterns), `reasoning_cap_tokens`, `short_cap_tokens`, `room_factor`, `ample_cap_tokens`, `bundle_min_lines`, `string_field_tokens`,
  `max_sites`, `max_callers`; the remedies' `continue_rounds`, `continue_prompt`, `long_text_cap_tokens`,
  `model_max_output` (a list of [pattern, tokens]), `thinking_budget_models`, `structured_output_models`,
  `no_structured_output_models`, `no_forced_tool_models` and `manual_thinking_models` (patterns), `shown_hops`,
  `shown_caller_limit`, `repair_prompt`; timeouts and retries: `timeouts` (true or false), `output_tokens_per_second`,
  `assumed_reply_tokens`, `person_wait_seconds`, `cli_waits`, `retry_hops`, `wait_hops`, `wait_caller_limit`.
- Not yet proven: a stand-in provider that returns a reply cut at the limit, run in the exec container, would move
  `limit_*` from flag to "Problem found".
- **Agent stage** (`kinds/llm/ask.py`, prompt `prompts/llm_ask.md`; paid scans only; off by default). Turn it on with
  `codecop scan --llm-agent`, `[kinds.llm] agent_on = true`, or the hosted setting `agent.llm_questions` (console, API,
  MCP; the runner sets `CODECOP_LLM_AGENT=1`). Off, a paid scan's coverage line says how many places static code could
  not settle were not asked and how to ask them. Static reading stays the first
  pass. What it cannot settle becomes a question for a read-only agent (Read, Grep, Glob):
  - framework calls and clients it could not place (`unread.py`);
  - a file that names a model endpoint with no request read;
  - a read request whose reply leaves its function with no caller tied to it;
  - a cap built elsewhere (a spread, a builder);
  - a model it did not read where a rule depends on it.
  One question covers the places of one function, `agent_sites_per_question` at most. The questions enter the
  pipeline as candidates (`rule` `agent_question`), never as findings.
  - The agent answers the readers' own questions (send line, provider, model or how it is chosen, output limit,
    thinking, stream, stop check, structured output, cache marker, whether a person waits, system prompt range, what
    uses the reply). Each value comes as `{value, at, quote}`.
  - Static code re-reads every citation. The quote must sit on the cited line or the two after it, and the line must
    show the value (a number next to a limit word, a stop reason tested in a condition by the readers' own
    `finish_checked`, a JSON parse that is not a stream line or the response envelope: not a parse of a frame or the
    body read whole by its argument's name (`from_str(&data)`, `JSONObject(response)`), not a parse handed a schema,
    which validates). A limit cited at a parameter's default that every caller passes by name is dropped. A value said to be absent is
    checked against the send's function and the reply's uses. A failed citation drops that value, never the place.
    A limit cited where it is one operand of a sum or product (`(opts.maxTokens ?? 1024) + RESERVE`) is not the limit
    sent and is dropped. A reply said unused must cite a line that takes only the response's metadata (usage, status).
  - Checked values fill a site (a new one for a send static code missed, or the unknowns of a read one). The same
    `_rules`, fixes, options and open questions run on it. A finding static code already raised at that place is not
    raised twice. A reply whose text nothing reads raises no limit or reasoning rule; a parsed reply is never "used as
    complete" (a parse of structured output still decides what a cut reply does). One JSON parse is one finding: the
    parse a static finding names (the same line, or a call of the function that holds the agent's parse) is not raised
    again, and several sends feeding one parse are listed on one finding.
  - Findings keep their reason codes (flag only). They carry `llm.agent` (the citations and what was dropped),
    `outcome.evidence.read_by: agent` and the state "Read by agent, citations checked, not tested".
  - Tiers: the fast tier first (`agent_fast_first`). Its answer is kept when its checked values raise a finding, or
    when every place is answered `sure: high` and complete. Otherwise the question goes again to `agent_tier`.
  - Money: queue kind `kind_llm`, one question one unit (3 per call), priced from the ledger over every call
    (`EVERY_CALL`, the floor of small calls), with the kinds' questions. They come after the reading passes, the finder
    questions and one proof, inside the discovery share. Without a ledger price, `cost_per_item_usd`.
  - Answers are stored with the prompt version, so a later scan or a copied out dir reuses them. A free scan
    (`--no-agent`) asks nothing; with no stored answers it is exactly the static scan.
  - Coverage (`kinds/llm-agent.json`, one clause in the kind's coverage line): places queued, asked, answered (not a
    request), values checked and dropped (with why), findings. Places not asked are counted by reason (budget, usage
    limit, free scan, `agent_max_questions`), and places whose call failed by its failure (`failed: structured output
    retries`, `failed: turn limit`, ...): a failed call never stops the others, and a failed fast-tier call's questions
    go to `agent_tier`; only the run budget or the plan's usage window stops the stage. Values the prompt allows to be
    null are nullable in the reply schema (the code checks every value anyway), so a null does not make the agent CLI
    retry the whole answer.
  - Settings: `agent_on`, `agent_tier`, `agent_fast_first`, `agent_call_usd`, `agent_sites_per_question`,
    `agent_tool_calls_per_site`, `agent_max_questions`, `agent_parallel`.
- **Agent check of shown findings** (`kinds/llm/verify.py`, prompt `prompts/llm_verify.md`; on with the agent stage and
  `verify_on`, default true). After worth, each finding ranked high or medium (`verify_levels`), in rank order, goes to a
  read-only agent told to prove it wrong or negligible: the value set elsewhere (an injected client, a settings default,
  a wrapper or framework default, a deadline around the call), not a real retry or loop, a probe, test or hand-run call,
  a reply short, streamed or checked by design. It follows callers and builders. Findings of one file share a call
  (`verify_per_call`). The question that decides each finding is the finding's `check` when it has one, else the rule's.
  - Answer per finding: `verdict` (holds, wrong, negligible, unsure), `reason`, `check` (what a coding agent should check
    first), `citations` `{at, quote}`. Static code re-reads every citation (the agent stage's check); `wrong` or
    `negligible` with no citation that holds counts as `unsure`.
  - Effect, the finding never dropped: wrong or negligible -> worth low (signals `agent_wrong`, `agent_negligible`, why =
    the reason and its citation); unsure -> medium, the reason added to `doubts` (class `agent_unsure`); holds -> level
    kept (a medium finding whose doubts it cleared with a checked citation -> high). The finding carries `verified`
    {verdict, reason, check, citations, by: "agent, citations checked", level_before}.
  - Money: queue kind `kind_llm` through the run budget and ledger, in rank order, so the budget stops the least
    important checks; answers stored per finding (the claim, the text of the files it names, the prompt version). A failed
    call never stops the others. A free scan asks nothing; with no stored answer it writes exactly what it wrote before.
  - Coverage (`kinds/llm-verify.json`, one clause in the coverage line): "checked N of M shown findings by agent (verdicts);
    K not checked (budget, usage limit, failed: ..., verify_max_findings)".
  - Settings: `verify_on`, `verify_levels`, `verify_tier`, `verify_fast_first` (off by default; on, the fast tier's answer
    is kept only when the claim holds with a checked citation), `verify_per_call`, `verify_tool_calls_per_finding`,
    `verify_call_usd`, `verify_max_findings`.
  - `check` is required in every answer; an answer with none takes the finding's own `check` (never empty).
  - A finding the judge (below) settled is not checked again: verify checks only what the judge did not answer.
- **Agent judge of call sites** (`kinds/llm/judge.py`, prompt `prompts/llm_judge.md`; on with the agent stage and
  `judge_on`, default true; runs before verify). Every call site found (a wrapper's send with its callers, or one
  function's requests; requests the agent stage found and calls through a framework not followed) goes to a read-only
  agent with the values read there and the static findings as hypotheses to test (listed by place, with no rank). The
  prompt carries the issue rules and what makes one worth doing or negligible ("would a maintainer accept a pull request
  for it?"), with a test per rule family: timeouts by what a hang blocks (a lock, a running-task or concurrency slot, a
  per-account or queue "running" flag that refuses new work, a worker, or a request the platform does not bound: worth
  doing, citing the line that holds that state; a command or script run by hand, a model server on the person's own
  machine, a streamed reply the person can stop, a platform limit or request deadline the agent cites: negligible),
  retries by what a repeat costs, JSON parses by what a failed parse does after any salvage (a fallback is negligible
  only when it gives what a correct reply usually gives or the person sees the failure and can retry; a fallback that
  silently changes the outcome, such as a classifier's fallback class, an empty review or a feature quietly off, is
  worth doing; an error recorded per item is not handling), output caps by the value where it is computed against the
  reply the prompt asks for.
  - Answer per call site: `issues` [{rule, site, claim, worth (worth doing | negligible), worth_why,
    may_be_wrong_because, doubt_strength (none | weak | strong), check (never empty), citations, finding (the static
    finding it confirms, or null)}],
    `rejected` [{finding, verdict (wrong | negligible), reason, check, citations}], `no_issue`.
  - Static code re-reads every citation: an issue whose first (decisive) citation fails is dropped and counted; a
    rejection whose citations fail is unsure (medium at most, the reason as a doubt).
  - Effect: a static finding confirmed worth doing -> high, or medium when `may_be_wrong_because` names a doubt, or low
    when the agent says that doubt is strong (class `agent_likely_wrong`); timeout_waiting at most medium (a library
    default still ends the wait). Confirmed negligible or rejected -> low with the agent's reason, only when that reason
    states a fact (a few words, not only "rare" or "minor") and, for a rejection, a citation holds; otherwise the agent's
    word does not lower it (high -> medium, class `agent_unsure`). An issue static code did not raise is a new finding (evidence
    "read by agent, citations checked"), ranked the same way. Each judged finding carries `judged` {verdict, claim,
    worth_why, may_be_wrong_because, check, citations, by, level_before}.
  - Money: as verify (queue kind `kind_llm`, run budget and ledger), call sites with shown findings first, then hotter,
    then larger; `judge_units_per_call` per call; answers stored per call site (its prompt text, the text of the files it
    names, the prompt version). A free scan asks nothing and writes what it wrote before.
  - Coverage (`kinds/llm-judge.json`, one clause): "judged N of M call sites by agent (C confirmed, L lowered, A added);
    K not judged (budget, usage limit, failed: ..., judge_max_units)".
  - Settings: `judge_on`, `judge_tier`, `judge_units_per_call`, `judge_sites_per_unit`, `judge_tool_calls_per_unit`,
    `judge_call_usd`, `judge_max_units`, `judge_not_followed`.
- **Worth** (`worth.py`): every finding is rated `worth.level` high, medium or low, from code the kind already reads, so
  the findings worth doing are listed first. High: the rule's pattern holds and no doubt is known. Medium: a real pattern
  with one or more named doubts (below); shown after the high ones, never collapsed, with "May be wrong because <why>.
  Check: <what to check>". A low signal wins over medium. Low, with a plain why: a request in a script a developer runs by hand (a
  scripts/hack/playground folder, or a tools/dev folder at the root, that no route, worker, schedule, product caller or
  product import reaches); a cut reply used as complete under a cap written as a named constant whose comment says why
  that size was chosen; the same under a cap read from configuration whose value the code does not write, the prompt
  filled elsewhere; a schema-bound reply under a cap of at least `worth_structured_cap_tokens`; a prompt-cache saving
  under 4 x `min_gain_tokens` on a path not known to run often; calls one at a time (or one embedding per request) in a
  loop over a literal list, a constant or a literal count, with no inner loop between it and the call (modes x a count
  is not small); a long wait the code chose for a model server on the person's own machine (its address or name in the
  sending function's code, not its comments); a timeout finding (timeout_none, timeout_waiting) whose only known path is a
  command or script a person runs by hand (a command-line entry, script code; `by_hand`) - a server, request handler,
  worker, queue consumer, schedule or per-item batch on the path keeps it; a finding with a strong doubt (below,
  `strong_doubt`). Never low, whatever matches: a reply that fails or goes
  on with a default for a person who waits (a route, a desktop command, a command line), outside a hand-run script; a
  reasoning model's cap; high or critical severity. Low before any of these: a request in a function nothing in the product names
  (no caller, only tests name it, or every function naming it is itself named by nothing; a function registered by a
  decorator, annotation, attribute or `export default`, a convention name such as `main` or a route verb, and any
  finding with a traced entry point are never this). A rule worth.py does not know is high. Low findings stay counted
  and keep their state; the report collapses them under "N more, lower value". Settings: `worth_structured_cap_tokens`,
  `worth_script_dirs`, `worth_root_script_dirs`, `worth_max_files`, `experimental_rules`.
- **Check and doubts** (`doubts.py`): every finding carries `check`, the rule's question a coding agent answers by reading
  the code before fixing (to tell a real finding from a false positive; for `timeout_none`: is a timeout set on the
  client where it is built, injected, or by a wrapper or framework default?), and `doubts` `[{class, why, check}]`, empty
  when none is known. A finding that would be high with a doubt is medium (`worth.signal` doubt, `why` the first
  doubt's). Doubts read from the finding's own data: an output limit set outside the code whose value was not read
  (`cap_not_read`, the limit rules), a reasoning cap where the code names no model (`model_unknown`), a stacked retry
  through a loop with no attempt count, which may go over providers or items (`loop_not_a_retry`), a timeout_none whose
  path was not read: no route, worker, schedule or command found (`path_unknown`), a timeout_waiting bounded by a library
  default, named with its value (`library_default`). Strong doubts (`doubts.STRONG`: `loop_not_a_retry`,
  `agent_likely_wrong`) say the finding more likely does not hold: low, not medium. Rules add more with
  `add_doubt(finding, class, why, check)`. The precision bar (at least 50% worth doing, under 20% wrong) is measured
  over high and medium together. Shown in the report, the console (one line under the finding, the whole on hover and
  on the finding page), the API and MCP finding (`worth {level, why}`, `check`, `doubts`), and the hand-off.
- **Experimental rules** (`experimental_rules`, `[kinds.llm]`): a rule whose findings have not yet held up on a clean
  hold-out is experimental. Its findings that no other signal lowers are rated low with the why "experimental rule:
  lower measured precision": listed after the others, still counted, never dropped; high or critical severity stays
  high. The bar to leave the list: on a clean hold-out (repositories picked and labelled before any scan, not used to
  build the rule), at least 60% of the rule's findings are worth doing by hand verdict. Default list: `limit_fails`,
  `limit_default`, `limit_cut`, `reasoning_cap`, `serial_calls`, `batch_api`, `embed_one_by_one`, `handler_inline`,
  `cache_order`, `cache_unused` (the cache rules have too few labels to judge), `timeout_waiting` (most of its
  findings were negligible or wrong on a clean hold-out). `[]` lists every rule first.

## 9j2. The listed kind (an entry missing from a list)

`cli/src/codecop/kinds/listed/`. A repository's fix history shows lists that keep being forgotten: a migration file that
runs only when it is registered, a page path that must be in an allowlist. Where a learning from that history
(docs/learnings.md, "From the fix history") carries a rule "every A must also be listed in B", this kind reads both
sides on every scan and reports each A that B does not name. It has no call sites, asks no agent and runs nothing.

- One finding per missing entry, at the entry (the unlisted file, or the line of the entry): "`<name>` is not listed in
  `<B>`", with "Similar to a past fix: <the learning's title> (<n> fixes: ...)" and how many are listed.
- State `not_judged`, reason `listed.missing_flag_only`, harm correctness: read from the code, never a proven fix. It
  counts as "read from code, not tested", not as "couldn't be tested".
- The rule is evaluated from the files each time; the model that wrote the learning only proposed it. A rule under which
  more than 10% of the A's would be missing (or with fewer than 5 A's) is not used, so nothing is reported from it.
- A scan of a change (`--changed-since`) reports only the entries of the files the change adds or touches.
- Part: code. Off with `--skip listed`, or `[learnings] history = false`.

## 9j3. The smaller kind ("Could be smaller": code the repository could lose)

`cli/src/codecop/kinds/smaller/`. Prefix `CS`. A short list of the places where a repository could lose code, read from
its call graph with no model: hints, never findings. Nothing here fails a check, raises a severity or is counted with
the slow or wrong findings; the list rides in findings.json under `kinds.smaller.items` (the whole document in
`<out>/smaller.json`) and the console shows it on the Full repo scan page.

**The call graph** (`cli/src/codecop/callgraph.py`, `callgraph.json`): written in a scan's out dir by this kind, and
beside `archmap.json` by `codecop arch build`. Every function and method of a language with a call graph (Python,
TypeScript and JavaScript, Go, Rust, Java): file, name, lines, flags (`t` test, `e` entry point, `x` exported, `m`
method, `i` inline, `a` abstract, `M` module code, `f` called by a framework), callers and callees by id, and for a
body of 60 tokens or more a duplicate fingerprint (a one-permutation MinHash of its 6-token shingles, comments left out,
every literal one token). Also the commits that touched each file in the last 180 days, and the files set aside (built
or bundled output by the same rule the other kinds use, generated headers, files over 1.5 MB). `.vue`, `.svelte` and
`.astro` files are not parsed (their script blocks are read as text only); the kind's coverage line counts them.
Bounded: at most 400,000 functions, ids instead of names for the edges; a repository of about a million lines writes
tens of megabytes at most and takes well under a minute.

**Four finders** (`kinds/smaller/finders.py`):

| Item | What | Lines it removes |
|---|---|---|
| Two files that are copies | 3 or more near-same functions between the same two files | the second file's copied functions |
| Near-duplicate functions | bodies 70% the same or more (Jaccard of shingles), clustered; test helpers included | all copies but the largest |
| Unused function or export | no caller in the graph and the name read nowhere else (source, templates, configs) | the function |
| Long file or function, edited often | a file at the repository's 98th percentile (300 code lines at least) or a function at its 99th (80 lines of its own at least) | none: a split moves code |

Guards, each from a measured false positive: a copy declared on purpose (a header saying byte-identical, kept in sync,
vendored or copied from; or a test that names both files near "identical", "differs" or `cp`) is never listed; for
unused code, nothing a framework or the language calls (dunder and framework names, decorated or attributed functions,
trait and interface methods, Go methods, non-private Java methods, object-literal keys, `visit_`/`handle_`/`on_`
handlers, methods looked up with `getattr(self, f"...")`, methods of classes that implement a library's interface),
entry points, tests, built or bundled files, names in `__all__`, and the public API of a package others install (a
`package.json` that is not private and names an entry, a `Cargo.toml` with a description and a licence, a Go package
outside `internal/` of a module named for a host).

**Ranking**: lines removable × the kind's measured precision × (1 + log2(1 + edits in 180 days)); a split counts 3% of
its lines over the percentile and at most 3 splits are listed. At most 15 items; an item scoring under the floor (50) is
not listed, so an empty list ("Nothing here clears the bar") is a normal result for a clean repository.

Each item: where (path:lines), what in plain words, what to do in one line, about how many lines it removes, how often
the file was edited, and a task for a coding agent: the files, the action, the lines expected to go, and the check
"the repository's tests still pass". A deletion or a merge is a small task; a split is marked as a larger one. The MCP
`scan` tool lists the items with their tasks; the console copies a task with one button.

Not listed on purpose (each was mostly wrong when measured): wrappers, single-implementation interfaces, options nobody
passes, back-compat code, repeated literals, comment classifiers, test-assertion checks.

- A scan of a change lists nothing here; a change gets two hints from `what_to_prove` instead (docs/mcp.md, "Could be
  smaller").
- Part: code. Off with `--skip smaller` or `[kinds.smaller] enabled = false`; `max_items` (15) and `floor` (50) under
  the same table.

## 9k. The ui kind (the frontend part: interactive elements, rendered)

`cli/src/codecop/kinds/ui/`. The scan's `frontend` part (`--parts frontend`; not in the default parts yet). Prefix `U`.
Its harm is `correctness` ("Frontend bug"): an element a person cannot use as meant. Only a problem the render sandbox
**shows** (a screenshot and a JSON probe) is a finding that can fail a check; one that is predicted and not shown is
listed as "not proven" and never blocks.

- **Scenarios** (the finding's `scenario`): `overflow`, `covered`, `dead_handler`, `stale_state`, `missing_loading`,
  `wrong_request`, `keyboard`, `other`.
- **The element id** (`element`): `route › component › <Tag> "label"`, no line number, so it survives edits.
- **Reason codes**: `ui.shown` and `ui.shown_on_base` (Problem found: shown, the second also on the base commit),
  `ui.not_proven` (predicted, not shown), `ui.checked_fine` (rendered and checked), and the reasons an element was not
  rendered or not reviewed, used by coverage too: `ui.needs_database`, `ui.render_setup_failed`, `ui.out_of_memory` (the render container was
  stopped for memory; coverage names the limit and `[kinds.ui.render] memory`), `ui.no_render_method`,
  `ui.render_timeout`, `ui.generated_file`, `ui.budget`, `ui.not_applicable_by_profile`.
- **Evidence**: `evidence.artifacts` `[{kind: screenshot|probe, path, sha256, bytes, content_type}]`, files under
  `<out>/ui/artifacts/<finding id>/`. `codecop push` sends them with the bundle (`[push] artifacts`, `max_artifact_bytes`);
  the API, `codecop mcp`, the CLI and the console give each a URL and a probe's JSON.
- **Product profile** (`<out>/ui/profile.json`; a repository setting when hosted): mobile, dark_mode, languages, rtl,
  keyboard_heavy, primary_widths, each with value, source (`inferred` or `user`), confidence and signals. A check
  that does not apply to the product is not run and says so in coverage; it is never "fine". A field inferred with low
  confidence is asked once; the answer is kept with source `user`. Mobile is never inferred as yes nor asked: the phone
  width (390 px) checks, predictions and probes run only when a person set it.
- **Render profile** (`<out>/ui/render_profile.json`): how each route or component is rendered (a component harness or
  the dev server with stand-in responses). Stored, shown and editable; reused by later scans.
- **The pipeline** (both modes; a PR check takes the changed elements and the places that use a changed component, a
  full scan every element): the render profile (the stored one, else the agent builds it, step `ui_render_profile`) ->
  the generic checks at the widths and themes the product profile allows -> the agent review (step `ui_review`: every
  changed element, or a full scan's elements ranked by reach within the budget; per element a predicted failure and the
  state that would show it, or fine. When the budget cannot cover them all, whole files go in order of likely user harm:
  editable controls whose handler transforms the value, save and destructive controls, forms that send what is edited,
  and how many changed controls the file has; a file with a rendered element counts `[kinds.ui] rendered_weight` times
  (default 2), and the render profile step is given the riskiest files first) -> a probe per prediction (step `ui_prove`), run in the render container -> findings.
  A probe sets `passed: false` only from what the page did; mocks set preconditions, never the failure. A probe that
  passes disproves its prediction (no finding). One finding per element: blocked (`ui.shown`) when a generic check or a
  probe showed a problem, else not_judged (`ui.not_proven`). Predictions with one cause (the review's `where`: the same
  file and lines within `[kinds.ui] cause_lines`) on several elements are one finding, whose `also_at` lists the other
  elements; coverage still gives each element its own state. Different causes never share a finding. Findings are ranked by harm x reach x certainty x likelihood (`rank`).
- **Severity and likelihood**: the severity (`high`, `medium`, `low`) is the harm's, one step lower when a user is only
  possibly hit and `low` when unlikely (`likelihood` {level: likely|possible|unlikely, why}). Read from what the run
  keeps, no agent call: markup gated on a development or demo condition, a browser default no handler overrides
  (unlikely); a state that needs a request to fail for a reason the user does not cause, that failure right after
  another step succeeded, input while a request is in flight (one: possible, two or more: unlikely). A user's own
  rejected input is a normal path. The `consequence` line names the limit first ("Only after a request fails: ...").
  By default the report and the PR comment list shown problems rated high or medium whose level is likely; the rest is
  one line of counts with reasons, its rows on demand (and `low_value` in findings.json `default_view`).
- **Files** (`<out>/ui/`): `review.json` (the answer per element), `prove.json` (per prediction: its probe and what it
  showed), `render/` and `prove/` (the renders), `coverage.json` (one state per element, the counts, the steps' counts).
  Answers and probes are kept in the verdict store: a later run on the same code replays them without a call.
- **Settings** (`[kinds.ui]` of codecop.toml): `review_per_call`, `prove_per_call`, `review_call_usd`, `prove_call_usd`,
  `max_problems_per_element`, `max_proofs`, `probe_repairs`, `profile_focus`, `rendered_weight`, `generic_findings`, `compare_base`
  (default false: a PR check runs each shown probe on the base commit's files too, and a problem there before the
  change is `ui.shown_on_base`), and `[kinds.ui.render]` (the render sandbox's settings, uirender.DEFAULTS). Among them
  `local_packages`: folders of packages already installed on the host, for a package a registry will not serve the
  sandbox (a private registry): the staged package.json and npm lockfile leave it out (the dependencies it brings become
  the app's own), and after the install the folder is copied into the staged node_modules (the source is only read; npm
  lockfiles only for now). Coverage names them ("rendered with local packages"). Two more ways for such a package:
  `npmrc`, the path of an .npmrc for the private registry (or `CODECOP_NPMRC_FILE`; never `~/.npmrc` implicitly, and
  never a path named in the repository's own codecop.toml). It is read at install time only, handed to the install
  container as its user npm config, and removed with npm's logs before any repository code runs; the install output
  is redacted. `package_sources` (`[{name, repo, subdir, ref}]`, `repo` a local path or a git URL): the source is
  staged, its dependencies installed, built and packed in a no-network container, and the tarball is unpacked in
  place of the registry's version (left out of the lockfile); coverage names the commit and version used. With
  neither, a failed install lists the packages the registry refused (name, host, status) and says how to supply them.
  Hosted: repository settings, Frontend, Private packages (the .npmrc in the console only, held in the vault, sent
  only to the install step, whose network then reaches only the hosts it names plus the public registry; package
  sources from connected repositories of the organisation).
- **Counts**: the report's "N elements" line counts the scope (a PR check: the changed elements and the places that use
  a changed component), the same number as the coverage line. A prediction with no probe says why (render setup failed,
  the budget, the probe limit); a top-up is offered only when a probe could run.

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
   probe and test routes cold; health checks and middleware warm; command-line, start-up and test code cold; a desktop app's
   command (`#[tauri::command]`) is once per user action with one user per install, so it gets no request range and stays
   unknown; a clap subcommand's match arm is a command-line entry named by the subcommand), a schedule the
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

## 10a. The review before a fix is called proven (every kind)

A measurement says the fix is faster with the same output on the data and the call it was given. It cannot say that the
data gets that large, that the result is used the way the fix assumes, that the fix is not already there, that the code
runs on a server, or that the saving is worth anyone's time. So after the measurement, and before a finding of any kind
may be `fixed`, a read-only agent reads the code behind it (`cli/src/codecop/sceptic.py`) and answers seven questions,
each with a `path:line` that must exist (an answer without one counts as unknown):

| question | answers | what a bad answer makes of the finding |
|---|---|---|
| `input`: can the measured size or situation occur (caps, limits, constraints, pagination)? | reachable, not_reachable (`max_size`), unknown | not_reachable: set aside. unknown: `not_judged` / `needs_production_fact` with the size question |
| `use`: what the code does with the result, and whether the fix keeps it | same, changes_behaviour | set aside |
| `exists`: is the fix already there (an index that serves the statement the same way, a key, a caller's timeout, a cache), or the same fix as a finding measured before it? | no, yes | set aside |
| `runs`: where the code runs and how often | server_request, background_job, startup_or_migration, library_api, test_or_script, client_code, vendored | client_code, vendored, test_or_script: set aside |
| `deliberate`: does the fix remove something done on purpose? | no, yes (`stated` when the code gives the reason) | reported on the finding; with `stated`: `blocked` / `review_fix_not_proven` |
| `variants`: branches, fragments or arguments that were not measured | none, yes | `blocked` / `review_fix_not_proven`, naming what was not measured |
| `value`: worth a maintainer's time at the reachable size and rate? | yes, negligible | `nothing_to_gain` / `negligible_gain` |

Set aside is `nothing_to_gain` / `review_not_a_finding` ("Not a problem here"): kept in findings.json with the answer
that decided it, never listed as a problem. Every answer clear: the finding stays `fixed` and carries `review`
(`{verdict, answers, model, at}`), which the console shows as "Why we believe this" on the finding page and the MCP
finding tool prints. The mapping is one table (`sceptic.RULES`); the first matching row decides.

**One gate for everything shown** (`cli/src/codecop/showgate.py`). Rules, hunts and the bench propose and measure; the
review decides what is shown. It reads every item headed for a shown state, not only measured fixes:

| path | what is headed there | the questions that decide |
|---|---|---|
| fix | a measured fix with the same output (Fixed) | all seven, as above |
| trade_off | a fix measured faster with a cost elsewhere, or with the cost to writes not measured | all seven; a part not proven leaves it the trade-off it is |
| problem | a measured problem with no working fix: "Problem found, no fix yet", a blocked Correctness bug or Fails at scale | `input`, `exists`, `runs`, `value` (is the problem real); the questions about a fix it does not have are not asked of it |

With no answer, each is `not_judged` / `measured_not_reviewed`, "Measured, not reviewed yet": listed apart from the
findings and in none of their counts (a Fails at scale not reviewed is not counted). A blocked item with nothing measured
is proposed (`not_judged`), never "Problem found". Owner questions (`checks.py`) are asked only about an item with a
measurement; the tenancy rule keeps its own condition. A verified loop batch (`loops.json`) is a fix like any other: it
gets the same review (`loopgate.py`) and is "Measured, not reviewed yet" without an answer.

**Context facts** (`context.py`, `<out>/context.json`, built once from the inventory). Facts the code states, each with
the `path:line` that shows it: a file's role (a `"use client"` module; a migration, seed or script path), an entry
point's text cap (`max_length` on every text field of its request), how many items a loop sees (a framework list's page
size or no pagination, a literal batch size, a LIMIT / `.limit(N)` / `take` / `[:N]` on the read it iterates with a
placeholder or name resolved to every caller's literal or a constant, a parameter or record field every caller fills with
a literal list), primary and unique keys (each with its line; a partial key's WHERE; keys added by SQL a migration runs,
Django `AddConstraint`, Sequelize `addIndex` and model `indexes`, Liquibase `createIndex` / `addUniqueConstraint`),
row-level security (SQL files and the SQL a migration's code runs), lock lines, error handlers, decision notes
(`ctxread.py` holds the readers added to the existing ones). Before the review, `ctxgate.py` checks each item against
them: a race in code that runs once, or a loop in browser code, is set aside; an item measured past the text cap its
entry point states is too small (below the size its saving matters from) or a fix for the review; a tenancy rule whose
every table row-level security scopes (the membership table, a unique key of the tenancy column and a user column, aside)
is set aside; a regex fix whose slow input cannot reach the call (the code removes every whitespace first) is not judged;
a measured statement that reads none of its call site's tables is proposed. Each move names the fact and its line
(`evidence.context`). A fact no reader established is unknown: it never moves an item, and an owner question is asked
only about such a fact: not about request text when the regex runs on an error's text or a model's output (max_tokens),
not about a race the review noticed on a flag a partial unique key guards. The questions the code answered are listed
with their fact in `checks.json` (`answered_by_code`). A review answer with a line is asked as "the review says ...: is
that right?", since the owner may correct it. The review reads the facts about the item's file and tables with the item.

The review spends from the scan's run budget (ledger step `review`), several findings of one file or directory in a
call. It runs last, but its money is kept first: the plan keeps a reserve for it inside the total (`review: $1.00 kept
for it from now on`), the estimate per item times the items already headed for a finding (at least two calls, at most
`reserve_share` of the budget, never so much that the measuring steps cannot make one call), and the extra proofs and
top-ups spend only what is left beside it. It is not skipped because the steps before it spent the budget: it may pass the scan's budget by the run's bump (`[agent] bump_usd`, 10; never on a budget of
zero), which it shares with the proofs of leads rated worth doing; only past that are findings left "measured, not
reviewed". An answer is stored in the out dir's `agent_verdicts.json` under the finding's fix and measured size, the content
of its file and the prompt, so an unchanged finding is not asked about again. With no agent (`--no-agent`, a free pass)
or past that allowance, a measured finding is **not** called fixed: it is `not_judged` / `measured_not_reviewed`
("Couldn't test: measured, but the code behind it was not reviewed yet"). `codecop scan-review` runs the review on a finished
out dir (nothing is measured again); `codecop report` applies the stored answers and asks nobody.

Settings, `[review]` of codecop.toml: `enabled` (true; false calls a measured fix proven without the review), `model`
("balanced": a tier or a model id), `max_findings` (500 a scan), `per_call` (4), `call_timeout_s` (900),
`over_budget_usd` (the older name of `[agent] bump_usd`, used while that is not set), `est_usd_per_fix` (0.04: the
plan's line until the repository's own ledger has review calls), `reserve_usd` ("estimate", or a number: what the plan
keeps for the review), `reserve_share` (0.5: the most of the budget the reserve takes).

Measured wins first. The review reads the measured improvements whose same-output check passed (fixed, trade-offs,
reads verified with the write side not measured) before the measured problems with no fix, best value first (the share
of reads the fix removes, times how often it runs); a problem's batch is asked only while the budget without the bump
covers it. A multi-engine scan makes one budget plan for every engine (`budget_split.json` in the scan's out dir, shown
in the run summary): after every engine's free first look, the reviews of every engine's measured wins are kept first,
best value first across engines while they fit the budget; the rest is shared by weight (measured candidates and
statements on request paths). Each engine plans with its share; the other engines leave it alone until that engine's
review is done, then what it did not spend is theirs. An engine waits at most `[scan] split_wait_min` (120) for the others'
first look. A win the money did not reach says "Measured, not reviewed yet: budget" and is the first part of a top-up
(`reviews`). The review's share in the extra proofs counts every measured win in full and the measured problems at most up
to `reserve_share` of the budget, so a long list of problems never leaves no money for one proof. An engine-independent
finding another engine of the same scan already reviewed takes that answer.

Not reviewed: the index advisor's table suggestions, and loop and group batches (they are not findings).

## 10b. The hunt: an agent reads the code for leads (every paid scan)

Rules catch one syntax of a bug; the same bug in another shape (the read in a helper of another file, the check and the
insert in two functions) is missed. Once per paid scan (`[hunt] on`, never on `--no-agent`), before the kinds' rules,
one read-only agent call (`hunt.py`, prompt `prompts/hunt.md`) reads the entry points and returns leads: a scenario,
`path:line` of the read, the write and the act, tables, columns, the trigger and a proof sketch. Every cited line must
exist (heat.cited) or the location is dropped; a lead left with none is dropped. `<out>/hunt.json`; a hunt of the same
commit and prompt is reused, never paid twice.

**A lead is never a finding.** A lead of `check_then_insert`, `read_modify_write`, `next_number` or `act_without_claim`
enters the transaction kind through `pipeline.candidates()`: a rule candidate at the lead's statement is tagged `hunt`; else
one is built with `rules.candidate()` from the inventory statements at the cited lines (within `site_window` lines),
after the rule's own safety checks (a unique key, an upsert, a lock, a compare-and-set, serializable, a claim before the
act, an idempotency key: already safe). Shape checks the rule makes because it cannot see the link (the result of the
read tested between the read and the insert, both in one function) are what the lead states. The verifier and the review
then decide as for any candidate; candidates a lead named run in slots of their own (`[hunt] max_lead_scenarios`, 20) on
top of `max_scenarios`, their time on top of `max_seconds`: a lead never takes a rule candidate's turn. Every other lead (no verifier for it, no statement at the cited lines, set aside by a rule's check)
stays `not_judged` / `transaction.claimed`, "proposed, not measured", with the reason, in the leads list only: never
fixed, never a correctness bug, never counted.

Budget: the hunt is one item of the run's plan (queue kind `hunt`, one unit per pass, asked first) through the run's
ledger: every pass is a call there, all passes together capped at `[hunt] budget_usd` within what is left of the run
budget. Settings `[hunt]`: `on` (true), `tier` (opus: a tier or family name, or a model id), `passes` (1: more reads
of the code, their leads merged one per site, within `site_window` lines), `budget_usd` (3.5, est. at API rates, every
pass), `max_leads` (12 a pass), `tool_calls` (60, the reading budget the prompt states), `site_window` (6),
`plan_files` (200: the rows of the reading plan a prompt lists; 0: no plan), `more_passes` (12) and `more_pass_files`
(24): after the planned steps of a whole scan, while the budget covers one more pass, reading passes (general hunt,
checklist, then the database hunt while files with call sites are left) over the server files no pass opened, best
first, at most `more_passes` of them, each listing `more_pass_files` files (`readmore.py`; `codecop hunt --only more`),
a kind of pass no more once `more_stop_after` (2; 0: off) of its own passes in a row found no new lead rated worth
doing, and none once every kind has stopped so.
Their leads are proved and reviewed with what is left. The plan prints how many such passes the budget buys and the
server files all passes read (est.); the coverage says why files stay unread (the pass limit, the budget).

Reading plan (`huntplan.py`, whole-repository hunts): every entry point's own code is read once before any area twice. The
prompt lists, ranked by what discovery knows (writes, then money-like names and tables, then entry points with
statements), the files that send each entry point's statements (its handler when it sends none), one file serving every
entry point it can; each pass gets the plan less what the passes before it opened. An entry point no pass reached is
reported as not read for budget, with the estimate of the hunt passes that would read it. `codecop scan --top-up --budget
N` spends N only on what the last scan left for money (`<out>/budget_short.json`: entry points not read, questions not
asked, leads not proven or reviewed, a pass skipped): the stored hunt is continued over the plan's files no pass opened,
its leads and reads kept; every stored answer is reused.

What the hunts cover (`huntscope.py`, the same for the general and checklist passes, the provers and the likely tier):
- `--only` / `--skip`: the database pass runs only when the scan's kinds include `transaction`; the general and checklist
  passes when they include `transaction`, `loop` or `calls` (the kinds that measure their leads). `--only regex` or
  `--only query` hunts nothing, proves no lead and reviews no lead. `--parts` also picks the passes: the database pass
  and the replica prover are the `database` part's, the general and checklist passes and the general prover the `code`
  part's (with `--parts code` the general prover runs without the transaction kind).
- A pull request (`codecop scan --changed-since`, the hosted pull-request check, which runs that command): the passes read
  the change, not the repository. The places are the changed lines, the innermost functions holding them, and the
  functions one call away (callers and callees in the call graph of `changed.py`); a function reading a table whose
  definition changed; a changed file of a language with no call graph, whole. The prompts list them. A lead is kept when
  one of its own lines (act, write, read, function) is in a place, or when a line it cites on its path is changed code;
  the others are listed in hunt.json `out_of_scope`, never measured, proved, reviewed or posted. The scope is in
  `<out>/hunt_scope.json` (removed by a full scan); a stored pass is reused only for the same scope. A change with no code
  hunts nothing. `[hunt] pr_whole_repo` (false): a pull request hunts the whole repository, as a full scan does.
- What is the change's own (`prowner.py`): a lead or finding with a cited line on changed code (its own lines, the
  function holding them, or a call on its path from an entry point, so a new caller counts), or one the base run also has
  that the change gave a new way in. Only these are proved on a pull request (`[hunt] pr_prove_near` (false): the others
  too) and they are reviewed first; the review and the likely tier read the others only while the budget, without the
  bump, has money left. `ci compare` lists the change's own and counts the rest as already in the code, naming the top two.

Where: `codecop hunt [PATH] --out DIR` (ask, measure the transaction kind again, write the report; `--from FILE` takes
leads from a file at no spend; `--show` lists; in an out dir of a pull-request scan, its scope), the MCP tool `hunt`, `GET /api/v1/orgs/{org}/runs/{run_id}/hunt`, and
the leads table on the console's run page (the bundle's `hunt` section).

## 10c. The lead prover: a replica of the code path, measured and reviewed (every paid scan)

A lead no verifier measured (an ORM object saved in another function, a plpgsql trigger, a MongoDB transaction, a logic
error, a capped read) stays "proposed, not measured" unless the prover settles it (`prover.py`, after the kinds' stages).
A scan proves only the leads the hunt rated as `[hunt] prove_matters` says (`worth_doing` by default; `worth_doing,
negligible` or `all` for every rating); any other lead stays "proposed, not measured", with the reason, until someone
proves it on demand (below). Rule verifiers still measure every lead they can take. Per lead, best first (asked by id,
then worth doing, then confidence), one read-only agent call (`prompts/prove.md`) returns a replica as
JSON strings: the schema slice with its keys, constraints, functions and triggers copied from the migrations or models;
one request's program in the order the code issues it, with the application's logic between the statements (psql
`\gset`/`\if`, or mongosh JS); the program with a fix; an order-insensitive end-state `check`; in single and size modes
an `oracle` (the intended result, computed independently). Every statement carries `cite: path:line`; anything else
`assume:` or `harness:`. A retry the code or its task queue makes is part of the replica (`retry_states`, `max_attempts`).

The replica runs only inside the existing sandboxes, through `<runtime> exec` on the container: psql in the transaction
kind's PostgreSQL sandbox, mongosh in the MongoDB engine sandbox started as a one-node replica set (transactions need
one). One fresh database per run; repository code never runs (`kinds/transaction/replica.py`). Modes: `concurrent` (the
program n times one after another, then n at once from a barrier, 3 times, before and after: a concurrent end state
that ANY order of the sessions run one after another gives is legal, never a bug, so more serial orders run while a
concurrent end state is unexplained (a program that never reads `sid` is the same in every order; past
`prove_serial_orders` orders a fixed sample, and the finding says how many of how many); the bug shows when a
concurrent end state no serial order gives; the fix holds when every concurrent end state after it is one a serial
order gives and the fixed program run serially ends the same), `single` (check against oracle), `size` (one run per
size). In single and size modes the oracle cites where the repository states the intended result (`intent:
path:line`: a check in the code, a docstring, a test, a schema constraint); with no such line the lead is a question for
the owner, never a bug. Caller outcomes (`OUTCOME <word>` or the SQLSTATE) and attempts are shown, never decide. The
prompts of the prover and the reviewer list the framework's global error handlers found by text (`errorhandlers.py`):
an error is called unhandled, or given a status code, only after them.

Automatic gates (`replica_check.py`): every statement of the schema and the program cited and every cite resolves;
the unique keys of the tables the program writes (a key whose columns it inserts or sets) equal the inventory's; every
trigger the repository's SQL creates on a written table, firing on an operation the program makes there, is in the
replica; a function or trigger body is the text at its cite. Keys the replica adds are listed, never a failure. A gate
or the serial smoke run that fails goes back to the prover once (`prove_attempts`) with the message.

When the measurement shows the bug, a second read-only agent call (`prompts/replica_review.md`, never shown the
measurement) compares the replica with the code: transactions and isolation, retries, protections, statements, the
trigger and inputs, the fix. Its answer is kept by replica hash.

| Outcome | State, reason (existing) | Shown as |
|---|---|---|
| bug shown, fixed, serial end state equal; gates pass; review FAITHFUL | `fixed`, `verified` (scenario `replica`; size mode `replica_size`) | Proven / Fixed, Correctness bug (size: Fails at scale) |
| the same, the fix did not hold | `blocked` | Problem found, no fix yet |
| measured, gates pass, no review (budget, `[hunt] review = false`) | `not_judged`, `measured_not_reviewed` | Measured, not reviewed yet |
| review UNFAITHFUL or UNSURE, a gate failed, could not build | `not_judged`, `transaction.claimed` | proposed, not measured (with the reason) |
| not reproduced (a concurrent end state equal to a serial order's included) | `nothing_to_gain`, `transaction.not_reproduced` | with the schedule and assumptions |
| measured and FAITHFUL, but no line of the repository states the intended result | `not_judged`, `transaction.intent_not_stated` | a check: a question for the owner |

Tenancy, performance and time-limit leads are never proved by a replica. A race proof states its schedule first:
sessions released together from a barrier, the think time and whether it is the same on every session, the serial orders
compared, then the prover's `likelihood` (the trigger, named only when the code allows it: a button disabled while
pending, an idempotency key or a unique key rules one out); how often it happens in production is not claimed. The
seven-question review (`sceptic.py`) still runs afterwards on a proven finding; `codecop hunt --show`, MCP and the
upload show the lead's outcome after that review (the report's), not the stage file's. A database lead and a general
lead on one bug (the general lead's act line within `site_window` of a database lead's cited line, and two or more of
their cited lines meeting, entry points aside) are proved once and shown once: the database lead is kept unless a
replica cannot settle its kind; the other is listed under it (`also`).

Budget: queue kind `prove`, one item per lead, planned first right after the hunt (before the table sizes and
everything else): the leads with no reusable proof when the hunt is stored, else `prove_plan_leads` (3) leads it may
rate worth doing. The run keeps the middle of the estimate of each chosen item for the hunt and the proofs
(`budget.keep_first`); every other step spends only what is left. Once the hunt answers, the kept money becomes what its
worth-doing leads need (at most the planned count) and the rest goes back to the scan; after the prove stage, what the
proofs did not spend does too. The planned count is not a cap: after both provers proved their planned leads, the other
leads they would take are proved best first across both passes, a group at a time, while what is left of the run's
budget covers one more proof (the middle of its estimate) and the prover's own cap has room (`provemore.py`); a lead the
money does not reach says so with the numbers. A budget too small for one proof says so in the plan, with the budget
that proves one.
The ledger counts a lead on its first call (its repair and review calls add cost, not items), so the estimate learned
is per lead. Every prover, repair and review call within `[hunt] prove_budget_usd` (12, est.), each call within
`prove_call_usd` (3). A free pass never proves. Settings `[hunt]`: `prove` (true), `prove_matters` (worth_doing),
`prove_tier` and `review_tier` (opus), `review` (true), `max_prove_leads` (12), `prove_plan_leads` (3),
`prove_attempts` (2), `prove_parallel` (3; one replica measures at a
time), `prove_sessions_max` (40), `prove_repeats` (3), `prove_max_attempts` (20), `prove_seconds` (180 of sandbox time a
lead), `prove_serial_orders` (24), `prove_tool_calls` (45), `review_tool_calls` (30), `reuse` (true).

Reuse by content (`proofdeps.py`, `[hunt] reuse`). A stored proof is reused by a later scan while nothing it depends on
changed: the lead's cited files, every file its replica cites, the files the prover and the reviewer opened, its schema
slice (each schema, migration or model file the inventory says defines, indexes or migrates one of the replica's tables,
names one other than as a foreign key's target, or holds no table the inventory read and may change anything; listed
again from the tree each time, so a new migration counts), the inventory's entries for those tables, the prompt versions
and the measurement settings. A reused proof says so, with the run and commit it came from, and keeps its verdict; any
change proves it again from the start. A stored hunt is reused while no file it opened or cited changed and no file with
statements or entry points was added or removed (a hunt whose reads were not recorded is reused for its commit only).
When it is asked again, the stored leads whose cited files did not change are kept with their ids, so their proofs
stay; a new lead at a kept lead's site is the same lead. Known gap: a file the prover neither cited nor opened (a helper
it never read) can change without a new proof.

Where: `codecop prove [PATH] --out DIR [--lead H1,H4] [--fresh]` (ask, measure, review, write the report; `--lead` proves
those leads whatever their rating; `--show [--lead H1]` lists the proofs or shows one replica's files), the MCP tool
`prove`, each lead's `proof` in `GET /api/v1/orgs/{org}/runs/{run_id}/hunt` (verdict, before and after, the review, the
replica files, `reused`), and the leads table on the console's run page (a row per replica, its files folded). On demand
for a hosted repository: `POST /api/v1/orgs/{org}/runs/{run_id}/hunt/prove` with `{"lead": "H5"}`, the console MCP tool
`console_prove_lead`, or Prove on the lead's row: a hosted scan in agent mode that proves that lead too (the runner passes
CODECOP_PROVE_LEADS); a lead whose title differs in that scan's hunt is not proved.

## 10d. Finding and reproducing problems in application code

`codecop init` and general review collect a bounded list of package manifests, test files, setup helpers and
schema files. The index contains paths and possible declaration locations. Discovery runs no application code.
On local scans, the checkout's setup record in `codecop.db` keeps the index. Review uses applicable project
notes and previous scenarios as hints. The agent must check the current contract in the repository.

For package checks, the prover receives relevant test paths, verified synthetic relationships when available,
and the dependency group that previously ran on this target. It builds synthetic state through real APIs,
then compares a trigger with a nearby control. Installation is separate from offline execution. Python, Node
and Go package runs check target execution on repeated calls. See `target_execution` for the granularity
of the check. A file-level check supports a weaker claim than a function-level check.

Across local output directories, CodeCop keeps up to 64 package scenarios per checkout. The record includes
the generated driver, cases and their citations. Keep the state directory private. Reuse requires a matching lead,
execution level, package identity and source evidence. CodeCop reruns the scenario and asks for a new review if
it observes a failure. Repair proposals and previous verdicts are excluded from replay. `--fresh` skips saved
scenario reuse. Within a scan directory the existing proof cache can also reuse completed measurements.
Hosted jobs do not read the local scenario store.

A failure can be reproduced without proposing a repair. A repair gets a separate verdict after execution
and independent review. Timing scenarios must account for the frozen clock in the Node sandbox.

A second read-only pass (`generalhunt.py`, `prompts/hunt_general.md`), after the database hunt and apart from it (its own
call, its own lead slots; the database pass's prompt and slots are unchanged), proposes general leads: `logic` (a wrong
result of the code's own logic), `outside_api` (a retry of an action that is not idempotent, a webhook handled twice or
trusted without a check, one page read as all, an error of an outside call treated as an answer), `swallowed_error`,
`cache` (a key missing an input, a value never cleared, an error cached, unbounded growth, process-local state) and
`async_blocking`. Its leads are listed with the hunt's (ids G1, G2, ...). A lead whose repository test asserts the
behaviour it calls a bug says so (`pinned_by_test`).

- `async_blocking` goes to the event-loop and calls kinds: a rule site at the lead's line is tagged and measured as the
  rule measures it; a lead no rule takes stays proposed, not measured, and is logged by library (`hunt_general.json`
  `misses`).
- Python, TypeScript, JavaScript, Go, Rust and Java leads can go to the general prover (`generalprove.py`).
  At the functions level, the prover first tries a real package. Rust and Java require that route.
  For an extracted snippet in the other languages, one read-only call
  (`prompts/prove_general.md`) returns: the names to lift (`lift.py` or `lift_node.py`, followed across files),
  `stand_ins` (names a prelude defines instead, each citing the real definition), a `driver` with in-process fakes for
  outside calls, clock and storage, trigger cases with the intended output, control cases, and a fix as text
  replacements. The exec container runs it (op `diff_pair`, no network, frozen clock): the code against a sentinel
  (every output), then the code against the fix (what the fix changes). TypeScript and JavaScript run in the stock Node
  image (`generalnode.py`): types removed by Node itself, no npm packages, so every name the code uses from a package is
  a stand-in (or its package is `stubbed`); outputs come back as JSON text. Go runs in the stock golang image
  (`generalgo.py`, `lift_go.py`): the lead's package and the module's packages it uses become one `package main` (another
  package's `pkg.Name` becomes `Name`, or `pkg_Name` when two packages declare it; a method of a lifted type is lifted
  when its name is used), no module is downloaded, so every third-party `alias.Name` is renamed `alias_Name` for the
  prelude to declare (a stand-in); `time.Now` and `math/rand` / `crypto/rand` are rewritten to the harness's frozen
  clock and seeded randomness. The container builds the program (cgo off, no module proxy) with `exec_harness/child.go`
  as its main and runs each call in a process of its own; a build error comes back with the compiler's message for the
  repair call. A call through the default HTTP transport or resolver is counted and the run refused.
- Gates: the stand-ins' cites exist and name them; the fix edits only lifted files and changes the lifted code; at least
  one trigger case and one control; the driver never rebinds or changes a lifted name. A failure goes back once, and so
  does a fix that raises where the code as it is does not (the first run stands when the repair does not run).
- Each trigger case cites where the repository states its intended output (`intent`); a case with none makes the lead a
  question for the owner (`transaction.intent_not_stated`), never a bug.
- When the bug shows, a separate read-only call (`prompts/stub_review.md`, never shown the measurement) compares every
  stand-in and fake with the implementation production wires in, the wiring, the inputs, the oracle (and names a test
  that pins the behaviour) and the fix.

| Outcome | State, reason (existing) | Shown as |
|---|---|---|
| bug shown, fixed, every control the same; review FAITHFUL | `fixed`, `verified` (transaction kind, scenario `general`) | Proven / Fixed, Correctness bug |
| the same, the fix did not hold or changed a control | `blocked` | Problem found, no fix yet |
| measured and FAITHFUL, but a repository test asserts the behaviour | `not_judged`, `transaction.test_pins_it` | a check: a question for the owner |
| measured, no review | `not_judged`, `measured_not_reviewed` | Measured, not reviewed yet |
| review UNFAITHFUL or UNSURE, a gate failed, could not build | `not_judged`, `transaction.claimed` | proposed, not measured (with the reason) |
| not reproduced | `nothing_to_gain`, `transaction.not_reproduced` | with the cases |

Budget: queue kinds `hunt_general` and `prove_general` through the run's ledger, kept first as the replica prover's
(one item per lead, `general_prove_plan_leads` (3) before the pass answers); the proofs of both provers are planned
lead by lead, alternating best first, after both hunts. Settings `[hunt]`: `general` (true),
`general_tier` (opus), `general_passes` (1), `general_budget_usd` (4, est., every general pass), `general_max_leads` (12),
`general_tool_calls` (60), `general_prove` (true), `general_prove_matters` (worth_doing), `general_prove_tier` and
`general_review_tier` (opus), `general_review` (true), `general_prove_budget_usd` (10, est.), `general_prove_call_usd`
(2.5), `general_max_prove_leads` (10), `general_prove_attempts` (2), `general_prove_parallel` (3),
`general_prove_tool_calls` (45), `general_review_tool_calls` (30), `general_lift_max_lines` (600), `general_max_cases`
(40). `[hunt] on = false` stops both passes. At an exec level that runs no repository code (`replay`) nothing is asked.

Where: `codecop hunt` asks both passes (`--no-general`: the database pass alone); `codecop prove` proves the general leads
too (`--lead G2`; `--show --lead G2`: the run, its rows and the review); the MCP tools `hunt` and `prove`; each lead in
`GET /api/v1/orgs/{org}/runs/{run_id}/hunt` (`proof` with its files, `pinned_by_test`); the console's leads table; Prove
on a lead's row for a hosted repository.

**The checklist pass** (`checklist.py`, `prompts/hunt_checklist.md`): one more read-only call after the general pass, told
the leads already reported, that goes through classes a general read tends to skip: money units and currency, silent row
caps and pagination, plan / trial / tenant gates, dedupe and unique keys that merge real rows, text and encoding crashes,
error paths that lose an outcome. Its leads (`K1`, ...; `check`: the class) are general leads: the general prover takes
them where it has a route. `<out>/hunt_checklist.json`; queue kind `hunt_checklist`, kept first like the hunts. Settings
`[hunt]`: `checklist` (true), `checklist_tier` (opus), `checklist_budget_usd` (2.5), `checklist_max_leads` (10),
`checklist_tool_calls` (45). `codecop hunt --only checklist` asks it alone.

## Likely issues: reviewed, not run

A lead no sandbox measured (no proof route, a proof that could not be built, or one not asked), with a cited line and a
concrete scenario, is read by two reviews with different prompts (`likely.py`): one checks the scenario against the code,
the other is told to find why it is not a real issue (guards, callers, configuration, intent, a repair job). Every answer
needs a `path:line` that exists. Both say real and worth doing: **Likely issue: reviewed, not run**, listed apart from the
findings (`findings.json` `likely`), never counted as fixed, proven or in any finding count, with the citation, the
scenario, each review's one-line reason and the command that proves it (`codecop prove --lead ID`, when a route exists).
Either says not real: not shown; either says negligible: not shown. Each review also gives `likelihood` (common,
occasional, rare): a tier item called rare is labelled so and listed last. The sceptical review is also asked how often
each shown correctness bug happens and whether its harm is worth fixing; one it calls rare and not worth it keeps its
state, is labelled rare (`outcome.evidence.likelihood`) and is not counted as a correctness bug.

Money: review calls (step `review`), from the review's reserve, which the plan sizes with the tier's leads (two reviews
each); at most `[likely] max_items` (60) leads per scan. Settings `[likely]`: `enabled` (true), `model` (balanced),
`adversarial_model` (best), `max_items` (60), `per_call` (3), `rare_check` (true). Where:
`codecop likely` (`--budget N` reads the leads not read yet), `codecop scan-review`, the MCP tool `likely`, `likely` on each
lead of `GET /api/v1/orgs/{org}/runs/{run_id}/hunt` (`tier=likely` lists only those), the console's leads table.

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
lifted from the repository by `lift.py`, run by a CodeCop template), `function` (real package or browser interaction). The setting `[exec] level` is
`replay` | `snippets` | `functions` (the default), from, highest first: `codecop scan --exec-level`, `CODECOP_EXEC_LEVEL`
(a hosted job: the console's Code execution settings), the user's own config (`codecop exec level`, or `[exec]` in the file
`CODECOP_CONFIG` names), the default. A `codecop.toml` in the checkout can lower it (and lower the limits), never raise it,
and never set the image, the runtime or the index. A fork pull request and a `prove` job are `replay`.

**General code checks.** To limit verification to isolated snippets, use `codecop scan --exec-level snippets` for one scan
or `codecop exec level snippets` to save that choice. CodeCop tries the actual package API with targeted trigger and control inputs. It can import
Python, Node and Go packages and compile Rust libraries and Java classes with their declared dependencies. It does not run arbitrary repository test commands. For UI leads with installation
enabled and a supported lockfile, it tries the application or a real React component in Chromium and records a
screenshot and probe. The report distinguishes these routes from isolated tests and identifies stand-ins.
A missing dependency or unavailable browser is an execution limitation, never evidence that a feature works.

For package checks, CodeCop suggests nearby tests that exercise the target and asks the agent to adapt their setup
with an ordinary control and one changed input. It rechecks test dependencies before reusing a scenario.
Go commands and single-file generators explicitly referenced by Go generation directives can use a same-package
test harness. CodeCop checks active files with the native build tool and never runs generation directives.

At the functions level, a SQLite query scan can run up to eight selected Python unittest or pytest tests in the
offline execution container to resolve dynamic table names and update assignments. This also applies to
`--no-agent` scans. Use `--exec-level replay` to disable project execution. Only successful tests can contribute
a representative statement. The trace keeps parameter types and omits bound values. The benchmark uses synthetic
data. Observing a statement alone earns no measurement credit and creates no finding.

A failure needs a measured mismatch, a repository contract and independent review. The report records
`reproduced` and `repair_verified` separately. A proposed change must also pass the trigger cases, leave controls
unchanged and survive review. A failed repair leaves the reproduced issue visible. The checkout stays unchanged.

**Lifting** (`lift.py`, `ast` only): the wanted definitions and what they use, to `lift_max_depth` files away; standard
library and third-party imports are kept as imports, a name from another repository module is lifted from that module's
file (`mod.Name` becomes `Name`); no module of the repository is imported. Refused as `cannot_lift`: an unresolved name,
a whole repository module used as a value, two definitions under one name, I/O on import (a module constant or class body
that opens, connects or starts a program) or in the lifted helper, a star import, over `lift_max_lines`.

**The container** (`exec.py`, `exec_harness/`): the stock official image of the snippet's language, chosen by the file's
extension (`exec.LANGS`): Python (`[exec] image`), or Node for `.js` / `.mjs` / `.cjs` / `.jsx` / `.ts` / `.mts` / `.cts` /
`.tsx` (`[exec] node_image`), or golang for `.go` (`[exec] go_image`; the standard library is built once per image into
`[exec] go_cache_volume` by a container with no network and nothing of a repository, then mounted read-only and copied).
Each is a sibling container with
no network, a read-only root, no capabilities, no new privileges, user 65534, CPU / memory / pids / wall-time limits, a
size-capped `/work` in memory, nothing of the host mounted (one list of flags for both: `exec.isolation_args`). Its input
is CodeCop's harness and the snippet (a tar in
environment chunks; env and key files are refused by name). The harness parent is PID 1: it makes itself non-dumpable,
reads and deletes its nonce, starts the child (the only process that runs repository code) in its own process group with
stdout and stderr on `/dev/null`, reads the child's answer from a pipe, compares outputs (`equal.py`: exact first; within
`[equal] rtol`/`atol` is counted the same but always stored and shown as tolerance; `exact_only` turns it off) and prints
one result line with the nonce: numbers, hashes and codes from fixed lists, checked again against a schema. An audit hook in
the child counts network calls, writes outside `/work` and programs started; any network call or outside write refuses the
run (`exec_refused`); the container's own limits enforce them regardless.

**Repository package dependencies.** At the functions level, CodeCop looks for a supported package and its enclosing
workspace inside the selected repository. It stages declared siblings for npm, pnpm, Yarn, uv and Go workspaces
(`go.work`). Source and manifest changes invalidate the package result. A large source archive travels in batches
via a temporary read-only volume. The limits are 128 workspace members for those readers, 4,000 source files
and 10 MiB of source per package check, subject to the configured input limit.
Installation runs in a separate container. The package runs offline with the resulting volume mounted read-only.
Local scans reuse the installation until the manifest, lock, image setting or registry changes. Hosted volumes
belong to one job. Set `[exec] install = false` to skip package downloads. Installation failures appear in scan
progress and `exec_audit.jsonl`. CodeCop still tries the code offline if the affected imports are unnecessary.

* Python resolves a single wheel set from requirements (including nested files and constraints), pyproject,
  Pipenv and static setup metadata. It uses unambiguous version pins from uv, Poetry, PDM and pylock files.
  It does not enforce artifact hashes. Development groups are retried after a missing import.
  Set `[exec] index_url` in your local CodeCop configuration for a private HTTPS index.
* Node reads npm, pnpm or Yarn locks and installs the frozen dependency tree including development dependencies.
  Without a lock it uses the declared package manager or npm and retries with development packages on a missing
  import. Lifecycle scripts stay disabled. Use `CODECOP_NPMRC_FILE` locally or the console's private npm settings.
* Go prefers vendored packages. Otherwise it downloads and verifies modules from `go.mod` and `go.sum`.
  For a private proxy set `CODECOP_EXEC_GO_PROXY` locally to a single HTTPS endpoint serving all modules.
  Scope `CODECOP_EXEC_GO_NOSUMDB` to the private module patterns that must avoid public checksum lookups.

* Rust uses Cargo library targets, including multi-crate workspaces. A separate Cargo fetch reads manifests and
  the lockfile and downloads crates.io dependencies. Build scripts and procedural macros run during the offline
  build. The selected source must appear in the compiled library's dependency file. Binary-only targets and custom
  native toolchains are outside this route.
* Java uses JDK 21 and Maven Central. CodeCop reads Maven POMs and static Gradle declarations, including common
  multi-module layouts, version catalogs and lock entries. It compiles the target and referenced sources with
  `javac` and checks that the target class loads from the compiled checkout. It does not run project wrappers,
  Gradle scripts, Maven build plugins or annotation processors. Generated sources and dynamic builds may fail.

Rust and Java use separate processes for each case and repeat each observation. They require matching JSON
results. Missing, invalid or inconsistent results leave the lead unverified. Their audit records container
isolation without counting individual network and write attempts. The stock images are `rust:1-bookworm`
and `maven:3.9-eclipse-temurin-21`.

Direct Git dependencies, custom Rust or Java registries, undeclared local paths and source-only Python packages
can still require manual setup.
Private Python and Go endpoints are local settings. The hosted installers use public PyPI and the Go module proxy.

**Extracted Python snippets.** Before a run, the top-level packages the snippet imports are installed, wheels only (no install script runs),
at the version the repository's requirements, pyproject or lock file states, else the latest, into a cache volume keyed by
package==version and image (`[exec] cache_volume`), so the next scan installs nothing. Only that install container has
network; the run container mounts the cache read-only and has none. A package that cannot be installed this way ends the
finding `exec_could_not_run` / `dependency_missing`.

**TypeScript and JavaScript** (`lift_node.py`, `exec_harness/parent.mjs`, `child.mjs`, `equal.mjs`): the same contract in
the Node image. Lifting is by the syntax tree (tree-sitter): the wanted top-level declarations and what they use, imports
of Node's own modules kept, a name imported from another repository file lifted from it (a relative path, or a path alias
a tsconfig / jsconfig `paths` entry states), types left in place. Nothing of the repository is installed, on the host or
in the container. In the container the child removes the types with Node's own `module.stripTypeScriptTypes` (enums,
namespaces and parameter properties are rewritten), imports the result as an ES module (`require` of a Node module works),
counts network calls, programs started and writes outside `/work` on Node's own modules, and seeds
`crypto.randomBytes` / `randomFillSync` / `getRandomValues` / `randomUUID` / `randomInt` and `Math.random` per call. The
parent is PID 1, started from a copy of `node` its user can execute but not read, which makes the kernel mark it
non-dumpable; the nonce, the pipe, the result line and its schema are the Python ones, and `equal.mjs` follows `equal.py`
(exact first, then `[equal]` tolerance, said). Not supported, each ending the finding "could not be tested"
(`exec_could_not_run`), never a pass:

| what | code | shown |
|---|---|---|
| an import of a third-party package (none is installed for Node yet) | `dependency_missing` | the package names |
| a path alias no tsconfig states (a bundler's, package.json `imports`) | `cannot_lift` | `path_alias` and the import |
| a decorator, or JSX, in the lifted lines | `cannot_lift` | `decorators` / `jsx` |
| a whole repository module used as an object (`import * as m`, `require('./m')`), a re-export or a renamed default export | `cannot_lift` | `module_object` / `unresolved` |
| a file read, a program or a connection in the lifted lines | `cannot_lift` | `io_in_helper` / `io_on_import` |
| syntax Node cannot strip, or an import that throws | `import_failed` | |
| the function throws on the generated input (it expects another shape) | `inputs_not_generatable` | |
| two calls with the same seeded input differ (a clock, a counter) | `not_deterministic` | |

Only the loop kind's Node helper uses it so far (section 9c); `op` is `loop_helper` (modes `before`, `worker`).

Settings `[exec]`: `level`, `image`, `node_image`, `go_image`, `rust_image`, `java_image`, `go_cache_volume`, `runtime` (a stronger container runtime such as `runsc`; hosted runners use their own
sandbox runtime), `cpus` (2), `memory` (4g), `pids` (256), `timeout_s` (300), `max_seconds` (1800) and `max_runs` (200)
per scan (then `budget_reached`), `scratch_size`, `max_input_mb`, `max_result_kb`, `install` (true), `install_timeout_s`,
`install_max_mb` (pip's temporary space), `install_retry_days`, `index_url`, `lift_max_lines` (400), `lift_max_depth` (3);
`[equal]`: `rtol`, `atol`, `exact_only`. Each run appends to `<out>/exec_audit.jsonl`; `<out>/kinds/executions.json` sums
them. `codecop exec doctor | selftest | level`; MCP tool `exec_level` (read only).

### Questions on a change (`changequestions.py`, `diffinputs.py`; not a kind, not a finding)

`codecop ci questions <path> --changed-since <ref>`: every Python function whose body changed while its signature did
not (top-level, sync, no generator; not a test file) and that `lift.py` lifts on both sides is run as it was and as it is
in the exec container (template op `diff_pair`, level `snippet`), each version twice on every input, and the outputs are
compared with `equal.py`. The inputs are made outside the container (`diffinputs.py`) from the parameter types and from
what both versions write down: key paths (`order.get("customer")["email"]`, followed through assignments, loops and
helpers), comparisons against literals (each literal at its path, every other key varied under it), lengths (`len(x) >
N`, `x[:N]`, an integer constant: N - 1, N, N + 1 characters), regular expressions (members and near misses from the
regex kind's corpus), and each string literal in other cases, padded, and joined to digit runs with the separators the
code writes. The clock is frozen for both versions.

What may be said, and nothing else: a difference is a **question** (`This change gives a different result for some
inputs. Was that intended?`) with the shortest differing inputs, each output compared with the original, and how many
inputs ran and differed. It is never a finding, a failure or a fix, and never part of `--fail-on`. **No difference found
is never stated** (generated inputs miss too much for "the same on N inputs" to mean anything). Nothing is said when a
version is not deterministic across two calls, when an import inside the function cannot be satisfied, when nearly every
call raises on both sides, or when the only differences are an error on an input of a type nothing declares (a guessed
value, or a dictionary without a key the code reads as `x["k"]`). A function the pull request names (title, description,
a commit message) or `--intended NAME` (`CODECOP_INTENDED`) marks is not asked about. The pull request is asked only
when its title, description or a commit message says it keeps behaviour (`changequestions.NO_CHANGE_WORDS`: refactor,
cleanup, rename, restructure, simplify, tidy, "no behaviour change", "no functional change", a `chore:` or `style:`
prefix; an unticked box of a template does not count), and about at most `questions_asked` functions: a changed value
before a value against an error before two errors, then the shortest differing input; the rest are
`questions_not_asked` with `more_than_asked` and one line in the comment. `codecop ci questions` prints every difference
whatever the pull request says. `diff_pair` is the one op whose
result carries text: a short text of each differing output, cut to `[ci] questions_text_chars`, made printable, shown only
as code. Stored in `<out>/change_questions.json`; `codecop ci compare` shows it as its own section, counts it in the
heading (`· 1 question`) and writes `questions` / `questions_not_asked` to its JSON, which a hosted job stores as its
result (console job page "Questions on this change"; API and MCP: the job's `result`). Settings `[ci]`: `questions`
(true), `questions_max_functions` (300), `questions_max_inputs` (20,000), `questions_examples` (3), `questions_text_chars`
(160), `questions_max_shown` (10), `questions_when` ("no_change"; "always": every pull request), `questions_words` (more
words that mean no change of behaviour), `questions_asked` (3). Not built: methods, async functions, changed signatures, moved functions, TypeScript.

Hosted: the scan container never runs repository code. The CLI there asks the runner's Docker filter for the exec
container (label `codecop.isolated=1`, `codecop.exec=1`): the filter forces no network, a read-only root, no capabilities,
user 65534 and the job's limits, and allows only the stock `python`, `node`, `golang`, `rust` and `maven` images (started, and pulled when the host
does not have them, by the same filtered calls: run detached, wait, inspect, logs, remove). The install step (label `codecop.install=1`)
runs only the fixed pip, Node, Go, Cargo or Maven installer
on the job's own install network `qj-<job>-pip`, with only its cache volume; a fork pull request's job has no install
network. The cache volume is the job's (removed with it).
