"""A statement may reuse table aliases across several SELECT scopes."""
from unittest.mock import patch

from sqlglot import parse_one

from codecop.archmap import forms
from codecop.archmap.base import Source
from codecop.archmap.model import Map


def test_many_calculations_walk_each_select_for_aliases_once(tmp_path):
    sql = """SELECT SUM(x.price) AS total, MAX(x.price) AS highest,
                (SELECT SUM(x.tax) FROM receipts x WHERE x.tax > 0) AS tax
             FROM orders x WHERE x.price > 0 AND state = 'paid'"""
    tree = parse_one(sql)
    before = tree.sql()
    src = Source(tmp_path)
    ctx = forms.Ctx(src, "q.sql", 1, 3, [])
    builder = forms.Builder(Map("shop"), src, {}, {})
    with patch.object(forms, "_sources", wraps=forms._sources) as sources:
        records = builder.values(tree, ctx, "sales")
        assert sources.call_count == 2
    assert tree.sql() == before
    terms = {v["name"]: [c["expr"] for c in v["record"]["clauses"] if "expr" in c] for v in records}
    assert terms == {
        "total": ["SUM(orders.price)", "orders.price > 0", "orders.state = 'paid'"],
        "highest": ["MAX(orders.price)", "orders.price > 0", "orders.state = 'paid'"],
        "tax": ["SUM(receipts.tax)", "receipts.tax > 0"],
    }


def test_join_keeps_unqualified_columns_ambiguous(tmp_path):
    ctx = forms.Ctx(Source(tmp_path), "q.sql", 1, 1, [])
    sel = parse_one("SELECT a.price, b.tax, id FROM orders a JOIN receipts b ON a.id = b.id")
    assert [ctx.qualify(col, sel).sql() for col in sel.expressions] == ["orders.price", "receipts.tax", "id"]
