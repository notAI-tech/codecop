"""A scheduled job whose work grows with what is stored, not with what changed: its cost a day and one check.

Two forms, both on a finding whose heat rests on a schedule the code declares (heat.py: a cron text, a ticker, a forever
loop's sleep), never on a guess:

  read   the statement reads at least `[blockers] full_read_share` of its table in the sandbox, has no LIMIT and no
         lower bound (`>`, `>=`, BETWEEN) in its WHERE, and costs at least `negligible_scheduled_s_per_day` seconds a
         day at the size its table plausibly reaches (the measured time carried there linearly: a whole read grows with
         the table, never past `projection_max_factor` times the measured rows).
  write  a multi-row upsert whose update takes every value from the inserted row (`col = excluded.col`) and has no
         condition: every run rewrites every row, changed or not. Rows written and WAL bytes come from the write
         benchmark. A SET column that holds a time is named: a guard would stop it advancing.

There is no same-output proof for "read only what changed" or "skip unchanged rows": the first needs new state (a high
water mark), the second changes a time column. So this is words and a question, never a fix (docs/learnings.md, Checks).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SCHEDULED = ("schedule", "poll_loop")
_OPTIONAL = re.compile(r"«optional:[^»]*»")
_TIME_COL = re.compile(r"(?:_at|_time|_ts|At|Time)$|^(?:timestamp|ts)$")
# a column that says when a row was last looked at, by its name alone (when the code that fills it cannot be read)
_FRESH_COL = re.compile(r"^(?:updated|computed|checked|refreshed|synced|evaluated|last_\w+)_at$", re.I)
# a value that is the current time, in the code that builds the row
_CLOCK = r"(?:\bnow\b|new Date\(\)|Date\.now\(\)|datetime\.(?:utc)?now|timezone\.now|time\.Now\(\)|\w+\.now\b|NOW\(\)|CURRENT_TIMESTAMP)"


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _int(v: float) -> str:
    return f"{v:,.0f}"


def _secs(s: float) -> str:
    return f"{s:,.0f} s" if s >= 10 else f"{s:.2g} s"


class Context:
    """What the checks read beside a finding: the baseline times of the largest scale and the repository's statements."""

    def __init__(self, out_dir: Path | None, config: dict | None = None, root: Path | None = None):
        from . import blockers
        self.root = Path(root) if root else None
        self.st = blockers.settings_of((config or {}).get("blockers") if isinstance((config or {}).get("blockers"), dict) else None)
        self.times: dict[str, dict] = {}
        self.plausible: dict[str, float] = {}
        self.sites: list[dict] = []
        self.tables: dict[str, list[str]] = {}
        if not out_dir:
            return
        try:
            bench = json.loads((Path(out_dir) / "bench.json").read_text())
            last = (bench.get("scales") or [{}])[-1]
            self.times = {str(r.get("finding")): r.get("baseline") or {} for r in last.get("findings") or [] if isinstance(r, dict)}
            self.plausible = {str(t.get("name")): _num(t.get("real_rows")) for t in last.get("tables") or [] if isinstance(t, dict)}
        except (OSError, ValueError, AttributeError, IndexError):
            pass
        try:
            p = Path(out_dir) / "inventory.json"
            inv = json.loads((p if p.exists() else Path(out_dir).parent / "inventory.json").read_text())   # one engine of several
            self.sites = inv.get("call_sites") or []
            self.tables = {str(t.get("name")): [str(c.get("name")) for c in t.get("columns") or [] if isinstance(c, dict)]
                           for t in inv.get("tables") or [] if isinstance(t, dict)}
        except (OSError, ValueError, AttributeError):
            self.sites = []

    def clocks(self, cols: list[str], file: str, line: int) -> list[str]:
        """The columns the code before the statement fills with the current time (`computedAt: now`, `updated_at=
        datetime.now()`); by name alone (`updated_at`, `last_seen_at`) when the file cannot be read."""
        src: list[str] = []
        try:
            p = (self.root / file).resolve() if self.root and file else None
            src = p.read_text(errors="replace").splitlines() if p and self.root.resolve() in p.parents else []
        except (OSError, ValueError):
            src = []
        if not src:
            return [c for c in cols if _FRESH_COL.search(c)]
        text = "\n".join(src[max(0, line - 120):line + 5])
        out = []
        for c in cols:
            camel = re.sub(r"_(\w)", lambda m: m.group(1).upper(), c)
            if re.search(rf"[\"']?\b(?:{re.escape(c)}|{re.escape(camel)})\b[\"']?\s*[:=]\s*{_CLOCK}", text):
                out.append(c)
        return out

    def guarded_upsert(self, near: str) -> str:
        """file:line of an upsert of the repository whose update has a condition, nearest the given file first, or ""."""
        found = [s for s in self.sites if re.search(r"DO\s+UPDATE\s+SET\b.*\bWHERE\b", str(s.get("sql") or ""), re.I | re.S)
                 and not re.search(r"\.sql$|(?:^|/)(?:migrations?|drizzle|alembic)/", str(s.get("file") or ""))]
        top = near.split("/")[:2]
        found.sort(key=lambda s: (str(s.get("file")).split("/")[:2] != top, str(s.get("file")) != near, str(s.get("file")), int(s.get("line") or 0)))
        return f"{found[0].get('file')}:{found[0].get('line')}" if found else ""

    def retention(self, table: str) -> str:
        """file:line of a DELETE on the table bounded by a time (a retention sweep), or ""."""
        rx = re.compile(r"^\s*DELETE\s+FROM\s+\"?" + re.escape(table) + r"\"?\s+WHERE\b.*(?:<|<=)\s*", re.I | re.S)
        for s in self.sites:
            sql = str(s.get("sql") or "")
            if rx.search(sql) and re.search(r"time|_at\b|date|now\(|interval|cutoff|before|older", sql, re.I):
                return f"{s.get('file')}:{s.get('line')}"
        return ""


def schedule_of(f: dict) -> dict | None:
    """The schedule the finding's heat rests on: {per_day, words, evidence}, or None."""
    h = f.get("heat") if isinstance(f.get("heat"), dict) else {}
    b = (h.get("basis") or [{}])[0] if h.get("basis") else {}
    per_day = _num(b.get("calls_per_day") or h.get("calls_per_day"))
    if b.get("code") not in SCHEDULED or per_day <= 0:
        return None
    text = re.sub(r"\s*\([^()]*/day\)\s*$", "", str(b.get("text") or ""))
    text = re.sub(r"\s*\([^()]*$", "", text)       # the basis text is cut at 160 characters
    words = text.rsplit(": ", 1)[-1]
    return {"per_day": per_day, "words": ("on " + words) if words.startswith(("schedule", "crontab")) else words,
            "evidence": str(b.get("evidence") or "")}


def site_schedule(site: dict, root: Path | None, facts=None) -> dict | None:
    """The schedule the code declares for a call site before any finding exists, as schedule_of gives it: heat's declared
    schedule or poll loop over its entry points, else a Supabase edge function that pg_cron calls by its URL."""
    from . import heat
    facts = facts or heat.Facts(root=Path(root) if root else None)
    try:
        got = schedule_of({"heat": heat.infer(site, {}, facts) or {}})
    except Exception:       # noqa: BLE001 -- a site heat cannot read has no declared schedule
        got = None
    return got or edge_function_schedule(root, str(site.get("file") or ""))


_EDGE_FN = re.compile(r"(?:^|/)supabase/functions/([\w-]+)/")
_PG_CRON = re.compile(r"cron\.(schedule|unschedule)\s*\(", re.I)


def edge_function_schedule(root: Path | None, file: str, _cache: dict = {}) -> dict | None:
    """A Supabase edge function (supabase/functions/<name>/) that a pg_cron job in a .sql migration calls by URL
    (`cron.schedule('job', '20 7 * * *', $$ select net.http_post(url := '.../functions/v1/<name>' ...) $$)`). Migrations
    are read in name order; a later `cron.unschedule('job')` removes it."""
    m = _EDGE_FN.search(file)
    if not m or root is None:
        return None
    import os
    from . import heat
    key = str(root)
    if key not in _cache:
        jobs: dict[str, tuple] = {}
        found = []
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in heat._SKIP_DIRS and not x.startswith(".")]
            found += [Path(d) / x for x in files if x.endswith(".sql")]
        texts = []
        for p in sorted(found, key=lambda q: q.name):
            try:
                text = p.read_text(errors="replace") if p.stat().st_size < 2_000_000 else ""
                # comments out, the lines kept (an apostrophe in a comment would open a quote)
                texts.append((p, re.sub(r"--[^\n]*|/\*.*?\*/", lambda x: re.sub(r"[^\n]", " ", x.group(0)), text, flags=re.S)))
            except OSError:
                continue
        # a SQL function the job calls that posts to the edge function (`select public.invoke_indexer()`)
        wrappers: dict[str, list[str]] = {}
        for _p, text in texts:
            for f in re.finditer(r"\bfunction\s+(?:[\w\"]+\.)?\"?(\w+)\"?\s*\(", text, re.I):
                fns = re.findall(r"functions/v1/([\w-]+)", _statement(text, f.end()))
                if fns:
                    wrappers.setdefault(f.group(1).lower(), []).extend(fns)
        for p, text in texts:
            calls = list(_PG_CRON.finditer(text))
            for c in calls:
                body = _statement(text, c.end())
                name = re.match(r"\s*'([^']+)'", body)
                if c.group(1).lower() == "unschedule":
                    jobs.pop(name.group(1) if name else "", None)
                    continue
                cron = re.search(r"'((?:[\d*/,\-]+\s+){4}[\d*/,\-A-Za-z]+|@\w+)'", body)
                fns = re.findall(r"functions/v1/([\w-]+)", body) or \
                    [x for w in re.findall(r"(\w+)\s*\(", body) for x in wrappers.get(w.lower(), [])]
                n = heat.cron_per_day(cron.group(1)) if cron else None
                if n and fns:
                    rel = p.relative_to(root).as_posix()
                    jobs[name.group(1) if name and name.group(1) != cron.group(1) else f"{rel}:{c.start()}"] = \
                        (fns, n, cron.group(1), f"{rel}:{text[:c.start()].count(chr(10)) + 1}")
        _cache[key] = jobs
    for fns, n, cron, where in _cache[key].values():
        if m.group(1) in fns:
            return {"per_day": n, "words": f"on schedule {cron} (pg_cron calls the edge function)", "evidence": where}
    return None


def _statement(text: str, at: int) -> str:
    """The SQL from `at` to the end of its statement: the first `;` outside quotes and dollar quotes."""
    i, n = at, len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            j = text.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if ch == "$":
            tag = re.match(r"\$\w*\$", text[i:])
            if tag:
                j = text.find(tag.group(0), i + len(tag.group(0)))
                i = n if j < 0 else j + len(tag.group(0))
                continue
        if ch == ";":
            return text[at:i]
        i += 1
    return text[at:]


def _columns(table: str, f: dict, ctx: Context) -> list[str]:
    """The table's columns that can say a row changed: times and the key (the inventory's columns, else its indexes')."""
    names = list(ctx.tables.get(table) or [])
    for a in f.get("access") or []:
        if str(a.get("table")) == table:
            names += [str(c).strip('"') for ix in a.get("indexes") or [] for c in ix.get("columns") or []]
    out = []
    for c in names:
        if (_TIME_COL.search(c) or c == "id") and c not in out:
            out.append(c)
    return out[:4]


def read_check(f: dict, ctx: Context) -> dict | None:
    """The words and the check of a scheduled read of a whole table; None when one condition does not hold."""
    if f.get("write") or str(f.get("kind") or "query") != "query" or str((f.get("outcome") or {}).get("state")) == "fixed":
        return None
    sch = schedule_of(f)
    if not sch:
        return None
    sql = str(f.get("original_sql") or f.get("baseline_sql") or "")
    fixed = _OPTIONAL.sub("", sql)
    where = re.split(r"\bWHERE\b", fixed, 1, flags=re.I)[1] if re.search(r"\bWHERE\b", fixed, re.I) else ""
    where = re.split(r"\b(?:GROUP\s+BY|ORDER\s+BY|HAVING)\b", where, 1, flags=re.I)[0]
    if re.search(r"\bLIMIT\b|\bFETCH\s+FIRST\b", fixed, re.I) or re.search(r">=?|\bBETWEEN\b", where, re.I):
        return None
    if re.search(r"(?:\bWHERE|\bAND|\()\s*TRUE\b", fixed, re.I):
        return None         # a condition the translation of an ORM call could not read (`.filter(*conds)`): not known to be whole
    table =str((f.get("tables") or [""])[0])
    sc = f.get("scan") if isinstance(f.get("scan"), dict) else {}
    table_rows, read = _num(sc.get("table_rows")), _num(sc.get("read_rows"))
    ms = _num((ctx.times.get(str(f.get("finding"))) or {}).get("duration_ms"))
    if table_rows <= 0 or ms <= 0:
        # not measured: only the form whose lower bound the code may leave out (`if start: q = q.filter(ts >= start)`) and
        # whose other conditions are upper bounds (`ts < now`): without the bound it reads every stored row. A small table
        # read whole on a timer is common and harmless; with no measurement there is no size to tell them apart
        parts = [p.strip(" ()") for p in re.split(r"\bAND\b", where, flags=re.I) if p.strip(" ()")]
        lower = any(re.search(r">=?|BETWEEN", x.group(0), re.I) for x in _OPTIONAL.finditer(sql))
        if not lower or len(f.get("tables") or []) != 1 or not all(re.search(r"<=?", p) and "<>" not in p for p in parts):
            return None
        return _ask_read(f, ctx, sch, table, sql, None)
    if read < float(ctx.st["full_read_share"]) * table_rows:
        return None
    return _ask_read(f, ctx, sch, table, sql, (table_rows, read, ms))


def _ask_read(f: dict, ctx: Context, sch: dict, table: str, sql: str, m: tuple | None) -> dict | None:
    optional = [x.group(0)[len("«optional:"):-1].strip() for x in _OPTIONAL.finditer(sql) if re.search(r">=?|BETWEEN", x.group(0), re.I)]
    cols = _columns(table, f, ctx)
    out = {"question": (f"This job reads every row of {table} on each run ({sch['words']}). Does it need rows that did not change "
                        f"since the last run? If not, which column says a row changed" + (f" ({', '.join(cols)})" if cols else "") + "?"),
           "accepts": ["intended, with the reason", "a commit that reads only what changed, which we check on the next scan"],
           "after": "A reason: saved as a note and no longer raised. A commit: the next scan measures the read again.",
           "schedule": sch}
    tail = ((f"The lower bound is optional here ({optional[0]}); this read runs without it. " if optional else "")
            + (f"A retention delete on {table} at {r}. " if (r := ctx.retention(table)) else f"No retention delete on {table} was found. "))
    if m is None:
        why = str((f.get("outcome") or {}).get("reason") or "").replace("_", " ")
        out.update(measured=(f"Runs {sch['words']} ({_int(sch['per_day'])} times a day). Its only conditions are optional or an "
                             f"upper bound, so each run reads every stored row of {table}."),
                   unknown=("Whether the job needs rows that did not change since its last run. The time per run was not "
                            f"measured{f' ({why})' if why else ''}, so the seconds a day are not estimated. " + tail).strip())
        return out
    table_rows, read, ms = m
    plausible = ctx.plausible.get(table) or 0.0
    stated = any(a.get("rows_evidence") == "real catalog" for a in f.get("access") or [] if a.get("table") == table)
    at = min(max(plausible, table_rows), table_rows * float(ctx.st["projection_max_factor"]))
    s_day = ms * sch["per_day"] / 1000.0
    s_at = s_day * at / table_rows
    if s_at < float(ctx.st["negligible_scheduled_s_per_day"]):
        return None
    plausible = ctx.plausible.get(table) or 0.0
    stated = any(a.get("rows_evidence") == "real catalog" for a in f.get("access") or [] if a.get("table") == table)
    at = min(max(plausible, table_rows), table_rows * float(ctx.st["projection_max_factor"]))
    s_day = ms * sch["per_day"] / 1000.0
    s_at = s_day * at / table_rows
    if s_at < float(ctx.st["negligible_scheduled_s_per_day"]):
        return None
    out["measured"] = (f"Reads {_int(read)} rows per run ({table}: {_int(table_rows)} rows in the sandbox), {ms:.3g} ms; runs {sch['words']} "
                       f"({_int(sch['per_day'])} times a day): about {_secs(s_day)} a day at {_int(table_rows)} rows"
                       + (f", {_secs(s_at)} a day at {_int(at)} rows ({'the real catalog' if stated else 'assumed size'})" if at > table_rows else "")
                       + ". An estimate: the time is carried along the table's rows.")
    out["unknown"] = ("Whether the job needs rows that did not change since its last run. "
                      + ("" if stated else f"How many rows {table} holds in production: not stated. ") + tail).strip()
    out.update(s_per_day=round(s_day, 3), s_per_day_at=round(s_at, 3), at_rows=int(at))
    return out


def unguarded_upsert(sql: str, engine: str = "postgres") -> dict | None:
    """{target, set: [cols]} of an upsert whose update takes every value from the inserted row with no
    condition; None for anything else (a WHERE on the update, a value computed from the stored row, DO NOTHING)."""
    from sqlglot import exp
    from . import writes
    tree = writes.parse(re.sub(r"«[^»]*»", "$1", re.sub(r"\(\s*«columns of[^»]*»\s*\)", "(c)", sql)), engine)
    ins = tree if isinstance(tree, exp.Insert) else (tree.find(exp.Insert) if tree is not None else None)
    conflict = ins.args.get("conflict") if ins is not None else None
    if conflict is None or conflict.args.get("where") is not None or not conflict.args.get("expressions"):
        return None
    cols = []
    for e in conflict.args["expressions"]:
        if not isinstance(e, exp.EQ) or not isinstance(e.this, exp.Column) or not isinstance(e.expression, exp.Column):
            return None
        if (e.expression.table or "").lower() != "excluded":
            return None
        cols.append(e.this.name)
    tgt = ins.this.this if isinstance(ins.this, exp.Schema) else ins.this
    return {"target": tgt.name if isinstance(tgt, exp.Table) else "", "set": cols}


def _many_rows(sql: str, f: dict) -> bool:
    """The statement writes a list of rows: several VALUES tuples, or one value that is the whole list (an ORM's
    `.values(rows)`, `bulk_create`, `executemany`)."""
    if re.search(r"\)\s*,\s*\(", sql.split("ON CONFLICT")[0]):
        return True
    w = f.get("write") if isinstance(f.get("write"), dict) else {}
    return bool(re.search(r"VALUES\s*\(\s*«[^»]*»\s*\)", sql)) or w.get("statement") in ("insert_multi", "insert_batch") \
        or bool(w.get("in_loop"))


def write_check(f: dict, ctx: Context) -> dict | None:
    """The words and the check of a scheduled multi-row upsert that rewrites unchanged rows; None otherwise."""
    w = f.get("write") if isinstance(f.get("write"), dict) else None
    sch = schedule_of(f)
    sql = str(f.get("original_sql") or f.get("baseline_sql") or "")
    if not w or not sch or w.get("kind") != "upsert" or not _many_rows(sql, f):
        return None
    u = unguarded_upsert(sql) or unguarded_upsert(str(f.get("baseline_sql") or ""))
    if not u:
        return None
    rows, wal = _num(w.get("affected_rows")), _num(w.get("wal_bytes"))
    table = u["target"] or str(w.get("target") or "")
    measured = (f"Runs {sch['words']} ({_int(sch['per_day'])} times a day) and updates every row it is given, changed or not"
                + (f": {_int(wal)} bytes of WAL for {_int(rows)} row(s) written in the sandbox" if rows > 0 and wal > 0 else "")
                + ". An estimate: how many rows one run writes is not known.")
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    times = ctx.clocks(u["set"], str(site.get("file") or ""), int(site.get("line") or 0))
    sibling = ctx.guarded_upsert(str((f.get("site") or {}).get("file") or ""))
    unknown = ("Whether a row that did not change needs to be written. "
               + (f"{', '.join(times)} {'is' if len(times) == 1 else 'are'} set on every run: a condition on the update "
                  f"(WHERE ... IS DISTINCT FROM excluded ...) would stop {'it' if len(times) == 1 else 'them'} advancing for unchanged rows. "
                  f"Does anything read {times[0]} as \"last checked\"?" if times else ""))
    return {"question": (f"This job writes every row of {table} on each run ({sch['words']}). Does a row that did not change need "
                         f"to be written? The update of this upsert has no condition"
                         + (f"; the one at {sibling} has one." if sibling else ".")),
            "measured": measured, "unknown": unknown.strip(),
            "accepts": ["intended, with the reason", "a commit that skips unchanged rows, which we check on the next scan"],
            "after": "A reason: saved as a note and no longer raised. A commit: the next scan measures the write again.",
            "schedule": sch, "times": times}


def check_of(f: dict, ctx: Context) -> dict | None:
    return read_check(f, ctx) or write_check(f, ctx)
