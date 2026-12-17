"""Link literal UI paths to Rust HTTP entry points in the existing caller graph."""
from __future__ import annotations

import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from . import change, reach, ui_cache


def _candidates(root: Path, paths: set[str]) -> list[str]:
    # Search the working tree, including new files but respecting Git ignores. The
    # literal hit is only a prefilter. The graph must recognize the actual route.
    try:
        candidates = ui_cache.search(root, ["-lzF", "-f", "-"], ["*.rs"],
                                     patterns="\n".join(sorted(paths)).encode())
    except (OSError, change.ChangeError):
        return []
    files = []
    for rel in candidates:
        path = root / rel
        try:
            if path.is_relative_to(root) and path.resolve() == path and path.is_file():
                files.append(rel)
        except (OSError, RuntimeError):
            continue
    return files


def _literal_line(tree, fn, path):
    """The graph anchors an attribute on the function. Cite the preceding path itself."""
    if tree is None:
        return None
    decl = tree.root_node.named_descendant_for_byte_range(fn.sb, fn.eb)
    attr = decl.prev_sibling if decl else None
    while attr and attr.type in ("attribute_item", "line_comment", "block_comment"):
        if attr.type == "attribute_item":
            raw = attr.text
            start = raw.find(f'"{path}"'.encode())
            if start >= 0:
                return attr.start_point.row + 1 + raw.count(b"\n", 0, start)
        attr = attr.prev_sibling
    return None


def resolve(root: Path, routes: list[str]) -> dict[str, list[dict]]:
    """Exact route matches only. With no client verb available, competing handlers stay unresolved."""
    root = root.resolve()
    result = {route: [] for route in routes}
    paths = {r for r in routes if re.fullmatch(r"/[\w/.-]*", r)}
    if not paths:
        return result
    files = _candidates(root, paths)
    graph = reach._graph(root, files) if files else None
    if not graph:
        return result
    ix, langs, entries, _ = graph
    rust = langs.get("rust")
    if rust is None:
        return result
    registered = {fn.id for e in ix.entries if e.tag == "routes!" and not getattr(e.decl, "test", False)
                  for fn in e.targets}

    @lru_cache(None)
    def syntax(file):
        try:
            return rust.parser.parse((root / file).read_bytes())
        except OSError:
            return None

    matches = defaultdict(dict)
    for entry in entries:
        if entry.kind != "http" or entry.path not in paths:
            continue
        for fn in entry.targets:
            if fn.test or not re.fullmatch(r"\w+", fn.name):
                continue
            line = entry.line
            confidence = "linked"
            if rust.http_attr.get(fn.id) is entry:
                line = _literal_line(syntax(fn.file), fn, entry.path) or entry.line
                # An OpenAPI declaration alone need not be wired to the running router.
                if fn.id not in registered:
                    confidence = "inferred"
            matches[entry.path][fn.id] = [
                dict(kind="route", file=entry.file, line=line, label=entry.name, confidence=confidence),
                dict(kind="handler", file=fn.file, line=fn.start, label=fn.name, confidence=confidence),
            ]
    for path, handlers in matches.items():
        if len(handlers) == 1:
            result[path] = next(iter(handlers.values()))
    return result
