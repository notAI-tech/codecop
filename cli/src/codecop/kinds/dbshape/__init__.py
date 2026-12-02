"""The dbshape kind: the statement-shape rules (codecop/shapes/) as findings. The rules run inside the query pipeline's
bench, on the sandbox it loaded (counts beside a page, count(DISTINCT) and uniqExact, rows only counted or sampled by the
code, substring search, deep OFFSET paging and OFFSET walks, bulk and retention writes); this kind reads what they wrote
(`<out>/shapes.json`) and gives every plan its finding, proof and outcome in the shared contract (docs/kinds.md).
Nothing is measured here; a scan that did not run the bench leaves this kind empty.
"""

from __future__ import annotations

from ... import shapes
from .. import Kind, finding, measure, outcome, proof, register, sameness

GENERIC = {"sandbox_could_not_run": "sandbox_could_not_run"}
SKIP = ("other_engine_run", "bench_not_run")
TITLES = {
    "count": {"capped": "Exact count beside a page", "distinct_subquery": "count(DISTINCT) over a filtered set",
              "uniq": "Exact distinct count (uniqExact) on a dashboard", "count_in_database": "Rows fetched only to be counted",
              "sample_in_database": "Rows fetched only to be sampled"},
    "substring": "Substring search without a trigram index",
    "keyset": "OFFSET paging",
    "bulkwrite": "One unbatched bulk write",
}
SAME = {"count": "same_rows", "substring": "same_rows", "keyset": "same_rows", "bulkwrite": "same_final_state"}


def low_value(o: dict, r: dict, rule: str, form: str = "", settings: dict | None = None) -> dict:
    """A verified shape fix whose saving per run is under `[blockers] negligible_saved_ms` (the one worth rule of every
    verified win, worth.py): a "Low value fix" (nothing_to_gain, negligible_gain), never Fixed. A bulk write's gain is
    the time row locks are held, and a count or sample moved into the database saves rows sent to the code: each judged
    by its own measure."""
    if o.get("state") != "fixed" or rule == "bulkwrite" or form in ("count_in_database", "sample_in_database"):
        return o
    b, a = (r.get("before") or {}).get("duration_ms"), (r.get("after") or {}).get("duration_ms")
    if b is None or a is None:
        return o
    from ...blockers import settings_of
    limit = float(settings_of(settings)["negligible_saved_ms"])
    saved = max(float(b) - float(a), 0.0)
    if saved >= limit:
        return o
    return {"state": "nothing_to_gain", "reason": "negligible_gain", "next_step": "none",
            "evidence": {**(o.get("evidence") or {}), "verified": True, "was": o.get("reason"),
                         "worth": {"before_ms": round(float(b), 3), "after_ms": round(float(a), 3), "saved_ms": round(saved, 3),
                                   "thresholds": {"negligible_saved_ms": limit}, "at": "the size measured"}}}


@register
class DbShape(Kind):
    name = "dbshape"
    per_engine = True
    label = "Statement shapes"
    one = "statement shape"
    prefix = "DS"
    sameness = "same_rows"
    reasons = {f"dbshape.{code}": (state, words) for code, (state, words, _step) in shapes.REASONS.items() if code not in GENERIC}
    measures = {"read_bytes": ("bytes read", "B"), "read_rows": ("rows read", "rows"), "duration_ms": ("server time", "ms"),
                "rows_sent": ("rows sent to the code", "rows"), "longest_statement_ms": ("longest single statement (row locks held)", "ms"),
                "wal_bytes": ("WAL written", "B"), "insert_ms": ("insert time of the sample rows", "ms")}

    def rules(self, ctx, sites):
        doc = shapes.load(ctx.out_dir) or {}
        out = []
        for p in doc.get("plans") or []:
            o = p.get("outcome") or {}
            if o.get("reason") in SKIP:
                continue
            from .. import site_id
            key = p.get("site_id") or site_id(self.name, p.get("file") or "", p.get("symbol") or "", f"{p.get('rule')}:{p.get('column') or ''}")
            out.append({**{k: v for k, v in p.items() if k not in ("statement",)}, "id": f"{key}:{p.get('rule')}", "ask": False})
        return out

    def verify(self, ctx, cands):
        found = []
        for c in cands:
            try:
                found.append(self._finding(c))
            except Exception as e:      # noqa: BLE001 -- one plan that cannot be expressed is said, the rest go on
                ctx.say(f"dbshape: {c.get('id')}: {type(e).__name__}: {e}")
        return found

    def _finding(self, c: dict) -> dict:
        o = low_value(c.get("outcome") or {}, c.get("result") or {}, c.get("rule") or "", ((c.get("variant") or {}).get("form")) or "")
        reason = o.get("reason") or "bench_not_run"
        code = GENERIC.get(reason) or f"dbshape.{reason}"
        r = c.get("result") or {}
        ev = dict(o.get("evidence") or {})
        oc = outcome(self.name, o.get("state") or "not_judged", code, source="sandbox" if r and not r.get("skip") else "claimed",
                     evidence={k: v for k, v in ev.items() if isinstance(v, (int, float, str, bool, list)) or v is None},
                     next_step=o.get("next_step") or "")
        rule = c.get("rule") or ""
        form = ((c.get("variant") or {}).get("form")) or ""
        title = TITLES.get(rule)
        title = title.get(form, "Count") if isinstance(title, dict) else (title or rule)
        if rule == "substring":
            title += f": {c.get('symbol')}"
        if rule == "keyset" and c.get("walk"):
            title = "OFFSET walk over every page"
        p = self._proof(rule, form, r, ev)
        return finding(self.name, id=c["id"], title=title, site={"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol")},
                       outcome=oc, proof=p, harm="speed", severity="medium" if o.get("state") == "fixed" else "low",
                       confidence="high" if p and p.get("source") == "sandbox" else "medium",
                       summary=(r.get("summary") or shapes.REASONS.get(reason, ("", "", ""))[1])[:300],
                       extra={"rule": rule, "form": form, "tables": c.get("tables") or [],
                              **({"places": c["places"]} if c.get("places") else {}),
                              **({"variant_sql": (c.get("variant") or {}).get("sql")} if (c.get("variant") or {}).get("sql") else {})})

    def _proof(self, rule: str, form: str, r: dict, ev: dict) -> dict | None:
        if not r or r.get("skip"):
            return None
        ms = []
        b, a = r.get("before") or {}, r.get("after") or {}
        if rule == "bulkwrite":
            one, many = r.get("single") or {}, r.get("batched") or {}
            ms = [measure("longest_statement_ms", "ms", one.get("ms"), many.get("ms_longest")),
                  measure("wal_bytes", "B", one.get("wal_bytes"), many.get("wal_bytes"), verdict=False),
                  measure("duration_ms", "ms", one.get("ms"), many.get("ms_total"), verdict=False)]
            same = sameness("same_final_state", r.get("same_final_state"), basis=f"{r.get('matched')} of {r.get('table_rows')} rows matched")
        else:
            if form in ("count_in_database", "sample_in_database"):
                ms.append(measure("rows_sent", "rows", (ev.get("rows_sent") or [None, None])[0], (ev.get("rows_sent") or [None, None])[1]))
            ms += [measure("read_bytes", "B", b.get("read_bytes"), a.get("read_bytes"), verdict=form not in ("count_in_database", "sample_in_database")),
                   measure("read_rows", "rows", b.get("read_rows"), a.get("read_rows"), verdict=False),
                   measure("duration_ms", "ms", b.get("duration_ms"), a.get("duration_ms"), verdict=form == "distinct_subquery")]
            if rule == "substring" and (r.get("insert") or {}).get("with_ms") is not None:
                ms.append(measure("insert_ms", "ms", r["insert"]["without_ms"], r["insert"]["with_ms"], verdict=False))
            held = {"count": r.get("statement_number") == r.get("variant_number") if form in ("capped", "distinct_subquery") else
                    (r.get("subset") if form == "sample_in_database" else None),
                    "substring": r.get("same_rows"), "keyset": r.get("same_rows")}.get(rule)
            same = sameness(SAME.get(rule, "same_rows"), held, basis=(r.get("summary") or "")[:120])
        return proof(source="sandbox", measures=[m for m in ms if m["before"] is not None or m["after"] is not None], same=same,
                     runtime={"engine": "postgres" if rule in ("substring", "keyset", "bulkwrite") else ""})
