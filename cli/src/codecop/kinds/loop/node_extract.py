"""Discovery of the loop kind for Node (TypeScript and JavaScript, tree-sitter; nothing is imported or run).

In Node every function of a request runs on the one event loop, async or not: a synchronous call that takes long stops
every other request of the process. Two families (node_codecs.py):

- always slow (`fixed`): synchronous key derivation and password hashing (`crypto.pbkdf2Sync`, `crypto.scryptSync`,
  `bcrypt`/`bcryptjs`/`bcrypt-ts` `hashSync` and `compareSync`). Their cost is the cost factor, not the input, so any
  call in a function reached from a request handler counts; the cost factor is the code's literal when it names one.
  `pbkdf2Sync` and `scryptSync` written inside an `async` function are the calls kind's (`blocking_in_async`): set aside.
- size-dependent (`body`, `file`): `JSON.parse`, `JSON.stringify`, `Buffer.from(x, 'base64' | 'base64url' | 'hex')`,
  `zlib.*Sync` of what the request carries, and `fs.readFileSync` / `fs.writeFileSync` in a handler. The argument must hold
  what a client sent, in the same function (the request-data rule): `req.body`, `await request.json()` / `.text()` /
  `.arrayBuffer()` / `.formData()`, Hono's `c.req.json()` / `c.req.valid(...)`, a NestJS `@Body()` parameter, or a value
  assigned from one. The rules then require the function to be the entry point itself. `fs` calls are sized by the file.

A helper of the repository (proof level "snippet"): a handler that passes what a client sent to a synchronous function
of the repository, declared at the top level of the same file or of a file it imports (a relative path, or a path alias a
tsconfig states), whose body
parses, serialises or loops over that one parameter. The function is lifted (lift_node.py) and run in the exec container.
A helper that hashes a password is not one of these: its call is already a site of the first family.

Set aside here: module level (runs once at import), a start-up function, code in a worker thread file (already off the
loop).
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text
from ..calls.extract import BROWSER_TREE, SERVER_FILE, STARTUP_NAMES, _ts_async, _ts_fn, _ts_imports, _ts_name, _ts_resolve
from ..regex.extract import _ancestors, _line, _t, _walk, browser_path, parser, vendored
from .node_codecs import BCRYPT_MODULES, NODE_CODECS

TRIGGER = re.compile(r"JSON\.(parse|stringify)|Buffer\.from|Sync\s*\(")
BODY_READS = ("json", "text", "arrayBuffer", "formData", "blob", "parseBody")
ENCODINGS = {"base64", "base64url", "hex"}


def _params(fn) -> tuple[set[str], set[str]]:
    """(parameter names, names of parameters a NestJS `@Body()` decorator marks): identifiers, destructured names."""
    names, body = set(), set()
    ps = fn.child_by_field_name("parameters") if fn is not None else None
    if ps is None and fn is not None:
        p1 = fn.child_by_field_name("parameter")     # `x => ...`
        if p1 is not None:
            names.add(_t(p1))
        return names, body
    for p in ps.named_children if ps is not None else []:
        decorated = any(c.type == "decorator" and re.match(r"@Body\b", _t(c)) for c in p.children)
        pat = p.child_by_field_name("pattern") or p
        if pat.type == "assignment_pattern":
            pat = pat.child_by_field_name("left") or pat
        got = [_t(pat)] if pat.type == "identifier" else \
            [_t(c) for c in _walk(pat) if c.type in ("identifier", "shorthand_property_identifier_pattern")] \
            if pat.type in ("object_pattern", "array_pattern") else []
        names.update(got)
        if decorated:
            body.update(got)
    return names, body


def _source_re(params: set[str]) -> re.Pattern | None:
    """What a client sends, read from a handler's parameter: `req.body`, `ctx.request.body`, `await request.json()`,
    `c.req.json()`, `c.req.valid('json')`."""
    if not params:
        return None
    p = "|".join(re.escape(x) for x in sorted(params, key=len, reverse=True))
    reads = "|".join(BODY_READS)
    return re.compile(rf"\b(?:{p})(?:\.request)?\.body\b|\b(?:{p})(?:\.req|\.request)?\.(?:{reads})\s*\(|\b(?:{p})\.req\.valid\s*\(")


def _declared_names(decl) -> list[str]:
    nm = decl.child_by_field_name("name")
    if nm is None:
        return []
    if nm.type == "identifier":
        return [_t(nm)]
    return [_t(c) for c in _walk(nm) if c.type in ("identifier", "shorthand_property_identifier_pattern")]


def _request_value(arg, fn, call) -> str:
    """Words for the request-held value `arg` is ('' when none): read in fn before the call."""
    params, body_params = _params(fn)
    src = _source_re(params)
    text = _t(arg)
    if src is not None and src.search(text):
        return src.search(text).group(0)[:60]
    for b in body_params:
        if re.search(rf"\b{re.escape(b)}\b", text):
            return f"@Body() {b}"
    if src is None and not body_params:
        return ""
    flows: dict[str, str] = {b: f"@Body() {b}" for b in body_params}
    body = fn.child_by_field_name("body")
    for d in (x for x in _walk(body) if x.type == "variable_declarator") if body is not None else []:
        if d.start_byte >= call.start_byte:
            break
        v = d.child_by_field_name("value")
        if v is None:
            continue
        vt = _t(v)
        hit = src.search(vt) if src is not None else None
        why = hit.group(0)[:60] if hit else next((w for n, w in flows.items() if re.search(rf"\b{re.escape(n)}\b", vt)), "")
        if why:
            for n in _declared_names(d):
                flows[n] = why
    for n, w in flows.items():
        if re.search(rf"(?<![\w$.]){re.escape(n)}\b", text):
            return w
    return ""


def _literal_int(n) -> int | None:
    if n is None or n.type != "number":
        return None
    try:
        return int(_t(n).replace("_", ""))
    except ValueError:
        return None


def _rounds(call_name: str, a: list, src_text: str) -> tuple[int | None, str]:
    """The cost factor the code states: bcrypt's rounds (a number, or `genSaltSync(n)` in the call or the file),
    pbkdf2's iterations, scrypt's N. (value, where) or (None, '')."""
    if call_name in ("hashSync",):
        if len(a) >= 2:
            n = _literal_int(a[1])
            if n is not None:
                return n, "the call"
            m = re.search(r"genSaltSync\s*\(\s*(\d+)\s*\)", _t(a[1]))
            if m:
                return int(m.group(1)), "the call"
        m = re.findall(r"genSaltSync\s*\(\s*(\d+)\s*\)", src_text)
        if len(set(m)) == 1:
            return int(m[0]), "genSaltSync in the file"
        return None, ""
    if call_name == "pbkdf2Sync" and len(a) >= 3:
        n = _literal_int(a[2])
        return (n, "the call") if n else (None, "")
    if call_name == "scryptSync" and len(a) >= 4:
        m = re.search(r"\bN\s*:\s*(\d+)", _t(a[3]))
        return (int(m.group(1)), "the call") if m else (None, "")
    return None, ""


HELPER_READS = re.compile(r"\.body\b|\.(?:json|text|arrayBuffer|formData|blob|parseBody|valid)\s*\(|@Body\b")
HELPER_WORK = re.compile(r"\bJSON\.(?:parse|stringify)\s*\(|\bBuffer\.from\s*\(|\b(?:gzip|gunzip|deflate|inflate|deflateRaw|inflateRaw|unzip|"
                         r"brotliCompress|brotliDecompress)Sync\s*\(")
HELPER_FIXED = re.compile(r"\b(?:pbkdf2|scrypt|hash|compare)Sync\s*\(")
HELPER_METHODS = ("split", "map", "forEach", "reduce", "filter", "flatMap", "replace", "replaceAll", "match", "matchAll", "sort")
FUNCTIONS = ("function_declaration", "arrow_function", "function_expression", "function")


class Helpers:
    """Sync functions of the repository a handler calls with request data: top-level functions of the same file and of
    files it imports (lift_node's module rules; nothing is imported or run)."""

    def __init__(self, root: Path):
        from ...lift_node import Lifter
        self.lf = Lifter(root)
        self.memo: dict = {}

    def find(self, rel: str, name: str):
        """(file, function node) of the top-level sync function `name` as seen from `rel`, or None."""
        key = (rel, name)
        if key not in self.memo:
            self.memo[key] = None
            try:
                m = self.lf.mod(rel)
                f, target = rel, name
                if name not in m.defs and name in m.imports:
                    spec, exported, _ = m.imports[name]
                    f = self.lf.repo_file(spec, rel) if self.lf.kind_of(spec) in ("relative", "alias") else None
                    target = self.lf.mod(f).default if f and exported == "default" else exported
                node = self.lf.mod(f).defs.get(target) if f and target == name else None
                if node is not None and node.type != "function_declaration":
                    d = next((d for d in node.named_children if d.type == "variable_declarator" and _t(d.child_by_field_name("name")) == name), None)
                    node = d.child_by_field_name("value") if d is not None else None
                if node is not None and node.type in FUNCTIONS and not _ts_async(node):
                    self.memo[key] = (f, node)
            except Exception:       # noqa: BLE001 -- a file that does not parse: no helper
                pass
        return self.memo[key]

    @staticmethod
    def work(fn) -> tuple[str, str]:
        """(what the helper's body does with its one parameter, the input family) or ('', '')."""
        ps = fn.child_by_field_name("parameters")
        params = [p for p in (ps.named_children if ps is not None else []) if p.type in ("required_parameter", "optional_parameter", "identifier")]
        if ps is not None and (len(params) != 1 or any(p.type not in ("required_parameter", "identifier", "comment") for p in ps.named_children)):
            return "", ""
        one = fn.child_by_field_name("parameter") if ps is None else None      # `x => ...`
        pat = one if one is not None else (params[0].child_by_field_name("pattern") or params[0]) if len(params) == 1 else None
        if pat is None or pat.type != "identifier":
            return "", ""
        p, ann = re.escape(_t(pat)), (_t(params[0].child_by_field_name("type")).lstrip(": ") if params else "")
        body = _t(fn.child_by_field_name("body"))
        if HELPER_FIXED.search(body):
            return "", ""
        work = ""
        m = HELPER_WORK.search(body)
        if m and re.search(rf"\b{p}\b", body[m.end():m.end() + 200]):
            work = m.group(0).rstrip("( ")
        elif re.search(rf"\bfor\s*\([^)]*\b(?:of|in)\s+{p}\b|\b{p}\.length\b|\b{p}\s*\.\s*(?:{'|'.join(HELPER_METHODS)})\s*\(", body):
            work = "a loop over the argument"
        if not work:
            return "", ""
        if re.match(r"(Buffer|Uint8Array|ArrayBuffer)\b", ann):
            return work, "bytes"
        text = ann == "string" or work == "JSON.parse" or re.search(rf"\b{p}\s*\.\s*(?:split|replace|replaceAll|match|matchAll|charCodeAt|charAt)\s*\(", body)
        return work, "text" if text else "json"


def _helper_site(hx: Helpers, rel: str, n, callee, a, base: dict) -> dict | None:
    """The site of a call `helper(x)` where x is what a client sent and helper is a sync function of the repository."""
    fn, _ = _ts_fn(n)
    if fn is None or callee is None or callee.type != "identifier" or len(a) != 1:
        return None
    why = _request_value(a[0], fn, n)
    found = hx.find(rel, _t(callee)) if why else None
    if not found:
        return None
    work, family = hx.work(found[1])
    if not work:
        return None
    name = _t(callee)
    return {**base, "call": f"{name}()", "lib": "", "light": False, "text": f"loop:{name}():{base['code']}", "family": "body",
            "size_key": "body_bytes", "param": True, "request": why, "aside": "",
            "helper": {"name": name, "file": found[0], "line": found[1].start_point[0] + 1, "work": work, "family": family}}


def ts_sites(root: Path, files: list[str], helpers: bool = True) -> list[dict]:
    out: list[dict] = []
    hx = Helpers(Path(root)) if helpers else None
    for rel in files:
        if rel.endswith(".d.ts") or ".min." in rel:
            continue
        src = read_text(Path(root) / rel)
        if not src or not (TRIGGER.search(src) or (hx is not None and HELPER_READS.search(src))) or vendored(rel, src):
            continue
        tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(src.encode())
        imports = _ts_imports(tree)
        browser = (browser_path(rel) or bool(re.match(r"\s*['\"]use client['\"]", src)) or bool(BROWSER_TREE.search(rel))) \
            and not SERVER_FILE.search(rel)
        in_worker = bool(re.search(r"\bparentPort\b|\bworkerData\b", src)) and "worker_threads" in src
        lines = src.splitlines()
        for n in _walk(tree.root_node):
            if n.type != "call_expression":
                continue
            callee = n.child_by_field_name("function")
            args = n.child_by_field_name("arguments")
            a = [x for x in (args.named_children if args is not None else []) if x.type != "comment"]
            name = _callee(callee, imports, a)
            if not a or (not name and (hx is None or callee is None or callee.type != "identifier" or len(a) != 1
                                       or not hx.find(rel, _t(callee)))):
                continue
            row = NODE_CODECS.get(name) or {"lib": "", "family": "body", "size_key": "body_bytes"}
            fn, sym = _ts_fn(n)
            ln = _line(n)
            code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
            fname = _ts_name(fn) or (sym or "an inline handler" if fn is not None else "")
            d = {"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "typescript", "runtime": "node", "symbol": sym,
                 "call": name, "lib": row["lib"], "light": True, "code": code, "text": f"loop:{name}:{code}", "function": fname,
                 "in_function": fn is not None, "in_async": _ts_async(fn), "browser": browser, "family": row["family"],
                 "size_key": row["size_key"], "in_loop": False, "param": False, "typed_request": False, "arg": _t(a[0])[:80]}
            if not name:
                d = None if in_worker or (fn is not None and STARTUP_NAMES.search(fname or "")) else _helper_site(hx, rel, n, callee, a, d)
                if d:
                    out.append(d)
                continue
            aside = ""
            if in_worker:
                aside = "already off the loop (a worker thread)"
            elif fn is not None and (fname == "constructor" or STARTUP_NAMES.search(fname or "")):
                aside = f"a start-up function ({fname})"
            elif name in ("crypto.pbkdf2Sync", "crypto.scryptSync") and _ts_async(fn):
                aside = "reported by the calls kind (blocking in an async function)"
            if row["family"] == "fixed":
                rounds, where = _rounds(name.split(".")[-1], a, src)
                d.update(rounds=rounds, rounds_from=where)
                if name.startswith(BCRYPT_MODULES) and name.endswith("compareSync"):
                    d.update(rounds_from="the stored hash's cost (not in the code)")
            elif row["family"] == "body":
                why = _request_value(a[0], fn, n) if fn is not None else ""
                if not why and not aside:
                    aside = "not request data (the argument is not what a client sent, in this function)"
                d.update(param=True, request=why)
            d["aside"] = aside
            out.append(d)
    return out


def _callee(callee, imports, a) -> str:
    """The NODE_CODECS name a callee is ('' for none)."""
    if callee is None:
        return ""
    if callee.type == "member_expression":
        obj, prop = callee.child_by_field_name("object"), callee.child_by_field_name("property")
        o, p = _t(obj), _t(prop)
        if o == "JSON" and p in ("parse", "stringify"):
            return f"JSON.{p}"
        if o == "Buffer" and p == "from":
            if len(a) >= 2 and a[1].type == "string" and _t(a[1]).strip("'\"`") in ENCODINGS:
                return "Buffer.from"
            return ""
    ref = _ts_resolve(callee, imports)
    if ref is None:
        return ""
    mod, name = ref[0].replace("node:", ""), ref[1]
    if mod in ("zlib", "crypto", "fs", "fs-extra"):
        key = f"{'fs' if mod == 'fs-extra' else mod}.{name}"
        return key if key in NODE_CODECS else ""
    for m in BCRYPT_MODULES:
        if mod == m or mod.startswith(m + "/"):
            key = f"{m}.{name}"
            return key if key in NODE_CODECS else ""
    return ""


__all__ = ["ts_sites"]
