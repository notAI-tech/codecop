# CodeCop in GitHub Actions

`.github/actions/codecop-scan` is a composite action that runs `codecop scan` in CI. An example workflow is in
`examples/github-actions/codecop-scan.yml`; copy it into the repository you want scanned.

| Event | What the action does |
|---|---|
| `schedule`, `workflow_dispatch`, `push` | Scans the whole repository, reports live to the console and uploads the run. This is the base that pull requests are compared with. |
| `pull_request` | Scans what the pull request changes (`--changed-since origin/<base>`), compares with the base branch's latest run on the console, writes one comment on the pull request and updates that same comment on later pushes. Uploads nothing. |

## What it needs

### 1. A CodeCop organisation token (`codecop-token`)

The action reports to a CodeCop console (the hosted service at https://app.codecop.dev; the console is not part of this
repository). The CLI signs in non-interactively: it reads the token from `CODECOP_TOKEN`, no `codecop login`.

Create the token in the console: Settings -> Tokens -> New token.

- **Access**: "CI: upload runs, read results". The scheduled scan uploads runs; the pull-request job reads the base
  branch's latest run. For the pull-request job alone, "Read only" is enough and narrower: that job then holds a token
  that cannot write anything.
- **Projects**: the one project this repository uploads to (it exists after the first upload), or every project.
- **Expires in days**: as short as you can rotate.

A CI token can create runs and read runs with the bundles they uploaded (a bundle holds that run's findings and call
sites). It cannot change a finding, delete anything, see members or manage tokens. The token is shown once.

Store the token as the repository secret `CODECOP_TOKEN` and the console's URL (`https://app.codecop.dev`) as the
variable `CODECOP_SERVER`.

### 2. An API key for the ranking agent (`anthropic-api-key`)

The rank and data-profile stages run your coding agent headless. On a laptop that is your Claude plan login. A plan
login is interactive (a browser sign-in on a person's machine), so CI cannot use one: the action requires
`ANTHROPIC_API_KEY`, stored as a repository secret, and the agent runs on that key.

That changes what the cost figure is. With a plan login nothing is billed per token and CodeCop labels the figure
"est. cost (API rates)". With an API key the figure is what the agent CLI reports as charged to the key, and every
place that shows it says so: the CLI prints `cost $1.14 (billed to the API key)`, `rank.json` and `profile.json`
record `agent.billing: "api_key"`, the console's run page reads "Agent cost · Billed to API key", and the
pull-request comment ends with "Agent cost $1.14, billed to the API key". Set `max-budget-usd`.

#### Providers and models

The agent can run on three providers. Choose one with `--agent`, the variable `CODECOP_AGENT`, or `provider` in the
`[agent]` table of `codecop.toml` (in that order; the default is `claude`). `codecop doctor` shows the provider and model
a scan would use and whether its CLI and credentials are there.

| Provider | `--agent` | Runs | Credentials |
|---|---|---|---|
| Anthropic | `claude` (or `anthropic`) | Claude Code | `ANTHROPIC_API_KEY`, or the logged-in Claude plan |
| Amazon Bedrock | `bedrock` | Claude Code in its Bedrock mode | the AWS credentials and `AWS_REGION` of the environment |
| OpenAI | `codex` (or `openai`) | the Codex CLI (`codex exec`) | `OPENAI_API_KEY` (or `CODEX_API_KEY`), or the logged-in Codex CLI |

Choose the model with `--model`, `CODECOP_MODEL` or `model` in `[agent]`: a tier, or a model id of the provider. The
default is `best`. `opus`, `sonnet` and `haiku` mean the same three tiers on any provider.

| Tier | Anthropic | Amazon Bedrock (`us`; `eu` or `global` by region) | OpenAI |
|---|---|---|---|
| `best` | `claude-opus-5-5` | `us.anthropic.claude-opus-5-5` | `gpt-6.2-astra` |
| `balanced` | `claude-sonnet-5-5` | `us.anthropic.claude-sonnet-5-5` | `gpt-6.2-sol` |
| `fast` | `claude-haiku-5-5` | `us.anthropic.claude-haiku-5-5` | `gpt-6-luna` |

Every provider's agent is read-only: it can read, search and list files of the repository and nothing else. The Codex
CLI's shell is turned off; it gets three read-only file tools instead. The Codex CLI reports token counts and no
price, so with OpenAI every cost figure is an estimate from those counts at list prices, and a single call cannot be
stopped at a dollar amount: the run budget holds between calls. With a logged-in Codex account, a tier the account's
plan does not include falls to the next one down; the stage file names the model that answered.

### 3. Permissions and checkout

```yaml
permissions:
  contents: read
  pull-requests: write     # the comment
steps:
  - uses: actions/checkout@v4
    with:
      fetch-depth: 0       # the pull-request scan needs the merge base
```

The runner needs Docker (the sandbox database runs in a container; `ubuntu-latest` has it), Python for `codecop` and
Node for the agent CLI. With a shallow checkout the action fetches the base branch itself and, failing that, the
whole history; `fetch-depth: 0` avoids both.

## Pull requests: what is scanned

Discover still reads the whole repository: the inventory and the call graph are only right when they are whole.
Ranking is narrowed to the call sites the pull request can affect:

- call sites in files the pull request changes;
- call sites inside functions reached, through calls, from functions whose lines it changes (a handler that now
  calls a query in a loop changes the query's cost without touching the query's file);
- call sites that read a table whose `CREATE TABLE` statement in the repository it changes (a new sorting key
  changes the cost of every query on the table, with no query edited).

Not followed, and so not claimed: a changed constant or config value read in another file, a table changed by an
`ALTER` in a migration file, and calls the call graph cannot link. The comment states how many call sites were in
scope and that the rest were not ranked. The scheduled full scan is what covers everything.

A scan of a change is partial. The console takes a project's newest run for its latest, so uploading a partial
run would mark every finding outside the change "not in the latest run". The CLI therefore never uploads a
`--changed-since` scan, and `codecop push` refuses its out dir.

## The comparison

`codecop ci compare` matches findings by the call site's fingerprint (its SQL, file and function; it does not move when
lines above it do).

- **New finding**: reported by this scan, not by the base branch's latest completed run for the same engine.
- **Query that got worse**: reported by both, benchmarked by both, and now reading more than 115% of what it read
  on the base, in rows or in bytes. That is the benchmark's own limit for "worse". The two sandboxes may build a
  table at different sizes, so the comparison is of the share of the table read.
- A query edited in place has a new fingerprint. When exactly one base finding and one new finding sit in the
  same function, they are treated as the same query, changed: compared, not announced as new.
- With no completed run of the base branch on the console, the comment says so and nothing is called new. The
  first scheduled scan creates the base.
- **Worth a look** and **not reviewed**: a lead on the changed lines that the scan's read and one review call real and
  worth doing, while the sceptical review calls it real but not worth doing, is counted as "worth a look". A lead or a
  measured finding that no review read (the budget ran out) is counted as "not reviewed". Both are counted in the
  heading and in one line ("Leads, not findings: …"), so the comment never says "No new findings" over them. Neither
  is a finding or fails the job; both reviews' reasons are in the report and on the console.

These are sandbox measurements on generated data. They compare one run with another; they are not production numbers.

## Blocking or only commenting

`fail-on` decides when the job fails. The comment is posted either way, before the job fails.

| `fail-on` | The job fails when |
|---|---|
| `never` (default) | never: the action only comments |
| `new_code` | the New code gate: a problem this change adds was run against the original, returned the same results and has a fix |
| `new` | a finding this change adds is new |
| `worse` | a query this change touches got worse |
| `any` | either |
| `low`, `medium`, `high`, `critical` | a new or worse finding has that severity or above |

Every word counts only what the change introduced: a finding the base run already has, or one on lines the change did
not add or change, is counted in one line ("already in the code this change touches") and never fails the job. The base run decides first (a matching fingerprint: the statement, its file and its function), the changed lines second.

To block merges, make the job a required status check. Exit codes of `codecop ci compare`: 0 nothing over the threshold,
1 the command failed (no findings to read, console unreachable, token without `runs:read`), 2 wrong usage,
3 the threshold was crossed. `codecop scan` exits non-zero when a stage fails.

## Secrets and logs

- Secrets reach the scripts only as environment variables of the step that needs them. The scripts never echo
  the environment and never turn on shell tracing; the CLI never prints a token (it says only that
  `ANTHROPIC_API_KEY` is set).
- The pull-request comment and the job summary hold file paths, function names, finding titles and counts. No SQL
  text, no row data, no credentials.
- A pull request from a fork gets no secrets. The action notices, prints a notice and skips: it does not fail the job.
  Do not use `pull_request_target` to work around this; it would run a fork's code with your secrets.

## A cancelled or killed job

While it scans, the CLI sends a heartbeat to the console every 30 seconds. A job that is cancelled (a newer push
with `cancel-in-progress`) or whose runner dies stops sending it: the console shows the run as **Stalled** after a
couple of minutes and marks it **Abandoned** later, with the stage and time it was last heard from.

## Inputs and outputs

See `.github/actions/codecop-scan/action.yml`. The ones most often set: `engine`, `engine-version`, `fail-on`,
`max-budget-usd`, `base-branch`, `comment`, `upload`, `install-codecop` (the command that installs the CLI; the
default is `pipx install codecop`). Outputs: `mode` (`full`, `changed`, `skipped`), `out`, `new`, `worse`,
`threshold-crossed`.

## Without the action

The action is four small scripts around three commands, usable in any CI system:

```sh
export CODECOP_SERVER=https://app.codecop.dev CODECOP_TOKEN=… ANTHROPIC_API_KEY=…
codecop scan . --out "$OUT" --engine auto --yes --changed-since origin/main --no-upload
codecop ci questions . --out "$OUT" --changed-since origin/main      # optional: asks when a changed function gives a different result
codecop ci proofs . --out "$OUT" --base origin/main                  # optional: what the change must prove; runs the rows that have no proof (no agent)
codecop ci compare . --out "$OUT" --base-branch main --fail-on high --markdown "$OUT/comment.md" --json "$OUT/compare.json"   # --require-proof: fail while a row has none
GITHUB_TOKEN=… codecop ci comment --file "$OUT/comment.md" --repo owner/name --pr 123
```

## Local pull request evidence

When a coding agent opens or updates a GitHub pull request using the CodeCop skill, it includes the checkout's
local review results and recordings in the CodeCop comment. The normal `codecop ci comment --file` path includes
them automatically when it can read the local proof records. A fresh CI checkout cannot see files on a laptop.
A manual Git push alone does not run CodeCop.

Record a screenshot or clip with `prove` against the relevant state. Use test data and remove sensitive content
before attaching it. On a connected project, the console stores the proof and the PR links there instead.

The comment distinguishes CodeCop checks from agent-reported problems and fixes. Expand the state table for
locations, results and who checked each item. The logic section includes generated changes with checked
source citations for the same merge base and head. Without a matching analysis, CodeCop traces touched entry
points without starting a model. It respects `[logic] enabled = false`. GIF, PNG, JPEG and WebP images display inline. MP4, MOV and
WebM recordings have links. An agent's recording remains a claim. Logs stay local unless explicitly included with
`--include-logs` after review. Eligible logs are attached UTF-8 text, log, JSON or XML files. HTML is excluded.
Limits are 20 attachments, 25 MB per file and 50 MB in total.

CodeCop checks the clean checkout against the open GitHub.com pull request's origin, head and merge base.
Forks are unsupported. It uses `GITHUB_TOKEN` or the local GitHub CLI login. Grant pull request write access,
plus contents write for attachments. No CodeCop token is needed. To refresh the evidence without a scan file,
the agent runs `codecop ci comment --evidence --pr 123 --base origin/main` with the PR number and base.

GitHub stores attachments on `codecop-evidence/pr-123` for PR 123. The branch starts with its own history,
leaving the source and target branches unchanged. The comment links to an immutable commit. Anyone who can
read the repository can access these files, including the public for public repositories. Replacing a comment
does not erase previous files from Git history. Repository workflows that watch branch creation or pushes
may run on this branch.
