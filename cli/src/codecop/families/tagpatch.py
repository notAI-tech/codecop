"""The small tag-helper patch for a repository: printed, never applied.

A query tag (`codecop:<file>:<line>`, docs/query-tags.md) places a statement production ran on its call site with no
ambiguity, and is the only way to the ClickHouse reads no text or fragment places. Tagging every call site is not
realistic (often dozens of distinct callees per engine in one repository); one helper per client type that reads
its caller's file and line is. This module finds, per language and engine, the client calls the inventory's call
sites go through most, and prints a unified diff that adds one helper file per (language, engine) and wraps the calls
in the busiest wrapper functions. The user reviews and applies it; CodeCop never writes to the repository.
"""

from __future__ import annotations

import difflib
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

DEFAULTS = {"max_wrappers": 8}

HELPERS = {
    ("go", "clickhouse"): ("codecop_tag.go", """package {pkg}

import (
\t"context"
\t"fmt"
\t"runtime"
\t"strings"

\t"github.com/ClickHouse/clickhouse-go/v2"
)

// codecopTag sets the query's log_comment to the caller's file and line (docs/query-tags.md), so CodeCop places the
// statement production ran on the call site that sent it.
func codecopTag(ctx context.Context) context.Context {{
\t_, file, line, _ := runtime.Caller(2)
\tif i := strings.Index(file, "/{trim}/"); i >= 0 {{
\t\tfile = file[i+1:]
\t}}
\treturn clickhouse.Context(ctx, clickhouse.WithSettings(clickhouse.Settings{{"log_comment": fmt.Sprintf("codecop:%s:%d", file, line)}}))
}}
"""),
    ("go", "postgres"): ("codecop_tag.go", """package {pkg}

import (
\t"fmt"
\t"runtime"
\t"strings"
)

// codecopTag prefixes a statement with a comment naming the caller's file and line (docs/query-tags.md). PostgreSQL keeps
// the comment in the text pg_stat_statements stores for the shape; CodeCop reads it.
func codecopTag(sql string) string {{
\t_, file, line, _ := runtime.Caller(2)
\tif i := strings.Index(file, "/{trim}/"); i >= 0 {{
\t\tfile = file[i+1:]
\t}}
\treturn fmt.Sprintf("/* codecop:%s:%d */ %s", file, line, sql)
}}
"""),
    ("rust", "clickhouse"): ("codecop_tag.rs", """//! codecop_tag: the caller's file and line as the query's log_comment (docs/query-tags.md).
#[track_caller]
pub fn codecop_tag() -> String {{
    let at = std::panic::Location::caller();
    format!("codecop:{{}}:{{}}", at.file(), at.line())
}}
"""),
    ("rust", "postgres"): ("codecop_tag.rs", """//! codecop_tag: a comment naming the caller's file and line, kept by pg_stat_statements (docs/query-tags.md).
#[track_caller]
pub fn codecop_tag(sql: &str) -> String {{
    let at = std::panic::Location::caller();
    format!("/* codecop:{{}}:{{}} */ {{}}", at.file(), at.line(), sql)
}}
"""),
    ("python", "clickhouse"): ("codecop_tag.py", '''"""codecop_tag: the caller's file and line as the query's log_comment (docs/query-tags.md)."""
import inspect
import os

_ROOT = os.path.dirname(os.path.abspath(__file__))


def codecop_tag(settings=None):
    frame = inspect.stack()[2]
    return {{**(settings or {{}}), "log_comment": f"codecop:{{os.path.relpath(frame.filename, _ROOT)}}:{{frame.lineno}}"}}
'''),
    ("python", "postgres"): ("codecop_tag.py", '''"""codecop_tag: a comment naming the caller's file and line, kept by pg_stat_statements (docs/query-tags.md)."""
import inspect
import os

_ROOT = os.path.dirname(os.path.abspath(__file__))


def codecop_tag(sql):
    frame = inspect.stack()[2]
    return f"/* codecop:{{os.path.relpath(frame.filename, _ROOT)}}:{{frame.lineno}} */ {{sql}}"
'''),
}


def wrappers(inventory: dict) -> dict[tuple[str, str], list[dict]]:
    """(language, engine) -> the functions whose client calls carry the most call sites (wrappers first)."""
    out: dict[tuple[str, str], Counter] = defaultdict(Counter)
    where: dict[tuple, dict] = {}
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("kind") != "call" or s.get("engine") not in ("clickhouse", "postgres"):
            continue
        key = (s.get("language"), s["engine"])
        if key not in HELPERS:
            continue
        fn = (s["file"], s.get("symbol") or "", s.get("sink") or "")
        out[key][fn] += 1 + (5 if not s.get("known_sink", True) or s.get("resolution") == "parameter" else 0)
        where.setdefault((key, fn), s)
    return {k: [{"file": f, "symbol": sym, "sink": sink, "weight": n, "line": where[(k, (f, sym, sink))]["line"]}
                for (f, sym, sink), n in c.most_common()] for k, c in out.items()}


def _wrap_line(line: str, lang: str, engine: str) -> str | None:
    if lang == "go" and engine == "clickhouse":
        new = re.sub(r"\.(Query|QueryRow|Exec|Select)\(\s*ctx\b", r".\1(codecopTag(ctx)", line, count=1)
    elif lang == "go":
        new = re.sub(r"\.(Query|QueryRow|Exec|QueryContext|QueryRowContext|ExecContext)\((\s*ctx\s*,\s*)(\w+)", r".\1(\2codecopTag(\3)", line, count=1)
    elif lang == "python" and engine == "clickhouse":
        new = re.sub(r"\.(query|command|query_df|query_arrow)\((.*)\)\s*$", lambda m: f".{m.group(1)}({m.group(2)}, settings=codecop_tag())"
                     if "settings=" not in m.group(2) else m.group(0), line, count=1)
    elif lang == "python":
        new = re.sub(r"\.(execute|fetch|fetchrow|fetchval)\(\s*(\w+)", r".\1(codecop_tag(\2)", line, count=1)
    elif lang == "rust" and engine == "postgres":
        new = re.sub(r"sqlx::query(_as|_scalar)?(::<[^>]*>)?\(\s*(&?\w+)", r"sqlx::query\1\2(&codecop_tag(\3)", line, count=1)
    else:
        new = re.sub(r"\.query\(\s*(&?\w+)\s*\)", r".query(\1).with_option(\"log_comment\", codecop_tag())", line, count=1)
    return new if new != line else None


def patch(root: Path, inventory: dict, settings: dict | None = None) -> tuple[str, list[dict]]:
    """(unified diff text, the wrappers it changes). Reads the repository; writes nothing."""
    cfg = {**DEFAULTS, **(settings or {})}
    root = Path(root)
    diffs: list[str] = []
    changed: list[dict] = []
    trim = root.name
    for (lang, engine), ws in sorted(wrappers(inventory).items()):
        edits: dict[str, list[str]] = {}
        for w in ws[: int(cfg["max_wrappers"])]:
            path = root / w["file"]
            try:
                lines = edits.get(w["file"]) or path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            except OSError:
                continue
            i = int(w["line"]) - 1
            for j in range(max(0, i - 2), min(len(lines), i + 4)):
                new = _wrap_line(lines[j], lang, engine)
                if new:
                    lines[j] = new
                    edits[w["file"]] = lines
                    changed.append({**w, "language": lang, "engine": engine, "edited_line": j + 1})
                    break
        if not edits:
            continue
        first = sorted(edits)[0]
        name, body = HELPERS[(lang, engine)]
        pkg = os.path.basename(os.path.dirname(first)) or "main"
        if lang == "go":
            src = (root / first).read_text(encoding="utf-8", errors="replace")
            m = re.search(r"^package\s+(\w+)", src, re.M)
            pkg = m.group(1) if m else pkg
        helper_path = os.path.join(os.path.dirname(first), name if not (root / os.path.dirname(first) / name).exists() else f"codecop_tag_{engine}{os.path.splitext(name)[1]}")
        text = body.format(pkg=pkg, trim=trim)
        diffs.append("".join(difflib.unified_diff([], text.splitlines(keepends=True), "/dev/null", f"b/{helper_path}")))
        for f, lines in sorted(edits.items()):
            old = (root / f).read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            diffs.append("".join(difflib.unified_diff(old, lines, f"a/{f}", f"b/{f}")))
    head = ("# CodeCop query-tag helpers (docs/query-tags.md). Review, then apply with `git apply`; CodeCop never applies it.\n"
            "# Rust: add `mod codecop_tag;` where the helper lands and import it; Python: import codecop_tag in the edited files.\n")
    return head + "".join(diffs), changed
