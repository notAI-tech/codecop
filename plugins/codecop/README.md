# CodeCop plugin for Codex and Claude Code

Install the CodeCop plugin for Codex from your terminal on macOS or Linux.

```sh
codex plugin marketplace add notAI-tech/codecop && codex plugin add codecop@codecop
```

Start a new Codex session in your repository and ask “What does CodeCop know about this project?”
You can use the plugin without installing the CLI. If the server needs setup, ask your agent to
“Set up the CodeCop plugin runtime”. Approve the private uv download and restart the agent.
The first download needs network access. Both clients use an existing CLI first, then uvx, then pipx.
No console login or AGENTS.md edit is required. Use either the plugin or a manually registered server.

The plugin provides the following in Claude Code and Codex.

- CodeCop's local MCP server: `codecop mcp`, started in the repository your session works in. Tools on your working
  tree: `what_to_prove`, `prove`, `check_query`, `request_review`, `context`, `inbox`, `answer`, `note`, `report`,
  `scan`, `create_pr` and `update_pr`. PR publication uses GitHub credentials. Signed in (`codecop login`, or `CODECOP_TOKEN`), the same server also reaches your CodeCop
  console: it uploads your proof, reads the expected values recorded there, and measures on CodeCop's runner;
- the `codecop` skill: read `context` before editing; after a change that touches a screen, a query, a loop or a model
  call, ask `what_to_prove` and `prove` each row or record a blocker (no rows: nothing to prove); optionally
  `request_review` on a draft pull request; answer what waits in the `inbox`; only Fixed and Shown are proof, Claimed is
  not, a trade-off never is a win; never spend without a budget from the user.

- a [managed PR hook](../../docs/mcp.md#managed-github-pull-requests). Agent-created GitHub PRs use CodeCop
  by default. Run `codecop pr preference off` to opt out for the checkout. In Codex, review and trust the plugin hook under
  `/hooks` before relying on it. The hook never posts a PR or changes an existing one.

In Claude Code, enter these commands inside the agent.

```
/plugin marketplace add notAI-tech/codecop
/plugin install codecop@codecop
```

Without the plugin, `claude mcp add codecop -- codecop mcp` and `codecop skill install` provide the server and skill without the shell hook. Use one or the
other. A server added with exactly that line is the same command, so Claude Code starts it once; one added another way
(`codecop mcp --print-config`, other arguments) is a second server with the same tools: remove it
(`claude mcp remove codecop`).

## Runtime and updates

On macOS or glibc Linux (arm64 and x86_64), the skill can install a checksum-verified release of
Astral uv under `~/.codecop/plugin/bin` with your consent. It needs curl, tar and sha256sum or shasum.
It leaves your PATH and shell profiles alone. uvx downloads Python if needed and resolves CodeCop
from PyPI. Use `~/.codecop/plugin/current/bin/codecop` for shell commands after first startup.

The managed runtime checks for updates in the background on startup at most once per day.
A candidate must pass `codecop mcp --help` before activation. Failed downloads leave the cached
runtime available offline. Restart to pick up a new version. Set `CODECOP_AUTO_UPDATE=0` in the
agent environment to disable refreshes or `CODECOP_PLUGIN_VERSION=0.5.0` to use a specific release
under `~/.codecop/plugin/pins/0.5.0/current`. Existing CLI installations and pipx-only launches
follow their own package manager's update policy. Plugin skills and hooks update via the marketplace.

To reclaim cached versions, close both agents and remove only `~/.codecop/plugin/cache`.
The next launch needs network access. The sandbox needs Docker or Podman.

Privacy: https://app.codecop.dev/privacy

### Work activity

The plugin registers prompt submission and stop hooks for work reports. Review and enable the hooks in your
agent. They need the installed `codecop-activity` command (included with CodeCop) or an offline uvx cache.
Manual CLI installations without the plugin can run `codecop skill hooks codex` or `codecop skill hooks claude`.
Use `--remove` to unregister those manual hooks.

Activity means time between submission and response, clipped to the work session. It includes waiting for tools
and approvals. A pause runs from a response to the next submission in the same session while no other turn
is active. Gaps of 30 minutes or longer count separately as interruptions. Pause totals, averages and longest
pauses exclude those interruptions. Neither contributes to active time. Gaps across sessions and time after
the final response are excluded. These timings cannot establish what the developer was doing between turns.
Ambiguous conversations or incomplete timing can leave a metric unknown. Only Codex supplies a turn count here. [Claude Code may submit automatic prompts](https://code.claude.com/docs/en/hooks#userpromptsubmit).
[Codex hook reference](https://developers.openai.com/codex/hooks/).

Codex can provide the active model on prompt and stop events. Claude Code registers additional session start
and model switch hooks. The work report uses the last known model ID for a matching conversation or the
agent's reported model if available. Missing IDs stay unknown.

Inside Git checkouts the hook keeps timestamps, event types, provider names, model IDs and hashed identifiers locally.
The next event removes records older than seven days. No prompts, tool input, replies or transcripts are saved.
Only the model ID, aggregate counts and seconds from hooks can accompany a shared work report. Set `CODECOP_ACTIVITY=off` for the
agent and MCP server to disable hook collection and use.
