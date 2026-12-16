"""Onboarding evidence, input invalidation and independent package replays."""
import json
from types import SimpleNamespace

import pytest

from codecop import generalhunt, generalpackage, generalprove, onboarding, scenario_memory, verification


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    root = tmp_path / "app"
    root.mkdir()
    (root / "app.py").write_text("def count(items): return len(items) or 1\n")
    (root / "pyproject.toml").write_text('[project]\nname = "app"\n')
    tests = root / "tests"
    tests.mkdir()
    (tests / "conftest.py").write_text("def make_order():\n    return 'private-value'\n")
    (tests / "test_app.py").write_text("assert count([]) == 0\n")
    return root


def test_setup_refresh(repo, tmp_path):
    (repo / "tests/credentials.py").write_text("private-value")
    (repo / "tests/fixture.py").symlink_to(repo / "tests/conftest.py")
    (repo / "tests/.hidden.py").write_text("private-value")
    data = verification.prepare(repo)
    assert data == onboarding.state(repo)["verification"]
    assert data["setup"] == ["tests/conftest.py"]
    assert data["test"] == ["tests/test_app.py"]
    assert "private-value" not in json.dumps(data)
    assert "make_order:1" in verification.context(data, "app.py")
    (repo / "tests/conftest.py").write_text("def make_payment(): pass\n")
    (repo / "tests/test_app.py").unlink()
    current = verification.prepare(repo)
    assert "make_payment:1" in verification.context(current)
    assert "make_order" not in str(current) and not current["test"]
    assert "1 manifest" in verification.summary(current)


def test_planning(repo, tmp_path):
    onboarding.save(repo, {"key": "product"}, "Manages order returns")
    out = tmp_path / "out"
    out.mkdir()
    rel = {"column": "order_id", "parent": "orders", "parent_column": "id", "checked": 3,
           "enforced": True, "orphans": 0, "mismatched": 0}
    tables = [{"name": "orders", "ok": True}, {"name": "refunds", "ok": True, "relations": [rel]}]
    (out / "bench.json").write_text(json.dumps({"engine": "sqlite", "scales": [{"tables": tables}]}))
    text = verification.planning(repo, out, {"function_at": "app.py:1"})
    assert "make_order:1" in text and "tests/test_app.py" in text and "Manages order returns" in text
    assert "refunds(order_id) -> orders(id)" in text
    assert "private-value" not in text


LEAD = {"id": "G1", "title": "count of empty list", "function_at": "app.py:1", "pass": "general",
        "vertical": "logic", "trigger": "count an empty list"}
ANSWER = {"route": "package", "file": "app.py", "driver": "from app import count\ndef scenario(case): return count(case)",
          "cases": [{"case": "[]", "expected": "0", "intent": "tests/test_app.py:1"},
                    {"case": "[0]", "expected": "1", "control": True}], "fix": [{"old": "or 1", "new": ""}]}


def seed(repo):
    record = {"answer": ANSWER, "model": "test", "measured": {"ok": True}, "cost_usd": 4, "calls": 2,
              "verdict": "reproduced", "reproduced": True, "review": {"verdict": "FAITHFUL"}}
    record["deps"] = generalprove._deps(repo, LEAD, record)
    scenario_memory.remember(repo, LEAD, record)
    return record


@pytest.mark.parametrize("file", ["app.py", "tests/test_app.py", "pyproject.toml", "other.py"])
def test_stale_recipe(repo, file):
    seed(repo)
    recipe = scenario_memory.recall(repo, LEAD)
    assert recipe["deps"] == generalprove._deps(repo, LEAD, recipe)
    assert scenario_memory.recall(repo, {**LEAD, "trigger": "different"}) is None
    assert scenario_memory.recall(repo.parent, LEAD) is None
    (repo / file).write_text("# changed\n")
    assert recipe["deps"] != generalprove._deps(repo, LEAD, recipe)
    assert LEAD["trigger"] in scenario_memory.lessons(repo, ["app.py"])
    assert not scenario_memory.lessons(repo, ["else.py"])


@pytest.mark.parametrize("env", ["CODECOP_HOSTED", "CODECOP_SANDBOX_NETWORK"])
def test_hosted_isolation(repo, monkeypatch, env):
    seed(repo)
    monkeypatch.setenv(env, "1")
    assert not scenario_memory.recall(repo, LEAD)
    assert not scenario_memory.lessons(repo, ["app.py"])
    verification.prepare(repo)
    monkeypatch.delenv(env)
    assert "verification" not in onboarding.state(repo)


@pytest.mark.parametrize("fresh", [False, True, {"app.py"}, {"G1"}, {"other.py"}])
def test_replays_without_trusting_result(repo, tmp_path, monkeypatch, fresh):
    seed(repo)
    calls = []

    def prove(lead, root, out_dir, runner, purse, st, previous, **kwargs):
        calls.append(previous)
        return {"lead": lead["id"], "verdict": "could_not_build"}

    monkeypatch.setattr(generalprove, "pick", lambda *args: ([LEAD], {}))
    monkeypatch.setattr(generalprove, "prove_one", prove)
    doc = generalprove.run(repo, tmp_path / "new", None, generalhunt.settings_of({}), fresh=fresh)
    assert not next(iter(doc["leads"].values()))["reproduced"]
    if fresh and fresh != {"other.py"}:
        assert calls == [None]
    else:
        recipe, = calls
        assert recipe["scenario_replayed"]
        assert recipe["answer"]["driver"] == ANSWER["driver"] and not recipe["answer"]["fix"]
        assert not ({"review", "measured", "verdict", "calls", "cost_usd"} & recipe.keys())


def test_trigger_requires_new_review(repo, tmp_path, monkeypatch):
    seed(repo)
    requests = []

    class Runner:
        def run(self, prompt, schema, root, **kwargs):
            requests.append(schema)
            return SimpleNamespace(output={"verdict": "UNSURE", "repair": "ABSENT", "differences": []},
                                   model="independent", cost_usd=0.1)

    def run(ex, root, lead, ans, st, say):
        return {}, [], {"ok": True, "verdict": {"bug_shown": True, "repair_attempted": False},
                        "rows": [{"before": 1, "expected": 0}, {"before": 1, "expected": 1, "control": True}]}

    monkeypatch.setattr(generalprove, "pick", lambda *args: ([LEAD], {}))
    monkeypatch.setattr(generalpackage, "run", run)
    doc = generalprove.run(repo, tmp_path / "new", Runner(), generalhunt.settings_of({}))
    rec = next(iter(doc["leads"].values()))
    assert requests == [generalprove.REVIEW_SCHEMA]
    assert rec["scenario_replayed"] and rec["verdict"] == "set_aside" and not rec["reproduced"]


@pytest.mark.sandbox
@pytest.mark.parametrize("extension", ["js", "mjs", "cjs"])
@pytest.mark.parametrize("emitted", [False, True])
def test_node_relative_import_resolution(tmp_path, extension, emitted):
    from codecop.exec import Exec
    root = tmp_path / "source"
    root.mkdir()
    (root / "package.json").write_text('{"type":"module"}')
    (root / "app.ts").write_text("import delta from './sub.ts#instance';\nexport function count(x: number) {return x + delta}")
    (root / "sub.ts").write_text(f"import delta from './delta.{extension}'; export default delta;")
    cjs = extension == "cjs"
    prefix = "module.exports = " if cjs else "export default "
    (root / ("delta." + extension.replace("js", "ts"))).write_text(prefix + "1;")
    if emitted:
        (root / ("delta." + extension)).write_text(prefix + "2;")
    lead = {"id": "G1", "function_at": "app.ts:2"}
    answer = {"file": "app.ts", "route": "package",
              "driver": "import {count} from '/work/in/repo/app.ts'; export function scenario(x) {return count(x)}",
              "cases": [{"case": "1", "expected": "3" if emitted else "2"}, {"case": "2", "control": True}]}
    ex = Exec(tmp_path / "source", tmp_path / "out")
    _, issues, result = generalpackage.run(ex, root, lead, answer, generalhunt.settings_of({}))
    assert not issues and result["ok"], (issues, result)
    assert not result["verdict"]["bug_shown"] and result["target_execution"]["scope"] == "function"


def test_setup_notes_obey_change_scope_and_explicit_settings(repo, tmp_path):
    onboarding.save(repo, {"key": "product"}, "Manual product fact")
    out = tmp_path / "external"
    out.mkdir()
    assert "Manual product fact" in verification.knowledge(repo, out, [])
    (out / "rank.json").write_text(json.dumps({"scope": {"mode": "changed_since"}}))
    assert not verification.knowledge(repo, out, [])
    (out / "rank.json").unlink()
    (repo / "codecop.toml").write_text("[learnings]\nenabled = false\n")
    assert not verification.knowledge(repo, out, [])


def test_replay_lower_execution_level(repo, monkeypatch):
    seed(repo)
    recipe = scenario_memory.recall(repo, LEAD)
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "snippets")
    assert recipe["deps"] != generalprove._deps(repo, LEAD, recipe)


def test_invalid_setup_and_broken_results_are_excluded(repo):
    for status in ["not_reviewed", "set_aside", "could_not_build", "owner_question"]:
        record = {"verdict": status, "answer": ANSWER, "measured": {"ok": True}, "deps": "invalid"}
        scenario_memory.remember(repo, LEAD, record)
        assert not scenario_memory.recall(repo, LEAD)
    assert not scenario_memory.lessons(repo, ["app.py"])


@pytest.mark.sandbox
@pytest.mark.parametrize("call", [True, False])
def test_go_public_api_can_reach_indirect_package(tmp_path, call):
    from codecop.exec import Exec
    root = tmp_path / "app"
    (root / "pricing").mkdir(parents=True)
    (root / "go.mod").write_text("module example.org/app\n\ngo 1.21\n")
    (root / "pricing/price.go").write_text("package pricing\nfunc Amount(x int) int {return x+1}")
    (root / "api.go").write_text('package app\nimport "example.org/app/pricing"\n'
                                'func Quote(x int) int {return pricing.Amount(x)}\nfunc Skip(x int) int {return x+1}')
    lead = {"id": "G1", "function_at": "pricing/price.go:2"}
    method = "Quote" if call else "Skip"
    answer = {"file": "pricing/price.go", "route": "package",
              "driver": 'import ("example.org/app"; "encoding/json")\n'
                        'func scenario(c json.RawMessage) any {var x int; json.Unmarshal(c,&x); return app.' + method + '(x)}',
              "cases": [{"case": "1", "expected": "2"}, {"case": "2", "expected": "3", "control": True}]}
    _, issues, result = generalpackage.run(Exec(root, tmp_path / "out"), root, lead, answer, generalhunt.settings_of({}))
    assert not issues and result["ok"] == call, (issues, result)
    if not call:
        assert result["code"] == "target_not_reached"


@pytest.mark.parametrize("source,decl,test,body", [
    ("app.py", "def lookup(x): return x", "test_app.py",
     "def test_lookup():\n    obj = setupOrder('private-value')\n    obj.lookup(2)"),
    ("app.go", "package app\nfunc (s *Store) lookup() {}", "app_test.go",
     'package app\nfunc TestLookup(t *testing.T) { s := setupOrder("private-value"); s.lookup() }'),
    ("app.ts", "export const lookup = x => x", "app.test.ts",
     "it('private-value', () => { const x = setupOrder(1); lookup(x) })"),
    ("App.java", "class App { int lookup() {return 0;} }", "AppTest.java",
     'class AppTest { @Test void check() { App a = setupOrder("private-value"); a.lookup(); } }'),
    ("app.rs", "fn lookup() {}", "app.rs",
     '#[test]\nfn check() { setupOrder("private-value"); lookup(); }'),
])
def test_template_calls(repo, tmp_path, source, decl, test, body):
    path = source if test == source else "tests/" + test
    (repo / source).write_text(decl)
    (repo / path).write_text(decl + "\n" + body if path == source else body)
    reads = []
    text = verification.planning(repo, tmp_path, {"function_at": f"{source}:{len(decl.splitlines())}"}, reads=reads)
    assert path in reads and '"target": "lookup"' in text and "setupOrder" in text
    assert "private-value" not in text


def test_template_ignores_text_and_wrong_scope(repo, tmp_path):
    (repo / "tests/test_app.py").write_text("def helper(): count()\ndef test_count():\n    print('count()')")
    assert "Possible test templates" not in verification.planning(repo, tmp_path, LEAD)


def test_excluded_go_file_does_not_retry(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(generalpackage, "run", lambda *a: ({}, [], {
        "ok": False, "code": "go_target_excluded", "detail": "Go target excluded by native build constraints"}))
    monkeypatch.setattr(generalprove, "_ask", lambda *a, **kw: pytest.fail("unnecessary driver retry"))
    lead = {**LEAD, "function_at": "main.go:2"}
    (repo / "main.go").write_text("package main\nfunc main() {}")
    rec = generalprove.prove_one(lead, repo, tmp_path, None, None, generalhunt.settings_of({}), {"answer": ANSWER})
    assert rec["verdict"] == "could_not_build" and "excluded" in rec["why"]


def test_template_hint_invalidation(repo, tmp_path):
    test = repo / "tests/test_app.py"
    test.write_text("def test_other(): count([])\ndef test_count(): count([])\n")
    reads = []
    text = verification.planning(repo, tmp_path, LEAD, reads=reads)
    assert '"start": 2' in text
    ans = {**ANSWER, "cases": [{"case": "[]", "expected": "0"}]}
    record = {"answer": ans, "reads": reads, "verdict": "not_reproduced", "measured": {"ok": True}}
    record["deps"] = generalprove._deps(repo, LEAD, record)
    scenario_memory.remember(repo, LEAD, record)
    recipe = scenario_memory.recall(repo, LEAD)
    assert recipe["reads"] == ["tests/test_app.py"]
    assert recipe["deps"] == generalprove._deps(repo, LEAD, recipe)
    test.unlink()
    assert recipe["deps"] != generalprove._deps(repo, LEAD, recipe)


def test_root_node_entry_and_anonymous_callback(repo, tmp_path):
    (repo / "index.js").write_text("export default function compute(x) {return x}")
    (repo / "test.js").write_text("test('private-value', t => { t.is(compute(1), 1) })")
    text = verification.planning(repo, tmp_path, {"function_at": "index.js:1"})
    assert '"test": "test.js"' in text and '"target": "compute"' in text and "private-value" not in text


@pytest.mark.parametrize("line", [2, 3, 4, 5])
def test_assigned_method_uses_exact_receiver_even_in_nested_helper(repo, line):
    from codecop import trial_templates
    (repo / "index.js").write_text(
        "const api = x => x;\napi.wrap = fn => {\n  const run = x => fn(x);\n  return run;\n};")
    (repo / "test.js").write_text(
        "test('other', () => other.wrap(fn));\ntest('free', () => wrap(fn));\ntest('right', () => api.wrap(fn));")
    result, = trial_templates.examples(repo, "index.js", line, ["test.js"])
    assert result["line"] == 3 and result["target"] == "api.wrap"


def test_concurrent_package_templates_have_independent_parsers(repo):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from codecop import trial_templates
    from codecop.archmap import slice as syntax
    from codecop.kinds.regex import extract

    (repo / "index.js").write_text("export function compute(x) {return x}")
    (repo / "test.js").write_text("test('value', () => compute(1))\n" * 1500)
    ready = Barrier(4, timeout=10)

    def check(_):
        parser = syntax.parser("tsx")
        ready.wait()
        template, = trial_templates.examples(repo, "index.js", 1, ["test.js"])
        assert template["target"] == "compute"
        return parser, extract.parser("ts")

    with ThreadPoolExecutor(max_workers=4) as pool:
        parsers = list(pool.map(check, range(4)))
    for group in zip(*parsers):
        assert len({id(p) for p in group}) == 4


def test_template_prioritizes_relevant_behavior(repo):
    from codecop import trial_templates
    (repo / "index.js").write_text("export function save(x) {return x}")
    (repo / "test.js").write_text("test('ordinary', () => save(1));\ntest('queued rejection', () => save(2));")
    hint, = trial_templates.examples(repo, "index.js", 1, ["test.js"], trigger="queued rejection")
    assert hint["line"] == 2


def test_planning_survives_unavailable_parser(repo, tmp_path, monkeypatch):
    from codecop import trial_templates
    def unavailable(*args, **kwargs):
        raise RuntimeError("parser unavailable")
    monkeypatch.setattr(trial_templates, "examples", unavailable)
    assert "control" in verification.planning(repo, tmp_path, LEAD)
