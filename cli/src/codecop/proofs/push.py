"""`codecop prove push`: send this checkout's proof list, its records and the recordings they cite to the CodeCop server,
for the commit checked out, so the change's proof table is on the server (the pull request, the console, other agents).

What leaves this machine (`payload`), and nothing else:
  - the list, each item cut to id, kind, place (file:line), name, the states it must show and its fingerprint (a hash);
    the item's `detail` (statement text, DDL, code) is NOT sent;
  - the records of the listed items (schemas/proof.schema.json): what was measured or read in words, and the code lines a
    record cites (they are already in the record); local paths are cut to a file name;
  - the recordings Claimed records cite, when the server does not hold them yet;
  - a question (its `what`: names and file:line from CodeCop's rules, or your own agent's reworded
    words), its kind, its answer form, why and cost; who picked the rows and what it cost (no prompt, no diff);
  - the expected values recorded here for the change's files and items (expect notes: what grows and the numbers your
    user gave), so the pull-request check and the console read them; each line keeps its source.

No measurement runs here and nothing is recorded: a push only copies what `codecop prove run|block` wrote.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import quote, urlencode

from . import change as CH, store

ITEM_KEYS = ("id", "slot", "kind", "where", "file", "line", "symbol", "what", "change", "must_show", "fingerprint")
MORE_KEYS = ("not_checked", "why_listed", "check", "required", "gone", "no_flag")  # sent only when the item has them: the states CodeCop cannot prove
#                                                                   today, why a code row is listed, a question's kind,
#                                                                   an ask no longer raised, a row whose `fixed` is not flagged


class PushError(RuntimeError):
    pass


def team_remote_name(root: Path) -> str:
    """Only auto-associate an explicit GitHub origin. Local paths and mirrors can share the same suffix."""
    url = CH.git(root, "remote", "get-url", "origin", ok=True).strip()
    match = re.fullmatch(
        r"(?:https://github[.]com/|git@github[.]com:|ssh://git@github[.]com(?::22)?/)"
        r"([a-z0-9-]+/[a-z0-9_.-]+?)(?:[.]git)?/?", url, re.I | re.ASCII)
    return match.group(1) if match else ""


def remote_name(root: Path) -> str:
    """owner/name of the checkout's `origin` (else its first remote), or '' when it has none."""
    url = CH.git(root, "remote", "get-url", "origin", ok=True).strip()
    if not url:
        first = (CH.git(root, "remote", ok=True).split() or [""])[0]
        url = CH.git(root, "remote", "get-url", first, ok=True).strip() if first else ""
    m = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""


def branch_of(root: Path) -> str:
    name = CH.git(root, "rev-parse", "--abbrev-ref", "HEAD", ok=True).strip()
    return "" if name in ("", "HEAD") else name


def _record(rec: dict) -> dict:
    """A record as it is sent: the same line, with local paths cut."""
    out = {k: v for k, v in rec.items() if k != "evidence"}
    if rec.get("type") == "proof":
        ev = dict(rec.get("evidence") or {})
        ev.pop("ask_path", None)
        ev.pop("comparison", None)
        ev.pop("visual_comparison", None)  # validated pairs travel with the list
        ev.update(store.rules.comparison_fields(rec))
        if isinstance(ev.get("file"), dict):
            f = ev["file"]
            ev["file"] = {"path": Path(str(f.get("path") or "")).name, "sha256": f.get("sha256"), "bytes": f.get("bytes")}
        out["evidence"] = ev
    return out


def expected_notes(root: Path, doc: dict, most: int = 40) -> list[dict]:
    """The expected values recorded on this machine (expect notes with `expected` lines, in CodeCop's state dir) for this
    change: a note on one of its files, or on an item its list names. Each as {about, value}: the lines keep their source
    (said by the user, or the agent's guess) and the server merges them into the project's note for that item."""
    from . import expect as EX, rules
    files = {f.get("path") for f in (doc.get("change") or {}).get("files") or []}
    names = {str(it.get("symbol") or "").lower() for it in doc.get("items") or [] if it.get("symbol")}
    out = []
    for e in EX.entries_of(root):
        value = rules.clean_expected(e.get("value"))
        if value is None or e.get("status") not in (None, "", "active"):
            continue
        ex = value["expected"]
        where = str(ex.get("where") or "").split("#")[0]
        if where in files or ex["item"].lower() in names or any(EX.covers(e, f) for f in files if f):
            out.append({"about": list(e.get("about") or [])[:3] if isinstance(e.get("about"), list) else e.get("about"), "value": value})
    return out[:most]


def payload(doc: dict, records: list[dict], *, repo: str, branch: str, pr_number: int | None, agent: str = "",
            expected: list[dict] | None = None) -> tuple[dict, dict]:
    """(the request body, {sha256: the local copy of each cited recording}). `expected`: the local expected values
    (expected_notes), sent so the pull-request check and the console read them."""
    ids = {it["id"] for it in doc["items"]}
    slots = {it.get("slot") for it in doc["items"] if it.get("slot")}
    base = doc["change"].get("base") or ""
    records = store.for_review(records, doc["change"])
    # the listed items' records, and what the agent said about items the list does not hold (found on its own) against this base
    mine = [r for r in records if r.get("item") in ids or (r.get("slot") and r["slot"] in slots)
            or (r.get("found") and base and (r.get("at") or {}).get("base") == base)]
    if doc["change"].get("review_key"):
        # A review preview only offers current evidence. Do not reintroduce
        # superseded or stale attachments when reading the ledger for upload.
        current = {p["record"] for item in doc["items"] for p in item.get("proof", [])
                   if p.get("record") and p["status"] != "stale"}
        mine = [r for r in mine if r.get("type") != "proof" or r.get("id") in current]
    files = {}
    for r in mine:
        f = (r.get("evidence") or {}).get("file") if r.get("type") == "proof" else None
        if isinstance(f, dict) and f.get("sha256") and f.get("stored"):
            files[f["sha256"]] = Path(f["stored"])
    ch, cov = doc["change"], doc["coverage"]
    def ask(it: dict) -> dict:
        d = it.get("detail") or {}
        return {"ask": {"why": d.get("sharp_why") or d.get("why") or "", "cost": d.get("cost") or "", "source": d.get("source") or "",
                        "form": dict(d.get("form") or {})}} if it.get("kind") == "check" else {}
    def sized(it: dict) -> dict:     # a new read's limit detail (words and numbers, no statement text) and a load against a limit
        d = it.get("detail") or {}
        return {**({"limit": store.rules.clean_spec(d["limit"])} if d.get("limit") else {}), **({"load": str(d["load"])[:400]} if d.get("load") else {})}
    items = [{**{k: it.get(k) for k in ITEM_KEYS}, **{k: it[k] for k in MORE_KEYS if it.get(k)}, **ask(it), **sized(it),
              # the row's standing here, where the code is: the server takes from it which records' cited lines still stand
              "proof": [{"state": p["state"], "status": p["status"], **({"record": p["record"]} if p.get("record") else {})} for p in it.get("proof") or []]}
             for it in doc["items"]]
    from . import advice
    body = {"repo": repo, "via": "cli",
            "change": {"branch": branch, "head": ch["commit"], "base_ref": ch["base_ref"], "base": ch["base"], "dirty": bool(ch["dirty"]),
                       **({"pr_number": pr_number} if pr_number is not None else {})},
            "list": {"items": items, "coverage": {"files": cov["files"], "notes": cov["notes"], "other_code": cov.get("other_code") or 0},
                     "hints": advice.shared_hints(doc), **({"said": doc["said"]} if doc.get("said") else {}),
                     **({"expected": doc["expected"]} if (doc.get("expected") or {}).get("recorded") or (doc.get("expected") or {}).get("missing") else {}),
                     "check_again": {k: v for k, v in (doc.get("check_again") or {}).items()
                                     if k in ("picked_by", "words", "cost_usd", "seconds", "of", "fallback")},
                     **({"behavior": doc["behavior"]} if doc.get("behavior") else {}),
                     **({"ui_changes": doc["ui_changes"]} if doc.get("ui_changes") else {}),
                     # the change's logic (`codecop arch change`, archmap/change.py) when it was computed for this head
                     **({"logic": doc["logic"]} if isinstance(doc.get("logic"), dict) else {})},
            "records": [_record(r) for r in mine], **({"agent": agent} if agent else {}),
            **({"expected_notes": expected} if expected else {})}
    return body, files


def push(client, org: str, root: Path, doc: dict, *, repo: str, branch: str, pr_number: int | None = None, agent: str = "",
         dry_run: bool = False, approved: str = "") -> dict:
    """Send it. Returns {table, sent: {items, records}, files: [{sha256, name, bytes, sent, why?}], body (dry run only)}."""
    from .. import client as api
    try:
        notes = expected_notes(root, doc)
    except Exception:       # noqa: BLE001 -- the list and its records go without them
        notes = []
    if not isinstance(doc.get("logic"), dict) and (doc.get("change") or {}).get("commit") and not (doc.get("change") or {}).get("dirty"):
        try:        # the logic change last computed here for this head (`codecop arch change`) goes with the list
            from ..archmap import change as logic_change
            got = logic_change.stored_for(root, doc["change"]["commit"])
            if got and not got.get("dirty") and got.get("base") == doc["change"].get("base"):
                doc = {**doc, "logic": got}
        except Exception:   # noqa: BLE001 -- the list goes without it
            pass
    if doc.get("ui_changes"):
        from .element_images import locate
        locate(root, doc["ui_changes"], doc["items"])
    body, local = payload(doc, store.load(root), repo=repo, branch=branch, pr_number=pr_number, agent=agent, expected=notes)
    from . import visuals
    pairs = [row for row in visuals.pairs(root, doc) if row["after"] in local]
    if pairs:
        body["list"]["visual_pairs"] = pairs
        for row in pairs:
            local[row["before"]] = store.folder(root) / "files" / (row["before"] + ".png")
    out = {"sent": {"items": len(body["list"]["items"]), "records": len(body["records"]), "expected_notes": len(notes)}, "files": [], "table": None}
    if dry_run or approved:
        # PR creation learns its number only after GitHub accepts the preview.
        # Bind every other field, including recording hashes, to the private preview.
        revision = {**body, "change": {k: v for k, v in body["change"].items() if k != "pr_number"}}
        fingerprint = hashlib.sha256(json.dumps(revision, sort_keys=True).encode()).hexdigest()
        if approved and approved != fingerprint:
            raise PushError("Evidence changed since preview. Review the current evidence before sharing.")
    if dry_run:
        out["fingerprint"] = fingerprint
        out["body"] = body
        out["files"] = [{"sha256": sha, "name": p.name, "bytes": p.stat().st_size if p.is_file() else 0, "sent": False,
                         "why": "dry run" if p.is_file() else "the kept copy is gone"} for sha, p in local.items()]
        return out
    base = f"/api/v1/orgs/{quote(org)}"
    try:
        table = client.request("POST", base + "/proofs", body, compress=True)
    except api.ApiError as e:
        raise PushError(str(e) or e.code) from e
    out["table"] = table
    named = {((r.get("evidence") or {}).get("file") or {}).get("sha256"): ((r.get("evidence") or {}).get("file") or {}).get("path")
             for r in body["records"] if isinstance((r.get("evidence") or {}).get("file"), dict)}
    for sha in table.get("files_wanted") or []:
        p = local.get(sha)
        row = {"sha256": sha, "name": named.get(sha) or (p.name if p else ""), "bytes": 0, "sent": False}
        out["files"].append(row)
        if p is None or not p.is_file():
            row["why"] = "the kept copy is gone from this machine"
            continue
        row["bytes"] = p.stat().st_size
        cap = int(((table.get("settings") or {}).get("recording_max_mb") or 0) * 1024 * 1024)
        if cap and row["bytes"] > cap:      # the server closes the connection on a larger body: say the limit instead
            from .sync import too_big
            row["why"] = too_big(row["name"], f"larger than {cap // (1024 * 1024)} MB")
            continue
        try:
            data = p.read_bytes()
            if approved and hashlib.sha256(data).hexdigest() != sha:
                row["why"] = "The attachment changed after preview."
                continue
            client.request("PUT", f"{base}/proofs/{table['id']}/files/{sha}?{urlencode({'name': p.name})}", data=data, timeout=600)
            row["sent"] = True
        except api.ApiError as e:
            from .sync import too_big       # over the console's size limit: says the limit and to record a shorter clip
            row["why"] = too_big(row["name"], str(e)) or (
                f"the console closed the connection while it was sent: it may be over the console's size limit "
                f"(proof.recording_max_mb); record a shorter clip" if e.code == "connection_lost" and row["bytes"] > 1_000_000 else str(e) or e.code)
    if any(f["sent"] for f in out["files"]):
        try:        # the table again: rows whose recording just arrived no longer read stale
            out["table"] = client.request("GET", f"{base}/proofs/{table['id']}")
        except api.ApiError:
            pass
    return out
