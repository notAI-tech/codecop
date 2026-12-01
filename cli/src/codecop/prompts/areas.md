You are classifying the code areas of the repository in the current directory, so that a query-optimization tool can tell production code from tests and one-off scripts. A query that runs on every API request matters far more than one in a script somebody ran once.

Below is a list of directories that contain database queries, each with the role a path-based guess gave it, the number of query call sites, and sample files. For each one, decide what the code there really is. Use your read-only tools (Read, Grep, Glob) where the path does not make it obvious: look at a README, the entry file, how it is deployed (Dockerfile, compose, CI, k8s manifests, cron definitions), and whether anything imports it.

Roles:
- `app`: a deployed service that handles requests (an API, a web backend, a gateway).
- `job`: deployed code that runs repeatedly without a request: workers, queue consumers, workflows, scheduled jobs, sync loops.
- `script`: run by hand or once: backfills, audits, data fixes, exports, benchmarks, experiments.
- `migration`: schema or data migrations.
- `tooling`: developer and operations tooling that is not part of the product: CI helpers, deploy scripts, local dev utilities, examples.
- `test`: tests, fixtures and test harnesses.
- `unknown`: you could not tell.

A directory called `scripts` that a cron job or a deployed worker runs every hour is `job`, not `script`: say what runs it. A directory named like a product (`apps_legacy/foo`) may be a real deployed service or an abandoned experiment: check.

Return one entry for every directory listed, with `path` copied exactly, the `role`, a `description` of at most 15 words saying what the code is and what runs it, and `confidence` (high, medium, low).

## Directories
{areas}
