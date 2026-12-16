"""Real pager controls for selective joins and correlated aggregates."""
import pytest

from codecop import advisor_sqlite as advisor
from codecop.engines.sqlite import SqliteSandbox


def propose(sql, tables, **settings):
    rank = {"engine": "sqlite", "candidates": [{"id": "x", "baseline_sql": sql, "tables": tables}]}
    return advisor.advise(rank, settings)["table_suggestions"]


def compare(db, sql, s):
    check = advisor.gate(None)
    old = db.measure(sql)
    assert check(db, s["table"], s, {"x": old}) == ""
    rows = db.rows(sql)
    db.execute(s["ddl"][0])
    assert check(db, s["table"], s, {"x": old}) == "already_indexed"
    assert rows == db.rows(sql)
    assert db.measure(sql).pages < old.pages / 2


@pytest.mark.parametrize("agg", ["min", "max"])
def test_extreme_needs_both_columns(agg):
    sql = (f"select * from events e where stamp=(select {agg}(i.stamp) from events i "
           "where e.owner=i.owner) order by stamp desc limit 100")
    s, = propose(sql, ["events"])
    with SqliteSandbox() as db:
        db.execute("create table events(owner integer, stamp integer)")
        db.execute("create index by_owner on events(owner)")
        db.execute("with recursive n(x) as (values(1) union all select x+1 from n where x<1000) "
                   "insert into events select x%20, x from n")
        compare(db, sql, s)


def test_join_checks_indexed_probes_and_skips_cheap_or_empty_results():
    sql = "select a.id from a left join b on a.id=b.id where a.slug='s200' and b.owner=1"
    suggestions = propose(sql, ["a", "b"])
    assert len(suggestions) == 2
    with SqliteSandbox() as db:
        db.execute("create table a(id text primary key, slug text)")
        db.execute("create table b(id text primary key, owner integer)")
        db.execute("create index on_owner on b(owner)")
        db.execute("with recursive n(x) as (values(1) union all select x+1 from n where x<1000) "
                   "insert into a select x, 's'||x from n")
        db.execute("insert into b select id, 1 from a")
        check = advisor.gate(None)
        a, b = suggestions
        assert check(db, "b", b, {"x": db.measure(sql)}) == "already_indexed"
        assert check(db, "a", a, {"x": db.measure(sql.replace("s200", "absent"))})
        compare(db, sql, a)


@pytest.mark.parametrize("expr", ["min(e.stamp)", "max(stamp+1)", "count(*)", "sum(stamp)"])
def test_unrelated_aggregate(expr):
    sql = f"select * from events e where stamp=(select {expr} from events i where i.owner=e.owner)"
    assert not propose(sql, ["events"])


def test_mixed_lookup_order_keeps_composite_and_skips_boolean_keys():
    queries = ["select * from events where owner=1 and stamp=5",
               "select * from events e where stamp=(select max(stamp) from events where events.owner=e.owner)"]
    candidates = [{"id": str(i), "tables": ["events"], "baseline_sql": q} for i, q in enumerate(queries)]
    for order in [candidates, candidates[::-1]]:
        item, = advisor.advise({"engine": "sqlite", "candidates": order})["table_suggestions"]
        assert item["source"] == "correlated_extreme"
    join = "select * from a join b on a.id=b.id where a.enabled=1"
    rank = {"engine": "sqlite", "candidates": [{"id": "y", "tables": ["a", "b"], "baseline_sql": join}]}
    schema = {"tables": [{"name": "a", "columns": [{"name": "enabled", "type": "boolean"}]}]}
    assert not advisor.advise(rank, inventory=schema)["table_suggestions"]
    with SqliteSandbox() as db:
        db.execute("create table a(id integer, enabled integer)")
        db.execute("create table b(id integer primary key)")
        db.execute("with recursive n(x) as (values(1) union all select x+1 from n where x<1000) insert into a select x,x from n")
        item, = propose(join, ["a", "b"])
        measurement = db.measure(join)
        assert not measurement.result_rows and measurement.read_rows >= 999
        assert advisor.gate(None)(db, "a", item, {"y": measurement})


def test_mixed_case_join_does_not_suppress_full_scan_on_same_key():
    sql = ["select id from a where owner=1", "SELECT ID FROM A WHERE OWNER=1",
           "select a.id from a join b on a.id=b.id where a.owner=1"]
    rank = {"engine": "sqlite", "candidates": [
        {"id": str(i), "baseline_sql": q, "tables": ["a"] if i < 2 else ["a", "b"]} for i, q in enumerate(sql)]}
    s, = advisor.advise(rank)["table_suggestions"]
    assert len(s["serves"]) == 3
    with SqliteSandbox() as db:
        db.execute("create table a(id integer primary key, owner integer)")
        db.execute("create table b(id integer primary key)")
        db.execute("with recursive n(x) as (values(1) union all select x+1 from n where x<1000) insert into a select x,x%10 from n")
        measurements = {f"site:{i}": db.measure(q) for i, q in enumerate(sql)}
        assert advisor.gate(None)(db, "a", s, measurements) == ""
