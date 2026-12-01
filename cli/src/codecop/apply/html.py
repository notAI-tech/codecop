"""The plan inside report.html: ordered steps with their reversibility, locks, estimates and sandbox results. No prose.

report.py renders a finding as `<section class=finding id='Q-001'>...</section>`. A plan is drawn as one more block at
the end of that section, so this module adds to the page report.py produced instead of changing how it is produced.
"""

from __future__ import annotations

import hashlib
import html
import json

from .common import human_bytes, human_duration

MARK = "<div class=plan "
CSS = """
.plan{border-top:1px solid var(--line);margin-top:18px;padding-top:16px}
.plan>header{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.steps{list-style:none;margin:10px 0 0;padding:0}
.steps>li{display:grid;grid-template-columns:28px minmax(0,1fr);gap:10px;padding:9px 0;border-top:1px dashed var(--line)}
.steps>li:first-child{border-top:0}
.stepn{width:24px;height:24px;border-radius:50%;border:1px solid var(--line);display:grid;place-items:center;font:600 12px/1 ui-monospace,Menlo,monospace;background:var(--bg)}
.steps>li.irr .stepn,.node.irr{border-color:var(--bad);color:var(--bad)}
.steps>li.read .stepn{border-style:dashed}
.steprow{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.steprow b{font-size:14px}
.phase{font-size:10.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--accent)}
.hint{font-size:12px;color:var(--muted);border:1px solid var(--line);border-radius:6px;padding:1px 7px;background:var(--bg)}
.node .n{font:600 11px/1 ui-monospace,Menlo,monospace;color:var(--muted);margin-right:5px}
.diff{white-space:pre;overflow-x:auto;word-break:normal}
.diff .add{color:var(--good);background:var(--good-bg);display:block}.diff .del{color:var(--bad);background:var(--bad-bg);display:block}
.diff .hunk{color:var(--accent);display:block}
"""


def e(text) -> str:
    return html.escape(str(text if text is not None else ""))


def tag(text, cls="", title="") -> str:
    return f"<span class='tag {e(cls)}'{' title=' + chr(39) + e(title) + chr(39) if title else ''}>{e(text)}</span>"


def fingerprint(plan: dict) -> str:
    """Identifies a plan's statements, so a sandbox result is only shown next to the plan it was run for."""
    text = json.dumps([[s["id"], s["sql"], (s.get("per_partition") or {}).get("template")] for s in plan.get("steps") or []], sort_keys=True)
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def _bar(label, part, whole, value, cls="") -> str:
    width = min(100.0 * float(part or 0) / float(whole), 100) if whole else 0
    return (f"<span class=l>{e(label)}</span><div class=track><div class='fill {e(cls)}' style='width:{width:.1f}%'></div></div>"
            f"<span class=v>{e(value)}</span>")


def _estimate_tags(est: dict | None) -> list[str]:
    if not est:
        return []
    basis = " · ".join(est.get("basis") or [])
    out = []
    if est.get("duration_s"):
        out.append(tag(f"estimate: {human_duration(est['duration_s']['low'])} to {human_duration(est['duration_s']['high'])}", "unverified", basis))
    if est.get("extra_disk_bytes"):
        out.append(tag(f"estimate: +{human_bytes(est['extra_disk_bytes'])} disk", "unverified", basis))
    return out


def _partitions(pp: dict) -> str:
    parts = pp.get("partitions") or []
    if not parts:
        return f"<div class=chips>{tag('the newest partition, found when the plan runs' if pp.get('scope') == 'newest' else 'partitions are listed when the plan runs: one statement each')}</div>"
    if pp.get("scope") == "newest":
        return f"<div class=chips>{tag('partition ' + parts[-1]['id'])}{tag('~' + human_bytes(parts[-1]['bytes']) + ' rewritten (estimate)', 'unverified') if parts[-1].get('bytes') else ''}</div>"
    whole = max((p.get("bytes") or 0 for p in parts), default=0)
    shown = parts if len(parts) <= 14 else parts[:6] + parts[-6:]
    rows = "".join(_bar(p["id"] + (" · newest" if p["id"] == pp.get("newest") else ""), p.get("bytes"), whole,
                        f"~{human_bytes(p['bytes'])}" if p.get("bytes") else "-", "warn" if p["id"] == pp.get("newest") else "") for p in shown)
    more = tag(f"{len(parts) - len(shown)} more partitions not drawn") if len(shown) < len(parts) else ""
    return (f"<div class=chips>{tag(f'{len(parts)} partitions from the real catalog', 'verified')}"
            f"{tag('sizes: table total divided evenly (estimate)', 'unverified')}{more}</div><div class=bars style='margin-top:6px'>{rows}</div>")


def _step(s: dict, plan: dict, checked: dict | None) -> str:
    cls = "read" if s["effect"] == "read" else ("" if s["reversible"] else "irr")
    tags = [tag("reads only") if s["effect"] == "read" else tag("reversible", "verified", "; ".join(s["undo_sql"])) if s["reversible"]
            else tag("not reversible", "rejected")]
    if s.get("locks"):
        tags.append(tag(f"locks: {s['locks']}"))
    tags += _estimate_tags(s.get("estimate"))
    if checked:
        tags.append(tag(f"sandbox: passed · {checked['ms'] / 1000:.1f} s", "verified", checked.get("detail", "")) if checked["ok"]
                    else tag("sandbox: not run" if checked.get("skipped") else "sandbox: failed", "rejected", checked.get("detail", "")))
        if checked.get("detail") and (not checked["ok"] or s["phase"] in ("backfill", "confirm")):
            tags.append(f"<span class=hint>{e(checked['detail'][:160])}</span>")
    hints = "".join(f"<span class=hint>{e(c)}</span>" for c in s.get("chips") or [])
    pp = s.get("per_partition")
    statements = list(s["sql"]) + ([pp["template"]] if pp else [])
    sql = "".join(f"<pre>{e(x)}</pre>" for x in statements)
    alt = "".join(f"<pre>{e(x)}</pre>" for x in s.get("alternative_sql") or [])
    return (f"<li class='{cls}'><span class=stepn>{s['n']}</span><div><div class=steprow><b>{e(s['title'])}</b><span class=phase>{e(s['phase'].replace('_', ' '))}</span>"
            f"{''.join(tags)}</div>"
            + (f"<div class=chips>{hints}</div>" if hints else "") + (_partitions(pp) if pp else "")
            + f"<details><summary>SQL · {e(s['file'])}</summary>{sql}{'<b>Alternative</b>' + alt if alt else ''}</details></div></li>")


def _overview(plan: dict) -> str:
    """The steps as one strip, in order: number, phase, and a red border where there is no way back."""
    arrow = "<span class=arrow>→</span>"
    nodes = [f"<div class='node {'' if s['reversible'] else 'irr'}'><span class=n>{s['n']}</span>{e(s['phase'].replace('_', ' '))}</div>" for s in plan["steps"]]
    return f"<div class=flow>{arrow.join(nodes)}</div>"


def _rollback(plan: dict) -> str:
    rows = []
    for r in plan.get("rollback") or []:
        sql = "".join(f"<pre>{e(x)}</pre>" for x in r["sql"])
        rows.append(f"<div class=keyrow><span class=lbl style='min-width:190px'>{e(r['when'])}</span>"
                    f"{tag('can go back', 'verified') if r['possible'] else tag('no way back', 'rejected')}{tag('loses ' + r['loses'])}"
                    + (f"<details style='margin:0'><summary>SQL · {e(r.get('file', ''))}</summary>{sql}</details>" if sql else "") + "</div>")
    return "<h4>Going back</h4>" + "".join(rows) if rows else ""


def _where(x: dict) -> str:
    return (f"<div class=node><span class=mono>{e(x.get('symbol') or str(x['file']).split('/')[-1])}</span>"
            f"<small>{e(str(x['file']).split('/')[-1])}:{e(x['line'])}</small></div>")


def _code(plan: dict) -> str:
    code = plan.get("code")
    if not code:
        return ""
    out = ["<h4>Code at the same time</h4>"]
    for site in code["call_sites"]:
        out.append(f"<div class=keyrow>{_where(site)}{tag(site['change'], 'verified' if site['change'].startswith('none') else 'unverified')}</div>")
    counts = code.get("reader_counts") or {}
    chips = []
    if counts.get("better"):
        chips.append(tag(f"{counts['better']} other queries line up better with the new key", "verified"))
    if counts.get("same"):
        chips.append(tag(f"{counts['same']} unchanged"))
    if counts.get("worse"):
        chips.append(tag(f"{counts['worse']} use fewer key columns afterwards: review", "rejected"))
    if counts.get("unknown"):
        chips.append(tag(f"{counts['unknown']} could not be judged", "unverified"))
    if code.get("writers"):
        chips.append(tag(f"{len(code['writers'])} writers: covered by the forwarding view"))
    if plan.get("dependent_views"):
        chips.append(tag(f"{len(plan['dependent_views'])} dependent view(s) in the database"))
    if chips:
        out.append(f"<div class=chips>{''.join(chips)}</div>")
    worse = [r for r in code.get("other_readers") or [] if r["effect"] == "worse"]
    if worse:
        out.append(f"<details><summary>Queries to review ({len(worse)})</summary><div class=flow>{''.join(_where(r) for r in worse)}</div></details>")
    return "".join(out)


PATCH_LABEL = {"exact": ("diff: SQL literal located exactly", "verified"), "needs_argument_change": ("diff, plus the bound arguments must be reordered", "unverified"),
               "not_located": ("no diff", "rejected")}


def _diff(text: str) -> str:
    lines = []
    for line in text.splitlines():
        cls = "hunk" if line.startswith("@@") else "add" if line.startswith("+") and not line.startswith("+++") else \
            "del" if line.startswith("-") and not line.startswith("---") else ""
        lines.append(f"<span class={cls}>{e(line)}</span>" if cls else e(line) + "\n")
    return f"<pre class=diff>{''.join(lines)}</pre>"


def _patch(plan: dict) -> str:
    p = plan.get("patch")
    if not p:
        return ""
    label, cls = PATCH_LABEL[p["status"]]
    chips = [tag(label, cls)]
    if p["reason"]:
        chips.append(f"<span class=hint>{e(p['reason'])}</span>")
    if p["file"]:
        chips.append(tag(f"{p['file'].split('/')[-1]}:{p['line']}", "", p["file"]))
        chips.append(tag(f"inside {p['literal']}"))
    if p.get("bind_order"):
        chips.append(tag("new argument order: " + ", ".join(p["bind_order"]), "unverified"))
    chips.append(tag("written to the out dir, not applied"))
    body = (f"<details><summary>Diff · {e(p.get('diff_file', ''))}</summary>{_diff(p['diff'])}</details>" if p["diff"] else
            f"<details><summary>Rewritten query · {e(p.get('sql_file', ''))}</summary><pre>{e(p['new_sql'])}</pre></details>" if p["new_sql"] else "")
    return f"<h4>Code change</h4><div class=chips>{''.join(chips)}</div>{body}"


def _check(result: dict | None) -> str:
    if not result:
        return ""
    probes = "".join(tag(p["label"], "verified" if p["ok"] else "unverified" if p["ok"] is None else "rejected", p["detail"]) for p in result.get("probes") or [])
    rb = result.get("rollback")
    if rb:
        probes += tag("rollback ran on the sandbox" if rb["ok"] else "rollback failed on the sandbox", "verified" if rb["ok"] else "rejected", rb["detail"])
    m = result.get("measure")
    bars = ""
    if m and m.get("after", {}).get("read_rows") is not None:
        bench = m.get("bench") or {}
        whole = max(m["before"].get("read_rows") or 0, m["after"]["read_rows"] or 0, bench.get("read_rows") or 0)
        bars = ("<div class=bars style='margin-top:8px'>" + _bar("before", m["before"].get("read_rows"), whole, f"{m['before'].get('read_rows') or 0:,} rows")
                + (_bar("benchmark said", bench["read_rows"], whole, f"{bench['read_rows']:,} rows", "out") if bench.get("read_rows") is not None else "")
                + _bar("after the plan", m["after"]["read_rows"], whole, f"{m['after']['read_rows']:,} rows", "win" if m["ok"] else "bad") + "</div>")
        if m.get("same_results") is not None:
            probes += tag("same result as before the migration" if m["same_results"] else "result differs from before", "verified" if m["same_results"] else "rejected")
    error = f"<span class=hint>{e(result['error'][:200])}</span>" if result.get("error") else ""
    return f"<h4>Run on the sandbox</h4><div class=chips>{probes}{error}</div>{bars}"


def plan_html(plan: dict, result: dict | None = None) -> str:
    """One plan as a block for its finding's section."""
    if result and result.get("fingerprint") != fingerprint(plan):
        result = None           # a sandbox result for other statements says nothing about these
    checked = {s["id"]: s for s in (result or {}).get("steps") or []}
    v = plan["variant"]
    head = [tag("sandbox check passed", "verified") if result and result["ok"] else tag("sandbox check failed", "rejected") if result else
            tag("not run anywhere", "unverified", "codecop apply --check runs it on the sandbox")] if plan.get("steps") else []
    sizes = plan.get("sizes") or {}
    size_tags = []
    if plan.get("steps") and sizes.get("rows"):
        size_tags.append(tag(f"{sizes['source']}: {sizes['rows']:,} rows" + (f", {human_bytes(sizes['bytes_on_disk'])}" if sizes.get("bytes_on_disk") else "")
                             + (f", {sizes['partitions']} partitions" if sizes.get("partitions") else ""),
                             "verified" if sizes["source"] == "real catalog" else "unverified"))
    size_tags += _estimate_tags(plan.get("estimates"))
    warnings = "".join(tag(w["detail"][:140], "rejected" if w["code"] in ("dedup_key_changes", "duplicates_possible") else "unverified") for w in plan.get("warnings") or [])
    if plan["status"] != "planned":
        return (f"{MARK}id='plan-{e(plan['finding'])}'><header>{tag('no plan', 'rejected')}<h3>{e(v['change'])}</h3></header>"
                f"<div class=chips><span class=hint>{e(plan['reason'])}</span></div></div>")
    title = "Migration plan" if plan.get("steps") else "Code change"
    steps = ("<h4>Steps, in order</h4>" + _overview(plan) + f"<ol class=steps>{''.join(_step(s, plan, checked.get(s['id'])) for s in plan['steps'])}</ol>"
             if plan.get("steps") else "")
    return (f"{MARK}id='plan-{e(plan['finding'])}'><header>{tag(plan['delivery'])}<h3>{title}: {e(v['change'])}</h3>{''.join(head)}"
            f"{tag('files written; nothing was run on a real database')}</header>"
            + (f"<div class=chips>{''.join(size_tags)}{warnings}</div>" if size_tags or warnings else "")
            + steps + (_check(result) if plan.get("steps") else "") + (_rollback(plan) if plan.get("steps") else "")
            + (_code(plan) if plan.get("steps") else "") + _patch(plan) + "</div>")


def inject(page: str, plan_doc: dict | None, check_doc: dict | None = None, finding_ids: dict[str, str] | None = None) -> tuple[str, int]:
    """Add each plan to its finding's section of a rendered report. Returns the page and how many plans were placed.

    `finding_ids`: finding label -> the finding's stable id in the findings the page was rendered from; a plan made for
    another finding that now carries the same label is left out."""
    if not plan_doc or not plan_doc.get("plans") or MARK in page:
        return page, 0
    results = {r["finding"]: r for r in (check_doc or {}).get("results") or []}
    placed = 0
    for plan in plan_doc["plans"]:
        if finding_ids is not None and finding_ids.get(plan["finding"]) != plan["id"]:
            continue
        start = page.find(f"<section class=finding id='{html.escape(plan['finding'])}'>")
        end = page.find("</section>", start) if start >= 0 else -1
        if end < 0:
            # a table suggestion of an advisor: its row in "Access paths, per table" holds a place for its plan
            mark = f"<!--codecop-plan:{html.escape(plan['finding'])}-->"
            at = page.find(mark)
            if at < 0:
                continue
            end = at + len(mark)
        page = page[:end] + plan_html(plan, results.get(plan["finding"])) + page[end:]
        placed += 1
    if placed and "</style>" in page:
        page = page.replace("</style>", CSS + "</style>", 1)
    return page, placed
