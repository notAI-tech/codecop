"""Cross-interface review lifecycle using real worktrees and isolated state."""
import json
import subprocess

import pytest
from typer.testing import CliRunner

from codecop import changecli, changereview as flow, cli, reviewchecks, reviewmcp


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    monkeypatch.chdir(root)

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        "-c", "core.hooksPath=/dev/null", *args], text=True).strip()
    git("init", "-qb", "main")
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 2\n")
    git("add", ".")
    git("commit", "-qm", "Start")
    git("branch", "release")
    git("switch", "-qc", "feature")
    return root, git


def invoke(*args):
    result = CliRunner().invoke(cli.app, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def test_front_door_and_directory(repo):
    help_text = invoke("--help")
    assert all(name in help_text for name in ("review", "pr", "context", "setup", "more"))
    assert "discover" not in help_text and "scan-review" not in help_text
    more = json.loads(invoke("more", "--json"))
    assert {"scan", "db", "history", "arch", "ci", "mcp", "scan-review"} <= set().union(*more.values())
    assert "scan-review" in invoke("more", "scan-review")
    assert "Usage" in invoke("scan-review", "--help")
    assert "first review" in invoke()
    assert "No changes" in invoke("review")
    assert "Last review" in invoke()


def test_cli_to_mcp_then_committed_preview(repo):
    root, git = repo
    src = root / "cost.py"
    src.write_text("def cost(n: int):\n    return n * 3\n")
    git("add", "cost.py")
    git("commit", "-qm", "Change cost")
    src.write_text("def cost(n: int):\n    return n * 4\n")
    (root / "notes.md").write_text("Private")
    git("add", "notes.md")
    (root / "new.py").write_text("def unfinished(")
    assert "Already edited" in invoke("context", "--base", "release")
    initial = json.loads(invoke("review", "--json"))
    assert initial["scope"]["base"] == "release"
    assert initial["scope"]["files"] == ["cost.py", "new.py", "notes.md"]
    repeat = reviewmcp.call(root, "review", {})["structuredContent"]
    assert repeat["cached"] and repeat["changed"] == []
    assert repeat["open"] == initial["open"] and any(r["path"] == "new.py" for r in initial["open"])
    assert repeat["next"].get("requires_approval") is None
    draft = json.loads(invoke("pr", "--json"))
    assert draft["review_id"] != initial["review_id"] and draft["excluded"] == 3
    assert "new.py" not in draft["body"] and "cost.py" in draft["text"]
    src.write_text("def cost(n: int):\n    return n * 5\n")
    assert json.loads(invoke("--json"))["stale"]
    assert initial["review_id"] != flow.review(root)["review_id"]


def test_prevent_replay_after_edit_and_on_other_branch(repo, monkeypatch):
    root, git = repo
    src = root / "cost.py"
    src.write_text("def cost(n: int):\n    return n * 3\n")
    token, = flow.review(root, mode="inspect")["run_once"]
    monkeypatch.setattr(reviewchecks, "run", lambda *a, **kw: pytest.fail("stale approval"))
    with pytest.raises(ValueError):
        flow.review(root, mode="inspect", run_once=[token])
    git("switch", "-qc", "another")
    flow.review(root, mode="inspect")
    with pytest.raises(ValueError, match="stale"):
        flow.review(root, run_once=[token])
    git("switch", "-q", "feature")
    src.write_text("def cost(n: int):\n    return n * 4\n")
    with pytest.raises(ValueError, match="stale"):
        flow.review(root, run_once=[token])


def test_retry_only_once_and_publish_evidence_on_matching_revision(repo, monkeypatch):
    root, git = repo
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 3\n")
    git("commit", "-qam", "Change cost")
    calls = []

    def execute(root, *, base, check):
        calls.append(base)
        if len(calls) == 1:
            return dict(check, detail="Missing runtime")
        return dict(check, state="passed", detail="Private", evidence="Public result")

    monkeypatch.setattr(reviewchecks, "run", execute)
    one, = flow.review(root, mode="inspect")["run_once"]
    failed = flow.review(root, run_once=[one])
    assert "Missing runtime" in failed["text"] and failed["untested"]
    two, = failed["run_once"]
    assert one != two
    with pytest.raises(ValueError):
        flow.review(root, run_once=[one])
    passed = json.loads(invoke("review", "--run-once", two, "--json"))
    assert not passed["run_once"] and not passed["untested"]
    assert "Public result" in json.loads(invoke("pr", "--json"))["body"]
    (root / "cost.py").write_text("def cost(n): return 0")
    assert "Public result" not in invoke("review", "--no-run", "--json")
    assert "Public result" in json.loads(invoke("pr", "--json"))["body"]
    assert len(calls) == 2


def test_no_base_and_invalid_base(repo):
    root, git = repo
    git("branch", "-D", "main")
    assert "local edits only" in invoke("review")
    with pytest.raises(ValueError, match="target branch"):
        flow.committed(root)
    with pytest.raises(ValueError):
        flow.review(root, base="release~1")
    assert flow.context(root, base="release")["scope"]["base"] == "release"


def test_late_result_is_discarded_and_watch_recovers(repo, monkeypatch, capsys):
    root, _ = repo
    src = root / "cost.py"
    src.write_text("def cost(n: int):\n    return n * 3\n")
    orig = reviewchecks.inspect
    calls = []

    def inspect(*args, **kw):
        calls.append(1)
        result = orig(*args, **kw)
        if len(calls) == 1:
            src.write_text("def cost(n: int):\n    return n * 4\n")
        return result

    def tick(_):
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(reviewchecks, "inspect", inspect)
    monkeypatch.setattr(changecli.time, "sleep", tick)
    with pytest.raises(KeyboardInterrupt):
        changecli._watch(root, "", False)
    text = capsys.readouterr().out
    assert "Compare cost" in text and "--run-once" not in text
    assert flow.review(root, mode="inspect")["cached"]


def test_commit_history_without_project_setup(repo):
    root, _ = repo
    result = flow.context(root, paths=["cost.py"])
    assert result["recent"][0].endswith(" Start")
    assert result["recent"][0] in result["text"]


def test_json_watch_sends_new_permissions_for_same_named_test(repo, monkeypatch, capsys):
    root, _ = repo
    test = root / "test_cost.py"
    test.write_text("def test_cost(): assert 1 == 2")
    ticks = []

    def tick(_):
        ticks.append(1)
        if len(ticks) == 1:
            test.write_text("def test_cost(): assert 1 == 1")
        if len(ticks) > 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(changecli.time, "sleep", tick)
    with pytest.raises(KeyboardInterrupt):
        changecli._watch(root, "", True)
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["review_id"] != second["review_id"] and first["run_once"] != second["run_once"]


def test_committed_inspection_racing_a_save_is_never_cached(repo, monkeypatch):
    root, git = repo
    src = root / "cost.py"
    src.write_text("def cost(n): return n * 3")
    git("commit", "-qam", "New cost")

    def inspect(*args, **kwargs):
        src.write_text("def cost(")
        return []

    monkeypatch.setattr(reviewchecks, "inspect", inspect)
    with pytest.raises(flow.ChangedDuringReview):
        flow.committed(root)
    assert not list(flow._dir(root).glob("r_*.json"))


def test_moving_target_invalidates_current_result(repo):
    root, git = repo
    (root / "cost.py").write_text("def cost(n: int): return n * 3")
    git("commit", "-qam", "Change cost")
    initial = flow.review(root, base="release")
    git("branch", "-f", "release", "HEAD")
    assert flow.review(root, mode="status")["stale"]
    assert flow.review(root)["review_id"] != initial["review_id"]


def test_typescript_query_uses_existing_sqlite_proof_through_to_pr(repo):
    from codecop.proofs import store

    root, git = repo
    git("switch", "main")
    (root / "schema.sql").write_text("CREATE TABLE orders(id int primary key, user_id int, total int);")
    (root / "codecop.toml").write_text('[discover]\ndefault_engine="sqlite"\n[prove]\nci_sizes_max=0\n')
    git("add", "schema.sql", "codecop.toml")
    git("commit", "-qm", "Add orders schema")
    git("switch", "-qc", "orders")
    source = root / "db.ts"
    source.write_text("import Database from 'better-sqlite3';\nconst db = new Database('data.db');\n"
                      "export function getOrders() { return db.prepare('SELECT total FROM orders WHERE user_id = ?').all(1); }\n")
    git("add", "db.ts")
    git("commit", "-qm", "Read orders")
    first = json.loads(invoke("review", "--no-run", "--json"))
    assert any(a["title"] == "Database query" for a in first["available"])
    assert not store.load(root)
    result = reviewmcp.call(root, "review", {})["structuredContent"]
    assert "Partly checked" in result["text"] and "Load testing disabled" in result["text"]
    assert not result["available"]
    records = store.load(root)
    assert any(r.get("state") == "reads no more" and r["basis"] == "shown" for r in records)
    assert "Partly checked" in invoke("review")
    preview = json.loads(invoke("pr", "--json"))
    assert "1 local execution check passed" in preview["body"]
    assert "load limits" in preview["body"]
    source.write_text("// local edit\n")
    assert json.loads(invoke("pr", "--json"))["body"] == preview["body"]
    assert store.load(root) == records


def test_default_review_runs_eligible_checks_once_across_cli_and_mcp(repo, monkeypatch):
    root, git = repo
    (root / "cost.py").write_text("def cost(n: int):\n    return n * 3\n")
    (root / "test_cost.py").write_text("def test_cost():\n    assert cost(2) == 6\n")
    git("add", "cost.py", "test_cost.py")
    git("commit", "-qm", "Change cost")
    calls = []

    def execute(root, *, base, check):
        calls.append(check["path"])
        return dict(check, state="passed", detail="Passed", evidence="Test result")

    monkeypatch.setattr(reviewchecks, "run", execute)
    invoke("review", "--no-run")
    invoke("pr")
    assert not calls
    result = json.loads(invoke("review", "--json"))
    assert sorted(calls) == ["cost.py", "test_cost.py"]
    assert not result["available"]
    assert reviewmcp.call(root, "review", {})["structuredContent"]["cached"]
    assert len(calls) == 2


def test_postgres_sizing_is_on_by_default(repo, monkeypatch):
    from codecop.engines import base
    from codecop.proofs import items, run

    root, _ = repo
    (root / "db.ts").write_text("import { Pool } from 'pg';\nconst db = new Pool();\n"
                                "export function getOrders() { return db.query('SELECT total FROM orders'); }\n")
    calls = []

    def measured(root, change, item, states, found, settings, config):
        assert settings["sizes_where"] == "local"
        assert base.LOCAL_IMAGES_ONLY.get()
        calls.append(states)
        return [], []

    monkeypatch.setattr(base, "image_ready", lambda image, *, pull: (not pull, "local"))
    monkeypatch.setattr(run, "run_states", measured)
    invoke("review", "--no-run")
    assert not calls
    invoke("review")
    assert any(items.FIGURES in states for states in calls)
    assert not base.LOCAL_IMAGES_ONLY.get()
