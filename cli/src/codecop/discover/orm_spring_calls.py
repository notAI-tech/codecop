"""Calls to a Spring Data repository's own methods, sited where the application calls them.

A repository interface declares its statements: a derived query method (`findByOfficeIdAndStatus`), an `@Query`
(JPQL or native) or a `@Modifying` update. orm_java sites them at the declaration. The application runs them where it
calls the method on a field or variable of the repository's type (`this.loanRepository.findByOfficeId(id)`, a
`*RepositoryWrapper` around it): the loop, the transaction and the entry point are those of the call. Each such call
gets a copy of the declaration's statements, with a note naming the declaration. The receiver's declared type is the
evidence (a field, parameter or local of the repository's interface type); a method of the same name on anything
else is not matched. CRUD methods (`findById`, `save`) are sited at their calls by orm_java already.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from .base import RawSite, trim


def _methods(repos: dict, sites: list[RawSite]) -> dict[str, dict[str, list[tuple[int, list[RawSite]]]]]:
    """repository -> method name -> [(parameter count, the statements sited on its declaration)]."""
    from .orm_java import _named, _txt
    by_file: dict[str, list[RawSite]] = {}
    for s in sites:
        if s.sql and s.engine_hint != "jpql":        # a JPQL text left untranslated is not SQL to copy
            by_file.setdefault(s.file, []).append(s)
    own: dict[str, dict[str, list]] = {}
    for rname, (_e, jf, node) in repos.items():
        body = node.child_by_field_name("body")
        here = by_file.get(jf.rel, [])
        got: dict[str, list] = {}
        for meth in _named(body):
            if meth.type != "method_declaration" or meth.child_by_field_name("body") is not None:
                continue
            a, b = meth.start_point[0] + 1, meth.end_point[0] + 1
            stmts = [s for s in here if a <= s.line <= b]
            if stmts:
                params = meth.child_by_field_name("parameters")
                n = len([p for p in _named(params) if p.type in ("formal_parameter", "spread_parameter")])
                got.setdefault(_txt(meth.child_by_field_name("name")), []).append((n, stmts))
        own[rname] = got
    # a repository extending another repository of the project inherits its declared methods
    out: dict[str, dict[str, list]] = {}
    for rname, (_e, _jf, node) in repos.items():
        merged = dict(own.get(rname, {}))
        ext = next((c for c in node.children if c.type == "extends_interfaces"), None)
        for base in re.findall(r"\b([A-Z]\w*)\b", _txt(ext)) if ext is not None else ():
            if base != rname and base in own:
                for k, v in own[base].items():
                    merged.setdefault(k, v)
        out[rname] = merged
    return out


def extend(ctx, sites: list[RawSite], crud: set[str], stats) -> int:
    from .orm_java import _is_test, _named, _outer_type, _receiver_type, _txt
    index = _methods(ctx.repos, list(sites) + list(ctx.out))
    if not any(index.values()):
        return 0
    added = 0
    for jf in ctx.repo.files:
        test = _is_test(jf.rel)
        for call in jf.calls:
            name_node = call.child_by_field_name("name")
            name = _txt(name_node)
            if name in crud:
                continue
            obj = call.child_by_field_name("object")
            if obj is None or obj.type not in ("identifier", "field_access"):
                continue
            rtype = _outer_type(_receiver_type(ctx, jf, obj, call))
            decls = index.get(rtype, {}).get(name)
            if not decls:
                continue
            nargs = len(_named(call.child_by_field_name("arguments")))
            pick = [st for n, st in decls if n == nargs] or ([decls[0][1]] if len(decls) == 1 else [])
            if not pick:
                continue
            stats.seen("spring-data", test)
            obj_text = _txt(obj)
            for s in pick[0]:
                orm = getattr(s, "orm", None) or {}
                where = f"{s.file}:{s.line}"
                notes = [n for n in (orm.get("notes") or "").split("; ") if n]
                notes.append(f"the repository method's statement, declared at {where}")
                ctx.site(jf, call, s.sql, orm.get("library") or "spring-data", orm.get("model_or_table") or "",
                         orm.get("operation") or "repository method", orm.get("confidence") or "medium", notes,
                         sink=trim(f"{obj_text}.{name}", 80), line_node=name_node)
                added += 1
            stats.hit("spring-data", len(pick[0]), test)
    return added
