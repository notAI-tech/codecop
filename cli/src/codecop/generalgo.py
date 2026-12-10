"""The general prover's Go run (generalprove.py): what differs from the Python one.

The function is lifted by lift_go.py (one `package main`: the repository's packages merged, third-party names renamed
`alias_Name` for the prelude to declare, the clock and randomness rewritten to the harness's), and the lifted files, the
prelude and the driver go to the exec container as one archive (exec.py LANGS["go"]: the stock golang image, no module
download, cgo off, no network). The container builds the program with exec_harness/child.go as its main and runs each
call in a process of its own; a build error comes back with the compiler's message for the repair call. Outputs are JSON
text.
"""

from __future__ import annotations

import re

from .generalnode import value  # noqa: F401 -- outputs are JSON text, as Node's
from .lift_go import archive, unarchive

PRELUDE, DRIVER = "codecop_prelude.go", "codecop_driver.go"


def _tree(code: str):
    from .kinds.regex.extract import parser
    if not re.match(r"\s*(//[^\n]*\n\s*)*package\s", code):
        code = "package main\n" + code
    return parser("go").parse(code.encode()).root_node


def _txt(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _sources(code: str) -> list[str]:
    return list(unarchive(code).values()) if code.lstrip().startswith("-- ") else [code]


def defined(code: str) -> set[str]:
    """Top-level names Go source declares (functions, types, vars, consts; not methods). `code` may be an archive."""
    out = set()
    for src in _sources(code):
        for st in _tree(src).named_children:
            if st.type == "function_declaration":
                out.add(_txt(st.child_by_field_name("name")))
            elif st.type in ("type_declaration", "var_declaration", "const_declaration"):
                for sp in st.named_children:
                    specs = sp.named_children if sp.type in ("var_spec_list",) else [sp]
                    for x in specs:
                        if x.type in ("type_spec", "type_alias"):
                            out.add(_txt(x.child_by_field_name("name")))
                        elif x.type in ("var_spec", "const_spec"):
                            out |= {_txt(n) for n in x.children_by_field_name("name")}
    return out


def _base(n):
    while n is not None and n.type in ("selector_expression", "index_expression", "parenthesized_expression", "unary_expression"):
        n = n.child_by_field_name("operand") or (n.named_children[0] if n.named_children else None)
    return n


def touches(code: str, names: set[str]) -> list[str]:
    """Where driver or prelude code changes a lifted name: `X = ...`, `X.f = ...`, `X++`, a top-level declaration of X, or a
    method declared on a lifted type."""
    root = _tree(code)
    if root.has_error:
        return ["does not parse"]
    out = []
    stack = [root]
    while stack:
        n = stack.pop()
        stack.extend(n.children)
        if n.type in ("assignment_statement", "inc_statement", "dec_statement"):
            left = n.child_by_field_name("left") if n.type == "assignment_statement" else n.named_children[0] if n.named_children else None
            for t in (left.named_children if left is not None and left.type == "expression_list" else [left]):
                b = _base(t)
                if b is not None and b.type == "identifier" and _txt(b) in names:
                    out.append(f"sets {_txt(t)[:60]} (line {n.start_point[0]})")
        elif n.type == "method_declaration":
            recv = n.child_by_field_name("receiver")
            typ = next((_txt(c) for c in _walk(recv) if c.type == "type_identifier"), "") if recv is not None else ""
            if typ in names:
                out.append(f"declares the method {typ}.{_txt(n.child_by_field_name('name'))} on a lifted type (line {n.start_point[0]})")
    return out + [f"defines {x}" for x in sorted(defined(code) & names)]


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(n.children)


def _main(src: str) -> str:
    src = re.sub(r"^\s*package\s+\w+\s*\n", "", src.strip() + "\n", count=1)
    return "package main\n\n" + src


def snippet(code: str, prelude: str, driver: str) -> str:
    """The program as one archive: the lifted files, the prelude and the driver (the container adds child.go and go.mod)."""
    return archive({**unarchive(code), PRELUDE: _main(prelude), DRIVER: _main(driver)})


def lift(root, ans: dict, st: dict, stand: list[str], texts: dict | None) -> dict:
    from .lift_go import lift as lift_go
    more = [(str(m.get("file") or ""), str(m.get("name") or "")) for m in ans.get("more") or [] if isinstance(m, dict)]
    return lift_go(root, str(ans.get("file") or ""), [str(n) for n in ans.get("names") or [] if n],
                   max_lines=int(st["general_lift_max_lines"]), max_depth=3, more=more, stand_ins=stand,
                   stubbed=[str(x) for x in ans.get("stubbed") or []], texts=texts)


def packages_problem(third: dict, stand: list[str], stubbed: set[str]) -> list[str]:
    """Each third-party `alias.Name` the lifted code uses must be a stand-in (or its package `stubbed`): no module is there."""
    missing = sorted(k for k, (path, _) in third.items() if k not in stand and path not in stubbed and k.split(".")[0] not in stubbed)
    if not missing:
        return []
    return [f"the lifted code uses names of third-party packages: {', '.join(missing[:30])}; the Go sandbox downloads no modules: "
            "each is renamed alias_Name in the lifted code (" + ", ".join(third[k][1] for k in missing[:6]) + "): list each in "
            "`stand_ins` (or its package's import path in `stubbed`) and declare the renamed name in the prelude"]


# the prompt's sandbox section for a Go lead (prompts/prove_general.md has the Python one)
HOW = """## How the sandbox runs it
- Go, in the stock golang image (Go 1.27), built as ONE `package main`: CodeCop LIFTS the code from the repository by its syntax tree: `names` (top-level names of `file`'s package: functions, types, vars, consts; a method as `Type.Method`) and every declaration they use, followed into the module's other packages (from go.mod; up to 3 packages away), are copied as they are. A method of a lifted type is lifted when its name is used. A name of another repository package (`user.Service`) becomes its plain name (`Service`), or `<package>_Name` (`user_Service`) when two packages declare it. `more` adds top-level names of other files ({file, name}). Standard-library imports stay imports. Nothing of the repository is imported or built from its go.mod.
- NO modules are downloaded. Every third-party name the lifted code uses (`gorm.DB`, `echo.Context`, `stripe.Key`, `jwt.Parse`, `uuid.New`, ...) is RENAMED `alias_Name` in the lifted code (`gorm_DB`, `echo_Context`, `stripe_Key`, `jwt_Parse`, `uuid_New`; the alias is the name the file uses) and is a STAND-IN: list it in `stand_ins` as `alias.Name` and declare `alias_Name` in `prelude` (a type with the fields and methods the code uses, a func, a var). A repository name that does I/O or needs a framework (a database handle, a client built from config) can be a stand-in too: list its plain name; it is then not lifted and the prelude declares it under that name. Every stand-in names the repository line that defines or imports the real thing (`replaces`) and says how the real one behaves in what matters (`behaves`).
- `prelude` and `driver` are Go source files of the same package main: start each with its own `import (...)` block (no `package` line needed; an unused import does not build). `driver` declares `func scenario(c json.RawMessage) any`: it builds the function's collaborators as in-process fakes (a fake repository implementing the repository's interface, a fake provider, an `httptest.NewRecorder` and `httptest.NewRequest` for a handler, an `http.DefaultTransport` set inside `scenario` to a fake `http.RoundTripper` for an outbound call), unmarshals `c` (the case's JSON), calls the lifted code, and returns a SHORT plain value (map[string]any, slice, string, number, bool, nil) that states what a caller or a user would see: the status and body returned, the row stored, the calls made, the error's text. Return errors as data (`map[string]any{"err": err.Error()}`); a panic is reported by kind.
- Each call runs in a process of its own, twice per case; both outputs must be the same. The run has no network (a call through the default HTTP transport or resolver ends it), a frozen clock (`time.Now()` in the lifted code reads `codecopClock`, 2026-01-01T00:00:00Z; the driver may set `codecopClock` to another `time.Time`), seeded `math/rand` and `crypto/rand`, a read-only file system apart from a scratch folder.
- The driver and the prelude must not reassign or set fields of a lifted package-level name, redeclare a lifted name, or declare methods on a lifted type: the repository's code runs as it is.
- A build error comes back with the compiler's message for your repair call: the files are `lift<n>_<path>_go.go` (lifted), `codecop_prelude.go` and `codecop_driver.go`.
- `fix`: text replacements in the repository's files (`file`, `old` text that occurs exactly once, `new` text), as small as possible. The sandbox lifts again from the fixed text. A fix that uses a package its file does not import also adds the import line (another replacement in that file's import block).
- `cases`: each `case` is a JSON text passed to `scenario`. TRIGGER cases (the lead's inputs) carry `expected`: a JSON text of the output a correct program gives, derived from what the code intends, never from what the fix happens to return, and `intent`: the `path:line` where the repository states that output (a check or guard in the code, a doc comment, a test's assertion, a schema constraint, the documentation). Never invent the intent: when nothing in the repository states it, set `intent` to "none"; the lead then becomes a question for the owner, not a bug. CONTROL cases (`control` true, no `expected`) are inputs the fix must not change: normal paths, edge values next to the trigger (not only round values), the other branches of the changed code. At least one of each; several controls near the trigger.
"""


def prompt(text: str) -> str:
    """The Python prover prompt turned into the Go one: its sandbox section and the language words."""
    a = text.index("## How the sandbox runs it")
    b = text.index("The sandbox runs every case")
    return (text[:a] + HOW + "\n" + text[b:]).replace("a language other than Python", "a language other than Go")
