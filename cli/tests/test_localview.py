from pathlib import Path
import webbrowser

from typer.testing import CliRunner

from codecop import localprojects, onboarding, statedir, worklog
from codecop.cli import app
from codecop.proofs import store


def test_local_page(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "app"
    root.mkdir()
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    onboarding.save(root, {"key": "product"}, "Billing <script>alert(1)</script>")
    worklog.handle(root, "codex", True, {"title": "Invoice export", "kind": "feature"})
    item = {"id": "s_012345678901", "kind": "screen"}
    store.proof(root, {}, item, "Empty list <tag>", basis="claimed", by="agent",
                evidence={"file": {"stored": "/tmp/unsafe.gif", "sha256": "../bad"}})
    runner = CliRunner()
    result = runner.invoke(app, ["view", str(root), "--no-open"])
    assert result.exit_code == 0, result.exception
    index = Path(result.stdout.strip())
    html = index.read_text()
    assert "Billing" in html and "<script>alert" not in html and "Invoice export" in html
    assert "Empty list &lt;tag&gt;" in html and "claimed" in html and "unsafe.gif" not in html
    assert not opened and "codecop init" in html
    assert not list(root.iterdir()) and not index.is_relative_to(statedir.out_dir(root))
    sibling = tmp_path / "worker"
    sibling.mkdir()
    localprojects.group([sibling, root], "Project")
    onboarding.update(sibling, mapped=[str(sibling), str(root)])
    for repo in (root, sibling):
        statedir.default_out(repo).mkdir(exist_ok=True)
    (statedir.default_out(sibling) / "archmap.json").write_text('{"repo":"worker"}')
    (statedir.default_out(root) / "report.html").write_text("Report")
    result = runner.invoke(app, ["view", str(root)])
    assert result.exit_code == 0, result.exception
    assert opened == [index.as_uri()]
    assert "report.html" in index.read_text() and "map/index.html#logic" in index.read_text()
    assert (index.parent / "map/index.html").is_file()

def test_detach_hides_old_project_map(tmp_path, monkeypatch):
    from codecop import localview
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root, other = tmp_path / "web", tmp_path / "api"
    root.mkdir()
    other.mkdir()
    localprojects.group([root, other], "Shop")
    onboarding.update(root, mapped=[str(root), str(other)])
    out = statedir.default_out(root)
    out.mkdir(exist_ok=True)
    (out / "archmap.json").write_text('{"repo":"web"}')
    localprojects.detach(root, other)
    assert "map/index.html" not in localview.build(root).read_text()
