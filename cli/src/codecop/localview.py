"""Offline project page. Keep private history outside scan outputs and the working tree."""
from datetime import datetime
from html import escape
from pathlib import Path
import re
import webbrowser

import typer

from . import elementview, history, learnings, onboarding, siblings, statedir, teamsync, worklog
from .archmap import view
from .onboard_discovery import discover
from .proofs import store
from .proofs.github import MEDIA


def esc(value):
    return escape(str(value))


def attachment(root, record):
    file = (record.get("evidence") or {}).get("file") or {}
    digest = str(file.get("sha256", ""))
    ext = Path(str(file.get("stored", ""))).suffix.lower()
    if ext not in MEDIA or not re.fullmatch("[a-f0-9]{64}", digest):
        return ""
    path = store.folder(root) / "files" / (digest + ext)
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return ""
    return f'<a href="{esc(path.as_uri())}">Open recording ↗</a>'


def section(title, rows, hint, empty):
    return (f'<section><h2>{title} <small>{len(rows)}</small></h2><p>{hint}</p>'
            + ("".join(rows) or f'<p>{empty}</p>') + '</section>')


def entry(title, meta, body="", link=""):
    return (f'<article><b>{esc(title)}</b><small>{esc(meta)}</small>'
            + (f'<div>{esc(body)}</div>' if body else "") + link + '</article>')


def build(root, base=None):
    from .cli import load_config
    cfg = load_config(root)
    paths = siblings.paths_of(root, cfg)
    name = siblings.project_name(root, cfg)
    project = discover(root, paths)
    out = statedir.out_dir(root)
    folder = statedir.repo_dir(root) / "viewer"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    notes = learnings.Store(root, out)
    # A membership change invalidates a combined map even when the file still exists.
    expected = {str(p) for p in [root, *paths]}
    arch = None
    for checkout in [root, *paths]:
        saved = statedir.out_dir(checkout, migrate=False) / "archmap.json"
        if saved.is_file() and set(onboarding.state(checkout).get("mapped", [])) == expected:
            arch = saved
            break
    links = '<p>Run <code>codecop init</code> to build the architecture map.</p>'
    if arch:
        typer.echo("Preparing the saved architecture map…")
        try:
            model, built = view.load(arch)
            stats = view.write(model, folder / "map", built_at=built, store=notes)
            links = (f'<p>{stats["entries"]:,} entry points · {stats["stores"]:,} stores · '
                     f'{stats["values"]:,} values · {esc(built)}</p>'
                     + "".join(f'<a href="map/index.html#{key}">{label} ↗</a>'
                               for key, label in [("areas", "Areas"), ("system", "System"),
                                                  ("trace", "Trace"), ("logic", "Business logic")]))
        except (ValueError, KeyError, OSError, TypeError) as exc:
            typer.echo(f"Map unavailable: {exc}", err=True)
            links = '<p>Map unavailable. Run <code>codecop init --rebuild</code> to refresh it.</p>'
    report = out / "report.html"
    if report.is_file():
        links += f'<a href="{esc(report.as_uri())}">Scan report ↗</a>'
    knowledge = [entry(n["title"], " · ".join([history.fixes_words(history.facts(n)) if history.is_history(n) else n["kind"],
                                          n["basis"], n["id"], *n["about"]]),
                       n.get("text") or n.get("value"))
                 for n in sorted(notes.entries(), key=lambda n: n["updated"], reverse=True) if n["status"] == "active"]
    questions = [entry(q["text"], q.get("guess", "")) for q in onboarding.questions(root, project)]
    recent = worklog.handle(root, "", False, "project", remote=True, offline=True)[1]["items"]
    work = [entry(r["title"], f'{r["id"]} · {r["status"]} · {datetime.fromtimestamp(r["updated"]):%d %b %Y} · '
                  f'{len(r["sessions"])} sessions · {r["elapsed_seconds"]}s', worklog._timeline(r)) for r in recent]
    evidence = []
    for record in reversed(store.load(root)):
        commit = (record.get("at") or {}).get("commit", "")[:8]
        meta = [record.get(k) for k in ("kind", "where", "type", "basis", "by", "when")]
        detail = [record.get(k) for k in ("outcome", "result", "reason", "found", "because")]
        evidence.append(entry(record.get("state") or record["item"], " · ".join(filter(None, [*meta, commit])),
                              " · ".join(filter(None, detail)), attachment(root, record)))
    stamp = datetime.now().strftime("%d %b %Y · %H:%M")
    page = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>{esc(name)} · CodeCop</title><style>{STYLE}</style>
<header><strong>◩ CodeCop</strong> Local snapshot · {stamp}</header>
<main><h1>{esc(name)}</h1><p>{esc(project['summary'])}</p>
<p>Current checkout · <b>{esc(root.name)}</b> {esc(''.join(' / ' + p.name for p in paths))}</p>
<p>{esc(teamsync.status_text(root))}</p>
{elementview.build(root, folder, cfg, base)}
<nav><h2>Architecture</h2>{links}</nav>
<input type="search" aria-label="Filter records" placeholder="Search notes, questions, work and evidence" spellcheck="false">
<p id="matches" role="status"></p>
{section("Knowledge", knowledge, "Active notes for this checkout", "Ask your agent to remember a project decision.")}
{section("Open questions", questions, "Answer with codecop init or your coding agent.", "No setup questions outstanding.")}
{section("Recent work", work, "Last 10 project items on this machine · Session times include idle time. Test results are agent reports.", "No local work recorded.")}
{section("Evidence", evidence, "Recorded history across commits. Results may have changed.", "No evidence recorded.")}
<footer>Private to this machine · Run <code>codecop view</code> again to refresh.</footer></main>
<script>
const search = document.querySelector('input');
search.oninput = () => {{
  const term = search.value.trim().toLowerCase();
  let count = 0;
  for (const section of document.querySelectorAll('section')) {{
    let found = 0;
    for (const row of section.querySelectorAll('article')) {{
      row.hidden = !row.textContent.toLowerCase().includes(term);
      if (!row.hidden) found++;
    }}
    section.hidden = !!term && !found;
    section.querySelector('small').textContent = found;
    count += found;
  }}
  document.querySelector('#matches').textContent = term ? count + ' matching records' : '';
}};
</script></html>"""
    index = folder / "index.html"
    index.write_text(page, encoding="utf-8")
    return index


def view_cmd(path: Path = typer.Argument(Path("."), exists=True, file_okay=False),
             base: str | None = typer.Option(None, "--base", help="Compare UI changes against this ref."),
             no_open: bool = typer.Option(False, "--no-open", help="Print the file location without opening a browser.")):
    """Browse saved architecture, knowledge, questions, recent work and evidence offline."""
    from .proofs.change import ChangeError
    try:
        index = build(path.resolve(), base)
    except ChangeError as exc:
        raise typer.BadParameter(str(exc), param_hint="--base") from exc
    typer.echo(index)
    if not no_open:
        webbrowser.open(index.as_uri())


STYLE = """
*{box-sizing:border-box}body{margin:auto;padding:24px;max-width:980px;background:#f5f2e9;color:#1b1a14;
font:15px/1.55 'Avenir Next',system-ui,sans-serif;overflow-wrap:anywhere}
header,footer,small,p{color:#635f54}header,footer{font-size:14px;padding:16px 0}
header{border-bottom:1px solid #bcb5a0}strong{background:#ffd021;color:#171712;padding:5px 10px;margin-right:16px}
h1{font-size:clamp(30px,5vw,48px);letter-spacing:-.04em;margin:28px 0 0}
h2{font-size:21px;margin:0}h2 small{font:14px monospace}p{margin:4px 0 10px}
nav,article,input{border:1px solid #ddd7c6;background:#fffdf7;padding:16px 20px;border-radius:10px}
nav{margin:24px 0;border-left:5px solid #0b7568}a{display:inline-block;color:#075d54;font-weight:600;margin:6px 20px 0 0}
input{width:100%;font:inherit;color:inherit}section{margin:28px 0}article{margin:6px 0}
article small{display:block}article div{white-space:pre-wrap;margin-top:6px}footer{border-top:1px solid #bcb5a0}
"""
