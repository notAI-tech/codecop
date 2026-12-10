"""Data files the code loads as a table of values (a price list, a catalogue), as stores (parsed, no model).

A JSON, YAML or TOML file of the repository is a store (kind `file`) when application code names it in a string
literal: the file's name (`"price_list.json"`), a path ending in it (`"/app/data/x.yaml"`), or its last parts as
separate arguments of a path join (`os.path.join(d, "handlers", "x.json")`). The function whose body holds the literal
reads it, or writes it when the same function opens it for writing or dumps to it; a literal outside every function body
(a module constant, a static) is read by the module. A literal in a URL (`f"https://host/{x}/index.json"`, also split
over lines) is a remote document, and code compiled only for tests (Rust `#[cfg(test)]`) is not a reader. Build and tool configuration files
(`package.json`, `tsconfig.json`, lock files, lint, CI) are not data. An environment variable named on the line or in the
function (`PRICE_LIST_PATH`) is kept as `env`: the path can be overridden there. The same file name in two
repositories is one name to join.py: it asks whether they are one file (copies kept byte-identical, or not).
"""

from __future__ import annotations

import os
import re

from ..discover.base import is_test_path
from .base import Source
from .model import Map, at

DATA_EXT = (".json", ".yaml", ".yml", ".toml")
NOT_DATA = re.compile(r"(?i)^(package(-lock)?|tsconfig.*|jsconfig|composer|bower|lerna|nx|turbo|angular|project|app|"
                      r"\.?eslintrc.*|\.?prettierrc.*|\.?babelrc|renovate|dependabot|cargo|pyproject|poetry|pipfile|"
                      r"docker-compose.*|compose|mkdocs|codecov|\.?pre-commit-config|openapi.*|swagger.*|vercel|netlify|"
                      r"manifest|biome|deno|components|schema|settings|launch|tasks|extensions|go\.work|buf.*|"
                      r"\.?golangci|sqlc|\.?goreleaser|chart|values|kustomization|skaffold|serverless|firebase|"
                      r".*\.lock|.*-lock|.*\.schema)$")
NOT_DATA_DIR = re.compile(r"(?i)(^|/)(\.github|\.gitlab|\.circleci|\.vscode|\.idea|node_modules|vendor|helm|charts|k8s|"
                          r"kubernetes|deploy|deployment|infra|terraform|\.devcontainer|docs?|examples?|fixtures?|testdata|"
                          r"tests?|__tests?__|test_suite|e2e|mocks?|snapshots?|__snapshots__|migrations|\w*scripts|tools|"
                          r"benchmarks?|results|reports?|validation|scenarios|samples?|openapi)(/|$)")
LIT = re.compile(r"""["']([^"'\n]{1,200}?\.(?:json|ya?ml|toml))["']""")
WRITE = re.compile(r"""\bopen\([^)]*["'][wa]\+?b?["']|json\.dump\(|yaml\.(?:safe_)?dump\(|WriteFile\(|fs::write\(|writeFileSync\(|writeFile\(|File::create\(|os\.Create\(""")
ENV_NAME = re.compile(r"""(?:getenv|environ(?:\.get)?|env::var|Getenv|LookupEnv|process\.env)\W{1,3}([A-Z][A-Z0-9_]{2,})|\b([A-Z][A-Z0-9_]*_(?:PATH|FILE|DIR))\b""")
CODE = (".py", ".go", ".rs", ".java", ".kt", ".ts", ".js", ".rb", ".cs", ".php", ".ex", ".exs")


def _data_files(src: Source) -> dict[str, list[str]]:
    """basename (lower) -> repository paths of data files that may be tables of values."""
    out: dict[str, list[str]] = {}
    for f in src.files:
        base = os.path.basename(f)
        stem, ext = os.path.splitext(base)
        if ext.lower() not in DATA_EXT or NOT_DATA.match(stem) or NOT_DATA.match(base) or NOT_DATA_DIR.search(os.path.dirname(f)):
            continue
        if is_test_path(f) or stem.startswith(".") or ".generated" in stem:
            continue
        out.setdefault(base.lower(), []).append(f)
    return out


def _pick(lit: str, cands: list[str]) -> list[str]:
    """The data files a literal names: those whose path ends with the literal's own path parts."""
    parts = [p for p in lit.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    best = [c for c in cands if c.split("/")[-len(parts):] == parts] if parts else []
    return best or (cands if len(cands) == 1 else [])


def apply(m: Map, src: Source) -> dict:
    files = _data_files(src)
    if not files:
        return {}
    counts = {"files": 0, "readers": 0, "writers": 0}
    stores: dict[str, str] = {}
    tests: dict[str, list[tuple[int, int]]] = {}
    for f in src.code_files():
        if not f.endswith(CODE) or NOT_DATA_DIR.search(os.path.dirname(f)):
            continue
        lines = src.lines(f)
        text = "\n".join(lines)
        if not any(e in text for e in DATA_EXT):
            continue
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith(("#", "//", "*", "/*", "--")) or '"""' in s:
                continue
            for lm in LIT.finditer(line):
                lit = lm.group(1)
                base = os.path.basename(lit).lower()
                if base not in files:
                    continue
                joined = re.findall(r"""["']([\w.\-]+)["']""", line[:lm.start()])     # os.path.join(d, "a", "b", "x.json")
                want = "/".join(joined[-3:] + [lit]) if "join" in line[:lm.start()] or "/" in line[:lm.start()] else lit
                hit = _pick(want, files[base]) or _pick(lit, files[base])
                if not hit:
                    continue
                if _in_url(lines, i, lm.start(), lit) or _in_test_item(f, lines, i, tests):
                    continue
                fn, first = src.enclosing(f, i + 1)
                if first and not _in_body(f, lines, first, i):
                    fn, first = "", 0       # outside the function found above it: module level (a static, a constant)
                body ="\n".join(lines[max(first - 1, 0) if first else i: i + 15])
                write = bool(WRITE.search(line)) or (bool(first) and bool(WRITE.search(body)) and not re.search(r"json\.load|yaml\.(?:safe_)?load|ReadFile|read_to_string|include_str|Unmarshal|from_str|readFileSync|\bopen\(", body))
                env = [a or b for a, b in ENV_NAME.findall("\n".join(lines[max(first - 1, 0) if first else i: i + 3]) + "\n" + line)]
                for path in hit:
                    name = os.path.basename(path)
                    sid = stores.get(path)
                    if sid is None:
                        sid = m.id("store", "file:" + path)
                        m.add({"id": sid, "type": "store", "kind": "file", "name": name, "columns": [], "at": at(path, 1),
                               "filled_by": [], "found": "parsed", "path": path})
                        stores[path] = sid
                        counts["files"] += 1
                    if env:
                        m.things[sid].setdefault("env", [])
                        for e in env:
                            if e not in m.things[sid]["env"]:
                                m.things[sid]["env"].append(e)
                    uid = m.id("unit", f"{f}#{fn or '?'}")
                    m.add({"id": uid, "type": "unit", "kind": "function", "name": fn or "", "at": at(f, first or i + 1), "found": "parsed"})
                    _file_link(m, uid, sid, "write" if write else "read", at(f, i + 1))
                    counts["writers" if write else "readers"] += 1
    return {k: v for k, v in counts.items() if v}


def _in_url(lines: list[str], i: int, col: int, lit: str) -> bool:
    """The literal is part of a URL (`f"https://host/{x}/index.json"`, also split over lines): a remote document."""
    if "://" in lit or lit.startswith(("http", "www.")):
        return True
    text, j = lines[i][:col], i
    while j > 0 and j > i - 4 and (re.match(r"""\s*(?:[frbu]{0,2}["'`]|\+)""", lines[j], re.I)
                                   or lines[j - 1].rstrip().endswith(("(", "[", ",", "+", "\\"))):
        j -= 1
        text = lines[j] + "\n" + text
    return "://" in text


def _brace_end(lines: list[str], first: int) -> int | None:
    """0-based index of the line that closes the block opening at or after `first` (1-based); None if not found."""
    depth, opened = 0, False
    for j in range(first - 1, min(len(lines), first + 5000)):
        s = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])\'|//.*', "", lines[j])
        for ch in s:
            if ch == "{":
                depth, opened = depth + 1, True
            elif ch == "}" and opened:
                depth -= 1
                if depth == 0:
                    return j
    return None


def _in_body(f: str, lines: list[str], first: int, i: int) -> bool:
    """Line `i` (0-based) is inside the body of the function defined at line `first` (1-based)."""
    if f.endswith(".py"):
        ind = len(lines[first - 1]) - len(lines[first - 1].lstrip())
        j = first - 1
        while j < i and not lines[j].split("#")[0].rstrip().endswith(":"):     # the header may span lines
            j += 1
        for k in range(j + 1, i + 1):
            t = lines[k]
            if t.strip() and len(t) - len(t.lstrip()) <= ind:
                return False
        return True
    end = _brace_end(lines, first)
    return end is None or end >= i


def _in_test_item(f: str, lines: list[str], i: int, cache: dict) -> bool:
    """Line `i` is inside an item compiled only for tests (Rust `#[cfg(test)]`): test code is not a reader."""
    if not f.endswith(".rs"):
        return False
    spans = cache.get(f)
    if spans is None:
        spans = []
        for j, t in enumerate(lines):
            if re.match(r"\s*#\[cfg\(test\)\]", t):
                k = j + 1
                while k < len(lines) and lines[k].lstrip().startswith("#["):
                    k += 1
                if k >= len(lines) or ";" in lines[k].split("{")[0]:       # `#[cfg(test)] use x;`: one line
                    continue
                end = _brace_end(lines, k + 1)
                if end is not None:
                    spans.append((j, end))
        cache[f] = spans
    return any(a <= i <= b for a, b in spans)


def _file_link(m: Map, fid: str, sid: str, op: str, where: str) -> None:
    link = {"type": "writes" if op == "write" else "reads", "from": fid, "to": sid, "at": where, "found": "parsed",
            "found_by": "data file named in the code"}
    if op == "write":
        link["how"] = "write"
        fb = {"by": fid, "how_often": "not known", "how": "write", "at": where}
        if fb not in m.things[sid]["filled_by"]:
            m.things[sid]["filled_by"].append(fb)
    m.link(link)
