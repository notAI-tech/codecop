# CodeCop

Finds every database call in a repository, ranks the ones worth optimizing, and tests fixes on a sandbox database
(PostgreSQL, ClickHouse, SQLite). Nothing is reported as faster unless it was measured in the sandbox.
Formerly qopt: a repository's `qopt.toml` and the old `QOPT_*` variables are still read.

```sh
pipx install codecop              # the command is `codecop`
codecop scan .                    # discover, rank, benchmark, report
codecop coverage <out-dir>        # how many reads and writes were judged, and why the rest were not
```

`pip install 'codecop[postgres]'` adds the driver for reading statistics from a real PostgreSQL. Sandboxes need Docker.

Home: https://codecop.dev · Console: https://app.codecop.dev
