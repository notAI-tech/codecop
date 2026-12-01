"""What a crash in `codecop scan` leaves behind (errors.log, incomplete.json, a non-zero exit), and the cases that must not
crash, each on minimal data."""

import json
from pathlib import Path

import pytest
import typer

from codecop import bench, blockers, crashlog, loopbench, multi, patterns_view


def test_empty_follow_up_load_group_is_a_group():
    # a follow-up proof with 0 statements on 0 tables planned its one load group as a bare list,
    # and take_group read group["findings"] from it: "list indices must be integers or slices, not str"
    class Sb:
        pass
    group, rest, budget = bench.take_group([bench.EMPTY_GROUP()], None, Sb(), {}, {}, {}, (), {})
    assert group["findings"] == set() and group["tables"] == set() and rest == [] and budget is None


def test_batch_cell_with_a_batched_side_that_did_not_run():
    # a loop member whose batched side recorded read_bytes_after None crashed the report with
    # "unsupported operand type(s) for /: 'NoneType' and 'int'"
    p = {"batch": {"qualifies": True, "outcome": {"state": "blocked"},
                   "members": [{"typical": {"same_rows": None, "statements_before": 12, "statements_after": 1,
                                            "read_bytes_before": 8192, "read_bytes_after": None}}]}}
    cell = patterns_view._batch_cell(p)
    assert "12→1" in cell and "reads" not in cell
    html = patterns_view._batch_html(p)
    assert "12→1" in html


def test_batch_cell_an_unreadable_record_is_said_not_raised():
    p = {"batch": {"members": [{"typical": {"read_bytes_before": "x", "read_bytes_after": 3}}]}}
    assert "could not be judged" in patterns_view._batch_cell(p)


def test_crashlog_keeps_the_traceback_and_the_step(tmp_path: Path):
    try:
        [][0]["x"]
    except Exception as e:      # noqa: BLE001
        where = crashlog.record(tmp_path, "6/7 follow up", e)
        crashlog.mark(tmp_path, "follow up", crashlog.reason_of(e))
    text = where.read_text()
    assert "Traceback (most recent call last)" in text and "6/7 follow up" in text and "IndexError" in text
    assert crashlog.lines(tmp_path) == ["could not finish: follow up: IndexError: list index out of range"]
    crashlog.start(tmp_path)
    assert crashlog.lines(tmp_path) == [] and where.exists()        # a new run: the steps, not the tracebacks, are cleared


def _inventory(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "inventory.json").write_text(json.dumps({"schema_version": 1, "sites": [], "areas": []}))


class _Console:
    def __init__(self):
        self.lines = []

    def rule(self, *a, **k):
        pass

    def print(self, text="", *a, **k):
        self.lines.append(str(text))


def test_an_engine_that_crashes_is_marked_and_the_scan_ends_non_zero(tmp_path: Path, monkeypatch):
    out = tmp_path / "out"
    _inventory(out)
    monkeypatch.setattr(multi, "pick", lambda spec, inv, include=None, settings=None: (["postgres", "clickhouse"], {"postgres": 3, "clickhouse": 2}))
    ran = []

    def run_one(**kw):
        ran.append(kw["engine"])
        if kw["engine"] == "postgres":
            raise TypeError("list indices must be integers or slices, not str")
        (kw["out"] / "findings.json").write_text(json.dumps({"findings": [{"status": "verified"}]}))

    con = _Console()
    with pytest.raises(typer.Exit) as ex:
        multi.scan_engines(run_one, lambda **kw: None, path=tmp_path, out=out, out_dir=out, engine="auto", engine_version=None,
                           include=[], resume=True, offline=False, console=con, options={})
    assert ex.value.exit_code == multi.INCOMPLETE
    assert ran == ["postgres", "clickhouse"]          # the other engine still ran
    idx = json.loads((out / "engines.json").read_text())
    by = {e["engine"]: e for e in idx["engines"]}
    assert by["postgres"]["status"] == "failed" and by["clickhouse"]["status"] == "ok"
    assert by["postgres"]["could_not_finish"] == ["could not finish: scan: TypeError: list indices must be integers or slices, not str"]
    assert "Traceback" in (out / "postgres" / "errors.log").read_text()
    assert any("errors.log" in line for line in con.lines)


def test_an_engine_whose_step_could_not_finish_is_incomplete(tmp_path: Path, monkeypatch):
    out = tmp_path / "out"
    _inventory(out)
    monkeypatch.setattr(multi, "pick", lambda spec, inv, include=None, settings=None: (["postgres"], {"postgres": 3}))

    def run_one(**kw):
        crashlog.mark(kw["out"], "follow up: prove the loop and group answers", "TypeError: x")
        (kw["out"] / "findings.json").write_text(json.dumps({"findings": []}))
        raise typer.Exit(multi.INCOMPLETE)

    with pytest.raises(typer.Exit):
        multi.scan_engines(run_one, lambda **kw: None, path=tmp_path, out=out, out_dir=out, engine="postgres,", engine_version=None,
                           include=[], resume=True, offline=False, console=_Console(), options={})
    e = json.loads((out / "engines.json").read_text())["engines"][0]
    assert e["status"] == "incomplete" and e["stage"] == "report"


# ---- a partial index whose WHERE ends in a quoted identifier keeps its closing quote ------------------------------

PARTIAL_INDEX = '''CREATE INDEX IF NOT EXISTS "idx_t_open"
    ON "T" ("a")
    WHERE NOT "retired" AND "revision" <> "live_revision";
'''


def test_a_partial_index_in_a_migration_keeps_its_closing_quote():
    from codecop.discover import schema
    for rel, text in (("migrations/1/migration.sql", PARTIAL_INDEX), ("db.py", 'Q = """' + PARTIAL_INDEX + '"""')):
        got = schema.find_indexes(rel, text)
        assert got[0]["where"] == 'NOT "retired" AND "revision" <> "live_revision"', rel


def test_a_script_that_leaves_a_quote_open_is_not_sent_to_the_kept_session():
    from codecop.engines.postgres import open_quote
    assert open_quote('CREATE INDEX i ON t (a) WHERE NOT "retired" AND "revision" <> "live_revision;\nSELECT 1;')
    assert open_quote("SELECT 'it''s")
    assert open_quote("SELECT $$ body")
    assert open_quote("/* a comment")
    assert not open_quote("SELECT 'it''s', \"a\"\"b\", $f$ ' $f$, 1 - 2 -- it's a comment\n; SELECT $1, x$y FROM t /* ' */;")
    assert not open_quote(PARTIAL_INDEX)


# ---- the push a multi-engine scan prints works ---------------------------------------------------------------------

def test_push_of_an_engine_dir_reads_the_shared_inventory_and_the_root_pushes_every_engine(tmp_path: Path):
    from typer.testing import CliRunner
    from codecop import cli, client
    root = tmp_path / "out"
    inv = {"generated_at": "2026-11-30T10:00:00+00:00", "repo": {"name": "demo", "root": "/x/demo", "commit": "abc", "branch": "main"},
           "summary": {"sites": 0, "files_scanned": 1}, "tables": [], "call_sites": []}
    for name in ("postgres", "clickhouse"):
        (root / name).mkdir(parents=True)          # no inventory.json link in the engine dirs (a copied out dir)
    (root / "inventory.json").write_text(json.dumps(inv))
    (root / "engines.json").write_text(json.dumps({"engines": [{"engine": "postgres", "dir": "postgres", "status": "ok"},
                                                               {"engine": "clickhouse", "dir": "clickhouse", "status": "failed"}]}))
    (root / "postgres" / "findings.json").write_text(json.dumps({"generated_at": "2026-11-30T11:00:00+00:00", "findings": []}))
    bundle, _ = client.build_bundle(root / "postgres")
    assert bundle["repo"]["name"] == "demo"
    assert client.engine_dirs(root) == [root / "postgres"]      # the engine that reached its report
    res = CliRunner().invoke(cli.app, ["push", str(tmp_path), "--out", str(root), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "postgres" in res.output and "This would be sent" in res.output
    res = CliRunner().invoke(cli.app, ["push", str(tmp_path), "--out", str(root / "postgres"), "--dry-run"])
    assert res.exit_code == 0 and "No inventory.json" not in res.output


# ---- the same command again resumes --------------------------------------------------------------------------------

def test_an_unfinished_scan_is_found_from_what_it_left(tmp_path: Path):
    from codecop import cli
    out = tmp_path / "out"
    (out / "postgres").mkdir(parents=True)
    assert cli._unfinished_run(out) is None
    (out / "engines.json").write_text(json.dumps({"engines": [{"engine": "postgres", "status": "failed"}]}))
    assert "postgres" in cli._unfinished_run(out)
    (out / "engines.json").write_text(json.dumps({"engines": [{"engine": "postgres", "status": "ok"}]}))
    assert cli._unfinished_run(out) is None
    cli._follow_up_pending(out / "postgres", {"loops": {"s1"}, "groups": set()})
    assert "follow-up" in cli._unfinished_run(out)
    assert cli._follow_up_pending(out / "postgres") == {"loops": {"s1"}, "groups": set()}
    cli._follow_up_pending(out / "postgres", {"loops": set(), "groups": set()})
    assert cli._unfinished_run(out) is None
    (out / "postgres" / "bench.json").write_text(json.dumps({"partial": True, "scales": []}))
    assert "bench" in cli._unfinished_run(out)


def _rec(f, ok=True, **kw):
    return {"finding": f, "baseline": {"ok": ok, "read_rows": 10, "read_bytes": 100, "duration_ms": 1.0}, "variants": [], **kw}


def test_a_bench_that_did_not_finish_keeps_what_it_measured(tmp_path: Path):
    from codecop import cli
    out = tmp_path
    rank = {"engine": "postgres", "candidates": [{"finding": f, "tables": [t], "baseline_sql": "SELECT 1", "variants": []}
                                                for f, t in (("Q-001", "a"), ("Q-002", "b"), ("Q-003", "b"))],
            "table_definitions": [{"name": "a", "create_sql": "CREATE TABLE a (x int)"}, {"name": "b", "create_sql": "CREATE TABLE b (x int)"}]}
    partial = {"partial": True, "generated_at": "t0", "duration_s": 10, "scales": [
        {"fraction": 0.1, "tables": [{"name": "a", "ok": True}], "findings": [_rec("Q-001"), _rec("Q-002")]},
        {"fraction": 1.0, "partial": True, "tables": [{"name": "a", "ok": True}], "findings": [_rec("Q-001")]}]}
    (out / "bench.json").write_text(json.dumps(partial))
    got = cli._partial_bench(out, rank, "0.1,1", None)
    assert got["done"] == {"Q-001"}
    assert [c["finding"] for c in got["rank"]["candidates"]] == ["Q-002", "Q-003"]
    assert [d["name"] for d in got["rank"]["table_definitions"]] == ["b"]
    new = {"scales": [{"fraction": 0.1, "tables": [{"name": "b", "ok": True}], "findings": [_rec("Q-002"), _rec("Q-003")]},
                      {"fraction": 1.0, "tables": [{"name": "b", "ok": True}], "findings": [_rec("Q-002"), _rec("Q-003")]}]}
    joined = cli._joined_bench(got, new)
    assert [f["finding"] for f in joined["scales"][-1]["findings"]] == ["Q-001", "Q-002", "Q-003"]
    assert {t["name"] for t in joined["scales"][-1]["tables"]} == {"a", "b"}
    assert "partial" not in joined and not any("partial" in sc for sc in joined["scales"])
    assert bench.summary(joined)["benchmarked"] == 3
    # a finished bench.json is not resumed from
    finished = {**partial, "partial": False, "loops": {"members": 3}, "scales": [
        {"fraction": 0.1, "tables": [], "findings": [_rec("Q-001"), _rec("Q-002", ok=False), _rec("Q-003")]},
        {"fraction": 1.0, "tables": [], "findings": [_rec("Q-001"), _rec("Q-002", ok=False),
                                                     _rec("Q-003", ok=False, not_benchmarked={"reason": "table_not_built"})]}]}
    (out / "bench.json").write_text(json.dumps(finished))
    assert cli._partial_bench(out, rank, "0.1,1", None) is None
    # ... unless a resumed scan measures again what it could not measure (as for a job table)
    assert cli._bench_failed(out)["findings"] == ["Q-002", "Q-003"]
    got = cli._partial_bench(out, rank, "0.1,1", None, retry=True)
    assert got["done"] == {"Q-001"} and [c["finding"] for c in got["rank"]["candidates"]] == ["Q-002", "Q-003"]
    joined = cli._joined_bench(got, {"scales": [{"fraction": 0.1, "tables": [], "findings": [_rec("Q-002"), _rec("Q-003")]},
                                                {"fraction": 1.0, "tables": [], "findings": [_rec("Q-002"), _rec("Q-003")]}]})
    assert bench.summary(joined)["benchmarked"] == 3 and joined["loops"] == {"members": 3}


# ---- statements with run-time placeholders are classed before any sandbox run -------------------------------

USER_BUDGET = 'SELECT budget_limits FROM "LiteLLM_UserTable" WHERE user_id = {row_id:text}'
SERVER_BY_NAME = "SELECT mcp_server.id FROM mcp_server WHERE mcp_server.user_id = {p1:uuid} AND mcp_server.name = {name:varchar}"


def test_unbound_parts():
    assert blockers.unbound_parts(USER_BUDGET) == ["{row_id:text}"]
    assert blockers.unbound_parts(USER_BUDGET, {"row_id"}) == []
    # a quoted array literal is not a placeholder; a «part» discover left is
    assert blockers.unbound_parts("SELECT 1 FROM t WHERE a = ANY('{x}') AND b = «cfg.where»") == ["«cfg.where»"]


def test_a_candidate_with_an_unbound_placeholder_is_classed_before_it_runs():
    class Sb:
        def measure(self, *a, **k):
            raise AssertionError("sent to the sandbox")
    cand = {"finding": "Q-001", "tables": ["LiteLLM_UserTable"], "baseline_sql": USER_BUDGET, "params": {}, "variants": []}
    out = bench.measure_group(Sb(), {"candidates": [cand]}, [{"name": "LiteLLM_UserTable", "ok": True}], {"tables": []}, {}, None, 1,
                              lambda m: None, lambda *a, **k: None, {})
    nb = out[0]["not_benchmarked"]
    assert nb["reason"] == blockers.RUNTIME_TEXT and "only known at run time" in nb["detail"] and "{row_id:text}" in nb["detail"]
    s = bench.summary({"scales": [{"findings": out, "tables": []}]})
    assert s["known_at_run_time"] == 1 and s["baseline_failed"] == 0 and not s["nothing_benchmarked"]


def test_a_failing_candidate_is_its_own_result_not_the_end_of_the_run():
    class Sb:
        def measure(self, *a, **k):
            raise TypeError("unsupported operand type(s) for /: 'NoneType' and 'int'")

        def undo_setup(self, *a):
            pass
    cands = [{"finding": f"Q-00{i}", "tables": ["t"], "baseline_sql": "SELECT 1 FROM t", "params": {}, "variants": []} for i in (1, 2)]
    out = bench.measure_group(Sb(), {"candidates": cands}, [{"name": "t", "ok": True}], {"tables": []}, {}, None, 1,
                              lambda m: None, lambda *a, **k: None, {})
    assert [f["finding"] for f in out] == ["Q-001", "Q-002"]
    assert all(f["could_not_judge"].startswith("could not be judged: TypeError") for f in out)


def test_a_loop_member_with_a_placeholder_no_run_gives_a_value_is_classed():
    cand = {"finding": "Q-002", "baseline_sql": SERVER_BY_NAME, "params": {}, "synthesized": {"name": {"table": "mcp_server", "column": "name"}}}
    assert loopbench.runtime_left(cand, "name") == ["{p1:uuid}"]
    assert loopbench.runtime_left({**cand, "synthesized": {"p1": {"table": "mcp_server", "column": "user_id"}}}, "name") == []


def test_the_agents_per_item_statement_binds_its_item_from_the_column_it_equals():
    defs = {"litellm_usertable": {"name": '"LiteLLM_UserTable"', "create_sql": 'CREATE TABLE "LiteLLM_UserTable" (user_id text)'}}
    st = {"sql": USER_BUDGET, "key_param": "row_id", "params": {}, "tables": ["LiteLLM_UserTable"]}
    cand, why = loopbench.agent_candidate("bf42", st, {"file": "jobs.py", "line": 20}, defs, "postgres")
    assert why == "" and cand["synthesized"]["row_id"] == {"table": '"LiteLLM_UserTable"', "column": "user_id"}
    assert loopbench.runtime_left(cand, None) == []
    lst = {**st, "sql": 'SELECT user_id FROM "LiteLLM_UserTable" WHERE user_id = ANY({user_ids:text[]})', "key_param": "user_ids"}
    cand, _ = loopbench.agent_candidate("982a", lst, None, defs, "postgres")
    assert cand["params"]["user_ids"] == "{}"


# ---- a free scan with nothing to plan: bench stopped on "No rank.json" ----------------------------------------------

def _no_sandbox(*a, **k):
    raise AssertionError("nothing to plan: no sandbox is started")


def test_a_free_scan_with_nothing_to_plan_finishes_and_reports(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from codecop import cli, engines
    root = tmp_path / "r"
    (root / "migrations").mkdir(parents=True)
    (root / "app").mkdir()
    (root / "migrations" / "001.sql").write_text("CREATE TABLE users (id serial primary key, name text not null);\n")
    (root / "app" / "main.py").write_text('def ping(conn):\n    conn.execute("SET search_path TO public")\n')
    out = tmp_path / "out"
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(engines, "sandbox_plan", _no_sandbox)
    monkeypatch.setattr(bench, "run", _no_sandbox)
    got = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-agent", "--no-upload", "--engine", "postgres",
                                       "--only", "query"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    assert "Run `codecop rank` first" not in got.output and not (out / "failure.json").exists()
    assert not (out / "rank.json").exists()
    assert (out / "findings.json").exists() and (out / "report.html").exists(), "the report runs on the empty state"
    assert json.loads((out / "findings.json").read_text())["findings"] == []
    from codecop import client
    bundle, _ = client.build_bundle(out)                # what --upload sends: a finished scan with no findings, not an inventory
    assert bundle["kind"] == "scan" and bundle["status"] == "completed" and bundle["findings"]["findings"] == []
    assert "coverage" in bundle


def test_bench_from_a_scan_with_nothing_to_measure_returns(tmp_path: Path, monkeypatch):
    from codecop import cli, engines
    out = tmp_path / ".codecop"
    _inventory(out)
    monkeypatch.setattr(engines, "sandbox_plan", _no_sandbox)
    monkeypatch.setattr(bench, "run", _no_sandbox)
    cli.bench(path=tmp_path, out=out, fail_empty=False, engine="postgres")      # the scan's call: no Exit
    with pytest.raises(typer.Exit) as ex:                                       # `codecop bench` on its own still says so
        cli.bench(path=tmp_path, out=out, engine="postgres")
    assert ex.value.exit_code == 2
