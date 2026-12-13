"""Go types and ORM models, as far as the source says them: enough to tell which library a value belongs to
(`*xorm.Session`, `*gorm.DB`, `sq.SelectBuilder`) and which table a struct is stored in.

Nothing here runs the Go type checker. A type is the text of its declaration plus the file it was written in
(so `issues.Issue` can be looked up through that file's imports); whatever cannot be followed is None, never a
guess.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import NamedTuple

from tree_sitter import Node

from .go import FUNC_DECL, GoFile, _strip_parens, _txt, callee_name, call_args, param_type, recv_type

# How many steps one type or value is followed through (variables, fields, helpers). A setting:
# `[discover] orm_depth`.
DEFAULT_DEPTH = 14
DEPTH = DEFAULT_DEPTH

# import path prefix -> library
LIB_IMPORTS = {
    "xorm.io/xorm": "xorm", "github.com/go-xorm/xorm": "xorm", "xorm.io/builder": "xbuilder",
    "github.com/go-xorm/builder": "xbuilder",
    "gorm.io/gorm": "gorm", "github.com/jinzhu/gorm": "gorm",
    "github.com/Masterminds/squirrel": "squirrel", "github.com/lann/squirrel": "squirrel",
    "github.com/mattermost/squirrel": "squirrel",
    "github.com/huandu/go-sqlbuilder": "sqlbuilder",
    "github.com/doug-martin/goqu": "goqu",
    "github.com/uptrace/bun": "bun",
    "entgo.io/ent": "ent",
    "github.com/gobuffalo/pop": "pop",
}
# type name -> what a value of it is, per library
LIB_TYPES = {
    "xorm": {"Session": "session", "Engine": "session", "Interface": "session", "EngineInterface": "session",
             "EngineGroup": "session"},
    "xbuilder": {"Cond": "cond", "Builder": "builder", "Eq": "cond", "Neq": "cond"},
    "gorm": {"DB": "session", "Association": "assoc"},
    "squirrel": {"StatementBuilderType": "stmt", "SelectBuilder": "select", "InsertBuilder": "insert",
                 "UpdateBuilder": "update", "DeleteBuilder": "delete", "Sqlizer": "cond", "And": "cond", "Or": "cond",
                 "Eq": "cond", "CaseBuilder": "cond"},
    "sqlbuilder": {"SelectBuilder": "select", "InsertBuilder": "insert", "UpdateBuilder": "update",
                   "DeleteBuilder": "delete", "WhereClause": "cond", "Builder": "builder", "UnionBuilder": "select",
                   "CTEBuilder": "cte", "CTEQueryBuilder": "cte"},
    "goqu": {"SelectDataset": "select", "InsertDataset": "insert", "UpdateDataset": "update", "DeleteDataset": "delete",
             "Database": "session", "TxDatabase": "session", "DialectWrapper": "session"},
    "bun": {"DB": "session", "IDB": "session", "Tx": "session", "Conn": "session", "SelectQuery": "select",
            "InsertQuery": "insert", "UpdateQuery": "update", "DeleteQuery": "delete", "RawQuery": "raw"},
    "ent": {"Client": "session", "Tx": "session"},
    "pop": {"Connection": "session", "Query": "select"},
}
# A repository's own package shaped like bun (uptrace's `pkg/clickhouse/ch`, go-clickhouse's `ch`): a `DB` type with
# NewSelect() and a `SelectQuery` type. Its values are read as bun's, with these kinds.
BUN_SHAPED_TYPES = dict(LIB_TYPES["bun"])


# Method names that run a statement: their result is rows or an error, not the builder. Filled in by orm_go.
NOT_CHAINING: set[str] = set()


class TypeRef(NamedTuple):
    text: str          # as written: `*issues.Issue`, `[]*T`, `map[string]X`
    gf: GoFile         # the file it was written in: its imports and its package resolve the names


def import_lib(path: str) -> str:
    for prefix, lib in LIB_IMPORTS.items():
        if path == prefix or path.startswith(prefix + "/"):
            # sub-packages are not the library's own API (gorm.io/gorm/clause, bun/dialect/...)
            rest = path[len(prefix):]
            if rest and not re.fullmatch(r"/v\d+", rest):
                return ""
            return lib
    return ""


def base_type(text: str) -> tuple[str, bool]:
    """(`issues.Issue`, is a slice or array) for `[]*issues.Issue`."""
    text = text.strip()
    many = False
    while True:
        if text.startswith("*") or text.startswith("&"):
            text = text[1:].strip()
        elif text.startswith("..."):
            text, many = text[3:].strip(), True
        elif text.startswith("["):
            close = text.find("]")
            if close < 0:
                break
            text, many = text[close + 1:].strip(), True
        else:
            break
    return text, many


def elem_type(text: str) -> str:
    """The element type of a slice, array, or map (its values); "" when it is none of these."""
    text = text.strip().lstrip("*")
    if text.startswith("map["):
        depth = 0
        for i, c in enumerate(text[3:], 3):
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    return text[i + 1:].strip()
        return ""
    if text.startswith("..."):
        return text[3:].strip()
    if text.startswith("["):
        close = text.find("]")
        return text[close + 1:].strip() if close >= 0 else ""
    return ""


def type_args(text: str) -> list[str]:
    """`[issues.Issue, int]` -> the arguments, split at top-level commas."""
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    out, depth, cur = [], 0, []
    for c in text:
        if c in "[({":
            depth += 1
        elif c in "])}":
            depth -= 1
        if c == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def call_type_args(call: Node) -> list[str]:
    """Explicit type arguments of a call: `db.Find[issues.Issue](...)`, `db.GetByID[User](...)`."""
    targs = call.child_by_field_name("type_arguments")
    if targs is not None:
        return type_args(_txt(targs))
    fn = call.child_by_field_name("function")
    if fn is not None and fn.type == "index_expression":
        index = fn.child_by_field_name("index")
        return [_txt(index)] if index is not None else []
    return []


# ---------------------------------------------------------------------------------------- naming

def gonic_name(name: str) -> str:
    """xorm's GonicMapper and GORM's default naming: `RepoID` -> repo_id, `HTTPServer` -> http_server."""
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", s)
    return s.lower()


_GORM_INITIALISMS = ["API", "ASCII", "CPU", "CSS", "DNS", "EOF", "GUID", "HTML", "HTTP", "HTTPS", "ID", "IP", "JSON", "LHS", "QPS", "RAM",
                     "RHS", "RPC", "SLA", "SMTP", "SSH", "TLS", "TTL", "UID", "UI", "UUID", "URI", "URL", "UTF8", "VM", "XML", "XSRF", "XSS"]


def gorm_name(name: str) -> str:
    """GORM's NamingStrategy.toDBName, as written in gorm/schema/naming.go: common initialisms count as one word
    (`UserID` -> user_id, `IPv6` -> ipv6, `DNSLabel` -> dns_label)."""
    if not name:
        return ""
    out, i = [], 0
    while i < len(name):
        for ini in _GORM_INITIALISMS:
            if name.startswith(ini, i):
                out.append(ini[0] + ini[1:].lower())
                i += len(ini)
                break
        else:
            out.append(name[i])
            i += 1
    value = "".join(out)
    upper = lambda c: "A" <= c <= "Z"      # noqa: E731
    buf: list[str] = []
    last, cur = False, upper(value[0])
    for i, v in enumerate(value[:-1]):
        nxt, next_number = upper(value[i + 1]), value[i + 1].isdigit()
        if cur:
            if last and (nxt or next_number):
                buf.append(v.lower())
            else:
                if i > 0 and value[i - 1] != "_" and value[i + 1] != "_":
                    buf.append("_")
                buf.append(v.lower())
        else:
            buf.append(v)
        last, cur = cur, nxt
    if cur:
        if not last and len(value) > 1:
            buf.append("_")
        buf.append(value[-1].lower())
    else:
        buf.append(value[-1])
    return "".join(buf)


def snake_name(name: str) -> str:
    """xorm's default SnakeMapper: every capital starts a word (`RepoID` -> repo_i_d)."""
    return re.sub(r"(?<!^)([A-Z])", r"_\1", name).lower()


_UNCOUNTABLE = {"equipment", "information", "rice", "money", "species", "series", "fish", "sheep", "jeans", "police"}
_IRREGULAR = {"person": "people", "man": "men", "child": "children", "sex": "sexes", "move": "moves", "mombie": "mombies",
              "criterion": "criteria"}
_PLURAL = [(r"(quiz)$", r"\1zes"), (r"^(oxen)$", r"\1"), (r"^(ox)$", r"\1en"), (r"(matr|vert|ind)(?:ix|ex)$", r"\1ices"),
           (r"(x|ch|ss|sh)$", r"\1es"), (r"([^aeiouy]|qu)y$", r"\1ies"), (r"(hive)$", r"\1s"),
           (r"(?:([^f])fe|([lr])f)$", r"\1\2ves"), (r"sis$", "ses"), (r"([ti])a$", r"\1a"), (r"([ti])um$", r"\1a"),
           (r"(buffal|tomat)o$", r"\1oes"), (r"(bu)s$", r"\1ses"), (r"(alias|status|campus)$", r"\1es"),
           (r"(octop|vir)i$", r"\1i"), (r"(octop|vir)us$", r"\1i"), (r"(ax|test)is$", r"\1es"), (r"s$", "s"), (r"$", "s")]


def plural(word: str) -> str:
    """GORM's table naming (jinzhu/inflection), for the last word of a snake-case name."""
    head, _, last = word.rpartition("_")
    lead = head + "_" if head else ""
    if last in _UNCOUNTABLE:
        return word
    if last in _IRREGULAR:
        return lead + _IRREGULAR[last]
    for pat, rep in _PLURAL:
        if re.search(pat, last):
            return lead + re.sub(pat, rep, last)
    return word


# Words a statement cannot use bare as a table or column name. The ORMs quote every identifier; the SQL written
# here quotes only these, so it stays readable and still parses.
RESERVED = frozenset("""all analyse analyze and any array as asc asymmetric both case cast check collate column constraint create
current_date current_time current_timestamp current_user default deferrable desc distinct do else end except false fetch for foreign
from grant group having in index initially intersect into key lateral leading limit localtime localtimestamp not null offset on only
or order placing primary references returning select session_user some symmetric table then to trailing true union unique user using
variadic when where window with values set update delete insert join left right inner outer full cross natural is like between exists
""".split())


def ident(name: str) -> str:
    """A model's table or column name as it can be written in a statement."""
    return f'"{name}"' if name.lower() in RESERVED and re.fullmatch(r"\w+", name) else name


# ---------------------------------------------------------------------------------------- models

@dataclass
class Col:
    name: str
    field: str
    type: str = ""
    pk: bool = False
    autoincr: bool = False
    role: str = ""            # created | updated | deleted | version
    under: str = ""           # the underlying type of a named type the repository declares (`type Kind int` -> int)


@dataclass
class Rel:
    field: str
    kind: str                 # has_many | has_one | belongs_to | many2many
    target: TypeRef
    foreign_key: str = ""     # field name, when the tag says it
    references: str = ""
    join_table: str = ""


@dataclass
class Model:
    name: str
    dir: str
    lib: str
    table: str
    table_basis: str          # TableName | convention
    cols: list[Col] = field(default_factory=list)
    indexes: list[dict] = field(default_factory=list)
    relations: dict[str, Rel] = field(default_factory=dict)
    defined_at: str = ""
    alias: str = ""           # bun: the table alias its statements use (`table:users,alias:u`, else the struct's name)
    tagged: bool = False      # some field carries the library's tag
    used: bool = False        # a statement was written for it

    def col(self, field_name: str) -> Col | None:
        for c in self.cols:
            if c.field == field_name:
                return c
        return None

    @property
    def pk(self) -> list[str]:
        return [c.name for c in self.cols if c.pk]

    def role(self, role: str) -> str:
        return next((c.name for c in self.cols if c.role == role), "")


_TAG = re.compile(r'(\w+):"((?:[^"\\]|\\.)*)"')
_XORM_INDEX = re.compile(r"^(index|unique)(?:\(([^)]*)\))?$", re.I)
# xorm tag words that are not a column name: options, and SQL types (xorm's schemas.SqlTypes). Any other bare word
# in an `xorm:"..."` tag names the column (a field `Title` tagged `xorm:"name"` is stored in column `name`).
_XORM_WORDS = frozenset("""pk autoincr null notnull not unique index extends created updated deleted version default comment utc local
json bson noautotime collate""".split())
_XORM_TYPES = frozenset("""bit unsignedbit tinyint unsignedtinyint smallint unsignedsmallint mediumint unsignedmediumint int unsignedint
integer bigint unsignedbigint enum set char varchar nchar nvarchar tinytext text ntext clob mediumtext longtext uuid uniqueidentifier
sysname date datetime smalldatetime time timestamp timestampz year decimal numeric money smallmoney real float double binary varbinary
tinyblob blob mediumblob longblob bytea bool boolean serial bigserial json jsonb xml array unsigned""".split())
_GO_SCALARS = {"string", "bool", "int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64",
               "float32", "float64", "byte", "rune", "any", "interface{}", "error"}


_GO_COLUMN = {"string": "text", "bool": "boolean", "int": "bigint", "int64": "bigint", "uint": "bigint", "uint64": "bigint",
              "int32": "integer", "uint32": "bigint", "int16": "smallint", "uint16": "integer", "int8": "smallint", "uint8": "smallint",
              "byte": "smallint", "rune": "integer", "float64": "double precision", "float32": "real", "[]byte": "blob",
              "time.Time": "datetime", "gorm.DeletedAt": "datetime", "json.RawMessage": "json", "datatypes.JSON": "json",
              "uuid.UUID": "uuid", "decimal.Decimal": "numeric", "time.Duration": "bigint"}
_GO_NULL = {"NullString": "string", "NullInt64": "int64", "NullInt32": "int32", "NullInt16": "int16", "NullByte": "uint8",
            "NullBool": "bool", "NullFloat64": "float64", "NullTime": "time.Time"}


def go_column_type(text: str) -> tuple[str, bool]:
    """(an SQL type both sandboxes build, known) for a Go field type: pointers and `sql.Null*` by what they hold, a named
    type by its underlying type (resolved by the caller); an SQL type from a tag is kept; anything else is text."""
    t = (text or "").strip()
    if not t:
        return "", True
    if not re.fullmatch(r"[\w.*\[\]]+", t) or (t.islower() and t not in _GO_COLUMN and not re.search(r"[.*\[]", t)):
        return t, True                         # an SQL type already (`type:varchar(64)`, `text`)
    if t.startswith("[]") and t != "[]byte":
        return "text", False
    t = t.lstrip("*")
    m = re.fullmatch(r"(?:sql|null)\.(Null\w+)", t) or re.fullmatch(r"sql\.Null\[(.+)\]", t)
    if m:
        t = _GO_NULL.get(m.group(1), m.group(1)) if m.group(1).startswith("Null") else m.group(1).lstrip("*")
    if t in _GO_COLUMN:
        return _GO_COLUMN[t], True
    if t.endswith(".Time") or t.endswith("Time") and "." in t:
        return "datetime", True
    return "text", False


def _gorm_index_spec(value: str) -> dict[str, str]:
    """`idx_name,priority:2,where:a LIKE '%,%'` -> {"": name, "priority": "2", "where": ...}: commas inside quotes kept."""
    parts, cur, quote = [], "", ""
    for ch in value:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == ",":
            parts.append(cur)
            cur = ""
            continue
        cur += ch
    parts.append(cur)
    out = {"": parts[0].strip()} if ":" not in parts[0] else {}
    for p in parts[(1 if "" in out else 0):]:
        k, sep, v = p.partition(":")
        if k.strip():
            out[k.strip().lower()] = v.strip().replace('\\"', '"') if sep else ""
    return out


def struct_tags(tag_node: Node | None) -> dict[str, str]:
    if tag_node is None:
        return {}
    text = _txt(tag_node)
    if text.startswith('"'):          # an interpreted string: the quotes inside are escaped
        text = text[1:-1].replace('\\"', '"')
    return {m.group(1): m.group(2) for m in _TAG.finditer(text.strip("`"))}


class Types:
    """Declarations of every package of one run, and what can be read off them."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.decls: dict[str, dict[str, tuple[GoFile, Node]]] = defaultdict(dict)
        self.methods: dict[str, dict[tuple[str, str], tuple[GoFile, Node]]] = defaultdict(dict)
        self.funcs: dict[str, dict[str, tuple[GoFile, Node]]] = defaultdict(dict)
        self.libs: set[str] = set()
        self.local: dict[tuple[str, str], list[Node]] = {}
        self.xorm_gonic = False
        self.gorm_naming: tuple[str, bool] | tuple = ()      # (TablePrefix, SingularTable) of gorm's NamingStrategy, when set
        self._lib_cache: dict[tuple[str, str], tuple[str, str] | None] = {}
        self._model_cache: dict[tuple[str, str, str], Model | None] = {}
        self._type_cache: dict[tuple[str, int, int], TypeRef | None] = {}
        self._busy: set = set()
        self._bun_shaped: dict[str, bool] = {}
        files = sorted(ctx.files.values(), key=lambda f: (f.test, f.rel))      # application code declares first
        for gf in files:
            for path in gf.imports.values():
                lib = import_lib(path)
                if lib:
                    self.libs.add(lib)
            if b"GonicMapper" in gf.src:
                self.xorm_gonic = True
            if not gf.test and not self.gorm_naming and b"NamingStrategy{" in gf.src:
                # gorm's `schema.NamingStrategy{TablePrefix: "t_", SingularTable: true}`: the first one in application code
                cfg = re.search(rb"NamingStrategy\{([^}]*)\}", gf.src)
                pre = re.search(rb"TablePrefix:\s*\"([\w.]*)\"", cfg.group(1)) if cfg else None
                self.gorm_naming = (pre.group(1).decode() if pre else "",
                                    bool(cfg and re.search(rb"SingularTable:\s*true", cfg.group(1))))
            for n in gf.root.named_children:
                if n.type == "type_declaration":
                    for spec in n.named_children:
                        nm = spec.child_by_field_name("name")
                        if spec.type in ("type_spec", "type_alias") and nm is not None:
                            self.decls[gf.dir].setdefault(_txt(nm), (gf, spec))
                elif n.type == "function_declaration":
                    nm = n.child_by_field_name("name")
                    if nm is not None:
                        self.funcs[gf.dir].setdefault(_txt(nm), (gf, n))
                    self._local_types(gf, n)
                elif n.type == "method_declaration":
                    nm = n.child_by_field_name("name")
                    if nm is not None:
                        self.methods[gf.dir].setdefault((recv_type(n), _txt(nm)), (gf, n))
                    self._local_types(gf, n)          # a type declared inside a method body is a model too
        if any(self.bun_shaped(d) for d in list(self.methods)):
            self.libs.add("bun")

    def _local_types(self, gf: GoFile, func: Node) -> None:
        if b"type " not in gf.src[func.start_byte: func.end_byte]:
            return
        stack = [func]
        while stack:
            n = stack.pop()
            if n.type == "type_declaration":
                for spec in n.named_children:
                    nm = spec.child_by_field_name("name")
                    if spec.type in ("type_spec", "type_alias") and nm is not None:
                        self.local.setdefault((gf.rel, _txt(nm)), []).append(spec)
                continue
            stack.extend(n.children)

    def _local_key(self, gf: GoFile, name: str) -> str | None:
        """A type one function of this file declares, when the file declares that name once."""
        specs = self.local.get((gf.rel, name))
        if not specs or len(specs) != 1:
            return None
        key = f"{name}@{gf.rel}"
        self.decls[gf.dir].setdefault(key, (gf, specs[0]))
        return key

    # ---- names -------------------------------------------------------------------------
    def named(self, ref: TypeRef | None) -> tuple[str, str] | None:
        """(package directory, type name) of a type declared in this repository."""
        if ref is None:
            return None
        base = base_type(ref.text)[0].split("[")[0].strip()
        if "@" in base and base in self.decls.get(ref.gf.dir, {}):
            return (ref.gf.dir, base)
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?", base):
            return None
        if "." in base:
            alias, name = base.split(".", 1)
            path = ref.gf.imports.get(alias)
            target = self.ctx.import_dir(ref.gf.dir, path) if path else None
            return (target, name) if target is not None else None
        if base in self.decls.get(ref.gf.dir, {}):
            return (ref.gf.dir, base)
        local = self._local_key(ref.gf, base) if "@" not in base else None
        return (ref.gf.dir, local) if local else None

    def external(self, ref: TypeRef | None) -> tuple[str, str] | None:
        """(import path, type name) of a type that another module declares."""
        if ref is None:
            return None
        base = base_type(ref.text)[0].split("[")[0].strip()
        if "." not in base:
            return None
        alias, name = base.split(".", 1)
        path = ref.gf.imports.get(alias)
        return (path, name) if path else None

    def decl(self, ref: TypeRef | None) -> tuple[GoFile, Node] | None:
        key = self.named(ref)
        return self.decls.get(key[0], {}).get(key[1]) if key else None

    def struct_node(self, ref: TypeRef | None) -> tuple[GoFile, Node] | None:
        hit = self.decl(ref)
        if hit is None:
            return None
        typ = hit[1].child_by_field_name("type")
        return (hit[0], typ) if typ is not None and typ.type == "struct_type" else None

    def fields(self, ref: TypeRef | None) -> list[tuple[str, str, dict, GoFile, Node]]:
        """(field name or "" when embedded, type text, tags, file, node) of a struct declared here."""
        hit = self.struct_node(ref)
        if hit is None:
            return []
        gf, typ = hit
        out = []
        for lst in typ.named_children:
            for fd in lst.named_children:
                if fd.type != "field_declaration":
                    continue
                ftyp = fd.child_by_field_name("type")
                if ftyp is None:
                    continue
                tags = struct_tags(fd.child_by_field_name("tag"))
                names = [_txt(c) for c in fd.children_by_field_name("name")]
                for name in names or [""]:
                    out.append((name, _txt(ftyp), tags, gf, fd))
        return out

    def elem(self, ref: TypeRef | None, depth: int = 0) -> TypeRef | None:
        """Element type of a slice, array or map value, through a named type (`type IssueList []*Issue`)."""
        if ref is None or depth > 4:
            return None
        el = elem_type(ref.text)
        if el:
            return TypeRef(el, ref.gf)
        hit = self.decl(ref)
        if hit is None:
            return None
        typ = hit[1].child_by_field_name("type")
        if typ is None or typ.type in ("struct_type", "interface_type"):
            return None
        return self.elem(TypeRef(_txt(typ), hit[0]), depth + 1)

    def field_type(self, ref: TypeRef | None, name: str, depth: int = 0) -> TypeRef | None:
        """Type of `x.name`, through embedded structs."""
        if ref is None or depth > 4:
            return None
        if ref.text.lstrip("*").lstrip().startswith("struct"):      # `var in struct { Article *Article }`
            m = re.search(rf"(?:[{{;\n]|^)\s*{re.escape(name)}\s+([^\s`;}}]+)", ref.text.lstrip("*").lstrip()[6:])
            return TypeRef(m.group(1), ref.gf) if m else None
        embedded = []
        for fname, ftype, _tags, gf, _fd in self.fields(ref):
            if fname == name:
                return TypeRef(ftype, gf)
            if not fname:
                if base_type(ftype)[0].split(".")[-1] == name:
                    return TypeRef(ftype, gf)
                embedded.append(TypeRef(ftype, gf))
        for e in embedded:
            hit = self.field_type(e, name, depth + 1)
            if hit is not None:
                return hit
        return None

    def method(self, ref: TypeRef | None, name: str, depth: int = 0) -> tuple[GoFile, Node] | None:
        """The method `name` of a type declared here: its own, an embedded struct's, or an interface's."""
        key = self.named(ref)
        if key is None or depth > 4:
            return None
        hit = self.methods.get(key[0], {}).get((key[1], name))
        if hit is not None:
            return hit
        declared = self.decls.get(key[0], {}).get(key[1])
        if declared is None:
            return None
        gf, spec = declared
        typ = spec.child_by_field_name("type")
        if typ is None:
            return None
        if typ.type == "struct_type":
            for fname, ftype, _tags, fgf, _fd in self.fields(ref):
                if not fname:
                    hit = self.method(TypeRef(ftype, fgf), name, depth + 1)
                    if hit is not None:
                        return hit
        elif typ.type == "interface_type":
            for el in typ.named_children:
                if el.type in ("method_elem", "method_spec"):
                    nm = el.child_by_field_name("name")
                    if nm is not None and _txt(nm) == name:
                        return gf, el
                elif el.type in ("type_elem", "constraint_elem", "type_identifier", "qualified_type"):
                    hit = self.method(TypeRef(_txt(el), gf), name, depth + 1)
                    if hit is not None:
                        return hit
        elif typ.type in ("type_identifier", "qualified_type", "pointer_type", "generic_type"):
            return self.method(TypeRef(_txt(typ), gf), name, depth + 1)
        return None

    @staticmethod
    def result_type(gf: GoFile, func: Node, index: int = 0) -> TypeRef | None:
        result = func.child_by_field_name("result")
        if result is None:
            return None
        if result.type != "parameter_list":
            return TypeRef(_txt(result), gf) if index <= 0 else None
        types: list[str] = []
        for p in result.named_children:
            typ = p.child_by_field_name("type")
            if typ is None:
                continue
            types.extend([_txt(typ)] * max(1, len(p.children_by_field_name("name"))))
        index = max(index, 0)
        return TypeRef(types[index], gf) if index < len(types) else None

    @staticmethod
    def type_params(func: Node) -> list[str]:
        tp = func.child_by_field_name("type_parameters")
        out: list[str] = []
        for p in (tp.named_children if tp is not None else ()):
            out.extend(_txt(c) for c in p.children_by_field_name("name"))
        return out

    # ---- libraries ---------------------------------------------------------------------
    def lib_of(self, ref: TypeRef | None, depth: int = 0) -> tuple[str, str] | None:
        """(library, kind of value) when the type is a library's builder or session, or a local type that
        wraps one (an interface whose methods return `*xorm.Session`, a struct that embeds `*gorm.DB`)."""
        if ref is None or depth > 4:
            return None
        ext = self.external(ref)
        if ext is not None:
            lib = import_lib(ext[0])
            if lib:
                kind = LIB_TYPES.get(lib, {}).get(ext[1].split("[")[0])
                return (lib, kind) if kind else None
        key = self.named(ref)
        if key is None:
            return None
        if key[1] in BUN_SHAPED_TYPES and self.bun_shaped(key[0]):
            return ("bun", BUN_SHAPED_TYPES[key[1]])
        if key in self._lib_cache:
            return self._lib_cache[key]
        self._lib_cache[key] = None
        declared = self.decls.get(key[0], {}).get(key[1])
        found = None
        if declared is not None:
            gf, spec = declared
            typ = spec.child_by_field_name("type")
            if typ is not None and typ.type == "interface_type":
                votes: dict[tuple[str, str], int] = defaultdict(int)
                for el in typ.named_children:
                    if el.type in ("method_elem", "method_spec"):
                        got = self.result_type(gf, el)
                        hit = self.lib_of(got, depth + 1) if got is not None else None
                    else:
                        hit = self.lib_of(TypeRef(_txt(el), gf), depth + 1)
                    if hit is not None and hit[1] in ("session", "stmt"):
                        votes[hit] += 1
                if votes:
                    found = max(votes, key=votes.get)
            elif typ is not None and typ.type == "struct_type":
                for fname, ftype, _tags, fgf, _fd in self.fields(ref):
                    if not fname:
                        hit = self.lib_of(TypeRef(ftype, fgf), depth + 1)
                        if hit is not None and hit[1] in ("session", "stmt"):
                            found = hit
                            break
            elif typ is not None:
                found = self.lib_of(TypeRef(_txt(typ), gf), depth + 1)
        self._lib_cache[key] = found
        return found

    def bun_shaped(self, dir_: str) -> bool:
        """A package of this repository that declares bun's API itself: `DB.NewSelect()` and a `SelectQuery`."""
        hit = self._bun_shaped.get(dir_)
        if hit is None:
            ms = self.methods.get(dir_, {})
            hit = self._bun_shaped[dir_] = ("DB", "NewSelect") in ms and "SelectQuery" in self.decls.get(dir_, {})
        return hit

    # ---- expression types --------------------------------------------------------------
    def type_of(self, gf: GoFile, node: Node | None, at: Node | None = None, depth: int = 0) -> TypeRef | None:
        node = _strip_parens(node)
        if node is None or depth > DEPTH:
            return None
        key = (gf.rel, node.id, at.id if at is not None else 0)
        if key in self._type_cache:
            return self._type_cache[key]
        if key in self._busy:
            return None
        self._busy.add(key)
        try:
            out = self._type_of(gf, node, at if at is not None else node, depth)
        finally:
            self._busy.discard(key)
        self._type_cache[key] = out
        return out

    def _type_of(self, gf: GoFile, node: Node, at: Node, depth: int) -> TypeRef | None:  # noqa: C901
        t = node.type
        if t == "unary_expression":
            inner = self.type_of(gf, node.child_by_field_name("operand"), at, depth + 1)
            if inner is None:
                return None
            op = _txt(node.children[0]) if node.children else ""
            if op == "&":
                return TypeRef("*" + inner.text, inner.gf)
            if op == "*":
                return TypeRef(inner.text.lstrip("*"), inner.gf)
            return inner
        if t == "composite_literal":
            typ = node.child_by_field_name("type")
            return TypeRef(_txt(typ), gf) if typ is not None else None
        if t == "type_assertion_expression" or t == "type_conversion_expression":
            typ = node.child_by_field_name("type")
            return TypeRef(_txt(typ), gf) if typ is not None else None
        if t == "index_expression":
            return self.elem(self.type_of(gf, node.child_by_field_name("operand"), at, depth + 1))
        if t == "slice_expression":
            return self.type_of(gf, node.child_by_field_name("operand"), at, depth + 1)
        if t == "identifier":
            return self._ident_type(gf, node, at, depth)
        if t == "selector_expression":
            operand, fld = node.child_by_field_name("operand"), node.child_by_field_name("field")
            if operand is None or fld is None:
                return None
            if operand.type == "identifier" and _txt(operand) in gf.imports and gf._local(_txt(operand), at) is None:
                target = self.ctx.import_dir(gf.dir, gf.imports[_txt(operand)])
                return self._package_var(target, _txt(fld), depth) if target is not None else None
            return self.field_type(self.type_of(gf, operand, at, depth + 1), _txt(fld))
        if t == "call_expression":
            return self._call_type(gf, node, at, depth)
        return None

    def _package_var(self, dir: str, name: str, depth: int) -> TypeRef | None:
        hit = self.ctx.pkg_decls.get(dir, {}).get(name)
        if hit is None:
            return None
        owner = hit[0]
        for n in owner.root.named_children:
            if n.type not in ("var_declaration", "const_declaration"):
                continue
            for spec in n.named_children:
                specs = spec.named_children if spec.type == "var_spec_list" else [spec]
                for s in specs:
                    if s.type in ("var_spec", "const_spec") and any(_txt(c) == name for c in s.children_by_field_name("name")):
                        typ = s.child_by_field_name("type")
                        if typ is not None:
                            return TypeRef(_txt(typ), owner)
                        value = s.child_by_field_name("value")
                        vals = value.named_children if value is not None else []
                        return self.type_of(owner, vals[0], vals[0], depth + 1) if len(vals) == 1 else None
        return None

    def _ident_type(self, gf: GoFile, node: Node, at: Node, depth: int) -> TypeRef | None:
        name = _txt(node)
        local = gf._local(name, at)
        if local is None:
            if name in ("nil", "true", "false"):
                return None
            named_result = self._named_result(gf, node, name)
            if named_result is not None:
                return named_result
            return self._package_var(gf.dir, name, depth)
        _top, decl, _later = local
        if decl.kind == "param":
            func = decl.node
            typ = param_type(func, name)
            if typ:
                return TypeRef(typ, gf)
            recv = func.child_by_field_name("receiver")
            if recv is not None:
                for p in recv.named_children:
                    if any(_txt(c) == name for c in p.children_by_field_name("name")):
                        ptyp = p.child_by_field_name("type")
                        return TypeRef(_txt(ptyp), gf) if ptyp is not None else None
            return None
        if decl.kind == "range":
            clause = decl.node
            right = clause.child_by_field_name("right")
            left = clause.child_by_field_name("left")
            n_left = len(left.named_children) if left is not None else 0
            inner = self.type_of(gf, right, clause, depth + 1)
            if inner is None:
                return None
            if decl.index == 1 and n_left == 2:      # `for _, v := range xs`: the element
                return self.elem(inner)
            return None
        spec = decl.node
        if spec.type in ("var_spec", "const_spec"):
            typ = spec.child_by_field_name("type")
            if typ is not None:
                return TypeRef(_txt(typ), gf)
        if decl.value is None:
            return None
        if decl.index >= 0:
            return self._call_type(gf, decl.value, decl.node, depth + 1, decl.index) if decl.value.type == "call_expression" else None
        return self.type_of(gf, decl.value, decl.node, depth + 1)

    @staticmethod
    def _named_result(gf: GoFile, node: Node, name: str) -> TypeRef | None:
        n = node.parent
        while n is not None:
            if n.type in ("function_declaration", "method_declaration", "func_literal"):
                result = n.child_by_field_name("result")
                if result is not None and result.type == "parameter_list":
                    for p in result.named_children:
                        if any(_txt(c) == name for c in p.children_by_field_name("name")):
                            typ = p.child_by_field_name("type")
                            return TypeRef(_txt(typ), gf) if typ is not None else None
            n = n.parent
        return None

    def callee(self, gf: GoFile, call: Node, at: Node | None = None, depth: int = 0) -> tuple[GoFile, Node] | None:
        """The declaration a call means, when the source decides it: a function of this or an imported package,
        or a method of a receiver whose type is known. An interface method resolves to its declaration in the
        interface, which has no body."""
        fn = call.child_by_field_name("function")
        name, recv, _dotted = callee_name(fn)
        if not name:
            return None
        at = at if at is not None else call
        if recv is None:
            return self.funcs.get(gf.dir, {}).get(name)
        if recv.type == "identifier" and _txt(recv) in gf.imports and gf._local(_txt(recv), at) is None:
            target = self.ctx.import_dir(gf.dir, gf.imports[_txt(recv)])
            return self.funcs.get(target, {}).get(name) if target is not None else None
        return self.method(self.type_of(gf, recv, at, depth + 1), name)

    def _call_type(self, gf: GoFile, node: Node, at: Node, depth: int, index: int = 0) -> TypeRef | None:
        fn = node.child_by_field_name("function")
        name, recv, _dotted = callee_name(fn)
        args = call_args(node)
        if recv is None and name == "new" and args:
            return TypeRef("*" + _txt(args[0]), gf)
        if recv is None and name == "make" and args:
            return TypeRef(_txt(args[0]), gf)
        if recv is None and name == "append" and args:
            return self.type_of(gf, args[0], at, depth + 1)
        if not name:
            return None
        hit = self.callee(gf, node, at, depth)
        if hit is None:
            if recv is not None and name not in NOT_CHAINING:
                # a builder's own methods return the builder; the ones that run the statement do not
                inner = self.type_of(gf, recv, at, depth + 1)
                if inner is not None and self.lib_of(inner) is not None:
                    return inner
            return None
        out = self.result_type(hit[0], hit[1], index)
        if out is None:
            return None
        params = self.type_params(hit[1]) if hit[1].type in FUNC_DECL else []
        given = call_type_args(node) if params else []
        if params and given:
            text = out.text
            for p, g in zip(params, given):
                text = re.sub(rf"\b{re.escape(p)}\b", g, text)
            if text != out.text:
                return TypeRef(text, gf)      # the arguments are written in the caller's file
        return out

    # ---- models ------------------------------------------------------------------------
    def model(self, ref: TypeRef | None, lib: str, depth: int = 0) -> Model | None:
        if ref is not None and ref.text.strip().lstrip("*").startswith("map[") and depth < 4:
            return self.model(self.elem(ref), lib, depth + 1)
        key = self.named(ref)
        if key is None:
            return None
        if self.struct_node(ref) is None and depth < 4:
            declared = self.decls.get(key[0], {}).get(key[1])
            if declared is None:
                return None
            dgf, spec = declared
            el = self.elem(TypeRef(key[1], dgf))
            if el is not None:
                return self.model(el, lib, depth + 1)
            typ = spec.child_by_field_name("type")
            if typ is not None and typ.type in ("type_identifier", "qualified_type"):
                return self._derived_model(key, TypeRef(_txt(typ), dgf), lib, depth)
            return None
        ck = (key[0], key[1], lib)
        if ck not in self._model_cache:
            self._model_cache[ck] = None
            hit = self.struct_node(ref)
            if hit is not None:
                base = TypeRef(key[1], hit[0])
                from . import orm_go_pop
                self._model_cache[ck] = (orm_go_pop.model(self, base, key) if lib == "pop" else
                                         self._gorm_model(base, key) if lib == "gorm" else
                                         self._bun_model(base, key) if lib == "bun" else self._xorm_model(base, key))
        return self._model_cache[ck]

    def _derived_model(self, key: tuple[str, str], base: TypeRef, lib: str, depth: int) -> Model | None:
        """`type Organization User`: the fields of the base struct, the table of the new type."""
        ck = (key[0], key[1], lib)
        if ck in self._model_cache:
            return self._model_cache[ck]
        self._model_cache[ck] = None
        inner = self.model(base, lib, depth + 1)
        if inner is None:
            return None
        dgf, spec = self.decls[key[0]][key[1]]
        named = self._table_name(TypeRef(key[1], dgf), key)
        if named is None:
            named = (self.gorm_table(key[1]) if lib == "gorm" else plural(gorm_name(key[1])) if lib == "pop" else plural(gonic_name(key[1])) if lib == "bun"
                     else (gonic_name if self.xorm_gonic else snake_name)(key[1]))
        m = Model(name=key[1], dir=key[0], lib=lib, table=named, table_basis="TableName", cols=list(inner.cols),
                  indexes=[], relations=dict(inner.relations), defined_at=f"{dgf.rel}:{spec.start_point[0] + 1}")
        self._model_cache[ck] = m
        return m

    def _table_name(self, ref: TypeRef, key: tuple[str, str]) -> str | None:
        """The string a `TableName()` method returns, when it returns one literal."""
        hit = self.methods.get(key[0], {}).get((key[1], "TableName"))
        if hit is None:
            return None
        gf, func = hit
        body = func.child_by_field_name("body")
        if body is None:
            return None
        found = []
        stack = [body]
        while stack:
            n = stack.pop()
            if n.type == "return_statement":
                found.append(n)
            elif n.type != "func_literal":
                stack.extend(n.children)
        if len(found) != 1:
            return None
        exprs = [c for c in found[0].named_children]
        value = exprs[0].named_children[0] if exprs and exprs[0].type == "expression_list" and exprs[0].named_children else None
        res = gf.resolve(value, found[0], 0) if value is not None else None
        if res is None or res.dynamic or not re.fullmatch(r"[\w.\"`]+", res.text):
            return None
        return res.text.strip("\"`")

    def _xorm_model(self, ref: TypeRef, key: tuple[str, str]) -> Model:
        gf, spec = self.decls[key[0]][key[1]]
        mapper = gonic_name if self.xorm_gonic else snake_name
        named = self._table_name(ref, key)
        m = Model(name=key[1].split("@")[0], dir=key[0], lib="xorm", table=named or mapper(key[1].split("@")[0]),
                  table_basis="TableName" if named else "convention", defined_at=f"{gf.rel}:{spec.start_point[0] + 1}")
        groups: dict[tuple[str, bool], list[str]] = {}
        self._xorm_fields(ref, m, groups, mapper, 0)
        if not any(c.pk for c in m.cols):
            # xorm: a struct that tags no primary key gets its integer `id` column as one (autoincrement), so an
            # untagged `ID int64` is the key (without this the sandbox built such tables with no key at all)
            idc = next((c for c in m.cols if c.name.lower() == "id"), None)
            if idc is not None and re.fullmatch(r"\*?u?int(8|16|32|64)?", (idc.under or idc.type or "").strip()):
                idc.pk = idc.autoincr = True
        for (name, unique), cols in groups.items():
            m.indexes.append({"name": name, "columns": cols, "unique": unique})
        m.indexes.extend(self._table_indices(key))
        return m

    def _xorm_fields(self, ref: TypeRef, m: Model, groups: dict, mapper, depth: int) -> None:
        for fname, ftype, tags, fgf, _fd in self.fields(ref):
            tag = tags.get("xorm")
            if tag is not None:
                m.tagged = True
            tokens = re.findall(r"'[^']*'|[^\s]+\([^)]*\)|[^\s]+", tag or "")
            low = [tok.lower() for tok in tokens]
            if "-" in low:
                continue
            if "extends" in low:
                if depth < 4:
                    self._xorm_fields(TypeRef(ftype, fgf), m, groups, mapper, depth + 1)
                continue
            if not fname or not fname[0].isupper():
                continue
            quoted = next((tok[1:-1] for tok in tokens if tok.startswith("'") and tok.endswith("'") and len(tok) > 2), "")
            if not quoted:
                for i, tok in enumerate(tokens):
                    word = tok.split("(")[0].lower()
                    if word in _XORM_WORDS or word in _XORM_TYPES or (i and low[i - 1] == "default") or tok in ("<-", "->"):
                        continue
                    if re.fullmatch(r"[A-Za-z_]\w*", tok):
                        quoted = tok
                        break
            col = Col(name=quoted or mapper(fname), field=fname, type=ftype)
            col.pk = "pk" in low
            col.autoincr = "autoincr" in low
            col.role = next((r for r in ("created", "updated", "deleted", "version") if r in low), "")
            for tok in tokens:
                im = _XORM_INDEX.match(tok)
                if not im:
                    continue
                unique = im.group(1).lower() == "unique"
                name = (im.group(2) or "").strip() or f"{'UQE' if unique else 'IDX'}_{m.table}_{col.name}"
                groups.setdefault((name, unique), []).append(col.name)
            m.cols.append(col)

    def _table_indices(self, key: tuple[str, str]) -> list[dict]:
        """Indexes a `TableIndices()` method builds with `schemas.NewIndex(name, type)` and `AddColumn(...)`."""
        hit = self.methods.get(key[0], {}).get((key[1], "TableIndices"))
        if hit is None:
            return []
        text = _txt(hit[1])
        out = []
        for im in re.finditer(r"(\w+)\s*:?=\s*\w+\.NewIndex\(\s*\"([^\"]+)\"\s*,\s*\w+\.(\w+)\s*\)", text):
            cols: list[str] = []
            for am in re.finditer(rf"\b{re.escape(im.group(1))}\.AddColumn\(([^)]*)\)", text):
                cols.extend(re.findall(r"\"([^\"]+)\"", am.group(1)))
            if cols:
                out.append({"name": im.group(2), "columns": cols, "unique": im.group(3).lower().startswith("unique")})
        return out

    def gorm_table(self, name: str) -> str:
        """gorm's default table name of a struct: the snake name, plural unless SingularTable, behind the TablePrefix."""
        prefix, singular = self.gorm_naming or ("", False)
        return prefix + (gorm_name(name) if singular else plural(gorm_name(name)))

    def _gorm_model(self, ref: TypeRef, key: tuple[str, str]) -> Model:
        gf, spec = self.decls[key[0]][key[1]]
        named = self._table_name(ref, key)
        m = Model(name=key[1].split("@")[0], dir=key[0], lib="gorm", table=named or self.gorm_table(key[1].split("@")[0]),
                  table_basis="TableName" if named else "convention", defined_at=f"{gf.rel}:{spec.start_point[0] + 1}")
        groups: dict[tuple[str, bool], list[tuple]] = {}
        self._gorm_fields(ref, m, groups, "", 0)
        if not any(c.pk for c in m.cols):
            for c in m.cols:
                if c.name == "id":
                    c.pk = True
        for (name, unique), cols in groups.items():
            cols = sorted(cols, key=lambda x: (x[0], x[1]))       # gorm orders a composite index by priority, then field
            entry = {"name": name, "columns": [x[2] for x in cols], "unique": unique}
            where = next((x[3] for x in cols if x[3]), "")
            if where:
                entry["partial"], entry["where"] = True, where
            m.indexes.append(entry)
        return m

    def _gorm_fields(self, ref: TypeRef, m: Model, groups: dict, prefix: str, depth: int) -> None:  # noqa: C901
        for fname, ftype, tags, fgf, _fd in self.fields(ref):
            tag = tags.get("gorm")
            if tag is not None:
                m.tagged = True
            opts: dict[str, str] = {}
            entries: list[tuple[str, str]] = []       # a key may repeat: `index:a;index:b,priority:2`
            for part in (tag or "").split(";"):
                k, _, v = part.partition(":")
                if k.strip():
                    opts[k.strip().lower()] = v.strip()
                    entries.append((k.strip().lower(), v.strip()))
            if "-" in opts or (tag or "").strip() == "-":
                continue
            fref = TypeRef(ftype, fgf)
            ext = self.external(fref)
            bare, many = base_type(ftype)
            if not fname or "embedded" in opts:
                if ext is not None and import_lib(ext[0]) == "gorm" and ext[1] == "Model":
                    m.cols.extend([Col("id", "ID", "uint", pk=True, autoincr=True), Col("created_at", "CreatedAt", "time.Time", role="created"),
                                   Col("updated_at", "UpdatedAt", "time.Time", role="updated"),
                                   Col("deleted_at", "DeletedAt", "gorm.DeletedAt", role="deleted")])
                elif depth < 4 and self.struct_node(fref) is not None:
                    self._gorm_fields(fref, m, groups, prefix + opts.get("embeddedprefix", ""), depth + 1)
                continue
            if not fname[0].isupper():
                continue
            stored = any(k in opts for k in ("serializer", "type", "column")) or bare in _GO_SCALARS
            target = self.struct_node(fref)
            if target is not None and not stored and not self._is_valuer(fref) and bare != m.name + "_":
                kind = "many2many" if "many2many" in opts else ("has_many" if many else "has_one")
                fk = opts.get("foreignkey", "")
                if not many and "many2many" not in opts:
                    own_fk = fk or fname + "ID"
                    if any(f[0] == own_fk for f in self.fields(ref)):
                        kind = "belongs_to"
                m.relations[fname] = Rel(fname, kind, fref, fk, opts.get("references", ""), opts.get("many2many", ""))
                continue
            col = Col(name=prefix + (opts.get("column") or gorm_name(fname)), field=fname, type=opts.get("type") or ftype)
            if not opts.get("type") and not self._is_valuer(fref):
                col.under = self.underlying(fref)
            col.pk = "primarykey" in opts or "primary_key" in opts
            col.autoincr = "autoincrement" in opts
            if ext is not None and import_lib(ext[0]) == "gorm" and ext[1] == "DeletedAt":
                col.role = "deleted"
            elif fname in ("CreatedAt", "UpdatedAt") and "autocreatetime" not in opts:
                col.role = "created" if fname == "CreatedAt" else "updated"
            for k, v in entries:
                if k not in ("index", "uniqueindex", "unique"):
                    continue
                spec = _gorm_index_spec(v)
                name = spec.get("", "") or f"{'uni' if k == 'unique' else 'idx'}_{m.table}_{col.name}"
                unique = k != "index" or "unique" in spec or spec.get("class", "").upper() == "UNIQUE"
                try:
                    priority = int(spec.get("priority") or 10)
                except ValueError:
                    priority = 10
                group = groups.setdefault((name, unique), [])
                group.append((priority, len(group), col.name, spec.get("where", "")))
            m.cols.append(col)

    # ---- bun -------------------------------------------------------------------------
    def _bun_model(self, ref: TypeRef, key: tuple[str, str]) -> Model:
        """bun's struct mapping: `bun:"table:name,alias:x"` on the embedded bun.BaseModel, else the struct name
        underscored and pluralised (alias: underscored); a field's column is the first part of its `bun` tag, else
        its name underscored; anonymous structs are embedded; `rel:` fields are relations, not columns."""
        gf, spec = self.decls[key[0]][key[1]]
        name = key[1].split("@")[0]
        m = Model(name=name, dir=key[0], lib="bun", table="", table_basis="convention",
                  defined_at=f"{gf.rel}:{spec.start_point[0] + 1}")
        self._bun_fields(ref, m, "", 0)
        if not m.table:
            named = self._table_name(ref, key)
            m.table, m.table_basis = (named, "TableName") if named else (plural(gonic_name(name)), "convention")
        else:
            m.table_basis = "tag"
        m.alias = m.alias or gonic_name(name)
        if not any(c.pk for c in m.cols):
            for c in m.cols:
                if c.name == "id":
                    c.pk = True
        return m

    def _bun_fields(self, ref: TypeRef, m: Model, prefix: str, depth: int) -> None:  # noqa: C901
        for fname, ftype, tags, fgf, _fd in self.fields(ref):
            tag = tags.get("bun", tags.get("ch"))      # go-clickhouse models (`ch.CHModel`) are tagged `ch:"..."`
            parts = [p.strip() for p in (tag or "").split(",")]
            first = parts[0] if parts else ""
            opts: dict[str, str] = {}
            for p in parts[1:]:
                k, _, v = p.partition(":")
                if k:
                    opts[k] = v
            if ":" in first:            # `bun:"table:users,alias:u"`: no column name, options only
                k, _, v = first.partition(":")
                opts[k] = v
                first = ""
            fref = TypeRef(ftype, fgf)
            ext = self.external(fref)
            if not fname:
                if ext is not None and (import_lib(ext[0]) == "bun" and ext[1] == "BaseModel" or ext[1] == "CHModel"):
                    m.tagged = True
                    if first and not m.table:          # `bun:"dashboards,alias:d"`: the first part names the table
                        m.table = first.strip("\"'`")
                    if opts.get("table") and not m.table:
                        m.table = opts["table"].strip("\"'`")
                    if opts.get("alias") and not m.alias:
                        m.alias = opts["alias"].strip("\"'`")
                elif depth < 4 and self.struct_node(fref) is not None:
                    self._bun_fields(fref, m, prefix + opts.get("embed", ""), depth + 1)
                continue
            if tag is not None:
                m.tagged = True
            if first == "-" or not fname[0].isupper():
                continue
            if "rel" in opts:
                kind = {"has-one": "has_one", "belongs-to": "belongs_to", "has-many": "has_many", "m2m": "many2many"}.get(opts["rel"], opts["rel"])
                m.relations[fname] = Rel(fname, kind, fref, opts.get("join", ""), "", opts.get("m2m", ""))
                continue
            if "embed" in opts and self.struct_node(fref) is not None and depth < 4:
                self._bun_fields(fref, m, prefix + opts["embed"], depth + 1)
                continue
            col = Col(name=prefix + (first or gonic_name(fname)), field=fname, type=opts.get("type") or ftype)
            col.pk = "pk" in opts
            col.autoincr = "autoincrement" in opts or "identity" in opts
            if "soft_delete" in opts:
                col.role = "deleted"
            elif "scanonly" in opts:
                col.role = "scanonly"
            m.cols.append(col)

    def underlying(self, ref: TypeRef, depth: int = 0) -> str:
        """`int` for a field of type `Kind` when the repository declares `type Kind int`; "" when it is not such a type."""
        hit = self.decl(TypeRef(base_type(ref.text)[0], ref.gf)) if depth < 4 else None
        typ = hit[1].child_by_field_name("type") if hit is not None else None
        if typ is None or typ.type in ("struct_type", "interface_type"):
            return ""
        text = _txt(typ)
        return self.underlying(TypeRef(text, hit[0]), depth + 1) or text

    def _is_valuer(self, ref: TypeRef) -> bool:
        key = self.named(ref)
        if key is None:
            return False
        ms = self.methods.get(key[0], {})
        return (key[1], "Scan") in ms or (key[1], "Value") in ms or (key[1], "GormDataType") in ms

    def tagged_models(self) -> list[Model]:
        """Every struct that carries an ORM tag, as a model: the schema the project declares in Go."""
        from . import orm_go_pop
        out = []
        for dir_, names in self.decls.items():
            for name, (gf, spec) in names.items():
                typ = spec.child_by_field_name("type")
                if typ is None or typ.type != "struct_type" or gf.test:
                    continue
                text = _txt(typ)
                for lib in ("xorm", "gorm", "bun"):
                    if (f'{lib}:"' in text or lib == "bun" and "CHModel" in text) and lib in self.libs:
                        m = self.model(TypeRef(name, gf), lib)
                        if m is not None and m.cols:
                            out.append(m)
                if "pop" in self.libs and orm_go_pop.declared(self, gf, name, text):
                    m = self.model(TypeRef(name, gf), "pop")
                    if m is not None and m.cols:
                        out.append(m)
        return out
