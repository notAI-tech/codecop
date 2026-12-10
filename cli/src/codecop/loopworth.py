"""Whether a verified loop batch (loopbench `batch_verified`) is a fix worth doing.

The loop benchmark proves that one batched read gives every item the rows its own read gave. It does not see what else
the loop does, nor how many items the loop really sees (its item count is a setting). Over loops.json, per member:

  the loop does more   the loop's body (read from the repository) runs each item in a goroutine or an async fan-out
                       (`go func`, `errgroup`, `Promise.all`, `asyncio.gather`, a worker pool), holds row locks (the
                       member's statement reads FOR UPDATE / FOR SHARE, or the body takes a lock), opens a transaction, or
                       handles an item's error and goes on. Batching then changes concurrency, lock order and time, the
                       transaction's scope or what a failing item does: state blocked, reason `loop_body_does_more`
                       ("Needs another fix"), with what was found. Package B's write loops (loopwrites.tradeoffs) say the
                       same of writes.
  negligible           the time saved per item (the typical run's statements against the batched one, interleaved runs
                       when measured) times the items the loop sees is under `negligible_saved_ms`. The items, only from
                       what the code or the data gives (`loop_items`): the rows its driver statement returned at the
                       largest scale when the loop goes over a query CodeCop measured; else the driver statement's literal
                       LIMIT (a page size); else an active learnings `expect` entry about the loop's file with a row count;
                       else a framework list action's page size, or every row at the assumed count when nothing pages it
                       (pagesize.py).
                       State nothing_to_gain, reason `negligible_gain`.
  small at a plausible count  none of those, and the saving at `loop_plausible_items` items is under
                       `negligible_saved_ms`: set aside at that count (nothing_to_gain, negligible_gain), no owner question.
  sized by assumption  none of those: how many items the loop sees is not known, and no count is invented. The batch is
                       verified; the gain is shown per item and at 10, 100 and 1,000 items (`SIZES_SHOWN`), and the member
                       is neither Fixed nor negligible: state not_judged, reason `loop_sized_by_assumption`, with the
                       numbers in `evidence.worth` (`items_basis` "not known").

Settings: blockers.DEFAULTS (`[blockers]` of codecop.toml).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REASON = "loop_body_does_more"
NEGLIGIBLE = "negligible_gain"
ASSUMED = "loop_sized_by_assumption"
PARAM_EQ = re.compile(r"\b(\w+)\s*=\s*(?:\$\d+|\?|%s|:\w+|@\w+)")
SIZES_SHOWN = (10, 100, 1000)     # the item counts a loop with no known count is shown at (shown, never judged on)
LIMIT_RX = re.compile(r"\bLIMIT\s+(\d+)\s*(?:OFFSET\b[^;]*)?;?\s*$", re.I)
FAN_OUT = re.compile(r"(?m)^\s*go\s+(?:func\b|[\w.]+\()|\berrgroup\.|\.Go\(\s*func\b|\bsync\.WaitGroup\b|\bPromise\.(?:all|allSettled|any|race)\s*\(|"
                     r"\basyncio\.(?:gather|create_task|TaskGroup)\b|\bThreadPool(?:Executor)?\b|\.submit\(|\bp-limit\b|\bpLimit\(|"
                     r"\bEffect\.(?:all|forEach)\([^)]*concurrency|\bCompletableFuture\.|\bparallelStream\(")
LOCK_SQL = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE|KEY\s+SHARE)\b|\bpg_(?:try_)?advisory_(?:xact_)?lock|\bLOCK\s+TABLE\b|"
                      r"\bGET_LOCK\s*\(", re.I)
LOCK_CALL = re.compile(r"\b(?:\w*Lock\w*\(|\.lock\(\)|\.Lock\(\)|with_for_update\(|select_for_update\(|forUpdate\(|lockForUpdate\(|"
                       r"\.setLock\(|FOR\s+UPDATE)")
TX = re.compile(r"\b(?:BEGIN\b|\.Begin(?:Tx)?\(|RunInTx\(|\bInTx\(|WithTx\(|\.Transaction\(|\$transaction\(|\.transaction\(|"
                r"transaction\.atomic|\.atomic\(|session\.begin\(|db\.begin\(|\.commit\(\)|\.Commit\(\)|START\s+TRANSACTION)")


def _settings(settings: dict | None) -> dict:
    from .blockers import settings_of
    return settings_of(settings)


def loop_body(root, loop: dict | None) -> str:
    if not root or not loop or not loop.get("file"):
        return ""
    from .patterns import Source
    got = Source(root, 400).loop(loop["file"], int(loop.get("line") or 0))
    return "\n".join((got[2] if got else "").splitlines()[1:])


def does_more(body: str, member_sql: list[str]) -> list[str]:
    """What the loop does besides the read the batch replaces, as codes."""
    from .loopwrites import ERRORS_HANDLED
    out = []
    if body and FAN_OUT.search(body):
        out.append("items_run_concurrently")
    if any(LOCK_SQL.search(s or "") for s in member_sql) or (body and LOCK_CALL.search(body)):
        out.append("takes_locks_per_item")
    if body and TX.search(body):
        out.append("transaction_per_item")
    if body and any(rx.search(body) for rx in ERRORS_HANDLED):
        out.append("per_item_errors_handled")
    return out


WORDS = {"items_run_concurrently": "the items run concurrently (goroutines, an async fan-out or a worker pool): one batched read "
                                   "changes how the work is spread and gains little against concurrent reads",
         "takes_locks_per_item": "each item takes locks (FOR UPDATE, a lock call): a batch changes the lock order and how long "
                                 "they are held, which the read comparison does not measure",
         "transaction_per_item": "each item runs in a transaction of its own: a batch changes the transaction's scope",
         "per_item_errors_handled": "an item's error is handled and the loop goes on: one batched read fails or succeeds for every item"}


def write_saving(o: dict) -> dict | None:
    """member_saving of a verified write batch (loopwrites): the typical run's per-item writes against the batch."""
    ty = ((o.get("evidence") or {}).get("runs") or {}).get("typical") or {}
    if not ty.get("items") or ty.get("time_ms_before") is None or ty.get("time_ms_after") is None:
        return None
    n, before, after = int(ty["items"]), float(ty["time_ms_before"]), float(ty["time_ms_after"])
    return {"items_measured": n, "before_ms": round(before, 3), "after_ms": round(after, 3),
            "saved_per_item_ms": round(max(before - after, 0.0) / n, 4), "time_from": "one run (the fastest of the write runs)"}


def _ms(run: dict | None) -> float:
    return float(((run or {}).get("baseline") or {}).get("duration_ms") or 0)


def member_saving(m: dict) -> dict | None:
    """{items_measured, before_ms, after_ms, saved_per_item_ms} of a member's verified variant on the typical run."""
    r = m.get("result") or {}
    vi = ((m.get("outcome") or {}).get("evidence") or {}).get("variant")
    recs = r.get("variants") or []
    rec = recs[vi] if isinstance(vi, int) and vi < len(recs) else next((x for x in recs if x.get("verdict") == "same_rows_reads_no_more"), None)
    ty = (r.get("runs") or {}).get("typical") or {}
    if not rec or not ty.get("items"):
        return None
    t = ((rec.get("typical") or {}).get("resources") or {}).get("time") or {}
    before = float(t["before"]) if t.get("before") is not None else _ms(ty)
    after = float(t["after"]) if t.get("after") is not None else float(((rec.get("typical") or {}).get("measurement") or {}).get("duration_ms") or 0)
    n = int(ty["items"])
    return {"items_measured": n, "before_ms": round(before, 3), "after_ms": round(after, 3),
            "saved_per_item_ms": round(max(before - after, 0.0) / n, 4), "time_from": "interleaved runs" if t.get("before") is not None else "one run"}


def driver_rows(p: dict, out_dir: Path | None) -> int | None:
    """Rows the loop's driver statement returned at the largest scale, when the loop goes over a query CodeCop measured."""
    loops = p.get("loops") or []
    if not loops or loops[0].get("collection") != "query" or not out_dir:
        return None
    ids = set((p.get("driver") or {}).get("site_ids") or [])
    if not ids:
        return None
    try:
        rank = json.loads((Path(out_dir) / "rank.json").read_text())
        bench = json.loads((Path(out_dir) / "bench.json").read_text())
    except (OSError, ValueError):
        return None
    fids = {c["finding"] for c in rank.get("candidates") or [] if str(c.get("id")) in ids}
    for sc in reversed(bench.get("scales") or []):
        for f in sc.get("findings") or []:
            if f.get("finding") in fids and (f.get("baseline") or {}).get("ok") and "carried_from" not in f:
                return int(f["baseline"].get("result_rows") or 0)
    return None


def _verified_again(o: dict) -> dict:
    """A member this module took out of Fixed on an earlier pass (negligible, or sized by assumption) as the loop benchmark
    left it, so the report's recompute judges it again by the rules now in force; any other outcome as it is."""
    ev = o.get("evidence") or {}
    if isinstance(ev.get("gate_was"), dict):       # moved by the gate (loopgate.py): judged again from what was measured
        o = ev["gate_was"]
        ev = o.get("evidence") or {}
    if o.get("reason") in (NEGLIGIBLE, ASSUMED) and ev.get("verified") and ev.get("worth"):
        was = ev["write_batch"] if isinstance(ev.get("write_batch"), str) else "write_batch_verified" if ev.get("write_batch") else "batch_verified"
        return {"state": "fixed", "reason": was, "next_step": "wrap_the_loop_in_one_transaction" if was == "write_commit_verified" else "batch_the_loop",
                "evidence": {k: v for k, v in ev.items() if k not in ("worth", "verified", "words", "write_batch")}}
    from .loopwrites import rejudge     # a write batch called costlier on noise (loopwrites.costs_more)
    return rejudge(o)


def _driver_limit(p: dict, inventory: dict | None) -> int | None:
    """The literal LIMIT (a page size) of the loop's driver statement, when the code gives one."""
    ids = {str(x) for x in (p.get("driver") or {}).get("site_ids") or []}
    if not ids:
        return None
    got = []
    for s in (inventory or {}).get("call_sites") or []:
        if str(s.get("id")) in ids:
            m = LIMIT_RX.search(str(s.get("sql") or "").strip())
            if m:
                got.append(int(m.group(1)))
    return max(got) if got and len(got) == len(ids) else None


def _expected_items(p: dict, root, out_dir) -> tuple[int, str] | None:
    """(rows, entry id) of an active learnings `expect` entry about the loop's file (not about a table) with a row count."""
    loop = (p.get("loops") or [None])[0] or {}
    if not loop.get("file"):
        return None
    try:
        from . import learnings
        st = learnings.reader(Path(root) if root else None, Path(out_dir) if out_dir else None)
        entries = st.entries() if st is not None else []
    except Exception:       # noqa: BLE001 -- a note is never worth a failed report
        return None
    for e in entries:
        val = e.get("value") or {}
        if e.get("status") != "active" or e.get("kind") != "expect" or not (val.get("rows") or val.get("items")):
            continue
        if learnings.about_targets(e, "table"):
            continue
        if learnings.matches(e, files=[loop["file"]]):
            return int(e["value"].get("items") or e["value"]["rows"]), e["id"]
    return None


def loop_items(p: dict, out_dir, inventory: dict | None = None, root=None) -> tuple[int | None, str]:
    """How many items the loop sees, from the code or the data only: (n, where it comes from), or (None, "") when nothing
    says (the loop is then sized by assumption, never judged on an invented count)."""
    n = driver_rows(p, Path(out_dir) if out_dir else None)
    if n:
        return n, "the driver's rows at the largest scale"
    n = _driver_limit(p, inventory)
    if n:
        return n, f"the driver statement's LIMIT {n}"
    got = _expected_items(p, root, out_dir)
    if got:
        return got[0], f"a learnings expect entry ({got[1]})"
    from . import ctxgate, expected     # what the code states (context.py): a page size, no pagination, a cap
    page = ctxgate.loop_cap(root, out_dir, (p.get("loops") or [None])[0])
    if page and page[0]:
        return page[0], f"the code's bound ({page[1]})"
    if page:        # nothing pages the list: every row, sized at the assumed count ([expect.defaults] items)
        n = int(expected.DEFAULTS["items"])
        return n, f"{page[1]}; sized at the assumed {n:,} items"
    return None, ""


def sizing_words(worth: dict) -> str:
    """The sentence a loop sized by assumption carries wherever its verdict is shown."""
    at = worth.get("saved_ms_at") or {}
    sizes = ", ".join(f"{float(v):,.2f} ms at {int(k):,}" for k, v in at.items())
    return (f"verified, sized by assumption: saves {float(worth.get('saved_per_item_ms') or 0):.3f} ms per item ({sizes} items); "
            "how many items the loop sees is not known (no measured driver, no LIMIT, no expect note)"
            + (f"; est. matters from ~{int(worth['matters_from']['items']):,} items (linear in items)"
               if int((worth.get("matters_from") or {}).get("items") or 0) > 1 else ""))


def _matters_from(worth: dict, cfg: dict, known: bool) -> None:
    """From how many items the batch's saving reaches the threshold (mattersfrom.for_loop): an estimate, never a verdict."""
    from . import mattersfrom
    mf = mattersfrom.for_loop(worth, cfg, known)
    if mf:
        worth["matters_from"] = mf


def refills_scope(p: dict, inventory: dict | None) -> bool:
    """A write loop that puts back a whole scope of a table: earlier in the member's function, outside the loop, a DELETE
    of that table (or of a table named at run time) fixes only columns the member writes too (`WHERE tenant_id=$1`, then
    one INSERT per item with tenant_id). The items are then every row of that scope, so a plausible small count is not
    assumed."""
    from . import patterns as P
    loop = (p.get("loops") or [None])[0] or {}
    if p.get("kind") != "per_item_write" or not loop.get("file"):
        return False
    sites = (inventory or {}).get("call_sites") or []
    by_id = {str(s.get("id")): s for s in sites}
    for m in p.get("members") or []:
        if int(m.get("hop") or 0) != 0 or m.get("statement") not in ("insert", "upsert"):
            continue
        sql = str((by_id.get(str(m.get("site_id"))) or {}).get("sql") or "").lower()
        tables = {P._bare_table(t) for t in m.get("tables") or []}
        for s in sites:
            if s.get("statement") != "delete" or s.get("file") != m.get("file") or s.get("symbol") != m.get("symbol") \
                    or not int(loop.get("line") or 0) > int(s.get("line") or 0):
                continue
            named = {P._bare_table(t) for t in s.get("tables") or []}
            if not (named & tables or any("«" in t for t in named)):
                continue
            eq = P._write_shape(s).get("eq") or []
            if not eq:      # a table named at run time does not parse: the columns its WHERE sets to a parameter
                where = re.split(r"\bWHERE\b", str(s.get("sql") or ""), maxsplit=1, flags=re.I)
                eq = [c.lower() for c in PARAM_EQ.findall(where[1])] if len(where) == 2 else []
            if eq and all(re.search(r"\b%s\b" % re.escape(c), sql) for c in eq):
                return True
    return False


def _member_sql(m: dict, inventory: dict | None) -> list[str]:
    by_id = {str(s.get("id")): s for s in (inventory or {}).get("call_sites") or []}
    s = by_id.get(str(m.get("site_id")))
    return [s.get("sql") or ""] if s else []


def apply(loops_doc: dict, patterns_doc: dict | None, root=None, out_dir=None, inventory: dict | None = None,
          settings: dict | None = None) -> dict:
    """Change, in place, the outcomes of verified loop members (and their patterns) the rules above take out of Fixed.
    Returns counts per reason."""
    from . import loopbench
    cfg = _settings(settings)
    by_fp = {p.get("fingerprint"): p for p in (patterns_doc or {}).get("patterns") or []}
    counts = {REASON: 0, NEGLIGIBLE: 0, ASSUMED: 0, "kept": 0}
    for e in loops_doc.get("patterns") or []:
        p = by_fp.get(e.get("fingerprint")) or {}
        body = loop_body(root, (p.get("loops") or [None])[0]) if root else ""
        items, basis = loop_items(p, out_dir, inventory, root)
        refills = refills_scope(p, inventory)       # the loop writes back a whole scope it emptied: no plausible small count
        changed = False
        for m in e.get("members") or []:
            o = _verified_again(m.get("outcome") or {})
            if o is not m.get("outcome"):
                m["outcome"] = o
                changed = True
            if o.get("state") != "fixed" or o.get("reason") not in ("batch_verified", "write_batch_verified", "write_commit_verified"):
                continue
            write = o.get("reason") != "batch_verified"
            more = [] if write else does_more(body, _member_sql(m, inventory))     # write batches: loopwrites.tradeoffs said it
            if more:
                m["outcome"] = {"state": "blocked", "reason": REASON, "next_step": "read_the_loop_by_hand",
                                "evidence": {**(o.get("evidence") or {}), "does": more, "reads_alone": "batch_verified",
                                             "words": "; ".join(WORDS[c] for c in more)}}
                counts[REASON] += 1
                changed = True
                continue
            s = write_saving(o) if write else member_saving(m)
            if s is None:
                continue
            tag = {"write_batch": o["reason"] if o["reason"] != "write_batch_verified" else True} if write else {}
            plausible = int(cfg.get("loop_plausible_items") or 0)
            if not items and plausible and not refills and s["saved_per_item_ms"] * plausible < float(cfg["negligible_saved_ms"]):
                # small even at a plausible count: set aside at that count, not a question for the owner
                worth = {**s, "items": plausible, "items_basis": f"assumed: a plausible {plausible} items (loop_plausible_items)",
                         "saved_ms": round(s["saved_per_item_ms"] * plausible, 3), "sized_by_assumption": True,
                         "thresholds": {"negligible_saved_ms": cfg["negligible_saved_ms"], "loop_plausible_items": plausible}}
                _matters_from(worth, cfg, False)
                m["outcome"] = {"state": "nothing_to_gain", "reason": NEGLIGIBLE, "next_step": "none",
                                "evidence": {**(o.get("evidence") or {}), "worth": worth, "verified": True, **tag}}
                counts[NEGLIGIBLE] += 1
                changed = True
                continue
            if not items:
                # nothing says how many items the loop sees: the gain per item and at a few sizes, judged on none of them
                worth = {**s, "items": None, "items_basis": "not known", "sized_by_assumption": True,
                         "saved_ms_at": {str(k): round(s["saved_per_item_ms"] * k, 3) for k in SIZES_SHOWN},
                         "thresholds": {"negligible_saved_ms": cfg["negligible_saved_ms"]}}
                _matters_from(worth, cfg, False)
                m["outcome"] = {"state": "not_judged", "reason": ASSUMED, "next_step": "count_the_loop_items",
                                "evidence": {**(o.get("evidence") or {}), "worth": worth, "verified": True, **tag,
                                             "words": sizing_words(worth)}}
                counts[ASSUMED] += 1
                changed = True
                continue
            saved = s["saved_per_item_ms"] * items
            worth = {**s, "items": items, "items_basis": basis, "saved_ms": round(saved, 3),
                     "thresholds": {"negligible_saved_ms": cfg["negligible_saved_ms"]}}
            if saved < float(cfg["negligible_saved_ms"]):
                _matters_from(worth, cfg, basis.startswith("a learnings expect"))
                m["outcome"] = {"state": "nothing_to_gain", "reason": NEGLIGIBLE, "next_step": "none",
                                "evidence": {**(o.get("evidence") or {}), "worth": worth, "verified": True, **tag}}
                counts[NEGLIGIBLE] += 1
                changed = True
            else:
                m["outcome"] = {**o, "evidence": {**(o.get("evidence") or {}), "worth": worth}}
                counts["kept"] += 1
        if changed or e.get("outcome", {}).get("state") == "fixed":
            e["outcome"] = _pattern_outcome(e, p, cfg)
        from . import loopcount     # a problem on a loop the code bounds small, or in a script run by hand: low value
        if loopcount.set_aside(e, p, root, out_dir, inventory, settings):
            counts[e["outcome"]["reason"]] = counts.get(e["outcome"]["reason"], 0) + 1
    loops_doc["outcomes"] = loopbench.summarize(loops_doc.get("patterns") or [])
    loops_doc["worth"] = counts
    return counts


def _pattern_outcome(e: dict, p: dict, cfg: dict) -> dict:
    """The pattern's outcome from its members, by loopbench's own rule (the worst member's reason decides)."""
    from . import loopbench
    members = [m for m in e.get("members") or [] if m.get("outcome")]
    if not members or not p:
        return e.get("outcome") or {}
    return loopbench.pattern_outcome(p, members, loopbench.settings_of(None), e.get("engine") or None)


def reweigh_file(out_dir: Path, root, settings: dict | None = None) -> dict | None:
    """loops.json in `out_dir` judged again by these rules (the report's recompute). None when there is none."""
    from . import loopbench
    doc = loopbench.load(out_dir)
    if not doc:
        return None
    try:
        pats = json.loads((Path(out_dir) / "patterns.json").read_text())
    except (OSError, ValueError):
        pats = None
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        inv = None
    counts = apply(doc, pats, root, out_dir, inv, settings)
    (Path(out_dir) / loopbench.FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str))
    return counts
