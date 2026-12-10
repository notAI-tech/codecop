"""Call graph and entry points for Kotlin.

Registered with `origins.LANGS` when this module is imported (origins.py imports it last). Spring in Kotlin uses the
same annotations as in Java, so the entry points are the `[java]` rules of `rules/entry_points.toml`: `@GetMapping` /
`@RequestMapping` methods of a controller (its class-level `@RequestMapping` is the prefix), `@Scheduled` jobs,
`@KafkaListener` and other consumers, `ApplicationRunner` / `CommandLineRunner`; a top-level `fun main` too.

Functions come from tree-sitter-kotlin; classes are read from the text (`class_spans`), because the grammar does not
always parse an annotated class header. A call is followed when its receiver says which class it is: `this`, none
(the same class, then a top-level function of the package), a constructor parameter or property with a declared type
(`class S(private val repo: OrderRepository)`), a local `val x = Foo()` or `val x: Foo`, a class or object name.
A call through a declared interface lands in the repository's classes that implement it. A receiver of unknown type
is followed by a method name unique in the repository. Not followed: extension functions called on a value,
lambdas handed to a library (`transactionTemplate.execute { ... }` is taken as run by the function that writes it).
"""

from __future__ import annotations

import os
import re
from collections import defaultdict

from tree_sitter import Language, Node, Parser

from . import origins
from .base import is_test_path
from .kotlin import _balanced, class_spans
from .origins import Entry, Fn, Lang, _VERB_WORD, _http_name, _join_path, _t

_HEADER = re.compile(r"^[ \t]*((?:@[\w.]+(?:\([^)]*\))?\s*)*)(?:(?:[a-z]+)[ \t]+)*(?:class|object|interface)[ \t]+([A-Z]\w*)", re.M)
_PROP_TYPE = re.compile(r"\b(?:val|var)\s+([A-Za-z_]\w*)\s*:\s*([A-Z][\w.]*)")
_PKG = re.compile(r"^\s*package\s+([\w.]+)", re.M)


def _kt_type(text: str) -> str:
    return re.sub(r"<.*", "", text or "", flags=re.S).replace("?", "").split(".")[-1].strip()


def _string_arg(ann_text: str, keys: tuple[str, ...]) -> str | None:
    """The path a mapping annotation names: its first string, or the string of `value =` / `path =`."""
    m = re.search(r"\((.*)\)\s*$", ann_text, re.S)
    if not m:
        return None
    args = m.group(1)
    for k in keys:
        km = re.search(rf"\b{k}\s*=\s*(?:\[|arrayOf\()?\s*\"([^\"]*)\"", args)
        if km:
            return km.group(1)
    first = re.match(r"\s*(?:\[|arrayOf\()?\s*\"([^\"]*)\"", args)
    return first.group(1) if first else None


class Kotlin(Lang):
    name = "kotlin"

    def __init__(self, index, rules):
        java = index.rules.get("java", {})
        super().__init__(index, {**java, **rules})
        import tree_sitter_kotlin
        self.language = Language(tree_sitter_kotlin.language())
        self.parser = Parser(self.language)
        self.ann_rules = self._compile("annotation")
        self.iface_rules = self._compile("interface")
        self.prefix_anns = set(self.rules.get("prefix_annotations", []))
        self.classes: dict[str, list[dict]] = defaultdict(list)       # simple name -> class infos
        self.subs: dict[str, set[str]] = defaultdict(set)
        self.class_methods: dict[tuple[str, str], list[Fn]] = defaultdict(list)
        self.top: dict[str, list[Fn]] = defaultdict(list)             # package -> top-level functions
        self.pkg_of: dict[str, str] = {}

    # -- per file --------------------------------------------------------------
    def _class_infos(self, rel: str, text: str) -> list[dict]:
        spans = {(a, n): b for a, b, n in class_spans(text)}
        out = []
        for m in _HEADER.finditer(text):
            name = m.group(2)
            line = text.count("\n", 0, m.start(2)) + 1
            end = spans.get((line, name))
            if end is None:
                continue
            # the header: constructor parameters and supertypes, up to the body's `{`
            i, depth = m.end(), 0
            while i < len(text):
                c = text[i]
                if c in "([":
                    depth += 1
                elif c in ")]":
                    depth -= 1
                elif c == "{" and depth <= 0:
                    break
                i += 1
            header = text[m.end():i]
            body = text[i:_balanced(text, i)] if i < len(text) else ""
            fields = {n: _kt_type(t) for n, t in _PROP_TYPE.findall(header)}
            for n, t in _PROP_TYPE.findall(body):
                fields.setdefault(n, _kt_type(t))
            supers = []
            sm = re.search(r"\)\s*:\s*([^{]+)$|^\s*:\s*([^{]+)$", header, re.S)
            if sm:
                supers = [_kt_type(re.sub(r"\(.*", "", s, flags=re.S)) for s in re.split(r",(?![^<(]*[>)])", sm.group(1) or sm.group(2))]
            anns = re.findall(r"@([\w.]+)(\([^)]*\))?", m.group(1) or "")
            prefix = ""
            for an, args in anns:
                if an.split(".")[-1] in self.prefix_anns and args:
                    prefix = _string_arg(args, ("value", "path")) or ""
            info = {"name": name, "file": rel, "start": line, "end": end, "fields": fields,
                    "supers": [s for s in supers if s], "prefix": prefix, "anns": [a.split(".")[-1] for a, _ in anns]}
            out.append(info)
            self.classes[name].append(info)
            for s in info["supers"]:
                self.subs[s].add(name)
        return out

    @staticmethod
    def _annotations(node: Node) -> list[tuple[str, str]]:
        """(name, text) of each annotation on a declaration."""
        out = []
        for c in node.children:
            if c.type != "modifiers":
                continue
            for a in c.named_children:
                if a.type != "annotation":
                    continue
                typ = next((x for x in a.named_children if x.type in ("user_type", "constructor_invocation")), None)
                if typ is None:
                    continue
                ut = typ if typ.type == "user_type" else next((x for x in typ.named_children if x.type == "user_type"), None)
                out.append((_t(ut).split(".")[-1], _t(a)))
        return out

    def parse(self, rel, src):
        tree = self.parser.parse(src)
        text = src.decode("utf-8", "replace")
        is_test = is_test_path(rel) or bool(re.search(r"(^|/)src/(test|it|integration-?test)/|Tests?\.kt$|IT\.kt$", rel))
        pm = _PKG.search(text)
        pkg = pm.group(1) if pm else os.path.dirname(rel)
        self.pkg_of[rel] = pkg
        infos = self._class_infos(rel, text)

        def info_at(line: int) -> dict | None:
            best = None
            for ci in infos:
                if ci["start"] <= line <= ci["end"] and (best is None or ci["start"] >= best["start"]):
                    best = ci
            return best

        funcs, calls, props = [], [], []
        stack = [tree.root_node]
        while stack:
            n = stack.pop()
            if n.type == "function_declaration":
                funcs.append(n)
            elif n.type == "call_expression":
                calls.append(n)
            elif n.type == "property_declaration":
                props.append(n)
            stack.extend(n.children)
        for node in sorted(funcs, key=lambda n: n.start_byte):
            name = _t(next((c for c in node.children if c.type in ("identifier", "simple_identifier")), None))
            if not name:
                continue
            line = node.start_point[0] + 1
            info = info_at(line)
            cname = info["name"] if info else ""
            params = next((c for c in node.children if c.type == "function_value_parameters"), None)
            nparams = sum(1 for c in params.named_children if c.type == "parameter") if params is not None else 0
            fn = self.add_fn(Fn(rel, "kotlin", name, f"{cname}.{name}" if cname else name, cname, node,
                                method=bool(cname), nparams=nparams, test=is_test))
            fn.extra = {"vars": {}, "class": info}
            if cname:
                self.class_methods[(cname, name)].append(fn)
            else:
                self.top[pkg].append(fn)
            if params is not None:
                for p in params.named_children:
                    if p.type == "parameter":
                        kids = p.named_children
                        if len(kids) >= 2:
                            fn.extra["vars"][_t(kids[0])] = _kt_type(_t(kids[1]))
            self._entries(rel, node, fn, info, line, is_test)
        self.link(rel, src)
        at = self.ix.at_byte
        for node in props:          # `val repo = Repo()`, `val repo: Repo = ...`
            owner = at(rel, node.start_byte)
            if owner is None or owner.extra is None:
                continue
            decl = next((c for c in node.named_children if c.type == "variable_declaration"), None)
            if decl is None or not decl.named_children:
                continue
            var = _t(decl.named_children[0])
            typ = _kt_type(_t(decl.named_children[1])) if len(decl.named_children) > 1 else ""
            if not typ:
                val = node.named_children[-1]
                if val.type == "call_expression" and val.named_children and val.named_children[0].type in ("identifier", "simple_identifier") \
                        and _t(val.named_children[0])[:1].isupper():
                    typ = _t(val.named_children[0])
            if typ:
                owner.extra["vars"][var] = typ
        for node in calls:
            owner = at(rel, node.start_byte)
            if owner is None or not node.named_children:
                continue
            callee = node.named_children[0]
            args = next((c for c in node.named_children if c.type in ("value_arguments", "call_suffix")), None)
            nargs = sum(1 for c in args.named_children if c.type == "value_argument") if args is not None else 0
            nargs += sum(1 for c in node.named_children if c.type == "annotated_lambda")
            line = node.start_point[0] + 1
            if callee.type in ("identifier", "simple_identifier"):
                name = _t(callee)
                owner.calls.append(("n" if name[:1].isupper() else "c", name, "", line, nargs))
            elif callee.type == "navigation_expression" and len(callee.named_children) >= 2:
                recv, last = callee.named_children[0], callee.named_children[-1]
                name = _t(last)
                if recv.type in ("identifier", "simple_identifier"):
                    qual = _t(recv)
                elif recv.type == "this_expression":
                    qual = "this"
                elif recv.type == "navigation_expression" and recv.named_children and recv.named_children[0].type == "this_expression":
                    qual = _t(recv.named_children[-1])      # this.repo.find()
                else:
                    qual = "?"
                owner.calls.append(("c", name, qual, line, nargs))

    def _entries(self, rel: str, node: Node, fn: Fn, info: dict | None, line: int, is_test: bool) -> None:
        anns = self._annotations(node)
        for an, atext in anns:
            for rx, rule in self.ann_rules:
                m = rx.search(an)
                if not m:
                    continue
                kind = rule["kind"]
                if kind == "http":
                    path = _string_arg(atext, ("value", "path")) or ""
                    if rule.get("path_annotation"):
                        path = next((_string_arg(t2, ("value",)) or "" for n2, t2 in anns if n2 == rule["path_annotation"]), "")
                    spec = rule.get("method", "")
                    method = m.group(1).upper() if spec == "$1" else (spec if spec and not spec.startswith(("kw:", "$")) else "")
                    if spec.startswith("kw:"):
                        km = re.search(rf"\b{spec[3:]}\s*=\s*([^)]*)", atext)
                        method = "|".join(dict.fromkeys(v.upper() for v in _VERB_WORD.findall(km.group(1)))) if km else ""
                    full = _join_path(info["prefix"] if info else "", path) or "/"
                    if not full.startswith(("/", "…")):
                        full = "/" + full
                    self.ix.entries.append(Entry("http", _http_name(method, full), rel, line, targets=[fn], path=full, method=method))
                elif kind == "test":
                    fn.test = True
                    self.ix.entries.append(Entry("test", f"{rel}::{fn.symbol}", rel, line, targets=[fn]))
                else:
                    label = None
                    if rule.get("name_kwargs"):
                        label = _string_arg(atext, tuple(rule["name_kwargs"]))
                    ename = f"startup: {fn.symbol}" if kind == "main" else (f"{fn.symbol} ({label})" if label else fn.symbol)
                    self.ix.entries.append(Entry(kind, ename, rel, line, targets=[fn]))
                return
        if info is not None:
            for rx, rule in self.iface_rules:
                vm = re.search(rule["via"], fn.name) if any(rx.search(s) for s in info["supers"]) else None
                if vm is None or rule.get("override"):
                    continue
                kind = rule["kind"]
                if kind == "http":
                    spec = rule.get("method", "")
                    method = (vm.group(1).upper() if vm.lastindex else "") if spec == "$1" else spec
                    ename = f"{method or 'ANY'} {info['name']}.{fn.name}"
                else:
                    ename = f"startup: {fn.symbol}" if kind == "main" else fn.symbol
                self.ix.entries.append(Entry(kind, ename, rel, line, targets=[fn]))
                return
        if fn.name == "main" and not fn.container:
            self.ix.entries.append(Entry("test" if is_test else "main", f"main {rel}", rel, line, targets=[fn]))

    # -- resolution -----------------------------------------------------------
    def _family(self, cls: str) -> list[str]:
        order, seen, todo = [cls], {cls}, [(cls, 0)]
        while todo:
            c, depth = todo.pop(0)
            if depth >= 6:
                continue
            nxt = [s for info in self.classes.get(c, ()) for s in info["supers"]] + sorted(self.subs.get(c, ()))
            for n in nxt:
                if n not in seen and (n in self.classes or n in self.subs):
                    seen.add(n)
                    order.append(n)
                    todo.append((n, depth + 1))
        return order

    def _in_class(self, cls: str, name: str, nargs: int) -> list[Fn]:
        out = [f for c in self._family(cls) for f in self.class_methods.get((c, name), ())
               if nargs < 0 or f.nparams < 0 or f.nparams == nargs or f.nparams > nargs]     # defaults may be left out
        return out if len(out) <= self.ix.settings.max_overrides else []

    def _field_type(self, info: dict | None, var: str) -> str | None:
        seen, todo = 0, [info] if info else []
        while todo and seen < 12:
            cur = todo.pop(0)
            seen += 1
            t = cur["fields"].get(var)
            if t is not None:
                return t
            for s in cur["supers"]:
                todo += self.classes.get(s, [])
        return None

    def resolve(self, fn, call):
        kind, name, qual, _line, nargs = call
        info = fn.extra["class"] if fn.extra else None
        if kind == "n":
            return []
        if qual in ("", "this"):
            hit = self._in_class(fn.container, name, nargs) if fn.container else []
            if hit or qual == "this":
                return hit
            top = [f for f in self.top.get(self.pkg_of.get(fn.file, ""), ()) if f.name == name]
            return top or self.by_unique_name(fn, name, nargs, methods=False, same_file_max=1)
        if qual == "?":
            if name in self.ix.ambiguous or re.match(r"^(get|set|is)[A-Z]", name):
                return []
            return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=1)
        t = (fn.extra["vars"].get(qual) if fn.extra else None) or self._field_type(info, qual)
        if t is None and qual[:1].isupper():
            t = qual                # an object, a companion object or a class
        if t is None:
            if name in self.ix.ambiguous or re.match(r"^(get|set|is)[A-Z]", name):
                return []
            return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=1)
        if t not in self.classes and t not in self.subs:
            return []
        return self._in_class(t, name, nargs)


origins.LANGS["kotlin"] = Kotlin
origins.Consts.PATTERNS["kotlin"] = re.compile(
    rb"(?m)^[ \t]*(?:(?:private|internal|public|const)[ \t]+)*val[ \t]+([A-Za-z_]\w*)(?:[ \t]*:[ \t]*String)?[ \t]*=[ \t]*"
    rb"((?:\"[^\"\n$]*\"|[A-Za-z_][\w.]*)(?:[ \t]*\+[ \t]*(?:\"[^\"\n$]*\"|[A-Za-z_][\w.]*))*)[ \t]*$")
