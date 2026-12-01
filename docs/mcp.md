# codecop mcp: evidence for coding agents

`codecop mcp` is a local, read-only [MCP](https://modelcontextprotocol.io) server. It gives a coding agent (Claude Code,
Cursor, any MCP client) what CodeCop measured about the repository's database statements, read from the stage files of one
out dir. It is part of the free CLI.

It never touches the network or a database, never calls an agent and never runs SQL. It reads `inventory.json`,
`findings.json`, `db_match.json`, `db_catalog.json`, `advisor.json`, `patterns.json`, `scenarios.json` and
`agent_plan.json`, and re-reads them when a new scan rewrites them.

## Set up

```sh
codecop scan                         # with a pull (codecop db pull) for production load
codecop mcp --print-config           # the JSON to paste
```

`--print-config` prints the snippet for Claude Code (`.mcp.json` in the repository) or Cursor (`.cursor/mcp.json`):

```json
{"mcpServers": {"codecop": {"type": "stdio", "command": "/path/to/codecop", "args": ["mcp", "/repo", "--out", "/repo/.codecop"]}}}
```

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

## What an agent is told

Every line names its basis: `[production]` (the pulled query log or catalog), `[sandbox]` (measured on generated data)
or `[claimed]` (a rule, the code or an agent; not measured). Sandbox figures are ratios of a change against today, never
milliseconds or sizes: a sandbox absolute is not a production figure, and agents repeat the numbers they are given.
When the sandbox was graded off against production the answer says "not judged" and the ratio is direction only.

Every answer ends with the source (out dir, files, scan commit and age) and the standing rules: nothing is a win unless
the sandbox verified it (same rows, reads less), a trade-off is not a win, an estimate is not a saving. States read
Fixed, Needs another fix, Not judged, Nothing to gain, Not examined.

## Not in scope

No hosted server, no `try` of a draft query on a kept sandbox, no code map or free-text "ask" (measured evidence
changes an agent's verdict; a generic code map does not).

The server speaks the MCP stdio transport with the `initialize` handshake (revisions 2024-11-05 to 2025-11-25); a client
that probes `server/discover` first falls back to it. It is written without the `mcp` package to keep the CLI's
dependencies small; `cli/tests/test_mcp.py` runs a stdio round trip and, where the official SDK is installed, its client.
