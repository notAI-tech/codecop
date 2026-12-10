"""`codecop arch view`: the page is local files only (a privacy rule: a map names a system's tables, routes and code)."""

import json
import re

from codecop.archmap import view
from codecop.archmap.model import Map


def _data(out, name):
    text = (out / "data" / f"{name}.js").read_text()
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def test_page_is_local_files_and_names_every_thing(tmp_path):
    m = Map(repo="shop")
    m.add({"id": "entry:shop/POST /orders", "type": "entry", "kind": "endpoint", "name": "POST /orders",
           "trigger": {"route": "POST /orders"}, "reads": [], "effects": [], "logic": [], "at": "shop:app/orders.py:10"})
    m.add({"id": "store:shop/orders", "type": "store", "kind": "table", "name": "orders", "columns": ["id"],
           "at": "shop:tests/test_orders.py:9", "also_at": ["shop:db/schema.sql:3"]})
    m.link({"type": "writes", "from": "entry:shop/POST /orders", "to": "store:shop/orders", "how": "insert", "at": "shop:app/orders.py:14"})
    m.not_read.append({"what": "statement not read", "at": "shop:app/report.py:30", "expr": "sql", "repo": "shop"})
    out = tmp_path / "page"
    got = view.write(m, out)
    assert got["entries"] == 1 and got["stores"] == 1
    names = _data(out, "names")["t"]
    assert [r[:3] for r in names] == [["e", "endpoint", "POST /orders"], ["s", "table", "orders"]]
    store = _data(out, f"s{names[1][4]}")["i"]["1"]
    assert store["w"][0]["at"] == "shop:app/orders.py:14" and store["w"][0]["by"] == [0]
    assert store["parts"][0]["at"] == [["shop:db/schema.sql:3", 0], ["shop:tests/test_orders.py:9", 1]]      # a schema before a test
    # nothing the page loads comes from the network: no remote script, style, font or image, no fetch
    for f in ("index.html", "view.css", "view.js"):
        text = (out / f).read_text()
        urls = set(re.findall(r"https?://[^\s'\"<>)]+", text)) - {"http://www.w3.org/2000/svg"}
        assert not urls, (f, urls)
        assert not re.search(r"\bfetch\(|XMLHttpRequest|WebSocket|sendBeacon|@import|url\(", text), f


def test_a_value_in_words_says_only_what_its_clauses_hold():
    from codecop.archmap import summarize
    m = Map(repo="shop")
    m.add({"id": "store:shop/orders", "type": "store", "kind": "table", "name": "orders", "at": "shop:db/schema.sql:3"})
    rec = {"form": "number", "of": "value:shop/app/stats.py#paid.total", "rung": 1, "clauses": [
        {"c": "measure", "expr": "SUM(o.amount)", "at": "shop:app/stats.py:9", "found": "parsed"},
        {"c": "from", "store": "store:shop/orders", "at": "shop:app/stats.py:9", "found": "parsed"},
        {"c": "where", "expr": "o.status = 'paid'", "at": "shop:app/stats.py:10", "found": "parsed"},
        {"c": "where", "expr": "LOWER(o.note) LIKE CONCAT('%', $2)", "at": "shop:app/stats.py:11", "found": "parsed"}]}
    got = summarize.sentence(m, rec)
    assert got["says"] == "Total of amount from orders, where status is paid, with further conditions."      # the odd filter is not worded, nor counted
    assert "shop:app/stats.py:10" in got["cites"]
    assert summarize.measure("ROUND((SUM(i.quantity * p.price)) + (4.99), 2)") == "Total of quantity × price + 4.99, rounded to 2 places"
    assert summarize.measure("CASE WHEN a THEN b END") == ""                       # not plain arithmetic: no words made up
    code = {"form": "money", "of": "value:shop/app/cost.py#cost", "rung": 2, "clauses": [
        {"c": "measure", "expr": "price(tokens)", "at": "shop:app/cost.py:4", "found": "read", "id": "c1"}]}
    assert summarize.sentence(m, code) is None                                     # worked out in code: never a parsed guess
    m.add({"id": code["of"], "type": "value", "kind": "money", "name": "cost", "at": "shop:app/cost.py:4", "found": "read"})
    m.records.append(code)

    def runner(places, aspects):
        out = {"difference": "", "places": places, "aspects": aspects}
        return type("Runner", (), {"run": lambda self, text, schema, cwd, **kw: type("R", (), {"cost_usd": 0.0, "output": out})()})()
    # a sentence with code in it is dropped; a "yes" that cites a clause the place does not have becomes "unknown"
    got = summarize.run(m, runner([{"place": "P1", "sentence": "Calls price(tokens) on the row.", "cites": ["1"]}], []), None, log=lambda s: None)
    assert got["rejected"] == 1 and "summary" not in code
    summarize.run(m, runner([{"place": "P1", "sentence": "Prices the tokens used.", "cites": ["1"]}],
                            [{"name": "provider fees", "cells": [{"place": "P1", "has": "yes", "cites": ["7"]}]}]), None, log=lambda s: None)
    assert code["summary"]["says"] == "Prices the tokens used." and code["summary"]["cites"] == ["shop:app/cost.py:4"]
    assert code["summary"]["aspects"] == [{"name": "provider fees", "has": "unknown", "note": "", "cites": []}]
