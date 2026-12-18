"""Free local readers and isolated tests and comparisons for change reviews.

Test dependencies use isolated package installers. No agent or upload. Only title and evidence
are suitable for publication. A different output is a question about intent.
"""
from __future__ import annotations

import ast
import json
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import changequestions as comparisons
from .proofs import DEFAULTS, change, items, localreview, outcomes, rules

_SESSIONS = ContextVar("review_executors", default=None)


@contextmanager
def session():
    """Share the execution limits across an entire review, including selective reruns."""
    with ExitStack() as cleanup:
        token = _SESSIONS.set(({}, cleanup))
        try:
            yield
        finally:
            _SESSIONS.reset(token)


def _source(root, path):
    file = root / path
    try:
        return (bool(path) and not Path(path).is_absolute() and ".." not in Path(path).parts
                and file.resolve() == file and file.is_file())
    except (OSError, RuntimeError):
        return False


def _before(root, base, path):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
        return None
    return change.base_text(root, {"base": base}, {"path": path})


def _row(path, line, kind, title, detail, *, state="untested", **extra):
    return {"id": items.sha(path, kind)[:16], "path": path, "line": line, "title": title,
            "state": state, "detail": detail, "runnable": False, **extra}


def _test_bodies(tree):
    for owner in [tree, *(n for n in tree.body if isinstance(n, ast.ClassDef))]:
        prefix = owner.name + "::" if owner is not tree else ""
        runner = "unittest" if prefix and any(ast.unparse(b).endswith("TestCase") for b in owner.bases) else "pytest"
        for fn in owner.body:
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test"):
                yield prefix + fn.name, runner, fn


def _functions(path, before, source):
    try:
        tree = ast.parse(source)
    except (RecursionError, ValueError):
        return [_row(path, 1, "parse", "Python file could not be inspected", "Check this file with the project interpreter.")]
    except SyntaxError as error:
        return [_row(path, error.lineno or 1, "parse", "Python parser rejected the file",
                     f"Local Python parser: {error.msg}. Check the project's Python version.", state="issue")]
    if items.is_test(path):
        # Compare functions by selector, so removing an assertion also counts.
        try:
            previous = {key: (runner, ast.dump(fn)) for key, runner, fn in _test_bodies(ast.parse(before or ""))}
        except (SyntaxError, RecursionError, ValueError):
            previous = {}
        fingerprint = items.sha(source)
        cases = []
        counts = {}
        for selector, runner, fn in _test_bodies(tree):
            counts[selector] = counts.get(selector, 0) + 1
            if previous.get(selector) == (runner, ast.dump(fn)):
                continue
            body = fn.body[1:] if ast.get_docstring(fn) else fn.body
            cases.append(_row(path, (body or fn.body)[0].lineno, "test:" + selector, "Test " + selector,
                              f"Run this {runner} test with local Python sources in an offline container.",
                              runnable=True, selector=selector, runner=runner, fingerprint=fingerprint))
        return [c for c in cases if counts[c["selector"]] == 1]
    fingerprint = items.sha(before, source)
    return [_row(path, fn["line"], "function:" + fn["name"], "Compare " + fn["name"],
                 "Compare the previous and current Python function on generated inputs in isolation.",
                 runnable=True, function=fn["name"], fingerprint=fingerprint)
            for fn in comparisons.changed_functions(before, source) if not fn["why"]]


def inspect(root: Path, *, base: str, files: list[str]) -> list[dict]:
    """Select project tests and Python function comparisons without running repository code."""
    root = root.resolve()
    checks = []
    for path in files:
        if not path.endswith(".py") or not _source(root, path):
            continue
        cls, _ = items.classify(root, {"path": path}, DEFAULTS)
        if cls not in ("source", "tests"):
            continue
        try:
            source = (root / path).read_text(errors="replace")
            before = _before(root, base, path)
            if source != before:
                checks.extend(_functions(path, before, source))
        except (OSError, RecursionError):
            checks.append(_row(path, 1, "unavailable", "File not reviewed", "File unavailable. Retry the review."))
    from . import reviewnative
    return checks + reviewnative.inspect(root, files)


def _shared(item, limits):
    """Present existing verdicts without elevating a claim, exception or code read to a test."""
    from .prooflist import row
    proof = row(item)
    categories = {outcomes._category(p) for p in rules.judged(item)}
    states = localreview.runnable(item)
    kind = item["kind"]
    if "failed" in categories:
        state = "failed"
    elif rules.standing(item) == "confirmed" or categories & {"reported_problem", "trade_off"}:
        state = "issue"
    elif states or categories & {"missing", "not_checked", "stale", "blocked"}:
        state = "untested"
    elif categories == {"ran"}:
        state = "passed"
    elif categories and categories <= {"ran", "inspected"}:
        state = "inspected"
    else:
        state = "recorded"
    title = {"query": "Database query", "model_call": "Model call", "screen": "Screen",
             "loop": "Loop", "code": "Code change", "check": proof.get("check") or "Review question"}.get(kind, kind.title())
    detail = item["what"]
    if len(detail) > 130:
        detail = detail[:126].rsplit(" ", 1)[0] + "…"
    if proof["words"] != rules.NO_PROOF:
        detail += " · " + proof["words"]
    if kind == "query":
        for p in rules.judged(item):
            if p.get("result") and outcomes._category(p) in ("ran", "failed"):
                result = " ".join(str(p["result"]).split())
                points = (proof.get("timings") or {}).get("sizes") or []
                if p["state"] == items.FIGURES and points and outcomes._category(p) == "ran":
                    largest = max(points, key=lambda point: point["size"])
                    result = f"Measured {len(points)} sizes up to {largest['size']:,.0f}"
                    if largest.get("p50_ms") is not None:
                        result += f" · median {largest['p50_ms']:.3g} ms at the largest size"
                detail += "\n  " + (result[:237].rsplit(" ", 1)[0] + "…" if len(result) > 240 else result)
    if "limit" in proof:
        proof["limit"] = proof["limit"].split(" First prove ")[0]
    partial = state == "untested" and bool(categories & {"ran", "inspected"})
    if partial:
        done = [outcomes._STATES.get(p["state"], p["state"]) for p in rules.judged(item)
                if outcomes._category(p) in ("ran", "inspected")]
        detail += " · Checked " + ", ".join(done)
    if states and limits.get("runs", 1) <= 0:
        detail += " · Local verification disabled"
        states = []
    elif items.FIGURES in states and limits.get("sizes", 1) <= 0:
        detail += " · Load testing disabled"
        states.remove(items.FIGURES)
    if states:
        detail += " · Check " + ", ".join(outcomes._STATES.get(s, s) for s in states)
    if kind == "check" and state == "untested":
        state = "question"
    proof.pop("answer_with", None)  # Only the extended catalog exposes prove.
    return dict(id=item["id"], path=item.get("file", ""), line=item.get("line", 0), kind=kind,
                shared=True, partial=partial, title=title, detail=detail, state=state, runnable=bool(states),
                states=states, fingerprint=item.get("fingerprint"), proof=proof)


def combine(doc, extra):
    rows = []
    covered = {r["path"] for r in extra}
    for item in doc["items"]:
        # The catch-all "other code" placeholders have no evidence of their own.
        if item["kind"] == "code" and not rules.asks(item) and all(
                p["status"] in ("missing", "not_checked") for p in item["proof"]):
            continue
        rows.append(_shared(item, doc.get("local_limits", {})))
        if item["kind"] != "check":
            covered.add(item["file"])
    # Keep probe inventories in the local execution cache. The review exposes
    # their observations per behavior, without copying every site into every test.
    internal = {"sites", "hits", "direct", "counterchecks", "assertions", "_setup", "_setup_attempt",
                "members", "member", "dev", "manifest"}
    rows.extend({key: value for key, value in r.items() if key not in internal} for r in extra)
    for file in doc["change"]["files"]:
        path, cls = file["path"], file["class"]
        if path in covered or cls not in ("source", "ui", "sql", "tests", "skip", "deleted"):
            continue
        title = {"ui": "Screen behavior untested", "sql": "Query behavior untested", "skip": "File not reviewed",
                 "deleted": "Removed file", "tests": "Changed tests have not run"}.get(cls, "Runtime behavior untested")
        rows.append(_row(path, 1, "gap", title, file.get("why") or "Run the relevant project tests."))
    return rows


def _executor(root):
    from .exec import Exec
    pool, cleanup = _SESSIONS.get() or (None, None)
    if pool is not None and root in pool:
        return pool[root]
    ex = Exec(root, None)
    ex.st = {**ex.st, "install": False}
    ex._review_files = {}
    ex._review_profiles = {}
    ex._review_missing = set()
    ex._native_images = {}
    if pool is not None:
        ex._review_cleanup = cleanup
        pool[root] = ex
    return ex


def _test_package(root, path):
    from . import generalpackage, workspaces
    base = (root / path).parent
    while base != root:
        if any(generalpackage._regular(base / marker) for marker in generalpackage._MARKERS["python"]):
            return workspaces.base(root, base, "python")
        base = base.parent
    return root


def _sources(ex, root, base):
    from . import workspaces
    from .generalpackage import _safe
    if base in ex._review_files:
        return ex._review_files[base]
    files = {}
    remaining = int(ex.st["max_input_mb"]) << 20
    names = change.git(root, "--literal-pathspecs", "ls-files", "--cached", "--others", "--exclude-standard",
                       "-z", "--", base.relative_to(root).as_posix())
    for rel in names.split("\0"):
        if not rel.endswith(".py") or not all(_safe(part) for part in Path(rel).parts) or not _source(root, rel):
            continue
        file = root / rel
        remaining -= file.stat().st_size
        if remaining < 0:
            return None
        files["repo/" + rel] = file.read_bytes()
    # Only include explicitly referenced tracked resources. A missing packaged
    # rule can silently change results. Shared schemas can block test collection.
    members = [base / rel for rel in workspaces.members(base, "python")]
    resources = set()
    lookup = re.compile(rb"""resources\.files\(["']([a-zA-Z_]\w*(?:\.\w+)*)["']\)\.joinpath\(["']([\w-]+\.toml)["']\)""")
    schema = re.compile(rb"""Path\(__file__\)\.resolve\(\)\.parents\[(\d{1,2})\]\s*/\s*["']schemas["']\s*/\s*["']([\w-]+\.schema\.json)["']""")
    for name, data in files.items():
        path = Path(name).relative_to("repo")
        for index, filename in schema.findall(data):
            if int(index) < len(path.parents):
                resources.add((path.parents[int(index)] / "schemas" / filename.decode()).as_posix())
        for module, filename in lookup.findall(data):
            package = module.decode().replace(".", "/")
            for folder in [base, *members]:
                for prefix in (folder, folder / "src"):
                    resources.add((prefix / package / filename.decode()).relative_to(root).as_posix())
    if resources:
        tracked = change.git(root, "ls-files", "--cached", "-z", "--", "*.toml", "*.schema.json")
        for rel in tracked.split("\0"):
            if rel not in resources or not all(_safe(part) for part in Path(rel).parts) or not _source(root, rel):
                continue
            file = root / rel
            remaining -= file.stat().st_size
            if remaining < 0:
                return None
            files["repo/" + rel] = file.read_bytes()
    if base != root:
        members.append(base)
    if members:
        files["repo/codecop-members.json"] = json.dumps([m.relative_to(root).as_posix() for m in members])
    ex._review_files[base] = files
    return files


def _test(ex, root, check):
    from . import reviewprofile
    path = check["path"]
    base = _test_package(root, path)
    files = _sources(ex, root, base)
    if files is None:
        return {"code": "input_too_large"}
    if "repo/" + path not in files:
        return {"code": "source_missing"}
    return reviewprofile.run(ex, base, check, files, lambda staged: _attempt(ex, root, check, base, staged))


def _attempt(ex, root, check, base, files):
    from . import pythondeps
    path = check["path"]
    runner = check["runner"]
    plan = {"package": True, "target": path, "selector": path + "::" + check["selector"],
            "runner": runner, "site": {"file": path, "line": check["line"]}}
    if check.get("sites"):
        plan["site"].update(watch=check["sites"], assertions=check.get("assertions", []))
    if replacement := check.get("_substitute"):
        # One source changed back to its base bytes, with the same test and dependencies.
        key = "repo/" + replacement[0]
        if key not in files:
            return {"code": "source_missing"}
        files = {**files, key: replacement[1]}
    package = base.relative_to(root).as_posix() if pythondeps.manifests(base) else None
    if package and (package, runner) in ex._review_missing:
        return {"code": "dependency_missing"}
    # Only test runs use the developer's wheel policy. Comparisons stay offline.
    previous = ex.st
    if package or runner == "pytest":
        ex.st = ex.pol["settings"]
    try:
        result = ex.run(op="review_test", plan=plan, snippet=Path(__file__).with_name("_test_sqlite.py").read_text(),
                        imports=["pytest"] if runner == "pytest" else [], proof_level="function", extra_files=files,
                        package_base=package, dev=True, ref=path + ":" + str(check["line"]), purpose="exec")
    finally:
        ex.st = previous
    if not result["ok"]:
        if package and result.get("code") == "dependency_missing":
            ex._review_missing.add((package, runner))
        return {"code": result.get("code") or result.get("reason")}
    data = result["result"]["data"]
    for reason in ("missing_git", "missing_tool"):
        if data.get(reason) and not data.get("assertion_failed"):
            return {"code": reason}
    if not data["reached"]:
        for reason in ("collection_failed", "setup_failed", "skipped"):
            if data.get(reason):
                return {"code": reason}
        return {"code": "target_not_reached"}
    observations = {key: data[key] for key in ("hits", "direct") if key in data}
    if data["assertion_failed"]:
        return {"state": "assertion_failed", **observations}
    return {"state": "test_passed", **observations} if data["passed"] else {"code": "test_incomplete"}


def _execute(root, check, before, source):
    path = check["path"]
    from . import exec as isolated
    ex = _executor(root)
    if not isolated.allows(ex.level, "function" if "selector" in check else "snippet"):
        return {"code": "level"}
    if not hasattr(ex, "_review_image"):
        runtime = isolated.runtime()
        if not runtime:
            return {"code": "runtime_not_available"}
        image = isolated._sh([runtime, "image", "inspect", "--format", "{{.Id}}", ex.st["image"]], 60)
        ex._review_image = image.returncode == 0
        ex._review_image_id = (getattr(image, "stdout", None) or b"").decode(errors="replace").strip()
    if not ex._review_image:
        return {"code": "image_missing"}
    if "selector" in check:
        from . import reviewsetup
        return reviewsetup.run(ex, _test_package(root, path), check, lambda: _test(ex, root, check))
    # Only these two files may be lifted. No implicit imports from the worktree.
    with TemporaryDirectory() as work:
        old, new = Path(work) / "before", Path(work) / "after"
        for folder, text in ((old, before), (new, source)):
            dest = folder / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        return comparisons.check_function(ex, old, new, path, check["function"], comparisons.settings_of({}))


def run(root: Path, *, base: str, check: dict) -> dict:
    """Only normal review and targeted reruns execute local checks."""
    if not check.get("runnable"):
        return check
    root, path = root.resolve(), check["path"]
    test = "selector" in check
    if check.get("gap"):
        check = {**check, "gap": "", "code": ""}

    def gap(detail, code="unavailable"):
        return {**check, "code": code, "state": "untested", "gap": detail, "detail": detail,
                "evidence": "Test incomplete." if test else "Function comparison incomplete."}

    try:
        if not _source(root, path) or (root / "codecop.toml").is_symlink():
            return gap("The source or execution policy is unavailable.")
        if check.get("lang"):
            from . import reviewnative
            result = reviewnative.execute(root, check)
        elif not path.endswith(".py"):
            return gap("The source is unavailable.")
        else:
            related = check.get("related") is True and test and items.is_test(path)
            source = (root / path).read_text(errors="replace")
            before = None if related else _before(root, base, path)
            keys = ("id", "line", "function", "selector", "runner", "fingerprint", "runnable")
            if not any(all(row.get(k) == check.get(k) for k in keys) for row in _functions(path, before, source)):
                return gap("Inputs changed. Review this version again.")
            result = _execute(root, check, before, source)
    except Exception:  # A runner failure is a coverage gap, never a failed behavior.
        return gap("Local check interrupted. Check the sandbox with codecop doctor.")
    if result.get("setup_used"):
        check = {**check, "setup_used": result["setup_used"]}
    if test and check.get("sites"):
        check = {**check, "hits": result.get("hits", []), "direct": result.get("direct", [])}
    if result.get("state") == "assertion_failed":
        evidence = f"An assertion failed in the selected {check['runner']} test in a local offline container."
        if check.get("lang"):
            evidence = f"The selected {check['runner']} suite reported a test failure in a local offline container."
        return {**check, "state": "failed", "evidence": evidence, "detail": evidence}
    if result.get("state") == "test_passed":
        unit = "suite" if check.get("lang") else "test"
        evidence = f"The selected {check['runner']} {unit} passed in a local offline container."
        return {**check, "state": "passed", "evidence": evidence, "detail": evidence}
    n = result.get("inputs", 0) - result.get("dropped", 0)
    changed = result.get("differed", 0)
    if result.get("state") not in ("differs", "no_difference_found") or n <= 0:
        fallback = ("The test was skipped or could not complete. Check it in your test environment." if test
                    else "No inputs could be compared in isolation. Run the project's focused tests.")
        reason = result.get("code") or "incomplete"
        return gap({"source_missing": "Package sources unavailable or changed. Review the current checkout.",
                    "timeout": "The test exceeded the sandbox time limit.",
                    "out_of_memory": "The test exceeded the sandbox memory limit.",
                    "level": "Execution policy prevents running project code.",
                    "runtime_not_available": "Start Docker or Podman to run this check.",
                    "image_missing": "Local execution image missing. Check codecop doctor.",
                    "missing_git": "Test setup requires Git, unavailable in the sandbox image.",
                    "missing_tool": "A required command-line tool was unavailable in the sandbox.",
                    "java_access": "The JDK blocked reflective access. Check the project's JDK and test dependencies.",
                    "fixture_size": "Tracked fixtures exceed the sandbox input limit.",
                    "collection_failed": "Test collection failed in the sandbox.",
                    "setup_failed": "Test setup failed in the sandbox.",
                    "skipped": "Test skipped by the project runner.",
                    "target_not_reached": "Test body not observed. Check for skips or setup errors.",
                    "budget_reached": "Local execution limit reached.",
                    "input_too_large": "Project sources exceed the local execution size limit.",
                    "dependency_missing": "Required dependencies were not available locally."}.get(reason, fallback), reason)
    evidence = f"Isolated function comparison. Outputs differed on {changed} of {n} generated inputs."
    detail = evidence + (" Is this change intended?" if changed else " Application behavior was not tested.")
    # If most guesses were invalid, ask the agent for a realistic example.
    if changed and result.get("dropped", 0) > n:
        return {**check, "state": "question", "evidence": evidence,
                "detail": f"{detail} Most generated inputs were unsuitable. Check with a real example."}
    return {**check, "state": "issue" if changed else "passed", "evidence": evidence, "detail": detail}
