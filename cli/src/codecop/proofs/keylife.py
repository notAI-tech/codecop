"""Key lifetimes: for each cache key family a change writes, every place its expiry is set or renewed, read as text.

A small reader, one table per client (OPS): redis-py (sync and asyncio, pipelines too), go-redis, ioredis and node-redis,
the Rust `redis` crate, and Lua scripts run by `register_script` / `eval` (KEYS[n] mapped to the call's keys). Only files
that import a Redis client are read. Nothing of the repository runs.

A key family is the helper that builds the key (`self._events_key(stream_id)` -> `_events_key`), or the key's text with
its variable parts as {} (`f"sess:{sid}:meta"` -> `sess:{}:meta`), followed one assignment back in the function
(`key = self._events_key(stream_id)`, `lease = Lease(self.lease_key(b), ...)` then `lease.key`).

Per family: where it is written, where its lifetime is set or renewed (SET with EX/PX, SETEX, EXPIRE, PEXPIRE, GETEX,
a Go Set with a TTL), where a write clears it (a SET without EX on a family that has one elsewhere), where it is deleted.

What is asked (kind `key_life`, for the question pick only, at most one a change):
  pair        two families written together with the same id (same function, same variable) that some function renews
              together, and a function the change touched that renews one and not the other
  lease       a family named for a lease, lock or owner, set with a lifetime when claimed, that nothing renews
  clears      a SET without EX/PX/KEEPTTL on a family whose lifetime is set elsewhere: the write removes it
"""

from __future__ import annotations

import os
import re
from pathlib import Path

IMPORTS = re.compile(r"(?m)^\s*(?:import\s+redis|from\s+redis\b|import\s+(?:aioredis|valkey|coredis)|from\s+(?:aioredis|valkey|coredis)\b)|"
                     r"github\.com/(?:go-redis|redis)/go-redis|github\.com/redis/rueidis|"
                     r"""(?:require\(|from\s+)['"](?:ioredis|redis|@redis/client|@upstash/redis)['"]|\buse\s+redis::|\bredis::(?:Commands|cmd|AsyncCommands)""")
LANG = {".py": "python", ".go": "go", ".ts": "node", ".js": "node", ".mjs": "node", ".tsx": "node", ".rs": "rust"}

# what each command does to a key's lifetime: set (sets or renews it), write (writes, lifetime as it was), clear (a plain
# SET: the lifetime is removed unless EX/PX/KEEPTTL is given), drop (persist), delete
_P = {"set": "clear", "setex": "set", "psetex": "set", "setnx": "write", "getex": "set?", "expire": "set", "pexpire": "set",
      "expireat": "set", "pexpireat": "set", "persist": "drop", "hset": "write", "hmset": "write", "hsetnx": "write", "hincrby": "write",
      "xadd": "write", "zadd": "write", "sadd": "write", "rpush": "write", "lpush": "write", "incr": "write", "incrby": "write",
      "delete": "delete", "unlink": "delete", "getdel": "delete", "del": "delete", "zremrangebyscore": "trim", "ltrim": "trim", "xtrim": "trim", "srem": "shrink", "zrem": "shrink", "hdel": "shrink"}
OPS = {
    "python": {"call": re.compile(r"\.(set|setex|psetex|setnx|getex|expire|pexpire|expireat|pexpireat|persist|hset|hmset|hsetnx|hincrby|xadd|zadd|"
                                  r"sadd|rpush|lpush|incr|incrby|delete|unlink|getdel|zremrangebyscore|ltrim|xtrim|srem|zrem|hdel)\(\s*"),
               "map": _P, "ttl": re.compile(r"\b(?:ex|px|exat|pxat)\s*=\s*(?!None\b)([^,)]+)"), "keep": re.compile(r"\bkeepttl\s*=\s*True")},
    "node": {"call": re.compile(r"\.(set|setex|psetex|setnx|getex|getEx|expire|pexpire|expireat|persist|hset|hSet|hmset|xadd|xAdd|zadd|zAdd|sadd|sAdd|"
                                r"rpush|rPush|lpush|lPush|incr|incrby|del|unlink|getdel)\(\s*"),
             "map": {**_P, "getEx": "set?", "hSet": "write", "xAdd": "write", "zAdd": "write", "sAdd": "write", "rPush": "write", "lPush": "write"},
             "ttl": re.compile(r"""['"](?:EX|PX|EXAT|PXAT)['"]\s*,\s*([^,)]+)|\b(?:EX|PX)\s*:\s*([^,}]+)"""),
             "keep": re.compile(r"""['"]KEEPTTL['"]|\bKEEPTTL\s*:\s*true""")},
    "go": {"call": re.compile(r"\.(Set|SetNX|SetEx|SetEX|SetXX|GetEx|Expire|PExpire|ExpireAt|Persist|HSet|HSetNX|HMSet|HIncrBy|ZAdd|SAdd|RPush|LPush|"
                              r"Incr|IncrBy|Del|Unlink|GetDel)\(\s*\w+\s*,\s*"),
           "map": {"Set": "go-set", "SetNX": "go-set", "SetXX": "go-set", "SetEx": "set", "SetEX": "set", "GetEx": "set?", "Expire": "set",
                   "PExpire": "set", "ExpireAt": "set", "Persist": "drop", "HSet": "write", "HSetNX": "write", "HMSet": "write", "HIncrBy": "write",
                   "ZAdd": "write", "SAdd": "write", "RPush": "write", "LPush": "write", "Incr": "write", "IncrBy": "write", "Del": "delete",
                   "Unlink": "delete", "GetDel": "delete"}},
    "rust": {"call": re.compile(r"\.(set|set_ex|pset_ex|set_nx|expire|pexpire|expire_at|persist|hset|hset_multiple|hset_nx|xadd|xadd_maxlen|zadd|"
                                r"sadd|rpush|lpush|incr|del|unlink|getdel)\s*(?:::<[^>]*>)?\(\s*"),
             "map": {**_P, "set_ex": "set", "pset_ex": "set", "set_nx": "write", "expire_at": "set", "hset_multiple": "write",
                     "hset_nx": "write", "xadd_maxlen": "write"}},
}
LUA = re.compile(r"""redis\.(?:p?call)\(\s*['"](\w+)['"]\s*,\s*KEYS\[(\d+)\]""", re.I)
LUA_ALLOWS_MISSING = re.compile(r"""if\s+(\w+)\s+and\s+\1\s*~=""")
RELEASE = re.compile(r"(?i)release|unlock|free|drop|delete|clear|cancel|abandon|give_?back")
LEASE = re.compile(r"(?i)lease|lock|leader|owner|mutex|claim|holder|semaphore")
FN_HEAD = {"python": re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\("), "go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)\s*\("),
           "node": re.compile(r"^(\s*)(?:export\s+)?(?:async\s+)?(?:function\s+(\w+)|(?:public\s+|private\s+|protected\s+|static\s+)*(?:async\s+)?(\w+)\s*\([^)]*\)\s*(?::[^{]+)?\{)"),
           "rust": re.compile(r"^\s*(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?fn\s+(\w+)")}
# receivers that are not a Redis client (a router, a request library, a plain map)
NOT_REDIS = re.compile(r"(?i)router|app|api|bp|blueprint|axios|requests|httpx|http|headers|params|environ|os|map|dict|set|cookies|res|"
                       r"response|req|request|event|_event|\w*events?|form|query|searchParams|url|state|store_map|localStorage|sessionStorage")
SKIP = re.compile(r"(?i)(^|/)(tests?|__tests__|spec|e2e|e2e_test|fixtures?|examples?|docs?|scripts?|benchmarks?)/|(^|/)test_[^/]*$|_test\.\w+$|\.(?:test|spec)\.\w+$")


def _args(text: str, start: int) -> list[str]:
    """The top-level arguments of the call whose '(' ends just before `start` (up to 1,500 characters)."""
    out, depth, cur, q = [], 0, "", ""
    for ch in text[start:start + 1500]:
        if q:
            cur += ch
            if ch == q:
                q = ""
            continue
        if ch in "\"'`":
            q = ch
            cur += ch
        elif ch in "([{":
            depth += 1
            cur += ch
        elif ch in ")]}":
            if depth == 0:
                out.append(cur.strip())
                return out
            depth -= 1
            cur += ch
        elif ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return out


def _fn_at(lines: list[str], n: int, lang: str) -> tuple[str, int]:
    """(name, first line) of the function holding line n (by the nearest header above it)."""
    rx = FN_HEAD[lang]
    for k in range(n - 1, -1, -1):
        m = rx.match(lines[k])
        if m:
            name = next((g for g in m.groups()[1:] if g), "") if lang in ("python", "node") else m.group(1)
            if name and name not in ("if", "for", "while", "switch", "catch", "return"):
                return name, k + 1
    return "", 1


HELPER = re.compile(r"(\w*(?:key|Key|KEY|channel|Channel|stream|Stream)\w*)\s*\(([^()]*)\)")


def family(expr: str, lines: list[str], n: int, fn_start: int, depth: int = 0) -> tuple[str, list[str]]:
    """(family, id variables) of a key expression at line n."""
    e = expr.strip()
    m = HELPER.search(e)
    if m and not re.match(r"""^[fbru]*['"`]""", e):
        ids = [a.strip() for a in m.group(2).split(",") if re.match(r"^[\w.\[\]]+$", a.strip()) and not re.match(r"^['\"\d]", a.strip())]
        return m.group(1) + "()", ids
    if re.match(r"""^[fbru]*(['"`])""", e) or "+" in e or "%" in e or ".format(" in e or "fmt.Sprintf" in e or "format!(" in e:
        lit = re.findall(r"""(['"`])((?:\\.|(?!\1).)*)\1""", e)
        if "+" in e and lit:
            # "lock:" + id: each part that is not a literal is a variable part
            parts = [x.strip() for x in e.split("+")]
            text = "".join(re.sub(r"""^[fbru]*(['"`])(.*)\1$""", r"\2", x) if re.match(r"""^[fbru]*(['"`]).*\1$""", x) else "{}" for x in parts)
        else:
            text = "".join(x[1] for x in lit) if lit else e
        ids = re.findall(r"\{([\w.\[\]]+)\}|\$\{([\w.]+)\}", text)
        ids = [a or b for a, b in ids] + re.findall(r"\+\s*([\w.]+)", e)
        tmpl = re.sub(r"\{[^}]*\}|\$\{[^}]*\}|%[sdv]|\{\}", "{}", text)
        if "+" in e and not lit:
            tmpl = e
        return (tmpl or e)[:80], [i.split(".")[-1] for i in ids]
    if depth < 2 and re.match(r"^[\w.]+$", e):
        base = e.split(".")[0]
        for k in range(n - 2, max(fn_start - 2, -1), -1):
            m2 = re.match(r"\s*(?:let\s+|const\s+|var\s+)?(?:mut\s+)?%s\s*(?::[^=]+)?(?::=|=)(?!=)\s*(.+)$" % re.escape(base), lines[k])
            if m2:
                rhs = m2.group(1).strip().rstrip(";")
                return family(rhs, lines, k + 1, fn_start, depth + 1)
    return e[:80], []


class Families:
    """The key families of a set of files: {family: {"ops": [{file, line, fn, op, cmd, ttl, ids, changed}], ...}}."""

    def __init__(self):
        self.fam: dict = {}
        self.scripts: list = []

    def add(self, fam: str, op: dict) -> None:
        self.fam.setdefault(fam, {"ops": []})["ops"].append(op)

    def read(self, path: str, text: str, changed=None) -> None:
        lang = LANG.get(os.path.splitext(path)[1])
        if lang is None or SKIP.search(path) or not (IMPORTS.search(text) or re.search(r"(?i)\b(?:redis|valkey)\b", text)):
            return
        lines = text.splitlines()
        spec = OPS[lang]
        offs = [0]
        for ln in lines:
            offs.append(offs[-1] + len(ln) + 1)
        for m in spec["call"].finditer(text):
            n = text.count("\n", 0, m.start()) + 1
            line = lines[n - 1] if n <= len(lines) else ""
            if line.lstrip().startswith(("#", "//", "*", "@")):
                continue
            recv = re.search(r"([\w\]\)]+)\s*$", text[max(0, m.start() - 60):m.start()])
            if recv and NOT_REDIS.fullmatch(recv.group(1)):
                continue
            args = _args(text, m.end())
            if not args or not args[0]:
                continue
            key = args[0]
            if lang == "go" and key.startswith("&"):
                continue
            fn, fstart = _fn_at(lines, n, lang)
            fam, ids = family(key, lines, n, fstart)
            if not (_keyish(key) or (fam != key[:80] and _keyish(fam))):
                continue
            cmd = m.group(1)
            op = spec["map"].get(cmd, "write")
            call_text = ",".join(args)
            ttl = ""
            if op == "clear":
                if spec.get("keep") is not None and spec["keep"].search(call_text):
                    op = "write"
                else:
                    t = _ttl_of(lang, args)
                    if t:
                        op, ttl = "set", t
            elif op == "set?":
                t = _ttl_of(lang, args)
                op, ttl = ("set", t) if t else ("write", "")
            elif op == "go-set":
                ttl = args[2].strip() if len(args) >= 3 else ""
                op = "set" if ttl and ttl not in ("0", "redis.KeepTTL") else ("write" if cmd != "Set" or ttl == "redis.KeepTTL" else "clear")
            elif op == "set":
                ttl = (args[1] if len(args) >= 2 else "").strip() if lang != "go" else (args[1] if len(args) >= 2 else "").strip()
                if cmd in ("set_ex", "pset_ex") and len(args) >= 3:
                    ttl = args[2].strip()
                if cmd == "SetEx" or cmd == "SetEX":
                    ttl = args[2].strip() if len(args) >= 3 else ttl
            self.add(fam, {"file": path, "line": n, "fn": fn, "fn_line": fstart, "op": op, "cmd": cmd, "ttl": ttl[:60], "ids": ids,
                           "changed": bool(changed and changed(path, n)), "key": key[:80]})
        if lang == "python":
            self._lua(path, text, lines, changed)

    def _lua(self, path: str, text: str, lines: list[str], changed) -> None:
        """Scripts: a module-level string with redis.call(...) on KEYS[n], run through register_script or eval with its keys."""
        for sm in re.finditer(r'(?m)^(\w+)\s*=\s*(?:r|b)?("""|\'\'\')(.*?)\2', text, re.S):
            name, body = sm.group(1), sm.group(3)
            uses = LUA.findall(body)
            if not uses:
                continue
            allows = bool(LUA_ALLOWS_MISSING.search(body))
            holders = {re.escape(name)}
            for rm in re.finditer(r"([\w.]+)\s*=\s*[\w.]*register_script\(\s*%s\s*\)" % re.escape(name), text):
                holders.add(re.escape(rm.group(1)))
            for cm in re.finditer(r"(?:%s)\s*\(\s*keys\s*=\s*\[" % "|".join(holders), text):
                ks = _args(text, cm.end())
                n = text.count("\n", 0, cm.start()) + 1
                fn, fstart = _fn_at(lines, n, "python")
                self.scripts.append({"name": name, "file": path, "line": n, "fn": fn, "allows_missing": allows})
                for cmd, i in uses:
                    i = int(i) - 1
                    if i >= len(ks):
                        continue
                    fam, ids = family(ks[i], lines, n, fstart)
                    c = cmd.lower()
                    op = {"expire": "set", "pexpire": "set", "set": "write", "get": "read"}.get(c, _P.get(c, "write"))
                    if op == "read":
                        self.add(fam, {"file": path, "line": n, "fn": fn, "fn_line": fstart, "op": "read-missing-ok" if i == 0 and allows else "read",
                                       "cmd": f"script {name}", "ttl": "", "ids": ids, "changed": bool(changed and changed(path, n)), "key": ks[i][:80]})
                        continue
                    self.add(fam, {"file": path, "line": n, "fn": fn, "fn_line": fstart, "op": op, "cmd": f"{cmd.upper()} in script {name}",
                                   "ttl": "", "ids": ids, "changed": bool(changed and changed(path, n)), "key": ks[i][:80]})


def _ttl_of(lang: str, args: list[str]) -> str:
    """The lifetime a SET or GETEX call gives, from its arguments ('' when none)."""
    for i, a in enumerate(args[1:], 1):
        if lang == "python":
            m = re.match(r"^(?:ex|px|exat|pxat)\s*=\s*(.+)$", a, re.S)
            if m and m.group(1).strip() != "None":
                return " ".join(m.group(1).split())
        elif lang == "node":
            if re.fullmatch(r"""['"](?:EX|PX|EXAT|PXAT)['"]""", a) and i + 1 < len(args):
                return args[i + 1].strip()
            m = re.search(r"\b(?:EX|PX|EXAT|PXAT)\s*:\s*([^,}]+)", a)
            if m:
                return m.group(1).strip()
    return ""


def bare(fam: str) -> bool:
    """A family that is only a variable's name CodeCop could not follow (a parameter): not a family it can reason about."""
    return bool(re.fullmatch(r"[\w.\[\]]+", fam))


def _keyish(key: str) -> bool:
    """Whether a first argument reads as a cache key: a helper named for a key, a name with `key` in it, a string with a
    separator, or text built from one."""
    k = key.strip()
    if re.match(r"""^[fbru]*['"`][^'"`]*[:{$%/.-]""", k) or re.search(r"(?i)key|lease|lock", k):
        return True
    if re.search(r"""['"`][^'"`]*:[^'"`]*['"`]\s*\+|\+\s*['"`][^'"`]*:""", k) or "fmt.Sprintf" in k or "format!(" in k:
        return True
    return False


def read_files(root: Path, paths: list[str], changed=None, cap: int = 2000) -> Families:
    out = Families()
    for p in paths[:cap]:
        if os.path.splitext(p)[1] not in LANG:
            continue
        try:
            with open(Path(root) / p, "rb") as fh:
                text = fh.read(600_000).decode("utf-8", "replace")
        except OSError:
            continue
        out.read(p, text, changed)
    return out


# commands that make a key whole (not an append to it): the function that runs them is where the key is made
CREATES = {"set", "hset", "hmset", "setex", "psetex", "setnx", "hsetnx"}


def _where(op: dict) -> str:
    return f"{op['file']}:{op['line']}"


def findings(F: Families) -> list[dict]:
    """What may be wrong with the lifetimes of families a changed line writes or renews: [{kind, fam, at, fn, words,
    score, other?}], the surest first."""
    out = []
    fams = F.fam
    changed_fams = {f for f, d in fams.items() if any(o["changed"] for o in d["ops"]) and not bare(f)}
    for f in changed_fams:
        ops = fams[f]["ops"]
        sets = [o for o in ops if o["op"] == "set"]
        # a plain SET on a family whose lifetime is set elsewhere: the write clears it
        for o in ops:
            if o["op"] == "clear" and o["changed"] and sets:
                out.append({"kind": "clears", "fam": f, "at": _where(o), "fn": o["fn"], "score": 6, "other": "",
                            "words": f"`{o['fn']}` writes `{f}` with a plain SET at {_where(o)}, which removes the lifetime its other writes set "
                                     f"({_where(sets[0])})"})
        # a lease nothing renews, that its holder checks again while it works (a script that reads it on each write; its key
        # may be a variable CodeCop could not follow back to the family: one named for a lease too)
        if LEASE.search(f) and sets:
            renew = [o for o in sets if o["fn"] != sets[0]["fn"] or o["cmd"].lower() in ("expire", "pexpire")]
            checks = [o for g, d in fams.items() if g == f or (bare(g) and LEASE.search(g)) for o in d["ops"]
                      if o["op"] in ("read", "read-missing-ok") and o["fn"] != sets[0]["fn"] and not RELEASE.search(o["fn"])]
            if not renew and checks:
                lease_reads = [o for o in checks if o["op"] == "read-missing-ok"]
                words = (f"`{f}` gets its lifetime once, when `{sets[0]['fn']}` claims it ({_where(sets[0])}"
                         + (f", for {sets[0]['ttl']}" if sets[0]["ttl"] else "") + "), and nothing renews it while its holder keeps working")
                if lease_reads:
                    words += f"; the script at {_where(lease_reads[0])} lets a write through when the key is missing"
                out.append({"kind": "lease", "fam": f, "at": _where(sets[0]), "fn": sets[0]["fn"], "score": 7, "other": "", "words": words})
    # pairs: written together with the same id somewhere, renewed together somewhere, renewed apart on a changed path
    names = sorted(f for f in fams if not bare(f))
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            pa, pb = fams[a]["ops"], fams[b]["ops"]
            by_fn_a: dict = {}
            for o in pa:
                by_fn_a.setdefault((o["file"], o["fn"]), []).append(o)
            by_fn_b: dict = {}
            for o in pb:
                by_fn_b.setdefault((o["file"], o["fn"]), []).append(o)
            together = [k for k in by_fn_a if k in by_fn_b and any(set(x["ids"]) & set(y["ids"]) for x in by_fn_a[k] for y in by_fn_b[k])]
            both_set = [k for k in together if any(o["op"] == "set" for o in by_fn_a[k]) and any(o["op"] == "set" for o in by_fn_b[k])]
            if not both_set:
                continue
            for one, other, mine, theirs in ((a, b, by_fn_a, by_fn_b), (b, a, by_fn_b, by_fn_a)):
                for k, ops in mine.items():
                    if k in theirs:
                        continue
                    o = next((o for o in ops if o["op"] == "set"), None)
                    if o is None or not any(x["changed"] for x in ops):
                        continue
                    if any(x["cmd"].lower() in CREATES for x in ops):
                        continue        # where the key is made: the other one is made elsewhere, not renewed apart
                    both = next(x for x in theirs[both_set[0]] if x["op"] == "set")
                    out.append({"kind": "pair", "fam": one, "other": other, "at": _where(o), "fn": o["fn"], "score": 7,
                                "words": f"`{o['fn']}` renews `{one}` ({_where(o)}) each time it runs and not `{other}`, which "
                                         f"`{both['fn']}` ({_where(both)}) renews along with it"})
    seen, uniq = set(), []
    for x in sorted(out, key=lambda x: -x["score"]):
        k = (x["kind"], x["fam"], x.get("other"), x["fn"])
        if k not in seen:
            seen.add(k)
            uniq.append(x)
    return uniq


def table(F: Families, most: int = 12, only: set | None = None) -> list[str]:
    """One line per key family: where it is written, where its lifetime is set or renewed, where it is deleted."""
    out = []
    for f in sorted(F.fam, key=lambda f: (-len(F.fam[f]["ops"]), f)):
        if (only is not None and f not in only) or bare(f):
            continue
        ops = F.fam[f]["ops"]
        w = [o for o in ops if o["op"] in ("write", "clear")]
        s = [o for o in ops if o["op"] == "set"]
        d = [o for o in ops if o["op"] == "delete"]

        def short(xs):
            return ", ".join(f"{o['cmd']} {o['file'].rsplit('/', 1)[-1]}:{o['line']}" + (f" ({o['ttl']})" if o.get("ttl") else "") for o in xs[:4]) + \
                (f" and {len(xs) - 4} more" if len(xs) > 4 else "")
        line = f"`{f}`: written {short(w) if w else '(only with its lifetime)'}; lifetime {short(s) if s else 'never set: no expiry'}"
        if d:
            line += f"; deleted {short(d)}"
        if any(o["op"] == "clear" for o in ops) and s:
            line += "; a plain SET there clears the lifetime"
        out.append(line)
        if len(out) >= most:
            break
    return out


def raise_(rd, R) -> None:
    """Key lifetimes candidates on the change (again.Raised), for the question pick only. The families are read from the
    change's files and the files the graph read with them."""
    F = read_files(rd.root, list(rd.files), changed=lambda p, n: rd.changed(p, n))
    rd.notes["key_families"] = len(F.fam)
    for x in findings(F)[:4]:
        path, line = x["at"].rsplit(":", 1)
        fn = rd.at(path, int(line))
        if x["kind"] == "lease":
            ask = f"{x['words']}. What renews it while the work that holds it is still going?"
        elif x["kind"] == "pair":
            ask = f"{x['words']}. Can `{x['other']}` expire while `{x['fam']}` is still written to?"
        else:
            ask = f"{x['words']}. Is that meant, or should this write keep the lifetime?"
        R.add("key_life", path, int(line), fn, score=x["score"], tier=1, about=f"{x['kind']}:{x['fam']}:{x.get('other') or ''}", ask=ask,
              evidence=rd.text(path, int(line)).strip()[:200], pick_only=True,
              keys={"kind": x["kind"], "family": x["fam"], **({"other": x["other"]} if x.get("other") else {}),
                    "table": table(F, 6, {x["fam"], x.get("other") or x["fam"]})})


def context_lines(root: Path, files: list[str], most: int = 12) -> list[str]:
    """The key-lifetime table for the folders being edited (`context`): the files given and the source files beside them,
    at most 400 read. [] when none imports a Redis client."""
    paths: list[str] = []
    for f in files:
        d = Path(root) / f
        base = d if d.is_dir() else d.parent
        try:
            for p in sorted(base.rglob("*")):
                if p.suffix in LANG and p.is_file() and "node_modules" not in p.parts:
                    paths.append(str(p.relative_to(root)))
                if len(paths) > 400:
                    break
        except OSError:
            continue
    F = read_files(Path(root), list(dict.fromkeys(paths)))
    return table(F, most)
