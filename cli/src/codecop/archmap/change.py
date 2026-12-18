"""The logic change of one change: the architecture map's change for a pull request, per entry point, before -> after.

    compute(root, base, head, ...)   the change's record: the entry points its changed functions reach (the map's ids),
                                     each with plain clauses in the map's parts, before and after; what no clause covers
    compare(record, stated, ...)     the changes the pull request's description (and the agent, if it said) does not
                                     mention, and what it says that the code does not show; each flag points at a clause
    write_back(map_path, record)     a merged change's "now" clauses become the map's record of those entry points

What it reads, and what it never needs. Changed lines (`git diff -U0`), the call graph and entry points at base and head
(discover.origins, the same pass `scan --changed-since` builds for its scope; kept by selected source blobs), so a change is read
without the full map (`arch build` can take many minutes on a large repository). Entry points carry the map's ids
(base.entry_id), so a logic change and `arch entry` speak of the same things. When a map is there (archmap.json) and an
entry point's stored behaviour is still current at the base (its clauses' code hashes match the base's lines), its
words are given to the model as the base side, so unchanged behaviour keeps its words from change to change.

The map's parts of an entry point, as a reviewer reads them:
    reads    Takes in: what comes in and what it reads (the map's trigger and reads)
    checks   Checks: conditions and what happens when one fails (the map's conditions and guards)
    logic    Works out: what it computes or decides (the map's values)
    effects  Writes, calls and returns (the map's effects)

One model call a change at most (the job's model on a hosted runner, the agent pick's locally), over the changed
functions at both sides and the functions on each entry point's path, numbered, changed lines marked. Answers are kept
by the text of what was shown (no line numbers: an import added above a function does not ask again) and per entry
point, so a later push asks only about the entry points whose code changed. Cites are kept relative to the function
they fall in and put back at its current place. A clause about lines no hunk touches is context, never a change; a
read that did not finish (no model, the budget, an error) is "not read", never shown as a change.

Mechanical checks on every clause: each cited line exists on its side (else dropped); a clause marked changed cites a
changed line, one marked same cites none (else flagged); changed lines no clause cites are listed as "changed, not
described above", with the reason when it is mechanical (imports, comments, formatting, tests, a language the graph
does not read, a file no code is read in).

"Big enough" (counted before any model call, so a small change costs nothing): at least LOGIC_LINES changed lines
with a condition, a call, a return or a raise in non-test code; and after the read at least one changed clause.
Otherwise the record says why and the pull-request comment gets no line.

A logic change is the top of a review, never a replacement for reading the code: clauses drop detail, and a reader of
the logic change alone misses defects a reader of the diff finds.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import deque
from pathlib import Path

VERSION = 1
PROMPT_VERSION = "1"
PARTS = (("reads", "Takes in"), ("checks", "Checks"), ("logic", "Works out"), ("effects", "Writes, calls and returns"))
PART_KEYS = tuple(k for k, _ in PARTS)
CHANGES = ("same", "changed", "added", "removed")
DEFAULTS = {
    "enabled": True,
    "max_usd": 0.50,          # what the reads of a change of ordinary size may cost, both calls together (estimate at API
                              # rates); a larger change gets more in step with its size, up to 4 times this (caps.py)
    "max_entries": 5,         # entry points described per change, nearest first; the others are counted
    "shared": 15,             # a changed function reaching more entry points than this is described once, by function
    "depth": 8,               # callers followed from a changed function to an entry point
    "logic_lines": 5,         # the "big enough" rule
    "fn_lines": 160,          # a function longer than this is shown as its changed windows
    "config_lines": 80,       # changed lines of configuration files shown to the model
    "mismatches": 5,          # flags of each kind kept, most significant first
    "model": "",              # "" the job's model, else the balanced tier
}
LOGIC_LINES = DEFAULTS["logic_lines"]
CTX = 12
SHARED_KEY = "F"
DISCLAIMER = ("The top of a review, not a replacement for reading the code: clauses drop detail, and approving means the "
              "logic was reviewed.")

OTHER = re.compile(r"(^|/)(docs?|locales?|i18n|translations?|options/locale|testdata|fixtures?|__snapshots__)/|"
                   r"\.(md|rst|txt|svg|png|jpe?g|gif|ico|po|snap|css|scss|less|lock)$|(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|go\.sum|Cargo\.lock|poetry\.lock)$")
CONFIG = re.compile(r"\.(json|ya?ml|toml|ini|cfg|conf|env\.example|properties)$|(^|/)(Dockerfile|Makefile)$")
CODE_EXT = (".svelte", ".vue", ".tmpl", ".html", ".sql", ".rs", ".java", ".kt", ".dart", ".rb", ".php", ".cs", ".swift", ".scala",
            ".ex", ".exs", ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".lua", ".sh")
TEST = re.compile(r"(^|/)(tests?|e2e|__tests__|spec|specs)/|[._-](test|spec)\.\w+$|_test\.go$|(^|/)test_[^/]+\.py$|(^|/)conftest\.py$")
COND = re.compile(r"\b(if|else|elif|switch|case|match|when|unless|guard|while|for|return|raise|throw|throws|except|catch|"
                  r"where|filter|WHERE|AND|OR)\b|&&|\|\||[!=]==?|<=|>=|\?\?|\?\.")
CALL = re.compile(r"(?<![A-Za-z_])[A-Za-z_][\w.]*\s*\(")
TRIVIAL = re.compile(r"^\s*(import |from \S+ import|use |package |#|//|/\*|\*|\*/|\}|\{|\)|\]|$|@|export \{|require\()")
IMPORT = re.compile(r"^\s*(import\b|from \S+ import|use |package |require\(|#include|using |extern crate|export \{|\}\s*from\s)")
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|\*/|<!--|-->|\"\"\"|''')")
CITE = re.compile(r"([\w./@+\-\[\]()~]+\.[A-Za-z0-9]+|[\w./@+\-]*(?:Dockerfile|Makefile)):(\d+)(?:-(\d+))?")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def settings_of(config: dict | None) -> dict:
    got = dict(DEFAULTS)
    for k, v in ((config or {}).get("logic") or {}).items():
        if k in DEFAULTS and type(v) is type(DEFAULTS[k]) or (k == "max_usd" and isinstance(v, (int, float)) and not isinstance(v, bool)):
            got[k] = v
    return got


# ---- git ------------------------------------------------------------------------------------------------------------------

class ChangeError(RuntimeError):
    pass


def git(root: Path, *args: str, ok: bool = False) -> str:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if p.returncode != 0 and not ok:
        raise ChangeError((p.stderr or p.stdout).strip().splitlines()[-1] if (p.stderr or p.stdout).strip() else "git failed")
    return p.stdout


def rev(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", ref + "^{commit}").strip()


def lines_at(root: Path, sha: str | None, path: str, cache: dict | None = None) -> list[str] | None:
    """The file's lines at a commit (None: the working tree); None when it is not there."""
    key = (sha, path)
    if cache is not None and key in cache:
        return cache[key]
    if sha is None:
        f = Path(root) / path
        try:
            got = f.read_text(errors="replace").split("\n") if f.is_file() else None
        except OSError:
            got = None
    else:
        p = subprocess.run(["git", "-C", str(root), "show", f"{sha}:{path}"], capture_output=True)
        got = p.stdout.decode("utf-8", "replace").split("\n") if p.returncode == 0 else None
    if got is not None and got and got[-1] == "":
        got = got[:-1]
    if cache is not None:
        cache[key] = got
    return got


def diff(root: Path, base: str, head: str | None, *, paths=None) -> list[dict]:
    """The hunks of base..head (head None: the working tree): [{file, old_file, old: (a, b), new: (c, d), minus: [text],
    plus: [text]}]. A pure insertion's old range is the two lines around it, a pure deletion's new range likewise (as
    define.hunks), so the function around a deletion is a changed function."""
    text = git(root, "--literal-pathspecs", "diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "-M", base, *([head] if head else []), "--", *(paths or ["."]))
    out: list[dict] = []
    old = new = ""
    cur = None
    left = 0
    for line in text.split("\n"):
        if left > 0 and cur is not None:
            if line.startswith("\\"):
                continue
            if line.startswith("-"):
                cur["minus"].append(line[1:])
            elif line.startswith("+"):
                cur["plus"].append(line[1:])
            left -= 1
            continue
        if line.startswith("--- "):
            old = line[6:] if line.startswith("--- a/") else ""
        elif line.startswith("+++ "):
            new = line[6:] if line.startswith("+++ b/") else ""
        else:
            mm = HUNK.match(line)
            if mm:
                a, b = int(mm.group(1)), int(mm.group(2) if mm.group(2) is not None else 1)
                c, n = int(mm.group(3)), int(mm.group(4) if mm.group(4) is not None else 1)
                cur = {"file": new or old, "old_file": old, "new_file": new,
                       "old": ((a, a + b - 1) if b else (a, a + 1)) if old else None,
                       "new": ((c, c + n - 1) if n else (c, c + 1)) if new else None, "minus": [], "plus": []}
                out.append(cur)
                left = b + n
    return out


def ranges_of(hunks: list[dict]) -> dict[str, dict[str, list[tuple[int, int]]]]:
    """{file: {"old": [(a, b)], "new": [(a, b)]}} as define.hunks gives it: old ranges under the old name."""
    out: dict[str, dict] = {}
    for h in hunks:
        if h["old"] and h["old_file"]:
            out.setdefault(h["old_file"], {"old": [], "new": []})["old"].append(tuple(h["old"]))
        if h["new"] and h["new_file"]:
            out.setdefault(h["new_file"], {"old": [], "new": []})["new"].append(tuple(h["new"]))
    return out


def exact_of(hunks: list[dict]) -> dict[str, dict[str, list[tuple[int, int]]]]:
    """The lines a change really changed on each side: a pure insertion changes no base line, a pure deletion no head
    line (the checks of a clause's cites use these)."""
    out: dict[str, dict] = {}
    for h in hunks:
        if h["old"] and h["old_file"] and h["minus"]:
            out.setdefault(h["old_file"], {"old": [], "new": []})["old"].append(tuple(h["old"]))
        if h["new"] and h["new_file"] and h["plus"]:
            out.setdefault(h["new_file"], {"old": [], "new": []})["new"].append(tuple(h["new"]))
    return out


# ---- files ----------------------------------------------------------------------------------------------------------------

def kind_of(path: str) -> str:
    """code | test | config | other."""
    from ..discover import LANG_BY_EXT
    from ..discover.base import is_test_path
    if is_test_path(path) or TEST.search(path):
        return "test"
    if OTHER.search(path):
        return "other"
    if CONFIG.search(path):
        return "config"
    ext = os.path.splitext(path)[1]
    if LANG_BY_EXT.get(ext) or ext in CODE_EXT:
        return "code"
    return "other"


def graph_reads(path: str) -> bool:
    """Whether the call graph reads this file's language."""
    from ..discover import LANG_BY_EXT
    from ..discover import origins
    return LANG_BY_EXT.get(os.path.splitext(path)[1]) in origins.LANGS


def _logic_line(body: str) -> bool:
    return not TRIVIAL.match(body) and bool(COND.search(body) or CALL.search(body))


def _moved(h: dict) -> tuple[set, set]:
    """The changed lines of a hunk that only moved or changed whitespace (the same text on the other side)."""
    a = {re.sub(r"\s+", "", x) for x in h["minus"]}
    b = {re.sub(r"\s+", "", x) for x in h["plus"]}
    return a & b, a & b


def logic_lines(hunks: list[dict]) -> int:
    """Changed lines with a condition, a call, a return or a raise, in non-test code (imports, comments, braces and lines
    that only moved or changed whitespace not counted)."""
    n = 0
    for h in hunks:
        if kind_of(h["file"]) != "code":
            continue
        same, _ = _moved(h)
        for body in h["minus"] + h["plus"]:
            if re.sub(r"\s+", "", body) in same:
                continue
            n += _logic_line(body)
    return n


def mechanical_why(h: dict) -> str:
    """Why a hunk needs no clause, when it is plain from its lines: "" when it may hold behaviour."""
    k = kind_of(h["file"])
    if k == "test":
        return "test code only"
    if k == "other":
        return "not code (docs, assets or a lock file)"
    if k == "code" and not graph_reads(h["file"]):
        ext = os.path.splitext(h["file"])[1] or h["file"].rsplit("/", 1)[-1]
        return f"language not read ({ext})"
    body = [x for x in h["minus"] + h["plus"]]
    same, _ = _moved(h)
    real = [x for x in body if x.strip() and re.sub(r"\s+", "", x) not in same]
    if not real:
        return "formatting only"
    if all(IMPORT.match(x) for x in real):
        return "imports only"
    if all(COMMENT.match(x) for x in real):
        return "comments only"
    if all(IMPORT.match(x) or COMMENT.match(x) for x in real):
        return "imports and comments only"
    return ""


# ---- the call graph at a commit ----------------------------------------------------------------------------------------

def _build(dest: Path, repo: str, files: list[str]) -> dict:
    from ..discover import LANG_BY_EXT
    from ..discover import origins
    from ..discover.base import is_test_path
    from .base import ENTRY_KIND, entry_id
    from .model import Map
    by_lang: dict[str, list[str]] = {}
    for rel in files:
        lang = LANG_BY_EXT.get(os.path.splitext(rel)[1])
        if lang and lang in origins.LANGS:
            by_lang.setdefault(lang, []).append(rel)
    ix, _langs, entries, callers = origins.build(dest, by_lang, origins.load_entry_rules())
    m = Map(repo=repo)
    fns = [{"id": fn.id, "file": fn.file, "name": fn.name, "lines": [fn.start, fn.end], "test": bool(fn.test or is_test_path(fn.file)),
            "inline": bool(fn.inline), "module": bool(fn.module), "callers": sorted(callers.get(fn.id, ()))} for fn in ix.fns]
    ents = []
    for e in entries:
        if e.kind == "test":
            continue
        d = {"kind": e.kind, "name": str(e.name), "file": e.file, "line": e.line}
        ents.append({"id": entry_id(m, d), "kind": ENTRY_KIND.get(e.kind, e.kind), "name": str(e.name), "file": e.file, "line": e.line,
                     "method": getattr(e, "method", None), "path": getattr(e, "path", None), "targets": [t.id for t in e.targets]})
    return {"languages": {k: len(v) for k, v in by_lang.items()}, "functions": fns, "entries": ents}


def _overlaps(a: int, b: int, ranges) -> bool:
    return any(a <= y and x <= b for x, y in ranges)


def changed_functions(g: dict, rk: dict, side: str) -> list[dict]:
    """Functions of non-test code whose lines a hunk of this side touches, innermost first per file."""
    by_file: dict[str, list[dict]] = {}
    for f in g["functions"]:
        by_file.setdefault(f["file"], []).append(f)
    out = []
    for path, r in rk.items():
        rs = r[side]
        if not rs or kind_of(path) != "code":
            continue
        fs = [f for f in by_file.get(path, []) if not f["module"] and not f["test"] and _overlaps(*f["lines"], rs)]
        out += sorted(fs, key=lambda f: f["lines"][1] - f["lines"][0])
    return out


def _enclosing(g: dict, f: dict, fns_by_file: dict) -> dict | None:
    best = None
    for h in fns_by_file.get(f["file"], ()):
        if h["id"] != f["id"] and not h["module"] and not h["inline"] and h["lines"][0] <= f["lines"][0] and f["lines"][1] <= h["lines"][1]:
            if best is None or h["lines"][1] - h["lines"][0] < best["lines"][1] - best["lines"][0]:
                best = h
    return best


def reach(g: dict, start: list[dict], depth: int, hits: dict | None = None) -> dict[int, tuple[int, list[int], int]]:
    """{entry index: (distance, function ids from the entry's target down to the nearest changed function, that function's
    id)}. `hits`, when given, is filled with {changed function id: entry indices it reaches}."""
    fns = {f["id"]: f for f in g["functions"]}
    by_file: dict[str, list[dict]] = {}
    for f in g["functions"]:
        by_file.setdefault(f["file"], []).append(f)
    tgt: dict[int, list[int]] = {}
    for i, e in enumerate(g["entries"]):
        for t in e["targets"]:
            tgt.setdefault(t, []).append(i)
    found: dict[int, tuple] = {}
    for s in start:
        seeds = [s["id"]]
        if s["inline"]:
            enc = _enclosing(g, s, by_file)
            if enc:
                seeds.append(enc["id"])
        q = deque((x, [x]) for x in seeds)
        seen = set(seeds)
        while q:
            fid, path = q.popleft()
            for ei in tgt.get(fid, ()):
                if hits is not None:
                    hits.setdefault(s["id"], set()).add(ei)
                if ei not in found or len(path) < len(found[ei][1]):
                    found[ei] = (len(path) - 1, list(reversed(path)), s["id"])
            if len(path) > depth:
                continue
            for c in (fns.get(fid) or {}).get("callers", ()):
                if c not in seen and not (fns.get(c) or {}).get("test"):
                    seen.add(c)
                    q.append((c, path + [c]))
    return found


def entry_label(e: dict) -> str:
    """How a reviewer reads an entry point: the map's name, with its kind when the name does not say it."""
    name = str(e.get("name") or "")
    kind = str(e.get("kind") or "")
    if kind == "endpoint":
        return name
    return name if name.lower().startswith(kind) else f"{kind} {name}".strip()


# ---- what is shown to the model ----------------------------------------------------------------------------------------

def _windows(lines: tuple[int, int], rs: list, most: int) -> list[tuple[int, int]]:
    a, b = lines
    if b - a + 1 <= most:
        return [(a, b)]
    ws = sorted((max(a, x - CTX), min(b, y + CTX)) for x, y in rs if _overlaps(a, b, [(x, y)]))
    merged: list[tuple[int, int]] = []
    for w in [(a, min(b, a + 3))] + ws:
        if merged and w[0] <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], w[1]))
        else:
            merged.append(w)
    return merged


class Block:
    """A piece of code shown to the model: one side of one function (or of loose lines), its windows, its changed lines."""

    def __init__(self, side: str, path: str, name: str, start: int, end: int, windows: list, body: list[str], marks: list):
        self.side, self.path, self.name, self.start, self.end = side, path, name, start, end
        self.windows, self.body, self.marks = windows, body, marks

    @property
    def key(self) -> str:
        return f"{self.side}|{self.path}|{self.name}"

    def text(self) -> str:
        tag = {"old": "BASE", "new": "HEAD", "ctx": "HEAD (on the path, unchanged unless *)"}[self.side]
        parts = []
        for a, b in self.windows:
            parts.append("\n".join(f"{'*' if _overlaps(n, n, self.marks) else ' '}{n:>5} {self.body[n - 1] if 0 < n <= len(self.body) else ''}"
                                   for n in range(max(1, a), min(len(self.body), b) + 1)))
        return f"--- {tag} {self.path} :: {self.name} (lines {self.start}-{self.end})\n" + "\n   ...\n".join(parts)

    def norm(self) -> str:
        """The text without line numbers: what a cached answer is keyed by."""
        rows = []
        for a, b in self.windows:
            for n in range(max(1, a), min(len(self.body), b) + 1):
                rows.append(("*" if _overlaps(n, n, self.marks) else " ") + self.body[n - 1].rstrip())
            rows.append("...")
        return f"{self.side} {self.path} {self.name}\n" + "\n".join(rows)

    def holds(self, n: int) -> bool:
        return any(a <= n <= b for a, b in self.windows)


def _sha(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:n]


# ---- the prompts ---------------------------------------------------------------------------------------------------------

PROMPT = """You describe what a code change does to the behaviour of the entry points it reaches, for a reviewer who knows
the product and will read this before the code. You are shown, for each changed function, its text BEFORE the change
(BASE) and AFTER it (HEAD), with line numbers; lines marked `*` are the changed lines on that side. Functions on the path
from an entry point to the change are shown too. Do not use any tool: everything you need is below.

Entry points the change reaches (from the call graph, nearest first; answer with their ids):
{ENTRIES}

Changed files:
{FILES}
{RECORDED}
Code:
{CODE}

For each entry point listed, write what it does before and after the change, as short plain clauses in four parts:
- reads (takes in): the inputs it reads that matter to the change (request fields, parameters, message fields, settings,
  rows read)
- checks: conditions it tests and what happens when one fails (permissions, validation, state checks, early returns,
  errors raised or returned, refusals)
- logic (works out): what it computes or decides (values, filters, choices of branch, ordering, defaults)
- effects (writes, calls and returns): what it writes (rows, files, caches, events, audit records), what it calls
  outside (services, queues, other systems), and what it returns or shows

Rules:
- Every clause about the change. Add an unchanged clause ("same") only when a reviewer needs it to understand a changed
  one (at most 3 per entry point).
- A clause states behaviour in plain words a product person reads: name the concrete condition, value and result
  ("when the runner is already disabled, still records a disable event"), not code ("calls SetRunnerDisabled"). Keep
  names of fields, settings and routes as they are written. Be exact about conditions: say what happens for an empty,
  missing or zero value when the code shows it. Do not drop a qualifier that changes the meaning.
- Do not judge the change, do not guess intent, do not say whether it is right. Describe what the code does.
- `change` is one of: same, changed (before and after both exist and differ), added (only after), removed (only before).
- Cite lines: `before_at` lists `path:line` or `path:line-line` on the BASE side, `after_at` on the HEAD side. A changed or
  added clause cites at least one changed (`*`) HEAD line; a removed clause cites a BASE line.
- If changed code reaches no listed entry point, describe it once under `by_function` (its `entry` names the changed
  functions), the same way.
- `not_described`: changed lines you deliberately left out, each with `at` (path:line-line) and `why` (logging only,
  renaming, formatting, comments, types only).
- `summary`: one plain sentence, what changed for that entry point.
Use "" for `before` of an added clause and `after` of a removed clause."""

CLAUSE = {"type": "object", "properties": {
    "change": {"type": "string", "enum": list(CHANGES)}, "before": {"type": "string"}, "after": {"type": "string"},
    "before_at": {"type": "array", "items": {"type": "string"}}, "after_at": {"type": "array", "items": {"type": "string"}}},
    "required": ["change", "before", "after", "before_at", "after_at"]}
BLOCK = {"type": "object", "properties": {"entry": {"type": "string"}, "summary": {"type": "string"},
                                          **{k: {"type": "array", "items": CLAUSE} for k in PART_KEYS}},
         "required": ["entry", "summary"]}
SCHEMA = {"type": "object", "properties": {
    "entry_points": {"type": "array", "items": BLOCK}, "by_function": BLOCK,
    "not_described": {"type": "array", "items": {"type": "object", "properties": {"at": {"type": "string"}, "why": {"type": "string"}},
                                                 "required": ["at", "why"]}}},
    "required": ["entry_points"]}

COMPARE = """Two descriptions of one code change follow.

STATED is what the author said the change does{HOW}.
COMPUTED was worked out from the code: for each entry point, clauses before -> after, each with an id.

STATED:
{STATED}

COMPUTED:
{COMPUTED}

List the mismatches a reviewer must see:
- "unstated": a behaviour change in COMPUTED that STATED does not mention or contradicts (a side effect, a changed default,
  a removed or loosened check, a new refusal, a different condition, another entry point affected). Give the id of the
  COMPUTED clause it is about in `clause`.
- "not_in_code": something STATED says the change does that COMPUTED does not show, or shows differently. Quote the
  STATED words in `quote` (copied exactly, at most 20 words).
`weight`: check (a check, condition or refusal added, removed or loosened), write (rows, files, events written), call (a
call outside), value (a computed value or default), wording (anything else).
Do not list differences of wording, of detail level, or of how the same behaviour is split into clauses. Do not list
unchanged ("same") clauses. Merge mismatches about the same behaviour into one. Each `text` is one plain sentence. Do not
use any tool."""

COMPARE_SCHEMA = {"type": "object", "properties": {"mismatches": {"type": "array", "items": {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["unstated", "not_in_code"]}, "text": {"type": "string"}, "clause": {"type": "string"},
    "quote": {"type": "string"}, "weight": {"type": "string", "enum": ["check", "write", "call", "value", "wording"]}},
    "required": ["kind", "text", "weight"]}}}, "required": ["mismatches"]}
WEIGHTS = ("check", "write", "call", "value", "wording")


# ---- cites ----------------------------------------------------------------------------------------------------------------

def cites(values) -> list[tuple[str, int, int]]:
    out = []
    for c in values if isinstance(values, list) else [values or ""]:
        for mm in CITE.finditer(str(c)):
            a, b = int(mm.group(2)), int(mm.group(3) or mm.group(2))
            out.append((mm.group(1), min(a, b), max(a, b)))
    return out


def cite_text(path: str, a: int, b: int) -> str:
    return f"{path}:{a}" + (f"-{b}" if b != a else "")


def _anchor(c: tuple[str, int, int], blocks: list[Block], side: str) -> dict:
    """A cite as the block it falls in and its offset there ({k, o, n}); else the bare place ({p, a, b})."""
    path, a, b = c
    for bl in blocks:
        if bl.path == path and bl.side in ((side, "ctx") if side == "new" else (side,)) and bl.holds(a):
            return {"k": bl.key, "o": a - bl.start, "n": b - a}
    return {"p": path, "a": a, "b": b}


def _place(anchor: dict, blocks: dict[str, Block]) -> tuple[str, int, int] | None:
    if "k" in anchor:
        bl = blocks.get(anchor["k"])
        if bl is None:
            return None
        a = bl.start + int(anchor["o"])
        return bl.path, a, a + int(anchor.get("n") or 0)
    return anchor["p"], int(anchor["a"]), int(anchor["b"])


# ---- the read ---------------------------------------------------------------------------------------------------------------

class Answers:
    """Stored answers by key (the shown text of an entry point, without line numbers), one JSON file."""

    def __init__(self, path: Path | None):
        self.path = path
        self.doc: dict = {}
        if path is not None and path.exists():
            try:
                self.doc = json.loads(path.read_text())
            except ValueError:
                self.doc = {}

    def get(self, key: str) -> dict | None:
        return self.doc.get(key)

    def put(self, key: str, value: dict) -> None:
        self.doc[key] = value

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if len(self.doc) > 2000:        # oldest first: keep the newest 1,500
            self.doc = dict(sorted(self.doc.items(), key=lambda kv: kv[1].get("at") or "")[-1500:])
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.doc))
        tmp.replace(self.path)


def _model_call(runner, prompt: str, schema: dict, cap: float, cwd: Path, model: str, timeout: int = 600) -> dict:
    """{output, cost_usd, seconds, model} or {error, cost_usd, seconds}. A call that ran out of money is asked once more
    with more (caps.topped: `topped_up`)."""
    from .. import caps

    def once(usd: float) -> dict:
        t0 = time.monotonic()
        try:
            res = runner.run(prompt, schema, cwd, model=model or None, max_budget_usd=round(usd, 4), timeout_s=timeout)
        except Exception as e:      # noqa: BLE001 -- the read did not finish: "not read", never a change
            return {"error": f"{type(e).__name__}: {str(e)[:200]}", "cost_usd": round(float(getattr(e, "cost_usd", 0.0) or 0.0), 4),
                    "seconds": round(time.monotonic() - t0, 1)}
        return {"output": res.output if isinstance(res.output, dict) else {}, "cost_usd": round(float(res.cost_usd or 0.0), 4),
                "seconds": round(float(res.duration_s or (time.monotonic() - t0)), 1), "model": getattr(res, "model", "") or ""}
    return caps.topped(once, cap)


def get_runner(settings: dict):
    """The model runner for a change's read, or (None, why). Hosted: the job's model through the gateway; locally the
    coding agent the agent pick uses. CODECOP_LOGIC=off: none."""
    if str(os.environ.get("CODECOP_LOGIC") or "").strip().lower() == "off":
        return None, "no model is set up for this check"
    from .. import agent
    try:
        r = agent.get_runner(None)
    except Exception as e:      # noqa: BLE001
        return None, f"no model: {str(e)[:120]}"
    r.repo_only = True
    return r, ""


def model_of(settings: dict) -> str:
    from .. import agent
    return str(settings.get("model") or "") or agent.chosen_model() or "balanced"


# ---- compute ----------------------------------------------------------------------------------------------------------------

def compute(root: Path, base: str, head: str | None = None, *, cache: Path | None = None, config: dict | None = None,
            runner=None, use_model: bool = True, stated: str = "", stated_how: str = "", archmap: Path | None = None,
            log=lambda s: None, scope_files=()) -> dict:
    """The record of a change's logic (the `logic` part of its proof list). `base`, `head`: refs (head None: the working
    tree). `runner`: the model runner (tests); None with `use_model`: the default one when there is one. `stated`: the
    pull request's title and description (and the agent's statement) to compare with. `archmap`: a map file whose stored
    behaviour of an entry point, when still current at the base, is given as its base side."""
    t0 = time.monotonic()
    root = Path(root).resolve()
    st = settings_of(config)
    bsha = rev(root, base)
    hsha = rev(root, head) if head else None
    repo = root.name
    hunks = diff(root, bsha, hsha)
    rk = ranges_of(hunks)
    exact = exact_of(hunks)
    n_logic = logic_lines(hunks)
    rec: dict = {"version": VERSION, "base": bsha, "head": hsha or "", "dirty": hsha is None, "prompt_version": PROMPT_VERSION,
                 "rule": {"logic_lines": n_logic, "least": int(st["logic_lines"]), "changed_clauses": 0},
                 "entry_points": [], "by_function": None, "reached": 0, "more": 0, "not_described": [], "not_read": [],
                 "no_entry": [], "mismatches": [], "compared_with": "", "model": {"read": False, "why": "", "cost_usd": 0.0, "calls": 0,
                                                                                  "cached": 0, "name": ""},
                 "map": {"used": 0, "written": False}, "shown": False, "why": "", "disclaimer": DISCLAIMER}
    files = sorted({h["file"] for h in hunks})
    kinds = {p: kind_of(p) for p in files}
    unread = sorted(p for p, k in kinds.items() if k == "code" and not graph_reads(p))
    if unread:
        exts = sorted({os.path.splitext(p)[1] or p.rsplit("/", 1)[-1] for p in unread})
        rec["not_read"].append({"files": unread[:50], "count": len(unread), "why": "the call graph does not read " + ", ".join(exts) + " files"})
    from .pr_signals import differences
    cache_txt: dict = {}
    rec["map"]["static_changes"] = differences(root, bsha, hsha, hunks, cache_txt)
    if n_logic < int(st["logic_lines"]):
        rec["why"] = (f"{n_logic} changed line{'s' if n_logic != 1 else ''} with a condition, call, return or raise in non-test code "
                      f"(a logic change needs {int(st['logic_lines'])})")
        rec["not_described"] = _not_described(hunks)
        rec["seconds"] = round(time.monotonic() - t0, 1)
        return rec
    from .pr_graph import graph_at
    from ..proofs import settings_of as proof_settings
    hints = sorted(set(scope_files or ()))
    limits = proof_settings(config)
    gb = graph_at(root, bsha, cache, repo, rk, "old", hints, limits)
    gh = graph_at(root, hsha, cache, repo, rk, "new", hints, limits)
    rec["map"]["graph_scope"] = {"base": gb["scope"], "head": gh["scope"], "partial": True,
                          "hints": _sha(json.dumps(hints))}
    for side, graph in (("base", gb), ("head", gh)):
        if omitted := graph["scope"]["omitted"]:
            rec["not_read"].append({"files": [], "count": omitted, "why": f"{side} caller candidates over [prove] resolver limits"})
    cb, ch = changed_functions(gb, rk, "old"), changed_functions(gh, rk, "new")
    hb: dict = {}
    hh: dict = {}
    rb, rh = reach(gb, cb, int(st["depth"]), hb), reach(gh, ch, int(st["depth"]), hh)
    fnh = {f["id"]: f for f in gh["functions"]}
    fnb = {f["id"]: f for f in gb["functions"]}
    if hsha and rh and cache == local_dir(root):
        from . import progressive
        callers = [(gh["entries"][i], [fnh[f] for f in ids]) for i, (_, ids, _) in rh.items() if ids]
        try:
            progressive.snapshot(root, {"change": {"commit": hsha, "base": bsha}}, callers=callers)
        except OSError:
            log("Could not save local caller history.")
    # entry points per changed function (head side, base for removed ones): one reaching very many is shared plumbing
    per_fn: dict[tuple, set] = {}
    for g, r, fm in ((gh, rh, fnh), (gb, rb, fnb)):
        for ei, (_d, _path, sid) in r.items():
            f = fm[sid]
            per_fn.setdefault((f["file"], f["name"]), set()).add(g["entries"][ei]["id"])
    shared = {k for k, v in per_fn.items() if len(v) > int(st["shared"])}
    ents: dict[str, dict] = {}
    for side, g, r, fm in (("new", gh, rh, fnh), ("old", gb, rb, fnb)):
        for ei, (d, path, sid) in r.items():
            e = g["entries"][ei]
            sf = fm[sid]
            if (sf["file"], sf["name"]) in shared and d > 0:
                continue
            cur = ents.get(e["id"])
            mine = {(fm[f]["file"], fm[f]["name"]) for f, eis in (hh if side == "new" else hb).items() if ei in eis
                    and not ((fm[f]["file"], fm[f]["name"]) in shared and f != sid)}
            if cur is None or d < cur["d"]:
                ents[e["id"]] = {"d": d, "entry": e, "side": side, "path": [(fm[i]["file"], fm[i]["name"]) for i in path],
                                 "changed": mine | (cur or {}).get("changed", set())}
            else:
                cur["changed"] |= mine
    no_entry = []
    for side, cs, g in (("new", ch, gh), ("old", cb, gb)):
        by_file: dict = {}
        for f in g["functions"]:
            by_file.setdefault(f["file"], []).append(f)
        for f in cs:
            reached_ids = hh if side == "new" else hb
            if f["id"] in reached_ids:
                continue
            enc = _enclosing(g, f, by_file) if f["inline"] else None
            if enc is None or enc["id"] not in reached_ids:
                no_entry.append((f["file"], f["name"]))
    no_entry = list(dict.fromkeys(no_entry))
    rec["no_entry"] = [f"{p}:{n}" for p, n in no_entry[:40]]
    rec["reached"] = len(ents)
    # one block per distinct path: several routes on one handler are one entry point
    groups: list[dict] = []
    by_path: dict[tuple, dict] = {}
    for eid, v in sorted(ents.items(), key=lambda kv: (kv[1]["d"], kv[0])):
        key = tuple(v["path"])
        if key in by_path:
            by_path[key]["also"].append(v["entry"])
            continue
        g = {"id": eid, "entry": v["entry"], "also": [], "d": v["d"], "path": v["path"], "changed": v["changed"]}
        by_path[key] = g
        groups.append(g)
    most = int(st["max_entries"])
    chosen, rest = groups[:most], groups[most:]
    rec["more"] = len(rest)
    # the blocks of code: every changed function on both sides, each chosen path's functions on the head side
    blocks: dict[str, Block] = {}

    def add_block(side: str, f: dict) -> str:
        sha = bsha if side == "old" else hsha
        rs = (rk.get(f["file"]) or {}).get("old" if side == "old" else "new", [])
        bl = Block(side, f["file"], f["name"], f["lines"][0], f["lines"][1], _windows(tuple(f["lines"]), rs, int(st["fn_lines"])),
                   lines_at(root, sha, f["file"], cache_txt) or [], rs)
        blocks.setdefault(bl.key, bl)
        return bl.key
    changed_keys: dict[tuple, list[str]] = {}
    for f in ch:
        changed_keys.setdefault((f["file"], f["name"]), []).append(add_block("new", f))
    for f in cb:
        changed_keys.setdefault((f["file"], f["name"]), []).append(add_block("old", f))
    by_name_h = {(f["file"], f["name"]): f for f in gh["functions"]}
    by_name_b = {(f["file"], f["name"]): f for f in gb["functions"]}
    for g in chosen:
        g["keys"] = []
        for p in g["path"][:-1]:
            fx = by_name_h.get(p) or by_name_b.get(p)
            if fx is not None and p not in changed_keys:
                bl = Block("ctx", fx["file"], fx["name"], fx["lines"][0], fx["lines"][1],
                           _windows(tuple(fx["lines"]), [], int(st["fn_lines"])),
                           lines_at(root, hsha, fx["file"], cache_txt) or [], [])
                blocks.setdefault(bl.key, bl)
                g["keys"].append(bl.key)
        for c in sorted(g["changed"]):
            g["keys"] += changed_keys.get(c, [])
    # changed lines outside every function (route tables, constants, templates), and changed configuration
    loose: list[str] = []
    plain = {(h["old_file"], "old", tuple(h["old"])) for h in hunks if h["old"] and mechanical_why(h)} | \
            {(h["new_file"], "new", tuple(h["new"])) for h in hunks if h["new"] and mechanical_why(h)}
    for p, r in rk.items():
        if kinds.get(p) not in ("code", "config"):
            continue
        for side, sha, g in (("old", bsha, gb), ("new", hsha, gh)):
            fs = [f for f in g["functions"] if f["file"] == p and not f["module"]]
            # lines outside functions that hold behaviour: an import, a comment or a whitespace change is never shown, so
            # adding one does not ask again (it is listed under "not described" with its reason)
            free = [(x, y) for x, y in r[side] if not any(f["lines"][0] <= x and y <= f["lines"][1] for f in fs)
                    and (p, side, (x, y)) not in plain]
            if not free:
                continue
            body = lines_at(root, sha, p, cache_txt) or []
            if kinds[p] == "config" and sum(y - x + 1 for x, y in free) > int(st["config_lines"]):
                free = free[:max(1, int(st["config_lines"]) // 10)]
            for x, y in free[:8]:
                bl = Block(side, p, f"(outside functions {len(loose) + 1})", max(1, x - 3), min(len(body), y + 3),
                           [(max(1, x - 3), min(len(body), y + 3))], body, r[side])
                blocks.setdefault(bl.key, bl)
                loose.append(bl.key)
    shared_keys = [k for p, n in no_entry for k in changed_keys.get((p, n), [])]
    for g in chosen:
        g["keys"] = list(dict.fromkeys(g["keys"] + loose))
    # the map's stored behaviour of an entry point, still current at the base: its base side, in its own words
    recorded = _recorded(archmap, root, bsha, [g["id"] for g in chosen], cache_txt) if archmap else {}
    rec["map"]["used"] = len(recorded)
    # what each entry point is asked about, and its stored answer
    answers = Answers(cache / "answers.json" if cache is not None else None)
    files_text = "\n".join(f"- {p} ({k})" for p, k in sorted(kinds.items()))
    units: list[dict] = []
    for i, g in enumerate(chosen, 1):
        g["eid"] = f"E{i}"
        g["label"] = entry_label(g["entry"])
        key = _sha("|".join([PROMPT_VERSION, g["id"], g["label"]] + [blocks[k].norm() for k in g["keys"]]
                            + [json.dumps(recorded.get(g["id"]) or [], sort_keys=True)]), 24)
        units.append({"eid": g["eid"], "key": key, "group": g})
    if shared_keys:
        names = sorted({n for p, n in no_entry})
        key = _sha("|".join([PROMPT_VERSION, SHARED_KEY] + [blocks[k].norm() for k in list(dict.fromkeys(shared_keys + loose))]), 24)
        units.append({"eid": SHARED_KEY, "key": key, "group": {"id": "", "label": "no entry point known: " + ", ".join(names[:6])
                                                                + (f" and {len(names) - 6} more" if len(names) > 6 else ""),
                                                                "keys": list(dict.fromkeys(shared_keys + loose)), "entry": None, "also": [], "d": None}})
    got: dict[str, dict] = {}
    ask = []
    nd_rel: list[dict] = []        # what the model said it left out, cites relative to their blocks (kept with the answers)
    for u in units:
        a = answers.get(u["key"])
        if a is not None and a.get("version") == PROMPT_VERSION:
            got[u["eid"]] = {**a["answer"], "_cached": True}
            nd_rel += a.get("nd") or []
            rec["model"]["cached"] += 1
        else:
            ask.append(u)
    if ask and use_model:
        if runner is None:
            runner, why = get_runner(st)
        else:
            why = ""
        if runner is None:
            rec["model"]["why"] = why
        else:
            keys = list(dict.fromkeys(k for u in ask for k in u["group"]["keys"]))
            prompt = _prompt(ask, blocks, keys, files_text, recorded, rest)
            cwd = Path(tempfile.mkdtemp(prefix="codecop-logic-read-"))
            try:
                log(f"logic change: one call for {len(ask)} entry point{'s' if len(ask) != 1 else ''} ({len(prompt):,} characters)")
                from .. import caps
                rec["model"]["cap_usd"] = cap_usd = caps.scaled(float(st["max_usd"]), len(prompt))   # a large change: more
                res = _model_call(runner, prompt, SCHEMA, cap_usd, cwd, model_of(st))
            finally:
                shutil.rmtree(cwd, ignore_errors=True)
            rec["model"]["calls"] += 1
            rec["model"]["cost_usd"] = round(rec["model"]["cost_usd"] + res["cost_usd"], 4)
            rec["model"]["name"] = res.get("model") or ""
            rec["model"]["seconds"] = res["seconds"]
            if "error" in res:
                rec["model"]["why"] = "the read did not finish: " + res["error"]
            else:
                out = res["output"]
                by = {str(b.get("entry") or ""): b for b in out.get("entry_points") or [] if isinstance(b, dict)}
                if isinstance(out.get("by_function"), dict):
                    by[SHARED_KEY] = out["by_function"]
                fresh = [{"a": _anchor(c, list(blocks.values()), "new"), "why": re.sub(r"\s+", " ", str(x.get("why") or ""))[:160]}
                         for x in out.get("not_described") or [] if isinstance(x, dict) for c in cites(x.get("at"))][:60]
                nd_rel += fresh
                for u in ask:
                    b = by.get(u["eid"])
                    if b is None:
                        continue
                    ans = _relative(b, blocks)
                    got[u["eid"]] = ans
                    answers.put(u["key"], {"version": PROMPT_VERSION, "answer": ans, "nd": fresh,
                                           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                answers.save()
    elif ask:
        rec["model"]["why"] = "no model asked (--no-model)"
    rec["model"]["read"] = bool(got)
    # the entry points' records: clauses put back at their places and checked
    texts = cache_txt
    cited: dict[str, dict[str, list]] = {"old": {}, "new": {}}
    for u in units:
        g = u["group"]
        ans = got.get(u["eid"])
        e = g.get("entry")
        out = {"entry": g["id"], "kind": (e or {}).get("kind") or "", "name": (e or {}).get("name") or "", "label": g["label"],
               "at": f"{e['file']}:{e['line']}" if e else "", "also": [entry_label(x) for x in g["also"]][:6], "also_ids": [x["id"] for x in g["also"]][:20],
               "distance": g.get("d"), "summary": "", "clauses": [], "status": "not read",
               "changed_lines": _lines_in(g["keys"], blocks)}
        if ans is not None:
            out["status"] = "stored" if ans.get("_cached") else "read"
            out["summary"] = re.sub(r"\s+", " ", str(ans.get("summary") or "")).strip()[:400]
            for part in PART_KEYS:
                for c in ans.get(part) or []:
                    cl = _clause(c, part, blocks, root, bsha, hsha, exact, texts, rec["model"]["name"])
                    if cl is None:
                        continue
                    out["clauses"].append(cl)
                    for side, at_key in (("old", "before_at"), ("new", "after_at")):
                        for p, a, b in cites(cl[at_key]):
                            cited[side].setdefault(p, []).append((a, b))
            out["key"] = review_key(out)
        if u["eid"] == SHARED_KEY:
            rec["by_function"] = out
        else:
            rec["entry_points"].append(out)
    # what the model said it left out (each with its reason), then what no clause cites
    seen_nd = set()
    for x in nd_rel:
        pl = _place(x.get("a") or {}, blocks)
        if pl is None or pl in seen_nd:
            continue
        seen_nd.add(pl)
        p, a, b = pl
        cited["old"].setdefault(p, []).append((a, b))
        cited["new"].setdefault(p, []).append((a, b))
        rec["not_described"].append({"at": cite_text(p, a, b), "why": x.get("why") or "", "by": "model"})
    rec["not_described"] += _not_described(hunks, cited)
    changed = sum(1 for e in rec["entry_points"] + ([rec["by_function"]] if rec["by_function"] else [])
                  for c in e["clauses"] if c["change"] != "same")
    rec["rule"]["changed_clauses"] = changed
    if rec["model"]["read"] and not changed:
        rec["why"] = "the read found no change in behaviour for any entry point it reached"
    elif not rec["model"]["read"] and not (rec["entry_points"] or rec["by_function"]):
        rec["why"] = "no changed function in code the call graph reads"
    rec["shown"] = bool(changed) or (not rec["model"]["read"] and bool(rec["entry_points"] or rec["by_function"]))
    if stated.strip() and changed and use_model:
        left = round(float(rec["model"].get("cap_usd") or st["max_usd"]) - rec["model"]["cost_usd"], 4)
        if left >= 0.03:
            compare(rec, stated, how=stated_how, runner=runner, cap=left, model=model_of(st), most=int(st["mismatches"]), answers=answers)
        else:
            rec["compare_why"] = "the change's model budget was spent on the read ([logic] max_usd)"
    elif not stated.strip():
        rec["compare_why"] = "no description to compare with"
    rec["seconds"] = round(time.monotonic() - t0, 1)
    return rec


def _prompt(ask: list[dict], blocks: dict[str, Block], keys: list[str], files_text: str, recorded: dict, rest: list[dict]) -> str:
    lines = []
    for u in ask:
        g = u["group"]
        if u["eid"] == SHARED_KEY:
            lines.append(f"- {SHARED_KEY}: changed code no entry point the call graph knows reaches ({g['label'].split(': ', 1)[-1]}); "
                         "describe it under by_function")
            continue
        e = g["entry"]
        also = [entry_label(x) for x in g["also"]]
        lines.append(f"- {u['eid']}: {g['label']}" + (f" (also: {', '.join(also[:3])}{' ...' if len(also) > 3 else ''})" if also else "")
                     + f" [{e['file']}:{e['line']}]; path: " + " -> ".join(f"{n} ({p})" for p, n in g["path"]))
    if rest:
        lines.append(f"- ... and {len(rest)} more entry points by other paths (not asked)")
    rec_lines = []
    for u in ask:
        r = recorded.get(u["group"].get("id"))
        if r:
            rec_lines.append(f"{u['eid']} as recorded in the map at the base (still current; reuse these words for `before` "
                             f"where they still apply):\n" + "\n".join(f"  [{c.get('part')}] {c.get('says')}" for c in r))
    recorded_text = ("\nRecorded behaviour:\n" + "\n".join(rec_lines) + "\n") if rec_lines else ""
    code = "\n\n".join(blocks[k].text() for k in sorted(keys, key=lambda k: (blocks[k].path, blocks[k].start, blocks[k].side)))
    return (PROMPT.replace("{ENTRIES}", "\n".join(lines) or "- (none)").replace("{FILES}", files_text)
            .replace("{RECORDED}", recorded_text).replace("{CODE}", code))


def _relative(b: dict, blocks: dict[str, Block]) -> dict:
    """A model's block with every cite made relative to the block it falls in (stored like that, put back on reuse)."""
    bl = list(blocks.values())
    out = {"summary": str(b.get("summary") or "")[:600]}
    for part in PART_KEYS:
        cs = []
        for c in b.get(part) or []:
            if not isinstance(c, dict):
                continue
            ch = c.get("change") if c.get("change") in CHANGES else "same"
            cs.append({"change": ch, "before": str(c.get("before") or "")[:600], "after": str(c.get("after") or "")[:600],
                       "before_at": [_anchor(x, bl, "old") for x in cites(c.get("before_at") or [])][:8],
                       "after_at": [_anchor(x, bl, "new") for x in cites(c.get("after_at") or [])][:8]})
        out[part] = cs
    return out


def _clause(c: dict, part: str, blocks: dict[str, Block], root: Path, bsha: str, hsha: str | None, rk: dict, texts: dict,
            model: str) -> dict | None:
    """A stored clause put back at its places and checked; None when a cite does not exist (not shown)."""
    problems: list[str] = []
    ats = {}
    for key, side, sha in (("before_at", "old", bsha), ("after_at", "new", hsha)):
        got = []
        for anc in c.get(key) or []:
            pl = _place(anc, blocks)
            if pl is None:
                problems.append("bad_line")
                continue
            body = lines_at(root, sha, pl[0], texts)
            if body is None or pl[1] < 1 or pl[2] > len(body):
                problems.append("bad_line")
                continue
            got.append(pl)
        ats[side] = got
    if "bad_line" in problems or not (ats["old"] or ats["new"]):
        return None
    ch = c.get("change") or "same"
    hit_new = any(_overlaps(a, b, (rk.get(p) or {}).get("new", [])) for p, a, b in ats["new"])
    hit_old = any(_overlaps(a, b, (rk.get(p) or {}).get("old", [])) for p, a, b in ats["old"])
    if ch in ("changed", "added") and not hit_new and not (ch == "changed" and hit_old):
        problems.append("cites no changed line")
    if ch == "removed" and not hit_old:
        problems.append("cites no changed line")
    if ch == "same" and (hit_new or hit_old):
        problems.append("marked same, cites a changed line")
    text_old = "\n".join("\n".join((lines_at(root, bsha, p, texts) or [])[a - 1:b]) for p, a, b in ats["old"])
    text_new = "\n".join("\n".join((lines_at(root, hsha, p, texts) or [])[a - 1:b]) for p, a, b in ats["new"])
    from .slice import code_hash
    first = (ats["new"] or ats["old"])[0]
    return {"c": "behaviour", "part": part, "change": ch, "says": (c.get("after") if ch != "removed" else c.get("before")) or "",
            "was": c.get("before") or "" if ch in ("changed", "removed", "same") else "",
            "before": c.get("before") or "", "after": c.get("after") or "",
            "before_at": [cite_text(*x) for x in ats["old"]], "after_at": [cite_text(*x) for x in ats["new"]],
            "at": cite_text(*first), "code_hash": code_hash((text_old + "\n" + text_new).split("\n")),
            "hash_now": code_hash(text_new.split("\n")) if ats["new"] else "",
            "found": "read", "model": model, "check": problems or ["ok"]}


def _lines_in(keys: list[str], blocks: dict[str, Block]) -> dict[str, list[list[int]]]:
    """The changed lines (head side; base side for a removed function) inside an entry point's blocks: the mechanical
    part, shown when nothing was read."""
    out: dict[str, list] = {}
    heads = {blocks[k].path for k in keys if blocks[k].side == "new"}
    for k in keys:
        bl = blocks[k]
        if bl.side == "ctx" or (bl.side == "old" and bl.path in heads):
            continue
        for x, y in bl.marks:
            if _overlaps(x, y, bl.windows):
                lab = bl.path + (" (before)" if bl.side == "old" else "")
                if [x, y] not in out.setdefault(lab, []):
                    out[lab].append([x, y])
    return {p: sorted(v) for p, v in out.items()}


def _not_described(hunks: list[dict], cited: dict | None = None) -> list[dict]:
    """Changed lines no clause cites, by hunk: with the reason when it is mechanical."""
    cited = cited or {"old": {}, "new": {}}
    out = []
    for h in hunks:
        side, rng, path = ("new", h["new"], h["new_file"]) if h["new"] else ("old", h["old"], h["old_file"])
        if rng is None:
            continue
        if _overlaps(rng[0], rng[1], cited["new"].get(h["new_file"] or "", [])) or \
                (h["old"] and _overlaps(h["old"][0], h["old"][1], cited["old"].get(h["old_file"] or "", []))):
            continue
        if not h["plus"] and side == "new":
            where = cite_text(h["old_file"] or path, *h["old"]) + " (removed lines)" if h["old"] else cite_text(path, *rng)
        else:
            where = cite_text(path, *rng)
        out.append({"at": where, "why": mechanical_why(h), "by": "codecop"})
    return out


def review_key(e: dict) -> str:
    """What an approval of an entry point is of: its changed clauses, by part, kind of change and the code they cite (not
    their words, not line numbers): a re-push that rewords a clause or moves it keeps the approval, a change of the code
    a changed clause cites re-opens it."""
    rows = sorted(f"{c['part']}|{c['change']}|{c['code_hash']}" for c in e.get("clauses") or [] if c["change"] != "same")
    return _sha("\n".join(rows), 16) if rows else ""


def _recorded(path: Path | None, root: Path, bsha: str, ids: list[str], texts: dict) -> dict[str, list[dict]]:
    """{entry id: its stored behaviour clauses} for the entry points whose stored behaviour in the map is still current at
    the base: every clause's cited head lines have the same code hash in the base commit."""
    if path is None or not Path(path).exists():
        return {}
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    from .slice import code_hash
    things = {t.get("id"): t for t in doc.get("things") or [] if isinstance(t, dict)}
    out = {}
    for eid in ids:
        b = (things.get(eid) or {}).get("behaviour")
        if not isinstance(b, dict) or not b.get("clauses"):
            continue
        ok = True
        for c in b["clauses"]:
            txt = []
            for p, a, z in cites(c.get("at_all") or [c.get("at") or ""]):
                body = lines_at(root, bsha, p, texts)
                if body is None or z > len(body):
                    ok = False
                    break
                txt.append("\n".join(body[a - 1:z]))
            if not ok or code_hash("\n".join(txt).split("\n")) != c.get("code_hash"):
                ok = False
                break
        if ok:
            out[eid] = [{"part": c.get("part"), "says": c.get("says")} for c in b["clauses"]][:12]
    return out


# ---- the comparison with what was stated -------------------------------------------------------------------------------------

def computed_text(rec: dict) -> tuple[str, dict[str, dict]]:
    """The computed side for the comparison: one line per clause with an id (E1.C2), and the clauses by id."""
    lines, by = [], {}
    blocks = rec["entry_points"] + ([rec["by_function"]] if rec.get("by_function") else [])
    for i, e in enumerate(blocks, 1):
        if not e.get("clauses"):
            continue
        lines.append(f"## E{i} {e['label']}" + (f": {e['summary']}" if e.get("summary") else ""))
        for j, c in enumerate(e["clauses"], 1):
            cid = f"E{i}.C{j}"
            by[cid] = {"entry": e, "clause": c}
            lab = dict(PARTS)[c["part"]]
            if c["change"] == "changed":
                lines.append(f"- {cid} [{lab}, changed] WAS: {c['before']} NOW: {c['after']}")
            elif c["change"] == "added":
                lines.append(f"- {cid} [{lab}, new] {c['after']}")
            elif c["change"] == "removed":
                lines.append(f"- {cid} [{lab}, removed] {c['before']}")
            else:
                lines.append(f"- {cid} [{lab}, same] {c['after'] or c['before']}")
    return "\n".join(lines), by


def _norm_words(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(t or "").lower()).strip()


def ground(flags: list[dict], by: dict[str, dict], stated: str, most: int) -> list[dict]:
    """Only flags that point at what they are about: an `unstated` one at a changed clause of the computed side, a
    `not_in_code` one at words that are in the stated text. Most significant first (a check, a write, a call, a value,
    then wording), at most `most` of each kind."""
    out = []
    said = _norm_words(stated)
    for f in flags:
        if not isinstance(f, dict) or f.get("kind") not in ("unstated", "not_in_code") or not str(f.get("text") or "").strip():
            continue
        w = f.get("weight") if f.get("weight") in WEIGHTS else "wording"
        row = {"kind": f["kind"], "text": re.sub(r"\s+", " ", str(f["text"])).strip()[:300], "weight": w}
        if f["kind"] == "unstated":
            hit = by.get(str(f.get("clause") or "").strip())
            if hit is None or hit["clause"]["change"] == "same":
                continue
            row.update(clause=str(f["clause"]).strip(), entry=hit["entry"].get("entry") or "", label=hit["entry"].get("label") or "",
                       at=hit["clause"]["at"], part=hit["clause"]["part"])
        else:
            q = _norm_words(f.get("quote"))
            if not q or q not in said:
                continue
            row["quote"] = re.sub(r"\s+", " ", str(f.get("quote"))).strip()[:200]
        out.append(row)
    keep = []
    for kind in ("unstated", "not_in_code"):
        rows = sorted((r for r in out if r["kind"] == kind), key=lambda r: WEIGHTS.index(r["weight"]))
        keep += rows[:most]
    return keep


def _not_in_code_only_when_all_read(flags: list, rec: dict) -> list:
    """"Stated but not found in the code" is said only when the read covered the whole change: with changed lines that no
    clause describes and no plain reason explains (a template, a file the graph does not read, an entry point not
    asked), the stated change may be right there, and on replayed changes every such flag was false."""
    unread = bool(rec.get("not_read")) or bool(rec.get("more")) or any(
        not x.get("why") and x.get("by") == "codecop" for x in rec.get("not_described") or [])
    if not unread:
        return flags
    dropped = sum(1 for f in flags if isinstance(f, dict) and f.get("kind") == "not_in_code")
    if dropped:
        rec["not_in_code_held"] = dropped
    return [f for f in flags if not (isinstance(f, dict) and f.get("kind") == "not_in_code")]


def compare(rec: dict, stated: str, *, how: str = "", runner=None, cap: float = 0.1, model: str = "", most: int = 5,
            answers: Answers | None = None) -> dict:
    """Compare the record with what was stated (the pull request's title and description; the agent's statement when it
    gave one). Sets rec["mismatches"], rec["compared_with"]; returns rec. The flags are kept by the two texts compared, so
    a push that changes neither asks nothing."""
    text, by = computed_text(rec)
    if not by:
        rec["compare_why"] = "no clause to compare with"
        return rec
    key = "cmp:" + _sha("|".join([PROMPT_VERSION, how, stated[:12000], text]), 24)
    kept = answers.get(key) if answers is not None else None
    if kept is not None:
        rec["mismatches"] = ground(_not_in_code_only_when_all_read(kept.get("flags") or [], rec), by, stated, most)
        rec["compared_with"] = "description and statement" if "STATED BY THE AGENT" in stated else "description"
        return rec
    if runner is None:
        runner, why = get_runner({})
        if runner is None:
            rec["compare_why"] = why
            return rec
    prompt = COMPARE.replace("{HOW}", how or " (the pull request's title and description)").replace("{STATED}", stated[:12000]).replace("{COMPUTED}", text)
    cwd = Path(tempfile.mkdtemp(prefix="codecop-logic-cmp-"))
    try:
        res = _model_call(runner, prompt, COMPARE_SCHEMA, cap, cwd, model, timeout=300)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    rec["model"]["calls"] += 1
    rec["model"]["cost_usd"] = round(rec["model"]["cost_usd"] + res["cost_usd"], 4)
    if "error" in res:
        rec["compare_why"] = "the comparison did not finish: " + res["error"]
        return rec
    raw = (res["output"] or {}).get("mismatches") or []
    raw = _not_in_code_only_when_all_read(raw, rec)
    if answers is not None:
        answers.put(key, {"version": PROMPT_VERSION, "flags": raw, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        answers.save()
    rec["mismatches"] = ground(raw, by, stated, most)
    rec["compared_with"] = "description and statement" if "STATED BY THE AGENT" in stated else "description"
    rec["mismatches_dropped"] = len(raw) - len(rec["mismatches"])
    return rec


# ---- what a reviewer reads (text) and the summary the comment counts --------------------------------------------------------

def summary(rec: dict | None) -> dict | None:
    """The comment's counts: {shown, entries, unstated, not_in_code, not_read, why}."""
    if not isinstance(rec, dict):
        return None
    ents = [e for e in rec.get("entry_points") or [] if any(c["change"] != "same" for c in e.get("clauses") or [])]
    touched = len(rec.get("entry_points") or [])
    return {"shown": bool(rec.get("shown")), "entries": len(ents), "touched": touched + int(rec.get("more") or 0),
            "by_function": bool(rec.get("by_function") and any(c["change"] != "same" for c in rec["by_function"].get("clauses") or [])),
            "unstated": sum(1 for m in rec.get("mismatches") or [] if m["kind"] == "unstated"),
            "not_in_code": sum(1 for m in rec.get("mismatches") or [] if m["kind"] == "not_in_code"),
            "read": bool((rec.get("model") or {}).get("read")), "why": rec.get("why") or (rec.get("model") or {}).get("why") or "",
            "cost_usd": float((rec.get("model") or {}).get("cost_usd") or 0.0)}


def comment_line(rec: dict | None, link: str = "", s: dict | None = None) -> str:
    """The pull-request comment's one line, "" when the change is not a logic change. `s`: summary(rec) already made."""
    s = s if s is not None else summary(rec)
    if not s or not s["shown"]:
        return ""
    view = f" · [view]({link})" if link else ""
    if not s["read"]:
        n = s["touched"]
        return (f"Logic: {n} entry point{'s' if n != 1 else ''} touched, not read ({s['why'] or 'no model'})"
                if n else f"Logic: changed code no known entry point reaches, not read ({s['why'] or 'no model'})") + view
    n = s["entries"]
    bits = [f"{n} entry point{'s' if n != 1 else ''} changed" if n else "changed code no known entry point reaches"]
    if s["unstated"]:
        bits.append(f"{s['unstated']} change{'s' if s['unstated'] != 1 else ''} the description doesn't mention")
    if s["not_in_code"]:
        bits.append(f"{s['not_in_code']} stated but not found in the code")
    return "Logic: " + " · ".join(bits) + view


def text(rec: dict) -> str:
    """The logic change as text (the CLI)."""
    out = []
    if not rec.get("shown"):
        out.append(f"No logic change: {rec.get('why') or 'nothing to describe'}.")
    s = summary(rec) or {}
    if rec.get("shown"):
        head = comment_line(rec).removeprefix("Logic: ")
        out.append(f"Logic change {rec['base'][:8]}..{(rec.get('head') or 'working tree')[:8]}: {head}")
        out.append(DISCLAIMER)
    if not s.get("read") and rec.get("shown"):
        out.append(f"Not read: {s.get('why') or 'no model'}. The entry points touched and the changed lines in each:")
    for m in rec.get("mismatches") or []:
        if m["kind"] == "unstated":
            out.append(f"! Not in the description: {m['text']}  ({m.get('label')}, {m.get('at')})")
    for m in rec.get("mismatches") or []:
        if m["kind"] == "not_in_code":
            out.append(f"! Stated but not found in the code: {m['text']}  (\"{m.get('quote')}\")")
    for e in (rec.get("entry_points") or []) + ([rec["by_function"]] if rec.get("by_function") else []):
        out.append("")
        out.append(f"## {e['label']}" + (f"  (also {', '.join(e['also'])})" if e.get("also") else "") + (f"  {e['at']}" if e.get("at") else ""))
        if e.get("summary"):
            out.append(e["summary"])
        if e["status"] == "not read":
            out.append("  not read; changed lines: " + "; ".join(f"{p}:{','.join(f'{a}-{b}' if a != b else str(a) for a, b in rs)}"
                                                          for p, rs in (e.get("changed_lines") or {}).items()))
            continue
        same = 0
        for part, label in PARTS:
            cs = [c for c in e["clauses"] if c["part"] == part]
            if not any(c["change"] != "same" for c in cs):
                same += len(cs)
                continue
            out.append(f"  {label}")
            for c in cs:
                flag = "" if c["check"] == ["ok"] else f"  [check: {', '.join(c['check'])}]"
                if c["change"] == "same":
                    out.append(f"    same: {c['after'] or c['before']}  ({', '.join(c['after_at'] or c['before_at'])}){flag}")
                elif c["change"] == "added":
                    out.append(f"    + NEW: {c['after']}  ({', '.join(c['after_at'])}){flag}")
                elif c["change"] == "removed":
                    out.append(f"    - REMOVED: {c['before']}  ({', '.join(c['before_at'])}){flag}")
                else:
                    out.append(f"    ~ WAS: {c['before']}  ({', '.join(c['before_at'])})")
                    out.append(f"      NOW: {c['after']}  ({', '.join(c['after_at'])}){flag}")
        if same:
            out.append(f"  ({same} unchanged clause{'s' if same != 1 else ''} not shown)")
    if rec.get("more"):
        out.append(f"\n{rec['more']} more entry point{'s' if rec['more'] != 1 else ''} reached by other paths: not described.")
    if rec.get("no_entry") and not rec.get("by_function"):
        out.append(f"\nNo entry point known for: {', '.join(rec['no_entry'][:8])}")
    for nr in rec.get("not_read") or []:
        out.append(f"Not read: {nr['count']} file{'s' if nr['count'] != 1 else ''} ({nr['why']}).")
    nd = rec.get("not_described") or []
    if nd:
        out.append("\nChanged, not described above:")
        out += [f"  {x['at']}" + (f": {x['why']}" if x.get("why") else "") for x in nd[:60]]
        if len(nd) > 60:
            out.append(f"  and {len(nd) - 60} more")
    if (rec.get("model") or {}).get("cost_usd"):
        out.append(f"\nModel: {rec['model'].get('name') or 'the agent'}, ${rec['model']['cost_usd']:.2f} (estimate at API rates); "
                   f"{rec['model'].get('cached', 0)} entry point(s) from stored answers.")
    return "\n".join(out)


# ---- the map ---------------------------------------------------------------------------------------------------------------

def write_back(map_path: Path, rec: dict, *, source: str = "") -> int:
    """A merged change's "now" clauses become the map's stored behaviour of those entry points (things[id].behaviour:
    the clauses in the map's clause form, each with its head lines' code hash, the commit and where it came from), as
    define.run_touched updates only the functions a change touches. Entry points the map does not hold are left out (a
    full build adds them). Returns how many were written."""
    from .model import Map
    if not rec.get("head") or rec.get("dirty"):
        return 0
    m = Map.load(map_path)
    n = 0
    for e in rec.get("entry_points") or []:
        if e.get("status") == "not read" or not e.get("entry"):
            continue
        for eid in [e["entry"]] + list(e.get("also_ids") or []):
            t = m.things.get(eid)
            if t is None or t.get("type") != "entry":
                continue
            clauses = []
            for c in e["clauses"]:
                if c["change"] == "removed" or not c.get("after_at"):
                    continue
                clauses.append({"c": "behaviour", "part": c["part"], "says": c["after"], "at": c["after_at"][0], "at_all": c["after_at"],
                                "code_hash": c.get("hash_now") or "", "found": "read", "model": c.get("model") or "", "check": c.get("check")})
            t["behaviour"] = {"commit": rec["head"], "summary": e.get("summary") or "", "clauses": clauses,
                              "from": source or "logic change", "prompt_version": rec.get("prompt_version")}
            n += 1
    if n:
        m.save(map_path)
    return n


def map_file(root: Path, out: Path | None = None) -> Path | None:
    """The map of this repository, when one was built: the out dir's, else the checkout's `.codecop/`."""
    from .. import statedir
    for p in ([Path(out) / "archmap.json"] if out else []) + [statedir.out_dir(root, migrate=False) / "archmap.json",
                                                              Path(root) / ".codecop" / "archmap.json"]:
        if p.exists():
            return p
    return None


# ---- what was stated ---------------------------------------------------------------------------------------------------------

def commit_words(root: Path, base: str, head: str | None) -> str:
    """The change's own commit messages since the base: the stated side locally when no description is given."""
    got = git(root, "log", "--no-color", "--format=%s%n%b", f"{base}..{head or 'HEAD'}", ok=True)
    return got.strip()[:6000]


def stated_text(title: str = "", body: str = "", statements: list[dict] | None = None) -> tuple[str, str]:
    """(the stated side, how it is described to the comparison)."""
    parts = []
    if title.strip() or body.strip():
        parts.append((title.strip() + "\n\n" + body.strip()).strip())
    if statements:
        parts.append("STATED BY THE AGENT (per entry point):\n" + "\n".join(f"- {s.get('entry') or 'the change'}: {s.get('text')}" for s in statements))
    how = " (the pull request's title and description" + (", and the coding agent's own statement" if statements else "") + ")"
    return "\n\n".join(parts), how


def statements_file(root: Path) -> Path:
    from .. import statedir
    return statedir.repo_dir(root) / "logic" / "said.jsonl"


def add_statement(root: Path, entry: str, text_: str, base: str = "", by: str = "") -> dict:
    """The agent's optional statement of an entry point's logic change (`note {kind: "logic"}`), kept beside the
    repository's other state, never in the checkout."""
    text_ = re.sub(r"\s+", " ", str(text_ or "")).strip()
    if not text_:
        raise ValueError("give `text`: what the entry point does now that it did not before")
    row = {"entry": re.sub(r"\s+", " ", str(entry or "")).strip()[:200], "text": text_[:1200], "base": base[:40], "by": by[:120],
           "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    f = statements_file(root)
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def statements(root: Path, base: str = "") -> list[dict]:
    """The agent's statements for this change: those made on the same base (or with no base), newest per entry point."""
    f = statements_file(root)
    if not f.exists():
        return []
    rows = []
    for line in f.read_text().splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and (not base or not r.get("base") or r["base"] == base):
            rows.append(r)
    by: dict[str, dict] = {}
    for r in rows:
        by[r.get("entry") or ""] = r
    return list(by.values())[-10:]


# ---- one run, for the CLI and the pull-request job ------------------------------------------------------------------------

def merge_base(root: Path, base: str, head: str | None) -> str:
    got = git(root, "merge-base", base, head or "HEAD", ok=True).strip()
    return got or rev(root, base)


def save(rec: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False))
    tmp.replace(path)


def local_dir(root: Path) -> Path:
    from .. import statedir
    return statedir.repo_dir(root) / "logic"


def stored_for(root: Path, head: str) -> dict | None:
    """The logic change last computed here for this head commit (the push carries it to the console)."""
    f = local_dir(root) / "results" / f"{head}.json"
    try:
        doc = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("head") == head else None


def run_local(root: Path, base: str, head: str | None, *, config: dict | None = None, title: str = "", body: str | None = None,
              use_model: bool = True, runner=None, log=lambda s: None) -> dict:
    """`codecop arch change`: the change since the merge base with `base`, stated by the given description, else the
    branch's commit messages, and by the agent's statements (note kind logic) for the same base."""
    root = Path(root).resolve()
    mb = merge_base(root, base, head)
    said = statements(root, mb)
    if body is None and not title:
        body = commit_words(root, mb, head)
    stated, how = stated_text(title, body or "", said)
    if body is not None and not title and not said:
        how = " (the change's commit messages)"
    rec = compute(root, mb, head, cache=local_dir(root), config=config, runner=runner, use_model=use_model, stated=stated,
                  stated_how=how, archmap=map_file(root), log=log)
    rec["base_ref"] = base
    if rec.get("head"):
        save(rec, local_dir(root) / "results" / f"{rec['head']}.json")
    save(rec, local_dir(root) / "last.json")
    return rec


def run_job(root: Path, out: Path, base: str, *, config: dict | None = None, runner=None, use_model: bool = True,
            log=lambda s: None, scope_files=()) -> dict:
    """`codecop ci logic`: the pull-request job's logic change, into <out>/logic.json. The title and description come from
    <out>/logic/pr.json (the job writes it); answers and graphs are kept under <out>/logic/ (a repository's state volume
    keeps them between pushes)."""
    root, out = Path(root).resolve(), Path(out)
    st = settings_of(config)
    if not st["enabled"]:
        rec = {"version": VERSION, "shown": False, "why": "switched off ([logic] enabled = false)"}
        save(rec, out / FILE)
        return rec
    pr: dict = {}
    try:
        got = json.loads((out / "logic" / "pr.json").read_text())
        pr = got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        pr = {}
    mb = merge_base(root, base, "HEAD")
    stated, how = stated_text(str(pr.get("title") or ""), str(pr.get("body") or ""))
    rec = compute(root, mb, "HEAD", cache=out / "logic", config=config, runner=runner, use_model=use_model, stated=stated,
                  stated_how=how, archmap=map_file(root, out), log=log, scope_files=scope_files)
    rec["base_ref"] = base
    save(rec, out / FILE)
    return rec


FILE = "logic.json"


def matches(record, base, head, scope_files):
    if not record or record.get("head") != head or record.get("base") != base or record.get("dirty"):
        return False
    hints = sorted(set(scope_files or ()))
    scope = (record.get("map") or {}).get("graph_scope")
    return not scope or not hints or scope.get("hints") == _sha(json.dumps(hints))


def pr_details(root: Path, base: str, head: str, scan_dir: Path | None = None, *, scope_files=(), include_touched=True) -> str:
    """Use only a clean analysis of both PR revisions. Missing analysis gets a deterministic reachability pass."""
    from ..assist import config_of
    from ..proofs.ci import logic_of
    cfg = config_of(root)
    if not settings_of(cfg)["enabled"]:
        return ""
    candidates = [stored_for(root, head)]
    if scan_dir:
        candidates.append(logic_of(scan_dir, head))
    hints = sorted(set(scope_files or ()))
    current = [r for r in candidates if matches(r, base, head, hints)]
    if current:
        rec = max(current, key=lambda r: bool((r.get("model") or {}).get("read")))
    else:
        rec = compute(root, base, head, cache=local_dir(root), config=cfg, use_model=False, scope_files=hints)
    return _pr_logic(rec, include_touched=include_touched)


def _pr_logic(rec: dict, *, include_touched=True) -> str:
    """Only the grounded, changed clauses go into Markdown. No prompts, raw diffs or PR descriptions."""
    from ..learnings import clean_text, refuse_reason

    def safe(value, limit=160):
        if not value or refuse_reason(value):
            return ""
        return clean_text(value, limit)[0]

    signals = []
    for signal in (rec.get("map") or {}).get("static_changes") or []:
        if not isinstance(signal, dict):
            continue
        path = safe(signal.get("file"))
        old, new = safe(signal.get("before")), safe(signal.get("after"))
        a, b = signal.get("before_line"), signal.get("after_line")
        if path and old and new and type(a) is int and type(b) is int:
            signals.append(f"{old} → {new}  (base {path}:{a} → head {path}:{b})")
    if not rec.get("shown") and not signals:
        return ""
    groups = list(rec.get("entry_points") or [])
    if rec.get("by_function"):
        groups.append(rec["by_function"])
    lines = signals[:3]
    for entry in groups:
        label = safe(entry.get("label"), 100)
        if not label:
            continue
        clauses = []
        for clause in entry.get("clauses") or []:
            if clause.get("change") == "same" or clause.get("check") != ["ok"]:
                continue
            before, after = safe(clause.get("before")), safe(clause.get("after"))
            if (clause.get("before") and not before) or (clause.get("after") and not after):
                continue
            cites = clause.get("after_at") or clause.get("before_at")
            if not cites or not (before or after):
                continue
            words = f"{before} → {after}" if before and after else f"Added · {after}" if after else f"Removed · {before}"
            clauses.append(f"  {words}  ({safe(cites[0], 120)})")
        if clauses:
            lines.extend([label, *clauses[:3]])
        elif include_touched and entry.get("status") == "not read":
            lines.append(f"{label} · touched  {safe(entry.get('at'), 120)}")
        if len(lines) >= 16:
            break
    if not lines:
        return ""
    caption = "Logic changes · generated from code" if (rec.get("model") or {}).get("read") else "Entry points touched · static analysis"
    if signals:
        caption = "Changed operations · static analysis" if not groups or not include_touched else "Changed operations and entry points"
    if (rec.get("map") or {}).get("graph_scope"):
        caption += " · partial caller graph"
    return f"<details><summary>{caption}</summary>\n\n```text\n" + "\n".join(lines[:16]) + "\n```\n\n</details>"
