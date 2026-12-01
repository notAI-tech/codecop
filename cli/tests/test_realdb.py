"""Reading a real database read-only. Every database here is a local sandbox container; no test contacts a real host."""

import json
import subprocess
import time
import uuid

import pytest
from codecop.engines.base import remove_sandbox, sandbox_run_args
from typer.testing import CliRunner

from codecop import cli, realdb
from codecop.engines import find_runtime
from codecop.engines.base import SandboxError
from codecop.realdb import Audit, Connection, DbError, Refused, Secret, Statement, check_statement
from codecop.realdb import clickhouse as rch
from codecop.realdb import match as match_mod
from codecop.realdb import postgres as rpg
from codecop.realdb import sample as sample_mod

PASSWORD = "S3cret-Pw-" + uuid.uuid4().hex[:8]


# ---- connections from env files: no database needed ----------------------

ENV = f"""
# analytics
CH_HOST=ch.internal.example
CH_PORT=8443
CH_USERNAME=svc_reader
CH_PASSWORD="{PASSWORD}"
CLICKHOUSE_DATABASE=analytics
export SECONDARY_CH_HOST=ch.internal.example
SECONDARY_CH_PORT=8443
SECONDARY_CH_USERNAME=svc_reader
SECONDARY_CH_PASSWORD={PASSWORD}
SECONDARY_CH_DATABASE=secondary
PG_HOST=pg.internal.example
PG_PORT=5432
PG_USER=app
PG_PASSWORD='{PASSWORD}'
PG_APP_DB=shop
OTHER_DATABASE_URL=postgresql://u2:p%40ss@db2.internal.example:6432/orders?sslmode=require
"""


def test_connections_are_found_and_never_shown(tmp_path):
    env_file = tmp_path / "prod.env"
    env_file.write_text(ENV)
    conns = realdb.load_connections(env_file)
    by_name = {c.name: c for c in conns}
    assert set(by_name) == {"clickhouse", "postgres", "postgres:OTHER"}, "the second ClickHouse set is the same server and user: one connection"
    ch, pg, other = by_name["clickhouse"], by_name["postgres"], by_name["postgres:OTHER"]
    assert (ch.host, ch.port, ch.user, ch.database, ch.secure) == ("ch.internal.example", 8443, "svc_reader", "analytics", True)
    assert ch.password.reveal() == PASSWORD and any("same server and user" in n for n in ch.notes)
    assert (pg.host, pg.port, pg.user, pg.database, pg.secure) == ("pg.internal.example", 5432, "app", "shop", True)
    assert (other.host, other.port, other.user, other.database) == ("db2.internal.example", 6432, "u2", "orders") and other.password.reveal() == "p@ss"
    # Nothing that identifies the server or signs in to it appears when a connection or a secret is printed.
    shown = " ".join([repr(conns), str(ch), f"{ch}", ch.label, repr(ch.password), str(ch.password), json.dumps([c.label for c in conns])])
    for secret in (PASSWORD, "ch.internal.example", "svc_reader", "analytics", "pg.internal.example"):
        assert secret not in shown
    assert ch.label == "clickhouse (prod.env)"
    scrubbed = ch.scrub(f"Code: 516. svc_reader: Authentication failed at ch.internal.example:8443 password {PASSWORD} db analytics, peer 10.2.3.4")
    assert scrubbed == "Code: 516. <user>: Authentication failed at <host>:8443 password <password> db <database>, peer <ip>"

    # The native ports are mapped to the HTTP interface, and a local server is plain HTTP.
    local = realdb.find_connections({"CLICKHOUSE_HOST": "127.0.0.1", "CLICKHOUSE_PORT": "9000", "CLICKHOUSE_USER": "default"})[0]
    assert (local.port, local.secure) == (8123, False) and "native protocol" in local.notes[0]
    assert realdb.find_connections({"NEO4J_HOST": "x", "REDIS_HOST": "y"}) == []
    libpq = realdb.find_connections({"PGHOST": "localhost", "PGUSER": "me", "PGPASSWORD": "x", "PGDATABASE": "d"})[0]
    assert (libpq.engine, libpq.database, libpq.secure) == ("postgres", "d", False)

    # Explicit mapping: --map and codecop.toml name variables, never values.
    env_file.write_text(ENV + "WAREHOUSE=wh.internal.example\nWH_USER=bi\nWH_SECRET=zzz\n")
    mapped = realdb.load_connections(env_file, maps=["wh.engine=clickhouse", "wh.host=WAREHOUSE", "wh.user=WH_USER", "wh.password=WH_SECRET"])
    wh = next(c for c in mapped if c.name == "wh")
    assert (wh.engine, wh.host, wh.user, wh.port, wh.secure) == ("clickhouse", "wh.internal.example", "bi", 8443, True) and wh.password.reveal() == "zzz"
    from_toml = realdb.load_connections(env_file, config={"db": {"reports": {"engine": "postgres", "host_env": "WAREHOUSE", "user_env": "WH_USER",
                                                                             "password_env": "WH_SECRET", "database_env": "PG_APP_DB"}}})
    assert next(c for c in from_toml if c.name == "reports").database == "shop"
    with pytest.raises(DbError):
        realdb.load_connections(env_file, maps=["wh.host=some value"])
    with pytest.raises(DbError):
        realdb.load_connections(env_file, maps=["wh.engine=clickhouse", "wh.host=NOT_SET"])
    with pytest.raises(DbError):
        realdb.load_connections(tmp_path / "missing.env")


def test_only_reads_can_be_sent():
    for statements in (rch.STATEMENTS, rpg.STATEMENTS):
        for stmt in statements.values():
            check_statement(stmt)                      # every statement the tool knows is a single read
            assert stmt.tier in ("check", "A", "B") and stmt.purpose and stmt.limits.seconds <= 60
    for sql in ("INSERT INTO t VALUES (1)", "SELECT 1; DROP TABLE t", "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x",
                "SELECT * FROM t INTO OUTFILE 'x'", "ALTER TABLE t DELETE WHERE 1", "SYSTEM FLUSH LOGS", "OPTIMIZE TABLE t",
                "EXPLAIN ANALYZE SELECT 1", "SELECT 1 SETTINGS readonly = 0", "CREATE TABLE t (a Int8) ENGINE = Memory",
                "TRUNCATE t", "SET readonly = 0", "COPY t TO '/tmp/x'", "SELECT pg_sleep(1); SELECT 2"):
        with pytest.raises(DbError):
            check_statement(Statement("x", "A", sql, "test"))
    check_statement(Statement("x", "A", "SELECT count() FROM system.tables WHERE name = 'insert; drop'", "a word inside a literal is not a statement"))
    # pg_stats: only the four statistics that hold no data values
    columns = rpg.STATEMENTS["pg.catalog.columns"].sql
    assert "n_distinct" in columns and "null_frac" in columns
    for forbidden in ("most_common_vals", "histogram_bounds", "most_common_elems", "most_common_freqs"):
        assert all(forbidden not in s.sql for s in rpg.STATEMENTS.values())
    # the ClickHouse workload never asks for raw query text
    for stmt in rch.STATEMENTS.values():
        if ".workload." in stmt.id:
            bare = stmt.sql.replace("normalizeQuery(query)", "").replace("length(query)", "")
            assert not __import__("re").search(r"(?<![(\w])query(?![\w(])", bare), stmt.id
    # tier C accepts a plain SELECT only
    assert rpg.explain_statement("SELECT * FROM t WHERE a = $1").sql.startswith("EXPLAIN (GENERIC_PLAN, FORMAT JSON) SELECT")
    for text in ("UPDATE t SET a = $1", "SELECT 1; SELECT 2", "SELECT * FROM t FOR UPDATE", "SELECT pg_sleep($1)", "SELECT nextval($1)",
                 "WITH d AS (DELETE FROM t RETURNING 1) SELECT * FROM d", "SELECT * INTO x FROM t"):
        with pytest.raises(DbError):
            check_statement(rpg.explain_statement(text))


# ---- matching: no database needed ----------------------------------------

def test_shapes_survive_parameter_styles_and_literals():
    real = "SELECT `a`, count() FROM analytics.events WHERE tenant = ? AND kind IN (?..) AND ts >= ? /* c */ LIMIT ?"
    for written in (
        "select a, count() from events where tenant = {t:String} and kind in {kinds:Array(String)} and ts >= {since:DateTime} limit 50",
        "SELECT a, count()\n  FROM events\n  WHERE tenant = %(t)s AND kind IN %(kinds)s AND ts >= %(since)s LIMIT %(n)s",
        "SELECT a, count() FROM events WHERE tenant = $1 AND kind IN ($2, $3, $4) AND ts >= $5 LIMIT 10 FORMAT JSONEachRow",
        "SELECT a, count() FROM default.events WHERE tenant = 'acme' AND kind IN ('x','y') AND ts >= 1700000000 LIMIT 10;",
        "SELECT a, count() FROM events WHERE tenant = :tenant AND kind IN (?) AND ts >= ? LIMIT ? SETTINGS max_threads = 2",
    ):
        assert match_mod.shape(written, ["events"]) == match_mod.shape(real, ["analytics.events"]), written
    assert match_mod.shape("SELECT toInt64(a), b::text FROM t1 WHERE x = 1") == "select toint64(a),b::text from t1 where x=?"
    assert match_mod.shape("SELECT a FROM «tbl» WHERE «cond» AND b = 1").count(match_mod.FRAGMENT) == 2


def workload(queries: list[tuple]) -> dict:
    out = []
    for n, (text, tables, executions, read_bytes) in enumerate(queries, start=1):
        out.append({"hash": f"h{n}", "text": text, "tables": tables, "executions": executions, "read_bytes": read_bytes, "read_rows": read_bytes // 10,
                    "total_ms": executions * 20, "avg_ms": 20.0, "p95_ms": 50.0, "rank_by_bytes": n, "rank_by_executions": n, "rank_by_time": n})
    return {"engine": "clickhouse", "window_hours": 48, "queries": out,
            "totals": {"select": {"executions": sum(q["executions"] for q in out) * 2, "read_bytes": sum(q["read_bytes"] for q in out) * 2, "shapes": 40}}}


def site(sid: str, sql: str, tables: list[str], **kw) -> dict:
    return {"id": sid, "file": f"app/{sid}.py", "line": 7, "sql": sql, "tables": tables, "engine": "clickhouse", "statement": "select",
            "is_test": False, "origins": [], **kw}


def test_match_grades_and_honest_rates():
    w = workload([
        ("SELECT a, count() FROM db.events WHERE tenant = ? GROUP BY a", ["db.events"], 1000, 9_000_000),             # exact, sent from two places
        ("SELECT id, payload FROM db.logs WHERE tenant = ? AND status = ? AND region = ? ORDER BY ts DESC LIMIT ?", ["db.logs"], 400, 5_000_000),  # template
        ("SELECT id, payload FROM db.logs WHERE tenant = ? AND status = ? ORDER BY ts DESC LIMIT ?", ["db.logs"], 100, 2_000_000),   # template, another variant
        ("SELECT u.id, u.name, u.email, u.created_at FROM db.users AS u WHERE u.org = ? AND u.active = ? ORDER BY u.name", ["db.users"], 50, 1_000_000),  # likely
        ("SELECT * FROM db.billing_export WHERE day = ?", ["db.billing_export"], 3, 20_000_000),                         # nobody's: BI or another service
    ])
    inv = {"call_sites": [
        site("a1", "SELECT a, count() FROM events WHERE tenant = {t:String} GROUP BY a", ["events"]),
        site("a2", "select a, count()\nfrom events where tenant = %(t)s group by a", ["events"]),
        site("b1", "SELECT id, payload FROM logs WHERE tenant = {t:String} AND «filters» ORDER BY ts DESC LIMIT {n:UInt32}", ["logs"]),
        site("c1", "SELECT u.id, u.name, u.email, u.created_at, u.role FROM users u WHERE u.org = {o:String} AND u.active = 1 ORDER BY u.name", ["users"]),
        site("d1", "SELECT x FROM «t»", ["«t»"]),                                   # all fragment: matches nothing rather than everything
        site("e1", "SELECT 1 FROM other WHERE z = 1", ["other"]),
        site("t1", "SELECT a, count() FROM events WHERE tenant = 'x' GROUP BY a", ["events"], is_test=True),
        site("p1", "SELECT a, count() FROM events WHERE tenant = $1 GROUP BY a", ["events"], engine="postgres"),
    ]}
    m = match_mod.match(inv, w)
    assert {sid: row["match"] for sid, row in m["sites"].items()} == {"a1": "exact", "a2": "exact", "b1": "template", "c1": "likely"}
    assert m["sites"]["a1"]["executions"] == 1000 and m["sites"]["a1"]["executions_per_day"] == 500.0 and m["sites"]["a1"]["read_bytes"] == 9_000_000
    assert m["sites"]["b1"]["shapes"] == 2 and m["sites"]["b1"]["executions"] == 500 and m["sites"]["b1"]["read_bytes"] == 7_000_000
    assert m["sites"]["a1"]["share_of_read_bytes"] == round(9 / 74, 6), "a share of ALL measured load, not of the shapes that were kept"
    by_hash = {q["hash"]: q for q in m["queries"]}
    assert by_hash["h1"]["site_ids"] == ["a1", "a2"] and by_hash["h5"]["match"] == "none" and by_hash["h5"]["site_ids"] == []
    assert by_hash["h5"]["tables"] == ["billing_export"] and "text" not in by_hash["h5"], "the match file holds no query text"
    r = m["rates"]
    assert (r["exact"]["shapes"], r["template"]["shapes"], r["likely"]["shapes"], r["any"]["shapes"], r["sure"]["shapes"]) == (1, 2, 1, 4, 3)
    assert r["sure"]["read_bytes"] == 16_000_000 and r["sure"]["share_of_top_read_bytes"] == round(16 / 37, 4)
    assert r["sure"]["share_of_all_read_bytes"] == round(16 / 74, 4) and r["any"]["share_of_all_executions"] == round(1550 / 3106, 4)
    assert m["sites_matched"] == {"exact": 2, "template": 1, "tag": 0, "part": 0, "likely": 1} and m["sites_considered"] == 6
    assert set(match_mod.site_load(m)) == {"a1", "a2", "b1"}, "a guess is not used for scoring"
    assert set(match_mod.site_load(m, sure_only=False)) == {"a1", "a2", "b1", "c1"}


def test_aggregates_are_recognised_from_the_shape():
    from codecop.realdb.ratios import classify, flatten

    cases = {
        "SELECT a, b FROM t WHERE x = ? LIMIT ?": "",
        "SELECT count() FROM t": "count",
        "select count(*) as n from t where a = ?": "count",
        "SELECT countIf(x = ?) FROM t": "count",
        "SELECT kind, count() FROM t GROUP BY kind": "group_by",
        "SELECT a FROM t GROUP BY a": "group_by",
        "SELECT max(ts), min(ts) FROM t": "aggregate",
        "SELECT argMax(v, ts) AS v FROM t FINAL WHERE k = ?": "aggregate",
        "SELECT uniqExact(a), quantile(0.95)(ms) FROM t": "aggregate",
        "SELECT count() + ? AS n, sum(x) FROM t": "aggregate",
        # not aggregates: the aggregation is inside, or it is a window, or it only removes duplicates
        "SELECT a, (SELECT count() FROM u) AS n FROM t": "",
        "WITH x AS (SELECT a, count() c FROM t GROUP BY a) SELECT a FROM x WHERE c > ?": "",
        "SELECT * FROM (SELECT a, count() FROM t GROUP BY a) LIMIT ?": "",
        "SELECT a, row_number() OVER (ORDER BY a) FROM t": "",
        "SELECT sum(x) OVER (PARTITION BY a) AS running FROM t": "",
        "SELECT DISTINCT a FROM t": "",
        "SELECT a FROM t WHERE note = 'count(*) group by'": "",
        "INSERT INTO t VALUES (?)": "",
    }
    for sql, kind in cases.items():
        assert classify(sql) == {"aggregate": bool(kind), "aggregate_kind": kind}, sql
    assert flatten("SELECT f(a, g(b)) FROM (SELECT 1) WHERE x IN (1, 2)") == "SELECT f() FROM () WHERE x IN ()"


def test_read_against_returned_is_carried_per_shape_and_per_site():
    from codecop.realdb.ratios import ratios

    assert ratios(600_000_000, 4_000_000_000, 2000, 10) == {
        "rows_read_per_run": 60_000_000.0, "bytes_read_per_run": 400_000_000.0, "rows_returned_per_run": 200.0,
        "rows_read_per_row_returned": 300000.0, "bytes_read_per_row_read": 6.7}
    assert ratios(0, 0, 0, 3)["rows_read_per_row_returned"] is None and ratios(0, 0, 0, 3)["bytes_read_per_row_read"] is None
    assert ratios(10, 100, None)["rows_returned_per_run"] is None, "an older file without rows returned: unknown, not zero"
    assert ratios(10, 100, 5, 1, result_bytes=20)["bytes_read_per_byte_returned"] == 5.0

    w = workload([
        ("SELECT id, payload FROM db.logs WHERE tenant = ? AND note LIKE ?", ["db.logs"], 10, 4_000_000),       # reads many rows to keep few
        ("SELECT id, blob FROM db.docs WHERE id = ?", ["db.docs"], 10, 4_000_000),                               # few rows, each one heavy
        ("SELECT kind, count() FROM db.logs WHERE tenant = ? GROUP BY kind", ["db.logs"], 10, 4_000_000),       # an aggregate
    ])
    for q, (read_rows, result_rows) in zip(w["queries"], ((5_000_000, 20), (30, 30), (5_000_000, 40))):
        q.update(read_rows=read_rows, result_rows=result_rows)
    w["queries"][1]["result_bytes"] = 3_900_000          # a newer pull carries bytes returned; the others are from an older one
    inv = {"call_sites": [site("scan", "SELECT id, payload FROM logs WHERE tenant = {t:String} AND note LIKE {p:String}", ["logs"]),
                          site("wide", "SELECT id, blob FROM docs WHERE id = {i:UInt64}", ["docs"]),
                          site("agg", "SELECT kind, count() FROM logs WHERE tenant = {t:String} GROUP BY kind", ["logs"])]}
    m = match_mod.match(inv, w)
    scan, wide, agg = (m["sites"][k] for k in ("scan", "wide", "agg"))
    assert (scan["rows_read_per_run"], scan["rows_returned_per_run"], scan["bytes_read_per_run"]) == (500_000.0, 2.0, 400_000.0)
    assert scan["rows_read_per_row_returned"] == 250_000.0 and scan["bytes_read_per_row_read"] == 0.8 and scan["aggregate"] is False
    assert wide["rows_read_per_row_returned"] == 1.0 and wide["bytes_read_per_row_read"] == 133333.3, "the waste is in the width, not the row count"
    assert wide["bytes_returned_per_run"] == 390_000.0 and wide["bytes_read_per_byte_returned"] == 1.03 and "bytes_returned_per_run" not in scan
    assert agg["rows_read_per_row_returned"] == 125_000.0 and agg["aggregate"] is True and agg["aggregate_kind"] == "group_by"
    by_hash = {q["hash"]: q for q in m["queries"]}
    assert by_hash["h1"]["rows_read_per_row_returned"] == 250_000.0 and by_hash["h3"]["aggregate_kind"] == "group_by" and by_hash["h2"]["result_rows"] == 30
    # A workload file from before rows returned was kept at all still matches; the ratio is simply unknown.
    old = workload([("SELECT id, payload FROM db.logs WHERE tenant = ? AND note LIKE ?", ["db.logs"], 10, 4_000_000)])
    row = match_mod.match(inv, old)["sites"]["scan"]
    assert row["rows_read_per_row_returned"] is None and row["rows_returned_per_run"] is None and row["bytes_read_per_row_read"] == 10.0

    # A finding carries it for production and for the sandbox, before and after, and the report draws it.
    from codecop import report
    from codecop.realdb import facts as facts_mod
    from test_coverage import make_bench, make_inventory, make_rank

    inventory, rank_data, bench_data = make_inventory(), make_rank(), make_bench()
    for c in rank_data["candidates"]:
        c["site"].update(role="app", origins=[], origin_count=0)
    real_row = {**scan, "match": "exact"}
    facts = facts_mod.Facts({"connections": {"c": {"engine": "clickhouse", "tables": []}}},
                            {"engines": {"clickhouse": {"window_hours": 24, "sites": {"a1": real_row}, "queries": [], "workload": {}}}}, None)
    data = report.build_findings(rank_data, None, bench_data, inventory, facts)
    f = next(x for x in data["findings"] if x["id"] == "a1")
    assert f["load"] is f["real"] and f["real"]["rows_read_per_row_returned"] == 250_000.0 and f["real"]["aggregate"] is False
    assert f["scan"]["rows_read_per_row_returned"] == 200.0 and f["scan"]["bytes_read_per_row_read"] == 8.0, "sandbox baseline: 1,000 read, 5 returned"
    after = f["variants"][0]["scales"][-1]
    assert after["baseline"]["rows_read_per_row_returned"] == 200.0 and after["variant"]["rows_read_per_row_returned"] == 20.0
    assert f["read_shape"] == {"aggregate": False, "aggregate_kind": ""} and f["severity"] == "high", "the ratio explains; it does not set severity"
    page = report.render_html(data)
    block = page.split("Read against returned", 1)[1].split("</section>", 1)[0]
    for text in ("rows read per row returned", "bytes read per row read", "production", "sandbox before", "sandbox after",
                 "<b>250.0Kx</b>", "500.0K rows → 2 per run", "<b>200x</b>", "1.0K rows → 5", "<b>20x</b>"):
        assert text in block, text
    assert "few rows out of many is expected" not in block
    # An aggregate says so, as a chip, and nothing about its severity changes.
    agg_row = {**agg, "match": "exact"}
    facts = facts_mod.Facts({"connections": {"c": {"engine": "clickhouse", "tables": []}}},
                            {"engines": {"clickhouse": {"window_hours": 24, "sites": {"a1": agg_row}, "queries": [], "workload": {}}}}, None)
    data = report.build_findings(rank_data, None, bench_data, inventory, facts)
    page = report.render_html(data)
    assert "aggregate: GROUP BY" in page and "few rows out of many is expected" in page
    assert next(x for x in data["findings"] if x["id"] == "a1")["severity"] == "high"
    # Without a real workload the sandbox pair is still drawn.
    plain = report.build_findings(rank_data, None, bench_data, inventory)
    assert "sandbox before" in report.render_html(plain) and "production" not in report.render_html(plain).split("Read against returned", 1)[1].split("</section>", 1)[0]


def test_match_sees_through_what_the_server_changes():
    """What a server's query log does to statements: it logs some statements from their parsed form, masks long quoted
    identifiers, and gives external-data tables a new name every run; .sql files carry template actions."""
    long_name = "monthly_report_rollups_by_regions_v1"          # 36 bytes: normalizeQuery masks it when it is quoted
    w = workload([
        # logged from the parsed form: parentheses around each condition, AS, ASC, _CAST around a typed parameter
        ("SELECT browser AS a, count() AS calls FROM db.page_views AS t FINAL WHERE (tenant_id = ?) AND (started_at >= fromUnixTimestamp64Milli(_CAST(?, ?))) "
         "GROUP BY browser ORDER BY browser ASC, calls ASC LIMIT ?", ["db.page_views"], 900, 9_000_000),
        # a masked identifier, and a time the driver bound as toDateTime(...)
        ("SELECT report_id, status, payload FROM `?` FINAL WHERE tenant_id = ? AND period_start = toDateTime(?) ORDER BY report_id", [f"db.{long_name}"], 800, 8_000_000),
        # a .sql template with {{...}} actions
        ("WITH state AS (SELECT item_id, argMax(if(item_type = ?, name, title), _version) AS title_raw, argMax(visibility, _version) AS visibility_raw FROM db.item_state "
         "WHERE tenant_id = ? GROUP BY item_id) SELECT item_id, title_raw FROM state WHERE visibility_raw != ?", ["db.item_state"], 700, 7_000_000),
        # two .sql pieces joined at run time, reading an external-data temp table
        ("WITH keys AS (SELECT lower(hex(SHA256(a.coupon_code))) AS code_hash, a.campaign_name AS campaign_name, a.created_at AS created_at, a.owner_id AS owner_id, a.label AS label FROM db.coupon_codes AS a "
         "WHERE a.tenant = ? AND a.is_active = ? AND a.campaign_name != ? AND a.created_at >= ?), usage AS (SELECT code_hash, count() AS n FROM db.redemptions WHERE tenant_id = ? "
         "AND order_id IN (SELECT id FROM `_tmp_45d1ac83-6650-4559-b064-c041e3e16e36`) GROUP BY code_hash) SELECT * FROM keys INNER JOIN usage USING (code_hash)",
         ["db.coupon_codes", "db.redemptions", "`_tmp_45d1ac83-6650-4559-b064-c041e3e16e36`"], 600, 6_000_000),
        ("SELECT * FROM `_tmp_7fb9f74a-1fe0-4f43-ad3d-a69591b32448` WHERE k = ?", ["`_tmp_7fb9f74a-1fe0-4f43-ad3d-a69591b32448`"], 5, 100),
        ("SELECT * FROM `_tmp_0059e1d4-fa08-44bc-b60a-9242b8d997f5` WHERE k = ?", ["`_tmp_0059e1d4-fa08-44bc-b60a-9242b8d997f5`"], 5, 100),
    ])
    assert match_mod.shape(w["queries"][4]["text"]) == match_mod.shape(w["queries"][5]["text"]) == "select*from _tmp where k=?", "one shape for every temp-table name"
    keys_piece = ("keys AS (SELECT lower(hex(SHA256(a.coupon_code))) AS code_hash, a.campaign_name AS campaign_name, a.created_at AS created_at, a.owner_id AS owner_id, a.label AS label FROM coupon_codes a "
                  "WHERE a.tenant = {tenant:String} AND a.is_active = 1 AND a.campaign_name != '' AND a.created_at >= {since:DateTime})")
    inv = {"repo": {"name": "service-a"}, "call_sites": [
        site("r1", "SELECT browser a, count() calls FROM page_views t FINAL WHERE tenant_id = {t:String} AND started_at >= fromUnixTimestamp64Milli({ms:Int64}) "
                   "GROUP BY browser ORDER BY browser, calls LIMIT 100", ["page_views"]),
        site("i1", f"SELECT report_id, status, payload FROM {long_name} FINAL WHERE tenant_id = ? AND period_start = ? ORDER BY report_id", [long_name]),
        site("i2", "SELECT report_id, status, payload FROM some_other_table FINAL WHERE tenant_id = ? AND period_start = ? ORDER BY report_id LIMIT 5", ["some_other_table"]),
        site("g1", "WITH state AS (SELECT item_id, {{item_columns}} FROM item_state WHERE tenant_id = {t:String} GROUP BY item_id) "
                   "SELECT item_id, title_raw FROM state WHERE visibility_raw != ''", ["item_state"], kind="sql_file"),
        site("p1", keys_piece, ["coupon_codes"], kind="sql_file"),
    ]}
    m = match_mod.match(inv, w)
    assert {sid: row["match"] for sid, row in m["sites"].items()} == {"r1": "exact", "i1": "exact", "g1": "template", "p1": "part"}
    by_hash = {q["hash"]: q for q in m["queries"]}
    assert [by_hash[h]["how"] for h in ("h1", "h2", "h3", "h4")] == ["reformatted", "identifier", "fragments", "contained"]
    assert m["exact_how"] == {"as written": 0, "reformatted": 1, "identifier": 1}
    assert by_hash["h4"]["tables"] == ["coupon_codes", "redemptions"], "a temp table is not a table of the schema"
    assert set(match_mod.site_load(m)) == {"r1", "i1", "g1"}, "a piece of a longer statement locates it; it is not used as its measured load"
    assert m["rates"]["sure"]["shapes"] == 3 and m["rates"]["part"]["shapes"] == 1 and m["rates"]["any"]["shapes"] == 4
    # A masked identifier still needs every other character to agree: another table with one more clause does not match.
    assert "i2" not in m["sites"]

    # One workload, several repositories: each one's share and the union, counted once.
    other = {"repo": {"name": "service-b"}, "call_sites": [
        site("x1", f"SELECT report_id, status, payload FROM {long_name} FINAL WHERE tenant_id = ? AND period_start = ? ORDER BY report_id", [long_name]),
        site("x2", "SELECT * FROM coupon_codes a WHERE a.tenant = ?", ["coupon_codes"])]}
    many = match_mod.match_many({"service-a": inv, "service-b": other}, w)
    assert many["repositories"]["service-a"]["sites_matched"]["exact"] == 2 and many["repositories"]["service-b"]["sites_matched"]["exact"] == 1
    union = {q["hash"]: q for q in many["queries"]}
    assert union["h2"]["repos"] == ["service-a", "service-b"] and union["h1"]["repos"] == ["service-a"] and union["h5"]["match"] == "none"
    assert union["h2"]["sites"] == ["service-a: app/i1.py:7", "service-b: app/x1.py:7"]
    assert many["union"]["sure"]["shapes"] == 3 and many["union"]["part"]["shapes"] == 1 and many["union"]["none"]["shapes"] == 2
    assert many["union"]["sure"]["read_bytes"] == 24_000_000, "a statement two repositories send is counted once"
    assert "text" not in json.dumps(many["queries"][0])


def test_pieces_of_a_composed_statement_are_ranked_by_its_load_and_marked_as_located():
    """A .sql piece that code joins into a longer statement cannot be costed on its own. It is ranked by the whole
    statement's load, each statement's bytes going to one piece only, and the prompt says the share is unknown."""
    from codecop import rank as rank_mod
    from codecop.realdb import facts as facts_mod

    def piece(name: str, n: int) -> str:
        cols = ", ".join(f"argMax(col_{name}_{i}, _version) AS col_{name}_{i}" for i in range(n))
        return f"SELECT event_id, {cols} FROM {name}_events WHERE tenant_id = {{t:String}} AND visitor_id = {{s:String}} GROUP BY event_id"

    big, small = piece("click", 9), piece("view", 9)
    whole = (f"WITH a AS ({big.replace('{t:String}', '?').replace('{s:String}', '?')}), b AS ({small.replace('{t:String}', '?').replace('{s:String}', '?')}) "
             "SELECT * FROM a INNER JOIN b USING (event_id)")
    w = workload([(whole, ["db.click_events", "db.view_events"], 400, 9_000_000),
                  ("SELECT id FROM db.direct WHERE k = ?", ["db.direct"], 50, 2_000_000)])
    sites = [full_site("click", big, ["click_events"], kind="sql_file"), full_site("view", small, ["view_events"], kind="sql_file"),
             full_site("direct", "SELECT id FROM direct WHERE k = {k:String}", ["direct"]),
             full_site("unknown", "SELECT * FROM quiet", ["quiet"], flags=["select_star", "no_filter"])]
    inv = {"call_sites": sites, "tables": []}
    m = match_mod.match(inv, w)
    assert {sid: row["match"] for sid, row in m["sites"].items()} == {"click": "part", "view": "part", "direct": "exact"}
    facts = facts_mod.Facts({"connections": {"c": {"engine": "clickhouse", "tables": []}}}, {"engines": {"clickhouse": m}}, None)
    assert set(facts.site_load("clickhouse")) == {"direct"}, "sure matches only, unless located ones are asked for"
    load = facts.site_load("clickhouse", located=True)
    first, second = sorted((load["click"], load["view"]), key=lambda r: -r["read_bytes"])
    assert first["located"] and first["read_bytes"] == 9_000_000 and second["read_bytes"] == 0, "one statement's bytes are claimed by one piece"
    assert first["statement_read_bytes"] == second["statement_read_bytes"] == 9_000_000
    items, _ = rank_mod.queries(inv, "clickhouse", None, "all", facts)
    order = [c["id"] for c in items]
    assert order[0] in ("click", "view") and order[1] == "direct", "the composed statement is the heaviest, then the directly measured one"
    assert order.index("unknown") < order.index("view" if order[0] == "click" else "click"), "the second piece carries no load of its own"
    text = items[0]["measured_text"]
    assert text.startswith("located (last 48 h): this SQL is one piece of 1 longer statement(s)") and "is not known" in text and "400 times" in text
    assert items[1]["measured_text"].startswith("measured (last 48 h): 50 executions")
    # Coverage does not count a located piece as measured load examined.
    from codecop import coverage as coverage_mod
    rank_data = {"engine": "clickhouse", "shortlist": [{"id": c["id"]} for c in items], "candidates": [], "rejected": []}
    measured = coverage_mod.compute(inv, rank_data, None, {}, m)["measured_load"]
    assert measured["examined"]["shapes"] == 1 and measured["likely"]["shapes"] == 1 and measured["matched"]["shapes"] == 1


def test_capability_facts_in_the_bundle_are_fixed_words_only(tmp_path):
    """The console shows what the capability check found. Every word of it is chosen from a fixed list: whatever a server
    returned (a grant with an object name, an error with an address) cannot reach the upload."""
    from codecop import client
    from codecop.realdb import facts as facts_mod

    hostile = "db7.internal.example"
    capabilities = {
        "engine": "clickhouse", "version": "26.6.8.7", "read_only_enforced": True, "catalog": True, "workload": True,
        "read_only_how": f"readonly=1 on every request at {hostile}:8443 as svc_reader", "workload_source": "query_log on every replica",
        "plans": "not offered: a normalized text is not runnable", "account_can_write": True,
        "write_access_kinds": ["ALTER", "CREATE DATABASE", "INSERT ON tenant_acme.events", "ALTER TABLE", "DROP TABLE prod.secret_table",
                               "SELECT password FROM users", f"anything at {hostile}", "KILL QUERY", "ALTER", 7, None],
    }
    (tmp_path / "db_catalog.json").write_text(json.dumps({"schema_version": 1, "generated_at": "2026-11-27T20:05:00+00:00", "connections": {
        "clickhouse": {"engine": "clickhouse", "source": "prod.env", "version": "26.6.8.7", "capabilities": capabilities,
                       "databases_described": ["tenant_acme"], "tables": [{"database": "tenant_acme", "name": "events", "engine": "MergeTree", "rows": 9,
                                                                           "create_sql": "CREATE TABLE tenant_acme.events (a Int8) ENGINE = MergeTree ORDER BY a"}]},
        "postgres": {"engine": "postgres", "version": "17.2 (hosted at db7)", "tables": [], "capabilities": {
            "read_only_enforced": True, "catalog": True, "workload": False, "workload_source": f"pg_stat_statements is not readable by app at {hostile}",
            "plans": "EXPLAIN (GENERIC_PLAN), behind --plans", "account_can_write": True,
            "write_access_kinds": ["superuser", "create schema", "write to 3 of 12 tables", "owner of public.customers"]}},
        "odd": {"engine": "clickhouse", "version": "x" * 80, "tables": [], "capabilities": {"read_only_enforced": False, "account_can_write": None}}}}))
    (tmp_path / "db_sample.json").write_text(json.dumps({"connections": {"clickhouse": {"engine": "clickhouse", "tables": [{"table": "events", "ok": True}]}}}))
    ch, pg, odd = facts_mod.upload_summary(tmp_path)["connections"]
    assert ch == {"engine": "clickhouse", "version": "26.6.8.7", "read_only_enforced": True, "catalog": True, "workload": True,
                  "account_can_write": True, "write_access_kinds": ["ALTER", "CREATE DATABASE", "INSERT", "ALTER TABLE", "DROP", "KILL QUERY"],
                  "read_only_how": "readonly setting on every request, enforced by the server", "workload_source": "query_log on every replica",
                  "plans": False, "sample": True, "pulled_at": "2026-11-27T20:05:00+00:00"}
    assert pg["write_access_kinds"] == ["superuser", "create schema", "write to tables"] and pg["plans"] is True and "sample" not in pg
    assert "workload_source" not in pg and pg["read_only_how"].startswith("read-only session") and pg["version"] == "17.2", "the number only"
    assert odd == {"engine": "clickhouse", "version": "", "read_only_enforced": False, "catalog": False, "workload": False, "plans": False,
                   "pulled_at": "2026-11-27T20:05:00+00:00"}, "nothing reported: nothing claimed"
    text = json.dumps(facts_mod.upload_summary(tmp_path))
    for leak in (hostile, "db7", "svc_reader", "tenant_acme", "secret_table", "customers", "password", "CREATE TABLE", "prod.env", "8443"):
        assert leak not in text, leak
    assert all(k in facts_mod.WRITE_KINDS for c in (ch, pg) for k in c["write_access_kinds"])
    assert [facts_mod.write_kind(x) for x in ("ALTER", "alter table x.y", "CREATE DATABASE", "create  database  foo", "SELECT", "", None, "ALLOW", "ALL")] == \
        ["ALTER", "ALTER", "CREATE DATABASE", "CREATE", "", "", "", "", "ALL"]
    # The per-partition detail and the spread per query shape (the three later statements): partition detail is not in the
    # summary at all, and each spread field is rebuilt as a number, so a file that held anything else under those keys
    # (an address, an account, a database, a definition, a query text, a value) uploads none of it.
    catalog = json.loads((tmp_path / "db_catalog.json").read_text())
    catalog["connections"]["clickhouse"]["tables"][0].update(
        partitions=2, partition_parts={"ids": ["tenant_acme-202611", "202610"], "parts": [7, 1], "rows": [5, 4], "marks": [2, 1]},
        partition_columns={"columns": ["card_number"], "ids": ["tenant_acme-202611"], "cells": [[[5, 500, 100]]]})
    catalog["connections"]["clickhouse"]["partition_detail"] = {"available": True, "notes": [f"refused at {hostile} for svc_reader"]}
    catalog["connections"]["clickhouse"]["notes"] = [f"refused at {hostile} for svc_reader"]
    (tmp_path / "db_catalog.json").write_text(json.dumps(catalog))
    row = {"match": "exact", "shapes": 1, "hashes": ["1"], "executions": 40, "read_bytes": 9, "read_rows": 9, "avg_ms": 1.0, "share_of_read_bytes": 0.5,
           "spread": {"rows_read": [1, 2, 3], "bytes_read": [4, 5, 6], "rows_returned": [0, 7, 8], "method": "exact", "shapes": 1, "of_executions": 1.0,
                      "text": "SELECT password FROM users", "database": "tenant_acme", "host": hostile, "user": "svc_reader"},
           "no_result_share": 0.3, "no_read_share": f"0.1 at {hostile}", "selected_parts_per_run": 9.25,
           "selected_marks_per_run": {"definition": "CREATE TABLE prod.secret_table (a Int8)"}}
    worse = {**row, "spread": {**row["spread"], "rows_read": ["4111-1111-1111-1111", 2, 3]}, "no_result_share": "svc_reader"}
    (tmp_path / "db_match.json").write_text(json.dumps({"engines": {"clickhouse": {"window_hours": 24, "queries": [], "sites": {"s1": row, "s2": worse}}}}))
    summary = facts_mod.upload_summary(tmp_path)
    s1, s2 = summary["workload"]["clickhouse"]["sites"]["s1"], summary["workload"]["clickhouse"]["sites"]["s2"]
    assert s1["spread"] == {"rows_read": [1, 2, 3], "bytes_read": [4, 5, 6], "rows_returned": [0, 7, 8], "method": "exact", "shapes": 1, "of_executions": 1.0}
    assert s1["no_result_share"] == 0.3 and s1["selected_parts_per_run"] == 9.25 and "no_read_share" not in s1 and "selected_marks_per_run" not in s1
    assert "spread" not in s2 and "no_result_share" not in s2 and s2["selected_parts_per_run"] == 9.25
    assert [t["partitions"] for t in summary["tables"]] == [2], "how many partitions, as before; none named, no size per partition"
    text = json.dumps(summary)
    for leak in (hostile, "db7", "svc_reader", "tenant_acme", "secret_table", "password", "CREATE TABLE", "SELECT", "4111", "card_number", "202611",
                 "partition_", "cells", "refused"):
        assert leak not in text, leak
    assert client.find_forbidden({"database": summary}) == []
    # The refusal of forbidden keys still holds for the whole section, and the new fields are among what the server reads.
    bundle = {"database": facts_mod.upload_summary(tmp_path)}
    assert client.find_forbidden(bundle) == []
    for field in ("host", "user", "database", "source", "connection", "create_sql", "text"):
        assert client.find_forbidden({"database": {"connections": [{**ch, field: "x"}]}}), field
    assert set(ch) - {"engine", "version", "read_only_enforced", "catalog", "workload"} == {
        "account_can_write", "write_access_kinds", "read_only_how", "workload_source", "plans", "sample", "pulled_at"}


def test_statement_text_keeps_the_account_name_and_old_files_are_repaired():
    """An account can be named like an ordinary SQL word. Masking it inside definitions broke them; only the password is masked there."""
    from codecop.realdb import facts as facts_mod

    conn = Connection("clickhouse", "clickhouse", "ch.example", 8443, "default", Secret(PASSWORD), "default", True, "x.env")
    ddl = "CREATE TABLE default.t (`n` UInt8 DEFAULT 4, `m` String DEFAULT dictGetOrDefault('d', 'a', n, '')) ENGINE = MergeTree ORDER BY n"
    assert conn.mask_secret(ddl) == ddl and conn.mask_secret(f"x PASSWORD '{PASSWORD}'") == "x PASSWORD '<password>'"
    assert "<user>" in conn.scrub("default: Authentication failed"), "errors and audit lines still hide the account"
    # A catalog pulled before the fix: the word is put back only because the column's own default kind proves what it was.
    broken = ddl.replace("DEFAULT", "<user>").replace("default", "<user>").replace("OrDefault", "Or<user>")
    catalog = {"connections": {"clickhouse": {"engine": "clickhouse", "tables": [
        {"database": "default", "name": "t", "engine": "MergeTree", "rows": 5, "create_sql": broken,
         "columns": [{"name": "n", "type": "UInt8", "default_kind": "DEFAULT"}, {"name": "m", "type": "String", "default_kind": "DEFAULT"}]}]}}}
    assert facts_mod.masked_word(catalog) == "default"
    assert facts_mod.unmask(broken, "default") == ddl
    assert facts_mod.unmask("SELECT a FROM <user>.t WHERE x = toInt8Or<user>(?)", "default") == "SELECT a FROM default.t WHERE x = toInt8OrDefault(?)"
    assert facts_mod.Facts(catalog, None, None).definition("clickhouse", "t")["create_sql"] == ddl.replace("default.t", "t")
    # Nothing proves the word: the definition is not used, rather than guessed.
    unproven = json.loads(json.dumps(catalog))
    for c in unproven["connections"]["clickhouse"]["tables"][0]["columns"]:
        c["default_kind"] = ""
    assert facts_mod.masked_word(unproven) == "" and facts_mod.Facts(unproven, None, None).definition("clickhouse", "t") is None
    assert facts_mod.masked_word({"connections": {}}) == "" and facts_mod.unmask("a <user> b", "") == "a <user> b"
    # The catalog was pulled again after the fix and holds no marker; the older workload file still does. Its own texts prove the word.
    clean = {"connections": {"clickhouse": {"engine": "clickhouse", "tables": [{"database": "default", "name": "t", "create_sql": ddl, "columns": []}]}}}
    by_prefix = {"connections": {"c": {"queries": [{"text": "SELECT a FROM <user>.t WHERE x = ?"}]}}}
    by_function = {"connections": {"c": {"queries": [{"text": "SELECT dictGetOr<user>(?, ?, k, ?) FROM other"}]}}}
    assert facts_mod.masked_word(clean) == "" and facts_mod.masked_word_in_workload(by_prefix, clean) == "default"
    assert facts_mod.masked_word_in_workload(by_function, None) == "default"
    assert facts_mod.masked_word_in_workload({"connections": {"c": {"queries": [{"text": "SELECT a FROM <user>.unknown_table"}]}}}, clean) == ""
    assert facts_mod.masked_word_in_workload({"connections": {"c": {"queries": [{"text": "SELECT 1"}]}}}, clean) == ""


def test_rank_and_profile_reuse_pulled_files_without_connecting(tmp_path, monkeypatch):
    """`codecop db pull` is done once. Rank, profile and the commands after them read its files; they have no way to connect."""
    import socket
    import urllib.request

    from codecop.agent import AgentResult

    def no_network(*a, **k):
        raise AssertionError("a command that only reads pulled files tried to open a connection")

    monkeypatch.setattr(realdb, "open_reader", no_network)
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    out = tmp_path / "out"
    out.mkdir()
    events_sql = "SELECT kind, count() FROM events WHERE tenant = {t:String} GROUP BY kind"
    (out / "inventory.json").write_text(json.dumps({
        "generated_at": "2026-11-27T10:00:00+00:00", "repo": {"name": "demo", "root": str(tmp_path)}, "version_evidence": [], "summary": {},
        "tables": [], "entry_points": [], "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": 2}], "call_sites": [
            {**site("quiet", "SELECT * FROM small", ["small"]), "symbol": "f", "sink": "c.q", "resolution": "literal", "flags": ["select_star", "no_filter"],
             "sql_hash": "h1", "known_sink": True, "kind": "call", "role": "app", "parse_ok": True, "origin_count": 0},
            {**site("busy", events_sql, ["events"]), "symbol": "g", "sink": "c.q", "resolution": "literal", "flags": [], "sql_hash": "h2",
             "known_sink": True, "kind": "call", "role": "app", "parse_ok": True, "origin_count": 0}]}))
    (out / "db_catalog.json").write_text(json.dumps({"schema_version": 1, "connections": {"clickhouse": {"engine": "clickhouse", "source": "x.env", "tables": [
        {"database": "prod", "name": "events", "engine": "SharedReplacingMergeTree", "rows": 7_000_000, "bytes_on_disk": 9 * 10**9, "partitions": 3,
         "create_sql": "CREATE TABLE prod.events (`tenant` String, `kind` String) ENGINE = SharedReplacingMergeTree ORDER BY tenant", "columns": []}]}}}))
    (out / "db_workload.json").write_text(json.dumps({"schema_version": 1, "connections": {"clickhouse": {
        "engine": "clickhouse", "window_hours": 24, "totals": {"select": {"executions": 500, "read_bytes": 10**12, "shapes": 9}},
        "queries": [{"hash": "1", "text": "SELECT kind, count() FROM prod.events WHERE tenant = ? GROUP BY kind", "tables": ["prod.events"], "executions": 400,
                     "read_bytes": 8 * 10**11, "read_rows": 10**9, "total_ms": 40000, "avg_ms": 100.0, "p95_ms": 300.0,
                     "rank_by_bytes": 1, "rank_by_executions": 1, "rank_by_time": 1}]}}}))

    class Runner:
        name = "fake"
        prompts: list[str] = []

        def billing_note(self):
            return "fake"

        def billing_mode(self):
            return "plan"

        def run(self, prompt, schema, cwd, **kw):
            Runner.prompts.append(prompt)
            if "## Shortlist" in prompt:
                return AgentResult(output={"candidates": [{"id": "busy", "title": "t", "severity": "high", "confidence": "high", "baseline_sql": events_sql,
                                                            "params": [{"name": "t", "value": "a"}], "tables": ["prod.events"], "variants": []}],
                                           "table_definitions": [], "rejected": [{"id": "quiet", "code": "small_table", "detail": "x"}]}, model="m", cost_usd=0.1)
            return AgentResult(output={"tables": [{"name": "events", "rows": 12, "rows_basis": "guess", "rows_confidence": "low", "columns": [], "fixtures": []}]},
                               model="m", cost_usd=0.1)

    monkeypatch.setattr("codecop.agent.get_runner", lambda name: Runner())
    args = [str(tmp_path), "--out", str(out)]
    ranked = CliRunner().invoke(cli.app, ["rank", *args, "--engine-version", "25.8", "--depth", "top", "--yes"], env={"COLUMNS": "220"})
    assert ranked.exit_code == 0, ranked.output
    assert "measured load for 1 call sites (last 24 h)" in ranked.output and "1 from the real database" in ranked.output
    rank_data = json.loads((out / "rank.json").read_text())
    assert [s["id"] for s in rank_data["shortlist"]] == ["busy", "quiet"] and rank_data["table_definitions"][0]["source"] == "real catalog"
    assert "real: 7,000,000 rows" in Runner.prompts[0] and "prod." not in Runner.prompts[0].split("## Shortlist")[0].split("already established")[-1]
    profiled = CliRunner().invoke(cli.app, ["profile", *args], env={"COLUMNS": "220"})
    assert profiled.exit_code == 0, profiled.output
    assert json.loads((out / "profile.json").read_text())["tables"][0]["rows"] == 7_000_000
    reported = CliRunner().invoke(cli.app, ["report", *args], env={"COLUMNS": "220"})
    assert reported.exit_code == 0, reported.output
    findings = json.loads((out / "findings.json").read_text())
    assert findings["findings"][0]["real"]["executions"] == 400 and findings["coverage"]["measured_load"]["candidate"]["share_of_read_bytes"] == 0.8
    assert (out / "db_match.json").exists() and not (out / "db_audit.jsonl").exists(), "matched locally; nothing was sent, so nothing to audit"


# ---- real servers, in containers ------------------------------------------

def runtime_or_skip() -> str:
    try:
        return find_runtime()
    except SandboxError:
        pytest.skip("no container runtime running")


def add_clickhouse_accounts(sb) -> None:
    """Two password accounts on the sandbox server: `reader`, which may do anything (so that read-only is what stops a
    write, not a missing grant), and `locked`, whose own profile has readonly = 1. The image's default account cannot
    manage users, so they are declared in the server's users.d. Fails if either cannot sign in afterwards: a test must
    not quietly run as another account than the one it says it tests."""
    import base64
    import urllib.error
    import urllib.request

    config = f"""<clickhouse>
  <profiles><codecop_locked><readonly>1</readonly></codecop_locked></profiles>
  <users>
    <reader><password>{PASSWORD}</password><networks><ip>::/0</ip></networks><profile>default</profile><quota>default</quota>
      <access_management>1</access_management></reader>
    <locked><password>{PASSWORD}</password><networks><ip>::/0</ip></networks><profile>codecop_locked</profile><quota>default</quota></locked>
  </users>
</clickhouse>"""
    written = subprocess.run([sb.runtime, "exec", "-i", sb.name, "sh", "-c", "cat > /etc/clickhouse-server/users.d/codecop-test.xml"],
                             input=config, capture_output=True, text=True)
    assert written.returncode == 0, f"could not write the test accounts: {written.stderr[:200]}"
    sb.execute("SYSTEM RELOAD CONFIG")

    def signs_in(name: str) -> bool:
        req = urllib.request.Request(f"http://127.0.0.1:{sb.port}/", data=b"SELECT currentUser()", method="POST", headers={
            "Authorization": "Basic " + base64.b64encode(f"{name}:{PASSWORD}".encode()).decode()})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.read().decode().strip() == name
        except (urllib.error.URLError, OSError):
            return False

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (signs_in("reader") and signs_in("locked")):
        time.sleep(0.3)
    assert signs_in("reader") and signs_in("locked"), "the sandbox did not accept the test accounts"


@pytest.fixture(scope="module")
def clickhouse(tmp_path_factory):
    """A ClickHouse container with a password account, a table, and some queries in its query log."""
    runtime_or_skip()
    from codecop.engines.clickhouse import ClickHouseSandbox

    with ClickHouseSandbox("25.8") as sb:
        sb.execute("CREATE DATABASE app")
        sb.execute("CREATE TABLE app.events (tenant String, ts DateTime, kind LowCardinality(String), payload String, "
                   "INDEX by_kind kind TYPE set(10) GRANULARITY 4) ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts) "
                   "SETTINGS min_bytes_for_wide_part = 0")
        sb.execute("CREATE TABLE app.small (id UInt32, name String) ENGINE = MergeTree ORDER BY id")
        sb.execute("CREATE DICTIONARY app.names (id UInt32, name String) PRIMARY KEY id "
                   f"SOURCE(CLICKHOUSE(TABLE 'small' DB 'app' USER 'default' PASSWORD '{PASSWORD}dict')) LAYOUT(FLAT()) LIFETIME(0)")
        sb.execute("INSERT INTO app.events SELECT concat('t', toString(number % 50)), toDateTime('2026-11-01 00:00:00') + number, "
                   "if(number % 3 = 0, 'a', 'b'), toString(number) FROM numbers(200000)")
        user, password = "reader", PASSWORD
        add_clickhouse_accounts(sb)
        for i in range(30):
            sb.execute(f"SELECT kind, count() FROM app.events WHERE tenant = 't{i}' AND ts >= '2026-11-01 00:00:{i:02d}' GROUP BY kind")
        for i in range(5):
            sb.execute(f"SELECT payload FROM app.events WHERE tenant = 'secret-tenant-{i}' AND kind = 'a' ORDER BY ts DESC LIMIT {10 + i}")
        sb.execute("SELECT count() FROM app.small")
        # labelled by the application: a call-site tag with free text around it, and a label with no tag (docs/query-tags.md)
        for i in range(3):
            sb.execute(f"SELECT id, name FROM app.small WHERE id > {i} SETTINGS log_comment = 'codecop:app/tagged.go:12 tenant=secret-tenant-{i}'")
        for i in range(2):
            sb.execute(f"SELECT name, id FROM app.small WHERE name != 'n{i}' SETTINGS log_comment = 'nightly export for secret-customer'")
        sb.execute("SYSTEM FLUSH LOGS")
        out = tmp_path_factory.mktemp("ch-out")
        conn = Connection("clickhouse", "clickhouse", "127.0.0.1", sb.port, user, Secret(password), "app", False, "test.env")
        yield sb, conn, out


@pytest.mark.sandbox
def test_clickhouse_read_only_is_enforced_by_the_server(clickhouse):
    sb, conn, out = clickhouse
    audit = Audit(out, conn)
    with realdb.open_reader(conn, audit) as reader:
        cap = reader.check()
        assert cap["read_only_enforced"] and cap["catalog"] and cap["workload"] and cap["limits_refused"] == []
        assert cap["limits_applied"]["max_execution_time"] == "30" and cap["limits_applied"]["max_rows_to_read"] == "5000000"
        assert cap["limits_applied"]["max_threads"] == "2" and cap["version"].startswith("25.8")
        assert conn.user == "reader", "the test runs as the account it created"
        assert cap["account_can_write"] is True and "INSERT" in cap["write_access_kinds"], "the account could write: reported"
        # The guard is the server's, not ours: push writes straight through the transport, past the allowlist.
        before = int(sb.rows("SELECT count() AS n FROM app.events")[0]["n"])
        for sql in ("INSERT INTO app.events (tenant) VALUES ('x')", "ALTER TABLE app.events DELETE WHERE 1", "DROP TABLE app.small",
                    "CREATE TABLE app.z (a Int8) ENGINE = Memory", "TRUNCATE TABLE app.small", "OPTIMIZE TABLE app.events FINAL",
                    "SYSTEM FLUSH LOGS", "SELECT 1 SETTINGS readonly = 0", "SELECT 1 SETTINGS max_execution_time = 100000"):
            with pytest.raises(Refused) as refused:
                reader._send(sql, {}, rch._settings(realdb.CATALOG_LIMITS))
            assert "READONLY" in str(refused.value) or "readonly" in str(refused.value), sql
        assert int(sb.rows("SELECT count() AS n FROM app.events")[0]["n"]) == before
        # A read over its limits is stopped by the server too.
        tight = Statement("ch.catalog.columns", "A", rch.STATEMENTS["ch.catalog.columns"].sql, "x", realdb.Limits(rows_to_read=1, result_rows=1))
        with pytest.raises(Refused) as too_many:
            reader.run_statement(tight, {"dbs": ["app", "system"]})
        assert "TOO_MANY" in str(too_many.value) or "Limit for" in str(too_many.value)
        # A statement that is not on the list is refused before anything is sent.
        sent = len(audit.entries)
        with pytest.raises(DbError):
            reader.run_statement(Statement("x", "A", "INSERT INTO app.small VALUES (1, 'x')", "x"), {})
        with pytest.raises(KeyError):
            reader.run("not.a.statement")
        assert len(audit.entries) == sent

    # The audit file lists every statement sent, with what the server says it read, and holds no credentials.
    lines = [json.loads(line) for line in (out / realdb.AUDIT_FILE).read_text().splitlines()]
    assert len(lines) == len(audit.entries) and {e["id"] for e in lines} >= {"ch.check.server", "ch.check.settings", "ch.check.grants"}
    assert all({"at", "id", "tier", "statement", "duration_ms", "rows", "read_rows", "ok"} <= set(e) for e in lines)
    assert any(not e["ok"] and "TOO_MANY" in e["error"] or "Limit" in e["error"] for e in lines if not e["ok"])
    text = (out / realdb.AUDIT_FILE).read_text()
    assert PASSWORD not in text and "127.0.0.1" not in text and "reader" not in text.replace("read", "")
    summary = audit.summary()
    assert summary["statements"] == len(lines) and summary["failed"] >= 1 and summary["read_rows"] > 0


@pytest.mark.sandbox
def test_an_account_whose_own_profile_is_read_only_can_be_used(clickhouse, tmp_path):
    """Such an account accepts no settings at all: the server refuses the first one it looks at (not necessarily
    `readonly`). The reader then sends none, but only after system.settings confirms the session is read-only."""
    sb, conn, _ = clickhouse
    locked = Connection("clickhouse", "clickhouse", "127.0.0.1", conn.port, "locked", Secret(PASSWORD), "app", False, "test.env")
    audit = Audit(tmp_path, locked)
    with realdb.open_reader(locked, audit) as reader:
        cap = reader.check()
        assert reader.profile_readonly and cap["read_only_enforced"] is True and cap["catalog"] is True
        assert any("read-only" in x for x in cap["limits_refused"]), "said plainly: this account takes no limits from the request"
        tables = {t["name"] for t in reader.catalog()["tables"]}
        assert {"events", "small"} <= tables
        before = int(sb.rows("SELECT count() AS n FROM app.small")[0]["n"])
        for sql in ("INSERT INTO app.small VALUES (1, 'x')", "DROP TABLE app.small", "ALTER TABLE app.events DELETE WHERE 1"):
            with pytest.raises(Refused) as refused:
                reader._send(sql, {}, {})
            assert "READONLY" in str(refused.value) or "readonly" in str(refused.value), sql
        assert int(sb.rows("SELECT count() AS n FROM app.small")[0]["n"]) == before
    first = audit.entries[0]
    assert first["id"] == "ch.check.server" and first["ok"], "the first statement succeeded after the fallback, and is on record once"
    # An account that is not read-only and refuses a setting for another reason is not taken for a read-only one:
    # nothing is sent to it without readonly.
    reader = rch.ClickHouseReader(conn, Audit(None, conn))
    original = reader._send

    def refuse_then_admit(sql, params, settings):
        if settings:
            raise Refused("Code: 164. DB::Exception: Cannot modify 'max_execution_time' setting in readonly mode. (READONLY)")
        return original(sql, params, settings)      # no settings sent: this account then reports readonly = 0

    reader._send = refuse_then_admit
    with pytest.raises(DbError) as not_confirmed:
        reader.run("ch.check.server")
    assert "did not confirm a read-only session" in str(not_confirmed.value) and not reader.profile_readonly


@pytest.mark.sandbox
def test_clickhouse_catalog_workload_match_and_sample(clickhouse, tmp_path):
    sb, conn, _ = clickhouse
    audit = Audit(tmp_path, conn)
    with realdb.open_reader(conn, audit) as reader:
        cat = reader.catalog()
        tables = {t["name"]: t for t in cat["tables"]}
        events = tables["events"]
        assert cat["databases_described"] == ["app"] and "names" in tables
        assert (events["rows"], events["sorting_key"], events["partition_key"]) == (200_000, "tenant, ts", "toYYYYMM(ts)")
        assert events["bytes_on_disk"] > 0 and events["parts"] >= 1 and events["partitions"] == 1 and events["min_partition"] == "202611"
        assert "ORDER BY (tenant, ts)" in events["create_sql"] and events["skip_indexes"][0]["name"] == "by_kind"
        cols = {c["name"]: c for c in events["columns"]}
        assert cols["tenant"]["in_sorting_key"] and cols["payload"]["compressed_bytes"] > 0 and cols["kind"]["type"] == "LowCardinality(String)"
        # A dictionary's definition names its source and may hold a password: it is never fetched.
        assert tables["names"]["create_sql"] == "" and PASSWORD not in json.dumps(cat)
        assert [d["name"] for d in cat["dictionaries"]] == ["names"] and "source" not in cat["dictionaries"][0]

        time.sleep(1.2)       # the window ends before the current second
        w = reader.workload(hours=24, top=50)
        assert w["window_hours"] == 1.0 and w["totals"]["select"]["executions"] >= 36
        by_text = {q["text"]: q for q in w["queries"]}
        grouped = next(q for t, q in by_text.items() if "GROUP BY kind" in t)
        assert grouped["executions"] == 30 and grouped["read_rows"] > 0 and grouped["read_bytes"] > 0 and grouped["users"] == 1
        assert "app.events" in grouped["tables"] and grouped["p95_ms"] >= 0
        assert grouped["result_rows"] > 0 and grouped["result_bytes"] > 0, "rows and bytes returned, for the read-against-returned ratios"
        # The server stripped every literal before the text left it.
        all_text = " ".join(q["text"] for q in w["queries"])
        assert "secret-tenant" not in all_text and "2026-11-01 00:00" not in all_text and "tenant = ?" in grouped["text"]
        ordered = next(q for t, q in by_text.items() if "ORDER BY ts DESC" in t)
        assert ordered["executions"] == 5 and "LIMIT ?" in ordered["text"]

        # A window with too many log rows is shrunk before the aggregation runs, not after.
        small = reader.workload(hours=24, top=5, max_queries=1)
        assert small["window_hours"] == 1 and "reduced" in small["notes"][0]
        assert reader.plans(w)["available"] is False

        inv = {"call_sites": [
            site("s1", "SELECT kind, count() FROM events WHERE tenant = {t:String} AND ts >= {since:DateTime} GROUP BY kind", ["events"]),
            site("s2", "SELECT payload FROM events WHERE tenant = %(t)s AND «extra» ORDER BY ts DESC LIMIT %(n)s", ["events"]),
            site("s3", "SELECT name FROM small WHERE id = {id:UInt32}", ["small"])]}
        m = match_mod.match(inv, w)
        assert m["sites"]["s1"]["match"] == "exact" and m["sites"]["s1"]["executions"] == 30
        assert m["sites"]["s2"]["match"] == "template" and m["sites"]["s2"]["executions"] == 5 and "s3" not in m["sites"]

        # Tier D reads data, capped, and returns counts and shares: never a value.
        s = sample_mod.run(reader, cat, tables=["events"], rows=50_000)
        entry = s["tables"][0]
        assert entry["ok"] and 0 < entry["sampled_rows"] <= 120_000, "the server stops reading near the cap (it finishes the block)"
        assert entry["columns"]["kind"]["distinct_in_sample"] == 2 and entry["columns"]["kind"]["top10_share"] == 1.0
        assert entry["columns"]["ts"]["min"].startswith("2026-11-0") and "top10_share" not in entry["columns"]["ts"]
        assert 1 <= entry["columns"]["tenant"]["distinct_in_sample"] <= 50
        assert not any(isinstance(v, str) and v.startswith("t") and v[1:].isdigit() for col in entry["columns"].values() for v in col.values())
    tiers = audit.summary()["by_tier"]
    assert tiers["A"] >= 6 and tiers["B"] >= 4 and tiers["D"] >= 2


@pytest.mark.sandbox
def test_tags_labels_and_clients_are_read_with_limits_and_only_the_tag_may_leave(clickhouse, tmp_path):
    """The three tag, label and client statements, against a real server: only text matching codecop:<tag> comes back
    from the tag statement; the labels and client names come back for the local file; the text cut is a setting; every
    statement is audited with its limits; a call site with no SQL text is placed by its tag."""
    from codecop import client
    from codecop.realdb import facts as facts_mod

    sb, conn, _ = clickhouse
    audit = Audit(tmp_path, conn)
    settings = realdb.pull_settings({"db_pull": {"text_max_chars": 30}})
    with realdb.open_reader(conn, audit, settings=settings) as reader:
        time.sleep(1.2)
        w = reader.workload(hours=24, top=50)
    tagged = [q for q in w["queries"] if q.get("tags")]
    assert [t["tag"] for q in tagged for t in q["tags"]] == ["app/tagged.go:12"], "only the tag; the free text around it stays on the server"
    assert tagged[0]["tags"][0]["executions"] == 3, "the text is cut at 30 characters here, so labelled_in_text can not be seen"
    labelled = [q for q in w["queries"] if q.get("comments")]
    assert any("nightly export for secret-customer" in c for q in labelled for c in q["comments"]), "the labels as written, for the local file"
    assert any(q.get("clients", {}).get("interfaces") for q in w["queries"]), "driver and tool names per shape"
    assert w["text_max_chars"] == 30 and all(len(q["text"]) <= 30 for q in w["queries"]) and any(q["text_truncated"] for q in w["queries"])
    sent = {e["id"]: e for e in audit.entries if e["sent"]}
    for sid in ("ch.workload.tags", "ch.workload.comments", "ch.workload.clients", "ch.workload.texts"):
        assert sent[sid]["ok"] and sent[sid]["limits"] == dict(realdb.with_limits(rch.STATEMENTS[sid], {}).limits.__dict__), sid
    assert sent["ch.workload.texts"]["params"]["text_chars"] == 30

    # switched off by a setting: not sent
    audit2 = Audit(None, conn)
    with realdb.open_reader(conn, audit2, settings=realdb.pull_settings({"db_pull": {"tags": False, "comments": False, "clients": False}})) as reader:
        reader.workload(hours=24, top=50)
    assert not any(e["id"].startswith(("ch.workload.tags", "ch.workload.comments", "ch.workload.clients")) for e in audit2.entries)

    # the tag places a statement at a call site that holds no SQL text; it goes up as the tag -> call site link, the label does not
    inv = {"call_sites": [site("tg", "", [], file="app/tagged.go", line=12, resolution="unresolved")]}
    inv["call_sites"][0]["file"], inv["call_sites"][0]["line"] = "app/tagged.go", 12
    m = match_mod.match(inv, w)
    assert m["sites"]["tg"]["match"] == "tag" and m["sites"]["tg"]["executions"] == 3
    out = tmp_path / "out"
    out.mkdir()
    (out / "db_workload.json").write_text(json.dumps({"connections": {"clickhouse": w}}))
    (out / "db_match.json").write_text(json.dumps({"engines": {"clickhouse": m}}))
    (out / "db_catalog.json").write_text(json.dumps({"connections": {"clickhouse": {"engine": "clickhouse", "databases": [{"database": "app"}], "tables": []}}}))
    summary = facts_mod.upload_summary(out)
    tags = summary["workload"]["clickhouse"]["tags"]
    assert tags == [{"hash": tagged[0]["hash"], "tags": ["app/tagged.go:12"], "match": "tag", "site_ids": ["tg"], "executions": 3,
                     "read_bytes": tagged[0]["tags"][0]["read_bytes"]}]
    text = json.dumps(summary)
    for leak in ("secret-customer", "nightly export", "secret-tenant", "app.small", "clickhouse-", "127.0.0.1"):
        assert leak not in text, leak
    assert client.find_forbidden({"database": summary}) == []


@pytest.fixture(scope="module")
def postgres(tmp_path_factory):
    """A PostgreSQL container that listens on a local port, with pg_stat_statements and a small schema."""
    runtime = runtime_or_skip()
    name = f"codecop-pgreal-{uuid.uuid4().hex[:8]}"
    started = subprocess.run([runtime, "run", "-d", "--name", name, *sandbox_run_args(runtime, name, "/var/lib/postgresql/data", "docker.io/library/postgres:17"), "-p", "127.0.0.1::5432",
                              "-e", f"POSTGRES_PASSWORD={PASSWORD}", "docker.io/library/postgres:17",
                              "-c", "shared_preload_libraries=pg_stat_statements"], capture_output=True, text=True)
    if started.returncode != 0:
        pytest.skip(f"could not start postgres: {started.stderr[:200]}")
    try:
        port = int(subprocess.run([runtime, "port", name, "5432/tcp"], capture_output=True, text=True).stdout.strip().splitlines()[0].rsplit(":", 1)[1])

        def psql(sql: str) -> str:
            return subprocess.run([runtime, "exec", "-i", name, "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-Atc", sql],
                                  capture_output=True, text=True).stdout

        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and psql("SELECT 1").strip() != "1":
            time.sleep(0.5)
        time.sleep(1.0)       # the image restarts once after initialising
        while time.monotonic() < deadline and psql("SELECT 1").strip() != "1":
            time.sleep(0.5)
        psql("CREATE EXTENSION pg_stat_statements; CREATE TYPE mood AS ENUM ('ok', 'bad');"
             "CREATE TABLE orders (id bigserial PRIMARY KEY, tenant text NOT NULL, status mood NOT NULL DEFAULT 'ok', total numeric(10,2), "
             "created_at timestamptz NOT NULL DEFAULT now(), note text);"
             "CREATE INDEX orders_tenant_created ON orders (tenant, created_at DESC);"
             "CREATE TABLE logs (id bigint, day date NOT NULL, msg text) PARTITION BY RANGE (day);"
             "CREATE TABLE logs_2026 PARTITION OF logs FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');"
             "INSERT INTO orders (tenant, status, total, note) SELECT 'tenant-' || (g % 40), CASE WHEN g % 9 = 0 THEN 'bad' ELSE 'ok' END::mood, g, "
             "'private note ' || g FROM generate_series(1, 20000) g;"
             "INSERT INTO logs SELECT g, '2026-03-01'::date + (g % 100), 'm' FROM generate_series(1, 5000) g; ANALYZE;"
             "CREATE ROLE app LOGIN PASSWORD '" + PASSWORD + "'; GRANT pg_read_all_stats TO app; GRANT ALL ON ALL TABLES IN SCHEMA public TO app; GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO app; GRANT CREATE ON SCHEMA public TO app;")
        psql("SELECT pg_stat_statements_reset();")
        for i in range(25):
            psql(f"SELECT id, total FROM orders WHERE tenant = 'tenant-{i}' AND status = 'ok' ORDER BY created_at DESC LIMIT 20")
        psql("SELECT count(*) FROM orders WHERE note LIKE '%private note 77%'")
        conn = Connection("postgres", "postgres", "127.0.0.1", port, "app", Secret(PASSWORD), "postgres", False, "test.env")
        yield psql, conn, tmp_path_factory.mktemp("pg-out")
    finally:
        remove_sandbox(runtime, name)       # the container and its volumes


@pytest.mark.sandbox
def test_postgres_read_only_catalog_workload_plans_and_sample(postgres):
    psql, conn, out = postgres
    audit = Audit(out, conn)
    with realdb.open_reader(conn, audit) as reader:
        cap = reader.check()
        assert cap["read_only_enforced"] and cap["catalog"] and cap["workload"] and cap["version"].startswith("17")
        assert cap["limits_applied"]["lock_timeout"] == "2s" and cap["limits_applied"]["statement_timeout"] == "30s"
        assert cap["account_can_write"] is True and any("write to" in k for k in cap["write_access_kinds"]), "INSERT was granted: reported"
        # The account may INSERT, and the server still refuses: the session is read-only.
        before = psql("SELECT count(*) FROM orders").strip()
        for sql in ("INSERT INTO orders (tenant) VALUES ('x')", "CREATE TABLE z (a int)", "DELETE FROM orders", "TRUNCATE logs",
                    "UPDATE orders SET note = 'x'", "SELECT nextval('orders_id_seq')"):
            with pytest.raises(Exception) as refused:
                reader.con.run(sql)
            assert "25006" in str(refused.value) or "read-only" in str(refused.value), sql
            reader.con.run("ROLLBACK")
        assert psql("SELECT count(*) FROM orders").strip() == before
        # A read-only session does not stop VACUUM or ANALYZE on the server; the allowlist does, before anything is sent.
        for sql in ("DELETE FROM orders", "ANALYZE orders", "VACUUM orders", "SELECT pg_sleep(10)", "LOCK TABLE orders"):
            with pytest.raises(DbError):
                reader.run_statement(Statement("x", "A", sql, "x"), {})

        cat = reader.catalog()
        tables = {t["name"]: t for t in cat["tables"]}
        orders, logs = tables["orders"], tables["logs"]
        assert orders["rows"] == 20000 and orders["bytes_on_disk"] > 0 and orders["index_bytes"] > 0 and "logs_2026" not in tables
        assert logs["kind"] == "partitioned table" and logs["rows"] == 5000 and logs["partitions"] == 1 and logs["partition_key"] == "RANGE (day)"
        assert [p["name"] for p in cat["partitions"]] == ["logs_2026"]
        cols = {c["name"]: c for c in orders["columns"]}
        assert cols["status"]["type"] == "mood" and cols["tenant"]["not_null"] and cols["tenant"]["n_distinct"] == 40.0
        assert cols["id"]["n_distinct"] == -1.0 and cols["note"]["avg_width"] > 10 and cols["total"]["correlation"] is not None
        assert {i["name"] for i in orders["indexes"]} == {"orders_pkey", "orders_tenant_created"}
        script = orders["create_sql"]
        assert "CREATE TYPE \"mood\" AS ENUM ('ok', 'bad')" in script and "PRIMARY KEY (id)" in script and "numeric(10,2)" in script
        assert "CREATE INDEX orders_tenant_created ON public.orders USING btree (tenant, created_at DESC)" in script
        dumped = json.dumps(cat)
        assert "private note" not in dumped and "tenant-1" not in dumped, "statistics, never values"

        # The real definition builds on the sandbox as it is.
        from codecop.engines.postgres import PostgresSandbox
        with PostgresSandbox("17") as sb:
            notes = sb.create_table({"name": "orders", "create_sql": script})
            assert set(sb.column_types("orders")) == set(cols), notes

        w = reader.workload(top=20)
        assert w["available"] and w["source"] == "pg_stat_statements" and w["window_hours"] is None
        top = next(q for q in w["queries"] if "ORDER BY created_at DESC" in q["text"])
        assert top["executions"] == 25 and top["read_bytes"] > 0 and "$1" in top["text"] and "tenant-" not in " ".join(q["text"] for q in w["queries"])
        utility = [q["text"][:70] for q in w["queries"] if q["text"].lower().lstrip().startswith(("create", "grant", "analyze", "set"))]
        assert utility == [], "no utility statements"
        m = match_mod.match({"call_sites": [{**site("o1", "SELECT id, total FROM orders WHERE tenant = $1 AND status = $2 ORDER BY created_at DESC LIMIT $3",
                                                    ["orders"]), "engine": "postgres"}]}, w)
        assert m["sites"]["o1"]["match"] == "exact" and m["sites"]["o1"]["executions"] == 25 and m["window_hours"] is None

        plans = reader.plans(w, limit=20)
        planned = next(p for p in plans["plans"] if p["hash"] == top["hash"])
        assert plans["available"] and planned["ok"] and any(n["relation"] == "orders" for n in planned["nodes"])
        assert all(e["statement"].startswith("EXPLAIN (GENERIC_PLAN, FORMAT JSON) ") for e in audit.entries if e["tier"] == "C")
        assert not any(__import__("re").search(r"\bANALYZE\b", e["statement"], 2) for e in audit.entries if e["tier"] == "C"), "never EXPLAIN ANALYZE"

        s = sample_mod.run(reader, cat, tables=["orders"], rows=20_000)
        entry = s["tables"][0]
        assert entry["ok"] and entry["sampled_rows"] > 1000 and entry["columns"]["tenant"]["distinct_in_sample"] == 40
        assert entry["columns"]["created_at"]["min"][:4].isdigit() and "private note" not in json.dumps(s)
    text = (out / realdb.AUDIT_FILE).read_text()
    assert PASSWORD not in text and "127.0.0.1" not in text
    assert audit.summary()["by_tier"].keys() >= {"check", "A", "B", "C", "D"}


@pytest.mark.sandbox
def test_db_commands_end_to_end_on_a_sandbox(clickhouse, tmp_path):
    sb, conn, _ = clickhouse
    env_file = tmp_path / "local.env"
    env_file.write_text(f"CH_HOST=127.0.0.1\nCH_PORT={conn.port}\nCH_USERNAME={conn.user}\nCH_PASSWORD={conn.password.reveal()}\nCLICKHOUSE_DATABASE=app\n")
    out = tmp_path / "out"
    out.mkdir()
    (out / "inventory.json").write_text(json.dumps({"repo": {"name": "demo"}, "summary": {}, "tables": [], "call_sites": [
        site("s1", "SELECT kind, count() FROM events WHERE tenant = {t:String} AND ts >= {since:DateTime} GROUP BY kind", ["events"],
             origins=[{"kind": "http", "name": "GET /kinds"}])]}))
    args = [str(tmp_path), "--env-file", str(env_file), "--out", str(out)]

    checked = CliRunner().invoke(cli.app, ["db", "check", *args], env={"COLUMNS": "250"})
    assert checked.exit_code == 0, checked.output
    assert "clickhouse (local.env)" in checked.output and "What was sent to the databases" in checked.output
    pulled = CliRunner().invoke(cli.app, ["db", "pull", *args, "--top", "50"], env={"COLUMNS": "250"})
    assert pulled.exit_code == 0, pulled.output
    assert "Catalog (tier A)" in pulled.output and "Workload (tier B)" in pulled.output and "Real workload matched to call sites" in pulled.output
    catalog, work = json.loads((out / "db_catalog.json").read_text()), json.loads((out / "db_workload.json").read_text())
    assert catalog["connections"]["clickhouse"]["source"] == "local.env" and len(catalog["connections"]["clickhouse"]["tables"]) == 3
    assert work["connections"]["clickhouse"]["queries"] and not (out / "db_sample.json").exists(), "tier D only with --sample"
    matched = json.loads((out / "db_match.json").read_text())["engines"]["clickhouse"]
    assert matched["sites"]["s1"]["executions"] == 30
    listed = CliRunner().invoke(cli.app, ["db", "match", str(tmp_path), "--out", str(out)], env={"COLUMNS": "250"})
    assert listed.exit_code == 0 and "a/s1.py:7" not in listed.output and "app/s1.py:7" in listed.output and "http GET /kinds" in listed.output
    # Nothing printed or written names the password; the files name no host.
    for text in (checked.output, pulled.output, listed.output, *(p.read_text() for p in out.glob("db_*"))):
        assert conn.password.reveal() == "" or conn.password.reveal() not in text
    assert all("127.0.0.1" not in p.read_text() for p in out.glob("db_*"))

    # --dry-run prints every statement and its limits and connects to nothing (the host here does not exist).
    env_file.write_text("CH_HOST=db.invalid\nCH_PORT=8443\nCH_USERNAME=u\nCH_PASSWORD=p\nPG_HOST=pg.invalid\nPG_USER=u\nPG_PASSWORD=p\nPG_DB=d\n")
    dry_out = tmp_path / "dry"
    dry = CliRunner().invoke(cli.app, ["db", "pull", str(tmp_path), "--env-file", str(env_file), "--out", str(dry_out), "--dry-run", "--plans", "--sample"],
                             env={"COLUMNS": "250"})
    assert dry.exit_code == 0, dry.output
    for expected in ("ch.catalog.tables", "ch.workload.top", "normalizeQuery(query)", "readonly=1", "pg.catalog.columns", "pg.workload.top",
                     "default_transaction_read_only = on", "GENERIC_PLAN", "--sample", "30,000,000 rows to read"):
        assert expected in dry.output, expected
    assert "db.invalid" not in dry.output and not dry_out.exists()
    none = CliRunner().invoke(cli.app, ["db", "check", str(tmp_path), "--env-file", str(env_file), "--engine", "clickhouse", "--connection", "nope"])
    assert none.exit_code == 2


# ---- the real database feeding the pipeline --------------------------------

class RealPathRunner:
    """A stand-in agent. Rank: returns the first shortlist entry as a candidate and no table definitions (the prompt
    already holds the real ones). Profile: guesses a row count that is far off."""
    name = "fake"

    def __init__(self):
        self.prompts: list[str] = []

    def billing_note(self) -> str:
        return "fake billing"

    def billing_mode(self) -> str:
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentResult
        self.prompts.append(prompt)
        if "## Shortlist" in prompt:
            ids = [line[4:] for line in prompt.split("## Shortlist", 1)[1].splitlines() if line.startswith("### ")]
            cand = {"id": ids[0], "title": "Tenant count reads every kind", "severity": "high", "confidence": "high", "causes": [], "assumptions": [],
                    "baseline_sql": "SELECT kind, count() FROM events WHERE tenant = {t:String} AND ts >= {since:DateTime} GROUP BY kind",
                    "params": [{"name": "t", "value": "t7"}, {"name": "since", "value": "2026-11-01 00:00:00"}], "tables": ["app.events"],
                    "variants": [{"kind": "rewrite", "change": "count only kind a", "tradeoffs": ["changes_results"], "same_results": False, "setup_sql": [],
                                  "sql": "SELECT kind, count() FROM events WHERE tenant = {t:String} AND ts >= {since:DateTime} AND kind = 'a' GROUP BY kind"}]}
            return AgentResult(output={"candidates": [cand], "table_definitions": [],
                                       "rejected": [{"id": i, "code": "already_cheap", "detail": "x"} for i in ids[1:]]},
                               model="fake-1", cost_usd=0.4, duration_s=1.0, turns=2, usage={})
        return AgentResult(output={"tables": [{"name": "events", "rows": 5_000_000_000, "rows_basis": "a guess", "rows_confidence": "low", "fixtures": [],
                                               "columns": [{"name": "tenant", "kind": "key", "distinct": 9, "source": "guess", "confidence": "low"},
                                                           {"name": "ts", "kind": "timestamp", "days_back": 30, "source": "guess", "confidence": "low"},
                                                           {"name": "kind", "kind": "categorical", "values": [{"value": "a", "weight": 1}, {"value": "b", "weight": 2}],
                                                            "source": "guess", "confidence": "low"},
                                                           {"name": "payload", "kind": "text", "avg_len": 8, "source": "guess", "confidence": "low"}]}]},
                           model="fake-1", cost_usd=0.2, duration_s=1.0, turns=1, usage={})


def full_site(sid: str, sql: str, tables: list[str], **kw) -> dict:
    return {**site(sid, sql, tables), "symbol": "f", "sink": "client.query", "resolution": "literal", "flags": [], "sql_hash": f"h-{sid}",
            "known_sink": True, "kind": "call", "role": "app", "parse_ok": True, "origin_count": 1,
            "origins": [{"kind": "http", "name": f"GET /{sid}", "file": "app/routes.py", "line": 1, "hops": 1}], **kw}


@pytest.mark.sandbox
def test_real_catalog_and_workload_drive_rank_profile_bench_report(clickhouse, tmp_path, monkeypatch):
    from codecop import client, coverage as coverage_mod
    from codecop.realdb import facts as facts_mod

    sb, conn, _ = clickhouse
    env_file = tmp_path / "local.env"
    env_file.write_text(f"CH_HOST=127.0.0.1\nCH_PORT={conn.port}\nCH_USERNAME={conn.user}\nCH_PASSWORD={conn.password.reveal()}\nCLICKHOUSE_DATABASE=app\n")
    out = tmp_path / "out"
    out.mkdir()
    inventory = {"generated_at": "2026-11-27T10:00:00+00:00", "repo": {"name": "demo", "root": str(tmp_path)}, "version_evidence": [],
                 "summary": {"files_scanned": 3, "sites": 3, "sites_in_tests": 0, "tables_defined": 0, "by_engine": {"clickhouse": 3}, "by_language": {"python": 3}},
                 "tables": [], "entry_points": [], "areas": [{"path": "app", "role": "app", "basis": "agent", "sites": 3}], "call_sites": [
                     # the static scan likes this one best: SELECT *, no filter, in a loop. The log says it barely runs.
                     full_site("cold", "SELECT * FROM small", ["small"], flags=["select_star", "no_filter", "in_loop"]),
                     full_site("hot", "SELECT kind, count() FROM events WHERE tenant = {t:String} AND ts >= {since:DateTime} GROUP BY kind", ["events"]),
                     full_site("warm", "SELECT payload FROM events WHERE tenant = %(t)s AND «extra» ORDER BY ts DESC LIMIT %(n)s", ["events"])]}
    (out / "inventory.json").write_text(json.dumps(inventory))
    runner = RealPathRunner()
    monkeypatch.setattr("codecop.agent.get_runner", lambda name: runner)
    args = [str(tmp_path), "--out", str(out)]
    wide = {"COLUMNS": "250"}

    time.sleep(1.2)           # the workload window ends before the current second
    pulled = CliRunner().invoke(cli.app, ["db", "pull", *args, "--env-file", str(env_file)], env=wide)
    assert pulled.exit_code == 0, pulled.output
    facts = facts_mod.load(out)
    assert set(facts.site_load("clickhouse")) == {"hot", "warm"} and facts.rows("clickhouse", "events") == 200_000
    real = facts.definition("clickhouse", "app.events")
    assert real["name"] == "events" and real["source"] == "real catalog" and real["create_sql"].startswith("CREATE TABLE events (")
    assert "INDEX by_kind" in real["create_sql"] and facts.definition("clickhouse", "names") is None, "a dictionary is not a table to load"
    assert facts_mod.sandbox_ddl("CREATE TABLE db.t UUID 'a0b1c2d3-0000-4000-8000-000000000000' (`a` Int8, `d` Date) ENGINE = SharedMergeTree('/x/{uuid}', '{replica}') "
                                 "ORDER BY a TTL d + toIntervalDay(30) SETTINGS index_granularity = 8192, storage_policy = 's3'", "db", "t") == \
        "CREATE TABLE t (`a` Int8, `d` Date) ENGINE = SharedMergeTree('/x/{uuid}', '{replica}') ORDER BY a SETTINGS index_granularity = 8192"

    # Rank: measured load decides the order, and the prompt carries the real definition and the real numbers.
    ranked = CliRunner().invoke(cli.app, ["rank", *args, "--engine-version", "25.8", "--depth", "top", "--yes"], env=wide)
    assert ranked.exit_code == 0, ranked.output
    assert "measured load for 2 call sites" in ranked.output and "1 from the real database, 0 assembled by the agent" in ranked.output
    assert "est. cost $0.40 (API rates; plan login, not billed per token)" in ranked.output
    rank_data = json.loads((out / "rank.json").read_text())
    # hot: real load. cold: never seen in the log, so nothing is known. warm: seen, and measured as negligible
    # (five runs that read almost nothing), so it goes below the one nothing is known about.
    assert [s["id"] for s in rank_data["shortlist"]] == ["hot", "cold", "warm"]
    assert facts.site_load("clickhouse")["warm"]["share_of_read_bytes"] < facts.negligible_share
    assert rank_data["scoring"] == "measured load" and rank_data["shortlist"][0]["measured_executions"] == 30
    assert rank_data["agent"]["billing"] == "plan" and rank_data["agent"]["cost_basis"] == "estimate at API rates"
    definition = rank_data["table_definitions"][0]
    assert [d["name"] for d in rank_data["table_definitions"]] == ["events"] and definition["source"] == "real catalog" and not definition["inferred"]
    assert rank_data["candidates"][0]["tables"] == ["events"], "the agent wrote app.events; the catalog's name is used"
    prompt = runner.prompts[0]
    assert "### events (real: read from the database catalog; exact, never return or change it)" in prompt
    assert "real: 200,000 rows" in prompt and "measured (last 1.0 h): 30 executions" in prompt and "of all bytes read by queries" in prompt
    assert "rows read per row returned, an aggregate by its shape, where that is expected" in prompt and "bytes per row read" in prompt
    assert prompt.index("### hot") < prompt.index("### cold") < prompt.index("### warm")
    assert conn.password.reveal() == "" or conn.password.reveal() not in prompt
    assert "127.0.0.1" not in prompt, "no address in what the agent sees"
    # Without the db files the same inventory ranks by the static score, as before.
    plain = CliRunner().invoke(cli.app, ["rank", *args, "--engine-version", "25.8", "--depth", "top", "--no-db", "--dry-run"], env=wide)
    assert plain.exit_code == 0 and "Real database" not in plain.output
    assert (out / "rank_prompt.md").read_text().index("### cold") < (out / "rank_prompt.md").read_text().index("### hot")

    # Profile: the row count is the real one, marked as such; the columns stay inferred.
    profiled = CliRunner().invoke(cli.app, ["profile", *args], env=wide)
    assert profiled.exit_code == 0, profiled.output
    prof = json.loads((out / "profile.json").read_text())
    table = prof["tables"][0]
    assert (table["rows"], table["rows_evidence"], table["rows_confidence"]) == (200_000, "real catalog", "high")
    assert {c["evidence"] for c in table["columns"]} == {"inferred"} and prof["agent"]["billing"] == "plan"
    assert "real: 200,000 rows" in runner.prompts[-1] and "Row counts: 1 of 1 tables from the real database catalog" in profiled.output

    # Bench builds the real definition, and the report says what was real and what was generated.
    benched = CliRunner().invoke(cli.app, ["bench", *args, "--max-rows", "50000", "--scales", "1", "--runs", "1"], env=wide)
    assert benched.exit_code == 0, benched.output
    reported = CliRunner().invoke(cli.app, ["report", *args], env=wide)
    assert reported.exit_code == 0, reported.output
    findings = json.loads((out / "findings.json").read_text())
    f = findings["findings"][0]
    assert findings["evidence_tier"] == f["evidence_tier"] == "real schema + real workload, synthetic data"
    assert findings["sandbox_tables"][0]["ok"] and f["status"] in ("verified", "unverified")
    assert f["real"]["executions"] == 30 and f["real"]["match"] == "exact" and f["real"]["window_hours"] == 1.0 and f["real"]["read_bytes"] > 0
    assert f["access"][0]["rows_estimate"] == 200_000 and findings["database"]["real_definitions"] >= 1 and findings["database"]["scoring"] == "measured load"
    page = (out / "report.html").read_text()
    assert "est. cost $0.60 (API rates; this run used a Claude plan login" in page and "measured: " in page and "ranked by measured load" in page
    assert re.search(r"\d+ table definitions from the real database", page) and "real database catalog" in page

    # Coverage: what share of the measured load was examined.
    cov = findings["coverage"]["measured_load"]
    assert cov["window_hours"] == 1.0 and cov["read_bytes"] > 0 and cov["matched"]["shapes"] == 2 and cov["examined"]["shapes"] == 2
    assert cov["candidate"]["shapes"] == 1 and 0 < cov["candidate"]["share_of_read_bytes"] <= cov["examined"]["share_of_read_bytes"] <= cov["matched"]["share_of_read_bytes"] <= 1
    assert cov["unmatched"]["shapes"] >= 1 and cov["kept"]["shapes"] == cov["matched"]["shapes"] + cov["likely"]["shapes"] + cov["unmatched"]["shapes"]
    shown = CliRunner().invoke(cli.app, ["coverage", *args, "--detail"], env=wide)
    assert shown.exit_code == 0 and "measured load (last 1.0 h)" in shown.output and "no call site in this repo" in shown.output
    assert coverage_mod.compute(inventory)["measured_load"] is None

    # The bundle: counts and sizes from the real database; no definition, no query text, no address, no names of databases.
    bundle, _ = client.build_bundle(out)
    assert client.find_forbidden(bundle) == []
    db = bundle["database"]
    assert {t["name"]: t["rows"] for t in db["tables"]}["events"] == 200_000 and db["connections"][0]["read_only_enforced"] is True
    w = db["workload"]["clickhouse"]
    assert w["sites"]["hot"]["rows_read_per_row_returned"] > 1 and w["sites"]["hot"]["aggregate_kind"] == "group_by"
    assert w["sites"]["hot"]["bytes_read_per_row_read"] > 0 and w["sites"]["hot"]["bytes_returned_per_run"] > 0
    assert f["real"]["rows_read_per_run"] > 0 and f["load"] == f["real"] and "rows_read_per_row_returned" in f["scan"]
    assert "Read against returned" in page and "aggregate: GROUP BY" in page
    assert w["sites"]["hot"]["executions"] == 30 and "hashes" not in w["sites"]["hot"] and w["unmatched"]["shapes"] >= 1 and "unmatched_queries" not in w
    assert bundle["findings"]["table_definitions"][0]["create_sql"] == client.REAL_DEFINITION_PLACEHOLDER
    assert bundle["coverage"]["measured_load"]["examined"]["shapes"] == 2
    # The normalized text of the statements production ran goes up by default, every literal `?` and no database prefix;
    # nothing else of a statement's text does. With [push] observed_text off it stays here too.
    observed_up = bundle["database"]["workload"]["clickhouse"].pop("observed_queries")
    assert observed_up and all("?" in q["normalized_text"] for q in observed_up if "WHERE" in q["normalized_text"])
    for leak in ("127.0.0.1", "CREATE TABLE", "app.events", "local.env", "202611", "secret-tenant", "2026-11-01"):  # its own pull statements name system columns; never a value
        assert leak not in json.dumps(observed_up), leak
    text = json.dumps(bundle["database"])
    for leak in ("127.0.0.1", "CREATE TABLE", "normalizeQuery", "SELECT", '"app"', "app.events", "local.env", "partition_", "202611", '"cells"'):
        assert leak not in text, leak
    kept_here, _ = client.build_bundle(out, observed_text=False)
    assert "observed_queries" not in kept_here["database"]["workload"]["clickhouse"] and "SELECT" not in json.dumps(kept_here["database"])
    bundle["database"]["workload"]["clickhouse"]["observed_queries"] = observed_up
    # the sandbox's parts cut by time (parts.py) go up as counts, shares and a column name: no partition id, no time value
    sandbox_text = json.dumps(bundle["findings"]["sandbox_tables"])
    lay = next(t for t in bundle["findings"]["sandbox_tables"] if t["name"] == "events")["part_layout"]
    assert lay["parts_hold"] == "time ranges" and lay["time_column"] == "ts" and all(isinstance(x, float) for x in lay["newest_part_shares"])
    assert set(lay) <= {"basis", "unit", "partitions", "newest_parts", "oldest_parts", "real_newest_parts", "real_oldest_parts", "most_parts_built",
                        "rows_per_mark", "real_rows_per_mark", "parts_hold", "time_column", "time_column_basis", "part_size_ratio",
                        "part_size_basis", "newest_part_shares", "cut_workers", "cut_peak_bytes"}, set(lay)
    fid_text = json.dumps(bundle["findings"]["findings"][0].get("fidelity") or {})
    for leak in ("202611", "127.0.0.1", '"app"', "partition_id"):
        assert leak not in sandbox_text and leak not in fid_text, leak
    # the spread of the runs goes up as numbers; the per-partition detail the same pull read stays in db_catalog.json
    assert w["sites"]["hot"]["spread"]["method"] == "exact" and len(w["sites"]["hot"]["spread"]["rows_read"]) == 3 and "no_result_share" in w["sites"]["hot"]
    pulled_tables = json.loads((out / "db_catalog.json").read_text())["connections"]["clickhouse"]["tables"]
    assert next(t for t in pulled_tables if t["name"] == "events")["partition_parts"]["ids"] == ["202611"]
    assert f["real"]["spread"] == w["sites"]["hot"]["spread"] and f["fidelity"]["graded_against"] == "median"
    assert "INDEX by_kind" not in json.dumps(bundle["findings"]["table_definitions"])
    lines = " ".join(client.describe_upload(bundle))
    assert "The normalized text of" in lines and "every literal value already replaced by `?`, database prefixes removed" in lines
    assert ("Never sent from the real database: literal values, its address, account and database names, partition ids and when they "
            "changed, runs per minute, table definitions") in lines
    assert "stays here ([push] observed_text is off)" in " ".join(client.describe_upload(kept_here))
    # Opting in adds the normalized text of the queries nobody in this repo sends; nothing else changes.
    opted, _ = client.build_bundle(out, include_unmatched_queries=True)
    extra = opted["database"]["workload"]["clickhouse"]["unmatched_queries"]
    assert extra and all("?" in q["normalized_text"] or "SELECT" in q["normalized_text"] for q in extra) and client.find_forbidden(opted) == []
    assert "you asked for this" in " ".join(client.describe_upload(opted))
    # A bundle that somehow carried a definition or an address under `database` is refused.
    for bad in ({"tables": [{"name": "t", "create_sql": "CREATE TABLE t"}]}, {"connections": [{"host": "db.example"}]},
                {"workload": {"clickhouse": {"queries": [{"text": "SELECT 1"}]}}}, {"workload": {"clickhouse": {"normalized_text": "x"}}}):
        assert client.find_forbidden({**bundle, "database": bad}), bad


def test_real_definitions_replace_what_batches_assemble(tmp_path):
    """Two batches would each have assembled `events` with different types (the 'no supertype' failures). With a catalog,
    both are given the real definition and whatever they return for that table is not used."""
    from codecop import rank as rank_mod
    from codecop.agent import AgentResult
    from codecop.realdb import facts as facts_mod

    catalog = {"connections": {"clickhouse": {"engine": "clickhouse", "tables": [
        {"database": "prod", "name": "events", "engine": "SharedMergeTree", "rows": 9_000_000_000, "bytes_on_disk": 4 * 10**11, "partitions": 24,
         "min_partition": "202501", "max_partition": "202612",
         "create_sql": "CREATE TABLE prod.events (`tenant` UUID, `ts` DateTime, `kind` String) ENGINE = SharedMergeTree('/x', '{replica}') "
                       "PARTITION BY toYYYYMM(ts) ORDER BY (tenant, ts) TTL ts + toIntervalDay(400) SETTINGS index_granularity = 8192",
         "columns": [{"name": "tenant", "type": "UUID", "compressed_bytes": 10**9}, {"name": "kind", "type": "String", "compressed_bytes": 3 * 10**10}]},
        {"database": "staging", "name": "events", "engine": "MergeTree", "rows": 5, "bytes_on_disk": 100, "create_sql": "CREATE TABLE staging.events (a Int8) ENGINE = MergeTree ORDER BY a"},
        {"database": "prod", "name": "events_mv", "engine": "MaterializedView", "rows": 0, "create_sql": "CREATE MATERIALIZED VIEW prod.events_mv TO prod.x AS SELECT 1"}]}}}
    facts = facts_mod.Facts(catalog, None, None)
    assert facts.rows("clickhouse", "events") == 9_000_000_000, "the same name in two databases: the larger one"
    assert facts.tables("clickhouse")["events"]["ambiguous"] is True and facts.definition("clickhouse", "events_mv") is None

    sites = [full_site(f"s{n}", f"SELECT kind FROM events WHERE tenant = {{t:String}} AND ts > {n}", ["events"]) for n in range(8)]
    inv = {"call_sites": sites, "tables": [], "repo": {}}

    class Conflicting:
        name = "fake"
        calls = 0

        def run(self, prompt, schema, cwd, **kw):
            Conflicting.calls += 1
            assert "### events (real: read from the database catalog" in prompt and "real: 9,000,000,000 rows" in prompt
            assert "24 partitions (202501 to 202612)" in prompt and "largest columns: kind 30.00 GB" in prompt and "prod." not in prompt
            first = [line[4:] for line in prompt.split("## Shortlist", 1)[1].splitlines() if line.startswith("### ")][0]
            wrong = "String" if Conflicting.calls % 2 else "UInt64"      # each batch would have guessed a different type
            return AgentResult(output={"candidates": [{"id": first, "title": "t", "severity": "low", "confidence": "low", "baseline_sql": "SELECT kind FROM events",
                                                        "params": [], "tables": ["events"], "variants": []}],
                                       "table_definitions": [{"name": "events", "inferred": True, "basis": "queries",
                                                              "create_sql": f"CREATE TABLE events (tenant {wrong}) ENGINE = MergeTree ORDER BY tenant"},
                                                             {"name": "other", "inferred": True, "basis": "queries",
                                                              "create_sql": "CREATE TABLE other (a Int8) ENGINE = MergeTree ORDER BY a"}],
                                       "rejected": []}, model="m", cost_usd=0.1)

    plan = rank_mod.plan(inv, "clickhouse", depth="all", batch_size=4, facts=facts)
    result = rank_mod.run_plan(inv, tmp_path, Conflicting(), plan, engine_version="25.8", concurrency=2, facts=facts)
    assert Conflicting.calls == 2 and len(result["candidates"]) == 2
    by_name = {d["name"]: d for d in result["table_definitions"]}
    assert set(by_name) == {"events", "other"} and by_name["events"]["source"] == "real catalog" and "source" not in by_name["other"]
    assert "`tenant` UUID" in by_name["events"]["create_sql"] and "TTL" not in by_name["events"]["create_sql"] and "prod." not in by_name["events"]["create_sql"]
    assert facts.evidence_tier("clickhouse", result["table_definitions"], "profile-based synthetic") == "profile-based synthetic", "one table was still assembled"
    assert facts.evidence_tier("clickhouse", [by_name["events"]], "profile-based synthetic") == "real schema, synthetic data"


def test_per_day_figures_use_the_hours_the_log_really_holds():
    from codecop.realdb.match import covered_hours

    short = {"window_hours": 24, "first_seen": "2026-11-27 18:30:00", "last_seen": "2026-11-28 04:30:00"}
    assert covered_hours(short) == 10.0
    full = {"window_hours": 24, "first_seen": "2026-11-27 04:30:00", "last_seen": "2026-11-28 04:20:00"}
    assert covered_hours(full) == 24
    assert covered_hours({"window_hours": None, "since": "2026-01-01"}) is None
    assert covered_hours({"window_hours": 24}) == 24
