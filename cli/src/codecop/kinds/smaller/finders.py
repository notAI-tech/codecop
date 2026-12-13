"""The four "Could be smaller" finders over the call graph (callgraph.py), and the one ranking.

  copy       two files that are copies of each other: 3 or more near-same functions between the same two files
  duplicate  near-duplicate functions (6-token shingles, Jaccard >= 0.7, clustered; test helpers included); lines saved
             if merged = all their lines minus the largest
  unused     an exported or plain function with no caller in the graph whose name is read nowhere else (source,
             templates, configs), after the guards below
  split      a long file (>= the repository's 98th percentile, 300 code lines at least) or a long function (its own lines
             >= the 99th percentile, 80 at least): only when edited often, at most MAX_SPLITS a list

Ranked by lines removable x the kind's measured precision x (1 + log2(1 + edits in 180 days)); a split counts 3% of
its lines over the percentile. At most MAX_ITEMS; an item under FLOOR is not listed, so a clean repository gets an empty
list. The precisions were measured by hand on five repositories (real + half plausible, over every sample checked).

Not listed on purpose (each under 20% real when measured): wrappers, single-implementation interfaces, options nobody
passes, back-compat code, repeated literals, comment classifiers, test-assertion checks.

Repository text is data: nothing of it runs.
"""

from __future__ import annotations

import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from ... import callgraph as CG

MAX_ITEMS = 15
MAX_SPLITS = 3
FLOOR = 50.0
SIMILAR = 0.7
MIN_TOKENS = 60             # a body shorter than this is too small to be worth merging
COPY_FUNCTIONS = 3
BAND = 2
BUCKET_MAX = 60
# (real + half plausible) / checked, pooled over five repositories
PRECISION = {"dup_file": .82, "dup_fn": .79, "test_dup": .66, "unused_export": .97, "unused_fn": .86, "long_file": .62, "long_fn": .53}
KIND = {"dup_file": "copy", "dup_fn": "duplicate", "test_dup": "duplicate", "unused_export": "unused", "unused_fn": "unused",
        "long_file": "split", "long_fn": "split"}
WHAT = {"dup_file": "Two files that are copies", "dup_fn": "Near-duplicate functions", "test_dup": "Repeated test code",
        "unused_export": "Exported, read nowhere", "unused_fn": "Unused function", "long_file": "Long file, edited often",
        "long_fn": "Long function, edited often"}
GEN = re.compile(r"(^|/)(node_modules|dist|build|vendor|\.venv|target|generated|__generated__|gen|migrations|"
                 r"\.next|coverage|fixtures?|testdata|test_data|snapshots?|__snapshots__)(/|$)|\.min\.js$|\.d\.ts$|"
                 r"_pb2?\.|\.pb\.|lock\.|openapi.*\.ts$|schema\.gen|\.gen\.")
TESTP = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|test_utils)(/|$)|(_test|\.test|\.spec|_spec)\.[a-z]+$|(^|/)test_[^/]*\.py$|conftest\.py$")
COPYNOTE = re.compile(r"byte-identical|identical copy|copy of (this|the) file|kept in sync with|keep in sync|mirror of|vendored|copied from", re.I)
KEEP_NAMES = {"main", "default", "handler", "GET", "POST", "PUT", "DELETE", "PATCH", "setup", "teardown", "new", "fmt", "from",
              "drop", "clone", "eq", "hash", "deref", "into", "try_from", "serialize", "deserialize", "render", "constructor",
              "loader", "action", "meta", "generateMetadata", "generateStaticParams", "middleware", "run", "call", "handle"}
CALLED_BY_NAME = re.compile(r"(visit_|handle_|do_|on_|generic_visit|leave_|component[A-Z]|getDerived|shouldComponent|getSnapshot)")
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_test(g, f: dict) -> bool:
    return "t" in f["flags"] or bool(TESTP.search(g.file(f)))


def _len(f: dict) -> int:
    return f["lines"][1] - f["lines"][0] + 1


def _pct(vals: list, p: float) -> int:
    v = sorted(vals)
    return v[min(len(v) - 1, int(len(v) * p))] if v else 0


def _code_lines(g, rel: str) -> int:
    return sum(1 for ln in g.lines[rel] if ln.strip() and not CG.is_comment(rel, ln))


def _bands(fp: str) -> list[tuple]:
    vals = [int(fp[i:i + 4], 16) for i in range(0, len(fp), 4)]
    out = []
    for b in range(len(vals) // BAND):
        part = tuple(vals[b * BAND:(b + 1) * BAND])
        if CG.EMPTY not in part:
            out.append((b, part))
    return out


def declared_copies(g) -> set[tuple[str, str]]:
    """File pairs that say they are copies on purpose: a header naming the copy (byte-identical, kept in sync, vendored,
    copied from) on either side ("*", file), or a test that names both files near a sameness word (identical, differs,
    in sync, cp): by a path of two segments or more, or by a file name no other file has."""
    files = [f for f in g.lines if not GEN.search(f)]
    noted = {f for f in files if COPYNOTE.search("\n".join(g.lines[f][:60])[:3000])}
    base = defaultdict(list)
    for f in g.lines:
        base[os.path.basename(f)].append(f)
    tails = {}
    for f in g.lines:
        parts = f.split("/")
        for k in range(2, len(parts) + 1):
            tails.setdefault("/".join(parts[-k:]), set()).add(f)
    name = re.compile(r"[\w./-]+\.(?:py|ts|tsx|js|jsx|mjs|rs|go|java)\b")
    same = re.compile(r"identical|differs|in sync|\bcp\b|copy of", re.I)
    pairs: set[tuple[str, str]] = set()
    for f in files:
        if not TESTP.search(f):
            continue
        ls = g.lines[f]
        for i, ln in enumerate(ls):
            if not same.search(ln):
                continue
            named = set()
            for w in name.findall("\n".join(ls[max(0, i - 6):i + 7])):
                w = w.strip("./")
                hit = tails.get(w) if "/" in w else (set(base[w]) if len(base.get(w, ())) == 1 else None)
                if hit and len(hit) == 1:
                    named |= hit
            named.discard(f)
            ns = sorted(named)
            for x in range(len(ns)):
                for y in range(x + 1, len(ns)):
                    pairs.add((ns[x], ns[y]))
    return pairs | {("*", f) for f in noted}


def _declared(pair_or_files, declared: set) -> bool:
    fs = sorted(set(pair_or_files))
    if any(("*", f) in declared for f in fs):
        return True
    return len(fs) == 2 and (fs[0], fs[1]) in declared


def duplicates(g, declared: set) -> list[dict]:
    fns = [f for f in g.fns if f.get("fp") and f.get("tokens", 0) >= MIN_TOKENS and not GEN.search(g.file(f))]
    by = {f["id"]: f for f in fns}
    buckets = defaultdict(list)
    for f in fns:
        for key in _bands(f["fp"]):
            buckets[key].append(f["id"])
    pairs = set()
    for ids in buckets.values():
        if 1 < len(ids) < BUCKET_MAX:
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    pairs.add((ids[i], ids[j]) if ids[i] < ids[j] else (ids[j], ids[i]))

    def contains(a, b):
        return a["file"] == b["file"] and a["lines"][0] <= b["lines"][0] and b["lines"][1] <= a["lines"][1]

    parent: dict[int, int] = {}

    def root(a):
        while parent.get(a, a) != a:
            a = parent.get(a, a)
        return a

    sims = {}
    for a, b in pairs:
        A, B = by[a], by[b]
        if contains(A, B) or contains(B, A):
            continue
        sa, sb = g.shingles.get(a), g.shingles.get(b)
        if not sa or not sb:
            continue
        j = len(sa & sb) / len(sa | sb)
        if j >= SIMILAR:
            sims[(a, b)] = j
            parent[root(a)] = root(b)
    clusters = defaultdict(list)
    for a, b in sims:
        clusters[root(a)].append((a, b))
    rows = []
    for ps in clusters.values():
        mem = sorted({i for p in ps for i in p}, key=lambda i: (g.file(by[i]), by[i]["lines"][0]))
        mem = [i for i in mem if not any(j != i and contains(by[j], by[i]) for j in mem)]
        files = [g.file(by[i]) for i in mem]
        # a member whose file is a declared copy of another member's file says nothing new
        mem = [i for k, i in enumerate(mem) if not any(_declared((files[k], files[m]), declared) for m in range(k))]
        if len(mem) < 2 or _declared({g.file(by[i]) for i in mem}, declared) and len({g.file(by[i]) for i in mem}) == 2:
            continue
        rows.append((mem, [sims.get((min(a, b), max(a, b)), 0) for a, b in ps]))
    out = []
    pairkey = Counter(tuple(sorted({g.file(by[i]) for i in mem})) for mem, _ in rows)
    done = set()
    for mem, js in rows:
        fs = tuple(sorted({g.file(by[i]) for i in mem}))
        tests = all(_is_test(g, by[i]) for i in mem)
        churn = max(g.edits.get(g.file(by[i]), 0) for i in mem)
        if len(fs) == 2 and pairkey[fs] >= COPY_FUNCTIONS:
            if fs in done:
                continue
            done.add(fs)
            same = [m for m, _ in rows if tuple(sorted({g.file(by[i]) for i in m})) == fs]
            tot = sum(_len(by[i]) for m in same for i in m if g.file(by[i]) == fs[1])
            out.append({"sub": "test_dup" if tests else "dup_file", "file": fs[0], "line": 1, "end": 1, "removable": tot, "edits": churn,
                        "name": "", "functions": pairkey[fs], "test": tests,
                        "members": [{"file": f, "line": 1, "end": len(g.lines[f]), "name": ""} for f in fs]})
            continue
        lens = [_len(by[i]) for i in mem]
        first = by[mem[0]]
        out.append({"sub": "test_dup" if tests else "dup_fn", "file": g.file(first), "line": first["lines"][0], "end": first["lines"][1],
                    "removable": sum(lens) - max(lens), "edits": churn, "name": first["name"], "test": tests,
                    "helpers": any(by[i]["callers"] for i in mem),     # a test helper is called; a test function is not
                    "similar": round(min(js), 2) if js else 0,
                    "members": [{"file": g.file(by[i]), "line": by[i]["lines"][0], "end": by[i]["lines"][1], "name": by[i]["name"]} for i in mem]})
    return out


# ---------------------------------------------------------------- unused

def _published(root: Path, rel: str, lang: str, cache: dict) -> bool:
    """The file is the public API of a package others install: a package.json with a name, not private, that names an
    entry (main, module, exports, types); a Cargo.toml whose package carries a description and a licence and is not
    `publish = false`; a Go package that is not `main`, not under internal/, in a module named for a host. Python is
    judged by `__all__` and the package's `__init__.py` (a name it re-exports is read there, so never unused)."""
    want = {"typescript": "package.json", "rust": "Cargo.toml", "go": "go.mod"}.get(lang)
    if not want:
        return False
    d = os.path.dirname(rel)
    while True:
        key = (d, want)
        if key not in cache:
            cache[key] = None
            p = root / d / want
            if p.is_file():
                try:
                    cache[key] = p.read_text(encoding="utf-8", errors="replace")[:20000]
                except OSError:
                    cache[key] = None
        text = cache[key]
        if text is not None:
            if want == "package.json":
                return bool(re.search(r'"name"\s*:', text)) and not re.search(r'"private"\s*:\s*true', text) \
                    and bool(re.search(r'"(main|module|exports|types|typings)"\s*:', text))
            if want == "Cargo.toml":
                return "[package]" in text and not re.search(r"^\s*publish\s*=\s*false", text, re.M) \
                    and bool(re.search(r"^\s*description\s*=", text, re.M)) and bool(re.search(r"^\s*license(-file)?\s*=", text, re.M))
            m = re.search(r"^\s*module\s+(\S+)", text, re.M)
            if not m or "." not in m.group(1).split("/")[0] or "/internal/" in f"/{rel}" or (rel.endswith("_test.go")):
                return False
            src = ((root / rel).read_text(encoding="utf-8", errors="replace")[:4000] if (root / rel).is_file() else "")
            return not re.search(r"^\s*package\s+main\b", src, re.M)
        if not d:
            return False
        d = os.path.dirname(d)


def unused(g) -> list[dict]:
    words: Counter = Counter()
    for rel, ls in g.lines.items():
        for ln in ls:
            words.update(WORD.findall(ln))
    words.update(g.other_words)
    defs = Counter(f["name"] for f in g.fns)
    texts = {}

    def text(rel):
        if rel not in texts:
            texts[rel] = "\n".join(g.lines[rel])
        return texts[rel]
    py_classes = set()
    ts_ifaces = set()
    for rel, ls in g.lines.items():
        if rel.endswith(".py"):
            for ln in ls:
                m = re.match(r"\s*class\s+(\w+)", ln)
                if m:
                    py_classes.add(m.group(1))
        elif rel.endswith((".ts", ".tsx")):
            for ln in ls:
                m = re.search(r"\binterface\s+(\w+)", ln)
                if m:
                    ts_ifaces.add(m.group(1))
    pub_cache: dict = {}
    out = []
    for f in g.fns:
        rel = g.file(f)
        fl = f["flags"]
        if any(c in fl for c in "teifaM") or _is_test(g, f) or GEN.search(rel):
            continue
        nm = f["name"] or ""
        if not nm or nm in KEEP_NAMES or nm.startswith("__") or nm.startswith("test") or len(nm) < 3:
            continue
        if any(c != f["id"] for c in f["callers"]):
            continue
        ls = g.lines[rel]
        a = f["lines"][0]
        head = ls[a - 1] if 0 < a <= len(ls) else ""
        if _decorated(ls, a, head):
            continue        # a decorator or an attribute registers it (a route, a command, a fixture, a derive)
        if words[nm] - 1 - (defs[nm] - 1) > 0:
            continue        # its name is read somewhere else: a call the graph did not link, a string, a template
        if CALLED_BY_NAME.match(nm) or re.match(r"^\s*['\"\w$.-]+\s*:", head):
            continue        # a visitor or handler a framework calls by name; an object literal's key
        if f["lang"] == "go" and re.match(r"^\s*func\s*\(", head):
            continue        # a Go method: it may satisfy an interface no call names
        if f["lang"] == "java" and not re.search(r"\bprivate\b", "\n".join(ls[a - 1:a + 2])):
            continue        # a Java method that is not private may override or implement one a framework calls
        if f["lang"] == "rust" and _rust_trait_method(ls, a, head):
            continue        # a trait method: called through the trait
        if "m" in fl and rel.endswith(".py") and _library_base(ls, a, head, py_classes):
            continue        # a method of a class that implements a library's interface
        if "m" in fl and re.search(r"getattr\(\s*self\s*,\s*f?[\"']", text(rel)):
            continue        # methods looked up by name at run time in this file
        if "m" in fl and nm[:1].islower() and re.search(r"\bimplements\s+\w+", text(rel)):
            ifaces = [i.strip().split("<")[0] for c in re.findall(r"\bimplements\s+([\w, <>]+)\{", text(rel)) for i in c.split(",")]
            if any(i and i not in ts_ifaces for i in ifaces):
                continue    # a class implementing an interface the repository does not declare (a library's)
        if rel.endswith(".py") and re.search(rf"__all__\s*=\s*[\[(][^\])]*['\"]{re.escape(nm)}['\"]", text(rel)):
            continue
        exported = "x" in fl and f["lang"] != "python"
        if exported and _published(g.root, rel, f["lang"], pub_cache):
            continue        # the public API of a package others install
        out.append({"sub": "unused_export" if exported else "unused_fn", "file": rel, "line": a, "end": f["lines"][1],
                    "removable": _len(f), "edits": g.edits.get(rel, 0), "name": nm, "test": False,
                    "members": [{"file": rel, "line": a, "end": f["lines"][1], "name": nm}]})
    return out


def _decorated(ls: list[str], a: int, head: str) -> bool:
    i = a - 2
    while i >= 0 and (ls[i].strip().startswith(("@", "#[", "///", "//", "#")) or not ls[i].strip()):
        s = ls[i].strip()
        if s.startswith(("@", "#[")) and not s.startswith(("#[allow", "#[inline", "#[must_use", "#[doc", "#[cfg_attr(feature")):
            return True
        i -= 1
    return head.lstrip().startswith(("@", "#[")) or bool(re.search(r"export\s+default|module\.exports", head))


def _rust_trait_method(ls: list[str], a: int, head: str) -> bool:
    ind = len(head) - len(head.lstrip())
    k = a - 2
    while k >= 0 and not (ls[k].strip() and len(ls[k]) - len(ls[k].lstrip()) < ind and re.match(r"\s*(impl|trait|mod|fn|pub)\b", ls[k])):
        k -= 1
    return k >= 0 and bool(re.match(r"\s*(impl\b.*\bfor\b|trait\b)", ls[k]))


def _library_base(ls: list[str], a: int, head: str, repo_classes: set) -> bool:
    ind = len(head) - len(head.lstrip())
    k = a - 2
    while k >= 0 and not (ls[k].strip() and len(ls[k]) - len(ls[k].lstrip()) < ind and ls[k].lstrip().startswith("class ")):
        k -= 1
    if k < 0:
        return False
    m = re.search(r"\((.*)\)", ls[k])
    bases = re.findall(r"[\w.]+", m.group(1)) if m else []
    return any(b.split(".")[-1] not in repo_classes for b in bases if b != "object" and "=" not in b)


# ---------------------------------------------------------------- long, edited often

def long_code(g) -> tuple[list[dict], dict]:
    files = [f for f in g.lines if not GEN.search(f)]
    loc = {f: _code_lines(g, f) for f in files}
    prod = [f for f in files if not TESTP.search(f)]
    fl = [loc[f] for f in prod]
    p50, p90, p98 = _pct(fl, .5), _pct(fl, .9), _pct(fl, .98)
    out = []
    for f in prod:
        if loc[f] >= max(p98, 2 * p90, 300):
            out.append({"sub": "long_file", "file": f, "line": 1, "end": len(g.lines[f]), "removable": 0, "edits": g.edits.get(f, 0),
                        "name": "", "size": loc[f], "test": False, "members": [{"file": f, "line": 1, "end": len(g.lines[f]), "name": ""}]})
    fns = [x for x in g.fns if "M" not in x["flags"] and "i" not in x["flags"] and not _is_test(g, x) and g.file(x) in loc]
    kids = defaultdict(int)
    by_file = defaultdict(list)
    for x in [y for y in g.fns if "M" not in y["flags"]]:
        by_file[x["file"]].append(x)
    for xs in by_file.values():
        xs.sort(key=lambda x: (x["lines"][0], -x["lines"][1]))
        stack: list = []
        for x in xs:
            while stack and stack[-1]["lines"][1] < x["lines"][0]:
                stack.pop()
            if stack and x["lines"][1] <= stack[-1]["lines"][1]:
                kids[stack[-1]["id"]] += _len(x) if stack[-1]["id"] != x["id"] else 0
            stack.append(x)
    own = {x["id"]: _len(x) - kids[x["id"]] for x in fns}
    l99 = _pct([_len(x) for x in fns], .99)
    for x in fns:
        if own[x["id"]] >= max(l99, 80):
            rel = g.file(x)
            out.append({"sub": "long_fn", "file": rel, "line": x["lines"][0], "end": x["lines"][1], "removable": 0,
                        "edits": g.edits.get(rel, 0), "name": x["name"], "size": own[x["id"]], "test": False,
                        "members": [{"file": rel, "line": x["lines"][0], "end": x["lines"][1], "name": x["name"]}]})
    return out, {"code_lines": sum(loc[f] for f in prod), "files": len(files), "P50": p50, "P90": p90, "P98": p98, "L99": l99}


# ---------------------------------------------------------------- ranking

def rank(cands: list[dict], sizes: dict, max_items: int = MAX_ITEMS, floor: float = FLOOR) -> list[dict]:
    rows = []
    for x in cands:
        k = x["sub"]
        if x.get("test") and k != "test_dup":
            continue
        rm = x["removable"]
        if k == "long_file":
            rm = 0.03 * max(0, x.get("size", 0) - sizes["P98"])
        elif k == "long_fn":
            rm = 0.03 * max(0, x.get("size", 0) - sizes["L99"])
        score = rm * PRECISION[k] * (1 + math.log2(1 + x["edits"]))
        rows.append((score, x))
    rows.sort(key=lambda r: (-r[0], r[1]["file"], r[1]["line"]))
    out, seen = [], set()
    for score, x in rows:
        if score < floor or len(out) >= max_items:
            break
        key = tuple(sorted((m["file"], m["line"]) for m in x["members"]))
        if key in seen:
            continue
        if KIND[x["sub"]] == "split" and sum(1 for o in out if o["kind"] == "split") >= MAX_SPLITS:
            continue
        seen.add(key)
        out.append(item(x, score))
    return out


def item(x: dict, score: float) -> dict:
    """One listed item in plain words: where, what, what to do, about how many lines it removes, how often it is edited."""
    sub = x["sub"]
    m = x["members"]
    nm = f"`{x['name']}`" if x.get("name") else ""
    if sub == "dup_file" or sub == "test_dup" and not x.get("name"):
        where = f"{m[0]['file']} and {m[1]['file']}"
    elif sub == "long_file":
        where = x["file"]
    else:
        where = f"{x['file']}:{x['line']}" + (f"-{x['end']}" if x["end"] != x["line"] else "")
    if sub in ("dup_file",) or sub == "test_dup" and not x.get("name"):
        do = f"Merge {m[0]['file']} and {m[1]['file']} into one module ({x.get('functions', 0)} near-same functions)"
    elif sub in ("dup_fn", "test_dup"):
        others = len(m) - 1
        if sub == "dup_fn":
            do = f"Keep one {nm} and call it from the other {others} place{'s' if others != 1 else ''}"
        elif not x.get("helpers") and re.match(r"(test|it$|describe$|should)", x.get("name") or ""):
            do = f"Fold the {len(m)} near-same tests into one table-driven test"
        else:
            do = f"Move {nm} into one shared test helper used by the {len(m)} copies"
    elif sub == "unused_export":
        do = f"Delete {nm}: nothing imports, calls or names it"
    elif sub == "unused_fn":
        do = f"Delete {nm}: nothing calls or names it"
    elif sub == "long_file":
        do = f"Split {x['file'].rsplit('/', 1)[-1]} by concern ({x.get('size', 0):,} code lines); this moves code more than it removes"
    else:
        do = f"Split {nm} into steps ({x.get('size', 0):,} lines of its own)"
    sid = "|".join(sorted(f"{mm['file']}:{mm['name'] or mm['line']}" for mm in m))
    return {"kind": KIND[sub], "sub": sub, "what": WHAT[sub], "where": where, "file": x["file"], "line": x["line"], "end": x["end"],
            "name": x.get("name") or "", "do": do, "lines": int(round(x["removable"])), "edits": int(x["edits"]),
            "score": round(score, 1), "precision": PRECISION[sub], "size": "larger" if KIND[sub] == "split" else "small",
            "members": [{"file": mm["file"], "line": mm["line"], "end": mm["end"], "name": mm["name"]} for mm in m[:8]],
            "more_members": max(0, len(m) - 8), "key": sid,
            **({"similar": x["similar"]} if x.get("similar") else {}), **({"code_lines": x["size"]} if x.get("size") else {})}


def find(g, *, max_items: int = MAX_ITEMS, floor: float = FLOOR) -> dict:
    """{items, candidates: {sub: n}, sizes}: the ranked list and what each finder found before the cut."""
    declared = declared_copies(g)
    cands = duplicates(g, declared) + unused(g)
    longs, sizes = long_code(g)
    cands += longs
    return {"items": rank(cands, sizes, max_items, floor), "candidates": dict(Counter(c["sub"] for c in cands)), "sizes": sizes,
            "declared_copies": sum(1 for p in declared if p[0] != "*") + sum(1 for p in declared if p[0] == "*")}
