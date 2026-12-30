"""codecop view: the pages read the rows sync sends, and serve them from the local store on 127.0.0.1."""
import socket
import threading
import time
import urllib.request

import uvicorn

import asyncio
import json
import subprocess
from pathlib import Path

from codecop_core import home, notes, publish, repos, sync, view
from codecop_core.pages import views

from test_publish import TARGET, begin, rt, setup  # noqa: F401 (rt is the fixture)

IMAGE = b"RIFF" + bytes(4) + b"WEBPVP8X" + bytes(8) + b"\x0f\0\0\x07\0\0"  # a 16 x 8 WebP header


def screenshot_round(rt, tmp_path):
    home.save_destination(rt.store.project, "https://team.example/api/v1/orgs/demo/projects/cart/memory")
    rt = home.open(rt.root)
    run = begin(rt, complete=False)
    (Path(rt.store.handout(run.id)["folder"]) / "screen-look.md").write_text("Points:\n- none")
    image = tmp_path / "cart.webp"
    image.write_bytes(IMAGE)
    notes.note(rt, run, dict(review="Cart", second_look="Points:\n- none",
                             changes=dict(before="Two items", after="Three items", component="cart"),
                             screens=dict(path=str(image), shows="The cart with three items", component="cart",
                                          marks=[dict(box=[0, 0, 16, 8], change=1)]),
                             skipped={"security": "no route or input touched"}))
    return rt, run


def same(local, sent):
    """A synced row as the console stores it, against the local row of the same record."""
    assert local["body"] | {"lifecycle": "", "origin": ""} == sent["item"] | {"lifecycle": "", "origin": ""}
    assert (local["pr"], local["head"], local["title"], local["branch"]) == (sent["pr"], sent["head"], sent["title"], sent["branch"])
    assert local["round"] == sent.get("round")


def test_local_rows_are_the_rows_sync_sends(rt, tmp_path):  # noqa: F811
    rt, run = screenshot_round(rt, tmp_path)
    for publishing in (False, True):
        if publishing:
            saved = publish.preview(rt, run.id, TARGET)
            publish.publish(rt, saved.id)
        sent = sync._batch(rt)[0]["rows"]
        local = {r["id"]: r for r in view.rows(rt, "Test")}
        assert sent and {"Review", "Change", "Report"} <= {r["item"]["data"]["type"] for r in sent}
        assert "skipped" in {r["item"]["data"].get("field") for r in sent}  # the author's reasons reach the console's page
        for row in sent:
            same(local[row["item"]["id"]], row)
        if publishing:
            assert {r["pr"] for r in sent} == {7} and {r["title"] for r in sent} == {"Empty cart"}
    # A later round carries the last round's screenshot, saying the round it was taken in: the local rows still match.
    (rt.root / "cart.py").write_text((rt.root / "cart.py").read_text() + "\n# later\n")
    subprocess.run(["git", "-C", rt.root, "commit", "-qam", "later"], check=True)
    notes.note(rt, begin(rt, complete=False), dict(review="Round two"))
    local = {r["id"]: r for r in view.rows(rt, "Test")}
    for row in sync._batch(rt)[0]["rows"]:
        same(local[row["item"]["id"]], row)
    shots = [json.loads(r["body"]["data"]["text"]) for r in local.values() if r["body"]["data"].get("field") == "screens"]
    assert [shot[0].get("round") for shot in shots] == [None, 1]


def test_view_serves_the_pages_from_the_local_store(rt, tmp_path):  # noqa: F811
    rt, run = screenshot_round(rt, tmp_path)
    folder = Path(rt.store.handout(run.id)["folder"])
    (folder / "screen-look.md").write_text("Points:\n- contradiction: 3 items beside an empty cart (cart.webp)\n")
    (folder / "second-look.md").write_text("Points:\n- none\n")
    reason = "Only the demo badge is stale. The order total is correct."
    notes.note(rt, run, {"answers": {"V1": "Confirmed"}, "findings": {
        "title": "Count beside an empty cart", "component": "cart", "from": "V1", "screen": "contradiction",
        "impact": "wrong_result", "blocker": False, "reason": reason}})

    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(view.app(rt.root), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)

    def get(path):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as response:
            return response.status, response.read()
    try:
        base = f"/o/local/p/{rt.root.name}"
        status, page = get("/")
        assert status == 200 and b"Overview" in page and b"This computer" in page and b"Organisation settings" not in page
        assert get(base + "/map")[0] == 200 and get(base + "/learnings?notice=withdrawn")[0] == 200
        review = views.reviews(view.rows(rt, "Test"))[0]
        assert review["findings"][0]["blocker"] is False
        key = review["key"]
        status, page = get(f"{base}/r/{key}")
        assert status == 200 and b"Empty cart" in page and b"#7" in page
        said = "the screenshots · the screen contradicts itself".encode()  # who found the problem, and which question
        assert said in page and b"Screenshots \xc2\xb7 the screen contradicts itself" in get(base + "/findings?range=all")[1]
        assert reason.encode() in page and reason.encode() in get(base + "/findings?range=all&q=stale")[1]
        sha = saved.uploads[0].sha256
        assert f"{base}/files/{sha}".encode() in page and get(f"{base}/files/{sha}") == (200, IMAGE)
        assert b"no route or input touched" in page and b"no reason sent" not in page  # a skipped look with its reason
        # The next round carries the screenshot: the review's page has both rounds and still shows it.
        (rt.root / "cart.py").write_text((rt.root / "cart.py").read_text() + "\n# later\n")
        subprocess.run(["git", "-C", rt.root, "commit", "-qam", "later"], check=True)
        notes.note(rt, begin(rt), dict(review="Round two", skipped={"security": "no route or input touched",
                                                                    "breaks": "only a comment changed"}))
        key, = [r["key"] for r in views.reviews(view.rows(rt, "Test"))]
        page = get(f"{base}/r/{key}")[1]
        assert page.count(b"tl-head") == 2 and f"{base}/files/{sha}".encode() in page
        # On the second round too: the reasons, the second look that ran in round 1 kept in the count.
        assert b"no route or input touched" in page and b"only a comment changed" in page and b"no reason sent" not in page
        assert b"3 AI reviewers" in page
        issue = dict(title="Same title", component="cart", impact="wrong_result")
        notes.note(rt, rt.store.for_checkout(rt.root, "cart"), dict(findings=[
            dict(issue, where="cart.py:1", blocker=False, reason="Only a label"),
            dict(issue, where="cart.py:2", blocker=True)]))
        page = get(f"{base}/r/{key}")[1]
        assert b'#f-2"' in page
        assert page.index(b'id="f-2"') < page.index(b'cart.py:2') < page.index(b'id="f-1"')
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_blocker_link_keeps_the_finding_number_after_sorting(rt):  # noqa: F811
    run = begin(rt)
    notes.note(rt, run, {"findings": [
        dict(title="Badge is stale", component="cart", impact="user_confusion", reason="Only visible on the demo cart."),
        dict(title="Empty cart: checkout takes payment", component="cart", impact="wrong_result", where="cart.py:1"),
        dict(title="Empty cart: checkout takes payment", component="cart", impact="wrong_result", where="cart.py:2"),
        dict(title="Empty cart: checkout takes payment", component="cart", state="mistake", reason="Test stub only"),
        dict(title="Badge is stale", component="cart", impact="upkeep", where="cart.py:3")]})
    review, = views.reviews(view.rows(rt, "Test"))
    assert [f["blocker"] for f in review["findings"]] == [False, True, True, False, False]
    assert [anchor for _, _, anchor in views.status(review)["reasons"]] == ["f-2", "f-3", "f-5"]


def test_a_linked_checkout_is_the_same_project(rt, tmp_path):  # noqa: F811
    """codecop view in one checkout shows its linked checkouts' records too, each under its own repository."""
    rt, run = screenshot_round(rt, tmp_path)
    (tmp_path / "api").mkdir()
    other = setup(tmp_path / "api")
    subprocess.run(["git", "-C", other, "remote", "set-url", "origin", "https://github.com/shop/api.git"], check=True)
    api = home.open(other)
    notes.note(api, begin(api), dict(changes=dict(before="No limit", after="At most 50 items", component="cart api")))
    assert repos.link(rt.store.project, rt.root, str(other))[0] == [f"Linked {other.resolve()}."]
    rows = asyncio.run(view.Local(rt.root).load(1))
    assert {r["repo"] for r in rows if r["kind"] == "review"} == {"shop/web", "shop/api"}
    assert {r["body"]["data"].get("after") for r in rows if r["kind"] == "change"} >= {"Three items", "At most 50 items"}


def test_a_problem_already_in_the_code_recorded_under_two_changes_counts_once_on_the_homes():
    """The same title at the same place, recorded by two reviews, is one problem in a home's figures; the same words at
    another place, or other words at the same place, stay their own."""
    def review(*found):
        return dict(rounds=[dict(data={})], findings=[dict(state="pre_existing", impact="security", title=t, where=w, n=n)
                                                      for n, (t, w) in enumerate(found, 1)])
    revs = [review(("Anyone can read the list", "api.py:4")),
            review(("Anyone can read the list", "api.py:4"), ("Anyone can read the list", "api.py:9"),
                   ("Everyone can read the list", "api.py:4"))]
    row = next(r for _, rows in views.caught(revs, [], lambda r: "/r").get("groups") for r in rows if r["key"] == "security")
    assert row["existing"] == 3


def test_settings_across_reviews_and_on_the_map(rt):  # noqa: F811
    import pytest
    from blacksheep.testing import TestClient
    from codecop_core import review, scope
    from test_publish import commit

    commit(rt.root, 'limit = os.getenv("CART_LIMIT", "25")\n')
    run = begin(rt)
    for bad in (["CART_LIMIT"], {}):
        with pytest.raises(ValueError, match="descriptions"):
            notes.note(rt, run, dict(descriptions=bad))
    meaning = "Limits the number of items in a cart."
    notes.note(rt, run, dict(descriptions={"CART_LIMIT": meaning}, changes=dict(before="Any size", after="25 items", component="Cart"),
                             answers={"E1": dict(answer="25", part="Cart", name="CART_LIMIT")}))
    commit(rt.root, 'limit = os.getenv("CART_LIMIT", "30")\nother = os.getenv("OTHER")\n')
    second = rt.store.begin(scope.snapshot(rt.root, "main", "committed"))
    prompt = review.review(rt, second)
    assert '"OTHER":' in prompt and '"CART_LIMIT":' not in prompt
    assert '"OTHER":' not in review.review(rt, second)
    notes.note(rt, second, dict(descriptions={"OTHER": "Chooses <other>."}, changes=dict(
        before="25 items", after="30 items", component="Cart"), answers={"E1": dict(answer="30", part="Cart", name="CART_LIMIT")}))

    async def page():
        app = view.app(rt.root)
        await app.start()
        try:
            response = await TestClient(app).get(f"/o/local/p/{rt.root.name}/map")
            assert response.status == 200
            return await response.text()
        finally:
            await app.stop()

    html = asyncio.run(page()).split('id="settings"')[1]
    assert html.count("CART_LIMIT") == 1 and meaning in html and "cart.py:1" in html
    assert html.count(f"/r/{run.lineage[:16]}") == 2
    assert "30" in html and "&lt;other&gt;" in html and "part=cart" in html


def test_setting_history_links_to_latest_review(rt, monkeypatch):  # noqa: F811
    from blacksheep.testing import TestClient
    from test_publish import commit, git

    git(rt.root, "branch", "-f", "main", commit(rt.root, 'os.getenv("LIMIT", 125)\nos.getenv("OLD_MODE")\n'))
    commit(rt.root, 'os.getenv("LIMIT", 250)\nos.getenv("REGION", "west")\n')
    run = begin(rt)
    notes.note(rt, run, dict(review="Reviewed"))
    rt.store.record_publication(publish.preview(rt, run.id, TARGET), 12)

    async def pages():
        app = view.app(rt.root)
        await app.start()
        try:
            client = TestClient(app)
            base = f"/o/local/p/{rt.root.name}"
            link = f"{base}/r/{run.lineage[:16]}"
            review = await (await client.get(link)).text()
            project = (await (await client.get(base + "/map")).text()).split('id="settings"')[1]
            assert all(word in review for word in ("LIMIT", "125", "250", "OLD_MODE", "REGION", "west", "cart.py:2"))
            assert project.count(link) == 2 and project.count("#12") == 2
            assert "OLD_MODE" not in project and "cart" in project

            rows = view.rows(rt, "Test")
            latest = views.reviews(rows)[0]["latest"]["record"]["round"]
            latest["smaller"] = {"T1": "The cart file grew", "T2": "Duplicate limit"}
            monkeypatch.setattr(view, "rows", lambda *args: rows)
            review = await (await client.get(link)).text()
            assert 'id="smaller"' not in review
            latest["answers"]["T1"] = "Keep <limit> here"
            review = await (await client.get(link)).text()
            fold = review.split('id="smaller"')[1].split("</details>")[0]
            assert "The cart file grew" in fold and "Keep &lt;limit&gt; here" in fold and "Duplicate limit" not in fold
        finally:
            await app.stop()

    asyncio.run(pages())


def test_expectation_shared_as_fact(rt, tmp_path):  # noqa: F811
    rt, run = screenshot_round(rt, tmp_path)
    notes.note(rt, run, dict(facts=dict(subject="cart", dimension="expectation", value="slow past 500 items", basis="cart.py:1")))
    saved = publish.preview(rt, run.id, TARGET)
    assert "slow past 500 items" not in saved.body
    publish.publish(rt, saved.id)
    sent, = [r for r in sync._batch(rt)[0]["rows"] if r["item"]["data"]["type"] == "Fact"]
    local, = [r for r in view.rows(rt, "Test") if r["kind"] == "fact"]
    same(local, sent)
    assert local["pr"] == 7 and local["body"]["data"]["verified"] is False
