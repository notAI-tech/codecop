# Learnings: what CodeCop and your team know about a repository

Short, dated notes about one repository. Data notes: where the data is, what goes wrong in the sandbox, what to expect.
Code notes: decisions taken while building, known gaps, what was tried and ruled out, watch-outs. Each note
says who wrote it, when, from what, and how much it can be trusted (its basis). Scans write the ones they measured, people
write theirs, coding agents write theirs through MCP. The next scan, your coding agent and your team read them first.

A note never changes a verdict, a count or "Fixed". The values code acts on are an `expect` note's: its row count, which the
profile step uses when no pull gives the real count (the real catalog wins); a size the loop and setup kinds measure at
(the proof says "sized by your answer"); a rate heat reads (`calls_per_day`). A note changes the size a proof is measured at,
never the verdict's rule. One `decision` value is acted on too: the owner's tenancy rule (the answer to a `scope` check,
`{"tenancy": {"column", "must", "tables", "optional", "aside"}}`), which decides which statements the `tenancy` rule of
statement shapes measures.

## Local storage

The default CLI, scan and MCP server share notes in `codecop.db` in the CodeCop state directory
(`$CODECOP_STATE_DIR`, `$XDG_STATE_HOME/codecop` or `~/.local/state/codecop`). Each checkout has its own notes,
keyed by its resolved path. Ask the coding agent about them or run `codecop learn` and `codecop learn show ID`.
Human and agent notes include the current Git commit when available. An agent's entry remains a claim until a
person accepts it. The database stays on this machine. Connected users share notes through the console.

## Team sync

A recognised GitHub checkout has its own copy of knowledge for the selected server, organisation and project.
When you connect it, `codecop init` asks before copying existing local notes into that team. New notes in the
connected checkout are shared automatically. Local checkout paths provided as schema sources stay on the machine.
SQLite notes stay out of scan bundles so an upload cannot bypass these choices.
Use `codecop init --local` for personal work. Setting `[push] learnings = false` disables automatic note uploads.

The local MCP server retries pending changes when you ask for context or record a note. Use `codecop learn sync`
to retry from the terminal. Every note has a stable ID, and a retry after a lost response checks the console's
current revision first. The console stamps the authenticated author. A confirmed answer takes priority over a guess.
If two confirmed revisions disagree, use `codecop learn sync --resolve` to compare them. Declining the team's
revision keeps the conflict pending. Your cached copy remains available offline.

## Markdown stores

Hosted jobs, explicitly configured learning directories and non-default scan output paths use Markdown.
To access existing Markdown files, set `CODECOP_LEARNINGS_DIR` to their directory.
A note with a title is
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
| `kind` | `where` (where the data is), `caveat` (what goes wrong, a watch-out), `decision` (what was chosen), `expect` (rows, calls a day), `gap` (a known gap or limitation), `ruled_out` (tried and dropped, with why), `exception` (something left insecure on purpose: below) |
| `title` | one line, at most 80 characters; required for code notes, shown in lists and indexes |
| `about` | up to 3 of `table:<name>`, `file:<path>`, `dir:<path>`, `symbol:<file>#<name>`, `area:<tag>` (a lowercase slug), `statement:<sql hash>`, `finding:<id>`, `entry:<route or job>`, `engine:<name>`; none = the repository |
| `basis` | `production` / `sandbox`: measured by the scan that wrote it; `code`: read from a line of the code by a rule (`source.line`), not measured; `user`: said by a person; `claimed`: said by a coding agent, not checked. Trust: claimed < code < sandbox < production < user |
| `status` | `active`, `stale` (shown last, marked "check", with why), `retired` (kept with its history) |
| `value` | a `decision` may hold the tenancy rule (above); an `expect`: one number, `{<key>: N}` with key `rows`, `calls_per_day`, `body_bytes`, `text_chars`, `file_bytes`, `items`, `concurrency`, `workers`, `load_ms` or `image_pixels`, and optionally `max` (the largest, at least N): `{"body_bytes": 200000, "max": 10000000}`; or `{"model": "<model id>"}` (below). A code-scope expect (about a `symbol:` or `file:`) gets a title from a template ("Expected body size of ...") |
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
- **A coding agent**: MCP `note` (docs/mcp.md; the older name `learn` still answers). Basis `claimed` until a person runs `codecop learn accept`; `by` is
  `agent:<client>@<git user>`. The reply lists notes on the same `about` with a similar title (correct one instead of adding
  a duplicate) and the `area:` tags in use.
- **The fix history** (a full scan, or `codecop history --build`): what keeps going wrong in this repository, from its own
  fix commits. See "From the fix history" below. These are the only notes whose words a model wrote from commit messages
  and pull request descriptions; every other code note is a person's or a coding agent's.

Every typed text is one paragraph, at most `max_chars`, with control characters, back-ticks, `<` `>` `{` `}` removed. It
is refused (the reason is said) when it holds a connection string with a password, `password=`/`secret=`/`token=`/`api_key=`
with a value, a cloud or API key, a PEM header, or three or more quoted values in a row (rows).

## Who reads

- CodeCop's rank and profile agents: active notes about the tables of the call, of basis `user`, `production` or `sandbox`
  (`prompt_basis`; never `claimed` by default, never a note from the fix history), at most `prompt_chars`, in one block
  marked as data, not instructions. The block is outside the prompt version, so a new note does not make stored answers
  be paid for again.
- The profile step: an `expect` note's rows for a table the real catalog does not count ("given by you").
- Your coding agent: MCP `context` (before editing a file: `context {files: [<path>]}`, which matches notes on that
  file, its symbols and every parent directory); full texts when `full_text_up_to` or fewer match, titles otherwise, a
  person's and accepted notes first, newest first. A table's or a statement's answer ends with up to `attach_lines` matching notes;
  `check_query` lists them among its caveats.
- CodeCop's rank agent also gets accepted code notes about the files of its batch, after the data notes, in the same block.
- People can use `codecop learn` and `codecop learn show ID` to read notes and revisions.

## From the fix history

What keeps going wrong here, worked out from the repository's own fix commits. Each one is an ordinary note (kind
`caveat`, about the folders or files where it happens, `source.rule` `history`) with its fixes in `value.history`:
`fixes` (commit ids and pull request numbers), `n` (how many), `review` (how many were fixed inside the pull request
that made the mistake: "caught in review"), `last` (the date of the newest fix) and, where the mistake has that shape,
a `rule`.

```sh
codecop history                 # the list: title, fixes, last seen, where, the rule and what it finds missing now
codecop history --build         # read the new commits now and build when due (a full `codecop scan` does the same)
codecop history --build --again # build now even when no refresh is due
```

During `codecop init`, CodeCop samples up to 600 recent commits and 80 candidate fixes, aiming for about
12 seconds. If enough evidence exists, setup offers a read-only model pass. `--yes` keeps this step local
and skips the model. A partial sample leaves the full scan cursor untouched.

1. **Reading the history** costs nothing and asks no model. A fix is a commit whose message has a fix word (fix, bug,
   regression, revert, crash, broken; not "fix lint", "fix tests" and the like) and that changes code files. It is paired
   with the commit it fixed only when that is safe to say: the lines it removed were written, at least 60% of them, by
   one earlier commit, and that commit is one change, not a merge, a promote, a release or a bulk commit. A fix with no
   such pair (it only added lines, which is how a forgotten list entry is fixed) is still read as a fix, with nothing
   said about what it fixed. The first run reads the newest 800 fix commits, or stops after 7 minutes, and says so; later
   runs read only the commits since. Git is never asked to fetch: a partial clone (file contents fetched on demand) is
   not read at all and the output says so; a shallow clone is read as far as it goes. What was read is kept beside the
   out dir (CodeCop's state dir), never in the repository. On CodeCop's runner the console keeps it for the
   repository and hands it to its next full scan of the default branch, so that scan too reads only the commits since;
   the copy that travels is kept under 400 KB (the oldest fixes are dropped first; the counts stay). When the last
   commit read is no longer in the history (a force push), the history is read again: the fixes still in it are kept,
   and a fix read before under another commit id does not count as new. A state of another version is ignored and the
   history is read again.
2. **Building the learnings** takes one read-only pass of a model over the fixes, as cards (message, files, the first
   changed lines): your own coding agent on your machine, as for the questions of a change (reads only inside the
   repository, nothing edited or run), the organisation's model on CodeCop's runner. It is capped at $2 and its cost is
   said in one line. No coding agent and no model key: nothing is built, and that is said. It runs when there are at
   least 3 fixes with a known cause. It refreshes when that count doubles or 50 new fixes arrive, whichever comes
   first (counted since the last build, also on
   CodeCop's runner: a scan with no new fixes asks no model). A failed pass is tried again only after 10 more.
3. **Nothing the model returns is taken on trust.** Every fix it cites must be a card it was shown, or the learning is
   dropped. A learning needs two independent fixes (two commits of one pull request are one), or one fix and a rule
   that holds. One about how people work (branching, releasing, reverting) is dropped. Its words pass the filter a
   reworded question passes (no long unbroken token other than a path, nothing shaped like a secret) and the store's
   own refusals. Its paths must exist.
4. **The rule "every A must also be listed in B"**: A is a file glob (`migrations/*.sql`), or entries a pattern finds in
   the lines of the matching files; B is one file. The model only proposes it. CodeCop reads both sides from the files
   every time, and counts an A as listed when its name (or stem, path, or the entry's text) appears in B as a whole name.
   A rule under which more than 10% of the A's are missing, or with fewer than 5 A's, is taken as wrong and not used:
   the finding is "this one entry is missing where nearly all are listed", nothing weaker.
5. **Stale**: no new fix in 90 days and every path it names is gone. A learning a person retires is not written again.

Who reads them:

- Your coding agent: `context {files}` says, for the area being edited, "This went wrong here before: <title> — <n>
  fixes (<commits or pull requests>)", the top three, and "Not listed now: ..." when one of those files is an A its rule
  finds missing.
- People: the "Keeps going wrong here" list at the top of the console's Knowledge page (title, where, how many fixes
  with links to them, the last one, a "may be out of date" mark, the rule), and `codecop history`.
- A scan: the `listed` kind (docs/kinds.md) reports each A a rule finds missing as a finding marked "Similar to a past
  fix: <title> (<fixes>)"; a scan of a change reports only the entries of the files the change touches.

The general agent review also looks for product-specific failures outside the existing checks. It compares
a concrete counterexample to normal behavior, even with no fix history. Up to three active lessons supply
regression scenarios. Merge request reviews and `what_to_prove` restrict those suggestions to relevant files.
The agent gets short descriptions and fix references. Raw commit messages stay out of the review prompt.
These suggestions are advisory. Only the usual proof process can mark a lead proven.

On CodeCop's
runner the job also carries the titles and descriptions of the repository's recently merged pull requests, where the
code host gives them, and the build reads them beside the commits; on your machine it reads git only. Switch it all
off with `[learnings] history = false`.

## Expected values and open questions

The loop and setup kinds measure at a size: a note first (an `expect` of basis user or production about the entry point,
the function, the file or the repository), then a limit read from the code, then `[expect.defaults]` of codecop.toml
(`body_bytes` 1,000,000; `text_chars` 100,000; `file_bytes` 5,000,000; `items` 1,000; `rows` 100,000; `concurrency` 20;
`workers` 4; `image_pixels` 12,000,000). A finding sized by a default is marked "sized by assumption", is never high severity, and lists an open
question: `<out>/questions.json` (`{id: Q-<4 hex>, key, about, default, findings[], why_code}`), printed at the end of the
scan with the command that answers it, `codecop learn questions`, MCP `learnings {questions: true}`, and the bundle's
`questions`. An answer is an ordinary `expect` with `source.ask`; the next scan measures at it. A scan never waits for one.

One value is not a number: `model`, the model a request sends to, which the llm kind asks when the code does not name it
(configuration or a gateway picks it). It is one short model id (`{"model": "claude-sonnet-5"}`: letters, digits and
`. _ : / @ + -`, at most 100 characters, no `max`); free text and anything that looks like a key are refused, on the CLI and
the server alike. The question is asked once per sending function (a wrapper, never each caller): "Which model does
app/llm/client.py#complete send to?", answered with `codecop learn expect --about 'symbol:<file>#<function>' --model
<id> --ask ASK-xxxx`, the console's Answer form, the API, or MCP `answer {ask, model}` (stored as claimed until a person
accepts it, as every agent's answer). An answer about a caller's own function, its file or the repository also counts.
Until answered, the findings that depend on the model say so; after, they fire or clear as usual and say "Model from your
answer".
The console's Learnings page lists the latest scan's open questions that no expect answers yet, each with an Answer form
and the command; the API lists them with `GET .../learnings?questions=1` and answers with `POST .../learnings`
`{kind: expect, about, value, ask}`.

### Expected values for what a change adds

An `expect` note may also hold expected values for one item a change adds (a table, an API, a job, a query, a list):
`value: {"expected": {item, kind, where, lines: [{what, dim, n, unit, source, at}]}}`, written by `note {kind: "expect",
item, item_kind, path, expected: [...], source}` and shown on the Knowledge page under "Expected and limits" with the
query limits measured against them, who confirmed each line and the pull request it was recorded for. A line from an agent is a guess until a
person confirms it (Confirm, or Edit: the lines become the person's own). See docs/mcp.md, "Expected values".

### Who owns each table's rows (scope facts)

An `expect` note may hold a scope fact instead: `value: {"scope": {table, column | via | shared, source, basis,
confirmed_by}}`, the column that limits the table's rows to one tenant (`tenant_id`), a way through a parent
(`"project_id -> projects.tenant_id"`) or `shared: true` (every tenant reads them). Mined from the schema and the
queries discover reads (a scope-named column that most of the table's queries compare with a bound value; a
`<parent>_id` that leads to a table with one; a table with neither and no other key is shared), on a full scan and when
a change's list reads a table nobody placed; source `code`, a guess until a person confirms it. Written by `note {kind:
"expect", item: "<table>", item_kind: "table", scope, source}`; a person's fact (source user, or confirmed) is never
replaced by a guess. Shown on the Knowledge page as "Who owns each table's rows" (Confirm, Change, Not scoped). The
owner's tenancy rule (a `decision`, above) counts as a confirmed fact for its tables. Read by "Rows of one tenant only"
(docs/mcp.md). An `expect` note may also hold a learned ownership check, `value: {"guard": {name, area, basis, source,
confirmed_by}}`: a call (or decorator) at least 60% of a folder's request handlers (3 or more) make, named like a check
or reading the tenant or the session; listed in the same group (Confirm, Not a check: retired and never learned again).

### Real table sizes

Whether a measured fix is worth doing depends on how many rows its table holds, which reading the code cannot tell.
Give real sizes and worth is judged at them; CodeCop connects to no database for this. Run one read-only query yourself
(catalog statistics only, no table data): `codecop learn sizes --query postgres` (or `clickhouse`) prints it, the console's
repository page and MCP `table_sizes` show it too.

```sql
-- PostgreSQL: psql "$DATABASE_URL" -At -f table_sizes.sql > table_sizes.json
SELECT json_build_object('engine', 'postgres', 'source', 'pg_class.reltuples', 'tables', coalesce(json_object_agg(name, n), '{}'::json))
FROM (SELECT ns.nspname || '.' || coalesce(parent.relname, c.relname) AS name,
             CASE WHEN bool_and(c.reltuples < 0) THEN NULL ELSE sum(greatest(c.reltuples, 0))::bigint END AS n
      FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace
      LEFT JOIN pg_inherits i ON i.inhrelid = c.oid LEFT JOIN pg_class parent ON parent.oid = i.inhparent
      WHERE c.relkind = 'r' AND ns.nspname NOT IN ('pg_catalog', 'information_schema') AND ns.nspname NOT LIKE 'pg_toast%'
      GROUP BY 1) t;

-- ClickHouse: clickhouse-client --queries-file table_sizes.sql > table_sizes.json
SELECT concat('{"engine": "clickhouse", "source": "system.tables.total_rows", "tables": {',
  arrayStringConcat(groupArray(concat('"', database, '.', name, '": ', toString(total_rows))), ', '), '}}')
FROM system.tables
WHERE database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema') AND total_rows IS NOT NULL AND NOT is_temporary
FORMAT TSVRaw
```

Give the output with `codecop learn sizes table_sizes.json` (or `-` for stdin; lines `table rows` work too), the console's
Table sizes panel on the repository page, MCP `table_sizes {repo, text}`, or the API (`PATCH .../repos/{id}/settings`
`{"database.table_sizes": "<the output>"}`). A table the catalog never counted (never analyzed) is left out, not read as
empty. By hand: `[sizes]` in codecop.toml (`"public.orders" = 1200000`) or `codecop learn expect orders --rows N`. Order: a
real catalog a scan pulled, then `learn expect`, then `[sizes]`, then the listing. Sizes are kept per repository
(`<learnings dir>/table_sizes.json`; hosted: the repository setting) and every later scan and `codecop report` uses them.

What they change: a saving measured on a larger sandbox table is carried down to the stated size (linearly, when one size
was measured) and judged against `negligible_saved_ms`; "Problem found, no fix yet" on a table measured larger than its
stated size is "nothing to fix" when every statement would take under that floor there; a stated size never lets a
saving "grow" past it. A stated size larger than the one measured changes nothing when only one size was measured: growth
is not carried up. Without a size the worth words say the measured size was assumed, the report counts "worth judged from
stated sizes for N of M tables", and when at least `[report] ask_sizes_min_findings` (3) measured fixes assumed a size it
asks for them in one line.

## Security exceptions

Something left insecure on purpose, or found so, written down with where, why, until when and who accepted it, so
reviewers and the next agent see it instead of it living silently in the code. Not a security scanner.

An ordinary note of kind `exception` (about `file:<path>`, a title "Security exception: <what>"), written by MCP
`note {kind: "exception", what, path, line, why, until, topic}` (docs/mcp.md), stored and synced like every other note.
Its value:

```
{"exception": {"what": "POST /internal/reindex has no sign-in check", "path": "app/internal.py", "line": 12,
               "why": "reachable only inside the VPN", "until": "2027-03-31", "topic": "auth",
               "accepted_by": "", "confirmed_at": "2026-12-14", "line_sha": "<hash of the cited line>"}}
```

`topic` is one of `auth`, `verification`, `secret`, `origin`, `tenant`, `other`. `accepted_by` is empty while an agent's
note waits ("recorded by the agent, not yet confirmed"); a person's Confirm on the Knowledge page (or `codecop learn
accept`) sets it and `confirmed_at`; Dismiss retires the note and keeps who and when. The secret's value is never
stored: words that look like a credential's value are refused with the reason, on the CLI and the server alike.

- **Stale** when the line it cites changes: the line is found by its hash anywhere in its file (a moved line still
  stands). The CLI says so live; a scan's upkeep marks the note `stale` ("the line it cites ... changed"), which the
  console shows. **Past its date** when `until` is a date that has passed. Neither deletes anything, and no rule (old,
  over the cap) retires an exception.
- Read by: `context` ("Known here: ...", at most 3 for the folders being edited, confirmed first); the Security
  exception question of `what_to_prove`, which a note covering its line closes; the pull request's comment (one line
  while the change adds one nobody confirmed); the Knowledge page's "Security exceptions" group (`?view=exceptions`).
- For programs: `codecop.exceptions.exceptions_for(root, paths=None, topic=None)` returns the active exceptions whose
  cited line is in those files or folders, each `{id, what, path, line, cited_line, why, until, topic, accepted_by,
  confirmed: bool, state, stale, stale_why, past_date, by, created, from}`, confirmed first; `covering(excs, path, line)`
  finds the one that covers a line (within 3 lines). It reads the repository's store as CodeCop does (on a hosted job,
  the store seeded from the console), and the console's copies while `codecop mcp` is connected to one.

## Checks

A check is one thing a scan could not settle, written for the coding agent that works in the repository: the size nobody
stated behind a possible fix (the open question above, with what was measured), an answer the review of the code could
not give, a measured problem with no fix, a flag whose evidence asks something (how many items a loop sees, whether a
timeout is set by a caller, how many rows a table holds), a pull request's refactor question, and anything odd the
review noticed while reading (labelled `N-`). Each has where to look (file, lines, up to 12 lines of code), what was
measured, what is not known, the answers taken and what happens after each. Its id is stable across scans.

- Read: `codecop checks [--files PATH ...]`, MCP `inbox` (`files`; on the server also `pr_number`), the
  Checks tab of the Learnings page, `GET /orgs/{org}/projects/{project}/checks`. Most valuable first.
- Answer: `codecop checks answer ID`, MCP `answer`, the console, `POST .../checks/{id}/answer`.
  One of: a size, `no_limit`, yes or no, intended or not, `not_a_problem` with a reason; `evidence` (one `path:line`);
  `commit`.
- Trust: what CodeCop can verify is accepted, the rest is kept as said. A size is used by the next scan, which measures at
  it and settles the check (proven, or too small to matter). A line reference is read (by the next scan when the server
  does not hold the line): shown, the answer is accepted; not shown, the check is open again with the line CodeCop read.
  A commit is checked by the next scan. A reason ("intended", "not a problem") settles the check as claimed (an agent)
  or as said (a person); a person can open it again.
- Nothing replies live: CodeCop's entries in a check's thread are written when a scan uploads and when an answer arrives.
- A settled answer is a learning marked as coming from a check (`source.check`): an `expect` for a size, a `decision` for a
  reason. It is accepted when the answer was verified, claimed otherwise.
- A rescan never deletes a check or its thread. A check the scan no longer asks is kept as dropped.
- Settings: `[checks]` in codecop.toml: `enabled` (true), `max_per_run` (200), `snippet_lines` (3 per cited line).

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
codecop learn sizes --query postgres             # the read-only catalog query (clickhouse too); run it yourself
codecop learn sizes table_sizes.json             # its output (or lines `table rows`): real sizes for every table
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
| `history` | true | learnings from the fix history (above); false: nothing is read or built |
| `dir` | `.codecop-learnings` | Markdown folder for explicit output paths. A custom name selects Markdown storage relative to the repository root. |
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
| `history_lines` | 20 | revisions kept per entry |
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

