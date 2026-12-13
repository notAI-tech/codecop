# CodeCop

Finds every database call in a repository, ranks the ones worth optimizing, and tests fixes on a sandbox database
(PostgreSQL, ClickHouse, SQLite). Nothing is reported as faster unless it was measured in the sandbox.
Formerly qopt: a repository's `qopt.toml` and the old `QOPT_*` variables are still read.

```sh
pipx install codecop              # the command is `codecop`
codecop scan .                    # discover, rank, benchmark, report
codecop coverage <out-dir>        # how many reads and writes were judged, and why the rest were not
```

While a coding agent builds, in Claude Code: install the CLI as above, then the plugin (`/plugin marketplace add
notAI-tech/codecop`, `/plugin install codecop@codecop`), or `claude mcp add codecop -- codecop mcp`. Build as usual;
optionally `codecop login` for the console. See docs/mcp.md.

The PostgreSQL driver (pg8000, pure Python) is installed with CodeCop: the transaction and connection sandboxes and
`codecop db` use it. `codecop[postgres]` still works and adds nothing more. Sandboxes need Docker or Podman.

Home: https://codecop.dev · Console: https://app.codecop.dev
