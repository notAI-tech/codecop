"""How a statement production ran is benchmarked: on which description of its tables, with how many rows of its own,
in which time window, in which group of tables, and when its measurement says nothing."""

from datetime import datetime, timezone

from codecop import bench, catalog_profile, datagen, fidelity, profile as profile_mod
from codecop.engines.base import Measurement
from codecop.realdb import facts as facts_mod

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def test_a_fixture_holds_the_rows_a_run_reads_inside_its_window_as_rows_of_the_sandbox_table():
    prof = {"tables": [{"name": "events", "rows": 10_000_000, "columns": [
        {"name": "ts", "kind": "timestamp", "days_back": 10}, {"name": "tenant", "kind": "key", "distinct": 50}],
        "fixtures": [{"id": "O-001", "share": 0.0001, "target_rows": 1000, "window": {"columns": ["ts"], "hours": 24},
                      "values": [{"column": "tenant", "value": "t-1"}]},
                     {"id": "O-002", "share": 0.0001, "target_rows": 900_000, "values": [{"column": "tenant", "value": "t-2"}]}]}]}
    out, notes = bench.target_shares(prof, {"events": 50_000})
    one, two = out["tables"][0]["fixtures"]
    assert abs(one["share"] - 1000 / (50_000 * 0.1)) < 1e-6 and one["share_estimated"] == one["share"], "a tenth of the rows lie in 24 h of 10 days"
    assert two["share"] == fidelity.MAX_SHARE and next(n for n in notes if n["fixture"] == "O-002")["capped"], \
        "more rows than half the sandbox table: capped, and said"
    assert prof["tables"][0]["fixtures"][0]["share"] == 0.0001, "the profile given is not changed"


def test_times_follow_the_real_rows_per_partition_and_two_times_of_one_window_share_a_draw():
    spread = {"name": "ts", "kind": "timestamp", "by_age": {"unit": "month", "shares": [0.6, 0.3, 0.1]}}
    assert abs(datagen.window_share(spread, 24) - 0.6 * 24 / (30.44 * 24)) < 1e-6
    assert datagen.window_share({"name": "ts", "kind": "timestamp", "days_back": 4, "distribution": "skewed"}, 24) == 0.5
    assert datagen.window_share({"name": "ts", "kind": "expr", "sql": "now()"}, 24) is None, "only the server knows an expression"
    seeds = datagen._Seeds(1000)
    sql = datagen.seconds_back(spread, seeds)
    assert sql.startswith("((multiIf(") and "2592000" not in sql and "2630016" in sql, "a period of the month is picked by its share"
    a = datagen.seconds_back({"name": "received_time", "kind": "timestamp", "days_back": 30, "time_seed": "t:received_time"}, datagen._Seeds(1000))
    b = datagen.seconds_back({"name": "event_time", "kind": "timestamp", "days_back": 30, "time_seed": "t:received_time"}, datagen._Seeds(2000))
    assert a == b, "one moment: the same draw whatever the column's place"
    ms = datagen.column_expr({"name": "event_time", "kind": "timestamp", "days_back": 3, "epoch": "ms"}, "UInt64", datagen._Seeds(1000), realism=())
    assert "toUnixTimestamp64Milli" in ms, "a number column read as milliseconds holds milliseconds"


class Fake:
    engine = "clickhouse"

    def __init__(self, newest):
        self.newest = newest

    def column_types(self, table):
        return {"ts": "DateTime", "tenant": "String"}

    def rows(self, sql, params=None):
        return [{"v": self.newest}]


def test_the_time_window_ends_where_the_sandboxs_data_ends():
    cand = {"finding": "O-001", "tables": ["events"], "params": {"p_ts": "2026-11-27 12:00:00", "p_ts_2": "2026-11-28 12:00:00"},
            "observed": {"time_window_hours": 24, "params": {
                "p_ts": {"column": "ts", "time": {"at": "start", "form": "text"}},
                "p_ts_2": {"column": "ts", "time": {"at": "end", "form": "text"}}}}}
    out = bench.anchor_times(Fake("2026-11-26 06:00:00"), [cand], "2026-11-28 15:00:00.000000")
    assert cand["params"] == {"p_ts": "2026-11-25 06:00:00", "p_ts_2": "2026-11-26 06:00:00"}, "an agent's data that ends two days ago"
    assert out[0]["basis"] == "the newest events.ts in the sandbox"
    bench.anchor_times(Fake(""), [cand], "2026-11-28 15:00:00.000000")
    assert cand["params"]["p_ts_2"] == "2026-11-28 15:00:00" and cand["time_window"]["basis"] == "the benchmark's clock"


def test_tables_no_candidate_reads_together_are_loaded_in_groups_packed_by_measured_memory():
    defs = [{"name": n, "create_sql": f"CREATE TABLE {n} (a String) ENGINE = MergeTree ORDER BY a"} for n in ("a", "b", "c", "d")]
    rank = {"engine": "clickhouse", "table_definitions": defs, "candidates": [
        {"finding": "O-001", "tables": ["a", "b"]}, {"finding": "O-002", "tables": ["b"]}, {"finding": "O-003", "tables": ["c"]},
        {"finding": "O-004", "tables": ["d"]}]}
    by_name = {n: {"name": n, "rows": 1000, "columns": [{"name": "a", "kind": "text", "avg_len": 100}]} for n in "abcd"}
    planned = {"a": 1000, "b": 4000, "c": 1000, "d": 1000}
    related = {"relations": [{"table": "d", "parent": "c"}]}
    groups = bench.plan_groups(rank, related, planned, by_name, {}, (), {})
    assert [sorted(g["findings"]) for g in groups] == [["O-001", "O-002"], ["O-003", "O-004"]], "a shared table or a relation: one group"
    assert len(bench.plan_groups(rank, related, planned, by_name, {}, (), {"group_loads": False})) == 1

    class Sb:
        load_memory_share = 0.6

        def _load_memory_budget(self):
            return 1_000_000
    first, rest, budget = bench.take_group(groups, None, Sb(), planned, by_name, {}, (), {})
    assert first["findings"] == {"O-001", "O-002"} and len(rest) == 1 and budget == 1_000_000, "nothing measured yet: one group"
    both, rest, _ = bench.take_group(groups, 1e-9, Sb(), planned, by_name, {}, (), {})
    assert both["findings"] == {"O-001", "O-002", "O-003", "O-004"} and not rest, "measured small: the next one joins"
    alone, rest, _ = bench.take_group(groups, 10.0, Sb(), planned, by_name, {}, (), {})
    # measured large: a group that does not fit is split by candidate (each needs only its tables), and a candidate that
    # alone does not fit is loaded with fewer rows (row_factor) instead of failing
    assert alone["findings"] == {"O-001"} and alone["tables"] == {"a", "b"} and alone["split"] and 0 < alone["row_factor"] < 1
    assert [sorted(g["findings"]) for g in rest] == [["O-002"], ["O-003", "O-004"]] and rest[0]["tables"] == {"b"}


def test_an_aggregate_whose_median_run_read_only_the_key_found_nothing():
    spread = {"rows_read": [6000, 75000, 2200000], "bytes_read": [7000, 10800000, 281000000], "rows_returned": [1, 1, 1]}
    assert fidelity.matched_nothing({"spread": spread})[0], "one row always, 1 byte per row against 144"
    busy = {**spread, "bytes_read": [700_000, 10800000, 281000000]}
    assert not fidelity.matched_nothing({"spread": busy})[0]
    assert fidelity.matched_nothing({"spread": {**spread, "rows_returned": [0, 3, 9]}}) == (True, "")
    # the empty run changes only the value of the deepest key column the fixture sets
    prof = {"tables": [{"name": "orders", "columns": [], "fixtures": [{"id": "O-006", "values": [
        {"column": "tenant_id", "value": "tenant-o006"}, {"column": "member_id", "value": "member-o006"}]}]}]}
    cand = {"finding": "O-006", "tables": ["orders"], "params": {"tenant": "tenant-o006", "member": "member-o006"}}
    out, notes = fidelity.empty_runs([cand], {"O-006": {"spread": spread}}, prof, None, {"orders": ["tenant_id", "member_id", "order_id"]})
    assert out["param_overrides"]["O-006"] == {"member": "member-o006-none"} and "read the key" in notes[0]["because"]


def test_two_catalog_only_tables_a_statement_joins_keep_the_join():
    sql = ("SELECT * FROM (SELECT order_id, store_id FROM orders WHERE tenant_id = {t:String}) AS l INNER JOIN "
           "(SELECT order_id, store_id FROM shipments WHERE tenant_id = {t:String}) AS r USING (order_id, store_id)")
    assert catalog_profile.joins_of(sql, ["orders", "shipments"]) == [("orders", "shipments", [("order_id", "order_id"), ("store_id", "store_id")])]
    on = "SELECT 1 FROM settings AS s INNER JOIN users AS u ON u.user_id = s.user_id WHERE s.k = 'x'"
    assert catalog_profile.joins_of(on, ["settings", "users"]) == [("settings", "users", [("user_id", "user_id")])]
    by_table = {n: {"name": n, "columns": [{"name": "tenant_id", "kind": "key", "distinct": 9}, {"name": "order_id", "kind": "key", "distinct": 900},
                                           {"name": "store_id", "kind": "key", "distinct": 90}],
                    "fixtures": [{"id": "O-005", "values": [{"column": "tenant_id", "value": "tenant-o005"}]}]} for n in ("orders", "shipments")}
    notes = catalog_profile.link_joins(by_table, {"finding": "O-005", "baseline_sql": sql, "tables": ["orders", "shipments"]}, set())
    rel = by_table["shipments"]["relations"][0]
    assert (rel["column"], rel["parent_table"]) == ("order_id", "orders") and notes
    assert [s["column"] for s in rel["same_as_parent"]] == ["tenant_id", "store_id"], "the tenant first: a pinned tenant keeps its rows"
    assert not catalog_profile.link_joins(by_table, {"finding": "O-005", "baseline_sql": sql, "tables": ["orders", "shipments"]}, {"shipments"}), \
        "an agent's table keeps the agent's relations"


class Measuring:
    engine = "clickhouse"
    floor_bytes = floor_rows = 0

    def measure(self, sql, params=None, runs=1):
        return Measurement(ok=True, read_rows=8192, read_bytes=80_000, result_rows=0, result_hash="h")

    def result_hash(self, sql, params=None):
        return "h"

    def storage_bytes(self, tables, setup):
        return 0

    def apply_setup(self, statements):
        return []

    def undo_setup(self, statements):
        return None


def test_parameters_that_match_no_rows_are_not_judged():
    from codecop import blockers
    cand = {"finding": "O-009", "tables": ["t"], "baseline_sql": "SELECT a FROM t WHERE k = {k:String}", "params": {"k": "x"},
            "sql_from": "query_log", "variants": [{"kind": "rewrite", "sql": "SELECT a FROM t PREWHERE k = {k:String}", "same_results": True}]}
    production = {"rows_read_per_run": 9000, "bytes_read_per_run": 90_000, "rows_returned_per_run": 12}
    rec = bench.bench_candidate(Measuring(), cand, 1, lambda m: None, production=production)
    assert rec["parameters_match_no_rows"]["production_rows_returned"] == 12
    v = rec["variants"][0]
    assert v["verdict"] == "untested" and v["reason"].startswith("could not be judged: the parameters match no rows") and v["measured_verdict"]
    o = blockers.candidate_outcome("clickhouse", cand, rec, blockers.variants_from_bench(rec, cand["variants"]), [], {}, {}, blockers.settings_of(None))
    assert (o["state"], o["reason"]) == ("not_judged", "parameters_match_no_rows")
    # a typical run production's own median finds nothing in is a run that finds nothing: not this case
    quiet = bench.bench_candidate(Measuring(), cand, 1, lambda m: None, production={**production, "rows_returned_per_run": 0})
    assert "parameters_match_no_rows" not in quiet


def catalog_facts():
    def col(name, type_, **kw):
        return {"name": name, "type": type_, "compressed_bytes": 0, "uncompressed_bytes": 0, "default_kind": "", **kw}
    tables = [{"database": "db", "name": "incidents", "engine": "MergeTree", "rows": 100_000, "sorting_key": "tenant, received_time",
               "create_sql": "CREATE TABLE db.incidents (tenant String, received_time DateTime64(3), event_time UInt64) ENGINE = MergeTree ORDER BY (tenant, received_time)",
               "columns": [col("tenant", "String"), col("received_time", "DateTime64(3)"), col("event_time", "UInt64")]},
              {"database": "db", "name": "logs", "engine": "MergeTree", "rows": 50_000, "sorting_key": "tenant",
               "create_sql": "CREATE TABLE db.logs (tenant String, ts DateTime) ENGINE = MergeTree ORDER BY tenant",
               "columns": [col("tenant", "String"), col("ts", "DateTime")]}]
    return facts_mod.Facts({"connections": {"c": {"engine": "clickhouse", "tables": tables}}}, {"engines": {"clickhouse": {}}}, None)


def test_each_table_says_whether_its_description_is_the_agents_or_the_catalogs():
    facts = catalog_facts()
    params = {"p_tenant": {"type": "String", "column": "tenant", "op": "=", "clause": "where"},
              "lo": {"type": "Int64", "column": "received_time", "op": ">=", "clause": "where", "time": {"at": "start", "form": "ms"}},
              "lo_e": {"type": "UInt64", "column": "event_time", "op": ">=", "clause": "where", "time": {"at": "start", "form": "ms"}, "epoch_unit": "ms"}}
    cand = {"finding": "O-001", "id": "s1", "tables": ["incidents", "logs"], "params": {"p_tenant": "tenant-o001", "lo": 1, "lo_e": 1},
            "baseline_sql": ("SELECT count() FROM incidents WHERE tenant = {p_tenant:String} AND received_time >= fromUnixTimestamp64Milli({lo:Int64}) "
                             "AND event_time >= {lo_e:UInt64} AND tenant IN (SELECT tenant FROM logs)"),
            "variants": [], "observed": {"production": {"rows_read_per_run": 5000, "spread": {"rows_read": [4000, 9000, 20000],
                                                                                              "bytes_read": [1, 2, 3], "rows_returned": [1, 1, 1]}},
                                         "time_window_hours": 24, "params": params, "epoch_columns": {"event_time": "ms"}}}
    agent = {"engine": "clickhouse", "tables": [{"name": "logs", "rows": 50_000, "columns": [{"name": "tenant", "kind": "key", "distinct": 30}],
                                                 "fixtures": []}]}
    rank, prof, notes = catalog_profile.augment(None, agent, {"candidates": [cand]}, facts, "clickhouse")
    added = rank["candidates"][0]
    assert added["observed"]["profile_basis"] == {"incidents": "catalog only", "logs": "agent profile"}
    assert any(n.startswith("logs: agent profile") for n in notes) and any(n.startswith("incidents: catalog only") for n in notes)
    incidents = next(t for t in prof["tables"] if t["name"] == "incidents")
    specs = {c["name"]: c for c in incidents["columns"]}
    assert specs["event_time"]["kind"] == "timestamp" and specs["event_time"]["epoch"] == "ms", "a number read as milliseconds is a time"
    assert specs["event_time"]["time_seed"] == specs["received_time"]["time_seed"], "one window on two times: one moment"
    fx = incidents["fixtures"][0]
    assert fx["target_rows"] == 4000 and fx["window"] == {"columns": ["event_time", "received_time"], "hours": 24.0}
    assert next(t for t in prof["tables"] if t["name"] == "logs")["columns"] == agent["tables"][0]["columns"], "the agent's columns stay"
    # the paid step for what the agent has not described: planned (and estimated) without running it
    plan = profile_mod.observed_plan({"candidates": [cand]}, {"tables": agent["tables"], "agent": {"cost_usd": 0.4}}, facts, "clickhouse", "25.8")
    assert plan["tables"] == ["incidents"] and plan["estimate"]["cost_low_usd"] == 0.4 and plan["rank"]["candidates"][0]["finding"] == "O-001"
    merged = profile_mod.merge_observed({"tables": agent["tables"]}, {"tables": [{"name": "incidents", "columns": []}, {"name": "logs", "columns": []}],
                                                                      "agent": {"cost_usd": 0.5}}, plan["tables"])
    assert [t["name"] for t in merged["tables"]] == ["logs", "incidents"] and merged["tables"][0]["columns"] == agent["tables"][0]["columns"]


def test_fixtures_on_tables_no_fixture_shares_have_the_row_numbers_to_themselves_and_heavy_runs_yield_first():
    tables = [{"name": "a", "fixtures": [{"id": "O-001", "share": 0.5}, {"id": "O-001~heavy", "share": 0.5}, {"id": "O-002", "share": 0.3}]},
              {"name": "b", "fixtures": [{"id": "O-002", "share": 0.3}]},
              {"name": "c", "fixtures": [{"id": "O-003", "share": 0.6}]}]
    placed = datagen.place_fixtures(tables)
    assert placed["O-003"]["start"] == 0.0 and placed["O-003"]["width"] == 0.5, "c shares no fixture with a or b: its own rows (at most half)"
    assert placed["O-001"]["width"] == 0.5 and placed["O-002"]["width"] == 0.3, "the typical runs keep their rows"
    assert abs(placed["O-001~heavy"]["width"] - 0.1) < 1e-9, "the heavy run takes what is left of 0.9"
    spans = sorted((p["start"], p["start"] + p["width"]) for k, p in placed.items() if k != "O-003")
    assert all(a[1] <= b[0] + 1e-12 for a, b in zip(spans, spans[1:])), "within one group the slices do not overlap"
