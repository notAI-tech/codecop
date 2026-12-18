"""Local proof inventory, selected checks and legacy clean PR verification.

No agent calls or agent budget. Use the same local proof records, sibling
worktree checks, verification limits and sanitized gaps on both paths.
"""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from .. import onboarding
from . import _list, change, ci, coverage, expectremote, hints, items, run, store


def _peer_records(root, ch, candidates):
    """Only reuse CodeCop's file-free observations of the exact same committed change."""
    if not candidates or ch.get("dirty") or onboarding.state(root).get("team"):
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
        if "dependencies_not_cached" in why:
            return "Local render image or dependencies not cached"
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


def runnable(item: dict) -> list[str]:
    """Missing states the local runner can attempt. No permissions are implied."""
    if item["kind"] not in ci.RUNS:
        return []
    unsupported = store.not_checked(item)
    states = [p["state"] for p in item["proof"] if p["status"] in ("missing", "stale")
              and p["state"] not in unsupported]
    if item["kind"] == "screen":
        return ["works"] if "works" in states else []
    if ((item.get("detail") or {}).get("limit") or {}).get("nothing"):
        states = [state for state in states if state != items.FIGURES]
    return states


def _database_images(root, item, states, found, gaps, cached):
    """Preflight each engine once. SQLite comparisons do not need a sizing container."""
    from .. import engines
    from ..engines.base import image_ready
    from . import sizes

    def available(engine):
        if engine not in cached:
            try:
                image = engines.get(engine).resolve_version(None)["image"]
                cached[engine] = image_ready(image, pull=False)[0]
            except (OSError, RuntimeError):
                cached[engine] = False
        return cached[engine]

    ctx = found["ctx"]
    ref = ctx["sites"].get(item["id"]) or {}
    site = ref.get("site") or {}
    engine = site.get("engine") or (item.get("detail") or {}).get("engine")
    databases = {engine}
    if ref.get("index"):
        table = ref["index"]["table"].lower()
        databases = {s.get("engine") for s in (ctx.get("inventory") or {}).get("call_sites") or []
                     if s.get("statement") == "select" and not s.get("is_test")
                     and table in {str(t).split(".")[-1].strip('"`').lower() for t in s.get("tables") or []}}
    if any(not available(name) for name in databases & set(sizes.ENGINES)):
        gaps["Local database sandbox image unavailable"] += 1
        return []
    if items.FIGURES in states and engine == "sqlite":
        if "pg_driver" not in cached:
            cached["pg_driver"] = sizes.postgres_too(root)
        if not cached["pg_driver"]:
            gaps["SQLite does not support the query sizing check"] += 1
            states.remove(items.FIGURES)
        elif not available("postgres"):
            gaps["PostgreSQL image unavailable for query sizing"] += 1
            states.remove(items.FIGURES)
    return states


def verify_missing(root, doc, found, st, config, *, selected=None):
    """Only the legacy verify-all caller passes None. An empty selection is inspection."""
    ch = found["change"]
    strict = bool(st["only_codecop_proof"])
    local = {**st, "sizes_where": "local"}
    remaining = int(st["ci_run_max"])
    sizes = int(st["ci_sizes_max"])
    gaps = Counter()
    cached = {}
    candidates = {(it["id"], p["state"], it["fingerprint"]) for it in doc["items"]
                  if it["kind"] in ci.RUNS_OVER_CLAIM and it.get("fingerprint")
                  for p in it["proof"] if p["status"] in ("missing", "stale")}
    peers = _peer_records(root, ch, candidates)

    def refresh():
        records = store.for_review(store.load(root), ch) + peers
        doc["items"] = store.apply(found["items"], records, root, strict, base=ch["base"])

    if peers:
        refresh()
    attempted = False
    for it in doc["items"]:
        if selected is not None and it["id"] not in selected:
            continue
        kind = it["kind"]
        states = runnable(it)
        if not states:
            continue
        if kind == "screen":
            if os.environ.get("CODECOP_EXEC_FORK") == "1":
                gaps["Rendering disabled for fork changes"] += 1
                continue
            if selected is not None:
                from .. import exec as execution
                if not execution.allows(execution.policy(root)["level"], "function"):
                    gaps["Execution policy prevents rendering"] += 1
                    continue
        if remaining <= 0:
            gaps["Verification limit reached"] += 1
            continue
        if items.FIGURES in states and sizes <= 0:
            gaps["Query sizing limit reached"] += 1
            states.remove(items.FIGURES)
        if not states:
            continue
        if selected is not None and kind == "query" and not _read_only(it):
            try:
                states = _database_images(root, it, states, found, gaps, cached)
            except Exception:
                gaps["Local database sandbox could not be prepared"] += 1
                continue
            if not states:
                continue
        if items.FIGURES in states:
            sizes -= 1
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


def _read_only(item):
    return item["kind"] in ("loop", "model_call") or (
        item["kind"] == "query" and (item.get("detail") or {}).get("statement") == "pasted")


def _collect(root, base, *, selected, clean, read_only_checks=False, auto=False):
    if (root / "codecop.toml").is_symlink():
        raise ValueError("Cannot review using a linked codecop.toml.")
    # Only a legacy clean PR explicitly requesting verification may start all
    # runners. Inspection must never settle tenant queries or time patterns.
    pick = None if selected is None else {
        "inspect_only": True, "agent_pick": "off", "agent_pick_max_usd": 0.0,
        "time_patterns": False, "sizes_where": "local", "scratch_globs": [],
    }
    with expectremote.local_only():
        doc, found, st, config = _list(root, base, None, all_rows=True, refine_agent=False, pick=pick)
        if clean and doc["change"]["dirty"]:
            raise ValueError("Commit your changes and run from a clean checkout of the pull request head.")
        if selected is not None:
            unknown = selected - {row["id"] for row in doc["items"]}
            if unknown:
                raise ValueError("A selected check is no longer available. Review this change again.")
            if auto or read_only_checks:
                selected = frozenset(it["id"] for it in doc["items"] if auto or _read_only(it)) | selected
            # No checkout-specified private registry, package source or image.
            kinds = dict(config.get("kinds") or {})
            ui = dict(kinds.get("ui") or {})
            config = {**config, "kinds": {**kinds, "ui": {**ui, "render": {"cache_only": True}}}}
        verify_missing(root, doc, found, st, config, selected=selected)
        if selected is not None:
            doc["local_limits"] = {"runs": int(st["ci_run_max"]), "sizes": int(st["ci_sizes_max"])}
    doc["coverage"] = coverage(found, doc["items"], st)
    doc["hints"] = hints(found, doc["items"], st)
    strip = doc["coverage"]["strip"]
    doc["strip"] = {**strip, "line": store.strip_line(strip), "sentence": store.strip_sentence(strip)}
    return doc, found, st, config


def collect(root: Path, base: str | None, *, selected=(), read_only_checks=False, auto=False):
    """Inspect by default. Auto checks eligible local items. Explicit selection never widens."""
    if isinstance(selected, str) or selected is None:
        raise ValueError("Supply a collection of exact check IDs.")
    selected = frozenset(selected)
    if selected and (auto or read_only_checks):
        raise ValueError("Use automatic review or select individual checks separately.")
    return _collect(Path(root).resolve(), base, selected=selected, clean=False, read_only_checks=read_only_checks, auto=auto)


def collect_pr(root: Path, base: str | None, *, verify=False):
    """Clean publication snapshot. Retain the legacy explicit verify-all option."""
    return _collect(Path(root).resolve(), base, selected=None if verify else frozenset(), clean=True)
