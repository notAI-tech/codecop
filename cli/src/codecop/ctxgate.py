"""The gate's context checks (REDESIGN 2.1, check 2): every item headed for a shown state, and every owner question, is
checked against the facts of context.py before the review reads it. A check acts only on a fact the code states, and
each item it moves names that fact and its `path:line` (`evidence.context`). A fact that is unknown never moves an item.

  size       an item measured at a size the code refuses (an entry point's text cap): too small below the size from
             which its saving matters (set aside), else a fix at a reachable size, which goes to the review
  role       a concurrency item in code that runs once (a migration, a seed, a script): set aside; a loop (loopgate.py),
             a regex or a call in a module that runs in the browser: set aside, nothing asked
  protection a tenancy rule whose tables row-level security already scopes, every one of them but the membership table
             (a unique key of the tenancy column and a user column): set aside
  input      a regex fix whose slow input measured cannot reach the call (every whitespace removed first): not judged;
             one on a setting or a constant every caller passes, whose saving matters only past a setting's size: set aside
  statement  a measured statement that reads none of the tables of the statement at its call site: proposed, not shown

Owner questions (checks.py): only about a fact the context has as unknown (`answered`): a size the code states, a regex
text that is an error's text or a model's output (not the request's text asked about), a race on a flag a partial
unique key guards. A review's own answer is not a fact of the code: the owner may correct it (checks.py asks it as such).
"""

from __future__ import annotations

import re
from pathlib import Path

from . import ctxread

RUNS_ONCE = ("migration", "seed", "script")
CLIENT_KINDS = ("regex", "calls")      # loops: loopgate.py
_AT = re.compile(r"^[^\s:]+:\d+$")


_FAILED: set[str] = set()


def context_of(root, out_dir) -> dict | None:
    if not root or not out_dir or str(out_dir) in _FAILED:
        return None
    try:
        from . import context
        return context.get(root, out_dir)
    except Exception as e:      # noqa: BLE001 -- no context: every fact unknown, nothing moved; said once in errors.log
        _FAILED.add(str(out_dir))
        from . import crashlog
        crashlog.record(Path(out_dir), "context: build", e)
        return None


def _role(ctx: dict | None, file) -> dict | None:
    return (((ctx or {}).get("files") or {}).get(str(file or "")) or {}).get("role")


def runs_in_client(ctx: dict | None, file) -> dict | None:
    r = _role(ctx, file)
    return {"check": "role", **r} if r and r.get("value") == "client" and _AT.match(str(r.get("at") or "")) else None


def loop_cap(root, out_dir, loop: dict | None) -> tuple[int | None, str] | None:
    """(items, words with the line) a loop sees, as the code states it; (None, words) for every row of an unpaged list;
    None when the code does not say. From context.json, or read now for a loop it does not hold."""
    if not root or not loop or not loop.get("file"):
        return None
    ctx = context_of(root, out_dir) if out_dir else None
    held = ((ctx or {}).get("loops") or {}).get(f"{loop['file']}:{loop.get('line')}")
    got = held.get("items") if held is not None else None
    if held is None:        # a loop the context was built without: read now (the sizing readers only)
        from . import context
        got = context.loop_cap(Path(root), loop, deep=False)
    if not got or got.get("reader") == "longrun.input_cap":     # a cap that only answers the question, never a size
        return None
    words = got.get("words") or got.get("reader")
    return got.get("value"), (f"{words}" if str(got.get("at") or "") in str(words) else f"{words} ({got.get('at')})")


def known(ctx: dict | None, key: str, about: str, file: str = "", line: int = 0) -> dict | None:
    """The fact that answers an owner question about `key` of `about`, when the code states it; None when unknown."""
    if not ctx:
        return None
    if key == "text_chars" and about.startswith("entry:"):
        cap = ((ctx.get("entries") or {}).get(about[6:]) or {}).get("text_cap")
        return cap if cap and cap.get("value") else None
    if key == "items":
        if about.startswith("file:") and runs_in_client(ctx, about[5:]):
            return runs_in_client(ctx, about[5:])
        got = ((ctx.get("loops") or {}).get(f"{file}:{line}") or {}).get("items") if file else None
        return got or None
    return None


_USER_COL = re.compile(r"(?:^|_)(?:user|member|person|profile|principal|employee|staff)(?:_?id)?$", re.I)
_RACE = re.compile(r"\brace\b|concurren|at the same time|simultaneous|unlocked|read-then-write|check-then|lost update|two requests", re.I)


def membership(rec: dict, column: str) -> dict | None:
    """The table that says which tenants a user belongs to: a unique key of exactly the tenancy column and a user column.
    It is read by user across tenants on purpose, so a tenancy rule and row-level security by tenant do not apply to it."""
    for k in ((rec or {}).get("uniques") or {}).get("keys") or []:
        cols = [str(c).lower() for c in k.get("columns") or []]
        if column and len(cols) == 2 and column.lower() in cols and not k.get("where") and _AT.match(str(k.get("at") or "")):
            if _USER_COL.search(next(c for c in cols if c != column.lower())):
                return {"value": "membership", "basis": "code", "at": k["at"], "reader": "uniques"}
    return None


def _key_guards(ctx: dict, root, c: dict) -> dict | None:
    """A race the review noticed in a function whose flag column a partial unique key guards (one row per key where the
    flag holds): the database refuses the second writer. The function sets the flag and names the key's columns."""
    if not root or not _RACE.search(f"{c.get('question') or ''} {c.get('saw') or ''}") or not c.get("file"):
        return None
    block = ctxread.block(Path(root), str(c["file"]), int((c.get("lines") or [0])[0] or 0))
    flat = re.sub(r"[_\s]", "", block).lower()
    for t, rec in (ctx.get("tables") or {}).items():
        for k in ((rec.get("uniques") or {}).get("keys") or []):
            flag = re.match(r"^\s*\(?\s*\"?(\w+)\"?\s*(?:=\s*(?:true|1|'t')|IS\s+TRUE)?\s*\)?\s*$", str(k.get("where") or ""), re.I)
            if not flag or not _AT.match(str(k.get("at") or "")):
                continue
            col = flag.group(1).lower().replace("_", "")
            sets = re.search(r"set" + re.escape(col) + r"\(|\." + re.escape(col) + r"=[^=]|[\"']?" + re.escape(col) + r"[\"']?:", flat)
            if sets and all(str(x).lower().replace("_", "") in flat for x in k.get("columns") or []):
                return {"check": "key", "value": {"table": t, "columns": k["columns"], "where": k["where"]}, "basis": "migration",
                        "at": k["at"], "reader": "uniques"}
    return None


def answered(ctx: dict | None, c: dict, f: dict, root=None) -> dict | None:
    """The fact that answers an owner question `c` about finding `f`, when the code (or the review's own line) states it."""
    if not ctx:
        return None
    if f.get("kind") in CLIENT_KINDS and c.get("source") != "noticed" and isinstance(f.get("site"), dict) \
            and runs_in_client(ctx, f["site"].get("file")):
        return runs_in_client(ctx, f["site"].get("file"))
    if c.get("value_key"):
        got = known(ctx, c["value_key"], str(c.get("about") or ""), c.get("file") or "", (c.get("lines") or [0])[0])
        if got or c["value_key"] != "text_chars" or f.get("kind") != "regex" or not root:
            return got
        o = ctxread.text_origin(root, f)       # the text the regex runs on is not the request's text the question asks about
        return {"check": "input", **o} if o and o["value"] in ("error_text", "model_output", "setting") else None
    if c.get("source") == "noticed":
        return _key_guards(ctx, root, c)
    return None


def _moved(f: dict, state: str, reason: str, fact: dict, check: str, **more) -> dict:
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    return {"state": state, "reason": reason, "from": "context", "next_step": "none" if state == "nothing_to_gain" else "read_it_by_hand",
            "evidence": {**(o.get("evidence") or {}), "context": {"check": check, **{k: fact.get(k) for k in ("value", "basis", "at", "reader")}},
                         "was": {"state": o.get("state"), "reason": o.get("reason")}, **more}}


def _tables_of(sql: str) -> set[str]:
    return {m.lower().split(".")[-1].strip('"`') for m in re.findall(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+([\w.\"`]+)", sql or "", re.I)}


def check(f: dict, ctx: dict, sites: dict, root=None) -> tuple[dict, str] | None:
    """(the outcome a fact gives the finding, the check), or None when no fact the code states moves it."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    state, kind = o.get("state"), f.get("kind") or "query"
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    # role: a race in code that runs once
    if kind == "transaction" and state in ("fixed", "blocked") and f.get("harm") in ("correctness", "both"):
        r = _role(ctx, site.get("file"))
        if r and r.get("value") in RUNS_ONCE and _AT.match(str(r.get("at") or "")):
            return _moved(f, "nothing_to_gain", "context.runs_once", r, "role"), "role"
    # role: a regex or a call in a module that runs in the browser works on its own user's input and connection
    if kind in CLIENT_KINDS and state != "nothing_to_gain" and runs_in_client(ctx, site.get("file")):
        return _moved(f, "nothing_to_gain", "context.runs_in_client", runs_in_client(ctx, site.get("file")), "role"), "role"
    # size: measured past the text cap the entry point states
    about = str(ev.get("about") or "")
    measured = ev.get("at_chars")
    cap = known(ctx, "text_chars", about) if about.startswith("entry:") and measured else None
    if cap and _AT.match(str(cap.get("at") or "")) and float(measured) > float(cap["value"]):
        from . import precision
        mf = (ev.get("matters_from") or {}).get("chars") if isinstance(ev.get("matters_from"), dict) else None
        if mf and float(cap["value"]) < float(mf):
            return _moved(f, "nothing_to_gain", "context.size_capped", cap, "size", at_most=cap["value"]), "size"
        if precision.is_possible(o):
            got = _moved(f, "fixed", "verified", cap, "size", at_most=cap["value"])
            got["evidence"].pop("possible", None)
            got["evidence"].update(assumed=False, sized_by="code")
            return got, "size"
    # protection: a tenancy rule whose every table row-level security scopes (the membership table aside)
    proposal = ev.get("proposal") if isinstance(ev.get("proposal"), dict) else {}
    if str(o.get("reason") or "").endswith("tenancy_rule_proposed") and proposal.get("tables") and not proposal.get("breaks"):
        tabs = ctx.get("tables") or {}
        scoped, members = [], []
        for t in proposal["tables"]:
            rec = tabs.get(str(t).lower().split(".")[-1]) or {}
            r = rec.get("rls")
            if r and r["value"].get("enabled") and r["value"].get("policies") and _AT.match(str(r.get("at") or "")):
                scoped.append(r)
            elif membership(rec, str(proposal.get("column") or "")):
                members.append(f"{t} ({membership(rec, str(proposal.get('column') or ''))['at']})")
            else:
                break
        else:
            if scoped:
                return _moved(f, "nothing_to_gain", "context.rls_scoped", scoped[0], "protection", tables=len(scoped),
                              **({"membership": members} if members else {})), "protection"
    # input: the slow text measured cannot reach the call (the code removes every whitespace first)
    if kind == "regex" and root and state in ("fixed", "not_judged", "blocked"):
        got = ctxread.text_origin(root, f)
        if got and got["value"] == "no_whitespace":
            moved = _moved(f, "not_judged", "context.input_unreachable", got, "input")
            for k in ("possible", "question"):
                moved["evidence"].pop(k, None)
            return moved, "input"
        # a setting or a constant every caller passes (an operator's value): sized as a setting (kinds/regex/inputs.py),
        # set aside when its saving matters only past that size; the length question is answered by the code (answered)
        mf = (ev.get("matters_from") or {}).get("chars") if isinstance(ev.get("matters_from"), dict) else None
        mf = mf or (((f.get("regex") or {}).get("input") or {}).get("matters_from_chars"))
        if got and got["value"] == "setting" and mf:
            from .kinds.regex import inputs
            cap = int(inputs.CLASS_CHARS["setting"])
            if cap < float(mf):
                moved = _moved(f, "nothing_to_gain", "context.size_capped", got, "input", at_most=cap)
                for k in ("possible", "question"):
                    moved["evidence"].pop(k, None)
                return moved, "input"
    # statement: the measured statement reads none of the tables of the call site's own statement
    s = sites.get(str(f.get("id") or ""))
    if kind == "query" and s and state in ("fixed", "blocked") and f.get("baseline_sql"):
        # A dynamic identifier says nothing about which table the caller chose.
        # Filter before splitting schema names, as an expression can contain dots.
        names = s.get("tables") or _tables_of(s.get("sql") or "")
        mine = {str(t).lower().split(".")[-1] for t in names if "«" not in str(t)}
        theirs = _tables_of(f["baseline_sql"]) or {str(t).lower().split(".")[-1] for t in f.get("tables") or []}
        if mine and theirs and not (mine & theirs):
            fact = {"value": sorted(mine)[:6], "basis": "code", "at": f"{s.get('file')}:{s.get('line')}", "reader": "inventory"}
            return _moved(f, "not_judged", "context.other_statement", fact, "statement"), "statement"
    return None


def apply(data: dict, root, out_dir) -> dict:
    """The checks on findings.json's findings, in place, before the review; {check: items moved}."""
    ctx = context_of(root, out_dir)
    if not ctx:
        return {}
    import json
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        inv = {}
    sites = {str(s.get("id")): s for s in inv.get("call_sites") or [] if s.get("id")}
    counts: dict[str, int] = {}
    for f in data.get("findings") or []:
        if not isinstance(f, dict):
            continue
        try:
            got = check(f, ctx, sites, root)
        except Exception:       # noqa: BLE001 -- a fact that cannot be read moves nothing
            got = None
        if got is None:
            continue
        f["outcome"], name = got
        if f["outcome"]["state"] == "fixed":
            f["status"] = "verified"
        counts[name] = counts.get(name, 0) + 1
    if counts:
        data["context_checks"] = counts
    return counts
