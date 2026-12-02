"""Scan time: table sizes by bytes, the order bench work runs in, the time budget, the insert-cost band."""


from codecop import bench, benchorder, engines

CREATE = "CREATE TABLE t{n} (id INTEGER PRIMARY KEY, k INTEGER, body TEXT)"


def _rank(n_tables: int = 3) -> dict:
    defs = [{"name": f"t{i}", "create_sql": CREATE.format(n=i)} for i in range(n_tables)]
    cands = [{"finding": f"B-{i}", "id": f"s{i}", "tables": [f"t{i}"], "params": {"k": 3}, "baseline_pass": True,
              "baseline_sql": f"SELECT id FROM t{i} WHERE k = {{k:INTEGER}}", "variants": []} for i in range(n_tables)]
    return {"engine": "sqlite", "engine_version": "", "table_definitions": defs, "candidates": cands}


def _profile(n_tables: int = 3, rows: int = 4000, width: int = 40) -> dict:
    return {"tables": [{"name": f"t{i}", "rows": rows, "fixtures": [], "columns": [
        {"name": "k", "kind": "key", "distinct": 50}, {"name": "body", "kind": "text", "avg_len": width}]} for i in range(n_tables)]}


def test_time_budget_stop_leaves_the_rest_for_continue(tmp_path):
    engines.get("sqlite").work_dir = str(tmp_path)
    calls = {"n": 0}

    class AfterFirst(benchorder.Deadline):
        def due(self):          # reached once the hottest load group was measured
            calls["n"] += 1
            return calls["n"] > 2
    try:
        result = bench.run(_rank(3), _profile(3), max_rows=4000, scales=(0.5, 1.0), runs=1, realism=(), deadline=AfterFirst(0.0, "stop"),
                           on_budget=lambda part: None, heat={"B-2": 5.0, "B-1": 1.0, "B-0": 0.0},
                           settings={"skip_scales_that_add_nothing": False})
    finally:
        engines.get("sqlite").work_dir = None
    assert result["partial"] and result["time_budget"]["mode"] == "stop"
    largest = result["scales"][-1]
    assert {f["finding"] for f in largest["findings"] if (f.get("not_benchmarked") or {}).get("reason") == "time_budget"} == {"B-0", "B-1", "B-2"}
    first = {f["finding"]: f for f in result["scales"][0]["findings"]}
    assert first["B-2"]["baseline"]["ok"], "the hottest statement was measured before the budget"
    assert first["B-0"]["not_benchmarked"]["reason"] == "time_budget"
    assert result["outcomes"]["B-1"]["reason"] == "time_budget"


