"""Install the packaged instructions for Claude Code or AGENTS.md."""
import re
from pathlib import Path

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


def skill(args):
    text = skill_text()
    if args.action == "show":
        print(agents_section(text) if args.agents_md else text, end="")
        return
    base = Path.cwd() if args.project else Path.home()
    target = base / ".claude/skills/codecop/SKILL.md"
    print(f"{_write(target, text)} {target}")
    if args.agents_md:
        path = Path.cwd() / "AGENTS.md"
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        print(f"{_write(path, merge_agents_md(old, agents_section(text)))} {path}")
    print("done for this change")
