"""A Supabase (or any PostgreSQL) project's schema as its SQL files declare it: what the PostgREST translation and the
row-level security kind need beyond the inventory's tables.

Read, in migration order (file path order; `supabase/migrations/<stamp>_name.sql` sorts by its stamp): every `.sql`
file of the repository outside dependencies, build output and tests, a down migration left out. `supabase/seed.sql`
is read for its schema statements only: its rows are never data (discovery leaves its INSERTs out as call sites too).

  tables     CREATE TABLE (columns, primary key), ALTER TABLE ... ADD COLUMN
  fks        foreign keys (inline, table-level, ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY)
  indexes    CREATE INDEX, primary keys and unique constraints (DROP INDEX followed)
  functions  CREATE FUNCTION: name, arguments, whether it returns a set or a table, language, body
  policies   CREATE POLICY name ON t [AS PERMISSIVE|RESTRICTIVE] [FOR cmd] [TO roles] [USING (...)] [WITH CHECK (...)];
             DROP POLICY and ALTER POLICY ... USING followed
  rls        ALTER TABLE t ENABLE ROW LEVEL SECURITY (DISABLE followed)

Nothing runs; text only.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from ..engines import pg_ddl as D
from .base import is_test_path
from .schema import _balanced, is_down_migration

SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".next", "vendor", "target", "__pycache__", ".venv", "venv"}
SEED = re.compile(r"(^|/)seeds?(/|[^/]*\.sql$)|(^|/)seed[^/]*\.sql$", re.I)
IDENT = D.IDENT
QNAME = D.QNAME


def is_seed(rel: str) -> bool:
    return bool(SEED.search(rel))


@dataclass
class Policy:
    name: str
    table: str                  # schema.table as written (unquoted)
    command: str = "ALL"        # ALL | SELECT | INSERT | UPDATE | DELETE
    roles: list[str] = field(default_factory=lambda: ["public"])
    permissive: bool = True
    using: str = ""
    check: str = ""
    defined_at: str = ""
    sql: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "table": self.table, "command": self.command, "roles": self.roles,
                "permissive": self.permissive, "using": self.using, "check": self.check, "defined_at": self.defined_at}


@dataclass
class Function:
    name: str
    args: list[tuple[str, str]]
    returns: str
    language: str
    sql: str
    defined_at: str
    security_definer: bool = False

    @property
    def returns_table(self) -> bool:
        r = self.returns.lower()
        return r.startswith(("setof", "table")) or r in ("record",)


class SqlProject:
    def __init__(self):
        self.tables: dict[str, D.PgTable] = {}          # schema.table -> table
        self.defined_at: dict[str, str] = {}
        self.fks: list[dict] = []
        self.indexes: dict[str, D.Index] = {}           # index name -> index
        self.index_at: dict[str, str] = {}              # index name -> file:line of its CREATE INDEX
        self.enums: dict[str, list[str]] = {}           # type name -> labels (CREATE TYPE ... AS ENUM)
        self.types: list[str] = []                      # CREATE TYPE / DOMAIN statements, in order
        self.functions: dict[str, Function] = {}       # bare name -> last definition
        self.policies: dict[tuple[str, str], Policy] = {}
        self.rls: set[str] = set()
        self.files = 0
        self.max_rows: int | None = 1000      # supabase/config.toml [api] max_rows; Supabase's default otherwise

    # -- reading --------------------------------------------------------------------------------------------------
    def add(self, rel: str, text: str) -> None:
        self.files += 1
        seed = is_seed(rel)
        pos = 0
        for stmt in D.split_statements(text):
            at = text.find(stmt[:40], pos)
            if at >= 0:
                pos = at
            where = f"{rel}:{text.count(chr(10), 0, max(pos, 0)) + 1}"
            try:
                self._statement(stmt, where, seed)
            except Exception:       # noqa: BLE001 -- one odd statement must not stop the rest
                continue

    def _statement(self, stmt: str, where: str, seed: bool) -> None:
        head = re.sub(r"\s+", " ", stmt[:200]).upper().lstrip()
        if head.startswith("CREATE") and D.CREATE_TABLE.match(stmt):
            t = D.parse_table(stmt)
            if t and t.columns:
                key = norm(t.name)
                if key in self.tables and re.search(r"\bIF\s+NOT\s+EXISTS\b", stmt[:300], re.I):
                    return          # the table is there: the statement does nothing
                self.tables[key] = t
                self.defined_at.setdefault(key, where)
                for ix in t.indexes:
                    self.indexes[ix.name + "@" + key] = ix
                self.fks.extend(D.foreign_keys(stmt))
            return
        if re.match(r"CREATE (UNIQUE )?INDEX", head):
            ix = D.parse_index(stmt)
            if ix:
                self.indexes[ix.name] = ix
                self.index_at[ix.name] = where
            return
        if re.match(r"CREATE (TYPE|DOMAIN)\b", head):
            self.types.append(stmt.strip())
            m = re.match(rf"\s*CREATE\s+TYPE\s+({QNAME})\s+AS\s+ENUM\s*\((.*)\)\s*$", stmt, re.I | re.S)
            if m:
                self.enums[D.unquote(m.group(1)).split(".")[-1]] = re.findall(r"'((?:[^']|'')*)'", m.group(2))
            return
        if head.startswith("DROP TABLE"):
            for name in re.findall(rf"({QNAME})", re.sub(r"(?i)^\s*DROP\s+TABLE\s+(IF\s+EXISTS\s+)?", "", stmt).split(" CASCADE")[0])[:20]:
                key = norm(D.unquote(name))
                self.tables.pop(key, None)
                self.policies = {k: v for k, v in self.policies.items() if k[0] != key}
            return
        if head.startswith("DROP INDEX"):
            for name in re.findall(rf"({QNAME})", re.sub(r"(?i)^\s*DROP\s+INDEX\s+(CONCURRENTLY\s+)?(IF\s+EXISTS\s+)?", "", stmt))[:20]:
                self.indexes.pop(D.unquote(name).split(".")[-1], None)
            return
        if head.startswith("ALTER TABLE"):
            m = re.match(rf"\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s+(.*)$", stmt, re.I | re.S)
            if not m:
                return
            table, rest = norm(D.unquote(m.group(1))), m.group(2)
            if re.match(r"ENABLE\s+ROW\s+LEVEL\s+SECURITY|FORCE\s+ROW\s+LEVEL\s+SECURITY", rest, re.I):
                self.rls.add(table)
            elif re.match(r"DISABLE\s+ROW\s+LEVEL\s+SECURITY", rest, re.I):
                self.rls.discard(table)
            self.fks.extend(D.foreign_keys(stmt))
            t = self.tables.get(table)
            if t is not None:
                for cm in re.finditer(rf"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?({IDENT})\s+((?:[^,()]|\([^()]*\))+)", rest, re.I):
                    col = D.unquote(cm.group(1))
                    stop = D.TYPE_END.search(" " + cm.group(2))
                    t.columns.setdefault(col, (cm.group(2)[:stop.start() - 1] if stop else cm.group(2)).strip())
                pk = re.search(r"ADD\s+(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\s*\(([^)]*)\)", rest, re.I)
                if pk:
                    cols = [D.unquote(c.strip()) for c in pk.group(1).split(",")]
                    t.indexes.append(D.Index(name=f"{t.name.split('.')[-1]}_pkey", table=t.name, unique=True, primary=True,
                                             columns=[D.IndexColumn(text=c, column=c) for c in cols]))
            return
        if head.startswith("CREATE") and re.match(r"CREATE (OR REPLACE )?FUNCTION", head):
            f = parse_function(stmt, where)
            if f:
                self.functions[f.name.split(".")[-1].lower()] = f
            return
        if head.startswith("CREATE POLICY"):
            p = parse_policy(stmt, where)
            if p:
                self.policies[(p.table, p.name)] = p
            return
        if head.startswith("DROP POLICY"):
            m = re.match(rf"\s*DROP\s+POLICY\s+(?:IF\s+EXISTS\s+)?({IDENT})\s+ON\s+({QNAME})", stmt, re.I)
            if m:
                self.policies.pop((norm(D.unquote(m.group(2))), _pname(m.group(1))), None)
            return
        if head.startswith("ALTER POLICY"):
            m = re.match(rf"\s*ALTER\s+POLICY\s+({IDENT})\s+ON\s+({QNAME})(.*)$", stmt, re.I | re.S)
            if m:
                p = self.policies.get((norm(D.unquote(m.group(2))), _pname(m.group(1))))
                if p:
                    u = _clause(m.group(3), r"USING")
                    c = _clause(m.group(3), r"WITH\s+CHECK")
                    p.using = u if u is not None else p.using
                    p.check = c if c is not None else p.check

    # -- views ----------------------------------------------------------------------------------------------------
    def pks(self) -> dict[str, list[str]]:
        out = {}
        for key, t in self.tables.items():
            pk = next((i for i in t.indexes if i.primary), None)
            if pk:
                out[key.split(".")[-1]] = [c.column for c in pk.columns]
        return out

    def columns(self) -> dict[str, list[str]]:
        return {key.split(".")[-1]: list(t.columns) for key, t in self.tables.items()}

    def table(self, name: str) -> D.PgTable | None:
        key = norm(name)
        return self.tables.get(key) or next((t for k, t in self.tables.items() if k.split(".")[-1] == key.split(".")[-1]), None)

    def indexes_on(self, table: str) -> list[D.Index]:
        bare = norm(table).split(".")[-1]
        out = [i for i in self.indexes.values() if norm(i.table).split(".")[-1] == bare]
        t = self.table(table)
        if t:
            out += [i for i in t.indexes if i not in out]
        return out

    def schema(self):
        from .postgrest import Schema
        fns = {k: {"name": f.name if "." in f.name else f"public.{f.name}", "args": f.args, "returns_table": f.returns_table,
                   "language": f.language} for k, f in self.functions.items()}
        # a bare `.from('t')` reads the client's schema, public unless the code says otherwise: a table of the same name
        # in another schema does not displace it
        schemas: dict[str, str] = {}
        for k in self.tables:
            if schemas.get(k.split(".")[-1]) != "public":
                schemas[k.split(".")[-1]] = k.split(".")[0]
        return Schema(fks=self.fks, pks=self.pks(), columns=self.columns(), functions=fns, schemas=schemas, max_rows=self.max_rows)


def norm(name: str) -> str:
    name = name.replace('"', "")
    return (name if "." in name else f"public.{name}").lower()


def _pname(text: str) -> str:
    return text[1:-1] if text.startswith('"') else text


def _clause(text: str, word: str) -> str | None:
    """The parenthesised expression after USING / WITH CHECK."""
    m = re.search(rf"\b{word}\s*\(", text, re.I)
    if not m:
        return None
    start = m.end() - 1
    end = _balanced(text, start)
    if end < 0:
        return None
    return re.sub(r"\s+", " ", text[start + 1:end - 1]).strip()


POLICY = re.compile(rf"\s*CREATE\s+POLICY\s+({IDENT})\s+ON\s+({QNAME})(.*)$", re.I | re.S)


def parse_policy(stmt: str, where: str = "") -> Policy | None:
    m = POLICY.match(stmt)
    if not m:
        return None
    rest = m.group(3)
    p = Policy(name=_pname(m.group(1)), table=norm(D.unquote(m.group(2))), defined_at=where, sql=stmt.strip())
    head = rest
    cut = re.search(r"\bUSING\s*\(|\bWITH\s+CHECK\s*\(", rest, re.I)
    if cut:
        head = rest[:cut.start()]
    if re.search(r"\bAS\s+RESTRICTIVE\b", head, re.I):
        p.permissive = False
    cm = re.search(r"\bFOR\s+(ALL|SELECT|INSERT|UPDATE|DELETE)\b", head, re.I)
    if cm:
        p.command = cm.group(1).upper()
    tm = re.search(r"\bTO\s+(.+)$", head, re.I | re.S)
    if tm:
        p.roles = [r.strip().strip('"').lower() for r in tm.group(1).split(",") if r.strip()]
    p.using = _clause(rest, "USING") or ""
    p.check = _clause(rest, r"WITH\s+CHECK") or ""
    return p


FUNCTION = re.compile(rf"\s*CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+({QNAME})\s*\(", re.I)


def parse_function(stmt: str, where: str = "") -> Function | None:
    m = FUNCTION.match(stmt)
    if not m:
        return None
    start = m.end() - 1
    end = _balanced(stmt, start)
    if end < 0:
        return None
    args = []
    from .schema import _split_top
    for a in _split_top(stmt[start + 1:end - 1]):
        a = re.sub(r"\s+DEFAULT\s+.*$|\s*=\s*.*$", "", a.strip(), flags=re.I | re.S)
        a = re.sub(r"^(IN|OUT|INOUT|VARIADIC)\s+", "", a, flags=re.I)
        parts = a.split(None, 1)
        if len(parts) == 2:
            args.append((D.unquote(parts[0]), parts[1].strip()))
    tail = stmt[end:]
    rm = re.search(r"\bRETURNS\s+(SETOF\s+\S+|TABLE\s*\(|[\w.\"\[\]]+(?:\s*\([^)]*\))?)", tail, re.I)
    lm = re.search(r"\bLANGUAGE\s+'?(\w+)'?", tail, re.I)
    return Function(name=D.unquote(m.group(1)), args=args, returns=(rm.group(1) if rm else "").strip(),
                    language=(lm.group(1).lower() if lm else ""), sql=stmt.strip(), defined_at=where,
                    security_definer=bool(re.search(r"\bSECURITY\s+DEFINER\b", tail, re.I)))


def sql_files(root) -> list[str]:
    out = []
    root = str(root)
    names: dict[str, list[str]] = {}
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith("."))
        sql = [f for f in files if f.endswith(".sql")]
        if sql:
            names[os.path.relpath(d, root)] = sql
    for d, files in names.items():
        for f in files:
            rel = os.path.normpath(os.path.join(d, f))
            if not is_test_path(rel) and not is_down_migration(rel) and not skipped_by_supabase(rel, names):
                out.append(rel)
    return sorted(out, key=_order)


CLI_NAME = re.compile(r"^\d+_.*\.sql$")
CLI_SHARE = 0.9


def skipped_by_supabase(rel: str, names: dict[str, list[str]] | None = None) -> bool:
    """The Supabase CLI applies only `supabase/migrations/<digits>_<name>.sql` and skips any other file there. Followed when
    the directory is run by the CLI: when at least CLI_SHARE of its files have that name (a project whose files are mostly
    named otherwise, `007b_x.sql`, applies them another way, in name order)."""
    d, base = os.path.split(rel)
    if not d.replace("\\", "/").endswith("supabase/migrations") or CLI_NAME.match(base):
        return False
    files = (names or {}).get(d) or []
    return bool(files) and sum(1 for f in files if CLI_NAME.match(f)) >= CLI_SHARE * len(files)


def _order(rel: str) -> tuple:
    # migrations before the seed, the seed last
    return (1 if is_seed(rel) else 0, rel)


_CACHE: dict[str, SqlProject] = {}


def load(root, max_bytes: int = 64_000_000) -> SqlProject:
    key = os.path.abspath(str(root))
    got = _CACHE.get(key)
    if got is not None:
        return got
    p = SqlProject()
    for rel in sql_files(root):
        path = os.path.join(key, rel)
        try:
            if os.path.getsize(path) > max_bytes:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                p.add(rel, fh.read())
        except OSError:
            continue
    p.max_rows = config_max_rows(key)
    _CACHE.clear()
    _CACHE[key] = p
    return p


def is_supabase(root) -> bool:
    return os.path.isdir(os.path.join(str(root), "supabase"))


def config_max_rows(root: str) -> int | None:
    """`[api] max_rows` of supabase/config.toml; 1000 (Supabase's default) when the file does not set it."""
    path = os.path.join(root, "supabase", "config.toml")
    try:
        import tomllib
        with open(path, "rb") as fh:
            api = tomllib.load(fh).get("api") or {}
        v = api.get("max_rows")
        return int(v) if v else 1000
    except (OSError, ValueError, TypeError):
        return 1000
