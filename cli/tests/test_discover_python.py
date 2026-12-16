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


def test_helper_function_return_value(tmp_path):
    inv = run(tmp_path, {"h.py": '''
def _bounds_query():
    return "SELECT min(ts), max(ts) FROM source_events"

def bounds(ch_client):
    return ch_client.query(_bounds_query())
'''})
    (s,) = sites(inv, symbol="bounds")
    assert s["tables"] == ["source_events"] and s["resolution"] == "template"



def test_finite_table_loop_including_slice_and_closure(tmp_path):
    inv = run(tmp_path, {"app.py": '''
import sqlite3

def refresh(conn):
    names = ("customers", "orders", "items")
    for table in names[:-1]:
        rows = (r for r in conn.execute(f"SELECT {table}.id FROM {table}"))
    def clear():
        for name in names:
            statement = f"DELETE FROM {name} WHERE shop_id = ?"
            conn.execute(statement, [42])
    for name in ["logs", "messages"]:
        conn.execute(f"SELECT id FROM {name}")
'''})
    assert {s["sql"] for s in sites(inv, symbol="refresh")} == {
        "SELECT customers.id FROM customers", "SELECT orders.id FROM orders",
        "SELECT id FROM logs", "SELECT id FROM messages",
    }
    assert {s["sql"] for s in sites(inv, symbol="refresh.clear")} == {
        f"DELETE FROM {table} WHERE shop_id = ?" for table in ("customers", "orders", "items")
    }


def test_loop_variants_reject_unbounded_shadowed_and_mutable_names(tmp_path):
    src = '''
import sqlite3

def scan(conn, other):
    mutable = ["one", "two"]
    mutable.append(other)
    for table in mutable:
        conn.execute(f"SELECT a FROM {table}")
    for table in ("one", other):
        conn.execute(f"SELECT b FROM {table}")
    for table in ("one", "two"):
        table = other
        conn.execute(f"SELECT c FROM {table}")
    names = ("one", "two")
    def inner(names):
        for table in names:
            conn.execute(f"SELECT d FROM {table}")
    for table in ("one", "two"):
        conn.execute(f"SELECT e FROM {table!r}")
    for table in __MANY__:
        conn.execute(f"SELECT f FROM {table}")
'''
    inv = run(tmp_path, {"app.py": src.replace("__MANY__", repr(tuple(f"t{i}" for i in range(15))))})
    got = sites(inv, sink="conn.execute")
    assert len(got) == 6
    assert all("«" in s["sql"] for s in got)


def test_format_and_class_table_literals_stay_local_to_the_class(tmp_path):
    inv = run(tmp_path, {"store.py": '''
import sqlite3
import textwrap
DDL = textwrap.dedent("""
    CREATE TABLE "{}"(id INTEGER PRIMARY KEY)
""").strip()

class Live:
    _table = "orders"
    def read(self, conn, filters):
        conn.execute(DDL.format(self._table))
        sql = f"SELECT id FROM {self._table}"
        if filters:
            sql += " WHERE {}".format(filters)
        conn.execute(sql)

class Archive:
    _table = "history"
    def read(self, conn):
        conn.execute("SELECT {0} FROM {table}".format("id", table=self._table))

class Other:
    _table = "default_table"
    def __init__(self, table):
        self._table = table
    def read(self, conn):
        conn.execute("SELECT id FROM {}".format(self._table))
'''})
    assert {s["sql"].strip() for s in sites(inv, symbol="Live.read")} == {
        'CREATE TABLE "orders"(id INTEGER PRIMARY KEY)', "SELECT id FROM orders", "SELECT id FROM orders WHERE «arg»"
    }
    assert [s["sql"] for s in sites(inv, symbol="Archive.read")] == ["SELECT id FROM history"]
    assert [s["sql"] for s in sites(inv, symbol="Other.read")] == ["SELECT id FROM «arg»"]


def test_format_never_evaluates_conversion_accessors_or_dynamic_inputs(tmp_path):
    inv = run(tmp_path, {"app.py": '''
import sqlite3

def read(conn, choices):
    conn.execute("SELECT '{{}}', {0!r} FROM {1.name}".format("name", choices))
    conn.execute("SELECT id FROM {}".format(*choices))
    conn.execute("SELECT id FROM {:>10}".format("items"))
'''})
    assert [s["sql"] for s in sites(inv, symbol="read")] == [
        "SELECT '{}', «0» FROM «1.name»", "SELECT id FROM «arg»", "SELECT id FROM «arg»"
    ]


def test_inferred_wrapper_does_not_turn_unrelated_parameters_into_sql(tmp_path):
    inv = run(tmp_path, {"store.py": """
import sqlite3
class Store:
    def get(self, sql):
        return self.conn.execute(sql)
    def find(self, statement):
        return self.get(statement)
""", "client.py": """
import requests
def fetch(url, mapping, key, db, sql, query):
    requests.get(url)
    requests.get(query)
    mapping.get(key)
    dict().get(key)
    db.get(sql)
    db.get('SELECT id FROM invoices')
    by_query = {}
    by_query.get(query)
    client = requests.Session()
    client.get(query)
"""})
    assert [s["line"] for s in sites(inv, file="client.py")] == [8, 9]
    assert sites(inv, file="store.py", line=7)


def test_mutually_exclusive_reassignments_use_the_incoming_value(tmp_path):
    inv = run(tmp_path, {"branch.py": """
import sqlite3
def find(conn, where, joined):
    if not where:
        where = 'SELECT * FROM books'
    elif joined:
        where = 'SELECT * FROM books JOIN authors USING(id) WHERE ' + where
    else:
        where = 'SELECT * FROM books WHERE ' + where
    conn.execute(where)
"""})
    assert {s["sql"] for s in sites(inv, line=10)} == {
        "SELECT * FROM books", "SELECT * FROM books JOIN authors USING(id) WHERE «where»",
        "SELECT * FROM books WHERE «where»"}
