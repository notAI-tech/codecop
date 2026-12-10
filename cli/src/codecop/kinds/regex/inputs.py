"""Where the text a regex runs on comes from, and whether a verified fix is worth doing at the size that text plausibly has.

A super-linear regex is slow only on long text. The curve is measured up to `max_input_bytes`; what matters is the length
the text has in production. The source of the text is read from the call (the expression the pattern runs on, the
function's name, the site's entry points), never from a repository's own names:

  setting         an environment variable, a config or settings field, a constant: sized at deploy, short
  error_text      an error, its message or stack, inside an error handler or sanitiser
  short_field     an identifier-like field (a domain, a name, an email, a URL, a slug, an id ...)
  external_text   a request body or query, a file's contents, a document, a prompt: text of meaningful size; it counts
                  only when the site is on a request, job or consumer path or reads it from a request or a file
  unknown         none of the above

The size judged at: an `expect` learning about the function, the file or the repository (key text_chars) first; else the
class's stated size (`[kinds.regex] input_chars`); for external text the `expect` default (text_chars) with an open
question; unknown text is "sized by assumption": the verdict waits on that question (never a headline win). A verified fix
whose saving at that size is under `[blockers] negligible_saved_ms` is a "Low value fix" (nothing_to_gain, negligible_gain).
"""

from __future__ import annotations

import math
import re

CLASS_CHARS = {"setting": 256, "short_field": 256, "error_text": 2048}
CLASS_WORDS = {"setting": "a setting (sized at deploy)", "short_field": "a short field", "error_text": "an error's text",
               "external_text": "request or file text", "unknown": "text of unknown origin"}
SETTING = re.compile(r"process\.env|import\.meta\.env|\benv\.|\bos\.environ|\bgetenv\(|\bEnv\(|\b(?:config|settings|cfg|conf)\.\w|"
                     r"\bSettings\.|\bConfig\.", re.I)
ERROR_WORDS = {"err", "error", "errors", "e", "ex", "exc", "exception", "stack", "stacktrace", "trace", "traceback"}
ERROR_FN = re.compile(r"(?i)err(or)?|exception|stack|traceback")
EXTERNAL_EXPR = re.compile(r"\b(?:req|request|ctx\.request|ctx\.req|c\.req)\b\.|\breadFile(?:Sync)?\(|\.read\(\)|\bread_text\(|"
                           r"\bopen\(|\bstdin\b|\.text\(\)|\.json\(\)|\bbody\b|\bfile\.", re.I)
TEXT_WORDS = {"text", "texts", "body", "content", "contents", "query", "sql", "html", "markdown", "md", "input", "payload", "document",
              "doc", "docs", "prompt", "description", "comment", "comments", "log", "logs", "csv", "json", "xml", "yaml", "source",
              "template", "message", "messages", "transcript", "page", "article", "post", "note", "notes", "chunk", "chunks",
              "response", "output", "data", "raw", "blob", "file", "string", "str", "s"}
SHORT_WORDS = {"domain", "domains", "host", "hostname", "url", "uri", "origin", "email", "mail", "name", "username", "slug", "id",
               "uuid", "key", "token", "path", "pathname", "filename", "title", "label", "tag", "tags", "phone", "locale", "lang",
               "language", "country", "currency", "version", "ip", "address", "code", "status", "type", "kind", "mode", "method",
               "scheme", "prefix", "suffix", "ext", "extension", "header", "cookie", "color", "colour", "date", "time", "timezone",
               "zone", "region", "env", "level", "role", "user", "account", "org", "organization", "company", "site", "handle",
               "nickname", "currency", "symbol", "unit", "format", "field", "column", "table", "sort", "order", "search", "q",
               "term", "keyword", "city", "zip", "postcode", "hash", "sha", "ref", "branch", "tld", "port", "protocol"}
REQUEST_ENTRY = {"http", "consumer", "job", "workflow", "activity"}


_CONVERT = re.compile(r"^(?:str|String|repr|unicode|text_type|to_string|toString)\s*\(")
_GETATTR = re.compile(r"^getattr\s*\(\s*([A-Za-z_]\w*(?:\.\w+)*)\s*,\s*[\"'](\w+)[\"']")


def _unwrap(arg: str) -> str:
    """The text a conversion wraps: `str(getattr(exc, "message", "") or exc)` -> `exc.message`, `String(err)` -> `err`."""
    t = (arg or "").strip()
    for _ in range(4):
        m = _CONVERT.match(t)
        if m:
            depth, end = 0, len(t)
            for i in range(m.end() - 1, len(t)):
                depth += {"(": 1, ")": -1}.get(t[i], 0)
                if depth == 0:
                    end = i
                    break
            t = t[m.end():end].strip()
            continue
        g = _GETATTR.match(t)
        if g:
            t = f"{g.group(1)}.{g.group(2)}"
        break
    return t


def _root(arg: str) -> str:
    """The leftmost name chain of the expression the pattern runs on: `(a.b || c).trim()` -> `a.b`, `companyName .normalize()`
    -> `companyName`, `str(getattr(exc, "message", ""))` -> `exc.message`."""
    t = _unwrap(arg).lstrip("(").strip()
    m = re.match(r"(?:await\s+)?([A-Za-z_$][\w$]*(?:\??\.[A-Za-z_$][\w$]*)*)", t)
    if not m:
        return ""
    chain = re.sub(r"\?\.", ".", m.group(1)).split(".")
    # drop the methods called on it (`query.trim` is `query`)
    while len(chain) > 1 and re.search(re.escape(".".join(chain)) + r"\s*\(", re.sub(r"\?\.", ".", t)):
        chain = chain[:-1]
    return ".".join(chain)


def _words(name: str) -> list[str]:
    parts = re.split(r"[._$]+|(?<=[a-z0-9])(?=[A-Z])", name or "")
    return [p.lower() for p in parts if p]


def classify(c: dict) -> dict:
    """{class, basis}: where the text the pattern runs on comes from (module docstring)."""
    arg = str(c.get("arg") or "")
    fn = str(c.get("symbol") or c.get("function") or "").split(".")[-1]
    root = _root(arg)
    words = _words(root)
    last = words[-1] if words else ""
    on_path = any((o or {}).get("kind") in REQUEST_ENTRY for o in c.get("origins") or [] if isinstance(o, dict))
    if words and words[0] in ERROR_WORDS - {"e"}:      # `e` is as often an event
        # an error object's text (`exc.message`): the word that marked the call as request text is the error's attribute
        return {"class": "error_text", "basis": f"`{root}` is an error's text"}
    if c.get("flows") == "request":
        return {"class": "external_text", "basis": "the request's text flows into the call"}
    if SETTING.search(arg) or (root and re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", root.split(".")[-1])):
        return {"class": "setting", "basis": f"`{(root or arg)[:40]}` is a setting or a constant"}
    if words and (words[0] in ERROR_WORDS or last in ERROR_WORDS or (ERROR_FN.search(fn) and last in TEXT_WORDS | {"msg", ""})):
        return {"class": "error_text", "basis": f"`{root or arg[:40]}` is an error's text" + (f" (in {fn})" if ERROR_FN.search(fn) else "")}
    if last in SHORT_WORDS:
        return {"class": "short_field", "basis": f"`{root}` is a short field ({last})"}
    if EXTERNAL_EXPR.search(arg):
        return {"class": "external_text", "basis": f"`{arg[:40]}` reads a request or a file"}
    if last in TEXT_WORDS and on_path:
        return {"class": "external_text", "basis": f"`{root}` is text on a request or job path"}
    return {"class": "unknown", "basis": f"where `{(root or arg or 'the text')[:40]}` comes from is not in the call"}


CONTENT_DIR = re.compile(r"(^|/)(content|contents)/", re.I)
CONTENT_SOURCE = re.compile(r"\.mdx\b|\bMDX\b|gray-matter|contentlayer|content-collections|fumadocs|next-mdx-remote|@next/mdx|\bvelite\b|astro:content")
COMPONENT_TAG = re.compile(r"^\^?<\(?/?\??\)?[A-Z][A-Za-z]+")


def own_content(root, rel: str, pattern: str = "") -> bool:
    """The text is content shipped in the repository (MDX pages a content pipeline reads at build or serves as written): a
    file under content/ that names an MDX library or whose pattern looks for a JSX component tag. Nobody outside writes it."""
    if not rel or not CONTENT_DIR.search(rel):
        return False
    if COMPONENT_TAG.search(pattern or ""):
        return True
    if root is None:
        return False
    try:
        with open(f"{root}/{rel}", encoding="utf-8", errors="replace") as fh:
            return bool(CONTENT_SOURCE.search(fh.read(200_000)))
    except OSError:
        return False


def crosses(curve: dict | None, ms: float, cap: float) -> int | None:
    """The smallest length, inside what was measured and up to `cap`, at which the time as written reaches `ms`."""
    top = min(measured_to(curve), cap)
    if not top or (time_at(curve, top) or 0) < ms:
        return None
    lo, hi = 1.0, top
    for _ in range(24):
        mid = (lo + hi) / 2
        if (time_at(curve, mid) or 0) >= ms:
            hi = mid
        else:
            lo = mid
    return int(math.ceil(hi))


def ms_words(ms: float) -> str:
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms:.0f} ms"


def stall_from(j: dict, st: dict) -> dict | None:
    """{ms, from_chars}: the smallest measured length at which one match takes `stall_ms` as written, when the pattern grows
    faster than linear on the measured points; None when it never does inside what was measured."""
    if (j.get("order") or "") not in ("exponential", "cubic", "quadratic", "super-linear"):
        return None
    stall = float(st.get("stall_ms", 100))
    x = crosses(j.get("curve"), stall, measured_to(j.get("curve")))
    return {"ms": stall, "from_chars": x, "stall_ms": stall} if x else None


def measured_to(curve: dict | None) -> float:
    """The largest text length the curve was measured at (0 when none)."""
    return max((float(p[0]) for p in (curve or {}).get("points") or [] if p[1] is not None), default=0.0)


def time_at(curve: dict | None, n: float) -> float | None:
    """ms at `n` characters along a measured curve: log-log between the measured points, the fitted slope past them."""
    pts = sorted((float(p[0]), float(p[1])) for p in (curve or {}).get("points") or [] if p[1] is not None and p[0] > 0 and p[1] > 0)
    if not pts:
        return None
    if len(pts) == 1:
        return pts[0][1] * n / pts[0][0]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= n <= x1:
            k = math.log(y1 / y0) / math.log(x1 / x0) if x1 > x0 else 1.0
            return y0 * (n / x0) ** k
    if n < pts[0][0]:
        return pts[0][1] * n / pts[0][0]        # below the smallest size: no faster than linear (a lower bound)
    (x0, y0), (x1, y1) = pts[-2], pts[-1]
    k = max(1.0, math.log(y1 / y0) / math.log(x1 / x0)) if x1 > x0 else 1.0
    return y1 * (n / x1) ** k


def saved_at(before: dict | None, after: dict | None, n: float) -> float | None:
    b = time_at(before, n)
    if b is None:
        return None
    a = time_at(after, n) or 0.0
    return max(b - a, 0.0)


def matters_from(before: dict | None, after: dict | None, limit: float, start: float, cap: float = 1e9) -> int | None:
    """The smallest length (doubling from `start`, then halved back) at which the saving reaches `limit`."""
    n = max(start, 1.0)
    while n <= cap:
        s = saved_at(before, after, n)
        if s is not None and s >= limit:
            lo = n / 2
            for _ in range(12):
                mid = (lo + n) / 2
                if (saved_at(before, after, mid) or 0) >= limit:
                    n = mid
                else:
                    lo = mid
            return int(math.ceil(n))
        n *= 2
    return None


def human(n: float) -> str:
    for unit, size in (("M", 1e6), ("K", 1e3)):
        if n >= size:
            return f"{n / size:.3g}{unit}"
    return f"{int(n):,}"
