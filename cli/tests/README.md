# CodeCop CLI tests

```sh
cd cli && PYTHONPATH=src python -m pytest -q -p no:cacheprovider -m "not sandbox"    # no container runtime needed
cd cli && PYTHONPATH=src python -m pytest -q -p no:cacheprovider -m sandbox          # needs Docker or Podman
```

Some test fixtures are small shapes modelled on open-source projects (a table definition, a query, a handler's
outline), written in miniature for the test: airflow, atuin, dify, hatchet, helicone, lago, langflow, langfuse,
langgraph, lightdash, litellm, mattermost, miniflux, netbox, openpanel, openreplay, opik, posthog, sentry, signoz,
synapse, temporal, trigger.dev, umami and uptrace. The other fixtures use generic or invented names.
