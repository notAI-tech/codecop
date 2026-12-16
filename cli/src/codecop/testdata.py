"""Saved test data: what a scan generated for its sandbox, kept between runs and reused by key.

Kinds (`kind` in every record; more can be added): `database`, the tables of a sandbox database (PostgreSQL,
ClickHouse), and `regex_inputs`, the generated inputs regex findings are timed on (kinds/regex).

A database is kept as one clean saved copy per out dir (one repository) and engine: a data volume of the container
runtime, described by a record, `<out>/testdata/database-<engine>.json`. A run never opens the saved copy itself. It
works on a plain copy (a new volume, files copied while no server runs), and a table whose load key equals the one
the record holds is used as it is instead of generated again (bench.load_tables). The load key (bench.load_key) holds
the table's definition, its data profile, the rows planned and, from here, the generator version, the server image
and the data clock. A run that ends normally seals its copy (only the loaded tables, statistics and a checkpoint, a
clean stop) and that copy becomes the saved one when a table changed; a run that dies or is stopped leaves the saved
copy as it was.

The data clock: time columns are generated against one stored instant (the record's `data_clock`), not the server's
now(), and every measured statement reads that instant as now(). Two runs on the saved copy, and a table rebuilt in a
later run, see the same rows and the same time windows.

On a hosted runner (CODECOP_TESTDATA=hosted) the worker makes the copy and keeps the saved copy: it hands the CLI the
copy's volume (CODECOP_TESTDATA_VOLUME_<ENGINE>) and the saved record (CODECOP_TESTDATA_SAVED, a directory); the CLI
reuses, seals when CODECOP_TESTDATA_SEAL=1 and writes the new record into <out>/testdata/ for the worker to read.
CODECOP_TESTDATA=off (or `[testdata] enabled = false` in codecop.toml) turns it off.

What leaves the machine (the public record, `public()`): table and column names, row counts, sizes, keys (hashes),
how and when it was made. Never a row.

What each table was filled to (`fill` in the record, note_bench / note_grow): per table the rows the plan wanted at the
size it was last loaded (`target_rows`), the rows it holds (`rows`), which bench of the run and which size (`pass`,
`fraction`), why it stopped short when it did (`stopped`: a reason code from STOP_REASONS and the server's words), how
many measured statements read it, and the large-tenant growth (`large_tenant`). `not_loaded` names the tables the run's
statements read that no sandbox table held, and why. `targets` is something else: the row counts a person asked for
("Populate with more data"), empty unless asked.

Engines: PostgreSQL and ClickHouse keep a saved copy (a server's data directory on a volume). SQLite does not: its
sandbox is a file the CLI fills in-process, usually in seconds, so a copy would cost more disk and plumbing than the load
it saves; bench.json says what it filled.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1
# Bumped when the generator writes different rows for the same definition, profile and row count: every key changes,
# so a saved table made by an older generator is generated again.
GENERATOR_VERSION = "1"
KINDS = ("database", "regex_inputs")
ENGINES = ("postgres", "clickhouse")
STATES = ("building", "sealed", "stale", "blocked", "over_budget", "removing", "removed")

ENV_MODE = "CODECOP_TESTDATA"              # "" (this machine), "hosted" (a runner's worker keeps the copies), "off"
ENV_SAVED = "CODECOP_TESTDATA_SAVED"       # hosted: the directory holding the saved records the worker handed over
ENV_SEAL = "CODECOP_TESTDATA_SEAL"         # hosted: "1" to seal at the end of the scan
ENV_VOLUME = "CODECOP_TESTDATA_VOLUME_"    # + ENGINE: hosted: the copy this job works on

LABEL = "codecop.testdata"                 # saved | work
OUT_LABEL = "codecop.testdata.out"         # hash of the out dir the volume belongs to
OWNER_LABEL = "codecop.owner_pid"

# max_volumes: CodeCop test-data volumes kept on this machine across every out dir (each out dir keeps its own saved
# copy, and scans to new out dirs leave theirs behind); the oldest unattached ones past it are removed at the sweep
DEFAULTS = {"enabled": True, "max_bytes": 50 * 2**30, "max_idle_days": 30, "max_volumes": 24}
VOLUME_PREFIX = "codecop-td-"

# Sandbox attributes that hold what create_table and the load learnt about a table (engines/*), keyed by the table:
# restored for a table reused from the saved copy, whose create_table did not run in this process.
TABLE_STATE = ("full_width", "filled_columns", "granularity_plan", "time_plan", "layout_plan", "parts_plan", "uncut",
               "_checks", "_notes", "_load_notes")

PARK_FREE_BYTES = 8 * 10**9     # free disk a sandbox keeps beside another size of a table it moves aside (park)

CONTEXT: dict = {"on": False}
ATTACHED: dict[str, "Attachment"] = {}


# ---- settings and context ------------------------------------------------------------------------------------------
def settings_of(cfg: dict | None) -> dict:
    """The `[testdata]` table of codecop.toml: enabled [true], max_bytes [50 GiB], max_idle_days [30], max_volumes [24]
    (0: no cap)."""
    cfg = cfg or {}
    out = dict(DEFAULTS)
    if isinstance(cfg.get("enabled"), bool):
        out["enabled"] = cfg["enabled"]
    for k in ("max_bytes", "max_idle_days", "max_volumes"):
        try:
            if cfg.get(k) is not None:
                out[k] = max(int(cfg[k]), 0)
        except (TypeError, ValueError):
            pass
    return out


def mode() -> str:
    m = os.environ.get(ENV_MODE, "").strip().lower()
    return "off" if m in ("off", "0", "false", "no") else "hosted" if m == "hosted" else "local"


def begin(out_dir: Path, *, scan_id: str = "", commit: str = "", branch: str = "", settings: dict | None = None,
          seal: bool | None = None) -> None:
    """A scan starts: its benches may use saved test data. `seal` None: hosted, the worker's word (CODECOP_TESTDATA_SEAL);
    on this machine, yes."""
    s = settings_of(settings)
    m = mode()
    CONTEXT.clear()
    if m == "off" or not s["enabled"]:
        CONTEXT["on"] = False
        return
    if seal is None:
        seal = os.environ.get(ENV_SEAL, "") == "1" if m == "hosted" else True
    CONTEXT.update(on=True, mode=m, out_dir=Path(out_dir), dir=Path(out_dir) / "testdata", seal=bool(seal), ok=False,
                   run=os.environ.get("CODECOP_TESTDATA_RUN", ""),
                   scan={"scan_id": scan_id, "commit": commit, "branch": branch}, settings=s)


def succeeded() -> None:
    """The scan ended normally: its sandbox may be sealed (close_kept). Anything else (an error, Ctrl-C, SIGTERM) leaves
    the saved copy as it was."""
    if CONTEXT.get("on"):
        CONTEXT["ok"] = True


def end() -> None:
    CONTEXT.clear()
    CONTEXT["on"] = False
    ATTACHED.clear()


# ---- records -------------------------------------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def record_name(kind: str, engine: str = "") -> str:
    return f"{kind}-{engine}.json" if engine else f"{kind}.json"


def read_record(path: Path) -> dict | None:
    try:
        rec = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("schema") == SCHEMA else None


def write_record(path: Path, rec: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True, default=str))
    tmp.replace(path)


def out_key(out_dir: Path) -> str:
    return hashlib.sha256(str(Path(out_dir).resolve()).encode()).hexdigest()[:12]


def record_id(place: str, kind: str, engine: str) -> str:
    return "td_" + hashlib.sha256(f"{place}|{kind}|{engine}".encode()).hexdigest()[:12]


def short_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16] if key else ""


FILL_PUBLIC = ("target_rows", "pass", "fraction", "stopped", "stopped_detail", "measured", "large_tenant", "sizes")


def public_fill(f: dict | None) -> dict:
    """The fill facts of one table as they leave the machine: counts, reason codes, the server's short words."""
    f = f or {}
    return {k: f.get(k) for k in FILL_PUBLIC if f.get(k) is not None}


def public(rec: dict) -> dict:
    """What a record says outside this machine: metadata only (names, counts, sizes, key hashes, provenance)."""
    tables = []
    fill = rec.get("fill") or {}
    for name, t in sorted((rec.get("tables") or {}).items()):
        tables.append({"name": name, "rows": int(t.get("rows") or 0), "bytes": int(t.get("bytes") or 0),
                       "key": short_key(t.get("key") or ""), "reused": bool(t.get("reused")),
                       **public_fill(fill.get(name)), "target_rows": t.get("target_rows") or (fill.get(name) or {}).get("target_rows")})
    for key, p in sorted((rec.get("parked") or {}).items(), key=lambda kv: (kv[1].get("name", ""), kv[1].get("rows", 0))):
        # another size of a table the same scans load (the baseline pass and the proof use different row counts)
        tables.append({"name": p.get("name", ""), "rows": int(p.get("rows") or 0), "bytes": int(p.get("bytes") or 0),
                       "key": short_key(key), "target_rows": _planned(p.get("entry") or {}) or None, "reused": bool(p.get("reused")),
                       "other_size": True})
    held = {t["name"] for t in tables}
    for name, f in sorted(fill.items()):
        if name not in held:
            # filled in this run, not in the saved copy (not sealed, or not kept)
            tables.append({"name": name, "rows": int(f.get("rows") or 0), "bytes": int(f.get("bytes") or 0), "key": "",
                           "reused": False, "kept": False, **public_fill(f)})
    keep = ("id", "kind", "engine", "engine_version", "server_version", "image", "image_digest", "generator_version",
            "data_clock", "location", "place", "state", "state_reason", "created", "sealed_at", "last_used_at", "uses",
            "size_bytes", "items", "targets", "last_run")
    out = {k: rec.get(k) for k in keep}
    out["tables"] = tables
    out["not_loaded"] = [{"name": n, **{k: v for k, v in (x or {}).items() if k in ("reason", "detail", "statements")}}
                         for n, x in sorted((rec.get("not_loaded") or {}).items())]
    out["items"] = int(rec.get("items") or 0)
    out["targets"] = rec.get("targets") or {"tables": {}, "scale": None}
    return out


def records(out_dir: Path) -> list[dict]:
    """Every record under <out>/testdata (an engine's out dir of a multi-engine scan keeps its own)."""
    found = []
    for base in [Path(out_dir)] + sorted(p for p in Path(out_dir).iterdir() if p.is_dir()) if Path(out_dir).is_dir() else []:
        d = base / "testdata"
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            rec = read_record(p)
            if rec:
                found.append({**rec, "_path": str(p)})
    return found


# ---- the container runtime -----------------------------------------------------------------------------------------
def _rt(runtime: str, *args: str, timeout: float = 600, input: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([runtime, *args], capture_output=True, text=True, timeout=timeout, input=input)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([runtime, *args], 124, "", "timeout")
    except OSError as e:
        return subprocess.CompletedProcess([runtime, *args], 127, "", str(e))


def _run_once(runtime: str, *args: str, timeout: float = 600) -> subprocess.CompletedProcess:
    """`<runtime> run --rm <args>`: a throwaway container's exit code and output. In a hosted job the job's Docker filter
    does not pass `attach` (what `run` without -d streams through), so there it is run detached, waited for, its
    output read with `logs`, then removed."""
    from .engines.base import sandbox_network
    if not sandbox_network():
        return _rt(runtime, "run", "--rm", *args, timeout=timeout)
    began = time.monotonic()
    started = _rt(runtime, "run", "-d", *args, timeout=timeout)
    cid = started.stdout.strip().splitlines()[-1] if started.returncode == 0 and started.stdout.strip() else ""
    if not cid:
        return started
    try:
        waited = _rt(runtime, "wait", cid, timeout=max(1.0, timeout - (time.monotonic() - began)))
        logs = _rt(runtime, "logs", cid, timeout=120)
        code = int(waited.stdout.strip() or 1) if waited.returncode == 0 else waited.returncode
        return subprocess.CompletedProcess([runtime, "run", *args], code, logs.stdout, logs.stderr or waited.stderr)
    finally:
        _rt(runtime, "rm", "-f", cid, timeout=120)


def image_digest(runtime: str, image: str) -> str:
    """The image's content id: a tag such as postgres:17 moves, the id does not."""
    got = _rt(runtime, "image", "inspect", "--format", "{{.Id}}", image, timeout=60).stdout.strip()
    return got.splitlines()[0] if got else ""


def volume_exists(runtime: str, name: str) -> bool:
    return bool(name) and _rt(runtime, "volume", "inspect", name, timeout=60).returncode == 0


def volume_bytes(runtime: str, name: str, image: str) -> int:
    """Bytes the volume's files take (du), read in a throwaway container of the sandbox image."""
    proc = _run_once(runtime, "--network", "none", "-v", f"{name}:/v:ro", "--entrypoint", "du", image, "-sk", "/v",
               timeout=600)
    m = re.match(r"(\d+)", proc.stdout.strip())
    return int(m.group(1)) * 1024 if m else 0


def copy_volume(runtime: str, src: str, dst: str, image: str) -> tuple[bool, float, str]:
    """Copy every file of `src` into `dst` (cp -a, owners and modes kept) in a throwaway container of the sandbox
    image, with no network. (ok, seconds, error)."""
    began = time.monotonic()
    proc = _run_once(runtime, "--network", "none", "--user", "0:0", "-v", f"{src}:/from:ro", "-v", f"{dst}:/to",
               "--entrypoint", "cp", image, "-a", "/from/.", "/to/", timeout=7200)
    return proc.returncode == 0, round(time.monotonic() - began, 2), (proc.stderr or "").strip()[:300]


def wipe_volume(runtime: str, name: str, image: str) -> bool:
    """Empty a volume (a hosted copy of a saved database this run cannot use: another server version or generator)."""
    proc = _run_once(runtime, "--network", "none", "--user", "0:0", "-v", f"{name}:/v", "--entrypoint", "find",
               image, "/v", "-mindepth", "1", "-delete", timeout=1800)
    return proc.returncode == 0


def create_volume(runtime: str, name: str, labels: dict[str, str]) -> bool:
    args = ["volume", "create"]
    for k, v in labels.items():
        args += ["--label", f"{k}={v}"]
    return _rt(runtime, *args, name, timeout=120).returncode == 0


def remove_volume(runtime: str, name: str) -> bool:
    return bool(name) and _rt(runtime, "volume", "rm", "-f", name, timeout=300).returncode == 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_local(runtime: str, out_dir: Path | None = None, settings: dict | None = None, log=lambda msg: None) -> dict:
    """This machine: remove working copies of runs that are gone (their process ended without removing them), saved
    copies no record names, and saved copies idle past `max_idle_days` or over `max_bytes`; then, across every out dir,
    the oldest test-data volumes past `max_volumes` that no container uses (never a live run's working copy, never this
    out dir's saved copy). Only volumes carrying CodeCop's test-data label and name are ever touched. Returns {work,
    orphans, idle, over_budget, over_count} counts."""
    s = settings_of(settings)
    out = {"work": 0, "orphans": 0, "idle": 0, "over_budget": 0, "over_count": 0}
    listing = _rt(runtime, "volume", "ls", "--filter", f"label={LABEL}", "--format", "{{.Name}}", timeout=60).stdout.split()
    named: set[str] = set()
    recs: list[tuple[Path, dict]] = []
    if out_dir is not None:
        for rec in records(out_dir):
            p = Path(rec.get("_path") or "")
            named.add(rec.get("volume") or "")
            recs.append((p, rec))
    key = out_key(out_dir) if out_dir is not None else ""
    kept: list[tuple[str, str, dict]] = []      # (created, name, labels) of the volumes still there
    for vol in listing:
        info = _rt(runtime, "volume", "inspect", "--format", "{{json .Labels}}|{{.CreatedAt}}", vol, timeout=60).stdout
        info, _, created = (info or "").strip().partition("|")
        try:
            labels = json.loads(info or "{}") or {}
        except ValueError:
            labels = {}
        kept.append((created, vol, labels))
        if labels.get(LABEL) == "work" and key and labels.get(OUT_LABEL) == key:
            # a working copy of a run of this out dir whose process is gone (one that became the saved copy is named)
            pid = labels.get(OWNER_LABEL, "")
            if pid.isdigit() and not _alive(int(pid)) and vol not in named:
                if remove_volume(runtime, vol):
                    out["work"] += 1
                    kept.pop()
    for path, rec in recs:
        if rec.get("kind") != "database" or rec.get("state") != "sealed" or not rec.get("volume"):
            continue
        why = ""
        last = rec.get("last_used_at") or rec.get("sealed_at") or ""
        try:
            idle = (datetime.now(timezone.utc) - datetime.fromisoformat(last.replace("Z", "+00:00"))).days if last else 0
        except ValueError:
            idle = 0
        if s["max_idle_days"] and idle > s["max_idle_days"]:
            why = "idle"
        elif s["max_bytes"] and int(rec.get("size_bytes") or 0) > s["max_bytes"]:
            why = "over_budget"
        if why:
            remove_volume(runtime, rec["volume"])
            rec.update(state="removed" if why == "idle" else "over_budget", volume="",
                       state_reason=f"removed: idle {idle} days" if why == "idle" else
                       f"removed: {int(rec.get('size_bytes') or 0):,} bytes is over the budget of {s['max_bytes']:,}")
            if path.name:
                write_record(path, {k: v for k, v in rec.items() if k != "_path"})
            out[why] += 1
            log(f"saved test data {rec.get('id')}: {rec['state_reason']}")
            kept = [k for k in kept if k[1] != rec["volume"]] if rec.get("volume") else kept
    out["over_count"] = _cap_volumes(runtime, kept, named, int(s["max_volumes"]), log)
    return out


def _cap_volumes(runtime: str, kept: list[tuple[str, str, dict]], named: set[str], cap: int, log) -> int:
    """Remove the oldest test-data volumes past `cap` (all out dirs) that no container uses. A working copy whose run is
    alive and this out dir's saved copies are never removed; they still count."""
    if cap <= 0 or len(kept) <= cap:
        return 0
    gone = 0
    for created, vol, labels in sorted(kept):
        if len(kept) - gone <= cap:
            break
        pid = labels.get(OWNER_LABEL, "")
        if not vol.startswith(VOLUME_PREFIX) or vol in named or (labels.get(LABEL) == "work" and pid.isdigit() and _alive(int(pid))):
            continue
        used = _rt(runtime, "ps", "-a", "--filter", f"volume={vol}", "--format", "{{.ID}}", timeout=60)
        if used.returncode != 0 or used.stdout.strip():
            continue
        if remove_volume(runtime, vol):
            gone += 1
    if gone:
        log(f"saved test data: {gone} older volume(s) removed, over the cap of {cap} (testdata.max_volumes)")
    return gone


# ---- one engine's database in this run -----------------------------------------------------------------------------
class Attachment:
    """The saved copy a run's sandbox of one engine works from: the working volume, the record it was copied from."""

    def __init__(self, engine: str, version: str, runtime: str, image: str):
        self.engine, self.version, self.runtime, self.image = engine, version, runtime, image
        self.digest = ""
        self.volume = ""            # the working copy the sandbox mounts
        self.saved: dict | None = None      # the record it was copied from, when usable
        self.why_not = ""           # why the saved copy was not used
        self.clock = ""
        self.copy = {"bytes": 0, "s": 0.0}
        self.state: dict[str, dict] = {}    # table -> its sandbox state (TABLE_STATE) as saved
        self.targets: dict = {"tables": {}, "scale": None}
        self.reused: set[str] = set()
        self.path: Path | None = None
        self.sealed = False
        # Other sizes of a table (the baseline pass and the proof load the same table with different rows): a version
        # the run moves aside is kept under another name instead of dropped, and moved back when a later load wants
        # its key. key -> {name, park, entry, rows, bytes, state, renames}
        self.parked: dict[str, dict] = {}
        self.used: set[str] = set()         # keys this run loaded or used: the ones a seal keeps
        self.fill: dict[str, dict] = {}     # table -> what this run filled it to (note_bench, note_grow)
        self.not_loaded: dict[str, dict] = {}   # table a measured statement reads that no sandbox table held -> why
        self.passes = 0                     # benches of this run on this sandbox
        self.load_s = 0.0                   # seconds this run spent loading tables (reused ones cost none)

    # -- the load key and the row targets
    def key_extra(self) -> list:
        return [GENERATOR_VERSION, self.digest, self.clock]

    def target(self, name: str, wanted: int) -> int:
        t = (self.targets.get("tables") or {}).get(name)
        if isinstance(t, int) and t > 0:
            return t
        scale = self.targets.get("scale")
        if isinstance(scale, (int, float)) and scale > 0:
            return max(int(wanted * float(scale)), 1)
        return wanted


def _clock_now() -> str:
    """A new data clock: now, to the minute (CODECOP_TESTDATA_CLOCK sets it, to build the same data again)."""
    given = os.environ.get("CODECOP_TESTDATA_CLOCK", "").strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", given):
        return given
    t = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def attach(engine_name: str, version: str, runtime: str, log=lambda msg: None) -> Attachment | None:
    """Before a scan's sandbox of this engine starts: the volume it should use (a copy of the saved one when it can be
    used, else empty) and the record. None: start as before (off, not a scan, an engine without saved data, a second
    sandbox of the same engine)."""
    if not CONTEXT.get("on") or engine_name not in ENGINES or engine_name in ATTACHED:
        return None
    from . import engines
    from .engines import base
    image = engines.get(engine_name).image_for(version)
    att = Attachment(engine_name, version, runtime, image)
    att.digest = image_digest(runtime, image)
    att.path = CONTEXT["dir"] / record_name("database", engine_name)
    m = CONTEXT["mode"]
    previous = read_record(att.path) if m == "local" else None
    saved = previous
    if m == "hosted":
        given = os.environ.get(ENV_VOLUME + engine_name.upper(), "").strip()
        if not given:
            return None
        own = CONTEXT["out_dir"].name
        if own != engine_name and own in engines.supported():
            # another engine's process of a multi-engine scan (a SQLite run whose transaction check starts PostgreSQL):
            # the job's copy belongs to that engine's own process, which runs at the same time; two servers must never
            # open one data directory. This sandbox starts on a volume of its own, as without saved data.
            log(f"[dim]saved test data for {engine_name}: not used by the {own} run (the {engine_name} run of this scan uses it)[/dim]")
            return None
        saved = read_record(Path(os.environ.get(ENV_SAVED, "") or "/nonexistent") / record_name("database", engine_name))
        att.volume = given
    att.targets = dict((saved or {}).get("targets") or {"tables": {}, "scale": None})
    usable = bool(saved) and saved.get("state") == "sealed"
    if usable and saved.get("generator_version") != GENERATOR_VERSION:
        usable, att.why_not = False, f"made by generator {saved.get('generator_version')}, this one is {GENERATOR_VERSION}"
    elif usable and saved.get("engine_version") != version:
        usable, att.why_not = False, f"made on {engine_name} {saved.get('engine_version')}, this run uses {version}"
    elif usable and att.digest and saved.get("image_digest") and saved["image_digest"] != att.digest:
        usable, att.why_not = False, "the server image changed"
    if m == "local":
        sweep_local(runtime, CONTEXT["out_dir"], CONTEXT["settings"], log)
        previous = read_record(att.path)        # the sweep may have removed it
        usable = usable and bool(previous) and previous.get("state") == "sealed" and volume_exists(runtime, previous.get("volume", ""))
        if saved and not usable and not att.why_not and saved.get("state") == "sealed":
            att.why_not = "its volume is gone"
        att.volume = f"codecop-td-{out_key(CONTEXT['out_dir'])}-{engine_name}-{uuid.uuid4().hex[:8]}"
        if not create_volume(runtime, att.volume, {LABEL: "work", OUT_LABEL: out_key(CONTEXT["out_dir"]),
                                                   OWNER_LABEL: str(os.getpid())}):
            return None
        if usable:
            ok, secs, err = copy_volume(runtime, previous["volume"], att.volume, image)
            if ok:
                att.copy = {"bytes": int(previous.get("size_bytes") or 0), "s": secs}
            else:
                usable, att.why_not = False, f"the copy failed: {err}"
                wipe_volume(runtime, att.volume, image)
    elif m == "hosted":
        copied = (saved or {}).get("copied") or {}
        if usable and copied.get("ok") is False:
            usable, att.why_not = False, "the worker could not copy it"
        elif engine_name in CONTEXT.get("used", ()):
            # an earlier sandbox of this scan already worked on the job's copy: start this one from empty
            usable, att.why_not = False, "an earlier sandbox of this scan used the copy"
            wipe_volume(runtime, att.volume, image)
        if usable:
            att.copy = {"bytes": int(copied.get("bytes") or 0), "s": float(copied.get("s") or 0)}
        elif saved and saved.get("state") == "sealed":
            wipe_volume(runtime, att.volume, image)     # a copy this run cannot use: start empty
    if usable:
        att.saved = saved
        att.clock = str(saved.get("data_clock") or "") or _clock_now()
        att.state = {k: v for k, v in (saved.get("table_state") or {}).items() if isinstance(v, dict)}
        log(f"saved test data for {engine_name}: {len(saved.get('tables') or {}) + len(saved.get('parked') or {})} table(s) on a copy of the saved database "
            f"({att.copy['bytes'] / 1e6:,.0f} MB copied in {att.copy['s']:.1f}s)")
    else:
        att.clock = _clock_now()
        if att.why_not:
            log(f"saved test data for {engine_name} not used: {att.why_not}; loading from empty")
    base.GIVEN_VOLUME["volume"] = att.volume
    ATTACHED[engine_name] = att
    return att


def started(sb, att: Attachment) -> None:
    """The sandbox is up on the attachment's volume: the data clock, and the tables the saved copy holds by key."""
    sb.testdata = att
    sb.data_clock = att.clock
    if att.saved:
        cache = {}
        for name, t in (att.saved.get("tables") or {}).items():
            if t.get("key") and isinstance(t.get("entry"), dict):
                cache[name] = (t["key"], t["entry"])
        sb.loaded = cache
        att.parked = {k: v for k, v in (att.saved.get("parked") or {}).items() if isinstance(v, dict) and v.get("park")}
        settings = (att.saved.get("global_state") or {}).get("session_settings")
        if isinstance(settings, dict) and isinstance(getattr(sb, "session_settings", None), dict):
            sb.session_settings.update(settings)


def of(sb) -> Attachment | None:
    att = getattr(sb, "testdata", None)
    return att if isinstance(att, Attachment) else None


def key_extra(sb) -> list:
    att = of(sb)
    return att.key_extra() if att else []


def target_rows(sb, name: str, wanted: int) -> int:
    att = of(sb)
    return att.target(name, wanted) if att else wanted


# ---- what each table was filled to ---------------------------------------------------------------------------------
# Why a table holds fewer rows than planned, or none: a code for the console, the server's own words beside it.
STOP_REASONS = {
    "duplicate_key": "a unique key rejected generated rows",
    "value_not_accepted": "the server refused a generated value",
    "depends_on_table": "it follows a table that stayed small or was not built",
    "took_too_long": "the load or the growth went past its time limit",
    "disk": "the sandbox's free disk held fewer rows",
    "memory": "the server's memory held fewer rows",
    "byte_cap": "the table's byte cap held fewer rows",
    "no_profile": "no data profile describes it",
    "no_rows": "the load produced no rows",
    "sandbox_stopped": "the sandbox server stopped during the load",
    "fewer_rows": "fewer rows than planned, cause not named by the server",
    "load_failed": "the load failed",
    "no_definition": "no table definition was found for it, so the sandbox has no such table",
    "not_built": "its load failed in every bench of the run",
    "not_needed": "no measured statement reads it",
}
SHORT_SHARE = 0.98          # rows under this share of the plan: stopped short
MAX_SIZES = 8               # sizes kept per table in the record (one per bench and scale)


def _planned(entry: dict) -> int:
    """The rows the plan wanted for a load entry (bench.load_tables): before the disk, memory or a unique key cut them."""
    for k in ("planned_rows", "reduced_from"):
        if entry.get(k):
            return int(entry[k])
    ms = entry.get("memory_scaled") or {}
    return int(ms.get("rows_planned") or entry.get("target_rows") or 0)


def reason_of_error(text: str) -> str:
    """A reason code from the server's or the load's words."""
    t = (text or "").lower()
    if re.search(r"duplicate key|unique constraint|unique key|violates unique|duplicate entry", t):
        return "duplicate_key"
    if re.search(r"timeout|timed out|did not finish|time limit|too long|canceling statement", t):
        return "took_too_long"
    if "no data profile" in t:
        return "no_profile"
    if "produced no rows" in t:
        return "no_rows"
    if "sandbox server stopped" in t:
        return "sandbox_stopped"
    if re.search(r"foreign key|could not be built|holds no rows to follow", t):
        return "depends_on_table"
    if re.search(r"invalid input|out of range|cannot parse|cannot_parse|violates check|value too long|type_mismatch|"
                 r"invalid value|not accepted|bad value|incorrect|cannot convert|overflow", t):
        return "value_not_accepted"
    return "load_failed"


def stop_of(entry: dict) -> tuple[str, str]:
    """(reason code, detail) when a loaded table holds fewer rows than planned or none; ("", "") when it is full."""
    if not entry.get("ok"):
        err = str(entry.get("error") or "not built")
        return reason_of_error(err), " ".join(err.split())[:200]
    planned, rows = _planned(entry), int(entry.get("rows") or 0)
    if not planned or rows >= planned * SHORT_SHARE:
        return "", ""
    if entry.get("rows_lost"):
        return "duplicate_key", f"{int(entry['rows_lost']):,} generated rows were dropped by a unique key"
    if entry.get("memory_scaled"):
        return "memory", str((entry["memory_scaled"] or {}).get("basis") or "")[:200]
    if entry.get("reduced_from") or entry.get("disk_share"):
        return "disk", "the free disk was shared between the tables of the load"
    if entry.get("byte_capped"):
        return "byte_cap", ""
    weak = [r for r in entry.get("relations") or [] if not r.get("enforced")]
    if weak:
        return "depends_on_table", str(weak[0].get("reason") or "")[:200]
    return "fewer_rows", f"{rows:,} of {planned:,}"


def _bare_name(name: str) -> str:
    return _norm(name).split(".")[-1]


def note_bench(sb, rank: dict, result: dict) -> None:
    """After a bench of the run on this sandbox: what each table was filled to at each size, why one stopped short,
    how many measured statements read it, and the tables its statements read that were never loaded (and why). Kept in
    the attachment for the record finish() writes; never changes a measurement."""
    att = of(sb)
    if att is None:
        return
    try:
        att.passes += 1
        tables_of = {c.get("finding"): [_bare_name(t) for t in c.get("tables") or []] for c in rank.get("candidates") or []}
        defined = {_bare_name(d.get("name") or ""): d.get("name") for d in rank.get("table_definitions") or []}
        seen: dict[str, dict] = {}
        for sc in result.get("scales") or []:
            fraction = sc.get("fraction")
            for t in sc.get("tables") or []:
                name = t.get("name") or ""
                if not name:
                    continue
                f = att.fill.setdefault(name, {"measured_findings": []})
                code, detail = stop_of(t)
                size = {"pass": att.passes, "fraction": fraction, "target_rows": _planned(t) or None,
                        "rows": int(t.get("rows") or 0) if t.get("ok") else 0, **({"stopped": code} if code else {})}
                if not t.get("reused_from_earlier_run"):
                    att.load_s += float(t.get("load_s") or 0)
                f["sizes"] = ([s for s in f.get("sizes") or [] if (s.get("pass"), s.get("fraction")) != (att.passes, fraction)]
                              + [size])[-MAX_SIZES:]
                if t.get("ok") or not f.get("ok"):
                    # the last size this table was loaded at, or why it never was
                    f.update(target_rows=size["target_rows"], rows=size["rows"], ok=bool(t.get("ok")), fraction=fraction,
                             bytes=int(t.get("bytes_on_disk") or 0), stopped=code or None, stopped_detail=detail or None,
                             **{"pass": att.passes})
                seen[_bare_name(name)] = f
            for rec in sc.get("findings") or []:
                if not (rec.get("baseline") or {}).get("ok"):
                    continue
                for bare in tables_of.get(rec.get("finding")) or []:
                    f = seen.get(bare)
                    if f is not None and rec.get("finding") not in f["measured_findings"]:
                        f["measured_findings"].append(rec.get("finding"))
        for f in att.fill.values():
            f["measured"] = len(f.get("measured_findings") or [])
        # tables a statement of this bench reads that no load entry held: why each was not filled
        loaded_ok = {_bare_name(n) for n, f in att.fill.items() if f.get("ok")}
        failed = {_bare_name(n): f for n, f in att.fill.items() if not f.get("ok")}
        reads: dict[str, int] = {}
        for c in rank.get("candidates") or []:
            for bare in set(tables_of.get(c.get("finding")) or []):
                reads[bare] = reads.get(bare, 0) + 1
        for bare, n in reads.items():
            if bare in loaded_ok:
                att.not_loaded.pop(bare, None)
                continue
            if bare in failed:
                why = {"reason": "not_built", "detail": f"{failed[bare].get('stopped') or 'load_failed'}: "
                                                         f"{failed[bare].get('stopped_detail') or ''}"[:200]}
            elif bare not in defined:
                why = {"reason": "no_definition", "detail": STOP_REASONS["no_definition"]}
            else:
                why = {"reason": "not_needed", "detail": "defined, but no load group of this bench loaded it"}
            att.not_loaded[bare] = {**why, "statements": n}
    except Exception:       # noqa: BLE001 - the facts are a record's detail; a measurement never depends on them
        pass


def note_grow(sb, table: str, target: int, reached: int, why: str = "", kind: str = "large_tenant") -> None:
    """A table grown in place past its load (the large tenant's rows, tenantcurve.py): the size asked, the rows it
    reached and why it stopped there. The growth is put back after the stage; the record says how far it went."""
    att = of(sb)
    if att is None:
        return
    f = att.fill.setdefault(table, {"measured_findings": []})
    code = reason_of_error(why) if why and not why.startswith("fewer_rows") else ("fewer_rows" if why else "")
    if why.startswith("grow_failed") or why.startswith("prepare_failed"):
        code = reason_of_error(why.split(":", 1)[-1])
    elif why.startswith("disk"):
        code = "disk"
    f[kind] = {"target_rows": int(target or 0), "rows": int(reached or 0), **({"stopped": code, "detail": " ".join(why.split())[:200]}
                                                                              if why else {})}


def adopt(sb, name: str, definition: dict) -> None:
    """A table used as the saved copy holds it: what create_table would have registered in this process."""
    att = of(sb)
    if att is None:
        return
    att.reused.add(name)
    if hasattr(sb, "_register"):
        try:
            sb._register(definition)
        except Exception:       # noqa: BLE001 - the name map then falls back to the name as written
            pass
    for attr, value in (att.state.get(name) or {}).items():
        holder = getattr(sb, attr, None)
        if isinstance(holder, dict) and name not in holder:
            holder[name] = set(value) if attr == "filled_columns" else value


def at_clock(sb, statements: list[str]) -> list[str]:
    """The generating statements with now() read as the data clock (the frozen-clock rewrite of the engine)."""
    clock = getattr(sb, "data_clock", "") or ""
    if not clock or not hasattr(sb, "frozen"):
        return statements
    saved = getattr(sb, "clock", None)
    sb.clock = engine_clock(sb, clock)
    try:
        return [sb.frozen(s) for s in statements]
    finally:
        sb.clock = saved


def engine_clock(sb, clock: str) -> str:
    """The data clock as the engine's frozen clock is written: ClickHouse 'YYYY-MM-DD HH:MM:SS.ffffff' (UTC),
    PostgreSQL 'YYYY-MM-DD HH:MM:SS+00'."""
    if getattr(sb, "engine", "") == "clickhouse" or type(sb).__name__.startswith("ClickHouse"):
        return f"{clock}.000000"
    return f"{clock}+00"


# ---- other sizes of a table: moved aside, moved back ---------------------------------------------------------------
def _park_name(real: str, key: str) -> str:
    base = real.split(".")[-1]
    return f"{base[:40]}__cc{key[:10]}"


def _pg_rename(sb, real: str, new_rel: str) -> dict[str, str]:
    """PostgreSQL: rename a table and its indexes (index names are per schema: the next build of the table reuses them)
    and its partitions. Returns {new index name: old index name} for the way back."""
    renames: dict[str, str] = {}
    rel = quoted(real)
    schema = real.split(".")[0] if "." in real else ""
    children = [r["c"] for r in sb.rows(f"SELECT inhrelid::regclass::text AS c FROM pg_inherits WHERE inhparent = '{rel}'::regclass")]
    for c in children:
        cname = c.replace('"', "").split(".")[-1]
        renames.update(_pg_rename(sb, (schema + "." if schema else "") + cname, f"{cname[:40]}__cc{new_rel[-10:]}"))
    for r in sb.rows(f"SELECT i.indexrelid::regclass::text AS i FROM pg_index i WHERE i.indrelid = '{rel}'::regclass"):
        old = r["i"].replace('"', "").split(".")[-1]
        new = "cc" + hashlib.sha256(f"{old}|{new_rel}".encode()).hexdigest()[:24]
        sb._psql(f"ALTER INDEX {(quoted(schema) + '.') if schema else ''}{quoted(old)} RENAME TO {quoted(new)};")
        renames[new] = old
    sb._psql(f"ALTER TABLE {rel} RENAME TO {quoted(new_rel)};")
    return renames


def _pg_rename_back(sb, park_real: str, real: str, renames: dict[str, str]) -> None:
    schema = real.split(".")[0] if "." in real else ""
    pre = (quoted(schema) + ".") if schema else ""
    sb._psql(f"ALTER TABLE {quoted(park_real)} RENAME TO {quoted(real.split('.')[-1])};")
    children = [r["c"] for r in sb.rows(f"SELECT inhrelid::regclass::text AS c FROM pg_inherits WHERE inhparent = '{quoted(real)}'::regclass")]
    suffix = f"__cc{park_real.split('.')[-1][-10:]}"
    for c in children:
        cname = c.replace('"', "").split(".")[-1]
        if cname.endswith(suffix):
            sb._psql(f"ALTER TABLE {pre}{quoted(cname)} RENAME TO {quoted(cname[:-len(suffix)])};")
    for new, old in renames.items():
        sb._psql(f"ALTER INDEX IF EXISTS {pre}{quoted(new)} RENAME TO {quoted(old)};")


def quoted(name: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))


def park(sb, name: str, cache: dict) -> None:
    """Before a table is built again with another key: move the version the sandbox holds aside (renamed), so a later
    load that wants its key, in this run or the next, moves it back instead of generating it again."""
    att = of(sb)
    held = cache.get(name) if isinstance(cache, dict) else None
    if att is None or not held or not (held[1] or {}).get("ok") or held[0] in att.parked:
        return
    key, entry = held[0], held[1]
    try:
        # only with room to spare: the load that follows is sized to the free disk, and a kept version must not shrink it
        if sb.free_bytes() < 4 * int(entry.get("bytes_on_disk") or 0) + PARK_FREE_BYTES:
            return
    except Exception:       # noqa: BLE001
        return
    try:
        if att.engine == "postgres":
            real = sb._name(name)
            park_rel = _park_name(real, key)
            renames = _pg_rename(sb, real, park_rel)
            park_real = (real.split(".")[0] + "." if "." in real else "") + park_rel
        else:
            from .engines.clickhouse import quote_table
            park_real = (name.split(".")[0] + "." if "." in name else "") + _park_name(name, key)
            sb.execute(f"RENAME TABLE {quote_table(name)} TO {quote_table(park_real)}")
            renames = {}
            sample = (getattr(sb, "full_width", None) or {}).pop(name, None)
            if sample:
                sb.execute(f"RENAME TABLE {quote_table(sample)} TO {quote_table(park_real + '__full')}")
                renames["sample"] = sample
            (getattr(sb, "filled_columns", None) or {}).pop(name, None)
    except Exception:       # noqa: BLE001 - not moved aside: create_table drops it, as before
        return
    att.parked[key] = {"name": name, "park": park_real, "entry": entry, "rows": int(entry.get("rows") or 0),
                       "bytes": int(entry.get("bytes_on_disk") or 0), "state": _state_of(sb, name), "renames": renames,
                       "this_run": True}
    cache.pop(name, None)


def preserve(sb, name: str, cache: dict) -> bool:
    """PostgreSQL: a step is about to change the rows of a loaded table in place (advisor_bench.touch rewrites pages).
    The table as loaded is moved aside, unchanged, and a copy of it (same rows, same order, same indexes) takes its name
    for the step to change; the moved-aside version is kept by the seal and comes back for a later load of its key."""
    att = of(sb)
    held = cache.get(name) if isinstance(cache, dict) else None
    if att is None or att.engine != "postgres" or not held or not (held[1] or {}).get("ok") or held[0] in att.parked:
        return False
    key, entry = held[0], held[1]
    try:
        if sb.free_bytes() < 4 * int(entry.get("bytes_on_disk") or 0) + PARK_FREE_BYTES:
            return False
        real = sb._name(name)
        kind = sb.rows(f"SELECT relkind::text AS k FROM pg_class WHERE oid = '{quoted(real)}'::regclass")
        if not kind or kind[0]["k"] != "r":
            return False
        park_rel = _park_name(real, key)
        park_real = (real.split(".")[0] + "." if "." in real else "") + park_rel
        renames = _pg_rename(sb, real, park_rel)
        cols = [r["n"] for r in sb.rows(f"SELECT attname AS n FROM pg_attribute WHERE attrelid = '{quoted(park_real)}'::regclass "
                                        "AND attnum > 0 AND NOT attisdropped AND attgenerated = '' ORDER BY attnum")]
        names = ", ".join(quoted(c) for c in cols)
        sb._psql(f"CREATE TABLE {quoted(real)} (LIKE {quoted(park_real)} INCLUDING ALL);")
        sb._psql(f"INSERT INTO {quoted(real)} ({names}) OVERRIDING SYSTEM VALUE SELECT {names} FROM {quoted(park_real)};")
        sb._psql(f"VACUUM ANALYZE {quoted(real)};")
    except Exception:       # noqa: BLE001 - not kept: the step changes the loaded table, as before
        return False
    att.parked[key] = {"name": name, "park": park_real, "entry": entry, "rows": int(entry.get("rows") or 0),
                       "bytes": int(entry.get("bytes_on_disk") or 0), "state": _state_of(sb, name), "renames": renames,
                       "this_run": True}
    return True


def swap_in(sb, name: str, key: str, cache: dict, definition: dict | None = None) -> bool:
    """A load wants `key` for this table and a version with that key is parked: the current one is moved aside and the
    parked one moved back. True when the table now holds `key`."""
    att = of(sb)
    if att is None or not isinstance(cache, dict):
        return False
    got = att.parked.get(key)
    if not got or got.get("name") != name:
        return False
    park(sb, name, cache)
    if cache.get(name):         # the current version could not be moved aside: leave things as they are
        return False
    try:
        if att.engine == "postgres":
            real = sb._register(definition) if definition and hasattr(sb, "_register") else sb._name(name)
            sb._psql(f"DROP TABLE IF EXISTS {quoted(real)} CASCADE;")     # a failed build of this name, if any
            _pg_rename_back(sb, got["park"], real, got.get("renames") or {})
        else:
            from .engines.clickhouse import quote_table
            sb.execute(f"DROP TABLE IF EXISTS {quote_table(name)} SYNC")
            sb.execute(f"RENAME TABLE {quote_table(got['park'])} TO {quote_table(name)}")
            sample = (got.get("renames") or {}).get("sample")
            if sample:
                sb.execute(f"RENAME TABLE {quote_table(got['park'] + '__full')} TO {quote_table(sample)}")
    except Exception:       # noqa: BLE001 - not moved back: built again as before
        return False
    att.parked.pop(key, None)
    for attr in TABLE_STATE:
        holder = getattr(sb, attr, None)
        if isinstance(holder, dict):
            holder.pop(name, None)
    att.state[name] = got.get("state") or {}
    cache[name] = (key, got["entry"])
    return True


def _drop_parked(sb, att: Attachment, p: dict) -> None:
    try:
        if att.engine == "postgres":
            sb._psql(f"DROP TABLE IF EXISTS {quoted(p['park'])} CASCADE;")
        else:
            from .engines.clickhouse import quote_table
            sb.execute(f"DROP TABLE IF EXISTS {quote_table(p['park'])} SYNC")
            sb.execute(f"DROP TABLE IF EXISTS {quote_table(p['park'] + '__full')} SYNC")
    except Exception:       # noqa: BLE001
        pass


def _state_of(sb, name: str) -> dict:
    out = {}
    for attr in TABLE_STATE:
        holder = getattr(sb, attr, None)
        if isinstance(holder, dict) and name in holder:
            v = holder[name]
            out[attr] = sorted(v) if isinstance(v, (set, frozenset)) else v
    return out


def _norm(name: str) -> str:
    n = name.replace('"', "").replace("`", "").lower()
    return n[len("public."):] if n.startswith("public.") else n


def _drop_others(sb, att: Attachment, keep: set[str]) -> list[str]:
    """Drop every table the saved copy should not hold: left by a variant, a scale reload or a fit round."""
    kept = {_norm(n) for n in keep}
    dropped = []
    if att.engine == "postgres":
        rows = sb.rows("SELECT n.nspname AS sch, c.relname AS rel FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                       "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'")
        for r in rows:
            full = f"{r['sch']}.{r['rel']}"
            n = _norm(full)
            if n in kept or any(n.startswith(k + "_") for k in kept):
                continue
            try:
                sb._psql(f'DROP TABLE IF EXISTS "{r["sch"]}"."{r["rel"]}" CASCADE;')
                dropped.append(full)
            except Exception:       # noqa: BLE001
                pass
    elif att.engine == "clickhouse":
        rows = sb.rows("SELECT database AS d, name AS t FROM system.tables WHERE database NOT IN ('system', 'INFORMATION_SCHEMA', "
                       "'information_schema') AND NOT is_temporary")
        for r in rows:
            full = f"{r['d']}.{r['t']}"
            n = _norm(full if r["d"] != "default" else r["t"])
            if n in kept or _norm(full) in kept or any(n.startswith(k + "_") for k in kept):
                continue
            try:
                sb.execute(f"DROP TABLE IF EXISTS `{r['d']}`.`{r['t']}` SYNC")
                dropped.append(full)
            except Exception:       # noqa: BLE001
                pass
    return dropped


def _clean(sb, att: Attachment) -> None:
    if att.engine == "postgres":
        sb._psql("VACUUM ANALYZE;", timeout=7200)
        sb._psql("CHECKPOINT;", timeout=3600)
        try:
            # the log the loads left behind is most of a small saved copy: recycled down to a few segments (the setting in
            # the data directory is overridden by the sandbox's own -c max_wal_size on the next start)
            sb._psql("ALTER SYSTEM SET min_wal_size = '32MB';")
            sb._psql("ALTER SYSTEM SET max_wal_size = '64MB';")
            sb._psql("SELECT pg_reload_conf();")
            sb._psql("SELECT pg_switch_wal();")
            sb._psql("CHECKPOINT;", timeout=3600)
            sb._psql("CHECKPOINT;", timeout=3600)
            sb._psql("ALTER SYSTEM RESET ALL;")
        except Exception:       # noqa: BLE001 - only disk
            pass
    elif att.engine == "clickhouse":
        try:
            sb.execute("SYSTEM FLUSH LOGS")
            for r in sb.rows("SELECT name FROM system.tables WHERE database = 'system' AND name LIKE '%\\_log%' AND engine LIKE '%MergeTree%'"):
                sb.execute(f"TRUNCATE TABLE IF EXISTS system.`{r['name']}`")
        except Exception:       # noqa: BLE001 - the logs are only disk
            pass


def _fill_record(att: Attachment) -> dict:
    """The record's `fill` (table -> what this run filled it to) and `not_loaded`."""
    fill = {n: {k: v for k, v in f.items() if k != "measured_findings"} for n, f in att.fill.items()}
    return {"fill": fill, "not_loaded": dict(att.not_loaded)}


def finish(sb, log=lambda msg: None, unsealed: str = "") -> dict | None:
    """Before the kept sandbox is stopped: seal its copy when the scan ended normally and sealing is on, and write the
    record. `unsealed`: why this sandbox is let go without a seal (lost, replaced mid-scan): the record still says what
    was filled and why it was not kept. Returns the record written, or None."""
    att = of(sb)
    if att is None or not CONTEXT.get("on"):
        return None
    cache = getattr(sb, "loaded", None) or {}
    keep = {n: held for n, held in cache.items() if isinstance(held, tuple) and len(held) >= 2 and (held[1] or {}).get("ok")}
    previous = read_record(att.path) if att.path else None
    before = {n: t.get("key") for n, t in ((att.saved or {}).get("tables") or {}).items()}
    after = {n: held[0] for n, held in keep.items()}
    used_parked = {k: p for k, p in att.parked.items() if p.get("this_run")}
    stale_parked = {k: p for k, p in att.parked.items() if not p.get("this_run")}
    changed = after != before or set(used_parked) != set(((att.saved or {}).get("parked") or {})) or att.saved is None
    loaded = sorted(getattr(sb, "_loaded_here", set()) or ())
    last_run = {"at": now_iso(), "tables_reused": len(att.reused), "tables_loaded": len(loaded),
                "load_s": round(att.load_s, 1), "copy_s": att.copy["s"], "bytes_copied": att.copy["bytes"],
                "scan_id": CONTEXT["scan"].get("scan_id", ""), "benches": att.passes}
    place = "laptop" if CONTEXT["mode"] == "local" else "runner"
    rid = (att.saved or previous or {}).get("id") or record_id(out_key(CONTEXT["out_dir"]) if place == "laptop" else "hosted",
                                                              "database", att.engine)
    rec = {**(att.saved or {}), "schema": SCHEMA, "id": rid, "kind": "database", "engine": att.engine,
           "engine_version": att.version, "image": att.image, "image_digest": att.digest,
           "generator_version": GENERATOR_VERSION, "data_clock": att.clock, "location": place,
           "place": "laptop" if place == "laptop" else (att.saved or {}).get("place", ""), "targets": att.targets,
           "last_used_at": now_iso(), "uses": int((att.saved or {}).get("uses") or 0) + 1, "last_run": last_run,
           "run": CONTEXT.get("run", "")}
    rec.pop("copied", None)
    try:
        if unsealed:        # a lost sandbox is not asked (a ClickHouse sandbox would start its server again to answer)
            raise RuntimeError(unsealed)
        rec["server_version"] = sb.server_version()
    except Exception:       # noqa: BLE001
        rec["server_version"] = (att.saved or {}).get("server_version", "")
    sealing = not unsealed and CONTEXT.get("seal") and CONTEXT.get("ok") and (keep or used_parked)
    if not sealing:
        # nothing is kept from this run: a pull request's scan, a run that failed, a bench with no table loaded
        why = unsealed or ("no sealing for this scan" if not CONTEXT.get("seal") else "the scan did not finish normally"
                           if not CONTEXT.get("ok") else "no table was loaded")
        log(f"[dim]saved test data for {att.engine}: not sealed ({why})[/dim]")
        if att.saved and CONTEXT["mode"] == "local" and previous:
            # `fill` stays the saved copy's: this run's tables were not kept
            previous.update(last_used_at=now_iso(), uses=int(previous.get("uses") or 0) + 1,
                            last_run={**last_run, "sealed": False, "not_sealed": why})
            write_record(att.path, previous)
            return previous
        if CONTEXT["mode"] == "hosted":
            rec.update(state=(att.saved or {}).get("state", "building") if att.saved else "building",
                       changed=False, last_run={**last_run, "sealed": False, "not_sealed": why})
            if not att.saved:
                # no saved copy: what this run filled, and why it was not kept
                rec.update(state_reason=f"not saved: {why}"[:200], **_fill_record(att))
            rec["tables"] = (att.saved or {}).get("tables") or {}
            write_record(att.path, rec)
            return rec
        return None
    rec.update(_fill_record(att))       # sealed: the saved copy holds what this run filled
    saved_sizes = (att.saved or {}).get("parked") or {}
    rec["parked"] = {key: {**{k: v for k, v in p.items() if k != "this_run"},
                            "reused": p["name"] in att.reused and key in saved_sizes}
                     for key, p in used_parked.items()}
    if not changed:
        rec.update(state="sealed", changed=False)
        rec["tables"] = {n: {**t, "reused": True} for n, t in ((att.saved or {}).get("tables") or {}).items()}
        write_record(att.path, rec)
        att.sealed = True
        log(f"saved test data for {att.engine}: unchanged ({len(att.reused)} table(s) reused); the saved copy stays")
        return rec
    began = time.monotonic()
    for p in stale_parked.values():
        # sizes no load of this run asked for: not kept
        _drop_parked(sb, att, p)
    dropped = _drop_others(sb, att, set(keep) | {p["park"] for p in used_parked.values()})
    _clean(sb, att)
    tables, state = {}, {}
    for n, (key, entry, *_rest) in keep.items():
        tables[n] = {"key": key, "entry": entry, "rows": int(entry.get("rows") or 0),
                     "bytes": int(entry.get("bytes_on_disk") or 0), "reused": n in att.reused and before.get(n) == key,
                     # the rows the plan wanted at the size kept (a person's asked target, `targets`, when there is one)
                     "target_rows": (att.targets.get("tables") or {}).get(n) or _planned(entry) or None,
                     "loaded_at": ((att.saved or {}).get("tables") or {}).get(n, {}).get("loaded_at") if n in att.reused and before.get(n) == key else now_iso()}
        state[n] = _state_of(sb, n)
    global_state = {}
    if getattr(sb, "session_settings", None):
        global_state["session_settings"] = dict(sb.session_settings)
    # a clean stop: the server writes everything out; the volume is then a consistent copy of its files
    _rt(att.runtime, "stop", "-t", "120", sb.name, timeout=300)
    size = volume_bytes(att.runtime, att.volume, att.image)
    rec.update(state="sealed", state_reason="", sealed_at=now_iso(), size_bytes=size, tables=tables, table_state=state,
               global_state=global_state, changed=True, dropped_at_seal=dropped[:200],
               created={"at": now_iso(), "by": "scan", **CONTEXT["scan"], "tool_version": _tool_version()})
    rec["last_run"]["seal_s"] = round(time.monotonic() - began, 2)
    budget = int(CONTEXT["settings"].get("max_bytes") or 0)
    if CONTEXT["mode"] == "local":
        if budget and size > budget:
            log(f"[yellow]saved test data for {att.engine}: {size:,} bytes is over the budget of {budget:,} "
                f"([testdata] max_bytes); not kept[/yellow]")
            if previous:
                previous.update(last_used_at=now_iso(), last_run={**last_run, "sealed": False, "not_kept": "over budget"})
                write_record(att.path, previous)
            return previous
        old = (previous or {}).get("volume") or ""
        rec["volume"] = att.volume      # the working copy, sealed, is the saved copy from now on
        write_record(att.path, rec)
        _rt(att.runtime, "volume", "rm", "-f", old, timeout=300) if old and old != att.volume else None
    else:
        write_record(att.path, rec)
    att.sealed = True
    log(f"saved test data for {att.engine}: sealed {len(tables)} table(s) and {len(used_parked)} other size(s), {size / 1e6:,.0f} MB "
        f"({len(loaded)} loaded this run, {len(dropped)} other table(s) dropped)")
    return rec


def detach(sb) -> None:
    """The scan replaced this sandbox with another of the same engine: the next one attaches again. On a runner the
    job's copy was already used by this one, so the next starts from empty on it (attach wipes it)."""
    att = of(sb)
    if att is None:
        return
    ATTACHED.pop(att.engine, None)
    if CONTEXT.get("mode") == "hosted":
        CONTEXT.setdefault("used", set()).add(att.engine)


def discard(sb) -> None:
    """After the sandbox container is removed: this machine's working copy goes unless it became the saved copy."""
    att = of(sb)
    if att is None or CONTEXT.get("mode") != "local":
        return
    rec = read_record(att.path) if att.path else None
    if rec and rec.get("volume") == att.volume:
        return
    remove_volume(att.runtime, att.volume)


def _tool_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:       # noqa: BLE001
        return ""


def saved_database(out_dir: Path, engine: str) -> dict | None:
    """What is loaded where, for another user of this out dir's sandbox data (a warm sandbox started on this machine):
    {volume, engine, engine_version, image, data_clock, tables: {name: rows}, state} of the sealed saved copy, or None.
    Start a server on a COPY of `volume` (copy_volume), never on the volume itself."""
    rec = read_record(Path(out_dir) / "testdata" / record_name("database", engine))
    if not rec or rec.get("state") != "sealed" or not rec.get("volume"):
        return None
    return {"volume": rec["volume"], "engine": engine, "engine_version": rec.get("engine_version"), "image": rec.get("image"),
            "image_digest": rec.get("image_digest"), "data_clock": rec.get("data_clock"), "state": rec.get("state"),
            "tables": {n: int(t.get("rows") or 0) for n, t in (rec.get("tables") or {}).items()}}


def save_regex_inputs(out_dir: Path, doc: dict, settings: dict | None = None) -> dict | None:
    """Kind regex_inputs: the input sets the regex findings were timed on (kinds/regex), one record per out dir. The
    inputs are made from the pattern with a fixed seed, so the same key gives the same strings; the measurements on
    them are kept by kinds/regex (regex-measure.json) and not taken twice. The record says what was generated, how
    many, how large, and which sets an earlier run had already made. Never the strings themselves."""
    if mode() == "off" or not settings_of(settings)["enabled"]:
        return None
    try:
        path = Path(out_dir) / "testdata" / record_name("regex_inputs")
        previous = read_record(path) or {}
        before = set((previous.get("sets") or {}).keys())
        sets: dict[str, dict] = {}
        for f in doc.get("findings") or []:
            pr = f.get("proof") or {}
            series = pr.get("series") or []
            lens = sorted({int(p[0]) for s in series for p in (s.get("points") or []) if isinstance(p, (list, tuple)) and p
                           and isinstance(p[0], (int, float))})
            if not lens:
                continue
            words = pr.get("inputs") or {}
            runtime = pr.get("runtime") or {}
            key = hashlib.sha256(json.dumps([f.get("id"), (f.get("candidate") or {}).get("pattern") or f.get("pattern"),
                                             runtime.get("engine"), words, lens, GENERATOR_VERSION], sort_keys=True,
                                            default=str).encode()).hexdigest()
            sets[key] = {"finding": str(f.get("id") or "")[:80], "engine": str(runtime.get("engine") or "")[:40],
                         "family": str(words.get("family") or "")[:120], "inputs": len(lens), "bytes": sum(lens),
                         "largest": lens[-1], "reused": key in before}
        if not sets and not previous:
            return None
        rid = previous.get("id") or record_id(out_key(out_dir) if mode() == "local" else "hosted", "regex_inputs", "")
        rec = {"schema": SCHEMA, "id": rid, "kind": "regex_inputs", "engine": "", "generator_version": GENERATOR_VERSION,
               "location": "laptop" if mode() == "local" else "runner", "place": "laptop" if mode() == "local" else "",
               "state": "sealed", "state_reason": "", "sets": sets, "items": len(sets),
               "size_bytes": sum(s["bytes"] for s in sets.values()),
               "created": previous.get("created") or {"at": now_iso(), "by": "scan", "tool_version": _tool_version()},
               "sealed_at": now_iso(), "last_used_at": now_iso(), "uses": int(previous.get("uses") or 0) + 1,
               "run": os.environ.get("CODECOP_TESTDATA_RUN", ""),
               "last_run": {"at": now_iso(), "tables_reused": sum(1 for s in sets.values() if s["reused"]),
                            "tables_loaded": sum(1 for s in sets.values() if not s["reused"])},
               "tables": {f"{s['finding']} · {s['family'] or 'inputs'}"[:200]: {"rows": s["inputs"], "bytes": s["bytes"],
                                                                                 "key": k, "reused": s["reused"]}
                          for k, s in sets.items()}}
        write_record(path, rec)
        return rec
    except Exception:       # noqa: BLE001 - a record that could not be written changes no finding
        return None


def summary(sb) -> dict | None:
    """What bench.json says about the data a run was measured on."""
    att = of(sb)
    if att is None:
        return None
    return {"id": (att.saved or {}).get("id", ""), "kind": "database", "engine": att.engine, "data_clock": att.clock,
            "from_saved": bool(att.saved), "why_not": att.why_not, "bytes_copied": att.copy["bytes"], "copy_s": att.copy["s"],
            "tables_reused": sorted(att.reused), "generator_version": GENERATOR_VERSION}
