"""The migration kind: schema migrations that make readers or writers of a table wait while they run (PostgreSQL).
docs/kinds.md "The migration kind".

discover  every statement of the repository's migration files a rule names (sources.py, rules.py): counted, as sites.
rules     only the migrations of the change are judged: the files a pull request adds or changes (`--changed-since`, or
          `since = "<ref>"`), or the newest `latest` files of each directory (0 by default: a scan with no diff judges
          none). The history is never reported. A statement on a table the same file, or another file of the same
          change, creates is set aside.
verify    lab.py: the schema before the file, generated rows at two or more sizes, the file as written and as the safe
          form with sessions writing to and reading from the table, the catalog of both compared. judge.py: the verdict
          rests on the wait only, and on the table's real size when it is known.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .. import Kind, finding, measure, outcome, proof, register, sameness, site_id
from . import judge, rules as R, sources as S

DEFAULTS = {"sizes": [250_000, 1_000_000], "max_rows": 2_000_000, "runs": 3, "blocked_threshold_ms": 1000, "min_gain": 0.5,
            "since": "", "latest": 0, "max_files": 20, "parent_rows": 1000, "probes": 2, "think_ms": 5, "idle_s": 1.0,
            "batch_rows": 10_000, "statement_timeout_s": 900, "projection_max_factor": 1000, "pg_version": "17", "memory": "1g",
            "shared_buffers": "256MB"}
LANGUAGE = {"sql": "sql", "alembic": "python", "django": "python", "rails": "ruby"}
LAB_REASON = {"history": "migration.history_did_not_apply", "schema": "migration.table_not_found", "table": "migration.table_not_found",
              "rows": "migration.rows_not_generated", "apply": "migration.did_not_apply"}
NEXT = {"migration.no_safe_form": "plan it by hand: a new column, a backfill in batches, then a swap",
        "migration.tool_unknown": "find how this runner applies a statement outside its transaction, and move the statement to its own migration",
        "migration.safe_form_failed": "read why the safe form did not run",
        "migration.schema_not_compared": "compare the schema by hand",
        "fix_results_differ": "read how the two schemas differ",
        "no_gain_measured": "read what else in the file holds the lock"}


def settings_of(raw: dict | None) -> dict:
    st = dict(DEFAULTS)
    for k, v in (raw or {}).items():
        if k in st and v is not None:
            st[k] = v
    return st


def scope(root: Path, st: dict) -> tuple[set[str] | None, str]:
    """(the files of the change, where that came from). None: no change to read (a full scan)."""
    from ... import changed
    ref = (changed.ACTIVE or {}).get("ref") or str(st.get("since") or "")
    if not ref:
        return None, "no change to compare with"
    try:
        _base, files = changed.changed_lines(Path(root), ref)
    except changed.ChangedError as e:
        return set(), f"the change since {ref} could not be read: {e}"
    return set(files), f"changed since {ref}"


def _created(f: S.MigrationFile) -> set[str]:
    """The tables a file creates (a later rename carries it)."""
    made: set[str] = set()
    for st in f.statements:
        a = R.analyze(st.sql) if st.sql else {}
        if a.get("creates"):
            made.add(R.key(a["creates"]))
        elif a.get("renamed") and R.key(a["table"]) in made:
            made.add(R.key(a["renamed"]))
    return made


def plan_files(sets: list[S.MigrationSet], files: set[str] | None, st: dict) -> tuple[list[dict], dict]:
    """(one plan per migration file in scope, set-aside counts). A plan: {set, file, index, tables{key: {table, line,
    hits}}, unread, written, safe, needs_no_tx}."""
    aside: dict[str, int] = {}
    chosen = []
    for s in sets:
        latest = s.files[-int(st["latest"]):] if files is None and int(st["latest"]) > 0 else []
        chosen += [(s, i, f) for i, f in enumerate(s.files) if (files is not None and f.path in files) or f in latest]
    new_tables = set().union(*[_created(f) for _s, _i, f in chosen]) if chosen else set()
    plans = []
    for s, i, f in chosen:
        here = _created(f)
        tables: dict[str, dict] = {}
        steps: list[tuple[str, str]] = []
        needs_no_tx = False
        for stmt in f.statements:
            if not stmt.sql:
                continue
            a = R.analyze(stmt.sql, int(st["batch_rows"]))
            hits = a.get("hits") or []
            key = R.key(a["table"]) if a.get("table") else ""
            why = ("the table is created in the same migration" if key in here else
                   "the table is created in the same change" if key in new_tables else "")
            if hits and why:
                aside[why] = aside.get(why, 0) + len(hits)
                hits = []
            if not hits:
                steps.append(("tx", stmt.sql))
                continue
            t = tables.setdefault(key, {"table": a["table"], "line": stmt.line, "hits": []})
            for h in hits:
                t["hits"].append({**h, "line": stmt.line, "native": stmt.native})
                needs_no_tx = needs_no_tx or (h["no_tx"] and h["safe"] is not None)
            if a.get("safe") is not None:
                steps += a["safe"]
            else:       # a hit with no safe form by rule stays as written; the others of the statement are replaced
                steps += [x for h in hits for x in (h["safe"] or [("tx", h["sql"])])] if len(hits) > 1 else [("tx", stmt.sql)]
        unread = [st_ for st_ in f.statements if not st_.sql]
        if not tables and not unread:
            continue
        plans.append({"set": s, "file": f, "index": i, "tables": tables, "unread": unread,
                      "written": [x.sql for x in f.statements if x.sql],
                      "safe": steps if any(h["safe"] is not None for t in tables.values() for h in t["hits"]) else None,
                      "needs_no_tx": needs_no_tx})
    return plans, aside


def _cid(path: str, key: str, hits: list[dict]) -> str:
    return site_id("migration", path, key, "|".join(f"{h['rule']}:{h['sql']}" for h in hits))


@register
class Migration(Kind):
    name = "migration"
    label = "Migrations"
    one = "migration that locks a table"
    prefix = "MG"
    sameness = "same_schema"
    per_engine = False
    reasons = {
        "migration.wait_stays_short": ("nothing_to_gain", "measured: the wait stays short and does not grow into a problem with the table"),
        "migration.small_table": ("nothing_to_gain", "measured at the table's size: the wait is under the threshold"),
        "migration.size_not_known": ("not_judged", "measured: whether it is a problem depends on the table's size, which is not known"),
        "migration.larger_than_measured": ("not_judged", "the table is larger than the sandbox measured: the wait at its size is an estimate"),
        "migration.no_safe_form": ("blocked", "no safe form is written by rule for this change"),
        "migration.safe_form_failed": ("blocked", "the safe form did not run in the sandbox"),
        "migration.schema_not_compared": ("blocked", "the schema after the two forms could not be compared"),
        "migration.tool_unknown": ("blocked", "the safe form cannot run inside the runner's transaction, and how to turn that off "
                                              "for this runner is not known"),
        "migration.history_did_not_apply": ("not_judged", "an earlier migration did not apply in the sandbox"),
        "migration.table_not_found": ("not_judged", "the table is not in the schema before this migration"),
        "migration.rows_not_generated": ("not_judged", "rows could not be generated for the table"),
        "migration.did_not_apply": ("not_judged", "the migration did not apply on the generated rows"),
        "migration.not_readable": ("not_judged", "written as code that is not read as SQL"),
        "migration.other_engine": ("not_judged", "its database is not PostgreSQL"),
        "migration.over_cap": ("not_judged", "past max_files: not measured this run"),
    }
    measures = {"write_wait_ms": ("longest wait of a write while the migration runs", "ms"),
                "read_wait_ms": ("longest wait of a read while the migration runs", "ms"),
                "migration_ms": ("the migration's own time (longer with the safe form: shown, not judged)", "ms")}

    def discover(self, ctx):
        out = []
        for s in S.load(ctx.root):
            for f in s.files:
                for stmt in f.statements:
                    a = R.analyze(stmt.sql) if stmt.sql else {}
                    for h in a.get("hits") or []:
                        out.append({"file": f.path, "line": stmt.line, "language": LANGUAGE[f.source], "symbol": R.bare(h["table"]),
                                    "text": h["sql"][:2000], "rule": h["rule"], "table": R.bare(h["table"]), "tool": s.tool})
        return out

    def rules(self, ctx, sites):
        st = settings_of(ctx.settings)
        files, basis = scope(ctx.root, st)
        if files is None and int(st["latest"]) <= 0:
            self._save(ctx, {"scope": basis, "files_in_scope": 0, "candidates": 0, "history_statements": len(sites)})
            return []
        plans, aside = plan_files(S.load(ctx.root), files, st)
        cands = []
        for p in plans:
            f = p["file"]
            if p["unread"]:     # a file read only in part is not measured: the part not read could change what the rest does
                u = p["unread"][0]
                cands.append({"id": site_id(self.name, f.path, "", "unread:" + u.native), "file": f.path, "line": u.line, "symbol": "",
                              "table": "", "rules": [], "unread": u.unread, "tool": p["set"].tool, "ask": False})
                continue
            for key, t in p["tables"].items():
                cands.append({"id": _cid(f.path, key, t["hits"]), "file": f.path, "line": t["line"], "symbol": R.bare(t["table"]),
                              "table": R.bare(t["table"]), "rules": sorted({h["rule"] for h in t["hits"]}), "tool": p["set"].tool, "ask": False})
        self._save(ctx, {"scope": basis, "files_in_scope": len(plans), "candidates": len(cands), "set_aside": aside,
                         "history_statements": len(sites)})
        return cands

    def verify(self, ctx, cands):
        if not cands:
            return []
        st = settings_of(ctx.settings)
        files, _basis = scope(ctx.root, st)
        plans, _aside = plan_files(S.load(ctx.root), files, st)
        want = {c["id"] for c in cands}
        found, todo = [], []
        for p in plans:
            f = p["file"]
            if p["unread"]:
                u = p["unread"][0]
                cid = site_id(self.name, f.path, "", "unread:" + u.native)
                if cid in want:
                    found.append(self._plain(cid, f.path, u.line, "", "not_judged", "migration.not_readable",
                                             {"why": u.unread, "calls": len(p["unread"]), "tool": p["set"].tool,
                                              "tables_not_measured": sorted(R.bare(t["table"]) for t in p["tables"].values())}))
                continue
            p["tables"] = {k: t for k, t in p["tables"].items() if _cid(f.path, k, t["hits"]) in want}
            if not p["tables"]:
                continue
            if p["set"].engine != "postgres":
                found += [self._plain(_cid(f.path, k, t["hits"]), f.path, t["line"], t["table"], "not_judged", "migration.other_engine",
                                      {"engine": p["set"].engine}) for k, t in p["tables"].items()]
                continue
            todo.append(p)
        over = todo[int(st["max_files"]):]
        todo = todo[: int(st["max_files"])]
        for p in over:
            found += [self._plain(_cid(p["file"].path, k, t["hits"]), p["file"].path, t["line"], t["table"], "not_judged", "migration.over_cap", {})
                      for k, t in p["tables"].items()]
        if not todo:
            return found
        from ...engines.base import SandboxError
        from ..transaction.sandbox import PgSandbox
        from .lab import Lab
        sizes = _Sizes(ctx)
        sb = PgSandbox({"pg_version": st["pg_version"], "memory": st["memory"], "shared_buffers": st["shared_buffers"]}, log=ctx.say)
        try:
            sb.start()
        except (SandboxError, Exception) as e:      # noqa: BLE001
            ctx.say(f"migration: the sandbox could not start: {str(e)[:200]}")
            return found + [self._plain(_cid(p["file"].path, k, t["hits"]), p["file"].path, t["line"], t["table"], "not_judged",
                                        "sandbox_could_not_run", {"error": str(e)[:160]}) for p in todo for k, t in p["tables"].items()]
        try:
            lab = Lab(sb, st, log=ctx.say)
            for p in todo:
                ctx.say(f"migration: {p['file'].path}: {len(p['tables'])} table(s) to measure")
                found += self._file(ctx, lab, sb, p, st, sizes)
        finally:
            sb.stop()
        for f in found:         # the open question of a finding whose table nobody sized
            if ((f.get("outcome") or {}).get("evidence") or {}).get("assumed"):
                sizes.ask(f["site"].get("symbol") or "", f["id"])
        sizes.resolver.save(self.name)
        return found

    # -- one migration file -------------------------------------------------------------------------------------------
    def _job(self, ctx, p, st, sizes) -> tuple[dict | None, dict]:
        s, f = p["set"], p["file"]
        known = {k: sizes.of(R.bare(t["table"])) for k, t in p["tables"].items()}
        job = {"file": f.path, "history": [], "creates": [], "written": list(p["written"]), "safe": p["safe"], "wrap": f.wraps,
               "targets": {}, "parents": [], "refs": {}, "mentioned": "\n".join(p["written"])}
        for k, t in p["tables"].items():
            cap = int(st["max_rows"])
            if known[k].get("known"):
                top = max(min(int(known[k]["rows"]), cap), 1000)
                pts = [max(top // 4, 250), top]
            else:
                pts = sorted({min(int(x), cap) for x in st["sizes"]})
            job["targets"][k] = {"table": t["table"], "sizes": pts}
        for k, t in p["tables"].items():
            for h in t["hits"]:
                par = h.get("parent")
                if not par:
                    continue
                pk = R.key(par["table"])
                if pk not in job["targets"] and not any(x["table"] == par["table"] for x in job["parents"]):
                    job["parents"].append({"table": par["table"], "rows": int(st["parent_rows"])})
                for c in par["child_columns"]:
                    job["refs"].setdefault(k, {})[c] = pk if pk in job["targets"] else par["table"]
        if f.source == "sql":
            job["history"] = s.files[: p["index"]]
            return job, known
        # written as code: the schema before it is what the product builds from the repository's definitions
        from ...loopschema import postgres_definition
        inv = ctx.inventory or {}
        for name in [t["table"] for t in p["tables"].values()] + [x["table"] for x in job["parents"]]:
            d = postgres_definition(inv, R.bare(name))
            if not d:
                return None, {"table": R.bare(name)}
            job["creates"] += [x for x in d["create_sql"].split(";\n") if not re.match(r"\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", x, re.I)]
            cols = re.findall(r'^\s*"([^"]+)"', d["create_sql"], re.M)
            job["written"] = [S.bind_django_columns(x, cols) if R.key(name) in x.lower() else x for x in job["written"]]
            if job["safe"]:
                job["safe"] = [(x[0], S.bind_django_columns(x[1], cols) if R.key(name) in x[1].lower() else x[1], *x[2:]) for x in job["safe"]]
        for t in p["tables"].values():
            for h in t["hits"]:
                if h.get("added_column"):
                    job["creates"].append(f"ALTER TABLE {t['table']} DROP COLUMN IF EXISTS {R.ident(h['added_column'])}")
        return job, known

    def _file(self, ctx, lab, sb, p, st, sizes) -> list[dict]:
        from .lab import measure as lab_measure
        f = p["file"]
        job, known = self._job(ctx, p, st, sizes)
        if job is None:
            return [self._plain(_cid(f.path, k, t["hits"]), f.path, t["line"], t["table"], "not_judged", "migration.table_not_found",
                                {"table": known.get("table"), "why": "the repository's definitions hold no columns for it"})
                    for k, t in p["tables"].items()]
        res = lab_measure(lab, job)
        failed = next((r["error"] for lv in res["levels"] for r in lv["written"] if not r["ok"]), "")
        if failed and not res["error"]:     # it applied in the warm-up and not in a timed run: nothing is claimed from the rest
            res["error"] = {"code": "apply", "detail": failed}
        if res["error"]:
            e = res["error"]
            ctx.say(f"migration: {f.path}: {e['code']}: {e['detail'][:160]}")
            return [self._plain(_cid(f.path, k, t["hits"]), f.path, t["line"], t["table"], "not_judged",
                                LAB_REASON.get(e["code"], "sandbox_could_not_run"),
                                {k2: v for k2, v in e.items() if k2 != "code"} | {"step": e["code"], "earlier_files": len(job["history"])})
                    for k, t in p["tables"].items()]
        return [self._table(p, k, t, res, job, known[k], st, sb) for k, t in p["tables"].items()]

    def _table(self, p, key, t, res, job, size, st, sb) -> dict:
        s, f = p["set"], p["file"]
        table = R.bare(t["table"])
        points = []
        for lv in res["levels"]:
            w = [r for r in lv["written"] if r["ok"]]
            a = [r for r in lv["safe"] if r["ok"]]
            points.append({"rows": lv["rows"][key], "written": [r["tables"][key]["write_ms"] for r in w],
                           "safe": [r["tables"][key]["write_ms"] for r in a] if len(a) == len(lv["safe"]) else [],
                           "read": [r["tables"][key]["read_ms"] for r in w], "read_safe": [r["tables"][key]["read_ms"] for r in a],
                           "idle": max([r["tables"][key]["idle_ms"] for r in w + a] or [0.0]),
                           "migration": [r["migration_ms"] for r in w], "migration_safe": [r["migration_ms"] for r in a]})
        top = points[-1]
        med = judge._median
        hits = t["hits"]
        available = all(h["safe"] is not None for h in hits)
        ran = bool(job["safe"]) and all(lv["safe"] and all(r["ok"] for r in lv["safe"]) for lv in res["levels"])
        sames = [lv["same"] for lv in res["levels"] if lv.get("same")]
        held = None if not sames or any(x["held"] is None for x in sames) else all(x["held"] for x in sames)
        if any(x["held"] is False for x in sames):
            held = False
        tool_name, how = S.TOOLS[s.tool]
        needs_no_tx = f.wraps and any(h["no_tx"] for h in hits)
        mf = judge.estimate(table, points, float(st["blocked_threshold_ms"]), size, float(st["projection_max_factor"]))
        reads = med(top["read"]) >= max(0.25 * med(top["written"]), 3 * top["idle"], 20.0)
        who = "reads and writes" if reads else "writes"
        mf["words"] = judge.words(mf, who, len(job["targets"]))
        v = judge.verdict(points, mf, size, {"available": available, "ran": ran, "held": held, "needs_no_tx": needs_no_tx,
                                             "tool_known": how is not None}, st)
        state, reason = v["state"], v["reason"]
        b, a = med(top["written"]), (med(top["safe"]) if top["safe"] else None)
        ms = [measure("write_wait_ms", "ms", b, a, spread_before=(min(top["written"]), max(top["written"])),
                      spread_after=(min(top["safe"]), max(top["safe"])) if top["safe"] else None, runs=len(top["written"])),
              measure("read_wait_ms", "ms", med(top["read"]), med(top["read_safe"]) if top["read_safe"] else None, verdict=False),
              measure("migration_ms", "ms", med(top["migration"]), med(top["migration_safe"]) if top["migration_safe"] else None, verdict=False)]
        last = sames[-1] if sames else None
        applied = "one transaction per file" if f.wraps else "statement by statement"
        pr = proof(source="sandbox", measures=ms,
                   same=sameness("same_schema", held, compared=last["compared"], differed=last["differed"], basis=last["basis"],
                                 mode="exact") if last else None,
                   runtime={"engine": "postgres", "version": sb.version, "settings": {**sb.server_settings, "as written": applied}},
                   scale={"name": "table rows", "unit": "rows", "points": [x["rows"] for x in points], "at": top["rows"]},
                   schedule={"sessions": 2 * int(st["probes"]), "think_ms": st["think_ms"], "runs": int(st["runs"])},
                   series=[{"name": f"writes wait, {label}", "x_unit": "rows", "y_unit": "ms",
                            "points": [[x["rows"], round(med(x[k]), 1)] for x in points if x[k]]}
                           for k, label in (("written", "as written"), ("safe", "safe form")) if all(x[k] for x in points)],
                   inputs={"family": "generated rows; the earlier migrations replayed" if f.source == "sql" else
                                     "generated rows; the table as the repository defines it",
                           "typical": f"{top['rows']:,} rows" + (f" ({size['from']})" if size.get("known") else " (size not known)")},
                   sized_by={"key": "rows", "typical": size["rows"], "max": size["rows"], "judged_at": top["rows"], "source": "note",
                             "ref": size.get("ref") or ""} if size.get("source") == "note" else None)
        ev = {"table": table, "rules": sorted({h["rule"] for h in hits}), "tool": s.tool, "wraps": f.wraps, "wraps_basis": f.wraps_basis,
              "who": who, "threshold_ms": float(st["blocked_threshold_ms"]), "matters_from": mf,
              "points": [{"rows": x["rows"], "write_wait_ms": x["written"], "write_wait_safe_ms": x["safe"], "read_wait_ms": x["read"],
                          "idle_ms": x["idle"], "migration_ms": x["migration"], "migration_safe_ms": x["migration_safe"]} for x in points],
              "size_known": bool(size.get("known")), "earlier_files": len(job["history"])}
        if v["flag"]:
            ev.update(flag=v["flag"], ms_at_plausible=round(b, 1), assumed=not size.get("known"))
        elif state == "blocked":
            ev.update(flag="risk", ms_at_plausible=round(b, 1))
        if last and last.get("sample"):
            ev["schema_differs"] = last["sample"]
        probe_errors = sum(r["tables"][key]["probe_errors"] for lv in res["levels"] for r in lv["written"] + lv["safe"])
        if probe_errors:        # a statement of the sessions beside the migration failed (its wait is counted all the same)
            ev["probe_errors"] = probe_errors
        err = next((r["error"] for lv in res["levels"] for r in lv["safe"] if not r["ok"]), "")
        if err:
            ev["safe_form_error"] = err
        step = {"fixed": "apply_the_fix"}.get(state, "")
        if v["flag"] == "risk" and state == "not_judged":
            step = f"say how large {table} is in production: codecop learn expect {table} --rows <production rows>"
        elif state == "blocked":
            step = NEXT.get(reason, "read_by_hand")
        elif v["flag"]:
            step = f"measure at the table's size: raise [kinds.migration] max_rows past {int(size['rows']):,}"
        rule_words = R.RULE_WORDS[hits[0]["rule"]] + (f" and {len(hits) - 1} more" if len(hits) > 1 else "")
        summary = mf["words"]
        if a is not None:
            summary += (f". Safe form: {'about ' if a >= 1 else ''}{judge.ms_words(a)}; the migration itself takes "
                        f"{judge.ms_words(med(top['migration_safe']))} instead of {judge.ms_words(med(top['migration']))} (shown, not judged)")
        sev = "high" if state in ("fixed", "blocked") else "medium" if b >= float(st["blocked_threshold_ms"]) else "low"
        return finding(self.name, id=_cid(f.path, key, hits), title=f"Migration makes {who} to {table} wait: {rule_words}"[:200],
                       site={"file": f.path, "line": t["line"], "symbol": table},
                       outcome=outcome(self.name, state, reason, evidence=ev, next_step=step), proof=pr, harm="speed", severity=sev,
                       confidence="high" if state in ("fixed", "blocked", "nothing_to_gain") else "medium", summary=summary[:300],
                       fix=self._fix(s, f, hits, how, tool_name) if available else None,
                       extra={"scenario": hits[0]["rule"]})

    @staticmethod
    def _fix(s, f, hits, how, tool_name) -> dict:
        before = "\n".join(h["native"] or h["sql"] + ";" for h in hits)
        lines: list[str] = []
        for h in hits:
            index = h["rule"] in ("index", "unique_index")
            if index and f.source == "alembic" and h["native"]:
                lines += ["with op.get_context().autocommit_block():", "    " + re.sub(r"\)\s*$", ", postgresql_concurrently=True)", h["native"])]
            elif index and f.source == "django" and h["native"].startswith(("migrations.AddIndex(", "AddIndex(")):
                lines += ["atomic = False    # on the Migration, in its own migration file",
                          h["native"].replace("migrations.AddIndex(", "AddIndexConcurrently(", 1).replace("AddIndex(", "AddIndexConcurrently(", 1)]
            elif index and f.source == "rails" and h["native"]:
                lines += ["disable_ddl_transaction!    # in its own migration", h["native"].rstrip(")") + ", algorithm: :concurrently"
                          + (")" if h["native"].rstrip().endswith(")") else "")]
            else:
                if h["no_tx"] and f.wraps:
                    lines.append(f"-- {tool_name}: {how}" if how else
                                 "-- this cannot run inside a transaction; how this runner turns its transaction off is not known")
                elif f.wraps and any(x[0] == "auto" for x in h["safe"]):
                    lines.append("-- each VALIDATE in a later migration file than the ADD, so the ADD's lock is released first")
                lines += R.fix_lines(h)
        return {"change": "safe_migration", "before": before, "after": "\n".join(lines)}

    def _plain(self, cid, path, line, table, state, reason, evidence) -> dict:
        table = R.bare(table) if table else ""
        words = self.reasons.get(reason, ("", reason.replace("_", " ")))[1]
        return finding(self.name, id=cid, title=(f"Migration on {table}: not measured" if table else "Migration: not measured")[:200],
                       site={"file": path, "line": line, "symbol": table},
                       outcome=outcome(self.name, state, reason, source="claimed", evidence={k: v for k, v in evidence.items() if v not in (None, "")}),
                       severity="low", confidence="low",
                       summary=(words + (f": {evidence.get('detail') or evidence.get('why') or evidence.get('error')}"
                                         if evidence.get("detail") or evidence.get("why") or evidence.get("error") else ""))[:300])

    @staticmethod
    def _save(ctx, doc) -> None:
        try:
            p = Path(ctx.out_dir) / "kinds" / "migration-rules.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc, indent=1))
        except OSError:
            pass


class _Sizes:
    """A table's real size where somebody read or gave it: a person's answer, the real catalog, a profile row a person gave."""

    def __init__(self, ctx):
        from ... import expected
        from ..resultset.measure import Facts
        self.facts = Facts(Path(ctx.out_dir), ctx.inventory)
        try:
            from ...heat import config_of
            cfg = config_of(ctx.root)
        except Exception:       # noqa: BLE001
            cfg = {}
        self.resolver = expected.Resolver(ctx.root, ctx.out_dir, cfg)

    def of(self, table: str) -> dict:
        t = table.lower()
        got = self.resolver.resolve("rows", [f"table:{table}"], ask=False)
        if got.get("source") != "note" and t != table:
            got = self.resolver.resolve("rows", [f"table:{t}"], ask=False)
        if got.get("source") == "note":
            return {"rows": int(got["typical"]), "known": True, "from": "given by you", "source": "note", "ref": got.get("ref") or ""}
        if t in self.facts.catalog:
            return {"rows": int(self.facts.catalog[t]), "known": True, "from": "real catalog", "source": "catalog"}
        if t in self.facts.profile:
            n, how = self.facts.profile[t]
            return {"rows": int(n), "known": how == "user", "from": "given by you" if how == "user" else "profile estimate", "source": "profile"}
        return {"rows": None, "known": False, "from": "", "source": ""}

    def ask(self, table: str, finding_id: str) -> None:
        got = self.resolver.resolve("rows", [f"table:{table}"])
        q = self.resolver.questions.get(got.get("question") or "")
        if q is not None:
            q["why_code"] = "from what size the migration is a problem depends on the table's production size, which nobody gave"
            self.resolver.depends(got, finding_id)


__all__ = ["Migration", "plan_files", "scope", "settings_of"]
