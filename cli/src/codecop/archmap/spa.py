"""Pages of a single-page app and the API calls they make (parsed, no model).

Pages: React Router route trees, `<Route path=".." element={<Page />}>` nested in each other (a child's path is
joined to its parents'; an `index` route takes its parent's path) and route objects `{ path: "..", element: <Page /> }`.
A path that is not a literal keeps its expression in braces. The page's component is found through the routes file's
imports (`import Page from`, `lazy(() => import(".."))`).

Calls: client functions written once and used by many pages (generated OpenAPI clients such as orval's, or a project's
own api module): a function whose body calls `fetch` / `axios` (or a fetch wrapper, with or without a type argument)
with a URL from a template literal, or from a URL-builder
function of the same file that returns one (`getXUrl()`), is an operation (method, path); a function of the same file
that calls an operation (a React Query hook `useX`, `getXQueryOptions`) stands for it too. A page calls the operations
whose functions are named in its component's file or any file it imports (followed `spa_depth` imports deep; imported
but not rendered counts, as for tRPC pages). Each call is linked to the route of this repository it fits; one that fits
none stays a call to the outside for the join across repositories.
"""

from __future__ import annotations

import re

from .join import fit, split_route, template
from .model import Map, at

ROUTE_TAG = re.compile(r"<(/?)Route\b")
IMPORT_DEFAULT = re.compile(r"""\bimport\s+(\w+)\s*(?:,\s*\{[^}]*\})?\s+from\s+["']([^"']+)["']""")
IMPORT_NAMED = re.compile(r"""\bimport\s+(?:\w+\s*,\s*)?\{([^}]*)\}\s+from\s+["']([^"']+)["']""")
LAZY = re.compile(r"""\b(?:const|let)\s+(\w+)\s*=\s*(?:React\.)?lazy\(\s*(?:async\s*)?\([^)]*\)\s*=>\s*(?:\{[^}]*?)?import\(\s*["']([^"']+)["']""", re.S)
IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)["']([^"']+)["']""")
FUNC = re.compile(r"(?m)^export\s+(?:const|function|async\s+function)\s+(\w+)")
FETCH = re.compile(r"""(?<![\w$.])(?:fetch|axios(?:\.(get|post|put|patch|delete))?|\w*[Ff]etch\w*)\s*(?:<[^<>()]{0,200}>\s*)?\(\s*(?:(\w+)\s*\(|`([^`]*)`|["']([^"']+)["'])""")
TEMPLATE = re.compile(r"""`(/[^`]*)`|["'](/[^"'\s]*)["']""")
METHOD = re.compile(r"""\bmethod\s*:\s*['"](\w+)['"]""")


def _path(t: str) -> str:
    t = re.sub(r"\$\{[^}]*\}", "{}", t.split("?")[0].split("${stringified")[0])
    return t.rstrip("?") or "/"


def operations(src) -> tuple[dict[str, tuple[str, str, str]], dict[str, set[str]]]:
    """name -> (method, path, at) of each client operation; file -> the names defined in it that stand for one."""
    ops: dict[str, tuple[str, str, str]] = {}
    by_file: dict[str, set[str]] = {}
    for f in src.code_files(".ts"):
        if not f.endswith((".ts", ".tsx", ".js", ".jsx")) or "node_modules" in f:
            continue
        text = "\n".join(src.lines(f))
        if "fetch" not in text and "axios" not in text:
            continue
        starts = [(m.group(1), m.start()) for m in FUNC.finditer(text)]
        if not starts:
            continue
        bodies = {n: (s, starts[i + 1][1] if i + 1 < len(starts) else len(text)) for i, (n, s) in enumerate(starts)}
        url_of = {}
        for n, (s, e) in bodies.items():
            t = TEMPLATE.search(text, s, e)
            if t and n.lower().endswith(("url", "path")):
                url_of[n] = _path(t.group(1) or t.group(2))
        mine = {}
        for n, (s, e) in bodies.items():
            for c in FETCH.finditer(text, s, e):
                path = url_of.get(c.group(2) or "") or (_path(c.group(3)) if c.group(3) and c.group(3).startswith("/") else "") or \
                    (_path(c.group(4)) if c.group(4) else "")
                if not path.startswith("/"):
                    continue
                mm = METHOD.search(text, c.end(), min(e, c.end() + 400))
                method = (c.group(1) or (mm.group(1) if mm else "GET")).upper()
                mine[n] = (method, path, at(f, text.count("\n", 0, c.start()) + 1))
                break
        if not mine:
            continue
        called = {n: [c for c in re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*[(<]", text[s + len(n) + 8:e]) if c in bodies]
                  for n, (s, e) in bodies.items() if n not in mine}
        for _ in range(3):      # hooks and option builders of the same file that call an operation
            for n, cs in called.items():
                if n not in mine:
                    hit = next((c for c in cs if c in mine), None)
                    if hit:
                        mine[n] = mine[hit]
        ops.update(mine)
        by_file[f] = set(mine)
    return ops, by_file


def _routes(text: str, member=lambda expr: None) -> list[tuple[str, str, int]]:
    """(joined path, element component, offset) of each `<Route>` in a file, children joined to their parents."""
    out, stack = [], []
    for m in ROUTE_TAG.finditer(text):
        if m.group(1):          # </Route>
            if stack:
                stack.pop()
            continue
        close = _tag_end(text, m.end())
        if close < 0:
            continue
        tag = text[m.start():close + 1]
        p = re.search(r"""\bpath\s*=\s*(?:["']([^"']*)["']|\{([^}]*)\})""", tag)
        seg = (p.group(1) if p.group(1) is not None else member(p.group(2).strip()) or "{" + p.group(2).strip() + "}") if p else ""
        tag = re.sub(r"\bfallback\s*=\s*\{[^{}]*\}", "", tag)      # what shows while loading is not the page
        el = re.search(r"""\belement\s*=\s*\{[\s\S]*?<(?!Suspense\b|React\.Suspense\b|RequireAuth\b)([A-Z]\w*)""", tag)
        el = el or re.search(r"""\b(?:Component|component)\s*=\s*\{\s*([A-Z]\w*)""", tag)
        parent = stack[-1] if stack else ""
        full = seg if seg.startswith("/") else (parent.rstrip("/") + "/" + seg if seg else parent) if parent or seg else ""
        if el:
            out.append(("/" + full.lstrip("/") if full else "/", el.group(1), m.start()))
        if not tag.endswith("/>"):
            stack.append(full)
    return out


def _tag_end(text: str, i: int) -> int:
    depth, q = 0, ""
    while i < len(text):
        c = text[i]
        if q:
            if c == q:
                q = ""
        elif c in "\"'`":
            q = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif c == ">" and depth == 0:
            return i
        i += 1
    return -1


PROXY_FILE = re.compile(r"(^|/)((vite|vue|next|nuxt|astro|svelte)\.config\.\w+|webpack[\w.\-]*\.(js|ts|cjs|mjs)|setupProxy\.\w+|"
                        r"proxy\.conf\.(json|js)|package\.json|[\w.\-]*nginx[\w.\-]*\.conf(\.template)?|(default|site|app)\.conf(\.template)?)$")
PROXY_OBJ = re.compile(r"""["'](/[\w\-./]*)["']\s*:\s*\{([^{}]*)\}""")                 # "/api": { target: "..", rewrite }
PROXY_STR = re.compile(r"""["'](/[\w\-./]*)["']\s*:\s*["'`](https?://[^"'`\s]+)""")    # "/api": "http://.."
PROXY_MW = re.compile(r"""(?:["'](/[\w\-./]*)["']\s*,\s*)?createProxyMiddleware\(\s*(?:["'](/[\w\-./]*)["']\s*,\s*)?\{([^{}]*)\}""")
REWRITE = re.compile(r"""\bsource\s*:\s*["'](/[^"'():*]*)[^"']*["']\s*,\s*destination\s*:\s*["'`]([^"'`]+)""")
NGINX = re.compile(r"""\blocation\s+(?:[=^~]+\s*)?(/[^\s{]*)\s*\{([^}]*)\}""")
TARGET = re.compile(r"""\b["']?target["']?\s*:\s*[^,}\n]*?["'`]([^"'`\s]+)["'`]""")


def dev_proxies(src) -> list[dict]:
    """Where a front end's relative calls go: dev-server proxies (Vite, webpack / Vue CLI devServer, CRA `proxy` and
    setupProxy, Angular proxy.conf), Next rewrites and nginx `location .. proxy_pass`. One rule per path prefix:
    {dir: the config's folder (the files it serves), prefix, host of the target ("" when not a literal), strip, at}."""
    out = []
    for f in src.files:
        if not PROXY_FILE.search(f) or "node_modules" in f:
            continue
        text = "\n".join(src.lines(f))
        if "proxy" not in text.lower() and "destination" not in text:
            continue
        d = f.rsplit("/", 1)[0] if "/" in f else ""
        if f.endswith((".conf", ".template")):
            d = ""      # a deploy config serves the whole repository's front end
        got = []
        if f.endswith("package.json"):
            p = re.search(r'"proxy"\s*:\s*"([^"]+)"', text)
            if p:
                got.append(("/", p.group(1), False, p.start()))
        elif f.endswith((".conf", ".template")):
            for mm in NGINX.finditer(text):
                pp = re.search(r"\bproxy_pass\s+([^;\s]+)", mm.group(2))
                if pp:
                    got.append((mm.group(1), pp.group(1), bool(re.search(r"proxy_pass\s+\w+://[^/;\s]+/", mm.group(2))), mm.start()))
        else:
            objs = [(mm.group(1), mm.group(2), mm.start()) for mm in PROXY_OBJ.finditer(text)] + \
                [(mm.group(1) or mm.group(2), mm.group(3), mm.start()) for mm in PROXY_MW.finditer(text)]
            for prefix, body, pos in objs:
                t = TARGET.search(body)
                if t or "target" in body:
                    got.append((prefix or "/", t.group(1) if t else "", "rewrite" in body.lower(), pos))
            for mm in PROXY_STR.finditer(text):
                got.append((mm.group(1), mm.group(2), False, mm.start()))
            for mm in REWRITE.finditer(text):
                if re.match(r"\w+://", mm.group(2)):
                    got.append((mm.group(1), mm.group(2), not mm.group(2).split("://", 1)[1].partition("/")[2].startswith(mm.group(1).strip("/")), mm.start()))
        for prefix, target, strip, pos in got:
            host = re.sub(r"^\w+://", "", target).split("/")[0].split("@")[-1] if re.match(r"\w+://", target) else ""
            out.append({"dir": d, "prefix": prefix, "host": host, "strip": strip, "at": at(f, text.count("\n", 0, pos) + 1)})
    return out


def apply(m: Map, src, depth: int = 8) -> dict:
    rules = dev_proxies(src)
    if rules:
        m.product["dev_proxy"] = {"rules": rules}
    files = [f for f in src.code_files(".ts") if f.endswith((".tsx", ".jsx"))]
    route_files = [(f, "\n".join(src.lines(f))) for f in files]
    route_files = [(f, t) for f, t in route_files if "<Route" in t and "react-router" in t]
    if not route_files:
        return {}
    ops, op_files = operations(src)
    if not ops:
        return {}
    from ..discover.tsresolve import Resolver
    res = Resolver(src.root, src.files)
    routes = []
    for e in m.of_type("entry"):
        if e["kind"] == "endpoint":
            meth, path = split_route(e["name"])
            if path.startswith("/"):
                routes.append((meth, template(path.rstrip("*")), path.endswith("*") or bool((e.get("trigger") or {}).get("prefix")), e))
    found: dict[str, list[tuple[str, int, str]]] = {}
    deps: dict[str, list[str]] = {}
    names = set(ops)

    def calls_in(f: str) -> list[tuple[str, int, str]]:
        if f not in found:
            got = []
            text = "\n".join(src.lines(f))
            imported = set()
            for im in IMPORT_NAMED.finditer(text):
                imported |= {x.strip().split(" as ")[-1].strip() for x in im.group(1).split(",")} & names
            for n in imported:
                for c in re.finditer(r"(?<![\w$.])" + re.escape(n) + r"\s*[(<]", text):
                    got.append((f, text.count("\n", 0, c.start()) + 1, n))
            found[f] = got
        return found[f]
    counts = {"pages": 0, "calls": 0, "to_route": 0, "outside": 0}
    for rf, text in route_files:
        comp_file = {}
        for im in IMPORT_DEFAULT.finditer(text):
            comp_file[im.group(1)] = im.group(2)
        for im in IMPORT_NAMED.finditer(text):
            for x in im.group(1).split(","):
                comp_file[x.strip().split(" as ")[-1].strip()] = im.group(2)
        for lz in LAZY.finditer(text):
            comp_file[lz.group(1)] = lz.group(2)
        consts: dict[str, str] = {}

        def member(expr: str, rf=rf) -> str | None:     # `paths.home`: a key of an imported object of strings
            mm = re.fullmatch(r"(\w+)\.(\w+)", expr)
            spec = comp_file.get(mm.group(1)) if mm else None
            g = res.resolve(rf, spec) if spec else None
            if not g:
                return None
            if g not in consts:
                consts[g] = "\n".join(src.lines(g))
            v = re.search(r"(?m)^\s*" + mm.group(2) + r"\s*:\s*['\"`]([^'\"`$]*)['\"`]\s*,?\s*$", consts[g])
            return v.group(1) if v else None
        for path, comp, off in _routes(text, member):
            spec = comp_file.get(comp)
            start = res.resolve(rf, spec) if spec else None
            if not start:
                continue
            seen, todo, hits = {start}, [(start, 0)], []
            while todo:
                f, d = todo.pop()
                hits += calls_in(f)
                if d >= depth:
                    continue
                if f not in deps:
                    deps[f] = [g for g in (res.resolve(f, s) for s in IMPORT.findall("\n".join(src.lines(f))))
                               if g and g not in op_files and not g.endswith(".d.ts") and "node_modules" not in g]
                for g in deps[f]:
                    if g not in seen:
                        seen.add(g)
                        todo.append((g, d + 1))
            if not hits:
                continue
            pid = m.id("entry", f"page:{path}")
            m.add({"id": pid, "type": "entry", "kind": "page", "name": f"page {path}", "trigger": {"route": path, "at": at(rf, text.count("\n", 0, off) + 1)},
                   "reads": [], "effects": [], "logic": [], "at": at(start, 1), "found": "parsed", "component": comp})
            counts["pages"] += 1
            for f, line, n in sorted(set(hits)):
                method, p, op_at = ops[n]
                counts["calls"] += 1
                ct, best, target = template(p), 0, None
                for meth, t, prefix, e in routes:
                    if meth not in ("ANY", method):
                        continue
                    q = fit(ct, t, prefix)
                    if q > best:
                        best, target = q, e
                if target is not None:
                    m.link({"type": "calls", "from": pid, "to": target["id"], "op": target["name"], "at": at(f, line), "found": "parsed",
                            "match": f"page uses client {n} ({op_at})" + ("" if best >= 2 else " (prefix)")})
                    counts["to_route"] += 1
                    if {"calls": target["id"]} not in m.things[pid]["effects"]:
                        m.things[pid]["effects"].append({"calls": target["id"]})
                    continue
                xid = m.id("external", p.strip("/") or "?")
                m.add({"id": xid, "type": "external", "name": p, "seen_as": ["http"], "connected": False, "at": op_at, "found": "parsed"})
                m.link({"type": "calls", "from": pid, "to": xid, "op": f"{method} {p}", "at": at(f, line), "found": "parsed",
                        "call": {"kind": "http", "method": method, "host_hint": "", "path": p}, "match": f"page uses client {n} ({op_at})"})
                counts["outside"] += 1
    return counts
