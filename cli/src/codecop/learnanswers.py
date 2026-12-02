""""Your answers" on the laptop: entry-shaped rows built at read time from where they are stored, never copied into the
learnings store. `[heat.entries]` of codecop.toml (shown read-only, with the file to edit), and the console's answers cached
by `codecop learn pull` in <out>/learnings_answers.json (edited in the console, through their own routes)."""

from __future__ import annotations

import json

from . import learnings as L


def local(st: L.Store, about: str = "") -> list[dict]:
    rows: list[dict] = []
    try:
        from .assist import config_of
        entries = ((config_of(st.root).get("heat") or {}).get("entries") or {}) if st.root else {}
    except Exception:       # noqa: BLE001 -- a broken codecop.toml is said by the commands that read it
        entries = {}
    for target, value in (entries.items() if isinstance(entries, dict) else []):
        text = f"{value:,.0f} calls a day" if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)
        rows.append({"kind": "expect", "about": [f"entry:{target}"], "text": L.clean_text(text, 200)[0], "basis": "user",
                     "store": "codecop.toml [heat.entries]", "edit": "edit codecop.toml"})
    if st.out is not None:
        try:
            doc = json.loads((st.out / "learnings_answers.json").read_text())
        except (OSError, ValueError):
            doc = {}
        for a in doc.get("answers") or []:
            if isinstance(a, dict) and a.get("text"):
                rows.append({"kind": a.get("kind") or "decision", "about": [x for x in a.get("about") or [] if isinstance(x, str)],
                             "text": L.clean_text(a["text"], 300)[0], "basis": "user",
                             "store": f"console {a.get('store_label') or a.get('store') or ''}".strip(),
                             "edit": a.get("edit") or "the console"})
    if about:
        want = about if ":" in about else f"table:{about}"
        rows = [r for r in rows if want in r["about"]]
    return rows


def line(r: dict) -> str:
    return f"{r['kind']:9} [{r['basis']}] {', '.join(r['about']) or 'repository'}: {r['text']} (stored in {r['store']}; edit: {r['edit']})"
