"""Values a statement is run with at CodeCop's sizes are taken from the generated rows (proofs/rowvalues.py): single
values and lists, `IN {p:Array(T)}`, `IN ({p1}, {p2})`, `= ANY({p:T[]})`, on ClickHouse and PostgreSQL. Names are
invented."""

from __future__ import annotations

import re

import pytest

from codecop import proofs
from codecop.proofs import rowvalues as RV, rules, sizes as SZ

from test_limits import repo

CH_SQL = ("SELECT sid, count() AS n FROM (SELECT ifNull(details.visit_id::Nullable(String), '') AS sid FROM events FINAL "
          "WHERE shop_id = {p1:String} AND happened_at >= parseDateTime64BestEffort({p2:String}, 3) "
          "AND (shop_id, event_id) IN (SELECT shop_id, event_id FROM events WHERE "
          "ifNull(details.visit_id::Nullable(String), '') IN {p3:Array(String)}) "
          "AND ifNull(details.visit_id::Nullable(String), '') IN {p4:Array(String)}) WHERE sid IN {p5:Array(String)} GROUP BY sid")
PG_SQL = ("SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.customer_id = ANY({p1:bigint[]}) "
          "AND o.state IN ({p2:text}, {p3:text}) AND lower(c.email) = {p4:text} AND o.created_at >= {p5:timestamp}")


def test_every_value_compared_by_equality_or_a_list_is_found_with_what_it_is_compared_with():
    ch = RV.comparisons(CH_SQL, "clickhouse")
    by = {tuple(c["params"]): c for c in ch}
    assert set(by) == {("p1",), ("p3",), ("p4",), ("p5",)}           # the time window (p2) is left alone
    visit = "ifNull(CAST(details.visit_id AS Nullable(String)), '')"
    assert by[("p3",)]["expr"] == by[("p4",)]["expr"] == by[("p5",)]["expr"] == visit   # `sid` is read as what it names
    assert by[("p3",)]["list"] and not by[("p1",)]["list"] and by[("p1",)]["tables"] == ["events"]
    pg = {tuple(c["params"]): c for c in RV.comparisons(PG_SQL, "postgres")}
    assert set(pg) == {("p1",), ("p2", "p3"), ("p4",)}
    assert pg[("p1",)]["expr"] == "customer_id" and pg[("p1",)]["list"]       # the FROM alias `o.` is dropped
    assert pg[("p4",)]["expr"] == "LOWER(email)" and pg[("p4",)]["tables"] == ["orders", "customers"]


class FakeSandbox:
    """Answers `SELECT DISTINCT <expr> AS v FROM <table> ...` from rows held per table; another expression is refused."""
    engine = "clickhouse"

    def __init__(self, held: dict[tuple[str, str], list]):
        self.held, self.asked = held, []

    def rows(self, sql, params=None):
        self.asked.append(sql)
        held = re.match(r"SELECT 1 AS v FROM (\w+) WHERE \((.+)\) = '?(.*?)'? LIMIT 1$", sql)
        if held:
            return [{"v": 1}] if held.group(3) in [str(v) for v in self.held.get((held.group(1), held.group(2)), [])] else []
        m = re.match(r"SELECT DISTINCT (.+) AS v FROM (\w+) WHERE .* LIMIT (\d+)$", sql)
        key = (m.group(2), m.group(1))
        if key not in self.held:
            raise RuntimeError(f"Unknown expression {m.group(1)}")
        return [{"v": v} for v in self.held[key][: int(m.group(3))]]


def test_a_list_gets_a_page_of_values_the_rows_hold_and_the_same_list_wherever_it_appears():
    visit = "ifNull(CAST(details.visit_id AS Nullable(String)), '')"
    sb = FakeSandbox({("events", "shop_id"): ["shop_id_1"], ("events", visit): [""] + [f"g{i}" for i in range(500)]})
    params = {"p1": "shop_id_1", "p2": "2000-01-01", "p3": "['p3_1']", "p4": "['p4_1']", "p5": "['p5_1']"}
    got, done = RV.bind(sb, CH_SQL, params, "events", "clickhouse", list_len=50)
    assert got["p2"] == "2000-01-01" and got["p1"] == "shop_id_1"
    assert got["p3"] == got["p4"] == got["p5"] and got["p3"].startswith("['g0', 'g1'") and got["p3"].count("'g") == 50
    assert "''" not in got["p3"]                 # an empty text is a row without the value, not an id the app passes
    drawn = [q for q in sb.asked if q.startswith("SELECT DISTINCT " + visit)]
    assert len(drawn) == 1 and "(shop_id = 'shop_id_1')" in drawn[0]   # once, from the rows of the shop the statement reads
    assert SZ._values_note(done) == "each list it takes held 50 values found in the rows made"


def test_postgres_lists_are_array_text_and_a_list_of_placeholders_gets_one_value_each():
    sb = FakeSandbox({("orders", "customer_id"): [7, 8, 9], ("orders", "state"): ["open", "paid"],
                      ("customers", "LOWER(email)"): ["a@example.com"]})
    sb.engine = "postgres"
    got, done = RV.bind(sb, PG_SQL, {"p1": "{1}", "p2": "x", "p3": "y", "p4": "z", "p5": "2000-01-01"}, "orders", "postgres")
    assert got["p1"] == "{7,8,9}" and (got["p2"], got["p3"]) == ("open", "paid")
    assert got["p4"] == "a@example.com"          # orders refuses the expression; the join's other table holds it
    assert got["p5"] == "2000-01-01"


def test_a_value_a_row_holds_is_kept_and_one_no_row_holds_is_replaced():
    sb = FakeSandbox({("events", "shop_id"): ["shop_id_1", "shop_id_2"]})
    sql = "SELECT count() FROM events WHERE shop_id = {p1:String} AND kind = 'page'"
    assert RV.bind(sb, sql, {"p1": "shop_id_2"}, "events", "clickhouse")[0]["p1"] == "shop_id_2"
    got, done = RV.bind(sb, sql, {"p1": "shop_7"}, "events", "clickhouse")
    assert got["p1"] == "shop_id_1" and "(kind = 'page')" in sb.asked[-1] and done[0]["fixed"] == ["kind = 'page'"]


def test_a_value_no_generated_row_holds_is_named_in_plain_words():
    sb = FakeSandbox({("events", "shop_id"): ["shop_id_1"]})
    _, done = RV.bind(sb, CH_SQL, {"p1": "s", "p3": "[]", "p4": "[]", "p5": "[]"}, "events", "clickhouse")
    words = SZ.no_rows_words(30_000, 30_000, "events", done)
    assert words.startswith("at 30,000 rows the statement found none of the 30,000 events rows made for it: no generated row holds "
                            "a value of ifNull(CAST(details.visit_id")
    assert words.endswith("so its times would say nothing") and "p3" in words
    found = [{"params": ["p1"], "expr": "shop_id", "list": False, "values": ["s"]}]
    assert "even with the values it is given taken from those rows" in SZ.no_rows_words(300, 300, "events", found)


RS = """fn page_sql(scope: &Scope, ids: &[String]) -> Sql {
    let mut sql = Sql::new("SELECT a FROM t WHERE k IN ['x', 'y', 'z'] AND ");
    sql.push_bound(" sid IN ? LIMIT ?", [ss(ids), Value::U64(10)]);
    sql
}

fn one_sql(scope: &Scope, session: &str) -> Sql {
    let mut sql = Sql::new("SELECT a FROM t WHERE ");
    sql.append(predicate(scope, &[session.to_string()]));
    sql
}
"""
PY = "def visits(db, user):\n    ids = [user.id, user.parent_id]\n    return db.fetch('SELECT * FROM v WHERE uid = ANY($1)', ids)\n"


def test_a_list_the_code_writes_out_gives_its_length(tmp_path):
    (tmp_path / "q.rs").write_text(RS)
    (tmp_path / "v.py").write_text(PY)
    assert RV.code_list_len(tmp_path, "q.rs:1") is None          # a list passed in; SQL text and bind arrays are no list
    assert RV.code_list_len(tmp_path, "q.rs:7") == (1, "q.rs:9")
    assert RV.code_list_len(tmp_path, "v.py:3") == (2, "v.py:2")
    assert SZ._values_note([{"list": True, "params": ["p1"], "values": ["s1"]}], (1, "q.rs:9")) == \
        "each list it takes held 1 value found in the rows made, as many as the code passes (q.rs:9)"


CH_DDL = ("CREATE TABLE events (shop_id String, kind LowCardinality(String), happened_at DateTime64(3), details JSON, "
          "event_id String) ENGINE = ReplacingMergeTree ORDER BY (shop_id, kind, happened_at, event_id);\n")
CH_LIST_READ = ('from clickhouse_connect import get_client\n\ndef visits(ch, shop, ids):\n'
                '    return ch.query("SELECT vid, count() AS n FROM (SELECT ifNull(details.visit_id::Nullable(String), \'\') AS vid '
                'FROM events FINAL WHERE shop_id = %(shop)s AND kind = \'page\' AND ifNull(details.visit_id::Nullable(String), \'\') '
                'IN %(ids)s) GROUP BY vid", {"shop": shop, "ids": ids})\n')


@pytest.mark.sandbox
def test_a_read_of_a_list_of_ids_returns_rows_at_every_size(tmp_path):
    from codecop.engines.base import SandboxError, find_runtime
    try:
        find_runtime()
    except SandboxError:
        pytest.skip("no container runtime")
    root = repo(tmp_path, {"db/events.sql": CH_DDL, "app/visits.py": "X = 1\n"}, {"app/visits.py": CH_LIST_READ})
    (root / "codecop.toml").write_text("[prove]\nsizes_max_rows = 20000\ncheck_again = false\n")
    (q,) = [it for it in proofs.what_to_prove(root)["items"] if it["kind"] == "query"]
    got = proofs.prove(root, q["id"], state=rules.FIGURES_STATE)
    (rec,) = got["recorded"]
    assert rec["basis"] == "shown" and rec["by"] == "codecop", got["cannot"]
    assert all(p["rows_returned"] > 0 for p in rec["evidence"]["figures"]["sizes"])
    assert any("values found in the rows made" in n for n in rec["evidence"]["run"]["notes"])
    assert all(p["read_bytes"] > 0 and p["memory_bytes"] > 0 for p in rec["evidence"]["figures"]["sizes"])


class Listed:
    """A sandbox whose rows hold sessions s1..s3 of tenant x: a run with the made-up list reads and returns nothing."""
    engine = "clickhouse"
    floor_bytes = floor_rows = 0

    def rows(self, sql, params=None):
        if sql.startswith("SELECT 1 AS v"):
            return [{"v": 1}]
        return [{"v": v} for v in ("s1", "s2", "s3")]

    def measure(self, sql, params=None, runs=1):
        from codecop.engines.base import Measurement
        hit = "'s1'" in str((params or {}).get("ids"))
        return Measurement(ok=True, read_rows=9000 if hit else 0, read_bytes=90_000 if hit else 0, result_rows=3 if hit else 0, result_hash="h")

    def result_hash(self, sql, params=None):
        return "h"

    def storage_bytes(self, tables, setup):
        return 0

    def apply_setup(self, statements):
        return []

    def undo_setup(self, statements):
        return None


def test_a_check_whose_list_matched_nothing_is_judged_on_values_the_rows_hold():
    from codecop import bench
    cand = {"finding": "O-010", "tables": ["events"], "params": {"t": "x", "ids": "['ids_1']"}, "sql_from": "query_log", "variants": [],
            "baseline_sql": "SELECT sid, count() FROM events WHERE tenant = {t:String} AND sid IN {ids:Array(String)} GROUP BY sid"}
    rec = bench.bench_candidate(Listed(), cand, 1, lambda m: None)
    assert rec["matched_run"]["params_from"] == "values the generated rows hold"
    assert rec["matched_run"]["params"]["ids"] == "['s1', 's2', 's3']" and rec["matched_run"]["read_rows"] == 9000
