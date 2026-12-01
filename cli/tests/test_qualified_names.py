"""A ClickHouse table defined under its own database (`app.runs`) is looked up and changed there."""

from codecop import advisor_ch
from codecop.engines.clickhouse import ClickHouseSandbox


def test_system_table_lookups_use_the_tables_own_database():
    sb = ClickHouseSandbox.__new__(ClickHouseSandbox)
    sb.database = "default"
    assert sb._where("app.runs") == {"d": "app", "t": "runs"}
    assert sb._where("`app`.`runs`") == {"d": "app", "t": "runs"}
    assert sb._where("runs") == {"d": "default", "t": "runs"}
    # the stats of a qualified table are read from its database: by the bare name in `default` they were 0 rows,
    # and every load of such a table was reported as "the load produced no rows"
    seen = []
    sb.rows = lambda sql, params=None: seen.append((sql, params)) or [{"rows": 5, "bytes_on_disk": 1, "uncompressed": 2, "parts": 1}]
    assert sb.table_stats("app.runs")["rows"] == 5
    assert "database = {d:String}" in seen[0][0] and seen[0][1] == {"d": "app", "t": "runs"}


def test_advisor_ddl_is_sent_to_the_qualified_table():
    s = {"table": "runs", "kind": "skip_index", "ddl": ["ALTER TABLE runs ADD INDEX i x TYPE minmax GRANULARITY 1",
                                                          "ALTER TABLE runs MATERIALIZE INDEX i"],
         "engine_detail": {"trials": [{"ddl": ["ALTER TABLE runs ADD INDEX i x TYPE minmax GRANULARITY 2"]}]}}
    got = advisor_ch.qualified(s, "app.runs")
    assert got["table"] == "app.runs" and s["table"] == "runs", "the planned suggestion is not changed"
    assert all(d.startswith("ALTER TABLE `app`.`runs` ") for d in got["ddl"] + got["engine_detail"]["trials"][0]["ddl"])
    assert advisor_ch.qualified(s, "runs") is s
    # a column or index named like the table is not renamed
    assert advisor_ch.qualified({**s, "ddl": ["ALTER TABLE runs ADD INDEX runs runs TYPE minmax"]},
                                "app.runs")["ddl"] == ["ALTER TABLE `app`.`runs` ADD INDEX runs runs TYPE minmax"]
