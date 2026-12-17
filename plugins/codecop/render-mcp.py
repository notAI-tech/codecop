"""Regenerate the Codex launcher. Legacy Codex only resolves plugin-relative cwd,
which must stay in the user's checkout, so embed the shared launcher as a shell argument.
"""
import json
from pathlib import Path

plugin = Path(__file__).parent
server = {
    "command": "/bin/sh",
    "args": ["-c", (plugin / "bin/codecop").read_text(), "codecop-codex", "mcp"],
    "startup_timeout_sec": 120,
}
(plugin / "codex.mcp.json").write_text(json.dumps({"mcpServers": {"codecop": server}}, indent=2) + "\n")
