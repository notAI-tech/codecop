"""Preview a committed review privately. Publish that exact snapshot, without running project code."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from . import cicmd, onboard_sync, onboarding, prcli, prprefs, statedir
from .proofs import change, github, push
from .changereview import _save


def _call(repo, method, path, body=None):
    token = os.environ.get("GH_TOKEN") or cicmd._comment_token("GITHUB_TOKEN", github.API)
    if not token:
        raise ValueError("Run gh auth login or set GH_TOKEN or GITHUB_TOKEN.")
    try:
        return cicmd._github(method, f"{github.API}/repos/{repo}{path}", token, body)
    except cicmd.GitHubError as exc:
        raise ValueError(str(exc)) from exc


def get_pr(root: Path, number: int) -> dict:
    if type(number) is not int or number < 1:
        raise ValueError("Supply a positive PR number.")
    repo = push.team_remote_name(root)
    if not repo:
        raise ValueError("Use a github.com origin to read a pull request.")
    pr = _call(repo, "GET", f"/pulls/{number}")
    prcli._check_pr(pr, repo, push.branch_of(root), pr["base"]["ref"])
    if pr["head"]["sha"] != change.sha_of(root, "HEAD"):
        raise ValueError("The PR and local branch differ. Sync the branch with GitHub before reviewing this PR.")
    return pr


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _differences(root, scope):
    from .archmap import change as logic, pr_signals

    base, head = scope["merge_base"], scope["head"]
    try:
        hunks = logic.diff(root, base, head)
        return pr_signals.differences(root, base, head, hunks, {})
    except (logic.ChangeError, UnicodeError, ValueError, RecursionError):
        return None


def _review(doc, repo, differences, *, product=""):
    scope = doc["scope"]
    lines = ["### CodeCop review"]

    def source(path, line):
        label = f"`{quote(path, safe='/._-')}:{line}`"
        return f"[{label}](https://github.com/{repo}/blob/{scope['head']}/{quote(path)}#L{line})" if repo else label

    checks = [c for c in doc["checks"] if not (doc.get("_proof_doc") and c.get("shared"))]

    passed_tests = sum(c["state"] == "passed" and bool(c.get("selector")) and not c.get("lang") for c in checks)
    suites = sum(c["state"] == "passed" and bool(c.get("lang")) and bool(c.get("selector")) for c in checks)

    def group(states, heading, limit):
        groups = {}
        for state in states:
            for check in checks:
                if check["state"] != state:
                    continue
                evidence = check.get("evidence", "")
                if not evidence and state == "issue":
                    evidence = "Source inspection"
                title = check["title"]
                if state == "passed" and check.get("selector") and check.get("lang"):
                    noun = "suite" if suites == 1 else "suites"
                    title, evidence = f"{suites} test {noun} passed in isolation", ""
                elif state == "passed" and check.get("selector"):
                    noun = "test" if passed_tests == 1 else "tests"
                    title, evidence = f"{passed_tests} {noun} passed in isolation", ""
                locations = groups.setdefault((title, evidence), [])
                if check.get("path") and check.get("line"):
                    locations.append(source(check["path"], check["line"]))
        if groups:
            lines.extend(["", f"**{heading}**"])
        for (title, evidence), locations in list(groups.items())[:limit]:
            refs = ", ".join(locations[:3])
            if len(locations) > 3:
                refs += f" and {len(locations) - 3} more"
            lines.append("- " + " · ".join(filter(None, (title, evidence, refs))))
        if len(groups) > limit:
            lines.append(f"- {len(groups) - limit} additional topics omitted. See the full local review.")

    # A meaningful changed output belongs with the observed behavior. The comparison
    # remains in the evidence, including the exact sample counts. Never hide a failure.
    explained = {ref for row in doc.get("behaviors", []) if row["status"] == "distinguished"
                 and (row["source"] in {"parsed", "logic"} or row.get("interpreted"))
                 for ref in row["after_at"][:1]} if product else set()
    comparisons = [r for r in checks if r["state"] == "issue" and r.get("function")
                   and any(f"{r['path']}:{line}" in explained for line in r.get("decisions", []))]
    checks = [r for r in checks if r not in comparisons]
    group(("failed", "issue"), "Review needed", 8)
    if product:
        lines += ["", product]
    details_start = len(lines)
    group(("passed",), "Checked", 3)
    for comparison in comparisons:
        lines.append("- " + comparison["evidence"] + " · " + source(comparison["path"], comparison["line"]))
    # Only fixed labels may cross the publication boundary. Detail can contain local diagnostics.
    gaps, other = {}, {}
    for check in checks:
        if check["state"] != "untested":
            continue
        if check.get("runnable"):
            fallback = "check incomplete" if check.get("evidence") else "no run recorded"
            reason = check.get("gap") or fallback
            gaps[reason] = gaps.get(reason, 0) + 1
        else:
            title = check["title"]
            if suites and title == "Runtime behavior untested":
                title = "Changed files without a test linked to the behavior"
            other[title] = other.get(title, 0) + 1
    if gaps:
        count = sum(gaps.values())
        label = "eligible check incomplete" if count == 1 else "eligible checks incomplete"
        ranked = sorted(gaps.items(), key=lambda item: -item[1])
        reasons = [f"{reason.rstrip('.')} ({n})" for reason, n in ranked]
        lines += ["", f"**{count} {label}** · " + " · ".join(reasons[:2])]
        other.update(ranked[2:])
    if differences:
        lines += ["", "**What changed in the code**", "", "| Source | Before | Now |", "|---|---|---|"]
        for row in differences[:4]:
            where = source(row["file"], row["after_line"])
            lines.append(f"| {where} | `{row['before']}` | `{row['after']}` |")
        if len(differences) > 4:
            lines += ["", f"{len(differences) - 4} additional changes omitted. See the diff for details."]
    elif differences is None:
        lines += ["", "Source comparison unavailable."]
    if other:
        lines += ["", f"<details><summary>Other coverage gaps · {sum(other.values())}</summary>", ""]
        lines.extend(f"- {title} ({n})" for title, n in list(other.items())[:4])
        if len(other) > 4:
            lines.append(f"- {len(other) - 4} additional topics omitted. See the full local review.")
        lines += ["", "</details>"]
    if not doc["checks"] and not (doc.get("_proof_doc") or {}).get("_reported_tests"):
        lines += ["", "No applicable checks for this change."]
    if product and len(lines) > details_start:
        details = "\n".join(lines[details_start:]).strip()
        lines[details_start:] = ["", "<details><summary>Other checks and coverage</summary>", "", details, "", "</details>"]
    lines += ["", f"Snapshot · `{scope['head'][:12]}` targeting `{scope['base']}@{scope['base_sha'][:12]}`"]
    return "\n".join(lines)


def _body(existing, review, summary):
    # Preserve the author's surrounding text, including CRLF. A checksum travels
    # with our block so another checkout can also detect manual edits.
    start, end = prcli.START, prcli.END
    marker = "<!-- codecop-content "
    if start in existing:
        prcli._body(existing, "")  # enforce one pair of whole-line markers
        section = existing.partition(start)[2].partition(end)[0].replace("\r\n", "\n")
        content, _, signature = section.removeprefix("\n").rpartition("\n" + marker)
        if signature != _digest(content) + " -->\n":
            raise ValueError("The existing CodeCop section was edited or has no checksum. Move any text to keep "
                             "outside its markers, remove that section and preview again.")
    return prcli._body(existing, review + "\n" + marker + _digest(review) + " -->", summary)


def _team(root, remote):
    # A saved GitHub repository connection has its own approval. A login or a
    # work-history sharing preference alone does not connect PR evidence.
    state = onboarding.state(root)
    if not state.get("team") or state.get("local"):
        return None
    if remote is False:
        raise ValueError("This project shares PR evidence with a team. Enable remote access to publish here.")
    team = onboard_sync.connected(root, None if remote is True else remote)
    requested_repo = getattr(remote, "repo_name", None)
    if not team or (requested_repo and requested_repo.lower() != team["repo"].lower()):
        raise ValueError("The saved team no longer matches this checkout. Check codecop login and project setup.")
    sharing = state.get("sharing") or {}
    if sharing and (sharing.get("paused") or "testing" not in sharing.get("categories", [])
                    or any(sharing.get(k) != team[k] for k in ("server", "org", "project"))):
        raise ValueError("Check the team destination and testing permission with codecop sync before publishing.")
    return team


def _team_preview(root, team, doc, number):
    scope = doc["scope"]
    if scope["local_edits"]:
        return {"destination": prcli._project_url(team), "blocked": "Commit or set aside local edits before sharing evidence."}
    proofs = doc.get("_proof_doc")
    if (not proofs or proofs["change"]["dirty"] or proofs["change"]["commit"] != scope["head"]
            or proofs["change"]["base"] != scope["merge_base"]):
        raise ValueError("Cannot match team evidence to the committed change. Review this branch again.")
    other = [row["state"] for row in doc["checks"] if not row.get("shared")]
    if other:
        attention = other.count("failed") + other.count("issue")
        proofs["_additional_review"] = (f"Additional local checks · {attention} need review · "
                                         f"{other.count('passed')} passed · {other.count('untested')} untested")
    from . import productreview
    reports = productreview.team_reports(doc.get("behaviors", []), proofs.get("behavior"))
    if reports:
        proofs["behavior"] = reports
    proofs["_pr_base_tip"] = scope["base_sha"]
    plan = push.push(None, team["org"], root, proofs, repo=team["repo"], branch=scope["branch"],
                     pr_number=number, dry_run=True)
    named = {f["sha256"]: f["path"] for record in plan["body"]["records"]
             if (f := (record.get("evidence") or {}).get("file")) and f.get("sha256")}
    files = [dict(name=named.get(f["sha256"]) or f["name"], bytes=f["bytes"], sha256=f["sha256"])
             for f in plan["files"]]
    return {"destination": prcli._project_url(team), "counts": plan["sent"],
            "fingerprint": plan["fingerprint"], "files": files}


def _prepare(root, *, base, number, title, summary, remote, controls=None, test_report=None, behavior=None, replay=False):
    from .changereview import committed, local_details, prepare, snapshot

    if len(summary) > 600 or prcli.START in summary or prcli.END in summary:
        raise ValueError("Use up to 600 characters without CodeCop markers for the summary.")
    repo = push.team_remote_name(root)
    existing = ""
    if number is not None:
        if title or base:
            raise ValueError("An update uses the PR's current title and target.")
        pr = get_pr(root, number)
        base, title, existing = pr["base"]["ref"], pr.get("title", ""), pr.get("body") or ""
    team = _team(root, remote)
    # Reject a mismatched PR before sandbox work or a metered investigation.
    ident, scope = snapshot(root, base, committed_only=True, remember=False)
    branch, head, target = scope["branch"], scope["head"], scope["base"]
    if number is not None and (pr["base"]["sha"] != scope["base_sha"] or base != target
                               or pr["head"]["sha"] != head or pr["head"]["ref"] != branch):
        raise ValueError("The PR target or head differs from this checkout. Fetch origin and preview again.")
    subject = change.git(root, "log", "-1", "--format=%s", head).strip()
    if number is None:
        title = title or subject
    if head == scope["merge_base"] or target == branch or not scope["files"]:
        raise ValueError("No committed changes for this PR. Commit your edits on a feature branch or choose another --base.")
    if test_report is not None:
        from .reviewplan import validate_report
        if scope["local_edits"]:
            raise ValueError("Only report separate tests from a clean review of this exact commit.")
        counts_report = validate_report(test_report, ident)
    interpretations = None
    if behavior is not None:
        if (not isinstance(behavior, dict) or set(behavior) != {"review_id", "changes"}
                or behavior["review_id"] != ident or scope["local_edits"] or not behavior["changes"]):
            raise ValueError("Use the current clean review_id for behavior changes.")
        interpretations = behavior["changes"]
    # Publishing replays evidence only. It must never start a new investigation.
    doc = (committed(root, base=base, include_proofs=True) if replay
           else prepare(root, base, expected=scope, interpretations=interpretations))
    if doc["scope"] != scope:
        raise ValueError("The checkout changed. Preview again.")
    proof = doc["_proof_doc"]
    if test_report is not None:
        proof["_reported_tests"] = counts_report
    before, _, tail = existing.partition(prcli.START)
    proof["_pr_summary"] = "\n".join((before, tail.partition(prcli.END)[2], summary)).strip()
    if controls is not None:
        from .archmap.control_review import annotate
        annotate(root, proof, controls)
    sync = _team_preview(root, team, doc, number) if team else None
    if team:
        if sync.get("blocked"):
            review = "### CodeCop review\n\n" + sync["blocked"]
        else:
            review = prcli._team_review(doc["_proof_doc"], doc["_proof_counts"], sync["destination"], sync="pending")
        section = review
    else:
        from . import productreview
        product = productreview.render(doc["behaviors"], scope, repo, proof["_pr_summary"])
        proof["_behavior_table"] = bool(product)
        review = _review(doc, repo, [] if product else _differences(root, scope), product=product)
        extra = local_details(root, doc, repo)
        if extra:
            review += "\n\n" + extra
        # The hosted publisher can keep these observations only on this exact comparison.
        header, _, details = review.partition("\n\n")
        local = f"<!-- codecop:local:{scope['base_sha']}:{head} -->\n{details}\n<!-- codecop:local:end -->"
        section = header + "\n\n" + local
    body = _body(existing, section, summary)
    destination = f"github.com/{repo}" if repo else "No GitHub origin"
    if number:
        destination += f"/pull/{number}"
    lines = [f"Private preview · {destination}", f"{target} ← {branch} at {head[:12]}"]
    if sync:
        lines.append("Team evidence · " + sync["destination"])
        if sync.get("blocked"):
            lines.append("Publication blocked. " + sync["blocked"])
        else:
            counts = sync["counts"]
            lines += [f"Approve sharing {counts['items']} checks, {counts['records']} records and "
                      f"{counts['expected_notes']} expectations with this team before publishing.",
                      "Includes source references, answers and available behavior and logic reports.",
                      "GitHub gets the compact summary. Sync replaces the pending line with a link or a warning."]
            if proof.get("behavior"):
                lines.append(f"Behavior reports for the team · {len(proof['behavior'])}")
                for note in proof["behavior"]:
                    lines.append("  " + " · ".join(filter(None, (note.get("element"), note.get("rule"),
                                 note.get("before"), note.get("after"), note.get("unresolved")))))
            if sync["files"]:
                lines.append("Review these recordings or logs before sharing with the team:")
                lines.extend(f"  {f['name']} ({f['bytes']} bytes)" for f in sync["files"])
    else:
        lines.append("Only the PR text will be published. No push, attachments or team upload.")
    verification = doc["verification"]
    lines.extend(verification.get("gaps", []))
    if any(b["source"] == "candidate" and b["after_at"] for b in verification.get("behaviors", [])):
        lines.append("Investigate unresolved product decisions in verification.behaviors before sharing. "
                     f"Use behavior with this review ID · {ident}")
    if verification["tasks"]:
        lines.append(f"{len(verification['tasks'])} review items to investigate or explain before handoff.")
    if proof.get("_control_gap"):
        lines.append(proof["_control_gap"])
    lines.append(f"Latest commit · {subject}")
    paths = scope.get("local_files", [])
    if scope["local_edits"]:
        count = scope["local_edits"]
        lines.append(f"Local edits excluded · {count} file{'s' if count != 1 else ''}. "
                     "Results for uncommitted edits do not apply.")
        def names(files):
            return ", ".join(sorted(files)[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")

        overlap = set(paths).intersection(scope["files"])
        if overlap:
            lines.append("Newer edits in the PR's files · " + names(overlap))
        others = sorted(set(paths) - overlap)
        if others:
            lines.append("Other excluded edits · " + names(others))
    if not number and repo and not (sync or {}).get("blocked"):
        lines.append("Push the branch yourself if GitHub does not have this commit.")
    # Render just the visible Markdown in the terminal. The JSON body includes
    # our hidden markers and the checksum exactly as they will reach GitHub.
    before, _, rest = body.partition(prcli.START)
    after = rest.partition(prcli.END)[2]
    lines += ["", title, "", before + review + after]
    return dict(configuration=proof.get("_controls", []), verification=verification,
                repo=repo, number=number, branch=branch, head=head, base=target, base_sha=scope["base_sha"], sync=sync,
                title=title, body=body, excluded_paths=paths, excluded=scope["local_edits"], text="\n".join(lines),
                review_id=doc["review_id"], previous=_digest(existing)), (team, doc)


def preview(root: Path, *, base="", number=None, title="", summary="", remote=True, controls=None, test_report=None, behavior=None) -> dict:
    root = prprefs.checkout(root)
    args = dict(base=base, number=number, title=title.strip(), summary=summary.strip(), controls=controls, test_report=test_report, behavior=behavior)
    result, _ = _prepare(root, remote=remote, **args)
    # Keep only inputs and fingerprints locally, never a copy of the remote description.
    saved = dict(args=args, fingerprint=_digest(result))
    key = _digest(saved)[:24]
    _save(statedir.repo_dir(root) / "pr-previews" / key, saved)
    return dict(result, preview_id=key)


def _check_remote(repo, branch, sha, *, target=False):
    message = ("The target moved. Fetch origin and preview again." if target else
               "The branch must be on GitHub at the reviewed commit. Check origin and push the branch yourself.")
    try:
        remote = _call(repo, "GET", "/branches/" + quote(branch, safe=""))
    except ValueError as exc:
        if "404" in str(exc):
            raise ValueError(message) from exc
        raise
    if remote["commit"]["sha"] != sha:
        raise ValueError(message)


def publish(root: Path, *, preview_id, draft=False, update=False, remote=True) -> dict:
    root = prprefs.checkout(root)
    if not isinstance(preview_id, str) or not re.fullmatch("[a-f0-9]{24}", preview_id):
        raise ValueError("Supply the ID from a private PR preview.")
    path = statedir.repo_dir(root) / "pr-previews" / preview_id
    if not path.is_file():
        raise ValueError("No matching preview here. Preview this checkout first.")
    saved = json.loads(path.read_text())
    if _digest(saved)[:24] != preview_id:
        raise ValueError("The saved preview changed. Preview again.")
    args = saved["args"]
    if (args["number"] is not None) != update or (draft and update):
        raise ValueError("Use the matching create or update action. Only new PRs support draft mode.")
    receipt = path.with_suffix(".published")
    if receipt.exists():
        return json.loads(receipt.read_text())
    # Re-resolve the current choice. Replaying an explicit --base from an old
    # preview would silently undo a later change to the branch target.
    result, (team, doc) = _prepare(root, remote=remote, replay=True, **{**args, "base": ""})
    if _digest(result) != saved["fingerprint"]:
        raise ValueError("The change, review, destination or PR text changed. Inspect a fresh preview before publishing.")
    repo, branch, base = result["repo"], result["branch"], result["base"]
    if not repo or not branch or branch == base or branch.startswith("codecop-evidence/"):
        raise ValueError("Use a feature branch and a github.com origin.")
    body = result["body"]
    if team and result["sync"].get("blocked"):
        raise ValueError(result["sync"]["blocked"])
    warnings = []

    def current(expected):
        pr = get_pr(root, number)
        if (push.team_remote_name(root) != repo or pr.get("title", result["title"]) != result["title"]
                or pr["head"]["ref"] != branch or pr["base"]["sha"] != result["base_sha"] or pr["base"]["ref"] != base
                or pr["head"]["sha"] != result["head"] or _digest(pr.get("body") or "") != expected):
            raise ValueError("The PR changed during review. Preview again.")
        return pr.get("body") or ""

    if update:
        number = result["number"]
        if current(result["previous"]) != body and not team:
            _call(repo, "PATCH", f"/pulls/{number}", {"body": body})
    else:
        _check_remote(repo, base, result["base_sha"], target=True)
        _check_remote(repo, branch, result["head"])
        number = _call(repo, "POST", "/pulls", dict(title=result["title"], body=body, base=base,
                                                    head=branch, draft=draft))["number"]
    if team:
        # A create needs the issued PR number. An update leaves the original
        # body in place until sync is complete. Re-read before the final PATCH.
        expected = result["previous"] if update else _digest(body)
        try:
            if not update:
                current(expected)
            if team != _team(root, remote):
                raise ValueError("The team changed after preview.")
            section = prcli._connected(root, team, doc["_proof_doc"], branch, number, doc["_proof_counts"],
                                       warnings, approved=result["sync"]["fingerprint"])
            final = _body(body, section, "")
            if current(expected) != final:
                _call(repo, "PATCH", f"/pulls/{number}", {"body": final})
        except (OSError, ValueError, change.ChangeError):
            if update:
                raise
            warnings.append(f"PR opened but the evidence link could not be confirmed. Check GitHub and run codecop pr update {number}.")
    url = f"https://github.com/{repo}/pull/{number}"
    action = "Updated" if update else "Opened"
    info = dict(number=number, repo=repo, head=result["head"], url=url, created=not update,
                text=f"{action} PR #{number} · {url}")
    if warnings:
        info["warnings"] = warnings
        info["text"] += "\n" + "\n".join(warnings)
        if update:
            return info
    try:
        _save(receipt, info)
    except OSError:
        warning = "Could not save a local receipt. Check the PR before retrying."
        info.setdefault("warnings", []).append(warning)
        info["text"] += "\n" + warning
    return info
