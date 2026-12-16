# CodeCop

CodeCop helps a coding agent check changes, test fixes and remember what it learns about a project.
Start in a repository with the CLI installed.

```sh
codecop init                       # optional guided setup
codecop init --local --yes         # offline discovery and a static map, no questions
codecop init --sibling ../worker   # include a related checkout
```

Setup asks about missing definitions, the product, table sizes and tenant ownership when relevant.
Type `?` to defer a question. Rerun setup to pick up unanswered questions. Use `--no-map` to skip the architecture
map or `--rebuild` to refresh it. The optional model pass shows estimated time and cost.
Confirm once to use the suggested limit. Large projects can start with an overview grouped by purpose.

Setup also indexes package manifests, test helpers and fixtures without running them. During verification,
CodeCop prepares dependencies on demand and runs focused scenarios in an offline container. Later local
scans can reuse a successful setup and rerun saved scenarios when the code and contract still match.

Run `codecop view` from a checkout to open a private, offline snapshot in your browser. Browse the saved
architecture map and scan report, search active knowledge, review setup questions, and inspect the last ten
local tasks and recorded evidence. Run it again to refresh. Use `codecop view --no-open` to print the path.
The viewer does not start a server, run a scan or call a model. Keep the generated files private.

Install the CodeCop plugin for Codex from your terminal on macOS or Linux.

```sh
codex plugin marketplace add notAI-tech/codecop && codex plugin add codecop@codecop
```

Start a new Codex session in your repository and ask “What does CodeCop know about this project?”
The plugin provides the skill and starts the local MCP server using an installed CLI, then tries
`uvx codecop` or `pipx run codecop` if needed. The first download needs network access.
No console login or AGENTS.md edit is required. Use either the plugin or a manually registered server.

Without the Codex plugin, register the local MCP server once with `codex mcp add codecop -- codecop mcp`.
Run `codecop skill install --agents-md` in the project to add the workflow to `AGENTS.md` and install the Claude
skill. Restart Codex. The workflow asks the agent to check context before edits and record work and test results.

In Claude Code, install the plugin with `/plugin marketplace add notAI-tech/codecop` followed by
`/plugin install codecop@codecop`. Its first local context request offers setup. You can keep coding without it.
Ask your agent to show the project, search notes, find a route in the map or review recently recorded work.
See [MCP setup](../docs/mcp.md) for other clients and team connections.

Run a full scan separately when you want benchmarks and a report.

```sh
codecop scan .
codecop coverage <out-dir>
```

The PostgreSQL driver (pg8000, pure Python) is installed with CodeCop: the transaction and connection sandboxes and
`codecop db` use it. Sandboxes need Docker or Podman.

Home: https://codecop.dev · Console: https://app.codecop.dev
