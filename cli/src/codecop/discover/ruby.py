"""Ruby: database calls of a Rails application (ActiveRecord) and SQL strings sent through its connection.

Read only for the database library (see `discover/__init__.py` LIBRARY_LANGUAGES). Two passes over the parsed files:
the first collects the models (`orm_rb_activerecord.Models`) and string constants, the second turns every call chain
that starts at a model, at a local variable bound to one, or at a model's implicit receiver into sites, and every
`connection.execute/exec_query/select_*` into a SQL string site. `tables()` gives the tables of db/schema.rb, or of
db/migrate/*.rb when there is no schema.rb (db/structure.sql is read as SQL by discover itself).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import orm_stats
from .base import RawSite, is_test_path, read_text, trim, walk_tree
from .orm_rb_activerecord import (LIBRARY, NOT_QUERIES, QUERY_METHODS, RUBY_LOADS, TERMINALS, Ctx, Models, Translator,
                                  Untranslatable, call_parts, const_text, interpolated, make_site, mark, norm, string_text,
                                  symbol_name, txt)
from .ruby_assoc import RECORD_WRITES, built_here, enum_bang, through_parts, typed_chain, typed_record, typed_relation
from .schema import Table

STATS = orm_stats.Stats()
TABLES: list[Table] = []
_PARSER = None

RUBY_TEST = re.compile(r"(^|/)(spec|test|features)/|_spec\.rb$|_test\.rb$")
RAW_METHODS = {"execute", "exec_query", "select_all", "select_value", "select_values", "select_rows", "select_one",
               "exec_update", "exec_delete", "exec_insert", "exec_params", "async_exec", "exec"}
LOOP_METHODS = {"each", "map", "collect", "flat_map", "each_with_index", "each_with_object", "times", "each_slice",
                "find_each", "find_in_batches", "in_batches", "select", "reject", "filter_map", "inject", "reduce", "sum",
                "upto", "downto", "step", "loop", "each_pair", "each_key", "each_value", "each_record", "each_batch",
                "index_with", "index_by", "group_by", "sort_by", "partition", "any?", "all?", "count", "find", "detect",
                "each_cons", "zip", "to_h"}
STOP = ("method", "singleton_method", "class", "module", "program")
ADAPTERS = {"postgresql": "postgres", "postgis": "postgres", "mysql2": "mysql", "trilogy": "mysql", "mysql": "mysql",
            "sqlite3": "sqlite", "sqlserver": "mssql"}


def _parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_ruby
        from tree_sitter import Language, Parser
        _PARSER = Parser(Language(tree_sitter_ruby.language()))
    return _PARSER


def is_ruby_test(rel: str) -> bool:
    return bool(RUBY_TEST.search(rel)) or is_test_path(rel)


# ---- per file lookups ---------------------------------------------------------------------------------------------

class FileScope:
    """Heredoc bodies of a file (tree-sitter puts the body after the line that opens it), local variables of the
    enclosing method, and string constants of the whole repository."""

    def __init__(self, constants: dict[str, object]) -> None:
        self.constants = constants
        self.heredocs: dict[int, object] = {}

    def begin(self, root) -> None:
        self.heredocs = {}
        starts, bodies = [], []
        for n in walk_tree(root):
            if n.type == "heredoc_beginning":
                starts.append(n)
            elif n.type == "heredoc_body":
                bodies.append(n)
        for s, b in zip(starts, bodies):
            self.heredocs[s.start_byte] = b

    def heredoc_body(self, node):
        return self.heredocs.get(node.start_byte)

    def local_value(self, ident):
        name = txt(ident)
        scope = ident.parent
        while scope is not None and scope.type not in STOP:
            scope = scope.parent
        if scope is None:
            return None
        best = None
        for n in walk_tree(scope, stop=("method", "singleton_method", "class", "module")):
            if n.start_byte >= ident.start_byte:
                break
            if n.type == "assignment":
                left = n.child_by_field_name("left")
                if left is not None and left.type == "identifier" and txt(left) == name:
                    best = n.child_by_field_name("right")
        return best

    def constant_value(self, name: str | None, nesting: list[str]):
        if not name:
            return None
        for i in range(len(nesting), -1, -1):
            full = "::".join(nesting[:i] + [name])
            if full in self.constants:
                return self.constants[full]
        return None


def _nesting(node) -> list[str]:
    out = []
    n = node.parent
    while n is not None:
        if n.type in ("class", "module"):
            c = const_text(n.child_by_field_name("name"))
            if c:
                out.append(c)
        n = n.parent
    return list(reversed(out))


def _symbol(node) -> str:
    n = node.parent
    meth = ""
    while n is not None:
        if not meth and n.type in ("method", "singleton_method"):
            meth = txt(n.child_by_field_name("name"))
        if n.type in ("class", "module"):
            c = const_text(n.child_by_field_name("name")) or ""
            return f"{c.split('::')[-1]}.{meth}" if meth else c.split("::")[-1]
        n = n.parent
    return meth


def _in_loop(node) -> bool:
    n = node.parent
    while n is not None and n.type not in STOP:
        if n.type in ("while", "until", "for", "while_modifier", "until_modifier"):
            return True
        if n.type in ("block", "do_block") and n.parent is not None and n.parent.type == "call":
            if txt(n.parent.child_by_field_name("method")) in LOOP_METHODS:
                return True
        n = n.parent
    return False


def _class_context(node):
    """(class node, in a class-level method) for an implicit receiver."""
    n = node.parent
    singleton = False
    while n is not None:
        if n.type == "singleton_method":
            singleton = True
        elif n.type == "method":
            p = n.parent
            while p is not None and p.type not in ("singleton_class", "class", "module"):
                p = p.parent
            singleton = p is not None and p.type == "singleton_class"
            if not singleton:
                return None, False
        elif n.type == "lambda" or (n.type == "call" and txt(n.child_by_field_name("method")) in ("scope", "default_scope")):
            return None, False
        elif n.type in ("class", "module"):
            return n, singleton
        n = n.parent
    return None, False


CONDITIONAL = ("if", "unless", "if_modifier", "unless_modifier", "case", "conditional", "when", "else", "elsif", "rescue",
               "begin", "while", "until", "rescue_modifier")


def _conditional(node, scope) -> bool:
    n = node.parent
    while n is not None and n is not scope:
        if n.type in CONDITIONAL:
            return True
        if n.type in ("block", "do_block"):
            return True
        n = n.parent
    return False


# ---- extraction ---------------------------------------------------------------------------------------------------

def _engine(root: Path) -> str:
    text = read_text(root / "config" / "database.yml")
    if not text:
        return ""
    found = {ADAPTERS.get(a.strip().strip("'\"").lower(), "?") for a in re.findall(r"^\s*adapter:\s*(\S+)", text, re.M)
             if "<%" not in a}
    found.discard("?")
    if len(found) > 1 and "clickhouse" in found and len(found - {"clickhouse"}) == 1:
        return next(iter(found - {"clickhouse"}))     # the primary database; ClickHouse models say so (`connects_to`)
    return next(iter(found)) if len(found) == 1 else ""


def _databases(root: Path) -> dict[str, str]:
    """config/database.yml named databases -> engine (`clickhouse:` with `adapter: clickhouse` under an environment)."""
    text = read_text(root / "config" / "database.yml") or ""
    out: dict[str, str] = {}
    keys: list[tuple[int, str]] = []
    for line in text.split("\n"):
        m = re.match(r"^(\s*)([\w-]+):\s*(.*)$", line)
        if not m or line.lstrip().startswith("#"):
            continue
        ind, key, rest = len(m.group(1)), m.group(2), m.group(3).strip()
        keys = [(i, k) for i, k in keys if i < ind]
        if key == "adapter" and keys and "<%" not in rest:
            eng = ADAPTERS.get(rest.strip("'\"").lower())
            if eng:
                out.setdefault(keys[-1][1], eng)
        elif not rest or rest.startswith(("&", "<<")):
            keys.append((ind, key))
    return out


def _migration_engines(root: Path, databases: dict[str, str]) -> dict[str, str]:
    """`migrations_paths: db/clickhouse_migrate` of a named database in config/database.yml -> that database's engine."""
    text = read_text(root / "config" / "database.yml") or ""
    out: dict[str, str] = {}
    adapters: dict[str, str] = {}
    keys: list[tuple[int, str]] = []
    for line in text.split("\n"):
        m = re.match(r"^(\s*)([\w-]+):\s*(.*)$", line)
        if not m or line.lstrip().startswith("#"):
            continue
        ind, key, rest = len(m.group(1)), m.group(2), m.group(3).strip().strip("'\"")
        keys = [(i, k) for i, k in keys if i < ind]
        if key == "adapter" and keys and "clickhouse" in rest.lower():
            adapters[keys[-1][1]] = "clickhouse"
        elif key == "migrations_paths" and keys and rest and "<%" not in rest:
            eng = databases.get(keys[-1][1]) or adapters.get(keys[-1][1])
            if eng:
                out.setdefault(rest.rstrip("/"), eng)
        elif not rest or rest.startswith(("&", "<<")):
            keys.append((ind, key))
    return out


def extract(root: Path, files: list[str], rules) -> list[RawSite]:
    STATS.clear()
    TABLES[:] = []
    parser = _parser()
    engine = _engine(root)
    models = Models()
    constants: dict[str, object] = {}
    trees: list[tuple[str, object, bool]] = []
    texts: list[str] = []
    for rel in files:
        test = is_ruby_test(rel)
        if test and not orm_stats.IN_TESTS:
            continue
        src = read_text(root / rel)
        if src is None:
            continue
        data = src.encode("utf-8", "replace")
        try:
            tree = parser.parse(data)
        except Exception:
            continue
        trees.append((rel, tree, test))
        texts.append(src)
        models.collect(rel, tree.root_node)
        _constants(tree.root_node, constants)
    schema = _schema(root, files)
    TABLES.extend(schema)
    models.schema_tables = {t.name: {c["name"] for c in t.columns} for t in schema}
    # unique keys a create_or_find_by can collide with (an `id` primary key is Rails' default; a table created with
    # `id: false` or another key still has its unique indexes listed)
    models.schema_unique = {t.name: [set(ix["columns"]) for ix in t.indexes if ix.get("unique") and ix.get("columns")]
                            + ([{c.strip() for c in t.primary_key.split(",") if c.strip()}] if t.primary_key else [{"id"}]) for t in schema}
    scope = FileScope(constants)
    tr = Translator(models, engine, scope)
    tr.databases = _databases(root)
    tr.migration_engines = _migration_engines(root, tr.databases)
    tr.called_on_relation = _called_on_relation(models, texts)
    out: list[RawSite] = []
    for rel, tree, test in trees:
        scope.begin(tree.root_node)
        try:
            out.extend(_file_sites(rel, tree.root_node, tr, test, engine))
        except Exception:
            if os.environ.get("CODECOP_ORM_DEBUG"):
                raise
            STATS.miss(LIBRARY, "file could not be read", rel, 0, test)
    return out


def _called_on_relation(models: Models, texts: list[str]) -> set[str]:
    """Names of the models' class methods some call sends to a receiver that is not a class (`order.items.by_sku(k)`,
    `scope.by_key(k)`): Rails runs a class method called on a relation inside that relation's scope, so the queries of
    its body read with the caller's conditions. By name over the source text (a name two models share counts for both:
    the cautious side, the query is then marked as reading in a scope it cannot name)."""
    names = sorted({n for m in models.by_name.values() for n in m.class_methods}, key=len, reverse=True)
    if not names:
        return set()
    pat = re.compile(r"(?<![\w:@$])(@{0,2}[A-Za-z_][\w:]*|\)|\])\s*&?\.\s*(" + "|".join(re.escape(n) for n in names) + r")(?![\w?!=])")
    out: set[str] = set()
    for text in texts:
        for m in pat.finditer(text):
            recv = m.group(1).split("::")[-1]
            if recv != "self" and not recv[:1].isupper():
                out.add(m.group(2))
    return out


def _enclosing_method(node) -> str:
    n = node.parent
    while n is not None and n.type not in ("method", "singleton_method", "class", "module"):
        n = n.parent
    return txt(n.child_by_field_name("name")) if n is not None and n.type in ("method", "singleton_method") else ""


def _constants(root, out: dict) -> None:
    for n in walk_tree(root, stop=("method", "singleton_method")):
        if n.type == "assignment":
            left = n.child_by_field_name("left")
            if left is not None and left.type == "constant":
                right = n.child_by_field_name("right")
                if right is not None and right.type in ("string", "heredoc_beginning", "call"):
                    full = "::".join(_nesting(n) + [txt(left)])
                    out[full] = right


def _is_maximal(node) -> bool:
    p = node.parent
    return not (p is not None and p.type == "call" and p.child_by_field_name("receiver") is not None
                and p.child_by_field_name("receiver").id == node.id)


def _file_sites(rel: str, root, tr: Translator, test: bool, engine: str) -> list[RawSite]:
    out: list[RawSite] = []
    for node in walk_tree(root):
        if node.type != "call" or not _is_maximal(node):
            continue
        base, steps = tr.tr_steps(node)
        if not steps:
            continue
        # SQL through the connection: `ActiveRecord::Base.connection.execute(sql)`, `connection.select_all(...)`
        raw_at = next((i for i, s in enumerate(steps) if s[1] in RAW_METHODS and (
            (i > 0 and steps[i - 1][1] in ("connection", "lease_connection")) or (i == 0 and txt(base) in ("connection", "conn"))
            or (i == 0 and base is None and _in_migration(node)))), None)
        if raw_at is not None:
            out.extend(_raw_site(rel, node, steps[raw_at], tr, test, engine))
            continue
        sites = _chain_sites(rel, node, base, steps, tr, test, engine)
        out.extend(sites)
    return out


def _in_migration(node) -> bool:
    """Inside a class that inherits ActiveRecord::Migration (a bare `execute(sql)` is the migration's own)."""
    n = node.parent
    while n is not None:
        if n.type == "class":
            sup = n.child_by_field_name("superclass")
            return sup is not None and "Migration" in txt(sup)
        n = n.parent
    return False


def _raw_site(rel, node, step, tr: Translator, test: bool, engine: str) -> list[RawSite]:
    snode, meth, pos, pairs, _ = step
    if not pos:
        return []
    ctx = Ctx(tr, rel, _nesting(snode))
    sql = None
    first = pos[0]
    if first.type == "array":
        from .orm_rb_activerecord import Q
        sql = tr.fragment(pos, pairs, ctx, Q(None, ""))       # `execute(["... ?", x])`: binds as values
    else:
        sql = tr.string_of(first, ctx)
    sink = txt(snode.child_by_field_name("receiver")) + "." + meth
    res = "unresolved" if sql is None else ("template" if "«" in sql else "literal")
    if sql is not None:
        sql = norm(sql)
    return [RawSite(file=rel, line=node.start_point[0] + 1, end_line=node.end_point[0] + 1, language="ruby", kind="call",
                    sink=trim(re.sub(r"\s+", "", sink), 80), symbol=_symbol(node), sql=sql, resolution=res,
                    expr=trim(norm(txt(first))), in_loop=_in_loop(node), is_test=test, known_sink=True,
                    engine_hint=next((e for d, e in getattr(tr, "migration_engines", {}).items()
                                      if rel.startswith(d + "/")), engine))]


def _root_model(base, steps, tr: Translator, nesting: list[str], node):
    """The model a chain starts at, and the steps that are query methods on it. None when it does not start at one."""
    if base is None:
        # implicit receiver inside a model's class-level method
        if steps[0][1] in NOT_QUERIES:
            return None
        cls, singleton = _class_context(node)
        if cls is None or not singleton:
            return None
        m = tr.models.model(const_text(cls.child_by_field_name("name")) or "", _nesting(cls))
        if m is None:
            return None
        first = steps[0][1]
        known = first in QUERY_METHODS or first in TERMINALS or tr.models.find(m, "scopes", first)[1] is not None \
            or tr.models.find(m, "enum_scopes", first)[1] is not None
        if not known or first in ("new", "update", "delete", "destroy", "build"):
            return None
        return m, steps
    if base.type == "self":
        cls, singleton = _class_context(node)
        if cls is None or not singleton:
            return None
        m = tr.models.model(const_text(cls.child_by_field_name("name")) or "", _nesting(cls))
        return (m, steps) if m is not None else None
    ct = const_text(base)
    if ct is None:
        return None
    m = tr.models.model(ct, nesting)
    if m is None:
        return None
    first = steps[0][1]
    if first in NOT_QUERIES or first.endswith("="):
        return None
    if not _known(tr, m, first):
        # a class method that is not one query expression (its own queries are sites in the model), or a method the
        # library adds: not a call this translator reads
        return None
    return m, steps


def _known(tr: Translator, m, meth: str) -> bool:
    if meth in QUERY_METHODS or meth in TERMINALS or meth.startswith(("find_by_", "async_")):
        return True
    if tr.models.find(m, "scopes", meth)[1] is not None or tr.models.find(m, "enum_scopes", meth)[1] is not None:
        return True
    if tr.models.discard(m) and meth in ("kept", "discarded", "undiscarded", "with_discarded"):
        return True
    cm = tr.models.find(m, "class_methods", meth)[1]
    return cm is not None and cm[1] is not None and tr._chainish(cm[1])


def _var_bases(ident, tr: Translator, nesting: list[str]):
    """The relations a local variable may hold at `ident`: [(model, steps, conditional extensions)]."""
    name = txt(ident)
    scope = ident.parent
    while scope is not None and scope.type not in STOP:
        scope = scope.parent
    if scope is None or scope.type in ("class", "module", "program"):
        return []
    assigns = []
    for n in walk_tree(scope, stop=("method", "singleton_method", "class", "module")):
        if n.start_byte >= ident.start_byte:
            break
        if n.type in ("assignment", "operator_assignment"):
            left = n.child_by_field_name("left")
            if left is not None and left.type in ("identifier", "instance_variable") and txt(left) == name:
                right = n.child_by_field_name("right")
                if right is not None and ident.start_byte > n.end_byte:
                    assigns.append((n, right))
    if not assigns:
        return []
    bases, exts = [], []
    for n, right in assigns:
        r = right
        while r is not None and r.type == "parenthesized_statements" and r.named_children:
            r = r.named_children[-1]
        if r is None or r.type != "call":
            if r is not None and r.type in ("constant", "scope_resolution"):
                m = tr.models.model(const_text(r), nesting)
                if m is not None:
                    bases.append((n, m, []))
                    exts = []
                    continue
            bases.append((n, None, None))
            exts = []
            continue
        base, steps = tr.tr_steps(r)
        if base is not None and base.type in ("identifier", "instance_variable") and txt(base) == name:
            exts.append((n, steps, _conditional(n, scope)))
            continue
        got = _root_model(base, steps, tr, nesting, r) if base is None or base.type != "identifier" else None
        if got is None and base is not None and base.type == "identifier":
            inner = _var_bases(base, tr, nesting)
            if inner and inner[0][3] == "relation":
                got = inner[0][0], inner[0][1] + steps
        cond = _conditional(n, scope)
        if not cond:
            bases, exts = [], []
        bases.append((n, got[0] if got else None, got[1] if got else None))
    real = [(m, s) for _, m, s in bases if m is not None]
    if not real or len(real) != len(bases):
        return []
    sure = [(st, False) for _, st, c in exts if not c]
    maybe = [st for _, st, c in exts if c]
    out = []
    for m, s in real:
        kind = _kind(s)
        if kind == "record" and not exts:
            out.append((m, list(s), [], "record"))
        elif kind == "relation":
            common = list(s) + [x for st, _ in sure for x in st]
            out.append((m, common, maybe, "relation"))
    return out


FINDERS = {"find", "find!", "find_by", "find_by!", "first", "first!", "last", "last!", "take", "take!", "sole", "find_sole_by",
           "create", "create!", "find_or_create_by", "find_or_create_by!", "find_or_initialize_by", "create_or_find_by",
           "create_or_find_by!", "first_or_create", "first_or_create!", "new"}


def _kind(steps) -> str:
    """What a chain gives back: a relation (no terminal), one record (ends at a single-row finder), or something else."""
    for i, s in enumerate(steps):
        if s[1] in TERMINALS or s[1] in RUBY_LOADS:
            if s[1] in FINDERS and i == len(steps) - 1 and not (s[1] in ("find", "find!") and len(s[2]) == 1 and s[2][0].type == "array"):
                return "record"
            return "other"
    return "relation"


def _chain_sites(rel, node, base, steps, tr: Translator, test: bool, engine: str) -> list[RawSite]:
    nesting = _nesting(node)
    variants: list[tuple] = []        # (model, steps, note)
    pre: list[str] = []               # conditions of a relation held by a receiver told by its name (a run-time part)
    caller_scope = False
    if base is not None and base.type in ("identifier", "instance_variable"):
        if steps[0][1] not in QUERY_METHODS and steps[0][1] not in TERMINALS:
            # `account.statuses` and other methods of plain objects: unless a scope/enum scope of the bound model
            pass
        bound = _var_bases(base, tr, nesting)
        if not bound and base.type == "identifier":
            got = _root_model(None, [(base, txt(base), [], [], None)] + list(steps), tr, nesting, node)
            if got is not None:
                bound = [(got[0], [], [], "relation")]
                steps = got[1]
        if not bound:
            typed = typed_chain(base, steps, tr, nesting, node)
            if typed is not None:
                return _record_sites(rel, node, base, typed[0], typed[2], tr, test, engine, nesting, var=typed[1])
            m = typed_record(base, steps, tr, nesting)
            if m is not None:
                return _record_sites(rel, node, base, m, steps, tr, test, engine, nesting)
            m = typed_relation(base, steps, tr, nesting)
            if m is None:
                return []
            pre = [mark(txt(base))]
            bound = [(m, [], [], "relation")]
        if bound[0][3] == "record":
            return _record_sites(rel, node, base, bound[0][0], steps, tr, test, engine, nesting)
        from .arms import max_variants
        cap = max(1, max_variants())
        for m, common, maybe, _kind_ in bound:
            variants.append((m, common + steps, ""))
            for ext in maybe:
                if len(variants) >= cap:
                    break
                variants.append((m, common + ext + steps, "variant: a conditional refinement applied"))
        if not variants:
            return []
    else:
        got = _root_model(base, steps, tr, nesting, node)
        if got is None:
            typed = typed_chain(base, steps, tr, nesting, node)
            if typed is not None:
                return _record_sites(rel, node, base, typed[0], typed[2], tr, test, engine, nesting, var=typed[1])
            m = typed_record(base, steps, tr, nesting, node)
            return _record_sites(rel, node, base, m, steps, tr, test, engine, nesting, var="self") if m is not None else []
        variants.append((got[0], got[1], ""))
        if (base is None or base.type == "self") and _enclosing_method(node) in getattr(tr, "called_on_relation", ()):
            # a query on the implicit receiver of a class method that is called on a relation somewhere: it reads in the
            # caller's scope (association, scope chain), which is not known here; the caller's own site carries it
            pre = [mark(f"scope of the relation {_enclosing_method(node)} is called on")]
            caller_scope = True
        # a relation assigned to a local that a later chain extends is reported there, not here (a record a finder
        # loaded is sent here: `org = Organization.find_by(..)` then `org&.enabled?` is not a second query)
        if _kind(got[1]) == "relation" and _assigned_and_reused(node):
            return []
    # a relation passed as an argument (a subquery value, `merge(...)`) is part of the outer call
    terminal_seen = any(s[1] in TERMINALS for s in variants[0][1])
    if not terminal_seen and node.parent is not None and node.parent.type in ("argument_list", "pair", "array", "hash"):
        return []
    sink_head = (const_text(base) or txt(base) if base is not None else "self")
    sink = f"{sink_head}.{steps[-1][1]}"
    symbol = _symbol(node)
    in_loop = _in_loop(node)
    out: list[RawSite] = []
    STATS.seen(LIBRARY, test)
    first_err = None
    for m, chain, note in variants:
        try:
            stmts, q = _translate(tr, m, chain, rel, nesting, pre=pre)
            if caller_scope:
                q.lower("low")
                q.notes.append(f"a class method Rails runs in its caller's scope (it is called on a relation): its conditions "
                               "are a run-time part here")
            elif pre:
                q.lower("low")
                q.notes.append(f"`{txt(base)}` is read as a relation of {m.name}: its own conditions are a run-time part")
        except Untranslatable as e:
            first_err = first_err or str(e)
            continue
        for sql, op, extra in stmts:
            notes = list(q.notes) + ([note] if note else []) + ([extra] if extra else [])
            mech = "orm_raw_fragment" if op == "raw" else ("orm_api_in_loop" if in_loop else "orm_api")
            out.append(make_site(rel, node, sink, symbol, norm(sql), table=q.table, operation=op if op != "raw" else "select",
                                 confidence=q.confidence, notes=notes, in_loop=in_loop, engine=_model_engine(tr, m, engine),
                                 is_test=test, mechanism=mech))
    if out:
        STATS.hit(LIBRARY, len(out), test)
    else:
        reason = f"method `{first_err}` is not translated" if first_err and re.fullmatch(r"[\w?!]+", first_err) else (first_err or "no statement")
        STATS.miss(LIBRARY, reason, rel, node.start_point[0] + 1, test)
    return out


def _model_engine(tr: Translator, m, default: str) -> str:
    """The engine of the database a model connects to (`connects_to database: {writing: :clickhouse}`)."""
    db = tr.models.database_of(m) if m is not None else ""
    if not db:
        return default
    return (getattr(tr, "databases", {}) or {}).get(db) or ("clickhouse" if "clickhouse" in db.lower() else default)


def _assigned_and_reused(node) -> bool:
    p = node.parent
    if p is None or p.type not in ("assignment", "operator_assignment"):
        return False
    left = p.child_by_field_name("left")
    if left is None or left.type not in ("identifier", "instance_variable"):
        return False
    name = txt(left)
    scope = p.parent
    while scope is not None and scope.type not in STOP:
        scope = scope.parent
    if scope is None or scope.type in ("class", "module", "program"):
        return False
    for n in walk_tree(scope, stop=("method", "singleton_method", "class", "module")):
        if n.start_byte <= p.end_byte:
            continue
        if n.type == "call" and _is_maximal(n):
            b = n
            while b is not None and b.type == "call":
                b = b.child_by_field_name("receiver")
            if b is not None and b.type == left.type and txt(b) == name:
                # extended by a query method or ended by a terminal: that chain is the site
                return True
    return False


SINGLE_WRITES = {"update", "update!", "destroy", "destroy!", "delete", "touch", "update_columns", "update_column"}


def _record_sites(rel, node, base, m, steps, tr: Translator, test: bool, engine: str, nesting, var: str = "") -> list[RawSite]:
    """A chain on a variable holding one record of model m: an association of the record (`account.statuses.where`)
    or an instance write (`status.update(...)`, `.destroy`)."""
    first = steps[0][1]
    ctx = Ctx(tr, rel, nesting)
    var = var or txt(base)
    stmts, q, target = [], None, None
    a = tr.models.assoc(m, first)
    thr = through_parts(tr, m, a, var) if a is not None and a.through and not steps[0][2] else None
    if thr is not None:
        target = thr[0]
        rest = list(steps[1:])
        if a.kind in ("belongs_to", "has_one") and rest and rest[0][1] in TERMINALS and rest[0][1] not in SINGLE_WRITES:
            rest = []       # `item.product&.to_h`: the record is loaded (one row), the rest is Ruby on it
        try:
            stmts, q = _translate(tr, target, rest, rel, nesting, pre=thr[1], pre_joins=thr[2],
                                  single=a.kind == "has_one")
        except Untranslatable:
            return []
    elif a is not None and not a.polymorphic and not a.through and a.kind != "habtm" and not steps[0][2]:
        target = tr.models.assoc_model(m, a)
        if target is None:
            return []
        if a.kind == "belongs_to":
            cond_col, cond_val = (a.primary_key or "id"), f"«{var}.{a.foreign_key or a.name + '_id'}»"
        elif a.as_:
            cond_col, cond_val = (a.foreign_key or a.as_ + "_id"), f"«{var}.id»"
        else:
            cond_col = a.foreign_key or underscore_name(tr.models.base(m).name.split("::")[-1]) + "_id"
            cond_val = f"«{var}.id»"
        rest, then = list(steps[1:]), None
        if a.kind in ("belongs_to", "has_one") and rest and rest[0][1] in TERMINALS and rest[0][1] not in SINGLE_WRITES:
            rest = []       # `item.product&.to_h`: the record is loaded (one row), the rest is Ruby on it
        elif a.kind in ("belongs_to", "has_one") and rest and (rest[0][1] in RECORD_WRITES or enum_bang(tr, target, rest[0][1])):
            rest, then = [], rest[0]        # `item.order.lock!`: loaded, then the record's own statement
        try:
            stmts, q = _translate(tr, target, rest, rel, nesting,
                                  pre=[f"{tr.col(tr.models.table(target), cond_col)} = {cond_val}"]
                                  + ([f"{tr.col(tr.models.table(target), a.as_ + '_type')} = '{tr.models.base(m).name}'"] if a.as_ else []),
                                  single=a.kind in ("belongs_to", "has_one"))
        except Untranslatable:
            return []
        if then is not None:
            stmts = stmts + [(sql.replace("«record.id»", f"«{var}.{first}.id»"), op, n)
                             for sql, op, n in _instance_followup(tr, q, then, ctx)]
    elif first in RECORD_WRITES or enum_bang(tr, m, first) is not None:
        q = tr.start(m)
        stmts = [(sql.replace("«record.id»", f"«{var}.id»"), op, n) for sql, op, n in _instance_followup(tr, q, steps[0], ctx)]
        if first in ("save", "save!") and built_here(base):
            stmts = [(f"INSERT INTO {tr.q(q.table)} («attributes») VALUES («values»)", "insert", f"`{var}` is built just before")]
    if not stmts or q is None:
        return []
    STATS.seen(LIBRARY, test)
    STATS.hit(LIBRARY, len(stmts), test)
    in_loop = _in_loop(node)
    return [make_site(rel, node, f"{var}.{steps[-1][1]}", _symbol(node), norm(sql), table=q.table, operation=op,
                      confidence=q.confidence if q.confidence != "high" else "medium",
                      notes=list(q.notes) + [n, f"`{var}` holds one {m.name} record"], in_loop=in_loop,
                      engine=_model_engine(tr, target if target is not None else m, engine),
                      is_test=test, mechanism="orm_api_in_loop" if in_loop else "orm_api") for sql, op, n in stmts]


def underscore_name(name: str) -> str:
    from .orm_rb_activerecord import underscore
    return underscore(name)


def _finder_method(tr: Translator, m, chain, ctx: Ctx):
    """The chain with a class method of the model that ends in a finder (`def self.by_sku(sku) = find_by(sku:)&.product`)
    replaced by its body's steps, its parameters bound to the call's arguments in `ctx.env`. Rails runs such a method in
    the scope of the relation it is called on (`order.items.active.by_sku(k)` reads with the association's
    and the scope's conditions), so the body is read as part of the caller's chain, not as a query of the whole table.
    One level; a method returning a relation is inlined by named_scope instead."""
    for i, (node, meth, pos, pairs, block) in enumerate(chain):
        if meth in QUERY_METHODS or meth in TERMINALS or meth in RUBY_LOADS:
            continue
        if tr.models.find(m, "scopes", meth)[1] is not None:
            continue
        owner, cm = tr.models.find(m, "class_methods", meth)
        if cm is None or cm[1] is None or cm[1].type != "call":
            continue
        params, body = cm
        root, steps = tr.tr_steps(body)
        if root is not None and root.type == "identifier" and txt(root) not in params:
            steps, root = [(root, txt(root), [], [], None)] + list(steps), None
        if (root is not None and root.type != "self") or not any(s[1] in TERMINALS for s in steps):
            return chain
        ctx.env.update({p: (pos[j] if j < len(pos) else None) for j, p in enumerate(params) if p})
        return list(chain[:i]) + list(steps) + list(chain[i + 1:])
    return chain


def _translate(tr: Translator, m, chain, rel: str, nesting: list[str], pre: list[str] | None = None, single: bool = False,
               pre_joins: list[str] | None = None):
    ctx = Ctx(tr, rel, nesting)
    chain = _finder_method(tr, m, chain, ctx)
    q = tr.start(m)
    q.wheres.extend(pre or [])
    q.joins.extend(pre_joins or [])
    if single and (not chain or chain[0][1] in RUBY_LOADS):
        q.limit = "1"         # a belongs_to / has_one reader loads one row
    if not any(s[1] == "unscoped" for s in chain):
        for body in tr.models.default_scopes(m):
            try:
                tr.inline(q, body, [], [], Ctx(tr, rel, m.name.split("::"), None, 1))
            except Untranslatable:
                q.lower("medium")
                q.notes.append("default_scope not read")
    # the query methods, up to the terminal (`async_count` is `count` sent later; Ruby methods load the relation)
    chain = [(n, m[6:] if m.startswith("async_") and m[6:] in TERMINALS else m, p, pr, b) for n, m, p, pr, b in chain]
    idx = len(chain)
    for i, s in enumerate(chain):
        if (s[1] in TERMINALS and not (s[1] == "select" and s[4] is None)) or s[1] in RUBY_LOADS:
            idx = i
            break
    term = tr.apply(q, chain[:idx], ctx) if idx else None
    if q.none:
        return [], q
    if idx < len(chain):
        node, meth, pos, pairs, block = chain[idx]
        tr.eager_joins(q)
        stmts = tr.terminal(q, meth, pos, pairs, block, ctx, chain[idx + 1:])
        if meth in ("find", "find!", "find_by", "find_by!", "first", "first!", "last", "last!", "take", "take!", "to_a",
                    "each", "map", "find_each", "find_in_batches", "load", "records", "each_with_object", "index_by",
                    "group_by", "flat_map", "filter_map", "sort_by") or meth not in TERMINALS:
            stmts = stmts + tr.preload_statements(q)
        # an instance call after a finder: `Model.find(id).update(attrs)`, `.destroy`
        if meth in ("find", "find!", "find_by", "find_by!", "first", "first!", "last", "take") and idx + 1 < len(chain):
            stmts = stmts + _instance_followup(tr, q, chain[idx + 1], ctx)
        return stmts, q
    _ = term
    tr.eager_joins(q)
    return [(tr.render_select(q), "select", "relation: sent where it is enumerated")] + tr.preload_statements(q), q


def _instance_followup(tr: Translator, q, step, ctx) -> list[tuple[str, str, str]]:
    node, meth, pos, pairs, block = step
    t = q.table
    idc = tr.col(t, "id")
    if meth in ("update", "update!", "update_columns", "update_attribute", "update_column"):
        if meth in ("update_attribute", "update_column") and len(pos) >= 2:
            name = symbol_name(pos[0])
            sets = [(name, tr.value(pos[1], ctx))] if name else []
        else:
            hp, unknown = tr.hash_pairs(pos, pairs)
            sets = tr.assignments(q, q.model, hp, ctx)
            if unknown:         # `update!(attrs)`, `update!(**attrs)`: the columns are known at run time
                sets.insert(0, (mark(txt(pos[0])), mark(txt(pos[0]))))
        if meth not in ("update_columns", "update_column"):
            sets += [(c, "«now»") for c in tr.timestamps(t) if c == "updated_at" and all(c != s for s, _ in sets)]
        if sets:
            return [(f"UPDATE {tr.q(t)} SET " + ", ".join(f"{tr.q(c)} = {v}" for c, v in sets) + f" WHERE {idc} = «record.id»", "update", "")]
    if meth in ("destroy", "destroy!", "delete"):
        return [(f"DELETE FROM {tr.q(t)} WHERE {idc} = «record.id»", "delete", "")]
    if meth in ("discard", "discard!", "undiscard", "undiscard!") and q.model is not None and tr.models.discard(q.model):
        val = "NULL" if meth.startswith("un") else "«now»"
        return [(f"UPDATE {tr.q(t)} SET {tr.q(tr.models.discard(q.model))} = {val} WHERE {idc} = «record.id»", "update", "")]
    if meth in ("reload", "lock!", "with_lock"):
        lock = "" if meth == "reload" else " " + ((string_text(pos[0]) if pos else None) or "FOR UPDATE")
        return [(f"SELECT {tr.q(t)}.* FROM {tr.q(t)} WHERE {idc} = «record.id» LIMIT 1{lock}", "select", "")]
    if meth in ("save", "save!"):
        q.lower("low")
        return [(f"UPDATE {tr.q(t)} SET «changed attributes» WHERE {idc} = «record.id»", "update",
                 "save: an UPDATE of the changed attributes (none when nothing changed), an INSERT for a new record")]
    bang = enum_bang(tr, q.model, meth) if q.model is not None else None
    if bang is not None:
        sets = [(bang[0], bang[1])] + [(c, "«now»") for c in tr.timestamps(t) if c == "updated_at"]
        return [(f"UPDATE {tr.q(t)} SET " + ", ".join(f"{tr.q(c)} = {v}" for c, v in sets) + f" WHERE {idc} = «record.id»",
                 "update", "")]
    if meth in ("touch",):
        return [(f"UPDATE {tr.q(t)} SET {tr.q('updated_at')} = «now» WHERE {idc} = «record.id»", "update", "")]
    if meth in ("increment!", "decrement!") and pos:
        col = symbol_name(pos[0])
        if col:
            sign = "+" if meth.startswith("inc") else "-"
            return [(f"UPDATE {tr.q(t)} SET {tr.q(col)} = COALESCE({tr.q(col)}, 0) {sign} 1 WHERE {idc} = «record.id»", "update", "")]
    return []


# ---- schema -------------------------------------------------------------------------------------------------------
PG_TYPES = {"string": "character varying", "text": "text", "integer": "integer", "bigint": "bigint", "boolean": "boolean",
            "datetime": "timestamp", "timestamp": "timestamp", "timestamptz": "timestamp with time zone", "date": "date",
            "time": "time", "decimal": "numeric", "numeric": "numeric", "float": "double precision", "json": "json",
            "jsonb": "jsonb", "uuid": "uuid", "inet": "inet", "cidr": "cidr", "binary": "bytea", "citext": "citext",
            "hstore": "hstore", "interval": "interval", "smallint": "smallint", "virtual": "text", "enum": "text",
            "tsvector": "tsvector", "ltree": "ltree", "bigserial": "bigint", "serial": "integer", "macaddr": "macaddr",
            "money": "money", "xml": "xml", "point": "point", "daterange": "daterange", "tsrange": "tsrange",
            "int4range": "int4range", "blob": "bytea"}
_CREATE = re.compile(r"^\s*create_table\s*\(?\s*[\"':]([\w.]+)[\"']?(.*?)(?:do\s*\|(\w+)\||\{\s*\|(\w+)\|)", re.M)
_COLDEF = re.compile(r"^\s*(\w+)\.(\w+)\s+\(?\s*([^\n#]*)", re.M)


def _type(kind: str, rest: str) -> str:
    t = PG_TYPES.get(kind, kind)
    if re.search(r"\barray:\s*true", rest):
        t += "[]"
    return t


def _parse_defs(rel: str, text: str, tables: dict[str, Table], order: list[str]) -> None:
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _CREATE.match(line)
        if m:
            name, opts, var = m.group(1), m.group(2), m.group(3) or m.group(4)
            t = Table(name=name, defined_at=[f"{rel}:{i + 1}"], name_basis="sql")
            idm = re.search(r"\bid:\s*(false|:(\w+))", opts)
            # the key Rails creates: `id` unless `primary_key:` names another (or several); none with `id: false` alone
            pkm = re.search(r"primary_key:\s*(\[[^\]]*\]|[\"':]\w+)", opts)
            keys = re.findall(r"[\"':](\w+)", pkm.group(1)) if pkm else ["id"]
            if not idm or idm.group(2):
                if len(keys) == 1:
                    col = {"name": keys[0], "type": _type(idm.group(2), "") if idm else "bigint"}
                    # Rails makes an integer `id` (`id: :integer`, the implicit bigint) a serial / identity column; a
                    # uuid or other key is filled only when the schema says `default:` (`-> { "gen_random_uuid()" }`)
                    if not idm or idm.group(2) in ("bigint", "integer", "serial", "bigserial") or "default:" in opts:
                        col["default"] = True
                    t.columns.append(col)
                t.primary_key = ", ".join(keys)
            elif pkm:
                t.primary_key = ", ".join(keys)      # `id: false, primary_key: ...`: the key's columns are in the body
            depth = 1
            j = i + 1
            while j < len(lines) and depth > 0:
                ln = lines[j]
                s = ln.strip()
                if re.match(r"^end\b", s) or s == "}":
                    depth -= 1
                    if depth == 0:
                        break
                elif re.search(r"\bdo\b(\s*\|.*\|)?\s*$", s):
                    depth += 1
                cm = re.match(rf"^\s*{re.escape(var)}\.(\w+)\s*\(?\s*(.*)$", ln) if var else None
                if cm:
                    kind, rest = cm.group(1), cm.group(2)
                    if kind == "index":
                        cols = re.findall(r"[\"'](\w+)[\"']", rest.split("name:")[0])
                        nm = re.search(r"name:\s*[\"']([^\"']+)", rest)
                        t.indexes.append({"name": nm.group(1) if nm else f"index_{name}_on_{'_and_'.join(cols)}",
                                          "columns": cols, "unique": bool(re.search(r"unique:\s*true", rest))})
                    elif kind == "timestamps":
                        for c in ("created_at", "updated_at"):
                            t.columns.append({"name": c, "type": "timestamp"})
                    elif kind in ("references", "belongs_to"):
                        nm = re.match(r"[\"':](\w+)", rest)
                        if nm:
                            t.columns.append({"name": nm.group(1) + "_id", "type": "bigint"})
                            if re.search(r"polymorphic:\s*true", rest):
                                t.columns.append({"name": nm.group(1) + "_type", "type": "character varying"})
                    elif kind not in ("check_constraint", "foreign_key", "exclusion_constraint", "unique_constraint"):
                        for cn in re.findall(r"[\"':](\w+)[\"']?", rest.split(",")[0]) if kind != "column" else []:
                            t.columns.append({"name": cn, "type": _type(kind, rest)})
                        if kind == "column":
                            cm2 = re.match(r"[\"':](\w+)[\"']?\s*,\s*:?[\"']?(\w+)", rest)
                            if cm2:
                                t.columns.append({"name": cm2.group(1), "type": _type(cm2.group(2), rest)})
                j += 1
            if name not in tables:
                order.append(name)
            tables[name] = t
            i = j + 1
            continue
        am = re.match(r"^\s*add_index\s*\(?\s*[\"':](\w+)[\"']?\s*,\s*(\[[^\]]*\]|[\"':]\w+[\"']?)(.*)$", line)
        if am and am.group(1) in tables:
            cols = re.findall(r"[\"':](\w+)", am.group(2))
            nm = re.search(r"name:\s*[\"']([^\"']+)", am.group(3))
            tables[am.group(1)].indexes.append({"name": nm.group(1) if nm else f"index_{am.group(1)}_on_{'_and_'.join(cols)}",
                                                "columns": cols, "unique": bool(re.search(r"unique:\s*true", am.group(3)))})
        ac = re.match(r"^\s*add_column\s*\(?\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)[\"']?(.*)$", line)
        if ac and ac.group(1) in tables:
            cols = tables[ac.group(1)].columns
            if all(c["name"] != ac.group(2) for c in cols):
                cols.append({"name": ac.group(2), "type": _type(ac.group(3), ac.group(4))})
        ar = re.match(r"^\s*add_reference\s*\(?\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)", line)
        if ar and ar.group(1) in tables:
            tables[ar.group(1)].columns.append({"name": ar.group(2) + "_id", "type": "bigint"})
        rc = re.match(r"^\s*remove_column\s*\(?\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)", line)
        if rc and rc.group(1) in tables:
            tables[rc.group(1)].columns = [c for c in tables[rc.group(1)].columns if c["name"] != rc.group(2)]
        rn = re.match(r"^\s*rename_column\s*\(?\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)", line)
        if rn and rn.group(1) in tables:
            for c in tables[rn.group(1)].columns:
                if c["name"] == rn.group(2):
                    c["name"] = rn.group(3)
        rt = re.match(r"^\s*rename_table\s*\(?\s*[\"':](\w+)[\"']?\s*,\s*[\"':](\w+)", line)
        if rt and rt.group(1) in tables:
            t = tables.pop(rt.group(1))
            t.renamed_from.append(t.name)
            t.name = rt.group(2)
            tables[t.name] = t
            order.append(t.name)
        dt = re.match(r"^\s*drop_table\s*\(?\s*[\"':](\w+)", line)
        if dt and dt.group(1) in tables:
            tables.pop(dt.group(1))
        i += 1


def _schema(root: Path, files: list[str]) -> list[Table]:
    tables: dict[str, Table] = {}
    order: list[str] = []
    schema_files = [f for f in files if re.search(r"(^|/)db/(\w+_)?schema\.rb$", f) and not is_ruby_test(f)]
    if schema_files:
        for f in sorted(schema_files):
            text = read_text(root / f)
            if text:
                _parse_defs(f, text, tables, order)
    else:
        migs = sorted((f for f in files if re.search(r"(^|/)db/(\w+_)?migrate/[^/]+\.rb$", f)), key=os.path.basename)
        for f in migs:
            text = read_text(root / f)
            if text:
                _parse_defs(f, text, tables, order)
    return [tables[n] for n in dict.fromkeys(order) if n in tables]


def tables() -> list:
    out = list(TABLES)
    TABLES.clear()
    return out


def summary_extras() -> dict:
    return STATS.summary()
