"""One statement per arm of an if / else (or match) that appends to a query string.

The Java and Rust extractors replay what happens to a string variable. Until now the arm that was not followed
was written into the statement as a run-time part (`... AND tenant = ? «or: AND tenant IS NULL» ...`). `Arms`
keeps, beside that text, the whole statement of every arm: appends in the then-arm go to the variants that
existed before the `if`, appends in an else-arm go to copies taken before the then-arm, and whatever follows
goes to all of them. The number of variants is capped by `[discover] max_variants`; past the cap (or when the
string is rebuilt in a way that cannot be followed per arm) the extractor falls back to the single statement
with the «or: ...» part, so nothing is dropped silently.
"""

from __future__ import annotations

from tree_sitter import Node


def max_variants() -> int:
    from . import go as go_mod
    return go_mod.MAX_VARIANTS


class Arms:
    def __init__(self, join, limit: int | None = None):
        self.join = join                       # join([value, piece]) -> value
        self.limit = limit if limit is not None else max_variants()
        self.vs: list | None = None
        self.snaps: dict[int, list] = {}
        self.arm_of: dict[tuple[int, int], list[int]] = {}
        self.dead = False

    def reset(self, value) -> None:
        self.vs = [value] if value is not None else None
        self.snaps.clear()
        self.arm_of.clear()

    def kill(self) -> None:
        self.dead = True

    def then(self, keys: list[int]) -> None:
        """Before an append inside the first arm of the constructs `keys`: remember the variants as they were."""
        if self.vs is None:
            return
        for k in keys:
            self.snaps.setdefault(k, list(self.vs))

    def append(self, piece, front: bool = False) -> None:
        if self.vs is not None:
            self.vs = [self.join([piece, v] if front else [v, piece]) for v in self.vs]

    def append_else(self, key: tuple[int, int] | None, piece) -> None:
        """An append inside another arm: it extends that arm's own variants, made from the snapshot."""
        if self.vs is None or self.dead:
            return
        if key is None:
            self.dead = True
            return
        idx = self.arm_of.get(key)
        if idx is None:
            base = self.snaps.get(key[0])
            if base is None or len(self.vs) + len(base) > self.limit:
                self.dead = True
                return
            start = len(self.vs)
            self.vs.extend(self.join([b, piece]) for b in base)
            self.arm_of[key] = list(range(start, len(self.vs)))
        else:
            for i in idx:
                self.vs[i] = self.join([self.vs[i], piece])

    def result(self) -> list:
        if self.dead or self.vs is None or len(self.vs) < 2:
            return []
        return list(self.vs)


def _if_parts(n: Node) -> tuple[Node | None, Node | None]:
    """(first arm, the rest) of an `if`, for Java (`if_statement`) and Rust (`if_expression`)."""
    cons, alt = n.child_by_field_name("consequence"), n.child_by_field_name("alternative")
    if alt is not None and alt.type == "else_clause":          # Rust wraps the else part
        inner = [c for c in alt.named_children]
        alt = inner[-1] if inner else None
    return cons, alt


def _within(node: Node, outer: Node | None) -> bool:
    return outer is not None and outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


IF_TYPES = ("if_statement", "if_expression")


def _constructs(node: Node, stop: Node | None, anchor: int):
    """The if and match constructs around `node`, outermost first, that do not contain the use at `anchor`."""
    out = []
    n = node.parent
    while n is not None and (stop is None or n.id != stop.id) and n.type not in ("function_item", "method_declaration",
                                                                                 "constructor_declaration", "class_declaration"):
        if n.type in IF_TYPES or n.type == "match_expression":
            if not (n.start_byte <= anchor < n.end_byte):
                out.append(n)
        n = n.parent
    out.reverse()
    return out


def _is_chain_root(n: Node) -> bool:
    p = n.parent
    if p is None:
        return True
    if p.type == "else_clause":
        return False
    return not (p.type in IF_TYPES and p.child_by_field_name("alternative") is not None and p.child_by_field_name("alternative").id == n.id)


def _match_arms(n: Node) -> list[Node]:
    body = n.child_by_field_name("body")
    return [c for c in (body.named_children if body is not None else []) if c.type == "match_arm"]


def then_keys(node: Node, stop: Node | None, anchor: int) -> list[int]:
    """Constructs in whose first arm `node` sits."""
    keys = []
    for n in _constructs(node, stop, anchor):
        if n.type == "match_expression":
            arms = _match_arms(n)
            if arms and _within(node, arms[0]):
                keys.append(n.id)
        elif _is_chain_root(n):
            cons, _alt = _if_parts(n)
            if _within(node, cons):
                keys.append(n.id)
    return keys


def arm_key(node: Node, stop: Node | None, anchor: int) -> tuple[int, int] | None:
    """(construct, arm) when `node` sits in an arm other than the first of the outermost such construct."""
    for n in _constructs(node, stop, anchor):
        if n.type == "match_expression":
            arms = _match_arms(n)
            for a in arms[1:]:
                if _within(node, a):
                    return n.id, a.id
            continue
        if not _is_chain_root(n):
            continue
        cons, alt = _if_parts(n)
        if not _within(node, alt):
            continue
        arm = alt
        while arm is not None and arm.type in IF_TYPES:        # else if ... else if ... else
            c2, a2 = _if_parts(arm)
            if _within(node, c2):
                arm = c2
                break
            if _within(node, a2):
                arm = a2
                continue
            break
        return (n.id, arm.id) if arm is not None else None
    return None
