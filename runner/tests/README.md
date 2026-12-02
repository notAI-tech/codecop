# CodeCop runner tests

Almost all of these guard isolation, so almost all are kept: the Docker API filter (images, host paths, routes,
labels, IO caps), the gateway routes, redaction of secrets and database environment, per-console keys and state
volumes that never meet, admission under the default budget, the job and prove documents against their contracts,
and saved test data (copy, seal, replace, sweep, never changed by a pull request).
`e2e/` needs a Linux host with Docker and the runner images: the trap repository never runs, no egress, no secret
anywhere, cleanup leaves nothing.
Do not add: one test per fixed defect, pins of log lines or wording, tests that only assert on mocks.

```sh
cd runner && PYTHONPATH=src:../cli/src ../backend/.venv/bin/python -m pytest -q -p no:cacheprovider
```
