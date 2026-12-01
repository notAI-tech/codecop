"""The resource profile of a finding as rows: one row per resource, the measure that
decides first, then CPU, peak memory, time, spill and result. Each row has what production measured, what the sandbox
measured for the change against today (a ratio of medians with the range of the runs, and the two absolutes it came
from), and whether the sandbox behaves like production for that measure. The HTML report, the CLI table and the
hand-off text draw these rows; none of them is prose.

A missing fact is said ("not in this pull", "not counted by this server"), never a blank and never a zero. PostgreSQL's
sandbox memory is "sort and hash memory (plan nodes)", never peak memory; SQLite's CPU is "VM steps". Time is shown and
never estimated. An estimate (production x the sandbox ratio) is made by default, per resource only where that resource
is graded close or near (`[report] production_estimate = false` turns it off); it is never a saving and never summed.
PostgreSQL without pg_stat_kcache: busy time (run time minus disk waits) stands in the CPU row, never called CPU.
"""

from __future__ import annotations

ENGINE_LABEL = {"clickhouse": "ClickHouse", "postgres": "PostgreSQL", "sqlite": "SQLite"}


def size(n) -> str:
    """Decimal bytes: 3.1 MB, 17.3 TB."""
    if n is None:
        return "-"
    n = float(n)
    for unit, step in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if abs(n) >= step:
            return f"{n / step:.1f} {unit}"
    return f"{n:.0f} B"


def ms(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    return f"{n / 1000:.1f} s" if n >= 10_000 else f"{n:.0f} ms" if n >= 10 else f"{n:.1f} ms" if n >= 1 else f"{n:.2f} ms"


def count(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit, step in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= step:
            return f"{n / step:.1f}{unit}"
    return f"{n:,.0f}"


def hours(seconds) -> str:
    return "-" if seconds is None else f"{float(seconds) / 3600:.1f} h"


def ratio(r) -> str:
    if r is None:
        return "-"
    return f"x{r:.3g}" if r < 10 else f"x{r:.0f}"


def best_variant(f: dict) -> dict | None:
    """The change the profile is drawn for: the first measured win, else the first variant with a resource profile."""
    vs = [v for v in f.get("variants") or [] if (v.get("resources") or {}).get("measured")]
    return next((v for v in vs if v.get("verdict") == "win"), vs[0] if vs else None)


def _pair(m: dict | None, fmt) -> str:
    if not m or m.get("before") is None:
        return ""
    return f"{fmt(m['before'])} -> {fmt(m['after'])}"


def rows(f: dict, engine: str) -> list[dict]:
    """[{key, resource, qualifier, production, sandbox: {ratio, low, high, runs, pair} | None, sandbox_note, grade, grade_ratio,
    estimate}] for one finding. `production` is a list of short lines; `sandbox_note` says why there is no sandbox pair."""
    real = f.get("real") or {}
    fid = f.get("fidelity") or {}
    grades = fid.get("resources") or {}
    est = f.get("resource_estimate") or {}
    v = best_variant(f)
    res = (v or {}).get("resources") or {}
    last = ((v or {}).get("scales") or [None])[-1] or {}
    b, m = last.get("baseline") or {}, last.get("variant") or {}
    pulled = bool(real)
    out = []
    # the measure that decides: bytes (ClickHouse), buffers (PostgreSQL), pages (SQLite)
    deciding = {"clickhouse": "Bytes read", "postgres": "Buffers touched", "sqlite": "Pages read"}.get(engine, "Bytes read")
    read_ratio = (m["read_bytes"] / b["read_bytes"]) if b.get("read_bytes") and m.get("read_bytes") is not None else None
    days = (real.get("window_hours") or 0) / 24
    prod_read = [f"{size(real['read_bytes'] / days)} a day ({real.get('share_of_read_bytes', 0):.1%})"] if real.get("read_bytes") and days else \
        [f"{size(real['read_bytes'])} since the reset"] if real.get("read_bytes") else []
    out.append({"key": "read", "resource": deciding, "qualifier": "decides", "production": prod_read or ["No pull" if not pulled else "Not in this pull"],
                "sandbox": {"ratio": read_ratio, "low": read_ratio, "high": read_ratio, "runs": None,
                            "pair": f"{size(b.get('read_bytes'))} -> {size(m.get('read_bytes'))}"} if read_ratio is not None else None,
                "grade": fid.get("grade"), "grade_ratio": (fid.get("ratios") or {}).get("bytes_read"),
                "estimate": est.get("read_bytes_per_day")})
    # CPU
    cpu = real.get("cpu") or {}
    if engine == "sqlite":
        prod_cpu, label, qual = ["No production side"], "CPU work", "VM steps"
    elif cpu:
        prod_cpu = [f"typical {ms(cpu.get('typical_ms'))} · p95 {ms(cpu.get('p95_ms'))}" if cpu.get("typical_ms") is not None
                    else f"average {ms(cpu.get('mean_ms'))}"]
        if cpu.get("seconds_per_day") is not None:
            prod_cpu.append(f"{hours(cpu['seconds_per_day'])} a day" + (f" ({cpu['share']:.1%})" if cpu.get("share") is not None else "")
                            + (f" · {cpu['cores']:.2f} cores" if cpu.get("cores") is not None else ""))
        label, qual = "CPU time", "user + system"
    elif engine == "postgres" and real.get("busy_ms_per_run") is not None:
        # pg_stat_statements counts no CPU: busy time (run time - disk waits) is an upper bound of CPU, never CPU itself
        per_day = real.get("executions_per_day") or ((real.get("executions") or 0) * 24 / real["window_hours"] if real.get("window_hours") else None)
        prod_cpu = [f"average {ms(real['busy_ms_per_run'])} a run" + (f" · {hours(real['busy_ms_per_run'] * per_day / 1000)} a day" if per_day else ""),
                    "pg_stat_statements does not count CPU (pg_stat_kcache does)"]
        label, qual = "Busy time", "upper bound of CPU, includes lock waits"
    else:
        prod_cpu = ["No pull" if not pulled else "Not counted by this server · needs pg_stat_kcache" if engine == "postgres" else "Not in this pull"]
        label, qual = "CPU time", "user + system"
    c = res.get("cpu")
    fmt = count if res.get("cpu_kind") == "vm_steps" else ms
    if label == "Busy time":
        # the sandbox's own CPU is not compared with a production busy time: the sandbox's time stands beside it
        c, fmt = res.get("time"), ms
    out.append({"key": "busy" if label == "Busy time" else "cpu", "resource": label, "qualifier": qual, "production": prod_cpu,
                "sandbox": {**{k: c.get(k) for k in ("ratio", "low", "high", "runs")}, "pair": _pair(c, fmt) + (" (time)" if label == "Busy time" else "")} if c else None,
                "sandbox_note": "" if c else "Not measured in the sandbox", "noisy": bool(res.get("noisy")),
                "grade": None if label == "Busy time" else grades.get("cpu"), "grade_ratio": None if label == "Busy time" else (fid.get("ratios") or {}).get("cpu_per_byte"),
                "estimate": None if label == "Busy time" else est.get("cpu_seconds_per_day"),
                "not_judged": None if label == "Busy time" else (est.get("not_judged") or {}).get("cpu")})
    # memory
    mem = real.get("memory") or {}
    if mem:
        prod_mem = [f"typical {size(mem.get('typical_bytes'))} · p95 {size(mem.get('p95_bytes'))}" if mem.get("typical_bytes") is not None
                    else f"mean {size(mem.get('mean_bytes'))}"]
        prod_mem.append(f"max {size(mem.get('max_bytes'))}" + (f" · {mem['limit_stops']:,} stopped at the memory limit" if mem.get("limit_stops") else ""))
    else:
        prod_mem = ["No pull" if not pulled else "Not counted by PostgreSQL" if engine == "postgres" else "No production side" if engine == "sqlite"
                    else "Not in this pull"]
    mk = res.get("memory_kind") or ""
    label = {"plan_nodes": "Sort and hash memory", "highwater": "Memory high-water"}.get(mk, "Peak memory")
    qual = {"plan_nodes": "plan nodes, not a peak", "highwater": "library, one run"}.get(mk, "a peak, not a sum")
    mm = res.get("memory")
    out.append({"key": "memory", "resource": label, "qualifier": qual, "production": prod_mem,
                "sandbox": {**{k: mm.get(k) for k in ("ratio", "low", "high", "runs")}, "pair": _pair(mm, size)
                            + (f", {res['threads']} threads" if res.get("threads") else "")} if mm else None,
                "sandbox_note": "" if mm else "Not measured in the sandbox",
                "grade": grades.get("memory"), "grade_ratio": (fid.get("ratios") or {}).get("memory"),
                "estimate": est.get("memory_typical_bytes"), "estimate_max": est.get("memory_max_bytes"),
                "not_judged": (est.get("not_judged") or {}).get("memory")})
    # time: shown, never estimated
    t = real.get("time") or {}
    prod_t = [f"typical {ms(t.get('typical_ms'))} · p95 {ms(t.get('p95_ms') if t.get('p95_ms') is not None else real.get('p95_ms'))}"
              if t.get("typical_ms") is not None else f"average {ms(real.get('avg_ms'))}" if real.get("avg_ms") is not None else "No pull"]
    if t.get("max_ms") is not None:
        prod_t.append(f"max {ms(t['max_ms'])}")
    tt = res.get("time")
    out.append({"key": "time", "resource": "Time", "qualifier": "wall, never estimated", "production": prod_t,
                "sandbox": {**{k: tt.get(k) for k in ("ratio", "low", "high", "runs")}, "pair": _pair(tt, ms)} if tt else None,
                "sandbox_note": "" if tt else "Not measured in the sandbox", "noisy": bool(res.get("noisy")), "grade": None, "estimate": None})
    # spill
    sp = real.get("spill") or {}
    prod_s = [f"{sp['runs_share']:.1%} of runs" + (f" · {size(sp.get('bytes_per_day'))} a day" if sp.get("bytes_per_day") is not None else "")] if sp else \
        [f"{size(real['temp_bytes_per_run'])} a run to temp files"] if real.get("temp_bytes_per_run") is not None else ["Not in this pull" if pulled else "No pull"]
    ss = res.get("spill")
    spill_text = None
    if ss:
        spill_text = ("no spill" if not ss.get("spills_before") and not ss.get("spills_after") else
                      f"spills {size(ss.get('before'))} -> {size(ss.get('after'))}")
    out.append({"key": "spill", "resource": "Spill to disk", "qualifier": "sort or aggregation", "production": prod_s,
                "sandbox": {**{k: ss.get(k) for k in ("ratio", "low", "high", "runs")}, "pair": spill_text} if ss else None,
                "sandbox_note": "" if ss else "Not measured in the sandbox", "grade": None, "estimate": None})
    rr = res.get("result")
    if rr:
        out.append({"key": "result", "resource": "Result sent", "qualifier": "bytes", "production": ["Not in this pull"],
                    "sandbox": {**{k: rr.get(k) for k in ("ratio", "low", "high", "runs")}, "pair": _pair(rr, size)}, "grade": None, "estimate": None})
    return out


def judged_words(v: dict | None) -> str:
    """What the resource judgement says of a change, in words for people: never 'blocked'."""
    j = ((v or {}).get("resources") or {}).get("judged") or {}
    res = (v or {}).get("resources") or {}
    said = []
    for k, word in (("memory", "the memory"), ("cpu", "the CPU")):
        r = (res.get(k) or {}).get("ratio")
        if j.get(k) == "over":
            said.append(f"reads less, holds {ratio(r)} {word}: a trade-off" if k == "memory" else f"reads less, uses {ratio(r)} {word}: a trade-off")
        elif j.get(k) == "near_limit":
            said.append(f"{word} is near the limit (the runs' range crosses it): a trade-off")
    fact = res.get("fact")
    if fact:
        said.append({"less_memory": "reads the same, holds less memory", "less_cpu": "reads the same, uses less CPU",
                     "less_memory_and_cpu": "reads the same, holds less memory and uses less CPU"}[fact] + " (a fact, not a win)")
    return "; ".join(said)


def handoff(f: dict, engine: str) -> str:
    """The hand-off text of one finding: pasted elsewhere, so the one place with sentences. A line
    whose facts are missing is left out, never blanked."""
    site = f.get("site") or {}
    lines = [f"{f['finding']} {site.get('file', '')}:{site.get('line', '')}  ({ENGINE_LABEL.get(engine, engine)}, "
             f"table{'s' if len(f.get('tables') or []) > 1 else ''} {', '.join(f.get('tables') or [])})"]
    v = best_variant(f) or next((x for x in f.get("variants") or [] if x.get("verdict") == "win"), None)
    if v:
        verified = v.get("verdict") == "win"
        lines.append(f"Change: {v.get('change') or v.get('kind')}. " + ("Verified in the sandbox: same rows." if verified else
                                                                       f"Not a verified win ({str(v.get('verdict')).replace('_', ' ')})."))
        words = judged_words(v)
        if words:
            lines.append(words[0].upper() + words[1:] + ".")
    profile = rows(f, engine)
    parts = []
    for r in profile:
        s = r.get("sandbox")
        if not s or s.get("ratio") is None and not s.get("pair"):
            continue
        if r["key"] == "spill":
            parts.append(s.get("pair") or "")
            continue
        name = {"read": "bytes read" if engine == "clickhouse" else "buffers" if engine == "postgres" else "pages", "cpu": "CPU" if r["qualifier"] != "VM steps" else "VM steps",
                "busy": "time",
                "memory": r["resource"].lower(), "time": "time", "result": "result sent"}[r["key"]]
        runs = f", {s['runs']} runs, {ratio(s.get('low'))} to {ratio(s.get('high'))}" if s.get("runs") and s.get("runs") > 1 and r["key"] in ("cpu", "memory", "time", "busy") else ""
        parts.append(f"{name} {ratio(s.get('ratio'))} ({s.get('pair')}{runs})")
    if parts:
        lines.append("Sandbox, one run, fix against today: " + " | ".join(p for p in parts if p))
    real = f.get("real") or {}
    if real:
        window = f"{real['window_hours']:g} h" if real.get("window_hours") else "since the statistics reset"
        prod = [f"{real.get('executions', 0):,} runs"]
        if real.get("read_bytes"):
            prod.append(f"{size(real['read_bytes'])} read ({real.get('share_of_read_bytes', 0):.1%})")
        cpu = real.get("cpu") or {}
        if cpu.get("seconds_per_day") is not None:
            prod.append(f"CPU {hours(cpu['seconds_per_day'])} a day" + (f" ({cpu['share']:.1%}, {cpu.get('cores', 0):.2f} cores)" if cpu.get("share") is not None else ""))
        elif cpu.get("mean_ms") is not None:
            prod.append(f"CPU {ms(cpu['mean_ms'])} a run on average")
        elif real.get("busy_ms_per_run") is not None and engine == "postgres":
            prod.append(f"busy time {ms(real['busy_ms_per_run'])} a run (run time minus disk waits: an upper bound of CPU, includes lock waits; not CPU)")
        mem = real.get("memory") or {}
        if mem.get("typical_bytes") is not None:
            prod.append(f"peak memory typical {size(mem['typical_bytes'])}, p95 {size(mem.get('p95_bytes'))}, max {size(mem.get('max_bytes'))}")
        elif mem.get("max_bytes") is not None:
            prod.append(f"peak memory mean {size(mem.get('mean_bytes'))}, max {size(mem['max_bytes'])}")
        if mem.get("limit_stops"):
            prod.append(f"{mem['limit_stops']:,} runs stopped at the memory limit")
        lines.append(f"Production today, {window}: " + " | ".join(prod))
    est = f.get("resource_estimate")
    if isinstance(est, dict):
        if est.get("judged"):
            bits = []
            if est.get("read_bytes_per_day"):
                bits.append(f"{size(est['read_bytes_per_day']['value'])} read")
            if est.get("cpu_seconds_per_day"):
                c = est["cpu_seconds_per_day"]
                bits.append(f"{hours(c['value'])} CPU a day ({hours(c['low'])} to {hours(c['high'])})")
            tail = f"; typical peak about {size(est['memory_typical_bytes']['value'])}" if est.get("memory_typical_bytes") else ""
            if bits or tail:
                window = f"{est['window_hours']:g} h window" if est.get("window_hours") else "the pull's span"
                lines.append(f"Estimate in production with the fix (sandbox graded {est['grade']}, {window}): about " + " and ".join(bits) + f"{tail}.")
                basis = [f"{n} {size(x['from']) if 'bytes' in k else hours(x['from'])} x {x['ratio']:.2g}" for k, n in
                         (("read_bytes_per_day", "read"), ("cpu_seconds_per_day", "CPU"), ("memory_typical_bytes", "memory"))
                         for x in [est.get(k)] if x and x.get("from") is not None and x.get("ratio") is not None]
                if basis:
                    lines.append("Basis: production x the sandbox ratio (" + ", ".join(basis) + ").")
                lines.append("An estimate is production x the sandbox ratio. It is not a measurement and not a saving. Measure again after the change: codecop db pull.")
            nj = est.get("not_judged") or {}
            if nj:
                lines.append("Not judged: " + ", ".join(f"{'CPU' if k == 'cpu' else 'memory'} ({str(v).replace('_', ' ')})" for k, v in sorted(nj.items())) + ".")
        elif est.get("why") in ("graded_off", "not_graded"):
            lines.append("Estimate in production with the fix: not judged (the sandbox is not like production for this query).")
    return "\n".join(lines) + "\n"
