"""The Long run question: work whose time grows with its input, run under a fixed time limit, that keeps its results only
when it finishes. At the limit the whole run is lost and a retry starts from zero.

Raised (again.candidates) for code the change wrote: a unit of work under a whole-unit limit (kinds/scale/limits.units:
a Celery, RQ, Dramatiq or Airflow task's limit, a Temporal activity's timeout, a queue's redelivery limit, a route's
maxDuration, or a timeout the code puts around a whole job or batch) that the change adds or edits, and that reaches, up
to three calls down, a loop over a set that is not fixed whose body (or a function it calls) does slow work per item: a
network, model, database or subprocess call. Calls are followed by the change's call graph within one language and never
through generic names (`get`, `run`, `select`). A timeout around a call counts only when the called function holds the
loop itself (a whole job), or around `gather(...)` of a batch the function builds. One question a unit.

What is NOT read from names: whether the loop saves each item as it goes. Output verbs are endless (`produce`,
`emit_signal`, `_update_accounts`), so that is the question's answer, never a filter. What is read instead, by default
([prove] long_run_held = true): the loop fills a collection declared before it and read after it, or a field of the
object or of a parameter (not log lines, errors or counters), so its results are held until the loop ends.

The caller's side: a wait with a time limit the change adds for such a unit (a Celery result's `.get(timeout=)` after
`.delay` / `.apply_async`) is asked from the caller: its wait is shorter than the work.
"""

from __future__ import annotations

import ast
import os
import re
import textwrap

from ..kinds.scale import limits as LIM

DEPTH = 3
# real slow work per item: an awaited call, a client, SQL, a subprocess, a model
SLOW = re.compile(
    r"\bawait\s+(?!(?:asyncio\.)?sleep\(|[\w.]*\.(?:a?close|cancel|shutdown|release|disconnect|stop|flush)\()(?:self\.)?[\w.]+\(|\b(?:requests|httpx|aiohttp|urllib\.request|boto3|subprocess)\.|"
    r"\b(?:session|client|http|api|llm|openai|anthropic|litellm|target|provider)\w*\.(?:get|post|put|request|send|stream|\w*create|chat|invoke|generate|complete)\w*\(|"
    r"\.(?:chat|invoke|ainvoke|generate|agenerate|completions?\.create|messages\.create)\(|"
    r"\.(?:execute|executemany|query|QueryContext|ExecContext|QueryRow\w*|Do|scrape|crawl)\(|\bfetch\(|\.objects\.|\bSELECT\b|"
    r"\bExecuteActivity\(|\bhttp\.(?:Get|Post|NewRequest)|\.await\b|"
    r"\.(?:put_object|get_object|upload_file|upload_fileobj|download_file|upload_blob|download_blob|upload_from_string|"
    r"download_as_\w+)\(|\.put\(\s*Body\s*=", re.I)
WHAT = (("a model call", re.compile(r"openai|anthropic|litellm|\bllm|\.chat\(|generate|complet|invoke|messages\.create|embed", re.I)),
        ("a database call", re.compile(r"\.(?:execute|executemany|query|QueryContext|ExecContext|QueryRow\w*)\(|\.objects\.|\bSELECT\b", re.I)),
        ("a subprocess", re.compile(r"subprocess\.", re.I)),
        ("a storage call", re.compile(r"put_object|get_object|upload_|download_|\.put\(\s*Body", re.I)),
        ("a network call", re.compile(r"requests|httpx|aiohttp|urllib|boto3|fetch\(|http|client|session|api|\.Do\(|scrape|crawl", re.I)))
# loops over a reply's parts, config, a fixed range, a received batch of messages: bounded
BOUNDED = re.compile(r"\.split\(|tool_calls|^range\(|\brange\(\s*\d|choices|^(?:self\.)?(?:config|settings|options|override|kwargs|params|headers)\b|"
                     r"\bfields\b|\bcolumns\b|\bparts\b|:= 0;|\bmessages\b|\bMessages\b|\bRecords\b|\bretr|\battempt|\btries\b|backoff|"
                     r"\bpoll|\bsleep\b|\bticks?\b|heartbeat|os\.environ|sys\.argv|\.items\(\)$|\.keys\(\)$", re.I)
RETRY = re.compile(r"retr|attempt|tries|backoff|poll|wait|sleep|tick|heartbeat", re.I)
GENERIC = {"get", "post", "put", "delete", "select", "run", "list", "create", "update", "filter", "all", "save", "close", "open",
           "read", "write", "send", "execute", "call", "handle", "process", "first", "exists", "count", "set", "add", "remove",
           "append", "extend", "copy", "load", "dump", "dumps", "loads", "start", "stop", "init", "setup", "main", "Get", "Set",
           "Close", "Open", "Run", "Do", "String", "Error", "New", "__init__", "__call__", "execute_activity", "gather", "wait_for",
           "timeout", "len", "str", "int", "print", "range", "sorted", "join", "format", "log", "info", "debug", "warning", "error"}
ACC_PY = re.compile(r"\b([a-z_]\w*)\s*(?:\.(?:append|extend|add|update)\(|\[[^\]]+\]\s*=(?!=)|\+=)")
ACC_GO = re.compile(r"\b(\w+)\s*=\s*append\(\s*\1\b|\b(\w+)\[[^\]]+\]\s*=(?!=)")
ACC_TS = re.compile(r"\b(\w+)\.(?:push|set|add)\(|\b(\w+)\[[^\]]+\]\s*=(?!=)")
FIELD_ACC = re.compile(r"\b(\w+)\.(\w+)\s*=\s*append\(\s*\1\.\2\b|\b(?:self|this)\.\w+\.(?:append|extend|push|add)\(|\b(\w+)\.(\w+)\.(?:append|extend|push)\(|"
                       r"\b(\w+)\.(?:add|Add|append|Append|push|Push|extend)\(")
# what a loop collects that is not its results: log lines, errors, counters, a seen-set
NOT_RESULTS = re.compile(r"(?i)messages?|logs?\b|log_|lines|errors?|warnings?|failures?|failed|skipped|seen|visited|stats|counts?|metrics|timings")
EMPTY = re.compile(r"(?::=|=)\s*(?:\[\]|\{\}|set\(\)|list\(\)|dict\(\)|make\(|new\s+(?:Map|Set)|\[\]\w|map\[|defaultdict|Counter\(|Vec::new|HashMap::new|vec!\[)")
GO_LOOP = re.compile(r"\bfor\s+([^{\n]*)\{")
TS_LOOP = re.compile(r"\bfor\s*(?:await\s*)?\(([^)\n]*)\)\s*\{|\b(\w[\w.]*)\.(?:forEach|map)\(\s*(?:async\s*)?\(?[\w,\s{}]*\)?\s*=>\s*\{")
RS_LOOP = re.compile(r"\bfor\s+[\w(),\s&]+\s+in\s+([^{\n]+)\{")


# ---- loops of one function ----------------------------------------------------------------------------------------------

def _fixed_py(it) -> bool:
    if isinstance(it, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Constant, ast.JoinedStr)):
        return True
    if isinstance(it, ast.Name) and (it.id.isupper() or (it.id.startswith("_") and it.id[1:].isupper())):
        return True
    if isinstance(it, ast.Attribute) and it.attr.isupper():
        return True
    if isinstance(it, ast.Call):
        f = it.func
        n = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        if n == "range" and all(isinstance(a, ast.Constant) or (isinstance(a, ast.Name) and (a.id.isupper() or RETRY.search(a.id)))
                                or (isinstance(a, ast.Attribute) and (a.attr.isupper() or RETRY.search(a.attr))) for a in it.args):
            return True
        if n in ("enumerate", "sorted", "reversed", "list", "zip", "tuple", "set") and it.args:
            return _fixed_py(it.args[0])
        if n in ("items", "keys", "values") and isinstance(f, ast.Attribute):
            return _fixed_py(f.value)
    return False


def _py_loops(text: str, first: int) -> list[dict]:
    """[{line, end, over, body}] of a Python function's text whose first line is file line `first`."""
    tree = LIM._parse(textwrap.dedent(text))
    if tree is None:
        return []
    lines = text.splitlines()
    out = []

    def seg(a: int, b: int) -> str:
        return "\n".join(lines[a - 1:b])
    for sub in ast.walk(tree):
        if isinstance(sub, (ast.For, ast.AsyncFor)):
            if _fixed_py(sub.iter):
                continue
            end = getattr(sub, "end_lineno", sub.lineno)
            out.append({"line": first + sub.lineno - 1, "end": first + end - 1, "over": ast.unparse(sub.iter)[:80],
                        "body": seg(sub.body[0].lineno, end), "async": isinstance(sub, ast.AsyncFor)})
        elif isinstance(sub, ast.While):
            cond = ast.unparse(sub.test)
            end = getattr(sub, "end_lineno", sub.lineno)
            body = seg(sub.body[0].lineno, end)
            # a while loop counts only as pagination (a cursor, page, offset or next), never a retry or poll loop
            if RETRY.search(cond) or not re.search(r"cursor|page|offset|next|has_more|continuation|token|batch|chunk", cond + body[:600], re.I):
                continue
            if RETRY.search(body[:300]) and not re.search(r"cursor|page|offset", body[:600], re.I):
                continue
            out.append({"line": first + sub.lineno - 1, "end": first + end - 1, "over": "while " + cond[:60], "body": body})
        elif isinstance(sub, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            gen = sub.generators[0]
            elt = sub.elt if not isinstance(sub, ast.DictComp) else sub.value
            if _fixed_py(gen.iter) or not any(isinstance(x, (ast.Call, ast.Await)) for x in ast.walk(elt)):
                continue
            end = getattr(sub, "end_lineno", sub.lineno)
            out.append({"line": first + sub.lineno - 1, "end": first + end - 1, "over": ast.unparse(gen.iter)[:80], "body": ast.unparse(elt)})
    return out


def _go_fixed(head: str) -> bool:
    h = head.strip()
    if not h:
        return False
    m = re.search(r"range\s+(.+)$", h)
    if m:
        over = m.group(1).strip()
        return bool(re.match(r"^(?:\[\]|map\[|[A-Z]\w*$|\d|\w+\(\)\s*$)", over)) or bool(RETRY.search(over)) or over.startswith("time.Tick")
    if re.search(r"<\s*(?:\d+|[A-Z]\w*)\s*;", h) or RETRY.search(h):
        return True
    return ";" not in h and "range" not in h and not re.search(r"\w+\s*(?:!=|==|<|>)", h)


def _ts_fixed(head: str, over: str | None) -> bool:
    if over is not None:
        return bool(re.match(r"^[A-Z_][A-Z0-9_]*$", over)) or bool(RETRY.search(over))
    m = re.search(r"\b(?:of|in)\s+(.+)$", head)
    if m:
        o = m.group(1).strip()
        return o.startswith("[") or bool(re.match(r"^[A-Z_][A-Z0-9_]*$", o)) or bool(RETRY.search(o)) or o.startswith("Object.keys(")
    return bool(re.search(r"<\s*(?:\d+|[A-Z_]+)\s*;", head)) or bool(RETRY.search(head))


def _brace_loops(text: str, first: int, lang: str) -> list[dict]:
    out = []
    pat = GO_LOOP if lang == "go" else RS_LOOP if lang == "rust" else TS_LOOP
    for lm in pat.finditer(text):
        if lang == "go":
            head = lm.group(1)
            fixed, over = _go_fixed(head), head.strip()
        elif lang == "rust":
            over = lm.group(1).strip()
            fixed = over.startswith("[") or bool(re.match(r"^\d+\s*\.\.=?\s*(?:\d+|[A-Z_]+)$", over)) or bool(RETRY.search(over)) or bool(re.match(r"^[A-Z_]+$", over))
        else:
            head, over_n = lm.group(1) or "", lm.group(2)
            fixed, over = _ts_fixed(head, over_n), (over_n or head)
        if fixed:
            continue
        end = LIM._brace_end(text, lm.end() - 1)
        body = text[lm.end():end]
        if lang == "go" and not lm.group(1).strip() and not re.search(r"cursor|page|offset|next|hasMore|token|batch|chunk", body[:800], re.I):
            continue
        line = first + text[:lm.start()].count("\n")
        out.append({"line": line, "end": line + text[lm.start():end].count("\n"), "over": over[:80], "body": body})
    return out


def loops_of(rd, fn) -> list[dict]:
    key = ("lr-loops", fn.id)
    if key not in rd.memo:
        text = rd.fn_text(fn)
        if len(text) > 60000:
            rd.memo[key] = []
        elif fn.lang == "python":
            rd.memo[key] = _py_loops(text, fn.start)
        elif fn.lang in ("go", "typescript", "rust"):
            rd.memo[key] = _brace_loops(text, fn.start, fn.lang)
        else:
            rd.memo[key] = []
    return rd.memo[key]


def _held(rd, fn, lp: dict) -> str:
    """The collection the loop fills that is declared before it in the function and read after it: the results are held
    in memory until the loop ends. '' when none."""
    ls = rd.lines(fn.file)
    before = "\n".join(ls[fn.start - 1:lp["line"] - 1])
    after = "\n".join(ls[lp["end"]:fn.end])
    head = " ".join(rd.header(fn))
    pat = ACC_PY if fn.lang == "python" else ACC_GO if fn.lang == "go" else ACC_TS
    for m in pat.finditer(lp["body"]):
        n = next((g for g in m.groups() if g), None)
        if not n or n in ("self", "this") or NOT_RESULTS.search(n):
            continue
        if not (re.search(r"\b%s\b[^\n]*" % re.escape(n) + EMPTY.pattern, before) or re.search(r"var\s+%s\s+\[\]" % re.escape(n), before)):
            continue
        if re.search(r"\b%s\b" % re.escape(n), after):
            return n
    # a field of the object or of a parameter filled in the loop (`self.rows.append`, `out.Sources = append(out.Sources`,
    # `sample.add(event)` on a parameter): held by the caller until the loop ends
    for m in FIELD_ACC.finditer(lp["body"]):
        base = m.group(1) or m.group(3) or m.group(5) or "self"
        if NOT_RESULTS.search(m.group(0).split("(")[0]):
            continue
        if base in ("self", "this") or re.search(r"\b%s\b" % re.escape(base), head) or re.search(r"\b%s\b[^\n]*(?::=|=)" % re.escape(base), before):
            return m.group(0).split("(")[0].split("=")[0].strip()[:40]
    return ""


WRITE = re.compile(r"\.(?:update|upsert|delete|updateMany|createMany)\(|\.Exec\w*\(|\bINSERT\b|\bUPDATE\b|\.save\(|put_object|\.put\(|upload|\.write\w*\(|executemany|bulk_|\.create\(|\.Insert\w*\(")


def _choose(rd, hits: list) -> dict:
    """The loop the question cites: one that holds its results first, then one whose slow work reads rather than writes
    (a loop of writes at the end is where the results are saved, not the long work), one the change touches, the nearest."""
    return sorted(hits, key=lambda h: (not h["held"], bool(WRITE.search(h["slow"])), not rd.changed(h["fn"].file, h["loop"]["line"], h["loop"]["end"]),
                                       h["depth"], h["loop"]["line"]))[0]


# ---- the rule ----------------------------------------------------------------------------------------------------------

def _does(text: str) -> str:
    for words, rx in WHAT:
        if rx.search(text):
            return words
    return "an awaited call"


ABSTRACT = re.compile(r"^\s*(?:pass|\.\.\.|raise\s+NotImplementedError(?:\(.*\))?|(?:r|u)?[\"']{3}.*|[\"'].*[\"'])?\s*$")


def _abstract(rd, f) -> bool:
    """A method with no work of its own (pass, ..., raise NotImplementedError, a docstring): its overrides do the work."""
    body = [t for t in rd.body(f) if t.strip() and not t.strip().startswith("#")]
    return f.lang == "python" and len(body) <= 4 and all(ABSTRACT.match(t) for t in body)


def _targets(rd, f, call, by_name: dict | None) -> list:
    """What a call resolves to; a call to a method with no work of its own goes to the methods of that name that do it
    (the subclasses' overrides, at most 4)."""
    got = [g for g in rd.resolve(f, call) if g.lang == f.lang and not getattr(g, "test", False)]
    if by_name is None or f.lang != "python":
        return got
    if not got and str(call[2] or "").strip(".") in ("self", "cls"):
        # `self.x()` with too many `x` to resolve: the one of this file, when it does no work of its own
        got = [g for g in rd.fns(f.file) if g.name == call[1] and (g.abstract or _abstract(rd, g))][:1]
    if got and all(g.abstract or _abstract(rd, g) for g in got):
        more = [g for g in by_name.get((f.lang, call[1]), []) if g.id not in {x.id for x in got} and not _abstract(rd, g) and not g.test]
        if 0 < len(more) <= 6:
            return more
    return got


def _callees(rd, fn, first: int, last: int, by_name: dict | None = None) -> list:
    """The repository functions the calls on lines first..last of `fn` resolve to (not through generic names)."""
    out = []
    for call in fn.calls:
        if call[0] != "c" or not (first <= call[3] <= last) or call[1] in GENERIC or len(call[1] or "") < 3:
            continue
        out += _targets(rd, fn, call, by_name)
    return out


def _slow(rd, fn, lp: dict, by_name: dict | None = None) -> tuple:
    """(the slow work of a loop's body, or of a function it calls one hop down: the matched text, '' when none; the
    callees that do it, which belong to the unit too)."""
    m = SLOW.search(lp["body"])
    if m:
        return lp["body"][max(0, m.start() - 40):m.end() + 40], []
    for t in _callees(rd, fn, lp["line"], lp["end"], by_name)[:8]:
        body = "\n".join(rd.body(t))
        m = SLOW.search(body)
        if m:
            return body[max(0, m.start() - 40):m.end() + 40], [t]
    return "", []


def _roots(rd, by_name: dict, u: dict) -> list:
    lang = LIM.LANG_OF.get(os.path.splitext(u["file"])[1])
    name = u["unit"]
    c = [f for f in by_name.get((lang, name), [])]
    if not c:
        return []
    near = (u.get("at") or u["file"]).split(":")[0]
    same = [f for f in c if f.file == near]
    if same or u.get("here"):
        return same[:1]         # a decorator, a handler, a route: the function of that very file, never one of the same name elsewhere
    d = os.path.dirname(near)
    sib = [f for f in c if os.path.dirname(f.file) == d]
    if name in GENERIC:
        # a generic name (`Run`, an activity registered under another name): only the one function of that name in the
        # limit's own folder
        if len(sib) > 1:       # several: the method of an activities type (`func (a *Activities) Run`)
            sib = [f for f in sib if re.search(r"(?i)activit|worker|job|task", str(getattr(f, "container", "") or ""))]
        return sib if len(sib) == 1 else []
    if sib:
        return sib[:2]
    return c[:3] if len(c) <= 3 else []


def _walk(rd, root, depth: int, held: bool, by_name: dict | None = None) -> list[dict]:
    """The loops reached from `root` (BFS, `depth` calls down): [{fn, loop, path, depth, slow, per_item, held}]; `path`
    the functions from the root to the loop's, `per_item` the callees that do the slow work."""
    hits, seen, todo = [], set(), [(root, 0, [root])]
    while todo:
        f, d, path = todo.pop(0)
        if f.id in seen or len(seen) > 120:
            continue
        seen.add(f.id)
        for lp in loops_of(rd, f):
            if BOUNDED.search(lp["over"].strip()):
                continue
            slow, per = _slow(rd, f, lp, by_name)
            if not slow:
                continue
            h = _held(rd, f, lp)
            if held and not h:
                continue
            hits.append({"fn": f, "loop": lp, "path": path, "depth": d, "slow": slow, "per_item": per, "held": h})
        if d < depth:
            for call in f.calls:
                if call[0] != "c" or call[1] in GENERIC or len(call[1] or "") < 3:
                    continue
                for g in _targets(rd, f, call, by_name):
                    todo.append((g, d + 1, path + [g]))
    return hits


def _changed_fn(rd, f) -> bool:
    return rd.changed(f.file, f.start, f.end)


def _ask(u: dict, root, hit: dict) -> str:
    lim = LIM.dur_words(u.get("seconds"))
    kind = LIM.KIND_WORDS.get(u["kind"], "time limit")
    head = (f"`{root.name}` runs under a {lim} limit ({kind}, {u['file']}:{u['line']})" if lim
            else f"`{root.name}` runs under a time limit ({kind}, {u['file']}:{u['line']})")
    return (f"{head} and keeps its results only when it finishes: at the limit the whole run is lost, and a retry starts from "
            f"zero. {_loop_words(hit)}. Save as it goes, or stop before the limit and keep what is done?")


def _loop_words(hit: dict) -> str:
    """"Its loop over `rows` (a.py:10) makes a network call per item" / "Its paging loop (a.py:10) makes ... per page"."""
    lp, f = hit["loop"], hit["fn"]
    if lp["over"].startswith("while"):
        return f"Its paging loop ({f.file}:{lp['line']}) makes {_does(hit['slow'])} per page"
    over = lp["over"] if len(lp["over"]) <= 50 else lp["over"][:47] + "..."
    return f"Its loop over `{over}` ({f.file}:{lp['line']}) makes {_does(hit['slow'])} per item"


def _caller_ask(wait: dict, root, hit: dict, u: dict) -> str:
    w = LIM.dur_words(wait.get("seconds"))
    own = LIM.dur_words(u.get("seconds"))
    return (f"This waits {'at most ' + w if w else 'with a time limit'} ({wait['where']}) for `{root.name}`"
            + (f", which runs under its own {own} limit" if own else "") + f". {_loop_words(hit)}: when the work takes longer "
            "than the wait, the caller gives up and the result is lost to it. How long can the work take at most, or should the "
            "wait match the work's own limit?")


_WAIT = re.compile(r"\b(\w+)\.(?:get|wait|result)\(\s*(?:timeout\s*=\s*)?([\w.*()+ ]+?)\s*[,)]")
_SENT = r"\b{var}\s*=\s*(?:await\s+)?(?:[\w.]+\.)?(\w+)\.(?:delay|apply_async|s)\("


def raise_(rd, R, held: bool = False) -> None:
    """Long run candidates on the change (again.Raised). `held`: only loops that hold their results in memory until the
    loop ends."""
    if rd.g is None or not rd.src:
        return
    cache = rd.memo.setdefault("lr-limits", {})
    units = LIM.units(rd.root, [p for p in rd.files if p.endswith(".py")], cache)
    rd.notes["long_run_units"] = len(units)
    if not units:
        return
    by_name: dict = {}
    for fn in rd.g[0].fns:
        if not fn.module and not fn.test and not fn.abstract:
            by_name.setdefault((fn.lang, fn.name), []).append(fn)
    # the functions the change touches and their callers up to DEPTH calls up: only a unit among them (or whose limit line
    # the change touches) can reach changed code, so only those are walked
    near: set = set()
    frontier = [f for p in rd.src for f in rd.fns(p) if _changed_fn(rd, f)]
    # a changed override is reached through the method of its name that does no work itself (a base class's)
    frontier += [g for f in list(frontier) if f.lang == "python" for g in rd.g[0].fns if g.name == f.name and g.lang == f.lang and g.id != f.id
                 and not g.module and (g.abstract or _abstract(rd, g))]
    for _ in range(DEPTH + 1):
        nxt = []
        for f in frontier:
            if f.id not in near:
                near.add(f.id)
                nxt += rd.callers(f)
        frontier = nxt
    done: dict = {}         # root function id -> (unit, root, hit): one question a unit
    for u in units:
        for root in _roots(rd, by_name, u):
            if root.id in done or (root.id not in near and not rd.changed(u["file"], u["line"])):
                continue
            code = bool(u.get("code"))
            hits = _walk(rd, root, 0 if code else DEPTH, held, by_name)
            if code and not u.get("batch"):
                # a timeout around a call: a whole job only when the called function holds the loop itself
                hits = [h for h in hits if h["depth"] == 0]
            limit_changed = rd.changed(u["file"], u["line"])
            mine = [h for h in hits if limit_changed or rd.changed(h["fn"].file, h["loop"]["line"], h["loop"]["end"])
                    or any(_changed_fn(rd, f) for f in h["path"] + h["per_item"])]
            if not mine:
                continue
            done[root.id] = (u, root, _choose(rd, mine))
    for u, root, hit in done.values():
        lp, f = hit["loop"], hit["fn"]
        R.add("long_run", root.file, root.start, root, score=6, tier=1, about=f"{root.name}",
              ask=_ask(u, root, hit), evidence=" ".join(hit["slow"].split())[:200],
              run={"unit": root.name, "where": f"{root.file}:{root.start}", "limit_s": u.get("seconds"), "limit_at": f"{u['file']}:{u['line']}",
                   "limit_kind": u["kind"], "loop_at": f"{f.file}:{lp['line']}", "over": lp["over"][:80], "does": _does(hit["slow"]),
                   **({"held": hit["held"]} if hit["held"] else {})})
    # the caller's side: a wait with a time limit, on a changed line, for a unit that holds such a loop
    _callers(rd, R, by_name, units, held, {root.id for _u, root, _h in done.values()})


def _callers(rd, R, by_name: dict, units: list, held: bool, asked: set) -> None:
    lim_of = {}
    for u in units:
        if not u.get("code"):
            lim_of.setdefault(u["unit"], u)
    for p in rd.src:
        if not p.endswith(".py"):
            continue
        for n in rd.added(p):
            t = rd.text(p, n)
            m = _WAIT.search(t)
            if not m or "timeout" not in t:
                continue
            fn = rd.at(p, n)
            if fn is None:
                continue
            body = rd.fn_text(fn)
            sm = re.search(_SENT.format(var=re.escape(m.group(1))), body)
            if not sm:
                continue
            name = sm.group(1)
            u = lim_of.get(name) or {"kind": "", "unit": name, "seconds": None, "file": p, "line": n}
            roots = [r for r in _roots(rd, by_name, {**u, "file": u.get("file") or p}) if r.id not in asked] or \
                [r for r in by_name.get(("python", name), [])[:1] if r.id not in asked]
            for root in roots[:1]:
                hits = _walk(rd, root, DEPTH, held, by_name)
                if not hits:
                    continue
                asked.add(root.id)
                hit = _choose(rd, hits)
                try:
                    secs = LIM.number(m.group(2))
                except Exception:       # noqa: BLE001
                    secs = None
                wait = {"seconds": secs, "where": f"{p}:{n}"}
                R.add("long_run", p, n, fn, score=6, tier=1, about=f"wait:{root.name}", ask=_caller_ask(wait, root, hit, u),
                      evidence=t.strip()[:200],
                      run={"unit": root.name, "where": f"{root.file}:{root.start}", "limit_s": secs, "limit_at": wait["where"],
                           "limit_kind": "wait", "loop_at": f"{hit['fn'].file}:{hit['loop']['line']}",
                           "over": hit["loop"]["over"][:80], "does": _does(hit["slow"]), "caller": True})
