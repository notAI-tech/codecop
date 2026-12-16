"""The lead prover's harness: a replica of one code path (SQLite SQL, psql or mongosh JS; never repository
code) measured inside the SQLite, PostgreSQL or MongoDB sandbox. One fresh database per run.

Modes (`spec.mode`):
  concurrent  the program `sessions` times one after another (the serial reference), then `sessions` at once from a
              barrier, `repeats` times, before and after the fix. A concurrent end state equal to the end state of ANY
              order of the sessions run one after another is legal (more orders run only while a concurrent end state is
              unexplained, and only when the program reads `sid`: otherwise every order runs the same program). Bug
              shown: a concurrent end state no serial order gives. Fixed: every concurrent end state after the fix is one
              a serial order of the original gives, and the fix run serially ends as the original does.
  single      one run before and one after; `check` against `oracle` (the intended result, computed independently).
  size        one run per size; before differs from the oracle at some size, after equals it at every size, and both
              agree where before was right.
A retry the code itself makes (`retry_states`, `max_attempts`) is part of every session. Caller outcomes (`OUTCOME
<word>` or the SQLSTATE) and attempts are recorded and shown; they never decide.
"""

from __future__ import annotations

import itertools
import json
import math
import random
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

FILES = ("schema", "seed", "before", "after", "check", "after_schema", "oracle")
MODES = ("concurrent", "single", "size")
ISOLATION = ("read committed", "repeatable read", "serializable", "read uncommitted")
STATE = re.compile(r"^(?:[0-9A-Z]{5}|\w{1,60})$")
BROKEN = ("error", "timeout", "SyntaxError", "ReferenceError", "TypeError", "MongoshInvalidInputError")


class ReplicaError(RuntimeError):
    """A replica file did not run (schema, seed, check or oracle): the replica could not be built as written."""


def spec_of(raw: dict, settings: dict) -> dict:
    """The replica's spec with every number inside the `[hunt]` settings: sessions up to prove_sessions_max, the
    code's own retries, sizes as whole numbers."""
    raw = raw if isinstance(raw, dict) else {}
    mode = raw.get("mode") if raw.get("mode") in MODES else "concurrent"
    iso = str(raw.get("isolation") or "read committed").lower().replace("_", " ").strip()
    engine = raw.get("engine") if raw.get("engine") in ("sqlite", "mongodb") else "postgres"
    if engine == "sqlite":
        iso = "serializable"
    out = {"engine": engine, "mode": mode,
           "sessions": max(2, min(int(_num(raw.get("sessions"), 2)), int(settings["prove_sessions_max"]))) if mode == "concurrent" else 1,
           "repeats": max(1, min(int(_num(raw.get("repeats"), 3)), int(settings["prove_repeats"]))),
           "gap_ms": max(0.0, min(_num(raw.get("gap_ms"), 20), 5000.0)),
           "isolation": iso if iso in ISOLATION else "read committed",
           "retry_states": [str(s) for s in raw.get("retry_states") or [] if STATE.match(str(s))][:12],
           "max_attempts": max(1, min(int(_num(raw.get("max_attempts"), 1)), int(settings["prove_max_attempts"]))),
           "sizes": [int(s) for s in raw.get("sizes") or [] if isinstance(s, (int, float)) and not isinstance(s, bool) and s >= 0][:12],
           "assumptions": [str(a)[:300] for a in raw.get("assumptions") or [] if str(a).strip()][:20]}
    if mode == "size" and not out["sizes"]:
        out["sizes"] = [0]
    return out


def _num(v, default: float) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else float(default)


def _sh(args: list[str], inp: str | None = None, timeout: float = 300) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=inp, capture_output=True, text=True, timeout=timeout)


class Pg:
    """psql inside the transaction kind's PgSandbox container (the stock postgres image ships it)."""
    ext = "sql"

    def __init__(self, sandbox, spec: dict):
        self.rt, self.name, self.iso, self.n = sandbox.runtime, sandbox.name, spec["isolation"], 0

    def _admin(self, sql: str) -> subprocess.CompletedProcess:
        return _sh([self.rt, "exec", self.name, "psql", "-X", "-U", "postgres", "-qAt", "-c", sql], timeout=120)

    def create(self) -> str:
        self.n += 1
        db = f"replica{self.n}"
        self._admin(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        r = self._admin(f"CREATE DATABASE {db}")
        if r.returncode:
            raise ReplicaError(f"could not create a database: {r.stderr.strip()[:200]}")
        return db

    def drop(self, db: str) -> None:
        self._admin(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")

    def barrier(self, db: str, s: float) -> str:
        return _sh([self.rt, "exec", self.name, "psql", "-X", "-U", "postgres", "-d", db, "-qAt", "-c",
                    f"SELECT (clock_timestamp() + interval '{float(s):.3f} s')::text"], timeout=60).stdout.strip()

    def run(self, db: str, text: str, var: dict, barrier: str = "", timeout: float = 300) -> dict:
        head = "\\set VERBOSITY verbose\n\\set ON_ERROR_STOP 1\n"
        if barrier:
            head += f"SELECT pg_sleep_until('{barrier}'::timestamptz) \\g /dev/null\n"
        args = [self.rt, "exec", "-i", "-e", "PGOPTIONS=-c default_transaction_isolation=" + self.iso.replace(" ", "\\ "),
                self.name, "psql", "-X", "-U", "postgres", "-d", db, "-qAt"]
        for k, v in var.items():
            args += ["-v", f"{k}={v}"]
        t0 = time.monotonic()
        try:
            r = _sh(args, head + text, timeout)
        except subprocess.TimeoutExpired:
            return {"rc": 124, "state": "timeout", "out": "", "err": "timeout", "s": time.monotonic() - t0}
        m = re.search(r"ERROR:\s+([0-9A-Z]{5}):", r.stderr)
        return {"rc": r.returncode, "state": m.group(1) if m else ("error" if r.returncode else "ok"), "out": r.stdout,
                "err": r.stderr[-400:], "s": time.monotonic() - t0}


class Mongo:
    """mongosh inside the MongoDB engine sandbox, started as a one-node replica set (transactions need one)."""
    ext = "js"

    def __init__(self, sandbox, spec: dict):
        self.rt, self.name, self.n = sandbox.runtime, sandbox.name, 0

    def _url(self, db: str) -> str:
        return f"mongodb://127.0.0.1:27017/{db}?replicaSet=rs0"

    def create(self) -> str:
        self.n += 1
        db = f"replica{self.n}"
        self.drop(db)
        return db

    def drop(self, db: str) -> None:
        _sh([self.rt, "exec", self.name, "mongosh", "--quiet", "--norc", self._url(db), "--eval", "db.dropDatabase()"], timeout=60)

    def barrier(self, db: str, s: float) -> str:
        now = _sh([self.rt, "exec", self.name, "mongosh", "--quiet", "--norc", "--eval", "Date.now()"], timeout=60).stdout.strip()
        return str(int(now.splitlines()[-1]) + int(s * 1000)) if now and now.splitlines()[-1].isdigit() else str(int(time.time() * 1000 + s * 1000))

    def run(self, db: str, text: str, var: dict, barrier: str = "", timeout: float = 300) -> dict:
        head = "".join(f"const {k} = {json.dumps(v)};\n" for k, v in var.items())
        if barrier:
            head += f"while (Date.now() < {int(barrier)}) {{ sleep(5); }}\n"
        name = f"/tmp/replica{time.monotonic_ns()}_{int(var.get('sid') or 0)}.js"
        t0 = time.monotonic()
        try:
            r = _sh([self.rt, "exec", "-i", self.name, "sh", "-c",
                     f"cat > {name} && mongosh --quiet --norc '{self._url(db)}' {name}; rc=$?; rm -f {name}; exit $rc"], head + text + "\n", timeout)
        except subprocess.TimeoutExpired:
            return {"rc": 124, "state": "timeout", "out": "", "err": "timeout", "s": time.monotonic() - t0}
        err = r.stderr + ("" if r.returncode == 0 else r.stdout[-400:])
        if re.search(r"Write ?[Cc]onflict", err):
            err = "WriteConflict " + err
        m = re.search(r"(WriteConflict)|MongoServerError\[(\w+)\]|codeName: '(\w+)'|(\w+Error)", err)
        ok = r.returncode == 0 and "Error" not in r.stderr
        return {"rc": r.returncode, "state": "ok" if ok else (next(g for g in m.groups() if g) if m else "error"), "out": r.stdout,
                "err": err[-400:], "s": time.monotonic() - t0}


def engine_for(spec: dict, pg=None, mongo=None, *, root=None):
    if spec["engine"] == "sqlite":
        from .sqlite_replica import SQLiteSandbox
        return SQLiteSandbox(root)
    return Mongo(mongo, spec) if spec["engine"] == "mongodb" else Pg(pg, spec)


# --- runs ---------------------------------------------------------------------------------------------------------------

def _outcome(r: dict) -> str:
    marks = re.findall(r"^OUTCOME (\S+)", r["out"], re.M)
    return marks[-1] if marks and r["state"] == "ok" else r["state"]


def _tally(rs: list[dict]) -> dict:
    out: dict = {}
    for r in rs:
        o = _outcome(r)
        out[o] = out.get(o, 0) + 1
    return dict(sorted(out.items()))


def _session(eng, spec: dict, prog: str, db: str, var: dict, barrier: str, timeout: float) -> dict:
    retry = set(spec["retry_states"])
    attempt = 0
    for attempt in range(spec["max_attempts"]):
        r = eng.run(db, prog, var, barrier if attempt == 0 else "", timeout)
        if r["state"] not in retry:
            break
    r["attempts"] = attempt + 1
    return r


def _prepare(eng, files: dict, db: str, variant: str, var: dict, timeout: float) -> None:
    for k in ("schema", "seed") + (("after_schema",) if variant == "after" else ()):
        if files.get(k):
            r = eng.run(db, files[k], var, "", timeout)
            if r["state"] != "ok":
                raise ReplicaError(f"{k} ({variant}) failed: {r['err'][-300:]}")


def _read(eng, files: dict, db: str, var: dict, key: str, timeout: float) -> str:
    if hasattr(eng, "read_one"):
        return eng.read_one(db, files[key], var, timeout)
    r = eng.run(db, files[key], var, "", timeout)
    if r["state"] != "ok":
        raise ReplicaError(f"{key} failed: {r['err'][-300:]}")
    return r["out"].strip()[:2000]


SID = re.compile(r"\bsid\b")


def orders(n: int, cap: int) -> tuple[list[tuple[int, ...]], int]:
    """The serial orders of sessions 1..n to compare with (the identity first, then the reverse, then the rest; past `cap`
    a fixed sample), and how many orders there are."""
    ident = tuple(range(1, n + 1))
    total = math.factorial(n)
    if total <= max(cap, 1):
        return [ident] + [o for o in itertools.permutations(ident) if o != ident], total
    out, seen, rnd = [ident, ident[::-1]], {ident, ident[::-1]}, random.Random(n)
    for _ in range(cap * 20):
        if len(out) >= cap:
            break
        o = list(ident)
        rnd.shuffle(o)
        if tuple(o) not in seen:
            seen.add(tuple(o))
            out.append(tuple(o))
    return out[:max(cap, 1)], total


def concurrent_verdict(legal: set, serial_before: str, serial_after: str, before: list[str], after: list[str]) -> dict:
    """A concurrent replica's verdict. `legal`: the end states of the serial orders run (the identity's is `serial_before`).
    A concurrent end state some serial order gives is not a bug."""
    shows = sum(s not in legal for s in before)
    gone = sum(s in legal for s in after)
    return {"bug_shown": shows > 0, "shown_in": f"{shows}/{len(before)}", "after_equals_serial": f"{gone}/{len(after)}",
            "fixed": gone == len(after), "same_serial": serial_after == serial_before,
            "proven": shows > 0 and gone == len(after) and serial_after == serial_before}


def run_variant(eng, spec: dict, files: dict, variant: str, sessions: int, size, concurrent: bool, timeout: float,
                order: tuple[int, ...] | None = None) -> dict:
    gap = spec["gap_ms"] / 1000
    var = {"sid": 0, "n": sessions, "gap": gap, "size": size if size is not None else 0}
    db = eng.create()
    try:
        _prepare(eng, files, db, variant, var, timeout)
        # the intended result from the seeded data, read before the program runs: a program that advances what the
        # oracle counts (a due date it moves on) must not change the expected answer
        oracle = _read(eng, files, db, var, "oracle", timeout) if files.get("oracle") else None
        t0 = time.monotonic()
        if concurrent:
            barrier = eng.barrier(db, 2.0 + sessions * 0.05)
            with ThreadPoolExecutor(sessions) as ex:
                rs = list(ex.map(lambda i: _session(eng, spec, files[variant], db, {**var, "sid": i}, barrier, timeout), range(1, sessions + 1)))
        else:
            rs = [_session(eng, spec, files[variant], db, {**var, "sid": i}, "", timeout) for i in (order or range(1, sessions + 1))]
        if spec["engine"] == "sqlite":
            # A partial transaction or a busy database must not look like a wrong end state.
            for r in rs:
                if r["state"] != "ok":
                    raise ReplicaError(f"{variant}: {r['state']}: {r['err'][:250]}")
        wall = time.monotonic() - t0
        state = _read(eng, files, db, var, "check", timeout)
    finally:
        eng.drop(db)
    return {"state": state, "oracle": oracle, "outcomes": _tally(rs), "attempts": sum(r["attempts"] for r in rs), "wall_s": round(wall, 2),
            "errors": [r["err"][-200:] for r in rs if r["state"] not in ("ok",)][:2]}


def smoke(eng, spec: dict, files: dict, timeout: float = 120) -> str:
    """The serial runs only (a few sessions, the first size), before and after: "" when every file runs, else the error
    text the prover's repair call gets. The concurrent measurement is never shown to the prover."""
    missing = [k for k in ("schema", "before", "after", "check") if not (files.get(k) or "").strip()]
    if spec["mode"] != "concurrent" and not (files.get("oracle") or "").strip():
        missing.append("oracle")
    if missing:
        return "missing file(s): " + ", ".join(missing)
    if hasattr(eng, "isolated"):
        return eng.isolated("smoke", spec, files, timeout)
    n = min(spec["sessions"], 3)
    probs = []
    for variant in ("before", "after"):
        try:
            got = run_variant(eng, spec, files, variant, n, (spec["sizes"] or [None])[0], False, timeout)
            if got["state"] == "":
                probs.append(f"{variant}: check printed nothing")
            # the replica's own mistakes (syntax, an undefined name, a psql error, a hang), not the database refusing
            broken = [o for o in got["outcomes"] if o in BROKEN or o.startswith("42")]
            if broken and got["errors"]:
                probs.append(f"{variant}: a serial run stopped on {broken[0]}: {got['errors'][0]}")
        except ReplicaError as e:
            probs.append(f"{variant}: {e}")
    return "\n".join(probs)


def measure(eng, spec: dict, files: dict, deadline: float | None = None, timeout: float = 300, max_orders: int = 24) -> dict:
    """The measurement (module docstring). Returns {mode, runs, verdict{bug_shown, fixed, same_serial, proven, ...},
    seconds}; a file that does not run ends {verdict: {could_not_run}}. `max_orders` ([hunt] prove_serial_orders): the
    most serial orders compared; past it a fixed sample, and runs.orders says how many of how many."""
    t0 = time.monotonic()
    res: dict = {"mode": spec["mode"], "engine": spec["engine"]}

    def left() -> float:
        if deadline is not None and time.monotonic() > deadline:
            raise ReplicaError("the lead's time ([hunt] prove_seconds) ran out")
        return timeout if deadline is None else max(5.0, min(timeout, deadline - time.monotonic()))
    try:
        if hasattr(eng, "isolated"):
            return eng.isolated("measure", spec, files, left(), max_orders)
        if spec["mode"] == "concurrent":
            n, reps = spec["sessions"], spec["repeats"]
            sb = run_variant(eng, spec, files, "before", n, None, False, left())
            sa = run_variant(eng, spec, files, "after", n, None, False, left())
            cb = [run_variant(eng, spec, files, "before", n, None, True, left()) for _ in range(reps)]
            ca = [run_variant(eng, spec, files, "after", n, None, True, left()) for _ in range(reps)]
            legal = {sb["state"]}
            need = {r["state"] for r in cb + ca} - legal
            # any order of the sessions run one after another is a legal outcome: more orders run while a concurrent end
            # state is unexplained; a program that never reads `sid` is the same program in every order
            todo, total = orders(n, max_orders) if SID.search(files.get("before") or "") else ([tuple(range(1, n + 1))], 1)
            more, timed_out = [], False
            for o in todo[1:]:
                if not need:
                    break
                if deadline is not None and deadline - time.monotonic() < 10:
                    timed_out = True        # the lead's time is nearly out: judged on the orders compared, and said so
                    break
                got = run_variant(eng, spec, files, "before", n, None, False, left(), order=o)
                more.append({"order": list(o), "state": got["state"], "outcomes": got["outcomes"]})
                legal.add(got["state"])
                need -= legal
            res["runs"] = {"serial_before": sb, "serial_after": sa, "concurrent_before": cb, "concurrent_after": ca, "serial_orders": more,
                           "orders": {"compared": 1 + len(more), "total": total, "sampled": len(todo) < total or timed_out,
                                      "legal": sorted(legal), **({"stopped": "time ([hunt] prove_seconds)"} if timed_out else {})}}
            res["verdict"] = concurrent_verdict(legal, sb["state"], sa["state"], [r["state"] for r in cb], [r["state"] for r in ca])
        else:
            rows = []
            for s in spec["sizes"] if spec["mode"] == "size" else [None]:
                b = run_variant(eng, spec, files, "before", 1, s, False, left())
                a = run_variant(eng, spec, files, "after", 1, s, False, left())
                if spec["engine"] == "sqlite" and b["oracle"] != a["oracle"]:
                    raise ReplicaError("SQLite oracle changed between the two seeded runs")
                rows.append({"size": s, "before": b, "after": a, "before_ok": b["state"] == b["oracle"], "after_ok": a["state"] == a["oracle"]})
            res["runs"] = {"sizes": rows}
            shows = [r["size"] for r in rows if not r["before_ok"]]
            fixed = all(r["after_ok"] for r in rows)
            same = all(r["after"]["state"] == r["before"]["state"] for r in rows if r["before_ok"])
            res["verdict"] = {"bug_shown": bool(shows), "shown_at": shows, "fixed": fixed, "same_serial": same,
                              "proven": bool(shows) and fixed and same}
    except (ReplicaError, subprocess.SubprocessError, OSError) as e:
        res["verdict"] = {"bug_shown": False, "proven": False, "could_not_run": str(e)[:400]}
    res["seconds"] = round(time.monotonic() - t0, 1)
    return res


def numbers(res: dict) -> tuple[str, str]:
    """(before, after) in words for the finding and the leads list: the end states the sandbox printed."""
    runs = res.get("runs") or {}
    if res.get("mode") == "concurrent" and runs:
        sb = " or ".join((runs.get("orders") or {}).get("legal") or [runs["serial_before"]["state"]])
        cb = [r["state"] for r in runs["concurrent_before"]]
        ca = [r["state"] for r in runs["concurrent_after"]]
        pick = lambda xs: max(set(xs), key=xs.count)  # noqa: E731 -- the most common end state of the repeats
        # what the callers saw, beside the end state, when it differs from the serial run's (shown, never judged)
        said = lambda r: ", ".join(f"{k} {v}" for k, v in r["outcomes"].items())  # noqa: E731
        sbo, cbo, cao = runs["serial_before"], runs["concurrent_before"][0], runs["concurrent_after"][0]
        differ = any(r["outcomes"] != sbo["outcomes"] or r["attempts"] != sbo["attempts"] for r in (cbo, cao))
        tail = (lambda r: f" (callers: {said(r)}; {r['attempts']} attempts)") if differ else (lambda r: "")
        return f"one at a time: {sb}{tail(sbo)}; at once: {pick(cb)}{tail(cbo)}", f"at once: {pick(ca)}{tail(cao)}"
    rows = runs.get("sizes") or []
    bad = next((r for r in rows if not r["before_ok"]), rows[0] if rows else None)
    if not bad:
        return "", ""
    at = f" at size {bad['size']}" if bad.get("size") is not None else ""
    return f"{bad['before']['state']}{at} (intended: {bad['before']['oracle']})", f"{bad['after']['state']}{at}"
