import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from codecop_core import home, sync
from codecop_core.contracts import Item, Preview, Receipt, Scope, Sharing, make_item


def fixture(name, cls=Item):
    return cls.from_json((Path(__file__).parent / "fixtures" / (name + ".json")).read_text())


@pytest.fixture
def connected(tmp_path, monkeypatch):
    calls = []

    class Console(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer test-only":
                self.send_error(403)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            reply = dict(cursor=body["cursor"] + 1, items=[], accepted=[r["item"]["id"] for r in body["rows"]],
                         words={"components": ["cart", "checkout"], "needs": ["postgres"]})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    server = HTTPServer(("127.0.0.1", 0), Console)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    monkeypatch.delenv("CODECOP_TOKEN", raising=False)
    monkeypatch.delenv("CODECOP_SERVER", raising=False)
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.setattr(home, "repository", lambda root: "github.com/shop/web")
    monkeypatch.setattr(home, "checkout", lambda path=".": tmp_path)  # connect runs in this test's folder, wherever the suite runs
    (tmp_path / "config.toml").write_text(f'server="{url}"')
    (tmp_path / "credentials.json").write_text(json.dumps({url: "test-only"}))
    try:
        assert sync.main(["connect", "team/shop"]) == 0
        rt = home.open(tmp_path)
        scope = replace(fixture("scope", Scope), destination=rt.store.destination, project=rt.store.project)
        run = rt.store.begin(scope)
        rows = [make_item(run, rt.store.operation("cart.remove").id, (), "agent", "now", fixture(k).data)
                for k in ("learning", "fact", "work", "change")]
        rt.store.save(run.id, {"initial": rows})
        yield rt, run, rows, calls
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_sharing_publication_and_destination(connected):
    rt, run, rows, calls = connected
    store = rt.store
    assert sync.sync(rt).sent == 0
    assert calls[-1]["cursor"] == 1 and calls[-1]["rows"] == [] and not calls[-1]["files"]
    preview = replace(fixture("preview", Preview), run_id=run.id, item_ids=tuple(i.id for i in rows), uploads=())
    store.save_preview(preview)
    receipt = replace(fixture("receipt", Receipt), digest=preview.digest)
    with pytest.raises(ValueError):
        sync.published(rt, preview.id, receipt, "wrong")
    sync.published(rt, preview.id, receipt, preview.digest)
    store.save_sharing(Sharing(learnings=False))
    assert sync.sync(rt).sent == 1
    assert calls[-1]["rows"][0]["item"]["data"]["type"] == "Change"
    store.save_sharing(Sharing(testing=False, learnings=False))
    assert sync.sync(rt).sent == 0 and not calls[-1]["rows"]
    store.save_sharing(Sharing())
    assert sync.sync(rt).sent == 2
    assert all(r["pr"] == 7 for r in calls[-1]["rows"])
    assert sync.sync(rt).sent == 0
    assert sync.main(["connect", "team/another"]) == 0
    assert calls[-1]["cursor"] == 0 and not calls[-1]["rows"]
    assert home.open(rt.root).store.path != store.path


def test_unavailable_keeps_pending(connected, monkeypatch):
    rt, run, rows, calls = connected
    preview = replace(fixture("preview", Preview), run_id=run.id, item_ids=tuple(i.id for i in rows[2:]), uploads=())
    rt.store.save_preview(preview)
    receipt = replace(fixture("receipt", Receipt), digest=preview.digest)
    sync.published(rt, preview.id, receipt, preview.digest)
    with monkeypatch.context() as patch:
        def offline(*args):
            raise TimeoutError("test-only")
        patch.setattr(sync, "_exchange", offline)
        result = sync.sync(rt)
        assert result.pending == 1 and result.errors and "test-only" not in str(result)
    assert sync.sync(rt).sent == 1
    assert calls[-1]["cursor"] == 1


def test_proof_requires_publication_approval_and_unchanged_bytes(connected):
    import base64
    import hashlib
    from codecop_core.contracts import Blob, Report

    rt, run, rows, calls = connected
    store = rt.store
    op = rows[0].operation
    data = b"example"
    blob = Blob(hashlib.sha256(data).hexdigest(), "text/plain", len(data))
    path = rt.blobs / blob.sha256
    path.write_bytes(data)
    answer = make_item(run, op, (), "agent", "now", Report("screens", "[]", (blob,)))
    store.save(run.id, {"proof": [answer]})
    assert not sync.sync(rt).errors and not calls[-1]["files"]

    def publish(pid, uploads):
        preview = replace(fixture("preview", Preview), run_id=run.id, id=pid,
                          item_ids=(answer.id,), uploads=uploads)
        store.save_preview(preview)
        receipt = replace(fixture("receipt", Receipt), digest=preview.digest)
        sync.published(rt, pid, receipt, preview.digest)

    publish("without", ())
    assert not sync.sync(rt).errors and not calls[-1]["files"]
    publish("with", (blob,))
    path.write_bytes(b"changed")
    assert sync.sync(rt).pending == 1 and not calls[-1]["files"]
    path.write_bytes(data)
    assert sync.sync(rt).sent == 1
    assert calls[-1]["files"] == {blob.sha256: base64.b64encode(data).decode()}
    assert sync.sync(rt).sent == 0 and not calls[-1]["files"]


def test_publication_does_not_release_other_rows_in_same_run(connected):
    rt, run, rows, calls = connected
    approved = rows[-1]
    preview = replace(fixture("preview", Preview), run_id=run.id, item_ids=(approved.id,), uploads=())
    rt.store.save_preview(preview)
    receipt = replace(fixture("receipt", Receipt), digest=preview.digest)
    sync.published(rt, preview.id, receipt, preview.digest)
    later = make_item(run, approved.operation, (), "agent", "later", replace(approved.data, after="Later edit"))
    rt.store.save(run.id, {"later": [later]})
    assert sync.sync(rt).sent == 1
    assert [row["item"]["id"] for row in calls[-1]["rows"]] == [approved.id]
    assert sync.sync(rt).sent == 0 and not calls[-1]["rows"]


def test_rows_name_their_review_and_learning_outcomes_follow(connected):
    rt, run, rows, calls = connected
    learning = rows[0]
    preview = replace(fixture("preview", Preview), run_id=run.id, item_ids=(learning.id, rows[-1].id), uploads=())
    rt.store.save_preview(preview)
    sync.published(rt, preview.id, replace(fixture("receipt", Receipt), digest=preview.digest), preview.digest)
    assert sync.sync(rt).sent == 2
    assert {(r["branch"], r["title"]) for r in calls[-1]["rows"]} == {(run.scope.branch, preview.target.title)}
    assert calls[-1]["lifecycles"] == {}
    rt.store.transition([learning.id], "withdrawn")
    assert sync.sync(rt).sent == 0
    assert calls[-1]["lifecycles"] == {learning.id: "withdrawn"}


def test_team_words_come_first(connected):
    """The console's component and needs words for the whole project are kept and listed before this store's own."""
    rt, run, rows, calls = connected  # connecting has synced once
    assert rt.store.words() == [["postgres"], ["cart", "checkout"]]
    rt.store.save_team_words({"components": ["cart"]})
    assert rt.store.words() == [["postgres"], ["cart"]]


def test_connect_without_a_remote_changes_nothing(tmp_path, monkeypatch, capsys):
    import subprocess
    root = tmp_path / "web"
    root.mkdir()
    subprocess.run(["git", "-C", root, "init", "-q"], check=True)
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    monkeypatch.setenv("CODECOP_SERVER", "http://127.0.0.1:9")
    monkeypatch.chdir(root)
    assert sync.main(["connect", "team/shop"]) == 1 and "Set a Git remote" in capsys.readouterr().out
    assert home.destination(home.repository(root)) == "local"
    assert not list((tmp_path / "core").glob("*.sqlite3"))


def test_a_local_review_goes_on_after_connect(tmp_path, monkeypatch, capsys):
    """Connecting carries the review in progress: status, note and preview_pr go on from it, the next review is its next
    round."""
    import subprocess
    from codecop_core import surface
    root = tmp_path / "web"
    root.mkdir()
    for args in (("init", "-q", "-b", "topic"), ("remote", "add", "origin", "https://github.com/shop/web.git"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "--allow-empty", "-m", "base")):
        subprocess.run(["git", "-C", root, *args], check=True)
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    monkeypatch.setenv("CODECOP_SERVER", "http://127.0.0.1:9")
    monkeypatch.delenv("CODECOP_SECOND_LOOK", raising=False)
    monkeypatch.chdir(root)
    monkeypatch.setattr(sync, "_exchange", lambda destination, payload: dict(
        cursor=payload["cursor"] + 1, items=[], accepted=[r["item"]["id"] for r in payload["rows"]]))

    def call(name, **args):
        text, failed = surface.call(name, {"checkout": str(root), **args})
        assert not failed, text
        return text

    (root / "app.py").write_text("VALUE = 1\n")
    call("review", base="HEAD")
    first = home.open(root).store.for_checkout(root, "topic")
    assert sync.main(["connect", "team/shop"]) == 0
    rt = home.open(root)
    assert rt.store.destination != "local"
    capsys.readouterr()
    assert sync.main(["status"]) == 0 and "Follow the review hand-out." in capsys.readouterr().out
    call("note", text="Checked by hand.")
    call("preview_pr", title="Value", base="HEAD")
    (root / "app.py").write_text("VALUE = 2\n")
    call("review", base="HEAD")
    later = rt.store.for_checkout(root, "topic")
    assert later.id != first.id and later.lineage == first.lineage
    assert [r.id for r in rt.store.lineage(later.id)][0] == first.id


def test_proof_saved_local_only_is_sent_after_connect(tmp_path, monkeypatch):
    import subprocess
    from codecop_core import surface
    root = tmp_path / "web"
    root.mkdir()
    for args in (("init", "-q", "-b", "topic"), ("remote", "add", "origin", "https://github.com/shop/web.git"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "--allow-empty", "-m", "base")):
        subprocess.run(["git", "-C", root, *args], check=True)
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    monkeypatch.setenv("CODECOP_SERVER", "http://127.0.0.1:9")
    monkeypatch.chdir(root)
    sent = []
    monkeypatch.setattr(sync, "_exchange", lambda destination, payload: sent.append(payload) or dict(
        cursor=payload["cursor"] + 1, items=[], accepted=[r["item"]["id"] for r in payload["rows"]]))
    (root / "app.py").write_text("VALUE = 1\n")
    surface.call("review", {"checkout": str(root), "base": "HEAD"})
    rt = home.open(root)
    folder = Path(rt.store.handout(rt.store.for_checkout(root, "topic").id)["folder"])
    (folder / "proofs" / "run.txt").write_text("1 passed")
    (folder / "proofs" / "plan.txt").write_text("VALUE read once")
    surface.call("note", {"checkout": str(root), "review": "# Value fixed\n\nThe value is right now.", "findings": {"component": "x", "title": "Value was wrong", "where": "app.py:1",
                                                            "state": "fixed", "proof": "proofs/run.txt"},
                          "answers": {"app.py:1": {"answer": "see proofs/plan.txt", "part": "x", "name": "VALUE", "kind": "setting"}}})
    items = rt.store.current_items(rt.store.for_checkout(root, "topic").id)
    blob, = [b for i in items if i.kind == "finding" for b in i.data.blobs]
    answer, = [b for i in items if i.kind == "report" and i.data.field == "answers" for b in i.data.blobs]
    # A finished local review: connecting alone sends its records with their proof files.
    assert sync.main(["connect", "team/shop"]) == 0
    assert {blob.sha256, answer.sha256} <= set(sent[-1]["files"])
    fields = {r["item"]["data"].get("field"): r["item"]["data"].get("text", "") for r in sent[-1]["rows"]}
    assert "answers" in fields and "The value is right now." in fields.get("review", "")  # the review's texts go too
    # The next round carries the finding with its proof and sends the file from the connected project's copy.
    (root / "app.py").write_text("VALUE = 2\n")
    surface.call("review", {"checkout": str(root), "base": "HEAD"})
    text, _ = surface.call("note", {"checkout": str(root), "text": "Checked by hand."})
    assert "Proof missing" not in text and blob.sha256 in sent[-1]["files"]


def test_the_developers_words_stay_on_this_machine(tmp_path, monkeypatch):
    """Recorded messages reach the decisions look's folder; the pull request text and what is sent carry the decisions in
    the author's words only, with the session of the latest message."""
    import subprocess
    from codecop_core import hooks, surface
    root = tmp_path / "web"
    root.mkdir()
    for args in (("init", "-q", "-b", "main"), ("remote", "add", "origin", "https://github.com/shop/web.git"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "--allow-empty", "-m", "base")):
        subprocess.run(["git", "-C", root, *args], check=True)
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    monkeypatch.setenv("CODECOP_SERVER", "http://127.0.0.1:9")
    monkeypatch.delenv("CODECOP_SECOND_LOOK", raising=False)
    monkeypatch.chdir(root)
    sent = []
    monkeypatch.setattr(sync, "_exchange", lambda destination, payload: sent.append(json.dumps(payload)) or dict(
        cursor=payload["cursor"] + 1, items=[], accepted=[r["item"]["id"] for r in payload["rows"]]))
    word = "Zanzibar-limit"
    for session, prompt in (("s0", "an older task on main"), ("s1", f"Keep the page size at 50, {word}")):
        hooks.record({"session_id": session, "cwd": str(root), "prompt": prompt})
    subprocess.run(["git", "-C", root, "checkout", "-q", "-b", "topic"], check=True)
    hooks.record({"session_id": "s1", "cwd": str(root), "prompt": f"Yes for all, {word}"})
    assert sync.main(["connect", "team/shop"]) == 0

    def call(name, **args):
        text, failed = surface.call(name, {"checkout": str(root), **args})
        assert not failed, text
        return text

    (root / "app.py").write_text("PAGE = 20\n")
    handout = call("review", base="main")
    rt = home.open(root)
    run = rt.store.for_checkout(root, "topic")
    folder = Path(rt.store.handout(run.id)["folder"])
    said = (folder / "messages.md").read_text()
    assert said.count(word) == 2 and "older task" not in said and "decisions-brief.md" in handout
    assert str(folder / "messages.md") in (folder / "decisions-brief.md").read_text()
    (folder / "review.md").write_text("Page size set")
    (folder / "decisions-look.md").write_text(f'Points:\n- not followed: "Keep the page size at 50, {word}" app.py:1\n')
    result = call("note", decisions=[{"decision": "Page size stays at 50", "said": f"Keep the page size at 50, {word}",
                                      "state": "not_followed", "where": "app.py:1", "missing": "It is 20."},
                                     {"decision": "Housekeeping", "said": word, "state": "not_about"}],
                  assumptions=[{"assumption": "The page size is not configurable", "where": "app.py:1"}],
                  answers={"U1": "will ask the developer"},
                  findings={"title": "Page size 20", "proof": "messages.md"})
    assert not [b for i in rt.store.current_items(run.id) if i.kind == "finding" for b in i.data.blobs]  # never proof
    body = call("preview_pr", title="Page", base="main")
    assert all(x in body for x in ("Page size stays at 50", "It is 20.", "app.py:1")) and "Housekeeping" not in body
    assert "The page size is not configurable" in body
    round_ = sync._round(rt.store, run.id)
    assert round_["session"] == "s1" and round_["recorded"] == 2
    assert round_["decisions"][0] == {"decision": "Page size stays at 50", "state": "not_followed", "where": "app.py:1", "missing": "It is 20."}
    assert sync.main(["now"]) == 0 and sent
    assert all(word not in payload for payload in sent) and word not in body
    assert any('"session": "s1"' in payload and "Page size stays at 50" in payload for payload in sent)


def test_settings_sync_once_per_change(tmp_path, monkeypatch):
    from test_publish import setup

    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    root = setup(tmp_path)
    home.save_destination(home.repository(root), "https://example.org/api/v1/orgs/team/projects/shop/memory")
    rt = home.open(root)
    path = root / "cart.py"
    path.write_text('if isEnabled("cart"): show()\n')
    sent = []

    def exchange(destination, payload):
        items = [Item.from_json(json.dumps(r["item"])) for r in payload["rows"]]
        assert all(r["branch"] == "cart" for r in payload["rows"] if r["item"]["data"]["type"] == "Settings")
        sent.extend(items)
        return dict(cursor=payload["cursor"] + 1, accepted=[i.id for i in items], items=[])

    monkeypatch.setattr(sync, "_exchange", exchange)
    rt.store.update_settings(rt, {"cart": "Shows the cart."}, wait=True)
    rt.store.save_sharing(Sharing(testing=False))
    assert sync.sync(rt).sent == 0
    rt.store.save_sharing(Sharing())
    with monkeypatch.context() as patch:
        patch.setattr(sync, "_exchange", lambda *_: {})
        assert sync.sync(rt).pending == 1
    assert sync.sync(rt).sent == 1 and sent[0].data.entries[0].description == "Shows the cart."
    path.touch()
    rt.store.update_settings(rt)
    assert sync.sync(rt).sent == 0 and rt.store.catalog() == sent[0]
    path.unlink()
    rt.store.update_settings(rt)
    assert sync.sync(rt).sent == 1 and sent[-1].data.entries == ()


def test_partial_catalog_acknowledgement(tmp_path, monkeypatch):
    from codecop_core import review, scope
    from test_publish import setup

    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "core"))
    root = setup(tmp_path)
    home.save_destination(home.repository(root), "https://example.org/api/v1/orgs/team/projects/shop/memory")
    rt = home.open(root)
    (root / "cart.py").write_text('os.getenv("PORT")\n')
    (root / "Dockerfile").write_text("# escape=`\nFROM base\nENV NAME=x `\n CMD hidden\nCMD serve --fast NAME+=hidden\n")
    (root / "app.yaml").write_text("runtime: python312\nbuild_env_variables:\n  size: hidden\n")
    (root / "Procfile").write_text('web: curl -H "Authorization: Basic hidden" https://user:hidden@host\n')

    def refresh():
        run = rt.store.begin(scope.snapshot(root, "HEAD", "working", destination=rt.store.destination))
        review.review(rt, run)
        rt.store.update_settings(rt, wait=True)  # a review does not wait for the settings list

    refresh()
    sent = []

    def exchange(destination, payload):
        sent.append(json.dumps(payload))
        if len(sent) == 1:
            for row in payload["rows"]:
                if row["item"]["data"]["type"] == "RuntimeFiles":
                    row["item"]["data"]["type"] = "Future"
        known = [row["item"]["id"] for row in payload["rows"] if row["item"]["data"]["type"] != "Future"]  # as an older console
        return dict(cursor=payload["cursor"] + 1, accepted=known, items=[])

    monkeypatch.setattr(sync, "_exchange", exchange)
    result = sync.sync(rt)
    assert (result.sent, result.pending) == (1, 1)
    assert sync.sync(rt).sent == 1 and sync.sync(rt).sent == 0
    assert "hidden" not in "".join(sent) and "Dockerfile" in sent[1] and "Settings" not in sent[1]
    refresh()
    assert sync.sync(rt).sent == 0
    (root / "Dockerfile").write_text("FROM alpine")
    refresh()
    assert sync.sync(rt).sent == 1 and "alpine" in sent[-1]
    assert sync.sync(rt).sent == 0


def test_runtime_fact_sent_with_publication(tmp_path, monkeypatch):
    from codecop_core import notes, publish
    from test_publish import TARGET, begin, setup

    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    root = setup(tmp_path)
    home.save_destination(home.repository(root), "https://example.org/api/v1/orgs/team/projects/shop/memory")
    rt = home.open(root)
    run = begin(rt)
    proof = tmp_path / "machines.txt"
    proof.write_text("private measurement: 3 nodes")
    sent = []

    def exchange(destination, payload):
        assert not payload["files"] and "private measurement" not in json.dumps(payload)
        sent.extend(row["item"]["data"] for row in payload["rows"] if row["item"]["data"]["type"] == "Fact")
        return dict(cursor=payload["cursor"] + 1, accepted=[row["item"]["id"] for row in payload["rows"]], items=[])

    monkeypatch.setattr(sync, "_exchange", exchange)
    for count in ("3", "3", "4"):
        notes.note(rt, run, dict(facts=dict(subject="machines", dimension="runtime", value=count, basis="operator", proof=str(proof))))
        saved = publish.preview(rt, run.id, TARGET)
        rt.store.record_publication(saved, 7)
        assert not sync.sync(rt).errors
        assert sync.sync(rt).sent == 0
    assert [(d["value"], d["verified"]) for d in sent] == [("3", True), ("4", False)]


def test_whoami_without_sign_in_or_with_unverified_console(tmp_path, monkeypatch, capsys):
    from codecop_core.__main__ import main
    from codecop_core import signin
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODECOP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CODECOP_TOKEN", raising=False)
    monkeypatch.delenv("CODECOP_SERVER", raising=False)
    monkeypatch.setattr(signin, "token", lambda address: None)
    (tmp_path / "config.toml").write_text('org="obsolete"')
    assert main(["whoami"]) == 1
    assert "obsolete" not in capsys.readouterr().out
    monkeypatch.setattr(signin, "token", lambda address: "fake-private-value")

    class OldConsole(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(404)

    with HTTPServer(("127.0.0.1", 0), OldConsole) as server:
        monkeypatch.setenv("CODECOP_SERVER", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert main(["whoami"]) == 1
            out, err = capsys.readouterr()
            assert "fake-private-value" not in out + err and "whoami" in err
        finally:
            server.shutdown()
            thread.join()
    assert main(["whoami"]) == 1
    out, err = capsys.readouterr()
    assert "fake-private-value" not in out + err and "login" not in err
