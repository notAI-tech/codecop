"""Observe targeted tests to resolve dynamic SQLite templates."""
import ast
import re
from pathlib import Path

from . import exec as sandbox, generalpackage, pythondeps, rank, sqlinfo
from .discover import list_files
from .discover.base import is_test_path
from .reconstruction_check import source_path

_SLOT = re.compile(r"«[^»]+»|%s")


def _files(root, limit):
    root = root.resolve()
    files = generalpackage._sources(root, "python", limit)
    left = limit - sum(len(v.encode()) for v in files.values())
    for rel in list_files(root):
        if not rel.endswith(".py") or rel in files or not is_test_path(rel):
            continue
        if not all(generalpackage._safe(p) for p in Path(rel).parts):
            continue
        path = source_path(root, rel, allow_tests=True)
        if path and path == root / rel:
            left -= path.stat().st_size
            if left < 0 or len(files) >= 4000:
                raise ValueError("test sources exceed the package limit")
            files[rel] = path.read_text()
    return files


def _locations(sites, files):
    trees = {}
    result = []
    for site in sites:
        path, line = site["file"], site["line"]
        loc = {"file": path, "line": line}
        result.append(loc)
        if path not in trees:
            trees[path] = {n.lineno: n for n in ast.walk(ast.parse(files[path])) if isinstance(n, ast.Assign)}
        assignment = trees[path].get(line)
        if not assignment and (site.get("expr") or "").isidentifier():
            # An execute(variable) site may enqueue the object for a worker.
            name = site["expr"]
            assignment = next((trees[path][n] for n in range(line - 1, max(0, line - 7), -1)
                               if n in trees[path] and getattr(trees[path][n].targets[0], "id", "") == name), None)
        if not assignment or not isinstance(assignment.targets[0], ast.Name):
            continue
        name = assignment.targets[0].id
        if not isinstance(assignment.value, ast.Constant):
            loc.update(assigned=name, assigned_at=assignment.lineno)
        else:
            # Some statements are formatted inline at the call just below the template.
            for offset, text in enumerate(files[path].splitlines()[line:line + 6], 1):
                if re.search(rf"\b{re.escape(name)}\s*=", text):
                    break
                if re.search(rf"\(\s*{re.escape(name)}\s*%", text):
                    loc["formatted_at"] = line + offset
                    break
    return result


def _run(root, ex, sites, files, runner, selectors):
    script = Path(__file__).with_name("_test_sqlite.py").read_text()
    plan = {"package": True, "target": sites[0]["file"], "selectors": selectors, "runner": runner,
            "sites": _locations(sites, files)}

    def run(standalone):
        return ex.run(op="sqlite_test", snippet=script, plan=plan, imports=["pytest"] if standalone else [],
                      package_base=None if standalone else ".", dev=runner == "pytest",
                      extra_files={"repo/" + k: v for k, v in files.items()}, proof_level="function",
                      purpose="exec", ref="sqlite-tests")

    if runner != "pytest":
        return run(False)
    dependencies = pythondeps.resolve(root, dev=True)
    if not dependencies:
        return run(True)
    dev_only = not pythondeps.resolve(root, dev=False)
    # Dev-only lint tools can install successfully without providing pytest.
    standalone = dev_only and not any(re.match(r"pytest\b", spec, re.I) for spec in dependencies)
    result = run(standalone)
    # An unrelated dev tool may lack a wheel. Only retry with bare pytest
    # when the application declares no runtime dependencies.
    if dev_only and not standalone and result.get("ran", {}).get("dependency_problem"):
        return run(True)
    return result


def _selectors(files, sites):
    symbols = {s.get("symbol") or "" for s in sites} - {""}
    methods = {s.split(".")[-1] for s in symbols}
    classes = {s.split(".")[0] for s in symbols if "." in s}
    owners = {cls: {s.split(".")[-1] for s in symbols if s.startswith(cls + ".")} for cls in classes}
    sqlite_classes = {name for name in classes if "sqlite" in name.lower()}

    def references(node):
        return {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(node)
                if isinstance(n, (ast.Name, ast.Attribute))}

    candidates = []
    for path, text in sorted(files.items()):
        if not is_test_path(path) or not Path(path).stem.startswith("test"):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for owner in [tree, *(n for n in tree.body if isinstance(n, ast.ClassDef))]:
            cls = "" if owner is tree else owner.name + "::"
            unit = cls and any(ast.unparse(b).endswith("TestCase") for b in owner.bases)
            # Imports and comments cannot establish which backend a test uses.
            # Follow class fixtures and the selected test's own references.
            targets = set()
            if cls:
                targets.add(owner.name.removeprefix("Test").removesuffix("Test"))
                for node in owner.body:
                    if isinstance(node, (ast.Assign, ast.AnnAssign)) or getattr(node, "name", "") in ("setUp", "setUpClass"):
                        targets.update(references(node))
            for test in owner.body:
                if not isinstance(test, ast.FunctionDef) or not test.name.startswith("test"):
                    continue
                body = ast.Module(body=test.body, type_ignores=[])
                calls = {getattr(n.func, "attr", getattr(n.func, "id", "")) for n in ast.walk(body)
                         if isinstance(n, ast.Call)}
                refs = targets | references(body)
                if classes & refs:
                    # Mapping syntax exercises special methods on storage backends.
                    for n in ast.walk(body):
                        if isinstance(n, ast.Subscript):
                            calls.add({ast.Load: "__getitem__", ast.Store: "__setitem__", ast.Del: "__delitem__"}[type(n.ctx)])
                hits = methods & calls
                named = {m for m in methods if not m.startswith("__") and m.strip("_") in test.name.split("_")}
                if not (hits or (named and methods & refs) or classes & refs):
                    continue
                own_hit = any(owners[ref] & hits for ref in classes & refs)
                score = (3 * own_hit + 5 * bool(named) + 3 * bool(hits) + len(classes & calls)
                         + 4 * bool(sqlite_classes & refs))
                candidates.append((-score, len(test.body), path, "unittest" if unit else "pytest", cls + test.name, hits))
    if not candidates:
        return None
    candidates.sort()
    _, _, path, runner, _, _ = candidates[0]
    # Prefer covering another target over repeated variations on one method.
    seen, selected, extra = set(), [], []
    for _, _, p, r, test, hits in candidates:
        if (p, r) == (path, runner):
            (selected if hits - seen else extra).append(f"{p}::{test}")
            seen.update(hits)
    return runner, (selected + extra)[:8]


def _eligible(site):
    sql = site.get("sql") or ""
    # Avoid overriding static statements whose only variation is a value, ordering
    # or a list of binds. Existing synthesis can handle these more directly.
    return (site.get("engine") == "sqlite" and site["file"].endswith(".py")
            and not site.get("is_test") and rank.site_role(site) in rank.APP_ROLES
            and site.get("statement") in ("select", "insert", "update", "delete")
            and _SLOT.search(sql) and (re.search(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+["\x60\[]?(?:«|%s)', sql, re.I)
                                        or re.search(r'\bSET\b[^;]*(?:«|%s)', sql, re.I)))


def _matched(template, observed):
    # One identifier or assignment list only. Never import an arbitrary predicate,
    # expression, or trailing statement from a test. Preserve literal projections.
    template = " ".join(template.strip(" ;").split())
    observed = " ".join(observed.strip(" ;").split())
    pieces = _SLOT.split(template)
    if len(pieces) != 2:
        return None
    pre, post = pieces
    if re.match(r"^UPDATE\b.*\bSET\b", pre, re.I):
        slot = r"[a-zA-Z_]\w*\s*=\s*(?:\?|[a-zA-Z_]\w*\s*\+\s*\?)"
        slot = rf"{slot}(?:,\s*{slot})*"
    else:
        slot = r"(?:[A-Za-z_]\w*|`[A-Za-z_]\w*`)"
    # The capture masks all literal values, including SELECT 1.
    prefix = re.sub(r"^SELECT 1 ", "SELECT ? ", pre, flags=re.I)
    m = re.fullmatch(re.escape(prefix) + "(" + slot + ")" + re.escape(post), observed, re.I)
    if m:
        return pre + m[1] + post


def _class_identifiers(files, sites):
    """Restrict dynamic column names to literal constants on the source class."""
    constants = {}
    for path in {s["file"] for s in sites if s.get("file") in files}:
        for cls in ast.parse(files[path]).body:
            if not isinstance(cls, ast.ClassDef):
                continue
            for node in cls.body:
                if not (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                        and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                        and re.fullmatch(r"[A-Za-z_]\w*", node.value.value)):
                    continue
                name = node.targets[0].id
                if name.isupper():
                    constants.setdefault((path, cls.name), {})[name.lower().strip("_")] = node.value.value

    def identifiers(site):
        owner = (site.get("symbol") or "").split(".")[0]
        return constants.get((site.get("file"), owner), {})

    return identifiers


def _definitions(rows, inv, identifiers):
    """Only use a new schema if the production CREATE template independently agrees."""
    from .discover.schema import find_tables
    result = {}
    for row in rows:
        ddl = row["sql"]
        if not isinstance(ddl, str) or not re.fullmatch(r'CREATE TABLE [`"\w]+\s*\([\w" ,()]+\)', ddl, re.I):
            continue
        for s in inv["call_sites"]:
            if s.get("engine") != "sqlite" or s.get("statement") != "ddl" or s.get("is_test"):
                continue
            template = re.sub("IF NOT EXISTS ", "", s.get("sql") or "", flags=re.I)
            # A named column slot may be backed by a class constant. Still
            # require the full observed DDL to agree after substitution.
            if "{" in template:
                values = identifiers(s)
                template = re.sub(r"(?<!«)\{(\w+)\}", lambda m: values.get(m[1], m[0]), template)
            if template != ddl and not _matched(template, ddl):
                continue
            tables = find_tables("schema.sql", ddl + ";")
            if len(tables) == 1:
                t = tables[0]
                t.defined_at = [f"{s['file']}:{s['line']}"]
                t.name_basis, t.schema_source = "orm", "library"
                result[t.name.lower()] = t.to_dict()
    return result


def _attach(inv, sites, data, selectors, files=None):
    known = {t["name"].lower() for t in inv.get("tables", [])}
    identifiers = _class_identifiers(files or {}, sites)
    definitions = _definitions(data["schema"], inv, identifiers)
    chosen = {}
    kinds = ("null", "int", "float", "str", "bytes")
    for row in data["rows"]:
        sql = row["sql"]
        if not isinstance(sql, str) or len(sql) > 4096:
            continue
        # Only allow an extra aggregate argument slot when a literal class
        # constant and a column of the source-validated schema both agree.
        aggregate = re.match(r"SELECT (COUNT|SUM|AVG|MIN|MAX)\(([A-Za-z_]\w*)\) FROM ", sql, re.I)
        candidates = {}
        for i, site in enumerate(sites):
            if i not in data["reached"] or i not in row["direct"]:
                continue
            template = site["sql"]
            column = None
            if aggregate and aggregate[2] in identifiers(site).values():
                pattern = rf"^SELECT {aggregate[1]}\(«[^»]+»\) FROM "
                template, changed_slot = re.subn(pattern, aggregate[0], template, flags=re.I)
                if changed_slot:
                    column = aggregate[2]
            matched = _matched(template, sql)
            if matched:
                candidates[i] = (matched, column)
        if len(candidates) != 1:
            continue
        i, (statement, column) = candidates.popitem()
        info = sqlinfo.analyze(statement, "sqlite")
        if info.parse_ok and info.kind == sites[i]["statement"] and len(info.tables) == 1:
            key = info.tables[0].lower()
            if column and (key not in definitions or column not in {c["name"] for c in definitions[key]["columns"]}):
                continue
            if key in known or key in definitions:
                types = row.get("types", [])
                if all(type(t) is int and 0 <= t < len(kinds) for t in types):
                    chosen.setdefault(i, (info, key, [kinds[t] for t in types]))
    for i, (info, key, types) in chosen.items():
        if key not in known:
            inv["tables"].append(definitions[key])
            known.add(key)
        site = sites[i]
        site.update(sql=info.normalized, sql_hash=info.sql_hash, flags=info.flags, tables=info.tables,
                    writes=[] if info.kind == "select" else info.tables, parse_ok=True, resolution="template",
                    library_trace={"representative": True, "statements": [info.normalized],
                                   "tests": selectors, "template": site["sql"], "parameter_types": types})
    return len(chosen)


def observe(root, out, inv, include, log):
    from . import changed, file_roles
    tests = file_roles.tests(inv)
    sites = [s for s in changed.restrict(inv)["call_sites"]
             if _eligible(s) and s["file"] not in tests and rank.in_paths(s, include)][:128]
    if not sites:
        return 0
    ex = sandbox.Exec.of(root, out)
    if not sandbox.allows(ex.level, "function"):
        return 0
    try:
        files = _files(root, min(10, int(ex.st["max_input_mb"])) << 20)
        selection = _selectors(files, sites)
        if not selection:
            return 0
        runner, selectors = selection
        log(f"  Observing SQLite calls in {len(selectors)} selected {runner} tests in the sandbox.")
        result = _run(root, ex, sites, files, runner, selectors)
        if not result["ok"]:
            reason = result.get("ran", {}).get("dependency_problem") or result.get("code") or "execution skipped"
            if reason in ("other", "import_failed", "tests_failed"):
                packages = {parent / "__init__.py" for s in sites for parent in Path(s["file"]).parents}
                if any(generalpackage._excluded_sibling(root / path, files[path.as_posix()])
                       for path in packages if path.as_posix() in files):
                    reason = "a package imports a module excluded by the private file filter"
            log(f"  Test trace unavailable ({reason}). Keeping static analysis.")
            return 0
        n = _attach(inv, sites, result["result"]["data"], selectors, files)
        log(f"  Matched {n} dynamic SQL sites to observed statements. Benchmarking is separate.")
        return n
    except (OSError, KeyError, ValueError, TypeError, RuntimeError, AttributeError, SyntaxError):
        log("  Could not validate the test trace. Keeping static analysis.")
        return 0
