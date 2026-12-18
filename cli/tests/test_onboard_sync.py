"""Knowledge sync via the local SQLite store and a simulated authenticated console."""
from copy import deepcopy

import pytest

from codecop import client, learnings, onboarding, onboard_sync
from codecop.proofs import push

TEAM = dict(server="https://example.org", org="my org", project="shop", repo="shop/api")


@pytest.fixture
def console(monkeypatch):
    class Console:
        def __init__(self):
            self.notes = {}
            self.posts = []
            self.offline = False
            self.interrupt = False

        def request(self, method, path, body=None, timeout=None):
            assert path.startswith("/api/v1/orgs/my%20org/projects/shop/learnings")
            if self.offline:
                raise client.ApiError(0, "unreachable", "offline")
            if method == "GET":
                return {"data": deepcopy(list(self.notes.values()))}
            assert method == "POST" and path.endswith("/sync")
            note = body["entry"]
            eid = note["id"]
            assert body["base_hash"] == (learnings.content_hash(self.notes[eid]) if eid in self.notes else "")
            self.posts.append(eid)
            self.notes[eid] = dict(note, by="user:verified" if note["basis"] == "user" else "agent:codex@verified")
            if self.interrupt:
                raise client.ApiError(0, "connection_lost", "offline")
            return self.notes[eid]

    server = Console()
    monkeypatch.setattr(client, "load_token", lambda _: "fake")
    monkeypatch.setattr(client, "load_settings", lambda: {"org": TEAM["org"]})
    monkeypatch.setattr(client, "server_url", lambda _: TEAM["server"])
    monkeypatch.setattr(push, "team_remote_name", lambda _: TEAM["repo"])
    monkeypatch.setattr(client, "Client", lambda *args: server)
    return server


def test_setup_consent_destination_and_privacy(tmp_path, console):
    onboarding.save(tmp_path, {"key": "product"}, "Handles orders")
    onboarding.save(tmp_path, {"key": "scope", "tables": ["orders"]}, "tenant_id")
    onboarding.save(tmp_path, {"key": "rows:orders"}, "1,234")
    onboarding.save(tmp_path, {"key": "schema_source"}, "/private/checkouts/shop")
    onboarding.update(tmp_path, team=TEAM)
    prompts = []
    onboard_sync.sync(tmp_path, TEAM, prompts.append)
    assert not console.posts
    assert "3 existing" in prompts[0] and "my org/shop" in prompts[0]
    assert "Shared 3" in onboard_sync.sync(tmp_path, TEAM, lambda _: True)
    assert "tenant_id" in str(console.notes) and "private" not in str(console.notes)
    assert all(n["basis"] == "user" for n in console.notes.values())
    onboard_sync.sync(tmp_path, TEAM, prompts.append)
    assert len(prompts) == 1 and len(console.posts) == 3
    onboarding.save(tmp_path, {"key": "rows:events"}, "35")
    onboard_sync.sync(tmp_path, TEAM)
    assert len(console.posts) == 4


def test_setup_retry_after_lost_ack_and_remote_revision(tmp_path, console):
    onboarding.update(tmp_path, team=TEAM)
    onboarding.save(tmp_path, {"key": "product"}, "Handles orders")
    console.offline = True
    assert "Retry" in onboard_sync.sync(tmp_path, TEAM)
    console.offline = False
    console.interrupt = True
    assert "Retry" in onboard_sync.sync(tmp_path, TEAM)
    console.interrupt = False
    onboard_sync.sync(tmp_path, TEAM)
    eid, = console.posts
    assert learnings.Store(tmp_path, None).must(eid)["by"] == "user:verified"
    console.notes[eid]["text"] = "Handles refunds"
    onboard_sync.refresh(tmp_path, TEAM)
    local = learnings.Store(tmp_path, None)
    assert local.must(eid)["text"] == "Handles refunds"
    local.revise(eid, by="user:dev", text="Handles payments")
    assert "Shared 1" in onboard_sync.sync(tmp_path, TEAM)
    assert console.notes[eid]["text"] == "Handles payments"


def test_conflicts_remain_visible_and_require_resolution(tmp_path, console):
    onboarding.update(tmp_path, team=TEAM)
    onboarding.save(tmp_path, {"key": "product"}, "Handles orders")
    onboard_sync.sync(tmp_path, TEAM)
    eid, = console.posts
    learnings.Store(tmp_path, None).revise(eid, by="user:dev", text="Handles returns")
    console.notes[eid]["text"] = "Handles refunds"
    assert eid in onboard_sync.sync(tmp_path, TEAM)
    assert console.posts == [eid]
    assert learnings.Store(tmp_path, None).must(eid)["text"] == "Handles returns"
    onboard_sync.sync(tmp_path, TEAM, resolve=lambda *args: True)
    assert learnings.Store(tmp_path, None).must(eid)["text"] == "Handles refunds"


def test_no_cross_organisation_reads_or_uploads(tmp_path, console, monkeypatch):
    onboarding.update(tmp_path, team=TEAM)
    onboarding.save(tmp_path, {"key": "product"}, "Handles orders")
    monkeypatch.setattr(push, "team_remote_name", lambda _: "")
    assert not onboard_sync.sync(tmp_path, TEAM)
    assert not console.posts
    onboarding.update(tmp_path, team=dict(TEAM, org="elsewhere"))
    assert learnings.Store(tmp_path, None).entries() == []
    assert not onboard_sync.sync(tmp_path, TEAM, lambda _: True)
    onboarding.update(tmp_path, team=TEAM)
    monkeypatch.setattr(client, "load_token", lambda _: None)
    assert learnings.Store(tmp_path, None).entries()[0]["text"] == "Handles orders"
    assert not onboard_sync.connected(tmp_path)


def test_teammates_can_read_cached_agent_claims_offline(tmp_path, console):
    first, second = tmp_path / "first", tmp_path / "second"
    for root in [first, second]:
        root.mkdir()
        onboarding.update(root, team=TEAM)
    st = learnings.Store(first, None)
    doc, _ = st.add(kind="caveat", basis="claimed", text="Daily imports.", about=["table:orders"], by="agent:codex@me")
    onboarding.save(first, {"key": "rows:orders"}, "45")
    onboard_sync.sync(first, TEAM)
    assert "1 confirmed" in onboard_sync.refresh(second, TEAM)
    console.offline = True
    onboard_sync.refresh(second, TEAM)
    saved = learnings.Store(second, None).must(doc["id"])
    assert saved["basis"] == "claimed" and saved["by"] == "agent:codex@verified"
    assert onboarding.team_facts(second)["rows:orders"]["value"] == 45


def test_semantic_conflict_and_duplicate(tmp_path, console):
    first, second = tmp_path / "first", tmp_path / "second"
    for root in [first, second]:
        root.mkdir()
        onboarding.update(root, team=TEAM)
        onboarding.save(root, {"key": "product"}, "Handles orders")
    onboarding.save(first, {"key": "rows:orders"}, "45")
    onboarding.save(second, {"key": "rows:orders"}, "54")
    onboard_sync.sync(first, TEAM)
    assert "rows:orders" in onboard_sync.sync(second, TEAM)
    assert len(console.posts) == 2
    onboard_sync.sync(second, TEAM, resolve=lambda *a: True)
    assert len([n for n in learnings.Store(second, None).entries() if n["status"] == "active"]) == 2


def test_no_implicit_replay_of_local_only_note_or_scan_upload(tmp_path, console):
    from codecop import mcpserver, statedir, mcptools
    onboarding.update(tmp_path, team=TEAM)
    server = mcpserver.Server(None, None, root=tmp_path, extended=True)
    result = mcptools.call(server, "note", {"kind": "caveat", "about": "table:orders", "text": "Local only.", "where": "local"})
    assert not result["isError"] and len(learnings.Store(tmp_path, None).entries()) == 1
    assert not learnings.bundle_section(tmp_path, statedir.default_out(tmp_path))
    onboard_sync.sync(tmp_path, TEAM)
    assert not console.posts
