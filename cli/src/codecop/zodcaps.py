"""The text cap a TypeScript or JavaScript HTTP entry point's request states through a zod schema (context.body_caps).

An entry point whose route statement names a zod schema (a validation middleware `validate(schema)`, Hono's
`zValidator('json', schema)`, any argument that is a zod schema) is capped when every text field of that schema has a
`.max(N)` or `.length(N)`: the largest N is the most characters any text of the request can hold. A text field with no
max (a string, a string in an array or record, `z.any()`, `z.unknown()`, a passthrough object) leaves the cap open, said
with the field. Schemas built from another (`.partial()`, `.extend({...})`, `.merge(other)`, `.pick`, `.omit`, `.strict()`)
and schemas used as a field are followed, in the file or through a relative import.
"""

from __future__ import annotations

import re
from pathlib import Path

_EXT = (".ts", ".tsx", ".mts", ".cts", ".js", ".mjs", ".cjs", ".jsx")
_IDENT = re.compile(r"\b([A-Za-z_$][\w$]*)\b")
_STRING = re.compile(r"\bz\s*\.\s*(?:coerce\s*\.\s*)?string\s*\(")
_OPEN = re.compile(r"\bz\s*\.\s*(?:any|unknown|record)\s*\(|\.\s*passthrough\s*\(")
_CAP = re.compile(r"^\s*\.\s*(?:max|length)\s*\(\s*(\d[\d_]*)")
_CALL = re.compile(r"^\s*\.\s*[A-Za-z_$][\w$]*\s*\(")


def _read(root: Path, rel: str) -> str:
    from .context import _read as read
    return read(Path(root), rel)


def _balanced(text: str, start: int) -> int:
    """The index just past the expression that starts at `start`: to the first `;` or line end at depth 0 after it."""
    depth, i, quote = 0, start, ""
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                return i
        elif depth == 0 and (c == ";" or (c == "\n" and not re.match(r"\s*\.", text[i + 1:i + 200]))):
            return i
        i += 1
    return i


def _close(text: str, open_at: int) -> int:
    """The index just past the bracket that closes the one at `open_at`."""
    depth, quote, i = 0, "", open_at
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def _module(root: Path, rel: str, spec: str) -> str | None:
    if not spec.startswith("."):
        return None
    base = (Path(rel).parent / spec).as_posix()
    stem = re.sub(r"\.(?:m?js|cjs|jsx)$", "", base)
    for cand in [base, *(stem + e for e in _EXT), *(f"{stem}/index{e}" for e in _EXT)]:
        norm = Path(cand).as_posix()
        parts: list[str] = []
        for p in norm.split("/"):
            if p == "..":
                if parts:
                    parts.pop()
            elif p not in (".", ""):
                parts.append(p)
        rel2 = "/".join(parts)
        if (Path(root) / rel2).is_file():
            return rel2
    return None


def definition(root: Path, rel: str, name: str, depth: int = 0) -> tuple[str, str, int] | None:
    """(file, expression text, line) of `name`'s `const name = ...` in `rel` or the module it is imported from."""
    text = _read(root, rel)
    if not text:
        return None
    m = re.search(rf"(?:^|\n)\s*(?:export\s+)?(?:const|let|var)\s+{re.escape(name)}\s*(?::[^=\n]+)?=\s*", text)
    if m:
        end = _balanced(text, m.end())
        return rel, text[m.end():end], text.count("\n", 0, m.end()) + 1
    if depth > 3:
        return None
    for imp in re.finditer(r"import\s*(?:type\s+)?\{([^}]*)\}\s*from\s*['\"]([^'\"]+)['\"]", text):
        for part in imp.group(1).split(","):
            bits = [b.strip() for b in part.split(" as ")]
            if bits and bits[-1] == name:
                other = _module(root, rel, imp.group(2))
                return definition(root, other, bits[0], depth + 1) if other else None
    return None


def _is_schema(expr: str) -> bool:
    return bool(re.match(r"\s*z\s*\.", expr)) or bool(re.match(r"\s*[A-Za-z_$][\w$]*\s*\.\s*(?:partial|extend|merge|pick|omit|strict|"
                                                               r"required|deepPartial|and|refine|superRefine|transform)\s*\(", expr))


def _fields(root: Path, rel: str, expr: str, line: int, seen: set, out: dict) -> None:
    """Every text field of the schema `expr`: out['capped'] [(field, N, at)], out['open'] [(field, at)]."""
    # a schema built from another: the other's fields first
    base = re.match(r"\s*([A-Za-z_$][\w$]*)\s*\.", expr)
    if base and base.group(1) != "z":
        _follow(root, rel, base.group(1), seen, out)
    for m in _OPEN.finditer(expr):
        out["open"].append((_field_before(expr, m.start()) or "(any)", f"{rel}:{line + expr.count(chr(10), 0, m.start())}"))
    for m in _STRING.finditer(expr):
        end = _close(expr, m.end() - 1)
        cap, rest = None, expr[end:]
        while True:
            got = _CAP.match(rest)
            if got:
                n = int(got.group(1).replace("_", ""))
                cap = n if cap is None else min(cap, n)
            call = _CALL.match(rest)
            if not call:
                break
            rest = rest[_close(rest, call.end() - 1):]
        at = f"{rel}:{line + expr.count(chr(10), 0, m.start())}"
        name = _field_before(expr, m.start()) or "(text)"
        (out["capped"].append((name, cap, at)) if cap else out["open"].append((name, at)))
    # a schema used as a field (`address: addressSchema`)
    for m in re.finditer(r"(?:^|[{,\s])[\w$\"']+\s*:\s*([A-Za-z_$][\w$]*)\b(?!\s*\()", expr):
        if m.group(1) not in ("z", "true", "false", "null", "undefined"):
            _follow(root, rel, m.group(1), seen, out)


def _field_before(expr: str, at: int) -> str:
    m = re.search(r"([\w$]+)[\"']?\s*:\s*(?:z\s*\.\s*array\s*\(\s*)?$", expr[max(0, at - 80):at])
    return m.group(1) if m else ""


def _follow(root: Path, rel: str, name: str, seen: set, out: dict) -> bool:
    key = (rel, name)
    if key in seen or len(seen) > 20:
        return False
    seen.add(key)
    d = definition(root, rel, name)
    if not d or not _is_schema(d[1]):
        return False
    _fields(root, d[0], d[1], d[2], seen, out)
    return True


def body_caps(root: Path, ep: dict) -> dict | None:
    """The text cap of a TS/JS HTTP entry point's request from the zod schemas its route statement names; None when it
    names none."""
    from .context import fact
    rel, line = str(ep.get("file") or ""), int(ep.get("line") or 0)
    if not rel.endswith(_EXT) or not line:
        return None
    text = _read(root, rel)
    if not text or "zod" not in text and "Schema" not in text and "schema" not in text:
        return None
    lines = text.split("\n")
    start = sum(len(x) + 1 for x in lines[:line - 1])
    stmt = text[start:_balanced(text, start) + 1][:3000]
    out: dict = {"capped": [], "open": []}
    seen: set = set()
    named = False
    for name in dict.fromkeys(_IDENT.findall(stmt)):
        if name in ("z", "req", "res", "next", "c", "ctx", "async", "await", "function", "return", "const"):
            continue
        named |= _follow(root, rel, name, seen, out)
    if not named or not (out["capped"] or out["open"]):
        return None
    if out["open"]:
        return fact(None, "code", out["open"][0][1], "zod_field", unit="chars", open=[f for f, _ in out["open"]][:8])
    top = max(out["capped"], key=lambda f: f[1])
    return fact(top[1], "code", top[2], "zod_field", unit="chars", fields={f: c for f, c, _ in out["capped"]})
