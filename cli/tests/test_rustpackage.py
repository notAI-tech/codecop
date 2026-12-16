"""Cargo package and workspace tests. Builds only happen in a sandbox."""
import base64
import json
import zlib

import pytest

from codecop import exec as X, generalpackage, rustpackage as rust


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    root = tmp_path / "root"
    workspace = root / "rust"
    for name, body in {
        "Cargo.toml": '[workspace]\nmembers=["shipping","rules"]\nresolver="2"',
        "shipping/Cargo.toml": '[package]\nname="shipping-api"\nversion="0.1.0"\nedition="2021"\n'
                              '[dependencies]\nrules={path="../rules"}',
        "shipping/src/lib.rs": "pub mod cost;",
        "shipping/src/cost.rs": "pub fn amount(x: i32) -> i32 { rules::adjust(x) }",
        "rules/Cargo.toml": '[package]\nname="rules"\nversion="0.1.0"',
        "rules/src/lib.rs": "pub fn adjust(x: i32) -> i32 { if x > 0 { x } else { 9 } }",
    }.items():
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text(body)
    target = "rust/shipping/src/cost.rs"
    lead = {"function_at": target + ":1", "id": "R1"}
    answer = {"file": target, "route": "package",
              "driver": "fn scenario(c: &str) -> String { subject::cost::amount(c.parse().unwrap()).to_string() }",
              "cases": [{"case": "0", "expected": "0"}, {"case": "4", "expected": "4", "control": True}],
              "fix": [{"file": "rust/rules/src/lib.rs", "old": "else { 9 }", "new": "else { 0 }"}]}
    return X.Exec(root, tmp_path / "out"), root, lead, answer, {"general_max_cases": 5}


def test_workspace_manifest_cache(project, monkeypatch):
    ex, root, lead, answer, _ = project
    base = root / "rust"
    assert rust.base(root, root / answer["file"]) == base
    assert "subject::" in generalpackage.prompt(root, lead)
    assert generalpackage.eligible(ex, root, lead)
    (base / ".cargo").mkdir()
    (base / ".cargo/config.toml").write_text("ignored")
    (base / "outside.rs").symlink_to(base / "rules/src/lib.rs")
    files = rust.sources(base, 1 << 20)
    assert "outside.rs" not in files and ".cargo/config.toml" not in files
    assert rust.files("shipping/src/cost.rs", files)["library"] == "shipping_api"
    original = generalpackage.source_identity(root, lead)
    assert original != "unavailable"
    (base / "Cargo.lock").write_text("version=4")
    assert generalpackage.source_identity(root, lead) != original
    calls = []
    monkeypatch.setattr(rust, "install", lambda *a: calls.append(a) or (0, b"", False))
    a = rust.prepare(ex, base)
    payload = json.loads(zlib.decompress(base64.b64decode(calls[0][3][-1])))
    assert set(payload) == {"Cargo.toml", "Cargo.lock", "rules/Cargo.toml", "shipping/Cargo.toml"}
    (base / "rules/src/lib.rs").write_text("// changed")
    assert rust.prepare(ex, base) == a
    (base / "Cargo.lock").write_text("version=3")
    assert rust.prepare(ex, base) != a


def test_driver_and_level(project):
    ex, root, lead, answer, _ = project
    for bad in ("fn scenario() {}", "mod subject {} fn scenario() {subject::fake()}", "fn main() {subject::fake()}"):
        answer["driver"] = bad
        assert generalpackage.run(*project)[1]
    ex.level = "snippets"
    assert not generalpackage.eligible(ex, root, lead)
    assert ex.runs == 0


@pytest.mark.sandbox
def test_offline_workspace_and_fix(project):
    ex, root, lead, answer, _ = project
    ex.st["install"] = False
    _, errors, outcome = generalpackage.run(*project)
    assert not errors and outcome["ok"], (errors, outcome)
    assert outcome["verdict"]["proven"]
    assert [r["before"] for r in outcome["rows"]] == [9, 4]
    assert [r["after"] for r in outcome["rows"]] == [0, 4]
    assert ex.summary["installs"] == 0
    assert "else { 9 }" in (root / "rust/rules/src/lib.rs").read_text()


@pytest.mark.sandbox
def test_reject_uncompiled_source(project):
    ex, root, lead, answer, _ = project
    ex.st["install"] = False
    answer["file"] = "rust/shipping/src/skipped.rs"
    lead["function_at"] = answer["file"] + ":1"
    (root / answer["file"]).write_text("pub fn ignored() {}")
    _, errors, outcome = generalpackage.run(*project)
    assert not errors and not outcome["ok"] and outcome["code"] == "import_failed"
