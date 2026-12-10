"""GraphQL operations a front end sends, linked to the backend code that serves each field (parsed, no model).

Per repository (`collect`, while its files are at hand):
- operations: every `query` / `mutation` / `subscription` in gql / graphql tagged templates and `.graphql` / `.gql`
  files (tests and generated code apart, as the coverage search does), with its root fields (the real field, not the
  alias) and the fragments it spreads; each is a unit of kind `graphql operation`.
- schema: the root fields the repository serves and the entry point behind each, from the GraphQL entry points
  discovery found (`GRAPHQL <Type>.<field>`: a resolver method; `GRAPHQL <Class>`: a mutation or resolver class) and the
  schema's own source: graphene (the classes `Query` / `Mutation` / `Subscription`, or those passed as `query=` /
  `mutation=` / `subscription=`, and their bases; a mutation field is `name = SomeMutation.Field()`) and graphql-ruby
  (the root types: `graphql_name "Query"`, a class named `QueryType` / `MutationType` / `SubscriptionType`, or the schema's
  `query X`; `field :name, resolver: X` / `mutation: X`, or a method of the type named like the field). A field is
  matched by its name with underscores and case ignored (both libraries turn snake_case into camelCase).

Across the map (`join`): each root field is linked to the entry point serving it, in the operation's own repository
first, else in any other; a field inside a fragment or an inline fragment on a named type is linked to that type's
resolver of the field, when there is one (fields of a root field's result without a type condition are not followed:
that needs the field's return type). An operation is linked when every root field is; otherwise it says why.
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter, defaultdict

from .model import Map, at

JS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
DOCS = (".graphql", ".gql")
CONTEXT = re.compile(r"\bgql\b|graphql", re.I)
ROOT_NAMES = {"query": ("Query", "QueryType", "RootQuery", "QueryRoot"),
              "mutation": ("Mutation", "MutationType", "RootMutation", "MutationRoot"),
              "subscription": ("Subscription", "SubscriptionType", "RootSubscription", "SubscriptionRoot")}

NOT_FOUND = "root field not found in the backend schema"
NO_RESOLVER = "root field has no resolver of its own"
NOT_ENTRY = "the class serving the field is not an entry point"     # discovery: e.g. a mutation that others subclass
INTROSPECTION = "introspection field, served by the GraphQL library"
NO_SCHEMA = "no GraphQL schema read in these repositories"
DYNAMIC = "operation text built at run time"
NO_PARSE = "GraphQL text did not parse"
NOT_AN_OP = "not read as an operation"
KEYWORD_FIELD = "a field named like an operation keyword, not an operation"


def norm(name: str) -> str:
    return (name or "").replace("_", "").lower()


# -- the front end's operations -----------------------------------------------------------------------------------------

def _parser():
    from ..discover import hasura as h

    class Inline:
        def __init__(self, on: str, sel: list):
            self.on, self.sel = on, sel

    class P(h.Parser):
        """hasura's parser, keeping type conditions (`fragment F on T`, `... on T`) and a `...${x}` spread as dynamic."""

        def document(self):
            ops, frags, on = [], {}, {}
            while self.peek()[0] != "eof":
                t = self.peek()
                if t[1] == "{":
                    ops.append(h.Op("query", "", self.selection_set(), t[2]))
                elif t[1] == "fragment":
                    self.take()
                    name = self.take()[1]
                    self.take("on")
                    on[name] = self.take()[1]
                    self.directives()
                    frags[name] = (self.selection_set(), t[2])
                elif t[1] in ("query", "mutation", "subscription"):
                    self.take()
                    name = self.take()[1] if self.peek()[0] == "name" else ""
                    if self.peek()[1] == "(":
                        self.skip_balanced("(", ")")
                    self.directives()
                    ops.append(h.Op(t[1], name, self.selection_set(), t[2]))
                else:
                    raise h.Untranslatable(f"GraphQL: unexpected {t[1]!r}")
            return ops, frags, on

        def selection_set(self):
            self.take("{")
            out = []
            while self.peek()[1] != "}":
                if self.peek()[0] == "eof":
                    raise h.Untranslatable("GraphQL: unclosed selection")
                if self.peek()[0] == "spread":
                    self.take()
                    if self.peek()[1] == "on":
                        self.take()
                        on = self.take()[1]
                        self.directives()
                        out.append(Inline(on, self.selection_set()))
                    elif self.peek()[0] == "name":
                        out.append(h.Spread(self.take()[1]))
                        self.directives()
                    elif self.peek()[1] == "{" or self.peek()[1] == "@":
                        self.directives()
                        out.append(Inline("", self.selection_set()))
                    else:
                        out.append(h.Spread(""))        # `...${fragment}`: the name is known at run time only
                    continue
                name_tok = self.take()
                alias, name = "", name_tok[1]
                if self.peek()[1] == ":":
                    self.take()
                    alias, name = name, self.take()[1]
                args = self.arguments() if self.peek()[1] == "(" else {}
                dirs = self.directives()
                sel = self.selection_set() if self.peek()[1] == "{" else []
                out.append(h.Field(name, alias, args, sel, name_tok[2], dirs))
            self.take("}")
            return out
    return P, Inline, h


def _skip(rel: str, text: str) -> bool:
    from .coverage import _is_test, _ts_reader_skips
    return _is_test(rel) or (rel.endswith(JS) and _ts_reader_skips(rel, text[:600]))


def operations(src) -> dict:
    """{"operations": [...], "fragments": {name: {"on", "at", "fields": [(field, line)], "inline": [...], "spreads"}},
    "unparsed": [{"at", "why"}]} of one repository."""
    P, Inline, h = _parser()
    ops, frags, unparsed = [], {}, []
    for rel in src.files:
        if not rel.endswith(JS + DOCS) or "node_modules" in rel:
            continue
        try:
            with open(os.path.join(str(src.root), rel), "rb") as fh:
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if not rel.endswith(DOCS) and not CONTEXT.search(text):
            continue
        if _skip(rel, text):
            continue
        for off, body in h.documents(rel, text):
            line_of = lambda o, off=off: text.count("\n", 0, off + o) + 1      # noqa: E731
            dyn = "${" in text[off:off + len(body)]
            try:
                got, fr, on = P(body).document()
            except h.Untranslatable as e:
                for mm in re.finditer(r"(?m)^\s*(query|mutation|subscription)\b", body):
                    unparsed.append({"at": at(rel, line_of(mm.start(1))), "why": DYNAMIC if dyn else NO_PARSE, "note": str(e)[:80]})
                continue
            starts = {line_of(op.at) for op in got}
            for mm in re.finditer(r"(?m)^\s*(query|mutation|subscription)\s*\{", body):      # a field named so, inside a selection
                if line_of(mm.start(1)) not in starts:
                    unparsed.append({"at": at(rel, line_of(mm.start(1))), "why": KEYWORD_FIELD})
            for name, (sel, o) in fr.items():
                frags[name] = {"on": on.get(name, ""), "at": at(rel, line_of(o)), **_shape(sel, Inline, h, line_of)}
            for op in got:
                shape = _shape(op.sel, Inline, h, line_of)
                ops.append({"at": at(rel, line_of(op.at)), "file": rel, "line": line_of(op.at), "kind": op.kind,
                            "name": op.name, "roots": [{"field": f.name, "alias": f.alias, "line": line_of(f.at)}
                                                       for f in op.sel if isinstance(f, h.Field)],
                            "dynamic": any(isinstance(f, h.Spread) and not f.name for f in op.sel),
                            **{k: v for k, v in shape.items() if k != "fields"}})
    return {"operations": ops, "fragments": frags, "unparsed": unparsed}


def _shape(sel: list, Inline, h, line_of) -> dict:
    """Fields directly on the selection (for a fragment's type), inline fragments with a type, and the spreads below."""
    fields, inline, spreads = [], [], set()

    def walk(items, top):
        for f in items:
            if isinstance(f, h.Spread):
                if f.name:
                    spreads.add(f.name)
            elif isinstance(f, Inline):
                if f.on:
                    inline.append({"on": f.on, "fields": [(x.name, line_of(x.at)) for x in f.sel if isinstance(x, h.Field)]})
                walk(f.sel, top)
            else:
                if top:
                    fields.append((f.name, line_of(f.at)))
                walk(f.sel, False)
    walk(sel, True)
    return {"fields": fields, "inline": inline, "spreads": sorted(spreads)}


# -- the backend's schema -----------------------------------------------------------------------------------------------

def schema(m: Map, src) -> dict:
    """{"roots": {kind: {norm field: entry id or ""}}, "types": {type name: {norm field: entry id}}, "library": [...]}"""
    gql = [e for e in m.of_type("entry") if e["name"].startswith("GRAPHQL ")]
    by_class: dict[str, str] = {}                        # class (or Type.field) -> entry id
    types: dict[str, dict[str, str]] = defaultdict(dict)
    for e in gql:
        what = e["name"].split(" ", 1)[1]
        by_class[what] = e["id"]
        if "." in what:
            cls, f = what.rsplit(".", 1)
            types[cls][norm(f)] = e["id"]
    roots: dict[str, dict[str, str]] = {k: {} for k in ROOT_NAMES}
    libs = []
    py = [f for f in src.files if f.endswith(".py")]
    if py:
        got = _graphene(src, py, types, by_class)
        if got:
            libs.append("graphene")
            for k, v in got.items():
                roots[k].update(v)
    rb = [f for f in src.files if f.endswith(".rb")]
    if rb:
        got, names = _ruby(src, rb, types, by_class)
        if got:
            libs.append("graphql-ruby")
            for k, v in got.items():
                roots[k].update(v)
        for cls, gname in names.items():         # the type's GraphQL name -> its fields, for fragments `on <Type>`
            if cls in types:
                types.setdefault(gname, {}).update(types[cls])
    if not any(roots.values()) and not types:
        return {}
    return {"roots": roots, "types": dict(types), "library": libs}


def _graphene(src, files: list[str], types: dict, by_class: dict) -> dict:
    classes: dict[str, dict] = defaultdict(lambda: {"bases": set(), "fields": {}})
    named: dict[str, set[str]] = {k: set() for k in ROOT_NAMES}
    for rel in files:
        from ..discover.base import is_test_path
        if is_test_path(rel):
            continue
        text = "\n".join(src.lines(rel))
        if "graphene" not in text and "ObjectType" not in text and "Schema(" not in text and "schema(" not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                c = classes[node.name]
                c["bases"].update(_last(b) for b in node.bases if _last(b))
                for s in node.body:
                    if isinstance(s, (ast.Assign, ast.AnnAssign)) and isinstance(getattr(s, "value", None), ast.Call):
                        tgts = s.targets if isinstance(s, ast.Assign) else [s.target]
                        f = s.value.func
                        mut = _last(f.value) if isinstance(f, ast.Attribute) and f.attr == "Field" else ""
                        mut = mut if mut[:1].isupper() else ""          # `SomeMutation.Field()`, not `graphene.Field(T)`
                        for t in tgts:
                            if isinstance(t, ast.Name):
                                c["fields"][t.id] = mut
            elif isinstance(node, ast.Call) and re.search(r"schema$", _last(node.func) or "", re.I):
                for kw in node.keywords:
                    if kw.arg in named and _last(kw.value):
                        named[kw.arg].add(_last(kw.value))
                if node.args and isinstance(node.args[0], ast.Name):
                    named["query"].add(node.args[0].id)
    out: dict[str, dict[str, str]] = {}
    for kind, names in ROOT_NAMES.items():
        root = (named[kind] or {n for n in names if n in classes}) & set(classes)
        fam, todo = set(), list(root)
        while todo:
            c = todo.pop()
            if c in fam or c not in classes:
                continue
            fam.add(c)
            todo.extend(classes[c]["bases"])
        got: dict[str, str] = {}
        for c in fam:
            for f, mut in classes[c]["fields"].items():
                key = norm(f)
                if mut:
                    if by_class.get(mut) or not (got.get(key) or "").startswith("entry:"):
                        got[key] = by_class.get(mut) or "class:" + mut
                elif not got.get(key):
                    got[key] = types.get(c, {}).get(key, "")
            for key, eid in types.get(c, {}).items():       # a resolver whose field is declared in a base
                got.setdefault(key, eid)
                got[key] = got[key] or eid
        if got:
            out[kind] = got
    return out


def _last(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _last(node.value)
    return ""


RB_CLASS = re.compile(r"^\s*class\s+([\w:]+)(?:\s*<\s*([\w:]+))?", re.M)
RB_MODULE = re.compile(r"^(\s*)module\s+([\w:]+)", re.M)
RB_NAME = re.compile(r"""^\s*graphql_name\s+["'](\w+)["']""", re.M)
RB_FIELD = re.compile(r"""^\s*field\s+:(\w+)\b([^\n]*)""", re.M)
RB_BOUND = re.compile(r"""\b(resolver|mutation|subscription)\s*:\s*(?:::)?([\w:]+)""")
RB_ROOT = re.compile(r"^\s*(query|mutation|subscription)\s*\(?\s*(?:::)?([\w:]+)", re.M)


def _ruby(src, files: list[str], types: dict, by_class: dict) -> tuple[dict, dict]:
    """Root fields of a graphql-ruby schema; and each type class's GraphQL name."""
    from ..discover.base import is_test_path
    texts = {}
    for rel in files:
        if is_test_path(rel):
            continue
        t = "\n".join(src.lines(rel))
        if "graphql_name" in t or re.search(r"^\s*field\s+:", t, re.M) or "GraphQL::Schema" in t:
            texts[rel] = t
    classes: dict[str, tuple[str, str]] = {}            # full class name -> (file, text)
    names: dict[str, str] = {}
    declared: dict[str, set[str]] = {k: set() for k in ROOT_NAMES}
    for rel, t in texts.items():
        mods = [mm.group(2) for mm in RB_MODULE.finditer(t)]
        for mm in RB_CLASS.finditer(t):
            full = "::".join(mods + [mm.group(1)])
            classes[full] = (rel, t)
            gn = RB_NAME.search(t)
            names[full] = gn.group(1) if gn else re.sub(r"Type$", "", full.rsplit("::", 1)[-1])
            break           # one class a file (the usual layout); the rest of the file is that class's
        if re.search(r"<\s*GraphQL::Schema\s*$", t, re.M) or "GraphQL::Schema\n" in t:
            for mm in RB_ROOT.finditer(t):
                declared[mm.group(1)].add(mm.group(2))
    ends = defaultdict(list)                              # `Resolvers::X` written inside a module: by its tail
    for e, eid in by_class.items():
        if "." not in e:
            ends[e.rsplit("::", 1)[-1]].append((e, eid))

    def entry_of(const: str) -> str:
        if const in by_class:
            return by_class[const]
        got = [eid for e, eid in ends.get(const.rsplit("::", 1)[-1], []) if e.endswith("::" + const) or e == const]
        return got[0] if len(got) == 1 else ""
    out: dict[str, dict[str, str]] = {}
    for kind, root_names in ROOT_NAMES.items():
        roots = [c for c in classes if c in declared[kind] or any(c.endswith("::" + d) for d in declared[kind])] or \
                [c for c in classes if names.get(c) == root_names[0] or c.rsplit("::", 1)[-1] in root_names[1:2]]
        got: dict[str, str] = {}
        for c in roots:
            _rel, t = classes[c]
            for mm in RB_FIELD.finditer(t):
                b = RB_BOUND.search(mm.group(2))
                key = norm(mm.group(1))
                got[key] = (entry_of(b.group(2)) or "class:" + b.group(2)) if b else types.get(c, {}).get(key, "")
        if got:
            out[kind] = got
    return out, names


def collect(m: Map, src) -> dict:
    """The operations this repository sends and the schema it serves (either may be empty); units for the operations."""
    out = {}
    ops = operations(src)
    if ops["operations"] or ops["unparsed"]:
        out["sends"] = ops
        for op in ops["operations"]:
            m.add({"id": _op_id(m.repo, op), "type": "unit", "kind": "graphql operation", "name": f"{op['kind']} {op['name'] or '(anonymous)'}",
                   "at": op["at"], "found": "parsed"})
    sch = schema(m, src)
    if sch:
        out["serves"] = sch
    return out


def _op_id(repo: str, op: dict) -> str:
    return f"unit:{repo}/{op['file']}#{op['kind']} {op['name'] or op['line']}"


# -- across the map -----------------------------------------------------------------------------------------------------

def join(m: Map, nested: bool = True) -> dict:
    """Links from each operation to the entry points serving its fields. Returns counts; per operation place, the
    reason it is not linked ("" when it is), at `m.product["graphql"]["outcome"][repo]`."""
    blocks = [(r["repo"], r.get("graphql") or {}) for r in m.product.get("repos") or []] or [(m.repo, m.product.get("graphql") or {})]
    merged = bool(m.product.get("repos"))
    serves = [(repo, b["serves"]) for repo, b in blocks if b.get("serves")]
    counts = Counter()
    outcome: dict[str, dict[str, str]] = {}
    for repo, b in blocks:
        sends = b.get("sends")
        if not sends:
            continue
        mine = outcome.setdefault(repo, {})
        for u in sends.get("unparsed") or []:
            mine[u["at"]] = u["why"]
        frags = sends.get("fragments") or {}
        order = sorted(serves, key=lambda x: x[0] != repo)       # its own repository first
        for op in sends["operations"]:
            counts["operations"] += 1
            uid = _op_id(repo, op)
            if uid not in m.things:
                m.add({"id": uid, "type": "unit", "kind": "graphql operation", "name": f"{op['kind']} {op['name']}",
                       "at": (f"{repo}:" if merged else "") + op["at"], "found": "parsed"})
            whys = []
            if not serves:
                whys.append(NO_SCHEMA)
            for f in op["roots"] if serves else ():
                counts["root_fields"] += 1
                key, hit, declared = norm(f["field"]), None, ""
                for srepo, sch in order:
                    eid = ((sch.get("roots") or {}).get(op["kind"]) or {}).get(key)
                    if eid and not eid.startswith("class:"):
                        hit = (srepo, eid)
                        break
                    if eid is not None:
                        declared = declared or (NOT_ENTRY if eid else NO_RESOLVER)
                if hit is None:
                    whys.append(INTROSPECTION if f["field"].startswith("__") else declared or NOT_FOUND)
                    continue
                counts["root_fields_linked"] += 1
                _link(m, uid, hit[1], repo, hit[0], op, f["field"], f["line"], merged, "root field")
            if not op["roots"] and serves:
                whys.append(DYNAMIC if op.get("dynamic") else NOT_FOUND)
            elif op.get("dynamic") and whys:
                whys = [DYNAMIC]
            mine[op["at"]] = whys[0] if whys else ""
            if not whys:
                counts["operations_linked"] += 1
            if nested and serves:
                for on, field, line in _typed_fields(op, frags):
                    for srepo, sch in order:
                        eid = (sch.get("types") or {}).get(on, {}).get(norm(field))
                        if eid:
                            counts["nested_links"] += _link(m, uid, eid, repo, srepo, op, f"{on}.{field}", line, merged, "field on a fragment type")
                            break
    if blocks:
        m.product.setdefault("graphql", {})["outcome"] = outcome
    return dict(counts)


def _typed_fields(op: dict, frags: dict):
    """(type, field, (file, line)) of the fields the operation selects on a named type: its inline fragments and the
    fragments it spreads, followed through fragments that spread others."""
    out, seen, todo = [], set(), list(op.get("spreads") or [])
    for inl in op.get("inline") or []:
        out += [(inl["on"], f, (op["file"], ln)) for f, ln in inl["fields"]]
    while todo:
        n = todo.pop()
        if n in seen or n not in frags:
            continue
        seen.add(n)
        fr = frags[n]
        file = fr["at"].rsplit(":", 1)[0]
        out += [(fr["on"], f, (file, ln)) for f, ln in fr.get("fields") or []]
        for inl in fr.get("inline") or []:
            out += [(inl["on"], f, (file, ln)) for f, ln in inl["fields"]]
        todo += fr.get("spreads") or []
    return out


def _link(m: Map, uid: str, eid: str, repo: str, srepo: str, op: dict, field: str, line, merged: bool, how: str) -> int:
    file, ln = line if isinstance(line, tuple) else (op["file"], line)
    where = (f"{repo}:" if merged else "") + at(file, ln)
    n = len(m.links)
    m.link({"type": "calls", "from": uid, "to": eid, "op": f"{op['kind']} {op['name']}: {field}", "at": where, "found": "parsed",
            "call": {"kind": "graphql", "operation": op["kind"], "field": field}, "match": f"GraphQL {how} {field}",
            **({"across_repos": True} if srepo != repo else {})})
    return len(m.links) - n


def outcome_of(m: Map, repo: str) -> dict[str, str] | None:
    got = (m.product.get("graphql") or {}).get("outcome")
    if got is None:
        return None
    return got.get(repo, {})
