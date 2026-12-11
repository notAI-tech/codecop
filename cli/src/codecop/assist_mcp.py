"""The assist tools of `codecop mcp` (mcpserver.py): check_query, plan_query, result, sandbox, and the extended table facts.

One Session per MCP connection: its id goes on every ask it makes, and it keeps the session's agent spend (estimates)
for plan_query's CodeCop writer. Every tool answers in plain text an agent reads (assist.render) and, beside it, the
ask record as structured content.
"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

from . import assist, assist_sandbox

EFFORT_TEXT = ("effort: instant = rules and schema only, no run, under a second; quick = measured on the warm sandbox "
               "(seconds once warm); auto (default) = instant at once, plus quick when it lands within wait_s, else the ask id "
               "to fetch with `result`.")

TOOLS = [
    {"name": "check_query",
     "description": "Check ONE SQL statement you are writing or changing, before you commit it. Give `sql` (the statement, with $1/? "
                    "placeholders or literals) and/or `at` (file:line, finding id or call-site id of a statement the last scan found). "
                    "Optional `candidates`: your own alternative statements, each a string or {sql, setup: [CREATE INDEX ...], note}. "
                    "CodeCop parses it, checks it against the repository's schema, names known problem shapes, and at quick measures "
                    "it, your candidates and its rule candidates (stored variants, index advisor, yes/no form) on generated data with "
                    "a same-rows check and an index's insert cost. Answer: the verdict first (Verified better / Trade-off / Nothing to "
                    "gain / Needs another fix / Could not be judged), the statement to use, evidence as ratios and rows read, caveats, "
                    "and an ask id. A candidate that returns other rows or was not measured is never called better. When you tell a "
                    "person the verdict, use the words they see: Verified better is \"Fixed\", Trade-off is its `label`, which names "
                    "the cost (\"Faster · inserts 1.3× slower\"; \"Faster here, slower elsewhere\" only when no cost is known), "
                    "Nothing to gain is \"Nothing to fix\" (with reason negligible_gain: \"Nothing to fix · too small to matter\", and "
                    "still say the cost the change would add), Needs another fix is \"Problem found, no fix yet\", Could not "
                    "be judged is \"Couldn't test\". " + EFFORT_TEXT,
     "inputSchema": {"type": "object", "properties": {
         "sql": {"type": "string", "description": "The statement (one SELECT in this version)."},
         "at": {"type": "string", "description": "file:line, finding id (Q-011) or call-site id of a statement the last scan found."},
         "candidates": {"type": "array", "maxItems": 10, "description": "Your alternatives.",
                        "items": {"anyOf": [{"type": "string"}, {"type": "object", "properties": {
                            "sql": {"type": "string"}, "setup": {"type": "array", "items": {"type": "string"},
                                                                 "description": "CREATE INDEX statements only."},
                            "note": {"type": "string"}}, "required": ["sql"]}]}},
         "effort": {"type": "string", "enum": ["instant", "quick", "auto"]},
         "wait_s": {"type": "number", "minimum": 0, "description": "Seconds to block for the measured answer; 0 returns the id at once."}},
         "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
    {"name": "plan_query",
     "description": "Before writing a new query: describe the data you need (`intent`, plain text) and/or a small `spec` {from, fields, "
                    "filter: [{col, op}], sort: [{col, dir}], page: {size}}. Default (writer = caller): with no `candidates` it returns "
                    "what you need to write one well (tables, columns and types, existing indexes, sizes, which index serves each filter "
                    "and sort, a statement the rules wrote from your spec) and asks you to call check_query; with `candidates` (your "
                    "statements) it measures them like check_query, the first (or the spec's statement) as the reference. writer = "
                    "codecop lets CodeCop's own agent write up to three candidates (costs agent money, shown as an estimate; only "
                    "when the repository allows it). " + EFFORT_TEXT,
     "inputSchema": {"type": "object", "properties": {
         "intent": {"type": "string"}, "spec": {"type": "object"},
         "candidates": {"type": "array", "maxItems": 10, "items": {"anyOf": [{"type": "string"}, {"type": "object"}]}},
         "writer": {"type": "string", "enum": ["caller", "codecop"]},
         "effort": {"type": "string", "enum": ["instant", "quick", "auto"]}, "wait_s": {"type": "number", "minimum": 0}},
         "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
    {"name": "result",
     "description": "Fetch an ask by `id` (from check_query or plan_query), optionally waiting up to `wait_s` for its quick measurement; "
                    "`cancel: true` stops it. With no id: this session's asks (id, kind, status, verdict), newest first.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "ask_ followed by 12 hex characters."}, "wait_s": {"type": "number", "minimum": 0},
         "cancel": {"type": "boolean"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
         "all_sessions": {"type": "boolean", "description": "List every ask of this out dir, not only this session's."}},
         "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
    {"name": "sandbox",
     "description": "The warm sandbox the quick level measures on (the last scan's tables, generated data, on this laptop): "
                    "`status` (default) says whether it is warm, which tables are loaded at which scale, what is still warming, when "
                    "it stops for idleness, what this repository allows and the effort to use; `up` starts it (loading takes about a "
                    "minute or more); `down` removes it.",
     "inputSchema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["status", "up", "down"]}},
                     "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
]
NAMES = {t["name"] for t in TOOLS}

TABLE_DESCRIPTION = ("Facts of one table: its definition and indexes, real row count and size (when pulled), the rows the sandbox "
                     "generated, column statistics (distinct values, null share, width: from the warm sandbox's generated rows, or the "
                     "pulled real database), each index and how many of the last scan's measured statements used it, the statements "
                     "that read it with their state, and the table changes CodeCop proposed. Every fact names its source. Never row values.")


class Session:
    def __init__(self, out: Path, repo: Path | None):
        self.out, self.repo = Path(out), Path(repo) if repo else None
        self.id = "ses_" + secrets.token_hex(4)
        self.ctx: assist.Context | None = None
        self.spend: dict = {"usd": 0.0}

    def context(self) -> assist.Context:
        if self.ctx is None:
            self.ctx = assist.Context(self.out, self.repo)
        return self.ctx

    def settings(self) -> dict:
        return assist.settings_of(assist.config_of(self.repo))

    def ensure(self, settings: dict):
        return lambda: assist_sandbox.ensure(self.out, self.repo, settings)


def call(sess: Session, name: str, args: dict) -> tuple[str, dict | None]:
    """(text, structured content) of one assist tool."""
    args = args if isinstance(args, dict) else {}
    settings = sess.settings()
    if name == "check_query":
        if not args.get("sql") and not args.get("at"):
            raise ValueError("give `sql` (the statement) or `at` (file:line or finding id)")
        rec = assist.check(sess.context(), sql=str(args.get("sql") or ""), at=str(args.get("at") or ""), candidates=args.get("candidates"),
                           effort=args.get("effort"), wait_s=args.get("wait_s"), settings=settings, session=sess.id,
                           ensure_sandbox=sess.ensure(settings))
        return assist.render(rec), public(rec)
    if name == "plan_query":
        from . import assist_plan
        if not args.get("intent") and not args.get("spec") and not args.get("candidates"):
            raise ValueError("give `intent` (the data you need, in words), a `spec`, or `candidates`")
        rec = assist_plan.plan(sess.context(), intent=str(args.get("intent") or ""), spec=args.get("spec"), candidates=args.get("candidates"),
                               writer=args.get("writer"), effort=args.get("effort"), wait_s=args.get("wait_s"), settings=settings,
                               session=sess.id, ensure_sandbox=sess.ensure(settings), spend=sess.spend)
        return render_plan(rec), public(rec)
    if name == "result":
        return result(sess, args, settings)
    if name == "sandbox":
        action = str(args.get("action") or "status")
        if action == "up":
            st = assist_sandbox.up(sess.out, sess.repo, 0)
        elif action == "down":
            st = assist_sandbox.down(sess.out)
        elif action == "status":
            st = assist_sandbox.status(sess.out)
        else:
            raise ValueError("action is status, up or down")
        st = {**st, **allowed(settings, sess)}
        return render_sandbox(st), st
    raise ValueError(f"unknown tool {name!r}")


def public(rec: dict) -> dict:
    """The record without what only the keeper needs (the scan's internal outcome is kept: state and reason codes only)."""
    return {k: v for k, v in rec.items() if k not in ("notes",)}


def allowed(settings: dict, sess: Session) -> dict:
    from .assist_realdb import opted_in
    real = opted_in(settings)
    return {"allowed": {"max_effort": settings["max_effort"], "plan_writer": settings["plan_writer"],
                        "codecop_writer": bool(settings["codecop_writer_allowed"]), "stored_facts": True,
                        "real_database": ", ".join(f"{n}: {t.get('mode')}" for n, t in real.items()) or "off"},
            "budget": {"session_left_usd": round(float(settings["session_budget_usd"]) - float(sess.spend.get("usd") or 0.0), 2),
                       "is_estimate": True},
            "suggested_effort": "quick"}


def result(sess: Session, args: dict, settings: dict) -> tuple[str, dict | None]:
    ask_id = str(args.get("id") or "").strip()
    if not ask_id:
        rows = assist.list_asks(sess.out, limit=int(args.get("limit") or 20), session="" if args.get("all_sessions") else sess.id,
                                keep_days=float(settings["keep_days"]))
        text = "\n".join([f"{len(rows)} ask(s)" + ("" if args.get("all_sessions") else f" of this session ({sess.id})") + ", newest first:"]
                         + [f"- {assist.brief(r)}" for r in rows] + ["Fetch one with result {id}."])
        return text, {"asks": [{k: r.get(k) for k in ("id", "kind", "status", "verdict", "created_at")} for r in rows]}
    if args.get("cancel"):
        rec = assist.cancel(sess.out, ask_id)
        if rec is None:
            raise ValueError(f"no ask {ask_id}")
        return f"{ask_id}: cancel asked; status {rec.get('status')}.", public(rec)
    rec = assist.load(sess.out, ask_id)
    if rec is None:
        raise ValueError(f"no ask {ask_id} in this out dir")
    wait = max(0.0, min(float(args.get("wait_s") or 0), float(settings["wait_s_max"])))
    if wait and rec.get("status") in ("queued", "running"):
        rec = assist.wait_for(sess.out, ask_id, wait, float(settings["sandbox_poll_s"])) or rec
    if rec.get("status") in ("queued", "running"):
        st = assist_sandbox.status(sess.out)
        rec = {**rec, "sandbox": {k: st.get(k) for k in ("state", "tables_loaded", "tables_total", "warming")},
               "next": f"result {{id: {ask_id}, wait_s: 30}}"}
    text = render_plan(rec) if rec.get("kind") == "plan" else assist.render(rec)
    return text, public(rec)


def render_plan(rec: dict) -> str:
    out = []
    measured = (rec.get("verdict") or {}).get("reason") not in ("no_candidate_yet", "codecop_writer_not_allowed")
    if measured:
        # the candidates measured (check_query's answer), then the access paths in short
        text = assist.render(rec)
        lines = [f"[claimed] {g['table']}: {a}" for g in rec.get("guide") or [] for a in g.get("access") or []]
        if rec.get("writer"):
            lines.append(f"CodeCop's writer: {json.dumps(rec['writer'])}")
        return text + ("\n" + "\n".join(lines) if lines else "")
    if rec.get("guide") is not None:
        out.append(f"PLAN  {rec.get('id')}  [instant · rules and the scan's facts, nothing measured]")
        use = rec.get("use")
        if use and use.get("sql"):
            out.append(f"Statement the rules wrote from your spec (NOT measured): {use['sql']}")
        for g in rec["guide"]:
            bits = [f"Table {g['table']}"]
            if g.get("rows"):
                bits.append(f"{g['rows']['value']:,} rows [{g['rows']['source']}]")
            if g.get("sandbox_rows"):
                bits.append(f"{g['sandbox_rows']['value']:,} rows in the sandbox [{g['sandbox_rows']['source']}]")
            out.append(" | ".join(bits))
            if g.get("columns"):
                out.append("  columns: " + ", ".join(f"{c['name']} {c['type']}" for c in g["columns"][:40]))
            out.append("  indexes: " + ("; ".join(f"{ix['name']} ({', '.join(ix['columns'])})" for ix in g.get("indexes") or []) or "none"))
            for a in g.get("access") or []:
                out.append(f"  [claimed] {a}")
        if rec.get("writer"):
            out.append(f"CodeCop's writer: {json.dumps(rec['writer'])}")
        if rec.get("caveats"):
            out.append("Caveats: " + "; ".join(rec["caveats"]) + ".")
        if rec.get("next"):
            out.append("Next: " + rec["next"])
        out.append(assist.RULES)
        return "\n".join(out)
    return assist.render(rec)


def render_sandbox(st: dict) -> str:
    out = [f"Sandbox: {st.get('state')}" + (f" ({st.get('engine')} {st.get('version')})" if st.get("engine") else "")
           + (f"; stops after {st['idle_stop_in_s']} s idle" if st.get("idle_stop_in_s") is not None else "")
           + (f"; stopped: {st.get('stopped_reason')}" if st.get("state") == "stopped" else "")]
    if st.get("detail"):
        out.append(st["detail"])
    if st.get("tables_total"):
        out.append(f"Tables loaded: {st.get('tables_loaded')} of {st.get('tables_total')} at scale 1 of the last scan (generated rows)"
                   + (f"; still warming: {', '.join(st.get('warming'))}" if st.get("warming") else ""))
        for t in (st.get("tables") or [])[:40]:
            out.append(f"- {t['name']}: {t.get('rows', 0):,} rows" + (f" (the scan measured on {t['scan_rows']:,})" if t.get("scan_rows") else "")
                       + ("" if t.get("ok") else " NOT LOADED"))
    if st.get("error"):
        out.append(f"Error: {st['error']}")
    a = st.get("allowed") or {}
    if a:
        out.append(f"Allowed: effort up to {a.get('max_effort')}; plan_query writer default {a.get('plan_writer')} (CodeCop's writer "
                   f"{'allowed' if a.get('codecop_writer') else 'switched off'}); real database: {a.get('real_database')}.")
    b = st.get("budget") or {}
    if b:
        out.append(f"Agent budget left this session: ${b.get('session_left_usd')} (estimate). Suggested effort: {st.get('suggested_effort')}.")
    return "\n".join(out)


# ---- the extended table facts ------------------------------------------------------------------------------------------

def table_extra(ctx: assist.Context, name: str, small_rows: int) -> list[str]:
    """Lines added to agentfacts.table: column statistics and index use, each with its source."""
    out = ctx.out
    key = assist.short(name)
    lines: list[str] = []
    stats = column_stats(out).get(key) or {}
    rows = stats.get("rows") or 0
    cols = stats.get("columns") or []
    if cols and rows >= small_rows:
        lines.append(f"Column statistics [generated sandbox: the warm sandbox's {rows:,} generated rows, not production]:")
        for c in cols[:40]:
            d = c.get("n_distinct")
            distinct = (f"{int(-d * rows):,} distinct (about {-d:.0%} of rows)" if isinstance(d, (int, float)) and d < 0
                        else f"{int(d):,} distinct" if isinstance(d, (int, float)) else "distinct -")
            lines.append(f"  {c['name']}: {distinct}, null share {c.get('null_frac', 0):.2%}, average width {c.get('avg_width', '-')} bytes"
                         + (f", order correlation {c['correlation']:+.2f}" if isinstance(c.get("correlation"), (int, float)) else ""))
    elif cols:
        lines.append(f"Column statistics: not given (the sandbox table has {rows:,} rows, under [assist] small_table_rows = {small_rows})")
    else:
        lines.append("Column statistics: none yet [generated sandbox]: they are read when the warm sandbox has loaded the table "
                     "(`sandbox` up); pulled real-database statistics appear after `codecop db pull`")
    real = real_column_stats(out, key)
    if real:
        lines.append("Column statistics [pulled real-database facts]:")
        lines += [f"  {c}" for c in real[:40]]
    mine = {ix["name"] for f in assist.table_facts(ctx, [key]) for ix in f.get("indexes") or []}
    every = index_use(out)
    used = {ix: fs for ix, fs in every.items() if ix in mine}
    if mine:
        idle = sorted(mine - set(used))
        if idle:
            lines.append(f"Indexes no measured statement of the last scan used [generated sandbox]: {', '.join(idle)}")
    if used:
        lines.append("Index use in the last scan [generated sandbox: plans of the statements the scan measured]:")
        for ix, fs in sorted(used.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"  {ix}: used by {len(fs)} measured statement(s) ({', '.join(sorted(fs)[:8])})")
    return lines


def column_stats(out: Path) -> dict:
    try:
        return json.loads((Path(out) / assist.DIR / "column_stats.json").read_text())
    except (OSError, ValueError):
        return {}


def real_column_stats(out: Path, table: str) -> list[str]:
    """pg_stats aggregates of a pulled catalog (n_distinct, null_frac, avg_width): never values."""
    try:
        cat = json.loads((Path(out) / "db_catalog.json").read_text())
    except (OSError, ValueError):
        return []
    lines = []
    for conn in (cat.get("connections") or {}).values():
        for t in conn.get("tables") or []:
            if assist.short(t.get("name", "")) != table:
                continue
            for c in t.get("columns") or []:
                s = c.get("stats") or {}
                if not s:
                    continue
                lines.append(f"{c.get('name')}: n_distinct {s.get('n_distinct')}, null share {s.get('null_frac')}, width {s.get('avg_width')}")
    return lines


def index_use(out: Path) -> dict[str, set]:
    """index -> findings whose measured baseline plan used it (bench.json, the largest scale)."""
    try:
        b = json.loads((Path(out) / "bench.json").read_text())
    except (OSError, ValueError):
        return {}
    scales = b.get("scales") or []
    found: dict[str, set] = {}
    for f in (scales[-1].get("findings") if scales else []) or []:
        text = ((f.get("baseline") or {}).get("explain") or "")
        for m in re.finditer(r"(?:Index(?: Only)? Scan|Bitmap Index Scan) using (\S+)", text):
            found.setdefault(m.group(1), set()).add(f.get("finding"))
    return found


def table_facts_text(sess: Session, text: str, name) -> str:
    """agentfacts.table's answer with the assist's facts put before its source line."""
    if not name or text.startswith("No table"):
        return text
    try:
        extra = table_extra(sess.context(), str(name), int(sess.settings()["small_table_rows"]))
    except Exception as e:      # noqa: BLE001 -- the table facts stand without the extra lines
        extra = [f"(column statistics and index use could not be read: {e})"]
    head, sep, tail = text.partition("\n\nSource: ")
    return head + "\n" + "\n".join(extra) + (sep + tail if sep else "")
