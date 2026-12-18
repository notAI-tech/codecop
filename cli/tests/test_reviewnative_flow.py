"""Proof boundaries and real review-to-setup round trips."""
import json

import pytest

from codecop import agent, changereview, prpreview, reviewchecks, reviewmcp, reviewnative, reviewplan, reviewprofile
from codecop.archmap.knowledge import shared_dir
from test_changecli import repo  # noqa: F401


def test_native_status_requires_exact_parent_record():
    nonce = "f" * 32
    record = f"@@CC_NATIVE@@ {nonce} 0\n".encode()
    assert reviewnative.read(record, nonce, 100)["data"] == {"state": "test_passed"}
    for invalid in [record + record, record + b"noise", record.replace(b" 0", b" 255"),
                    b"", record.replace(b"f", b"a")]:
        assert reviewnative.read(invalid, nonce, 1000) is None
    assert reviewnative.read(record, nonce, 5) is None


def test_preview_distinguishes_suite_from_behavior_coverage():
    doc = dict(scope=dict(head="abc", base="main", base_sha="def"), checks=[
        dict(state="passed", lang="node", title="Run tests", selector="test.js", path="test.js", line=1),
        dict(state="untested", title="Runtime behavior untested", path="cost.js", line=1)])
    text = prpreview._review(doc, "", [])
    assert "1 test suite passed in isolation" in text
    assert "without a test linked to the behavior" in text and "Runtime behavior untested" not in text


def test_two_node_tests_in_one_review_keep_their_own_sources(repo):
    root, git = repo
    paths = ["first.test.js", "second.test.js"]
    for path in paths:
        (root / path).write_text("require('node:test').test('case', () => {})")
    git("add", ".")
    rows = reviewnative.inspect(root, paths)
    assert len(rows) == 2
    with reviewchecks.session():
        for row in rows:
            files = reviewnative._sources(reviewchecks._executor(root), row)
            assert set(files) == {"repo/" + row["path"]}


@pytest.mark.parametrize("lang,source", [
    ("node", "cp.execFileSync('jq', [])"),
    ("java", 'class Example {void run(){new ProcessBuilder("jq").start();}}'),
    ("rust", 'fn cost(){std::process::Command::new("jq").output();}'),
    ("go", 'package main\nfunc run(){exec.Command("jq")}'),
    ("python", 'subprocess.run(["jq", "-n"], check=True)'),
])
def test_tools_require_a_literal_invocation(lang, source):
    assert reviewprofile.literal_tools(source, lang) == {"jq"}
    comment = "#" if lang == "python" else "//"
    assert not reviewprofile.literal_tools(comment + source.replace("\n", " "), lang)
    for value in ["jq --help", "jq;id", "-y", "/bin/sh", "https://packages.invalid", "secrets"]:
        assert not reviewprofile.literal_tools(source.replace("jq", value), lang)


def test_setup_validates_tool_against_the_blocked_test(repo):
    root, git = repo
    path = "test.js"
    (root / path).write_text("execFileSync('jq', ['-n']);")
    git("add", path)
    row = dict(id="one", lang="node", path=path, base=".", selector=path, state="untested", code="missing_tool")
    for bad in ({"tools": ["curl"]}, {"tools": ["jq --version"]}, {"tools": ["jq"], "image": "other"},
                {"command": "echo hello"}, {"tools": ["jq"] * 5}):
        with pytest.raises(ValueError):
            reviewplan.retry_plans(root, "r", [row], dict(review_id="r", checks=[dict(id="one", **bad)]))
    valid = dict(review_id="r", checks=[dict(id="one", tools=["jq"])])
    assert reviewplan.retry_plans(root, "r", [row], valid)["one"]["tools"] == ["jq"]
    assert list(reviewplan._targets([row]))[0]["language"] == "node"


def test_node_development_retry_respects_changed_manifest_and_failures(repo, monkeypatch):
    from codecop import exec as isolated
    from types import SimpleNamespace

    root, git = repo
    path = "test.js"
    (root / path).write_text("require('node:test').test('dev', () => require('left-pad'))")
    manifest = root / "package.json"
    manifest.write_text('{"devDependencies":{"left-pad":"1.3.0"}}')
    git("add", ".")
    git("commit", "-qm", "Add test")
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setattr(isolated, "runtime", lambda: "podman")
    monkeypatch.setattr(isolated, "_sh", lambda *a: SimpleNamespace(returncode=0, stdout=b"image"))
    attempts = []

    def attempt(ex, check, files, dev):
        attempts.append(dev)
        return {"state": "test_passed"} if dev else {"code": "dependency_missing"}

    monkeypatch.setattr(reviewnative, "_attempt", attempt)
    row, = reviewnative.inspect(root, [path])
    assert reviewnative.execute(root, row)["setup_used"] == "learned"
    assert reviewnative.execute(root, row)["setup_used"] == "reused"
    assert attempts == [False, True, True]
    manifest.write_text('{"devDependencies":{"left-pad":"1.2.0"}}')
    assert reviewnative.execute(root, row) == {"state": "test_passed"}
    assert attempts[-2:] == [False, True]
    assert reviewnative.execute(root, dict(row, selector="other")) == {"code": "source_missing"}
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "snippets")
    assert reviewnative.execute(root, row) == {"code": "level"}


def test_literal_resources_may_use_the_package_allowance(repo):
    root, git = repo
    target, data = "pkg/test.js", "pkg/data.txt"
    (root / "pkg").mkdir()
    (root / data).write_bytes(b"x" * (1 + (1 << 20)))
    (root / target).write_text("readFileSync('data.txt')")
    git("add", ".")
    git("commit", "-qm", "Add large literal")
    check = dict(path=target, lang="node", base="pkg", selector="test.js", runner="node:test")
    ex = reviewchecks._executor(root)
    ex._native_images = {"node": "image"}
    files = {"repo/test.js": (root / target).read_bytes()}

    def attempt(staged):
        if "repo/data.txt" in staged:
            return {"state": "test_passed"}
        return {"code": "setup_failed"}

    def run():
        return reviewprofile.run(ex, root / "pkg", check, files, attempt)
    with pytest.raises(ValueError):
        reviewprofile.validate(root, {"files": [data]}, check)
    ex.st["max_input_mb"] = 1
    assert run() == {"code": "fixture_size"}
    ex.st["max_input_mb"] = 2
    assert run()["setup_used"] == "learned"
    assert run()["setup_used"] == "reused"
    (root / data).write_text('{"password":"dummy"}')
    assert run() == {"code": "setup_failed"}


@pytest.mark.sandbox
def test_active_agent_recovers_dynamic_resource_on_a_new_revision(repo, monkeypatch):
    root, git = repo
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    path = "nested/test/price.test.js"
    data = "nested/test/fixtures/price.json"
    (root / data).parent.mkdir(parents=True)
    (root / data).write_text('{"amount":42}')
    (root / "nested/package.json").write_text('{"private":true}')
    (root / path).write_text("""
const {test} = require("node:test"), fs = require("node:fs"), path = require("node:path")
test("price", () => {
  const file = path.join(__dirname, "fixtures", "price.json")
  require("node:assert").equal(JSON.parse(fs.readFileSync(file)).amount, 42)
})
""")
    git("add", ".")
    git("commit", "-qm", "Add dynamic resource")
    token = agent.mcp_client.set("codex")
    try:
        result = changereview.review(root)
        job, = [t for t in result["verification"]["tasks"] if t.get("selector")]
        assert job["lang"] == "node" and job["code"] == "setup_failed"
        proposal = dict(id=job["id"], files=[data])
        for unsafe in [dict(proposal, files=["cost.py"]), dict(proposal, import_roots=["nested"]),
                       dict(proposal, tools=["unrelated"])]:
            args = dict(setup=dict(review_id=result["review_id"], checks=[unsafe]))
            assert reviewmcp.call(root, "review", args)["isError"]
        setup = dict(review_id=result["review_id"], checks=[proposal])
        result = reviewmcp.call(root, "review", dict(setup=setup))["structuredContent"]
        row, = [c for c in result["checks"] if c.get("selector")]
        assert row["state"] == "passed" and row["setup_used"] == "learned"
        assert not result["verification"]["setup"]
        record, = (shared_dir(root) / "test-profiles").glob("*.json")
        assert json.loads(record.read_text())["plan"]["files"] == [data]
        assert "amount" not in record.read_text()
        text = prpreview.preview(root, remote=False)["body"]
        assert "1 test suite passed in isolation" in text and data not in text
        git("commit", "--allow-empty", "-qm", "New revision")
        later = changereview.review(root)
        assert later["review_id"] != result["review_id"]
        row, = [c for c in later["checks"] if c.get("selector")]
        assert row["state"] == "passed" and row["setup_used"] == "reused"
        (root / data).write_text('{"amount":43}')
        git("add", data)
        git("commit", "-qm", "Stale data")
        fresh = changereview.review(root)
        row, = [c for c in fresh["checks"] if c.get("selector")]
        assert row["state"] == "untested" and not row.get("setup_used")
    finally:
        agent.mcp_client.reset(token)


@pytest.mark.sandbox
def test_missing_tool_repaired_then_used_without_install(repo, monkeypatch):
    root, git = repo
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    target = "tool.test.js"
    (root / target).write_text("""
const {test} = require("node:test")
const {execFileSync} = require("node:child_process")
test("price", () => {
  const value = execFileSync("jq", ["-n", "2+3"]).toString().trim()
  require("node:assert").equal(value, "5")
})
""")
    git("add", ".")
    git("commit", "-qm", "Use a distribution tool")
    row, = reviewnative.inspect(root, [target])
    with reviewchecks.session():
        observed = reviewnative.execute(root, row)
        if observed.get("code") in {"image_missing", "missing_tool", "runtime_not_available"}:
            pytest.skip("requires local stock Node and a permitted download or a matching receipt")
        assert observed == {"state": "test_passed", "setup_used": "learned"}
        assert reviewchecks._executor(root).runs == 2
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "0")
    with reviewchecks.session():
        assert reviewnative.execute(root, row) == {"state": "test_passed", "setup_used": "reused"}
        assert reviewchecks._executor(root).runs == 1
