"""One text interface for the CLI and the line-delimited MCP server."""
import json
import re
import sys
import time
from pathlib import Path
from subprocess import CalledProcessError
from . import __version__, facts, history, home, notes, publish, repos, scope
from .contracts import Run, Target, digest
from .context import LEARNING_HINT, first_line

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
DONE = "done for this change"


def _string(description):
    return {"type": "string", "description": description}


def _tool(description, required=(), **props):
    return {"description": description, "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["checkout", *required],
        "properties": {"checkout": _string("Absolute Git checkout root."), **props}}}


NUMBER = {"type": "integer", "minimum": 1}
KINDS = ("code", "lines", "outline", "callers", "impact")  # the search tool's kinds
TOOLS = {
    "review": _tool("Get the review procedure and folder for this change, or check one thing on request.",
                    base=_string("Base branch or commit."),
                    check=_string("Instead of the change: a path with lines (src/db.py:10-40) or pasted text to check on request. No record is kept.")),
    "note": _tool("Save the reports and any of these fields once. Lists also accept one entry.",
                  **{k: {"description": v} for k, v in zip(notes.FIELDS, (
                      "Lines or {title,detail,where,proof,state,from,screen,impact,component,existing,blocker,reason}. Fix safe in-scope blockers before handoff and supply proof. blocker: boolean, defaults to true except for upkeep or user_confusion. reason: why an open issue can wait or cannot safely be fixed, or why a finding was dismissed. title: what goes wrong and for whom, in plain words, under 100 characters, no code names where a plain word does. detail: the cause, the numbers, the code names. where: path:line. state: open (default), fixed, pre_existing or mistake. existing: true with state fixed, for a problem that was in the code before this change. proof: file paths, comma-separated. For a mistake on a | UI: request, include the matching verifyUI JSON. from: the ids (D1, M1…) or questions (Q1…) that raised it, or own. screen, from a V point: the label it starts with, contradiction, cannot_go_on or missing_state. impact: wrong_result, slow_or_down, data_loss, security, cost, user_confusion or upkeep.", "Lines or {what,why,detail}. what: the thing left untested, in plain words, no ids of other items and no code names where a plain word does. why: a concrete cause tag. Explain generic tags such as unchanged in detail. detail: one plain sentence on why it was not tested.", "Map each id or path:line to its answer. A place (D, R, E, P and W ids, path:line) takes {answer, part, name}: part, the part of the product it belongs to; name, the one thing itself as written in the code or configuration (the table actions, the setting actions_keep, the route as typed, the service's name), no kind word or description, comma-separated only when it really uses several; a path:line no listed place has also takes kind (setting, query: reads or writes a table, migration: alters the schema, route…). A point (M1, S1, U1…) takes text. Advisory deployment questions take plain text. Other places require part and name. Name a proof file as proofs/NAME; begin with not checked when you could not check it.",
                      "Review text.", "Second look text.", "Review path.", "Path to second-look.md in the current review folder.", "Only on failure: {attempt, error}. The review stays incomplete.",
                      LEARNING_HINT + " globs, say, example, source and optional regex, also, scope, ask, proof, aspect, corrects (the learning_id of the lesson this one replaces), seen (a lesson from history.md: the pull request numbers it rests on). say: one or two sentences a teammate who has not seen this change follows, when it applies and what to do, no rule: or fact: label.",
                      "subject, value, basis (path:line or source, cite the line of each number), optional dimension (default rows), proof (measurement file for dimension expectation, otherwise a file containing the value). Runtime citations verify only values with at least one digit-starting token, all present as whole tokens on cited lines.", "before, after, before_refs, after_refs, component. after: the rule as it holds now, naming its subject, never starting with It, They or Now.",
                      "path, shows, component, marks on changed elements with box [x,y,width,height], says and change (1-based or C1) or where (path:line).", "Free note.",
                      "The round's full list of {kind,seconds,outcome,blocked_by,what,passed,failed,error}: one per command or group of parallel agents over about 10 s in all, and each blocked or given up. seconds: the timed total of all its runs; a group of parallel agents by the clock. A look never started goes in not_checked. outcome: done, blocked or gave_up. error: the failing line of a stopped step, or the first failing test.",
                      "The final list of {decision,said,state,where,missing}: each decision the developer made in this work, in your plain words; said: their words (kept on this machine only); state: followed, partly, not_followed or not_about (not about this change); where: path:line; missing: what is missing and why, or why this decision is unrelated.",
                      "The final list of {assumption,where}: each choice you made on your own that the developer might want to confirm.",
                      "The full list of {repo,how,where}: each other repository of the project this change uses or is used by. repo: a linked checkout's folder name or the repository's name, never a path; how: one plain sentence (lists models through its /models endpoint); where: path:line here.",
                      "The looks you chose not to start, each with why: {\"security\": \"no route or input touched\"} or [{look, why}]; look is missing, rules, breaks, security or decisions.",
                      "One sentence, at most 140 characters, on what changes for the people who use the product, in their words. Optional.",
                      "Up to three [{where, why}]: where a reviewer's attention matters most; where: path:line; why: at most 80 characters. Optional.",
                      'Map touched setting names to one plain line each (up to 200 characters), e.g. {"REGION": "Chooses where files are stored."}.',
                      "Optional PR demo: {path: proofs/name.gif or proofs/name.webm, shows: short caption, reviewed: true}. Inspect the whole clip first for privacy. One real workflow, up to 15 seconds. [] clears it."), strict=True)},
                  link={"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                        "description": "Paths of this product's other checkouts to link. Send it alone; needs no review."},
                  withdraw=_string("A learning_id or fact_id that is wrong: it is no longer asked about. Send it alone; needs no review.")),
    "context": _tool("Recall project lessons, facts, earlier work and problems already in the code. Refresh comments only on explicit request.",
                     goal=_string("What you intend to change. Or a lookup: table:NAME, queue:NAME, route:PATH, setting:NAME or function:NAME lists other readers and writers by name; regex:PATTERN gives hostile inputs to time; history:N reads the repository's last N merged pull requests (at most 200) for one fresh agent to learn from."), refresh_pr=NUMBER),
    "search": _tool("Find code in this checkout and its linked checkouts by name or plain words, from an index of the files as they are. A block marked whole is the file's current text: treat it as read. `code` gives likely places, not every occurrence: `lines` lists matching lines, capped, and says when it cut.",
                    ["query"], query=_string("What you are looking for: names or plain words; for lines a name or a regex; for outline a path; for callers and impact a name."),
                    kind={"type": "string", "enum": list(KINDS), "description": "code (default): the source of the best matches, then further places; lines: matching lines under the function or class each sits in, capped, saying when cut; outline: a file's functions and classes with line ranges; callers: where a name is called, by name (other uses: lines); impact: callers and their callers."}),
    "preview_pr": _tool("Preview locally, even offline. Include number to update.",
                        ["title", "base"], title=_string("Pull request title."), base=_string("Base branch name."),
                        draft={"type": "boolean"}, number=NUMBER),
    "publish_pr": _tool("Create or update a PR when the developer requested publication. A push or preview request alone is insufficient.",
                        ["preview_id"], preview_id=_string("Saved preview ID."),
                        number=NUMBER,
                        allow_incomplete={"type": "boolean", "description": "Only when the developer explicitly accepts the missing checks on this preview."}),
}


def _sites(sites, names):
    return [(f"{names[s.operation]} ({s.aspect})" if s.operation in names else s.aspect) + " — " +
            ", ".join(f"{r.path}:{r.line}" for r in s.refs) for s in sites]


def _context(rt, snapshot, args, lines):
    from .context import context
    mode, sep, wanted = args.get("goal", "").strip().partition(":")
    if sep and mode.lower() == "history":
        from .history import learn
        return learn(rt, wanted)
    found, gone = repos.linked(rt.store.project)
    result = context(rt, snapshot, args.get("goal", ""), args.get("refresh_pr"), checkouts=found)
    names = rt.store.operations()
    lines.extend(_sites(result.sites, names))
    for i in result.items:  # one plain line each, never a raw record
        d = i.data
        if i.kind == "fact":
            line = facts.expectation(i) if d.expectation else f"Fact — {d.subject}: about {d.value} {d.dimension} ({d.basis}, {d.as_of})"
            lines.append(f"{line} · fact_id {i.id}")
        elif i.kind == "learning":
            state = {"active": "in force", "proposed": "not merged yet"}.get(
                i.lifecycle, "from this repository's history, in force in this checkout" if d.seen else
                "in force in this checkout" if d.working else "this change only")
            lines.append(f"Lesson ({state}) — " + " ".join(filter(None, (d.say, d.ask and "Check: " + d.ask,
                                                                       d.proof and "Proof: " + d.proof))) + f" · learning_id {i.id}")
        elif i.kind == "change":
            # Named by the part the agent gave it, so the next change can be described in the same parts.
            lines.append("Earlier change" + f" ({d.component})" * bool(d.component) + " — " + " ".join(d.after.split()))
        elif i.kind == "finding":
            label = "Open problem" if d.state == "open" else "Known problem, already in the code"
            lines.append(label + f" ({d.component})" * bool(d.component) + f" — {d.title}"
                         + f" · {d.where}" * bool(d.where))
        elif i.kind == "work":
            lines.append(f"Earlier work — {d.title}: " + " ".join(d.detail.split()))
        elif text := first_line(d.text):
            lines.append(("Earlier review" if d.field == "review" else f"Earlier {d.field}") + " — " + text)
    lines[:] = dict.fromkeys(lines)  # each round of a review stores its lines again; say each once
    lines.extend("Gap — " + gap for gap in result.gaps)
    lines.extend((*result.helpers, *result.comments))  # operation names are grouping keys, not for the agent
    lines.extend(filter(None, [repos.line(found), gone and "Linked checkouts not found: " + ", ".join(gone) + "."]))
    # Commands of earlier reviews on this machine that were slow or did not finish, on every branch: set-up, not rules.
    slow = {}
    for steps in rt.store.steps():
        for s in json.loads(steps or "[]"):
            if s.get("what") and s["what"] not in slow and (s["outcome"] != "done" or s["seconds"] >= 300):
                slow[s["what"]] = " ".join(filter(None, (f"- {s['what']} · {s['seconds']:.0f} s · {s['outcome']}",
                                                         s.get("blocked_by") and s["blocked_by"] + ":" * bool(s.get("error")), s.get("error"))))
    if slow:
        lines.extend(["Earlier on this project (steps of earlier reviews):", *list(slow.values())[:10]])
    return result.next


def _dispatch(rt, run, name, args, lines, moved=False):
    if name == "review":
        from .review import review
        return review(rt, run)
    if name == "context":
        return _context(rt, run.scope, args, lines)
    if name == "note":
        try:
            lines.extend(notes.note(rt, run, args, moved))
        except notes.Owed as exc:
            lines.append(str(exc))
            owed = exc
        else:
            owed = None
        moved_text = "The code changed since review: stored against the reviewed version. Call review again before preview_pr."
        if not owed and (set(args) <= {"checkout", "descriptions", "facts"} or notes.history_only(args) or notes.working_only(args, rt.store, run.scope)):
            return ""
        if owed:
            lines.extend([moved_text] * moved)
            raise owed
        if moved:
            return moved_text
        if notes.required(rt.store.handout(run.id), rt.store.current_items(run.id)):
            return "Review incomplete. Explain each omission or supply missing evidence in note, including changes=[] if behaviour is unchanged."
        return "For a PR request, call preview_pr. Publish only if requested."
    if name == "preview_pr":
        s = run.scope
        t = Target(s.repo, args["base"], s.branch, args["title"], args.get("draft", False), args.get("number"))
        saved = publish.preview(rt, run.id, t)
        action = f"Update #{t.number}" if t.number else "Create"
        lines.extend([f"{action} {'draft ' if t.draft else ''}in {t.repo} · {t.branch} → {t.base}",
                      f"GitHub title and text\n{'Existing title unchanged' if t.number else t.title}\n\n{saved.body}"])
        if saved.notice:
            lines.append(saved.notice)
        if saved.uploads:
            lines.append(f"Proof for {s.destination}")
            lines.extend(f"{publish.filename(b)} · {b.bytes} bytes · {b.sha256}" for b in saved.uploads)
        else:
            lines.append("No proof files to upload.")
        offer = (offer := history.offer(rt)) and "\n" + offer  # once per repository, at the end of a piece of work
        advice = notes.followup(rt.store.current_items(run.id))
        if advice:
            lines.append(advice)
        if s.dirty:
            return "Commit the working changes and review again before publishing.\nLocal preview only." + offer
        lines.append(f"preview_id {saved.id}")
        if advice:
            action = "Resolve findings before publishing."
        elif notes.required(rt.store.handout(run.id), rt.store.current_items(run.id)):
            action = "Finish missing checks. Use allow_incomplete only if the developer explicitly accepts the listed gaps."
        elif saved.notice:
            action = ("Local preview only." if saved.original is None else
                      "Stop unless the developer asked to replace the edited section. Preserve their changes.")
        else:
            action = ("If asked to create or update the PR, call publish_pr with this preview_id without asking again. "
                      "If asked to show it first, show the preview and wait. Otherwise stop here.")
        return action + "\n" + publish.disclosure(rt.store, saved) + offer
    if "number" in args and args["number"] != rt.store.preview(args["preview_id"]).target.number:
        raise ValueError("Number differs from preview. Preview the intended pull request.")
    receipt = publish.publish(rt, args["preview_id"], allow_incomplete=args.get("allow_incomplete", False))
    lines.append(receipt.url)
    return DONE


def _monitor(rt, run, name, start, action):
    entry = dict(tool=name, at=rt.now(), seconds=round(time.monotonic() - start, 3))
    if name == "review":
        entry["words"] = len(action.split())
    if name == "preview_pr":
        data = notes.assessed(rt.store.current_items(run.id), rt.store.handout(run.id))
        missing, _ = notes.places(rt.store.handout(run.id), data)
        entry["open"] = len(missing) + sum(k not in data.get("answers", {}) for k in notes.points(data))
    rt.store.monitor(run.id, entry)


def _run(rt, name, args):
    if name == "publish_pr":
        return rt.store.run(rt.store.preview(args["preview_id"]).run_id), False
    base = args.get("base")
    if name in ("note", "preview_pr"):
        branch = scope._git(rt.root, "branch", "--show-current").decode().strip()
        prior = rt.store.for_checkout(rt.root, branch)
        if prior:
            base = prior.scope.base_sha
    base = base or scope.default_base(rt.root)
    mode = "working" if scope._status(rt.root) else "committed"
    s = scope.snapshot(rt.root, base, mode, destination=rt.store.destination)
    if name == "review" and not s.files:
        raise ValueError("Nothing changed. Edit a file or choose another base with --base.")
    current = rt.store.current(digest(s.identity))
    if name in ("note", "preview_pr"):
        # A note after the code moved on still belongs to the last reviewed version; a preview must describe this one.
        if not current or not rt.store.handout(current.id):
            if name == "note" and set(args) == {"checkout", "learnings"}:
                return rt.store.begin(s), False
            raise ValueError("Call review on the current change first.")
        if name == "note" and notes.working_only(args, rt.store, s):
            return rt.store.begin(s, keep_current=True), False
        if current.scope != s and name == "preview_pr":
            content = [{(f.path, f.sha256, f.deleted) for f in x.files} | {x.merge_base} for x in (current.scope, s)]
            if content[0] == content[1] and all(f.sha256 or f.deleted for f in s.files):
                raise ValueError("Only the commit changed since the last review, not the content. Call review again:"
                                 " it carries that round over, with no new agents, then call preview_pr.")
            raise ValueError("The code changed since the last review. Call review again: with the same content it"
                             " carries that round over.")
        return current, current.scope != s
    if name == "context":
        return Run(digest(s), digest(s.identity), s), False
    if current and current.scope != s and (waiting := notes.waiting(rt, current)):
        raise ValueError(f"Review {current.id[:10]} has reports waiting from {', '.join(waiting)}. "
                         "Call note now with your review, answers to their points and what you fixed. "
                         "CodeCop records it against the reviewed version even if the code has changed. "
                         "Then call review again.")
    return rt.store.begin(s), False


def call(name, args):
    start = time.monotonic()
    lines = []
    try:
        schema = TOOLS[name]["inputSchema"]
        if not isinstance(args, dict) or (name != "note" and set(args) - schema["properties"].keys()) or any(
                k not in args for k in schema["required"]):
            raise ValueError(f"Check the arguments for {name} in tools/list.")
        for key, value in args.items():
            kind = schema["properties"].get(key, {}).get("type")
            expected = {"string": str, "integer": int, "boolean": bool, "array": list}.get(kind)
            if expected and (type(value) is not expected or kind == "integer" and value < 1):
                raise ValueError(f"Supply a valid {key}.")
        root = Path(args["checkout"])
        if not root.is_absolute():
            raise ValueError("Supply the absolute checkout root.")
        if name == "search":
            home.checkout(root)  # outside Git: a plain answer, and no state written
        rt = home.open(root)
        if name == "note" and "link" in args:
            if set(args) != {"checkout", "link"}:
                raise ValueError("Send link alone in its own note.")
            lines, names = repos.link(rt.store.project, rt.root, args["link"])
            if names:
                lines.append(f"Tell the developer you linked {', '.join(names)}. Briefs written before this link do not"
                             " name it: call review again before starting fresh agents.")
            return "\n".join(lines), all(line.startswith("Not linked") for line in lines)
        if name == "note" and "withdraw" in args:
            if set(args) != {"checkout", "withdraw"}:
                raise ValueError("Send withdraw alone in its own note.")
            connected = rt.store.destination != "local"
            if rt.store.transition([args["withdraw"]], "retired", draft_only=connected):
                return "Withdrawn: kept in the record and no longer asked about.", False
            if connected:
                raise ValueError("Connected to the team console: ask the developer to withdraw it on the project's"
                                 " Learnings page. Every member's agent stops asking about it after its next sync.")
            raise ValueError("No learning or fact with that id is in use here. Copy the id from context.")
        if name == "review" and "check" in args:
            from .review import check
            s = scope.snapshot(rt.root, args.get("base") or scope.default_base(rt.root), "working" if scope._status(rt.root)
                               else "committed", destination=rt.store.destination)
            return check(rt, s, args["check"]), False
        if name == "search":  # the files as they are: no record, no GitHub, no console, any branch or none
            if args.get("kind", "code") not in KINDS:
                raise ValueError("kind is one of " + ", ".join(KINDS) + ".")
            from .search import find
            return find(rt, args.get("kind", "code"), args["query"]), False
        if name in ("context", "review"):
            # A merge or close seen without anyone asking: only while this checkout knows of an open pull request.
            publish.refresh(rt, [p["number"] for p in rt.store.pulls() if p["state"] in ("", "open")])
            if name == "context" and rt.store.destination != "local":
                from .sync import sync
                sync(rt)  # sends what changed and brings the team's lessons; quiet, review and note say when it fails
        run, moved = _run(rt, name, args)
        action, failed = "", False
        try:
            try:
                action = _dispatch(rt, run, name, args, lines, moved)
            except notes.Owed:  # kept as sent, but entries miss a field: an error result, never read past
                failed = True
            if name in ("review", "note", "publish_pr") and rt.store.destination != "local":
                from .sync import sync
                lines.extend(error.partition(". ")[0] + "." for error in sync(rt).errors)
        finally:
            # Telemetry must not turn a successful publication into a retry.
            try:
                _monitor(rt, run, name, start, action)
            except Exception:
                lines.append("Call totals unavailable.")
        return "\n".join([*lines, action]).strip(), failed
    except ValueError as exc:
        message = str(exc)
        if not message.endswith("."):
            message = " ".join(message.split()) + ". Check the submitted fields."
        return message, True
    except CalledProcessError:
        return "No base branch found. Run codecop review --base BRANCH with a local revision.", True
    except Exception as exc:
        return _failure(exc, locals().get("rt")), True


def _failure(exc, rt):
    import traceback

    where = ""
    for frame, line in traceback.walk_tb(exc.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if module.partition(".")[0] == "codecop_core":
            where = f" ({module}:{line})"
    message = (str(exc).splitlines() or [""])[0][:200]
    cause = f"{type(exc).__name__}: {message}{where}"
    if isinstance(exc, ImportError):
        missing = f" (missing {exc.name})" if exc.name and exc.name not in message else ""
        advice = f"CodeCop's install is incomplete{missing}. Reinstall CodeCop and start a new session."
    elif isinstance(exc, (TypeError, KeyError, AttributeError)):
        advice = "Check the submitted fields and identifiers against tools/list."
    else:
        advice = "Tell the developer before you retry."
    if rt is not None:
        path = rt.blobs.parent / "last-error.txt"
        try:
            path.write_text("".join(traceback.format_exception(exc)), encoding="utf-8")
            advice += f" Traceback: {path}"
        except OSError:
            pass
    return f"{cause}. {advice}"


def handle(msg):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(None, -32600, "Invalid request")
    if "id" not in msg:
        return None
    mid, method, params = msg["id"], msg["method"], msg.get("params", {})
    if not isinstance(params, dict):
        return _error(mid, -32602, "Invalid params")
    if method == "initialize":
        asked = params.get("protocolVersion")
        client = params.get("clientInfo")
        if isinstance(client, dict):
            name = " ".join(str(client.get(k, "")) for k in ("name", "version"))
            notes.CLIENT = "".join(ch for ch in name if ch.isprintable()).strip()[:80]
        result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "codecop", "version": __version__},
                  "instructions": "You run checks yourself. Use context before work and review after a change."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": name, **spec} for name, spec in TOOLS.items()]}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return _error(mid, -32602, "Use tools/list to choose a tool.")
        text, failed = call(name, params.get("arguments", {}))
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        return _error(mid, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def serve():
    for line in sys.stdin:
        try:
            reply = handle(json.loads(line))
        except (ValueError, RecursionError):
            reply = _error(None, -32700, "Parse error")
        if reply is not None:
            print(json.dumps(reply), flush=True)
