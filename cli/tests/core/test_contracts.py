import ast
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from codecop_core import contracts as c
from codecop_core.store import Store
from codecop_core import home

FIXTURES = Path(__file__).with_name("fixtures")


def example(name):
    raw = (FIXTURES / (name + ".json")).read_text()
    return getattr(c, json.loads(raw)["type"]).from_json(raw)


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_wire(path):
    record = example(path.stem)
    assert json.loads(record.to_json()) == json.loads(path.read_text())
    for bad in [{"v": 2}, {"unexpected": True}]:
        with pytest.raises(ValueError):
            type(record).from_json(json.dumps(json.loads(path.read_text()) | bad))


def test_boundary():
    root = Path(c.__file__).parent
    for p in root.rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_bytes())):
            if isinstance(node, ast.Import):
                assert all(n.name.split(".")[0] != "codecop" for n in node.names), p
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "codecop", p


def row(run, name, **updates):
    item = example(name)
    return c.make_item(run, item.operation, item.refs, item.by, item.at,
                       replace(item.data, **updates))


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path, "shop")


def test_stable(store):
    run = store.begin(example("scope"))
    store.begin(replace(run.scope, tree_hash="new", merge_base="other"))
    assert store.operation("cart.remove", ("remove",)).id == store.operation("REMOVE").id
    store.operation("edit")
    with pytest.raises(ValueError):
        store.operation("edit", ("remove",))
    assert store.begin(run.scope) == run == store.current(run.lineage)
    assert len(store.lineage(run.id)) == 2
    assert store.begin(replace(run.scope, branch="43")).lineage != run.lineage


@pytest.mark.parametrize("names", [("fact", "work"), ("work", "work")])
def test_concurrency(store, names):
    run = store.begin(example("scope"))
    barrier = Barrier(2)

    def send(name):
        barrier.wait()
        return store.save(run.id, {name: [row(run, name)]})

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(send, names)) == [None, None]
    assert len(store.items(run.id)) == len(set(names))


def test_sharing(store):
    run = store.begin(example("scope"))
    fact = row(run, "fact")
    store.save(run.id, {"fact": [fact]})
    assert store.visible(run.scope)[0].lifecycle == "draft"
    store.transition([fact.id], "proposed")
    assert store.visible(run.scope)[0].lifecycle == "proposed"
    store.transition([fact.id], "active")
    assert store.visible(run.scope)[0].lifecycle == "active"
    store.receive([replace(fact, lifecycle="proposed")], "peer")  # a teammate's, not merged: only where its work is
    assert [i.origin for i in store.visible(run.scope)] == [""]
    store.receive([replace(fact, lifecycle="proposed")], "peer", {fact.id: run.scope.head})
    assert [i.origin for i in store.visible(run.scope)] == ["", "peer"]
    store.receive([replace(fact, lifecycle="withdrawn")], "peer")
    assert len(store.visible(run.scope)) == 1
    assert store.sharing() == c.Sharing()
    store.save_sharing(c.Sharing(testing=False))
    assert not store.sharing().testing


def test_fixture_links(store):
    run = store.begin(example("scope"))
    assert run == example("run")
    for kind in ("fact", "change"):
        item = example(kind)
        assert row(run, kind) == item
        store.save(run.id, {kind: [item]})


def test_remote_identity(monkeypatch, tmp_path):
    for address in ("git@github.com:Example/Shop.git", "https://github.com/example/shop/"):
        monkeypatch.setattr(home, "_git", lambda root, *args: b"upstream" if len(args) == 1 else address.encode())
        assert home.repository(tmp_path) == "github.com/example/shop"


def test_nested_validation():
    blob = c.Blob("abc", "text/plain", 10)
    report = c.Report("findings", "[]", (blob,))
    item = replace(example("work"), data=report)
    assert c.Item.from_json(item.to_json()) == item
    obj = json.loads(item.to_json())
    obj["data"]["blobs"][0]["other"] = 1
    with pytest.raises(ValueError):
        c.Item.from_json(json.dumps(obj))
    with pytest.raises(ValueError):
        replace(item, lifecycle="passed")
    with pytest.raises(TypeError):
        replace(item, kind="work")
