import pytest

from codecop import baseline, bench, blockers
from codecop.engines.sqlite import SqliteSandbox
from codecop.sqlite_fixtures import fit_windows, search_terms


def schema():
    return {"events": {"name": "events", "basis": "schema only, no agent",
                       "columns": [{"name": "created", "kind": "int", "min": 0, "max": 1000},
                                   {"name": "title", "kind": "text"}]}}


@pytest.mark.parametrize("unit", [1, 1000, 1000000])
@pytest.mark.parametrize("window", ["e.created >= {lo:INT} AND e.created < {hi:INT}",
                                    "{lo:INT} <= e.created AND {hi:INT} > e.created",
                                    "created BETWEEN {lo:INT} AND {hi:INT}"])
def test_window_preserves_units_and_generates_controls(window, unit):
    tables = schema()
    lo, hi = 1700000000 * unit, 1700086400 * unit
    cand = {"baseline_sql": "SELECT * FROM events e WHERE " + window, "params": {"lo": str(lo), "hi": str(hi)}}
    changes = fit_windows(tables, [cand])
    assert len(changes) == 1
    col = tables["events"]["columns"][0]
    assert col["min"] == lo - (hi - lo) and col["max"] == hi + (hi - lo)
    assert not fit_windows(tables, [cand])


def test_avoid_unrelated_or_conflicting_ranges():
    cand = {"baseline_sql": "SELECT * FROM events WHERE created BETWEEN {lo:INT} AND {hi:INT}",
            "params": {"lo": 1700000000, "hi": 1700086400}}
    for basis in ("real catalog", "agent estimate"):
        tables = schema()
        tables["events"]["basis"] = basis
        assert not fit_windows(tables, [cand])
    assert not fit_windows(schema(), [cand, {**cand, "params": {"lo": 1700000000000, "hi": 1700086400000}}])
    assert not fit_windows(schema(), [{**cand, "sql_from": "query_log"}])
    assert not fit_windows(schema(), [{**cand, "params": {"lo": 20, "hi": 100}}])
    assert not fit_windows(schema(), [{**cand, "params": {"lo": "no", "hi": None}}])


def test_simple_like_pattern_and_compound_join_share_fixture():
    sql = ("SELECT e.title FROM events e JOIN refs r ON e.href=r.href AND e.region=r.region "
           "WHERE lower(e.title) LIKE ('%' || {needle:TEXT} || '%') AND e.region IN ('east')")
    c = {"finding": "one", "baseline_sql": sql, "tables": ["events", "refs"], "params": {"needle": "ticket"},
         "reconstruction": {"representative": True}}
    defs = [{"name": "events", "create_sql": "CREATE TABLE events(href TEXT, region TEXT, title TEXT)"},
            {"name": "refs", "create_sql": "CREATE TABLE refs(href TEXT, region TEXT)"}]
    _, profile, _ = baseline.extend({"engine": "sqlite", "table_definitions": defs, "candidates": [c]}, None, {}, "sqlite")
    values = {t["name"]: {v["column"]: v["value"] for v in t["fixtures"][0]["values"]} for t in profile["tables"]}
    assert values["events"]["title"] == "ticket"
    assert values["events"]["region"] == values["refs"]["region"] == "east"
    assert values["events"]["href"] == values["refs"]["href"]
    assert not list(search_terms("SELECT * FROM events WHERE title NOT LIKE {x:TEXT}", {"x": "%no%"}, schema()))


def run(db, sql, params):
    c = {"finding": "one", "baseline_sql": sql, "tables": ["events"], "params": params, "variants": []}
    record = bench.bench_candidate(db, c, 1, lambda _: None)
    outcome = blockers.candidate_outcome("sqlite", c, record, [], [], {"events": 2}, {},
                                         blockers.settings_of(None), floors=(1000000, 1000))
    return record, outcome


def test_index_miss_retries_on_a_single_correlated_row():
    with SqliteSandbox() as db:
        db.execute("CREATE TABLE events(owner TEXT, tag TEXT, created INT, PRIMARY KEY(owner, tag))")
        db.execute("INSERT INTO events VALUES ('one','red',5), ('two','blue',10)")
        sql = "SELECT owner FROM events WHERE owner={o:TEXT} AND tag={t:TEXT} AND created>{x:INT}"
        record, outcome = run(db, sql, {"o": "one", "t": "blue", "x": 8})
        assert record["baseline"]["result_rows"] == 0 and record["baseline"]["pages"] > 0
        assert record["matched_run"]["params"] == {"o": "two", "t": "blue", "x": "8"}
        assert record["matched_run"]["pages"] > 0 and record["matched_run"]["result_rows"] == 1
        assert outcome["evidence"]["measured_on"] == "matched_run"
        assert outcome["evidence"]["result_rows"] == 1


@pytest.mark.parametrize("selection", ["created", "count(*)", "coalesce(sum(created),0)"])
def test_empty_index_probe_or_empty_aggregate_is_inconclusive(selection):
    with SqliteSandbox() as db:
        db.execute("CREATE TABLE events(created INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO events VALUES (1), (2)")
        sql = f"SELECT {selection} FROM events WHERE created > {{start:INT}}"
        record, outcome = run(db, sql, {"start": 7})
        assert record["baseline"]["pages"] > 0
        assert record["parameters_match_no_rows"]["matched_inputs"] == 0
        assert outcome["reason"] == "parameters_match_no_rows" and outcome["state"] == "not_judged"
        record, outcome = run(db, sql, {"start": 1})
        assert "parameters_match_no_rows" not in record and "matched_run" not in record
        assert outcome["reason"] == "already_cheap_measured"


def test_quoted_keyword_is_a_column_and_shares_the_parameter_fixture():
    sql = """SELECT * FROM notes WHERE owner={who:TEXT} AND "by" IS NULL AND "case" IN ('new', 'sent')"""
    c = {"finding": "one", "baseline_sql": sql, "tables": ["notes"], "params": {"who": "owner1"},
         "reconstruction": {"representative": True}}
    defs = [{"name": "notes", "create_sql": 'CREATE TABLE notes(owner TEXT, "by" INTEGER, "case" TEXT)'}]
    _, profile, _ = baseline.extend({"engine": "sqlite", "table_definitions": defs, "candidates": [c]}, None, {}, "sqlite")
    vals = [{v["column"]: v["value"] for v in f["values"]} for f in profile["tables"][0]["fixtures"]]
    assert vals[0] == {"owner": "owner1", "by": None, "case": "new"}
    assert vals[1]["case"] == "sent"


def test_reconstructed_join_respects_numeric_types():
    sql = "SELECT a.x FROM a JOIN b ON a.x = b.x"
    c = {"finding": "one", "baseline_sql": sql, "tables": ["a", "b"], "params": {},
         "reconstruction": {"representative": True}}
    defs = [{"name": t, "create_sql": f"CREATE TABLE {t}(x INTEGER)"} for t in c["tables"]]
    _, profile, _ = baseline.extend({"engine": "sqlite", "table_definitions": defs, "candidates": [c]}, None, {}, "sqlite")
    for t in profile["tables"]:
        assert t["fixtures"][0]["values"] == [{"column": "x", "value": 1}]


def test_narrow_proof_rebuilds_reconstruction_fixtures(tmp_path):
    import json
    from typer.testing import CliRunner
    from codecop.cli import app

    out = tmp_path / "out"
    out.mkdir()
    c = {"finding": "Q-001", "id": "q", "site": {"file": "read.py", "line": 4}, "title": "Read events", "tables": ["events"], "params": {"lo": 1700000000, "hi": 1700086400},
         "baseline_sql": "SELECT * FROM events WHERE created BETWEEN {lo:INTEGER} AND {hi:INTEGER}",
         "reconstruction": {"digest": "sample"}, "variants": []}
    defs = [{"name": "events", "create_sql": "CREATE TABLE events(created INTEGER)"}]
    rank = {"engine": "sqlite", "engine_version": "", "table_definitions": defs, "candidates": [c]}
    (out / "rank.json").write_text(json.dumps(rank))
    (out / "profile.json").write_text(json.dumps({"engine": "sqlite", "tables": []}))
    (out / "inventory.json").write_text(json.dumps({"repo": {"root": str(tmp_path)}, "call_sites": [], "tables": []}))
    args = ["bench", str(tmp_path), "--out", str(out), "--runs", "1", "--max-rows", "500", "--scales", "1",
            "--no-scenarios", "--no-groups", "--no-joins", "--no-loops", "--no-advisor"]
    for extra in ([], ["--only", "Q-001", "--loop-sites", ""]):
        result = CliRunner().invoke(app, [*args, *extra])
        assert result.exit_code == 0, result.output
        doc = json.loads((out / "bench.json").read_text())
        assert doc["scales"][-1]["findings"][0]["baseline"]["result_rows"] > 0
    assert len(doc["passes"]) >= 1


def test_count_over_derived_table_checks_its_input():
    from codecop.sqlite_fixtures import empty_aggregate

    with SqliteSandbox() as db:
        db.execute("CREATE TABLE events(created INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO events VALUES (1), (2)")
        sql = "SELECT count(1) FROM (SELECT 1 FROM events WHERE created > {start:INT}) AS wrapped"
        assert run(db, sql, {"start": 7})[1]["reason"] == "parameters_match_no_rows"
        assert run(db, sql, {"start": 1})[1]["reason"] == "already_cheap_measured"
        assert not empty_aggregate(db, "SELECT (SELECT count(*) FROM events) FROM events WHERE 0", {})


@pytest.mark.parametrize("wrapped", [False, True])
def test_empty_scalar_needs_a_witness_for_the_full_filter(wrapped):
    with SqliteSandbox() as db:
        db.execute("CREATE TABLE events(owner TEXT, created INT, PRIMARY KEY(owner, created))")
        db.execute("INSERT INTO events VALUES ('one',5), ('two',10)")
        where = "FROM events WHERE owner={o:TEXT} AND created>{x:INT}"
        sql = "SELECT count(*) " + (f"FROM (SELECT 1 {where}) AS wrapped" if wrapped else where)
        record, outcome = run(db, sql, {"o": "missing", "x": 8})
        assert record["baseline"]["matched_inputs"] == 0
        assert record["matched_run"]["params"] == {"o": "two", "x": "8"}
        assert outcome["evidence"]["measured_on"] == "matched_run"
        # Rebinding only the owner could still return a scalar on an impossible window.
        record, outcome = run(db, sql, {"o": "missing", "x": 12})
        assert "matched_run" not in record
        assert outcome["state"] == "not_judged"
        assert record["parameters_match_no_rows"]["matched_inputs"] == 0


def test_filtered_scalar_preserves_outer_predicate_and_other_aggregates():
    from codecop.sqlite_fixtures import empty_aggregate
    with SqliteSandbox() as db:
        db.execute("CREATE TABLE events(owner TEXT, created INT)")
        db.execute("INSERT INTO events VALUES ('one',5), ('two',10)")
        count = "count(*) filter (where owner='two')"
        assert empty_aggregate(db, f"SELECT {count} FROM events WHERE created<10", {}) is True
        assert empty_aggregate(db, f"SELECT {count} FROM events WHERE created=10", {}) is False
        for other in ("count(*)", "sum(created) filter (where owner='one')"):
            assert empty_aggregate(db, f"SELECT {count}, {other} FROM events WHERE created<10", {}) is False
