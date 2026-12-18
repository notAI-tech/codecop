"""What every sandbox adapter shares: errors, the container runtime, and the measurement record.

A sandbox is one throwaway server in a container. bench.py drives it through the
same few methods whatever the engine:

  create_table(definition)      drop and rebuild one table from the agent's definition; returns notes on what was stripped
  column_types(name)            column name -> type, as the server reports it
  insert_statements(...)        set-based INSERTs that generate the profiled data
  finish_table(definition)      whatever must follow a load (Postgres: the remaining indexes, VACUUM ANALYZE)
  plan_parts, load, add_versions   optional (ClickHouse): the physical state of a loaded table, see engines/clickhouse.py.
                                bench.py calls them when the adapter has them.
  realism                       which parts of data realism are on (datagen.REALISM); bench.run sets it
  table_stats(name)             rows and bytes on disk
  free_bytes()                  disk left for data
  apply_setup(statements)       run a variant's setup
  undo_setup(statements)        remove what the setup created
  storage_bytes(tables, setup)  bytes used by the tables plus what the setup created
  measure(sql, params, runs)    run a SELECT and return a Measurement
"""

from __future__ import annotations

import re
from contextvars import ContextVar
import shutil
import os
import subprocess
from dataclasses import dataclass, field


class SandboxError(RuntimeError):
    pass


class QueryError(SandboxError):
    """The server rejected a statement. Carries the server's own message."""


# where Docker and Podman install themselves when they are not on PATH: a process started by a coding agent (the local
# MCP server) often has a short PATH (/usr/bin:/bin), and the macOS Podman installer puts podman in /opt/podman/bin
RUNTIME_DIRS = ("/opt/podman/bin", "/usr/local/bin", "/opt/homebrew/bin", "~/.docker/bin", "/Applications/Docker.app/Contents/Resources/bin",
                "~/.rd/bin", "/usr/bin", "/snap/bin")


def runtime_on_path(name: str) -> bool:
    """Whether `name` (docker, podman) can be run: on PATH, or in one of RUNTIME_DIRS, whose folder is then put first on
    this process's PATH so every later call by name finds it. CODECOP_CONTAINER_RUNTIME may name the program's full path."""
    given = os.environ.get("CODECOP_CONTAINER_RUNTIME", "").strip()
    if given and os.path.basename(given) == name and os.access(given, os.X_OK):
        os.environ["PATH"] = os.path.dirname(given) + os.pathsep + os.environ.get("PATH", "")
    if shutil.which(name):
        return True
    for d in RUNTIME_DIRS:
        p = os.path.join(os.path.expanduser(d), name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            os.environ["PATH"] = os.path.dirname(p) + os.pathsep + os.environ.get("PATH", "")
            return True
    return False


RUNTIME_MISSING = ("No container runtime is running. Install and start Docker or Podman; when it is installed in a folder this "
                   "process does not search, set CODECOP_CONTAINER_RUNTIME to the program's full path (for example /opt/podman/bin/podman).")


def find_runtime() -> str:
    """docker first, then podman: the first one whose daemon answers (on PATH or where they install themselves)."""
    for name in ("docker", "podman"):
        if runtime_on_path(name) and subprocess.run([name, "info"], capture_output=True).returncode == 0:
            return name
    raise SandboxError(RUNTIME_MISSING)


QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\$(\w*)\$.*?\$\1\$|--[^\n]*|/\*.*?\*/", re.S)


QUOTED_OR_PARAM = re.compile(QUOTED.pattern + r"|\{\w+(?::[^{}]+)?\}", re.S)


def outside_quotes(sql: str, change) -> str:
    """Apply `change(text) -> text` to the parts of a statement that are not inside a string, a quoted name or a comment."""
    out, pos = [], 0
    for m in QUOTED.finditer(sql):
        out.append(change(sql[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(change(sql[pos:]))
    return "".join(out)


def split_limit(sql: str) -> dict | None:
    """The statement without its outermost ORDER BY ... LIMIT / OFFSET / FETCH FIRST, for comparing results.

    Returns {sql, order_by, has_order} or None when the statement has no outermost LIMIT (a LIMIT inside a
    subquery or a CTE is part of what the query computes and is left alone; so is ClickHouse's LIMIT n BY).
    `order_by` is the text of the removed ORDER BY, spaces normalised."""
    text = sql.rstrip().rstrip(";")
    marks: list[tuple[int, str]] = []
    depth, pos = 0, 0
    word = re.compile(r"\b(ORDER\s+BY|LIMIT|OFFSET|FETCH\s+(?:FIRST|NEXT)|SETTINGS|FORMAT|BY|UNION|INTERSECT|EXCEPT)\b", re.I)

    def scan(piece: str, base: int) -> None:
        nonlocal depth
        last = 0
        for m in re.finditer(r"[()]", piece):
            if depth == 0:
                marks.extend((base + last + w.start(), re.sub(r"\s+", " ", w.group(1).upper())) for w in word.finditer(piece[last:m.start()]))
            depth += 1 if m.group(0) == "(" else -1
            last = m.end()
        if depth == 0:
            marks.extend((base + last + w.start(), re.sub(r"\s+", " ", w.group(1).upper())) for w in word.finditer(piece[last:]))

    for m in QUOTED_OR_PARAM.finditer(text):       # a parameter may be called {limit:int}
        scan(text[pos:m.start()], pos)
        pos = m.end()
    scan(text[pos:], pos)
    marks.sort()
    limits = []
    for i, (at, kind) in enumerate(marks):
        if kind == "LIMIT" or kind.startswith("FETCH"):
            following = marks[i + 1][1] if i + 1 < len(marks) else ""
            if kind == "LIMIT" and following == "BY":
                continue                    # LIMIT n BY columns: a deduplication, not a cut of the result
            limits.append(at)
    if not limits:
        return None
    cut = limits[-1]
    # a set operation after the LIMIT means the LIMIT belongs to one branch, not to the whole result
    if any(kind in ("UNION", "INTERSECT", "EXCEPT") and at > cut for at, kind in marks):
        return None
    order = [at for at, kind in marks if kind == "ORDER BY" and at < cut]
    offsets = [at for at, kind in marks if kind == "OFFSET" and at < cut and (not order or at > order[-1])]
    start = order[-1] if order else (offsets[0] if offsets else cut)
    tail = next((at for at, kind in marks if kind in ("SETTINGS", "FORMAT") and at > cut), len(text))
    order_text = ""
    if order:
        end = min([at for at in offsets + [cut] if at > order[-1]])
        order_text = " ".join(text[order[-1]:end].split()).lower()
    return {"sql": (text[:start].rstrip() + " " + text[tail:]).strip(), "order_by": order_text, "has_order": bool(order)}


# Interactive reviews must not download an image, even if it disappears after inspection.
LOCAL_IMAGES_ONLY = ContextVar("local_images_only", default=False)


def image_ready(image: str, runtime: str | None = None, pull: bool = True, log=lambda msg: None) -> tuple[bool, str]:
    """Is the sandbox image there to start a container from? (True, "local" | "pulled") or (False, why).

    A scan asks this before any paid stage, so a version nobody can pull stops the run before the agent is paid."""
    rt = runtime or find_runtime()
    if subprocess.run([rt, "image", "inspect", image], capture_output=True).returncode == 0:
        return True, "local"
    if not pull or LOCAL_IMAGES_ONLY.get():
        return False, "not pulled"
    log(f"pulling {image}")
    proc = subprocess.run([rt, "pull", "-q", image], capture_output=True, text=True)
    if proc.returncode == 0:
        return True, "pulled"
    lines = [x for x in (proc.stderr or proc.stdout).strip().splitlines() if x.strip()]
    return False, (lines[-1][:200] if lines else "pull failed")


@dataclass
class Measurement:
    """What one query read. `read_rows` and `read_bytes` are the evidence on every engine.

    ClickHouse: rows and uncompressed bytes read, from system.query_log.
    Postgres: rows the scan nodes fetched (returned plus removed by filters), and shared
    buffers touched (hit + read) x 8 kB, from EXPLAIN (ANALYZE, BUFFERS)."""
    ok: bool
    error: str = ""
    read_rows: int = 0
    read_bytes: int = 0
    result_rows: int = 0
    memory_bytes: int = 0
    duration_ms: float = 0.0          # best of the timed runs, server-side
    selected_parts: int = 0
    selected_marks: int = 0
    total_marks: int = 0
    result_hash: str = ""             # order-insensitive hash of the result rows
    explain: str = ""
    runs: list[float] = field(default_factory=list)
    projections: list[str] = field(default_factory=list)   # ClickHouse: the projections the server read (system.query_log)
    # The resource profile of the run (all optional: None where the engine or this run does not count it). CPU is the
    # median of the timed runs, user + system (getrusage; ClickHouse ProfileEvents, PostgreSQL log_statement_stats);
    # SQLite has no CPU time, its CPU work is `vm_steps` (cpu_kind vm_steps, cpu_ms None).
    cpu_ms: float | None = None
    cpu_user_ms: float | None = None
    cpu_system_ms: float | None = None
    cpu_kind: str = ""                # rusage | vm_steps | "" (not counted)
    io_wait_ms: float | None = None   # ClickHouse OSIOWaitMicroseconds when the kernel counts it (a warm sandbox: about 0)
    threads: int | None = None        # ClickHouse: threads the run used (peak at once where the server says, else ever used)
    threads_setting: int | None = None    # max_threads the run was given ([bench] resource_threads or production's)
    result_bytes: int | None = None   # bytes of the result as the server counted them; None where it does not
    spill_bytes: int | None = None    # sort or aggregation written to disk (ClickHouse External*; PostgreSQL temp blocks x block size)
    memory_kind: str = ""             # tracker (ClickHouse) | plan_nodes (PostgreSQL sort and hash memory) | highwater (SQLite)
    runs_detail: dict | None = None   # {cpu_ms[], memory_bytes[], duration_ms[]} of the timed runs
    noisy: bool | None = None         # other containers ran beside the sandbox: CPU and time are not the sandbox's own

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def median(values: list[float]) -> float | None:
    got = sorted(float(v) for v in values if v is not None)
    if not got:
        return None
    mid = len(got) // 2
    return got[mid] if len(got) % 2 else (got[mid - 1] + got[mid]) / 2


def fill_resources(m: Measurement, samples: list[dict], cpu_kind: str, memory_kind: str) -> None:
    """Put the resource profile of the timed runs on a measurement: CPU and the OS counters as the median of the runs,
    threads and spill as the most of any run, and every run's CPU, memory and time in `runs_detail`. `samples` are
    the engines' per-run dicts (cpu_ms, cpu_user_ms, cpu_system_ms, memory_bytes, duration_ms, threads, spill_bytes,
    result_bytes, io_wait_ms; a key that is absent or None is not counted)."""
    samples = [s for s in samples if s]
    if not samples:
        return
    m.cpu_kind, m.memory_kind = cpu_kind if any(s.get("cpu_ms") is not None for s in samples) else "", memory_kind
    for key in ("cpu_ms", "cpu_user_ms", "cpu_system_ms", "io_wait_ms"):
        value = median([s.get(key) for s in samples])
        setattr(m, key, round(value, 3) if value is not None else None)
    threads = [s["threads"] for s in samples if s.get("threads")]
    m.threads = max(threads) if threads else None
    spill = [s["spill_bytes"] for s in samples if s.get("spill_bytes") is not None]
    m.spill_bytes = max(spill) if spill else None
    result = [s["result_bytes"] for s in samples if s.get("result_bytes") is not None]
    m.result_bytes = int(median(result)) if result else None
    m.runs_detail = {k: [s.get(k) for s in samples] for k in ("cpu_ms", "memory_bytes", "duration_ms")}


# ---- a sandbox's container and its data volume ----------------------------------------------------------------------
# A server image declares its data directory a VOLUME: run without a volume of its own, the container gets an anonymous
# one, and a container removed without -v, or never removed (the process killed: SIGTERM, Ctrl-C in the wrong place,
# a crash), leaves it behind. A few of those can fill a disk ("No space left on device"). So each sandbox
# gets a named volume carrying CodeCop's labels, removed with the container, and a run first removes the containers and
# volumes of CodeCop sandboxes whose process is gone. Only what carries these labels is ever removed.
SANDBOX_LABEL = "codecop.sandbox=1"
OWNER_LABEL = "codecop.owner_pid"
CONTAINER_LABEL = "codecop.container"


SANDBOX_NETWORK_ENV = "CODECOP_SANDBOX_NETWORK"


def sandbox_network() -> str:
    """The network a hosted job's sandbox joins (CODECOP_SANDBOX_NETWORK), or "" to publish a port on 127.0.0.1 as
    usual. In a hosted job the CLI runs in a container on that network and reaches the sandbox by its container name;
    nothing is published on the host."""
    import os
    return os.environ.get(SANDBOX_NETWORK_ENV, "").strip()


def publish_args(container_port: int, host_port: int = 0) -> list[str]:
    """`run` arguments that make the sandbox reachable: --network <name> in a hosted job, else a port on 127.0.0.1."""
    net = sandbox_network()
    if net:
        return ["--network", net]
    return ["-p", f"127.0.0.1:{host_port or ''}:{container_port}"]


def volume_name(container: str) -> str:
    return f"{container}-data"


def image_volumes(runtime: str, image: str, default: str) -> list[str]:
    """The data directories the image declares as volumes (each would get an anonymous volume); [default] when unknown."""
    import json as _json
    text = subprocess.run([runtime, "image", "inspect", "--format", "{{json .Config.Volumes}}", image], capture_output=True, text=True).stdout.strip()
    try:
        found = sorted((_json.loads(text) or {}).keys()) if text and text != "null" else []
    except ValueError:
        found = []
    return found or [default]


class Activity:
    """Seconds the sandbox's statements took, by what they do (bench.json `timing.statements`): the client's wall time
    of each statement, summed. Statements that ran side by side (partitions cut by worker threads) are each counted,
    so a kind's seconds can exceed the wall time it spanned; `wall_s` is the union of its statements' intervals."""

    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.s: dict[str, float] = {}
        self.n: dict[str, int] = {}
        self.spans: dict[str, list[list[float]]] = {}

    def add(self, kind: str, began: float, ended: float) -> None:
        with self.lock:
            self.s[kind] = self.s.get(kind, 0.0) + max(ended - began, 0.0)
            self.n[kind] = self.n.get(kind, 0) + 1
            spans = self.spans.setdefault(kind, [])
            if spans and began <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], ended)
            else:
                spans.append([began, ended])

    def record(self) -> dict:
        with self.lock:
            return {k: {"s": round(v, 1), "n": self.n.get(k, 0), "wall_s": round(sum(b - a for a, b in self.spans.get(k, [])), 1)}
                    for k, v in sorted(self.s.items(), key=lambda kv: -kv[1])}


def statement_kind(sql: str) -> str:
    """What a sandbox statement does, for Activity: load.generate (rows made from numbers), load.copy (rows copied between
    tables: the cuts, staging, variant copies), load.merge (OPTIMIZE), load.parts (partitions attached, dropped, moved),
    load.vacuum (VACUUM, ANALYZE, CHECKPOINT), build (indexes, projections, materialisations: the variants' and the
    definitions'), ddl (the rest of CREATE, DROP, ALTER), measure (SELECT, EXPLAIN, WITH), system (SYSTEM, SET, SHOW)."""
    head = re.sub(r"^(?:\s|--[^\n]*\n|/\*.*?\*/|SET\s[^;]*;|\\\w+[^\n]*\n)*", "", sql[:4000], flags=re.S | re.I)
    up = head[:400].upper()
    first = (re.match(r"\(|[A-Z_]+", up) or [""])[0]
    if first == "INSERT":
        if re.search(r"\bFROM\s+(?:NUMBERS(?:_MT)?\s*\(|GENERATE_SERIES\s*\(|GENERATERANDOM\s*\()|\bcodecop_n AS number\b", sql[:200000], re.I):
            return "load.generate"
        return "load.copy"
    if first == "OPTIMIZE":
        return "load.merge"
    if first in ("VACUUM", "ANALYZE", "CHECKPOINT", "CLUSTER", "REINDEX"):
        return "load.vacuum"
    if first == "ALTER":
        if re.search(r"\b(?:ATTACH|DETACH|DROP|MOVE|REPLACE)\s+PARTITION\b", up):
            return "load.parts"
        if re.search(r"\b(?:MATERIALIZE|ADD\s+INDEX|ADD\s+PROJECTION|CLEAR\s+(?:INDEX|PROJECTION))\b", up):
            return "build"
        return "ddl"
    if first == "CREATE":
        if re.search(r"^CREATE\s+(?:UNIQUE\s+)?INDEX\b", up):
            return "build"
        if re.search(r"\bAS\s+SELECT\b", up):
            return "load.copy"
        return "ddl"
    if first in ("DROP", "TRUNCATE", "RENAME", "COMMENT", "DETACH", "ATTACH"):
        return "ddl"
    if first in ("SELECT", "EXPLAIN", "WITH", "(", "VALUES", "TABLE", "BEGIN", "DO"):
        return "measure"
    return "system"


# What one sandbox container may use (`[bench] sandbox_cpus`, `sandbox_memory`; or CODECOP_SANDBOX_CPUS / CODECOP_SANDBOX_MEMORY).
# Empty: no cap, as before. On a shared host a cap keeps the sandbox from taking every core; the servers read their cgroup
# (ClickHouse sizes its pools and its memory limit from it), so a capped run is slower, never different in what it measures.
#
# Disk writes, not CPU, are what a ClickHouse load costs a shared host: loads writing at full speed leave the host
# waiting on I/O. So the sandbox also gets an I/O share by default: a low block-I/O weight (`sandbox_blkio_weight`,
# default 100 of 10..1000; it only acts where the kernel's I/O scheduler supports weights), and only on explicit request a
# write-rate cap on one device (`sandbox_write_bps`, e.g. "/dev/sdb:60mb"; never a default: on some block devices a
# throttle stalls writeback for the whole disk and can wedge the Docker daemon; the real lever is writing fewer bytes).
# The CPU cap defaults to half the host's cores (at least 2): a sandbox never takes the whole machine. "none" turns a cap off. A runtime that refuses a cap starts the sandbox
# without it (start_container) and says so.
LIMITS: dict = {"cpus": "", "memory": "", "blkio_weight": "", "write_bps": ""}
DEFAULT_BLKIO_WEIGHT = "100"


def set_limits(cpus=None, memory=None, blkio_weight=None, write_bps=None) -> None:
    """The caps of the sandboxes started from now on (see LIMITS)."""
    for k, v in (("cpus", cpus), ("memory", memory), ("blkio_weight", blkio_weight), ("write_bps", write_bps)):
        if v is not None:
            LIMITS[k] = str(v).strip()


# One engine's share of the sandbox budget when the engines of a multi-engine scan measure at the same time
# (enginesplit.py): cpus, memory and the CPUs to pin to (--cpuset-cpus). Wins over LIMITS and the environment.
SHARE: dict = {}


def set_share(cpus: str = "", memory: str = "", cpuset: str = "") -> None:
    SHARE.clear()
    SHARE.update({k: v for k, v in (("cpus", cpus), ("memory", memory), ("cpuset", cpuset)) if v})


def _default_cpus() -> str:
    import os
    n = os.cpu_count() or 2
    return str(max(n // 2, 2)) if n > 2 else ""


def limit_args() -> list[str]:
    """`--cpus N --memory M --blkio-weight W --device-write-bps D:R` for the sandbox's `run`, from LIMITS, else the
    environment (CODECOP_SANDBOX_CPUS, CODECOP_SANDBOX_MEMORY, CODECOP_SANDBOX_BLKIO_WEIGHT, CODECOP_SANDBOX_WRITE_BPS), else the
    defaults (half the cores, I/O weight 100)."""
    import os

    def pick(key: str, env: str, default: str) -> str:
        return SHARE.get(key) or LIMITS.get(key) or os.environ.get(env, "").strip() or default
    cpus = pick("cpus", "CODECOP_SANDBOX_CPUS", _default_cpus())
    memory = pick("memory", "CODECOP_SANDBOX_MEMORY", "")
    weight = pick("blkio_weight", "CODECOP_SANDBOX_BLKIO_WEIGHT", DEFAULT_BLKIO_WEIGHT)
    write = pick("write_bps", "CODECOP_SANDBOX_WRITE_BPS", "")
    out = []
    if cpus and cpus not in ("0", "none"):
        out += ["--cpus", cpus]
    if memory and memory not in ("0", "none"):
        out += ["--memory", memory]
    if weight and weight not in ("0", "none"):
        out += ["--blkio-weight", weight]
    if write and write not in ("0", "none"):
        out += ["--device-write-bps", write]
    if SHARE.get("cpuset"):
        out += ["--cpuset-cpus", SHARE["cpuset"]]
    return out


IO_FLAGS = ("--blkio-weight", "--device-write-bps")


def start_container(cmd: list[str], log=None) -> subprocess.CompletedProcess:
    """`<runtime> run ...` with the caps; when the runtime refuses an I/O cap (no weight support in the kernel's
    scheduler, no such device, podman on a laptop), once more without the I/O caps. CPU and memory caps stay."""
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0 or not any(f in cmd for f in IO_FLAGS):
        return proc
    bare, skip = [], False
    for x in cmd:
        if skip:
            skip = False
            continue
        if x in IO_FLAGS:
            skip = True
            continue
        bare.append(x)
    name = bare[bare.index("--name") + 1] if "--name" in bare else None
    if name:
        subprocess.run([cmd[0], "rm", "-f", name], capture_output=True)
    again = subprocess.run(bare, capture_output=True, text=True)
    if again.returncode == 0 and log:
        log(f"the container runtime refused the sandbox's I/O cap ({proc.stderr.strip()[:160]}); started without it")
    return again


GIVEN_VOLUME: dict = {}     # {"volume": name}: the next sandbox mounts this volume instead of a new one of its own


def sandbox_run_args(runtime: str, name: str, data_dir: str, image: str | None = None) -> list[str]:
    """`run` arguments that label the container with its owner and give it a labelled data volume (created here) on the
    image's data directory (the first volume it declares; any other gets an anonymous one, which `rm -v` removes), and
    the caps of LIMITS."""
    import os
    if image:
        data_dir = image_volumes(runtime, image, data_dir)[0]
    pull = ["--pull=never"] if LOCAL_IMAGES_ONLY.get() else []
    given = GIVEN_VOLUME.pop("volume", "")
    if given:
        # saved test data (testdata.attach): a copy made for this run, kept by its owner; never removed with the sandbox
        return [*pull, "--label", SANDBOX_LABEL, "--label", f"{OWNER_LABEL}={os.getpid()}", "-v", f"{given}:{data_dir}", *limit_args()]
    vol = volume_name(name)
    subprocess.run([runtime, "volume", "create", "--label", SANDBOX_LABEL, "--label", f"{CONTAINER_LABEL}={name}",
                    "--label", f"{OWNER_LABEL}={os.getpid()}", vol], capture_output=True)
    return [*pull, "--label", SANDBOX_LABEL, "--label", f"{OWNER_LABEL}={os.getpid()}", "-v", f"{vol}:{data_dir}", *limit_args()]


REMOVE_TIMEOUT_S = 120     # a removal the runtime does not finish in this long is left behind (it is retried next start)


def remove_sandbox(runtime: str, name: str, timeout_s: float = REMOVE_TIMEOUT_S) -> bool:
    """The container, its anonymous volumes and its data volume. False when the runtime did not finish within
    `timeout_s`: under heavy I/O wait a `docker rm -f` of a sandbox that wrote a lot can hang for many minutes, and the
    next run's start (reap_orphans) must not wait on it."""
    try:
        subprocess.run([runtime, "rm", "-f", "-v", name], capture_output=True, timeout=timeout_s)
        subprocess.run([runtime, "volume", "rm", "-f", volume_name(name)], capture_output=True, timeout=timeout_s)
        return True
    except subprocess.TimeoutExpired:
        return False


def _alive(pid: int) -> bool:
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reap_orphans(runtime: str) -> dict:
    """Remove the CodeCop sandboxes whose owning process is gone (a killed run) and CodeCop's data volumes no container uses.
    A container or volume without CodeCop's owner label (an older sandbox, a developer's container, anything else) is
    never touched. Returns {containers, volumes} removed."""
    out = {"containers": 0, "volumes": 0}
    ps = subprocess.run([runtime, "ps", "-a", "--filter", f"label={SANDBOX_LABEL}", "--format", "{{.Names}}\t{{.Labels}}"],
                        capture_output=True, text=True).stdout
    names = set()
    for line in ps.splitlines():
        name, _, labels = line.partition("\t")
        names.add(name.strip())
        m = re.search(rf"{re.escape(OWNER_LABEL)}[=:](\d+)", labels)
        if m and not _alive(int(m.group(1))):
            if remove_sandbox(runtime, name.strip()):
                names.discard(name.strip())
                out["containers"] += 1
            else:
                out["stuck"] = out.get("stuck", 0) + 1      # the runtime did not remove it in time: left, retried next start
    vols = subprocess.run([runtime, "volume", "ls", "--filter", f"label={SANDBOX_LABEL}", "--format", "{{.Name}}"],
                          capture_output=True, text=True).stdout.split()
    for vol in vols:
        if vol.endswith("-data") and vol[:-5] not in names:
            info = subprocess.run([runtime, "volume", "inspect", "--format", "{{json .Labels}}", vol], capture_output=True, text=True).stdout
            if OWNER_LABEL in info:
                subprocess.run([runtime, "volume", "rm", "-f", vol], capture_output=True)
                out["volumes"] += 1
    return out


def dangling_volumes(runtime: str) -> int:
    """Volumes no container uses (CodeCop's or anyone's): counted for the disk message, never removed here."""
    out = subprocess.run([runtime, "volume", "ls", "--filter", "dangling=true", "--format", "{{.Name}}"], capture_output=True, text=True).stdout
    return len(out.split())


class StopOnSignal:
    """While a sandbox is open: SIGTERM (and SIGHUP) end the run like Ctrl-C does, so the `with` block removes the
    container and its volume instead of the process dying with them left behind. Main thread only; restored on close."""

    def __init__(self):
        self.saved: dict = {}

    def __enter__(self):
        import signal
        import threading
        if threading.current_thread() is not threading.main_thread():
            return self

        def stop(signum, frame):
            raise KeyboardInterrupt(f"signal {signum}")
        for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
            if sig is not None:
                try:
                    self.saved[sig] = signal.signal(sig, stop)
                except (ValueError, OSError):
                    pass
        return self

    def __exit__(self, *exc):
        import signal
        for sig, handler in self.saved.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        self.saved = {}


def list_sandboxes(runtime: str | None = None) -> list[str]:
    rt = runtime or find_runtime()
    out = subprocess.run([rt, "ps", "-a", "--filter", "label=codecop.sandbox=1", "--format", "{{.Names}}"],
                         capture_output=True, text=True).stdout
    return [n for n in out.split() if n]
