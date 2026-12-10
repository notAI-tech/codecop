"""A call per item on an external SDK object (scenario `calls_in_loop`, Python): `for id in ids: self.api.get_thing(id)`.

An SDK object is built with `C(...)` where `C` is imported from a package (not the standard library, not a package of the
repository, not a database, cache, queue or browser driver, not an HTTP or LLM library the other rules replay) and either
its name says client (`...Client`, `...Api`, `...SDK`) or its arguments carry an API's settings (a URL, a key, a token, a
region). It is kept on `self` (read in the class that builds it and the classes derived from it, in any file), at module
level, or in a local of the same function. Any method called on it in the body of a loop over items is a site.

Never measured: whether the method writes, what the service takes in one call and its rate limit are not in the code read.
The finding is a flag (`calls.independence_not_shown_flag_only`) with the loop, the call and where the items come from.
Construction and classes are read by text over every file; only the files that use such an object in a loop are parsed.
"""

from __future__ import annotations

import ast
import re
import sys

from .extract import _py_loop_kind
from .inloop import _dependence, _names, _walk_body

NOT_API = re.compile(r"^(sqlalchemy|sqlmodel|psycopg\w*|asyncpg|aiopg|pymongo|motor|redis|aioredis|valkey|pymysql|MySQLdb|mysql|aiomysql|aiosqlite|"
                     r"clickhouse\w*|cassandra|neo4j|elasticsearch|opensearchpy|celery|kafka|aiokafka|confluent_kafka|pika|aio_pika|nats|"
                     r"paho|selenium|playwright|pyppeteer|httpx|requests|aiohttp|urllib3|openai|anthropic|boto3|botocore|aiobotocore|grpc|"
                     r"mcp|fastmcp|django|flask|fastapi|starlette|pydantic\w*|paramiko|websockets?|socketio)$")
SDK_NAME = re.compile(r"(Client|Api|API|Sdk|SDK)$")
API_KW = re.compile(r"\b(api_?key|api_?token|access_token|auth_token|token|base_url|api_url|url|endpoint(_url)?|region(_name)?|api_version|"
                    r"credentials|cloud)\s*=")
BUILD = re.compile(r"^[ \t]*(self\.)?(\w+)[ \t]*(?::[^=\n]+)?=[ \t]*(?:await[ \t]+)?((?:\w+\.)*)([A-Z]\w*)\(", re.M)
FROM = re.compile(r"^[ \t]*from[ \t]+([\w.]+)[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)", re.M)
CLASS = re.compile(r"^[ \t]*class[ \t]+(\w+)[ \t]*(?:\(([^)]*)\))?[ \t]*:", re.M)
WHY = "an SDK client's method: whether the calls write, and what the service takes at once, is not shown"
STDLIB = set(getattr(sys, "stdlib_module_names", ()))


def _package(src: str, prefix: str, name: str) -> str:
    """The module a class name of this file is imported from ('' when it is not imported by name or through its module)."""
    if prefix:
        head = prefix.split(".")[0]
        m = re.search(rf"^[ \t]*import[ \t]+([\w.]+)[ \t]+as[ \t]+{re.escape(head)}\b|^[ \t]*import[ \t]+({re.escape(head)})\b", src, re.M)
        return (m.group(1) or m.group(2)) if m else ""
    for m in FROM.finditer(src):
        if re.search(rf"\b{re.escape(name)}\b(?![ \t]+as\b)|\bas[ \t]+{re.escape(name)}\b", m.group(2)):
            return m.group(1)
    return ""


def _built(sources: list[tuple[str, str]]) -> tuple[dict, dict]:
    """({attribute: {owning class: label}}, {file: {module-level or local name: label}}) of the SDK objects built."""
    tops = set()
    for rel, _ in sources:
        seg = rel.split("/")
        tops.add((seg[1] if len(seg) > 2 and seg[0] in ("src", "lib", "python") else seg[0]).removesuffix(".py"))
    attrs: dict[str, dict[str, str]] = {}
    names: dict[str, dict[str, str]] = {}
    for rel, src in sources:
        if "import" not in src:
            continue
        for m in BUILD.finditer(src):
            is_self, var, prefix, cls = m.group(1), m.group(2), m.group(3), m.group(4)
            mod = _package(src, prefix, cls)
            top = mod.split(".")[0]
            if not mod or mod.startswith(".") or top in STDLIB or top in tops or NOT_API.search(top):
                continue
            if not (SDK_NAME.search(cls) or API_KW.search(src[m.end():m.end() + 600].split("\n\n")[0])):
                continue
            label = f"{cls} ({top})"
            if is_self:
                owner = [c.group(1) for c in CLASS.finditer(src[:m.start()])]
                if owner:
                    attrs.setdefault(var, {})[owner[-1]] = label
            else:
                names.setdefault(rel, {})[var] = label
    return attrs, names


def _stops(stmts, nested: bool = False) -> bool:
    """The loop ends at a result: a `return` anywhere in its body, or a `break` of its own (not of a loop inside it)."""
    for st in stmts:
        if isinstance(st, ast.Return) or (isinstance(st, ast.Break) and not nested):
            return True
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        inner = nested or isinstance(st, (ast.For, ast.AsyncFor, ast.While))
        if _stops([c for c in ast.iter_child_nodes(st) if isinstance(c, (ast.stmt, ast.ExceptHandler, ast.match_case))], inner):
            return True
    return False


def py_sdk_loop_sites(sources: list[tuple[str, str]], trees: dict) -> list[dict]:
    """`sources`: [(rel, src)] of every Python file; `trees`: the files already parsed, by path."""
    attrs, names = _built(sources)
    if not attrs and not names:
        return []
    bases: dict[str, set[str]] = {}
    for _, src in sources:
        for c in CLASS.finditer(src):
            bases.setdefault(c.group(1), set()).update(b.strip().split(".")[-1].split("[")[0] for b in (c.group(2) or "").split(",") if b.strip())

    def derives(cls: str, owners: dict, depth: int = 0) -> str:
        if cls in owners:
            return owners[cls]
        if depth < 5:
            for b in bases.get(cls, ()):
                got = derives(b, owners, depth + 1)
                if got:
                    return got
        return ""

    out: list[dict] = []
    for rel, src in sources:
        here = names.get(rel) or {}
        if not ("for " in src and (here or any(f"self.{a}." in src for a in attrs))):
            continue
        tree = trees.get(rel)
        if tree is None:
            try:
                tree = ast.parse(src)
            except (SyntaxError, ValueError, RecursionError):
                continue
        parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        lines = src.splitlines()
        seen: set = set()
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                continue
            recv = n.func.value
            if isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name) and recv.value.id == "self" and recv.attr in attrs:
                owners = attrs[recv.attr]
            elif isinstance(recv, ast.Name) and recv.id in here:
                owners = None
            else:
                continue
            fn, loop, cls, p = None, None, None, parents.get(n)
            while p is not None:
                if isinstance(p, ast.Lambda) and fn is None:
                    break
                if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn is None:
                    fn = p
                elif isinstance(p, ast.ClassDef):
                    cls = cls or (p if fn is not None else None)
                    break
                elif fn is None and loop is None and isinstance(p, (ast.For, ast.ListComp)):
                    loop = p
                p = parents.get(p)
            if fn is None or loop is None:
                continue
            label = derives(cls.name, owners) if owners is not None and cls is not None else here.get(getattr(recv, "id", ""), "")
            it = loop.iter if isinstance(loop, ast.For) else loop.generators[0].iter
            if not label or any(x is n for x in ast.walk(it)) or (id(loop), n.func.attr) in seen:
                continue            # the call that gives the items is made once, not per item
            seen.add((id(loop), n.func.attr))
            aside = "" if isinstance(loop, ast.ListComp) or _py_loop_kind(loop) == "each" else "a retry, poll or pagination loop"
            if isinstance(loop, ast.For):
                targets, body = _names(loop.target), list(_walk_body(ast.Module(body=loop.body, type_ignores=[])))
            else:
                targets, body = set().union(*[_names(g.target) for g in loop.generators]), list(_walk_body(loop.elt))
            if not aside and isinstance(loop, ast.For) and _stops(loop.body):
                aside = "the loop stops at its first result (a search or a fallback over alternatives), not one call per item"
            dep = "" if aside else _dependence(n, body, targets, "sdk", n.func.attr, "sdk")
            why = "" if aside else (WHY if not dep or "stops at a result" in dep else dep)     # a break of a loop inside is not this loop's
            ln = n.lineno
            code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
            call = f"{label.split(' ')[0]}.{n.func.attr}"
            awaited = isinstance(parents.get(n), ast.Await)
            out.append({"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                        "symbol": f"{cls.name}.{fn.name}" if cls is not None else fn.name, "scenario": "calls_in_loop", "call": call,
                        "text": f"calls_in_loop:{call}:{code}", "code": code, "in_async": isinstance(fn, ast.AsyncFunctionDef),
                        "function": fn.name, "in_function": True, "lib": label, "verb": n.func.attr, "sdk": "client",
                        "mode": "await" if awaited else "sync", "batch": False, "independent": False, "dependent_why": why,
                        "items_code": None, "items_from": ast.unparse(it)[:80], "loop_line": loop.lineno,
                        "loop": "retry" if aside else "each", "aside": aside, "replay": False, "kwargs": {}, "dynamic": []})
    return out
