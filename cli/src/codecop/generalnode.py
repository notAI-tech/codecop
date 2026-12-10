"""The general prover's TypeScript / JavaScript run (generalprove.py): what differs from the Python one.

The function is lifted by lift_node.py (stand-ins left to the prelude, a stubbed package's imports dropped, the fix applied
to the text in memory), the prelude, the lifted code and the driver become one ES module, and the exec container runs it in
the stock Node image (exec.py LANGS["node"]: types removed by Node itself, op diff_pair, clock frozen, no network). The Node
sandbox installs no packages, so every name the function uses from a package must be a stand-in. Outputs come back as JSON
text.
"""

from __future__ import annotations

import json
import re

from .exec import NODE_FILES

SENTINEL = "export function scenario(c) { return '__codecop_sentinel__'; }\n"
SNIPPET_OLD = "codecop_snippet_old.ts"
EXPORTS_SCENARIO = re.compile(r"\bexport\s+(?:async\s+)?function\s+scenario\b|\bexport\s*\{[^}]*\bscenario\b")
MUTATORS = {("Object", "defineProperty"), ("Object", "defineProperties"), ("Object", "assign"), ("Object", "setPrototypeOf"),
            ("Reflect", "set"), ("Reflect", "defineProperty"), ("Reflect", "deleteProperty")}


def lang_of(path: str) -> str:
    """The language a general lead's function runs in: python, node, go (generalgo.py), or '' (no proof route)."""
    p = str(path or "").lower()
    return "python" if p.endswith(".py") else "node" if p.endswith(NODE_FILES) else "go" if p.endswith(".go") else ""


def _tree(code: str):
    from .kinds.regex.extract import parser
    return parser("ts").parse(code.encode()).root_node


def _txt(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def defined(code: str) -> set[str]:
    """Top-level names a module declares (functions, classes, const/let/var)."""
    out = set()
    for st in _tree(code).named_children:
        node = st.child_by_field_name("declaration") if st.type == "export_statement" else st
        if node is None:
            continue
        if node.type in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                nm = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                if nm is not None and nm.type == "identifier":
                    out.add(_txt(nm))
        elif node.type in ("function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration",
                           "enum_declaration"):
            nm = node.child_by_field_name("name")
            if nm is not None:
                out.add(_txt(nm))
    return out


def _base(n):
    while n is not None and n.type in ("member_expression", "subscript_expression", "parenthesized_expression", "non_null_expression"):
        n = n.child_by_field_name("object") or (n.named_children[0] if n.named_children else None)
    return n


def touches(code: str, names: set[str]) -> list[str]:
    """Where driver or prelude code rebinds or changes a lifted name: `X = ...`, `X.y = ...`, `Object.assign(X, ...)`, or a
    top-level declaration of X."""
    root = _tree(code)
    if root.has_error:
        return ["does not parse"]
    out = []
    stack = [root]
    while stack:
        n = stack.pop()
        stack.extend(n.children)
        if n.type in ("assignment_expression", "augmented_assignment_expression"):
            left = n.child_by_field_name("left")
            b = _base(left)
            if b is not None and b.type == "identifier" and _txt(b) in names:
                out.append(f"sets {_txt(left)[:60]} (line {n.start_point[0] + 1})")
        elif n.type == "call_expression":
            f, args = n.child_by_field_name("function"), n.child_by_field_name("arguments")
            if f is not None and f.type == "member_expression" and args is not None and args.named_children:
                pair = (_txt(f.child_by_field_name("object")), _txt(f.child_by_field_name("property")))
                b = _base(args.named_children[0])
                if pair in MUTATORS and b is not None and b.type == "identifier" and _txt(b) in names:
                    out.append(f"{pair[0]}.{pair[1]}({_txt(b)}, ...) (line {n.start_point[0] + 1})")
    return out + [f"defines {x}" for x in sorted(defined(code) & names)]


def snippet(code: str, prelude: str, driver: str) -> str:
    tail = [] if EXPORTS_SCENARIO.search(driver) else ["export { scenario };"]
    return "\n".join([prelude.strip(), "", code.rstrip(), "", driver.strip(), *tail, ""])


def lift(root, ans: dict, st: dict, stand: list[str], texts: dict | None) -> dict:
    from .lift_node import lift as lift_node
    more = [(str(m.get("file") or ""), str(m.get("name") or "")) for m in ans.get("more") or [] if isinstance(m, dict)]
    return lift_node(root, str(ans.get("file") or ""), [str(n) for n in ans.get("names") or [] if n],
                     max_lines=int(st["general_lift_max_lines"]), max_depth=3, more=more, stand_ins=stand,
                     stubbed=[str(x) for x in ans.get("stubbed") or []], texts=texts, io_in_functions=True)


def packages_problem(imports: list[str]) -> list[str]:
    if not imports:
        return []
    return [f"the lifted code imports the package(s) {', '.join(imports)}; the Node sandbox installs no packages: list each name "
            "the code uses from them in `stand_ins` (or the package in `stubbed`) and define it in the prelude"]


def value(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


# the prompt's sandbox section for a TypeScript / JavaScript lead (prompts/prove_general.md has the Python one)
HOW = """## How the sandbox runs it
- TypeScript or JavaScript, in the stock Node image (Node 24): types are removed by Node itself (JSX cannot be run). Decorators (of a class, a member or a parameter) are left out of the lifted text: a decorated class (a framework service, a controller) is lifted as a plain class, so lift the class by its name and, in the driver, construct it with `new` and pass fakes for the dependencies its constructor takes (the ones the framework injects); its methods then run as written. CodeCop LIFTS the code from the repository by its syntax tree: `names` (top-level names of `file`: functions, classes, constants, enums) and every repository declaration they use, followed across files through relative imports and tsconfig path aliases (up to 3 files away), are copied as they are into ONE ES module. `more` adds top-level names of other files (for example the repository class production wires in). Node's own modules (`node:crypto`, ...) stay imports. Nothing of the repository is imported, so you cannot patch a repository module from outside.
- The sandbox installs NO npm packages. Every name the lifted code uses from a package (`prisma`, `stripe`, `Stripe`, `axios`, `z` from zod, ...) and every repository name that does I/O on import or needs a framework (a database client singleton, an ORM model, a config object read from the environment) is a STAND-IN: list it in `stand_ins` and declare it in `prelude` (`const prisma = {...}`, `class Stripe {...}`), which comes before the lifted code in the same module. A package whose every imported name you stand in for goes in `stubbed` (its import lines are dropped). Every stand-in names the repository line that defines or imports the real thing (`replaces`) and says how the real one behaves in what matters (`behaves`).
- `driver`: TypeScript or JavaScript that declares `function scenario(c)` or `async function scenario(c)` (do not export it). It builds the function's collaborators as in-process fakes (a fake repository, provider, clock, cache, mailer; a `globalThis.fetch` stand-in for an HTTP call), calls the lifted code on `c` (already parsed from the case's JSON), and returns a SHORT plain JSON value (object, array, string, number, boolean, null; no class instances) that states what a caller or a user would see: the status stored, the response, the events sent, the count of charges, the cache's answer. Catch the function's errors in the driver and return them as data (`{told: "error TypeError"}`). Build every fake fresh inside `scenario`: each case runs twice and must give the same output both times; module-level state the lifted code keeps (a Map cache) persists between calls, so reset what you can or return what the first call shows.
- The run has no network (a socket connect ends it), a frozen clock (`Date.now()` and `new Date()` are always 2026-01-01T00:00:00Z; pass times through the case or a fake clock), seeded randomness, a read-only file system apart from a scratch folder. Every fake is in-process.
- The driver and the prelude must not redeclare, reassign or set properties on a lifted name: the repository's code runs as it is.
- `fix`: text replacements in the repository's files (`file`, `old` text that occurs exactly once, `new` text), as small as possible. The sandbox lifts again from the fixed text.
- `cases`: each `case` is a JSON text passed to `scenario`. TRIGGER cases (the lead's inputs) carry `expected`: a JSON text of the output a correct program gives, derived from what the code intends, never from what the fix happens to return, and `intent`: the `path:line` where the repository states that output (a check or guard in the code, a docstring or comment, a test's assertion, a schema constraint, the documentation). Never invent the intent: when nothing in the repository states it, set `intent` to "none"; the lead then becomes a question for the owner, not a bug. CONTROL cases (`control` true, no `expected`) are inputs the fix must not change: normal paths, edge values next to the trigger (not only round values), the other branches of the changed code. At least one of each; several controls near the trigger.
"""


def prompt(text: str) -> str:
    """The Python prover prompt turned into the Node one: its sandbox section and the language words."""
    a = text.index("## How the sandbox runs it")
    b = text.index("The sandbox runs every case")
    return (text[:a] + HOW + "\n" + text[b:]).replace("a language other than Python", "a language other than TypeScript or JavaScript")
