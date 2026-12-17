"""Exercise render -> proof -> publication without a Docker daemon."""
from contextlib import nullcontext
from pathlib import Path
import subprocess

import pytest

from codecop.proofs import push, run, store, visuals
from codecop.uirender import baseline, blank, run as renderer, settings, stage


def capture(root, monkeypatch, **variation):
    ch = dict(base="a" * 40, commit="b" * 40, base_ref="main", dirty=False)
    item = dict(id="save", kind="screen", file="page.jsx")
    profile = dict(targets=[dict(id="page", component=item["file"], method="harness")], mocks=[{"test": "same"}])
    monkeypatch.setattr(store, "_ready", lambda r: root)
    monkeypatch.setattr(store, "folder", lambda r: root)
    monkeypatch.setattr(store, "_HOME", None)
    monkeypatch.setattr(blank, "stats", lambda p: dict(top_share=0, colours=100))
    monkeypatch.setattr(stage, "prepare", lambda *a, **kw: dict(ok=True, volume="head"))
    monkeypatch.setattr(baseline, "prepared", lambda *a: nullcontext(dict(ok=True, volume="base")))
    calls = []

    def job(prep, task, st):
        name = prep["volume"]
        calls.append((name, task))
        folder = root / name
        (folder / "page").mkdir(parents=True)
        (folder / "page" / "proof.png").write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
        variant = dict(loaded=True, status=200, theme="light", theme_seen="light", width=1024,
                       visible_keys=["button"], page_shot="proof.png")
        if name == "base":
            variant.update(variation)
        el = dict(key="button", tag="button", visible_in=1, problems=[], name="Save")
        result = dict(id="page", state="rendered", variants=[variant], elements={"button": el})
        return {"setup": {"ok": True}, "targets": [result]}, folder, "", 0, False

    monkeypatch.setattr(renderer, "run_job", job)
    got = run._render(root, item, dict(tag="button", label="Save"), profile, {}, ch=ch)
    assert got["evidence"]["file"]
    assert [x[0] for x in calls] == ["head", "base"]
    assert calls[1][1]["widths"] == [1024] and calls[1][1]["mocks"] == profile["mocks"]
    item["proof"] = [dict(status="shown", by="codecop", state="works", record="r", **got)]
    return dict(change=ch, items=[item], coverage=dict(files={}, notes=[]), logic={})


def test_pair_to_github_and_console(tmp_path, monkeypatch):
    doc = capture(tmp_path, monkeypatch)
    row, = visuals.pairs(tmp_path, doc)
    ev = doc["items"][0]["proof"][0]["evidence"]
    files = {row["after"] + ".png": Path(ev["file"]["stored"]).read_bytes()}
    labels = {n: ["Screen · works"] for n in files}
    visuals.collect(tmp_path, doc, files, labels)
    files["clip.mp4"] = b"clip"
    result = "\n".join(visuals.lines("owner/repo", doc, files, labels, "commit"))
    assert "| Before | After |" in result and row["before"] in result and row["after"] in result and "clip.mp4" in result
    monkeypatch.setattr(store, "load", lambda root: [dict(item="save", type="proof", id="r", evidence=ev)])
    payload = push.push(None, "org", tmp_path, doc, repo="repo", branch="branch", dry_run=True)
    assert payload["body"]["list"]["visual_pairs"] == [row]
    assert {f["sha256"] for f in payload["files"]} == {row["before"], row["after"]}
    assert str(tmp_path) not in str(payload["body"])
    doc["change"]["dirty"] = True
    assert not visuals.pairs(tmp_path, doc)
    doc["change"]["dirty"] = False
    doc["change"]["commit"] = "c" * 40
    assert not visuals.pairs(tmp_path, doc)
    doc["change"]["commit"] = "b" * 40
    (tmp_path / "files" / (row["before"] + ".png")).write_bytes(b"changed")
    assert not visuals.pairs(tmp_path, doc)


@pytest.mark.parametrize("variant", [dict(width=800), dict(theme_seen="dark"), dict(visible_keys=[]),
                                     dict(unmatched_requests=["api"]), dict(steps=[dict(ok=False)])])
def test_mismatched_base_keeps_head_only(tmp_path, monkeypatch, variant):
    doc = capture(tmp_path, monkeypatch, **variant)
    assert not visuals.pairs(tmp_path, doc)


def test_isolated_base_staging(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args]).decode().strip()

    git("init")
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text("{}")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    st = settings()
    key = stage.lock_key(tmp_path, "npm", st, stage.files(tmp_path, st)[0])
    head = dict(volume=stage.volume_of(tmp_path, st), key=key)
    calls = []
    monkeypatch.setattr(baseline.X, "runtime", lambda: "docker")
    monkeypatch.setattr(stage, "_sh", lambda args, t: calls.append(args) or subprocess.CompletedProcess(args, 0))
    monkeypatch.setattr(stage, "copy", lambda *a: (True, ""))
    monkeypatch.setattr(baseline.X, "_detached", lambda rt, args, *a: calls.append(args) or (0, b"", False))
    with baseline.prepared(tmp_path, base, {}, {}, head) as prep:
        assert prep["volume"] != head["volume"]
        assert head["volume"] + ":/head:ro" in calls[1]
        assert calls[1][:2] == ["--network", "none"]
    assert calls[-1][-2:] == ["rm", prep["volume"]]
    with baseline.prepared(tmp_path, base, {}, {}, dict(head, key="different")) as prep:
        assert prep is None
    assert len(calls) == 3
