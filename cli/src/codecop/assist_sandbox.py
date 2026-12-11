"""The warm sandbox of the assist: the last scan's tables kept loaded on the laptop, stopped when idle.

One keeper process per out dir (`python -m codecop.assist_sandbox keep --out DIR`), started by `codecop sandbox up`,
`sandbox {action: "up"}` or the first quick ask (`[assist] sandbox_warm = "on_demand"`). It:

  1. starts the engine's sandbox container (the bench's own adapter: labelled with the keeper's pid as its owner, no port
     published on the host for PostgreSQL, 127.0.0.1 only where an adapter publishes one);
  2. loads the tables the last scan loaded at its largest scale, from the scan's stored definitions and profile, each
     table at the row count the scan measured on (bench.load_tables, keyed by bench.load_key as the bench keys loads);
     `<out>/assist/sandbox.json` says which tables are loaded at which scale and which are still warming;
  3. measures the queued asks one at a time (assist_quick.py), while instant answers need no sandbox at all;
  4. removes the container and its volume when `codecop sandbox down` asks, when it has been idle for
     `[assist] sandbox_idle_s`, on SIGTERM, or when it fails. A keeper killed outright leaves a container whose owner
     pid is gone: the next sandbox start of any CodeCop run removes it (engines/base.reap_orphans), and `status` and
     `down` remove it at once.

On a runner (`codecop assist serve`, assist_serve.py) the keeper runs in the serving process, and with saved test data
(CODECOP_TESTDATA=hosted) its sandbox starts on the job's copy of the saved database, as a scan's does; it never seals
it. A table whose load key equals the saved one is used as it is; `saved_copy` in the state says how many were.

No container of anyone else is touched: only the one named in this out dir's state file, and only while its owner
label is this keeper's pid.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import assist

STATE = "sandbox.json"
LOCK = "keeper.lock"
LOG = "keeper.log"
STOP = "stop"
QUEUE = "queue"


def _dir(out: Path) -> Path:
    d = Path(out) / assist.DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_state(out: Path) -> dict:
    try:
        return json.loads((_dir(out) / STATE).read_text())
    except (OSError, ValueError):
        return {}


def write_state(out: Path, st: dict) -> None:
    p = _dir(out) / STATE
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    os.replace(tmp, p)


def enqueue(out: Path, ask_id: str) -> None:
    q = _dir(out) / QUEUE
    q.mkdir(exist_ok=True)
    (q / ask_id).write_text(assist.now())


def _alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _container_exists(runtime: str, name: str) -> bool:
    if not runtime or not name:
        return False
    try:
        got = subprocess.run([runtime, "ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.Names}}"], capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return name in got.stdout.split()


def _owner_of(runtime: str, name: str) -> str:
    from .engines.base import OWNER_LABEL
    try:
        got = subprocess.run([runtime, "inspect", "-f", "{{index .Config.Labels \"" + OWNER_LABEL + "\"}}", name], capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return got.stdout.strip()


def _remove_own(st: dict) -> bool:
    """Remove the container this out dir's keeper started, when its keeper is gone. Never another one."""
    from .engines.base import remove_sandbox
    runtime, name = st.get("runtime") or "", st.get("container") or ""
    if not _container_exists(runtime, name):
        return False
    owner = _owner_of(runtime, name)
    if owner and owner != str(st.get("pid")):
        return False            # not ours (a name reused by another run): left alone
    if owner and _alive(owner):
        return False
    return remove_sandbox(runtime, name)


def status(out: Path, settings: dict | None = None) -> dict:
    """What the sandbox is doing now: none | starting | warming | warm | stopping | stopped | failed, with its tables."""
    st = read_state(out)
    if not st:
        return {"state": "none", "detail": "no warm sandbox for this out dir yet: `codecop sandbox up`, or a quick ask starts one"}
    alive = _alive(st.get("pid"))
    if st.get("state") in ("starting", "warming", "warm", "stopping") and not alive:
        removed = _remove_own(st)
        st = {**st, "state": "stopped", "stopped_reason": "the keeper process is gone" + ("; its container was removed" if removed else "")}
        write_state(out, st)
    out_st = {k: st.get(k) for k in ("state", "engine", "version", "container", "pid", "started_at", "warm_at", "stopped_at", "stopped_reason",
                                     "error", "scale", "idle_s", "last_used", "asks_done")}
    tables = st.get("tables") or []
    out_st["tables_loaded"] = sum(1 for t in tables if t.get("ok"))
    out_st["tables_total"] = st.get("tables_total") or len(tables)
    out_st["tables"] = tables
    out_st["warming"] = st.get("warming") or []
    if st.get("state") == "warm" and st.get("last_used") and st.get("idle_s"):
        left = float(st["idle_s"]) - (time.time() - float(st["last_used"]))
        out_st["idle_stop_in_s"] = max(round(left), 0)
    out_st = {k: v for k, v in out_st.items() if v is not None}
    return out_st


def _spawn(out: Path, repo: Path | None) -> int:
    d = _dir(out)
    log = open(d / LOG, "a")
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [sys.executable, "-m", "codecop.assist_sandbox", "keep", "--out", str(Path(out).resolve())]
    if repo is not None:
        cmd += ["--repo", str(Path(repo).resolve())]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, env=env, close_fds=True)
    return proc.pid


def up(out: Path, repo: Path | None = None, wait_s: float = 0.0, settings: dict | None = None) -> dict:
    """Start the keeper unless one is running; wait up to wait_s for it to be warm."""
    st = status(out)
    if st.get("state") in ("starting", "warming", "warm"):
        return st if wait_s <= 0 else _wait(out, wait_s)
    try:
        (_dir(out) / STOP).unlink()
    except OSError:
        pass
    pid = _spawn(out, repo)
    write_state(out, {"state": "starting", "pid": pid, "started_at": assist.now(), "spawned_by": os.getpid()})
    return _wait(out, wait_s) if wait_s > 0 else status(out)


def _wait(out: Path, wait_s: float) -> dict:
    end = time.monotonic() + wait_s
    st = status(out)
    while st.get("state") in ("starting", "warming") and time.monotonic() < end:
        time.sleep(0.5)
        st = status(out)
    return st


def ensure(out: Path, repo: Path | None, settings: dict) -> dict | None:
    """For a quick ask: the sandbox's status, started first when it is not running and the setting allows it."""
    st = status(out)
    if st.get("state") in ("starting", "warming", "warm"):
        return st
    if settings.get("sandbox_warm") == "off":
        return None
    return up(out, repo)


def down(out: Path, timeout_s: float = 120.0) -> dict:
    """Stop the keeper and remove its container; returns the final status. Waits until the container is gone."""
    st = read_state(out)
    if not st:
        return {"state": "none"}
    (_dir(out) / STOP).write_text(assist.now())
    pid = st.get("pid")
    if _alive(pid):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
    end = time.monotonic() + timeout_s
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.3)
    if _alive(pid):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass
        time.sleep(0.5)
    st = read_state(out)
    if _container_exists(st.get("runtime") or "", st.get("container") or ""):
        _remove_own(st)
    st = read_state(out)
    if st.get("state") not in ("stopped", "failed"):
        st = {**st, "state": "stopped", "stopped_at": assist.now(), "stopped_reason": st.get("stopped_reason") or "down"}
        write_state(out, st)
    left = _container_exists(st.get("runtime") or "", st.get("container") or "")
    return {**status(out), "container_left": left}


# ---- the keeper ------------------------------------------------------------------------------------------------------

def _profile(ctx: assist.Context, names: list[str]) -> tuple[dict, dict[str, int], int]:
    """The scan's stored profile, each table's rows as the scan's largest scale planned them; (profile, keep_rows, max_rows)."""
    by = {assist.short(t["name"]): dict(t) for t in ctx.profile}
    keep: dict[str, int] = {}
    tables = []
    for n in names:
        d = ctx.definitions[n]
        bt = ctx.bench_tables.get(n) or ctx.sandbox_tables.get(n) or {}
        target = int(bt.get("target_rows") or bt.get("rows") or 0)
        p = by.get(n)
        if p is not None:
            p = {**p, "name": d["name"]}
            if bt.get("real_rows"):
                p["rows"] = int(bt["real_rows"])
            tables.append(p)
        if target:
            keep[d["name"]] = target
    max_rows = max(list(keep.values()) + [int(ctx.bench.get("max_rows") or 0), 1])
    return {"tables": tables}, keep, max_rows


def keep(out: Path, repo: Path | None) -> int:
    import fcntl
    from . import assist_quick, bench, engines, testdata
    from .engines.base import SandboxError
    out = Path(out)
    d = _dir(out)
    lock = open(d / LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another keeper holds this out dir", flush=True)
        return 0
    logf = lambda msg: print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)  # noqa: E731
    config = assist.config_of(repo)
    settings = assist.settings_of(config)
    ctx = assist.Context(out, repo)
    st: dict = {"state": "starting", "pid": os.getpid(), "started_at": assist.now(), "engine": ctx.engine, "idle_s": settings["sandbox_idle_s"],
                "asks_done": 0}
    write_state(out, st)
    stop_reason = ""
    sb = None
    att = None
    stop_flag = {"why": ""}

    def on_term(signum, frame):
        stop_flag["why"] = stop_flag["why"] or f"signal {signum}"
        raise KeyboardInterrupt(f"signal {signum}")
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, on_term)
    try:
        if not ctx.engine or not ctx.definitions:
            raise RuntimeError("this out dir has no scan to build a sandbox from (findings.json with table definitions): run codecop scan")
        engine = engines.get(ctx.engine)
        version = str(ctx.bench.get("engine_version") or ctx.engine_version or "")
        if not version:
            version = engine.resolve_version(None).get("version") or ""
        names = ctx.tables_to_load(settings["sandbox_tables"])
        st.update(version=version, tables_total=len(names), warming=list(names), scale=1.0, tables=[])
        write_state(out, st)
        t0 = time.monotonic()
        sb = engine.sandbox(version)
        if testdata.mode() == "hosted":
            # a runner's assist job: the sandbox starts on the job's copy of the last scan's saved test data (as a scan's
            # does, bench._Kept); never sealed, so the saved copy stays as the scan left it
            testdata.begin(out, seal=False)
            att = testdata.attach(ctx.engine, version, getattr(sb, "runtime", "") or "", log=logf)
        try:
            sb.__enter__()
        except BaseException:
            from .engines import base as _base
            _base.GIVEN_VOLUME.clear()
            raise
        try:
            signal.signal(signal.SIGTERM, on_term)      # the adapter's own handler raises the same way; ours keeps the reason
        except (ValueError, OSError):
            pass
        st.update(state="warming", container=getattr(sb, "name", ""), runtime=getattr(sb, "runtime", ""), start_s=round(time.monotonic() - t0, 1),
                  server_version=sb.server_version())
        write_state(out, st)
        sb.realism = tuple(ctx.bench.get("realism") or ())
        if hasattr(sb, "persistent"):
            sb.persistent = True
        sb.stripped = []
        sb.loaded = {}
        if att is not None:
            testdata.started(sb, att)
        sb.resource_cfg = None
        if hasattr(sb, "resource_threads"):
            sb.resource_threads = None
        sb.insert_settings = ctx.bench.get("insert_cost") or {}
        if hasattr(sb, "set_statement_timeout"):
            sb.set_statement_timeout(float(settings["statement_timeout_s"]))
        profile, keep_rows, max_rows = _profile(ctx, names)
        rank = {"engine": ctx.engine, "table_definitions": [ctx.definitions[n] for n in names], "candidates": []}

        def on_event(name, label, counts):
            if name != "table_loaded":
                return
            t = assist.short(counts.get("table") or "")
            st["tables"] = [x for x in st["tables"] if x["name"] != t] + [
                {"name": t, "ok": bool(counts.get("ok")), "rows": int(counts.get("rows") or 0), "scale": 1.0,
                 "scan_rows": int((ctx.bench_tables.get(t) or {}).get("rows") or 0)}]
            st["warming"] = [n for n in st["warming"] if n != t]
            write_state(out, st)
            if (d / STOP).exists():
                raise KeyboardInterrupt("stop file")
            if st["warming"] and time.monotonic() - t0 > float(settings["sandbox_start_timeout_s"]):
                raise RuntimeError(f"not warm within [assist] sandbox_start_timeout_s = {settings['sandbox_start_timeout_s']} s; "
                                   f"still to load: {', '.join(st['warming'])} (sandbox_tables keeps fewer warm)")
        loaded = bench.load_tables(sb, rank, profile, max_rows, 1.0, logf, on_event, keep_rows=keep_rows, min_table_rows=1)
        if hasattr(sb, "freeze_clock"):
            sb.freeze_clock()
        st["load_keys"] = {assist.short(n): __import__("hashlib").sha1(str(v[0]).encode()).hexdigest()[:16]
                           for n, v in (getattr(sb, "loaded", None) or {}).items()}
        entries = {assist.short(e["name"]): e for e in loaded if e.get("ok")}
        saved = sorted(n for n, e in entries.items() if e.get("reused_from_saved"))
        if att is not None:
            st["saved_copy"] = {"used": bool(att.saved), "tables_reused": len(saved), "tables": len(entries),
                                **({"why_not": att.why_not} if att.why_not else {}), "data_clock": att.clock}
        try:
            _column_stats(out, sb, ctx.engine, entries, logf)
        except Exception as e:      # noqa: BLE001 -- facts for the table tool; the sandbox stands without them
            logf(f"column statistics not written: {type(e).__name__}: {e}")
        st.update(state="warm", warm_at=assist.now(), warm_s=round(time.monotonic() - t0, 1), last_used=time.time(), warming=[])
        write_state(out, st)
        logf(f"warm: {len(entries)} of {len(names)} tables in {st['warm_s']} s")
        insert_cache: dict = {}
        blocker_settings = config.get("blockers")
        q = d / QUEUE
        q.mkdir(exist_ok=True)
        poll = float(settings["sandbox_poll_s"]) or 0.2
        while True:
            if (d / STOP).exists():
                stop_reason = "down"
                break
            # sandbox_idle_s 0: never idle out by itself (`codecop assist serve` stops it after its one answer)
            if float(settings["sandbox_idle_s"]) > 0 and time.time() - float(st["last_used"]) > float(settings["sandbox_idle_s"]):
                stop_reason = "idle"
                break
            pending = sorted(q.iterdir(), key=lambda p: p.stat().st_mtime) if q.is_dir() else []
            for p in pending:
                ask_id = p.name
                try:
                    p.unlink()
                except OSError:
                    continue
                rec = assist.load(out, ask_id)
                if rec is None or rec.get("status") != "queued":
                    continue
                if assist.cancelled(out, ask_id):
                    rec.update(status="cancelled", finished_at=assist.now())
                    assist.save(out, rec)
                    continue
                rec["status"] = "running"
                rec["sandbox"] = {"state": "warm", "container": st.get("container")}
                assist.save(out, rec)
                began = time.monotonic()
                try:
                    ctx.refresh()
                    rec = assist_quick.run(ctx, sb, rec, settings, log=logf, insert_cache=insert_cache,
                                           blocker_settings=blocker_settings, loaded=entries)
                    _real_db(ctx, rec, config, settings, logf)
                    if saved:
                        rec["database"] = {**(rec.get("database") or {}), "data_source": "saved_copy"}
                        rec["caveats"] = list(rec.get("caveats") or []) + [
                            f"measured on the saved copy of the last scan's test data ({len(saved)} of {len(entries)} tables as that scan "
                            "generated them, not generated again)"]
                except SandboxError as e:
                    rec.update(status="failed", error=f"the sandbox failed: {str(e)[:300]}")
                    try:
                        sb.revive()
                    except Exception:       # noqa: BLE001
                        stop_reason = "the sandbox server stopped"
                except Exception as e:      # noqa: BLE001 -- one ask's failure is said on it; the keeper goes on
                    rec.update(status="failed", error=f"{type(e).__name__}: {str(e)[:300]}")
                if assist.cancelled(out, ask_id) and rec.get("status") == "done":
                    rec["caveats"] = list(rec.get("caveats") or []) + ["cancelled while it ran; measured to the end of the candidate it was on"]
                rec["timing"] = {**(rec.get("timing") or {}), "quick_s": round(time.monotonic() - began, 3)}
                rec["finished_at"] = assist.now()
                rec["sandbox"] = {"state": "warm", "container": st.get("container")}
                assist.save(out, rec)
                st["last_used"] = time.time()
                st["asks_done"] = int(st.get("asks_done") or 0) + 1
                write_state(out, st)
                if stop_reason:
                    break
            if stop_reason:
                break
            time.sleep(poll)
    except KeyboardInterrupt:
        stop_reason = "down" if (d / STOP).exists() else (stop_flag["why"] or "interrupted")
    except Exception as e:      # noqa: BLE001
        stop_reason = "failed"
        st["error"] = f"{type(e).__name__}: {str(e)[:500]}"
        import traceback
        logf(f"failed: {st['error']}\n{traceback.format_exc()}")
    finally:
        if sb is not None:
            try:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)        # nothing interrupts the removal
                sb.__exit__(None, None, None)
            except Exception as e:      # noqa: BLE001
                logf(f"could not remove the container: {e}")
            if att is not None:
                testdata.discard(sb)        # this machine's working copy; on a runner the worker removes the job's copy
        if att is not None:
            testdata.end()
        st.update(state="failed" if stop_reason == "failed" else "stopped", stopped_at=assist.now(), stopped_reason=stop_reason or "stopped")
        write_state(out, st)
        try:
            (d / STOP).unlink()
        except OSError:
            pass
        # asks still queued: said, not left waiting
        q = d / QUEUE
        for p in (q.iterdir() if q.is_dir() else []):
            rec = assist.load(out, p.name)
            try:
                p.unlink()
            except OSError:
                pass
            if rec is not None and rec.get("status") in ("queued", "running"):
                rec.update(status="failed", error=f"the sandbox stopped ({st['stopped_reason']}) before this ask was measured",
                           finished_at=assist.now())
                assist.save(out, rec)
        logf(f"stopped: {st['stopped_reason']}")
    return 0


def _column_stats(out: Path, sb, engine: str, entries: dict, log) -> None:
    """The planner's statistics of the loaded tables (distinct count, null share, width, order correlation), never a value:
    pg_stats' value columns (most_common_vals, histogram_bounds) are not selected. Written to <out>/assist/column_stats.json."""
    if engine != "postgres" or not entries:
        return
    try:
        rows = sb.rows("SELECT tablename AS tbl, attname AS c, null_frac, n_distinct, avg_width, correlation FROM pg_stats "
                       "WHERE schemaname = 'public'")
    except Exception as e:      # noqa: BLE001
        log(f"column statistics not read: {e}")
        return
    doc: dict = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        t = assist.short(r.get("tbl") or "")
        if t not in entries:
            continue
        d = doc.setdefault(t, {"rows": int(entries[t].get("rows") or 0), "source": "generated sandbox", "columns": []})
        d["columns"].append({"name": r.get("c"), "null_frac": r.get("null_frac"), "n_distinct": r.get("n_distinct"),
                             "avg_width": r.get("avg_width"), "correlation": r.get("correlation")})
    p = _dir(out) / "column_stats.json"
    p.write_text(json.dumps(doc, indent=1))


def _real_db(ctx: assist.Context, rec: dict, config: dict, settings: dict, log) -> None:
    """With a connection opted in under [assist.real_db]: the baseline statement planned (or run read-only) there."""
    from . import assist_realdb
    if not assist_realdb.opted_in(settings):
        return
    try:
        got = assist_realdb.for_ask(ctx, rec, config, settings)
        if got:
            rec["real_database"] = got
    except Exception as e:      # noqa: BLE001 -- the real database is an extra; its failure is said, the ask stands
        rec["real_database"] = {"mode": "?", "refused": f"not run: {type(e).__name__}: {str(e)[:200]}"}


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="codecop.assist_sandbox")
    ap.add_argument("command", choices=["keep"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--repo")
    a = ap.parse_args(argv)
    return keep(Path(a.out), Path(a.repo) if a.repo else None)


if __name__ == "__main__":
    sys.exit(main())
