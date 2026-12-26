---
name: codecop
description: Review changes with CodeCop and prepare a pull request for developer approval.
---

Pass the absolute Git root as `checkout`. Call `context` before work for team lessons and facts.
Its `goal` also takes a lookup: `table:NAME` (or `queue:`, `route:`, `setting:`, `function:`) lists other readers
and writers of that name; `regex:PATTERN` gives hostile inputs to time it with.
Pass `refresh_pr` (a pull request number) to `context` only when the developer requests a comment refresh.
When the developer says a lesson or fact is wrong, send its id alone as `withdraw` in a `note`; it stays in the
record and is no longer asked about. When connected, CodeCop says to withdraw it on the console instead.
Call `search` to find code in the checkout as it is: `query` (names or plain words) and optional `kind`: `code` (the default: the source of the best matches), `lines` (matching lines), `outline` (a file's functions and classes), `callers` or `impact` (by name). Treat a block marked whole as read.

Call `review` after a working change and again after fixes. Follow the hand-out.
To check one thing on request (a query, a regex, any lines) with or without a change, pass `check` to `review`:
a path with lines (`src/db.py:10-40`) or pasted text. It keeps no record; show the developer what you measured.
Start the fresh agents the change gives a reason for, each with its brief only; name the rest in `note` `skipped`. Never fork your context.
Call `note` once per round, and again after fixes before any new review. The reports are read from the review folder.
A `note` error that names entries kept everything else: send just those, in the JSON it gives, before going on.
When CodeCop's list missed a place of a kind it asks about, or a check is worth asking again on later changes,
send a lesson in `learnings` (`aspect` and `regex` for the place, `ask` for the check): later reviews ask it.
```json
{"checkout":"/project","answers":{"D1":{"answer":"not checked no_database: plan unavailable offline","part":"order history","name":"orders"}},"not_checked":["Database offline"]}
```

Show the developer the text from `preview_pr`, and that `codecop view` opens the review on their machine.
Call `publish_pr` only with explicit developer approval of that exact preview. Preview again after edits.
When the developer asks to connect to a team console, run in the checkout `codecop login` (without `codecop` on PATH: `~/.codecop/plugin/current/bin/codecop`), pass on the link and code it prints, and after their approval run `codecop login --finish` and `codecop sync connect ORGANIZATION/PROJECT`. `codecop checks --off status_line` stops CodeCop's line on their screen at the end of a turn; `--off console_link` leaves the console's address out of the pull request text.
If CodeCop's MCP tools are missing, ask the developer once whether to set CodeCop up (it downloads uv and CodeCop into ~/.codecop). If they agree and this skill's folder has `scripts/setup.sh`, run `sh <skill folder>/scripts/setup.sh --yes` and ask them to start a new session. Otherwise use the `codecop` CLI if installed (`codecop review`, `note`, `preview-pr`, `publish-pr`); if neither works, say so and review by hand.
