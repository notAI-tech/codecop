"""Calls in a loop for Node beyond `fetch` and `axios.<verb>` (scenario `calls_in_loop`, docs/kinds.md 9): what an awaited
call in a loop body is, read through the client object. tree-sitter only; nothing is imported or run.

  an HTTP library    `got(url)`, `got.get(url)`, `ky(url)`, `ky.get(url)`, `fetch(url)` imported from node-fetch, cross-fetch
                     or undici, undici's `request(url)`, `superagent.get(url)`, `ofetch(url)`; a chain on it
                     (`await got(url).json()`) is the same call.
  an HTTP instance   a value made by the library's own factory (`got.extend()`, `ky.create()`, `axios.create()`,
                     `superagent.agent()`, `ofetch.create()`, `new Pool/Client/Agent` of undici), kept in a variable, a
                     module constant or a `this.` field, or a parameter or field typed as one (`AxiosInstance`, `Got`,
                     `KyInstance`): `api.get(url)`, `api(url)`, `this.http.post(...)`.
  an SDK client      an object built with `new C(...)` (or typed `C`) where `C` comes from a package (not a file of the
                     repository, not a Node built-in, not a database, cache, queue or browser driver) and either its name
                     says client (`...Client`, `...Api`, `...SDK`) or its options carry an API's settings (a key, a base
                     URL, an endpoint, a region, a token). Any method awaited on it per item is a site.

HTTP reads are replayed like `fetch` (Node's own fetch against the stand-in: the proof is the waiting one after another, the
same for every library). An SDK method is never measured: whether it writes, and what the service takes at once, is not in
the code read; it is flagged (`calls.independence_not_shown_flag_only`).
"""

from __future__ import annotations

import re

from .extract import HTTP_VERBS, _ts_resolve
from ..regex.extract import _ancestors, _t, _walk

HTTP_MODULES = {"got": "got", "ky": "ky", "ky-universal": "ky", "node-fetch": "node-fetch", "cross-fetch": "cross-fetch", "undici": "undici",
                "superagent": "superagent", "ofetch": "ofetch", "axios": "axios"}
CALLABLE = {"got": {"default", "*", "got"}, "ky": {"default", "*"}, "node-fetch": {"default", "*", "fetch"}, "cross-fetch": {"default", "*", "fetch"},
            "undici": {"fetch", "request"}, "ofetch": {"ofetch", "$fetch", "default"}}
FACTORIES = {"extend", "create", "agent"}
HTTP_TYPES = {("axios", "AxiosInstance"), ("axios", "Axios"), ("got", "Got"), ("ky", "KyInstance"), ("undici", "Pool"), ("undici", "Client"),
              ("undici", "Agent"), ("undici", "Dispatcher"), ("ofetch", "$Fetch")}
UNDICI_CLIENTS = {"Pool", "Client", "Agent"}
# packages whose clients are not HTTP APIs: databases, caches, queues, browsers, mail, sockets (their loops are other kinds')
NOT_HTTP = re.compile(r"^(@prisma/|prisma$|ioredis$|redis$|@redis/|pg$|pg-|postgres$|mysql2?$|mongodb$|mongoose$|knex$|sequelize$|typeorm$|"
                      r"drizzle-orm|kysely$|better-sqlite3$|sqlite3?$|@libsql/|@clickhouse/|cassandra-driver$|neo4j-driver$|bullmq$|bull$|kafkajs$|"
                      r"amqplib$|nats$|mqtt$|puppeteer|playwright|nodemailer$|ws$|socket\.io|@grpc/|ssh2|ftp|lru-cache$|node-cache$|keyv$|dataloader$|"
                      r"events$|stream$|worker_threads$|@nestjs/|rxjs)")
BUILTIN = {"fs", "path", "os", "url", "util", "crypto", "http", "https", "http2", "net", "tls", "dns", "zlib", "events", "stream", "buffer",
           "child_process", "worker_threads", "readline", "assert", "timers", "perf_hooks", "querystring", "string_decoder", "vm", "cluster"}
SDK_NAME = re.compile(r"(Client|Api|API|Sdk|SDK)$")
API_OPTION = re.compile(r"\b(apiKey|api_key|apiToken|baseURL|baseUrl|base_url|endpoint|region|accessToken|access_token|authToken|"
                        r"auth|token|credentials|apiVersion)\b\s*:|\b[A-Z][A-Z0-9_]*_(KEY|TOKEN|SECRET)\b")
TS_FN = ("function_declaration", "method_definition", "function_expression", "arrow_function", "function", "generator_function_declaration")
SDK_WHY = "an SDK client's method: whether the calls write, and what the service takes at once, is not shown"


def _package(mod: str) -> str:
    """The package a module specifier names ('' for a file of the repository, a path alias or a Node built-in)."""
    if not mod or mod.startswith((".", "/", "@/", "~", "#", "node:")) or mod.split("/")[0] in BUILTIN:
        return ""
    parts = mod.split("/")
    return "/".join(parts[:2]) if mod.startswith("@") else parts[0]


def _sdk(ref, args_text: str) -> str:
    """A label when (module, name) is an SDK client class by the rule above, else ''."""
    if not ref or ref[1] in ("*",):
        return ""
    pkg = _package(ref[0])
    if not pkg or pkg in HTTP_MODULES or NOT_HTTP.search(pkg):
        return ""
    name = pkg.split("/")[-1] if ref[1] == "default" else ref[1]
    if SDK_NAME.search(ref[1]) or re.search(r"(?i)sdk|client|api", pkg) or (args_text and API_OPTION.search(args_text)):
        return f"{name} ({pkg})"
    return ""


def _unwrap(v):
    while v is not None and v.type in ("await_expression", "parenthesized_expression", "as_expression", "non_null_expression",
                                       "satisfies_expression"):
        v = next((c for c in v.named_children if c.type not in ("type_annotation",)), None)
    return v


def _value_kind(v, imports) -> tuple[str, str] | None:
    v = _unwrap(v)
    if v is None:
        return None
    if v.type == "call_expression":
        f = v.child_by_field_name("function")
        if f is not None and f.type == "member_expression" and _t(f.child_by_field_name("property")) in FACTORIES:
            ref = imports.get(_t(f.child_by_field_name("object")))
            if ref and ref[0] in HTTP_MODULES:
                return "http", HTTP_MODULES[ref[0]]
    if v.type == "new_expression":
        ref = _ts_resolve(v.child_by_field_name("constructor"), imports)
        if ref and ref[0] == "undici" and ref[1] in UNDICI_CLIENTS:
            return "http", "undici"
        label = _sdk(ref, _t(v.child_by_field_name("arguments")))
        if label:
            return "sdk", label
    return None


def _type_kind(ty, imports) -> tuple[str, str] | None:
    text = _t(ty).lstrip(":").strip() if ty is not None else ""
    ref = imports.get(text)
    if not ref:
        return None
    if (ref[0], ref[1]) in HTTP_TYPES:
        return "http", HTTP_MODULES.get(ref[0], ref[0])
    label = _sdk(ref, "") if SDK_NAME.search(ref[1]) or re.search(r"(?i)sdk|client", _package(ref[0])) else ""
    return ("sdk", label) if label else None


def _scope(n):
    return next((a.id for a in _ancestors(n) if a.type in TS_FN), None)


def clients(tree, imports) -> dict[str, list[tuple]]:
    """{name or `this.name`: [(scope function id or None, kind, label)]} of the file's HTTP instances and SDK clients."""
    out: dict[str, list[tuple]] = {}

    def add(key, scope, got):
        if key and got:
            out.setdefault(key, []).append((scope, got[0], got[1]))

    for n in _walk(tree.root_node):
        if n.type == "variable_declarator":
            nm = n.child_by_field_name("name")
            if nm is not None and nm.type == "identifier":
                got = _value_kind(n.child_by_field_name("value"), imports) or _type_kind(n.child_by_field_name("type"), imports)
                add(_t(nm), _scope(n), got)
        elif n.type == "assignment_expression":
            left = n.child_by_field_name("left")
            if left is not None and re.fullmatch(r"(this\.)?[A-Za-z_$][\w$]*", _t(left)):
                add(_t(left), None, _value_kind(n.child_by_field_name("right"), imports))
        elif n.type in ("public_field_definition", "field_definition"):
            nm = n.child_by_field_name("name") or n.child_by_field_name("property")
            got = _value_kind(n.child_by_field_name("value"), imports) or _type_kind(n.child_by_field_name("type"), imports)
            add(f"this.{_t(nm)}" if nm is not None else "", None, got)
        elif n.type in ("required_parameter", "optional_parameter"):
            pat = n.child_by_field_name("pattern")
            got = _type_kind(n.child_by_field_name("type"), imports)
            if pat is not None and pat.type == "identifier" and got:
                if any(c.type == "accessibility_modifier" for c in n.children):
                    add(f"this.{_t(pat)}", None, got)        # a constructor's parameter property
                add(_t(pat), _scope(n), got)
    return out


def _lookup(table, key: str, call):
    rows = table.get(key) or []
    if not rows:
        return None
    inside = {a.id for a in _ancestors(call) if a.type in TS_FN}
    return next(((k, label) for scope, k, label in rows if scope is None or scope in inside), None)


def _method(args) -> str:
    """The HTTP method an options argument states: a verb, 'get' when none is named, 'unknown' when it is not a literal."""
    opts = " ".join(_t(x) for x in args[:3] if x.type in ("object", "identifier", "member_expression", "spread_element"))
    m = re.search(r"method\s*:\s*['\"`](\w+)", opts)
    if m:
        return m.group(1).lower()
    return "unknown" if re.search(r"\bmethod\b", opts) or any(x.type in ("identifier", "spread_element") for x in args[1:2]) else "get"


def _one(c, imports, table) -> dict | None:
    callee = c.child_by_field_name("function")
    args = c.child_by_field_name("arguments")
    a = [x for x in (args.named_children if args is not None else []) if x.type != "comment"]
    if callee is None:
        return None
    if callee.type == "identifier":
        name = _t(callee)
        ref = imports.get(name)
        mod = HTTP_MODULES.get(ref[0]) if ref else None
        if mod and ref[1] in CALLABLE.get(mod, ()):
            return {"name": mod if ref[1] in ("default", "*", mod) else f"{mod}.{ref[1]}", "verb": _method(a), "lib": "fetch", "node": c}
        hit = _lookup(table, name, c)
        if hit and hit[0] == "http":
            return {"name": f"{hit[1]} instance", "verb": _method(a), "lib": "fetch", "node": c}
        return None
    if callee.type != "member_expression":
        return None
    obj, prop = callee.child_by_field_name("object"), _t(callee.child_by_field_name("property"))
    ot = _t(obj)
    verb = "delete" if prop == "del" else prop
    ref = imports.get(ot) if obj is not None and obj.type == "identifier" else None
    mod = HTTP_MODULES.get(ref[0]) if ref and ref[1] in ("default", "*", "got", "ky") else None
    hit = None if mod else _lookup(table, ot, c)
    if (mod and mod != "axios" or hit and hit[0] == "http") and verb in HTTP_VERBS:
        label = mod or f"{hit[1]} instance"
        return {"name": f"{label}.{prop}" if mod else label, "verb": _method(a) if verb == "request" else verb, "lib": "fetch", "node": c}
    # an SDK client's method, however deep: stripe.customers.retrieve(id), this.s3.send(command)
    root = obj
    while root is not None and root.type == "member_expression" and _t(root) not in table:
        root = root.child_by_field_name("object")
    hit = _lookup(table, _t(root), c) if root is not None else None
    if hit and hit[0] == "sdk":
        return {"name": f"{hit[1].split(' ')[0]} client", "verb": "sdk", "lib": "sdk", "why": SDK_WHY, "node": c}
    return None


def classify(call, imports, tree, env: dict) -> dict | None:
    """What the awaited `call` is ({name, verb, lib, node, why?}) or None. `env` keeps the file's client table between calls."""
    if "table" not in env:
        env["table"] = clients(tree, imports)
    chain, cur = [call], call
    while True:
        f = cur.child_by_field_name("function")
        inner = _unwrap(f.child_by_field_name("object")) if f is not None and f.type == "member_expression" else None
        if inner is None or inner.type != "call_expression":
            break
        chain.append(inner)
        cur = inner
    for c in reversed(chain):
        got = _one(c, imports, env["table"])
        if got:
            return got
    return None


__all__ = ["classify", "clients"]
