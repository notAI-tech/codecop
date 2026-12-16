"""Saved test data (testdata.py, datacli.py): keys, records, the data clock, regex input sets. No container runtime."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from codecop import testdata as td
from codecop.cli import app


def test_row_targets_from_populate_with_more_data():
    att = td.Attachment("postgres", "17", "podman", "postgres:17")
    assert att.target("users", 5000) == 5000
    att.targets = {"tables": {"users": 200000}, "scale": None}
    assert att.target("users", 5000) == 200000 and att.target("orders", 5000) == 5000
    att.targets = {"tables": {}, "scale": 4}
    assert att.target("orders", 5000) == 20000


def test_public_record_holds_no_entries_state_or_volume():
    rec = {"schema": 1, "id": "td_1", "kind": "database", "engine": "postgres", "state": "sealed", "volume": "codecop-td-x",
           "tables": {"users": {"key": "k" * 64, "rows": 10, "bytes": 8192, "entry": {"ok": True, "fixtures": ["secret"]}}},
           "table_state": {"users": {"_checks": ["x > 0"]}},
           "parked": {"p" * 64: {"name": "users", "rows": 100, "bytes": 81920, "reused": True, "park": "users__ccpppp", "entry": {}}}}
    pub = td.public(rec)
    text = json.dumps(pub)
    assert "entry" not in text and "table_state" not in text and "codecop-td-x" not in text and "secret" not in text
    assert [(t["name"], t["rows"]) for t in pub["tables"]] == [("users", 10), ("users", 100)]
    assert len(pub["tables"][0]["key"]) == 16
    assert pub["tables"][1]["reused"] is True


def test_generating_statements_read_the_data_clock():
    class Sb:
        clock = "server-now"
        data_clock = "2026-12-01 12:00:00"

        def frozen(self, sql):
            return sql.replace("now()", f"'{self.clock}'")
    sb = Sb()
    got = td.at_clock(sb, ["INSERT INTO t SELECT now() - interval '1 day'"])
    assert got == ["INSERT INTO t SELECT '2026-12-01 12:00:00+00' - interval '1 day'"] and sb.clock == "server-now"
    sb.data_clock = ""
    assert td.at_clock(sb, ["SELECT now()"]) == ["SELECT now()"]


def test_off_by_setting_or_environment(tmp_path, monkeypatch):
    td.begin(tmp_path, settings={"enabled": False})
    assert not td.CONTEXT["on"]
    monkeypatch.setenv("CODECOP_TESTDATA", "off")
    td.begin(tmp_path)
    assert not td.CONTEXT["on"] and td.attach("postgres", "17", "podman") is None
    monkeypatch.setenv("CODECOP_TESTDATA", "hosted")
    monkeypatch.setenv("CODECOP_TESTDATA_SEAL", "0")
    td.begin(tmp_path)
    assert td.CONTEXT["on"] and td.CONTEXT["mode"] == "hosted" and td.CONTEXT["seal"] is False
    # hosted without a volume from the worker: the sandbox starts as before
    assert td.attach("postgres", "17", "podman-not-there") is None
    td.end()


def test_regex_input_sets_are_recorded_and_known_again(tmp_path, monkeypatch):
    monkeypatch.delenv("CODECOP_TESTDATA", raising=False)
    doc = {"findings": [{"id": "X-001", "proof": {"inputs": {"family": "'a' x n + '!'"}, "runtime": {"engine": "python"},
                                                  "series": [{"points": [[64, 0.1], [128, 0.4], [256, 1.6]]}]}},
                        {"id": "X-002", "proof": {"measures": []}}]}
    rec = td.save_regex_inputs(tmp_path, doc)
    assert rec["kind"] == "regex_inputs" and rec["items"] == 1 and rec["size_bytes"] == 448
    assert rec["last_run"]["tables_loaded"] == 1
    again = td.save_regex_inputs(tmp_path, doc)
    assert again["last_run"]["tables_reused"] == 1 and again["id"] == rec["id"] and again["uses"] == 2
    assert "64" not in json.dumps(td.public(again)["tables"][0]["name"])


def test_data_commands_grow_within_the_budget_and_list(tmp_path):
    out = tmp_path / "out"
    rec = {"schema": 1, "id": "td_1", "kind": "database", "engine": "postgres", "engine_version": "17", "state": "sealed",
           "size_bytes": 10_000_000, "tables": {"users": {"key": "k", "rows": 1000, "bytes": 1_000_000}}}
    td.write_record(out / "testdata" / "database-postgres.json", rec)
    (tmp_path / "codecop.toml").write_text("[testdata]\nmax_bytes = 50000000\n")
    r = CliRunner()
    over = r.invoke(app, ["data", "grow", str(tmp_path), "--out", str(out), "--table", "users", "--rows", "100000"])
    assert over.exit_code == 3 and "over the budget" in over.output
    ok = r.invoke(app, ["data", "grow", str(tmp_path), "--out", str(out), "--table", "users", "--rows", "20000"])
    assert ok.exit_code == 0, ok.output
    saved = json.loads((out / "testdata" / "database-postgres.json").read_text())
    assert saved["targets"]["tables"] == {"users": 20000}
    listed = r.invoke(app, ["data", "list", str(tmp_path), "--out", str(out), "--json"])
    assert listed.exit_code == 0 and json.loads(listed.output)[0]["targets"]["tables"] == {"users": 20000}


def test_volume_cap_removes_the_oldest_unused_test_data_volumes_only(monkeypatch):
    """testdata.max_volumes: across out dirs, the oldest volumes past the cap go; never one a container uses, a live
    run's working copy, or a volume without CodeCop's name."""
    import os
    import subprocess
    vols = {"codecop-td-a-postgres-1": ("saved", "", "2026-01-01"), "codecop-td-b-postgres-1": ("saved", "", "2026-01-02"),
            "codecop-td-c-postgres-1": ("work", str(os.getpid()), "2026-01-03"), "other-volume": ("saved", "", "2026-01-04"),
            "codecop-td-d-postgres-1": ("saved", "", "2026-01-05"), "codecop-td-e-postgres-1": ("saved", "", "2026-01-06"),
            "codecop-td-f-postgres-1": ("saved", "", "2026-01-07")}
    used, removed = {"codecop-td-b-postgres-1"}, []

    def fake(runtime, *args, timeout=600, input=None):
        out = ""
        if args[:2] == ("volume", "ls"):
            out = "\n".join(vols)
        elif args[:2] == ("volume", "inspect"):
            kind, pid, created = vols[args[-1]]
            out = json.dumps({td.LABEL: kind, td.OUT_LABEL: "x", **({td.OWNER_LABEL: pid} if pid else {})}) + "|" + created
        elif args[0] == "ps":
            out = "abc" if args[3].split("=", 1)[1] in used else ""
        elif args[:2] == ("volume", "rm"):
            removed.append(args[-1])
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(td, "_rt", fake)
    got = td.sweep_local("podman", None, {"max_volumes": 3})
    assert got["over_count"] == 4
    assert removed == ["codecop-td-a-postgres-1", "codecop-td-d-postgres-1", "codecop-td-e-postgres-1", "codecop-td-f-postgres-1"]
    removed.clear()
    assert td.sweep_local("podman", None, {"max_volumes": 0})["over_count"] == 0 and removed == []


def test_data_list_and_grow_count_baseline_only_tables(tmp_path, monkeypatch):
    from codecop import datacli
    monkeypatch.setattr(datacli.console, "width", 240)
    out = tmp_path / "out"
    for engine in ("clickhouse", "postgres"):
        rec = {"schema": 1, "kind": "database", "id": "td_" + engine, "engine": engine,
               "state": "sealed", "size_bytes": 10_000_000, "tables": {}}
        if engine == "postgres":
            rec["parked"] = {"h": {"name": "orders", "rows": 10000, "bytes": 1_000_000}}
        td.write_record(out / "testdata" / f"database-{engine}.json", rec)
    (tmp_path / "codecop.toml").write_text("[testdata]\nmax_bytes = 12000000\n")
    runner = CliRunner()
    args = [str(tmp_path), "--out", str(out)]
    result = runner.invoke(app, ["data", "list", *args])
    assert result.exit_code == 0 and "1 (10,000 rows)" in result.output
    monkeypatch.setattr(datacli.console, "width", 80)
    compact = runner.invoke(app, ["data", "list", *args])
    assert "10,000 rows" in compact.output and "td_postgres" in compact.output
    grow = ["data", "grow", *args, "--table", "orders"]
    assert runner.invoke(app, grow + ["--scale", "2"]).exit_code == 2
    assert runner.invoke(app, grow + ["--rows", "30000", "--scale", "2"]).exit_code == 2
    assert runner.invoke(app, grow + ["--rows", "50000"]).exit_code == 3
    result = runner.invoke(app, grow + ["--rows", "20000"])
    assert result.exit_code == 0 and "td_postgres" in result.output and "11.0 MB" in result.output
