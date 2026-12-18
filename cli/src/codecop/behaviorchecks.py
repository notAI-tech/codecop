"""Associate Python tests with observed decision sites. A selector alone proves nothing."""
import ast
from collections import defaultdict

from . import reviewchecks
from .archmap import behavior
from .proofs import items
from .proofs.change import git, ChangeError


def _sites(refs):
    for ref in refs:
        try:
            path, line, last = behavior._span(ref)
        except ValueError:
            continue
        if path.endswith(".py") and not items.is_test(path):
            yield path, line


def _functions(root, path):
    try:
        if reviewchecks._source(root, path):
            return ast.parse((root / path).read_text(errors="replace"))
    except (OSError, ValueError, SyntaxError, RecursionError):
        pass
    return ast.Module(body=[], type_ignores=[])


def _assertion(fn):
    """Only a direct, single-line comparison of one call to a literal qualifies
    for a same-test countercheck. Never infer correctness from line coverage.
    """
    nodes = [n for n in ast.walk(fn) if isinstance(n, ast.Assert)]
    if len(nodes) != 1:
        return []
    node = nodes[0]
    expr = node.test
    if (node.lineno != node.end_lineno or not isinstance(expr, ast.Compare)
            or len(expr.ops) != 1 or not isinstance(expr.ops[0], (ast.Eq, ast.Is))
            or not isinstance(expr.left, ast.Call) or not isinstance(expr.comparators[0], ast.Constant)
            or sum(isinstance(n, ast.Call) for n in ast.walk(node)) != 1):
        return []
    return [node.lineno]


def _key(check):
    return check["path"] + "::" + check["selector"]


def select(root, rows, extra):
    """Join prior, proposed and changed tests to the current inventory, never run arbitrary input."""
    from .reviewplan import _test_candidates
    sites = sorted({site for r in rows for site in _sites(r["after_at"])})
    if not sites:
        return
    known = {c["id"] for c in extra}
    mentioned = {c["path"] for c in extra if c.get("selector") and not c.get("lang")}
    requested = {s for row in rows for s in row.get("tests", [])}
    requested_paths = {s.partition("::")[0] for s in requested}
    cited = set()
    for row in rows:
        for ref in row.get("after_at", []):
            try:
                path, lo, hi = behavior._span(ref)
            except ValueError:
                continue
            if items.is_test(path) and path.endswith(".py"):
                cited.add((path, lo, hi))
                requested_paths.add(path)
    # Never let a remembered or agent-supplied path read an ignored test module.
    tracked = set(git(root, "ls-files", "-z", "--", "*.py").split("\0"))
    paths = mentioned | (requested_paths & tracked)
    targets = [{"file": p} for p in {p for p, _ in sites}]
    candidates = _test_candidates(root, targets, paths)
    names = defaultdict(set)
    for path in sorted({p for p, _ in sites}):
        for node in ast.walk(_functions(root, path)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for p, line in sites:
                    if p == path and node.lineno <= line <= node.end_lineno:
                        names[node.name].add((p, line))
                        for check in extra:
                            if check.get("function") == node.name and check["path"] == p and check["line"] == node.lineno:
                                check.setdefault("decisions", [])
                                if line not in check["decisions"]:
                                    check["decisions"].append(line)
    metadata = {}
    for path in {t["path"] for t in candidates.values()}:
        for selector, _, fn in reviewchecks._test_bodies(_functions(root, path)):
            if any(p == path and fn.lineno <= lo <= hi <= fn.end_lineno for p, lo, hi in cited):
                requested.add(path + "::" + selector)
            calls = {getattr(n.func, "id", None) or getattr(n.func, "attr", None)
                     for n in ast.walk(fn) if isinstance(n, ast.Call)}
            linked = set().union(*(names[n] for n in calls if n in names))
            metadata[path + "::" + selector] = linked, _assertion(fn)
    for c in candidates.values():
        key = _key(c)
        linked = metadata.get(key, (set(), []))[0]
        if c["id"] not in known and (key in requested or any(
                reviewchecks._test_package(root, p) == reviewchecks._test_package(root, c["path"]) for p, _ in linked)):
            extra.append(c)
            known.add(c["id"])
    for c in extra:
        if not c.get("selector") or c.get("lang") or c["state"] != "untested":
            continue
        linked, assertions = metadata.get(_key(c), (set(), []))
        preferred = linked | {s for r in rows if _key(c) in r.get("tests", []) for s in _sites(r["after_at"])}
        # The harness's bounded inventory has room for the selector and 511 probes.
        ordered = sorted(sites, key=lambda site: site not in preferred)
        c["sites"] = [dict(file=p, line=n) for p, n in ordered[:511]]
        c["assertions"] = assertions


def _observed(check, field):
    sites = check.get("sites", [])
    return {(sites[i]["file"], sites[i]["line"]) for i in check.get(field, [])
            if type(i) is int and 0 <= i < len(sites)}


def compare(root, base, rows, extra):
    """Isolate a single changed input, keeping the test, fixtures and all other code fixed."""
    for check in extra:
        if (not check.get("assertions") or check["state"] != "passed" or "counterchecks" in check
                or not (direct := _observed(check, "direct"))):
            continue
        outcomes = check["counterchecks"] = {}
        for row in rows:
            if not direct.intersection(_sites(row["after_at"])):
                continue
            before = list(_sites(row["before_at"]))
            if not before or len(before) > 511 or len({p for p, _ in before}) != 1:
                continue
            path = before[0][0]
            if path in outcomes or path not in {p for p, _ in direct}:
                continue
            try:
                info = git(root, "--literal-pathspecs", "ls-tree", base, "--", path)
                if not info.startswith(("100644 blob ", "100755 blob ")):
                    continue
                source = reviewchecks._before(root, base, path)
                if not source or "\ufffd" in source or source == (root / path).read_text(errors="replace"):
                    continue
                watch = sorted({s for item in rows for s in _sites(item["before_at"]) if s[0] == path})
                probe = dict(check, _substitute=(path, source.encode()), hits=[], direct=[],
                             sites=[dict(file=p, line=n) for p, n in watch[:511]])
                result = reviewchecks.run(root, base=base, check=probe)
                outcomes[path] = {"state": result["state"], "lines": sorted(n for _, n in _observed(result, "direct"))}
            except (OSError, ChangeError, UnicodeError):
                outcomes[path] = {"state": "untested", "lines": []}


def evidence(rows, extra):
    """Report observations per behavior, separately from author claims and proof requirements."""
    result = []
    for row in rows:
        # Supporting references provide context. Only the parser anchor establishes
        # that this specific decision ran, even when the agent cites other files.
        sites = set(_sites(row["after_at"][:1]))
        observations = []
        for c in extra:
            if not c.get("selector") or not sites.intersection(_observed(c, "hits")):
                continue
            state = c["state"]
            if state not in ("passed", "failed"):
                continue
            observed = "failed" if state == "failed" else "reached"
            for path, line in _sites(row["before_at"][:1]):
                old = c.get("counterchecks", {}).get(path, {})
                if (state == "passed" and old.get("state") == "failed" and line in old["lines"]
                        and any(p == path for p, _ in sites.intersection(_observed(c, "direct")))):
                    observed = "distinguished"
                    break
            observations.append(dict(test=_key(c), at=f"{c['path']}:{c['line']}", outcome=observed))
        outcomes = {o["outcome"] for o in observations}
        status = next((k for k in ("failed", "distinguished", "reached") if k in outcomes), "unverified")
        tests = sorted({o["test"] for o in observations})
        result.append(dict(row, tests=tests, evidence=observations, status=status))
    return result
