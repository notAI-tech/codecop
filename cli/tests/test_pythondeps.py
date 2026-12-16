import json

import pytest

from codecop.pythondeps import manifests, resolve


def test_requirements_includes_constraints_and_untrusted_files(tmp_path):
    base = tmp_path / "root"
    (base / "reqs").mkdir(parents=True)
    (tmp_path / "outside.txt").write_text("outside")
    (base / "other").symlink_to(tmp_path)
    (base / "link.txt").symlink_to(tmp_path / "outside.txt")
    (base / "requirements.txt").write_text("""
-r reqs/api.txt
--requirement=link.txt
-r ../outside.txt
-r other/outside.txt
-r /outside.txt
--index-url https://example.org
--extra-index-url https://example.org
-e .
-e git+https://example.org/x
x @ file:///tmp/a.whl
./x.whl
y.whl
z --config-settings=abc
bad @ https://example.org/pkg.whl
""")
    (base / "reqs/api.txt").write_text("""-r api.txt
--constraint pinned.txt
a[speed]>=1; python_version >= '3.8' # hi
b==2 \\
    --hash=sha256:abc
""")
    (base / "reqs/pinned.txt").write_text("transitive==1")
    (base / "requirements-dev.txt").write_text("pytest")
    assert resolve(base) == ['-c transitive==1', 'a[speed]>=1; python_version >= "3.8"', 'b==2', 'pytest']
    assert 'pytest' not in resolve(base, dev=False)
    assert manifests(base) == ["reqs/api.txt", "reqs/pinned.txt", "requirements-dev.txt", "requirements.txt"]


def test_uv_groups_and_lock_pins(tmp_path):
    (tmp_path / "pyproject.toml").write_text("""
[project]
name = "my_app"
dependencies = ["A>=1.0", "unpublished", "another @ git+https://example.org", "workspace"]
[tool.uv.sources]
unpublished = { path = "./local" }
[dependency-groups]
dev = ["coverage", {include-group = "helpers"}]
helpers = ["mock", {include-group = "dev"}]
docs = ["sphinx"]
[project.optional-dependencies]
test = ["pytest", "my-app[docs]"]
""")
    (tmp_path / "uv.lock").write_text("""
[[package]]
name = "a"
version = "1.1"
source = {registry = "https://example.org"}
[[package]]
name = "b"
version = "2"
[[package]]
name = "workspace"
version = "3"
source = {editable = "../sibling"}
[[package]]
name = "conditional"
version = "2.0"
[[package]]
name = "conditional"
version = "2.1"
""")
    roots = ["-c a==1.1", "-c b==2", "A>=1.0"]
    assert resolve(tmp_path) == [*roots, "coverage", "mock", "pytest"]
    assert resolve(tmp_path, dev=False) == roots


def test_poetry_specs(tmp_path):
    (tmp_path / "pyproject.toml").write_text("""
[tool.poetry.dependencies]
python = "^3.10"
a = "^0.2.3"
b = {version = "~1.3.5", extras = ["faster"], python = ">=3.10"}
git_dep = {git = "https://example.org"}
[tool.poetry.group.dev.dependencies]
c = "^3"
[tool.poetry.dev-dependencies]
d = "2.0.3"
""")
    (tmp_path / "poetry.lock").write_text('[[package]]\nname = "a"\nversion = "0.2.4"')
    assert resolve(tmp_path) == ["-c a==0.2.4", "a<0.3,>=0.2.3",
                                 'b[faster]<1.4,>=1.3.5; python_full_version >= "3.10"', "c<4,>=3", "d==2.0.3"]


def test_pipfile_lock_preferred(tmp_path):
    (tmp_path / "Pipfile").write_text('[packages]\na = "*"')
    assert resolve(tmp_path) == ["a"]
    (tmp_path / "Pipfile.lock").write_text(json.dumps({
        "default": {"a": {"version": "==1.0"}, "other": {"path": "../other"}},
        "develop": {"b": {"version": "==2", "markers": "sys_platform == 'linux'"}}}))
    assert resolve(tmp_path) == ["a==1.0", 'b==2; sys_platform == "linux"']


def test_static_legacy_declarations(tmp_path):
    (tmp_path / "setup.py").write_text('raise RuntimeError()\nsetup(install_requires=["abc", dynamic()])')
    (tmp_path / "setup.cfg").write_text("[options]\ninstall_requires =\n    xyz>=5\n[options.extras_require]\ndev=foo")
    assert resolve(tmp_path) == ["abc", "foo", "xyz>=5"]


def test_no_small_package_cap(tmp_path):
    (tmp_path / "requirements.txt").write_text("\n".join(f"pkg{i}" for i in range(150)))
    assert len(resolve(tmp_path)) == 150


def test_malformed_does_not_include_private_values(tmp_path):
    (tmp_path / "Pipfile.lock").write_text("private-value")
    with pytest.raises(ValueError, match="could not read Python dependencies") as err:
        resolve(tmp_path)
    assert "private-value" not in str(err.value)


def test_editable_project_requests_declared_extras_without_installing_checkout(tmp_path):
    (tmp_path / "pyproject.toml").write_text("""
[project]
name = "demo"
dependencies = ["abc"]
[project.optional-dependencies]
json = ["orjson"]
orm = ["sqlalchemy"]
unused = ["something"]
""")
    (tmp_path / "requirements.txt").write_text("-e .[json,orm]\npytest")
    assert resolve(tmp_path) == ["abc", "orjson", "pytest", "sqlalchemy"]
    assert resolve(tmp_path, dev=False) == ["abc"]


def test_split_uv_pins_are_selected_by_the_sandbox(tmp_path):
    (tmp_path / "requirements.txt").write_text("demo")
    (tmp_path / "uv.lock").write_text("""
[[package]]
name = "demo"
version = "1"
resolution-markers = ["python_version < '3.12'"]
[[package]]
name = "demo"
version = "2"
resolution-markers = ["python_version >= '3.12'"]
""")
    assert resolve(tmp_path) == ['-c demo==1; python_version < "3.12"', '-c demo==2; python_version >= "3.12"', 'demo']


def test_prefixed_test_requirements_only_in_development(tmp_path):
    (tmp_path / "test-requirements.txt").write_text("pytest\n-r helper.in\n")
    (tmp_path / "helper.in").write_text("msgpack")
    assert resolve(tmp_path) == ["msgpack", "pytest"]
    assert resolve(tmp_path, dev=False) == []
    assert manifests(tmp_path) == ["helper.in", "test-requirements.txt"]
