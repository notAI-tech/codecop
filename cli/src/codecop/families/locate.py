"""Production shapes placed on call sites across every repository of an organisation.

A database is usually shared: one service's PostgreSQL also serves another service's workers. Placing a pulled workload
only against the scanned repository leaves those unlocated; matching it against every repository of the organisation
(realdb.match.match_many) places them, and the fragment locator places what no text match can.

Grades, strongest first: exact, template, tag (realdb.match), then `fragment` (this module), then nothing.

Fragment locator. Every string literal of non-test source in every repository, normalised like a shape, is indexed as
token 3-grams together with the function that holds it. A shape goes to the file whose literals cover most of its
rarity-weighted grams: at least `min_cover` (0.7) with a margin of `min_margin` (0.05) over the next file of another
directory or repository; a probe of system tables (`system.*`, `pg_catalog`, `information_schema`) needs `min_cover_system`
(0.9). The same SQL held in two repositories cannot be placed in one file.

Query tags. ClickHouse statements carry `log_comment` tags (pulled by ch.workload.tags, read by realdb.match). PostgreSQL
keeps a comment such as `/* codecop:src/x.py:12 */` in the first text of a shape: text_tags() reads it into the same
`tags` field, so the match places it the same way.

Reads repository files as text and the pulled aggregates on disk. No database, no network, no code runs.
"""

from __future__ import annotations

import bisect
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from ..discover import list_files
from ..discover.base import is_test_path
from ..realdb.match import GRADES, SURE, TOKEN, match, shape

DEFAULTS = {
    "min_cover": 0.7,            # share of a shape's rarity-weighted grams the best file's literals must hold
    "min_cover_loose": 0.6,      # ... enough for a non-system shape when the margin holds
    "min_margin": 0.05,          # lead over the next file of another directory or repository
    "min_cover_system": 0.9,     # a probe of system tables is generic: it needs this much
    "min_grams": 4,              # a shape with fewer distinct 3-grams is too short to place by fragments
    "max_file_bytes": 3_000_000,
    "max_sites_per_function": 3, # a shape placed on a function with more sites than this attaches to the function (a builder)
}
EXT = {".rs": "rust", ".go": "go", ".py": "python", ".java": "java", ".kt": "java", ".ts": "ts", ".tsx": "ts", ".sql": "sql"}
LIT = re.compile(r'r#"(.*?)"#|"""(.*?)"""|`([^`]*)`|"((?:[^"\\]|\\.)*)"', re.S)
PY_SINGLE = re.compile(r"'''(.*?)'''|'((?:[^'\\\n]|\\.)*)'", re.S)
FN = {"rust": re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?fn\s+(\w+)"),
      "go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)"),
      "python": re.compile(r"^\s*(?:async\s+)?def\s+(\w+)"),
      "java": re.compile(r"^\s*(?:public|private|protected|static|final|\s)+[\w<>\[\], ?]+\s+(\w+)\s*\([^;]*$"),
      "ts": re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)|^\s*(?:public|private|async|static|\s)*(\w+)\s*\([^)]*\)\s*[:{]")}
SQL_WORD = re.compile(r"(?i)\b(select|from|where|join|group by|order by|insert|update|delete|and|having|limit|as|on|set|values|with|in)\b")
SYSTEM = re.compile(r"\bsystem\.|pg_catalog|information_schema|\bpg_\w+\b", re.I)
BREAK = " ¦ "
SKIP = re.compile(r"(^|/)(node_modules|target|vendor|dist)/|(^|/)\.env|(^|/)envs/")
TAG_IN_TEXT = re.compile(r"(?:/\*|--)\s*(?:codecop|qopt):([A-Za-z0-9_.:/-]{1,80})")


def text_tags(conn: dict) -> dict:
    """The connection with every statement's call-site tag read from its own text (`/* codecop:<tag> */`, `-- codecop:<tag>`):
    PostgreSQL keeps the comment of the first statement of a shape. A tag already pulled (ClickHouse log_comment) is kept."""
    queries = []
    changed = 0
    for q in conn.get("queries") or []:
        tags = list(q.get("tags") or [])
        found = TAG_IN_TEXT.findall(q.get("text") or "")
        known = {t.get("tag") for t in tags}
        for t in found:
            if t not in known:
                tags.append({"tag": t, "executions": int(q.get("executions") or 0), "from": "text"})
                known.add(t)
                changed += 1
        queries.append({**q, "tags": tags} if tags else q)
    return {**conn, "queries": queries} if changed else conn


def norm(text: str, lang: str) -> str:
    t = text.replace("\\n", " ").replace("\\t", " ").replace('\\"', '"')
    t = re.sub(r"\\\s*\n\s*", " ", t)
    if lang == "rust":
        t = re.sub(r"\{\{|\}\}", "", t)
    if lang != "sql":
        t = re.sub(r"\{[\w.:#?<>]*\}|%\[?\d*\]?[sdvq]|\$\{[^}]*\}|@\{\w+\}", BREAK + "? ", t)
    return shape(t)


def grams(sh: str) -> set[str]:
    out = set()
    for seg in sh.split("¦"):
        tk = TOKEN.findall(seg.replace("«»", " "))
        for i in range(len(tk) - 2):
            g = tk[i:i + 3]
            if sum(1 for x in g if re.match(r"[a-z_]", x)) >= 2:
                out.add(" ".join(g))
    return out


class FragmentIndex:
    """Token 3-grams of every SQL-looking literal of every repository, with the (repo, file, function) holding it."""

    def __init__(self, roots: dict[str, Path | str], settings: dict | None = None):
        self.cfg = {**DEFAULTS, **(settings or {})}
        self.idx: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        self.files: set[tuple[str, str]] = set()
        for repo, root in roots.items():
            self._add_repo(repo, Path(root))
        self.nfiles = max(1, len(self.files))

    def _add_repo(self, repo: str, root: Path) -> None:
        for f in list_files(root):
            lang = EXT.get(os.path.splitext(f)[1])
            if not lang or is_test_path(f) or SKIP.search(f):
                continue
            p = root / f
            try:
                if p.stat().st_size > int(self.cfg["max_file_bytes"]):
                    continue
                src = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if lang == "sql":
                g = grams(norm(src, "sql"))
                if g:
                    self.files.add((repo, f))
                    for x in g:
                        self.idx[x].add((repo, f, ""))
                continue
            pat = FN.get(lang)
            lines = src.split("\n")
            starts: list[int] = []
            names: list[str] = []
            for i, line in enumerate(lines):
                m = pat.match(line) if pat else None
                if m:
                    starts.append(i)
                    names.append(next(x for x in m.groups() if x))
            offs = [0]
            for line in lines:
                offs.append(offs[-1] + len(line) + 1)
            lits = [(m.start(), next((x for x in m.groups() if x is not None), "")) for m in LIT.finditer(src)]
            if lang == "python":
                lits += [(m.start(), next((x for x in m.groups() if x is not None), "")) for m in PY_SINGLE.finditer(src)]
            for pos, t in lits:
                if len(t) < 10 or not SQL_WORD.search(t):
                    continue
                g = grams(norm(t, lang))
                if not g:
                    continue
                ln = bisect.bisect_right(offs, pos) - 1
                j = bisect.bisect_right(starts, ln) - 1
                key = (repo, f, names[j] if j >= 0 else "")
                self.files.add((repo, f))
                for x in g:
                    self.idx[x].add(key)

    def locate(self, text: str) -> dict | None:
        """The best file for a production statement, or None when it is too short. {repo, file, cover, second, fns, ok}"""
        sh = shape(text)
        g = grams(sh)
        if len(g) < int(self.cfg["min_grams"]):
            return None
        w = {x: math.log(1 + self.nfiles / (1 + len({k[:2] for k in self.idx.get(x, ())}))) for x in g}
        tot = sum(w.values()) or 1.0
        sc: Counter = Counter()
        fsc: Counter = Counter()
        for x in g:
            seen = set()
            for k in self.idx.get(x, ()):
                sc[k] += w[x]
                if k[:2] not in seen:
                    fsc[k[:2]] += w[x]
                    seen.add(k[:2])
        if not fsc:
            return {"cover": 0.0, "ok": False}
        top = fsc.most_common(4)
        bf, bs = top[0]
        second = next((s for f, s in top[1:] if os.path.dirname(f[1]) != os.path.dirname(bf[1]) or f[0] != bf[0]), 0)
        fns = sorted(((k[2], v / tot) for k, v in sc.items() if k[:2] == bf), key=lambda x: -x[1])[:3]
        cover, second = bs / tot, second / tot
        system = bool(SYSTEM.search(text or ""))
        c = self.cfg
        ok = cover - second >= float(c["min_margin"]) and (cover >= float(c["min_cover"]) or (cover >= float(c["min_cover_loose"]) and not system)) \
            and not (system and cover < float(c["min_cover_system"]))
        return {"repo": bf[0], "file": bf[1], "cover": round(cover, 3), "second": round(second, 3),
                "fns": [[a, round(b, 3)] for a, b in fns], "ok": ok, "system": system}


def place(engine: str, conn: dict, inventories: dict[str, dict], index: FragmentIndex | None, *, own: str,
          settings: dict | None = None) -> dict:
    """Every pulled statement of one engine placed on a call site (or a builder function) of any repository.

    Returns {queries: [{hash, executions, read_bytes, grade, repo, site_ids, file, fn, cover}], located: {...shares},
    by_site: {site_id: [{hash, grade, executions, read_bytes, text}]} for the own repository, builders: {...}}."""
    cfg = {**DEFAULTS, **(settings or {})}
    conn = text_tags(conn)
    qs = {q["hash"]: q for q in conn.get("queries") or [] if q.get("text")}
    rank = {g: i for i, g in enumerate(GRADES)}
    best: dict[str, dict] = {}
    for repo, inv in inventories.items():
        m = match(inv, conn, engine=engine)
        for q in m["queries"]:
            if q["match"] not in SURE:
                continue
            b = best.get(q["hash"])
            if b is None or rank[q["match"]] < rank[b["grade"]] or (q["match"] == b["grade"] and repo == own and b["repo"] != own):
                best[q["hash"]] = {"grade": q["match"], "repo": repo, "site_ids": list(q.get("site_ids") or [])}
    if index is not None:
        for h, q in qs.items():
            if h in best:
                continue
            loc = index.locate(q["text"])
            if loc and loc.get("ok"):
                best[h] = {"grade": "fragment", "repo": loc["repo"], "file": loc["file"], "fn": (loc["fns"][0][0] if loc["fns"] else ""),
                           "cover": loc["cover"], "site_ids": []}
    # fragment placements onto the sites of that file and function
    by_fn: dict[tuple, list[dict]] = defaultdict(list)
    for repo, inv in inventories.items():
        for s in inv.get("call_sites") or []:
            if s.get("is_test") or (s.get("engine") and s.get("engine") != engine):
                continue
            last = re.split(r"[.:]+", s.get("symbol") or "")[-1]
            by_fn[(repo, s["file"], last)].append(s)
            by_fn[(repo, s["file"], None)].append(s)
    builders: dict[str, dict] = {}
    for h, b in best.items():
        if b["grade"] != "fragment":
            continue
        cands = by_fn.get((b["repo"], b["file"], b["fn"])) or []
        if not cands:
            built = [s for s in by_fn.get((b["repo"], b["file"], None), []) if run_time_built(s)]
            cands = built if len(built) == 1 else []
        if len(cands) > int(cfg["max_sites_per_function"]):
            cands = [s for s in cands if run_time_built(s)] or cands
        if cands and len(cands) <= int(cfg["max_sites_per_function"]):
            b["site_ids"] = [s["id"] for s in cands]
        else:
            key = f"{b['repo']}:{b['file']}:{b['fn']}"
            b["builder"] = key
            builders.setdefault(key, {"repo": b["repo"], "file": b["file"], "fn": b["fn"], "hashes": []})["hashes"].append(h)
    tot_e = sum(int(q.get("executions") or 0) for q in qs.values()) or 1
    tot_b = sum(int(q.get("read_bytes") or 0) for q in qs.values()) or 1

    def share(hs) -> dict:
        hs = list(hs)
        return {"shapes": len(hs), "executions": round(sum(int(qs[h].get("executions") or 0) for h in hs) / tot_e, 4),
                "read_bytes": round(sum(int(qs[h].get("read_bytes") or 0) for h in hs) / tot_b, 4)}

    own_sure = [h for h, b in best.items() if b["repo"] == own and b["grade"] in SURE]
    sure = [h for h, b in best.items() if b["grade"] in SURE]
    unloc = [h for h in qs if h not in best]
    located = {"own_repository_sure": share(own_sure), "all_repositories_sure": share(sure), "with_fragments": share(best),
               "unlocated": share(unloc), "unlocated_system": share(h for h in unloc if SYSTEM.search(qs[h]["text"])),
               "by_repository": dict(Counter(b["repo"] for b in best.values())), "by_grade": dict(Counter(b["grade"] for b in best.values()))}
    by_site: dict[str, list[dict]] = defaultdict(list)
    for h, b in best.items():
        if b["repo"] != own:
            continue
        for sid in b["site_ids"]:
            q = qs[h]
            by_site[sid].append({"hash": h, "grade": b["grade"], "executions": int(q.get("executions") or 0),
                                 "read_bytes": int(q.get("read_bytes") or 0), "text": q["text"]})
    rows = [{"hash": h, "executions": int(q.get("executions") or 0), "read_bytes": int(q.get("read_bytes") or 0),
             **({k: v for k, v in best[h].items()} if h in best else {"grade": "none"})} for h, q in qs.items()]
    return {"engine": engine, "since": conn.get("since", ""), "located": located, "queries": rows, "by_site": dict(by_site),
            "builders": {k: v for k, v in builders.items() if v["repo"] == own}}


def run_time_built(site: dict) -> bool:
    sql = site.get("sql") or ""
    return "«" in sql or site.get("resolution") in ("unresolved", "parameter") or not sql.strip()
