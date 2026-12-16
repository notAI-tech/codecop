from types import SimpleNamespace

from codecop.archmap import model, summarize
from codecop.verdicts import Answers


def tile(name, route="orders", file="sales.tsx", **extra):
    return {"name": name, "kind": "tile", "at": f"{file}:1", "file": file, "lines": [1, 2],
            "labels": [], "routes": [route], **extra}


def project(*groups):
    m = model.Map("app")
    m.product["components"] = {"pages": [
        {"page": f"/{i}", "name": f"page-{i}", "repo": "app", "blocks": blocks}
        for i, blocks in enumerate(groups)
    ]}
    for blocks in groups:
        for b in blocks:
            for r in b["routes"]:
                m.things[r] = {"name": r, "type": "entry", "reads": ["store"], "at": f"{r}.py:5"}
    return m


class Fake:
    def __init__(self, *responses):
        self.prompts = []
        self.responses = iter(responses)

    def run(self, prompt, *args, **kwargs):
        self.prompts.append(prompt)
        return SimpleNamespace(cost_usd=0, output={"blocks": next(self.responses)})


def test_priority_precedes_both_page_and_prompt_limits():
    tiles = [tile(f"Unnamed {i}", name_from="file") for i in range(14)]
    tiles += [tile("Average", client=[{"at": "sales.tsx:1", "expr": "total / count", "kind": "ratio"}]),
              tile("Subtotal", values={"orders": ["subtotal"]})]
    m = project([tile("Other")], tiles)
    agent = Fake([], [])
    stats = summarize.blocks_run(m, agent, None)
    assert stats["deferred"] == 2
    assert stats["planned"] == 15
    assert 'PAGE page-1' in agent.prompts[0]
    assert 'B1 [tile] "Average"' in agent.prompts[0]
    assert 'B2 [tile] "Subtotal"' in agent.prompts[0]
    assert tiles[0]["name"] == "Unnamed 0"


def test_so_many_routes_that_one_block_cannot_fit():
    m = project([tile(str(i), str(i)) for i in range(9)] + [tile("Additional", "1")])
    agent = Fake([])
    stats = summarize.blocks_run(m, agent, None)
    assert stats["deferred"] == 1
    assert 'routes: none' not in agent.prompts[0]
    assert 'B9 [tile] "Additional"' in agent.prompts[0]


def test_shared_component_asked_and_checked_once_then_replayed(tmp_path):
    (tmp_path / "sales.tsx").write_text("const total = data.amount;")
    answers = Answers(tmp_path)
    first, second = tile("Sales"), tile("Sales")
    m = project([first], [second])
    agent = Fake([{"block": "B1", "line": "Total revenue", "cites": ["R1"]}], [{"block": "B1", "verdict": "supported"}])
    stats = summarize.blocks_run(m, agent, answers)
    assert stats["duplicates"] == stats["blocks_asked"] == stats["calls"] == 1
    assert stats["lines"] == 2
    assert first["summary"] == second["summary"] and first["summary"] is not second["summary"]
    checks = summarize.blocks_check(m, agent, answers, roots={"app": tmp_path})
    assert checks["blocks"] == checks["duplicates"] == checks["calls"] == 1
    assert checks["kept"] == 2 and checks["unchecked"] == 0

    fresh = project([tile("Sales")], [tile("Sales", kind="chart")])
    assert summarize.blocks_run(fresh, agent, Answers(tmp_path))["reused"] == 2
    assert summarize.blocks_check(fresh, agent, Answers(tmp_path), roots={"app": tmp_path})["reused"] == 2
    assert len(agent.prompts) == 2


def test_different_source_or_route_needs_own_answer_and_cache_entry(tmp_path):
    def pages():
        return project([tile("Sales")], [tile("Sales", file="other.tsx")], [tile("Sales", route="returns")])

    agent = Fake(*[[{"block": "B1", "line": text, "cites": ["R1"]}] for text in ("Volume", "Net", "Returns")])
    assert summarize.blocks_run(pages(), agent, Answers(tmp_path))["calls"] == 3
    fresh = pages()
    assert summarize.blocks_run(fresh, agent, Answers(tmp_path))["reused"] == 3
    assert [p["blocks"][0]["summary"]["says"] for p in fresh.product["components"]["pages"]] == ["Volume", "Net", "Returns"]


def test_legacy_page_answers_are_read_without_new_call():
    from hashlib import sha256

    answers = Answers(None)
    legacy = ('{"f": [], "h": false, "k": "chart", "l": [], "n": "Sales", '
              '"r": [["orders", "  reads: store"]]}')
    key = answers.key(summarize.PAGE_STEP, sha256(legacy.encode()).hexdigest(), [], "5", summarize.PAGE_MODEL)
    answers.put(key, {"answer": {"line": "Total revenue", "cites": ["orders.py:5"], "rooted": True}})
    stats = summarize.blocks_run(project([tile("Sales")]), Fake(), answers)
    assert stats["reused"] == stats["lines"] == 1


def test_omitted_verdict_keeps_all_instances_unchecked(tmp_path):
    m = project([tile("Sales")], [tile("Sales")])
    agent = Fake([{"block": "B1", "line": "Revenue", "cites": ["R1"]}], [])
    summarize.blocks_run(m, agent, None)
    checks = summarize.blocks_check(m, agent, None, roots={"app": tmp_path})
    assert checks["calls"] == 1
    assert checks["unchecked"] == 2
    for p in m.product["components"]["pages"]:
        assert p["blocks"][0]["summary"]["unchecked"] == "not checked yet"
