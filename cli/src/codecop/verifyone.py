"""`codecop verify-one`: did a change fix one finding? The changed statement measured against the original, on the base data.

A hosted check of a change (a pull-request scan of the branch) runs it after the scan, with the base branch's last scan
copied to --base (its top-level JSON and each engine dir's) and the scan of the change in --out:

  1. the finding in the base scan: the statement as that scan ran it (baseline_sql, its parameter values) and its place;
  2. the changed statement: the change's call site in the same file and function (inventory.json), the one with the
     same id, else the one on the same tables whose text is nearest the original's;
  3. the change's new indexes on the statement's tables (its table definitions minus the base's); a change that alters
     a table's definition otherwise is not measured (the base schema would not be the change);
  4. one candidate, the changed statement with those indexes, measured on the base scan's tables in the warm sandbox as
     an ask is (assist_quick: rows and pages read, same rows with its tie and LIMIT rules, insert cost for an index),
     with no rule candidates and no yes/no form: only the change is judged;
  5. --out/verify.json: {verdict, why, evidence}. verdict: proven (same rows, reads less, inside the insert-cost rule),
     trade_off (reads less, costs inserts over the rule), rejected (other rows, reads more, or another state that is not
     a fix), failed (could not be judged; the statement and its tables' indexes as before: "reads the same: not a fix",
     not measured; or measured reading no less by the bench's rule).

The candidate is measured [verify] warmup_runs times set aside (default 1: the first measurement on a new sandbox is the
noisiest), then [verify] runs times (default 2), the insert side measured again each time
([assist] insert_cost_reuse = false). Fixed only when every measured run says Fixed; Fixed against a trade-off is a trade-off
(insert_cost_disputed); any other disagreement takes the first of rejected, failed, trade-off any run said.

Settings: [assist] and [verify] of the file CODECOP_CONFIG names (statement timeout, call seconds, start timeout, runs);
rule_candidates and the sandbox's idle stop are set here. No agent is asked and nothing is spent.
"""

from __future__ import annotations

import difflib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

import typer

from . import assist

SAME = "reads the same: not a fix"
VERDICTS = ("proven", "index", "trade_off", "rejected", "failed")


def _read(p: Path) -> dict:
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return {}


def _dirs(root: Path) -> list[Path]:
    """The out dirs of one scan: root, and root/<engine> for a scan that wrote one per engine."""
    out = [root] if (root / "findings.json").exists() else []
    if root.is_dir():
        out += sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".") and (d / "findings.json").exists())
    return out


def _key(fp: str) -> str:
    return str(fp or "").split("~", 1)[0].strip()


def base_finding(base: Path, fp: str, file: str, symbol: str) -> tuple[Path | None, dict | None, dict | None]:
    """(out dir, finding, call site) of the finding in the base scan: by its id or label, else by file and function."""
    key = _key(fp)
    for d in _dirs(base):
        doc, inv = _read(d / "findings.json"), _read(d / "inventory.json")
        sites = {s.get("id"): s for s in inv.get("call_sites") or [] if isinstance(s, dict)}
        fs = [f for f in doc.get("findings") or [] if isinstance(f, dict) and f.get("baseline_sql")]
        f = next((f for f in fs if key and key in (f.get("id"), f.get("finding"))), None)
        if f is None and file:
            at = [s["id"] for s in sites.values() if s.get("file") == file and (not symbol or s.get("symbol") == symbol)]
            f = next((f for f in fs if f.get("id") in at), None)
        if f is not None:
            return d, f, sites.get(f.get("id"))
    return None, None, None


def changed_site(ref_inv: dict, base_site: dict, file: str, symbol: str) -> tuple[dict | None, str]:
    """The change's call site for the base one: (site, why when none)."""
    sites = [s for s in ref_inv.get("call_sites") or [] if isinstance(s, dict) and s.get("file") == file
             and (not symbol or s.get("symbol") == symbol)]
    if not sites:
        return None, f"the change has no statement in {file}" + (f" ({symbol})" if symbol else "")
    same = next((s for s in sites if s.get("id") and s.get("id") == base_site.get("id")), None)
    if same is not None:
        return same, ""
    tables = {assist.short(t) for t in base_site.get("tables") or []}
    near = [s for s in sites if s.get("sql") and tables & {assist.short(t) for t in s.get("tables") or []}]
    if not near:
        return None, f"no statement in {file}" + (f" ({symbol})" if symbol else "") + " of the change reads the finding's tables"
    text = assist.norm_sql(base_site.get("sql") or "")
    return max(near, key=lambda s: difflib.SequenceMatcher(None, text, assist.norm_sql(s.get("sql") or "")).ratio()), ""


def _parts(defn: dict | None) -> tuple[list[str], list[str]]:
    """(index statements, the other statements) of a table definition, normalised."""
    from .engines.pg_ddl import split_statements, statement_kind
    idx, other = [], []
    for s in split_statements(str((defn or {}).get("create_sql") or "")):
        (idx if statement_kind(s) in ("index", "unique_index") else other).append(s.strip())
    return idx, other


def new_indexes(base_defs: dict, ref_defs: dict, tables: list[str]) -> tuple[list[str], list[str]]:
    """(the change's new index statements on these tables, the tables whose definition it changes otherwise)."""
    setup, altered = [], []
    for t in tables:
        b, r = base_defs.get(assist.short(t)), ref_defs.get(assist.short(t))
        if r is None:
            continue
        bi, bo = _parts(b)
        ri, ro = _parts(r)
        if [assist.norm_sql(x) for x in bo] != [assist.norm_sql(x) for x in ro]:
            altered.append(assist.short(t))
        seen = {assist.norm_sql(x) for x in bi}
        setup += [x for x in ri if assist.norm_sql(x) not in seen]
    return setup, altered


def _defs(d: Path) -> dict:
    return {assist.short(x["name"]): x for x in _read(d / "findings.json").get("table_definitions") or []
            if isinstance(x, dict) and x.get("name")}


def plan(base: Path, out: Path, fp: str, file: str = "", symbol: str = "") -> dict:
    """What to measure, or the verdict when nothing can be: {verdict, why, evidence} or {measure: {...}, evidence}."""
    def say(verdict: str, why: str, **ev) -> dict:
        return {"verdict": verdict, "why": why, "evidence": {"finding": fp, **ev}}
    if not _dirs(base):
        return say("failed", "no scan of the base branch to compare with on this runner (run a scan of the default branch)")
    d, f, site = base_finding(base, fp, file, symbol)
    if f is None:
        return say("failed", "the base scan did not run this finding's statement, so there is nothing to compare the change with")
    file = file or (site or {}).get("file") or ""
    symbol = symbol or (site or {}).get("symbol") or ""
    ref_dirs = _dirs(out)
    engine = _read(d / "findings.json").get("engine") or ""
    ref = next((x for x in ref_dirs if (_read(x / "findings.json").get("engine") or "") == engine), ref_dirs[0] if ref_dirs else None)
    if ref is None:
        return say("failed", "the scan of the change wrote no results")
    if not file:
        return say("failed", "the finding's place in the code is not known")
    ref_site, why = changed_site(_read(ref / "inventory.json"), site or {"id": f.get("id"), "tables": f.get("tables")}, file, symbol)
    if ref_site is None:
        return say("failed", why, file=file, symbol=symbol)
    changed = str(ref_site.get("sql") or "").strip()
    if not changed:
        return say("failed", "the changed statement could not be read from the code", file=file, symbol=symbol)
    tables = list(f.get("tables") or (site or {}).get("tables") or [])
    setup, altered = new_indexes(_defs(d), _defs(ref), tables)
    ev = {"file": file, "symbol": symbol, "base_sql": f["baseline_sql"], "changed_sql": changed, "setup": setup,
          "base_place": f"{(site or {}).get('file')}:{(site or {}).get('line')}", "changed_place": f"{ref_site.get('file')}:{ref_site.get('line')}"}
    if altered:
        return say("failed", f"the change alters the definition of {', '.join(altered)}: measuring it on the base tables would not be the change",
                   **ev)
    unchanged = assist.norm_sql(changed) in (assist.norm_sql((site or {}).get("sql") or ""), assist.norm_sql(f["baseline_sql"]))
    if unchanged and not setup:
        return say("failed", f"{SAME} (the statement and the indexes of its tables are as before)", **ev)
    # the statement unchanged with a new index: measured as the base scan ran it (its typed parameters)
    sql = f["baseline_sql"] if unchanged else changed
    return {"measure": {"dir": str(d), "at": f.get("finding") or f.get("id"), "tables": [assist.short(t) for t in tables],
                        "candidate": {"sql": sql, "setup": setup, "note": "the change"}}, "evidence": {"finding": fp, **ev}}


def judge(rec: dict | None) -> tuple[str, str]:
    """(verdict, why) from the ask record of the one candidate."""
    if not rec or rec.get("status") != "done":
        err = (rec or {}).get("error") or "the measurement did not finish"
        return "failed", str(err)[:300]
    v = rec.get("verdict") or {}
    state, reason = v.get("state") or "could_not_be_judged", v.get("reason") or ""
    c = next(iter(rec.get("candidates") or []), None) or {}
    detail = c.get("why") or ""
    ic = c.get("insert_cost") or {}
    if c.get("verdict") == "no_change":
        return "failed", f"reads no less than the original by the sandbox's rule: not a fix ({detail or 'no less read'})"[:500]
    if c.get("verdict") in ("rejected", "slower"):
        return "rejected", "; ".join(x for x in (f"the change {c.get('state')}", detail) if x)[:500]
    if state == "verified_better":
        same = "same rows" + (f" ({c['compared']})" if c.get("compared") else "")
        ins = f"inserts {ic['time_ratio']:.2g}x the time, inside the insert-cost rule" if ic.get("measured") and ic.get("time_ratio") else ""
        return "proven", "; ".join(x for x in (same, detail, ins) if x)[:500]
    if state == "index_to_add":
        # an index paid for in write time and storage (indexadd.py): "Index to add", never "Fixed"
        cost = v.get("cost") if isinstance(v.get("cost"), dict) else {}
        return "index", "; ".join(x for x in ("same rows", detail, cost.get("detail") or "", "an index to add: never counted as a fix") if x)[:500]
    if state == "trade_off":
        cost = v.get("cost") if isinstance(v.get("cost"), dict) else {}
        ins = cost.get("detail") or (f"inserts take {ic['time_ratio']:.2g}x the time" if ic.get("measured") and ic.get("time_ratio") else "")
        return "trade_off", "; ".join(x for x in ("same rows", detail, ins, "over or near the limit: not a win") if x)[:500]
    if state == "nothing_to_gain" and reason == "negligible_gain":
        # the shared rule (tradeoff.decide): a saving too small to matter is not a fix, whatever it costs
        return "rejected", f"too small to matter: {rec.get('verdict_detail') or 'the saving is under the one that matters'}"[:500]
    if state == "could_not_be_judged":
        why = rec.get("verdict_detail") or "; ".join(x for x in (c.get("state"), (ic.get("reason") or "").replace("_", " ")) if x)
        return "failed", str(why or reason.replace("_", " ") or "could not be judged")[:500]
    # needs another fix, nothing to gain, or a state not named here: never a fix
    return "rejected", "; ".join(x for x in (c.get("state") or reason.replace("_", " "), detail) if x)[:500]


def _config(tables: list[str]) -> Path:
    """CODECOP_CONFIG for the measurement: the given file with only the change measured, and a stop once it is."""
    import tomllib
    src = os.environ.get("CODECOP_CONFIG", "").strip()
    try:
        given = tomllib.loads(Path(src).read_text()) if src and Path(src).exists() else {}
    except (OSError, tomllib.TOMLDecodeError):
        given = {}
    given["assist"] = {**(given.get("assist") or {}), "rule_candidates": False, "insert_cost_reuse": False, "sandbox_idle_s": 0, "sandbox_warm": "on_demand",
                       "enabled": True, **({"sandbox_tables": tables} if tables else {})}
    fd, name = tempfile.mkstemp(prefix="codecop-verify-", suffix=".toml")
    with os.fdopen(fd, "w") as fh:
        fh.write(_toml(given))
    return Path(name)


def _toml(doc: dict) -> str:
    """Tables of plain values as TOML (what an [assist] config holds)."""
    lines, tables = [], []
    for k, v in doc.items():
        (tables if isinstance(v, dict) else lines).append((k, v))
    out = [f"{k} = {json.dumps(v)}" for k, v in lines]
    for k, v in tables:
        sub = [(a, b) for a, b in v.items() if not isinstance(b, dict)]
        out.append(f"\n[{k}]")
        out += [f"{a} = {'true' if b is True else 'false' if b is False else json.dumps(b)}" for a, b in sub]
        for a, b in v.items():
            if isinstance(b, dict):
                out.append(f"\n[{k}.{a}]")
                out += [f"{x} = {'true' if y is True else 'false' if y is False else json.dumps(y)}" for x, y in b.items()]
    return "\n".join(out) + "\n"


DEFAULTS = {"runs": 2, "warmup_runs": 1}      # [verify]: measured runs that must all agree; runs measured first and set aside
ORDER = ("rejected", "failed", "trade_off", "index", "proven")     # the runs disagree: the first of these any run said


def settings_of(config: dict | None) -> dict:
    """[verify] over DEFAULTS; a value that is not a whole number (at least 1 run, 0 warm-ups) keeps the default."""
    table = (config or {}).get("verify") or {}
    out = dict(DEFAULTS)
    for k, low in (("runs", 1), ("warmup_runs", 0)):
        v = table.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= low:
            out[k] = v
    return out


def measure(m: dict, n: int) -> list[dict | None]:
    """The one candidate measured n times through `codecop assist serve` on the base out dir (one sandbox load): the
    ask records in order."""
    import time
    from . import assist_serve
    d = Path(m["dir"])
    inbox = d / assist.DIR / assist_serve.INBOX
    inbox.mkdir(parents=True, exist_ok=True)
    ids, t0 = [], time.time()
    for i in range(n):
        ask_id = assist.new_id()
        p = inbox / f"{ask_id}.json"
        p.write_text(json.dumps({"id": ask_id, "kind": "check", "inputs": {"sql": "", "at": m["at"], "candidates": [m["candidate"]], "effort": "quick"}}))
        os.utime(p, (t0 + i, t0 + i))       # taken and measured in this order
        ids.append(ask_id)
    cfg = _config(m.get("tables") or [])
    old = os.environ.get("CODECOP_CONFIG")
    os.environ["CODECOP_CONFIG"] = str(cfg)
    try:
        assist_serve.serve(d)
    finally:
        if old is None:
            os.environ.pop("CODECOP_CONFIG", None)
        else:
            os.environ["CODECOP_CONFIG"] = old
        cfg.unlink(missing_ok=True)
    return [assist.load(d, a) for a in ids]


def combine(got: list[tuple[str, str]]) -> tuple[str, str, str]:
    """(verdict, why, reason) of the measured runs: Fixed only when every run says so. Fixed against a trade-off is the
    insert side disputed between runs (insert_cost_disputed): a trade-off, never a win."""
    verdicts = [v for v, _ in got]
    if len(set(verdicts)) == 1:
        return got[0][0], got[0][1], ""
    said = ", ".join(verdicts)
    if set(verdicts) == {"proven", "trade_off"}:
        why = next(w for v, w in got if v == "trade_off")
        return "trade_off", f"the insert cost is disputed: the measured runs said {said}, so not a win; {why}"[:500], "insert_cost_disputed"
    worst = next(v for v in ORDER if v in verdicts)
    why = next(w for v, w in got if v == worst)
    return worst, f"the measured runs disagree ({said}); {why}"[:500], "runs_disagree"


def _cand(rec: dict | None) -> dict:
    c = next(iter((rec or {}).get("candidates") or []), None) or {}
    return {k: c.get(k) for k in ("verdict", "state", "same_rows", "compared", "rows_read_ratio", "pages_ratio",
                                  "rows_read", "rows_returned", "insert_cost", "why") if k in c}


def run(base: Path, out: Path, fp: str, file: str = "", symbol: str = "") -> dict:
    p = plan(base, out, fp, file, symbol)
    if "measure" in p:
        cfg = settings_of(assist.config_of(None))
        recs = measure(p["measure"], cfg["warmup_runs"] + cfg["runs"])
        warm, measured = recs[:cfg["warmup_runs"]], recs[cfg["warmup_runs"]:]
        got = [judge(r) for r in measured]
        verdict, why, reason = combine(got)
        rec = measured[-1]
        # the label people read (a trade-off named by its cost, "Nothing to fix · too small to matter") and the cost, from
        # a run that said the combined verdict
        said = next((r for r, (v, _) in zip(measured, got) if v == verdict and ((r or {}).get("verdict") or {}).get("label")), None)
        sv = (said or {}).get("verdict") or {}
        p = {"verdict": verdict, "why": why, "evidence": {
            **p["evidence"], "basis": "sandbox", **({"reason": reason} if reason else {}),
            **({"label": sv["label"]} if sv.get("label") else {}), **({"cost": sv["cost"]} if isinstance(sv.get("cost"), dict) else {}),
            "runs": [{"ask_id": (r or {}).get("id"), "verdict": v, "state": (r or {}).get("verdict"), "candidate": _cand(r)}
                     for r, (v, _) in zip(measured, got)],
            "warmup": [{"ask_id": (r or {}).get("id"), "verdict": judge(r)[0], "set_aside": True} for r in warm],
            "baseline": ((rec or {}).get("evidence") or {}).get("baseline"), "candidate": _cand(rec),
            "database": {k: ((rec or {}).get("database") or {}).get(k) for k in ("engine", "version", "data_source", "scan_commit")},
            "sandbox": {k: (_read(Path(p["measure"]["dir"]) / assist.DIR / "sandbox.json")).get(k)
                        for k in ("tables_total", "saved_copy", "stopped_reason", "error")},
            "caveats": list((rec or {}).get("caveats") or [])[:6]}}
    doc = {"schema_version": 1, **p}
    (out / "verify.json").write_text(json.dumps(doc, indent=1, default=str))
    return doc


def register(app) -> None:
    @app.command("verify-one")
    def verify_one(base: Path = typer.Option(..., "--base", help="The base branch's last scan (its out dir's JSON)."),
                   out: Path = typer.Option(..., "--out", help="The scan of the change; verify.json is written here."),
                   finding: str = typer.Option(..., "--finding", help="The finding's id or fingerprint in the base scan."),
                   file: Optional[str] = typer.Option(None, "--file", help="The finding's file."),
                   symbol: Optional[str] = typer.Option(None, "--symbol", help="The finding's function.")) -> None:
        """Measure the change to one finding against the original on the base data: writes <out>/verify.json."""
        if not out.is_dir():
            print(f"CodeCop: no out dir {out}", file=sys.stderr)
            raise typer.Exit(2)
        doc = run(base.resolve(), out.resolve(), finding, file or "", symbol or "")
        print(f"verify-one: {doc['verdict']}: {doc['why']}", flush=True)
