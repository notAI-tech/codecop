"""Core tables and predicate helpers, resolved from source without importing the project."""

from codecop.discover import discover


def _read(path, **files):
    for name, source in files.items():
        (path / (name + ".py")).write_text(source)
    return discover(path)


def _queries(inv):
    return [s["sql"] for s in inv["call_sites"] if s.get("orm")]


def test_core_factory_across_modules(tmp_path):
    inv = _read(tmp_path, fields="""
from sqlalchemy import Column, Integer, String

def fields():
    keys = [Column("id", Integer(), primary_key=True)]
    result: list = keys + [Column("subject", String)]
    assert len(result) == 2
    return result
""", storage="""
from sqlalchemy import Table, MetaData, Index
from fields import fields

def store():
    records = Table("letters", MetaData(), *fields())
    Index("by_subject", records.c.subject)
    return engine, records

def get():
    return store()
""", api="""
from storage import get

def read(conn, value):
    engine, records = get()
    return conn.execute(records.select().where(records.c.subject == value))
""")
    assert _queries(inv) == ["SELECT letters.id, letters.subject FROM letters WHERE letters.subject = «value»"]
    table = next(t for t in inv["tables"] if t["name"] == "letters")
    assert table["primary_key"] == "id"
    assert any(i["name"] == "by_subject" and i["columns"] == ["subject"] for i in table["indexes"])


def test_local_tables_do_not_leak_between_functions(tmp_path):
    inv = _read(tmp_path, storage="""
import sqlalchemy as sa

def one(conn):
    rows = sa.Table("books", sa.MetaData(), sa.Column("title", sa.String))
    conn.execute(rows.select())

def two(conn):
    rows = sa.Table("stores", sa.MetaData(), sa.Column("city", sa.String))
    conn.execute(rows.delete().where(rows.c.city == 'York'))

def unrelated(conn, rows):
    conn.execute(rows.select())
""")
    assert _queries(inv) == ["SELECT books.title FROM books", "DELETE FROM stores WHERE stores.city = 'York'"]


def test_ambiguous_factory_and_mutating_column_builders_stay_unresolved(tmp_path):
    inv = _read(tmp_path, storage="""
from sqlalchemy import Column, Table, MetaData, String

def columns():
    result = [Column("first", String)]
    result.clear()
    return result

def get(choice):
    if choice:
        return engine, Table("labels", MetaData(), *columns())
    return engine, Table("tags", MetaData(), Column("name", String))

def read(conn, choice):
    engine, rows = get(choice)
    conn.execute(rows.select())
""")
    assert not _queries(inv)
    assert not any(t["columns"] for t in inv["tables"] if t["name"] == "labels")


def test_callback_alternatives_keep_opaque_calls_visible(tmp_path):
    inv = _read(tmp_path, service="""
from sqlalchemy import Table, Column, String, MetaData

contacts = Table("contacts", MetaData(), Column("address", String))

def fetch(conn, predicate):
    return conn.execute(contacts.select().where(predicate(row=contacts)))

def main(conn, user_predicate):
    fetch(conn, lambda row: row.c.address == "home")
    fetch(conn, predicate=lambda row: row.c.address.contains("road_1", autoescape=True))
    fetch(conn, user_predicate)
""")
    sql = _queries(inv)
    assert len(sql) == 3
    assert any("contacts.address = 'home'" in q for q in sql)
    assert any("contacts.address LIKE '%' || 'road/_1' || '%' ESCAPE '/'" in q for q in sql)
    assert any("«predicate(row=contacts)»" in q for q in sql)


def test_only_executed_compilations_emit_sql(tmp_path):
    inv = _read(tmp_path, service="""
from sqlalchemy import Table, Column, Integer, MetaData, between, func, String

rows = Table("events", MetaData(), Column("code", Integer))

def run(conn):
    debug = str(rows.delete().compile())
    print(debug)
    statement = rows.select().where(between(func.cast(rows.c.code, String).op("||")("!"), "1", "2"))
    sql = str(statement.compile())
    conn.exec_driver_sql(sql)
""")
    assert _queries(inv) == ["SELECT events.code FROM events WHERE (CAST(events.code AS VARCHAR) || '!') BETWEEN '1' AND '2'"]


def test_compiled_insert_uses_known_columns_only(tmp_path):
    inv = _read(tmp_path, storage="""
import sqlalchemy as sa
items = sa.Table("items", sa.MetaData(), sa.Column("sku", sa.String), sa.Column("qty", sa.Integer))
logs = sa.Table("logs", sa.MetaData(), sa.Column("message", sa.String), *more())

def write(conn, batch):
    stmt = items.insert()
    conn.exec_driver_sql(str(stmt.compile()), batch)
    conn.exec_driver_sql(str(logs.insert().compile()), batch)
""")
    assert _queries(inv) == [
        "INSERT INTO items (sku, qty) VALUES («sku», «qty»)",
    ]


def test_alias_points_to_declaration_not_local_spelling(tmp_path):
    inv = _read(tmp_path, schema="""
from sqlalchemy import Table as Relation, Column, MetaData, Integer

events = Relation("events", MetaData(), Column("id", Integer))
history = Relation("history", MetaData(), Column("revision", Integer))
""", api="""
from schema import events as history

def retrieve(conn):
    return conn.execute(history.select())
""")
    assert _queries(inv) == ["SELECT events.id FROM events"]


def test_package_self_reexports_and_qualified_core_join(tmp_path):
    pkg = tmp_path / "service"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from . import models")
    (pkg / "models.py").write_text("""
from sqlalchemy import Column, Integer, ForeignKey, Table, MetaData
class Account:
    __tablename__ = "accounts"
    id = Column(Integer, primary_key=True)

notes = Table("notes", MetaData(), Column("owner", Integer, ForeignKey("accounts.id")))
""")
    (pkg / "views.py").write_text("""
from . import models

def show(session):
    account = models.Account()
    session.add(account)
    return session.query(models.Account).join(models.notes).all()
""")
    sql = _queries(discover(tmp_path))
    assert any(q.startswith("INSERT INTO accounts") for q in sql)
    assert any("JOIN notes ON notes.owner = accounts.id" in q for q in sql)


def test_custom_column_factories_with_default_key(tmp_path):
    inv = _read(tmp_path, fields="""
from sqlalchemy import Column, ForeignKey, Integer

def fk(name, target="id", **options):
    return Column(ForeignKey("{0}.{1}".format(name, target)), **options)

def alias_fk(name):
    return Column(Integer, ForeignKey(f"{name}.id"))
""", api="""
from sqlalchemy import Column, Integer
from fields import fk, alias_fk
class Team:
    __tablename__ = "teams"
    id = Column(Integer, primary_key=True)

class Player:
    __tablename__ = "players"
    team = fk("teams", index=True)
    peer = alias_fk("players")

def show(session):
    return session.query(Player).join(Team).all()
""")
    assert _queries(inv) == ["SELECT players.team, players.peer FROM players JOIN teams ON players.team = teams.id"]
    players = next(t for t in inv["tables"] if t["name"] == "players")
    assert any(i["columns"] == ["team"] for i in players["indexes"])
    assert {"name": "team", "type": "Integer"} in players["columns"]
