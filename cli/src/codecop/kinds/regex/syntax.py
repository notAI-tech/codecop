"""A small regex parser for the five flavors CodeCop reads (Python `re`, JavaScript, Java, Go `regexp`, Rust `regex`), the
static check for super-linear structure, the strings a pattern matches (shortest sample, random members for the corpus),
and the rule-made rewrites. Pure Python, no dependency.

The parser keeps each node's span in the pattern text, so a rewrite is a text edit of the developer's own pattern (a
possessive `+` after one quantifier, a lookbehind guard in front, `(?-u:\\b)` for `\\b`), never a re-printed pattern.

The static check is a gate, not the verdict: it names the repeats that can backtrack super-linearly and, for each, a
few attack families (prefix + pump * n + suffix). The engine itself decides (harness.py): a family that does not grow on
the pattern's own engine is no finding.
"""

from __future__ import annotations

import random
import unicodedata
from dataclasses import dataclass, field

FLAVORS = ("python", "js", "java", "go", "rust")
INF = None

# The characters a char set is evaluated on: ASCII and a few that tell the flavors apart (a letter with an accent, a
# Greek, Cyrillic and CJK letter, an Arabic digit, a superscript digit, non-breaking and other spaces, a line separator,
# an emoji). A pattern's own literal characters are added per pattern.
BASE_UNIVERSE = tuple(chr(i) for i in range(128)) + ("é", "ß", "λ", "Ж", "中", "٣", "²", "\u00a0", "\u2028", "\u3000", "\u0085", "😀")


class Unsupported(ValueError):
    """The pattern uses syntax this parser does not read (or is not a valid pattern)."""


# --- char sets ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CharSet:
    """A set of characters as items (a char, a range, a named class) and a negation; evaluated on a universe."""
    items: tuple = ()
    negated: bool = False
    icase: bool = False
    flavor: str = "python"
    ascii: bool = False         # \w \d \s are ASCII-only (Python re.ASCII, Rust (?-u), and JS/Java/Go by default)
    dotall: bool = False

    def contains(self, c: str) -> bool:
        cands = {x for x in (c, c.lower(), c.upper()) if len(x) == 1} if self.icase else {c}
        hit = any(_item_has(it, x, self) for it in self.items for x in cands)
        return hit != self.negated

    def chars(self, universe) -> frozenset:
        return frozenset(c for c in universe if self.contains(c))


def _class_has(name: str, c: str, cs: CharSet) -> bool:
    ascii_only = cs.ascii or cs.flavor in ("js", "java", "go")
    if name == "d":
        return "0" <= c <= "9" if ascii_only else c.isdecimal()
    if name == "w":
        if ascii_only:
            return c.isascii() and (c.isalnum() or c == "_")
        return c.isalnum() or c == "_"
    if name == "s":
        if cs.flavor == "java" or (cs.ascii and cs.flavor != "js"):
            return c in " \t\n\x0b\f\r"
        if cs.flavor == "go":
            return c in " \t\n\f\r"
        return c.isspace() or c == "\ufeff" and cs.flavor == "js"
    if name == "any":
        if cs.dotall:
            return True
        if cs.flavor in ("js", "java"):
            return c not in "\n\r\u2028\u2029" + ("\u0085" if cs.flavor == "java" else "")
        return c != "\n"
    if name.startswith("p:"):
        return _prop_has(name[2:], c)
    if name.startswith("posix:"):
        return _posix_has(name[6:], c)
    return False


def _item_has(it, c: str, cs: CharSet) -> bool:
    kind = it[0]
    if kind == "ch":
        return c == it[1]
    if kind == "range":
        return it[1] <= c <= it[2]
    if kind == "cls":
        return _class_has(it[1], c, cs) != it[2]
    if kind == "set":            # a nested class (Java/Rust [a[b]], intersections are read as unions: approximate)
        return it[1].contains(c)
    return False


def _prop_has(prop: str, c: str) -> bool:
    p = prop.replace("_", "").replace(" ", "").lower()
    neg = False
    if p.startswith("^"):
        neg, p = True, p[1:]
    for pre in ("is", "in", "general_category=", "gc=", "script=", "sc="):
        if p.startswith(pre) and len(p) > len(pre):
            p = p[len(pre):]
    cat = unicodedata.category(c)
    table = {"l": cat.startswith("L"), "letter": cat.startswith("L"), "alpha": c.isalpha(), "alphabetic": c.isalpha(),
             "lu": cat == "Lu", "upper": c.isupper(), "uppercase": c.isupper(), "uppercaseletter": cat == "Lu",
             "ll": cat == "Ll", "lower": c.islower(), "lowercase": c.islower(), "lowercaseletter": cat == "Ll",
             "n": cat.startswith("N"), "number": cat.startswith("N"), "nd": cat == "Nd", "digit": cat == "Nd",
             "p": cat.startswith("P"), "punct": cat.startswith("P"), "punctuation": cat.startswith("P"),
             "s": cat.startswith("S"), "symbol": cat.startswith("S"), "z": cat.startswith("Z"), "separator": cat.startswith("Z"),
             "space": c.isspace(), "whitespace": c.isspace(), "m": cat.startswith("M"), "mark": cat.startswith("M"),
             "c": cat.startswith("C"), "cc": cat == "Cc", "cntrl": cat == "Cc", "ascii": c.isascii(), "any": True,
             "alnum": c.isalnum(), "word": c.isalnum() or c == "_",
             "latin": c.isalpha() and (c.isascii() or "LATIN" in unicodedata.name(c, "")),
             "greek": "GREEK" in unicodedata.name(c, ""), "cyrillic": "CYRILLIC" in unicodedata.name(c, ""),
             "han": "CJK" in unicodedata.name(c, ""), "arabic": "ARABIC" in unicodedata.name(c, ""),
             "emoji": ord(c) >= 0x1F000, "extendedpictographic": ord(c) >= 0x1F000}
    if p in table:
        return table[p] != neg
    if len(p) <= 2:
        return cat.lower().startswith(p) != neg
    return (not c.isascii() and c.isalpha()) != neg      # a script or block this table does not know: non-ASCII letters


def _posix_has(name: str, c: str) -> bool:
    return {"alpha": c.isascii() and c.isalpha(), "digit": "0" <= c <= "9", "alnum": c.isascii() and c.isalnum(),
            "upper": "A" <= c <= "Z", "lower": "a" <= c <= "z", "space": c in " \t\n\r\f\v", "blank": c in " \t",
            "punct": c.isascii() and c.isprintable() and not c.isalnum() and c != " ", "word": c.isascii() and (c.isalnum() or c == "_"),
            "xdigit": c in "0123456789abcdefABCDEF", "cntrl": ord(c) < 32 or ord(c) == 127, "print": c.isascii() and c.isprintable(),
            "graph": c.isascii() and c.isprintable() and c != " ", "ascii": c.isascii()}.get(name, False)


# --- the tree ----------------------------------------------------------------------------------------------------------

@dataclass(eq=False)
class Node:
    kind: str                       # char seq alt rep group look anchor backref empty
    span: tuple = (0, 0)            # [start, end) in the pattern text
    cs: CharSet | None = None       # char
    items: list = field(default_factory=list)   # seq, alt
    item: "Node | None" = None      # rep, group, look
    lo: int = 0                     # rep
    hi: int | None = None           # rep: None = unbounded
    greedy: bool = True
    possessive: bool = False
    qspan: tuple = (0, 0)           # rep: the quantifier's span (`+`, `{2,}`, `*?`)
    cap: int | None = None          # group: its number when capturing
    name: str = ""                  # group name, anchor name, backref target
    atomic: bool = False
    ahead: bool = True              # look
    neg: bool = False               # look


@dataclass
class Parsed:
    pattern: str
    flavor: str
    root: Node
    groups: int
    flags: dict
    universe: tuple

    def walk(self):
        return walk(self.root)


def walk(n: Node):
    stack = [n]
    while stack:
        x = stack.pop()
        yield x
        if x.item is not None:
            stack.append(x.item)
        stack.extend(reversed(x.items))


class _Parser:
    def __init__(self, text: str, flavor: str, flags: dict):
        self.t, self.i, self.flavor = text, 0, flavor
        self.flags = dict(flags)
        self.groups = 0
        self.literals: set[str] = set()

    # helpers
    def peek(self, k: int = 0) -> str:
        j = self.i + k
        return self.t[j] if j < len(self.t) else ""

    def eat(self, s: str) -> bool:
        if self.t.startswith(s, self.i):
            self.i += len(s)
            return True
        return False

    def cset(self, items, negated=False) -> CharSet:
        f = self.flags
        return CharSet(tuple(items), negated, bool(f.get("i")), self.flavor, bool(f.get("a")), bool(f.get("s")))

    def skip_ws(self):
        if not self.flags.get("x"):
            return
        while self.i < len(self.t):
            c = self.t[self.i]
            if c in " \t\n\r\f\v":
                self.i += 1
            elif c == "#":
                while self.i < len(self.t) and self.t[self.i] != "\n":
                    self.i += 1
            else:
                break

    # grammar
    def parse(self) -> Node:
        n = self.alt()
        if self.i < len(self.t):
            raise Unsupported(f"unbalanced ) at {self.i}")
        return n

    def alt(self) -> Node:
        start = self.i
        branches = [self.seq()]
        while self.peek() == "|":
            self.i += 1
            branches.append(self.seq())
        if len(branches) == 1:
            return branches[0]
        return Node("alt", (start, self.i), items=branches)

    def seq(self) -> Node:
        start = self.i
        items = []
        while True:
            self.skip_ws()
            c = self.peek()
            if c == "" or c == "|" or c == ")":
                break
            atom = self.atom()
            if atom is None:
                continue
            atom = self.quant(atom)
            items.append(atom)
        if len(items) == 1:
            return items[0]
        return Node("seq", (start, self.i), items=items)

    def quant(self, atom: Node) -> Node:
        while True:
            self.skip_ws()
            qs = self.i
            c = self.peek()
            lo, hi = None, None
            if c == "*":
                lo, hi = 0, INF
                self.i += 1
            elif c == "+":
                lo, hi = 1, INF
                self.i += 1
            elif c == "?":
                lo, hi = 0, 1
                self.i += 1
            elif c == "{":
                got = self.brace()
                if got is None:
                    return atom
                lo, hi = got
            else:
                return atom
            if atom.kind in ("anchor", "look") and self.flavor in ("go", "rust"):
                raise Unsupported("a quantified assertion")
            greedy, possessive = True, False
            if self.peek() == "?":
                greedy = False
                self.i += 1
            elif self.peek() == "+" and self.flavor in ("python", "java"):
                possessive = True
                self.i += 1
            atom = Node("rep", (atom.span[0], self.i), item=atom, lo=lo, hi=hi, greedy=greedy, possessive=possessive, qspan=(qs, self.i))

    def brace(self):
        j = self.i + 1
        k = self.t.find("}", j)
        if k < 0:
            return None
        body = self.t[j:k].replace(" ", "") if self.flavor == "rust" else self.t[j:k]
        if "," in body:
            a, b = body.split(",", 1)
            if not (a.isdigit() or (a == "" and self.flavor in ("python", "rust"))) or not (b.isdigit() or b == ""):
                return None
            lo, hi = int(a or 0), (int(b) if b else INF)
        elif body.isdigit():
            lo = hi = int(body)
        else:
            return None
        self.i = k + 1
        return lo, hi

    def atom(self) -> Node | None:
        start = self.i
        c = self.peek()
        if c == "(":
            return self.group()
        if c == "[":
            cs = self.char_class()
            return Node("char", (start, self.i), cs=cs)
        if c == ".":
            self.i += 1
            return Node("char", (start, self.i), cs=self.cset([("cls", "any", False)]))
        if c == "^":
            self.i += 1
            return Node("anchor", (start, self.i), name="bol" if self.flags.get("m") else "start")
        if c == "$":
            self.i += 1
            return Node("anchor", (start, self.i), name="eol" if self.flags.get("m") else "end")
        if c == "\\":
            return self.escape()
        if c in "*+?" or (c == "{" and self.flavor in ("go", "rust", "java", "python") and self.brace_like()):
            raise Unsupported(f"nothing to repeat at {self.i}")
        self.i += 1
        self.literals.add(c)
        return Node("char", (start, self.i), cs=self.cset([("ch", c)]))

    def brace_like(self) -> bool:
        save = self.i
        got = self.brace()
        self.i = save
        return got is not None

    def group(self) -> Node:
        start = self.i
        self.i += 1
        saved = dict(self.flags)
        cap, name, atomic, look = None, "", False, None
        if self.eat("?"):
            c = self.peek()
            if c == ":":
                self.i += 1
            elif c == ">":
                self.i += 1
                atomic = True
            elif c == "#":
                k = self.t.find(")", self.i)
                if k < 0:
                    raise Unsupported("unterminated comment")
                self.i = k + 1
                return None
            elif c in "=!":
                self.i += 1
                look = (True, c == "!")
            elif c == "<" and self.peek(1) in "=!":
                look = (False, self.peek(1) == "!")
                self.i += 2
            elif c == "P" and self.peek(1) == "<" or c == "<" or c == "'":
                if c == "P":
                    self.i += 1
                close = ">" if self.peek() == "<" else "'"
                self.i += 1
                k = self.t.find(close, self.i)
                if k < 0:
                    raise Unsupported("unterminated group name")
                name = self.t[self.i:k]
                self.i = k + 1
                self.groups += 1
                cap = self.groups
            elif c == "P" and self.peek(1) == "=":
                k = self.t.find(")", self.i)
                if k < 0:
                    raise Unsupported("unterminated backreference")
                ref = self.t[self.i + 2:k]
                self.i = k + 1
                return Node("backref", (start, self.i), name=ref)
            else:
                # inline flags: (?i) (?i:...) (?-u:...) (?ims-x)
                j = self.i
                on = True
                changes = {}
                while j < len(self.t) and self.t[j] not in ":)":
                    ch = self.t[j]
                    if ch == "-":
                        on = False
                    elif ch in "imsxuaULR":
                        key = {"u": "U", "U": "ungreedy"}.get(ch, ch)
                        if ch == "u":
                            changes["a"] = not on
                        elif ch in "imsxa":
                            changes[ch] = on
                    else:
                        raise Unsupported(f"group syntax (?{ch}")
                    j += 1
                if j >= len(self.t):
                    raise Unsupported("unterminated flags")
                if self.t[j] == ")":
                    self.flags.update(changes)       # applies to the rest of the enclosing group
                    self.i = j + 1
                    return None
                self.flags.update(changes)
                self.i = j + 1
                body = self.alt()
                if not self.eat(")"):
                    raise Unsupported("missing )")
                self.flags = saved
                return Node("group", (start, self.i), item=body)
        else:
            self.groups += 1
            cap = self.groups
        body = self.alt()
        if not self.eat(")"):
            raise Unsupported("missing )")
        self.flags = saved
        if look is not None:
            return Node("look", (start, self.i), item=body, ahead=look[0], neg=look[1])
        return Node("group", (start, self.i), item=body, cap=cap, name=name, atomic=atomic)

    def escape(self) -> Node:
        start = self.i
        self.i += 1
        c = self.peek()
        if c == "":
            raise Unsupported("trailing backslash")
        self.i += 1
        if c in "dwsDWS":
            return Node("char", (start, self.i), cs=self.cset([("cls", c.lower(), c.isupper())]))
        if c in "bB":
            return Node("anchor", (start, self.i), name="wordb" if c == "b" else "nwordb")
        if c == "A":
            return Node("anchor", (start, self.i), name="start")
        if c in "zZ":
            return Node("anchor", (start, self.i), name="end" if (c == "z" or self.flavor == "python") else "endnl")
        if c == "G":
            return Node("anchor", (start, self.i), name="start")
        if c in "pP" and self.flavor != "python":
            prop = self.prop()
            return Node("char", (start, self.i), cs=self.cset([("cls", "p:" + prop, c == "P")]))
        if c.isdigit() and c != "0":
            j = self.i
            while j < len(self.t) and self.t[j].isdigit():
                j += 1
            ref = self.t[self.i - 1:j]
            self.i = j
            if self.flavor in ("go", "rust"):
                raise Unsupported("backreferences")
            return Node("backref", (start, self.i), name=ref)
        if c == "k" and self.peek() in "<{'":
            close = {"<": ">", "{": "}", "'": "'"}[self.peek()]
            k = self.t.find(close, self.i + 1)
            ref = self.t[self.i + 1:k]
            self.i = k + 1
            return Node("backref", (start, self.i), name=ref)
        ch = self.char_escape(c)
        self.literals.add(ch)
        return Node("char", (start, self.i), cs=self.cset([("ch", ch)]))

    def prop(self) -> str:
        if self.peek() == "{":
            k = self.t.find("}", self.i)
            if k < 0:
                raise Unsupported("unterminated property")
            p = self.t[self.i + 1:k]
            self.i = k + 1
            return p
        p = self.peek()
        self.i += 1
        return p

    def char_escape(self, c: str) -> str:
        simple = {"n": "\n", "t": "\t", "r": "\r", "f": "\f", "v": "\v", "a": "\a", "e": "\x1b", "0": "\0"}
        if c in simple and not (c == "0" and self.peek().isdigit() and self.flavor == "python"):
            return simple[c]
        if c == "x":
            if self.peek() == "{":
                k = self.t.find("}", self.i)
                v = self.t[self.i + 1:k]
                self.i = k + 1
                return chr(int(v, 16))
            v = self.t[self.i:self.i + 2]
            self.i += 2
            return chr(int(v, 16))
        if c == "u":
            if self.peek() == "{":
                k = self.t.find("}", self.i)
                v = self.t[self.i + 1:k]
                self.i = k + 1
                return chr(int(v, 16))
            v = self.t[self.i:self.i + 4]
            self.i += 4
            return chr(int(v, 16))
        if c == "U" and self.flavor in ("python", "rust"):
            v = self.t[self.i:self.i + 8]
            self.i += 8
            return chr(int(v, 16))
        if c == "c" and self.flavor in ("js", "java"):
            v = self.peek()
            self.i += 1
            return chr(ord(v.upper()) ^ 64)
        if c == "N" and self.peek() == "{":
            k = self.t.find("}", self.i)
            name = self.t[self.i + 1:k]
            self.i = k + 1
            try:
                return unicodedata.lookup(name)
            except KeyError:
                raise Unsupported(f"unknown character name {name}") from None
        if c == "0":
            j = self.i
            while j < len(self.t) and j < self.i + 2 and self.t[j] in "01234567":
                j += 1
            v = self.t[self.i - 1:j]
            self.i = j
            return chr(int(v, 8))
        if c.isalnum() and c not in "_":
            raise Unsupported(f"escape \\{c}")
        return c

    def char_class(self) -> CharSet:
        self.i += 1
        negated = self.eat("^")
        items = []
        first = True
        while True:
            c = self.peek()
            if c == "":
                raise Unsupported("unterminated [")
            if c == "]" and not (first and self.flavor in ("python", "go", "rust", "java")):
                self.i += 1
                break
            first = False
            if c == "[" and self.peek(1) == ":":
                k = self.t.find(":]", self.i)
                if k > 0 and self.flavor in ("go", "rust"):
                    name = self.t[self.i + 2:k]
                    neg = name.startswith("^")
                    items.append(("cls", "posix:" + name.lstrip("^"), neg))
                    self.i = k + 2
                    continue
            if c == "[" and self.flavor in ("java", "rust"):
                sub = self.char_class()
                items.append(("set", sub))
                continue
            if self.t.startswith("&&", self.i) and self.flavor in ("java", "rust"):
                self.i += 2       # intersection: read as union (an over-approximation of the class)
                continue
            if self.t.startswith("--", self.i) and self.flavor == "rust" or self.t.startswith("~~", self.i) and self.flavor == "rust":
                self.i += 2
                continue
            lo = self.class_atom(items)
            if lo is None:
                continue
            if self.peek() == "-" and self.peek(1) not in ("]", ""):
                save = self.i
                self.i += 1
                if self.peek() == "\\" and self.peek(1) in "dwsDWSpP":
                    self.i = save
                    items.append(("ch", lo))
                    continue
                hi = self.class_atom(items, want_char=True)
                if hi is None or hi < lo:
                    raise Unsupported("bad range")
                items.append(("range", lo, hi))
                self.literals.update((lo, hi))
            else:
                items.append(("ch", lo))
                self.literals.add(lo)
        return self.cset(items, negated)

    def class_atom(self, items, want_char=False) -> str | None:
        c = self.peek()
        self.i += 1
        if c != "\\":
            return c
        e = self.peek()
        self.i += 1
        if e in "dwsDWS" and not want_char:
            items.append(("cls", e.lower(), e.isupper()))
            return None
        if e in "pP" and self.flavor != "python" and not want_char:
            items.append(("cls", "p:" + self.prop(), e == "P"))
            return None
        if e == "b":
            return "\b"
        return self.char_escape(e)


DEFAULT_FLAGS = {"i": False, "m": False, "s": False, "x": False, "a": False}


def parse(pattern: str, flavor: str = "python", flags: str | dict = "") -> Parsed:
    """The tree of a pattern in a flavor. `flags`: letters (`ims x` and `a` for ASCII) or a dict; Raises Unsupported."""
    if flavor not in FLAVORS:
        raise Unsupported(f"flavor {flavor}")
    fl = dict(DEFAULT_FLAGS)
    if isinstance(flags, dict):
        fl.update(flags)
    else:
        for ch in str(flags or ""):
            if ch in fl:
                fl[ch] = True
    if flavor in ("js", "java", "go"):
        fl["a"] = True if flavor != "js" or not fl.get("u_classes") else fl["a"]
    p = _Parser(pattern, flavor, fl)
    root = p.parse()
    # a leading global inline flag group changes the parse of what follows (handled), and the flags a site reports
    universe = tuple(dict.fromkeys(BASE_UNIVERSE + tuple(sorted(c for c in p.literals if len(c) == 1))))
    return Parsed(pattern, flavor, root, p.groups, p.flags, universe)


# --- facts about nodes ---------------------------------------------------------------------------------------------------

class Facts:
    """nullable, first and last char sets, every char that can be in a match, a shortest sample: memoised per node."""

    def __init__(self, parsed: Parsed):
        self.p = parsed
        self.u = parsed.universe
        self._null: dict[int, bool] = {}
        self._first: dict[int, frozenset] = {}
        self._last: dict[int, frozenset] = {}
        self._chars: dict[int, frozenset] = {}
        self._sample: dict[int, str] = {}

    def nullable(self, n: Node) -> bool:
        k = id(n)
        if k not in self._null:
            if n.kind == "char":
                v = False
            elif n.kind == "seq":
                v = all(self.nullable(x) for x in n.items)
            elif n.kind == "alt":
                v = any(self.nullable(x) for x in n.items)
            elif n.kind == "rep":
                v = n.lo == 0 or self.nullable(n.item)
            elif n.kind == "group":
                v = self.nullable(n.item)
            else:
                v = True        # anchors, lookarounds, backrefs (may be empty), empty
            self._null[k] = v
        return self._null[k]

    def first(self, n: Node) -> frozenset:
        k = id(n)
        if k not in self._first:
            if n.kind == "char":
                v = n.cs.chars(self.u)
            elif n.kind == "seq":
                acc = set()
                for x in n.items:
                    acc |= self.first(x)
                    if not self.nullable(x):
                        break
                v = frozenset(acc)
            elif n.kind == "alt":
                v = frozenset().union(*(self.first(x) for x in n.items))
            elif n.kind in ("rep", "group"):
                v = self.first(n.item) if not (n.kind == "rep" and n.hi == 0) else frozenset()
            else:
                v = frozenset()
            self._first[k] = v
        return self._first[k]

    def last(self, n: Node) -> frozenset:
        k = id(n)
        if k not in self._last:
            if n.kind == "char":
                v = n.cs.chars(self.u)
            elif n.kind == "seq":
                acc = set()
                for x in reversed(n.items):
                    acc |= self.last(x)
                    if not self.nullable(x):
                        break
                v = frozenset(acc)
            elif n.kind == "alt":
                v = frozenset().union(*(self.last(x) for x in n.items))
            elif n.kind in ("rep", "group"):
                v = self.last(n.item)
            else:
                v = frozenset()
            self._last[k] = v
        return self._last[k]

    def chars(self, n: Node) -> frozenset:
        k = id(n)
        if k not in self._chars:
            if n.kind == "char":
                v = n.cs.chars(self.u)
            elif n.kind in ("seq", "alt"):
                v = frozenset().union(*(self.chars(x) for x in n.items)) if n.items else frozenset()
            elif n.kind in ("rep", "group"):
                v = self.chars(n.item)
            else:
                v = frozenset()
            self._chars[k] = v
        return self._chars[k]

    def sample(self, n: Node) -> str:
        """A short string the node matches (lookarounds and anchors give ''); for building attack prefixes."""
        k = id(n)
        if k not in self._sample:
            if n.kind == "char":
                v = pick(n.cs.chars(self.u))
            elif n.kind == "seq":
                v = "".join(self.sample(x) for x in n.items)
            elif n.kind == "alt":
                opts = [self.sample(x) for x in n.items]
                v = min(opts, key=len) if opts else ""
            elif n.kind == "rep":
                v = self.sample(n.item) * n.lo if n.lo <= 64 else self.sample(n.item) * 64
            elif n.kind == "group":
                v = self.sample(n.item)
            else:
                v = ""
            self._sample[k] = v
        return self._sample[k]


# printable picks first: a pump of letters is easier to read in a report than a pump of control characters
_PREFER = "a1 _-.,:;/\\\"'@#()[]{}<>=+*&%$!?|~^`\t\n" + "".join(chr(i) for i in range(32, 127)) + "éλ中"


def pick(chars, avoid: str = "") -> str:
    for c in _PREFER:
        if c in chars and c not in avoid:
            return c
    rest = sorted(c for c in chars if c not in avoid)
    return rest[0] if rest else ""


# --- the static check: super-linear structure -----------------------------------------------------------------------------

@dataclass
class Issue:
    code: str                    # nested_quantifier, overlapping_alternation, adjacent_overlap, search_restart, unicode_boundary
    growth: str                  # exponential | polynomial | constant (the expected shape)
    span: tuple                  # the repeat (or `\b`) in the pattern text
    families: list = field(default_factory=list)    # [{name, prefix, pump, suffix}]
    note: str = ""


UNANCHORED_APIS = {"search", "findall", "finditer", "sub", "subn", "split", "find", "find_iter", "replace", "replace_all",
                   "replaceAll", "replaceFirst", "test", "exec", "match_all", "matchAll", "is_match", "captures",
                   "captures_iter", "FindString", "FindAllString", "FindStringSubmatch", "FindAllStringSubmatch",
                   "MatchString", "ReplaceAllString", "Split", "Matcher.find", "literal", "compile", "new", "Pattern.compile"}
ANCHORED_APIS = {"match"}               # Python re.match: anchored at the start, not the end
FULL_APIS = {"fullmatch", "matches", "String.matches"}


def _fail_chars(avoid: frozenset, universe) -> list[str]:
    out = []
    for c in "!\x00 \n@é#1a_.":
        if c not in avoid and c not in out:
            out.append(c)
        if len(out) >= 3:
            break
    if not out:
        for c in universe:
            if c not in avoid:
                out.append(c)
                break
    return out


def _paths(root: Node):
    """(node, prefix items, continuation items, inside a repeat) for every node: what must match before it in the
    pattern, and what follows it. Alternation branches are walked one at a time."""
    out = []

    def go(n: Node, before: list, after: list, in_rep: bool):
        out.append((n, before, after, in_rep))
        if n.kind == "seq":
            for i, x in enumerate(n.items):
                go(x, before + n.items[:i], n.items[i + 1:] + after, in_rep)
        elif n.kind == "alt":
            for x in n.items:
                go(x, before, after, in_rep)
        elif n.kind == "group":
            go(n.item, before, after, in_rep)
        elif n.kind == "rep":
            go(n.item, before, after, True)
        elif n.kind == "look":
            go(n.item, [], [], in_rep)
    go(root, [], [], False)
    return out


def _seq_items(n: Node) -> list:
    while n.kind == "group" and not n.atomic:
        n = n.item
    return n.items if n.kind == "seq" else [n]


def _alt_items(n: Node) -> list:
    while n.kind == "group" and not n.atomic:
        n = n.item
    return n.items if n.kind == "alt" else []


def analyse(parsed: Parsed, api: str = "search", *, max_families: int = 8) -> list[Issue]:
    """The repeats that can backtrack super-linearly on a backtracking engine (Python, JavaScript, Java), each with
    attack families to measure. On Go and Rust (linear engines) only `unicode_boundary` is reported here; their other
    costs (compile per call, a scan that runs to the end per match) are call-site facts, not pattern facts."""
    f = Facts(parsed)
    U = parsed.universe
    issues: list[Issue] = []
    full = api in FULL_APIS
    anchored_start = api in ANCHORED_APIS or full
    root_items = _seq_items(parsed.root)
    if root_items and root_items[0].kind == "anchor" and root_items[0].name == "start":
        anchored_start = True

    def seq_sample(items) -> str:
        return "".join(f.sample(x) for x in items)

    def must_fail(cont: list) -> bool:
        """Whether what follows can fail (a non-empty requirement, an end anchor, or a full match)."""
        if full:
            return True
        for x in cont:
            if x.kind == "anchor" and x.name in ("end", "endnl", "eol", "wordb", "nwordb"):
                return True
            if x.kind == "look" or x.kind == "backref":
                return True
            if not f.nullable(x):
                return True
        return False

    def cont_first(cont: list) -> frozenset:
        acc = set()
        for x in cont:
            acc |= f.first(x)
            if not f.nullable(x):
                break
        return frozenset(acc)

    def families(prefix: str, pumps: list[str], avoid: frozenset, cont: list) -> list[dict]:
        out = []
        fails = _fail_chars(avoid | cont_first(cont), U)
        if not full and not any(not f.nullable(x) for x in cont) and "" not in fails:
            fails = fails[:2]
        for pump in dict.fromkeys(p for p in pumps if p):
            for sfx in fails[:2] + ([""] if not full else []):
                out.append({"prefix": prefix, "pump": pump, "suffix": sfx})
        return out[:max_families]

    if parsed.flavor in ("python", "js", "java"):
        for n, before, after, in_rep in _paths(parsed.root):
            if n.kind != "rep" or n.possessive or n.hi is not None and n.hi < 16:
                continue
            body = n.item
            if body.kind == "group" and body.atomic:
                continue
            pre = seq_sample(before)
            # 1. ambiguous iterations: the end of one iteration can take the start of the next (nested repeat)
            items = _seq_items(body)
            for idx, s in enumerate(items):
                if s.kind != "rep" or s.hi is not None and s.hi < 16 or s.possessive:
                    continue
                head, tail = items[:idx], items[idx + 1:]
                inner = f.chars(s.item)
                shared = set()
                if all(f.nullable(x) for x in tail):
                    shared |= f.first(body) & inner
                if all(f.nullable(x) for x in head):
                    shared |= f.last(body) & inner
                if shared and must_fail(after):
                    c = pick(shared)
                    it = seq_sample(items[:idx]) + c + seq_sample(items[idx + 1:])
                    issues.append(Issue("nested_quantifier", "exponential", n.span,
                                        families(pre, [c, it, c * 2], frozenset(inner) | f.chars(body), after),
                                        f"{parsed.pattern[s.span[0]:s.span[1]]} inside {parsed.pattern[n.qspan[0]:n.qspan[1]]}"))
                    break
            # 2. overlapping alternation under the repeat
            alts = _alt_items(body)
            done = False
            for i in range(len(alts)):
                for j in range(i + 1, len(alts)):
                    both = f.first(alts[i]) & f.first(alts[j])
                    if both and must_fail(after) and not done:
                        c = pick(both)
                        si, sj = f.sample(alts[i]), f.sample(alts[j])
                        pumps = [c, c * 2] + [s for s in (si, sj) if s and s[0] == c] + [si + sj]
                        issues.append(Issue("overlapping_alternation", "exponential", n.span,
                                            families(pre, pumps, f.chars(body), after),
                                            f"branches {i + 1} and {j + 1} can both start with {c!r}"))
                        done = True
            # 3. two repeats side by side inside the body that can trade characters
            for a_i in range(len(items)):
                a = items[a_i]
                if a.kind != "rep" or a.hi is not None and a.hi < 16 or a.possessive:
                    continue
                for b_i in range(a_i + 1, len(items)):
                    b = items[b_i]
                    if b.kind == "rep" and (b.hi is None or b.hi >= 16) and not b.possessive and all(f.nullable(x) for x in items[a_i + 1:b_i]):
                        shared = f.chars(a.item) & f.chars(b.item)
                        if shared and must_fail(after):
                            c = pick(shared)
                            issues.append(Issue("nested_quantifier", "exponential", n.span,
                                                families(pre, [c, c * 2], f.chars(body), after),
                                                "two repeats side by side inside a repeat"))
                        break
                    if not f.nullable(b):
                        break

        # 4. adjacent repeats outside a repeat that trade characters: polynomial
        for n, before, after, in_rep in _paths(parsed.root):
            if n.kind != "seq" or in_rep:
                continue
            items = n.items
            for a_i, a in enumerate(items):
                if a.kind != "rep" or a.hi is not None and a.hi < 16 or a.possessive:
                    continue
                for b_i in range(a_i + 1, len(items)):
                    b = items[b_i]
                    if b.kind == "rep" and (b.hi is None or b.hi >= 16) and not b.possessive:
                        shared = f.chars(a.item) & f.chars(b.item)
                        cont = items[b_i + 1:] + after
                        if shared and must_fail(cont):
                            c = pick(shared)
                            issues.append(Issue("adjacent_overlap", "polynomial", a.span,
                                                families(seq_sample(before + items[:a_i]), [c], f.chars(a.item) | f.chars(b.item), cont),
                                                f"{parsed.pattern[a.span[0]:a.span[1]]} then {parsed.pattern[b.span[0]:b.span[1]]}"))
                        break
                    if not f.nullable(b):
                        break

        # 5. an unanchored search restarts at every position: a repeat reached from the start that runs over the text
        if not anchored_start:
            for idx, r in enumerate(root_items):
                if r.kind == "rep" and (r.hi is None or r.hi >= 16) and not r.possessive:
                    cont = root_items[idx + 1:]
                    inner = f.chars(r.item)
                    pre_items = root_items[:idx]
                    pre = seq_sample(pre_items)
                    if not inner or not must_fail(cont):
                        break
                    pumps = []
                    if not pre and (f.first(parsed.root) & inner):
                        pumps.append(pick(f.first(parsed.root) & inner))
                    elif pre and all(ch in inner for ch in pre):
                        pumps.append(pre)
                    elif pre:
                        c = pick(inner)
                        if c:
                            pumps.append(pre + c)
                    if pumps:
                        issues.append(Issue("search_restart", "polynomial", r.span,
                                            families("", pumps, inner, cont),
                                            "an unanchored search tries every start position and this repeat runs to the end each time"))
                    break
                if r.kind != "anchor" and not f.nullable(r) and r.kind != "char":
                    break
                if r.kind == "anchor":
                    continue

    if parsed.flavor == "rust" and not parsed.flags.get("a"):
        spans = [n.span for n in parsed.walk() if n.kind == "anchor" and n.name in ("wordb", "nwordb") and not _ascii_at(parsed, n)]
        if spans:
            issues.append(Issue("unicode_boundary", "constant", spans[0], [], f"{len(spans)} Unicode word boundar{'y' if len(spans) == 1 else 'ies'}"))
    return _dedupe(issues)


def _ascii_at(parsed: Parsed, n: Node) -> bool:
    """Whether a `\\b` sits in an ASCII scope already ((?-u:\\b) or (?-u) before it)."""
    text = parsed.pattern[:n.span[0]]
    return text.endswith("(?-u:") or "(?-u)" in text


def _dedupe(issues: list[Issue]) -> list[Issue]:
    seen, out = set(), []
    for i in issues:
        key = (i.code, i.span)
        if key not in seen:
            seen.add(key)
            out.append(i)
    return out


def attack(fam: dict, n: int) -> str:
    return fam["prefix"] + fam["pump"] * n + fam["suffix"]


# --- strings a pattern matches: the corpus ---------------------------------------------------------------------------------

def generate(parsed: Parsed, rng: random.Random, max_rep: int = 4, budget: int = 400) -> str:
    """One random string the pattern is likely to match (lookarounds and backreferences are not honoured: the corpus
    check does not need every string to match, it needs both patterns to see the same strings)."""
    U = parsed.universe
    groups: dict[str, str] = {}

    def gen(n: Node, depth: int) -> str:
        if depth > 40:
            return ""
        if n.kind == "char":
            chars = sorted(n.cs.chars(U))
            if not chars:
                return ""
            if rng.random() < 0.7:
                ascii_ = [c for c in chars if c.isascii() and c.isprintable()]
                if ascii_:
                    return rng.choice(ascii_)
            return rng.choice(chars)
        if n.kind == "seq":
            return "".join(gen(x, depth + 1) for x in n.items)
        if n.kind == "alt":
            return gen(rng.choice(n.items), depth + 1) if n.items else ""
        if n.kind == "rep":
            hi = n.hi if n.hi is not None else n.lo + max_rep
            k = rng.randint(n.lo, max(n.lo, min(hi, n.lo + max_rep)))
            return "".join(gen(n.item, depth + 1) for _ in range(k))
        if n.kind == "group":
            s = gen(n.item, depth + 1)
            if n.cap:
                groups[str(n.cap)] = s
                if n.name:
                    groups[n.name] = s
            return s
        if n.kind == "backref":
            return groups.get(n.name, "")
        return ""
    s = gen(parsed.root, 0)
    return s[:budget]


def corpus(parsed: Parsed, rng: random.Random, size: int, *, extra: list[str] | None = None, families: list[dict] | None = None,
           also: Parsed | None = None) -> list[str]:
    """Strings to compare two patterns on: members of each pattern, their mutations (one character dropped, inserted,
    replaced, a sample appended), small attack strings, single characters, the empty string, and `extra` (strings from
    the repository's tests). Deterministic for a seed."""
    out: dict[str, None] = {"": None}
    pos = []
    for src in [parsed] + ([also] if also else []):
        for _ in range(max(4, size // 6)):
            s = generate(src, rng)
            pos.append(s)
            out[s] = None
    for fam in families or []:
        for n in (0, 1, 2, 3, 5, 8, 13):
            out[attack(fam, n)[:400]] = None
    for s in extra or []:
        if isinstance(s, str) and len(s) <= 400:
            out[s] = None
    alpha = sorted(set("".join(pos)) | set(" \t\na0Z_-.:/@#()[]{}\"'<>=,;é\\") | {c for c in parsed.universe if c.isprintable()} & set("abcxyz019"))
    base = list(out)
    for c in alpha:
        out[c] = None
    while len(out) < size and base:
        s = list(rng.choice(base))
        k = rng.randint(0, 4)
        if k == 0 and s:
            del s[rng.randrange(len(s))]
        elif k == 1:
            s.insert(rng.randint(0, len(s)), rng.choice(alpha))
        elif k == 2 and s:
            s[rng.randrange(len(s))] = rng.choice(alpha)
        elif k == 3:
            s += list(rng.choice(base))
        else:
            s = list(rng.choice(alpha) * rng.randint(1, 6)) + s
        out["".join(s)[:400]] = None
        if rng.random() < 0.02:
            base = list(out)
    return list(out)[:max(size, len(base))]


# --- rule-made rewrites -------------------------------------------------------------------------------------------------------

@dataclass
class Rewrite:
    change: str          # possessive_quantifier, lookbehind_guard, disjoint_branch, ascii_word_boundary
    pattern: str
    note: str = ""


def supports(flavor: str, feature: str, python_version: tuple = (3, 11)) -> bool:
    if feature == "possessive":
        return flavor == "java" or flavor == "python" and python_version >= (3, 11)
    if feature == "lookbehind":
        return flavor in ("python", "java", "js")
    return False


def rewrites(parsed: Parsed, issue: Issue, *, python_version: tuple = (3, 11)) -> list[Rewrite]:
    """Mechanical rewrites for one issue, most targeted first. Each is a candidate only: it is fixed only after the
    same-matches check and the growth curve on the engine."""
    p = parsed.pattern
    out: list[Rewrite] = []
    reps = [n for n in parsed.walk() if n.kind == "rep"]
    target = next((n for n in reps if n.span == issue.span), None)

    def poss(nodes) -> str:
        s = p
        for n in sorted(nodes, key=lambda x: -x.qspan[1]):
            if n.possessive or not n.greedy:
                continue
            s = s[:n.qspan[1]] + "+" + s[n.qspan[1]:]
        return s

    if issue.code == "unicode_boundary":
        s = p
        for n in sorted((x for x in parsed.walk() if x.kind == "anchor" and x.name in ("wordb", "nwordb") and not _ascii_at(parsed, x)),
                        key=lambda x: -x.span[0]):
            s = s[:n.span[0]] + "(?-u:" + p[n.span[0]:n.span[1]] + ")" + s[n.span[1]:]
        return [Rewrite("ascii_word_boundary", s, "an ASCII word boundary: the fast automaton keeps going past non-ASCII bytes")]

    if supports(parsed.flavor, "possessive", python_version) and target is not None:
        unbounded = [n for n in walk(target) if n.kind == "rep" and n.greedy and not n.possessive and (n.hi is None or n.hi >= 16)]
        inner = [n for n in unbounded if n is not target]
        if target.greedy:
            out.append(Rewrite("possessive_quantifier", poss([target]), "the repeat gives nothing back"))
        for n in inner[:4]:
            out.append(Rewrite("possessive_quantifier", poss([n]), "the inner repeat gives nothing back"))
        if len(unbounded) > 1:
            out.append(Rewrite("possessive_quantifier", poss(unbounded), "every repeat here gives nothing back"))
        allreps = [n for n in reps if n.greedy and not n.possessive and (n.hi is None or n.hi >= 16)]
        if len(allreps) > len(unbounded):
            out.append(Rewrite("possessive_quantifier", poss(allreps), "every repeat of the pattern gives nothing back"))

    items0 = _seq_items(parsed.root)
    if issue.code == "search_restart" and target is not None and supports(parsed.flavor, "lookbehind") and target.item.kind == "char" \
            and items0 and items0[0] is target:
        cls = p[target.item.span[0]:target.item.span[1]]
        out.append(Rewrite("lookbehind_guard", p[:target.span[0]] + f"(?<!{cls})" + p[target.span[0]:],
                           "a match cannot start in the middle of a run"))
        if supports(parsed.flavor, "possessive", python_version) and target.greedy:
            out.append(Rewrite("lookbehind_guard", p[:target.span[0]] + f"(?<!{cls})" + poss([target])[target.span[0]:],
                               "a match cannot start in the middle of a run, and the run gives nothing back"))
    elif issue.code == "search_restart" and target is not None and supports(parsed.flavor, "lookbehind") and len(items0) > 1 \
            and items0[1] is target and items0[0].kind == "char" and target.item.kind == "char":
        # X[Y]* with X inside Y: a match starting after an X would have started one earlier
        f = Facts(parsed)
        if f.chars(items0[0]) <= f.chars(target.item):
            cls = p[items0[0].span[0]:items0[0].span[1]]
            out.append(Rewrite("lookbehind_guard", f"(?<!{cls})" + p, "a match cannot start in the middle of a run"))

    if issue.code == "overlapping_alternation" and target is not None:
        alts = _alt_items(target.item)
        f = Facts(parsed)
        for a in alts:
            if a.kind == "char" and a.cs.negated and p[a.span[0]:a.span[1]].startswith("[^"):
                others = frozenset().union(*(f.first(x) for x in alts if x is not a))
                clash = sorted(others & a.cs.chars(parsed.universe))
                if clash and len(clash) <= 4:
                    add = "".join("\\" + c if not c.isalnum() else c for c in clash)
                    text = p[a.span[0]:a.span[1]]
                    out.append(Rewrite("disjoint_branch", p[:a.span[0]] + text[:-1] + add + "]" + p[a.span[1]:],
                                       "the branches no longer start with the same character"))
    seen, uniq = {p}, []
    for r in out:
        if r.pattern not in seen:
            seen.add(r.pattern)
            uniq.append(r)
    return uniq


def scan_families(parsed: Parsed, max_families: int = 4) -> list[dict]:
    """Inputs for a scan that counts every match on a linear engine: lines that open a long branch (a prefix, then a
    character of its unbounded repeat, never the character that closes it) next to a short match of another branch. Each
    match then makes the engine look to the end of the text for the long one; a bounded count stops early."""
    f = Facts(parsed)
    U = parsed.universe
    branches = _alt_items(parsed.root) or [parsed.root]
    shortest = sorted((f.sample(b) for b in branches if f.sample(b)), key=len)
    out = []
    for b in branches:
        items = _seq_items(b)
        for i, r in enumerate(items):
            if r.kind == "rep" and r.hi is None:
                inner = f.chars(r.item)
                closers = frozenset().union(*(f.first(x) for x in items[i + 1:])) if items[i + 1:] else frozenset()
                c = pick(inner - closers - {"\n"}) or pick(inner - closers)
                if not c:
                    continue
                pre = "".join(f.sample(x) for x in items[:i])
                other = next((s for s in shortest if s != f.sample(b) and "\n" not in s), "")
                out.append({"prefix": "", "pump": pre + c + " " + other + "\n", "suffix": ""})
                break
        if len(out) >= max_families:
            break
    return out


def typical_text(parsed_list: list[Parsed], rng: random.Random, size: int, tail: str = "") -> str:
    """Text made of members of the patterns and plain ASCII words, about `size` characters, then `tail`."""
    words = "the of and to in is for on that with as it at by from this be or are an data value item user name list".split()
    parts, n = [], 0
    while n < size:
        if parsed_list and rng.random() < 0.3:
            s = generate(rng.choice(parsed_list), rng, max_rep=3, budget=60)
            s = "".join(ch for ch in s if ch.isascii())
        else:
            s = " ".join(rng.choice(words) for _ in range(rng.randint(3, 9)))
        s += rng.choice([" ", "\n", "; ", ". "])
        parts.append(s)
        n += len(s)
    return "".join(parts)[:size] + tail


PROSE = ("the of and to in is for on that with as it at by from this be or are an was were has have had not but can will would "
         "should could may use used using data value item user name list file line code text time request response server client "
         "service error message report result model when then there their which what more some other into over about only also "
         "after first new work part number people way day year page section table field type default config update").split()
CODE = ("def return if else for while import from self None True False { } ( ) [ ] = == : , . -> => # // /* */ \" ' 0 1 2 42 x i "
        "id url json http api get set let const var func fn int str len map err nil ok args kwargs log debug info").split()


def ordinary_text(parsed_list: list[Parsed], rng: random.Random, size: int, plant_every: int = 4096, words: list[str] | None = None) -> str:
    """Text a table of patterns usually runs on: prose and code-like lines (lower and capitalised words, punctuation, a
    few digits), with one string a pattern matches (or one of `words`) planted every `plant_every` characters, so matches
    exist without the text being made of them. Generated, never a customer's."""
    parts, n, nxt = [], 0, plant_every // 2
    while n < size:
        if plant_every > 0 and n >= nxt and (parsed_list or words):
            if words and (not parsed_list or rng.random() < 0.5):
                s = rng.choice(words)
            else:
                s = generate(rng.choice(parsed_list), rng, max_rep=3, budget=80)
            nxt += max(1, plant_every)
        elif rng.random() < 0.25:
            s = " ".join(rng.choice(CODE) for _ in range(rng.randint(3, 10)))
        else:
            w = [rng.choice(PROSE) for _ in range(rng.randint(4, 14))]
            w[0] = w[0].capitalize()
            s = " ".join(w)
        s += rng.choice([" ", "\n", ". ", ", ", ".\n"])
        parts.append(s)
        n += len(s)
    return "".join(parts)[:size]


def required_literal(parsed: Parsed, min_len: int = 1) -> str:
    """A literal every match must contain (the longest of the top-level sequence's literal runs), or ''."""
    if parsed.flags.get("i"):
        return ""
    best, run = "", ""
    for x in _seq_items(parsed.root):
        if x.kind == "char" and len(x.cs.items) == 1 and x.cs.items[0][0] == "ch" and not x.cs.negated and not x.cs.icase:
            run += x.cs.items[0][1]
            continue
        if len(run) > len(best):
            best = run
        run = ""
        if x.kind in ("anchor", "look"):
            continue
    if len(run) > len(best):
        best = run
    return best if len(best) >= min_len else ""


# --- required literals: what every match must contain ---------------------------------------------------------------------

MAX_LITERALS = 64
# the characters that match an ASCII letter under a case-insensitive flag without lower() giving that letter (asked of
# CPython over every code point): fold them first, then lower(), and an `in` test on the folded text is exact
FOLD_EXTRA = (("\u0130", "i"), ("\u0131", "i"), ("\u017f", "s"), ("\u212a", "k"))


def fold(text: str) -> str:
    """The text a case-insensitive literal is looked for in (only for `in`, never for spans)."""
    for a, b in FOLD_EXTRA:
        if a in text:
            text = text.replace(a, b)
    return text.lower()


def _lit_char(n: Node) -> str | None:
    if n.kind == "char" and len(n.cs.items) == 1 and n.cs.items[0][0] == "ch" and not n.cs.negated:
        return n.cs.items[0][1]
    return None


def _seq_lits(n: Node) -> str | None:
    """The text of a group body that is only plain literal characters (one or a sequence), else None."""
    out = []
    for y in _seq_items(n):
        c = _lit_char(y)
        if c is None:
            return None
        out.append(c)
    return "".join(out) if out else None


def required_literals(parsed: Parsed, min_len: int = 3) -> tuple:
    """(literals, case_insensitive): every match of the pattern contains at least one of the literals (compared on the
    folded text when case_insensitive), read from the tree by five rules: a literal run gives itself; a sequence takes its
    best part; an alternation is the union of one set per branch (none if a branch has none); a repeat with minimum >= 1
    passes its body's set through (minimum 0 gives none); classes, dot, lookarounds and back-references give nothing and
    end a run (anchors are zero-width and do not). (None, ci) when no set qualifies. Never a guess: a case-insensitive
    literal character outside ASCII ends the run (its case partners are not all folded by `fold`)."""
    ci = [False]

    def best(cands):
        cands = [c for c in cands if c and len(c) <= MAX_LITERALS]
        return max(cands, key=lambda s: (min(len(x) for x in s), -len(s))) if cands else None

    def lit(x: Node, run: list) -> bool:
        ch = _lit_char(x)
        if ch is None:
            return False
        if x.cs.icase and ch.lower() != ch.upper():
            if not ch.isascii():
                return False
            ci[0] = True
            ch = ch.lower()
        run.append(ch)
        return True

    def seq(items) -> frozenset | None:
        cands, run = [], []

        def flush():
            if run:
                cands.append(frozenset({"".join(run)}))
                run.clear()
        for x in items:
            if lit(x, run):
                continue
            if x.kind == "anchor":
                continue
            if x.kind == "group" and not x.atomic and _seq_lits(x.item) is not None:
                tmp: list = []
                if all(lit(y, tmp) for y in _seq_items(x.item)):
                    run.extend(tmp)
                    continue
            flush()
            if x.kind != "char":
                cands.append(node(x))
        flush()
        return best(cands)

    def node(n: Node) -> frozenset | None:
        if n.kind == "seq":
            return seq(n.items)
        if n.kind == "char":
            tmp: list = []
            return frozenset({tmp[0]}) if lit(n, tmp) else None
        if n.kind == "alt":
            parts = [node(b) for b in n.items]
            if parts and all(parts):
                u = frozenset().union(*parts)
                return u if len(u) <= MAX_LITERALS else None
            return None
        if n.kind == "group" and n.kind != "look":
            return node(n.item)
        if n.kind == "rep":
            return node(n.item) if n.lo >= 1 else None
        return None
    got = node(parsed.root)
    if not got or min(len(x) for x in got) < min_len:
        return None, ci[0]
    if ci[0]:
        got = frozenset(x.lower() for x in got)
    return got, ci[0]


# --- the restart skip: a quadratic search restart no pattern can remove ------------------------------------------------------

def _width(n: Node) -> tuple | None:
    """(min, max) characters a node matches, None when unbounded or unknown (a back-reference)."""
    if n.kind == "char":
        return (1, 1)
    if n.kind in ("anchor", "look", "empty"):
        return (0, 0)
    if n.kind == "seq":
        lo = hi = 0
        for x in n.items:
            w = _width(x)
            if w is None:
                return None
            lo, hi = lo + w[0], hi + w[1]
        return (lo, hi)
    if n.kind == "alt":
        ws = [_width(x) for x in n.items]
        if not ws or any(w is None for w in ws):
            return None
        return (min(w[0] for w in ws), max(w[1] for w in ws))
    if n.kind == "group":
        return _width(n.item)
    if n.kind == "rep":
        w = _width(n.item)
        if w is None or n.hi is None:
            return None
        return (w[0] * n.lo, w[1] * n.hi)
    return None


GLOBAL_FLAGS = r"^(?:\(\?[a-zA-Z]+\))+"


def _run_of(x: Node):
    """The repeat when an item is an unbounded repeat of one character class (alone in its groups), else None."""
    r = x
    while r.kind == "group" and not r.atomic:
        r = r.item
    return r if r.kind == "rep" and r.hi is None and r.item.kind == "char" else None


def _stopper(p: str, rep: Node) -> str:
    cls = p[rep.item.span[0]:rep.item.span[1]]
    if cls.startswith("[^") and cls.endswith("]") and len(cls) > 3:
        return "[" + cls[2:]
    return f"(?:(?!{cls})[\\s\\S])"


def restart_plan(parsed: Parsed) -> dict | None:
    """When a search restarts at every opener and re-reads the same run, the starts that must fail can be skipped
    without changing a single match. The pattern must be OPENER (bounded width, at least one character, no lookbehind) +
    a run (an unbounded repeat of one character class, alone in its groups) + the rest, with no back-reference anywhere.
    If a start fails after its opener matched, every later start whose run begins inside the failed start's run, before
    its stopper, fails too: its run can only stop at places where the earlier run could also stop, and the rest already
    failed at every one of them (what the rest matches depends on the position only).

    Later runs count too when the way to them is forced: a fixed-width opener, and each run before them followed by
    something that must start with a character the run cannot take (`[^\\]]*\\]`), so the run ends at its first stopper
    and every start reaches the next run at one place (`!\\[([^\\]]*)\\]\\([^)]*\\)`: the second run is the slow one).
    Returns the opener of each run (the pattern's own text up to it, same flags), each run's stopper, the first
    opener's width, and samples for the input families; or None."""
    import re as _re
    if parsed.flavor not in ("python", "js") or any(n.kind == "backref" for n in parsed.walk()):
        return None
    root = parsed.root
    while root.kind == "group" and not root.atomic:
        root = root.item
    items = root.items if root.kind == "seq" else [root]
    first = next((k for k, x in enumerate(items) if _run_of(x) is not None), None)
    if not first:
        return None
    prefix = items[:first]
    if any(_width(x) is None for x in prefix):
        return None
    w = _width(Node("seq", items=prefix))
    if w is None or w[0] < 1 or any(n.kind == "look" and not n.ahead for x in prefix for n in walk(x)):
        return None
    f = Facts(parsed)
    p = parsed.pattern
    m = _re.match(GLOBAL_FLAGS, p)
    flags_text = m.group(0) if m else ""
    runs = [first]
    if w[0] == w[1]:
        # the forced chain: run k ends at its first stopper when what follows must start with a stopper character
        k = first
        while True:
            rep = _run_of(items[k])
            nxt = k + 1
            if nxt >= len(items) or f.nullable(items[nxt]) or f.first(items[nxt]) & f.chars(rep.item):
                break
            j = nxt
            while j < len(items) and _run_of(items[j]) is None and _width(items[j]) is not None and _width(items[j])[0] == _width(items[j])[1]:
                j += 1
            if j >= len(items) or _run_of(items[j]) is None:
                break
            runs.append(j)
            k = j
    openers, stoppers = [], []
    for k in runs:
        openers.append(flags_text + "".join(p[x.span[0]:x.span[1]] for x in items[:k]))
        stoppers.append(flags_text + _stopper(p, _run_of(items[k])))
    if parsed.flavor == "python":
        try:
            for t in openers + stoppers:
                _re.compile(t, _re.I if parsed.flags.get("i") else 0)
        except _re.error:
            return None
    last = runs[-1]
    rep0 = _run_of(items[first])
    return {"opener": openers[0], "stopper": stoppers[0], "openers": openers, "stoppers": stoppers, "min_len": w[0], "max_len": w[1],
            "run": p[rep0.span[0]:rep0.span[1]], "runs": [p[_run_of(items[k]).span[0]:_run_of(items[k]).span[1]] for k in runs],
            "opener_sample": "".join(f.sample(x) for x in prefix),
            "chain_sample": "".join(f.sample(x) for x in items[:last]),
            "rest_sample": "".join(f.sample(x) for x in items[first + 1:]),
            "run_chars": f.chars(rep0.item)}


def restart_families(parsed: Parsed, plan: dict) -> list[dict]:
    """Three input families for a restart skip: openers only; openers then one closing text at the end; openers, a
    stopper, then a closing text. A fix that handles only the first (cutting the search at the last closer) stays slow on
    the other two and is not accepted."""
    op, rest = plan["opener_sample"], plan["rest_sample"] or ""
    stop = pick(frozenset(parsed.universe) - plan["run_chars"])
    fams = [{"name": "openers", "prefix": "", "pump": op, "suffix": ""}]
    if plan.get("chain_sample") and plan["chain_sample"] != op:
        fams.append({"name": "openers up to the last run", "prefix": "", "pump": plan["chain_sample"], "suffix": " " + rest if rest else ""})
    if rest:
        fams.append({"name": "openers, one closer at the end", "prefix": "", "pump": op, "suffix": " " + rest})
        if stop:
            fams.append({"name": "openers, a stopper, then a closer", "prefix": "", "pump": op, "suffix": stop + " zz " + rest})
    return fams


PY_FLAG_NAMES = {"i": "I", "m": "M", "s": "S", "x": "X", "a": "A"}


def restart_helper(plan: dict, pattern: str, flags: str, engine: str, api: str = "") -> tuple[str, str]:
    """(code, entry): the helper in the site's language. The harness runs `entry` (a generator of the same match
    objects as finditer) from this exact text; the hand-off shows the same text, with the wrapper the call needs."""
    if engine in ("python", "python-regex"):
        mod = "regex" if engine == "python-regex" else "re"
        fl = " | ".join(f"{mod}.{PY_FLAG_NAMES[c]}" for c in flags if c in PY_FLAG_NAMES) or "0"
        wrap = {
            "sub": ('\n\ndef sub_skip(repl, text, count=0):\n    """_PAT.sub(repl, text, count), linear."""\n    out, last, n = [], 0, 0\n'
                    "    for m in finditer_skip(text):\n        out.append(text[last:m.start()])\n"
                    "        out.append(repl(m) if callable(repl) else m.expand(repl))\n        last, n = m.end(), n + 1\n"
                    "        if count and n >= count:\n            break\n    out.append(text[last:])\n    return \"\".join(out)\n"),
            "findall": ('\n\ndef findall_skip(text):\n    """_PAT.findall(text), linear."""\n    g = _PAT.groups\n'
                        "    return [m.group() if g == 0 else m.group(1) if g == 1 else m.groups() for m in finditer_skip(text)]\n"),
            "search": '\n\ndef search_skip(text):\n    """_PAT.search(text), linear."""\n    return next(finditer_skip(text), None)\n',
        }
        opens = "".join(f"    {mod}.compile({t!r}, {fl}),\n" for t in plan["openers"])
        stops = "".join(f"    {mod}.compile({t!r}, {fl}),\n" for t in plan["stoppers"])
        code = (f"import {mod}\n\n"
                f"_PAT = {mod}.compile({pattern!r}, {fl})  # the pattern as it is, unchanged\n"
                f"_OPEN = [  # the pattern up to each run ({', '.join(plan['runs'])}): the first is where a match can start\n{opens}]\n"
                f"_STOP = [  # what each run cannot cross\n{stops}]\n"
                f"_MIN, _MAX = {plan['min_len']}, {plan['max_len']}  # the width of the first opener\n\n\n"
                "def finditer_skip(text):\n"
                '    """The same matches as _PAT.finditer(text), without re-reading a run for every start: when a start fails,\n'
                "    a later start whose run begins inside that start's run, before its stopper, fails the same way.\"\"\"\n"
                "    pos, end, n = 0, len(text), len(_OPEN)\n"
                "    failed = [None] * n  # per run: (first, last) run start known to fail\n"
                "    while True:\n"
                "        c = _OPEN[0].search(text, pos)\n"
                "        if c is None:\n"
                "            return\n"
                "        i = c.start()\n"
                "        f = failed[0]\n"
                "        if f and f[0] <= i + _MIN and i + _MAX <= f[1]:\n"
                "            pos = max(i + 1, f[1] - _MAX + 1)\n"
                "            continue\n"
                "        skip = False\n"
                "        for k in range(1, n):\n"
                "            if failed[k]:\n"
                "                o = _OPEN[k].match(text, i)\n"
                "                if o is None or failed[k][0] <= o.end() <= failed[k][1]:\n"
                "                    skip = True\n"
                "                    break\n"
                "        if skip:\n"
                "            pos = i + 1\n"
                "            continue\n"
                "        m = _PAT.match(text, i)\n"
                "        if m:\n"
                "            yield m\n"
                "            pos = max(m.end(), i + 1)\n"
                "            continue\n"
                "        s = _STOP[0].search(text, i + _MIN)\n"
                "        failed[0] = (i + _MAX, s.start() if s else end)\n"
                "        for k in range(1, n):\n"
                "            o = _OPEN[k].match(text, i)\n"
                "            if o is not None:\n"
                "                s = _STOP[k].search(text, o.end())\n"
                "                failed[k] = (o.end(), s.start() if s else end)\n"
                "        pos = i + 1\n"
                + wrap.get("sub" if api in ("sub", "subn") else api, ""))
        return code, "finditer_skip"
    if engine == "node":
        import json as _json
        fl = "".join(c for c in flags if c in "imsu")
        opens = ", ".join(f"new RegExp({_json.dumps(t)}, {_json.dumps(fl + ('g' if k == 0 else 'y'))})" for k, t in enumerate(plan["openers"]))
        stops = ", ".join(f"new RegExp({_json.dumps(t)}, {_json.dumps(fl + 'g')})" for t in plan["stoppers"])
        code = (f"const PAT = new RegExp({_json.dumps(pattern)}, {_json.dumps(fl + 'y')}); // the pattern as it is (sticky)\n"
                f"const OPEN = [{opens}]; // the pattern up to each run; the first is where a match can start\n"
                f"const STOP = [{stops}]; // what each run cannot cross\n"
                f"const MIN = {plan['min_len']}, MAX = {plan['max_len']}; // the width of the first opener\n\n"
                "// The same matches as text.matchAll(/…/g), without re-reading a run for every start.\n"
                "function* matchAllSkip(text) {\n"
                "  let pos = 0; const failed = OPEN.map(() => null);\n"
                "  const at = (re, i) => { re.lastIndex = i; return re.exec(text); };\n"
                "  for (;;) {\n"
                "    const c = at(OPEN[0], pos);\n"
                "    if (!c) return;\n"
                "    const i = c.index; let f = failed[0];\n"
                "    if (f && f[0] <= i + MIN && i + MAX <= f[1]) { pos = Math.max(i + 1, f[1] - MAX + 1); continue; }\n"
                "    let skip = false;\n"
                "    for (let k = 1; k < OPEN.length && !skip; k++) {\n"
                "      if (!failed[k]) continue;\n"
                "      const o = at(OPEN[k], i);\n"
                "      skip = !o || (failed[k][0] <= i + o[0].length && i + o[0].length <= failed[k][1]);\n"
                "    }\n"
                "    if (skip) { pos = i + 1; continue; }\n"
                "    const m = at(PAT, i);\n"
                "    if (m) { yield m; pos = Math.max(i + m[0].length, i + 1); continue; }\n"
                "    let s = at(STOP[0], i + MIN);\n"
                "    failed[0] = [i + MAX, s ? s.index : text.length];\n"
                "    for (let k = 1; k < OPEN.length; k++) {\n"
                "      const o = at(OPEN[k], i);\n"
                "      if (o) { const e = i + o[0].length; s = at(STOP[k], e); failed[k] = [e, s ? s.index : text.length]; }\n"
                "    }\n"
                "    pos = i + 1;\n"
                "  }\n"
                "}\n")
        return code, "matchAllSkip"
    return "", ""


# --- lookahead scans: a lookahead that reads to the end at every start -------------------------------------------------------

def lookahead_issues(parsed: Parsed, api: str = "search", max_families: int = 6) -> list[Issue]:
    """A lookahead whose body starts with an unbounded repeat (`(?=.*?X)`), tried at every start of an unanchored
    search: each start reads to the end of the run when X is absent, so the search is quadratic. The repeat check does
    not see it (the repeat is inside the lookahead)."""
    if parsed.flavor not in ("python", "js", "java") or api in FULL_APIS or api in ANCHORED_APIS:
        return []
    f = Facts(parsed)
    items = _seq_items(parsed.root)
    if items and items[0].kind == "anchor" and items[0].name == "start":
        return []
    out = []
    for n, before, after, in_rep in _paths(parsed.root):
        if n.kind != "look" or not n.ahead or in_rep:
            continue
        if any(b.kind != "anchor" and (_width(b) is None or _width(b)[1] > 0) for b in before):
            continue        # something is read before the lookahead
        body = _seq_items(n.item)
        if not body or body[0].kind != "rep" or body[0].hi is not None or body[0].possessive:
            continue
        inner = f.chars(body[0].item)
        target = f.first(body[1]) if len(body) > 1 else frozenset()
        pumps = []
        c = next((x for x in "ab_x" if x in inner and x not in target), "") or pick(inner - target)
        if c:
            pumps.append(c)
            sp = next((x for x in " .-" if x in inner and x not in target), "")
            if sp:
                pumps.append(c * 2 + sp)
        fams = [{"prefix": "", "pump": p, "suffix": ""} for p in pumps][:max_families]
        if fams:
            out.append(Issue("lookahead_scan", "polynomial", n.span, fams,
                             f"{parsed.pattern[n.span[0]:n.span[1]][:40]} reads to the end at every start"))
    return _dedupe(out)


# --- alphabet classes: one character per class the patterns tell apart --------------------------------------------------------

def alphabet_classes(parsed_list: list[Parsed]) -> list[str]:
    """One representative character for each class of characters that every leaf of the patterns (each literal and
    class, and \\w, \\s, \\d and the dot under the same flags) treats the same way, over the patterns' universe (ASCII,
    the patterns' own characters, and characters that tell flavors apart, such as a non-ASCII digit)."""
    if not parsed_list:
        return []
    universe = list(dict.fromkeys(c for p in parsed_list for c in p.universe))
    leaves = []
    for p in parsed_list:
        leaves += [n.cs for n in p.walk() if n.kind == "char"]
        for probe in ("\\w", "\\s", "\\d", "."):
            try:
                leaves.append(parse(probe, p.flavor, {k: v for k, v in p.flags.items() if k != "x"}).root.cs)
            except (Unsupported, ValueError):
                pass
    sig: dict[tuple, list[str]] = {}
    for c in universe:
        sig.setdefault(tuple(cs.contains(c) for cs in leaves) + (c.isupper(), c.islower()), []).append(c)
    return [sorted(chars, key=lambda c: (_PREFER.find(c) if c in _PREFER else 999, ord(c)))[0] for chars in sig.values()]


def class_variants(strings: list[str], reps: list[str], budget: int, max_pos: int = 48) -> list[str]:
    """Strings with each position replaced by, and preceded by, one representative of every class (shortest strings
    first, at most `budget` new strings). It closes a hole a generated corpus leaves: a non-ASCII digit
    next to a lookahead (`(?<=\\d)p(?=\\d)` against `[0-9]`)."""
    out: dict[str, None] = {}
    seen = set(strings)
    base = sorted(seen, key=len)
    per = max(1, budget // max(1, len(base)))
    for s in base:
        k = 0
        for i in range(min(len(s), max_pos) + 1):
            for c in reps:
                for t in ((s[:i] + c + s[i + 1:]) if i < len(s) else None, s[:i] + c + s[i:]):
                    if t is not None and t not in seen and t not in out:
                        out[t] = None
                        k += 1
            if k > per:
                break
        if len(out) >= budget:
            break
    return list(out)[:budget]


# --- fold once instead of a case-insensitive flag (CPython) --------------------------------------------------------------------

def fold_eligible(pattern: str, flavor: str, flags: str) -> bool:
    """Whether the pattern compiled WITHOUT the case-insensitive flag, on the text folded once per character (lower(),
    with U+0130, U+0131, U+017F and U+212A mapped, so every span stays where it was), matches exactly what it matches
    WITH the flag on the original text. Read from the tree: every character set gives the same answer with and without
    the flag on every folded character, literals are ASCII, and nothing refers back to a group. The corpus then checks."""
    import re as _re
    if flavor != "python" or "i" not in (flags or "") or _re.search(r"\(\?[a-zA-Z]*i", pattern):
        return False
    try:
        with_i = parse(pattern, flavor, flags)
        without = parse(pattern, flavor, flags.replace("i", ""))
    except (Unsupported, ValueError, IndexError, OverflowError):
        return False
    a, b = list(with_i.walk()), list(without.walk())
    if len(a) != len(b):
        return False
    U = [c for c in with_i.universe if _fold_char(c) == c]
    for x, y in zip(a, b):
        if x.kind == "backref":
            return False
        if x.kind == "char":
            for item in x.cs.items:
                if item[0] == "ch" and not item[1].isascii() or item[0] == "range" and not (item[1].isascii() and item[2].isascii()):
                    return False
            if any(x.cs.contains(c) != y.cs.contains(c) for c in U):
                return False
    return True


def _fold_char(c: str) -> str:
    for a, b in FOLD_EXTRA:
        if c == a:
            return b
    lo = c.lower()
    return lo if len(lo) == 1 else c


def keyword_alternation(parsed: Parsed) -> list[str] | None:
    """The keywords of a pattern that is only an alternation of plain literals (optionally in one group), else None."""
    root = parsed.root
    while root.kind == "group" and not root.atomic:
        root = root.item
    branches = root.items if root.kind == "alt" else [root]
    out = []
    for b in branches:
        s = _seq_lits(b)
        if s is None:
            return None
        out.append(s)
    return out if len(out) >= 2 else None
