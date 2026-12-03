# CodeCop plugin for Claude Code

One install gives Claude Code two things:

- the hosted CodeCop MCP server (`https://app.codecop.dev/api/v1/mcp`); the first call opens the browser to sign in
  (OAuth, no token to copy);
- the `codecop` skill: when to ask CodeCop (before changing a query, ORM call, database loop, regex or outbound call;
  when something is slow; before merging), the overview → finding → fix → check loop, how to read verdicts (only
  "Fixed" is a win; a trade-off never is), the shared learnings, tickets, and never spending without a budget.

```
/plugin marketplace add notAI-tech/codecop
/plugin install codecop@codecop
```

For the local server (`codecop mcp`, measured on a sandbox on your laptop) use the CLI instead:
`claude mcp add codecop -- codecop mcp` and `codecop skill install`. See `docs/mcp.md`.

Privacy: https://app.codecop.dev/privacy
