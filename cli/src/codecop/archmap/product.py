"""Product observations from the two Git trees. No runner and no execution of repository code.

Facts carry citations to the current comparison. Historical observations can
supply stable area names and related tests, never a substitute before/after.
"""
import ast
from collections import defaultdict
from pathlib import Path
import re

from ..learnings import refuse_reason
from . import areas, change, product_settings, slice as syntax

_OPERATIONS = {"+": "Addition", "-": "Subtraction", "*": "Multiplication", "/": "Division",
               "//": "Floor division", "%": "Remainder", "**": "Exponentiation", ">": "Greater than",
               "<": "Less than", ">=": "Greater than or equal to", "<=": "Less than or equal to"}


def _safe(value):
    return isinstance(value, str) and value.isprintable() and not refuse_reason(value)


def _path(path):
    return (_safe(path) and re.fullmatch(r"[\w./()\[\] -]{1,400}", path)
            and all(p not in {"", ".", "..", ".git", "node_modules", "vendor", "generated"} for p in path.split("/")))


def _area(path):
    parts = tuple(p for p in Path(path).parent.parts if areas._words(p) not in areas.GENERIC)
    key = parts or (Path(path).stem,)
    name = areas.name_of(key, False)
    return "area-" + change._sha("/".join(key)), name if name != "top level" else "Application"


def _areas(root, base, head, previous):
    """Use unambiguous, current area membership only. No prior clause text is imported."""
    from .model import Map
    names = defaultdict(set)
    for row in previous:
        if row.get("area_id") and row.get("area") and _safe(row["area_id"]) and _safe(row["area"]):
            for ref in row.get("after_at", []):
                names[ref.rpartition(":")[0]].add((row["area_id"], row["area"]))
    known = {path: next(iter(values)) for path, values in names.items() if len(values) == 1}
    mapped = defaultdict(set)
    try:
        path = change.map_file(root)
        if not path or path.is_symlink():
            return known
        model = Map.load(path)
        if model.commit not in (base, head):
            return known
        for area in model.product.get("areas", {}).get("areas", []):
            if (area.get("tooling") or not _safe(area["name"]) or not _safe(area["id"])
                    or not re.fullmatch(r"[\w /&.+()-]{1,70}", area["name"])):
                continue
            for eid in area["entries"]:
                if entry := model.things.get(eid):
                    repo, file = areas._file(model, entry)
                    if repo == model.repo and _path(file):
                        mapped[file].add((area["id"], area["name"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return known
    for file, values in mapped.items():
        if len(values) == 1:
            known.setdefault(file, next(iter(values)))
    return known


def _id(path, key):
    return "rule-" + change._sha(f"{path}:{key}")


def reaffirm(root, base, head, previous):
    """Refresh a surviving switch's evidence without claiming a behavior change."""
    prior = {r["id"]: r for r in previous if r.get("source") == "parsed" and r.get("after_at")}
    paths = {r["after_at"][0].rpartition(":")[0] for r in prior.values()}
    changed = set(change.git(root, "diff", "--name-only", "-z", base, head, "--").split("\0"))
    refreshed = []
    for path in sorted(paths & changed):
        if not _path(path) or not path.endswith((".tsx", ".jsx", ".js")):
            continue
        old, new = [product_settings.settings(syntax.functions(path, "\n".join(
            change.lines_at(root, rev, path) or []).encode())) for rev in (base, head)]
        if old is None or new is None:
            continue
        for key in sorted(old.keys() & new.keys()):
            saved = prior.get(_id(path, f"setting:{key}"))
            label, after, lines = new[key]
            if saved and old[key][1] == after == saved["after"]:
                refreshed.append(dict(id=saved["id"], area=saved["area"], area_id=saved["area_id"],
                                      rule=label, source="parsed", before=after, after=after, paths=[path],
                                      before_at=[f"{path}:{n}" for n in old[key][2]],
                                      after_at=[f"{path}:{n}" for n in lines], tests=[], entries=[]))
    return refreshed


def _rows_from_notes(doc, logic):
    for note in doc.get("behavior", []):
        yield "agent", note.get("rule") or note.get("element") or "Behavior", note
    groups = logic.get("entry_points", []) + [logic.get("by_function") or {}]
    for entry in groups:
        for clause in entry.get("clauses", []):
            if clause.get("change") != "same" and clause.get("check") == ["ok"]:
                yield "logic", entry.get("name") or clause.get("part") or "Behavior", clause


def _control(value):
    if value in {"on", "off", "required"} or re.fullmatch(r"-?\d{1,9}(?:\.\d{1,6})?", value):
        return value
    if value == "custom":
        return "Value withheld"
    return "Default unresolved" if value else ""


def _op(value):
    if value in _OPERATIONS:
        return _OPERATIONS[value]
    if re.fullmatch(r"(?:SUM|COUNT|AVG|MIN|MAX)(?: DISTINCT)?|LIMIT [0-9]{1,8}", value):
        return value
    return ""


def _function(functions, line):
    return min((fn for fn in functions if fn.lo <= line <= fn.hi), key=lambda f: f.hi - f.lo, default=None)


def _python_lines(lines):
    """Ignore docstring examples and pair dictionary entries by key inside a hunk."""
    ignored, keys = set(), {}
    try:
        tree = ast.parse("\n".join(lines))
    except (ValueError, SyntaxError, RecursionError):
        return ignored, keys
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            ignored.update(range(node.lineno, node.end_lineno + 1))
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    keys[key.lineno] = key.value
    return ignored, keys


def _sites(edits, base, head, functions, texts):
    """Partition even a single hunk by its innermost functions on each revision."""
    grouped = defaultdict(lambda: {"old": [], "new": []})
    indexed = {}
    for h in edits:
        same, _ = change._moved(h)
        # A new call can replace a simple literal. Recover its previous value
        # even if only the new line looks like a decision.
        sides = {}
        for side, ref in (("old", base), ("new", head)):
            path = h[side + "_file"]
            if _path(path) and path.endswith(".py") and h[side]:
                if (ref, path) not in indexed:
                    indexed[ref, path] = _python_lines(texts(ref, path))
                ignored, keys = indexed[ref, path]
                sides[side] = (ignored, {i: keys[i] for i in range(h[side][0], h[side][1] + 1) if i in keys})
        shared = set(sides["old"][1].values()) & set(sides["new"][1].values()) if len(sides) == 2 else set()
        for side, ref, lines in (("old", base, "minus"), ("new", head, "plus")):
            path = h[side + "_file"]
            if not _path(path) or not h[lines]:
                continue
            fns = functions(ref, path)
            ignored, keys = sides.get(side, (set(), {}))
            for offset, text in enumerate(h[lines]):
                line = h[side][0] + offset
                if (line in ignored or re.sub(r"\s+", "", text) in same
                        or not change._logic_line(text) and keys.get(line) not in shared):
                    continue
                fn = _function(fns, line)
                if fn and fn.lang == "rust":
                    owner = fn.node
                    while owner and owner.type != "mod_item":
                        owner = owner.parent
                    module = owner.child_by_field_name("name") if owner else None
                    if module and syntax.text(module, fn.src) == "tests":
                        continue
                name = fn.qual if fn else Path(path).stem
                grouped[h["file"], name][side].append(f"{path}:{line}")
    return grouped


def analyze(root, base, head, doc, previous, *, logic=None, working=False):
    """Return cited observations and unanswered candidates for a committed PR."""
    root = Path(root)
    if working and head is not None:
        raise ValueError("Working observations require the current files.")
    if not base or not working and (not head or head == base or (doc.get("change") or {}).get("dirty")):
        return []
    if logic is None:
        logic = change.compute(root, base, head, use_model=False)
    if bool(logic.get("dirty")) != working or logic.get("base", base) != base or logic.get("head", head or "") != (head or ""):
        raise ValueError("Product analysis requires the current committed comparison.")
    hunks = change.diff(root, base, head)
    exact = change.exact_of(hunks)
    texts, parsed, rows = {}, {}, {}
    known = _areas(root, base, head, previous)
    prior = {r["id"]: r for r in previous if r.get("id")}
    callers = defaultdict(list)
    for entry in logic.get("entry_points", []):
        for path, ranges in entry.get("changed_lines", {}).items():
            callers[path].append((ranges, entry))

    def source_lines(ref, path):
        return change.lines_at(root, ref, path, texts) or []

    def functions(ref, path):
        if (ref, path) not in parsed:
            src = "\n".join(source_lines(ref, path))
            parsed[ref, path] = syntax.functions(path, src.encode())
        return parsed[ref, path]

    def add(source, key, rule, before, after, old, new, **extra):
        if not (old or new) or not all(_safe(x) for x in (rule, before, after, extra.get("unresolved", ""))):
            return
        paths, labels = set(), set()
        for ref, side in [(s, "new") for s in new] + [(s, "old") for s in old]:
            path, _, span = ref.rpartition(":")
            if not _path(path) or not re.fullmatch(r"[1-9]\d{0,7}(-[1-9]\d{0,7})?", span):
                return
            line = int(span.split("-")[0])
            paths.add(path)
            if source == "candidate" and not any(a <= line <= b for a, b in exact.get(path, {}).get(side, [])):
                return
            for ranges, entry in callers[path if side == "new" else path + " (before)"]:
                if any(a <= line <= b for a, b in ranges):
                    labels.update(s for s in [entry.get("label"), *entry.get("also", [])] if s and _safe(s))
                    caller = entry.get("at", "").rpartition(":")[0]
                    if _path(caller):
                        paths.add(caller)
        primary = (new or old)[0].rpartition(":")[0]
        ident = _id(primary, key)
        if ident in rows and source == "candidate":
            return
        related_areas = {known[p] for p in paths if p in known}
        area_id, area = known.get(primary) or (next(iter(related_areas)) if len(related_areas) == 1 else _area(primary))
        saved = prior.get(ident, {})
        if saved.get("area_id") and saved.get("area") and _safe(saved["area_id"]) and _safe(saved["area"]):
            area_id, area = saved["area_id"], saved["area"]
        related = {t for t in saved.get("tests", []) if _safe(t) and _path(t.split("::")[0])
                   and re.fullmatch(r"[^:]+\.py(?:::[a-zA-Z_]\w*)+", t)}
        rows[ident] = dict(id=ident, area_id=area_id, area=area, rule=rule, source=source,
                           before=before, after=after, before_at=old, after_at=new, paths=sorted(paths),
                           entries=sorted(labels), tests=sorted(related), **extra)

    for source, label, note in _rows_from_notes(doc, logic):
        old, new = note.get("before_at", []), note.get("after_at", [])
        add(source, f"{source}:{label}", label, note.get("before", ""), note.get("after", ""), old, new,
            unresolved=note.get("unresolved", ""), publish=note.get("publish") is True)

    for control in doc.get("_controls", []):
        name = control["key"]
        if not _safe(name) or not re.fullmatch(r"[\w.-]{1,128}", name):
            continue
        kind = control["kind"]
        label = (control.get("service") or ("Flag" if kind == "flag" else "Environment")) + " · " + name
        add("control", f"{kind}:{label}", label, _control(control["before"]), _control(control["after"]),
            [control["before_at"]] if control.get("before_at") else [],
            [control["after_at"]] if control.get("after_at") else [], control_keys=[name])

    for widget in (doc.get("ui_changes") or {}).get("elements", []):
        path = widget["file"]
        old = widget.get("previous") or (widget if widget.get("status") == "removed" else {})
        new = {} if widget.get("status") == "removed" else widget
        name = widget.get("component") or Path(path).stem
        rule = areas._words(name).capitalize() + " " + widget["kind"]
        add("candidate", "widget:" + widget["id"], rule, "", "",
            [f"{path}:{old['line']}"] if old else [], [f"{path}:{new['line']}"] if new else [])

    signals = defaultdict(list)
    for signal in (logic.get("map") or {}).get("static_changes", []):
        path = signal["file"]
        if not _path(path) or areas.TOOLING.search(path):
            continue
        fn = _function(functions(head, path), signal["after_line"])
        name = fn.qual if fn else Path(path).stem
        signals[path, name].append(signal)
    for (path, name), changes in signals.items():
        # Two edits to one function cannot be assigned durable individual identities by position.
        old = [f"{path}:{s['before_line']}" for s in changes]
        new = [f"{path}:{s['after_line']}" for s in changes]
        label = areas._words(name).capitalize() + " calculation"
        before, after = _op(changes[0]["before"]), _op(changes[0]["after"])
        if len(changes) == 1 and before and after:
            add("parsed", f"function:{name}", label, before, after, old, new)
        else:
            add("candidate", f"function:{name}", label, "", "", old, new)

    edits = [h for h in hunks if _path(h["file"]) and change.kind_of(h["file"]) == "code"
             and not areas.TOOLING.search(h["file"]) and not change.mechanical_why(h)]
    for path in sorted({h["file"] for h in edits if h["file"].endswith((".tsx", ".jsx", ".js"))}):
        old, new = [product_settings.settings(functions(ref, path)) for ref in (base, head)]
        if old is None or new is None:
            continue
        for key in sorted(old.keys() | new.keys()):
            _, before, a = old.get(key, ("", "", []))
            _, after, b = new.get(key, ("", "", []))
            if before != after:
                label = (new.get(key) or old[key])[0]
                add("parsed", f"setting:{key}", label, before, after,
                    [f"{path}:{n}" for n in a], [f"{path}:{n}" for n in b])

    before_sites = {ref for row in rows.values() for ref in row["before_at"]}
    after_sites = {ref for row in rows.values() for ref in row["after_at"]}
    for (_, name), sites in _sites(edits, base, head, functions, source_lines).items():
        if before_sites.intersection(sites["old"]) or after_sites.intersection(sites["new"]):
            continue
        label = " ".join(areas._words(name).capitalize().split())
        add("candidate", f"function:{name}", label or "Behavior", "", "",
            sites["old"][:1], sites["new"][:1])
    return list(rows.values())
