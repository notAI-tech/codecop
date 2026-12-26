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
    run = begin(rt)
    image = tmp_path / "cart.webp"
    image.write_bytes(IMAGE)
    notes.note(rt, run, dict(changes=dict(before="Two items", after="Three items", component="cart"),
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
            publish.publish(rt, saved.id, saved.digest)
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
    notes.note(rt, begin(rt), dict(review="Round two"))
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
    notes.note(rt, run, {"findings": {"title": "Count beside an empty cart", "component": "cart", "from": "V1", "screen": "contradiction"}})
    saved = publish.preview(rt, run.id, TARGET)
    publish.publish(rt, saved.id, saved.digest)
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
        key = views.reviews(view.rows(rt, "Test"))[0]["key"]
        status, page = get(f"{base}/r/{key}")
        assert status == 200 and b"Empty cart" in page and b"#7" in page
        said = "the screenshots · the screen contradicts itself".encode()  # who found the problem, and which question
        assert said in page and b"Screenshots \xc2\xb7 the screen contradicts itself" in get(base + "/findings?range=all")[1]
        sha = saved.uploads[0].sha256
        assert f"{base}/files/{sha}".encode() in page and get(f"{base}/files/{sha}") == (200, IMAGE)
        assert b"no route or input touched" in page and b"no reason sent" not in page  # a skipped look with its reason
        # The next round carries the screenshot: the review's page has both rounds and still shows it.
        (rt.root / "cart.py").write_text((rt.root / "cart.py").read_text() + "\n# later\n")
        subprocess.run(["git", "-C", rt.root, "commit", "-qam", "later"], check=True)
        notes.note(rt, begin(rt), dict(review="Round two", skipped={"security": "no route or input touched",
                                                                    "second_look": "only a comment changed"}))
        key, = [r["key"] for r in views.reviews(view.rows(rt, "Test"))]
        page = get(f"{base}/r/{key}")[1]
        assert page.count(b"tl-head") == 2 and f"{base}/files/{sha}".encode() in page
        # On the second round too: the reasons, the second look that ran in round 1 kept in the count.
        assert b"no route or input touched" in page and b"only a comment changed" in page and b"no reason sent" not in page
        assert b"2 AI reviewers" in page
    finally:
        server.should_exit = True
        thread.join(timeout=10)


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
