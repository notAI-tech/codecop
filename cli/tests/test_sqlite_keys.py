"""SQLite fixture population should survive real indexes without changing fixture intent."""
from copy import deepcopy

import pytest

from codecop import datagen, datagen_sqlite
from codecop.engines.sqlite import SqliteSandbox


def fixture(fid, **values):
    return {"id": fid, "min_rows": 20, "share": 0.25,
            "values": [{"column": name, "value": value} for name, value in values.items()]}


def populate(ddl, columns, fixtures, batches=4):
    placed = datagen.place_fixtures([{"fixtures": fixtures}])
    before = deepcopy((columns, fixtures, placed))
    with SqliteSandbox() as db:
        db.execute(ddl)
        types = db.column_types("t")
        statements = datagen_sqlite.insert_statements("t", 50, columns, types, clock=0, batches=batches,
                                                       fixtures=fixtures, placed=placed, meta=db._meta["t"])
        db.load("t", statements)
        rows = db.rows("SELECT * FROM t ORDER BY 1, 2")
    assert (columns, fixtures, placed) == before
    assert len(rows) == 50
    return rows


@pytest.mark.parametrize("explicit", [True, False])
def test_point_lookups_keep_controls_and_make_room_for_other_fixtures(explicit):
    ddl = "CREATE TABLE t(id INTEGER PRIMARY KEY, tag TEXT UNIQUE, code TEXT UNIQUE, flag INTEGER)"
    columns = [{"name": "tag", "kind": "unique"}, {"name": "code", "kind": "unique", "null_fraction": .8},
               {"name": "flag", "kind": "constant", "value": 0}]
    if explicit:
        columns += [{"name": "id", "kind": "expr", "sql": "number + 1"}]
    fixtures = [fixture("a", code="sample"), fixture("b", id=1, flag=2),
                fixture("c", tag="tag_1", flag=3), fixture("d", flag=4)]
    rows = populate(ddl, columns, fixtures)
    assert populate(ddl, columns, fixtures, batches=1) == populate(ddl, columns, fixtures, batches=17) == rows
    assert [r["id"] for r in rows] == list(range(1, 51))
    assert {r["tag"] for r in rows} == {f"tag_{i}" for i in range(50)}
    assert sum(r["code"] == "sample" for r in rows) == 1
    assert rows[0]["flag"] == 2
    assert any(r["tag"] == "tag_1" and r["flag"] == 3 for r in rows)
    assert sum(r["flag"] == 4 for r in rows) >= 20
    assert sum(r["code"] is None for r in rows) > 20


def test_unique_pins_share_one_row_with_repeated_parameters_and_fill_missing_required_keys():
    ddl = "CREATE TABLE t(id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE, tag TEXT UNIQUE, kind INT)"
    cols = [{"name": "id", "kind": "unique", "pinned": [{"value": "39", "share": .8}]},
            {"name": "tag", "kind": "unique", "pinned": [{"value": "vip", "share": .5}]},
            {"name": "kind", "kind": "constant", "value": 0}]
    rows = populate(ddl, cols, [fixture("a", id=39), fixture("b", id="39", kind=3)])
    assert rows[39]["kind"] == 3
    assert len({r["label"] for r in rows}) == 50
    assert sum(r["tag"] == "vip" for r in rows) == 1


def test_only_full_non_null_keys_are_unique():
    ddl = "CREATE TABLE t(shop TEXT, sku TEXT, code TEXT UNIQUE, UNIQUE(shop, sku))"
    cols = [{"name": n, "kind": "unique"} for n in ("shop", "sku", "code")]
    rows = populate(ddl, cols, [fixture("a", shop="blue", sku="shirt"), fixture("b", shop="blue", code=None)])
    assert sum(r["shop"] == "blue" and r["sku"] == "shirt" for r in rows) == 1
    assert sum(r["shop"] == "blue" and r["code"] is None for r in rows) >= 20


def test_conflicting_unique_lookups_cannot_displace_a_generated_key_twice():
    ddl = "CREATE TABLE t(id INTEGER PRIMARY KEY, tag TEXT UNIQUE)"
    cols = [{"name": "id", "kind": "unique"}, {"name": "tag", "kind": "unique"}]
    fixtures = [fixture("a", id=4, tag="tag_35"), fixture("b", id=4, tag="tag_45")]
    rows = populate(ddl, cols, fixtures)
    assert rows[4]["tag"] == "tag_35"
    assert {r["tag"] for r in rows} == {f"tag_{i}" for i in range(50)}


def test_series_extent_uses_full_load_and_preserves_sources():
    cols = [{"name": "n", "kind": "expr", "sql": "number"},
            {"name": "pct", "kind": "expr", "sql": "number * 100 / codecop_total_rows"},
            {"name": "ts", "kind": "expr", "sql": "1000 + number * 100 / (SELECT max(number) + 1 FROM seq)"},
            {"name": "cap", "kind": "expr", "sql": "(select max(number) from ref)"},
            {"name": "label", "kind": "expr", "sql": "'codecop_total_rows (select max(number) from seq)'"}]
    with SqliteSandbox() as db:
        db.execute("CREATE TABLE ref(number INTEGER)")
        db.execute("INSERT INTO ref VALUES (74)")
        db.execute("CREATE TABLE t(n INTEGER, pct INTEGER, ts INTEGER, cap INTEGER, label TEXT)")
        statements = db.insert_statements("t", 100, cols, db.column_types("t"))
        db.load("t", statements)
        assert len(statements) > 1
        assert len(db._load_notes["t"]) == 1
        assert db.rows("SELECT * FROM t ORDER BY n") == [
            dict(n=i, pct=i, ts=1000+i, cap=74, label=cols[-1]["sql"][1:-1]) for i in range(100)]
        assert "FROM seq" in cols[2]["sql"]
