"""Call graph and entry points for Ruby (Rails).

Registered with `origins.LANGS` when this module is imported (origins.py imports it last).

Entry points:
* controller actions: `config/routes.rb` read for `resources` / `resource` (their default actions, `only:` / `except:`,
  `controller:`, `module:`, `path:`, nesting), `namespace`, `scope`, verb routes (`get "p" => "c#a"`, `get "p", to:
  "c#a"`, `get :action` inside `member` / `collection`) and `root`. An action is a public method of a class under
  `app/controllers`. A controller the routes do name has only its routed actions as entry points; one they do not name
  (routes drawn elsewhere, an engine) has every public method, named `ANY <controller>#<action>`.
* jobs: `perform` of a class that inherits an `ApplicationJob` / `ActiveJob::Base` or includes `Sidekiq::Job` /
  `Sidekiq::Worker`; each public method of a mailer (`ApplicationMailer` / `ActionMailer::Base`), which
  `deliver_later` runs as a job;
* rake tasks: `task :name do ... end` in `*.rake` files (cli), `namespace` prefixes kept;
* `bin/` and `script/` files are not read as entry points.

A call is followed when the receiver says which class it is: none or `self` (the class, its superclasses and the
modules it includes), a constant (`Order.place` -> `def self.place`; `Mailer.action` -> the mailer's instance
method; `Foo.new` -> `initialize`), a local assigned from `Foo.new` / `Foo.find...` (an instance of Foo). A receiver of
unknown type is followed by a method name unique in the repository. Not followed: callbacks (`before_action`,
`after_commit`), `send` / `public_send`, methods made by `define_method`, `perform_later` (the job is its own entry
point).
"""

from __future__ import annotations

import os
import re
from collections import defaultdict

from tree_sitter import Language, Node, Parser

from . import origins
from .base import is_test_path, read_text
from .origins import Entry, Fn, Lang, _http_name, _join_path, _t

_RESOURCE_ACTIONS = {
    "index": ("GET", ""), "new": ("GET", "/new"), "create": ("POST", ""), "show": ("GET", "/:id"),
    "edit": ("GET", "/:id/edit"), "update": ("PATCH", "/:id"), "destroy": ("DELETE", "/:id")}
_SINGULAR_ACTIONS = {
    "new": ("GET", "/new"), "create": ("POST", ""), "show": ("GET", ""), "edit": ("GET", "/edit"),
    "update": ("PATCH", ""), "destroy": ("DELETE", "")}
_JOB_BASES = re.compile(r"^(?:ApplicationJob|ActiveJob::Base|\w+Job)$")
_MAILER_BASES = re.compile(r"^(?:ApplicationMailer|ActionMailer::Base|\w+Mailer)$")
_SIDEKIQ = re.compile(r"^Sidekiq::(?:Job|Worker)$")
_GQL_RESOLVER = re.compile(r"^GraphQL::Schema::(?:Resolver|Mutation|RelayClassicMutation|Subscription)$")
_GQL_TYPE = re.compile(r"^GraphQL::Schema::(?:Object|Interface)$|^GraphQL::Types::Relay::Base(?:Edge|Connection)$")
_CALLBACK = re.compile(r"^(?:prepend_|append_)?(?:before|around|after)_action$")
_INSTANCE_OF = {"new", "find", "find_by", "find_by!", "first", "first!", "last", "last!", "take", "take!", "create",
                "create!", "find_or_create_by", "find_or_create_by!", "find_or_initialize_by", "sole", "find_sole_by"}


def _underscore(name: str) -> str:
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z\d])([A-Z])", r"\1_\2", s).lower()


def _sym(text: str) -> str:
    return text.strip().lstrip(":").strip("\"'")


def _syms(text: str) -> list[str]:
    """`%i[a b]`, `[:a, :b]`, `:a`: the names."""
    m = re.match(r"%[iIwW][\[(]([^\])]*)[\])]", text.strip())
    if m:
        return m.group(1).split()
    return [_sym(x) for x in re.findall(r":\w+|\"\w+\"|'\w+'", text)]


def _opt(line: str, key: str) -> str | None:
    m = re.search(rf"\b{key}:\s*(%[iIwW][\[(][^\])]*[\])]|\[[^\]]*\]|:\w+|\"[^\"]*\"|'[^']*')", line)
    return m.group(1) if m else None


def parse_routes(text: str) -> dict[str, list[tuple[str, str]]]:
    """`controller path#action` -> [(verb, path)] from a routes file, as far as its lines say (module docstring)."""
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    # each open block: (path prefix, module prefix, resource name for a nested route, member / collection / "")
    stack: list[tuple[str, str, str, str]] = [("", "", "", "")]
    for raw in text.split("\n"):
        line = re.sub(r"\s#.*$", "", raw).strip()
        if not line or line.startswith("#"):
            continue
        opens = bool(re.search(r"\bdo(\s*\|[^|]*\|)?\s*$", line))
        if line == "end" or line.startswith("end "):
            if len(stack) > 1:
                stack.pop()
            continue
        path, mod, res, inner = stack[-1]
        nxt = (path, mod, res, inner)
        m = re.match(r"(namespace)\s*\(?\s*[:\"']?(\w+)", line)
        if m:
            nxt = (_join_path(path, "/" + (_sym(_opt(line, "path") or "") or m.group(2))), _join_path(mod, m.group(2)), "", "")
        elif re.match(r"scope\b", line):
            sm = re.match(r"scope\s*\(?\s*[\"']([^\"']*)[\"']", line)
            p2 = sm.group(1) if sm else _sym(_opt(line, "path") or "")
            m2 = _sym(_opt(line, "module") or "")
            nxt = (_join_path(path, "/" + p2.strip("/")) if p2 else path, _join_path(mod, m2) if m2 else mod, res, inner)
        elif re.match(r"(member|collection)\b", line):
            nxt = (path, mod, res, line.split()[0])
        elif re.match(r"resources?\s", line) or re.match(r"resources?\(", line):
            singular = line.startswith("resource ") or line.startswith("resource(")
            rm = re.match(r"resources?\s*\(?\s*:(\w+)", line)
            if rm is None:
                if opens:
                    stack.append(nxt)
                continue
            name = rm.group(1)
            ctrl = _sym(_opt(line, "controller") or "") or (name if not singular else _plural(name))
            m2 = _sym(_opt(line, "module") or "")
            cmod = _join_path(mod, m2) if m2 else mod
            seg = "/" + (_sym(_opt(line, "path") or "") or name)
            base = _join_path(path, seg)
            actions = _SINGULAR_ACTIONS if singular else _RESOURCE_ACTIONS
            only, exc = _opt(line, "only"), _opt(line, "except")
            names = list(actions)
            if only is not None:
                names = [a for a in names if a in _syms(only)]
            if exc is not None:
                names = [a for a in names if a not in _syms(exc)]
            cpath = _join_path(cmod, ctrl).strip("/")
            for a in names:
                verb, suffix = actions[a]
                out[f"{cpath}#{a}"].append((verb, base + suffix))
            nested = base if singular else f"{base}/:{_singular(name)}_id"
            nxt = (nested, mod, cpath, "")
            # a member route of the resource names `id`, a collection route does not
            nxt = (nxt[0], nxt[1], nxt[2], "") if not opens else nxt
            if opens:
                stack.append((nested, mod, cpath, "" if singular else ":" + base))
                continue
        else:
            vm = re.match(r"(get|post|put|patch|delete|match)\s*\(?\s*(.*)$", line)
            rm = re.match(r"root\b\s*\(?\s*(.*)$", line)
            target, rpath, verb = None, "", ""
            if vm:
                verb, rest = vm.group(1).upper(), vm.group(2)
                hm = re.match(r"[\"']([^\"']*)[\"']\s*=>\s*[\"']([\w/]+#\w+)[\"']", rest)
                pm = re.match(r"[\"']([^\"']*)[\"']", rest)
                sm = re.match(r":(\w+)", rest)
                if hm:
                    rpath, target = hm.group(1), hm.group(2)
                elif pm:
                    rpath = pm.group(1)
                    to = _opt(rest, "to")
                    if to and "#" in to:
                        target = _sym(to)
                    elif _opt(rest, "action"):
                        target = f"{_sym(_opt(rest, 'controller') or '') or res.rpartition('/')[2]}#{_sym(_opt(rest, 'action'))}"
                    elif res:
                        target = f"{res.rpartition('/')[2]}#{rpath.strip('/').split('/')[-1]}"
                elif sm and res:            # `get :preview` in a member / collection block
                    rpath, target = sm.group(1), f"{res.rpartition('/')[2]}#{sm.group(1)}"
                if verb == "MATCH":
                    via = _opt(rest, "via")
                    verb = "|".join(v.upper() for v in _syms(via)) if via else "ANY"
            elif rm:
                rest = rm.group(1)
                to = _opt(rest, "to") or (re.match(r"[\"'][\w/]+#\w+[\"']", rest).group(0) if re.match(r"[\"'][\w/]+#\w+[\"']", rest) else None)
                if to:
                    verb, rpath, target = "GET", "/", _sym(to)
            if target and "#" in target:
                c, a = target.split("#", 1)
                cpath = _join_path(mod, c).strip("/") if not c.startswith("/") else c.strip("/")
                full = path
                if inner == "member" and stack[-1][3] == "" and len(stack) > 1 and stack[-2][3].startswith(":"):
                    full = stack[-2][3][1:] + "/:id"
                elif inner == "collection" and len(stack) > 1 and stack[-2][3].startswith(":"):
                    full = stack[-2][3][1:]
                out[f"{cpath}#{a}"].append((verb or "ANY", _join_path(full, rpath) if rpath != "/" else (full or "/")))
        if opens:
            stack.append(nxt)
    return out


def _plural(name: str) -> str:
    try:
        from .orm_rb_activerecord import pluralize
        return pluralize(name)
    except Exception:       # noqa: BLE001
        return name + "s"


def _singular(name: str) -> str:
    try:
        from .orm_rb_activerecord import singularize
        return singularize(name)
    except Exception:       # noqa: BLE001
        return name.rstrip("s")


class Ruby(Lang):
    name = "ruby"

    def __init__(self, index, rules):
        super().__init__(index, rules)
        import tree_sitter_ruby
        self.language = Language(tree_sitter_ruby.language())
        self.parser = Parser(self.language)
        self.classes: dict[str, dict] = {}                              # full name -> info
        self.short: dict[str, list[str]] = defaultdict(list)           # last segment -> full names
        self.methods: dict[tuple[str, str, bool], list[Fn]] = defaultdict(list)   # (class, name, singleton) -> fns
        self.public: dict[str, list[Fn]] = defaultdict(list)           # class -> public instance methods
        self.routes: dict[str, list[tuple[str, str]]] | None = None
        self.rake: list[tuple[str, Fn]] = []
        self.callbacks: dict[str, list[str]] = defaultdict(list)      # class -> `before_action` method names

    def _load_routes(self) -> None:
        self.routes = {}
        for rel in sorted(self.ix.files_seen):
            if re.search(r"(^|/)config/routes(/[\w/]+)?\.rb$", rel) and not is_test_path(rel):
                text = read_text(self.ix.root / rel) or ""
                for k, v in parse_routes(text).items():
                    self.routes.setdefault(k, []).extend(v)

    # -- per file --------------------------------------------------------------
    @staticmethod
    def _const(node: Node | None) -> str:
        return re.sub(r"^::", "", _t(node)) if node is not None else ""

    def parse(self, rel, src):
        if self.routes is None:
            self._load_routes()
        tree = self.parser.parse(src)
        is_test = is_test_path(rel) or bool(re.search(r"(^|/)(spec|test)/|_spec\.rb$|_test\.rb$", rel))
        self._walk(rel, tree.root_node, [], is_test, src)
        self.link(rel, src)
        at = self.ix.at_byte
        nodes, stack = [], [tree.root_node]
        while stack:
            n = stack.pop()
            stack.extend(n.children)
            nodes.append(n)
        # the names a method binds (assigned, parameters, block parameters): a bare name that is one is not a call
        local: dict[int, set[str]] = defaultdict(set)
        for n in nodes:
            if n.type == "identifier" and n.parent is not None and (
                    (n.parent.type in ("assignment", "operator_assignment") and n.parent.child_by_field_name("left") == n)
                    or n.parent.type in ("method_parameters", "block_parameters", "lambda_parameters", "optional_parameter",
                                         "keyword_parameter", "splat_parameter", "hash_splat_parameter", "block_parameter",
                                         "destructured_parameter", "left_assignment_list", "exception_variable")):
                owner = at(rel, n.start_byte)
                if owner is not None:
                    local[owner.id].add(_t(n))
        for n in nodes:
            if n.type == "assignment":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                owner = at(rel, n.start_byte)
                if owner is not None and owner.extra is not None and left is not None and left.type in ("identifier", "instance_variable") \
                        and right is not None:
                    typ = self._made(right)
                    if typ:
                        owner.extra["vars"][_t(left)] = typ
                continue
            if n.type not in ("call", "identifier"):
                continue
            owner = at(rel, n.start_byte)
            if owner is None or owner.module:
                continue
            line = n.start_point[0] + 1
            if n.type == "identifier":
                p = n.parent
                # a bare name that is not a variable of the method: a call to a method of the class (`current_user`)
                if p is None or p.type in ("method", "singleton_method", "pair", "method_parameters", "block_parameters") \
                        or (p.type == "call" and p.child_by_field_name("method") == n) or _t(n) in local.get(owner.id, ()):
                    continue
                owner.calls.append(("c", _t(n), "", line, 0))
                continue
            meth = n.child_by_field_name("method")
            if meth is None:
                continue
            name = _t(meth)
            recv = n.child_by_field_name("receiver")
            args = n.child_by_field_name("arguments")
            nargs = args.named_child_count if args is not None else 0
            if recv is None:
                qual = ""
            elif recv.type == "self":
                qual = "self"
            elif recv.type in ("constant", "scope_resolution"):
                qual = "#" + self._const(recv)
            elif recv.type in ("identifier", "instance_variable"):
                qual = _t(recv)
            else:
                qual = "?"
            owner.calls.append(("c", name, qual, line, nargs))

    def _made(self, node: Node) -> str:
        """`Foo.new(...)`, `Foo.find(...)`, `Foo.where(...).first`: an instance of Foo; "" otherwise."""
        n = node
        last = ""
        while n is not None and n.type == "call":
            meth = n.child_by_field_name("method")
            last = last or _t(meth)
            recv = n.child_by_field_name("receiver")
            if recv is not None and recv.type in ("constant", "scope_resolution"):
                return self._const(recv) if last in _INSTANCE_OF else ""
            n = recv
        return ""

    def _walk(self, rel: str, node: Node, names: list[str], is_test: bool, src: bytes, singleton: bool = False) -> None:
        for c in node.children:
            t = c.type
            if t in ("class", "module"):
                cname = self._const(c.child_by_field_name("name"))
                full = "::".join(names + [cname]) if cname else "::".join(names)
                sup = c.child_by_field_name("superclass")
                info = self.classes.setdefault(full, {"name": full, "file": rel, "supers": [], "kind": t,
                                                      "line": c.start_point[0] + 1})
                if sup is not None:
                    info["supers"].append(re.sub(r"^<\s*", "", _t(sup)).lstrip(":"))
                body = next((x for x in c.children if x.type == "body_statement"), None)
                if body is not None:
                    for s in body.children:        # `include Concern`: its methods are the class's
                        if s.type == "call" and _t(s.child_by_field_name("method")) in ("include", "extend", "prepend") \
                                and s.child_by_field_name("receiver") is None:
                            args = s.child_by_field_name("arguments")
                            for a in (args.named_children if args is not None else ()):
                                if a.type in ("constant", "scope_resolution"):
                                    info["supers"].append(self._const(a))
                self.short[full.rsplit("::", 1)[-1]].append(full)
                if body is not None:
                    self._class_body(rel, body, full.split("::"), is_test, src)
            elif t == "call" and _t(c.child_by_field_name("method")) in ("namespace", "task") and rel.endswith(".rake"):
                self._rake(rel, c, names, is_test)
            elif t in ("body_statement", "program", "do_block", "block_body"):
                self._walk(rel, c, names, is_test, src, singleton)

    def _class_body(self, rel: str, body: Node, names: list[str], is_test: bool, src: bytes) -> None:
        full = "::".join(names)
        public = True
        for s in body.children:
            t = s.type
            if t == "identifier" and _t(s) in ("private", "protected"):
                public = False
            elif t == "identifier" and _t(s) == "public":
                public = True
            elif t in ("method", "singleton_method"):
                self._method(rel, s, full, t == "singleton_method", public, is_test)
            elif t == "singleton_class":
                inner = next((x for x in s.children if x.type == "body_statement"), None)
                for m in (inner.children if inner is not None else ()):
                    if m.type == "method":
                        self._method(rel, m, full, True, True, is_test)
            elif t == "call" and _t(s.child_by_field_name("method")) in ("private", "protected") and s.child_by_field_name("arguments"):
                # `private def x` / `private :x`
                args = s.child_by_field_name("arguments")
                for a in args.named_children:
                    if a.type == "method":
                        self._method(rel, a, full, False, False, is_test)
                    else:
                        for f in self.public.get(full, []):
                            if f.name == _sym(_t(a)):
                                self.public[full].remove(f)
                                break
            elif t in ("class", "module"):
                self._walk(rel, _Wrap(s), names, is_test, src)
            if t == "call":
                self._callbacks(full, s)
                if _t(s.child_by_field_name("method")) == "field" and s.child_by_field_name("receiver") is None:
                    args = s.child_by_field_name("arguments")      # graphql-ruby `field :name, ...`
                    first = args.named_children[0] if args is not None and args.named_children else None
                    if first is not None and first.type == "simple_symbol":
                        self.classes.get(full, {}).setdefault("fields", set()).add(_sym(_t(first)))

    def _callbacks(self, cls: str, node: Node, depth: int = 0) -> None:
        """`before_action :x, :y` in a class (or in a concern's `included do ... end`): run before the class's actions."""
        meth = _t(node.child_by_field_name("method"))
        if meth == "included" and depth == 0:
            block = next((x for x in node.children if x.type in ("do_block", "block")), None)
            body = next((x for x in block.children if x.type in ("body_statement", "block_body")), None) if block else None
            for s in (body.children if body is not None else ()):
                if s.type == "call":
                    self._callbacks(cls, s, depth + 1)
            return
        if not _CALLBACK.match(meth):
            return
        args = node.child_by_field_name("arguments")
        for a in (args.named_children if args is not None else ()):
            if a.type == "simple_symbol":
                self.callbacks[cls].append(_sym(_t(a)))

    def _method(self, rel: str, node: Node, cls: str, singleton: bool, public: bool, is_test: bool) -> None:
        name = _t(node.child_by_field_name("name"))
        if not name:
            return
        params = node.child_by_field_name("parameters")
        nparams = -1 if params is None or any(p.type in ("splat_parameter", "hash_splat_parameter", "optional_parameter",
                                                                 "keyword_parameter") for p in params.named_children) \
            else params.named_child_count
        sep = "." if singleton else "#"
        fn = self.add_fn(Fn(rel, "ruby", name, f"{cls}{sep}{name}" if cls else name, cls, node, method=bool(cls),
                            nparams=nparams, test=is_test))
        fn.extra = {"vars": {}, "class": cls, "singleton": singleton}
        self.methods[(cls, name, singleton)].append(fn)
        if public and not singleton and cls:
            self.public[cls].append(fn)

    def _rake(self, rel: str, node: Node, prefix: list[str], is_test: bool) -> None:
        meth = _t(node.child_by_field_name("method"))
        args = node.child_by_field_name("arguments")
        first = args.named_children[0] if args is not None and args.named_children else None
        label = ""
        if first is not None:
            label = _t(first.child_by_field_name("key")) if first.type == "pair" else _t(first)
            label = _sym(label.rstrip(":"))
        block = next((x for x in node.children if x.type in ("do_block", "block")), None)
        if block is None or not label:
            return
        if meth == "namespace":
            body = next((x for x in block.children if x.type in ("body_statement", "block_body")), None)
            for s in (body.children if body is not None else ()):
                if s.type == "call" and _t(s.child_by_field_name("method")) in ("namespace", "task"):
                    self._rake(rel, s, prefix + [label], is_test)
            return
        name = ":".join(prefix + [label])
        fn = self.add_fn(Fn(rel, "ruby", f"rake {name}", f"rake {name}", "", block, nparams=0, test=is_test, inline=True))
        fn.extra = {"vars": {}, "class": "", "singleton": False}
        self.rake.append((name, fn))

    def finish(self) -> None:
        routes = self.routes or {}
        by_ctrl: dict[str, list[str]] = defaultdict(list)
        for k in routes:
            by_ctrl[k.split("#")[0]].append(k.split("#", 1)[1])
        ctrls = {c: _underscore(c.removesuffix("Controller")).replace("::", "/") for c, info in self.classes.items()
                 if c.endswith("Controller") and "/controllers/" in "/" + info.get("file", "")}
        bases: set[str] = set()         # controllers a routed controller inherits its actions from
        for cls, cpath in sorted(ctrls.items()):
            for action in by_ctrl.get(cpath, ()):
                fns = self._in(cls, action, False)
                if not fns:
                    continue        # rendered by an implicit template, or the action is not in the repository
                fn = fns[0]
                bases.update(c for c in self._ancestors(cls)[1:])
                for cb in dict.fromkeys(cb for c in self._ancestors(cls) for cb in self.callbacks.get(c, ())):
                    for f in self._in(cls, cb, False)[:1]:      # said as a guess: the framework makes the call
                        self.ix.framework_edges.setdefault((f.id, fn.id), f"{cb} runs before the action")
                for verb, path in dict.fromkeys(routes[f"{cpath}#{action}"]):
                    path = path if path.startswith("/") else "/" + path
                    self.ix.entries.append(Entry("http", _http_name(verb, path), fn.file, fn.start, targets=[fn],
                                                 path=path, method=verb))
        for cls, fns in self.public.items():
            info = self.classes.get(cls) or {}
            fam = self._ancestors(cls)
            file = info.get("file", "")
            if cls in ctrls:
                if ctrls[cls] in by_ctrl or cls in bases:
                    continue
                for fn in fns:      # a controller the routes do not name: every public method, said as ANY
                    self.ix.entries.append(Entry("http", f"ANY {ctrls[cls]}#{fn.name}", fn.file, fn.start, targets=[fn],
                                                 path=None, method="ANY"))
            elif any(_MAILER_BASES.match(s) for s in fam) and "/mailers/" in "/" + file:
                for fn in fns:
                    self.ix.entries.append(Entry("job", f"mailer {fn.symbol}", fn.file, fn.start, targets=[fn]))
            elif any(_JOB_BASES.match(s) or _SIDEKIQ.match(s) for s in fam) or "/jobs/" in "/" + file or "/workers/" in "/" + file:
                for fn in fns:
                    if fn.name == "perform":
                        self.ix.entries.append(Entry("job", fn.symbol, fn.file, fn.start, targets=[fn]))
        for name, fn in self.rake:
            self.ix.entries.append(Entry("cli", f"rake {name}", fn.file, fn.start, targets=[fn]))
        self._graphql_entries()

    def _graphql_entries(self) -> None:
        """graphql-ruby: a resolver, mutation or subscription class (`resolve`, or `subscribe` and `update`; its own or inherited; a base that other classes of the
        repository extend is not one) is `GRAPHQL <Class>`; a method of an object or interface type that a `field :name`
        of the class declares is `GRAPHQL <Class>.<name>` (the executor calls it for every query selecting the field)."""
        parents = {self._lookup(s, c.rpartition("::")[0]) for c, i in self.classes.items() for s in i.get("supers", ())}
        for cls, info in self.classes.items():
            fam = self._ancestors(cls)[1:]
            if is_test_path(info.get("file", "")):
                continue
            if any(_GQL_RESOLVER.match(s) for s in fam) and cls not in parents:
                fns = [f for n in ("resolve", "subscribe", "update") for f in self._in(cls, n, False)[:1] if not f.test]
                if fns:
                    self.ix.entries.append(Entry("http", f"GRAPHQL {cls}", info["file"], info.get("line") or fns[0].start,
                                                 targets=fns[:2], method="GRAPHQL"))
            elif info.get("fields") and any(_GQL_TYPE.match(s) for s in fam):
                for name in sorted(info["fields"]):
                    for fn in self.methods.get((cls, name, False), ())[:1]:
                        if not fn.test:
                            self.ix.entries.append(Entry("http", f"GRAPHQL {cls}.{name}", fn.file, fn.start, targets=[fn],
                                                         method="GRAPHQL"))

    # -- resolution -----------------------------------------------------------
    def _lookup(self, name: str, near: str = "") -> str | None:
        """A constant as written, from inside class `near`: the nearest enclosing namespace first, then the top level."""
        name = name.lstrip(":")
        parts = near.split("::") if near else []
        while True:
            cand = "::".join(parts + [name]) if parts else name
            if cand in self.classes:
                return cand
            if not parts:
                break
            parts = parts[:-1]
        tails = self.short.get(name.rsplit("::", 1)[-1], [])
        tails = [t for t in tails if t.endswith(name)]
        return tails[0] if len(tails) == 1 else None

    def _ancestors(self, cls: str) -> list[str]:
        out, todo, seen = [], [cls], set()
        while todo and len(out) < 20:
            c = todo.pop(0)
            if c in seen:
                continue
            seen.add(c)
            out.append(c)
            for s in (self.classes.get(c) or {}).get("supers", ()):
                full = self._lookup(s, c.rpartition("::")[0])
                out_name = full or s
                if full:
                    todo.append(full)
                elif out_name not in out:
                    out.append(out_name)
        return out

    def _in(self, cls: str, name: str, singleton: bool) -> list[Fn]:
        for c in self._ancestors(cls):
            got = self.methods.get((c, name, singleton))
            if got:
                return got[: self.ix.settings.max_overrides]
        return []

    def resolve(self, fn, call):
        kind, name, qual, _line, nargs = call
        cls = fn.extra["class"] if fn.extra else ""
        single = bool(fn.extra and fn.extra.get("singleton"))
        if qual in ("", "self"):
            if not cls:
                return []
            return self._in(cls, name, single) or ([] if single else self._in(cls, name, True) if qual == "" else [])
        if qual.startswith("#"):
            target = self._lookup(qual[1:], cls)
            if target is None:
                return []
            if name == "new":
                return self._in(target, "initialize", False)
            got = self._in(target, name, True)
            if not got and any(_MAILER_BASES.match(s) for s in self._ancestors(target)):
                got = self._in(target, name, False)     # `Mailer.action(...)`: Rails calls the instance method
            elif got and not self.methods.get((target, name, True)):
                # `Service.call(...)` reaching an inherited `def self.call = new(...).call...`: the instance is the
                # receiver's class, so its own instance method of that name (or `call`) is what runs
                own = self.methods.get((target, name.rstrip("!"), False)) or self.methods.get((target, "call", False))
                if own:
                    got = list(got) + list(own[: self.ix.settings.max_overrides])
            return got
        if qual != "?":
            t = fn.extra["vars"].get(qual) if fn.extra else None
            if t:
                target = self._lookup(t, cls)
                return self._in(target, name, False) if target else []
        if name in self.ix.ambiguous or len(name) < 5 or name.endswith("?"):
            return []
        return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=1)


class _Wrap:
    """A node holding one child, so a nested class is walked by the same code as a top-level one."""

    def __init__(self, child):
        self.children = [child]


origins.LANGS["ruby"] = Ruby
