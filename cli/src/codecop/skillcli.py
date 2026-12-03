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
