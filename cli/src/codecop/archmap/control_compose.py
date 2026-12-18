"""Direct service environment entries in block-style Compose files.

Report the container key. Keep shared environment anchors separate from service overrides.
Never resolve host variables or env files.
"""
from pathlib import Path
import re

from ..discover.hasura import _strip_comment


_FILE = re.compile(r"(?:docker-)?compose(?:[.-][\w.-]+)?\.ya?ml", re.I)
_HEADER = re.compile(r"([\w.-]+):(?:\s+&[\w.-]+)?")
_SECRET = re.compile(r"PASS|TOKEN|SECRET|KEY|CREDENTIAL|AUTH|PIN|SALT|CERT|COOKIE", re.I)


def _unquote(value):
    return value[1:-1] if len(value) >= 2 and value[0] in "\"'" and value[0] == value[-1] else value


def _default(key, value, opaque):
    if not value or value.lower() in ("null", "~"):
        return "unknown"
    value = _unquote(value)
    nested = re.fullmatch(r"\$\{\w+:-\$\{([A-Z_][A-Z0-9_]{0,127})(?::-)?\}\}", value)
    if nested:
        return "from " + nested[1]
    raw, source = value, key
    match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z_0-9]{0,127})(:?[-?])([^{}]*)\}", value)
    if match:
        source, op, value = match.groups()
        if op.endswith("?"):
            return "required"
    if "$" in value:
        return "unknown"
    if source == key:
        raw = value
    if _SECRET.search(key) or _SECRET.search(source):
        return opaque(raw)
    if value.lower() in ("true", "false"):
        default = "on" if value.lower() == "true" else "off"
    elif re.fullmatch(r"-?\d{1,9}(?:\.\d{1,4})?", value, re.ASCII):
        default = value
    else:
        return opaque(raw)
    return default if source == key else f"from {source} ({default})"


def extract(path: str, text: str, *, opaque=lambda value: "custom", strict=False) -> list[tuple[str, str, str, int]]:
    if not _FILE.fullmatch(Path(path).name):
        return []
    rows, parents = [], []
    used = set()
    for line, raw in enumerate(text.splitlines(), 1):
        content = _strip_comment(raw)
        if not content:
            continue
        item = content.lstrip()
        indent = len(content) - len(item)
        sequence = item.startswith("- ")
        while parents and parents[-1][0] >= indent:
            if sequence and parents[-1] == (indent, "environment"):
                break  # YAML also allows an unindented sequence under a key.
            parents.pop()
        keys = [name for _, name in parents[:3]]
        service = len(parents) >= 2 and keys[0] == "services" and keys[1]
        extension = keys and keys[0].startswith(("x-", "&"))
        owner_depth = 2 if service else 1 if extension else 0
        scope = ""
        if owner_depth and len(parents) == owner_depth:
            if alias := re.fullmatch(r"environment:\s+\*([\w.-]+)", item):
                used.add("&" + alias[1])
        elif owner_depth and len(parents) == owner_depth + 1 and keys[-1] == "environment":
            if alias := re.fullmatch(r"<<:\s+\*([\w.-]+)", item):
                used.add("&" + alias[1])
            if service:
                scope = keys[1]
        if len(parents) == 1 and keys[0].startswith("&"):
            scope = keys[0]
        if scope:
            if sequence:
                key, _, value = _unquote(item[2:].strip()).partition("=")
            else:
                key, _, value = item.partition(":")
                key, value = _unquote(key), value.strip()
            if (sequence or ":" in item) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
                rows.append((scope, key, _default(key, value, opaque), line))
        # Keep a placeholder for non-mapping lines so nested block text cannot
        # accidentally become a direct environment entry.
        header = _HEADER.fullmatch(item)
        anchor = re.fullmatch(r"x-[\w.-]+:\s+(&[\w.-]+)", item) if not parents else None
        parents.append((indent, anchor[1] if anchor else header[1] if header else ""))
    return [row for row in rows if not row[0].startswith("&") or row[0] in used]
