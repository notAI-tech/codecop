"""A prompt as the code builds it: a list of parts in the order the provider receives them, each part either text written in
the repository (`lit`: a literal, a constant, a prompt file), a value that changes per call (`var`: a parameter, the
request, the clock, the conversation so far), a value the same on every call of a run whose text is not in the code (`same`:
configuration read from a file at a fixed path, today's date) or a value the reader could not follow (`unk`). Nothing of the repository runs:
the parts are read from its source.

From the parts: the prefix a provider's cache can reuse (text written in the code, before the first part that changes per
call) and the prefix it could reuse if the parts that change were moved after the fixed text of the head (tools, system or
developer messages). Tokens are counted with tiktoken's o200k_base encoding (exact for OpenAI models, close for others, which
tokenize differently). Without tiktoken or its encoding file (fetched once, then cached; not reachable offline) they are
estimated from characters (`chars_per_token`, 4 by default, and `wide_chars_per_token`, 1.5, for scripts where a character
is often a token of its own). `measure` says which counter was used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

LIT, VAR, UNK, SAME = "lit", "var", "unk", "same"


@dataclass
class Part:
    kind: str                   # lit | var | unk | same
    text: str = ""              # lit: the text; var / unk: the expression it came from (cut)
    where: str = ""             # file:line of the expression

    @property
    def chars(self) -> int:
        return len(self.text) if self.kind == LIT else 0


@dataclass
class Message:
    role: str                   # tools | system | developer | user | assistant | history | contents
    parts: list[Part] = field(default_factory=list)

    @property
    def head(self) -> bool:
        """Text the provider receives before the conversation: tools, a system or developer instruction."""
        return self.role in ("tools", "system", "developer", "schema")


def lit(text: str, where: str = "") -> list[Part]:
    return [Part(LIT, text, where)] if text else []


def var(label: str, where: str = "") -> list[Part]:
    return [Part(VAR, label[:120], where)]


def unk(label: str, where: str = "") -> list[Part]:
    return [Part(UNK, label[:120], where)]


def same(label: str, where: str = "") -> list[Part]:
    return [Part(SAME, label[:120], where)]


def either(a: list[Part], b: list[Part], label: str, where: str = "") -> list[Part]:
    """One of two values chosen per call (`c ? a : b`): the larger when both are fixed; else the fixed text both begin with
    (`c ? T + extra : T`), then a part that changes; else a part that changes."""
    if static(a) and static(b):
        return a if len(text_of(a)) >= len(text_of(b)) else b
    def head(ps):
        out = []
        for p in ps:
            if p.kind != LIT:
                break
            out.append(p.text)
        return "".join(out)
    ha, hb = head(a), head(b)
    n = 0
    while n < min(len(ha), len(hb)) and ha[n] == hb[n]:
        n += 1
    return (lit(ha[:n], where) if n >= 20 else []) + var(label, where)


def static(parts: list[Part]) -> bool:
    return all(p.kind == LIT for p in parts)


def text_of(parts: list[Part]) -> str:
    return "".join(p.text for p in parts if p.kind == LIT)


# Characters a tokenizer takes many to a token (Latin script, digits, punctuation) and the rest (CJK, Hangul, Thai and other
# scripts, where one character is often a whole token): counted apart, at `chars_per_token` and `wide_chars_per_token`.
_NARROW_MAX = 0x2FF


ENCODING = "o200k_base"
_enc = None         # None: not tried yet; False: tried, not available (estimate from characters)


def _encoder():
    global _enc
    if _enc is None:
        try:
            import tiktoken
            _enc = tiktoken.get_encoding(ENCODING)
        except Exception:       # noqa: BLE001 -- not installed, or the encoding file can't be fetched: estimate instead
            _enc = False
    return _enc or None


def counter() -> str:
    """The counter `tokens` uses in this process: the encoding's name, or "chars" (estimated from characters)."""
    return ENCODING if _encoder() else "chars"


@lru_cache(maxsize=16384)
def _count(text: str) -> int:
    return len(_encoder().encode(text, disallowed_special=()))


def estimate(text: str, chars_per_token: float = 4.0, wide_chars_per_token: float = 1.5) -> float:
    wide = sum(1 for ch in text if ord(ch) > _NARROW_MAX)
    return (len(text) - wide) / max(chars_per_token, 1.0) + wide / max(wide_chars_per_token, 0.5)


def tokens(text: str, chars_per_token: float = 4.0, wide_chars_per_token: float = 1.5) -> float:
    """Tokens in `text`: counted with the encoding when it is available, else estimated from characters."""
    if not text:
        return 0.0
    if _encoder():
        return float(_count(text))
    return estimate(text, chars_per_token, wide_chars_per_token)


def measure(msgs: list[Message], chars_per_token: float = 4.0, wide_chars_per_token: float = 1.5) -> dict:
    """The cache facts of one request.

    prefix_chars   text written in the code before the first part that changes or could not be read
    first          that part: {kind, text, where, role} (None: every part is fixed)
    fixed_chars    every part written in the code
    head_chars     the fixed text of the head messages (tools, system, developer)
    after_chars    the prefix once the changing parts of the head move after its fixed text: the head's fixed text, then the
                   fixed text of the first message after the head up to its first changing part
    *_tokens       the same in tokens; counter: how they were counted (the encoding's name, or "chars": estimated)
    """
    flat = [(m, p) for m in msgs for p in m.parts]
    tk = lambda p: tokens(p.text, chars_per_token, wide_chars_per_token) if p.kind == LIT else 0.0      # noqa: E731
    prefix, prefix_t, first = 0, 0.0, None
    for m, p in flat:
        if p.kind != LIT and m.role == "tools" or p.kind == SAME:
            continue        # tool definitions built in code, configuration, the date: the same per run, not counted (not read)
        if p.kind != LIT:
            first = {"kind": p.kind, "text": p.text, "where": p.where, "role": m.role}
            break
        prefix += p.chars
        prefix_t += tk(p)
    fixed = sum(p.chars for _, p in flat)
    fixed_t = sum(tk(p) for _, p in flat)
    head = [m for m in msgs if m.head]
    head_chars = sum(p.chars for m in head for p in m.parts)
    after, after_t = head_chars, sum(tk(p) for m in head for p in m.parts)
    rest = [m for m in msgs if not m.head]
    if rest:
        for p in rest[0].parts:
            if p.kind != LIT:
                break
            after += p.chars
            after_t += tk(p)
    # the first message after the head, when the head is all fixed and that message's first changing part comes before
    # more fixed text (a template with the per-call values near its top): the fixed text after that part is never reused
    tail, tail_t = 0, 0.0
    if rest and first is not None and first.get("role") == rest[0].role and not any(p.kind not in (LIT, SAME) for m in head for p in m.parts):
        seen = False
        for p in rest[0].parts:
            if p.kind == SAME:
                continue
            if p.kind != LIT:
                seen = True
            elif seen:
                tail += p.chars
                tail_t += tk(p)
    head_unknown = sum(1 for m in head for p in m.parts if p.kind == UNK)
    return {"tail_chars": tail, "tail_tokens": int(round(tail_t)), "prefix_chars": prefix, "fixed_chars": fixed, "head_chars": head_chars, "after_chars": max(after, prefix),
            "prefix_tokens": int(round(prefix_t)), "after_tokens": int(round(max(after_t, prefix_t))), "fixed_tokens": int(round(fixed_t)),
            "counter": counter(), "first": first, "head_unknown": head_unknown, "messages": [m.role for m in msgs]}


def describe(msgs: list[Message], limit: int = 12) -> list[dict]:
    """The request's parts in order, for the finding's evidence: role, kind, characters or the expression."""
    out = []
    for m in msgs:
        for p in m.parts:
            if len(out) >= limit:
                return out
            out.append({"role": m.role, "kind": p.kind, "chars": p.chars, "text": p.text[:60] if p.kind != LIT else "", "where": p.where})
    return out


_OTHER_STOP = __import__("re").compile(r"""\s*[!=]==?\s*['"`](refusal|tool_use|tool_calls|function_call|content_filter|safety|"""
                                       r"""pause_turn|recitation|SAFETY|RECITATION|tool-calls|content-filter)['"`]""")


def finish_checked(body: str, rx, depth: int = 0) -> bool:
    """The code reads why the reply stopped in a way that can see a cut: the finish or stop reason compared or tested in a
    condition (logging or storing it is not a check), unless it is compared only with a reason that is not the length
    limit (a refusal, a tool call, a filter). A truncation or incomplete flag counts wherever it is read."""
    import re
    for h in rx.finditer(body):
        word = h.group(0)
        if "truncat" in word.lower() or "incomplete" in word.lower():
            if _flag_read(body, h.start(), h.end()):
                return True
            continue
        if _OTHER_STOP.match(body, h.end()):
            continue
        if re.match(r"\s*(?:[!=]==?|\bnot\s+in\b|\bin\b|\?(?![.?])|&&|\band\b)", body[h.end():h.end() + 20]):
            return True
        line = body[body.rfind("\n", 0, h.start()) + 1:h.start()]
        if re.search(r"\b(if|elif|while|switch|case|assert|match|when)\b|(?<![!=])!\s*\(?\s*[\w.?\[\]'\"]*$|\bnot\s+[\w.\[\]'\"]*$", line):
            return True
        kept = re.match(r"\s*(?:const|let|var)?\s*(\w+)\s*(?::\s*\w+)?\s*=\s*[\w.?\[\]'\"]*$", line)
        if kept and depth < 2 and finish_checked(body[h.end():], re.compile(rf"\b{kept.group(1)}\b"), depth + 1):
            return True     # kept in a variable, then tested
    return False


def _flag_read(body: str, start: int, end: int) -> bool:
    """A truncation or incomplete flag read as a value (`res.truncated`, `if (isIncomplete)`, `status === 'incomplete'`), not
    the word in a comment or in text (`'... [truncated]'`), and not a function that truncates the input (`truncate(text)`)."""
    import re
    a = start
    while a > 0 and (body[a - 1].isalnum() or body[a - 1] in "_$"):
        a -= 1
    b = end
    while b < len(body) and (body[b].isalnum() or body[b] in "_$"):
        b += 1
    if re.match(r"\s*\(", body[b:b + 5]):
        return False
    line = body[body.rfind("\n", 0, a) + 1:a]
    if re.search(r"//|#|/\*|^\s*\*", re.sub(r"(['\"`]).*?\1", "", line)):
        return False
    bare = re.sub(r"\\.", "", line)
    inside = any(bare.count(q) % 2 for q in "'\"`")
    # a quoted reason compared with the status (`status === 'incomplete'`) is a read; other text in quotes is not
    return not inside or bool(re.search(r"[!=]==?\s*['\"`]$", bare))


def from_wrapper(caller: dict, wrapper: dict) -> dict:
    """What a caller of a wrapper does with a reply, given what the wrapper does first: a wrapper that checks why the reply
    stopped covers every caller, and a wrapper that parses the reply decides what a cut reply does (it fails or falls back
    there) unless the caller parses it too."""
    use = dict(caller)
    if wrapper.get("finish_checked"):
        use["finish_checked"] = True
    if wrapper.get("on_cut") and not use.get("on_cut"):
        use["on_cut"], use["parsed"] = wrapper["on_cut"], True
    if wrapper.get("json") and not use.get("json"):     # the wrapper parses the reply's text as JSON for every caller
        use["json"] = wrapper["json"]
    return use
