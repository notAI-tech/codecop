"""`codecop arch view`: a built map as a static page (parsed data only: no model, no server, no network).

The page is plain files: `index.html`, `view.css`, `view.js` (copied from `viewer/`) and `data/*.js`. Data files are
scripts (`AM.put(name, {...})`), not JSON, so the page loads them from disk without a server. What is written:

    data/index.js   repositories, what sits between each pair of them (counts by kind, then the stores, queues, routes
                    and workflows themselves), and the ends that lie outside the connected code, and per repository what was read of what
                    was found (statements, writes tied to an entry point, calls matched). Small: the first screen.
    data/names.js   one row per entry point, store and value: kind, name, repository, the chunk its detail is in.
                    Everything else refers to a row by its number. The search box reads this.
    data/logic.js   values worked out in more than one place, as groups.
    data/areas.js   the areas (areas.py): each with its sentence, its entry points in parts, and per entry point that
                    does work its line (entrylines.py: takes in, works out, goes); which areas hand data to which.
    data/cover.js   the lists behind the coverage counts: statements not read, writes nothing is seen starting, calls
                    with no entry point found for the other end.
    data/e*.js      entry points: trigger, callers, calls, stores read and written with the functions on the way.
    data/s*.js      stores: every writing and reading place with the entry points that run it, per repository.
    data/v*.js      values: the rule as clauses, each with its line; the other places that work out the same value.

Stores of one name are one row (as loose.py counts them); the row says when the join has not proven them one store.
A chunk holds about `chunk_bytes` of detail and is loaded when something in it is opened.
"""

from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from pathlib import Path

from .export import clause_text, record_text
from .loose import NOT_A_FILL, ends as loose_ends
from .model import Map

ASSETS = Path(__file__).parent / "viewer"
CHUNK_BYTES = 150_000       # a detail chunk, about; one opened thing loads one chunk
PLACES = 6                  # lines kept per caller and target pair (the count is kept whole)
CLIENT = re.compile(r"^page uses client ([\w$.]+) \((.+)\)$")
GENERIC = {"count", "total", "sum", "rows", "value", "values", "detail", "read", "n", "cnt", "num", "result", "data", "amount", "id"}
TEST_PATH = re.compile(r"(^|[/_.\-])(tests?|testdata|fixtures?|__tests__|specs?|mocks?|e2e|testutil)([/_.\-]|$)", re.I)
SCHEMA_PATH = re.compile(r"\.sql$|(^|/)(migrations?|schema|schemas|ddl)(/|\.)|\.prisma$", re.I)
# What a number is about, for the order of the business-logic page. Signals that hold for any product (a naming habit,
# an SQL idiom, a database's own tables), never one repository's names.
MONEY = re.compile(r"(^|_)(costs?|prices?|priced|spend|spent|amount|revenue|budget|fees?|charges?|charged|balance|credits?|invoices?|"
                   r"invoiced|billing|billed|usd|eur|cents|payments?|refunds?|discount|tax|payout|margin|subtotal)(_|$)", re.I)
TECHNICAL = (               # how the system runs, not what the product does: listed after the others, folded
    ("speed", re.compile(r"(^|_)(p\d{2,3}|latency|duration|elapsed|ms|millis|msec|secs?|seconds|ttfb|per_second|qps|rps)(_|$)|quantile|percentile|median", re.I)),
    ("errors", re.compile(r"(^|_)(status_?codes?|http_status|[1-5]xx|errors?|timeouts?|retr(?:y|ies)|exceptions?)(_|$)", re.I)),
    ("load", re.compile(r"(^|_)(bytes|cpu|memory|mem|gpu|disk|heap|threads?|connections?)(_|$)", re.I)),
)
TIME_NAME = re.compile(r"(^|_)(at|ts|time|timestamp|date|datetime|seen)$", re.I)
COUNTER = re.compile(r"(^|_)(version|revision|seq|sequence|offset|cursor|position|generation|epoch)(_|$)", re.I)
EDGE = re.compile(r"^(?:COALESCE\(\s*)?\w*?(?:MIN|MAX)\w*\(\s*(?::?\w+\.)*(\w+)\s*\)", re.I)       # the smallest or largest of one column
SYSTEM_SCHEMAS = {"system", "information_schema", "pg_catalog", "sys", "performance_schema", "mysql"}
SYSTEM_TABLES = {"sqlite_master", "sqlite_schema", "sqlite_sequence"}
TOOL_PATH = re.compile(r"(^|/)(helper_scripts|scripts|docs|examples?|\.tmp\w*)(/|$)|/\.tmp")
RUN_TIME = re.compile(r"\?|(?<![\w:]):\w+|__\w+__|\$\d+|%s|%\(\w+\)s|\{\w*\}")      # a part of a statement filled in when it runs
AUDIENCE = {"page": 0, "endpoint": 1, "webhook": 1, "job": 2, "consumer": 2, "workflow": 2}       # who sees a number; the rest 3


def _technical(alias: str, expr: str, system: bool) -> str:
    """Why a number is about how the system runs ("" when it is about the product): one word the page counts by."""
    if system:
        return "database"
    if re.match(r"GROUPING(_ID)?\s*\(", expr.strip(), re.I):
        return "levels"         # which subtotal a row of a rollup belongs to
    names = [alias] + re.findall(r"[A-Za-z_]\w*", re.sub(r"'[^']*'", "", expr))
    for word, rx in TECHNICAL:
        if any(rx.search(n) for n in names if n):
            return word
    edge = EDGE.match(expr.strip())
    if (edge and COUNTER.search(edge.group(1))) or re.search(r"MAX\w*\(.*\)\s*\+\s*1\b", expr, re.I):
        return "counters"
    return "dates" if TIME_NAME.search(alias) or (edge and TIME_NAME.search(edge.group(1))) else ""


def _differ(sums: list[dict]) -> bool:
    """Do these places work one number out differently, in a way a person can check: a condition, a table or a formula
    written out that one place has and another has not. The same number grouped, ordered or cut another way does not
    count, nor does a filter filled in at run time (the map cannot compare what it cannot read). A model's own sentence
    about the difference, with no parts to check, is taken as it is."""
    parts: dict[str, set] = defaultdict(set)
    for sm in sums:
        for a in sm.get("aspects") or []:
            parts[str(a.get("name") or "")].add(a.get("has"))
    if not parts:
        return any(sm.get("differs") for sm in sums)
    return any(("differs" in has or {"yes", "no"} <= has) and not name.startswith(("per ", "keeps the first", "ordered by"))
               and not RUN_TIME.search(name) for name, has in parts.items())


def _defined(s: dict) -> list[list]:
    """Where a store is defined, best first: a migration or schema file, then other code, test fixtures last.
    Rows [at, in a test?]."""
    ats = [a for a in [s.get("at") or ""] + [str(x) for x in s.get("also_at") or []] if a]
    def rank(a: str) -> int:
        path = a.split(":", 1)[-1].rsplit(":", 1)[0]
        return 2 if TEST_PATH.search(path) else 0 if SCHEMA_PATH.search(path) else 1
    return [[a, 1 if rank(a) == 2 else 0] for a in sorted(dict.fromkeys(ats), key=rank)]


def repo_of(tid: str) -> str:
    return tid.split(":", 1)[-1].split("/", 1)[0]


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _loose(l: dict) -> str:
    """How a link was matched when it was matched loosely; "" for a certain one."""
    if l.get("confidence") == "path only" or str(l.get("match") or "").startswith("path only"):
        return "path only"
    return "call path guessed" if l.get("guessed") else ""


def _call_kind(l: dict) -> str:
    if l.get("how") == "request/reply":
        return "reply"
    return (l.get("call") or {}).get("kind") or "http"


def _clauses(m: Map, cl: list[dict] | None, depth: int = 0) -> list[list]:
    """Clauses as rows [kind, text, at, read by a model?, nested rows]: SQL words, the order of the record."""
    out = []
    for c in cl or []:
        k = c.get("c")
        if k in ("setup", "passthrough") or not k:
            continue
        nested = c.get("clauses")
        if k == "in_code":
            text = str(c.get("why") or "worked out in code")
        else:
            text = clause_text(m, {**c, "clauses": None} if nested else c)
        if not text:
            continue
        row = [k, text, c.get("at") or "", 1 if c.get("found") == "read" else 0]
        if nested and depth < 3:
            row.append(_clauses(m, nested, depth + 1))
        out.append(row)
    return out


class _Chunks:
    """Detail objects written in order into files of about `size` bytes; `where[id]` is the chunk an object is in."""

    def __init__(self, out: Path, prefix: str, size: int):
        self.out, self.prefix, self.size = out, prefix, size
        self.where: dict[int, int] = {}
        self.cur: dict[int, dict] = {}
        self.bytes = self.n = self.total = 0

    def add(self, key: int, obj: dict) -> None:
        self.cur[key] = obj
        self.where[key] = self.n
        self.bytes += len(_dump(obj))
        if self.bytes >= self.size:
            self.flush()

    def flush(self) -> None:
        if not self.cur:
            return
        hops: dict[tuple, int] = {}      # the functions on the way, once per chunk

        def intern(places: list[dict]) -> None:
            for p in places:
                if p.get("th"):
                    p["th"] = [hops.setdefault(tuple(h), len(hops)) for h in p["th"]]
        for obj in self.cur.values():
            for k in ("rd", "wr", "out"):
                for item in obj.get(k) or []:
                    intern(item.get("p") or [])
        body = {"i": self.cur}
        if hops:
            body["u"] = [list(h) for h in hops]
        text = f'AM.put("{self.prefix}{self.n}",{_dump(body)});\n'
        (self.out / f"{self.prefix}{self.n}.js").write_text(text, encoding="utf-8")
        self.total += len(text.encode("utf-8"))
        self.cur, self.bytes, self.n = {}, 0, self.n + 1


def load(path: Path) -> tuple[Map, str]:
    """The map file, and when it was built (Map.load does not keep that)."""
    d = json.loads(path.read_text())
    m = Map(repo=d["repo"], commit=d.get("commit", ""), links=d.get("links", []), records=d.get("records", []),
            not_read=d.get("not_read", []), product=d.get("product", {}))
    m.things = {t["id"]: t for t in d.get("things", [])}
    return m, str(d.get("built_at") or "")


def write(m: Map, out: Path, chunk_bytes: int = CHUNK_BYTES, built_at: str = "", store=None, overview_rows: int = 40) -> dict:
    """Write the page for `m` into `out`; returns sizes and counts."""
    out.mkdir(parents=True, exist_ok=True)
    data = out / "data"
    data.mkdir(exist_ok=True)
    for old in data.iterdir():      # an earlier page's data files, and nothing else that may sit in the folder
        if old.is_file() and re.fullmatch(r"(index|names|logic|areas|cover|[esv]\d+)\.js", old.name):
            old.unlink()
    for f in ("index.html", "view.css", "view.js"):
        shutil.copyfile(ASSETS / f, out / f)

    things = m.things
    repos = [r["repo"] for r in m.product.get("repos") or []] or [m.repo]
    commits = {r["repo"]: r.get("commit") or "" for r in m.product.get("repos") or []} or {m.repo: m.commit}
    ri = {r: i for i, r in enumerate(repos)}

    def rix(tid: str) -> int:
        return ri.get(repo_of(tid), -1)

    # -- numbers for everything a person can open: entry points, stores (one per name), values ---------------------------
    entries = sorted(m.of_type("entry"), key=lambda t: (rix(t["id"]), t.get("kind") or "", t["name"].lower()))
    eid = {t["id"]: i for i, t in enumerate(entries)}
    by_key: dict[str, list[dict]] = defaultdict(list)
    for s in m.of_type("store"):
        if s.get("kind") == "queue":
            by_key["queue:" + s["name"].lower()].append(s)
        elif s.get("kind") == "file":
            by_key[s["id"]].append(s)
        else:
            by_key[s.get("store_group") or s["name"].lower()].append(s)
    gkeys = sorted(by_key, key=lambda k: (by_key[k][0]["name"].lower(), k))
    base_s = len(entries)
    sid: dict[str, int] = {}
    for n, k in enumerate(gkeys):
        for s in by_key[k]:
            sid[s["id"]] = base_s + n
    recs = {r["of"]: r for r in m.records if r.get("of")}
    from . import summarize          # the parsed sentences, worked out again (free); a model's stored ones are kept
    summarize.apply(m)
    defs: dict[str, dict] = {}          # value id -> its state against an accepted definition (define.py)
    if store is not None:
        from . import define
        try:
            for g in define.conform(m, store, write=False):
                d = g["def"]
                base = {"name": d.get("name") or "", "lid": d.get("id") or "", "cl": d.get("clauses") or []}
                defs[d["value"]] = {**base, "st": "definition", "diffs": g["diffs"] if g["state"] != "accepted" else []}
                for pl in g["places"]:
                    defs.setdefault(pl["value"], {**base, "st": pl["verdict"], "diffs": pl["diffs"]})
        except Exception:       # noqa: BLE001 -- an unreadable store: the page without definitions
            defs = {}
    values = sorted((t for t in m.of_type("value") if t["id"] in recs),
                    key=lambda t: (rix(t["id"]), t["id"].lower()))
    base_v = base_s + len(gkeys)
    vid = {t["id"]: base_v + i for i, t in enumerate(values)}

    def hop(uid: str) -> list:
        t = things.get(uid) or {}
        return [t.get("name") or uid.split("#")[-1], t.get("at") or ""]

    def hops(l: dict) -> list:
        """The functions between the entry point and the line, outermost first."""
        th = l.get("through")
        if th:
            return [hop(u) for u in reversed(th)] if isinstance(th, list) else [[str(th), ""]]
        got = [[str(n), ""] for n in l.get("via") or []]
        mm = CLIENT.match(str(l.get("match") or ""))
        if mm:
            got.append([mm.group(1), f"{repo_of(l['from'])}:{mm.group(2)}"])
        return got

    # -- one pass over the links ------------------------------------------------------------------------------------------
    e_out: dict[int, dict] = defaultdict(dict)       # entry -> target key -> call
    e_in: dict[int, dict] = defaultdict(dict)
    e_rd: dict[int, dict] = defaultdict(dict)        # entry -> store -> places
    e_wr: dict[int, dict] = defaultdict(dict)
    s_w: dict[int, dict] = defaultdict(dict)         # store -> place key -> row
    s_r: dict[int, dict] = defaultdict(dict)
    s_vals: dict[int, set] = defaultdict(set)
    v_from: dict[int, set] = defaultdict(set)
    v_same: dict[int, list] = defaultdict(list)
    v_shown: dict[int, set] = defaultdict(set)
    pages_calling: dict[int, set] = defaultdict(set)
    cross: dict[tuple, dict] = {}                    # a call across repositories, by target and kind
    queues: dict[str, int] = {s["name"]: sid[s["id"]] for s in m.of_type("store") if s.get("kind") == "queue"}
    strong: list[tuple[int, int, str]] = []

    for l in m.links:
        ty, frm, to = l["type"], l["from"], l["to"]
        fe = eid.get(frm)
        f_unit = ""
        if fe is None:      # code no entry point is seen running: the function, or the file when it has no name
            f_unit = (things.get(frm) or {}).get("name") or frm.split("#")[-1].strip("?") or frm.split("/")[-1].split("#")[0]
        if ty == "calls":
            te = eid.get(to)
            lo = _loose(l)
            ck = _call_kind(l)
            if fe is not None:
                key = te if te is not None else "x:" + str(l.get("op") or to)
                c = e_out[fe].setdefault(key, {"to": te, "op": l.get("op") or "", "ck": ck, "p": [], "n": 0})
                if te is None:
                    c["x"] = (things.get(to) or {}).get("name") or to.split("/", 1)[-1]
                    if l.get("not_connected"):
                        c["nc"] = 1
                if l.get("across_repos"):
                    c["ac"] = 1
                if lo:
                    c["lo"] = lo
                c["n"] += 1
                if len(c["p"]) < PLACES:
                    c["p"].append({"at": l["at"], "th": hops(l)})
            if te is not None:
                key = fe if fe is not None else "u:" + frm
                c = e_in[te].setdefault(key, {"fr": fe, "p": [], "n": 0})
                if fe is None:
                    c["fn"], c["r"] = f_unit, rix(frm)
                if l.get("across_repos"):
                    c["ac"] = 1
                if lo:
                    c["lo"] = lo
                c["n"] += 1
                if len(c["p"]) < PLACES:
                    c["p"].append(l["at"])
                if fe is not None and entries[fe].get("kind") == "page":
                    pages_calling[te].add(fe)
                if l.get("across_repos"):
                    x = cross.setdefault((te, ck), {"t": "c", "id": te, "k": ck, "fr": set(), "by": set(), "n": 0, "lo": True})
                    x["fr"].add(rix(frm))
                    x["by"].add(frm)
                    x["n"] += 1
                    x["lo"] = x["lo"] and bool(lo)
        elif ty in ("reads", "writes"):
            g = sid.get(to)
            if g is None:
                continue
            how = str(l.get("how") or "")
            place = {"at": l["at"], "th": hops(l)}
            if ty == "writes":
                place["how"] = how
                if l.get("via_queue"):
                    place["q"] = [l["via_queue"], l.get("through_at") or "", l.get("insert_at") or ""]
            if l.get("guessed"):
                place["lo"] = "call path guessed"
            if fe is not None:
                got = (e_wr if ty == "writes" else e_rd)[fe].setdefault(g, {"s": g, "p": [], "n": 0})
                got["n"] += 1
                if len(got["p"]) < PLACES and all(p["at"] != place["at"] for p in got["p"]):
                    got["p"].append(place)
            key = (l["at"], how, l.get("via_queue") or "", l.get("through_at") or "", l.get("insert_at") or "")
            row = (s_w if ty == "writes" else s_r)[g].setdefault(key, {"at": l["at"], "r": rix(frm), "by": set(), "fn": set()})
            if ty == "writes":
                row["how"] = how
                if l.get("via_queue"):
                    row["q"] = [l["via_queue"], l.get("through_at") or "", l.get("insert_at") or ""]
            if fe is not None:
                row["by"].add(fe)
            else:
                row["fn"].add(f_unit)
            if l.get("helper"):
                row["h"] = 1
            if l.get("guessed"):
                row["lo"] = "call path guessed"
        elif ty == "computed_from":
            if frm in vid and to in sid:
                v_from[vid[frm]].add(sid[to])
                s_vals[sid[to]].add(vid[frm])
        elif ty == "same_value":
            if frm in vid and to in vid:
                a, b, by = vid[frm], vid[to], l.get("by") or "formula"
                v_same[a].append([b, by, l.get("differs") or []])
                v_same[b].append([a, by, l.get("differs") or []])
                if by == "name" or not l.get("differs"):
                    strong.append((a, b, by))
        elif ty == "renders":
            if fe is not None and to in vid:
                v_shown[vid[to]].add(fe)
    for e in entries:
        for v in e.get("logic") or []:
            if v in vid:
                v_shown[vid[v]].add(eid[e["id"]])

    # -- stores: who writes and reads, per repository; the facts that stand out --------------------------------------------
    s_meta: dict[int, dict] = {}
    for n, k in enumerate(gkeys):
        g, ss = base_s + n, by_key[k]
        fills = [r for r in s_w[g].values() if r.get("how", "").lower() not in NOT_A_FILL]
        wr = sorted({r["r"] for r in fills if r["by"]})
        wu = sorted({r["r"] for r in fills if not r["by"]} - set(wr))
        real = [r for r in s_r[g].values() if not r.get("h")] or list(s_r[g].values())
        rr = sorted({r["r"] for r in real if r["by"]})
        ru = sorted({r["r"] for r in real if not r["by"]} - set(rr))
        ids = {s["id"] for s in ss}
        flags = ""
        if len(wr) > 1:
            flags += "m"                                # written from more than one repository
        if rr and not wr and not wu:
            flags += "u"                                # read here, never written here
        elif rr and not wr:
            flags += "x"                                # the only writers are code nothing is seen starting
        if wr and not rr and not ru:
            flags += "d"                                # written, never read here
        if len({repo_of(s["id"]) for s in ss}) > 1 and not all(set(s.get("same_as") or []) | {s["id"]} >= ids for s in ss):
            flags += "p"                                # one name in several repositories, not proven one store
        s_meta[g] = {"n": ss[0]["name"], "k": ss[0].get("kind") or "table", "w": wr, "wu": wu, "r": rr, "ru": ru, "f": flags,
                     "nw": len({e for r in fills for e in r["by"]}), "nr": len({e for r in real for e in r["by"]}),
                     "eng": sorted({x for s in ss for x in s.get("engines") or []})}

    # -- detail chunks --------------------------------------------------------------------------------------------------
    ec, sc, vc = _Chunks(data, "e", chunk_bytes), _Chunks(data, "s", chunk_bytes), _Chunks(data, "v", chunk_bytes)
    for i, e in enumerate(entries):
        t = e.get("trigger") or {}
        tr = {k: t[k] for k in ("route", "schedule", "command", "when", "topic") if t.get(k)}
        if t.get("starts"):
            tr["starts"] = [[s.get("at") or "", [f.get("at") or "" for f in s.get("from") or []], s.get("when") or ""]
                            for s in t["starts"]]
        obj = {"at": e.get("at") or "", "tr": tr}
        if e_out.get(i):
            obj["out"] = sorted(e_out[i].values(), key=lambda c: (c["to"] is None, c["ck"], c["op"]))
        if e_in.get(i):
            obj["in"] = sorted(e_in[i].values(), key=lambda c: (c["fr"] is None, c["fr"] or 0))
        if e_rd.get(i):
            obj["rd"] = sorted(e_rd[i].values(), key=lambda x: s_meta[x["s"]]["n"].lower())
        if e_wr.get(i):
            obj["wr"] = sorted(e_wr[i].values(), key=lambda x: s_meta[x["s"]]["n"].lower())
        vals = sorted({vid[v] for v in e.get("logic") or [] if v in vid})
        if vals:
            obj["vals"] = vals
        ec.add(i, obj)
    ec.flush()

    def rows(d: dict) -> list[dict]:
        out_rows = []
        for r in sorted(d.values(), key=lambda r: (r["r"], not r["by"], bool(r.get("h")), r["at"])):
            row = {k: v for k, v in r.items() if k not in ("by", "fn")}
            if r["by"]:
                row["by"] = sorted(r["by"])
            if r["fn"]:
                row["fn"] = sorted(r["fn"])[:4]
            out_rows.append(row)
        return out_rows

    for n, k in enumerate(gkeys):
        g, ss = base_s + n, by_key[k]
        obj = {"parts": [{"r": rix(s["id"]), "at": _defined(s), "cols": s.get("columns") or []} for s in ss],
               "w": rows(s_w[g]), "rd": rows(s_r[g]), "eng": s_meta[g]["eng"]}
        qs = {}         # a write through a queue: the queue and the consumer that does the insert
        for r in s_w[g].values():
            if r.get("q") and r["q"][0] not in qs:
                qg = queues.get(r["q"][0])
                qs[r["q"][0]] = {"id": qg, "w": sorted({e for x in s_r.get(qg, {}).values() if not x.get("h") for e in x["by"]})}
        if qs:
            obj["qs"] = qs
        apart = sorted({s["apart_because"] for s in ss if s.get("apart_because")})
        if apart:
            obj["apart"] = apart
        src = sorted({sid[x] for s in ss for x in s.get("from") or [] if x in sid})
        if src:
            obj["src"] = src
        if s_vals.get(g):
            obj["vals"] = sorted(s_vals[g])
        sc.add(g, obj)
    sc.flush()

    def pages_of(v: int) -> set[int]:
        """The pages a value reaches: a page that shows it, or a page calling an entry point that works it out."""
        got: set[int] = set()
        for e in v_shown.get(v, ()):
            if entries[e].get("kind") == "page":
                got.add(e)
            else:
                got |= pages_calling.get(e, set())
        return got

    for t in values:
        v, r = vid[t["id"]], recs[t["id"]]
        obj = {"at": t.get("at") or "", "form": r.get("form") or t.get("kind") or "", "line": record_text(m, r, 60)[:240],
               "cl": _clauses(m, r.get("clauses"))}
        if t.get("found") == "read":
            obj["read"] = 1
        if r.get("rung", 1) and r.get("rung", 1) > 1:
            obj["rung"] = r["rung"]
        if r.get("formula"):
            obj["fo"] = [r["formula"], r.get("at") or ""]
        inputs = [[str(x.get("name") or ""), str(x.get("from") or ""), x.get("at") or ""] if isinstance(x, dict) else [str(x), "", ""]
                  for x in r.get("inputs") or []]
        if inputs:
            obj["inp"] = inputs
        if r.get("rows"):
            obj["rows"] = [[x.get("when") or [], str(x.get("then") or ""), x.get("at") or ""] for x in r["rows"]]
        if r.get("default"):
            obj["dflt"] = [str(r["default"].get("then") or ""), r["default"].get("at") or ""]
        if r.get("via"):
            obj["via"] = [{"by": (things.get(x.get("by")) or {}).get("name") or str(x.get("by") or "").split("#")[-1],
                           "at": x.get("at") or "", "cl": _clauses(m, x.get("clauses"))} for x in r["via"]]
        if v_from.get(v):
            obj["from"] = sorted(v_from[v])
        if v_shown.get(v):
            obj["shown"] = sorted(v_shown[v])
        obj["id"] = t["id"]
        sm = r.get("summary") or {}
        if sm:
            obj["sum"] = {k: sm[k] for k in ("says", "cites", "plain", "aspects", "differs", "found") if sm.get(k)}
        if t["id"] in defs:
            obj["def"] = defs[t["id"]]
        pg = pages_of(v)
        if pg:
            obj["pg"], obj["npg"] = sorted(pg)[:30], len(pg)
        if v_same.get(v):
            same = sorted(v_same[v], key=lambda x: (x[1] != "name", bool(x[2]), x[0]))
            obj["same"], obj["nsame"] = same[:40], len(same)
        vc.add(v, obj)
    vc.flush()

    # -- names: one row per thing --------------------------------------------------------------------------------------
    names: list[list] = []
    for i, e in enumerate(entries):
        names.append(["e", e.get("kind") or "", e["name"], rix(e["id"]), ec.where[i], len(pages_calling.get(i, ()))])
    for n, k in enumerate(gkeys):
        sm = s_meta[base_s + n]
        names.append(["s", sm["k"], sm["n"], sorted(set(sm["w"] + sm["wu"] + sm["r"] + sm["ru"])) or
                      sorted({rix(s["id"]) for s in by_key[k]} - {-1}), sc.where[base_s + n], sm["f"], sm["nw"], sm["nr"]])
    for t in values:
        tail = t["id"].split("#", 1)[-1] if "#" in t["id"] else ""
        names.append(["v", t.get("kind") or "", t["name"], rix(t["id"]), vc.where[vid[t["id"]]],
                      tail[:70] if tail and tail != t["name"] else "", t["id"].split("#", 1)[0].rsplit("/", 1)[-1][:40]])

    # -- the first screen: repositories, what is between them, what lies outside --------------------------------------------
    between: list[dict] = []
    for g, sm in s_meta.items():
        touched = set(sm["w"] + sm["wu"] + sm["r"] + sm["ru"]) - {-1}
        if len(touched) > 1:
            between.append({"t": "s", "id": g, **sm})
    for x in cross.values():
        t = entries[x["id"]]
        between.append({"t": "c", "id": x["id"], "n": t["name"], "k": x["k"], "fr": sorted(x["fr"]), "to": rix(t["id"]),
                        "by": len(x["by"]), "calls": x["n"], **({"lo": 1} if x["lo"] else {})})
    pairs: dict[tuple, dict] = {}
    for b in between:
        if b["t"] == "s":
            rs = sorted(set(b["w"] + b["wu"] + b["r"] + b["ru"]) - {-1})
            for i, a in enumerate(rs):
                for c in rs[i + 1:]:
                    p = pairs.setdefault((a, c), {})
                    kind = "queue" if b["k"] == "queue" else "store"
                    p[kind] = p.get(kind, 0) + 1
        else:
            for a in b["fr"]:
                p = pairs.setdefault((min(a, b["to"]), max(a, b["to"])), {})
                p[b["k"]] = p.get(b["k"], 0) + 1
    outside: dict[str, list] = defaultdict(list)
    key_gid = {("store:" + k): base_s + n for n, k in enumerate(gkeys)}
    for key, e in loose_ends(m).items():
        item = {"n": e["name"], "by": len(e.get("depends") or []), "at": e.get("at") or ""}
        g = key_gid.get(key.rsplit(":", 1)[0])
        if g is not None:
            item["id"] = g
        if e.get("calls"):
            item["calls"] = e["calls"]
        if e.get("depends"):
            item["r"] = sorted({rix(d) for d in e["depends"]} - {-1})
        outside[e["kind"]].append(item)
    for items in outside.values():
        items.sort(key=lambda x: (-x["by"], -x.get("calls", 0), x["n"]))
    rep = []
    for i, r in enumerate(repos):
        kinds: dict[str, int] = defaultdict(int)
        for e in entries:
            if rix(e["id"]) == i:
                kinds[e.get("kind") or ""] += 1
        rep.append({"n": r, "c": (commits.get(r) or "")[:7], "e": dict(kinds),
                    "s": sum(1 for sm in s_meta.values() if i in sm["w"] + sm["wu"] + sm["r"] + sm["ru"]),
                    "v": sum(1 for t in values if rix(t["id"]) == i)})
    index = {"title": " + ".join(repos), "built": built_at, "repos": rep, "pairs": [{"a": a, "b": b, "k": k} for (a, b), k in sorted(pairs.items())],
             "between": sorted(between, key=lambda b: (b["t"], b["n"].lower())), "outside": outside,
             "counts": {"e": len(entries), "s": len(gkeys), "v": len(values)},
             "chunks": {"e": ec.n, "s": sc.n, "v": vc.n}}

    # -- coverage: the build's own account (coverage.py: counted apart from the readers where it can); a map built before
    #    it gets its map-only lines. One short row per repository; the first unread items of each figure behind it.
    from . import coverage as covmod
    covp = m.product.get("coverage") if (m.product.get("coverage") or {}).get("version") else covmod.finish(m)
    cblocks = {x.get("repo"): x for x in covp.get("repos") or []}
    cover: dict[int, dict] = {}
    cov = []
    for i, r in enumerate(repos):
        blk = cblocks.get(r) or (covp.get("whole") if len(repos) == 1 else None) or {}
        lines_ = {ln["key"]: ln for ln in blk.get("lines") or []}
        figs = [x for x in (blk.get("summary") or covmod.summary(blk.get("lines") or [])) if x["key"] != "files"]
        if not figs:        # nothing counted apart from the readers in this map: the map's own lines
            figs = [{"key": k, "read": lines_[k]["read"], "of": lines_[k]["of"], "lines": [k]} for k in ("statements", "calls", "reach") if k in lines_]
        cov.append([[x["key"], x["read"], x["of"]] for x in figs[:3]])
        cover[i] = {}
        for x in figs[:3]:
            parts = [lines_[k] for k in x.get("lines") or [] if k in lines_]
            why: dict[str, int] = defaultdict(int)
            for ln in parts:
                for reason, n in (ln.get("why") or {}).items():
                    why[reason] += n
            cover[i][x["key"]] = {"why": dict(why), "total": sum(ln.get("items_total") or 0 for ln in parts),
                                  "items": [[it.get("at") or "", str(it.get("what") or "")[:140], it.get("why") or ""] for ln in parts for it in ln.get("items") or []][:60]}
    index["cov"] = cov

    # -- values worked out in more than one place: groups over the certain pairs ---------------------------------------------
    adj: dict[int, set] = defaultdict(set)
    named: set[int] = set()
    for a, b, by in strong:
        adj[a].add(b)
        adj[b].add(a)
        if by == "name":
            named |= {a, b}
    seen: set[int] = set()
    groups = []
    for v in sorted(adj):
        if v in seen:
            continue
        comp, todo = [], [v]
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                comp.append(x)
                todo += sorted(adj[x])
        comp.sort()
        count: dict[str, int] = defaultdict(int)
        for x in comp:
            count[names[x][2]] += 1
        groups.append({"n": max(sorted(count), key=lambda k: count[k]), "ids": comp, "r": sorted({names[x][3] for x in comp}),
                       "by": "name" if named & set(comp) else "formula", "k": names[comp[0]][1]})
    groups.sort(key=lambda g: (-len(g["r"]), g["by"] != "name", -len(g["ids"]), g["n"].lower()))
    read = sum(1 for t in values if t.get("found") == "read")
    # -- the overview: every number once, in plain words; what people see and what differs between places first -----------------
    from .summarize import words
    vthing = {vid[t["id"]]: t for t in values}
    grouped = {x for g in groups for x in g["ids"]}
    aprod = (m.product.get("areas") or {}).get("areas") or []
    area_of = {eid[e]: i for i, a in enumerate(aprod) for e in a.get("entries") or [] if e in eid}
    tooling = {i for i, a in enumerate(aprod) if a.get("tooling")}
    system = {base_s + n for n, k in enumerate(gkeys)
              if all(s["name"].lower() in SYSTEM_TABLES or (s.get("schemas") and set(s["schemas"]) <= SYSTEM_SCHEMAS) for s in by_key[k])}

    def aside(x: int) -> bool:      # a test, a script, or run only by build and test tooling: not the product
        t, es = vthing[x], v_shown.get(x, ())
        return bool(TEST_PATH.search(t["id"]) or TOOL_PATH.search(t["id"]) or (es and all(area_of.get(e) in tooling for e in es)))

    over, spots = [], 0
    for gi, ids in [(i, g["ids"]) for i, g in enumerate(groups)] + [(None, [v]) for v in sorted(vthing) if v not in grouped]:
        if all("@" in vthing[x]["name"] or re.search(r"\.\d+$", vthing[x]["id"]) for x in ids):
            spots += len(ids)
            continue        # a spot in a page's markup named by its position: not a value a person would name
        prod = [x for x in ids if not aside(x)]
        own = prod or ids
        ts = [vthing[x] for x in own]
        sums = [recs[t["id"]].get("summary") or {} for t in ts]
        read_ = [x for x, sm in zip(own, sums) if sm.get("found") == "read" and sm.get("says")]
        lead = max(read_, key=lambda x: (len(recs[vthing[x]["id"]].get("clauses") or []), -x)) if read_ else None     # the fullest record speaks
        if lead is None:
            lead = next((x for x, sm in zip(own, sums) if sm.get("says")), own[0])
        lr = recs[vthing[lead]["id"]]
        ls = lr.get("summary") or {}
        count: dict[str, int] = defaultdict(int)
        for t in ts:
            count[t["name"]] += 1
        name = max(sorted(count), key=lambda k: count[k])
        pg = set().union(*[pages_of(x) for x in own])
        segs: dict[str, int] = defaultdict(int)
        for e in pg:
            seg = [x for x in str((entries[e].get("trigger") or {}).get("route") or "").split("/") if x and not x.startswith(("{", ":", "["))]
            segs[re.sub(r"\.\w+$", "", seg[0]) if seg else ""] += 1
        differs = next((sm["differs"] for sm in sums if sm.get("differs")), "") if len(prod) > 1 else ""
        dst = "departs" if any(str((defs.get(t["id"]) or {}).get("st") or "").startswith("depart") for t in ts) else \
            "defined" if any(t["id"] in defs for t in ts) else ""
        kind = "money" if any(t.get("kind") == "money" for t in ts) else ts[0].get("kind") or ""
        repos_ = sorted({names[x][3] for x in own})
        top = max(sorted(segs), key=lambda k: segs[k]) if segs else ""
        sec = "" if not segs else words(top) if segs[top] * 10 >= 6 * sum(segs.values()) else "several parts of the product"
        # its name: what the code calls the number (a column alias); a bare word or an expression gets what works it out in front
        tail = [x for x in re.split(r"[.:#]+", vthing[lead]["id"].split("#", 1)[-1]) if x]
        fns = {re.split(r"[.:#]+", t["id"].split("#", 1)[-1])[0] for t in ts}       # a place can carry its function's name
        alias = name if re.fullmatch(r"[A-Za-z_]\w*", name) and (len(tail) < 2 or name not in fns) else \
            tail[-1] if len(tail) > 1 and re.fullmatch(r"[A-Za-z_]\w*", tail[-1]) else ""
        label = words(re.sub(r"__\w+?__", "", alias))        # without a mark the statement fills in when it runs
        parts = list(dict.fromkeys(x for x in (words(x) for x in tail if not re.search(r"[()*@,' ]", x)) if x))
        named = bool(label) and alias.lower() not in GENERIC and len(alias) > 2
        if not named:           # no name, or one that says nothing (n, total): named by what works it out
            label = ": ".join((parts[:-1] if alias else parts)[-2:]) or label or ("" if re.search(r"[()*@,]", name) else words(name))
        # who sees it: the entry points that work it out (the product's own before tooling's), the area most of them are in
        es = set().union(*[v_shown.get(x, set()) for x in own])
        es = {e for e in es if area_of.get(e) not in tooling} or es
        seen = sorted(es, key=lambda e: (AUDIENCE.get(entries[e].get("kind") or "", 3), entries[e]["name"].lower()))
        in_area: dict[int, int] = defaultdict(int)
        for e in seen:          # the area of the entry points people meet first (a route before a start-up hook)
            if e in area_of and AUDIENCE.get(entries[e].get("kind") or "", 3) == AUDIENCE.get(entries[seen[0]].get("kind") or "", 3):
                in_area[area_of[e]] += 1
        measures = [c for c in lr.get("clauses") or [] if c.get("c") == "measure"]
        expr = re.sub(r":?\b[A-Za-z_]\w*\.(?=[A-Za-z_])", "", str(lr.get("formula") or (measures[-1].get("expr") if measures else "") or ""))
        tech = _technical(alias, expr, any(s in system for x in own for s in v_from.get(x, ())))
        st = ("d" if _differ(sums) else "g") if differs else "s" if len(prod) > 1 else "1"       # g: several places, nothing checkable differs
        said = str(ls.get("says") or "")
        thin = not said or said.startswith("Worked out") or " from " not in said        # no sentence, or one that names no table
        score = (100 if st == "d" else 0) + (60 if dst == "departs" else 0) + (30 if len(repos_) > 1 else 0) \
            + (0 if not seen else (50, 40, 25, 10)[AUDIENCE.get(entries[seen[0]].get("kind") or "", 3)]) + (10 if pg else 0) \
            + (30 if MONEY.search(alias) or (not alias and any(MONEY.search(n) for n in re.findall(r"[A-Za-z_]\w*", expr))) else 0) \
            + (15 if named else 0) + (0 if thin else 10) + (5 if len(prod) > 1 else 0) + min(len(seen), 5) \
            - (60 if tech else 0) - (100 if not prod else 0)
        row = {"n": (label[:1].upper() + label[1:]) or name, "ids": own, "lead": lead, "k": kind, "r": repos_, "sec": sec, "says": said,
               "pg": len(pg), "st": st, "dif": differs, "def": dst, "e": seen[:3], "ne": len(seen),
               "a": max(sorted(in_area), key=lambda a: in_area[a]) if in_area else -1, "sc": score}
        row["_x"] = expr
        row["_c"] = repr([(c.get("c"), c.get("expr") or c.get("store") or "") for c in lr.get("clauses") or []])
        if not named:
            row["un"] = 1                   # the code gives it no name: the row is named by what works it out
        elif parts and parts[0] != label:
            row["fn"] = parts[0]            # what works it out: shown when two rows of an area share a name
        if tech:
            row["t"] = tech
        if not prod:
            row["tl"] = 1
        if gi is not None:
            groups[gi]["sc"] = score
        over.append((score, row))
    over.sort(key=lambda x: (-x[0], x[1]["n"].lower()))
    # a number written out in one function and run by another of the same file is one row: the same name, the same calculation
    once: dict[tuple, dict] = {}
    alike: dict[tuple, set] = defaultdict(set)
    kept = []
    for score, o in over:
        key = (vthing[o["lead"]]["id"].split("#", 1)[0], o["n"], o["a"], o.get("tl"), o.pop("_c"))
        first = once.get(key) if o["st"] == "1" else None
        if first is not None:
            first.setdefault("also", []).append(o["lead"])
            continue
        if o["st"] == "1":
            once[key] = o
        alike[(o["n"], o["says"], o["a"], o.get("tl"))].add(o["_x"])
        kept.append((score, o))
    over = kept
    for _, o in over:           # no plain sentence, or one that rows of the same name share: the calculation as the code writes it
        expr = o.pop("_x")
        if expr and (not o["says"] or len(alike[(o["n"], o["says"], o["a"], o.get("tl"))]) > 1):
            o["fx"] = expr if len(expr) <= 160 else expr[:159] + "…"
    groups.sort(key=lambda g: (-g.get("sc", -999), -len(g["ids"]), g["n"].lower()))
    logic = {"groups": groups, "read": read, "parsed": len(values) - read,
             "in_code": sum(1 for t in values if (recs[t["id"]].get("rung") or 1) >= 3),
             "rows": [o for sc, o in over], "open": overview_rows, "spots": spots, "nmulti": sum(1 for _, o in over if len(o["ids"]) > 1),
             "ndiff": sum(1 for _, o in over if o["st"] == "d"), "ndef": sum(1 for _, o in over if o["def"])}

    # -- what is on each page (components.py), one line per block (summarize.py), and how much of it was traced ---------------
    from .summarize import NOT_TRACED, blocks_apply
    blocks_apply(m)
    comp = m.product.get("components") or {}
    differs_at = {t.get("at") for t in values if (recs[t["id"]].get("summary") or {}).get("differs")}
    said_at = {t.get("at"): vid[t["id"]] for t in values if (recs[t["id"]].get("summary") or {}).get("says")}
    reasons: dict[str, int] = defaultdict(int)
    pages_out, nblocks, ncalc, lined, drafts = [], 0, 0, 0, 0
    for pg in comp.get("pages") or []:
        rows_ = []
        for bl in pg["blocks"]:
            sm = bl.get("summary") or {}
            calc = bool(bl.get("calc"))         # calculated: shown with its line; plain (rows as stored): counted and folded
            draft = bool(sm.get("says") and (sm.get("unchecked") or "own code" not in (sm.get("check") or [])))
            code = "" if sm.get("says") else str(bl.get("why") or "")
            said = code[6:] if code.startswith("says: ") else str(bl.get("refuted") or "") if code == "refuted" else ""
            why = NOT_TRACED.get(code, code) if code in NOT_TRACED else "records do not say how it is calculated" if said else code
            if calc and not sm.get("says"):
                reasons[why or "no reason recorded"] += 1
            if code == "which" and bl.get("which"):
                why = f"which of this page's {bl['which']} data calls feeds it is not known"
            cites = sm.get("cites") or []
            lead = next((said_at[c] for c in cites if c in said_at), None)
            hops, fields = (bl.get("traced") or {}).get("hops") or [], [str(x) for x in (bl.get("fields") or [])[:8]]
            rows_.append({"n": bl["name"], "k": bl["kind"], "at": bl.get("at") or "", "says": sm.get("says") or "", "cites": cites, "why": why,
                          "r": [eid[x] for x in (bl.get("routes") or [])[:6] if x in eid], **({"v": lead} if lead is not None else {}),
                          **({"dif": 1} if any(c in differs_at for c in cites) else {}), **({"h": 1} if bl.get("handed") else {}),
                          **({"u": str(sm.get("unchecked") or "No source check recorded")} if draft else {}),
                          **({"ca": [[str(x.get("expr") or "")[:160], str(x.get("at") or "")] for x in bl["client"][:4]]} if calc and bl.get("client") else {}),
                          **({"fa": [f"{k} {v}" for k, v in list((bl.get("field_at") or {}).items())[:6]]} if calc and bl.get("field_at") else {}), **({"ra": str(bl["refuted_at"])} if bl.get("refuted_at") and not sm.get("says") else {}),
                          **({"said": said} if said else {}), **({"c": 1} if calc else {}), **({"sh": sm["short"]} if sm.get("short") else {}),
                          **({"pl": str(bl["plain"])} if not calc and bl.get("plain") else {}), **({"tr": hops} if hops else {}),
                          **({"f": fields} if fields else {})})
            nblocks += 1
            ncalc += calc
            lined += calc and bool(sm.get("says")) and not draft
            drafts += calc and draft
        pe = things.get(pg["page"]) or {}
        nc = sum(1 for r in rows_ if r.get("c"))
        pages_out.append({"id": eid.get(pg["page"]), "n": pg["name"], "from": pg["name_from"],
                          "route": str((pe.get("trigger") or {}).get("route") or ""), "blocks": rows_, "nc": nc, "np": len(rows_) - nc,
                          "drafts": sum(1 for r in rows_ if r.get("c") and r.get("u")),
                          "nt": sum(1 for r in rows_ if r.get("c") and not r["says"]), **({"dif": 1} if any(r.get("dif") for r in rows_) else {})})
    logic["pages"] = pages_out
    logic["pcov"] = {"pages": (comp.get("stats") or {}).get("pages", 0), "read": (comp.get("stats") or {}).get("pages_read", 0),
                     "blocks": nblocks, "calc": ncalc, "lined": lined, "drafts": drafts, "plain": nblocks - ncalc,
                     "not": dict(sorted(reasons.items(), key=lambda kv: -kv[1]))}

    areas_out = _areas(m, eid, rix)
    logic["areas"] = [{k: a[k] for k in ("n", "says", "r", "tool")} for a in areas_out["areas"]]      # a row's "a" is a number in this list
    sizes = {}
    for name, body in (("index", index), ("names", {"t": names}), ("logic", logic), ("areas", areas_out), ("cover", cover)):
        text = f'AM.put("{name}",{_dump(body)});\n'
        (data / f"{name}.js").write_text(text, encoding="utf-8")
        sizes[name] = len(text.encode("utf-8"))
    return {"out": str(out), "entries": len(entries), "stores": len(gkeys), "values": len(values), "sizes": sizes,
            "chunks": {"e": [ec.n, ec.total], "s": [sc.n, sc.total], "v": [vc.n, vc.total]},
            "total": sum(sizes.values()) + ec.total + sc.total + vc.total}


def _areas(m: Map, eid: dict[str, int], rix) -> dict:
    """The areas for the page: per area its name, sentence, counts, what it writes, its parts as entry point numbers,
    and per entry point with a line [takes, works out, goes, places]; entry points seen doing no work are marked."""
    from .entrylines import works
    A = (m.product.get("areas") or {})
    out, lines, idle = [], {}, []
    num = {}
    for a in A.get("areas") or []:
        num[a["id"]] = len(out)
        es = [e for e in a["entries"] if e in eid]
        for e in es:
            t = m.things.get(e) or {}
            ln = t.get("line") or {}
            if ln.get("works_out"):
                lines[eid[e]] = [ln.get("takes") or "", ln["works_out"], ln.get("goes") or "", ln.get("cites") or []]
            elif ln.get("why"):
                lines[eid[e]] = ["", "", "", [], ln["why"]]
            if not works(t):
                idle.append(eid[e])
        parts = [{"n": p["name"], "e": [eid[e] for e in p["entries"] if e in eid]} for p in a.get("parts") or []]
        out.append({"n": a["name"], "says": a.get("says") or "", "r": rix(es[0]) if es else -1, "tool": 1 if a.get("tooling") else 0,
                    "by": a.get("found") or "folders", "k": a.get("kinds") or {}, "w": a.get("working", 0),
                    "wr": [(m.things.get(x) or {}).get("name") or x.split("/")[-1] for x in (a.get("writes") or [])[:6]],
                    "rd": [(m.things.get(x) or {}).get("name") or x.split("/")[-1] for x in (a.get("reads") or [])[:6]],
                    "parts": parts or [{"n": "", "e": [eid[e] for e in es]}]})
    hands = [[num[w], num[r], n, [(m.things.get(x) or {}).get("name") or x.split("/")[-1] for x in via]]
             for w, r, n, *rest in A.get("hands") or [] if w in num and r in num for via in [rest[0] if rest else []]]
    return {"areas": out, "lines": lines, "idle": idle, "hands": hands, "by": A.get("by") or "", "entries": A.get("entries", 0)}


def map_file(path: Path) -> Path | None:
    """The map a path names: the file itself, a built map folder, or a repository with its `.codecop` output."""
    for f in (path, path / "archmap.json", path / ".codecop" / "archmap.json"):
        if f.is_file():
            return f
    return None
