"""One source comparison for managed review and preview. Publication only replays it."""
from __future__ import annotations

import re

from .archmap import behavior, change, controls, knowledge, product, progressive, review_rules
from .proofs import config_of, items
from .proofs.change import ChangeError


def discover(root, scope, doc):
    """Compare tracked sources. Working observations are provisional. The default needs neither a built map nor a model."""
    base, head = scope["merge_base"], scope["head"]
    working = bool(scope["local_edits"] and not scope["committed"])
    if not scope["files"] or (not working and base == head):
        return [], []
    if working:
        head = None
        if any((root / p).resolve() != root / p for p in scope["files"]):
            return [], ["Working product analysis skipped because the change contains linked paths."]
    cfg = config_of(root)
    if not change.settings_of(cfg)["enabled"]:
        return [], []
    if not working and "_controls" not in doc:
        controls.collect(root, doc)
    gaps = []
    try:
        prior = knowledge.recall(root, base, scope["files"])
    except (ValueError, OSError, ChangeError):
        prior = []
        gaps.append("Earlier product knowledge unavailable.")
    hints = progressive.scope_files(doc)
    record = change.stored_for(root, head) if head else None
    if not change.matches(record, base, head, hints):
        record = change.compute(root, base, head, cache=change.local_dir(root), config=cfg,
                                archmap=change.map_file(root), use_model=False, scope_files=hints)
    if record.get("not_read"):
        gaps.append("Some caller paths were unavailable. Check affected consumers.")
    rows = product.analyze(root, base, head, doc, prior, logic=record, working=working)
    history = {r["id"]: r for r in prior}
    for row in rows:
        old = history.get(row["id"])
        if old and old.get("after"):
            row["prior"] = {k: old[k] for k in ("after", "after_at", "source", "unresolved") if old.get(k)}
    # Existing, separately supplied notes keep their original visibility and rendering.
    return rows, gaps


def targets(rows):
    """Use parser positions as investigation anchors. The agent cannot supply its own diff."""
    for r in rows:
        if r["source"] != "candidate" or not r["after_at"]:
            continue
        try:
            path, line = behavior._cite(r["after_at"][0])
        except ValueError:
            continue
        yield dict(id=r["id"], file=path, line=line, label=r["rule"], area=r["area"],
                   before_at=r["before_at"], entries=r.get("entries", []), prior=r.get("prior", {}))


def interpret(root, scope, rows, reports):
    """Fill unanswered questions only. A checked citation still isn't a verified rule."""
    if not isinstance(reports, list) or not reports:
        raise ValueError("Supply a nonempty list of behavior interpretations.")
    current = {r["id"]: r for r in rows}
    seen, cache = set(), {}
    base, head = scope["merge_base"], scope["head"]
    exact = change.exact_of(change.diff(root, base, head))
    for report in reports:
        if not isinstance(report, dict) or not isinstance(report.get("id"), str):
            raise ValueError("Use a behavior id from this review.")
        key = report["id"]
        r = current.get(key)
        if not r or (r["source"] != "candidate" and not r.get("interpreted")) or key in seen or not r["after_at"]:
            raise ValueError("Choose each unresolved behavior from the current review at most once.")
        seen.add(key)
        if set(report) - {"id", "area", "rule", "before", "before_at", "after", "after_at", "unresolved"}:
            raise ValueError("Only supply a cited interpretation of this change.")
        note = behavior._payload({k: v for k, v in report.items() if k not in ("id", "area")})
        if not note.get("rule") or not isinstance(report.get("area"), str):
            raise ValueError("Name the area and rule.")
        area = behavior._payload(dict(after=report["area"], after_at=note["after_at"]))["after"]
        if len(area) > 70 or not re.fullmatch(r"[\w /&.+()-]+", area):
            raise ValueError("Use a short product area name.")
        for field, side in (("after_at", "new"), ("before_at", "old")):
            if not r[field] and not note.get(field):
                continue
            if not note.get(field) or not r[field] or note[field][0] != r[field][0]:
                raise ValueError("Start with the exact parser citation on each side of the change.")
            path, line = behavior._cite(note[field][0])
            if not any(a <= line <= b for a, b in exact.get(path, {}).get(side, [])):
                raise ValueError("The cited decision must intersect the changed lines.")
        behavior._sources(root, note, base, head, cache)
        if note.get("before") == note["after"]:
            raise ValueError("Omit unchanged behavior.")
        related = set(r.get("paths", []))
        related.update(behavior._span(ref)[0] for ref in note["after_at"] if not items.is_test(ref.split(":")[0]))
        # Keep the detected identity and both anchors. Never replace a parsed outcome.
        area_id = r["area_id"] if area == r["area"] else "area-" + change._sha("purpose:" + area.casefold())
        current[key] = {**r, **note, "area": area, "area_id": area_id, "source": "agent",
                        "interpreted": True, "paths": sorted(related), "unresolved": note.get("unresolved", "")}
    return list(current.values())


def from_investigation(root, scope, rows, investigation):
    reports = [p["behavior"] for p in investigation.get("proposals", []) if p.get("behavior")]
    for report in reports:
        try:
            rows = interpret(root, scope, rows, [report])
        except (ValueError, OSError, ChangeError, change.ChangeError):
            investigation.setdefault("gaps", []).append("Discarded an unsupported behavior interpretation.")
    return rows


def remember(root, scope, rows):
    # Notes written separately through the legacy API may be private.
    shared = [r for r in rows if r["source"] != "agent" or r.get("interpreted")]
    knowledge.remember(root, scope["merge_base"], scope["head"], shared)


def summary(rows):
    """Short private brief, including unresolved investigation anchors for text-only clients."""
    lines = []
    ranked = sorted(rows, key=lambda r: (r["status"] != "failed", not r.get("prior"),
                                        not r.get("entries"), not r.get("evidence"), not r["before_at"]))
    tasks = list(targets(ranked))
    if tasks:
        lines.append(f"{len(tasks)} product decisions to investigate. Trace both revisions and cite relevant tests. "
                     "See verification.behaviors in the review JSON for the full list.")
        for t in tasks[:3]:
            before = next(iter(t["before_at"]), "Added")
            lines.append(f"{t['id']} · {t['area']} · {t['label']} · {before} → {t['file']}:{t['line']}")
    for r in rows:
        if r["source"] == "candidate":
            continue
        lines.append(f"{r['area']} · {r['rule']} · {r['before'] or 'Added'} → {r['after'] or 'Removed'}")
    return lines


def render(rows, scope, repo, existing=""):
    """One row per outcome. Never turn a proposed scenario, a hit or suite totals into a pass."""
    plain, cite = review_rules._plain, review_rules._source
    statuses = {"failed": "Test failed", "distinguished": "Test distinguishes change",
                "reached": "Test reached code", "unverified": "Source only"}
    ranked = sorted(rows, key=lambda r: (r["status"] != "failed", r["area"], r["rule"]))
    table, sources, seen, gaps = [], [], set(), []
    for r in ranked:
        if r["source"] in ("candidate", "control") or r["source"] == "agent" and not r.get("interpreted"):
            continue
        key = (r["area"], r["rule"], r["before"], r["after"])
        if key in seen or (r["status"] == "unverified" and all(s.casefold() in existing.casefold() for s in key[2:])):
            continue
        seen.add(key)
        label = r["area"] if r["area"].casefold() == r["rule"].casefold() else r["area"] + " · " + r["rule"]
        status = statuses[r["status"]]
        if r["source"] == "agent" and r["status"] == "unverified":
            status = "Agent interpretation"
        values = [plain(r["before"] or "—"), plain(r["after"] or "—")]
        if r["source"] == "parsed" and all(re.fullmatch(r"LIMIT [0-9]+", x) for x in values):
            values = [f"`{x}`" for x in values]
        line = "| " + " | ".join([plain(label), *values, status]) + " |"
        if len(line) <= 330 and len(table) < 4:
            table.append(line)
        else:
            sources.append(f"- **{plain(label)}** · {plain(r['before'])} → {plain(r['after'])} · {status}")
        refs = []
        for field, rev in (("before_at", "merge_base"), ("after_at", "head")):
            if r[field]:
                refs.append(field.split("_")[0].title() + " " + cite(repo, scope[rev], r[field][0]))
        if r.get("unresolved"):
            gaps.append(plain(r["unresolved"]))
        if r.get("entries"):
            refs.append("Reached from " + ", ".join(plain(label) for label in r["entries"][:3]))
        if r["source"] == "agent":
            refs.append("Agent interpretation")
        for ev in sorted(r["evidence"], key=lambda e: e["outcome"] != r["status"])[:2]:
            outcome = {"failed": "Test failed after reaching this code", "reached": "Passing test reached this code",
                       "distinguished": "Assertion passed here and failed with the previous source file"}[ev["outcome"]]
            try:
                behavior._span(ev["at"])
            except ValueError:
                refs.append(outcome)
                continue
            refs.append(outcome + " · " + cite(repo, scope["head"], ev["at"]))
        sources.append(f"- **{plain(label)}** · " + " · ".join(refs))
    parts = []
    if table:
        parts.append("\n".join(["| Behavior | Before | Now | Evidence |", "|---|---|---|---|", *table]))
    if gaps:
        parts.append("**Still to check** · " + gaps[0])
        sources.extend("- " + gap for gap in gaps[1:])
    if sources:
        bounded = []
        size = 0
        for line in sources:
            size += len(line)
            if size > 9000:
                bounded.append("More behavior details are available in the local review.")
                break
            bounded.append(line)
        parts.append("<details><summary>Behavior evidence and sources</summary>\n\n" +
                     "\n".join(bounded) + "\n\n</details>")
    return "\n\n".join(parts)


def team_reports(rows, existing):
    """Use the existing approved evidence payload. Never export tests, histories or inferred proof."""
    notes = list(existing or [])
    for r in rows:
        if len(notes) >= 50:
            break
        if not (r["source"] == "parsed" or r.get("interpreted")) or not r["after"] or not r["after_at"]:
            continue
        try:
            note = behavior._payload(dict(element=r["area"], rule=r["rule"], before=r["before"],
                                          before_at=r["before_at"], after=r["after"], after_at=r["after_at"],
                                          unresolved=r.get("unresolved", "")))
        except ValueError:
            continue
        if note not in notes:
            notes.append(note)
    return notes
