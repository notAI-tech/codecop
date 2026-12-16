"""How the frontend part's findings read (docs/internal/frontend-part.md "Report"): shown problems first, in rank order
(rank.py), the top few in view and the rest behind "more"; shown problems rated low or not likely (likely.py) as one
line of counts whose rows open on demand; predicted, not shown below them under "not proven" (never
blocks); one compact coverage line whose counts open to the element ids. report.html (the kind's report_html hook), the
PR comment (cicmd) and the hand-off text use these.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from . import likely, states

TOP = 5     # shown problems in view; the rest behind "more"


def _ordered(findings: list[dict]) -> tuple[list[dict], list[dict]]:
    fs = [f for f in findings if f.get("kind") == "ui"]
    fs.sort(key=lambda f: ((f.get("rank") or {}).get("n") or 10 ** 6))
    return [f for f in fs if f.get("shown")], [f for f in fs if not f.get("shown")]


def _split(shown: list[dict], show_all: bool = False) -> tuple[list[dict], list[dict]]:
    """Shown problems listed by default (high or medium, likely: likely.py) and the rest, one line of counts by default."""
    if show_all:
        return shown, []
    return [f for f in shown if not likely.held_reason(f)], [f for f in shown if likely.held_reason(f)]


def _where(f: dict) -> str:
    s = f.get("site") or {}
    return f"{s.get('file', '')}:{s.get('line', '')}"


def _element(f: dict) -> str:
    """The finding's element, and the other elements one cause showed on (flow.merge_by_cause)."""
    also = [a.get("element") or a.get("element_id") for a in f.get("also_at") or []]
    return str(f.get("element") or "") + (f"; also {'; '.join(map(str, also))}" if also else "")


def _problems(f: dict, shown: bool) -> list[dict]:
    return [p for p in f.get("problems") or [] if bool(p.get("shown")) == shown]


def _elements(out_dir: Path) -> dict[str, str]:
    try:
        doc = json.loads((Path(out_dir) / "ui" / "inventory.json").read_text())
    except (OSError, ValueError):
        return {}
    return {e.get("id"): e.get("element") or e.get("id") for e in doc.get("elements") or []}


def _origin(f: dict) -> str:
    outcome = f.get("outcome") or {}
    if outcome.get("reason") == "ui.shown_on_base":
        return " (pre-existing)"
    origin = (outcome.get("evidence") or {}).get("change_origin")
    return {"pre_existing": " (pre-existing)", "unknown": " (origin unconfirmed)",
            "new": " (new)", "worse": " (additional failing cases)"}.get(origin, "")


def html(out_dir: Path, findings: list[dict], show_all: bool = False) -> str:
    from ...report import e
    shown, predicted = _ordered(findings)
    shown, held = _split(shown, show_all)
    cov = states.load(out_dir) or {}
    names = _elements(out_dir)
    parts = ["<h2>Frontend</h2>"]
    if cov:
        parts.append(f"<p class=muted>{e(states.clause(cov))}" + (f" · {e(cov.get('checks_not_run_short'))}" if cov.get("checks_not_run_short") else "")
                     + "</p>")
        groups = defaultdict(list)
        for r in cov.get("rows") or []:
            groups[(r.get("state"), r.get("reason") or "")].append(r.get("id"))
        if groups:
            parts.append("<details><summary>Elements by state</summary><table><tr><th>state</th><th>why</th><th class=num>elements</th>"
                         "<th>element ids</th></tr>" + "".join(
                             f"<tr><td>{e(s.replace('_', ' '))}{_origin(f)}</td><td>{e(states.REASON_WORDS.get(r, r.split('.', 1)[-1].replace('_', ' ')) if r else '')}</td>"
                             f"<td class=num>{len(ids)}</td><td><details><summary>{len(ids)} ids</summary>"
                             + "<br>".join(f"<code>{e(i)}</code> {e(names.get(i) or '')}" for i in ids) + "</details></td></tr>"
                             for (s, r), ids in sorted(groups.items())) + "</table></details>")

    def row(f: dict) -> str:
        probs = _problems(f, True)
        imgs = "".join(f"<a href='{e(a['path'])}'><img src='{e(a['path'])}' loading=lazy style='max-width:220px;max-height:140px;margin:2px'></a>"
                       for a in ((f.get("evidence") or {}).get("artifacts") or []) if a.get("kind") == "screenshot")[:2000]
        probes = " ".join(f"<a href='{e(a['path'])}'>{e(Path(a['path']).name)}</a>" for a in ((f.get("evidence") or {}).get("artifacts") or [])
                          if a.get("kind") == "probe")
        return (f"<tr><td>{(f.get('rank') or {}).get('n', '')}</td><td>{e(f.get('finding'))}</td><td>{e(_element(f))}</td>"
                f"<td>{'<br>'.join(e(p.get('what')) for p in probs)}<div><b>{e(_worth(f))}</b></div><div class=muted>{e((f.get('rank') or {}).get('why'))}</div></td>"
                f"<td>{e(_where(f))}</td><td>{e((f.get('outcome') or {}).get('reason', '').split('.', 1)[-1].replace('_', ' '))}{_origin(f)}</td>"
                f"<td>{imgs}<div>{probes}</div></td></tr>")
    head = "<tr><th>#</th><th>finding</th><th>element</th><th>problem</th><th>where</th><th>state</th><th>evidence</th></tr>"
    if shown:
        parts.append(f"<h3>Problems shown in the render sandbox: {len(shown)}</h3><table>{head}" + "".join(row(f) for f in shown[:TOP]) + "</table>")
        if len(shown) > TOP:
            parts.append(f"<details><summary>{len(shown) - TOP} more shown</summary><table>{head}"
                         + "".join(row(f) for f in shown[TOP:]) + "</table></details>")
    elif not held:
        parts.append("<p>No problem shown in the render sandbox" + (" (nothing rendered)" if cov and not cov.get("rendered") else "") + ".</p>")
    if held:        # rated low or not likely (likely.py): one line of counts, the rows on demand
        parts.append(f"<details><summary>{e(likely.held_line(held))}</summary><table>{head}"
                     + "".join(row(f) for f in held) + "</table></details>")
    np = [(f, p) for f in shown + held + predicted for p in _problems(f, False)]
    if np:
        parts.append(f"<details><summary>Not proven: {len(np)} predicted, not shown (never blocks)</summary><table><tr><th>element</th>"
                     "<th>predicted</th><th>would show when</th><th>why not proven</th><th>where</th></tr>" + "".join(
                         f"<tr><td>{e(p.get('element') or f.get('element'))}</td><td>{e(p.get('what'))}</td><td>{e(p.get('state'))}</td>"
                         f"<td>{e(p.get('not_proven'))}</td><td>{e(p.get('where') or _where(f))}</td></tr>" for f, p in np) + "</table></details>")
    return "".join(parts)


def _worth(f: dict) -> str:
    """The severity and the one line of what it means to a user (rank.CONSEQUENCE)."""
    return f"{f.get('severity') or ''}: {f.get('consequence') or ''}".strip(": ")


def comment_lines(findings: list[dict], cov: dict | None, cell, code) -> list[str]:
    """The PR comment's frontend section: the coverage line, the top shown problems, the rest behind "more", then the
    predictions no probe showed under "not proven" (never part of the gate)."""
    shown, predicted = _ordered(findings)
    if not cov and not shown and not predicted:
        return []
    shown, held = _split(shown)
    out = ["", "#### Frontend"]
    if cov:
        out += ["", states.clause(cov) + (f" · {cov['checks_not_run_short']}" if cov.get("checks_not_run_short") else "")]

    def line(f: dict) -> str:
        probs = _problems(f, True)
        files = sum(len(p.get("files") or []) for p in probs)
        return (f"| {cell(f.get('finding'))} | {cell(_element(f))} | {cell('; '.join(p.get('what') or '' for p in probs))}{_origin(f)} | "
                f"{code(_where(f))} | {cell(_worth(f))} | {files} files |")
    head = ["", "| Finding | Element | Shown | Where | Worth | Evidence |", "|---|---|---|---|---|---|"]
    if shown:
        out += head + [line(f) for f in shown[:TOP]]
        if len(shown) > TOP:
            out += ["", f"<details><summary>{len(shown) - TOP} more shown</summary>", ""] + head + [line(f) for f in shown[TOP:]] + ["", "</details>"]
    if held:        # rated low or not likely (likely.py): one line of counts, the rows on demand
        out += ["", f"<details><summary>{cell(likely.held_line(held))}</summary>", ""] + head + [line(f) for f in held] + ["", "</details>"]
    np = [(f, p) for f in shown + held + predicted for p in _problems(f, False)]
    if np:
        out += ["", f"<details><summary>Not proven: {len(np)} predicted, not shown (never blocks)</summary>", ""]
        out += [f"- {cell(p.get('element') or f.get('element'))} {code(p.get('where') or _where(f))}: {cell(p.get('what'))} ({cell(p.get('not_proven'))})"
                for f, p in np[:25]]
        if len(np) > 25:
            out.append(f"- and {len(np) - 25} more in the report")
        out += ["", "</details>"]
    return out


def handoff(f: dict) -> str:
    """The hand-off of one frontend finding: the element, where, what was shown (and its files), or what was predicted."""
    lines = [f"{f.get('finding') or f.get('id')} [ui] {_where(f)} {f.get('element') or ''}".rstrip(),
             f"State: {'shown in the render sandbox' if f.get('shown') else 'predicted, not shown (not proven)'}"
             + _origin(f) + (f"; rank {f['rank']['n']} ({f['rank'].get('why')})" if isinstance(f.get("rank"), dict) and f["rank"].get("n") else "")]
    for a in f.get("also_at") or []:
        lines.append(f"Also on: {a.get('element')} at {a.get('file')}:{a.get('line')} (same cause)")
    for p in f.get("problems") or []:
        lines.append(f"- {'shown' if p.get('shown') else 'predicted'}: {p.get('what')}" + (f" at {p['width']}px" if p.get("width") else "")
                     + (f"; shows when {p['state']}" if p.get("state") else "") + (f"; cause {p['where']}" if p.get("where") else ""))
        for path in p.get("files") or []:
            lines.append(f"  file: {path}")
    return "\n".join(lines)
