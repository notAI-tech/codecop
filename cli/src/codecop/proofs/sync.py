"""The change's proof reaches the console by itself while a local MCP server is connected to one (`codecop mcp` signed
in, not `--no-remote`): what `codecop prove push` sends (push.py: the list, the records, the recordings they cite, and
whatever else a push carries), with no separate push by the agent.

When: after each `prove` that recorded something, and after `what_to_prove`, in the background, so an answer never
waits on the network; once more when the agent's session ends (the MCP server's input closes). Idempotent: the same
list and records are not sent twice, and a recording the server already holds is never sent again (it asks only for the
ones it lacks). Quiet: a failure is one plain line in the agent's next answer, and the next `prove` or `what_to_prove`
tries again. Local-only (`--no-remote`, `[mcp] remote = false`) sends nothing.

The list is built in CodeCop's order or with the pick already made for this change (no model is asked for a push).
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

RETRY = "CodeCop sends it again after your next prove or what_to_prove."


def too_big(name: str, why: str) -> str:
    """The plain line for a recording the server refused for its size, or ""."""
    low = why.lower()
    if "payload_too_large" not in low and "larger than" not in low and "413" not in low:
        return ""
    import re
    mb = re.search(r"larger than (\d+) ?MB", why)
    limit = f"{mb.group(1)} MB" if mb else "the console's limit"
    return (f"{name or 'a recording'} is larger than {limit} (the console's setting proof.recording_max_mb): record a shorter "
            "clip, a smaller window or a lower frame rate, and attach it again")


REPO_HINT = ("; to name it, set `repo = \"<owner/name>\"` under [mcp] in codecop.toml, or start `codecop mcp --repo <owner/name>`, "
             "then restart the MCP server")


def repo_why(said: str, name: str) -> str:
    """A refused upload in plain words: when the console matched no repository (or several) by this name, its answer
    (which names the ones it has) and how to name the right one."""
    if "`repo`" not in said:
        return said[:300]
    said = said.split("`repo`:", 1)[1].strip().rstrip(". ")
    return f"the console has no single repository for this checkout ({said[:600]}){REPO_HINT}"


def repo_of(settings: dict | None, root: Path) -> str:
    """The console repository this checkout is: [mcp] repo (or `codecop mcp --repo`), else owner/name of its origin, else
    the directory's name. The upload names it so, and the hosted tools' project is resolved from it."""
    from . import push
    return str((settings or {}).get("repo") or "").strip() or push.remote_name(root) or Path(root).name


class Sync:
    def __init__(self, remote, root: Path | None, agent=lambda: "", push_fn=None):
        self.remote = remote            # mcpremote.Remote, or None (local only: nothing is sent)
        self.root = Path(root) if root else None
        self.agent = agent              # the client's name, shown beside the change
        self.push_fn = push_fn or self._push
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._again = False
        self._sent = ""                 # the hash of what was last sent and taken
        self.state = ""                 # "", "sent", "failed", "off"
        self.last = ""                  # what the last try said: the line for the agent when it failed
        self._told = ""

    @property
    def on(self) -> bool:
        return self.remote is not None and self.root is not None and bool((self.remote.settings or {}).get("push", True))

    # ---- when ----------------------------------------------------------------------------------------------------------

    def soon(self) -> None:
        """Send in the background; a send already running sends again when it ends."""
        if not self.on:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._again = True
                return
            self._thread = threading.Thread(target=self._run, name="codecop-proof-sync", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while True:
            self._once()
            with self._lock:
                if not self._again:
                    return
                self._again = False

    def wait(self, timeout: float = 120.0) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)

    def flush(self, timeout: float = 120.0) -> None:
        """At the end of the session: the last state of the change goes, once more if anything is new."""
        if not self.on:
            return
        self.wait(timeout)
        if self.state != "sent" or self._again:
            self._once()

    def note(self) -> str:
        """One line for the agent's next answer: a failure, said once until it changes; "" otherwise."""
        if self.state == "failed" and self.last and self.last != self._told:
            self._told = self.last
            return f"Not on the console yet: {self.last.rstrip('.')}. {RETRY}"
        if self.state == "sent":
            self._told = ""
        return ""

    # ---- what --------------------------------------------------------------------------------------------------------------

    def _once(self) -> None:
        try:
            got = self.push_fn()
        except Exception as e:      # noqa: BLE001 -- never the agent's problem: one line, and a retry later
            got = {"ok": False, "why": f"{type(e).__name__}: {str(e)[:160]}"}
        if got.get("skip"):
            self.state, self.last = ("off" if got.get("off") else self.state or ""), got.get("why") or ""
            return
        self.state = "sent" if got.get("ok") else "failed"
        self.last = "" if got.get("ok") else str(got.get("why") or "the console did not answer")

    def _push(self) -> dict:
        from .. import client as api
        from . import _list, push
        state = self.remote.state()
        if state != "ok":
            return {"ok": False, "why": self.remote.message or f"the console is {state or 'not reachable'}"}
        token = api.load_token(self.remote.server)
        if not token:
            return {"ok": False, "why": "not signed in (`codecop login`)"}
        branch = push.branch_of(self.root)
        if not branch:
            return {"skip": True, "why": "no branch is checked out: run `codecop prove push --pr N`"}
        doc = _list(self.root, None, None, refine_agent=False)[0]
        from . import store
        records = store.load(self.root)
        if not doc.get("items") and not records:
            return {"skip": True}
        name = repo_of(self.remote.settings, self.root)
        body, files = push.payload(doc, records, repo=name, branch=branch, pr_number=None, agent=self.agent())
        mark = hashlib.sha256(json.dumps([body, sorted(files)], sort_keys=True, default=str).encode()).hexdigest()
        if mark == self._sent:
            return {"ok": True}
        client = api.Client(self.remote.server, token)
        org = self.remote.org
        if not org:
            me = client.me()
            org = (me.get("token") or {}).get("org") or ((me.get("orgs") or [{}])[0].get("slug") if len(me.get("orgs") or []) == 1 else None)
            if not org:
                return {"ok": False, "why": "this login belongs to more than one organisation: start `codecop mcp --org <slug>`"}
        try:
            got = push.push(client, org, self.root, doc, repo=name, branch=branch, agent=self.agent())
        except push.PushError as e:
            return {"ok": False, "why": repo_why(str(e), name)}
        missed = [f for f in got.get("files") or [] if not f.get("sent")]
        if missed:
            f = missed[0]
            why = too_big(f.get("name") or "", str(f.get("why") or "")) or f"{f.get('name') or 'a recording'} was not sent ({f.get('why')})"
            return {"ok": False, "why": why + (f" (and {len(missed) - 1} more)" if len(missed) > 1 else "")}
        self._sent = mark
        return {"ok": True, "table": got.get("table")}
