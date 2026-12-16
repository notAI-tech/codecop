"""State kept: a collection a long-lived object (or a module) keeps in memory that a changed path adds to once per request,
message, session or stream, and that loses entries only by age, or never.

Raised (again.candidates) on Python code, read with `ast` (nothing of the repository runs):

  the collection   `self.x = {}` (dict(), set(), [], list(), defaultdict(...), OrderedDict(), Counter(), deque() with no
                   maxlen), or a module-level name assigned one of those
  an add           `self.x[key] = ...`, `.setdefault(key, ...)`, `.add(...)`, `.append(...)`, `.appendleft(...)`, in a
                   function the change touched, whose key or value comes from the function's arguments or a fresh id
                   (a parameter, `uuid4()`, a token), on a request path (the function is async, or an async function or a
                   handler reaches it within three calls up)
  removals         every `.pop`, `del x[...]`, `.discard`, `.remove`, `.popitem`, `.popleft`, `.clear`, or a rebuild of
                   the collection, in its class (or module). By age: the removing function compares a time (a cutoff,
                   `monotonic()`, a ttl, `last_access`). Any removal that is not by age (when a stream closes, a
                   request ends) or a cap on its size (`len(self.x) >`) means it is not asked.

One question a collection (kind `retention`): how many are added per second, and how long each is kept (read from the code
when the removal compares with a named lifetime). The two numbers are expected values (expect.py); with them CodeCop works
out how many it holds (rate x kept, rules.kept_closed) and, when a request path goes through all of it, times one pass
over a dict of that size it makes itself (CodeCop's own data, no code of the repository). Never removed reads as grows
without bound.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys

from . import rules

EMPTY_CALLS = {"dict", "set", "list", "defaultdict", "OrderedDict", "Counter", "deque"}
ADDS = {"add", "append", "appendleft", "setdefault", "insert"}
REMOVES = {"pop", "popitem", "discard", "remove", "popleft", "clear", "difference_update", "intersection_update"}
AGE = re.compile(r"(?i)\bmonotonic\(|\btime\.time\(|\bnow\(|\bnow\b|cutoff|expir|stale|\bage\b|max_age|"
                 r"last_(?:seen|used|access|touch|active)\w*|older|idle")
# what makes an entry per request: a key from an argument or a fresh id
FRESH = re.compile(r"uuid|token_hex|token_urlsafe|secrets\.|\bid\(|_seq\b|counter|next\(")
# collections that hold a fixed set, and functions that set up rather than serve
FIXED = re.compile(r"(?i)^_*(?:handlers?|routes?|plugins?|tools?|config\w*|settings|options|middlewares?|schemas?|providers?|factories|"
                   r"registry|registr\w*|commands|fields|columns|headers|rules|patterns|templates|loaders?|backends|types|kinds|defaults|"
                   r"env|params|args|kwargs|listeners|hooks|callbacks|subscribers_by_type|metrics|stats|errors|warnings|log\w*)$")
SETUP_FN = re.compile(r"(?i)^_*(?:register\w*|add_(?:route|tool|plugin|handler|listener|hook)\w*|on|configure\w*|setup\w*|init\w*|load\w*|"
                      r"__init__|__post_init__|install\w*|mount\w*|include\w*|build\w*|compile\w*|declare\w*)$")
MAX_ASKS = 5        # retention questions a change raises (the best first)
# collection names of bookkeeping that is keyed by a fixed set (an operation's name, an error kind)
BOOKKEEPING = re.compile(r"(?i)error|warn|throttl|rate_?limit_?log|last_log|logged|_log$|metric|stat|count(?:er)?s?$|timing|histogram")
# a key that names a kind of thing, not one request: a fixed set
KIND_KEY = re.compile(r"^(?:\w+_(?:name|type|kind)|op|ops|operation|name|kind|type|method|event|event_type|level|code|status|reason|category|provider|model|model_name|"
                      r"tool|tool_name|backend|engine|lang|language|locale|region|host|hostname|domain|tenant|cls|klass|key_type|action|"
                      r"message_type|msg_type|topic|queue|channel_type|route|path|endpoint|func|fn|handler)$")


def _empty(v) -> bool:
    if isinstance(v, (ast.Dict, ast.Set, ast.List)) and not getattr(v, "keys", getattr(v, "elts", [1])):
        return True
    if isinstance(v, ast.Call):
        f = v.func
        n = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        if n not in EMPTY_CALLS:
            return False
        if n == "deque" and any(k.arg == "maxlen" for k in v.keywords):
            return False
        if n in ("dict", "set", "list") and v.args:
            return False
        return True
    return False


def _target(node) -> tuple[str, str] | None:
    """('self', name) for `self.name`, ('', name) for a bare name."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
        return "self", node.attr
    if isinstance(node, ast.Name):
        return "", node.id
    return None


def _names(node) -> set:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}


class _File:
    """One Python file: its collections (per class, and at module level), with their adds, removals and full passes."""

    def __init__(self, path: str, text: str):
        self.path, self.text = path, text
        self.lines = text.splitlines()
        try:
            self.tree = ast.parse(text)
        except (SyntaxError, ValueError):
            self.tree = None
        self.colls: dict = {}       # (class or "", name) -> {line, adds: [], removes: [], passes: []}
        if self.tree is not None:
            self._read()

    def _scope_fns(self):
        """(class name or "", function node) for every function, methods under their class."""
        out = []
        for node in self.tree.body:
            if isinstance(node, ast.ClassDef):
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        out.append((node.name, sub))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        out.append(("", sub))
        return out

    def _read(self) -> None:
        mod_names = set()
        for node in self.tree.body:         # module-level collections
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                tg = node.targets if isinstance(node, ast.Assign) else [node.target]
                if node.value is not None and _empty(node.value):
                    for t in tg:
                        if isinstance(t, ast.Name):
                            self.colls[("", t.id)] = {"line": node.lineno, "adds": [], "removes": [], "passes": [], "cls": ""}
                            mod_names.add(t.id)
        fns = self._scope_fns()
        for cls, fn in fns:                 # class collections: `self.x = {}` in any method
            if not cls:
                continue
            for sub in ast.walk(fn):
                if isinstance(sub, (ast.Assign, ast.AnnAssign)) and sub.value is not None and _empty(sub.value):
                    for t in (sub.targets if isinstance(sub, ast.Assign) else [sub.target]):
                        got = _target(t)
                        if got and got[0] == "self":
                            self.colls.setdefault((cls, got[1]), {"line": sub.lineno, "adds": [], "removes": [], "passes": [], "cls": cls,
                                                                  "init": fn.name})
        for cls, fn in fns:
            params = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs} - {"self", "cls"}
            fresh_locals = {t.id for sub in ast.walk(fn) if isinstance(sub, ast.Assign) and FRESH.search(ast.unparse(sub.value))
                            for t in sub.targets if isinstance(t, ast.Name)}
            derived = set(params) | fresh_locals
            for sub in ast.walk(fn):        # locals made from the arguments (`key = self.key(binding)`)
                if isinstance(sub, ast.Assign) and _names(sub.value) & derived:
                    derived |= {t.id for t in sub.targets if isinstance(t, ast.Name)}
            for sub in ast.walk(fn):
                self._one(cls, fn, sub, derived, mod_names)

    def _coll(self, cls: str, node, mod_names: set):
        got = _target(node)
        if not got:
            return None
        if got[0] == "self":
            return self.colls.get((cls, got[1]))
        return self.colls.get(("", got[1])) if got[1] in mod_names else None

    def _one(self, cls: str, fn, sub, derived: set, mod_names: set) -> None:
        # adds: x[k] = v, x[k] += 1
        if isinstance(sub, (ast.Assign, ast.AugAssign)):
            for t in (sub.targets if isinstance(sub, ast.Assign) else [sub.target]):
                if isinstance(t, ast.Subscript):
                    c = self._coll(cls, t.value, mod_names)
                    if c is not None:
                        key = t.slice
                        c["adds"].append({"line": sub.lineno, "fn": fn, "per": bool(_names(key) & derived or FRESH.search(ast.unparse(key))),
                                          "key": ast.unparse(key)[:60]})
                else:
                    c = self._coll(cls, t, mod_names)
                    if c is not None and sub.lineno != c["line"] and fn.name != c.get("init"):
                        # the collection rebuilt (a filter that keeps the fresh ones, or emptied): a removal
                        c["removes"].append({"line": sub.lineno, "fn": fn})
        elif isinstance(sub, ast.Delete):
            for t in sub.targets:
                if isinstance(t, ast.Subscript):
                    c = self._coll(cls, t.value, mod_names)
                    if c is not None:
                        c["removes"].append({"line": sub.lineno, "fn": fn})
        if isinstance(sub, ast.Call):
            # a removal handed over to be called later (`task.add_done_callback(self._tasks.discard)`)
            for arg in list(sub.args) + [k.value for k in sub.keywords]:
                if isinstance(arg, ast.Attribute) and arg.attr in REMOVES:
                    c = self._coll(cls, arg.value, mod_names)
                    if c is not None:
                        c["removes"].append({"line": sub.lineno, "fn": fn})
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            c = self._coll(cls, sub.func.value, mod_names)
            if c is None:
                return
            m = sub.func.attr
            if m in ADDS:
                arg = sub.args[0] if sub.args else None
                per = arg is not None and bool(_names(arg) & derived or FRESH.search(ast.unparse(arg)))
                c["adds"].append({"line": sub.lineno, "fn": fn, "per": per, "key": ast.unparse(arg)[:60] if arg is not None else ""})
            elif m in REMOVES:
                c["removes"].append({"line": sub.lineno, "fn": fn})
        if isinstance(sub, (ast.For, ast.AsyncFor, ast.comprehension)):
            it = sub.iter
            while isinstance(it, ast.Call):
                if isinstance(it.func, ast.Name) and it.func.id in ("list", "tuple", "sorted", "reversed", "enumerate") and it.args:
                    it = it.args[0]
                elif isinstance(it.func, ast.Attribute) and it.func.attr in ("items", "values", "keys", "copy") and not it.args:
                    it = it.func.value
                else:
                    break
            c = self._coll(cls, it, mod_names)
            if c is not None:
                c["passes"].append({"line": getattr(sub, "lineno", None) or getattr(it, "lineno", 0), "fn": fn})

    def fn_text(self, fn) -> str:
        return "\n".join(self.lines[fn.lineno - 1:getattr(fn, "end_lineno", fn.lineno)])


def _by_age(f: _File, rm: dict, name: str, add_fns: set) -> str:
    """'age' when the removing function compares a time, 'cap' when it compares the collection's size, else 'done' (also
    a removal in the very function that adds: the entry leaves when its call ends)."""
    if rm["fn"].name in add_fns:
        return "done"
    text = f.fn_text(rm["fn"])
    if re.search(r"\blen\(\s*(?:self\.)?%s\s*\)\s*(?:>|>=|<|<=)|(?:>|>=)\s*len\(\s*(?:self\.)?%s\b" % (re.escape(name), re.escape(name)), text):
        return "cap"
    for ln in text.splitlines():
        if AGE.search(ln) and re.search(r"(?<![-=])[<>]=?(?!>)", ln) and not ln.strip().startswith("#"):
            return "age"
    return "done"


_NUM = re.compile(r"(?<![\w.])(\d[\d_]*(?:\.\d+)?)(?![\w.])")


def _lifetime(f: _File, rm_fns: list) -> tuple:
    """(seconds, file:line) of the lifetime an age removal compares with: a name in the removing function (a `ttl`, an
    attribute) whose assignment in the file holds one number (an env default, a literal, a timedelta), or a literal in
    the comparison itself. (None, '') when none reads."""
    for fn in rm_fns:
        text = f.fn_text(fn)
        for m in re.finditer(r"(?:self\.)?(\w*(?:ttl|TTL|timeout|TIMEOUT|max_age|MAX_AGE|expir\w*|EXPIR\w*|lifetime|LIFETIME|retention|RETENTION|idle\w*|IDLE\w*|age|AGE)\w*)", text):
            name = m.group(1)
            for i, ln in enumerate(f.lines, 1):
                if re.search(r"(?:self\.)?\b%s\b\s*(?::[^=]+)?=(?!=)" % re.escape(name), ln) and not ln.strip().startswith("#"):
                    span = " ".join(f.lines[i - 1:i + 3])
                    seg = span.split("=", 1)[1][:200]
                    td = re.search(r"timedelta\(\s*(days|hours|minutes|seconds)\s*=\s*(\d+(?:\.\d+)?)", seg)
                    if td:
                        return float(td.group(2)) * {"days": 86400, "hours": 3600, "minutes": 60, "seconds": 1}[td.group(1)], f"{f.path}:{i}"
                    nums = [float(x.replace("_", "")) for x in _NUM.findall(re.sub(r"\bmax\(\s*1\s*,|\bmin\(\s*1\s*,", "", seg))]
                    nums = [x for x in nums if x >= 2]
                    if nums:
                        n = max(nums)
                        if re.search(r"(?i)_ms\b|millis", name):
                            n /= 1000
                        return n, f"{f.path}:{i}"
        m = re.search(r"(?:<|>)\s*(?:now|time\.\w+\(\)|\w+)\s*-\s*(\d[\d_]*)", text)
        if m:
            return float(m.group(1).replace("_", "")), f"{f.path}:{fn.lineno}"
    return None, ""


# ---- raising ------------------------------------------------------------------------------------------------------------

def _on_request_path(rd, gfn) -> bool:
    """The function is async or a handler, or an async function or handler reaches it within three calls up."""
    seen, todo = set(), [(gfn, 0)]
    while todo:
        f, d = todo.pop()
        if f is None or f.id in seen:
            continue
        seen.add(f.id)
        top = rd.top(f) or f
        if rd.is_async(top) or rd.handler(top):
            return True
        if d < 3:
            todo += [(c, d + 1) for c in rd.callers(f)]
    return False


def _gfn(rd, path: str, node):
    """The call graph's function for an ast function node (by its first line)."""
    for g in rd.fns(path):
        if g.start <= node.lineno <= g.end and g.name == node.name:
            return g
    return rd.at(path, node.lineno)


def collections(rd, path: str) -> list[dict]:
    """The collections of one changed Python file that a changed path adds to per request and that lose entries only by
    age or never: [{name, cls, line, add, removed, kept_s, kept_at, pass, ...}]."""
    try:
        text = (rd.root / path).read_text(errors="replace")
    except OSError:
        return []
    f = _File(path, text)
    out = []
    for (cls, name), c in f.colls.items():
        if FIXED.match(name) or BOOKKEEPING.search(name) or name.isupper() and not cls or not c["adds"]:
            continue
        from .again import long_lived
        if not long_lived(rd, path, cls):
            continue        # an object made per call: what it holds goes with it
        adds = [a for a in c["adds"] if a["per"] and not SETUP_FN.match(a["fn"].name) and not KIND_KEY.match(a["key"].split(".")[-1].strip("()"))
                and rd.changed(path, a["fn"].lineno, getattr(a["fn"], "end_lineno", a["fn"].lineno))]
        if not adds:
            continue
        kinds = {_by_age(f, rm, name, {a["fn"].name for a in c["adds"]}) for rm in c["removes"]}
        if kinds - {"age"}:
            continue        # removed when done, or capped: not kept by age alone
        add = None
        for a in adds:
            g = _gfn(rd, path, a["fn"])
            if g is not None and _on_request_path(rd, g):
                add = (a, g)
                break
        if add is None:
            continue
        a, g = add
        removed = "age" if kinds else "never"
        kept_s, kept_at = _lifetime(f, [rm["fn"] for rm in c["removes"]]) if removed == "age" else (None, "")
        # a pass over all of it on a request path: the one the add's own function makes, else the first one reached from one
        best = None
        for ps in c["passes"]:
            pg = _gfn(rd, path, ps["fn"])
            if pg is None or ps["fn"].name in ("__init__",):
                continue
            if not _on_request_path(rd, pg):
                continue
            mine = ps["fn"] is a["fn"] or any(cl.name == a["fn"].name for cl in rd.callers(pg))
            cand = (0 if mine else 1, ps["line"], ps, pg, mine)
            if best is None or cand[:2] < best[:2]:
                best = cand
        who = f"self.{name}" if cls else name
        out.append({"name": name, "coll": who, "cls": cls, "file": path, "line": c["line"], "add_at": f"{path}:{a['line']}", "add_fn": a["fn"].name,
                    "add_line": a["line"], "key": a["key"], "removed": removed, "kept_s": kept_s, "kept_at": kept_at, "gfn": g,
                    **({"pass_at": f"{path}:{best[2]['line']}", "pass_fn": best[2]["fn"].name,
                        "pass_each": bool(best[4]) and best[2]["fn"].name != a["fn"].name,
                        "pass_lock": bool(re.search(r"(?i)with\s+[^\n:]*lock", f.fn_text(best[2]["fn"])))} if best else {})})
    return out


def _ask(k: dict) -> str:
    if k.get("cache"):
        head = f"The cache key `{k['coll']}` is written on each call of `{k['add_fn']}` ({k['add_at']})"
        if k["removed"] == "never":
            return head + (", is never given a lifetime and is never deleted, so the keys pile up in the store. How many are added per second at "
                           "the busiest, and what removes them?")
        return head + (f", grows with each message and is removed only when it expires ({k['kept_at']}"
                       + (f", {k['kept_words']}" if k.get("kept_words") else "") + "). How many are added per second at the busiest, how long is each "
                       "kept, and how large does one get?")
    also = "".join(f" (and `{c}` beside it)" for c in k.get("also") or [])
    head = f"`{k['coll']}` ({k['file']}:{k['line']}){also} gets an entry on each call of `{k['add_fn']}` ({k['add_at']})"
    if k["removed"] == "never":
        tail = (" and nothing removes it, so it grows for as long as the process runs. How many are added per second at the busiest, "
                "and is the set of keys bounded?")
        return head + tail
    kept = f"kept {rules.ms_words(k['kept_s'] * 1000)}, {k['kept_at']}" if k.get("kept_s") else "how long is not read from the code"
    tail = f" and loses it only by age ({kept})"
    if k.get("pass_at"):
        tail += (f"; `{k['pass_fn']}` goes through all of it ({k['pass_at']})" + (f" on each `{k['add_fn']}`" if k.get("pass_each") else "")
                 + (" under a lock" if k.get("pass_lock") else ""))
    return head + tail + ". How many are added per second at the busiest, and how long is each kept?"


# cache commands that add to a key per message (a stream, a list, a set): what is kept grows with the traffic
GROWING = {"xadd", "rpush", "lpush", "zadd", "sadd", "XAdd", "RPush", "LPush", "ZAdd", "SAdd", "xAdd", "rPush", "lPush", "zAdd", "sAdd"}


def cache_keys(rd) -> list[dict]:
    """Cache key families (keylife.py) a changed line writes once per request, with an id in the key: never given a
    lifetime and never deleted (grows without bound), or a stream, list or set added to per message that only expires."""
    from . import keylife as K
    F = K.read_files(rd.root, list(rd.files), changed=lambda p, n: rd.changed(p, n))
    out = []
    for fam, d in F.fam.items():
        ops = d["ops"]
        if K.bare(fam) or "{}" not in fam and not fam.endswith("()"):
            continue
        if fam.startswith("{}") and "{}" not in fam[2:] and not fam.endswith("()"):
            continue        # only a prefix varies (`{prefix}:machines`): one key, not one a request
        mine = [o for o in ops if o["changed"] and o["op"] in ("write", "clear", "set") and (o["ids"] or "{}" in fam)]
        if not mine or any(o["op"] == "delete" for o in ops) or K.LEASE.search(fam):
            continue
        lives = [o for o in ops if o["op"] == "set"]
        grow = [o for o in mine if o["cmd"] in GROWING]
        if any(x["op"] == "shrink" for x in ops):
            continue        # members are removed (SREM, ZREM, HDEL): an empty key goes by itself
        if lives and not grow:
            continue        # one value a key, with a lifetime: an ordinary cache entry
        if any(x["op"] == "trim" for x in ops):
            continue        # trimmed as it goes (by score, by length): each key stays small
        o = (grow or mine)[0]
        g = rd.at(o["file"], o["line"])
        if g is None or not _on_request_path(rd, g):
            continue
        out.append({"name": fam, "coll": fam, "cls": "", "file": o["file"], "line": o["line"], "add_at": f"{o['file']}:{o['line']}", "add_fn": o["fn"],
                    "add_line": o["line"], "key": ", ".join(o["ids"]) or fam, "removed": "age" if lives else "never", "kept_s": None,
                    "kept_at": f"{lives[0]['file']}:{lives[0]['line']}" if lives else "", "kept_words": lives[0]["ttl"] if lives else "",
                    "cache": True, "gfn": g})
    return out


def raise_(rd, R) -> None:
    """State kept candidates on the change (again.Raised): one a collection or cache key family, at most MAX_ASKS, the
    ones a request path goes through whole first, then the ones that never lose an entry."""
    got = []
    for p in rd.src:
        if p.endswith(".py"):
            got += collections(rd, p)
    try:
        got += cache_keys(rd)
    except Exception as e:      # noqa: BLE001 -- the in-memory ones stand
        rd.notes["retention_keys"] = f"not read ({type(e).__name__})"
    got.sort(key=lambda k: (not k.get("pass_at"), k["removed"] != "never", k["file"], k["line"]))
    # collections filled side by side (one add function, one key, the same removal): one question names them all
    merged: dict = {}
    for k in got:
        g = merged.setdefault((k["file"], k["add_fn"], k["key"], k["removed"]), k)
        if g is not k:
            g.setdefault("also", []).append(k["coll"])
    got = list(merged.values())
    for k in got[:MAX_ASKS]:
        score = 7 if k["removed"] == "never" or k.get("pass_at") else 5
        R.add("retention", k["file"], k["add_line"], k["gfn"], score=score, tier=1, about=f"{k['cls']}.{k['name']}", ask=_ask(k),
              evidence=f"{k['coll']}[{k['key']}] in {k['add_fn']}"[:200],
              retain={x: k[x] for x in ("name", "coll", "cls", "file", "line", "add_at", "add_fn", "removed", "kept_s", "kept_at", "pass_at", "pass_fn", "pass_each", "cache",
                                      "pass_lock") if k.get(x) is not None})


# ---- one pass over a dict of a given size, on CodeCop's own data ---------------------------------------------------------

PASS_CODE = r"""
import sys, time
n = int(sys.argv[1])
class E:
    __slots__ = ("last", "subs")
    def __init__(self, t):
        self.last = t; self.subs = ()
d = {f"stream-{i:012d}": E(float(i)) for i in range(n)}
best = None
for _ in range(3):
    t0 = time.perf_counter()
    cutoff = -1.0
    for k, v in list(d.items()):
        if v.last < cutoff and not v.subs:
            d.pop(k, None)
    dt = (time.perf_counter() - t0) * 1000
    best = dt if best is None else min(best, dt)
print(best)
"""
PASS_MAX = 1_000_000        # entries CodeCop builds itself; past this the time is scaled in step with the size
_TIMED: dict = {}


def time_pass(n: float) -> float | None:
    """Milliseconds of one pass over a dict of n entries (each checked against a cutoff, as an age sweep does), on CodeCop's
    own data in a child Python process (the best of three); above PASS_MAX scaled in step with n. None when it cannot run."""
    n = int(max(1, n))
    m = min(n, PASS_MAX)
    if m not in _TIMED:
        try:
            p = subprocess.run([sys.executable, "-I", "-c", PASS_CODE, str(m)], capture_output=True, text=True, timeout=120)
            _TIMED[m] = float(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 else None
        except (subprocess.TimeoutExpired, ValueError, IndexError, OSError):
            _TIMED[m] = None
    ms = _TIMED[m]
    return None if ms is None else ms * (n / m)


def enabled(st: dict) -> bool:
    return bool(st.get("retention", False)) and os.environ.get("CODECOP_RETENTION", "") != "off"
