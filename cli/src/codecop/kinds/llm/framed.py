"""What the rules read around a parse or a send that the readers do not record. Read from the source; nothing runs.

  stream_frames          a JSON parse of one event of a streamed reply (`data: {...}` lines of server-sent events, NDJSON
                         chunks): each frame is JSON by the protocol, not reply text that could ask for structured output.
  stop_in_wrapper        a stop reason compared where the reply comes back: the wrapper's sending function or a function of
                         its file that calls it.
  exhaustion_handled     the sending file detects a reply cut at its limit or emptied by reasoning.
  thinking_off           the sending function turns thinking off in the request it builds.
  structure_in_function  the sending function asks for JSON mode or a schema on some branch.
  cap_default            an output limit set from a name (a setting, a field, a factory's model): the number it comes to
                         by default, read through constants, settings keys, env defaults and model factories.
"""
from __future__ import annotations

import re
from pathlib import Path

# the marks of a streamed reply read frame by frame: a server-sent-events data line, the [DONE] sentinel, a stream reader
FRAME = re.compile(r"""["'`]data:\s?["'`]|startsWith\(\s*["'`]data:|\[DONE\]|\.getReader\(\)|\baiter_lines\(|\biter_lines\(|"""
                   r"""\bbufio\.NewScanner\(|\.lines\(\)\.next_line\(|\bbytes_stream\(""")


def _lines(root, f: str, texts: dict) -> list[str]:
    if f not in texts:
        try:
            texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
        except (OSError, ValueError):
            texts[f] = []
    return texts[f]


def stream_frames(root, f: str, line: int, texts: dict, lang: str = "typescript") -> bool:
    """The parse at f:line reads one frame of a streamed reply: the function holding it, or a function of the same file
    the parse line calls (`extractDelta(line)`), reads a stream frame by frame (an SSE `data:` prefix, `[DONE]`, a stream
    reader)."""
    from . import timeouts as TO
    if root is None or not f or not line:
        return False
    ls = _lines(root, f, texts)
    if not ls or line > len(ls):
        return False
    ext = f.rsplit(".", 1)[-1]
    lang = {"py": "python", "go": "go", "rs": "rust", "java": "java", "kt": "kotlin"}.get(ext, "typescript") if lang not in TO.RM.HEADER else lang
    fn = TO._func(ls, line - 1, lang)
    spans = [(fn[0], fn[1])] if fn else [(max(line - 15, 0), min(line + 5, len(ls) - 1))]
    for name in re.findall(r"(?<![\w$.])([A-Za-z_]\w{3,})\s*\(", ls[line - 1]):
        hd = re.compile(rf"^\s*(?:export\s+)?(?:async\s+)?(?:function\s*\*?\s*|def\s+|func\s+(?:\([^)]*\)\s*)?|(?:pub\s+)?fn\s+){re.escape(name)}\b|"
                        rf"^\s*(?:export\s+)?(?:const|let)\s+{re.escape(name)}\s*=")
        i = next((i for i, x in enumerate(ls) if hd.match(x)), None)
        if i is not None:
            spans.append((i, TO.RM._func_end(ls, i, lang if lang in TO.RM.HEADER else "typescript")))
    return any(FRAME.search("\n".join(ls[a:b + 1])) for a, b in spans)


# --- a stop reason read where the reply comes back ---------------------------------------------------------------------

def stop_in_wrapper(root, s: dict, texts: dict) -> bool:
    """The wrapper a caller goes through (the send's function) or a function of its file that calls it (`completeChat`
    calling `post`) compares the reply's stop reason with the limit's value, not only for a tool call: a cut reply is told
    apart there, whichever caller asked."""
    from . import STOP_CMP
    from . import fixes as F, timeouts as TO
    v = s.get("via") or {}
    f, line = v.get("file"), int(v.get("line") or 0)
    if root is None or not f or not line:
        return False
    ls = _lines(root, f, texts)
    lang = F._lang({**s, "file": f})
    fn = TO._func(ls, line - 1, lang) if ls else None
    if not fn:
        return False
    spans = [(fn[0], fn[1])]
    if lang in TO.RM.HEADER and len(fn[2]) >= 3:
        for _, k in TO.RM._callers(root, [f], fn[2], lang, 8):
            up = TO._func(ls, k, lang)
            if up and not (fn[0] <= k <= fn[1]):
                spans.append((up[0], up[1]))
    for a, b in spans:
        for k in range(a, min(b, len(ls) - 1) + 1):
            if STOP_CMP.search(ls[k]) and not re.search(r"(?i)tool", "\n".join(ls[max(k - 3, 0):k + 4])):
                return True
    return False


def exhaustion_handled(root, s: dict, texts: dict) -> bool:
    """The file that sends the request (the wrapper a caller goes through) detects a reply cut at its output limit or
    emptied by reasoning: a stop-reason comparison or a reasoning-exhausted check. A reasoning model there that runs out of
    budget is caught and handled, not passed on as an empty answer."""
    from . import STOP_CMP
    v = s.get("via") or {}
    f = v.get("file") or s.get("file")
    if root is None or not f:
        return False
    text = "\n".join(_lines(root, f, texts))
    return bool(STOP_CMP.search(text) or re.search(r"(?i)reasoning[_ ]?exhaust|incomplete_details", text))


# a request that turns thinking off (Ollama `think: false`, Qwen `enable_thinking: False`, Gemini thinking_budget 0,
# reasoning effort "none", Anthropic thinking disabled)
THINK_OFF = re.compile(r"""["']?\bthink["']?\s*[:=]\s*(?:false|False)\b|["']?enable_thinking["']?\s*[:=]\s*(?:false|False)\b|"""
                       r"""thinking_?[Bb]udget["']?\s*[:=]\s*0\b|reasoning_?[Ee]ffort["']?\s*[:=]\s*["']none["']|"""
                       r"""["']?thinking["']?\s*[:=]\s*\{\s*["']?type["']?\s*[:=]\s*["']disabled["']""")


def thinking_off(root, s: dict, texts: dict) -> bool:
    """The send's own function turns thinking off in the request it builds."""
    from . import fixes as F, timeouts as TO
    f, line = s.get("file"), int(s.get("line") or 0)
    if root is None or not f or not line:
        return False
    ls = _lines(root, f, texts)
    fn = TO._func(ls, line - 1, F._lang(s)) if ls else None
    a, b = (fn[0], fn[1]) if fn else (max(line - 30, 0), min(line + 10, len(ls) - 1))
    for k in range(a, min(b, len(ls) - 1) + 1):
        m = THINK_OFF.search(ls[k])
        if not m:
            continue
        prev = next((ls[j].strip() for j in range(k - 1, max(a, k - 4) - 1, -1) if ls[j].strip()), "")
        # turned off on one branch only (`isOllama ? {think: false} : {}`, under an if): other models still think
        if "?" in ls[k][:m.start()] or re.match(r"\s*(?:if|elif|else|case)\b", ls[k]) or \
                re.match(r"(?:\}\s*)?(?:if|elif|else|case)\b", prev):
            continue
        return True
    return False


def structure_in_function(root, f: str, line: int, texts: dict) -> bool:
    """The function that sends the request asks for structured output on some branch (a JSON mode behind a flag, a schema
    after a support probe): the parse reads a reply that was asked to be JSON where the provider supports it."""
    from . import timeouts as TO
    from .jsontext import asks_structure
    if root is None or not f or not line:
        return False
    ls = _lines(root, f, texts)
    if not ls or line > len(ls):
        return False
    ext = f.rsplit(".", 1)[-1]
    lang = {"py": "python", "go": "go", "rs": "rust", "java": "java", "kt": "kotlin"}.get(ext, "typescript")
    fn = TO._func(ls, line - 1, lang) if lang not in ("java", "kotlin") else None     # a JVM lambda's body is not a function there
    a, b = (fn[0], fn[1]) if fn else (max(line - 40, 0), min(line + 10, len(ls) - 1))
    return any(asks_structure(ls, i) for i in range(a, min(b, len(ls) - 1) + 1))


# --- an output limit set outside the request: its value read through settings and model factories --------------------

EXT_LANG = {"py": "python", "ts": "typescript", "tsx": "typescript", "js": "typescript", "mjs": "typescript", "go": "go",
            "rs": "rust", "java": "java", "kt": "kotlin"}
SKIP_NAMES = {"self", "this", "None", "null", "nil", "true", "false", "True", "False", "int", "int32", "int64", "u32", "i32",
              "usize", "Some", "aws", "Int32", "Integer", "Long", "parseInt", "Number", "float", "str", "get", "getattr",
              "unwrap_or", "unwrap_or_default", "or", "and", "max", "min", "len", "config", "cfg", "settings", "options", "opts",
              "params", "env", "os", "environ", "getenv", "getEnv", "process", "channel", "c", "ch", "kwargs", "request", "req"}
NOT_VALUE = re.compile(r"^\s*(?:#|//|\*|/\*|--)|\b(?:assert|expect|test)\w*\b|range\(|clamp|\bmin\w*\s*[:=]|\bMIN\w*\s*[:=]")
TEST_FILE = re.compile(r"(^|/)(?:__tests?__|tests?|spec|e2e|examples?|docs?)/|\.(?:test|spec)\.[jt]sx?$|_test\.(?:go|py)$|(^|/)test_[^/]*\.py$")


def _src_files(root, lang: str, cache: dict) -> list[str]:
    key = ("__files__", lang)
    if key not in cache:
        from ...discover import list_files
        try:
            fs = [f for f in list_files(Path(root)) if EXT_LANG.get(f.rsplit(".", 1)[-1]) == lang and not TEST_FILE.search(f)]
        except Exception:       # noqa: BLE001
            fs = []
        cache[key] = fs[:3000]
    return cache[key]


def _ints(expr: str) -> list[int]:
    """Whole numbers written as values in an expression (not inside a name, an index or a version)."""
    out = []
    for m in re.finditer(r"(?<![\w.\[])(\d[\d_]*)(?![\w.\]])", expr):
        try:
            out.append(int(m.group(1).replace("_", "")))
        except ValueError:
            pass
    return out


# a name about an output limit (`max_tokens`, `maxOutputTokens`, `DEFAULT_LIMIT`, `num_predict`) or a constant
CAP_NAME = re.compile(r"(?i)token|max|limit|output|predict|budget|length")


def _capish(n: str) -> bool:
    last = n.split(".")[-1]
    return bool(CAP_NAME.search(last)) or bool(re.fullmatch(r"[A-Z][A-Z0-9_]{3,}", last))


def _refs(expr: str) -> tuple[list[str], list[str], list[str]]:
    """(functions called, names read, string keys) in an expression: only those named for a limit, or constants."""
    expr = re.sub(r"\s(?:#|//).*$", "", expr)
    keyed = {c for c in re.findall(r"""([A-Za-z_]\w*)\s*\(\s*["']""", expr)}
    # a getter handed a settings key is read through its key, not its body (a generic lookup of every setting)
    calls = [n for n in re.findall(r"([A-Za-z_]\w*)\s*\(", expr) if n not in SKIP_NAMES and len(n) >= 4 and n not in keyed]
    # a settings key handed to a getter of the repository (`get_tuning("max_output_tokens")`); not a runtime dict's
    # `.get("max_tokens")`, whose value is whatever was stored
    keys = [k for c, k in re.findall(r"""([A-Za-z_]\w*)\s*\(\s*["']([A-Za-z_][\w.]{3,})["']""", expr) if c not in SKIP_NAMES]
    names = []
    for n in re.findall(r"[A-Za-z_][\w.]*", re.sub(r"""(["'])(?:(?!\1).)*\1""", "", expr)):
        last = n.split(".")[-1]
        if last not in SKIP_NAMES and len(last) >= 4 and last not in calls and not last.isdigit():
            names.append(last)
    return ([x for x in dict.fromkeys(calls) if _capish(x)], [x for x in dict.fromkeys(names) if _capish(x)],
            [x for x in dict.fromkeys(keys) if _capish(x)])


def resolve_ints(root, expr: str, home: str, lang: str, texts: dict, depth: int = 4, seen: set | None = None) -> list[tuple[int, str]]:
    """The whole numbers an expression can take, read through what it names: constants and fields (`NAME = 2000`,
    `maxTokens = 200000`, `max_tokens: DEFAULT`), settings keys (`get_tuning("max_output_tokens")` -> a
    `"max_output_tokens": 32768` entry), env defaults (`default=200000`) and functions that return one (`def
    _default_max(): return get_tuning(...)`). Each with where it was read. The send's file first, then the repository's
    other files of its language (tests and examples left out). Nothing runs."""
    seen = set() if seen is None else seen
    expr = re.sub(r"\s(?:#|//).*$", "", expr)
    out = [(n, home) for n in _ints(expr) if n > 0]
    if depth <= 0:
        return out
    calls, names, keys = _refs(expr)
    files = [home] + [g for g in _src_files(root, lang, texts) if g != home]
    for kind, n in [("call", x) for x in calls] + [("name", x) for x in names] + [("key", x) for x in keys]:
        if (kind, n) in seen or len(seen) > 40:
            continue
        seen.add((kind, n))
        e = re.escape(n.split(".")[-1])
        if kind == "call":
            hd = re.compile(rf"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:export\s+)?(?:async\s+)?(?:def|fn|func|function)\s+(?:\([^)]*\)\s*)?{e}\s*[(<]|"
                            rf"^\s*(?:(?:public|private|protected|static|final)\s+)+[\w<>\[\]]+\s+{e}\s*\(")
        elif kind == "name":
            hd = re.compile(rf"""(?<![\w.])(?:const\s+|let\s+|var\s+|static\s+)?(?:self\.|this\.)?{e}\b\s*(?::\s*[\w<>\[\]. |?]+)?\s*(?::?=(?!=)|:)\s*(.+)|"""
                            rf"""\benv:"[^"]*{e}[^"]*,default=(\d+)""")
        else:
            hd = re.compile(rf"""["']{e}["']\s*[:=]\s*(.+)|(?<![\w."']){e}\s*=(?!=)\s*(.+)""")
        got_here = False
        for g in files:
            ls = _lines(root, g, texts)
            for i, x in enumerate(ls):
                m = hd.search(x)
                if not m or NOT_VALUE.search(x):
                    continue
                if kind == "call":
                    end = _end(ls, i, lang)
                    for k in range(i + 1, min(end + 1, i + 60)):
                        r = re.match(r"\s*return\s+(.+)", ls[k]) or (lang == "rust" and k == end - 1 and re.match(r"\s*([^;{}]+)$", ls[k])) \
                            or re.search(r"(?:unwrap_or|getOrDefault|get|or_else|\?\?|\|\|)\s*\(?([^;]+)", ls[k]) if "return" in ls[k] or lang == "rust" else None
                        if r:
                            out += resolve_ints(root, r.group(1), g, lang, texts, depth - 1, seen)
                    for k in range(i + 1, min(end + 1, i + 60)):
                        mm = re.search(r"(?:unwrap_or|getOrDefault)\(\s*([^)]+)\)", ls[k])
                        if mm:
                            out += resolve_ints(root, mm.group(1), g, lang, texts, depth - 1, seen)
                    got_here = True
                    break
                val = next((v for v in m.groups() if v), "").strip()
                if not val or val.startswith(("(", "[")) and "," in val:
                    continue        # a (low, high) clamp or a list of choices, not the value
                if kind == "name" and val.rstrip(",;").strip() == n.split(".")[-1]:
                    continue        # `maxTokens: maxTokens,`: the parameter of the same name, read where it is passed
                out += resolve_ints(root, val.rstrip(",;"), g, lang, texts, depth - 1, seen)
                got_here = True
            if got_here and g == home and kind != "key":
                break       # the send's own file defines it: that one
    return out


def _end(ls: list[str], i: int, lang: str) -> int:
    from . import remedies as RM
    return RM._func_end(ls, i, "python" if lang == "python" else "go")


# the call that builds a model or a request object the send uses: a factory function or a class instantiated
RECEIVER = re.compile(r"(?:await\s+)?(?:self\.|this\.)?([A-Za-z_]\w*)\s*\.\s*(?:a?invoke|a?stream|a?batch|a?generate|predict|"
                      r"call|chat|complete|create|send\w*|generate\w*|prompt)\w*\s*\(")


def cap_default(root, s: dict, texts: dict) -> tuple[int, str] | None:
    """(the smallest value, where read) of an output limit the request sets from a name rather than a number: read near
    the send (the request's `cap_key: expr`), else through the object the send runs on (a LangChain model a factory
    builds: `llm = get_llm()` -> `ChatOpenAI(max_tokens=_default_max())`). None when no number is reached."""
    key = s.get("cap_key")
    if root is None or not key or isinstance(s.get("cap"), int):
        return None
    lang = s.get("language") or EXT_LANG.get(str(s.get("file") or "").rsplit(".", 1)[-1], "")
    if lang == "javascript":
        lang = "typescript"
    v = s.get("via") or {}
    spots = [(v.get("file"), int(v.get("line") or 0))] if v.get("file") else []
    spots.append((s.get("file"), int(s.get("line") or 0)))
    kx = _KeyVal(key)
    exprs: list[tuple[str, str]] = []
    from . import timeouts as TO
    for f, line in spots:
        if not f or not line:
            continue
        ls = _lines(root, f, texts)
        fn = TO._func(ls, line - 1, lang) if ls else None
        a, b = (fn[0], fn[1]) if fn else (max(line - 30, 0), min(line + 30, len(ls) - 1))
        for k in range(a, min(b, len(ls) - 1) + 1):
            m = kx.search(ls[k])
            if m and not NOT_VALUE.search(ls[k]):
                exprs.append((m.group(1).rstrip(",;) "), f))
        if exprs:
            break
        # the model object the send runs on, built by a factory or a class of the repository
        m = RECEIVER.search(ls[line - 1]) if ls and line <= len(ls) else None
        if not m:
            continue
        recv = re.escape(m.group(1))
        for k in range(a, line - 1):
            mm = re.match(rf"\s*(?:self\.|this\.)?{recv}\s*(?::\s*[\w\[\]. |]+)?=\s*(?:await\s+)?([A-Za-z_][\w.]*)\s*\(", ls[k])
            if mm:
                exprs += _factory_caps(root, mm.group(1).split(".")[-1], lang, kx, texts)
    vals = []
    for e, f in exprs:
        vals += resolve_ints(root, e, f, lang, texts)
    vals = [(n, w) for n, w in vals if n >= 16]
    return min(vals) if vals else None


class _KeyVal:
    """`key: value` / `key=value` for the limit's field however a language spells it (max_output_tokens, MaxOutputTokens,
    maxOutputTokens): `.search(line)` gives a match whose group 1 is the value."""
    RX = re.compile(r"""["']?\b([A-Za-z_]\w*)\b["']?\s*(?::(?!:)|=(?!=))\s*(.+)""")

    def __init__(self, key: str):
        self.key = key.replace("_", "").lower()

    def search(self, line: str):
        for m in self.RX.finditer(line):
            if m.group(1).replace("_", "").lower() == self.key:
                return _Val(m.group(2))
        return None


class _Val:
    def __init__(self, v: str):
        self.v = v

    def group(self, i: int) -> str:
        return self.v


def _factory_caps(root, name: str, lang: str, kx, texts: dict, depth: int = 2) -> list[tuple[str, str]]:
    """The limit expressions in a repository function `name` builds its model with, or in the class it instantiates."""
    out: list[tuple[str, str]] = []
    if depth <= 0 or len(name) < 4:
        return out
    e = re.escape(name)
    hd = re.compile(rf"^\s*(?:async\s+)?(?:def|class)\s+{e}\b|^\s*(?:export\s+)?(?:async\s+)?function\s+{e}\b|^\s*(?:pub\s+)?fn\s+{e}\b|^func\s+{e}\b")
    for g in _src_files(root, lang, texts):
        ls = _lines(root, g, texts)
        for i, x in enumerate(ls):
            if not hd.match(x):
                continue
            end = _end(ls, i, lang)
            inner = []
            for k in range(i + 1, min(end + 1, i + 400)):
                m = kx.search(ls[k])
                if m and not NOT_VALUE.search(ls[k]):
                    out.append((m.group(1).rstrip(",;) "), g))
                r = re.match(r"\s*return\s+([A-Z]\w+)\s*\(", ls[k])
                if r:
                    inner.append(r.group(1))
            for c in inner:
                out += _factory_caps(root, c, lang, kx, texts, depth - 1)
            return out
    return out
