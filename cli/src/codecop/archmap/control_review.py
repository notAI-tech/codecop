"""One visible decision per group. Keep the complete keys and source links together."""
from collections import defaultdict
from pathlib import Path
import re
from urllib.parse import quote

from ..learnings import clean_text, refuse_reason
from . import change, review_rules


def annotate(root, doc, groups):
    """An authoring agent may explain related controls in the preview. Check the
    location and the detected keys, never accept replacement defaults or raw code."""
    if not isinstance(groups, list):
        raise ValueError("Supply a list of configuration explanations.")
    available = {row["key"] for row in doc.get("_controls", [])}
    notes, cache = {}, {}
    for group in groups:
        if not isinstance(group, dict) or set(group) != {"keys", "effect", "at"}:
            raise ValueError("Each configuration group needs keys, effect and at.")
        keys, effect, at = group["keys"], group["effect"], group["at"]
        if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in available for k in keys)
                or len(set(keys)) != len(keys) or set(keys) & notes.keys()):
            raise ValueError("Use each detected configuration key in at most one group.")
        if (not isinstance(effect, str) or not effect.strip() or len(effect) > 180 or refuse_reason(effect)
                or clean_text(effect, 180)[0] != effect):
            raise ValueError("Use a short, safe description of the effect without values or markup.")
        match = re.fullmatch(r"([\w./() -]{1,400}):([1-9]\d{0,7})", at) if isinstance(at, str) else None
        matched = [row for row in doc["_controls"] if row["key"] in keys]
        for key in keys:
            scopes = {(r["service"], r["before"], r["after"]) for r in matched if r["key"] == key and r["service"]}
            if len(scopes) > 1:
                raise ValueError("Leave controls with multiple deployment scopes separate.")
        anchor = any(r["after_at"] == at for r in matched)
        if (not match or (not anchor and change.kind_of(match[1]) != "code")
                or ".." in Path(match[1]).parts or refuse_reason(at)):
            raise ValueError("Cite a consumer in committed source as file:line.")
        lines = change.lines_at(root, doc["change"]["commit"], match[1], cache) or []
        if int(match[2]) > len(lines) or not lines[int(match[2]) - 1].strip():
            raise ValueError("Configuration citation not found on the PR head.")
        if not anchor and not any(re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", lines[int(match[2]) - 1])
                                  for key in keys):
            raise ValueError("Cite a detected read or a consumer line referencing a grouped key.")
        notes.update(dict.fromkeys(keys, (effect, at)))
    doc["_control_notes"] = notes


def _priority(row):
    if row.get("seen_before"):
        return 3
    if row["before"] or row["after"] == "required":
        return 0
    if row["kind"] == "flag" or row["after"] in ("on", "off"):
        return 1
    return 2


def _label(row):
    before, after = row["before"], row["after"]
    kind = {"flag": "Flag", "env": "Env", "compose": "Compose"}[row["kind"]]
    if row["service"]:
        kind += " " + review_rules._plain(row["service"])
    key = f"`{row['key']}`"
    if before == after == "custom":
        return f"{kind} {key} · default changed (values withheld)"
    if before and after:
        old = {"unknown": "unresolved", "custom": "withheld"}.get(before, before)
        new = {"unknown": "unresolved", "custom": "withheld"}.get(after, after)
        if before in ("custom", "unknown") and after in ("custom", "unknown"):
            return f"{kind} {key} · fallback changed, verify in source"
        return f"{kind} {key} · {old} → {new}"
    if not after:
        action = "Read removed" if kind == "Env" else kind + " removed"
        return f"{action} · {key}" + (f" (was {before})" if before not in ("unknown", "custom") else "")
    value = {"unknown": "default unresolved", "custom": "value withheld", "required": "required at read"}.get(after)
    action = kind + " added"
    if kind == "Env":
        action = "New read of existing name" if row.get("seen_before") else "New env read"
    if after.startswith("from "):
        value = "fallback " + after
    return f"{action} · {key} · " + (value or f"default {after}")


def _link(text, at, repo, revision):
    path, line = at.rsplit(":", 1)
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repo or "") or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        return text
    return f"[{text}](https://github.com/{repo}/blob/{revision}/{quote(path)}#L{line})"


def render(doc, repo, *, compact=False):
    # Identical decisions often appear in a supervisor and the process it launches.
    locations = defaultdict(list)
    for row in doc.get("_controls", []):
        identity = (row["kind"], row["service"], row["key"], row["before"], row["after"])
        if row["service"]:
            identity += ((row["after_at"] or row["before_at"]).rsplit(":", 1)[0],)
        locations[identity].append(row)
    rows = [dict(sites[0], sites=sites) for sites in locations.values()]
    if not rows:
        return ""
    ch, notes = doc["change"], doc.get("_control_notes", {})
    summary = " ".join(doc.get("_pr_summary", "").casefold().split())
    groups = defaultdict(list)
    for row in sorted(rows, key=_priority):
        path = (row["after_at"] or row["before_at"]).rsplit(":", 1)[0]
        group = notes.get(row["key"]) or ("", "Previously referenced names" if row.get("seen_before") else path)
        groups[group].append(row)

    lead, details = [], []
    for (effect, source), items in groups.items():
        first = items[0]
        label = _label(first)
        if effect and effect.casefold() not in summary:
            explanation = _link("Agent · " + review_rules._plain(effect), source, repo, ch["commit"])
        else:
            explanation = ""
        if len(lead) < 2 and (_priority(first) < 2 or explanation or len(rows) == 1):
            if len(items) > 1 and explanation:
                lead.append(explanation)
            elif len(items) > 1 and not first["after"]:
                removed = sum(not item["after"] for item in items)
                added = sum(not item["before"] for item in items)
                lead.append(f"**Configuration** · {removed} removed"
                            + (f" · {added} added" if added else ""))
            elif label.casefold().replace("`", "") not in summary.replace("`", ""):
                at = first["after_at"] or first["before_at"]
                revision = ch["commit"] if first["after_at"] else ch["base"]
                line = _link(label, at, repo, revision)
                if len(first["sites"]) > 1:
                    line += f" · {len(first['sites'])} sites"
                lead.append(line + (" · " + explanation if explanation else ""))
        if len(rows) == 1 and (compact or len(first["sites"]) == 1):
            continue
        if explanation and not any(explanation in line for line in lead):
            details.append(f"**{explanation}**")
        elif not compact and not effect:
            details.append(f"**{review_rules._plain(Path(source).name)}**")
        for row in items:
            if compact:
                details.append("- " + _label(row))
                continue
            links = []
            for site in row["sites"]:
                for side, rev in (("before", ch["base"]), ("after", ch["commit"])):
                    if at := site[side + "_at"]:
                        links.append(_link(side, at, repo, rev) if repo else review_rules._plain(at))
            details.append("- " + _label(row) + " · " + " / ".join(links))
        details.append("")
    if details:
        # Bound Markdown size independently of discovery. Never cut a link or line in half.
        total = 0
        for i, line in enumerate(details):
            total += len(line) + 1
            if total > 12000:
                details[i:] = ["Additional configuration changes omitted. See the diff."]
                break
        count = f"{len(rows)} changes" if len(rows) > 1 else "sources"
        lead.append(f"<details><summary>Configuration · {count}</summary>\n\n"
                    + "\n".join(details) + "\n</details>")
    return "\n\n".join(lead)
