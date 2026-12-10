"""ActiveRecord (Ruby on Rails) calls turned into SQL sites, by rule.

`ruby.extract` parses every Ruby file once, hands the trees to `Models.collect` (models, their tables, associations,
scopes, enums, class methods, default scopes, concerns) and then asks `Translator.sites` for the sites of each file.

A chain that starts at a model (`Status.where(account: a).order(id: :desc).limit(20)`), at a local variable bound to
such a chain, or at the implicit receiver inside a model's class method is translated the way ActiveRecord builds
it: table by Rails convention (`self.table_name`, `table_name_prefix` modules, STI base class), hash conditions with
association keys (`account:` -> `account_id`), enum symbols as their stored values, `joins`/`eager_load` as joins
along the associations, `includes`/`preload` as the follow-up statement per association, scopes and single-expression
class methods inlined one level (their parameters bound to the call's arguments), and the terminal method deciding
the statement (`count`, `pluck`, `exists?`, `update_all`, `delete_all`, `create`, `insert_all`, `find_each`, ...).

Every value only known at run time is a «run-time part» in value position. A method the translator does not know
(a class method with a body it cannot read) becomes a «run-time part» where the predicate goes, and the site says so
in its notes with confidence low. A call whose model cannot be told is not translated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .base import RawSite, trim

LIBRARY = "activerecord"

# ---- settings (`[discover]` in codecop.toml) -------------------------------------------------------------------------
DEFAULTS = {
    "ar_max_inline_depth": 3,       # scopes / class methods inlined inside one another
    "ar_max_preload_depth": 4,      # nested includes followed from one call
    "ar_marker_chars": 2000,        # longest source expression kept inside one «run-time part»
    "ar_batch_size": 1000,          # find_each / in_batches default batch size (ActiveRecord's own default)
    "ar_page_size": 25,             # Kaminari `page` default page size
}
SETTINGS = dict(DEFAULTS)


def configure(settings: dict | None) -> None:
    SETTINGS.clear()
    SETTINGS.update(DEFAULTS)
    for key in DEFAULTS:
        if settings and settings.get(key) is not None:
            SETTINGS[key] = int(settings[key])


# ---- inflection (Rails' default English rules) --------------------------------------------------------------------
_PLURAL = [
    (r"$", "s"), (r"s$", "s"), (r"^(ax|test)is$", r"\1es"), (r"(octop|vir)us$", r"\1i"), (r"(octop|vir)i$", r"\1i"),
    (r"(alias|status)$", r"\1es"), (r"(bu)s$", r"\1ses"), (r"(buffal|tomat)o$", r"\1oes"), (r"([ti])um$", r"\1a"),
    (r"([ti])a$", r"\1a"), (r"sis$", "ses"), (r"(?:([^f])fe|([lr])f)$", r"\1\2ves"), (r"(hive)$", r"\1s"),
    (r"([^aeiouy]|qu)y$", r"\1ies"), (r"(x|ch|ss|sh)$", r"\1es"), (r"(matr|vert|ind)(?:ix|ex)$", r"\1ices"),
    (r"^(m|l)ouse$", r"\1ice"), (r"^(m|l)ice$", r"\1ice"), (r"^(ox)$", r"\1en"), (r"^(oxen)$", r"\1"),
    (r"(quiz)$", r"\1zes"),
]
_SINGULAR = [
    (r"s$", ""), (r"(ss)$", r"\1"), (r"(n)ews$", r"\1ews"), (r"([ti])a$", r"\1um"),
    (r"((a)naly|(b)a|(d)iagno|(p)arenthe|(p)rogno|(s)ynop|(t)he)(sis|ses)$", r"\1sis"), (r"(^analy)(sis|ses)$", r"\1sis"),
    (r"([^f])ves$", r"\1fe"), (r"(hive)s$", r"\1"), (r"(tive)s$", r"\1"), (r"([lr])ves$", r"\1f"),
    (r"([^aeiouy]|qu)ies$", r"\1y"), (r"(s)eries$", r"\1eries"), (r"(m)ovies$", r"\1ovie"), (r"(x|ch|ss|sh)es$", r"\1"),
    (r"^(m|l)ice$", r"\1ouse"), (r"(bus)(es)?$", r"\1"), (r"(o)es$", r"\1"), (r"(shoe)s$", r"\1"),
    (r"(cris|test)(is|es)$", r"\1is"), (r"^(a)x[ie]s$", r"\1xis"), (r"(octop|vir)(us|i)$", r"\1us"),
    (r"(alias|status)(es)?$", r"\1"), (r"^(ox)en", r"\1"), (r"(vert|ind)ices$", r"\1ex"), (r"(matr)ices$", r"\1ix"),
    (r"(quiz)zes$", r"\1"), (r"(database)s$", r"\1"),
]
_IRREGULAR = {"person": "people", "man": "men", "child": "children", "sex": "sexes", "move": "moves", "zombie": "zombies"}
_UNCOUNTABLE = {"equipment", "information", "rice", "money", "species", "series", "fish", "sheep", "jeans", "police"}


def _inflect(word: str, rules, irregular: dict[str, str]) -> str:
    low = word.lower()
    for unc in _UNCOUNTABLE:
        if low.endswith(unc):
            return word
    for a, b in irregular.items():
        if low == a or low.endswith("_" + a):
            return word[: len(word) - len(a)] + b
    for rx, rep in reversed(rules):
        if re.search(rx, word, re.I):
            return re.sub(rx, rep, word, count=1, flags=re.I)
    return word


def pluralize(word: str) -> str:
    return _inflect(word, _PLURAL, _IRREGULAR)


def singularize(word: str) -> str:
    return _inflect(word, _SINGULAR, {v: k for k, v in _IRREGULAR.items()})


def underscore(name: str) -> str:
    name = name.replace("::", "/")
    name = re.sub(r"([A-Z\d]+)([A-Z][a-z])", r"\1_\2", name)
    name = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", name)
    return name.replace("-", "_").lower()


def classify(name: str) -> str:
    """`account_stats` -> `AccountStat` (association name -> class name)."""
    return "".join(p[:1].upper() + p[1:] for p in singularize(name).split("_"))


# ---- tree helpers -------------------------------------------------------------------------------------------------

def txt(node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def norm(text: str) -> str:
    return " ".join(text.split())


def mark(text: str) -> str:
    return "«" + trim(norm(text), SETTINGS["ar_marker_chars"]).replace("»", ">").replace("«", "<") + "»"


def symbol_name(node) -> str | None:
    """`:foo`, `"foo"`, `'foo'`, `foo:` -> foo."""
    if node is None:
        return None
    t = node.type
    if t in ("simple_symbol", "hash_key_symbol"):
        return txt(node).lstrip(":").rstrip(":")
    if t == "delimited_symbol":
        s = string_text(node)
        return s
    if t == "string":
        return string_text(node)
    if t == "identifier" and node.parent is not None and node.parent.type == "pair":
        return txt(node)
    return None


def string_text(node) -> str | None:
    """A string with no interpolation, else None."""
    if node is None or node.type not in ("string", "delimited_symbol", "simple_symbol"):
        return None
    if node.type == "simple_symbol":
        return txt(node)[1:]
    parts = []
    for c in node.named_children:
        if c.type == "string_content":
            parts.append(txt(c))
        elif c.type == "escape_sequence":
            parts.append({"\\n": "\n", "\\t": "\t", "\\\"": "\"", "\\'": "'", "\\\\": "\\"}.get(txt(c), txt(c)[1:]))
        else:
            return None
    return "".join(parts)


def interpolated(node, env: dict | None = None) -> str | None:
    """A string or heredoc body as text, interpolations as «expr». None when it is not a string."""
    if node is None:
        return None
    if node.type not in ("string", "heredoc_body", "string_array", "bare_string", "subshell"):
        return None
    out = []
    for c in node.named_children:
        if c.type in ("string_content", "heredoc_content"):
            out.append(txt(c))
        elif c.type == "escape_sequence":
            out.append({"\\n": "\n", "\\t": "\t", "\\\"": "\"", "\\'": "'"}.get(txt(c), txt(c)[1:]))
        elif c.type == "interpolation":
            inner = c.named_children[0] if c.named_children else None
            if inner is not None and env and inner.type == "identifier" and txt(inner) in env:
                inner = env[txt(inner)]
            out.append(mark(txt(inner)))
        elif c.type == "heredoc_end":
            continue
    return "".join(out)


def call_parts(node):
    """(receiver, method name, positional args, pairs, block) of a `call` node."""
    recv = node.child_by_field_name("receiver")
    meth = node.child_by_field_name("method")
    args = node.child_by_field_name("arguments")
    block = node.child_by_field_name("block")
    pos, pairs = [], []
    if args is not None:
        for c in args.named_children:
            if c.type == "pair":
                pairs.append(c)
            elif c.type == "hash":
                pairs.extend(p for p in c.named_children if p.type == "pair")
                if any(p.type == "hash_splat_argument" for p in c.named_children):
                    pos.append(c)
            elif c.type == "comment":
                continue
            else:
                pos.append(c)
    return recv, txt(meth), pos, pairs, block


def pair_key(pair) -> str | None:
    k = pair.child_by_field_name("key")
    return symbol_name(k) if k is not None else None


def pair_value(pair):
    """The value of a pair; for a shorthand pair (`find_by(account:)`, Ruby 3.1) the key, which names the local."""
    v = pair.child_by_field_name("value")
    return v if v is not None or pair.child_by_field_name("key") is None else pair.child_by_field_name("key")


def const_text(node) -> str | None:
    if node is None:
        return None
    if node.type == "constant":
        return txt(node)
    if node.type == "scope_resolution":
        return txt(node).lstrip(":").replace(" ", "")
    return None


# ---- models -------------------------------------------------------------------------------------------------------

@dataclass
class Assoc:
    kind: str                     # belongs_to | has_many | has_one | habtm
    name: str
    class_name: str = ""
    foreign_key: str = ""
    through: str = ""
    source: str = ""
    polymorphic: bool = False
    as_: str = ""
    primary_key: str = ""


@dataclass
class Model:
    name: str                     # full constant name, `Fasp::Provider`
    nesting: list[str]
    superclass: str = ""
    file: str = ""
    is_module: bool = False
    table_name: str | None = None
    abstract: bool = False
    inheritance_column: str = "type"
    assocs: dict[str, Assoc] = field(default_factory=dict)
    scopes: dict[str, tuple] = field(default_factory=dict)          # name -> (params, body node)
    class_methods: dict[str, tuple] = field(default_factory=dict)   # name -> (params, body node)
    enums: dict[str, dict] = field(default_factory=dict)            # column -> {name: stored value sql}
    enum_scopes: dict[str, tuple] = field(default_factory=dict)     # scope name -> (column, value sql, negated)
    default_scopes: list = field(default_factory=list)              # body nodes
    includes: list[str] = field(default_factory=list)
    prefix: str | None = None                                       # module table_name_prefix
    discard_column: str = ""                                        # the discard gem's column, when set
    database: str = ""                                              # `connects_to database: {writing: :x}`: x
    consts: dict = field(default_factory=dict)                      # NAME -> value node (`STATUSES = %i[a b].freeze`)


def _params(node) -> list[str]:
    if node is None:
        return []
    out = []
    for c in node.named_children:
        if c.type == "identifier":
            out.append(txt(c))
        elif c.type in ("optional_parameter", "keyword_parameter", "splat_parameter", "block_parameter"):
            n = c.child_by_field_name("name")
            out.append(txt(n) if n is not None else "")
    return out


def _last_expr(body):
    """The expression a block / method body returns, when it is a single expression (comments aside)."""
    if body is None:
        return None
    if body.type in ("block", "do_block"):
        body = next((c for c in body.named_children if c.type in ("block_body", "body_statement")), None)
        if body is None:
            return None
    stmts = [c for c in body.named_children if c.type not in ("comment",)]
    if len(stmts) != 1:
        return None
    return stmts[0]


def _lambda_parts(node):
    """(params, body expr) of `-> { }`, `->(a) { }`, `lambda { |a| }`, `proc { }`."""
    if node is None:
        return None
    if node.type == "lambda":
        params = _params(node.child_by_field_name("parameters"))
        body = node.child_by_field_name("body")
        return params, _last_expr(body)
    if node.type == "call" and txt(node.child_by_field_name("method")) in ("lambda", "proc"):
        block = node.child_by_field_name("block")
        if block is None:
            return None
        bp = next((c for c in block.named_children if c.type == "block_parameters"), None)
        return _params(bp), _last_expr(block)
    return None


class Models:
    def __init__(self) -> None:
        self.by_name: dict[str, Model] = {}
        self.schema_tables: dict[str, set[str]] = {}       # table -> columns (from schema.rb / migrations)
        self.schema_unique: dict[str, list[set[str]]] = {}  # table -> column sets of its unique indexes and primary key

    # -- collection
    def collect(self, rel: str, root) -> None:
        self._walk(rel, root, [])

    def _walk(self, rel: str, node, nesting: list[str]) -> None:
        for c in node.named_children:
            if c.type in ("class", "module"):
                cname = const_text(c.child_by_field_name("name"))
                if not cname:
                    continue
                full = "::".join(nesting + [cname]) if nesting else cname
                m = self.by_name.get(full)
                if m is None:
                    m = self.by_name[full] = Model(name=full, nesting=list(nesting), file=rel, is_module=c.type == "module")
                if c.type == "class":
                    sup = c.child_by_field_name("superclass")
                    sc = const_text(sup.named_children[0]) if sup is not None and sup.named_children else None
                    if sc:
                        m.superclass = sc
                        m.is_module = False
                body = c.child_by_field_name("body")
                if body is not None:
                    self._body(m, body)
                    self._walk(rel, body, nesting + [cname])
            elif c.type in ("body_statement", "begin_block"):
                self._walk(rel, c, nesting)

    def _body(self, m: Model, body, in_singleton: bool = False) -> None:
        for s in body.named_children:
            t = s.type
            if t == "assignment":
                left, right = s.child_by_field_name("left"), s.child_by_field_name("right")
                if left is not None and left.type == "constant" and right is not None:
                    m.consts[txt(left)] = right
                if left is not None and left.type == "call" and txt(left.child_by_field_name("receiver")) == "self":
                    attr = txt(left.child_by_field_name("method"))
                    if attr == "table_name":
                        name = string_text(right) if right is not None else None
                        if name:
                            m.table_name = name
                    elif attr == "abstract_class" and txt(right) == "true":
                        m.abstract = True
                    elif attr == "discard_column":
                        name = string_text(right) if right is not None else None
                        if name:
                            m.discard_column = name
                    elif attr == "inheritance_column":
                        name = string_text(right) if right is not None else None
                        if name:
                            m.inheritance_column = name
            elif t == "singleton_method" and txt(s.child_by_field_name("object")) == "self":
                self._def(m, s)
            elif t == "method" and in_singleton:
                self._def(m, s)
            elif t == "singleton_class":
                b = s.child_by_field_name("body")
                if b is not None:
                    self._body(m, b, in_singleton=True)
            elif t == "call" and s.child_by_field_name("receiver") is None:
                self._macro(m, s)
            elif t == "identifier" and txt(s) == "primary_abstract_class":
                m.abstract = True

    def _def(self, m: Model, s) -> None:
        name = txt(s.child_by_field_name("name"))
        params = _params(s.child_by_field_name("parameters"))
        body = s.child_by_field_name("body")
        if name == "table_name_prefix":
            e = _last_expr(body)
            v = string_text(e) if e is not None else None
            if v is not None:
                m.prefix = v
            return
        m.class_methods[name] = (params, _last_expr(body))

    def _macro(self, m: Model, s) -> None:
        _, meth, pos, pairs, block = call_parts(s)
        if meth in ("has_many", "has_one", "belongs_to", "has_and_belongs_to_many") and pos:
            name = symbol_name(pos[0])
            if not name:
                return
            a = Assoc(kind={"has_and_belongs_to_many": "habtm"}.get(meth, meth), name=name)
            for p in pairs:
                k, v = pair_key(p), pair_value(p)
                sv = string_text(v) if v is not None else None
                if k == "class_name" and sv:
                    a.class_name = sv.lstrip(":")
                elif k == "foreign_key" and sv:
                    a.foreign_key = sv
                elif k == "through" and sv:
                    a.through = sv
                elif k == "source" and sv:
                    a.source = sv
                elif k == "polymorphic" and txt(v) == "true":
                    a.polymorphic = True
                elif k == "as" and sv:
                    a.as_ = sv
                elif k == "primary_key" and sv:
                    a.primary_key = sv
            m.assocs[name] = a
        elif meth == "scope" and len(pos) >= 2:
            name = symbol_name(pos[0])
            lp = _lambda_parts(pos[1])
            if name and lp:
                m.scopes[name] = lp
        elif meth == "default_scope":
            lp = _lambda_parts(pos[0]) if pos else None
            if lp is None and block is not None:
                lp = ([], _last_expr(block))
            if lp and lp[1] is not None:
                m.default_scopes.append(lp[1])
        elif meth == "enum":
            self._enum(m, pos, pairs)
        elif meth == "include" and pos:
            for p in pos:
                ct = const_text(p)
                if ct:
                    m.includes.append(ct)
        elif meth in ("included", "class_methods") and block is not None:
            inner = next((c for c in block.named_children if c.type in ("block_body", "body_statement")), None)
            if inner is not None:
                self._body(m, inner, in_singleton=meth == "class_methods")
        elif meth == "primary_abstract_class":
            m.abstract = True
        elif meth == "connects_to":
            # connects_to database: { writing: :clickhouse, reading: :clickhouse } (Rails multiple databases)
            for p in pairs:
                if pair_key(p) == "database":
                    v = pair_value(p)
                    found = re.findall(r"(?:writing|reading)\s*:\s*:?['\"]?(\w+)", txt(v)) if v is not None else []
                    if found:
                        m.database = found[0]

    def database_of(self, m: Model, depth: int = 0) -> str:
        """The database name a model (or the abstract class above it) connects to, "" for the primary one."""
        if m.database or depth > 12:
            return m.database
        p = self.parent(m)
        return self.database_of(p, depth + 1) if p is not None else ""

    def _enum(self, m: Model, pos, pairs) -> None:
        opts = {pair_key(p): pair_value(p) for p in pairs}
        col, values = None, None
        if pos and symbol_name(pos[0]):              # enum :status, { a: 0 }, prefix: true
            col = symbol_name(pos[0])
            values = pos[1] if len(pos) > 1 else None
            if values is None:
                # `enum :status, a: 0, b: 1` (the values as keyword pairs)
                vals = {k: v for k, v in opts.items() if k not in ("prefix", "suffix", "_prefix", "_suffix", "default",
                                                                    "scopes", "validate", "instance_methods")}
                mapping = {k: self._enum_value(v) for k, v in vals.items()}
                if mapping:
                    self._enum_add(m, col, mapping, opts)
                return
        else:                                          # enum status: { a: 0 }
            for k, v in opts.items():
                if k and not k.startswith("_") and k not in ("prefix", "suffix", "default", "scopes") and v is not None \
                        and self._enum_mapping(m, v):
                    col, values = k, v
                    break
        if col is None or values is None:
            return
        mapping = self._enum_mapping(m, values)
        if mapping:
            self._enum_add(m, col, mapping, opts)

    def _enum_mapping(self, m: Model, values, depth: int = 0) -> dict[str, str]:
        """{name: stored value sql} of an enum's values: a hash, an array, %i[] / %w[], a constant holding one, or
        `A.merge(B)` of two."""
        values = self._const_value(m, values)
        mapping: dict[str, str] = {}
        if values is None or depth > 3:
            return mapping
        if values.type == "call" and txt(values.child_by_field_name("method")) == "merge":
            a = values.child_by_field_name("arguments")
            args = list(a.named_children) if a is not None else []
            left = self._enum_mapping(m, values.child_by_field_name("receiver"), depth + 1)
            right = self._enum_mapping(m, args[0], depth + 1) if len(args) == 1 else {}
            return {**left, **right} if left and right else {}
        if values.type == "hash":
            for p in values.named_children:
                if p.type == "pair":
                    k = pair_key(p)
                    if k:
                        mapping[k] = self._enum_value(pair_value(p))
        elif values.type == "array":
            for i, c in enumerate(values.named_children):
                k = symbol_name(c)
                if k:
                    mapping[k] = str(i)
        elif values.type == "string_array" or values.type == "symbol_array":
            for i, c in enumerate(values.named_children):
                mapping[txt(c)] = str(i)
        return mapping

    def _const_value(self, m: Model, node, depth: int = 0):
        """`STATUSES` (a constant of the model or around it, `.freeze` aside) -> the literal it holds."""
        while node is not None and node.type == "call" and txt(node.child_by_field_name("method")) in ("freeze", "dup") \
                and node.child_by_field_name("arguments") is None:
            node = node.child_by_field_name("receiver")
        if node is None or node.type not in ("constant", "scope_resolution") or depth > 3:
            return node
        name = const_text(node) or ""
        owner, _, short = name.rpartition("::")
        for cand in ([self.lookup(owner, m.name.split("::"))] if owner else []) + [m] + \
                [self.by_name.get("::".join(m.name.split("::")[:i])) for i in range(len(m.name.split("::")) - 1, 0, -1)]:
            if cand is not None and short in cand.consts:
                return self._const_value(cand, cand.consts[short], depth + 1)
        return node

    @staticmethod
    def _enum_value(v) -> str:
        if v is None:
            return "NULL"
        if v.type == "integer":
            return txt(v)
        s = string_text(v)
        if s is not None:
            return "'" + s.replace("'", "''") + "'"
        return mark(txt(v))

    def _enum_add(self, m: Model, col: str, mapping: dict, opts: dict) -> None:
        m.enums[col] = mapping

        def affix(key: str) -> str:
            v = opts.get(key) if key in opts else opts.get("_" + key)
            if v is None:
                return ""
            if txt(v) == "true":
                return col
            return symbol_name(v) or ""
        pre, suf = affix("prefix"), affix("suffix")
        if "scopes" in opts and txt(opts["scopes"]) == "false":
            return
        for k, stored in mapping.items():
            name = (pre + "_" if pre else "") + k + ("_" + suf if suf else "")
            m.enum_scopes[name] = (col, stored, False)
            m.enum_scopes["not_" + name] = (col, stored, True)

    # -- lookup
    def lookup(self, name: str, nesting: list[str]) -> Model | None:
        name = name.lstrip(":")
        for i in range(len(nesting), -1, -1):
            full = "::".join(nesting[:i] + [name])
            if full in self.by_name:
                return self.by_name[full]
        return None

    def model(self, name: str, nesting: list[str]) -> Model | None:
        m = self.lookup(name, nesting)
        return m if m is not None and self.is_model(m) else None

    def parent(self, m: Model) -> Model | None:
        if not m.superclass:
            return None
        return self.lookup(m.superclass, m.nesting) or self.lookup(m.superclass, m.name.split("::"))

    def is_model(self, m: Model, depth: int = 0) -> bool:
        if m.is_module or depth > 12:
            return False
        if m.superclass in ("ApplicationRecord", "ActiveRecord::Base", "::ActiveRecord::Base", "::ApplicationRecord"):
            if m.superclass.lstrip(":") == "ApplicationRecord" and self.lookup("ApplicationRecord", []) is not None and \
                    not self.is_model(self.by_name["ApplicationRecord"], depth + 1) and m.name != "ApplicationRecord":
                return False
            return True
        p = self.parent(m)
        return p is not None and p is not m and self.is_model(p, depth + 1)

    def is_abstract(self, m: Model) -> bool:
        return m.abstract or m.name == "ApplicationRecord" or m.superclass.lstrip(":") == "ActiveRecord::Base" and m.name.endswith("Record") and m.abstract

    def base(self, m: Model, depth: int = 0) -> Model:
        """The class whose table an STI subclass shares."""
        p = self.parent(m)
        if p is None or depth > 12 or not self.is_model(p) or self.is_abstract(p) or m.table_name:
            return m
        return self.base(p, depth + 1)

    def table(self, m: Model) -> str:
        b = self.base(m)
        if b.table_name:
            return b.table_name
        parts = b.name.split("::")
        short = parts[-1]
        prefix = ""
        if len(parts) > 1:
            outer = self.by_name.get("::".join(parts[:-1]))
            if outer is not None and outer.prefix is not None:
                prefix = outer.prefix
            elif outer is not None and not outer.is_module and self.is_model(outer) and not self.is_abstract(outer):
                prefix = singularize(self.table(outer)) + "_"
        name = prefix + pluralize(underscore(short))
        if self.schema_tables and name not in self.schema_tables:
            alt = pluralize(underscore(b.name.replace("::", "")))
            if alt in self.schema_tables:
                return alt
        return name

    def sti_type(self, m: Model) -> str | None:
        b = self.base(m)
        return m.name if b is not m else None

    def chain(self, m: Model, attr: str):
        """Look `attr` up on the model, its included concerns and its superclasses."""
        seen = set()
        stack = [m]
        while stack:
            cur = stack.pop(0)
            if cur is None or cur.name in seen:
                continue
            seen.add(cur.name)
            got = getattr(cur, attr)
            yield cur, got
            for inc in cur.includes:
                stack.append(self.lookup(inc, cur.name.split("::")) or self.lookup(inc, cur.nesting))
            stack.append(self.parent(cur))

    def find(self, m: Model, attr: str, key: str):
        for owner, got in self.chain(m, attr):
            if key in got:
                return owner, got[key]
        return None, None

    def discard(self, m: Model) -> str:
        """The discard gem's column of a model that includes Discard::Model ("" otherwise)."""
        found, col = False, ""
        for cur, inc in self.chain(m, "includes"):
            found = found or any(i.lstrip(":") == "Discard::Model" for i in inc)
            col = col or cur.discard_column
        return (col or "discarded_at") if found else ""

    def enum_of(self, m: Model, col: str) -> dict | None:
        return self.find(m, "enums", col)[1]

    def assoc(self, m: Model, name: str) -> Assoc | None:
        return self.find(m, "assocs", name)[1]

    def assoc_model(self, m: Model, a: Assoc) -> Model | None:
        cname = a.class_name or classify(a.name)
        # Rails resolves the class name from the class that declares the association (an inherited `has_many :items`
        # on `Order` is `Order::Item` for every subclass too): m first, then its parents
        x, seen = m, set()
        while x is not None and id(x) not in seen:
            seen.add(id(x))
            got = self.model(cname, x.name.split("::")) or self.model(cname, x.nesting)
            if got is not None:
                return got
            x = self.parent(x)
        return None

    def default_scopes(self, m: Model) -> list:
        out = []
        for _, got in self.chain(m, "default_scopes"):
            out.extend(got)
        return out

    def columns(self, table: str) -> set[str] | None:
        return self.schema_tables.get(table)


# ---- query state ----------------------------------------------------------------------------------------------------

@dataclass
class Q:
    model: Model
    table: str
    wheres: list[str] = field(default_factory=list)
    joins: list[str] = field(default_factory=list)
    joined: dict[str, str] = field(default_factory=dict)      # association path -> alias
    order: list[str] = field(default_factory=list)
    limit: str | None = None
    offset: str | None = None
    select: list[str] | None = None
    distinct: bool = False
    group: list[str] = field(default_factory=list)
    having: list[str] = field(default_factory=list)
    lock: bool = False
    preloads: list[list[str]] = field(default_factory=list)
    eager: list[str] = field(default_factory=list)
    unscoped: bool = False
    from_: str | None = None
    notes: list[str] = field(default_factory=list)
    confidence: str = "high"
    none: bool = False
    batch: bool = False

    def copy(self) -> "Q":
        q = Q(self.model, self.table)
        for k in self.__dataclass_fields__:
            v = getattr(self, k)
            setattr(q, k, list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
        return q

    def lower(self, level: str) -> None:
        order = ("low", "medium", "high")
        if order.index(level) < order.index(self.confidence):
            self.confidence = level


class Ctx:
    """Where a chain is translated: the file, the enclosing class (for implicit receivers), the parameter bindings
    of an inlined scope, the depth of inlining."""

    def __init__(self, tr: "Translator", rel: str, nesting: list[str], env: dict | None = None, depth: int = 0):
        self.tr, self.rel, self.nesting, self.env, self.depth = tr, rel, nesting, env or {}, depth


QUERY_METHODS = {"where", "rewhere", "not", "or", "and", "joins", "left_joins", "left_outer_joins", "includes", "preload",
                 "eager_load", "references", "order", "reorder", "in_order_of", "limit", "offset", "select", "reselect",
                 "distinct", "uniq", "group", "having", "lock", "all", "unscoped", "unscope", "readonly", "strict_loading",
                 "extending", "merge", "from", "none", "page", "per", "except", "only", "annotate", "optimizer_hints",
                 "with", "excluding", "without", "invert_where", "regroup", "create_with", "distinct_on", "load_async",
                 "cache", "uncached", "includes_values", "joins_values", "rewhere", "where_values_hash"}
TERMINALS = {"find", "find!", "find_by", "find_by!", "find_sole_by", "sole", "first", "first!", "last", "last!", "take", "take!",
             "second", "third", "count", "size", "length", "sum", "maximum", "minimum", "average", "calculate", "pluck", "pick",
             "ids", "exists?", "any?", "many?", "none?", "empty?", "present?", "blank?", "one?", "to_a", "to_ary", "load", "records",
             "each", "map", "collect", "flat_map", "each_with_object", "each_with_index", "index_by", "index_with", "group_by",
             "filter_map", "sort_by", "reject", "partition", "inject", "reduce", "sum_by", "each_slice", "to_h", "detect",
             "find_each", "find_in_batches", "in_batches",
             "update_all", "delete_all", "destroy_all", "delete_by", "destroy_by", "update_counters", "touch_all",
             "create", "create!", "new", "build", "insert", "insert!", "insert_all", "insert_all!", "upsert", "upsert_all",
             "find_or_create_by", "find_or_create_by!", "find_or_initialize_by", "create_or_find_by", "create_or_find_by!",
             "first_or_create", "first_or_create!", "first_or_initialize", "update", "update!", "delete", "destroy", "destroy!",
             "increment_counter", "decrement_counter", "find_by_sql", "count_by_sql", "pluck_each"}
# Ruby methods (Array / Enumerable / Object) after a relation: the relation is loaded there
RUBY_LOADS = {"reverse", "include?", "nil?", "sort", "compact", "to_set", "sample", "shuffle", "lazy", "zip", "min_by", "max_by",
              "tally", "as_json", "to_json", "each_slice", "uniq", "select!", "filter", "find_index", "pluck_in_batches",
              "presence", "then", "tap", "first", "last", "to_sql", "explain", "inspect"}
NOT_QUERIES = {"transaction", "connection", "new", "name", "table_name", "arel_table", "reflect_on_association", "human_attribute_name",
               "model_name", "columns", "column_names", "primary_key", "sanitize_sql", "sanitize_sql_array", "sanitize_sql_like",
               "with_advisory_lock", "lease_connection", "with_connection", "class", "to_s", "respond_to?", "instance_method",
               "reflect_on_all_associations", "attribute_names", "type_for_attribute", "enum_for", "ancestors", "const_get",
               "send", "public_send", "method", "build", "upsert_all_", "insert_all_", "connected_to", "while_preventing_writes",
               "table_exists?", "reset_column_information", "uncached", "suppress", "no_touching", "inspect", "descendants",
               "defined_enums", "statuses", "translate", "t", "i18n_scope", "unscoped_"}


class Untranslatable(Exception):
    pass


class Translator:
    def __init__(self, models: Models, engine: str = "", resolver=None) -> None:
        self.models = models
        self.engine = engine
        # the file-level lookups (heredoc bodies, local variables, constants): ruby.FileScope
        self.tr = resolver

    # -- quoting
    def q(self, name: str) -> str:
        if name.startswith("«") or name == "*":
            return name
        if self.engine == "mysql":
            return "`" + name + "`"
        return '"' + name + '"'

    def col(self, table: str, col: str) -> str:
        if "." in col and not col.startswith("«"):
            t, c = col.split(".", 1)
            return self.q(t) + "." + (c if c == "*" else self.q(c))
        return self.q(table) + "." + self.q(col)

    # -- values
    def value(self, node, ctx: Ctx, enum: dict | None = None) -> str:
        if node is None:
            return "NULL"
        if node.type == "identifier" and txt(node) in ctx.env and ctx.env[txt(node)] is not None:
            return self.value(ctx.env[txt(node)], Ctx(self, ctx.rel, ctx.nesting, None, ctx.depth), enum)
        t = node.type
        if t == "parenthesized_statements" and len(node.named_children) == 1:
            return self.value(node.named_children[0], ctx, enum)
        if t in ("simple_symbol", "string", "delimited_symbol"):
            s = string_text(node)
            if s is not None:
                if enum and s in enum:
                    return enum[s]
                return "'" + s.replace("'", "''") + "'"
            return mark(txt(node))
        if t in ("integer", "float"):
            return txt(node).replace("_", "")
        if t in ("true", "false"):
            return t.upper()
        if t == "nil":
            return "NULL"
        if t == "unary" and txt(node).startswith("-") and node.named_children and node.named_children[0].type in ("integer", "float"):
            return txt(node).replace("_", "")
        return mark(txt(node))

    def predicate(self, table: str, col: str, vnode, ctx: Ctx, model: Model | None, negate: bool = False) -> str:
        enum = self.models.enum_of(model, col) if model is not None else None
        c = self.col(table, col)
        if vnode is not None and vnode.type == "identifier" and txt(vnode) in ctx.env and ctx.env[txt(vnode)] is not None:
            return self.predicate(table, col, ctx.env[txt(vnode)], Ctx(self, ctx.rel, ctx.nesting, None, ctx.depth), model, negate)
        if vnode is None or vnode.type == "nil":
            return f"{c} IS {'NOT ' if negate else ''}NULL"
        if vnode.type == "array":
            items = [x for x in vnode.named_children if x.type != "comment"]
            if any(x.type == "splat_argument" for x in items):
                return f"{c} {'NOT ' if negate else ''}IN ({mark(txt(vnode))})"
            has_nil = any(x.type == "nil" for x in items)
            vals = [self.value(x, ctx, enum) for x in items if x.type != "nil"]
            if not vals:
                p = f"{c} IS NULL" if has_nil else "1=0"
            elif len(vals) == 1:
                p = f"{c} = {vals[0]}"
            else:
                p = f"{c} IN ({', '.join(vals)})"
            if has_nil and vals:
                p = f"({p} OR {c} IS NULL)"
            return f"NOT ({p})" if negate else p
        if vnode.type == "range":
            kids = [k for k in vnode.children]
            op = next((txt(k) for k in kids if txt(k) in ("..", "...")), "..")
            named = vnode.named_children
            begin = vnode.child_by_field_name("begin")
            end = vnode.child_by_field_name("end")
            if begin is None and end is None and len(named) == 2:
                begin, end = named
            if begin is None and end is None and len(named) == 1:
                if kids and txt(kids[0]) in ("..", "..."):
                    end = named[0]
                else:
                    begin = named[0]
            parts = []
            if begin is not None and end is not None and op == "..":
                p = f"{c} BETWEEN {self.value(begin, ctx)} AND {self.value(end, ctx)}"
            else:
                if begin is not None:
                    parts.append(f"{c} >= {self.value(begin, ctx)}")
                if end is not None:
                    parts.append(f"{c} {'<' if op == '...' else '<='} {self.value(end, ctx)}")
                p = " AND ".join(parts) or "1=1"
            return f"NOT ({p})" if negate else p
        sub = self.subquery(vnode, ctx)
        if sub is not None:
            return f"{c} {'NOT ' if negate else ''}IN ({sub})"
        v = self.value(vnode, ctx, enum)
        if v.startswith("«") and (re.search(r"(?:ids|_ids|s)»$", v) or re.search(
                r"\.(?:map|filter_map|flat_map|pluck|ids|split|to_a|uniq|compact|keys|values|select|reject|collect)\b[^»]*»$", v)):
            return f"{c} {'NOT ' if negate else ''}IN ({v})"
        return f"{c} {'!=' if negate else '='} {v}"

    def subquery(self, node, ctx: Ctx) -> str | None:
        """`Account.where(...).select(:id)` used as a value: the subquery ActiveRecord nests."""
        if node is None or node.type != "call":
            return None
        steps = self.tr_steps(node)
        if steps is None:
            return None
        root, chain = steps
        m = self.root_model(root, ctx)
        if m is None:
            return None
        if any(s[1] in TERMINALS - {"ids"} for s in chain):
            return None
        q = self.start(m)
        try:
            self.apply(q, chain, ctx)
        except Untranslatable:
            return None
        if q.select is None:
            q.select = [self.col(q.table, "id")]
        return self.render_select(q)

    # -- conditions
    def hash_conditions(self, q: Q, model: Model, table: str, pairs, ctx: Ctx, negate: bool = False) -> list[str]:
        preds = []
        for p in pairs:
            if p.type == "hash_splat_argument":
                preds.append(mark(txt(p)))
                q.lower("medium")
                continue
            key = pair_key(p)
            v = pair_value(p)
            if key is None:
                k = p.child_by_field_name("key")
                preds.append(f"{mark(txt(k))} = {self.value(v, ctx)}")
                q.lower("low")
                q.notes.append("a condition's column is chosen at run time")
                continue
            if v is not None and v.type == "hash":
                a = self.models.assoc(model, key)
                sub_model = self.models.assoc_model(model, a) if a is not None and not a.polymorphic else None
                sub_table = self.models.table(sub_model) if sub_model is not None else key
                alias = q.joined.get(key, sub_table)
                inner = [x for x in v.named_children if x.type == "pair"]
                preds.extend(self.hash_conditions(q, sub_model or model, alias, inner, ctx, negate=False))
                if key not in q.joined and sub_table != q.table:
                    q.eager.append(key)
                continue
            if "." in key:
                t, c = key.split(".", 1)
                preds.append(self.predicate(t, c, v, ctx, None))
                continue
            a = self.models.assoc(model, key)
            if a is not None and a.kind == "belongs_to":
                fk = a.foreign_key or key + "_id"
                if a.polymorphic:
                    preds.append(f"{self.col(table, key + '_type')} = {mark(txt(v) + '.class')}")
                preds.append(self.predicate(table, fk, v, ctx, None))
                continue
            preds.append(self.predicate(table, key, v, ctx, model))
        if negate and preds:
            return [f"NOT ({' AND '.join(preds)})"] if len(preds) > 1 else [f"NOT ({preds[0]})" if not preds[0].startswith("NOT (") else preds[0][5:-1]]
        return preds

    def fragment(self, pos, pairs, ctx: Ctx, q: Q) -> str | None:
        """`where("a = ? AND b = :b", x, b: y)`, `where(["a = ?", x])`: the SQL fragment with its binds as values."""
        if not pos:
            return None
        first = pos[0]
        rest = pos[1:]
        if first.type == "array" and first.named_children:
            items = [x for x in first.named_children if x.type != "comment"]
            first, rest = items[0], items[1:]
            pairs = list(pairs) + [x for r in rest if r.type == "hash" for x in r.named_children if x.type == "pair"]
            pairs += [x for x in rest if x.type == "pair"]
            rest = [r for r in rest if r.type not in ("hash", "pair")]
        text = self.string_of(first, ctx)
        if text is None:
            return None
        binds = list(rest)
        named = {pair_key(p): pair_value(p) for p in pairs}

        def qmark(_m):
            if binds:
                return self.value(binds.pop(0), ctx)
            q.lower("medium")
            return "«?»"
        out = re.sub(r"\?", qmark, text)
        if named:
            def named_bind(m):
                k = m.group(1)
                return self.value(named[k], ctx) if k in named else m.group(0)
            out = re.sub(r"(?<!:):(\w+)", named_bind, out)
        return norm(out)

    def string_of(self, node, ctx: Ctx, depth: int = 0) -> str | None:
        """A string argument's text: literal, interpolated (parts as «expr»), heredoc, `Arel.sql(...)`, a constant or a
        local variable assigned one string."""
        if node is None or depth > 4:
            return None
        if node.type == "string":
            return interpolated(node)
        if node.type == "heredoc_beginning":
            body = self.tr.heredoc_body(node)
            return interpolated(body) if body is not None else None
        if node.type == "call":
            recv, meth, pos, _, _ = call_parts(node)
            if txt(recv) == "Arel" and meth == "sql" and pos:
                return self.string_of(pos[0], ctx, depth + 1)
            if meth in ("squish", "strip", "freeze", "dup", "chomp", "squish!") and recv is not None:
                s = self.string_of(recv, ctx, depth + 1)
                return norm(s) if s is not None else None
            if meth in ("sanitize_sql_array", "sanitize_sql", "sanitize_sql_for_conditions") and pos:
                # sanitize_sql_array([<<~SQL, a, b]): the statement with its `?` / `:name` binds as values
                first = pos[0].named_children[0] if pos[0].type == "array" and pos[0].named_children else pos[0]
                return self.string_of(first, ctx, depth + 1)
        if node.type == "identifier":
            bound = self.tr.local_value(node)
            if bound is not None:
                return self.string_of(bound, ctx, depth + 1)
        if node.type in ("constant", "scope_resolution"):
            bound = self.tr.constant_value(const_text(node), ctx.nesting)
            if bound is not None:
                return self.string_of(bound, ctx, depth + 1)
        return None

    # -- chain decomposition
    @staticmethod
    def tr_steps(node):
        """(root node, [(node, method, pos, pairs, block)]) of a call chain, innermost first."""
        steps = []
        n = node
        while n is not None and n.type == "call":
            recv, meth, pos, pairs, block = call_parts(n)
            steps.append((n, meth, pos, pairs, block))
            n = recv
        steps.reverse()
        return n, steps

    def root_model(self, root, ctx: Ctx) -> Model | None:
        ct = const_text(root)
        if ct is None:
            return None
        return self.models.model(ct, ctx.nesting)

    def start(self, m: Model, unscoped: bool = False) -> Q:
        q = Q(m, self.models.table(m))
        typ = self.models.sti_type(m)
        if typ:
            b = self.models.base(m)
            col = b.inheritance_column
            cols = self.models.columns(q.table)
            if cols is None or col in cols:
                subs = [x.name for x in self.models.by_name.values() if not x.is_module and x is not m
                        and self._descends(x, m)]
                names = [m.name] + sorted(subs)
                vals = ", ".join("'" + n + "'" for n in names)
                q.wheres.append(f"{self.col(q.table, col)} = {vals}" if len(names) == 1 else f"{self.col(q.table, col)} IN ({vals})")
        return q

    def _descends(self, x: Model, m: Model, depth: int = 0) -> bool:
        p = self.models.parent(x)
        if p is None or depth > 12:
            return False
        return p is m or self._descends(p, m, depth + 1)

    def apply_default(self, q: Q, ctx: Ctx) -> None:
        if q.unscoped or ctx.depth > SETTINGS["ar_max_inline_depth"]:
            return
        for body in self.models.default_scopes(q.model):
            self.inline(q, body, [], [], ctx)

    # -- applying query methods
    def apply(self, q: Q, steps, ctx: Ctx) -> str | None:
        """Apply the query methods of `steps` to q; returns the terminal method (or None when the chain ends as a
        relation). Raises Untranslatable when the chain reaches a method that ends ActiveRecord's part."""
        pending_not = False
        for i, (node, meth, pos, pairs, block) in enumerate(steps):
            if meth == "where" and not pos and not pairs:
                pending_not = True if i + 1 < len(steps) and steps[i + 1][1] in ("not", "missing", "associated") else pending_not
                continue
            if meth == "not":
                self.where(q, pos, pairs, ctx, negate=True)
                pending_not = False
                continue
            if meth in ("missing", "associated") and pending_not is not None:
                for p in pos:
                    name = symbol_name(p)
                    a = self.models.assoc(q.model, name) if name else None
                    if a is None:
                        continue
                    alias, tm = self.join(q, q.model, q.table, name, left=True)
                    if alias:
                        q.wheres.append(f"{self.col(alias, 'id')} IS {'' if meth == 'missing' else 'NOT '}NULL")
                continue
            if meth in ("where", "rewhere", "and"):
                self.where(q, pos, pairs, ctx)
            elif meth == "or":
                q.wheres = [f"({' AND '.join(q.wheres) or '1=1'}) OR {mark(txt(pos[0]) if pos else 'or')}"] if q.wheres else q.wheres
                q.lower("low")
                q.notes.append("`.or` relation is read as a run-time part")
            elif meth in ("joins", "left_joins", "left_outer_joins", "eager_load"):
                self.joins(q, pos, pairs, ctx, left=meth != "joins")
            elif meth in ("includes", "preload"):
                for path in self.assoc_paths(pos, pairs):
                    q.preloads.append(path)
            elif meth == "references":
                q.eager.extend(n for n in (symbol_name(p) for p in pos) if n)
            elif meth in ("order", "reorder", "in_order_of"):
                if meth == "reorder":
                    q.order = []
                self.order(q, pos, pairs, ctx)
            elif meth == "limit":
                q.limit = self.value(pos[0], ctx) if pos else None
            elif meth == "offset":
                q.offset = self.value(pos[0], ctx) if pos else None
            elif meth == "page":
                size = q.limit or str(SETTINGS["ar_page_size"])
                q.limit = size
                q.offset = mark(f"({txt(pos[0]) if pos else 'page'} - 1) * {size}")
            elif meth == "per":
                q.limit = self.value(pos[0], ctx) if pos else q.limit
            elif meth in ("select", "reselect") and block is None:
                cols = self.columns(q, pos, ctx)
                if cols:
                    q.select = cols if meth == "reselect" or q.select is None else q.select + cols
            elif meth in ("distinct", "uniq"):
                q.distinct = True
            elif meth in ("group", "regroup"):
                q.group = [] if meth == "regroup" else q.group
                q.group.extend(self.columns(q, pos, ctx))
            elif meth == "having":
                f = self.fragment(pos, pairs, ctx, q)
                if f:
                    q.having.append(f)
            elif meth == "lock":
                q.lock = True
            elif meth == "unscoped":
                q.unscoped = True
                q.wheres = [w for w in q.wheres if "_default_" not in w]
            elif meth == "none":
                q.none = True
            elif meth == "from":
                s = self.string_of(pos[0], ctx) if pos else None
                q.from_ = s if s is not None else (self.subquery(pos[0], ctx) if pos else None)
                if q.from_ is None:
                    q.from_ = mark(txt(pos[0]) if pos else "from")
                elif not s:
                    q.from_ = f"({q.from_}) {self.q(q.table)}"
            elif meth == "merge":
                self.merge(q, pos, ctx)
            elif meth in ("all", "readonly", "strict_loading", "extending", "annotate", "optimizer_hints", "load_async",
                          "cache", "includes_values", "create_with", "unscope", "except", "only", "with", "distinct_on",
                          "excluding", "without", "invert_where", "uncached"):
                if meth in ("excluding", "without") and pos:
                    q.wheres.append(f"{self.col(q.table, 'id')} NOT IN ({', '.join(mark(txt(p) + '.id') for p in pos)})")
                continue
            elif meth in TERMINALS:
                return meth
            else:
                if not self.named_scope(q, meth, pos, pairs, ctx):
                    raise Untranslatable(meth)
        return None

    def where(self, q: Q, pos, pairs, ctx: Ctx, negate: bool = False) -> None:
        preds = []
        if pairs:
            preds.extend(self.hash_conditions(q, q.model, q.table, pairs, ctx, negate))
        if pos:
            first = pos[0]
            if first.type == "hash":
                inner = [x for x in first.named_children if x.type in ("pair", "hash_splat_argument")]
                preds.extend(self.hash_conditions(q, q.model, q.table, inner, ctx, negate))
            else:
                f = self.fragment(pos, pairs if not preds else [], ctx, q)
                if f is not None:
                    preds.append(f"NOT ({f})" if negate else f"({f})")
                elif not pairs:
                    sub = self.arel(first, q, ctx) if first.type in ("call", "element_reference") else None
                    if sub is None and first.type == "call":
                        sub = self.relation_conditions(first, ctx)
                    if sub:
                        preds.append(f"NOT ({sub})" if negate else sub)
                    else:
                        preds.append(mark(txt(first)))
                        q.lower("medium")
                        q.notes.append("a condition is built at run time")
        q.wheres.extend(preds)

    def relation_conditions(self, node, ctx: Ctx) -> str | None:
        root, steps = self.tr_steps(node)
        m = self.root_model(root, ctx)
        if m is None:
            return None
        sub = self.start(m)
        try:
            self.apply(sub, steps, ctx)
        except Untranslatable:
            return None
        return " AND ".join(sub.wheres) if sub.wheres else None

    def merge(self, q: Q, pos, ctx: Ctx) -> None:
        if not pos:
            return
        node = pos[0]
        if node.type == "call" or const_text(node):
            root, steps = self.tr_steps(node) if node.type == "call" else (node, [])
            m = self.root_model(root, ctx)
            if m is not None:
                sub = self.start(m)
                sub.joined = dict(q.joined)
                try:
                    self.apply(sub, steps, ctx)
                    q.wheres.extend(sub.wheres)
                    q.order.extend(sub.order)
                    for j in sub.joins:
                        if j not in q.joins:
                            q.joins.append(j)
                    return
                except Untranslatable:
                    pass
        q.wheres.append(mark("merge(" + txt(node) + ")"))
        q.lower("low")
        q.notes.append("`.merge` of a relation built at run time")

    def named_scope(self, q: Q, meth: str, pos, pairs, ctx: Ctx) -> bool:
        """A scope, an enum scope or a single-expression class method of the model, inlined."""
        if meth.endswith(("=", "!")) and meth not in ("find_by!",):
            return False
        owner, es = self.models.find(q.model, "enum_scopes", meth)
        if es is not None:
            col, stored, negated = es
            q.wheres.append(f"{self.col(q.table, col)} {'!=' if negated else '='} {stored}")
            return True
        discard = self.models.discard(q.model)
        if discard and meth in ("kept", "undiscarded", "discarded", "with_discarded"):
            cond = f"{self.col(q.table, discard)} IS NULL"
            q.wheres = [w for w in q.wheres if w not in (cond, cond.replace("IS NULL", "IS NOT NULL"))]
            if meth != "with_discarded":
                q.wheres.append(cond if meth != "discarded" else cond.replace("IS NULL", "IS NOT NULL"))
            return True
        owner, sc = self.models.find(q.model, "scopes", meth)
        if sc is None:
            owner, sc = self.models.find(q.model, "class_methods", meth)
            if sc is not None and (sc[1] is None or not self._chainish(sc[1])):
                sc = None
                q.wheres.append(mark(f"{q.model.name.split('::')[-1]}.{meth}"))
                q.lower("low")
                q.notes.append(f"class method `{meth}` is not a single query expression: its conditions are a run-time part")
                return True
        if sc is None:
            if meth.rstrip("!") == "find_by_token_for":
                # Rails generates_token_for: the signed token is checked in Ruby, then the record is read by its key
                q.wheres.append(f"{self.col(q.table, 'id')} = «id from the signed token»")
                q.limit = "1"
                return True
            if meth.startswith(("find_by_", "find_all_by_")):    # dynamic finders
                cols = meth.split("_by_", 1)[1].rstrip("!").split("_and_")
                known = self.models.columns(q.table)
                if known is not None and not set(cols) <= set(known):
                    # not a finder on columns the table has (a method a library or concern adds): not read as one
                    return False
                for c, v in zip(cols, pos):
                    q.wheres.append(self.predicate(q.table, c, v, ctx, q.model))
                q.limit = "1" if meth.startswith("find_by_") else q.limit
                return True
            return False
        params, body = sc
        if body is None or ctx.depth >= SETTINGS["ar_max_inline_depth"]:
            q.wheres.append(mark(f"{meth}"))
            q.lower("low")
            q.notes.append(f"scope `{meth}` is not read (not a single expression)")
            return True
        self.inline(q, body, params, list(pos) + ([None] if False else []), ctx, owner=owner)
        return True

    @staticmethod
    def _chainish(node) -> bool:
        n = node
        while n is not None and n.type == "call":
            n = n.child_by_field_name("receiver")
        return n is None or n.type in ("self", "constant", "scope_resolution")

    def inline(self, q: Q, body, params: list[str], args, ctx: Ctx, owner: Model | None = None) -> None:
        env = {p: (args[i] if i < len(args) else None) for i, p in enumerate(params) if p}
        sub_ctx = Ctx(self, ctx.rel, (owner or q.model).name.split("::"), {**ctx.env, **env}, ctx.depth + 1)
        if body.type == "call" or body.type in ("identifier",):
            root, steps = self.tr_steps(body) if body.type == "call" else (None, [(body, txt(body), [], [], None)])
            if root is not None and root.type == "identifier" and txt(root) not in sub_ctx.env:
                # `where.not(...)`, `published.where(...)`: a bare method name is a call on the implicit receiver
                steps = [(root, txt(root), [], [], None)] + list(steps)
                root = None
            if root is not None and root.type not in ("self",):
                m = self.root_model(root, sub_ctx)
                if m is None:
                    raise Untranslatable("scope body")
                if m is not q.model:
                    # `scope :x, -> { Other.where(...) }` returns another model's relation: not inlined
                    raise Untranslatable("scope of another model")
            term = self.apply(q, steps, sub_ctx)
            if term is not None:
                raise Untranslatable(term)
            return
        if body.type in ("if_modifier", "unless_modifier", "conditional", "if", "unless"):
            q.wheres.append(mark(txt(body)))
            q.lower("low")
            q.notes.append("a scope chooses its conditions at run time")
            return
        raise Untranslatable("scope body")

    # -- Arel
    ARELOPS = {"eq": "=", "not_eq": "!=", "gt": ">", "gteq": ">=", "lt": "<", "lteq": "<="}

    def arel(self, node, q: Q, ctx: Ctx, depth: int = 0) -> str | None:
        """An Arel expression (`arel_table[:c].eq(v)`, `.matches`, `.in`, `.lower`, `.desc`, `.or`, `Arel.sql`, `Arel.star`)
        as SQL; None when the node is not one."""
        if node is None or depth > 12:
            return None
        if node.type == "parenthesized_statements" and len(node.named_children) == 1:
            return self.arel(node.named_children[0], q, ctx, depth + 1)
        if node.type == "element_reference":
            obj = node.child_by_field_name("object")
            idx = [c for c in node.named_children if c is not obj and c.id != (obj.id if obj is not None else -1)]
            name = symbol_name(idx[0]) if idx else None
            if obj is None or name is None:
                return None
            ot = txt(obj)
            if ot == "arel_table":
                return self.col(q.table, name)
            m = re.fullmatch(r"([\w:]+)\.arel_table", ot)
            if m:
                mm = self.models.model(m.group(1), ctx.nesting)
                return self.col(self.models.table(mm) if mm else underscore(m.group(1)), name)
            return None
        if node.type != "call":
            return None
        recv, meth, pos, pairs, _ = call_parts(node)
        rt = txt(recv) if recv is not None else ""
        if rt == "Arel":
            if meth == "star":
                return "*"
            if meth == "sql" and pos:
                s = self.string_of(pos[0], ctx)
                return norm(s) if s is not None else None
            return None
        if recv is None:
            return None
        base = self.arel(recv, q, ctx, depth + 1)
        if base is None:
            return None

        def val(n):
            a = self.arel(n, q, ctx, depth + 1) if n is not None and n.type in ("call", "element_reference") else None
            return a if a is not None else self.value(n, ctx)
        if meth in self.ARELOPS and pos:
            if pos[0].type == "nil":
                return f"{base} IS {'NOT ' if meth == 'not_eq' else ''}NULL"
            return f"{base} {self.ARELOPS[meth]} {val(pos[0])}"
        if meth in ("in", "not_in") and pos:
            p0 = pos[0]
            sub = self.subquery(p0, ctx) if p0.type == "call" else None
            inner = sub if sub is not None else (", ".join(self.value(x, ctx) for x in p0.named_children) if p0.type == "array"
                                                 else self.value(p0, ctx))
            return f"{base} {'NOT ' if meth == 'not_in' else ''}IN ({inner})"
        if meth in ("matches", "does_not_match") and pos:
            sensitive = len(pos) > 2 and txt(pos[2]) == "true"
            op = "LIKE" if sensitive or self.engine not in ("postgres", "") else "ILIKE"
            return f"{base} {'NOT ' if meth == 'does_not_match' else ''}{op} {self.value(pos[0], ctx)}"
        if meth in ("lower", "upper"):
            return f"{meth.upper()}({base})"
        if meth in ("asc", "desc"):
            return f"{base} {meth.upper()}"
        if meth in ("count", "sum", "maximum", "minimum", "average"):
            fn = {"count": "COUNT", "sum": "SUM", "maximum": "MAX", "minimum": "MIN", "average": "AVG"}[meth]
            return f"{fn}({'DISTINCT ' if pos and txt(pos[0]) == 'true' else ''}{base})"
        if meth in ("or", "and") and pos:
            other = self.arel(pos[0], q, ctx, depth + 1)
            return None if other is None else f"({base} {meth.upper()} {other})"
        if meth == "not" and not pos:
            return f"NOT ({base})"
        if meth == "nulls_last":
            return f"{base} NULLS LAST"
        if meth == "nulls_first":
            return f"{base} NULLS FIRST"
        return None

    # -- joins
    def assoc_paths(self, pos, pairs, prefix: list[str] | None = None) -> list[list[str]]:
        prefix = prefix or []
        out = []
        for p in pos:
            name = symbol_name(p)
            if name:
                out.append(prefix + [name])
            elif p.type == "array":
                out.extend(self.assoc_paths([x for x in p.named_children if x.type != "pair"],
                                            [x for x in p.named_children if x.type == "pair"], prefix))
            elif p.type == "hash":
                out.extend(self.assoc_paths([], [x for x in p.named_children if x.type == "pair"], prefix))
        for pr in pairs:
            k = pair_key(pr)
            if not k:
                continue
            out.append(prefix + [k])
            v = pair_value(pr)
            if v is not None:
                out.extend(self.assoc_paths([v] if v.type != "hash" else [], [x for x in v.named_children if x.type == "pair"]
                                            if v.type == "hash" else [], prefix + [k]))
        return out

    def joins(self, q: Q, pos, pairs, ctx: Ctx, left: bool) -> None:
        for p in pos:
            s = self.string_of(p, ctx)
            if s is not None:
                q.joins.append(norm(s))
                continue
        paths = self.assoc_paths([p for p in pos if symbol_name(p) or p.type in ("array", "hash")], pairs)
        for path in paths:
            m, t = q.model, q.table
            key = ""
            for name in path:
                key = key + "." + name if key else name
                if key in q.joined:
                    a = self.models.assoc(m, name)
                    m = self.models.assoc_model(m, a) if a else m
                    t = q.joined[key]
                    continue
                alias, tm = self.join(q, m, t, name, left, key=key)
                if alias is None:
                    break
                m, t = tm, alias

    def join(self, q: Q, m: Model, table: str, name: str, left: bool, key: str | None = None):
        a = self.models.assoc(m, name)
        if a is None:
            q.joins.append(mark(f"joins({name})"))
            q.lower("low")
            q.notes.append(f"association `{name}` is not declared on {m.name}")
            return None, None
        kw = "LEFT OUTER JOIN" if left else "INNER JOIN"
        if a.through:
            th = self.models.assoc(m, a.through)
            if th is None:
                return None, None
            alias1, tm1 = self.join(q, m, table, a.through, left, key=(key or name) + "@through")
            if alias1 is None:
                return None, None
            src = a.source or name
            tm1a = self.models.assoc(tm1, src) or self.models.assoc(tm1, singularize(src)) or self.models.assoc(tm1, pluralize(src))
            if tm1a is None:
                return None, None
            return self.join(q, tm1, alias1, tm1a.name, left, key=key or name)
        if a.polymorphic:
            q.joins.append(mark(f"joins({name})"))
            q.lower("low")
            q.notes.append(f"polymorphic association `{name}`: its table is known at run time")
            return None, None
        target = self.models.assoc_model(m, a)
        if target is None:
            return None, None
        tt = self.models.table(target)
        alias = tt
        used = {q.table} | set(q.joined.values())
        if alias in used:
            alias = f"{name}_{tt}"
        on_as = f" AS {self.q(alias)}" if alias != tt else ""
        if a.kind == "belongs_to":
            fk = a.foreign_key or name + "_id"
            on = f"{self.col(alias, a.primary_key or 'id')} = {self.col(table, fk)}"
        elif a.kind == "habtm":
            q.joins.append(mark(f"joins({name})"))
            q.lower("low")
            return None, None
        else:
            if a.as_:
                fk = a.foreign_key or a.as_ + "_id"
                on = f"{self.col(alias, fk)} = {self.col(table, 'id')} AND {self.col(alias, a.as_ + '_type')} = '{self.models.base(m).name}'"
            else:
                fk = a.foreign_key or underscore(self.models.base(m).name.split("::")[-1]) + "_id"
                on = f"{self.col(alias, fk)} = {self.col(table, a.primary_key or 'id')}"
        typ = self.models.sti_type(target)
        if typ:
            on += f" AND {self.col(alias, self.models.base(target).inheritance_column)} = '{typ}'"
        q.joins.append(f"{kw} {self.q(tt)}{on_as} ON {on}")
        q.joined[key or name] = alias
        return alias, target

    # -- order / columns
    def order(self, q: Q, pos, pairs, ctx: Ctx) -> None:
        for p in pos:
            name = symbol_name(p) if p.type in ("simple_symbol", "delimited_symbol") else None
            if name:
                q.order.append(f"{self.col(q.table, name)} ASC")
                continue
            s = self.string_of(p, ctx)
            if s is not None:
                q.order.append(norm(s))
                continue
            if p.type in ("call", "element_reference"):
                a = self.arel(p, q, ctx)       # `arel_table[:id].desc`
                if a is not None:
                    q.order.append(a)
                    continue
            q.order.append(mark(txt(p)))
            q.lower("medium")
        for pr in pairs:
            k, v = pair_key(pr), pair_value(pr)
            if not k:
                continue
            d = (symbol_name(v) or "asc") if v is not None else "asc"
            if v is not None and v.type == "hash":
                for inner in v.named_children:
                    if inner.type == "pair":
                        ik, iv = pair_key(inner), pair_value(inner)
                        tbl = q.joined.get(k, k)
                        q.order.append(f"{self.col(tbl, ik)} {(symbol_name(iv) or 'asc').upper()}")
                continue
            if d.lower() not in ("asc", "desc"):
                q.order.append(f"{self.col(q.table, k)} {mark(txt(v))}")
                continue
            q.order.append(f"{self.col(q.table, k)} {d.upper()}")

    def columns(self, q: Q, pos, ctx: Ctx) -> list[str]:
        out = []
        for p in pos:
            name = symbol_name(p) if p.type in ("simple_symbol", "delimited_symbol") else None
            if name:
                out.append(self.col(q.table, name))
                continue
            s = self.string_of(p, ctx)
            if s is not None:
                out.append(norm(s))
                continue
            if p.type == "array":
                out.extend(self.columns(q, list(p.named_children), ctx))
                continue
            if p.type in ("call", "element_reference"):
                a = self.arel(p, q, ctx)
                if a is not None:
                    out.append(a)
                    continue
            if p.type == "splat_argument" or p.type == "identifier":
                out.append(mark(txt(p)))
                q.lower("medium")
                continue
            out.append(mark(txt(p)))
        return out

    # -- rendering
    def from_clause(self, q: Q) -> str:
        if q.from_:
            return "FROM " + q.from_
        return "FROM " + self.q(q.table)

    def where_clause(self, q: Q) -> str:
        return (" WHERE " + " AND ".join(q.wheres)) if q.wheres else ""

    def body(self, q: Q, order: bool = True, limit: bool = True) -> str:
        s = self.from_clause(q)
        if q.joins:
            s += " " + " ".join(q.joins)
        s += self.where_clause(q)
        if q.group:
            s += " GROUP BY " + ", ".join(q.group)
        if q.having:
            s += " HAVING " + " AND ".join(q.having)
        if order and q.order:
            s += " ORDER BY " + ", ".join(q.order)
        if limit and q.limit is not None:
            s += " LIMIT " + q.limit
        if limit and q.offset is not None:
            s += " OFFSET " + q.offset
        if q.lock:
            s += " FOR UPDATE"
        return s

    def render_select(self, q: Q, cols: list[str] | None = None) -> str:
        cols = cols or q.select or [self.q(q.table) + ".*"]
        return "SELECT " + ("DISTINCT " if q.distinct else "") + ", ".join(cols) + " " + self.body(q)

    def eager_joins(self, q: Q) -> None:
        """includes(...) whose table a condition names: ActiveRecord loads it with a LEFT OUTER JOIN."""
        if not q.eager:
            return
        keep = []
        for path in q.preloads:
            if path and path[0] in q.eager:
                m, t, key = q.model, q.table, ""
                for name in path:
                    key = key + "." + name if key else name
                    if key in q.joined:
                        a = self.models.assoc(m, name)
                        m = self.models.assoc_model(m, a) if a else m
                        t = q.joined[key]
                        continue
                    alias, tm = self.join(q, m, t, name, left=True, key=key)
                    if alias is None:
                        break
                    m, t = tm, alias
            else:
                keep.append(path)
        q.preloads = keep

    def preload_statements(self, q: Q) -> list[tuple[str, str, str]]:
        """One statement per association level that includes/preload loads after the main one."""
        out = []
        seen = set()
        for path in q.preloads:
            m = q.model
            for depth, name in enumerate(path):
                if depth >= SETTINGS["ar_max_preload_depth"]:
                    break
                a = self.models.assoc(m, name)
                if a is None or a.polymorphic or a.kind == "habtm":
                    break
                key = ".".join(path[: depth + 1])
                if a.through:
                    break
                target = self.models.assoc_model(m, a)
                if target is None:
                    break
                tt = self.models.table(target)
                if a.kind == "belongs_to":
                    cond = f"{self.col(tt, a.primary_key or 'id')} IN («{name}_ids»)"
                elif a.as_:
                    cond = f"{self.col(tt, a.as_ + '_type')} = '{self.models.base(m).name}' AND {self.col(tt, a.foreign_key or a.as_ + '_id')} IN («owner_ids»)"
                else:
                    fk = a.foreign_key or underscore(self.models.base(m).name.split("::")[-1]) + "_id"
                    cond = f"{self.col(tt, fk)} IN («owner_ids»)"
                sub = self.start(target)
                sub.wheres.append(cond)
                for body in self.models.default_scopes(target):
                    try:
                        self.inline(sub, body, [], [], Ctx(self, "", target.name.split("::")))
                    except Untranslatable:
                        pass
                if key not in seen:
                    seen.add(key)
                    out.append((self.render_select(sub), "select", f"preload of `{key}` ({tt})"))
                m = target
        return out

    def timestamps(self, table: str) -> list[str]:
        cols = self.models.columns(table)
        if cols is None:
            return []
        return [c for c in ("created_at", "updated_at") if c in cols]

    def assignments(self, q: Q, model: Model, pairs, ctx: Ctx) -> list[tuple[str, str]]:
        out = []
        for p in pairs:
            if p.type == "hash_splat_argument":
                out.append((mark(txt(p)), mark(txt(p))))
                continue
            k = pair_key(p)
            v = pair_value(p)
            if k is None:
                continue
            a = self.models.assoc(model, k)
            if a is not None and a.kind == "belongs_to":
                fk = a.foreign_key or k + "_id"
                if a.polymorphic:
                    out.append((k + "_type", mark(txt(v) + ".class")))
                out.append((fk, mark(txt(v) + ".id") if v is not None and v.type not in ("nil",) else "NULL"))
                continue
            out.append((k, self.value(v, ctx, self.models.enum_of(model, k))))
        return out

    def hash_pairs(self, pos, pairs):
        if pairs:
            return pairs, False
        if pos and pos[0].type == "hash":
            return [x for x in pos[0].named_children if x.type in ("pair", "hash_splat_argument")], False
        return [], bool(pos)

    def insert(self, q: Q, pos, pairs, ctx: Ctx) -> tuple[str, bool]:
        hp, unknown = self.hash_pairs(pos, pairs)
        cols = self.assignments(q, q.model, hp, ctx)
        typ = self.models.sti_type(q.model)
        if typ:
            cols.insert(0, (self.models.base(q.model).inheritance_column, f"'{typ}'"))
        # attributes the chain's hash conditions set (`Status.where(account: a).create(...)`)
        names = [c for c, _ in cols]
        ts = [c for c in self.timestamps(q.table) if c not in names]
        if unknown or not cols:
            q.lower("medium")
            q.notes.append("the attributes are set at run time")
            body = f"INSERT INTO {self.q(q.table)} ({mark('attribute_names')}) VALUES ({mark(txt(pos[0]) if pos else 'attributes')})"
        else:
            body = (f"INSERT INTO {self.q(q.table)} (" + ", ".join(self.q(c) for c, _ in cols) + "".join(", " + self.q(c) for c in ts)
                    + ") VALUES (" + ", ".join(v for _, v in cols) + "".join(", «now»" for _ in ts) + ")")
        if self.engine in ("postgres", ""):
            body += f" RETURNING {self.q('id')}"
        return body, unknown

    def insert_all(self, q: Q, meth: str, pos, pairs, ctx: Ctx) -> str:
        rows = pos[0] if pos else None
        cols: list[str] = []
        if rows is not None and rows.type == "array":
            first = next((x for x in rows.named_children if x.type == "hash"), None)
            if first is not None:
                cols = [c for c, _ in self.assignments(q, q.model, [x for x in first.named_children if x.type == "pair"], ctx)]
        opts = {pair_key(p): pair_value(p) for p in pairs}
        if cols:
            ts = [c for c in self.timestamps(q.table) if c not in cols]
            cols = cols + ts
            head = f"INSERT INTO {self.q(q.table)} (" + ", ".join(self.q(c) for c in cols) + ") VALUES (" + ", ".join("«row»" for _ in cols) + ")"
        else:
            q.lower("medium")
            q.notes.append("the inserted columns are known at run time")
            head = f"INSERT INTO {self.q(q.table)} ({mark('columns')}) VALUES ({mark(txt(rows) if rows is not None else 'rows')})"
        if meth.startswith("upsert"):
            ub = opts.get("unique_by")
            keys = [symbol_name(x) for x in (ub.named_children if ub is not None and ub.type == "array" else [ub])] if ub is not None else ["id"]
            keys = [k for k in keys if k] or ["id"]
            upd = [c for c in cols if c not in keys and c != "created_at"] if cols else []
            if upd:
                head += f" ON CONFLICT ({', '.join(self.q(k) for k in keys)}) DO UPDATE SET " + ", ".join(
                    f"{self.q(c)} = excluded.{self.q(c)}" for c in upd)
            else:
                head += f" ON CONFLICT ({', '.join(self.q(k) for k in keys)}) DO NOTHING"
        elif not meth.endswith("!"):
            head += " ON CONFLICT DO NOTHING"
        if self.engine in ("postgres", ""):
            head += f" RETURNING {self.q('id')}"
        return head

    def update(self, q: Q, sets: list[tuple[str, str]] | None, raw: str | None) -> str:
        if raw is not None:
            set_sql = raw
        else:
            set_sql = ", ".join(f"{self.q(c) if not c.startswith('«') else c} = {v}" for c, v in (sets or []))
        if q.joins or q.limit is not None or q.order and q.limit is not None:
            inner = self.render_select(q, [self.col(q.table, "id")])
            return f"UPDATE {self.q(q.table)} SET {set_sql} WHERE {self.col(q.table, 'id')} IN ({inner})"
        return f"UPDATE {self.q(q.table)} SET {set_sql}{self.where_clause(q)}"

    def delete(self, q: Q) -> str:
        if q.joins or q.limit is not None:
            inner = self.render_select(q, [self.col(q.table, "id")])
            return f"DELETE FROM {self.q(q.table)} WHERE {self.col(q.table, 'id')} IN ({inner})"
        return f"DELETE FROM {self.q(q.table)}{self.where_clause(q)}"

    def terminal(self, q: Q, meth: str, pos, pairs, block, ctx: Ctx, rest) -> list[tuple[str, str, str]]:
        """(sql, operation, note) for the statement(s) the terminal method sends."""
        t = q.table
        out: list[tuple[str, str, str]] = []
        idc = self.col(t, "id")
        if meth in ("find", "find!"):
            if len(pos) == 1 and pos[0].type != "array" and not (pos[0].type == "splat_argument"):
                q.wheres.append(f"{idc} = {self.value(pos[0], ctx)}")
                q.limit = "1"
            elif pos:
                vals = [self.value(p, ctx) for p in (pos[0].named_children if pos[0].type == "array" else pos)]
                q.wheres.append(f"{idc} IN ({', '.join(vals)})")
            elif block is not None:
                pass
            out.append((self.render_select(q), "select", ""))
        elif meth in ("find_by", "find_by!", "find_sole_by"):
            self.where(q, pos, pairs, ctx)
            q.limit = "1" if meth != "find_sole_by" else "2"
            out.append((self.render_select(q), "select", ""))
        elif meth in ("first", "first!", "last", "last!", "take", "take!", "sole", "second", "third"):
            n = self.value(pos[0], ctx) if pos else "1"
            if meth.startswith("first") and not q.order:
                q.order = [f"{idc} ASC"]
            if meth.startswith("last"):
                q.order = [self._reverse(o) for o in q.order] if q.order else [f"{idc} DESC"]
            q.limit = {"sole": "2"}.get(meth, n)
            if meth in ("second", "third"):
                q.order = q.order or [f"{idc} ASC"]
                q.offset = {"second": "1", "third": "2"}[meth]
            out.append((self.render_select(q), "select", ""))
        elif meth in ("count", "size", "sum", "maximum", "minimum", "average", "calculate"):
            fn = {"count": "COUNT", "size": "COUNT", "sum": "SUM", "maximum": "MAX", "minimum": "MIN", "average": "AVG"}.get(meth)
            args = pos
            if meth == "calculate" and pos:
                fn = {"count": "COUNT", "sum": "SUM", "maximum": "MAX", "minimum": "MIN", "average": "AVG"}.get(symbol_name(pos[0]) or "", "COUNT")
                args = pos[1:]
            if block is not None:
                out.append((self.render_select(q), "select", "the block counts in Ruby: every row is loaded"))
            else:
                if args:
                    name = symbol_name(args[0]) if args[0].type in ("simple_symbol",) else None
                    s = self.string_of(args[0], ctx) if name is None else None
                    arg = self.col(t, name) if name else (norm(s) if s else mark(txt(args[0])))
                else:
                    arg = "*" if not q.select or len(q.select) != 1 else q.select[0]
                if q.distinct and arg != "*":
                    arg = "DISTINCT " + arg
                elif q.distinct and arg == "*":
                    arg = "DISTINCT " + idc
                cols = [f"{fn}({arg})"]
                if q.group:
                    cols = [f"{fn}({arg}) AS {fn.lower()}_{('id' if arg == '*' else 'value')}"] + q.group
                order_keep = bool(q.group)
                qq = q.copy()
                qq.distinct = False
                if not order_keep:
                    qq.order = []
                if qq.limit is not None and not q.group:
                    inner = self.render_select(q, [q.select[0]] if q.select else ["1 AS one"])
                    out.append((f"SELECT {fn}({'*' if fn == 'COUNT' else 'subquery_for_count.*'}) FROM ({inner}) subquery_for_count", "select", ""))
                else:
                    out.append(("SELECT " + ", ".join(cols) + " " + self.body(qq), "select", ""))
        elif meth in ("pluck", "pick", "ids"):
            cols = [idc] if meth == "ids" else self.columns(q, pos, ctx)
            if meth == "pick":
                q.limit = "1"
            out.append((self.render_select(q, cols or [idc]), "select", ""))
        elif meth in ("exists?", "any?", "many?", "none?", "empty?", "present?", "blank?", "one?"):
            if meth == "exists?" and pos:
                if pos[0].type == "hash" or pairs:
                    self.where(q, pos, pairs, ctx)
                else:
                    q.wheres.append(f"{idc} = {self.value(pos[0], ctx)}")
            elif meth == "exists?" and pairs:
                self.where(q, [], pairs, ctx)
            if block is not None:
                out.append((self.render_select(q), "select", "the block tests rows in Ruby: every row is loaded"))
            elif meth in ("many?", "one?"):
                qq = q.copy()
                qq.order = []
                out.append(("SELECT COUNT(*) " + self.body(qq), "select", ""))
            else:
                qq = q.copy()
                qq.order = []
                qq.limit = "1"
                qq.offset = None
                out.append(("SELECT 1 AS one " + self.body(qq), "select", ""))
        elif meth in ("find_each", "find_in_batches", "in_batches", "pluck_each"):
            opts = {pair_key(p): pair_value(p) for p in pairs}
            size = opts.get("batch_size") or opts.get("of")
            q.order = [f"{idc} ASC"] if not (opts.get("order") is not None and symbol_name(opts["order"]) == "desc") else [f"{idc} DESC"]
            q.limit = self.value(size, ctx) if size is not None else str(SETTINGS["ar_batch_size"])
            if opts.get("start") is not None:
                q.wheres.append(f"{idc} >= {self.value(opts['start'], ctx)}")
            if opts.get("finish") is not None:
                q.wheres.append(f"{idc} <= {self.value(opts['finish'], ctx)}")
            nxt = rest[0][1] if rest else ""
            if meth == "in_batches" and nxt in ("delete_all", "update_all", "destroy_all", "each_record", "pluck", "touch_all"):
                ids_q = q.copy()
                out.append((self.render_select(ids_q, [idc]), "select", "batch of ids (later batches add id > «last id»)"))
                bq = q.copy()
                bq.order, bq.limit = [], None
                bq.wheres = bq.wheres + [f"{idc} IN («batch_ids»)"]
                _, rm, rpos, rpairs, _ = rest[0]
                if rm == "delete_all":
                    out.append((self.delete(bq), "delete", "per batch"))
                elif rm == "update_all":
                    sets, raw = self.set_args(bq, rpos, rpairs, ctx)
                    out.append((self.update(bq, sets, raw), "update", "per batch"))
                elif rm == "destroy_all":
                    out.append((self.render_select(bq), "select", "per batch, then one DELETE per row"))
                    out.append((f"DELETE FROM {self.q(t)} WHERE {idc} = «record.id»", "delete", "one per row"))
                return out
            out.append((self.render_select(q), "select", "first batch; later batches add id > «last id»"))
        elif meth in ("update_all", "touch_all"):
            if meth == "touch_all":
                sets, raw = [("updated_at", "«now»")], None
            else:
                sets, raw = self.set_args(q, pos, pairs, ctx)
            out.append((self.update(q, sets, raw), "update", ""))
        elif meth in ("delete_all", "delete_by"):
            if meth == "delete_by":
                self.where(q, pos, pairs, ctx)
            out.append((self.delete(q), "delete", ""))
        elif meth in ("destroy_all", "destroy_by"):
            if meth == "destroy_by":
                self.where(q, pos, pairs, ctx)
            out.append((self.render_select(q), "select", "destroy loads the rows, then deletes each (callbacks)"))
            out.append((f"DELETE FROM {self.q(t)} WHERE {idc} = «record.id»", "delete", "one per row"))
        elif meth in ("create", "create!", "insert", "insert!", "first_or_create", "first_or_create!"):
            # `where(a: x).create(...)` sets the conditions' attributes too
            extra = self.where_attrs(q)
            if meth.startswith("first_or"):
                qq = q.copy()
                qq.order, qq.limit = qq.order or [f"{idc} ASC"], "1"
                out.append((self.render_select(qq), "select", ""))
            body, _ = self.insert(q, pos, list(pairs) + [], ctx)
            if extra and not pos:
                body = self._add_insert_cols(body, extra)
            out.append((body, "insert", ""))
        elif meth in ("insert_all", "insert_all!", "upsert_all", "upsert"):
            if meth == "upsert":
                hp, _ = self.hash_pairs(pos, [])
                cols = [c for c, _ in self.assignments(q, q.model, hp, ctx)]
                opts = {pair_key(p): pair_value(p) for p in pairs}
                ub = opts.get("unique_by")
                keys = [symbol_name(ub)] if ub is not None and symbol_name(ub) else ["id"]
                if cols:
                    cols = cols + [c for c in self.timestamps(t) if c not in cols]
                    body = f"INSERT INTO {self.q(t)} (" + ", ".join(self.q(c) for c in cols) + ") VALUES (" + ", ".join("«row»" for _ in cols) + ")"
                    upd = [c for c in cols if c not in keys and c != "created_at"]
                    body += f" ON CONFLICT ({', '.join(self.q(k) for k in keys)}) " + (
                        "DO UPDATE SET " + ", ".join(f"{self.q(c)} = excluded.{self.q(c)}" for c in upd) if upd else "DO NOTHING")
                else:
                    body = self.insert_all(q, "upsert_all", pos, pairs, ctx)
                out.append((body, "upsert", ""))
            else:
                out.append((self.insert_all(q, meth, pos, pairs, ctx), "upsert" if meth.startswith("upsert") else "insert", ""))
        elif meth in ("find_or_create_by", "find_or_create_by!", "find_or_initialize_by", "create_or_find_by", "create_or_find_by!"):
            sel = q.copy()
            self.where(sel, pos, pairs, ctx)
            sel.limit = "1"
            if meth.startswith("create_or_find"):
                body, _ = self.insert(q, pos, pairs, ctx)
                keys = self.models.schema_unique.get(t)
                eq = {c for w in sel.wheres for c in re.findall(r'(?:^|\s)"?\w+"?\."?(\w+)"?\s*=\s', " " + w)}
                if keys is not None and not any(k and k <= eq for k in keys):
                    # the read runs only after RecordNotUnique, and no unique key covers these columns: it cannot happen
                    out.append((body, "insert", "the read after a unique violation cannot happen: no unique key covers the columns"))
                else:
                    out.append((body, "insert", "first; on a unique violation the row is read"))
                    out.append((self.render_select(sel), "select", "only after a unique violation"))
            else:
                out.append((self.render_select(sel), "select", ""))
                if not meth.endswith("initialize_by"):
                    body, _ = self.insert(q, pos, pairs, ctx)
                    out.append((body, "insert", "when no row matches"))
        elif meth in ("update", "update!") and q.model is not None and not q.wheres and len(pos) >= 1 and not pairs and pos[0].type != "hash":
            # Model.update(id, attrs)
            attrs = pos[1] if len(pos) > 1 else None
            hp = [x for x in attrs.named_children if x.type == "pair"] if attrs is not None and attrs.type == "hash" else []
            sets = self.assignments(q, q.model, hp, ctx) + [(c, "«now»") for c in self.timestamps(t) if c == "updated_at"]
            sel = q.copy()
            sel.wheres.append(f"{idc} = {self.value(pos[0], ctx)}")
            sel.limit = "1"
            out.append((self.render_select(sel), "select", ""))
            if sets:
                out.append((f"UPDATE {self.q(t)} SET " + ", ".join(f"{self.q(c)} = {v}" for c, v in sets) + f" WHERE {idc} = {self.value(pos[0], ctx)}", "update", ""))
        elif meth in ("update", "update!") and (pairs or (pos and pos[0].type == "hash")):
            # relation.update(attrs): loads the rows, updates each (callbacks)
            hp, _ = self.hash_pairs(pos, pairs)
            sets = self.assignments(q, q.model, hp, ctx) + [(c, "«now»") for c in self.timestamps(t) if c == "updated_at"]
            out.append((self.render_select(q), "select", "update on a relation loads each row"))
            out.append((f"UPDATE {self.q(t)} SET " + ", ".join(f"{self.q(c)} = {v}" for c, v in sets) + f" WHERE {idc} = «record.id»", "update", "one per row"))
        elif meth in ("delete", "destroy", "destroy!") and pos:
            vals = [self.value(p, ctx) for p in pos]
            cond = f"{idc} = {vals[0]}" if len(vals) == 1 and not vals[0].endswith("s»") else f"{idc} IN ({', '.join(vals)})"
            if meth == "delete":
                out.append((f"DELETE FROM {self.q(t)} WHERE {cond}", "delete", ""))
            else:
                sel = q.copy()
                sel.wheres.append(cond)
                out.append((self.render_select(sel), "select", ""))
                out.append((f"DELETE FROM {self.q(t)} WHERE {idc} = «record.id»", "delete", "one per row"))
        elif meth in ("increment_counter", "decrement_counter", "update_counters") and pos:
            if meth == "update_counters":
                sets = [(pair_key(p), f"COALESCE({self.q(pair_key(p))}, 0) + {self.value(pair_value(p), ctx)}")
                        for p in pairs if pair_key(p) and pair_key(p) not in ("touch",)]
                idv = self.value(pos[0], ctx)
            else:
                col = symbol_name(pos[0]) or mark(txt(pos[0]))
                sign = "+" if meth.startswith("inc") else "-"
                sets = [(col, f"COALESCE({self.q(col)}, 0) {sign} 1")]
                idv = self.value(pos[1], ctx) if len(pos) > 1 else "«id»"
            if sets:
                out.append((f"UPDATE {self.q(t)} SET " + ", ".join(f"{self.q(c)} = {v}" for c, v in sets) + f" WHERE {idc} = {idv}", "update", ""))
        elif meth in ("new", "build"):
            return []
        elif meth in ("find_by_sql", "count_by_sql"):
            s = self.fragment(pos, pairs, ctx, q) if pos else None
            if s is None:
                raise Untranslatable("SQL handed in")
            out.append((s, "raw", ""))
        else:
            # enumerable over the relation: the relation is loaded
            if block is not None and meth in ("select", "find", "detect"):
                pass
            out.append((self.render_select(q), "select", ""))
        return out

    def _add_insert_cols(self, body: str, extra: list[tuple[str, str]]) -> str:
        m = re.match(r"INSERT INTO (\S+) \((.*?)\) VALUES \((.*?)\)(.*)$", body)
        if not m or "«attribute_names»" in body:
            return body
        cols = m.group(2) + "".join(", " + self.q(c) for c, _ in extra)
        vals = m.group(3) + "".join(", " + v for _, v in extra)
        return f"INSERT INTO {m.group(1)} ({cols}) VALUES ({vals}){m.group(4)}"

    def where_attrs(self, q: Q) -> list[tuple[str, str]]:
        out = []
        for w in q.wheres:
            m = re.fullmatch(r'"[^"]+"\."(\w+)" = (.+)', w)
            if m and " AND " not in m.group(2):
                out.append((m.group(1), m.group(2)))
        return out

    def set_args(self, q: Q, pos, pairs, ctx: Ctx):
        if pairs or (pos and pos[0].type == "hash"):
            hp, _ = self.hash_pairs(pos, pairs)
            return self.assignments(q, q.model, hp, ctx), None
        if pos:
            f = self.fragment(pos, pairs, ctx, q)
            if f is not None:
                return None, f
            q.lower("medium")
            q.notes.append("the assignments are built at run time")
            return None, f"{mark(txt(pos[0]))}"
        return [], None

    @staticmethod
    def _reverse(o: str) -> str:
        if o.endswith(" ASC"):
            return o[:-4] + " DESC"
        if o.endswith(" DESC"):
            return o[:-5] + " ASC"
        return o + " DESC"


def make_site(rel: str, node, sink: str, symbol: str, sql: str, *, table: str, operation: str, confidence: str,
              notes: list[str], in_loop: bool, engine: str, is_test: bool, mechanism: str) -> RawSite:
    orm = {"library": LIBRARY, "model_or_table": table, "operation": operation, "confidence": confidence,
           "mechanism": mechanism}
    if notes:
        orm["notes"] = "; ".join(dict.fromkeys(n for n in notes if n))
    return RawSite(file=rel, line=node.start_point[0] + 1, end_line=node.end_point[0] + 1, language="ruby", kind="call",
                   sink=trim(re.sub(r"\s+", "", sink), 80), symbol=symbol, sql=sql, resolution="orm",
                   expr=trim(norm(txt(node))), in_loop=in_loop, engine_hint=engine, is_test=is_test, known_sink=True, orm=orm)
