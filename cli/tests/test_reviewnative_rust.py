"""Cargo unit and integration selection, including workspace member dev dependencies."""
import pytest

from codecop import reviewnative_rust as rust, rustpackage


@pytest.fixture
def project(tmp_path):
    for path, text in {
        "Cargo.toml": '[workspace]\nmembers=["one", "two"]\nresolver="2"',
        "one/Cargo.toml": '[package]\nname="one"\nversion="0.1.0"\n[dev-dependencies]\ntwo={path="../two"}',
        "one/src/lib.rs": 'pub fn fee() -> usize { 2 }',
        "one/tests/charge.rs": 'use one::*;\n#[test]\nfn charge() { assert_eq!(fee(), 2); }',
        "two/Cargo.toml": '[package]\nname="two"\nversion="0.1.0"',
        "two/src/lib.rs": '#[cfg(test)]\n#[test]\nfn free() {}',
        ".cargo/config.toml": '[build]\nrustc-wrapper="ignored"',
    }.items():
        (tmp_path / path).parent.mkdir(exist_ok=True, parents=True)
        (tmp_path / path).write_text(text)
    return tmp_path


def test_workspace_native_tests(project):
    row, = rust.checks(project, ["one/src/lib.rs", "one/tests/charge.rs"])
    assert row == dict(base=".", path="one/tests/charge.rs", line=2, runner="cargo",
                       manifest="one/Cargo.toml", selector="cargo test --tests --manifest-path one/Cargo.toml")
    files = rust.sources(project, row, 4096)
    assert {"Cargo.toml", "one/Cargo.toml", "one/src/lib.rs", "two/src/lib.rs", row["path"]} <= files.keys()
    assert ".cargo/config.toml" not in files
    assert row["path"] not in rustpackage.sources(project, 4096)
    script = rust.launch(row)
    assert "cargo test --offline" in script and "--manifest-path one/Cargo.toml" in script
    assert "CARGO_NET_OFFLINE=true" in script and "/deps/cargo/project.lock" in script
    with pytest.raises(ValueError):
        rust.sources(project, row, 2)


def test_unit_tests_and_unsafe_manifests(project):
    row, = rust.checks(project, ["two/src/lib.rs"])
    assert row["line"] == 2 and row["manifest"] == "two/Cargo.toml"
    (project / "link").symlink_to(project / "one")
    assert not list(rust.checks(project, ["link/tests/charge.rs", "../one/tests/charge.rs"]))
    for name in ("../Cargo.toml", "a;echo/Cargo.toml", "-p/Cargo.toml"):
        with pytest.raises(ValueError):
            rust.launch(dict(row, manifest=name))
    with pytest.raises(ValueError):
        rust.sources(project, dict(row, manifest="one/Cargo.toml"), 4096)


@pytest.mark.sandbox
@pytest.mark.parametrize("body,state,code", [
    ("", "passed", None),
    ('assert!(false, "private details");', "failed", None),
    ('std::fs::read("missing.txt").unwrap();', "untested", "setup_failed"),
    (None, "untested", "skipped"),
])
def test_rust_native_outcomes(tmp_path, monkeypatch, body, state, code):
    from codecop import reviewchecks, reviewnative
    from codecop.proofs.change import git

    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    git(tmp_path, "init", "-q")
    (tmp_path / "Cargo.toml").write_text('[package]\nname="fee"\nversion="0.1.0"')
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text('#[test] fn free() {}\n#[test] ' + ('#[ignore] ' if body is None else '')
                                          + 'fn charge() {' + (body or "") + '}')
    row, = reviewnative.inspect(tmp_path, ["src/lib.rs"])
    with reviewchecks.session():
        result = reviewchecks.run(tmp_path, base="", check=row)
    assert (result["state"], result.get("code")) == (state, code), result
    assert "private details" not in str(result)
