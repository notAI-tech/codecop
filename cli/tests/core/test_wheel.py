"""Smoke test the distribution in an isolated interpreter."""
import json
import os
from pathlib import Path
import subprocess
import sys


def test_installed_wheel(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), CODECOP_CORE_HOME=str(tmp_path / "state"))
    env.pop("PYTHONPATH", None)

    def run(*cmd, stdin=""):
        return subprocess.run(cmd, input=stdin, text=True, capture_output=True, check=True,
                              cwd=tmp_path, env=env).stdout

    run(sys.executable, "-m", "pip", "wheel", "--no-deps", Path(__file__).parents[2])
    run(sys.executable, "-m", "venv", "env")
    run("env/bin/pip", "install", *tmp_path.glob("codecop*.whl"))
    run("env/bin/python", "-c", "import importlib.util as u; assert u.find_spec('codecop') is None")
    assert "--checkout" in run("env/bin/codecop", "review", "--help")
    # The pages codecop view serves ship in the package, with their templates and static files.
    found = "import codecop_core.pages as p; print(all((p.HERE / f).is_file() for f in ('templates/layout.html', 'static/app.css')))"
    assert run("env/bin/python", "-c", found).strip() == "True"
    init = dict(jsonrpc="2.0", id=1, method="initialize", params={})
    assert json.loads(run("env/bin/codecop", "mcp", stdin=json.dumps(init)))["result"]["serverInfo"]["name"] == "codecop"
    run("git", "init", "-b", "main")
    run("git", "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "--allow-empty", "-m", "base")
    assert not run("env/bin/codecop", "hook", "stop", stdin="{}")
    event = dict(tool_name="Bash", tool_input=dict(command="gh pr create"))
    guard = run("env/bin/codecop", "hook", "pr-guard", stdin=json.dumps(event))
    assert json.loads(guard)["hookSpecificOutput"]["permissionDecision"] == "deny"
