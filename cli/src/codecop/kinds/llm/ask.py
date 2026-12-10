"""The llm kind's agent stage: the model calls static code could not settle, read by an agent, every value checked
against the code (docs/kinds.md "the llm kind", "Agent stage").

Static reading stays the first pass: it finds the requests it can read and judges them. What it cannot settle goes to a
read-only agent, which follows the call path and answers the rule questions with a `file:line` and a short quote for
each value. Static code then re-reads each cited line and checks the quote and the value (`check`); a value whose
citation fails is dropped (as if unknown), never the site. The checked values go through the kind's own rule functions
(`_rules`, `_roomy`), so the same findings, fixes and options come out, marked "read by agent, citations checked".

Work queue (`work`), one question per group (a wrapper or a function):
  - `not_followed`: a call through an agent framework or a host's SDK, or on a model client no reader placed
    (unread.frameworks' calls, each one)
  - `no_request`: a file of a read language that names a model endpoint or a model request body where no reader found a
    request (a URL in a config field, an enum or a repository HTTP helper)
  - on a request the readers found, a value a rule needs that they read as unknown: `model` (configuration, a factory),
    `cap` (a spread or an object built elsewhere), `reply` (handed back to callers no reader tied to it)
Sites of one wrapper or function share one question.

Spending: queue kind `kind_llm` (one unit per question), priced from the run's ledger, asked within the run budget and
in its money order (with the other kinds' questions). Fast tier first (finders/ask.py's rule): a fast answer is kept
when its checked values raise a finding, or when they raise none and it is sure (`high`) with a checked send line; every
other question is asked again of the best tier, nothing of the fast answer reused. Answers are stored per question
(verdicts store, keyed by the files' text and the prompt version) and reused: the same commit and prompt pays nothing.
A free scan (`--no-agent`) asks nothing and, with no stored answer, writes exactly what it wrote before.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import re
from pathlib import Path

PROMPT_VERSION = "llm-ask-2"
FILE = "llm-agent.json"
# `[kinds.llm]` settings of the stage (merged into the kind's DEFAULTS)
SETTINGS = {"agent_on": False,              # on (`--llm-agent`, or true here): a paid scan asks the questions within its budget
            "agent_tier": "opus",           # the tier the questions are asked of (after the fast tier)
            "agent_fast_first": True,       # the fast tier answers first; kept only by `kept` (below)
            "agent_call_usd": 1.0,          # the most one call may spend (est.)
            "agent_sites_per_question": 6,  # sites of one wrapper or function asked together
            "agent_tool_calls_per_site": 6,
            "agent_max_questions": 400,     # questions listed per scan, by priority; the rest counted as not asked
            "agent_parallel": 3}            # calls at the same time
TIERS = {"opus": "best", "sonnet": "balanced", "haiku": "fast"}
REASON_WORDS = {"not_followed": "a call through a framework or an unplaced client", "no_request": "a model endpoint with no request read",
                "model": "the model", "cap": "the output limit", "reply": "where the reply goes"}
PRIORITY = {"reply": 0, "cap": 1, "model": 2, "not_followed": 3, "no_request": 4}

# Nullable wherever the prompt allows "null for a value you could not find": the code checks every value (check), so a
# stricter schema only makes the agent CLI retry the whole answer (error_max_structured_output_retries) and lose the batch
S = {"type": ["string", "null"]}
V = {"type": ["object", "null"], "properties": {"value": {}, "at": S, "quote": S}}
SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"},
    "sites": {"type": "array", "items": {"type": "object", "properties": {
        "site": {"type": "string"}, "is_request": {"type": "boolean"}, "why_not": S,
        "sure": {"type": ["string", "null"], "enum": ["high", "medium", "low", None]},
        "send": V, "provider": V, "model": {"type": ["object", "null"], "properties": {
            "value": S, "chosen_at_run_time": {"type": ["boolean", "null"]}, "how": S, "at": S, "quote": S}},
        "max_output_tokens": V, "thinking": V, "stream": V, "stop_check": V, "structured_output": V, "cache_marker": V,
        "person_waits": V,
        "system_prompt": {"type": ["object", "null"], "properties": {"from": S, "to": S}},
        "consumers": {"type": ["array", "null"], "items": {"type": "object", "properties": {
            "use": {"type": "string", "enum": ["json_parse", "shown", "stored", "passed_to_code", "returned", "unused"]},
            "on_error": {"type": ["string", "null"], "enum": ["raises", "default", "none", "n/a", None]},
            "at": S, "quote": S}}}},
        "required": ["site", "is_request"]}}}, "required": ["id", "sites"]}}}, "required": ["answers"]}

# What a cited line must show for each value (the quote is checked first: it must be on the cited line or the next two)
# why the reply stopped, as the readers spell it in any of their languages (not inside a longer name: `isUserStopReason`)
FINISH = re.compile(r"(?<![A-Za-z])(?:finish_reason|stop_reason|finishReason|stopReason|FinishReason|StopReason|done_reason|"
                    r"incomplete_details|IncompleteDetails|incompleteDetails)|status\s*[!=]==?\s*['\"]incomplete|['\"]incomplete['\"]|"
                    r"MAX_TOKENS|FinishReasonMaxTokens|['\"]length['\"]")
PARSE = re.compile(r"(?i)json\.loads?|JSON\.parse|Unmarshal|from_str|from_slice|from_value|readValue|readTree|decodeFromString|"
                   r"model_validate_json|parse_raw|parse_obj|json5?\.|\bloads\(|Json\w*\(|parse\w*\(|\.json\(\)")
# a parse of one stream line or of the whole response body (the envelope), not of the reply's text (jsontext's reading)
STREAM_LINE = re.compile(r"(?i)parse\w*\(\s*(?:line|chunk|event|evt|part|l|raw_?line|data)\s*\)|loads\(\s*(?:line|chunk|event|l|data)\s*\)|"
                         r"\b(?:res|resp|response|r|http_?response|raw_?response)\.json\(\s*\)|"
                         r"(?:loads|parse|decode|Unmarshal|from_slice|from_str|from_reader|fromJson|readValue)\w*\(\s*&?\w*(?:response|resp|body|bytes|Body)(?:\.string\(\))?\s*[,)]|"
                         # a chained `.json()` that continues the request (`.send().await?.json()`, a line of its own
                         # after `.send()` / `.error_for_status()?`): the HTTP response's body, decoded whole
                         r"^\s*\.json(?:::<[^>]*>)?\(\s*\)|\.send\(\)[^;\n]*\.json(?:::<[^>]*>)?\(\s*\)|"
                         # a typed decode into the provider's envelope or stream event (Kotlin, Java, Rust, Go)
                         r"(?:decodeFromString|fromJson|readValue|from_str|from_slice)\s*(?:<|::<)?\s*\w*(?:Chunk|Event|Response|Result|Completion|Delta)\w*\s*>?")
# a parse whose argument is a stream frame or the HTTP body read whole: `serde_json::from_str::<Value>(&data)`,
# `from_str(line)`, `JSONObject(response)`, `json.loads(body)`; and a parse handed a schema, which validates what it reads
FRAME_ARG = re.compile(r"(?i)(?:loads|parse\w*|decode\w*|unmarshal|from_str|from_slice|from_reader|fromjson|readvalue|readtree|"
                       r"jsonobject|parsestring|parsetojsonelement)\s*(?:::<.*?>|<[^>()]*>)?\(\s*[&*]?(?:\w+\.)?"
                       r"(?:line|chunk|event|evt|frame|data|raw_?line|body|response|resp|bytes|http_?body)\w{0,12}\b(?:\.\w+\(\))*\s*[,)]")
SCHEMA_PARSE = re.compile(r"(?i)\b(?:parse|validate|decode)\w*\([^()\n]*\bschema\w*\b")
# a reply said unused: the cited line takes only the response's metadata (token usage, status, headers), not its text
USAGE_ONLY = re.compile(r"(?i)(?:\[\s*['\"]|\.)(?:usage|usage_?metadata|usageMetadata|status_?code|status|headers|response_metadata)\b")
CACHE = re.compile(r"(?i)cache_?control|cacheControl|cache_?point|cachePoint|prompt_?cache|ephemeral")
THINK = re.compile(r"(?i)think|reason|effort|budget")
CAP = re.compile(r"(?i)max|token|limit|length|predict|num_?ctx|output")
CALL = re.compile(r"[\w)\]>]\s*[(!{]|\.\w+\s*\(|\bawait\b|\bgo\b")


# a graph's run: `<x>.invoke|ainvoke|stream|astream(...)` on a name the file builds with `.compile(...)` (a LangGraph
# StateGraph / Graph / MessageGraph) or `Pregel(...)`, or annotates as a compiled graph. Its nodes send the model requests.
GRAPH_RUN = re.compile(r"\b([A-Za-z_$][\w$]*)\s*(?:\??\.)\s*(?:a?invoke|a?stream(?:_events|Events)?|a?batch)\s*\(")


def graph_run(ls: list[str], line: int) -> bool:
    """The line (1-based) runs a graph built in its file, not a model: the receiver is assigned from `<builder>.compile(`,
    `Pregel(`, or declared as a CompiledStateGraph / CompiledGraph / Pregel."""
    if not 1 <= line <= len(ls):
        return False
    m = GRAPH_RUN.search(ls[line - 1])
    if not m:
        return False
    name = re.escape(m.group(1))
    built = re.compile(rf"(?:\b(?:self|this)\.)?\b{name}\b\s*(?::\s*[\w.\[\], ]+)?\s*=\s*(?:await\s+)?[\w.()\[\]]*?\.compile\s*\(|"
                       rf"\b{name}\b\s*=\s*(?:new\s+)?Pregel\s*\(|\b{name}\b\s*:\s*(?:Compiled(?:State)?Graph|Pregel)\b")
    return any(built.search(x) for x in ls)


COMMENT = re.compile(r"\s*(#|//|/\*|\*|--|\"\"\"|\'\'\'|<!--)")
# a route the application serves (`@app.post("/v1/chat/completions")`, `router.post(...)`): not a request it sends
ROUTE = re.compile(r"@\w[\w.]*\.(?:post|get|route|api_route)\s*\(|\b(?:app|router|server|r)\.(?:post|get|all|route|handle)\w*\s*\(|"
                   r"@(?:Post|Get|Request)Mapping|\.path\s*==|path\s*===?")


# --- the work queue ---------------------------------------------------------------------------------------------------

def _lines(root: Path, f: str, cache: dict) -> list[str]:
    if f not in cache:
        try:
            cache[f] = (Path(root) / f).read_text(errors="replace").split("\n")
        except (OSError, ValueError):
            cache[f] = []
    return cache[f]


def _function_at(lines: list[str], line: int) -> tuple[str, int]:
    """(name, start line) of the function a line sits in, read back to the nearest function start; ('', 0) at module level."""
    from . import FN_START
    for i in range(min(line, len(lines)) - 1, -1, -1):
        if FN_START.match(lines[i]):
            m = re.search(r"(?:def|fn|func|function|fun)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)|([A-Za-z_]\w*)\s*=\s*(?:async\s*)?\(", lines[i])
            return ((m.group(1) or m.group(2)) if m else "", i + 1)
    return "", 0


def _not_followed(root: Path, files: list[str], sites: list[dict]) -> list[dict]:
    """Every call unread.frameworks counts (a framework's run call, a call on an unplaced client, a raw call to a model
    API it did not read), one entry each from its queue: {file, line, library, why}."""
    from . import unread
    queue: list = []
    unread.frameworks(Path(root), files, sites, queue)
    return [{"file": q["file"], "line": q["line"], "library": q.get("library") or "", "why": q.get("reason") or ""} for q in queue]


def _no_request(root: Path, files: list[str], sites: list[dict]) -> list[dict]:
    """Files of a read language that name a model endpoint, or a JSON body with messages and an output cap, where no
    reader found a request: {file, line, library}. The line is the first such mention."""
    from . import unread
    from ...discover.base import is_test_path
    have = {s.get("file") for s in sites if s.get("api") != "prompt"}
    out = []
    for rel in files:
        lang = unread.lang_of(rel)
        if lang not in unread.READ or rel in have or is_test_path(rel) or unread.SKIP_DIR.search(rel):
            continue
        try:
            p = Path(root) / rel
            if p.stat().st_size > unread.MAX_BYTES:
                continue
            text = p.read_text(errors="replace")
        except OSError:
            continue
        provider = bool(unread.PROVIDER.search(text))
        at = 0
        for i, ln in enumerate(text.split("\n"), 1):
            m = unread.ENDPOINT.search(ln) or (unread.SHARED_PATH.search(ln) if provider else None)
            if m is None or COMMENT.match(ln) or ROUTE.search(ln) or not re.search(r"[\"'`]", ln[:m.start() + 1]):
                continue
            at = i       # in a string on a line of code: not a comment, a doc line or a route the app serves
            break
        if not at and all(rx.search(text) for rx in unread.BODY):
            at = text.count("\n", 0, unread.BODY[0].search(text).start()) + 1
        if at:
            out.append({"file": rel, "line": at, "library": "HTTP"})
    return out


def _tied(sites: list[dict]) -> set:
    return {((s.get("via") or {}).get("file"), (s.get("via") or {}).get("line")) for s in sites if s.get("via")}


def unknowns(s: dict, st: dict, tied: set) -> list[str]:
    """The values a rule needs that the readers read as unknown at a request they found (what the agent is asked)."""
    if s.get("api") == "prompt" or s.get("output"):
        return []
    out = []
    u = s.get("usage") or {}
    if u.get("returns_reply") and not u.get("finish_checked") and (s.get("file"), s.get("line")) not in tied and not s.get("via"):
        out.append("reply")         # handed back, and no caller was tied to it: what a cut reply does there is not known
    code = str(s.get("code") or s.get("text") or "")
    if not s.get("cap_key") and (re.search(r"\*\*\w|\.\.\.\s*\w", code)
                                 or not s.get("parts") and re.search(r"\.\w+\s*\(\s*(?:ctx\s*,\s*)?&?\w+\s*\)", code)):
        out.append("cap")           # the request is a spread or an object built elsewhere: its limit was not read
    cache = s.get("cache") or {}
    cap = s.get("cap")
    if not s.get("model") and not s.get("thinking_off") and (isinstance(cap, int) and cap <= int(st["reasoning_cap_tokens"])
                                                            or (s.get("provider") in ("anthropic", "unknown", "", None)
                                                                and int(cache.get("prefix_tokens") or 0) >= 512 and not s.get("cache_control"))):
        out.append("model")         # a rule turns on the model (reasoning cap, Anthropic cache minimum) and none is read
    return out


def _fingerprint(root: Path, rows: list[dict], cache: dict) -> str:
    """What a question's answer depends on: each file's text and the place asked about."""
    h = hashlib.sha256()
    for f in sorted({r["file"] for r in rows}):
        h.update(f.encode())
        h.update("\n".join(_lines(root, f, cache)).encode("utf-8", "replace"))
    for r in rows:
        h.update(f"{r['file']}:{r['line']}:{','.join(r['why'])}".encode())
    return h.hexdigest()[:24]


def work(root: Path, sites: list[dict], st: dict, files: list[str] | None = None, set_aside=None) -> list[dict]:
    """The questions: [{id, key_text, reasons, sites: [{ref, file, line, function, code, why, known, site_id, new}]}], one per
    wrapper or function, at most `agent_sites_per_question` sites each, in priority order (values a rule waits for on a
    request read, then calls not followed, then endpoints with no request), at most `agent_max_questions` (the rest are
    returned with `over: True`, counted as not asked)."""
    from ...discover import list_files
    root = Path(root)
    cache: dict = {}
    tied = _tied(sites)
    rows = []
    for s in sites:
        if set_aside is not None and set_aside(s, root):
            continue
        why = unknowns(s, st, tied)
        if why:
            rows.append({"file": s["file"], "line": int(s["line"]), "function": s.get("function") or "", "why": why, "site_id": s.get("id"),
                         "known": {k: s.get(k) for k in ("provider", "model", "cap", "cap_key", "how", "api") if s.get(k) not in (None, "", [])},
                         "group": (s.get("file"), s.get("function") or s.get("symbol") or f"L{s['line']}"), "new": False})
    files = list_files(root) if files is None else files
    nf = _not_followed(root, files, sites)
    in_nf = {e["file"] for e in nf}
    for kind, got in (("not_followed", nf), ("no_request", [e for e in _no_request(root, files, sites) if e["file"] not in in_nf])):
        for e in got:
            fn, start = _function_at(_lines(root, e["file"], cache), e["line"])
            if set_aside is not None and set_aside({"file": e["file"], "function": fn or None}, root):
                continue
            rows.append({"file": e["file"], "line": e["line"], "function": fn, "why": [kind], "library": e["library"], "new": True,
                         "group": (e["file"], fn or f"L{start or e['line']}")})
    for r in rows:
        r["code"] = (_lines(root, r["file"], cache)[r["line"] - 1] if 0 < r["line"] <= len(_lines(root, r["file"], cache)) else "").strip()[:200]
    groups: dict = {}
    for r in sorted(rows, key=lambda r: (min(PRIORITY[w] for w in r["why"]), r["file"], r["line"])):
        g = groups.setdefault(r["group"], [])
        g.append(r)
    per = max(int(st["agent_sites_per_question"]), 1)
    out = []
    for (f, fn), members in groups.items():
        for i in range(0, len(members), per):
            part = members[i:i + per]
            for j, r in enumerate(part, 1):
                r["ref"] = f"S{j}"
            fp = _fingerprint(root, part, cache)
            out.append({"id": f"llm-ask-{fp[:12]}", "key_text": fp, "file": f, "function": fn if not str(fn).startswith("L") else "",
                        "reasons": sorted({w for r in part for w in r["why"]}, key=lambda w: PRIORITY[w]),
                        "sites": [{k: v for k, v in r.items() if k != "group"} for r in part]})
    out.sort(key=lambda q: (min(PRIORITY[w] for w in q["reasons"]), -len(q["sites"]), q["file"]))
    cap = int(st["agent_max_questions"])
    for i, q in enumerate(out):
        q["over"] = bool(cap) and i >= cap
    return out


# --- the question -----------------------------------------------------------------------------------------------------

def prompt(questions: list[dict], st: dict) -> str:
    from ...rank import load_prompt
    rows = []
    for q in questions:
        rows.append(f"### Question {q['id']}" + (f" (function `{q['function']}` in `{q['file']}`)" if q.get("function") else f" (`{q['file']}`)"))
        for s in q["sites"]:
            known = ", ".join(f"{k} {v}" for k, v in (s.get("known") or {}).items())
            ask = "; ".join(REASON_WORDS[w] for w in s["why"])
            rows.append(f"- {s['ref']}: `{s['file']}:{s['line']}`" + (f" in `{s['function']}`" if s.get("function") else "")
                        + f"\n  code: `{s.get('code', '')[:180]}`\n  not settled: {ask}" + (f" ({s['library']})" if s.get("library") else "")
                        + (f"\n  already read: {known}" if known else ""))
    n = sum(len(q["sites"]) for q in questions)
    return load_prompt("llm_ask").replace("{tool_calls}", str(int(st["agent_tool_calls_per_site"]) * n + 4)).replace("{questions}", "\n".join(rows))


# --- the check ----------------------------------------------------------------------------------------------------------

def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip().strip("`").strip()


def _cite(root: Path, v, cache: dict, window: int = 2) -> tuple[str, int, str] | None:
    """(file, line, the cited lines' text) when `v.at` is `path:line` inside the repository and `v.quote` is on that line or
    the next `window` lines (whitespace ignored); else None."""
    if not isinstance(v, dict):
        return None
    m = re.match(r"^\s*([^\s:]+):(\d+)", str(v.get("at") or ""))
    if not m:
        return None
    f, n = m.group(1).lstrip("./"), int(m.group(2))
    try:
        p = (Path(root) / f).resolve()
        if Path(root).resolve() not in p.parents:
            return None
    except (OSError, ValueError):
        return None
    lines = _lines(root, f, cache)
    if not 1 <= n <= len(lines):
        return None
    text = "\n".join(lines[n - 1:n + window])
    q = _norm(v.get("quote"))
    if len(q) < 3 or q not in _norm(text):
        return None
    return f, n, text


def _region(root: Path, f: str, line: int, cache: dict, after: int = 80) -> str:
    """The text of the function a line is in (from its start, at most `after` lines past the line)."""
    lines = _lines(root, f, cache)
    _, start = _function_at(lines, line)
    return "\n".join(lines[max(start or line - 30, 1) - 1:min(line + after, len(lines))])


def _operand(t: str, n: int) -> bool:
    """Every place the cited lines write `n` is one operand of a sum or product (`(opts.maxTokens ?? 1024) + RESERVE`): the
    limit the request sends is computed from more than this number, so `n` is not it."""
    num = r"[_,']?".join(str(n))
    at = list(re.finditer(rf"(?<![\w.]){num}(?![\w.])", t))
    op = re.compile(r"^\s*\)*\s*(?:[-+*/]|//)\s*[\w($]")
    before = re.compile(r"[\w)\]]\s*(?:[-+*/]|//)\s*\(*\s*$")
    return bool(at) and all(op.match(t[m.end():]) or before.search(t[:m.start()]) for m in at)


def _overridden(root: Path, v: dict, n: int, cache: dict) -> bool:
    """The cited cap is a parameter's default (`max_tokens: int = 1024` in a function's signature) and every call of that
    function in the repository passes the parameter by name: the default never reaches a request."""
    from . import remedies as RM, timeouts as TO
    c = _cite(root, v, cache)
    if c is None:
        return False
    f, line = c[0], c[1]
    lines = _lines(root, f, cache)
    m = re.search(rf"\b(\w+)\s*(?::\s*[\w\[\]|. ]+)?=\s*{n}\b", lines[line - 1] if 0 < line <= len(lines) else "")
    lang = {"py": "python", "ts": "typescript", "tsx": "typescript", "js": "typescript", "mjs": "typescript"}.get(f.rsplit(".", 1)[-1], "")
    if not m or not lang:
        return False
    fn = TO._func(lines, line - 1, lang)
    if not fn or fn[2] in ("", "__init__", "constructor") or len(fn[2]) < 4:
        return False
    head = "\n".join(lines[fn[0]:line])
    if re.search(r"\)\s*(?:->[^:\n]*)?:\s*$|\)\s*(?::[^{\n]*)?\{\s*$", "\n".join(lines[fn[0]:line - 1]), re.M):
        return False        # the signature closed before the cited line: a variable in the body, not a default
    _ = head
    from ...discover import list_files
    exts = (".py",) if lang == "python" else (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx")
    files = [x for x in list_files(Path(root)) if x.endswith(exts) and not TO.TESTISH.search(x)]
    calls = [(g, k) for g, k in RM._callers(root, files, fn[2], lang, 20) if not (g == f and fn[0] <= k <= fn[1])]
    if not calls:
        return False
    key = re.compile(rf"\b{re.escape(m.group(1))}\s*[=:]")
    return all(key.search(TO._span(RM._lines(root, g), k, 20)) for g, k in calls)


def _digits(v) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*([\d_,]+)\s*", str(v or ""))
    return int(re.sub(r"[_,]", "", m.group(1))) if m else None


def check(root: Path, a: dict, cache: dict | None = None) -> dict:
    """One site's answer, checked against the code: {values: {name: value}, cites: [{what, at, quote}], dropped: [{what,
    why}], is_request}. A value is kept only when its citation holds (the quote on the cited line) and the line shows the
    value (the cap's number, a stop-reason word in a condition, a parse call, ...). A value said to be absent (no stop
    check, no structured output, no cache marker) is kept only when the send's function holds no such word."""
    from . import jsontext as J, prompt as P
    from .jsontext import asks_structure
    cache = {} if cache is None else cache
    vals, cites, dropped = {}, [], []

    def keep(what, v, value, ok_text):
        c = _cite(root, v, cache)
        if c is None:
            dropped.append({"what": what, "why": "citation not found"})
            return False
        if not ok_text(c[2]):
            dropped.append({"what": what, "why": "the cited line does not show it"})
            return False
        vals[what] = value
        cites.append({"what": what, "at": f"{c[0]}:{c[1]}", "quote": _norm(v.get("quote"))[:160]})
        return True
    send = a.get("send") if isinstance(a.get("send"), dict) else None
    if not a.get("is_request") or not send:
        return {"values": vals, "cites": cites, "dropped": dropped, "is_request": False}
    if not keep("send", send, True, lambda t: bool(CALL.search(t))):
        return {"values": vals, "cites": cites, "dropped": dropped, "is_request": True}
    sf, sl = _cite(root, send, cache)[:2]
    if graph_run(_lines(root, sf, cache), sl):
        # a graph's run (LangGraph `app.ainvoke(state)`): its nodes send the requests, the run itself is none
        dropped.append({"what": "send", "why": "a graph run, not a request"})
        return {"values": {}, "cites": [], "dropped": dropped, "is_request": False}
    vals["send_at"] = (sf, sl)
    around = _region(root, sf, sl, cache)
    near = "\n".join(_lines(root, sf, cache)[max(sl - 27, 0):sl + 12])
    p = a.get("provider") or {}
    if isinstance(p, dict) and isinstance(p.get("value"), str) and p["value"].strip():
        name = p["value"].strip().lower()
        prov = "anthropic" if "anthropic" in name or "claude" in name else "gemini" if "gemini" in name or "google" in name else \
            "openai" if "openai" in name else name[:24]
        keep("provider", p, prov, lambda t: bool(re.search(r"(?i)" + re.escape(name.split()[0][:12]), t)) or prov in t.lower())
    m = a.get("model") or {}
    if isinstance(m, dict) and (m.get("value") or m.get("chosen_at_run_time")):
        if m.get("chosen_at_run_time"):
            keep("model_how", m, str(m.get("how") or "chosen at run time")[:160], lambda t: True)
        else:
            keep("model", m, str(m["value"]).strip()[:100], lambda t: str(m["value"]).strip() in t)
    c = a.get("max_output_tokens") or {}
    n = _digits(c.get("value")) if isinstance(c, dict) else None
    unset = re.compile(r"(?i)\bnone\b|\bnot\b|\bno\b|\bonly (when|if)\b|\bunset\b|\bnull\b|\bomitted\b|\bif the user\b|extra")
    if n is None and isinstance(c, dict) and isinstance(c.get("value"), str) and c["value"].strip() and not unset.search(c["value"]):
        keep("cap_set", c, True, lambda t: bool(CAP.search(t)))      # a limit the code sends, its number from a setting
    if n is not None:
        keep("cap", c, n, lambda t: (re.search(r"(?<![\w.])" + r"[_,']?".join(str(n)) + r"(?![\w.])", t) is not None and bool(CAP.search(t)) or
                                     bool(re.search(rf"(?<![\w.]){n}(?![\w.])", t)) and bool(CAP.search(t))) and not _operand(t, n))
        if "cap" in vals and _overridden(root, c, n, cache):
            vals.pop("cap")
            cites[:] = [x for x in cites if x["what"] != "cap"]
            dropped.append({"what": "cap", "why": "a parameter's default that every caller overrides"})
    th = a.get("thinking") or {}
    if isinstance(th, dict) and th.get("value") not in (None, False, "", "off", "none"):
        keep("thinking", th, str(th.get("value"))[:60], lambda t: bool(THINK.search(t)))
    elif isinstance(th, dict) and th.get("value") in ("off", "none", False) and th.get("at"):
        keep("thinking_off", th, True, lambda t: bool(THINK.search(t)))
    stv = a.get("stream") or {}
    if isinstance(stv, dict) and stv.get("value") is True:
        keep("stream", stv, True, lambda t: bool(re.search(r"(?i)stream", t)))

    def absent(what, v, rx, region):
        """A value said to be absent (false): kept when the region the send sits in has no such word; with a citation,
        that citation must hold and show the word (then it is present, not absent)."""
        if not isinstance(v, dict) or v.get("value") is not False:
            return
        if rx.search(region):
            dropped.append({"what": what, "why": "said absent, but the send's code names it"})
            return
        vals[what] = False
    sc = a.get("stop_check") or {}
    if isinstance(sc, dict) and sc.get("value") is True:
        keep("stop_check", sc, True, lambda t: P.finish_checked(t, FINISH))
    so = a.get("structured_output") or {}
    if isinstance(so, dict) and so.get("value") is True:
        keep("structured", so, True, lambda t: any(asks_structure(t.split("\n"), i) for i in range(len(t.split("\n")))))
    if isinstance(so, dict) and so.get("value") is False:
        ls = near.split("\n")
        if any(asks_structure(ls, i) for i in range(len(ls))):
            dropped.append({"what": "structured", "why": "said absent, but the send's code names it"})
        else:
            vals["structured"] = False
    cm = a.get("cache_marker") or {}
    if isinstance(cm, dict) and cm.get("value") is True:
        keep("cache_control", cm, True, lambda t: bool(CACHE.search(t)))
    absent("cache_control", cm, CACHE, around)
    pw = a.get("person_waits") or {}
    if isinstance(pw, dict) and isinstance(pw.get("value"), bool) and pw.get("at"):
        keep("person_waits", pw, pw["value"], lambda t: True)
    uses = []
    for u in a.get("consumers") or []:
        if not isinstance(u, dict) or u.get("use") not in ("json_parse", "shown", "stored", "passed_to_code", "returned", "unused"):
            continue
        ok = (lambda t: bool(PARSE.search(t)) and not STREAM_LINE.search(t) and not J.NOT_REPLY.search(t) and not J.TOOL_ARGS.search(t)
              and not FRAME_ARG.search(t) and not SCHEMA_PARSE.search(t)
              and not (J.RAW_BODY.search(t) and not J.REPLY_PATH.search(t))) if u["use"] == "json_parse" else \
            (lambda t: bool(USAGE_ONLY.search(t))) if u["use"] == "unused" else (lambda t: True)
        before = len(vals)
        if keep(f"consumer:{u['use']}", u, True, ok):
            uf, ul = _cite(root, u, cache)[:2]
            use, structured = u["use"], False
            if use == "json_parse":
                # the parse's own function forces a tool or asks for a schema, or reads a tool call's arguments: the text
                # parsed is structured output, not free text (no json_from_text). It is still a parse: a reply cut at the
                # limit fails it, so what a cut does is read from it (not "used as complete")
                reg = _region(root, uf, ul, cache, 5)
                rl = reg.split("\n")
                if J.TOOL_ARGS.search(reg) or any(asks_structure(rl, i) for i in range(len(rl))):
                    structured = True
                    dropped.append({"what": "consumer:json_parse", "why": "the parse reads structured output (a forced tool or a schema)"})
            uses.append({"use": use, "on_error": u.get("on_error") or "n/a", "file": uf, "line": ul, **({"structured": True} if structured else {})})
            vals.pop(f"consumer:{u['use']}", None)
        _ = before
    if uses:
        vals["consumers"] = uses
    # the stop check said absent: nowhere on the send's function or a cited consumer's
    if isinstance(sc, dict) and sc.get("value") is False:
        regions = [around] + [_region(root, u["file"], u["line"], cache, 40) for u in uses]
        if any(P.finish_checked(r, FINISH) for r in regions):
            dropped.append({"what": "stop_check", "why": "said absent, but a stop reason is read on the reply's path"})
        else:
            vals["stop_check"] = False
    sp = a.get("system_prompt") or {}
    if isinstance(sp, dict):
        m1, m2 = re.match(r"^\s*([^\s:]+):(\d+)", str(sp.get("from") or "")), re.match(r"^\s*([^\s:]+):(\d+)", str(sp.get("to") or ""))
        if m1 and m2 and m1.group(1) == m2.group(1) and 0 <= int(m2.group(2)) - int(m1.group(2)) <= 400:
            ls = _lines(root, m1.group(1).lstrip("./"), cache)
            if 1 <= int(m1.group(2)) <= int(m2.group(2)) <= len(ls):
                vals["system_prompt"] = "\n".join(ls[int(m1.group(2)) - 1:int(m2.group(2))])
                cites.append({"what": "system_prompt", "at": f"{m1.group(1)}:{m1.group(2)}-{m2.group(2)}", "quote": ""})
    return {"values": vals, "cites": cites, "dropped": dropped, "is_request": True}


# --- the checked values through the kind's rules ------------------------------------------------------------------------

def site_of(q_site: dict, checked: dict, static: dict | None, st: dict) -> dict | None:
    """A site in the readers' shape from the checked values: on a request the readers found, only what they read as
    unknown is filled (and a checked stop check is added); a new request is built from the checked values alone. None
    when nothing to judge (no checked send line on a new site)."""
    from . import unread
    from . import prompt as P
    v = checked.get("values") or {}
    if static is None and "send_at" not in v:
        return None
    s = dict(static or {})
    if static is None:
        f, n = v["send_at"]
        s.update({"file": f, "line": n, "end_line": n, "function": q_site.get("function") or "", "symbol": q_site.get("function") or "",
                  "language": {"typescript": "typescript"}.get(unread.lang_of(f), unread.lang_of(f)), "api": "", "how": "agent",
                  "provider": v.get("provider") or "unknown", "model": v.get("model") or "", "cap": v.get("cap"),
                  "cap_key": "max_tokens" if isinstance(v.get("cap"), int) or v.get("cap_set") else "", "structured": ["response_format"] if v.get("structured") else [],
                  "stream": bool(v.get("stream")), "thinking": [str(v["thinking"])] if v.get("thinking") else [],
                  "thinking_off": bool(v.get("thinking_off")), "cache_control": bool(v.get("cache_control")), "usage": {}, "need": None,
                  "code": q_site.get("code") or ""})
        sp = v.get("system_prompt")
        s["cache"] = P.measure([P.Message("system", P.lit(sp))], float(st["chars_per_token"]), float(st["wide_chars_per_token"])) if sp else {}
    else:
        if not s.get("model") and v.get("model"):
            s["model"] = v["model"]
        if s.get("cap") is None and isinstance(v.get("cap"), int):
            s["cap"], s["cap_key"] = v["cap"], s.get("cap_key") or "max_tokens"
        elif not s.get("cap_key") and v.get("cap_set"):
            s["cap_key"] = "max_tokens"
        if v.get("stream"):
            s["stream"] = True
        if (s.get("provider") in ("unknown", "", None)) and v.get("provider"):
            s["provider"] = v["provider"]
        for k in ("thinking", "structured"):
            if not s.get(k) and v.get(k):
                s[k] = [str(v[k])] if k == "thinking" else ["response_format"]
        if v.get("cache_control"):
            s["cache_control"] = True
    # the wire the checked provider speaks, for the fixes' snippets (a raw request the reader took for another wire)
    api = {"anthropic": "anthropic", "gemini": "gemini"}.get(v.get("provider") or "")
    if api and (static is None or s.get("how") == "http") and s.get("api") != api:
        s["api"], s["provider"] = api, v["provider"]
    u = dict(s.get("usage") or {})
    if v.get("stop_check") is True:
        u["finish_checked"] = True
    uses = v.get("consumers") or []
    follow = static is None or "reply" in (q_site.get("why") or [])
    if uses and follow:
        js = next((x for x in uses if x["use"] == "json_parse"), None)
        free = next((x for x in uses if x["use"] == "json_parse" and not x.get("structured")), None)
        # handed on to a caller the agent did not follow: that caller's code decides, as the readers' returns_reply
        u["returns_reply"] = all(x["use"] == "returned" for x in uses)
        u["text_used"] = any(x["use"] in ("shown", "stored", "passed_to_code") for x in uses) or bool(js)
        # the reply's text is read by nothing (a probe that reads only usage): neither a cut nor a reasoning-starved reply
        # changes anything
        u["text_unused"] = all(x["use"] == "unused" for x in uses)
        u["parsed"] = bool(js)
        u["on_cut"] = ("fails" if js["on_error"] in ("raises", "none") else "default" if js["on_error"] == "default" else "") if js else ""
        if free and not v.get("structured"):
            u["json"] = {"file": free["file"], "line": free["line"], "reply_path": True, "agent": True}
    if uses and not follow and all(x["use"] == "unused" for x in uses):
        u["text_unused"] = True     # a request the readers found whose reply only its metadata is read from (checked line)
    if follow and "stop_check" not in v and not u.get("finish_checked"):
        u["finish_checked"] = None      # not checked either way: the limit rules need a checked absence
    s["usage"] = u
    return s



def rules_of(s: dict, st: dict, static: dict | None, root) -> list[tuple[str, dict]]:
    """The rules the checked site breaks, as the kind's rule functions decide them; on a request the readers found, only
    the rules they did not already raise. A new site needs a checked absence of a stop check for a limit rule."""
    from . import _roomy, _rules
    got = []
    u = s.get("usage") or {}
    for rule, info in _rules(s, st, bool(s.get("structured"))):
        if rule.startswith("limit_") and (_roomy(s, st) or u.get("finish_checked") is None):
            continue
        if (rule.startswith("limit_") or rule == "reasoning_cap") and u.get("text_unused"):
            continue        # nothing reads the reply's text: a cut or empty answer changes nothing
        if rule == "limit_cut" and u.get("parsed"):
            continue        # the reply is parsed: a cut one fails the parse, it is not used as complete (on_error not read)
        if rule.startswith("cache_") and static is None and not (s.get("cache") or {}).get("fixed_chars"):
            continue
        if rule == "json_from_text":
            from .framed import structure_in_function
            if structure_in_function(root, s.get("file"), int(s.get("line") or 0), {}):
                continue        # the sending function asks for JSON mode or a schema on some branch: not free text
        got.append((rule, info))
    if static is not None:
        had = {r for r, _ in _rules(static, st, False)}
        got = [(r, i) for r, i in got if r not in had]
    return got


# --- the stage: candidates, questions, the ask, the findings, the coverage ------------------------------------------------

RULE = "agent_question"     # an ask candidate's rule: a question, never a finding by itself
EVIDENCE = "read by agent, citations checked"


def candidates(ctx, sites: list[dict], st: dict) -> list[dict]:
    """One candidate per question (rule `agent_question`): asked when the plan chooses it, judged in verify from the
    stored answer. On a free scan, only questions with a stored answer (nothing else changes)."""
    from . import set_aside
    if not st.get("agent_on"):
        # off: the questions are still listed, so coverage says how many sites were not asked and how to ask them
        try:
            qs = work(Path(ctx.root), sites, st, set_aside=set_aside)
        except Exception:       # noqa: BLE001
            qs = []
        _save(ctx.out_dir, {"coverage": {"questions": len(qs), "sites": sum(len(q["sites"]) for q in qs), "asked": 0,
                                         "not_asked": sum(len(q["sites"]) for q in qs), "off": True},
                            "free": bool(ctx.no_agent), "queued": _queued(qs)})
        return []
    try:
        qs = work(Path(ctx.root), sites, st, set_aside=set_aside)
    except Exception as e:      # noqa: BLE001 -- the questions are never worth the kind's findings
        ctx.say(f"llm: agent questions not listed ({type(e).__name__}: {e})")
        return []
    if not ctx.no_agent:
        _save(ctx.out_dir, {"last": {}})        # this run's calls, written by ask: none of an earlier run's stays
    out = []
    for q in qs:
        key = ctx.answer_key(q["key_text"], prompt_version=PROMPT_VERSION)
        stored = ctx.answer(key) is not None
        if ctx.no_agent and not stored:
            continue
        s0 = q["sites"][0]
        out.append({"id": q["id"], "rule": RULE, "ask": not stored and not q["over"], "file": s0["file"], "line": s0["line"],
                    "symbol": q.get("function") or "", "function": q.get("function") or "", "question": q, "answer_key": key})
    return out


def _queued(qs: list[dict]) -> dict:
    by: dict = {}
    for q in qs:
        for s in q["sites"]:
            for w in s["why"]:
                by[w] = by.get(w, 0) + 1
    return {"questions": len(qs), "sites": sum(len(q["sites"]) for q in qs), "by_reason": by,
            "over_cap": sum(len(q["sites"]) for q in qs if q.get("over"))}


def questions(ctx, cands: list[dict]) -> list[dict]:
    """The budget items: one per question with no stored answer (one unit each), sites with a rule waiting first."""
    out = []
    for c in cands:
        if c.get("rule") != RULE or not c.get("ask"):
            continue
        q = c["question"]
        pri = min(PRIORITY[w] for w in q["reasons"])
        out.append(ctx.item(c["id"], label=f"model call{'s' if len(q['sites']) > 1 else ''} in {q.get('function') or q['file']}",
                            file=q["file"], line=c["line"], path=True, score=float(5 - pri) + 0.1 * len(q["sites"]),
                            why="static code could not settle " + ", ".join(REASON_WORDS[w] for w in q["reasons"])))
    return out


def _tier(st: dict) -> tuple[str | None, str]:
    """(the tier asked first, the tier asked after): the fast tier first when `agent_fast_first` is on and the questions'
    tier is the best tier."""
    from ...agentmodels import tier_of
    best = str(st.get("agent_tier") or "opus")
    return ("fast" if st.get("agent_fast_first") and tier_of(best) in (None, "best") else None), best


def kept(root: Path, q: dict, ans: dict, st: dict, sites_by: dict) -> bool:
    """A fast-tier answer is kept (finders/ask.py's rule) when its checked values raise a finding at a site, or when it raises
    none and every site's answer is sure (`high`) and complete: not a request, or a checked send line, a stop check said
    either way, and the reply followed to its end (no use `returned` to a caller it did not follow)."""
    cache: dict = {}
    sure = True
    for s in q["sites"]:
        a = ans.get(s["ref"])
        if not isinstance(a, dict):
            return False
        ch = check(root, a, cache)
        site = site_of(s, ch, sites_by.get(s.get("site_id")), st)
        if site is not None and rules_of(site, st, sites_by.get(s.get("site_id")), root):
            return True
        v = ch["values"]
        done = not ch["is_request"] or ("send" in v and "stop_check" in v and bool(v.get("consumers"))
                                        and not any(u["use"] == "returned" for u in v.get("consumers") or []))
        if a.get("sure") != "high" or not done:
            sure = False
    return sure


def ask(kind, ctx, cands: list[dict], runner) -> None:
    """Ask the chosen questions with no stored answer, in batches of the kind's items per call, side by side; store each
    question's answer as it comes. Fast tier first: a batch's answers `kept` keeps are stored, the rest asked again of the
    best tier in batches of their own."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock
    from . import settings_of
    st = settings_of(ctx.settings)
    todo = [c for c in cands if c.get("rule") == RULE and ctx.answer(c["answer_key"]) is None]
    if not todo:
        return
    by_site = {s.get("id"): s for s in ctx.sites()}
    per = max(int(getattr(kind, "items_per_call", 3) or 3), 1)
    first, best = _tier(st)
    lock, again, spent, stopped, failed = Lock(), [], [0.0], [""], {}

    def one(batch, tier, items, screen):
        if stopped[0]:
            return
        if hasattr(runner, "tell"):
            runner.tell(kind.queue_kind, items)     # a re-ask counts no unit of its own: the ledger prices a question as a whole
        try:
            res = runner.run(prompt([c["question"] for c in batch], st), SCHEMA, Path(ctx.root), model=tier,
                             max_budget_usd=float(st["agent_call_usd"]) or None)
        except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: what was answered is kept
            why = stop_reason(e)
            with lock:
                if why in ("budget", "usage limit"):
                    stopped[0] = stopped[0] or why      # money or the plan's window: nothing more is asked
                elif screen:
                    again.extend(batch)                 # one failed fast call: its questions go to the best tier
                else:
                    for c in batch:
                        failed[c["id"]] = why           # this call failed: the others go on
                spent[0] += float(getattr(e, "cost_usd", 0) or 0)
            ctx.say(f"llm: an agent call failed ({why})" + (", its questions to the best tier" if screen and why not in ("budget", "usage limit") else ""))
            return
        cost = float(getattr(res, "cost_usd", 0) or 0)
        by = {str(a.get("id")): a for a in ((getattr(res, "output", None) or {}).get("answers") or []) if isinstance(a, dict)}
        rest = []
        for c in batch:
            a = by.get(c["id"])
            ans = {str(x.get("site")): x for x in (a or {}).get("sites") or [] if isinstance(x, dict)}
            if screen and not (ans and kept(Path(ctx.root), c["question"], ans, st, by_site)):
                rest.append(c)
                continue
            if not ans:
                continue
            ctx.remember(c["answer_key"], {"answers": ans, "tier": tier or best, "model": getattr(res, "model", "") or "",
                                           "cost_usd": round(cost / max(len(batch), 1), 4), "prompt_version": PROMPT_VERSION,
                                           "fast_kept": bool(screen)})
        with lock:
            spent[0] += cost
            again.extend(rest)
        ctx.say(f"llm: {len(batch) - len(rest)} of {len(batch)} question(s) answered" + (f", {len(rest)} to the best tier" if screen else "")
                + f", est. ${cost:.2f}")

    workers = max(int(st.get("agent_parallel") or 1), 1)
    batches = [todo[i:i + per] for i in range(0, len(todo), per)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda b: one(b, first or best, len(b), bool(first)), batches))
    if again:
        b2 = [again[i:i + per] for i in range(0, len(again), per)]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda b: one(b, best, 0, False), b2))
    _save(ctx.out_dir, {"last": {"questions": len(todo), "to_best_tier": len(again), "est_usd": round(spent[0], 4),
                                 "failed": failed, **({"stopped": stopped[0]} if stopped[0] else {})}})
    if stopped[0]:
        ctx.say(f"llm: agent questions stopped ({stopped[0]})")


# why an agent call ended without answers, in a few words (the coverage line's "not asked (...)")
CALL_FAILED = {"error_max_structured_output_retries": "failed: structured output retries", "error_max_turns": "failed: turn limit",
               "error_max_budget_usd": "failed: the call's own cap (agent_call_usd)", "error_during_execution": "failed: error in the call"}


def stop_reason(e: Exception) -> str:
    """'budget' (the run budget, or money kept for other steps), 'usage limit' (the plan's window), else 'failed: ...'."""
    from ...agent import UsageLimitError
    if isinstance(e, UsageLimitError):
        return "usage limit"
    t = str(e)
    if t.startswith(("budget reached", "not started")):
        return "budget"
    m = re.search(r"\((error_[a-z_]+)\)", t)
    if m:
        return CALL_FAILED.get(m.group(1), "failed: " + m.group(1).replace("error_", "").replace("_", " "))
    return "failed: timed out" if "did not finish" in t else "failed: the call did not answer"


def findings(kind, ctx, asks: list[dict], static: list[dict], out: list[dict]) -> list[dict]:
    """The findings the stored answers give: each site's answer checked (check), filled into the site (site_of) and
    judged by the kind's rules (rules_of); a finding already raised at that place by the static pass is not repeated.
    Writes the stage's coverage (llm-agent.json)."""
    from . import settings_of
    st = settings_of(ctx.settings)
    by_site = {s.get("id"): s for s in ctx.sites()}
    have = set()
    for f in out:
        lm = f.get("llm") or {}
        have.add((f.get("rule") or lm.get("rule"), (f.get("site") or {}).get("file"), (f.get("site") or {}).get("line")))
        for r in (lm.get("callers") or []) + (lm.get("requests") or []):
            if isinstance(r, dict):
                have.add((f.get("rule") or lm.get("rule"), r.get("file"), r.get("line")))
    cov = {"questions": len(asks), "asked": 0, "not_asked": 0, "not_asked_why": {}, "sites": 0, "answered": 0, "not_requests": 0, "values_checked": 0,
           "values_dropped": 0, "sites_with_findings": 0, "findings": 0, "dropped_why": {}}
    cache, got, merged, sends, wrap = {}, [], {}, [], {}
    # the parses static findings already report as JSON from text: one parse is one finding, whichever sends feed it
    last = (summary(ctx.out_dir).get("last") or {}) if not ctx.no_agent else {}    # this run's calls: which failed, why it stopped
    parses = [((f.get("llm") or {}).get("parse") or {}) for f in out if (f.get("rule") or (f.get("llm") or {}).get("rule")) == "json_from_text"]
    parses = [(p.get("file"), int(p.get("line") or 0)) for p in parses if p.get("file") and p.get("line")]
    by_parse: dict = {}
    for c in asks:
        q = c["question"]
        cov["sites"] += len(q["sites"])
        rec = ctx.answer(c["answer_key"])
        if rec is None:
            why = "agent_max_questions" if q.get("over") else "free scan" if ctx.no_agent else \
                last.get("failed", {}).get(c["id"]) or ("usage limit" if last.get("stopped") == "usage limit" else "budget")
            cov["not_asked"] += len(q["sites"])
            cov["not_asked_why"][why] = cov["not_asked_why"].get(why, 0) + len(q["sites"])
            continue
        cov["asked"] += len(q["sites"])
        for s in q["sites"]:
            a = (rec.get("answers") or {}).get(s["ref"])
            if not isinstance(a, dict):
                continue
            cov["answered"] += 1
            ch = check(Path(ctx.root), a, cache)
            if not ch["is_request"]:
                cov["not_requests"] += 1
                continue
            cov["values_checked"] += len(ch["cites"])
            cov["values_dropped"] += len(ch["dropped"])
            for d in ch["dropped"]:
                cov["dropped_why"][d["why"]] = cov["dropped_why"].get(d["why"], 0) + 1
            static_site = by_site.get(s.get("site_id"))
            site = site_of(s, ch, static_site, st)
            if site is None:
                continue
            if static_site is None:
                sends.append({"file": site["file"], "line": site["line"], "question": c["id"], "site": s["ref"]})
            if static_site is None and any(abs(int(x.get("line") or 0) - int(site["line"])) <= 3 and x.get("file") == site["file"]
                                           for x in by_site.values() if x.get("api") != "prompt"):
                continue        # the send is a request the readers found: judged there
            n0 = len(got)
            sa = ch["values"].get("send_at")
            # a caller of a wrapper: the send the agent cites is elsewhere (another file, or more than a few lines away)
            via = sa if static_site is not None and sa and (sa[0] != site["file"] or abs(int(sa[1]) - int(site["line"])) > 3) else None
            for rule, info in rules_of(site, st, static_site, ctx.root):
                if (rule, site["file"], site["line"]) in have:
                    continue
                if via and (rule, via[0], via[1]) in have:
                    continue        # the wrapper's own finding (static) already stands for this caller
                pj = (site.get("usage") or {}).get("json") or {} if rule == "json_from_text" else {}
                pk = (pj.get("file"), int(pj.get("line") or 0)) if pj.get("file") else None
                if pk and any(_same_parse(Path(ctx.root), pk, p, cache) for p in parses):
                    cov["same_parse_as_static"] = cov.get("same_parse_as_static", 0) + 1
                    continue        # the static pass reports this parse already (its finding names the parse)
                if pk and pk in by_parse:
                    # several sends (providers) whose replies one parse reads: one finding at the first, listing the others
                    by_parse[pk].setdefault("llm", {}).setdefault("requests", []).append(
                        {"file": site["file"], "line": site["line"], "function": site.get("function") or "", "rule": rule})
                    cov["same_parse_merged"] = cov.get("same_parse_merged", 0) + 1
                    continue
                have.add((rule, site["file"], site["line"]))
                if via:
                    # callers of one wrapper with the same issue: one finding at the wrapper's send, listing the callers
                    gk = ("limit" if rule.startswith("limit_") else rule, via[0], int(via[1]))
                    row = {"file": site["file"], "line": site["line"], "function": site.get("function") or "", "rule": rule,
                           "cap": site.get("cap"), "model": site.get("model") or "", "code": str(site.get("code") or "")[:160]}
                    if gk in wrap:
                        wrap[gk]["rows"].append(row)
                        continue
                    wrap[gk] = {"cand": {**site, "id": f"{c['id']}-{s['ref']}-{rule}", "rule": rule, "info": info, "ask": False},
                                "rows": [row], "at": (c, s, ch, rec)}
                    continue
                # sites of one question whose reply goes the same way (a caller and the send it calls): one finding
                same = (c["id"], "limit" if rule.startswith("limit_") else rule,
                        tuple(sorted(f"{u['file']}:{u['line']}" for u in (ch["values"].get("consumers") or []))))
                if same[2] and same in merged:
                    lead = merged[same]
                    lead.setdefault("llm", {}).setdefault("requests", []).append({"file": site["file"], "line": site["line"],
                                                                                 "function": site.get("function") or "", "rule": rule})
                    continue
                cand = {**site, "id": f"{c['id']}-{s['ref']}-{rule}", "rule": rule, "info": info, "ask": False, "callers": None, "via": site.get("via")}
                try:
                    f = kind._finding(ctx, cand)
                except Exception as e:      # noqa: BLE001 -- one answer must not lose the others
                    ctx.say(f"llm: an agent answer was not judged ({type(e).__name__}: {e})")
                    continue
                got.append(mark(f, c, s, ch, rec))
                if same[2]:
                    merged[same] = f
                if pk:
                    by_parse[pk] = f
            cov["sites_with_findings"] += 1 if len(got) > n0 else 0
    from . import DOES
    for (fam, wf, wl), g in wrap.items():
        cand, rows = g["cand"], g["rows"]
        if len(rows) > 1:
            rule = min((r["rule"] for r in rows), key=lambda r: list(DOES).index(r) if r in DOES else -1)
            fn = _enclosing(Path(ctx.root), wf, wl, cache)
            caps = sorted({r["cap"] for r in rows if isinstance(r.get("cap"), int)})
            cand = {**cand, "rule": rule, "file": wf, "line": wl, "end_line": wl, "symbol": fn, "function": fn, "via": None,
                    "wrapper": {"file": wf, "line": wl, "function": fn}, "callers": sorted(rows, key=lambda r: (str(r["file"]), r["line"] or 0)),
                    "cap": caps[0] if len(caps) == 1 else None, "caps": caps, "origins": None, "code": ""}
        else:
            cand = {**cand, "callers": None, "via": cand.get("via")}       # a lone caller keeps its own finding
        try:
            f = kind._finding(ctx, cand)
        except Exception as e:      # noqa: BLE001 -- one answer must not lose the others
            ctx.say(f"llm: an agent answer was not judged ({type(e).__name__}: {e})")
            continue
        got.append(mark(f, *g["at"]))
        cov["grouped_at_wrapper"] = cov.get("grouped_at_wrapper", 0) + (1 if len(rows) > 1 else 0)
    cov["findings"] = len(got)
    _save(ctx.out_dir, {"coverage": cov, "sends": sends, "queued": _queued([c["question"] for c in asks]), "free": bool(ctx.no_agent)})
    return got


def _same_parse(root: Path, a: tuple, b: tuple, cache: dict) -> bool:
    """Two parse lines are one parse: the same line (within 3, same file), or one line calls the function the other sits in
    (`parse_reply(&reply)` and the `serde_json::from_str` inside `parse_reply`)."""
    if a[0] == b[0] and abs(a[1] - b[1]) <= 3:
        return True
    for x, y in ((a, b), (b, a)):
        fn = _enclosing(root, x[0], x[1], cache)
        ls = _lines(root, y[0], cache)
        if len(fn) >= 3 and 1 <= y[1] <= len(ls) and re.search(rf"(?<![\w$]){re.escape(fn)}\s*(?:::<[^>]*>)?\(", ls[y[1] - 1]) \
                and not re.search(rf"\b(?:def|fn|func|function)\s+{re.escape(fn)}\b", ls[y[1] - 1]):
            return True
    return False


def _enclosing(root: Path, f: str, line: int, cache: dict) -> str:
    """The name of the function around a line ('' when not read)."""
    from . import timeouts as TO, unread
    try:
        got = TO._func(_lines(root, f, cache), int(line) - 1, unread.lang_of(f))
    except Exception:       # noqa: BLE001
        got = None
    return got[2] if got else ""


def mark(f: dict, c: dict, s: dict, ch: dict, rec: dict) -> dict:
    """A finding from the agent's checked answer says so: evidence 'read by agent, citations checked', each citation, the
    values dropped for a failed citation, the tier that answered."""
    f.setdefault("tags", {})["evidence"] = EVIDENCE
    o = f.get("outcome") or {}
    o.setdefault("evidence", {})["read_by"] = "agent"
    f["summary"] = ("Read by agent, citations checked: " + str(f.get("summary") or ""))[:300]
    f.setdefault("llm", {})["agent"] = {"question": c["id"], "site": f"{s['file']}:{s['line']}", "asked_about": s["why"],
                                        "cites": ch["cites"], "dropped": ch["dropped"], "tier": rec.get("tier") or "",
                                        "model": rec.get("model") or ""}
    return f


def _save(out_dir, part: dict) -> None:
    p = Path(out_dir) / "kinds" / FILE
    try:
        doc = json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        doc = {}
    doc.update(part)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(doc, indent=1))
    except OSError:
        pass


def summary(out_dir) -> dict:
    try:
        return json.loads((Path(out_dir) / "kinds" / FILE).read_text())
    except (OSError, ValueError):
        return {}


def line(doc: dict) -> str:
    """'agent: 14 sites asked of 16 (9 questions), 13 answered, 41 values checked (3 dropped), 2 not asked (budget)'; '' on a
    free scan with nothing stored (the coverage line stays as it was)."""
    cov = doc.get("coverage") or {}
    if cov.get("off") and cov.get("sites") and not doc.get("free"):
        n = cov["sites"]
        return (f"agent: off for model calls (the default), {n} site{'s' if n != 1 else ''} static code could not settle not asked "
                f"(turn on: codecop scan --llm-agent, or the setting agent.llm_questions)")
    if cov.get("off") or not cov.get("questions") or doc.get("free") and not cov.get("asked"):
        return ""
    w = cov.get("not_asked_why") or {}
    word = "not answered" if w and all(str(k).startswith("failed") for k in w) else "not asked"
    return (f"agent: {cov['asked']} of {cov['sites']} sites asked, {cov['answered']} answered "
            f"({cov['not_requests']} not a request), {cov['values_checked']} values checked, {cov['values_dropped']} dropped, "
            f"{cov['findings']} finding{'s' if cov['findings'] != 1 else ''}"
            + (f"; {cov['not_asked']} {word} (" + ", ".join(f"{n} {k}" for k, n in sorted(w.items(), key=lambda x: -x[1])) + ")"
               if cov["not_asked"] else ""))
