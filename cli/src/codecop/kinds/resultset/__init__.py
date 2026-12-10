"""The resultset kind: a read that brings every row of its result into the process where the caller needs a part of it
(a count, the first row, the first n) or could take them one batch at a time (a loop), and whole tables handed out in one
response (docs/kinds.md "the resultset kind").

  extract.py        discovery (Python ast, Prisma text): the fetch-all and what the same function does with the rows
  node.py golang.py java.py rustlang.py   the same reads in Node, Go, Java and Rust (text, braces.py); words.py their fixes
  measure.py        sizes (note, catalog, profile, default), the sandbox, the child's measurements
  run_resultset.py  CodeCop's child: a generated table of the read's row shape, read as written and as the fix
  gofollow.py handed.py   Go and TypeScript rows a function returns, read where they arrive (a response: handed.py)
  bodies.py         a second family: an upload or download read whole and copied unchanged to a sink (run_bodies.py / .js)

Proof level replay: the rows are generated (the table's column count and widths), never the repository's; what is compared
is what the caller ends with (the count, the first row, the slice, the loop's running hash). A use that cannot be shown
equal (a filter in Python, a whole list returned by an endpoint or exported) is never a win: it is a Flagged risk with the
size from which the rows held in memory matter.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from .. import Kind, finding, handoff_text, measure as kmeasure, outcome, proof, register, sameness
from ... import expected
from ...fixgroups import plural
from ..calls import rules as crules
from . import bodies, bounds, extract, gofollow, handed, measure as M, words

FIX = {"count": ("count_in_database", "SELECT count(*) ... (session.scalar(select(func.count()).select_from(...)) / .count())"),
       "first": ("limit_1", "add LIMIT 1 (.limit(1), .first(), fetchone())"),
       "slice": ("limit_n", "add LIMIT {n} (.limit({n}))"),
       "loop": ("stream", "read in batches with a server-side cursor (yield_per / stream_results / a named cursor / fetchmany)")}
RISK_USES = {"filter", "export", "endpoint"}


@register
class ResultSet(Kind):
    name = "resultset"
    label = "Results in memory"
    one = "whole result read into memory"
    prefix = "RS"
    items_per_call = 6
    cost_per_item_usd = (0.03, 0.06)
    reasons = {
        "resultset.saving_below_line": ("nothing_to_gain", "the rows held at the plausible size are below the line (a low value fix)"),
        "resultset.use_not_equal": ("not_judged", "the code filters the rows in the process: a WHERE would change the statement (a risk)"),
        "resultset.api_change": ("blocked", "a whole table in one response: pages or a stream change the API (a risk)"),
        "resultset.engine_not_replayed": ("not_judged", "the read's engine has no sandbox for this kind"),
    }
    measures = {"peak_client_bytes": ("peak memory of the reading process", "bytes"), "rows_received": ("rows received", "rows"),
                "bytes_received": ("bytes of values received", "bytes"), "client_ms": ("client time", "ms")}

    def __init__(self):
        self._lock = threading.Lock()
        self._memo: dict = {}

    def discover(self, ctx):
        st = M.settings_of(ctx.settings)
        return (extract.sites(ctx.root, ctx.by_lang, log=ctx.say) + bodies.sites(ctx.root, ctx.by_lang, log=ctx.say))[: int(st["max_sites"])]

    def rules(self, ctx, sites):
        facts = M.Facts(Path(ctx.out_dir), ctx.inventory)
        cands, aside, low = [], {}, {}
        # a Go slice its function returns, and TypeScript rows a request responds with: read where they arrive
        for s in handed.expand(ctx.root, gofollow.expand(ctx.root, sites), facts.statement_for):
            why = crules.set_aside({**s, "runtime": words.runtime(s.get("language")), "scenario": "resultset"})
            if s.get("family") == "body":       # an upload or download copied to a sink (bodies.py): no statement behind it
                if why:
                    aside[why] = aside.get(why, 0) + 1
                else:
                    cands.append(bodies.candidate(s))
                continue
            use = s.get("use") or "value"
            http_here = any((o or {}).get("kind") == "http" and int((o or {}).get("hops") or 0) == 0 for o in s.get("origins") or [])
            if not why and s.get("bounded"):
                why = "the statement already has a limit"
            if not why and use == "returned":
                if http_here:
                    use = "endpoint"
                else:
                    why = "handed to the caller (its use is read where it is used)"
            if not why and use == "test":
                why = "a yes/no test (the yes/no kind's)"
            if not why and use == "loop_io":
                why = "the loop writes, awaits or keeps every row (streaming would hold the connection)"
            if not why and use in ("value", "unused"):
                why = "the rows are used as a whole"
            q = facts.statement_for(s) if not why else None
            if not why and q is None:
                why = "no read statement linked (its table is not known)"
            if not why and bounds.top_limit(str(q.get("sql") or "")):     # a subquery's LIMIT 1 is not the read's
                why = "the statement already has a limit"     # (a query held in a constant: the text at the call has none)
            if not why and bounds.one_row(str(q.get("sql") or "")):
                why = "an aggregate with no GROUP BY: one row by the statement's shape"
            if not why and use == "export" and not http_here:
                why = "exported outside a request (its caller decides)"
            if not why and bounds.max_rows(ctx.root, facts.tables.get(M.short((q.get("tables") or [""])[0])), str(q.get("sql") or ""),
                                           str(s.get("stmt") or "")):
                why = "returns a few rows at most by the table's own unique key and CHECK constraints"
            if why:
                aside[why] = aside.get(why, 0) + 1
                continue
            cands.append({**{k: s.get(k) for k in ("id", "file", "line", "symbol", "function", "shape", "code", "var", "origins", "role",
                                                   "stmt", "uses", "language", "via", "stmt_file", "stmt_line")},
                          "use": use, "statement": {k: q.get(k) for k in ("id", "sql", "tables", "engine", "line")}, "ask": False})
            if use.split(":")[0] in RISK_USES and use.split(":")[0] != "filter":
                # a whole result in one response is a risk only when nothing bounds it: one parent's rows, a reference
                # table and an export are a low value fix (bounds.low_value), never "no fix yet"
                small = bounds.low_value(str(q.get("sql") or ""), q.get("tables") or [], s, str(s.get("stmt") or "")) \
                    or bounds.hand_filled(ctx.root, facts.inv, q.get("tables") or [])
                paged = bounds.paged_sibling(ctx.root, str(s.get("stmt_file") or s.get("file") or ""),
                                             [str(s.get("via") or ""), str(s.get("function") or "")])
                if paged:
                    cands[-1]["paged_sibling"] = paged
                if small:
                    cands[-1]["small"] = small
                    low[small.split(":")[0].split(" (")[0]] = low.get(small.split(":")[0].split(" (")[0], 0) + 1
        self._save(ctx, "resultset-rules.json", {"sites": len(sites), "candidates": len(cands), "set_aside": aside, "low_value": low,
                                                 "risk": sum(1 for c in cands if c["use"].split(":")[0] in RISK_USES and not c.get("small")),
                                                 "whole_results": [{"file": c.get("file"), "line": c.get("line"), "function": c.get("function"),
                                                                    "tables": (c["statement"].get("tables") or [])[:2], "small": c.get("small") or "",
                                                                    "paged_sibling": c.get("paged_sibling") or ""}
                                                                   for c in cands if c["use"].split(":")[0] in RISK_USES][:500]})
        return cands

    def verify(self, ctx, cands):
        st = M.settings_of(ctx.settings)
        facts = M.Facts(Path(ctx.out_dir), ctx.inventory)
        try:
            from ...heat import config_of
            cfg = config_of(ctx.root)
        except Exception:       # noqa: BLE001
            cfg = {}
        resolver = expected.Resolver(ctx.root, ctx.out_dir, cfg)
        sb = M.Sandbox(st, log=ctx.say)
        me = M.Measurer(st, Path(ctx.out_dir), sb)
        bme = bodies.Measurer(st, Path(ctx.out_dir))
        out = []
        try:
            for c in cands:
                try:
                    out.append(bodies.judge(self.name, ctx, c, st, resolver, bme) if c.get("family") == "body"
                               else self._finding(ctx, c, st, facts, resolver, me))
                except Exception as e:      # noqa: BLE001 -- one read must not lose the others
                    ctx.say(f"resultset {c.get('file')}:{c.get('line')}: could not be measured ({type(e).__name__}: {str(e)[:120]})")
                    o = outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": f"{type(e).__name__}"[:80]})
                    out.append(finding(self.name, id=c["id"], title=self._title(c), site=self._site(c), outcome=o, severity="low",
                                       confidence="low", summary=str(e)[:300], extra={"resultset": {"use": c["use"]}}))
        finally:
            sb.stop()
            resolver.save(self.name)
        return out

    @staticmethod
    def _site(c):
        return {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}

    @staticmethod
    def _title(c):
        if c.get("family") == "body":
            return bodies.title(c)[:200]
        use = c["use"].split(":")[0]
        what = {"count": "all rows read to count them", "first": "all rows read for the first one", "slice": "all rows read for the first few",
                "loop": "all rows held in memory for a loop that could stream", "filter": "all rows read, then filtered or cut short in the process",
                "export": "a whole table in one response", "endpoint": "an endpoint returns every row (no pages)"}[use]
        return f"{what} in {c.get('function') or 'a function'}"[:200]

    def _sizes(self, c, facts, resolver):
        stmt = c["statement"]
        table = M.short((stmt.get("tables") or [""])[0])
        trows = M.table_rows(resolver, facts, table)
        share = facts.share.get(stmt.get("id"))
        sql = str(stmt.get("sql") or "")
        if share:
            frac, how = share[0], f"the bench: {share[1]:,} of {share[2]:,} rows"
            res = {**trows, "typical": max(1, int(trows["typical"] * frac)), "max": max(1, int(trows["max"] * frac)), "share": round(frac, 6),
                   "share_from": how}
        elif not re.search(r"\bWHERE\b", sql, re.I) and not bounds.NARROWED.search(str(c.get("stmt") or "")):
            res = {**trows, "share": 1.0, "share_from": "no WHERE: the whole table"}
        else:
            got = resolver.resolve("rows", [f"symbol:{c.get('file')}#{c.get('function')}"])
            res = {**got, "share": None, "share_from": "the read's rows (not measured by the bench)"}
        res["table"] = table
        return res

    def _finding(self, ctx, c, st, facts, resolver, me) -> dict:
        stmt = c["statement"]
        if c.get("small"):
            o = outcome(self.name, "nothing_to_gain", "resultset.saving_below_line", source="claimed",
                        evidence={"flag": "low_value_fix", "bounded": c["small"]})
            return finding(self.name, id=c["id"], title=self._title(c), site=self._site(c), outcome=o, severity="low", confidence="medium",
                           summary=f"The whole result goes into one response, and it is small by what it reads: {c['small']}."[:300],
                           extra={"resultset": {"use": c["use"], "shape": c.get("shape"), "statement": (stmt.get("sql") or "")[:300],
                                                "bounded": c["small"]}})
        size = self._sizes(c, facts, resolver)
        if size.get("question"):
            resolver.depends(size, c["id"])
        assumed = size.get("source") == "default"
        rows_plausible = int(size["max"])
        pts, top = M.curve_sizes(rows_plausible, st)
        use = c["use"]
        kind, n = use.split(":")[0], int(use.split(":")[1]) if ":" in use else 1
        table = facts.tables.get(size["table"])
        cols = M.columns_of(table, str(stmt.get("sql") or ""))
        engine = str(stmt.get("engine") or "")     # any engine but PostgreSQL is measured on SQLite, said in the proof
        m = me.run("postgres" if engine == "postgres" else "sqlite", cols, pts, kind if kind not in RISK_USES else "risk", n)
        rows = m["sizes"]
        scale = rows_plausible / top if rows_plausible > top else 1.0
        at = rows[-1]
        b = at["modes"]["before"]
        a = at["modes"].get("after")
        info = {"use": use, "shape": c.get("shape"), "table": size["table"], "rows_plausible": rows_plausible, "measured_rows": top,
                "scaled": round(scale, 3) if scale > 1 else None, "statement": (stmt.get("sql") or "")[:300], "engine": m.get("engine"),
                "curve": [{"rows": r["rows"], **{f"{k}_peak_bytes": v["peak_bytes"] for k, v in r["modes"].items()},
                           **{f"{k}_ms": v["ms"] for k, v in r["modes"].items()}} for r in rows]}

        def saved(r):
            bb, aa = r["modes"]["before"], r["modes"].get("after") or {"peak_bytes": 0, "ms": 0}
            return bb["peak_bytes"] - aa["peak_bytes"], bb["ms"] - aa["ms"]

        mf = M.matters_from(rows, st, saved)
        sb = {"key": "rows", "typical": size["typical"], "max": rows_plausible, "judged_at": rows_plausible, "source": size["source"],
              "ref": size.get("ref") or "", "question": size.get("question") or "", "about": size.get("about") or ""}
        mf_words = ""
        if mf:
            mf_words = f"matters from ~{M.human(mf['rows'])} rows" + ("" if mf["measured"] else " (est.)")
        grow = scale if kind == "loop" else 1      # the fix's rows and time grow with the rows only when it still reads them all
        ms_at = b["ms"] * scale - (a or {}).get("ms", 0) * grow
        peak_saved = b["peak_bytes"] * scale - (a or {}).get("peak_bytes", 0)
        same = (a or {}).get("hash") == b["hash"] if a else None
        ms = [kmeasure("peak_client_bytes", "bytes", b["peak_bytes"] * scale, a["peak_bytes"] if a else None),
              kmeasure("rows_received", "rows", b["rows"] * scale, (a["rows"] * grow) if a else None, verdict=False),
              kmeasure("bytes_received", "bytes", b["bytes"] * scale, (a["bytes"] * grow) if a else None, verdict=False),
              kmeasure("client_ms", "ms", b["ms"] * scale, (a["ms"] * grow) if a else None,
                       spread_before=b["spread"], spread_after=(a or {}).get("spread"), runs=int(st["runs"]), verdict=False)]
        pr = proof(source="sandbox", measures=ms,
                   same=sameness("same_output", same, compared=len(rows), mode="exact",
                                 basis=f"what the caller ends with ({kind}), hashed at {len(rows)} sizes") if a else None,
                   runtime={"engine": m.get("engine") or "", "version": "", "settings": {"driver": "pg8000" if "PostgreSQL" in str(m.get("engine")) else "sqlite3",
                                                                                         "fetch batch": int(st["batch"]) if kind == "loop" else None,
                                                                                         **({"scaled from": f"{top:,} rows"} if scale > 1 else {})}},
                   scale={"name": "result rows", "unit": "rows", "points": [r["rows"] for r in rows], "at": top},
                   series=[{"name": f"peak memory, {k}", "x_unit": "rows", "y_unit": "bytes", "points": [[r["rows"], r["modes"][k]["peak_bytes"]] for r in rows]}
                           for k in ("before", "after") if k in rows[0]["modes"]],
                   inputs={"family": "a generated table of the read's row shape (column count and widths); raw rows: ORM objects hold more"
                           + words.client_note(c.get("language")),
                           "typical": f"{rows_plausible:,} rows ({size.get('share_from')})"}, level="replay", sized_by=sb)
        title = self._title(c)
        site = self._site(c)
        extra = {"resultset": info}
        summary = (f"At {M.human(rows_plausible)} rows ({ {'note': 'your note', 'catalog': 'the catalog', 'profile': 'the profile', 'default': 'an assumption'}.get(size['source'], size['source'])}): "
                   f"{M.mb(b['peak_bytes'] * scale)} held and {b['ms'] * scale:.0f} ms reading every row")
        if kind in RISK_USES:
            reason = "resultset.use_not_equal" if kind == "filter" else "resultset.api_change"
            state = "not_judged" if kind == "filter" else "blocked"
            step = "move the filter into the statement's WHERE and check the result by hand" if kind == "filter" else \
                "page the endpoint (keyset or LIMIT/OFFSET) or stream the response"
            if c.get("paged_sibling"):      # the paged form exists: which one the client calls decides whether this matters
                step = f"a paged form exists ({c['paged_sibling']}): which one does the client call? If this one, move it to the paged form"
            paged = f"; paged only when the caller asks ({c['paged_sibling']})" if c.get("paged_sibling") else ""
            o = outcome(self.name, state, reason, source="sandbox", evidence={"flag": "risk", "matters_from": {**(mf or {}), "words": mf_words},
                                                                               "ms_at_plausible": round(b["ms"] * scale, 2),
                                                                               "peak_bytes": int(b["peak_bytes"] * scale), "assumed": assumed,
                                                                               **({"paged_sibling": c["paged_sibling"]} if paged else {})},
                        next_step=step)
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, severity="low", confidence="medium",
                           summary=(summary + (f"; {mf_words}" if mf_words else "") + paged + ".")[:300], extra=extra)
        if same is False:
            o = outcome(self.name, "blocked", "fix_results_differ")
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, severity="low", confidence="medium", extra=extra)
        worth = peak_saved >= st["min_saved_bytes"] or (ms_at >= st["min_saved_ms"] and b["spread"][0] > (a or {}).get("spread", [0, 0])[1])
        fx, how = FIX[kind]
        fix = {"change": fx, "before": c.get("code") or "", "after": (words.fix(c.get("language"), c.get("shape"), kind) or how).format(n=n)}
        summary += f"; the fix holds {M.mb(a['peak_bytes'])} and receives {plural(int(a['rows'] * grow), 'row')}"
        if not worth:
            o = outcome(self.name, "nothing_to_gain", "resultset.saving_below_line",
                        evidence={"flag": "low_value_fix", "saved_bytes": int(peak_saved), "saved_ms": round(ms_at, 2),
                                  "matters_from": {**(mf or {}), "words": mf_words}, "assumed": assumed})
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, severity="low", confidence="medium",
                           summary=(summary + (f"; {mf_words}" if mf_words else "") + ".")[:300], fix=fix, extra=extra)
        o = outcome(self.name, "fixed", "verified", evidence={"saved_bytes": int(peak_saved), "saved_ms": round(ms_at, 2), "assumed": assumed})
        sev = "medium" if peak_saved < 10 * st["min_saved_bytes"] else "high"
        f = finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, severity=sev,
                    confidence="high", summary=(summary + ".")[:300], fix=fix, extra=extra)
        from ...winrules import kind_outcome
        held = kind_outcome(f)          # a size nobody stated is never a win: the question is asked instead
        if held:
            f.update(outcome=held, severity="low", confidence="medium",
                     summary=(summary + (f"; {mf_words}" if mf_words else "") + ". Not judged until the size is known.")[:300])
        return f

    def handoff(self, f):
        text = handoff_text(f)
        rs = f.get("resultset") or {}
        add = [f"Rows: {rs.get('rows_plausible')} at the plausible size (table {rs.get('table')}); use: {rs.get('use')}"]
        if rs.get("family") == "body":
            add = [f"Body: {rs.get('bytes_plausible')} bytes at the plausible size; read whole, then copied to {rs.get('sink')}"]
        lines = text.split("\n")
        return "\n".join(lines[:3] + add + lines[3:])

    def _save(self, ctx, name, doc):
        try:
            p = Path(ctx.out_dir) / "kinds" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc, indent=1))
        except OSError:
            pass


__all__ = ["ResultSet"]
