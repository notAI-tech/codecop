"""PostgreSQL sandbox builds: each test is one case the builder must handle, on a minimal invented case.

- an enum column's loop parameter and fixture took `status_1` (the column's name and an index): the whole `job`
  table was refused ("invalid input value for enum job_status_enum")
- endTime and startTime drawn independently, up to 60 days apart: `(EXTRACT(EPOCH FROM ("endTime" - "startTime"))
  * 1000)::INTEGER` overflowed ("integer out of range") and the baseline failed
- the advisor proposed an index on `total_spend`, the alias of SUM(spend) a statement orders by: "column does not exist"

Tests marked `sandbox` run on a real PostgreSQL container and are skipped without a runtime."""

import pytest

from codecop import advisor as A
from codecop import datagen_postgres, loopschema
from codecop.datagen import place_fixtures
from codecop.engines.base import find_runtime

JOB = ("CREATE TYPE job_status_enum AS ENUM ('queued','in_progress','completed','failed','cancelled','timed_out','suspended'); "
       "CREATE TABLE job (job_id uuid NOT NULL, flow_id uuid NOT NULL, status job_status_enum NOT NULL, "
       "created_timestamp timestamptz NOT NULL, PRIMARY KEY (job_id))")


# ---- enum labels ----------------------------------------------------------------------------------------------

def test_enum_labels_are_read_from_the_definition():
    assert loopschema.enum_labels(JOB, "job", "status")[:2] == ["queued", "in_progress"]
    assert loopschema.enum_labels(JOB, "job", "flow_id") == []
    assert loopschema.enum_labels("CREATE TABLE t (a text)", "t", "a") == []


def test_a_loop_parameter_on_an_enum_column_takes_a_label_not_status_1():
    cand = {"finding": "LM-001", "baseline_sql": "SELECT job_id FROM job WHERE status = {status_1:text}",
            "synthesized": {"status_1": {"table": "job", "column": "status"}}, "params": {}}
    by_table = {"job": {"name": "job", "columns": [{"name": "status", "kind": "categorical",
                                                    "values": [{"value": "failed", "weight": 7}, {"value": "completed", "weight": 85}]}]}}
    loopschema._values_on_rows(cand, by_table, loopschema.settings_of(None), {"job": JOB})
    assert cand["params"]["status_1"] == "completed"            # the profile's most common label
    fx = by_table["job"]["fixtures"][0]["values"]
    assert fx == [{"column": "status", "value": "completed"}]
    # no profile for the column: the type's first label
    cand2 = {**cand, "finding": "LM-002", "params": {}}
    loopschema._values_on_rows(cand2, {"job": {"name": "job", "columns": []}}, loopschema.settings_of(None), {"job": JOB})
    assert cand2["params"]["status_1"] == "queued"


def test_a_fixture_value_outside_the_enum_is_left_out_of_the_load():
    fixtures = [{"id": "LM-001", "share": 0.01, "min_rows": 20, "values": [{"column": "status", "value": "status_1"},
                                                                          {"column": "flow_id", "value": "aaaaaaaa-0000-4000-8000-000000000001"}]}]
    notes: list[str] = []
    sql = datagen_postgres.insert_statements(
        "job", 100, [{"name": "status", "kind": "categorical", "values": [{"value": "completed"}]}],
        {"job_id": "uuid", "flow_id": "uuid", "status": "job_status_enum", "created_timestamp": "timestamp with time zone"},
        batches=1, fixtures=fixtures, placed=place_fixtures([{"fixtures": fixtures}]),
        meta={"status": {"notnull": True, "enum": ["queued", "completed"]}}, notes=notes)[0]
    assert "status_1" not in sql and "aaaaaaaa-0000-4000-8000-000000000001" in sql
    assert any("status=status_1" in n for n in notes)


# ---- interval ends after their starts, integer ranges ---------------------------------------------------------

SPEND_COLS = [{"name": "startTime", "kind": "timestamp", "distribution": "uniform", "days_back": 60},
              {"name": "endTime", "kind": "timestamp", "distribution": "uniform", "days_back": 60},
              {"name": "completionStartTime", "kind": "timestamp", "days_back": 60}]


def test_an_interval_end_is_generated_after_its_start():
    notes: list[str] = []
    cols = datagen_postgres.paired_times([dict(c) for c in SPEND_COLS], notes)
    start, end, other = cols
    assert end["_time_seed"] == start["_time_seed"] and end["_after_s"] == datagen_postgres.INTERVAL_AFTER_S
    assert "_time_seed" not in other and any("endTime after startTime" in n for n in notes)
    by = {c["name"]: c for c in datagen_postgres.paired_times([{"name": "started_at", "kind": "timestamp"},
                                                               {"name": "finished_at", "kind": "timestamp"}], [])}
    assert by["finished_at"].get("_after_s")


def test_an_int_range_past_the_column_type_is_cut():
    notes: list[str] = []
    c = datagen_postgres._fit_int_range({"name": "n", "kind": "int", "min": 0, "max": 1e12}, "integer", notes)
    assert c["max"] == 2147483647 and notes
    assert datagen_postgres._fit_int_range({"name": "n", "kind": "int", "max": 1e12}, "bigint", []) == {"name": "n", "kind": "int", "max": 1e12}


# ---- advisor keys only on columns -----------------------------------------------------------------------------

SPEND = ('CREATE TABLE "LiteLLM_SpendLogs" (request_id text PRIMARY KEY, api_key text, spend double precision, "user" text, '
         'model text, end_user text, "startTime" timestamp NOT NULL, "endTime" timestamp)')


def test_no_index_on_an_output_alias_the_statement_orders_by():
    sql = ('SELECT api_key, SUM(spend) AS total_spend FROM "LiteLLM_SpendLogs" WHERE "user" = $1 '
           'GROUP BY api_key ORDER BY total_spend DESC LIMIT 10')
    inv = {"call_sites": [{"id": "s0", "file": "a.py", "line": 1, "sql": sql, "statement": "select", "engine": "postgres",
                           "tables": ["LiteLLM_SpendLogs"], "resolution": "literal", "origin_count": 1, "in_loop": False,
                           "role": "app", "sql_hash": "h0"}],
           "tables": [{"name": "LiteLLM_SpendLogs", "columns": []}]}
    rank = {"engine": "postgres", "candidates": [], "table_definitions": [{"name": "LiteLLM_SpendLogs", "create_sql": SPEND}]}
    doc = A.advise(inv, rank)
    ddls = [d for s in doc["table_suggestions"] for d in s["ddl"]]
    assert ddls and not any("total_spend" in d for d in ddls)


def test_a_key_on_a_name_the_table_lacks_is_never_proposed():
    d = A.TableDef(name="t", columns={"a": "text"}, indexes=[], source="repository")
    assert A.not_columns(A.Key(cols=(("total_spend", True),)), d) == ["total_spend"]
    assert A.not_columns(A.Key(cols=(("a", False), ("expr:lower(a)", False))), d) == []


# ---- on a real server ---------------------------------------------------------------------------------------------

def _runtime_or_skip():
    if find_runtime() is None:
        pytest.skip("no container runtime")


@pytest.mark.sandbox
def test_job_with_an_enum_and_spend_logs_build_and_the_duration_fits_an_integer():
    _runtime_or_skip()
    from codecop.engines.postgres import PostgresSandbox
    with PostgresSandbox("16") as sb:
        sb.create_table({"name": "job", "create_sql": JOB})
        fixtures = [{"id": "LM-001", "share": 0.01, "min_rows": 20, "values": [{"column": "status", "value": "status_1"}]}]
        for stmt in sb.insert_statements("job", 2000, [{"name": "job_id", "kind": "unique"}, {"name": "flow_id", "kind": "unique"},
                                                       {"name": "status", "kind": "key", "distinct": 5}],
                                         sb.column_types("job"), fixtures=fixtures, placed=place_fixtures([{"fixtures": fixtures}])):
            sb.execute(stmt)
        assert int(sb.rows("SELECT count(*) AS n FROM job")[0]["n"]) == 2000
        sb.create_table({"name": "LiteLLM_SpendLogs", "create_sql": SPEND})
        for stmt in sb.insert_statements("LiteLLM_SpendLogs", 20_000, [{"name": "request_id", "kind": "unique"}] + SPEND_COLS[:2],
                                         sb.column_types("LiteLLM_SpendLogs")):
            sb.execute(stmt)
        got = sb.rows('SELECT max((EXTRACT(EPOCH FROM ("endTime" - "startTime")) * 1000)::INTEGER) AS most, '
                      'min("endTime" - "startTime") >= interval \'0\' AS after FROM "LiteLLM_SpendLogs"')[0]
        assert int(got["most"]) <= datagen_postgres.INTERVAL_AFTER_S * 1000 and str(got["after"]).lower() in ("t", "true")
