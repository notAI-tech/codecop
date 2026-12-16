"""Current declarative schemas, migration history and generated data must agree."""

import sqlite3

from codecop import loopschema, usageschema
from codecop.discover import discover, schema_py


def test_python_schema_reaches_sqlite_and_keeps_keys_and_indexes(tmp_path):
    (tmp_path / "schema.py").write_text("""from app.db import Table as T, Column as C, Index
items = [
    T('orders', key='id')[C('id', auto_increment=True), C('created', 'int64'), Index(['created'])],
    T('prices', key=('kind', 'name'))[
        C('kind'), C('name', size=30), C('cents', type='int'), Index(['name'], unique=True)],
]
""")
    tables = discover(tmp_path)
    by_name = {t["name"]: t for t in tables["tables"]}
    assert set(by_name) == {"orders", "prices"}
    orders = by_name["orders"]
    assert orders["defined_at"] == ["schema.py:3"]
    assert orders["primary_key"] == "id"
    assert orders["columns"][0]["default"]
    assert orders["indexes"][0]["columns"] == ["created"]
    assert orders["indexes"][0]["at"] == "schema.py:3"
    db = sqlite3.connect(":memory:")
    for name in by_name:
        definition = loopschema.sqlite_definition(tables, name)
        assert definition["inferred"] and "schema.py:" in definition["basis"]
        db.executescript(definition["create_sql"])
    db.execute("INSERT INTO orders(created) VALUES (1234)")
    assert db.execute("SELECT id,created FROM orders").fetchone() == (1, 1234)
    assert sum(i[2] for i in db.execute("PRAGMA index_list(prices)")) == 2
    db.execute("INSERT INTO prices(kind,name,cents) VALUES ('a','b',9) ON CONFLICT(kind,name) DO NOTHING")


def test_only_complete_static_declarations():
    src = """
class Example:
    def old(self):
        return Table("ignored")[Column("id")]
tables = [Table("items")[Column("id"), Column(unknown)],
          Table(name)[Column("id")],
          Table("items")[Column("id"), Index(["missing"])],
          Table("items", key="missing")[Column("id")],
          Table("items")[Column("id"), Column("ID")],
          Table("items")[Column("id"), Index(["id"], unique=flag)],
          Table("items")[Column("id"), Column("a", type="text UNIQUE")],
          Table("items")[Column("id"), *extra_columns],
          Table("items")[Column("id", **options)],
          Table("items")[Column("id"), Index("id", where="x")],
          Table("items")[Column("id", 0)],
          Table("items")[Column("id"), Column("qty", type=some_type)],
          db.Table("good")[db.Column("id")]]
"""
    assert [t.name for t in schema_py.find_tables("schema.py", src)] == ["good"]
    assert not schema_py.find_tables("schema.py", src + "\n(")


def test_upgrade_does_not_resurrect_stale_columns_or_indexes(tmp_path):
    (tmp_path / "store/upgrades").mkdir(parents=True)
    (tmp_path / "store/schema.py").write_text(
        'customers = Table("customers", key="id")[Column("id", type="int"), Column("name"), Index(["name"])]')
    (tmp_path / "store/upgrades/001.sql").write_text(
        "CREATE TABLE customers (id INTEGER, old TEXT, removed TEXT, UNIQUE(old, removed));\n"
        "CREATE INDEX stale ON customers(id);\nALTER TABLE customers ADD COLUMN gone INTEGER;\n"
        "DROP INDEX customers_name_idx;")
    (tmp_path / "store/tests").mkdir()
    (tmp_path / "store/tests/fixture.py").write_text(
        'customers = Table("customers")[Column("wrong"), Column("removed"), Column("bogus")]')
    inv = discover(tmp_path)
    table = next(t for t in inv["tables"] if t["name"] == "customers")
    assert table["defined_at"][0] == "store/schema.py:1"
    assert [c["name"] for c in table["columns"]] == ["id", "name"]
    assert [i["columns"] for i in table["indexes"]] == [["name"]]
    inv["call_sites"].append({"engine": "sqlite", "tables": ["customers"], "statement": "insert",
                              "file": "store/upgrades/001.sql", "sql": "INSERT INTO customers (old) VALUES ('a')"})
    definition = loopschema.sqlite_definition(inv, "customers")
    sql = usageschema.complete(definition, inv, "sqlite")["create_sql"]
    db = sqlite3.connect(":memory:")
    db.executescript(sql)
    assert [c[1] for c in db.execute("PRAGMA table_info(customers)")] == ["id", "name"]
    assert [c[1] for c in db.execute("PRAGMA index_list(customers)")] == ["customers_name_idx"]


def test_filtered_key_values_are_retained_without_collapsing_large_unique_tables():
    decl = 'items = Table("items", key=("category", "name"))[Column("category"), Column("name")]'
    t = schema_py.find_tables("schema.py", decl)[0].to_dict()
    inv = {"tables": [t], "call_sites": [{"engine": "sqlite", "tables": ["items"], "statement": "select",
                                          "sql": "SELECT * FROM items WHERE category='food' AND name='apple'"}]}
    d = loopschema.sqlite_definition(inv, "items")
    profile = loopschema.schema_profile(d, inv, "sqlite", loopschema.DEFAULTS)
    category, name = profile["columns"]
    assert category["kind"] == "categorical" and category["values"][0]["value"] == "food"
    assert name["kind"] == "key" and name["distinct"] == profile["rows"]
    assert name["pinned"][0]["value"] == "apple"
    t["indexes"][0]["unique"] = False
    profile = loopschema.schema_profile(loopschema.sqlite_definition(inv, "items"), inv, "sqlite", loopschema.DEFAULTS)
    assert all(c["kind"] == "categorical" for c in profile["columns"])


def test_quoted_declaration_keys():
    decl = 'items = Table("items", key="group")[Column("group"), Column("order"), Index(["order"])]'
    table = schema_py.find_tables("schema.py", decl)[0].to_dict()
    db = sqlite3.connect(":memory:")
    db.executescript(loopschema.sqlite_definition({"tables": [table]}, "items")["create_sql"])
    db.execute('SELECT "group", "order" FROM items')
