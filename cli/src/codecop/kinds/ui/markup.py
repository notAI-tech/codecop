"""Markup of one UI file as a flat list of elements, without running anything.

TSX/JSX (and .js files that hold JSX) are parsed with tree-sitter (tree-sitter-typescript, the tsx grammar). Vue and
Svelte single-file components are split into their script part (imports) and their markup part, which the standard
library's HTML tokenizer reads (no grammar for either ships with the CLI). Each element has its line range, the line its
opening tag ends on, its attributes with the source text of their values, its direct text and its parent.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

import tree_sitter_typescript
from tree_sitter import Language, Parser

LANG_TSX = Language(tree_sitter_typescript.language_tsx())
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
ATTR = re.compile(r"""([^\s=/>"']+)(?:\s*=\s*("[^"]*"|'[^']*'|\{[^}]*\}|[^\s>]+))?""")
SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.S | re.I)
STYLE = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.S | re.I)
TEMPLATE = re.compile(r"<template\b[^>]*>(.*)</template\s*>", re.S | re.I)
FUNC_TYPES = ("function_declaration", "variable_declarator", "class_declaration")


class El:
    __slots__ = ("tag", "start", "end", "open_end", "attrs", "open_text", "src", "parent", "text", "component")

    def __init__(self, tag, start, end, open_end, attrs, open_text, src, component=""):
        self.tag, self.start, self.end, self.open_end = tag, start, end, open_end
        self.attrs, self.open_text, self.src, self.component = attrs, open_text, src, component
        self.parent, self.text = None, ""


def _txt(src: bytes, n) -> str:
    return src[n.start_byte:n.end_byte].decode("utf8", "replace")


def parse_tsx(src: bytes) -> list[El]:
    tree = Parser(LANG_TSX).parse(src)
    els: list[El] = []

    def walk(n, parent, comp):
        el = None
        if n.type in FUNC_TYPES:
            nm = n.child_by_field_name("name")
            if nm is not None and nm.type in ("identifier", "type_identifier"):
                name = _txt(src, nm)
                if name[:1].isupper():
                    comp = name
        if n.type in ("jsx_element", "jsx_self_closing_element"):
            opening = n.child_by_field_name("open_tag") if n.type == "jsx_element" else n
            if opening is None and n.type == "jsx_element":
                opening = n.children[0]
            name_node = opening.child_by_field_name("name")
            if name_node is not None:
                attrs = {}
                for a in opening.children:
                    if a.type == "jsx_attribute" and a.children:
                        k = _txt(src, a.children[0])
                        attrs[k] = _txt(src, a.children[2]) if len(a.children) > 2 else "true"
                    elif a.type == "jsx_expression":
                        attrs[_txt(src, a)] = ""
                el = El(_txt(src, name_node), n.start_point[0] + 1, n.end_point[0] + 1, opening.end_point[0] + 1, attrs,
                        _txt(src, opening), _txt(src, n), comp)
                el.text = " ".join(_txt(src, c).strip() for c in n.children
                                   if c.type in ("jsx_text", "jsx_expression") and _txt(src, c).strip())
                el.parent = parent
                els.append(el)
        for c in n.children:
            walk(c, el or parent, comp)

    walk(tree.root_node, None, "")
    return els


def _mask_braces(text: str) -> str:
    """`<` and `>` inside `{...}` (Svelte expressions, Vue interpolations) become spaces, so the tokenizer does not read
    `a > b` or `() => x` as a tag. Lengths and newlines stay, so lines stay."""
    out, depth = [], 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        out.append(" " if depth and ch in "<>" else ch)
    return "".join(out)


class _Sfc(HTMLParser):
    def __init__(self, lines: list[str], offset: int, comp: str):
        super().__init__(convert_charrefs=True)
        self.lines, self.line_offset, self.comp = lines, offset, comp
        self.els: list[El] = []
        self.stack: list[El] = []

    def _open(self, closed: bool):
        raw = self.get_starttag_text() or ""
        m = re.match(r"<\s*([^\s/>]+)", raw)
        if not m:
            return
        tag = m.group(1)
        attrs = {k: (v or "true") for k, v in ATTR.findall(raw[m.end():].rstrip("/> \n\t"))}
        line = self.getpos()[0] + self.line_offset
        el = El(tag, line, line, line + raw.count("\n"), attrs, raw, "", self.comp)
        el.parent = self.stack[-1] if self.stack else None
        self.els.append(el)
        if closed or tag.lower() in VOID:
            self._close(el, el.open_end)
        else:
            self.stack.append(el)

    def _close(self, el: El, line: int):
        el.end = max(line, el.open_end)
        el.src = "\n".join(self.lines[el.start - 1:el.end])

    def handle_starttag(self, tag, attrs):
        self._open(False)

    def handle_startendtag(self, tag, attrs):
        self._open(True)

    def handle_endtag(self, tag):
        line = self.getpos()[0] + self.line_offset
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag.lower() == tag.lower():
                for el in self.stack[i:]:
                    self._close(el, line)
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self.stack and data.strip():
            el = self.stack[-1]
            el.text = (el.text + " " + data.strip()).strip()

    def finish(self):
        for el in self.stack:
            self._close(el, len(self.lines))
        self.stack = []


def parse_sfc(text: str, lang: str, comp: str) -> tuple[list[El], str]:
    """(elements of the markup part, the script text). Vue: the markup is the outer <template>; Svelte: the file without
    its <script> and <style> blocks. Lines are the file's."""
    script = "\n".join(SCRIPT.findall(text))
    body = SCRIPT.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    body = STYLE.sub(lambda m: "\n" * m.group(0).count("\n"), body)
    offset = 0
    if lang == "vue":
        m = TEMPLATE.search(body)
        if not m:
            return [], script
        offset = body[:m.start(1)].count("\n")
        body = body[m.start(1):m.end(1)]
        # the tokenizer counts lines from 1 at the start of what it is fed
    p = _Sfc(text.split("\n"), offset, comp)
    try:
        p.feed(_mask_braces(body))
        p.close()
    except Exception:       # noqa: BLE001 -- broken markup: what was read so far stands
        pass
    p.finish()
    return p.els, script


def tsx_components(src: bytes) -> list[tuple[str, int, int]]:
    """(name, first line, last line) of each capitalised function or constant of a TSX/JSX file: its components."""
    tree = Parser(LANG_TSX).parse(src)
    out = []

    def walk(n, depth):
        if n.type in FUNC_TYPES:
            nm = n.child_by_field_name("name")
            if nm is not None and _txt(src, nm)[:1].isupper():
                out.append((_txt(src, nm), n.start_point[0] + 1, n.end_point[0] + 1))
                return
        if depth < 4:
            for c in n.children:
                walk(c, depth + 1)

    walk(tree.root_node, 0)
    return out


def sfc_scripts(text: str) -> list[tuple[str, int]]:
    """(script text, lines before it) of each <script> block of a Vue or Svelte file."""
    return [(m.group(1), text[:m.start(1)].count("\n")) for m in SCRIPT.finditer(text)]


def declared_names(code: str, lines: list[int], line_offset: int) -> set[str]:
    """The innermost declaration (const, let, function) holding each of `lines`: the names a change to a value, a class
    string or a JSX fragment kept in a variable reaches. Component functions (capitalised) are left out: following them
    would flag every use."""
    src = code.encode()
    tree = Parser(LANG_TSX).parse(src)
    best: dict[int, tuple[str, int]] = {}

    def walk(n):
        if n.type in ("variable_declarator", "function_declaration"):
            s, e = n.start_point[0] + 1 + line_offset, n.end_point[0] + 1 + line_offset
            nm = n.child_by_field_name("name")
            if nm is not None and nm.type == "identifier":
                for ln in lines:
                    if s <= ln <= e and (ln not in best or (e - s) < best[ln][1]):
                        best[ln] = (_txt(src, nm), e - s)
        for c in n.children:
            walk(c)

    walk(tree.root_node)
    return {nm for nm, _ in best.values() if not re.match(r"^[A-Z][a-z]", nm)}
