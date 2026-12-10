"""The source text the finders read: the repository's server files by language, each with comments blanked (`nocom`),
comments and string contents blanked (`code`, same offsets), its functions (transaction kind's text reader), and small
helpers. Nothing is parsed by a compiler, imported or run.
"""

from __future__ import annotations

import bisect
import io
import re
import tokenize
from functools import cached_property
from pathlib import Path

LANG = {".py": "python", ".go": "go", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".js": "typescript",
        ".mjs": "typescript", ".cjs": "typescript", ".kt": "kotlin", ".java": "java", ".rs": "rust", ".ex": "elixir",
        ".exs": "elixir", ".rb": "ruby"}
SCHEMA_EXT = (".sql", ".prisma")
# folders that hold no server code a request or job runs (browser bundles, generated code, fixtures, seeds, docs)
NOT_SERVER = re.compile(r"(^|/)(node_modules|vendor|third_party|dist|build|out|\.next|coverage|docs?|examples?|samples?|"
                        r"fixtures?|seeds?|seeders?|mocks?|__mocks__|e2e|cypress|playwright|storybook|stories|public|static|"
                        r"assets|frontend|client|web|ui|mobile|ios|android)(/|$)|(^|\/)seed\w*\.\w+$|\.d\.ts$|\.min\.js$|(^|/)(gen|generated)(/|$)|"
                        r"\.(?:pb|gen|generated)\.\w+$|_pb2\.py$|(^|/)(scripts?|tools?|bin|benchmarks?)/|(^|/)manage\.py$")
MIGRATION = re.compile(r"(^|/)(migrations?|alembic|migrate|db/migrate|schema)(/|$)", re.I)


def lang_of(rel: str) -> str:
    return LANG.get(Path(rel).suffix.lower(), "")


def server_files(root: Path, files: list[str]) -> list[str]:
    """The files a finder reads for code: a known language, not a test, not browser or generated code, not a migration."""
    from ..discover.base import is_test_path
    return [f for f in files if lang_of(f) and not is_test_path(f) and not NOT_SERVER.search(f) and not MIGRATION.search(f)]


def schema_files(files: list[str]) -> list[str]:
    """Where tables are defined: .sql and .prisma files (migrations included), and the model files the ORMs read."""
    from ..discover.base import is_test_path
    return [f for f in files if f.endswith(SCHEMA_EXT) and not is_test_path(f) and "node_modules/" not in f]


def _mask_python(text: str) -> tuple[str, str]:
    """(code, nocom) for Python: comments blanked in both, string contents blanked in `code` (same offsets)."""
    code, nocom = list(text), list(text)
    lines = [0] + [m.end() for m in re.finditer(r"\n", text)]

    def off(rc):
        r, c = rc
        return lines[r - 1] + c if r - 1 < len(lines) else len(text)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                a, b = off(tok.start), off(tok.end)
                for k in range(a, min(b, len(text))):
                    code[k] = nocom[k] = " "
            elif tok.type == tokenize.STRING or tok.type in (getattr(tokenize, "FSTRING_MIDDLE", -1),):
                a, b = off(tok.start), off(tok.end)
                q = 3 if tok.string.endswith(('"""', "'''")) else 1
                a2 = a + len(tok.string) - len(tok.string.lstrip("rbuRBUfF")) + q
                for k in range(a2, max(a2, b - q)):
                    if code[k] != "\n":
                        code[k] = " "
    except (tokenize.TokenError, IndentationError, SyntaxError):
        for m in re.finditer(r"#[^\n]*", text):
            for k in range(m.start(), m.end()):
                code[k] = nocom[k] = " "
    return "".join(code), "".join(nocom)


def _mask_hash(text: str) -> tuple[str, str]:
    """Ruby and Elixir: `#` comments blanked; string contents blanked in `code` (double and single quotes, one line)."""
    nocom = re.sub(r"(?m)(^|[^\"'#{\w])#(?!\{)[^\n]*", lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), text)
    code = re.sub(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'", lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + m.group(0)[-1], nocom)
    return code, nocom


class Src:
    def __init__(self, rel: str, text: str, lang: str):
        self.rel, self.text, self.lang = rel, text, lang
        self.lines = text.splitlines()
        self._starts = [0] + [m.end() for m in re.finditer(r"\n", text)]

    @cached_property
    def masked(self) -> tuple[str, str]:
        if self.lang == "python":
            return _mask_python(self.text)
        if self.lang in ("ruby", "elixir"):
            return _mask_hash(self.text)
        from ..kinds.resultset.braces import mask
        code, nocom = mask(self.text, {"kotlin": "java", "javascript": "typescript"}.get(self.lang, self.lang))
        return code, nocom

    @property
    def code(self) -> str:
        return self.masked[0]

    @property
    def nocom(self) -> str:
        return self.masked[1]

    @cached_property
    def funcs(self) -> list[dict]:
        """[{name, start, end}] 1-based lines, from the transaction kind's text reader."""
        from ..kinds.transaction import shapes
        lang = {"kotlin": "java"}.get(self.lang, self.lang)
        try:
            got = shapes.functions(self.nocom.splitlines(), lang)
        except Exception:       # noqa: BLE001 -- a file the reader cannot split is read without functions
            got = []
        return [{"name": f["name"], "start": f["start"] + 1, "end": f["end"] + 1} for f in got]

    def line_of(self, pos: int) -> int:
        return bisect.bisect_right(self._starts, pos)

    def line(self, n: int) -> str:
        return self.lines[n - 1] if 0 < n <= len(self.lines) else ""

    def func_at(self, line: int) -> dict | None:
        best = None
        for f in self.funcs:
            if f["start"] <= line <= f["end"] and (best is None or f["start"] >= best["start"]):
                best = f
        return best

    def span(self, a: int, b: int, which: str = "nocom") -> str:
        """Lines a..b (1-based, inclusive) of `nocom` (default), `code` or `text`."""
        src = {"nocom": self.nocom, "code": self.code, "text": self.text}[which]
        lo = self._starts[a - 1] if 0 < a <= len(self._starts) else 0
        hi = self._starts[b] if b < len(self._starts) else len(src)
        return src[lo:hi]

    def body(self, line: int, which: str = "nocom") -> tuple[str, int]:
        """The innermost function's text around `line` and its first line (or a 40-line window)."""
        f = self.func_at(line)
        if f:
            return self.span(f["start"], f["end"], which), f["start"]
        a = max(1, line - 20)
        return self.span(a, line + 20, which), a

    def finditer(self, rx: re.Pattern, which: str = "nocom"):
        """(line, match) of every match in the masked text."""
        src = {"nocom": self.nocom, "code": self.code, "text": self.text}[which]
        for m in rx.finditer(src):
            yield self.line_of(m.start()), m


def norm(text: str) -> str:
    return " ".join(str(text).split())
