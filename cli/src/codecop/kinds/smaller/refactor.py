"""Advisory splits and repeated blocks inside the files already parsed for a change.

Whole-function copies have their own repository-wide check. Here exact windows keep
literals intact and require a newly added copy, so editing a caller doesn't flag old debt.
"""

from __future__ import annotations

import re
from collections import defaultdict

from ... import callgraph as CG
from .finders import COPYNOTE, TESTP

FUNCTION_LINES, FUNCTION_ADDED = 80, 15
FILE_LINES, FILE_ADDED = 400, 40
BLOCK = 8
ACTION = re.compile(r"\b(?:if|for|while|return|throw|raise|await)\b|\w+\s*\(|(?<![=!<>])=(?!=)")


def _code(rel, lines):
    return {i: ln.strip() for i, ln in enumerate(lines, 1)
            if ln.strip(" \t\r,;{}[]()") and not CG.is_comment(rel, ln)}


def _blocks(fn, own, code, added, index):
    """Index the first occurrence of each block. Prefer a copy in the diff as the anchor."""
    for i in range(len(own) - BLOCK + 1):
        ns = own[i:i + BLOCK]
        if ns[-1] - ns[0] > BLOCK + 3:
            continue
        key = tuple(code[n] for n in ns)
        if any(len(line) > 300 for line in key):
            continue
        here = (fn, ns[0], ns[-1], all(n in added for n in ns))
        prior = index.setdefault((fn.lang, key), here)
        if prior is here or not (prior[3] or here[3]):
            continue
        if prior[0].file == fn.file and prior[2] >= ns[0]:
            continue
        if len(set(key)) < 6 or sum(bool(ACTION.search(line)) for line in key) < 4:
            continue
        (src, a, b, _), (other, at, _, _) = (here, prior) if here[3] else (prior, here)
        return {"kind": "repeated_block", "file": src.file, "line": a, "end": b, "name": src.symbol,
                "other": {"file": other.file, "line": at, "name": other.name}, "lines": BLOCK - 2,
                "what": f"{BLOCK} lines in `{src.name}` repeat logic in `{other.name}` at {other.file}:{at}",
                "do": "extract a shared helper if both paths should change together"}


def hints(root, change, fns, lines, added, existing):
    """One targeted suggestion per production file. Prefer reuse over splitting."""
    from ...proofs.change import base_text

    if not any(len(ns) >= BLOCK for ns in added.values()):
        return []
    files = {f["path"]: f for f in change["files"]}
    covered = {(h["file"], h["line"]) for h in existing}
    covered.update((h["other"]["file"], h["other"]["line"]) for h in existing if h.get("other"))
    groups = defaultdict(list)
    for fn in fns:
        if fn.file in added and not fn.module and not TESTP.search(fn.file):
            groups[fn.file].append(fn)
    index, splits, repeats = {}, {}, {}
    for rel, group in groups.items():
        if COPYNOTE.search("\n".join(lines[rel][:60])[:3000]):
            continue
        code = _code(rel, lines[rel])
        touched = code.keys() & added[rel]
        # Charge nested handlers to themselves, never to the factory that defines them.
        owners = {}
        for fn in sorted(group, key=lambda f: (f.start, -f.end)):
            for n in range(fn.start, fn.end + 1):
                owners[n] = fn
        own = defaultdict(list)
        for n in code:
            own[owners.get(n)].append(n)
        candidates = []
        for fn in group:
            if fn.inline or fn.abstract or fn.test or (rel, fn.start) in covered:
                continue
            body = own[fn]
            if len(body) >= FUNCTION_LINES and len(touched.intersection(body)) >= FUNCTION_ADDED:
                candidates.append(fn)
            block = _blocks(fn, body, code, touched, index)
            if block:
                repeats.setdefault(block["file"], block)
        large_file = len(code) >= FILE_LINES and len(touched) >= FILE_ADDED
        if rel in repeats or not (candidates or large_file):
            continue
        # Avoid suggesting splits on a move, reformat, or a refactor already making this file smaller.
        before = base_text(root, change, files[rel]) if change.get("base") else None
        if before is None and files[rel].get("status") != "added":
            continue
        growth = len(code) - len(_code(rel, (before or "").splitlines()))
        if candidates and growth >= FUNCTION_ADDED:
            fn = max(candidates, key=lambda f: len(own[f]))
            size = len(own[fn])
            splits[rel] = {"kind": "long_function", "file": rel, "line": fn.start, "end": fn.end,
                           "name": fn.symbol, "size": size, "lines": 0,
                           "what": f"`{fn.name}` now spans {size} lines of code",
                           "do": "consider extracting the new logic into a separately testable helper"}
        elif large_file and growth >= FILE_ADDED:
            splits[rel] = {"kind": "long_file", "file": rel, "line": min(touched), "name": "",
                           "size": len(code), "lines": 0,
                           "what": f"this file grew by {growth} lines of code to {len(code)}",
                           "do": "consider moving the added responsibilities into a focused module"}
    return [*repeats.values(), *(h for rel, h in splits.items() if rel not in repeats)]
