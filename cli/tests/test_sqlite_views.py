from codecop import baseline, definitions, sqlite_views
from codecop.discover import discover
from codecop.engines.sqlite import SqliteSandbox
from codecop.loopbench import member_text


def test_view_dependencies_execute_original_query(tmp_path):
    (tmp_path / "schema.sql").write_text("""
    CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT);
    CREATE TABLE selected (id INTEGER PRIMARY KEY);
    CREATE VIEW titles (number, label) AS
      WITH chosen AS (SELECT id FROM selected)
      SELECT books.id, title || ';' FROM books JOIN chosen USING(id);
    create view visible as SELECT label FROM titles WHERE number > 0;
    """)
    (tmp_path / "read.py").write_text('import sqlite3\ndef show(db):\n    return db.execute("SELECT label FROM visible")')
    inv = discover(tmp_path, default_engine="sqlite", kinds=[])
    rank, _, doc = baseline.extend(None, None, inv, "sqlite")
    completed, report = definitions.complete(rank, inv)
    assert not report.get("held_back")
    c = next(c for c in completed["candidates"] if c["baseline_sql"] == "SELECT label FROM visible")
    assert set(c["tables"]) == {"books", "selected"}
    assert any(s.get("views") == ["titles", "visible"] for s in doc["statements"])
    with SqliteSandbox() as db:
        for d in completed["table_definitions"]:
            db.create_table(d)
        db.execute("INSERT INTO books VALUES (1, 'yes'), (2, 'no')")
        db.execute("INSERT INTO selected VALUES (1)")
        assert db.rows(c["baseline_sql"]) == [{"label": "yes;"}]


def test_migration_order_and_incomplete_views():
    changes = sqlite_views.events("10.sql", "DROP VIEW IF EXISTS v;")
    changes += sqlite_views.events("9.sql", "CREATE VIEW v AS SELECT * FROM old;")
    assert sqlite_views.latest([], changes)[0].get("dropped")
    changes += sqlite_views.events("11.sql", "CREATE VIEW v AS SELECT * FROM new;")
    assert sqlite_views.ViewGraph(sqlite_views.latest([], changes), {}, set()).resolve(["v"]) == (["new"], ["v"])
    views = sqlite_views.events("a.sql", """
        CREATE VIEW a AS SELECT * FROM b;
        CREATE VIEW b AS SELECT * FROM a;
        CREATE VIEW c AS SELECT name FROM external.data;
        CREATE VIEW broken AS SELECT * FROM;
    """)
    graph = sqlite_views.ViewGraph(views, {}, set())
    for name in ("a", "b", "c", "broken"):
        assert graph.resolve([name]) is None


def test_ranked_view_reused_without_changing_baseline():
    definition = {"name": "books", "create_sql": "CREATE TABLE books(id INTEGER); CREATE VIEW v AS SELECT id FROM books;",
                  "inferred": True, "basis": "builder"}
    inv = {"call_sites": [{"id": "r", "sql": "SELECT id FROM v", "tables": ["v"], "statement": "select",
                           "parse_ok": True, "resolution": "literal", "engine": "sqlite", "file": "api.py", "line": 5}],
           "views": [{"name": "v", "dropped": True}]}
    rank, _, doc = baseline.extend({"engine": "sqlite", "table_definitions": [definition]}, None, inv, "sqlite")
    assert rank["table_definitions"] == [definition]
    assert rank["candidates"][0]["tables"] == ["books"]
    assert rank["candidates"][0]["baseline_sql"] == "SELECT id FROM v"
    assert doc["statements"][0]["views"] == ["v"]
    assert not definitions.complete(rank, inv)[1].get("held_back")


def test_orm_concat_binds_only_a_value():
    s = {"resolution": "orm", "sql": "SELECT name FROM books WHERE name LIKE '%' || «term» || '%'"}
    assert member_text(s, "sqlite")[0] == "SELECT name FROM books WHERE name LIKE '%' || $1 || '%'"
    assert member_text({**s, "resolution": "template"}, "sqlite")[0] is None
    assert member_text({**s, "sql": "SELECT 'abc' || «columns» FROM books"}, "sqlite")[0] is None


def test_arithmetic_orm_range_uses_numbers_and_preserves_sign():
    site = {"resolution": "orm", "sql": "SELECT id FROM tasks WHERE (score - «target») BETWEEN «-below» AND «above»"}
    cfg = baseline.settings_of(None)
    sql, notes, why = baseline.text_of(site, "sqlite", cfg)
    assert not why and "integer" in notes[-1]
    typed, params, why = baseline.typed_sql(sql, ["tasks"], {}, "sqlite", cfg)
    assert " BETWEEN -{" in typed
    assert [v["type"] for v in params.values()] == ["INTEGER"] * 3
    for raw in ("SELECT «column» FROM tasks", "SELECT * FROM «name»", "SELECT * FROM tasks WHERE «condition»"):
        assert baseline.text_of({**site, "sql": raw}, "sqlite", cfg)[0] is None


def test_orm_fields_are_quoted_only_for_known_columns():
    sql = """SELECT tasks.order, 'tasks.order', t.order, tasks."order" FROM tasks ORDER BY tasks.order"""
    assert baseline._quote_orm_fields(sql, ["tasks"], {"tasks": {"order": "INTEGER"}}) == (
        """SELECT tasks."order", 'tasks.order', t.order, tasks."order" FROM tasks ORDER BY tasks."order" """.strip()
    )


def test_session_string_keys_are_not_orm_lookups():
    from codecop.discover.probes import PROBES, _not_a_statement
    pattern = next(p["rx"] for p in PROBES if p["lib"] == "sqlalchemy")
    for sql, excluded in [("session.get(User, 2)", False), ("http.session.get('/user')", True),
                          ("flask_session.get('key', '')", True)]:
        assert _not_a_statement("sqlalchemy", pattern.search(sql), sql, set()) == excluded


def test_rollback_sections_and_conflicting_schemas():
    changes = sqlite_views.events("9.sql", """
    -- +goose Up
    CREATE VIEW v AS SELECT * FROM current_items;
    -- +goose Down
    DROP VIEW v;""")
    assert len(changes) == 1
    changes += sqlite_views.events("10.sql", "CREATE VIEW IF NOT EXISTS v AS SELECT * FROM other;")
    assert sqlite_views.latest([], changes)[0] == changes[0]
    changes += sqlite_views.events("unrelated/11.sql", "CREATE VIEW v AS SELECT * FROM unrelated;")
    assert not sqlite_views.latest([], changes)[0].get("create_sql")


def test_merging_ranked_definitions_preserves_unambiguous_views():
    from codecop.rank import merge_definitions
    ddl = "CREATE TABLE items(id INTEGER);"
    view = "CREATE VIEW v AS SELECT id FROM items;"
    parts = [{"name": "items", "create_sql": ddl + body, "inferred": bool(body)}
             for body in ("", view, view)]
    merged, = merge_definitions(parts, "sqlite")
    assert merged["create_sql"].count("CREATE VIEW v") == 1
    conflicting = {"name": "items", "create_sql": ddl + view.replace("id FROM", "id+1 FROM"), "inferred": True}
    merged, = merge_definitions(parts + [conflicting], "sqlite")
    assert "CREATE VIEW" not in merged["create_sql"]
