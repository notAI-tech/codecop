"""SQLite coverage must reflect application code and the strength of the schema evidence."""

import sqlite3

from codecop import baseline, coverage, definitions, loopschema, rank, usageschema, writes
from codecop.discover import discover, probes
from codecop.discover.base import is_test_path
from codecop.sqlinfo import analyze


def site(i, sql, **flags):
    info = analyze(sql, "sqlite")
    return {"id": str(i), "sql_hash": f"h{i}", "file": "app.py", "line": i, "sql": sql,
            "engine": "sqlite", "statement": info.kind, "tables": info.tables, "parse_ok": info.parse_ok,
            "resolution": "literal", "kind": "call", "is_test": False, **flags}


def test_standalone_tests_never_count_as_application_queries(tmp_path):
    for name in ["tests.py", "test.py", "test_items.py", "items_test.py", "items_tests.py", "tests/orders.py"]:
        assert is_test_path(name)
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('import sqlite3\ndb = sqlite3.connect(":memory:")\n'
                        'db.execute("SELECT bogus FROM items")\ndb.execute("DELETE FROM items")\n')
    assert not is_test_path("contest.py")
    (tmp_path / "app.py").write_text('import sqlite3\ndb = sqlite3.connect(":memory:")\n'
                                    'db.execute("CREATE TABLE items (id integer)")\ndb.execute("SELECT id FROM items")\n')
    inv = discover(tmp_path)
    assert all(s["is_test"] for s in inv["call_sites"] if s["file"] != "app.py")
    assert not probes.missed(tmp_path, inv["call_sites"])["missed"]
    assert coverage.repository(inv, [])["sites"] == 1
    assert {s["file"] for s in inv["call_sites"] if rank.eligible(s, "sqlite")} == {"app.py"}
    _, _, doc = baseline.extend(None, None, inv, "sqlite")
    assert len(doc["statements"]) == 1
    assert not writes.extend(None, None, inv, "sqlite")[2]["sites"]


def test_catalog_is_builtin_only_for_sqlite_and_other_tables_are_still_checked():
    for t in ["sqlite_master", "main.SQLITE_SCHEMA", "sqlite_temp_master", "temp.sqlite_schema"]:
        sql = f"SELECT name FROM {t}"
        sqlite3.connect(":memory:").execute(sql)
        assert baseline.system_table(t, "sqlite")
        assert definitions.tables_without_definition(sql, "sqlite", set()) == []
        assert not baseline.system_table(t, "postgres")
    assert definitions.tables_without_definition("SELECT * FROM sqlite_master JOIN items", "sqlite", set()) == ["items"]
    assert definitions.tables_without_definition("SELECT * FROM sqlite_master", "postgres", set()) == ["sqlite_master"]
    assert not baseline.system_table("external.sqlite_master", "sqlite")


def test_inference_filters_tests_and_ambiguous_joins_and_preserves_opt_out():
    inv = {"call_sites": [site(1, "SELECT id, amount FROM items WHERE amount > %s"),
                          site(2, "SELECT bad FROM items", is_test=True), site(3, "SELECT wrong FROM items", role="test"),
                          site(4, "SELECT unknown FROM items i JOIN owners o ON i.owner_id=o.id")]}
    d = usageschema.definition(inv, "items", "sqlite")
    assert d["from_usage"] and d["inferred"] and d["schema_only"]
    db = sqlite3.connect(":memory:")
    db.execute(d["create_sql"])
    assert {row[1] for row in db.execute("PRAGMA table_info(items)")} == {"owner_id", "id", "amount"}
    assert not usageschema.definition(inv, "items", "sqlite", {"usage_definitions": False})
    assert not usageschema.definition(inv, "external.items", "sqlite")
    assert not usageschema.definition({"call_sites": [site(1, "SELECT * FROM items")]}, "items", "sqlite")


def test_partial_schema_needs_corroboration_and_preserves_catalog_and_alters():
    inv = {"call_sites": [site(1, "SELECT added, alt, typo FROM items"),
                          site(2, "SELECT added, alt FROM items WHERE id = ?"),
                          site(3, "INSERT INTO items (id, status) VALUES (?, ?)")]}
    d = {"name": "items", "create_sql": "CREATE TABLE items(id INTEGER, PRIMARY KEY(id)); ALTER TABLE items ADD COLUMN alt TEXT"}
    got = usageschema.complete(d, inv, "sqlite")
    assert got["usage_columns"] == 2 and "typo" not in got["create_sql"]
    db = sqlite3.connect(":memory:")
    db.executescript(got["create_sql"])
    db.execute("SELECT status, added, alt FROM items")
    real = dict(d, source="real catalog")
    assert usageschema.complete(real, inv, "sqlite") == real


def test_fixture_is_labeled_and_never_displaces_production():
    fixture = site(1, "CREATE TABLE items(id integer, fake integer)", is_test=True, file="tests.py", statement="ddl")
    inv = {"call_sites": [fixture]}
    assert "test fixture" in loopschema.sqlite_definition(inv, "items")["basis"]
    inv["call_sites"] += [site(2, "CREATE TABLE items(id integer)", statement="ddl", engine=""),
                          site(3, "CREATE INDEX fake_idx ON items(id)", statement="ddl", is_test=True),
                          site(4, "SELECT id FROM items WHERE id = 'fake'", is_test=True)]
    assert "fake" not in loopschema.sqlite_definition(inv, "items", ["tests.py"])["create_sql"]
    assert not loopschema.literals_by_column(inv, "items", "sqlite")


def test_standalone_expression_does_not_recommend_pulling_a_database():
    _, _, doc = baseline.extend(None, None, {"call_sites": [site(1, "SELECT sqlite_version()")]}, "sqlite")
    assert baseline.unjudged(doc)[0]["reason"] == "no_base_table"


def test_sqlite_single_quoted_identifier_is_not_added_twice():
    d = {"name": "settings", "create_sql": "CREATE TABLE settings(id INTEGER, 'default' BOOLEAN)"}
    inv = {"call_sites": [site(1, 'SELECT "default" FROM settings'),
                          site(2, 'INSERT INTO settings ("default") VALUES (?)')]}
    assert usageschema.complete(d, inv, "sqlite") == d
    assert "default" in rank._columns(d["create_sql"])[1]


def test_write_only_inference_uses_same_opt_out():
    inv = {"call_sites": [site(1, 'INSERT INTO orders (id, status) VALUES (?, ?)')]}
    ranked, _, doc = writes.extend(None, None, inv, "sqlite")
    assert doc["sites"][0]["finding"]
    assert ranked["table_definitions"][0]["from_usage"]
    _, _, off = writes.extend(None, None, inv, "sqlite", baseline_settings={"usage_definitions": False})
    assert off["sites"][0]["reason"] == "write_table_not_defined"


def test_family_from_a_different_engine_is_not_a_measurement():
    inv = {"call_sites": [site(1, "SELECT id FROM orders", engine="mysql")]}
    family = {"rollup": {"state": "nothing_to_gain"},
              "variants": [{"id": "v", "basis": "literal", "sql": "SELECT id FROM orders",
                            "outcome": {"state": "nothing_to_gain", "from": "sandbox"}}]}
    result = coverage.repository(inv, [coverage.EngineRun("sqlite")], families={"1": family})
    assert result["judged_measured"] == 0
    assert result["not_judged"][0]["reason"] == "other_engine"
    assert coverage.repository(inv, [coverage.EngineRun("mysql")], families={"1": family})["judged_measured"] == 1


def test_alter_foreign_key_actions_are_not_application_writes():
    from codecop.sqlinfo import analyze
    for action in ("ON DELETE CASCADE", "ON UPDATE SET NULL"):
        sql = "ALTER TABLE tasks ADD COLUMN owner INTEGER REFERENCES users(id) " + action
        assert analyze(sql, "sqlite").kind == "ddl"
    assert analyze("ALTER TABLE db.t ON CLUSTER servers DELETE WHERE x = 1", "clickhouse").kind == "delete"
    assert analyze("ALTER TABLE t UPDATE x = 1 WHERE y = 2", "clickhouse").kind == "update"
