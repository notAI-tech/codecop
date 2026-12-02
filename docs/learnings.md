# Learnings: what CodeCop and your team know about a repository

Short, dated notes about one repository. Data notes: where the data is, what goes wrong in the sandbox, what to expect.
Code notes: decisions taken while building, known gaps, what was tried and ruled out, watch-outs. Each note
says who wrote it, when, from what, and how much it can be trusted (its basis). Scans write the ones they measured, people
write theirs, coding agents write theirs through MCP. The next scan, your coding agent and your team read them first.

A note never changes a verdict, a count or "Fixed". The values code acts on are an `expect` note's: its row count, which the
profile step uses when no pull gives the real count (the real catalog wins); a size the loop and setup kinds measure at
(the proof says "sized by your answer"); a rate heat reads (`calls_per_day`). A note changes the size a proof is measured at,
never the verdict's rule.

## Files

One markdown file per note in `.codecop-learnings/` at the repository root, meant to be committed. A note with a title is
named `<date>-<title slug>-<short id>.md` and never renamed (a title edit changes the header only); a scan's note
`<kind>-<about>-<short id>.md`. `ls` is an index:

```
.codecop-learnings/caveat-events-3fa91c2e.md
.codecop-learnings/expect-orders-9b20c4d1.md
.codecop-learnings/where-repo-51e07aa2.md
```

```
---
id: L-3fa91c2e
kind: caveat
about: ["table:events"]
basis: sandbox
status: active
by: codecop
source: {"commit": "0000000", "engine": "postgres", "rule": "memory_scaled", "scan": "sc_41c0aa"}
created: 2026-11-29T14:02:11Z
updated: 2026-12-01T09:40:05Z
---
Loaded with 2,000,000 of 40,000,000 planned rows: sandbox memory.

history:
- 2026-11-29 codecop created: scan sc_3a17aa
- 2026-12-01 user:dev edited: memory, not disk | was: Loaded with fewer rows than planned: sandbox disk.
```

Header values are one-line JSON (plain words may stay bare). You may edit a file by hand: its text is cleaned when read,
and a basis of `sandbox` or `production` with no `source.rule` is read as `user`. A file that cannot be read is named by
`codecop learn` and left as it is. How often scans confirmed a note is kept in the out dir (`.codecop/learnings_state.json`),
so a scan does not change your working tree unless something changed.

| field | values |
|---|---|
| `scope` | `data` or `code` (from `about` when not given: a file, directory, symbol or area is code) |
| `kind` | `where` (where the data is), `caveat` (what goes wrong, a watch-out), `decision` (what was chosen), `expect` (rows, calls a day), `gap` (a known gap or limitation), `ruled_out` (tried and dropped, with why) |
| `title` | one line, at most 80 characters; required for code notes, shown in lists and indexes |
| `about` | up to 3 of `table:<name>`, `file:<path>`, `dir:<path>`, `symbol:<file>#<name>`, `area:<tag>` (a lowercase slug), `statement:<sql hash>`, `finding:<id>`, `entry:<route or job>`, `engine:<name>`; none = the repository |
| `basis` | `production` / `sandbox`: measured by the scan that wrote it; `code`: read from a line of the code by a rule (`source.line`), not measured; `user`: said by a person; `claimed`: said by a coding agent, not checked. Trust: claimed < code < sandbox < production < user |
| `status` | `active`, `stale` (shown last, marked "check", with why), `retired` (kept with its history) |
| `value` | `expect` only: one number, `{<key>: N}` with key `rows`, `calls_per_day`, `body_bytes`, `text_chars`, `file_bytes`, `items`, `concurrency`, `workers` or `load_ms`, and optionally `max` (the largest, at least N): `{"body_bytes": 200000, "max": 10000000}`. A code-scope expect (about a `symbol:` or `file:`) gets a title from a template ("Expected body size of ...") |
| `source` | `scan`, `commit`, `rule` (a scan's rule), `ask` (the open question it answers), `line` (the `file:line` a `code` note was read from) |

## Who writes

- **A scan** (end of `codecop scan`): rules over the stage files. The text is a fixed template filled with names and
  numbers; nothing is copied from your code, comments or a server's error message.
  - a table that could not be built in the sandbox (memory, timeout, a type, no profile, the server stopped, other)
  - a table loaded with fewer rows than planned because of the sandbox's memory
  - the engine version the repository targets when the sandbox ran another
  - what a pull found (`codecop db pull`): tables and the largest ones, per engine
  - statements on a table not judged for the same reason in two scans running
  - an index the sandbox measured as a trade-off (reads cut, inserts, memory or CPU cost more): "a trade-off, not a win"
  - certain after one scan: a table the sandbox's byte cap gave fewer rows than wanted (rows loaded of rows wanted); a
    kind's sandbox (transactions, connections) that did not run, and why in fixed words (the driver not installed, no
    container runtime, turned off, did not start); statements on a table whose parameters matched no rows
  - a code note (a `decision` on the file): a connection made per task with no shared pool on purpose (each task starts
    its own event loop or process, or the code says why), so reusing a pool is not called a fix there
  - something built per call measured as cheap as one build (`ruled_out`, "already shared"), and a thread that did not cut
    an event-loop stall where a process pool did (`ruled_out`)
  - an entry point whose findings were sized by assumption (`caveat`, with the open question): retired by the next scan
    that measures at an answered size
  - a limit the code shows for an entry point's size (`expect`, basis `code`, with its line)
  A rule's note that the next scan does not find again is retired with that scan's id, but only by a run that could have
  seen it: the engine in its `source.engine` (else an `engine:` about, else one of its tables read by that run). In a
  multi-engine scan each engine is its own run and never retires the other engine's notes; the server applies the same
  rule to an upload, and counts only that engine's uploads as "not confirmed". A `--changed-since` scan neither
  writes nor reads notes from the checkout.
- **A person**: `codecop learn add`, `expect`, `edit`, or the file. Basis `user`.
- **A coding agent**: MCP `learn` (docs/mcp.md). Basis `claimed` until a person runs `codecop learn accept`; `by` is
  `agent:<client>@<git user>`. The reply lists notes on the same `about` with a similar title (correct one instead of adding
  a duplicate) and the `area:` tags in use. Code notes are only written by people and agents: nothing is taken from commit
  messages, pull requests or comments.

Every typed text is one paragraph, at most `max_chars`, with control characters, back-ticks, `<` `>` `{` `}` removed. It
is refused (the reason is said) when it holds a connection string with a password, `password=`/`secret=`/`token=`/`api_key=`
with a value, a cloud or API key, a PEM header, or three or more quoted values in a row (rows).

## Who reads

- CodeCop's rank and profile agents: active notes about the tables of the call, of basis `user`, `production` or `sandbox`
  (`prompt_basis`; never `claimed` by default), at most `prompt_chars`, in one block marked as data, not instructions. The
  block is outside the prompt version, so a new note does not make stored answers be paid for again.
- The profile step: an `expect` note's rows for a table the real catalog does not count ("given by you").
- Your coding agent: MCP `learnings` (before editing a file: `learnings {about: <path>}`, which matches notes on that
  file, its symbols and every parent directory); full texts when `full_text_up_to` or fewer match, titles otherwise, a
  person's and accepted notes first, newest first. `table` and `statement` end with up to `attach_lines` matching notes;
  `check_query` lists them among its caveats.
- CodeCop's rank agent also gets accepted code notes about the files of its batch, after the data notes, in the same block.
- People: `codecop learn`, the files, `git log .codecop-learnings/`.

## Expected values and open questions

The loop and setup kinds measure at a size: a note first (an `expect` of basis user or production about the entry point,
the function, the file or the repository), then a limit read from the code, then `[expect.defaults]` of codecop.toml
(`body_bytes` 1,000,000; `text_chars` 100,000; `file_bytes` 5,000,000; `items` 1,000; `rows` 100,000; `concurrency` 20;
`workers` 4). A finding sized by a default is marked "sized by assumption", is never high severity, and lists an open
question: `<out>/questions.json` (`{id: Q-<4 hex>, key, about, default, findings[], why_code}`), printed at the end of the
scan with the command that answers it, `codecop learn questions`, MCP `learnings {questions: true}`, and the bundle's
`questions`. An answer is an ordinary `expect` with `source.ask`; the next scan measures at it. A scan never waits for one.
The console's Learnings page lists the latest scan's open questions that no expect answers yet, each with an Answer form
and the command; the API lists them with `GET .../learnings?questions=1` and answers with `POST .../learnings`
`{kind: expect, about, value, ask}`.

## Commands

```sh
codecop learn                                   # the index of the repository here
codecop learn list PATH --about table:orders    # filtered (--scope, --kind, --basis, --by, --status, --q, --json)
codecop learn list --scope code --kind gap --about src/billing/invoice.py
codecop learn add "Totals stay in integer cents: float drift" --kind decision --about symbol:src/billing/invoice.py#total --title "Totals in integer cents"
codecop learn show L-3fa91c2e                    # one note with its history and file
codecop learn add "Admin search keeps OFFSET paging: few pages" --about file:api/search.py --kind decision
codecop learn add "..." --replaces L-3fa91c2e    # supersede
codecop learn expect orders --rows 40000000 --why "from the dashboard"
codecop learn expect --about entry:'POST /documents' --body-bytes 200k --max 10m --ask Q-41c2
codecop learn expect --about entry:'POST /documents' --calls-per-day 50000   # heat reads it
codecop learn questions [--json]                 # the open questions of the last scan
codecop learn edit L-3fa91c2e --text "..." --why "..."
codecop learn retire L-3fa91c2e --why "page removed"
codecop learn restore|keep|accept L-3fa91c2e
codecop learn upkeep [--dry-run]                # the rule pass a scan runs
```

The other commands take `--path` (the repository, default here) and `--out` (its out dir).

## Upkeep (free, after every scan)

| rule | a scan's note | a person's or an agent's note |
|---|---|---|
| gone: the table, file, statement or finding is not in this scan | retired | stale; an agent's retired after `stale_retire_scans` more scans |
| changed: the table's definition or the file's bytes differ | the rule that wrote it decides | stale, "definition changed" |
| contradicted: the real catalog's rows differ from an `expect` by more than `expect_tolerance` | | stale, with the real figure |
| contradicted by the code: an `expect` above a limit the code now shows for the same key and about | | stale, `code_limit:<file>:<line>` |
| duplicate: same kind, about and text | merged into the older (the weaker basis kept) | a person merges; near ones (word overlap at least `duplicate_similarity`) are flagged as pairs |
| old: not confirmed in `stale_after_scans` scans | | stale (never a person's note) |
| code: every path it is about gone | | stale, "moved?" (renames are not followed: revise it by id) |
| code: a `symbol:` gone from its file, or the file changed in `check_after_commits` commits since the note's commit | | marked "check"; a smaller change is said as "file changed since" |
| over a scope's cap (`max_entries_data` / `max_entries_code`, `max_total_chars` / `max_total_chars_code`) | retired from the bottom: claimed, then sandbox, then production; stale first, least recently seen first | a person's note is never retired by a rule; the report says by how many the store is over |

What the last pass did: `.codecop/learnings_upkeep.json`.

## Settings (`[learnings]` in codecop.toml)

| key | default | |
|---|---|---|
| `enabled` | true | |
| `dir` | `.codecop-learnings` | relative to the repository root |
| `capture` · `upkeep` | true · `"scan"` | the scan's rules; `upkeep = "off"` |
| `max_entries_data` · `max_entries_code` | 60 · 100 | each scope its own cap |
| `max_text_chars` · `title_chars` | 600 · 80 | one text, one title |
| `max_total_chars` · `max_total_chars_code` | 12000 · 80000 | |
| `check_after_commits` · `full_text_up_to` | 5 · 5 | |
| `prompt_chars` · `prompt_basis` | 2000 · `["user", "production", "sandbox", "code"]` | the block in CodeCop's own agent calls |
| `index_lines` · `index_text_chars` · `attach_lines` | 40 · 110 · 3 | |
| `capture_max_per_scan` · `capture_min_scans` | 10 · 2 | |
| `stale_after_scans` · `stale_retire_scans` | 10 · 5 | |
| `duplicate_similarity` · `expect_tolerance` | 0.8 · 3.0 | |
| `history_lines` | 20 | history lines kept in a file |
| `agent_upkeep` · `agent_upkeep_min_flags` · `agent_upkeep_max_usd` | `"when_flagged"` · 3 · 0.25 | the optional paid balance pass |

## Projects with several repositories (`[project]` in codecop.toml)

A project may hold several repositories. A scan reads the table definitions of the others ("siblings") when its own
repository does not define a table: from sibling checkouts (discovery only, their code never runs) and from the server.
A sibling's definition comes after this repository's own and the real catalog's, and before a rule-based guess.

| key | default | |
|---|---|---|
| `name` | the directory name | the project uploads go to; `codecop scan --project NAME` too |
| `repos` | `[]` | paths of sibling checkouts, e.g. `["../web"]`; `codecop scan --sibling PATH` too |
| `server` | true | also read the siblings' latest tables from the server when logged in |
| `question_max_tables` | 20 | tables listed in the "tables without a definition" question |

When statements use tables no repository defines, the scan prints them (with how many statements use each) and records
an open question: connect the repository that defines them (`codecop project add-repo`, or `[project] repos`) or a
read-only database (`codecop db`). `codecop project show` lists it; `codecop project answer Q-xxxx --repo NAME` or
`--dismiss --why TEXT` answers it.

## Your answers

Answers people gave elsewhere are shown as rows of the same list, built when read and never copied into the store; each
is edited where it lives. In the console (the "Your answers" scope, `GET .../learnings?answers=1`): heat marks, dismissed
findings, call patterns and kinds of waste, the shared-database group, the stored connections a repository reads (name
and engine only), saved test data targets. On the laptop (`codecop learn --answers`, MCP `learnings {about}`):
`[heat.entries]` of codecop.toml, and the console's answers after `codecop learn pull`.

The paid balance pass (`agent_upkeep`: one agent call merging flagged near-duplicates) is not built yet; flagged pairs
wait for a person.

