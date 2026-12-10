"""How much output a request asks for, read from the code: the schema of a structured reply (a JSON schema, a zod
object, a pydantic class, each read into the same plain form first), a JSON example the prompt shows, or a size the
prompt states in plain units. An estimate in tokens, or None when the reply is open-ended (free text, an array with no
stated bound, a schema not read).

The output limit is compared with it: with room to spare (`room_factor` times the estimate) a reply is not cut by the
limit in practice, and the limit is counted, not reported.
"""

from __future__ import annotations

import re

from .prompt import tokens as _tokens

SCALAR = 4          # a number, a boolean, an enum value, with its punctuation
KEY = 2             # a property name and its quotes


def schema_tokens(s, string_tokens: int = 40, chars_per_token: float = 4.0, depth: int = 0, text: str = "", key: str = "") -> int | None:
    """Tokens a reply that fills schema `s` takes, at most; None: no bound (open-ended or not read). An array without
    `maxItems` takes a bound stated in digits in its own description or next to its key in the prompt `text`."""
    if depth > 12 or not isinstance(s, dict):
        return None
    for alt in ("anyOf", "oneOf"):
        if isinstance(s.get(alt), list) and s[alt]:
            got = [schema_tokens(x, string_tokens, chars_per_token, depth + 1, text, key) for x in s[alt]]
            return None if None in got else max(got)
    if "enum" in s or "const" in s:
        return SCALAR
    t = s.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    props = s.get("properties")
    if t == "object" or isinstance(props, dict):
        if not isinstance(props, dict):
            return None         # an object of any keys
        total = 3
        for k, v in props.items():
            got = schema_tokens(v, string_tokens, chars_per_token, depth + 1, text, str(k))
            if got is None:
                return None
            total += KEY + int(_tokens(str(k), chars_per_token)) + got
        return total
    if t == "array":
        n = s.get("maxItems")
        if not isinstance(n, int):
            n = bound(str(s.get("description") or "")) or key_bound(text, key)
        item = schema_tokens(s.get("items"), string_tokens, chars_per_token, depth + 1, text)
        if not isinstance(n, int) or item is None:
            return None
        return 2 + n * (item + 1)
    if t == "string":
        n = s.get("maxLength")
        if isinstance(n, int):
            return 2 + int(n / chars_per_token)
        return max(string_tokens, s.get("_example_tokens") or 0)
    if t in ("number", "integer", "boolean", "null"):
        return SCALAR
    return None


# Sizes a prompt states in plain units: "in 3-8 lines", "at most 50 words", "one sentence". Numbers with a unit only:
# a count of items says nothing of each item's length.
_UNITS = {"word": 1.5, "words": 1.5, "sentence": 30, "sentences": 30, "line": 25, "lines": 25, "bullet": 30, "bullets": 30,
          "paragraph": 150, "paragraphs": 150, "character": 0.3, "characters": 0.3, "chars": 0.3, "token": 1, "tokens": 1}
_UNIT = r"words?|sentences?|lines?|bullets?|paragraphs?|characters?|chars|tokens?"
_SIZE = re.compile(r"(?i)\b(?:(\d{1,4})\s*(?:-|–|to)\s*)?(\d{1,4}|one|a single|two|three|five)\s+"
                   r"(?:(?:short|concise|brief|clear|simple|plain|conversational|complete|full|natural|friendly|bullet[- ]point),?\s+){0,3}"
                   r"(" + _UNIT + r")\b")
_NUM = {"one": 1, "a single": 1, "two": 2, "three": 3, "five": 5}
# A size stated for one field of the reply: `reply (max 1500 characters)`, `name (string, max 120)`, and a list after a
# heading: `Max lengths: name 120, description 2000`. A field with no unit of its own takes the unit another field's size
# states, else characters (a length).
_DIGITS = r"(\d{1,3}(?:,\d{3})+|\d{1,6})"
_FIELD_SIZE = re.compile(r"(?i)(?<![\w-])([A-Za-z_]\w*)\s*\((?:[^()\n]{0,40}?,\s*)?(?:max(?:imum)?\.?|at most|up to|<=|≤)\s*:?\s*"
                         + _DIGITS + r"(?:\s*(" + _UNIT + r"))?\b")
_LIST_HEAD = re.compile(r"(?i)\b(?:max(?:imum)?\.?\s+lengths?|(?:length|character|char|word|token)\s+limits?)"
                        r"\s*(?:\(\s*(?:in\s+)?(" + _UNIT + r")\s*\))?\s*:\s*")
_LIST_ITEM = re.compile(r"(?i)([A-Za-z_]\w*)\s*(?:[:=]\s*)?" + _DIGITS + r"(?:\s*(" + _UNIT + r"))?\s*(?:[,;]\s*(?:and\s+)?|and\s+)?")
_NOT_FIELD = {"max", "maximum", "array", "string", "list", "object", "integer", "number", "up", "at", "of", "or", "and", "to"}


def _field_sizes(text: str, keys: set[str] | None) -> tuple[dict, list]:
    """({field: tokens}, [(start, end), ...]): the sizes the prompt states field by field, and where it states them."""
    got, spans = [], []         # (field, number, unit or "")
    for m in _FIELD_SIZE.finditer(text):
        got.append((m.group(1), m.group(2), m.group(3) or ""))
        spans.append((m.start(), m.end()))
    for h in _LIST_HEAD.finditer(text):
        at, unit = h.end(), h.group(1) or ""
        while (m := _LIST_ITEM.match(text, at)) and m.end() > at:
            got.append((m.group(1), m.group(2), m.group(3) or unit))
            spans.append((h.start(), m.end()))
            at = m.end()
    stated = next((u for _, _, u in got if u), "characters")
    out: dict = {}
    for field, n, unit in got:
        if field.lower() in _NOT_FIELD or (keys is not None and field not in keys):
            continue
        tok = int(int(n.replace(",", "")) * _UNITS[(unit or stated).lower()]) + 5
        out[field] = max(out.get(field, 0), tok)
    return out, spans


def prompt_tokens(text: str, keys: set[str] | None = None) -> int | None:
    """The size the prompt asks for, in tokens; None when it states none. Sizes stated field by field add up (each field of
    the reply is written); other sizes are alternatives, the largest counts. With `keys` (the fields of the JSON reply the
    prompt shows), only a size on a line that names one of them, as that field's size: other sizes describe what the prompt
    talks about ("200 lines of generated fixtures -> skip"), not the reply."""
    text = text or ""
    fields, spans = _field_sizes(text, keys)
    loose = None
    for m in _SIZE.finditer(text):
        if any(a <= m.start() < b for a, b in spans):
            continue
        n = _NUM.get(m.group(2).lower()) if not m.group(2).isdigit() else int(m.group(2))
        got = int(n * _UNITS[m.group(3).lower()]) + 5
        if keys is not None:
            lo = text.rfind("\n", 0, m.start()) + 1
            line = text[lo:(text.find("\n", m.end()) + 1 or len(text) + 1) - 1]
            named = [(k.start(), k.group(0)) for key in keys for k in re.finditer(r"(?<![\w-])" + re.escape(key) + r"(?![\w-])", line)]
            if not named:
                continue
            before = [x for x in named if x[0] <= m.start() - lo]
            key = max(before)[1] if before else min(named)[1]
            fields[key] = max(fields.get(key, 0), got)
        else:
            loose = got if loose is None else max(loose, got)
    total = sum(fields.values()) if fields else None
    if total is None or loose is None:
        return total if loose is None else loose
    return max(total, loose)


# A bound on a list stated in digits: "max 5", "Max. 5", "maximum: 5", "<= 5", "≤ 5", "up to 5", "at most 5". Digits after
# a comparison or "max" only: a bare range ("1-10") is as often the range of each value as the number of items.
_BOUND = re.compile(r"(?i)(?:\bm[aá]x(?:imum|imal)?\b\.?|<=|≤|\bup to\b|\bat most\b|\bno more than\b)\s*:?\s*(\d{1,4})\b")


def bound(text: str) -> int | None:
    """The smallest bound stated in `text`, or None."""
    got = [int(m.group(1)) for m in _BOUND.finditer(text or "")]
    return min(got) if got else None


def key_bound(text: str, key: str) -> int | None:
    """A bound stated next to `key` in the prompt: on its line, after the key and before the next key ("topics": [...] // max 5)."""
    if not key or not text:
        return None
    best = None
    for m in re.finditer(r"(?<![\w-])['\"]?" + re.escape(key) + r"['\"]?(?![\w-])", text):
        line = text[m.end():m.end() + 160].split("\n", 1)[0]
        nxt = re.search(r",\s*['\"]?[A-Za-z_][\w-]*['\"]?\s*:", line)
        got = bound(line[:nxt.start()] if nxt else line)
        if got is not None:
            best = got if best is None else min(best, got)
    return best


# A JSON example in the prompt the reply is asked to follow: a balanced {...} (or [...] of objects) that reads as JSON or
# near-JSON (single quotes, bare keys, trailing commas, comments, placeholders such as "...", <string>, string|null,
# true/false). Read into the plain schema form above: a string sized by its example when that is longer than a field's
# default, a list open-ended unless a bound is stated next to its key.
_MAX_TEXT = 200_000
_MAX_BLOCK = 20_000


class _Bad(Exception):
    pass


def _blocks(text: str):
    """Outermost balanced {...} / [...] spans, quotes respected."""
    i, n, tries = 0, len(text), 0
    while i < n and tries < 500:
        if text[i] not in "{[":
            i += 1
            continue
        tries += 1
        depth, j, q = 0, i, None
        while j < n and j - i <= _MAX_BLOCK:
            c = text[j]
            if q:
                if c == "\\":
                    j += 1
                elif c == q or c == "\n":
                    q = None
            elif c in "\"'" and (c == '"' or not text[j - 1:j].isalnum()):
                q = c
            elif c in "{[":
                depth += 1
            elif c in "}]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth == 0 and j < n:
            yield i, text[i:j + 1]
            i = j + 1
        else:
            i += 1


class _Reader:
    """Near-JSON to plain schema; raises _Bad when it is not data."""

    def __init__(self, src: str, string_tokens: int, chars_per_token: float):
        self.s, self.i, self.st, self.cpt = src, 0, string_tokens, chars_per_token

    def ws(self):
        s = self.s
        while self.i < len(s):
            if s[self.i] in " \t\r\n":
                self.i += 1
            elif s.startswith("//", self.i) or s.startswith("#", self.i):
                k = s.find("\n", self.i)
                self.i = len(s) if k < 0 else k
            elif s.startswith("/*", self.i):
                k = s.find("*/", self.i)
                self.i = len(s) if k < 0 else k + 2
            else:
                return

    def value(self, depth=0):
        if depth > 12:
            raise _Bad
        self.ws()
        c = self.s[self.i:self.i + 1]
        if c == "{":
            return self.obj(depth)
        if c == "[":
            return self.arr(depth)
        if c in "\"'":
            got = self.scalar(self.quoted())
            self.ws()
            while self.s[self.i:self.i + 1] in ("|", "/") and self.s[self.i:self.i + 1]:     # "a" | "b": one of
                self.i += 1
                self.ws()
                other = self.scalar(self.quoted()) if self.s[self.i:self.i + 1] in "\"'" else self.scalar(self.bare())
                got = max(got, other, key=lambda x: x.get("_example_tokens") or 0)
                self.ws()
            return got
        return self.scalar(self.bare())

    def quoted(self) -> str:
        q, s = self.s[self.i], self.s
        j = self.i + 1
        while j < len(s) and s[j] != q:
            j += 2 if s[j] == "\\" else 1
        if j >= len(s):
            raise _Bad
        out, self.i = s[self.i + 1:j], j + 1
        return out

    def bare(self) -> str:
        s, j = self.s, self.i
        while j < len(s) and s[j] not in ",}]\n":
            j += 1
        out = s[self.i:j].strip()
        self.i = j
        if not out:
            raise _Bad
        return out

    def scalar(self, v: str) -> dict:
        w = v.strip().lower()
        if re.fullmatch(r"-?\d+(\.\d+)?|true|false|null|none|true\s*[/|]\s*false|(<)?(number|integer|int|float|bool|boolean)(>)?(\s*\|\s*null)?", w):
            return {"type": "number"}
        got = int(_tokens(v, self.cpt)) + 2
        return {"type": "string", "_example_tokens": got} if got > self.st else {"type": "string"}

    def obj(self, depth) -> dict:
        self.i += 1
        props = {}
        while True:
            self.ws()
            c = self.s[self.i:self.i + 1]
            if c == "}":
                self.i += 1
                break
            if c in "\"'":
                k = self.quoted()
            else:
                m = re.match(r"[A-Za-z_$][\w$-]*", self.s[self.i:])
                if not m:
                    raise _Bad
                k, self.i = m.group(0), self.i + m.end()
            self.ws()
            if self.s[self.i:self.i + 1] != ":":
                raise _Bad
            self.i += 1
            props[k] = self.value(depth + 1)
            self.ws()
            if self.s[self.i:self.i + 1] == ",":
                self.i += 1
        if not props:
            raise _Bad
        return {"type": "object", "properties": props}

    def arr(self, depth) -> dict:
        self.i += 1
        items = []
        while True:
            self.ws()
            c = self.s[self.i:self.i + 1]
            if not c:
                raise _Bad
            if c == "]":
                self.i += 1
                break
            if self.s.startswith("...", self.i) or self.s.startswith("…", self.i):
                self.i += 3 if c == "." else 1
            else:
                items.append(self.value(depth + 1))
            self.ws()
            if self.s[self.i:self.i + 1] == ",":
                self.i += 1
        return {"type": "array", "items": _widest(items)}


def _widest(items: list):
    """The largest of the listed items, as the item schema (an object example stands for every item)."""
    objs = [x for x in items if x.get("type") == "object"]
    if objs:
        return max(objs, key=lambda x: len(x["properties"]))
    return max(items, key=lambda x: x.get("_example_tokens") or 0, default={"type": "string"})


def example_schemas(text: str, string_tokens: int = 40, chars_per_token: float = 4.0) -> list[dict]:
    """The JSON examples a prompt shows, read into plain schemas: objects, and lists of objects. Only in a prompt that names
    JSON (any language writes it so), so a brace in prose or code is not taken for the reply's shape."""
    text = (text or "")[:_MAX_TEXT]
    if "json" not in text.lower():
        return []
    if "{{" in text:
        text = text.replace("{{", "{").replace("}}", "}")      # a str.format template's escaped braces
    out = []
    for at, b in _blocks(text):
        try:
            r = _Reader(b, string_tokens, chars_per_token)
            got = r.value()
            r.ws()
            if r.i < len(b):
                continue
        except (_Bad, IndexError, RecursionError):
            continue
        if got.get("type") == "array" and got["items"].get("type") == "object":
            n = bound(text[text.rfind("\n", 0, at) + 1:at])      # "a JSON array (max 10 items): [...]" on the same line
            out.append({**got, **({"maxItems": n} if n else {})})
        elif got.get("type") == "object":
            out.append(got)
    return out


def example_keys(text: str) -> set[str]:
    """The field names of the JSON examples a prompt shows, at any depth."""
    out: set[str] = set()
    def walk(s):
        if isinstance(s, dict):
            for k, v in (s.get("properties") or {}).items():
                out.add(k)
                walk(v)
            walk(s.get("items"))
    for s in example_schemas(text):
        walk(s)
    return out


def example_tokens(text: str, string_tokens: int = 40, chars_per_token: float = 4.0) -> tuple[int | None, int]:
    """(the largest estimate over the prompt's JSON examples, how many were read). None with any example open-ended (a list
    with no bound next to its key): the reply's size is then not known from the prompt."""
    ex = example_schemas(text, string_tokens, chars_per_token)
    best = None
    for s in ex:
        got = schema_tokens(s, string_tokens, chars_per_token, text=text)
        if got is None:
            return None, len(ex)
        best = got if best is None else max(best, got)
    return best, len(ex)
