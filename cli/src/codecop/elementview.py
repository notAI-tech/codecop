"""Offline, change-specific UI inspection from codecop view."""
import json
from html import escape

from .proofs import change, elements, items, settings_of, store
from .proofs.element_images import locate


def _screens(root, ch, st, config, report):
    records = store.load(root)
    if not any(r.get("kind") == "screen" for r in records):
        return []
    paths = {r["file"] for r in report["elements"] if r["status"] in ("added", "modified")}
    found = []
    if paths:
        items._screens(root, ch, {f["path"]: f for f in ch["files"]}, sorted(paths), st, config,
                       found, [], {"also": [], "elements": {}}, set(), [])
    return store.apply(found, records, root, bool(st["only_codecop_proof"]), base=ch["base"])


def build(root, folder, config, base=None):
    st = settings_of(config)
    try:
        ch = change.read(root, base, setting=st["base"], scratch=st["scratch_globs"])
    except change.ChangeError:
        if base:
            raise
        return ""
    report = elements.inspect(root, ch)
    if not report:
        return ""
    from .archmap.investigation_cli import cached
    from .archmap import behavior
    try:
        notes = behavior.current(root, ch["base"], ch["head"])
    except (OSError, change.ChangeError):
        notes = []
    proposals = [
        dict(element=row["id"], claim=note["after"], at=note["after_at"],
             unresolved=note.get("unresolved", ""), before=note.get("before", ""),
             before_at=note.get("before_at", []), author=True,
             **{key: note[key] for key in ("rule", "example") if key in note})
        for row in report["elements"] if row["status"] != "removed"
        for note in behavior.matching(row, notes, report["elements"])
    ]
    proposals.extend(cached(root, ch, report, config))
    if proposals:
        # Keep agent interpretations out of the static trace cache and hosted payload.
        report = {**report, "investigations": proposals}
    images = locate(root, report, _screens(root, ch, st, config, report))
    report.update({k: ch[k] for k in ("base", "commit", "dirty")})
    (folder / "ui.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    (folder / "ui.html").write_text(render(report, images), encoding="utf8")
    return f'<nav><h2>UI changes</h2><a href="ui.html">Inspect elements ({len(report["elements"])}) →</a></nav>'


def _caption(record):
    return " · ".join(escape(record[k]) for k in ("state", "status", "by"))


def _lineage(row):
    parts = []
    for path in row.get("lineage", []):
        steps = []
        for s in path["steps"]:
            verdict = " · changed line" if s["changed"] else ""
            location = escape(f'{s["file"]}:{s["line"]}')
            steps.append(f'<li><small>{s["kind"]} · {s["confidence"]}{verdict}</small>'
                         f'<code>{escape(s["label"])}</code><span>{location}</span></li>')
        opened = " open" if row["status"] == "affected" and any(s["changed"] for s in path["steps"]) else ""
        query = next((s for s in path["steps"] if s["kind"] == "query"), None)
        caption = path["route"]
        if query:
            caption += f" · {query['file'].split('/')[-1]}:{query['line']}"
        parts.append(f'<details class="route"{opened}><summary>{escape(caption)}</summary>'
                     f'<ol>{"".join(steps)}</ol></details>')
    if not parts:
        return ""
    return '<h3>Possible data paths</h3><p>Linked steps have a direct code reference. Inferred steps need review.</p>' + "".join(parts)


def _origins(row):
    facts = {}
    gaps = {}
    for path in row.get("lineage", []):
        if path["stop"]:
            gaps[path["stop"]] = None
        for step in path["steps"]:
            if step["kind"] not in ("table", "calculation", "column") and not step["changed"]:
                continue
            key = (step["file"], step["line"], step["label"])
            prefix = "Changed · " if step["changed"] else ""
            location = escape(f'{step["file"].split("/")[-1]}:{step["line"]}')
            facts[key] = f'<li>{prefix}<code>{escape(step["label"])}</code><span>{location}</span></li>'
    if not facts and not gaps:
        return ""
    notes = "".join(f'<p>{escape(note)}</p>' for note in gaps)
    return f'<div class="origins"><small>Inferred backend sources</small><ul>{"".join(facts.values())}</ul>{notes}</div>'


def _interpretations(row, proposals):
    parts = []
    for item in proposals:
        if item["element"] != row["id"]:
            continue
        title = "Coding agent report" if item.get("author") else "Agent interpretation"
        parts.append(f"<small>{title} · source review only</small>")
        if item.get("rule"):
            parts.append(f'<h3>{escape(item["rule"])}</h3>')
        if item.get("before"):
            parts.append(f'<p>Before · {escape(item["before"])}</p>')
            parts.append("<p>" + " → ".join(escape(ref) for ref in item["before_at"]) + "</p>")
        prefix = "After · " if item.get("before") else ""
        parts.append(f'<p>{prefix}{escape(item["claim"])}</p>')
        if example := item.get("example"):
            parts.append(f'<p>Example · {escape(example["before"])} → {escape(example["after"])}'
                         f' · <code>{escape(example["at"])}</code></p>')
        parts.append("<p>" + " → ".join(escape(ref) for ref in item["at"]) + "</p>")
        if item["unresolved"]:
            parts.append(f'<p>Unresolved · {escape(item["unresolved"])}</p>')
    return "".join(parts)


def _details(row, recordings, proposals=()):
    def field(name, values, fallback=""):
        value = "<br>".join(escape(str(v)) for v in values) or fallback
        return f"<dt>{name}</dt><dd>{value}</dd>" if value else ""

    matched = [_caption(recordings[sha]) for sha in row.get("boxes", {}) if sha in recordings]
    evidence = "<br>".join(matched) or "No matching screenshot label"
    prev = row.get("previous")
    earlier = ""
    if prev:
        earlier = field(f'Before · line {prev["line"]}', [*prev["fields"], *prev["steps"], *prev["options"], *prev["routes"]],
                        "Source unresolved")
    return f"""<article id="ui-{row['id']}"><small>{row['status']} · {row['kind']}</small>
<h2>{escape(row['label'])}</h2>
<p>{escape(row["meaning"])}</p>{_origins(row)}{_interpretations(row, proposals)}
<small>Screen evidence · label match only</small><p>{evidence}</p>
<details><summary>Frontend calculation and source</summary><dl>
{field('Data fields', row['fields'], 'Unresolved')}
{field('Calculation', row['steps'])}
{field('Query', [row['hook']] if row['hook'] else [])}
{field('Query parameters', [' · '.join(row['options'])])}
{field('Possible API paths', row['routes'], 'Unresolved') if not row.get('lineage') else ''}
{earlier}
{field('Source' + (' at base' if row['status']=='removed' else ''), [row['file'] + ':' + str(row['line']), row['component']])}
{field('Related lines', [', '.join(map(str,row['refs']))])}
</dl></details>{_lineage(row)}</article>"""


def render(report, images):
    rows = report["elements"]
    recordings = report.get("recordings", {})
    buttons, pictures = [], []
    for r in rows:
        buttons.append(f'<a href="#ui-{r["id"]}">{escape(r["label"])} <small>{r["kind"]}</small></a>')
    for sha, path in images.items():
        links = []
        for r in rows:
            if sha not in r.get("boxes", {}):
                continue
            x, y, w, h = r["boxes"][sha]
            links.append(f'<a aria-label="Inspect {escape(r["label"])} {r["kind"]}" href="#ui-{r["id"]}" '
                         f'style="left:{x/100}%;top:{y/100}%;width:{w/100}%;height:{h/100}%"></a>')
        pictures.append(f'<div class="caption">{_caption(recordings[sha])}</div><figure><img src="{escape(path.as_uri())}" alt="Recorded screen">{"".join(links)}</figure>')
    prompt = ("Select a highlighted label or choose an element below." if pictures else
              "Choose an element below. No screenshot labels could be matched.")
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src file:; script-src 'unsafe-inline'">
<title>UI changes · CodeCop</title><style>{STYLE}</style>
<header><a href="index.html">‹ CodeCop</a> / UI changes
<span>{report['base'][:8]} → {report['commit'][:8]}{' + working tree' if report['dirty'] else ''}</span></header>
<h1>Inspect UI impact</h1><p>{prompt} Static traces and label matches are review aids. They do not verify the displayed values.</p>
{'<p>Skipped files · ' + escape(', '.join(report['skipped'])) + '</p>' if report['skipped'] else ''}
{("<p><b>Review question</b> · " + escape(question) + "</p>") if (question := report.get("question")) else ""}
<main><section>{pictures[0] if pictures else ''}<nav>{''.join(buttons)}</nav>{''.join(pictures[1:])}</section>
<aside>{''.join(_details(r, recordings, report.get("investigations", [])) for r in rows)}</aside></main>
<script>
function select() {{
 const panels = [...document.querySelectorAll('article')];
 const active = panels.find(p => '#'+p.id === location.hash) || panels[0];
 if (!active) return;
 panels.forEach(p => p.hidden = p !== active);
 document.querySelectorAll('main a').forEach(a => a.setAttribute('aria-current', a.hash === '#'+active.id));
 if (location.hash) active.scrollIntoView({{block:'start'}});
}}
window.addEventListener('hashchange',select);select();
</script></html>"""


STYLE = """
*{box-sizing:border-box}
body{overflow-wrap:anywhere;background:#f6f4ed;color:#22251f;font:15px/1.55 system-ui;margin:auto;padding:2vw 4vw;max-width:1700px}
header{border-bottom:1px solid #d5d3c8;padding:12px 0}header span{float:right;font:13px monospace}
h1,h2{letter-spacing:-.035em;line-height:1.12;margin:22px 0 10px}h2{margin-top:6px}
p{color:#55574e}main{display:grid;grid-template-columns:minmax(0, 1.8fr) minmax(345px,1fr);gap:20px}
a{color:#066051;text-decoration:none;font-weight:600}
summary{font-weight:600;cursor:pointer;color:#066051}.caption{margin:10px 0 6px;font-size:13px;color:#55574e}figure{position:relative;margin:0 0 16px}img{width:100%;display:block;border-radius:10px}
figure a{position:absolute;outline:2px solid #008375;outline-offset:3px;background:#18ccaa1a;border-radius:2px}
figure a:focus-visible,figure a:hover,figure a[aria-current=true]{outline:4px solid #df8500;background:#ffcf313a}
nav{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px;margin-bottom:20px}
nav a,article{background:#fffefa;border:1px solid #dad9cf;border-radius:10px;padding:12px;overflow-wrap:anywhere}
nav a:is(:hover,[aria-current=true]){background:#d9f4eb;border-color:#057b69}
article{padding:22px;scroll-margin-top:14px}dt,small{text-transform:uppercase;letter-spacing:.08em;color:#676859;font:600 11px system-ui}
small{display:block}dt{margin:18px 0 5px}dd{margin:0;font:14px/1.5 monospace}article p{border-top:1px solid #ddd;padding-top:12px;font-size:13px}
.origins{background:#f0f6f2;border-radius:8px;padding:14px;margin:12px 0}.origins ul{list-style:none;padding:0;margin:0}.origins li{margin-top:10px}.origins span{display:block;color:#55574e;font-size:12px}.route{margin-top:12px;border-top:1px solid #dedbd2;padding-top:10px}
.route summary{font:600 13px/1.5 monospace}.route ol{padding:0;margin:12px 0;list-style:none}
.route li{border-left:2px solid #9cc6ba;padding:0 0 16px 14px;position:relative}
.route li:before{position:absolute;content:"";width:9px;height:9px;top:2px;left:-5px;background:#066051;border-radius:50%}
.route span{display:block;color:#63675c;font-size:12px}.route code{font-size:14px}
@media(min-width:851px){section{position:sticky;top:10px;align-self:start;max-height:96vh;overflow:auto}}
@media(max-width:850px){main{display:block}header span{float:none;display:block}article{position:static}}
"""
