"""The dbshape kind: the statement-shape rules (codecop/shapes/) as findings. The rules run inside the query pipeline's
bench, on the sandbox it loaded (counts beside a page, count(DISTINCT) and uniqExact, rows only counted or sampled by the
code, substring search, deep OFFSET paging and OFFSET walks, bulk and retention writes); this kind reads what they wrote
(`<out>/shapes.json`) and gives every plan its finding, proof and outcome in the shared contract (docs/kinds.md).
Nothing is measured here; a scan that did not run the bench leaves this kind empty.
"""

from __future__ import annotations

from ... import shapes
from ...shapes import capped as C
from ...shapes import reduce as R
from ...shapes import series as S
from .. import Kind, finding, measure, outcome, proof, register, sameness

GENERIC = {"sandbox_could_not_run": "sandbox_could_not_run", "good_practice": "good_practice"}
SKIP = ("other_engine_run", "bench_not_run")
TITLES = {
    "count": {"capped": "Exact count beside a page", "distinct_subquery": "count(DISTINCT) over a filtered set",
              "uniq": "Exact distinct count (uniqExact) on a dashboard", "count_in_database": "Rows fetched only to be counted",
              "sample_in_database": "Rows fetched only to be sampled",
              "distinct_in_database": "Rows fetched only to count their distinct values",
              "tally_in_database": "Rows fetched only to be counted or summed per key"},
    "substring": "Substring search without a trigram index",
    "fulltext": "Full-text search no index matches",
    "together": "Several reads of one table with one filter",
    "keyset": "OFFSET paging",
    "bulkwrite": "One unbatched bulk write",
    "capped": "A read the client cuts at its row cap",
    "series": "Independent statements in series",
    "tenancy": "Another account's rows",
}
SAME = {"count": "same_rows", "substring": "same_rows", "fulltext": "same_rows", "together": "same_rows", "keyset": "same_rows", "bulkwrite": "same_final_state",
        "capped": "same_rows"}


def low_value(o: dict, r: dict, rule: str, form: str = "", settings: dict | None = None) -> dict:
    """A verified shape fix whose saving per run is under `[blockers] negligible_saved_ms` (the one worth rule of every
    verified win, worth.py): a "Low value fix" (nothing_to_gain, negligible_gain), never Fixed. A bulk write's gain is
    the time row locks are held, and a count or sample moved into the database saves rows sent to the code: each judged
    by its own measure."""
    if o.get("state") != "fixed" or rule in ("bulkwrite", "together") or form in ("count_in_database", "sample_in_database") + R.FORMS:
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
    # its one correctness harm: a read the client cuts at its row cap, shown in the sandbox, the table's size stated
    harm_words = {"correctness": "correctness bugs: a read cut at a row cap (the client's or the code's LIMIT) used as the whole set"}
    rule_harm = {"tenancy": ("correctness bugs: another account's rows, shown with two accounts after the owner confirmed the rule", "bug")}
    reasons = {f"dbshape.{code}": (state, words) for code, (state, words, _step) in shapes.REASONS.items() if code not in GENERIC}
    measures = {"read_bytes": ("bytes read", "B"), "read_rows": ("rows read", "rows"), "duration_ms": ("server time", "ms"),
                "rows_sent": ("rows sent to the code", "rows"), "longest_statement_ms": ("longest single statement (row locks held)", "ms"),
                "wal_bytes": ("WAL written", "B"), "insert_ms": ("insert time of the sample rows", "ms"),
                "round_trips": ("round trips", "statements"),
                "rows_code_gets": ("rows the code gets, against the rows that match", "rows"),
                "rows_never_processed": ("rows a job's runs never process, against the fix's form", "rows"),
                "rows_other_account": ("rows of other accounts returned to one account's request", "rows"),
                "lookups_other_account": ("lookups that reached another account's row", "lookups")}

    def rules(self, ctx, sites):
        doc = shapes.load(ctx.out_dir) or {}
        out = []
        from .. import site_id
        capped: dict[str, list[dict]] = {}
        for p in doc.get("plans") or []:
            o = p.get("outcome") or {}
            if p.get("rule") == "capped":
                # one finding per table, its sites listed; a read the cap did not cut (or that did not run) says nothing
                if o.get("reason") in ("client_cap_needs_table_size", "code_limit_over_sandbox"):
                    # a job's or a sync's read is a finding of its own: rows it never processes, not a page cut short
                    job = ((p.get("variant") or {}).get("job") or {}).get("form") or ""
                    capped.setdefault(((p.get("tables") or [""])[0], job), []).append(p)
                continue
            if o.get("reason") in SKIP:
                continue
            key = p.get("site_id") or (site_id(self.name, "", "", f"tenancy:{p.get('column')}")
                                       if p.get("rule") == "tenancy" else
                                       site_id(self.name, p.get("file") or "", p.get("symbol") or "", f"{p.get('rule')}:{p.get('column') or ''}"))
            out.append({**{k: v for k, v in p.items() if k not in ("statement",)}, "id": f"{key}:{p.get('rule')}", "ask": False})
        for (table, job), ps in capped.items():
            ps.sort(key=lambda p: (-int(((p.get("result") or {}).get("rows_matching")) or 0), str(p.get("file")), int(p.get("line") or 0)))
            places = [{"file": p.get("file"), "line": p.get("line"), "symbol": p.get("symbol"), "site_id": p.get("site_id"),
                       **{k: (p.get("result") or {}).get(k) for k in ("rows_code_gets", "rows_matching")}} for p in ps]
            out.append({**{k: v for k, v in ps[0].items() if k not in ("statement",)}, "places": places, "ask": False,
                        "id": f"{site_id(self.name, '', table, 'capped' + (':' + job if job else ''))}:capped"})
        return out

    def verify(self, ctx, cands):
        found = []
        sizes = None
        for c in cands:
            try:
                o = c.get("outcome") or {}
                if c.get("rule") == "capped" or o.get("reason") == "aggregate_client_cap_cuts_answer":
                    if sizes is None:
                        from ..migration import _Sizes
                        sizes = _Sizes(ctx)
                    size = sizes.of((c.get("tables") or [""])[0])
                    if c.get("rule") == "capped":
                        c = {**c, "outcome": C.judged(o, int((c.get("variant") or {}).get("cap") or 0), size)}
                    elif size.get("known") and size.get("rows") is not None:
                        c = {**c, "outcome": {**o, "evidence": {**(o.get("evidence") or {}), "table_rows": int(size["rows"]),
                                                                "table_rows_from": size.get("from") or ""}}}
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
                     evidence={k: v for k, v in ev.items() if isinstance(v, (int, float, str, bool, list)) or v is None or k in ("good_practice", "proposal")},
                     next_step=o.get("next_step") or "")
        rule = c.get("rule") or ""
        form = ((c.get("variant") or {}).get("form")) or ""
        title = TITLES.get(rule)
        title = title.get(form, "Count") if isinstance(title, dict) else (title or rule)
        if rule == "substring":
            title = ("Substring search no index can serve" if c.get("form") == "not_like" else title) + f": {c.get('symbol')}"
        if rule in ("fulltext", "together"):
            title += f": {(c.get('tables') or [''])[0]}"
        if rule == "keyset" and c.get("walk"):
            title = "OFFSET walk over every page"
        if rule == "series":
            title += f": {c.get('symbol')}"
        if rule == "capped":
            title = f"A read {'its LIMIT' if form == 'code_limit' else 'the client'} cuts at {int((c.get('variant') or {}).get('cap') or 0):,} rows: {(c.get('tables') or [''])[0]}"
            job = ((c.get("variant") or {}).get("job") or {}).get("form")
            if job:
                title = (f"{'A sync pull' if job == 'cursor' else 'A scheduled job'} never reaches some rows (read cut at "
                         f"{int(c['variant'].get('cap') or 0):,}): {(c.get('tables') or [''])[0]}")
        if rule == "tenancy":
            title = (f"Tenancy rule to confirm: {c.get('column')} on {len(c.get('tables') or [])} table{'s' if len(c.get('tables') or []) != 1 else ''}"
                     if reason == "tenancy_rule_proposed" else f"{title}: {(c.get('tables') or [''])[0]}")
        p = self._proof(rule, form, r, ev)
        if rule == "capped" and p and c.get("engine"):
            p["runtime"] = {**(p.get("runtime") or {}), "engine": c["engine"]}      # a LIMIT in the code: SQLite too
        variant = c.get("variant") or {}
        fix = {"change": o.get("next_step") or "", "after": R.fix_words(variant, c.get("library") or "")} \
            if form in R.FORMS else {"change": o.get("next_step") or "", "after": C.fix_words(c.get("library") or "")} \
            if rule == "capped" and o.get("state") != "nothing_to_gain" else \
            {"change": o.get("next_step") or "", "after": S.fix_words(c.get("driver") or "")} if rule == "series" else \
            {"change": o.get("next_step") or "", "after": (f"{c.get('column')} added to the lookup and to the key ({', '.join((c.get('tenancy') or {}).get('key') or [])})"
                                                           if (c.get("tenancy") or {}).get("form") == "key" else f"{c.get('column')} added to the filter")} \
            if rule == "tenancy" and r and not r.get("skip") else None
        # a correctness bug only when the sandbox showed the cut and the table's stated size is above the cap
        cap, stated = int(ev.get("cap") or variant.get("cap") or 0), ev.get("table_rows")
        bug = o.get("state") == "blocked" and reason in ("client_cap_cuts_rows", "aggregate_client_cap_cuts_answer") \
            and isinstance(stated, int) and 0 < cap < stated
        # another account's rows, shown in the sandbox after the owner confirmed the rule
        bug = bug or (rule == "tenancy" and o.get("state") in ("fixed", "blocked") and int(r.get("rows_other") or 0) > 0)
        said = (r.get("summary") or shapes.REASONS.get(reason, ("", "", ""))[1]) \
            + (f"; the table holds {stated:,} rows ({ev.get('table_rows_from') or 'stated'})" if bug and rule != "tenancy" else
               f"; the table holds {stated:,} rows ({ev.get('table_rows_from') or 'stated'}): within the cap"
               if reason == "client_cap_table_within" and isinstance(stated, int) else "")
        if rule == "series":
            said = f"{(ev.get('good_practice') or {}).get('words')}; {ev.get('driver')}"
        if rule == "tenancy" and reason == "tenancy_rule_proposed":
            said = f"{ev.get('check')} {ev.get('why')}"
        f = finding(self.name, id=c["id"], title=title, site={"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol")},
                       outcome=oc, proof=p, harm="correctness" if bug else "speed", fix=fix,
                       severity="medium" if o.get("state") == "fixed" or bug else "low",
                       confidence="high" if p and p.get("source") == "sandbox" else "medium",
                       summary=(said
                                + (f"; {len(c['places'])} reads of this table" if rule == "capped" and len(c.get("places") or []) > 1 else ""))[:300],
                       extra={"rule": rule, "form": form or (c.get("tenancy") or {}).get("form") or "", "tables": c.get("tables") or [],
                              **({"column": c["column"]} if rule == "tenancy" and c.get("column") else {}),
                              **({"places": c["places"]} if c.get("places") else {}),
                              **({"variant_sql": (c.get("variant") or {}).get("sql")} if (c.get("variant") or {}).get("sql") else {})})
        if rule == "capped":
            f["tables"] = list(c.get("tables") or [])     # the size check asks about the table
        return f

    def _proof(self, rule: str, form: str, r: dict, ev: dict) -> dict | None:
        if rule == "series" and ev.get("round_trips"):
            # counted from the code, never run: the statements and their rows do not change
            n, m = ev["round_trips"]
            return proof(source="claimed", measures=[measure("round_trips", "statements", n, m, verdict=False)],
                         same=sameness("same_rows", None, basis="the same statements, sent together; not run"))
        if not r or r.get("skip"):
            return None
        if rule == "tenancy":
            # not a speed-up: rows of another account before, with the account column added after; the answer changes
            # on purpose, so the same-output check is the account's own rows, which must not change
            n = r.get("lookups")
            ms = [measure("rows_other_account", "rows", r.get("rows_other"), r.get("rows_other_after"), verdict=False),
                  measure("lookups_other_account", "lookups", r.get("lookups_other"), r.get("lookups_other_after", 0 if r.get("rows_other_after") == 0 else None),
                          of=n, verdict=False)]
            return proof(source="sandbox", measures=[m for m in ms if m["before"] is not None],
                         same=sameness("same_rows", r.get("same"), compared=r.get("same_compared"),
                                       basis="one account's own requests return the same rows with the account column added"),
                         runtime={"engine": r.get("engine") or ""},
                         schedule={"accounts": 2, "rows_per_account": n, "requests": "bound with another account's row or a shared name"})
        ms = []
        b, a = r.get("before") or {}, r.get("after") or {}
        if rule == "capped":
            # not a speed-up: the rows the code gets and the rows the fix gives it; the answer changes on purpose
            got, full = r.get("rows_code_gets"), r.get("rows_matching")
            j = r.get("job") or {}
            runs = [measure("rows_never_processed", "rows", j.get("never"), j.get("never_after"), better="lower", of=j.get("of"), verdict=False)] \
                if j and not j.get("skip") else []
            return proof(source="sandbox", measures=runs + [measure("rows_code_gets", "rows", got, full, better="higher", of=full, verdict=False)],
                         same=sameness("same_rows", None, basis=(r.get("summary") or "")[:120]), runtime={"engine": "postgres"})
        if rule == "bulkwrite":
            one, many = r.get("single") or {}, r.get("batched") or {}
            ms = [measure("longest_statement_ms", "ms", one.get("ms"), many.get("ms_longest")),
                  measure("wal_bytes", "B", one.get("wal_bytes"), many.get("wal_bytes"), verdict=False),
                  measure("duration_ms", "ms", one.get("ms"), many.get("ms_total"), verdict=False)]
            same = sameness("same_final_state", r.get("same_final_state"), basis=f"{r.get('matched')} of {r.get('table_rows')} rows matched")
        else:
            rows_only = form in ("count_in_database", "sample_in_database") + R.FORMS
            if rows_only:
                ms.append(measure("rows_sent", "rows", (ev.get("rows_sent") or [None, None])[0], (ev.get("rows_sent") or [None, None])[1]))
            ms += [measure("read_bytes", "B", b.get("read_bytes"), a.get("read_bytes"), verdict=not rows_only and rule != "together"),
                   measure("read_rows", "rows", b.get("read_rows"), a.get("read_rows"), verdict=False),
                   measure("duration_ms", "ms", b.get("duration_ms"), a.get("duration_ms"), verdict=form == "distinct_subquery")]
            if rule in ("substring", "fulltext") and (r.get("insert") or {}).get("with_ms") is not None:
                ms.append(measure("insert_ms", "ms", r["insert"]["without_ms"], r["insert"]["with_ms"], verdict=False))
            held = {"count": r.get("statement_number") == r.get("variant_number") if form in ("capped", "distinct_subquery") else
                    (r.get("subset") if form == "sample_in_database" else
                     # an aggregate: the code's reduction replayed on the rows the code gets, against the aggregate's rows
                     (r.get("same_code") if form in R.FORMS else None)),
                    "substring": r.get("same_rows"), "fulltext": r.get("same_rows"), "keyset": r.get("same_rows"),
                    "together": r.get("same_values")}.get(rule)
            if rule == "together" and r.get("round_trips"):
                ms.insert(0, measure("round_trips", "statements", r["round_trips"][0], r["round_trips"][1]))
            same = sameness(SAME.get(rule, "same_rows"), held, basis=(r.get("summary") or "")[:120])
        return proof(source="sandbox", measures=[m for m in ms if m["before"] is not None or m["after"] is not None], same=same,
                     runtime={"engine": "postgres" if rule in ("substring", "fulltext", "together", "keyset", "bulkwrite") else ""})
