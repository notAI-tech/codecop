"""Agent assist: CodeCop answers a coding agent while it writes (docs/mcp.md, "Assist").

One stored object, the ask. Every question an agent asks (`check_query`, `plan_query`) becomes an ask record written to
`<out>/assist/asks/ask_<id>.json` in the form `schemas/ask.schema.json` describes, so the hosted side can upload it
unchanged. MCP (`codecop mcp`), the CLI (`codecop check`, `codecop plan`, `codecop asks`) and later the console and
the management API are views of that one record.

Two levels in this slice:

  instant  parse, the repository's schema (tables and columns exist), the shapes the existing rules name (filters no
           index serves, a sort no index serves, OFFSET paging, every column read), the table facts, and the state the
           last scan gave the same statement. No sandbox run; the verdict is never better than "could not be judged"
           unless the last scan measured it, and then it says so.
  quick    measured on the warm sandbox (assist_sandbox.py, assist_quick.py): the statement, the caller's candidates
           and the rule candidates (the stored variants of the last scan, the index advisor, the yes/no form where the
           calling code only tests the answer), each with the same-rows check and, for an index, its insert cost. The
           verdict is the product's (blockers.candidate_outcome): a candidate that was not measured or returns other
           rows is never called better.

What an agent is told: the verdict first, the statement to use, evidence as ratios and rows read (never sandbox
milliseconds), caveats (generated data), the ask id. No row value of any table reaches an agent.

Settings: `[assist]` in codecop.toml (DEFAULTS); every limit is one.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DIR = "assist"
ASKS = "asks"

EFFORTS = ("instant", "quick", "auto")
WRITERS = ("caller", "codecop")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "default_effort": "auto",          # what a call gets when it names none: instant, quick or auto
    "max_effort": "quick",             # the highest level a call may reach (this slice builds instant and quick)
    "wait_s": 20,                      # how long a call blocks for the quick result when it names no wait_s
    "wait_s_max": 60,                  # the longest any call may block
    "max_candidates": 6,               # candidates measured in one ask (the caller's first, then the scan's, then rules)
    # whether the rule candidates are measured too (the last scan's stored variants, the index advisor's indexes, the
    # yes/no form); false: only the caller's candidates (a check of one given change)
    "rule_candidates": True,
    "max_sql_chars": 20_000,           # a statement longer than this is refused
    "runs": 0,                         # timed runs per statement at quick; 0: the last scan's bench setting
    # rows of an index's insert-cost measurement (each side, each round); 0: the last scan's bench setting (200,000 by
    # default: about 10 to 50 s an index on a laptop, once per index and table while the sandbox is warm). Measured on
    # one service: at 20,000 rows two indexes the scan called near the limit came out inside it, so fewer rows would
    # call a trade-off better; the scan's size is the default
    "insert_rows": 0,
    "insert_rounds": 0,                # rounds of that measurement; 0: the last scan's bench setting
    "insert_cost_reuse": True,         # an index's insert side measured once per keeper; false: again for every ask (verify-one)
    "resources": False,                # CPU and memory runs at quick (they can take a win away; they cost seconds)
    "statement_timeout_s": 30,         # one statement in the sandbox at quick
    "call_seconds": 120,               # sandbox time one ask may use; the candidates after it are not run, and said
    # agent spend (plan_query with writer = codecop): estimates, shown as such
    "plan_writer": "caller",           # who writes plan_query's candidates by default: caller | codecop
    "codecop_writer_allowed": True,    # whether a call may select writer = codecop at all
    "writer_model": "sonnet",          # the model CodeCop's writer uses
    "max_call_usd": 1.0,               # agent spend of one call, at most (estimate)
    "session_budget_usd": 5.0,         # agent spend of one MCP session, at most (estimate)
    "writer_est_usd": 0.15,            # the estimate shown before a writer call (replaced by the ledger once it has runs)
    # the warm sandbox (assist_sandbox.py)
    "sandbox_warm": "on_demand",       # on_demand (a quick ask or `codecop sandbox up` starts it) | off (instant only)
    "sandbox_idle_s": 1800,            # idle time before the container is removed
    "sandbox_start_timeout_s": 600,    # a sandbox not warm by then is stopped and said
    "sandbox_poll_s": 0.2,             # how often the keeper looks for asks, and a caller for their result
    "sandbox_tables": "all",           # "all": every table the last scan loaded; or a list of table names
    "keep_days": 90,                   # ask records older than this are removed when the asks are listed
    "small_table_rows": 1000,          # below this many rows, no column statistics are given
    # a real database (assist_realdb.py): off unless a connection is opted in under [assist.real_db]
    "real_statement_timeout_s": 5,
    "real_lock_timeout_s": 2,
    "real_row_cap": 10_000,
}

# The product's states (blockers.py STATES) as an ask says them
STATE_WORDS = {"verified_better": "Verified better", "index_to_add": "Index to add", "trade_off": "Trade-off", "nothing_to_gain": "Nothing to gain",
               "needs_another_fix": "Needs another fix", "could_not_be_judged": "Could not be judged"}
FROM_OUTCOME = {"fixed": "verified_better", "blocked": "needs_another_fix", "nothing_to_gain": "nothing_to_gain",
                "not_judged": "could_not_be_judged"}
TRADE_OFF_REASONS = ("fix_costs_inserts", "insert_cost_near_limit", "fix_costs_memory", "fix_costs_cpu", "resource_cost_near_limit")
RULES = ("Rules: nothing is better unless the sandbox verified it (same rows, reads less); a trade-off is not a win; "
         "sandbox figures are ratios on generated data, never production time or size; an estimate is not a saving.")


# ---- settings ---------------------------------------------------------------------------------------------------------

def config_of(root: Path | None) -> dict:
    """codecop.toml of the repository with the file CODECOP_CONFIG names laid over it (as cli.load_config does)."""
    out: dict = {}
    if root is not None:
        from . import formerly
        path = formerly.repo_config(Path(root))
        if path.exists():
            try:
                out = tomllib.loads(path.read_text())
            except (OSError, tomllib.TOMLDecodeError):
                out = {}
    extra = os.environ.get("CODECOP_CONFIG", "").strip()
    if extra and Path(extra).exists():
        for k, v in tomllib.loads(Path(extra).read_text()).items():
            out[k] = {**out[k], **v} if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def settings_of(config: dict | None) -> dict:
    """[assist] over DEFAULTS; a value of the wrong type is ignored (the default stays). `real_db` is kept as given."""
    table = (config or {}).get("assist") or {}
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        v = table.get(key)
        if v is None:
            continue
        if isinstance(default, bool):
            if isinstance(v, bool):
                out[key] = v
        elif isinstance(default, (int, float)) and not isinstance(default, bool):
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                out[key] = type(default)(v) if not (isinstance(default, int) and isinstance(v, float)) else v
        elif isinstance(default, str):
            if isinstance(v, (str, list)):
                out[key] = v
    if out["default_effort"] not in EFFORTS:
        out["default_effort"] = DEFAULTS["default_effort"]
    if out["plan_writer"] not in WRITERS:
        out["plan_writer"] = DEFAULTS["plan_writer"]
    out["real_db"] = dict(table.get("real_db") or {}) if isinstance(table.get("real_db"), dict) else {}
    return out


# ---- the ask record ---------------------------------------------------------------------------------------------------

def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id() -> str:
    return "ask_" + secrets.token_hex(6)


ID_RE = re.compile(r"^ask_[0-9a-f]{12}$")


def asks_dir(out: Path) -> Path:
    return Path(out) / DIR / ASKS


def path_of(out: Path, ask_id: str) -> Path:
    if not ID_RE.match(str(ask_id or "")):
        raise ValueError(f"not an ask id: {ask_id!r} (ask_ followed by 12 hex characters)")
    return asks_dir(out) / f"{ask_id}.json"


def save(out: Path, rec: dict) -> dict:
    """Write the record atomically (a reader never sees half of it)."""
    rec["updated_at"] = now()
    p = path_of(out, rec["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, indent=1, ensure_ascii=False, default=str))
    os.replace(tmp, p)
    return rec


def load(out: Path, ask_id: str) -> dict | None:
    try:
        return json.loads(path_of(out, ask_id).read_text())
    except (OSError, ValueError):
        return None


def cancel_path(out: Path, ask_id: str) -> Path:
    return path_of(out, ask_id).with_suffix(".cancel")


def cancel(out: Path, ask_id: str) -> dict | None:
    """Ask the keeper to stop an ask: a queued one is never started, a running one stops before its next candidate."""
    rec = load(out, ask_id)
    if rec is None:
        return None
    if rec.get("status") in ("queued", "running"):
        cancel_path(out, ask_id).write_text(now())
        if rec.get("status") == "queued":
            rec["status"] = "cancelled"
            rec["finished_at"] = now()
            save(out, rec)
    return rec


def cancelled(out: Path, ask_id: str) -> bool:
    return cancel_path(out, ask_id).exists()


def list_asks(out: Path, *, limit: int = 20, kind: str = "", status: str = "", session: str = "",
              keep_days: float | None = None) -> list[dict]:
    """The asks of this out dir, newest first (records older than keep_days are removed here)."""
    d = asks_dir(out)
    if not d.is_dir():
        return []
    rows = []
    cut = time.time() - float(keep_days) * 86400 if keep_days else None
    for p in d.glob("ask_*.json"):
        try:
            st = p.stat()
        except OSError:
            continue
        if cut is not None and st.st_mtime < cut:
            for q in (p, p.with_suffix(".cancel")):
                try:
                    q.unlink()
                except OSError:
                    pass
            continue
        rows.append((st.st_mtime, p))
    rows.sort(reverse=True)
    out_rows = []
    for _, p in rows:
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if (kind and rec.get("kind") != kind) or (status and rec.get("status") != status) or (session and rec.get("session") != session):
            continue
        out_rows.append(rec)
        if len(out_rows) >= limit:
            break
    return out_rows


def wait_for(out: Path, ask_id: str, wait_s: float, poll_s: float = 0.2, until=("done", "failed", "cancelled")) -> dict | None:
    """The record once its status is final, or as it is when wait_s has passed."""
    end = time.monotonic() + max(float(wait_s), 0.0)
    rec = load(out, ask_id)
    while rec is not None and rec.get("status") not in until and time.monotonic() < end:
        time.sleep(max(min(poll_s, end - time.monotonic()), 0.01))
        rec = load(out, ask_id)
    return rec


def verdict_of(outcome: dict | None, level: str) -> dict:
    """The product's outcome (blockers.py) as an ask's verdict: state, reason, words, and whether it is a trade-off."""
    o = outcome or {}
    state = FROM_OUTCOME.get(o.get("state") or "", "could_not_be_judged")
    reason = o.get("reason") or ""
    if state == "needs_another_fix" and (reason in TRADE_OFF_REASONS or (o.get("evidence") or {}).get("trade_off")):
        state = "trade_off"
    from . import indexadd
    if state == "verified_better" and indexadd.is_index(o):
        # the scan listed it apart (indexadd.mark): an index to add, paid for in write time, never "Verified better"
        from . import tradeoff
        cost = tradeoff.cost_of_outcome(o)
        return {"state": "index_to_add", "words": STATE_WORDS["index_to_add"], "reason": reason, "level": level,
                "label": tradeoff.index_label(cost), **({"cost": cost} if cost else {})}
    return {"state": state, "words": STATE_WORDS[state], "reason": reason, "level": level}


# ---- the out dir as the assist reads it ---------------------------------------------------------------------------------

def norm_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", (sql or "").strip().rstrip(";")).strip().lower()


def short(name: str) -> str:
    return (name or "").split(".")[-1].strip('`"').lower()


class Context:
    """What the assist needs from one out dir: the stage files (agentfacts.Stage), the table definitions and profile the
    sandbox is built from, what the last bench loaded, and the stored findings by statement. Re-read when a file changes."""

    def __init__(self, out_dir: Path, repo: Path | None = None):
        from . import agentfacts
        self.out = Path(out_dir)
        self.repo = Path(repo) if repo else None
        self.stage = agentfacts.Stage(self.out, self.repo)
        self._stamp = None
        self.refresh()

    def _read(self, name: str) -> Any:
        try:
            return json.loads((self.out / name).read_text())
        except (OSError, ValueError):
            return None

    def refresh(self) -> None:
        self.stage.refresh()
        stamp = []
        for name in ("findings.json", "bench.json"):
            try:
                stamp.append((self.out / name).stat().st_mtime_ns)
            except OSError:
                stamp.append(0)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        fd = self._read("findings.json") or {}
        self.engine = fd.get("engine") or self.stage.engine or ""
        self.engine_version = str(fd.get("engine_version") or "")
        self.definitions = {short(d["name"]): d for d in fd.get("table_definitions") or [] if isinstance(d, dict) and d.get("name")}
        self.profile = [t for t in fd.get("profile") or [] if isinstance(t, dict)]
        self.sandbox_tables = {short(t["name"]): t for t in fd.get("sandbox_tables") or [] if isinstance(t, dict) and t.get("name")}
        self.data_label = (fd.get("data") or {}).get("label") or ""
        self.limits = list(fd.get("limits") or [])
        self.findings = [f for f in fd.get("findings") or [] if isinstance(f, dict)]
        self.by_text: dict[str, dict] = {}
        for f in self.findings:
            for key in ("baseline_sql", "original_sql"):
                if f.get(key):
                    self.by_text.setdefault(norm_sql(f[key]), f)
        b = self._read("bench.json") or {}
        self.bench = {k: b.get(k) for k in ("engine", "engine_version", "max_rows", "runs", "realism", "statement_timeout_s",
                                            "insert_cost", "floors", "sandbox_image", "server_version", "runtime", "generated_at")}
        scales = b.get("scales") or []
        self.bench_tables = {short(t["name"]): t for t in (scales[-1].get("tables") if scales else []) or [] if t.get("name")}
        self.bench_clock = (scales[-1].get("clock") if scales else None)
        adv = ((self._read("advisor.json") or {}).get("engines") or {})
        self.advisor = adv.get(self.engine) or (next(iter(adv.values())) if adv else {}) or {}
        inv = self._read("inventory.json") or {}
        self.inventory_tables = {short(t.get("name", "")): t for t in inv.get("tables") or [] if isinstance(t, dict)}
        self.scan_commit = str((inv.get("repo") or {}).get("commit") or "")
        self.scan_at = inv.get("generated_at") or fd.get("generated_at") or ""
        self.repo_name = str((inv.get("repo") or {}).get("name") or (self.repo.name if self.repo else ""))
        self.sites_all = {s["id"]: s for s in inv.get("call_sites") or [] if isinstance(s, dict) and s.get("id")}

    # what was loaded and how it is keyed: the same rows as the scan's largest scale, table by table
    def tables_to_load(self, wanted: str | list = "all") -> list[str]:
        names = [n for n in self.bench_tables if self.bench_tables[n].get("ok")] or list(self.definitions)
        if isinstance(wanted, list) and wanted:
            keep = {short(x) for x in wanted}
            names = [n for n in names if n in keep]
        return [n for n in names if n in self.definitions]

    def finding_for(self, sql: str = "", at: str = "") -> tuple[dict | None, dict | None]:
        """(finding, call site) for a statement text or a place (file:line, finding id, call-site id)."""
        from .agentfacts import _resolve
        site, f = None, None
        if at:
            ids, fs = _resolve(self.stage, at)
            fs = [x for x in fs if (x.get("kind") or "query") == "query"]
            f = next((x for x in fs if x.get("baseline_sql")), None)
            site = self.stage.sites.get(ids[0]) if ids else None
            if f is None and site is not None:
                f = next((x for x in self.findings if x.get("id") == site.get("id") and x.get("baseline_sql")), None)
        if sql:
            mine = self.by_text.get(norm_sql(sql))
            if mine is not None:
                f = mine
            elif f is not None and norm_sql(sql) not in (norm_sql(f.get("baseline_sql") or ""), norm_sql(f.get("original_sql") or "")) \
                    and norm_sql(sql) != norm_sql((site or {}).get("sql") or ""):
                f = None        # the agent's own statement at that place: not the one the scan measured
        if site is None and f is not None:
            site = self.stage.sites.get(f.get("id")) or self.sites_all.get(f.get("id"))
        return f, site

    def commits_behind(self) -> int | None:
        if not self.repo or not self.scan_commit:
            return None
        import subprocess
        try:
            got = subprocess.run(["git", "-C", str(self.repo), "rev-list", "--count", f"{self.scan_commit}..HEAD"],
                                 capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return int(got.stdout.strip()) if got.returncode == 0 and got.stdout.strip().isdigit() else None

    def database(self) -> dict:
        """The data a quick answer is measured on, named as the record keeps it."""
        return {"engine": self.engine, "version": str(self.bench.get("server_version") or self.engine_version),
                "data_source": "generated", "location": "hosted" if os.environ.get("CODECOP_ASSIST_LOCATION", "").strip() == "hosted" else "laptop", "scan_at": self.scan_at, "scan_commit": self.scan_commit[:12],
                "tables": len(self.tables_to_load()), "label": self.data_label}


# ---- instant ---------------------------------------------------------------------------------------------------------

def _parse(sql: str, engine: str):
    import sqlglot
    dialect = {"postgres": "postgres", "clickhouse": "clickhouse", "sqlite": "sqlite"}.get(engine, "postgres")
    from .advisor import prepare_sql
    text = prepare_sql(sql)[0] if engine == "postgres" else sql
    try:
        trees = [t for t in sqlglot.parse(text, read=dialect) if t is not None]
    except Exception as e:      # noqa: BLE001 -- sqlglot's several error types
        return None, f"does not parse: {str(e).splitlines()[0][:200]}"
    if len(trees) != 1:
        return None, f"{len(trees)} statements: give one statement"
    from sqlglot import exp
    if isinstance(trees[0], exp.Command) or not isinstance(trees[0], (exp.Query, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create,
                                                                         exp.Drop, exp.Alter)):
        return None, f"does not parse as a statement ({str(trees[0])[:40]})"
    return trees[0], ""


def statement_kind(tree) -> str:
    from sqlglot import exp
    root = tree.this if isinstance(tree, exp.With) else tree
    for cls, word in ((exp.Select, "select"), (exp.Union, "select"), (exp.Insert, "insert"), (exp.Update, "update"),
                      (exp.Delete, "delete")):
        if isinstance(root, cls):
            return word
    return "other"


def _columns_of(defn: dict) -> dict[str, str]:
    from .baseline import column_types
    try:
        return column_types(defn, "postgres")
    except Exception:       # noqa: BLE001
        return {}


def schema_check(tree, tables: list[str], ctx: Context) -> list[dict]:
    """Problems with the repository's schema: a table no definition has; a qualified column its table does not have."""
    from sqlglot import exp
    out = []
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    known = set(ctx.definitions) | set(ctx.inventory_tables)
    aliases: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        name = short(t.name)
        if not name or name in ctes:
            continue
        aliases[(t.alias or t.name).lower()] = name
        if name not in known:
            out.append({"code": "table_not_in_schema", "table": name})
    for col in tree.find_all(exp.Column):
        q = (col.table or "").lower()
        if not q or q not in aliases or not col.name or col.name == "*":
            continue
        t = aliases[q]
        d = ctx.definitions.get(t)
        cols = _columns_of(d) if d else {c.get("name", "").lower(): "" for c in (ctx.inventory_tables.get(t) or {}).get("columns") or []
                                          if isinstance(c, dict)}
        if cols and col.name.lower() not in cols:
            out.append({"code": "column_not_in_table", "table": t, "column": col.name})
    seen, uniq = set(), []
    for p in out:
        k = tuple(sorted(p.items()))
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def shapes_of(sql: str, tree, tables: list[str], ctx: Context, finding: dict | None) -> list[dict]:
    """The problem shapes the existing rules name for this statement, each [claimed] (no measurement)."""
    from sqlglot import exp
    out: list[dict] = []
    for c in (finding or {}).get("causes") or []:
        out.append({"shape": c.get("code"), "column": c.get("column") or "", "detail": c.get("detail") or "", "from": "last scan"})
    have = {s["shape"] for s in out}
    root = tree.this if isinstance(tree, exp.With) else tree
    if isinstance(root, exp.Select):
        if root.args.get("offset") is not None and "offset_paging" not in have:
            out.append({"shape": "offset_paging", "detail": "OFFSET paging reads every skipped row", "from": "rule"})
        if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)) for e in root.expressions):
            out.append({"shape": "every_column", "detail": "SELECT * reads every column, the wide ones too", "from": "rule"})
    if ctx.engine == "postgres":
        from .access_postgres import table_access
        limited = bool(re.search(r"\bLIMIT\b", sql, re.I))
        for t in tables:
            d = ctx.definitions.get(t)
            if not d or not d.get("create_sql"):
                continue
            try:
                acc = table_access(d["create_sql"], d["name"], sql)
            except Exception:       # noqa: BLE001 -- a definition the analysis can not read is no evidence either way
                continue
            for f in acc.get("filters") or []:
                if f.get("key") == "none" and f.get("op") in ("eq", "in", "range"):
                    out.append({"shape": "filter_without_index", "table": t, "column": f["column"],
                                "detail": f"no index serves the filter on {t}.{f['column']} ({f['op']})", "from": "rule"})
            if acc.get("sort") and limited and not any(ix.get("serves_sort") for ix in acc.get("indexes") or []) \
                    and "full_sort" not in have:
                cols = ", ".join(s["column"] + (" DESC" if s.get("desc") else "") for s in acc["sort"])
                out.append({"shape": "sort_without_index", "table": t, "detail": f"ORDER BY {cols} with LIMIT: no index serves the "
                            "order, so every matching row is read and sorted", "from": "rule"})
    return out


def table_facts(ctx: Context, tables: list[str]) -> list[dict]:
    """Per table: rows in the sandbox (generated) and in production (pulled), its indexes. Each fact names its source."""
    out = []
    for t in tables:
        row: dict = {"table": t}
        bt = ctx.bench_tables.get(t) or ctx.sandbox_tables.get(t) or {}
        if bt.get("rows"):
            row["sandbox_rows"] = {"value": int(bt["rows"]), "source": "generated sandbox (last scan)"}
        c = ctx.stage.catalog.get(t)
        if c and c.get("rows") is not None:
            row["rows"] = {"value": int(c["rows"]), "source": "pulled real-database facts"}
        elif bt.get("real_rows"):
            row["rows"] = {"value": int(bt["real_rows"]), "source": "the scan's profile (an estimate, not measured)"}
        d = ctx.definitions.get(t)
        if d and d.get("create_sql"):
            from .engines.pg_ddl import parse_definition
            try:
                pt = parse_definition(d["create_sql"], d["name"])
                row["indexes"] = [{"name": ix.name, "columns": [c.text + (" DESC" if c.desc else "") for c in ix.columns],
                                   **({"unique": True} if ix.unique else {}), **({"where": ix.where} if ix.where else {})} for ix in pt.indexes]
            except Exception:       # noqa: BLE001
                pass
        out.append(row)
    return out


def last_scan_of(f: dict | None) -> dict | None:
    if not f:
        return None
    o = f.get("outcome") or {}
    v = verdict_of(o, "last scan")
    best = next((x for x in f.get("variants") or [] if x.get("verdict") == "win"), None)
    return {"finding": f.get("finding"), **{k: v[k] for k in ("state", "words", "reason")},
            **({"best_change": best.get("change") or best.get("kind")} if best else {})}


def instant(ctx: Context, sql: str = "", at: str = "", settings: dict | None = None) -> dict:
    """The instant level of a check: no sandbox run. Returns the parts of an ask record it fills."""
    from .sqlinfo import analyze
    settings = settings or settings_of(None)
    began = time.monotonic()
    ctx.refresh()
    finding, site = ctx.finding_for(sql, at)
    if not sql:
        # a place: the statement the scan measured there (its runnable text), else the call site's text
        sql = (finding or {}).get("baseline_sql") or (site or {}).get("sql") or ""
    resolved = {"sql": sql, "finding": (finding or {}).get("finding"), "site_id": (site or {}).get("id"),
                "place": f"{site.get('file')}:{site.get('line')}" if site and site.get("file") else ""}
    rec: dict = {"resolved": resolved, "shapes": [], "facts": [], "problems": []}
    if not sql:
        rec["verdict"] = {"state": "could_not_be_judged", "words": STATE_WORDS["could_not_be_judged"], "reason": "no_statement",
                          "level": "instant"}
        rec["problems"].append({"code": "no_statement", "detail": f"no statement given and none found at {at!r}" if at else "no statement given"})
        return rec
    if len(sql) > int(settings["max_sql_chars"]):
        rec["verdict"] = {"state": "could_not_be_judged", "words": STATE_WORDS["could_not_be_judged"], "reason": "statement_too_long",
                          "level": "instant"}
        return rec
    tree, why = _parse(sql, ctx.engine or "postgres")
    info = analyze(sql, ctx.engine)
    tables = [short(t) for t in info.tables]
    rec["resolved"]["tables"] = tables
    rec["resolved"]["kind"] = info.kind
    if tree is None:
        rec["problems"].append({"code": "does_not_parse", "detail": why})
        rec["verdict"] = {"state": "could_not_be_judged", "words": STATE_WORDS["could_not_be_judged"], "reason": "does_not_parse",
                          "level": "instant"}
        return rec
    rec["resolved"]["kind"] = statement_kind(tree)
    rec["problems"] = schema_check(tree, tables, ctx)
    rec["shapes"] = shapes_of(sql, tree, tables, ctx, finding)
    rec["facts"] = table_facts(ctx, tables)
    last = last_scan_of(finding)
    if last:
        rec["last_scan"] = last
    invalid = [p for p in rec["problems"] if p["code"] in ("table_not_in_schema", "column_not_in_table")]
    if invalid:
        p = invalid[0]
        reason = p["code"]
    elif rec["resolved"]["kind"] != "select":
        reason = "not_a_read"
    else:
        reason = "not_measured_yet"
    rec["verdict"] = {"state": "could_not_be_judged", "words": STATE_WORDS["could_not_be_judged"], "reason": reason, "level": "instant"}
    rec["timing"] = {"instant_s": round(time.monotonic() - began, 3)}
    return rec


# ---- building and answering a check ---------------------------------------------------------------------------------

def clean_candidates(items: Any, limit: int) -> tuple[list[dict], list[str]]:
    """The caller's candidates: each a statement, or {sql, setup: [CREATE INDEX ...], note}. Setup other than an index is
    refused (DDL only of listed kinds); a candidate that is not one statement is refused."""
    from .engines.pg_ddl import split_statements, statement_kind as ddl_kind
    out, refused = [], []
    for i, c in enumerate(items or []):
        if isinstance(c, str):
            c = {"sql": c}
        if not isinstance(c, dict) or not str(c.get("sql") or "").strip():
            refused.append(f"candidate {i + 1}: no sql")
            continue
        setup = c.get("setup") or []
        if isinstance(setup, str):
            setup = [setup]
        bad = [s for script in setup for s in split_statements(str(script)) if ddl_kind(s) not in ("index", "unique_index")]
        if bad:
            refused.append(f"candidate {i + 1}: setup may only create an index (got {bad[0][:60]!r})")
            continue
        out.append({"sql": str(c["sql"]).strip().rstrip(";"), "setup": [str(s) for s in setup], "note": str(c.get("note") or "")[:300]})
        if len(out) >= limit:
            break
    return out, refused


def start_record(ctx: Context, kind: str, inputs: dict, effort: str, settings: dict, session: str = "", ask_id: str = "") -> dict:
    """A new ask record; `ask_id` when the id was given by the caller (a hosted ask keeps the id the server gave it)."""
    if ask_id and not ID_RE.match(ask_id):
        raise ValueError(f"not an ask id: {ask_id!r} (ask_ followed by 12 hex characters)")
    behind = ctx.commits_behind()
    return {
        "schema_version": SCHEMA_VERSION, "id": ask_id or new_id(), "kind": kind,
        "repository": {"name": ctx.repo_name, "scan_commit": ctx.scan_commit[:12], "commits_behind": behind},
        "inputs": inputs, "effort": {"asked": effort, "reached": "instant"},
        "database": ctx.database(), "verdict": None, "use": None, "evidence": {}, "candidates": [], "shapes": [], "facts": [],
        "caveats": [], "cost": {"agent_usd": 0.0, "sandbox_s": 0.0, "is_estimate": True},
        "created_at": now(), "updated_at": now(), "finished_at": None, "status": "running", "session": session,
    }


def caveats_for(ctx: Context, rec: dict) -> list[str]:
    out = ["generated data: the sandbox's rows are generated from the scan's profile, not production rows",
           "ratios, not production milliseconds"]
    if not ctx.stage.catalog:
        out.append("production not judged: no pull (codecop db pull) in this out dir")
    behind = (rec.get("repository") or {}).get("commits_behind")
    if behind:
        out.append(f"HEAD is {behind} commit{'s' if behind != 1 else ''} past the scanned data")
    tables = (rec.get("resolved") or {}).get("tables") or []
    if tables:
        # learnings about the statement's tables (learnings.py): data, said with their basis
        out += [line[2:] if line.startswith("- ") else line for line in ctx.stage.notes_lines(tables=tables)[1:]]
    return out


def effort_for(asked: str | None, settings: dict) -> str:
    e = (asked or settings["default_effort"] or "auto").lower()
    if e not in EFFORTS:
        raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
    if settings["max_effort"] == "instant":
        return "instant"
    return e


def check(ctx: Context, *, sql: str = "", at: str = "", candidates: Any = None, effort: str | None = None,
          wait_s: float | None = None, settings: dict | None = None, session: str = "", ensure_sandbox=None,
          kind: str = "check", inputs: dict | None = None, extra: dict | None = None, ask_id: str = "") -> dict:
    """check_query: the instant answer at once; with quick (or auto), the ask is queued for the warm sandbox and waited for
    up to wait_s. Returns the record as it stands (status done, or queued/running with the id to fetch it).
    plan_query measures through here with kind "plan", its own `inputs` and `extra` fields, written before it is queued."""
    settings = settings or settings_of(None)
    if not settings["enabled"]:
        raise ValueError("assist is switched off for this repository ([assist] enabled = false)")
    effort = effort_for(effort, settings)
    wait = float(settings["wait_s"] if wait_s is None else wait_s)
    wait = max(0.0, min(wait, float(settings["wait_s_max"])))
    cands, refused = clean_candidates(candidates, int(settings["max_candidates"]))
    rec = start_record(ctx, kind, {**(inputs or {}), "sql": sql, "at": at, "candidates": cands, "wait_s": wait}, effort, settings, session, ask_id)
    got = instant(ctx, sql, at, settings)
    rec.update({k: got[k] for k in ("resolved", "shapes", "facts", "problems") if k in got})
    if got.get("last_scan"):
        rec["last_scan"] = got["last_scan"]
    rec["verdict"] = got["verdict"]
    rec["caveats"] = caveats_for(ctx, rec)
    if refused:
        rec["caveats"] += refused
    for k, v in (extra or {}).items():
        rec[k] = list(dict.fromkeys(rec[k] + list(v))) if k == "caveats" else ({**rec[k], **v} if k == "cost" else v)
    rec["timing"] = got.get("timing") or {}
    measurable = rec["verdict"]["reason"] == "not_measured_yet"
    if effort == "instant" or not measurable or settings["sandbox_warm"] == "off":
        if not measurable:
            rec["next"] = "fix the statement and ask again" if rec["verdict"]["reason"] not in ("not_a_read",) else \
                "check_query measures reads (SELECT) in this slice; a write's cost is in the last scan (`statement`)"
        elif effort == "instant":
            rec["next"] = "check_query with effort quick measures it on the warm sandbox"
        else:
            rec["next"] = "the warm sandbox is switched off ([assist] sandbox_warm = \"off\"): instant only"
        rec["status"] = "done"
        rec["finished_at"] = now()
        return save(ctx.out, rec)
    rec["status"] = "queued"
    rec["queued_for"] = "quick"
    save(ctx.out, rec)
    from .assist_sandbox import enqueue
    enqueue(ctx.out, rec["id"])
    sandbox = ensure_sandbox() if ensure_sandbox is not None else None
    if sandbox:
        rec["sandbox"] = sandbox
        save(ctx.out, rec)
    if wait > 0:
        done = wait_for(ctx.out, rec["id"], wait, float(settings["sandbox_poll_s"]))
        if done is not None:
            rec = done
    if rec.get("status") not in ("done", "failed", "cancelled"):
        rec["next"] = f"result {{id: {rec['id']}, wait_s: 30}} (or `codecop asks {rec['id']} --wait 30`)"
    return rec


# ---- what an agent reads ----------------------------------------------------------------------------------------------

def _ratio(r: Any) -> str:
    if not isinstance(r, (int, float)):
        return "-"
    return f"x{r:.3g}" if r >= 0.01 else f"x{r:.2g}"


def _count(n: Any) -> str:
    return f"{n:,.0f}" if isinstance(n, (int, float)) else "-"


def insert_rule_words(ic: dict) -> str:
    """Where a measured insert side stands against the insert-cost rule: inside, near the limit (its rounds' spread
    reaches the band around it: a trade-off, never fixed), or over."""
    if ic.get("within"):
        return " inside the insert-cost rule"
    rng = ic.get("time_range")
    spread = f" (rounds x{rng[0]:.3g}-x{rng[1]:.3g})" if isinstance(rng, list) and len(rng) == 2 and all(isinstance(x, (int, float)) for x in rng) else ""
    return f" near the insert-cost limit{spread}" if ic.get("near_limit") else " OVER the insert-cost rule"


def render(rec: dict) -> str:
    """The text an agent reads: verdict first, the statement to use, evidence with its basis, caveats, the id."""
    v = rec.get("verdict") or {}
    db = rec.get("database") or {}
    status = rec.get("status")
    lvl = (rec.get("effort") or {}).get("reached") or v.get("level") or "instant"
    # a trade-off names its cost ("Faster · inserts 1.3× slower", tradeoff.label); too small says so
    head = f"{(v.get('label') or v.get('words') or 'Could not be judged').upper()}"
    head += f"{' (trade-off, not a win)' if v.get('state') == 'trade_off' else ' (listed apart, not a fix)' if v.get('state') == 'index_to_add' else ''}  {rec.get('id')}  [{lvl}"
    source = {"saved_copy": "saved copy of the last scan", "production_statistics": "production statistics"}.get(
        db.get("data_source") or "", "generated")
    head += f" · sandbox · {source} · {db.get('engine')} {db.get('version')}]" if lvl == "quick" else " · rules, no run]"
    out = [head]
    if status in ("queued", "running"):
        sb = rec.get("sandbox") or {}
        out.append(f"Still measuring at quick (status {status}"
                   + (f"; sandbox {sb.get('state')}" + (f", {sb.get('tables_loaded')}/{sb.get('tables_total')} tables loaded" if sb.get("tables_total") else "")
                      if sb else "") + "). This answer is the instant level.")
    elif status == "cancelled":
        out.append("Cancelled before it was measured.")
    elif status == "failed":
        out.append(f"The quick measurement failed: {str(rec.get('error') or '')[:300]}")
    reason = v.get("reason") or ""
    if reason and reason not in ("verified", "not_measured_yet"):
        out.append(f"Why: {reason.replace('_', ' ')}" + (f" ({rec['verdict_detail']})" if rec.get("verdict_detail") else ""))
    cost = v.get("cost") if isinstance(v.get("cost"), dict) else None
    if cost and cost.get("detail") and cost["detail"] != rec.get("verdict_detail"):
        out.append(f"{'Its cost' if v.get('state') in ('trade_off', 'index_to_add') else 'It would cost'}: {cost['detail']}")
    r = rec.get("resolved") or {}
    if r.get("place") or r.get("finding"):
        out.append(f"Statement: {r.get('place') or ''}" + (f" (scan finding {r['finding']})" if r.get("finding") else ""))
    use = rec.get("use")
    if use:
        out.append(f"Use ({use.get('from')}):")
        out.append("  " + re.sub(r"\s+", " ", use.get("sql") or "")[:1500])
        for s in use.get("setup") or []:
            out.append("  " + s)
        if use.get("note"):
            out.append("  " + use["note"])
    ev = rec.get("evidence") or {}
    base = ev.get("baseline") or {}
    if base:
        out.append(f"[sandbox] your statement reads {_count(base.get('rows_read'))} rows, {_count(base.get('pages_read'))} pages, "
                   f"returns {_count(base.get('rows_returned'))} rows (of {_count(base.get('table_rows'))} generated rows in its tables)")
    for c in rec.get("candidates") or []:
        bits = [f"rows read {_ratio(c.get('rows_read_ratio'))}", f"pages {_ratio(c.get('pages_ratio'))}"]
        same = c.get("same_rows")
        bits.append("same rows: " + ("yes" if same is True else "NO" if same is False else "not shown") + (f" ({c['compared']})" if c.get("compared") else ""))
        ic = c.get("insert_cost") or {}
        if ic.get("measured"):
            bits.append(f"insert time {_ratio(ic.get('time_ratio'))}, storage {_ratio(ic.get('storage_ratio'))}"
                        + insert_rule_words(ic))
        elif c.get("kind") == "index" and c.get("state") not in ("returns other rows", "failed"):
            bits.append("insert cost not measured")
        out.append(f"- {c.get('key')} {c.get('from')}: {c.get('state')} | " + "; ".join(bits)
                   + (f" | {c['why'][:200]}" if c.get("why") and c.get("state") in ("failed", "not run") else ""))
    for s in (rec.get("shapes") or [])[:8]:
        out.append(f"[claimed] {s.get('shape', '').replace('_', ' ')}: {s.get('detail') or s.get('column') or ''}")
    for p in (rec.get("problems") or [])[:6]:
        out.append(f"[schema] {p.get('code', '').replace('_', ' ')}: " + ", ".join(f"{k} {v}" for k, v in p.items() if k != "code"))
    ls = rec.get("last_scan")
    if ls:
        out.append(f"[sandbox, last scan] {ls.get('finding')}: {ls.get('words')}" + (f" ({ls['reason'].replace('_', ' ')})" if ls.get("reason") else "")
                   + (f"; best change: {ls['best_change']}" if ls.get("best_change") else "") + " - from the scan's own run, not this ask")
    for f in (rec.get("facts") or [])[:6]:
        bits = []
        if f.get("rows"):
            bits.append(f"{_count(f['rows']['value'])} rows [{f['rows']['source']}]")
        if f.get("sandbox_rows"):
            bits.append(f"{_count(f['sandbox_rows']['value'])} rows in the sandbox [{f['sandbox_rows']['source']}]")
        if f.get("indexes") is not None:
            bits.append("indexes: " + ("; ".join(f"{ix['name']} ({', '.join(ix['columns'])})" for ix in f["indexes"][:6]) or "none"))
        out.append(f"Table {f['table']}: " + " | ".join(bits))
    real = rec.get("real_database")
    if real:
        out.append(f"[production {real.get('mode')}] " + (real.get("summary") or real.get("refused") or ""))
    cav = rec.get("caveats") or []
    if cav:
        out.append("Caveats: " + "; ".join(cav) + ".")
    if rec.get("next"):
        out.append("Next: " + rec["next"])
    cost = rec.get("cost") or {}
    out.append(f"Cost: agent ${cost.get('agent_usd', 0):.2f} (est.), sandbox {cost.get('sandbox_s', 0):.0f} s.")
    out.append(RULES)
    return "\n".join(out)


def brief(rec: dict) -> str:
    v = rec.get("verdict") or {}
    return (f"{rec.get('id')} {rec.get('kind')} {rec.get('status')} {(rec.get('effort') or {}).get('reached')} "
            f"{v.get('words') or '-'}: " + re.sub(r"\s+", " ", ((rec.get("inputs") or {}).get("sql") or (rec.get("inputs") or {}).get("intent")
                                                            or (rec.get("inputs") or {}).get("at") or ""))[:90])
