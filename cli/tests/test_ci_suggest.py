"""`codecop ci suggest`: sandbox-verified rewrites whose code change lands on lines of the pull request's diff.

No agent, no sandbox, no network: a real git repository in a temp dir and a hand-made out dir in `codecop apply`'s shapes.
"""

import json
from pathlib import Path

from typer.testing import CliRunner

import sample_pr_repo
from codecop import cicmd, cli
from codecop.apply import patch as patch_mod

BASE = ("def old(conn):\n    return conn.execute(\n        \"SELECT id FROM orders WHERE date_trunc('day', created_at) = %(d)s\",\n"
        "        {\"d\": 1})\n" + "\n" * 4)
HEAD = BASE + ("\ndef paid_on_day(conn, day):\n    return conn.execute(\n"
               "        \"SELECT id FROM orders WHERE created_at::date = %(day)s::date\",\n        {\"day\": day})\n")
WIN = {"verdict": "win", "scales": [{"rows": 100000, "baseline": {"read_rows": 100000}, "variant": {"read_rows": 410}}]}


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    """The pull request adds `paid_on_day` (its query on line 12) below an untouched query (line 3). The out dir has three
    verified plans: a rewrite of the new query, a rewrite of the old one, an index; and one unverified finding."""
    root = tmp_path / "shop"
    sample_pr_repo.write(root, {"app/orders.py": BASE})
    sample_pr_repo.git(root, "init", "-q", "-b", "main")
    sample_pr_repo.git(root, "add", "-A")
    sample_pr_repo.git(root, "commit", "-q", "-m", "base")
    sample_pr_repo.git(root, "checkout", "-q", "-b", "feature")
    (root / "app/orders.py").write_text(HEAD)
    sample_pr_repo.git(root, "commit", "-qam", "paid on day")
    out = tmp_path / "out"
    (out / "apply").mkdir(parents=True)
    findings, plans = [], []
    for n, (fid, old_line, new_line, delivery) in enumerate([
            ("Q-001", "created_at::date = %(day)s::date", "created_at >= %(day)s::date AND created_at < %(day)s::date + 1", "patch"),
            ("Q-002", "date_trunc('day', created_at) = %(d)s", "created_at >= %(d)s AND created_at < %(d)s + interval '1 day'", "patch"),
            ("Q-003", "", "", "migration")]):
        findings.append({"finding": fid, "id": f"fp{n}", "title": "t", "status": "verified", "kind": "query", "variants": [WIN]})
        plan = {"finding": fid, "dir": fid, "variant": {"verdict": "win", "tradeoffs": []}, "delivery": delivery, "patch": None}
        if old_line:
            diff = patch_mod._unified(HEAD, HEAD.replace(old_line, new_line), "app/orders.py")
            (out / "apply" / fid).mkdir()
            (out / "apply" / fid / "code.diff").write_text(diff)
            plan["patch"] = {"diff": diff, "new_sql": new_line}
        plans.append(plan)
    findings.append({"finding": "Q-004", "id": "fp9", "title": "t", "status": "unverified", "kind": "query", "variants": []})
    # an advisor's verified index: a plan with no finding of its own, a schema change
    plans.append({"finding": "TS-001", "dir": "TS-001", "variant": {"verdict": "win", "tradeoffs": []}, "delivery": "migration",
                  "source": "advisor", "patch": None})
    (out / "findings.json").write_text(json.dumps({"engine": "postgres", "findings": findings}))
    (out / "apply" / "plan.json").write_text(json.dumps({"plans": plans}))
    (out / "comment.md").write_text(cicmd.MARKER + "\n### CodeCop · 1 new\n\n<sub>notes</sub>\n")
    return root, out


def suggest(root: Path, out: Path):
    return CliRunner().invoke(cli.app, ["ci", "suggest", str(root), "--out", str(out), "--changed-since", "main",
                                        "--markdown", str(out / "comment.md")])


def test_only_verified_rewrites_inside_the_diff_are_suggested(tmp_path):
    root, out = _repo(tmp_path)
    assert cicmd.pr_hunks(root, "main") == {"app/orders.py": [(6, 13)]}, "the added lines and 3 lines of context above them"
    done = suggest(root, out)
    assert done.exit_code == 0, done.output
    doc = json.loads((out / "suggestions.json").read_text())
    assert [s["finding_id"] for s in doc["suggestions"]] == ["Q-001"]
    s = doc["suggestions"][0]
    assert (s["path"], s["start_line"], s["line"], s["fingerprint"]) == ("app/orders.py", 12, 12, "fp0")
    assert s["replacement"] == "        \"SELECT id FROM orders WHERE created_at >= %(day)s::date AND created_at < %(day)s::date + 1\",\n"
    assert s["proof"] == {"metric": "rows read", "before": 100000, "after": 410} and len(s["variant_hash"]) == 8
    # Q-003's index and the advisor's table suggestion are not on the diff: whole-scan schema changes, not this PR's
    assert doc["skipped"] == {"not_verified": 1, "trade_off": 0, "no_exact_location": 0, "outside_diff": 1, "schema_change": 0}
    assert doc["not_suggested"] == [{"finding_id": "Q-002", "engine": "postgres", "why": "outside_diff",
                                     "reason": "app/orders.py:3-3 is not in the pull request's diff"}]
    assert "Suggested on the diff: 1\n\n<sub>" in (out / "comment.md").read_text()
    assert "Schema changes" not in (out / "comment.md").read_text()
    assert suggest(root, out).exit_code == 0
    assert (out / "comment.md").read_text().count("Suggested on the diff") == 1, "running it again replaces the line"


def test_a_verified_rewrite_is_suggested_when_apply_planned_a_schema_change(tmp_path):
    """Q-001's best verified fix is an index (apply plans the migration), but a rewrite was verified too: the rewrite is
    suggested on the diff (made by apply's own planner) and the schema change is still counted for the comment."""
    root, out = _repo(tmp_path)
    doc = json.loads((out / "findings.json").read_text())
    q1 = doc["findings"][0]
    q1.update(site={"file": "app/orders.py", "line": 12, "symbol": "paid_on_day"}, tables=["orders"], params={"day": "2026-01-01"},
              original_sql="SELECT id FROM orders WHERE created_at::date = %(day)s::date",
              baseline_sql="SELECT id FROM orders WHERE created_at::date = {day:String}::date",
              variants=[{**WIN, "kind": "index", "setup_sql": ["CREATE INDEX ON orders ((created_at::date))"]},
                        {**WIN, "kind": "rewrite", "tradeoffs": [],
                         "sql": "SELECT id FROM orders WHERE created_at >= {day:String}::date AND created_at < {day:String}::date + 1"}])
    doc["engine"] = "postgres"
    doc["repo"] = {"root": str(root)}
    (out / "findings.json").write_text(json.dumps(doc))
    plans = json.loads((out / "apply" / "plan.json").read_text())
    plans["plans"][0].update(delivery="migration", patch=None)
    (out / "apply" / "plan.json").write_text(json.dumps(plans))
    assert suggest(root, out).exit_code == 0
    got = json.loads((out / "suggestions.json").read_text())
    assert [(s["finding_id"], s["line"]) for s in got["suggestions"]] == [("Q-001", 12)]
    assert "created_at >= %(day)s::date AND created_at < %(day)s::date + 1" in got["suggestions"][0]["replacement"]
    assert got["skipped"]["schema_change"] == 1, "Q-001's index (its call site is on the diff); not Q-003 or the advisor's"
    assert "Schema changes: 1 (open in CodeCop)" in (out / "comment.md").read_text()


def test_a_trade_off_is_not_suggested(tmp_path):
    root, out = _repo(tmp_path)
    doc = json.loads((out / "apply" / "plan.json").read_text())
    doc["plans"][0]["variant"]["tradeoffs"] = ["more memory"]
    (out / "apply" / "plan.json").write_text(json.dumps(doc))
    assert suggest(root, out).exit_code == 0
    got = json.loads((out / "suggestions.json").read_text())
    assert got["suggestions"] == [] and got["skipped"]["trade_off"] == 1
    assert got["not_suggested"][0]["reason"] == "the verified rewrite is a trade-off: more memory"


class Console:
    """The console's run list: runs filtered by branch and engine the way GET /orgs/{org}/runs does."""

    def __init__(self, runs: list[dict]):
        self.runs, self.seen = runs, []

    def request(self, method, path, timeout=None):
        from urllib.parse import parse_qs, urlsplit
        q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
        self.seen.append(q.get("branch"))
        return {"data": [r for r in self.runs if r["engine"] == q["engine"] and ("branch" not in q or r["branch"] == q["branch"])],
                "next_cursor": None}


def _run(rid: str, branch: str, commit: str, engine: str = "postgres") -> dict:
    return {"id": rid, "branch": branch, "commit": commit, "engine": engine, "project": {"name": "shop"}, "bundle_received_at": "x"}


def test_base_run_rule_branch_then_commit_on_base(tmp_path):
    root, _ = _repo(tmp_path)
    main = sample_pr_repo.git(root, "rev-parse", "main")
    feature = sample_pr_repo.git(root, "rev-parse", "feature")
    # a hosted scan of main checked out detached: the CLI recorded branch HEAD
    detached = Console([_run("run_feature", "HEAD", feature), _run("run_main", "HEAD", main), _run("run_ch", "HEAD", main, "clickhouse")])
    got = cicmd.base_run(detached, "acme", "shop", "main", "postgres", root)
    assert (got["id"], got["base_rule"]) == ("run_main", "commit_on_base"), "a run whose commit is not on main is never the base"
    assert detached.seen == ["main", None]
    named = Console([_run("run_named", "main", main), _run("run_main", "HEAD", main)])
    assert cicmd.base_run(named, "acme", "shop", "main", "postgres", root)["base_rule"] == "branch", "a run recorded on main wins"
    assert cicmd.base_run(detached, "acme", "shop", "release", "postgres", root) is None, "no such branch here: no base"
    assert cicmd.base_run(detached, "acme", "shop", "main", "postgres", None) is None, "without a checkout only the branch rule"
    sample_pr_repo.git(root, "checkout", "-q", "main")
    (root / "README").write_text("moved on\n")
    sample_pr_repo.git(root, "add", "-A")
    sample_pr_repo.git(root, "commit", "-qm", "main moves on")
    later = sample_pr_repo.git(root, "rev-parse", "main")
    sample_pr_repo.git(root, "checkout", "-q", "feature")
    scope = {"base": main}
    assert cicmd.behind_of(root, {"postgres": {"id": "r", "commit": later, "base_rule": "commit_on_base"}}, scope) == \
        {"commit": later, "commits": 0, "ahead": 1, "rule": "commit_on_base", "run": "r"}
    line = cicmd.context_line("abc1234", "main", {"commit": later, "commits": 0, "ahead": 1}, None, {})
    assert "(1 commit past the branch point)" in line


def test_changing_code_is_how_a_rewrite_is_delivered_not_a_trade_off(tmp_path):
    root, out = _repo(tmp_path)
    doc = json.loads((out / "apply" / "plan.json").read_text())
    doc["plans"][0]["variant"]["tradeoffs"] = ["code_change"]          # what the sandbox records for every rewrite
    (out / "apply" / "plan.json").write_text(json.dumps(doc))
    assert suggest(root, out).exit_code == 0
    got = json.loads((out / "suggestions.json").read_text())
    assert [s["finding_id"] for s in got["suggestions"]] == ["Q-001"] and got["skipped"]["trade_off"] == 0
    doc["plans"][0]["variant"]["tradeoffs"] = ["code_change", "changes_results"]
    (out / "apply" / "plan.json").write_text(json.dumps(doc))
    assert suggest(root, out).exit_code == 0
    got = json.loads((out / "suggestions.json").read_text())
    assert got["suggestions"] == [] and got["not_suggested"][0]["reason"] == "the verified rewrite is a trade-off: changes_results"


def test_replaced_lines_joins_changes_of_one_hunk_and_skips_pure_inserts():
    diff = "--- a/f.py\n+++ b/f.py\n@@ -3,5 +3,5 @@\n a\n-b\n+B\n c\n-d\n+D\n e\n@@ -20,2 +20,3 @@\n x\n+y\n z\n"
    assert cicmd.replaced_lines(diff) == [{"path": "f.py", "start_line": 4, "line": 6, "replacement": "B\nc\nD\n"}]


def test_headline_counts_first():
    row = {"status": "verified"}
    assert cicmd.headline([{"new": [row, {}], "worse": [{}]}]) == "### CodeCop · 2 new · 1 worse · 1 verified fix · 1 call site"
    # findings that share one fix count once; a trade-off is never a verified fix
    ix = {"key": "index|postgres|member|btree|org_id||", "label": "Index", "text": "CREATE INDEX ON member (org_id)"}
    rows = [{"status": "verified", "fix": ix, "file": f"a{i}.ts", "line": 3, "id": f"s{i}"} for i in range(3)]
    rows.append({"status": "verified", "fix": ix, "file": "t.ts", "line": 1, "id": "t", "trade_off": True})
    assert cicmd.headline([{"new": rows, "worse": []}]) == "### CodeCop · 4 new · 1 verified fix · 3 call sites"
    assert cicmd.headline([{"new": [], "worse": []}]) == "### CodeCop · No new findings"
    line = cicmd.context_line("a1b2c3d4e5", "main", {"commit": "9f8e7d6c", "commits": 3}, {"sites": 14, "sites_total": 212},
                              {"cost_usd": 1.84})
    assert line == "`a1b2c3d` vs `main` scan of `9f8e7d6` (3 commits behind) · 14 call sites in scope of 212 · est. cost $1.84"
    assert "Free look: rules and advisor, 14 call sites not judged by the agent" in cicmd.context_line(
        "", "main", None, {"sites": 14, "sites_total": 20}, {"no_agent": True})
