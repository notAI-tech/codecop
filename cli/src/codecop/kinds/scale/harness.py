"""The sandbox side of `longrun`: the loop's own statements, per item, inside one transaction, in a PostgreSQL of this
kind's own (the transaction kind's sandbox: CodeCop's sessions over TCP, so each statement pays a real round trip).

1. Statements: every statement the loop reaches (its call sites), with the ORM's «value» parts as parameters, once per
   item, in the order of the code. A statement the sandbox refuses on a generated item is left out and named. Branches
   the code takes for some items only are run for every item; statements an ORM adds on its own (validation, refresh)
   are not seen: the time per item is what the visible statements cost.
2. Rows: `seed_rows` rows in each table (the repository's definitions, foreign keys and CHECK constraints left out,
   so generated values fit). Item i takes the i-th stored value of each column a parameter is compared with, and fresh
   values for the columns it inserts.
3. Time per item: one transaction per size in `sizes`, wall time on this machine (what else runs on it shows in the
   spread); the slope of a least-squares line through (items, seconds).
4. Interruption: the largest size again, the session terminated at half its measured duration (as a worker kill or a
   soft time limit rolls back); rows kept in the written tables are counted. The same work committed every
   `checkpoint_every` items, with its position saved in the same transaction, is interrupted the same way: the
   position and rows it kept. Uninterrupted, both forms leave the same rows (hashed, time columns left out).
5. Estimate: limit / time per item, at the sandbox's round trip, and with `assumed_extra_round_trip_ms` more per
   statement. Never a measured crossing; the words say "estimate".
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import threading
import time
import uuid

from .. import finding, measure, outcome, proof, sameness

ITEM_WORD = re.compile(r"^[A-Za-z_][\w.]*$")


# --- statements and rows --------------------------------------------------------------------------------------------

def _strip_checks(sql: str) -> str:
    """CREATE TABLE text without CHECK constraints (generated values need not satisfy the application's rules)."""
    out, i = [], 0
    for m in re.finditer(r",?\s*(?:CONSTRAINT\s+\"?\w+\"?\s+)?CHECK\s*\(", sql, re.I):
        if m.start() < i:
            continue
        depth, j = 0, m.end() - 1
        while j < len(sql):
            depth += {"(": 1, ")": -1}.get(sql[j], 0)
            if depth == 0:
                break
            j += 1
        out.append(sql[i:m.start()])
        i = j + 1
    return "".join(out) + sql[i:]


def plan(c: dict, inventory: dict) -> dict:
    """{statements: [{sql, a, site_id, write}], setup, tables, left_out: [why]} for the unit's members."""
    from ..transaction import bind
    import itertools
    from ..transaction.check_insert import GUILLEMET, values_named
    from ..transaction.plan import Seeder
    seq = itertools.count(1)
    seeder = Seeder(inventory, None, "postgres")
    stmts, left = [], []
    for m in sorted(c["members"], key=lambda m: (m.get("file") != c["file"], m.get("file") or "", int(m.get("line") or 0))):
        raw = str(m.get("sql") or "")
        if re.search(r"«\s*(?:each|optional|every|columns? of)", raw, re.I):
            left.append(f"{m.get('file')}:{m.get('line')}: its text is built at run time")
            continue
        try:
            # every «value» its own parameter: one text can stand for values of different types in one statement
            sql, _ = bind.named(GUILLEMET.sub(lambda x: values_named(x.group(0), {}) .replace("codecop_v1", f"codecop_v{next(seq)}"), raw))
            a = bind.analyze(sql, "postgres")
            for t in a["tables"]:
                seeder.d(t)
        except Exception as e:      # noqa: BLE001 -- Unbound or a parse error: this statement is left out
            left.append(f"{m.get('file')}:{m.get('line')}: {str(e)[:120]}")
            continue
        stmts.append({"sql": sql, "a": a, "site_id": m.get("site_id"), "write": m.get("write"), "where": f"{m.get('file')}:{m.get('line')}"})
    tables = sorted({t for s in stmts for t in s["a"]["tables"]})
    setup = []
    for t in tables:
        d = dict(seeder.d(t))
        d["create_sql"] = _strip_checks(d["create_sql"])
        setup += bind.create_statements(d, "postgres")
    return {"statements": stmts, "tables": tables, "setup": setup, "left_out": left, "seeder": seeder}


def _seed(db, p: dict, rows: int) -> None:
    from ..transaction import bind
    stmts = list(p["setup"])
    for t in p["tables"]:
        d = p["seeder"].d(t)
        uniq = {c["name"].lower() for c in d["columns"] if c.get("pk")}
        stmts.append(bind.seed_rows(d, "postgres", rows, {}, unique=uniq, nulls=set(), recent=set()))
    db.reset(stmts)


def _fresh(fam: str, i: int, salt: int):
    k = 10_000_000 + i * 97 + salt
    if fam == "int":
        return 1000 + i * 3 + salt % 3      # fits a smallint for the sizes measured
    if fam == "uuid":
        return str(uuid.UUID(int=k))
    if fam == "time":
        return dt.datetime(2024, 1, 1) + dt.timedelta(seconds=k)
    if fam == "bool":
        return True
    if fam == "json":
        return "{}"
    return f"lr{k}"


def items(db, p: dict, n: int) -> list[list[dict]]:
    """Per item, the parameters of each statement."""
    from ..transaction import bind
    stored: dict[tuple, list] = {}
    c = db.admin()
    try:
        for s in p["statements"]:
            for name, par in s["a"]["params"].items():
                if par.get("table") and par.get("column") and (par["table"], par["column"]) not in stored:
                    try:
                        rows = c.run(f'SELECT {bind.quote(par["column"])} FROM {bind.quote(par["table"])} ORDER BY 1 LIMIT 100000')
                    except Exception:       # noqa: BLE001
                        rows = []
                    stored[(par["table"], par["column"])] = [r[0] for r in rows]
    finally:
        c.close()
    fams = {}
    for s in p["statements"]:
        a = s["a"]
        if a["kind"] == "insert" and a["insert_columns"]:
            ph = re.search(r"\bVALUES\s*\((.*)\)", s["sql"], re.I | re.S)
            vals = [v.strip() for v in (ph.group(1).split(",") if ph else [])]
            for col, v in zip(a["insert_columns"], vals):
                if v.startswith(":"):
                    try:
                        fams[v[1:]] = p["seeder"].col(a["main"], col)["family"]
                    except Exception:       # noqa: BLE001
                        fams[v[1:]] = "text"
        for st in a["set"]:
            if st.get("param"):
                try:
                    fams.setdefault(st["param"], p["seeder"].col(a["main"], st["column"])["family"])
                except Exception:       # noqa: BLE001
                    pass
    out = []
    for i in range(n):
        per = []
        for s in p["statements"]:
            vals = {}
            for j, (name, par) in enumerate(s["a"]["params"].items()):
                if par.get("limit"):
                    vals[name] = 100
                elif par.get("table") and stored.get((par["table"], par["column"])):
                    got = stored[(par["table"], par["column"])]
                    vals[name] = got[i % len(got)]
                else:
                    vals[name] = _fresh(fams.get(name, "text"), i, j)
            per.append(vals)
        out.append(per)
    return out


def dry_run(db, p: dict) -> None:
    """Leave out the statements the sandbox refuses on generated items (each tried in a savepoint, two items)."""
    work = items(db, p, 2)
    conn = db.connect()
    bad = set()
    try:
        conn.begin()
        for per in work:
            for k, (s, vals) in enumerate(zip(p["statements"], per)):
                conn.run("SAVEPOINT codecop_lr")
                try:
                    conn.run(s["sql"], vals)
                    conn.run("RELEASE SAVEPOINT codecop_lr")
                except Exception as e:      # noqa: BLE001
                    conn.run("ROLLBACK TO SAVEPOINT codecop_lr")
                    if k not in bad:
                        bad.add(k)
                        p["left_out"].append(f"{s['where']}: the sandbox refused it on a generated item ({str(e)[:100]})")
        conn.rollback()
    finally:
        conn.close()
    p["statements"] = [s for k, s in enumerate(p["statements"]) if k not in bad]


# --- runs -----------------------------------------------------------------------------------------------------------

class Run:
    """One run of n items: one transaction, or a commit (and the position saved) every `every` items."""

    def __init__(self, db, p: dict, work: list, every: int = 0):
        self.db, self.p, self.work, self.every = db, p, work, every
        self.done, self.error, self.seconds, self.pid = 0, "", 0.0, None
        self.started = threading.Event()

    def __call__(self) -> None:
        conn = self.db.connect()
        self.pid = conn.pid
        self.started.set()
        t0 = time.perf_counter()
        try:
            conn.begin()
            for i, per in enumerate(self.work):
                for s, vals in zip(self.p["statements"], per):
                    conn.run(s["sql"], vals)
                self.done = i + 1
                if self.every and self.done % self.every == 0:
                    conn.run("UPDATE codecop_progress SET pos = :p", {"p": self.done})
                    conn.commit()
                    conn.begin()
            if self.every:
                conn.run("UPDATE codecop_progress SET pos = :p", {"p": self.done})
            conn.commit()
        except Exception as e:      # noqa: BLE001 -- the interruption itself lands here
            self.error = str(e)[:200]
        finally:
            self.seconds = time.perf_counter() - t0
            conn.close()


def _counts(db, tables: list[str]) -> dict:
    from ..transaction import bind
    c = db.admin()
    try:
        out = {t: int(c.run(f"SELECT count(*) FROM {bind.quote(t)}")[0][0]) for t in tables}
        try:
            out["_pos"] = int(c.run("SELECT pos FROM codecop_progress")[0][0])
        except Exception:       # noqa: BLE001
            out["_pos"] = 0
        return out
    finally:
        c.close()


def _state(db, p: dict, tables: list[str]) -> str:
    from ..transaction import bind
    c = db.admin()
    h = hashlib.sha1()
    try:
        for t in tables:
            cols = [x["name"] for x in p["seeder"].d(t)["columns"] if x["family"] not in ("time",) and not x.get("pk")]
            sel = ", ".join(bind.quote(x) for x in cols) or "1"
            rows = c.run(f"SELECT md5(coalesce(string_agg(r::text, '|' ORDER BY r::text), '')) FROM (SELECT {sel} FROM {bind.quote(t)}) r")
            h.update(str(rows[0][0]).encode())
    finally:
        c.close()
    return h.hexdigest()[:16]


def _reset(db, p: dict, cfg: dict) -> None:
    _seed(db, p, int(cfg["seed_rows"]))
    c = db.admin()
    try:
        c.run("CREATE TABLE codecop_progress (pos integer NOT NULL)")
        c.run("INSERT INTO codecop_progress VALUES (0)")
    finally:
        c.close()


def _interrupted(sb, db, p: dict, work: list, every: int, after_s: float, written: list[str]) -> dict:
    before = _counts(db, written)
    r = Run(db, p, work, every)
    th = threading.Thread(target=r, daemon=True)
    th.start()
    r.started.wait(30)
    time.sleep(max(after_s, 0.05))
    a = db.admin()
    try:
        a.run("SELECT pg_terminate_backend(:p)", p=r.pid)
    finally:
        a.close()
    th.join(60)
    after = _counts(db, written)
    rows = sum(after[t] - before[t] for t in written)
    return {"done": r.done, "kept": after["_pos"] if every else (r.done if rows and not r.error else 0), "rows_kept": rows,
            "stopped": bool(r.error), "every": every}


def _slope(points: list[tuple[int, float]]) -> float:
    n = len(points)
    if n < 2:
        return points[0][1] / max(points[0][0], 1) if points else 0.0
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    den = sum((x - mx) ** 2 for x, _ in points)
    return sum((x - mx) * (y - my) for x, y in points) / den if den else my / max(mx, 1)


def round_trip_ms(db) -> float:
    conn = db.connect()
    try:
        got = []
        for _ in range(40):
            t0 = time.perf_counter()
            conn.run("SELECT 1")
            got.append((time.perf_counter() - t0) * 1000)
        got.sort()
        return round(got[len(got) // 2], 3)
    finally:
        conn.close()


def measure_unit(sb, c: dict, inventory: dict, cfg: dict, log=lambda t: None) -> dict:
    """Everything the finding shows, measured; {"error": why} when the statements cannot run."""
    p = plan(c, inventory)
    if not p["statements"]:
        return {"error": "no statement of the loop could be bound", "left_out": p["left_out"]}
    db = sb.database()
    try:
        _reset(db, p, cfg)
        dry_run(db, p)
        written = sorted({t for s in p["statements"] if s["write"] for t in s["a"]["tables"][:1]})
        if not p["statements"] or not written:
            return {"error": "no write of the loop runs in the sandbox", "left_out": p["left_out"]}
        rt = round_trip_ms(db)
        points: list[tuple[int, float]] = []
        cap_s = float(cfg["max_unit_seconds"])
        for n in sorted(int(x) for x in cfg["sizes"]):
            if points and _slope(points) * n > cap_s:
                break
            _reset(db, p, cfg)
            r = Run(db, p, items(db, p, n))
            r()
            if r.error:
                return {"error": f"a run of {n} items failed: {r.error}", "left_out": p["left_out"]}
            points.append((n, r.seconds))
            log(f"scale: {c['file']}:{c['line']} {n} items in {r.seconds:.2f} s")
        n = points[-1][0]
        work = items(db, p, n)
        same_one = _state(db, p, written)           # after the one-transaction run of n items (the last timed run)
        _reset(db, p, cfg)
        ch = Run(db, p, work, int(cfg["checkpoint_every"]))
        ch()
        same_chunked = _state(db, p, written) if not ch.error else ""
        half = points[-1][1] / 2
        _reset(db, p, cfg)
        one = _interrupted(sb, db, p, work, 0, half, written)
        _reset(db, p, cfg)
        chunked = _interrupted(sb, db, p, work, int(cfg["checkpoint_every"]), ch.seconds / 2, written)
        return {"statements": len(p["statements"]), "statement_sites": [s["where"] for s in p["statements"]], "left_out": p["left_out"],
                "tables": p["tables"], "written": written, "round_trip_ms": rt, "points": [[x, round(y, 4)] for x, y in points],
                "s_per_item": _slope(points), "one": one, "chunked": chunked, "chunked_seconds": round(ch.seconds, 3),
                "same_final_state": (same_one == same_chunked) if same_chunked else None}
    finally:
        sb.drop(db)


# --- the finding ----------------------------------------------------------------------------------------------------

def _n(x: float) -> str:
    return f"{x:,.0f}" if x >= 100 else f"{x:.3g}"


def _round(x: float) -> int:
    """An estimate to two significant figures."""
    if x <= 0:
        return 0
    from math import floor, log10
    k = max(int(floor(log10(x))) - 1, 0)
    return int(round(x / 10 ** k) * 10 ** k)


def build(kind, c: dict, m: dict, cfg: dict, version: str) -> dict:
    lim = c["limit"]
    over = str((c.get("loop") or {}).get("over") or "")
    what = f"items ({over})" if over and ITEM_WORD.match(over) and len(over) <= 40 else "items"
    per_s = max(m["s_per_item"], 1e-9)
    extra = float(cfg["assumed_extra_round_trip_ms"]) / 1000.0
    per_far = per_s + m["statements"] * extra
    at_sb, at_far = _round(lim["seconds"] / per_s), _round(lim["seconds"] / per_far)
    one, ch = m["one"], m["chunked"]
    site = {"file": c["file"], "line": c["line"], "symbol": c.get("symbol") or ""}
    tx = c["transaction"]
    cap = c.get("cap")
    assumptions = [f"the time per item is this sandbox's ({m['statements']} statement(s) per item, {m['round_trip_ms']:g} ms round trip, "
                   f"fsync off); production adds what the ORM and the application do per item, so the real crossing is at or below it",
                   f"a database {cfg['assumed_extra_round_trip_ms']:g} ms further away per statement: about {at_far:,} {what}",
                   f"the limit: {lim['words']}" + (" (a platform default: the code sets none)" if lim.get("default") else "")]
    if m["left_out"]:
        assumptions.append(f"{len(m['left_out'])} statement(s) of the loop not run: " + "; ".join(m["left_out"][:3]))
    pts = m["points"]
    measures = [
        measure("items_kept", "count", one["kept"], ch["kept"], better="higher", of=one["done"] or None, verdict=False),
        measure("work_redone", "%", 100.0 if one["done"] else None,
                round(100.0 * (ch["done"] - ch["kept"]) / ch["done"], 1) if ch["done"] else None, verdict=False),
        measure("ms_per_item", "ms", round(per_s * 1000, 3), None, verdict=False),
        measure("items_at_limit", "items", at_sb, None, better="higher", verdict=False),
    ]
    pr = proof(source="sandbox", measures=measures,
               same=sameness("same_final_state", m.get("same_final_state"), basis=f"uninterrupted, {pts[-1][0]:,} items: one transaction "
                             f"against a commit every {ch['every']:,}"),
               runtime={"engine": "postgres", "version": version, "settings": {"fsync": "off", "synchronous_commit": "off"}},
               scale={"name": what, "unit": "items", "points": [x for x, _ in pts], "at": pts[-1][0]},
               series=[{"name": "one transaction", "x_unit": "items", "y_unit": "s", "points": pts}])
    if cap and cap["rows"] * per_far < lim["seconds"]:
        o = outcome(kind.name, "nothing_to_gain", "scale.bounded", evidence={
            "cap": cap, "seconds_at_cap": round(cap["rows"] * per_far, 1), "limit_s": lim["seconds"]})
        return finding(kind.name, id=c["id"], title=f"Bounded: {cap['name']} = {cap['rows']:,} keeps it under its {lim['seconds']:g} s limit",
                       site=site, outcome=o, proof=pr, harm="speed", severity="low", confidence="medium",
                       extra={"rule": "longrun", "limit": lim, "cap": cap})
    title = (f"Fails at scale: passes its {lim['seconds']:g} s limit at about {at_sb:,} {what} and keeps nothing "
             f"(estimate)")
    summary = (f"One transaction ({tx['words']}, {tx['file']}:{tx['line']}) holds every item of this loop over {c['growth']}. "
               f"Measured {per_s * 1000:.3g} ms per item; interrupted at half a run of {pts[-1][0]:,} items it kept {one['kept']} "
               f"of {one['done']:,} done: the next run redoes all of it.")
    o = outcome(kind.name, "blocked", "scale.fails_at_scale", evidence={
        "limit": lim, "estimate": {"items_at_limit": at_sb, "items_at_limit_far": at_far, "ms_per_item": round(per_s * 1000, 3),
                                   "ms_per_item_far": round(per_far * 1000, 3), "statements_per_item": m["statements"],
                                   "round_trip_ms": m["round_trip_ms"], "assumed_extra_round_trip_ms": float(cfg["assumed_extra_round_trip_ms"])},
        "interruption": {"one_transaction": one, "checkpointed": ch}}, next_step="make_each_item_cheaper_in_one_transaction")
    return finding(kind.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, harm="correctness", severity="high",
                   confidence="medium", summary=summary,
                   extra={"rule": "longrun", "limit": lim, "limits": c["limits"], "transaction": tx, "growth": c["growth"], "cap": cap,
                          "assumptions": assumptions, "paths": c.get("paths"), "statements": m["statement_sites"], "left_out": m["left_out"],
                          "tradeoff": (f"Committing every {ch['every']:,} items with the position saved keeps {ch['kept']:,} of {ch['done']:,} "
                                       f"done and redoes at most {ch['every']:,}, but readers then see a half-applied run and a failure "
                                       "leaves it half done: a trade-off, not a fix. A form that keeps the one transaction and does "
                                       "less per item (bulk writes, one read for all items) moves the limit instead.")})


def _plain(kind, c: dict, state: str, reason: str, why: dict) -> dict:
    return finding(kind.name, id=c["id"], title=f"Long work in one transaction under {c['limit']['words']}",
                   site={"file": c["file"], "line": c["line"], "symbol": c.get("symbol") or ""},
                   outcome=outcome(kind.name, state, reason, source="claimed", evidence=why), proof=proof(source="claimed", measures=[]),
                   harm="speed", severity="low", confidence="low", extra={"rule": "longrun", "limit": c["limit"]})


def verify_all(kind, ctx, cands: list[dict]) -> list[dict]:
    cfg = kind.cfg(ctx)
    todo = [c for c in cands if c.get("limit")]
    if not todo:
        return []
    from ..transaction.sandbox import PgSandbox
    sb = PgSandbox({k: cfg[k] for k in ("pg_version", "memory", "shared_buffers", "max_connections", "deadlock_timeout")}, log=ctx.say)
    out = []
    try:
        try:
            sb.start()
        except Exception as e:      # noqa: BLE001 -- no container runtime or driver: not judged, said why
            return [_plain(kind, c, "not_judged", "sandbox_could_not_run", {"why": str(e)[:200]}) for c in todo]
        until = time.monotonic() + float(cfg["max_seconds"])
        for c in todo:
            if time.monotonic() > until:
                out.append(_plain(kind, c, "not_judged", "scale.not_run", {"max_seconds": cfg["max_seconds"]}))
                continue
            try:
                m = measure_unit(sb, c, ctx.inventory or {}, cfg, ctx.say)
            except Exception as e:      # noqa: BLE001 -- one unit must not lose the others
                m = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
            if m.get("error"):
                out.append(_plain(kind, c, "not_judged", "scale.not_replayable", {"why": m["error"], "left_out": m.get("left_out", [])[:5]}))
                continue
            out.append(build(kind, c, m, cfg, sb.version))
    finally:
        sb.stop()
    return out
