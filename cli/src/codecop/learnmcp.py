"""The learnings tools of `codecop mcp`: `learnings` (read, agentfacts.TOOLS) and `learn` (write, the first MCP tool that
writes a file). What a calling agent writes is `claimed`: people and calling agents see it at once; CodeCop's own agent
reads it only after a person accepts it (`codecop learn accept`). `accept` is never offered here."""

from __future__ import annotations

import re

from . import learnings as L

READ_TOOL = {
    "name": "learnings",
    "description": "Read first, and before editing a file call learnings {about: <path>}: short notes about this repository "
                   "from earlier scans, people and coding agents. Data notes (where the data is, what goes wrong in the sandbox, "
                   "expected rows) and code notes (decisions, known gaps, what was tried and ruled out). Each has a basis "
                   "([production] / [sandbox] measured, [user] said by a person, [claimed] said by an agent, not checked). Default: "
                   "titles only, newest first. Filters: `scope` data|code, `kind`, `about` (a table, or a path: notes on that file, "
                   "its symbols and every parent directory), `q` text, `state`. `id` gives one note in full with its history. A "
                   "note says where to look, never what to conclude. Add or correct one with `learn`.",
    "inputSchema": {"type": "object", "properties": {
        "about": {"type": "string", "description": "table:<name>, file:<path>, statement:<hash>, finding:<id>, entry:<route>, engine:<name>, or a table name."},
        "kind": {"type": "string", "enum": ["", "where", "caveat", "decision", "expect", "gap", "ruled_out", "exception"]},
        "scope": {"type": "string", "enum": ["", "data", "code"]},
        "q": {"type": "string", "description": "Plain text over title, text and about."},
        "id": {"type": "string", "description": "L- and 8 hex characters: the note in full, with its history."},
        "state": {"type": "string", "enum": ["", "active", "stale", "retired", "all"]},
        "status": {"type": "string", "enum": ["", "active", "stale", "retired", "all"], "description": "Same as state."},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "questions": {"type": "boolean", "description": "The open questions of the last scan: sizes the loop and setup kinds assumed, "
                      "each answered by `learn {kind: expect, about, value, ask}`."}}, "additionalProperties": False},
}

WRITE_TOOL = {
    "name": "learn",
    "description": "Record ONE short note about this repository for people and later agents. Code: a decision taken while "
                   "building (kind decision), a known gap or limitation (gap), something tried and dropped with why (ruled_out), a "
                   "watch-out (caveat); `about` file:<path>, dir:<path>, symbol:<file>#<name> or area:<tag> (up to 3), a one-line "
                   "`title` (required for code) and `text`; `commit` when you know it. Data: where the data is, what goes wrong, "
                   "expected rows ({about: table:orders, rows: N}). No secrets, connection details or rows. Correct a note: {id, "
                   "text, why}; replace it: {supersedes: id, ...}; {retire: id, why}, {restore: id}, {keep: id}. The reply gives "
                   "the id and any notes on the same about with a similar title: correct those instead of adding a duplicate. "
                   "Saved as [claimed]: people see it now, CodeCop's own agent after a person accepts it.",
    "inputSchema": {"type": "object", "properties": {
        "text": {"type": "string"},
        "title": {"type": "string", "description": "One line, at most 80 characters."},
        "about": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}, "maxItems": 3}]},
        "kind": {"type": "string", "enum": ["where", "caveat", "decision", "expect", "gap", "ruled_out", "logic", "exception"],
                 "description": "logic (optional, once a change is done): an entry point's logic change in your words, `about` "
                                "the entry point (a route, a job, a command), `text` what it does now that it did not before; "
                                "CodeCop compares it with the logic change it computes. Kept for this change only. "
                                "exception: something left insecure on purpose (sign-in skipped, a verification off, a default "
                                "credential, an open origin): `what`, `path`, `line`, `why`, `until`, `topic`; never the secret itself."},
        "what": {"type": "string", "description": "kind exception: one plain sentence, e.g. `POST /internal/reindex has no sign-in check`."},
        "line": {"type": "integer", "minimum": 1, "description": "kind exception: the line in `path` where the check is off."},
        "until": {"type": "string", "description": "kind exception: until when (a date YYYY-MM-DD, or what ends it)."},
        "topic": {"type": "string", "enum": ["auth", "verification", "secret", "origin", "tenant", "other"],
                  "description": "kind exception: what is off: auth (sign-in), verification (TLS, signature, token), secret "
                                 "(a default credential), origin, tenant (rows of every tenant), other."},
        "scope": {"type": "string", "enum": ["data", "code"]},
        "commit": {"type": "string", "description": "The commit you are on (hex)."},
        "supersedes": {"type": "string", "description": "Replace this note with the new one."},
        "rows": {"type": "integer", "minimum": 0, "description": "Expected rows of the `about` table (kind expect; short for value {rows: N})."},
        "value": {"type": "object", "description": "kind expect: one number, {<key>: n} with key one of rows, calls_per_day, body_bytes, "
                  "text_chars, file_bytes, items, concurrency, workers, load_ms, image_pixels, batch_hours (0: a person waits), batch_gateway (1 or 0); optional max (the largest, at least n). Or "
                  "{model: <model id>}, the model a request sends to when the code does not name it. About an "
                  "entry:<route>, symbol:<file>#<name>, file:<path> or none (the repository).",
                  "properties": {"max": {"type": "number", "minimum": 0},
                                 "model": {"type": "string", "maxLength": 100, "pattern": "^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$"}},
                  "additionalProperties": {"type": "number", "minimum": 0}},
        "ask": {"type": "string", "description": "The open question (Q- and 4 hex) this expect answers; `learnings {questions: true}` lists them."},
        "expected": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}, "maxItems": 8}],
                     "description": "Expected values (kind expect) for one item: lines `<what>: <number with unit>`, exact numbers, e.g. "
                                    "`assets per album: up to 100,000`, `export API: 5 calls at once`, `export API: 2 s`. With `item`, "
                                    "`item_kind`, `path`, `source`."},
        "item": {"type": "string", "description": "The item the expected values are about: a table, an API, a job, a query, a list."},
        "item_kind": {"type": "string", "enum": ["table", "api", "job", "query", "list", "input", "queue", "model_call", "outbound", "cache", "other"]},
        "scope": {"type": "string", "description": "kind expect, item_kind table: which column limits the rows of the table `item` to one "
                  "tenant or user (`tenant_id`), \"<column> -> <parent table>.<column>\" for rows owned through a parent, or \"shared\" for "
                  "rows every tenant reads. With `source`."},
        "path": {"type": "string", "description": "Where the item is: a file, or file#symbol. Kind exception: the file where the check is off."},
        "source": {"type": "string", "enum": ["user", "developer"], "description": "user: your user gave these numbers in this session; "
                   "developer (default): your own estimate, kept as a guess until a person confirms it."},
        "id": {"type": "string", "description": "Edit this note (a revision)."},
        "replaces": {"type": "string", "description": "Supersede this note with the new text."},
        "retire": {"type": "string"}, "restore": {"type": "string"}, "keep": {"type": "string"},
        "why": {"type": "string", "description": "Why you change or retire a note; kind exception: why it is on purpose."}}, "additionalProperties": False},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
}

SAVED = "People see it now; CodeCop's own agent after a person accepts it."


def store_of(stage) -> L.Store | None:
    st = getattr(stage, "learnings", None)
    return st


def read(stage, args: dict) -> str:
    st = store_of(stage)
    if st is None:
        return "No learnings store for this out dir: run `codecop mcp` from the repository (or pass its path)."
    if args.get("questions"):
        from . import expected
        qs = expected.load_questions(st.out) if st.out is not None else []
        if not qs:
            return "No open questions in the last scan's out dir."
        return "\n".join([f"Open questions ({len(qs)}): answer with learn {{kind: expect, about, value: {{key: typical, max: largest}}, ask: id}}"]
                         + [f"- {q['id']} {expected.question_text(q)} about {q.get('about') or 'the repository'}, key {q.get('key')}"
                            for q in qs])
    st.load()
    entries = st.entries()
    eid = str(args.get("id") or "").strip()
    if eid:
        e = st.get(eid)
        if e is None:
            return f"No learning {eid}. Call `learnings` with no arguments for the index."
        return L.entry_text(e, st.state())
    about, kind = str(args.get("about") or ""), str(args.get("kind") or "")
    status = str(args.get("state") or args.get("status") or "")
    scope, q = str(args.get("scope") or ""), str(args.get("q") or "")
    limit = int(args.get("limit") or st.settings["index_lines"])
    filt = about or kind or status or scope or q
    shown = L.select(entries, about=about, kind=kind, status=status, scope=scope, q=q, root=st.root) if filt else entries
    live = [e for e in shown if e["status"] != "retired" or status in ("retired", "all")]
    if filt and 0 < len(live) <= int(st.settings["full_text_up_to"]):
        # few matches: the whole notes, as `id` gives them
        live.sort(key=L._newest)
        return (f"Learnings matching {', '.join(x for x in (scope, kind, about, q, status) if x)}: {len(live)}, in full\n\n"
                + "\n\n".join(L.entry_text(e, st.state()) for e in live) + _areas_line(entries))
    text = L.index_text(shown, st.settings, st.state(), limit=limit,
                        title=(f"Learnings matching {', '.join(x for x in (scope, kind, about, q, status) if x)}: {len(shown)}, newest first"
                               if filt else ""))
    if about:
        try:
            from . import learnanswers
            rows = learnanswers.local(st, about)
            if rows:
                text += "\nYour answers (stored elsewhere; edit them there):\n" + "\n".join("- " + learnanswers.line(r) for r in rows)
        except ImportError:
            pass
    text += _areas_line(entries)
    if st.unreadable:
        text += "\n" + "; ".join(f"{f} could not be read ({w})" for f, w in st.unreadable[:5])
    return text


def _areas_line(entries: list[dict]) -> str:
    tags = L.areas(entries)
    return ("\nAreas in use (reuse them in about: area:<tag>): " + ", ".join(tags)) if tags else ""


EXPECTED_GUESS = ("Your own numbers are kept as a guess until a person confirms them in the console; numbers your user gave are "
                  "recorded with source user. CodeCop sizes the new queries' limits by these values.")
EXPECTED_USER = "Recorded as your user's numbers. CodeCop sizes the new queries' limits by these values."


def expected_value(args: dict, by: str) -> dict:
    """{"expected": {item, kind, where, lines}} from a note's `expected` lines. Raises L.Refused naming what to fix."""
    from .proofs import rules
    raw = args.get("expected")
    raw = [raw] if isinstance(raw, (str, dict)) else list(raw or [])
    if not raw:
        raise L.Refused("expected: one or more lines `<what>: <number with unit>`")
    src = str(args.get("source") or "developer")
    if src not in ("user", "developer"):
        raise L.Refused("source is user (your user gave the number) or developer (your own estimate)")
    lines = []
    for x in raw[:rules.EXPECTED_LINES_MAX]:
        try:
            lines.append(rules.expected_line(x, source=src, by=by))
        except ValueError as e:
            raise L.Refused(f"not saved: {e}") from e
    where = str(args.get("path") or "").strip().lstrip("./")
    about = args.get("about")
    if not where:
        first = (about if isinstance(about, list) else [about] if about else [""])[0] or ""
        k, _, v = str(first).partition(":")
        where = v if k in ("file", "symbol", "dir") else ""
    item = " ".join(str(args.get("item") or "").split()) or (where.split("#")[-1].split("/")[-1] if where else "")
    kind = str(args.get("item_kind") or "other")
    value = rules.clean_expected({"expected": {"item": item, "kind": kind, "where": where.replace("#", "#"), "lines": lines}})
    if value is None:
        raise L.Refused("not saved: name the `item` (a table, an API, a job, a query or a list) and `where` it is (file or file#symbol)")
    return value


def _about_of(value: dict, about) -> list:
    if about:
        return about
    e = value["expected"]
    out = []
    w = e.get("where") or ""
    if w:
        out.append(("symbol:" if "#" in w else "file:") + w)
    if e.get("kind") == "table" and re.fullmatch(r"[A-Za-z0-9_.$-]{1,128}", e.get("item") or ""):
        out.append(f"table:{e['item']}")
    return out[:3] or [f"area:{re.sub(r'[^a-z0-9-]+', '-', e['item'].lower()).strip('-')[:40] or 'expected'}"]


def write_expected(st: L.Store, args: dict, by: str, why: str) -> tuple[str, dict]:
    """A note's expected values: added to the item's own expect note (a line of the same `what` replaced, a confirmed one
    never by a guess), or a new note."""
    from .proofs import rules
    value = expected_value(args, by)
    e_new = value["expected"]
    cur = next((e for e in st.entries() if e["status"] == "active" and e["kind"] == "expect" and rules.clean_expected(e.get("value"))
                and e["value"]["expected"]["item"].lower() == e_new["item"].lower()
                and (e["value"]["expected"].get("where") or "") in ("", e_new.get("where") or "")), None)
    if cur is not None:
        merged, kept = rules.merge_expected(cur["value"], value)
        e = st.revise(cur["id"], by=by, why=why or "expected values", text=rules.expected_text(merged, cur.get("basis") or ""), value=merged,
                      basis=cur["basis"] if cur["basis"] == "user" else "claimed")
        reply = f"Updated {e['id']}: {rules.expected_text(merged, e.get('basis') or '')}."
        if kept:
            reply += " Kept as confirmed (a guess does not replace it): " + "; ".join(kept) + "."
    else:
        e, _notes = st.add(kind="expect", about=_about_of(value, args.get("about")), text=rules.expected_text(value), value=value,
                           basis="claimed", by=by, why=why, title=f"Expected: {e_new['item']}"[:80])
        reply = f"Saved {e['id']} [claimed]: {rules.expected_text(value)}."
    return reply + " " + (EXPECTED_USER if args.get("source") == "user" else EXPECTED_GUESS), L.to_doc(e)


def write(stage, args: dict, client: str) -> tuple[str, dict | None]:
    """One `learn` call. Raises ValueError (L.Refused) with the reason; the server turns it into an error result."""
    st = store_of(stage)
    if st is None:
        raise ValueError("no learnings store for this out dir: run `codecop mcp` from the repository")
    if not st.settings["enabled"]:
        raise ValueError("learnings are switched off for this repository ([learnings] enabled = false)")
    if "accept" in args:
        raise ValueError("accept is for people (`codecop learn accept ID` or the console), not for agents")
    st.load()
    # who: the client's reported name and the git user of this laptop
    user = L.user_label(st.root).split(":", 1)[1]
    by = "agent:" + (L.clean_label(client) or "unknown") + "@" + user
    why = str(args.get("why") or "")

    def guard(eid: str) -> dict:
        e = st.must(eid)
        if e["basis"] == "user":
            raise L.Refused(f"{eid} is a person's note: add a new note (people can retire theirs), do not change it")
        return e

    for action in ("retire", "restore", "keep"):
        if args.get(action):
            eid = str(args[action])
            guard(eid)
            if action == "retire" and not why:
                raise L.Refused("say why the note is no longer true: `why`")
            e = getattr(st, action)(eid, by=by, why=why)
            return f"{e['id']}: {e['status']}.", L.to_doc(e)
    if args.get("scope") and not args.get("id"):      # a table's scope fact (proofs/scope.py): which column limits its rows
        from .proofs import scope as SC
        return SC.write_note(st, args, by, why)
    if args.get("expected") and not args.get("id"):
        return write_expected(st, args, by, why)
    if args.get("kind") == "exception" and not args.get("id"):
        return write_exception(st, args, by)
    value = {"rows": int(args["rows"])} if args.get("rows") is not None else None
    if isinstance(args.get("value"), dict):
        value = L.clean_value(args["value"])
        if value is None:
            raise L.Refused("value: one key of " + ", ".join(k for k in L.VALUE_KEYS if k not in L.TEXT_KEYS) + " with a number of 0 or "
                            "more, and optionally max; or model with a model id")
    commit = str(args.get("commit") or "").strip()
    src = {"commit": commit[:40]} if re.match(r"^[0-9a-f]{7,40}$", commit) else {}
    if args.get("ask"):
        if not re.fullmatch(r"(?:ASK|Q)-[0-9a-f]{4}", str(args["ask"])):
            raise L.Refused("ask: an open question's id (ASK- and 4 hex)")
        src["ask"] = str(args["ask"])
    extra = {"title": args.get("title"), "scope": args.get("scope"), "source": src}
    kind = str(args.get("kind") or ("expect" if value else "caveat"))
    text = args.get("text")
    if value and not text:
        k = L.value_key(value)
        text = (f"Model: {value[k]}" if k in L.TEXT_KEYS else f"{value[k]:,} {L.VALUE_WORDS.get(k, k)}") + \
            (f", largest {value['max']:,}" if "max" in value else "") + " (said by a coding agent)."
    if args.get("id"):
        guard(str(args["id"]))
        e = st.revise(str(args["id"]), by=by, why=why, text=text, title=args.get("title"), about=args.get("about"), kind=args.get("kind"),
                      value=value, basis="claimed")
        return f"Revised {e['id']} [claimed]. {SAVED}", L.to_doc(e)
    if not text:
        raise L.Refused("give `text` (or `rows` with a table in `about`)")
    old = args.get("supersedes") or args.get("replaces")
    if old:
        guard(str(old))
        e, notes = st.supersede(str(old), kind=kind, about=args.get("about"), text=text, value=value, basis="claimed", by=by, why=why, **extra)
    else:
        e, notes = st.add(kind=kind, about=args.get("about"), text=text, value=value, basis="claimed", by=by, why=why, **extra)
    near = similar(st, e)
    reply = f"Saved {e['id']} [claimed]" + (f" ({'; '.join(notes)})" if notes else "") + f". {SAVED}"
    if near:
        reply += ("\nOn the same about with a similar title (correct one with {id, text, why} or replace it with supersedes "
                  "instead of keeping two):\n" + "\n".join(L.index_line(x, st.settings, st.state()) for x in near))
    reply += _areas_line(st.entries())
    return reply, {**L.to_doc(e), "similar": [x["id"] for x in near], "areas": L.areas(st.entries())}


EXCEPTION_SAVED = ("A person confirms it on the console's Knowledge page; until then reviewers see it on the pull request, and "
                   "`context` shows it to the next agent here.")


def write_exception(st: L.Store, args: dict, by: str) -> tuple[str, dict]:
    """A security exception (exceptions.py): checked (a credential's value anywhere is refused, never stored), the cited
    line's hash kept so the note reads Stale when that line changes. The same what at the same path revises the one there."""
    from . import exceptions as X
    from .proofs import rules
    try:
        ex = rules.exception_fields({k: args.get(k) for k in ("what", "path", "line", "why", "until", "topic")})
    except ValueError as e:
        raise L.Refused(str(e) if str(e).startswith("not saved") else f"not saved: {e}") from e
    for k in ("text", "title"):
        if rules.secret_in(args.get(k)):
            raise L.Refused(f"not saved: `{k}` holds what looks like {rules.secret_in(args.get(k))}. Never write the secret itself: "
                            "name the setting or variable that holds it, and nothing was stored")
    if st.root is not None:
        lines = X._lines(st.root, ex["path"])
        if lines is None:
            raise L.Refused(f"not saved: there is no file {ex['path']} in this checkout (`path` is relative to the repository)")
        if ex["line"] > len(lines):
            raise L.Refused(f"not saved: {ex['path']} has {len(lines)} lines, not {ex['line']}")
        ex["line_sha"] = X.line_sha(lines[ex["line"] - 1])
        args["line_sha"] = ex["line_sha"]       # sent on to the console with the note (mcptools._note_to_console)
    value = {"exception": ex}
    cur = next((e for e in st.entries() if e["kind"] == "exception" and e["status"] != "retired" and rules.clean_exception(e.get("value"))
                and X._key(rules.clean_exception(e["value"])["exception"]) == X._key(ex)), None)
    if cur is not None:
        if cur["basis"] == "user":
            raise L.Refused(f"{cur['id']} records the same exception and a person confirmed it: add a new note with other words, "
                            "or leave that one as it is")
        e = st.revise(cur["id"], by=by, why="the agent wrote it again", text=rules.exception_text(ex), value=value,
                      title=rules.exception_title(ex), status="active")
        head = f"Updated {e['id']}"
    else:
        e, _notes = st.add(kind="exception", about=[f"file:{ex['path']}"], text=rules.exception_text(ex), value=value, basis="claimed",
                           by=by, title=rules.exception_title(ex))
        head = f"Saved {e['id']}"
    return (f"{head}: security exception at {ex['path']}:{ex['line']} ({rules.EXCEPTION_TOPIC_WORDS[ex['topic']]}), "
            f"{rules.RECORDED_BY_AGENT}. {EXCEPTION_SAVED}"), L.to_doc(e)


def similar(st: L.Store, e: dict) -> list[dict]:
    """Live entries sharing an about with `e` whose title (or text) overlaps it by at least half its words."""
    mine = L._words(e.get("title") or e["text"])
    out = []
    for x in st.entries():
        if x["id"] == e["id"] or x["status"] == "retired" or not set(x.get("about") or []) & set(e.get("about") or []):
            continue
        theirs = L._words(x.get("title") or x["text"])
        if mine and theirs and len(mine & theirs) / len(mine | theirs) >= 0.5:
            out.append(x)
    return out[:5]
