# codecop mcp: evidence for coding agents

`codecop mcp` is a local [MCP](https://modelcontextprotocol.io) server. It gives a coding agent (Claude Code, Cursor, any
MCP client) what CodeCop measured about the repository's database statements, read from the stage files of one out dir,
and, while the agent writes, answers for one statement at a time (the assist tools, below). It is part of the free CLI.
When you are signed in to a CodeCop server, it also lists that server's console tools (`console_*`, below).

The evidence tools (`priorities`, `statement`, `table`, `call_patterns`, `findings`, `not_asked`, `learnings`, `learn`) and the assist tools never touch the network; the evidence tools never touch a database, never call an agent and never run SQL. They read
`inventory.json`, `findings.json`, `db_match.json`, `db_catalog.json`, `advisor.json`, `patterns.json`, `scenarios.json`
and `agent_plan.json`, and re-read them when a new scan rewrites them; `learnings` reads `.codecop-learnings/` and `learn`
writes one file there. The assist tools run statements only in a
sandbox on this laptop, on generated data (and, only where a connection is opted in, plan or run the statement read-only
on a real database: see "Real database").

## Set up

```sh
codecop scan                         # with a pull (codecop db pull) for production load
codecop mcp --print-config           # the JSON to paste
```

In Claude Code, one line adds it (run inside the repository; `codecop mcp` with no arguments serves `./.codecop` over
stdio):

```sh
claude mcp add codecop -- codecop mcp
```

For other clients, `--print-config` prints the snippet for Claude Code (`.mcp.json` in the repository) or Cursor (`.cursor/mcp.json`):

```json
{"mcpServers": {"codecop": {"type": "stdio", "command": "/path/to/codecop", "args": ["mcp", "/repo", "--out", "/repo/.codecop"]}}}
```

### Skill

The tools say what was measured; the `codecop` skill tells the agent when to ask (before changing a query, ORM call,
database loop, regex or outbound call; when something is slow; before merging), the overview → finding → fix → check
loop, how to read verdicts, the learnings, tickets and the budget rule. One file, `skills/codecop/SKILL.md` (shipped in
the CLI package), served by the server:

| Route | What |
|---|---|
| `/skill/SKILL.md` | The skill (Claude Code format). `?download=1` sends it as an attachment. |
| `/skill/AGENTS.md` | The same guidance as a section between `<!-- codecop:begin … -->` and `<!-- codecop:end -->`, for agents that read AGENTS.md or rules files (Codex, Cursor, Gemini and others). |
| `/skill/install.txt` | One paragraph to paste into any agent: fetch the skill, add the MCP server. |

```sh
codecop skill install                  # ~/.claude/skills/codecop/SKILL.md (--project: ./.claude/skills/codecop/)
codecop skill install --agents-md      # also add or update the CodeCop section of ./AGENTS.md
curl -fsSL https://<your server>/skill/SKILL.md --create-dirs -o ~/.claude/skills/codecop/SKILL.md
```

Both are idempotent: the CLI replaces its own file and its own section, nothing else in AGENTS.md. In Claude Code the
plugin brings the hosted MCP server and the skill in one install: `/plugin marketplace add notAI-tech/codecop`, then
`/plugin install codecop@codecop`.

`codecop mcp [path] --out <dir>` runs the server on stdin and stdout. `path` (default `.`) is the repository: when it is a git
checkout, every answer says how many commits HEAD moved since the scan.

## Tools

| Tool | Arguments | Answers |
|---|---|---|
| `priorities` | `limit`, `state` | Statements ranked by their measured share of all bytes production read, with file:line and state. Without a pull it says so and ranks nothing by cost. |
| `statement` | `at`: file:line, finding id (`Q-011`, `O-002`) or call-site id | Today's production load; every change measured in the sandbox (rows, bytes, CPU, memory as ratios of today; same rows; insert cost); how like production the sandbox was; the verdict, the next step, a hand-off line. |
| `table` | `name` | Real rows and size, indexes, the definition in code, the statements that read it by measured load with their state, the table changes proposed with their read gain, insert cost and state. |
| `call_patterns` | `at`: file or function | Loops that query per item and queries that fire together: the loop, members, measured load, the batched form's state, what is not known. |
| `not_asked` | `limit` | What the run's budget did not ask the agent, the statements waiting for a variant, and the command that asks them (`codecop scan --budget N`). |
| `findings` | `kind`, `state`, `limit` | Findings of every kind (query, regex, transaction, …) or one: place, state, whether the harm is a wrong result under concurrency, the best measure before → after. `statement` with a finding id of any kind gives its proof and hand-off (docs/kinds.md). |
| `learnings` | `scope`, `kind`, `about`, `q`, `state`, `id`, `limit` | Read first, and before editing a file `learnings {about: <path>}`: data and code notes from earlier scans, people and agents, each with its basis. Titles, newest first; full texts when few match; `id` gives one with its history (docs/learnings.md). `table` and `statement` end with up to 3 matching notes. |
| `project` | `project` | The project this repository belongs to (it may hold several repositories): its repositories, the sibling paths read, the tables no repository defines with how many statements use each (from the server when logged in). |
| `project_update` | `add_repo`, `remove_repo`, `question` with `repo` or `dismiss` + `why`, or `connection_id` with `watch: all\|selected` | Puts a repository in the project (it is scanned next), takes one out, answers the tables question, or sets what a connection adds by itself. Needs a login. |
| `learn` | `kind`, `about`, `title`, `text`, `commit`, `rows`; or `id` / `supersedes` / `retire` / `restore` / `keep` with `why` | Writes one note to `.codecop-learnings/`, basis `[claimed]`: people and agents see it at once, CodeCop's own agent only after a person accepts it (`codecop learn accept`). Refused, with the reason, when the text holds a secret, a connection string or rows. The only tool that writes a file. |

`table` also gives column statistics (distinct values, null share, width, order correlation: from the warm sandbox's
generated rows, `[generated sandbox]`, or a pull's `pg_stats` aggregates, `[pulled real-database facts]`; none for a table
under `small_table_rows`), and each index with the statements of the last scan whose measured plan used it. Never values.

## Assist: while the agent writes

Four tools, and their CLI twins. Every question becomes one stored **ask** (`<out>/assist/asks/ask_<id>.json`, in the
form `schemas/ask.schema.json` describes, ready to upload unchanged); the tools and the CLI are views of it.

| Tool | CLI | Arguments | Answers |
|---|---|---|---|
| `check_query` | `codecop check "SQL" [--at file:line] [--candidate SQL]... [--index DDL]... [--effort] [--wait S]` | `sql` and/or `at`; `candidates` (each a statement or `{sql, setup: [CREATE INDEX ...], note}`); `effort`; `wait_s` | The verdict first, the statement to use, evidence as ratios and rows read, caveats, the ask id. |
| `plan_query` | `codecop plan "intent" [--spec spec.json] [--candidate SQL]... [--writer caller\|codecop]` | `intent`, `spec` {from, fields, filter, sort, page}, `candidates`, `writer`, `effort`, `wait_s` | Without candidates (default mode): the tables, columns, indexes, sizes and access paths needed to write one, and a statement the rules wrote from the spec (not measured). With candidates: measured like `check_query`. |
| `result` | `codecop asks [ID] [--wait S] [--cancel]` | `id`, `wait_s`, `cancel`; none: this session's asks | One ask (waiting for its measurement up to `wait_s`), or the list. |
| `sandbox` | `codecop sandbox status\|up\|down` | `action` | Warm or not, the tables loaded and at what scale, what is still warming, when it stops, what is allowed. |

**Effort.** `instant`: parse, the repository's schema (a table or a qualified column the definitions do not have makes it
"Could not be judged" with the reason), the problem shapes the rules name (`[claimed]`: OFFSET paging, every column read,
a filter or a sort no index serves, the last scan's causes), the table facts, and the state the last scan gave the same
statement, said as the scan's. No sandbox run; well under a second. `quick`: on the warm sandbox, the statement (the
scan's runnable form when the scan measured it, else your text with each placeholder typed from its column and given a
value the generated rows hold), then up to `max_candidates` candidates: yours, the variants the last scan measured for
it, the index advisor's; each with the scan's same-rows check (ties and LIMIT rules included) and, for an index that
reads less, its insert cost. Where the calling code only tests whether rows exist, the yes/no form too. `auto`
(default): instant at once, quick when it lands within `wait_s`, else the id (`wait_s: 0` returns the id at once). The server answers one request at
a time over stdio: a call that waits holds the next one, so an agent that wants to keep working passes `wait_s: 0` and
fetches the id with `result` later.

**Verdicts** are the product's states: Verified better (Fixed), Trade-off (reads less, costs inserts, memory or CPU over
a limit), Nothing to gain, Needs another fix, Could not be judged. A candidate that was not measured, returns other rows,
changes results by design, or whose sameness was not shown, is never called better. Evidence is rows and pages read as
ratios of your statement's, never sandbox milliseconds. An instant answer is never better than "Could not be judged".

**plan_query writer.** `caller` (the default, `[assist] plan_writer`): the calling agent writes candidates and CodeCop's
rules add theirs; nothing is spent on an agent. `codecop`: CodeCop's own agent (the agent runner and run budget of a
scan) writes up to three; each call is capped at `max_call_usd` and the MCP session at `session_budget_usd` (estimates,
shown on the ask). The mode selected is the one that runs: `codecop` with `codecop_writer_allowed = false` is refused,
not switched.

**The warm sandbox.** `codecop sandbox up` (or `sandbox {action: up}`, or the first quick ask when `sandbox_warm =
"on_demand"`) starts a keeper process for the out dir. It starts the engine's sandbox container (labelled with the keeper
as owner; PostgreSQL publishes no port, ClickHouse only on 127.0.0.1), loads the tables the last scan loaded at its
largest scale, each at the row count the scan measured on, from the scan's stored definitions and profile, keyed as the
bench keys its loads, and then measures queued asks one at a time. While it warms, `check_query` answers at instant and
returns the id. It removes its container and volume on `codecop sandbox down`, after `sandbox_idle_s` with no ask, on
SIGTERM, or when it fails; a keeper killed outright leaves a container whose owner is gone, which `status`, `down` and
the next sandbox start of any CodeCop run remove. Each ask's setup (an index) is dropped after its candidate. Loading
takes time: about six minutes for a 15-table PostgreSQL scan whose largest tables hold 300,000 wide rows (measured on a
laptop with podman); `sandbox_tables` keeps fewer warm.

**Real database.** Off unless a connection `codecop db` knows is opted in:

```toml
[assist.real_db.postgres]          # the connection's name, as `codecop db check` lists it
mode = "plan"                      # off (default) | plan (EXPLAIN, never executed) | execute (read-only run)
env_file = ".env.readonly"         # optional; else the environment
```

Then a quick ask also plans (or runs) the statement there, PostgreSQL only: one statement, parsed with the SQL parser and
re-rendered from its tree; SELECT (or EXPLAIN of a SELECT) only; nothing that writes, locks, sets or calls a function off
the built-in allow-list; a read-only session and a READ ONLY transaction that is rolled back; `real_statement_timeout_s`,
`real_lock_timeout_s` and `real_row_cap`; a statement with parameters gets only its generic plan (PostgreSQL 16+). What
comes back is node types, table and index names, row counts, buffers and the server's time: never a row, a predicate or
a value. Every statement sent is in `db_audit.jsonl` with the ask id. Nothing from a real database is called a win.

### Settings (`[assist]` in codecop.toml)

| Key | Default | What |
|---|---|---|
| `enabled` | true | Agents may ask at all |
| `default_effort` · `max_effort` | auto · quick | What a call gets when it names none; the highest level (this version builds instant and quick) |
| `wait_s` · `wait_s_max` | 20 · 60 | How long a call blocks for the quick result; the longest any call may block |
| `max_candidates` | 6 | Candidates measured in one ask (yours first) |
| `max_sql_chars` | 20000 | A longer statement is refused |
| `runs` | 0 | Timed runs of a statement at quick; 0: the last scan's |
| `insert_rows` · `insert_rounds` | 0 · 0 | An index's insert-cost measurement (rows per side, rounds); 0: the last scan's |
| `resources` | false | CPU and memory runs at quick |
| `statement_timeout_s` · `call_seconds` | 30 · 120 | One statement in the sandbox; sandbox time of one ask (later candidates are not run, and said) |
| `plan_writer` · `codecop_writer_allowed` · `writer_model` | caller · true · sonnet | plan_query's default writer; whether `codecop` may be selected; its model |
| `max_call_usd` · `session_budget_usd` · `writer_est_usd` | 1 · 5 · 0.15 | Agent spend of one call and one MCP session at most, and the estimate shown before a call (all estimates) |
| `sandbox_warm` | on_demand | on_demand, or off (instant only) |
| `sandbox_idle_s` · `sandbox_start_timeout_s` · `sandbox_poll_s` | 1800 · 600 · 0.2 | Idle stop; start limit; how often the keeper and a waiting call look |
| `sandbox_tables` | all | Tables to keep warm: all the last scan loaded, or a list |
| `keep_days` | 90 | Ask records older than this are removed when asks are listed |
| `small_table_rows` | 1000 | Below this, no column statistics |
| `real_statement_timeout_s` · `real_lock_timeout_s` · `real_row_cap` | 5 · 2 · 10000 | Limits on the real database |

## Console tools (remote)

The server has one MCP endpoint, `POST /api/v1/mcp` (streamable HTTP, stateless, JSON answers, a bearer token). It
serves the console tools: every project of the organisation, hosted scans, shared statuses and learnings. Each tool
calls the management API with the same token, so scopes, roles, the project restriction, the rate limit and the audit
trail are the API's.

Two ways in, one tool set:

- `codecop mcp` lists them next to the local tools once you are signed in (`codecop login`, or `CODECOP_TOKEN`) and
  forwards each call with that login. Only the tool's arguments go to the configured server; nothing from the out dir
  is sent. Without an out dir it serves the console tools alone. While signed out it lists one `console_whoami` that
  says how to sign in; calling it again after `codecop login` brings the rest (the client is told the list changed).
  `--no-remote`, or `remote = false` under `[mcp]` in codecop.toml, turns this off. `--org` and `--project` set the
  defaults; the project defaults to the scanned repository's name.
- Directly over HTTP, with a token in the `Authorization` header (`codecop mcp --print-config --http` prints this):

```json
{"mcpServers": {"codecop": {"type": "http", "url": "https://<your server>/api/v1/mcp", "headers": {"Authorization": "Bearer <token>"}}}}
```

In Claude Code the same, as one line:

```sh
claude mcp add --transport http codecop https://<your server>/api/v1/mcp --header "Authorization: Bearer <token>"
```

- Directly over HTTP with OAuth, no token to copy: `claude mcp add --transport http codecop https://<your server>/api/v1/mcp`.
  The endpoint answers 401 with `WWW-Authenticate: Bearer resource_metadata=…`; the client finds the authorization server
  (`/.well-known/oauth-protected-resource/api/v1/mcp`, `/.well-known/oauth-authorization-server`), registers itself
  (`/oauth/register`, public client, PKCE S256), and opens `/oauth/authorize` in the browser. You sign in, pick the
  organisation (or one project in it) and approve. The client gets an access token with the scopes of a `codecop login`
  token, limited to that organisation, and a refresh token that rotates on every use (a reused one ends the grant).
  Settings > General lists these clients and revokes them; so does `DELETE /api/v1/me/oauth-grants/{id}`. Server
  settings: `CODECOP_OAUTH_ACCESS_MINUTES` (60), `CODECOP_OAUTH_REFRESH_DAYS` (90), `CODECOP_OAUTH_CODE_SECONDS` (300).

### Clients

The same two servers in each client's own form: local is `codecop mcp` over stdio (run from the repository), hosted is
the HTTP endpoint with OAuth sign-in or a bearer token. `<url>` is `https://<your server>/api/v1/mcp`.

| Client | Local | Hosted |
|---|---|---|
| Claude Code | `claude mcp add codecop -- codecop mcp` | `claude mcp add --transport http codecop <url>` (OAuth in the browser), or add `--header "Authorization: Bearer <token>"` |
| Codex CLI | `codex mcp add codecop -- codecop mcp` | in `~/.codex/config.toml`: `[mcp_servers.codecop]`, `url = "<url>"`, `bearer_token_env_var = "CODECOP_TOKEN"` (the token is read from that environment variable) |
| Cursor | `.cursor/mcp.json`: what `codecop mcp --print-config` prints | `.cursor/mcp.json`: what `codecop mcp --print-config --http` prints |
| VS Code | `code --add-mcp '{"name":"codecop","type":"stdio","command":"codecop","args":["mcp"]}'` | `code --add-mcp '{"name":"codecop","type":"http","url":"<url>","headers":{"Authorization":"Bearer <token>"}}'` |
| Gemini CLI | `gemini mcp add codecop codecop mcp` | `gemini mcp add --transport http codecop <url> --header "Authorization: Bearer <token>"` |
| Zed | settings file, `"context_servers": {"codecop": {"command": "codecop", "args": ["mcp"], "env": {}}}` | settings file, `"context_servers": {"codecop": {"url": "<url>", "headers": {"Authorization": "Bearer <token>"}}}` |

Each form follows the client's own documentation (Claude Code `claude mcp add --help`; Codex "Configure with the CLI" and
"Configure with config.toml"; VS Code's MCP configuration reference; Gemini CLI `gemini mcp add`; Zed's MCP page). The
Cursor row rests on `--print-config`, as above. A client not listed takes the JSON that `--print-config` prints.

Roles are the API's. A `codecop login` token can do what your role allows: read, set statuses, add learnings (stored
`claimed`; a person accepts them in the console), start and follow hosted scans, and for an admin placing repositories (`repos:setup`; the agent key, database connections and other settings need an organisation token).
An organisation token with the "Coding agent (MCP)" access on Settings > Tokens carries the same set. Agent-mode scans
need an explicit budget. Secrets, people, deletes and settings pages stay in the console; `console_api` reads any other
GET of the management API.

`[mcp]` settings in codecop.toml: `remote` (true), `remote_timeout_s` (60), `remote_list_timeout_s` (5),
`remote_refresh_s` (300). Server settings: `CODECOP_MCP` (on), `CODECOP_MCP_MAX_CHARS` (16000), `CODECOP_MCP_LIMIT`
(15), `CODECOP_MCP_MAX_LIMIT` (100), `CODECOP_MCP_LOG_LINES` (80).

For example, in project `shop-api`: `console_overview project="shop-api"`, then `console_finding id=12`, then
`console_set_status finding=12 status="patched"`; `console_table name="orders"` for who reads and writes `orders`.

| Tool | Writes | Needs | What |
|---|---|---|---|
| `console_whoami` |  | read scopes | Who the token is, its organisations with role, what this token may do, and the projects with their last scan. |
| `console_overview` |  | read scopes | The project in fixed sections: latest scan, proven wins (Fixed), Needs another fix, trade-offs (never wins), could not be judged, coverage, open questions, not asked yet, jobs running, what changed. Each with the tool that lists the rest. |
| `console_findings` |  | read scopes | One line per finding: id, kind, state, place, production load share, best measured change with its basis, status, link. |
| `console_finding` |  | read scopes | What it is, where, production load, every measured candidate (ratios, same-output check, insert cost), the verdict and why, the hand-off text for a coding agent, status history, link. |
| `console_queries` |  | read scopes | The Queries page as lines, or one query in full with its hand-off (`key`). |
| `console_patterns` |  | read scopes | Loops that query per item and scan groups: members, measured load, the batched form's state. `fingerprint` for one, with its hand-off. |
| `console_table` |  | read scopes | Who writes and reads the table, its definition, real size across scans, proposed changes with read gain, insert cost and state, the queries that wait on it. |
| `console_map` |  | read scopes | What an entry point, a file or a path prefix reads and writes; or tables and entry points matching a text (`q`). |
| `console_search` |  | read scopes | The jump box: projects, findings, tables, entry points and runs matching a text, each with its link and the tool that opens it. |
| `console_runs` |  | read scopes | Scans newest first; one run (`run_id`) with coverage and what changed against the scan before. |
| `console_learnings` |  | read scopes | A project's notes with basis and source, newest first; full text when few match; one (`id`) with its history. Ends with the count of open questions. |
| `console_questions` |  | read scopes | Every open question the product is waiting on: id, what is asked, why it matters, and the console_answer call that answers it. Then the answers already stored. |
| `console_jobs` |  | read scopes | Hosted jobs with phase, time, est. cost and link; one job (`id`) with phases, result and the last log lines (`log: true`; `after` for the next lines). Prove jobs show as kind prove. |
| `console_repos` |  | read scopes | Connected repositories with triggers, last job and settings in effect; stored database connections by name, engine, read-only state and last check (never a host, user or database name). |
| `console_api` |  | read scopes | The escape hatch. `find`: the GET operations matching a text. `path`: one GET under /orgs/{org}/..., /me or /orgs, answered as compact JSON (reduced to `pick` dotted fields when given). |
| `console_set_status` | yes | findings:write (developer) | Mark a finding, a loop pattern, a scan group or a query's waste as patched, dismissed or open again. Dismissed needs a reason. |
| `console_learn` | yes | findings:write (developer) | Add a note to the project's learnings (stored as claimed: a person accepts it in the console), or change one by `id`: new `text`, `retire` (with `why`), `restore` or `keep`. |
| `console_answer` | yes | findings:write (developer) | Answer one open question (`ask`, from console_questions) with a number, or mark how hot a finding or entry point is (`heat`). Stored as claimed; a person accepts it in the console. |
| `console_scan` | yes | jobs:write (developer) | Start a hosted scan of a connected repository. Free by default; agent mode needs an explicit `budget_usd`. The organisation's policy may refuse a budget above its confirm-above figure. |
| `console_job_action` | yes | jobs:write (developer) | Cancel, retry or approve a hosted job. |
| `console_repo_setup` | yes | repos:setup (admin); disconnect, attach_db and check_db need repos:admin (an organisation token) | Connect, disconnect, enable or disable a repository, move it to a project, attach stored database connections, check a database connection, or list the repositories a connection can see. |
| `console_project_repos` | yes | repos:setup (admin) to change; projects:read to list | List a project's repositories (and the ones nobody placed yet), add one (`repo` id or name, or `connection_id` with `external_id`), remove one (it goes back to a project of its own; nothing is deleted), give one its own project, or start a free scan of every connected repository never scanned (`scan_unscanned`). |
| `console_undefined_tables` |  | read scopes | Tables the project's repositories use but none defines, with how many statements use each and the question id console_answer_tables closes. `schema: true` lists the tables each repository defines instead. |
| `console_answer_tables` | yes | repos:setup (admin) | Say which repository defines the project's undefined tables (it joins the project and the project is scanned again), or dismiss the question with `why` (kept as a decision learning). |
| `console_watch` | yes | repos:setup (admin) | Set what a repository connection watches: `all` (every repository it can see is added and indexed by a free scan) or `selected`, with include/exclude patterns. |
| `console_ticket_create` | yes | tickets:write (developer) | If a CodeCop finding looks wrong, a scan failed, or you have an idea to make CodeCop better for this repository, file it here; check back with console_ticket_get for our answer. `kind`: problem (a wrong finding, a crash, a missing table definition), idea or question. Attach `run_id` or `finding_id` for context. Never include secrets, connection strings or production rows. |
| `console_ticket_list` |  | tickets:read | The tickets sent to CodeCop and whether CodeCop answered. If a CodeCop finding looks wrong, a scan failed, or you have an idea to make CodeCop better for this repository, file it here; check back with console_ticket_get for our answer. |
| `console_ticket_get` |  | tickets:read | One ticket and its whole thread. If a CodeCop finding looks wrong, a scan failed, or you have an idea to make CodeCop better for this repository, file it here; check back with console_ticket_get for our answer. |
| `console_ticket_reply` | yes | tickets:write (developer) | Add to a ticket's thread (opens an answered one again), or `close` it when done. |

### Tickets: talking back to CodeCop

When a finding looks wrong, a scan failed, a table definition is missing, or the agent has an idea or a question, it
files a ticket and reads our answer later:

```
console_ticket_create kind="problem" title="Finding looks wrong: the index exists" body="…" finding_id=12
console_ticket_get id=7        # the thread, with CodeCop's answer
console_ticket_reply id=7 body="Confirmed on the next scan." close=true
```

States: `open` → `answered` → `planned` → `fixed`, or `declined`; `closed` when the asker is done (a reply opens it
again). The same from a terminal: `codecop ticket new|list|show|reply`; from the API: `/api/v1/orgs/{org}/tickets`;
in the console: Help > Tickets. Limits: `CODECOP_TICKETS_MAX_BODY_CHARS` (20000) and
`CODECOP_TICKETS_PER_ORG_PER_DAY` (200). Never put secrets, connection strings or production rows in a ticket.

## What an agent is told

Every line names its basis: `[production]` (the pulled query log or catalog), `[sandbox]` (measured on generated data)
or `[claimed]` (a rule, the code or an agent; not measured). Sandbox figures are ratios of a change against today, never
milliseconds or sizes: a sandbox absolute is not a production figure, and agents repeat the numbers they are given.
When the sandbox was graded off against production the answer says "not judged" and the ratio is direction only.

Every answer ends with the source (out dir, files, scan commit and age) and the standing rules: nothing is a win unless
the sandbox verified it (same rows, reads less), a trade-off is not a win, an estimate is not a saving. States read
Fixed, Needs another fix, Not judged, Nothing to gain, Not examined.

## Not in scope

No OAuth sign-in for connector directories (the console tools take a bearer token), no starting a prove job from MCP (`codecop scan --sandbox hosted`), no hosted warm sandbox, no management-API routes or console pages for asks yet, no thorough level (two
sizes, CodeCop's agent at check time), no diff input, no writes in `check_query`, no code map or free-text "ask"
(measured evidence changes an agent's verdict; a generic code map does not).

The server speaks the MCP stdio transport with the `initialize` handshake (revisions 2024-11-05 to 2025-11-25); a client
that probes `server/discover` first falls back to it. It is written without the `mcp` package to keep the CLI's
dependencies small; `cli/tests/test_mcp.py` runs a stdio round trip and, where the official SDK is installed, its client.
