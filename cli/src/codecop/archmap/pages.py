"""Pages and the calls they make (parsed, no model).

A page is an HTML file a server hands out as it is (a directory given to a static-file server: `express.static("x")`,
`http.FileServer(http.Dir("x"))`, `static_folder=`, or a `public`, `static` or `www` directory with pages in it). Its
calls are the HTTP calls in its inline scripts (`$.getJSON`, `$.ajax({url, type})`, `$.get`, `$.post`, `fetch`, `axios`)
and in the functions of the scripts it includes (`<script src>`) that the page calls, followed through those scripts.
A call is linked to the route of the same repository it fits (`/basket` -> `POST /basket`); a call no route of the
repository serves is kept as a call to the outside, for the join across repositories.
"""

from __future__ import annotations

import os
import re
from collections import deque

from ..discover import outbound
from .join import fit, split_route, template
from .model import Map, at
from .reach import blank, match_close

CALL = re.compile(r"""(?<![\w$])(?:\$|jQuery)\s*\.\s*(getJSON|get|post|ajax)\s*\(|(?<![\w$.])(fetch)\s*\(|\baxios\s*\.\s*(get|post|put|patch|delete)\s*\(""")
STATIC = [re.compile(r"""express\.static\(\s*(?:path\.join\([^,]+,\s*)?["'`]([\w./\-]+)["'`]"""),
          re.compile(r"""http\.Dir\(\s*"([\w./\-]+)"\s*\)"""), re.compile(r"""static_folder\s*=\s*["']([\w./\-]+)["']""")]


def static_dirs(src) -> list[str]:
    out = []
    for f in src.files:
        if os.path.splitext(f)[1] not in (".js", ".ts", ".mjs", ".cjs", ".go", ".py"):
            continue
        for text in src.lines(f):
            for rx in STATIC:
                for m in rx.finditer(text):
                    d = os.path.normpath(os.path.join(os.path.dirname(f), m.group(1))).lstrip("./")
                    if d not in out:
                        out.append(d)
    if not out:
        for d in ("public", "static", "www"):
            if any(f.startswith(d + "/") and f.endswith(".html") for f in src.files):
                out.append(d)
    return out


class Page:
    def __init__(self, path: str, text: str, url: str):
        self.path, self.text, self.url = path, text, url
        self.code, self.bare = blank(text, "js")
        self.starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line_of(self, pos: int) -> int:
        import bisect
        return bisect.bisect_right(self.starts, pos)


def _url(expr: str, code: str, pos: int, base: str) -> tuple[str, bool]:
    """(path template, has a constant part) of a URL expression in a page; relative paths against the page's directory."""
    expr = expr.strip()
    parts = outbound._parts(expr, code, pos)
    if not parts:
        return "", False
    path = ""
    for k, v in parts:
        path += v if k == "lit" else "{}"
    path = path.split("?")[0].split("#")[0]
    if re.match(r"^(?:https?:)?//", path):
        path = "/" + path.split("//", 1)[1].split("/", 1)[-1]
    if not path.startswith("/") and not path.startswith("{}"):
        path = os.path.normpath(os.path.join("/" + base, path)) if path else ""
    path = re.sub(r"(?:\{\})+", "{}", path)
    return path, bool(re.search(r"/[^/{}]+", path))


def _calls_in(text: str, code: str, bare: str, lo: int, hi: int, base: str) -> list[dict]:
    out = []
    for m in CALL.finditer(bare, lo, hi):
        kind = m.group(1) or m.group(2) or m.group(3)
        args = outbound._args(code, m.end())
        if not args:
            continue
        method = {"getJSON": "GET", "get": "GET", "post": "POST", "fetch": "GET"}.get(kind, (kind or "").upper())
        expr = args[0]
        if kind == "ajax" or args[0].strip().startswith("{"):
            kv = outbound._args(args[0].strip(), 1, "}") if args[0].strip().startswith("{") else []
            expr = outbound._key(kv, ["url"]) or ""
            meth = outbound._key(kv, ["type", "method"])
            if meth:
                mm = re.match(r"""\s*["'](\w+)["']""", meth)
                method = mm.group(1).upper() if mm else method
            if kind == "ajax" and not meth:
                method = "GET"
        if kind == "fetch" and len(args) > 1:
            mm = re.search(r"""method\s*:\s*["'](\w+)["']""", args[1])
            method = mm.group(1).upper() if mm else method
        if not expr:
            continue
        path, const = _url(expr, code, m.start(), base)
        out.append({"method": method, "path": path, "const": const, "expr": expr.strip()[:80], "pos": m.start()})
    return out


ROUTER = re.compile(r"(\w+)\s*=\s*(?:createTRPCRouter|router|t\.router|createRouter)\s*\(\s*\{")
RPC_CALL = re.compile(r"(?<![\w$.])(\w+)\.((?:\w+\.)+?)(useQuery|useMutation|useInfiniteQuery|useSuspenseQuery|"
                      r"useSuspenseInfiniteQuery|query|mutate|mutateAsync|queryOptions|mutationOptions)\s*\(")
IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)["']([^"']+)["']""")


def rpc_paths(src) -> dict[str, str]:
    """Procedure path (`groups.stats.overview`) -> the procedure's name, from the nested router objects."""
    routers: dict[str, dict[str, str]] = {}
    for f in src.code_files(".ts"):
        text = "\n".join(src.lines(f))
        if "outer" not in text:
            continue
        for m in ROUTER.finditer(text):
            close = match_close(text, m.end() - 1, "{", "}")
            body = text[m.end():close]
            pairs = {}
            for k in re.finditer(r"(?:^|,)\s*(\w+)\s*(?::\s*([\w.]+))?\s*(?=,|$)", re.sub(r"//[^\n]*", "", body).strip()):
                pairs[k.group(1)] = (k.group(2) or k.group(1)).split(".")[-1]
            routers[m.group(1)] = pairs
    used = {v for r in routers.values() for v in r.values()}
    out: dict[str, str] = {}

    def walk(name: str, prefix: str, depth: int):
        for k, v in routers.get(name, {}).items():
            if v in routers and depth < 8:
                walk(v, prefix + k + ".", depth + 1)
            else:
                out[prefix + k] = v
    for root in [r for r in routers if r not in used]:
        walk(root, "", 0)
    return out


def rpc_calls(m: Map, src, rp) -> dict:
    """Pages to procedures: the procedure calls (`trpc.groups.stats.overview.useQuery`) in a page's file and every
    file it imports, linked to the procedure's entry point."""
    paths = rpc_paths(src)
    if not paths:
        return {}
    procs = {}
    for e in m.of_type("entry"):
        name = e["name"].split(" ", 1)[-1]
        procs.setdefault(name, e)
    from ..discover.tsresolve import Resolver
    res = Resolver(src.root, src.files)
    counts = {"pages": 0, "calls": 0}
    found: dict[str, list[tuple[str, int, str]]] = {}

    def calls_in(f: str) -> list[tuple[str, int, str]]:
        if f not in found:
            got = []
            for i, text in enumerate(src.lines(f)):
                for c in RPC_CALL.finditer(text):
                    p = c.group(2).rstrip(".")
                    if p in paths:
                        got.append((f, i + 1, p))
            found[f] = got
        return found[f]

    for e in [x for x in m.of_type("entry") if x["kind"] in ("page", "layout")]:
        start = e["at"].rpartition(":")[0]
        seen, todo, hits = {start}, [(start, 0)], []
        while todo:
            f, depth = todo.pop()
            hits += [(h, f) for h in calls_in(f)]
            if depth >= 8:
                continue
            for spec in IMPORT.findall("\n".join(src.lines(f))):
                g = res.resolve(f, spec)
                if g and g not in seen and not g.endswith(".d.ts") and "node_modules" not in g:
                    seen.add(g)
                    todo.append((g, depth + 1))
        if not hits:
            continue
        counts["pages"] += 1
        for (f, line, p), _ in hits:
            target = procs.get(paths[p])
            if target is None:
                continue
            m.link({"type": "calls", "from": e["id"], "to": target["id"], "op": p, "at": at(f, line), "found": "parsed",
                    "match": "procedure path in the router tree"})
            if {"calls": target["id"]} not in e["effects"]:
                e["effects"].append({"calls": target["id"]})
            counts["calls"] += 1
    return counts


def served_routes(m: Map, ix) -> list[tuple]:
    """(method, path template, prefix route, entry) of every route of the map. A route of a server that puts a global
    prefix and a URI version before its routes (`app.setGlobalPrefix('api')`, `enableVersioning({type: URI,
    defaultVersion: '1'})`, a handler's `@Version('2')` or `VERSION_NEUTRAL`) is listed at the path it is served at."""
    prefix, version = "", ""
    for fo in ix.files.values():
        g = re.search(r"""\.setGlobalPrefix\(\s*["'`]([^"'`]*)["'`]""", fo.code)
        if g:
            prefix = g.group(1).strip("/")
        v = re.search(r"\.enableVersioning\(\s*\{([^}]*)\}", fo.code)
        if v and ("URI" in v.group(1) or "type" not in v.group(1)):
            d = re.search(r"""defaultVersion\s*:\s*\[?\s*["'`](\w+)["'`]""", v.group(1))
            version = d.group(1) if d else version
    out = []
    for e in m.of_type("entry"):
        if e["kind"] != "endpoint":
            continue
        meth, path = split_route(e["name"])
        if not path.startswith("/"):
            continue
        pre = path.endswith("*") or bool((e.get("trigger") or {}).get("prefix"))
        out.append((meth, template(path.rstrip("*")), pre, e))
        if not (prefix or version):
            continue
        ver = version
        file, _, line = (e.get("trigger") or {}).get("at", e.get("at", "")).rpartition(":")
        fo = ix.files.get(file)
        if fo is not None and line.isdigit():
            n = int(line)
            head = "\n".join(fo.code[fo.pos_of(max(1, n - 8)):fo.pos_of(n + 1)].splitlines()[-9:])
            cls = re.search(r"""@Controller\(\s*\{[^}]*\bversion\s*:\s*["'`](\w+)["'`]""", fo.code)
            ver = cls.group(1) if cls else ver
            vm = re.findall(r"""@Version\(\s*(?:["'`](\w+)["'`]|(VERSION_NEUTRAL))""", head)
            if vm:
                ver = vm[-1][0]
        full = "/".join(x for x in ("", prefix, "v" + ver if ver else "") if x) + path
        out.append((meth, template(full.rstrip("*")), pre, e))
    return out


# -- Branches a route's mode settles: `if (mode === 'x')`, `mode === 'x' && a ? b : c` ---------------------------------
COMPARE = re.compile(r"""([\w$.?\[\]'"]+?)\s*(===|!==|==|!=)\s*(["'])([^"'\n]*)\3|(["'])([^"'\n]*)\5\s*(===|!==|==|!=)\s*([\w$.?]+)""")


def _split_top(expr: str, op: str) -> list[str]:
    out, depth, start, i = [], 0, 0, 0
    while i < len(expr):
        c = expr[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and expr.startswith(op, i):
            out.append(expr[start:i])
            start = i + len(op)
            i += len(op)
            continue
        i += 1
    return out + [expr[start:]]


def _eval(expr: str, value) -> bool | None:
    """A condition under the route's modes: `value(name)` -> (known, literal); True, False, or None (cannot tell)."""
    expr = expr.strip()
    while expr.startswith("(") and match_close(expr, 0) == len(expr) - 1:
        expr = expr[1:-1].strip()
    parts = _split_top(expr, "||")
    if len(parts) > 1:
        got = [_eval(p, value) for p in parts]
        return True if True in got else (False if all(g is False for g in got) else None)
    parts = _split_top(expr, "&&")
    if len(parts) > 1:
        got = [_eval(p, value) for p in parts]
        return False if False in got else (True if all(g is True for g in got) else None)
    if expr.startswith("!") and not expr.startswith("!="):
        got = _eval(expr[1:], value)
        return None if got is None else not got
    if re.fullmatch(r"[\w$.]+", expr):       # a flag: its truthiness
        known, v = value(expr)
        return bool(v) if known else None
    m = COMPARE.fullmatch(expr)
    if not m:
        return None
    name, op, lit = (m.group(1), m.group(2), m.group(4)) if m.group(1) else (m.group(8), m.group(7), m.group(6))
    known, v = value(name.replace("?.", "."))
    if not known:
        return None
    return (v == lit) == (op in ("===", "=="))


def _stmt_end(s: str, i: int) -> int:
    """End (inclusive) of the statement starting at i: a block, an `if` with its else chain, or up to `;`."""
    while i < len(s) and s[i] in " \t\r\n":
        i += 1
    if s.startswith("{", i):
        return match_close(s, i, "{", "}")
    m = re.match(r"if\s*\(", s[i:i + 20])
    if m:
        pc = match_close(s, i + m.end() - 1)
        if pc < 0:
            return -1
        e = _stmt_end(s, pc + 1)
        k = e + 1
        while 0 < k < len(s) and s[k] in " \t\r\n":
            k += 1
        if e > 0 and re.match(r"else\b", s[k:k + 5]):
            return _stmt_end(s, k + 4)
        return e
    j = s.find(";", i)
    return j if j >= 0 else len(s) - 1


def _expr_end(s: str, i: int) -> int:
    """End of the statement holding i: the `;` at its own depth, or the bracket that closes around it."""
    depth = 0
    while i < len(s):
        c = s[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
        elif c == ";" and depth == 0:
            return i
        i += 1
    return len(s)


def _inside(spans, pos: int) -> bool:
    return any(a <= pos < b for a, b in spans)


def branches(fo) -> list[dict]:
    """The `if`/`else` statements and `?:` expressions of a file: {cond, then: (a, b), else: (a, b) | None, rest: (a, b) |
    None (what follows an `if` whose branch ends in return or throw, to the end of its block), line}."""
    s, out = fo.bare, []
    for m in re.finditer(r"(?<![\w$.])if\s*\(", s):
        pc = match_close(s, m.end() - 1)
        if pc < 0:
            continue
        a = pc + 1
        while a < len(s) and s[a] in " \t\r\n":
            a += 1
        b = _stmt_end(s, a)
        if b < 0:
            continue
        k = b + 1
        while k < len(s) and s[k] in " \t\r\n":
            k += 1
        els = None
        if re.match(r"else\b", s[k:k + 5]):
            e = _stmt_end(s, k + 4)
            els = (k + 4, e + 1) if e > 0 else None
        rest = None
        body = fo.code[a + 1:b] if s[a] == "{" else fo.code[a:b + 1]
        if els is None and re.search(r"(?:^|[;{}])\s*(?:return|throw)\b[^;{}]*;?\s*$", body.strip()):
            depth, j = 0, m.start() - 1
            while j >= 0:
                if s[j] == "}":
                    depth += 1
                elif s[j] == "{":
                    if depth == 0:
                        break
                    depth -= 1
                j -= 1
            close = match_close(s, j, "{", "}") if j >= 0 else -1
            rest = (b + 1, close) if close > b else None
        out.append({"cond": fo.code[m.end():pc], "then": (a, b + 1), "else": els, "rest": rest, "line": fo.line_of(m.start())})
    for m in re.finditer(r"(?<![?.])\?(?![?.:])", s):
        i = m.start()
        depth, j = 0, i - 1
        while j >= 0:
            c = s[j]
            if c in ")]}":
                depth += 1
            elif c in "([{":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0:
                if c in ";,?" or (c == ">" and s[j - 1] == "=") or (c == ":" and s[j - 1] != ":" and s[j + 1] != ":"):
                    break
                if c == "=" and s[j - 1] not in "=!<>" and s[j + 1] not in "=>":
                    break
                if s[j:j + 6] == "return" and not re.match(r"[\w$]", s[j - 1:j] or " ") and not re.match(r"[\w$]", s[j + 6:j + 7] or " "):
                    j += 5
                    break
            j -= 1
        cond = fo.code[j + 1:i].strip()
        if not (COMPARE.search(cond) or re.fullmatch(r"!?\s*[A-Za-z_$][\w$.]*", cond)):
            continue
        depth, nest, k = 0, 0, i + 1
        colon = end = -1
        while k < len(s):
            c = s[k]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    end = k
                    break
                depth -= 1
            elif depth == 0 and c == "?" and s[k + 1] not in ".?" and s[k - 1] != "?":
                nest += 1
            elif depth == 0 and c == ":" and colon < 0:
                if nest:
                    nest -= 1
                else:
                    colon = k
            elif depth == 0 and c in ";," and colon >= 0:
                end = k
                break
            k += 1
        if colon < 0:
            continue
        end = end if end >= 0 else len(s)
        out.append({"cond": cond, "then": (i + 1, colon), "else": (colon + 1, end), "rest": None, "line": fo.line_of(i)})
    return out


def mode_vars(fo) -> dict[str, str]:
    """Names a component gives to its route's data (`const mode = this.route.snapshot.data.mode`): name -> data key."""
    out = {}
    src = r"this\s*\.\s*\w+\s*\.\s*snapshot\s*\.\s*data"
    for m in re.finditer(rf"(?:\b(?:const|let|var)\s+|\bthis\s*\.\s*)(\w+)\s*(?::\s*[\w<>|\s]+?)?=\s*{src}\s*(?:\??\.\s*(\w+)|\[\s*['\"](\w+)['\"]\s*\])", fo.code):
        out[m.group(1)] = m.group(2) or m.group(3)
        out["this." + m.group(1)] = m.group(2) or m.group(3)
    for m in re.finditer(rf"\b(?:const|let|var)\s*\{{([^}}]*)\}}\s*=\s*{src}\b(?!\s*[.\[])", fo.code):
        for n in re.findall(r"(\w+)(?:\s*:\s*(\w+))?", m.group(1)):
            out[n[1] or n[0]] = n[0]
    return out


def mode_regions(fo, data: dict) -> tuple[list[tuple[int, int]], list[dict]]:
    """(dead, open) of a component's file for one route: the char ranges a branch on the route's `data` never runs,
    and the branches on a mode the code cannot settle here ({range, cond, holds, line}: a variable compared to two or
    more literals in this file, like `this.mode === 'create'`)."""
    names = mode_vars(fo)
    direct = re.compile(r"this\s*\.\s*\w+\s*\.\s*snapshot\s*\.\s*data\s*\.\s*(\w+)$")

    def value(name: str):
        key = names.get(name)
        if key is None:
            dm = direct.search(name)
            key = dm.group(1) if dm else None
        if key is None:
            return False, None
        return True, data.get(key)
    lits: dict[str, set[str]] = {}
    for m in COMPARE.finditer(fo.code):
        name = (m.group(1) or m.group(8)).replace("?.", ".")
        lits.setdefault(name, set()).add(m.group(4) if m.group(1) else m.group(6))
    switch = {n for n, v in lits.items() if len(v) >= 2 and n.startswith("this.") and n not in names and not direct.search(n)}
    dead, open_ = [], []
    for b in branches(fo):
        got = _eval(b["cond"], value)
        if got is False:
            dead.append(b["then"])
        elif got is True:
            if b["else"]:
                dead.append(b["else"])
            if b["rest"]:
                dead.append(b["rest"])
        elif any((m.group(1) or m.group(8) or "").replace("?.", ".") in switch for m in COMPARE.finditer(b["cond"])):
            cond = " ".join(b["cond"].split())
            open_.append({"range": b["then"], "cond": cond, "holds": True, "line": b["line"]})
            if b["else"]:
                open_.append({"range": b["else"], "cond": cond, "holds": False, "line": b["line"]})
            if b["rest"]:
                open_.append({"range": b["rest"], "cond": cond, "holds": False, "line": b["line"]})
    return dead, open_


LIFECYCLE = {"constructor", "ngOnInit", "ngOnChanges", "ngDoCheck", "ngAfterContentInit", "ngAfterContentChecked",
             "ngAfterViewInit", "ngAfterViewChecked", "ngOnDestroy"}


# -- Angular: routed components, the components they render, and the HTTP calls their code reaches -------------------
COMPONENT = re.compile(r"@Component\s*\(\s*\{")
HTTP_CALL = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*\.\s*(get|post|put|patch|delete|head)\s*(?:<[^;()]*?>)?\s*\(")
ROUTES = re.compile(r"\b(\w+)\s*:\s*Routes\s*=\s*\[")


def _items(text: str, i: int, close: str) -> list[str]:
    """Top-level items from position i (just after the opening bracket) to the matching close; no length cap."""
    out, depth, start, q, n = [], 0, i, "", len(text)
    while i < n:
        c = text[i]
        if q:
            if c == "\\":
                i += 1
            elif c == q:
                q = ""
        elif c in "\"'`":
            q = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            out.append(text[start:i].strip())
            start = i + 1
        i += 1
    if text[start:i].strip():
        out.append(text[start:i].strip())
    return out


def _obj_keys(text: str) -> dict[str, str]:
    """Top-level `key: value` pairs of an object literal's text (`{...}`)."""
    out = {}
    text = text.strip()
    for a in (_items(text, 1, "}") if text.startswith("{") else []):
        km = re.match(r"""\s*["']?([\w$]+)["']?\s*:\s*(.*)$""", a, re.S)
        if km:
            out[km.group(1)] = km.group(2).strip()
        elif re.fullmatch(r"\s*[\w$]+\s*", a):
            out[a.strip()] = a.strip()
    return out


class Angular:
    def __init__(self, ix, src):
        from ..discover.tsresolve import Resolver
        self.ix, self.src = ix, src
        self.res = Resolver(src.root, src.files)
        self.comps: dict[str, dict] = {}          # class -> {file, template, line}
        self.selectors: dict[str, str] = {}       # element or attribute selector -> class
        self.objects: dict[str, str] = {}         # exported object literal name -> its text (route path constants)
        self.regions: dict[tuple, tuple] = {}     # (file, route data) -> mode_regions
        self.branch_cache: dict[str, list] = {}
        for f, fo in ix.files.items():
            if not f.endswith(".ts"):
                continue
            for cm in COMPONENT.finditer(fo.bare):
                close = match_close(fo.bare, cm.end() - 1, "{", "}")
                if close < 0:
                    continue
                meta = _obj_keys(fo.code[cm.end() - 1:close + 1])
                cls = re.search(r"\bclass\s+(\w+)", fo.bare[close:close + 400])
                if not cls:
                    continue
                tpl = ""
                if meta.get("templateUrl"):
                    t = _lit(meta["templateUrl"])
                    tf = os.path.normpath(os.path.join(os.path.dirname(f), t)) if t else ""
                    tpl = "\n".join(src.lines(tf)) if tf in set(src.files) else ""
                elif meta.get("template"):
                    tpl = meta["template"]
                self.comps[cls.group(1)] = {"file": f, "template": tpl, "line": fo.line_of(cls.start() + close)}
                for sel in re.findall(r"""[\w\-\[\]=]+""", _lit(meta.get("selector", "")) or ""):
                    self.selectors[sel.strip("[]").split("=")[0]] = cls.group(1)
            for om in re.finditer(r"\bexport\s+const\s+(\w+)\s*(?::\s*[\w<>]+\s*)?=\s*\{", fo.bare):
                close = match_close(fo.bare, om.end() - 1, "{", "}")
                if close > 0:
                    self.objects[om.group(1)] = fo.code[om.end() - 1:close + 1]

    def branches_of(self, fo) -> list[dict]:
        if fo.path not in self.branch_cache:
            self.branch_cache[fo.path] = branches(fo)
        return self.branch_cache[fo.path]

    def rendered(self, cls: str) -> set[str]:
        """Components a component's template renders: element tags and attribute selectors."""
        c = self.comps[cls]
        out = set()
        for tag in re.findall(r"<([a-z][\w\-]*)", c["template"]):
            if tag in self.selectors:
                out.add(self.selectors[tag])
        for attr in re.findall(r"""\s\[?([a-zA-Z][\w\-]*)\]?(?=[\s=>/])""", " ".join(re.findall(r"<[a-z][^>]*>", c["template"]))):
            if attr in self.selectors:
                out.add(self.selectors[attr])
        out.discard(cls)
        return out

    def entry_defs(self, cls: str) -> list:
        """The methods of a component that something outside its own code can run: lifecycle hooks, the constructor,
        what the template names, field initialisers; a method only its own code calls (`this.open()`) is reached
        through its callers, so a branch that never runs does not reach it."""
        c = self.comps[cls]
        fo = self.ix.files[c["file"]]
        mine = [self.ix.defs[i] for i in self.ix.by_file.get(c["file"], ()) if self.ix.defs[i].owner == cls]
        out = []
        for d in mine:
            if any(o.start < d.start and d.end <= o.end for o in mine if o is not d):
                continue        # written inside another method: part of it
            if d.name and d.name not in LIFECYCLE and not re.search(rf"\b{re.escape(d.name)}\b", c["template"]):
                uses = [u for u in re.finditer(rf"\bthis\s*\.\s*{re.escape(d.name)}\b(\s*(?:<[^<>()]*>)?\s*\()?", fo.bare)]
                head = fo.bare[max(0, d.start - 400):d.start]
                if uses and all(u.group(1) for u in uses) and not re.search(r"@HostListener\([^)]*\)\s*(?:\w+\s+)*\w+\s*\([^)]*\)[^{;]*$", head):
                    continue
            out.append(d)
        return out

    def path_of(self, expr: str, aliases: dict[str, str]) -> str:
        """The URL segment a route's `path:` gives: a literal, or a constant object's member (`routes.a.sub.b.path`)."""
        lit = _lit(expr)
        if lit is not None:
            return lit
        parts = expr.strip().split(".")
        if parts[0] in aliases:
            parts = aliases[parts[0]].split(".") + parts[1:]
        text = self.objects.get(parts[0])
        for p in parts[1:]:
            if text is None:
                break
            v = _obj_keys(text).get(p)
            text = v if v is not None else None
        got = _lit(text) if text is not None else None
        return got if got is not None else "{" + expr.strip() + "}"

    def routes(self) -> list[dict]:
        """Every routed component, from the route arrays reached from the roots: {url, cls, where, data (the route's
        literal `data`, a component-less parent's included), guards (`canActivate`/`canMatch` of the route and its
        parents), parents [(component, its data)] (the components a child route renders inside)}."""
        arrays: dict[tuple[str, str], tuple[int, int]] = {}
        loaded = set()
        for f, fo in self.ix.files.items():
            for rm in ROUTES.finditer(fo.bare):
                close = match_close(fo.bare, rm.end() - 1, "[", "]")
                if close > 0:
                    arrays[(f, rm.group(1))] = (rm.end() - 1, close)
            for lm in re.finditer(r"""loadChildren\s*:\s*\(\s*\)\s*=>\s*import\(\s*["']([^"']+)["']\s*\)\s*\.then\(\s*\(?\s*(\w+)\s*\)?\s*=>\s*\2\.(\w+)""", fo.code):
                g = self.res.resolve(f, lm.group(1))
                if g:
                    loaded.add((g, lm.group(3)))
        out: list[dict] = []

        def walk(f: str, a: int, b: int, prefix: str, depth: int, up: dict):
            fo = self.ix.files[f]
            aliases = {}
            for dm in re.finditer(r"\bconst\s*\{([^}]*)\}\s*=\s*([\w.]+)\s*;", fo.code):
                for n in re.findall(r"\w+", dm.group(1)):
                    aliases[n] = dm.group(2) + "." + n
            for item in _items(fo.code, a + 1, "]"):
                if not item.startswith("{"):
                    continue
                kv = _obj_keys(item)
                seg = self.path_of(kv.get("path", "''"), aliases)
                url = "/".join(x for x in (prefix.rstrip("/"), seg) if x) or "/"
                url = url if url.startswith("/") else "/" + url
                where = at(f, fo.line_of(fo.code.find(item, a)))
                comp = kv.get("component")
                lc = re.search(r"""import\(\s*["']([^"']+)["']\s*\)\s*\.then\(\s*\(?\s*(\w+)\s*\)?\s*=>\s*\2\.(\w+)""", kv.get("loadComponent", ""))
                if lc:
                    comp = lc.group(3)
                comp = comp.strip() if comp and comp.strip() in self.comps else ""
                data = {**(up["data"] if not up["comp"] else {}),
                        **{k: _lit(v) for k, v in _obj_keys(kv.get("data", "")).items() if _lit(v) is not None}}
                guards = up["guards"] + [g for k in ("canActivate", "canMatch", "canActivateChild")
                                         for g in re.findall(r"\b([A-Z]\w*)\b", kv.get(k, ""))]
                if comp:
                    out.append({"url": url, "cls": comp, "where": where, "data": data, "guards": guards,
                                "parents": list(up["parents"])})
                down = {"data": data, "guards": guards, "comp": comp,
                        "parents": up["parents"] + ([(comp, data)] if comp else [])}
                if "children" in kv and kv["children"].startswith("[") and depth < 12:
                    pos = fo.code.find(kv["children"], a)
                    if pos >= 0:
                        walk(f, pos, match_close(fo.code, pos, "[", "]"), url, depth + 1, down)
                lch = re.search(r"""import\(\s*["']([^"']+)["']\s*\)\s*\.then\(\s*\(?\s*(\w+)\s*\)?\s*=>\s*\2\.(\w+)""", kv.get("loadChildren", ""))
                if lch and depth < 12:
                    g = self.res.resolve(f, lch.group(1))
                    if (g, lch.group(3)) in arrays:
                        walk(g, *arrays[(g, lch.group(3))], url, depth + 1, down)
        for (f, name), (a, b) in arrays.items():
            if (f, name) not in loaded:
                walk(f, a, b, "", 0, {"data": {}, "guards": [], "comp": "", "parents": []})
        return out

    def calls(self) -> list[dict]:
        """HTTP calls made through an HTTP client field (`this.http.get<T>(url)`, the field typed or injected HttpClient)."""
        out = []
        for f, fo in self.ix.files.items():
            if "HttpClient" not in fo.text:
                continue
            for cm in HTTP_CALL.finditer(fo.bare):
                if fo.vars.get(cm.group(1)) != "HttpClient":
                    continue
                args = outbound._args(fo.code, cm.end())
                if not args:
                    continue
                path, const = _url(args[0], fo.code, cm.start(), "")
                out.append({"method": cm.group(2).upper(), "path": path, "const": const, "expr": args[0].strip()[:80],
                            "file": f, "line": fo.line_of(cm.start()), "pos": cm.start()})
        return out

    def bootstrapped(self) -> set[str]:
        """The root components (`bootstrapApplication(App, ...)`, `bootstrap: [App]`): rendered on every page."""
        out = set()
        for fo in self.ix.files.values():
            for m in re.finditer(r"\bbootstrapApplication\s*\(\s*(\w+)|\bbootstrap\s*:\s*\[\s*(\w+)", fo.bare):
                out.add(m.group(1) or m.group(2))
        return out & set(self.comps)

    def query_dialogs(self) -> dict[str, list[tuple[str, str, int]]]:
        """Dialogs a component opens when the URL has a query parameter (`this.route.queryParams.subscribe(({ id, dialog })
        => { if (id && dialog) this.openDialog(id) })`, `openDialog` calling `this.dialog.open(SomeDialog, ...)`):
        parameter -> [(the component listening, the dialog class, the line that opens it)]."""
        out: dict[str, list[tuple[str, str, int]]] = {}
        for cls, c in self.comps.items():
            fo = self.ix.files[c["file"]]
            s = fo.bare
            for qm in re.finditer(r"\.\s*queryParam(?:s|Map)\b", s):
                end = _expr_end(s, qm.end())
                region = fo.code[qm.start():end]
                params = set()
                for dm in re.finditer(r"\(\s*\{([^}]*)\}", region):
                    params |= {n.split(":")[0].strip() for n in dm.group(1).split(",") if n.strip()}
                params |= {a or b for a, b in re.findall(r"""\.get\(\s*['"](\w+)['"]\s*\)|\[\s*['"](\w+)['"]\s*\]""", region)}
                spans, seen, opened = [(qm.start(), end)], set(), []
                for _ in range(3):      # the methods the listener calls, two levels down
                    more = []
                    for a, b in spans:
                        for om in re.finditer(r"\.\s*open\s*(?:<[^()]*?>)?\s*\(\s*(\w+)", s[a:b]):
                            if om.group(1) in self.comps:
                                opened.append((om.group(1), fo.line_of(a + om.start())))
                        for cm in re.finditer(r"\bthis\s*\.\s*(\w+)\s*\(", s[a:b]):
                            if cm.group(1) in seen:
                                continue
                            seen.add(cm.group(1))
                            more += [(d.start, d.end) for d in (self.ix.defs[i] for i in self.ix.by_name.get(cm.group(1), ()))
                                     if d.owner == cls and d.file == fo.path]
                    spans = more
                for p in params:
                    for dlg, line in opened:
                        if (cls, dlg, line) not in out.setdefault(p, []):
                            out[p].append((cls, dlg, line))
        return out


SETS_QUERY = re.compile(r"""\bqueryParams\]?\s*[:=]\s*"?\s*\{""")


class PageWalk:
    """What one routed page runs: its component, the components a parent route renders it inside, its route guards,
    what their templates render, and the dialogs the reached code opens (by naming the dialog's class) or makes the
    root component open (a query parameter the root listens to). A branch on the route's `data` that this route never
    takes is not walked; a branch on a mode the code cannot settle is kept and said (`when`)."""

    def __init__(self, ng: Angular, route: dict, shells: dict, roots: set[str]):
        self.ng, self.ix, self.route, self.shells, self.roots = ng, ng.ix, route, shells, roots
        self.datas = {c: d for c, d in route["parents"]}
        self.datas[route["cls"]] = route["data"]
        self.regions: dict[str, tuple] = {}
        self.comps: dict[str, tuple] = {}       # component -> how it got on the page: ("route",), ("renders", c), ("opens", def id), ("query", p, shell, line)
        self.starts: list = []
        self.extra: dict[str, list] = {}         # file -> ranges a constant parameter rules out

    def region(self, file: str) -> tuple:
        if file not in self.regions:
            owner = next((c for c in self.datas if self.ng.comps[c]["file"] == file), None)
            data = self.datas.get(owner, {}) if owner else {}
            key = (file, tuple(sorted((k, str(v)) for k, v in data.items())))
            if key not in self.ng.regions:
                self.ng.regions[key] = mode_regions(self.ix.files[file], data)
            self.regions[file] = self.ng.regions[key]
        return self.regions[file]

    def add(self, cls: str, how: tuple) -> bool:
        if cls in self.comps or cls not in self.ng.comps:
            return False
        self.comps[cls] = how
        self.starts += self.ng.entry_defs(cls)
        for ch in self.ng.rendered(cls):
            self.add(ch, ("renders", cls))
        return True

    def walk(self) -> tuple[dict, dict]:
        ix = self.ix
        parent = {d.id: -1 for d in self.starts}
        pos_of: dict[int, int] = {}
        todo = deque((d, 0) for d in self.starts)
        while todo:
            d, depth = todo.popleft()
            if depth >= ix.depth:
                continue
            dead = self.dead(d.file)
            for recv, name, pos in ix.calls(d):
                if _inside(dead, pos):
                    continue
                for t in ix.targets(d, recv, name):
                    if t.id not in parent:
                        parent[t.id], pos_of[t.id] = d.id, pos
                        todo.append((t, depth + 1))
            for i in ix.by_file.get(d.file, ()):     # functions written inside a reached one are part of it
                n = ix.defs[i]
                if d.start < n.start < d.end and n.id not in parent and not _inside(dead, n.start):
                    parent[n.id], pos_of[n.id] = d.id, n.start
                    todo.append((n, depth))
        return parent, pos_of

    def run(self) -> tuple[dict, dict]:
        r = self.route
        for c, _ in r["parents"]:
            self.add(c, ("route",))
        self.add(r["cls"], ("route",))
        for g in r["guards"]:
            self.starts += [d for d in (self.ix.defs[i] for i in self.ix.by_file.get(self._file_of(g), ()))
                            if d.owner == g and d.name in ("canActivate", "canMatch", "canActivateChild")]
        files = {c["file"] for c in self.ng.comps.values()}
        for _ in range(8):
            parent, pos_of = self.walk()
            grew = False
            for did in list(parent):
                d = self.ix.defs[did]
                if d.file not in files:
                    continue
                fo, dead = self.ix.files[d.file], self.dead(d.file)
                for cm in re.finditer(r"\b([A-Z]\w+)\b", fo.bare[d.start:d.end]):
                    if cm.group(1) in self.ng.comps and not _inside(dead, d.start + cm.start()):
                        grew |= self.add(cm.group(1), ("opens", did))
            sets = set()
            for c in list(self.comps):
                sets |= _query_keys(self.ng.comps[c]["template"])
            for did in parent:
                d = self.ix.defs[did]
                if d.file in files:
                    sets |= _query_keys(self.ix.files[d.file].code[d.start:d.end])
            for p in sets:
                for shell, dlg, line in self.shells.get(p, ()):
                    if shell in self.roots or shell in self.comps:
                        grew |= self.add(dlg, ("query", p, shell, line))
            grew |= self.settle(parent)
            if not grew:
                return parent, pos_of
        return parent, pos_of

    def dead(self, file: str) -> list:
        return self.region(file)[0] + self.extra.get(file, [])

    def settle(self, parent: dict) -> bool:
        """Parameters a component's own method is always called with as the same literal (`this.open({ isUpdate: false })`
        at every reached call): the branches on them that cannot run are not walked. A method something outside the
        component's code can call (an entry method) is left open."""
        ix, entry = self.ix, {d.id for d in self.starts}
        extra: dict[str, list] = {}
        for did in parent:
            d = ix.defs[did]
            if not d.name or did in entry or d.owner not in self.comps or ix.files[d.file].path != self.ng.comps[d.owner]["file"]:
                continue
            fo = ix.files[d.file]
            sig = re.search(rf"\b{re.escape(d.name)}\s*\((.*)$", fo.code[max(0, d.start - 600):d.start], re.S)
            if not sig:
                continue
            ds = re.match(r"\s*\{([^{}]*)\}", sig.group(1))
            names = [x.split(":")[0].split("=")[0].strip() for x in ds.group(1).split(",")] if ds else d.params
            seen: dict[str, set] = {}
            sites = 0
            for cm in re.finditer(rf"\bthis\s*\.\s*{re.escape(d.name)}\s*\(", fo.bare):
                holder = ix.reached_by(parent, d.file, fo.line_of(cm.start()))
                if holder is None or _inside(self.dead(d.file), cm.start()):
                    continue
                sites += 1
                args = outbound._args(fo.code, cm.end())
                if ds:
                    kv = _obj_keys(args[0]) if args and args[0].strip().startswith("{") else {}
                    vals = {k: kv.get(k) for k in names}
                else:
                    vals = {k: (args[i] if i < len(args) else "undefined") for i, k in enumerate(names)}
                for k, v in vals.items():
                    seen.setdefault(k, set()).add((v or "").strip())
            consts = {}
            for k, vs in seen.items():
                v = vs.pop() if len(vs) == 1 else None
                if v in ("true", "false", "null", "undefined"):
                    consts[k] = v == "true"
                elif v is not None and _lit(v) is not None:
                    consts[k] = _lit(v)
            if not sites or not consts:
                continue
            for b in self.ng.branches_of(fo):
                if not (d.start <= b["then"][0] < d.end):
                    continue
                got = _eval(b["cond"], lambda n: (n in consts, consts.get(n)))
                if got is False:
                    extra.setdefault(d.file, []).append(b["then"])
                elif got is True:
                    extra.setdefault(d.file, []).extend(x for x in (b["else"], b["rest"]) if x)
        changed = extra != self.extra
        self.extra = extra
        return changed

    def _file_of(self, cls: str) -> str:
        for i in list(self.ix.by_name.get("canActivate", ())) + list(self.ix.by_name.get("canMatch", ())):
            if self.ix.defs[i].owner == cls:
                return self.ix.defs[i].file
        return ""

    def hits(self, calls: list[dict]) -> list[tuple[dict, list[str], list[dict]]]:
        """(call, via, when) of every HTTP call the page reaches."""
        parent, pos_of = self.run()
        out = []
        for c in calls:
            if _inside(self.dead(c["file"]), c["pos"]):
                continue
            did = self.ix.reached_by(parent, c["file"], c["line"])
            if did is None:
                continue
            via, when = self.trail(parent, pos_of, did, c["file"], c["pos"])
            out.append((c, via, when))
        return out

    def trail(self, parent: dict, pos_of: dict, did: int, file: str, pos: int) -> tuple[list[str], list[dict]]:
        """The names on the way to a definition, the way to the component that opened its component first; and the
        unsettled mode branches it passes."""
        path = self.ix.path(parent, did)
        steps = [(file, pos)] + [(self.ix.defs[parent[d.id]].file, pos_of[d.id]) for d in path if d.id in pos_of]
        names = [_name(d) for d in path if d.name]
        how = self.comps.get(path[0].owner) if path else None
        seen = set()
        while how and how[0] in ("opens", "renders", "query") and len(names) < 40:
            if how[0] == "renders":
                how = self.comps.get(how[1])
                continue
            if how[0] == "query":
                names = [f"{how[2]} on query parameter {how[1]}"] + names
                break
            if how[1] in seen:
                break
            seen.add(how[1])
            up = self.ix.path(parent, how[1])
            steps += [(self.ix.defs[parent[d.id]].file, pos_of[d.id]) for d in up if d.id in pos_of]
            names = [_name(d) for d in up if d.name] + names
            how = self.comps.get(up[0].owner) if up else None
        when = []
        for f, p in steps:
            for o in self.region(f)[1]:
                if o["range"][0] <= p < o["range"][1]:
                    w = {"if": o["cond"], "holds": o["holds"], "at": at(f, o["line"])}
                    if w not in when:
                        when.append(w)
        return names, when


def _query_keys(text: str) -> set[str]:
    """Query parameters a navigation sets to a constant (`queryParams: { dialog: true, id }` -> dialog)."""
    out = set()
    for m in SETS_QUERY.finditer(text):
        close = match_close(text, m.end() - 1, "{", "}")
        for k, v in _obj_keys(text[m.end() - 1:close + 1] if close > 0 else "").items():
            if v in ("true", "1") or _lit(v) is not None:
                out.add(k)
    return out


def angular(m: Map, src, rp, routes: list[tuple]) -> dict:
    """Routed Angular components as page entry points, linked to the routes their HTTP calls reach."""
    ix = rp.ix
    if not any("@angular/" in fo.text[:3000] for fo in ix.files.values() if fo.path.endswith(".ts")):
        return {}
    ng = Angular(ix, src)
    pages = ng.routes()
    calls = ng.calls()
    if not pages or not calls:
        return {}
    counts = {"pages": 0, "calls": 0, "to_route": 0, "outside": 0, "conditional": 0}
    shells, roots = ng.query_dialogs(), ng.bootstrapped()
    inner = {(r["url"], c) for r in pages for c, _ in r["parents"]}
    for r in pages:
        if (r["url"], r["cls"]) in inner:
            continue        # a parent whose child route has the same URL: the child's page holds both
        url, cls, where = r["url"], r["cls"], r["where"]
        hits = PageWalk(ng, r, shells, roots).hits(calls)
        if not hits:
            continue
        pid = m.id("entry", f"page:{url}")
        m.add({"id": pid, "type": "entry", "kind": "page", "name": f"page {url}", "trigger": {"route": url, "at": where},
               "reads": [], "effects": [], "logic": [], "at": at(ng.comps[cls]["file"], ng.comps[cls]["line"]),
               "component": cls, "found": "parsed"})
        counts["pages"] += 1
        for c, via, when in hits:
            counts["calls"] += 1
            best, target = 0, None
            if c["const"]:      # a host part in front (`${base}/api/x`) is the server's own when the rest fits
                cts = [template(c["path"])] + ([template(c["path"][2:])] if c["path"].startswith("{}/") else [])
                for meth, t, prefix, e in routes:
                    if meth not in ("ANY", c["method"]):
                        continue
                    q = max(fit(ct, t, prefix) for ct in cts)
                    if q > best:
                        best, target = q, e
            where_call = at(c["file"], c["line"])
            extra = {"via": via} if via else {}
            if when:        # a branch on a mode this route does not settle: one of the calls the page may make
                extra["when"] = when
                counts["conditional"] += 1
            if target is not None:
                m.link({"type": "calls", "from": pid, "to": target["id"], "op": target["name"], "at": where_call, "found": "parsed",
                        "match": "page call fits this route" + ("" if best >= 2 else " (prefix)"), **extra})
                counts["to_route"] += 1
                if {"calls": target["id"]} not in m.things[pid]["effects"]:
                    m.things[pid]["effects"].append({"calls": target["id"]})
                continue
            name = c["path"] if c["const"] else c["expr"]
            xid = m.id("external", name.strip("/") or "?")
            m.add({"id": xid, "type": "external", "name": name, "seen_as": ["http"], "connected": False, "at": where_call, "found": "parsed"})
            call = {"kind": "http", "method": c["method"], "host_hint": "", "path": c["path"] if c["const"] else ""}
            if not c["const"]:
                call["no_constant_path"] = True
            m.link({"type": "calls", "from": pid, "to": xid, "op": f"{c['method']} {name}", "at": where_call, "found": "parsed",
                    "call": call, **extra})
            counts["outside"] += 1
    return {"ng_" + k: v for k, v in counts.items()}


def _lit(text: str) -> str | None:
    """A string literal's text; an Angular `$localize` template's source text without its `:meaning@@id:` block."""
    mm = re.fullmatch(r"""\s*(?:\$localize\s*)?["'`](?:(?<=`):[^:`]*:)?([^"'`\n]*)["'`]\s*""", text or "")
    return mm.group(1) if mm else None


def _name(d) -> str:
    return f"{d.owner}.{d.name}" if d.owner and "$anon" not in d.owner else d.name


def apply(m: Map, inv: dict, src, rp) -> dict:
    """Page entry points and their calls, linked to the routes of this repository where one fits."""
    got = rpc_calls(m, src, rp)
    ix = rp.ix
    routes = served_routes(m, ix)
    got.update(angular(m, src, rp, routes))
    dirs = static_dirs(src)
    if not dirs:
        return got
    counts = {"pages": 0, "calls": 0, "to_route": 0, "outside": 0}
    script_calls: dict[str, dict[str, list[dict]]] = {}       # script file -> function -> calls
    script_uses: dict[str, dict[str, set[str]]] = {}
    for d in dirs:
        for f in src.files:
            if not (f.startswith(d + "/") and f.endswith(".html")):
                continue
            text = "\n".join(src.lines(f))
            pg = Page(f, text, "/" + f[len(d) + 1:])
            base = os.path.dirname(pg.url).lstrip("/")
            calls = _calls_in(text, pg.code, pg.bare, 0, len(text), base)
            for c in calls:
                c["at"] = at(f, pg.line_of(c["pos"]))
            scripts = []
            for s in re.findall(r"""<script[^>]*\bsrc=["']([^"']+)["']""", text):
                if s.startswith(("http:", "https:", "//")):
                    continue
                sf = os.path.normpath(os.path.join(d, s.lstrip("/")) if s.startswith("/") else os.path.join(os.path.dirname(f), s))
                if sf in ix.files and not sf.endswith(".min.js"):
                    scripts.append(sf)
            for sf in scripts:
                if sf not in script_calls:
                    script_calls[sf], script_uses[sf] = _script(ix, sf, base)
            named = set(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(", pg.bare)) | \
                set(re.findall(r"""on\w+\s*=\s*["'][^"']*?([A-Za-z_$][\w$]*)\s*\(""", text, re.I)) | \
                set(re.findall(r"""["']on\w+["']\s*,\s*["']\s*([A-Za-z_$][\w$]*)\s*\(""", text, re.I))
            seen, todo = set(), list(named)
            while todo:
                n = todo.pop()
                if n in seen:
                    continue
                seen.add(n)
                for sf in scripts:
                    for c in script_calls[sf].get(n, ()):
                        calls.append({**c, "through": n})
                    todo += list(script_uses[sf].get(n, ()))
            if not calls:
                continue
            pid = m.id("entry", f"page:{pg.url}")
            m.add({"id": pid, "type": "entry", "kind": "page", "name": f"page {pg.url}", "trigger": {"route": pg.url, "at": at(f, 1)},
                   "reads": [], "effects": [], "logic": [], "at": at(f, 1), "found": "parsed"})
            counts["pages"] += 1
            for c in calls:
                counts["calls"] += 1
                call = {"kind": "http", "method": c["method"], "host_hint": "", "path": c["path"]}
                if not c["const"]:
                    call["no_constant_path"] = True
                best, target = 0, None
                if c["const"]:
                    ct = template(c["path"])
                    for meth, t, prefix, e in routes:
                        if c["method"] not in ("ANY", "") and meth not in ("ANY", c["method"]):
                            continue
                        q = fit(ct, t, prefix)
                        if q > best:
                            best, target = q, e
                via = {"through": c["through"]} if c.get("through") else {}
                if target is not None:
                    m.link({"type": "calls", "from": pid, "to": target["id"], "op": target["name"], "at": c["at"], "found": "parsed",
                            "match": "page call fits this route" + ("" if best >= 2 else " (prefix)"), **via})
                    counts["to_route"] += 1
                    if {"calls": target["id"]} not in m.things[pid]["effects"]:
                        m.things[pid]["effects"].append({"calls": target["id"]})
                    continue
                if not c["const"]:
                    c["path"] = ""      # nothing constant: name the expression the URL comes from, not `{}`
                xid = m.id("external", (c["path"] or c["expr"]).strip("/") or "?")
                m.add({"id": xid, "type": "external", "name": c["path"] or c["expr"], "seen_as": ["http"], "connected": False,
                       "at": c["at"], "found": "parsed"})
                m.link({"type": "calls", "from": pid, "to": xid, "op": f"{c['method']} {c['path'] or c['expr']}", "at": c["at"],
                        "found": "parsed", "call": call, **via})
                counts["outside"] += 1
    return {**counts, **({"rpc_" + k: v for k, v in got.items()})}


def _script(ix, sf: str, base: str) -> tuple[dict, dict]:
    """A browser script's functions: the HTTP calls each makes, and the other functions of the script it calls."""
    fo = ix.files[sf]
    calls: dict[str, list[dict]] = {}
    uses: dict[str, set[str]] = {}
    for i in ix.by_file.get(sf, ()):
        d = ix.defs[i]
        if not d.name:
            continue
        inner = [ix.defs[j] for j in ix.by_file.get(sf, ()) if ix.defs[j].name and d.start < ix.defs[j].start < d.end]
        got = []
        for c in _calls_in(fo.text, fo.code, fo.bare, d.start, d.end, base):
            if any(n.start < c["pos"] < n.end for n in inner):
                continue
            got.append({**c, "at": at(sf, fo.line_of(c["pos"]))})
        calls[d.name] = got
        uses[d.name] = {n for _, n, _ in ix.calls(d)} & set(ix.by_name)
    return calls, uses
