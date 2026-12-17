"""Citations from the active coding agent are claims. No model or scan needed."""
import pytest

from codecop.archmap import behavior
from codecop.proofs.change import git


def commit(root):
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "snapshot")
    return git(root, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    file = root / "total.py"
    file.write_text("def fraction(count, total):\n    return count / 100\n")
    base = commit(root)
    file.write_text("def fraction(count, total):\n    return count / total\n")
    return root, base


CLAIM = dict(element="Percent", before="Always uses 100.", before_at=["total.py:2"],
             after="Uses all matching rows.", after_at=["total.py:2"], unresolved="No production counts.")


def test_cited_behavior_survives_commit_and_unrelated_push(repo):
    root, base = repo
    behavior.submit(root, CLAIM, base=base)
    behavior.submit(root, CLAIM, base=base)
    assert behavior.current(root, base) == [CLAIM]
    head = commit(root)
    (root / "other.py").write_text("pass")
    commit(root)
    assert behavior.current(root, base, "HEAD") == [CLAIM]
    assert behavior.current(root, head) == []
    # A condition outside the cited line can change the result.
    (root / "total.py").write_text("def fraction(count, total=0):\n    return count / total\n")
    assert behavior.current(root, base) == []
    assert behavior.current(root, base, "HEAD") == [CLAIM]
    assert not behavior.current(root, base, commit(root))


def test_new_untracked_file_and_unresolved_element_guidance(repo):
    root, base = repo
    (root / "Chart.tsx").write_text("export const Chart = () => <div/>;")
    doc = {"change": {"base": base}, "ui_changes": {"elements": [
        {"file": "Chart.tsx", "line": 1, "lineage": [{"stop": "No SQL"}]}]}}
    text = behavior.guidance(root, doc)
    assert "after_at" in text and "Chart.tsx:1" in text and len(text) < 260
    behavior.submit(root, dict(after="Adds a chart", after_at=["Chart.tsx:1"]), base=base)
    assert not behavior.guidance(root, doc)
    assert behavior.current(root, base, commit(root))


@pytest.mark.parametrize("bad", [
    {"after_at": ["../outside.py:2"]}, {"after_at": ["total.py:99"]}, {"after_at": ["total.py:1"]},
    {"before_at": []}, {"before_at": ["total.py:3"]}, {"before": ""}, {"after": ""},
    {"after_at": ["missing.py:1"]}, {"after_at": ["total.py:2", "private.env:1"]},
])
def test_refuses_bad_citations(repo, bad):
    root, base = repo
    with pytest.raises(ValueError):
        behavior.submit(root, {**CLAIM, **bad}, base=base)
    assert not behavior.current(root, base)


def test_ignored_and_symlink_targets_cannot_be_cited(repo):
    root, base = repo
    (root / ".gitignore").write_text("omitted.py\n")
    (root / "omitted.py").write_text("pass")
    (root / "alias.py").symlink_to(root / "total.py")
    for ref in ["omitted.py:1", "alias.py:1"]:
        with pytest.raises(ValueError):
            behavior.submit(root, dict(after="Bad", after_at=[ref]), base=base)


def test_local_escaping_and_aggregate_only_hosted_rendering(repo):
    root, base = repo
    note = {**CLAIM, "element": "@all </details> [link](here)"}
    row = behavior.submit(root, note, base=base)
    local = behavior.render([row])
    assert local.count("</details>") == 1 and "[link](here)" not in local and "@all" not in local
    assert "Behavior unverified" in local and "total.py:2" in local
    assert behavior.render([row], compact=True) == "Agent-reported behavior (1)"
    assert not behavior.render([])


def test_guidance_batches_gaps_then_stays_quiet(repo):
    root, base = repo
    doc = {"change": {"base": base}, "items": [{"kind": "code", "where": "total.py:2"}]}
    assert not behavior.guidance(root, doc)
    doc["items"].append({"kind": "query", "where": "total.py:2"})
    assert "total.py:2" in behavior.guidance(root, doc)
    widget = {"file": "Chart.tsx", "label": "Percent", "line": 7, "routes": ["/api"],
              "lineage": [{"stop": "Partial trace", "steps": [{"kind": "query"}]}]}
    doc["ui_changes"] = {"elements": [widget, {"file": "Other.tsx", "line": 3}]}
    text = behavior.guidance(root, doc)
    assert "Chart.tsx:7" in text and "filters" in text and "Other.tsx:3" in text
    behavior.submit(root, CLAIM, base=base)
    assert "Other.tsx:3" in behavior.guidance(root, doc)
    doc["ui_changes"]["elements"].pop()
    assert not behavior.guidance(root, doc)
    (root / "total.py").write_text("def fraction(count, total):\n    return 0\n")
    assert "Chart.tsx:7" in behavior.guidance(root, doc)
    widget["lineage"][0]["stop"] = ""
    assert not behavior.guidance(root, doc)


def test_claims_do_not_follow_sibling_pr_or_reverted_change(repo):
    root, base = repo
    git(root, "checkout", "-qb", "feature")
    behavior.submit(root, CLAIM, base=base)
    head = commit(root)
    git(root, "checkout", "-qb", "sibling")
    assert not behavior.current(root, base, head)
    git(root, "checkout", "-q", "feature")
    assert behavior.current(root, base, head) == [CLAIM]
    git(root, "checkout", base, "--", "total.py")
    assert not behavior.current(root, base)
    assert not behavior.current(root, base, commit(root))

def test_partial_note_is_not_requested_twice_or_applied_to_duplicate_labels(repo):
    root, base = repo
    first = dict(file="Chart.tsx", line=1, label="Percent")
    second = dict(file="Table.tsx", line=2, label="Percent")
    note = dict(CLAIM, after_at=["Chart.tsx:1", "total.py:2"])
    widgets = [first, second]
    doc = dict(change=dict(base=base), behavior=[note], ui_changes=dict(elements=widgets))
    assert behavior.matching(first, [note], widgets) == [note]
    assert behavior.matching(second, [note], widgets) == []
    guidance = behavior.guidance(root, doc)
    assert "Chart.tsx:1" not in guidance and "Table.tsx:2" in guidance


def test_submit_many_validates_entire_batch(repo):
    root, base = repo
    chart = dict(element="Chart", after="Chart shows the percentage", after_at=["Chart.tsx:1"])
    (root / "Chart.tsx").write_text("export const Chart = () => <div/>;")
    for bad in (dict(chart, after_at=["total.py:1"]), dict(chart, after_at=["Chart.tsx:7"]), CLAIM):
        with pytest.raises(ValueError):
            behavior.submit_many(root, [CLAIM, bad], base=base)
        assert behavior.current(root, base) == []
    assert behavior.submit_many(root, [CLAIM, chart], base=base) == [CLAIM, chart]
    assert behavior.current(root, base) == [CLAIM, chart]
    assert behavior.submit_many(root, [], base=base) == []
    with pytest.raises(ValueError):
        behavior.submit_many(root, CLAIM, base=base)


def test_widget_note_does_not_cover_its_neighbor_on_same_line():
    first = dict(file="Stats.tsx", line=8, label="Visits")
    second = dict(first, label="People")
    widgets = [first, second]
    note = dict(element="Visits", after_at=["Stats.tsx:8"])
    assert behavior.matching(first, [note], widgets) == [note]
    assert behavior.matching(second, [note], widgets) == []


def test_agent_ranges_cover_edited_lines_and_allow_supporting_tests(repo):
    root, base = repo
    (root / "test_math.py").write_text("def test_fraction():\n    assert fraction(1, 2) == .5\n")
    note = dict(CLAIM, before_at=["total.py:1-2"], after_at=["total.py:1-2", "test_math.py:1-2"],
                after="The total includes every row. " * 12)
    stored = behavior.submit(root, note, base=base)
    assert behavior.current(root, base, commit(root)) == [stored]
    widget = dict(file="total.py", line=2)
    assert behavior.matching(widget, [stored], [widget]) == [stored]
    assert "total.py:1-2" in behavior.render([stored])


@pytest.mark.parametrize("ref", ["total.py:2-1", "total.py:1-3", "total.py:1-9999", "test_math.py:1-2", "tests/private.env:1"])
def test_invalid_range_or_test_without_changed_source(repo, ref):
    root, base = repo
    (root / "test_math.py").write_text("def test_fraction():\n    assert True\n")
    with pytest.raises(ValueError):
        behavior.submit(root, dict(CLAIM, after_at=[ref]), base=base)


def test_worked_rule_links_each_revision_and_fixture(repo):
    root, base = repo
    fixture = root / "test math.py"
    fixture.write_text("count = 1\ntotal = 2\n")
    ref = "test math.py:1-2"
    note = dict(CLAIM, rule="Share = count ÷ total", after_at=["total.py:2", ref],
                example=dict(before="1 ÷ 100 = 1%", after="1 ÷ 2 = 50%", at=ref))
    stored = behavior.submit(root, note, base=base)
    head = commit(root)
    rows = behavior.current(root, base, head)
    assert rows == [stored]
    text = behavior.render(rows * 2, repo="acme/shop", base=base, head=head)
    assert text.count("| Share = count ÷ total | 1 ÷ 100 = 1% | 1 ÷ 2 = 50% |") == 1
    assert f"/blob/{base}/total.py#L2" in text and f"/blob/{head}/test%20math.py#L1-L2" in text
    assert text.count(CLAIM["after"]) == 1 and CLAIM["unresolved"] in text
    assert "https://" not in behavior.render(rows, repo="acme/../other", base=base, head=head)
    fixture.write_text("count = 2\ntotal = 4\n")
    assert not behavior.current(root, base)


def test_connected_behavior_only_shares_explicitly_cleared_rules(repo):
    root, base = repo
    row = behavior.submit(root, dict(CLAIM, rule="When usage is absent", publish=True), base=base)
    private = dict(CLAIM, after="Internal result", unresolved="Internal limitation")
    text = behavior.render([private, row], compact=True)
    assert "| When usage is absent | Always uses 100. | Uses all matching rows. |" in text
    assert "Internal" not in text and "total.py" not in text and "No production counts" in text
    assert "Uses all" not in behavior.render([dict(row, publish="true")], compact=True)


@pytest.mark.parametrize("extra", [
    dict(publish="yes"), dict(publish=1), dict(rule="x" * 121),
    dict(example=dict(before="1", after="2", at="total.py:1")),
    dict(example=dict(before="", after="2", at="total.py:2")),
    dict(example=dict(before="1", after="2", at="total.py:2", status="shown")),
])
def test_invalid_publication_or_example_rejected(repo, extra):
    root, base = repo
    with pytest.raises(ValueError):
        behavior.submit(root, {**CLAIM, "rule": "Share", **extra}, base=base)


def test_plain_rule_escape_summary_dedup_and_no_lost_condition():
    rule = dict(CLAIM, rule="a|b [fake](link) @all", after="A literal | is accepted.")
    text = behavior.render([rule])
    assert r"a\|b" in text and r"literal \|" in text and "[fake]" not in text and "@all" not in text
    assert CLAIM["after"] not in behavior.render([CLAIM], summary=CLAIM["after"])
    long = dict(CLAIM, after="Condition. " * 22 + "Except for missing totals.")
    text = behavior.render([long])
    assert "Condition" not in text.split("<details>")[0] and "Except for missing totals." in text


def test_local_rule_keeps_escaped_example_and_gap():
    from codecop.elementview import _interpretations

    report = dict(element="metric", author=True, rule="Count <events>", claim="New", before="Old",
                  before_at=["rate.ts:1"], at=["rate.ts:2", "tests/rate.ts:5"],
                  example=dict(before="<none>", after="5", at="tests/rate.ts:5"), unresolved="Other tiers")
    html = _interpretations({"id": "metric"}, [report])
    assert "Count &lt;events&gt;" in html and "&lt;none&gt; → 5" in html
    assert "After · New" in html and "tests/rate.ts:5" in html and "Other tiers" in html
