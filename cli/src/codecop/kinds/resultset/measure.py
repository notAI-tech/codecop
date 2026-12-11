"""Sizes, the sandbox and the measurements of the resultset kind.

Sizes, strongest first: the table's rows from a person's `expect` note (`rows` about `table:<name>`), the pulled catalog
(rank.json `table_definitions` of source "real catalog"), the profile's estimate (profile.json), else the default (sized by
assumption, an open question). The rows the read returns are the table's rows times the share the bench measured for the
same statement (result rows over table rows at its largest scale) when the bench ran it; a whole-table read with no WHERE is
the whole table; otherwise the read's own rows are asked (`rows` about the function) with the default.

The child (run_resultset.py) runs against the PostgreSQL sandbox (the transaction kind's) when the read's engine is
PostgreSQL, else SQLite in a temporary file; the engine is printed with the numbers.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from ... import expected
from ..calls.harness import child_env
from ..calls.measure import Cache, med, spread

HERE = Path(__file__).parent
MEASURE_VERSION = "1"
SETTINGS = {
    "min_saved_bytes": 8_000_000,   # peak client memory saved at the plausible size below this: a low value fix
    "min_saved_ms": 10.0,           # client time saved below this (and memory under the line above): a low value fix
    "max_rows": 1_000_000,          # the most rows generated; a larger plausible size is measured here and scaled, said so
    "sizes": 3,                     # sizes on the curve (the plausible size and smaller ones)
    "runs": 3,
    "batch": 2000,                  # rows per FETCH of the streaming fix
    "child_timeout_s": 900,
    "max_sites": 50000,
    "pg_version": "17",
    "body_max_bytes": 268_435_456,  # bodies held in memory (bodies.py): the largest body generated; a larger cap is scaled, said so
    "body_chunk_bytes": 1_048_576,  # the chunk of the streamed copy
    "node": "",                     # the Node the bodies child runs on; "" is `node` on PATH
}


def settings_of(cfg: dict | None) -> dict:
    return {**SETTINGS, **{k: v for k, v in (cfg or {}).items() if k in SETTINGS}}


def short(name: str) -> str:
    return str(name or "").split(".")[-1].strip('"`[]').lower()


def _load(out_dir: Path, name: str):
    try:
        return json.loads((Path(out_dir) / name).read_text())
    except (OSError, ValueError):
        return None


class Facts:
    """What the scan already knows about the reads: the query inventory's call sites, the bench's result rows, the catalog
    and the profile's table sizes."""

    def __init__(self, out_dir: Path, inventory: dict | None):
        self.inv = inventory or {}
        out_dir = Path(out_dir)
        self.tables = {short(t.get("name")): t for t in self.inv.get("tables") or [] if isinstance(t, dict)}
        self.sites_by_file: dict[str, list[dict]] = {}
        for s in self.inv.get("call_sites") or []:
            self.sites_by_file.setdefault(s.get("file"), []).append(s)
        self.catalog, self.profile = {}, {}
        for p in [out_dir, out_dir.parent]:
            rank = _load(p, "rank.json") or {}
            for d in rank.get("table_definitions") or []:
                if d.get("source") == "real catalog" and d.get("rows"):
                    self.catalog.setdefault(short(d.get("name")), int(d["rows"]))
            prof = _load(p, "profile.json") or {}
            for t in prof.get("tables") or []:
                if t.get("rows"):
                    self.profile.setdefault(short(t.get("name")), (int(t["rows"]), t.get("rows_evidence") or "estimate"))
        self.share = self._bench_shares(out_dir)

    def _bench_shares(self, out_dir: Path) -> dict[str, tuple[float, int, int]]:
        """call site id -> (result rows / table rows, result rows, table rows) at the largest scale the bench ran it."""
        base, bench = _load(out_dir, "baseline.json") or {}, _load(out_dir, "bench.json") or {}
        by_finding: dict[str, list[str]] = {}
        tables_of: dict[str, list[str]] = {}
        for st in base.get("statements") or []:
            by_finding[st.get("finding")] = list(st.get("site_ids") or [])
            tables_of[st.get("finding")] = list(st.get("tables") or [])
        out = {}
        for sc in sorted(bench.get("scales") or [], key=lambda s: float(s.get("fraction") or 0)):
            rows_of = {short(t.get("name")): int(t.get("rows") or 0) for t in sc.get("tables") or []}
            for f in sc.get("findings") or []:
                b = f.get("baseline") or {}
                if not b.get("ok") or b.get("result_rows") is None:
                    continue
                ts = [rows_of.get(short(t)) or 0 for t in tables_of.get(f.get("finding")) or []]
                big = max(ts) if ts else 0
                if big <= 0:
                    continue
                for sid in by_finding.get(f.get("finding")) or []:
                    out[sid] = (min(1.0, int(b["result_rows"]) / big), int(b["result_rows"]), big)
        return out

    def statement_for(self, s: dict) -> dict | None:
        """The query inventory's read site this fetch belongs to: same file, a select between the function's start and the
        fetch line, the nearest."""
        best = None
        if s.get("stmt_file"):      # the statement is in another function than the use (a Go store method's caller)
            s = {"file": s["stmt_file"], "line": s["stmt_line"], "fn_line": s.get("stmt_fn_line")}
        lo = int(s.get("fn_line") or max(1, int(s["line"]) - 30))
        for q in self.sites_by_file.get(s.get("file")) or []:
            if str(q.get("statement") or "").lower() not in ("select", "") or not q.get("tables"):
                continue
            ql = int(q.get("line") or 0)
            if lo <= ql <= int(s.get("end_line") or s["line"]) and (best is None or ql > int(best.get("line") or 0)):
                best = q
        return best


KNOWN_ROWS = ("real catalog", "user")      # the data profile's row counts that are known, not inferred (profile.py)


def table_rows(resolver: expected.Resolver, facts: Facts, table: str) -> dict:
    """{key: rows, typical, max, source: note|catalog|profile|default, ref, question, about}."""
    about = f"table:{table}"
    got = resolver.resolve("rows", [about], ask=False)
    if got["source"] == "note":
        return got
    if table in facts.catalog:
        n = facts.catalog[table]
        return {"key": "rows", "typical": n, "max": n, "source": "catalog", "ref": "real catalog", "about": about}
    if table in facts.profile and facts.profile[table][1] in KNOWN_ROWS:      # an inferred count is an assumption: asked below
        n, ev = facts.profile[table]
        return {"key": "rows", "typical": n, "max": n, "source": "profile", "ref": f"profile ({ev})", "about": about}
    return resolver.resolve("rows", [about])


TYPE_KIND = [(re.compile(r"bool", re.I), "bool", 1), (re.compile(r"int|serial|bigint|smallint", re.I), "int", 8),
             (re.compile(r"float|double|real|numeric|decimal|money", re.I), "float", 8),
             (re.compile(r"date|time", re.I), "time", 19), (re.compile(r"uuid", re.I), "text", 36),
             (re.compile(r"json|text|blob|bytea", re.I), "text", 120)]


def columns_of(table: dict | None, sql: str) -> list[dict]:
    """The generated row's columns: the statement's own column list when it names the table's columns, else the table's
    (a stand-in of the same count and widths when the table is unknown)."""
    cols = [c for c in (table or {}).get("columns") or [] if isinstance(c, dict) and c.get("name")]
    if not cols:
        return [{"kind": "text", "width": 32}] * 6
    m = re.match(r"\s*SELECT\s+(.*?)\s+FROM\s", sql or "", re.I | re.S)
    if m and m.group(1).strip() != "*" and "*" not in m.group(1):
        wanted = {short(x.strip().split()[-1]) for x in m.group(1).split(",")}
        picked = [c for c in cols if short(c["name"]) in wanted]
        if picked:
            cols = picked
    out = []
    for c in cols[:60]:
        t = str(c.get("type") or "")
        kind, width = "text", 32
        for rx, k, w in TYPE_KIND:
            if rx.search(t):
                kind, width = k, w
                break
        vm = re.search(r"\((\d+)\)", t)
        if kind == "text" and vm:
            width = min(int(vm.group(1)), 64)
        if short(c["name"]) == "id":
            continue        # the generated table's key
        out.append({"kind": kind, "width": width})
    return out


class Sandbox:
    """The PostgreSQL sandbox, started once for the scan when a read needs it (kinds/transaction/sandbox.py)."""

    def __init__(self, settings: dict, log=None):
        self.st, self.log = settings, log
        self.pg = None
        self.err = ""
        self.dsn = None

    def postgres(self) -> dict | None:
        if self.dsn or self.err:
            return self.dsn
        try:
            from ..transaction.sandbox import PgSandbox
            self.pg = PgSandbox({"pg_version": str(self.st["pg_version"]), "memory": "1g", "shared_buffers": "128MB"}, log=self.log)
            self.pg.start()
            db = self.pg.database()
            self.dsn = {"host": db.host, "port": db.port, "database": db.database, "user": "postgres"}
        except Exception as e:      # noqa: BLE001 -- no sandbox: SQLite, said so
            self.err = f"{type(e).__name__}: {e}"[:200]
            self.stop()
        return self.dsn

    def stop(self):
        if self.pg is not None:
            try:
                self.pg.stop()
            except Exception:       # noqa: BLE001
                pass
            self.pg = None


class Measurer:
    def __init__(self, settings: dict, out_dir: Path | None, sandbox: Sandbox):
        self.st = settings
        self.sb = sandbox
        self.cache = Cache(Path(out_dir) / "kinds" / "resultset-measure.json" if out_dir else None)

    def run(self, engine: str, columns: list[dict], sizes: list[int], use: str, n: int = 1) -> dict:
        dsn = self.sb.postgres() if engine == "postgres" else None
        eng = "postgres" if dsn else "sqlite"
        key = Cache.key(MEASURE_VERSION, eng, columns, sizes, use, n, self.st["runs"], self.st["batch"])
        got = self.cache.get(key)
        if got:
            return got
        req = {"engine": eng, "dsn": dsn, "columns": columns, "sizes": sizes, "use": use, "n": n, "runs": int(self.st["runs"]),
               "batch": int(self.st["batch"]), "seed": 1}
        t = time.monotonic()
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "run_resultset.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, env=child_env(), start_new_session=True)
        try:
            so, _ = p.communicate(json.dumps(req), timeout=float(self.st["child_timeout_s"]))
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise RuntimeError("the harness child was stopped at its timeout") from None
        lines = [x for x in (so or "").splitlines() if x.startswith("{")]
        raw = json.loads(lines[-1]) if lines else {"error": "no answer"}
        if raw.get("error"):
            raise RuntimeError(str(raw["error"])[:200])
        res = {"engine": raw.get("engine"), "requested": engine, "fallback": "" if eng == engine or engine != "postgres" else self.sb.err,
               "seconds": round(time.monotonic() - t, 1), "sizes": []}
        for row in raw.get("sizes") or []:
            r = {"rows": row["rows"], "modes": {}}
            for m, v in row["modes"].items():
                r["modes"][m] = {"ms": med(v["ms"]), "spread": spread(v["ms"]), "peak_bytes": v["peak_bytes"], "rows": v["rows"],
                                 "bytes": v["bytes"], "hash": v["hash"]}
            res["sizes"].append(r)
        self.cache.put(key, res)
        return res


def curve_sizes(result_rows: int, st: dict) -> tuple[list[int], int]:
    """(rows to generate, the largest generated) for a plausible result of `result_rows` rows."""
    top = max(100, min(int(result_rows), int(st["max_rows"])))
    pts = sorted({max(100, top // 100), max(100, top // 10), top})
    return pts[-max(1, int(st["sizes"])):], top


def matters_from(rows: list[dict], st: dict, saved) -> dict | None:
    """The result rows from which the saving (peak memory, else time) reaches the line: measured on the curve, else
    estimated in proportion past the largest. `saved(row)` -> (bytes, ms)."""
    for r in rows:
        b, ms = saved(r)
        if b >= st["min_saved_bytes"] or ms >= st["min_saved_ms"]:
            return {"rows": r["rows"], "measured": True}
    if not rows:
        return None
    big = rows[-1]
    b, ms = saved(big)
    need = []
    if b > 0:
        need.append(big["rows"] * st["min_saved_bytes"] / b)
    if ms > 0:
        need.append(big["rows"] * st["min_saved_ms"] / ms)
    return {"rows": int(min(need)), "measured": False} if need else None


def human(n) -> str:
    n = float(n or 0)
    for u, s in (("M", 1e6), ("k", 1e3)):
        if n >= s:
            return f"{n / s:.3g}{u}"
    return f"{n:.0f}"


def mb(b) -> str:
    return f"{float(b or 0) / 1e6:.1f} MB"


__all__ = ["Facts", "Measurer", "Sandbox", "SETTINGS", "settings_of", "table_rows", "columns_of", "curve_sizes", "matters_from"]
