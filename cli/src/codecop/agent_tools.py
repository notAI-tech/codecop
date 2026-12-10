"""Read-only file tools for an agent CLI that has none of its own: read_file, grep, glob, as an MCP server on stdio.

Codex reads files by running shell commands in a sandbox that cannot start inside a locked-down container, and a shell
is more than a scan's agent should have. So its shell is turned off and it gets these three tools, the equivalent of
the Read, Grep and Glob that Claude Code is limited to. Every path is confined to the one root given on the command
line (symlinks resolved); nothing is written, nothing is run.

Run as a file, standard library only: `python -I agent_tools.py <root>`. One JSON-RPC message a line.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".codecop"}
MAX_FILE_BYTES = 4_000_000          # larger files are not searched; read_file pages through them

TOOLS = [
    {"name": "read_file", "description": "Read a text file of the repository, with line numbers. Page with offset and limit.",
     "inputSchema": {"type": "object", "required": ["path"], "properties": {
         "path": {"type": "string", "description": "Path relative to the repository root."},
         "offset": {"type": "integer", "description": "First line to return, from 1. Default 1."},
         "limit": {"type": "integer", "description": "Lines to return. Default 2000."}}}},
    {"name": "grep", "description": "Search file contents with a regular expression. Returns path:line: text.",
     "inputSchema": {"type": "object", "required": ["pattern"], "properties": {
         "pattern": {"type": "string", "description": "A Python regular expression."},
         "path": {"type": "string", "description": "File or directory to search, relative to the root. Default: the root."},
         "glob": {"type": "string", "description": "Only files whose name or relative path matches, such as *.py."},
         "ignore_case": {"type": "boolean"},
         "max_results": {"type": "integer", "description": "Default 300."}}}},
    {"name": "glob", "description": "List files whose path relative to the root matches a pattern such as src/**/*.py.",
     "inputSchema": {"type": "object", "required": ["pattern"], "properties": {
         "pattern": {"type": "string"},
         "max_results": {"type": "integer", "description": "Default 1000."}}}},
]


class Refused(Exception):
    pass


def inside(root: str, path: str) -> str:
    """The real path of `path` under `root`, or Refused when it leaves the root."""
    full = os.path.realpath(os.path.join(root, path or "."))
    if full != root and not full.startswith(root + os.sep):
        raise Refused(f"{path}: outside the repository")
    return full


def files(root: str, start: str):
    if os.path.isfile(start):
        yield start
        return
    for d, dirs, names in os.walk(start):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        for n in sorted(names):
            full = os.path.join(d, n)
            real = os.path.realpath(full)
            if real == root or real.startswith(root + os.sep):       # a link out of the repository is not followed
                yield full


def read_file(root: str, path: str, offset: int = 1, limit: int = 2000) -> str:
    full = inside(root, path)
    if not os.path.isfile(full):
        raise Refused(f"{path}: not a file")
    first, out = max(int(offset or 1), 1), []
    with open(full, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f, 1):
            if i >= first + max(int(limit or 2000), 1):
                out.append(f"... more lines: read again with offset={i}")
                break
            if i >= first:
                out.append(f"{i}\t{line.rstrip(chr(10))}")
    return "\n".join(out) or "(empty)"


def grep(root: str, pattern: str, path: str = "", glob: str = "", ignore_case: bool = False, max_results: int = 300) -> str:
    try:
        rx = re.compile(pattern, re.I if ignore_case else 0)
    except re.error as e:
        raise Refused(f"bad regular expression: {e}") from e
    cap, out = max(int(max_results or 300), 1), []
    for full in files(root, inside(root, path)):
        rel = os.path.relpath(full, root)
        if glob and not (fnmatch.fnmatch(os.path.basename(full), glob) or fnmatch.fnmatch(rel, glob)):
            continue
        try:
            if os.path.getsize(full) > MAX_FILE_BYTES:
                continue
            with open(full, encoding="utf-8", errors="strict") as f:
                for i, line in enumerate(f, 1):
                    if rx.search(line):
                        out.append(f"{rel}:{i}: {line.rstrip()[:400]}")
                        if len(out) >= cap:
                            return "\n".join(out) + f"\n... stopped at {cap} results: narrow the pattern or the path"
        except (OSError, UnicodeDecodeError):
            continue
    return "\n".join(out) or "no matches"


def glob_files(root: str, pattern: str, max_results: int = 1000) -> str:
    cap, out = max(int(max_results or 1000), 1), []
    patterns = {pattern, pattern.replace("**/", "")}        # `*` already crosses directories; `**/` may also match none
    for full in files(root, root):
        rel = os.path.relpath(full, root)
        if any(fnmatch.fnmatch(rel, p) for p in patterns):
            out.append(rel)
            if len(out) >= cap:
                return "\n".join(out) + f"\n... stopped at {cap} files"
    return "\n".join(out) or "no files"


CALLS = {"read_file": read_file, "grep": grep, "glob": glob_files}


def handle(root: str, msg: dict) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:                      # a notification
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2025-06-18",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "codecop-read", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = msg.get("params") or {}
        fn = CALLS.get(params.get("name"))
        try:
            if fn is None:
                raise Refused(f"unknown tool {params.get('name')}")
            args = {k: v for k, v in (params.get("arguments") or {}).items() if v is not None}
            result = {"content": [{"type": "text", "text": fn(root, **args)}], "isError": False}
        except (Refused, TypeError, ValueError, OSError) as e:
            result = {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    root = os.path.realpath(sys.argv[1])
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = handle(root, msg) if isinstance(msg, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
