"""Team context is read-only, tied to consent and independent of private worktree state."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from codecop import changecontext, client, onboarding, teamsync
from codecop.archmap import knowledge
from codecop.proofs.change import git, sha_of


@pytest.fixture
def connected(tmp_path, monkeypatch):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path / "config"))
    git(root, "init", "-qb", "main")
    git(root, "remote", "add", "origin", "https://github.com/acme/shop.git")
    git(root, "config", "user.email", "a@b.test")
    git(root, "config", "user.name", "Test")
    (root / "price.py").write_text("def price(n):\n    return n * 2\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Base")
    base = sha_of(root, "HEAD")
    (root / "price.py").write_text("def price(n):\n    return n * 3\n")
    git(root, "commit", "-qam", "Pricing")
    head = sha_of(root, "HEAD")
    git(root, "switch", "-qc", "next")
    team = dict(org="acme", repo="acme/shop", server="https://server.test", project="cart")
    sharing = dict(team, origin=teamsync._origin(root), categories=["testing"])
    onboarding.update(root, team=team, sharing=sharing)
    monkeypatch.setattr(client, "load_token", lambda _: "test")
    monkeypatch.setattr(client, "server_url", lambda _: team["server"])
    monkeypatch.setattr(client, "load_settings", lambda: {"org": team["org"]})
    summary = dict(id=5, repo=dict(full_name="acme/shop"), project="cart",
                   change=dict(head=head, base=base, pr_number=9, dirty=False))
    detail = dict(deepcopy(summary), behavior=[dict(rule="Unit price", after="Three per item", after_at=["price.py:2"])],
                  records=["private report"])
    requests = []

    def request(self, method, path, body=None, **kw):
        assert method == "GET" and body is None and 0 < kw["timeout"] <= 2
        requests.append(path)
        if path.endswith("/5"):
            return detail
        assert path.startswith("/api/v1/orgs/acme/proofs?project=cart&repo=acme%2Fshop&with_list=1&limit=")
        return {"data": [summary]}

    monkeypatch.setattr(client.Client, "request", request)
    return root, summary, detail, requests


def read(root, **kwargs):
    return changecontext.context(root, paths=["price.py"], goal="private objective", **kwargs).get("team_product", [])


def test_team_context_matches_source_without_sending_local_scope_or_caching(connected):
    root, _, _, requests = connected
    assert read(root) == ["PR #9 · price.py:2 · Unit price · Three per item"]
    assert len(requests) == 2 and all("private" not in url and "price.py" not in url for url in requests)
    assert not (knowledge.shared_dir(root) / "knowledge").exists()
    (root / "price.py").write_text("changed")
    assert not read(root)
    git(root, "commit", "-qam", "Different logic")
    assert not read(root)


def test_permission_and_destination_guards(connected):
    root, _, _, requests = connected
    state = onboarding.state(root)
    assert not read(root, remote=False)
    assert not read(root, remote=SimpleNamespace(repo_name="acme/elsewhere"))
    (root / "codecop.toml").write_text("[mcp]\nremote = false\n")
    assert not read(root)
    (root / "codecop.toml").unlink()
    for changes in [dict(paused=True), dict(categories=["work"]), dict(origin="other"), dict(project="wrong")]:
        onboarding.update(root, sharing=dict(state["sharing"], **changes))
        assert not read(root)
    onboarding.update(root, sharing=state["sharing"], team={})
    assert not read(root)
    assert not requests


def test_requires_real_ancestry_on_both_sides(connected):
    root, summary, detail, requests = connected
    git(root, "branch", "-f", "main", summary["change"]["base"])
    assert not read(root)
    git(root, "branch", "-f", "main", summary["change"]["head"])
    git(root, "switch", "-qc", "sibling", summary["change"]["base"])
    git(root, "cherry-pick", "-n", summary["change"]["head"])
    git(root, "commit", "-qm", "Different branch")
    assert not read(root)
    assert len(requests) == 2 and all("/proofs?" in path for path in requests)


def test_rejects_untrusted_detail_or_claims(connected):
    root, summary, detail, _ = connected
    detail["repo"]["full_name"] = "acme/other"
    assert not read(root)
    detail["repo"] = summary["repo"]
    detail["change"]["head"] = "b" * 40
    assert not read(root)
    detail["change"] = summary["change"]
    detail["behavior"] = [dict(after="Unchanged", after_at=["price.py:1"]),
                          dict(after="Private", after_at=["../outside.py:2"]),
                          dict(after="token=abcdef", after_at=["price.py:2"])]
    assert not read(root)


def test_limits_reads_and_handles_server_failure(connected, monkeypatch):
    root, summary, detail, _ = connected
    calls = []
    def request(self, method, path, **kwargs):
        calls.append(path)
        if "/proofs?" in path:
            return {"data": [dict(summary, id=i) for i in range(1, 13)]}
        return dict(detail, id=int(path.rsplit("/", 1)[1]))
    monkeypatch.setattr(client.Client, "request", request)
    assert len(read(root)) == 1 and len(calls) == 3

    def unavailable(*args, **kwargs):
        raise client.ApiError(403, "forbidden", "private details")
    monkeypatch.setattr(client.Client, "request", unavailable)
    assert read(root) == ["Recent team PR observations unavailable."]


def test_reports_include_product_area_and_caveat_but_no_test_status(connected):
    from codecop.productreview import team_reports
    root, _, detail, _ = connected
    detail["behavior"] = team_reports([dict(
        source="agent", interpreted=True, area="Checkout", rule="Unit price",
        before="Two per item", before_at=["price.py:2"], after="Three per item", after_at=["price.py:2"],
        unresolved="Check bulk discounts", status="distinguished", tests=["private_test.py::test_price"])], [])
    assert read(root) == ["PR #9 · price.py:2 · Unresolved · Checkout · Unit price · Three per item · Check bulk discounts"]
