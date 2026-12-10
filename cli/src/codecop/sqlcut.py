"""Statement text that was shortened: where a cut is allowed, and how it is said.

Text that runs or that an agent judges is kept whole. A prompt that still has to stop somewhere (a setting, generous by
default) says that it stopped and how much is left, so the agent never judges a cut statement as if it were whole. A
run-time part («expr») whose source text was longer than `[discover] part_text_chars` ends in `…`: such a part is
never written into a statement that runs, and the site is counted as `sql_cut_off` in the coverage.
"""

from __future__ import annotations

import re

PART = re.compile(r"«([^»]*)»")


def part_was_cut(expr: str) -> bool:
    """The text of one run-time part was shortened by discovery (`trim`). `f(…)` is a call whose arguments are
    left out on purpose, not a cut."""
    e = (expr or "").rstrip()
    return e.endswith("…") and not e.endswith("(…)")


def cut_parts(sql: str) -> list[str]:
    """The run-time parts of `sql` whose text was shortened."""
    return [m.group(1) for m in PART.finditer(sql or "") if part_was_cut(m.group(1))]


def for_prompt(sql: str, limit: int, setting: str) -> str:
    """`sql` whole when it fits `limit`, else its start and a line saying it was cut, by how much, and which setting."""
    sql = sql or ""
    limit = max(int(limit), 1)
    if len(sql) <= limit:
        return sql
    return (sql[:limit] + f"\n… ({len(sql) - limit:,} more characters, cut at {limit:,} by CodeCop ({setting}): "
            "read the code for the rest)")


def for_display(text: str, limit: int) -> str:
    """Display text: whole when short, else its start and how many characters were left out."""
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f" … ({len(text) - limit:,} more characters)"
