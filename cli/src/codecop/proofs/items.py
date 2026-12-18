"""What a change must prove: the changed screens, queries, loops, model calls and other code, read from the changed
files and the few files needed to resolve them. No agent, no sandbox, no earlier scan.

Readers reused, each on the changed files only:
  queries, loops   discover (include = the changed source files, the schema files, the files they import, their
                   folders' files) and patterns.detect on that inventory
  model calls      the llm kind's readers through the same discover call
  screens          kinds/ui/inventory.changed (the changed interactive elements) and kinds/ui/states.must_show with the
                   product profile (kinds/ui/profile)
  other code       the changed functions no item above sits in (the call graph's function index). Counted, not listed
                   (ctx.other_code; [prove] list_other_code or --all lists them): no rule checks a plain function. One is
                   listed only when the person marked it hot in codecop.toml [heat.entries] (`file:symbol`).
  reached          reach.py: statements in unchanged code that a call the change adds now reaches (query and loop rows)

An item's id holds no line number: kind, file, function or element, and the statement's text. `slot` is the place
without the text, so a proof of the statement as it was reads as stale once the statement is edited.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import change as CH, rules, store

KINDS = ("screen", "query", "loop", "model_call", "code", "check")
KIND_WORDS = {"screen": "Screen", "query": "Query", "loop": "Loop", "model_call": "Model call", "code": "Code", "check": "Question"}
KIND_PLURAL = {"screen": "screens", "query": "queries", "loop": "loops", "model_call": "model calls", "code": "other code", "check": "questions"}
PREFIX = {"screen": "s", "query": "q", "loop": "l", "model_call": "m", "code": "c", "check": "k"}
FIGURES = "figures"     # a new or edited read's state the agent shows with its own measurement (again.figures_of); always asked, required by setting
QUERY_EDIT = ["same rows", "reads no more"]
QUERY_NEW = ["reads no more"]
WRITE_STATE = ["touches only the rows it should"]     # an update or a delete: by a key, not the whole table
INSERT_STATE = ["writes once, not per item"]
INDEX = ["insert cost"]
LOOP = ["bounded, or the batched form returns the same rows"]
MODEL = ["timeout", "bounded retries", "output size bounded"]
CODE = ["works"]
WRITE_WHY = "a write statement: the sandbox check measures reads; a write's cost is measured by the full repo scan"

DOCS = {".md", ".mdx", ".rst", ".txt", ".adoc", ".license"}
CONFIG = {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".xml", ".lock", ".sum", ".mod", ".editorconfig",
          ".gitignore", ".gitattributes", ".dockerignore", ".npmrc", ".nvmrc", ".example", ".sample", ".template", ".tf", ".csv"}
ASSETS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".avif", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp4", ".webm",
          ".mp3", ".wav", ".pdf", ".zip", ".gz"}
STYLES = {".css", ".scss", ".sass", ".less", ".styl"}
OTHER_SOURCE = {".php", ".cs", ".swift", ".c", ".cc", ".cpp", ".h", ".hpp", ".scala", ".dart", ".lua", ".pl", ".sh", ".bash", ".zsh", ".ps1",
                ".m", ".mm", ".clj", ".erl", ".hs", ".ml", ".r", ".jl", ".zig", ".nim", ".vb", ".fs", ".groovy", ".sol", ".astro", ".html",
                ".htm", ".erb", ".hbs", ".ejs", ".pug", ".twig", ".graphql", ".gql", ".proto"}
GENERATED = re.compile(r"(^|/)(node_modules|vendor|dist|build|out|target|\.next|\.nuxt|coverage|__generated__|generated|gen)/|"
                       r"\.min\.(js|css)$|\.gen\.|\.generated\.|_pb2(_grpc)?\.py$|\.pb\.go$|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|"
                       r"Cargo\.lock|poetry\.lock|uv\.lock|Gemfile\.lock|composer\.lock|go\.sum)$|\.snap$|\.map$")
CREATE_INDEX = re.compile(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([\w\"`.]+)?\s*ON\s+(?:ONLY\s+)?([\w\"`.]+)"
                          r"\s*(?:USING\s+\w+\s*)?\(((?:[^()]|\([^()]*\))*)\)(\s*WHERE\s+[^;\"'`]+)?", re.I)
# in a SQL file a partial index's predicate may hold quoted literals (WHERE status = 'open'); in code a quote ends the string
CREATE_INDEX_SQL = re.compile(CREATE_INDEX.pattern[:CREATE_INDEX.pattern.rindex("(")] + r"(\s*WHERE\s+(?:[^;\"'`]|'[^'\n]*')+)?", re.I)
IMPORTS = re.compile(r"""(?m)^\s*(?:from\s+([\w.]+)\s+import\b|import\s+([\w.]+)\s*(?:$|as\b|;)|(?:import|export)\b[^'"\n]*?from\s+['"]([^'"]+)['"]|"""
                     r"""import\s+['"]([^'"]+)['"]|.*?\brequire(?:_relative)?\(?\s*['"]([^'"]+)['"]|use\s+(?:crate|super|self)::([\w:]+)|"""
                     r"""import\s+(?:static\s+)?([\w.]+)\s*;)""")
GO_IMPORT = re.compile(r'(?m)^\s*(?:import\s+)?(?:[\w.]+\s+)?"([\w./~-]+/[\w./~-]+)"\s*$')
WRITES = ("insert", "update", "delete", "upsert", "merge", "replace")
# a file that says in its first lines that a tool writes it
GENERATED_HEAD = re.compile(r"(?im)^\s*(?:#|//|--|/\*|\*|<!--)[^\n]*\b(?:auto[- ]?generated|@generated|code generated|do not edit)\b")
NO_TABLE = re.compile(r"\bfrom\b", re.I)
# a migration file: its write statements run once, when it is applied (a new index in one is still listed: its insert cost stays)
MIGRATION = re.compile(r"(^|/)(migrations?|migrate|alembic|versions)/.*\.sql$|\.(up|down)\.sql$", re.I)


def sha(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()


def item_id(kind: str, *parts) -> str:
    return f"{PREFIX[kind]}_{sha(kind, *parts)[:12]}"


def is_test(path: str) -> bool:
    from ..discover.base import is_test_path
    return is_test_path(path) or bool(re.search(r"(\.test\.|\.spec\.|\.stories\.|(^|/)(__tests__|__mocks__|e2e|cypress|spec)/|_spec\.rb$|Tests?\.(java|kt|cs)$)", path))


def classify(root: Path, f: dict, st: dict) -> tuple[str, str]:
    """(class, why not read). Classes: source, ui, sql (read); tests, docs, config, assets (nothing to prove listed);
    skip (not read, with the reason)."""
    from ..discover import LANG_BY_EXT
    from ..kinds.ui.inventory import UI_EXT
    path = f["path"]
    base = os.path.basename(path)
    ext = os.path.splitext(base)[1].lower()
    if f.get("status") == "deleted":
        return "deleted", ""
    if base.lower().startswith(".env") and not base.lower().endswith((".example", ".sample", ".template")):
        return "skip", "environment files (never read)"
    if GENERATED.search(path):
        return "skip", "generated, vendored or lock files"
    if f.get("binary") or ext in ASSETS:
        return "assets", ""
    try:
        size = (root / path).stat().st_size
    except OSError:
        return "skip", "not on disk"
    if ext in LANG_BY_EXT or ext in UI_EXT or ext == ".sql":
        try:
            with open(root / path, "rb") as fh:
                head = fh.read(600).decode("utf-8", "replace")
        except OSError:
            head = ""
        if GENERATED_HEAD.search(head):      # `// Code generated ... DO NOT EDIT.`, `-- NOTE: This file is auto generated`
            return "skip", "generated, vendored or lock files"
    kind = "tests" if is_test(path) else "ui" if ext in UI_EXT else "source" if ext in LANG_BY_EXT else "sql" if ext == ".sql" else \
        "docs" if ext in DOCS or base in ("LICENSE", "NOTICE", "CODEOWNERS") else "styles" if ext in STYLES else \
        "other" if ext in OTHER_SOURCE else "config"
    if kind in ("ui", "source", "sql") and size > int(st["max_file_bytes"]):
        return "skip", "over the size limit"
    if kind == "styles":
        return "skip", "stylesheets (no element list for a style change yet)"
    if kind == "other":
        return "skip", f"no reader for {ext} files yet"
    return kind, ""


def _resolve_files(root: Path, tracked: list[str], src: list[str], st: dict) -> list[str]:
    """The files read beside the changed ones so a changed statement, loop or call resolves: the schema (tables, models,
    migrations), the files the changed ones import, and the files of their folders."""
    from ..discover import LANG_BY_EXT
    have, out = set(src), []
    cap = int(st["max_resolve_files"])

    def add(p: str) -> None:
        if p not in have and len(out) < cap:
            have.add(p)
            out.append(p)
    globs = [g for g in st["schema_globs"] if isinstance(g, str)]
    if st["resolve_imports"]:
        stems: dict[str, list[str]] = {}
        for p in tracked:
            if os.path.splitext(p)[1] in LANG_BY_EXT:
                stem = os.path.splitext(p)[0]
                for key in (stem, re.sub(r"/(index|__init__|mod)$", "", stem)):
                    stems.setdefault(key.split("/")[-1], []).append(p)
        for f in src:
            try:
                text = (root / f).read_text(errors="replace")
            except OSError:
                continue
            for m in IMPORTS.finditer(text):
                name = next((g for g in m.groups() if g), "")
                parts = [x for x in re.split(r"[./:\\]+", name) if x and x not in ("crate", "super", "self", "js", "ts", "tsx", "jsx", "py")]
                for last in parts[-2:][::-1]:
                    hits = stems.get(last) or []
                    want = "/".join(parts[-2:]) if len(parts) > 1 else last
                    near = [h for h in hits if want in os.path.splitext(h)[0]] or (hits if len(hits) <= 3 else [])
                    for h in near[:6]:
                        add(h)
                    if near:
                        break
        known = set(tracked)
        hop = [f for f in src if f.endswith(".rs")]
        for _ in range(3):      # the changed files' modules, then theirs: a builder's helpers name constants two modules away
            nxt = []
            for f in hop:
                for p in _rust_mods(root, f, known):
                    if p not in have:
                        add(p)
                        nxt.append(p)
            hop = nxt[:200]
        rs = [f for f in list(src) + out if f.endswith(".rs")][:400]
        for p in _rust_consts(root, rs):     # a constant re-exported from another crate: its defining file, by name
            add(p)
        dirs_of: dict[str, list[str]] = {}
        for p in tracked:
            if p.endswith(".go") and not p.endswith("_test.go"):
                dirs_of.setdefault(os.path.dirname(p), []).append(p)
        for f in src:
            if not f.endswith(".go"):
                continue
            try:
                text = (root / f).read_text(errors="replace")
            except OSError:
                continue
            for name in GO_IMPORT.findall(text):
                for d, fs in dirs_of.items():
                    if d and (name == d or name.endswith("/" + d)):
                        for h in fs[: int(st["max_sibling_files"])]:
                            add(h)
    if st["resolve_siblings"]:
        dirs = {os.path.dirname(f) for f in src}
        per: dict[str, int] = {}
        for p in tracked:
            d = os.path.dirname(p)
            if d in dirs and os.path.splitext(p)[1] in LANG_BY_EXT and per.get(d, 0) < int(st["max_sibling_files"]):
                per[d] = per.get(d, 0) + 1
                add(p)
    # the schema last: in a large repository the schema globs alone can fill the cap, and then the changed code's own
    # imports (the helpers a statement builder calls) were never read. Within it, the files that define a table the
    # changed code names come first, then any file that defines a table, then the rest (statements kept as .sql files)
    schema = [p for p in tracked if any(fnmatch.fnmatch(p.lower(), g) or fnmatch.fnmatch("/" + p.lower(), "*/" + g.lstrip("*/")) for g in globs)
              and p not in have]
    for p in sorted(schema, key=lambda p: _schema_rank(root, p, _src_words(root, src))):
        add(p)
    return out


CREATES = re.compile(r"(?i)\bcreate\s+(?:or\s+replace\s+)?(?:temporary\s+|temp\s+|unlogged\s+)?(?:table|materialized\s+view)\s+(?:if\s+not\s+exists\s+)?[`\"\[]?(?:\w+[`\"\]]?\.[`\"\[]?)?(\w+)")
_WORDS: dict = {}


def _src_words(root: Path, src: list[str]) -> set:
    key = (str(root), tuple(src))
    if key not in _WORDS:
        words: set = set()
        for f in src[:200]:
            try:
                words |= set(re.findall(r"[a-z_][a-z0-9_]{2,}", (root / f).read_text(errors="replace")[:400_000].lower()))
            except OSError:
                continue
        _WORDS.clear()
        _WORDS[key] = words
    return _WORDS[key]


def _schema_rank(root: Path, rel: str, words: set) -> int:
    """0: a file that creates a table the changed code names; 1: one that creates some table; 2: the rest."""
    try:
        with open(root / rel, "rb") as fh:
            head = fh.read(200_000).decode("utf-8", "replace")
    except OSError:
        return 2
    names = {m.group(1).lower() for m in CREATES.finditer(head)}
    # ORM models name their tables too: __tablename__, @Entity('x'), a Prisma model, an SQLModel class with table=True
    names |= {g.lower() for t in re.findall(r"""__tablename__\s*=\s*['"](\w+)['"]|@Entity\(\s*['"](\w+)['"]|^model\s+(\w+)\s*\{|class\s+(\w+)\s*\([^)]*table\s*=\s*True""", head, re.M)
              for g in t if g}
    return 0 if names & words else 1 if names else 2


def _rust_consts(root: Path, files: list[str], most: int = 40) -> list[str]:
    """The files that define the UPPER_CASE constants these Rust files use but do not define (a statement's pieces kept as
    constants in another crate of the workspace, reached through re-exports CodeCop does not follow): `git grep` by name."""
    used, defined = set(), set()
    for f in files:
        try:
            text = (root / f).read_text(errors="replace")[:400_000]
        except OSError:
            continue
        used |= set(re.findall(r"\b([A-Z][A-Z0-9_]*_(?:SQL|REQUEST|QUERY|FILTER|COLUMNS?|EXPR|PREDICATE)(?:_[A-Z0-9]+)?)\b", text))
        defined |= set(re.findall(r"\b(?:const|static)\s+([A-Z][A-Z0-9_]*)\s*:", text))
    want = sorted(used - defined)[:most]
    if not want:
        return []
    try:
        got = subprocess.run(["git", "-C", str(root), "grep", "-l", "-E", r"(const|static)[[:space:]]+(" + "|".join(want) + r")[[:space:]]*:", "--", "*.rs"],
                             capture_output=True, text=True, timeout=20).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []
    return [g for g in got if not re.search(r"(^|/)tests?/", g)][:most]


RUST_USE = re.compile(r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+[^;]+;")


def _rust_mods(root: Path, rel: str, known: set) -> list[str]:
    """The files of the modules a Rust file names in its `use` lines (grouped ones too: `use super::{list::{a, b}, sql::c}`):
    `super::`, `self::` and `crate::` paths, each mapped to `<module>.rs` or `<module>/mod.rs`."""
    from ..discover.rust import expand_use
    try:
        text = (root / rel).read_text(errors="replace")
    except OSError:
        return []
    d = os.path.dirname(rel)
    stem = os.path.splitext(os.path.basename(rel))[0]
    here = d if stem in ("mod", "lib", "main") else (f"{d}/{stem}" if d else stem)       # this file's own module folder
    crate = d
    while crate and not any(f"{crate}/{x}" in known for x in ("lib.rs", "main.rs")):
        crate = os.path.dirname(crate)
    out: list[str] = []
    for m in RUST_USE.finditer(text):
        for full in list(expand_use(m.group(0)).values()):
            paths = full if full and isinstance(full[0], list) else [full]
            for segs in paths:
                if not segs:
                    continue
                if segs[0] == "super":
                    base, rest = os.path.dirname(here), segs[1:]
                elif segs[0] == "self":
                    base, rest = here, segs[1:]
                elif segs[0] == "crate" and crate:
                    base, rest = crate, segs[1:]
                else:
                    continue
                for n in range(len(rest), 0, -1):       # the longest prefix that is a module file
                    mod = "/".join(x for x in [base] + rest[:n] if x)
                    hit = next((c for c in (f"{mod}.rs", f"{mod}/mod.rs") if c in known), None)
                    if hit:
                        out.append(hit)
                        break
    return list(dict.fromkeys(out))


VERB = {"select": "reads", "insert": "inserts into", "update": "updates", "delete": "deletes from", "upsert": "inserts or updates",
        "merge": "merges into", "replace": "replaces rows in"}
# a statement whose tables CodeCop could not name: said by what it does
UNNAMED = {"select": "a read (its tables not named)", "insert": "an insert (its table not named)", "update": "an update (its table not named)",
           "delete": "a delete (its table not named)"}


def _sql_name(site: dict) -> str:
    tables = [str(t).split(".")[-1].strip('"`') for t in site.get("tables") or [] if t and not str(t).startswith("?")]
    kind = site.get("statement") or ""
    fn = site.get("symbol") or os.path.basename(site.get("file") or "")
    if not tables:
        return f"{fn}: {UNNAMED.get(kind, 'a statement')}"
    return f"{fn}: {VERB.get(kind, 'runs on')} {', '.join(tables[:3])}"


def query_states(kind: str, edited: bool = False) -> list[str]:
    """What a query row must show, by its statement: a read reads no more than it needs (an edited one also returns the
    same rows); an update or a delete touches only the rows it should; an insert writes once, not once per item."""
    if kind == "select":
        return list(QUERY_EDIT if edited else QUERY_NEW)
    return list(INSERT_STATE if kind in ("insert", "replace") else WRITE_STATE)


# a read of one row by its id: nothing to measure (WHERE id = ? as one of its AND terms, one table, no OR, IN, range or LIKE)
_KEY_TERM = re.compile(r"\s*\(?\s*(?:[\w$]+\.)?id\s*\)?\s*=\s*\(?\s*(?:\?|\$\d+|:\w+|%s|%\(\w+\)s|@\w+|\d+)\s*\)?\s*")


def by_key(sql: str) -> bool:
    """Whether a statement reads one row by its id (a primary-key read): a SELECT of one table whose WHERE requires
    `id = <a value>`. Such a read is not listed: it costs one index lookup on any table."""
    t = " ".join(re.sub(r"[\"`\[\]]", "", str(sql or "")).lower().split())
    if not t.startswith("select") or t.count("select") != 1 or re.search(r"\b(join|union|group by|having)\b", t):
        return False
    m = re.search(r"\bfrom\b(.*?)\bwhere\b(.*?)(?:\border by\b|\blimit\b|\boffset\b|\bfor (?:update|share)\b|$)", t)
    if not m or "," in m.group(1):
        return False
    where = m.group(2)
    if re.search(r"\b(or|in|like|ilike|between|not)\b|[<>]|!=", where):
        return False
    return any(_KEY_TERM.fullmatch(term) for term in re.split(r"\band\b", where))


def _base_sites(root: Path, change: dict, files: list[dict], config: dict) -> dict[str, list[dict]]:
    """{file: its call sites as the base has it}: the base text of each file written to a scratch folder (outside the
    repository) and read by discover there."""
    from ..discover import discover as run
    got: dict[str, list[dict]] = {}
    with tempfile.TemporaryDirectory(prefix="codecop-prove-base-") as tmp:
        wrote = []
        for f in files:
            text = CH.base_text(root, change, f)
            if text is None:
                continue
            p = Path(tmp) / f["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            wrote.append(f["path"])
        if not wrote:
            return got
        cfg = config.get("discover") or {}
        try:
            inv = run(Path(tmp), include=wrote, wrappers=cfg.get("wrappers"), default_engine=cfg.get("default_engine"), settings=cfg, kinds=[])
        except Exception:       # noqa: BLE001 -- without the base every changed statement is listed as new
            return got
        for s in inv.get("call_sites") or []:
            got.setdefault(s.get("file") or "", []).append(s)
    return got


def _was(site: dict, before: list[dict], now_hashes: set) -> dict | None:
    """The base statement this one is an edit of: same function, a text the head no longer holds, nearest by text."""
    import difflib
    cands = [b for b in before if (b.get("symbol") or "") == (site.get("symbol") or "") and b.get("sql_hash") not in now_hashes
             and b.get("statement") == site.get("statement")]
    if not cands:
        return None
    best = max(cands, key=lambda b: difflib.SequenceMatcher(None, b.get("sql") or "", site.get("sql") or "").ratio())
    return best if difflib.SequenceMatcher(None, best.get("sql") or "", site.get("sql") or "").ratio() >= 0.3 else None


def _fn_text(root: Path, file: str, first: int, last: int) -> str:
    try:
        lines = (root / file).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[max(first - 1, 0):last])


def _block_end(root: Path, file: str, line: int) -> int:
    """The last line of the block a loop header at `line` opens: the lines after it indented deeper than the header (blank
    lines and closing brackets included). Language-neutral, by indentation."""
    try:
        lines = (root / file).read_text(errors="replace").splitlines()
    except OSError:
        return line
    if not 0 < line <= len(lines):
        return line
    ind = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    end = line
    for n in range(line + 1, len(lines) + 1):
        t = lines[n - 1]
        if not t.strip():
            continue
        if len(t) - len(t.lstrip()) <= ind and not t.strip().startswith(("}", ")", "]", "end")):
            break
        end = n
        if len(t) - len(t.lstrip()) <= ind:
            break
    return end


_INVENTORIES: dict[tuple, dict] = {}      # the readers' inventory per tree state, in this process (an MCP server's many calls)


def _inventory(root: Path, files: list[str], config: dict, build, revision: str = "") -> dict:
    """Reuse an unchanged file set in memory. Only clean revisions may also reuse the private disk cache.
    Return a copy because readers annotate the inventory."""
    import copy
    from .. import filecache
    from . import inventory_cache
    if filecache.disabled() or (revision and not inventory_cache.clean(root, revision)):
        return build()
    stats = []
    for f in dict.fromkeys(files):
        try:
            s = os.stat(Path(root) / f)
            stats.append((f, s.st_size, s.st_mtime_ns, s.st_ctime_ns))
        except OSError:
            stats.append((f, -1, 0))
    try:
        key = (str(Path(root).resolve()), revision, tuple(stats), filecache.digest(config))
    except (TypeError, ValueError):
        return build()
    if key not in _INVENTORIES:
        if len(_INVENTORIES) >= 4:
            _INVENTORIES.pop(next(iter(_INVENTORIES)))
        inv = inventory_cache.reuse(root, revision, key, build) if revision else build()
        if inv.get("skipped_files") or (revision and not inventory_cache.clean(root, revision)):
            return inv
        _INVENTORIES[key] = inv
    return copy.deepcopy(_INVENTORIES[key])


def discover(root: Path, change: dict, st: dict, config: dict) -> dict:
    """{items, files: [{path, class, read, why}], notes: [str], ctx}. `ctx` keeps what `prove` needs again (the
    inventory, the patterns, the model-call sites) so nothing is read twice in one call."""
    from ..discover import LANG_BY_EXT, discover as run, list_files
    root = Path(root)
    rows, notes, items = [], [], []
    by_path = {f["path"]: f for f in change["files"]}
    for f in change["files"][: int(st["max_changed_files"])]:
        cls, why = classify(root, f, st)
        rows.append({"path": f["path"], "status": f["status"], "lines": f.get("lines") or [], "class": cls, "read": cls in ("source", "ui", "sql"), **({"why": why} if why else {})})
    for f in change["files"][int(st["max_changed_files"]):]:
        rows.append({"path": f["path"], "status": f["status"], "class": "skip", "read": False, "why": "over [prove] max_changed_files"})
    src = [r["path"] for r in rows if r["class"] in ("source", "ui") and os.path.splitext(r["path"])[1] in LANG_BY_EXT]
    sqls = [r["path"] for r in rows if r["class"] == "sql"]
    ctx: dict = {"inventory": None, "patterns": None, "sites": {}, "llm": {}, "elements": {}, "resolved": [], "other_code": [], "other_data": [], "also": [], "screen_code": {}}
    # changed files not read (generated, too large, ...): read to resolve others, never rows
    ctx["unread"] = {r["path"] for r in rows if not r["read"]}
    used: set[tuple[str, int]] = set()      # (file, line) an item of another kind sits at: no `code` row for its function

    # ---- queries, loops, model calls: one discover call over the changed files and what resolves them
    if src or sqls:
        tracked = list_files(root)
        if st.get("inspect_only"):
            tracked = [p for p in tracked if not (root / p).is_symlink()]
        known = set(tracked)
        tracked += [p for p in src + sqls if p not in known]     # the change's new files git does not track yet
        extra = _resolve_files(root, tracked, src + sqls, st)
        reached = None
        if st["reached_calls"] and src:     # statements the change reaches through a call it adds (reach.py)
            from . import reach
            reached = reach.find(root, change, by_path, tracked, src, extra, st)
            extra = extra + reached["files"]
        ctx["resolved"] = extra
        cfg = config.get("discover") or {}
        try:
            inv = _inventory(root, src + sqls + extra, config, lambda: run(
                root, include=src + sqls + extra, exclude=cfg.get("exclude"), wrappers=cfg.get("wrappers"),
                max_file_bytes=cfg.get("max_file_bytes"), default_engine=cfg.get("default_engine") or (config.get("scan") or {}).get("default_engine"),
                settings=cfg, kinds=["llm"], kind_settings=config.get("kinds")),
                revision=change.get("commit", "") if change.get("dirty") is False else "")
        except Exception as e:      # noqa: BLE001 -- said in coverage; the other readers still run
            inv = None
            notes.append(f"statements, loops and model calls not read: discovery stopped ({type(e).__name__}: {str(e)[:120]})")
        ctx["inventory"] = inv
        if inv is not None:
            _queries(root, change, by_path, inv, config, items, notes, ctx, used)
            _loops(root, change, by_path, inv, config, items, notes, ctx, used)
            _model_calls(root, by_path, inv, config, items, notes, ctx, used)
            if reached is not None:
                ctx["hot"] = _hot_entries(config)
                reach.rows(root, reached, inv, by_path, items, notes, ctx, used, st)
    if src:         # a request value pasted into SQL text instead of bound (pasted.py): one row each, high precision only
        from . import pasted
        try:
            have = {x["id"] for x in items}
            items += [x for x in pasted.find(root, change, sha, item_id) if x["id"] not in have]
        except Exception as e:      # noqa: BLE001 -- said in the notes; the list stands without it
            notes.append(f"pasted values not read ({type(e).__name__})")
    _indexes(root, by_path, rows, items, ctx, used)
    # ---- screens
    ui = [r["path"] for r in rows if r["class"] == "ui"]
    if ui:
        _screens(root, change, by_path, ui, st, config, items, notes, ctx, used, rows)
    # ---- other code
    if st["code_items"]:
        _code(root, by_path, [r for r in rows if r["class"] in ("source", "ui")], st, items, notes, used, ctx, config)
    for it in items:        # a new or edited read: the agent's own timings are asked whenever one is in the change; whether a
        # missing answer can fail the check is the required list's (rules.apply_required), not this list's
        if it["kind"] == "query" and (it.get("detail") or {}).get("statement") == "select" and it.get("change") in ("new", "edited"):
            it["must_show"].append(FIGURES)
    for it in items:        # what CodeCop cannot prove today is said per state (store.not_checked): never fails the gate
        if it["kind"] == "query" and (it.get("detail") or {}).get("statement") in WRITES:
            it["not_checked"] = {s: WRITE_WHY for s in it["must_show"]}
        elif it["kind"] == "query" and (it.get("detail") or {}).get("statement") == "select":
            _statement_as_sent(root, it, ctx)
        elif it["kind"] == "code":
            from .store import CODE_WHY
            it["not_checked"] = {s: CODE_WHY for s in it["must_show"]}
    order = {k: i for i, k in enumerate(KINDS)}
    items.sort(key=lambda it: (order[it["kind"]], it["file"], it["line"]))
    return {"items": items, "files": rows, "notes": notes, "ctx": ctx}


PLACEHOLDER = re.compile(r"«([^«»]*)»")


def unreadable(sql: str, engine: str) -> str:
    """Why CodeCop could not read a statement whole, in plain words (never the parser's message), or "" when it reads it:
    a part assembled at run time it could not follow (`«filters.predicate(..)»`), or text that is not one statement it can
    parse. "" too when the parser is not there (the sandbox says so itself)."""
    text = str(sql or "")
    if not text.strip():
        return "it is put together at run time and CodeCop could not follow how"
    gaps = [g.strip() for g in PLACEHOLDER.findall(text) if g.strip() and not g.startswith("or:")]
    if gaps:
        first = " ".join(gaps[0].split())
        first = first if len(first) <= 60 else first[:57] + "..."
        more = len(gaps) - 1
        return f"it could not follow `{first}`" + (f" and {more} other part{'s' if more != 1 else ''}" if more else "")
    try:
        from ..assist import _parse
        tree, why = _parse(text, engine or "postgres")
        if tree is None and engine == "clickhouse":     # a Python driver's markers (`%(shop)s`, `%s`) are bound values too
            tree, why = _parse(re.sub(r"%\(\w+\)s|%s", "?", text), engine)
        if tree is None and "`" in text:        # an ORM that quotes names MySQL's way for every engine
            tree, why = _parse(text.replace("`", '"'), engine or "postgres")
    except Exception:       # noqa: BLE001 -- no parser here: the sandbox's own answer stands
        return ""
    if tree is None and why.startswith("does not parse"):
        return "the text it put together is not one SQL statement it can read"
    return ""


PREDICATE = re.compile(r"(?i)(?:=|<>|!=|<|>|\bin\s*\(|\bin\s+\?|\blike\b|\bis\s+(?:not\s+)?null\b|\bbetween\b|\bexists\b)")


def fill_holes(sql: str, engine: str) -> tuple[str, int, int]:
    """(the statement with its holes filled, holes kept as written, holes made neutral). A hole whose text is a condition
    CodeCop read (an optional filter built before the query: «`t`.owner_id = ?») is kept: the variant with every optional
    filter on. A hole it could not read at all becomes a neutral `1 = 1`, so the tables and what grows can still be named.
    An «or: ...» alternative is dropped. ("", 0, 0) when it still does not parse."""
    from ..assist import _parse
    kept = neutral = 0

    def swap(m: re.Match, keep: bool) -> str:
        nonlocal kept, neutral
        inner = m.group(1).strip()
        if inner.startswith("or:"):
            return ""
        if keep and PREDICATE.search(inner) and "«" not in inner:
            kept += 1
            return f"({inner})"
        neutral += 1
        return "1 = 1"
    for keep in (True, False):
        kept = neutral = 0
        text = PLACEHOLDER.sub(lambda m: swap(m, keep), sql)
        text = re.sub(r"\s+", " ", text)
        tree = None
        for cand in (text, re.sub(r"%\(\w+\)s|%s", "?", text), text.replace("`", '"')):     # driver markers; MySQL quoting
            try:
                tree, _ = _parse(cand, engine or "postgres")
            except Exception:       # noqa: BLE001
                tree = None
            if tree is not None:
                return text, kept, neutral
    return "", 0, 0


def sent_record(records: list[dict], it: dict) -> dict | None:
    """The newest statement the agent gave for this row (rules.SENT_STATE), by its id or its place (slot)."""
    for r in reversed(records):
        if r.get("type") == "proof" and r.get("state") == rules.SENT_STATE and (r.get("item") == it["id"] or (it.get("slot") and r.get("slot") == it["slot"])):
            sent = (r.get("evidence") or {}).get("sent")
            if isinstance(sent, dict):
                return {**sent, "record": r.get("id"), "when": r.get("when")}
    return None


SENT_HOWS = (     # (what the file says, the library's own way to print the statement it sends)
    (re.compile(r"\bsqlmodel\b|\bsqlalchemy\b"), "SQLAlchemy and SQLModel print it with `str(stmt.compile(dialect=postgresql.dialect(), "
                                                    "compile_kwargs={\"literal_binds\": True}))`, or `echo=True` on the engine"),
    (re.compile(r"\bkysely\b"), "Kysely gives it as `query.compile().sql` (its values in `.parameters`)"),
    (re.compile(r"\bknex\b"), "Knex gives it as `query.toSQL().sql` (or `.toString()` with the values in)"),
    (re.compile(r"\bTypeORM\b|\btypeorm\b|createQueryBuilder"), "TypeORM gives it as `qb.getQueryAndParameters()` (or `getSql()`)"),
    (re.compile(r"\bdrizzle-orm\b"), "Drizzle gives it as `query.toSQL()`"),
    (re.compile(r"\bprisma\b"), "Prisma prints each statement with `log: ['query']` on the client"),
    (re.compile(r"\bxorm\b"), "xorm prints it with `engine.ShowSQL(true)`, or `session.LastSQL()` after the call"),
    (re.compile(r"\bgorm\b"), "GORM gives it with `db.ToSQL(func(tx *gorm.DB) *gorm.DB { return ... })` or `.Debug()`"),
    (re.compile(r"\bsquirrel\b|\bsq\."), "squirrel gives it as `query.ToSql()`"),
    (re.compile(r"\bdjango\b|\.objects\."), "Django prints it with `str(queryset.query)`"),
    (re.compile(r"\bActiveRecord\b|\bApplicationRecord\b"), "ActiveRecord gives it as `relation.to_sql`"),
    (re.compile(r"\bsea_orm\b"), "SeaORM gives it with `query.build(DbBackend::Postgres).to_string()`"),
    (re.compile(r"\bdiesel\b"), "Diesel gives it with `diesel::debug_query::<Pg, _>(&query).to_string()`"),
)


def sent_how(root: Path, rel: str) -> str:
    """The idiomatic way to print the statement for the library the file uses, or "" (a hand-written builder: a test that
    prints its text)."""
    try:
        text = (Path(root) / rel).read_text(errors="replace")[:200_000]
    except OSError:
        return ""
    for rx, how in SENT_HOWS:
        if rx.search(text):
            return how
    if rel.endswith(".rs"):
        return "a `#[test]` that calls the function that builds it with typical arguments and prints the text it holds"
    return ""


def _statement_as_sent(root: Path, it: dict, ctx: dict) -> None:
    """A read CodeCop could not read whole stays a normal row and asks for the statement as the app sends it. Once the agent
    gave it, CodeCop uses that text for everything after (what grows, its own run); a row whose statement could not be
    had at all still asks for its sizes (the agent measures and names what grows, or skips: Not measured). A known query is
    never exempt for being hard to read."""
    ref = ctx["sites"].get(it["id"]) or {}
    site = ref.get("site") or {}
    d = it.setdefault("detail", {})
    gap = unreadable(site.get("sql") or "", d.get("engine") or "")
    if not gap:
        return
    if "_records" not in ctx:
        ctx["_records"] = store.load(root)
    got = sent_record(ctx["_records"], it)
    if got and got.get("sql"):
        ref["site"] = {**site, "sql": got["sql"], "resolution": "literal", "read_sql": site.get("sql") or ""}       # as fixed text now
        d["sql"] = " ".join(got["sql"].split())[:400]
        d["sent"] = "given by the agent (the statement as the app sends it)"
        return
    filled, kept, neutral = fill_holes(site.get("sql") or "", d.get("engine") or "") if PLACEHOLDER.search(site.get("sql") or "") else ("", 0, 0)
    if filled and not neutral:
        # every hole was a condition CodeCop read, built before the query behind an `if`: the statement with all of them on
        ref["site"] = {**site, "sql": filled, "resolution": "literal", "read_sql": site.get("sql") or ""}
        d["sql"] = " ".join(filled.split())[:400]
        d["filled"] = f"read with its {kept} optional condition{'s' if kept != 1 else ''} on (the variant with every filter)"
        return
    if filled:      # partly known: named from the known part, the missing piece (or the whole statement) still asked
        ref["site"] = {**site, "sql": filled, "read_sql": site.get("sql") or ""}
        d["filled"] = f"what it could not follow is read as no condition ({neutral} part{'s' if neutral != 1 else ''})"
    if got:     # the agent says the statement cannot be had: still a query row, its sizes still asked (never exempt)
        d["sent_none"] = got.get("why") or "no reason given"
    d["gap"] = gap
    how = sent_how(root, it["file"])
    if how:
        d["sent_how"] = how


def _queries(root, change, by_path, inv, config, items, notes, ctx, used) -> None:
    from ..discover import LANG_BY_EXT
    sites = [s for s in inv.get("call_sites") or [] if s.get("file") in by_path and not s.get("is_test") and s.get("file") not in ctx.get("unread", ())]
    hit = [s for s in sites if CH.touched(by_path[s["file"]], int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0))]
    edited_files = [by_path[p] for p in sorted({s["file"] for s in hit}) if by_path[p]["status"] in ("modified", "renamed")]
    before = _base_sites(root, change, edited_files, config) if edited_files else {}
    # the base text of every file the change edits or removes: a statement found there as it is only moved
    old_texts = [" ".join((CH.base_text(root, change, f) or "").split()) for f in change["files"]
                 if f.get("status") in ("modified", "renamed", "deleted") and (os.path.splitext(f["path"])[1] in LANG_BY_EXT or f["path"].endswith(".sql"))
                 and not f.get("binary")] if hit else []
    seen: dict[tuple, int] = {}
    order: dict[tuple, int] = {}
    other = once = moved = keyed = 0
    ctx["changed_sites"] = set()        # statements the change wrote or edited (a loop around one is listed: _loops)
    for s in sorted(sites, key=lambda x: (x["file"], int(x.get("line") or 0))):
        place = (s["file"], s.get("symbol") or "")
        order[place] = order.get(place, 0) + 1
        if s not in hit:
            continue
        kind = s.get("statement") or ""
        if kind in ("", "unknown") and s.get("known_sink") and s.get("resolution") == "unresolved" and not s.get("sql"):
            # a database call the change adds whose statement CodeCop could not put together: still a query (a read until
            # the agent's statement says otherwise), never left out for being hard to read
            kind = "select"
            s = {**s, "statement": "select", "sql": ""}
        if kind != "select" and kind not in WRITES:
            other += 1
            continue
        if kind in WRITES and MIGRATION.search(s["file"]):
            once += 1
            continue
        key = (s["file"], s.get("symbol") or "", s.get("sql_hash") or sha(s.get("sql") or "")[:12])
        seen[key] = seen.get(key, 0) + 1
        now_hashes = {x.get("sql_hash") for x in sites if x["file"] == s["file"]}
        text = " ".join(str(s.get("sql") or "").split())
        # the statement as it was: its line was touched (re-indented, renamed around it, an argument changed) or it was
        # moved, but its text is in the base. Code the change did not write: counted, not listed.
        same = sum(1 for b in before.get(s["file"]) or [] if s.get("sql_hash") and b.get("sql_hash") == s.get("sql_hash"))
        if (same and same >= sum(1 for x in sites if x["file"] == s["file"] and x.get("sql_hash") == s.get("sql_hash"))) or \
                (len(text) >= 40 and any(text in t for t in old_texts)):
            moved += 1
            continue
        ctx["changed_sites"].add(s.get("id"))
        if kind == "select" and text and "«" not in text and (by_key(text) or not NO_TABLE.search(text)):
            keyed += 1      # one row by its id: one index lookup on any table
            if NO_TABLE.search(text):       # kept aside: on a table a tenant owns it still gets its tenant row (tenant.rows)
                kid = item_id("query", *key, seen[key])
                ctx.setdefault("keyed", []).append({"ref": {"site": s, "was": None}, "item": {
                    "id": kid, "slot": sha("query", *place, order[place])[:16], "kind": "query", "file": s["file"], "line": int(s.get("line") or 0),
                    "where": f"{s['file']}:{s.get('line')}", "symbol": s.get("symbol") or "", "what": _sql_name(s), "change": "new",
                    "must_show": [], "fingerprint": sha("query", s.get("engine") or "", text)[:16],
                    "detail": {"statement": kind, "engine": s.get("engine") or "", "tables": list(s.get("tables") or []), "sql": text[:400]}}})
            continue
        was = _was(s, before.get(s["file"]) or [], now_hashes) if kind == "select" else None
        iid = item_id("query", *key, seen[key])
        items.append({"id": iid, "slot": sha("query", *place, order[place])[:16], "kind": "query", "file": s["file"], "line": int(s.get("line") or 0),
                      "where": f"{s['file']}:{s.get('line')}", "symbol": s.get("symbol") or "", "what": _sql_name(s),
                      "change": "edited" if was else "new", "must_show": query_states(kind, bool(was)),
                      "fingerprint": sha("query", s.get("engine") or "", text)[:16],
                      "detail": {"statement": kind, "engine": s.get("engine") or "", "tables": list(s.get("tables") or []), "sql": text[:400],
                                 **({"was": " ".join(str(was.get("sql") or "").split())[:400]} if was else {})}})
        ctx["sites"][iid] = {"site": s, "was": was}
        used.add((s["file"], int(s.get("line") or 0)))
    ctx["unchanged_queries"] = moved + keyed
    if moved:
        notes.append(f"{moved} statement{'s' if moved != 1 else ''} on changed lines not listed: the text is as the base has it (moved, "
                     "re-indented, or only an argument or a name around it changed)")
    if keyed:
        notes.append(f"{keyed} read{'s' if keyed != 1 else ''} of one row by its id, or of no table (a lock, a function call), not listed")
    if once:
        notes.append(f"{once} write statement{'s' if once != 1 else ''} in migration files not listed (run once, when the migration is applied)")
    if other:
        notes.append(f"{other} changed schema statement{'s' if other != 1 else ''} not listed (table definitions: read to build the sandbox, nothing to measure)")


def _loops(root, change, by_path, inv, config, items, notes, ctx, used) -> None:
    from .. import patterns
    try:
        doc = patterns.detect(inv, config.get("patterns"), root=root)
    except Exception as e:      # noqa: BLE001
        notes.append(f"loops not read ({type(e).__name__})")
        return
    ctx["patterns"] = doc
    # the statements the change wrote or edited (a moved or untouched one is not a change of the loop around it)
    changed_sites = set(ctx.get("changed_sites") or ()) or {v["site"].get("id") for v in ctx["sites"].values() if v.get("site")}
    seen: dict[tuple, int] = {}
    at: dict[tuple, dict] = {}
    base_lines: dict[str, set | None] = {}
    body_only = 0
    for p in doc.get("patterns") or []:
        lp = (p.get("loops") or [None])[0]
        if not lp or p.get("kind") not in patterns.STATIC_KINDS:
            continue
        f = by_path.get(lp.get("file") or "") if (lp.get("file") or "") not in ctx.get("unread", ()) else None
        members = [m for m in p.get("members") or [] if m.get("site_id")]
        loop_changed = bool(f) and CH.touched(f, int(lp.get("line") or 0), int(lp.get("line") or 0))
        if loop_changed and f.get("status") != "added":
            # a header the base has as it is (re-indented, or a block moved around it) is not a new loop
            path = lp.get("file") or ""
            if path not in base_lines:
                b = CH.base_text(root, change, f)
                base_lines[path] = {" ".join(x.split()) for x in b.splitlines()} if b is not None else None
            header = " ".join(_fn_text(root, path, int(lp.get("line") or 0), int(lp.get("line") or 0)).split())
            loop_changed = base_lines[path] is None or not header or header not in base_lines[path]
        stmt_changed = any(m["site_id"] in changed_sites for m in members)
        if not loop_changed and not stmt_changed:
            # the loop and its statements are as they were; another line of its body changed (a rename, a log line)
            if f and CH.touched(f, int(lp.get("line") or 0), _block_end(root, lp.get("file") or "", int(lp.get("line") or 0))):
                body_only += 1
            continue
        if not f and not any(m.get("file") in by_path for m in members):
            continue
        key = (lp.get("file") or "", lp.get("function") or "", lp.get("over") or lp.get("form") or "")
        dup = at.get((lp.get("file"), lp.get("line")))
        if dup is not None:     # the same loop with another kind of statement in it: one row, every statement named
            dup["detail"]["statements"] = list(dict.fromkeys(dup["detail"]["statements"] + [f"{m.get('file')}:{m.get('line')}" for m in members[:6]]))
            tables = sorted(set(dup["detail"]["tables"]) | {str(t).split(".")[-1] for m in members for t in m.get("tables") or []})
            dup["detail"]["tables"] = tables
            dup["what"] = f"{lp.get('function') or 'loop'}: statements on {', '.join(tables[:4]) or 'the database'} per item" + (f" of {lp['over']}" if lp.get("over") else "")
            ctx["sites"][dup["id"]].setdefault("more", []).append(p)
            continue
        seen[key] = seen.get(key, 0) + 1
        iid = item_id("loop", *key, seen[key])
        tables = sorted({str(t).split(".")[-1] for m in members for t in m.get("tables") or []})
        over = f" of {lp['over']}" if lp.get("over") else ""
        items.append({"id": iid, "slot": sha("loop", *key, seen[key])[:16], "kind": "loop", "file": lp.get("file") or "", "line": int(lp.get("line") or 0),
                      "where": f"{lp.get('file')}:{lp.get('line')}", "symbol": lp.get("function") or "",
                      "what": f"{lp.get('function') or 'loop'}: a statement on {', '.join(tables[:3]) or 'the database'} per item{over}",
                      "change": "new loop" if loop_changed else "statement in a loop changed", "must_show": list(LOOP),
                      "fingerprint": sha("loop", " ".join(_fn_text(root, lp.get("file") or "", int(lp.get("line") or 0), int(lp.get("line") or 0)).split()),
                                         *sorted(str(m.get("site_id")) for m in members))[:16],
                      "detail": {"pattern": p.get("kind"), "label": p.get("label"), "engine": p.get("engine") or "",
                                 "statements": [f"{m.get('file')}:{m.get('line')}" for m in members[:6]], "tables": tables, "over": lp.get("over") or ""}})
        at[(lp.get("file"), lp.get("line"))] = items[-1]
        ctx["sites"][iid] = {"pattern": p}
        used.add((lp.get("file") or "", int(lp.get("line") or 0)))
    ctx["loops_body_only"] = body_only
    if body_only:
        notes.append(f"{body_only} loop{'s' if body_only != 1 else ''} not listed: another line of {'its' if body_only == 1 else 'their'} body changed, "
                     "not the loop or the statements in it")
    aside = (doc.get("summary") or {}).get("set_aside") or {}
    n = sum(int((v or {}).get("loops") or 0) for v in aside.values())
    if n:
        notes.append(f"{n} loop{'s' if n != 1 else ''} in the files read not listed: the code already batches, bounds or paces them")


def _model_calls(root, by_path, inv, config, items, notes, ctx, used) -> None:
    sec = ((inv.get("kinds") or {}).get("llm") or {})
    sites = [s for s in sec.get("sites") or [] if isinstance(s, dict) and s.get("api") != "prompt" and s.get("file") in by_path]
    if not sites:
        return
    from ..kinds.llm import fixes as F, timeouts as TO
    seen: dict[tuple, int] = {}
    at: dict[tuple, dict] = {}
    index: dict = {}
    places = {(x["file"], int(x.get("line") or 0)) for x in sites}
    for s in sorted(sites, key=lambda x: (x["file"], int(x.get("line") or 0))):
        if is_test(s["file"]):
            continue
        via = s.get("via") or {}
        if via.get("file") == s["file"] and (via["file"], int(via.get("line") or 0)) in places and int(via.get("line") or 0) != int(s.get("line") or 0):
            continue        # a wrapper beside its send: the send's row stands for it
        dup = at.get((s["file"], int(s.get("line") or 0)))
        if dup is not None:     # one line that sends through several providers: one row, the providers named
            prov = s.get("provider") or ""
            if prov and prov not in dup["detail"]["providers"]:
                dup["detail"]["providers"].append(prov)
                dup["what"] = f"{dup['symbol']}: a request to {', '.join(dup['detail']['providers'])}"
            continue
        f = by_path[s["file"]]
        ls = TO._lines(root, s["file"]) or []
        line = int(s.get("line") or 1)
        try:
            fn = TO._func(ls, line - 1, F._lang(s)) if ls else None
        except Exception:       # noqa: BLE001
            fn = None
        first, last = (fn[0] + 1, fn[1] + 1) if fn else (line, int(s.get("end_line") or line))
        if not CH.touched(f, first, last):
            # the text reader's span can be a block inside the function: ask the function index for the function around the line
            around = _enclosing(root, index, s["file"], line)
            if not around or not CH.touched(f, *around):
                continue
            first, last = around
        name = s.get("function") or s.get("symbol") or (fn[2] if fn else "") or os.path.basename(s["file"])
        key = (s["file"], name)
        seen[key] = seen.get(key, 0) + 1
        iid = item_id("model_call", *key, seen[key])
        model = s.get("model") if isinstance(s.get("model"), str) else ""
        items.append({"id": iid, "slot": sha("model_call", *key, seen[key])[:16], "kind": "model_call", "file": s["file"], "line": line,
                      "where": f"{s['file']}:{line}", "symbol": name,
                      "what": f"{name}: a request to {s.get('provider') or 'a model'}" + (f" ({model})" if model else ""),
                      "change": "changed", "must_show": list(MODEL),
                      "fingerprint": sha("model_call", " ".join("\n".join(ls[first - 1:last]).split()))[:16],
                      "detail": {"provider": s.get("provider") or "", "providers": [s.get("provider") or "a model"], "how": s.get("how") or "",
                                 "model": model, "lines": [first, last]}})
        at[(s["file"], line)] = items[-1]
        ctx["llm"][iid] = s
        used.add((s["file"], line))


def _enclosing(root: Path, index: dict, file: str, line: int) -> tuple[int, int] | None:
    """(first, last) line of the innermost function around `line`, from the call graph's function index of that file."""
    if file not in index:
        from .. import changed as changed_mod
        try:
            ix, _l, _c = changed_mod.graph(root, [file])
            index[file] = [fn for fn in ix.by_file.get(file, ()) if not fn.module]
            changed_mod.last_graph()
        except Exception:       # noqa: BLE001
            index[file] = []
    got = [fn for fn in index[file] if fn.start <= line <= fn.end]
    if not got:
        return None
    fn = min(got, key=lambda x: x.end - x.start)
    return fn.start, fn.end


def _indexes(root, by_path, rows, items, ctx, used) -> None:
    """A new index in the change (a CREATE INDEX on a changed line, in SQL or in a statement the code holds)."""
    seen: dict[tuple, int] = {}
    for r in rows:
        if r["class"] not in ("source", "sql"):
            continue
        try:
            text = (root / r["path"]).read_text(errors="replace")
        except OSError:
            continue
        if "INDEX" not in text.upper():
            continue
        for m in (CREATE_INDEX_SQL if r["class"] == "sql" else CREATE_INDEX).finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            last = text.count("\n", 0, m.end()) + 1
            if not CH.touched(by_path[r["path"]], line, last):
                continue
            table = m.group(3).strip('"`').split(".")[-1].strip('"`')
            cols = " ".join(m.group(4).split())
            ddl = " ".join(m.group(0).split())
            key = (r["path"], table.lower(), cols.lower(), (m.group(5) or "").strip().lower())
            seen[key] = seen.get(key, 0) + 1
            iid = item_id("query", "index", *key, seen[key])
            items.append({"id": iid, "slot": sha("index", r["path"], table.lower(), cols.lower())[:16], "kind": "query", "file": r["path"], "line": line,
                          "where": f"{r['path']}:{line}", "symbol": (m.group(2) or "").strip('"`'), "what": f"New index on {table} ({cols})",
                          "change": "new index", "must_show": list(INDEX), "fingerprint": sha("index", ddl.lower())[:16],
                          "detail": {"statement": "create_index", "table": table, "columns": cols, "ddl": ddl, "unique": bool(m.group(1))}})
            ctx["sites"][iid] = {"index": {"table": table, "columns": cols, "ddl": ddl, "line": line, "file": r["path"]}}
            used.add((r["path"], line))


def product_profile(root: Path, st: dict, config: dict) -> dict:
    """The product profile (kinds/ui/profile): the stored one of the repository's out dir with the person's answers
    kept, else inferred now and cached beside the proofs for this commit."""
    import json
    from .. import statedir
    from ..kinds.ui import profile as P
    from . import store
    stored = P.read(statedir.out_dir(root, migrate=False))
    cache = store.folder(root) / "product_profile.json"
    head = CH.sha_of(root, "HEAD")
    try:
        got = json.loads(cache.read_text())
        if got.get("commit") == head and got.get("stored") == bool(stored):
            return got["profile"]
    except (OSError, ValueError, KeyError):
        pass
    prof = P.build(root, stored, settings=((config.get("kinds") or {}).get("ui") or {}))
    try:
        store._ready(root)
        cache.write_text(json.dumps({"commit": head, "stored": bool(stored), "profile": prof}))
    except OSError:
        pass
    return prof


def _screens(root, change, by_path, ui, st, config, items, notes, ctx, used, rows) -> None:
    from ..kinds.ui import inventory as INV, markup, states
    try:
        source = INV.Source(root)
        touched = INV.touched_from_ranges({p: [tuple(x) for x in by_path[p]["lines"]] for p in ui})
        got = INV.changed(source, touched, grouped=True, uses=bool(st["screen_uses"]))
    except Exception as e:      # noqa: BLE001
        notes.append(f"screens not read: the element list stopped ({type(e).__name__}: {str(e)[:120]})")
        return
    for why, n in (got.get("files_skipped") or {}).items():
        notes.append(f"{n} changed UI file{'s' if n != 1 else ''} not listed: {why}")
    els = [e for e in got.get("elements") or [] if not e.get("not_reviewed")]
    if not els:
        return
    try:
        prof = product_profile(root, st, config)
    except Exception as e:      # noqa: BLE001
        prof = {}
        notes.append(f"the product profile was not read ({type(e).__name__}): only the states every screen has are listed")
    checks = prof.get("checks") or {}
    off = [c["what"] for c in checks.values() if not c.get("run")]
    if off:
        notes.append("screen states not asked for, by the product profile: " + ", ".join(off))
    comps: dict[str, list] = {}
    limit = int(st.get("screen_states_max", 3))
    groups: dict[tuple[str, str], dict] = {}
    base_of: dict[str, str | None] = {}
    moved = 0
    for e in els:
        path = e["file"]
        raw = source.read(path) or b""
        text = raw.decode("utf-8", "replace")
        lines = text.splitlines()
        code, span = text, None
        if path.endswith((".tsx", ".jsx", ".js", ".mjs")):
            if path not in comps:
                try:
                    comps[path] = markup.tsx_components(raw)
                except Exception:       # noqa: BLE001
                    comps[path] = []
            span = next(((a, b) for n, a, b in comps[path] if a <= int(e.get("line") or 0) <= b), None)
            if span:
                code = "\n".join(lines[span[0] - 1:span[1]])
        first, last = int(e.get("line") or 0), int(e.get("end") or e.get("line") or 0)
        own = "\n".join(lines[max(first - 1, 0):max(last, first)])
        # an element whose markup is in the base as it is now only moved (or was re-indented): nothing of it changed
        if path not in base_of:
            b = CH.base_text(root, change, by_path[path]) if path in by_path else None
            base_of[path] = " ".join(b.split()) if b is not None else None
        flat = " ".join(own.split())
        if base_of[path] and len(flat) >= 24 and flat in base_of[path] and not any(str(w).startswith(("via ", "new wrapper")) for w in e.get("why") or []):
            moved += 1
            continue
        comp = e.get("component") or os.path.splitext(os.path.basename(path))[0]
        g = groups.setdefault((path, comp), {"els": [], "code": code, "span": span, "own": [], "lines": lines})
        g["els"].append(e)
        g["own"].append(own)
    if moved:
        notes.append(f"{moved} changed element{'s' if moved != 1 else ''} not listed: moved or re-indented, their markup is in the base as it is")
    changed_of = {p: {x for a, b in (by_path[p].get("lines") or []) for x in range(a, b + 1)} for p in {k[0] for k in groups} if p in by_path}
    order: dict[tuple, int] = {}
    for (path, comp), g in groups.items():
        es = sorted(g["els"], key=lambda x: int(x.get("line") or 0))
        changed = changed_of.get(path) or set()
        # the row's changed lines: its component's (or its elements', without a component), and those of a component of the
        # same file that one of its elements renders (`<SummaryStrip counts=...>` and SummaryStrip's own changed branch)
        spans = [g["span"]] if g["span"] else [(int(e.get("line") or 0), int(e.get("end") or e.get("line") or 0)) for e in es]
        for e in es:
            tgt = str(e.get("target") or "")
            if tgt.startswith(path + "::"):
                spans += [(a, b) for n, a, b in comps.get(path) or [] if n == tgt.split("::", 1)[1]]
        mine = sorted(x for x in changed if any(a <= x <= b for a, b in spans))
        changed_text = "\n".join(g["lines"][x - 1] for x in mine if 0 < x <= len(g["lines"]))
        merged = {"tag": "form" if any(str(e.get("tag") or "").lower() == "form" for e in es) else es[0].get("tag") or "",
                  "open_text": "\n".join(str(e.get("open_text") or "") for e in es),
                  "kind": "container" if any(e.get("kind") == "container" for e in es) else es[0].get("kind") or ""}
        # works + the states most likely to cause harm (first the branch the change is); the rest is a hint
        must, also = states.required(merged, checks, g["code"], limit, own="\n".join(g["own"]), changed=changed_text)
        if also:
            ctx["also"].append((comp, also))
        order[(path, comp)] = order.get((path, comp), 0) + 1
        iid = item_id("screen", path, comp)
        named = [f"<{e.get('tag')}>" + (f' "{e["label"]}"' if e.get("label") else "") for e in es]
        route = next((e["route"] for e in es if e.get("route")), "")
        items.append({"id": iid, "slot": sha("screen", path, comp, order[(path, comp)])[:16], "kind": "screen", "file": path,
                      "line": int(es[0].get("line") or 0), "where": f"{path}:{es[0].get('line')}", "symbol": comp,
                      "what": f"{comp}: " + ", ".join(named[:3]) + (f" and {len(named) - 3} more" if len(named) > 3 else "") + (f" on {route}" if route else ""),
                      "change": "added" if all(e.get("change") == "added" for e in es) else "changed", "must_show": must,
                      "fingerprint": sha("screen", " ".join(g["code"].split()))[:16],
                      "detail": {"elements": [{"element": e.get("element") or "", "tag": e.get("tag") or "", "label": e.get("label") or "",
                                               "line": int(e.get("line") or 0), "target": e.get("target") or "", "change": e.get("change") or "changed",
                                               "evidence": e.get("evidence") or ""} for e in es],
                                 "route": route, "uses": max(int(e.get("uses") or 0) for e in es),
                                 "span": list(g["span"]) if g["span"] else [int(es[0].get("line") or 0), int(es[-1].get("end") or es[-1].get("line") or 0)],
                                 **({"also": also} if also else {})}})
        ctx["elements"][iid] = es[0]
        ctx.setdefault("screen_code", {})[iid] = g["code"]
        for e in es:
            used.add((path, int(e.get("line") or 0)))
    _merge_alike(items, notes)
    _fold_hosts(items, notes)


def _fold_hosts(items: list[dict], notes: list[str]) -> None:
    """A screen row whose changed elements are only other components that have screen rows of their own (a page that
    passes new props to a picker the change also changed) is named on those rows (detail.rendered_by), not a row."""
    rows = {it["symbol"]: it for it in items if it["kind"] == "screen"}
    gone = []
    for it in items:
        if it["kind"] != "screen":
            continue
        tags = {e["tag"] for e in it["detail"]["elements"]}
        hosts = [rows[t] for t in tags if t in rows and t != it["symbol"]]
        if tags and len(hosts) == len(tags) and all(h is not it for h in hosts):
            for h in hosts:
                h["detail"].setdefault("rendered_by", []).append(it["where"])
            gone.append(it)
    if gone:
        items[:] = [it for it in items if all(it is not g for g in gone)]
        notes.append(f"{len(gone)} screen row{'s' if len(gone) != 1 else ''} named on the row of the component {'it renders' if len(gone) == 1 else 'they render'} "
                     "(only that component's props changed there)")


def _merge_alike(items: list[dict], notes: list[str]) -> None:
    """Near-identical screen rows (the same component name with the same kinds of element and the same states, in other
    files: one change copied to every route) are one row, the others named on it (detail.alike) with their count."""
    groups: dict[tuple, list[dict]] = {}
    for it in items:
        if it["kind"] == "screen":
            tags = tuple(sorted({e["tag"] for e in it["detail"]["elements"]}))
            groups.setdefault((it["symbol"], tags, tuple(it["must_show"]), it["change"]), []).append(it)
    gone = set()
    for rows in groups.values():
        if len(rows) < 2:
            continue
        first, rest = rows[0], rows[1:]
        first["detail"]["alike"] = [{"where": r["where"], "route": r["detail"].get("route") or "", "id": r["id"]} for r in rest]
        routes = [r["detail"]["route"] for r in rest if r["detail"].get("route")]
        first["what"] += f" (and {len(rest)} more like it" + (f": {', '.join(routes[:2])}{' ...' if len(routes) > 2 else ''}" if routes else "") + ")"
        gone.update(id(r) for r in rest)
    if gone:
        items[:] = [it for it in items if id(it) not in gone]
        notes.append(f"{len(gone)} screen row{'s' if len(gone) != 1 else ''} folded into a near-identical one (the same component and "
                     "elements in another file): proving one covers them")


COMMENT = re.compile(r"""^\s*(?:$|#|//|/\*|\*|<!--|-->|\"\"\"|\'\'\'|[rRuUbBfF]{0,2}(\"\"\"|\'\'\').*\1\s*$)""")


def _only_comments(lines: list[str], f: dict, first: int, last: int) -> bool:
    """Every changed line of the span is blank, a comment or a one-line docstring: nothing that runs changed."""
    got = [lines[n - 1] for a, b in f.get("lines") or [] for n in range(max(a, first), min(b, last) + 1) if 0 < n <= len(lines)]
    return bool(got) and all(COMMENT.match(x) for x in got)


def _hot_entries(config: dict) -> set:
    """The `file:symbol` targets the person marked hot in codecop.toml [heat.entries] (the word, or a rate at or over
    [heat] hot_per_day)."""
    try:
        from .. import heat
        hs = heat.settings_of(config)
    except Exception:       # noqa: BLE001 -- a [heat] table that does not read marks nothing
        return set()
    return {str(t) for t, v in (hs.get("entries") or {}).items()
            if str(v).lower() == "hot" or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= hs["hot_per_day"])}


# a top-level declaration a changed line outside every function can sit in: the name it declares
DECL = (re.compile(r"^(?:export\s+)?(?:default\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\b"),        # js, ts, go
        re.compile(r"^(?:pub(?:\([^)]*\))?\s+)?(?:static|const)\s+(?:mut\s+)?([A-Za-z_]\w*)\s*:"),   # rust
        re.compile(r"^([A-Za-z_]\w*)\s*(?::[^=\n]+)?=(?!=)"))                                          # python
GO_BLOCK = re.compile(r"^(?:const|var)\s*\($")
BLOCK_ENTRY = re.compile(r"^\s+([A-Za-z_]\w*)\b[^=\n]*=")
NOT_DATA = re.compile(r"\brequire\(|\bimport\(|^\s*(?:import|from|use|package|type|interface|enum|struct|class)\b")
UI_CODE = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte")
# data, not a scalar: a list, a map, a pattern, or a long string (a statement, a template) in the declaration
TABLE = re.compile(r"[\[{]|\bregexp\.MustCompile|\bre\.compile\(|\bnew RegExp\(|\bRegex::new\(|(?<![\w$])/[^/\n]{3,}/[gimsuy]*[,;)\s]|[\"'`][^\"'`\n]{40,}")
TRIPLE = ('"' * 3, "'" * 3)


def _decl_end(lines: list[str], first: int) -> int:
    """The last line of the declaration that starts at `first` (1-based): brackets balanced and no string left open
    (backtick, triple-quoted and raw strings span lines), and the line does not end in an operator that continues it."""
    depth, multi = 0, ""
    for n in range(first, min(len(lines), first + 3000) + 1):
        t = lines[n - 1]
        i = 0
        while i < len(t):
            if multi:
                j = t.find(multi, i)
                if j < 0:
                    break
                i, multi = j + len(multi), ""
                continue
            c = t[i]
            if t.startswith(TRIPLE, i):
                multi, i = t[i:i + 3], i + 3
            elif c == "`":
                multi, i = "`", i + 1
            elif t.startswith(("r#", "r\""), i) and '"' in t[i:]:
                q = t.index('"', i)
                multi, i = '"' + t[i + 1:q], q + 1
            elif c in "\"'":
                j, ok = i + 1, False
                while j < len(t):
                    if t[j] == "\\":
                        j += 2
                        continue
                    if t[j] == c:
                        ok = True
                        break
                    j += 1
                i = j + 1 if ok else i + 1     # an unclosed quote (a Rust lifetime, an apostrophe) is not a string
            elif t.startswith("//", i) or (c == "#" and not t.startswith("#[", i)):
                break
            else:
                depth += 1 if c in "([{" else -1 if c in ")]}" else 0
                i += 1
        if not multi and depth <= 0 and not t.rstrip().endswith(("=", ",", "+", "(", "[", "{", "\\", "&&", "||")):
            return n
    return first


def _data_decls(lines: list[str], outside: list[int], ext: str) -> list[tuple[str, int, int]]:
    """(name, first, last) of each top-level data declaration (a constant, a table, a pattern list, a statement kept in a
    variable) that a changed line outside every function sits in. A one-line scalar (a limit, a timeout, an error value)
    is not data: it is counted with the declarations."""
    got: dict[str, tuple[str, int, int]] = {}
    for n in sorted(outside):
        for d in range(n, max(n - 600, 0), -1):
            t = lines[d - 1] if d <= len(lines) else ""
            if not t or t[0].isspace():
                continue
            if ext == ".go" and GO_BLOCK.match(t.strip()):
                k = next((k for k in range(n, d, -1) if BLOCK_ENTRY.match(lines[k - 1])), None)
                if k is not None and _decl_end(lines, d) >= n:
                    name, last = BLOCK_ENTRY.match(lines[k - 1]).group(1), _decl_end(lines, k)
                    if n <= last and name not in got:
                        got[name] = (name, k, last)
                break
            m = None if NOT_DATA.search(t) else next((x.match(t) for x in DECL if x.match(t)), None)
            if m is None:
                continue
            last = _decl_end(lines, d)
            if n <= last and m.group(1) not in got:
                got[m.group(1)] = (m.group(1), d, last)
            break
    return [(nm, a, b) for nm, a, b in got.values() if b > a or TABLE.search(lines[a - 1].split("=", 1)[-1])]


def _code(root, by_path, rows, st, items, notes, used, ctx, config) -> None:
    """The changed functions and data declarations that hold no item of another kind. No rule checks a plain function, so
    by default they are counted (ctx.other_code: name and place, shown on demand) and not listed. Listed: the ones the
    person marked hot ([heat.entries] `file:symbol`), and all of them with [prove] list_other_code. A changed function a
    listed screen's component calls is named on that screen row (detail.calls), not a row of its own. A changed data
    declaration (a constant, a table, a pattern list) is one row "data changed; used by f, g" when a listed row uses it,
    else counted (ctx.other_data). A file the function index does not read counts as one for its changed lines."""
    hot = _hot_entries(config)
    every_row = bool(st.get("list_other_code"))
    screens = [it for it in items if it["kind"] == "screen"]
    scode = ctx.get("screen_code") or {}
    ctx.setdefault("other_data", [])

    def add(it: dict) -> bool:
        why = "marked hot in codecop.toml [heat.entries]" if f"{it['file']}:{it['symbol']}" in hot and it["symbol"] else ""
        if why:
            it["why_listed"] = why
        if why or every_row:
            items.append(it)
            return True
        ctx["other_code"].append({"what": it["what"], "where": it["where"], "change": it["change"], "fingerprint": it["fingerprint"], "id": it["id"]})
        return False

    def ref(name: str):
        short = re.split(r"[.:)*( ]+", name)[-1] or name
        return re.compile(rf"(?<![\w$]){re.escape(short)}(?![\w$])") if len(short) >= 3 else None

    def on_screen(name: str, path: str, line: int) -> bool:
        """Name a changed function on the screen rows whose component calls it; True when one does."""
        pat = ref(name) if path.endswith(UI_CODE) else None
        hits = [it for it in screens if pat is not None and pat.search(scode.get(it["id"], ""))]
        for it in hits:
            calls = it["detail"].setdefault("calls", [])
            if f"{name} ({path}:{line})" not in calls:
                calls.append(f"{name} ({path}:{line})")
        return bool(hits)
    from .. import changed as changed_mod
    from ..discover import LANG_BY_EXT
    files = [r["path"] for r in rows]
    if not files:
        return
    by_file: dict = {}
    langs: dict = {}
    try:
        ix, langs, _callers = changed_mod.graph(root, files)
        by_file = ix.by_file
        changed_mod.last_graph()
    except Exception:       # noqa: BLE001 -- no grammar: one row per file below
        by_file = {}
    cap, n, left, quiet, decl, folded = int(st["max_code_items"]), 0, 0, 0, 0, 0
    fold = int(st["nested_fold_lines"])
    texts: dict[str, list[str]] = {}
    data_at: list[tuple[str, str, int, int]] = []      # (path, name, first, last) of changed data declarations
    for path in files:
        f = by_path[path]
        try:
            text_lines = (root / path).read_text(errors="replace").splitlines()
        except OSError:
            text_lines = []
        texts[path] = text_lines
        every = [fn for fn in by_file.get(path, ()) if not fn.module and not fn.inline]
        fns = [fn for fn in every if CH.touched(f, fn.start, fn.end)]
        has_item = {ln for (p, ln) in used if p == path}
        read = LANG_BY_EXT.get(os.path.splitext(path)[1]) in langs
        found_data = False
        if read and f.get("lines"):     # the changed lines outside every function: data declarations
            outside = [x for a, b in f["lines"] for x in range(a, b + 1) if 0 < x <= len(text_lines)
                       and not any(fn.start <= x <= fn.end for fn in every) and x not in has_item and text_lines[x - 1].strip()
                       and not COMMENT.match(text_lines[x - 1])]
            for name, a, b in _data_decls(text_lines, outside, os.path.splitext(path)[1]):
                if not any(a <= ln <= b for ln in has_item):
                    data_at.append((path, name, a, b))
                    found_data = True
        if not fns:
            if has_item or not f.get("lines"):
                continue
            if read:
                if not found_data:
                    decl += 1       # what changed sits outside every function and declares no data (imports, types)
                continue
            rowsn = sum(b - a + 1 for a, b in f["lines"])
            if n >= cap:
                left += 1
                continue
            n += add({"id": item_id("code", path, "file"), "slot": sha("code", path, "file")[:16], "kind": "code", "file": path, "line": f["lines"][0][0],
                      "where": f"{path}:{f['lines'][0][0]}", "symbol": "",
                      "what": f"{os.path.basename(path)}: {rowsn} changed line{'s' if rowsn != 1 else ''} (functions not read in this language)",
                      "change": f["status"], "must_show": list(CODE), "fingerprint": CH.file_sha(root, path)[:16], "detail": {}})
            continue
        changed_lines = {x for a, b in f["lines"] for x in range(a, b + 1)}

        def inner(fn):
            return [o for o in every if o is not fn and fn.start <= o.start and o.end <= fn.end and (o.start, o.end) != (fn.start, fn.end)]

        def own(fn) -> set:
            """The function's changed lines that sit in no function nested in it."""
            got = {x for x in changed_lines if fn.start <= x <= fn.end}
            for o in inner(fn):
                got -= set(range(o.start, o.end + 1))
            return got
        listed = [fn for fn in fns if own(fn)]
        # a closure of a few lines inside a listed function is part of that function
        listed = [fn for fn in listed if not (fn.end - fn.start + 1 <= fold and any(fn in inner(o) for o in listed))]
        seen: dict[str, int] = {}
        for fn in sorted(listed, key=lambda x: x.start):
            mine = set(range(fn.start, fn.end + 1))
            for o in inner(fn):
                if o in listed:
                    mine -= set(range(o.start, o.end + 1))
            if any(ln in mine for ln in has_item):
                continue
            if f["status"] != "added" and _only_comments(text_lines, f, fn.start, fn.end):
                quiet += 1
                continue
            body = [t.strip() for t in text_lines[fn.start:fn.end] if t.strip() and not COMMENT.match(t)]
            if fn.end - fn.start <= 3 and all(t in ("...", "pass") for t in body):
                quiet += 1
                continue
            name = fn.symbol or fn.name or "function"
            if f"{path}:{name}" not in hot and on_screen(name, path, fn.start):
                folded += 1     # named on the screen row that calls it
                continue
            if n >= cap:
                left += 1
                continue
            seen[name] = seen.get(name, 0) + 1
            n += add({"id": item_id("code", path, name, seen[name]), "slot": sha("code", path, name, seen[name])[:16], "kind": "code", "file": path,
                      "line": fn.start, "where": f"{path}:{fn.start}", "symbol": name, "what": f"{name}",
                      "change": "new" if f["status"] == "added" or all(x in changed_lines for x in range(fn.start, fn.end + 1)) else "edited",
                      "must_show": list(CODE), "fingerprint": sha("code", " ".join(_fn_text(root, path, fn.start, fn.end).split()))[:16],
                      "detail": {"lines": [fn.start, fn.end]}})
    # ---- data declarations: one row per file "data changed; used by f, g" when a listed row uses them, else counted
    listed_at = {(it["file"], it.get("symbol") or "") for it in items}
    sqls = [" ".join(str((it.get("detail") or {}).get("sql") or "").split())[:120] for it in items if it["kind"] == "query"]
    checked_by_query = 0
    per_file: dict[str, list[tuple[str, int, int]]] = {}
    for path, name, a, b in data_at:
        flat = " ".join("\n".join(texts[path][a - 1:b]).split())
        if any(q and len(q) >= 24 and q in flat for q in sqls):
            checked_by_query += 1       # a statement kept in a constant: its query row measures it
            continue
        per_file.setdefault(path, []).append((name, a, b))
    for path, decls in per_file.items():
        if n >= cap:
            left += 1
            continue
        users: list[str] = []
        listed_users: list[str] = []
        for name, a, b in decls:
            pat = ref(name)
            if pat is None:
                continue
            for p in files:
                for fn in by_file.get(p, ()):
                    if fn.module or fn.inline:
                        continue
                    nm = fn.symbol or fn.name or "function"
                    if nm not in users and pat.search("\n".join(texts.get(p, [])[fn.start - 1:fn.end])):
                        users.append(nm)
                        if (p, nm) in listed_at and nm not in listed_users:
                            listed_users.append(nm)
            for it in screens:
                if it["symbol"] not in listed_users and pat.search(scode.get(it["id"], "")):
                    if it["symbol"] not in users:
                        users.append(it["symbol"])
                    listed_users.append(it["symbol"])
        names = [d[0] for d in decls]
        f = by_path[path]
        a, b = min(d[1] for d in decls), max(d[2] for d in decls)
        flat = " ".join(" ".join(texts[path][x - 1:y]) for _n, x, y in decls).split()
        it = {"id": item_id("code", path, "data"), "slot": sha("code", path, "data")[:16], "kind": "code", "file": path, "line": a,
              "where": f"{path}:{a}", "symbol": names[0] if len(names) == 1 else "",
              "what": f"{os.path.basename(path)}: data changed ({', '.join(names[:4])}{f' and {len(names) - 4} more' if len(names) > 4 else ''}); "
                      + (f"used by {', '.join(users[:4])}" + (f" and {len(users) - 4} more" if len(users) > 4 else "") if users else "no use found in the changed files"),
              "change": "new" if f["status"] == "added" or all(CH.touched(f, x, x) for _n, p0, p1 in decls for x in range(p0, p1 + 1)) else "edited",
              "must_show": list(CODE), "fingerprint": sha("code", " ".join(flat))[:16],
              "detail": {"lines": [a, b], "data": names, "used_by": users[:20]},
              "no_flag": True}       # a fix of how data is used may sit in its users: a `fixed` here is not flagged
        why = ("used by a listed row: " + ", ".join(listed_users[:4])) if listed_users else \
            "marked hot in codecop.toml [heat.entries]" if any(f"{path}:{nm}" in hot for nm in names) else ""
        if why or every_row:
            if why:
                it["why_listed"] = why
            items.append(it)
            n += 1
        else:
            ctx["other_data"].append({"what": it["what"], "where": it["where"], "change": it["change"], "fingerprint": it["fingerprint"], "id": it["id"]})
    if decl:
        notes.append(f"{decl} changed file{'s' if decl != 1 else ''} not listed: only imports, types or declarations without data changed (no function)")
    if checked_by_query:
        notes.append(f"{checked_by_query} changed statement{'s' if checked_by_query != 1 else ''} kept in a constant: checked by "
                     + ("its query row" if checked_by_query == 1 else "their query rows"))
    if folded:
        notes.append(f"{folded} changed function{'s' if folded != 1 else ''} named on the screen rows that call them (detail.calls), not rows of their own")
    if quiet:
        notes.append(f"{quiet} function{'s' if quiet != 1 else ''} not listed: only comments, a docstring or a declaration without a body changed")
    if left:
        notes.append(f"{left} more changed function{'s' if left != 1 else ''} not listed ([prove] max_code_items = {cap})")
