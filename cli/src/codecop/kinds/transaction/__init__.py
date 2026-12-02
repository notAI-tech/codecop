"""The transaction kind: places where concurrent sessions make code slow (waits, low throughput) or wrong (lost updates,
duplicates, deadlocks, failed writes). docs/kinds.md is the contract; this package:

  shapes.py     discovery: transaction blocks, what runs inside them, SQLite opens, ORM read-modify-write (text only)
  rules.py      the canonical scenarios from the shapes and the query call sites, with their mechanical fixes
  bind.py       the repository's statements bound to generated rows (sqlglot); plan.py the scenario's facts
  scenarios.py  each scenario's program before and with the fix, its final-state check and invariant
  schedule.py   N sessions of CodeCop's own against the sandbox (PostgreSQL container, SQLite in-process); lanes, errors
  measure.py    repeated runs, spread, the worker curve, the verdict (counts and throughput ratios only)
  sandbox.py    the throwaway PostgreSQL container

`harm`: correctness (a wrong result under concurrency: its own class, never counted as a speed-up), speed, or both.
No repository code is executed: only its SQL statements, on generated rows, in the sandbox.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .. import Kind, finding, handoff_text, outcome, proof, register
from . import shapes

PROMPT_VERSION = "transaction-1"
SETTINGS = {
    "sandbox": True,            # run the schedules (false: every candidate stays "could not be judged")
    "max_scenarios": 40,        # schedules per scan; the rest stay not run (correctness first)
    "runs": 3,                  # repeated runs per variant (spread)
    "sessions": 8,              # concurrent sessions of a schedule (a poll uses poll_sessions)
    "poll_sessions": 2,         # pollers of a poll-then-mark schedule
    "operations": 20,           # operations per session
    "think_ms": 20,             # pause standing in for the act between statements (a post, a computation)
    "call_ms": 50,              # pause standing in for the external call inside a transaction
    "work_ms": 5,               # a queue job's work inside its claim
    "hot_rows": 2,              # rows concurrent requests touch (call in a transaction, read-modify-write)
    "items": 100,               # queue items of a poll or a claim
    "batch": 20,                # rows a poll asks for when its LIMIT is a placeholder
    "workers": [1, 2],          # worker counts measured beside `sessions` for scenarios that need two workers
    "min_gain": 1.2,            # a speed gain below this ratio is not a gain, even beyond the spread
    "parents": 4000, "children": 60000,  # foreign-key schedule: parent and child rows
    "lock_rows": 6,             # rows two transactions lock in opposite orders
    "list_size": 10,            # keys in one list a write locks (row_lock_order): many, never one
    "lock_rows_many": 100,      # hot rows those lists are drawn from (10 of 40 stalled every session for the whole run)
    "timeout_s": 120,           # one run's limit
    "max_seconds": 600,         # the kind's schedules in all, at most (0: no bound); a schedule not started by then is not
                                # judged ("not run"); schedules that can be judged run first, modelled ones after them
    "modelled_seconds": 45,     # the modelled schedules' share, after the others (shown, never judged; 0: not run): their
                                # runs are cut at it and shown as made, and the next scan of the out dir shows them again
    # its own small PostgreSQL measures beside the engines' benches instead of waiting for their sandbox turn (a scan
    # that asks nothing also starts it before the first look); false: after the benches, in their turn, as before
    "beside_bench": True,
    "sample_ms": 20,            # PostgreSQL wait sampler interval inside the sandbox
    "pg_version": "17", "memory": "512m", "shared_buffers": "64MB", "deadlock_timeout": "1s",
    "max_sites": 5000,
}
TITLES = {
    # the shape, never the verdict: the state says whether it collided
    "queue_claim": "Queue claim on {t}: FOR UPDATE without SKIP LOCKED",
    "poll_then_mark": "{t}: polled without a lock, acted on, then marked",
    "fk_without_index": "{child} → {parent}: foreign key without an index, parent rows deleted",
    "call_in_transaction": "Transaction on {t} open across an outside call ({what})",
    "read_modify_write": "{t}.{col}: read, computed, written back without a lock",
    "lock_order": "{t}: rows locked in different orders by two code paths",
    "sqlite_deferred_begin": "SQLite transaction reads, then writes, under a deferred BEGIN",
    "sqlite_no_wal_timeout": "SQLite opened {how}",
    "row_lock_order": "{t}: many rows locked in the caller's list order",
    "unknown": "Transaction shape the rules could not classify",
}
PG_ONLY = {"queue_claim", "fk_without_index", "lock_order", "row_lock_order"}
SQLITE_ONLY = {"sqlite_deferred_begin", "sqlite_no_wal_timeout"}
ANSWER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"},
    "scenario": {"type": "string", "enum": ["queue_claim", "poll_then_mark", "read_modify_write", "call_in_transaction", "lock_order",
                                            "sqlite_deferred_begin", "sqlite_no_wal_timeout", "none"]},
    "concurrent": {"type": "boolean", "description": "can two workers or requests run this at the same time"},
    "invariant": {"type": "string"}, "fix_before": {"type": "string"}, "fix_after": {"type": "string"}, "why": {"type": "string"},
    "statement_lines": {"type": "array", "items": {"type": "integer"}}},
    "required": ["id", "scenario", "concurrent", "why"]}}}, "required": ["answers"]}


@register
class Transaction(Kind):
    name = "transaction"
    label = "Transactions"
    one = "transaction"
    prefix = "T"
    reasons = {
        "transaction.not_reproduced": ("nothing_to_gain", "the schedule ran; nothing collided"),
        "transaction.already_safe": ("nothing_to_gain", "already safe: the lock clause, claim or atomic form is there"),
        "transaction.rarely_runs": ("nothing_to_gain", "the catalog shows it rarely runs (parent deletes)"),
        "transaction.fix_costs_throughput": ("blocked", "removes the wrong results, costs throughput (a trade-off)"),
        "transaction.no_schema": ("not_judged", "its tables are not defined in the repository or the catalog"),
        "transaction.engine_not_supported": ("not_judged", "no contention sandbox for this engine"),
        "transaction.not_replayable": ("not_judged", "its statements could not be replayed"),
        "transaction.claimed": ("not_judged", "proposed, not measured"),
        "transaction.not_run": ("not_judged", "not run: over the scan's schedule limit (max_scenarios) or time bound (max_seconds)"),
    }
    measures = {"throughput": ("operations per second", "ops/s"), "duplicates": ("duplicates", "count"), "lost_updates": ("updates lost", "count"),
                "deadlocks": ("deadlocks", "count"), "busy_errors": ("busy errors", "count"), "failed_writes": ("writes failed", "count"),
                "delete_ms": ("parent delete time", "ms"), "lock_wait_share": ("samples with a lock wait", "%"),
                "p95_wait_ms": ("p95 wait", "ms"), "idle_in_tx_share": ("samples idle in a transaction", "%"),
                "lock_hold_ms": ("lock held per transaction", "ms"), "lock_wait_ms": ("wait for the lock per transaction", "ms")}
    items_per_call = 8
    cost_per_item_usd = (0.04, 0.08)

    def cfg(self, ctx) -> dict:
        return {**SETTINGS, **(ctx.settings or {})}

    def beside_bench(self, ctx) -> bool:
        """Its sandbox is its own (a 512 MB PostgreSQL; counts and ratios of its own runs): no bench turn (cli._MeasuredKind)."""
        return bool(self.cfg(ctx).get("beside_bench"))

    # --- discover ----------------------------------------------------------------------------------------------------
    def discover(self, ctx):
        out = []
        cap = int(self.cfg(ctx)["max_sites"])
        hint = re.compile(r"(?i)begin|transaction|atomic|commit|sqlite|\.save\(|Transactional")
        for lang, files in (ctx.by_lang or {}).items():
            if lang not in shapes.LANGS:
                continue
            for rel in files:
                try:
                    text = (ctx.root / rel).read_text(errors="replace")
                except OSError:
                    continue
                if not hint.search(text):
                    continue
                for b in shapes.blocks(text, lang):
                    b.update(file=rel, language=lang, shape="tx", calls=shapes.block_calls(text, lang, b), callees=shapes.callees(text, b),
                             text=f"tx:{b['form']}:{(text.splitlines()[b['line'] - 1] if b['line'] <= len(text.splitlines()) else '').strip()[:120]}")
                    out.append(b)
                for o in shapes.sqlite_opens(text, lang):
                    o.update(file=rel, language=lang, shape="sqlite_open", symbol="", text=f"sqlite:{o['text']}")
                    out.append(o)
                for r in shapes.orm_rmw(text, lang):
                    r.update(file=rel, language=lang, shape="orm_rmw", text=f"rmw:{r['model']}.{r['field']}")
                    out.append(r)
                if len(out) >= cap:
                    ctx.say(f"transaction: stopped at {cap} shapes (setting max_sites)")
                    return out
        return out

    # --- rules -------------------------------------------------------------------------------------------------------
    def rules(self, ctx, sites):
        from .rules import classify, load_catalog
        cands, counts = classify(sites, ctx.inventory or {}, Path(ctx.root), load_catalog(ctx.out_dir, ctx.settings), self.cfg(ctx))
        _save_counts(ctx, counts, len(sites))
        return cands

    # --- the agent ---------------------------------------------------------------------------------------------------
    def _key(self, ctx, c):
        shape = json.dumps({"scenario": c.get("scenario"), "steps": [{k: s.get(k) for k in ("op", "table", "lock", "what", "sql")} for s in c.get("steps") or []]},
                           sort_keys=True)
        return ctx.answer_key(shape, runtime=c.get("engine") or "", prompt_version=PROMPT_VERSION)

    def questions(self, ctx, cands):
        return [ctx.item(c["id"], label=f"{c['scenario']} {c.get('symbol') or ''}".strip(), file=c.get("file", ""), line=c.get("line") or 0,
                         score=2.0 if c["scenario"] in ("poll_then_mark", "lock_order") else 1.0, why=c.get("why") or "rules cannot judge it")
                for c in cands if c.get("ask") and ctx.answer(self._key(ctx, c)) is None]

    def ask(self, ctx, cands, runner):
        todo = [c for c in cands if c.get("ask") and ctx.answer(self._key(ctx, c)) is None]
        for i in range(0, len(todo), self.items_per_call):
            part = todo[i:i + self.items_per_call]
            result = runner.run(prompt_for(part), ANSWER_SCHEMA, ctx.root)
            answers = (getattr(result, "output", None) or {}).get("answers") or []
            by = {a.get("id"): a for a in answers if isinstance(a, dict)}
            for c in part:
                if c["id"] in by:
                    ctx.remember(self._key(ctx, c), {k: by[c["id"]].get(k) for k in ANSWER_SCHEMA["properties"]["answers"]["items"]["properties"]})

    # --- verify ------------------------------------------------------------------------------------------------------
    def verify(self, ctx, cands):
        from .verify import verify_all
        return verify_all(self, ctx, cands)

    def report_html(self, ctx, found):
        from ...report import e
        rows = []
        for f in found:
            o = f.get("outcome") or {}
            p = f.get("proof") or {}
            first = (p.get("measures") or [{}])[0]
            rows.append(f"<tr><td>{e(f.get('finding'))}</td><td>{e(f.get('scenario'))}</td><td>{e((f.get('site') or {}).get('file'))}:"
                        f"{e((f.get('site') or {}).get('line'))}</td><td>{e(f.get('title'))}</td><td>{e(o.get('state'))} ({e(o.get('reason'))})</td>"
                        f"<td>{e(f.get('harm'))}</td><td>{e(first.get('name', ''))} {e(first.get('before', ''))} → {e(first.get('after', ''))}</td></tr>")
        return ("<h2>Transactions</h2><p class=muted>Concurrency schedules replayed by CodeCop's own sessions in the sandbox; counts and "
                "throughput ratios decide, tail latencies never.</p><table><tr><th>finding</th><th>scenario</th><th>where</th><th>what</th>"
                f"<th>state</th><th>harm</th><th>verdict measure</th></tr>{''.join(rows)}</table>")

    def handoff(self, f):
        text = handoff_text(f)
        extra = []
        if f.get("scenario"):
            extra.append(f"Scenario: {f['scenario'].replace('_', ' ')}" + (f" ({f.get('engine')})" if f.get("engine") else ""))
        if f.get("invariant"):
            extra.append(f"Invariant: {f['invariant']}")
        w = f.get("workers") or {}
        if w.get("points"):
            extra.append("Workers: " + ", ".join(f"{p['n']}: {p.get('before')} -> {p.get('after')}" for p in w["points"])
                         + f" ({w.get('measure')}); in production: {w.get('production', 'unknown')}")
        for a in f.get("assumptions") or []:
            extra.append(f"Assumption: {a}")
        if f.get("tradeoff"):
            extra.append(f"Trade-off of the fix: {f['tradeoff']}")
        lines = text.split("\n")
        return "\n".join(lines[:3] + extra + lines[3:])


def prompt_for(cands: list[dict]) -> str:
    parts = ["You judge transaction shapes in a repository (read the files; do not run anything). For each id: which scenario it "
             "is (queue_claim: workers claim rows of a queue; poll_then_mark: rows are polled, acted on outside the database, then "
             "marked; read_modify_write: a value is read, computed in the application and written back; call_in_transaction: an "
             "outside call while a row lock is held; lock_order: rows or tables locked in different orders by code paths that can "
             "run at once; sqlite_deferred_begin; sqlite_no_wal_timeout: a SQLite file opened without WAL or a busy timeout that two connections, threads or processes write at once; none), whether two workers or requests can run it at the same time (say why, from "
             "the code: a scheduler, a pool of workers, an HTTP handler), the invariant a serial run keeps, and the fix as short "
             "before/after text. Say none when the code is safe (a lock, a unique constraint that makes the second act fail, a "
             "single worker by construction). For poll_then_mark: find who calls the poll and the mark (it may be an HTTP route "
             "whose client is outside the repository: then judge from the API the client is given) and say whether the act "
             "(a post, a send) happens before the mark (unsafe with two workers) or only after the mark reported it changed a row "
             "(safe: none).", ""]
    for c in cands:
        parts.append(f"{c['id']}: {c['scenario']} at {c.get('file')}:{c.get('line')} ({c.get('symbol') or ''}): {c.get('why')}")
        for s in c.get("steps") or []:
            parts.append(f"   {s.get('line') or ''} {s.get('op')} {s.get('table') or s.get('what') or ''} {(s.get('sql') or '')[:300]}")
        if c.get("other"):
            parts.append(f"   other path: {c['other'].get('file')}:{c['other'].get('line')}")
    return "\n".join(parts)


def _save_counts(ctx, counts: dict, sites: int) -> None:
    try:
        p = Path(ctx.out_dir) / "kinds" / "transaction_rules.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "shapes": sites, **counts}, indent=1))
    except OSError:
        pass


__all__ = ["Transaction", "TITLES", "SETTINGS", "PG_ONLY", "SQLITE_ONLY", "finding", "outcome", "proof"]
