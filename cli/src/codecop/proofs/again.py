"""Check again: pointed questions on the lines of a change where a known kind of problem may hide, each with a fixed
answer form that makes the agent run or cite something.

Candidates come from CodeCop's own readers on the change (the working tree against the base, the change the proof list
reads), never from a name alone:

  event_loop  in a changed or new async function (Python, JS/TS, Rust): a call that is not awaited and that, itself or up
              to two calls down (unchanged helpers too), does blocking I/O, CPU work over its input, or calls a known
              blocking API. Python: kinds/loop/blocking.py (python_sites) and the calls kind's blocking_in_async; every
              language: the call graph (discover/origins.build) with the line evidence below. Also the reverse: a changed
              sync function, or a call it adds, that an async caller reaches without awaiting.
  pattern     a changed or new regular expression (kinds/regex/extract.py, which reads a literal on the next line), the
              slow shapes by kinds/regex/syntax.analyse; one with a slow shape is kept by rule (`kept`: the picker may
              sharpen and order it, never drop it).
  timeout     a new outbound call with no time limit (the calls kind's no_timeout sites); a call with a per-call limit in a
              loop over attempts, or several sends with per-call limits, with no overall deadline in the function, only when
              the change adds the send or the retry loop (an edit that follows the file's unchanged calls is not asked).
  per_item    a call in a loop (discover/loops' Tracker) that reaches a query (discover's call sites) or an outbound request
              (the calls kind's calls_in_loop, a client call) within two calls down by the graph.
  long_run    a unit of work under a whole-unit time limit (kinds/scale/limits.units: a job's, an activity's, a message
              handler's, a timeout around a whole job or batch) that the change adds or edits and that reaches, up to three
              calls down, a loop over a set that is not fixed doing slow work per item (network, model, database, a
              subprocess): kept only at the end, the whole run is lost at the limit. One a unit. Also the caller's side: a
              wait with a time limit the change adds for such a unit.

Every candidate with any evidence is raised; `score` orders them and is the fallback picker (pick_mechanical). Nothing of
the repository is run. Filters and consumer asks are not raised (they were not found useful in the experiments).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import change as CH

from . import rules
from .rules import CHECK_WORDS, CHECKS, FORMS, SOURCE_AGENT, SOURCE_RULE, STATE, YES_NO, YES_NO_FIELDS  # noqa: F401

COST = {"event_loop": "about 3 minutes: one timing on a large input", "pattern": "about 3 minutes: two inputs, one timing at two lengths",
        "timeout": "about 2 minutes: read where the client is set up", "per_item": "about 2 minutes: count the items, read the call",
        "filter": "about 3 minutes: follow the value to where rows are compared, try one value",
        "long_run": "about 3 minutes: count the items, time one, read what is kept at the limit",
        "retention": "about 2 minutes: ask how many are added per second and how long each is kept",
        "key_life": "about 3 minutes: read where each key's lifetime is set and renewed"}
WHY = {"event_loop": "Work that takes 20 ms on the event loop delays every other request on it by 20 ms; a test with small data never shows it.",
       "pattern": "A pattern that matches a little too much passes its tests; one that rescans on a near match is slow only on long input.",
       "timeout": "A call with no limit holds a worker for as long as the other side stays silent; a limit per attempt is not a limit for the whole operation.",
       "per_item": "A query or request per item is fine at 10 items and slow at 10,000.",
       "filter": "A filter that is sent but never compared with the rows returns everything, and a test with three rows does not show it.",
       "long_run": "Work that grows with its input passes under the limit in tests; when real input makes it run past the limit, the whole run is lost and every retry starts again from the first item.",
       "retention": "State kept per request is small in tests; at real traffic it holds rate times lifetime entries, and what never leaves grows until the process restarts.",
       "key_life": "Keys that belong together but are renewed apart expire apart: a busy item loses half of itself, and a lease nobody renews runs out while its holder still works."}

# what a sharpened ask must still be about, per kind: the picker may make the question pointed, never change its kind or
# its answer form (refine.validate keeps the rule's words when the sharpened text is about something else)
ABOUT = {"event_loop": re.compile(r"event.loop|\bloop\b|block|await|thread|async|off the loop|stall", re.I),
         "pattern": re.compile(r"\bmatch|near.miss|false positive|\baccept|\breject", re.I),
         "timeout": re.compile(r"\blimit|timeout|deadline|\bwait|hang|silent|slow|seconds|\bbound", re.I),
         "per_item": re.compile(r"per.item|each|loop|batch|items|one call|n\s*\+\s*1|round.trip", re.I),
         "filter": re.compile(r"filter|narrow|\bsort|\border|\bpag|search|scope|\blimit|offset|\brows?\b|\bcount|\bkey\b|param|compar|"
                              r"\bwhere\b|predicate|\blist|\bquery|\bmatch|select|return", re.I),
         "case": re.compile(r"\?"),
         "long_run": re.compile(r"\blimit|timeout|deadline|time.?out|\blost|\bsave|resum|checkpoint|\bkeep|\bstop|retr|redeliver", re.I),
         "retention": re.compile(r"\bkept|\bkeep|remov|grow|per second|a second|\brate\b|evict|expir|\bage\b|bound|\bhold|memory|entries", re.I),
         "key_life": re.compile(r"expir|\bttl\b|renew|refresh|lifetime|\blease|\blive|outliv|\bkey", re.I)}
# a pattern answer's two texts are run only when they read as test strings: one line, short, no prose markers
PROSE = re.compile(r"\be\.g\.|\bi\.e\.|\bfor example\b|\bsuch as\b|\bsomething like\b|\bfollowed by\b|\brepeated\b|\b\d[\d,]*\s*(?:x|times|chars?|characters)\b|"
                   r"\*\s*\d{2,}|\.\.\.|…", re.I)
TEST_STRING_MAX = 300


def about_kind(check: str, text: str) -> bool:
    """Whether an ask's words are still a question of its kind (ABOUT)."""
    pat = ABOUT.get(check)
    return pat is None or bool(pat.search(str(text or "")))


def test_string(text) -> bool:
    """Whether an answer's text reads as a string to run a pattern on, not a description of one."""
    t = str(text if text is not None else "")
    return 0 < len(t) <= TEST_STRING_MAX and "\n" not in t and not PROSE.search(t) and len(t.split()) <= 25


ASYNC_HDR = re.compile(r"\basync\s+(def|fn|function)\b|\basync\s*\*?\s*\(|=\s*async\b|\basync\s+\w+\s*=>|^\s*(?:(?:public|private|protected|static|"
                       r"override|export|default)\s+)*async\s+\*?\w+\s*[(<]|\basync\s+move\b|\basync\s*\{")
OFFLOOP = re.compile(r"to_thread|run_in_executor|spawn_blocking|block_in_place|rayon::|worker_threads|run_in_threadpool|run_sync|ThreadPool|"
                     r"ProcessPool|\.submit\(|sync_to_async|make_async|iterate_in_threadpool|new Worker\(")
IO = re.compile(r"\b\w+Sync\(|\.(read_text|read_bytes|write_text|write_bytes)\(|\bos\.(listdir|walk|scandir)\(|\bglob\.i?glob\(|\.rglob\(|"
                r"\bshutil\.\w+\(|\bsubprocess\.(Popen|run|call|check_output|check_call)\(|\bos\.system\(|\bsocket\.(create_connection|getaddrinfo|"
                r"gethostbyname)\(|\bboto3\.(client|resource)\(|\bstd::fs::|\bfs::(read|write|read_to_string|read_dir|File|copy|remove_file|create_dir\w*|"
                r"metadata)\b|\bFile::(open|create)\(|std::process::Command|\.blocking_\w+\(|reqwest::blocking|\btime\.sleep\(|\brequests\.(get|post|put|"
                r"delete|request|head|patch|Session)\(|\bhttpx\.(get|post|put|delete|request|head|patch|stream|Client)\(|(?<![\w.])open\(|"
                r"std::thread::sleep|thread::sleep\(|\burllib\.request\.urlopen\(|\burlopen\(|\bsqlite3\.connect\(|\bpsycopg2?\.connect\(|"
                r"\bpymysql\.connect\(|\bexecSync\b|\bspawnSync\b|\bpickle\.(load|dump)\(|\bjoblib\.load\(|\btorch\.load\(|\.from_pretrained\(|"
                r"\bImage\.open\(|\bfitz\.open\(|\bPdfReader\(|\bzipfile\.ZipFile\(|\btarfile\.open\(|\.open\(\s*(?:req|request|url)\b")
HEAVY = re.compile(r"\bre\.(compile|search|match|fullmatch|sub|subn|findall|finditer|split)\(|\.(finditer|findall|fullmatch|subn)\(|"
                   r"Regex(?:Builder|Set)?::new\(|\.(is_match|captures|captures_iter|find_iter|replace_all)\(|new RegExp\(|\.(matchAll|replaceAll)\(|"
                   r"\bbase64\.\w+\(|\bb64(de|en)code\(|general_purpose::\w+\.(de|en)code|\bhex::(de|en)code|\b(zlib|gzip|bz2|lzma|zstd|brotli)\.\w*"
                   r"(compress|open)\w*\(|\bhashlib\.\w+\(|\bSha(1|256|512)::|\bcreateHash\(|\bbcrypt\.|\bargon2|\bpbkdf2|\bcopy\.deepcopy\(|"
                   r"\bdeepcopy\(|structuredClone\(|\btiktoken\b|\btokeniz\w*\b|\.encode_batch\(|\.predict\w*\(|\.embed\w*\(|\bnp\.\w+\(|\bpd\.\w+\(|"
                   r"\bcv2\.|\bast\.parse\(|\byaml\.(safe_)?(load|dump)\(|BeautifulSoup\(|\blxml\b|\bdifflib\.|\bcsv\.(reader|DictReader)\(|"
                   r"\bpickle\.(loads|dumps)\(|\bserde_json::(from_\w+|to_\w+)(?:::<[^>]*>)?\(|\bJSON\.(parse|stringify)\(|\bjson\.(loads|dumps|load|dump)\(|"
                   r"\borjson\.(loads|dumps)\(|\bsorted\(|\.sort\(|\.sort_by\w*\(|\.sort_unstable\w*\(|\bmodel_dump\w*\(|\bmodel_validate\w*\(|"
                   r"\bBM25|\bbm25|\.score\w*\(|\.tokens?\(")
JSONLY = re.compile(r"\bserde_json::(from_\w+|to_\w+)(?:::<[^>]*>)?\(|\bJSON\.(parse|stringify)\(|\bjson\.(loads|dumps|load|dump)\(|\borjson\.(loads|dumps)\(|"
                    r"\bsorted\(|\.sort\(|\.sort_by\w*\(|\.sort_unstable\w*\(|\bmodel_dump\w*\(|\bmodel_validate\w*\(")
LOOPL = re.compile(r"^\s*(?:async\s+)?(for|while)\b|\.(map|forEach|flatMap|reduce|for_each|filter_map|flat_map|fold)\(|\bfor\s+[\w(),*]+(?:\s+[\w(),*]+)*\s+in\b|"
                   r"\bloop\s*\{|\.iter\(\)|\.into_iter\(\)|\.chars\(\)|\.lines\(\)")
COMP = re.compile(r"\bfor\s+[\w(),*]+(?:\s+[\w(),*]+)*\s+in\b")
OUTBOUND = re.compile(r"\b(requests|httpx|aiohttp)\.\w+\(|\bfetch\(|\baxios[.(]|\bhttp\.(Get|Post|Head|NewRequest)\(|reqwest::(blocking::)?get\(|\burlopen\(|"
                      r"\.ClientSession\(|\bAsyncClient\(|\b\w*(client|session|http)\w*\.(get|post|put|patch|delete|request|send|stream)\(|"
                      r"\bopener\.open\(|\.Do\(req")
# a function being declared, not called (`fn fetch(&self, ..)`, `def fetch(self):`, `async function fetch(url) {`)
DECLARES = re.compile(r"\s*(pub(\([\w:]+\))?\s+)?(async\s+)?(fn|def|function)\s+\w+\s*[(<]")
CLIENT_CALL = re.compile(r"\b\w*(client|session|http)\w*\.", re.I)
# a client built with its own time limit in the same file (reqwest's builder, an httpx or aiohttp client)
CLIENT_WITH_LIMIT = re.compile(r"(Client::builder\(\)|ClientBuilder|\bClient\(|ClientSession\(|ClientTimeout\()[^;\n]*(\n[^;\n]*){0,3}?timeout", re.I)
SEND = re.compile(r"\.(create|send|request|invoke|stream|post|get|put|patch|delete|fetch|call)\(|\bawait\b|\bsend\w*\(")
HASLIMIT = re.compile(r"timeout\s*[=:(]|wait_for\(|open_timeout|\.timeout\(|WithTimeout|AbortSignal\.timeout", re.I)
DEADLINE = re.compile(r"deadline|monotonic|asyncio\.timeout\(|time_left|remaining|budget|overall|total_timeout|Instant::now|Date\.now|"
                      r"timeout_at|context\.WithDeadline", re.I)
DECOR = re.compile(r"^\s*@\w[\w.]*\.(get|post|put|delete|patch|route|websocket|api_route)\(|^\s*#\[(get|post|put|delete|patch|route)|"
                   r"^\s*@(Get|Post|Put|Delete|Patch|MessagePattern)\(")
HANDLERNAME = re.compile(r"handler|endpoint|route|controller|^(get|post|put|patch|delete)_|^handle", re.I)
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|\"\"\"|''')")
SMALL_NAMES = {"len", "str", "int", "float", "bool", "print", "isinstance", "range", "enumerate", "zip", "list", "dict", "set", "tuple", "getattr",
               "setattr", "hasattr", "append", "push", "format", "join", "info", "debug", "warning", "warn", "error", "log", "min", "max", "sum",
               "any", "all", "map", "filter", "next", "iter", "type", "repr", "super", "Some", "Ok", "Err", "clone", "to_string", "unwrap",
               "expect", "into", "from", "as_str", "as_ref", "get", "keys", "values", "items", "len", "is_empty", "insert", "extend"}
GRAPH_LANGS = ("python", "typescript", "rust", "go", "java")
ASYNC_LANGS = ("python", "typescript", "rust")
MAX_SPAN = 4000         # lines of a function read for its evidence


def sha(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()


def check_id(kind: str, *parts) -> str:
    """The row id of a check: no line number (kind, file, function, what it is about), so it survives moved lines."""
    return "k_" + sha("check", kind, *parts)[:12]


def _norm(t: str) -> str:
    return "".join(str(t).split())


# ---- the change, its lines, the graph ---------------------------------------------------------------------------------

class Reader:
    """The change's files and lines, the removed lines (moved code), the call graph of the changed files and the files
    that resolve them or import them, the loops (discover/loops' Tracker)."""

    def __init__(self, root: Path, ch: dict, src: list[str], resolved: list[str], tracked: list[str] | None = None, max_importers: int = 300):
        from ..discover import LANG_BY_EXT
        self.root, self.ch = Path(root), ch
        self.by_path = {f["path"]: f for f in ch["files"]}
        self.src = [p for p in src if LANG_BY_EXT.get(os.path.splitext(p)[1]) in GRAPH_LANGS]
        self._lines: dict[str, list[str]] = {}
        self.removed = self._removed()
        self.notes: dict = {}
        files = list(dict.fromkeys(self.src + [p for p in resolved if LANG_BY_EXT.get(os.path.splitext(p)[1]) in GRAPH_LANGS]))
        files += [p for p in self._importers(tracked or [], max_importers) if p not in files]
        self.files = files
        t0 = time.monotonic()
        from .reach import _Loops, _graph
        self.g = _graph(self.root, files) if self.src else None
        self.notes["graph_files"] = len(files)
        self.notes["graph_seconds"] = round(time.monotonic() - t0, 1)
        self.loops = _Loops(self.root, self.g) if self.g is not None else None
        self.memo: dict = {}
        self.by_id = {}
        if self.g is not None:
            self.by_id = {fn.id: fn for fn in self.g[0].fns}

    def _removed(self) -> set:
        out: set = set()
        try:
            text = CH.git(self.root, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv", "--relative", self.ch["base"], "--", ".", ok=True)
        except CH.ChangeError:
            return out
        for ln in text.splitlines():
            if ln.startswith("-") and not ln.startswith("---") and len(_norm(ln[1:])) >= 12:
                out.add(_norm(ln[1:]))
        return out

    def _importers(self, tracked: list[str], cap: int) -> list[str]:
        """Files of the change's languages that name a changed module (its file stem as a word): where an async caller of a
        changed sync function may sit. Text search only, at most `cap`."""
        if not tracked or not self.src or cap <= 0:
            return []
        stems = {re.sub(r"^(index|__init__|mod)$", "", os.path.splitext(os.path.basename(p))[0]) or os.path.basename(os.path.dirname(p))
                 for p in self.src}
        stems = {s for s in stems if len(s) >= 3}
        if not stems:
            return []
        word = re.compile(r"(?<![\w$])(" + "|".join(sorted(map(re.escape, stems))) + r")(?![\w$])")
        exts = {os.path.splitext(p)[1] for p in self.src}
        out, seen = [], 0
        from .items import is_test
        for p in tracked:
            if os.path.splitext(p)[1] not in exts or p in self.src or is_test(p) or "node_modules/" in p or p.endswith(".d.ts"):
                continue
            seen += 1
            if seen > 6000:
                break
            try:
                with open(self.root / p, "rb") as fh:
                    head = fh.read(200_000).decode("utf-8", "replace")
            except OSError:
                continue
            if word.search(head):
                out.append(p)
                if len(out) >= cap:
                    break
        return out

    def lines(self, path: str) -> list[str]:
        if path not in self._lines:
            try:
                self._lines[path] = (self.root / path).read_text(errors="replace").splitlines()
            except OSError:
                self._lines[path] = []
        return self._lines[path]

    def text(self, path: str, n: int) -> str:
        ls = self.lines(path)
        return ls[n - 1] if 0 < n <= len(ls) else ""

    def changed(self, path: str, first: int, last: int | None = None) -> bool:
        f = self.by_path.get(path)
        return bool(f) and CH.touched(f, first, last if last is not None else first)

    def added(self, path: str) -> list[int]:
        f = self.by_path.get(path) or {}
        n = len(self.lines(path))
        return [x for a, b in f.get("lines") or [] for x in range(a, b + 1) if 0 < x <= n]

    def moved(self, path: str, n: int) -> bool:
        t = _norm(self.text(path, n))
        return len(t) >= 12 and t in self.removed

    # -- the graph
    def fns(self, path: str) -> list:
        if self.g is None:
            return []
        return [f for f in self.g[0].by_file.get(path, ()) if not f.module]

    def at(self, path: str, line: int):
        best = None
        for f in self.fns(path):
            if f.start <= line <= f.end and (best is None or f.start >= best.start):
                best = f
        return best

    def resolve(self, fn, call) -> list:
        key = (fn.id, call[1], call[2], call[3])
        if key not in self.memo:
            try:
                got = self.g[1][fn.lang].resolve(fn, call)
            except Exception:       # noqa: BLE001 -- a call the graph cannot resolve is not followed
                got = []
            seen: set = set()
            got = [t for t in got if t.id != fn.id and not t.abstract and not t.module and not t.test and not (t.id in seen or seen.add(t.id))]
            self.memo[key] = got if len(got) <= 3 else []
        return self.memo[key]

    def callers(self, fn) -> list:
        if self.g is None:
            return []
        return [self.by_id[c] for c in self.g[3].get(fn.id, ()) if c in self.by_id]

    def header(self, fn) -> list[str]:
        ls = self.lines(fn.file)
        out = []
        for i in range(max(fn.start - 1, 0), min(len(ls), fn.start + 11, fn.end)):
            out.append(ls[i])
            s = ls[i].rstrip()
            if fn.lang == "python" and s.endswith(":"):
                break
            if fn.lang != "python" and (s.endswith("{") or s.endswith("=>") or s.endswith("=> (")):
                break
        return out

    def is_async(self, fn) -> bool:
        h = self.header(fn)
        if fn.lang == "python" and h:       # a decorator line above is not the header
            return bool(re.match(r"\s*async\s+def\b", h[0]))
        return bool(h) and bool(ASYNC_HDR.search(h[0]) or (len(h) > 1 and ASYNC_HDR.search(" ".join(h[:2]))))

    def body(self, fn) -> list[str]:
        ls = self.lines(fn.file)
        return ls[fn.start - 1 + len(self.header(fn)):min(fn.end, fn.start + MAX_SPAN)]

    def fn_text(self, fn) -> str:
        return "\n".join(self.lines(fn.file)[max(fn.start - 1, 0):fn.end])

    def top(self, fn):
        """The function a closure runs in, unless it is handed to a thread (the line above names one)."""
        while fn is not None and fn.inline and fn.lex is not None and not fn.lex.module and not self.is_async(fn):
            hdr = " ".join(self.lines(fn.file)[max(0, fn.start - 2):fn.start])
            if OFFLOOP.search(hdr):
                return None
            fn = fn.lex
        return fn

    def is_new(self, fn) -> bool:
        return all(self.changed(fn.file, x) for x in (fn.start, fn.end)) and self.changed(fn.file, fn.start, fn.end) and \
            sum(1 for x in range(fn.start, fn.end + 1) if self.changed(fn.file, x)) == fn.end - fn.start + 1

    def handler(self, fn) -> bool:
        ls = self.lines(fn.file)
        return any(DECOR.search(ls[i]) for i in range(max(0, fn.start - 6), max(fn.start - 1, 0))) or bool(HANDLERNAME.search(fn.name or ""))

    def loop_at(self, path: str, line: int, name: str, top) -> int:
        """The line of the loop that repeats the call on `line` (the Tracker's loops; else the lines' indentation), or 0."""
        if self.loops is not None:
            got = self.loops.at(path, line, name, top)
            if got and got.get("line"):
                return int(got["line"])
        return _in_loop(self.lines(path), line, (top.start + 1) if top is not None else 1)


def _in_loop(ls: list[str], n: int, floor: int) -> int:
    """By indentation: the loop header above line n (down to `floor`), or a comprehension on the line; 0 when none."""
    t = ls[n - 1] if 0 < n <= len(ls) else ""
    if COMP.search(t) and not re.match(r"\s*(async\s+)?for\b", t):
        return n
    ind = len(t) - len(t.lstrip())
    for k in range(n - 2, max(floor - 2, -1), -1):
        u = ls[k]
        if not u.strip():
            continue
        ui = len(u) - len(u.lstrip())
        if ui < ind:
            if (re.match(r"\s*(?:async\s+)?(for|while)\b", u) or re.search(r"\.(map|forEach|flatMap|for_each|filter_map|flat_map)\(", u)
                    or re.search(r"\bloop\s*\{", u)) and "import" not in u:
                return k + 1
            ind = ui
    return 0


def _evidence(lines: list[str]) -> tuple:
    """(io, heavy, loop, json_only) example lines of a body."""
    io = heavy = loop = js = None
    for t in lines:
        if not t.strip() or COMMENT.match(t):
            continue
        if io is None and IO.search(t) and not OFFLOOP.search(t):
            io = t.strip()
        if HEAVY.search(t):
            if JSONLY.search(t) and not HEAVY.search(JSONLY.sub("", t)):
                js = js or t.strip()
            else:
                heavy = heavy or t.strip()
        if loop is None and LOOPL.search(t):
            loop = t.strip()
    return io, heavy, loop, js


# ---- raising candidates -----------------------------------------------------------------------------------------------

class Raised:
    def __init__(self, rd: Reader):
        self.rd = rd
        self.out: list[dict] = []
        self.at: dict[tuple, dict] = {}        # (kind, file, line) -> candidate
        self.occurrences: dict[tuple, int] = {}

    def add(self, check: str, path: str, line: int, fn, *, score: int, ask: str, evidence: str, about: str, tier: int = 2, **more) -> dict | None:
        key = (check, path, line)
        if key in self.at:
            return None
        if fn is not None and getattr(fn, "test", False):
            # test code inside a source file (a Rust `#[cfg(test)] mod tests`, a test function): never run in production,
            # so never a question; test files are already left out by path
            return None
        rd = self.rd
        name = (fn.symbol or fn.name) if fn is not None else ""
        span = rd.fn_text(fn) if fn is not None else rd.text(path, line)
        if rd.moved(path, line):
            score -= 3
        if fn is not None and rd.handler(fn):
            score += 1
        if fn is not None and rd.is_new(fn):
            score += 1
        # Preserve the original identity for a single site. Count repeats before ranking
        # so a different picker cannot move an answer from one call to another.
        site = (check, path, name, about)
        ordinal = self.occurrences.get(site, 0)
        self.occurrences[site] = ordinal + 1
        identity = (*site, ordinal) if ordinal else site
        c = {"id": check_id(*identity), "check": check, "file": path, "line": int(line), "where": f"{path}:{line}",
             "symbol": name, "ask": ask, "why": WHY[check], "cost": COST[check], "evidence": evidence[:300], "score": int(score), "tier": tier,
             "fingerprint": sha("check", check, " ".join(span.split()), about)[:16], "slot": sha("check-slot", *identity)[:16], **more}
        self.out.append(c)
        self.at[key] = c
        return c


def _call_re(name: str) -> re.Pattern:
    return re.compile(r"(?:[\w\]\[.:]+(?:\.|::))?" + re.escape(name) + r"\s*[(<]")


def _awaited(rd: Reader, fn, n: int, name: str) -> bool:
    ls = rd.lines(fn.file)
    if fn.lang == "rust":
        tail = " ".join(ls[n - 1:n + 4]).split(";")[0]
        return bool(re.search(re.escape(name) + r"\b.*\.await", tail))
    return bool(re.search(r"\bawait\s+(?:\(?\s*)?(?:[\w\]\[\"'.()]+\.)?" + re.escape(name) + r"\s*[(<]", " ".join(ls[max(0, n - 2):n])))


def _loop_want(lines: list[str], depth: int, outer_loop) -> tuple | None:
    io, heavy, loop, js = _evidence(lines)
    if io:
        return (9 - depth, "io", f"does blocking I/O ({io[:80]})")
    if (loop or outer_loop) and heavy:
        return (7 - depth, "cpu", f"loops over its input and does heavy work per item ({heavy[:80]})")
    if heavy:
        return (6 - depth, "cpu", f"does heavy work ({heavy[:80]})")
    if loop and depth == 1:
        return (3, "loop", f"loops over its input ({loop[:80]})")
    if js and depth == 1:
        return (3, "json", f"parses or serializes its input ({js[:80]})")
    return None


def _reach(rd: Reader, fn, call, want, skip_async: bool = True) -> tuple | None:
    """Best (score, what, words, callee, where) for a call followed one and two calls down (sync callees only)."""
    best = None
    for t1 in rd.resolve(fn, call):
        if skip_async and rd.is_async(t1):
            continue
        b1 = rd.body(t1)
        got = want(b1, 1, None)
        if got and (best is None or got[0] > best[0]):
            best = (got[0] - (1 if len(b1) <= 5 else 0), got[1], got[2], t1, f"{t1.file}:{t1.start}")
        l1 = _evidence(b1)[2]
        for c2 in t1.calls:
            if c2[0] != "c":
                continue
            for t2 in rd.resolve(t1, c2):
                if (skip_async and rd.is_async(t2)) or t2.id == fn.id:
                    continue
                b2 = rd.body(t2)
                got = want(b2, 2, l1)
                if got and (best is None or got[0] > best[0]):
                    best = (got[0] - (1 if len(b2) <= 5 else 0), got[1], f"{got[2]}, through {t1.name} then {t2.name} ({t2.file}:{t2.start})",
                            t1, f"{t1.file}:{t1.start}")
    return best


def _event_loop_python(rd: Reader, R: Raised, calls_sites: list[dict]) -> None:
    """kinds/loop/blocking.py's sites (sinks reached through sync helpers of the repository) and the calls kind's direct
    blocking calls in async functions, kept when the change touches the async function's call, the sink or a function on
    the way."""
    py = [p for p in rd.files if p.endswith(".py")]
    if not py:
        return
    try:
        from ..kinds.loop import blocking
        sites = blocking.python_sites(rd.root, py, depth=2)
    except Exception as e:      # noqa: BLE001 -- the reader's trouble is a note; the graph rules still run
        rd.notes["blocking"] = f"not read ({type(e).__name__})"
        sites = []
    for s in sites:
        sink, through = s.get("sink") or {}, s.get("through") or {}
        on = [(s["file"], int(s.get("line") or 0)), (sink.get("file") or "", int(sink.get("line") or 0))]
        on += [(m.group(1), int(m.group(2))) for x in s.get("path") or [] for m in [re.search(r"([\w./-]+\.py):(\d+)", str(x))] if m]
        hit = any(rd.changed(f, ln) for f, ln in on if f)
        if not hit and through.get("file"):
            tf = rd.at(through["file"], int(through.get("line") or 0))
            hit = tf is not None and rd.changed(tf.file, tf.start, tf.end)
        if not hit:
            fn0 = rd.at(s["file"], int(s.get("line") or 0))
            hit = fn0 is not None and rd.is_new(fn0)
        if not hit:
            continue
        fn = rd.at(s["file"], int(s.get("line") or 0))
        depth = 0 if not through else (1 + len(s.get("path") or []))
        lp = bool(s.get("in_loop"))
        from ..kinds.loop.blocking import FAMILY_WORDS, evidence_words
        what = FAMILY_WORDS.get(s.get("family") or "", "blocks")
        callee = s.get("callee") or sink.get("name") or "the call"
        R.add("event_loop", s["file"], int(s["line"]), fn, score=(9 if depth == 0 else 8 if depth == 1 else 7) + (1 if lp else 0),
              tier=0, about=callee,
              ask=(f"`{s.get('function') or (fn.name if fn else '')}` is async and the call to `{callee}` at {s['file']}:{s['line']} "
                   f"{what}{' (' + str(depth) + ' call' + ('s' if depth != 1 else '') + ' down)' if depth else ''}, on the event loop and not awaited"
                   + (", once per item of a loop" if lp else "") + ". How large can its input get, how long does it take at that size, and does it run off the loop?"),
              evidence=evidence_words(s))
    for s in calls_sites:
        if s.get("scenario") != "blocking_in_async" or not rd.changed(s.get("file") or "", int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0)):
            continue
        fn = rd.at(s["file"], int(s["line"]))
        R.add("event_loop", s["file"], int(s["line"]), fn, score=9, tier=0, about=str(s.get("call") or ""),
              ask=(f"`{s.get('function') or (fn.name if fn else '')}` is async and `{s.get('call')}` at {s['file']}:{s['line']} waits without "
                   "yielding, on the event loop. How large can its input get, how long does it take at that size, and does it run off the loop?"),
              evidence=str(s.get("code") or "")[:200])


def _event_loop_graph(rd: Reader, R: Raised) -> None:
    """Every language: a call on a changed line of an async function, not awaited and not handed to a thread, whose own text
    or whose sync callees (two calls down) show blocking I/O or work over the input."""
    for p in rd.src:
        for fn0 in rd.fns(p):
            for call in fn0.calls:
                kind, name, n = call[0], call[1], call[3]
                if kind != "c" or not name or name in SMALL_NAMES or not rd.changed(p, n):
                    continue
                t = rd.text(p, n)
                fn = rd.top(fn0)
                if fn is None or COMMENT.match(t) or fn.lang not in ASYNC_LANGS or not rd.is_async(fn) or not (fn0 is fn or fn0.inline):
                    continue
                if ("event_loop", p, n) in R.at or _awaited(rd, fn, n, name) or OFFLOOP.search(" ".join(rd.lines(p)[max(0, n - 4):n])):
                    continue
                m = _call_re(name).search(t)
                frag = t[m.start():] if m else t
                got = None
                if m and IO.search(frag[:len(m.group(0)) + 1] + ")"):
                    got = (9, "io", "waits without yielding", None, "")
                else:
                    r = _reach(rd, fn, call, _loop_want)
                    if r:
                        got = (r[0], r[1], r[2], r[3], r[4])
                    elif m and HEAVY.search(frag[:len(m.group(0)) + 40]):
                        got = (3, "json", "parses, serializes or sorts data") if JSONLY.search(frag[:len(m.group(0)) + 40]) else \
                            (5, "cpu", "does heavy work (a pattern, a decode, a hash, a model or a parse)")
                        got = (*got, None, "")
                if got is None:
                    continue
                lp = rd.loop_at(p, n, name, fn)
                where = f" ({got[4]})" if got[4] else ""
                R.add("event_loop", p, n, fn, score=got[0] + (1 if lp else 0), tier=0 if got[1] == "io" else 2, about=name,
                      ask=(f"`{fn.name}` is async and the call to `{name}`{where} at {p}:{n} {got[2]}, on the event loop and not awaited"
                           + (f"; it runs once per item of the loop at line {lp}" if lp and lp != n else "")
                           + ". How large can its input get, how long does it take at that size, and does it run off the loop?"),
                      evidence=t.strip()[:200])


def _event_loop_lines(rd: Reader, R: Raised) -> None:
    """A changed line of an async function whose own statement calls a known blocking API or does heavy work through a
    library (a parse, a decode, a pattern, a hash): calls the graph does not list, since they name no function of the
    repository (`serde_json::from_slice`, `json.loads`, `opener.open`)."""
    for p in rd.src:
        for n in rd.added(p):
            t = rd.text(p, n)
            if not t.strip() or COMMENT.match(t) or ("event_loop", p, n) in R.at:
                continue
            fn0 = rd.at(p, n)
            fn = rd.top(fn0) if fn0 is not None else None
            if fn is None or fn.lang not in ASYNC_LANGS or not rd.is_async(fn) or not (fn0 is fn or fn0.inline):
                continue
            ls = rd.lines(p)
            stmt = " ".join(ls[n - 1:n + 3]).split(";")[0] if fn.lang == "rust" else t
            awaited = ".await" in stmt if fn.lang == "rust" else bool(re.search(r"\bawait\b", " ".join(ls[max(0, n - 2):n])))
            if awaited or OFFLOOP.search(" ".join(ls[max(0, n - 4):n + 1])):
                continue
            io, heavy = IO.search(t), HEAVY.search(t)
            if not io and not heavy:
                continue
            what = ("waits without yielding" if io else "parses, serializes or sorts data" if JSONLY.search(t) and not HEAVY.search(JSONLY.sub("", t))
                    else "does heavy work (a pattern, a decode, a hash, a model or a parse)")
            score = 9 if io else 3 if what.startswith("parses") else 5
            lp = rd.loop_at(p, n, (io or heavy).group(0).split("(")[0].split(".")[-1], fn)
            R.add("event_loop", p, n, fn, score=score + (1 if lp else 0), tier=0 if io else 2, about=(io or heavy).group(0)[:60],
                  ask=(f"`{fn.name}` is async and line {p}:{n} {what} with `{(io or heavy).group(0).rstrip('(')}`, on the event loop and not awaited"
                       + (f"; it runs once per item of the loop at line {lp}" if lp and lp != n else "")
                       + ". How large can its input get, how long does it take at that size, and does it run off the loop?"),
                  evidence=t.strip()[:200])


def _event_loop_reverse(rd: Reader, R: Raised) -> None:
    """A changed sync function whose changed lines (or the calls they add, two down) block or work over the input, called
    without await from an async function (one or two calls up, unchanged callers too): asked at the async call site."""
    if rd.g is None:
        return
    for p in rd.src:
        for s in rd.fns(p):
            if s.inline or s.lang not in ASYNC_LANGS or rd.is_async(s):
                continue
            mine = [x for x in rd.added(p) if s.start <= x <= s.end]
            if not mine:
                continue
            added = [rd.text(p, x) for x in mine if not COMMENT.match(rd.text(p, x))]
            io, heavy, loop, _js = _evidence(added)
            _bio, bheavy, bloop, _ = _evidence(rd.body(s))
            got = None
            if io:
                got = (8, "io", f"does blocking I/O ({io[:80]})")
            elif (heavy and bloop) or (loop and bheavy):
                got = (6, "cpu", f"loops over its input and does heavy work per item ({(heavy or bheavy)[:80]})")
            else:       # the change adds a call: what it reaches counts too (the evidence is rarely on the added line)
                for call in s.calls:
                    if call[0] == "c" and call[3] in mine and call[1] not in SMALL_NAMES:
                        r = _reach(rd, s, call, _loop_want)
                        if r and r[1] in ("io", "cpu") and (got is None or r[0] > got[0]):
                            got = (r[0] - 1, r[1], f"calls `{call[1]}`, which {r[2]}")
            if got is None:
                continue
            todo, done, made = [(s, 1, [])], set(), False
            while todo and not made:
                f, d, via = todo.pop()
                for a0 in rd.callers(f):
                    if a0.module or a0.test or a0.id in done:
                        continue
                    done.add(a0.id)
                    a = rd.top(a0)
                    if a is None:
                        continue
                    if rd.is_async(a):
                        for call in a0.calls:
                            if call[0] != "c" or call[1] != f.name:
                                continue
                            n = call[3]
                            if _awaited(rd, a, n, f.name) or OFFLOOP.search(" ".join(rd.lines(a.file)[max(0, n - 4):n])):
                                continue
                            lp = rd.loop_at(a.file, n, f.name, a)
                            chain = " then ".join(f"`{x}`" for x in [f.name] + via)
                            c = R.add("event_loop", a.file, n, a, score=got[0] - (d - 1) + (1 if lp else 0), tier=0 if got[1] == "io" else 2,
                                      about=f"{f.name}<-{s.name}",
                                      ask=(f"`{a.name}` is async and calls {chain} at {a.file}:{n}, not awaited; this change makes `{s.name}` "
                                           f"({s.file}:{s.start}) do work that {got[2]}. How large can its input get, how long does it take at that size, "
                                           "and does it run off the loop?"),
                                      evidence=rd.text(a.file, n).strip()[:200], reverse=True)
                            made = c is not None or ("event_loop", a.file, n) in R.at
                            break
                        if made:
                            break
                    elif d < 2:
                        todo.append((a0, d + 1, [s.name] if f is s else via))


# ---- through an unchanged call: a whole collection walked on the loop -----------------------------------------------------

# a collection the object (or the module) keeps: `self.x`, `this.x`, a module-level name
_HELD = r"(?:self|this|cls)\.(\w+)(?=\s*[)\]:,]|\s*$|\s+if\b|\.(?:items|values|keys|copy|iter|iter_mut|entries|forEach|filter|map|reduce|some|every|sort|retain|drain)\()"
# a pass over all of it: a loop header, a comprehension or a library call that reads every entry
WHOLE = {
    "python": re.compile(r"^\s*(?:async\s+)?for\s+[\w(),\s*]+\s+in\s+(?:(?:list|tuple|sorted|reversed|enumerate)\(\s*)*" + _HELD + r"\b|"
                         r"\bfor\s+[\w(),\s*]+\s+in\s+(?:(?:list|tuple|sorted|reversed|enumerate)\(\s*)*" + _HELD + r"\b[^\n]*[\])]|"
                         r"\b(?:sorted|max|min|sum|any|all|heapq\.\w+)\(\s*" + _HELD + r"\b"),
    "typescript": re.compile(r"\bfor\s*\(\s*(?:const|let|var)\s+[^)]*?\bof\s+(?:Array\.from\(\s*)?" + _HELD + r"\b|"
                             r"(?:^|[^\w.])" + _HELD + r"(?:\.(?:values|keys|entries)\(\))?\.(?:forEach|filter|map|reduce|some|every|sort)\(|"
                             r"Array\.from\(\s*" + _HELD + r"\b"),
    "rust": re.compile(r"\bfor\s+[\w(),\s&]+\s+in\s+&?(?:mut\s+)?" + _HELD + r"\b|" + _HELD + r"\.(?:retain|iter|iter_mut|values|keys|drain)\("),
}
# where entries are added (per call): the collection grows while the program runs
GROWS = {
    "python": r"(?:self|cls)\.{name}(?:\[[^\]]+\]\s*=(?!=)|\.(?:add|append|appendleft|setdefault|update|insert)\()",
    "typescript": r"this\.{name}(?:\[[^\]]+\]\s*=(?!=)|\.(?:set|push|add|unshift)\()",
    "rust": r"self\.{name}\.(?:insert|push|push_back|entry)\(",
}
# a lock held: by the caller around the call, or by the callee around its pass
LOCKED = re.compile(r"\b(?:async\s+)?with\s+[^\n:]*(?:lock|mutex|semaphore)\w*\b|\.(?:lock|write|read)\(\)\s*\.await|"
                    r"runExclusive\(|\.acquire\(\)", re.I)
# collections that hold a fixed set (configuration, handlers): a pass over them does not grow
FIXED_NAMES = re.compile(r"(?i)^_*(?:handlers?|routes?|plugins?|tools?|config\w*|settings|options|middlewares?|schemas?|providers?|"
                         r"factories|registry|commands|fields|columns|headers|rules|patterns|templates|loaders?|backends|types|kinds|"
                         r"defaults|env|params|args|kwargs)$")


# functions that run once (start, stop), not per request: a pass there costs nothing that grows with use
ONCE_NAMES = re.compile(r"(?i)lifespan|shutdown|startup|^_*(?:start|stop|close|aclose|init|setup|teardown|cleanup|main|run_forever)$|^__")


# an object that lives as long as the program: one made at module level (`store = EventStore()`), or a class named for
# what is kept across requests that no factory makes per call (`for_tenant`) and whose constructor takes no request
LONG_LIVED = re.compile(r"(?:Store|Registry|Cluster|Broker|Hub|Pool|Cache|Limiter|Tracker|Bus|Dispatcher|Supervisor|Broadcaster)s?$")
PER_CALL_INIT = re.compile(r"\b(?:user|user_id|request|req|tenant_id|app_id|run_id|workflow_\w+|graph|flow|job_id|session_id)\s*[:,=)]")


def long_lived(rd: Reader, path: str, cls: str) -> bool:
    """Whether instances of class `cls` (of file `path`) live as long as the program. A module's own collection (cls "")
    always does."""
    if not cls:
        return True
    key = ("long-lived", cls)
    if key not in rd.memo:
        rx = re.compile(r"(?m)^[A-Za-z_]\w*\s*(?::[^=\n]+)?=\s*(?:[\w.]+\.)?%s\(" % re.escape(cls))
        if any(rx.search("\n".join(rd.lines(f))) for f in list(dict.fromkeys([path] + rd.files))[:400]):
            rd.memo[key] = True
        elif not LONG_LIVED.search(cls):
            rd.memo[key] = False
        else:
            text = "\n".join(rd.lines(path))
            m = re.search(r"(?ms)^class\s+%s\b.*?(?=^class\s|\Z)" % re.escape(cls), text)
            body = m.group(0) if m else ""
            init = re.search(r"def __init__\(([^)]*)\)", body)
            rd.memo[key] = not (re.search(r"def\s+(?:for|from)_\w+\(\s*cls\b", body) or (init and PER_CALL_INIT.search(init.group(1) + ")")))
    return rd.memo[key]


def _whole_pass(rd: Reader, t) -> tuple | None:
    """(line, collection, lock) of a pass over a whole collection the object keeps, in function `t`'s own body, when the
    collection is added to somewhere in its file (it grows) and the pass does not await. None when there is none."""
    rx = WHOLE.get(t.lang)
    if rx is None:
        return None
    ls = rd.lines(t.file)
    body_from = t.start + len(rd.header(t))
    text = "\n".join(ls)
    for n in range(body_from, min(t.end, t.start + MAX_SPAN) + 1):
        s = ls[n - 1] if 0 < n <= len(ls) else ""
        if not s.strip() or COMMENT.match(s):
            continue
        m = rx.search(s)
        if not m:
            continue
        name = next((g for g in m.groups() if g), "")
        if not name or FIXED_NAMES.match(name) or name.isupper():
            continue
        if not re.search(GROWS[t.lang].format(name=re.escape(name)), text):
            continue        # nothing adds to it: a fixed set
        if not long_lived(rd, t.file, str(getattr(t, "container", "") or "").split(".")[-1]):
            continue        # an object made per call (a graph, a request): its collections are as large as one call makes them
        # the pass itself awaits (an async loop that yields per entry): not a stall
        ind = len(s) - len(s.lstrip())
        span = [s]
        for k in range(n, min(t.end, n + 60)):
            u = ls[k] if k < len(ls) else ""
            if u.strip() and len(u) - len(u.lstrip()) <= ind and t.lang == "python":
                break
            span.append(u)
        if re.search(r"\bawait\b|\.await\b", "\n".join(span)):
            continue
        lock = bool(LOCKED.search("\n".join(ls[body_from - 1:n])))
        return n, name, lock
    return None


def _caller_lock(rd: Reader, fn, n: int) -> bool:
    """Whether the call on line n of `fn` sits inside a block that holds a lock (`async with self._lock:` above it, at a
    lower indentation)."""
    ls = rd.lines(fn.file)
    t = ls[n - 1] if 0 < n <= len(ls) else ""
    ind = len(t) - len(t.lstrip())
    for k in range(n - 2, max(fn.start - 2, -1), -1):
        u = ls[k]
        if not u.strip():
            continue
        ui = len(u) - len(u.lstrip())
        if ui < ind:
            if LOCKED.search(u):
                return True
            ind = ui
    return False


def _event_loop_through(rd: Reader, R: Raised) -> None:
    """A changed async function that calls, on a line the change did not touch, a function of the repository (one or two
    calls down, changed or not) that goes through a whole collection the object keeps and that grows, without yielding.
    Raised for the question pick only (`pick_only`): CodeCop's own order never asks it (rules alone were mostly noise
    for this shape)."""
    done: set = set()       # one question per pass (the callee and its collection), at its first caller
    for p in rd.src:
        for fn0 in rd.fns(p):
            fn = rd.top(fn0)
            if fn is None or fn.lang not in WHOLE or not rd.is_async(fn) or not (fn0 is fn or fn0.inline):
                continue
            if not rd.changed(fn.file, fn.start, fn.end) or ONCE_NAMES.search(fn.name or ""):
                continue
            for call in fn0.calls:
                kind, name, n = call[0], call[1], call[3]
                if kind != "c" or not name or name in SMALL_NAMES or rd.changed(p, n) or ("event_loop", p, n) in R.at:
                    continue
                t = rd.text(p, n)
                if COMMENT.match(t) or _awaited(rd, fn, n, name) or OFFLOOP.search(" ".join(rd.lines(p)[max(0, n - 4):n])):
                    continue
                got = None
                for t1 in rd.resolve(fn0, call):
                    if rd.is_async(t1) or t1.lang != fn.lang:
                        continue
                    w = _whole_pass(rd, t1)
                    if w:
                        got = (t1, t1, w)
                        break
                    for c2 in t1.calls:
                        if c2[0] != "c" or c2[1] in SMALL_NAMES:
                            continue
                        for t2 in rd.resolve(t1, c2):
                            if rd.is_async(t2) or t2.id == fn.id:
                                continue
                            w = _whole_pass(rd, t2)
                            if w:
                                got = (t1, t2, w)
                                break
                        if got:
                            break
                    if got:
                        break
                if not got:
                    continue
                t1, t2, (ln, coll, lock_in) = got
                if (t2.id, coll) in done:
                    continue
                done.add((t2.id, coll))
                lock = lock_in or _caller_lock(rd, fn, n)
                me = "self" if fn.lang != "typescript" else "this"
                via = f"`{t1.name}` ({t1.file}:{t1.start})" + (f", then `{t2.name}` ({t2.file}:{t2.start})" if t2 is not t1 else "")
                R.add("event_loop", p, n, fn, score=7 if lock else 6, tier=2, about=f"through:{t2.name}:{coll}",
                      ask=(f"`{fn.name}` is async and calls {via} at {p}:{n}, a line this change did not touch; it goes through every entry "
                           f"of `{me}.{coll}` ({t2.file}:{ln}) without yielding" + (", while a lock is held" if lock else "")
                           + ", on the event loop, on every call. How many entries can it hold at the busiest, how long does one pass take at "
                           "that size, and does it need to run on every call?"),
                      evidence=rd.text(t2.file, ln).strip()[:200], pick_only=True, through=True)


def _per_item(rd: Reader, R: Raised, calls_sites: list[dict], query_at: dict, loop_rows: dict) -> None:
    """A call in a loop that reaches a query (discover's call sites) or an outbound request (the calls kind; a client call)
    within two calls down. A loop the list already holds as a loop row is not asked again."""
    for s in calls_sites:
        if s.get("scenario") != "calls_in_loop":
            continue
        f, n = s.get("file") or "", int(s.get("line") or 0)
        lp = int(s.get("loop_line") or 0)
        if not (rd.changed(f, n, int(s.get("end_line") or n)) or (lp and rd.changed(f, lp))):
            continue
        fn = rd.at(f, n)
        R.add("per_item", f, n, fn, score=6, tier=1, about=f"{s.get('call') or ''}@{lp}",
              ask=(f"The request `{s.get('call')}` at {f}:{n} runs once per item of a loop{' (line ' + str(lp) + ')' if lp else ''}. "
                   "How many items at most, and can it be one call for all of them?"),
              evidence=str(s.get("code") or "")[:200])
    for p in rd.src:
        for fn0 in rd.fns(p):
            fn = rd.top(fn0)
            if fn is None:
                continue
            for call in fn0.calls:
                kind, name, n = call[0], call[1], call[3]
                if kind != "c" or not name or name in SMALL_NAMES:
                    continue
                lp = rd.loop_at(p, n, name, fn)
                if not lp or not (rd.changed(p, n) or rd.changed(p, lp)) or lp in loop_rows.get(p, ()) or ("per_item", p, n) in R.at:
                    continue
                t = rd.text(p, n)
                if lp == n and re.search(r"\bin\b.*" + re.escape(name) + r"\s*\(", t) and not re.search(re.escape(name) + r"\s*\(.*\bfor\b", t):
                    continue        # the call makes the loop's items, it does not run per item
                if query_at.get((p, n)):
                    continue        # a statement written in the loop: the list's loop row is its question
                m = _call_re(name).search(t)
                via = ""
                if m and OUTBOUND.search(t[m.start():m.end() + 20]):
                    via = f"sends a request ({t.strip()[:60]})"
                else:
                    for t1 in rd.resolve(fn0, call):
                        q = _reaches(rd, t1, query_at)
                        if q:
                            via = f"calls `{name}` ({t1.file}:{t1.start}), which {q}"
                            break
                        for c2 in t1.calls:
                            if c2[0] != "c":
                                continue
                            for t2 in rd.resolve(t1, c2):
                                q = _reaches(rd, t2, query_at)
                                if q:
                                    via = f"calls `{name}` then `{t2.name}` ({t2.file}:{t2.start}), which {q}"
                                    break
                            if via:
                                break
                        if via:
                            break
                if not via:
                    continue
                R.add("per_item", p, n, fn, score=6 if via.startswith("sends") else 5, tier=1, about=f"{name}@{lp}",
                      ask=(f"The call to `{name}` at {p}:{n} {via}, once per item of the loop at line {lp}. "
                           "How many items at most, and can it be one call for all of them?"),
                      evidence=t.strip()[:200])


def _reaches(rd: Reader, fn, query_at: dict) -> str:
    """'runs a query (file:line)' or 'sends a request (...)' when the function's own lines hold one, else ''."""
    for (f, ln), what in query_at.items():
        if f == fn.file and fn.start <= ln <= fn.end:
            return f"runs a query ({f}:{ln}, {what})"
    for t in rd.body(fn):
        if not COMMENT.match(t) and OUTBOUND.search(t):
            return f"sends a request ({t.strip()[:60]})"
    return ""


def _timeouts(rd: Reader, R: Raised, calls_sites: list[dict]) -> None:
    for s in calls_sites:
        if s.get("scenario") != "no_timeout":
            continue
        f, n = s.get("file") or "", int(s.get("line") or 0)
        if not rd.changed(f, n, int(s.get("end_line") or n)) or s.get("aside"):
            continue
        fn = rd.at(f, n)
        R.add("timeout", f, n, fn, score=8, tier=0, about=str(s.get("call") or ""),
              ask=f"The call `{s.get('call')}` at {f}:{n} is new and has no time limit CodeCop can see. What bounds how long it can wait, and what happens when it does?",
              evidence=str(s.get("code") or "")[:200])
    # a client call on a changed line the calls kind does not name (an opener built elsewhere, a session made inline) with
    # no limit on its statement or near it
    from ..kinds.calls.extract import BROWSER_TREE
    for p in rd.src:
        if p.endswith((".tsx", ".jsx", ".vue", ".svelte")) or (p.endswith((".ts", ".js", ".mjs")) and BROWSER_TREE.search(p)):
            continue        # code that runs in a browser: the calls kind's own rule sets it aside
        ls = rd.lines(p)
        for n in rd.added(p):
            t = rd.text(p, n)
            m = OUTBOUND.search(t)
            if not m or COMMENT.match(t) or ("timeout", p, n) in R.at or re.match(r"\s*(import|from|use)\b", t) or DECLARES.match(t):
                continue
            near = "\n".join(ls[max(0, n - 7):n + 6])
            if re.search(r"timeout|deadline|AbortSignal|signal\s*:|WithTimeout|wait_for", near, re.I) or not re.search(r"\(", t[m.start():]):
                continue
            if CLIENT_CALL.match(m.group(0)) and CLIENT_WITH_LIMIT.search("\n".join(ls)):
                continue        # the file builds its client with a time limit: a call on it has one
            fn = rd.at(p, n)
            R.add("timeout", p, n, fn, score=7, tier=0, about=m.group(0)[:60],
                  ask=f"The call `{m.group(0).rstrip('(')}` at {p}:{n} is new and no time limit is set on it or near it. What bounds how long it can wait, and what happens when it does?",
                  evidence=t.strip()[:200])
    # per-call limits with no overall deadline: in a loop over attempts, or two or more sends in one function
    for p in rd.src:
        for fn in rd.fns(p):
            if fn.inline:
                continue
            body_lines = list(range(fn.start, fn.end + 1))
            if not any(rd.changed(p, x) for x in body_lines):
                continue
            ftext = rd.fn_text(fn)
            if DEADLINE.search(ftext):
                continue
            limited = []
            for x in body_lines:
                t = rd.text(p, x)
                if COMMENT.match(t) or not HASLIMIT.search(t):
                    continue
                stmt = " ".join(rd.lines(p)[max(0, x - 3):x + 2])
                if OUTBOUND.search(stmt) or SEND.search(stmt):
                    limited.append(x)
            # a send through a helper whose own call carries the limit (each call of it gets the full limit again)
            for call in fn.calls:
                if call[0] != "c" or call[1] in SMALL_NAMES or call[3] in limited:
                    continue
                for t1 in rd.resolve(fn, call):
                    if not DEADLINE.search(rd.fn_text(t1)) and any(HASLIMIT.search(t) and (OUTBOUND.search(t) or SEND.search(t) or HASLIMIT.search(t))
                                                                   for t in rd.body(t1) if not COMMENT.match(t)):
                        limited.append(call[3])
                        break
            limited = sorted(set(limited))
            if not limited or not any(rd.changed(p, x) for x in limited + [fn.start]):
                continue
            x = limited[0]
            lp = rd.loop_at(p, x, "", fn)
            # only what the change adds: a new retry loop around a send, or sends the function did not make before. Changed
            # code that follows the pattern of the function's unchanged sends (no overall deadline there either: a new
            # branch beside the others, an edited argument) is not asked.
            new_loop = bool(lp) and rd.changed(p, lp) and not rd.moved(p, lp) and _new_lines(rd, p, [lp], LOOPL)
            before = [y for y in limited if not rd.changed(p, y) or rd.moved(p, y) or not _added_call(rd, p, y)]
            if lp and not new_loop and any(rd.loop_at(p, y, "", fn) == lp for y in before):
                continue        # the loop already sent with a per-pass limit
            if not lp and len(before) >= 2:
                continue        # the function already made several limited sends with no overall deadline
            if lp:
                R.add("timeout", p, x, fn, score=6, tier=0, about=f"total@{lp}",
                      ask=(f"The call at {p}:{x} has a time limit and sits in the loop at line {lp}, with no overall deadline in `{fn.name}`. "
                           "Each pass gets the full limit: what bounds the total over all passes?"),
                      evidence=rd.text(p, x).strip()[:200])
            elif len(limited) >= 2:
                R.add("timeout", p, x, fn, score=6, tier=0, about="total",
                      ask=(f"`{fn.name}` makes {len(limited)} calls with their own time limits (lines {', '.join(map(str, limited[:4]))}) and no "
                           "overall deadline. What bounds the time of the whole operation?"),
                      evidence=rd.text(p, x).strip()[:200])


def _long_runs(rd: Reader, R: Raised, st: dict) -> None:
    """Long run (lostrun.py): a unit under a whole-unit time limit the change adds or edits, reaching a loop that grows."""
    if not st.get("long_run", True):
        return
    from . import lostrun
    lostrun.raise_(rd, R, held=bool(st.get("long_run_held", True)))


def _retention(rd: Reader, R: Raised, st: dict) -> None:
    """State kept (retention.py): a collection a changed path adds to per request, removed only by age or never."""
    from . import retention
    if retention.enabled(st):
        retention.raise_(rd, R)


def _key_life(rd: Reader, R: Raised, st: dict) -> None:
    """Key lifetimes (keylife.py): cache keys the change writes, where each one's expiry is set and renewed."""
    from . import keylife
    if st.get("key_life", False):
        keylife.raise_(rd, R)


def _added_call(rd: Reader, path: str, line: int) -> bool:
    """Whether the call on a changed line is one the change adds (its call appears more often in the file than in the base),
    not an edit of a call that was there (an argument changed)."""
    t = rd.text(path, line)
    m = OUTBOUND.search(t) or re.search(r"[\w.]*\w\s*\(", re.sub(r"^\s*(?:return\s+)?(?:await\s+)?|\b(?:async\s+with|await)\s+", " ", t))
    if not m:
        return True
    name = m.group(0).split("(")[0].strip().split(".")[-1]
    return not name or _new_lines(rd, path, [line], re.compile(r"\b" + re.escape(name) + r"\s*\("))


def _new_lines(rd: Reader, path: str, lines: list[int], pat: re.Pattern) -> bool:
    """Whether the change adds lines of this kind to the file: more lines matching `pat` now than in the base (a new
    file: any). An edited line of a kind the file already had as often is not new."""
    if not lines:
        return False
    key = ("count", path, pat.pattern)
    if key not in rd.memo:
        f = rd.by_path.get(path) or {"path": path}
        base = CH.base_text(rd.root, rd.ch, f) if f.get("status") != "added" else None
        count = lambda ls: sum(1 for t in ls if not COMMENT.match(t) and pat.search(t))  # noqa: E731
        rd.memo[key] = (count(rd.lines(path)), count(base.splitlines()) if base is not None else 0)
    now, before = rd.memo[key]
    return now > before


FLAVOR = {"python": "python", "python-regex": "python", "node": "js", "java": "java", "go": "go", "rust": "rust", "rust-fancy": "rust"}


def slow_shape(pattern: str, engine: str, flags: str = "", api: str = "search") -> str:
    """The slow shape kinds/regex/syntax finds in the pattern ('' when none, or the pattern does not parse)."""
    try:
        from ..kinds.regex import syntax
        parsed = syntax.parse(pattern, FLAVOR.get(engine, "python"), flags or "")
        issues = syntax.analyse(parsed, api or "search")
    except Exception:       # noqa: BLE001 -- a pattern the parser does not read: no shape said
        return ""
    return issues[0].code.replace("_", " ") if issues else ""


def shape_rank(pattern: str, engine: str, flags: str = "", api: str = "search") -> tuple[int, str]:
    """How likely the pattern's shape is to be slow on a near miss, for ordering only: (3, the shape CodeCop's analysis
    names), (2, a repeat inside a repeat, or alternatives under a repeat), (1, two repeated groups in one pattern), (0, "")."""
    shape = slow_shape(pattern, engine, flags, api)
    if shape:
        return 3, shape
    try:
        from ..kinds.regex import syntax
        parsed = syntax.parse(pattern, FLAVOR.get(engine, "python"), flags or "")
    except Exception:       # noqa: BLE001
        return 0, ""
    reps = [n for n in parsed.walk() if n.kind == "rep" and n.hi is None and n.item is not None]
    for r in reps:
        inner = list(syntax.walk(r.item))
        if any(x.kind == "rep" and x.hi is None for x in inner):
            return 2, "repeat inside a repeat"
        if any(x.kind == "alt" for x in inner):
            return 2, "repeat over alternatives"
    wide = [r for r in reps if r.item.kind != "char"]
    return (1, "pattern with two repeated groups") if len(wide) >= 2 else (0, "")


PATTERNS_PER_FILE = 3
PATTERNS_TIMED = 4      # patterns of one change CodeCop times while raising (the ones whose shape ranks)


def _patterns(rd: Reader, R: Raised, *, timing: bool = True) -> None:
    from ..discover import LANG_BY_EXT
    by_lang: dict[str, list[str]] = {}
    for p in rd.src:
        by_lang.setdefault(LANG_BY_EXT.get(os.path.splitext(p)[1]) or "", []).append(p)
    try:
        from ..kinds.regex import extract
        sites = extract.sites(rd.root, by_lang)
    except Exception as e:      # noqa: BLE001
        rd.notes["patterns"] = f"not read ({type(e).__name__})"
        return
    per_file: dict[str, list] = {}
    seen: set = set()
    for s in sorted(sites, key=lambda x: (x.get("file") or "", int(x.get("line") or 0))):
        pat = s.get("pattern")
        if pat is None:
            continue
        f = s.get("def_file") or s.get("file") or ""
        first, last = int(s.get("def_line") or s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0)
        if not (rd.changed(f, first, max(first, last)) or rd.changed(s.get("file") or "", int(s.get("line") or 0), last)):
            continue
        if (f, pat) in seen:
            continue
        seen.add((f, pat))
        rank, shape = shape_rank(pat, s.get("engine") or "python", s.get("flags") or "", s.get("api") or "search")
        per_file.setdefault(f, []).append((rank, shape, first, s))
    timed = 0
    for f, rows in per_file.items():
        # at most three a file, the shapes most likely to be slow first (then by line)
        for rank, shape, first, s in sorted(rows, key=lambda r: (-r[0], r[2]))[:PATTERNS_PER_FILE]:
            pat = s["pattern"]
            info = {"text": pat[:2000], "flags": s.get("flags") or "", "engine": s.get("engine") or "", "mode": s.get("mode") or "search"}
            tm = None
            if timing and rank and timed < PATTERNS_TIMED:
                timed += 1
                try:
                    tm = time_pattern(info, near_miss_families(info, s.get("api") or ""))
                except Exception:       # noqa: BLE001 -- not timed: the question stands without CodeCop's figure
                    tm = None
            slow = bool(tm and tm.get("slow"))
            analysed = rank == 3
            fn = rd.at(f, first)
            ask = (f"The pattern at {f}:{first} is new or changed (`{pat[:80]}`). Name one text it must match and one near miss it must not match, "
                   "and run both. Then make the near miss long by repeating one part of it, and time it at two lengths: a pattern that "
                   "rescans is slow only on a long near miss.")
            if slow:
                ask += f" CodeCop timed it {tm['words']}."
            elif shape:
                ask += f" It has a {shape}."
            kept = (f"CodeCop timed it {tm['words']}" if slow else f"CodeCop's regex analysis found a {shape}" if analysed else "")
            R.add("pattern", f, first, fn, score=8 if slow else 7 if analysed else 6 if rank else 5, tier=2, about=pat[:200], ask=ask,
                  evidence=f"{s.get('api') or ''} {pat[:200]}",
                  pattern={**info, **({"shape": shape} if shape else {}), "runnable": s.get("engine") in ("python", "node"),
                           **({"slow": True} if slow else {})},
                  # backed by CodeCop's own analysis or timing: kept by rule, the picker may sharpen and order it, never drop it
                  **({"kept": kept[:300]} if kept else {}))


def candidates(root: Path, ch: dict, found: dict, st: dict, tracked: list[str] | None = None) -> dict:
    """{candidates: [candidate], notes: {...}} for the change, best score first. `found`: items.discover's result (the
    changed files read, the inventory and the rows already listed)."""
    t0 = time.monotonic()
    rows = found.get("files") or []
    src = [r["path"] for r in rows if r.get("class") in ("source", "ui")]
    ctx = found.get("ctx") or {}
    rd = Reader(root, ch, src, list(ctx.get("resolved") or []), tracked, int(st.get("check_importers_max", 300)))
    R = Raised(rd)
    notes = dict(rd.notes)
    if not rd.src:
        return {"candidates": [], "notes": {**notes, "seconds": round(time.monotonic() - t0, 1)}}
    # the calls kind's sites on the changed files (no_timeout, calls_in_loop, blocking_in_async)
    from ..discover import LANG_BY_EXT
    by_lang: dict[str, list[str]] = {}
    for p in rd.src:
        by_lang.setdefault(LANG_BY_EXT.get(os.path.splitext(p)[1]) or "", []).append(p)
    try:
        from ..kinds.calls import extract as calls_extract
        calls_sites = calls_extract.sites(rd.root, by_lang)
    except Exception as e:      # noqa: BLE001
        calls_sites = []
        notes["calls"] = f"not read ({type(e).__name__})"
    inv = ctx.get("inventory") or {}
    query_at = {(s.get("file") or "", int(s.get("line") or 0)): " ".join(str(s.get("statement") or "a statement").split())
                for s in inv.get("call_sites") or [] if not s.get("is_test")}
    loop_rows: dict[str, set] = {}
    for it in found.get("items") or []:
        if it.get("kind") == "loop":
            loop_rows.setdefault(it["file"], set()).add(int(it.get("line") or 0))
    for step, fn in (("event_loop_python", lambda: _event_loop_python(rd, R, calls_sites)), ("event_loop", lambda: _event_loop_graph(rd, R)),
                     ("event_loop_lines", lambda: _event_loop_lines(rd, R)), ("event_loop_reverse", lambda: _event_loop_reverse(rd, R)),
                     ("event_loop_through", lambda: _event_loop_through(rd, R) if st.get("event_loop_through", False) else None),
                     ("per_item", lambda: _per_item(rd, R, calls_sites, query_at, loop_rows)),
                     ("timeout", lambda: _timeouts(rd, R, calls_sites)), ("pattern", lambda: _patterns(rd, R, timing=st.get("time_patterns", True))),
                     ("long_run", lambda: _long_runs(rd, R, st)), ("retention", lambda: _retention(rd, R, st)),
                     ("key_life", lambda: _key_life(rd, R, st))):
        try:
            fn()
        except Exception as e:      # noqa: BLE001 -- one rule's trouble is a note, never the list's
            notes[step] = f"stopped ({type(e).__name__}: {str(e)[:120]})"
    from .items import is_test
    out = [c for c in R.out if not is_test(c["file"])]
    out.sort(key=lambda c: (-c["score"], c["tier"], c["file"], c["line"]))
    for i, c in enumerate(out, 1):
        c["rank"] = i
    notes.update(seconds=round(time.monotonic() - t0, 1), raised={k: sum(1 for c in out if c["check"] == k) for k in CHECKS})
    return {"candidates": out, "notes": notes}


def pick_mechanical(cands: list[dict], most: int, min_score: int = 5) -> list[dict]:
    """The fallback picker: by score, at most two of a kind first, then by score to `most`; nothing under `min_score`, and
    nothing raised for the question pick only (`pick_only`: a reader whose candidates alone were mostly noise)."""
    ok = [c for c in cands if c["score"] >= min_score and not c.get("pick_only")]
    picked: list[dict] = []
    per: dict[str, int] = {}
    for c in ok:
        if len(picked) < most and per.get(c["check"], 0) < 2:
            picked.append(c)
            per[c["check"]] = per.get(c["check"], 0) + 1
    for c in ok:
        if len(picked) < most and c not in picked:
            picked.append(c)
    return sorted(picked, key=lambda c: c["rank"])


def fingerprint(cands: list[dict]) -> str:
    """The cache key of a candidate list: what the picker sees (ids, fingerprints, words)."""
    return sha(json.dumps([[c["id"], c["fingerprint"], c["ask"], c["score"]] for c in cands], sort_keys=True))[:24]


# ---- the answer form (rules.py holds the forms and the checks; here: the checkout's files) ----------------------------

CITE, SCRIPT, CITE_EXAMPLE, cites = rules.CITE, rules.SCRIPT, rules.CITE_EXAMPLE, rules.cites


def in_repo(root: Path | None, path: str) -> bool:
    """Whether a cited path is a file of the repository: relative to its root, absolute inside it, or with leading folders
    the repository does not have (an agent's `repo-name/src/a.py`). No root known: taken as given."""
    if root is None:
        return True
    root = Path(root).resolve()
    p = Path(path).expanduser()
    if p.is_absolute():
        try:
            return p.resolve().is_relative_to(root) and p.is_file()
        except OSError:
            return False
    parts = [x for x in p.parts if x not in (".", "")]
    if any((root.joinpath(*parts[i:])).is_file() for i in range(len(parts)) if ".." not in parts[i:]):
        return True
    # the agent left out leading folders (`db/x.py` for `pkg/db/x.py`, or the file name alone): one tracked file ends with it
    tail = "/" + "/".join(parts)
    if ".." in parts or not parts:
        return False
    return sum(1 for f in CH.git(root, "ls-files", "-z", ok=True).split("\0") if ("/" + f).endswith(tail)) == 1


def cite_problem(field: str, value: str, ran: str, root: Path | None = None) -> str:
    """rules.cite_problem, with a cited path checked to be a file of the checkout at `root` (None: taken as given)."""
    return rules.cite_problem(field, value, ran, (lambda p: in_repo(root, p)) if root is not None else None)


def form_words(check: str) -> str:
    return "; ".join(f"{k}: {v}" for k, v in FORMS[check].items())


def answer_of(check: str, answer, root: Path | None = None, enters: str = "") -> dict:
    """rules.answer_of, with a file:line of the code checked to be one of the checkout's files. Raises ValueError."""
    return rules.answer_of(check, answer, (lambda p: in_repo(root, p)) if root is not None else None, enters)


# ---- filters: raised only by the read-only pass (refine.py), never by a rule ----------------------------------------------

# a filter word as a whole word or a part of a name: `filter`, `finding_filter`, `findingFilter`, `sort_by`, `pageSize`
_FW = r"filters?|filter_?by|search|sort(?:_?by)?|order_?by|page_?size|per_?page|limit|offset|cursor|where|query_?params|search_?params|criteria|scope"
FILTER_WORDS = re.compile(rf"(?i:(?<![a-z0-9])(?:{_FW})(?![a-z0-9]))|(?<=[a-z0-9])(?:Filters?|FilterBy|Search|SortBy|Sort|OrderBy|PageSize|PerPage|"
                          r"Limit|Offset|Cursor|QueryParams|SearchParams|Criteria)(?![A-Za-z0-9])")
FILTER_SITE = re.compile(r"\b(list|find_?all|find_?many|get_?all|select|query|fetch|axios|request|router|route|handler|controller|"
                         r"endpoint|params|export|report|count)\b|@(get|post)\b", re.I)
FILTER_KEY = re.compile(r"(?:params|query|filters?|args|search_?params|options|criteria|request\.GET|req\.query)(?:\.get\(|\[|\.)\s*['\"]?([A-Za-z_]\w{1,40})", re.I)
FILTER_GATE_LINES = 3       # added lines that name a filter word, in files that are not tests
FILTERS_MAX = 3


FILTER_NOISE = frozenset("get items keys values pop update append clone push as_ref find length includes map set delete has add entries "
                         "join iter len size is_empty is_some is_none unwrap to_string trim filter for_each foreach then catch sort slice "
                         "concat split replace some every reduce flat_map collect into copy extend insert remove contains".split())
# what a file's added lines do with filters, said to the pass in plain words
FILTER_FRONT = re.compile(r"\.(tsx|jsx|svelte|vue|ts|js|mjs|dart)$")
FILTER_SCREEN = re.compile(r"\.(tsx|jsx|svelte|vue|dart)$")
FILTER_REQUEST = re.compile(r"URLSearchParams|searchParams|\baxios\b|\bfetch\(|useQuery|queryKey|\bparams\s*[:=]|\.get\(\s*[`'\"]/|http\.\w+\(")
FILTER_TYPE = re.compile(r"\b(?:struct|class|interface|type)\s+\w*(?:Filters?|Query|Params|Search|Criteria|ListRequest|ListOptions)\w*\b")
FILTER_HANDLER = re.compile(r"@(?:get|post|router|app)\b|\.route\(|\bRouter\b|req\.query|request\.(?:GET|args|query_params)|\bQuery<|\bWHERE\b|\bLIMIT\b|"
                            r"\bORDER BY\b|\.where\(|push_bind|query_as|QueryBuilder|\.objects\.")


def _filter_role(path: str, lines: list[str]) -> str:
    has = lambda rx: any(rx.search(ln) for ln in lines)     # noqa: E731
    if FILTER_FRONT.search(path):
        return "request builder" if has(FILTER_REQUEST) else "query or filter type" if has(FILTER_TYPE) else "screen" if FILTER_SCREEN.search(path) else "filter values"
    return "list handler" if has(FILTER_HANDLER) else "query or filter type" if has(FILTER_TYPE) else "request builder" if has(FILTER_REQUEST) else "filter values"


FILTER_MAP_FILES = 40       # files of the map the pass is shown, the ones touching filters most first (the count is said)
FILTER_MAP_RANGES = 6       # line ranges shown per file
FILTER_MAP_NAMES = 12       # names shown per file


def _filter_names(ln: str) -> list[str]:
    return [m.group(1) for m in FILTER_KEY.finditer(ln) if m.group(1).lower() not in FILTER_NOISE]


FILTER_ROLES = ("list handler", "request builder", "query or filter type")
# the gate's filter type: a type named for narrowing a list (a `...Params` or `...Query` alone is too common to count)
FILTER_TYPE_GATE = re.compile(r"\b(?:struct|class|interface|type)\s+\w*(?:Filters?|Criteria|ListRequest|ListOptions|ListParams|SearchRequest|"
                              r"SearchParams|QueryParams|ListQuery)\b")
# not where a list is answered or asked for: tests, examples, benchmarks, scripts
FILTER_NOT_HERE = re.compile(r"(^|/)(examples?|benches|benchmarks?|bench|scripts?|tools|fixtures|testdata|mocks?)(/|$)|(^|/)tests?\.\w+$|_tests?\.\w+$", re.I)
FILTER_FILE_LINES = 2       # added lines naming a filter word in one file of such a role


def filter_gate(rd_lines: dict) -> dict:
    """The cheap text test before the filter pass: does the change touch a list handler, a query or filter type, or a
    request builder? `rd_lines`: {path: [added line text]} of the changed source files. On when the added lines name a
    filter word FILTER_GATE_LINES times, and at least FILTER_FILE_LINES of them sit in one file whose added lines read as
    a list handler, a request builder or a query or filter type (a screen or a word in a comment alone is not enough).
    {on, names: [filter-like keys seen], lines, files: the files of such a role}."""
    hits, names, files = 0, [], []
    for path, lines in rd_lines.items():
        mine = [ln for ln in lines if FILTER_WORDS.search(ln) and not COMMENT.match(ln)]
        hits += len(mine)
        for ln in mine:
            for n in _filter_names(ln):
                if n not in names:
                    names.append(n)
        role = _filter_role(path, lines)
        if role == "query or filter type" and not any(FILTER_TYPE_GATE.search(ln) for ln in lines):
            role = "filter values"
        if len(mine) >= FILTER_FILE_LINES and not FILTER_NOT_HERE.search(path) and role in FILTER_ROLES and (
                any(FILTER_SITE.search(ln) for ln in mine) or FILTER_SITE.search(path)):
            files.append(path)
    return {"on": hits >= FILTER_GATE_LINES and bool(files), "names": names[:30], "lines": hits, "gate_files": files[:20]}


def _added(root: Path, ch: dict) -> dict:
    """{path: [(line number, text) of each added line]} for the change's source files (tests, docs and data are left out)."""
    out: dict = {}
    for f in ch.get("files") or []:
        path = f.get("path") or ""
        if f.get("status") == "deleted" or re.search(r"(^|/)(tests?|__tests__|spec|fixtures|docs?)(/|$)|\.(md|json|ya?ml|lock|svg|snap)$|(_tests?|\.test|\.spec)\.|(^|/)\w+_tests/", path, re.I):
            continue
        try:
            text = (Path(root) / path).read_text(errors="replace").splitlines()
        except OSError:
            continue
        got = [(n, text[n - 1]) for a, b in f.get("lines") or [] for n in range(a, b + 1) if 0 < n <= len(text)] if f.get("lines") else (
            list(enumerate(text, 1)) if f.get("untracked") or f.get("status") == "added" else [])
        if got:
            out[path] = got[:4000]
    return out


def added_lines(root: Path, ch: dict, st: dict) -> dict:
    """{path: [text of each added line]} for the change's source files (tests, docs and data are left out)."""
    return {path: [t for _n, t in rows] for path, rows in _added(root, ch).items()}


def _ranges(nums: list[int], gap: int = 3) -> list[str]:
    out: list[list[int]] = []
    for n in sorted(set(nums)):
        if out and n - out[-1][1] <= gap:
            out[-1][1] = n
        else:
            out.append([n, n])
    return [str(a) if a == b else f"{a}-{b}" for a, b in out]


def filter_map(root: Path, ch: dict, st: dict) -> dict:
    """Where the change touches filters, grouped by file: what the filter pass is handed in place of the diff, so a
    change of any size is covered (the head of a long diff says nothing about the files after it). Text only, nothing
    run. {on, names, lines, files: [{path, added, hits, ranges: ["82-88", ...], names, role}], of}: `files` holds
    the files whose added lines name a filter word, the ones touching filters most first; `of` is how many there are."""
    added = _added(root, ch)
    gate = filter_gate({p: [t for _n, t in rows] for p, rows in added.items()})
    files = []
    for path, rows in added.items():
        nums, names = [], []
        for n, ln in rows:
            got = _filter_names(ln)
            if not got and not FILTER_WORDS.search(ln):
                continue
            nums.append(n)
            for name in got:
                if name not in names:
                    names.append(name)
        if not nums:
            continue
        files.append({"path": path, "added": len(rows), "hits": len(nums), "ranges": _ranges(nums), "names": names,
                      "role": _filter_role(path, [ln for _n, ln in rows])})
    files.sort(key=lambda f: (-(3 * len(f["names"]) + f["hits"]), f["path"]))
    return {**gate, "files": files[:FILTER_MAP_FILES], "of": len(files)}


def filter_map_text(fm: dict) -> str:
    """The map as the lines of a prompt: one file a line, its role, the added lines that name a filter, the names seen."""
    out = []
    for f in fm.get("files") or []:
        rs = f["ranges"]
        lines = ", ".join(rs[:FILTER_MAP_RANGES]) + (f" and {len(rs) - FILTER_MAP_RANGES} more places" if len(rs) > FILTER_MAP_RANGES else "")
        names = ", ".join(f"`{n}`" for n in f["names"][:FILTER_MAP_NAMES])
        out.append(f"- {f['path']} (+{f['added']} lines): {f['role']}; added lines that name a filter: {lines}" + (f"; names: {names}" if names else ""))
    more = int(fm.get("of") or 0) - len(out)
    if more > 0:
        out.append(f"- ... and {more} more files with fewer such lines")
    return "\n".join(out) or "(none found)"


def whole_sentences(text: str, most: int) -> str:
    """`text` cut to its whole sentences that fit in `most` characters: the leading ones, or, when those hold no
    question, with the last sentence that asks one (or that sentence alone). "" when nothing fits. A long question
    keeps its point this way; it is never cut mid-sentence."""
    t = " ".join(str(text or "").split())
    if len(t) <= most:
        return t
    parts = [x.strip() for x in re.findall(r".+?(?:[.?!](?=\s|$)|$)", t) if x.strip()]
    kept: list[str] = []
    for part in parts:
        if len(" ".join(kept + [part])) > most:
            break
        kept.append(part)
    if any("?" in x for x in kept):
        return " ".join(kept)
    last = next((x for x in reversed(parts) if x.endswith("?")), "")
    if not last or len(last) > most:
        return ""
    while kept and len(" ".join(kept + [last])) > most:     # make room for the question: the last leading sentences go
        kept.pop()
    return " ".join(kept + [last])


def filter_row(root: Path, ask: dict, source: str, filters: list | None = None) -> dict | None:
    """One ask of the filter pass as a question row, read strictly, or None: it must cite a line of a file of this
    repository, and its words must read as one question about a filter (refine.reworded_ok, ABOUT). Words longer than
    a question may be are cut to their whole sentences that fit (whole_sentences), then read as strictly."""
    from . import refine as RF
    if not isinstance(ask, dict):
        return None
    where = " ".join(str(ask.get("where") or "").split())
    got = rules.cites(where)
    raw = str(ask.get("ask") or "")
    text = whole_sentences(raw, RF.REWORDED_MAX) if raw.count("\n") <= 1 else ""
    name = " ".join(str(ask.get("filter") or "").split())[:80]
    if not got or not RF.reworded_ok(text) or not about_kind("filter", text) or not name or not RF.reworded_ok(name):
        return None
    path, lines = got[0]
    line = int(re.split(r"[-,]", lines)[0])
    try:
        body = (Path(root) / path).read_text(errors="replace").splitlines()
    except OSError:
        return None
    if ".." in Path(path).parts or Path(path).is_absolute() or not 0 < line <= len(body):
        return None
    why = str(ask.get("why") or "")
    why = whole_sentences(why, 300) if why.count("\n") <= 1 else ""
    why = why if RF.reworded_ok(why) else ""
    enters = next((" ".join(str(f.get("enters") or "").split())[:200] for f in filters or [] if isinstance(f, dict) and str(f.get("name") or "") == str(ask.get("filter") or "")
                   and rules.cites(str(f.get("enters") or ""))), "")
    return {"id": check_id("filter", path, name), "check": "filter", "file": path, "line": line, "where": f"{path}:{line}", "symbol": name,
            "ask": text, "rule_ask": text, "why": WHY["filter"], "cost": COST["filter"], "evidence": "", "score": 8 if ask.get("sure") == "high" else 6,
            "tier": 1, "fingerprint": sha("check", "filter", path, name)[:16], "slot": sha("check-slot", "filter", path, name)[:16],
            "source": source, **({"sharp_why": why} if why else {}), **({"enters": enters} if enters else {}), "no_flag": True}


# ---- running a pattern on the two texts (no code of the repository runs) ------------------------------------------------

RUN_PATTERN = r"""
import json, re, sys
d = json.loads(sys.stdin.read())
fl = 0
for c in d["flags"]:
    fl |= {"i": re.I, "m": re.M, "s": re.S, "x": re.X, "a": re.A}.get(c, 0)
p = re.compile(d["pattern"], fl)
def hit(t):
    if d["mode"] == "match":
        return p.match(t) is not None
    if d["mode"] == "full":
        return p.fullmatch(t) is not None
    return p.search(t) is not None
print(json.dumps({"must_match": hit(d["must_match"]), "near_miss": hit(d["near_miss"])}))
"""


def js_to_python(pattern: str, flags: str) -> tuple[str, str] | None:
    """A JS pattern in Python's `re` when the subset is the same (ASCII classes, no named back-references, no Unicode
    properties); None otherwise."""
    if re.search(r"\\[pPk]\{|\\k<|\(\?<(?![=!])\w+>.*\\k|\\u\{|\\c[A-Za-z]", pattern) or "v" in flags:
        return None
    py = re.sub(r"\(\?<(?![=!])(\w+)>", r"(?P<\1>", pattern)
    py = re.sub(r"\\u([0-9a-fA-F]{4})", r"\\u\1", py)
    out = "".join(c for c in flags if c in "ims") + ("" if "u" in flags else "a")
    return py, out


def rerun_pattern(info: dict, must_match: str, near_miss: str, timeout_s: float = 3.0) -> dict | None:
    """CodeCop runs the pattern (as the tree has it) on the agent's two texts with Python's `re`: for a Python `re` pattern,
    and a JS pattern in the shared subset. {ok, must_match, near_miss, words} or None when it cannot be run safely here."""
    engine = info.get("engine") or ""
    pat, flags = info.get("text") or "", "".join(c for c in (info.get("flags") or "") if c.isalpha())
    if engine == "python":
        flags = "".join(c.lower() for c in flags if c.lower() in "imsxa")
    elif engine == "node":
        got = js_to_python(pat, flags)
        if got is None:
            return None
        pat, flags = got
    else:
        return None
    mode = info.get("mode") if info.get("mode") in ("match", "full") else "search"
    payload = json.dumps({"pattern": pat, "flags": flags, "mode": mode, "must_match": str(must_match)[:20000], "near_miss": str(near_miss)[:20000]})
    try:
        p = subprocess.run([sys.executable, "-I", "-c", RUN_PATTERN], input=payload, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "must_match": None, "near_miss": None, "words": f"the pattern did not finish within {timeout_s:g} s on these texts"}
    if p.returncode != 0:
        return None         # the pattern does not compile in this engine: left as the agent's word
    try:
        got = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    ok = got["must_match"] is True and got["near_miss"] is False
    words = ("the pattern matches the text it must match and not the near miss" if ok else
             "; ".join(x for x in ("it does not match the text it must match" if not got["must_match"] else "",
                                   "it also matches the near miss" if got["near_miss"] else "") if x))
    return {"ok": ok, **got, "words": words}


# ---- timing a pattern on near misses of growing length (the pattern's own engine; no code of the repository runs) --------

TIME_SIZES = (1024, 4096, 16384)    # characters of the near miss at each step
TIME_ST = {"runs": 2, "budget_ms": 500, "timeout_s": 4}
SLOW_SLOPE = 1.6                    # time grows about as the square of the length, or faster
SLOW_MS = 10.0                      # ... and reaches this many milliseconds (or does not finish)
MAX_FAMILIES = 8


def _show(text: str, n: int = 24) -> str:
    t = str(text).encode("unicode_escape").decode()
    return "`" + (t if len(t) <= n else t[:n] + "…") + "`"


def family_words(fam: dict) -> str:
    """"`token-` repeated, then `!`" for {prefix, pump, suffix}."""
    return ((f"{_show(fam['prefix'])}, then " if fam.get("prefix") else "") + f"{_show(fam['pump'])} repeated"
            + (f", then {_show(fam['suffix'])}" if fam.get("suffix") else ""))


def near_miss_families(info: dict, api: str = "") -> list[dict]:
    """Near misses of growing length CodeCop makes from the pattern itself: the families its analysis names for a slow
    shape, then, for each repeat with no upper bound, a text that repeat can take over and over (a short sample of its
    body, and any word of the pattern's own alternations that its body also matches), followed by a character that
    makes the match fail. [] when the pattern does not parse."""
    try:
        from ..kinds.regex import syntax
        parsed = syntax.parse(info.get("text") or "", FLAVOR.get(info.get("engine") or "python", "python"), info.get("flags") or "")
        issues = syntax.analyse(parsed, api or info.get("mode") or "search")
        facts = syntax.Facts(parsed)
    except Exception:       # noqa: BLE001
        return []
    out: list[dict] = []
    seen: set = set()

    def add(fam: dict) -> None:
        key = (fam.get("prefix") or "", fam["pump"], fam.get("suffix") or "")
        if fam["pump"] and key not in seen and len(out) < MAX_FAMILIES:
            seen.add(key)
            out.append({"prefix": key[0], "pump": key[1], "suffix": key[2]})
    for issue in issues:
        for fam in issue.families[:2]:
            add(fam)
    words = []          # the literal words of the pattern's alternations ("token", "cookie")
    for n in parsed.walk():
        if n.kind == "alt":
            for x in n.items:
                w = facts.sample(x)
                if 2 <= len(w) <= 24 and w.isalnum() and w not in words:
                    words.append(w)
    text = parsed.pattern
    low = "i" in str(info.get("flags") or "").lower() or bool(re.match(r"\(\?[a-z]*i", text))

    def before(node, target) -> str | None:
        """A short text the pattern takes before it reaches `target` (None: target is not under node)."""
        if node is target:
            return ""
        if node.kind == "seq":
            for i, x in enumerate(node.items):
                got = before(x, target)
                if got is not None:
                    return "".join(facts.sample(y) for y in node.items[:i]) + got
            return None
        for x in ([node.item] if node.item is not None else []) + list(node.items):
            got = before(x, target)
            if got is not None:
                return got
        return None
    reps = [n for n in parsed.walk() if n.kind == "rep" and n.hi is None and n.item is not None]
    plans = []
    for n in reps:
        body = facts.sample(n.item)
        if not body:
            continue
        pre = (before(parsed.root, n) or "")[:40]
        a, b = n.item.span
        try:
            rx = re.compile(text[a:b], re.I if low else 0)
        except re.error:
            rx = None
        worded = []
        if rx is not None:
            for w in words[:8]:
                w = w.lower() if low else w
                for cand in (w + body[-1], body[0] + w, w):
                    if rx.fullmatch(cand):
                        worded.append(cand)
                        break
        plans.append((pre, worded[:2], body))
    for pre, worded, _body in plans:        # a word of the pattern the repeat can take: the near miss most likely to rescan
        for pump in worded[:1]:
            add({"prefix": pre, "pump": pump, "suffix": "!"})
    for pre, _worded, body in plans:
        add({"prefix": pre, "pump": body, "suffix": "!"})
    return out


def time_pattern(info: dict, families: list[dict], sizes: tuple = TIME_SIZES) -> dict | None:
    """The pattern on each family at growing lengths, on the pattern's own engine in a child process with a hard time
    limit (kinds/regex/harness: only the pattern and these strings run). {slow: bool, worst: {family, points, order,
    slope, stopped}, tried, words} or None with no family; {unavailable: why} when the engine is not on this machine."""
    if not families:
        return None
    from ..kinds.regex import harness, measure as M
    engine = info.get("engine") or "python"
    eng = harness.Engines({})
    try:
        ok, why = eng.available(engine) if engine in harness.ENGINES else (False, f"no harness for {engine}")
    except Exception as e:      # noqa: BLE001
        ok, why = False, type(e).__name__
    if not ok:
        return {"unavailable": str(why)[:160]}
    st = M.settings_of(TIME_ST)
    mode = info.get("mode") if info.get("mode") in ("match", "full") else "search"
    rows = []
    for fam in families[:MAX_FAMILIES]:
        unit, fixed = max(1, len(fam["pump"])), len(fam.get("prefix") or "") + len(fam.get("suffix") or "")
        ns = sorted({max(1, (L - fixed) // unit) for L in sizes})
        inputs = [(fam.get("prefix") or "") + fam["pump"] * n + (fam.get("suffix") or "") for n in ns]
        try:
            got = M.time_inputs(eng, engine, info.get("text") or "", "".join(c for c in (info.get("flags") or "") if c.isalpha()), mode, inputs, st)
        except Exception:       # noqa: BLE001 -- this family is not timed
            continue
        if got.get("error") and not got["points"]:
            continue
        fit = M.fit(got["points"])
        unfinished = len(got["points"]) < len(inputs)
        top = max((p[1] or 0.0 for p in got["points"]), default=0.0)
        slow = unfinished or ((fit.get("slope") or 0) >= SLOW_SLOPE and top >= SLOW_MS)
        rows.append({"family": fam, "points": [[p[0], round(p[1], 3)] for p in got["points"] if p[1] is not None], "order": fit["order"],
                     "slope": fit.get("slope"), "unfinished": unfinished, "at": len(inputs[len(got["points"])]) if len(got["points"]) < len(inputs) else None,
                     "slow": slow, "top": top})
        if slow:
            break           # one near miss that is slow is the answer: no more are timed
    if not rows:
        return None
    worst = max(rows, key=lambda r: (r["slow"], r["unfinished"], r["slope"] or 0, r["top"]))
    pts = ", ".join(f"{float(f'{ms:.2g}'):g} ms at {n:,} characters" for n, ms in worst["points"][-3:])
    if worst["unfinished"]:
        tail = f"it did not finish within {TIME_ST['timeout_s']:g} s" + (f" at {worst['at']:,} characters" if worst["at"] else "")
        grows = (pts + "; " if pts else "") + tail
    elif worst["slow"]:
        grows = pts + ": the time grows faster than the length (" + worst["order"] + ")"
    else:
        grows = pts + ": the time grows in step with the length"
    words = f"on a near miss of growing length ({family_words(worst['family'])}): {grows}" + (f"; {len(rows)} near misses tried" if len(rows) > 1 else "")
    return {"slow": worst["slow"], "worst": {k: worst[k] for k in ("family", "points", "order", "slope", "unfinished")}, "tried": len(rows), "words": words}


# ---- CodeCop's own run of an answered question ---------------------------------------------------------------------------

STAYS = "It stays the agent's word."
# the kinds CodeCop cannot time itself today, said plainly (the row stays Claimed)
NOT_RUN = {
    "event_loop": "CodeCop did not time this itself: that means running this repository's code on a large input, which CodeCop "
                  "does not do for an event-loop question yet. " + STAYS,
    "filter": "CodeCop did not run this filter itself: that means running this repository's code against its data. It checked the "
              "answer's form (where the value is compared, the two counts). " + STAYS,
    "per_item": "CodeCop did not run this loop itself: that means running this repository's code with many items, which CodeCop "
                "does not do for this kind of question yet. " + STAYS,
    "case": "CodeCop did not run this case itself: that means running this repository's code on that input. It checked that the "
            "answer cites the code, and for fixed, that the code the question is about changed. " + STAYS,
}


def read_limit(root: Path, answer: dict) -> str:
    """What CodeCop reads at the line a Time limit answer cites as where the limit is set: a note beside the agent's
    answer, never proof (the line may bound another call)."""
    refs = rules.cites(str(answer.get("where_set") or ""))
    if not refs:
        return "CodeCop did not check this: the answer names no line where a time limit is set. " + STAYS
    path, lines = refs[0]
    try:
        first = int(re.split(r"[-,]", lines)[0])
        last = int(re.split(r"[-,]", lines)[1]) if re.search(r"-", lines.split(",")[0]) else first
        text = (Path(root) / path).read_text(errors="replace").splitlines()
    except (OSError, ValueError, IndexError):
        return f"CodeCop could not read {path}:{lines} to check the limit. " + STAYS
    span = text[max(first - 2, 0):min(max(last, first) + 1, len(text))]
    hit = next((ln.strip() for ln in span if HASLIMIT.search(ln) or DEADLINE.search(ln) or re.search(r"time.?out|time.?limit", ln, re.I)), "")
    if hit:
        return f"CodeCop read {path}:{lines}: a time limit is named there ({_show(hit, 80)}). CodeCop did not run it against a slow server. " + STAYS
    return f"CodeCop read {path}:{lines}: no time limit is named on those lines. " + STAYS


def own_run(root: Path | None, it: dict, got: dict) -> dict:
    """What CodeCop's own run says about an answered question: {outcome: "holds" | "does_not_hold" | None, result,
    rerun}. outcome None: CodeCop could not run it (the row stays Claimed) and `result` says why in plain words, with
    what CodeCop read where it read something. A Pattern is run on the pattern's own engine: the agent's two texts
    (when they read as test strings), and near misses of growing length CodeCop makes from the pattern, timed."""
    check = it.get("check") or ""
    if check == "timeout":
        return {"outcome": None, "result": read_limit(root, got) if root is not None else "", "rerun": None}
    if check != "pattern":
        return {"outcome": None, "result": NOT_RUN.get(check, ""), "rerun": None}
    pat = (it.get("detail") or {}).get("pattern") or {}
    if it.get("gone"):
        # the pattern this question was asked about is no longer in the code: running the old text would judge code that
        # is gone (an agent that fixed the pattern would be told the problem is still there)
        return {"outcome": None, "result": "CodeCop did not run this again: the pattern it asked about is no longer in the code (the code "
                                           "changed). When the new pattern is asked about, CodeCop times that one. " + STAYS, "rerun": None}
    if not pat.get("text"):
        return {"outcome": None, "result": "CodeCop did not run this again: the pattern's text was not read from the code. " + STAYS, "rerun": None}
    mm, nm = got.get("must_match"), got.get("near_miss")
    rr, why = None, ""
    if not about_kind("pattern", it.get("what") or ""):
        why = ("CodeCop did not run your two texts: the question is no longer the pattern's own (a text it must match and a near "
               "miss), so that run would not answer it.")
    elif not (test_string(mm) and test_string(nm)):
        why = ("CodeCop did not run your two texts: must_match and near_miss must be the exact texts (one line each, at most "
               f"{TEST_STRING_MAX} characters, no description such as \"e.g.\" or \"repeated\").")
    else:
        rr = rerun_pattern(pat, str(mm), str(nm))
        if rr is None:
            why = "CodeCop did not run your two texts: this pattern's engine is not run on this machine."
    # the agent's own long near miss first (its near miss with the part it names repeated), then CodeCop's own
    mine, rp = [], str(got.get("repeat") or "")
    if rp and rp in str(nm or "") and test_string(nm):
        i = str(nm).index(rp)
        mine = [{"prefix": str(nm)[:i], "pump": rp, "suffix": str(nm)[i + len(rp):]}]
    fams = mine + [f for f in near_miss_families(pat) if f not in mine]
    tm = time_pattern(pat, fams)
    theirs = rules.timings_of(got.get("timings")) if len(rules.TIMING.findall(str(got.get("timings") or ""))) == 2 else []
    if tm is not None and tm.get("unavailable"):
        timed = f"CodeCop did not time it: {pat.get('engine') or 'its engine'} is not on this machine ({tm['unavailable']})."
        tm = None
    else:
        timed = f"CodeCop timed it {tm['words']}." if tm else "CodeCop did not time it: the pattern has no repeat to grow a near miss from."
    if theirs:
        timed += f" The answer's timings: {theirs[0][1]:g} ms at {theirs[0][0]:,} characters, {theirs[1][1]:g} ms at {theirs[1][0]:,}."
    texts = f"CodeCop ran it again on your two texts: {rr['words']}." if rr is not None else why
    rerun = {**({k: rr[k] for k in ("must_match", "near_miss")} if rr is not None else {}), **({"slow": bool(tm["slow"])} if tm else {})}
    if (rr is not None and not rr["ok"]) or (tm and tm["slow"]):
        bad = [texts] if rr is not None and not rr["ok"] else []
        bad += [timed] if tm and tm["slow"] else []
        return {"outcome": "does_not_hold", "result": " ".join(bad), "rerun": rerun}
    if rr is not None:
        return {"outcome": "holds", "result": f"{texts} {timed}", "rerun": rerun}
    return {"outcome": None, "result": f"{texts} {timed} " + STAYS, "rerun": rerun or None}


# ---- query figures: what the agent measured for a new or edited query ---------------------------------------------------

FIGURES = rules.LIMIT_FORM
DATA = rules.FIGURES_DATA
FIGURES_STATE = rules.FIGURES_STATE
FAR_BELOW = 10          # rows tested at least this many times under a stated table size are flagged
figures_of = rules.figures_of
figures_words = rules.figures_words


def _short(t: str) -> str:
    return str(t).split(".")[-1].strip('"`').lower()


def figures_cross(fig: dict, sandbox: dict | None, stated: dict | None) -> dict:
    """{codecop: words, flags: [words]} beside the agent's figures: CodeCop's own sandbox measurement of the row (rows read,
    table rows, returned) and the two flags: a plan that disagrees with what the sandbox read, rows tested far below the
    stated table sizes ([sizes], `codecop learn sizes`, the hosted setting database.table_sizes)."""
    out: dict = {"flags": []}
    if fig.get("sizes"):        # the limit form: the largest size's rows and plan are what the sandbox is compared with
        big = fig["sizes"][-1]
        fig = {"rows_tested": big.get("rows") or {}, "plan": big.get("plan") or ""}
    b = sandbox or {}
    if b.get("rows_read") is not None:
        out["codecop"] = (f"read {int(b['rows_read']):,} of {int(b.get('table_rows') or 0):,} generated rows" if b.get("table_rows")
                          else f"read {int(b['rows_read']):,} rows") + (f", returned {int(b['rows_returned']):,}" if b.get("rows_returned") is not None else "")
        plan = str(fig.get("plan") or "").lower()
        if b.get("table_rows") and not plan.startswith("not obtained"):
            share = int(b["rows_read"]) / max(int(b["table_rows"]), 1)
            says_index = bool(re.search(r"index|seek|lookup|primary key|pk\b", plan))
            says_full = bool(re.search(r"seq(uential)? scan|full (table )?scan|table scan|all rows", plan))
            if says_index and not says_full and share >= 0.5:
                out["flags"].append(f"the plan says an index, but the sandbox read {share:.0%} of the table's rows")
            elif says_full and share < 0.05:
                out["flags"].append(f"the plan says a full scan, but the sandbox read {share:.1%} of the table's rows")
    for t, n in (fig.get("rows_tested") or {}).items():
        real = (stated or {}).get(_short(t))
        rows = real[0] if isinstance(real, (tuple, list)) else real
        if isinstance(rows, int) and rows > 0 and n * FAR_BELOW <= rows:
            out["flags"].append(f"{t}: tested on {n:,} rows; the stated size is {rows:,}")
    return out
