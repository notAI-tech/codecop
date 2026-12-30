# CodeCop CLI

The `codecop` command and local MCP server. Your coding agent uses it to check its own change before a pull request:
CodeCop hands out what to check, records the answers and proof, and writes the pull request text. Install with
`pipx install codecop` (Python 3.11+) and run `codecop --help` in a Git checkout. Inside Codex or Claude Code, use
the [plugin](../plugins/codecop/README.md) or [register the server](../docs/mcp.md#set-up).

```sh
codecop context --goal "Include the last day of the selected range"
codecop review                                   # the procedure and folder for this round
codecop note --answers '{"Q1": "..."}'          # answers, findings and proof
codecop                                          # calls so far on this branch and the next step
codecop preview-pr --title "Include the final day in order exports" --base main
codecop publish-pr --preview-id ...
```

`codecop mcp` serves the same tools over stdio. `codecop skill install` writes the skill for Claude Code;
`--agents-md` also writes it into AGENTS.md. `codecop login` and `codecop sync` connect a team console
([sharing](../docs/sharing.md)). Records stay on your machine otherwise.

Run `codecop whoami` to verify the signed-in account and see which organizations it belongs to. In a Git checkout it also shows the project and sync settings.
