"""Independent statements in series on a remote driver (shapes/__init__.py has the outcome words).

On a driver where each statement is its own network request (rules/sinks.toml `[typescript.requests]`: Neon over HTTP,
PostgREST through supabase-js, D1, libSQL at a remote URL, PlanetScale's HTTP driver), a function that awaits several
statements one after another, none using a value from an earlier one, pays a round trip for each. Sent together
(`Promise.all`, or the driver's batch) they cost as many round trips as the longest chain of statements that do depend on
each other.

A path is one function and the functions it awaits directly (one hop: a call's statements count as a chain of that many,
as written). A statement depends on an earlier one when it names a variable bound from that one's result (through any
assignments in between), when it sits under an `if` whose condition does, or after an exit (return, throw, error(),
redirect(), notFound()) whose condition does. A write (or a call that writes) is a barrier: nothing moves across it.
Members are awaited statements at the function's own level or inside its `if` and `try` blocks; statements in a loop, a
callback, an `else`, a `catch`, a `Promise.all` or a transaction are not members. One finding per function, when it has
at least `series_min_statements` statements (two on a path that runs on every request) and fewer round trips together.

Never measured: the statements and their rows do not change, and the loopback sandbox shows no time saved. The outcome is
Good practice with "round trips in series N -> M"; time only as an estimate at an assumed per-request latency
(`series_request_ms`). Never on an in-process driver (a local SQLite file, PGlite) or a pooled TCP connection.
"""

from __future__ import annotations

import re
import tomllib
from functools import lru_cache
from importlib import resources
from pathlib import Path

from . import done
from .together import _hot, short

SRC_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+)["']([^"']+)["']""", re.M)
NOT_APP = re.compile(r"(^|/)(?:scripts?|migrations?|seeds?|seeders|tools|bin|e2e|drizzle)/|(^|/)(?:seed|migrate)[\w.-]*\.[cm]?[jt]s$")
URL = re.compile(r"""\burl\s*:\s*(["'`]file:)?""")
KEYWORDS = set("""await async const let var if else for while do switch case default return throw try catch finally new
typeof instanceof in of void delete function class extends this super null undefined true false as satisfies import export
from yield break continue with debugger""".split())
IDENT = re.compile(r"(?<![\w$])(?:(?<=\.\.\.)|(?<!\.))([A-Za-z_$][\w$]*)")     # not a property; a spread is a use
GUARDED = re.compile(r"&&|\|\||\?\?|\?(?!\.)")     # `a.length === 0 && await f()`: the statement runs only on a's value
CONT = re.compile(r"\s*(?:\?(?![.?])|:|&&|\|\||\?\?)")      # a line that continues a condition from the line above
BARE_CALL = re.compile(r"(?:^|(?<=[{;)]))[ \t]*([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\(", re.M)
EXIT = re.compile(r"(?<![\w$.])(?:return|throw)\b|(?<![\w$.])(?:error|redirect|notFound|fail)\s*\(")
DECL = re.compile(r"(?<![\w$.])(?:const|let|var)\s+")
ASSIGN = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)((?:\??\.[\w$]+|\[[^\]\n]*\])*)\s*(?:=|\+=|-=|\|\|=|\?\?=|&&=)(?![=>])")
MUTATE = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)(?:\.[\w$]+|\[[^\]\n]*\])*\.(?:push|unshift|set|add|assign)\s*\(")
FOR_OF = re.compile(r"\bfor\s*(?:await\s*)?\(\s*(?:const|let|var)\s+(.+?)\s+(?:of|in)\s+")
THROWS = re.compile(r"(?<![\w$.])throw\b|(?<![\w$.])(?:error|redirect|notFound)\s*\(|"
                    r"\bif\s*\([^\n]*\)\s*\{?\s*(?!return\b)[A-Za-z_$][\w$]*\s*\(")
ANY_CALL = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\s*\(")
CALL = re.compile(r"\bawait\s+(?:this\.)?([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\s*\(")
BATCHED = {"all", "allSettled", "race", "any", "batch", "transaction", "map", "forEach", "filter", "reduce", "then", "catch",
           "finally", "flatMap", "some", "every", "find"}
WRITES = ("insert", "update", "delete", "ddl", "upsert", "merge")


# --------------------------------------------------------------------------- the driver fact

@lru_cache(maxsize=1)
def request_modules() -> dict[str, str]:
    """Module specifier -> "http" | "http-call:<fn>" | "url" | "library" (rules/sinks.toml `[typescript.requests]`)."""
    data = tomllib.loads(resources.files("codecop.rules").joinpath("sinks.toml").read_text())
    return dict((data.get("typescript") or {}).get("requests") or {})


@lru_cache(maxsize=1)
def _engines_of_modules() -> dict[str, str]:
    data = tomllib.loads(resources.files("codecop.rules").joinpath("sinks.toml").read_text())
    return dict((data.get("typescript") or {}).get("imports") or {})


def _module_match(spec: str, table: dict) -> str | None:
    """The entry of `table` a module specifier is (or is a subpath of, up to a "/")."""
    if spec in table:
        return spec
    parts = spec.split("/")
    for n in range(len(parts) - 1, 0, -1):
        if "/".join(parts[:n]) in table:
            return "/".join(parts[:n])
    return None


def project_drivers(root, inventory: dict) -> dict:
    """{engine: words} for each engine whose application code reaches the database only through request drivers, and
    {"library": words} when a client library that builds its own requests (PostgREST) is imported."""
    if root is None:
        return {}
    from ..discover import base, dialect, list_files
    root = Path(root)
    req, engines = request_modules(), _engines_of_modules()
    seen: dict[str, list[str]] = {}         # request module -> app files importing it
    other: dict[str, set[str]] = {}         # engine -> other driver modules imported by app files
    d1 = []
    for rel in list_files(root):
        if dialect.WRANGLER.search(rel):
            try:
                if dialect.D1_BINDING.search((root / rel).read_text(errors="replace")):
                    d1.append(rel)
            except OSError:
                pass
            continue
        if not rel.endswith(SRC_EXT) or base.is_test_path(rel) or dialect.not_app(rel):
            continue
        try:
            text = (root / rel).read_text(errors="replace")
        except OSError:
            continue
        if len(text) > 2_000_000:
            continue
        for spec in set(IMPORT.findall(text)):
            r = _module_match(spec, req)
            if r is not None:
                mode = req[r]
                if mode.startswith("http-call:") and not re.search(r"(?<![\w$.])" + re.escape(mode.split(":", 1)[1]) + r"\s*[(<]", text):
                    r = None        # the module's other clients (a WebSocket Pool) are not a request per statement
                elif mode == "url" and _local_url(text):
                    r = None
                if r is not None:
                    seen.setdefault(r, []).append(rel)
                    continue
                if mode.startswith("http-call:") or mode == "url":
                    other.setdefault(engines.get(_module_match(spec, engines) or "", ""), set()).add(spec)
                    continue
            e = _module_match(spec, engines)
            eng = engines.get(e or "", "")
            if not eng or e.endswith("-core") or e.endswith("/workers-types") or NOT_APP.search(rel):
                continue
            other.setdefault(eng, set()).add(e)
    out: dict[str, str] = {}
    by_engine: dict[str, list[str]] = {}
    for mod, files in seen.items():
        if req[mod] == "library":
            out.setdefault("library", f"{mod}: each statement is an HTTP request")
            continue
        eng = engines.get(_module_match(mod, engines) or "", "")
        if eng:
            by_engine.setdefault(eng, []).append(mod)
    if d1:
        by_engine.setdefault("sqlite", []).append(f"a D1 binding ({min(d1, key=lambda f: ('test' in f, len(f)))})")
    for eng, mods in by_engine.items():
        if other.get(eng):
            continue        # another driver of the same engine in the application: which one a statement uses is not known
        url = all(req.get(m) == "url" for m in mods if m in req) and not any(m.startswith("a D1") for m in mods)
        out[eng] = f"{', '.join(sorted(mods)[:3])}: each statement is a network request" + (" when the database URL is remote" if url else "")
    return out


def _local_url(text: str) -> bool:
    """Every `url:` the file gives a client is a literal file: URL (an in-process database)."""
    urls = URL.findall(text)
    return bool(urls) and all(urls)


def driver_of(s: dict, drivers: dict, engine: str) -> str:
    orm = s.get("orm") or {}
    if orm.get("library") == "supabase" or orm.get("mechanism") == "postgrest":
        return drivers.get("library", "")
    return drivers.get(s.get("engine") or engine, "")


# --------------------------------------------------------------------------- reading a function

def blank(text: str) -> str:
    """Comments and string contents as spaces (lengths and newlines kept); a template literal's `${...}` stays."""
    out, i, n = list(text), 0, len(text)

    def wipe(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "
    while i < n:
        c = text[i]
        if c == "/" and text[i + 1:i + 2] == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            wipe(i, j)
            i = j
        elif c == "/" and text[i + 1:i + 2] == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            wipe(i, j)
            i = j
        elif c in "'\"":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            wipe(i + 1, j)
            i = j + 1
        elif c == "`":
            j, depth = i + 1, 0
            while j < n:
                if depth == 0 and text[j] == "\\":
                    out[j] = " "
                    if j + 1 < n and out[j + 1] != "\n":
                        out[j + 1] = " "
                    j += 2
                    continue
                if depth == 0 and text[j] == "`":
                    break
                if depth == 0 and text.startswith("${", j):
                    depth, j = 1, j + 2
                    continue
                if depth:
                    depth += {"{": 1, "}": -1}.get(text[j], 0)
                    if depth == 0:
                        j += 1
                        continue
                elif out[j] != "\n":
                    out[j] = " "
                j += 1
            i = j + 1
        else:
            i += 1
    return "".join(out)


def _match(s: str, at: int) -> int:
    """The index of the bracket closing the one at `at` (-1 if none)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    for k in range(at, len(s)):
        c = s[k]
        if c in pairs:
            stack.append(pairs[c])
        elif c in ")]}":
            if not stack or stack.pop() != c:
                return -1
            if not stack:
                return k
    return -1


def _back_match(s: str, at: int) -> int:
    """The index of the `(` opening the `)` at `at`."""
    depth = 0
    for k in range(at, -1, -1):
        if s[k] in ")]}":
            depth += 1
        elif s[k] in "([{":
            depth -= 1
            if depth == 0:
                return k
    return -1






def _blocks(b: str, start: int, end: int) -> list[tuple]:
    """The stack of open blocks and brackets at each line start in [start, end): [(offset, stack)], stack items
    (kind, open offset, the `if` condition or the word before a bracket)."""
    out, stack = [], []
    line_start = True
    for k in range(start, end):
        if line_start:
            out.append((k, tuple(stack)))
            line_start = False
        c = b[k]
        if c == "\n":
            line_start = True
        elif c == "{":
            s0 = max(0, k - 2000)
            before = b[s0:k].rstrip()
            last = s0 + len(before) - 1
            kind, cond = "obj", None
            if before.endswith("=>"):
                kind = "fn"
            elif before.endswith(")"):
                o = _back_match(b, last)
                w = re.search(r"([A-Za-z_$][\w$]*)\s*$", b[max(0, o - 80):o]) if o >= 0 else None
                word = w.group(1) if w else ""
                kind = {"if": "if", "for": "loop", "while": "loop", "switch": "switch", "catch": "catch", "with": "obj"}.get(word, "fn")
                if kind == "if" and re.search(r"\belse\s+if\s*$", b[max(0, o - 40):o]):
                    kind = "else"       # a branch beside another: not on the same path
                elif kind == "if":
                    cond = (o + 1, last)
            elif re.search(r"\belse$", before):
                kind = "else"
            elif re.search(r"\btry$", before):
                kind = "try"
            elif re.search(r"\bfinally$", before):
                kind = "finally"
            elif re.search(r"\bdo$", before):
                kind = "loop"
            elif before.endswith(">"):
                kind = "fn"
            stack.append((kind, k, cond))
        elif c in "([":
            w = re.search(r"([A-Za-z_$][\w$]*)\s*$", b[max(0, k - 60):k])
            stack.append(("paren", k, w.group(1) if w else ""))
        elif c in ")]}":
            if stack:
                stack.pop()
    return out


def _stack_at(blocks: list[tuple], off: int) -> tuple:
    lo = 0
    for k, (o, st) in enumerate(blocks):
        if o > off:
            break
        lo = k
    return blocks[lo][1] if blocks else ()


def _stmt_end(b: str, at: int, limit: int) -> int:
    """The end of the statement whose expression starts at `at`: a `;` or a line break at bracket depth 0 that no
    continuation follows."""
    depth, k = 0, at
    while k < limit:
        c = b[k]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                return k
        elif c == ";" and depth == 0:
            return k
        elif c == "\n" and depth == 0:
            prev = b[at:k].rstrip()
            nxt = b[k + 1:limit].lstrip()
            if prev and not re.search(r"(?:[=(\[{,?:+\-*/|&]|=>|\bawait|\bnew|\breturn)$", prev) and \
                    not re.match(r"(?:\.|\?\.|\?|:|&&|\|\||\+|-|\*|/(?![/*])|\)|\]|\}|as\b|satisfies\b)", nxt):
                return k
        k += 1
    return limit


def _names(text: str) -> set[str]:
    out = set()
    for m in IDENT.finditer(text):
        w = m.group(1)
        if w in KEYWORDS:
            continue
        after = text[m.end():m.end() + 3]
        if re.match(r"\s*:(?!:)", after) and re.search(r"[{,]\s*$", text[:m.start()]):
            continue        # an object key
        out.add(w)
    return out


def _pattern_names(pat: str) -> set[str]:
    """Names a binding pattern binds (`{ data: poll, error }` -> poll, error; `[a, b]` -> a, b)."""
    p = re.sub(r"=[^,}\]]*", "", pat)                  # default values
    p = re.sub(r"[\w$]+\s*:(?!:)", "", p)              # property keys
    return {w for w in re.findall(r"[A-Za-z_$][\w$]*", p) if w not in KEYWORDS}


ARROW_NAME = re.compile(r"(?:^|\n)(?:export\s+)?(?:default\s+)?(?:const|let|var)\s+([\w$]+)\s*(?::[^=;]{0,200})?=\s*"
                        r"(?:[\w$.]+\s*(?:<[^<>]*>)?\s*\(\s*)*(?:async\s*)?$|(?<![\w$.?])([\w$]+)\s*:\s*(?:async\s*)?$|"
                        r"(?:^|\n)export\s+(default)\s+(?:[\w$.]+\s*(?:<[^<>]*>)?\s*\(\s*)*(?:async\s*)?$")
FUNC_NAME = re.compile(r"\bfunction\s*\*?\s*([\w$]+)\s*(?:<[^()]*>)?\s*$")
METHOD_NAME = re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|protected|static|async|override|readonly)\s+)*\*?([\w$]+)\s*(?:<[^()]*>)?\s*$")


def functions(b: str) -> list[tuple[str, int, int]]:
    """Named function bodies of a blanked file: [(name, open brace, close brace)]. A callback passed to a call (a
    `.map`, a transaction, a `then`) has no name of its own and is not a path; a handler a top-level declaration wraps
    (`export const GET = withAuth(async (req) => {`) takes the declaration's name."""
    close_of, stack = {}, []
    for k, c in enumerate(b):
        if c == "{":
            stack.append(k)
        elif c == "}" and stack:
            close_of[stack.pop()] = k
    out = []
    for k, z in close_of.items():
        s0 = max(0, k - 600)
        before = b[s0:k].rstrip()
        if not before or before[-1] in "<:|&,(=[{?":
            continue        # an object type or an object literal, not a body
        arrow = before.endswith("=>")
        head = before[:-2].rstrip() if arrow else before
        p = head.rfind(")")
        rest = head[p + 1:] if p >= 0 else ""
        for _ in range(3):
            rest = re.sub(r"\{[^{}]*\}", "", rest)
        if p < 0 or not re.fullmatch(r"\s*(?::[^;=]*)?", rest):
            m = re.search(r"([\w$]+)\s*$", head) if arrow else None
            nm = ARROW_NAME.search(head[:m.start()]) if m else None
            if nm and (nm.group(1) or nm.group(2) or nm.group(3)) not in KEYWORDS - {"default"}:
                out.append((nm.group(1) or nm.group(2) or nm.group(3), k, z))
            continue
        o = _back_match(b, s0 + p)
        if o < 0:
            continue
        pre = b[max(0, o - 400):o]
        if arrow:
            nm = ARROW_NAME.search(pre)
            name = (nm.group(1) or nm.group(2) or nm.group(3)) if nm else ""
        else:
            nm = FUNC_NAME.search(pre) or METHOD_NAME.search(pre)
            name = nm.group(1) if nm else ""
        if name and (name == "default" or name not in KEYWORDS) and name not in ("if", "for", "while", "switch", "catch", "with"):
            out.append((name, k, z))
    return out


def _guard_start(b: str, starts: list[int], ln: int, floor: int) -> int:
    """The start of the statement whose condition guards the statement on line `ln` (`const x = a.length\n  ? await q
    : []`): the line where the condition begins, so what the condition reads counts as what the statement depends on."""
    j = ln
    while j > 1 and ln - j < 12 and starts[j - 2] >= floor:
        here = b[starts[j - 1]:starts[j] if j < len(starts) else len(b)]
        above = b[starts[j - 2]:starts[j - 1]].rstrip()
        if not (CONT.match(here) or re.search(r"(?:[=?:(,]|&&|\|\||\?\?)$", above)):
            break
        j -= 1
    return starts[j - 1]


class Fn:
    """One function body: its steps in order, with what each depends on."""

    def __init__(self, b: str, start: int, end: int):
        self.b, self.start, self.end = b, start, end
        self.blocks = _blocks(b, start, end)

    single = False

    def allowed(self, off: int) -> tuple[bool, list[str], bool]:
        """(a member may sit here, the `if` conditions around it (a braceless `if` last), inside an else or catch)."""
        conds, odd = [], False
        self.single = False
        for kind, _o, cond in _stack_at(self.blocks, off):
            if kind == "if":
                conds.append(cond)
            elif kind in ("try",):
                continue
            elif kind in ("else", "catch", "finally"):
                odd = True
            elif kind == "obj" or (kind == "paren" and cond not in BATCHED):
                continue        # `{ a: await x(), b: await y() }`, `f(await x(), await y())`: awaited in order
            else:
                return False, conds, odd
        ls = self.b.rfind("\n", 0, off) + 1
        one = re.search(r"\bif\s*\(", self.b[ls:off])
        if one is None and ls > 0:
            # the line above is an `if (...)` or `else` with no brace: this line is its body
            ps = self.b.rfind("\n", 0, ls - 1) + 1
            prev = self.b[ps:ls - 1]
            if not prev.rstrip().endswith(("{", ";", "}")) or re.match(r"\s*(?:\}\s*)?else\b", prev):
                one = re.match(r"\s*(?:\}\s*)?(?:else\s+)?if\s*\(", prev)
                if one:
                    ls = ps
                elif re.match(r"\s*(?:\}\s*)?else\s*$", prev):
                    odd = True
        if one:
            o = ls + one.end() - 1
            e = _match(self.b, o)
            if e > 0:
                conds.append((o + 1, e))
                self.single = True
        return True, conds, odd


def analyse(b: str, start: int, end: int, steps: list[dict]) -> dict:
    """Order the steps (each {off, span: (a, z), depth, write}) and give each its `deps`; the function's N and M."""
    fn = Fn(b, start, end)
    events = []
    for i, st in enumerate(steps):
        events.append((st["off"], 1, "step", i))
    for m in DECL.finditer(b, start, end):
        k = m.end()
        if k < end and b[k] in "{[":
            z = _match(b, k)
            if z < 0:
                continue
            pat, k2 = b[k:z + 1], z + 1
        else:
            w = re.match(r"[A-Za-z_$][\w$]*", b[k:end])
            if not w:
                continue
            pat, k2 = w.group(0), k + w.end()
        eq = re.match(r"\s*(?::[^=;\n]*?)?=(?![=>])", b[k2:end])
        if not eq:
            continue
        a = k2 + eq.end()
        z = _stmt_end(b, a, end)
        events.append((z, 2, "assign", (_pattern_names(pat), a, z, True, m.start())))
    for m in ASSIGN.finditer(b, start, end):
        if re.search(r"(?:const|let|var)\s+$", b[max(start, m.start() - 8):m.start()]) or b[m.start() - 1:m.start()] in ("{", ","):
            continue
        a = m.end()
        z = _stmt_end(b, a, end)
        events.append((z, 2, "assign", ({m.group(1)}, a, z, False, m.start())))
    for m in MUTATE.finditer(b, start, end):
        o = b.find("(", m.end() - 1)
        z = _match(b, o)
        if z > 0:
            events.append((z, 2, "assign", ({m.group(1)}, o, z, False, m.start())))
    for m in FOR_OF.finditer(b, start, end):
        o = b.rfind("(", m.start(), m.end())
        z = _match(b, o)
        if z > 0:
            events.append((z, 2, "assign", (_pattern_names(m.group(1)), m.end(), z, True, m.start())))
    for m in EXIT.finditer(b, start, end):
        events.append((_stmt_end(b, m.start(), end), 0, "exit", m.start()))
    for m in BARE_CALL.finditer(b, start, end):
        if m.group(1) not in KEYWORDS and m.group(1) not in ("if", "for", "while", "switch", "catch"):
            events.append((_stmt_end(b, m.start(1), end), 0, "maybe_exit", m.start(1)))
    events.sort(key=lambda e: (e[0], e[1]))
    # the innermost `if` or `else` block an exit sits in at its own level: what is read there is on a path that ends there
    exiting = set()
    for off, _p, what, _x in events:
        if what != "exit":
            continue
        ok, _c, _odd = fn.allowed(_x)
        inner = [o for k, o, _c in _stack_at(fn.blocks, _x) if k in ("if", "else")]
        if ok and inner and not fn.single:
            exiting.add(inner[-1])
    var: dict[str, set] = {}
    prepared: set[str] = set()
    control: set = set()
    barrier: set = set()
    done_steps: list[int] = []
    stopped = False

    def uses(a, z):
        got = set()
        for w in _names(b[a:z]):
            got |= var.get(w, set())
        return got

    def cond_deps(conds):
        """What the conditions read: variables, and statements awaited inside them (`if (!(await find(id))) return`)."""
        got = set()
        for a, z in conds:
            got |= uses(a, z) | {i for i in done_steps if a <= steps[i]["at"] < z}
        return got

    for off, _pri, what, x in events:
        if stopped:
            if what == "step":
                steps[x]["skip"] = "after an exit"
            continue
        ok, conds, odd = fn.allowed(x if what == "exit" else off)
        if what == "maybe_exit":
            if ok and (conds or odd):
                control |= cond_deps(conds) | (set(done_steps) if odd else set())
        elif what == "exit":
            if not ok:
                continue        # a callback's or a loop's own return
            if not conds and not odd:
                stopped = True  # the function ends here on every path
                continue
            control |= cond_deps(conds) | (set(done_steps) if odd else set())
        elif what == "assign":
            names, a, z, _decl, s0 = x
            inside = {i for i, st in enumerate(steps) if s0 <= st["off"] < z and i in done_steps}
            d = uses(a, z) | inside | cond_deps(conds) | control
            for n in names:
                var[n] = (var.get(n, set()) | d) if not _decl else d
            if any(steps[i]["write"] and not steps[i].get("awaited", True) for i in inside) or _names(b[a:z]) & prepared:
                prepared.update(names)      # a write prepared here and run later (`db.batch([removal])`)
        else:
            st = steps[x]
            if not ok or odd or not st.get("awaited", True) or any(o in exiting for _k, o, _c in _stack_at(fn.blocks, off)):
                if st["write"]:
                    # not on this path, or not in series: still nothing moves across a write
                    st.update(depth=0, hidden=True, deps=set(done_steps), level=0)
                    done_steps.append(x)
                    barrier = {x}
                else:
                    st["skip"] = "in a loop, a callback, an else, a catch, a branch that returns or a call's arguments"
                continue
            d = uses(*st["span"]) | cond_deps(conds) | control | barrier
            if not st["write"] and _names(b[st["span"][0]:st["span"][1]]) & prepared:
                st["write"] = True          # it runs a prepared write
            if st["write"]:
                d |= set(done_steps)
                barrier = {x}
            st["deps"] = d
            st["conditional"] = bool(conds)
            done_steps.append(x)
            if st.get("throws"):
                control |= {x}      # a helper that may throw ends the function there: what follows waits for it
    finish: dict[int, int] = {}
    for i in done_steps:
        st = steps[i]
        st["level"] = max((finish[j] for j in st["deps"] if j in finish), default=0)
        finish[i] = st["level"] + st["depth"]
    members = [i for i in done_steps if not steps[i].get("hidden")]
    n = sum(steps[i]["depth"] for i in members)
    m = max(finish.values(), default=0)
    return {"members": members, "n": n, "m": m}


# --------------------------------------------------------------------------- plans

def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    sites = [s for s in inventory.get("call_sites") or [] if s.get("language") in ("typescript", "javascript")
             and not s.get("is_test") and s.get("role") not in ("migration", "test", "script") and s.get("file", "").endswith(SRC_EXT)]
    if root is None or not sites:
        return []
    if engine:
        sites = [s for s in sites if (s.get("engine") or engine) == engine]
    drivers = project_drivers(root, inventory)
    if not drivers:
        return []
    root = Path(root)
    by_fn: dict[tuple, list[dict]] = {}
    for s in sites:
        if s.get("symbol"):
            by_fn.setdefault((s["file"], s["symbol"]), []).append(s)
    names: dict[str, list[tuple]] = {}
    for key in by_fn:
        names.setdefault(short(key[1]), []).append(key)
    texts: dict[str, tuple] = {}

    def text_of(file):
        if file not in texts:
            try:
                raw = (root / file).read_text(errors="replace")
            except OSError:
                raw = ""
            b = blank(raw)
            starts = [0] + [k + 1 for k, c in enumerate(b) if c == "\n"]
            texts[file] = (raw, b, starts)
        return texts[file]

    fns_of: dict[str, list] = {}

    def body_of(file, sym, first_line):
        """The innermost named function `sym` around the line (its body after the brace)."""
        _raw, b, starts = text_of(file)
        if not b or first_line < 1 or first_line > len(starts):
            return None
        if file not in fns_of:
            fns_of[file] = functions(b)
        at = starts[first_line - 1]
        got = [(o, z) for name, o, z in fns_of[file] if name == short(sym) and o < at <= z]
        if not got:
            return None
        o, z = max(got)
        return b, o + 1, z, starts

    def own_steps(file, sym, ss, returned_ok):
        got = body_of(file, sym, min(int(s.get("line") or 0) for s in ss))
        if got is None:
            return None
        b, o, z, starts = got
        return b, o, z, starts, site_steps(b, o, z, starts, ss, returned_ok)

    def site_steps(b, o, z, starts, ss, returned_ok):
        steps = []
        lines_seen = set()
        for s in sorted(ss, key=lambda s: (int(s.get("line") or 0), not (s.get("statement") in WRITES or s.get("writes")))):
            ln = int(s.get("line") or 0)
            if ln in lines_seen:
                continue        # the arms of one statement (a ternary, a fragment): one round trip
            lines_seen.add(ln)
            if not (1 <= ln <= len(starts)) or not (o <= starts[ln - 1] < z):
                continue
            line = b[starts[ln - 1]:starts[ln] if ln < len(starts) else len(b)]
            prev = b[starts[ln - 2]:starts[ln - 1]].rstrip() if ln > 1 else ""
            aw = re.search(r"\bawait\b", line)
            write = s.get("statement") in WRITES or bool(s.get("writes"))
            awaited = aw is not None or prev.endswith("await") or bool(returned_ok and re.search(r"\breturn\b", line))
            if not awaited and not write:
                continue
            if line.lstrip().startswith(":") and steps and b[steps[-1]["off"]:steps[-1]["off"] + 1] == "?":
                continue        # the other arm of `c ? await a() : await b()`: one of the two runs
            a = _guard_start(b, starts, ln, o) if aw is None or GUARDED.search(line[:aw.start()]) or CONT.match(line) else \
                starts[ln - 1] + aw.start()
            el = max(int(s.get("end_line") or ln), ln)
            zz = starts[el] if el < len(starts) else len(b)
            steps.append({"off": starts[ln - 1] + len(line) - len(line.lstrip()), "span": (a, min(zz, z)), "depth": 1,
                          "at": starts[ln - 1] + (aw.start() if aw else 0),
                          "write": write, "awaited": awaited, "site": s,
                          "remote": driver_of(s, drivers, engine)})
        return steps

    callee_cache: dict[tuple, tuple] = {}
    write_cache: dict[tuple, bool] = {}

    def resolve(name, file):
        keys = [k for k in names.get(name, []) if k[0] == file] or (names[name] if len(names.get(name, [])) == 1 else [])
        return keys[0] if keys else None

    def writes_of(key) -> bool:
        """The function writes, itself or through any function with statements it calls (at any depth)."""
        if key not in write_cache:
            write_cache[key] = False        # a cycle reads as no write until it is known
            ss = by_fn.get(key) or []
            w = any(s.get("statement") in WRITES or s.get("writes") for s in ss)
            got = body_of(key[0], key[1], min(int(s.get("line") or 0) for s in ss)) if ss and not w else None
            if got is not None:
                b, o, z, _starts = got
                for m in ANY_CALL.finditer(b, o, z):
                    k = resolve(m.group(1), key[0])
                    if k is not None and k != key and writes_of(k):
                        w = True
                        break
            write_cache[key] = w
        return write_cache[key]

    def callee(key):
        """(statements in series as written, writes) of a function awaited from a path."""
        if key not in callee_cache:
            got = own_steps(key[0], key[1], by_fn[key], True)
            if got is None:
                callee_cache[key] = (0, False, "", False)
            else:
                b, o, z, starts, steps = got
                members = [steps[i] for i in analyse(b, o, z, steps)["members"]]
                rem = [st["remote"] for st in members if st["remote"]]
                callee_cache[key] = (len(members), writes_of(key),
                                     rem[0] if rem and len(rem) == len(members) else "", bool(THROWS.search(b, o, z)))
        return callee_cache[key]

    def line_of(st, steps):
        return int(st["site"]["line"]) if st.get("site") else st["call"]["line"]

    def plan_of(file, sym, b, o, z, starts, steps, http_entry) -> dict | None:
        held = [st["span"] for st in steps]
        for m in CALL.finditer(b, o, z):
            ls = b.rfind("\n", 0, m.start()) + 1
            if any(a <= m.start() < zz for a, zz in held) or re.search(r"\?(?![.?])[^,{};]*\bawait\b[^,{};]*:\s*$", b[ls:m.start()]):
                continue
            k = resolve(m.group(1), file)
            if k is None or (k[0] == file and short(k[1]) == sym):
                continue
            depth, writes, remote, throws = callee(k)
            if not depth and not writes:
                continue
            pz = _match(b, b.find("(", m.end() - 1))
            ls = b.rfind("\n", 0, m.start()) + 1
            steps.append({"off": ls + len(b[ls:m.start()]) - len(b[ls:m.start()].lstrip()),
                          "span": (_guard_start(b, starts, b.count("\n", 0, m.start()) + 1, o) if GUARDED.search(b[ls:m.start()]) or CONT.match(b[ls:m.start()])
                                   else m.start(), pz if pz > 0 else m.end()), "at": m.start(), "depth": max(depth, 1), "write": writes,
                          "remote": remote, "throws": throws,
                          "call": {"fn": k[1], "file": k[0], "line": b.count("\n", 0, m.start()) + 1}})
        steps.sort(key=lambda st: st["off"])
        # a statement on a local driver is no round trip worth counting; a write there still holds the order
        steps = [st for st in steps if st["remote"] or st["write"]]
        if len([st for st in steps if not st["write"]]) < 2:
            return None
        res = analyse(b, o, z, steps)
        n, m = res["n"], res["m"]
        members = [steps[i] for i in res["members"]]
        if not members or m >= n or not all(st["remote"] for st in members if not st["write"]):
            return None
        # the sites the path reaches: its own, else the first statement of each function it awaits
        sites_in = [st["site"] for st in members if st.get("site")] or \
            [by_fn[(st["call"]["file"], st["call"]["fn"])][0] for st in members if st.get("call")]
        path, why = "", ""
        for s in sites_in:
            path, why = _hot(s, cfg)
            if path:
                break
        # the group: the most statements that start together; two are enough where the function serves a request itself
        # or runs on every request (middleware)
        levels: dict[int, int] = {}
        for st in members:
            if not st["write"]:
                levels[st["level"]] = levels.get(st["level"], 0) + 1
        group = max(levels.values(), default=0)
        entry = http_entry or any(o.get("kind") == "http" and int(o.get("hops") or 0) == 0 for s in sites_in if s.get("file") == file
                                  for o in s.get("origins") or [])
        if group < int(cfg.get("series_min_statements") or 3) and not (group >= 2 and (entry or path == "every_request")):
            return None
        places = []
        for st in members:
            after = sorted(line_of(steps[j], steps) for j in st["deps"])
            if st.get("site"):
                s = st["site"]
                places.append({"file": s.get("file"), "line": s.get("line"), "site_id": s.get("id"), "level": st["level"],
                               "sql": re.sub(r"\s+", " ", s.get("sql") or "")[:200], "write": st["write"], "after": after})
            else:
                places.append({"file": file, "line": st["call"]["line"], "call": short(st["call"]["fn"]), "statements": st["depth"],
                               "level": st["level"], "write": st["write"], "after": after})
        first = min((st for st in members if not st["write"]), key=lambda st: line_of(st, steps))
        site = first.get("site") or by_fn[(first["call"]["file"], first["call"]["fn"])][0]
        ms = float(cfg.get("series_request_ms") or 0)
        return {"rule": "series", "file": file, "line": line_of(first, steps), "symbol": sym, "site_id": site.get("id"),
                "engine": site.get("engine") or engine, "tables": [], "column": "", "places": places[:20],
                "statements": n, "in_series": m, "round_trips": [n, m], "together": group,
                "driver": next((st["remote"] for st in members if st["remote"]), ""), "path": path, "path_why": why,
                "request_ms": ms, "saved_ms_estimate": round((n - m) * ms, 1)}

    # every named function of a file that holds statements or serves a route: a handler that only awaits helpers
    # (`return { a: await readA(id), b: await readB(id) }`) is a path too
    by_file: dict[str, list[dict]] = {}
    for s in sites:
        by_file.setdefault(s["file"], []).append(s)
    entries = {(e.get("file"), e.get("symbol") or "default") for e in inventory.get("entry_points") or [] if e.get("kind") == "http"}
    route = {e.get("file"): e.get("name") for e in inventory.get("entry_points") or [] if e.get("kind") == "http" and not e.get("symbol")}
    out = []
    for file in sorted(set(by_file) | {f for f, _s in entries if str(f or "").endswith(SRC_EXT)}):
        _raw, b, starts = text_of(file)
        if "await" not in b:
            continue
        if file not in fns_of:
            fns_of[file] = functions(b)
        for sym, o, z in fns_of[file]:
            if b.count("await", o, z) < 2:
                continue
            ss = [s for s in by_file.get(file, []) if 1 <= int(s.get("line") or 0) <= len(starts) and o < starts[int(s["line"]) - 1] < z]
            got = plan_of(file, route.get(file, sym) if sym == "default" else sym, b, o + 1, z, starts, site_steps(b, o + 1, z, starts, ss, False),
                          (file, sym) in entries)
            if got:
                out.append(got)
    return out


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    return {"skip": "bench_not_run"}       # never measured: the plan's outcome stands without a run


NO_SANDBOX = True


def outcome(plan: dict, r: dict) -> dict:
    n, m, ms = plan.get("statements"), plan.get("in_series"), plan.get("request_ms") or 0
    est = f"; about {plan.get('saved_ms_estimate'):g} ms less per call at an assumed {ms:g} ms per request (an estimate, not measured)" if ms else ""
    return done("good_practice", round_trips=[n, m], places=plan.get("places") or [], driver=plan.get("driver") or "",
                path=plan.get("path") or "", path_why=plan.get("path_why") or "", request_ms=ms,
                saved_ms_estimate=plan.get("saved_ms_estimate"),
                good_practice={"words": f"round trips in series {n} -> {m}: the same statements, sent together{est}"})


def fix_words(driver: str) -> str:
    return ("await the statements that do not depend on each other together: `const [a, b] = await Promise.all([q1, q2])`; "
            "on Drizzle over Neon HTTP, D1 or libSQL `db.batch([q1, q2])` sends them as one request")
