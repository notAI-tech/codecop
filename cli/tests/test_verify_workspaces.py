"""Cross-package verification through the real offline harness."""
from pathlib import Path

import pytest

from codecop import exec as X, generalpackage, godeps, nodedeps, pythondeps, workspaces


def write(root, path, text):
    file = root / path
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text(text)
    return file


def project(root, lang):
    if lang == "go":
        write(root, "go.work", "go 1.22\nuse (\n ./packages/app\n ./packages/common\n)\n")
        for package in ("app", "common"):
            write(root, f"packages/{package}/go.mod", f"module example.org/{package}\n\ngo 1.22\n")
        write(root, "packages/common/main.go", "package common\nfunc Value(x int) int { return x+1 }")
        target = "packages/app/app.go"
        write(root, target, 'package app\nimport "example.org/common"\nfunc Calc(x int) int {return common.Value(x)}')
        driver = ('import ("encoding/json"; "example.org/app")\n'
                  'func scenario(c json.RawMessage) any {var x int; json.Unmarshal(c,&x); return app.Calc(x)}')
    if lang == "python":
        write(root, "pyproject.toml", '[tool.uv.workspace]\nmembers = ["packages/*"]')
        write(root, "packages/app/pyproject.toml", '[project]\nname = "app"\ndependencies=["common"]')
        write(root, "packages/common/pyproject.toml", '[project]\nname = "common"')
        write(root, "packages/common/src/common.py", "def value(x): return x+1")
        target = "packages/app/src/app.py"
        write(root, target, "from common import value\ndef calc(x): return value(x)")
        driver = "from app import calc\ndef scenario(case): return calc(case)"
    if lang == "node":
        write(root, "package.json", '{"private":true,"workspaces":["packages/*"]}')
        write(root, "packages/app/package.json", '{"name":"app","type":"module","dependencies":{"@demo/common":"*"}}')
        write(root, "packages/common/package.json", '{"name":"@demo/common","type":"module","exports":"./index.js"}')
        write(root, "packages/common/index.js", "export const value = x => x+1")
        target = "packages/app/app.js"
        write(root, target, "import {value} from '@demo/common'; export const calc = x => value(x)")
        driver = "import {calc} from '/work/in/repo/packages/app/app.js';export function scenario(c){return calc(c)}"
    return {"function_at": target + ":1", "id": "workspace"}, {
        "file": target, "driver": driver,
        "cases": [{"case": "0", "expected": "0"}, {"case": "1", "control": True, "expected": "2"}],
    }


@pytest.mark.parametrize("lang", ["node", "go", "python"])
def test_members(tmp_path, lang):
    lead, answer = project(tmp_path, lang)
    assert generalpackage._base(tmp_path, lead) == tmp_path
    assert workspaces.members(tmp_path, lang) == [Path("packages/app"), Path("packages/common")]
    files = workspaces.sources(tmp_path, lang, 1 << 20)
    assert answer["file"] in files
    initial = generalpackage.source_identity(tmp_path, lead)
    assert initial != "unavailable"
    write(tmp_path, {"node": "package-lock.json", "python": "uv.lock", "go": "go.work.sum"}[lang], "# changed")
    assert initial != generalpackage.source_identity(tmp_path, lead)


def test_uv_workspace_pins(tmp_path):
    project(tmp_path, "python")
    write(tmp_path, "packages/common/pyproject.toml", '[project]\nname="common"\ndependencies=["idna>=3"]')
    write(tmp_path, "uv.lock", '[[package]]\nname="idna"\nversion="3.10"')
    assert pythondeps.resolve(tmp_path, dev=False) == ["-c idna==3.10", "idna>=3"]


def test_go_external_only(tmp_path):
    project(tmp_path, "go")
    write(tmp_path, "packages/app/go.mod", "module example.org/app\nrequire (\n example.org/common v0.0.0\n example.org/x v1.0.0\n)")
    mod, sums = godeps._metadata(tmp_path)
    assert b"example.org/common" not in mod and b"require example.org/x v1.0.0" in mod


def test_pnpm_staging(tmp_path):
    project(tmp_path, "node")
    write(tmp_path, "package.json", '{"private":true}')
    write(tmp_path, "pnpm-workspace.yaml", "packages:\n  - 'packages/*'\nother: ignored\n")
    write(tmp_path, "packages/app/package.json", '{"name":"app","scripts":{"install":"exit 9"},"dependencies":{"@demo/common":"workspace:*"}}')
    manager, package, files = nodedeps._inputs(tmp_path)
    staged = nodedeps._staged(nodedeps._packages(tmp_path, package, files), files)
    assert manager == "pnpm"
    assert b"scripts" not in staged["packages/app/package.json"]
    assert b"ignored" not in staged["pnpm-workspace.yaml"]


def test_bounds(tmp_path):
    root = tmp_path / "repo"
    project(root, "python")
    write(tmp_path, "outside/pyproject.toml", '[project]\nname="outside"')
    (root / "packages/link").symlink_to(tmp_path / "outside", target_is_directory=True)
    write(root, "pyproject.toml", '[tool.uv.workspace]\nmembers=["packages/*", "../*"]\nexclude=["packages/common"]')
    assert workspaces.members(root, "python") == [Path("packages/app")]
    assert workspaces.base(root, root / "packages/common", "python") == root / "packages/common"
    assert "packages/common/src/common.py" not in workspaces.sources(root, "python", 1 << 20)


@pytest.mark.sandbox
@pytest.mark.parametrize("lang", ["node", "go", "python"])
def test_real_members(tmp_path, monkeypatch, lang):
    root = tmp_path / "repo"
    lead, answer = project(root, lang)
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "0")
    ex = X.Exec(root, tmp_path / "out")
    meta, problems, measured = generalpackage.run(ex, root, lead, answer, {"general_max_cases": 4})
    assert not problems and measured["ok"], (problems, measured)
    assert [case["before"] for case in measured["rows"]] == [1, 2]
