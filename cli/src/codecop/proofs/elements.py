"""Static React change records. Never execute project code or export source expressions."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from tree_sitter import Parser

from ..kinds.ui.inventory import parse_imports, skip_reason
from ..kinds.ui.markup import LANG_TSX, parse_tsx
from ..learnings import refuse_reason
from . import change, query_trace, source_trace, ui_cache


def _text(node):
    return node.text.decode("utf8", "replace") if node else ""


def _literal(raw):
    match = re.fullmatch(r"""['"]([^'"\n]{1,100})['"]""", raw.strip("{} "))
    if match and not refuse_reason(match[1]):
        return match[1].strip()
    return ""


def _index(source):
    definitions = defaultdict(dict)
    metrics = []
    stack = [(Parser(LANG_TSX).parse(source).root_node, "")]
    while stack:
        node, scope = stack.pop()
        if node.type in ("variable_declarator", "function_declaration"):
            name = _text(node.child_by_field_name("name"))
            if name[:1].isupper():
                scope = name
            elif name.startswith("{"):
                for child in node.child_by_field_name("name").named_children:
                    if child.type == "shorthand_property_identifier_pattern":
                        definitions[scope][_text(child)] = (node, True)
            elif name:
                definitions[scope][name] = (node, False)
        if node.type == "object":
            pairs = {_text(p.child_by_field_name("key")): p.child_by_field_name("value")
                     for p in node.named_children if p.type == "pair"}
            label = _literal(_text(pairs.get("label")))
            if label and pairs.get("value"):
                metrics.append((scope, label, node.start_point.row + 1, _text(pairs["value"]), _text(node)))
        stack.extend((child, scope) for child in reversed(node.named_children))
    return definitions, metrics


def _widgets(source, metrics):
    els = parse_tsx(source)
    for el in els:
        kind = ""
        if re.search(r"Metric|StatCard|Kpi|KPI", el.tag):
            kind = "metric"
            for scope, title, line, value, body in metrics:
                if scope == el.component and el.start <= line <= el.open_end and body in el.open_text:
                    yield els, el, kind, title, line, value, body
            if "value" not in el.attrs:
                continue
        elif el.tag.endswith(("Chart", "Bars", "Sparkline")):
            kind = "chart"
        elif el.tag.endswith(("Table", "DataGrid")) or el.tag == "table":
            kind = "table"
        if kind:
            parent = el
            while parent:
                label = _literal(parent.attrs.get("title", "") or parent.attrs.get("label", "") or parent.attrs.get("aria-label", ""))
                if label:
                    yield els, el, kind, label, el.start, el.attrs.get("value", el.src), el.src
                    break
                parent = parent.parent
            else:
                # Dynamic titles are common on configurable dashboards. Identify the
                # source component without trying to evaluate its runtime label.
                data = el.attrs.get("chartData") or el.attrs.get("data", "")
                label = f"{el.component} / {el.tag}"
                if (kind in ("table", "chart") and el.component and el.tag[0].isupper()
                        and re.fullmatch(r"\{\s*\w+\s*\}", data) and not refuse_reason(label)):
                    yield els, el, kind, label, el.start, data.strip("{} "), el.src


def _references(expr):
    """Read variable uses, excluding JSX text, object keys, comments and strings."""
    stack = [Parser(LANG_TSX).parse(expr.encode()).root_node]
    while stack:
        node = stack.pop()
        if node.type in ("identifier", "shorthand_property_identifier"):
            yield _text(node)
        else:
            stack.extend(reversed(node.named_children))


def _query(els, el, definitions, used, code):
    # Direct dependencies take precedence. Never choose between competing queries.
    hooks = {n.id: n for n in used.values() if re.match(r"use[A-Z]\w*\(", _text(n.child_by_field_name("value")))}
    if hooks:
        return next(iter(hooks.values())) if len(hooks) == 1 else None

    def enclosing(node, names):
        while node:
            key = node.attrs.get("query", "").strip("{} ")
            if key:
                # Bind a render prop only when its callback actually supplies the value.
                cb = re.match(r"\s*\{\s*(?:\(\s*)?(\w+|\{[\w,\s]+\})\s*(?:\)\s*)?=>", node.src[len(node.open_text):])
                if cb and names.intersection(re.findall(r"\w+", cb[1])) and key in definitions[node.component]:
                    return definitions[node.component][key][0]
                return None
            node = node.parent

    names = set(_references(code))
    direct = enclosing(el, names)
    if direct:
        return direct
    uses = [e for e in els if e.tag == el.component]
    if len(uses) == 1:
        props = {v.strip("{} ") for k, v in uses[0].attrs.items() if k in names}
        return enclosing(uses[0], props)


def _response_fields(code):
    # Limit each row reference to the callback that binds it, including JSX table cells.
    nodes = [Parser(LANG_TSX).parse(code.encode()).root_node]
    while nodes:
        node = nodes.pop()
        nodes.extend(node.named_children)
        if node.type == "member_expression":
            owner = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if _text(owner).split(".")[-1] == "data" and prop and prop.type == "property_identifier":
                yield _text(prop)
            if owner and owner.type == "subscript_expression" and prop and prop.type == "property_identifier":
                group = _text(owner.child_by_field_name("object"))
                if re.fullmatch(r"\w+", group) and _text(owner.child_by_field_name("index")).isdigit():
                    yield group + "[]." + _text(prop)
        if node.type != "call_expression":
            continue
        fn = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if not args or not args.named_children or not fn or _text(fn.child_by_field_name("property")) != "map":
            continue
        group = _text(fn.child_by_field_name("object")).split(".")[-1]
        cb = args.named_children[0]
        var = _text(cb.child_by_field_name("parameter") or cb.child_by_field_name("parameters")).strip("() ")
        if re.fullmatch(r"\w+", group) and re.fullmatch(r"\{[\w,\s]+\}", var):
            for name in re.findall(r"\w+", var):
                yield group + "[]." + name
            continue
        if not re.fullmatch(r"\w+", group) or not re.fullmatch(r"\w+", var):
            continue
        body = cb.child_by_field_name("body")
        stack = [body] if body else []
        while stack:
            child = stack.pop()
            if child.type == "arrow_function":
                continue
            if child.type == "member_expression" and _text(child.child_by_field_name("object")) == var:
                yield group + "[]." + _text(child.child_by_field_name("property"))
            stack.extend(child.named_children)


def _trace(expr, defs):
    pending = [expr]
    used = {}
    fields = []
    while pending:
        value = pending.pop()
        for name in _references(value):
            if name not in defs or name in used:
                continue
            node, field = defs[name]
            used[name] = node
            if field:
                fields.append(name)
            else:
                pending.append(_text(node.child_by_field_name("value") or node.child_by_field_name("body")))
    code = "\n".join([expr, *map(_text, used.values())])
    fields.extend(_response_fields(code))
    fields = sorted(set(fields) - {f.split("[")[0] for f in fields if "[" in f})
    steps = []
    for token, description in ((".sort(", "Sort"), (".slice(", "Take a slice"), (".filter(", "Filter"),
                               (".reduce(", "Reduce"), (".toFixed(", "Round")):
        if token in code:
            steps.append(description)
    average = re.search(r"\b(\w+)\.reduce\(\((\w+),\s*(\w+)\)\s*=>\s*\2\s*\+\s*\3,\s*0\)\s*/\s*(\w+)\.length\b", code)
    if average:
        # Recognize the central slice only when it is actually the input to the average.
        values, denominator = average[1], average[4]
        compact = re.sub(r"\s+", "", code)
        center = re.search(re.escape(values) + r"=(\w+)\.slice\(Math\.floor\(\(\1\.length-1\)/2\),(\w+)\+1\)", compact)
        if (values == denominator and center and ".sort(" in code
                and f"{center[2]}=Math.floor({center[1]}.length/2)" in compact):
            steps = ["Median of sorted values"]
        else:
            steps = [f"Sum of {values} divided by {denominator}.length", *(["Round"] if ".toFixed(" in code else [])]
    if "distribution(" in expr and ".filter(" in code:
        steps.append("Group into bands")
    return used, fields, steps, code


def _paths(root, ch, before):
    @lru_cache(None)
    def read(file):
        path = root / file
        if not path.resolve().is_relative_to(root) or path.resolve() != path:
            return ""
        if before or ch.get("head") and ch["head"] == ch["commit"]:
            revision = ch if before else {"base": ch["commit"]}
            return change.base_text(root, revision, {"path": file}) or ""
        if not path.is_file() or not change.git(root, "ls-files", "--", file, ok=True).strip():
            return ""
        return path.read_text(errors="replace")

    def imported(file, imports, key):
        spec, name = imports.get(key, ("", ""))
        if spec.startswith("@/"):
            try:
                config = json.loads(read("tsconfig.json"))
            except ValueError:
                return "", "", ""
            options = config.get("compilerOptions") if isinstance(config, dict) else None
            if (not isinstance(options, dict) or options.get("baseUrl", ".") not in (".", "./")
                    or options.get("paths") != {"@/*": ["./src/*"]}):
                return "", "", ""
            file, spec = "tsconfig.json", "./src/" + spec[2:]
        if spec.startswith("."):
            path = (root / file).parent / spec
            for suffix in (".ts", ".tsx", "/index.ts"):
                target = Path(str(path) + suffix).absolute()
                rel = os.path.relpath(target, root)
                if not rel.startswith("../") and (body := read(rel)):
                    return rel, body, name
        return "", "", ""

    callback = query_trace.resolver(imported)

    @lru_cache(None)
    def paths(file, hook, spec, literals=()):
        module, body, name = imported(file, {hook: spec}, hook)
        if not body:
            return {}
        declaration = re.search(r"export const " + re.escape(name) + r"\s*=\s*([^;]+)", body)
        if declaration:
            imports = parse_imports(body)
            calls = [imported(module, imports, fn) for fn in re.findall(r"\b\w+QueryOptions\b", declaration[1])]
        else:
            # Generated clients can expose an overloaded hook directly.
            # Cite its implementation, not one of the type signatures.
            symbol = "get" + name.removeprefix("use") + "QueryOptions"
            declaration = re.search(r"\bconst\s+queryOptions\s*=\s*" + re.escape(symbol) + r"\(", body)
            if not declaration:
                return callback(module, body, name, literals)
            header = body[body.rfind("export ", 0, declaration.start()):declaration.start()]
            if not re.match(r"export function " + re.escape(name) + r"\b", header):
                return {}
            calls = [(module, body, symbol)]
        results = {}
        for api_path, api, symbol in calls:
            if symbol.endswith("QueryOptions"):
                start = api.find("export const " + symbol.removesuffix("QueryOptions") + "Url ")
                if start >= 0:
                    end = api.find("export const ", start + 1)
                    block = api[start:end if end >= 0 else None]
                    match = re.search(r"""['"\x60](/[\w/-]+)""", block)
                    if match and not refuse_reason(match[1]):
                        # Verify the generated request chain when both call sites exist.
                        url_fn = symbol.removesuffix("QueryOptions") + "Url"
                        stem = symbol.removeprefix("get").removesuffix("QueryOptions")
                        request = stem[:1].lower() + stem[1:]
                        steps = [source_trace.step("hook", name, module, body.count("\n", 0, declaration.start()) + 1)]
                        for func, callee in ((symbol, request), (request, url_fn)):
                            pos = api.find("export const " + func + " ")
                            if pos < 0:
                                break
                            next_export = api.find("export const ", pos + 1)
                            call = api.find(callee + "(", pos, next_export if next_export >= 0 else len(api))
                            if call < 0:
                                break
                            steps.append(source_trace.step("client", callee, api_path, api.count("\n", 0, call) + 1))
                        steps.append(source_trace.step("client", match[1], api_path, api.count("\n", 0, start + match.start()) + 1,
                                                       "linked" if len(steps) == 3 else "inferred"))
                        results[match[1]] = steps
        return results
    @lru_cache(None)
    def parents(file, scope):
        # Find direct named imports, including aliases. Search the same
        # revision as the child, even for a base-revision comparison.
        rev = ch["base"] if before else ch["commit"] if ch.get("head") and ch["head"] == ch["commit"] else ""
        matches = ui_cache.search(root, ["-lzF", "-e", scope], ["*.tsx", "*.jsx"], revision=rev)
        found = []
        for path in matches:
            if not path or path == file or skip_reason(path):
                continue
            body = read(path)
            imports = parse_imports(body)
            for name, (_, symbol) in imports.items():
                if symbol == scope and imported(path, imports, name)[0] == file:
                    found.extend((path, body, el) for el in parse_tsx(body.encode()) if el.tag == name)
        return found

    def prop_path(file, scope, fields, used):
        # Cite a specific use. A reused component need not have the same
        # source everywhere. Never choose between resolved alternatives.
        if not scope:
            return {}
        # Require an actual data binding (rows = prop.items), excluding
        # secondary props like chart height, labels and event listeners.
        collections = {f.split("[]")[0] for f in fields if "[]." in f}
        if len(collections) != 1:
            return {}
        collection = collections.pop()
        dep = used.get(collection)
        if not dep:
            return {}
        binding = _text(dep.child_by_field_name("value"))
        member = re.fullmatch(r"(\w+)(?:\??\.\w+)+", binding)
        if not member or member[1] in used or refuse_reason(binding):
            return {}
        prop = member[1]
        params = re.search(r"\bfunction\s+" + re.escape(scope) + r"\s*\(\s*\{([^{}]*)\}", read(file))
        if not params or prop not in {p.strip() for p in params[1].split(",")}:
            return {}
        found = [c for site in parents(file, scope) if (c := via(scope, prop, site))]
        if len(found) != 1:
            return {}
        first = source_trace.step("client", binding, file, dep.start_point.row + 1)
        first["_collection"] = binding.rsplit(".", 1)[-1]
        return {url: [first, *trail] for url, trail in found[0].items()}

    def via(scope, prop, site):
        path, body, el = site
        if not el.component or "{..." in el.open_text or prop not in el.attrs:
            return {}
        value = el.attrs[prop].strip("{} ")
        defs = _index(body.encode())[0][el.component]
        trail = [source_trace.step("client", el.component + " → " + scope + "." + prop, path, el.start, "inferred")]
        seen = set()
        while value in defs and value not in seen:
            seen.add(value)
            node, destructured = defs[value]
            if destructured:
                break
            expr = _text(node.child_by_field_name("value"))
            hook = re.match(r"(use[A-Z]\w*)\(", expr) if node.child_by_field_name("value").type == "call_expression" else None
            if hook:
                spec = parse_imports(body).get(hook[1])
                if not spec:
                    break
                trail.append(source_trace.step("request", hook[1], path, node.start_point.row + 1))
                return {url: trail + steps for url, steps in paths(path, hook[1], spec).items()}
            # A conditional can change the field but both branches must
            # come from the same response object.
            branches = re.fullmatch(r"\w+\s*\?\s*(\w+)\??\.(\w+)\s*:\s*\1\??\.(\w+)", expr)
            member = re.fullmatch(r"(\w+)(?:\??\.\w+)*", expr)
            if branches:
                origin = branches[1]
                label = origin + "." + branches[2] + " or " + origin + "." + branches[3]
            elif member:
                origin, label = member[1], expr
            else:
                break
            if refuse_reason(label):
                break
            trail.append(source_trace.step("client", label, path, node.start_point.row + 1, "inferred"))
            if branches:
                trail[-1]["_branches"] = [branches[2], branches[3]]
            value = origin
        return {}

    paths.prop_path = prop_path
    paths.reexports = callback.reexports
    paths.read = read
    paths.imported = imported
    return paths


def direct_sources(root, ch, files):
    """Follow direct imports and re-exported hook definitions with the static UI resolver."""
    paths = _paths(root, ch, False)
    for file in sorted(set(files)):
        if not file.endswith((".tsx", ".ts", ".jsx", ".js")):
            continue
        imports = parse_imports(paths.read(file))
        for key in imports:
            path, body, name = paths.imported(file, imports, key)
            if not path:
                continue
            yield path
            if name.startswith("use") and "export " in body and " from " in body:
                for _, target, _, _ in paths.reexports(path, body, name):
                    yield target


def _helper_math(file, imports, paths, used):
    """Describe only simple arithmetic in directly called exported helpers."""
    for node in used.values():
        call = node.child_by_field_name("value")
        if not call or call.type != "call_expression":
            continue
        fn = _text(call.child_by_field_name("function"))
        if fn not in imports or fn.startswith("use") or fn in used:
            continue
        path, body, name = paths.imported(file, imports, fn)
        if not body or not re.fullmatch(r"[\w./-]+", path) or refuse_reason(path):
            continue
        tree = Parser(LANG_TSX).parse(body.encode())
        for export in tree.root_node.named_children:
            decl = export.child_by_field_name("declaration")
            if (export.type != "export_statement" or not decl or decl.type != "function_declaration"
                    or _text(decl.child_by_field_name("name")) != name or decl.has_error):
                continue
            stack = [decl.child_by_field_name("body")]
            while stack:
                expr = stack.pop()
                if expr.type in ("function_declaration", "function_expression", "class_declaration"):
                    continue
                stack.extend(reversed(expr.named_children))
                if expr.type not in ("ternary_expression", "binary_expression"):
                    continue
                compact = re.sub(r"\s+", "", _text(expr))
                maximum = re.fullmatch(r"([a-zA-Z_]\w*)&&\1>=([a-zA-Z_]\w*)\?\1:\2", compact)
                percent = re.fullmatch(r"100\*\(([a-zA-Z_]\w*)/([a-zA-Z_]\w*)\)", compact)
                diff = re.fullmatch(r"([a-zA-Z_]\w*)-([a-zA-Z_]\w*)", compact)
                if maximum:
                    math = f"Use {maximum[1]} if truthy and at least {maximum[2]}, otherwise {maximum[2]}"
                elif percent:
                    math = f"Percentage of {percent[1]} over {percent[2]}"
                elif diff and expr.parent.type == "return_statement":
                    math = f"Subtract {diff[2]} from {diff[1]}"
                else:
                    continue
                if not refuse_reason(math) and re.fullmatch(r"\w+", fn) and not refuse_reason(fn):
                    yield f"{fn} · {math} ({path}:{expr.start_point.row + 1})"


def _extract(file, text, paths):
    source = text.encode()
    defs, metrics = _index(source)
    imports = parse_imports(text)
    counts = Counter()
    result = {}
    for els, el, kind, title, line, expr, body in _widgets(source, metrics):
        scope = el.component
        key = (file, scope, kind, title)
        counts[key] += 1
        uid = hashlib.sha256(repr((key, counts[key])).encode()).hexdigest()[:16]
        used, fields, steps, code = _trace(expr, {**defs[""], **defs[scope]})
        # Localized chart labels are not a second source of numeric data.
        translations = {k for k, n in used.items() if re.match(
            r"use(?:Messages|Translation|Intl)\(", _text(n.child_by_field_name("value")))}
        used = {k: n for k, n in used.items() if k not in translations}
        fields = [f for f in fields if f not in translations]
        steps.extend(_helper_math(file, imports, paths, used))
        query = _query(els, el, defs, used, code)
        query_code = _text(query)
        hook = re.search(r"\b(use[A-Z]\w*)\(", query_code)
        sources = paths(file, hook[1], imports[hook[1]], query_trace.literals(query)) if hook and hook[1] in imports else {}
        client = {}
        for route, locations in sources.items():
            client[route] = [source_trace.step("request", hook[1], file, query.start_point.row + 1), *locations]
        for route in re.findall(r"""\b(?:fetch|axios\.get)\(\s*['"](/[\w/-]+)['"]""", query_code or code):
            if not refuse_reason(route):
                client[route] = [source_trace.step("request", route, file, query.start_point.row + 1 if query else line,
                                                    "inferred")]
        if not query and not client and fields:
            client = paths.prop_path(file, scope, fields, used)
        routes = sorted(client)
        options = [k + "=" + v for k, v in re.findall(r"""\b(limit|sort|grouping):\s*['"]?([\w-]+)""", query_code) if not refuse_reason(v)]
        refs = sorted({n.start_point.row + 1 for n in [*used.values(), query] if n})
        hosts = {e.component for e in els if e.tag == scope and e.component}
        row = dict(id=uid, hosts=sorted(hosts), label=title, component=scope, kind=kind, file=file, line=line,
                   fields=fields, steps=steps, routes=routes, options=options, refs=refs, hook=hook[1] if hook else "")
        row["meaning"] = describe(row)
        row["client"] = client
        signature = (body, code, query_code, routes, steps)
        result[uid] = row, signature
    return result


def describe(row):
    fields, steps = row["fields"], row["steps"]
    if not fields:
        return "The input could not be traced."
    if len(fields) == 1 and "[]." in fields[0]:
        collection, field = fields[0].split("[].", 1)
        source = f"{field} from each row in {collection}"
        if "Median of sorted values" in steps:
            return f"Calculates the median using {source}."
        if any(step.startswith("Sum of ") for step in steps):
            return f"Uses {source}. " + steps[0] + (" rounded for display." if "Round" in steps else ".")
        if "Group into bands" in steps:
            return f"Groups {source} into ranges."
        return f"Uses {source}."
    if row["kind"] == "table":
        return f"Shows data from {len(fields)} identified fields."
    return "Reads " + ", ".join(fields) + "."


def inspect(root, ch):
    return ui_cache.inspect(root.resolve(), ch, _inspect)


def _inspect(root, ch):
    old_paths, new_paths = _paths(root, ch, True), _paths(root, ch, False)
    rows, skipped = [], []
    for f in ch["files"]:
        file = f["path"]
        if not file.endswith((".tsx", ".jsx")) or skip_reason(file):
            continue
        path = root / file
        try:
            if path.resolve() != path or not path.is_relative_to(root) or f.get("binary"):
                skipped.append(file)
                continue
            old = _extract(file, change.base_text(root, ch, f) or "", old_paths)
            if f["status"] == "deleted":
                head = ""
            elif ch.get("head") and ch["head"] == ch["commit"]:
                head = change.base_text(root, {"base": ch["commit"]}, {"path": file})
                if head is None:
                    skipped.append(file)
                    continue
            else:
                head = path.read_text(errors="replace")
            new = _extract(file, head, new_paths)
            for uid in dict.fromkeys([*new, *old]):
                row, sig = new.get(uid) or old[uid]
                if uid in old and uid in new:
                    if sig == old[uid][1]:
                        continue
                    row["previous"] = {k: old[uid][0][k] for k in ("fields", "steps", "options", "routes", "line")}
                    row["status"] = "modified"
                else:
                    row["status"] = "added" if uid in new else "removed"
                rows.append(row)
        except (OSError, RecursionError, ValueError, change.ChangeError):
            skipped.append(file)
    source_trace.attach(root, ch, rows, skipped, lambda f, text: _extract(f, text, new_paths))
    for row in rows:
        row.pop("client", None)
    if not rows and not skipped:
        return {}
    report = {"elements": rows, "skipped": skipped}
    if question := review_question(rows):
        report["question"] = question
    return report


def review_question(rows):
    """Identify neighboring metrics that might describe different populations."""
    groups = defaultdict(list)
    for r in rows:
        if r["status"] == "removed" or r["kind"] != "metric" or not r["hook"]:
            continue
        limit = next((o[6:] for o in r["options"] if re.fullmatch(r"limit=\d+", o)), "")
        if limit:
            groups[r["file"], r["component"], r["hook"], limit].append(r)
    for (*_, limit), group in groups.items():
        direct = next((r for r in group if len(r["fields"]) == 1 and not r["steps"] and "[]" not in r["fields"][0]), None)
        sampled = next((r for r in group if any("[]" in f for f in r["fields"])), None)
        if direct and sampled:
            return (f'{direct["label"]} reads {direct["fields"][0]}. {sampled["label"]} uses returned rows '
                    f'from a query limited to {limit}. Should both metrics cover the same population?')
    return ""


def summary(report, *, compact=False):
    """Bounded PR preview. Never put arbitrary source or Markdown into the managed block."""
    rows = report.get("elements", [])
    if not rows:
        return ["", "UI trace incomplete · files skipped"] if report.get("skipped") else []
    counts = Counter(r["kind"] for r in rows)
    amounts = ", ".join(f"{n} {kind}{'s' if n != 1 else ''}" for kind, n in counts.items())
    title = "UI impact" if any(r["status"] == "affected" for r in rows) else "UI changes"
    lines = ["", f"**{title}** · {amounts}"]
    question = "" if compact else report.get("question")
    if question:
        lines += ["", re.sub(r"[^\w .?()/-]", " ", question)]
    if report.get("skipped"):
        skipped = len(report["skipped"])
        lines += ["", f"Partial scan · {skipped} {'file' if skipped == 1 else 'files'} skipped"]
    if compact:
        return lines
    lines += ["", "<details><summary>Inspect data sources</summary>", ""]
    described = set()
    for r in rows[:8]:
        label = re.sub(r"[^\w .()-]", " ", r["label"])
        fields = ", ".join(r["fields"])[:120] or "unresolved"
        fresh = [s for s in r["steps"] if (r["file"], r["component"], s) not in described]
        described.update((r["file"], r["component"], s) for s in fresh)
        facts = [f"Inputs \x60{fields}\x60", *fresh, *r["options"]]
        tables = sorted({s["label"] for path in r.get("lineage", []) for s in path["steps"]
                         if s["kind"] == "table" and re.fullmatch(r"[\w.]{1,80}", s["label"])})
        if tables:
            facts.append("Possible tables \x60" + ", ".join(tables[:3]) + "\x60")
        if r["hook"]:
            facts.append(f"\x60{r['hook']}\x60")
        lines.append(f"- **{label}** ({r['status']} {r['kind']}) · " + " · ".join(facts))
    if len(rows) > 8:
        lines.append(f"- {len(rows)-8} more in \x60codecop view\x60")
    lines += ["", "Static inference. Run \x60codecop view\x60 on the branch for source lines and possible API paths.", "", "</details>"]
    return lines
