"""Discovery of outbound calls made one after another in a loop (scenario `calls_in_loop`), Python (`ast`) and TypeScript /
JavaScript (tree-sitter). Text and syntax only; nothing is imported or run.

A site is an awaited (or blocking) outbound call inside a loop over items: `for x in xs: await client.get(...)`, a sync
session call per item, an LLM SDK call per item, and an embeddings call per text where the API takes a list (`batch`).
Each site says whether the calls are shown independent: a call whose arguments use a value an earlier turn set (a cursor,
a running total, the previous answer), a loop that stops at a result (`break` / `return`), a loop paced on purpose (a sleep),
or writes (POST, PUT, PATCH, DELETE: their order may matter) are not shown independent (`dependent_why`): such a site is
flagged with the reason, never measured into a win. Retry, poll and pagination loops and loops over a stream (`async for`)
are set aside.
"""

from __future__ import annotations

import ast
import re

from .extract import HTTP_VERBS, _Aliases, _canon, _py_loop_kind

SEQ_VERBS = HTTP_VERBS | {"send", "stream"}
WRITE_VERBS = {"post", "put", "patch", "delete"}
HTTP_CLIENTS = {"httpx.AsyncClient": "httpx", "aiohttp.ClientSession": "aiohttp", "httpx.Client": "httpx", "requests.Session": "requests",
                "requests.session": "requests"}
SDK_CLIENTS = {"openai.OpenAI": "openai", "openai.AsyncOpenAI": "openai", "openai.AzureOpenAI": "openai", "openai.AsyncAzureOpenAI": "openai",
               "anthropic.Anthropic": "anthropic", "anthropic.AsyncAnthropic": "anthropic"}
SDK_METHODS = {("embeddings", "create"): "embeddings", ("chat", "completions", "create"): "chat", ("completions", "create"): "completions",
               ("messages", "create"): "messages", ("responses", "create"): "responses"}
SDK_NAME = re.compile(r"(?i)(openai|anthropic|llm_client|ai_client)")


def _value_canon(v, al) -> str:
    """The client constructor a value is built with (`httpx.AsyncClient(...)`, `client or httpx.AsyncClient()`)."""
    if isinstance(v, ast.Await):
        v = v.value
    if isinstance(v, ast.Call):
        c = _canon(al.resolve(v.func))
        return c if c in HTTP_CLIENTS or c in SDK_CLIENTS else ""
    if isinstance(v, ast.BoolOp):
        return next((c for c in (_value_canon(x, al) for x in v.values) if c), "")
    if isinstance(v, ast.IfExp):
        return _value_canon(v.body, al) or _value_canon(v.orelse, al)
    return ""


def _names(node) -> set[str]:
    out = set()
    for x in ast.walk(node):
        if isinstance(x, ast.Name):
            out.add(x.id)
        elif isinstance(x, ast.Attribute):
            out.add(ast.unparse(x))
    return out


def _walk_body(node):
    """The nodes of a loop's body, not entering nested functions, lambdas or classes."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        n = stack.pop()
        yield n
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(n))


def _items_in_code(it) -> int | None:
    """An item count the loop's iterable states: range(N) or xs[:N] with a literal N."""
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and it.args:
        a = it.args[-1] if len(it.args) <= 2 else it.args[1]
        if isinstance(a, ast.Constant) and isinstance(a.value, int):
            return int(a.value)
    if isinstance(it, ast.Subscript) and isinstance(it.slice, ast.Slice) and isinstance(it.slice.upper, ast.Constant) \
            and isinstance(it.slice.upper.value, int) and it.slice.lower is None:
        return int(it.slice.upper.value)
    return None


def py_loop_sites(rel: str, src: str, tree) -> list[dict]:
    if not re.search(r"requests|httpx|aiohttp|openai|anthropic|OpenAI|Anthropic", src):
        return []
    al = _Aliases(tree)
    lines = src.splitlines()
    parents: dict = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parents[c] = p

    def chain(n):
        p = parents.get(n)
        while p is not None:
            yield p
            p = parents.get(p)

    module_names: dict[str, str] = {}
    for st in tree.body:
        if isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None:
            c = _value_canon(st.value, al)
            for t in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                if c and isinstance(t, ast.Name):
                    module_names[t.id] = c
    class_attrs: dict = {}
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        got = {}
        for a in ast.walk(cls):
            if isinstance(a, (ast.Assign, ast.AnnAssign)) and a.value is not None:
                c = _value_canon(a.value, al)
                for t in (a.targets if isinstance(a, ast.Assign) else [a.target]):
                    if c and isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                        got[t.attr] = c
        class_attrs[cls] = got
    fn_names: dict = {}

    def locals_of(fn) -> dict:
        if fn not in fn_names:
            got = {}
            for a in ast.walk(fn):
                if isinstance(a, ast.Assign):
                    c = _value_canon(a.value, al)
                    for t in a.targets:
                        if c and isinstance(t, ast.Name):
                            got[t.id] = c
                elif isinstance(a, ast.withitem) and isinstance(a.optional_vars, ast.Name):
                    c = _value_canon(a.context_expr, al)
                    if c:
                        got[a.optional_vars.id] = c
            fn_names[fn] = got
        return fn_names[fn]

    def resolve(recv, fn) -> str:
        if isinstance(recv, ast.Name):
            return locals_of(fn).get(recv.id) or module_names.get(recv.id, "")
        if isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name) and recv.value.id == "self":
            cls = next((a for a in chain(fn) if isinstance(a, ast.ClassDef)), None)
            return class_attrs.get(cls, {}).get(recv.attr, "") if cls is not None else ""
        return ""

    out: list[dict] = []
    seen: set = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        fn, loop = None, None
        for a in chain(n):
            if isinstance(a, (ast.Lambda, ast.ClassDef)) and fn is None:
                break
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = a
                break
            if loop is None and isinstance(a, (ast.For, ast.AsyncFor, ast.While, ast.ListComp)):
                loop = a
        if fn is None or loop is None:
            continue
        p = parents.get(n)
        awaited = isinstance(p, ast.Await) or (isinstance(p, ast.withitem) and isinstance(parents.get(p), ast.AsyncWith))
        # what is called: a verb of a known HTTP client, a module-level httpx verb, or an LLM SDK method
        parts, head = [], n.func
        while isinstance(head, ast.Attribute):
            parts.append(head.attr)
            head = head.value
        parts.reverse()
        call, lib, kind, verb = "", "", "", ""
        mod = _canon(al.resolve(n.func))
        sdk = next((k for k, v in SDK_METHODS.items() if tuple(parts[-len(k):]) == k and len(parts) >= len(k)), None)
        if sdk:
            recv = n.func
            for _ in sdk:
                recv = recv.value
            c = resolve(recv, fn)
            if c in SDK_CLIENTS or (not c and SDK_NAME.search(ast.unparse(recv))):
                lib = SDK_CLIENTS.get(c) or ("anthropic" if "anthropic" in ast.unparse(recv).lower() else "openai")
                kind = SDK_METHODS[sdk]
                call, verb = f"{lib}.{'.'.join(sdk)}", "post"
        elif n.func.attr in SEQ_VERBS:
            c = resolve(n.func.value, fn)
            if c in HTTP_CLIENTS:
                lib, verb, kind = HTTP_CLIENTS[c], n.func.attr, "http"
                call = f"{c}.{verb}"
            elif mod.startswith("httpx.") and mod.split(".")[-1] in HTTP_VERBS:
                lib, verb, kind, call = "httpx", mod.split(".")[-1], "http", mod
        if not call:
            continue
        is_async = isinstance(fn, ast.AsyncFunctionDef)
        if lib in ("httpx", "aiohttp", "openai", "anthropic") and is_async and not awaited:
            continue            # not awaited here: gathered or handed on elsewhere
        key = (id(loop), call)
        if key in seen:
            continue
        seen.add(key)
        aside, why = "", ""
        lk = "each" if isinstance(loop, ast.ListComp) else _py_loop_kind(loop)
        if isinstance(loop, ast.While) or lk == "retry":
            aside = "a retry, poll or pagination loop"
        elif isinstance(loop, ast.AsyncFor):
            aside = "a loop over a stream (items arrive one by one)"
        targets = set()
        if isinstance(loop, (ast.For, ast.AsyncFor)):
            targets = _names(loop.target)
            body_nodes = list(_walk_body(ast.Module(body=loop.body, type_ignores=[])))
            it = loop.iter
        elif isinstance(loop, ast.ListComp):
            targets = set().union(*[_names(g.target) for g in loop.generators])
            body_nodes = list(_walk_body(loop.elt))
            it = loop.generators[0].iter
        else:
            body_nodes, it = [], None
        if not aside:
            why = _dependence(n, body_nodes, targets, lib, verb, kind)
        batch = kind == "embeddings" and not why and any(
            k.arg == "input" and (_names(k.value) & targets or isinstance(k.value, ast.Name)) for k in n.keywords)
        ln = n.lineno
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        names = []
        for a in chain(fn):
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(a.name)
                break
        sym = ".".join(list(reversed(names)) + [fn.name])
        out.append({"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                    "symbol": sym, "scenario": "calls_in_loop", "call": call, "text": f"calls_in_loop:{call}:{code}", "code": code,
                    "in_async": is_async, "function": fn.name, "in_function": True, "lib": lib, "verb": verb, "sdk": kind,
                    "mode": "await" if is_async else "sync", "batch": batch, "independent": not why, "dependent_why": why,
                    "items_code": _items_in_code(it) if it is not None else None, "loop_line": getattr(loop, "lineno", ln),
                    "loop": "each" if not aside else "retry", "aside": aside, "replay": True, "kwargs": {}, "dynamic": []})
    return out


def _dependence(call, body_nodes, targets: set, lib: str, verb: str, kind: str) -> str:
    """Why the calls of a loop are not shown independent ('' when they are): a value an earlier turn set feeds the call, the loop
    stops at a result, it sleeps between calls, or the calls write."""
    if any(isinstance(b, (ast.Break, ast.Return)) for b in body_nodes):
        return "the loop stops at a result (break or return): the calls after it are not made"
    if any(isinstance(b, ast.Call) and ast.unparse(b.func).split(".")[-1] == "sleep" for b in body_nodes):
        return "the loop sleeps between calls (paced on purpose)"
    if kind == "http" and verb in WRITE_VERBS:
        return f"the calls write ({verb.upper()}): whether their order matters is not shown"
    used = set()
    for a in list(call.args) + [k.value for k in call.keywords]:
        used |= _names(a)
    used -= targets
    later = set()
    for b in body_nodes:
        if isinstance(b, ast.AugAssign):
            later |= _names(b.target)
        elif isinstance(b, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and getattr(b, "lineno", 0) >= call.lineno:
            for t in (b.targets if isinstance(b, ast.Assign) else [b.target]):
                later |= {x for x in _names(t) if not (isinstance(t, ast.Subscript))}
    hit = sorted(used & later)
    if hit:
        return f"each call uses a value the turn before set ({', '.join(hit)[:60]})"
    return ""


# --- TypeScript / JavaScript --------------------------------------------------------------------------------------------------

TS_LOOPS = ("for_in_statement", "for_statement", "while_statement", "do_statement")
TS_FN = ("function_declaration", "method_definition", "function_expression", "arrow_function", "function", "generator_function_declaration")


def ts_loop_sites(rel: str, src: str, tree, imports: dict, browser: bool) -> list[dict]:
    """`for (const x of xs) { await fetch(...) }`, `await axios.get(...)` and an SDK's `await x.embeddings.create(...)` in a loop
    body, one after another. Replayed with Node's fetch."""
    from ..regex.extract import _ancestors, _line, _t, _walk
    lines = src.splitlines()
    out: list[dict] = []
    seen: set = set()
    for n in _walk(tree.root_node):
        if n.type != "await_expression":
            continue
        call = next((c for c in n.named_children if c.type == "call_expression"), None)
        if call is None:
            continue
        fn_node = call.child_by_field_name("function")
        ftext = _t(fn_node)
        args = call.child_by_field_name("arguments")
        a = args.named_children if args is not None else []
        name, verb, sdk = "", "get", ""
        head = ftext.split(".")[0]
        if ftext == "fetch" and "fetch" not in imports:
            name = "fetch"
            opts = _t(a[1]) if len(a) > 1 else ""
            m = re.search(r"method\s*:\s*['\"`](\w+)", opts)
            verb = (m.group(1).lower() if m else "get") if (not opts or m or "method" not in opts) else "unknown"
        elif imports.get(head, ("", ""))[0] == "axios" and (ftext == head or ftext.split(".")[-1] in HTTP_VERBS):
            name = "axios"
            verb = ftext.split(".")[-1] if ftext != head else "unknown"
        else:
            for k, v in SDK_METHODS.items():
                parts = ftext.split(".")
                if tuple(parts[-len(k):]) == k and len(parts) > len(k) and SDK_NAME.search(".".join(parts[:-len(k)]) or ""):
                    name, verb, sdk = f"openai.{'.'.join(k)}", "post", v
                    break
        if not name:
            continue
        fn, loop = None, None
        for anc in _ancestors(n):
            if anc.type in TS_FN:
                fn = anc
                break
            if loop is None and anc.type in TS_LOOPS:
                loop = anc
        if fn is None or loop is None or (loop.id, name) in seen:
            continue
        seen.add((loop.id, name))
        body = loop.child_by_field_name("body")
        btext = _t(body)
        aside, why = "", ""
        head_text = _t(loop)[: max(0, len(_t(loop)) - len(btext))]
        if loop.type in ("while_statement", "do_statement") or re.search(r"(?i)retr|attempt|page|cursor|offset|token|poll", head_text):
            aside = "a retry, poll or pagination loop"
        elif "for await" in head_text:
            aside = "a loop over a stream (items arrive one by one)"
        targets = set(re.findall(r"\b([A-Za-z_$][\w$]*)\b", _t(loop.child_by_field_name("left")))) if loop.type == "for_in_statement" else set()
        if not aside:
            if re.search(r"\bbreak\b|\breturn\b", btext):
                why = "the loop stops at a result (break or return): the calls after it are not made"
            elif re.search(r"setTimeout|\bsleep\(|\bdelay\(", btext):
                why = "the loop sleeps between calls (paced on purpose)"
            elif verb in WRITE_VERBS or verb == "unknown":
                why = (f"the calls write ({verb.upper()}): whether their order matters is not shown" if verb != "unknown"
                       else "the request's method is set elsewhere: whether the calls write is not shown")
            else:
                used = set(re.findall(r"\b([A-Za-z_$][\w$]*)\b", _t(args))) - targets
                carried = set()
                for x in _walk(body):
                    if x.type in ("assignment_expression", "augmented_assignment_expression"):
                        carried |= set(re.findall(r"^\s*([A-Za-z_$][\w$]*)", _t(x.child_by_field_name("left"))))
                hit = sorted(used & carried)
                if hit:
                    why = f"each call uses a value the turn before set ({', '.join(hit)[:60]})"
        ln = _line(call)
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        fname = ""
        nm = fn.child_by_field_name("name")
        if nm is not None:
            fname = _t(nm)
        elif fn.parent is not None and fn.parent.type == "variable_declarator":
            fname = _t(fn.parent.child_by_field_name("name"))
        out.append({"file": rel, "line": ln, "end_line": call.end_point[0] + 1, "language": "typescript", "runtime": "node",
                    "symbol": fname, "scenario": "calls_in_loop", "call": name, "text": f"calls_in_loop:{name}:{code}", "code": code,
                    "in_async": True, "function": fname or "an inline handler", "in_function": True, "browser": browser,
                    "lib": "fetch" if name in ("fetch", "axios") else "openai", "verb": verb, "sdk": sdk, "mode": "await",
                    "batch": False, "independent": not why, "dependent_why": why,
                    "items_code": None, "loop_line": loop.start_point[0] + 1, "loop": "each" if not aside else "retry", "aside": aside,
                    "replay": name in ("fetch", "axios"), "kwargs": {}, "dynamic": []})
    return out
