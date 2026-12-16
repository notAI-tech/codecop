"""Match the cardinality and binding semantics of representative SQL lists."""
from codecop import baseline, datagen
from codecop.discover import discover
from codecop.engines.sqlite import SqliteSandbox


def _read(root, source, size=4):
    root.joinpath("app.py").write_text("import sqlite3\n" + source)
    root.joinpath("schema.sql").write_text("CREATE TABLE files (id INTEGER PRIMARY KEY, Slug TEXT UNIQUE, title TEXT);")
    cfg = {"in_list_size": size}
    inv = discover(root, settings=cfg)
    return baseline.extend(None, None, inv, "sqlite", settings=cfg)


def test_joined_scalar_values_need_a_numeric_column_and_the_whole_list(tmp_path):
    rank, _, doc = _read(tmp_path, '''
def read(conn, ids, row):
    conn.execute("SELECT id FROM files WHERE id IN ({})".format(", ".join(map(str, ids))))
    conn.execute(f"SELECT id FROM files WHERE id IN ({','.join(str(v) for v in row['ids'])})")
    conn.execute("SELECT id FROM files WHERE Slug IN ({})".format(",".join(map(str, ids))))
    conn.execute("SELECT id FROM files WHERE missing IN ({})".format(",".join(map(str, ids))))
    conn.execute("SELECT id FROM files WHERE id IN ({}, 0)".format(",".join(map(str, ids))))
    conn.execute("SELECT id FROM files WHERE id IN ({})".format(",".join(map(format_id, ids))))
def shadow(conn, ids, str):
    conn.execute("SELECT title FROM files WHERE id IN ({})".format(",".join(map(str, ids))))
''')
    c, = rank["candidates"]
    assert c["same_sql_sites"] == 2
    assert c["baseline_sql"] == "SELECT id FROM files WHERE id IN (1, 2, 3, 4)"
    assert not c["params"] and "synthetic integer literals" in c["assumptions"][0]
    assert sum(len(s["site_ids"]) for s in doc["statements"] if s["state"] == "not_measured") == 5


def test_generated_scalar_binds_materialize_separate_matching_rows(tmp_path):
    rank, profile, _ = _read(tmp_path, '''
def read(conn, keys, obj):
    slots = ",".join(["?"] * len(keys))
    conn.execute(f"SELECT Slug FROM files WHERE Slug IN ({slots})", keys)
    conn.execute("SELECT id FROM files WHERE id IN ({})".format(",".join("?" * len(obj.ids))), obj.ids)
    conn.execute("SELECT title FROM files WHERE lower(title) LIKE (?) AND id IN (?, ?)", args)
''')
    table, = profile["tables"]
    assert len(rank["candidates"]) == 3
    with SqliteSandbox() as db:
        db.create_table(rank["table_definitions"][0])
        db.load("files", db.insert_statements("files", 1000, table["columns"], db.column_types("files"),
                                              fixtures=table["fixtures"], placed=datagen.place_fixtures([table])))
        for c in rank["candidates"]:
            rows = db.rows(c["baseline_sql"], c["params"])
            if "LIKE" in c["baseline_sql"]:
                assert rows
            else:
                assert len(rows) == len(set(c["params"].values())) == 4


def test_sqlite_scalar_in_does_not_become_any_or_rebind_repeated_names():
    query = "SELECT * FROM files WHERE id IN (:x, :x, :y) AND status IN (?, ?) AND title IN (:name)"
    types = {"files": {"id": "INTEGER", "status": "TEXT", "title": "TEXT"}}
    sql, params, why = baseline.typed_sql(query, ["files"], types, "sqlite", baseline.DEFAULTS,
                                         known=lambda t, col: ["new", "open"] if col == "status" else [])
    assert not why and "title IN ({name:TEXT})" in sql
    assert [v["value"] for v in params.values()] == [1, 2, "new", "open", "title_1"]


def test_numbered_sqlite_placeholders_refer_to_existing_slots():
    sql, params, _ = baseline.typed_sql("SELECT * FROM t WHERE id IN (:id, ?1, ?, ?2, ?)",
                                         ["t"], {"t": {"id": "INTEGER"}}, "sqlite", baseline.DEFAULTS)
    assert sql.endswith("IN ({id:INTEGER}, {id:INTEGER}, {p2:INTEGER}, {p2:INTEGER}, {p3:INTEGER})")
    assert [v["value"] for v in params.values()] == [1, 2, 3]


def test_long_integer_lists_keep_their_type_without_reserving_a_full_fixture_per_key(tmp_path):
    rank, profile, _ = _read(tmp_path, '''
def read(conn, ids):
    slots = ",".join(["?"] * len(ids))
    conn.execute(f"SELECT id FROM files WHERE id IN ({slots})", ids)
''', size=180)
    c, = rank["candidates"]
    assert list(c["params"].values()) == list(range(1, 181))
    assert all(f["min_rows"] == 1 for f in profile["tables"][0]["fixtures"][1:])
