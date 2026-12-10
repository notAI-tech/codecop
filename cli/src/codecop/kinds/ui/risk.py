"""The review order by likely user harm, before any finding exists (docs/internal/frontend-part.md "Ranking of findings":
the same harm levels, read from the element and its markup instead of from a prediction).

A budget that cannot review every element in scope reaches the files first whose elements most likely lose or misstate
what a user enters. Whole files are ranked (the review reads a file once, and one large risky file is not cut into
pieces that other files outrank), by their risk density: the mean harm level of the file's elements in scope, times
1 + log2 of how many there are, times `saves` when the file sends what is edited somewhere (a form, a submit or save
control, a mutation). The review then puts files with a rendered element first by `rendered_weight` (flow.SETTINGS), so
a prediction can still be probed.

Element harm, from general signals (tags, handlers and the element's own markup; never a repository's names):
  loses_data      an editable control (input, field, select, textarea, checkbox, switch, picker...) whose change
                  handler transforms the value (Number(), parseInt, clamp, Math.min/max, `|| 1`, trim, slice...)
  blocks_action   a submit, save, confirm or destructive control (save, submit, apply, delete, revoke...)
  saves_wrong     any other editable control with a change handler (a search or filter box: wrong_data)
  wrong_data      another control with a handler (a button, a menu item), a form, dialog or drawer, a used component
  layout_primary  a tab, a link, a collapsible
  cosmetic        the rest
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from .rank import HARM

EDITABLE = re.compile(r"(?i)(input|field|textarea|text-?area|select|combo|autocomplete|picker|checkbox|switch|toggle|radio|"
                      r"slider|range|segment|editor|upload|dropzone|stepper|spin)")
NOT_EDITABLE = re.compile(r"(?i)(dropdown\.item|menu\.?item|^option$|\.trigger$)")
CHANGE = re.compile(r"\bon(?:Change|ValueChange|CheckedChange|Input|Select|Blur|Update:\w+)\b|v-model|bind:value|\(ngModelChange\)")
TRANSFORM = re.compile(r"\b(?:Number|parseInt|parseFloat|clamp|Math\.(?:min|max|round|floor|ceil|trunc))\s*\(|"
                       r"(?:\|\||\?\?)\s*-?\d|\.(?:trim|replace|replaceAll|slice|substring|substr|toFixed|toLowerCase|"
                       r"toUpperCase|split)\s*\(|\btype\s*=\s*[\"'{]*number")
SEARCH = re.compile(r"(?i)\b(search|filter|find)")      # a search or filter box changes the view, not saved data
SUBMIT = re.compile(r"(?i)\b(save|submit|create|update|apply|confirm|publish|send|done|finish|delete|remove|revoke|archive|"
                    r"disable|suspend|deactivate|reset|clear|discard|approve|reject)\b|type\s*=\s*[\"']submit|onSubmit")
CONTAINER = re.compile(r"(?i)^(form|dialog|drawer|modal|sheet|popover|.*(form|dialog|drawer|modal|sheet))$")
NAVISH = re.compile(r"(?i)^(a|link|navlink|tab|tabs\.\w+|collapsible|accordion\w*|tooltip|details|summary)$")
SAVES = re.compile(r"\bonSubmit\b|type\s*=\s*[\"']submit|\b(?:use)?[Mm]utat(?:e|ion)\w*\b|\.(?:post|put|patch|delete)\s*\(|"
                   r"method\s*:\s*[\"'](?:POST|PUT|PATCH|DELETE)|\bon[A-Z]?\w*Save\b|\bsave\w*\s*\(")
SAVES_FACTOR = 1.25
MAX_LINES = 60          # an element's own markup read for its handler (a leaf; a container's body is its children's)
_cache: dict[tuple[str, str], list[str]] = {}


def _lines(root: Path, file: str) -> list[str]:
    k = (str(root), file)
    if k not in _cache:
        try:
            p = Path(root) / file
            _cache[k] = p.read_text(errors="replace").splitlines() if p.stat().st_size <= 2_000_000 else []
        except OSError:
            _cache[k] = []
    return _cache[k]


def markup(root: Path, e: dict) -> str:
    """The element's own source lines (a leaf: line..end, at most MAX_LINES; a container: its opening line)."""
    lines = _lines(root, str(e.get("file") or ""))
    a = max(int(e.get("line") or 1), 1) - 1
    b = a + 1 if e.get("kind") == "container" else min(max(int(e.get("end") or a + 1), a + 1), a + MAX_LINES)
    return "\n".join(lines[a:b])


def element_harm(e: dict, text: str = "") -> str:
    """The likely harm class of one element if it is wrong (rank.HARM levels)."""
    tag = str(e.get("tag") or "")
    ev = f"{e.get('evidence') or ''} {text}"
    label = str(e.get("label") or "")
    editable = bool(EDITABLE.search(tag)) and not NOT_EDITABLE.search(tag)
    if editable and CHANGE.search(ev) and not SEARCH.search(f"{label} {tag}"):
        return "loses_data" if TRANSFORM.search(text) else "saves_wrong"
    if e.get("kind") != "container" and (SUBMIT.search(label) or SUBMIT.search(text)) and "handler" in ev:
        return "blocks_action"
    if NAVISH.search(tag):
        return "layout_primary"
    if "handler" in ev or CONTAINER.search(tag) or e.get("target") or editable:
        return "wrong_data"
    return "cosmetic"


def files(root: Path, elements: list[dict]) -> dict[str, dict]:
    """{file: {score, harm, n, saves, why}}: each file's risk density over the given elements (those in scope)."""
    by: dict[str, list[str]] = {}
    for e in elements:
        by.setdefault(str(e.get("file") or ""), []).append(element_harm(e, markup(root, e)))
    out = {}
    for f, hs in by.items():
        mean = sum(HARM[h] for h in hs) / len(hs)
        saves = bool(SAVES.search("\n".join(_lines(root, f))))
        score = mean * (1.0 + math.log2(len(hs))) * (SAVES_FACTOR if saves else 1.0)
        worst = max(hs, key=lambda h: HARM[h])
        out[f] = {"score": round(score, 3), "harm": worst, "n": len(hs), "saves": saves,
                  "why": f"{len(hs)} elements, mean harm {mean:.1f}, worst {worst}" + (", saves" if saves else "")}
    return out


def order(root: Path, elements: list[dict], rendered_files: set | None = None, rendered_weight: float = 2.0) -> list[dict]:
    """The elements file by file, the riskiest file first (a file with a rendered element weighs `rendered_weight`
    times), inside a file the riskiest element first, then by line."""
    fr = files(root, elements)
    rendered_files = rendered_files or set()

    def key(e):
        f = str(e.get("file") or "")
        s = fr.get(f, {}).get("score", 0.0) * (float(rendered_weight) if f in rendered_files else 1.0)
        return (-s, f, -HARM[element_harm(e, markup(root, e))], int(e.get("line") or 0))
    return sorted(elements, key=key)
