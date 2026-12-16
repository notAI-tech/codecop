"""Only source-backed, correlated branches may complete a Python SQL template."""
from pathlib import Path

from codecop.discover import discover


def sql(root: Path, source: str, **others):
    (root / "app.py").write_text(source)
    for name, text in others.items():
        (root / name).write_text(text)
    return {s["sql"] for s in discover(root)["call_sites"] if s["file"] == "app.py" and s["sink"] == "conn.execute"}


def test_inherited_names_keep_receiver_identity_and_respect_overrides(tmp_path):
    app = '''
import sqlite3
class Reader:
    def read(self, conn):
        conn.execute(f"SELECT {self.column} FROM {self.table}")
'''
    models = '''
from app import Reader
class Current(Reader):
    column = "amount"
    table = "invoices"
    def read(self, conn):
        return super().read(conn)
class Prior(Reader):
    column = "price"
    table = "old_invoices"
class Replaced(Reader):
    column = "replaced"
    table = "unrelated"
    def read(self, conn):
        return []
class Variable(Reader):
    column = "variable"
    table = "default_table"
    def __init__(self, name):
        self.table = name
'''
    kwargs = {"models.py": models, "test_readers.py": '''
from app import Reader
class TestReader(Reader):
    column = "fake"
    table = "test_data"
'''}
    assert sql(tmp_path, app, **kwargs) == {
        "SELECT amount FROM invoices", "SELECT price FROM old_invoices", "SELECT variable FROM «self.table»"}
    kwargs["models.py"] = models.replace("old_invoices", "archives")
    assert "SELECT price FROM archives" in sql(tmp_path, app, **kwargs)


def test_typed_dispatch_and_parallel_aliases_never_cross_products(tmp_path):
    assert sql(tmp_path, '''
import sqlite3
class Model: pass
class Project(Model):
    table = "projects"
class Task(Model):
    table = "tasks"
class Job:
    def update(self, conn, model: type[Model]):
        name, old = self.name, self.old
        table = model.table
        conn.execute(f"UPDATE {table} SET {name} = {old}")
class Rename(Job):
    name = "description"
    old = "title"
class Cost(Job):
    name = "price"
    old = "cost"
class Schedule:
    jobs = ((Rename, (Project,)), (Cost, (Task,)))
''') == {"UPDATE projects SET description = title", "UPDATE tasks SET price = cost"}


def test_unknown_receivers_ambiguous_class_and_limit_stay_dynamic(tmp_path):
    app = '''
import sqlite3
class Reader:
    def read(self, conn, unknown):
        conn.execute(f"SELECT {unknown.field} FROM {self.source}")
class One(Reader):
    source = "one"
class Two(Reader):
    source = "two"
'''
    expected = {"SELECT «unknown.field» FROM «self.source»"}
    assert sql(tmp_path, app, **{"dup.py": "class Reader: pass"}) == expected
    (tmp_path / "dup.py").unlink()
    result = discover(tmp_path, settings={"max_variants": 1})
    assert {s["sql"] for s in result["call_sites"]} == expected


def test_tuple_registry_in_helper_fills_ddl(tmp_path):
    (tmp_path / "app.py").write_text('''
import sqlite3
class Catalog:
    def setup(self, conn):
        for record in self.entries:
            self._prepare(record.table, conn)
    def _prepare(self, name, conn):
        conn.execute(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
class A:
    table = "orders"
class B:
    table = "receipts"
class Shop(Catalog):
    entries = (A, B)
''')
    tables = {t["name"] for t in discover(tmp_path)["tables"] if t["name_basis"] == "constant"}
    assert tables == {"orders", "receipts"}


def test_literal_join_and_correlated_optional_fragments(tmp_path):
    got = sql(tmp_path, '''
import sqlite3
def load(conn, active, paid):
    filters = ["id > 0"]
    if active:
        filters.append("visible = 1")
        filters.append("deleted = 0")
    if paid:
        filters.append("paid = 1")
    query = "SELECT * FROM users WHERE {}".format(" AND ".join(filters))
    conn.execute(query)
    conn.execute(f"SELECT {', '.join(['id', 'price'])} FROM sales")
    conn.execute(" ".join(["SELECT *", "FROM tasks"]))
''')
    assert got == {"SELECT id, price FROM sales", "SELECT * FROM tasks"} | {
        "SELECT * FROM users WHERE id > 0" + a + b
        for a in ("", " AND visible = 1 AND deleted = 0") for b in ("", " AND paid = 1")
    }


def test_join_ignores_escaped_mutated_or_non_literal_lists(tmp_path):
    got = sql(tmp_path, '''
import sqlite3
def load(conn, name):
    cols = ["id"]
    change(cols)
    conn.execute(f"SELECT {', '.join(cols)} FROM events")
    terms = ["valid"]
    terms.append(name)
    conn.execute("SELECT * FROM logs WHERE {}".format(" OR ".join(terms)))
''')
    assert len(got) == 2 and all("«" in s for s in got)


def test_helper_argument_pairs_and_unknown_callers(tmp_path):
    source = '''
import sqlite3
def _fetch(conn, table, label):
    conn.execute(f"SELECT {label} FROM {table}")
def run(conn):
    _fetch(conn, "vendors", "title")
    _fetch(conn, "workers", label="name")
'''
    assert sql(tmp_path, source) == {"SELECT name FROM workers", "SELECT title FROM vendors"}
    assert sql(tmp_path, source + "    _fetch(conn, request.table, request.column)\n") == {
        "SELECT «label» FROM «table»"}


def test_percent_interpolation_preserves_bind_markers(tmp_path):
    got = sql(tmp_path, '''
import sqlite3
COLUMNS = ("price", "count")
def read(conn, values):
    conn.execute("SELECT * FROM %s WHERE id=%%s AND name IN (%s)" %
                 ("products", ", ".join(["%s"] * len(COLUMNS))))
    conn.execute("SELECT name FROM users WHERE id IN (%s)" % ", ".join(["%s"] * len(values)))
    helper("SELECT id FROM accounts WHERE kind = %%s AND region %s" % dialect.region_filter())
''')
    assert "SELECT * FROM products WHERE id=%s AND name IN (%s, %s)" in got
    from codecop.baseline import DEFAULTS
    expected = ", ".join(["%s"] * DEFAULTS["in_list_size"])
    assert f"SELECT name FROM users WHERE id IN ({expected})" in got
    results = discover(tmp_path)["call_sites"]
    assert any(s["sql"] == "SELECT id FROM accounts WHERE kind = %s AND region «dialect.region_filter()»" for s in results)


def test_placeholder_generators_use_configured_cardinality_and_execution_site(tmp_path):
    (tmp_path / "app.py").write_text('''
from sqlalchemy.sql import text
def read(conn, items):
    binds = ",".join(f"(:value{i})" for i, _ in enumerate(items))
    stmt = (text(f"WITH chosen(k) AS (VALUES {binds}) SELECT k FROM chosen")
            .bindparams(**params).columns(column))
    conn.execute(stmt)
    conn.execute("SELECT id FROM users WHERE id IN ({})".format(", ".join("?" for _ in items)))
''')
    for size in (2, 4):
        sites = discover(tmp_path, settings={"in_list_size": size})["call_sites"]
        assert len(sites) == 2 and all(s["sink"] == "conn.execute" for s in sites)
        assert all(s["built"]["representative_bind_count"] == size for s in sites)
        assert all(s["resolution"] == "template" for s in sites)
        assert sites[0]["sql"].count(":value") == size
        assert sites[1]["sql"].count("?") == size


def test_generator_keeps_runtime_expressions_and_identifiers_unresolved(tmp_path):
    got = sql(tmp_path, '''
import sqlite3
def read(conn, cols):
    names = ", ".join(f"c{i}" for i, _ in enumerate(cols))
    conn.execute(f"SELECT {names} FROM users")
    values = ",".join(f"(:v{v})" for i, v in enumerate(cols))
    conn.execute(f"WITH t(k) AS (VALUES {values}) SELECT k FROM t")
    filters = ",".join("?" for _ in cols if enabled)
    conn.execute(f"SELECT id FROM users WHERE id IN ({filters})")
''')
    assert len(got) == 3 and all("«" in s for s in got)
