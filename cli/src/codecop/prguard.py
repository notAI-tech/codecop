"""Optional local Bash PreToolUse guard for the Claude Code and Codex plugins."""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path


def _target(command: str, cwd: Path) -> Path | None:
    """Recognize a direct gh invocation. Never expand or execute the shell input."""
    shell = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    shell.whitespace_split = True
    words = list(shell)
    if words[:1] == ["cd"] and words[2:3] == ["&&"]:
        if not words[1] or any(c in words[1] for c in "$*?`~"):
            return None
        cwd = cwd / words[1]
        words = words[3:]
    # Common one-liner. Only match the second command after a recognizable
    # git push. Arbitrary shell scripts or quoted examples are left alone.
    if words[:2] == ["git", "push"] and "&&" in words:
        words = words[words.index("&&") + 1:]
    if words[:1] in (["env"], ["command"]):
        words = words[1:]
    while words and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", words[0]):
        words = words[1:]
    if not words or Path(words[0]).name != "gh":
        return None
    args = words[1:]
    # An explicit target can differ from this checkout. CodeCop only publishes to its own origin.
    if any(a in ("--repo", "--head", "--hostname") or a.startswith(("-R", "-H", "--repo=", "--head=", "--hostname="))
           for a in args):
        return None
    if args[:2] != ["pr", "create"] or any(a in ("--help", "-h", "--dry-run") for a in args[2:]):
        return None
    cwd = cwd.resolve()
    if not cwd.is_dir():
        return None
    return cwd


def guard() -> None:
    """An empty response defers to normal client permissions on every other call."""
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict) or event.get("hook_event_name") != "PreToolUse" or event.get("tool_name") != "Bash":
            return
        payload = event.get("tool_input")
        if not isinstance(payload, dict) or not isinstance(payload.get("command"), str):
            return
        cwd = Path(event["cwd"])
        if payload.get("workdir"):
            cwd = cwd / payload["workdir"]
        root = _target(payload["command"], cwd)
        if root is None:
            return
        from .prprefs import checkout, enabled
        from .proofs.push import team_remote_name
        repo = checkout(root)
        if (repo / ".git").exists() and team_remote_name(repo) and enabled(repo):
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": ("CodeCop manages pull requests here. Use preview_pr then create_pr "
                                             f"with checkout set to {json.dumps(str(repo))} on both calls, or run "
                                             "codecop pr create in that checkout. Keep the requested title, summary, "
                                             "base and draft choice."),
            }}))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        return
