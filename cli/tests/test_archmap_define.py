"""The conform rule of a value's definition: conforms / departs / cannot tell, and the definition never follows the code."""

import pytest

from codecop import learnings
from codecop.archmap import define
from codecop.archmap.model import Map

DEFN = ["formula: SUM(quantity*price)+4.99", "round: ROUND(.., 2)", "where: status = 'paid'"]


def _defn(clauses=DEFN):
    return {"clauses": list(clauses), "hash": define.digest(clauses), "code": {}}


@pytest.mark.parametrize("place, state, says", [
    ({"clauses": list(DEFN)}, "conforms", []),
    ({"clauses": ["where: status = 'paid'", "round: ROUND(.., 2)", "formula: SUM(quantity*price)+4.99"]}, "conforms", []),
    ({"clauses": ["formula: SUM(quantity*unit_price)+4.99", "where: status = 'paid'"]}, "departs",
     ["reads unit_price where the definition reads price", "no rounding; definition ROUND(.., 2)"]),
    ({"clauses": DEFN[:2] + ["where: status IN ('paid','shipped')"]}, "departs", ["WHERE status IN ('paid','shipped'); definition status = 'paid'"]),
    ({"clauses": DEFN[:2]}, "departs", ["lacks WHERE status = 'paid'"]),
    ({"clauses": DEFN + ["from: orders"]}, "conforms", []),          # a source on one side only is not compared
    ({"clauses": DEFN, "in_code": "second read: partly (x.ts:9)"}, "cannot tell", ["computed in code: second read: partly (x.ts:9)"]),
    (None, "cannot tell", ["no record of this place in the map"]),
])
def test_conform_verdict(place, state, says):
    got, why = define.verdict(_defn(), place)
    assert got == state
    assert why == says


def _map(formula: str) -> Map:
    m = Map(repo="shop")
    m.add({"id": "value:shop/a.py#total", "type": "value", "name": "total", "at": "a.py:3"})
    m.records.append({"form": "money", "of": "value:shop/a.py#total", "rung": 1, "at": "a.py:3", "formula": formula, "inputs": []})
    return m


def test_definition_never_follows_the_code(tmp_path):
    store = learnings.Store(tmp_path, tmp_path / "out", directory=tmp_path / "notes")
    m = _map("ROUND(amount * 1.2, 2)")
    e, _ = define.define(m, store, "value:shop/a.py#total", name="total", by="user:x")
    assert e["basis"] == "user" and define.stored(store.get(e["id"]))["clauses"] == ["formula: amount*1.2", "round: ROUND(.., 2)"]
    changed = _map("amount * 1.25")
    got = define.conform(changed, store)[0]
    assert got["state"] == "changed since accepted"
    assert got["diffs"] == ["formula amount*1.25; accepted amount*1.2", "no rounding; accepted ROUND(.., 2)"]
    again = learnings.Store(tmp_path, tmp_path / "out", directory=tmp_path / "notes")     # read back from the files
    d = define.definitions(again)[0]
    assert d["clauses"] == ["formula: amount*1.2", "round: ROUND(.., 2)"] and d["status"] == "stale"
    assert define.conform(m, again)[0]["state"] == "accepted" and define.definitions(again)[0]["status"] == "active"
    agent, old = define.define(changed, again, "value:shop/a.py#total", name="total", by="agent:mcp", basis="claimed")
    assert old == [e["id"]] and again.get(e["id"])["status"] == "active"      # a proposal replaces nothing
