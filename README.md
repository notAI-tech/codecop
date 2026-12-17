# CodeCop

CodeCop gives coding agents project memory, verification and accountability.
It maps related repositories, remembers past fixes and helps agents decide what to test.
Review the evidence locally or include it in a merge request.

## Get started locally

```sh
pipx install codecop
codecop init
codecop view
```

Run these commands in your repository. For a static map without a model call, use
`codecop init --local --yes`. The [agent plugins](#with-a-coding-agent) can also offer setup.
A console account is optional.

Run `codecop scan .` for a full scan. Database sandboxes use generated data to compare results and
measure the work a query does before and after a change. Containerized checks need Docker or Podman.
The PostgreSQL driver is included.

## What it looks for

- **Query rewrites**: the same result with fewer rows or bytes read.
- **Indexes and table layout**: indexes, sorting keys, projections and partitions, with the cost on the insert side.
- **Writes**: inserts, updates and deletes benchmarked like reads.
- **Queries in loops**: one statement per item where one batched statement would do.
- **Transactions and locks**: contention, lost updates, deadlocks.
- **Regular expressions**: patterns that backtrack on hostile or long input.
- **Outbound calls**: a client made per call, blocking calls in async code, calls with no timeout.

Each finding ends in one of four states: Fixed, Problem found, no fix yet, Couldn't test, Nothing to fix.

## With a coding agent

Install the CodeCop plugin for Codex from your terminal on macOS or Linux.

```sh
codex plugin marketplace add notAI-tech/codecop && codex plugin add codecop@codecop
```

Start a new Codex session in your repository and ask “What does CodeCop know about this project?”
You can use the plugin without installing the CLI. If the server needs setup, ask your agent to
“Set up the CodeCop plugin runtime”. Approve the private uv download and restart the agent.
The first download needs network access. Both clients use an existing CLI first, then uvx, then pipx.
No console login or AGENTS.md edit is required. Use either the plugin or a manually registered server.

In Claude Code, while the agent builds:

1. Open Claude Code in your repository.
2. Install the plugin, inside Claude Code: `/plugin marketplace add notAI-tech/codecop`, then
   `/plugin install codecop@codecop` (or `claude mcp add codecop -- codecop mcp` and `codecop skill install`).
3. Build as usual: the agent asks CodeCop what the change must prove and proves it on your working tree.
4. Optionally `codecop login`, for the console.

Other commands:

```sh
codecop scan .                          # the whole repository
codecop scan . --changed-since main     # what a branch changes
codecop mcp --print-config              # evidence for the agent over MCP (Claude Code, Cursor, any MCP client)
codecop ci compare . --base-branch main # new and worse findings against the base branch, for CI
```

`codecop mcp` is a local MCP server on the repository: what a change must prove and its proof, what production runs
most (from the last scan), what a change measured in the sandbox, what a table holds. See [docs/mcp.md](docs/mcp.md). For GitHub Actions, see
[docs/ci-github-actions.md](docs/ci-github-actions.md).

## In this repository

| Path | What |
|---|---|
| `cli/` | the `codecop` command (PyPI: `codecop`) |
| `runner/` | `codecop-runner`, the self-hosted runner: [docs/hosted-runner.md](docs/hosted-runner.md) |
| `.github/actions/codecop-scan` | the GitHub Action; an example workflow is in `examples/github-actions` |
| `docs/` | kinds of finding, query tags, MCP, CI, the runner |
| `schemas/` | the run bundle, run events and runner job documents |

The console at https://app.codecop.dev (team view, history, pull-request comments, the queue the runner takes jobs
from) is a hosted service and is not in this repository. The CLI works without it.

## Links

- Home: https://codecop.dev

## Licence

MIT. See [LICENSE](LICENSE).
