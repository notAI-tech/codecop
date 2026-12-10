"""Workflow starts the rules in outbound_calls.toml cannot name or cannot see (parsed, no model).

1. Names. A workflow started with a constant defined elsewhere in the repository (`SweepWorkflowName`,
   `pkg.WorkflowName`, `RUN_WORKFLOW`) gets the constant's string value: same file first, then the package or module
   the qualifier names, then the one value the repository gives that name. Otherwise the name stays as written.
2. Temporal's HTTP API. A function that puts one of its parameters into a start request's body
   (`"workflowType": {"name": p}`) starts that workflow; so does a function that passes its own parameter on at that
   place (a wrapper of a wrapper). Each call of such a function whose argument there is a string literal or a constant
   is a workflow start, kept like the calls the rules find (and traced to its entry points the same way).

Constants read: Rust `const X: &str = ".."`, Go `const X = ".."` (also inside `const ( .. )`), Python and TS/JS
module or class constants `X = ".."` / `const X = ".."`.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path

from .base import is_test_path, read_text

CONST = {
    "rust": [re.compile(r"""\bconst\s+([A-Za-z_]\w*)\s*:\s*&(?:'static\s+)?str\s*=\s*"([^"\\\n]*)"\s*;""")],
    "go": [re.compile(r"""(?m)^\s*(?:const\s+)?([A-Za-z_]\w*)\s+(?:string\s+)?=\s*"([^"\\\n]*)"\s*(?://[^\n]*)?$""")],
    "python": [re.compile(r"""(?m)^(?:[ \t]{4}|\t)?([A-Z_][A-Z0-9_]*)\s*(?::\s*[\w\[\]]+\s*)?=\s*["']([^"'\\\n]*)["']\s*(?:#[^\n]*)?$""")],
    "typescript": [re.compile(r"""\b(?:export\s+)?const\s+([A-Za-z_]\w*)\s*(?::\s*\w+\s*)?=\s*['"`]([^'"`$\\\n]*)['"`]""")],
}
GO_CONST_BLOCK = re.compile(r"(?ms)^const\s*\((.*?)^\)")
SIG = {
    "rust": re.compile(r"\bfn\s+(\w+)\s*(?:<[^>{]*>)?\s*\("),
    "go": re.compile(r"\bfunc\s+(?:\([^)]*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\s*\("),
    "python": re.compile(r"\bdef\s+(\w+)\s*\("),
    "typescript": re.compile(r"(?:\bfunction\s+(\w+)\s*(?:<[^>]*>)?\s*\(|^\s*(?:(?:public|private|protected|static|async|export)\s+)*(\w+)\s*(?:<[^>]*>)?\s*\((?=[^)]*\)\s*(?::[^{=]*)?\{))", re.M),
}
# the start request's body of Temporal's HTTP API: the workflow type's name is the parameter
HTTP_START = re.compile(r"""['"]?workflowType['"]?\s*:\s*\{\s*['"]?name['"]?\s*:\s*([A-Za-z_]\w*)""")
SELF = {"self", "&self", "&mut self", "mut self", "cls", "this"}


def _lang_files(by_lang: dict[str, list[str]]) -> dict[str, list[str]]:
    return {l: [f for f in fs if not is_test_path(f)] for l, fs in by_lang.items() if l in CONST}


def constants(root: Path, by_lang: dict[str, list[str]], texts: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    """name -> [(file, value)]."""
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for lang, files in _lang_files(by_lang).items():
        for f in files:
            src = texts.get(f)
            if src is None:
                continue
            if lang == "go":        # only constants: inside `const ( .. )` or after `const`
                parts = [b.group(1) for b in GO_CONST_BLOCK.finditer(src)] + re.findall(r"(?m)^const\s+[^(\n][^\n]*$", src)
                for p in parts:
                    for m in CONST["go"][0].finditer(p):
                        out[m.group(1)].append((f, m.group(2)))
                continue
            for rx in CONST[lang]:
                for m in rx.finditer(src):
                    out[m.group(1)].append((f, m.group(2)))
    return out


def resolve(expr: str, file: str, index: dict) -> str | None:
    """A string literal, or a constant named by `expr` as seen from `file`; None when not one value."""
    e = expr.strip().lstrip("&*").strip()
    m = re.fullmatch(r"""[rbuf]?(?:"([^"\\\n]*)"|'([^'\\\n]*)'|`([^`$\\\n]*)`)(?:\.to_string\(\)|\.into\(\)|\.to_owned\(\))?""", e)
    if m:
        return next(g for g in m.groups() if g is not None)
    if not re.fullmatch(r"[A-Za-z_][\w.:]*", e):
        return None
    bits = [b for b in re.split(r"::|\.", e) if b and b not in ("self", "Self", "this", "crate", "super")]
    if not bits:
        return None
    name, qual = bits[-1], (bits[-2] if len(bits) > 1 else "")
    cands = index.get(name) or []
    if not cands:
        return None
    for pick in (lambda f: f == file,
                 lambda f: bool(qual) and Path(f).stem == qual and os.path.dirname(f) == os.path.dirname(file),
                 lambda f: bool(qual) and (os.path.basename(os.path.dirname(f)) == qual or Path(f).stem == qual),
                 lambda f: not qual and os.path.dirname(f) == os.path.dirname(file),
                 lambda f: True):
        vals = {v for f, v in cands if pick(f)}
        if len(vals) == 1:
            return vals.pop()
        if len(vals) > 1:
            return None
    return None


def _params(lang: str, text: str, open_at: int) -> list[str]:
    from .outbound import _args
    out = []
    for a in _args(text, open_at):
        a = a.strip()
        if a in SELF or not a:
            continue
        a = re.sub(r"^(?:mut\s+|\*\*?|\.\.\.)", "", a)
        if lang == "go":
            name = a.split()[0] if a.split() else ""
        else:
            name = re.split(r"[\s:=?]", a, 1)[0]
        out.append(name)
    return out


def _functions(lang: str, src: str) -> list[tuple[str, int, int, list[str]]]:
    """(name, start, end, params) of each function; a function ends where the next one starts."""
    rx = SIG[lang]
    found = []
    for m in rx.finditer(src):
        name = next((g for g in m.groups() if g), "")
        if name in ("if", "for", "while", "switch", "catch", "return", "match"):
            continue
        found.append((name, m.start(), m.end(), _params(lang, src, m.end())))
    return [(n, s, found[i + 1][1] if i + 1 < len(found) else len(src), p) for i, (n, s, _, p) in enumerate(found)]


def _wrappers(texts: dict[str, tuple[str, str]]) -> dict[tuple[str, int], set[int]]:
    """(function name, parameter count) -> the parameter indexes that name the workflow. Several functions may share a
    name; a call is read at each index its name and argument count allow."""
    funcs = {f: _functions(lang, src) for f, (lang, src) in texts.items()}
    wrappers: dict[tuple[str, int], set[int]] = defaultdict(set)
    for f, (lang, src) in texts.items():
        for m in HTTP_START.finditer(src):
            for name, s, e, params in funcs[f]:
                if s <= m.start() < e and m.group(1) in params:
                    wrappers[(name, len(params))].add(params.index(m.group(1)))
    from .outbound import _args
    seen: set[tuple[str, int, str]] = set()
    for _ in range(4):          # a wrapper of a wrapper
        grew = False
        for f, (lang, src) in texts.items():
            for name, s, e, params in funcs[f]:
                if not params or (name, s, f) in seen:
                    continue
                body = src[s:e]
                for (w, n), ks in list(wrappers.items()):
                    for c in re.finditer(r"(?<![\w])" + re.escape(w) + r"\s*\(", body):
                        if c.start() < 40 and re.search(r"\b(?:fn|def|func|function)\s+$", body[:c.start()]):
                            continue
                        args = _args(body, c.end())
                        if len(args) != n:
                            continue
                        for k in ks:
                            a = args[k].strip().lstrip("&*")
                            if a in params:
                                wrappers[(name, len(params))].add(params.index(a))
                                seen.add((name, s, f))
                                grew = True
        if not grew:
            break
    return dict(wrappers)


def extend(root: Path, by_lang: dict[str, list[str]], calls: list[dict]) -> list[dict]:
    """`calls` with workflow names resolved through constants, plus the starts made through HTTP API wrappers."""
    texts: dict[str, str] = {}
    langs: dict[str, str] = {}
    for lang, files in _lang_files(by_lang).items():
        for f in files:
            src = read_text(root / f)
            if src:
                texts[f], langs[f] = src, lang
    if not texts:
        return calls
    index = constants(root, by_lang, texts)
    for c in calls:
        if c.get("kind") in ("workflow", "activity") and re.fullmatch(r"[A-Za-z_]\w*", c.get("path") or "") and c["path"] in index:
            v = resolve(c["path"], c["file"], index)
            if v:
                c["path"] = v
    starters = {f: (langs[f], s) for f, s in texts.items() if "workflowType" in s}
    if not starters:
        return calls
    have = {(c["file"], c["line"]) for c in calls}

    def add(f: str, pos: int, name: str, src: str) -> None:
        line = src.count("\n", 0, pos) + 1
        if (f, line) not in have:
            have.add((f, line))
            calls.append({"kind": "workflow", "method": "", "path": name, "host_hint": "", "lib": "workflow (HTTP API)",
                          "file": f, "line": line, "language": langs[f]})
    for f, (lang, src) in starters.items():         # a body that names the workflow itself (a constant, a literal)
        for m in HTTP_START.finditer(src):
            params = next((p for n, s0, e0, p in _functions(lang, src) if s0 <= m.start() < e0), [])
            if m.group(1) not in params:
                v = resolve(m.group(1), f, index)
                if v:
                    add(f, m.start(), v, src)
    wrappers = _wrappers({f: (langs[f], s) for f, s in texts.items()
                          if f in starters or any(w in s for w in ("workflow", "Workflow", "WORKFLOW"))})
    if not wrappers:
        return calls
    from .outbound import _args
    call_rx = re.compile(r"(?<![\w])(" + "|".join(re.escape(w) for w in {w for w, _ in wrappers}) + r")\s*\(")
    for f, src in texts.items():
        lang = langs[f]
        for m in call_rx.finditer(src):
            before = src[max(0, m.start() - 12):m.start()]
            if re.search(r"\b(?:fn|def|func|function)\s+$", before):
                continue        # the definition, not a call
            args = _args(src, m.end())
            ks = wrappers.get((m.group(1), len(args))) or set()
            name = next((v for v in (resolve(args[k], f, index) for k in sorted(ks)) if v), None)
            if not name or not re.fullmatch(r"[\w.\-:/]+", name):
                continue
            add(f, m.start(), name, src)
    return calls
