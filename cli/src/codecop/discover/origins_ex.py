"""Call graph and entry points for Elixir (Phoenix, LiveView, Oban, OTP).

Registered with `origins.LANGS` when this module is imported (origins.py imports it last).

Entry points:
* the Phoenix router (`use ..., :router` or `Phoenix.Router`): `scope "/p", Alias do`, `live "/p", Mod, :action`
  (the LiveView's `mount` and `handle_params` as `GET /p`, each `handle_event("name", ...)` clause as `WS /p (event
  name)`), verb routes `get "/p", Controller, :action`, `resources "/p", Controller` (their default actions, `only:` /
  `except:`);
* a LiveView or LiveComponent module no route names (`use X, :live_view` / `:live_component`, `use Phoenix.LiveView`):
  its `handle_event` clauses, named by the module;
* `handle_info` / `handle_call` / `handle_cast` of a LiveView or a `GenServer` (consumer: a message sent to the process);
* `perform/1` of an `Oban.Worker` (job), `run/1` of a `Mix.Task` (cli), `start/2` of an `Application` (main).

A call is followed when it names its module (`Accounts.get_user(...)` through `alias`, `alias A.{B, C}`, `as:`,
`__MODULE__`), is local (`helper(x)`, a pipe `x |> helper()`), or is a function of an `import`ed module. Not followed:
a module held in a variable, `apply/3`, a message sent with `send` / `GenServer.call` (the receiving callback is an
entry point of its own), PubSub broadcasts.
"""

from __future__ import annotations

import re
from collections import defaultdict

from tree_sitter import Language, Node, Parser

from . import origins
from .base import is_test_path
from .orm_ex_ecto import call_args, call_target, kids, string_text, t
from .origins import Entry, Fn, Lang, _http_name, _join_path

_DEFS = {"def", "defp"}
_SPECIAL = {"def", "defp", "defmacro", "defmacrop", "defmodule", "defstruct", "defdelegate", "defimpl", "defprotocol",
            "defguard", "defexception", "alias", "import", "require", "use", "if", "unless", "case", "cond", "with",
            "for", "fn", "quote", "unquote", "raise", "reraise", "throw", "try", "receive", "send", "spawn", "super",
            "is_nil", "is_map", "is_list", "is_binary", "is_atom", "is_integer", "elem", "hd", "tl", "length", "map_size",
            "not", "and", "or", "in", "when", "__MODULE__", "assign", "assign_new", "push_navigate", "push_patch",
            "put_flash", "to_form", "connected?", "stream", "stream_insert", "attr", "slot", "embed_templates"}
_PHX_RESOURCE = {"index": ("GET", ""), "show": ("GET", "/:id"), "new": ("GET", "/new"), "create": ("POST", ""),
                 "edit": ("GET", "/:id/edit"), "update": ("PATCH", "/:id"), "delete": ("DELETE", "/:id")}


def _name_arity(head: Node | None) -> tuple[str, int]:
    """`name(a, b)`, `name`, `name(a) when guard`: (name, arity)."""
    if head is None:
        return "", 0
    if head.type == "binary_operator" and t(head.child_by_field_name("operator")) == "when":
        head = head.child_by_field_name("left")
    if head is None:
        return "", 0
    if head.type == "identifier":
        return t(head), 0
    if head.type == "call":
        mod, name = call_target(head)
        if mod:
            return "", 0
        pos, _kw, _do = call_args(head)
        return name, len(pos)
    return "", 0


def _atom(n: Node | None) -> str:
    return t(n).lstrip(":") if n is not None and n.type == "atom" else ""


class Elixir(Lang):
    name = "elixir"

    def __init__(self, index, rules):
        super().__init__(index, rules)
        import tree_sitter_elixir
        self.language = Language(tree_sitter_elixir.language())
        self.parser = Parser(self.language)
        self.mods: dict[str, dict] = {}                                 # module -> {file, uses, aliases, imports}
        self.funcs: dict[tuple[str, str], list[Fn]] = defaultdict(list)    # (module, name) -> clauses
        self.routers: list[tuple[str, Node, str]] = []                 # (file, router do-block, module)
        self.trees: dict[str, object] = {}

    # -- per file --------------------------------------------------------------
    def parse(self, rel, src):
        tree = self.parser.parse(src)
        is_test = is_test_path(rel) or bool(re.search(r"(^|/)test/|_test\.exs$", rel))
        self._modules(rel, tree.root_node, "", is_test)
        self.link(rel, src)
        at = self.ix.at_byte
        stack = [tree.root_node]
        while stack:
            n = stack.pop()
            stack.extend(n.children)
            if n.type == "unary_operator" and t(n.child_by_field_name("operator")) == "&":
                # `&helper/1`, `&Mod.fun/2`: the function is handed on, and taken to run
                inner = n.child_by_field_name("operand")
                if inner is not None and inner.type == "binary_operator" and t(inner.child_by_field_name("operator")) == "/":
                    left = inner.child_by_field_name("left")
                    owner = at(rel, n.start_byte)
                    if owner is not None and left is not None and not owner.module:
                        if left.type == "identifier":
                            owner.calls.append(("r", t(left), "", n.start_point[0] + 1, -1))
                        elif left.type == "call":
                            mod, name = call_target(left)
                            owner.calls.append(("r", name, mod, n.start_point[0] + 1, -1))
                continue
            if n.type != "call":
                continue
            mod, name = call_target(n)
            if not name or (not mod and name in _SPECIAL):
                continue
            owner = at(rel, n.start_byte)
            if owner is None or owner.module:
                continue
            pos, _kw, _do = call_args(n)
            nargs = len(pos)
            p = n.parent
            if p is not None and p.type == "binary_operator" and t(p.child_by_field_name("operator")) == "|>" \
                    and p.child_by_field_name("right") == n:
                nargs += 1
            owner.calls.append(("c", name, mod, n.start_point[0] + 1, nargs))

    def _modules(self, rel: str, node: Node, outer: str, is_test: bool) -> None:
        for c in kids(node):
            if c.type != "call":
                continue
            mod, name = call_target(c)
            if mod or name != "defmodule":
                continue
            pos, _kw, do = call_args(c)
            if not pos or do is None:
                continue
            mname = t(pos[0])
            full = f"{outer}.{mname}" if outer and not mname.startswith("Elixir.") else mname
            info = self.mods.setdefault(full, {"file": rel, "uses": [], "aliases": {}, "imports": [], "test": is_test,
                                               "line": c.start_point[0] + 1})
            for s in kids(do):
                if s.type != "call":
                    continue
                smod, sname = call_target(s)
                if smod:
                    continue
                sp, skw, sdo = call_args(s)
                if sname == "use" and sp:
                    info["uses"].append(t(sp[0]) + ("," + " ".join(t(x) for x in sp[1:]) if len(sp) > 1 else ""))
                    if re.search(r"(?:^|\.)Router$|:router\b", info["uses"][-1]):
                        self.routers.append((rel, do, full))
                elif sname == "alias" and sp:
                    self._alias(info, sp[0], skw)
                elif sname == "import" and sp:
                    info["imports"].append(t(sp[0]))
                elif sname in _DEFS and sp:
                    fname, arity = _name_arity(sp[0])
                    if not fname:
                        continue
                    fn = self.add_fn(Fn(rel, "elixir", fname, f"{full}.{fname}/{arity}", full, s, method=False,
                                        nparams=arity, test=is_test))
                    fn.extra = {"module": full, "public": sname == "def", "head": sp[0]}
                    self.funcs[(full, fname)].append(fn)
                elif sname == "defmodule":
                    self._modules(rel, _One(s), full, is_test)

    @staticmethod
    def _alias(info: dict, target: Node, kw: dict) -> None:
        text = t(target)
        m = re.match(r"([\w.]+)\.\{([^}]*)\}", re.sub(r"\s+", "", text))
        if m:
            for part in m.group(2).split(","):
                if part:
                    info["aliases"][part.split(".")[0]] = f"{m.group(1)}.{part}" if "." not in part else f"{m.group(1)}.{part}"
            return
        as_ = kw.get("as")
        short = t(as_) if as_ is not None else text.rsplit(".", 1)[-1]
        info["aliases"][short] = text

    # -- entry points ---------------------------------------------------------
    def finish(self) -> None:
        routed: set[str] = set()
        for rel, do, mod in self.routers:
            self._routes(rel, do, "", "", mod, routed)
            self._plugs(rel, do, mod)
        for mod, info in self.mods.items():
            if info["test"]:
                continue
            uses = " ".join(info["uses"])
            live = re.search(r":live_view\b|:live_component\b|Phoenix\.LiveView\b|Phoenix\.LiveComponent\b", uses)
            if live and mod not in routed:
                for fn in self.funcs.get((mod, "handle_event"), ()):
                    ev = self._event(fn)
                    self.ix.entries.append(Entry("http", f"WS {mod} (event {ev or '…'})", fn.file, fn.start, targets=[fn],
                                                 path=None, method="WS"))
            if live or re.search(r"\bGenServer\b|:gen_server|\bAgent\b", uses):
                for cb in ("init", "handle_continue", "handle_info", "handle_call", "handle_cast"):
                    fns = self.funcs.get((mod, cb), [])
                    if fns:
                        self.ix.entries.append(Entry("consumer", f"{mod}.{cb}", fns[0].file, fns[0].start, targets=list(fns)))
            if re.search(r"\bOban\.(?:Pro\.)?Worker\b", uses):
                fns = self.funcs.get((mod, "perform"), []) or self.funcs.get((mod, "process"), [])
                if fns:
                    self.ix.entries.append(Entry("job", f"{mod}.{fns[0].name}", fns[0].file, fns[0].start, targets=list(fns)))
            if re.search(r"\bMix\.Task\b", uses):
                fns = self.funcs.get((mod, "run"), [])
                if fns:
                    task = re.sub(r"^Mix\.Tasks\.", "", mod)
                    task = ".".join(re.sub(r"(?<!^)(?=[A-Z])", "_", p).lower() for p in task.split("."))
                    self.ix.entries.append(Entry("cli", f"mix {task}", fns[0].file, fns[0].start, targets=list(fns)))
            if re.search(r"(?:^|\s)Application\b", uses):
                fns = self.funcs.get((mod, "start"), [])
                if fns:
                    self.ix.entries.append(Entry("main", f"startup: {mod}.start", fns[0].file, fns[0].start, targets=list(fns)))

    def _plugs(self, rel: str, block: Node, router: str) -> None:
        """A function plug of a router pipeline (`plug :fetch_current_user`, imported into the router) and a LiveView
        `on_mount: [{Mod, :name}]` hook: run before the routes that use them, listed as their own entry points."""
        stack = [block]
        seen: set[tuple[str, str]] = set()
        while stack:
            n = stack.pop()
            stack.extend(kids(n))
            if n.type != "call":
                continue
            smod, name = call_target(n)
            pos, kw, _do = call_args(n)
            hooks: list[tuple[str, str, str]] = []
            if not smod and name == "plug" and pos and pos[0].type == "atom":
                fname = _atom(pos[0])
                mods = [router] + [self._expand(router, i) for i in (self.mods.get(router) or {}).get("imports", ())]
                hooks += [(m, fname, f"plug {fname}") for m in mods if self.funcs.get((m, fname))][:1]
            if "on_mount" in kw:
                for tup in [kw["on_mount"]] + kids(kw["on_mount"]):
                    if tup.type == "tuple" and len(kids(tup)) == 2 and kids(tup)[1].type == "atom":
                        hooks.append((self._expand(router, t(kids(tup)[0])), "on_mount", f"on_mount {_atom(kids(tup)[1])}"))
            for m, fname, label in hooks:
                if (m, label) in seen:
                    continue
                seen.add((m, label))
                fns = self.funcs.get((m, fname), [])
                if fname == "on_mount":
                    want = label.split(" ", 1)[1]
                    fns = [f for f in fns if self._first_atom(f) in (want, "")] or fns
                if fns:
                    self.ix.entries.append(Entry("http", f"ANY /* ({label})", rel, n.start_point[0] + 1, targets=list(fns),
                                                 path=None, method="ANY"))

    @staticmethod
    def _first_atom(fn: Fn) -> str:
        head = fn.extra.get("head") if fn.extra else None
        if head is not None and head.type == "binary_operator":
            head = head.child_by_field_name("left")
        if head is None or head.type != "call":
            return ""
        pos, _kw, _do = call_args(head)
        return _atom(pos[0]) if pos else ""

    @staticmethod
    def _event(fn: Fn) -> str:
        head = fn.extra.get("head") if fn.extra else None
        if head is not None and head.type == "binary_operator":
            head = head.child_by_field_name("left")
        if head is None or head.type != "call":
            return ""
        pos, _kw, _do = call_args(head)
        st = string_text(pos[0]) if pos else None
        return st[0] if st and not st[1] else ""

    def _expand(self, mod: str, name: str) -> str:
        info = self.mods.get(mod) or {}
        if name == "__MODULE__":
            return mod
        if name.startswith("__MODULE__."):
            return mod + name[len("__MODULE__"):]
        head, _, rest = name.partition(".")
        al = info.get("aliases", {}).get(head)
        if al:
            return al + ("." + rest if rest else "")
        return name

    def _routes(self, rel: str, block: Node, path: str, alias: str, router: str, routed: set) -> None:
        for s in kids(block):
            if s.type != "call":
                continue
            smod, name = call_target(s)
            if smod:
                continue
            pos, kw, do = call_args(s)
            line = s.start_point[0] + 1
            if name == "scope":
                p2 = string_text(pos[0])[0] if pos and string_text(pos[0]) else ""
                a2 = t(pos[1]) if len(pos) > 1 and pos[1].type == "alias" else (t(pos[0]) if pos and pos[0].type == "alias" else "")
                if "path" in kw and string_text(kw["path"]):
                    p2 = string_text(kw["path"])[0]
                if "alias" in kw and kw["alias"].type == "alias":
                    a2 = t(kw["alias"])
                if do is not None:
                    self._routes(rel, do, _join_path(path, p2), f"{alias}.{a2}".strip(".") if a2 else alias, router, routed)
                continue
            if do is not None:          # live_session, pipe_through blocks, `if` around dev routes
                self._routes(rel, do, path, alias, router, routed)
                continue
            if len(pos) < 2:
                continue
            st = string_text(pos[0])
            if not st or pos[1].type != "alias":
                continue
            rpath = _join_path(path, st[0]) or "/"
            mod = self._expand(router, f"{alias}.{t(pos[1])}".strip(".") if alias else t(pos[1]))
            if mod not in self.mods:
                mod = f"{alias}.{t(pos[1])}" if alias and f"{alias}.{t(pos[1])}" in self.mods else mod
            if name == "live":
                start = [f for cb in ("mount", "handle_params") for f in self.funcs.get((mod, cb), ())]
                if start:
                    self.ix.entries.append(Entry("http", _http_name("GET", rpath), rel, line, targets=start, path=rpath, method="GET"))
                if mod in routed:
                    continue        # a second route to the same LiveView: its events are listed once, at the first
                routed.add(mod)
                for fn in self.funcs.get((mod, "handle_event"), ()):
                    ev = self._event(fn)
                    self.ix.entries.append(Entry("http", f"WS {rpath} (event {ev or '…'})", fn.file, fn.start, targets=[fn],
                                                 path=rpath, method="WS"))
            elif name in ("get", "post", "put", "patch", "delete", "options", "head") and len(pos) > 2:
                action = _atom(pos[2])
                fns = self.funcs.get((mod, action), [])
                if fns:
                    self.ix.entries.append(Entry("http", _http_name(name.upper(), rpath), rel, line, targets=list(fns),
                                                 path=rpath, method=name.upper()))
            elif name == "resources":
                acts = list(_PHX_RESOURCE)
                if "only" in kw:
                    acts = [a for a in acts if a in {_atom(x) for x in kids(kw["only"])}]
                if "except" in kw:
                    acts = [a for a in acts if a not in {_atom(x) for x in kids(kw["except"])}]
                for a in acts:
                    fns = self.funcs.get((mod, a), [])
                    verb, suffix = _PHX_RESOURCE[a]
                    if fns:
                        self.ix.entries.append(Entry("http", _http_name(verb, rpath + suffix), rel, line, targets=list(fns),
                                                     path=rpath + suffix, method=verb))

    # -- resolution -----------------------------------------------------------
    def resolve(self, fn, call):
        kind, name, qual, _line, nargs = call
        mod = fn.extra["module"] if fn.extra else fn.container

        def pick(fns: list[Fn]) -> list[Fn]:
            if nargs < 0:
                return fns
            fit = [f for f in fns if f.nparams == nargs]
            return fit or [f for f in fns if f.nparams > nargs]       # default arguments (`\\\\`) may be left out
        if not qual:
            got = pick(self.funcs.get((mod, name), []))
            if got:
                return got
            for imp in (self.mods.get(mod) or {}).get("imports", ()):
                got = pick(self.funcs.get((self._expand(mod, imp), name), []))
                if got:
                    return got
            return []
        target = self._expand(mod, qual)
        return pick([f for f in self.funcs.get((target, name), []) if f.extra.get("public", True)])


class _One:
    """A node holding one child, so a nested defmodule is read by the same code as a top-level one."""

    def __init__(self, child):
        self.named_children = [child]


origins.LANGS["elixir"] = Elixir
