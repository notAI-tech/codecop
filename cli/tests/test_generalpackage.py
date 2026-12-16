"""A real module is used only at functions level, with a bounded source copy."""
from __future__ import annotations

import json

import pytest

from codecop import exec as X
from codecop import generalpackage as package


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("from calc import adjusted\ndef shipping(x): return adjusted(x)\n")
    (root / "calc.py").write_text("def adjusted(x): return x if x > 0 else 9\n")
    ld = {"id": "X1", "function_at": "app.py:2"}
    ans = {"file": "app.py", "route": "package", "driver": "from app import shipping\ndef scenario(case): return shipping(case)",
           "cases": [{"case": "0", "expected": "0"}, {"case": "1", "control": True, "expected": "1"}]}
    return X.Exec(root, tmp_path / "out"), root, ld, ans, {"general_max_cases": 5}


def test_levels(project):
    ex, root, ld, ans, st = project
    assert package.eligible(ex, root, ld)
    for ex.level in ("replay", "snippets"):
        assert not package.eligible(ex, root, ld)
        assert package.run(*project)[1]
        assert ex.run(op="probe", plan={"package": True}, snippet="", imports=[])["reason"] == "exec_level"
        assert ex.run(op="probe", plan={}, snippet="", imports=[], extra_files={"repo/a.py": ""})["reason"] == "exec_level"
    assert ex.runs == 0


def test_copy_and_optional_fix(project, monkeypatch):
    ex, root, ld, ans, st = project
    (root / "pyproject.toml").write_text('[project]\ndependencies=["pytest==8", "example @ file:///tmp", "test; python_version"]')
    (root / "secrets.py").write_text("withheld")
    (root / "key.pem").write_text("withheld")
    (root / ".hidden.py").write_text("withheld")
    (root / "link.py").symlink_to(root / "calc.py")
    (root / "folder").symlink_to(root.parent, target_is_directory=True)
    (root.parent / "outside.py").write_text("withheld")
    (root.parent / "requirements.txt").write_text("external==1")
    (root / "requirements.txt").symlink_to(root.parent / "requirements.txt")
    assert not X.pins(root).get("external")
    assert not package.eligible(ex, root, {**ld, "function_at": "folder/outside.py:1"})
    assert not package.eligible(ex, root, {**ld, "function_at": "../outside.py:1"})
    assert not package.eligible(ex, root, {**ld, "function_at": "link.py:1"})
    runs = []
    monkeypatch.setattr(ex, "run", lambda **kwargs: runs.append(kwargs) or {"ok": False})
    ans["fix"] = [{"file": "../outside.py", "old": "withheld", "new": "x"}]
    meta, issues, m = package.run(*project)
    assert not issues and meta["repair_problem"] and not m["ok"]
    assert len(runs) == 1
    r = runs[0]
    assert r["imports"] == ["pytest"] and r["proof_level"] == "function"
    assert sorted(r["extra_files"]) == ["codecop_snippet_old.py", "repo/app.py", "repo/calc.py"]
    assert "withheld" not in json.dumps(r)
    assert "from calc" not in json.dumps(meta)


@pytest.mark.parametrize("bad", [
    {"stand_ins": [{"name": "nope"}]}, {"prelude": "x"}, {"stubbed": ["x"]}, {"file": "other.py"},
    {"driver": "import app\ndef scenario(case):\n    app.shipping = lambda _: 1\n    return app.shipping(case)"},
    {"cases": [{"case": "0", "expected": "1"}]}, {"cases": [{"case": "1", "control": True}, {"case": "9"}]},
])
def test_unfaithful_spec(project, bad):
    project[3].update(bad)
    assert package.run(*project)[1]
    assert project[0].runs == 0


@pytest.mark.sandbox
@pytest.mark.parametrize("lang", ["python", "node", "go"])
def test_sandbox(project, lang):
    ex, root, ld, ans, st = project
    if lang == "go":
        (root / "go.mod").write_text("module example.org/shipping\n\ngo 1.22\n")
        (root / "app.go").write_text("package shipping\nfunc Cost(x int) int { return adjusted(x) }")
        (root / "calc.go").write_text("package shipping\nfunc adjusted(x int) int { if x > 0 {return x}; return 9 }")
        ld["function_at"] = "app.go:2"
        ans.update(file="app.go", driver='import ("encoding/json"; "example.org/shipping")\n'
                   "func scenario(c json.RawMessage) any {var x int; json.Unmarshal(c, &x); return shipping.Cost(x)}")
    elif lang == "node":
        (root / "package.json").write_text('{"type":"module"}')
        (root / "app.ts").write_text("import {adjusted} from './calc.ts'; export function cost(x:number){return adjusted(x)}")
        (root / "calc.ts").write_text("export function adjusted(x:number){return x > 0 ? x : 9}")
        ld["function_at"] = "app.ts:1"
        ans.update(file="app.ts", driver="import {cost} from '/work/in/repo/app.ts'; export function scenario(c){return cost(c)}")
    else:
        ans.update(fix=[{"file": "calc.py", "old": "else 9", "new": "else 0"}])
    meta, issues, m = package.run(*project)
    assert not issues, issues
    assert m["ok"], m
    assert [r["before"] for r in m["rows"]] == [9, 1]
    assert m["verdict"]["bug_shown"] and m["verdict"]["proven"] == (lang == "python")
    assert m["verdict"]["repair_attempted"] == (lang == "python")
    assert (root / "calc.py").read_text().endswith("else 9\n")
    assert all(json.loads(row)["level"] == "function" for row in (ex.out_dir / X.AUDIT_FILE).read_text().splitlines())


def test_source_identity(project):
    ex, root, ld, ans, st = project
    initial = package.source_identity(root, ld)
    assert initial != "unavailable"
    (root / "local.py").write_text("LOCAL = True")
    changed = package.source_identity(root, ld)
    assert changed != initial
    (root / "local.py").write_text("LOCAL = False")
    assert changed != package.source_identity(root, ld)
    (root / "local.py").unlink()
    (root / "secrets.py").write_text("LOCAL = True")
    assert initial == package.source_identity(root, ld)


@pytest.mark.sandbox
@pytest.mark.parametrize("lang", ["python", "node"])
def test_unloaded_target(project, lang):
    ex, root, ld, ans, st = project
    if lang == "node":
        (root / "app.js").write_text("export function cost(x){return x}")
        (root / "other.js").write_text("export function cost(x){return 2 * x}")
        ld["function_at"] = "app.js:1"
        ans.update(file="app.js", driver="import {cost} from '/work/in/repo/other.js'; export function scenario(c){return cost(c)}")
    else:
        ans.update(driver="from calc import adjusted\ndef scenario(case): return adjusted(case)")
    _, errors, m = package.run(*project)
    assert not errors
    assert not m["ok"] and m["code"] == "import_failed"


@pytest.mark.sandbox
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_agent_package_by_default(project, monkeypatch, tmp_path, provider):
    """Simulate only the model responses. Exercise the actual adapters, sandbox, and verdict."""
    import subprocess
    from codecop import agent, generalhunt, generalprove
    from codecop.prover import Purse

    _, root, lead, answer, _ = project
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "empty-config"))
    for key in ("CODECOP_CONFIG", "CODECOP_EXEC_LEVEL", "CODECOP_EXEC_FORK", "CODECOP_EXEC_PROVE"):
        monkeypatch.delenv(key, raising=False)
    (root / "contract.md").write_text("Shipping cost for zero units is zero.")
    answer["cases"][0]["intent"] = "contract.md:1"
    answer["notes"] = "Use both modules."
    responses = iter([answer, {"before_fidelity": "FAITHFUL", "oracle_fidelity": "FAITHFUL", "repair": "ABSENT"}])
    original_run = subprocess.run

    def respond(cmd, *args, **kwargs):
        if cmd[0] != provider:
            return original_run(cmd, *args, **kwargs)
        value = next(responses)
        event = ({"type": "result", "structured_output": value} if provider == "claude" else
                 {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(value)}})
        events = [event]
        if provider == "codex":
            events.append({"type": "turn.completed", "usage": {}})
        return subprocess.CompletedProcess(cmd, 0, stdout="".join(json.dumps(e) + "\n" for e in events), stderr="")

    monkeypatch.setattr(subprocess, "run", respond)
    runner = agent.RUNNERS[provider]()
    runner.repo_only = True
    assert X.policy(root)["level"] == "functions"
    rec = generalprove.prove_one(lead, root, tmp_path / "trial", runner, Purse(5, 1),
                                 generalhunt.settings_of(None), None, review_runner=runner)
    assert rec["verdict"] == "reproduced", rec.get("why")
    assert rec["built"]["files"] == ["app.py", "calc.py"]
    assert [row["before"] for row in rec["measured"]["rows"]] == [9, 1]


@pytest.mark.parametrize("statement,excluded", [
    ("from . import keys", True),
    ("from .keys import lookup", True),
    ("from . import helpers", False),
    ("from . import tokens", False),
])
def test_excluded_sibling_import(project, monkeypatch, statement, excluded):
    from codecop import generalhunt, generalprove

    ex, root, ld, ans, _ = project
    (root / "app.py").write_text(statement + "\ndef shipping(x): return x\n")
    (root / "keys.py").write_text("withheld")
    monkeypatch.setattr(generalprove, "measure", lambda *args: {"ok": False, "code": "import_failed"})
    st = {**generalhunt.settings_of({}), "general_prove_attempts": 1}
    result = generalprove.prove_one(ld, root, ex.out_dir, None, None, st, {"answer": ans})
    assert result["verdict"] == "could_not_build"
    for key in ("package_unavailable", "why"):
        assert ("private file filter" in result[key]) == excluded
    assert "keys.py" not in json.dumps(result) and "withheld" not in json.dumps(result)
