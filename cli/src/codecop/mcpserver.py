"""`codecop mcp`: a local Model Context Protocol server over the stage files of one out dir (docs/mcp.md).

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

from . import agentfacts, mcpremote

# The initialize-handshake revisions, oldest to newest; the newest is answered when the client asks for another.
PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
SERVER_NAME = "codecop"
INSTRUCTIONS = (
    "CodeCop's measured evidence about this repository's database statements, from the stage files of one scan (local, "
    "read-only but for `learn`, which writes one note file). Use `priorities` to choose what to work on (ranked by measured production load), `statement` before "
    "proposing or reviewing a query or index change (what the sandbox measured, same rows, insert cost, fidelity), "
    "`table` for a table's real size, indexes and readers, `call_patterns` for loops that query per item, `not_asked` for "
    "what CodeCop has not judged yet. Every answer says where each figure comes from: [production] measured in production, "
    "[sandbox] a ratio measured on generated data, [claimed] not measured. Nothing is a win unless the sandbox verified it; "
    "a trade-off is not a win; 'not judged' means the sandbox was not like production. Quote the basis with any number. "
    "While you write: `check_query` checks one statement (and your alternatives) against the schema and, measured on a warm "
    "sandbox of generated data, says whether a better form is verified; `plan_query` gives what you need to write a new "
    "query (or measures your candidates); `result` fetches an ask by id; `sandbox` says what is warm. Call `learnings` first: "
    "short notes from earlier scans and from people, each with its basis; add or correct one with `learn`. "
    "Tools named console_* are the organisation's CodeCop console on the server (every project, hosted scans, shared "
    "statuses and learnings): start with console_whoami.")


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
    def __init__(self, stage: agentfacts.Stage | None, remote=None, notify=None):
        self.stage = stage
        self.remote = remote            # mcpremote.Remote: the console tools on the server, or None
        self.notify = notify            # writes one notification to the client (tools/list_changed)
        from . import assist_mcp
        self.assist = assist_mcp.Session(stage.out, stage.repo) if stage else None
        self.client = "unknown"         # params.clientInfo.name of initialize: the `by` of a note `learn` writes

    def _remote_tools(self, local: set) -> list[dict]:
        if self.remote is None:
            return []
        tools = self.remote.tools()
        if not tools:
            return [mcpremote.STUB] if self.remote.state() != "off" else []
        return [{**t, "name": "remote_" + t["name"]} if t.get("name") in local else t for t in tools]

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
            info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            from .learnings import clean_label
            self.client = clean_label(info.get("name"))[:64] or "unknown"
            return _result(mid, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
                "capabilities": {"tools": {"listChanged": self.remote is not None}},
                "serverInfo": {"name": SERVER_NAME, "title": "CodeCop evidence and learnings", "version": _version()},
                "instructions": INSTRUCTIONS})
        if method == "ping":
            return _result(mid, {})
        if method == "tools/list":
            from . import assist_mcp
            tools = [{**t, **({"description": assist_mcp.TABLE_DESCRIPTION} if t["name"] == "table" else {}),
                      "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}
                     for t in agentfacts.TOOLS]
            from . import learnmcp
            from .execcli import MCP_TOOL
            from .projectcli import MCP_TOOLS as project_tools
            from . import checks, hunt
            from .provecli import MCP_TOOLS as prove_tools
            from . import likely
            local = tools + assist_mcp.TOOLS + [learnmcp.WRITE_TOOL, MCP_TOOL] + project_tools + checks.MCP_TOOLS + hunt.MCP_TOOLS \
                + prove_tools + likely.MCP_TOOLS if self.stage else []
            return _result(mid, {"tools": local + self._remote_tools({t["name"] for t in local})})
        if method == "tools/call":
            name = params.get("name")
            from . import assist_mcp
            if self.remote is not None:
                local = {t["name"] for t in agentfacts.TOOLS} | set(assist_mcp.NAMES) | {"learn", "exec_level", "project", "project_update",
                                                                                           "checks", "check_answer", "hunt", "prove", "likely"}
                target = str(name)[len("remote_"):] if str(name).startswith("remote_") and str(name)[7:] in local else name
                if (target != name or target not in local) and self.remote.owns(target):
                    return _result(mid, self.remote.call(target, params.get("arguments") or {}, self.client))
                if name == mcpremote.STUB["name"]:
                    if self.remote.refresh() == "ok":
                        if self.notify:
                            self.notify({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                        return _result(mid, self.remote.call(name, params.get("arguments") or {}, self.client))
                    return _result(mid, {"content": [{"type": "text", "text": self.remote.message or "The console tools are off."}],
                                         "isError": True})
            if self.stage is None:
                return _result(mid, {"content": [{"type": "text", "text": "No scan in this directory. Run `codecop scan`; "
                                                  "the console tools work without one."}], "isError": True})
            if name == "learn":
                from . import learnmcp
                try:
                    text, data = learnmcp.write(self.stage, params.get("arguments") or {}, self.client)
                    return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False,
                                         **({"structuredContent": data} if isinstance(data, dict) else {})})
                except Exception as e:  # a refusal is a result the agent can read, with the reason
                    return _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
            if name in ("checks", "check_answer"):
                from . import checks
                try:
                    return _result(mid, {"content": [{"type": "text", "text": checks.mcp_call(self.stage, name, params.get("arguments") or {}, self.client)}],
                                         "isError": False})
                except Exception as e:  # noqa: BLE001 -- a refusal is a result the agent can read
                    return _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
            if name == "hunt":         # the hunt's leads and what became of each (hunt.py)
                from . import hunt
                return _result(mid, {"content": [{"type": "text", "text": hunt.mcp_call(self.stage, params.get("arguments") or {})}],
                                     "isError": False})
            if name == "likely":       # leads no sandbox measured that two reviews call real (likely.py)
                from . import likely
                return _result(mid, {"content": [{"type": "text", "text": likely.mcp_call(self.stage, params.get("arguments") or {})}],
                                     "isError": False})
            if name == "prove":        # each lead's replica proof (prover.py)
                from .provecli import mcp_call as prove_call
                return _result(mid, {"content": [{"type": "text", "text": prove_call(self.stage, params.get("arguments") or {})}],
                                     "isError": False})
            if name in ("project", "project_update"):
                from .projectcli import mcp_call as project_call
                try:
                    text, data = project_call(self.stage, name, params.get("arguments") or {})
                    return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False, "structuredContent": data})
                except Exception as e:  # noqa: BLE001
                    return _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
            if name == "exec_level":
                from .execcli import mcp_call
                text, data = mcp_call(self.stage.repo, self.stage.out)
                return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False, "structuredContent": data})
            if name in assist_mcp.NAMES:
                try:
                    text, data = assist_mcp.call(self.assist, name, params.get("arguments") or {})
                    return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False,
                                         **({"structuredContent": data} if isinstance(data, dict) else {})})
                except Exception as e:  # a tool error is a result the agent can read, not a protocol error
                    return _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
            if name not in {t["name"] for t in agentfacts.TOOLS}:
                return _error(mid, -32602, f"Unknown tool: {name}")
            try:
                text = agentfacts.call(self.stage, name, params.get("arguments") or {})
                if name == "table":
                    text = assist_mcp.table_facts_text(self.assist, text, (params.get("arguments") or {}).get("name"))
                return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as e:  # a tool error is a result the agent can read, not a protocol error
                return _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
        if method in ("resources/list", "prompts/list"):
            return _result(mid, {method.split("/")[0]: []})
        return _error(mid, -32601, f"Method not found: {method}")


def serve(stage: agentfacts.Stage | None, stdin: IO[str] | None = None, stdout: IO[str] | None = None, remote=None) -> None:
    """Read messages until stdin closes."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout

    def notify(message: dict) -> None:
        stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        stdout.flush()

    server = Server(stage, remote, notify)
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


def client_config(out_dir: Path, repo: Path | None, command: str, http: str = "") -> dict:
    """The JSON snippet Claude Code (.mcp.json) and Cursor (.cursor/mcp.json) read: one stdio server named codecop,
    or with `http` (the server URL) the hosted endpoint, the token left as <token>."""
    if http:
        return {"mcpServers": {SERVER_NAME: {"type": "http", "url": http.rstrip("/") + "/api/v1/mcp",
                                             "headers": {"Authorization": "Bearer <token>"}}}}
    args = ["mcp"] + ([str(repo)] if repo else []) + ["--out", str(out_dir)]
    return {"mcpServers": {SERVER_NAME: {"type": "stdio", "command": command, "args": args}}}
