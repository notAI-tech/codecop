"""The dbconn kind for Rust (docs/kinds.md 9a): where a PostgreSQL connection or pool is made, read with tree-sitter.
Syntax only; nothing of the repository runs, and credentials in a URL are cut out of what is kept.

  sqlx              `PgPoolOptions::new()...`, `PgPool::connect*`, `Pool::<Postgres>::connect*`: a pool.
  sqlx-connection   `PgConnection::connect*(...)`: one connection, no pool.
  tokio-postgres    `tokio_postgres::connect(...)`, `postgres::Client::connect(...)`: one connection, no pool.
  deadpool          `Pool::builder(manager)` / `config.create_pool(...)` of deadpool-postgres (or deadpool-diesel's postgres).
  bb8               `Pool::builder()` in a file that uses bb8 with a PostgreSQL manager.

A constructor inside a function that is not a constructor, a start-up function or a factory (the calls kind's Rust rules)
is built on every call of it (`per_call`): on a request or job path that is a new connection, or a new pool, per task.

What the libraries do by default (general facts): sqlx's pool has 10 connections and waits 30 s for one
(`acquire_timeout`); bb8 has 10 and waits 30 s (`connection_timeout`): bounded, no finding. deadpool sets no timeouts at
all unless `wait_timeout` / `timeouts` (with a runtime) is given: a task waits for a pool slot forever when every
connection is busy (`pool_wait: forever`). None of them sets a statement timeout: the kind's `no_statement_timeout` risk.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text
from .java import redact

TRIGGER = re.compile(r"PgPool|PgConnection|Postgres|tokio_postgres|deadpool|bb8|postgres::Client")
POOLS = re.compile(r"(?:^|::)(PgPoolOptions::new|PgPool::connect(?:_lazy|_with|_lazy_with)?|Pool::<\s*(?:sqlx::)?Postgres\s*>::connect(?:_lazy|_with|_lazy_with)?)$")
ONE_CONNECTION = re.compile(r"(?:^|::)(PgConnection::connect(?:_with)?|tokio_postgres::connect|postgres::Client::connect)$")
DEADPOOL_FILE = re.compile(r"deadpool_postgres|deadpool_diesel::postgres|deadpool::managed")
DEADPOOL_WAIT = re.compile(r"\.wait_timeout\s*\(|\.timeouts\s*\(|\bTimeouts\s*\{|\bwait\s*[:=]\s*Some\b|\btimeouts\.wait\b")
BB8_FILE = re.compile(r"\bbb8(_postgres|_diesel)?\b")
PG_MANAGER = re.compile(r"PostgresConnectionManager|bb8_postgres|AsyncPgConnection|PgConnection|tokio_postgres")
ONE_OFF_FN = re.compile(r"(?i)^(migrat\w*|health\w*|ping\w*|check\w*|wait_for\w*|is_(alive|healthy|up|ready)\w*|seed\w*|test\w*)$")


def _client(path: str, callee: str, src: str) -> str:
    if POOLS.search(path):
        return "sqlx"
    m = ONE_CONNECTION.search(path)
    if m:
        return "sqlx-connection" if m.group(1).startswith("PgConnection") else "tokio-postgres"
    if DEADPOOL_FILE.search(src) and (re.search(r"(^|::)Pool::builder$", path) or callee.endswith(".create_pool")):
        return "deadpool"
    if re.search(r"(^|::)Pool::builder$", path) and BB8_FILE.search(src) and PG_MANAGER.search(src):
        return "bb8"
    return ""


def sites(root: Path, by_lang: dict, cfg: dict, test_path, pool_guard) -> list[dict]:
    files = list((by_lang or {}).get("rust") or [])
    if not files:
        return []
    from ..calls.extract import _rust_chain_top, _rust_client_aside, _rust_fn, _rust_path, _rust_uses
    from ..regex.extract import _ancestors, _line, _t, _walk, parser
    out: list[dict] = []
    for rel in files:
        if test_path.search(rel):
            continue
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        tree = parser("rust").parse(src.encode())
        uses = _rust_uses(src)
        lines = src.splitlines()
        seen: set = set()
        for n in _walk(tree.root_node):
            if n.type != "call_expression":
                continue
            callee = _t(n.child_by_field_name("function"))
            if "\n" in callee and not callee.strip().endswith("create_pool"):
                continue
            client = _client(_rust_path(re.sub(r"\s+", "", callee), uses), re.sub(r"\s+", "", callee), src)
            if not client:
                continue
            if any(a.type == "mod_item" and re.fullmatch(r"tests?", _t(a.child_by_field_name("name"))) for a in _ancestors(n)):
                continue
            top = _rust_chain_top(n)
            if top.id in seen:
                continue
            seen.add(top.id)
            ln = _line(n)
            chain = "\n".join(lines[ln - 1: min(top.end_point[0] + 1, ln - 1 + int(cfg["max_call_lines"]))])
            fn, name, _is_async, _off = _rust_fn(n)
            once = fn is None or bool(_rust_client_aside(top, fn, name)) or bool(ONE_OFF_FN.match(name or ""))
            settings = {}
            m = re.search(r"\.(?:max_connections|max_size)\s*\(\s*([\d_]+)", chain)
            if m:
                settings["max_connections"] = int(m.group(1).replace("_", ""))
            if re.search(r"\.(?:acquire_timeout|connection_timeout|wait_timeout)\s*\(", chain):
                settings["pool_wait_timeout"] = "set"
            pool = client in ("sqlx", "deadpool", "bb8")
            out.append({"file": rel, "line": ln, "language": "rust", "client": client, "engine": "postgres", "call": redact(chain)[:3000],
                        "nullpool": False, "in_function": fn is not None, "function": name, "file_sets_max_open": True,
                        "file_has_tasks": False, "indented": True, "pool_guard": pool_guard(src, client, chain), "own_timeout": False,
                        "per_call": not once, "settings": settings,
                        "per_call_how": (f"a {client} pool built in the function" if pool else "a connection opened in the function: no pool"),
                        "pool_wait": "forever" if client == "deadpool" and not DEADPOOL_WAIT.search(src) else ""})
    return out


__all__ = ["sites"]
