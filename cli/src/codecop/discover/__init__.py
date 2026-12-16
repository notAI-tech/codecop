"""Stage 1, discover: a deterministic inventory of every database call in a repo.

No LLM and no database. Output is inventory.json, which every later stage reads.
"""

from __future__ import annotations

import fnmatch
import gc
import importlib
import os
import re
import subprocess
import time
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

from .. import __version__
from ..sqlinfo import analyze as analyze_sql
from ..sqlinfo import (NON_SQL, NOT_CLICKHOUSE, analyze, clickhouse_syntax, fingerprint, guess_engine, has_template_tokens,
                       resolve_template_tokens, write_targets)
from . import dialect, orm_stats, origins
from . import schema as schema_mod
from . import chrow, schema_ent
from .base import BARE_DDL, READ, RawSite, is_test_path, load_rules, path_engine, read_text, receiver_engine

SCHEMA_VERSION = 1
LANG_BY_EXT = {".py": "python", ".rs": "rust", ".go": "go", ".java": "java"}
LANG_BY_EXT.update(dict.fromkeys((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"), "typescript"))
# Languages read only for their database libraries (ActiveRecord, Ecto, the JVM libraries in Kotlin). Each module
# may also offer `tables()`: the tables its library's own model or migration definitions declare.
LANG_BY_EXT.update({".rb": "ruby", ".ex": "elixir", ".exs": "elixir", ".kt": "kotlin"})
LIBRARY_LANGUAGES = ("ruby", "elixir", "kotlin", "xml")
MODULE_BY_LANG = {"xml": "xml_mapper"}        # `xml` would shadow nothing, but reads as the standard library
TEXT_EXTS = {".py", ".rs", ".go", ".java", ".sql", ".yml", ".yaml", ".md", ".toml", ".json", ".sh", ".tf", ".txt", ".kt", ".ts", ".js",
             # templates that hold SQL (Go text/template, Jinja) and files that name the project's database driver
             ".tmpl", ".tpl", ".gotmpl", ".j2", ".jinja", ".jinja2", ".mod", ".gradle", ".kts", ".cfg", ".properties", ".conf", ".ini"}
TEXT_NAMES = ("Dockerfile", "Jenkinsfile", "docker-compose")
# Environment files hold secrets: none is ever read (`.env`, `.env.local`, `.env.production`, `.env.vault`, `app.env`),
# except the committed examples a project keeps for its developers, read for version evidence only (an image tag).
ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}


def _env_file(base: str) -> bool:
    low = base.lower()
    if low == ".env" or low.startswith(".env.") or low.endswith(".env"):
        return True
    return ".env." in low and os.path.splitext(low)[1] not in LANG_BY_EXT    # `app.env.local`, not `config.env.ts`


MANIFEST_NAMES = {"pom.xml", "Pipfile", "persistence.xml", "hibernate.cfg.xml"}
# The engines a project default may name. Anything else in codecop.toml is a typo, not a dialect.
ENGINES = ("postgres", "clickhouse", "mysql", "sqlite", "mssql", "oracle")
# Statement-level evidence for an engine: the only kind a file's other statements may be judged by.
DIRECT_BASES = ("sql", "hint", "receiver", "table", "handle", "package")
SKIP_DIRS = {".git", "node_modules", "target", ".venv", "venv", "__pycache__", "dist", "build", ".codecop", ".qopt", ".tox", ".mypy_cache",
             "site-packages", "vendor", ".trail", ".next", ".idea", ".codecop-learnings"}
TEXT_EXTS |= {".tsx", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".rb", ".ex", ".exs"}


def _learnings_dir(root: Path) -> str:
    """The learnings directory ([learnings] dir): notes are never read back as source."""
    from ..learnings import dir_name
    return dir_name(root)


# Folder names that usually hold build output but are sometimes source: a route segment (`app/api/x/build/route.ts`),
# a Java or Go package. Such a folder is output unless it holds source a build does not emit and nothing a build leaves.
BUILD_NAMES = {"dist", "build", "target"}
BUILD_SOURCE_EXTS = set(LANG_BY_EXT) - {".js", ".mjs", ".cjs"}
BUILD_LEFTOVER_EXTS = {".class", ".jar", ".map", ".pyc", ".o", ".rlib", ".rmeta", ".tsbuildinfo"}
TYPE_DECLARATION = re.compile(r"\.d\.[cm]?ts$")


def _drop_build_output(files: list[str]) -> list[str]:
    folder_of, folders = [], {}
    for f in files:
        parts = f.split("/")
        i = next((i for i, p in enumerate(parts[:-1]) if p in BUILD_NAMES), -1)
        key = "/".join(parts[:i + 1]) if i >= 0 else ""
        folder_of.append(key)
        if key:
            folders.setdefault(key, set()).add(".d.ts" if TYPE_DECLARATION.search(f) else os.path.splitext(f)[1])
    output = {k for k, exts in folders.items() if not BUILD_LEFTOVER_EXTS.isdisjoint(exts) or BUILD_SOURCE_EXTS.isdisjoint(exts)}
    return [f for f, key in zip(files, folder_of) if key not in output]


def list_files(root: Path) -> list[str]:
    """Tracked files when the repo uses git (so ignored build output is skipped), else a filtered walk."""
    skip = (SKIP_DIRS - BUILD_NAMES) | {_learnings_dir(root)}
    if (root / ".git").exists():
        try:
            out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True).stdout
            # a sparse checkout lists files it left out of the working tree: only what is there is read
            files = [f for f in out.decode("utf-8", "replace").split("\0") if f and os.path.lexists(os.path.join(root, f))]
            return _drop_build_output([f for f in files if not any(part in skip for part in f.split("/"))])
        except (OSError, subprocess.CalledProcessError):
            pass
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for name in filenames:
            found.append(os.path.relpath(os.path.join(dirpath, name), root))
    return _drop_build_output(found)


def git_info(root: Path) -> dict:
    def run(*args: str) -> str:
        try:
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return ""
    return {"commit": run("rev-parse", "HEAD"), "branch": run("rev-parse", "--abbrev-ref", "HEAD")}


DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_]\w*)?\$")


def _split_statements(text: str) -> list[tuple[int, str]]:
    """Split a .sql file on semicolons outside quotes, comments and dollar-quoted bodies (`$$ ... $$`, `$fn$ ... $fn$`:
    a PostgreSQL function's body is one statement with the CREATE FUNCTION). Returns (line, statement)."""
    out, start, quote, i, n = [], 0, "", 0, len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c == "$" and (m := DOLLAR_TAG.match(text, i)) and not (i and (text[i - 1].isalnum() or text[i - 1] == "_")):
            close = text.find(m.group(0), m.end())
            i = n if close < 0 else close + len(m.group(0))
            continue
        elif c == "/" and text.startswith("/*", i):
            close = text.find("*/", i + 2)
            i = n if close < 0 else close + 2
            continue
        elif c == "-" and text.startswith("--", i):
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        elif c == ";":
            out.append((start, text[start:i]))
            start = i + 1
        i += 1
    out.append((start, text[start:]))
    result = []
    for offset, stmt in out:
        body = stmt.strip()
        if body:
            lead = len(stmt) - len(stmt.lstrip())
            result.append((text.count("\n", 0, offset + lead) + 1, body))
    return result


def _seed_file(rel: str) -> bool:
    from .supabase_sql import is_seed
    return is_seed(rel)


def _sql_file_sites(rel: str, text: str) -> list[RawSite]:
    sites = []
    for line, stmt in _split_statements(text):
        sites.append(RawSite(
            file=rel, line=line, end_line=line + stmt.count("\n"), language="sql", kind="sql_file", sink="", symbol="",
            sql=stmt, resolution="file", expr="", is_test=is_test_path(rel), known_sink=False,
        ))
    return sites


# Prisma's migrations/migration_lock.toml names the provider every migration.sql beside it is written for. Filled per run
# (directory -> engine) by the schema pass, read by _outside_evidence.
MIGRATION_LOCK = re.compile(r'^\s*provider\s*=\s*"(\w+)"', re.M)
LOCK_PROVIDERS = {"postgresql": "postgres", "postgres": "postgres", "cockroachdb": "postgres", "sqlite": "sqlite",
                  "mysql": "mysql", "sqlserver": "mssql"}
_lock_dirs: dict[str, str] = {}


def _lock_engine(rel: str) -> str:
    d = os.path.dirname(rel)
    while d:
        if d in _lock_dirs:
            return _lock_dirs[d]
        d = os.path.dirname(d)
    return ""


def _outside_evidence(r: RawSite, engine: str, basis: str, tables: list[str] | None = None) -> tuple[str, str]:
    """Engine evidence from around the statement, applied after the statement's own analysis so that the SQL
    fingerprint (and with it the call-site id) does not move: the receiver of the call
    (`s.chConn.Select`), then a directory that names an engine (`sqlplugin/sqlite/`).

    The receiver overrides the sink rule and the file's imports, which are per file, and overrides a guess from
    the SQL text only when everything that guess rested on is syntax the receiver's engine shares."""
    if engine in NON_SQL:
        return engine, basis
    named = receiver_engine(r.sink, tables or ()) if r.kind == "call" and r.sink else ""
    if named and named != engine:
        if basis != "sql" or r.sql is None or guess_engine(r.sql, named, by_receiver=True)[0] == named:
            return named, "receiver"
    if not engine:
        by_path = (_lock_engine(r.file) if r.kind == "sql_file" else "") or path_engine(r.file)
        if by_path:
            return by_path, "path"
    return engine, basis


def apply_settings(settings: dict | None) -> None:
    """Limits are settings: `[discover]` keys in codecop.toml override the defaults for this run."""
    from . import base as base_mod
    from . import go as go_mod
    from . import python as python_mod

    settings = settings or {}
    orm_stats.apply_settings(settings)   # orm_in_tests: the one setting for ORM translation of test code
    if "orm_in_tests" in settings or "orm_tests" in settings:      # every translator reads the same answer
        settings = {**settings, "orm_in_tests": orm_stats.IN_TESTS, "orm_tests": orm_stats.IN_TESTS}
    base_mod.PART_TEXT_CHARS = int(settings.get("part_text_chars", base_mod.DEFAULT_PART_TEXT_CHARS))
    from . import orm_ts
    orm_ts.configure(settings)       # the orm_* limits of TypeScript ORM and builder translation
    go_mod.MAX_VARIANTS = int(settings.get("max_variants", go_mod.DEFAULT_MAX_VARIANTS))
    python_mod.MAX_VARIANTS = int(settings.get("max_variants", python_mod.DEFAULT_MAX_VARIANTS))
    python_mod.IN_LIST_SIZE = max(1, int(settings.get("in_list_size", python_mod.DEFAULT_IN_LIST_SIZE)))
    go_mod.MAX_FIELD_VALUES = int(settings.get("max_field_values", go_mod.DEFAULT_MAX_FIELD_VALUES))
    from . import go_methods
    go_methods.MAX_IMPLEMENTATIONS = int(settings.get("go_max_implementations", go_methods.DEFAULT_MAX_IMPLEMENTATIONS))
    schema_mod.MAX_TABLE_CHARS = int(settings.get("max_table_chars", schema_mod.DEFAULT_MAX_TABLE_CHARS))
    schema_mod.MAX_TABLE_TAIL_CHARS = int(settings.get("max_table_tail_chars", schema_mod.DEFAULT_MAX_TABLE_TAIL_CHARS))
    go_mod.MAX_DEPTH = int(settings.get("go_resolve_depth", go_mod.DEFAULT_MAX_DEPTH))
    from . import engine_go
    engine_go.DEPTH = int(settings.get("go_handle_depth", engine_go.DEFAULT_DEPTH))
    go_mod.MAX_CONST_CHARS = int(settings.get("max_const_chars", go_mod.DEFAULT_MAX_CONST_CHARS))
    python_mod.MAX_DEPTH = int(settings.get("python_resolve_depth", python_mod.DEFAULT_MAX_DEPTH))
    dialect.MIN_MIGRATION_STATEMENTS = int(settings.get("min_migration_statements", 5))
    dialect.MIGRATION_SHARE = float(settings.get("migration_share", 0.95))
    dialect.EMBEDDED_STORE_SHARE = float(settings.get("embedded_store_share", 0.2))
    from . import orm_go_run
    orm_go_run.apply_settings(settings)
    from . import orm_tables
    orm_tables.apply_settings(settings)
    from . import orm_py
    orm_py.apply_settings(settings)


def _path_filter(patterns: list[str], exact: bool = False):
    """Whether a path is named by `patterns`: a folder above it, or a glob that matches it (`exact`: or the pattern's own
    text). The same answer as testing every pattern against the path, in one set lookup per folder of the path: an
    include list can hold thousands of plain paths, and only the patterns with glob characters need matching."""
    norm = os.path.normcase
    same = set(patterns) if exact else set()
    plain = {norm(p) for p in patterns if not any(c in p for c in "*?[")}       # a glob without glob characters: equality
    folders = {p.rstrip("/") for p in patterns}
    globs = [re.compile(fnmatch.translate(norm(p))).match for p in patterns if any(c in p for c in "*?[")]

    def named(f: str) -> bool:
        if f in same:
            return True
        i = f.find("/")
        while i != -1:
            if f[:i] in folders:
                return True
            i = f.find("/", i + 1)
        n = norm(f)
        return n in plain or any(m(n) for m in globs)
    return named


def discover(root: Path, include: list[str] | None = None, exclude: list[str] | None = None,
             wrappers: list[dict] | None = None, progress=None, on_event=None, *,
             max_file_bytes: int | None = None, default_engine: str | None = None, settings: dict | None = None,
             kinds: list[str] | None = None, kind_settings: dict | None = None) -> dict:
    """`progress(text)` is for the terminal; `on_event(name, label, counts)` reports the same steps as numbers.

    `max_file_bytes`: files larger than this are not read, and are listed in the inventory. `default_engine`:
    the engine of statements nothing else decides (basis `default`); without it one is inferred when the
    project's drivers and configuration name a single engine (basis `inferred`). `settings`: the other
    `[discover]` limits from codecop.toml.

    Passes that read one file at a time keep what they found per file between runs (filecache.py): every setting
    given here is part of each kept entry's key, but for the kinds selected (which passes run, not what one finds) and
    the tables only passes that keep nothing read (origins, outbound, attribution). So `codecop discover`, a full scan,
    a scan of a change and `--only` reuse each other's entries."""
    from .. import filecache
    kept = {k: v for k, v in (settings or {}).items() if k not in ("origins", "outbound", "attribution")}
    filecache.begin(Path(root).resolve(), {"include": include, "exclude": exclude, "wrappers": wrappers,
                                          "max_file_bytes": max_file_bytes, "default_engine": default_engine,
                                          "settings": kept, "kind_settings": kind_settings})
    try:
        return _discover(root, include, exclude, wrappers, progress, on_event, max_file_bytes=max_file_bytes,
                         default_engine=default_engine, settings=settings, kinds=kinds, kind_settings=kind_settings)
    finally:
        got = filecache.finish()
        if got and progress:
            progress(f"file cache: {got['hits']:,} of {got['hits'] + got['misses']:,} file results reused"
                     + (f" ({got['problem']})" if got.get("problem") else ""))


_PYTHON_COMMAND = re.compile(
    rb"^#![ \t]*(?:/[^\s]*/)?(?:env[ \t]+(?:-S[ \t]+)?(?:/[^\s]*/)?)?python(?:[23](?:\.\d+)?)?(?:\s|$)"
)


def _python_command(root: Path, rel: str) -> bool:
    """Read only a bounded interpreter line for a regular extensionless file."""
    path = root / rel
    if any(p.startswith(".") or _env_file(p) for p in Path(rel).parts):
        return False
    try:
        if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
            return False
        with path.open("rb") as stream:
            first = stream.readline(min(256, READ.max_file_bytes))
        return bool(_PYTHON_COMMAND.match(first))
    except (OSError, RuntimeError):
        return False


def _discover(root: Path, include: list[str] | None = None, exclude: list[str] | None = None,
              wrappers: list[dict] | None = None, progress=None, on_event=None, *,
              max_file_bytes: int | None = None, default_engine: str | None = None, settings: dict | None = None,
              kinds: list[str] | None = None, kind_settings: dict | None = None) -> dict:
    def tell(name: str, label: str, **counts) -> None:
        if on_event:
            on_event(name, label, counts)

    if default_engine and default_engine not in ENGINES:
        raise ValueError(f"default engine must be one of {', '.join(ENGINES)}, not {default_engine!r}")
    started = time.monotonic()
    root = root.resolve()
    READ.begin(max_file_bytes)
    apply_settings(settings)
    files = list_files(root)
    if include:
        named = _path_filter(include, exact=True)
        have = set(files)
        # a plain path named on purpose that git does not track yet (a coding agent's new file, not added) is read too:
        # list_files only lists tracked files, and a change's new files are untracked until someone runs git add
        new = [f for f in dict.fromkeys(include) if f not in have and not any(c in f for c in "*?[") and (root / f).is_file()]
        files = [f for f in files if named(f)] + new
    if exclude:
        named = _path_filter(exclude)
        files = [f for f in files if not named(f)]

    by_lang: dict[str, list[str]] = {}
    commands = set()
    for f in files:
        ext = os.path.splitext(f)[1]
        if not ext and _python_command(root, f):
            commands.add(f)
            ext = ".py"
        lang = LANG_BY_EXT.get(ext)
        if lang:
            by_lang.setdefault(lang, []).append(f)
    # MyBatis mapper XML: offered only in a JVM repository, and only mapper files are read (xml_mapper.extract). Not
    # source files of a language: kept out of by_lang, so the call graph, the other kinds and the file counts never see them.
    mapper_xml = [f for f in files if f.endswith(".xml")] if ("java" in by_lang or "kotlin" in by_lang) else []

    evidence = dialect.Evidence(dialect.skill_roots(files))
    raw: list[RawSite] = []
    skipped_languages = []
    files_total, files_done = sum(len(v) for v in by_lang.values()), 0
    per_language: dict[str, dict] = {}
    extras: dict = {}
    orm_libraries: dict[str, dict] = {}
    orm_details: dict = {}
    ghosts_early: dict[int, RawSite] = {}
    tell("files", f"{files_total:,} source files", files_scanned=0, files_total=files_total, sites=0)
    for lang, lang_files in sorted(by_lang.items()) + ([("xml", mapper_xml)] if mapper_xml else []):
        files_done += len(lang_files) if lang in by_lang else 0
        try:
            module = importlib.import_module(f"codecop.discover.{MODULE_BY_LANG.get(lang, lang)}")
        except ModuleNotFoundError:
            skipped_languages.append(lang)
            continue
        if progress:
            progress(f"{lang}: {len(lang_files)} files")
        before = len(raw)
        raw.extend(module.extract(root, lang_files, load_rules(lang, wrappers)))
        for old, new in getattr(module, "replaced_sites", list)():      # sites the language's own translator stood in for
            ghosts_early[id(old)] = new
        more = dict(getattr(module, "summary_extras", dict)())     # counts an extractor reports beside its sites
        for engine, rel in more.pop("_driver_imports", []):
            if not dialect.not_app(rel, evidence.skip_roots):
                evidence.note(engine, "import", rel)
        untranslated = None
        if lang == "go":
            from . import orm_go_run
            untranslated = orm_go_run.LAST.get("untranslated")
        for lib, row in orm_stats.unify(lang, more, untranslated).items():     # ORM coverage: one shape for every translator
            orm_libraries[f"{lib}:{lang}" if lib in orm_libraries else lib] = row
        orm_details.update(more.pop("_orm_details", None) or {})
        orm_stats.merge_extras(extras, more)
        gc.collect()      # an extractor's parsed files point at each other: let go of now, not when the next stage has grown
        per_language[lang] = {"files": len(lang_files), "sites": len(raw) - before}
        tell("files", f"{lang}: {len(lang_files):,} files", language=lang, files_scanned=files_done, files_total=files_total,
             sites=len(raw), by_language=dict(per_language))

    from . import hasura          # Hasura / Nhost GraphQL operations: only with Hasura metadata in the repository
    raw.extend(hasura.extract(root, files, lambda p: read_text(Path(p))))
    for lib, row in orm_stats.unify("graphql", dict(hasura.LAST_SUMMARY)).items():
        orm_libraries[lib] = row

    # one call, one site (a translator and a raw-string extractor may both see it), and the test-code rule
    # A site that lost keeps its place in the list as a ghost: it is given the id it always had, which its
    # replacement then carries as `previous_ids`, and it is not emitted (`ghosts`: id(site) -> replacement).
    ghosts: dict[int, RawSite] = {}
    raw, orm_dropped = orm_stats.one_site_per_call(raw, ghosts)
    ghosts.update(ghosts_early)
    extras.update(orm_stats.finish(orm_libraries, orm_details, orm_dropped))

    # Schema, version evidence and .sql files come from a raw text pass over every text file.
    if progress:
        progress("schema and versions")
    tell("phase", "Schema and versions", phase="schema", files_total=len(files))
    tables, versions, renames = [], [], []
    index_defs: list[dict] = []        # CREATE INDEX statements, applied to the merged tables
    index_drops: list[dict] = []       # DROP INDEX statements: an index a later migration drops is not the schema's
    from .. import sqlite_views
    view_changes = []
    views: list[dict] = []             # CREATE [MATERIALIZED] VIEW: definitions, never tables to find
    sql_functions: list[dict] = []     # CREATE FUNCTION ... LANGUAGE sql in .sql files (schema.find_sql_functions)
    added_columns: list[dict] = []     # ALTER TABLE ... ADD COLUMN, applied in migration order
    texts: list[tuple[str, str]] = []
    row_tables: list = []              # ClickHouse row structs linked to a table (chrow.py): columns from code
    name_consts: dict[str, set[str]] = {}
    _lock_dirs.clear()
    from .. import file_roles
    # A partial scan cannot establish that a helper has no production importers.
    roles = file_roles.Evidence([] if include or exclude else (f for group in by_lang.values() for f in group))
    from .. import access_review
    hints = {}
    files_read = 0
    for f in files:
        ext = ".py" if f in commands else os.path.splitext(f)[1]
        base = os.path.basename(f)
        if _env_file(base):
            # never read, it may hold secrets; a committed example only for an image tag (version evidence)
            text = read_text(root / f) if base.lower() in ENV_EXAMPLES else None
            if text is not None:
                files_read += 1
                versions.extend(schema_mod.find_versions(f, text))
            continue
        if ext not in TEXT_EXTS and not base.startswith(TEXT_NAMES) and base not in MANIFEST_NAMES and not dialect.WRANGLER.search(f):
            continue
        text = read_text(root / f)
        if text is None:
            continue
        files_read += 1
        if base == "migration_lock.toml":
            lock = MIGRATION_LOCK.search(text)
            if lock and lock.group(1).lower() in LOCK_PROVIDERS:
                _lock_dirs[os.path.dirname(f)] = LOCK_PROVIDERS[lock.group(1).lower()]
        if ext in LANG_BY_EXT:
            roles.read(f, text)
            if (LANG_BY_EXT[ext] in access_review.LANGUAGES and len(text) <= access_review.MAX_FILE_BYTES
                    and access_review.eligible(f)):
                hints[f] = access_review.hint(text)
            for name, value in schema_mod.find_name_constants(text).items():
                name_consts.setdefault(name, set()).add(value)
        if "view" in text.lower() and not is_test_path(f) and not schema_mod.is_down_migration(f):
            views.extend(schema_mod.find_views(f, text))
            if ext == ".sql":
                view_changes.extend(sqlite_views.events(f, text))
        if "CREATE" in text or "create table" in text:
            texts.append((f, text))
            if not schema_mod.is_down_migration(f):       # a down migration re-creates what an up migration dropped
                index_defs.extend(schema_mod.find_indexes(f, text))
            if ext == ".sql" and not is_test_path(f):
                sql_functions.extend(schema_mod.find_sql_functions(f, text))
        if ("DROP" in text or "drop index" in text) and not schema_mod.is_down_migration(f):
            index_drops.extend(schema_mod.find_dropped_indexes(f, text))
        if "RENAME" in text or "rename" in text:
            renames.extend(schema_mod.find_renames(f, text))
        if "ALTER" in text or "alter table" in text:
            added_columns.extend(schema_mod.find_added_columns(f, text))
        if (ext == ".go" and 'ch:"' in text) or (ext == ".rs" and "Row" in text and "clickhouse" in text):
            row_tables.extend(t for t in chrow.find_tables(f, text) if not is_test_path(f))
        if ext == ".py" and not is_test_path(f):
            from . import schema_py
            tables.extend(schema_py.find_tables(f, text))
        if ext == ".go" and schema_ent.is_ent_schema(f, text):
            tables.extend(schema_ent.find_tables(f, text))     # ent's generated schema: the tables ent creates at start-up
        if ext in (".yml", ".yaml", ".md", ".toml", ".sh", ".tf", ".env", "") or base.startswith(("Dockerfile", "Jenkinsfile")):
            versions.extend(schema_mod.find_versions(f, text))
        if ext not in (".md", ".txt", ".json", ".env") or dialect.MANIFEST.search(f):
            evidence.scan(f, text, is_test_path(f))
        if ext == ".sql" and not _seed_file(f):       # a seed file's rows are data, never statements of the application
            raw.extend(_sql_file_sites(f, text))
    for f, text in texts:
        tables.extend(schema_mod.find_tables(f, text, name_consts))
    # A constant assembled at the call can contain the only complete CREATE TABLE in the repository.
    # Keep its location at the call and leave unresolved identifiers out of schema inference.
    for site in raw:
        if site.kind != "call" or site.resolution != "constant" or not site.sql or "«" in site.sql:
            continue
        if not schema_mod.CREATE.match(site.sql.lstrip()) or schema_mod.is_down_migration(site.file):
            continue
        for table in schema_mod.find_tables(site.file, site.sql):
            if table.name_basis == "sql" and table.columns:
                table.defined_at = [f"{site.file}:{site.line}"]
                table.name_basis = "constant"
                tables.append(table)
    if "python" in per_language:
        from . import orm_py          # Django models, SQLAlchemy models and Table(), Alembic migrations
        tables = orm_py.tables() + tables
    if "typescript" in per_language or any(f.endswith(".prisma") for f in files):
        from . import schema_ts       # Prisma schema files, Drizzle tables, TypeORM entities
        tables = schema_ts.find_tables(root, files) + tables
    if "go" in per_language:
        from . import orm_go_run      # xorm and GORM model structs
        tables = orm_go_run.tables() + tables
    if "java" in per_language or "rust" in per_language:
        from . import orm_tables      # JPA entity mappings, Diesel `table!` schemas
        tables = orm_tables.find_tables() + tables
    for lang in LIBRARY_LANGUAGES:    # ActiveRecord schema.rb / migrations, Ecto schemas, MyBatis result maps
        if lang in per_language:
            module = importlib.import_module(f"codecop.discover.{MODULE_BY_LANG.get(lang, lang)}")
            tables = list(getattr(module, "tables", list)()) + tables

    if progress:
        progress(f"analysing {len(raw)} SQL sites")
    tell("phase", "Analysing SQL", phase="analyse", sites=len(raw), tables_defined=len(tables))
    # The words of a DDL statement alone ("ALTER TABLE ", a fragment a name is appended to) are not a statement.
    raw = [r for r in raw if not (r.sql is not None and r.kind != "sql_file" and BARE_DDL.match(r.sql))]

    # `@@table_name@@`, `{{.Table}}`, `${table}` in SQL: a table name some template fills in. Where the repository
    # says which table (a definition or a constant by that name), the name is used; otherwise the token becomes
    # a run-time part, so the statement still parses and the site still names what it reads.
    known_names = {t.name.split(".")[-1] for t in tables if t.name_basis != "unresolved"}
    for r in renames:
        if r["kind"] == "table":
            known_names.add(r["to"].split(".")[-1])

    def table_for(candidates: list[str]) -> str | None:
        for c in candidates:
            if c in known_names:
                return c
        for c in candidates:
            values = name_consts.get(c) or name_consts.get(c.upper())
            if values and len(values) == 1:
                return next(iter(values))
        return None

    # The same text reaches many sites (a query per branch, per caller, per ORM call): each is parsed once.
    analysis_memo: dict[tuple, object] = {}

    def analyze(sql: str, engine_hint: str = "", in_loop: bool = False):
        key = (sql, engine_hint, in_loop)
        got = analysis_memo.get(key)
        if got is None:
            got = analysis_memo[key] = analyze_sql(sql, engine_hint, in_loop)
        return replace(got, tables=list(got.tables), ctes=list(got.ctes), flags=list(got.flags))

    analysed = []
    template_tables: dict[int, dict[str, str]] = {}
    for r in raw:
        if r.sql is None:
            analysed.append((r, None))
            continue
        info = analyze(r.sql, r.engine_hint, r.in_loop)
        if (not info.parse_ok or not info.tables) and has_template_tokens(r.sql):
            rewritten, resolved = resolve_template_tokens(r.sql, table_for)
            again = analyze(rewritten, r.engine_hint, r.in_loop)
            # only when it makes the site better: it parses now, or it names its tables now
            if again.tables and ((again.parse_ok and not info.parse_ok) or not info.tables):
                r.sql, info = rewritten, again
                if resolved:
                    template_tables[id(r)] = resolved
        info.engine, info.engine_basis = _outside_evidence(r, info.engine, info.engine_basis, info.tables)
        if info.engine_basis == "hint" and (r.engine_evidence or {}).get("basis"):
            info.engine_basis = r.engine_evidence["basis"]      # the handle's type or source, or the package (engine_go)
        if r.resolution == "orm" and r.engine_hint and info.engine_basis not in ("receiver", "package"):
            info.engine, info.engine_basis = r.engine_hint, "hint"      # the ORM's schema names the engine; the text is synthesised
        analysed.append((r, info))
    # A query assembled from fragments names a CTE that a sibling fragment defines. Such a name is
    # dropped when a statement in the same directory defines it and no table definition has it.
    defined = {t.name.split(".")[-1] for t in tables}
    dir_ctes: dict[str, set[str]] = {}
    live = [(r, info) for r, info in analysed if id(r) not in ghosts]
    for r, info in live:
        if info is not None and info.ctes:
            dir_ctes.setdefault(r.file.rpartition("/")[0], set()).update(info.ctes)
    for r, info in live:
        local = dir_ctes.get(r.file.rpartition("/")[0]) if info is not None else None
        if local:
            info.tables = [t for t in info.tables if "." in t or t not in local or t in defined]
    referenced = {t.split(".")[-1] for _, info in live if info is not None for t in info.tables}
    app_reads = {t.split(".")[-1] for r, info in live if info is not None and not r.is_test and info.kind in ("select", "insert", "update", "delete")
                 for t in info.tables}
    tables = schema_mod.merge_tables(tables, referenced, renames, index_defs, added_columns, app_reads=app_reads, dropped=index_drops)
    have = {t.name.split(".")[-1].lower() for t in tables}
    for t in sorted(row_tables, key=lambda t: -len(t.columns)):    # only a table no DDL defines; the widest struct wins
        if t.name.lower() not in have and len(t.columns) > 1:
            have.add(t.name.lower())
            tables.append(t)
    # `ENGINE=InnoDB` is a MySQL storage engine, not a ClickHouse table engine
    not_ch = ("innodb", "myisam", "aria", "ndb", "ndbcluster", "tokudb")
    ch_tables = {t.name.split(".")[-1] for t in tables if t.engine and t.engine.lower() not in not_ch}
    plain_tables = {t.name.split(".")[-1] for t in tables if not t.engine or t.engine.lower() in not_ch} - ch_tables
    # for the project-wide inference below, a table that only test code defines says nothing
    app_plain_tables = {t.name.split(".")[-1] for t in tables
                        if (not t.engine or t.engine.lower() in not_ch) and not t.test_only} - ch_tables

    sites = []
    seen_ids: Counter[str] = Counter()
    seen_stable: Counter[str] = Counter()
    earlier_ids: dict[int, list[str]] = {}        # id(replacement) -> the ids of the sites it stands in for
    rec_of: dict[int, dict] = {}
    for r, info in analysed:
        rec = asdict(r)
        if rec.get("orm") is None:
            rec.pop("orm", None)      # only sites synthesised from an ORM call carry it
        if not rec.get("built"):
            rec.pop("built", None)
        hint = rec.pop("engine_hint")
        site_ev = rec.pop("engine_evidence", None) or {}
        id_from = rec["orm"].pop("id_from", None) if rec.get("orm") else None
        if not rec.get("orm"):
            rec.pop("orm", None)
        if info is None:
            engine, basis = _outside_evidence(r, hint, "hint" if hint else "")
            if basis == "hint" and site_ev.get("basis"):
                basis = site_ev["basis"]
            rec.update(id="", statement="unknown", tables=[], flags=["in_loop"] if r.in_loop else [], engine=engine,
                       engine_basis=basis, parse_ok=False, sql_hash="")
            base_id = stable = fingerprint(r.expr, r.file, r.symbol)
        else:
            names = {t.split(".")[-1] for t in info.tables}
            # an ORM site whose library names its engine keeps it: its tables may share a name with a ClickHouse mirror
            if info.engine_basis != "sql" and names and not ((r.resolution == "orm" or r.orm) and r.engine_hint):
                # a table defined for ClickHouse decides, unless the statement is written in syntax ClickHouse
                # does not have (a SQLite mirror of a ClickHouse table upserts with ON CONFLICT)
                if names & ch_tables and not NOT_CLICKHOUSE.search(r.sql):
                    info.engine, info.engine_basis = "clickhouse", "table"
                elif names <= plain_tables and info.engine == "clickhouse":
                    info.engine, info.engine_basis = "", "table"
            rec.update(statement=info.kind, tables=info.tables, writes=[w for w in write_targets(r.sql) if w in info.tables],
                       flags=info.flags, engine=info.engine,
                       engine_basis=info.engine_basis, parse_ok=info.parse_ok, sql_hash=info.sql_hash)
            if id(r) in template_tables:
                rec["template_tables"] = template_tables[id(r)]
            base_id = fingerprint(info.sql_hash, r.file, r.symbol)
            stable = fingerprint("text:" + info.text_hash, r.file, r.symbol)
            if id_from:      # a site that existed before its text was translated to SQL keeps the ids it had
                was = analyze(id_from[0], id_from[1], r.in_loop)
                base_id = fingerprint(was.sql_hash, r.file, r.symbol)
                stable = fingerprint("text:" + was.text_hash, r.file, r.symbol)
        if site_ev.get("detail") and rec["engine_basis"] in ("handle", "package"):
            rec["engine_detail"] = site_ev["detail"]
        # A configurable store can send identical SQL to PostgreSQL and SQLite.
        # Keep the default fingerprint and expose alternatives for an explicit scan.
        shared_sql = (site_ev.get("shared_store") and rec["engine_basis"] == "sql"
                      and rec["engine"] == "postgres" and r.sql
                      and guess_engine(r.sql, "sqlite") == ("sqlite", "hint"))
        if site_ev.get("unsure") and (not rec["engine"] or shared_sql):
            rec["engine_unsure"] = site_ev["unsure"]
            # the engines its file or package opens: a project-wide engine that is not one of them is not applied
            if site_ev.get("engines"):
                rec["engine_candidates"] = site_ev["engines"]
        if site_ev.get("binds"):
            rec["binds"] = site_ev["binds"]                # `?` placeholders and no library that rewrites them (Go)
        seen_ids[base_id] += 1
        rec["id"] = base_id if seen_ids[base_id] == 1 else f"{base_id}-{seen_ids[base_id]}"
        # `id` is built on the SQL as written in the engine's dialect, so it moves when the engine label is
        # corrected. `stable_id` is built on the text alone and does not: a comparison of two scans can fall
        # back to it for a site whose `id` is gone.
        seen_stable[stable] += 1
        rec["stable_id"] = stable if seen_stable[stable] == 1 else f"{stable}-{seen_stable[stable]}"
        if id(r) in ghosts:
            winner = ghosts[id(r)]
            while id(winner) in ghosts:
                winner = ghosts[id(winner)]
            earlier_ids.setdefault(id(winner), []).extend(dict.fromkeys((rec["id"], rec["stable_id"])))
            continue
        rec_of[id(r)] = rec
        sites.append(rec)
    for key, ids in earlier_ids.items():
        if key in rec_of:
            # what an earlier version, or the raw-string extractor alone, called this call: a comparison of two
            # scans pairs an old site with the new one whose `previous_ids` holds the old `id` or `stable_id`
            rec_of[key]["previous_ids"] = list(dict.fromkeys(ids))
    if "go" in per_language:
        from . import named_go        # sqlc, goyesql: the statement in the .sql file and the Go call that sends it are one site
        sites, named = named_go.link(sites)
        if named:
            extras["named_queries"] = named
    # a .sql file that code embeds (include_str!, go:embed, sqlc) is reported at the code site, not twice
    embedded = {s["sql_hash"] for s in sites if s["kind"] != "sql_file" and s["sql_hash"]}
    sites = [s for s in sites if not (s["kind"] == "sql_file" and s["sql_hash"] in embedded)]
    sites.sort(key=lambda s: (s["file"], s["line"]))
    engine_default = _apply_default_engine(sites, evidence, default_engine, app_plain_tables)
    if progress:
        progress("origins and roles")
    tell("phase", "Tracing entry points", phase="origins", sites=len(sites),
         by_engine=dict(Counter(s["engine"] or "unknown" for s in sites).most_common()))
    # adds role, role_basis, origins, origin_count; its limits are the `[discover.origins]` table (or the same
    # keys directly under `[discover]`)
    origin_settings = {**{k: v for k, v in (settings or {}).items() if not isinstance(v, (dict, list))},
                       **((settings or {}).get("origins") or {})}
    # the call sites of the other kinds of finding (kinds/): found by each kind, traced with the query sites (entry points,
    # request path, loops), kept apart under `kinds` (`kinds`: the selected names; None: every kind on by default)
    from ..kinds import pipeline as kinds_pipeline
    kind_raw = kinds_pipeline.raw_sites(root, by_lang, kinds, kind_settings, log=progress)
    proxies = kinds_pipeline.trace_proxies(kind_raw, is_test_path)
    from . import outbound      # calls to other services (discover/outbound.py), traced like call sites
    out_cfg = (settings or {}).get("outbound") or {}
    out_raw, out_counted = outbound.find(root, by_lang, out_cfg) if out_cfg.get("enabled", True) is not False else ([], {})
    out_proxies = outbound.proxies(out_raw)
    origin_info = origins.annotate(root, by_lang, sites, progress, settings=origin_settings, extra=proxies + out_proxies)
    decisions = roles.finish(root, sites, origin_info["entry_points"])
    file_roles.apply({"file_roles": decisions, "call_sites": sites})
    from .. import db_topology
    connections = db_topology.describe(root, sites, engine_default["evidence"])
    db_topology.apply(sites, connections)
    review = access_review.plan(root, hints, sites, engine_default["evidence"], file_roles.tests({"file_roles": decisions}))
    if review:
        access_review.apply(root, {"call_sites": sites, "access_review": review, "file_roles": decisions})
    kinds_pipeline.take_trace(proxies)
    outbound_calls, extras["outbound"] = outbound.section(out_proxies, out_counted)

    wrapper_counts = Counter(
        s["sink"].split("(")[0].split(".")[-1] for s in sites
        if s["kind"] == "call" and not s["known_sink"] and s["sink"] and not s["is_test"]
    )
    skipped_files = [{"file": os.path.relpath(path, root), "bytes": size} for path, size in sorted(READ.skipped.items())]
    summary = summarize(sites, tables, time.monotonic() - started, files_total, skipped_languages)
    summary.update(files_tracked=len(files), source_files=files_total, text_files_read=files_read,
                   max_file_bytes=READ.max_file_bytes, files_skipped_too_large=len(skipped_files),
                   engine_default={k: v for k, v in engine_default.items() if k != "evidence"})
    # coverage (coverage.repository): how each site's SQL comes to exist, and the sites only the library probes find
    from .. import mechanism
    from . import probes as probes_mod
    mechanism.annotate(sites, root)
    _mark_pass_through(sites)
    _mark_search_store(sites, root)
    probed = probes_mod.missed(root, sites) if (settings or {}).get("probes", True) is not False else None
    # best effort: which coding agent wrote each site's line (git blame and commit signals; [discover.attribution])
    from .. import attribution
    from .. import gaps as gaps_mod     # libraries the repository uses that no discover module reads yet (gaps.py)
    try:
        summary["unread_libraries"] = gaps_mod.find(root, files, sites)
    except Exception as exc:  # noqa: BLE001 - a hint, never a failed discover
        summary["unread_libraries"] = []
        if progress:
            progress(f"unread libraries not listed: {exc}")
    summary["attribution"] = attribution.annotate(root, [sites, *kind_raw.values()], (settings or {}).get("attribution"), log=progress)
    inventory = {
        **({"file_roles": decisions} if decisions else {}),
        **({"access_review": review} if review else {}),
        **({"db_topology": connections} if connections else {}),
        **({"probes": probed} if probed is not None else {}),
        "schema_version": SCHEMA_VERSION,
        "tool_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": {"name": root.name, "root": str(root), **git_info(root)},
        "summary": {**summary, "origins": origin_info["summary"], **extras},
        "version_evidence": versions,
        "engine_evidence": engine_default["evidence"],
        "skipped_files": skipped_files,
        "suggested_wrappers": [{"name": n, "sites": c} for n, c in wrapper_counts.most_common(15) if c >= 3],
        "tables": [t.to_dict() for t in tables],
        **({"kinds": kinds_pipeline.inventory_section(kind_raw)} if kind_raw else {}),
        # PostgreSQL functions the repository's .sql files define in plain SQL (LANGUAGE sql): the sandbox creates the
        # ones a candidate calls (definitions.complete), the last definition of a name winning
        "sql_functions": schema_mod.last_functions(sql_functions),
        "views": sqlite_views.latest(views, view_changes),
        "entry_points": origin_info["entry_points"],
        "outbound_calls": outbound_calls,
        "areas": origin_info["areas"],
        "call_sites": sites,
    }
    from .. import library_sql
    library_sql.attach(root, inventory)
    return inventory


def _apply_default_engine(sites: list[dict], evidence: "dialect.Evidence", configured: str | None, plain_tables: set[str]) -> dict:
    """Give an engine to the statements nothing decided, and say on each one that it was not a per-statement guess.

    In order: the file's other statements (all of those with direct evidence agree), then the project's engine:
    `default` when configured, `inferred` when the project's drivers and configuration name one engine. In a
    project with ClickHouse and one other server engine, a statement whose tables are all defined as plain SQL
    tables belongs to the other engine. `engine_scope` on a site is file | folder (the .sql files beside it) | tables | project."""
    if not any((evidence.found.get("clickhouse") or {}).values()):
        # no ClickHouse driver, import, compose service or setting anywhere: a statement read as ClickHouse only by a
        # function name (toString(, multiIf() is not ClickHouse evidence enough; the rules below give it an engine
        for s in sites:
            if s["engine"] == "clickhouse" and s["engine_basis"] == "sql" and not clickhouse_syntax(s["sql"] or ""):
                s["engine"], s["engine_basis"] = "", ""
    # RETURNING and ON CONFLICT can look like PostgreSQL in a module that receives
    # its connection from a caller. Resolve shared syntax before two such statements
    # assign their dialect to every other call in that file.
    if not configured and evidence.engines("driver", "import", "config") == {"sqlite"}:
        for s in sites:
            if (s["engine"] == "postgres" and s["engine_basis"] == "sql" and s["kind"] != "sql_file"
                    and not s.get("engine_candidates") and not s.get("engine_unsure") and s.get("sql")
                    and guess_engine(s["sql"], "sqlite") == ("sqlite", "hint")):
                s["engine"], s["engine_basis"] = "", ""
    schema_dialect = Counter(
        s["engine"] for s in sites
        if not s["is_test"] and s["engine"] and s["engine_basis"] == "sql" and (s["kind"] == "sql_file" or s["statement"] == "ddl"))
    by_file: dict[str, Counter] = {}
    usage: Counter = Counter()        # application statements whose engine has direct evidence
    for s in sites:
        if s["engine"] and s["engine"] not in NON_SQL and s["engine_basis"] in DIRECT_BASES and s["resolution"] != "orm":
            # (an ORM call says which engine the ORM talks to, not where the raw strings of its file go)
            by_file.setdefault(s["file"], Counter())[s["engine"]] += 1
            if not s["is_test"]:
                usage[s["engine"]] += 1
    inferred, reason = dialect.infer(evidence, dict(schema_dialect), dict(usage))
    engine = configured or inferred
    basis = "default" if configured else ("inferred" if inferred else "")
    drivers = dialect.stores(evidence, dict(usage))
    other = next(iter(drivers - {"clickhouse"})) if "clickhouse" in drivers and len(drivers) == 2 else ""
    counts: Counter = Counter()

    def refused(s: dict, engine: str) -> bool:
        """A project-wide engine is not given to a statement whose own evidence speaks against it: one whose handle's
        evidence names engines and not this one (`engine_candidates`: the package opens SQLite and MySQL, or SQLite only
        through the packages it uses), or one written with `?` placeholders for PostgreSQL (Go). A package that opens two
        engines, one of them this one, runs the statement on either: the project's choice stands."""
        if engine == "postgres" and s.get("binds") == "qmark":
            return True
        if s.get("engine_candidates"):
            return engine not in s["engine_candidates"]
        return bool(s.get("engine_unsure"))
    # .sql files of one directory (a migrations folder) are written for one engine: when every statement of theirs with
    # direct evidence names the same one, a statement with none (COMMENT ON, GRANT, a plain CREATE INDEX) is that engine's
    by_sql_dir: dict[str, Counter] = {}
    for f, c in by_file.items():
        if f.endswith(".sql"):
            by_sql_dir.setdefault(os.path.dirname(f), Counter()).update(c)
    for s in sites:
        if s["engine"] or s["sql"] is None:
            continue
        near = by_file.get(s["file"])
        names = {t.split(".")[-1] for t in s["tables"]}
        folder = by_sql_dir.get(os.path.dirname(s["file"])) if s["kind"] == "sql_file" else None
        if s["kind"] == "sql_file" and folder and len(folder) == 1 and sum(folder.values()) >= 2 and \
                (not near or len(near) == 1):
            s["engine"], s["engine_basis"], s["engine_scope"] = next(iter(folder)), "inferred", "file" if near else "folder"
        elif near and len(near) == 1 and sum(near.values()) >= 2 and s["kind"] != "sql_file":
            if s.get("binds") == "qmark" and next(iter(near)) == "postgres":
                continue
            s["engine"], s["engine_basis"], s["engine_scope"] = next(iter(near)), "inferred", "file"
        elif not configured and refused(s, engine or other):
            continue
        elif not configured and other and names and names <= plain_tables:
            s["engine"], s["engine_basis"], s["engine_scope"] = other, "inferred", "tables"
        elif engine:
            s["engine"], s["engine_basis"], s["engine_scope"] = engine, basis, "project"
        else:
            continue
        if not s["is_test"]:
            counts[s["engine_scope"]] += 1
    # No single engine: the project ships drivers for several. A statement with no dialect of its own (every
    # statement an ORM writes, and a raw string no evidence places) is sent to whichever engine is configured,
    # so it is read as the one the project's own settings favour, and says so: basis `project_choice` with the
    # alternatives when there are several, `inferred` (scope `orm`) when ClickHouse is the only other store.
    # With ClickHouse among the stores only an ORM's statements are placed: a raw string may be for either.
    choice: dict = {}
    if not engine:
        choice = dialect.choose(evidence, dict(usage))
        chosen, alternatives = choice["engine"], choice["alternatives"]
        manifest_dirs: dict[str, set[str]] = {}
        for e, by in evidence.found.items():
            for f in by.get("driver") or ():
                manifest_dirs.setdefault(os.path.dirname(f), set()).add(e)

        def package_drivers(rel: str) -> set[str]:
            """The drivers of the nearest manifest above a file that names any (the whole project's when none does)."""
            best = None
            for d in manifest_dirs:
                if (not d or rel.startswith(d + "/")) and (best is None or len(d) > len(best)):
                    best = d
            return manifest_dirs.get(best, set()) if best is not None else set(drivers)
        placed: Counter = Counter()
        for s in sites:
            if s["engine"] or s["sql"] is None or not chosen:
                continue
            library = (s.get("orm") or {}).get("library", "")
            is_orm = s["resolution"] == "orm" or bool(library)
            if "clickhouse" in drivers and (not is_orm or library in dialect.BUILDERS) and \
                    "clickhouse" in package_drivers(s["file"]):
                continue     # (a package whose own manifest has no ClickHouse driver sends its raw strings elsewhere)
            if s["kind"] == "sql_file":       # a .sql file is written for one engine; which one is not the project's choice to make
                continue
            if refused(s, chosen):
                placed["refused"] += 1
                continue
            if alternatives:
                s["engine"], s["engine_basis"], s["engine_scope"] = chosen, "project_choice", "project"
                s["engine_alternatives"] = list(alternatives)
            elif is_orm:
                s["engine"], s["engine_basis"], s["engine_scope"] = chosen, "inferred", "orm"
            else:
                continue
            if not s["is_test"]:
                placed["orm_sites" if is_orm else "raw_sites"] += 1
        choice = {**choice, "basis": ("project_choice" if alternatives else "inferred") if chosen else "",
                  "sites": placed["orm_sites"] + placed["raw_sites"], "orm_sites": placed["orm_sites"], "raw_sites": placed["raw_sites"],
                  "refused_sites": placed["refused"],
                  "how_to_choose": dialect.HOW_TO_CHOOSE}
    return {
        "engine": engine, "basis": basis,
        "reason": "set by default_engine in codecop.toml or --default-engine" if configured else reason,
        "sites": counts.get("project", 0), "sites_from_file": counts.get("file", 0), "sites_from_folder": counts.get("folder", 0),
        "sites_from_tables": counts.get("tables", 0),
        "choice": choice,
        "evidence": evidence.to_dict(),
    }


SEARCH_CLIENT = re.compile(r"\borg\.opensearch\b|\bco\.elastic\b|\borg\.elasticsearch\b|@elastic/elasticsearch|@opensearch-project|"
                           r"^\s*(?:from|import)\s+(?:elasticsearch|opensearchpy)\b|olivere/elastic|elastic/go-elasticsearch|opensearch-go",
                           re.M)


# client-side data fetching libraries: `queryClient.query(..)` / `.fetchQuery(..)` is an HTTP request cache, not SQL
CACHE_CLIENT = re.compile(r"""['"]@tanstack/(?:react|vue|solid|svelte|angular)-query(?:-\w+)?['"]|['"]react-query['"]|['"]@apollo/client['"]""")


def _mark_search_store(sites: list[dict], root: Path) -> None:
    """A call with no SQL text in a file that uses an Elasticsearch / OpenSearch client (`qs.query(..)`,
    `client.search(..)`) sends a search request, not SQL: `other_store = "search"`; one in a file using a client-side
    query cache (`queryClient.query(..)` of TanStack Query) is an HTTP request. Coverage leaves both out of D."""
    seen: dict[str, str] = {}
    for s in sites:
        if s.get("sql") or s.get("resolution") == "orm":
            continue
        f = s.get("file") or ""
        if f not in seen:
            try:
                text = (root / f).read_text(errors="ignore")[:400_000]
                seen[f] = ("search" if SEARCH_CLIENT.search(text) else "http_query_cache" if CACHE_CLIENT.search(text) else "")
            except OSError:
                seen[f] = ""
        if seen[f]:
            s["other_store"] = seen[f]


def _mark_pass_through(sites: list[dict]) -> None:
    """A wrapper's own sink call (`func runQuery(sql) { db.Query(sql) }`, `def execute(self, query): conn.execute(query)`)
    holds no statement: its callers do, and discovery resolved them through it as sites of their own. Such a site gets
    `pass_through` = the number of caller sites with text, so coverage counts the statements once, at the callers."""
    callers: Counter = Counter()
    for s in sites:
        if s.get("is_test") or s.get("resolution") == "parameter" or not s.get("sql"):
            continue
        sink = re.split(r"[.:]", (s.get("sink") or "").split("(")[0].split("<")[0])[-1]
        if sink:
            callers[sink] += 1
    for s in sites:
        if s.get("resolution") != "parameter" or s.get("sql"):
            continue
        name = re.split(r"[.:]", re.sub(r"^\(\*?\w+\)\.", "", s.get("symbol") or ""))[-1]
        if name and callers.get(name):
            s["pass_through"] = callers[name]


def summarize(sites: list[dict], tables: list, seconds: float, n_files: int, skipped: list[str]) -> dict:
    app = [s for s in sites if not s["is_test"]]

    def count(key: str, rows: list[dict]) -> dict:
        return dict(Counter(s[key] or "unknown" for s in rows).most_common())

    flags = Counter(f for s in app for f in s["flags"])
    return {
        "files_scanned": n_files,          # source files in a language with an extractor: the files searched for SQL
        "seconds": round(seconds, 1),
        "sites": len(sites),
        "sites_in_tests": len(sites) - len(app),
        "by_engine": count("engine", app),
        "by_engine_basis": count("engine_basis", app),
        "by_statement": count("statement", app),
        "by_resolution": count("resolution", app),
        "by_language": count("language", app),
        "by_kind": count("kind", app),
        "flags": dict(flags.most_common()),
        "tables_defined": len(tables),
        "tables_defined_in_tests_only": sum(1 for t in tables if getattr(t, "test_only", False)),
        "languages_without_extractor": skipped,
    }
