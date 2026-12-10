"""MongoDB sandbox adapter: one standalone mongod in a container, driven through one mongosh session.

The session is `<runtime> exec -i <container> mongosh --quiet --norc --eval <mongo_harness.js>`: the harness reads one
JSON request per line and answers one JSON line, so a run pays the client's start once, as the PostgreSQL sandbox
keeps one psql. The host opens no socket to the database and no driver is added to the CLI.

A statement is the MongoDB command the code sends, as JSON (`{"find": .., "filter": .., "sort": ..}`, an aggregate,
a distinct, an update, ...). A value only known at run time is the string "«name»"; the harness binds it from a
document drawn by a seeded choice, at the field it is compared with, so an equality matches real documents.

What is measured, and why
-------------------------
`explain` with executionStats, after one warm-up:
  read_rows       totalDocsExamined: documents the plan fetched
  keys_examined   totalKeysExamined: index keys the plan walked
  Documents and index keys examined together decide (bench.verdict): both are exact counts of the plan's work that
  repeat between runs, and an index over an array has one key per element, so neither alone is the cost.
  duration_ms     executionTimeMillis, median of the runs: supporting evidence, never deciding alone
  blocking_sort   the winning plan sorts in memory (a SORT stage), with the bytes it sorted
  result_rows     documents returned; result_bytes their BSON size; result_hash a SHA-256 of each returned document
                  as canonical extended JSON (keys sorted), the lines sorted: order-insensitive
A write is explained (which does not apply it) for its counts and run on a scratch copy of the collection for its
effect: the hash of the copy's documents afterwards, with the fields the server stamps (`omit`, and an `_id` the
server generated) left out.

Data: datagen_mongo.py writes the requests; the harness makes the documents. TTL deletion is off in the sandbox
(ttlMonitorEnabled=false): a TTL index is built as declared and deletes nothing while the sandbox lives.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .base import Measurement, QueryError, SandboxError, find_runtime

HARNESS = Path(__file__).with_name("mongo_harness.js")
DATABASE = "codecop"
MAX_QUERY_SECONDS = 180          # the same limit as the other sandboxes
CACHE_GB = os.environ.get("CODECOP_MONGO_CACHE_GB", "0.5")       # mongod's WiredTiger cache; small, the host is shared


@dataclass
class MongoMeasurement(Measurement):
    keys_examined: int = 0
    blocking_sort: bool = False
    sort_bytes: int = 0
    sort_spilled: bool = False
    collection_scan: bool = False
    stages: list[str] = field(default_factory=list)
    repeatable: bool = True
    bound: dict = field(default_factory=dict)       # run-time values the harness bound, and to what
    write: bool = False


def index_key(ix: dict) -> dict:
    """An inventory index ({columns, desc, method}) as a MongoDB key pattern. `tags[]` and `items[].sku` are paths."""
    desc = set(ix.get("desc") or [])
    method = ix.get("method") or ""
    return {c.replace("[]", ""): (method if method in ("text", "2dsphere", "2d", "hashed") else -1 if c in desc else 1)
            for c in ix.get("columns") or []}


def index_spec(ix: dict, n: int) -> dict:
    out: dict = {"key": index_key(ix), "name": ix.get("name") or f"codecop_ix_{n}"}
    if ix.get("unique"):
        out["unique"] = True
    if ix.get("sparse"):
        out["sparse"] = True
    if ix.get("ttl_seconds") is not None:
        out["expireAfterSeconds"] = int(ix["ttl_seconds"])
    if ix.get("where"):
        where = ix["where"]
        out["partialFilterExpression"] = json.loads(where) if isinstance(where, str) else where
    return out


def limited_without_sort(text: str) -> bool:
    """A read that may return any of the matching documents (a limit nothing sorts before): only the count compares."""
    try:
        cmd = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return False
    if "find" in cmd:
        return cmd.get("limit") not in (None, 0) and not cmd.get("sort")
    sorted_ = False
    for stage in cmd.get("pipeline") or [] if isinstance(cmd.get("pipeline"), list) else []:
        if isinstance(stage, dict) and "$sort" in stage:
            sorted_ = True
        elif isinstance(stage, dict) and "$limit" in stage and not sorted_:
            return True
    return False


class MongoSandbox:
    engine = "mongodb"
    label = "MongoDB"
    copy_kinds: tuple = ()
    pages_decide = False
    examined_decides = True        # documents + index keys examined decide (bench.verdict)
    floor_rows = 200               # documents + keys examined at or under which a read is already cheap
    floor_bytes = 0
    statement_timeout_s: float = MAX_QUERY_SECONDS

    def __init__(self, version: str, name: str | None = None, runtime: str | None = None, image: str = "", replset: bool = False):
        self.version = version
        self.replset = replset         # a one-node replica set (rs0): multi-document transactions need one (the lead prover)
        self.image = image or f"{os.environ.get('CODECOP_MONGO_IMAGE') or 'docker.io/library/mongo'}:{version}"
        self.runtime = runtime or find_runtime()
        self.name = name or f"codecop-mongo-{uuid.uuid4().hex[:8]}"
        self.stripped: list[str] = []
        self.omit_fields: list[str] = ["updatedAt"]     # stamped by the application at write time (Mongoose timestamps)
        self.array_max = 4
        self._specs: dict[str, dict] = {}
        self._deferred: dict[str, list[dict]] = {}
        self._notes: dict[str, list[str]] = {}
        self._load_notes: dict[str, list[str]] = {}
        self._created: list[tuple[str, str]] = []
        self._rel: dict[tuple, dict] = {}
        self._proc: subprocess.Popen | None = None
        self._out: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self.started_ms = int(time.time() * 1000)
        self.session_start_s = 0.0

    # ---- lifecycle ------------------------------------------------------
    def start(self, timeout_s: int = 120) -> None:
        timeout_s = int(os.environ.get("CODECOP_SANDBOX_START_TIMEOUT_S") or timeout_s)
        from .base import reap_orphans, sandbox_run_args, start_container
        self.reaped = reap_orphans(self.runtime)
        # the data volume on /data/db (the image also declares /data/configdb, which gets an anonymous one: rm -v)
        cmd = [self.runtime, "run", "-d", "--name", self.name, *sandbox_run_args(self.runtime, self.name, "/data/db"), self.image,
               "mongod", "--bind_ip", "127.0.0.1", "--wiredTigerCacheSizeGB", str(CACHE_GB),
               "--setParameter", "ttlMonitorEnabled=false", "--setParameter", "diagnosticDataCollectionEnabled=false"] \
            + (["--replSet", "rs0"] if self.replset else [])
        proc = start_container(cmd)
        if proc.returncode != 0:
            self.stop()
            raise SandboxError(f"Could not start {self.image}: {proc.stderr.strip()[:400]}")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            ping = subprocess.run([self.runtime, "exec", self.name, "mongosh", "--quiet", "--norc", "--eval", "db.runCommand({ping: 1}).ok"],
                                  capture_output=True, text=True)
            if ping.returncode == 0 and ping.stdout.strip().endswith("1") and (not self.replset or self._primary(deadline)):
                began = time.monotonic()
                self._session()
                self.session_start_s = round(time.monotonic() - began, 2)
                return
            time.sleep(0.5)
        logs = subprocess.run([self.runtime, "logs", "--tail", "5", self.name], capture_output=True, text=True)
        self.stop()
        raise SandboxError(f"MongoDB {self.version} did not become ready in {timeout_s}s. {(logs.stderr or logs.stdout).strip()[-300:]}")

    def _primary(self, deadline: float) -> bool:
        """rs.initiate once, then wait until this node is the writable primary."""
        init = "try { rs.status().ok } catch (e) { rs.initiate({_id: 'rs0', members: [{_id: 0, host: '127.0.0.1:27017'}]}).ok }"
        subprocess.run([self.runtime, "exec", self.name, "mongosh", "--quiet", "--norc", "--eval", init], capture_output=True, text=True)
        while time.monotonic() < deadline:
            r = subprocess.run([self.runtime, "exec", self.name, "mongosh", "--quiet", "--norc", "--eval", "db.hello().isWritablePrimary"],
                               capture_output=True, text=True)
            if "true" in r.stdout:
                return True
            time.sleep(0.5)
        return False

    def _session(self) -> None:
        script = f"const CODECOP_DB = {json.dumps(DATABASE)};\n" + HARNESS.read_text()
        self._proc = subprocess.Popen([self.runtime, "exec", "-i", self.name, "mongosh", "--quiet", "--norc", "--eval", script],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self._out = queue.Queue()
        out, proc = self._out, self._proc

        def pump() -> None:
            for line in proc.stdout:
                out.put(line)
            out.put(None)
        threading.Thread(target=pump, daemon=True).start()
        self._read(60, "the mongosh session did not start")

    def _read(self, timeout: float, what: str) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                self._session_close()
                raise SandboxError(f"{what}: no answer within {timeout:g}s")
            try:
                line = self._out.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                self._proc = None
                raise SandboxError(f"{what}: the mongosh session ended")
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except ValueError:
                    continue

    def _session_close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.stdin.close()
                self._proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self._proc.kill()
            self._proc = None

    def stop(self) -> None:
        from .base import remove_sandbox
        self._session_close()
        remove_sandbox(self.runtime, self.name)

    def __enter__(self) -> "MongoSandbox":
        from .base import StopOnSignal
        self._signals = StopOnSignal().__enter__()
        try:
            self.start()
        except BaseException:
            self.stop()
            self._signals.__exit__()
            raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.stop()
        finally:
            if getattr(self, "_signals", None):
                self._signals.__exit__()

    def revive(self, timeout_s: int = 90) -> str:
        """A session that ended is started again; a stopped container is started with the same data volume."""
        state = subprocess.run([self.runtime, "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}", self.name],
                               capture_output=True, text=True).stdout.split()
        why = ""
        if state[:1] != ["true"]:
            why = "out of memory" if state[2:] == ["true"] or state[1:2] == ["137"] else f"exit code {state[1]}" if len(state) > 1 else "unknown"
            subprocess.run([self.runtime, "start", self.name], capture_output=True)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                self._session_close()
                self._session()
                return why
            except SandboxError:
                time.sleep(1)
        raise SandboxError(f"The sandbox server stopped ({why or 'session lost'}) and did not start again.")

    # ---- requests -------------------------------------------------------
    def ask(self, req: dict, timeout: float | None = None) -> dict:
        """One request to the harness and its answer. A refusal raises QueryError with the server's message."""
        with self._lock:
            if self._proc is None:
                self._session()
            try:
                self._proc.stdin.write(json.dumps(req, default=str) + "\n")
                self._proc.stdin.flush()
            except OSError as e:
                self._proc = None
                raise SandboxError(f"the mongosh session ended: {e}") from e
            got = self._read(timeout or self.statement_timeout_s, f"request {req.get('op')}")
        if not got.get("ok"):
            raise QueryError(str(got.get("error") or "failed"))
        return got

    def command(self, cmd: dict, timeout: float | None = None) -> dict:
        return self.ask({"op": "run", "cmd": cmd}, timeout).get("result") or {}

    def server_version(self) -> str:
        try:
            return str(self.ask({"op": "version"}).get("version") or self.version)
        except SandboxError:
            return self.version

    def set_statement_timeout(self, seconds: float) -> None:
        self.statement_timeout_s = max(float(seconds), 0.001)

    def execute(self, sql: str, params: dict | None = None, settings: dict | None = None) -> str:
        self.command(json.loads(sql))
        return ""

    # ---- collections ----------------------------------------------------
    def _note(self, name: str, text: str) -> None:
        self._notes.setdefault(name, [])
        if text not in self._notes[name]:
            self._notes[name].append(text)
        self.stripped.append(f"{name}: {text}")

    def create_table(self, definition: dict) -> list[str]:
        """Drop and create one collection from its definition ({"create": name, "fields": [...], "indexes": [...]}):
        unique indexes now (a load must respect them), the others after the load (finish_table)."""
        from ..datagen_mongo import definition_spec
        spec = definition_spec(definition)
        name = definition["name"]
        self._specs[name] = spec
        self._notes[name], self._deferred[name] = [], []
        if self._exists(name):
            self.command({"drop": name})
        self.command({"create": name})
        for n, ix in enumerate(spec.get("indexes") or []):
            cols = ix.get("columns") or []
            if not cols or cols == ["_id"]:
                continue
            if sum(1 for c in cols if "[]" in c) > 1:
                self._note(name, f"index {ix.get('name') or cols} left out: MongoDB does not index two arrays in one key")
                continue
            if ix.get("ttl_seconds") is not None:
                self._note(name, f"index {ix.get('name') or cols}: a TTL index, built; it deletes nothing in the sandbox")
            if ix.get("unique"):
                self._build(name, index_spec(ix, n))
            else:
                self._deferred[name].append(index_spec(ix, n))
        return list(self._notes[name])

    def _exists(self, name: str) -> bool:
        got = self.command({"listCollections": 1, "filter": {"name": name}, "nameOnly": True})
        return bool(((got.get("cursor") or {}).get("firstBatch")) or [])

    def _build(self, name: str, spec: dict) -> bool:
        try:
            self.command({"createIndexes": name, "indexes": [spec]}, timeout=self.statement_timeout_s * 10)
            return True
        except QueryError as e:
            self._note(name, f"index left out ({spec['name']}): {str(e)[:160]}")
            return False

    def _name(self, table: str) -> str:
        """The collection's name as created, for a name compared in lower case."""
        return next((n for n in self._specs if n.lower() == str(table).lower()), table)

    def column_types(self, name: str) -> dict[str, str]:
        spec = self._specs.get(name) or {}
        return {f["name"]: str(f.get("type") or "String") for f in spec.get("fields") or []}

    def insert_statements(self, name: str, rows: int, columns: list[dict], types: dict[str, str], *, fixtures: list[dict] | None = None,
                          placed: dict | None = None, relations: list[dict] | None = None, **_more) -> list[str]:
        from ..datagen import REALISM
        from ..datagen_mongo import insert_statements
        notes: list[str] = []
        out = insert_statements(name, rows, columns, types, clock_ms=self.started_ms, fixtures=fixtures, placed=placed,
                                relations=relations, realism=tuple(getattr(self, "realism", REALISM)), array_max=self.array_max,
                                notes=notes)
        self._load_notes[name] = notes
        return out

    def load(self, name: str, statements: list[str]) -> None:
        rejected = 0
        for stmt in statements:
            got = self.ask(json.loads(stmt), timeout=self.statement_timeout_s * 10)
            rejected += int(got.get("rejected") or 0)
        if rejected:
            self._load_notes.setdefault(name, []).append(f"{rejected:,} generated documents broke a unique index and were not kept")

    def relation_maps(self, name: str, relations: list[dict]) -> list[dict]:
        """Each relation's parent keys, held by the harness; a child's field takes one of them by its document number."""
        out = []
        for rel in relations:
            mark = (rel["parent"], rel["parent_column"])
            if mark not in self._rel:
                rid = f"r{len(self._rel) + 1}"
                got = self.ask({"op": "relmap", "id": rid, "parent": rel["parent"], "key": rel["parent_column"]})
                self._rel[mark] = {"id": rid, "total": int(got.get("total") or 0)}
            out.append({"relation": rel, "column": rel["column"], "same": [], **self._rel[mark]})
            if rel.get("same_as_parent"):
                self._note(name, f"{rel['column']}: fields shared with the parent are not kept on MongoDB")
        return out

    def relation_check(self, name: str, prepared: list[dict]) -> list[dict]:
        return [{k: v for k, v in self.ask({"op": "relcheck", "id": p["id"], "coll": name, "column": p["column"]}).items() if k != "ok"}
                for p in prepared]

    def drop_relation_maps(self) -> None:
        self._rel = {}

    def finish_table(self, definition: dict) -> dict:
        name = definition["name"]
        built = sum(1 for spec in self._deferred.pop(name, []) if self._build(name, spec))
        out: dict = {"indexes_built_after_load": built}
        if self._notes.get(name):
            out["stripped"] = list(self._notes[name])
        if self._load_notes.get(name):
            out["generator_notes"] = list(self._load_notes[name])
        return out

    def table_stats(self, table: str) -> dict:
        got = self.ask({"op": "stats", "coll": table})
        return {k: got.get(k) for k in ("rows", "indexes", "bytes_on_disk", "heap_bytes", "index_bytes", "avg_bytes", "index_sizes")
                if got.get(k) is not None}

    def free_bytes(self) -> int:
        out = subprocess.run([self.runtime, "exec", self.name, "df", "-Pk", "/data/db"], capture_output=True, text=True).stdout.split("\n")
        try:
            return int(out[1].split()[3]) * 1024
        except (IndexError, ValueError):
            return 0

    def storage_bytes(self, tables: list[str], setup_sql: list[str]) -> int:
        return sum(int(self.table_stats(t).get("bytes_on_disk") or 0) for t in tables)

    # ---- variants: createIndexes commands, undone by name ---------------
    def apply_setup(self, statements: list[str]) -> None:
        for text in statements or []:
            cmd = json.loads(text) if isinstance(text, str) else text
            self.command(cmd, timeout=self.statement_timeout_s * 10)
            if "createIndexes" in cmd:
                self._created += [(cmd["createIndexes"], ix["name"]) for ix in cmd.get("indexes") or [] if ix.get("name")]

    def undo_setup(self, statements: list[str]) -> None:
        for coll, ix in self._created:
            try:
                self.command({"dropIndexes": coll, "index": ix})
            except QueryError:
                pass
        self._created = []

    # ---- measurement ----------------------------------------------------
    def _request(self, sql: str, params: dict | None, runs: int) -> dict:
        cmd = json.loads(sql) if isinstance(sql, str) else sql
        if "maxTimeMS" not in cmd and any(k in cmd for k in ("find", "aggregate", "distinct", "count")):
            cmd = {**cmd, "maxTimeMS": int(self.statement_timeout_s * 1000)}
        return {"op": "measure", "cmd": cmd, "params": params or {}, "runs": runs, "omit": self.omit_fields, "seed": 1}

    def measure(self, sql: str, params: dict | None = None, runs: int = 3) -> MongoMeasurement:
        m = MongoMeasurement(ok=False)
        try:
            got = self.ask(self._request(sql, params, runs), timeout=self.statement_timeout_s * (runs + 3))
        except QueryError as e:
            m.error = str(e)
            return m
        except ValueError as e:
            m.error = f"not a MongoDB command: {e}"
            return m
        m.ok = True
        m.read_rows = int(got.get("docs_examined") or 0)
        m.keys_examined = int(got.get("keys_examined") or 0)
        m.result_rows = int(got.get("returned") or 0)
        m.result_bytes = got.get("result_bytes")
        m.result_hash = str(got.get("result_hash") or "")
        m.runs = [float(x) for x in got.get("runs") or []]
        m.duration_ms = float(got.get("median_ms") or 0)
        m.blocking_sort = bool(got.get("blocking_sort"))
        m.sort_bytes = int(got.get("sort_bytes") or 0)
        m.sort_spilled = bool(got.get("sort_spilled"))
        m.collection_scan = bool(got.get("collection_scan"))
        m.stages = list(got.get("stages") or [])
        m.repeatable = bool(got.get("repeatable", True))
        m.bound = got.get("bound") or {}
        m.write = bool(got.get("write"))
        m.explain = (got.get("plan") or "") + (f"\n(documents examined {m.read_rows:,}, index keys examined {m.keys_examined:,}, "
                                                f"returned {m.result_rows:,}" + (f", in-memory sort of {m.sort_bytes:,} bytes" if m.blocking_sort else "") + ")")
        return m

    def measure_many(self, sql: str, plist: list[dict]) -> MongoMeasurement:
        """One command run once per parameter set (a loop's N commands), its counts summed."""
        total = MongoMeasurement(ok=True)
        for p in plist:
            m = self.measure(sql, p, 1)
            if not m.ok:
                total.ok, total.error = False, m.error
                break
            total.read_rows += m.read_rows
            total.keys_examined += m.keys_examined
            total.result_rows += m.result_rows
            total.duration_ms += m.duration_ms
        return total

    def rows(self, sql: str, params: dict | None = None) -> list[dict]:
        """The documents a read returns (extended JSON, relaxed), its run-time values bound as `measure` binds them."""
        req, out, at = {**self._request(sql, params, 1), "op": "rows"}, [], 0
        while at is not None:
            got = self.ask({**req, "from": at}, timeout=self.statement_timeout_s * 2)
            out += got.get("rows") or []
            at = got.get("next")
        return out

    def result_hash(self, sql: str, params: dict | None = None) -> str:
        m = self.measure(sql, params, 1)
        if not m.ok:
            raise QueryError(m.error)
        return m.result_hash

    def collection_hash(self, name: str) -> str:
        return str(self.ask({"op": "hash", "coll": name, "omit": self.omit_fields}).get("hash") or "")
