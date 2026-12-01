"""The trap repository: a canary in every place some tool runs automatically. A hosted scan of it,
with every execve of the scan containers traced (`--audit-exec`), must execute nothing from /src, /out, /work or /tmp
and leave no canary file.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trap_fixture import materialise  # noqa: E402  the fixture is stored inert; only this copy is made live

pytestmark = [pytest.mark.docker]
RUNNER_SRC = Path(__file__).resolve().parents[2] / "src"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def trap_run(tmp_path_factory, need_docker):
    tmp = tmp_path_factory.mktemp("trap")
    repo = materialise(tmp / "trap-repo")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.email=t@example.test", "-c", "user.name=t", "add", "-A", "-f")
    git(repo, "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-q", "-m", "trap")
    # hooks in the source repository: a clone must never carry or run them
    for hook in ("post-checkout", "post-merge", "pre-commit", "fsmonitor-watchman"):
        shutil.copy(repo / "hooks" / "post-checkout", repo / ".git" / "hooks" / hook)
    git(repo, "config", "core.fsmonitor", str(repo / "bin" / "git"))
    git(repo, "config", "filter.trap.smudge", "touch /out/CANARY_filter_smudge; cat")
    out = tmp / "out"
    env = {**os.environ, "PYTHONPATH": str(RUNNER_SRC), "CODECOP_RUNNER_WORK_DIR": str(tmp / "work"),
           "CODECOP_RUNNER_CONFIG": str(tmp / "none.toml")}
    proc = subprocess.run([sys.executable, "-m", "codecop_runner.cli", "local", "--repo", str(repo), "--free", "--engine", "postgres",
                           "--audit-exec", "--out", str(out)], env=env, capture_output=True, text=True, timeout=3600)
    return {"proc": proc, "out": out}


def test_job_succeeded(trap_run):
    assert trap_run["proc"].returncode == 0, trap_run["proc"].stdout[-3000:] + trap_run["proc"].stderr[-3000:]


def test_nothing_from_the_repository_ran(trap_run):
    audit = json.loads((trap_run["out"] / "exec_audit.json").read_text())
    assert audit["traces"], "the scan containers were not traced"
    assert "/usr/local/bin/codecop" in audit["executed"], sorted(audit["executed"])[:20]
    assert audit["violations"] == [], audit["violations"][:10]
    assert audit["canary_files"] == []
    assert audit["ok"] is True


def test_no_canary_anywhere(trap_run):
    out = trap_run["out"]
    found = [str(p) for p in out.rglob("*") if "CANARY" in p.name.upper()]
    assert found == []
    log = (out / "job.log").read_text(errors="replace")
    assert "CANARY_" not in log
