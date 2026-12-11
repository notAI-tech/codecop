---
name: codecop
description: Use CodeCop's measured evidence before writing or changing a database query, ORM call, loop that queries per item, regex or outbound HTTP call; when asked why something is slow or what to fix first; and before merging such a change. Covers the CodeCop MCP tools (local priorities, statement, check_query, learnings; hosted console_*), how to read their verdicts, the shared learnings, tickets, and never spending without a budget.
---

# CodeCop

CodeCop measures a repository's database statements, loops, regexes and outbound calls in a sandbox and says which
change is proven better. Use its MCP tools (server `codecop`) instead of guessing about performance.

## When to call it

- Before you write or change a query, an ORM call, a loop that hits the database, a regex or an outbound call:
  `learnings {about: "file:<path>"}`, then `check_query` (or `plan_query` for a new one).
- When asked why something is slow or what to fix first: `priorities` locally, `console_overview` hosted.
- Before merging: `check_query` on each changed statement, `findings` for the files you touched.
- Before you edit files and again when you finish: `checks files=[...]` (local) or `console_checks` (hosted). They are
  what CodeCop could not settle. Answer what you can verify in the code with `check_answer` / `console_check_answer`.

## The core loop

1. **Overview.** `priorities` (local) or `console_overview` (hosted): what costs most and what is already proven.
2. **Finding.** `statement at=<file:line or id>` (local) or `console_finding id=<id>` (hosted): the measured candidates,
   the verdict and a hand-off text. Loops and batches: `call_patterns` / `console_patterns`. A table: `table` /
   `console_table`.
3. **Apply the verified fix.** Change the code to the candidate the verdict names, nothing broader.
4. **Check.** `check_query sql=... at=<file:line>` measures your new statement against today's on the warm sandbox.
   `wait_s: 0` returns an ask id at once; fetch it later with `result id=<id>`. Hosted (no local scan):
   `console_check_query finding=<id> sql=...` (or `repo=... at=...`) measures it on the last full scan's data; read it
   again with `console_check_query id=<ask id>`. Then mark it with `console_set_status finding=<id> status="patched"`.

## Reading verdicts

| Verdict | Meaning | What you do |
|---|---|---|
| Fixed (older: Verified better, Verified win) | Measured in the sandbox, same output, reads less. The only win. | Apply it. |
| Faster · <the cost>, e.g. "Faster · inserts 1.3× slower", "Faster · memory 2×", "Faster · CPU 1.6×" (generic: Faster here, slower elsewhere; older: Trade-off) | Reads less but costs inserts, memory or CPU over or near a limit. The answer's `cost` says what, the ratio against the limit, how the app writes that table. **Never a win.** | Do not call it an improvement; name the cost and ask the user. |
| Nothing to fix; by reason: Already fast, Rarely runs, Too small to matter (a too-small saving wins over any cost; the cost is still said), Covered by the same fix, Already has an index (older: Nothing to gain, Low value fix) | Today's form is already fine, or the saving is not worth a change. | Leave it. |
| Problem found, no fix yet (older: Needs another fix) | The problem is real but no measured candidate solved it. | Not fixed; try a different change and `check_query` it. |
| Couldn't test (older: Could not be judged, Not judged) | Not measured (unknown table, no sameness check, sandbox too unlike production). | No claim either way; say so. |

Tool answers may still print the older words; they mean the same. With the user, use the first words of each row.

- Each line has a basis: `[production]`, `[sandbox]` or `[claimed]`. A `[claimed]` rule or an instant answer is never
  proof. Repeat ratios as given; sandbox figures are not production milliseconds. Cost is always an estimate.
- Never tell the user something is faster unless CodeCop's verdict says Fixed / Verified better.

## Learnings: read first, write after

- Before working on a file or table: `learnings {about: "file:<path>"}` or `{about: "table:<name>"}` (local),
  `console_learnings` (hosted). They hold what earlier scans, people and agents found, each with its basis.
- After you learn something the code cannot tell the next person (a cause found, an approach ruled out, an expected row
  count): `learn kind=<where|caveat|decision|expect|gap|ruled_out> about=... title=... text=...` (local, writes
  `.codecop-learnings/`) or `console_learn` (hosted). Cite evidence: the finding id, ask id, commit or file:line.
  Your notes are stored as `[claimed]` until a person accepts them. Never put secrets, connection strings or rows in one.

## When CodeCop looks wrong

If a finding looks wrong, a scan failed, a table definition is missing or a library you use is not read, file a ticket:
`console_ticket_create kind="problem" title=... body=... finding_id=<id>` (or `run_id`). Read the answer later with
`console_ticket_get id=<id>`; `console_ticket_list` lists them; `console_ticket_reply` adds to one or closes it. From a
terminal: `codecop ticket new`. No secrets, connection strings or production rows in a ticket.

## Spending

Never start a paid scan without an explicit budget from the user. `console_scan` is free by default; `mode="agent"` needs
`budget_usd`, and only a figure the user gave you. Locally, `codecop scan --budget N` is the same rule; `not_asked` shows
what the last budget left out. `plan_query writer="codecop"` spends too; the default `caller` does not.

## Hosted vs local

| | Local: `codecop mcp` (stdio, in the repository) | Hosted: `https://<server>/api/v1/mcp` |
|---|---|---|
| Evidence | `priorities`, `statement`, `table`, `call_patterns`, `findings`, `not_asked`, `project` | `console_overview`, `console_findings`, `console_finding`, `console_queries`, `console_patterns`, `console_table`, `console_map`, `console_search`, `console_runs` |
| Measure a change | `check_query`, `plan_query`, `result`, `sandbox` | `console_check_query`, `console_plan_query` (`id` reads or cancels an ask), `console_sandbox`: on the last full scan's data, free |
| Learnings | `learnings`, `learn` | `console_learnings`, `console_learn`, `console_questions`, `console_answer` |
| Checks | `checks`, `check_answer` | `console_checks`, `console_check_answer` |
| Act | `project_update` | `console_set_status`, `console_scan`, `console_jobs`, `console_job_action` |
| Tickets | (through `console_*` when signed in) | `console_ticket_create`, `console_ticket_list`, `console_ticket_get`, `console_ticket_reply` |

Signed in (`codecop login`), the local server lists the `console_*` tools too. `console_whoami` says who you are and
what you may do. Without a scan (`codecop scan`) the local evidence tools have nothing to read.
