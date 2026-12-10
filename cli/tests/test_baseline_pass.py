"""The baseline pass's placeholder typing and ORM-expression translation (baseline.py): the parts with real logic."""

from codecop import baseline

CFG = baseline.settings_of(None)


def test_typed_sql_postgres_columns_limit_and_any():
    types = {"orders": {"id": "uuid", "tenant_id": "text", "created_at": "timestamp with time zone"}}
    sql = "SELECT id FROM orders o WHERE o.tenant_id = $1 AND created_at >= $2 AND id = ANY($3) LIMIT $4"
    out, params, why = baseline.typed_sql(sql, ["orders"], types, "postgres", CFG)
    assert why == ""
    assert "{p1:text}" in out and "{p2:timestamptz}" in out and "{p3:uuid[]}" in out and "{p4:bigint}" in out
    assert params["p1"]["op"] == "=" and params["p1"]["column"] == "tenant_id"
    assert params["p2"]["value"] == CFG["time_low"]          # a lower bound under every generated row
    assert params["p4"]["value"] == CFG["limit_value"]


def test_join_keys_are_one_value_on_both_sides():
    by_table = {"items": {"columns": [{"name": "id", "kind": "unique"}, {"name": "flow_id", "kind": "key"}]},
                "flows": {"columns": [{"name": "id", "kind": "unique"}, {"name": "user_id", "kind": "key"}]}}
    assert baseline.join_pairs("SELECT 1 FROM items i JOIN flows f ON i.flow_id = f.id WHERE f.user_id = {p1:uuid}", by_table,
                               ["items", "flows"]) == [(("items", "flow_id"), ("flows", "id"))]
    cand = {"finding": "B-j", "baseline_sql": "SELECT 1 FROM items JOIN flows ON items.flow_id = flows.id", "params": {},
            "tables": ["items", "flows"], "_column_types": {"items": {"flow_id": "uuid"}, "flows": {"id": "uuid"}}}
    baseline._fixtures(cand, by_table, {"fixture_share": 0.002, "fixture_min_rows": 20})
    assert by_table["items"]["fixtures"][0]["values"] == [{"column": "flow_id", "value": "00000000-0000-4000-8000-000000000001"}]
    assert "fixtures" not in by_table["flows"], "a unique key is not set on fixture rows: its first generated row holds the value"




def test_table_no_repository_defines_is_inferred_from_its_statements_and_labelled():
    def site(i, sql, engine="clickhouse"):
        from codecop.sqlinfo import analyze
        info = analyze(sql, engine)
        return {"id": f"s{i}", "file": f"app/q{i}.rs", "line": 1, "sql": sql, "engine": engine, "statement": info.kind,
                "tables": info.tables, "parse_ok": info.parse_ok, "sql_hash": f"h{i}", "resolution": "literal", "kind": "call"}
    inv = {"tables": [], "call_sites": [
        site(1, "SELECT id, payload.kind AS k FROM events FINAL WHERE tenant = {t:UUID} AND ts >= now() - INTERVAL 1 DAY"),
        site(2, "SELECT count() FROM events FINAL WHERE tenant = {t:UUID} AND has(tags, 'x') AND sum_ms > 3"),
        site(3, "SELECT id FROM accounts WHERE org_id = $1::uuid AND created_at > now()", "postgres")]}
    rank, _, doc = baseline.extend(None, None, inv, "clickhouse")
    d = next(x for x in rank["table_definitions"] if x["name"] == "events")
    assert d["inferred"] and d["from_usage"] and d["inferred_from"] == 2
    assert "ReplacingMergeTree" in d["create_sql"] and "ORDER BY (`tenant`, `ts`, `id`)" in d["create_sql"]
    for col, typ in (("tenant", "UUID"), ("ts", "DateTime64(3)"), ("tags", "Array(String)"), ("payload", "JSON"), ("sum_ms", "Int64")):
        assert f"`{col}` {typ}" in d["create_sql"], col
    assert all(e["state"] == "candidate" for e in doc["statements"])
    rank, _, _ = baseline.extend(None, None, inv, "postgres")
    d = next(x for x in rank["table_definitions"] if x["name"] == "accounts")
    assert '"org_id" uuid' in d["create_sql"] and 'CREATE INDEX ON "accounts" ("org_id", "created_at")' in d["create_sql"]
    off = baseline.settings_of({"usage_definitions": False})
    _, _, doc = baseline.extend(None, None, inv, "clickhouse", settings=off)
    assert {e["reason"] for e in doc["statements"]} == {"table_not_pulled"}


def test_plan_gate_repairs_the_schema_never_the_statement_and_labels_it():
    """A column the statement reads and its table's definition lacks is added (the server's error names it); the
    statement's text is kept, and the definition is labelled as repaired (a finding on it is assembled)."""
    from codecop import plangate
    from codecop.engines.base import QueryError

    class Sandbox:
        loaded: dict = {}

        def __init__(self):
            self.cols = {"events": {"id"}}

        def create_table(self, d):
            self.cols[d["name"]] = set(__import__("re").findall(r"`(\w+)`", d["create_sql"]))

        def execute(self, sql, params=None):
            if sql.startswith("EXPLAIN") and "extra" not in self.cols["events"]:
                raise QueryError("Code: 47. DB::Exception: Unknown expression identifier `extra` in scope SELECT id, extra FROM events. "
                                 "(UNKNOWN_IDENTIFIER)")

        def release(self, names):
            pass

    sql = "SELECT id, extra FROM events WHERE id = {p1:String}"
    rank = {"engine": "clickhouse", "table_definitions": [{"name": "events", "create_sql": "CREATE TABLE events (`id` String) "
                                                           "ENGINE = MergeTree ORDER BY id", "source": "repository"}],
            "candidates": [{"finding": "B-1", "baseline_pass": True, "baseline_sql": sql, "params": {"p1": "x"}, "tables": ["events"]}]}
    out, record = plangate.run(Sandbox(), rank)
    assert record["planned"] == 1 and record["repaired"] == 1 and record["repairs"] == {"add_column": 1}
    assert out["candidates"][0]["baseline_sql"] == sql, "the statement under test is never rewritten"
    d = out["table_definitions"][0]
    assert "`extra` String" in d["create_sql"] and d["inferred"] and d["inferred_from"] and d["plan_repaired"]
    _, off = plangate.run(Sandbox(), rank, settings={"plan_repair_rounds": 0})
    assert off["planned"] == 0 and off["by_class"] == {"column": 1}


def test_plan_gate_agent_asks_once_per_statement_caches_and_stops_on_the_budget(tmp_path):
    """Money: the plan gate's agent asks once per statement, never past its call cap, reuses a cached answer for the same
    text and error, and asks nothing more once the run's budget refuses a call."""
    from codecop import planagent

    class Res:
        def __init__(self, out, cost):
            self.output, self.cost_usd = out, cost

    class Runner:
        def __init__(self, fail=False):
            self.calls, self.fail = 0, fail

        def run(self, prompt, schema, cwd, **kw):
            self.calls += 1
            if self.fail:
                raise RuntimeError("budget reached: $0.00 of the run budget is left")
            return Res({"changes": [], "why": "the server lacks the feature"}, 0.01)

    class Fixer:
        engine, defs = "clickhouse", {}

        def key(self, t):
            return t

    st = {"cache_dir": str(tmp_path), "calls": 2}
    cands = [{"finding": f"B-{i}", "baseline_sql": f"SELECT {i}", "tables": []} for i in range(4)]
    r = Runner()
    a = planagent.Asker(r, tmp_path, st)
    for c in cands + cands[:1]:
        assert a(Fixer(), c, "Syntax error") is None
    assert r.calls == 2 and a.stats["skipped_cap"] == 2 and a.stats["declined"] == 2
    again = planagent.Asker(Runner(), tmp_path, st)
    again(Fixer(), cands[0], "Syntax error")
    assert again.runner.calls == 0 and again.stats["cached"] == 1
    refused = planagent.Asker(Runner(fail=True), tmp_path, {**st, "calls": 10})
    for c in cands[2:]:
        refused(Fixer(), c, "Syntax error")
    assert refused.runner.calls == 1 and refused.stats["stopped"] == "budget"
