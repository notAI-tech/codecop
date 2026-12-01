# Self-hosted runner

`codecop-runner` runs scan jobs on your own machine for a CodeCop console: full scans of a connected repository,
pull-request scans, and `prove` jobs that run `codecop bench` in a sandbox for a CLI. It pulls work over outbound HTTPS
only; nothing has to reach it.

A runner needs a CodeCop console to take jobs from. The console is a hosted service at https://app.codecop.dev and is
not part of this repository. Without a console, `codecop-runner local` runs one job by hand (below), and the
`codecop` CLI runs on its own anywhere.

The runner is a thin wrapper. What a job does is the existing CodeCop CLI, unchanged:

| Job | Commands run in the scan container |
|---|---|
| full scan | `codecop scan /src/<repo> --out /out --engine <e> --yes --budget <b> --upload [--no-agent]` |
| pull request | `codecop scan … --changed-since origin/<base> --no-upload`, then `codecop ci compare`, `codecop apply` per engine, `codecop ci suggest` |

Results reach the console the way a laptop scan's do: `--upload` creates the run, streams its events and uploads the
bundle. The runner adds only the queue protocol, container isolation, the gateway and cleanup.

## How a job runs

```
worker (trusted: Docker socket, the job's secrets in memory only)
  prepare   networks qj-<id>-ctl, qj-<id>-sbx [, qj-<id>-db], all --internal; qj-<id>-egr (the gateway's way out)
            volumes src, out (or the repository's state volume qr-<runner key>-<repo>-state); the gateway
  fetch     job image, user 10002: git clone through the gateway (hooks off, no submodules, no LFS, no symlinks), chmod a-x
  pull      the repository's stored database connections, read-only, when it has any
  scan      job image, user 10001: /src read-only, /out, tmpfs /tmp $HOME /work; the CLI commands above
  publish   artifacts read from the out volume through the archive API (nothing runs), the job summary
  cleanup   every container, network and volume labelled codecop.job=<id>; the state volume stays
```

Every job container: non-root, read-only root filesystem, all capabilities dropped, `no-new-privileges`, default
seccomp, pids, CPU and memory limits, no Docker socket, internal networks only. The working directory is `/work`
(never the repository), Python runs with `PYTHONSAFEPATH=1`, git with `GIT_CONFIG_NOSYSTEM=1` and
`core.hooksPath=/dev/null`.

### The gateway

One container per job (the runner image, `codecop-runner gateway`), the only one with a route out. Its configuration,
which holds the job's secrets, arrives on stdin: it is in no environment variable and in no `docker inspect`. Its
listeners are bound on its address in the job's control network only.

| Route | Open during | Forwards to | Adds |
|---|---|---|---|
| `:8080/git/` | fetch | the clone URL: `info/refs?service=git-upload-pack` and `git-upload-pack` only | the clone credential header (none for a public repository) |
| `:8080/anthropic/` | scan (agent mode) | `/v1/messages`, `/v1/messages/count_tokens` | the real key in place of the placeholder `job` |
| `:8080/codecop/` | scan (with a console) | `/api/v1/me`, `/api/v1/runs…`, `GET /api/v1/orgs/{org}/runs…` | the job token in place of the placeholder |
| `:2375` | scan | the Docker API filter | |
| TCP forwards | pull | a stored database's pinned address | |

Anything else is refused (403) and recorded as a job event `security.gateway_denied`.

### The Docker API filter

The CLI starts its sandbox database as a sibling container on the host's daemon, through the filter
(`DOCKER_HOST=tcp://gateway:2375`). Default deny:

- `/_ping`, `/version`, `/info`, image inspect; container and volume lists narrowed to the job's sandboxes;
- image pulls only of `clickhouse/clickhouse-server` and `postgres` (the job document's `images.sandbox_allow`);
- container create with the body rewritten: labels forced, network = the job's sandbox network, no ports, not
  privileged, no added capabilities, `no-new-privileges`, no host paths (named volumes of this job only), no pid/ipc/
  user namespace sharing, no devices, the job's sandbox CPU, memory and pids limits, the runner's sandbox runtime;
- start, stop, kill, wait, exec, delete only of the job's own sandboxes (never its gateway or phase containers);
- everything else: 403, job event `security.docker_denied`. Another job's object answers 404, as if it did not exist.

The sandbox network holds only the scan container and the sandbox database: SQL in the sandbox (ClickHouse `url()`,
PostgreSQL `COPY … FROM PROGRAM`) has no route to the gateway or anywhere else.

A public repository has no clone credential anywhere: the gateway adds no header, and the clone is the same
upload-pack-only fetch as any other.

### Secrets

The job document's `secrets` (clone credential, Anthropic key, job token, stored database connection) live in the
worker's memory and the gateway's memory. Job containers see placeholders (`ANTHROPIC_API_KEY=job`, `CODECOP_TOKEN=job`).
Every log line and job event is redacted (every secret of the job document in all the forms it travels in, plus
patterns for `sk-ant-`, `ghs_`/`ghp_`/`github_pat_`, `codecop_…`, URL user info) before it leaves the runner; the
worker's own log has the same filter.

The job document's shape is `schemas/runner_job.schema.json`.

## Install a runner

You need Linux with Docker (or Podman), and an organisation on a CodeCop console.

Build the two images from the repository root:

```sh
docker build -f runner/Dockerfile     -t codecop-runner:local .
docker build -f runner/Dockerfile.job -t codecop-job:local .
```

Check the host:

```sh
pip install ./runner
codecop-runner doctor
```

`doctor` checks Docker, the images, that an `--internal` network really has no way out (a probe container from the job
image tries a public address, the cloud metadata address and DNS), disk, memory and CPU against the budgets, and the
console (reachable, clock skew).

Get a registration token in the console: Settings -> Runners -> Add a runner. It is shown once. Then register and run:

```sh
codecop-runner register --server https://app.codecop.dev --token codecop_rr_…     # writes runner.toml, mode 0600
codecop-runner run
```

The runner appears under Settings -> Runners, and the organisation's jobs go to it.

### Settings

`runner.toml` (default `~/.config/codecop-runner/runner.toml`, or `CODECOP_RUNNER_CONFIG`); every key can also be set as
`CODECOP_RUNNER_<KEY>`.

| Key | Default | What |
|---|---|---|
| `server`, `credential`, `runner_id`, `name` | | written by `register` |
| `max_jobs` | 2 | jobs at once |
| `cpu_budget` | 12 | cores all running jobs may use (job + sandbox limits) |
| `memory_budget_gb` | 36 | memory all running jobs may use |
| `disk_budget_gb` | 200 | checked by `doctor` |
| `cap_to_share` | true | cap each job's limits to budget / max_jobs, so `max_jobs` jobs always fit; false: take the job's limits and admit only when they fit |
| `job_image`, `runner_image` | `codecop-job:local`, `codecop-runner:local` | the job document's pinned image wins |
| `sandbox_runtime` | `runc` | `runsc` when gVisor is installed |
| `sandbox_allow` | clickhouse/clickhouse-server, postgres | images the filter lets a job pull and start |
| `sandbox_max_containers` | 2 | sandbox containers one job may have at once |
| `agent_key_env` | | the name of a variable holding the runner's own Anthropic key (`billing_source = runner_key`) |
| `docker_bin` | `docker` | or `podman` |
| `docker_socket` | `/var/run/docker.sock` | the host path the gateway's filter forwards to |
| `gateway_console_url` | | overrides the console URL the gateway forwards to (a console on the same host) |
| `gateway_networks` | | extra networks the gateway (never a job container) joins, e.g. where a same-host console container is |
| `io_weight` | 100 | blkio weight of every job container and sandbox (a share of the disk, never a stall); dropped where the kernel's scheduler does not support it |
| `max_sandbox_loads` | 1 | jobs whose scan (the phase that loads sandbox databases) may run at once; the others wait after fetch |
| `io_write_mbps`, `io_read_mbps`, `io_device` | 0, 0, auto | hard byte-rate caps per container. **Off by default; leave them off** (below) |
| `heartbeat_seconds`, `claim_wait_seconds`, `stop_grace_seconds`, `timeout_seconds`, `pids_limit` | 20, 25, 30, 14400, 4096 | |

Every container a job starts has CPU, memory and pids caps: the phase containers from the job's limits, the sandbox
databases from the job's sandbox limits (forced by the Docker filter, whatever the CLI asked), the gateway 1 CPU /
512 MB, the events sidecar 0.25 CPU / 64 MB.

**Why there are no byte-rate I/O caps by default.** On some block devices a write throttle such as
`--device-write-bps` can stall writeback for the whole disk and with it the Docker daemon. The runner therefore
limits disk contention by *admission* (`max_sandbox_loads`: one sandbox load at a time) and a blkio *weight*, never a
hard rate. Every docker call the worker makes has a timeout, so a daemon that stops answering fails
one job (and its cleanup is retried on the next worker start) instead of hanging the worker.

**One worker per runner.** A second worker with the same runner id would take the first one's containers for
leftovers of a crash and remove them; `run` takes a lock in `work_dir` and refuses to start twice.

The defaults (12 cores, 36 GB, 2 jobs) are a starting point: set the budgets to the share of your host the runner may
use. A job asks for job 4 CPU / 8 GB + sandbox 6 CPU / 16 GB by default; with `cap_to_share` two such jobs are each scaled to 6 CPU / 18 GB in total, and a
third waits.

### Recovery, cancel, timeout

- On start the worker removes every container, network and volume labelled `codecop.runner=<runner key>` (never a state volume)
  and releases each job it finds there to the queue. No work survives a worker restart; there is one recovery path.
- Cancel arrives on the next job heartbeat: the scan container gets SIGTERM, then a kill after `stop_grace_seconds`;
  cleanup runs and the job completes as `cancelled` (or `superseded`).
- `job.limits.timeout_seconds` ends a job as `failed / timeout`.
- A clone that failed for network or server reasons completes with `retry: true` (the console retries it).
- `codecop-runner gc` lists (and with `--yes` removes) what this runner left behind, and lists state volumes.

Only objects labelled `codecop=1` and this runner's key are ever removed: the host may run other services and other
runners. The runner key is `<runner id>.<digest of install id and console URL>`; the install id is random, made once
and kept in `runner.toml`. A bare database id is never used: two consoles both hand out runner id 1, and a runner
that selected by it would take another runner's containers for its own. `doctor` lists other runner identities it sees on the
host and warns about ones that still use a bare id.

## Without a console: `codecop-runner local`

```sh
codecop-runner local --repo https://github.com/OWNER/REPO [--pr N] [--free] [--budget 5] [--out DIR]
codecop-runner local --repo ./a/local/checkout --free --audit-exec
```

The same phases, containers and gateway; events, the job log, `summary.json` and a copy of the out dir go to `--out`.
A private repository's token is read from stdin with `--git-credential-stdin` (held in memory, given only to the
gateway). The Anthropic key comes from `ANTHROPIC_API_KEY` (or `agent_key_env`); without one the job runs free.
`--audit-exec` traces every `execve` of the scan containers and writes `exec_audit.json`: the trap-repository check.

A `prove` job (a sandbox for a CLI that has no container runtime of its own) runs the same way without a repository:

```sh
codecop-runner local --prove input.tar.gz [--command "codecop bench /work --out /out --max-rows 200000"] --engine postgres
```

The bundle (stage files only) is unpacked into the job's out volume, the existing `codecop bench` runs in the scan
container shape with the sibling sandbox (the gateway opens only the Docker filter: no agent key, no git credential,
no console route), and the out dir comes back as `output.tar.gz`. With a console the worker downloads
`input.tar.gz` and uploads `output.tar.gz` through the runner protocol.

## Tests

```sh
cd runner && PYTHONPATH=src pytest tests --ignore tests/e2e                    # no Docker
cd runner && PYTHONPATH=src pytest tests/e2e/test_isolation.py tests/e2e/test_trap.py   # Docker + both images
```

`tests/e2e/test_isolation.py` prepares two jobs with the real job machinery and, from one job's scan container, tries
every escape: public addresses, the metadata address, DNS, the Docker socket, the other job's gateway and sandbox, the
filter (privileged, bind `/`, a host-path volume, another image, another job's container, the job's own gateway),
and from the sandbox databases the gateway and the internet. Then it searches every `docker inspect`, every
`/proc/*/environ` the scan user can read, and the stored log and events for the fixture secrets.

`tests/e2e/test_trap.py` scans the trap repository (a canary in every place a tool runs something on its own) under
`--audit-exec`. The fixture is stored with inert names (`runner/tests/fixtures/trap_repo/dot-claude`, `dot-mcp.json`,
`dot-envrc`, `inert-conftest.py`, ...) so that opening this repository applies none of it; the test makes a live copy
in a temporary directory (`runner/tests/trap_fixture.py`). End-to-end tests that clone real repositories take their
targets from `CODECOP_E2E_REPOS` and accept only repositories of `CODECOP_E2E_OWNER`; neither has a default.
