---
name: codecop
description: Review changes with CodeCop and publish reviewed pull requests when requested.
---

Pass the absolute Git root as `checkout`. Call `context` before work for team lessons and facts.
Its `goal` also takes a lookup: `table:NAME` (or `queue:`, `route:`, `setting:`, `function:`) lists other readers
and writers of that name; `regex:PATTERN` gives hostile inputs to time it with.
Pass `refresh_pr` (a pull request number) to `context` only when the developer requests a comment refresh.
When the developer says a lesson or fact is wrong, send its id alone as `withdraw` in a `note`; it stays in the record and is no longer asked about. When connected, CodeCop says to withdraw it on the console instead.
Call `search` to find code in the checkout as it is: `query` (names or plain words) and optional `kind`: `code` (the default: the source of the best matches), `lines` (matching lines), `outline` (a file's functions and classes), `callers` or `impact` (by name). Treat a block marked whole as read.

Call `review` after a working change and again after fixes. Follow the hand-out. For read-only questions, leave unrelated work alone. Start a full review only if requested or you changed the code.
To check one thing on request (a query, a regex, any lines) with or without a change, pass `check` to `review`: a path with lines (`src/db.py:10-40`) or pasted text. It keeps no record; show the developer what you measured.
Unless switched off, start a fresh second reviewer with brief.md once the draft and proof are ready, including after fixes.
Never fork your context. Start relevant specialists with their briefs alone. Only optional specialists may go in `skipped`.
Record before/after rules in `changes` ([] for unchanged behaviour). When movement helps explain a PR, optionally record the main flow during the same check with the supplied Node Playwright 1.59+ GIF helper (synthetic data only, no FFmpeg required). Inspect it before sending `demo` as directed in the hand-out. Never rerun just to record. Use the supplied `screenshot` helper for automatic Playwright boxes or mark visible rules manually with `marks[].change` and have a fresh agent inspect the screenshots. If a second reviewer cannot run, give `second_look_unavailable` as {attempt, error}. Report incomplete checks to the developer. Never disable checks yourself.
In PR review, even “fix everything” covers regressions and unmet task requirements. Record unrelated base bugs as `pre_existing` unless explicitly requested or required for the task. After fixes, focus on affected behaviour. Unless asked for review only, fix safe in-scope blockers without asking, retest, save proof, note and review again. For `| Verify:` run the check and link a finding by `from` with observed `detail` and fresh `proof`, even if disproved (`mistake`). When dismissing a point marked `| UI:`, attach the handout’s `verifyUI` JSON for its named controls. Suggested fixes are optional. Keep unverified concerns open. Give `blocker` and a specific `reason` for open findings and explain every skip and dismissal.
Call `note` once per round, and again after fixes before any new review. The reports are read from the review folder.
A `note` error that names entries kept everything else: send just those, in the JSON it gives, before going on.
When CodeCop's list missed a place of a kind it asks about, or a check is worth asking again on later changes, send a lesson in `learnings` (`aspect` and `regex` for the place, `ask` for the check): later reviews ask it.
```json
{"checkout":"/project","answers":{"D1":{"answer":"not checked no_database: plan unavailable offline","part":"order history","name":"orders"}},"not_checked":[{"what":"Query plan","why":"no_database","detail":"Database offline"}]}
```

Open an early tracking draft only when authorized. Complete review before marking it ready. Use `preview_pr` for the exact PR text (number and draft=true for that same draft). Preview again after edits.
When asked to open or update a PR, call `publish_pr` with the preview ID after review without asking again. If asked to show it first, wait. Commit, push, review or save alone never authorizes publication. Preserve human edits. Fix blockers. Use `allow_incomplete` only if the developer explicitly accepts the listed gaps.
Use `codecop whoami` to verify the console account, organizations and this checkout’s sync settings. To connect on request, run `codecop login`, pass on the link and code, then after approval run `codecop login --finish` and `codecop sync connect ORGANIZATION/PROJECT`. Local-only reviews stay in `codecop view`. `codecop checks --off status_line` hides the end-of-turn status.
If CodeCop's MCP tools are missing, ask the developer once whether to set CodeCop up (it downloads uv and CodeCop into ~/.codecop). If they agree and this skill's folder has `scripts/setup.sh`, run `sh <skill folder>/scripts/setup.sh --yes` and ask them to start a new session. Otherwise use the `codecop` CLI if installed (`codecop review`, `note`, `preview-pr`, `publish-pr`); if neither works, say so and review by hand.
