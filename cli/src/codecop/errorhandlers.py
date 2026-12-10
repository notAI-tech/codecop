"""The framework's global error handlers in a repository, as facts for the provers and their reviewers: an error the code
raises may be mapped to a status by a handler far from the line that raises it (FastAPI or Starlette exception
handlers, Flask error handlers, Django middleware or handler500, DRF's EXCEPTION_HANDLER, Express error middleware,
NestJS exception filters, Next.js error pages, Spring controller advice, Rails rescue_from, Gin or Echo recovery).
Before a proof calls an error unhandled or names a status code, it reads these. Found by text, read-only, no code runs."""

from __future__ import annotations

import functools
import os
import re
from pathlib import Path

EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rb", ".java", ".kt", ".php", ".cs"}
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".codecop", "dist", "build", ".next", "vendor", "site-packages"}
PATTERN = re.compile(
    r"exception_handler\s*\(|add_exception_handler\s*\(|exception_handlers\s*=|\.errorhandler\s*\(|register_error_handler\s*\("
    r"|^\s*handler(?:400|403|404|500)\s*=|def\s+process_exception\s*\(|['\"]EXCEPTION_HANDLER['\"]"
    r"|\.use\s*\(\s*(?:async\s*)?(?:function\s*\w*\s*)?\(\s*err\w*\s*(?::\s*\w+\s*)?,\s*req\w*|@Catch\s*\(|useGlobalFilters\s*\(|APP_FILTER"
    r"|@ControllerAdvice|@RestControllerAdvice|rescue_from\s|HTTPErrorHandler|gin\.Recovery|\.setErrorHandler\s*\(|app\.on\(\s*['\"]error",
    re.M)
PAGES = re.compile(r"(^|/)(global-error|error|_error|500)\.(tsx|jsx|ts|js)$")


def found(root: Path, cap: int = 12, max_files: int = 20000) -> list[str]:
    """`path:line: text` of each global error handler (at most `cap`), Next.js error pages included."""
    root = Path(root)
    out: list[str] = []
    seen = 0
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP and not x.startswith("."))
        for name in sorted(files):
            p = Path(d) / name
            if p.suffix not in EXTS:
                continue
            seen += 1
            if seen > max_files or len(out) >= cap:
                return out
            rel = p.relative_to(root).as_posix()
            if "test" in rel.lower().split("/")[0] or "/tests/" in f"/{rel}" or "/__tests__/" in f"/{rel}":
                continue
            if PAGES.search(rel) and ("/app/" in f"/{rel}" or "/pages/" in f"/{rel}"):
                out.append(f"{rel}:1: an error page of the framework")
                continue
            try:
                text = p.read_text(errors="replace")
            except OSError:
                continue
            if len(text) > 400_000:
                continue
            for m in PATTERN.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                out.append(f"{rel}:{line}: {text.splitlines()[line - 1].strip()[:160]}")
                if len(out) >= cap:
                    return out
    return out


@functools.lru_cache(maxsize=8)
def facts(root: Path) -> str:
    """The prompt's section: the handlers found, or that none was found by text (once per repository and process)."""
    got = found(root)
    if not got:
        return ("No global error handler was found by text search (FastAPI/Starlette, Flask, Django, Express, NestJS, Next.js, "
                "Spring, Rails, Gin/Echo). Check the app's setup yourself before calling an error unhandled.")
    return "Global error handlers found by text search (read the ones on the path before calling an error unhandled):\n" + \
        "\n".join(f"- {x}" for x in got)
