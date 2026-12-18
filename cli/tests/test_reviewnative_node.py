"""Node adapter selection and staging. No project scripts run on the host."""
import json
import subprocess

import pytest

from codecop import nodedeps, reviewnative_node as node


def project(root, files):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    return root.resolve()


def test_native_type_stripping_and_workspace_imports(tmp_path):
    root = project(tmp_path, {
        "package.json": '{"private":true,"workspaces":["packages/*"],"devDependencies":{"eslint":"^9"}}',
        "package-lock.json": "{}",
        "packages/a/package.json": '{"name":"a","type":"module","scripts":{"test":"NEVER_RUN"}}',
        "packages/a/src/add.ts": "export const add = (n:number) => n + 1;",
        "packages/a/test/add.test.ts": 'import {test} from "node:test";\nimport {add} from "../src/add.js";\n'
                                       'test("adds", () => add(2));',
        "packages/a/test/other.test.ts": 'import {test} from "node:test"; test("other", () => {});',
        "packages/b/package.json": '{"name":"@org/b"}',
        "packages/b/src/cart.tsx": "export const Cart = () => <div />;",
        "packages/b/tsconfig.json": "{}",
        "other/package.json": '{"name":"other"}',
        "other/unused.ts": "throw new Error();",
        "test/fixtures/users.json": "[]",
        ".npmrc": "never",
    })
    row, = node.checks(root, ["packages/a/src/add.ts"])
    assert row["path"] == "packages/a/test/add.test.ts" and row["line"] == 3
    assert row["base"] == "." and row["member"] == "packages/a"
    assert row["members"] == ["packages/a", "packages/b"]
    assert row["runner"] == "node:test" and not row["dev"]
    files = node.sources(root, row, 4096)
    assert {"packages/b/src/cart.tsx", "packages/b/tsconfig.json", "packages/a/src/add.ts", row["path"]} <= files.keys()
    assert not ({"other/unused.ts", ".npmrc", "test/fixtures/users.json", "packages/a/test/other.test.ts"} & files.keys())
    script = node.launch(row)
    assert "NEVER_RUN" not in script and "node:test" in script and "--experimental-transform-types" in script
    assert nodedeps.runtime_empty(root) and nodedeps.needs_dev_retry(root, native=True)
    assert not nodedeps.needs_dev_retry(root)
    (root / "packages/b/package.json").write_text('{"dependencies":{"thing":"^1.0.0"}}')
    assert not nodedeps.runtime_empty(root) and not nodedeps.needs_dev_retry(root, native=True)
    with pytest.raises(ValueError):
        node.sources(root, row, 8)


@pytest.mark.parametrize(("runner", "test", "src"), [
    ("vitest", "src/Cart.spec.tsx", 'import {it} from "vitest"; it("renders", () => <div/>);'),
    ("jest", "tests/rates.ts", 'it("adds", () => expect(3).toBe(3));'),
    ("node:test", "test/add.cjs", 'const {test} = require("node:test"); test("adds", () => {});'),
])
def test_individual_package_and_runner(tmp_path, runner, test, src):
    root = project(tmp_path, {
        "web/package.json": json.dumps({"devDependencies": {runner: "1"}}),
        "web/" + test: src,
        "web/another.test.js": "// import {test} from 'node:test';",
        "web/app.ts": "export const n=3;",
    })
    row, = node.checks(root, ["web/" + test, "web/another.test.js"])
    assert row["runner"] == runner and row["selector"] == test
    assert row["dev"] == (runner != "node:test")
    assert row["base"] == "web" and row["member"] == "."
    assert test in node.sources(root, row, 2048)
    assert runner in node.launch(row)


def test_unsafe_paths_and_changed_package(tmp_path):
    root = project(tmp_path, {"test/a.test.js": 'require("node:test")', "package.json": "{}"})
    (root / "linked.test.js").symlink_to(root / "test/a.test.js")
    row, = node.checks(root, ["test/a.test.js", "linked.test.js", "../outside.test.js"])
    for edits in [{"selector": "../x.test.js"}, {"members": ["./sub"]}, {"member": "wrong"},
                  {"runner": "npm test"}, {"base": ".."}, {"selector": "a;bad.test.js"}]:
        with pytest.raises(ValueError):
            node.launch({**row, **edits})
    (root / "test/package.json").write_text("{}")
    with pytest.raises(ValueError):
        node.sources(root, row, 4096)


@pytest.mark.sandbox
def test_node_requires_completed_tests(tmp_path, monkeypatch):
    from codecop import reviewnative
    monkeypatch.setattr("codecop.reviewtools.prepare", lambda *a: "")

    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    target = "test/cost.test.ts"
    root = project(tmp_path, {target: ""})
    imports = ('import {test} from "node:test"; import assert from "node:assert";\n'
               'import {execFileSync} from "node:child_process"; const n:number = 1;\n')
    success = 'test("first", () => assert.equal(n, 1));'
    skipped = 'test.skip("second", () => {});'
    for body, expected in [
        (success, {"state": "test_passed"}),
        ("", {"code": "skipped"}),
        (success + skipped, {"code": "skipped"}),
        (skipped + 'test("third", () => assert.fail());', {"state": "assertion_failed"}),
        ('test("git", () => execFileSync("git"));', {"code": "missing_git"}),
        ('test("tool", () => execFileSync("no-such-codecop-tool"));', {"code": "missing_tool"}),
    ]:
        (root / target).write_text(imports + body)
        row, = reviewnative.inspect(root, [target])
        assert reviewnative.execute(root, row) == expected
