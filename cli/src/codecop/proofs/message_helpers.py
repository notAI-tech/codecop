"""Bounded lookups for named TypeScript imports used directly in a UI error."""
import json
import os
import re
from pathlib import Path


def _read(root, rel):
    path = root / rel
    if not path.is_relative_to(root) or any(x.startswith(".") for x in path.relative_to(root).parts):
        return
    if path.resolve() == path and path.is_file() and path.stat().st_size <= 128_000:
        return path.read_bytes()


def _module(root, rel, spec):
    if spec.startswith("."):
        return Path(os.path.normpath(Path(rel).parent / spec))
    if spec.startswith("@/"):
        for directory in Path(rel).parents:
            raw = _read(root, directory / "tsconfig.json")
            if raw:
                # tsconfig is JSON with comments. Keep quoted aliases and glob patterns intact.
                text = re.sub(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/',
                              lambda m: m[0] if m[0].startswith('"') else " ", raw.decode(), flags=re.S)
                cfg = json.loads(text)["compilerOptions"]
                targets = cfg["paths"]["@/*"]
                if len(targets) == 1 and targets[0].endswith("/*"):
                    return directory / cfg.get("baseUrl", ".") / targets[0][:-1] / spec[2:]
                break


def forwards(root, rel, program, call, cache):
    """Prove one direct return of the error parameter, without evaluating a helper."""
    name = call.child_by_field_name("function")
    args = call.child_by_field_name("arguments")
    if not name or name.type != "identifier" or not args or not args.named_children:
        return False
    if not re.fullmatch(rb"(?:err(?:or)?|e|ex)", args.named_children[0].text):
        return False
    if name.text not in cache and len(cache) < 12:
        cache[name.text] = _lookup(root, rel, program, name.text)
    return cache.get(name.text, False)


def _binding(node, kind, local):
    from ..discover.base import walk_tree
    for spec in walk_tree(node):
        if spec.type != kind or spec.text.startswith(b"type "):
            continue
        name = spec.child_by_field_name("name")
        if name and (spec.child_by_field_name("alias") or name).text == local:
            return name.text


def _exports(root, rel, source, name, follow=True):
    """Resolve one explicit named re-export. Skip ambiguous wildcard exports and cycles."""
    from tree_sitter import Parser
    from ..discover.typescript import LANG_TS

    mod = _module(root, rel, source.text[1:-1].decode())
    if not mod or mod.suffix or mod.is_absolute() or any(part.startswith(".") for part in mod.parts):
        return
    for path in (mod.with_suffix(".ts"), mod / "index.ts"):
        data = _read(root, path)
        if data is not None:
            break
        if (root / path).resolve() != root / path or (root / path).exists():
            return
    else:
        return
    for export in Parser(LANG_TS).parse(data).root_node.named_children:
        if export.type != "export_statement" or export.has_error or len(export.text) > 3000:
            continue
        if export.text.startswith((b"export type ", b"export default ")):
            continue
        origin = export.child_by_field_name("source")
        if follow and origin:
            original = _binding(export, "export_specifier", name)
            if original:
                yield from _exports(root, path, origin, original, follow=False)
        decl = export.child_by_field_name("declaration")
        if decl and decl.type == "lexical_declaration":
            decl = decl.named_children[0]
        ident = decl and decl.child_by_field_name("name")
        if ident and ident.text == name:
            yield decl.child_by_field_name("value") or decl


def _lookup(root, rel, program, name):
    from ..discover.base import walk_tree

    try:
        for imp in program.named_children:
            if imp.type != "import_statement" or imp.end_byte - imp.start_byte > 2048 or imp.text.startswith(b"import type "):
                continue
            source = imp.child_by_field_name("source")
            original = _binding(imp, "import_specifier", name)
            if not source or not original:
                continue
            for fn in _exports(root, rel, source, original):
                params = fn.child_by_field_name("parameters")
                body = fn.child_by_field_name("body")
                if not params or not params.named_children or not body:
                    return False
                param = re.fullmatch(rb"(\w+)\s*:\s*(unknown|Error)", params.named_children[0].text)
                if not param:
                    return False
                for node in walk_tree(body):
                    if node.type != "return_statement" or not node.named_children:
                        continue
                    parent = node.parent
                    while parent and parent != body and parent.type in ("if_statement", "statement_block"):
                        parent = parent.parent
                    if parent == body and node.named_children[0].text == param[1] + b".message":
                        return True
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError, IndexError):
        return False
    return False
