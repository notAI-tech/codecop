"""A local setup may name a package, never its source, installer or arguments."""
import uuid

import pytest

from codecop import depinstall, depvolume, exec as isolated, reviewtools


@pytest.fixture
def executor(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.delenv("CODECOP_SANDBOX_NETWORK", raising=False)
    return isolated.Exec(tmp_path.resolve(), None)


@pytest.mark.parametrize("names", [[], ["jq"] * 5, "jq", [1], ["-y"], ["a-"], ["JQ"], ["a" * 41],
                                   ["a/b"], ["jq:arm64"], ["jq=1"], ["jq\n"], ["jq;id"], ["https://example.org"]])
def test_reject_invalid_names(executor, monkeypatch, names):
    monkeypatch.setattr(depinstall, "install", lambda *a: pytest.fail("unexpected install"))
    assert not reviewtools.prepare(executor, "python", "a" * 64, names)


@pytest.mark.parametrize("reason", ["hosted", "level", "lang", "custom", "id", "seconds", "runs", "scratch", "timeout"])
def test_no_install_outside_limits(executor, monkeypatch, reason):
    monkeypatch.setattr(depinstall, "install", lambda *a: pytest.fail("unexpected install"))
    ex = executor
    if reason == "hosted":
        monkeypatch.setenv("CODECOP_SANDBOX_NETWORK", "restricted")
    if reason == "level":
        ex.level = "snippets"
    if reason == "custom":
        ex.st["node_image"] = "node:latest"
    if reason == "runs":
        ex.runs = ex.st["max_runs"]
    if reason == "seconds":
        ex.seconds = ex.st["max_seconds"]
    if reason == "scratch":
        ex.st["install_max_mb"] = 0
    if reason == "timeout":
        ex.st["install_timeout_s"] = 0
    assert not reviewtools.prepare(ex, "foo" if reason == "lang" else "node", "" if reason == "id" else "a" * 64, ["jq"])


@pytest.mark.parametrize("lang", ["python", "node", "go", "rust", "java"])
def test_fixed_installer_and_cache_key(executor, monkeypatch, lang):
    calls = []
    monkeypatch.setattr(depinstall, "install", lambda *args: calls.append(args) or (0, b"", False))
    executor.seconds = executor.st["max_seconds"] - 3
    image_id = "sha256:" + "a" * 64
    volume = reviewtools.prepare(executor, lang, image_id, ["jq", "git"])
    assert volume and volume == reviewtools.prepare(executor, lang, image_id, ["git", "jq"])
    assert volume != reviewtools.prepare(executor, lang, image_id, ["jq"])
    assert volume != reviewtools.prepare(executor, lang, "b" * 64, ["git", "jq"])
    installer, _, _, command, env, manager = calls[0]
    assert installer.st["install_timeout_s"] == 3 and installer.st["install_max_mb"] <= 256
    assert not env and manager == "review-tools"
    assert command[:2] == ["sh", "-c"] and command[3:] == ["tools", "git", "jq"]
    assert "jq" not in command[2] and str(executor.root) not in command[2]
    if lang == "go":
        assert all(flag in command[2] for flag in ("--no-network", "--no-scripts", "--no-commit-hooks"))
    else:
        assert "--download-only" in command[2] and "dpkg-deb -x" in command[2]
        assert "--allow-unauthenticated" not in command[2]


@pytest.mark.parametrize("ready", [True, False])
def test_cache_only_requires_current_receipt(executor, monkeypatch, ready):
    executor.st["install"] = False
    monkeypatch.setattr(isolated, "runtime", lambda: "podman")
    monkeypatch.setattr(depvolume, "inspect", lambda *a: (True, "generation"))
    monkeypatch.setattr(depvolume, "ready", lambda *a: ready)
    monkeypatch.setattr(isolated, "_detached", lambda *a: pytest.fail("unexpected install"))
    assert bool(reviewtools.prepare(executor, "python", "a" * 64, ["jq"])) == ready


@pytest.mark.sandbox
@pytest.mark.parametrize("lang", ["python", "node"])
def test_real_jq_read_only(tmp_path, lang):
    rt = isolated.runtime()
    ex = isolated.Exec(tmp_path.resolve(), None)
    if isolated._hosted() or not rt or not isolated.allows(ex.level, "function"):
        pytest.skip("requires local package execution")
    image = ex.st["image" if lang == "python" else "node_image"]
    version = isolated._sh([rt, "image", "inspect", "--format", "{{.Id}}", image], 60)
    if version.returncode:
        pytest.skip("requires a local image")
    image_id = version.stdout.decode().strip()
    volume = reviewtools.prepare(ex, lang, image_id, ["jq"])
    if not volume:
        pytest.skip("requires the stock image and a permitted download or matching cached fixture")
    ex.st["install"] = False
    assert reviewtools.prepare(ex, lang, image_id, ["jq"]) == volume
    mount = volume + ":/fixture:ro" + (",z" if rt == "podman" else "")
    script = """
for dir in /fixture/usr/lib /fixture/lib /fixture/usr/lib/*-linux-gnu /fixture/lib/*-linux-gnu; do
    if test -d "$dir"; then export LD_LIBRARY_PATH="$dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; fi
done
echo 4 | /fixture/usr/bin/jq '.+2'
"""
    args = [*isolated.isolation_args(ex.st, "exec"), "-v", mount, image, "sh", "-c", script]
    rc, out, oom = isolated._detached(rt, args, "codecop-exec-" + uuid.uuid4().hex[:10], 30)
    assert not oom and not rc and out.strip() == b"6"
