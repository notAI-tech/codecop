"""Local review shared by the CLI, MCP and committed PR previews."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

from . import __version__, statedir
from .proofs.change import ChangeError, git, sha_of


class ChangedDuringReview(ValueError):
    """Retry on the next settled edit in watch mode."""


def checkout(path: Path) -> Path:
    root = git(path, "rev-parse", "--show-toplevel", ok=True).strip()
    if not root:
        raise ValueError("Open a Git checkout to review a change. Run codecop --help for other commands.")
    return Path(root).resolve()


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp)
    os.replace(tmp.name, path)


def _dir(root):
    return statedir.repo_dir(root) / "reviews"


def _target(root, branch, base, head, remember):
    remembered = _dir(root) / f"target-{_digest(branch or head)}.json"
    name = base or _read(remembered).get("base")
    if not name:
        name = git(root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", ok=True).strip()
    if not name:
        names = [b for b in ("main", "master") if sha_of(root, "origin/" + b) or sha_of(root, b)]
        name = names[0] if len(names) == 1 else ""
    if not name:
        return "", head, head
    name = name.removeprefix("origin/")
    try:
        git(root, "check-ref-format", "refs/heads/" + name)
    except ChangeError:
        raise ValueError("Choose a branch name with --base.") from None
    if name.startswith("-"):
        raise ValueError("Choose a branch name with --base.")
    target = sha_of(root, "refs/remotes/origin/" + name) or sha_of(root, "refs/heads/" + name)
    if not target:
        raise ValueError(f"Cannot find {name}. Fetch the target or choose another branch with --base.")
    merge = git(root, "merge-base", target, head, ok=True).strip()
    if not merge:
        raise ValueError(f"No common history with {name}. Fetch the branch history and retry.")
    if remember and base and branch and _read(remembered).get("base") != name:
        _save(remembered, {"base": name})
    return name, target, merge


def _local_file(root, rel):
    path = root / rel
    if path.parent.resolve() != path.parent:
        return "linked directory"
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            return ["link", os.readlink(path)]
        if stat.S_ISREG(mode):
            with path.open("rb") as stream:
                return [mode, hashlib.file_digest(stream, "sha256").hexdigest()]
        return "special"
    except FileNotFoundError:
        return "deleted"


def snapshot(root: Path, base="", *, committed_only=False, remember=True):
    head = sha_of(root, "HEAD")
    if not head:
        raise ValueError("Make the first commit to give this checkout a starting point for review.")
    branch = git(root, "branch", "--show-current").strip()
    name, target, merge = _target(root, branch, base, head, remember)
    if not name and committed_only:
        raise ValueError("Choose a target branch with --base before previewing a PR.")
    status = git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                 "--ignore-submodules=none").split("\0")
    local = {s[3:]: s[:2] for s in status if s}
    diff = git(root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", merge,
               *([head] if committed_only else []), "--")
    files = set(filter(None, diff.split("\0")))
    edits = {}
    if not committed_only:
        files.update(k for k, v in local.items() if v == "??")
        edits = {p: (v, _local_file(root, p)) for p, v in local.items()}
    scope = dict(base=name, base_sha=target, merge_base=merge, head=head, branch=branch,
                 files=sorted(files))
    ident = "r_" + _digest([6, __version__, str(root), scope, edits])
    scope.update(local_edits=len(local), local_files=sorted(local), committed=committed_only)
    return ident, scope


def _header(s):
    target = s["base"] or "local edits only · choose a target with --base"
    count = len(s["files"])
    line = f"{s['branch'] or 'Detached HEAD'} @ {s['head'][:8]} → {target} · {count} changed file{'s' if count != 1 else ''}"
    if s["local_edits"]:
        edits = s["local_edits"]
        line += f" · {edits} local edit{'s' if edits != 1 else ''} " + ("excluded" if s["committed"] else "included")
    return line


def context(root: Path, *, goal="", paths=None, base="", remote=True):
    from . import changecontext
    return changecontext.context(root, goal=goal, paths=paths, base=base, remote=remote)


def _result(ident, scope, rows, previous, *, cached=False, status=False):
    problems = [r for r in rows if r["state"] in ("failed", "issue")]
    gaps = [r["title"] for r in rows if r["state"] == "untested"]
    prior = {r["id"]: r for r in previous}
    changed = [r["id"] for r in rows if r != prior.pop(r["id"], None)] + list(prior)
    runnable = [r for r in rows if r.get("runnable") and r["state"] == "untested"]
    if scope["committed"] and scope["local_edits"]:
        runnable = []
    lines = [("Last review · " if status else "Cached review · " if cached else "") + _header(scope)]
    groups = {}
    collapse_tests = sum(bool(r.get("selector")) for r in runnable) > 3
    for row in problems + [r for r in rows if r["state"] not in ("failed", "issue")]:
        title = "Changed tests" if collapse_tests and row.get("selector") and row["state"] == "untested" else row["title"]
        groups.setdefault((row["state"], title, row["detail"]), []).append(row)
    for (state, title, detail), matches in list(groups.items())[:8]:
        label = {"failed": "Failed", "issue": "Review", "untested": "Untested", "passed": "Passed", "recorded": "Recorded", "inspected": "Inspected", "question": "Question"}[state]
        if matches[0].get("partial"):
            label = "Partly checked"
        locations = [r["path"] + (f":{r['line']}" if r.get("line") else "") for r in matches if r.get("path")]
        at = ", ".join(locations[:2]) + (f" and {len(locations)-2} more" if len(locations) > 2 else "")
        lines.append(("" if title.lower().endswith("untested") else label + " · ") + title + (f" · {at}" if at else ""))
        if detail:
            lines.append("  " + detail)
    if len(groups) > 8:
        lines.append(f"{len(groups)-8} more results · see --json for details.")
    if not rows:
        lines.append("No changes to review." if not scope["files"] else "No applicable checks. No tests ran.")
    action = {}
    if status:
        pass
    elif runnable:
        lines.append("Some checks could not finish. Resolve the reported gaps before retrying.")
    elif problems:
        lines.append("Review the flagged change, then run codecop review again.")
        action = {"tool": "review", "after": "Check the flagged change"}
    elif scope["local_edits"] and scope["committed"]:
        lines.append("Review a clean checkout of this commit to run its isolated checks.")
    elif scope["local_edits"] and not scope["committed"]:
        lines.append("Commit the edits you want in the PR, then preview with codecop pr.")
    elif scope["files"]:
        lines.append("Preview the committed change with codecop pr.")
        action = {"tool": "preview_pr", "arguments": {}}
    return dict(review_id=ident, scope=scope, checks=rows, open=problems, changed=changed,
                untested=gaps, next=action, cached=cached, text="\n".join(lines))


@contextmanager
def _source_tree(root, scope):
    if not (scope["committed"] and scope["local_edits"]):
        yield root
        return
    # Existing proof readers expect the reviewed commit on disk. Isolate local
    # edits and allow the store to revalidate only matching committed records.
    from .proofs import store
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp).resolve()
        git(root, "clone", "--shared", "--no-checkout", "--template=", "--", str(root), tmp)
        git(tree, "checkout", "--detach", scope["head"])
        try:
            destination = statedir.repo_dir(tree) / "prove"
            destination.mkdir(parents=True, exist_ok=True)
            with (destination / "records.jsonl").open("w") as output:
                for record in store.load(root):
                    at = record.get("at") or {}
                    if at.get("dirty") is False and at.get("commit") == scope["head"] and at.get("base") == scope["merge_base"]:
                        output.write(json.dumps(record) + "\n")
            yield tree
        finally:
            shutil.rmtree(statedir.repo_dir(tree), ignore_errors=True)


def committed(root: Path, *, base="", include_proofs=False):
    return _review(checkout(root), base, "inspect", committed_only=True, include_proofs=include_proofs)


def prepare(root, base, *, expected, interpretations=None):
    """Ensure a managed review exists before producing the private committed preview."""
    return _review(checkout(root), base, "prepare", committed_only=True, include_proofs=True, expected=expected, interpretations=interpretations)


def local_details(root, doc, repo):
    """Use the same evidence and deterministic architecture renderers as managed PRs."""
    from .proofs import review
    section = review.render(doc["_proof_doc"], repo=repo)
    return "" if section == "No checks recorded for this revision." else section


def review(root: Path, *, base="", pr=None, setup=None):
    root = checkout(root)
    if pr is not None:
        if base:
            raise ValueError("PR review uses the target on GitHub. Omit base.")
        from . import prpreview
        info = prpreview.get_pr(root, pr)
        base = info["base"]["ref"]
        _, scope = snapshot(root, base, committed_only=True)
        if scope["base_sha"] != info["base"]["sha"] or scope["head"] != info["head"]["sha"]:
            raise ValueError("Fetch the PR target and check out its current head before reviewing.")
    data = _review(root, base, "auto", committed_only=pr is not None, setup=setup,
                   expected=scope if pr is not None else None)
    if pr is not None:
        data["scope"]["pr"] = pr
        action = data["next"]
        if action:
            key = "number" if action["tool"] == "preview_pr" else "pr"
            action.setdefault("arguments", {})[key] = pr
        data["text"] = (f"PR #{pr} · " + data["text"].replace("codecop review", f"codecop review --pr {pr}")
                        .replace("codecop pr.", f"codecop pr --number {pr}."))
    return data


@contextmanager
def _lock(folder):
    # Terminal watch and MCP can review the same version concurrently. Never let an
    # older inspection replace an execution result. The OS releases on interruption.
    import fcntl
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "review.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _review(root, base, mode, *, committed_only=False, expected=None, include_proofs=False,
            interpretations=None, setup=None):
    ident, scope = snapshot(root, base, committed_only=committed_only, remember=mode != "status")
    if expected and scope != expected:
        raise ValueError("The checkout changed while reading the PR. Review it again.")
    folder = _dir(root)
    path = folder / f"{ident}.json"
    latest = folder / ("committed.json" if committed_only else "latest.json")
    if mode != "status":
        from .engines.base import LOCAL_IMAGES_ONLY
        with _lock(folder):
            token = LOCAL_IMAGES_ONLY.set(True)
            try:
                return _check(root, base, ident, scope, path, latest, include_proofs, mode, interpretations, setup)
            finally:
                LOCAL_IMAGES_ONLY.reset(token)
    saved = _read(path)
    if not saved:
        stale = latest.exists()
        message = "The last review is out of date." if stale else "Ready for your first review."
        return dict(scope=scope, stale=stale, text=_header(scope) + "\n" + message + " Run codecop review.")
    result = _result(ident, scope, saved["checks"], saved["checks"], cached=True, status=True)
    result["behaviors"] = saved.get("behaviors", [])
    return result


def _check(root, base, ident, scope, path, latest, include_proofs, mode, interpretations, setup):
    from . import behaviorchecks, productreview, reviewchecks, reviewplan
    from .archmap import change
    from .proofs import github, localreview
    previous = _read(latest)
    saved = _read(path)
    merge = scope["merge_base"]
    counts = None
    # An inspection (watch or publish) must never count as a managed review.
    # Reuse a completed attempt on preview, including explicit coverage gaps.
    isolated_copy = scope["committed"] and scope["local_edits"]
    automatic = (mode == "auto" or (mode == "prepare" and not saved.get("attempted"))) and not isolated_copy
    retries = {}
    if setup is not None:
        if not automatic or not saved.get("attempted"):
            raise ValueError("Review the current checkout before proposing a test setup.")
        retries = reviewplan.retry_plans(root, ident, saved["extra"], setup)
    if snapshot(root, base, committed_only=scope["committed"], remember=False) != (ident, scope):
        raise ChangedDuringReview("The checkout changed while waiting to review. Retry.")
    investigation = saved.get("investigation", {})
    behaviors = saved.get("behaviors", [])
    product_gaps = saved.get("product_gaps", [])
    discovery = ((automatic and not saved.get("attempted"))
                 or (include_proofs and mode == "prepare" and "behaviors" not in saved))
    analyzed = False
    with _source_tree(root, scope) as tree:
        # Always refresh stored evidence. A developer can record a proof without
        # changing any source file. Only supplemental isolated runs are cached here.
        if include_proofs:
            doc, counts, _, _ = github.collect(tree, merge, False, attachments=False, inspection=True, managed=automatic)
        else:
            doc, _, _, _ = localreview.collect(tree, merge, auto=automatic)
        if doc["change"]["commit"] != scope["head"] or doc["change"]["base"] != merge:
            raise ChangedDuringReview("The checkout changed during review. Run codecop review again.")
        extra = saved.get("extra")
        if extra is None:
            extra = reviewchecks.inspect(tree, base=merge, files=scope["files"]) if scope["files"] else []
        if discovery:
            try:
                behaviors, product_gaps = productreview.discover(tree, scope, doc)
                analyzed = True
            except (OSError, ChangeError, change.ChangeError, ValueError, RecursionError):
                behaviors, product_gaps = [], ["Product analysis incomplete. Review the changed decisions directly."]
        if interpretations is not None:
            if isolated_copy or not saved.get("attempted"):
                raise ValueError("Review this clean commit before interpreting behavior.")
            behaviors = productreview.interpret(tree, scope, behaviors, interpretations)
            # A fresh citation can identify an unchanged regression test outside the
            # matching module. Run only newly discovered selectors on this preview.
            known = {r["id"] for r in extra}
            behaviorchecks.select(tree, behaviors, extra)
            with reviewchecks.session():
                for check in extra:
                    if check["id"] not in known:
                        check.update(reviewchecks.run(root, base=merge, check=check))
                behaviorchecks.compare(tree, merge, behaviors, extra)
        if automatic:
            with reviewchecks.session():
                if behaviors:
                    behaviorchecks.select(tree, behaviors, extra)
                for check in extra:
                    if retries:
                        if check["id"] in retries:
                            reviewplan.retry(root, merge, check, retries[check["id"]])
                    elif check.get("runnable") and check["state"] == "untested":
                        check.update(reviewchecks.run(root, base=merge, check=check))
                # Investigate after eligible runs, so the same ledger covers product
                # decisions, outstanding setup failures and independent verification.
                pending = reviewchecks.combine(doc, extra)
                if not retries:
                    investigation = reviewplan.investigate(tree, scope, pending, saved.get("investigation"), behaviors)
                    reviewplan.apply_setups(root, merge, extra, investigation)
                else:
                    investigation = dict(investigation)
                investigation["setup"] = reviewplan.remaining_setups(extra)
                if not scope["local_edits"] and investigation.get("proposals") and investigation != saved.get("investigation"):
                    behaviors = productreview.from_investigation(tree, scope, behaviors, investigation)
                known = {r["id"] for r in extra}
                related = [dict(r) for r in investigation.get("related", []) if r["id"] not in known]
                if related:
                    extra.extend(related)
                    if behaviors:
                        behaviorchecks.select(tree, behaviors, extra)
                    for check in related:
                        check.update(reviewchecks.run(root, base=merge, check=check))
                if behaviors:
                    behaviorchecks.compare(tree, merge, behaviors, extra)
                for check in extra:
                    check.pop("_setup", None)
        if behaviors:
            behaviors = behaviorchecks.evidence(behaviors, extra)
        rows = reviewchecks.combine(doc, extra)
    if snapshot(root, base, committed_only=scope["committed"], remember=False) != (ident, scope):
        raise ChangedDuringReview("The checkout changed during review. Run codecop review again.")
    gaps = doc.get("local_gaps", []) if automatic else saved.get("gaps", [])
    if isolated_copy and not saved.get("attempted"):
        gaps = ["Local edits excluded. Isolated checks for the committed revision have not run."]
    if not scope["local_edits"] and (analyzed or interpretations is not None or (automatic and behaviors)):
        try:
            productreview.remember(root, scope, behaviors)
        except (OSError, ChangeError, change.ChangeError, ValueError, RecursionError):
            product_gaps = list(dict.fromkeys([*product_gaps, "Could not save product history."]))
    doc["local_gaps"] = gaps
    current = {"checks": rows, "extra": extra, "attempted": automatic or saved.get("attempted", False),
               "investigation": investigation, "gaps": gaps if not isolated_copy else saved.get("gaps", [])}
    if discovery or "behaviors" in saved or automatic:
        current.update(behaviors=behaviors, product_gaps=product_gaps)
    if saved != current:
        _save(path, current)
    if previous.get("id") != ident or previous.get("checks") != rows:
        _save(latest, {"id": ident, "checks": rows})
    result = _result(ident, scope, rows, previous.get("checks", []), cached=saved == current)
    result.update(coverage=doc["coverage"], gaps=doc.get("local_gaps", []),
                  suggestions=doc.get("review_suggestions", []))
    if result["gaps"]:
        result["text"] += "\n" + "\n".join(result["gaps"])
    if mode in ("auto", "prepare") or include_proofs:
        result["behaviors"] = behaviors
        reviewplan.describe(result, investigation)
        result["verification"]["behaviors"] = behaviors
        result["verification"].setdefault("gaps", []).extend(product_gaps)
        brief = productreview.summary(behaviors)
        if product_gaps or brief:
            result["text"] += "\n" + "\n".join(product_gaps + brief[:8])
    if include_proofs:
        result.update(_proof_doc=doc, _proof_counts=counts)
    return result
