"""The expected values the console holds for this repository's project, read while `codecop mcp` is connected to it
(signed in, not `--no-remote`), so what_to_prove, prove's sizes run and `context` use the numbers a person confirmed there.

`attach(root, remote)` is called by the MCP server for its checkout; nothing else reaches the network. One GET of the
project's active expect notes, kept for `[mcp] remote_refresh_s`. Not signed in, no project, or any failure: none, and one
plain line said once (`told`). The merge with the local notes is expect.with_console.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
from pathlib import Path
from urllib.parse import quote

_ATTACHED: dict[str, "Console"] = {}


class Console:
    def __init__(self, remote):
        self.remote = remote
        self._at = 0.0
        self._got: list[dict] = []
        self._lock = threading.Lock()
        self.failed = ""        # why the last read failed, "" when it did not
        self._told = ""
        self._exc_at, self._exc = 0.0, []       # the project's security exceptions (exceptions.py), retired ones too

    def entries(self) -> list[dict]:
        """The console's active expect notes as local entries (each line marked `from: console`); [] when none or unread."""
        refresh = float((self.remote.settings or {}).get("remote_refresh_s") or 300)
        with self._lock:
            if self._at and time.monotonic() - self._at < refresh:
                return self._got
            self._at = time.monotonic()
            try:
                self._got, self.failed = self._read(), ""
            except Exception as e:      # noqa: BLE001 -- the local values stand; the reason is said once
                self._got, self.failed = [], (str(e)[:160] if isinstance(e, RuntimeError) and str(e) else f"{type(e).__name__}: {str(e)[:160]}")
            return self._got

    def scope_entries(self) -> list[dict]:
        """The console's scope facts (expect notes with value.scope, scope.py), read with the expected values."""
        self.entries()
        return list(getattr(self, "_scope", []) or [])

    def exceptions(self) -> list[dict]:
        """The console's notes of kind exception (retired too: a Dismiss there hides the same one here); [] when unread."""
        refresh = float((self.remote.settings or {}).get("remote_refresh_s") or 300)
        with self._lock:
            if self._exc_at and time.monotonic() - self._exc_at < refresh:
                return self._exc
            self._exc_at = time.monotonic()
            try:
                self._exc = self._read("exception")
            except Exception:       # noqa: BLE001 -- the local ones stand (entries() says why a read fails)
                self._exc = []
            return self._exc

    def note(self) -> str:
        """One line when the read failed, said once until the reason changes."""
        if self.failed and self.failed != self._told:
            self._told = self.failed
            return f"expected values on the console not read ({self.failed}); the ones recorded here are used"
        return ""

    def _read(self, kind: str = "expect") -> list[dict]:
        from .. import client as api, learnings as L
        from . import rules
        r = self.remote
        token = api.load_token(r.server)
        if not token:
            return []           # not signed in: no network
        state = r.state() if hasattr(r, "state") else "ok"
        if state != "ok":
            raise RuntimeError(getattr(r, "message", "") or f"the console is {state or 'not reachable'}")
        if not getattr(r, "project", None) and hasattr(r, "_resolve_project"):
            r._resolve_project()
        if not getattr(r, "project", None):
            return []           # no console project for this repository: nothing to read
        c = api.Client(r.server, token)
        timeout = int((r.settings or {}).get("remote_list_timeout_s") or 5)
        org = r.org
        if not org:
            orgs = (c.request("GET", "/api/v1/orgs", timeout=timeout) or {}).get("data") or []
            org = orgs[0]["slug"] if len(orgs) == 1 else None
        if not org:
            return []
        got = c.request("GET", f"/api/v1/orgs/{quote(org)}/projects/{quote(r.project)}/learnings?status={'active' if kind == 'expect' else 'all'}&kind={kind}",
                        timeout=timeout) or {}
        settings = dict(L.DEFAULTS)
        if kind == "exception":
            return [e for e in (L.entry_from_doc(raw, settings) for raw in got.get("items") or got.get("data") or []) if e and e.get("kind") == "exception"]
        out = []
        self._scope = []
        for raw in got.get("items") or got.get("data") or []:
            e = L.entry_from_doc(raw, settings)
            if e is None or e.get("kind") != "expect" or e.get("status") != "active":
                continue
            if rules.clean_scope(e.get("value")):       # a table's scope fact (scope.py): kept apart from the expected values
                self._scope.append({**e, "from": "console"})
                continue
            from .expect import table_expectation
            value = rules.clean_expected(e.get("value")) or table_expectation(e)
            if value is None:
                continue
            value["expected"]["lines"] = [{**ln, "from": "console"} for ln in value["expected"]["lines"]]
            out.append({**e, "value": value, "from": "console"})
        return out


def attach(root: Path | None, remote) -> None:
    """The MCP server's checkout reads the console's expected values through `remote` (None: never)."""
    if root is None:
        return
    key = str(Path(root).resolve())
    if remote is None:
        _ATTACHED.pop(key, None)
    else:
        _ATTACHED[key] = Console(remote)


_LOCAL = ContextVar("local_proof_readers", default=False)


@contextmanager
def local_only():
    """Suppress remote facts for one review without detaching other MCP callers."""
    token = _LOCAL.set(True)
    try:
        yield
    finally:
        _LOCAL.reset(token)


def of(root: Path | None) -> Console | None:
    if root is None or _LOCAL.get():
        return None
    try:
        return _ATTACHED.get(str(Path(root).resolve()))
    except OSError:
        return None
