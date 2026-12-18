"""Coordinate the active coding agent or a local subscription runner with isolated checks.

Only the sandbox can report an observed pass. Neither an agent proposal nor a
runner's external summary can change a CodeCop verdict or satisfy a proof.
"""
from pathlib import Path

from . import agent, reviewchecks, reviewprofile
from .archmap import change, investigate as investigation, investigation_cli
from .proofs import config_of, items
from .proofs.change import ChangeError, git

RUNNERS = frozenset("pytest unittest jest vitest cargo go node npm pnpm yarn dotnet gradle maven rspec other".split())


def validate_report(report, review_id):
    fields = ("passed", "failed", "skipped")
    if (not isinstance(report, dict) or report.keys() != {"review_id", "runner", *fields}
            or report["review_id"] != review_id or not isinstance(report["runner"], str)
            or report["runner"] not in RUNNERS
            or not all(type(report[k]) is int and 0 <= report[k] <= 10**7 for k in fields)
            or not sum(report[k] for k in fields)):
        raise ValueError("Use actual test counts, a supported runner and the current clean review_id.")
    return {k: report[k] for k in ("runner", *fields)}


def remaining_setups(rows):
    return sorted({r["path"] + ":" + r["code"] for r in rows if reviewprofile.eligible(r)})


def retry_plans(root, ident, rows, setup):
    """Bind agent input to known blocked selectors. Validate the entire batch before running anything."""
    if (not isinstance(setup, dict) or setup.keys() != {"review_id", "checks"}
            or setup["review_id"] != ident or not isinstance(setup["checks"], list) or not setup["checks"]):
        raise ValueError("Use the current review_id and blocked checks for setup.")
    blocked = {r["id"]: r for r in rows if reviewprofile.eligible(r)}
    plans = {}
    for item in setup["checks"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] not in blocked:
            raise ValueError("Choose each blocked test ID once from this review.")
        row = blocked.pop(item["id"])
        plans[item["id"]] = reviewprofile.validate(root, {k: v for k, v in item.items() if k != "id"}, row)
    return plans


def retry(root, base, check, plan):
    from .changereview import _digest
    fingerprint = _digest(plan)
    if check.get("_setup_attempt") == fingerprint:
        return
    check["_setup"] = plan
    check["_setup_attempt"] = fingerprint
    check.update(reviewchecks.run(root, base=base, check=check))


def apply_setups(root, base, extra, investigation):
    """A standalone proposal has already gone through independent source verification."""
    blocked = {r["id"]: r for r in extra if reviewprofile.eligible(r)}
    for proposal in investigation.get("proposals", []):
        check = blocked.pop(proposal.get("element"), None)
        if not check or not proposal.get("setup"):
            continue
        try:
            plan = reviewprofile.validate(root, proposal["setup"], check)
        except (OSError, ValueError, ChangeError):
            investigation.setdefault("gaps", []).append("Discarded an invalid sandbox setup.")
            continue
        retry(root, base, check, plan)


def _targets(rows):
    # A review can have many expectations for the same source location.
    seen = set()
    for row in rows:
        path, line = row.get("path"), row.get("line") or 1
        if reviewprofile.eligible(row):
            # Group a common setup failure so the agent investigates it once.
            if (path, row["code"]) not in seen:
                seen.add((path, row["code"]))
                yield dict(id=row["id"], file=path, line=line, label="Test setup", setup=row["code"],
                           language=row.get("lang", "python"))
            continue
        if (not path or row.get("selector") or row["state"] not in {"untested", "question", "issue", "failed"}
                or (path, line) in seen or change.kind_of(path) != "code"):
            continue
        seen.add((path, line))
        yield dict(id=row["id"], file=path, line=line, label=row["title"])


def _test_candidates(root, targets, files):
    """Locate matching Python test modules without collecting or importing project code."""
    modules = {Path(t["file"]).stem for t in targets if t["file"].endswith(".py")}
    names = {name for stem in modules for name in (f"test_{stem}.py", f"{stem}_test.py")}
    paths = set(files)
    if names:
        tracked = git(root, "ls-files", "-z", "--", "*.py").split("\0")
        paths.update(p for p in tracked if Path(p).name in names)
    candidates = {}
    for path in sorted(paths):
        if path.endswith(".py") and items.is_test(path) and reviewchecks._source(root, path):
            for row in reviewchecks._functions(path, None, (root / path).read_text(errors="replace")):
                if row.get("selector"):
                    candidates[f"{path}:{row['line']}"] = dict(row, related=True)
    return candidates


def investigate(root, scope, rows, previous, behaviors=()):
    from . import productreview
    targets = list(productreview.targets(behaviors))
    anchored = {(t["file"], t["line"]) for t in targets}
    targets.extend(t for t in _targets(rows) if t.get("setup") or (t["file"], t["line"]) not in anchored)
    setup = sorted({t["file"] + ":" + t["setup"] for t in targets if t.get("setup")})
    if (previous and previous.get("proposals") and not previous.get("gaps")
            and previous.get("setup", []) == setup):
        return previous
    if not targets:
        return {}
    # MCP already has an authoring agent. Give it evidence and concrete follow-up
    # work via describe() rather than recursively launching the same client.
    if agent.mcp_client.get():
        return {"active": True, "setup": setup}
    try:
        cfg = config_of(root)
        settings = change.settings_of(cfg)
        limit = investigation_cli._limit(cfg, (cfg.get("agent") or {}).get("pr_budget_usd"))
        candidates = _test_candidates(root, targets, scope["files"])
        files = {r["path"] for r in candidates.values()}
        # Let the existing investigator trace the consumers identified by the parser,
        # even when the caller itself hasn't changed in this PR.
        files.update(path for row in behaviors if row["source"] == "candidate"
                     for path in row.get("paths", []) if change.kind_of(path) == "code")
        for t in targets:
            t["tests"] = [ref for ref, row in candidates.items()
                          if Path(t["file"]).stem in Path(row["path"]).stem]
        result = investigation.run(
            root, {"targets": targets, "base": scope["merge_base"]}, review=True, head=None if scope["local_edits"] else scope["head"],
            authorize=lambda: investigation_cli.authorize(settings), max_usd=limit,
            candidate_files=files, model=change.model_of(settings))
        result["setup"] = setup
        chosen = {ref for p in result["proposals"] for ref in p["at"] if ref in candidates}
        result["related"] = [candidates[ref] for ref in sorted(chosen)]
        return result
    except (agent.AgentError, OSError, ValueError, change.ChangeError, ChangeError):
        return {"gaps": ["Agent investigation incomplete. Check local agent settings."]}


def describe(result, investigation):
    """Expose a private work list. Never put agent prompts or unsupported claims on GitHub."""
    scope = result["scope"]
    tasks = []
    for row in result["checks"]:
        if row["state"] in ("issue", "failed", "untested", "question"):
            tasks.append({k: row[k] for k in ("id", "path", "line", "state", "title", "detail", "code",
                                             "selector", "lang", "runner", "base") if k in row})
    result["verification"] = dict(tasks=tasks, **{k: v for k, v in investigation.items() if k != "related"})
    result["verification"]["gaps"] = list(investigation.get("gaps", []))
    lines = list(investigation.get("gaps", []))
    if investigation.get("setup"):
        lines.append("Investigate blocked tests in verification.tasks. Retry review with setup, this review_id "
                     "and the blocked check IDs for missing tracked fixtures, Python import roots or tools "
                     "invoked literally in the selected test.")
        blocked = [t for t in tasks if reviewprofile.eligible(t)]
        lines.extend(f"{t['id']} · {t['code']} · {t['path']}::{t['selector']}" for t in blocked[:3])
        if scope["local_edits"]:
            lines.append(f"Review ID · {result['review_id']} · Local edits, setup will remain provisional.")
    for mode, label in (("learned", "Saved a passing sandbox setup"), ("reused", "Reused a sandbox setup"),
                        ("proposed", "Tried a proposed sandbox setup without saving it")):
        count = sum(r.get("setup_used") == mode for r in result["checks"])
        if count:
            lines.append(f"{label} · {count}")
    for proposal in investigation.get("proposals", []):
        lines.append(f"Check · {proposal['claim']} ({', '.join(proposal['at'])})")
        if proposal["unresolved"]:
            lines.append("Unresolved · " + proposal["unresolved"])
    if (tasks or result.get("behaviors")) and not (scope["committed"] and scope["local_edits"]):
        lines.append("Investigate open checks, exercise a normal case and an edge case, and fix or explain failures. "
                     "Re-review after changes. Report any remaining gaps.")
        if not scope["local_edits"]:
            lines.append("For project tests run separately on this revision, include test_report with preview_pr. "
                         f"Review ID · {result['review_id']}")
    if lines:
        result["text"] += "\n" + "\n".join(lines)
