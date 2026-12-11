"""The live scan page's events (docs/internal/live-scan-events.md is the contract: names change there first).

The CLI already sends stage events (live.py); this adds the ones the scan page reads:

  run.parts, run.estimate       once, when the scan's shape and budget are known (scan_shape)
  pass.started / .progress / .finished
                                every pass of every part: the database (sandbox start, fill, measure, try fixes, the large
                                tenant, the agent's ranking and table sizes), the code (reading, the hunts, finders,
                                reading more, proofs), each other kind (its rules, its questions, its check), the final
                                check and the report
  result.measured, result.checked
                                a result headed for the final check, and the final check's verdict on it (sceptic.apply)
  coverage.flow                 per part, after each report: found, readable, checked, agent read, measured, proven, and
                                what was not checked by reason

Every event goes out as stage `run`, status `progress` (the server's stage list is fixed and a run's state follows its
`started`/`finished`/`failed` events: these must not move it). Messages are plain words: no finding ids, no step keys.

Progress is throttled per pass (`[live]` in codecop.toml): one event when both `progress_every_s` have passed and the
count moved by `progress_change` of its total (whichever comes later); started, finished and result events go out at
once. A pass that is open longer than `heartbeat_s` without an event sends its last counts again (a thread), so the
page's "Latest" line is never older than that while a pass runs. Counts are absolute, never deltas.

Nothing here may fail or slow a scan: every public function swallows its own errors.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import threading
import time
from pathlib import Path

SETTINGS = {
    "progress_every_s": 15.0,   # at most one progress event per pass this often...
    "progress_change": 0.10,    # ...and only once the count moved by this share of its total
    "heartbeat_s": 60.0,        # an open pass silent this long sends its counts again
    "estimate_low_s_per_file": 0.2,     # the first time-left band from the file count (no earlier scan of this out dir)
    "estimate_high_s_per_file": 3.0,
    "estimate_floor_low_s": 30.0,
    "estimate_floor_high_s": 1800.0,
    "estimate_last_low": 0.6,   # the band around the last scan's duration
    "estimate_last_high": 1.6,
}

SINK = None         # callable(stage, status, type, message, data): set by cli (LIVE.emit)
ENGINE = ""         # the database this run measures (data.engine of database events)
OUT_DIR: Path | None = None

# part keys of the contract; `frontend` (scanparts) is `ui` here
PARTS = ("database", "code", "llm", "ui", "final_check")
PART_WORDS = {"database": "Database", "code": "Code", "llm": "LLM calls", "ui": "UI", "final_check": "Final check"}
# stage -> (part, pass, label) for the stages that are one pass each; discover's part is decided at the time
STAGE_PASS = {"discover": ("code", "reading", "Reading the code"), "rank": ("database", "rank", "Judging queries"),
              "profile": ("database", "profile", "Estimating table sizes"),
              "report": ("final_check", "report", "Writing up the results")}
# a kind's three steps (kinds/pipeline.run_kind) -> pass key and label; other kinds: <kind>_rules, _ask, _check
KIND_STEPS = {
    "llm": {"find": ("llm_extract", "Reading model calls"), "ask": ("llm_ask", "Asking about model calls"),
            "verify": ("llm_check", "Checking model calls")},
    "ui": {"find": ("ui_inventory", "Listing interactive elements"), "ask": ("ui_render", "Rendering and reviewing pages"),
           "verify": ("ui_probe", "Probing the pages")},
}
STEP_WORDS = {"find": "Reading", "ask": "Asking about", "verify": "Checking"}
# a table that stopped short of its target, as the page says it (testdata.STOP_REASONS codes when that module has them)
STOP_WORDS = {"duplicate_key": "duplicate key", "value_not_accepted": "a value the column does not accept",
              "depends_on_table": "needs rows in a table that stayed small", "took_too_long": "took too long to generate",
              "not_needed": "no query needed it", "disk": "not enough room in the test database",
              "memory": "not enough memory in the test database", "byte_cap": "its size cap was reached",
              "no_profile": "nothing says how its data looks", "no_rows": "the load produced no rows",
              "sandbox_stopped": "the test database stopped", "fewer_rows": "fewer rows than planned",
              "load_failed": "the load failed", "not_built": "the load failed"}
# coverage reason codes -> the contract's not-checked reasons
NOT_CHECKED = {"budget": "budget", "not_run": "budget", "no_answer": "budget", "time": "not_reached",
               "not_reached": "not_reached", "pass_limit": "not_reached", "no_payoff": "not_reached", "read_once": "not_reached",
               "pr_scope": "not_in_scan", "area_scope": "not_in_scan", "part_not_asked": "not_in_scan",
               "no_reader": "could_not_read", "library_not_read": "could_not_read", "no_site": "could_not_read",
               "missed_by_discovery": "could_not_read", "no_statement_text": "could_not_read", "run_time_parts": "could_not_read",
               "does_not_plan": "could_not_read", "parse_error": "could_not_read",
               "sandbox_could_not_run": "could_not_run", "parameters_match_no_rows": "could_not_run",
               "table_not_built": "could_not_run", "no_proof_route": "could_not_run",
               "write_has_run_time_parts": "could_not_read", "table_not_pulled": "could_not_run",
               "write_touches_no_rows": "could_not_run", "other_engine": "not_in_scan",
               "measured_not_reviewed": "budget", "budget_reached": "budget", "time_budget": "budget",
               "variants_not_asked": "budget", "select_never_asked": "budget", "asked_no_outcome": "budget",
               "over_max_statements": "not_reached", "write_over_max": "not_reached", "write_other_engine": "not_in_scan"}
# a statement's reason not named above: by the funnel stage it stopped before (coverage_reasons)
STAGE_NOT_CHECKED = {"obtained": "could_not_read", "plans": "could_not_read", "runs": "could_not_run"}
NOT_CHECKED_WORDS = {"budget": "not reached within the budget", "could_not_read": "could not be read",
                     "could_not_run": "could not be run", "not_reached": "not reached", "not_in_scan": "not in this scan",
                     "other": "other reasons"}


class _Pass:
    __slots__ = ("part", "key", "label", "unit", "done", "total", "sent_done", "last_emit", "started", "counts", "current")

    def __init__(self, part: str, key: str, label: str, unit: str, total, counts: dict, now: float):
        self.part, self.key, self.label, self.unit = part, key, label, unit
        self.done, self.total, self.sent_done = 0, total, 0
        self.last_emit = self.started = now
        self.counts, self.current = counts, None


_lock = threading.RLock()
_passes: dict[tuple[str, str], _Pass] = {}
_sent: dict[str, set] = {"measured": set(), "checked": set()}
_thread: dict = {"pid": 0, "stop": None}
_bench: dict = {"cands": {}, "base_ms": {}, "seen": {}}
clock = time.monotonic


def configure(config: dict | None) -> None:
    """`[live]` of codecop.toml over the defaults; a value that is not a positive number keeps its default."""
    try:
        for k, v in ((config or {}).get("live") or {}).items():
            if k in SETTINGS and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                SETTINGS[k] = float(v)
    except AttributeError:
        pass


def reset() -> None:
    with _lock:
        _passes.clear()
        for s in _sent.values():
            s.clear()
        _bench["cands"], _bench["base_ms"] = {}, {}


def _emit(type_: str, message: str, data: dict) -> None:
    sink = SINK
    if sink is None:
        return
    if ENGINE and data.get("part") == "database" and "engine" not in data:
        data["engine"] = ENGINE
    try:
        sink("run", "progress", type_, (message or "")[:200], data)
    except Exception:       # noqa: BLE001 -- the page is told less, the scan goes on
        pass


def _safe(fn):
    @functools.wraps(fn)
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception:   # noqa: BLE001
            return None
    return inner


# ---- passes ---------------------------------------------------------------------------------------------------------

def _of(p: _Pass) -> str:
    if p.total:
        return f"{p.label}: {p.done:,} of {p.total:,} {p.unit}".rstrip()
    return f"{p.label}: {p.done:,} {p.unit}".rstrip() if p.done else p.label


def _progress_event(p: _Pass, now: float) -> None:
    data = {"part": p.part, "pass": p.key, "done": p.done, "total": p.total, "unit": p.unit}
    if p.current:
        data["current"] = p.current
    p.last_emit, p.sent_done = now, p.done
    _emit("pass.progress", _of(p), data)


@_safe
def start(part: str, key: str, label: str = "", total: int | None = None, unit: str = "", counts: dict | None = None) -> None:
    """A pass begins (again: a pass already open is finished first, so every started has its finished)."""
    _heartbeat_thread()
    with _lock:
        if (part, key) in _passes:
            finish(part, key)
        p = _Pass(part, key, label or key.replace("_", " ").capitalize(), unit, total, dict(counts or {}), clock())
        _passes[(part, key)] = p
    data = {"part": part, "pass": key, "label": p.label, **({"items_total": total} if total is not None else {}),
            **({"unit": unit} if unit else {}), "counts": p.counts}
    _emit("pass.started", p.label + (f": {total:,} {unit}" if total else ""), data)


@_safe
def progress(part: str, key: str, done: int, total: int | None = None, unit: str = "", current: dict | None = None,
             force: bool = False) -> None:
    """Absolute counts of an open pass (one that is not open is started). Throttled: see the module's doc."""
    with _lock:
        p = _passes.get((part, key))
        if p is None:
            start(part, key, total=total, unit=unit)
            p = _passes.get((part, key))
            if p is None:
                return
        p.done = max(int(done or 0), p.done)        # never backwards
        if total is not None:
            p.total = max(int(total), p.done)
        if unit:
            p.unit = unit
        if current:
            p.current = {k: v for k, v in current.items() if v not in (None, "")}
        now = clock()
        moved = (p.done - p.sent_done) / p.total if p.total else 1.0
        if force or (now - p.last_emit >= SETTINGS["progress_every_s"] and moved >= SETTINGS["progress_change"]):
            _progress_event(p, now)


@_safe
def finish(part: str, key: str, counts: dict | None = None) -> None:
    with _lock:
        p = _passes.pop((part, key), None)
    if p is None:
        return
    counts = {**p.counts, **(counts or {})}
    data = {"part": part, "pass": key, "label": p.label, **({"items_total": p.total} if p.total is not None else {}),
            "counts": {**counts, **({"done": p.done} if p.done else {})}, "duration_s": round(clock() - p.started, 1)}
    _emit("pass.finished", f"{p.label}: done", data)


@_safe
def close(part: str | None = None, keys: tuple = ()) -> None:
    """Finish the open passes (of a part, of these keys): a stage that ended or stopped leaves none open."""
    with _lock:
        todo = [k for k in _passes if (part is None or k[0] == part) and (not keys or k[1] in keys)]
    for part_, key in todo:
        finish(part_, key)


def is_open(part: str, key: str) -> bool:
    with _lock:
        return (part, key) in _passes


class passing(contextlib.ContextDecorator):
    """`with passing("code", "finders", "Checking known risk places"):` or as a decorator: started and finished, whatever
    the body raises."""

    def __init__(self, part: str, key: str, label: str = "", unit: str = ""):
        self.part, self.key, self.label, self.unit = part, key, label, unit

    def __enter__(self):
        start(self.part, self.key, self.label, unit=self.unit)
        return self

    def __exit__(self, *exc):
        finish(self.part, self.key)
        return False


def _beat(stop: threading.Event) -> None:
    while not stop.wait(min(5.0, SETTINGS["heartbeat_s"] / 4)):
        now = clock()
        with _lock:
            stale = [p for p in _passes.values() if now - p.last_emit >= SETTINGS["heartbeat_s"]]
            for p in stale:
                _progress_event(p, now)


def _heartbeat_thread() -> None:
    """One daemon thread per process (a forked engine process starts its own)."""
    if _thread["pid"] == os.getpid():
        return
    _thread["pid"] = os.getpid()
    stop = threading.Event()
    _thread["stop"] = stop
    threading.Thread(target=_beat, args=(stop,), name="livescan-heartbeat", daemon=True).start()


def _after_fork() -> None:
    """A forked engine process: a lock the parent's heartbeat thread held at the fork would never be released here."""
    global _lock
    _lock = threading.RLock()
    _thread["pid"] = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def stop_heartbeat() -> None:
    if _thread.get("stop") is not None:
        _thread["stop"].set()
    _thread["pid"] = 0


# ---- parts ----------------------------------------------------------------------------------------------------------

def part_of_kind(kind: str) -> str:
    """A kind of finding's part on the page: `llm` and `ui` have their own, the rest follow scanparts."""
    if kind in ("llm", "ui"):
        return kind
    from . import scanparts
    part = scanparts.part_of_kind(kind)
    return "ui" if part == "frontend" else part


def part_of_step(step: str | None) -> str:
    """An agent step's part (run.agent.progress)."""
    step = step or ""
    if step == "review":
        return "final_check"
    if step.startswith("kind_"):
        return part_of_kind(step[5:])
    if step.startswith("ui_"):
        return "ui"
    from . import scanparts
    part = scanparts.part_of_step(step)
    return "ui" if part == "frontend" else part or "code"


def kind_step(kind: str, step: str) -> tuple[str, str, str]:
    """(part, pass, label) of one step of a kind's stage (find, ask, verify)."""
    from .kinds import get as kind_of
    got = (KIND_STEPS.get(kind) or {}).get(step)
    if got is None:
        try:
            label = getattr(kind_of(kind), "label", "") or kind
        except Exception:   # noqa: BLE001
            label = kind
        suffix = {"find": "rules", "ask": "ask", "verify": "check"}[step]
        got = (f"{kind}_{suffix}", f"{STEP_WORDS[step]} {label.lower()}")
    return (part_of_kind(kind), *got)


# ---- stages (cli._event) --------------------------------------------------------------------------------------------

@_safe
def observe(stage: str, status: str, name: str, data: dict | None) -> None:
    """The stage events cli sends: a stage that is one pass opens and closes it; the scan's end closes what is open."""
    if stage == "run" and status in ("finished", "failed"):
        close()
        return
    if stage == "run" and name == "agent.plan":
        close(keys=("plan",))       # cli opens it after the first look; the plan is made
    got = STAGE_PASS.get(stage)
    if got is None or status not in ("started", "finished", "failed") or (data or {}).get("from_disk"):
        return
    part, key, label = got
    if stage == "discover":
        part = _reading_part()
    if status == "started":
        start(part, key, label)
    else:
        finish(part, key, {k: v for k, v in (data or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
               | ({"stopped": True} if status == "failed" else {}))
    if stage == "report" and status == "finished" and OUT_DIR is not None:
        coverage_flows(OUT_DIR)


_SHAPE: dict = {"parts": {}}


def _reading_part() -> str:
    """Discovery reads the code for every part: it is the code part's pass unless the scan has no code part."""
    from . import scanparts
    on = scanparts.active()
    return "database" if on and "code" not in on and "database" in on else "code"


@_safe
def scan_shape(out_dir: Path, kinds: list[str], engine: str, budget_usd: float | None, budget_basis: str | None,
               no_agent: bool, review_on: bool) -> None:
    """run.parts and run.estimate, once the parts and the budget are known."""
    global ENGINE, OUT_DIR
    ENGINE, OUT_DIR = engine or "", Path(out_dir)
    parts = {}
    on = {part_of_kind(k) for k in kinds or []}
    for part in PARTS[:4]:
        parts[part] = "in_scan" if part in on else "not_in_scan"
    parts["final_check"] = "in_scan" if review_on and not no_agent else "not_in_scan"
    why = {p: "" if s == "in_scan" else ("the final check runs only when the scan has a budget" if p == "final_check" and no_agent
                                          else "the final check is turned off in settings" if p == "final_check"
                                          else "not chosen for this scan") for p, s in parts.items()}
    _SHAPE["parts"] = parts
    multi = bool(budget_basis) and (Path(out_dir).parent / "engines.json").exists()
    _emit("run.parts", f"{sum(1 for s in parts.values() if s == 'in_scan')} parts in this scan",
          {"parts": [{"part": p, "state": s, "reason": why[p]} for p, s in parts.items()], "engines": [engine] if engine else [],
           "budget_usd_scan": None if no_agent else budget_usd,
           # a multi-engine scan's engines spend one budget one after the other: no fixed share
           "engine_share": None if multi else (1.0 if budget_usd is not None and not no_agent else None)})
    est = estimate(out_dir)
    if est:
        _emit("run.estimate", f"About {_mins(est['low_s'])} to {_mins(est['high_s'])} "
              + ("(from the last scan)" if est["basis"] == "last_scan" else "(from the number of files)"), est)


def _mins(s: float) -> str:
    return "1 min" if s < 90 else f"{round(s / 60):,} min" if s < 5400 else f"{s / 3600:.1f} h"


def estimate(out_dir: Path) -> dict | None:
    """{low_s, high_s, basis}: around this out dir's last scan duration (timings.json, written at a scan's end), else from
    the server file count discovery found. Wide on purpose; the server tightens it from progress."""
    try:
        last = float(json.loads((Path(out_dir) / "timings.json").read_text()).get("total_s") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        last = 0.0
    if last > 0:
        return {"low_s": round(last * SETTINGS["estimate_last_low"]), "high_s": round(last * SETTINGS["estimate_last_high"]),
                "basis": "last_scan", "last_s": round(last)}
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
        files = int((inv.get("summary") or {}).get("files_scanned") or inv.get("files_scanned") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        files = 0
    if not files:
        return None
    return {"low_s": round(SETTINGS["estimate_floor_low_s"] + files * SETTINGS["estimate_low_s_per_file"]),
            "high_s": round(SETTINGS["estimate_floor_high_s"] + files * SETTINGS["estimate_high_s_per_file"]),
            "basis": "file_count", "files": files}


# ---- the database part: the bench's own events (bench.run on_event) ----------------------------------------------------

@_safe
def bench_started(rank: dict | None) -> None:
    _bench["cands"] = {c.get("finding"): c for c in (rank or {}).get("candidates") or [] if isinstance(c, dict)}
    _bench["tables"] = len((rank or {}).get("table_definitions") or [])
    start("database", "sandbox", "Starting the test database")


@_safe
def bench_finished() -> None:
    close("database", ("sandbox", "fill", "measure", "try_fixes", "large_tenant"))


def _site(c: dict) -> str:
    s = c.get("site") if isinstance(c.get("site"), dict) else {}
    return f"{s['file']}:{s.get('line') or 0}" if s.get("file") else ""


def _title(c: dict) -> str:
    t = " ".join(str(c.get("title") or "").split())
    return (t[:117] + "...") if len(t) > 120 else t or "a query"


def _ms(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    return "under 0.1 ms" if v < 0.1 else f"{v:,.1f} ms" if v < 1000 else f"{v / 1000:,.1f} s"


def _fill(counts: dict) -> None:
    _bench["seen"]["fill"] = set()
    start("database", "fill", "Filling the test database", total=_bench.get("tables") or counts.get("tables"), unit="tables",
          counts={"pass": "full" if float(counts.get("fraction") or 1) >= 1 else "tenth"})


def table_facts(entry: dict, fraction) -> dict:
    """target_rows, pass (tenth or full) and stopped_reason of one loaded table (bench.load_tables' entry)."""
    try:
        from . import testdata
        stop_of = getattr(testdata, "stop_of", None)        # the saved test data's own reasons, where that module has them
        ms = entry.get("memory_scaled") or {}
        rows = int(entry.get("rows") or 0)
        target = int(entry.get("planned_rows") or entry.get("reduced_from") or ms.get("rows_planned")
                     or (rows + int(entry.get("rows_lost") or 0)) or 0) or None
        if stop_of is not None:
            code = stop_of(entry)[0]
        elif not entry.get("ok"):
            err = str(entry.get("error") or "").lower()
            code = ("duplicate_key" if "unique" in err or "duplicate" in err else "took_too_long" if "time" in err
                    else "no_profile" if "no data profile" in err else "no_rows" if "produced no rows" in err
                    else "depends_on_table" if "foreign key" in err or "follow" in err
                    else "value_not_accepted" if any(w in err for w in ("invalid", "out of range", "cannot parse", "value"))
                    else "load_failed")
        elif target and rows < target * 0.98:
            code = ("duplicate_key" if entry.get("rows_lost") else "memory" if ms else "disk" if entry.get("reduced_from")
                    else "byte_cap" if entry.get("byte_capped") else "fewer_rows")
        else:
            code = ""
        return {"target_rows": target, "pass": "full" if float(fraction or 1) >= 1 else "tenth",
                **({"stopped_reason": STOP_WORDS.get(code, code.replace("_", " "))} if code else {})}
    except Exception:       # noqa: BLE001
        return {}


@_safe
def bench_event(name: str, label: str, counts: dict) -> tuple[str, dict]:
    """One bench event as it is sent: its message in plain words (no finding ids), its data with what the page shows
    (tables, site, times as written and with the fix, same result), and the passes it opens or moves."""
    counts = dict(counts or {})
    c = _bench["cands"].get(counts.get("finding")) or {}
    if name == "scale_started":
        close("database", ("sandbox", "fill", "measure", "try_fixes"))
        _fill(counts)
    elif name == "table_loaded":
        # a scale loads its tables in groups, each measured before the next loads: the pass stays open for the scale and
        # counts distinct tables (the bench's own done/total restart with each group)
        if not is_open("database", "fill"):
            _fill(counts)
        seen = _bench["seen"].setdefault("fill", set())
        seen.add(counts.get("table"))
        progress("database", "fill", len(seen), max(_bench.get("tables") or 0, len(seen)) or None, "tables",
                 current={"table": counts.get("table")})
        label = f"{counts.get('table')}: {int(counts.get('rows') or 0):,} rows" + (
            f" of {counts['target_rows']:,}" if counts.get("target_rows") and counts["target_rows"] != counts.get("rows") else "") + (
            f" · stopped early: {counts['stopped_reason']}" if counts.get("stopped_reason") else "")
    elif name in ("baseline", "variant"):
        tables = [str(t) for t in c.get("tables") or []][:12]
        counts.update(tables=tables, site=_site(c))
        key = "measure" if name == "baseline" else "try_fixes"
        total = max(len(_bench["cands"]), int(counts.get("candidates") or 0)) or None
        if not is_open("database", key):
            _bench["seen"][key] = set()
            start("database", key, "Measuring queries" if key == "measure" else "Trying fixes", total=total, unit="queries")
        seen = _bench["seen"].setdefault(key, set())
        seen.add(counts.get("finding"))
        # distinct queries of this scale: the bench's own candidate index restarts with each load group
        progress("database", key, len(seen), total, "queries",
                 current={"query": _title(c), "file": counts["site"], "table": ", ".join(tables[:3])})
        if name == "baseline":
            counts["ms_as_written"] = _bench["base_ms"][counts.get("finding")] = counts.get("duration_ms")
            label = f"Measured as written: {_title(c)}" + (f" ({_ms(counts['ms_as_written'])})" if counts.get("ms_as_written") is not None else "") \
                if counts.get("ok") else f"Could not run as written: {_title(c)}"
        else:
            counts.update(ms_as_written=_bench["base_ms"].get(counts.get("finding")), ms_with_fix=counts.get("duration_ms"), same_result=counts.get("results_match"))
            word = {"win": "faster, same result", "mixed": "faster, sameness not shown", "slower": "slower",
                    "no_change": "no real change", "rejected": "different result", "failed": "could not run",
                    "untested": "not tested"}.get(str(counts.get("verdict")), str(counts.get("verdict") or "").replace("_", " "))
            label = f"With the fix: {_title(c)}: {word}" + (
                f" ({_ms(counts['ms_as_written'])} → {_ms(counts['ms_with_fix'])})"
                if counts.get("ms_as_written") is not None and counts.get("ms_with_fix") is not None else "")
    elif name in ("tenant_size", "tenant_progress"):
        if not is_open("database", "large_tenant"):
            start("database", "large_tenant", "Measuring one large customer's data", total=counts.get("total"), unit="queries")
        if name == "tenant_progress":
            progress("database", "large_tenant", counts.get("done") or 0, counts.get("total"), "queries",
                     current={"table": counts.get("table")})
            label = f"Large customer: {int(counts.get('done') or 0):,} of {int(counts.get('total') or 0):,} queries done"
        else:
            label = (f"Large customer: {int(counts.get('statements') or 0):,} of {int(counts.get('total') or 0):,} queries "
                     f"measured at {int(counts.get('size') or 0):,} rows")
    return label, counts


# ---- kinds ------------------------------------------------------------------------------------------------------------

@_safe
def kind_step_started(kind: str, step: str, total: int | None = None, unit: str = "") -> None:
    part, key, label = kind_step(kind, step)
    start(part, key, label, total=total, unit=unit or "places")


@_safe
def kind_step_finished(kind: str, step: str, counts: dict | None = None) -> None:
    part, key, _ = kind_step(kind, step)
    finish(part, key, counts)


# ---- results ----------------------------------------------------------------------------------------------------------

def _measure(f: dict) -> tuple[dict | None, dict | None, bool | None]:
    """(before, after, same_result) of a finding's measurement, each {value, unit}."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    p = f.get("proof") if isinstance(f.get("proof"), dict) else {}
    for m in p.get("measures") or []:
        if isinstance(m, dict) and m.get("before") is not None:
            unit = str(m.get("name") or m.get("unit") or "").replace("_", " ")
            after = {"value": m.get("after"), "unit": unit} if m.get("after") is not None else None
            same = (p.get("sameness") or {}).get("held") if isinstance(p.get("sameness"), dict) else None
            return {"value": m.get("before"), "unit": unit}, after, same if isinstance(same, bool) else None
    if ev.get("read_rows") is not None or ev.get("baseline_read_rows") is not None:
        before = ev.get("baseline_read_rows", ev.get("read_rows"))
        after = ev.get("variant_read_rows")
        return ({"value": before, "unit": "rows read"}, {"value": after, "unit": "rows read"} if after is not None else None,
                True if o.get("state") == "fixed" else None)
    return None, None, None


def outcome_of(f: dict) -> str | None:
    """The page's outcome of a measured result headed for the final check (showgate.path_of), or a small gain."""
    from . import showgate
    path = showgate.path_of(f)
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if (f.get("kind") == "llm" and path) or o.get("reason") == "cached_input_reply_not_compared":
        return "cheaper_reply_not_compared"
    if path == "fix":
        return "fix_ready"
    if path == "trade_off":
        return "faster_with_cost"
    if path == "problem":
        return "no_fix_yet"
    if o.get("reason") == "negligible_gain" and showgate.measured(f):
        return "small_gain"
    return None


@_safe
def measured(findings: list[dict]) -> None:
    """result.measured for each measured result headed for the final check, once per result and outcome."""
    for f in findings or []:
        out = outcome_of(f)
        fid = str(f.get("id") or f.get("finding") or "")
        if out is None or not fid or (fid, out) in _sent["measured"]:
            continue
        _sent["measured"].add((fid, out))
        before, after, same = _measure(f)
        site = f.get("site") if isinstance(f.get("site"), dict) else {}
        part = _finding_part(f)
        part = "ui" if part == "frontend" else part
        title = _title(f)
        data = {"id": fid, "part": part, "title": title, "site": f"{site['file']}:{site.get('line') or 0}" if site.get("file") else "",
                "before": before, "after": after, "same_result": same, "outcome": out,
                **({"tables": [str(t) for t in f.get("tables")][:12]} if isinstance(f.get("tables"), list) else {})}
        words = {"fix_ready": "fix ready", "no_fix_yet": "problem found, no fix yet", "faster_with_cost": "faster with a cost",
                 "small_gain": "small gain", "cheaper_reply_not_compared": "cheaper, reply not compared"}[out]
        _emit("result.measured", f"Measured: {title} · {words} · final check pending", data)


CONFIRMED = ("proven",)
REJECT_WORDS = {"set_aside": "not a problem here", "too_small": "too small to matter",
                "not_proven": "part of it was not measured", "no_cheaper": "no cheaper way was found",
                "needs_size": "needs the real size to decide"}


@_safe
def checked(f: dict, verdict: str, outcome: dict | None) -> None:
    """result.checked from the final check (sceptic.apply): confirmed when the review left the result standing, rejected
    with its reason otherwise. Not reviewed (no agent, no money): nothing is sent, the page keeps "final check pending"."""
    fid = str(f.get("id") or f.get("finding") or "")
    if not fid or verdict == "not_reviewed" or (fid, verdict) in _sent["checked"]:
        return
    _sent["checked"].add((fid, verdict))
    ok = verdict in CONFIRMED
    told = (((outcome or {}).get("evidence") or {}).get("review") or {}) if outcome else {}
    reason = "" if ok else REJECT_WORDS.get(verdict, verdict.replace("_", " "))
    note = " ".join(str(told.get("note") or "").split())[:160] if not ok else ""
    _emit("result.checked", f"Final check: {_title(f)} · " + ("confirmed" if ok else f"rejected: {reason}"),
          {"id": fid, "verdict": "confirmed" if ok else "rejected", "reason": reason, **({"note": note} if note else {}),
           "part": part_of_kind(str(f.get("kind") or "query"))})


# ---- coverage ---------------------------------------------------------------------------------------------------------

def _load(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _split(reasons: dict[str, int]) -> list[dict]:
    out: dict[str, int] = {}
    for code, n in reasons.items():
        if n:
            key = NOT_CHECKED.get(code) or STAGE_NOT_CHECKED.get(_stage_of(code), "other")
            out[key] = out.get(key, 0) + int(n)
    return [{"reason": k, "count": n, "words": NOT_CHECKED_WORDS[k]} for k, n in sorted(out.items(), key=lambda kv: -kv[1])]


def _stage_of(code: str) -> str:
    try:
        from . import coverage_reasons
        got = coverage_reasons.REGISTRY.get(code)
        return got.stage if got is not None else ""
    except Exception:   # noqa: BLE001
        return ""


def flows(out_dir: Path) -> dict[str, dict]:
    """part -> {found, readable, checked, agent_read, measured, proven, not_checked} from findings.json and the kinds'
    files: the counts coverage (coverage.py, coverage_checked.py) and the review (sceptic.py) already wrote."""
    from . import showgate
    data = _load(Path(out_dir) / "findings.json") or {}
    repo = ((data.get("coverage") or {}).get("repository") or {}) if isinstance(data, dict) else {}
    funnel = {s.get("stage"): s for s in repo.get("funnel") or [] if isinstance(s, dict)}
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict)]

    def of_part(part: str) -> list[dict]:
        return [f for f in findings if (lambda p: "ui" if p == "frontend" else p)(_finding_part(f)) == part]

    def proven(fs) -> int:
        return sum(1 for f in fs if (f.get("review") or {}).get("verdict") == "proven")

    def measured_(fs) -> int:
        return sum(1 for f in fs if showgate.measured(f))
    out: dict[str, dict] = {}
    on = _SHAPE["parts"] or {}
    if repo and on.get("database", "in_scan") == "in_scan":
        found = int((funnel.get("sites") or {}).get("sites") or repo.get("sites") or 0)
        reasons: dict[str, int] = {}
        for r in repo.get("not_judged") or []:
            reasons[r.get("reason") or "other"] = reasons.get(r.get("reason") or "other", 0) + int(r.get("sites") or 0)
        fs = of_part("database")
        out["database"] = {"found": found, "readable": int((funnel.get("obtained") or {}).get("sites") or found),
                           "checked": int(repo.get("judged") or 0), "agent_read": _agent_read(out_dir),
                           "measured": int(repo.get("judged_measured") or 0), "proven": proven(fs),
                           "not_checked": _split(reasons)}
    checked_ = repo.get("checked") or {}
    code = checked_.get("code") or {}
    if code.get("counted") and on.get("code", "in_scan") == "in_scan":
        total = int(code.get("server_files") or 0)
        readable = sum(int(x.get("files") or 0) for x in code.get("languages") or [] if x.get("reader"))
        read = int(code.get("read") or 0)
        why = next((g.get("code") for g in (checked_.get("top") or {}).get("not_looked_at") or [] if g.get("what") == "code"), "")
        fs = of_part("code")
        out["code"] = {"found": total, "readable": readable, "checked": read, "agent_read": read, "measured": measured_(fs),
                       "proven": proven(fs), "not_checked": _split({"no_reader": max(total - readable, 0),
                                                                     why or "not_reached": max(readable - read, 0)})}
    for kind in ("llm", "ui"):
        doc = _load(Path(out_dir) / "kinds" / f"{kind}.json")
        if not isinstance(doc, dict) or on.get(kind, "in_scan") != "in_scan":
            continue
        fs = [f for f in findings if f.get("kind") == kind] or [f for f in doc.get("findings") or [] if isinstance(f, dict)]
        sites = int(doc.get("sites") or 0)
        cov = doc.get("coverage") if isinstance(doc.get("coverage"), dict) else {}
        unread = {str(r.get("code") or "other"): int(r.get("count") or 0) for r in cov.get("reasons") or [] if isinstance(r, dict)}
        out[kind] = {"found": sites + sum(unread.values()), "readable": sites, "checked": len(doc.get("candidates") or []),
                     "agent_read": int(doc.get("asked") or 0), "measured": measured_(fs), "proven": proven(fs),
                     "not_checked": _split(unread)}
    rv = data.get("review") if isinstance(data.get("review"), dict) else None
    if rv and rv.get("findings"):
        waiting = int(rv.get("not_reviewed") or 0)
        out["final_check"] = {"found": int(rv["findings"]), "readable": int(rv["findings"]),
                              "checked": int(rv["findings"]) - waiting, "agent_read": int(rv.get("asked") or 0) + int(rv.get("reused") or 0),
                              "measured": int(rv["findings"]), "proven": int(rv.get("proven") or 0),
                              "not_checked": _split({"budget" if rv.get("calls") or rv.get("stopped") else "not_run": waiting})}
    return out


def _agent_read(out_dir: Path) -> int:
    """Statements the agent read (rank.json `agent`; none without a rank step)."""
    rank = _load(Path(out_dir) / "rank.json")
    n = rank.get("agent") if isinstance(rank, dict) else 0
    return int(n) if isinstance(n, int) and not isinstance(n, bool) else 0


def _finding_part(f: dict) -> str:
    from . import scanparts
    kind = str(f.get("kind") or "query")
    return kind if kind in ("llm", "ui") else scanparts.part_of_finding(f)


@_safe
def coverage_flows(out_dir: Path) -> None:
    for part, flow in flows(out_dir).items():
        left = sum(r["count"] for r in flow["not_checked"])
        _emit("coverage.flow", f"{PART_WORDS[part]}: {flow['checked']:,} of {flow['found']:,} checked, {flow['proven']:,} proven"
              + (f", {left:,} not checked" if left else ""), {"part": part, **flow})


@_safe
def agent_part(step: str | None) -> str:
    return part_of_step(step)
