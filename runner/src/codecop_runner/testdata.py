"""Saved test data on a runner: the sandbox databases a repository's scans generated, kept between jobs.

One saved copy per repository and engine: a volume labelled codecop.role=testdata (no job label, so job cleanup and
recovery leave it) and its record in the work directory (<work_dir>/testdata/<runner>/<repo>/database-<engine>.json;
the record is the CLI's own, see the CLI's testdata.py). A volume is a saved copy only once its record names it.

Per job (scan, pr_scan and assist, unless the job document's test_data.enabled is false; an assist job only reads):

  before the scan   the worker creates one job volume per engine (labels of the job's sandboxes, so the Docker filter
                    lets the CLI mount it and job cleanup removes it) and copies the saved copy into it (cp -a in a
                    container with no network), then writes the saved records into /out/.testdata-saved. The CLI gets
                    CODECOP_TESTDATA=hosted and the volume names; it reuses tables by key, never the saved copy itself.
  after the scan    the CLI wrote /out/testdata/database-<engine>.json. After a default-branch scan whose tables
                    changed (and which fits the budgets) the job volume is copied into a new saved volume, the record
                    then names it, and the old saved volume is removed. A pull request's job only reads.
  a job that dies   its job volume goes with the job's cleanup; the saved copy was never mounted by it.

The sweep removes saved copies idle past their max_idle_days, over their repository budget, over the runner's own
budget (least recently used first), the ones the console asked to remove, and volumes no record names.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import tarfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import docker as dk

log = logging.getLogger("codecop_runner.testdata")

ENGINES = ("postgres", "clickhouse")
ROLE = "testdata"
ID_LABEL = "codecop.testdata.id"
SAVED_DIR = "/out/.testdata-saved"
GIB = 2**30
DEFAULTS = {"enabled": True, "repo_budget_bytes": 50 * GIB, "org_budget_bytes": 200 * GIB, "max_idle_days": 30}
LOCKS: dict[str, threading.Lock] = {}
_LOCK = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def safe(text: str, n: int = 60) -> str:
    import re
    return re.sub(r"[^a-zA-Z0-9_.-]", "-", str(text))[:n].strip("-.") or "x"


def repo_lock(key: str) -> threading.Lock:
    with _LOCK:
        return LOCKS.setdefault(key, threading.Lock())


def record_id(runner_key: str, repo_key: str, kind: str, engine: str) -> str:
    return "td_" + hashlib.sha256(f"{runner_key}|{repo_key}|{kind}|{engine}".encode()).hexdigest()[:12]


class Store:
    """The saved records of one runner, in its work directory."""

    def __init__(self, work_path: Path, runner_key: str):
        self.root = Path(work_path).expanduser() / "testdata" / safe(runner_key, 80)
        self.runner_key = runner_key

    def path(self, repo_key: str, engine: str) -> Path:
        return self.root / safe(repo_key) / f"database-{engine}.json"

    def read(self, repo_key: str, engine: str) -> dict | None:
        return self._read(self.path(repo_key, engine))

    @staticmethod
    def _read(p: Path) -> dict | None:
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            return None
        return rec if isinstance(rec, dict) else None

    def write(self, repo_key: str, engine: str, rec: dict) -> None:
        p = self.path(repo_key, engine)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=1, sort_keys=True, default=str))
        tmp.replace(p)

    def remove(self, repo_key: str, engine: str) -> None:
        try:
            self.path(repo_key, engine).unlink()
        except OSError:
            pass

    def all(self) -> list[tuple[str, str, dict]]:
        out = []
        if not self.root.is_dir():
            return out
        for p in sorted(self.root.glob("*/*.json")):
            rec = self._read(p)
            if rec:
                out.append((p.parent.name, p.stem.split("-", 1)[1] if p.stem.startswith("database-") else "", rec))
        return out

    def write_other(self, repo_key: str, name: str, rec: dict) -> None:
        """A record of a kind with no volume (regex_inputs): metadata only."""
        p = self.root / safe(repo_key) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rec, indent=1, sort_keys=True, default=str))


FILL_PUBLIC = ("target_rows", "pass", "fraction", "stopped", "stopped_detail", "measured", "large_tenant", "sizes")


def _fill(f) -> dict:
    """One table's fill facts as the CLI's record holds them (testdata.public_fill there): counts and reason codes."""
    return {k: f.get(k) for k in FILL_PUBLIC if f.get(k) is not None} if isinstance(f, dict) else {}


def _planned(entry: dict):
    ms = entry.get("memory_scaled") or {}
    return entry.get("planned_rows") or entry.get("reduced_from") or ms.get("rows_planned") or entry.get("target_rows") or None


def public(rec: dict, repo_id=None) -> dict:
    """The record as the console gets it: metadata only (no table entries, no sandbox state, no volume name). Each
    table carries what the run filled it to (target rows, the bench and size, why it stopped short, how many measured
    statements read it); `not_loaded` names the tables read but never loaded, and why."""
    fill = rec.get("fill") if isinstance(rec.get("fill"), dict) else {}
    tables = [{"name": n, "rows": int(t.get("rows") or 0), "bytes": int(t.get("bytes") or 0),
               "key": hashlib.sha256(str(t.get("key") or "").encode()).hexdigest()[:16] if t.get("key") else "",
               "reused": bool(t.get("reused")), **_fill(fill.get(n)),
               "target_rows": t.get("target_rows") or (fill.get(n) or {}).get("target_rows")}
              for n, t in sorted((rec.get("tables") or {}).items())]
    # other sizes of the same tables (the free pass and the proof load different row counts), kept beside them
    tables += [{"name": p.get("name", ""), "rows": int(p.get("rows") or 0), "bytes": int(p.get("bytes") or 0),
                "key": hashlib.sha256(str(k).encode()).hexdigest()[:16], "target_rows": _planned(p.get("entry") or {}),
                "reused": False, "other_size": True}
               for k, p in sorted((rec.get("parked") or {}).items(), key=lambda kv: (kv[1].get("name", ""), kv[1].get("rows", 0)))]
    held = {t["name"] for t in tables}
    # filled in the run, not in a saved copy (not sealed, or not kept)
    tables += [{"name": n, "rows": int(f.get("rows") or 0), "bytes": int(f.get("bytes") or 0), "key": "", "reused": False,
                "kept": False, **_fill(f)} for n, f in sorted(fill.items()) if n not in held and isinstance(f, dict)]
    keep = ("id", "kind", "engine", "engine_version", "server_version", "image", "image_digest", "generator_version",
            "data_clock", "location", "place", "state", "state_reason", "created", "sealed_at", "last_used_at", "uses",
            "size_bytes", "last_run")
    out = {k: rec.get(k) for k in keep}
    out.update(tables=tables[:2000], items=int(rec.get("items") or 0),
               targets=rec.get("targets") or {"tables": {}, "scale": None}, kind=rec.get("kind") or "database",
               not_loaded=[{"name": n, **{k: v for k, v in (x or {}).items() if k in ("reason", "detail", "statements")}}
                           for n, x in sorted((rec.get("not_loaded") or {}).items())][:2000])
    if repo_id is not None:
        out["repo_id"] = repo_id
    return out


# The out dirs a scan writes records in: /out (one engine) and /out/<engine> (a scan of several engines, one dir per
# engine the CLI knows, including the ones with no saved copy: their run may start a PostgreSQL sandbox of its own).
OUT_DIRS = ("",) + ENGINES + ("sqlite", "mongodb")


def read_records(docker: dk.Docker, reader: str) -> dict[str, bytes]:
    """{file name: bytes} of the records the scan wrote, read from each out dir's testdata/ only (never the whole out
    volume: a large one was cut at the copy's byte cap). A database record is taken from its own engine's dir first
    (/out/clickhouse/testdata/database-clickhouse.json), then /out/testdata, then another engine's dir."""
    found: dict[str, list[tuple[int, bytes]]] = {}
    for d in OUT_DIRS:
        base = f"/out/{d}/testdata" if d else "/out/testdata"
        for path, data in docker.copy_out(reader, base).items():
            name = path.split("/")[-1]
            if not name.endswith(".json") or name.startswith("."):
                continue
            own = 0 if d and name == f"database-{d}.json" else 1 if not d else 2
            found.setdefault(name, []).append((own, data))
    return {name: min(got, key=lambda x: x[0])[1] for name, got in found.items()}


def volume_bytes(docker: dk.Docker, volume: str, image: str) -> int:
    proc = docker.run("run", "--rm", "--network", "none", "--user", "0:0", "--label", f"{dk.LABEL}=1", "--label", f"{dk.ROLE_LABEL}=probe",
                      "-v", f"{volume}:/v:ro", "--entrypoint", "du", image, "-sk", "/v", check=False, timeout=1800)
    try:
        return int((proc.stdout or "0").split()[0]) * 1024
    except (ValueError, IndexError):
        return 0


def copy_volume(docker: dk.Docker, src: str, dst: str, image: str, labels: dict) -> tuple[bool, float, str]:
    """cp -a of every file of src into dst, in a container of `image` with no network (owners and modes kept)."""
    began = time.monotonic()
    args = ["run", "--rm", "--network", "none", "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CHOWN",
            "--cap-add", "FOWNER", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FSETID", "--security-opt", "no-new-privileges",
            "--cpus", "1", "--memory", "512m"]
    for k, v in labels.items():
        args += ["--label", f"{k}={v}"]
    args += ["-v", f"{src}:/from:ro", "-v", f"{dst}:/to", "--entrypoint", "cp", image, "-a", "/from/.", "/to/"]
    proc = docker.run(*args, check=False, timeout=7200)
    return proc.returncode == 0, round(time.monotonic() - began, 2), (proc.stderr or "").strip()[:300]


def settings_of(job: dict) -> dict:
    td = job.get("test_data") if isinstance(job.get("test_data"), dict) else {}
    out = {**DEFAULTS, "seal": None, "refresh": False, "targets": {}, "org_used_bytes": 0}
    for k in ("enabled", "seal", "refresh"):
        if isinstance(td.get(k), bool):
            out[k] = td[k]
    for k in ("repo_budget_bytes", "org_budget_bytes", "org_used_bytes", "max_idle_days"):
        if isinstance(td.get(k), (int, float)) and not isinstance(td.get(k), bool) and td[k] >= 0:
            out[k] = int(td[k])
    if isinstance(td.get("targets"), dict):
        out["targets"] = {e: t for e, t in td["targets"].items() if e in ENGINES and isinstance(t, dict)}
    return out


class JobTestData:
    """One job's use of the repository's saved test data."""

    def __init__(self, ctx, store: Store, runner_budget_bytes: int = 0, place: str = ""):
        self.ctx, self.store, self.runner_budget = ctx, store, int(runner_budget_bytes or 0)
        job = ctx.job
        repo = job.get("repo") or {}
        self.repo_id = repo.get("id")
        self.repo_key = str(repo.get("id") or repo.get("full_name") or "")
        self.place = place
        self.settings = settings_of(job)
        default_branch = repo.get("default_branch") or ""
        ref = job.get("ref") or ""
        on_default = ref in ("", "HEAD", default_branch, f"refs/heads/{default_branch}")
        if self.settings["seal"] is None:
            self.settings["seal"] = job.get("kind") == "scan" and on_default
        if job.get("kind") == "assist":
            self.settings["seal"] = False       # a query check reads the saved copy, never replaces it
        self.volumes: dict[str, str] = {}
        self.copied: dict[str, dict] = {}
        self.report: list[dict] = []
        self.events: list[str] = []

    def applies(self) -> bool:
        return bool(self.repo_key) and self.ctx.job.get("kind") in ("scan", "pr_scan", "assist") and self.settings["enabled"]

    def _labels(self, role: str) -> dict:
        return {**self.ctx.labels, dk.ROLE_LABEL: role}

    # ---- before the scan -------------------------------------------------------------------------------------
    def before_scan(self) -> dict[str, str]:
        """Job volumes (copies of the saved copies) and the env that tells the CLI about them."""
        if not self.applies():
            return {}
        ctx = self.ctx
        handed: dict[str, dict] = {}
        with repo_lock(self.repo_key):
            self.sweep_repo()
            for engine in ENGINES:
                vol = f"qj-{ctx.id}-td-{engine}"
                # the job's sandbox label set: the filter lets the CLI mount it, cleanup removes it with the job
                ctx.docker.volume_create(vol, self._labels("sandbox"))
                self.volumes[engine] = vol
                saved = self.store.read(self.repo_key, engine)
                usable = (saved and saved.get("state") == "sealed" and saved.get("volume")
                          and ctx.docker.exists("volume", saved["volume"]) and not self.settings["refresh"])
                targets = self.settings["targets"].get(engine)
                if usable:
                    ok, secs, err = copy_volume(ctx.docker, saved["volume"], vol, ctx.image, self._labels("copy"))
                    self.copied[engine] = {"ok": ok, "s": secs, "bytes": int(saved.get("size_bytes") or 0), "error": err}
                    ctx.sink.event("scan", "testdata.copied" if ok else "testdata.fallback", status="progress" if ok else "failed",
                                   message=(f"{engine}: saved test data copied, {int(saved.get('size_bytes') or 0) / 1e6:,.0f} MB "
                                            f"in {secs:.1f}s" if ok else f"{engine}: could not copy the saved test data ({err}); "
                                            "the scan loads from empty"),
                                   data={"engine": engine, "id": saved.get("id"), "bytes": self.copied[engine]["bytes"], "s": secs})
                    rec = {k: v for k, v in saved.items() if k != "volume"}
                    rec["copied"] = self.copied[engine]
                    if targets is not None:
                        rec["targets"] = targets
                    handed[engine] = rec
                elif targets:
                    handed[engine] = {"schema": 1, "kind": "database", "engine": engine, "state": "building", "targets": targets}
            if handed:
                self._write_out(handed)
        env = {"CODECOP_TESTDATA": "hosted", "CODECOP_TESTDATA_SAVED": SAVED_DIR, "CODECOP_TESTDATA_RUN": ctx.job["id"],
               "CODECOP_TESTDATA_SEAL": "1" if self.settings["seal"] else "0"}
        for engine, vol in self.volumes.items():
            env[f"CODECOP_TESTDATA_VOLUME_{engine.upper()}"] = vol
        return env

    def _write_out(self, records: dict[str, dict]) -> None:
        """The saved records into the out volume (/out/.testdata-saved), through the archive API: nothing runs."""
        ctx = self.ctx
        name = ctx.cname("tdseed")
        ctx.docker.run("rm", "-f", name, check=False)
        args = ["create", "--name", name, "--network", "none"]
        for k, v in self._labels("reader").items():
            args += ["--label", f"{k}={v}"]
        ctx.docker.run(*args, "-v", f"{ctx.volumes['out']}:/out", ctx.image, "true")
        ctx.containers.append(name)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            d = tarfile.TarInfo(".testdata-saved")
            d.type, d.mode, d.uid, d.gid, d.mtime = tarfile.DIRTYPE, 0o755, 10001, 10001, int(time.time())
            tar.addfile(d)
            for engine, rec in records.items():
                data = json.dumps(rec, default=str).encode()
                info = tarfile.TarInfo(f".testdata-saved/database-{engine}.json")
                info.size, info.mode, info.uid, info.gid, info.mtime = len(data), 0o644, 10001, 10001, int(time.time())
                tar.addfile(info, io.BytesIO(data))
        ctx.docker.run("cp", "-a", "-", f"{name}:/out", input=buf.getvalue(), text=False, check=False, timeout=300)

    # ---- after the scan --------------------------------------------------------------------------------------
    def after_scan(self, ok: bool) -> list[dict]:
        """Read what the CLI wrote, keep a newly sealed copy, update the records; the public records for the console."""
        if not self.applies() or not self.volumes:
            return []
        ctx = self.ctx
        files = read_records(ctx.docker, ctx.reader()) if ok else {}
        with repo_lock(self.repo_key):
            for engine in ENGINES:
                raw = files.get(f"database-{engine}.json")
                try:
                    got = json.loads(raw) if raw else None
                except ValueError:
                    got = None
                if not isinstance(got, dict) or got.get("run") != ctx.job["id"]:
                    continue        # this job's scan did not use this engine (or wrote nothing): the saved copy stays
                saved = self.store.read(self.repo_key, engine)
                rec = self._keep(engine, got, saved)
                if rec:
                    self.report.append(public(rec, self.repo_id))
            try:
                rx = json.loads(files.get("regex_inputs.json") or b"null")
            except ValueError:
                rx = None
            if isinstance(rx, dict) and rx.get("run") == ctx.job["id"] and self.settings["seal"]:
                rx = {**{k: v for k, v in rx.items() if k != "sets"}, "id": record_id(self.store.runner_key, self.repo_key, "regex_inputs", ""),
                      "place": self.place, "repo_id": self.repo_id, "max_idle_days": self.settings["max_idle_days"]}
                self.store.write_other(self.repo_key, "regex_inputs.json", rx)
                self.report.append(public(rx, self.repo_id))
        return self.report

    def _keep(self, engine: str, got: dict, saved: dict | None) -> dict | None:
        ctx, s = self.ctx, self.settings
        rid = record_id(self.store.runner_key, self.repo_key, "database", engine)
        base = {"id": rid, "place": self.place, "repo_id": self.repo_id, "max_idle_days": s["max_idle_days"],
                "repo_budget_bytes": s["repo_budget_bytes"]}
        sealed_now = got.get("state") == "sealed" and got.get("changed") and s["seal"]
        if not sealed_now:
            if not saved or not saved.get("volume"):
                # nothing saved for this engine: the record still says what the run filled and why it was not kept (a
                # metadata record, no volume; the sweep removes it when idle)
                if not s["seal"] or (not got.get("fill") and not got.get("state_reason")):
                    return None         # a pull request's job only reads; a record that says nothing is not kept
                rec = {**{k: v for k, v in got.items() if k not in ("volume", "copied")}, **base, "volume": "",
                       "state": "building" if got.get("state") not in ("building", "blocked") else got["state"],
                       "last_used_at": now_iso(),
                       "last_run": {**(got.get("last_run") or {}), "job_id": ctx.job["id"], "kind": ctx.job.get("kind")}}
                self.store.write(self.repo_key, engine, rec)
                return rec
            if not saved.get("size_bytes") and saved.get("volume"):
                saved = {**saved, "size_bytes": volume_bytes(ctx.docker, saved["volume"], ctx.image)}
            rec = {**saved, **base, "last_used_at": now_iso(), "uses": int(saved.get("uses") or 0) + 1,
                   "last_run": {**(got.get("last_run") or {}), "job_id": ctx.job["id"], "kind": ctx.job.get("kind")}}
            self.store.write(self.repo_key, engine, rec)
            return rec
        size = int(got.get("size_bytes") or 0)
        if not size:
            # the CLI could not measure it through the job's Docker filter: the worker measures the job's copy
            size = volume_bytes(ctx.docker, self.volumes[engine], ctx.image)
            got = {**got, "size_bytes": size}
        old = int((saved or {}).get("size_bytes") or 0)
        others = sum(int(r.get("size_bytes") or 0) for rk, e, r in self.store.all() if (rk, e) != (safe(self.repo_key), engine)
                     and r.get("state") == "sealed")
        why = ""
        if s["repo_budget_bytes"] and size > s["repo_budget_bytes"]:
            why = f"{size:,} bytes is over the repository's budget of {s['repo_budget_bytes']:,} (testdata.repo_budget_gb)"
        elif s["org_budget_bytes"] and s["org_used_bytes"] - old + size > s["org_budget_bytes"]:
            why = f"the organisation's saved test data would pass its budget of {s['org_budget_bytes']:,} bytes (testdata.org_budget_gb)"
        elif self.runner_budget and others + size > self.runner_budget:
            why = f"this runner's saved test data would pass its budget of {self.runner_budget:,} bytes (testdata_budget_gb)"
        if why:
            ctx.sink.event("scan", "testdata.not_kept", status="progress", message=f"{engine}: not kept: {why}")
            rec = {**(saved or {}), **{k: v for k, v in got.items() if k not in ("volume",)}, **base,
                   "state": "over_budget", "state_reason": why, "volume": (saved or {}).get("volume", "")}
            if saved and saved.get("volume"):
                rec = {**saved, **base, "state_reason": f"a newer build was not kept: {why}", "last_used_at": now_iso()}
            self.store.write(self.repo_key, engine, rec)
            return rec if saved and saved.get("volume") else {**rec, "state": "over_budget"}
        new_vol = f"qr-{safe(self.store.runner_key, 40)}-{safe(self.repo_key, 40)}-td-{engine}-{ctx.id[-8:]}"
        labels = {dk.LABEL: "1", dk.RUNNER_LABEL: ctx.opts.runner_id, dk.REPO_LABEL: str(self.repo_id or self.repo_key),
                  dk.ROLE_LABEL: ROLE, ID_LABEL: rid}
        ctx.docker.volume_create(new_vol, labels)
        ok, secs, err = copy_volume(ctx.docker, self.volumes[engine], new_vol, ctx.image, self._labels("copy"))
        if not ok:
            ctx.docker.run("volume", "rm", "-f", new_vol, check=False)
            ctx.sink.event("scan", "testdata.not_kept", status="failed", message=f"{engine}: the sealed copy could not be saved ({err})")
            return None
        rec = {**got, **base, "volume": new_vol, "state": "sealed", "state_reason": "",
               "created": {**(got.get("created") or {}), "job_id": ctx.job["id"]},
               "last_run": {**(got.get("last_run") or {}), "save_s": secs, "job_id": ctx.job["id"], "kind": ctx.job.get("kind")}}
        rec.pop("copied", None)
        self.store.write(self.repo_key, engine, rec)
        if saved and saved.get("volume") and saved["volume"] != new_vol:
            ctx.docker.run("volume", "rm", "-f", saved["volume"], check=False)
        ctx.sink.event("scan", "testdata.saved", status="progress",
                       message=f"{engine}: saved test data sealed, {size / 1e6:,.0f} MB, {len(got.get('tables') or {}) + len(got.get('parked') or {})} table(s)",
                       data={"engine": engine, "id": rid, "bytes": size, "s": secs})
        return rec

    def sweep_repo(self) -> None:
        """Before a job: this repository's saved copies over the job's repository budget go (they are rebuilt within it)."""
        budget = self.settings["repo_budget_bytes"]
        for engine in ENGINES:
            rec = self.store.read(self.repo_key, engine)
            if rec and budget and int(rec.get("size_bytes") or 0) > budget and rec.get("state") == "sealed":
                why = f"{int(rec.get('size_bytes') or 0):,} bytes is over the repository's budget of {budget:,}"
                remove(self.ctx.docker, self.store, self.repo_key, engine, rec, why)
                self.ctx.sink.event("scan", "testdata.removed", status="progress", message=f"{engine}: saved test data removed: {why}")
                self.report.append(public({**rec, "state": "removed", "state_reason": why, "repo_budget_bytes": budget}, self.repo_id))


def remove(docker: dk.Docker, store: Store, repo_key: str, engine: str, rec: dict, why: str) -> None:
    if rec.get("volume"):
        docker.run("volume", "rm", "-f", rec["volume"], check=False)
    if engine:
        store.remove(repo_key, engine)
    else:
        (store.root / safe(repo_key) / f"{rec.get('kind') or 'regex_inputs'}.json").unlink(missing_ok=True)
    log.info("saved test data %s removed: %s", rec.get("id"), why)


def sweep(docker: dk.Docker, store: Store, *, runner_budget_bytes: int = 0, remove_ids=(), busy: set | None = None) -> list[dict]:
    """Idle, over budget, asked for by the console, and volumes no record names. Repositories with a running job
    (`busy`) are left for later. Returns [{id, why}]."""
    removed: list[dict] = []
    ids = set(remove_ids or ())
    now = datetime.now(timezone.utc)
    alive: list[tuple[str, str, dict]] = []
    for repo_key, engine, rec in store.all():
        if busy and repo_key in busy:
            alive.append((repo_key, engine, rec))
            continue
        why = ""
        if rec.get("id") in ids:
            why = "deleted from the console"
        else:
            last = rec.get("last_used_at") or rec.get("sealed_at") or ""
            try:
                idle = (now - datetime.fromisoformat(str(last).replace("Z", "+00:00"))).days if last else 0
            except ValueError:
                idle = 0
            days = int(rec.get("max_idle_days") or DEFAULTS["max_idle_days"])
            budget = int(rec.get("repo_budget_bytes") or 0)
            if days and idle > days:
                why = f"idle {idle} days (more than {days})"
            elif budget and int(rec.get("size_bytes") or 0) > budget:
                why = f"{int(rec.get('size_bytes') or 0):,} bytes is over the repository's budget of {budget:,}"
            elif rec.get("state") != "sealed" and rec.get("volume"):
                why = ""
            elif rec.get("state") not in ("sealed", "building"):
                # a record with no saved copy: kept while it explains why nothing was saved (building, the idle rule
                # above removes it); any other state without a copy goes
                why = "no saved copy"
        if why:
            remove(docker, store, repo_key, engine, rec, why)
            removed.append({"id": rec.get("id"), "why": why})
        else:
            alive.append((repo_key, engine, rec))
    if runner_budget_bytes:
        total = sum(int(r.get("size_bytes") or 0) for _, _, r in alive if r.get("volume"))
        for repo_key, engine, rec in sorted(alive, key=lambda x: str(x[2].get("last_used_at") or "")):
            if total <= runner_budget_bytes:
                break
            if busy and repo_key in busy or not rec.get("volume"):
                continue
            why = f"this runner's saved test data passed its budget of {runner_budget_bytes:,} bytes (least recently used first)"
            remove(docker, store, repo_key, engine, rec, why)
            removed.append({"id": rec.get("id"), "why": why})
            total -= int(rec.get("size_bytes") or 0)
    named = {r.get("volume") for _, _, r in store.all() if r.get("volume")}
    for vol in docker.labelled("volume", {dk.LABEL: "1", dk.RUNNER_LABEL: store_runner_label(store), dk.ROLE_LABEL: ROLE}):
        if vol not in named:
            docker.run("volume", "rm", "-f", vol, check=False)       # a save that stopped before its record was written
            removed.append({"id": "", "why": f"volume {vol} named by no record"})
    return removed


def store_runner_label(store: Store) -> str:
    return store.runner_key


def inventory(store: Store) -> list[dict]:
    """What this runner holds, for the heartbeat."""
    return [{"id": r.get("id"), "repo_id": r.get("repo_id"), "kind": r.get("kind") or "database", "engine": e,
             "state": r.get("state"), "size_bytes": int(r.get("size_bytes") or 0), "last_used_at": r.get("last_used_at")}
            for _, e, r in store.all() if r.get("id")]
