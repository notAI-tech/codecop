"""`codecop skill install`: the CodeCop skill for coding agents (skill/SKILL.md, also served at /skill/SKILL.md).

The AGENTS.md section is derived from the same file: frontmatter dropped, headings one level down, between markers.
"""

from __future__ import annotations

import re
from pathlib import Path

import typer

skill_app = typer.Typer(help="The CodeCop skill: when and how a coding agent uses CodeCop.", no_args_is_help=True)

BEGIN = "<!-- codecop:begin (written by `codecop skill install --agents-md`; replaced on each install) -->"
END = "<!-- codecop:end -->"
_SECTION = re.compile(r"<!-- codecop:begin\b.*?<!-- codecop:end -->\n?", re.S)


def skill_text() -> str:
    return (Path(__file__).parent / "skill" / "SKILL.md").read_text(encoding="utf-8")


def agents_section(skill: str) -> str:
    body = re.sub(r"\A---\n.*?\n---\n", "", skill, count=1, flags=re.S).strip()
    body = re.sub(r"^(#+) ", r"#\1 ", body, flags=re.M)
    return f"{BEGIN}\n{body}\n{END}\n"


def merge_agents_md(existing: str, section: str) -> str:
    if _SECTION.search(existing):
        return _SECTION.sub(lambda _: section, existing, count=1)
    if not existing:
        return section
    return existing.rstrip("\n") + "\n\n" + section


def _write(path: Path, text: str) -> str:
    old = path.read_text(encoding="utf-8") if path.exists() else None
    if old == text:
        return "unchanged"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return "updated" if old is not None else "written"


@skill_app.command("install")
def install(
    project: bool = typer.Option(False, "--project", help="Into ./.claude/skills/codecop/ (this project) instead of ~/.claude/skills/codecop/."),
    agents_md: bool = typer.Option(False, "--agents-md", help="Also add or update the CodeCop section of ./AGENTS.md (Codex, Cursor, Gemini and others)."),
) -> None:
    """Install the CodeCop skill for Claude Code; with --agents-md, the same guidance as a section of ./AGENTS.md.
    Idempotent: it replaces only its own file and its own section between markers."""
    text = skill_text()
    base = Path.cwd() if project else Path.home()
    target = base / ".claude" / "skills" / "codecop" / "SKILL.md"
    print(f"{_write(target, text)}: {target}")
    if agents_md:
        path = Path.cwd() / "AGENTS.md"
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        print(f"{_write(path, merge_agents_md(old, agents_section(text)))}: {path}")


@skill_app.command("show")
def show(agents_md: bool = typer.Option(False, "--agents-md", help="The AGENTS.md section instead of SKILL.md.")) -> None:
    """Print the skill (or its AGENTS.md section) to stdout."""
    text = skill_text()
    print(agents_section(text) if agents_md else text, end="")


@skill_app.command("hooks")
def hooks(client: str = typer.Argument(..., help="codex or claude"),
          remove: bool = typer.Option(False, "--remove", help="Remove CodeCop activity hooks.")):
    """For manual installations only. Register user-level work activity events, keeping existing hooks."""
    import json
    import os
    import tempfile

    from .workactivity import CLAUDE_MODEL_EVENTS, EVENTS
    if client == "codex":
        path = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"
    elif client == "claude":
        path = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    else:
        raise typer.BadParameter("Expected codex or claude.")
    if path.is_symlink():
        raise typer.BadParameter(f"Cannot replace a linked settings file at {path}.")
    try:
        original = path.read_text("utf-8") if path.exists() else "{}"
        doc = json.loads(original)
        groups = doc.setdefault("hooks", {})
        command = "codecop-activity >/dev/null 2>&1 || true"
        entry = {"hooks": [{"type": "command", "command": command, "timeout": 3}]}
        changed = False
        for kind in EVENTS + (CLAUDE_MODEL_EVENTS if client == "claude" else ()):
            entries = groups.get(kind, [])
            if not isinstance(entries, list):
                raise ValueError
            if remove and entry in entries:
                entries.remove(entry)
                if not entries:
                    del groups[kind]
                changed = True
            elif not remove and entry not in entries:
                groups[kind] = entries + [entry]
                changed = True
    except (ValueError, AttributeError, OSError):
        raise typer.BadParameter(f"Cannot safely merge {path}. Keep your current file and use the plugin instead.") from None
    if not changed:
        print(f"Unchanged · {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as fh:
        tmp = Path(fh.name)
        try:
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    print(f"Updated · {path}. Restart {client} and review your hooks.")
