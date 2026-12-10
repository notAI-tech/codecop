"""Calls a repository makes to other services: HTTP requests, messages published, workflows and tasks started.

Rules: rules/outbound_calls.toml (general client libraries). A URL keeps its constant parts; a part known only at run
time becomes `{}`. `host_hint` is the NAME of the env var or config key the base URL comes from, or a literal host:
never a value. Each call is traced like a call site (origins.annotate `extra`), so it carries the entry points that
reach it. Inventory field `outbound_calls`."""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from importlib import resources
from pathlib import Path

from .base import is_test_path, read_text

MAX_CALLS = 50_000
_rules: list | None = None
ENV = [re.compile(p) for p in (
    r"""os\.(?:getenv|environ\.get)\(\s*['"]([\w.\-]+)['"]""", r"""os\.environ\[\s*['"]([\w.\-]+)['"]""",
    r"""process\.env\.([A-Za-z_]\w*)""", r"""process\.env\[\s*['"]([\w.\-]+)['"]""", r"""os\.(?:Getenv|LookupEnv)\(\s*"([\w.\-]+)\"""",
    r"""System\.getenv\(\s*"([\w.\-]+)\"""", r"""\bgetenv\(\s*['"]([\w.\-]+)['"]""", r"""env::var\(\s*"([\w.\-]+)\"""", r"""@Value\(\s*"\$\{([\w.\-]+)""",
    r"""(?:settings|config|cfg|conf|CONFIG|Config)\.([A-Za-z_]\w*)""")]
# a project's own env helper (`env_first("API_URL", default)`, `env_str("X")`, `getEnv("X")`): its first argument is
# the variable NAME (never the default value)
ENV_HELPER = re.compile(r"""[\w.]*(?:env|Env|ENV)\w*\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"][\s\S]*\)""")
VERBS = {"get", "post", "put", "patch", "delete", "head", "options"}
JAVA_VERB = {"getforobject": "GET", "getforentity": "GET", "postforobject": "POST", "postforentity": "POST",
             "patchforobject": "PATCH", "put": "PUT", "delete": "DELETE"}


def rules() -> list:
    global _rules
    if _rules is None:
        doc = tomllib.loads(resources.files("codecop.rules").joinpath("outbound_calls.toml").read_text())
        _rules = [{**r, "_re": re.compile(r["match"])} for r in doc["rule"]]
    return _rules


def _args(text: str, i: int, close: str = ")") -> list[str]:
    """Top-level arguments from position i (just after the opening bracket) to the matching close."""
    out, depth, cur, q = [], 0, [], ""
    n = len(text)
    while i < n:
        c = text[i]
        if q:
            cur.append(c)
            if c == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if c == q:
                q = ""
        elif c in "\"'`":
            q = c
            cur.append(c)
        elif c in "([{":
            depth += 1
            cur.append(c)
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
            cur.append(c)
        elif c == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
        if len(cur) > 2000:
            break
    tail = "".join(cur).strip()
    if tail:
        out.append(tail)
    return out


def _key(args: list[str], keys: list[str]) -> str | None:
    for a in args:
        for k in keys:
            m = re.match(r"""^['"]?%s['"]?\s*[:=]\s*(.+)$""" % re.escape(k), a, re.S)
            if m:
                return m.group(1).strip()
    return None


def _obj(text: str) -> list[str]:
    text = text.strip()
    return _args(text, 1, "}") if text.startswith("{") else []


_LIT = re.compile(r"""^(?:[rbuRBU]?)(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')$""", re.S)


def _parts(expr: str, src: str, pos: int, depth: int = 0) -> list[tuple[str, str]] | None:
    """[("lit", text) | ("var", hint)] of an expression that builds a URL or a name; None when unreadable."""
    expr = expr.strip().lstrip("&").strip()
    if not expr or depth > 3:
        return None
    for rx in ENV[:-1]:
        m = rx.fullmatch(expr) or (rx.match(expr) if expr.startswith(("os.", "process.", "System.", "env::")) else None)
        if m:
            return [("var", m.group(1))]
    m = ENV_HELPER.fullmatch(expr)
    if m:
        return [("var", m.group(1))]
    m = _LIT.match(expr)
    if m:
        return [("lit", m.group(1) if m.group(1) is not None else m.group(2))]
    m = re.match(r"""^("|')(.*?)\1\.format\((.*)\)$""", expr, re.S)     # Python str.format
    if m:
        kws = dict((k.strip(), v) for k, _, v in (a.partition("=") for a in _args(m.group(3), 0)) if v)
        pos_args = [a for a in _args(m.group(3), 0) if "=" not in a]
        out, k = [], 0
        for piece in re.split(r"(\{[^{}]*\})", m.group(2)):
            if piece.startswith("{") and piece.endswith("}"):
                key = piece[1:-1].split(":")[0]
                val = kws.get(key) if key else (pos_args[k] if k < len(pos_args) else "")
                k += 0 if key else 1
                out += _var(val or key, src, pos, depth)
            elif piece:
                out.append(("lit", piece))
        return out
    m = re.match(r"""^[fF]("|')(.*)\1$""", expr, re.S)                   # Python f-string
    if m:
        return _interp(m.group(2), r"\{([^{}]*)\}", src, pos, depth)
    if expr.startswith("`") and expr.endswith("`"):                     # JS template / Go raw string
        return _interp(expr[1:-1], r"\$\{([^{}]*)\}", src, pos, depth)
    m = re.match(r"""^(?:fmt\.Sprintf|String\.format|format!|&format!)\s*\(\s*"((?:[^"\\]|\\.)*)"\s*(.*)\)$""", expr, re.S)
    if m:
        vals = [a for a in _args(m.group(2).lstrip(","), 0)]
        out, k = [], 0
        for piece in re.split(r"(%[-+#0-9.]*[sdvqxf]|\{[^{}]*\})", m.group(1)):
            if re.fullmatch(r"%[-+#0-9.]*[sdvqxf]|\{[^{}]*\}", piece or "x"):
                inner = piece[1:-1] if piece.startswith("{") and piece[1:-1].strip() else (vals[k] if k < len(vals) else "")
                k += 0 if piece.startswith("{") and piece[1:-1].strip() else 1
                out += _var(inner, src, pos, depth)
            elif piece:
                out.append(("lit", piece))
        return out
    terms = _split_plus(expr)
    if len(terms) > 1:
        out = []
        for t in terms:
            got = _parts(t, src, pos, depth + 1)
            out += got if got is not None else [("var", "")]
        return out
    if re.fullmatch(r"[A-Za-z_][\w.]*", expr):
        return _var(expr, src, pos, depth)
    return None


def _split_plus(expr: str) -> list[str]:
    out, depth, cur, q = [], 0, [], ""
    for c in expr:
        if q:
            q = "" if c == q else q
        elif c in "\"'`":
            q = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "+" and depth == 0:
            out.append("".join(cur).strip())
            cur = []
            continue
        cur.append(c)
    out.append("".join(cur).strip())
    return out


def _interp(body: str, hole: str, src: str, pos: int, depth: int) -> list:
    out, last = [], 0
    for m in re.finditer(hole, body):
        if m.start() > last:
            out.append(("lit", body[last:m.start()]))
        out += _var(m.group(1).split(":")[0].split("!")[0], src, pos, depth)
        last = m.end()
    if last < len(body):
        out.append(("lit", body[last:]))
    return out


def _var(name: str, src: str, pos: int, depth: int) -> list:
    """A name: its env var or config key, its constant value (nearest assignment above, or anywhere in the file), else
    a run-time part named after it."""
    name = name.strip()
    for rx in ENV:
        m = rx.search(name)
        if m:
            return [("var", m.group(1))]
    if not re.fullmatch(r"[A-Za-z_][\w.]*", name):
        return [("var", "")]
    short = name.split(".")[-1]
    pat = re.compile(r"(?m)(?:^|[\s(,{])(?:const\s+|let\s+|var\s+|final\s+|static\s+|private\s+|public\s+|String\s+)*"
                     + re.escape(short) + r"\s*(?::\s*[\w\[\]<>|. ]+)?\s*(?::=|=(?!=))\s*(.+?)\s*;?\s*$")
    before = [m for m in pat.finditer(src, 0, pos)]
    m = before[-1] if before else pat.search(src, pos)
    if m and not before and not re.match(r"\s*(?:const|let|var|final|static|private|public|String)\b|\S", m.group(0)):
        m = None        # below the call, only a declaration or a module-level name counts: not a JSX `id="x"` attribute
    if m and re.fullmatch(r"[\w.]*(?:env|Env|ENV)\w*\(", m.group(1)):     # an env helper whose arguments start on the next line
        nxt = re.match(r"""\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""", src[m.end():m.end() + 200])
        if nxt:
            return [("var", nxt.group(1))]
    if m and depth < 3:
        got = _parts(m.group(1), src, m.start(), depth + 1)
        if got:
            if all(k == "var" and not v for k, v in got):
                return [("var", short)]
            return got
    ann = re.search(r"""@Value\(\s*"\$\{([\w.\-]+)[^"]*"\s*\)\s*(?:private\s+|final\s+)*\w+\s+""" + re.escape(short) + r"\b", src)
    if ann:
        return [("var", ann.group(1))]
    return [("var", short)]


def _url(parts: list) -> tuple[str, str] | None:
    """(host_hint, path) from URL parts; None when it does not read as a URL."""
    hint, path, started = "", "", False
    for i, (k, v) in enumerate(parts):
        if k == "lit":
            if not started:
                m = re.match(r"^(?:https?|wss?)://([^/:?{]*)(?::\d+)?(.*)$", v)
                if m:
                    hint = hint or m.group(1)
                    v = m.group(2)
                elif v.startswith(":") and hint:
                    v = re.sub(r"^:\d*", "", v)
                if v.startswith("/"):
                    started = True
                elif v and not hint:
                    return None
            if started:
                path += v
        else:
            if started:
                path += "{}"
            elif not hint and v:
                hint = v
            elif not v and i == 0:
                hint = ""
            if not started and i > 0 and not v:
                path += ""
    if not started:
        return (hint, "") if hint else None
    path = path.split("?")[0].split("#")[0]
    path = re.sub(r"\{[^{}]*\}", "{}", path)
    path = re.sub(r"(?:\{\})+", "{}", path)
    return hint, path


def _name(parts: list | None, expr: str) -> str:
    if parts and all(k == "lit" for k, _ in parts):
        return "".join(v for _, v in parts)
    e = expr.strip()
    if re.fullmatch(r"[A-Za-z_][\w.]*", e):
        bits = [b for b in e.split(".") if b not in ("run", "self", "this", "class")]
        return bits[-1] if bits else ""
    return ""


def _consts_only(parts: list | None) -> bool:
    return bool(parts) and all(k == "lit" for k, _ in parts)


def find(root: Path, by_lang: dict[str, list[str]], settings: dict | None = None) -> tuple[list[dict], dict]:
    """Raw outbound calls ({kind, method, path, host_hint, file, line, language, lib}) and what was counted, not kept."""
    cfg = settings or {}
    limit = int(cfg.get("max_calls", MAX_CALLS))
    counts: Counter = Counter()
    calls: list[dict] = []
    task_names: set[str] = set()
    for f in by_lang.get("python", []):
        src = read_text(root / f) or ""
        if "task" in src:
            task_names.update(re.findall(r"@(?:\w+\.)*(?:task|shared_task)\b[^\n]*\n(?:\s*@[^\n]*\n)*\s*(?:async\s+)?def\s+(\w+)", src))
    for lang, files in sorted(by_lang.items()):
        mine = [r for r in rules() if lang in r["lang"]]
        if not mine:
            continue
        for f in files:
            if is_test_path(f):
                continue
            src = read_text(root / f)
            if not src:
                continue
            for r in mine:
                if r.get("needs") and not re.search(r["needs"], src):
                    continue
                for m in r["_re"].finditer(src):
                    if len(calls) >= limit:
                        counts["over_limit"] += 1
                        break
                    got = _one(r, m, src, task_names, bool(cfg.get("keep_runtime_urls")))
                    if isinstance(got, str):
                        counts[got] += 1
                        continue
                    line = src.count("\n", 0, m.start()) + 1
                    calls.append({**got, "file": f, "line": line, "language": lang})
    seen, out = set(), []
    for c in calls:     # two rules on one call (requests.get also fits the client rule): one call
        k = (c["file"], c["line"], c["kind"], c["path"])
        if k not in seen:
            seen.add(k)
            out.append(c)
    from . import workflow_starts       # names from constants elsewhere; starts through HTTP API wrappers
    return workflow_starts.extend(root, by_lang, out), {k: v for k, v in counts.items()}


def _one(r: dict, m: re.Match, src: str, task_names: set, keep_runtime: bool = False) -> dict | str:
    """One call, or why it is not kept. `keep_runtime` (the `keep_runtime_urls` setting, off by default; the
    architecture map sets it): an HTTP call whose address is a name known only at run time is kept with that NAME as
    `host_hint`, an empty or partial path and `no_constant_path`, so the map can ask where it goes (path:line)."""
    kind = r["kind"]
    if r.get("recv_not") and m.lastindex and re.search(r["recv_not"], m.group(1) or ""):
        return "route_registration"
    if r.get("field"):
        body = _args(src, m.end(), "}")
        expr = _key(body, [r["field"]])
        args = [expr] if expr else []
    else:
        args = _args(src, m.end() - (1 if r.get("config") else 0))
        if r.get("config") and args:
            args = _obj(args[0])
    if r.get("handler_not") and len(args) > 1 and re.search(r"=>|^(?:async\s+)?function\b|^\(\s*req\b", args[-1]):
        return "route_registration"
    method = ""
    if isinstance(r.get("method"), str):
        method = (m.group(int(r["method"][1:])) or "") if r["method"].startswith("$") else r["method"]
    if "method_arg" in r:
        a = args[r["method_arg"]] if len(args) > r["method_arg"] else ""
        mm = re.search(r"""(?i)\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b""", a)
        method = mm.group(1) if mm else "ANY"
    if r.get("options") and len(args) > r["options"]:
        mm = re.search(r"""method\s*:\s*['"](\w+)['"]""", args[r["options"]])
        method = mm.group(1) if mm else method
    if r.get("config"):
        mm = re.search(r"""method\s*:\s*['"](\w+)['"]""", ",".join(args))
        method = mm.group(1) if mm else method
    method = JAVA_VERB.get(method.lower(), method.upper()) if method else ""
    if r.get("name"):
        name = m.group(int(r["name"][1:]))
        if r.get("task_name") and name not in task_names:
            return "not_a_task"
        return {"kind": kind, "method": "", "path": name, "host_hint": "", "lib": kind}
    expr = _key(args, r.get("kw") or []) if r.get("config") else None
    if expr is None:
        pos = r.get("arg", 0)
        if pos == "first_name":
            expr = next((a for a in args[:2] if _consts_only(_parts(a, src, m.start()))), None)
            if expr is None:
                return "runtime_name"
        else:
            expr = args[pos] if isinstance(pos, int) and len(args) > pos and "=" not in args[pos][:12].replace("==", "") else None
            if expr is None and r.get("kw"):
                expr = _key(args, r["kw"])
    if not expr:
        return "unread"
    parts = _parts(expr, src, m.start())
    if kind == "http":
        got = _url(parts or [])
        if got is None and keep_runtime and parts and parts[0][0] == "var" and parts[0][1]:
            got = (parts[0][1], "")
        if got is None:
            return "not_a_url"
        hint, path = got
        if not path or not re.search(r"/[^/{}]+", path):
            # only a name that says it is an address (`service_url`, `baseURI`, `API_HOST`): `session.delete(bill)` and
            # `client.get(key)` are not HTTP calls
            if keep_runtime and hint and re.fullmatch(r"[A-Za-z_][\w.\-]*", hint) and \
                    re.search(r"(?i)ur[li]|endpoint|host|base|addr", hint):
                return {"kind": "http", "method": method or "ANY", "path": path[:300], "host_hint": hint[:120], "lib": "http",
                        "no_constant_path": True}
            return "no_constant_path"
        return {"kind": "http", "method": method or "ANY", "path": path[:300], "host_hint": hint[:120], "lib": "http"}
    if r.get("queue_url"):
        if not _consts_only(parts):
            return "runtime_name"
        name = "".join(v for _, v in parts).rstrip("/").rsplit("/", 1)[-1]
    else:
        name = _name(parts, expr)
        if kind == "publish" and not _consts_only(parts):
            return "runtime_name"
    if not name or len(name) > 200:
        return "runtime_name"
    return {"kind": kind, "method": "", "path": name, "host_hint": "", "lib": kind}


def proxies(raw: list[dict]) -> list[dict]:
    return [{"file": c["file"], "line": c["line"], "end_line": c["line"], "language": c["language"], "symbol": "",
             "kind": "call", "is_test": False, "_call": c} for c in raw]


def section(traced: list[dict], counted: dict) -> tuple[list[dict], dict]:
    """`outbound_calls` rows and the summary counts, after the trace filled each proxy's origins."""
    out = []
    for p in traced:
        c = dict(p["_call"])
        c["origins"] = [{"kind": o.get("kind"), "name": o.get("name"), "file": o.get("file")} for o in p.get("origins") or []][:5]
        c["symbol"] = p.get("symbol") or ""
        c.pop("language", None)
        out.append(c)
    summary = {"calls": len(out), "by_kind": dict(Counter(c["kind"] for c in out)), "not_kept": counted}
    return out, summary
