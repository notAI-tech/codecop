"""Writes through a queue: a consumer that inserts into the table a message names (parsed, no model).

A consumer of a subject may route each message by a `table` (or `table_name`) field of its envelope: the table the row
lands in comes from the message, so the consumer's insert names no table its publishers can be tied to. The publishers
are the real writers. Per repository (`apply`, before tie.py):
- a publish to a queue whose message names a table (`{"table": X}`, `table=X`) is read; X is a literal or constant, or a
  parameter of the publishing function, then each caller's argument for it (a literal, a constant, a local unpacked
  from a constant tuple `db, table = TARGET`), up to two helpers back (`queue_row(table="t")` -> `publish(..)`). Each
  such call is kept as a pending write (`via:queue/<subject>`), tied to entry points like any write;
- a consumer of the queue (not a smoke test or helper script) whose code reads the envelope's table field is a
  router: a match arm on the table literal that picks a variant (`Some("t") => Kind::A`) and an arm of that variant
  naming a configuration field of table names (`Kind::A => self.tables.x`) give the table the row lands in; a consumer
  with no such arms inserts into the table the message names.
After the repositories are merged (`finish`, from join.join), each pending write to a queue with a routing consumer
becomes a write to the routed table, `how: insert via queue`, citing the publisher line (`at`), the consumer's route arm
(`through_at`) and its insert (`insert_at`). Pending writes to a queue no router consumes are dropped.
"""

from __future__ import annotations

import os
import re

from ..discover import workflow_starts as ws
from .base import Source
from .model import Map, at, norm_name

PENDING = "via:queue/"
TABLE_KEY = re.compile(r"""["'](?:table|table_name)["']\s*:\s*([^,}\n]+)|\b(?:table|table_name)\s*=\s*([^,)\n]+)""")
READS_TABLE = re.compile(r"""(?:\.get\(\s*|\[\s*)["']table(?:_name)?["']|\b(?:envelope|msg|message|payload|event|key|req|request|body)\.table(?:_name)?\b""")
ARM = re.compile(r"""Some\(\s*"([\w.]+)"\s*\)\s*\)?\s*=>\s*\{?\s*(?:Some\(\s*)?([A-Z]\w*)::([A-Z]\w*)""")
TUPLE = r"""(?m)^\s*{name}\s*(?::[^=\n]+)?=\s*\(\s*["']([^"'\n]*)["']\s*,\s*["']([^"'\n]*)["']\s*,?\s*\)"""
EXT = (".py", ".rs", ".go", ".ts", ".js")


def _lines_to(text: str, line: int) -> int:
    pos = 0
    for _ in range(max(line - 1, 0)):
        pos = text.find("\n", pos) + 1
        if pos <= 0:
            return len(text)
    return pos


class _Ctx:
    def __init__(self, src: Source):
        self.src = src
        self.files = [f for f in src.code_files() if f.endswith(EXT)]
        self._texts: dict[str, str] = {}
        by_lang: dict[str, list[str]] = {}
        for f in self.files:
            by_lang.setdefault({"py": "python", "rs": "rust", "go": "go"}.get(f.rsplit(".", 1)[-1], "typescript"), []).append(f)
        self.index = ws.constants(src.root, by_lang, {f: self.text(f) for f in self.files})

    def text(self, f: str) -> str:
        t = self._texts.get(f)
        if t is None:
            t = self._texts[f] = "\n".join(self.src.lines(f))
        return t

    def tuple_item(self, name: str, k: int, here: str) -> str:
        """Item k of a constant tuple of two strings (`TARGET = ("db", "table")`), this file first."""
        rx = re.compile(TUPLE.format(name=re.escape(name.split(".")[-1])))
        for f in [here] + [x for x in self.files if x != here and x.endswith(".py")]:
            mm = rx.search(self.text(f))
            if mm and k < 2:
                return mm.group(k + 1)
        return ""

    def value(self, expr: str, f: str, pos: int) -> tuple[str, str]:
        """(table, "") for a literal, constant or local given one; ("", param) when it is a parameter of the function."""
        from .chwrites import _params
        e = expr.strip().rstrip(",").strip()
        v = ws.resolve(e, f, self.index)
        if v:
            return v, ""
        if not re.fullmatch(r"[A-Za-z_]\w*", e):
            return "", ""
        text = self.text(f)
        fn, first = self.src.enclosing(f, text.count("\n", 0, pos) + 1)
        if not first:
            return "", ""
        body = text[_lines_to(text, first):pos]
        for mm in reversed(list(re.finditer(rf"(?m)^\s*([\w\s,]*\b{re.escape(e)}\b[\w\s,]*?)\s*=\s*(.+?)\s*$", body))):
            names = [x.strip() for x in mm.group(1).split(",")]
            if e not in names:
                continue
            if len(names) > 1:
                return self.tuple_item(mm.group(2).strip(), names.index(e), f), ""
            v = ws.resolve(mm.group(2), f, self.index)
            return (v or ""), ""
        if e in _params(text, _lines_to(text, first)):
            return "", e
        return "", ""

    def callers(self, fn: str, param: str, home: str, depth: int) -> list[tuple[str, str, int]]:
        """(table, file, line) for each call of `fn` whose argument for `param` names a table."""
        from ..discover.outbound import _args
        from .chwrites import _params
        out: list[tuple[str, str, int]] = []
        ht = self.text(home)
        dm = re.search(rf"(?m)^\s*(?:async\s+)?(?:def|fn|func|function)\s+{re.escape(fn)}\s*\(", ht)
        params = _params(ht, dm.start()) if dm else []
        k = params.index(param) if param in params else -1
        rx = re.compile(rf"(?<![\w]){re.escape(fn)}\s*\(")
        ext = os.path.splitext(home)[1]
        for f in self.files:
            if not f.endswith(ext):
                continue
            t = self.text(f)
            if fn not in t:
                continue
            for c in rx.finditer(t):
                if re.search(r"\b(?:def|fn|func|function)\s+$", t[max(0, c.start() - 12):c.start()]):
                    continue
                args = _args(t, c.end())
                kw = [a.split("=", 1)[1] for a in args if re.match(rf"\s*{re.escape(param)}\s*=", a)]
                expr = kw[0] if kw else (args[k] if 0 <= k < len(args) and "=" not in args[k].split("(")[0] else "")
                if not expr:
                    continue
                table, again = self.value(expr, f, c.start())
                line = t.count("\n", 0, c.start()) + 1
                if table:
                    out.append((table, f, line))
                elif again and depth < 2:
                    outer, _ = self.src.enclosing(f, line)
                    if outer and outer != fn:
                        out += self.callers(outer, again, f, depth + 1)
        return out


def apply(m: Map, src: Source) -> dict:
    """Pending writes of the publishers that name a table, and the routes of the consumers that route on it."""
    sends = [l for l in m.links if l["type"] == "writes" and l["to"].startswith("store:queue/") and l["from"].startswith("unit:")]
    takes = [l for l in m.links if l["type"] == "reads" and l["to"].startswith("store:queue/") and not l.get("helper")]
    if not sends and not takes:
        return {}
    ctx = _Ctx(src)
    counts = {"pending": 0, "routers": 0}
    seen = set()
    for l in sends:
        f, _, n = l["at"].rpartition(":")
        if not f.endswith(EXT) or not n.split("-")[0].isdigit():
            continue
        line = int(n.split("-")[0])
        text = ctx.text(f)
        fn, first = src.enclosing(f, line)
        if not first:
            continue
        body = text[_lines_to(text, first):_lines_to(text, line + 1)]
        mm = TABLE_KEY.search(body)
        if not mm:
            continue
        expr = mm.group(1) or mm.group(2)
        table, param = ctx.value(expr, f, _lines_to(text, first) + mm.start())
        found = [(table, f, line)] if table else ctx.callers(fn, param, f, 0) if param else []
        q = l["to"][len("store:queue/"):]
        for t, cf, cl in found:
            key = (q, t, cf, cl)
            if key in seen or not re.fullmatch(r"[\w.]+", t):
                continue
            seen.add(key)
            cfn, cfirst = src.enclosing(cf, cl)
            uid = m.id("unit", f"{cf}#{cfn or '?'}")
            m.add({"id": uid, "type": "unit", "kind": "function", "name": cfn or "", "at": at(cf, cfirst or cl), "found": "parsed"})
            m.link({"type": "writes", "from": uid, "to": PENDING + q, "how": "publish", "at": at(cf, cl), "table": t,
                    "found": "parsed", "found_by": "table named in a message to a queue"})
            counts["pending"] += 1
    routes: dict[str, list[dict]] = {}
    for l in takes:
        f = l["at"].rpartition(":")[0]
        q = l["to"][len("store:queue/"):]
        r = _router(m, ctx, f)
        if r and r not in routes.get(q, []):
            routes.setdefault(q, []).append(r)
            counts["routers"] += 1
    if routes:
        m.product["via_queue_routes"] = routes
    return {k: v for k, v in counts.items() if v}


def _scope(ctx: _Ctx, f: str) -> list[str]:
    """The consumer's own code: its crate (nearest Cargo.toml) for Rust, else its file."""
    if not f.endswith(".rs"):
        return [f]
    d = os.path.dirname(f)
    while d and not os.path.exists(os.path.join(str(ctx.src.root), d, "Cargo.toml")):
        d = os.path.dirname(d)
    return [x for x in ctx.files if x.endswith(".rs") and x.startswith(d + "/" if d else "")]


def _router(m: Map, ctx: _Ctx, f: str) -> dict | None:
    from .chwrites import _ConfigFields
    files = _scope(ctx, f)
    if not any(READS_TABLE.search(ctx.text(x)) for x in files):
        return None
    fields = _ConfigFields(ctx.src, files)
    inserts: dict[str, str] = {}        # table -> the consumer code's (first) insert line
    by_line: dict[tuple[str, str], list[int]] = {}      # (file, table) -> insert lines
    for l in m.links:
        if l["type"] == "writes" and l["at"].rpartition(":")[0] in files:
            name = (m.things.get(l["to"]) or {}).get("name")
            n = l["at"].rpartition(":")[2].split("-")[0]
            if name and n.isdigit():
                inserts.setdefault(name.lower(), l["at"])
                by_line.setdefault((l["at"].rpartition(":")[0], name.lower()), []).append(int(n))
    arms: dict[str, list[dict]] = {}
    for x in files:
        t = ctx.text(x)
        for a in ARM.finditer(t):
            lit, enum, var = a.groups()
            tables: list[str] = []
            own: dict[str, str] = {}        # table -> an insert inside an arm of the variant
            for y in files:
                ty = ctx.text(y)
                for v in re.finditer(rf"\b{re.escape(enum)}::{re.escape(var)}\s*=>", ty):
                    nxt = re.search(rf"\b{re.escape(enum)}::\w+\s*=>|\n\s*_\s*=>", ty[v.end():v.end() + 800])
                    arm = ty[v.end():v.end() + (nxt.start() if nxt else 800)]
                    l0 = ty.count("\n", 0, v.start()) + 1
                    l1 = l0 + arm.count("\n")
                    for fm in re.finditer(r"\b\w*tables?\.(\w+)\b", arm):
                        for name in fields.values(fm.group(1)):
                            if name not in tables:
                                tables.append(name)
                            hit = [n for n in by_line.get((y, name.lower()), []) if l0 <= n <= l1]
                            if hit and name.lower() not in own:
                                own[name.lower()] = at(y, hit[0])
            row = {"at": at(x, t.count("\n", 0, a.start()) + 1), "tables": [
                {"table": n, **({"insert_at": own.get(n.lower()) or inserts[n.lower()]} if n.lower() in inserts else {})}
                for n in tables]}
            if tables:
                arms.setdefault(lit, []).append(row)
    if arms:
        return {"consumer": f, "arms": arms}
    return {"consumer": f, "pass_through": True, "inserts": inserts}


def finish(m: Map) -> dict:
    """Pending writes to a queue a router consumes become writes to the routed tables; the rest go."""
    pend = [l for l in m.links if l["to"].startswith(PENDING)]
    if not pend:
        return {}
    repos = m.product.get("repos")
    routes: dict[str, list[tuple[str, dict]]] = {}
    for r in repos or [{"repo": "", "via_queue_routes": m.product.get("via_queue_routes")}]:
        for q, rs in (r.get("via_queue_routes") or {}).items():
            routes.setdefault(q, []).extend((r["repo"] if repos else m.repo, x) for x in rs)
    keep = [l for l in m.links if not l["to"].startswith(PENDING)]
    m.links, m._link_keys = keep, {(l["type"], l["from"], l["to"], l.get("at")) for l in keep}
    counts: dict = {"writes": 0, "not_routed": 0, "tables": {}}

    def qual(repo: str, a: str) -> str:
        return f"{repo}:{a}" if repos and a and not a.startswith(repo + ":") else a
    for l in pend:
        q = l["to"][len(PENDING):]
        th = m.things.get(l["from"])
        if th is not None and th.get("effects") is not None:
            th["effects"] = [e for e in th["effects"] if e.get("writes") != l["to"]]
        hit = False
        for repo, r in routes.get(q, []):
            rows = [{"table": l["table"], "insert_at": (r.get("inserts") or {}).get(l["table"].lower(), "")}] \
                if r.get("pass_through") else [dict(t, through_at=a["at"]) for a in r["arms"].get(l["table"], []) for t in a["tables"]]
            for row in rows:
                sid = _store(m, repo, row["table"])
                n = {k: v for k, v in l.items() if k not in ("to", "table", "how", "found_by")}
                n.update({"to": sid, "how": "insert via queue", "via_queue": q, "found_by": "table named in a message to a queue"})
                if l["table"] != row["table"]:
                    n["message_table"] = l["table"]
                for k in ("through_at", "insert_at"):
                    if row.get(k):
                        n[k] = qual(repo, row[k])
                m.link(n)
                hit = True
                counts["writes"] += 1
                counts["tables"][m.things[sid]["name"]] = counts["tables"].get(m.things[sid]["name"], 0) + 1
                if th is not None and th["type"] == "entry" and {"writes": sid} not in th["effects"]:
                    th["effects"].append({"writes": sid})
                from .base import how_often
                fb = {"by": l["from"], "how_often": how_often(th if th is not None and th["type"] == "entry" else None),
                      "how": "insert via queue", "at": l["at"]}
                if fb not in m.things[sid].setdefault("filled_by", []):
                    m.things[sid]["filled_by"].append(fb)
        counts["not_routed"] += not hit
    m.product["via_queue"] = counts
    return counts


def _store(m: Map, repo: str, name: str) -> str:
    sid = f"store:{repo or m.repo}/{norm_name(name).lower()}"
    if sid not in m.things:
        m.add({"id": sid, "type": "store", "kind": "table", "name": norm_name(name), "columns": [], "at": "",
               "unknown": ["definition"], "filled_by": [], "found": "parsed"})
    return sid
