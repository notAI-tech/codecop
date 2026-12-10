"""The rls kind: what row-level security policies cost the statements they guard (Supabase and any PostgreSQL project
with `CREATE POLICY` in its SQL). docs/kinds.md "The rls kind".

discover  every policy of the repository's SQL (discover/supabase_sql.py), with its table, command, roles and expressions.
rules     lint.py: auth calls evaluated per row (splinter 0003 auth_rls_initplan), repository functions without arguments
          evaluated per row, a policy subquery or the owner column with no index leading with its filter column; noticed
          only: per-row function calls with a column argument, several permissive policies (splinter 0006), duplicate
          indexes (splinter 0009).
verify    sandbox.py: per guarded table, its tables, types, functions and policies built in a throwaway PostgreSQL with
          generated rows at each size of `sizes`; the application's own reads of that table (the PostgREST statements
          discovery translated from supabase-js / supabase-py, run-time parts bound to the user's id or a value of one of
          the user's rows) run as an authenticated user, before and with the fix (the policy rewritten, or the index
          added). Fixed when every statement returns the same rows (hash) and the verdict measure drops beyond the spread
          of the runs at the largest size, and the time saved is over the "Low value fix" threshold; under it a Low value
          fix with the size from which it would matter (fitted on the sizes). The verdict measure is pages read (shared
          hit + read) for an index, time for a rewritten policy (the rows read stay the same: what goes is the function
          call per row). A table the application never reads through the client gets one modelled read: the list read
          PostgREST runs for `.from(t).select('*')`, capped at max_rows (said: `statements: modelled`).
"""

from __future__ import annotations

import re

from .. import Kind, finding, measure, negligible_ms, outcome, proof, register, sameness, site_id
from ...discover.supabase_sql import norm

DEFAULTS = {"sizes": [10000, 100000], "users": 100, "other_share": 0.1, "runs": 5, "max_tables": 30, "max_statements": 4,
            "max_tables_per_env": 12, "max_rows": 1000, "min_gain": 0.8, "pg_version": "17", "memory": "1g", "shared_buffers": "128MB",
            # the stage's sandbox time (0: no bound): past it no statement starts, and the fixes not measured at every size
            # are not run; and each statement run as the user is stopped past statement_timeout_s (0: none)
            "max_seconds": 1800, "statement_timeout_s": 60}
MEASURED = ("initplan", "function_initplan", "subquery_index", "owner_index")
TITLES = {"initplan": "Policy calls the auth function on every row", "function_initplan": "Policy calls a function on every row",
          "subquery_index": "Policy subquery reads a table with no index on its filter", "owner_index": "Policy filters on an unindexed column",
          "per_row_function": "Policy calls a function with a column argument per row",
          "recursion": "Policy reads the table it guards (infinite recursion)", "permissive": "Several permissive policies for one role and command",
          "duplicate_index": "Duplicate index"}


def settings_of(raw: dict | None) -> dict:
    st = dict(DEFAULTS)
    for k, v in (raw or {}).items():
        if k in st and v is not None:
            st[k] = v
    return st


@register
class Rls(Kind):
    name = "rls"
    label = "Row-level security"
    one = "row-level security policy"
    prefix = "RL"
    sameness = "same_rows"
    per_engine = False
    reasons = {
        "rls.no_gain": ("nothing_to_gain", "measured: the fix reads and takes no less (the policy is cheap here)"),
        "rls.no_statement": ("not_judged", "no statement of the application could be run against the table"),
        "rls.build_failed": ("not_judged", "the table, its functions or its policies could not be built from the repository's SQL"),
        "rls.per_row_function_flag_only": ("not_judged", "noticed: a function with a column argument runs per row (not measured)"),
        "rls.permissive_flag_only": ("not_judged", "noticed: several permissive policies are each evaluated per row (not measured)"),
        "rls.duplicate_index_flag_only": ("not_judged", "noticed: two identical indexes (not measured)"),
        "rls.over_cap": ("not_judged", "past max_tables: not built this run"),
        "rls.not_run": ("not_judged", "not run: the kind's sandbox time (max_seconds) ran out before it was measured at every size"),
        "rls.policy_not_built": ("not_judged", "this policy could not be created from the repository's SQL (a function or table it "
                                 "reads is defined nowhere); the table's other policies were measured"),
        "rls.table_unknown": ("not_judged", "no SQL file creates the table and no policy, function or statement names its columns"),
        "rls.modelled_flag_only": ("not_judged", "measured on the modelled list read only: the application never sends it here"),
        "rls.recursion": ("not_judged", "the policy reads its own table: PostgreSQL stops statements on it (infinite recursion)"),
    }
    measures = {"pages_read": ("pages read (shared hit + read)", "pages"), "rows_read": ("rows read", "rows"),
                "duration_ms": ("server time", "ms")}

    def discover(self, ctx):
        from ...discover import supabase_sql
        p = supabase_sql.load(ctx.root)
        out = []
        for (_t, _n), pol in sorted(p.policies.items()):
            f, _, ln = pol.defined_at.rpartition(":")
            out.append({"file": f, "line": int(ln or 0), "language": "sql", "symbol": pol.name, "text": pol.sql[:2000],
                        "id": site_id(self.name, f, pol.name, pol.table), "table": pol.table, "command": pol.command,
                        "roles": pol.roles, "rls_enabled": pol.table in p.rls})
        return out

    def rules(self, ctx, sites):
        from ...discover import supabase_sql
        from . import lint
        p = supabase_sql.load(ctx.root)

        def site_of(pol):
            f, _, ln = pol.defined_at.rpartition(":")
            return {"file": f, "line": int(ln or 0), "symbol": pol.name, "table": pol.table, "policy": pol.name, "command": pol.command}

        out = []
        seen_index: dict[str, dict] = {}
        for c in lint.rules(p, site_of):
            if c["rule"] in ("subquery_index", "owner_index"):
                key = c["fix"]["after"]
                if key in seen_index:          # one index fix serves every policy that asks for it: one finding
                    seen_index[key].setdefault("also_policies", []).append(c["policy"])
                    continue
                seen_index[key] = c
            c["id"] = site_id(self.name, c.get("file") or "", c.get("symbol") or "", f"{c['rule']}:{c.get('table')}:{(c.get('fix') or {}).get('after', '')}")
            c["ask"] = False
            out.append(c)
        return out

    def verify(self, ctx, cands):
        st = settings_of(ctx.settings)
        found = []
        measured = [c for c in cands if c["rule"] in MEASURED]
        later = [c for c in cands if c["rule"] == "recursion"]
        for c in cands:
            if c["rule"] not in MEASURED and c["rule"] != "recursion":
                found.append(self._noticed(c))
        self.recursion_seen: dict[str, str] = {}
        if not measured:
            return grouped(found + [self._recursion(c) for c in later])
        from ...discover import supabase_sql
        from .sandbox import with_inferred
        project, _inferred = with_inferred(supabase_sql.load(ctx.root), ctx.inventory or {})
        by_table: dict[str, list] = {}
        for c in measured:
            by_table.setdefault(norm(c["table"]), []).append(c)
        stmts = statements_by_table(ctx.inventory or {})
        # the tables the application reads most first: under the cap, those are the ones whose policies cost the most
        order = sorted(by_table, key=lambda t: (-len(stmts.get(t.split(".")[-1], [])), -len(by_table[t]), t))
        keep, over = order[: int(st["max_tables"])], order[int(st["max_tables"]):]
        for t in over:
            for c in by_table[t]:
                found.append(self._state(c, "not_judged", "rls.over_cap", source="claimed"))
        from ..transaction.sandbox import PgSandbox
        from ...engines.base import SandboxError
        sb = PgSandbox({"pg_version": st["pg_version"], "memory": st["memory"], "shared_buffers": st["shared_buffers"]}, log=ctx.say)
        try:
            sb.start()
        except (SandboxError, Exception) as e:      # noqa: BLE001
            ctx.say(f"rls: the sandbox could not start: {str(e)[:200]}")
            return grouped(found + [self._state(c, "not_judged", "sandbox_could_not_run", source="claimed") for t in keep for c in by_table[t]])
        import time
        deadline = time.monotonic() + float(st["max_seconds"]) if float(st["max_seconds"] or 0) > 0 else None
        try:
            limit = negligible_ms(ctx.root)
            for t in keep:
                if deadline is not None and time.monotonic() > deadline:
                    found += [self._not_run(c, st, []) for c in by_table[t]]
                    continue
                ctx.say(f"rls: {t}: {len(by_table[t])} fix(es) to measure")
                found += self._table(sb, project, t, by_table[t], stmts.get(t.split(".")[-1], []), st, limit, ctx, deadline)
        finally:
            sb.stop()
        late = sum(1 for f in found if f["outcome"]["reason"] == "rls.not_run")
        if late:
            ctx.say(f"rls: the sandbox time (max_seconds {float(st['max_seconds']):g} s) ran out: "
                    f"{sum(len(by_table[t]) for t in keep) - late} fix(es) reached before it, {late} not run")
        return grouped(found + [self._recursion(c) for c in later])

    def _recursion(self, c) -> dict:
        seen = self.recursion_seen.get(norm(c["table"]))
        ev = {"sandbox_error": seen} if seen else {}
        f = self._state(c, "not_judged", "rls.recursion", source="sandbox" if seen else "claimed", evidence=ev)
        f["harm"] = "correctness"
        f["severity"] = "high" if seen else "medium"
        f["summary"] = ("the policy's subquery reads " + c.get("table", "") + " itself; " +
                        (f"the sandbox stopped the application's statements with {seen}" if seen else "not run here"))[:300]
        return f

    # -- one table -------------------------------------------------------------------------------------------------
    def _table(self, sb, project, table, cands, app_stmts, st, limit, ctx, deadline=None) -> list[dict]:
        from . import sandbox as S
        if project.table(table) is None:
            return [self._state(c, "not_judged", "rls.table_unknown", source="claimed") for c in cands]
        extra = {m.group(1) + "." + m.group(2) for s in app_stmts[: int(st["max_statements"]) * 3]
                 # every schema-qualified name that is not a column's prefix: also a FROM list's later tables (a, b)
                 for m in re.finditer(r'"(\w+)"\."(\w+)"(?!\s*\.)', s["sql"])}
        plan = S.Plan(project, table, st, extra=extra)
        results = {id(c): [] for c in cands}       # per candidate: one entry per size
        notes: list[str] = []
        used_statements: dict[int, list] = {}
        modelled = False
        sizes = sorted(int(x) for x in st["sizes"])
        for size in sizes:
            env = S.Env(sb, plan, size, log=ctx.say, deadline=deadline, timeout_s=float(st["statement_timeout_s"] or 0))
            try:
                env.build()
            except S.OverTime:
                env.drop()
                break
            except Exception as e:      # noqa: BLE001
                ctx.say(f"rls: {table}: build failed: {str(e)[:200]}")
                env.drop()
                return [self._state(c, "not_judged", "rls.build_failed", source="claimed", evidence={"error": str(e)[:160]}) for c in cands]
            try:
                notes = env.notes
                good: dict[str, list] = {}
                timed_out: dict[str, int] = {}
                for kind in sorted({stmt_kind(c) for c in cands} - {""}):
                    bound = []
                    for s in app_stmts:
                        if s["statement"] != kind:
                            continue
                        sql = bind(s["sql"], env, table)
                        if sql:
                            bound.append({**s, "bound": sql})
                        if len(bound) >= int(st["max_statements"]):
                            break
                    if not bound and kind == "select":
                        modelled = True
                        bound = [{"file": "", "line": 0, "sql": "", "statement": "select", "modelled": True,
                                  "bound": f"SELECT {plan.sql_name(table)}.* FROM {plan.sql_name(table)} LIMIT {int(st['max_rows'])}"}]
                    good[kind] = []
                    for s in bound:
                        try:
                            env.measure(s["bound"], 1, compare_sql(s["bound"]))
                            good[kind].append(s)
                        except S.OverTime:
                            raise
                        except Exception as e:      # noqa: BLE001 -- a statement that does not run on the built tables
                            msg = str(e)
                            rec = re.search(r"infinite recursion detected in policy for relation \"(\w+)\"", msg)
                            if rec:
                                self.recursion_seen.setdefault(norm(rec.group(1)), "42P17 infinite recursion detected in policy")
                            if "statement timeout" in msg:
                                timed_out[kind] = timed_out.get(kind, 0) + 1
                            ctx.say(f"rls: {table}: statement {s.get('file')}:{s.get('line')} did not run: {msg[:120]}")
                for c in cands:
                    if c.get("policy") in env.left_out:
                        results[id(c)].append({"size": size, "rows": [], "error": "policy not built: " + env.left_out[c["policy"]]})
                        continue
                    mine = good.get(stmt_kind(c), [])
                    used_statements[id(c)] = mine
                    if not mine and timed_out.get(stmt_kind(c)):
                        results[id(c)].append({"size": size, "rows": [], "error": f"every statement ran past statement_timeout_s "
                                                                                  f"({float(st['statement_timeout_s']):g} s)"})
                        continue
                    results[id(c)].append(self._measure(env, c, mine, int(st["runs"]), size))
            except S.OverTime:
                ctx.say(f"rls: {table}: the sandbox time (max_seconds) ran out at {size:,} rows; "
                        "only what was measured at every size is judged")
                break
            finally:
                env.drop()
        out = []
        for c in cands:
            if len(results[id(c)]) < len(sizes):
                out.append(self._not_run(c, st, results[id(c)]))
                continue
            out.append(self._judge(c, results[id(c)], used_statements.get(id(c), []),
                                   modelled and stmt_kind(c) == "select", notes, st, limit))
        return out

    def _not_run(self, c, st, per_size) -> dict:
        ev = {"max_seconds": float(st["max_seconds"]), "time_bound": "reached",
              "measured_sizes": [r["size"] for r in per_size if r.get("rows") and not r.get("error")]}
        return self._state(c, "not_judged", "rls.not_run", source="claimed", evidence=ev)

    def _measure(self, env, c, stmts, runs, size) -> dict:
        from . import sandbox as S
        fix = list(c.get("fix_sql") or [])
        undo = []
        if c["fix"]["change"] == "add_index":
            fix = [re.sub(r"^CREATE INDEX ON", "CREATE INDEX codecop_rls_fix ON", fix[0])]
            undo = ["DROP INDEX IF EXISTS codecop_rls_fix"] if "." not in c.get("index_table", "") or c["index_table"].startswith("public.") \
                else [f'DROP INDEX IF EXISTS "{c["index_table"].split(".")[0]}".codecop_rls_fix']
        else:
            pol = next((p for p in env.plan.policies(c["table"]) if p.name == c["policy"]), None)
            undo = [f'DROP POLICY IF EXISTS "{c["policy"]}" ON {env.plan.sql_name(norm(c["table"]))}', pol.sql] if pol else []
        rows = []
        if not stmts:
            return {"size": size, "rows": [], "error": "no statement ran"}
        try:
            for s in stmts:
                before = env.measure(s["bound"], runs, compare_sql(s["bound"]))
                env.run_admin(fix)
                try:
                    after = env.measure(s["bound"], runs, compare_sql(s["bound"]))
                finally:
                    env.run_admin(undo)
                rows.append({"statement": s, "before": before, "after": after})
        except S.OverTime:
            raise
        except Exception as e:      # noqa: BLE001
            return {"size": size, "rows": rows, "error": str(e)[:200]}
        return {"size": size, "rows": rows, "table_rows": env.plan.rows(norm(c["table"]), size)}

    def _judge(self, c, per_size, stmts, modelled, notes, st, limit) -> dict:
        ok = [r for r in per_size if r.get("rows") and not r.get("error")]
        if not ok:
            err = next((r.get("error") for r in per_size if r.get("error")), "") or ""
            if err.startswith("policy not built"):
                return self._state(c, "not_judged", "rls.policy_not_built", source="claimed", evidence={"error": err[:160]})
            return self._state(c, "not_judged", "rls.no_statement" if "no statement" in err or not err else "sandbox_could_not_run",
                               source="claimed", evidence={"error": err[:160]})
        last = ok[-1]
        index = c["fix"]["change"] == "add_index"
        key = "pages" if index else "ms_median"
        # the statement the fix serves most, at the largest size
        best = max(last["rows"], key=lambda r: (_num(r["before"][key]) - _num(r["after"][key])))
        same = all(r["before"]["hash"] == r["after"]["hash"] for s in ok for r in s["rows"])
        b, a = best["before"], best["after"]
        if index:
            # an index reads fewer pages, or fewer rows on the same pages (the user's rows spread over the table)
            fewer_pages = a["pages"] < b["pages"] * float(st["min_gain"])
            fewer_rows = a["rows_read"] < b["rows_read"] * float(st["min_gain"])
            gained = (fewer_pages or fewer_rows) and a["ms_median"] <= max(b["ms"])
            if not fewer_pages and fewer_rows:
                key = "rows_read"
        else:
            gained = max(a["ms"]) < min(b["ms"]) and a["ms_median"] < b["ms_median"] * float(st["min_gain"])
        saved_ms = max(b["ms_median"] - a["ms_median"], 0.0)
        if key == "rows_read":
            best = max(last["rows"], key=lambda r: (_num(r["before"]["rows_read"]) - _num(r["after"]["rows_read"])))
            b, a = best["before"], best["after"]
        ms = [measure("pages_read" if index else "duration_ms", "pages" if index else "ms", b["pages"] if index else b["ms_median"],
                      a["pages"] if index else a["ms_median"],
                      spread_before=None if index else (min(b["ms"]), max(b["ms"])), spread_after=None if index else (min(a["ms"]), max(a["ms"])),
                      runs=len(b["ms"]), verdict=key != "rows_read"),
              measure("rows_read", "rows", b["rows_read"], a["rows_read"], verdict=key == "rows_read"),
              measure("duration_ms" if index else "pages_read", "ms" if index else "pages", b["ms_median"] if index else b["pages"],
                      a["ms_median"] if index else a["pages"], verdict=False,
                      spread_before=(min(b["ms"]), max(b["ms"])) if index else None, spread_after=(min(a["ms"]), max(a["ms"])) if index else None)]
        sizes = [s["size"] for s in ok]
        if key == "rows_read":
            ms = [ms[1], ms[0], ms[2]]
        pr = proof(source="sandbox", measures=ms,
                   same=sameness("same_rows", same, compared=sum(len(s["rows"]) for s in ok),
                                 differed=sum(1 for s in ok for r in s["rows"] if r["before"]["hash"] != r["after"]["hash"]),
                                 basis=f"{b['rows']} rows returned to the user, row hashes compared"[:120]),
                   runtime={"engine": "postgres", "version": "", "settings": {"role": "authenticated", "fsync": "off"}},
                   scale={"name": "guarded table rows", "unit": "rows", "points": [s.get("table_rows") or s["size"] for s in ok],
                          "at": last.get("table_rows") or last["size"]},
                   series=[{"name": "time saved", "x_unit": "rows", "y_unit": "ms",
                            "points": [[s.get("table_rows") or s["size"], round(max(_best(s, key)["before"]["ms_median"] - _best(s, key)["after"]["ms_median"], 0), 3)]
                                       for s in ok]}],
                   inputs={"family": "generated rows", "typical": f"{st['users']} users, one of them", "observed": ""})
        ev = {"statements": "modelled" if modelled else "extracted", "statement_count": len(stmts), "sizes": sizes,
              "pages": [b["pages"], a["pages"]], "rows_read": [b["rows_read"], a["rows_read"]],
              "ms": [round(b["ms_median"], 3), round(a["ms_median"], 3)]}
        if notes:
            ev["notes"] = "; ".join(notes)[:300]
            ev["inferred_tables"] = [n.split(":")[0] for n in notes if "no CREATE TABLE" in n]
            ev["left_out_policies"] = [n.split(" of ")[0][len("policy "):] for n in notes if n.startswith("policy ")][:20]
        if not same:
            return self._state(c, "blocked", "fix_results_differ", evidence=ev, pr=pr, best=best)
        if not gained:
            return self._state(c, "nothing_to_gain", "rls.no_gain", evidence=ev, pr=pr, best=best)
        if modelled:
            # a gain on the modelled list read only: the application never sends that statement, so it is no win
            return self._state(c, "not_judged", "rls.modelled_flag_only", evidence=ev, pr=pr, best=best)
        if saved_ms < limit:
            ev["worth"] = {"words": f"saves {saved_ms:.3f} ms per statement at {last.get('table_rows') or last['size']:,} rows",
                           "saved_ms": round(saved_ms, 4), "at_rows": last.get("table_rows") or last["size"], "table": c["table"]}
            ev["matters_from"] = matters_from(c["table"], ok, key, limit)
            return self._state(c, "nothing_to_gain", "negligible_gain", evidence=ev, pr=pr, best=best)
        return self._state(c, "fixed", "verified", evidence=ev, pr=pr, best=best)

    # -- findings --------------------------------------------------------------------------------------------------
    def _state(self, c, state, reason, *, source="sandbox", evidence=None, pr=None, best=None) -> dict:
        rule = c["rule"]
        title = TITLES.get(rule, rule) + f": {c.get('policy') or c.get('symbol')} on {c.get('table')}"
        if rule in ("subquery_index", "owner_index"):
            title = TITLES[rule] + f": {c.get('index_table')} ({', '.join(c.get('index_columns') or [])})"
        oc = outcome(self.name, state, reason, source=source, evidence=_clean(evidence or {}),
                     next_step={"fixed": "apply_the_fix", "blocked": "read_by_hand"}.get(state, ""))
        extra = {"rule": rule, "table": c.get("table"), "policy": c.get("policy"), "lint": c.get("lint") or "",
                 "command": c.get("command") or "", "calls": c.get("calls") or []}
        if c.get("also_policies"):
            extra["also_policies"] = c["also_policies"][:20]
        if best is not None and best["statement"].get("file"):
            extra["statement_site"] = {"file": best["statement"]["file"], "line": best["statement"].get("line")}
        sev = "high" if state == "fixed" and rule in ("owner_index", "subquery_index") else ("medium" if state == "fixed" else "low")
        return finding(self.name, id=c["id"], title=title[:200], site={"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol")},
                       outcome=oc, proof=pr, harm="speed", severity=sev, confidence="high" if pr else "medium",
                       summary=_summary(c, state, evidence or {})[:300], fix=c.get("fix"), extra=extra)

    def _noticed(self, c) -> dict:
        rule = c["rule"]
        ev = {k: c[k] for k in ("calls", "policies", "role", "command", "indexes", "lint") if c.get(k)}
        return self._state(c, "not_judged", f"rls.{rule}_flag_only", source="claimed", evidence=ev)


GROUPED = ("initplan", "function_initplan", "per_row_function")
RANK = {"fixed": 0, "blocked": 1, "nothing_to_gain": 2, "not_judged": 3}


def grouped(found: list[dict]) -> list[dict]:
    """One finding per rule and helper (the calls it wraps), every policy and table it was found on listed: the fix is
    the same edit each time, and one helper behind fifty policies is one thing to change. The finding carries the
    outcome of its most telling member (a measured win first, then a measured difference in results, then a measured
    no gain), and each member's outcome in `members`."""
    groups: dict[tuple, list[dict]] = {}
    out = []
    for f in found:
        if f.get("rule") in GROUPED and f.get("calls"):
            groups.setdefault((f["rule"], tuple(sorted({re.sub(r"^public\.", "", c.lower()) for c in f["calls"]}))), []).append(f)
        else:
            out.append(f)
    for (rule, calls), fs in groups.items():
        if len(fs) == 1:
            out.append(fs[0])
            continue

        def rank(f):
            o = f["outcome"]
            saved = ((o.get("evidence") or {}).get("ms") or [0, 0])
            # a gain seen on the modelled read only is not judged, but says more than a measured no gain
            r = 1.5 if o["reason"] == "rls.modelled_flag_only" else RANK.get(o["state"], 9)
            return (r, o["reason"] != "negligible_gain",-(saved[0] - saved[1]) if len(saved) == 2 else 0)
        fs.sort(key=rank)
        top = dict(fs[0])
        members = [{"table": m.get("table"), "policy": m.get("policy"),
                    "file": (m.get("site") or {}).get("file"), "line": (m.get("site") or {}).get("line"),
                    "state": m["outcome"]["state"], "reason": m["outcome"]["reason"],
                    "ms": ((m["outcome"].get("evidence") or {}).get("ms"))} for m in fs]
        oc = dict(top["outcome"])
        oc["evidence"] = {**(oc.get("evidence") or {}), "members": members[:200], "policies": len(fs),
                          "tables": len({m["table"] for m in members}),
                          "measured": sum(1 for m in members if m["state"] != "not_judged")}
        top["outcome"] = oc
        top["id"] = site_id("rls", "", "", f"{rule}:{','.join(calls)}")
        top["title"] = f"{TITLES.get(rule, rule)}: {', '.join(calls)[:80]} in {len(fs)} policies on {oc['evidence']['tables']} tables"[:200]
        top["policies"] = [f"{m['policy']} on {m['table']}" for m in members][:200]
        out.append(top)
    return out


def _summary(c, state, ev) -> str:
    r = c["rule"]
    if r in ("initplan", "function_initplan"):
        what = ", ".join(c.get("calls") or [])
        base = f"{what} evaluated for every row the policy checks; wrapped in (select ...) it runs once per statement"
    elif r in ("subquery_index", "owner_index"):
        base = f"no index leads with {', '.join(c.get('index_columns') or [])} on {c.get('index_table')}"
    elif r == "permissive":
        base = f"{len(c.get('policies') or [])} permissive policies for {c.get('role')} {c.get('command')}"
    elif r == "duplicate_index":
        base = "identical indexes: " + ", ".join(c.get("indexes") or [])
    else:
        base = ", ".join(c.get("calls") or []) + " called with a column per row"
    if ev.get("ms"):
        base += f"; measured {ev['ms'][0]} -> {ev['ms'][1]} ms, pages {ev['pages'][0]} -> {ev['pages'][1]}"
    return base


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def _best(s: dict, key: str) -> dict:
    return max(s["rows"], key=lambda r: (_num(r["before"][key]) - _num(r["after"][key])))


def _clean(ev: dict) -> dict:
    return {k: v for k, v in ev.items() if isinstance(v, (int, float, str, bool, list, dict)) or v is None}


def matters_from(table: str, ok: list[dict], key: str, limit: float) -> dict:
    """From which size the time saved reaches the threshold (mattersfrom.py's fit and words)."""
    from ... import mattersfrom as M
    pts = [(float(s.get("table_rows") or s["size"]), max(_best(s, key)["before"]["ms_median"] - _best(s, key)["after"]["ms_median"], 0.0)) for s in ok]
    at, now = pts[-1]
    out = {"state": "estimate", "table": table, "measured_at": int(at), "now_ms": round(now, 3), "target_ms": limit,
           "target": f"{limit:g} ms per run", "production": None}
    if now <= 0:
        out["state"] = "not_faster"
        return M._finish(out)
    g = M.fit(pts)
    if g is None:
        out["state"] = "one_size"
        return M._finish(out)
    out.update(basis="time saved", **g)
    return M._solve_into(out, now, limit, min(g["exponent"], 1.0) if g["exponent"] > M.CAP else g["exponent"], {})


# ---- the application's statements on a table ---------------------------------------------------------------------------

def stmt_kind(c: dict) -> str:
    """The statements a policy guards, by its command: SELECT (and ALL) policies the reads, UPDATE / DELETE the writes.
    An INSERT policy checks each written row once (WITH CHECK): not measured here."""
    cmd = (c.get("command") or "ALL").upper()
    if c["rule"] in ("subquery_index", "owner_index"):
        return "select" if cmd in ("ALL", "SELECT") else cmd.lower() if cmd in ("UPDATE", "DELETE") else ""
    return {"ALL": "select", "SELECT": "select", "UPDATE": "update", "DELETE": "delete"}.get(cmd, "")


def statements_by_table(inventory: dict) -> dict[str, list[dict]]:
    """Bare table name -> the reads the Supabase clients send for it (translated by discovery), fewest run-time parts first."""
    out: dict[str, list[dict]] = {}
    for s in inventory.get("call_sites") or []:
        orm = s.get("orm") or {}
        if orm.get("library") not in ("supabase", "supabase_py") or s.get("statement") not in ("select", "update", "delete") \
                or s.get("is_test"):
            continue
        sql = s.get("sql") or ""
        t = str(orm.get("model_or_table") or "").split(".")[-1].lower()
        out.setdefault(t, []).append({"file": s.get("file"), "line": s.get("line"), "sql": sql, "id": s.get("id"),
                                      "statement": s.get("statement")})
    for t in out:
        out[t].sort(key=lambda x: (x["sql"].count("«"), x["file"] or "", x["line"] or 0))
    return out


MARK = re.compile(r"«[^»]*»")
CMP = re.compile(r"((?:\"[^\"]+\"\.)*\"([^\"]+)\")\s*(=|<>|>=|<=|>|<|ilike|like|@>|<@|&&)\s*«[^»]*»", re.I)
ANY = re.compile(r"((?:\"[^\"]+\"\.)*\"([^\"]+)\")\s*=\s*ANY\s*\(\s*«[^»]*»\s*\)", re.I)


def bind(sql: str, env, table: str) -> str | None:
    """The statement with its run-time parts bound: a column compared with the user (or that holds users) gets the user's
    id, another column a value of one of the user's rows, LIMIT / OFFSET 20 / 0. None when a part stays unbound."""
    plan = env.plan
    owner = {c.lower() for cols in plan.owner_cols.values() for c in cols}

    def val(col: str, tab: str) -> str | None:
        low = col.lower()
        if low in owner or plan._fk_parent(norm(tab), col) == "auth.users":
            return env.uid
        return env.value_of(tab, col)

    def lit(v: str) -> str:
        return "'" + v.replace("'", "''") + "'"

    def table_of(qual: str) -> str:
        parts = [p.strip('"') for p in re.findall(r'"[^"]+"', qual)]
        if len(parts) >= 3:
            return f"{parts[0]}.{parts[1]}"
        if len(parts) == 2 and not re.search(r"_\d+$", parts[0]):
            return parts[0]
        if len(parts) == 2:
            return re.sub(r"_\d+$", "", parts[0])
        return table

    fail = []

    def cmp(m):
        v = val(m.group(2), table_of(m.group(1)))
        if v is None:
            fail.append(m.group(0))
            return m.group(0)
        if m.group(3).lower() in ("ilike", "like"):
            v = v.replace("%", "")
        return f"{m.group(1)} {m.group(3)} {lit(v)}"

    def anyf(m):
        v = val(m.group(2), table_of(m.group(1)))
        if v is None:
            fail.append(m.group(0))
            return m.group(0)
        return f"{m.group(1)} = ANY ({lit('{' + v + '}')})"

    out = ANY.sub(anyf, sql)
    out = CMP.sub(cmp, out)
    out = re.sub(r"\bLIMIT\s+«[^»]*»", "LIMIT 20", out)
    out = re.sub(r"\bOFFSET\s+«[^»]*»", "OFFSET 0", out)
    if fail or MARK.search(out):
        return None
    return out


def compare_sql(sql: str) -> str:
    """A write is compared by what it returns (its RETURNING rows, in a data-modifying WITH; rolled back).
    The statement whose rows are compared: without its LIMIT when it has no ORDER BY (any rows qualify for such a
    LIMIT, and two plans may pick different ones): the whole set the user sees is compared instead."""
    if re.match(r"\s*(UPDATE|DELETE|INSERT)\b", sql, re.I):
        return sql
    if re.search(r"\bLIMIT\b", sql) and not re.search(r"\bORDER\s+BY\b", sql):
        return re.sub(r"\s+LIMIT\s+\d+(?:\s+OFFSET\s+\d+)?\s*$", "", sql)
    return sql
