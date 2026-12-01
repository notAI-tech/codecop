"""Elixir: read only for its database library, Ecto (`orm_ex_ecto`).

Every .ex / .exs file is parsed once with tree-sitter-elixir; the Ecto pass then indexes modules (aliases,
functions, module attributes, `schema` blocks, `use Ecto.Repo`) and translates every `Repo.<function>` call.
"""

from __future__ import annotations

from pathlib import Path

from .base import LangRules, RawSite, is_test_path, read_text

_PARSER = None


def parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_elixir
        from tree_sitter import Language, Parser
        _PARSER = Parser(Language(tree_sitter_elixir.language()))
    return _PARSER


def is_test(rel: str) -> bool:
    return is_test_path(rel) or rel.endswith("_test.exs") or rel.startswith("test/") or "/test/" in rel


class ExFile:
    __slots__ = ("rel", "src", "tree", "test")

    def __init__(self, rel: str, src: bytes, tree, test: bool):
        self.rel, self.src, self.tree, self.test = rel, src, tree, test

    @property
    def root(self):
        return self.tree.root_node


def extract(root: Path, files: list[str], rules: LangRules) -> list[RawSite]:
    from . import orm_ex_ecto
    p = parser()
    parsed: list[ExFile] = []
    for rel in files:
        text = read_text(root / rel)
        if text is None:
            continue
        src = text.encode("utf-8")
        try:
            tree = p.parse(src)
        except Exception:
            continue
        parsed.append(ExFile(rel, src, tree, is_test(rel)))
    return orm_ex_ecto.run(root, parsed)


def tables() -> list:
    from . import orm_ex_ecto
    return orm_ex_ecto.tables()


def summary_extras() -> dict:
    from . import orm_ex_ecto
    return orm_ex_ecto.summary_extras()
