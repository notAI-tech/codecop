"""Entry points, stores, links and what fills each store, from discover's inventory (parsed, no model).

An entry point is anything the system does when triggered (request, page, schedule, message, command, start-up). Its
reads and effects are the statements its call graph reaches (`origins`). A store's `filled_by` names each writer, how
often it runs (its trigger) and what it reads. A statement whose target is a run-time name (a view refreshed by a
helper that takes the name) is resolved by following its callers to the line that names the store.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .. import heat
from ..discover import LANG_BY_EXT, TEXT_EXTS, _env_file, list_files
from ..discover.base import is_test_path
from .model import Map, at, norm_name

ENTRY_KIND = {"http": "endpoint", "job": "job", "consumer": "consumer", "workflow": "workflow", "activity": "workflow",
              "cli": "command", "main": "startup"}
PER_TRIGGER = {"endpoint": "per request", "page": "per page view", "action": "per request", "consumer": "per message",
               "command": "when run", "startup": "at start", "workflow": "per workflow run", "job": "when run",
               "process": "while its process runs"}
SKIP_ROLES = {"test", "migration", "migrations"}
DEF_RX = re.compile(
    r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)\s*\(|"                                  # Go
    r"^\s*(?:async\s+)?def\s+(\w+)\s*\(|"                                        # Python
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)\s*\(|"  # JS / TS
    r"^\s*(?:export\s+)?(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*(?::[^=]+)?=>|"
    r"^\s*(?:public|private|protected|static|\s)*[\w<>\[\],]+\s+(\w+)\s*\([^;]*\)\s*(?:throws\s+[\w., ]+)?\{\s*$")
RUST_DEF_RX = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+\"\w+\"\s+)?fn\s+(\w+)")
CLOSURE_RX = re.compile(r"\bfunc\s*\(|=>\s*\{?\s*$|\bfunction\s*\(|\blambda\b")
SETTING_KEY_RX = re.compile(r"""["']([\w.\-]*(?:interval|cron|schedule|every|period)[\w.\-]*)["']""", re.I)
CONST_RX = re.compile(r"""^\s*(?:export\s+)?(?:const\s+|var\s+|let\s+|final\s+|static\s+)*([A-Za-z_]\w*)\s*(?::\s*\w+\s*)?:?=\s*["'`]([\w.\-/]+)["'`]\s*;?\s*(?://.*|#.*)?$""")


class Source:
    """The repository's text files, read once; `.env` files are never read."""

    def __init__(self, root: Path):
        self.root = root
        self.files = [f for f in list_files(root) if not _env_file(os.path.basename(f))]
        self._lines: dict[str, list[str]] = {}
        self._consts: dict[str, set[str]] | None = None

    def lines(self, rel: str) -> list[str]:
        got = self._lines.get(rel)
        if got is None:
            try:
                got = (self.root / rel).read_text(errors="replace").splitlines()
            except OSError:
                got = []
            self._lines[rel] = got
        return got

    def line(self, rel: str, n: int) -> str:
        ls = self.lines(rel)
        return ls[n - 1] if 0 < n <= len(ls) else ""

    def code_files(self, like: str = "") -> list[str]:
        ext = os.path.splitext(like)[1]
        lang = LANG_BY_EXT.get(ext)
        return [f for f in self.files if LANG_BY_EXT.get(os.path.splitext(f)[1]) and (not lang or LANG_BY_EXT.get(os.path.splitext(f)[1]) == lang)
                and not is_test_path(f)]

    def enclosing(self, rel: str, n: int) -> tuple[str, int]:
        """The named function a line is in: (name, its first line); ("", 0) when none is found above it."""
        ls = self.lines(rel)
        rx = RUST_DEF_RX if rel.endswith(".rs") else DEF_RX      # Rust: `fn` only (`match f(x) {` is not a definition)
        for i in range(min(n, len(ls)) - 1, -1, -1):
            m = rx.match(ls[i])
            if m:
                return next(g for g in m.groups() if g), i + 1
        return "", 0

    def callers(self, name: str, like: str) -> list[tuple[str, int]]:
        rx = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(")
        out = []
        for f in self.code_files(like):
            for i, text in enumerate(self.lines(f)):
                if rx.search(text) and not DEF_RX.match(text):
                    out.append((f, i + 1))
        return out

    def consts(self) -> dict[str, set[str]]:
        """String constants of the code: name -> values (`viewName = "daily_totals"`, `const T = 'orders'`)."""
        if self._consts is None:
            self._consts = {}
            for f in self.code_files():
                for text in self.lines(f):
                    m = CONST_RX.match(text)
                    if m:
                        self._consts.setdefault(m.group(1), set()).add(m.group(2))
        return self._consts

    def setting_default(self, key: str) -> tuple[str, str] | None:
        """The default a repository gives a setting key: a line that quotes the key and a value after it. (line text, at)."""
        rx = re.compile(rf"""["']{re.escape(key)}["']\s*[,:=]\s*(.+)$""")
        hits = []
        for f in self.files:
            if os.path.splitext(f)[1] not in TEXT_EXTS or is_test_path(f):
                continue
            for i, text in enumerate(self.lines(f)):
                m = rx.search(text)
                if m:
                    hits.append(("migration" in f.lower(), f, i + 1, m.group(1)))
        if not hits:
            return None
        hits.sort()
        _, f, n, value = hits[0]
        return value.strip().rstrip(",;)").strip(), at(f, n)


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip())


def guards(src: Source, rel: str, n: int, start: int) -> list[dict]:
    """Conditions a line runs under, in its function: an enclosing `if` (when) and an early return before it (unless)."""
    ls = src.lines(rel)
    out, level = [], _indent(ls[n - 1]) if 0 < n <= len(ls) else 0
    in_else = False
    i = n - 2
    while i >= max(start, 0):
        text = ls[i]
        if not text.strip():
            i -= 1
            continue
        m = re.match(r"^\s*(?:\}\s*else\s+)?if\s*(.+?)\s*(?:\{|:)\s*$", text)
        cond = _cond(m.group(1)) if m else ""
        if re.match(r"^\s*\}?\s*else\s*(?:\{|:)\s*$", text) and _indent(text) < level:
            in_else, level = True, _indent(text) + 1      # the `if` it belongs to is at this indent: it reads "unless"
        elif m and _indent(text) < level:
            if not ERROR_CHECK.search(cond):
                out.append(_with_default(src, {"unless" if in_else else "when": cond, "at": at(rel, i + 1)}))
            level, in_else = _indent(text), False
        elif m and _indent(text) == level and not in_else:
            body = [ls[j].strip() for j in range(i + 1, min(i + 4, n - 1))]
            if body and re.match(r"^return\b", body[0]) and (len(body) == 1 or body[1] in ("}", "")) and not ERROR_CHECK.search(cond):
                out.append(_with_default(src, {"unless": cond, "at": at(rel, i + 1)}))
        elif _indent(text) < level and not text.strip().startswith(("}", ")", "]")):
            level = _indent(text)
        i -= 1
    return out


ERROR_CHECK = re.compile(r"^\s*!?\s*\(?\s*err(?:or)?\s*(?:[!=]==?\s*(?:nil|null|None|undefined))?\s*\)?\s*$|\berr(?:or)?\s*[!=]==?\s*(?:nil|null|None)\b")


def _cond(text: str) -> str:
    text = text.strip()
    if text.startswith("(") and text.endswith(")") and text.count("(") == text.count(")"):
        text = text[1:-1].strip()
    return text


def _with_default(src: Source, g: dict) -> dict:
    """A condition on a setting read by its key: the default the repository gives that key."""
    k = re.search(r"""["']([\w\-]+(?:\.[\w\-]+)+)["']""", g.get("when") or g.get("unless") or "")
    d = src.setting_default(k.group(1)) if k else None
    if d:
        g.update(setting=k.group(1), default=d[0].strip("'\""), default_at=d[1])
    return g


def schedule_near(src: Source, rel: str, n: int, start: int) -> dict:
    """How the line at `rel:n` is started when it sits in a closure: a schedule ({schedule, at, setting?}) when the
    closure is handed to a scheduler, else the callback's name ({callback, at}). {} when it is not in a closure."""
    ls = src.lines(rel)
    level = _indent(ls[n - 1]) if 0 < n <= len(ls) else 0
    for i in range(n - 2, max(start, 0) - 1, -1):
        text = ls[i]
        if not text.strip() or _indent(text) >= level:
            continue
        if not CLOSURE_RX.search(text):
            level = _indent(text)
            continue
        window = "\n".join(ls[max(start - 1, i - 3):i + 1])
        if not heat._SCHED_CONTEXT.search(text):
            m = re.search(r"(\w+)\s*[:=]\s*(?:async\s*)?(?:func|function|\()", text) or re.search(r"(\w+)\(\s*(?:func|function|\(|async)", text)
            return {"callback": m.group(1) if m else "", "at": at(rel, i + 1)}
        got = heat.schedule_in(window)
        if got:
            return {"schedule": got[1].removeprefix("schedule "), "at": at(rel, i + 1)}
        for j in range(i, max(start - 1, 0) - 1, -1):
            k = SETTING_KEY_RX.search(ls[j])
            if k:
                d = src.setting_default(k.group(1))
                got = heat.schedule_in(d[0]) if d else None
                return {"schedule": got[1].removeprefix("schedule ") if got else "", "setting": k.group(1),
                        "default_at": d[1] if d else "", "at": at(rel, i + 1)}
        return {"schedule": "", "at": at(rel, i + 1)}
    return {}


def _platform_crons(src: Source) -> dict[str, tuple[str, str]]:
    """Routes a hosting platform calls on a schedule (`vercel.json` crons): path -> (cron, at)."""
    out = {}
    if "vercel.json" not in src.files:
        return out
    try:
        doc = json.loads("\n".join(src.lines("vercel.json")))
    except ValueError:
        return out
    for c in doc.get("crons") or []:
        path, cron = c.get("path"), c.get("schedule")
        if path and cron:
            n = next((i + 1 for i, t in enumerate(src.lines("vercel.json")) if f'"{path}"' in t), 1)
            out[path.split("?")[0]] = (cron, at("vercel.json", n))
    return out


def _entry_kind(e: dict) -> str:
    base = os.path.basename(e["file"])
    if e["kind"] == "http" and re.match(r"page\.[jt]sx?$", base):
        return "page"
    if e["kind"] == "http" and re.match(r"layout\.[jt]sx?$", base):
        return "layout"
    if e["kind"] == "http" and str(e["name"]).startswith("ACTION "):
        return "action"
    return ENTRY_KIND.get(e["kind"], e["kind"])


def _entry_name(e: dict, kind: str) -> str:
    name = str(e["name"])
    if kind in ("page", "layout"):
        return f"{kind} " + name.split(" ", 1)[-1]
    if kind == "action":
        return name.split(" ", 1)[-1]
    return name


def entry_id(m: Map, e: dict) -> str:
    kind = _entry_kind(e)
    name = _entry_name(e, kind)
    return m.id("entry", name if kind == "endpoint" else f"{kind}:{name.removeprefix(kind + ' ')}")


def add_entries(m: Map, inv: dict, src: Source) -> None:
    crons = _platform_crons(src)
    for e in inv.get("entry_points") or []:
        if e["kind"] == "test":
            continue
        kind = _entry_kind(e)
        name = _entry_name(e, kind)
        trig: dict = {"at": at(e["file"], e["line"])}
        if kind in ("endpoint", "page", "layout"):
            trig["route"] = name.split(" ", 1)[-1] if kind != "endpoint" else name
        elif kind in ("job", "workflow", "consumer"):
            got = heat.declared_schedule(src.lines(e["file"]), e["line"] - 5, e["line"] + 8)
            if got:
                trig.update(schedule=got[1].removeprefix("schedule "), at=at(e["file"], got[2]))
        else:
            trig["command"] = name
        route = name.split(" ", 1)[-1]
        if kind == "endpoint" and route in crons:
            trig["schedule"], trig["schedule_at"] = crons[route]
        m.add({"id": entry_id(m, e), "type": "entry", "kind": kind, "name": name, "trigger": trig,
               "reads": [], "effects": [], "logic": [], "at": at(e["file"], e["line"]), "found": "parsed",
               **{k: True for k in ("no_store", "imported") if e.get(k)}})
        # no_store: a background loop kept with no store found; imported: the `__main__` block of a module the product imports


def store_id(m: Map, name: str) -> str:
    return m.id("store", norm_name(name).lower())


def add_tables(m: Map, inv: dict) -> None:
    for t in inv.get("tables") or []:
        if t.get("test_only") or "«" in t["name"]:
            continue
        where = (t.get("defined_at") or [""])
        m.add({"id": store_id(m, t["name"]), "type": "store", "kind": "table", "name": norm_name(t["name"]),
               "columns": [c["name"] for c in t.get("columns") or []], "at": where[0], "also_at": where[1:],
               "filled_by": [], "found": "parsed"})
        if t.get("engine"):       # a MergeTree-family engine: a ClickHouse table
            note_engine(m.things[store_id(m, t["name"])], "clickhouse", t["name"])


def note_engine(store: dict, engine: str | None, raw_name: str = "") -> None:
    """The database engine a statement on the store was read as (not a project default), and the schema or database
    its name was qualified with: join.py joins same-name stores of two repositories only when these do not differ."""
    if engine and engine not in store.setdefault("engines", []):
        store["engines"].append(engine)
    parts = re.sub(r'["`\[\]]', "", raw_name or "").split(".")
    if len(parts) > 1 and re.fullmatch(r"\w+", parts[-2]) and parts[-2] not in store.setdefault("schemas", []):
        store["schemas"].append(parts[-2])


def unit_of_path(m: Map, text: str) -> str:
    """`file:start-end symbol` (an origin's path) -> a code unit."""
    mm = re.match(r"^(.*?):(\d+)-(\d+) (.*)$", text)
    if not mm:
        return ""
    file, a, b, sym = mm.groups()
    uid = m.id("unit", f"{file}#{sym}")
    m.add({"id": uid, "type": "unit", "kind": "function", "name": sym, "at": at(file, int(a), int(b)), "found": "parsed"})
    return uid


def how_often(entry: dict | None) -> str:
    if not entry:
        return "not known"
    return (entry.get("trigger") or {}).get("schedule") or PER_TRIGGER.get(entry["kind"], "not known")


def _columns(site: dict) -> dict[str, list[str]]:
    from ..sqlinfo import to_parsable
    from ..usageschema import columns_used
    sql = site.get("sql") or ""
    try:
        used = columns_used(sql, site.get("engine") or "") or columns_used(to_parsable(sql)[0], site.get("engine") or "") or {}
    except Exception:       # noqa: BLE001 - a statement the scoper cannot read gives no columns
        used = {}
    return {k.lower(): sorted(c for c in v if not c.startswith("__qp") and "«" not in c) for k, v in used.items()}


def site_at(site: dict) -> str:
    return at(site["file"], site["line"], site.get("end_line"))


def app_sites(inv: dict) -> list[dict]:
    return [s for s in inv.get("call_sites") or [] if not s.get("is_test") and s.get("role") not in SKIP_ROLES]


def relations(src: Source) -> dict[tuple[str, str], str]:
    """(model, relation field) -> related model, from Prisma schema files."""
    out: dict[tuple[str, str], str] = {}
    for f in src.files:
        if not f.endswith(".prisma"):
            continue
        model, names, fields = "", set(), []
        for text in src.lines(f):
            mm = re.match(r"^\s*model\s+(\w+)\s*\{", text)
            if mm:
                model = mm.group(1)
                names.add(model)
                continue
            mm = re.match(r"^\s*(\w+)\s+(\w+)(?:\[\])?\??\s", text + " ")
            if model and mm:
                fields.append((model, mm.group(1), mm.group(2)))
        out.update({(a, b): c for a, b, c in fields if c in names})
    return out


def nested_writes(site: dict, rel: dict[tuple[str, str], str]) -> list[str]:
    """Tables a Prisma create or update also writes through a nested write (`items: { createMany: ... }`), as the
    ORM reader notes them."""
    notes = (site.get("orm") or {}).get("notes") or ""
    return [rel[(a, b)] for a, b in re.findall(r"nested write on (\w+)\.(\w+)", notes) if (a, b) in rel]


ROUTE_CALL = re.compile(r"\.(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*\((.*)$")


def origin_entry(m: Map, src: Source | None, inv: dict, o: dict) -> str:
    """The entry point an origin stands for. A start-up origin whose path runs through the function that registers routes
    is a route registered through a wrapper the inventory did not read (`g.GET(path.Join(base, "/x"), wrap(h))`): the
    route on the registration line that names the handler, its prefix constant resolved."""
    eid = entry_id(m, {"kind": o["kind"], "name": o["name"], "file": o["file"]})
    if o.get("kind") not in ("main", "cli") or not src:
        return eid
    http = [e for e in inv.get("entry_points") or [] if e["kind"] == "http"]
    path = o.get("path") or []
    for i, p in enumerate(path):
        mm = re.match(r"^(.*?):(\d+)-(\d+) (.*)$", p)
        if not mm or i == 0:
            continue
        f, a, b = mm.group(1), int(mm.group(2)), int(mm.group(3))
        if not any(e["file"] == f and a <= e["line"] <= b for e in http):
            continue
        handler = _bare(path[i - 1].rsplit(" ", 1)[-1])
        for n in range(a, b + 1):
            text = src.line(f, n)
            r = ROUTE_CALL.search(text)
            if not r or not re.search(rf"\b{re.escape(handler)}\b", r.group(2)):
                continue
            head = r.group(2).split(handler)[0]
            parts = []
            for tok in re.findall(r"""["'`]([^"'`]*)["'`]|\b([A-Za-z_]\w*)\b""", head.split("),")[0] if "path.Join" in head else head.split(",")[0]):
                if tok[0]:
                    parts.append(tok[0])
                elif tok[1] in src.consts() and len(src.consts()[tok[1]]) == 1:
                    parts.append(next(iter(src.consts()[tok[1]])))
            route = "/" + "/".join(x.strip("/") for x in parts if x.strip("/")) if parts else ""
            name = f"{r.group(1)} {route or handler}"
            rid = m.id("entry", name)
            m.add({"id": rid, "type": "entry", "kind": "endpoint", "name": name, "trigger": {"route": name, "at": at(f, n)},
                   "reads": [], "effects": [], "logic": [], "at": at(f, n), "found": "parsed"})
            return rid
        return eid
    return eid


def add_links(m: Map, inv: dict, src: Source | None = None) -> None:
    from . import sqlmodel
    rel = relations(src) if src else {}
    sites = app_sites(inv)
    if src:
        mapped = {(s['file'], s['line']) for s in sites if s.get('writes')}
        sites.extend(s for s in sqlmodel.writes(inv, src) if (s['file'], s['line']) not in mapped)
    for s in sites:
        extra = [t for t in nested_writes(s, rel) if t not in (s.get("tables") or [])] if rel and s.get("writes") else []
        if extra:
            s = {**s, "tables": list(s["tables"]) + extra, "writes": list(s["writes"]) + extra}
        tables = [t for t in s.get("tables") or [] if re.fullmatch(r"[\w.\"`$]+", t) and re.search(r"\w", t)]
        if not tables:
            if s.get("statement") == "unknown" or not s.get("parse_ok", True):
                m.not_read.append({"what": "statement not read", "at": site_at(s), "expr": (s.get("expr") or "")[:80]})
            continue
        writes = {norm_name(w).lower() for w in s.get("writes") or []}
        cols = _columns(s)
        sql = s.get("sql") or ""
        how = "upsert" if re.search(r"\bON\s+CONFLICT\b|\bON\s+DUPLICATE\b", sql, re.I) else s.get("statement")
        froms = []
        origins = [o for o in s.get("origins") or [] if o.get("kind") != "test"]
        for o in origins:
            eid = origin_entry(m, src, inv, o)
            if eid not in m.things:
                continue
            through = [u for u in (unit_of_path(m, p) for p in (o.get("path") or [])[:-1]) if u]
            froms.append((eid, through))
        if not froms:
            uid = m.id("unit", f"{s['file']}#{s.get('symbol') or '?'}")
            m.add({"id": uid, "type": "unit", "kind": "function", "name": s.get("symbol") or "", "at": site_at(s), "found": "parsed"})
            froms.append((uid, []))
        for t in tables:
            sid = store_id(m, t)
            if sid not in m.things:
                m.add({"id": sid, "type": "store", "kind": "table", "name": norm_name(t), "columns": [], "at": "",
                       "filled_by": [], "unknown": ["definition"], "found": "parsed"})
            note_engine(m.things[sid], s.get("engine") if s.get("engine_basis") != "default" else "", t)
            bare = norm_name(t).lower()
            is_write = bare in writes
            t_how = "nested write" if t in extra else how
            for fid, through in froms:
                link = {"type": "writes" if is_write else "reads", "from": fid, "to": sid, "at": site_at(s), "found": "parsed"}
                if through:
                    link["through"] = through
                if cols.get(bare):
                    link["columns"] = cols[bare]
                if is_write:
                    link["how"] = t_how
                if s.get("named_query"):
                    nq = s["named_query"]
                    link["sql_at"] = at(nq["file"], nq["line"])
                m.link(link)
                thing = m.things[fid]
                if thing["type"] == "entry":
                    key = "effects" if is_write else "reads"
                    val = {"writes": sid} if is_write else sid
                    if val not in thing[key]:
                        thing[key].append(val)
                if is_write:
                    read_from = sorted(store_id(m, x) for x in tables if norm_name(x).lower() not in writes)
                    fb = {"by": fid, "how_often": how_often(thing if thing["type"] == "entry" else None), "how": t_how,
                          "at": site_at(s)}
                    if read_from:
                        fb["from"] = read_from
                    store = m.things[sid]
                    if fb not in store["filled_by"]:
                        store["filled_by"].append(fb)


def add_outbound(m: Map, inv: dict) -> None:
    for c in inv.get("outbound_calls") or []:
        host = c.get("host_hint") or ""
        target = f"{c.get('method') or ''} {host}{c.get('path') or ''}".strip()
        xid = m.id("external", (host or c.get("path") or "?").strip("/"))
        origins = [o for o in c.get("origins") or [] if o.get("kind") != "test"]
        froms = [entry_id(m, {"kind": o["kind"], "name": o["name"], "file": o["file"]}) for o in origins]
        froms = [f for f in froms if f in m.things]
        if not froms:
            continue
        m.add({"id": xid, "type": "external", "name": host or c.get("path") or "", "seen_as": [c.get("lib") or ""],
               "connected": False, "at": at(c["file"], c["line"]), "found": "parsed"})
        for f in froms:
            m.link({"type": "calls", "from": f, "to": xid, "op": target, "at": at(c["file"], c["line"]), "found": "parsed",
                    "call": {"kind": c.get("kind") or "http", "method": c.get("method") or "", "host_hint": host, "path": c.get("path") or "",
                             **({"no_constant_path": True} if c.get("no_constant_path") else {})}})
            m.things[f]["effects"].append({"calls": xid})


def build(root: Path, inv: dict, *, repo: str, commit: str = "") -> tuple[Map, Source]:
    m = Map(repo=repo, commit=commit or (inv.get("repo") or {}).get("commit") or "")
    from ..file_roles import tests
    src = Source(root)
    excluded = tests(inv)
    if excluded:
        src.files = [f for f in src.files if f not in excluded]
        inv = {**inv, **{key: [s for s in inv.get(key) or [] if s.get("file") not in excluded]
                         for key in ("entry_points", "outbound_calls", "call_sites")}}
    add_entries(m, inv, src)
    add_tables(m, inv)
    add_links(m, inv, src)
    add_outbound(m, inv)
    for lib in (inv.get("summary") or {}).get("unread_libraries") or []:
        m.not_read.append({"what": "library with no reader", "name": lib.get("name") or lib.get("library") or str(lib)[:60],
                           **({"at": lib["at"]} if isinstance(lib, dict) and lib.get("at") else {})})
    return m, src


# --- refreshes: a store filled by a statement whose target is a run-time name --------------------------------------------

def _tokens(store_name: str, consts: dict[str, set[str]]) -> set[str]:
    return {store_name} | {k for k, vs in consts.items() if store_name in vs}


def resolve_targets(m: Map, src: Source, site: dict, names: list[str], depth: int) -> list[dict]:
    """Points that name one of `names` and lead to the site's statement: [{stores, file, line, guards}]. Followed by
    text from the site's function up its callers, at most `depth` calls."""
    consts = src.consts()
    tokens = {n: _tokens(n, consts) for n in names}
    out: list[dict] = []
    fn = re.split(r"[.)]", site.get("symbol") or "")[-1].strip() or src.enclosing(site["file"], site["line"])[0]
    todo = [(fn, site["file"], [])]
    seen = set()
    for _ in range(depth):
        nxt = []
        for name, like, gs in todo:
            if not name or name in seen:
                continue
            seen.add(name)
            for f, n in src.callers(name, like):
                window = "\n".join(src.lines(f)[max(0, n - 4):n])
                hit = sorted(v for v, toks in tokens.items() if any(re.search(rf"(?<![\w$]){re.escape(t)}(?![\w$])", window) for t in toks))
                caller, start = src.enclosing(f, n)
                if hit:
                    out.append({"stores": hit, "file": f, "line": n, "fn": caller, "start": start, "guards": gs})
                elif caller:
                    nxt.append((caller, f, gs + guards(src, f, n, start)))
        todo = nxt
    return out


def entries_reaching(m: Map, inv: dict, file: str, fn: str, src: Source | None = None) -> list[tuple[str, str]]:
    """Entry points whose traced call path holds the function `fn` of `file`, or whose handler it is: (entry, the path
    element just above `fn`, "" when the entry's own function is `fn`)."""
    out: list[tuple[str, str]] = []
    for s in inv.get("call_sites") or []:
        for o in s.get("origins") or []:
            if o.get("kind") == "test":
                continue
            path = o.get("path") or []
            for i, p in enumerate(path):
                mm = re.match(r"^(.*?):\d+-\d+ (.*)$", p)
                if mm and mm.group(1) == file and _bare(mm.group(2)) == fn:
                    eid = origin_entry(m, src, inv, o)
                    row = (eid, path[i + 1] if i + 1 < len(path) else "")
                    if eid in m.things and row not in out:
                        out.append(row)
    for e in inv.get("entry_points") or []:
        if e["file"] == file and _bare(e.get("symbol") or "") == fn and e["kind"] != "test":
            eid = entry_id(m, e)
            if eid in m.things and (eid, "") not in out:
                out.append((eid, ""))
    return out


def _bare(symbol: str) -> str:
    return re.split(r"[.)]", symbol)[-1].strip()


def _job(m: Map, f: str, fn: str, sched: dict) -> str:
    eid = m.id("entry", f"job:{f}#{fn}")
    m.add({"id": eid, "type": "entry", "kind": "job", "name": fn,
           "trigger": {k: v for k, v in {"schedule": sched["schedule"], "setting": sched.get("setting"),
                                        "default_at": sched.get("default_at"), "at": sched["at"]}.items() if v},
           "reads": [], "effects": [], "logic": [], "at": sched["at"], "found": "parsed",
           **({} if sched["schedule"] else {"unknown": ["schedule"]})})
    return eid


def _unit(m: Map, f: str, fn: str, line: int) -> str:
    uid = m.id("unit", f"{f}#{fn}")
    m.add({"id": uid, "type": "unit", "kind": "function", "name": fn, "at": at(f, line), "found": "parsed"})
    return uid


def starters(m: Map, inv: dict, src: Source, f: str, n: int, fn: str, start: int, gs: list, depth: int) -> list[dict]:
    """What makes the line `f:n` (in function `fn`) run: [{by, how_often, conditions, callback?}]. A closure handed to a
    scheduler is a job with its schedule; a closure handed on as a callback says so; otherwise the traced entry points
    that reach `fn`, except through a caller that only runs it in a closure (that caller is followed instead)."""
    gs = gs + [g for g in guards(src, f, n, start) if g not in gs]
    sched = schedule_near(src, f, n, start)
    if "schedule" in sched:
        line = int(sched["at"].rsplit(":", 1)[1])
        conds = gs + [g for g in guards(src, f, line, start) if g not in gs]
        return [{"by": _job(m, f, fn, sched), "how_often": sched["schedule"] or "not known", "conditions": conds}]
    if "callback" in sched:
        return [{"by": _unit(m, f, fn, start or n), "how_often": f"when {sched['callback'] or 'its callback'} is called",
                 "callback": sched["callback"], "callback_at": sched["at"], "conditions": gs}]
    out: list[dict] = []
    closures: set[str] = set()
    if depth > 0 and fn:
        for cf, cn in src.callers(fn, f):
            cfn, cstart = src.enclosing(cf, cn)
            if (cf, cfn) == (f, fn) or not schedule_near(src, cf, cn, cstart):
                continue
            closures.add(f"{cf}#{cfn}")
            out.extend(starters(m, inv, src, cf, cn, cfn, cstart, gs, depth - 1))
    for eid, above in entries_reaching(m, inv, f, fn, src):
        mm = re.match(r"^(.*?):\d+-\d+ (.*)$", above)
        if mm and f"{mm.group(1)}#{_bare(mm.group(2))}" in closures:
            continue        # reached only through a closure, followed above with its own trigger
        row = {"by": eid, "how_often": how_often(m.things[eid]), "conditions": gs}
        if row not in out:
            out.append(row)
    if not out:
        out.append({"by": _unit(m, f, fn, start or n), "how_often": "not known", "conditions": gs})
    return out


def add_refresh(m: Map, inv: dict, src: Source, sid: str, point: dict, how: str, depth: int = 6) -> None:
    """One way a store is refreshed: the line that names it, what starts that line, how often, under what condition."""
    store = m.things[sid]
    f, n = point["file"], point["line"]
    for st in starters(m, inv, src, f, n, point["fn"], point["start"], point["guards"], depth):
        row = {"by": st["by"], "how_often": st["how_often"], "how": how, "at": at(f, n),
               **({"conditions": st["conditions"]} if st.get("conditions") else {}),
               **({k: st[k] for k in ("callback", "callback_at") if k in st})}
        if row not in store["filled_by"]:
            store["filled_by"].append(row)
        m.link({"type": "writes", "from": st["by"], "to": sid, "how": how, "at": at(f, n), "found": "parsed"})
        thing = m.things[st["by"]]
        if thing["type"] == "entry" and {"writes": sid} not in thing["effects"]:
            thing["effects"].append({"writes": sid})
