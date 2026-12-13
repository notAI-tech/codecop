# CodeCop plugin for Claude Code

One install gives Claude Code two things:

- CodeCop's local MCP server: `codecop mcp`, started in the repository your session works in. Ten tools on your working
  tree: `what_to_prove`, `prove`, `check_query`, `request_review`, `context`, `inbox`, `answer`, `note`, `report`,
  `scan`. No console needed. Signed in (`codecop login`, or `CODECOP_TOKEN`), the same server also reaches your CodeCop
  console: it uploads your proof, reads the expected values recorded there, and measures on CodeCop's runner;
- the `codecop` skill: read `context` before editing; after a change that touches a screen, a query, a loop or a model
  call, ask `what_to_prove` and `prove` each row or record a blocker (no rows: nothing to prove); optionally
  `request_review` on a draft pull request; answer what waits in the `inbox`; only Fixed and Shown are proof, Claimed is
  not, a trade-off never is a win; never spend without a budget from the user.

First steps:

```sh
pipx install codecop                       # 1. the CLI (the plugin runs it)
```

```
/plugin marketplace add notAI-tech/codecop
/plugin install codecop@codecop            # 2. the plugin, typed inside Claude Code
```

3. Build as usual. 4. Optionally `codecop login`, for the console.

Without the plugin, `claude mcp add codecop -- codecop mcp` and `codecop skill install` do the same. Use one or the
other. A server added with exactly that line is the same command, so Claude Code starts it once; one added another way
(`codecop mcp --print-config`, other arguments) is a second server with the same tools: remove it
(`claude mcp remove codecop`).

When the `codecop` command is not installed, the plugin runs it with `uvx` or `pipx run` if either is there. With
neither, `/mcp` shows the server failed with "The command line tool is not installed: install it with pipx (or install
uv), then restart Claude Code." The sandbox needs Docker or Podman. See `docs/mcp.md`.

Privacy: https://app.codecop.dev/privacy
