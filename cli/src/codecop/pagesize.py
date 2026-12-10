"""How many items a framework's list action returns, read from the code: its page size, or every row when nothing pages.

Django REST framework: a ViewSet's (or ListAPIView's) list runs its serializer once per row of get_queryset(). The rows
it returns are one page when the view sets a `pagination_class` with a `page_size`, or the project's REST_FRAMEWORK
settings set DEFAULT_PAGINATION_CLASS (with PAGE_SIZE); with neither (or `pagination_class = None`) every row is
returned. A view that overrides `list` or slices its queryset is left to the other sources (None).

A serializer nested with many=True runs once per row of its relation, for every row its parent serializes: per request,
as many items as the list views that serialize the parent return (`drf_nested`).

Each answer is (page size or None for every row, the words, the `path:line` that shows it).
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

_CLASS = re.compile(r"(?m)^class\s+(\w+)\s*\(([^)]*)\)\s*:")
_VIEW_PAGINATION = re.compile(r"(?m)^\s+pagination_class\s*=\s*([\w.]+)")
_PAGE_SIZE = re.compile(r"(?m)^\s+page_size\s*=\s*(\d+)")
_GLOBAL_CLASS = re.compile(r"""["']DEFAULT_PAGINATION_CLASS["']\s*:\s*(None|["'][\w.]+["'])""")
_GLOBAL_SIZE = re.compile(r"""["']PAGE_SIZE["']\s*:\s*(\d+)""")
_SLICED = re.compile(r"\[\s*\d*\s*:\s*\d+\s*\]")
_SERIALIZER = re.compile(r"(?m)^\s+serializer_class\s*=\s*(\w+)")
_LISTS = re.compile(r"\bModelViewSet\b|\bReadOnlyModelViewSet\b|\bList\w*APIView\b|\bListModelMixin\b")
_SKIP = {".git", "node_modules", ".venv", "venv", "site-packages", "__pycache__", ".codecop"}
MAX_FILES = 5000


def _class_body(text: str, name: str) -> str:
    """The text of top-level class `name`, up to the next top-level statement."""
    for m in _CLASS.finditer(text):
        if m.group(1) == name:
            rest = text[m.end():]
            end = re.search(r"(?m)^\S", rest)
            return rest[:end.start()] if end else rest
    return ""


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _py_files(root: Path):
    n = 0
    for p in root.rglob("*.py"):
        if _SKIP & set(p.relative_to(root).parts):
            continue
        n += 1
        if n > MAX_FILES:
            return
        yield p


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


@lru_cache(maxsize=8)
def _project(root: str):
    """The REST_FRAMEWORK settings (text, path:line), the page_size of every pagination class of the project with its
    line, its classes that set a pagination class or their own list (a view inheriting one is not settled here), and
    its view classes by the serializer they set ({serializer: [(file, view, line)]}), and its serializers' bodies. Read once."""
    settings, sizes, own, views, bodies = [], {}, set(), {}, {}
    for p in _py_files(Path(root)):
        t = _read(p)
        rel = p.relative_to(root).as_posix()
        if "REST_FRAMEWORK" in t:
            settings.append((t, f"{rel}:{_line(t, t.find('REST_FRAMEWORK'))}"))
        if "page_size" in t or "pagination_class" in t or "def list(" in t or "serializer_class" in t or "Serializer" in t:
            for m in _CLASS.finditer(t):
                body = _class_body(t, m.group(1))
                if m.group(1).endswith("Serializer"):
                    bodies[m.group(1)] = body
                size = _PAGE_SIZE.search(body)
                if size:
                    sizes.setdefault(m.group(1), (int(size.group(1)), f"{rel}:{_line(t, m.end() + size.start())}"))
                if _VIEW_PAGINATION.search(body) or re.search(r"(?m)^\s+def list\(", body):
                    own.add(m.group(1))
                ser = _SERIALIZER.search(body)
                if ser:
                    views.setdefault(ser.group(1), []).append((rel, m.group(1), _line(t, m.start()), _LISTS.search(m.group(2)) is not None))
    return tuple(settings), sizes, frozenset(own), views, bodies


def drf_list(root, loop: dict | None) -> tuple[int | None, str, str] | None:
    """(page size, basis, path:line) for a DRF list action that pages, (None, basis, path:line) for one that returns
    every row; None when the loop is not a DRF list action or the code does not settle it."""
    if not root or not loop or loop.get("form") != "framework" or "list action" not in str(loop.get("kind_basis") or ""):
        return None
    return _view(Path(root), str(loop.get("file") or ""), str(loop.get("function") or ""), int(loop.get("line") or 0))


def _view(root: Path, rel: str, name: str, line: int = 0) -> tuple[int | None, str, str] | None:
    text = _read(root / rel)
    body = _class_body(text, name)
    if "rest_framework" not in text or not body or re.search(r"(?m)^\s+def list\(", body) or _SLICED.search(body):
        return None
    head = next((m for m in _CLASS.finditer(text) if m.group(1) == name), None)
    here = f"{rel}:{_line(text, head.start()) if head else line or 1}"
    view = _VIEW_PAGINATION.search(body)
    settings, sizes, own, _, _ = _project(str(root))
    bases = {b.strip().split(".")[-1] for m in _CLASS.finditer(text) if m.group(1) == name for b in m.group(2).split(",")}
    if not view and bases & own:
        return None
    size = next(((int(m.group(1)), at) for t, at in settings for m in [_GLOBAL_SIZE.search(t)] if m), None)
    if view and view.group(1) == "None":
        return None, f"{name} sets pagination_class = None: the list returns every row", here
    if view:
        cls = view.group(1).split(".")[-1]
        if cls in sizes:
            return sizes[cls][0], f"{cls}.page_size {sizes[cls][0]}", sizes[cls][1]
        return (size[0], f"PAGE_SIZE {size[0]} with {cls}", size[1]) if size else None
    globals_ = [(m.group(1), at) for t, at in settings for m in [_GLOBAL_CLASS.search(t)] if m]
    if any(g != "None" for g, _ in globals_):
        return (size[0], f"the REST_FRAMEWORK PAGE_SIZE {size[0]}", size[1]) if size else None
    at = settings[0][1] if settings else here
    return None, f"no pagination: neither the REST_FRAMEWORK settings ({at}) nor the view ({here}) set a pagination class, so the list returns every row", at


def drf_nested(root, loop: dict | None) -> tuple[int | None, str, str] | None:
    """For a serializer nested with many=True in a parent serializer: what the list views that serialize the parent
    (directly, or nested once more in another serializer) return per request. None unless every such view settles it."""
    if not root or not loop or loop.get("form") != "framework" or "nested as" not in str(loop.get("kind_basis") or ""):
        return None
    root = Path(root)
    parent = str(loop.get("function") or "")
    _, _, _, views, bodies = _project(str(root))
    users = list(views.get(parent) or [])
    for ser, vs in views.items():       # the parent nested once more, in a serializer a view sets
        if ser != parent and re.search(rf"\b{re.escape(parent)}\(", bodies.get(ser) or ""):
            users.extend(vs)
    if not users or not all(lists for _, _, _, lists in users):     # a view of one object: its relation's size is not said
        return None
    got = [_view(root, rel, name, line) for rel, name, line, _ in users]
    if any(g is None for g in got):
        return None
    if any(g[0] is None for g in got):
        g = next(g for g in got if g[0] is None)
        return None, f"{parent} is serialized by {len(got)} list view(s) and one returns every row: {g[1]}", g[2]
    g = max(got, key=lambda x: x[0])
    return g[0], f"{parent} is serialized per page of {len(got)} list view(s): {g[1]}", g[2]
