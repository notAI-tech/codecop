"""Areas: a repository's entry points grouped by what they serve, for the top level of the overview.

An entry point of any kind (a route, a consumer, a job, a command, a page) sits on a path made of its folders, its
file and, for a route, the route's own words. Areas cut that tree: the largest group is split into its parts until
there are about `area_most` groups (a setting), and parts with fewer than `area_least` entry points stay together as
"the rest of" their parent. Code that only builds, tests or ships the product (tests, CI, deploy, scripts) is put in
its own band and not split. Nothing here reads a name of one repository: only folders, files and routes.

Each area says what it holds (entry points by kind), what it reads and writes, how many values it works out, and which
other areas it hands data to through a store both touch (the writer's area to the reader's area).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from .entrylines import works
from .model import Map

TOOLING = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|specs|e2e|\.github|\.circleci|ci|scripts?|deploy\w*|infra\w*|docs?|"
                     r"examples?|benchmarks?|bench|legacy\w*|helper_scripts|tools?|fixtures?|migrations?|cookbook|"
                     r"run_on_server|\.devcontainer)(?:/|$)", re.I)
# path words that name a layer, not a purpose: skipped when an area is named
GENERIC = {"src", "app", "apps", "lib", "libs", "pkg", "internal", "server", "api", "apis", "v1", "v2", "v3", "main",
           "core", "common", "service", "services", "handlers", "routes", "routers", "router", "endpoints", "controllers",
           "index", "views", "pages", "components", "frontend", "backend", "web", "proxy", "modules", "module", "py",
           "cmd", "workers", "worker", "jobs", "utils", "util", "helpers"}
ROUTE_SKIP = re.compile(r"^(?:v\d+\w*|api|apis|[\[{:<*].*|\d+)$", re.I)


def _file(m: Map, t: dict) -> tuple[str, str]:
    """(repo, path) of the entry point's own code: a process started from a deploy file sits with its code."""
    a = t.get("at") or (t.get("trigger") or {}).get("at") or ""
    a = re.sub(r":\d+(?:-\d+)?$", "", a)
    repo = t["id"].split(":", 1)[1].split("/", 1)[0]
    if ":" in a:
        r, a = a.split(":", 1)
        repo = r or repo
    return repo, a


RUST_BIN = re.compile(r"^(.*?/)?src/bin/[^/]+$")


def _tooling(m: Map):
    """Whether an entry point (and its file) only builds, tests or ships the product: a tooling folder, the `__main__`
    block of a module the product imports, or an extra Rust binary (`src/bin/`) of a crate whose main binary is
    `src/main.rs`, when nothing outside its own file starts it."""
    mains = set()
    for t in m.of_type("entry"):
        repo, f = _file(m, t)
        if f.endswith("src/main.rs"):
            mains.add((repo, f[:-len("src/main.rs")]))

    def check(t: dict, repo: str, f: str) -> bool:
        if TOOLING.search(f):
            return True
        if not re.sub(r":\d+(?:-\d+)?$", "", (t.get("trigger") or {}).get("at") or "").endswith(f):
            return False        # a deploy file or another program starts it: product
        b = RUST_BIN.match(f)
        return bool(t.get("imported") or b and (repo, b.group(1) or "") in mains)
    return check


def _route_words(t: dict) -> list[str]:
    r = (t.get("trigger") or {}).get("route") or ""
    r = r.split(" ", 1)[-1]
    return [w for w in r.split("/") if w and not ROUTE_SKIP.match(w)][:3]


def _path(m: Map, t: dict) -> list[str]:
    repo, f = _file(m, t)
    parts = [p for p in f.split("/") if p]
    if parts:
        parts[-1] = re.sub(r"\.\w+$", "", parts[-1])
    return parts + ([f"/{w}" for w in _route_words(t)] if t.get("kind") == "endpoint" else [])


class _Node:
    __slots__ = ("key", "kids", "entries")

    def __init__(self, key: tuple):
        self.key, self.kids, self.entries = key, {}, []

    def size(self) -> int:
        return len(self.entries) + sum(k.size() for k in self.kids.values())

    def all(self) -> list[str]:
        return self.entries + [e for k in self.kids.values() for e in k.all()]

    def down(self) -> "_Node":
        """Past folders that hold one thing only."""
        n = self
        while not n.entries and len(n.kids) == 1:
            n = next(iter(n.kids.values()))
        return n


def _tree(paths: dict[str, list[str]]) -> _Node:
    root = _Node(())
    for eid, p in paths.items():
        n = root
        for i, seg in enumerate(p):
            n = n.kids.setdefault(seg, _Node(tuple(p[:i + 1])))
        n.entries.append(eid)
    return root


def _cut(root: _Node, most: int, least: int) -> list[tuple[tuple, list[str], bool]]:
    """(path, entry ids, is the rest of the path) per area. An area is a group of sibling parts; the largest group is
    split first: a group of several parts gives up its largest part, a group of one part opens into its own parts."""
    groups: list[tuple[_Node, list[_Node], list[str]]] = [(root, [root.down()], [])]     # (parent, parts, own entries)

    def size(g) -> int:
        return sum(n.size() for n in g[1]) + len(g[2])

    while len(groups) < most:
        groups.sort(key=lambda g: -size(g))
        for i, (par, parts, own) in enumerate(groups):
            if len(parts) > 1 or (own and parts):
                parts = sorted(parts, key=lambda n: -n.size())
                if parts[0].size() < least:
                    continue
                groups[i:i + 1] = [(parts[0], [parts[0]], []), (par, parts[1:], own)]
                break
            if len(parts) == 1 and not own and parts[0].kids:
                n = parts[0]
                kids = [k.down() for k in n.kids.values()]
                if max(k.size() for k in kids) < least:
                    continue
                groups[i] = (n, kids, list(n.entries))
                break
        else:
            break
    out = []
    for par, parts, own in groups:
        if len(parts) == 1 and not own:
            out.append((parts[0].key, parts[0].all(), False))
        else:
            out.append((par.key, own + [e for n in parts for e in n.all()], True))
    return out


def _words(seg: str) -> str:
    seg = seg.lstrip("/").strip("()[]{}")
    seg = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", seg)
    seg = re.sub(r"[_\-.\s]+", " ", seg).strip().lower()
    seg = re.sub(r"\b(?:endpoints?|routes?|router|handlers?|controller|service|views?|api)\b", "", seg).strip()
    return seg


def name_of(key: tuple, rest: bool) -> str:
    """Plain words for an area from its path: the last segments that name a purpose."""
    segs = [_words(s) for s in key]
    segs = [s for s in segs if s and s not in GENERIC]
    if not segs:
        return "everything else" if rest else "top level"
    name = segs[-1] if not key[-1].startswith("/") or len(segs) < 2 else " ".join(dict.fromkeys(f"{segs[-2]} {segs[-1]}".split()))
    name = name[:1].upper() + name[1:]
    return f"Rest of {name.lower()}" if rest else name


def apply(m: Map, settings: dict | None = None) -> dict:
    """m.product['areas']: the areas of every repository, product first, tooling as one band each."""
    s = settings or {}
    most, least = int(s.get("area_most", 12)), int(s.get("area_least", 3))
    entries = m.of_type("entry")
    by_repo: dict[str, dict[str, list[str]]] = defaultdict(dict)
    tooling: dict[str, list[str]] = defaultdict(list)
    tool = _tooling(m)
    for t in entries:
        repo, f = _file(m, t)
        if tool(t, repo, f):
            tooling[repo].append(t["id"])
        else:
            by_repo[repo][t["id"]] = _path(m, t)
    out = []
    for repo in sorted(set(by_repo) | set(tooling)):
        cut = _cut(_tree(by_repo.get(repo, {})), most, least) if by_repo.get(repo) else []
        for key, eids, rest in cut:
            out.append({"repo": repo, "path": "/".join(key), "name": name_of(key, rest), "rest": rest, "entries": sorted(eids)})
        if tooling.get(repo):
            out.append({"repo": repo, "path": "", "name": "Build, test and ship", "tooling": True, "entries": sorted(tooling[repo])})
    return _finish(m, out, s)


def _finish(m: Map, out: list[dict], s: dict) -> dict:
    """Ids, each area's own parts (the folder cut inside it), what it holds, reads, writes and works out, and which
    areas hand data to which through a store both touch."""
    least, parts = int(s.get("area_least", 3)), int(s.get("area_parts", 12))
    entries = m.of_type("entry")
    of = {}
    for i, a in enumerate(out):
        a["id"] = f"area:{a['repo']}/{i}"
        a.pop("parts", None)
        for e in a["entries"]:
            of[e] = a["id"]
        if not a.get("tooling") and len(a["entries"]) >= 2 * least:
            sub = _cut(_tree({e: _path(m, m.things[e]) for e in a["entries"] if e in m.things}), parts, least)
            if len(sub) > 1:
                a["parts"] = [{"path": "/".join(k), "name": name_of(k, r), "rest": r, "entries": sorted(es)} for k, es, r in sub]
    writers, readers = defaultdict(set), defaultdict(set)
    for a in out:
        kinds, reads, writes, values = Counter(), Counter(), Counter(), set()
        for eid in a["entries"]:
            t = m.things.get(eid) or {}
            kinds[t.get("kind") or "entry"] += 1
            for st in t.get("reads") or []:
                reads[st] += 1
                readers[st].add(a["id"])
            for x in t.get("effects") or []:
                if x.get("writes"):
                    writes[x["writes"]] += 1
                    writers[x["writes"]].add(a["id"])
            values.update(v for v in t.get("logic") or [] if "@" not in v)
        a["kinds"] = dict(kinds.most_common())
        a["reads"] = [k for k, _ in reads.most_common()]
        a["writes"] = [k for k, _ in writes.most_common()]
        a["values"] = len(values)
        a["working"] = sum(1 for e in a["entries"] if works(m.things.get(e) or {}))
    # A store touched from most areas (sign-in, settings, the audit log) links everything to everything and says nothing:
    # only stores touched from at most a share of the areas count. The build, test and ship band hands nothing on.
    tool = {a["id"] for a in out if a.get("tooling")}
    share = float(s.get("area_hand_share", 0.25))
    most = max(2, int(share * sum(1 for a in out if not a.get("tooling"))))
    hands: Counter = Counter()
    via: dict = defaultdict(list)
    for st, ws in writers.items():
        ws, rs = ws - tool, readers.get(st, set()) - tool
        if len(ws | rs) > most:
            continue
        for w in ws:
            for r in rs:
                if r != w:
                    hands[(w, r)] += 1
                    via[(w, r)].append(st)
    m.product["areas"] = {"areas": out, "hands": [[w, r, n, sorted(via[(w, r)])[:5]] for (w, r), n in hands.most_common()],
                          "entries": len(entries), "in_areas": len(of), "by": "model" if any(a.get("found") == "read" for a in out) else "folders"}
    return {"areas": sum(1 for a in out if not a.get("tooling")), "tooling": sum(len(a["entries"]) for a in out if a.get("tooling")),
            "entries": len(entries), "hands": len(hands)}


# ---- the areas by purpose: one model call per repository groups its files and says what each area does (paid) ------------

STEP = "arch_areas"
VERSION = "2"
MODEL = "sonnet"
PROMPT = """You group a repository's code into the areas a new engineer would want on a one-page overview of the product.
Below: every FILE that declares entry points (HTTP routes, queue consumers, scheduled jobs, commands, pages; a large file
of routes is listed once per first word of its routes, "file /word"), with how many of each kind, a few of them, and the stores its entry points write. Files that only build, test or ship the
product are left out.

Group the files into {lo} to {hi} AREAS by business purpose (what the area is for), not by folder or layer: one purpose
spread over several folders is one area; a folder that serves several purposes is split by file. Put every file in
exactly one area.

For each area give:
- `name`: 2 to 4 plain words (for example "Spend tracking", "Virtual keys", "Policy decisions").
- `sentence`: ONE plain sentence of at most 30 words: what the area takes in, what it works out or decides, and where the
  results go (for example "Takes raw events from the queue, groups them per tenant and writes daily rollups."). Use
  only what the list shows; plain words, no file, function or table names as written in code.
- `files`: the ids of its files ("F3").
"""
SCHEMA = {"type": "object", "properties": {"areas": {"type": "array", "items": {"type": "object", "properties": {
    "name": {"type": "string"}, "sentence": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}},
    "required": ["name", "sentence", "files"]}}}, "required": ["areas"]}


def register() -> None:
    from .. import budget
    budget.register_queue_kind(STEP, step=STEP, label="areas of each repository, by purpose", next_step="arch_build_agent",
                               items_per_call=1, cost=(0.05, 0.40), small=True)


def _listing(m: Map, repo: str, split: int = 12) -> tuple[list[str], dict[str, list[str]]]:
    """One line per file that declares entry points of the repository (not tooling), and the entry points per file id."""
    files: dict[str, list[dict]] = defaultdict(list)
    tool = _tooling(m)
    for t in m.of_type("entry"):
        r, f = _file(m, t)
        if r == repo and f and not tool(t, r, f):
            files[f].append(t)
    for f in [f for f, ts in files.items() if len(ts) >= split]:      # a large file of routes: one line per first route word
        words = defaultdict(list)
        for t in files[f]:
            w = _route_words(t)
            words[f"{f} /{w[0]}" if w else f].append(t)
        if len(words) > 1:
            del files[f]
            files.update(words)
    fan = Counter(x["writes"] for ts in files.values() for x in {y["writes"]: y for t in ts for y in t.get("effects") or [] if y.get("writes")}.values())
    common = {st for st, n in fan.items() if n > max(2, len(files) // 4)}       # written from everywhere: shared plumbing, says nothing of purpose
    lines, of = [], {}
    for k, f in enumerate(sorted(files), 1):
        ts = files[f]
        kinds = Counter(t.get("kind") or "entry" for t in ts)
        some = [((t.get("trigger") or {}).get("route") or t.get("name") or "")[:60] for t in ts[:4]]
        writes = Counter((m.things.get(x["writes"]) or {}).get("name") or x["writes"].split("/")[-1]
                         for t in ts for x in t.get("effects") or [] if x.get("writes") and x["writes"] not in common)
        fid = f"F{k}"
        of[fid] = [t["id"] for t in ts]
        lines.append(f"{fid} {f} | {', '.join(f'{n} {k_}' for k_, n in kinds.most_common())} | e.g. {'; '.join(some)}"
                     + (f" | writes {', '.join(w for w, _ in writes.most_common(4))}" if writes else ""))
    return lines, of


def run(m: Map, runner, answers, log=print, cwd=None, estimate: bool = False, settings: dict | None = None) -> dict:
    """Areas by purpose for each repository of the map, in place of the folder cut; the folder cut stays where no answer is."""
    from pathlib import Path

    from .. import verdicts
    from ..agent import AgentError
    from .summarize import is_plain
    s = settings or {}
    lo, hi = int(s.get("area_least_count", 6)), int(s.get("area_most_count", 20))
    if not m.product.get("areas"):
        apply(m, s)
    stats = {"repos": 0, "areas": 0, "files": 0, "unplaced": 0, "twice": 0, "calls": 0, "cached": 0, "cost_usd": 0.0}
    out = []
    old = m.product["areas"]["areas"]
    for repo in sorted({a["repo"] for a in old}):
        lines, of = _listing(m, repo, int(s.get("area_file_split", 12)))
        if len(lines) < 2:
            out += [a for a in old if a["repo"] == repo]
            continue
        text = PROMPT.format(lo=lo, hi=hi) + "\nFILES\n" + "\n".join(lines)
        ck = answers.key(STEP, text, [], VERSION, MODEL) if answers else ""
        got = answers.get(ck) if answers else None
        if estimate:        # a stored answer is used again, not asked: only the others are counted
            log(f"areas: {repo}: {len(lines)} files, about {len(text) // 4} tokens in" + (" (stored)" if got is not None else ""))
            stats["cached" if got is not None else "calls"] += 1
            continue
        if got is not None:
            ans = got.get("answer") or {}
            stats["cached"] += 1
        elif runner is None:
            out += [a for a in old if a["repo"] == repo]
            continue
        else:
            if hasattr(runner, "tell"):
                runner.tell(STEP, 1)
            try:
                res = runner.run(text, SCHEMA, cwd or Path("."), model=MODEL, max_budget_usd=1.0, timeout_s=900)
            except AgentError as e:
                log(f"areas: {repo}: stopped: {str(e)[:120]}")
                out += [a for a in old if a["repo"] == repo]
                continue
            ans = res.output or {}
            stats["calls"] += 1
            stats["cost_usd"] += res.cost_usd
            if answers is not None and ans:
                answers.put(ck, {"kind": STEP, "answer": ans, "model": MODEL, "at": verdicts.now()})
                answers.save()
        placed: set[str] = set()
        mine = []
        for a in ans.get("areas") or []:
            fids = [f for f in dict.fromkeys(str(x) for x in a.get("files") or []) if f in of]
            stats["twice"] += sum(1 for f in fids if f in placed)
            fids = [f for f in fids if f not in placed]
            if not fids:
                continue
            placed.update(fids)
            name = str(a.get("name") or "").strip()
            sent = str(a.get("sentence") or "").strip()
            mine.append({"repo": repo, "name": name if name and is_plain(name, (repo,), 6) else "Unnamed area",
                         "says": sent if is_plain(sent, (repo,), 40) else "", "files": len(fids), "found": "read", "model": MODEL,
                         "entries": sorted(e for f in fids for e in of[f])})
        left = [e for f, es in of.items() if f not in placed for e in es]
        stats["unplaced"] += sum(1 for f in of if f not in placed)
        if left:
            mine.append({"repo": repo, "name": "Not grouped", "rest": True, "entries": sorted(left)})
        out += mine + [a for a in old if a["repo"] == repo and a.get("tooling")]
        stats["repos"] += 1
        stats["areas"] += len(mine)
        stats["files"] += len(of)
    if not estimate and stats["repos"]:
        _finish(m, out, s)
    log(f"areas: {stats['repos']} repositories, {stats['areas']} areas over {stats['files']} files ({stats['unplaced']} not placed, "
        f"{stats['twice']} named twice); {stats['calls']} calls, {stats['cached']} answers reused, ${stats['cost_usd']:.2f} (estimate)")
    return stats
