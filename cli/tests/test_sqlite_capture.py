from pathlib import Path

import pytest

from codecop import access_review
from codecop.discover import discover
from codecop.sqlite_capture import capture


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "app"
    root.mkdir()
    (root / "main.py").write_text("""import sqlite_utils
db = sqlite_utils.Database("never-open.db")
seed(db)
def seed(db):
    db["tasks"].create({"id": int, "name": str, "state": str}, pk="id")
""")
    return root


def review(app: Path, source: str, *calls) -> dict:
    (app / "store.py").write_text(source)
    inv = discover(app)
    claims = [dict(file="store.py", driver_file="main.py", library="sqlite-utils", method=method,
                   engine="sqlite", operation="read" if method == "get" else "write", lines=[line])
              for line, method in calls]
    assert access_review.apply(app, inv, claims) == len(calls)
    return inv


def test_declaration_and_replay(app, monkeypatch):
    # Neither checkout imports nor the interpreter's inherited Python search path should be used.
    (app / "sqlite_utils.py").write_text("raise RuntimeError('checkout module loaded')")
    monkeypatch.setenv("PYTHONPATH", str(app))
    ddl, sql = capture(app, discover(app))
    assert not sql and ddl["tasks"][1] == "main.py:5"
    assert "[id] INTEGER PRIMARY KEY" in ddl["tasks"][0]
    inv = review(app, """def save(db, obj):
    db["tasks"].upsert(obj, pk="id", column_order=("id", "name"))
    return db["tasks"].get(ignored())
""", (2, "upsert"), (3, "get"))
    a, b = inv["call_sites"]
    assert capture(app, inv) == (ddl, {
        a["id"]: ["INSERT OR IGNORE INTO [tasks]([id]) VALUES(?);", "UPDATE [tasks] SET [name] = ? WHERE [id] = ?"],
        b["id"]: "select * from [tasks] where [id] = ?",
    })
    assert not (app / "never-open.db").exists()
    (app / "store.py").write_text('db["tasks"].get(task_id)')
    assert capture(app, inv) == ({}, {})


def test_inferred_schema_and_dependent_keys(app):
    inv = review(app, """def save(db):
    row = {"heading": message}
    for key in ("color", "size"):
        row[key] = metadata.get(key)
    row["slug"] = value
    db["events"].insert(row, hash_id="id", replace=True)
    db["task_events"].insert({"task_id": task, "event_id": event},
        pk=("task_id", "event_id"), foreign_keys=("task_id", "event_id"), replace=True)
    db["files"].insert({"id": 1, "payload": b"private content"}, pk="id")
""", (6, "insert"), (7, "insert"), (9, "insert"))
    ddl, sql = capture(app, inv)
    assert len(sql) == 3
    assert "[id] TEXT PRIMARY KEY" in ddl["events"][0]
    assert all(f"[{key}] TEXT" in ddl["events"][0] for key in ("color", "size", "slug"))
    assert "REFERENCES [events]([id])" in ddl["task_events"][0]
    assert "PRIMARY KEY ([task_id], [event_id])" in ddl["task_events"][0]
    assert "[payload] BLOB" in ddl["files"][0]
    assert "private content" not in str((ddl, sql))


def test_agent_row_for_unknown_bulk_input_and_static_precedence(app):
    inv = review(app, """def save(db, rows):
    db["customers"].insert_all(rows, pk="id")
    db["teams"].upsert_all([{"id": obj.id, "name": obj.name} for obj in rows], pk="id")
""", (2, "insert_all"), (3, "upsert_all"))
    a, b = inv["call_sites"]
    assert a["id"] not in capture(app, inv)[1]
    a["sample_columns"] = b["sample_columns"] = {"id": "int", "score": "float"}
    ddl, sql = capture(app, inv)
    assert "[score] FLOAT" in ddl["customers"][0]
    assert "INSERT INTO [customers]" in sql[a["id"]]
    assert "[name]" in sql[b["id"]][1] and "[score]" not in str(sql[b["id"]])


def test_no_guessing_or_arbitrary_sql(app):
    inv = review(app, """def save(db, row):
    db[table].insert(row, pk="id")
    db["tasks"].insert({"id": 10}, conversions={"id": "custom()"})
    db["shape"].upsert(row, pk="id", column_order=("id", "name"))
    db["tasks"].get((x, y))
    db["tasks"].insert({"bad] column": 3})
    db["users"].insert({"id": 1}, pk=dynamic)
""", (2, "insert"), (3, "insert"), (4, "upsert"), (5, "get"), (6, "insert"), (7, "insert"))
    ddl, sql = capture(app, inv)
    assert not sql and set(ddl) == {"tasks"}


def test_ignore_conflicting_declarations(app):
    with (app / "main.py").open("a") as fp:
        fp.write('db["tasks"].create({"guid": str}, pk="guid")\n')
    inv = review(app, 'db["tasks"].get(id)', (1, "get"))
    assert capture(app, inv) == ({}, {})


def test_foreign_key_dependency_and_expanding_schema(app):
    inv = review(app, """def save(db, rows):
    db["events"].create({"id": int, "owner": int}, pk="id", foreign_keys=[("owner", "owners", "id")])
    db["events"].insert({"id": 3, "owner": 1}, pk="id")
    db["owners"].create({"id": int}, pk="id")
    db["owners"].upsert({"id": 1, "name": data}, pk="id", alter=True)
""", (3, "insert"), (5, "upsert"))
    ddl, sql = capture(app, inv)
    assert "REFERENCES [owners]([id])" in ddl["events"][0]
    assert "[name] TEXT" in ddl["owners"][0]
    assert len(sql[inv["call_sites"][1]["id"]]) == 2


def test_wrong_driver_and_unresolved_create(app):
    inv = review(app, """def save(db):
    db["entries"].create(dynamic, pk="id")
    db["entries"].insert({"id": 1})
""", (3, "insert"))
    ddl, sql = capture(app, inv)
    assert not sql and set(ddl) == {"tasks"}
    (app / "main.py").write_text("import sqlite3\n# import sqlite_utils\n")
    inv = review(app, 'db["events"].insert({"id": 1})', (1, "insert"))
    assert capture(app, inv) == ({}, {})


def test_one_row_batch_and_generated_ids(app):
    inv = review(app, """def save(db, document):
    record = dict(document.attrib)
    db["records"].insert(record, hash_id="id", alter=True)
    items = []
    for child in document:
        items.append(dict(child.attrib))
    db["items"].insert_all(items, foreign_keys=[("record_id", "records")], batch_size=50)
    db["invalid"].insert_all(items, batch_size=0)
""", (3, "insert"), (7, "insert_all"), (8, "insert_all"))
    a, b, c = inv["call_sites"]
    b["sample_columns"] = c["sample_columns"] = {"record_id": "str", "name": "str"}
    a["sample_columns"] = {"id": "str"}
    assert not capture(app, inv)[1]
    a["sample_columns"]["description"] = "str"
    ddl, sql = capture(app, inv)
    assert len(sql) == 2 and c["id"] not in sql
    assert "REFERENCES [records]([id])" in ddl["items"][0]
    assert sql[b["id"]].count("?") == 2
