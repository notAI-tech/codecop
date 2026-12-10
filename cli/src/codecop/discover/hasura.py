"""Hasura (and Nhost) GraphQL operations as the SQL Hasura sends to PostgreSQL.

Found only in a repository with Hasura metadata (`metadata/databases/<db>/tables/*.yaml`, or the older single
`metadata/tables.yaml`). Read from it: each tracked table's GraphQL names (custom_name, custom_root_fields, custom column
names), its object and array relationships (a foreign key, or a manual column mapping) and its permissions. Columns,
primary keys and foreign keys come from the repository's SQL (`migrations/<db>/<stamp>_<name>/up.sql`: supabase_sql).

Operations are read from `gql` / `graphql` tagged templates, `gql(...)` calls, any template literal that starts with
query / mutation / subscription / fragment, and `.graphql` / `.gql` files; fragments are found by name across the
repository. Each root field of an operation is one statement, written the way Hasura compiles it:

  select        SELECT <columns>, <relationships> FROM (SELECT * FROM t WHERE <where> AND <permission> ORDER BY ..
                LIMIT .. OFFSET ..) AS "_root_base" LEFT OUTER JOIN LATERAL (<relationship>) ON ('true') ...
                an object relationship reads its row with LIMIT 1 (json_build_object), an array relationship aggregates
                (json_agg, with its own where / order_by / limit); a relationship in a where is an EXISTS subquery
  _by_pk        the same read with WHERE <primary key> = value
  _aggregate    SELECT count(*), sum(..), .. FROM (<the read>) (its `nodes` are a second statement)
  insert        INSERT INTO t (..) VALUES (..) [ON CONFLICT ON CONSTRAINT c DO UPDATE SET .. | DO NOTHING] RETURNING *
  update        UPDATE t SET c = v, n = n + v WHERE <where> AND <permission> RETURNING *
  delete        DELETE FROM t WHERE <where> AND <permission> RETURNING *

Permissions: Hasura adds a role's row filter to every table it reads for that role (it does not use row-level security).
The filter of the role `user` is applied, or of the one role a table has; a session variable (`X-Hasura-User-Id`) is a
run-time part. Approximate where said (each site's `orm.notes`): the outer JSON wrapper Hasura puts around the read is
left out (it reads no table), values are untyped literals, a `where` / `_set` / `objects` passed whole as a variable is
read from the permission's columns or left out, nested inserts are not written.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .base import RawSite, is_test_path
from .postgrest import q, qi

NAME = "hasura"
CODE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".py")
DOC_EXTS = (".graphql", ".gql")
SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".next", "vendor", "target", "__pycache__", ".venv", "venv", ".nuxt"}


class Untranslatable(Exception):
    pass


# ---- a small YAML reader (Hasura's generated metadata: block mappings and sequences, flow [] {}, !include) --------

def _strip_comment(line: str) -> str:
    out, quote = [], ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _scalar(s: str):
    s = s.strip()
    if not s or s in ("~", "null", "Null", "NULL"):
        return None
    if s[0] in "[{":
        return _flow(s)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        return s[1:-1].replace("''", "'") if s[0] == "'" else s[1:-1].replace('\\"', '"')
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d*", s):
        return float(s)
    return s


def _split_flow(s: str) -> list[str]:
    out, depth, cur, quote = [], 0, [], ""
    for ch in s:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return [x.strip() for x in out]


def _key_split(s: str) -> tuple[str, str] | None:
    quote = ""
    for i, ch in enumerate(s):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"" and i == 0:
            quote = ch
        elif ch == ":" and (i + 1 == len(s) or s[i + 1] == " "):
            k = s[:i].strip()
            return (k[1:-1] if len(k) >= 2 and k[0] == k[-1] and k[0] in "'\"" else k), s[i + 1:].strip()
    return None


def _flow(s: str):
    s = s.strip()
    if s.startswith("["):
        return [_scalar(x) for x in _split_flow(s[1:-1])]
    out = {}
    for part in _split_flow(s[1:-1]):
        kv = _key_split(part)
        if kv:
            out[kv[0]] = _scalar(kv[1])
    return out


def load_yaml(text: str):
    lines = []
    for raw in text.splitlines():
        s = _strip_comment(raw.replace("\t", "  "))
        if not s.strip() or s.strip() in ("---", "..."):
            continue
        lines.append([len(s) - len(s.lstrip(" ")), s.strip()])
    pos = [0]

    def node(min_indent: int):
        if pos[0] >= len(lines) or lines[pos[0]][0] < min_indent:
            return None
        ind, s = lines[pos[0]]
        if s == "-" or s.startswith("- "):
            return seq(ind)
        if _key_split(s) is None:
            pos[0] += 1
            return _scalar(s)
        return mapping(ind)

    def seq(ind: int) -> list:
        out = []
        while pos[0] < len(lines) and lines[pos[0]][0] == ind and (lines[pos[0]][1] == "-" or lines[pos[0]][1].startswith("- ")):
            rest = lines[pos[0]][1][1:]
            content = rest.lstrip(" ")
            if not content:
                pos[0] += 1
                out.append(node(ind + 1))
                continue
            kv = _key_split(content) if not content.startswith(("[", "{", "'", '"', "!")) else None
            if kv is None and not content.startswith("- "):
                pos[0] += 1
                out.append(_scalar(content))
                continue
            lines[pos[0]] = [ind + 1 + len(rest) - len(content), content]
            out.append(node(lines[pos[0]][0]))
        return out

    def mapping(ind: int) -> dict:
        out = {}
        while pos[0] < len(lines) and lines[pos[0]][0] == ind:
            s = lines[pos[0]][1]
            if s.startswith("- "):
                break
            kv = _key_split(s)
            if kv is None:
                pos[0] += 1
                continue
            key, rest = kv
            pos[0] += 1
            if rest and rest[0] in "|>":
                block = []
                while pos[0] < len(lines) and lines[pos[0]][0] > ind:
                    block.append(lines[pos[0]][1])
                    pos[0] += 1
                out[key] = "\n".join(block)
            elif rest:
                out[key] = _scalar(rest)
            elif pos[0] < len(lines) and (lines[pos[0]][0] > ind or (lines[pos[0]][0] == ind and lines[pos[0]][1].startswith("- "))):
                out[key] = node(lines[pos[0]][0])
            else:
                out[key] = None
        return out

    return node(0)


# ---- metadata --------------------------------------------------------------------------------------------------

@dataclass
class Rel:
    name: str
    many: bool
    remote: str                                   # schema.table
    pairs: list[tuple[str, str]]                  # (local column, remote column)


@dataclass
class HTable:
    key: str                                      # schema.table
    gql: str                                      # the GraphQL base name
    columns_in: dict[str, str] = field(default_factory=dict)     # GraphQL name -> column
    roots: dict[str, str] = field(default_factory=dict)          # root kind -> custom name
    rels: dict[str, Rel] = field(default_factory=dict)
    perms: dict[str, dict] = field(default_factory=dict)         # select|insert|update|delete -> role -> permission
    raw_rels: list = field(default_factory=list)

    def col(self, name: str) -> str:
        return self.columns_in.get(name, name)


ROOT_KINDS = {"select": "{}", "select_by_pk": "{}_by_pk", "select_aggregate": "{}_aggregate", "insert": "insert_{}",
              "insert_one": "insert_{}_one", "update": "update_{}", "update_by_pk": "update_{}_by_pk",
              "update_many": "update_{}_many", "delete": "delete_{}", "delete_by_pk": "delete_{}_by_pk"}


def _tname(t) -> str:
    if isinstance(t, dict):
        return f"{t.get('schema') or 'public'}.{t.get('name')}".lower()
    return f"public.{t}".lower()


def _metadata_files(root: str) -> list[tuple[str, str]]:
    """[(path, kind)]: per-table files of metadata v3 (`databases/<db>/tables/*.yaml`) and v2 `metadata/tables.yaml`."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith("."))
        rel = os.path.relpath(d, root).replace("\\", "/")
        if re.search(r"(^|/)metadata/databases/[^/]+/tables$", rel):
            out += [(os.path.join(d, f), "table") for f in sorted(files) if f.endswith((".yaml", ".yml")) and f not in ("tables.yaml", "tables.yml")]
        elif re.search(r"(^|/)metadata$", rel) and "tables.yaml" in files and "databases" not in dirs:
            out.append((os.path.join(d, "tables.yaml"), "v2"))
    return out


def _db_kinds(root: str) -> dict[str, str]:
    """Database name -> kind (postgres, citus, mssql, bigquery, ...) from databases.yaml."""
    out = {}
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
        if d.replace("\\", "/").endswith("metadata/databases") and "databases.yaml" in files:
            try:
                with open(os.path.join(d, "databases.yaml"), encoding="utf-8", errors="replace") as fh:
                    for db in load_yaml(fh.read()) or []:
                        if isinstance(db, dict) and db.get("name"):
                            out[str(db["name"])] = str(db.get("kind") or "postgres")
            except OSError:
                pass
    return out


class Metadata:
    def __init__(self, root: str):
        self.tables: dict[str, HTable] = {}
        self.roots: dict[str, tuple[HTable, str]] = {}
        kinds = _db_kinds(root)
        for path, kind in _metadata_files(root):
            if kind == "table":
                db = path.replace("\\", "/").split("/databases/")[-1].split("/")[0]
                if kinds.get(db, "postgres") not in ("postgres", "citus", "cockroach"):
                    continue
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    doc = load_yaml(fh.read())
            except (OSError, RecursionError):
                continue
            for t in ([doc] if kind == "table" else (doc if isinstance(doc, list) else [])):
                if isinstance(t, dict) and t.get("table"):
                    self._add(t)

    def _add(self, t: dict) -> None:
        key = _tname(t["table"])
        schema, name = key.split(".", 1)
        cfg = t.get("configuration") or {}
        base = cfg.get("custom_name") or (name if schema == "public" else f"{schema}_{name}")
        ht = HTable(key, base)
        for col, gname in (cfg.get("custom_column_names") or {}).items():
            ht.columns_in[str(gname)] = col
        for col, c in (cfg.get("column_config") or {}).items():
            if isinstance(c, dict) and c.get("custom_name"):
                ht.columns_in[str(c["custom_name"])] = col
        crf = cfg.get("custom_root_fields") or {}
        for k, v in crf.items():
            v = v.get("name") if isinstance(v, dict) else v
            if v:
                ht.roots[k] = str(v)
        for kind in ("select", "insert", "update", "delete"):
            for p in t.get(f"{kind}_permissions") or []:
                if isinstance(p, dict) and p.get("role"):
                    ht.perms.setdefault(kind, {})[str(p["role"])] = p.get("permission") or {}
        ht.raw_rels = [(r, False) for r in t.get("object_relationships") or []] + [(r, True) for r in t.get("array_relationships") or []]
        self.tables[key] = ht
        for kind, pattern in ROOT_KINDS.items():
            self.roots[ht.roots.get(kind) or pattern.format(base)] = (ht, kind)

    def link(self, sql) -> None:
        """Relationships need the foreign keys of the SQL schema (supabase_sql.SqlProject)."""
        fks = [{**fk, "table": _key(fk["table"]), "parent": _key(fk["parent"])} for fk in sql.fks]
        pks = {k: [c.column for c in next((i for i in t.indexes if i.primary), None).columns]
               for k, t in sql.tables.items() if any(i.primary for i in t.indexes)}
        for ht in self.tables.values():
            for r, many in ht.raw_rels:
                if not isinstance(r, dict) or not r.get("name"):
                    continue
                using = r.get("using") or {}
                rel = None
                fkc = using.get("foreign_key_constraint_on")
                manual = using.get("manual_configuration")
                if isinstance(fkc, dict) and fkc.get("table"):        # the remote table holds the key
                    remote = _tname(fkc["table"])
                    cols = fkc.get("columns") or [fkc.get("column")]
                    fk = next((f for f in fks if f["table"] == remote and f["parent"] == ht.key and f["columns"] == cols), None)
                    pcols = (fk and fk.get("parent_columns")) or pks.get(ht.key) or ["id"]
                    rel = Rel(r["name"], many, remote, list(zip(pcols, cols)))
                elif fkc:                                               # this table holds the key
                    cols = fkc if isinstance(fkc, list) else [fkc]
                    fk = next((f for f in fks if f["table"] == ht.key and f["columns"] == cols), None)
                    if fk is not None:
                        pcols = fk.get("parent_columns") or pks.get(fk["parent"]) or ["id"]
                        rel = Rel(r["name"], many, fk["parent"], list(zip(cols, pcols)))
                elif isinstance(manual, dict) and manual.get("remote_table"):
                    rel = Rel(r["name"], many, _tname(manual["remote_table"]), list((manual.get("column_mapping") or {}).items()))
                if rel is not None:
                    ht.rels[rel.name] = rel


def _key(name: str) -> str:
    name = name.replace('"', "")
    return (name if "." in name else f"public.{name}").lower()


# ---- GraphQL ---------------------------------------------------------------------------------------------------

TOKEN = re.compile(r'(?P<skip>[\s,﻿]+|#[^\n]*)|(?P<spread>\.\.\.)|(?P<punct>[!$&()\[\]{}:=@|])|'
                   r'(?P<str>"""(?:[^"\\]|\\.|"(?!""))*"""|"(?:[^"\\\n]|\\.)*")|'
                   r'(?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|(?P<name>[_A-Za-z][_0-9A-Za-z]*)')


@dataclass
class Var:
    name: str


@dataclass
class Enum:
    name: str


@dataclass
class Field:
    name: str
    alias: str
    args: dict
    sel: list
    at: int
    directives: list = field(default_factory=list)


@dataclass
class Spread:
    name: str


@dataclass
class Op:
    kind: str                     # query | mutation | subscription
    name: str
    sel: list
    at: int


class Parser:
    def __init__(self, text: str):
        self.toks = []
        i = 0
        while i < len(text):
            m = TOKEN.match(text, i)
            if not m:
                raise Untranslatable(f"GraphQL text not read at {text[i:i + 20]!r}")
            if not m.group("skip"):
                self.toks.append((m.lastgroup, m.group(0), i))
            i = m.end()
        self.i = 0

    def peek(self, k: int = 0):
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else ("eof", "", -1)

    def take(self, text: str | None = None):
        t = self.peek()
        if text is not None and t[1] != text:
            raise Untranslatable(f"GraphQL: expected {text!r}, found {t[1]!r}")
        self.i += 1
        return t

    def document(self) -> tuple[list[Op], dict[str, list]]:
        ops, frags = [], {}
        while self.peek()[0] != "eof":
            t = self.peek()
            if t[1] == "{":
                ops.append(Op("query", "", self.selection_set(), t[2]))
            elif t[1] == "fragment":
                self.take()
                name = self.take()[1]
                self.take("on")
                self.take()
                self.directives()
                frags[name] = self.selection_set()
            elif t[1] in ("query", "mutation", "subscription"):
                self.take()
                name = self.take()[1] if self.peek()[0] == "name" else ""
                if self.peek()[1] == "(":
                    self.skip_balanced("(", ")")
                self.directives()
                ops.append(Op(t[1], name, self.selection_set(), t[2]))
            else:
                raise Untranslatable(f"GraphQL: unexpected {t[1]!r}")
        return ops, frags

    def skip_balanced(self, a: str, b: str) -> None:
        depth = 0
        while self.peek()[0] != "eof":
            t = self.take()[1]
            depth += t == a
            depth -= t == b
            if depth == 0:
                return

    def directives(self) -> list:
        out = []
        while self.peek()[1] == "@":
            self.take()
            out.append(self.take()[1])
            if self.peek()[1] == "(":
                self.arguments()
        return out

    def selection_set(self) -> list:
        self.take("{")
        out = []
        while self.peek()[1] != "}":
            if self.peek()[0] == "eof":
                raise Untranslatable("GraphQL: unclosed selection")
            if self.peek()[0] == "spread":
                self.take()
                if self.peek()[1] == "on":
                    self.take()
                    self.take()
                    self.directives()
                    out.extend(self.selection_set())
                elif self.peek()[0] == "name":
                    out.append(Spread(self.take()[1]))
                    self.directives()
                else:
                    self.directives()
                    out.extend(self.selection_set())
                continue
            name_tok = self.take()
            alias, name = "", name_tok[1]
            if self.peek()[1] == ":":
                self.take()
                alias, name = name, self.take()[1]
            args = self.arguments() if self.peek()[1] == "(" else {}
            dirs = self.directives()
            sel = self.selection_set() if self.peek()[1] == "{" else []
            out.append(Field(name, alias, args, sel, name_tok[2], dirs))
        self.take("}")
        return out

    def arguments(self) -> dict:
        self.take("(")
        out = {}
        while self.peek()[1] != ")":
            k = self.take()[1]
            self.take(":")
            out[k] = self.value()
        self.take(")")
        return out

    def value(self):
        kind, text, _ = self.take()
        if text == "$":
            return Var(self.take()[1])
        if kind == "num":
            return float(text) if re.search(r"[.eE]", text) else int(text)
        if kind == "str":
            return text[3:-3] if text.startswith('"""') else re.sub(r'\\(.)', r"\1", text[1:-1])
        if text == "[":
            items = []
            while self.peek()[1] != "]":
                items.append(self.value())
            self.take("]")
            return items
        if text == "{":
            obj = {}
            while self.peek()[1] != "}":
                k = self.take()[1]
                self.take(":")
                obj[k] = self.value()
            self.take("}")
            return obj
        if text in ("true", "false"):
            return text == "true"
        if text == "null":
            return None
        if kind == "name":
            return Enum(text)
        raise Untranslatable(f"GraphQL: value {text!r}")


# ---- documents in the source -----------------------------------------------------------------------------------

TAGGED = re.compile(r"\b(?:gql|graphql)\s*(?:\(\s*)?`|/\*\s*GraphQL\s*\*/\s*`|`(?=\s*(?:query|mutation|subscription|fragment)\b)")
PY_DOC = re.compile(r"\bgql\(\s*(?:[rf]?)(\"\"\"|''')(.*?)\1", re.S)


def _template_end(text: str, start: int) -> int:
    """Index of the closing backtick of a template literal whose body starts at `start`; -1 when unclosed."""
    i, depth = start, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if depth == 0 and ch == "`":
            return i
        if text.startswith("${", i):
            depth += 1
            i += 2
            continue
        if depth and ch == "}":
            depth -= 1
        i += 1
    return -1


def documents(rel: str, text: str) -> list[tuple[int, str]]:
    """[(offset of the body, body with ${...} blanked)] of every GraphQL document in a file."""
    if rel.endswith(DOC_EXTS):
        return [(0, text)]
    out = []
    if rel.endswith(".py"):
        return [(m.start(2), m.group(2)) for m in PY_DOC.finditer(text)]
    for m in TAGGED.finditer(text):
        start = m.end()
        end = _template_end(text, start)
        if end < 0:
            continue
        body = re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", lambda s: " " * len(s.group(0)), text[start:end])
        if re.match(r"(?:\s*#[^\n]*)*\s*(?:query|mutation|subscription|fragment|\{)", body):     # comment lines first
            out.append((start, body))
    return out


# ---- translation -----------------------------------------------------------------------------------------------

OPS = {"_eq": "=", "_neq": "<>", "_gt": ">", "_lt": "<", "_gte": ">=", "_lte": "<=", "_like": "LIKE", "_nlike": "NOT LIKE",
       "_ilike": "ILIKE", "_nilike": "NOT ILIKE", "_similar": "SIMILAR TO", "_nsimilar": "NOT SIMILAR TO", "_regex": "~",
       "_nregex": "!~", "_iregex": "~*", "_niregex": "!~*", "_contains": "@>", "_contained_in": "<@", "_has_key": "?",
       "_has_keys_any": "?|", "_has_keys_all": "?&"}
COL_OPS = {"_ceq": "=", "_cneq": "<>", "_cgt": ">", "_clt": "<", "_cgte": ">=", "_clte": "<="}
SESSION = re.compile(r"^x-hasura-[\w-]+$", re.I)


class Builder:
    def __init__(self, meta: Metadata, sql, frags: dict[str, list], role_pref: str = "user"):
        self.meta, self.sql, self.frags, self.role_pref = meta, sql, frags, role_pref
        self.notes: list[str] = []
        self.level = 2
        self.n = 0

    def lower(self, level: int, note: str) -> None:
        self.level = min(self.level, level)
        if note not in self.notes:
            self.notes.append(note)

    def alias(self, base: str) -> str:
        self.n += 1
        return f"_{base}_{self.n}"

    # -- values ---------------------------------------------------------------------------------------------------
    def val(self, v) -> str:
        if isinstance(v, Var):
            return f"«${v.name}»"
        if isinstance(v, bool):
            return "true" if v else "false"
        if v is None:
            return "NULL"
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, Enum):
            return "'" + v.name + "'"
        if isinstance(v, str):
            if SESSION.match(v):
                return f"«{v}»"
            return "'" + v.replace("'", "''") + "'"
        if isinstance(v, (list, dict)):
            import json
            if _has_var(v):
                return "«" + json.dumps(v, default=lambda x: getattr(x, "name", str(x)))[:60] + "»"
            return "'" + json.dumps(v).replace("'", "''") + "'"
        raise Untranslatable(f"value {v!r}")

    # -- fields and permissions -----------------------------------------------------------------------------------
    def expand(self, sel: list, depth: int = 0) -> list[Field]:
        out = []
        for s in sel:
            if isinstance(s, Spread):
                body = self.frags.get(s.name)
                if body is None:
                    raise Untranslatable(f"fragment {s.name} not found in the repository")
                if depth > 20:
                    raise Untranslatable("fragments nested too deep")
                out.extend(self.expand(body, depth + 1))
            elif isinstance(s, Field):
                if s.directives and ({"include", "skip"} & set(s.directives)):
                    self.lower(1, "a field under @include / @skip is read as included")
                out.append(s)
        return out

    def perm(self, t: HTable, kind: str) -> tuple[str, dict] | None:
        roles = t.perms.get(kind) or {}
        if self.role_pref in roles:
            return self.role_pref, roles[self.role_pref]
        if len(roles) == 1:
            return next(iter(roles.items()))
        return None

    def perm_filter(self, t: HTable, kind: str, tref: str) -> list[str]:
        p = self.perm(t, kind)
        if p is None:
            return []
        role, body = p
        f = body.get("check" if kind == "insert" else "filter")
        if not f:
            return []
        self.lower(self.level, f"permission filter of role {role} added (as Hasura adds it for that role)")
        return [self.bool_exp(t, f, tref)]

    # -- where ----------------------------------------------------------------------------------------------------
    def bool_exp(self, t: HTable, w, tref: str) -> str:
        if isinstance(w, Var):
            raise _RuntimeWhere()
        if not isinstance(w, dict):
            raise Untranslatable("where is not an object")
        parts = []
        for k, v in w.items():
            if k == "_and":
                items = [self.bool_exp(t, x, tref) for x in (v if isinstance(v, list) else [v])]
                parts.append("(" + " AND ".join(items or ["true"]) + ")")
            elif k == "_or":
                items = [self.bool_exp(t, x, tref) for x in (v if isinstance(v, list) else [v])]
                parts.append("(" + " OR ".join(items or ["false"]) + ")")
            elif k == "_not":
                parts.append(f"(NOT {self.bool_exp(t, v, tref)})")
            elif k == "_exists" and isinstance(v, dict):
                other = self.meta.tables.get(_tname(v.get("_table")))
                if other is None:
                    raise Untranslatable("_exists on a table not tracked")
                a = self.alias("e")
                parts.append(f"EXISTS (SELECT 1 FROM {qi(other.key)} AS {q(a)} WHERE {self.bool_exp(other, v.get('_where') or {}, q(a))})")
            elif k in t.rels:
                rel = t.rels[k]
                other = self.meta.tables.get(rel.remote)
                a = self.alias(rel.name)
                cond = [f"({q(a)}.{q(rc)}) = ({tref}.{q(lc)})" for lc, rc in rel.pairs]
                if other is not None:
                    cond.append(self.bool_exp(other, v, q(a)))
                    cond += self.perm_filter(other, "select", q(a))
                parts.append(f"EXISTS (SELECT 1 FROM {qi(rel.remote)} AS {q(a)} WHERE {' AND '.join(cond)})")
            elif k.endswith("_aggregate") and k[:-10] in t.rels:
                raise Untranslatable("aggregate filter in a where")
            else:
                col = f"{tref}.{q(t.col(k))}"
                if isinstance(v, Var):
                    raise _RuntimeWhere()
                if not isinstance(v, dict):
                    raise Untranslatable(f"where on {k} is not an operator object")
                for op, x in v.items():
                    parts.append(self.compare(col, op, x, tref, t))
        return "(" + " AND ".join(parts) + ")" if parts else "('true')"

    def compare(self, col: str, op: str, x, tref: str, t: HTable) -> str:
        if op == "_is_null":
            if isinstance(x, Var):
                return f"(CASE WHEN «${x.name}» THEN {col} IS NULL ELSE {col} IS NOT NULL END)"
            return f"({col} IS {'NULL' if x else 'NOT NULL'})"
        if op in ("_in", "_nin"):
            neg = op == "_nin"
            if isinstance(x, list):
                if not x:
                    return "('false')" if not neg else "('true')"
                return f"({col} {'NOT ' if neg else ''}IN ({', '.join(self.val(i) for i in x)}))"
            return f"({'NOT ' if neg else ''}{col} = ANY({self.val(x)}))"
        if op in COL_OPS:
            return f"({col} {COL_OPS[op]} {tref}.{q(t.col(str(x)))})"
        if op in OPS:
            return f"({col} {OPS[op]} {self.val(x)})"
        raise Untranslatable(f"operator {op}")

    def where(self, t: HTable, args: dict, tref: str) -> list[str]:
        out = []
        if "where" in args:
            try:
                out.append(self.bool_exp(t, args["where"], tref))
            except _RuntimeWhere:
                self.lower(1, "where passed whole at run time: left out")
        return out

    # -- reads ----------------------------------------------------------------------------------------------------
    def order(self, t: HTable, ob, tref: str) -> list[str]:
        if ob is None:
            return []
        if isinstance(ob, Var):
            self.lower(1, "order_by chosen at run time: left out")
            return []
        out = []
        for item in (ob if isinstance(ob, list) else [ob]):
            if not isinstance(item, dict):
                continue
            for k, d in item.items():
                if isinstance(d, dict) and k in t.rels:
                    rel = t.rels[k]
                    other = self.meta.tables.get(rel.remote)
                    if other is None:
                        continue
                    a = self.alias(rel.name)
                    join = " AND ".join(f"({q(a)}.{q(rc)}) = ({tref}.{q(lc)})" for lc, rc in rel.pairs)
                    for k2, d2 in d.items():
                        out.append(f"(SELECT {q(a)}.{q(other.col(k2))} FROM {qi(rel.remote)} AS {q(a)} WHERE {join} LIMIT 1) {_dir(d2)}")
                    continue
                if isinstance(d, Var):
                    self.lower(1, "order direction chosen at run time")
                    out.append(f"{tref}.{q(t.col(k))} ASC")
                    continue
                out.append(f"{tref}.{q(t.col(k))} {_dir(d)}")
        return out

    def base(self, t: HTable, args: dict, conds: list[str], one: bool = False) -> str:
        tq = qi(t.key)
        wheres = conds + self.where(t, args, tq) + self.perm_filter(t, "select", tq)
        sql = f"SELECT * FROM {tq}" + (" WHERE " + " AND ".join(wheres) if wheres else "")
        if "distinct_on" in args:
            self.lower(1, "distinct_on not written")
        orders = self.order(t, args.get("order_by"), tq)
        if orders:
            sql += " ORDER BY " + ", ".join(orders)
        limit = args.get("limit")
        p = self.perm(t, "select")
        cap = p[1].get("limit") if p else None
        if one:
            sql += " LIMIT 1"
        elif limit is not None or cap:
            lim = self.val(limit) if limit is not None else str(cap)
            if cap and isinstance(limit, int):
                lim = str(min(limit, int(cap)))
            sql += f" LIMIT {lim}"
        if args.get("offset") is not None:
            sql += f" OFFSET {self.val(args['offset'])}"
        return sql

    def read(self, t: HTable, f: Field, conds: list[str], one: bool = False) -> str:
        """SELECT <fields> FROM (<base>) AS "_root_base" <lateral joins>: one row per row of t."""
        a = self.alias(t.gql + "_base")
        cols, joins = self.fields(t, f.sel, q(a))
        return f"SELECT {', '.join(cols) or q(a) + '.*'} FROM ({self.base(t, f.args, conds, one)}) AS {q(a)}" + \
            ("" if not joins else " " + " ".join(joins))

    def fields(self, t: HTable, sel: list, tref: str) -> tuple[list[str], list[str]]:
        cols, joins = [], []
        for f in self.expand(sel):
            out = f.alias or f.name
            if f.name == "__typename":
                continue
            rel = t.rels.get(f.name)
            agg = t.rels.get(f.name[:-10]) if f.name.endswith("_aggregate") else None
            if rel is not None or (agg is not None and agg.many):
                r = rel or agg
                other = self.meta.tables.get(r.remote)
                if other is None:
                    raise Untranslatable(f"relationship {f.name} to a table not tracked")
                join = [f"({tref}.{q(lc)}) = ({qi(other.key)}.{q(rc)})" for lc, rc in r.pairs]
                j = self.alias(f"{t.gql}_{'ar' if r.many else 'or'}_{out}")
                if agg is not None and rel is None:
                    inner = self.aggregate(other, f, join)
                elif r.many:
                    sub = self.read(other, f, join)
                    inner = f"SELECT coalesce(json_agg(row_to_json({q('_s')}.*)), '[]') AS {q(out)} FROM ({sub}) AS {q('_s')}"
                else:
                    sub = self.read(other, f, join, one=True)
                    inner = f"SELECT row_to_json({q('_s')}.*) AS {q(out)} FROM ({sub}) AS {q('_s')}"
                joins.append(f"LEFT OUTER JOIN LATERAL ({inner}) AS {q(j)} ON ('true')")
                cols.append(f"{q(j)}.{q(out)} AS {q(out)}")
                continue
            if f.sel:
                self.lower(1, f"{f.name} is not a relationship (a remote or computed field): left out")
                continue
            col = t.col(f.name)
            cols_known = self.sql.table(t.key)
            if cols_known is not None and col not in cols_known.columns:
                self.lower(1, f"{f.name} is not a column in the migrations (a computed field?): left out")
                continue
            cols.append(f"{tref}.{q(col)} AS {q(out)}")
        return cols, joins

    def aggregate(self, t: HTable, f: Field, conds: list[str]) -> str:
        a = self.alias(t.gql + "_agg")
        exprs = []
        for g in self.expand(f.sel):
            if g.name == "aggregate":
                for h in self.expand(g.sel):
                    if h.name == "count":
                        cols = h.args.get("columns")
                        dist = "DISTINCT " if h.args.get("distinct") is True else ""
                        if isinstance(cols, (Enum, str)):
                            exprs.append(f"count({dist}{q(a)}.{q(t.col(getattr(cols, 'name', cols)))}) AS {q('count')}")
                        else:
                            exprs.append(f"count(*) AS {q(h.alias or 'count')}")
                    elif h.name != "__typename":
                        for c in self.expand(h.sel):
                            if c.name != "__typename":
                                exprs.append(f"{h.name}({q(a)}.{q(t.col(c.name))}) AS {q(h.name + '_' + c.name)}")
            elif g.name == "nodes":
                self.lower(1, "the aggregate's nodes are read in the same request (not written here)")
        if not exprs:
            exprs = ["count(*)"]
        return f"SELECT {', '.join(exprs)} FROM ({self.base(t, f.args, conds)}) AS {q(a)}"

    # -- writes ---------------------------------------------------------------------------------------------------
    def insert(self, t: HTable, f: Field, one: bool) -> str:
        objs = f.args.get("object" if one else "objects")
        rows = objs if isinstance(objs, list) else [objs]
        cols: list[str] = []
        plain = all(isinstance(r, dict) for r in rows) and rows
        if plain:
            for r in rows:
                for k, v in r.items():
                    if k in t.rels or (isinstance(v, dict) and "data" in v):
                        self.lower(1, f"nested insert of {k} not written")
                        continue
                    if t.col(k) not in cols:
                        cols.append(t.col(k))
            inv = {v: k for k, v in t.columns_in.items()}
            values = ["(" + ", ".join(self.val(r.get(inv.get(c, c))) if inv.get(c, c) in r else "DEFAULT" for c in cols) + ")" for r in rows]
        else:
            p = self.perm(t, "insert")
            cols = [t.col(c) for c in (p[1].get("columns") or [])] if p else []
            if not cols or cols == ["*"]:
                known = self.sql.table(t.key)
                cols = list(known.columns) if known is not None else []
            if not cols:
                raise Untranslatable("inserted values only known at run time and the table is not in the migrations")
            self.lower(1, "inserted object passed whole at run time: the columns the permission allows, each a run-time part")
            name = objs.name if isinstance(objs, Var) else "objects"
            values = ["(" + ", ".join(f"«${name}.{c}»" for c in cols) + ")"]
        sql = f"INSERT INTO {qi(t.key)} ({', '.join(q(c) for c in cols)}) VALUES {', '.join(values)}" if cols else \
            f"INSERT INTO {qi(t.key)} DEFAULT VALUES"
        oc = f.args.get("on_conflict")
        if isinstance(oc, dict):
            con = oc.get("constraint")
            con = getattr(con, "name", None) or (con if isinstance(con, str) else None)
            upd = oc.get("update_columns")
            target = f"ON CONSTRAINT {q(con)}" if con else ""
            if isinstance(upd, list) and upd:
                sets = ", ".join(f"{q(t.col(getattr(c, 'name', str(c))))} = EXCLUDED.{q(t.col(getattr(c, 'name', str(c))))}" for c in upd)
                sql += f" ON CONFLICT {target} DO UPDATE SET {sets}"
            elif isinstance(upd, Var):
                self.lower(1, "on_conflict update columns chosen at run time")
                sql += f" ON CONFLICT {target} DO NOTHING"
            else:
                sql += f" ON CONFLICT {target} DO NOTHING"
        elif isinstance(oc, Var):
            self.lower(1, "on_conflict chosen at run time: left out")
        return sql + " RETURNING *"

    def sets(self, t: HTable, f: Field) -> list[str]:
        out = []
        s, inc = f.args.get("_set"), f.args.get("_inc")
        for body, plus in ((s, False), (inc, True)):
            if body is None:
                continue
            if isinstance(body, Var):
                p = self.perm(t, "update")
                cols = [c for c in (p[1].get("columns") or []) if c != "*"] if p else []
                if not cols:
                    raise Untranslatable("updated values only known at run time and no update permission lists the columns")
                self.lower(1, "_set passed whole at run time: every column the permission allows, each a run-time part")
                out += [(c, f"«${body.name}.{c}»") for c in cols]
                continue
            for k, v in body.items():
                c = t.col(k)
                out.append((c, f"{q(c)} + {self.val(v)}" if plus else self.val(v)))
        for k in ("_append", "_prepend", "_delete_key", "_delete_elem", "_delete_at_path"):
            if k in f.args:
                self.lower(1, f"{k} not written")
        if not out:
            raise Untranslatable("update without _set or _inc")
        p = self.perm(t, "update")
        preset = {c: self.val(v) for c, v in ((p[1].get("set") or {}).items() if p else [])}
        if preset:
            self.lower(self.level, f"column presets of role {p[0]} added")
        return [f"{q(c)} = {v}" for c, v in dict(out, **preset).items()]

    def pk_where(self, t: HTable, args: dict) -> list[str]:
        tq = qi(t.key)
        body = args.get("pk_columns") if "pk_columns" in args else args
        if isinstance(body, Var):
            pk = self.sql.pks().get(t.key.split(".")[-1]) or ["id"]
            return [f"({tq}.{q(c)} = «${body.name}.{c}»)" for c in pk]
        return [f"({tq}.{q(t.col(k))} = {self.val(v)})" for k, v in body.items() if k not in ("_set", "_inc", "pk_columns")]

    # -- one root field ---------------------------------------------------------------------------------------------
    def root(self, t: HTable, kind: str, f: Field) -> list[tuple[str, str]]:
        tq = qi(t.key)
        if kind == "select":
            return [("select", self.read(t, f, []))]
        if kind == "select_by_pk":
            return [("select", self.read(t, f, self.pk_where(t, f.args), one=True))]
        if kind == "select_aggregate":
            out = [("select", self.aggregate(t, f, []))]
            nodes = next((g for g in self.expand(f.sel) if g.name == "nodes"), None)
            if nodes is not None:
                out.append(("select", self.read(t, Field(f.name, "", f.args, nodes.sel, f.at), [])))
            return out
        if kind in ("insert", "insert_one"):
            return [("insert", self.insert(t, f, kind == "insert_one"))]
        if kind in ("update", "update_by_pk"):
            conds = self.pk_where(t, f.args) if kind == "update_by_pk" else self.where(t, f.args, tq)
            conds += self.perm_filter(t, "update", tq)
            return [("update", f"UPDATE {tq} SET {', '.join(self.sets(t, f))}" + (" WHERE " + " AND ".join(conds) if conds else "") + " RETURNING *")]
        if kind in ("delete", "delete_by_pk"):
            conds = self.pk_where(t, f.args) if kind == "delete_by_pk" else self.where(t, f.args, tq)
            conds += self.perm_filter(t, "delete", tq)
            return [("delete", f"DELETE FROM {tq}" + (" WHERE " + " AND ".join(conds) if conds else "") + " RETURNING *")]
        raise Untranslatable(f"{kind} not written")


class _RuntimeWhere(Exception):
    pass


def _dir(d) -> str:
    name = getattr(d, "name", str(d)).lower()
    out = "DESC" if name.startswith("desc") else "ASC"
    if name.endswith("nulls_first"):
        out += " NULLS FIRST"
    elif name.endswith("nulls_last"):
        out += " NULLS LAST"
    return out


def _has_var(v) -> bool:
    if isinstance(v, Var):
        return True
    if isinstance(v, list):
        return any(_has_var(x) for x in v)
    if isinstance(v, dict):
        return any(_has_var(x) for x in v.values())
    return False


# ---- driver ----------------------------------------------------------------------------------------------------

LAST_SUMMARY: dict = {}


def extract(root, files: list[str], read_text) -> list[RawSite]:
    """Sites for every Hasura root field in the repository's GraphQL operations; [] without Hasura metadata."""
    from . import orm_ts, supabase_sql
    LAST_SUMMARY.clear()
    root = str(root)
    meta = Metadata(root)
    if not meta.tables:
        return []
    sql = supabase_sql.load(root)
    meta.link(sql)
    stats = orm_ts.Stats()
    docs = []
    frags: dict[str, list] = {}
    for rel in files:
        if not rel.endswith(CODE_EXTS + DOC_EXTS) or any(p in SKIP_DIRS for p in rel.split("/")):
            continue
        text = read_text(os.path.join(root, rel))
        if not text or ("query" not in text and "mutation" not in text and "fragment" not in text):
            continue
        for start, body in documents(rel, text):
            try:
                ops, fr = Parser(body).document()
            except Untranslatable:
                continue
            frags.update(fr)
            if ops:
                docs.append((rel, text, start, ops))
    out: list[RawSite] = []
    for rel, text, start, ops in docs:
        test = is_test_path(rel)
        lang = "graphql" if rel.endswith(DOC_EXTS) else "typescript"
        for op in ops:
            for f in op.sel:
                if not isinstance(f, Field) or f.name.startswith("__"):
                    continue
                line = text.count("\n", 0, start + f.at) + 1
                hit = meta.roots.get(f.name)
                if hit is None:
                    stats.see(NAME, test)
                    stats.miss(NAME, test, "not a table root field (an action, a remote schema or a function)", rel, line)
                    continue
                t, kind = hit
                stats.see(NAME, test)
                b = Builder(meta, sql, frags)
                if op.kind == "subscription":
                    b.lower(b.level, "a subscription: Hasura runs the query again for every change it polls")
                try:
                    made = b.root(t, kind, f)
                except (Untranslatable, RecursionError) as e:
                    stats.miss(NAME, test, str(e)[:120], rel, line)
                    continue
                stats.ok(NAME, test, len(made))
                notes = ["Hasura wraps the read in json_agg / row_to_json (not written)"] + b.notes if kind.startswith("select") else b.notes
                conf = {2: "high", 1: "medium", 0: "low"}[b.level]
                for operation, stmt in made:
                    orm = {"library": NAME, "model_or_table": t.key, "operation": operation, "confidence": conf,
                           "mechanism": "graphql", "notes": "; ".join(dict.fromkeys(notes))}
                    out.append(RawSite(file=rel, line=line, end_line=line, language=lang, kind="call",
                                       sink=f"graphql.{op.kind}.{f.name}"[:80], symbol=op.name, sql=stmt, resolution="orm",
                                       expr=f"{op.kind} {op.name} {{ {f.alias + ': ' if f.alias else ''}{f.name} }}"[:200],
                                       engine_hint="postgres", is_test=test, known_sink=True, orm=orm))
    LAST_SUMMARY.update({"orm": stats.summary()})
    return out
