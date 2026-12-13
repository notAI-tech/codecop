"""A value from the request pasted into SQL text instead of bound: one Check row, "value pasted into SQL: bind it".

High precision only. A row is raised for a changed line that writes a value into SQL text with `format!` (Rust), an
f-string or `%` / `.format` (Python) or a template string (JavaScript, TypeScript), where:
  - the text around it is SQL and the value goes where a value goes (after `=`, `<`, `>`, IN, LIKE, VALUES or SET), not
    where a table or a column name goes;
  - the value traces to the request inside the same function: a request accessor (`req.query.x`, `request.args[..]`,
    `params.user`), a parameter of a handler (an extractor such as `Query<..>`, `Json<..>`, `Path<..>`, a route
    decorator, `(req, res)`), or a local assigned from one of those;
  - it is not a constant (an UPPER_CASE name, a literal) and not turned into a number first (`int(..)`, `.parse::<i64>()`,
    `Number(..)`).
The row's one state is "value bound, not pasted": CodeCop reads the line again when it is run (basis read) and it reads
Problem found while the value is still pasted. Nothing runs: the files are read as text.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

STATE = "value bound, not pasted"
WHAT = "value pasted into SQL: bind it"
SQLISH = re.compile(r"(?i)\b(select\b[\s\S]*\bfrom|insert\s+into|update\s+\w+\s+set|delete\s+from|\bwhere\b)")
VALUE_SLOT = re.compile(r"(?i)(?:=|<>|!=|<=|>=|<|>|\bin\s*\(?|\blike|\bvalues\s*\(|,|\bset\s+\w+\s*=)\s*['\"(]*\s*$")
REQUEST = re.compile(r"""(?x)^(?:req|request|ctx\.request|ctx\.req|event|params|query|body|payload|form|args|input)
    (?:\.(?:query|params|body|args|form|json|GET|POST|query_params|path_params|data|values|cookies|headers))?(?:\.|\[|$)""")
HANDLER_RS = re.compile(r"\b(?:Query|Json|Path|Form|Extension|web::Query|web::Json|web::Path|web::Form|axum::extract::\w+|actix_web::web::\w+)\s*<")
HANDLER_PY = re.compile(r"@(?:\w+\.)?(?:get|post|put|patch|delete|route|api_route|api_view)\b|\brequest\b")
HANDLER_JS = re.compile(r"\(\s*(?:req|request)\b|@(?:Get|Post|Put|Patch|Delete|Query|Param|Body)\b|\b(?:Request|NextRequest)\b")
NUMBER = re.compile(r"\b(?:int|float|Number|parseInt|parseFloat)\s*\(|\.parse::<\s*[iuf]\d+|\bas\s+[iuf]\d+\b|\.parse\(\)\s*\?")
CONST = re.compile(r"^[A-Z][A-Z0-9_]*$")
FN_HEAD = {
    ".rs": re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(\w+)"),
    ".py": re.compile(r"^\s*(?:async\s+)?def\s+(\w+)"),
    ".ts": re.compile(r"(?:function\s+(\w+)|(\w+)\s*=\s*(?:async\s*)?(?:function|\()|^\s*(?:public\s+|private\s+)?(?:async\s+)?(\w+)\s*\([^)]*\)\s*[:{])"),
}
FN_HEAD[".js"] = FN_HEAD[".tsx"] = FN_HEAD[".jsx"] = FN_HEAD[".mjs"] = FN_HEAD[".ts"]


def _fn_of(lines: list[str], at: int, ext: str) -> tuple[str, int, str]:
    """(function name, its first line, its text up to `at`) of the function around line `at` (1-based), read upwards."""
    head = FN_HEAD.get(ext)
    if head is None:
        return "", 1, "\n".join(lines[:at])
    for i in range(at - 1, max(-1, at - 400), -1):
        m = head.search(lines[i])
        if m and (ext != ".py" or len(lines[i]) - len(lines[i].lstrip()) <= len(lines[at - 1]) - len(lines[at - 1].lstrip())):
            name = next((g for g in m.groups() if g), "")
            # the signature and decorators above it count as the function's own text
            start = i
            while start > 0 and lines[start - 1].lstrip().startswith(("@", "#[")):
                start -= 1
            return name, start + 1, "\n".join(lines[start:at])
    return "", 1, "\n".join(lines[max(0, at - 60):at])


def _pieces(line: str, ext: str) -> list[tuple[str, str]]:
    """(the SQL text before the value, the value's expression) for each value written into a string on the line."""
    out = []
    if ext == ".rs":
        for m in re.finditer(r"format!\s*\(\s*r?#*\"((?:[^\"\\]|\\.)*)\"#*\s*((?:,[^;]*)?)\)", line):
            text, args = m.group(1), [a.strip() for a in re.split(r",(?![^()]*\))", m.group(2).lstrip(","))] if m.group(2) else []
            pos = 0
            for f in re.finditer(r"\{([^{}:]*)(?::[^{}]*)?\}", text):
                name = f.group(1).strip()
                if not name or name.isdigit():
                    name = args[pos] if pos < len(args) else ""
                    pos += 1
                elif "=" in " ".join(args):
                    named = dict(a.split("=", 1) for a in args if "=" in a)
                    name = named.get(name, name).strip()
                out.append((text[:f.start()], name))
    elif ext == ".py":
        for m in re.finditer(r"\bf(?:\"((?:[^\"\\]|\\.)*)\"|'((?:[^'\\]|\\.)*)')", line):
            text = m.group(1) if m.group(1) is not None else m.group(2)
            for f in re.finditer(r"\{([^{}!:]+)[^{}]*\}", text):
                out.append((text[:f.start()], f.group(1).strip()))
    else:
        for m in re.finditer(r"`((?:[^`\\]|\\.)*)`", line):
            text = m.group(1)
            if re.search(r"\bsql\s*$|\bSQL\s*$", line[:m.start()]):
                continue        # a tagged template (sql`...`) binds its values
            for f in re.finditer(r"\$\{([^{}]+)\}", text):
                out.append((text[:f.start()], f.group(1).strip()))
    return out


def _traces(expr: str, fn_text: str, ext: str) -> str:
    """Why the value comes from the request ("" when it does not, or when it is a constant or a number)."""
    expr = expr.strip().lstrip("&*").strip()
    root = re.split(r"[.\[(]", expr)[0].strip()
    if not root or CONST.match(root) or not re.match(r"^[A-Za-z_]\w*$", root) or NUMBER.search(expr):
        return ""
    if REQUEST.match(expr) and "." in expr or re.match(r"^(?:req|request)\b", expr):
        return f"`{expr}` is read from the request"
    # a local assigned from the request
    for m in re.finditer(rf"(?m)^\s*(?:let\s+(?:mut\s+)?|const\s+|var\s+|let\s+)?{re.escape(root)}\s*(?::[^=]+)?=\s*(.+)$", fn_text):
        rhs = m.group(1).strip()
        if NUMBER.search(rhs) or re.match(r"^[\"'`]", rhs) or re.match(r"^[A-Z][A-Z0-9_]*\b", rhs):
            return ""
        if REQUEST.match(rhs.lstrip("&*")) and ("." in rhs or "[" in rhs):
            return f"`{root}` is read from the request ({rhs[:60]})"
    # a parameter of a handler
    head = fn_text.split("{", 1)[0] if ext == ".rs" else fn_text[:600]
    if ext == ".rs":
        pm = re.search(rf"\b{re.escape(root)}\s*:\s*([^,)]+)", head) or re.search(rf"\(\s*{re.escape(root)}\s*\)\s*:\s*([^,)]+)", head)
        if pm and HANDLER_RS.search(pm.group(1) + "<") and not re.search(r"(?i)^\s*&?\s*(?:str|String)\b", pm.group(1)):
            return f"`{root}` comes from the request ({pm.group(1).strip()[:40]})"
        if re.search(rf"\b(?:Query|Json|Path|Form)\s*\(\s*{re.escape(root)}\s*\)", head):
            return f"`{root}` comes from the request"
        return ""
    if ext == ".py":
        if re.search(rf"def\s+\w+\s*\([^)]*\b{re.escape(root)}\b", head) and HANDLER_PY.search(head.split("def", 1)[0] + " " + head):
            return f"`{root}` is a parameter of a request handler"
        return ""
    if re.search(rf"\(\s*[^)]*\b{re.escape(root)}\b[^)]*\)\s*(?:=>|\{{)", head) and HANDLER_JS.search(head):
        return f"`{root}` is a parameter of a request handler"
    return ""


def find(root: Path, change: dict, sha, item_id) -> list[dict]:
    """The rows: one per changed line that pastes a request value into SQL text."""
    from .expect import _added
    out = []
    for f in change.get("files") or []:
        p = f.get("path") or ""
        ext = os.path.splitext(p)[1]
        if ext not in FN_HEAD or f.get("status") == "deleted" or f.get("binary") or re.search(r"(?i)(^|/)(tests?|__tests__|spec|examples?)/|_test\.|\.test\.|\.spec\.", p):
            continue
        rows = _added(root, f)
        if not rows:
            continue
        try:
            lines = (Path(root) / p).read_text(errors="replace").splitlines()
        except OSError:
            continue
        for i, t in rows:
            if len(t) > 600 or not SQLISH.search(t):
                continue
            for before, expr in _pieces(t, ext):
                if not SQLISH.search(before) or not VALUE_SLOT.search(before):
                    continue
                name, first, text = _fn_of(lines, i, ext)
                why = _traces(expr, text, ext)
                if not why:
                    continue
                fp = sha("pasted", p, " ".join(t.split()))[:16]
                out.append({"id": item_id("query", p, name, "pasted", expr), "slot": sha("pasted", p, name, expr)[:16], "kind": "query",
                            "file": p, "line": i, "where": f"{p}:{i}", "symbol": name, "what": f"{WHAT} (`{expr[:60]}`)",
                            "change": "new", "must_show": [STATE], "fingerprint": fp,
                            "detail": {"statement": "pasted", "pasted": {"expr": expr[:120], "why": why, "line": " ".join(t.split())[:300]}}})
                break
    return out[:10]


def check(root: Path, it: dict) -> dict:
    """CodeCop's read of the row's line now: Problem found while the value is still pasted, else Shown."""
    d = (it.get("detail") or {}).get("pasted") or {}
    try:
        lines = (Path(root) / it["file"]).read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    line = lines[it["line"] - 1] if 0 < it["line"] <= len(lines) else ""
    ext = os.path.splitext(it["file"])[1]
    still = any(expr == d.get("expr") for _, expr in _pieces(line, ext))
    ev = {"lines": [{"file": it["file"], "line": it["line"], "text": line[:240]}]}
    if still:
        return {"state": STATE, "basis": "read", "outcome": "does_not_hold", "evidence": ev,
                "result": f"{d.get('why') or 'a request value'} and is written into the SQL text at {it['where']}: bind it "
                          "(? or $1 with the value passed to the driver) so a quote in it cannot change the statement"}
    return {"state": STATE, "basis": "read", "evidence": ev, "result": f"`{d.get('expr')}` is no longer written into the SQL text at {it['where']}"}
