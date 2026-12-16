"""Statement text and table definitions: fragments from Go methods, quoted schema-qualified DDL, exported
TypeScript table-name constants, ClickHouse DDL inside YAML."""

from pathlib import Path

from codecop.discover import discover

GO_MOD = "module example.com/app\n\ngo 1.22\n\nrequire github.com/jackc/pgx/v5 v5.5.0\n"


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def test_quoted_schema_qualified_ddl_and_renames_across_migration_folders(tmp_path: Path):
    _write(tmp_path, "db/drizzle/0001_init/migration.sql",
           'CREATE TABLE "app"."api_keys" (\n  "id" text PRIMARY KEY,\n  "org_id" text NOT NULL\n);\n'
           'CREATE TABLE "app"."old_orders" ("id" text PRIMARY KEY, "kind" text);\n'
           'CREATE INDEX "api_keys_org_idx" ON "app"."api_keys" USING btree ("org_id");\n')
    _write(tmp_path, "db/drizzle/0002_more/migration.sql",
           'ALTER TABLE "app"."api_keys" ADD COLUMN "name" text;\n'
           'ALTER TABLE "app"."old_orders" RENAME TO "orders";\n')
    inv = discover(tmp_path)
    tables = {t["name"]: t for t in inv["tables"]}
    assert "app.api_keys" in tables and "app.orders" in tables, sorted(tables)
    assert not any(n.startswith("?") for n in tables)
    keys = tables["app.api_keys"]
    assert [c["name"] for c in keys["columns"]] == ["id", "org_id", "name"]
    assert any(ix.get("columns") == ["org_id"] for ix in keys.get("indexes") or [])
    assert tables["app.orders"]["renamed_from"] == ["app.old_orders"]


def test_engine_evidence_skips_agent_tooling_and_env_files_are_not_read(tmp_path: Path, monkeypatch):
    _write(tmp_path, "go.mod", "module example.com/app\n\ngo 1.22\n\nrequire github.com/jackc/pgx/v5 v5.5.0\n")
    _write(tmp_path, ".agents/skills/chdb/scripts/check.py", "import chdb\n")
    _write(tmp_path, "tools/skills/report/SKILL.md", "# report\n")
    _write(tmp_path, "tools/skills/report/run.py", "import clickhouse_connect\n")
    _write(tmp_path, "sdk/instrumentation/mysql/__init__.py", "import pymysql\n")
    _write(tmp_path, ".env", "IMAGE=postgres:15\n")
    _write(tmp_path, ".env.local", "IMAGE=postgres:15\n")
    _write(tmp_path, "deploy/app.env", "IMAGE=postgres:15\n")
    _write(tmp_path, ".env.example", "image: postgres:16\n")
    import codecop.discover as disc
    read = []
    real = disc.read_text

    def spy(path, *a, **k):
        read.append(Path(path).name)
        return real(path, *a, **k)
    monkeypatch.setattr(disc, "read_text", spy)
    inv = discover(tmp_path)
    assert set(inv["engine_evidence"]) == {"postgres"}, inv["engine_evidence"]
    assert ".env" not in read and ".env.local" not in read and "app.env" not in read
    assert [v["source"] for v in inv["version_evidence"]] == [".env.example:1"]




def test_key_column_is_distinct_from_a_mysql_secondary_index():
    from codecop.discover.schema import find_tables

    a, b, c = find_tables("schema.sql", """
        CREATE TABLE usage (key TEXT NOT NULL PRIMARY KEY, total BIGINT);
        CREATE TABLE attrs (key VARCHAR(64) UNIQUE, value TEXT);
        CREATE TABLE counters (id BIGINT, total INT, KEY totals (total), KEY more USING BTREE (id, total));
    """)
    assert a.primary_key == "key" and a.columns[0] == {"name": "key", "type": "TEXT"}
    assert b.columns[0] == {"name": "key", "type": "VARCHAR(64)"}
    assert b.indexes[0]["columns"] == ["key"]
    assert [col["name"] for col in c.columns] == ["id", "total"]


def test_local_driver_takes_priority_over_shared_base_import(tmp_path):
    _write(tmp_path, "store/base.py", "import sqlite3\nclass Base: pass\n")
    for i, driver in enumerate(("import pymysql as db", "from mysql.connector import connect",
                                "import MySQLdb", "import aiomysql")):
        _write(tmp_path, f"store/impl{i}.py", f"""from .base import Base
class Remote(Base):
    def open(self):
        {driver}
    def read(self, cur):
        cur.execute("SELECT name FROM records")
""")
    _write(tmp_path, "store/local.py", """from .base import Base
from helpers import pymysql
import logging as aiomysql
def read(cur):
    cur.execute("SELECT name FROM records")
""")
    sites = discover(tmp_path)["call_sites"]
    actual = {s["file"]: s["engine"] for s in sites}
    assert actual == {**{f"store/impl{i}.py": "mysql" for i in range(4)}, "store/local.py": "sqlite"}


def test_local_driver_does_not_spill_into_sibling_functions(tmp_path):
    _write(tmp_path, "app/store.py", "import sqlite3\ndef local(): return sqlite3.connect('db')\n")
    _write(tmp_path, "app/read.py", """from .store import local
def load():
    return local().execute("SELECT id FROM records")
def remote():
    import pymysql
    return pymysql.connect().cursor().execute("SELECT id FROM archive")
""")
    assert {s["symbol"]: s["engine"] for s in discover(tmp_path)["call_sites"]} == {"load": "sqlite", "remote": "mysql"}
