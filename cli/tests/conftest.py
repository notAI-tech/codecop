"""Shared test setup.

Console width: the CLI's Rich consoles are made at import. Rich fixes a console's width at construction when COLUMNS is
set then (a run under `COLUMNS=200 pytest` pins every console at 200, and `CliRunner(env={"COLUMNS": ...})` is then
ignored); without it, the width is read on each print from COLUMNS or the terminal pytest runs in. Either way the text a
test asserts on was wrapped at whatever width the machine had. Here every console of the CLI reads its width from the
environment on each print, and the environment holds a fixed wide COLUMNS unless the test passes its own: what a test
sees no longer depends on the terminal, the shell's COLUMNS or the OS.
"""

from __future__ import annotations

import sys

import pytest
from rich.console import Console

WIDTH = "400"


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
