import base64
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from codecop_core import home
from codecop_core.scope import LIMIT, snapshot
from codecop_core.evidence import MASK, _capture, check_text


def capture(rt, run_id, path):
    return _capture(rt, rt.store.run(run_id).scope, path)[0]


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app").write_text("before")
    for args in (("init", "-q"), ("add", "app"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")):
        subprocess.run(["git", "-C", root, *args], check=True)
    (root / "app").write_text("after")
    rt = home.open(root)
    return rt, rt.store.begin(snapshot(root, "HEAD", "working"))


@pytest.mark.parametrize("value", [
    '{"access_token":"demovalue"}', "AWS_SECRET_ACCESS_KEY=demovalue", "mysql -udemovalue -pdemovalue",
    "  client_secret: 'demovalue'", "password:\n  demovalue", "postgres://me:demovalue@db",
    "-----BEGIN PRIVATE KEY-----", "Bearer demovalue", "key=" + "a1B_" * 6,
    "ghp_" + "A" * 24, "AKIA" + "B" * 16, "sk-" + "C" * 20,
])
def test_refuse(value):
    with pytest.raises(ValueError, match="line 2"):
        check_text("ok\n" + value)


def test_local(checkout):
    rt, run = checkout
    path = rt.root / "result.png"
    path.write_text("https://example.org\n" + run.id)
    blob = capture(rt, run.id, Path(path.name))
    assert blob.mime == "text/plain"
    assert (rt.blobs / blob.sha256).read_bytes() == path.read_bytes()
    tracked = capture(rt, run.id, Path("app"))
    assert tracked.sha256 == sha256(b"after").hexdigest()
    assert tracked.name == "app" and tracked.tracked == "app"
    assert not (rt.blobs / tracked.sha256).exists()
    path.write_bytes(b"x" * (LIMIT + 1))
    with pytest.raises(ValueError, match="relevant part"):
        capture(rt, run.id, path)
    path.write_text('ok\n{"token": "demovalue"}')
    blob, line = _capture(rt, run.scope, path)
    assert line == 2 and (rt.blobs / blob.sha256).read_text() == "ok\n{\"" + MASK + "\"}"
    link = rt.root / "link"
    link.symlink_to(path)
    assert _capture(rt, run.scope, link) == (blob, 2)
    assert len(list(rt.blobs.iterdir())) == 2 and not any(b"demovalue" in b.read_bytes() for b in rt.blobs.iterdir())
    for private in (".env.test", "signing.key", "id_ed25519"):
        with pytest.raises(ValueError, match="Private"):
            capture(rt, run.id, Path(private))
    for value in ("test", "example", "changethis", "secret", "password", "short"):
        check_text("password=" + value)
        check_text("Bearer " + value)
        check_text("postgres://me:" + value + "@db")


def image(rt):
    path = rt.root / "screen"
    path.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
    return path


def test_image(checkout):
    rt, run = checkout
    blob = capture(rt, run.id, image(rt))
    assert (blob.mime, blob.width, blob.height) == ("image/png", 1, 1)
    # Image bytes are never read as text: a chance match keeps the screenshot whole.
    path = image(rt)
    path.write_bytes(path.read_bytes() + b"token=abcdefgh12345678")
    blob, line = _capture(rt, run.scope, path, screenshot=True)
    assert line == 0 and (rt.blobs / blob.sha256).read_bytes() == path.read_bytes()


def test_key_header_mention_keeps_the_rest(checkout):
    rt, run = checkout
    path = rt.root / "notes.txt"
    path.write_text("before\nThe loader rejects `-----BEGIN RSA PRIVATE KEY` (keys.py:12).\n\nN+1 query at orders.py:40\n")
    blob, line = _capture(rt, run.scope, path)
    assert line == 2 and (rt.blobs / blob.sha256).read_text() == f"before\nThe loader rejects `{MASK}` (keys.py:12).\n\nN+1 query at orders.py:40\n"
