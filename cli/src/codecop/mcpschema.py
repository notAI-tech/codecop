"""Local tool catalog and the merged schema advertised to connected MCP clients."""

from .proofs import rules

S, I, B, N = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}, {"type": "number"}
STRS = {"type": "array", "items": S}


def _d(schema: dict, text: str) -> dict:
    return {**schema, "description": text}


WHERE = _d({"type": "string", "enum": ["local", "hosted"]},
           "local: this directory's last scan (the default when there is one). hosted: the CodeCop server you are signed in to.")
VERDICTS = ("Proven means CodeCop ran it: Fixed (measured in a sandbox, same output) or Shown. Claimed is recorded (your "
            "word or your file), not proven. A trade-off is named by its cost and is never a win.")
PAID = ("Spends money: without `confirm` nothing starts and the answer is a preview with the estimate; show it to the "
        "person and call again with `confirm: true` and the `budget_usd` they gave. Never choose a budget yourself.")

PR_OPTIONS = {
    "summary": _d(S, "Concise description for reviewers, up to 600 characters. On update, omit unless adding to the human summary."),
    "push": _d(B, "Push the current branch without force when authorized. Default false."),
    "recordings": _d(B, "Upload reviewed local recordings and screenshots to GitHub only with explicit permission. Default false."),
    "logs": _d(B, "Include reviewed, redacted logs only at the developer's explicit request. Default false."),
}

# name -> title, description, the local form's arguments, required, whether it writes, whether it has a local form
TOOLS: dict[str, dict] = {
    "what_to_prove": {
        "title": "What this change must prove",
        "description": "Before every merge request and after changing a screen, query, loop or model call, run this tool. "
                       "Checks: the rows CodeCop can run or you record (id, kind, where, must_show, words). Questions: at "
                       "most 5 pointed questions on your changed lines, each with why, its cost, answer_form and answer_with. "
                       "Do one of three things with each row: answer it (prove {item}, or its answer_with filled in), skip it "
                       "with the reason (prove {item, skip}), or record your user's approval. If a row shows a real problem in "
                       "your change, fix it. Even without rows, review refactoring and customer message suggestions.",
        "props": {"ref": _d(S, "A branch or commit. Default: the working tree."),
                  "all": _d(B, "Also list every other changed function as a row (default: one count; no rule checks them)."),
                  "pr_number": _d(I, "A pull request: its list as the server holds it (after `codecop prove push` or its check).")},
        "local": True, "hosted": True, "write": False},
    "prove": {
        "title": "Answer one row, skip it, or record your user's approval",
        "description": "One row of `what_to_prove` (`item`): with nothing else, CodeCop runs it (a query, a loop, a model call) "
                       "and it reads Shown or Problem found. `answer`: a question's answer in its answer_form, or a query row's "
                       "own timings; with `found` and `because`. Run it where you can; say ran: no with file:line where you "
                       "cannot; never invent numbers. `skip`: why you are not doing it (it reads Skipped and counts as done, "
                       "never as proven; a Required answer stays open until a person approves it). "
                       "`approved` + `user_confirmed: true`: only after you asked your user and they said yes (it reads "
                       "Approved, never proven). `found` + `because` alone: what checking it led to; `item` may be "
                       "`path:symbol` for a problem you found on your own. `file`: your own recording (Claimed). " + VERDICTS,
        "props": {"item": _d(S, rules.FIELD_TEXT["item"]), "state": _d(S, rules.FIELD_TEXT["state"]),
                  "answer": _d({"type": "object"}, rules.FIELD_TEXT["answer"]),
                  "found": {"type": "string", "enum": list(rules.FOUND), "description": rules.FIELD_TEXT["found"]},
                  "because": _d(S, rules.FIELD_TEXT["because"]), "skip": _d(S, rules.FIELD_TEXT["skip"]),
                  "approved": _d(S, rules.FIELD_TEXT["approved"]), "user_confirmed": _d(B, rules.FIELD_TEXT["user_confirmed"]),
                  "file": _d(S, rules.FIELD_TEXT["file"])},
        "required": ["item"], "local": True, "hosted": True, "write": True},
    "check_query": {
        "title": "Check one SQL statement, or plan a new one",
        "description": "Requires a local scan or hosted connection. Check ONE SQL statement you are writing or changing, before you commit it: `sql` and/or `at` (file:line, "
                       "finding id or call-site id of a statement the last scan found); optional `candidates` (your alternatives, "
                       "each a string or {sql, setup: [CREATE INDEX ...], note}). Before writing a new query: `intent` (the data "
                       "you need, in words) and/or `spec` with no `sql`. Answer: the verdict first, the statement to use, rows read "
                       "as ratios with a same-rows check, an index's insert cost, caveats and an ask `id`; read it again with "
                       "`id` (`cancel: true` stops it). `sandbox`: status, up or down of the warm sandbox it measures on. A "
                       "candidate that returns other rows or was not measured is never called better. Say the verdict in the "
                       "words people see: Fixed; a trade-off by its `label` (\"Faster · inserts 1.3× slower\"), never a win; "
                       "Nothing to fix; Problem found, no fix yet; Couldn't test. effort: instant = rules and schema only; quick "
                       "= measured (seconds once warm); auto (default) = instant at once, plus quick when it lands within wait_s.",
        "props": {"sql": _d(S, "The statement (one SELECT in this version)."),
                  "at": _d(S, "file:line, finding id (Q-011) or call-site id of a statement the last scan found."),
                  "candidates": {"type": "array", "maxItems": 10, "description": "Your alternatives.",
                                 "items": {"anyOf": [S, {"type": "object", "properties": {
                                     "sql": S, "setup": _d(STRS, "CREATE INDEX statements only."), "note": S}, "required": ["sql"]}]}},
                  "intent": _d(S, "For a new query: the data you need, in words."),
                  "spec": _d({"type": "object"}, "{from, fields, filter: [{col, op}], sort: [{col, dir}], page: {size}}."),
                  "effort": {"type": "string", "enum": ["instant", "quick", "auto"]},
                  "wait_s": _d({"type": "number", "minimum": 0}, "Seconds to block for the measured answer; 0 returns the id at once."),
                  "id": _d(S, "An ask id (ask_...) to read again."), "cancel": B,
                  "sandbox": _d({"type": "string", "enum": ["status", "up", "down"]}, "The warm sandbox instead of a statement.")},
        "local": True, "hosted": True, "write": True},
    "request_review": {
        "title": "Ask for a review of a pull request",
        "description": "CodeCop reviews a pull request's changed lines on the server (a draft is enough): problems it can prove, "
                       "and questions for you in place of doubtful findings. `pr_number` starts it; `id` reads the result. "
                       "Needs `codecop login`. " + PAID,
        "props": {"pr_number": _d(I, "The pull request."), "id": _d(S, "A review's id, to read its state and result."),
                  "budget_usd": _d(N, "Most it may spend, in US dollars (an estimate). The person's figure."), "confirm": B},
        "local": False, "hosted": True, "write": True},
    "context": {
        "title": "What is known about files and tables, before you edit",
        "description": "Before editing: for the `files` and/or `tables` you will touch, one compact answer from the last scan: "
                       "the notes about them (each with its basis), the statements there with what the sandbox measured and "
                       "their state, loops that query per item, open checks, and a table's definition, indexes and real size. "
                       "`at` (file:line, a finding id or a call-site id): one statement's evidence and hand-off. No arguments: "
                       "what to work on first, ranked by measured production load. Every figure names its source: "
                       "[production], [sandbox] a ratio on generated data, [claimed] not measured. " + VERDICTS,
        "props": {"files": _d(STRS, "Paths (files or directories) you are about to edit."), "tables": _d(STRS, "Table names."),
                  "sync": _d({"enum": ["status", "preview"]}, "Use alone for Teams status or a local work history preview. No upload."),
                  "work": _d(S, "Work sessions: recent or session id. Across repositories: project or item:<id>."),
                  "setup": _d(B, "Show local project, discovery and unanswered setup questions."),
                  "architecture": _d(S, "Use 'overview' for areas, or find a route, table or function in the local architecture map."),
                  "knowledge": _d(S, "Search local learnings by text, or supply an L- id for history."),
                  "at": _d(S, "file:line, a function name, a finding id (Q-011) or a call-site id."),
                  "limit": _d({"type": "integer", "minimum": 1, "maximum": 100}, "Items per part."),
                  "all": _d(B, "Everything, not only what was proven on trustworthy ground.")},
        "local": True, "hosted": True, "write": False},
    "inbox": {
        "title": "What waits for you",
        "description": "What waits for you: the checks and questions the last scan could not settle (for the `files` you work "
                       "on, else the most valuable), each with where to look, what was measured, what is not known and the "
                       "`answer` call; when signed in, also the server's: results of the reviews you asked for and replies to "
                       "your reports. Read it when a tool answer says something waits.",
        "props": {"files": _d(STRS, "Paths (files or directories) you are working on."),
                  "limit": _d({"type": "integer", "minimum": 1}, "How many."), "all": _d(B, "Also the answered ones.")},
        "local": True, "hosted": True, "write": False},
    "answer": {
        "title": "Answer a check or a question",
        "description": "Answer one item of the `inbox` (`id`) with what you can verify in the code: `size` (a number in the "
                       "check's unit), `no_limit`, `yes`, `intended` or `not_a_problem` with a `reason`; `evidence` path:line "
                       "that shows it; `commit` when you changed it. A line reference is checked at once and settles by itself; "
                       "a size is measured by the next scan; a reason is kept as Claimed.",
        "props": {"id": S, "size": {"type": ["number", "string"]}, "no_limit": B, "yes": B, "intended": B, "not_a_problem": B,
                  "reason": S, "evidence": _d(S, "path:line"), "commit": S},
        "required": ["id"], "local": True, "hosted": True, "write": True},
    "note": {
        "title": "Save what the code cannot tell the next person",
        "description": "Record ONE short note for people and later agents: a decision taken while building (kind decision), a "
                       "known gap (gap), something tried and dropped with why (ruled_out), a watch-out (caveat); `about` "
                       "file:<path>, dir:<path>, symbol:<file>#<name>, table:<name> or area:<tag>, a one-line `title` (required "
                       "for code) and `text`. An expected size answers an open question: {kind: expect, about, value, ask}. "
                       "Correct a note: {id, text, why}; {retire: id, why}. Something left insecure on purpose: {kind: exception, "
                       "what, path, line, why, until, topic}. No secrets, connection details or rows. Saved as "
                       "Claimed: people see it now, CodeCop's own agent after a person accepts it.",
        "props": {}, "local": True, "hosted": True, "write": True},     # props: learnmcp.WRITE_TOOL's, filled in below
    "report": {
        "title": "Tell CodeCop it looks wrong, and read the reply",
        "description": "When a CodeCop result looks wrong, a scan or review failed, or you have an idea or a question for "
                       "CodeCop: `kind`, `title` and `body` file a report. `id` reads it with CodeCop's reply; `id` with `body` "
                       "replies. Goes to the server: needs `codecop login`. Never include secrets, connection strings or rows.",
        "props": {"kind": {"type": "string", "enum": ["problem", "idea", "question"]}, "title": S, "body": S,
                  "id": _d(I, "A report, to read it or reply."), "close": B},
        "local": False, "hosted": True, "write": True},
    "scan": {
        "title": "The full repository scan: read it, or start it",
        "description": "The whole-repository scan. Here: what the last local scan proved (Fixed: measured in a sandbox with the "
                       "same output; a trade-off is never a win), and what it has not asked or judged yet, with the command "
                       "that does. A local scan is started by a person in a shell (`codecop scan`), never by this tool. "
                       "`where: \"hosted\"` reads the server's scan and previews starting it. " + PAID,
        "props": {"limit": _d({"type": "integer", "minimum": 1, "maximum": 100}, "How many of each."),
                  "all": _d(B, "Everything, not only what was proven on trustworthy ground.")},
        "local": True, "hosted": True, "write": False},
    "create_pr": {
        "title": "Open a GitHub pull request",
        "description": "Publish this checkout's branch as a GitHub PR with CodeCop evidence. Only when the developer requests "
                       "a PR. Run what_to_prove first and review its suggestions. Follow context for routing. Use update_pr for an existing PR.",
        "props": {**PR_OPTIONS, "title": S, "base": _d(S, "Target branch."), "draft": B},
        "required": ["title", "summary"], "local": True, "hosted": False, "write": True},
    "update_pr": {
        "title": "Refresh a GitHub pull request",
        "description": "When authorized, refresh CodeCop evidence in the existing GitHub PR description for this checkout. "
                       "Run what_to_prove first and review its suggestions. Preserves human text. Omit summary unless adding a paragraph.",
        "props": {**PR_OPTIONS, "number": _d({"type": "integer", "minimum": 1}, "GitHub PR number.")},
        "required": ["number"], "local": True, "hosted": False, "write": True},
}


def props(name: str) -> dict:
    if name in ("create_pr", "update_pr"):
        from .archmap.behavior import SCHEMA
        return {**TOOLS[name]["props"], "behavior": _d({"type": "array", "items": SCHEMA},
                "Include your source-cited behavior changes here unless already saved with note. "
                "Use the PR merge base for before_at. Only include content safe for repository readers. "
                "CodeCop checks remaining UI gaps with the local agent when available.")}
    if name == "note":
        from .learnmcp import WRITE_TOOL
        from .worklog import WRITE
        from .archmap.behavior import SCHEMA
        return {**WRITE_TOOL["inputSchema"]["properties"], "work": WRITE, "behavior": SCHEMA,
                "project": _d({"type": "object", "additionalProperties": False,
                               "required": ["action", "path", "user_confirmed"],
                               "properties": {"action": {"enum": ["add", "remove"]}, "path": S,
                                              "user_confirmed": B, "merge": B}},
                              "Use alone to link or detach a local checkout after the user requests it. "
                              "Ask before adding discovered repos. Set merge only after the user approves "
                              "combining all listed members of both projects. Teams sharing stays unchanged."),
                "sync": _d({"type": "object", "additionalProperties": False, "required": ["action", "user_confirmed"],
                            "properties": {"action": {"enum": ["configure", "pause", "resume", "disable", "retry", "import"]},
                                           "server": S, "org": S, "project": S, "user_confirmed": B,
                                           "categories": {"type": "array", "items": {"enum": ["work", "testing", "learnings"]}},
                                           "reports": STRS}},
                           "Use alone only after explicit approval of Teams destination and categories. Check context sync status "
                           "for server and org. Configure future sharing by project name. Import only approved IDs from context sync preview."),
                "manage_prs": _d(B, "Use alone to save the developer's explicit machine-wide choice for managed GitHub PRs.")}
    return TOOLS[name]["props"]


def remote_tool(server, name: str) -> dict | None:
    """The server's tool of this name when signed in and it offers one."""
    if server.remote is None or not TOOLS[name]["hosted"]:
        return None
    return next((t for t in server.remote.tools() if t.get("name") == name), None)


def listing(server) -> list[dict]:
    """A tool the server also offers takes the server's arguments too, and `where`."""
    if not server.extended:
        from . import reviewmcp
        return [{"name": name, **spec} for name, spec in reviewmcp.TOOLS.items()]
    # Read one consistent catalog, even when a remote refresh is due.
    hosted = {t["name"]: t for t in server.remote.tools()} if server.remote is not None else {}
    out = []
    for name, spec in TOOLS.items():
        remote = hosted.get(name) if spec["hosted"] else None
        fields = dict(props(name))
        if remote:
            fields = {**((remote.get("inputSchema") or {}).get("properties") or {}), **fields}
            if spec["local"]:
                fields["where"] = WHERE
        # A connected scan can start a job. Never advertise a stronger guarantee
        # than either implementation makes, including for a server missing hints.
        hints = (remote or {}).get("annotations") or {}
        read_only = not spec["write"] and (not remote or hints.get("readOnlyHint") is True)
        out.append({"name": name, "title": spec["title"], "description": spec["description"],
                    "inputSchema": {"type": "object", "properties": fields, "required": list(spec.get("required") or []),
                                    "additionalProperties": False},
                    "annotations": {"title": spec["title"], "readOnlyHint": read_only,
                                    "destructiveHint": hints.get("destructiveHint", False),
                                    "idempotentHint": read_only,
                                    "openWorldHint": bool(remote) or not spec["local"] or name in ("create_pr", "update_pr")}})
    return out
