"""Go package tests select a directory, never an arbitrary command or workspace glob."""
import pytest

from codecop import reviewnative_go as go


@pytest.fixture
def project(tmp_path):
    for path, text in {
        "go.work": "go 1.22\nuse (\n ./one\n ./two\n)",
        "one/go.mod": "module example.com/one\ngo 1.22",
        "one/lib/fee.go": "package lib\nfunc Fee() int { return 2 }",
        "one/lib/fee_test.go": 'package lib\nimport "testing"\nfunc TestFee(t *testing.T) { t.Skip() }',
        "one/lib/extra_test.go": 'package lib_test\nimport "testing"\nfunc TestExtra(t *testing.T) {}',
        "two/go.mod": "module example.com/two\ngo 1.22",
        "two/extra.go": "package two",
        "two/extra_test.go": "package two\nfunc TestTwo(t *testing.T) {}",
    }.items():
        (tmp_path / path).parent.mkdir(exist_ok=True, parents=True)
        (tmp_path / path).write_text(text)
    return tmp_path


def test_go_workspace_selects_single_package(project):
    row, = go.checks(project, ["one/lib/fee.go", "one/lib/fee_test.go"])
    assert row == dict(base=".", path="one/lib/fee_test.go", line=3, selector="go test ./one/lib", runner="go")
    files = go.sources(project, row, 4096)
    assert {"one/go.mod", "one/lib/fee.go", "two/extra.go", "go.work", row["path"], "one/lib/extra_test.go"} <= files.keys()
    assert "two/extra_test.go" not in files
    script = go.launch(row)
    assert "GOPROXY=off" in script and "-json ./one/lib " in script and "GOMODCACHE=/deps/modules" in script
    with pytest.raises(ValueError):
        go.sources(project, row, 2)


def test_go_missing_tests_and_unsafe_targets(project):
    (project / "one/lib/fee_test.go").unlink()
    (project / "one/lib/extra_test.go").write_text("package lib\nfunc helper() {}")
    (project / "link").symlink_to(project / "two")
    assert not list(go.checks(project, ["link/extra.go", "one/lib/fee.go", "../two/extra.go"]))
    for part in ("...", "..", "lib;echo", "$(pwd)"):
        with pytest.raises(ValueError):
            go.launch({"base": ".", "path": part + "/fee_test.go"})


@pytest.mark.sandbox
@pytest.mark.parametrize("body,state,code", [
    ("", "passed", None),
    ('t.Fatal("private details")', "failed", None),
    ("t.Skip()", "untested", "skipped"),
    ('t.Fatal("open testdata/input.txt: no such file or directory")', "untested", "setup_failed"),
])
def test_go_native_outcomes(project, monkeypatch, body, state, code):
    from codecop import reviewchecks, reviewnative
    from codecop.proofs.change import git

    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    git(project, "init", "-q")
    (project / "one/lib/fee_test.go").write_text('package lib\nimport "testing"\nfunc TestFee(t *testing.T) {' + body + '}')
    row, = reviewnative.inspect(project, ["one/lib/fee.go"])
    with reviewchecks.session():
        result = reviewchecks.run(project, base="", check=row)
    assert (result["state"], result.get("code")) == (state, code), result
    assert "private details" not in str(result)
