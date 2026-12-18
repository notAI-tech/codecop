# CodeCop

Review changes as you build them. Show your reviewer exactly what ran on the committed revision.
Start in a Git checkout. Local review works without setup, an account or a repository scan.

```sh
codecop context orders/export.py --goal "Include the last day of the selected range"
codecop review                    # run eligible local checks
codecop                           # read the latest result, or see that it is stale
codecop pr                        # privately preview the committed change
```

Use `codecop review --base release` to choose a target for this branch. CodeCop uses the locally
available origin branch when present. Fetch it to see upstream changes. With no clear target,
review covers local edits only. Use `codecop review --watch` for ongoing inspection, or ask your
[coding agent](../docs/mcp.md) to review after a working change and again after fixes.

Inspection covers the current contents of changed files, including staged, unstaged and new files.
Ignored untracked files stay out. Review uses the existing PR checks for database queries, loops,
model calls and screens across supported languages. It distinguishes code inspection from runtime evidence.
Review runs eligible checks automatically under your execution policy. CodeCop locates the owning
Python package and can install declared development dependencies and pytest as wheels in an isolated
installer. Tests run offline. When installation is disabled, only available dependencies can be used.
Unavailable images, missing system tools, test collection failures and skipped tests remain explicit gaps.

In a plugin session the active coding agent handles outstanding verification tasks. Standalone review
can use an authorized subscription runner to suggest scenarios and select existing Python tests.
Proposals require independent source verification. Only actual execution counts as a test result.
Private PR preparation runs missing checks on a clean commit. Publication only replays the preview.

Query sizing runs by default for up to three eligible queries per review (`[prove] ci_sizes_max`).
For example, CodeCop can measure SQL found in TypeScript on generated data. Query checks support
PostgreSQL, ClickHouse and SQLite, with different checks available per engine. Screen checks require
a render profile and cached dependencies. For
eligible Python functions CodeCop compares the old and new outputs on generated inputs. A difference
is a question about intent. A matching sample covers those inputs only. The review identifies
unavailable checks. Use `--json` for the full list.

After committing, run review again to collect evidence for the exact commit. Check the title,
summary, testing gaps and excluded edits with `codecop pr`. For a connected repository, also check
the team destination and listed attachments. Publishing syncs evidence to CodeCop and links the
team review in the PR description. Previewing uploads nothing. Push your branch separately, then use
`codecop pr create` to preview and confirm publication. For an existing PR, check out its current
head and use `codecop review --pr 42`, `codecop pr --number 42` and `codecop pr update 42`.
GitHub handles approvals and merge.

`codecop more` lists specialist commands. Search with `codecop more database`. Run any command
directly, including `codecop scan` or `codecop scan-review` for the agent review of a finished scan.

## Optional project setup

```sh
codecop setup                       # optional guided setup
codecop setup --local --yes         # offline discovery and a static map, no questions
codecop setup --sibling ../worker   # include a related checkout
```

Each checkout starts with its own local project. CodeCop asks before adding a repository it discovers.
To link another checkout later, run `codecop project add-repo ../api` or ask your coding agent to add it.
If it already belongs to another project, CodeCop asks before combining the two. Run `codecop status`
from either checkout to see the members. Use `codecop project remove-repo ../api` to separate it again.

For Teams, run `codecop login` and then `codecop sync` in the project. Pick what to share and confirm
each checkout. New members and past activity stay local until you choose to share them.

Setup asks about missing definitions, the product, table sizes and tenant ownership when relevant.
Type `?` to defer a question. Rerun setup to pick up unanswered questions. Use `--no-map` to skip the architecture
map or `--rebuild` to refresh it. The optional model pass shows estimated time and cost.
Confirm once to use the suggested limit. Large projects can start with an overview grouped by purpose.

Setup also indexes package manifests, test helpers and fixtures without running them. During verification,
CodeCop prepares dependencies on demand and runs focused scenarios in an offline container. Later local
scans can reuse a successful setup and rerun saved scenarios when the code and contract still match.

Run `codecop view` from a checkout to open a private, offline snapshot in your browser. Browse the saved
architecture map and scan report, search active knowledge, review setup questions, and inspect the last ten
local tasks and recorded evidence. Run it again to refresh. Use `codecop view --no-open` to print the path.
The viewer reads the local diff without starting a server or calling a model. Keep the generated files private.

### Learn architecture from a change

The PR logic pass reads the change at the merge base and head. It builds caller graphs from selected
source blobs, including cited dependencies when available, instead of archiving both trees. It reuses
graphs for identical groups of files. Small edits can show a cited operator, SQL aggregate or limit
change below the normal threshold for an agent analysis. The list of affected callers is partial.

UI analysis reuses results for a clean, identical change. On later commits it can update Git search
candidates from changed paths, including additions, renames and deletions. A cold search may still look
across the repository, and a dirty checkout can require fresh analysis. Full discovery for an explicitly
configured performance scan remains separate. These caches do not cache test results as current proof.

The extended MCP architecture search can reuse cited paths from clean PR revisions. A coding agent can add
a source-cited behavior note when analysis leaves a gap. See [the MCP workflow](../docs/mcp.md#pr-architecture-without-a-prior-scan).

### Investigate an unresolved UI calculation

The following investigation applies to the advanced evidence upload commands and extended MCP server.
During managed PR creation and updates, the coding agent reports the behavior it changed using
[cited behavior notes](../docs/mcp.md#pr-architecture-without-a-prior-scan). It can submit a batch
with the MCP PR call. CodeCop checks the sources against the PR merge base and head. For remaining
UI gaps CodeCop automatically reuses cached results or runs a local agent on an available subscription
plan. There is no automatic per-token billing. If no eligible agent is available, the PR can proceed
with partial coverage. Set `CODECOP_LOGIC=off` to prevent new model calls. Previews and CI comments
never launch this investigation.

For separate diagnostics, run `codecop arch investigate --base origin/main` for cached results. To authorize new work with your
local agent, add `--agent`. Per-token billing also requires `--allow-api`. Use `--budget 0` to force
cache-only operation. Add `--source src/filters.ts` for a missing dependency and repeat this option as
needed. Use the same options when replaying in the CLI. Add `--json` for structured results.

The agent sees a temporary copy of the unresolved widgets, cited files, supported direct imports and
any extra source files you selected for manual investigation. Sensitive lines can
be masked, but the source still goes to the selected provider. A current behavior note citing the
widget line without remaining questions skips that widget. One batch proposes a path per element with
up to 12 references. A separate call checks each proposed connection. A missing file, a rejected
claim or an interrupted check leaves a gap. Both phases cache separately. Changing a selected input
invalidates the batch. A clean repeat of proof discovery can also reuse its private local inventory.
Proof verdicts are evaluated again.

Run `codecop view --base origin/main` to see the checked explanations beside the elements. The viewer
reads current coding-agent notes and matching cached interpretations. Managed local PRs show these
reports with citations. Connected PRs show counts and send details to the console. Neither counts as
runtime proof. Only submit information suitable for repository readers.

The allowance scales with source, prompt size and pending elements. One ledger covers discovery,
verification and bounded retries of interrupted calls. It reserves room for verification. Explicit
`--budget`, `[agent] budget_usd` and `[logic] max_usd` limits constrain the allowance. PRs also respect an explicit `[agent] pr_budget_usd`. Costs are estimates
at API rates. Codex enforces the allowance between calls and can overshoot during a call. This local
command runs one batch with no queue, hosted execution or scan bump.

### Inspect UI changes

Run `codecop view --base origin/main` with your target branch to inspect changed React metrics, charts and tables.
The viewer saves the latest matching snapshot in ui.html and ui.json next to the local index. It compares
named widgets in changed TSX and JSX files, including uncommitted edits. A renamed label may appear as
a removal and an addition. Select a label for fields, calculation steps, possible API paths and source lines.
The static trace handles common inline widgets, local variables, query wrappers and generated URL helpers.
For literal Rust endpoints, CodeCop checks its caller graph, follows supported imports and re-exports,
and matches response fields to calculations and SQL files referenced by Rust constants. For supported
per-person daily counts it can also identify a contributing input to a Rust aggregation. The inspector
labels a partial branch when other sources, filters or response choices may affect the value.

For React Query hooks, a literal argument can select a conditional GET path. A supported Next.js
route can lead through a returned JSON binding to an imported query function. The inspector lists
each SQL alternative separately, including the source line of its SELECT. A configured API prefix,
runtime driver, array handling or dynamic filters can change which query runs. The PR counts each
element once even when several queries could supply it. Expand a route to inspect each source location. Linked steps have a direct code reference. Inferred field and table
matches require review. This is static analysis and does not execute queries or validate live values.

When a Rust, SQL or supported Next.js TypeScript change touches a cited line, the inspector can also list unchanged widgets as affected.
This reverse lookup is partial. Dynamic routes, deleted lines, generated SQL fragments, custom wrappers,
changes confined to imported frontend files and other backend languages can leave gaps.

On macOS with Swift and Vision available, the viewer and proof push can locate text in current PNG and JPEG
screen recordings locally. Repeated labels are paired in reading order only for distinct widget kinds in one component when counts agree. A match only
locates text. It never upgrades a proof verdict. Other environments still have the list of elements.
Advanced local uploads include a folded preview. Connected PRs show aggregate counts and link to the console, where the change page uses the
same trace metadata and any matching recordings already held for the change. Trace metadata includes
labels, identifiers, paths, query options, image coordinates and short arithmetic or aggregate expressions.
It excludes full statements, predicate values and OCR transcripts.

Install the CodeCop plugin for Codex from your terminal on macOS or Linux.

```sh
codex plugin marketplace add notAI-tech/codecop && codex plugin add codecop@codecop
```

Start a new Codex session in your repository and ask “What does CodeCop know about this project?”
You can use the plugin without installing the CLI. If the server needs setup, ask your agent to
“Set up the CodeCop plugin runtime”. Approve the private uv download and restart the agent.
The first download needs network access. Both clients use an existing CLI first, then uvx, then pipx.
No console login or AGENTS.md edit is required. Use either the plugin or a manually registered server.

Without the Codex plugin, register the local MCP server once with `codex mcp add codecop -- codecop mcp`.
Run `codecop skill install --agents-md` in the project to add the workflow to `AGENTS.md` and install the Claude
skill. Restart Codex. The workflow asks the agent to review changes while editing and describe what ran.

In Claude Code, install the plugin with `/plugin marketplace add notAI-tech/codecop` followed by
`/plugin install codecop@codecop`. Ask your agent to check the current change or preview the pull request.
See [MCP setup](../docs/mcp.md) for other clients and team connections.

Run a full scan separately when you want benchmarks and a report.

```sh
codecop scan .
codecop coverage <out-dir>
```

The PostgreSQL driver (pg8000, pure Python) is installed with CodeCop: the transaction and connection sandboxes and
`codecop db` use it. Sandboxes need Docker or Podman.

Home: https://codecop.dev · Console: https://app.codecop.dev
