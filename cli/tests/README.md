# CodeCop CLI tests

Kept: what a real run would not show until it hurts. Secrets, env files and statement text never leave (bundle and
upload contents, the harness environment allowlist, read-only database access); the run budget and its ledger; saved
test data and learnings sync; the verdict rules (same output, insert cost, proof states), one compact set per rule;
contracts other parts read (bundle shape, schema fixtures, MCP); one table-driven file per language or ORM for
discovery; one end-to-end scan per kind of finding. Sandbox tests (`-m sandbox`): one end to end per engine
(PostgreSQL, ClickHouse) plus the read-only and grant-script account checks; SQLite runs in-process.
Do not add: one test per fixed defect (add a row to the table that covers the shape), pins of wording, labels, help
text or report HTML, tests of private helpers, timing thresholds. Bugs are found by running real repositories.

```sh
cd cli && PYTHONPATH=src python -m pytest -q -p no:cacheprovider -m "not sandbox"    # no container runtime needed
cd cli && PYTHONPATH=src python -m pytest -q -p no:cacheprovider -m sandbox          # needs Docker or Podman
```

Some test fixtures are small shapes modelled on open-source projects (a table definition, a query, a handler's
outline), written in miniature for the test: airflow, atuin, dify, hatchet, helicone, lago, langflow, langfuse,
langgraph, lightdash, litellm, mattermost, miniflux, netbox, openpanel, openreplay, opik, posthog, sentry, signoz,
synapse, temporal, trigger.dev, umami and uptrace. The other fixtures use generic or invented names.
