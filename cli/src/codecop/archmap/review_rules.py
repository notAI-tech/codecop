"""One reviewer-facing decision or calculation per outcome. No model or source reads."""
from __future__ import annotations

from html import escape
import re
from urllib.parse import quote


def _plain(text):
    # Disallow Markdown links, mentions, HTML, headings and accidental table columns.
    text = escape(" ".join(text.split()), quote=False).replace("@", "＠").replace(chr(96), "'")
    return re.sub(r"([\\*_~\[\]#|])", r"\\\1", text)


def _source(repo, revision, ref):
    path, line = ref.rsplit(":", 1)
    tick = chr(96)
    label = tick + ref + tick
    if (not re.fullmatch(r"[\w-]+/[\w.-]+", repo or "") or repo.endswith(("/.", "/.."))
            or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision or "")):
        return label
    anchor = "L" + line.replace("-", "-L")
    return f"[{label}](https://github.com/{repo}/blob/{revision}/{quote(path)}#{anchor})"


def _references(row, repo, base, head):
    """Include the worked input and one anchor per revision, even on a long trace."""
    sources = []
    for side, revision in (("before", base), ("after", head)):
        refs = row.get(side + "_at")
        if refs:
            sources.append(side.title() + " " + _source(repo, revision, refs[0]))
    if example := row.get("example"):
        sources.append("Example " + _source(repo, head, example["at"]))
    return " · ".join(sources)


def _key(text):
    return " ".join(text.casefold().split())


def describe(rows, *, compact, repo, base, head, summary):
    if not rows:
        return ""
    eligible = [r for r in rows if not compact or r.get("publish") is True]
    if not eligible:
        return f"Agent-reported behavior ({len(rows)})"

    # Prefer the original agent's structured reports over follow-up narratives.
    seen = set()
    selected = []
    for row in sorted(eligible, key=lambda r: (not r.get("rule"), not r.get("example"))):
        example = row.get("example") or {}
        key = tuple(_key(row.get(k, "")) for k in ("rule", "before", "after", "unresolved"))
        key += tuple(_key(example.get(k, "")) for k in ("before", "after"))
        if key in seen:
            continue
        seen.add(key)
        selected.append(row)

    prose, table, gaps, sources = [], [], [], []
    existing = _key(summary)
    hidden = 0
    for row in selected[:4]:
        label = row.get("rule") or row.get("element") or "Change"
        before, after = row.get("before", ""), row["after"]
        example = row.get("example")
        # Keep legacy paragraphs and unusually long outcomes intact behind one fold.
        # Never trim a rule halfway through a condition or exception.
        long = len(after) > 200 or (row.get("rule") and not example and len(before) > 160)
        redundant = _key(after) in existing and (not row.get("rule") or not before or _key(before) in existing)
        if example:
            redundant = redundant and all(_key(example[k]) in existing for k in ("before", "after"))
        if long and not redundant:
            hidden += 1
        elif redundant:
            pass
        elif row.get("rule") and before:
            cells = [label, before, after]
            if example:
                # Keep conditions visible. The sample must never stand in for a fallback.
                cells = [label, example["before"], example["after"]]
                if after != example["after"] and _key(after) not in existing:
                    prose.append(_plain(after))
            table.append("| " + " | ".join(map(_plain, cells)) + " |")
        else:
            prose.append(f"**{_plain(label)}** · " + _plain(after))
        if row.get("unresolved") and _key(row["unresolved"]) not in existing:
            gap = _plain(row["unresolved"])
            if gap not in gaps:
                gaps.append(gap)
        if not compact:
            refs = _references(row, repo, base, head)
            if long and not redundant:
                words = (_plain(before) + " → " if before else "") + _plain(after)
                if example:
                    words += " · " + _plain(example["before"]) + " → " + _plain(example["after"])
                refs = words + " · " + refs
            elif before and _key(before) not in existing and (example or not row.get("rule")):
                refs = "Before · " + _plain(before) + " · " + refs
            sources.append(f"- **{_plain(label)}** · {refs}")

    sections = []
    if table:
        sections.append("\n".join(["| Rule | Before | After |", "|---|---|---|", *table]))
    sections.extend(dict.fromkeys(prose))
    if gaps:
        if len(gaps[0]) <= 180:
            sections.append("**Unverified** · " + gaps.pop(0))
        if gaps and compact:
            sections.append("Additional verification gaps in CodeCop.")
        elif gaps:
            sections.append("<details><summary>Open questions</summary>\n\n- " + "\n- ".join(gaps) + "\n\n</details>")
    if hidden and compact:
        sections.append("Additional behavior details in CodeCop.")
    if len(selected) > 4:
        sections.append(f"{len(selected) - 4} more behavior reports omitted from this preview.")
    if sources:
        sections.append("<details><summary>Sources and prior behavior</summary>\n\n"
                        "Agent report · Behavior unverified.\n\n" + "\n".join(sources) + "\n\n</details>")
    return "\n\n".join(sections)
