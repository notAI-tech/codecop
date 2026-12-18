"""Shared test setup.

Console width: the CLI's Rich consoles are made at import. Rich fixes a console's width at construction when COLUMNS is
set then (a run under `COLUMNS=200 pytest` pins every console at 200, and `CliRunner(env={"COLUMNS": ...})` is then
ignored); without it, the width is read on each print from COLUMNS or the terminal pytest runs in. Either way the text a
test asserts on was wrapped at whatever width the machine had. Here every console of the CLI reads its width from the
environment on each print, and the environment holds a fixed wide COLUMNS unless the test passes its own: what a test
sees no longer depends on the terminal, the shell's COLUMNS or the OS.
"""

from __future__ import annotations

# The tests never use the developer's own CodeCop login: no keychain, no ~/.config/codecop, no token or server from the
# shell. Set before anything of the CLI is imported, and inherited by every subprocess a test starts. A test that
# signs in sets its own CODECOP_CONFIG_DIR / CODECOP_TOKEN / CODECOP_SERVER.
import os as _os
import tempfile as _tempfile

_os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
_os.environ["CODECOP_CONFIG_DIR"] = _tempfile.mkdtemp(prefix="codecop-test-config-")
_os.environ.pop("CODECOP_TOKEN", None)
_os.environ.pop("CODECOP_SERVER", None)

import sys

import pytest
from rich.console import Console

WIDTH = "400"


@pytest.fixture(autouse=True)
def sandbox_runtime(request):
    """Integration tests start sibling containers. A nested offline runner has no daemon."""
    if request.node.get_closest_marker("sandbox"):
        from codecop import exec as isolated
        if not isolated.runtime():
            pytest.skip("This test requires a local Docker or Podman runtime")


def _consoles():
    for name, mod in list(sys.modules.items()):
        if (name == "codecop" or name.startswith("codecop.")) and mod is not None:
            for value in list(vars(mod).values()):
                if isinstance(value, Console):
                    yield value


@pytest.fixture(autouse=True)
def fixed_console_width(monkeypatch):
    monkeypatch.setenv("COLUMNS", WIDTH)
    monkeypatch.delenv("LINES", raising=False)
    for c in _consoles():
        monkeypatch.setattr(c, "_width", None)
        monkeypatch.setattr(c, "_height", None)
    yield


@pytest.fixture(autouse=True)
def no_agent_pick(monkeypatch):
    """The proof list's Check again asks are picked in CodeCop's order: no test starts the user's coding agent (a test that
    picks with an agent fakes the runner and sets this itself)."""
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "off")
    yield


@pytest.fixture(autouse=True)
def no_history_build(monkeypatch):
    """A scan in a test neither reads the fix history nor starts an agent to build learnings from it (history.py); a test
    of the history itself removes this."""
    monkeypatch.setenv("CODECOP_HISTORY", "off")
    yield


@pytest.fixture(autouse=True)
def own_state_dir(monkeypatch, tmp_path_factory):
    """Default out dirs, ledgers and confirmed budgets live in CodeCop's state dir (statedir.py): a test's, never the user's."""
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path_factory.mktemp("state")))
    yield


@pytest.fixture(autouse=True)
def own_pass_costs(monkeypatch, tmp_path_factory):
    """Finished hunt passes are stored per machine (passprice.py): a test writes its own store, never the user's."""
    monkeypatch.setenv("CODECOP_PASS_COSTS", str(tmp_path_factory.mktemp("passcosts") / "pass_costs.json"))
    yield


@pytest.fixture(autouse=True)
def no_real_agent(monkeypatch):
    """No test spends money: every paid step gets its runner from agent.get_runner, and here it answers as on a machine
    without an agent CLI. A test that wants an agent patches get_runner (or cli.KIND_RUNNER) with a fake of its own."""
    from codecop import agent

    def refuse(name=None):
        raise agent.AgentError("tests run no real agent: patch codecop.agent.get_runner or cli.KIND_RUNNER with a fake")
    monkeypatch.setattr(agent, "get_runner", refuse)
    yield


def pytest_configure(config):
    """The test run's own process must never be replaced or ended from inside a test: os.exec* starts another program in
    its place and os._exit skips the summary, so later tests never run, their output is lost and the exit code is whatever
    the replacement returned (once: a re-exec that ran the whole suite again out of sight and ended green). Here both raise
    in this process instead, so the test that does it fails; a forked child (another pid) still exits or execs as usual."""
    import os

    main = os.getpid()

    def guard(name, real):
        def call(*args, **kwargs):
            if os.getpid() == main:
                raise RuntimeError(f"os.{name} called in the pytest process: it would end the test run without a summary")
            return real(*args, **kwargs)
        return call

    for name in ("_exit", "execv", "execve"):       # execl*, execvp* go through these two
        setattr(os, name, guard(name, getattr(os, name)))


@pytest.fixture(autouse=True)
def sizes_stay_here(monkeypatch):
    """`prove` runs a read's sizes on this machine: no test sends one to a console with the user's own login (a test of
    the hosted sizes sets hostedsizes._REMOTE itself)."""
    from codecop.proofs import hostedsizes
    monkeypatch.setattr(hostedsizes, "_REMOTE", None)
    monkeypatch.setattr(hostedsizes, "configure", lambda remote: None)
    yield
