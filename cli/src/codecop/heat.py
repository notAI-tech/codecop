"""Heat: how hot the code path of a finding is, so findings are ranked and worded by how much they matter in production.

A finding of any kind gets `heat` (docs/kinds.md "Heat"; bundle `$defs.heat`):

    {level: hot | warm | cold | unknown, calls_per_day: estimate or None, range: [low, high] or None,
     confidence: high | medium | low, source: measured | user | agent | inferred | none,
     basis: [{source, code, text, calls_per_day?, range?, evidence?}], words, effect?, rank, proven, schema_version}

Sources, strongest first; every one that says something is kept in `basis` so the console can show why:

1. **user, explicit**: `[heat.entries]` in codecop.toml (a route, job, queue consumer, entry name, `file:symbol` or `file:line`
   -> calls per day or a level). An override is the user's decision and wins over everything below.
2. **measured**: the pulled database workload (`db_match.json`, `codecop db pull`): executions per statement located to a
   call site. A function that runs a statement N times a day runs at least about N times a day (when the statement is not
   in a loop of that function); propagated along the call graph discovery already built: the finding's own function, the
   functions on its path up to the entry point (`origins[].path`), then the entry points it shares with a measured
   statement reached from that entry point alone. No new data is collected.
3. **user, counts**: per-route / per-handler request counts imported from a file (`codecop heat import`: access logs,
   OpenTelemetry JSON, an APM CSV), in one small neutral format (`COUNTS_FORMAT`).
4. **agent**: one question for a verified finding whose heat 1-3 and 5 leave unknown: "how often does this run and from
   where?". The answer must cite a `path:line` that exists; an uncited answer is ignored. Capped at warm.
5. **inferred** (rules, no agent): the kind of entry point (HTTP route, consumer, job with its schedule text, CLI, start-up,
   migration, test), health checks, admin and set-up routes, middleware on every request, per-item loops, cache-miss-only
   branches, poll loops with their sleep, how many entry points reach it. A rough range with honest confidence.

Levels: hot >= `hot_per_day` (10,000) a day, warm >= `warm_per_day` (100), cold below. **No hot label rests on a guess**:
only a measured rate, a user's figure or a schedule constant in the code can make a finding hot; every other inference and
the agent's answer stop at warm.

Ranking (`rank_key`): findings with a proven gain (state fixed) first, then by heat x gain, both on a log scale
(log10 calls/day + log10 of the gain in the kind's own unit: ms saved per call, else the measured ratio). Unknown heat sorts
between warm and cold. A correctness harm (a call that can hang, a lost update) is never pushed down by coldness: its heat
counts at least as much as unknown heat, because the damage is per occurrence (one hang holds a worker for good), and a rare
path that hangs still hangs; it is still worded "runs rarely".
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
LEVELS = ("hot", "warm", "cold", "unknown")
SOURCES = ("measured", "user", "agent", "inferred", "none")
CONFIDENCE = ("high", "medium", "low")
HOT_PER_DAY = 10_000.0
WARM_PER_DAY = 100.0
# rank weights on the log10(calls/day) scale for a level without a figure; unknown sorts between warm (>= 2) and cold (< 2)
LEVEL_WEIGHT = {"hot": 4.5, "warm": 3.0, "cold": 1.0}
UNKNOWN_WEIGHT = 1.95
COUNTS_FORMAT = "codecop-heat-counts/1"
LEVEL_WORDS = {"hot": "Hot", "warm": "Warm", "cold": "Runs rarely", "unknown": "Not known"}
SOURCE_WORDS = {"measured": "measured in production", "user": "given by you", "agent": "the agent, citing the code",
                "inferred": "inferred from the code", "none": "nothing known"}
# a measure whose before - after is time saved on every call (the per-day effect is shown for these only, as an estimate)
PER_CALL_MS = {"time_per_call": "saved per call at the stand-in's simulated round trip", "loop_stall_ms": "less event-loop stall per call"}
PROMPT_VERSION = "heat-1"


def config_of(root: Path | None) -> dict:
    """codecop.toml of the repository (or the file `CODECOP_CONFIG` names), as cli.load_config reads it."""
    import os
    import tomllib
    from . import formerly
    other = os.environ.get("CODECOP_CONFIG")
    path = Path(other) if other else (formerly.repo_config(root) if root else None)
    try:
        return tomllib.loads(path.read_text()) if path and path.exists() else {}
    except (OSError, ValueError):
        return {}


def settings_of(config: dict | None) -> dict:
    """The `[heat]` table of codecop.toml with its defaults."""
    cfg = dict((config or {}).get("heat") or {}) if isinstance((config or {}).get("heat"), dict) else {}
    out = {"workload": cfg.get("workload") or [], "counts": cfg.get("counts") or [], "entries": cfg.get("entries") or {},
           "ask": cfg.get("ask", True) is not False, "hot_per_day": float(cfg.get("hot_per_day") or HOT_PER_DAY),
           "warm_per_day": float(cfg.get("warm_per_day") or WARM_PER_DAY), "items_per_call": int(cfg.get("items_per_call") or 6)}
    for k in ("workload", "counts"):
        if isinstance(out[k], str):
            out[k] = [out[k]]
    if not isinstance(out["entries"], dict):
        raise ValueError("heat.entries must be a table: target = calls per day, or target = \"hot\" | \"warm\" | \"cold\"")
    for target, value in out["entries"].items():
        if not (_num(value) is not None and float(value) >= 0) and str(value).lower() not in ("hot", "warm", "cold"):
            raise ValueError(f"heat.entries.{target!r}: a number of calls per day (0 or more) or hot, warm or cold")
    return out


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) else None


def level_of(per_day: float | None, st: dict | None = None) -> str:
    if per_day is None:
        return "unknown"
    st = st or {}
    if per_day >= float(st.get("hot_per_day") or HOT_PER_DAY):
        return "hot"
    if per_day >= float(st.get("warm_per_day") or WARM_PER_DAY):
        return "warm"
    return "cold"


def per_day_words(n: float | None) -> str:
    """1.2 M, 15 k, 340, 2, 0.3 (a day)."""
    if n is None:
        return "?"
    if n >= 1e6:
        return f"{n / 1e6:.3g} M"
    if n >= 1e4:
        return f"{n / 1e3:.3g} k"
    if n >= 10:
        return f"{n:,.0f}"
    if n >= 1:
        return f"{n:.2g}"
    return f"{n:.1g}"


def _range_words(rng) -> str:
    lo, hi = rng
    return f"{per_day_words(lo)}-{per_day_words(hi)}"


def _duration_words(ms: float) -> str:
    s = ms / 1000.0
    if s >= 3600:
        return f"{s / 3600:.3g} h"
    if s >= 60:
        return f"{s / 60:.3g} min"
    if s >= 1:
        return f"{s:.3g} s"
    return f"{ms:.3g} ms"


# --- what heat reads ---------------------------------------------------------------------------------------------------

def _days_of(engine_doc: dict, pulled_at: str | None) -> tuple[float | None, str]:
    """The window a pulled workload covers, in days, and its words: `window_hours`, else since the statistics were reset."""
    wh = _num(engine_doc.get("window_hours"))
    if wh:
        return wh / 24.0, f"a {wh:g} h window"
    since = str(engine_doc.get("since") or "").strip()
    if since:
        try:
            t0 = datetime.fromisoformat(since.replace(" ", "T").replace("+00", "+00:00") if since.endswith("+00") else since.replace(" ", "T"))
            if t0.tzinfo is None:
                t0 = t0.replace(tzinfo=timezone.utc)
            t1 = datetime.fromisoformat(pulled_at) if pulled_at else datetime.now(timezone.utc)
            if t1.tzinfo is None:
                t1 = t1.replace(tzinfo=timezone.utc)
            days = (t1 - t0).total_seconds() / 86400.0
            if days > 0.01:
                return days, f"{days:.1f} d since stats reset"
        except ValueError:
            pass
    return None, ""


def _workload_files(out_dir: Path | None, root: Path | None, extra: list | None) -> list[Path]:
    out: list[Path] = []
    own = [Path(out_dir) / "db_match.json"] if out_dir else []
    for p in own + [Path(x) for x in extra or []]:
        if root is not None and not p.is_absolute() and p not in own:
            p = root / p
        if p.is_dir():
            p = p / "db_match.json"
        if p.exists() and p not in out:
            out.append(p)
    return out


@dataclass
class Facts:
    """Everything heat reads, loaded once per out dir (`load`)."""
    root: Path | None = None
    settings: dict = field(default_factory=lambda: settings_of(None))
    sites: dict = field(default_factory=dict)          # kind site id -> the inventory site (origins with path, loops)
    by_place: dict = field(default_factory=dict)       # (file, line) -> a kind site (a finding whose id is not a site's)
    statements: dict = field(default_factory=dict)     # (file, line) -> a statement's call site (what a policy guards)
    measured: dict = field(default_factory=dict)       # query site id -> {per_day, executions, window, shared, file, line, ...}
    by_function: dict = field(default_factory=dict)    # (file, symbol) -> [measured]
    by_file: dict = field(default_factory=dict)        # file -> [measured]
    by_entry: dict = field(default_factory=dict)       # entry keys -> [measured reached only from them, no loop on the way]
    seen_entry: dict = field(default_factory=dict)     # entry keys -> [measured reached only from them, through a loop]
    counts: list = field(default_factory=list)         # imported request counts: {target, norm, per_day, source, file}
    answers: dict = field(default_factory=dict)        # finding id -> the agent's cited answer
    workloads: list = field(default_factory=list)      # words per workload file read: engine, window
    _lines: dict = field(default_factory=dict)
    _crons: list | None = None                          # files holding a cron text (keyed_schedule), read once

    def lines(self, rel: str) -> list[str]:
        """A repository file's lines (cached; [] when it cannot be read). Never `.env` files or `envs/`."""
        if rel in self._lines:
            return self._lines[rel]
        out: list[str] = []
        if self.root is not None and rel and not re.search(r"(^|/)(\.env[^/]*|envs)(/|$)", rel):
            try:
                p = (self.root / rel).resolve()
                if self.root.resolve() in p.parents and p.stat().st_size < 4_000_000:
                    out = p.read_text(errors="replace").splitlines()
            except (OSError, ValueError):
                out = []
        self._lines[rel] = out
        return out


def entry_key(o: dict) -> str:
    return f"{o.get('kind') or ''}|{o.get('name') or ''}|{o.get('file') or ''}:{o.get('line') or ''}"


def load(out_dir: Path | None, *, root: Path | None = None, config: dict | None = None, inventory: dict | None = None,
         workload: list | None = None, verdicts=None) -> Facts:
    """The facts of one out dir: the inventory's sites (kind sites with their paths, query sites with their trace), the
    pulled workload's executions per located statement, the imported counts and the agent's stored answers."""
    st = settings_of(config)
    st["note_entries"] = note_entries(root, out_dir)
    fx = Facts(root=Path(root) if root else None, settings=st)
    if inventory is None and out_dir is not None and (Path(out_dir) / "inventory.json").exists():
        try:
            inventory = json.loads((Path(out_dir) / "inventory.json").read_text())
        except (OSError, ValueError):
            inventory = None
    inv = inventory or {}
    for sec in (inv.get("kinds") or {}).values():
        for s in (sec or {}).get("sites") or []:
            if isinstance(s, dict) and s.get("id"):
                fx.sites[s["id"]] = s
                fx.by_place.setdefault((s.get("file") or "", int(s.get("line") or 0)), s)
    call_sites = {s.get("id"): s for s in inv.get("call_sites") or [] if isinstance(s, dict) and s.get("id")}
    for s in call_sites.values():
        fx.statements.setdefault((s.get("file") or "", int(s.get("line") or 0)), s)
    for p in _workload_files(Path(out_dir) if out_dir else None, fx.root, list(st["workload"]) + list(workload or [])):
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        for engine, e in (doc.get("engines") or {}).items():
            if not isinstance(e, dict):
                continue
            days, window = _days_of(e, doc.get("generated_at"))
            fx.workloads.append({"engine": engine, "window": window, "file": str(p)})
            shared: dict[str, int] = {}
            for q in e.get("queries") or []:
                ids = [i for i in q.get("site_ids") or [] if isinstance(i, str)]
                for i in ids:
                    shared[i] = max(shared.get(i, 1), len(ids))
            for sid, m in (e.get("sites") or {}).items():
                if not isinstance(m, dict):
                    continue
                n = _num(m.get("executions"))
                per_day = _num(m.get("executions_per_day"))
                if per_day is None and n is not None and days:
                    per_day = n / days
                if per_day is None or per_day <= 0:
                    continue
                s = call_sites.get(sid) or {}
                rec = {"id": sid, "engine": engine, "per_day": per_day, "executions": n, "window": window, "match": m.get("match") or "",
                       "shared": shared.get(sid, 1), "file": s.get("file") or "", "line": s.get("line") or 0, "symbol": s.get("symbol") or "",
                       "in_loop": _loop_at_own_function(s), "origins": [o for o in s.get("origins") or [] if isinstance(o, dict)],
                       # no loop anywhere between the statement and its entry points: N executions are N entry runs
                       "loop_free": not s.get("loop_count") and not s.get("loop_summary") and not s.get("loop_context"),
                       "tables": (m.get("tables") or [])[:3]}
                old = fx.measured.get(sid)
                if old is None or old["per_day"] < per_day:
                    fx.measured[sid] = rec
    for rec in fx.measured.values():
        if rec["file"]:
            fx.by_file.setdefault(rec["file"], []).append(rec)
            if rec["symbol"]:
                fx.by_function.setdefault((rec["file"], rec["symbol"]), []).append(rec)
        real = [o for o in rec["origins"] if o.get("kind") != "test"]
        # the entry points that reach it (a command-line or canary `main` beside others is a person's run, left out): together
        # they run at least N times a day when no loop sits between them and the statement
        served = [o for o in real if o.get("kind") not in ("cli", "main")] if len(real) > 1 else real
        if served and all(o.get("verified", True) is not False for o in served) and len(real) < 5:
            # (listed origins stop at max_origins: a site with more has others not shown)
            key = frozenset(entry_key(o) for o in served)
            if not rec["in_loop"] and rec["loop_free"]:
                fx.by_entry.setdefault(key, []).append({**rec, "alone": len(real) == 1, "entries": len(served)})
            else:   # in a loop: the entry points ran at least once in the window, how often is not known
                fx.seen_entry.setdefault(key, []).append(rec)
    for p in st["counts"]:
        path = Path(p)
        if fx.root is not None and not path.is_absolute():
            path = fx.root / path
        try:
            fx.counts += counts_rows(read_counts(path), str(p))
        except (OSError, ValueError):
            continue
    if verdicts is not None:
        fx.answers = _stored_answers(verdicts)
    return fx


def _loop_at_own_function(site: dict) -> bool:
    ls = site.get("loop_summary") or {}
    return bool(ls) and int(ls.get("hop") or 0) == 0 and ls.get("kind") in ("per-item", "loop", "retry-poll", None)


# --- the neutral counts format and its converters ---------------------------------------------------------------------

def read_counts(path: Path) -> dict:
    """A counts file in the neutral format: JSON `{schema, window_hours, source, counts: [{target, count}]}` or CSV with the
    header `target,count[,window_hours]`."""
    text = Path(path).read_text()
    if Path(path).suffix.lower() == ".csv" or not text.lstrip().startswith("{"):
        rows = list(csv.DictReader(io.StringIO(text)))
        if not rows or "target" not in rows[0] or "count" not in rows[0]:
            raise ValueError(f"{path}: a counts CSV needs the columns target,count (and window_hours)")
        wh = next((float(r["window_hours"]) for r in rows if (r.get("window_hours") or "").strip()), None)
        return {"schema": COUNTS_FORMAT, "window_hours": wh or 24.0, "source": Path(path).name,
                "counts": [{"target": r["target"].strip(), "count": float(r["count"])} for r in rows if (r.get("target") or "").strip()]}
    doc = json.loads(text)
    check_counts(doc)
    return doc


def check_counts(doc: Any) -> None:
    if not isinstance(doc, dict) or doc.get("schema") != COUNTS_FORMAT:
        raise ValueError(f"a counts file must say schema {COUNTS_FORMAT!r}")
    wh = _num(doc.get("window_hours"))
    if wh is None or wh <= 0:
        raise ValueError("window_hours must be a number above 0")
    rows = doc.get("counts")
    if not isinstance(rows, list):
        raise ValueError("counts must be a list of {target, count}")
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("target"), str) or not r["target"].strip() or _num(r.get("count")) is None \
                or r["count"] < 0:
            raise ValueError(f"each count needs a target (a route, a handler, an entry name or file:symbol) and a count of 0 or more: {r!r}")


def counts_rows(doc: dict, source: str) -> list[dict]:
    days = float(doc["window_hours"]) / 24.0
    out = []
    for r in doc.get("counts") or []:
        out.append({"target": r["target"], "norm": norm_target(r["target"]), "per_day": float(r["count"]) / days,
                    "count": float(r["count"]), "window_hours": float(doc["window_hours"]), "source": doc.get("source") or source,
                    "file": source})
    return out


_PARAM = re.compile(r"\{[^}/]*\}|<[^>/]*>|:[A-Za-z_][\w]*|\[[^\]/]*\]")
_ID_SEG = re.compile(r"^(?:\d+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{16,})$")
_VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "ANY", "WS")


def norm_route(text: str) -> str | None:
    """`GET /api/users/{id}` -> `GET /api/users/{}`; path parameters in any framework's spelling and id-like segments
    (numbers, uuids, long hex) become `{}`. None when the text is not a route."""
    t = str(text or "").strip()
    method = ""
    m = re.match(r"^([A-Za-z]+)\s+(\S+)$", t)
    if m and m.group(1).upper() in _VERBS:
        method, t = m.group(1).upper(), m.group(2)
    if not t.startswith("/"):
        return None
    t = t.split("?", 1)[0].rstrip("/") or "/"
    segs = [("{}" if _PARAM.fullmatch(s) or _ID_SEG.match(s) else _PARAM.sub("{}", s)) for s in t.split("/")]
    return f"{method} {'/'.join(segs)}".strip()


def norm_target(text: str) -> str:
    r = norm_route(text)
    return r if r is not None else str(text or "").strip()


def _route_matches(want: str, have: str) -> bool:
    """A route target against an entry's route: the same path, the same method or the target says none."""
    if not want or not have:
        return False
    wm, _, wp = want.rpartition(" ") if " " in want else ("", "", want)
    hm, _, hp = have.rpartition(" ") if " " in have else ("", "", have)
    if wp != hp and not (hp.endswith(wp) and wp.count("/") >= 2) and not (wp.endswith(hp) and hp.count("/") >= 2):
        return False
    return not wm or not hm or wm == hm or hm == "ANY"


def access_log_counts(lines, window_hours: float | None = None) -> dict:
    """Common / combined access log lines (nginx, Apache, most proxies) -> neutral counts per `METHOD /path` (query strings
    dropped, ids folded to `{}`). The window comes from the first and last timestamps when not given."""
    req = re.compile(r'"([A-Z]+) ([^ "]+)(?: HTTP/[\d.]+)?"')
    ts = re.compile(r"\[(\d{2}/\w{3}/\d{4}:\d{2}:\d{2}:\d{2} [+-]\d{4})\]")
    counts: dict[str, float] = {}
    first = last = None
    for line in lines:
        m = req.search(line)
        if not m:
            continue
        r = norm_route(f"{m.group(1)} {m.group(2)}")
        if r is None:
            continue
        counts[r] = counts.get(r, 0) + 1
        t = ts.search(line)
        if t:
            try:
                when = datetime.strptime(t.group(1), "%d/%b/%Y:%H:%M:%S %z")
                first = when if first is None or when < first else first
                last = when if last is None or when > last else last
            except ValueError:
                pass
    if window_hours is None:
        if first is None or last is None or last <= first:
            raise ValueError("the log has no timestamps to tell its window: pass --window-hours")
        window_hours = max((last - first).total_seconds() / 3600.0, 1 / 60)
    return {"schema": COUNTS_FORMAT, "window_hours": float(window_hours), "source": "access log",
            "counts": [{"target": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]}


def otel_counts(doc: dict, window_hours: float | None = None) -> dict:
    """An OpenTelemetry trace export (OTLP JSON: resourceSpans > scopeSpans > spans) -> neutral counts of server and
    consumer spans, by `http.route` (with the method), `rpc.service/rpc.method`, `messaging.destination.name`, else
    `code.filepath:code.function`."""
    counts: dict[str, float] = {}
    t0 = t1 = None
    for rs in doc.get("resourceSpans") or []:
        for ss in (rs or {}).get("scopeSpans") or (rs or {}).get("instrumentationLibrarySpans") or []:
            for sp in (ss or {}).get("spans") or []:
                kind = sp.get("kind")
                if kind not in (2, 5, "SPAN_KIND_SERVER", "SPAN_KIND_CONSUMER"):
                    continue
                attrs = {}
                for a in sp.get("attributes") or []:
                    v = (a.get("value") or {})
                    attrs[a.get("key")] = next((v[k] for k in ("stringValue", "intValue") if k in v), None)
                target = None
                if attrs.get("http.route"):
                    target = norm_route(f"{attrs.get('http.request.method') or attrs.get('http.method') or ''} {attrs['http.route']}".strip())
                elif attrs.get("rpc.method"):
                    target = f"{attrs.get('rpc.service') or ''}/{attrs['rpc.method']}"
                elif attrs.get("messaging.destination.name"):
                    target = str(attrs["messaging.destination.name"])
                elif attrs.get("code.function"):
                    target = f"{attrs.get('code.filepath') or ''}:{attrs['code.function']}".lstrip(":")
                if not target:
                    continue
                counts[target] = counts.get(target, 0) + 1
                for key, cmp in (("startTimeUnixNano", min), ("endTimeUnixNano", max)):
                    v = sp.get(key)
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        continue
                    if key.startswith("start"):
                        t0 = v if t0 is None else min(t0, v)
                    else:
                        t1 = v if t1 is None else max(t1, v)
    if window_hours is None:
        if t0 is None or t1 is None or t1 <= t0:
            raise ValueError("the export has no span times to tell its window: pass --window-hours")
        window_hours = max((t1 - t0) / 3.6e12, 1 / 60)
    return {"schema": COUNTS_FORMAT, "window_hours": float(window_hours), "source": "OpenTelemetry export",
            "counts": [{"target": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]}


def apm_csv_counts(text: str, window_hours: float) -> dict:
    """An APM table exported as CSV (Datadog, New Relic, Grafana, ...): the first column named like a route or endpoint
    (route, endpoint, resource, transaction, name, handler) and the first named like a count (count, calls, requests, hits,
    throughput: per window), with an optional method column."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise ValueError("the CSV has no rows")
    cols = {c.lower().strip(): c for c in rows[0].keys() if c}
    name = next((cols[c] for c in ("route", "endpoint", "resource", "resource_name", "transaction", "transaction name", "name", "handler",
                                    "span name") if c in cols), None)
    count = next((cols[c] for c in ("count", "calls", "requests", "hits", "throughput", "request count", "call count") if c in cols), None)
    method = next((cols[c] for c in ("method", "http.method", "verb") if c in cols), None)
    if not name or not count:
        raise ValueError(f"the CSV needs a route/endpoint/name column and a count/calls/requests column (it has {', '.join(rows[0].keys())})")
    counts: dict[str, float] = {}
    for r in rows:
        raw = (r.get(name) or "").strip()
        try:
            n = float(str(r.get(count) or "0").replace(",", ""))
        except ValueError:
            continue
        if not raw:
            continue
        t = norm_target(f"{(r.get(method) or '').strip()} {raw}".strip() if method else raw)
        counts[t] = counts.get(t, 0) + n
    return {"schema": COUNTS_FORMAT, "window_hours": float(window_hours), "source": "APM CSV",
            "counts": [{"target": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]}


# --- the agent's answers ------------------------------------------------------------------------------------------------

def answer_key(f: dict) -> str:
    from . import verdicts
    import hashlib
    site = f.get("site") or {}
    text = f"{f.get('kind')}|{site.get('file')}|{site.get('symbol')}|{f.get('id')}"
    return verdicts.key("kind_heat", hashlib.sha256(text.encode()).hexdigest()[:16], [], {}, "", "", PROMPT_VERSION)


def _stored_answers(store) -> dict:
    out = {}
    try:
        items = store.data.get("verdicts", {}).items() if hasattr(store, "data") and isinstance(store.data, dict) else []
    except Exception:       # noqa: BLE001
        items = []
    for k, v in items:
        if isinstance(v, dict) and v.get("kind") == "kind_heat":
            out[k] = v
    return out


def cited(root: Path | None, ev: Any) -> str:
    """The agent's `path:line` when that line exists in the repository, else ''."""
    m = re.match(r"^\s*([^\s:]+):(\d+)", str(ev or ""))
    if not m or root is None:
        return ""
    try:
        p = (Path(root) / m.group(1)).resolve()
        if Path(root).resolve() not in p.parents:
            return ""
        n = len(p.read_text(errors="replace").splitlines())
    except (OSError, ValueError):
        return ""
    return f"{m.group(1)}:{m.group(2)}" if 1 <= int(m.group(2)) <= n else ""


ANSWER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"},
    "calls_per_day": {"type": ["number", "null"], "description": "about how many times a day this line runs in production, or null"},
    "level": {"type": "string", "enum": ["hot", "warm", "cold", "unknown"],
              "description": "hot: 10,000 a day or more; warm: 100 to 10,000; cold: fewer than 100; unknown when the code does not say"},
    "trigger": {"type": "string", "description": "what runs it: request, message, schedule, start-up, command, per item, other"},
    "evidence": {"type": ["string", "null"], "description": "path:line of the route, scheduler, loop, caller or start-up code that shows it"},
    "why": {"type": ["string", "null"]}}, "required": ["id", "level", "evidence"]}}}, "required": ["answers"]}


def prompt_for(items: list[dict]) -> str:
    parts = ["You read code to say how often a line runs in production (read the files; do not run anything). For each item: "
             "how often does this run and from where? Give `level`, `calls_per_day` when the code shows a figure (a schedule, an "
             "interval, a loop over a known number of items), `trigger`, and `evidence` as `path:line` of the line that shows it "
             "(the route, the scheduler or cron text, the loop, the caller, the start-up code). An answer without a `path:line` "
             "that exists is ignored. Say `unknown` when the code does not tell. Never open `.env` files or anything under an "
             "`envs/` directory.", ""]
    for f in items:
        site = f.get("site") or {}
        o = f.get("origin") or {}
        eps = "; ".join(f"{e.get('kind')} {e.get('name')} at {e.get('file')}:{e.get('line')}" for e in (o.get("entry_points") or [])[:3])
        parts.append(f"- id {f['id']}: {site.get('file')}:{site.get('line')} in `{site.get('symbol') or '?'}` ({f.get('kind')}: "
                     f"{str(f.get('title') or '')[:120]}). Entry points CodeCop traced: {eps or 'none'}.")
    return "\n".join(parts)


def questions(findings: list[dict], facts: Facts) -> list[dict]:
    """The findings worth one agent question: verified (fixed), heat unknown after every other source, not answered."""
    out = []
    for f in findings:
        h = f.get("heat") or {}
        if (f.get("outcome") or {}).get("state") != "fixed" or h.get("level") != "unknown":
            continue
        if answer_key(f) in facts.answers:
            continue
        out.append(f)
    return out


def ask(findings: list[dict], facts: Facts, runner, store, items_per_call: int = 6, log=None) -> int:
    """One question per finding (batched), through the runner the run budget wraps. Answers are stored per finding in the
    verdict store; a re-run never pays again. Returns how many were asked."""
    todo = questions(findings, facts)
    asked = 0
    for i in range(0, len(todo), max(1, items_per_call)):
        part = todo[i:i + items_per_call]
        if hasattr(runner, "tell"):
            runner.tell("kind_heat", len(part))
        result = runner.run(prompt_for(part), ANSWER_SCHEMA, str(facts.root or "."))
        answers = (getattr(result, "output", None) or {}).get("answers") or []
        by = {str(a.get("id")): a for a in answers if isinstance(a, dict)}
        for f in part:
            a = by.get(str(f["id"]))
            rec = {"kind": "kind_heat", "level": (a or {}).get("level") or "unknown", "calls_per_day": _num((a or {}).get("calls_per_day")),
                   "trigger": str((a or {}).get("trigger") or "")[:40], "evidence": str((a or {}).get("evidence") or "")[:200],
                   "why": str((a or {}).get("why") or "")[:300]}
            store.put(answer_key(f), rec)
            facts.answers[answer_key(f)] = rec
        asked += len(part)
        if log:
            log(f"heat: asked about {len(part)} findings")
    return asked


# --- schedules in code --------------------------------------------------------------------------------------------------

def _cron_count(field_: str, lo: int, hi: int) -> int | None:
    seen: set[int] = set()
    for part in field_.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) == 0:
                return None
            step = int(s)
        if part in ("*", "?", ""):
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                return None
            a, b = int(x), int(y)
        elif part.isdigit():
            a = int(part)
            b = a if step == 1 else hi
        else:
            return None
        seen.update(range(a, b + 1, step))
    return len(seen) or None


def cron_per_day(expr: str) -> float | None:
    """Runs a day of a cron expression: 5 fields (minute hour day month weekday), 6 with seconds first, or @hourly-style."""
    e = expr.strip()
    named = {"@yearly": 1 / 365, "@annually": 1 / 365, "@monthly": 1 / 30, "@weekly": 1 / 7, "@daily": 1.0, "@midnight": 1.0, "@hourly": 24.0}
    if e in named:
        return named[e]
    m = re.match(r"^@every\s+((?:\d+(?:\.\d+)?(?:ms|s|m|h))+)$", e)
    if m:
        secs = sum(float(n) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", m.group(1)))
        return 86400.0 / secs if secs > 0 else None
    f = e.split()
    if len(f) not in (5, 6):
        return None
    secs = 1
    if len(f) == 6:
        secs = _cron_count(f[0], 0, 59)
        f = f[1:]
    mins, hours = _cron_count(f[0], 0, 59), _cron_count(f[1], 0, 23)
    if not secs or not mins or not hours:
        return None
    frac = 1.0
    if f[2] not in ("*", "?"):
        n = _cron_count(f[2], 1, 31)
        frac = (n or 31) / 30.4
    elif f[4] not in ("*", "?"):
        n = _cron_count(re.sub(r"[A-Za-z]{3}", "1", f[4]), 0, 7)
        frac = min(n or 7, 7) / 7.0
    if f[3] not in ("*", "?"):
        n = _cron_count(re.sub(r"[A-Za-z]{3}", "1", f[3]), 1, 12)
        frac *= (n or 12) / 12.0
    return secs * mins * hours * frac


_UNIT_S = {"ms": 0.001, "millisecond": 0.001, "milliseconds": 0.001, "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
           "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60, "h": 3600, "hour": 3600, "hours": 3600,
           "d": 86400, "day": 86400, "days": 86400}
_CRON_TEXT = re.compile(r"""["'`](@(?:yearly|annually|monthly|weekly|daily|midnight|hourly)|@every\s+[\dhms.]+|"""
                        r"""(?:[\d*/,?-]+\s+){4,5}[\d*/,?A-Za-z-]+)["'`]""")
_INTERVALS = [
    # Go: time.NewTicker(30 * time.Second), time.Tick(5*time.Minute), time.Sleep(10 * time.Second), Every: 5 * time.Minute
    (re.compile(r"(?:NewTicker|Tick|Sleep|Every:)\s*\(?\s*(\d+(?:\.\d+)?)\s*\*\s*time\.(Millisecond|Second|Minute|Hour)"), "go"),
    (re.compile(r"(?:NewTicker|Tick|Sleep|Every:)\s*\(?\s*time\.(Millisecond|Second|Minute|Hour)\b"), "go1"),
    # Python: asyncio.sleep(60), time.sleep(300), interval=30, seconds=30 / minutes=5 / hours=1 (APScheduler, repeat_every, timedelta)
    (re.compile(r"(?:asyncio\.sleep|time\.sleep|\bsleep)\(\s*(\d+(?:\.\d+)?)\s*(?:\*\s*(\d+(?:\.\d+)?)\s*)?\)"), "sleep_s"),
    (re.compile(r"\b(seconds|minutes|hours|days)\s*=\s*(\d+(?:\.\d+)?)"), "kw"),
    # gocron / schedule: Every(5).Minutes(), schedule.every(10).minutes
    (re.compile(r"[Ee]very\(\s*(\d+)\s*\)\.(Seconds?|Minutes?|Hours?|Days?|seconds?|minutes?|hours?|days?)\b"), "every"),
    # JS: setInterval(fn, 60000), setInterval(fn, 60 * 1000)
    (re.compile(r"setInterval\([^,]+,\s*(\d+)\s*(?:\*\s*(\d+)\s*)?(?:\*\s*(\d+)\s*)?\)"), "js"),
    # Celery crontab(minute=0, hour=2)
    (re.compile(r"crontab\(([^)]*)\)"), "crontab"),
]


def schedule_in(text: str) -> tuple[float, str] | None:
    """Runs a day stated in one or a few lines of code, with the words of what was read: a cron expression, @every, a
    ticker, a sleep in a poll loop, an interval keyword, setInterval, Celery's crontab."""
    m = _CRON_TEXT.search(text)
    if m:
        n = cron_per_day(m.group(1))
        if n:
            return n, f"schedule {m.group(1)}"
    for rx, how in _INTERVALS:
        m = rx.search(text)
        if not m:
            continue
        secs = None
        if how == "go":
            secs = float(m.group(1)) * {"Millisecond": 0.001, "Second": 1, "Minute": 60, "Hour": 3600}[m.group(2)]
        elif how == "go1":
            secs = {"Millisecond": 0.001, "Second": 1, "Minute": 60, "Hour": 3600}[m.group(1)]
        elif how == "sleep_s":
            secs = float(m.group(1)) * float(m.group(2) or 1)
        elif how == "kw":
            secs = float(m.group(2)) * _UNIT_S[m.group(1)]
        elif how == "every":
            secs = float(m.group(1)) * _UNIT_S[m.group(2).lower().rstrip("s") + "s" if not m.group(2).lower().endswith("s") else m.group(2).lower()]
        elif how == "js":
            ms = float(m.group(1)) * float(m.group(2) or 1) * float(m.group(3) or 1)
            secs = ms / 1000.0
        elif how == "crontab":
            kw = dict(re.findall(r"(minute|hour|day_of_week|day_of_month|month_of_year)\s*=\s*['\"]?([^,'\")]+)", m.group(1)))
            expr = f"{kw.get('minute', '*')} {kw.get('hour', '*')} {kw.get('day_of_month', '*')} {kw.get('month_of_year', '*')} {kw.get('day_of_week', '*')}"
            n = cron_per_day(expr)
            if n:
                return n, f"crontab {expr}"
            continue
        if secs and secs > 0:
            return 86400.0 / secs, f"every {_secs_words(secs)}"
    return None


def _secs_words(s: float) -> str:
    if s >= 86400 and s % 86400 == 0:
        return f"{s / 86400:g} d"
    if s >= 3600 and s % 3600 == 0:
        return f"{s / 3600:g} h"
    if s >= 60 and s % 60 == 0:
        return f"{s / 60:g} min"
    return f"{s:g} s"


_SCHED_CONTEXT = re.compile(r"schedul|cron|interval|periodic|repeat_every|add_job|beat_schedule|every", re.I)
# a loop that never ends, or ends only when a run flag is cleared (`while self.is_running:`, `while not self._stopped:`)
_FOREVER = re.compile(r"while\s*\(?\s*(?:True|true|1)\s*\)?\s*:?\s*\{?\s*$|^\s*for\s*\{\s*$|^\s*loop\s*\{\s*$|for\s*\(\s*;\s*;\s*\)|"
                      r"while\s+(?:not\s+)?(?:self|this)\.\w*(?:running|stop|stopped|stopping|alive|active|shutdown)\w*\s*:\s*$")


def declared_schedule(lines: list[str], lo: int, hi: int) -> tuple[float, str, int] | None:
    """A schedule the code declares between two lines (0-based slice): a cron text, @every, crontab(), setInterval, or an
    interval keyword (`Every: 24 * time.Hour`, `minutes=5`) with a schedule word nearby. (runs a day, words, line)."""
    lo, hi = max(0, lo), min(len(lines), hi)
    for i in range(lo, hi):
        text = lines[i]
        if not text.strip():
            continue
        m = _CRON_TEXT.search(text) or re.search(r"crontab\(|setInterval\(|[Ee]very\(\s*\d+\s*\)\.", text)
        if m and re.search(r"(?:\?\?|\|\||\bor\b|\bdefault\w*\s*[:=])\s*$", text[:m.start()]):
            continue        # a fallback value of a setting read from data (`policy?.cron ?? '0 6 * * *'`), not this job's schedule
        near = "\n".join(lines[max(lo, i - 6):i + 1])
        if not m and not (_SCHED_CONTEXT.search(near) and re.search(r"Every:|\b(?:seconds|minutes|hours|days)\s*=", text)):
            continue
        got = schedule_in(text)
        if got:
            paused = " (declared paused at start)" if re.search(r"StartPaused:\s*true|paused\s*=\s*True", "\n".join(lines[i:min(hi, i + 3)])) else ""
            return got[0], got[1] + paused, i + 1
    return None


def forever_loop_sleep(lines: list[str], lo: int, hi: int) -> tuple[float, str, int] | None:
    """The sleep or ticker of a loop that never ends (`while True:`, `for {`, `loop {`) between two lines."""
    lo, hi = max(0, lo), min(len(lines), hi)
    consts = None
    for i in range(lo, hi):
        if _FOREVER.search(lines[i]):
            for j in range(i + 1, min(len(lines), i + 60)):
                if re.search(r"sleep|Sleep|NewTicker|Tick\(|\.C\b|setTimeout", lines[j]):
                    text, note = lines[j], ""
                    m = re.search(r"(?:sleep|Sleep|NewTicker|Tick)\(\s*([A-Za-z_][\w.]*)\s*(?:\*\s*[\d.]+\s*)?\)", text)
                    if m:           # a named interval: the constant's value in the same file (POLL_INTERVAL = 120, or a
                        # constructor's default, `interval_minutes: int = 15` for `self.interval_minutes * 60`)
                        consts = consts if consts is not None else _file_consts(lines)
                        name = m.group(1).split(".")[-1]
                        value = consts.get(name)
                        if not value and m.group(1).startswith("self."):
                            value = _init_defaults(lines).get(name)
                            note = f" (the default of {name})" if value else ""
                        if value:
                            text = text.replace(m.group(1), value)
                    got = schedule_in(text) or schedule_in("\n".join(lines[max(lo, i - 10):i + 1]))
                    if got:
                        return got[0], got[1] + note, j + 1
                    if m:
                        return None     # the pass's own wait names a value not read here; a later sleep is a retry's
                                        # back-off (`except: await asyncio.sleep(60)`), not the interval
            return None
    return None


_CASE = re.compile(r"""^\s*case\s+["'`]([\w:.\-/]{3,80})["'`]\s*:""")
_SOURCE_EXT = (".ts", ".tsx", ".js", ".mjs", ".cjs", ".py", ".go", ".rb", ".rs", ".java", ".kt", ".cs", ".php", ".ex", ".exs")
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "vendor", ".next", "out", "coverage", "__pycache__", ".venv", "venv", "target",
              "test", "tests", "__tests__", "spec", "fixtures"}


def _cron_files(facts: Facts) -> list[tuple[str, list[str]]]:
    """The repository's source files that hold a cron text, read once per scan."""
    if facts._crons is not None:
        return facts._crons
    out: list[tuple[str, list[str]]] = []
    root = facts.root
    if root is not None:
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in _SKIP_DIRS and not x.startswith(".")]
            for name in files:
                if not name.endswith(_SOURCE_EXT) or name.startswith(".env") or re.search(r"(?:^|[._-])(?:test|spec)s?[._]", name):
                    continue
                p = os.path.join(d, name)
                try:
                    if os.path.islink(p) or os.path.getsize(p) > 1_000_000:
                        continue
                    with open(p, errors="replace") as fh:
                        text = fh.read()
                except OSError:
                    continue
                if ("*" in text or "@" in text) and _CRON_TEXT.search(text):
                    out.append((os.path.relpath(p, root), text.splitlines()))
    facts._crons = out
    return out


def keyed_schedule(path: list[tuple[str, int, int, str]], facts: Facts) -> tuple[tuple[float, str, int] | None, str]:
    """A job queue's processor that dispatches on the job's name (`switch (job.data.kind) { case 'compliance_scan': ...`),
    and a repeat definition elsewhere that pairs that name with a cron text (`data: { kind: 'compliance_scan' }, pattern:
    '* * * * *'`, BullMQ, Agenda, node-cron tables). The name must be the case whose body calls the next function down
    the path; the cron text the nearest one to the name in the file that declares it. (runs a day, words, line), where."""
    for k in range(len(path) - 1):
        callee, (cf, cs, ce, _) = path[k][3].split(".")[-1], path[k + 1]
        lines = facts.lines(cf)
        if not lines or not (0 < ce - cs <= 400):
            continue
        for i in range(cs - 1, min(ce, len(lines))):
            if not re.search(rf"\b{re.escape(callee)}\s*\(", lines[i]):
                continue
            key = None
            for j in range(i, max(cs - 2, i - 40), -1):
                m = _CASE.match(lines[j])
                if m:
                    key = m.group(1)
                    break
                if re.search(r"\bswitch\s*\(|^\s*default\s*:", lines[j]) or (j < i and re.search(r"^\s*(?:return|break)\b", lines[j])):
                    break
            if not key:
                continue
            quoted = re.compile(rf"""["'`]{re.escape(key)}["'`]""")
            best = None
            for rel, fl in _cron_files(facts):
                for a, text in enumerate(fl):
                    if not quoted.search(text) or _CASE.match(text):
                        continue
                    for b in range(max(0, a - 6), min(len(fl), a + 7)):
                        m = _CRON_TEXT.search(fl[b])
                        n = cron_per_day(m.group(1)) if m else None
                        if n and (best is None or abs(b - a) < best[0]):
                            best = (abs(b - a), n, f"schedule {m.group(1)} for '{key}'", rel, b + 1)
            if best:
                return (best[1], best[2], best[4]), f"{best[3]}:{best[4]}"
    return None, ""


def _file_consts(lines: list[str]) -> dict[str, str]:
    """Numeric constants of a file: `NAME = 120`, `const name = 30 * time.Second`, `const NAME = 60_000;` -> their text."""
    out = {}
    for text in lines:
        # module level only (a local `backoff = 2` that a retry loop doubles is not an interval), never a backoff or retry
        m = re.match(r"^(?:const\s+|var\s+|let\s+|export\s+const\s+|\s*static\s+final\s+\w+\s+|\t)?([A-Za-z_]\w*)\s*(?::\s*\w+)?\s*=\s*"
                     r"([\d_.]+(?:\s*\*\s*(?:[\d_.]+|time\.(?:Millisecond|Second|Minute|Hour)))*)\s*;?\s*(?:#.*|//.*)?$", text)
        if m and not re.search(r"backoff|retry|retries|jitter", m.group(1), re.I):
            out.setdefault(m.group(1), m.group(2).replace("_", ""))
    return out


def _init_defaults(lines: list[str]) -> dict[str, str]:
    """Numeric defaults of a Python constructor's parameters (`def __init__(self, interval_minutes: int = 15)`)."""
    out = {}
    for i, text in enumerate(lines):
        if re.match(r"\s*def\s+__init__\s*\(", text):
            sig = " ".join(lines[i:i + 12]).split("):", 1)[0]
            for name, value in re.findall(r"\b([A-Za-z_]\w*)\s*(?::\s*(?:int|float))?\s*=\s*(\d+(?:\.\d+)?)\b", sig):
                if not re.search(r"backoff|retry|retries|jitter", name, re.I):
                    out.setdefault(name, value)
    return out


# --- inference from the repository --------------------------------------------------------------------------------------

_HEALTH = re.compile(r"(?:^|/)(?:health|healthz|healthcheck|health-check|ready|readyz|readiness|live|livez|liveness|ping|metrics|status)(?:/|$)", re.I)
_ADMIN = re.compile(r"(?:^|[/_.-])(?:probe|test|tests|verify|validate|validation|setup|install|config|configs|configure|settings|admin|"
                    r"version|versions|updates|upgrade|register|registration|oauth|callback|login|logout|signup|token|exchange|"
                    r"import|export|backup|restore|seed|migrate|migration|reindex|rebuild|sync-now|debug|diagnostics|autoplan|"
                    r"suggest|preview|onboarding|invite|reset|unload|load|add|delete)(?:[/_.-]|$)", re.I)
_STARTUP = re.compile(r"(?:^|[._ ])(?:startup|on_startup|lifespan|bootstrap|init|initialize|initialise|setup|configure|load_config|"
                      r"create_app|make_app|build_app|register_routes|main)(?:$|[._ (])", re.I)
_MIDDLEWARE = re.compile(r"middleware|interceptor|before_request|after_request|authenticate|auth_required|get_current_user|"
                         r"require_auth|verify_token|current_user|ServeHTTP", re.I)
_CACHE_MISS = re.compile(r"(?:if\s+(?:not\s+)?[\w.]*(?:cache|cached|memo)\w*\s*(?:is\s+None|==\s*None|:)|"
                         r"if\s+[\w.]*(?:cache|cached)\w*\s*(?:==\s*nil|===?\s*(?:null|undefined))|get_or_set|"
                         r"lru_cache|functools\.cache\b|@cache\b|@cached|sync\.Once|once\.Do\(|cacheMiss|cache_miss|ttl_cache|TTLCache)", re.I)
# a memoizing getter: `if b.service != nil { return b.service, nil }`, `if self._client is not None: return self._client`,
# `if (this.client) return this.client`: what follows the check runs once per process
_MEMO_RX = re.compile(r"if\s+(\w+(?:\.\w+)+)\s*!=\s*nil\s*\{\s*\n\s*return\s+(\w+(?:\.\w+)+)|"
                      r"if\s+((?:self|cls)\.\w+(?:\.\w+)*)\s+is\s+not\s+None\s*:\s*\n\s*return\s+((?:self|cls)\.\w+(?:\.\w+)*)|"
                      r"if\s*\(\s*(this\.\w+(?:\.\w+)*)\s*\)\s*\{?\s*\n?\s*return\s+(this\.\w+(?:\.\w+)*)")


class _Memo:
    def __init__(self, m, name):
        self.m, self.name = m, name

    def start(self):
        return self.m.start()

    def group(self, i):
        return self.name if i == 1 else None


class _MEMO:
    """`if b.store.Pool != nil { return b.store, nil }`: the checked field is what is returned, or a field of it."""
    @staticmethod
    def search(text: str):
        for m in _MEMO_RX.finditer(text):
            checked, returned = next((m.group(i), m.group(i + 1)) for i in (1, 3, 5) if m.group(i))
            if checked == returned or checked.startswith(returned + "."):
                return _Memo(m, returned)
        return None
_RANGE = {"http":(100.0, 10_000.0), "consumer": (100.0, 100_000.0), "health": (2_880.0, 86_400.0), "admin": (1.0, 50.0),
          "cli": (0.0, 10.0), "startup": (0.0, 24.0), "test": (0.0, 0.0), "middleware": (1_000.0, 100_000.0)}


def _geo(rng) -> float | None:
    lo, hi = rng
    if hi <= 0:
        return 0.0
    return math.sqrt(max(lo, hi / 1000.0, 0.01) * hi)


def _fn_of_path(entry: str) -> tuple[str, int, int, str] | None:
    m = re.match(r"^(.*?):(\d+)-(\d+) (.*)$", str(entry or ""))
    return (m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)) if m else None


_HEALTH_WORD = re.compile(r"health|healthz|healthcheck|health-check|ready|readyz|readiness|live|livez|liveness|ping|metrics|status", re.I)
_ROUTE_PREFIX = re.compile(r"api|v\d+|-|_|internal|system|sys", re.I)


def health_route(name: str) -> bool:
    """A probe a machine polls: the whole route, a prefix aside (`/api`, `/v1`, `/-`), is a health word (`/healthz`,
    `/api/status`, `/health/ready`), it takes no parameter and is read, not written. A route that only has such a word
    in its path (`/api/og/status`, `POST /connections/{id}/health`) is a route like any other."""
    method, _, route = str(name or "").strip().rpartition(" ")
    if method and method.upper().split()[-1] not in ("GET", "HEAD", "ANY", "ALL"):
        return False
    segs = [s for s in route.strip("/").split("/") if s]
    while segs and _ROUTE_PREFIX.fullmatch(segs[0]):
        segs = segs[1:]
    return 1 <= len(segs) <= 2 and all(_HEALTH_WORD.fullmatch(s) for s in segs)


def infer(site: dict, f: dict, facts: Facts) -> dict | None:
    """Rules over the entry points that reach the site, its loops and the code around it. Returns a candidate
    {level, calls_per_day, range, confidence, basis[]} or None when the code tells nothing."""
    st = facts.settings
    origins = [o for o in (site.get("origins") or (f.get("origin") or {}).get("entry_points") or []) if isinstance(o, dict)]
    role = site.get("role") or (f.get("origin") or {}).get("role") or ""
    file = (f.get("site") or {}).get("file") or site.get("file") or ""
    line = int((f.get("site") or {}).get("line") or site.get("line") or 0)
    basis: list[dict] = []
    best = None     # (per_day or None, range, level, confidence, code-fact?)

    def take(rng, level, conf, code, text, evidence="", fact=False, per_day=None):
        nonlocal best
        item = {"source": "inferred", "code": code, "text": text[:160]}
        if rng is not None:
            item["range"] = [round(rng[0], 2), round(rng[1], 2)]
        if per_day is not None:
            item["calls_per_day"] = round(per_day, 3)
        if evidence:
            item["evidence"] = evidence
        basis.append(item)
        # a code fact (a declared schedule) wins; otherwise the hottest entry point: a site reached from a route and a
        # command runs at least as often as the route
        rank = (1 if fact else 0, per_day if per_day is not None else (_geo(rng) or 0.0) if rng is not None else 0.0)
        if best is None or rank > best[5]:
            best = (per_day, rng, level, conf, fact, rank, item)

    if role in ("test",) or site.get("is_test") or (origins and all(o.get("kind") == "test" for o in origins)):
        take((0.0, 0.0), "cold", "medium", "test", "test code or reached only from tests: never runs in production")
    elif role in ("script", "tool", "migration", "migrations", "cli") and not origins:
        take(_RANGE["cli"], "cold", "low", "script", f"{role} code: runs when someone runs it")

    # schedules, only where the code declares one: the entry point's registration (a cron text, @every, a Schedule block's
    # interval), the functions on the path (a definition builder holding the schedule), and a forever-loop's sleep in a
    # job's own function or a poll loop around the site. A sleep in a retry loop or a timeout is never a schedule.
    seen_sched = False
    for o in origins[:5]:
        kind, name = o.get("kind") or "", str(o.get("name") or "")
        if kind not in ("job", "workflow", "activity", "consumer", "main"):
            continue
        got, where = None, ""
        ef, el = o.get("file") or "", int(o.get("line") or 0)
        lines = facts.lines(ef)
        if lines and el:
            got = declared_schedule(lines, el - 5, el + 8)
            where = f"{ef}:{got[2]}" if got else ""
        if got is None and name and _CRON_TEXT.search(f'"{name}"'):
            n = schedule_in(f'"{name}"')
            got = (n[0], n[1], el) if n else None
            where = f"{ef}:{el}"
        path = [p for p in (_fn_of_path(x) for x in o.get("path") or []) if p]
        if got is None:
            for pf, ps, pe, _ in path:
                pl = facts.lines(pf)
                if pl and 0 < pe - ps <= 150:
                    got = declared_schedule(pl, ps - 1, pe)
                    if got:
                        where = f"{pf}:{got[2]}"
                        break
        if got is None and kind == "job" and path:
            got, where = keyed_schedule(path, facts)
        if got is None and kind == "job" and path:
            jf, js, je, _ = path[-1]
            jl = facts.lines(jf)
            if jl and 0 < je - js < 400:
                got = forever_loop_sleep(jl, js - 1, je)
                where = f"{jf}:{got[2]}" if got else ""
        if got:
            n, words, _ln = got
            take((n, n), level_of(n, st), "medium", "schedule", f"{kind} {name[:60]}: {words} ({per_day_words(n)}/day)",
                 evidence=where, fact=True, per_day=n)
            seen_sched = True
            break
    ls = site.get("loop_summary") or {}
    # a loop that never ends around the site or up its callers (`while True:` ... `sleep(POLL_INTERVAL)`): one pass per sleep
    # only under a background entry point: a request handler's watch loop runs while someone keeps a connection open
    background = [o for o in origins[:5] if o.get("kind") in ("job", "main", "workflow", "activity", "consumer")]
    loops = ([ls] + list(site.get("loop_context") or []) if background and len(background) == len(origins[:5]) else []) \
        + [c for o in background for c in o.get("loop_context") or []]
    # a loop that never ends farther up than every route: it is not inside a request, it is its own caller (a scheduler's
    # `while self.is_running:` started at boot, beside a route that triggers the same work by hand)
    fore = [int(o.get("hops") or 0) for o in origins if o.get("kind") not in ("job", "main", "workflow", "activity", "consumer")]
    if fore and len(origins) == int(site.get("origin_count") or len(origins)):
        loops += [c for c in site.get("loop_context") or [] if isinstance(c, dict) and int(c.get("hop") or 0) > max(fore)]
    for lp in loops:
        if seen_sched:
            break
        if not lp or not (lp.get("kind") == "retry-poll" or lp.get("form") == "infinite") or not lp.get("file") or not lp.get("line"):
            continue
        lines = facts.lines(lp["file"])
        got = forever_loop_sleep(lines, int(lp["line"]) - 1, int(lp["line"]) + 1) if lines else None
        if got:
            n, words, ln = got
            take((n, n), level_of(n, st), "medium", "poll_loop", f"poll loop at {lp['file']}:{lp['line']}: {words} ({per_day_words(n)} passes/day)",
                 evidence=f"{lp['file']}:{ln}", fact=True, per_day=n)
            seen_sched = True

    # the kind of entry point
    for o in origins[:5]:
        kind, name = o.get("kind") or "", str(o.get("name") or "")
        where = f"{o.get('file')}:{o.get('line')}"
        path_syms = " ".join((_fn_of_path(x) or ("", 0, 0, ""))[3] for x in o.get("path") or [])
        if kind == "http":
            route = name.split(" ", 1)[-1]
            if name.startswith("TAURI "):       # a desktop app's command: one user per install, so no request range
                basis.append({"source": "inferred", "code": "desktop_command", "evidence": where,
                              "text": f"desktop app command {route[:60]}: once per user action, one user per install; how often is not known"[:160]})
            elif name.startswith("RENDER "):     # a template context processor (discover/origins.py)
                take(_RANGE["middleware"], "warm", "low", "context_processor",
                     f"template context processor {route[:60]}: on every rendered page", evidence=where)
            elif health_route(name):
                take(_RANGE["health"], "warm", "low", "health_check", f"health check or metrics route {name[:60]}: polled every few seconds",
                     evidence=where)
            elif _ADMIN.search(route) or _ADMIN.search(path_syms.split(" ")[-1] if path_syms else ""):
                word = (_ADMIN.search(route) or _ADMIN.search(path_syms)).group(0).strip("/_.-")
                take(_RANGE["admin"], "cold", "low", "admin_route", f"route {name[:60]}: a person triggers it ({word})", evidence=where)
            elif _MIDDLEWARE.search(path_syms):
                take(_RANGE["middleware"], "warm", "low", "middleware", "on every request's path (middleware or auth)", evidence=where)
            else:
                take(_RANGE["http"], "warm", "low", "http_route", f"HTTP route {name[:60]}: once per request; traffic not known", evidence=where)
        elif kind == "consumer":
            take(_RANGE["consumer"], "warm", "low", "consumer", f"consumer {name[:60]}: once per message; volume not known", evidence=where)
        elif kind in ("job", "workflow", "activity") and not seen_sched:
            if _STARTUP.search(name) or _STARTUP.search(path_syms):
                take(_RANGE["startup"], "cold", "low", "startup", f"{kind} {name[:60]} on a start-up path", evidence=where)
            else:
                basis.append({"source": "inferred", "code": "job_no_schedule",
                              "text": f"{kind} {name[:60]}: background work; no schedule found in the code"[:160], "evidence": where})
        elif kind == "cli":
            take(_RANGE["cli"], "cold", "medium", "cli", f"command-line entry {name[:60]}: runs when someone runs it", evidence=where)
        elif kind == "main" and not seen_sched:
            if _STARTUP.search(path_syms.replace(" main", "")) and not ls:
                take(_RANGE["startup"], "cold", "low", "startup", "reached from process start-up only", evidence=where)
            else:
                basis.append({"source": "inferred", "code": "main", "text": f"reached from process start ({name[:60]}); how often after that "
                              "is not known"[:160], "evidence": where})

    # a getter that returns what it built before (`if b.service != nil { return b.service }`): the code after the check runs
    # once per process, however often the getter is called
    lines = facts.lines(file)
    if lines and line:
        fn = _function_range(site, f)
        lo = max(0, (fn[0] if fn else line - 12) - 1)
        near = "\n".join(lines[lo:line])
        memo = _MEMO.search(near)
        if memo:
            at = lo + 1 + near[:memo.start()].count("\n")
            item = {"source": "inferred", "code": "memoized", "range": [0.0, 24.0], "evidence": f"{file}:{at}",
                    "text": f"once per process: {memo.group(1) or memo.group(2) or memo.group(3)} is returned when already set "
                            f"(line {at})"[:160]}
            return {"level": "cold", "calls_per_day": None, "range": [0.0, 24.0], "confidence": "medium", "basis": [item] + basis,
                    "why": item["text"] + (f"; the caller runs more often ({basis[0]['text'][:80]})" if basis else "")}

    # modifiers: a per-item loop, a cache-miss branch, many entry points
    if best is not None:
        per_day, rng, level, conf, fact, rank, item = best
        mods = []
        # a background entry point whose rate the code does not state: a cold guess (a command, an admin route) beside it
        # cannot make the site cold
        live = [o for o in origins[:5] if o.get("kind") in ("job", "workflow", "activity", "consumer", "main")]
        if level == "cold" and not fact and live and not seen_sched and item.get("code") not in ("test",):
            o = live[0]
            basis.remove(item)
            basis.insert(0, item)
            return {"level": "unknown", "calls_per_day": None, "range": None, "confidence": "low", "basis": basis,
                    "why": f"also reached from {o.get('kind')} {str(o.get('name'))[:60]}, whose rate the code does not state"}
        if ls.get("kind") == "per-item" or (ls and ls.get("query_per_item")):
            # once per item: more often than the entry point, by a number nobody knows; the figure stays the entry's
            hi = (rng[1] if rng else 0) * 10
            rng = (rng[0], hi) if rng else None
            basis.append({"source": "inferred", "code": "per_item", "text": f"per item of a collection (loop at {ls.get('file')}:{ls.get('line')})"[:160],
                          "evidence": f"{ls.get('file')}:{ls.get('line')}"})
            mods.append("at least once per pass, once per item of a collection")
        lines = facts.lines(file)
        if lines and line:
            fn = _function_range(site, f)
            lo = max(0, (fn[0] if fn else line - 12) - 2)
            near = "\n".join(lines[lo:line])
            if _CACHE_MISS.search(near):
                rng = (rng[0] / 100.0, rng[1] / 10.0) if rng else None
                per_day = per_day / 100.0 if per_day is not None else None
                if per_day is not None:
                    level = level_of(per_day, st)
                mods.append("only on a cache miss")
                basis.append({"source": "inferred", "code": "cache_miss", "text": "runs only on a cache miss (a cache check comes first)",
                              "evidence": f"{file}:{lo + 1 + next((i for i, x in enumerate(lines[lo:line]) if _CACHE_MISS.search(x)), 0)}"})
        n = int(site.get("origin_count") or 0)
        if n >= 8 and rng and not fact:
            rng = (rng[0], rng[1] * min(n, 5))
            basis.append({"source": "inferred", "code": "many_entries", "text": f"reached from {n} entry points"})
            mods.append(f"reached from {n} entry points")
        if not fact and rng is not None:
            level = level_of(_geo(rng), st)     # an inferred level follows its range
        if level == "hot" and not fact:
            level = "warm"          # no hot label rests on a guess
        basis.remove(item)
        basis.insert(0, item)           # the item the level rests on comes first
        return {"level": level, "calls_per_day": per_day if fact else None, "range": [round(rng[0], 2), round(rng[1], 2)] if rng else None,
                "confidence": conf, "basis": basis, "why": "; ".join([item["text"]] + mods)[:200]}
    if basis:
        return {"level": "unknown", "calls_per_day": None, "range": None, "confidence": "low", "basis": basis, "why": basis[0]["text"]}
    return None


def _function_range(site: dict, f: dict) -> tuple[int, int] | None:
    for o in site.get("origins") or []:
        p = _fn_of_path((o.get("path") or [None])[0])
        if p and p[0] == ((f.get("site") or {}).get("file") or site.get("file")):
            return p[1], p[2]
    return None


# --- measured: the pulled workload along the call graph -----------------------------------------------------------------

def _measured_for(site: dict, f: dict, facts: Facts) -> dict | None:
    """A lower bound from production statements on the finding's path: its own function, the functions between it and the
    entry point, then a statement reached from the same entry point alone."""
    file = (f.get("site") or {}).get("file") or site.get("file") or ""
    symbol = (f.get("site") or {}).get("symbol") or site.get("symbol") or ""
    st = facts.settings
    origins = [o for o in site.get("origins") or (f.get("origin") or {}).get("entry_points") or [] if isinstance(o, dict)]

    def usable(recs):
        return [r for r in recs if not r["in_loop"]]

    def pick(recs, code, conf, text_of):
        recs = sorted(recs, key=lambda r: -(r["per_day"] / r["shared"]))
        r = recs[0]
        n = r["per_day"] / r["shared"]
        c = conf if r["shared"] == 1 else "low"
        shared = "" if r["shared"] == 1 else f"; the statement is shared by {r['shared']} call sites, split evenly"
        return {"per_day": n, "confidence": c, "code": code, "statements": len(recs), "rec": r,
                "text": (text_of(r, len(recs)) + f" (production, {r['window']}{shared})")[:200]}

    # 1. the finding's own function
    own = usable(facts.by_function.get((file, symbol), [])) if symbol else []
    if own:
        return pick(own, "same_function", "high", lambda r, k: f"{symbol} runs at least {per_day_words(r['per_day'] / r['shared'])}/day: "
                    f"its statement at {r['file']}:{r['line']} ran that often" + (f" ({k} statements)" if k > 1 else ""))
    # 2. a function between the site and its entry point
    on_path = []
    for o in origins:
        for x in (o.get("path") or [])[1:]:
            p = _fn_of_path(x)
            if not p:
                continue
            pf, ps, pe, psym = p
            for r in usable(facts.by_file.get(pf, [])):
                if ps <= int(r["line"] or 0) <= pe:
                    on_path.append({**r, "_caller": psym})
    if on_path:
        return pick(on_path, "caller_on_path", "medium",
                    lambda r, k: f"its caller {r['_caller']} runs at least {per_day_words(r['per_day'] / r['shared'])}/day "
                                 f"(statement at {r['file']}:{r['line']})")
    # 3. the entry points it shares with a statement reached from those entry points only, with no loop on the way: they
    # run at least N times a day together, and the finding is reached from every one of them
    mine = {entry_key(o): o for o in origins if o.get("kind") != "test"}
    hits = []
    for key, recs in facts.by_entry.items():
        if key and key <= set(mine):
            r = max(recs, key=lambda x: x["per_day"] / x["shared"])
            hits.append((key, r, len(recs)))
    if hits:
        key, r, k = max(hits, key=lambda t: (t[1]["per_day"] / t[1]["shared"], -len(t[0])))
        names = [f"{mine[e].get('kind')} {str(mine[e].get('name'))[:50]}" for e in sorted(key)]
        conf = "medium" if len(key) == 1 and len(mine) == 1 else "low"
        what = f"its entry point {names[0]}" if len(names) == 1 else f"its {len(names)} entry points ({', '.join(names[:2])}{', ...' if len(names) > 2 else ''})"
        return pick([r], "same_entry", conf,
                    lambda r_, k_: f"{what} run at least {per_day_words(r_['per_day'] / r_['shared'])}/day: a statement reached only "
                                   f"from {'it' if len(names) == 1 else 'them'}, with no loop, ran that often ({r_['file']}:{r_['line']})")
    return None


def _seen_in_production(site: dict, f: dict, facts: Facts) -> dict | None:
    """A basis without a figure: a statement reached only from the finding's entry points ran in the pulled window, through a
    loop, so the entry points ran but how often is not known. Never decides a level."""
    origins = [o for o in site.get("origins") or (f.get("origin") or {}).get("entry_points") or [] if isinstance(o, dict)]
    mine = {entry_key(o) for o in origins if o.get("kind") != "test"}
    for key, recs in facts.seen_entry.items():
        if key and key <= mine:
            r = max(recs, key=lambda x: x["per_day"])
            return {"source": "measured", "code": "seen_in_window",
                    "text": (f"its entry point{'s' if len(key) > 1 else ''} ran in production: a statement reached only from "
                             f"{'them' if len(key) > 1 else 'it'} ran {per_day_words(r['per_day'])}/day through a loop, so how often "
                             f"the entry runs is not known ({r['window']})")[:200], "evidence": f"{r['file']}:{r['line']}"}
    return None


def _counts_for(site: dict, f: dict, facts: Facts) -> dict | None:
    if not facts.counts:
        return None
    file = (f.get("site") or {}).get("file") or site.get("file") or ""
    symbol = (f.get("site") or {}).get("symbol") or site.get("symbol") or ""
    origins = [o for o in site.get("origins") or (f.get("origin") or {}).get("entry_points") or [] if isinstance(o, dict)]
    hits = []
    for c in facts.counts:
        t = c["norm"]
        if t in (f"{file}:{symbol}", f"{file}:{(f.get('site') or {}).get('line')}") or (symbol and t == symbol):
            hits.append((c, "this function"))
            continue
        for o in origins:
            name = str(o.get("name") or "")
            if (o.get("kind") == "http" and _route_matches(t, norm_route(name) or "")) or t == name or t == f"{o.get('file')}:{o.get('line')}":
                hits.append((c, f"{o.get('kind')} {name[:60]}"))
                break
            if any((p := _fn_of_path(x)) and t in (f"{p[0]}:{p[3]}", p[3]) for x in o.get("path") or []):
                hits.append((c, f"handler {t[:60]}"))
                break
    if not hits:
        return None
    total = sum(c["per_day"] for c, _ in hits)
    c0 = hits[0][0]
    return {"per_day": total, "confidence": "high" if len(hits) == 1 else "medium", "code": "imported_counts",
            "text": f"{per_day_words(total)}/day from imported counts of " + ", ".join(w for _, w in hits[:3])
                    + f" ({c0['source']}, {c0['window_hours']:g} h)", "evidence": c0["file"]}


def note_entries(root: Path | None, out_dir: Path | None) -> dict:
    """Active `expect` learnings with calls_per_day of a person or production, as heat targets: an entry point (the route
    or job name), `file:symbol`, or a finding id -> (calls per day, the learning's id). codecop.toml's [heat.entries] win."""
    if root is None:
        return {}
    try:
        from . import learnings as L
        st = L.reader(Path(root), Path(out_dir) if out_dir else None)
        entries = st.entries() if st is not None else []
    except Exception:       # noqa: BLE001 -- a note is never worth a failed heat
        return {}
    out: dict = {}
    for e in entries:
        v = e.get("value") or {}
        if e["status"] != "active" or e["kind"] != "expect" or "calls_per_day" not in v or e["basis"] not in ("user", "production"):
            continue
        for a in e.get("about") or []:
            k, _, rest = a.partition(":")
            target = rest if k in ("entry", "finding") else rest.replace("#", ":", 1) if k == "symbol" else ""
            if target and target not in out:
                out[target] = (float(v["calls_per_day"]), e["id"])
    return out


def _override_for(site: dict, f: dict, facts: Facts) -> dict | None:
    toml = facts.settings.get("entries") or {}
    notes = facts.settings.get("note_entries") or {}
    entries = {**{t: v for t, (v, _) in notes.items()}, **toml}
    if not entries:
        return None
    file = (f.get("site") or {}).get("file") or site.get("file") or ""
    symbol = (f.get("site") or {}).get("symbol") or site.get("symbol") or ""
    origins = [o for o in site.get("origins") or (f.get("origin") or {}).get("entry_points") or [] if isinstance(o, dict)]
    for target, value in sorted(entries.items(), key=lambda kv: kv[0] not in toml):
        t = norm_target(target)
        hit = None
        if target in (f.get("id"), f"{file}:{symbol}", f"{file}:{(f.get('site') or {}).get('line')}"):
            hit = "this finding" if target == f.get("id") else "this function"
        else:
            for o in origins:
                name = str(o.get("name") or "")
                if (o.get("kind") == "http" and _route_matches(t, norm_route(name) or "")) or target == name \
                        or target == f"{o.get('file')}:{o.get('line')}":
                    hit = f"{o.get('kind')} {name[:60]}"
                    break
        if hit:
            n = _num(value)
            if target not in toml:
                lid = notes[target][1]
                return {"per_day": n, "level": level_of(n, facts.settings), "code": "learning", "confidence": "high",
                        "text": f"learning {lid}: {per_day_words(n)}/day for {target[:80]} ({hit})"[:200], "evidence": lid}
            return {"per_day": n, "level": level_of(n, facts.settings) if n is not None else str(value).lower(), "code": "override",
                    "confidence": "high", "text": f"codecop.toml [heat.entries] {target!r} = {value!r} ({hit})"[:200],
                    "evidence": "codecop.toml"}
    return None


def _agent_for(f: dict, facts: Facts) -> dict | None:
    a = facts.answers.get(answer_key(f))
    if not a:
        return None
    ev = cited(facts.root, a.get("evidence"))
    if not ev or a.get("level") not in ("hot", "warm", "cold"):
        return {"ignored": True, "text": "the agent's answer cited no line that exists" if not ev else "the agent could not tell"}
    n = _num(a.get("calls_per_day"))
    level = level_of(n, facts.settings) if n is not None else a["level"]
    if level == "hot":
        level = "warm"      # an answer is a claim, not a measurement: no hot label rests on it
    return {"per_day": n, "level": level, "confidence": "medium" if n is not None else "low", "code": "agent",
            "text": f"agent, citing {ev}: {a.get('trigger') or a['level']}" + (f", about {per_day_words(n)}/day" if n is not None else "")
                    + (f" ({a['why'][:80]})" if a.get("why") else ""), "evidence": ev}


# --- the gain a finding proved, and the per-day effect --------------------------------------------------------------------

def gain_of(f: dict) -> dict:
    """{proven, log, per_call_ms?, measure?, ratio?}: what the finding's verdict measure proved, on a log10 scale."""
    state = (f.get("outcome") or {}).get("state")
    proven = state == "fixed"
    out = {"proven": proven, "log": 0.0}
    if not proven:
        return out
    ms = [m for m in ((f.get("proof") or {}).get("measures") or []) if isinstance(m, dict) and m.get("verdict", True)]
    for m in ms:
        b, a = _num(m.get("before")), _num(m.get("after"))
        if m.get("unit") == "ms" and b is not None and a is not None and b > a and m.get("better", "lower") == "lower":
            out.update(per_call_ms=round(b - a, 4), measure=m.get("name"), log=math.log10(1 + (b - a)))
            break
    else:
        for m in ms:
            b, a = _num(m.get("before")), _num(m.get("after"))
            if b is None or a is None:
                continue
            r = (b / a if a else b) if m.get("better", "lower") == "lower" else (a / b if b else a)
            if r and r > 1:
                out.update(ratio=round(r, 3), measure=m.get("name"), log=math.log10(r))
                break
    if f.get("harm") in ("correctness", "both"):
        out["log"] = max(out["log"], 1.0)
    return out


# --- one finding's heat -----------------------------------------------------------------------------------------------

def compute(f: dict, facts: Facts) -> dict:
    """The heat of one finding of any kind (query findings: `compute_query`)."""
    st = facts.settings
    site = facts.sites.get(f.get("id")) or facts.by_place.get(((f.get("site") or {}).get("file") or "",
                                                                int((f.get("site") or {}).get("line") or 0))) or {}
    if f.get("kind") == "rls":
        # a policy runs with every statement on its table: its frequency is theirs, never that of the migration file
        # that declares it. The statement it was measured with stands for them; with none, how often is not known
        ss = f.get("statement_site") if isinstance(f.get("statement_site"), dict) else {}
        site = facts.statements.get((ss.get("file") or "", int(ss.get("line") or 0))) or {"role": "app"}
        f = {**f, "origin": {}} if not site.get("origins") else f
    basis: list[dict] = []
    chosen = None           # (source, level, per_day, range, confidence)

    ov = _override_for(site, f, facts)
    if ov:
        basis.append({"source": "user", "code": ov["code"], "text": ov["text"], "evidence": ov["evidence"],
                      **({"calls_per_day": round(ov["per_day"], 3)} if ov["per_day"] is not None else {})})
        chosen = ("user", ov["level"], ov["per_day"], None, "high", ov["text"])
    me = _measured_for(site, f, facts)
    if me:
        r = me["rec"]
        basis.append({"source": "measured", "code": me["code"], "text": me["text"], "calls_per_day": round(me["per_day"], 3),
                      "evidence": f"{r['file']}:{r['line']}", "statements": me["statements"]})
        if chosen is None:
            lvl = level_of(me["per_day"], st)
            if lvl == "hot" and r["shared"] > 1:
                lvl = "warm"        # a statement shared by several sites is split evenly: a guess, so never hot
            chosen = ("measured", lvl, me["per_day"], None, me["confidence"], me["text"])
    elif facts.seen_entry:
        seen = _seen_in_production(site, f, facts)
        if seen:
            basis.append(seen)
    co = _counts_for(site, f, facts)
    if co:
        basis.append({"source": "user", "code": co["code"], "text": co["text"][:200], "calls_per_day": round(co["per_day"], 3),
                      "evidence": co["evidence"]})
        if chosen is None:
            chosen = ("user", level_of(co["per_day"], st), co["per_day"], None, co["confidence"], co["text"])
    inf = infer(site, f, facts)
    if inf:
        basis += inf["basis"]
        memo = bool(inf["basis"]) and inf["basis"][0].get("code") == "memoized"
        if (chosen is None or (memo and chosen[0] != "user")) and inf["level"] != "unknown":
            # a memoizing getter runs the line once per process: a measured rate of the function is not the line's
            chosen = ("inferred", inf["level"], inf["calls_per_day"], inf["range"], inf["confidence"], inf["why"])
        unknown_why = inf["why"] if inf["level"] == "unknown" else ""
    else:
        unknown_why = ""
    ag = _agent_for(f, facts)
    if ag:
        if ag.get("ignored"):
            basis.append({"source": "agent", "code": "agent_ignored", "text": ag["text"]})
        else:
            basis.append({"source": "agent", "code": "agent", "text": ag["text"][:200], "evidence": ag["evidence"],
                          **({"calls_per_day": round(ag["per_day"], 3)} if ag["per_day"] is not None else {})})
            if chosen is None:
                chosen = ("agent", ag["level"], ag["per_day"], None, ag["confidence"], ag["text"])
    if chosen is None and unknown_why:
        chosen = ("none", "unknown", None, None, "low", unknown_why)
    return finish(f, chosen, basis, st)


def finish(f: dict, chosen, basis: list[dict], st: dict | None = None) -> dict:
    st = st or settings_of(None)
    source, level, per_day, rng, conf, why = chosen or ("none", "unknown", None, None, "low", "")
    g = gain_of(f)
    if per_day is not None:
        heat_log = math.log10(1 + per_day)
    elif rng:
        heat_log = math.log10(1 + (_geo(rng) or 0))
        heat_log = min(heat_log, 3.99) if level != "hot" else heat_log     # a range never sorts as hot
    else:
        heat_log = LEVEL_WEIGHT.get(level, UNKNOWN_WEIGHT)
    if f.get("harm") in ("correctness", "both"):
        heat_log = max(heat_log, UNKNOWN_WEIGHT)       # a hang or a lost update is not pushed down by coldness
    out = {"schema_version": SCHEMA_VERSION, "level": level, "calls_per_day": round(per_day, 3) if per_day is not None else None,
           "range": rng, "confidence": conf, "source": source, "why": str(why or "")[:200], "basis": basis[:12], "proven": g["proven"],
           "gain_log": round(g["log"], 4), "heat_log": round(heat_log, 4), "rank": round(heat_log + g["log"], 4)}
    if g["proven"] and g.get("per_call_ms") and per_day is not None and g.get("measure") in PER_CALL_MS:
        out["effect"] = {"per_call_ms": g["per_call_ms"], "per_day_ms": round(per_day * g["per_call_ms"], 1), "measure": g["measure"],
                         "estimate": True}
    out["words"] = words(out, f)
    return out


def words(h: dict, f: dict | None = None) -> str:
    """One line: the level and its basis; a per-day effect only as an estimate with its basis, never as a measured saving."""
    level = h.get("level") or "unknown"
    why = h.get("why") or ""
    if level == "unknown":
        return "How often this runs is not known" + (f" ({why})" if why else "")
    if level == "cold":
        return f"Runs rarely: {why}" if why else "Runs rarely"
    n = h.get("calls_per_day")
    head = f"{LEVEL_WORDS[level]}: " + (f"about {per_day_words(n)} calls/day" if n is not None else
                                        (f"{_range_words(h['range'])} calls/day (a rough range)" if h.get("range") else "rate not known"))
    eff = h.get("effect")
    if eff:
        head += (f" × {eff['per_call_ms']:.3g} ms {PER_CALL_MS.get(eff['measure'], 'saved per call')} "
                 f"≈ {_duration_words(eff['per_day_ms'])}/day (an estimate)")
    return f"{head} ({why})" if why else head


def compute_query(f: dict, facts: Facts | None = None) -> dict | None:
    """A query finding's heat from its own measured executions (`real` / `load`); its ranking is left as it is."""
    real = f.get("real") if isinstance(f.get("real"), dict) else f.get("load") if isinstance(f.get("load"), dict) else None
    per_day = None
    window = ""
    if real:
        per_day = _num(real.get("executions_per_day"))
        if per_day is None and facts is not None:
            m = facts.measured.get(f.get("id"))
            per_day = m["per_day"] if m else None
            window = m["window"] if m else ""
        elif per_day is not None and _num(real.get("window_hours")):
            window = f"a {real['window_hours']:g} h window"
    if per_day is None:
        if facts is not None and facts.measured.get(f.get("id")):
            m = facts.measured[f["id"]]
            per_day, window = m["per_day"], m["window"]
    if per_day is None and facts is not None:
        # a schedule the code declares is a fact, as for the kinds (a guess from the kind of entry point is not used here)
        s = f.get("site") if isinstance(f.get("site"), dict) else {}
        site = facts.statements.get((s.get("file") or "", int(s.get("line") or 0))) or {}
        inf = infer(site, f, facts) if site else None
        top = (inf or {}).get("basis") or [{}]
        if inf and top[0].get("code") in ("schedule", "poll_loop") and inf.get("calls_per_day"):
            return finish(f, ("inferred", inf["level"], inf["calls_per_day"], inf["range"], inf["confidence"], inf["why"]), inf["basis"],
                          facts.settings)
    if per_day is None:
        return finish(f, None, [], facts.settings if facts else None)
    basis = [{"source": "measured", "code": "executions", "calls_per_day": round(per_day, 3),
              "text": f"this statement ran {per_day_words(per_day)} times/day in production" + (f" ({window})" if window else "")}]
    return finish(f, ("measured", level_of(per_day, facts.settings if facts else None), per_day, None, "high", basis[0]["text"]), basis,
                  facts.settings if facts else None)


# --- ranking and applying ---------------------------------------------------------------------------------------------

def rank_key(f: dict):
    """Sort key: proven gain first, then by the worth its kind rates (`worth.level` high, medium: a named doubt, low:
    lower value, last), then heat x gain (log scale), then the finding's own order."""
    h = f.get("heat") or {}
    return (0 if h.get("proven") else 1, WORTH_ORDER.get((f.get("worth") or {}).get("level"), 0), -(h.get("rank") or 0.0))


WORTH_ORDER = {"medium": 1, "low": 2}     # any other worth (high, absent) first


def annotate(findings: list[dict], facts: Facts, *, sort: bool = True) -> list[dict]:
    """Every finding of a kind gets `heat`; returned in rank order (a stable sort, so ties keep the kind's order)."""
    for f in findings:
        try:
            f["heat"] = compute(f, facts)
        except Exception as e:      # noqa: BLE001 -- heat must never lose a finding
            f["heat"] = finish(f, None, [{"source": "none", "code": "error", "text": f"heat could not be worked out ({type(e).__name__})"}],
                               facts.settings)
    return sorted(findings, key=rank_key) if sort else findings


def summary(findings: list[dict]) -> dict:
    """Counts by level and by source (the source mix)."""
    from collections import Counter
    hs = [f.get("heat") or {} for f in findings]
    return {"findings": len(hs), "levels": {lv: sum(1 for h in hs if h.get("level") == lv) for lv in LEVELS},
            "sources": dict(Counter(h.get("source") or "none" for h in hs).most_common())}


def apply_to_report(data: dict, facts: Facts) -> dict:
    """findings.json: heat on every finding (queries from their measured executions, their order kept), the other kinds
    re-ranked within each kind and numbered again in that order, and `heat` = the source mix per kind."""
    from .kinds import QUERY, get
    findings = data.get("findings") or []
    queries = [f for f in findings if (f.get("kind") or QUERY) == QUERY]
    for f in queries:
        h = compute_query(f, facts)
        if h is not None:
            f["heat"] = h
    out = list(queries)
    mix = {}
    by_kind: dict[str, list[dict]] = {}
    for f in findings:
        if (f.get("kind") or QUERY) != QUERY:
            by_kind.setdefault(f["kind"], []).append(f)
    for name, fs in by_kind.items():
        fs = annotate(fs, facts)
        k = get(name)
        if k is not None:
            for i, f in enumerate(fs, 1):
                f["finding"] = f"{k.prefix}-{i:03d}"
        out += fs
        mix[name] = summary(fs)
    if queries:
        mix[QUERY] = summary(queries)
    data["findings"] = out
    if mix:
        data["heat"] = {"schema_version": SCHEMA_VERSION, "by_kind": mix,
                        "workloads": [{"engine": w["engine"], "window": w["window"]} for w in facts.workloads],
                        "counts": len(facts.counts), "overrides": len(facts.settings.get("entries") or {})}
    return data


def cross_kind(findings: list[dict]) -> list[dict]:
    """Every finding of every kind in one order: proven gain first, then heat x gain."""
    return sorted(findings, key=rank_key)


def register_budget() -> None:
    from . import budget
    budget.register_queue_kind("kind_heat", step="kind_heat", label="heat", next_step="ask_agent_about_heat", items_per_call=6,
                               cost=(0.03, 0.08))


register_budget()
