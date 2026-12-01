from pathlib import Path

from codecop.discover import discover


def run(tmp_path: Path, files: dict[str, str]) -> dict:
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return discover(tmp_path)


def sites(inv: dict, **where) -> list[dict]:
    return [c for c in inv["call_sites"] if all(c[k] == v for k, v in where.items())]


def test_literal_and_flags(tmp_path):
    inv = run(tmp_path, {"app.py": '''
import clickhouse_connect

def page(client, tenant):
    return client.query("SELECT * FROM events FINAL WHERE tenant_id = {t:String} LIMIT 10 OFFSET 20", parameters={"t": tenant})
'''})
    (s,) = sites(inv, kind="call")
    assert s["resolution"] == "literal"
    assert s["engine"] == "clickhouse" and s["statement"] == "select"
    assert s["tables"] == ["events"]
    assert s["symbol"] == "page" and s["line"] == 5
    assert set(s["flags"]) == {"final", "offset_paging", "select_star"}


def test_fstring_inlines_constants_and_marks_runtime_parts(tmp_path):
    inv = run(tmp_path, {"store.py": '''
TABLE_NAME = "app_logs"
_COLUMNS = "request_id, ts"

async def latest(client, where):
    for tenant in tenants:
        await client.query(f"""
            SELECT {_COLUMNS} FROM {TABLE_NAME} FINAL
            WHERE {where} AND tenant = {{tenant:String}}
        """)
'''})
    (s,) = sites(inv, kind="call")
    assert "SELECT request_id, ts FROM app_logs FINAL" in s["sql"]
    assert "«where»" in s["sql"] and "{tenant:String}" in s["sql"]
    assert s["resolution"] == "template"
    assert s["tables"] == ["app_logs"]
    assert "in_loop" in s["flags"] and s["parse_ok"]


def test_local_variable_with_appends(tmp_path):
    inv = run(tmp_path, {"q.py": '''
def search(conn, status):
    sql = "SELECT id, name FROM users WHERE 1 = 1"
    if status:
        sql += " AND status = ?"
    sql += " ORDER BY id"
    return conn.execute(sql, (status,)).fetchall()
'''})
    (s,) = sites(inv, kind="call")
    assert s["sql"] == "SELECT id, name FROM users WHERE 1 = 1 AND status = ? ORDER BY id"
    assert s["resolution"] == "constant"


def test_constant_imported_from_another_file(tmp_path):
    inv = run(tmp_path, {
        "consts.py": 'COUNT_SQL = "SELECT count() FROM audit_events WHERE day = today()"\n',
        "use.py": "from consts import COUNT_SQL\n\ndef n(client):\n    return client.query(COUNT_SQL)\n",
    })
    (s,) = sites(inv, file="use.py")
    assert s["resolution"] == "constant" and s["tables"] == ["audit_events"]
    assert sites(inv, file="consts.py") == []   # the definition is not reported a second time


def test_helper_function_return_value(tmp_path):
    inv = run(tmp_path, {"h.py": '''
def _bounds_query():
    return "SELECT min(ts), max(ts) FROM source_events"

def bounds(ch_client):
    return ch_client.query(_bounds_query())
'''})
    (s,) = sites(inv, symbol="bounds")
    assert s["tables"] == ["source_events"] and s["resolution"] == "template"


def test_wrapper_is_detected_and_its_callers_become_sites(tmp_path):
    inv = run(tmp_path, {"w.py": '''
import clickhouse_connect

def run_sql(client, sql, params=None):
    return client.query(sql, parameters=params)

def top(client):
    q = "SELECT user_id, count() FROM events GROUP BY user_id"
    return run_sql(client, q)
'''})
    inner = sites(inv, symbol="run_sql")
    assert [s["resolution"] for s in inner] == ["parameter"]
    (outer,) = sites(inv, symbol="top")
    assert outer["known_sink"] and outer["tables"] == ["events"]


def test_non_sql_calls_are_ignored(tmp_path):
    inv = run(tmp_path, {"n.py": '''
def f(params, session):
    a = params.query("page")
    b = session.execute("not sql at all")
    return a, b
'''})
    assert inv["call_sites"] == []


def test_schema_versions_and_sql_files(tmp_path):
    inv = run(tmp_path, {
        "ddl.py": '''DDL = """
CREATE TABLE IF NOT EXISTS events (
    tenant_id String,
    ts DateTime64(3),
    status LowCardinality(String)
) ENGINE = ReplacingMergeTree(ts)
PARTITION BY toYYYYMM(ts)
ORDER BY (tenant_id, ts)
"""
''',
        "docker-compose.yml": "services:\n  ch:\n    image: clickhouse/clickhouse-server:25.8\n",
        "queries/top.sql": "SELECT status, count() FROM events GROUP BY status;\nSELECT 1;\n",
    })
    (t,) = inv["tables"]
    assert (t["name"], t["engine"], t["order_by"], t["partition_by"]) == ("events", "ReplacingMergeTree", "(tenant_id, ts)", "toYYYYMM(ts)")
    assert [c["name"] for c in t["columns"]] == ["tenant_id", "ts", "status"]
    assert inv["version_evidence"][0] == {"engine": "clickhouse", "version": "25.8", "strength": "strong", "source": "docker-compose.yml:3"}
    files = sites(inv, kind="sql_file")
    assert len(files) == 2 and files[0]["engine"] == "clickhouse"   # engine inferred from the table definition


def test_fingerprint_survives_line_moves(tmp_path):
    body = 'def f(client):\n    return client.query("SELECT a FROM t WHERE b = 1")\n'
    first = run(tmp_path, {"m.py": body})["call_sites"][0]["id"]
    second = run(tmp_path, {"m.py": "\n\n# moved\n" + body.replace("= 1", "= 2")})["call_sites"][0]["id"]
    assert first == second


def test_progress_events_are_counts_per_language_not_per_file(tmp_path):
    files = {f"app/m{n}.py": f'def f{n}(client):\n    return client.query("SELECT a FROM events WHERE id = {n}")\n' for n in range(30)}
    files["db/schema.sql"] = "CREATE TABLE events (id Int64, a String) ENGINE = MergeTree ORDER BY id;\n"
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    events = []
    inv = discover(tmp_path, on_event=lambda name, label, counts: events.append((name, label, counts)))
    assert len(events) < 10, "31 files, a handful of events"
    done = [c for name, _, c in events if name == "files" and c.get("language") == "python"][0]
    assert (done["files_scanned"], done["files_total"], done["sites"]) == (30, 30, 30)
    assert done["by_language"] == {"python": {"files": 30, "sites": 30}}
    assert [c["phase"] for name, _, c in events if name == "phase"] == ["schema", "analyse", "origins"]
    last = events[-1][2]
    assert last["sites"] == len(inv["call_sites"]) and sum(last["by_engine"].values()) == last["sites"]
    assert str(tmp_path) not in str(events) and "SELECT" not in str(events)
