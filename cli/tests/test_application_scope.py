from types import SimpleNamespace

import pytest

from codecop import coverage, file_roles, rank
from codecop.discover import discover, probes
from codecop.discover.commands import published


def project(root):
    (root / "cli.py").write_text('''import click
import sqlite3

@click.command()
def search():
    db = sqlite3.connect("local.db")
    db.execute("SELECT name FROM customers WHERE active = 1")
''')


def test_published_command_is_application_even_without_agent(tmp_path):
    project(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project.scripts]\nlookup = "cli:search"\n')
    inv = discover(tmp_path)
    site, = inv["call_sites"]
    assert site["role"] == "app" and site["published_commands"] == ["cli.py"]
    assert site["origins"][0]["kind"] == "cli"
    assert not file_roles.pending(inv)


def test_published_modules_are_package_local(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.poetry.scripts]\nlookup = "app.main:search"\n')
    (tmp_path / "package.json").write_text('{"bin":{"cli":"./tools/main.js"}}')
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/pyproject.toml").write_text('[project.scripts]\nlocal="run:start"')
    starts = {"src/app/main.py", "tools/main.js", "tools/app/main.py", "tools/run.py", "scripts/main.js"}
    assert published(tmp_path, starts) == {"src/app/main.py", "tools/main.js", "tools/run.py"}


@pytest.mark.parametrize("role,confidence,expected", [("app", "high", "app"), ("app", "low", "script"), ("test", "high", "script")])
def test_command_review_is_cached_and_can_only_promote(tmp_path, monkeypatch, role, confidence, expected):
    class Reviewer:
        def run(self, prompt, *args, **kwargs):
            assert "traced command entry points: cli.py:" in prompt and "search" in prompt
            areas = [{"path": ".", "role": "app", "description": "Application", "confidence": "high"},
                     {"path": "cli.py", "role": role, "description": "Search in README", "confidence": confidence}]
            return SimpleNamespace(output={"areas": areas}, cost_usd=0, duration_s=1, model="dummy")

    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "project"
    root.mkdir()
    project(root)
    inv = discover(root)
    assert inv["call_sites"][0]["role"] == "script"
    rank.classify_areas(inv, root, Reviewer(), out_dir=tmp_path)
    assert inv["call_sites"][0]["role"] == expected
    again = discover(root)
    assert not file_roles.tests(again)
    assert again["call_sites"][0]["role"] == expected and not file_roles.pending(again)
    (root / "README.md").write_text("Changed command description")
    assert file_roles.pending(discover(root))


def test_gorm_probe_keeps_unresolved_and_real_calls(tmp_path):
    (tmp_path / "go.mod").write_text("module example\nrequire gorm.io/gorm v1.0.0\n")
    (tmp_path / "svc.go").write_text('''package example
import "gorm.io/gorm"
import "os"
type Service struct {
    cache *ttlcache.Cache[string, any]
}
func (s *Service) Run(db *gorm.DB) {
    s.cache.Delete("old")
    db.AutoMigrate(&Customer{})
    os.Create(filename)
    s.Count()
    s.Update(user)
    db.Count(&n)
    db.Update("id", id)
    unknown.Delete(id)
}
type Other struct {
    cache *gorm.DB
}
func (s *Other) Run() {
    s.cache.Delete(&Customer{})
}
''')
    assert [line for _, line, _ in probes.probe_repo(tmp_path)["gorm"]] == [13, 14, 15, 21]


def test_app_measurements_include_uncertain_misses_and_exclude_one_offs():
    sites = [{"id": str(i), "file": f"{role}.py", "role": role, "line": 1, "sql": "SELECT a FROM customers",
              "statement": "select", "resolution": "literal", "kind": "call", "engine": "sqlite"}
             for i, role in enumerate(["app", "job", "unknown", "script", "tooling", "migration", "test"])]
    missed = [{"file": f"{folder}/a.go", "library": "gorm", "line": 1} for folder in ["scripts", "migrations", "app"]]
    result = coverage.repository({"call_sites": sites}, [], {"missed": missed})
    assert result["application"]["sites"] == 4
    assert result["application"]["suspected"] == 1
    assert result["one_off"]["sites"] == 5
    assert result["one_off"]["suspected"] == 2
    assert result["sites"] == 9
    assert "app 0/4 measured" in coverage.one_line(result)


def test_probe_in_shipped_script_keeps_application_scope():
    site = {"id": "q", "file": "scripts/cli.py", "role": "app", "line": 1, "sql": "SELECT a FROM customers",
            "statement": "select", "resolution": "literal", "kind": "call", "engine": "sqlite"}
    missed = [{"file": "scripts/cli.py", "library": "py_raw", "line": 7}]
    result = coverage.repository({"call_sites": [site]}, [], {"missed": missed})
    assert result["application"]["sites"] == 2
    assert result["application"]["suspected"] == 1
    assert result["one_off"]["sites"] == 0
