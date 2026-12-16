"""Observe test definitions at both ends of a work session. No collection, imports or builds.

The local snapshot contains only short hashes of declaration names and bodies.
Match by name first (edits and file moves), then by body (renames). A checkout
measures all writers together, and a parameterized declaration counts once.
"""

from __future__ import annotations

import base64
from collections import Counter
from functools import lru_cache
import hashlib
import importlib
import os
from pathlib import Path
import re
import stat
import subprocess
import time

_MAX_BYTES = 16 << 20
_MAX_TESTS = 12000
_KINDS = {"python": "function_definition", "typescript": "call_expression", "go": "function_declaration",
          "java": "method_declaration", "rust": "function_item"}
_JS = re.compile(rb"(?:it|test|specify)(?:\.(?:skip|only|concurrent|todo|fails))*")


@lru_cache(maxsize=8)
def _syntax(lang, jsx):
    from tree_sitter import Language, Query
    module = importlib.import_module("tree_sitter_" + lang)
    if lang == "typescript":
        language = Language(module.language_tsx() if jsx else module.language_typescript())
    else:
        language = Language(module.language())
    return language, Query(language, f"({_KINDS[lang]}) @definition")


def _definition(lang, node):
    if lang == "typescript":
        call = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if not call or not args:
            return
        if call.type == "call_expression":  # test.each(rows)(title, body)
            factory = call.child_by_field_name("function")
            if not factory or not factory.text.endswith(b".each") or not _JS.fullmatch(factory.text[:-5]):
                return
        elif not _JS.fullmatch(call.text):
            return
        parts = [c for c in args.named_children if c.type != "comment"]
        if len(parts) >= 2 and parts[0].type in ("string", "template_string"):
            return parts[0].text, parts[-1].text
        return
    name = node.child_by_field_name("name")
    body = node.child_by_field_name("body")
    if not name or not body:
        return
    if lang == "python":
        if not name.text.startswith(b"test"):
            return
        parent = node.parent.parent if node.parent.type == "decorated_definition" else node.parent
        if parent.type != "module" and not (parent.type == "block" and parent.parent.type == "class_definition"):
            return
    if lang == "go" and (not re.match(rb"Test(?:[^a-z]|$)", name.text)
                         or not re.search(rb"\*\s*(?:\w+\.)?T\b", node.child_by_field_name("parameters").text)):
        return
    if lang == "java" and not re.search(rb"@(?:[\w.]+\.)?(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b",
                                        node.children[0].text):
        return
    if lang == "rust":
        prev = node.prev_named_sibling
        while prev and prev.type in ("attribute_item", "line_comment", "block_comment"):
            if prev.type == "attribute_item" and re.match(rb"#\[\s*(?:\w+::)*test\b", prev.text):
                break
            prev = prev.prev_named_sibling
        else:
            return
    return name.text, body.text


def _source(root, rel):
    path = root / rel
    if path.resolve() != path:
        return b""  # symlinks, including a replaced parent directory
    try:
        info = path.stat()
    except FileNotFoundError:
        return b""  # tracked deletion
    if not stat.S_ISREG(info.st_mode):
        return b""
    if info.st_size > 1 << 20:
        raise ValueError("large test file")
    with path.open("rb") as stream:
        return stream.read((1 << 20) + 1)


def _capture(root):
    from tree_sitter import Parser, QueryCursor
    from .discover import LANG_BY_EXT, SKIP_DIRS
    from .proofs.items import is_test

    root = root.resolve()
    deadline = time.monotonic() + 4
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    listing = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), "ls-files", "-z",
                              "--cached", "--others", "--exclude-standard"], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True).stdout
    if len(listing) > 4 << 20:
        return None
    data = bytearray()
    size = 0
    supported = False
    for raw in sorted(set(listing.split(b"\0"))):
        if time.monotonic() > deadline:
            return None
        path = os.fsdecode(raw)
        parts = path.split("/")
        if any(part in SKIP_DIRS or part.lower().startswith(".env") or part == ".." for part in parts):
            continue
        ext = os.path.splitext(path)[1].lower()
        lang = LANG_BY_EXT.get(ext)
        if lang not in _KINDS:
            if (lang or ext in (".cs", ".php", ".scala", ".swift")) and is_test(path):
                return None
            continue
        supported = True
        if lang == "go" and not path.endswith("_test.go"):
            continue
        if lang != "rust" and not is_test(path):
            continue
        src = _source(root, path)
        size += len(src)
        if size > _MAX_BYTES or b"\x00" in src:
            return None
        if not src or (lang == "rust" and b"test" not in src):
            continue
        language, query = _syntax(lang, ext in (".jsx", ".tsx", ".js"))
        tree = Parser(language).parse(src)
        if tree.root_node.has_error:
            return None
        for node in QueryCursor(query).captures(tree.root_node).get("definition", []):
            pair = _definition(lang, node)
            if pair:
                for value in pair:
                    data.extend(hashlib.blake2b(value, digest_size=8).digest())
                if len(data) > 16 * _MAX_TESTS:
                    return None
    return {"v": 1, "hashes": base64.b64encode(data).decode("ascii"), "supported": supported}


def baseline(root: Path) -> dict | None:
    """Local only. Never include this snapshot in a shared report."""
    try:
        return _capture(root)
    except (OSError, subprocess.SubprocessError, ValueError, ImportError, RuntimeError):
        return None


def _pairs(snapshot):
    if snapshot["v"] != 1:
        raise ValueError("incompatible test baseline")
    data = base64.b64decode(snapshot["hashes"], validate=True)
    if len(data) % 16:
        raise ValueError("invalid test baseline")
    return Counter((data[i:i + 8], data[i + 8:i + 16]) for i in range(0, len(data), 16))


def added(root: Path, baseline: dict | None) -> int | None:
    """Count new test declarations, independent of whether or how often they ran."""
    if not baseline:
        return None
    try:
        current = _capture(root)
        if current is None or not (baseline["supported"] or current["supported"]):
            return None
        before, after = _pairs(baseline), _pairs(current)
        removed, new = before - after, after - before
        # Preserve multiplicity for identical names in different files or suites.
        names = Counter(n for n, _ in removed.elements())
        unmatched = []
        bodies = Counter()
        for name, body in new.elements():
            if names[name]:
                names[name] -= 1
            else:
                unmatched.append(body)
        for name, body in removed.elements():
            if names[name]:
                bodies[body] += 1
                names[name] -= 1
        return sum((Counter(unmatched) - bodies).values())
    except (OSError, subprocess.SubprocessError, ValueError, ImportError, RuntimeError, KeyError, TypeError):
        return None
