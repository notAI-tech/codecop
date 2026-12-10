"""The scale kind: code that works at today's size and fails past a size the sandbox reaches ("Fails at scale").

  bindlimit.py   an id list sent with one bound value per id, built from a read with no limit (or the batch a function
                 writes): where it is, which driver sends it; the ceilings are rules/bindlimits.toml
  measure.py     the sandbox: PostgreSQL (and Neon's HTTP proxy), the driver at the repository's version, CodeCop's own
                 program (runners/) as written and in the fixed forms

A finding states the size where the statement breaks, measured through the driver: refused at ceiling - k + 1 ids (k: the
statement's other values), the fixed form (one array parameter, or the read folded in as a subquery) returning the same
rows below it and running past it. It never claims the application has reached that size. Its harm is "Fails at scale":
counted apart from fixes and from correctness bugs.

Rule `longrun` (longrun.py, limits.py, harness.py): a loop over a growing set inside one transaction, under a time limit
the code or its deployment states. Measured in the transaction kind's PostgreSQL sandbox: the loop's statements per item
at a few sizes (time per item, with the sandbox's round trip), an interruption at half a run (what is kept), and the
same work committed every `checkpoint_every` items (what is kept then). The size at which the stated limit is crossed
is an estimate from the measured time per item, at the sandbox's round trip and at an assumed one. Chunked commits
change what readers see and what a failure undoes: a trade-off, never a fix; the finding stays "Problem found, no fix
yet". A faster form that keeps the one transaction (bulk writes) is the loop kind's proof.
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import Kind, finding, handoff_text, measure as kmeasure, outcome, proof, register, sameness
from . import bindlimit, measure as M

RULE = "bind_ceiling"
LONGRUN = "longrun"
LONGRUN_SETTINGS = {
    "pg_version": "17", "memory": "512m", "shared_buffers": "64MB", "max_connections": 20, "deadlock_timeout": "1s",
    "sizes": [200, 800, 2000],              # items per measured run (one transaction each)
    "seed_rows": 2000,                      # rows generated in every table the loop reads or writes
    "checkpoint_every": 250,                # items per commit of the checkpointed form (the trade-off shown)
    "assumed_extra_round_trip_ms": 1.0,     # added per statement for the second estimate (a database further away)
    "max_seconds": 240,                     # sandbox time for all long-run units of one scan
    "max_unit_seconds": 60,                 # the longest one measured run of a unit may take
}
FIX_WORDS = {"array": "one array parameter", "subquery": "the read folded in as a subquery"}


def fix_text(site: dict, form: str) -> str:
    lib, lst = site.get("library"), site.get("list_code") or "ids"
    col = ""
    if lib == "drizzle":
        col = (bindlimit._args(site.get("in_code") or "", (site.get("in_code") or "").find("(") + 1) or ["col"])[0]
        if form == "array":
            return f"sql`${{{col}}} = ANY(${{sql.param({lst})}})`"
        return f"inArray({col}, <the read>.select({{ id: <table>.id }}) ...)  // the same read as a subquery: no id list is sent"
    if lib == "sqlalchemy":
        col = (site.get("in_code") or "").split(".in_(")[0].split(".not_in(")[0]
        if form == "array":
            return f"{col} == any_(bindparam(None, list({lst}), type_=ARRAY({col}.type)))"
        return f"{col}.in_(<the read's select of ids>)  # a subquery: no id list is sent"
    if lib == "tortoise":
        query = ((site.get("origin") or {}).get("query") or "<the read>")
        field = ((site.get("in_code") or "").split("__in")[0].split("(")[-1].split(",")[-1].strip() or "field")
        return f"{field}__in=Subquery({query}.values(\"id\"))  # from tortoise.expressions import Subquery"
    return FIX_WORDS.get(form, form)


@register
class Scale(Kind):
    name = "scale"
    label = "Scale cliffs"
    one = "statement that fails past a size"
    prefix = "SZ"
    harm_is_bug = False
    fails_at_scale = True
    items_per_call = 10
    harm_words = {"correctness": "fails at scale: refused past a size the sandbox reached (the finding states it)"}
    rule_harm = {RULE: ("fails at scale: an id list past the driver's bind-parameter limit", "scale"),
                 LONGRUN: ("fails at scale: crosses its stated time limit and keeps nothing", "scale")}
    reasons = {
        "scale.fails_at_scale": ("blocked", "fails at scale: the stated limit is crossed at a size estimated from the measured "
                                            "time per item, and an interruption keeps nothing"),
        "scale.bounded": ("nothing_to_gain", "a row cap the code states keeps the run under its limit (measured time per item)"),
        "scale.not_replayable": ("not_judged", "the loop's statements could not be run in the sandbox"),
        "scale.not_run": ("not_judged", "not run: over the scan's sandbox time for this kind (max_seconds)"),
        "scale.refused_fixed_same_rows": ("fixed", "refused past the driver's bind-parameter limit; the fixed form returned the same rows below "
                                                   "it and ran past it"),
        "scale.not_refused": ("nothing_to_gain", "the driver took the list past the table's limit: no failure at the sizes measured"),
        "scale.fix_failed": ("blocked", "refused past the driver's limit; no fixed form ran with the same rows"),
        "scale.runtime_not_available": ("not_judged", "the driver could not be installed where it was scanned"),
    }
    measures = {"rows_past_limit": ("rows returned with one id past the limit", "rows"),
                "bound_values": ("values bound in the statement", ""),
                "items_kept": ("items kept after an interruption", "count"), "work_redone": ("work the next run redoes", "%"),
                "ms_per_item": ("time per item", "ms"),
                "items_at_limit": ("items at which the stated limit is crossed (estimate)", "items")}

    def cfg(self, ctx) -> dict:
        """The long-run rule's settings (`[kinds.scale]`)."""
        return {**LONGRUN_SETTINGS, **(ctx.settings or {})}

    def discover(self, ctx):
        st = M.settings_of(ctx.settings)
        return bindlimit.sites(ctx.root, ctx.by_lang, log=ctx.say)[: int(st["max_sites"])]

    def rules(self, ctx, sites):
        aside: dict[str, int] = {}
        groups: dict[tuple, dict] = {}

        def drop(why):
            aside[why] = aside.get(why, 0) + 1

        for s in sites:
            o = s.get("origin") or {}
            drow = bindlimit.row(s.get("driver") or "")
            if s.get("is_test") or s.get("role") == "test":
                drop("test code")
            elif o.get("aside"):
                drop(f"the list is {o['aside'].split(' (')[0]}" if not o["aside"].startswith("the rows") else "the list holds the rows of one parent row")
            elif drow is None:
                drop("the driver is not known (" + (", ".join(s.get("adapters") or []) or s.get("library") or "?") + ")")
            elif not int(drow.get("ceiling") or 0):
                drop(f"{drow['words']} binds on the client: no ceiling")
            elif not drow.get("program"):
                drop(f"{drow['words']}: no program confirms its ceiling yet")
            else:
                key = (s["file"], s.get("symbol"), o.get("line"), drow["id"])
                g = groups.get(key)
                if g is None:
                    groups[key] = {**{k: s.get(k) for k in ("id", "file", "line", "symbol", "language", "library", "in_code", "list_code",
                                                              "origin", "others", "role", "origins", "adapters")},
                                   "driver": drow["id"], "lines": [s["line"]], "ask": False}
                else:
                    g["lines"].append(s["line"])
                    g["others"] = max(int(g.get("others") or 0), int(s.get("others") or 0))
        cands = list(groups.values())
        try:
            p = Path(ctx.out_dir) / "kinds" / "scale-rules.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"sites": len(sites), "candidates": len(cands), "set_aside": aside}, indent=1))
        except OSError:
            pass
        from .longrun import units
        return cands + units(ctx.root, ctx.inventory or {}, self.cfg(ctx))

    def verify(self, ctx, cands):
        from .harness import verify_all
        long = verify_all(self, ctx, [c for c in cands if c.get("rule") == LONGRUN])
        cands = [c for c in cands if c.get("rule") != LONGRUN]
        if not cands:
            return long
        return long + self._verify_bind(ctx, cands)

    def _verify_bind(self, ctx, cands):
        st = M.settings_of(ctx.settings)
        rows = {r["id"]: r for r in bindlimit.table()}
        sb = M.Sandbox(st, neon=any("neon" in c["driver"] for c in cands), log=ctx.say)
        me = M.Measurer(st, Path(ctx.root), sb, log=ctx.say)
        out = []
        try:
            for c in cands:
                try:
                    out.append(self._finding(c, rows[c["driver"]], me.run(rows[c["driver"]], int(c.get("others") or 0))))
                except Exception as e:      # noqa: BLE001 -- one site must not lose the others
                    ctx.say(f"scale {c.get('file')}:{c.get('line')}: could not be measured ({type(e).__name__}: {str(e)[:120]})")
                    o = outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"error": type(e).__name__[:80]})
                    out.append(finding(self.name, id=c["id"], title=self._title(c, rows[c["driver"]], None), site=self._site(c), outcome=o,
                                       severity="low", confidence="low", extra={"rule": RULE}))
        finally:
            sb.stop()
        return out

    @staticmethod
    def _site(c):
        return {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}

    @staticmethod
    def _what(c) -> str:
        o = c.get("origin") or {}
        if o.get("kind") == "write_batch":
            return f"the ids of the batch it writes ({o.get('param')})"
        return f"every id the read at line {o.get('line')} returns"

    def _title(self, c, drow, n_fail) -> str:
        at = f"Fails at {n_fail:,} ids" if n_fail else f"Fails past {int(drow['ceiling']):,} bound values"
        return f"{at}: {self._what(c)}, one bound value each ({drow['words']})"[:200]

    def _finding(self, c, drow, m) -> dict:
        k = int(c.get("others") or 0)
        info = {"driver": drow["id"], "words": drow["words"], "ceiling": int(drow["ceiling"]), "other_values": k, "lines": c.get("lines"),
                "list": c.get("list_code"), "statement": c.get("in_code"), "source": c.get("origin"), "table_measured": drow.get("measured"),
                **({"adapters": c["adapters"]} if c.get("adapters") and len(c["adapters"]) > 1 else {})}
        extra = {"rule": RULE, "scale": info}
        if m.get("error"):
            reason = "scale.runtime_not_available" if m["error"] == "runtime" else "sandbox_could_not_run"
            o = outcome(self.name, "not_judged", reason, evidence={"detail": str(m.get("detail") or "")[:300]})
            return finding(self.name, id=c["id"], title=self._title(c, drow, None), site=self._site(c), outcome=o, severity="low",
                           confidence="low", summary=str(m.get("detail") or "")[:300], extra=extra)
        res = {(r.get("g"), r.get("form")): r for r in m["results"]}
        sizes = m["sizes"]
        n_ok, n_fail = m["n_ok"], m["n_fail"]
        before_ok = res.get((1, "as_written")) or {}
        before_fail = res.get((2, "as_written")) or {}
        fixes = [f for f in drow.get("fixes") or [] if f]
        fix = fixes[0] if fixes else "subquery"
        other = fixes[1] if len(fixes) > 1 else ""
        versions = m.get("versions") or {}
        lib_words = ", ".join(f"{p} {v}" for p, v in versions.items() if v)
        runtime = {"engine": "PostgreSQL", "version": m.get("engine_version") or "",
                   "settings": {"driver": lib_words or drow["words"], "installed": ", ".join(m.get("specs") or []),
                                **({"through": "Neon's open-source HTTP proxy (local)"} if "neon" in drow["id"] else {})}}
        info.update({"measured": {"n_ok": n_ok, "n_fail": n_fail, "sizes": sizes, "seconds": m.get("seconds")},
                     "error": (before_fail.get("error") or "")[:200], "versions": versions})
        scale = {"name": "ids in the list", "unit": "ids", "points": sizes, "at": n_fail}
        if not before_ok.get("ok") or "ok" not in before_fail:
            # the read or the statement below the limit did not run: nothing is claimed
            why = next((r.get("error") for r in m["results"] if not r.get("ok") and r.get("error")), "") or "no result"
            o = outcome(self.name, "not_judged", "sandbox_could_not_run", evidence={"detail": str(why)[:300], "at": n_ok})
            return finding(self.name, id=c["id"], title=self._title(c, drow, None), site=self._site(c), outcome=o, severity="low",
                           confidence="low", summary=f"The run below the limit did not complete: {why}"[:300], extra=extra)
        if before_fail.get("ok"):
            o = outcome(self.name, "nothing_to_gain", "scale.not_refused",
                        evidence={"as_written": {str(n): (res.get((i + 1, "as_written")) or {}).get("ok") for i, n in enumerate(sizes)}})
            pr = proof(source="sandbox", measures=[], runtime=runtime, scale=scale, level="replay")
            return finding(self.name, id=c["id"], title=f"Not refused at {n_fail:,} ids: {self._what(c)} ({drow['words']})"[:200],
                           site=self._site(c), outcome=o, proof=pr, severity="low", confidence="medium",
                           summary=f"{lib_words or drow['words']} took {n_fail:,} ids with {k} other values here: no failure at the "
                                   "sizes measured.", extra=extra)
        # the fixed form: the same rows as the IN form below the limit, the same rows as the other fixed form past it
        same_below = (res.get((1, fix)) or {}).get("hash") == before_ok.get("hash") and before_ok.get("hash")
        past = [res.get((g, fix)) or {} for g in range(2, len(sizes) + 1)]
        ran_past = all(r.get("ok") and r.get("rows") == sizes[g] for g, r in enumerate(past, start=1))
        agree_past = all((res.get((g, other)) or {}).get("hash") in (None, r.get("hash")) for g, r in enumerate(past, start=2)) if other else True
        held = bool(same_below and ran_past and agree_past)
        same = sameness("same_rows", held, compared=len(sizes), differed=0 if held else None, mode="exact",
                        basis=f"{fix}: the IN form's {n_ok:,} rows below the limit; {' and '.join(f'{x:,}' for x in sizes[1:])} past it"
                              + (f", as the {other} form" if other else ""))
        ms = [kmeasure("rows_past_limit", "rows", 0, past[0].get("rows") if past and past[0].get("ok") else None, better="higher", of=n_fail),
              kmeasure("bound_values", "", n_fail + k, 1 + k if fix == "array" else k + 1, verdict=False)]
        pr = proof(source="sandbox", measures=ms, same=same, runtime=runtime, scale=scale, level="replay",
                   inputs={"family": f"generated tables: two tenants whose read returns {n_ok:,} and {n_fail:,} ids"
                                     + (f", a third {sizes[2]:,}" if len(sizes) > 2 else ""),
                           "typical": f"{k} other value{'s' if k != 1 else ''} in the statement, read from the code"})
        fixd = {"change": f"bind_list_as_{fix}", "before": str(c.get("in_code") or "")[:600], "after": fix_text(c, fix)}
        err = (before_fail.get("error") or "").rsplit(">: ", 1)[-1][:160]     # the driver's own words, not the wrapper's
        summary = (f"{drow['words']} refused the statement at {n_fail:,} ids ({n_fail + k:,} bound values: \"{err}\"); it ran at {n_ok:,}. "
                   f"{FIX_WORDS[fix].capitalize()} returned the same rows. Whether the data reaches {n_fail:,} rows is not known.")
        if not held:
            o = outcome(self.name, "blocked", "scale.fix_failed", evidence={"refused_at": n_fail, "error": err,
                                                                          "fix": {str(sizes[g - 1]): (res.get((g, fix)) or {}).get("error") or
                                                                                  (res.get((g, fix)) or {}).get("rows") for g in range(1, len(sizes) + 1)}})
            return finding(self.name, id=c["id"], title=self._title(c, drow, n_fail), site=self._site(c), outcome=o, proof=pr, harm="correctness",
                           severity="medium", confidence="high", summary=summary[:300], fix=fixd, extra=extra)
        o = outcome(self.name, "fixed", "scale.refused_fixed_same_rows",
                    evidence={"refused_at": n_fail, "ran_at": n_ok, "error": err, "other_values": k, "fix": fix,
                              "assumed": "the size the data reaches is not known"})
        return finding(self.name, id=c["id"], title=self._title(c, drow, n_fail), site=self._site(c), outcome=o, proof=pr, harm="correctness",
                       severity="medium", confidence="high", summary=summary[:300], fix=fixd, extra=extra)

    def handoff(self, f):
        text = handoff_text(f)
        sc = f.get("scale") or {}
        src = sc.get("source") or {}
        add = [f"List: {sc.get('list')} (from line {src.get('line')}: {str(src.get('code') or '')[:160]})",
               f"Other values in the statement: {sc.get('other_values')}; lines with the same list: {sc.get('lines')}"]
        if sc.get("adapters"):
            add.append(f"The repository imports several drivers ({', '.join(sc['adapters'])}): measured on {sc.get('words')}")
        lines = text.split("\n")
        return "\n".join(lines[:3] + add + lines[3:])


__all__ = ["Scale"]
