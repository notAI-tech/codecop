"""Current application definitions, migration ordering and SQLite validation."""

import sqlite3

from codecop import definitions, loopschema, usageschema
from codecop.discover import discover


def test_live_models_take_priority_over_migration_helpers(tmp_path):
    revisions = tmp_path / "alembic" / "versions"
    revisions.mkdir(parents=True)
    (revisions / "001.py").write_text("""
from alembic import op
import sqlalchemy as sa
class Old(Base):
    __tablename__ = "orders"
    id = sa.Column(sa.Integer, primary_key=True)
    stale = sa.Column(sa.String)
    obsolete = sa.Column(sa.String)
def upgrade():
    op.create_table("orders", sa.Column("id", sa.Integer), sa.Column("stale", sa.String))
    op.create_index("ix_stale", "orders", ["stale"])
    op.create_index("ix_created", "orders", ["created_at"])
""")
    (tmp_path / "models.py").write_text("""
from sqlalchemy.orm import DeclarativeBase, mapped_column
from sqlalchemy import Integer, DateTime
class Base(DeclarativeBase):
    created_at = mapped_column(DateTime)
class Order(Base):
    __tablename__ = "orders"
    id = mapped_column(Integer, primary_key=True)
""")
    inv = discover(tmp_path)
    orders = next(t for t in inv["tables"] if t["name"] == "orders")
    assert orders["defined_at"][0].startswith("models.py:")
    assert {c["name"] for c in orders["columns"]} == {"created_at", "id"}
    assert {i["name"] for i in orders["indexes"] if i["name"]} == {"ix_created"}
    sqlite3.connect(":memory:").executescript(loopschema.sqlite_definition(inv, "orders")["create_sql"])


def test_alembic_chain_beats_partial_migration_mapping(tmp_path):
    path = tmp_path / "migrations"
    path.mkdir()
    (path / "0001.py").write_text("""
import sqlalchemy as sa
from alembic import op
class Partial(Base):
    __tablename__ = "orders"
    id = sa.Column(sa.Integer, primary_key=True)
def upgrade():
    op.create_table("orders", sa.Column("id", sa.Integer), sa.Column("total", sa.Integer))
    op.add_column("orders", sa.Column("city", sa.String))
""")
    table = next(t for t in discover(tmp_path)["tables"] if t["name"] == "orders")
    assert {c["name"] for c in table["columns"]} == {"id", "total", "city"}


def _ddl(path, sql):
    return {"file": path, "line": 1, "engine": "sqlite", "statement": "ddl", "role": "migration", "sql": sql}


def test_sqlite_rebuild_supersedes_stale_columns_and_indexes():
    sites = [
        _ddl("migrations/10.sql", """
          CREATE TABLE tmp(id INTEGER PRIMARY KEY, code TEXT, slug TEXT GENERATED ALWAYS AS (lower(code)), UNIQUE(code));
          INSERT INTO tmp SELECT * FROM orders;
          DROP TABLE orders;
          ALTER TABLE tmp RENAME TO orders;
          CREATE INDEX ix_slug ON orders(slug);
        """),
        _ddl("migrations/2.sql", """
          CREATE TABLE orders (id INTEGER PRIMARY KEY, old TEXT, UNIQUE(old));
          CREATE INDEX ix_old ON orders(old);
          ALTER TABLE orders ADD COLUMN unused TEXT;
        """),
        _ddl("migrations/11.sql", "ALTER TABLE orders ADD COLUMN active INTEGER DEFAULT 1"),
        _ddl("migrations/11.down.sql", "DROP TABLE orders"),
        _ddl("other/1.sql", "ALTER TABLE orders ADD COLUMN unrelated TEXT"),
    ]
    inv = {"call_sites": sites, "tables": [{"name": "orders", "columns": [{"name": "old", "type": "TEXT"}]}]}
    d = loopschema.sqlite_definition(inv, "orders")
    assert d["migration_schema"]
    assert usageschema.complete(d, inv, "sqlite") == d
    assert "INSERT" not in d["create_sql"] and "DROP" not in d["create_sql"]
    db = sqlite3.connect(":memory:")
    db.executescript(d["create_sql"])
    db.execute("INSERT INTO orders(code) VALUES ('NY')")
    assert db.execute("SELECT * FROM orders").fetchall() == [(1, "NY", "ny", 1)]
    assert [i[1] for i in db.execute("pragma index_list(orders)") if i[3] == "c"] == ["ix_slug"]
    candidate = {"baseline_sql": "SELECT old FROM orders"}
    rank, _ = definitions.complete({"engine": "sqlite", "candidates": [candidate], "table_definitions": [d]}, inv)
    assert rank["candidates"][0]["held_back"]["columns"] == ["orders.old"]


def test_sqlite_migrations_follow_table_and_column_renames_without_reviving_old_names():
    inv = {"call_sites": [
        _ddl("migrations/1/up.sql", "CREATE TABLE old(id TEXT PRIMARY KEY, label TEXT) WITHOUT ROWID"),
        _ddl("migrations/2/up.sql", "ALTER TABLE old RENAME TO names; ALTER TABLE names RENAME COLUMN label TO title"),
        _ddl("migrations/2/down.sql", "ALTER TABLE names RENAME TO old"),
    ]}
    assert loopschema.sqlite_definition(inv, "old") is None
    definition = loopschema.sqlite_definition(inv, "names")
    assert "WITHOUT ROWID" in definition["create_sql"]
    db = sqlite3.connect(":memory:")
    db.executescript(definition["create_sql"])
    db.execute("SELECT title FROM names")


def test_sqlite_failed_alter_does_not_invent_current_schema():
    inv = {"call_sites": [_ddl("migrations/1.sql", "CREATE TABLE jobs(id INTEGER); ALTER TABLE jobs RENAME COLUMN gone TO title")]}
    assert loopschema.sqlite_definition(inv, "jobs") is None


def test_sqlite_parameters_and_implicit_rowid_validation():
    def check(sql, suffix=""):
        d = {"name": "jobs", "create_sql": "CREATE TABLE jobs(id INTEGER PRIMARY KEY)" + suffix}
        rank = {"engine": "sqlite", "candidates": [{"baseline_sql": sql}], "table_definitions": [d]}
        return definitions.complete(rank, None)[0]["candidates"][0].get("held_back", {}).get("columns")

    query = "SELECT j.rowid, oid, _rowid_ FROM jobs j WHERE id BETWEEN $1 AND $top"
    assert not check(query)
    assert set(check(query, " WITHOUT ROWID")) == {"jobs.rowid", "jobs.oid", "jobs._rowid_"}
    assert check('SELECT "$1" FROM jobs') == ["jobs.$1"]


def test_sqlite_json_binds_and_numbered_placeholders():
    from codecop import baseline, sqlite_json
    sql = "SELECT json_type(payload,'$.note') FROM events WHERE id=?1"
    inv = {"call_sites": [{"sql": sql, "engine": "sqlite", "tables": ["events"]}]}
    assert sqlite_json.columns(inv, "events") == {"payload": False}
    assert sqlite_json.iterator_parameters("SELECT 'json_each(:ignored)' FROM json_tree(:doc,:path)") == {"doc"}
    sql = "SELECT value FROM json_each(?) WHERE value > ?"
    _, params, why = baseline.typed_sql(sql, [], {}, "sqlite", {**baseline.DEFAULTS, "in_list_size": 3})
    assert not why and params["p1"]["type"] == "TEXT"
    assert sqlite3.connect(":memory:").execute(sql, (params["p1"]["value"], 1)).fetchall() == [(2,), (3,)]


def test_bootstrap_precedes_matching_migrations_in_same_package():
    inv = {"call_sites": [
        _ddl("packages/ledger/src/server/sql/init.sql", """
            CREATE TABLE groups (id INTEGER PRIMARY KEY, label TEXT UNIQUE);
            CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT);
        """),
        _ddl("packages/other/migrations/004.sql", "ALTER TABLE groups ADD COLUMN unrelated TEXT"),
        _ddl("packages/ledger/migrations/015.sql", """
            ALTER TABLE groups ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE items ADD COLUMN position INTEGER;
        """),
        _ddl("packages/ledger/migrations/002.sql", """
            DROP TABLE groups;
            CREATE TABLE groups (id INTEGER PRIMARY KEY, label TEXT);
        """),
    ]}
    db = sqlite3.connect(":memory:")
    for name in ("groups", "items"):
        db.executescript(loopschema.sqlite_definition(inv, name)["create_sql"])
    db.execute("INSERT INTO groups(label) VALUES ('same'), ('same')")
    assert db.execute("SELECT * FROM groups").fetchall() == [(1, "same", 0), (2, "same", 0)]
    db.execute("SELECT position FROM items")


def test_matching_names_alone_do_not_join_independent_migrations_or_ambiguous_bootstraps():
    init = _ddl("app/src/sql/init.sql", "CREATE TABLE jobs(id INTEGER)")
    separate = _ddl("app/migrations/001.sql", "CREATE TABLE jobs(task TEXT); ALTER TABLE jobs ADD COLUMN owner TEXT")
    inv = {"call_sites": [init, separate]}
    near = ["app/src/sql/query.py"]
    assert loopschema.sqlite_definition(inv, "jobs", near)["create_sql"] == "CREATE TABLE jobs(id INTEGER)"
    inv["call_sites"] = [init, _ddl("app/sql/init.sql", "CREATE TABLE jobs(data TEXT)"),
                         _ddl("app/migrations/002.sql", "ALTER TABLE jobs ADD COLUMN owner TEXT")]
    assert loopschema.sqlite_definition(inv, "jobs", near)["create_sql"] == "CREATE TABLE jobs(id INTEGER)"


def test_agent_cannot_restore_model_only_index_missing_from_replayed_migrations():
    create = "CREATE TABLE orders (id INTEGER PRIMARY KEY, owner TEXT)"
    index = "CREATE INDEX by_owner ON orders(owner)"
    schema = {"name": "orders", "indexes": [{"name": "by_owner", "columns": ["owner"]}]}
    ddl = _ddl("migrations/0001.sql", create)
    rank = {"engine": "sqlite", "table_definitions": [{"name": "orders", "create_sql": create + "; " + index}]}

    def reconcile(*sites):
        doc, report = definitions.complete(rank, {"tables": [schema], "call_sites": list(sites)})
        return doc["table_definitions"][0], report

    result, report = reconcile(ddl)
    assert result["create_sql"] == create
    assert "by_owner" in report["notes"][0] and "Verify deployed" in result["basis"]
    assert "by_owner" in rank["table_definitions"][0]["create_sql"]
    for sources in ((), (ddl, _ddl("migrations/0002.sql", index)),
                    (ddl, _ddl("other/migrations/0001.sql", create)),
                    (ddl, _ddl("migrations/0002.sql", "ALTER TABLE orders ADD COLUMN time INT")),
                    (ddl, {**_ddl("startup.py", index), "role": "app"})):
        assert reconcile(*sources) == (rank["table_definitions"][0], {})
    # Same key under an older deployed name must still serve the query.
    renamed, _ = reconcile(ddl, _ddl("migrations/0002.sql", "CREATE INDEX old_name ON orders(owner)"))
    db = sqlite3.connect(":memory:")
    db.executescript(renamed["create_sql"])
    assert [row[1] for row in db.execute("pragma index_list(orders)")] == ["old_name"]
    assert "old_name" in db.execute("EXPLAIN QUERY PLAN SELECT id FROM orders WHERE owner='a'").fetchone()[3]
    rank["table_definitions"][0]["source"] = "real catalog"
    assert reconcile(ddl) == (rank["table_definitions"][0], {})
