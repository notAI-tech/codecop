"""The migration files of a repository, read as text: nothing of the repository runs, and no SQL is rendered by its code.

SQL files      under a migrations directory (Prisma `migrations/<name>/migration.sql`, golang-migrate `.up.sql`, goose,
               dbmate, Flyway `V1__name.sql`, Drizzle, a plain directory), in file-name order. Down files and the down
               half of a goose or dbmate file are left out.
Alembic        `versions/*.py`: the common `op.` calls of `upgrade()` read with `ast` and written as the SQL they send.
Django         `<app>/migrations/*.py`: AddIndex and RunSQL (the table is `<app>_<model>`, Django's default).
Rails          `db/migrate/*.rb`: add_index.

A call that is not read is kept as `unread` (the finding says "not judged" with the reason), never guessed.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import rules as R

SQL_DIR = re.compile(r"(?i)(?:^|/)(?:migrations?|migrate|drizzle|schema_changes|db/changes)(?:/|$)")
PRISMA = re.compile(r"^(.*(?:^|/)migrations)/([^/]+)/migration\.sql$")
FLYWAY = re.compile(r"^V\d[\d._]*__.+\.sql$")
ORDER = re.compile(r"^[Vv]?(\d+(?:[._]\d+)*)")
OTHER_ENGINE = (("mysql", re.compile(r"(?i)\bENGINE\s*=\s*InnoDB|\bAUTO_INCREMENT\b|^\s*(?:CREATE|ALTER)\s+TABLE\s+`", re.M)),
                ("sqlite", re.compile(r"(?i)\bAUTOINCREMENT\b|^\s*PRAGMA\s", re.M)))
MAX_FILE_BYTES = 4_000_000

# How each tool applies one migration file, and its own way to run a statement outside that transaction (None: not known).
TOOLS = {
    "prisma": ("Prisma Migrate", "put it alone in its own migration.sql (prisma migrate dev --create-only): a file with one "
                                 "statement is not wrapped in a transaction"),
    "goose": ("goose", "its own migration file with `-- +goose NO TRANSACTION` at the top"),
    "dbmate": ("dbmate", "its own migration file with `-- migrate:up transaction:false`"),
    "golang-migrate": ("golang-migrate", "its own .up.sql file holding only this statement (one statement is not wrapped in a "
                                         "transaction)"),
    "flyway": ("Flyway", "its own versioned migration holding only this statement (Flyway runs it without a transaction)"),
    "alembic": ("Alembic", "its own revision, inside `with op.get_context().autocommit_block():`"),
    "django": ("Django", "its own migration with `atomic = False`, using AddIndexConcurrently (django.contrib.postgres.operations)"),
    "rails": ("Rails", "its own migration with `disable_ddl_transaction!` and `algorithm: :concurrently`"),
    "drizzle": ("Drizzle", None),
    "unknown": ("the migration runner", None),
}


@dataclass
class Statement:
    line: int
    sql: str | None             # None: a call that was not read as SQL
    native: str = ""            # the call as the file writes it (Alembic, Django, Rails)
    unread: str = ""            # why it was not read


@dataclass
class MigrationFile:
    path: str
    order: tuple
    source: str = "sql"         # sql | alembic | django | rails
    statements: list[Statement] = field(default_factory=list)
    wraps: bool = True          # the tool runs the file in one transaction
    wraps_basis: str = ""


@dataclass
class MigrationSet:
    root: str
    tool: str = "unknown"
    engine: str = "postgres"
    files: list[MigrationFile] = field(default_factory=list)


def split_sql(text: str) -> list[tuple[int, str]]:
    """(first line, statement) with comments dropped and quoted or dollar-quoted text kept whole."""
    out, buf, line, start, i, n = [], [], 1, 1, 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i)
            j = n if j < 0 else j + 2
            line += text.count("\n", i, j)
            i = j
            continue
        m = re.match(r"\$[A-Za-z_]*\$", text[i:i + 64]) if c == "$" else None
        if m or c in "'\"":
            if m:
                j = text.find(m.group(0), i + len(m.group(0)))
                j = n if j < 0 else j + len(m.group(0))
            else:
                j = i + 1
                while j < n and not (text[j] == c and text[j + 1:j + 2] != c):
                    j += 2 if text[j] == c else 1
                j = min(j + 1, n)
            if not buf:
                start = line
            buf.append(text[i:j])
            line += text.count("\n", i, j)
            i = j
            continue
        if c == ";":
            s = "".join(buf).strip()
            if s:
                out.append((start, s))
            buf = []
        elif buf or not c.isspace():
            if not buf:
                start = line
            buf.append(c)
        if c == "\n":
            line += 1
        i += 1
    s = "".join(buf).strip()
    if s:
        out.append((start, s))
    return out


def order_key(name: str) -> tuple:
    m = ORDER.match(name)
    nums = tuple(int(x) for x in re.split(r"[._]", m.group(1))) if m else (float("inf"),)
    return (nums, name)


def _read(root: Path, rel: str) -> str:
    try:
        p = root / rel
        if p.stat().st_size > MAX_FILE_BYTES:
            return ""
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _up_half(text: str) -> tuple[str, int, str]:
    """(the up half, the line it starts at minus one, the tool its markers name)."""
    for tool, up, down in (("goose", r"(?im)^--\s*\+goose\s+Up\b.*$", r"(?im)^--\s*\+goose\s+Down\b"),
                           ("dbmate", r"(?im)^--\s*migrate:up\b.*$", r"(?im)^--\s*migrate:down\b")):
        m = re.search(up, text)
        if m:
            d = re.search(down, text[m.end():])
            body = text[m.end():m.end() + d.start()] if d else text[m.end():]
            return body, text.count("\n", 0, m.end()), tool
    return text, 0, ""


def _sql_sets(root: Path, files: list[str], is_test, is_down) -> list[MigrationSet]:
    sets: dict[str, MigrationSet] = {}
    votes: dict[str, list[tuple[str, str]]] = {}
    for rel in files:
        if not rel.endswith(".sql") or is_test(rel) or is_down(rel):
            continue
        base = rel.rsplit("/", 1)[-1]
        m = PRISMA.match(rel)
        if m:
            where, key, tool = m.group(1), order_key(m.group(2)), "prisma"
        elif SQL_DIR.search(rel.rsplit("/", 1)[0] if "/" in rel else "") or FLYWAY.match(base):
            where, key = (rel.rsplit("/", 1)[0] if "/" in rel else ""), order_key(base)
            tool = "flyway" if FLYWAY.match(base) else "golang-migrate" if base.endswith(".up.sql") else ""
        else:
            continue
        text = _read(root, rel)
        body, skipped, marked = _up_half(text)
        tool = marked or tool
        if not tool and "--> statement-breakpoint" in text:
            tool = "drizzle"
        s = sets.setdefault(where, MigrationSet(root=where))
        votes.setdefault(where, []).append((tool, next((eng for eng, pat in OTHER_ENGINE if pat.search(text)), "")))
        f = MigrationFile(path=rel, order=key, statements=[Statement(line + skipped, sql) for line, sql in split_sql(body)])
        if re.search(r"(?im)^--\s*\+goose\s+NO\s+TRANSACTION|^--\s*migrate:up\s+transaction:false", text):
            f.wraps, f.wraps_basis = False, "the file turns its transaction off"
        elif any(st.sql and re.search(r"(?i)\bCONCURRENTLY\b", st.sql) for st in f.statements):
            f.wraps, f.wraps_basis = False, "the file already holds a CONCURRENTLY statement, which no transaction can hold"
        s.files.append(f)
    for where, s in sets.items():
        # the set's tool and engine are what most of its files say: one stray file name or word decides nothing
        for i, attr in ((0, "tool"), (1, "engine")):
            said = [v[i] for v in votes[where] if v[i]]
            top = max(set(said), key=said.count) if said else ""
            if top and said.count(top) * 2 >= len(votes[where]):
                setattr(s, attr, top)
        lock = _read(root, f"{where}/migration_lock.toml" if where else "migration_lock.toml")
        m = re.search(r'(?m)^\s*provider\s*=\s*"(\w+)"', lock)
        if m:
            s.tool = "prisma"
            s.engine = {"postgresql": "postgres", "postgres": "postgres", "cockroachdb": "postgres"}.get(m.group(1).lower(), m.group(1).lower())
        if (root / where / "meta" / "_journal.json").exists():
            s.tool = "drizzle"
        s.files.sort(key=lambda f: f.order)
        for f in s.files:
            if f.wraps:
                f.wraps_basis = (f"{TOOLS[s.tool][0]} runs each file in one transaction" if s.tool != "unknown"
                                 else "assumed: the runner applies each file in one transaction")
    return [s for s in sets.values() if s.files]


# --- Alembic ---------------------------------------------------------------------------------------------------------

SA_TYPES = {"Integer": "integer", "BigInteger": "bigint", "SmallInteger": "smallint", "Text": "text", "Boolean": "boolean",
            "Float": "double precision", "Date": "date", "UUID": "uuid", "JSON": "json", "JSONB": "jsonb", "LargeBinary": "bytea",
            "Uuid": "uuid", "INTEGER": "integer", "BIGINT": "bigint", "TEXT": "text", "BOOLEAN": "boolean"}


def _const(node):
    return node.value if isinstance(node, ast.Constant) else None


def _kw(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _arg(call: ast.Call, i: int, name: str):
    return call.args[i] if len(call.args) > i else _kw(call, name)


def _strs(node) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)) and all(isinstance(_const(e), str) for e in node.elts):
        return [e.value for e in node.elts]
    return None


def _text_of(node) -> str | None:
    """A string constant, or the string inside sa.text('...')."""
    if isinstance(_const(node), str):
        return node.value
    if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "text" and node.args:
        return _const(node.args[0]) if isinstance(_const(node.args[0]), str) else None
    return None


def _sa_type(node) -> str | None:
    call = node if isinstance(node, ast.Call) else None
    name = getattr((call.func if call else node), "attr", getattr((call.func if call else node), "id", ""))
    if name in SA_TYPES:
        return SA_TYPES[name]
    args = [_const(a) for a in (call.args if call else [])]
    if name in ("String", "VARCHAR"):
        return f"varchar({args[0]})" if args and isinstance(args[0], int) else "varchar"
    if name in ("Numeric", "NUMERIC") and call:
        return f"numeric({args[0]}, {args[1]})" if len(args) == 2 and all(isinstance(a, int) for a in args) else "numeric"
    if name in ("DateTime", "TIMESTAMP"):
        tz = _const(_kw(call, "timezone")) if call else None
        return "timestamptz" if tz else "timestamp"
    return None


def _q(name: str, schema=None) -> str:
    return (R.ident(schema) + "." if schema else "") + R.ident(name)


def _alembic_call(call: ast.Call) -> list[Statement]:
    name = call.func.attr
    native = ast.unparse(call)
    line = call.lineno

    def no(why: str) -> list[Statement]:
        return [Statement(line, None, native, why)]

    schema = _const(_kw(call, "schema")) if _kw(call, "schema") is not None else None
    if name == "execute":
        text = _text_of(_arg(call, 0, "sqltext"))
        if text is None:
            return no("op.execute with a statement built at run time")
        return [Statement(line, s, native) for _l, s in split_sql(text)]
    if name == "create_table":
        t = _const(_arg(call, 0, "table_name"))
        return [Statement(line, f"CREATE TABLE {_q(t, schema)} ()", native)] if isinstance(t, str) else []
    if name == "create_index":
        idx, t, cols = _const(_arg(call, 0, "index_name")), _const(_arg(call, 1, "table_name")), _strs(_arg(call, 2, "columns"))
        if not isinstance(t, str) or cols is None:
            return no("op.create_index with columns that are not plain names")
        where = _kw(call, "postgresql_where")
        if where is not None and _text_of(where) is None:
            return no("op.create_index with a condition built at run time")
        using = _const(_kw(call, "postgresql_using")) if _kw(call, "postgresql_using") is not None else None
        sql = (f"CREATE {'UNIQUE ' if _const(_kw(call, 'unique')) is True else ''}INDEX "
               f"{'CONCURRENTLY ' if _const(_kw(call, 'postgresql_concurrently')) is True else ''}"
               f"{R.ident(idx) + ' ' if isinstance(idx, str) else ''}ON {_q(t, schema)}"
               f"{' USING ' + using if isinstance(using, str) else ''} ({', '.join(R.ident(c) for c in cols)})"
               f"{' WHERE ' + _text_of(where) if where is not None else ''}")
        return [Statement(line, sql, native)]
    if name == "create_foreign_key":
        cn, src, ref = (_const(_arg(call, i, k)) for i, k in ((0, "constraint_name"), (1, "source_table"), (2, "referent_table")))
        local, remote = _strs(_arg(call, 3, "local_cols")), _strs(_arg(call, 4, "remote_cols"))
        if not isinstance(src, str) or not isinstance(ref, str) or not local or not remote:
            return no("op.create_foreign_key with names that are not plain")
        on = _const(_kw(call, "ondelete")) if _kw(call, "ondelete") is not None else None
        sql = (f"ALTER TABLE {_q(src, schema)} ADD {'CONSTRAINT ' + R.ident(cn) + ' ' if isinstance(cn, str) else ''}FOREIGN KEY "
               f"({', '.join(R.ident(c) for c in local)}) REFERENCES {_q(ref, _const(_kw(call, 'referent_schema')) if _kw(call, 'referent_schema') is not None else None)} "
               f"({', '.join(R.ident(c) for c in remote)})"
               f"{' ON DELETE ' + on if isinstance(on, str) else ''}"
               f"{' NOT VALID' if _const(_kw(call, 'postgresql_not_valid')) is True else ''}")
        return [Statement(line, sql, native)]
    if name == "create_check_constraint":
        cn, t, cond = _const(_arg(call, 0, "constraint_name")), _const(_arg(call, 1, "table_name")), _text_of(_arg(call, 2, "condition"))
        if not isinstance(t, str) or cond is None:
            return no("op.create_check_constraint with a condition built at run time")
        return [Statement(line, f"ALTER TABLE {_q(t, schema)} ADD {'CONSTRAINT ' + R.ident(cn) + ' ' if isinstance(cn, str) else ''}"
                                f"CHECK ({cond}){' NOT VALID' if _const(_kw(call, 'postgresql_not_valid')) is True else ''}", native)]
    if name == "alter_column":
        t, c = _const(_arg(call, 0, "table_name")), _const(_arg(call, 1, "column_name"))
        if not isinstance(t, str) or not isinstance(c, str):
            return []
        out = []
        ty = _kw(call, "type_")
        if ty is not None:
            pg = _sa_type(ty)
            if pg is None:
                return no("op.alter_column to a type that is not read")
            using = _const(_kw(call, "postgresql_using")) if _kw(call, "postgresql_using") is not None else None
            out.append(Statement(line, f"ALTER TABLE {_q(t, schema)} ALTER COLUMN {R.ident(c)} TYPE {pg}"
                                       f"{' USING ' + using if isinstance(using, str) else ''}", native))
        if _const(_kw(call, "nullable")) is False:
            out.append(Statement(line, f"ALTER TABLE {_q(t, schema)} ALTER COLUMN {R.ident(c)} SET NOT NULL", native))
        return out
    if name == "add_column":
        t, col = _const(_arg(call, 0, "table_name")), _arg(call, 1, "column")
        if not isinstance(t, str) or not isinstance(col, ast.Call) or not col.args or not isinstance(_const(col.args[0]), str):
            return []
        default = _kw(col, "server_default")
        if default is None:
            return []           # no server default: PostgreSQL adds the column without touching the rows
        expr = _text_of(default)
        if expr is None and isinstance(default, ast.Call) and isinstance(default.func, ast.Attribute) \
                and getattr(default.func.value, "attr", getattr(default.func.value, "id", "")) == "func":
            expr = f"{default.func.attr}()"
        pg = _sa_type(col.args[1]) if len(col.args) > 1 else None
        if expr is None or pg is None:
            return no("op.add_column with a default or a type that is not read")
        return [Statement(line, f"ALTER TABLE {_q(t, schema)} ADD COLUMN {R.ident(col.args[0].value)} {pg}"
                                f"{' NOT NULL' if _const(_kw(col, 'nullable')) is False else ''} DEFAULT {expr}", native)]
    return []


def _alembic_file(rel: str, text: str) -> MigrationFile | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    up = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade"), None)
    if up is None:
        return None
    f = MigrationFile(path=rel, order=order_key(rel.rsplit("/", 1)[-1]), source="alembic", wraps_basis="Alembic runs a revision in a transaction")
    calls = [n for n in ast.walk(up) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "op"]
    auto = {id(c) for w in ast.walk(up) if isinstance(w, ast.With) and "autocommit_block" in ast.unparse(w.items[0].context_expr)
            for c in ast.walk(w) if isinstance(c, ast.Call)}
    for call in sorted(calls, key=lambda c: (c.lineno, c.col_offset)):
        got = _alembic_call(call)
        if id(call) in auto and got:
            f.wraps, f.wraps_basis = False, "the revision uses an autocommit block"
        f.statements += got
    return f


# --- Django ----------------------------------------------------------------------------------------------------------

def _django_file(rel: str, text: str) -> MigrationFile | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Migration"), None)
    if cls is None:
        return None
    parts = rel.split("/")
    app = parts[-3] if len(parts) >= 3 else ""
    f = MigrationFile(path=rel, order=order_key(parts[-1]), source="django", wraps_basis="Django runs a migration in a transaction on PostgreSQL")
    for node in cls.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "atomic" for t in node.targets) and _const(node.value) is False:
            f.wraps, f.wraps_basis = False, "the migration sets atomic = False"
        if not (isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "operations" for t in node.targets)
                and isinstance(node.value, (ast.List, ast.Tuple))):
            continue
        for call in node.value.elts:
            if not isinstance(call, ast.Call):
                continue
            name = getattr(call.func, "attr", getattr(call.func, "id", ""))
            native = ast.unparse(call)
            if name == "CreateModel":
                m = _const(_arg(call, 0, "name"))
                if isinstance(m, str):
                    f.statements.append(Statement(call.lineno, f"CREATE TABLE {R.ident(f'{app}_{m.lower()}')} ()", native))
            elif name == "RunSQL":
                text_ = _const(_arg(call, 0, "sql"))
                if isinstance(text_, str):
                    f.statements += [Statement(call.lineno, s, native) for _l, s in split_sql(text_)]
                else:
                    f.statements.append(Statement(call.lineno, None, native, "RunSQL with statements that are not one plain string"))
            elif name == "AddIndex":
                model, index = _const(_arg(call, 0, "model_name")), _arg(call, 1, "index")
                fields = _strs(_kw(index, "fields")) if isinstance(index, ast.Call) else None
                idx = _const(_kw(index, "name")) if isinstance(index, ast.Call) and _kw(index, "name") is not None else None
                plain = isinstance(index, ast.Call) and getattr(index.func, "attr", getattr(index.func, "id", "")) == "Index" \
                    and not any(k.arg in ("condition", "expressions", "include", "opclasses") for k in index.keywords) and not index.args
                if not isinstance(model, str) or not fields or not isinstance(idx, str) or not plain:
                    f.statements.append(Statement(call.lineno, None, native, "AddIndex that is not a plain named index on fields"))
                    continue
                cols = ", ".join(f"«{c.lstrip('-')}»" + (" DESC" if c.startswith("-") else "") for c in fields)
                f.statements.append(Statement(call.lineno, f"CREATE INDEX {R.ident(idx)} ON {R.ident(f'{app}_{model.lower()}')} ({cols})", native))
    return f


def bind_django_columns(sql: str, columns: list[str]) -> str:
    """The «field» marks of a Django index as the table's columns: the field's own name, else `<field>_id` (a relation)."""
    have = {c.lower(): c for c in columns}

    def col(m):
        n = m.group(1)
        return R.ident(have.get(n.lower()) or have.get(n.lower() + "_id") or n)
    return re.sub(r"«([^»]+)»", col, sql)


# --- Rails -----------------------------------------------------------------------------------------------------------

RAILS_INDEX = re.compile(r"^\s*add_index\s*\(?\s*[:\"'](\w+)[\"']?\s*,\s*(\[[^\]]*\]|[:\"']\w+[\"']?)(.*)$")
RAILS_TABLE = re.compile(r"^\s*create_table\s*\(?\s*[:\"'](\w+)")


def _rails_file(rel: str, text: str) -> MigrationFile:
    f = MigrationFile(path=rel, order=order_key(rel.rsplit("/", 1)[-1]), source="rails", wraps_basis="Rails runs a migration in a transaction on PostgreSQL")
    if re.search(r"(?m)^\s*disable_ddl_transaction!", text):
        f.wraps, f.wraps_basis = False, "the migration calls disable_ddl_transaction!"
    down = False
    for no, line in enumerate(text.splitlines(), 1):
        if re.match(r"\s*def\s+down\b", line):
            down = True
        elif re.match(r"\s*def\s+(?:up|change)\b", line):
            down = False
        if down:
            continue
        m = RAILS_TABLE.match(line)
        if m:
            f.statements.append(Statement(no, f"CREATE TABLE {R.ident(m.group(1))} ()", line.strip()))
            continue
        m = RAILS_INDEX.match(line)
        if not m:
            continue
        table, cols, opts = m.group(1), re.findall(r"\w+", m.group(2)), m.group(3)
        if re.search(r"\b(?:where|using|order|length|opclass|include)\s*:", opts) or line.rstrip().endswith(","):
            f.statements.append(Statement(no, None, line.strip(), "add_index with options that are not read"))
            continue
        name = re.search(r"\bname:\s*[:\"'](\w+)", opts)
        idx = name.group(1) if name else f"index_{table}_on_{'_and_'.join(cols)}"
        unique = "UNIQUE " if re.search(r"unique:\s*true", opts) else ""
        conc = "CONCURRENTLY " if re.search(r"algorithm:\s*:concurrently", opts) else ""
        f.statements.append(Statement(no, f"CREATE {unique}INDEX {conc}{R.ident(idx)} ON {R.ident(table)} "
                                          f"({', '.join(R.ident(c) for c in cols)})", line.strip()))
    return f


def _code_sets(root: Path, files: list[str], is_test) -> list[MigrationSet]:
    sets: dict[tuple[str, str], MigrationSet] = {}
    for rel in files:
        if is_test(rel):
            continue
        where, _, base = rel.rpartition("/")
        f = None
        if rel.endswith(".py") and where.endswith("versions") and base != "__init__.py":
            text = _read(root, rel)
            f, tool = (_alembic_file(rel, text), "alembic") if "def upgrade" in text and "op." in text else (None, "")
        elif rel.endswith(".py") and where.endswith("migrations") and base != "__init__.py":
            text = _read(root, rel)
            f, tool = (_django_file(rel, text), "django") if "class Migration" in text else (None, "")
        elif rel.endswith(".rb") and where.endswith("db/migrate"):
            f, tool = _rails_file(rel, _read(root, rel)), "rails"
        if f is not None:
            sets.setdefault((where, tool), MigrationSet(root=where, tool=tool)).files.append(f)
    for s in sets.values():
        s.files.sort(key=lambda f: f.order)
    return list(sets.values())


def load(root: Path, files: list[str] | None = None) -> list[MigrationSet]:
    """Every migration set of the repository (tracked files), each file's statements in order."""
    from ...discover import list_files
    from ...discover.base import is_test_path
    from ...discover.schema import is_down_migration
    from ...discover.supabase_sql import is_seed
    root = Path(root)
    files = sorted(files if files is not None else list_files(root))
    return _sql_sets(root, files, lambda f: is_test_path(f) or is_seed(f), is_down_migration) + _code_sets(root, files, is_test_path)
