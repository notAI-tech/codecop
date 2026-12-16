"""Exercise evidence through offline package calls, including misleading drivers."""

from __future__ import annotations

import pytest

from codecop import exec as X, generalpackage, package_target


def test_python_decorator_and_shift():
    text = "class A:\n    @classmethod\n    def f(cls):\n        return 1\n"
    assert package_target.markers("python", "src/a.py:4", {"before": text, "after": "import os\n" + text}) == {
        "before": 2, "after": 3,
    }
    assert package_target.markers("python", "src/a.py:3", {"before": text, "after": ""})["after"] < 0


def test_node_offsets_use_utf16_and_outer_function():
    text = "/*😀*/ export const f = (x: number[]) => x.map(n => n+1)"
    assert package_target.markers("node", "f.ts:1", {"before": text + ";\n"}) == {"before": len(text) + 1}


def test_file_level_fallback():
    assert package_target.markers("python", "mod.py:1", {"before": "import os\ndef f(): return 1"}) == {"before": 0}


@pytest.fixture(params=["python", "node"])
def project(tmp_path, monkeypatch, request):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    lang = request.param
    if lang == "python":
        name = "calc.py"
        code = "def other(x): return x\ndef fee(x): return x or 9"
        prelude = "from calc import fee, other\nfee(0)\ndef scenario(c): return "
    else:
        name = "calc.ts"
        code = "export function other(x:number){return x}\nexport const fee = (x:number) => x || 9"
        prelude = "import {fee, other} from '/work/in/repo/calc.ts'; fee(0); export async function scenario(c){return "
    (tmp_path / name).write_text(code)
    ld = {"id": "check", "function_at": name + ":2"}

    def run(expression, fix=None):
        driver = prelude + expression + ("" if lang == "python" else ";}")
        ans = {"file": name, "route": "package", "driver": driver, "fix": fix,
               "cases": [{"case": "0", "expected": "0"}, {"case": "1", "control": True, "expected": "1"}]}
        _, problems, result = generalpackage.run(X.Exec(tmp_path, tmp_path / "out"), tmp_path, ld, ans, {"general_max_cases": 3})
        assert not problems
        return result
    return lang, run


@pytest.mark.sandbox
@pytest.mark.parametrize("mode", ["import", "other", "skip_trigger", "skip_control"])
def test_rejects_unreached_target(project, mode):
    lang, run = project
    expression = {
        "import": "c", "other": "other(c)",
        "skip_trigger": "fee(c) if c else c" if lang == "python" else "c ? fee(c) : c",
        "skip_control": "c if c else fee(c)" if lang == "python" else "c ? c : fee(c)",
    }[mode]
    result = run(expression)
    assert not result["ok"] and result["code"] == "target_not_reached", result
    assert "trigger and control" in result["detail"] and "rows" not in result


@pytest.mark.sandbox
def test_valid_trigger_control_and_fix(project):
    lang, run = project
    result = run("fee(c)", [{"old": "9", "new": "0"}])
    assert result["ok"] and result["verdict"]["proven"], result
    assert result["target_execution"]["scope"] == "function"
    assert result["target_execution"]["cases"] == result["target_execution"]["repeats"] == 2


@pytest.mark.sandbox
def test_bad_repair_does_not_erase_baseline(project):
    lang, run = project
    old = "def fee(x): return x or 9" if lang == "python" else "export const fee = (x:number) => x || 9"
    new = "fee = other" if lang == "python" else "export const fee = other"
    result = run("fee(c)", [{"old": old, "new": new}])
    assert result["ok"] and result["verdict"]["bug_shown"] and not result["verdict"]["proven"], result
    assert result["runs"]["after"]["code"] == "target_not_reached"


@pytest.mark.sandbox
@pytest.mark.parametrize("call,valid", [("cost.Fee(x)", True), ("cost.Other(x)", False)])
def test_go_counter_excludes_initialization_and_neighbors(tmp_path, call, valid, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    (tmp_path / "go.mod").write_text("module example.org/cost\n\ngo 1.21\n")
    (tmp_path / "cost.go").write_text(
        "package cost\nvar Initial = Fee(7)\nfunc Fee(x int) int {\n // handling fee\n"
        " if x==0 {return 9}\n return x\n}\nfunc Other(x int) int {return x}"
    )
    ld = {"id": "go", "function_at": "cost.go:3"}
    driver = ('import ("encoding/json"; "example.org/cost")\n'
              'func scenario(c json.RawMessage) any {var x int; json.Unmarshal(c,&x); return ' + call + '}')
    ans = {"file": "cost.go", "route": "package", "driver": driver,
           "cases": [{"case": "0", "expected": "0"}, {"case": "1", "control": True, "expected": "1"}]}
    _, problems, result = generalpackage.run(X.Exec(tmp_path, tmp_path / "out"), tmp_path, ld, ans, {"general_max_cases": 3})
    assert not problems
    assert result["ok"] == valid, result
    if valid:
        assert result["target_execution"]["scope"] == "function" and result["verdict"]["bug_shown"]
    else:
        assert result["code"] == "target_not_reached"


@pytest.mark.sandbox
@pytest.mark.parametrize("mode", ["generator", "main", "excluded", "unreferenced"])
def test_go_native_build_selection(tmp_path, mode, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    (tmp_path / "go.mod").write_text("module example.org/app\n\ngo 1.21\n")
    (tmp_path / "app.go").write_text("package app\n//go:generate go run tool/build.go\n")
    (tmp_path / "tool").mkdir()
    path = {"unreferenced": "tool/unused.go", "excluded": "tool/build_windows.go"}.get(mode, "tool/build.go")
    header = "//go:build ignore\n\n" if mode in ("generator", "unreferenced") else ""
    (tmp_path / path).write_text(header + "package main\nfunc main() {}\nfunc cost(x int) int { if x==0 {return 9}; return x }")
    ld = {"id": "go", "function_at": f"{path}:{3 + header.count(chr(10))}"}
    driver = ('import "encoding/json"\n'
              'func scenario(c json.RawMessage) any {var x int; json.Unmarshal(c,&x); return cost(x)}')
    ans = {"file": path, "route": "package", "driver": driver,
           "cases": [{"case": "0", "expected": "0"}, {"case": "1", "control": True, "expected": "1"}]}
    _, problems, result = generalpackage.run(X.Exec(tmp_path, tmp_path / "out"), tmp_path, ld, ans, {"general_max_cases": 3})
    assert not problems
    if mode in ("generator", "main"):
        assert result["ok"] and result["verdict"]["bug_shown"], result
        assert result["target_execution"]["scope"] == "function"
    else:
        assert result["code"] == "go_target_excluded", result


@pytest.mark.parametrize("args,single", [
    ("", True), (" input output.go", True), (" extra.go input", False),
    (' "extra.go"', False), (" $EXTRA", False), (".txt", False),
])
def test_generator_input_boundary(args, single):
    files = {"cmd/build.go": "//go:build generate\n\npackage main\n",
             "start.go": f"//go:generate go run cmd/build.go{args}\npackage app\n"}
    assert generalpackage._go_generator("cmd/build.go", files) is single


@pytest.mark.sandbox
def test_private_go_source_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    (tmp_path / "go.mod").write_text("module example.org/app\n\ngo 1.21\n")
    (tmp_path / "token.go").write_text("package main\ntype token int")
    (tmp_path / "main.go").write_text("package main\nfunc main() {}\nfunc cost(x int) token {return token(x)}")
    ld = {"id": "go", "function_at": "main.go:3"}
    ans = {"file": "main.go", "route": "package",
           "driver": 'import "encoding/json"\nfunc scenario(c json.RawMessage) any {return cost(len(c))}',
           "cases": [{"case": "0", "expected": "1"}, {"case": "1", "control": True, "expected": "1"}]}
    meta, problems, result = generalpackage.run(X.Exec(tmp_path, tmp_path / "out"), tmp_path, ld, ans, {"general_max_cases": 3})
    assert not problems and "token.go" not in meta["files"]
    assert result["code"] == "import_failed" and "private file filter" in result["package_note"]
    assert "token" not in str(result)
