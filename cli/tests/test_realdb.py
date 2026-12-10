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
    from coverage_fixtures import make_bench, make_inventory, make_rank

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
    from codecop import fixgroups      # (a minor fix is low severity, by its proof state, not by the ratio)
    assert f["read_shape"] == {"aggregate": False, "aggregate_kind": ""} and \
        f["severity"] == ("low" if fixgroups.proof_state(f) in fixgroups.MINOR else "high"), "the ratio explains; it does not set severity"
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
    f = next(x for x in data["findings"] if x["id"] == "a1")
    assert f["severity"] == ("low" if fixgroups.proof_state(f) in fixgroups.MINOR else "high")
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


# ---- the real database feeding the pipeline --------------------------------


