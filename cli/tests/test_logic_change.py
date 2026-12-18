"""The logic change of a change (archmap/change.py): the map's entry points, the mechanical checks, the "big enough" rule,
answers kept by the text shown (an added import does not ask again), the "not read" paths, grounded comparison flags,
the record against the schema, the one comment line, and what a review is of."""

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from codecop.archmap import change as C
from codecop.proofs import brief

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schemas" / "proof.schema.json").read_text())

ROUTES = '''from flask import Flask, request

from app.orders import place_order

app = Flask(__name__)


@app.route("/orders", methods=["POST"])
def create_order():
    body = request.get_json()
    return place_order(body.get("user"), body.get("items") or [])
'''
ORDERS = '''from app.db import save


def total_of(items):
    return sum(i["price"] * i["qty"] for i in items)


def place_order(user, items):
    if not user:
        return {"error": "no user"}, 400
    total = total_of(items)
    save("orders", {"user": user, "total": total})
    return {"total": total}, 201
'''
ORDERS2 = '''from app.db import save


def total_of(items):
    return sum(i["price"] * i["qty"] for i in items if i.get("qty", 0) > 0)


def place_order(user, items):
    if not user:
        return {"error": "no user"}, 400
    if not items:
        return {"error": "no items"}, 422
    total = total_of(items)
    if total > 10000:
        save("audit", {"user": user})
    save("orders", {"user": user, "total": total})
    return {"total": total}, 201
'''


def git(root: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, check=True).stdout


def repo(tmp_path: Path, after: dict[str, str], before: dict[str, str] | None = None) -> Path:
    root = tmp_path / "shop"
    (root / "app").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    files = before or {"app/routes.py": ROUTES, "app/orders.py": ORDERS, "app/db.py": "def save(table, row):\n    print(table, row)\n"}
    for p, t in files.items():
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text(t)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    for p, t in after.items():
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text(t)
    if after:
        git(root, "add", "-A")
        git(root, "commit", "-qm", "change")
    return root


class Fake:
    """A model that cites the first changed HEAD line of each block it is shown and words one clause per entry point."""

    def __init__(self, words: str = "Refuses an order with no items with 422", flags: list | None = None, rest: str = ""):
        self.calls, self.prompts, self.words, self.flags, self.rest = 0, [], words, flags or [], rest

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=0):
        self.calls += 1
        self.prompts.append(prompt)
        if "COMPUTED:" in prompt:
            return SimpleNamespace(output={"mismatches": self.flags}, cost_usd=0.01, duration_s=0.1, model="fake")
        head = None
        star = None
        for line in prompt.splitlines():
            m = re.match(r"--- HEAD (\S+) :: ", line)
            if m:
                head = m.group(1)
            n = re.match(r"\*\s*(\d+) ", line)
            if n and head and star is None and "orders" in head:
                star = f"{head}:{n.group(1)}"
        ids = re.findall(r"^- (E\d+|F):", prompt, re.M)
        blocks = [{"entry": i, "summary": "Refuses empty orders.",
                   "checks": [{"change": "added", "before": "", "after": self.words, "before_at": [], "after_at": [star]}]} for i in ids if i != "F"]
        out = {"entry_points": blocks, "not_described": [{"at": self.rest, "why": "said by the model"}] if self.rest else []}
        if "F" in ids:
            out["by_function"] = {"entry": "F", "summary": "x", "logic": [{"change": "added", "before": "", "after": "y",
                                                                             "before_at": [], "after_at": [star]}]}
        return SimpleNamespace(output=out, cost_usd=0.05, duration_s=0.1, model="fake")


def test_entry_points_are_the_maps_and_a_read_gives_changed_clauses(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    fake = Fake()
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=fake)
    assert fake.calls == 1
    e = rec["entry_points"][0]
    assert e["entry"] == "entry:shop/POST /orders"       # base.entry_id: the id archmap.json gives the same route
    assert e["status"] == "read" and e["clauses"][0]["part"] == "checks" and e["clauses"][0]["check"] == ["ok"]
    assert rec["shown"] and rec["rule"]["changed_clauses"] == 1
    assert C.comment_line(rec).startswith("Logic: 1 entry point changed")


def test_small_change_is_not_a_logic_change_and_costs_nothing(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS.replace("400", "401")})
    fake = Fake()
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=fake)
    assert fake.calls == 0 and not rec["shown"] and "a logic change needs 5" in rec["why"]
    assert C.comment_line(rec) == ""
    assert brief.logic_line({"logic": C.summary(rec)}) == []


def test_no_changed_clause_means_no_logic_change(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})

    class Same(Fake):
        def run(self, prompt, schema, cwd, **kw):
            got = super().run(prompt, schema, cwd, **kw)
            for b in got.output["entry_points"]:
                b["checks"] = [dict(b["checks"][0], change="same", before="x", after="x", after_at=["app/orders.py:9"])]
            return got
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=Same())
    assert not rec["shown"] and "no change in behaviour" in rec["why"]


def test_mechanical_checks(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})

    class Bad(Fake):
        def run(self, prompt, schema, cwd, **kw):
            got = super().run(prompt, schema, cwd, **kw)
            b = got.output["entry_points"][0]
            b["checks"] += [{"change": "added", "before": "", "after": "invented", "before_at": [], "after_at": ["app/orders.py:900"]},
                            {"change": "changed", "before": "a", "after": "b", "before_at": [], "after_at": ["app/routes.py:9"]},
                            {"change": "same", "before": "s", "after": "s", "before_at": [], "after_at": ["app/orders.py:12"]}]
            return got
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=Bad())
    cs = rec["entry_points"][0]["clauses"]
    assert "invented" not in [c["after"] for c in cs]            # a line that does not exist: never shown
    by = {c["after"]: c["check"] for c in cs}
    assert by["b"] == ["cites no changed line"]
    assert by["s"] == ["marked same, cites a changed line"]
    nd = {x["at"]: x["why"] for x in rec["not_described"]}
    assert all(not a.startswith("app/orders.py:10") for a in nd)   # cited by the clause: not listed


def test_an_added_import_does_not_ask_again(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    fake = Fake()
    first = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=fake)
    (root / "app/orders.py").write_text("import logging\n" + ORDERS2)
    git(root, "commit", "-qam", "import")
    again = C.compute(root, "HEAD~2", "HEAD", cache=tmp_path / "c", runner=fake)
    assert fake.calls == 1 and again["model"]["cached"] == 1
    a, b = first["entry_points"][0]["clauses"][0], again["entry_points"][0]["clauses"][0]
    assert int(b["after_at"][0].rsplit(":", 1)[1]) == int(a["after_at"][0].rsplit(":", 1)[1]) + 1   # put back at its new place
    assert any(x["why"] == "imports only" for x in again["not_described"])
    assert C.review_key(first["entry_points"][0]) == C.review_key(again["entry_points"][0])
    (root / "app/orders.py").write_text("import logging\n" + ORDERS2.replace('"no items"}, 422', '"empty"}, 400'))
    git(root, "commit", "-qam", "edit")
    third = C.compute(root, "HEAD~3", "HEAD", cache=tmp_path / "c", runner=fake)
    assert fake.calls == 2                                           # the entry point's code changed: asked again


def test_not_read_without_a_model(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", use_model=False)
    e = rec["entry_points"][0]
    assert e["status"] == "not read" and not e["clauses"] and e["changed_lines"]["app/orders.py"]
    assert rec["shown"] and not rec["model"]["read"] and rec["rule"]["changed_clauses"] == 0
    assert "not read" in C.comment_line(rec)
    assert rec["mismatches"] == []


def test_unread_language_and_no_entry_point(tmp_path):
    lib = "def helper(x):\n    if x:\n        return x + 1\n    return 0\n"
    lib2 = "def helper(x):\n    if x and x > 2:\n        return x + 2\n    if x < 0:\n        raise ValueError(x)\n    return abs(x)\n"
    root = repo(tmp_path, {"lib/util.py": lib2, "web/Card.svelte": "<script>\nif (a) { go(b) }\n</script>\n"},
                before={"lib/util.py": lib, "web/Card.svelte": "<script>\n</script>\n"})
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=Fake())
    assert rec["entry_points"] == [] and rec["by_function"]["label"].startswith("no entry point known: helper")
    assert rec["not_read"][0]["files"] == ["web/Card.svelte"] and ".svelte" in rec["not_read"][0]["why"]
    assert any(x["at"].startswith("web/Card.svelte") and x["why"] == "language not read (.svelte)" for x in rec["not_described"])


def test_comparison_flags_point_at_clauses(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    flags = [{"kind": "unstated", "text": "Refuses empty orders.", "clause": "E1.C1", "weight": "check"},
             {"kind": "unstated", "text": "Invented.", "clause": "E9.C9", "weight": "write"},
             {"kind": "not_in_code", "text": "Says it sends mail.", "quote": "sends a mail", "weight": "call"},
             {"kind": "not_in_code", "text": "Quote not there.", "quote": "deletes the user", "weight": "write"},
             {"kind": "unstated", "text": "Wording.", "clause": "E1.C1", "weight": "wording"}]
    stated, how = C.stated_text("Orders", "This sends a mail to the user.")
    partial = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "p", runner=Fake(flags=flags), stated=stated, stated_how=how)
    assert [m["kind"] for m in partial["mismatches"]] == ["unstated", "unstated"] and partial["not_in_code_held"] == 2   # lines not read
    fake = Fake(flags=flags, rest="app/orders.py:1-30")
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=fake, stated=stated, stated_how=how)
    again = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=fake, stated=stated, stated_how=how)
    assert fake.calls == 2 and again["mismatches"] == rec["mismatches"]        # nothing changed: nothing asked again
    got = [(m["kind"], m["text"]) for m in rec["mismatches"]]
    assert got == [("unstated", "Refuses empty orders."), ("unstated", "Wording."), ("not_in_code", "Says it sends mail.")]
    assert rec["mismatches"][0]["entry"] == "entry:shop/POST /orders" and rec["mismatches"][0]["at"].startswith("app/orders.py:")
    assert C.comment_line(rec, "u") == "Logic: 1 entry point changed · 2 changes the description doesn't mention · 1 stated but not found in the code · [view](u)"


def test_record_against_the_schema(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    rec = json.loads(json.dumps(C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=Fake())))
    d = SCHEMA["$defs"]
    for k in d["logic_part"]["required"]:
        assert k in rec, k
    assert set(rec) <= set(d["logic_part"]["properties"]), set(rec) - set(d["logic_part"]["properties"])
    for e in rec["entry_points"]:
        assert set(d["logic_entry"]["required"]) <= set(e) and set(e) <= set(d["logic_entry"]["properties"])
        for c in e["clauses"]:
            assert set(d["logic_clause"]["required"]) <= set(c) and set(c) <= set(d["logic_clause"]["properties"])
            assert c["part"] in d["logic_clause"]["properties"]["part"]["enum"]


def test_one_comment_line_among_the_count_lines():
    s = {"items": [{"id": "q_1"}], "strip": {}, "recorded": {"query": {"rows": 1, "limits": 1}},
         "logic": {"shown": True, "read": True, "entries": 2, "touched": 3, "unstated": 1, "not_in_code": 0, "why": "", "by_function": False}}
    lines = brief.section(s)
    hits = [x for x in lines if x.startswith("Logic:")]
    assert hits == ["Logic: 2 entry points changed · 1 change the description doesn't mention · [view](codecop:change#logic)"]
    assert lines.index(hits[0]) == len(lines) - 1
    assert [x for x in brief.section({**s, "items": []}) if x.startswith("Logic:")] == hits    # also when nothing is to prove
    assert not [x for x in brief.section({**s, "logic": {**s["logic"], "shown": False}}) if x.startswith("Logic:")]
    assert brief.unlink("\n".join(hits)) == "Logic: 2 entry points changed · 1 change the description doesn't mention"


def test_review_key_follows_code_not_words():
    e = {"clauses": [{"part": "checks", "change": "added", "code_hash": "aa"}, {"part": "reads", "change": "same", "code_hash": "bb"}]}
    reworded = {"clauses": [dict(e["clauses"][0], after="other words"), dict(e["clauses"][1], code_hash="cc")]}
    assert C.review_key(e) == C.review_key(reworded)
    assert C.review_key(e) != C.review_key({"clauses": [dict(e["clauses"][0], code_hash="ab")]})
    assert C.review_key({"clauses": [e["clauses"][1]]}) == ""


def test_write_back_and_reuse_as_the_base_side(tmp_path):
    from codecop.archmap.model import Map
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    rec = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c", runner=Fake())
    m = Map(repo="shop", commit=rec["head"])
    m.add({"id": "entry:shop/POST /orders", "type": "entry", "kind": "endpoint", "name": "POST /orders", "trigger": {}, "reads": [],
           "effects": [], "logic": [], "at": "app/routes.py:8"})
    path = tmp_path / "archmap.json"
    m.save(path)
    assert C.write_back(path, rec) == 1
    stored = Map.load(path).things["entry:shop/POST /orders"]["behaviour"]
    assert stored["commit"] == rec["head"] and stored["clauses"][0]["c"] == "behaviour" and stored["clauses"][0]["code_hash"]
    from codecop.archmap.export import lines as export_lines
    shown = "\n".join(export_lines(Map.load(path), "clauses", only={"entry:shop/POST /orders"}))      # `arch entry`
    assert "behaviour" in shown and "Refuses an order with no items with 422" in shown
    # the next change starts where this one ended: its base side is the stored behaviour while the cited code is the same
    more = ('        save("audit", {"user": user})\n        if user.startswith("test"):\n            return {"error": "test"}, 403\n'
            '        if len(items) > 100:\n            log("too many", user)\n            return {"error": "too many"}, 422\n')
    (root / "app/orders.py").write_text(ORDERS2.replace('        save("audit", {"user": user})\n', more))
    git(root, "commit", "-qam", "next")
    fake = Fake()
    nxt = C.compute(root, "HEAD~1", "HEAD", cache=tmp_path / "c2", runner=fake, archmap=path)
    assert nxt["map"]["used"] == 1 and "as recorded in the map at the base" in fake.prompts[0]
    assert C.write_back(path, {**rec, "dirty": True}) == 0          # a working tree is never written into the map


def test_statements_are_per_base(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    C.add_statement(root, "POST /orders", "now refuses empty orders", base="b1")
    C.add_statement(root, "POST /orders", "refuses empty orders with 422", base="b1")
    C.add_statement(root, "GET /x", "other base", base="b2")
    got = C.statements(root, "b1")
    assert [s["text"] for s in got] == ["refuses empty orders with 422"]
    with pytest.raises(ValueError):
        C.add_statement(root, "x", " ")
    stated, how = C.stated_text("T", "", got)
    assert "STATED BY THE AGENT" in stated and "agent's own statement" in how


def test_the_agent_s_statement_and_the_what_to_prove_line(tmp_path, monkeypatch):
    from codecop import mcpserver
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = repo(tmp_path, {})
    (root / "app/orders.py").write_text(ORDERS2)          # not committed: the working tree's change against main
    srv = mcpserver.Server(None, None, root=root, extended=True)

    def call(name, args):
        return srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]
    res = call("note", {"kind": "logic", "about": "entry:POST /orders", "text": "now refuses an order with no items (422)"})
    assert not res["isError"] and "optional" in res["content"][0]["text"]
    (row,) = C.statements(root, git(root, "rev-parse", "HEAD").strip())
    assert row["entry"] == "POST /orders" and row["text"] == "now refuses an order with no items (422)"
    assert not (root / ".codecop-learnings").exists()                     # never a note in the checkout
    got = call("what_to_prove", {})["content"][0]["text"]
    assert [ln for ln in got.splitlines() if ln.startswith("Logic change:")] == [
        "Logic change: 6 changed lines of logic; `codecop arch change` shows what each entry point did before and does now."]
    (root / "app/orders.py").write_text(ORDERS)
    assert "Logic change:" not in call("what_to_prove", {})["content"][0]["text"]


def test_pr_logic_matches_both_commits_and_keeps_changed_code_references(tmp_path):
    root = repo(tmp_path, {"app/orders.py": ORDERS2})
    base = git(root, "rev-parse", "HEAD~1").strip()
    head = git(root, "rev-parse", "HEAD").strip()
    read = C.run_local(root, base, head, runner=Fake())
    detail = C.pr_details(root, base, head)
    assert "Refuses an order with no items with 422" in detail and "app/orders.py:" in detail
    assert "Refuses an order" not in C.pr_details(root, head, head)
    C.save({**read, "dirty": True}, C.local_dir(root) / "results" / f"{head}.json")
    # Clear the independent cache of per-clause answers to exercise the static fallback.
    (C.local_dir(root) / "answers.json").unlink()
    static = C.pr_details(root, base, head)
    assert "static analysis" in static and "Refuses an order" not in static
    C.save(read, tmp_path / C.FILE)
    assert C.pr_details(root, base, head, tmp_path) == detail
    read["entry_points"][0]["clauses"][0]["after"] = "password=hunter2"
    assert "hunter2" not in C._pr_logic(read)
