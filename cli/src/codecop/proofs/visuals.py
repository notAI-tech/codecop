"""Screen comparisons are captured during prove. Publication only reads matched artifacts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import store


def _view(v, key):
    return (v.get("loaded") and v.get("page_shot") and key in (v.get("visible_keys") or [])
            and v.get("theme_seen") in ("light", "dark") and v.get("theme") in ("light", "dark")
            and type(v.get("width")) is int and v["width"] > 0
            and 200 <= (v.get("status") or 0) < 400
            and not any(v.get(k) for k in ("console_errors", "network_failures", "unmatched_requests", "error"))
            and all(s.get("ok") for s in v.get("steps") or []))


def capture(root, ch, profile, options, setup, view, key, evidence, ui):
    """Render the pinned base with identical profile inputs. The head proof stands on its own."""
    from ..uirender import baseline, run
    from .run import _screen_evidence
    if not ch or ch.get("dirty") or store._HOME is not None or not evidence.get("file"):
        return
    try:
        wanted = options["elements"][0]
        if not _view(view, key) or not str(wanted.get("label") or "").strip():
            return
        with TemporaryDirectory() as tmp, baseline.prepared(root, ch["base"], profile, options["settings"], setup) as prep:
            if not prep:
                return
            result = run.render(root, Path(tmp), profile, **options, widths=[view["width"]], themes=[view["theme"]], _prepared=prep)
            if not result.get("ok"):
                return
            doc = json.loads((Path(tmp) / "ui" / "render" / run.SAFE_ID.sub("_", wanted["target"]) / "result.json").read_text())
            asked = next(a for a in doc["asked"] if a["id"] == wanted["id"])
            if asked["state"] not in ("fine", "problem"):
                return
            other = next(v for v in doc["variants"] if _view(v, asked["key"]) and all(
                v.get(k) == view.get(k) for k in ("theme", "theme_seen", "width", "steps")))
            ev = _screen_evidence(root, Path(tmp), [other["page_shot"]], ui)
            if ev and ev["file"]["sha256"] != evidence["file"]["sha256"]:
                evidence["visual_comparison"] = {"base": ch["base"], "commit": ch["commit"], "before": ev["file"]["sha256"],
                                          "width": view["width"], "theme": view["theme_seen"]}
    except Exception:  # noqa: BLE001 - optional comparison must never discard a successful proof
        return


def _png(root, sha):
    from . import github
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        return
    path = store.folder(root) / "files" / (sha + ".png")
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > github.MAX_FILE:
            return
        with path.open("rb") as f:
            data = f.read(github.MAX_FILE + 1)
        if len(data) <= github.MAX_FILE and hashlib.sha256(data).hexdigest() == sha:
            github._check(data, ".png")
            return data
    except (OSError, ValueError):
        return


def pairs(root, doc):
    """Only fresh, independently captured pairs for this exact base and head."""
    ch = doc.get("change") or {}
    if ch.get("dirty") or not ch.get("base") or not ch.get("commit"):
        return []
    rows = []
    seen = set()
    for it in doc.get("items") or []:
        if it.get("kind") != "screen":
            continue
        for p in it.get("proof") or []:
            if (p.get("status"), p.get("state"), p.get("by")) != ("shown", "works", "codecop"):
                continue
            ev = p.get("evidence") or {}
            c = ev.get("visual_comparison")
            if not isinstance(c, dict) or any(c.get(k) != ch[k] for k in ("base", "commit")):
                continue
            a, b = (ev.get("file") or {}).get("sha256"), c.get("before")
            if (type(c.get("width")) is int and c["width"] > 0 and c.get("theme") in ("light", "dark")
                    and a != b and isinstance(a, str) and a not in seen and _png(root, a) and _png(root, b)):
                rows.append(dict(item=it["id"], state="works", before=b, after=a, width=c["width"], theme=c["theme"]))
                seen.add(a)
    return rows


def collect(root, doc, files, labels):
    from . import github
    doc["visual_pairs"] = []
    for row in pairs(root, doc):
        name = row["before"] + ".png"
        if row["after"] + ".png" not in files:
            continue
        if name not in files:
            data = _png(root, row["before"])
            if not data or len(files) >= 20 or sum(map(len, files.values())) + len(data) > github.MAX_TOTAL:
                continue
            files[name] = data
            labels[name] = ["Screen · before"]
        doc["visual_pairs"].append(row)


def lines(repo, doc, files, labels, commit):
    from . import github
    if not files or not commit:
        return []

    def link(name, title=None, image=False):
        label = title or " / ".join(dict.fromkeys(labels.get(name) or ["Evidence"]))
        url = f"https://github.com/{repo}/blob/{commit}/{name}"
        return f"![{label}]({url}?raw=true)" if image else f"[{label}]({url})"

    out = []
    remaining = dict.fromkeys(files)
    for row in doc.get("visual_pairs") or []:
        before, after = row["before"] + ".png", row["after"] + ".png"
        if before in files and after in files:
            out += [f"**Screen** · {row['width']} px · {row['theme']}", "", "| Before | After |", "| --- | --- |",
                    f"| {link(before, 'Screen · Before', True)} | {link(after, 'Screen · After', True)} |", ""]
            del remaining[before], remaining[after]
            break
    if not out:
        images = [n for n in files if Path(n).suffix in github.IMAGES]
        if images:
            name = min(images, key=lambda n: ("Problem" not in str(labels.get(n)), "Screen" not in str(labels.get(n))))
            out += [link(name, image=True), ""]
            del remaining[name]
    for name in list(remaining):
        if Path(name).suffix in github.MEDIA - github.IMAGES:
            out += ["▶ " + link(name), ""]
            del remaining[name]
            break
    if remaining:
        out += [f"<details><summary>More evidence ({len(remaining)})</summary>", "",
                *["- " + link(name) for name in remaining], "", "</details>", ""]
    return out
