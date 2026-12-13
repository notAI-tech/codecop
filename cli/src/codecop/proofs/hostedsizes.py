"""A new read's three sizes measured on CodeCop's runner: a hosted ask of kind `sizes` (`prove {item}` from a signed-in
`codecop mcp`).

  who      the local MCP server (configure: its console connection), signed in and not `--no-remote`; [prove]
           sizes_where = "local" keeps the run on this machine. Not the `codecop prove` command, not a pull-request job.
  what     the sizes request (sizes.prepare, schemas/sizes.schema.json): the statement as sent, the engine and version,
           the tables' definitions and generation profile, the table that grows and its sizes, the run's bounds and the
           row's limit spec. Data only: no repository code, file or row of a real database.
  where    POST /orgs/{org}/asks {kind: sizes, request, repo}: attached to the connected repository of that name, else
           to the organisation. A runner measures it in a fresh sandbox (sizes.measure) and the answer is the per-size
           measures; the limit and its words come from sizes.finish here, as for a run on this machine.
  waiting  up to WAIT_S for the answer. Not ready: the ask id is kept with the row (pending.json in the records' folder)
           and the row says so; the next prove of the row, or what_to_prove, picks the answer up. The same request is
           never sent twice while its ask is pending.
  falling back  no runner online, the console refused or failed, or the ask ended without an answer: the run goes on
           this machine (sizes.run) and one line says so; a reason the runner's sandbox gave about the statement itself
           (it does not parse, it returns no row) is the answer, not a fallback.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import quote

from . import store

WAIT_S = 45.0                   # the MCP call times out at about 60 s: prove waits this long at most for the runner
PICKUP_TIMEOUT_S = 5
QUEUED_GIVE_UP_S = 120          # an ask no runner took in this long is cancelled and the sizes run on this machine
PENDING = "Measuring on CodeCop's runner; call prove for this row again to get the result."
PENDING_CAN_DO = ["go on with the other rows meanwhile: the next prove of this row, or what_to_prove, picks the result up",
                  "or measure the sizes yourself and answer them (Claimed)"]
ON_RUNNER = "Measured on CodeCop's runner."
REFUSED = {"no_runner": "no CodeCop runner is online", "assist_disabled": "query checks are switched off for this organisation",
           "unauthorized": "not signed in", "unreachable": "the console cannot be reached", "connection_lost": "the console cannot be reached"}

_REMOTE = None                  # mcpremote.Remote of the MCP server; None: everything runs on this machine
_ORG: dict = {}


def configure(remote) -> None:
    """The MCP server's console connection (None: local only)."""
    global _REMOTE
    _REMOTE = remote
    _ORG.clear()


def where(st: dict) -> str:
    """"hosted" when signed in to a console (and [prove] sizes_where is not "local"), else "local"."""
    from .. import client
    if str(st.get("sizes_where") or "").strip().lower() == "local":
        return "local"
    r = _REMOTE
    if r is None or not (getattr(r, "settings", None) or {}).get("remote", True):
        return "local"
    try:
        return "hosted" if client.load_token(r.server) else "local"
    except Exception:       # noqa: BLE001 -- no keyring, no settings: not signed in
        return "local"


def key_of(req: dict) -> str:
    """The same statement, tables and sizes give the same key (the limit spec is applied here, not measured)."""
    return hashlib.sha256(json.dumps({k: v for k, v in req.items() if k != "limit"}, sort_keys=True, default=str).encode()).hexdigest()[:24]


# ---- the asks kept with their rows ---------------------------------------------------------------------------------------

def _path(root: Path) -> Path:
    return store.folder(root) / "sizes_asks.json"


def pending(root: Path) -> dict:
    try:
        got = json.loads(_path(root).read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root: Path, entries: dict) -> None:
    d = store._ready(root)
    tmp = d / "sizes_asks.json.tmp"
    tmp.write_text(json.dumps(entries, default=str))
    tmp.replace(d / "sizes_asks.json")


def _drop(root: Path, key: str) -> None:
    entries = pending(root)
    if entries.pop(key, None) is not None:
        _save(root, entries)


# ---- the console ----------------------------------------------------------------------------------------------------

def _api():
    """(client, org slug). Raises client.ApiError when not signed in or the organisation is not known."""
    from .. import client
    r = _REMOTE
    token = client.load_token(r.server)
    if not token:
        raise client.ApiError(401, "unauthorized", "not signed in")
    api = client.Client(r.server, token)
    org = r.org or _ORG.get(r.server)
    if not org:
        me = api.me()
        org = (me.get("token") or {}).get("org") or ((me.get("orgs") or [{}])[0].get("slug") if len(me.get("orgs") or []) == 1 else None)
        if not org:
            raise client.ApiError(409, "which_org", "this login belongs to more than one organisation: start `codecop mcp --org <slug>`")
        _ORG[r.server] = org
    return api, org


def _why(e) -> str:
    return REFUSED.get(getattr(e, "code", ""), "") or " ".join(str(getattr(e, "message", "") or e).split())[:200] or "the console did not answer"


def _outcome(ask: dict) -> dict:
    """{state: done, answer} | {state: cannot, why} | {state: fallback, why} | {state: pending} from an Ask."""
    rec = ask.get("record") or {}
    if ask.get("state") == "done" and isinstance(rec.get("answer"), dict):
        return {"state": "done", "answer": rec["answer"], "ask": ask.get("id")}
    if ask.get("state") in ("failed", "done") and rec.get("cannot"):
        return {"state": "cannot", "why": str(rec["cannot"])[:600], "ask": ask.get("id")}
    if ask.get("final"):
        return {"state": "fallback", "why": f"the runner gave no answer ({ask.get('reason') or rec.get('error') or ask.get('state')})"[:300]}
    return {"state": "pending", "ask": ask.get("id")}


def measure(root: Path, it: dict, req: dict, wait_s: float = WAIT_S) -> dict:
    """The row's sizes on CodeCop's runner: its pending ask read again, else a new ask; waits up to wait_s.
    {state: done, answer, ask} | {state: cannot, why} | {state: pending, ask} | {state: fallback, why}."""
    from .. import client
    from . import push
    t0 = time.monotonic()
    key = key_of(req)
    try:
        api, org = _api()
        base = f"/api/v1/orgs/{quote(org)}"
        entries = pending(root)
        e = entries.get(key)
        if e is not None:
            try:
                # an ask past QUEUED_GIVE_UP_S is looked at without waiting: a runner that never took it will not now
                wait = 0 if _age(e.get("posted")) > QUEUED_GIVE_UP_S else max(0, int(wait_s - 2))
                ask = api.request("GET", f"{base}/asks/{quote(e['ask'])}?wait_s={wait}", timeout=int(wait_s) + 10)
            except client.ApiError as err:
                if err.status == 404:
                    _drop(root, key)
                    return {"state": "fallback", "why": "the runner's earlier ask is gone"}
                raise
        else:
            for k in [k for k, v in entries.items() if v.get("item") == it["id"]]:
                entries.pop(k)          # the row changed since: that answer would be of another statement
            name = push.remote_name(root) or Path(root).name
            ask = api.request("POST", f"{base}/asks", {"kind": "sizes", "request": req, "repo": name, "via": "cli",
                                                       "wait_s": max(0, int(wait_s - 3))}, timeout=int(wait_s) + 10)
            entries[key] = {"ask": ask["id"], "item": it["id"], "fingerprint": it.get("fingerprint") or "", "org": org,
                            "server": _REMOTE.server, "posted": store.now(), "request": req}
            _save(root, entries)
    except client.ApiError as err:
        return {"state": "fallback", "why": _why(err)}
    got = _outcome(ask)
    if got["state"] == "pending" and ask.get("state") == "queued" and _age(entries.get(key, {}).get("posted")) > QUEUED_GIVE_UP_S:
        try:        # no runner took it (none free, or it went away): not left waiting for the console's sweep
            api.request("POST", f"{base}/asks/{quote(ask['id'])}/cancel", {}, timeout=10)
        except client.ApiError:
            pass
        got = {"state": "fallback", "why": f"no runner took it within {int(QUEUED_GIVE_UP_S // 60)} minutes"}
    if got["state"] != "pending":
        _drop(root, key)
    got["seconds"] = round(time.monotonic() - t0, 1)
    return got


def _age(when) -> float:
    from datetime import datetime, timezone
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(when).replace("Z", "+00:00"))).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def shown(it: dict, got: dict) -> dict:
    """CodeCop's own run of the sizes as the record's fields (Shown; Problem found below the expected value)."""
    from . import sizes as SZ
    lim = got["limit"]
    return {"state": store.rules.FIGURES_STATE, "basis": "shown", "outcome": store.rules.limit_outcome(lim) or "holds",
            "evidence": {"figures": got["figures"], "limit": lim, "run": got["run"]}, "result": SZ.words(it, got)[:600]}


def pickup(root: Path, doc: dict) -> int:
    """what_to_prove: the finished runner answers of rows still listed with the same fingerprint, recorded as CodeCop's
    own run (a run here would have written the same record). Returns how many were recorded. Never raises."""
    from . import sizes as SZ
    if _REMOTE is None:
        return 0
    entries = pending(root)
    if not entries:
        return 0
    by_id = {it["id"]: it for it in doc.get("items") or []}
    n = 0
    try:
        api, org = _api()
    except Exception:       # noqa: BLE001 -- the console is away: the next call tries again
        return 0
    for key, e in list(entries.items()):
        it = by_id.get(e.get("item"))
        if it is None or (it.get("fingerprint") or "") != e.get("fingerprint"):
            continue
        try:
            ask = api.request("GET", f"/api/v1/orgs/{quote(e.get('org') or org)}/asks/{quote(e['ask'])}", timeout=PICKUP_TIMEOUT_S)
        except Exception as err:      # noqa: BLE001
            if getattr(err, "status", 0) == 404:
                _drop(root, key)
            continue
        got = _outcome(ask)
        if got["state"] == "pending":
            continue
        _drop(root, key)
        if got["state"] != "done":
            continue        # the row stays open: its next prove runs it again (here or on the runner) and says why
        try:
            res = SZ.finish(it, e["request"], got["answer"])
        except SZ.Cannot:
            continue
        res["run"]["where"] = "runner"
        r = shown(it, res)
        store.proof(root, doc["change"], it, r["state"], basis="shown", by="codecop", outcome=r["outcome"], evidence=r["evidence"],
                    result=r["result"])
        n += 1
    return n
