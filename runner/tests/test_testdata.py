"""Saved test data on a runner (testdata.py): copy per job, keep after a default-branch scan, sweep. No Docker."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone

from codecop_runner import testdata as td


class Docker:
    """Volumes with labels; `run` records the commands and answers the few the module sends."""

    def __init__(self):
        self.volumes: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.out_files: dict[str, bytes] = {}
        self.written: bytes = b""

    def volume_create(self, name, labels):
        self.volumes[name] = dict(labels)

    def exists(self, kind, name):
        return name in self.volumes

    def labelled(self, kind, labels):
        return [n for n, lab in self.volumes.items() if all(lab.get(k) == v for k, v in labels.items())]

    def run(self, *args, input=None, check=True, timeout=None, text=True):
        self.calls.append(args)
        if args[:3] == ("volume", "rm", "-f"):
            self.volumes.pop(args[3], None)
        if args[0] == "cp" and input is not None:
            self.written = input
        out = "2048\t/v\n" if "du" in args else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    def copy_out(self, container, path):
        # as `docker cp <path>`: the files under path, named from the path's last part on (that part cut, as dk does)
        rel = path[len("/out"):].strip("/")
        return {k[len(rel) + 1:] if rel else k: v for k, v in self.out_files.items() if not rel or k.startswith(rel + "/")}


class Sink:
    def __init__(self):
        self.events = []

    def event(self, phase, name, **kw):
        self.events.append((name, kw.get("message", "")))


class Opts:
    runner_id = "1.abc"


class Ctx:
    def __init__(self, docker, kind="scan", ref="main", test_data=None):
        self.docker, self.sink, self.opts = docker, Sink(), Opts()
        self.job = {"id": "job_1", "kind": kind, "ref": ref, "repo": {"id": 7, "full_name": "o/r", "default_branch": "main"},
                    **({"test_data": test_data} if test_data is not None else {})}
        self.id = "job_1"
        self.labels = {"codecop": "1", "codecop.runner": "1.abc", "codecop.job": "job_1"}
        self.image = "codecop-job:local"
        self.volumes = {"out": "qj-job_1-out"}
        self.containers = []

    def cname(self, role):
        return f"qj-job_1-{role}"

    def reader(self):
        return "qj-job_1-reader"

    def cancelled(self):
        return False


def sealed_record(volume, size=1_000_000, **kw):
    return {"schema": 1, "id": "td_x", "kind": "database", "engine": "postgres", "state": "sealed", "volume": volume,
            "size_bytes": size, "tables": {"users": {"key": "k1", "rows": 100, "bytes": 8192, "entry": {"ok": True}}},
            "last_used_at": td.now_iso(), **kw}


def test_job_works_on_a_copy_and_the_saved_record_reaches_the_cli(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    d.volume_create("qr-saved-pg", {"codecop.role": "testdata"})
    store.write("7", "postgres", sealed_record("qr-saved-pg"))
    job = td.JobTestData(Ctx(d), store)
    env = job.before_scan()
    assert env["CODECOP_TESTDATA"] == "hosted" and env["CODECOP_TESTDATA_SEAL"] == "1"
    assert env["CODECOP_TESTDATA_VOLUME_POSTGRES"] == "qj-job_1-td-postgres"
    # the job's copy carries the job's sandbox labels (the Docker filter lets the CLI mount it; cleanup removes it)
    assert d.volumes["qj-job_1-td-postgres"]["codecop.job"] == "job_1" and d.volumes["qj-job_1-td-postgres"]["codecop.role"] == "sandbox"
    cp = [c for c in d.calls if "cp" in c and "-a" in c and "/from/." in c]
    assert cp and any("qr-saved-pg:/from:ro" in a for a in cp[0]) and "--network" in cp[0]
    with tarfile.open(fileobj=io.BytesIO(d.written)) as tar:
        names = tar.getnames()
        rec = json.loads(tar.extractfile(".testdata-saved/database-postgres.json").read())
    assert ".testdata-saved/database-postgres.json" in names and "volume" not in rec and rec["copied"]["ok"]


def test_a_sealed_changed_copy_replaces_the_saved_one_after_a_default_branch_scan(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    d.volume_create("qr-saved-pg", {"codecop.role": "testdata"})
    store.write("7", "postgres", sealed_record("qr-saved-pg"))
    job = td.JobTestData(Ctx(d), store)
    job.before_scan()
    d.out_files = {"postgres/testdata/database-postgres.json": json.dumps({**sealed_record(""), "changed": True, "run": "job_1",
                                                         "size_bytes": 2_000_000}).encode(),
                   # another engine's run of the same scan started a PostgreSQL sandbox of its own: never the saved copy
                   "clickhouse/testdata/database-postgres.json": json.dumps({**sealed_record(""), "changed": True, "run": "job_1",
                                                                             "size_bytes": 5}).encode()}
    report = job.after_scan(True)
    rec = store.read("7", "postgres")
    assert rec["volume"].startswith("qr-1.abc-7-td-postgres-") and rec["state"] == "sealed" and rec["size_bytes"] == 2_000_000
    assert "qr-saved-pg" not in d.volumes and rec["volume"] in d.volumes
    assert d.volumes[rec["volume"]]["codecop.role"] == "testdata" and "codecop.job" not in d.volumes[rec["volume"]]
    assert report and report[0]["id"].startswith("td_") and report[0]["tables"][0]["name"] == "users"
    assert "entry" not in json.dumps(report) and "volume" not in report[0]


def test_a_pull_request_never_changes_the_saved_copy(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    d.volume_create("qr-saved-pg", {"codecop.role": "testdata"})
    store.write("7", "postgres", sealed_record("qr-saved-pg", uses=1))
    job = td.JobTestData(Ctx(d, kind="pr_scan", ref="refs/pull/3/head"), store)
    assert job.before_scan()["CODECOP_TESTDATA_SEAL"] == "0"
    d.out_files = {"postgres/testdata/database-postgres.json": json.dumps({**sealed_record(""), "changed": True, "run": "job_1"}).encode()}
    job.after_scan(True)
    rec = store.read("7", "postgres")
    assert rec["volume"] == "qr-saved-pg" and rec["uses"] == 2 and "qr-saved-pg" in d.volumes


def test_a_record_from_an_earlier_job_is_not_taken_for_this_one(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    job = td.JobTestData(Ctx(d), store)
    job.before_scan()
    d.out_files = {"postgres/testdata/database-postgres.json": json.dumps({**sealed_record(""), "changed": True, "run": "job_0"}).encode()}
    assert job.after_scan(True) == [] and store.read("7", "postgres") is None


def test_over_the_repository_budget_is_not_kept_and_a_failed_scan_keeps_nothing(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    job = td.JobTestData(Ctx(d, test_data={"repo_budget_bytes": 1000}), store)
    job.before_scan()
    d.out_files = {"postgres/testdata/database-postgres.json": json.dumps({**sealed_record(""), "changed": True, "run": "job_1"}).encode()}
    report = job.after_scan(True)
    assert report[0]["state"] == "over_budget" and not [v for v, lab in d.volumes.items() if lab.get("codecop.role") == "testdata"]
    job2 = td.JobTestData(Ctx(Docker()), td.Store(tmp_path / "b", "1.abc"))
    job2.before_scan()
    assert job2.after_scan(False) == []


def test_refresh_starts_from_empty(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    d.volume_create("qr-saved-pg", {"codecop.role": "testdata"})
    store.write("7", "postgres", sealed_record("qr-saved-pg"))
    td.JobTestData(Ctx(d, test_data={"refresh": True}), store).before_scan()
    assert not [c for c in d.calls if "/from/." in c]


def test_sweep_idle_over_budget_asked_lru_and_orphans(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    lab = {"codecop": "1", "codecop.runner": "1.abc", "codecop.role": "testdata"}
    for v in ("v-idle", "v-big", "v-asked", "v-a", "v-b", "v-orphan"):
        d.volume_create(v, lab)
    store.write("1", "postgres", sealed_record("v-idle", id="td_idle", last_used_at=old, max_idle_days=30))
    store.write("2", "postgres", sealed_record("v-big", id="td_big", size_bytes=5000, repo_budget_bytes=1000))
    store.write("3", "postgres", sealed_record("v-asked", id="td_asked"))
    store.write("4", "postgres", sealed_record("v-a", id="td_a", size_bytes=600, last_used_at="2026-11-01T00:00:00Z"))
    store.write("5", "postgres", sealed_record("v-b", id="td_b", size_bytes=600, last_used_at="2026-11-30T00:00:00Z"))
    gone = td.sweep(d, store, runner_budget_bytes=1000, remove_ids=["td_asked"])
    ids = {g["id"] for g in gone}
    assert ids == {"td_idle", "td_big", "td_asked", "td_a", ""}
    assert "v-orphan" not in d.volumes and "v-b" in d.volumes
    left = {r["id"] for _, _, r in store.all()}
    assert "td_b" in left and "td_idle" not in left


def test_sweep_leaves_a_repository_with_a_running_job(tmp_path):
    d = Docker()
    store = td.Store(tmp_path, "1.abc")
    d.volume_create("v1", {"codecop": "1", "codecop.runner": "1.abc", "codecop.role": "testdata"})
    store.write("7", "postgres", sealed_record("v1", id="td_7", last_used_at="2020-01-01T00:00:00Z"))
    assert td.sweep(d, store, busy={"7"}) == [] and "v1" in d.volumes


def test_recovery_keeps_saved_test_data():
    from codecop_runner.worker import recover
    from test_units import FakeDocker
    d = FakeDocker([("volume", "qr-x-td-postgres-1", {"codecop": "1", "codecop.runner": "k", "codecop.role": "testdata"}),
                    ("volume", "qj-j-td-postgres", {"codecop": "1", "codecop.runner": "k", "codecop.job": "j", "codecop.role": "sandbox"})])

    class Client:
        def release(self, jid):
            pass
    recover(d, "k", Client())
    assert d.removed == ["qj-j-td-postgres"]
