"""Reconstruct version declarations without running the project's build."""
from pathlib import Path

import pytest

from codecop import generalpackage, pymetadata


@pytest.fixture
def package(tmp_path):
    src = tmp_path / "src" / "app"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("from ._version import __version__")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="app"\ndynamic=["version"]\n'
        '[tool.hatch]\nversion.source="vcs"\nbuild.hooks.vcs.version-file="src/app/_version.py"\n'
    )
    return tmp_path, {"src/app/__init__.py": "from ._version import __version__"}


def test_tag_controls_version_and_proof_identity(package, monkeypatch):
    base, sources = package
    (base / ".git").mkdir()
    lead = {"function_at": "src/app/__init__.py:1"}
    original = generalpackage.source_identity(base, lead)
    monkeypatch.setattr(pymetadata, "_tag", lambda root: "v1.2.3")
    generated = pymetadata.generated(base, sources)
    assert "version = '1.2.3'" in generated["src/app/_version.py"]
    assert "version_tuple = (1, 2, 3)" in generated["src/app/_version.py"]
    assert generalpackage.source_identity(base, lead) != original
    assert not (base / "src/app/_version.py").exists()
    assert not pymetadata.generated(base, {**sources, **generated})


@pytest.mark.parametrize("tag", ["", "1.0\n1.1", "2.3-rc1", "1.0'\nprint(0)", "1.0-4-gabcdef"])
def test_ambiguous_or_nonrelease_version_skipped(package, monkeypatch, tag):
    base, sources = package
    (base / ".git").mkdir()
    monkeypatch.setattr(pymetadata, "_tag", lambda root: tag)
    assert not pymetadata.generated(base, sources)


def test_fallback_and_custom_template(package):
    base, sources = package
    assert not pymetadata.generated(base, sources)
    manifest = base / "pyproject.toml"
    manifest.write_text('[project]\ndynamic=["version"]\n[tool.setuptools_scm]\n'
                        'write_to="src/app/_version.py"\nfallback_version="1.0"\n')
    assert pymetadata.generated(base, sources)
    manifest.write_text(manifest.read_text() + 'write_to_template="other text"\n')
    assert not pymetadata.generated(base, sources)


def test_no_overwriting_local_file_or_symlink(package):
    base, sources = package
    manifest = base / "pyproject.toml"
    manifest.write_text(manifest.read_text() + 'version.raw-options.fallback_version="1.0"\n')
    assert pymetadata.generated(base, sources)
    dest = base / "src/app/_version.py"
    dest.symlink_to(Path("nonexistent"))
    assert not pymetadata.generated(base, sources)


def test_generated_metadata_stays_separate_from_source_and_repairs(package, monkeypatch):
    base, sources = package
    manifest = base / "pyproject.toml"
    manifest.write_text(manifest.read_text() + 'version.raw-options.fallback_version="1.0"\n')
    target = next(iter(sources))
    generated = "src/app/_version.py"
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    ex = generalpackage.X.Exec(base, None)
    attempts = []
    monkeypatch.setattr(ex, "run", lambda **kw: attempts.append(kw) or {"ok": False})
    ans = {"file": target, "route": "package", "driver": "import app\ndef scenario(case): return app.__version__",
           "cases": [{"case": "0", "expected": "1"}, {"case": "1", "control": True}],
           "fix": [{"file": generated, "old": "1.0", "new": "2.0"}]}
    meta, errors, _ = generalpackage.run(ex, base, {"id": "A", "function_at": target + ":1"}, ans,
                                         {"general_max_cases": 2})
    assert not errors and meta.get("repair_problem")
    assert meta["generated_metadata"] == [generated]
    assert generated not in meta["files"]
    assert "repo/" + generated in attempts[0]["extra_files"]
    assert not (base / generated).exists()
