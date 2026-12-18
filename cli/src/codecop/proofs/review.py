"""Shared reviewer-facing selection for direct and console-linked pull requests."""
from collections import defaultdict
import re

from .. import reproduction
from ..archmap import behavior, control_review
from . import advice, brief, elements, outcomes, reproduced
from .source_trace import sql_counts


def _fold(title, lines):
    if not lines:
        return ""
    body = "\n".join("- " + line for line in lines)
    return f"<details><summary>{title}</summary>\n\n{body}\n\n</details>"


def _ui(ui, compact):
    widgets = ui.get("elements") or []
    lines = elements.summary(ui, compact=True)
    if not widgets:
        return "\n".join(lines).strip()
    linked = sum(bool(w.get("routes")) for w in widgets)
    reached, partial = sql_counts(widgets)
    if linked < len(widgets):
        lines.append(f"Static API paths found for {linked} of {len(widgets)} UI "
                     + ("elements." if len(widgets) != 1 else "element."))
    if reached:
        lines.append(f"SQL traced for {reached} " + ("element" if reached == 1 else "elements")
                     + (f" ({partial} partial)." if partial else "."))
    paths = defaultdict(list)
    if not compact:
        for w in widgets:
            routes = sorted({r for r in w.get("routes", []) if re.fullmatch(r"[\w /:{}.\[\]~-]{1,90}", r)})
            tables = sorted({s["label"] for path in w.get("lineage", []) for s in path["steps"]
                             if s["kind"] == "table" and re.fullmatch(r"[\w.]{1,80}", s["label"])})
            path = " → ".join("`" + ", ".join(part[:3]) + "`" for part in (routes, tables) if part)
            if path:
                paths[path].append(re.sub(r"[^\w .()/-]", " ", w["label"])[:60])
    sources = [f"{', '.join(names[:3])}" + (f" and {len(names)-3} more" if len(names) > 3 else "")
               + f" → {path}" for path, names in list(paths.items())[:4]]
    if sources:
        sources.append("Run `codecop view` on the branch for source lines and all inferred paths.")
        lines.extend(["", _fold("Trace the data · static inference", sources)])
    return "\n".join(lines).strip()


def render(doc, *, compact=False, repo="", media=""):
    ch = doc["change"]
    notes = behavior.render(doc.get("behavior") or [], compact=compact, repo=repo,
                            base=ch.get("base") or "", head=ch["commit"], summary=doc.get("_pr_summary", ""))
    configuration = control_review.render(doc, repo, compact=compact)
    notes = "\n\n".join(filter(None, [configuration, notes]))
    # A hosted refresh may keep only text already published for these exact GitHub revisions.
    tip = doc.get("_pr_base_tip", "")
    if (compact and notes and (configuration or any(r.get("publish") is True for r in doc.get("behavior", [])))
            and all(re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", ref) for ref in (tip, ch["commit"]))):
        notes = (f"<!-- codecop:rules:{tip}:{ch['commit']} -->\n{notes}\n<!-- codecop:rules:end -->")
    result = outcomes.summarize(doc, compact=compact)
    attention, verification = result["attention"], result["verification"]
    if report := doc.get("_reported_tests"):
        from ..reviewplan import RUNNERS
        runner = report.get("runner")
        counts = [f"{report[key]:,} {key}" for key in ("passed", "failed", "skipped")
                  if type(report.get(key)) is int and report[key] > 0]
        if runner in RUNNERS and counts:
            target = attention if report.get("failed") else verification
            target.append("Agent reported · " + runner + " · " + " · ".join(counts))
    gaps = doc.get("local_gaps") or []
    if gaps:
        # Local verification already emits grouped, fixed labels and counts.
        verification.append("**Incomplete checks** · " + " · ".join(gaps[:2]))
        result["details"].extend(gaps[2:])
    rows = doc.get("scan_results") or []
    failures = [r for r in rows if not r.get("question")]
    if failures:
        target = verification if all(r.get("repair_verified") for r in failures) else attention
        target.append(reproduction.counts(failures))
    alerts = ["**Needs attention** · " + " · ".join(attention)] if attention else []
    if not compact and rows:
        ranked = sorted(rows, key=lambda r: (bool(r.get("question")), bool(r.get("repair_verified")),
                                             r.get("origin") not in ("new", "worse")))
        alerts.append("\n".join(reproduced.lines(ranked[:3])).strip())
    if doc.get("own"):
        verification.extend(line for line in brief.local_review(doc["items"], doc["own"]).splitlines()
                            if line.startswith("Agent reports"))
    if not verification and not attention and not result["counts"]:
        verification.append("No checks recorded for this revision.")
    hints = [] if compact else advice.lines(doc, "customer_message")[:2]
    details = "Separate proof requirements" if doc.get("_behavior_table") else "Verification details"
    parts = [*alerts, "  \n".join(verification), notes, media, _ui(doc.get("ui_changes") or {}, compact),
             _fold(details, result["details"]), _fold("Customer impact", hints)]
    return "\n\n".join(filter(None, parts))
