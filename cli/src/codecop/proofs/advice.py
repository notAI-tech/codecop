"""Nonblocking change advice shared by local and connected merge requests."""

from __future__ import annotations

import re

# Public descriptions use fixed wording. In particular, a finding about an
# exposed error must never copy the offending error (or model prose) into GitHub.
ACTIONS = {
    "long_function": "Split the long function at a distinct responsibility and test both paths.",
    "long_file": "Move a cohesive responsibility out of this growing file.",
    "repeated_block": "Check whether the repeated steps can share a helper.",
    "same": "Consider reusing the similar function instead of maintaining two versions.",
    "unread": "Check for external callers before removing the unused export.",
    "internal_detail": "Keep diagnostics in logs and show a safe explanation and recovery step.",
    "generic_message": "Name the action that failed and give the user a useful next step.",
}


def collect(smaller, messages):
    """Preserve the existing smaller IDs and decline semantics. Avoid source snippets."""
    suggestions = []
    for category, hints in (("customer_message", messages), ("simplify", smaller.get("hints") or [])):
        for hint in hints[:5]:
            tag = "maintainability" if hint.get("kind") in ("long_file", "long_function") else category
            suggestions.append({"category": tag, **{k: hint[k] for k in
                                ("id", "kind", "file", "line", "also_lines", "size", "other", "what", "do") if k in hint}})
    return suggestions


def _location(hint):
    path = hint["file"]
    if not re.fullmatch(r"[\w .()/\-]+", path) or path.startswith("/") or ".." in path.split("/"):
        path = "changed file"
    elif len(path) > 96:
        # Keep the filename visible in deeply nested routes without exposing an unsafe prefix.
        tail = path[-94:]
        path = "…/" + tail.split("/", 1)[1] if "/" in tail else "…" + tail
    return f"{path}:{hint['line']}"


def lines(doc, category=None):
    result = []
    for hint in doc.get("review_suggestions") or []:
        if category and hint["category"] != category:
            continue
        group = "Customer message" if hint["category"] == "customer_message" else "Refactor"
        action = ACTIONS.get(hint["kind"], "Review whether this code can be simplified.")
        location = _location(hint)
        if hint.get("also_lines"):
            location += ", " + ", ".join(str(n) for n in hint["also_lines"] if type(n) is int)
        if hint.get("size"):
            location += f" ({hint['size']} lines of code)"
        if hint.get("other"):
            location += " and " + _location(hint["other"])
        result.append(f"{group} · {location} · {action}")
    return result


def shared_hints(doc):
    return lines(doc) + list(doc.get("hints") or [])
