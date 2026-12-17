"""Best-effort verification for a clean, local PR. No scan, paid runner or hosted measurement."""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from .. import onboarding
from . import change, ci, items, run, store


def _peer_records(root, ch, candidates):
    """Only reuse CodeCop's file-free observations of the exact same committed change."""
    if not candidates or onboarding.state(root).get("team"):
        return []
    records = []
    listing = change.git(root, "worktree", "list", "--porcelain", "-z", ok=True)
    for field in listing.split("\0"):
        if not field.startswith("worktree "):
            continue
        peer = Path(field[9:])
        if peer == root or not peer.is_dir() or onboarding.state(peer).get("team"):
            continue
        for rec in store.load(peer):
            at = rec.get("at") or {}
            if (rec.get("type") == "proof" and rec.get("by") == "codecop" and rec.get("basis") in ("read", "shown")
                    and rec.get("kind") in ci.RUNS_OVER_CLAIM and not (rec.get("evidence") or {}).get("file")
                    and at.get("dirty") is False and at.get("commit") == ch["commit"] and at.get("base") == ch["base"]
                    and (rec["item"], rec.get("state"), at.get("fingerprint")) in candidates):
                records.append(rec)
    return sorted(records, key=lambda r: r.get("when") or "")


def _reason(kind, why):
    # The runner's message can contain SQL, paths and exception text. Publish fixed labels only.
    if kind == "screen":
        if "no render profile" in why or "no target" in why:
            return "No matching screen render profile"
        return "Screen could not be rendered"
    if kind == "query":
        if "engine" in why:
            return "Database engine unknown or unsupported"
        if "sandbox" in why:
            return "Database sandbox could not verify the statement"
        return "Query could not be measured"
    return "Loop bound unknown" if kind == "loop" else "Model call limits could not be established"


def verify_missing(root, doc, found, st, config):
    ch = found["change"]
    strict = bool(st["only_codecop_proof"])
    local = {**st, "sizes_where": "local"}
    remaining = int(st["ci_run_max"])
    sizes = int(st["ci_sizes_max"])
    gaps = Counter()
    candidates = {(it["id"], p["state"], it["fingerprint"]) for it in doc["items"]
                  if it["kind"] in ci.RUNS_OVER_CLAIM and it.get("fingerprint")
                  for p in it["proof"] if p["status"] in ("missing", "stale")}
    peers = _peer_records(root, ch, candidates)

    def refresh():
        records = store.load(root) + peers
        doc["items"] = store.apply(found["items"], records, root, strict, base=ch["base"])

    if peers:
        refresh()
    attempted = False
    for it in doc["items"]:
        kind = it["kind"]
        if kind not in ci.RUNS:
            continue
        states = [p["state"] for p in it["proof"] if p["status"] in ("missing", "stale")
                  and p["state"] not in store.not_checked(it)]
        if kind == "screen":
            if "works" not in states:
                continue
            if os.environ.get("CODECOP_EXEC_FORK") == "1":
                gaps["Rendering disabled for fork changes"] += 1
                continue
            states = ["works"]
        if not states:
            continue
        if remaining <= 0:
            gaps["Verification limit reached"] += 1
            continue
        if items.FIGURES in states:
            if ((it.get("detail") or {}).get("limit") or {}).get("nothing"):
                states.remove(items.FIGURES)
            elif sizes <= 0:
                gaps["Query sizing limit reached"] += 1
                states.remove(items.FIGURES)
            else:
                sizes -= 1
        if not states:
            continue
        attempted = True
        remaining -= 1
        try:
            _, cannot = run.run_states(root, ch, it, states, found, local, config)
        except Exception:  # A single unavailable runner must not prevent the remaining checks.
            gaps["Local verification interrupted for this check"] += 1
            continue
        gaps.update({_reason(kind, row.get("why", "")) for row in cannot})
    if attempted:
        refresh()
    doc["local_gaps"] = [f"{reason} ({n})" for reason, n in gaps.items()]
