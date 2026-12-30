# CodeCop

CodeCop helps your coding agent check its own change before a pull request. The agent asks CodeCop what to check,
runs the tests and screenshots it needs, hands in the proof and gets fresh agents for a second look. CodeCop keeps
the record and writes a pull request that says what was found, what changed, what the evidence shows and what went
unchecked. What the agent learns comes back on the next change. CodeCop makes no model calls of its own.

## Install

In Codex, from your terminal on macOS or Linux:

```sh
codex plugin marketplace add notAI-tech/codecop && codex plugin add codecop@codecop
```

In Claude Code, inside the agent:

```text
/plugin marketplace add notAI-tech/codecop
/plugin install codecop@codecop
```

Start a new session in your Git checkout before you describe the task, so that your request is on record, and ask
"Review this change with CodeCop." The
[plugin](plugins/codecop/README.md) supplies the skill and starts the local server. For terminal use, install the
[CLI](cli/README.md) with `pipx install codecop`.

On a new machine the plugin also needs the `codecop` program. In a new session your agent asks once to set it up for
you; or install it yourself with `pipx install codecop` (or `uv tool install codecop`). Then start a new session. To
check that it worked, type `/mcp` in the agent: `codecop` is listed with its six tools (`context`, `review`, `note`,
`search`, `preview_pr`, `publish_pr`).

## How a change goes

The agent calls `context` for what the project already knows, `review` after a working change, `note` with its
answers and proof, and `review` again after fixes. When you ask for a pull request, the agent prepares it with `preview_pr`
and publishes it with `publish_pr` after review. Ask to see it first if you want the agent to wait.
Publication needs the branch pushed to GitHub and the GitHub CLI (`gh`) signed in.

- [The tools and a review round](docs/mcp.md)
- [The pull request text](docs/pull-requests.md)
- [Sign-in and sharing with a team console](docs/sharing.md)

Run `codecop whoami` to verify the signed-in account and see which organizations it belongs to. In a Git checkout it also shows the project and sync settings.

To share with a team console, in the checkout: `codecop login` (add `--server URL` when your team runs its own
console), approve in the browser, `codecop login --finish`, then `codecop sync connect ORGANIZATION/PROJECT`.
ORGANIZATION is your organisation's name on the console, which shows these commands with it filled in; PROJECT is a
name you choose for this repository, and the console creates the project on the first connect.

CodeCop makes no model calls of its own: the fresh agents are started by your own coding agent, in your own account.
The plugin keeps the messages you type to the agent on your machine, in every Git checkout where the plugin is on, so
that a fresh agent can check the change against your decisions; `codecop checks --off decisions`, run in a
checkout, switches that off for its project. The pull request text goes to GitHub only when
you request publication, and a team console receives reviews only after `codecop sync connect`.

Without a team console, `codecop view` opens the same pages on your machine: the Overview, the Product map, the
problems, the lessons and each review, drawn from this checkout's records. Nothing leaves the machine.

## License

[MIT](LICENSE), except the project pages under `cli/src/codecop_core/pages`, which are under the
[Functional Source License](cli/src/codecop_core/pages/LICENSE) (FSL-1.1-MIT): free for everyone to use, change and
share, except to offer a competing product or service. Each version becomes MIT two years after its release. See
[NOTICE](NOTICE).
