"""Exercise the public command and the local viewer using a scripted runner."""
import json
import subprocess

import pytest
from typer.testing import CliRunner

from codecop import agent, elementview
from codecop.archmap import change, investigation_cli
from codecop.archmap.cli import arch_app


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    for var in ("CODECOP_CONFIG", "CODECOP_HOSTED", "CODECOP_LOGIC"):
        monkeypatch.delenv(var, raising=False)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=T", "-c", "user.email=t@example.org",
                    "commit", "-qm", "base", "--allow-empty"], check=True)
    (root / "stats.tsx").write_text("""import { count } from './service';
export function Stats({ data }) {
  return <Metric label="People" value={count(data)}/>;
}""")
    (root / "service.ts").write_text("export const count = data => data.people.length;")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    return root


def invoke(root, *args):
    out = CliRunner().invoke(arch_app, ["investigate", "--base", "HEAD", "--json", "--path", str(root), *args])
    assert out.exit_code == 0, (out.output, out.exception)
    return json.loads(out.stdout)


class Script:
    def billing_mode(self):
        return "api_key"

    def run(self, prompt, schema, cwd, **kwargs):
        assert (cwd / "service.ts").exists()
        if "approved" in schema["properties"]:
            return agent.AgentResult({"approved": [0]}, cost_usd=0.01)
        context = json.loads(prompt.splitlines()[-1])
        assert context["file_chars"]["service.ts"] == len((cwd / "service.ts").read_text())
        row = context["elements"][0]
        return agent.AgentResult({"proposals": [dict(element=row["id"], claim="Count <people>.",
                                 at=["stats.tsx:3", "service.ts:1"], unresolved="Duplicates")]}, cost_usd=0.01)


def test_investigate_then_view(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(change, "get_runner", lambda _: (Script(), ""))
    assert "--allow-api" in invoke(repo, "--agent")["gaps"][0]
    out = invoke(repo, "--agent", "--allow-api")
    assert out["calls"] == 2 and out["proposals"], out
    monkeypatch.setattr(change, "get_runner", lambda _: pytest.fail("unexpected model setup"))
    assert invoke(repo)["cached"] == 2
    elementview.build(repo, tmp_path, {}, "HEAD")
    html = (tmp_path / "ui.html").read_text()
    assert "Count &lt;people&gt;." in html and "Duplicates" in html and "service.ts:1" in html
    (repo / "service.ts").write_text("export const count = data => data.total;")
    elementview.build(repo, tmp_path, {}, "HEAD")
    assert "Count &lt;people&gt;." not in (tmp_path / "ui.html").read_text()
    assert not invoke(repo)["proposals"]


def test_billing_gates(repo, monkeypatch):
    monkeypatch.setattr(change, "get_runner", lambda _: pytest.fail("unexpected model setup"))
    assert not invoke(repo)["calls"]
    assert not invoke(repo, "--agent", "--budget", "0")["calls"]
    monkeypatch.setenv("CODECOP_HOSTED", "1")
    assert "disabled" in invoke(repo, "--agent", "--allow-api")["gaps"][0]
    monkeypatch.delenv("CODECOP_HOSTED")
    (repo / "codecop.toml").write_text("[logic]\nmax_usd = 0\n")
    assert not invoke(repo, "--agent", "--allow-api", "--budget", "4")["calls"]


def test_ceiling():
    assert investigation_cli._limit({"agent": {"budget_usd": 2}, "logic": {"max_usd": 3}}, 4) == 2
    assert investigation_cli._limit({}, 0.1) == 0.1
    with pytest.raises(ValueError):
        investigation_cli._limit({}, float("nan"))


@pytest.fixture
def published(repo):
    (repo / "predicate.ts").write_text("export const active = user => user.active;")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.org",
                    "commit", "-qm", "stats"], check=True)
    ch = investigation_cli.diff.read(repo, "HEAD^")
    ui = investigation_cli.elements.inspect(repo, ch)
    return repo, ch, ui


def test_automatic_extends_only_partial_notes(published, monkeypatch):
    from codecop.archmap import behavior

    root, ch, ui = published
    label = ui["elements"][0]["label"]
    note = dict(element=label, after="Shows a count.", after_at=["predicate.ts:1"])
    behavior.submit(root, note, base=ch["base"])
    monkeypatch.setattr(change, "get_runner", lambda _: pytest.fail("already covered"))
    done = investigation_cli.automatic(*published, {})
    assert done["covered_by_notes"] == 1 and not done["calls"] and not done["gaps"]
    behavior.submit(root, dict(note, unresolved="Which rows contribute?"), base=ch["base"])

    class Plan(Script):
        def billing_mode(self):
            return "plan"

        def run(self, prompt, schema, cwd, **kwargs):
            assert "Which rows contribute?" in prompt and "Shows a count." in prompt
            assert (cwd / "predicate.ts").is_file()
            return super().run(prompt, schema, cwd, **kwargs)

    monkeypatch.setattr(change, "get_runner", lambda _: (Plan(), ""))
    result = investigation_cli.automatic(*published, {"agent": {"pr_budget_usd": 1.25}})
    assert result["calls"] == 2 and result["proposals"], result
    assert result["billing"] == "plan" and result["budget_usd"] == 1.25
    monkeypatch.setattr(change, "get_runner", lambda _: pytest.fail("cache hit"))
    assert investigation_cli.automatic(*published, {})["cached"] == 2
    assert investigation_cli.cached(root, ch, ui, {}) == result["proposals"]


def test_automatic_billing_policy(published, monkeypatch):
    monkeypatch.setattr(change, "get_runner", lambda _: (Script(), ""))
    denied = investigation_cli.automatic(*published, {})
    assert not denied["calls"] and "--allow-api" in denied["gaps"][0]
    monkeypatch.setattr(change, "get_runner", lambda _: pytest.fail("disabled"))
    for cfg in ({"logic": {"enabled": False}}, {"logic": {"max_usd": 0}},
                {"agent": {"budget_usd": 0}}, {"agent": {"pr_budget_usd": 0}}):
        result = investigation_cli.automatic(*published, cfg)
        assert result["gaps"] and not result["calls"]
    for key, value in (("CODECOP_LOGIC", "off"), ("CODECOP_HOSTED", "1")):
        monkeypatch.setenv(key, value)
        assert "disabled" in investigation_cli.automatic(*published, {})["gaps"][0]
        monkeypatch.delenv(key)


def test_unavailable_plan_skips_cleanup(published, monkeypatch):
    class LoggedOut(Script):
        def billing_mode(self):
            return "plan"

        def credentials(self):
            return False, "local provider details"

    monkeypatch.setattr(change, "get_runner", lambda _: (LoggedOut(), ""))
    result = investigation_cli.automatic(*published, {})
    assert not result["calls"] and result["gaps"] == ["Local coding agent is not signed in."]


def test_reexported_hook_is_included_without_unrelated_hooks(repo):
    from codecop.proofs import elements
    (repo / "stats.tsx").write_text("import { useCount } from './service';")
    (repo / "service.ts").write_text("export * from './counts';\nexport * from './extra';")
    (repo / "counts.ts").write_text("export function useCount() { return 1; }")
    (repo / "extra.ts").write_text("export function useExtra() { return 2; }")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    assert set(elements.direct_sources(repo, {}, ["stats.tsx"])) == {"service.ts", "counts.ts"}
