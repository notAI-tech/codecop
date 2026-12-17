"""Static partial traces for Rust per-entity set → histogram → JSON map projections."""
from pathlib import Path
import re

from .backend_trace import _line, _projection, _step, _text, _walk


def _code(node):
    # Match local patterns only on code, preserving lines for citations.
    raw = bytearray(node.text)
    for n in _walk(node):
        if n.type in ("line_comment", "block_comment", "string_literal", "raw_string_literal"):
            start = n.start_byte - node.start_byte
            raw[start:start + len(n.text)] = re.sub(rb"[^\n]", b" ", n.text)
    return raw.decode("utf-8", "replace")


def _cite(path, fn, code, match, label, kind="calculation"):
    return _step(kind, path, _line(fn) + code.count("\n", 0, match.start()), label, "inferred")


def _method(tree, owner, method):
    methods = [n for impl in tree.named_children if impl.type == "impl_item" and impl.child_by_field_name("body")
               and _text(impl.child_by_field_name("type")) == owner
               for n in impl.child_by_field_name("body").named_children
               if n.type == "function_item" and _text(n.child_by_field_name("name")) == method]
    if len(methods) == 1:
        return methods[0]


def _query(path, loader, field, column):
    """A joined async branch yielding the selected input field."""
    code = _code(loader)
    join = re.search(r"let\s*\(([\w,()\s]+)\)\s*=\s*tokio::join!\(([\w,\s]+)\)", code)
    if not join or not re.search(rf"\b{field}:\s*\w+\({field}\s*,", code[join.end():]):
        return []
    names, futures = [re.findall(r"\w+", re.sub(r"\([^()]*\)", "_", part)) for part in join.groups()]
    if names.count(field) != 1 or len(names) != len(futures) or futures[names.index(field)] != field:
        return []
    blocks = [n for n in loader.child_by_field_name("body").named_children if n.type == "let_declaration"
              and _text(n.child_by_field_name("pattern")) == field]
    if len(blocks) != 1:
        return []
    block = blocks[0]
    text = _code(block)
    sql = re.search(r"let\s+(\w+)\s*=\s*format!\(", text)
    if not sql:
        return []
    call = re.search(rf"let\s+(\w+)\s*=\s*[\w.\s]+\.query\(&{sql[1]}\)", text)
    if not call or sql.start() >= call.start() or not re.search(rf"Ok\(Some\({call[1]}\)\)\s*}};\s*$", text):
        return []
    literals = [n for n in _walk(block) if n.type == "raw_string_literal"]
    if len(literals) != 1:
        return []
    literal = literals[0]
    if not _text(block)[sql.end():].lstrip().startswith(_text(literal)):
        return []
    content = re.fullmatch(r'r(#*)"(.*)"\1', _text(literal), re.S)
    if not content:
        return []
    rows = _projection(path, content[2].splitlines(), {column}, _line(literal) - 1)
    if not any(s["kind"] == "table" for s in rows):
        return []
    return [_cite(path, loader, code, join, field, "function"),
            _cite(path, block, text, call, field + " (one contributing source)", "query"), *rows]


def _inputs(loader, path, collector, tree, item, entity, dates):
    code = _code(collector)
    # Vec of per-entity state initialized in this collector.
    init = re.search(rf"let mut {item}\s*=\s*vec!\[{entity}::default\(\);", code)
    if not init or not re.search(rf"\b{item}\s*,", code[init.end():]):
        return []
    structures = [node for node in tree.named_children if node.type == "struct_item"
                  and _text(node.child_by_field_name("name")) == entity]
    if len(structures) != 1:
        return []
    definition = _code(structures[0])
    distinct = re.search(rf"\b{dates}:\s*(?:BTreeSet|HashSet)<", definition)
    if not distinct:
        return []
    for loop in _walk(collector.child_by_field_name("body")):
        if loop.type != "for_expression":
            continue
        text = _code(loop)
        rows = re.match(r"for (\w+) in (\w+)\.(\w+)\.iter\(\)\.flatten\(\)", text)
        if not rows:
            continue
        row, arg, field = rows.groups()
        if not re.search(rf"\b{arg}:\s*&\w+", _text(collector.child_by_field_name("parameters"))):
            continue
        key = re.search(rf"let Some\((\w+)\)\s*=\s*(\w+)\({row}\.\w+,\s*{row}\.(\w+),\s*{row}\.\w+\)", text)
        if not key:
            continue
        call = re.search(rf"{item}\[(\w+)\]\.(\w+)\(\w+,\s*{key[1]},", text)
        if not call or key.start() > call.start():
            continue
        method = _method(tree, entity, call[2])
        if not method:
            continue
        param = re.search(r"\(\s*(\w+),\s*\w+\):", _text(method.child_by_field_name("parameters")))
        insert = param and re.search(rf"self\.{dates}\.insert\({param[1]}\)", _code(method))
        if not insert:
            continue
        query = _query(*loader, field, key[3])
        if query:
            return [_cite(path, structures[0], definition, distinct, f"{entity}.{dates} is a set"),
                    _cite(path, method, _code(method), insert, f"{entity}.{dates} ← distinct {param[1]}"),
                    _cite(path, loop, text, call, f"{item}[{call[1]}].{call[2]}", "function"),
                    _cite(path, loop, text, key, f"{key[1]} ← {key[2]} using {field}.{key[3]}"), *query]
    return []


def _aggregate(loader, path, collector, summarize, branch, collection, fields):
    tree = collector.parent
    output = _text(collector.child_by_field_name("return_type"))
    owner = re.fullmatch(r"(?:\w+::)?Result<(\w+)>", output)
    summary = owner and _method(tree, owner[1], summarize)
    if not summary:
        return []
    code = _code(summary)
    init = re.search(rf"let {branch} = self\.(\w+)\(", code)
    project = re.search(rf"\b{branch}:\s*{branch}\.(\w+)\(", code)
    builder = init and _method(tree, owner[1], init[1])
    if not project or not builder or init.start() >= project.start():
        return []
    metric = _text(builder.child_by_field_name("return_type"))
    if not re.fullmatch(r"\w+", metric):
        return []
    contract = _method(tree, metric, project[1])
    add = re.search(r"(\w+)\.(\w+)\(&self\.(\w+)\[\w+\],", _code(builder))
    update = add and _method(tree, metric, add[2])
    if not contract or not update or not re.search(rf"let mut {add[1]} = {metric}::new\(", _code(builder)):
        return []
    if not re.search(rf"\b{add[1]}\s*}}\s*$", _code(builder)):
        return []
    projection = re.search(rf"\b{collection}:\s*self\s*\.(\w+)\s*\.iter\(\)\s*"
                           r"\.map\(\|\((\w+), &(\w+)\)\| \w+ \{\s*\w+: [^,]+,\s*\3,", _code(contract))
    if not projection or projection[3] not in fields:
        return []
    counter, _, value = projection.groups()
    increment = re.search(r"for &(\w+) in &(\w+)\.(\w+) \{\s*"
                          rf"\*self\.{counter}\.entry\(\1\)\.or_default\(\) \+= 1;", _code(update))
    if not increment:
        return []
    entity = re.search(rf"\b{increment[2]}: &(\w+)", _text(update.child_by_field_name("parameters")))
    if not entity:
        return []
    inputs = _inputs(loader, path, collector, tree, add[3], entity[1], increment[3])
    return [_cite(path, summary, code, init, f"{branch} ← {init[1]}"),
            _cite(path, summary, code, project, f"{branch}.{project[1]}", "function"),
            _cite(path, contract, _code(contract), projection, f"{collection}[].{value} ← {metric}.{counter}"),
            _cite(path, builder, _code(builder), add, f"{metric}.{add[2]} per {add[3]} entry"),
            _cite(path, update, _code(update), increment, f"{counter} ← +1 per {increment[1]} in {increment[2]}.{increment[3]}"),
            *inputs]


def trace_aggregate(source, origin, collection, branches, fields):
    path = Path(origin["file"])
    fn = source.parse(path)[0][origin["label"]][0]
    code = _code(fn)
    for branch in branches:
        if not re.fullmatch(r"\w+", branch) or not re.fullmatch(r"\w+", collection):
            continue
        output = re.search(rf"\b{branch}:\s*(\w+)\.{branch}\b", code)
        summary = output and re.search(rf"let (?:mut )?{output[1]} = (\w+)\.(\w+)\(", code)
        if not summary:
            continue
        collect = re.search(rf"let {summary[1]} = ([\w:]+)\(&?\w+, &(\w+),", code)
        if not collect:
            continue
        load = re.search(rf"let {collect[2]} = ([\w:]+)\(", code)
        if not load or load.start() >= collect.start() or collect.start() >= summary.start() or summary.start() >= output.start():
            continue
        loader = source.resolve(path, load[1].split("::"))
        collector = source.resolve(path, collect[1].split("::"))
        if loader and collector and loader[1].child_by_field_name("body"):
            rows = _aggregate(loader, *collector, summary[2], branch, collection, fields)
            if rows:
                return [_cite(path, fn, code, output, branch + " (partial branch)"),
                        _cite(path, fn, code, summary, summary[2], "function"),
                        _cite(path, fn, code, collect, collect[1], "function"),
                        _cite(path, fn, code, load, load[1], "function"), *rows]
    return []
