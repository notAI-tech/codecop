"""`codecop mcp`: a local, read-only Model Context Protocol server over the stage files of one out dir (docs/mcp.md).

The stdio transport of MCP: one JSON-RPC 2.0 message per line on stdin, one per line on stdout, nothing else on stdout
(logs go to stderr). The handshake revisions (`initialize`, 2024-11-05 to 2025-11-25) are served; a client that first
probes `server/discover` (the stateless 2026-07-28 revision) gets "method not found" and falls back to `initialize`, as
the official SDK's client does. Written here rather than on the official `mcp` package: that package brings about
thirty dependencies (pydantic, starlette, uvicorn, cryptography, ...) into a CLI that keeps six; the server needs four
methods. tests/test_mcp.py runs a real stdio round trip, and, when the official SDK is installed, its client against
this server.

What it serves is agentfacts.py: six tools, plain text, every answer with its source and basis. No network, no database,
no agent call, nothing that runs SQL.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import IO, Any

from . import agentfacts

# The initialize-handshake revisions, oldest to newest; the newest is answered when the client asks for another.
PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
SERVER_NAME = "codecop"
INSTRUCTIONS = (
    "CodeCop's measured evidence about this repository's database statements, from the stage files of one scan (local, "
    "read-only). Use `priorities` to choose what to work on (ranked by measured production load), `statement` before "
    "proposing or reviewing a query or index change (what the sandbox measured, same rows, insert cost, fidelity), "
    "`table` for a table's real size, indexes and readers, `call_patterns` for loops that query per item, `not_asked` for "
    "what CodeCop has not judged yet. Every answer says where each figure comes from: [production] measured in production, "
    "[sandbox] a ratio measured on generated data, [claimed] not measured. Nothing is a win unless the sandbox verified it; "
    "a trade-off is not a win; 'not judged' means the sandbox was not like production. Quote the basis with any number.")


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("codecop")
    except Exception:  # pragma: no cover - not installed as a package
        return "0"


def _result(mid: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


class Server:
    def __init__(self, stage: agentfacts.Stage):
        self.stage = stage

    def handle(self, msg: Any) -> dict | list | None:
        """One parsed message (or a batch) in, the response out; None for a notification or a response."""
        if isinstance(msg, list):
            out = [r for r in (self.handle(m) for m in msg) if r is not None]
            return out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        method, mid = msg.get("method"), msg.get("id")
        if method is None:
            return None                       # a response to a request we never send
        if "id" not in msg:
            return None                       # notifications/initialized, notifications/cancelled, ...
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _result(mid, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "CodeCop evidence (read-only)", "version": _version()},
                "instructions": INSTRUCTIONS})
        if method == "ping":
            return _result(mid, {})
        if method == "tools/list":
            tools = [{**t, "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}
                     for t in agentfacts.TOOLS]
            return _result(mid, {"tools": tools})
        if method == "tools/call":
            name = params.get("name")
            if name not in {t["name"] for t in agentfacts.TOOLS}:
                return _error(mid, -32602, f"Unknown tool: {name}")
            try:
                text = agentfacts.call(self.stage, name, params.get("arguments") or {})
                return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as e:  # a tool error is a result the agent can read, not a protocol error
                return _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
        if method in ("resources/list", "prompts/list"):
            return _result(mid, {method.split("/")[0]: []})
        return _error(mid, -32601, f"Method not found: {method}")


def serve(stage: agentfacts.Stage, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
    """Read messages until stdin closes."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    server = Server(stage)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply: Any = _error(None, -32700, "Parse error")
        else:
            reply = server.handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


def client_config(out_dir: Path, repo: Path | None, command: str) -> dict:
    """The JSON snippet Claude Code (.mcp.json) and Cursor (.cursor/mcp.json) read: one stdio server named codecop."""
    args = ["mcp"] + ([str(repo)] if repo else []) + ["--out", str(out_dir)]
    return {"mcpServers": {SERVER_NAME: {"type": "stdio", "command": command, "args": args}}}
