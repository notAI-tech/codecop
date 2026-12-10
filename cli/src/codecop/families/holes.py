"""Role-typed filling of a template's run-time parts, and its conditional arms: the static family (no code runs).

Each «expr» of a site's template gets a role from the SQL around it (role()):

  value      becomes a typed bind (`?`), or the literal the placeholder holds
  table, column, list, cte
             a name: resolved through constants, the string arms of the statement that defines it, string-returning
             helpers, and struct-literal fields taken jointly per literal (cfg.Table and cfg.KeyCol vary together)
  predicate, tail, order
             when not resolvable, left out (`TRUE`, nothing, `1`): the statement is a superset of what runs and its
             basis is `part_left_out` (a baseline only, never a fix)
  «or: …»    an optional arm: two variants, with and without it

Variants are the base choice plus one alternative at a time, never every combination.

Reads repository source as text only. Never executes anything.
"""

from __future__ import annotations

import collections
import os
import re
from pathlib import Path

from ..mechanism import VALUE_CALL
from ..sqlcut import part_was_cut
from . import model

PH = re.compile(r"«([^»]*)»")
EXT = {"rust": ".rs", "go": ".go", "python": ".py", "typescript": ".ts", "java": ".java"}
DEFAULTS = {"max_choices": 12, "max_variants": 36, "max_package_bytes": 3_000_000}
STRLIT = r'(?:r#"(?P<raw>.*?)"#|"(?P<s>(?:[^"\\\n]|\\.)*)"|`(?P<bt>[^`]*)`)'
BIND = "\x00BIND\x00"


class Source:
    """Repository files read as text, with the sibling files of a package (tests left out)."""

    def __init__(self, root: Path | str, max_package_bytes: int = DEFAULTS["max_package_bytes"]):
        self.root = Path(root)
        self.files: dict[str, str] = {}
        self.dirs: dict[tuple[str, str], str] = {}
        self.max_package_bytes = max_package_bytes

    def text(self, rel: str) -> str:
        if rel not in self.files:
            try:
                self.files[rel] = (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self.files[rel] = ""
        return self.files[rel]

    def repo_consts(self, name: str, lang: str) -> set[str]:
        """String constants named `name` anywhere in the repository's non-test source of that language (a constant in
        another module of the crate or package). Built once per language."""
        key = ("__consts__", lang)
        if key not in self.dirs:
            from ..discover import list_files
            from ..discover.base import is_test_path
            idx: dict[str, set[str]] = collections.defaultdict(set)
            pat = re.compile(r"(?:const|static)\s+([A-Z][A-Z0-9_]+)\s*(?::\s*&(?:'static\s+)?str)?\s*=\s*" + STRLIT + r"\s*;", re.S) \
                if lang == "rust" else re.compile(r"(?m)^\s*(?:const\s+|final\s+static\s+String\s+|static\s+final\s+String\s+|public\s+static\s+final\s+String\s+|private\s+static\s+final\s+String\s+)?([A-Z][A-Z0-9_]+)\s*(?:string\s*|:\s*str\s*)?=\s*" + STRLIT + r"\s*;?\s*$")
            ext = EXT.get(lang, ".x")
            try:
                files = [f for f in list_files(self.root) if f.endswith(ext) and not is_test_path(f)]
            except OSError:
                files = []
            for f in files:
                for m in pat.finditer(self.text(f)):
                    idx[m.group(1)].add(lit_value(m))
            self.dirs[key] = idx          # type: ignore[assignment]
        return set(self.dirs[key].get(name, ()))      # type: ignore[union-attr]

    def package(self, rel: str, lang: str) -> str:
        d = os.path.dirname(rel)
        if (d, lang) not in self.dirs:
            out = []
            try:
                for f in sorted(os.listdir(self.root / d)):
                    if f.endswith(EXT.get(lang, ".x")) and not re.search(r"_test\.|^test_|tests\.rs$", f):
                        out.append(self.text(os.path.join(d, f)))
            except OSError:
                pass
            self.dirs[(d, lang)] = "\n".join(out)[: self.max_package_bytes]
        return self.dirs[(d, lang)]


def lit_value(m: re.Match) -> str:
    if m.group("raw") is not None:
        return m.group("raw")
    if m.group("bt") is not None:
        return m.group("bt")
    return m.group("s").replace('\\"', '"').replace("\\n", "\n").replace("\\'", "'")


def as_literal(expr: str) -> str | None:
    m = re.fullmatch(r"(?:String::from\()?" + STRLIT + r"\)?(?:\.(?:to_string|into|to_owned)\(\))?", expr.strip(), re.S)
    return lit_value(m) if m else None


def func_window(text: str, line: int, lang: str) -> str:
    lines = text.split("\n")
    i = min(max(line - 1, 0), max(len(lines) - 1, 0))
    start = max(0, i - 400)
    pat = {"rust": r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?fn\s", "go": r"^func\s",
           "python": r"^\s*(?:async\s+)?def\s"}.get(lang, r"^\S")
    j = i
    while j > start and not re.match(pat, lines[j]):
        j -= 1
    return "\n".join(lines[j:i + 60])


def consts(text: str, name: str) -> set[str]:
    out = set()
    n = re.escape(name)
    for m in re.finditer(r"(?:const|static|pub const|let)\s+" + n + r"\s*(?::\s*&(?:'static\s+)?str)?\s*=\s*" + STRLIT + r"\s*;", text, re.S):
        out.add(lit_value(m))
    for m in re.finditer(r"(?m)^\s*(?:const\s+|var\s+)?" + n + r"\s*(?:string\s*)?=\s*" + STRLIT + r"\s*$", text):
        out.add(lit_value(m))
    for m in re.finditer(r"(?:const|static)\s+" + n + r"\s*:\s*(?:usize|u64|u32|i64|i32|u16|u8)\s*=\s*([\d_]+)\s*;", text):
        out.add(m.group(1).replace("_", ""))
    for m in re.finditer(r"(?m)^\s*(?:const\s+)?" + n + r"\s*(?:int\d*\s*)?=\s*(\d+)\s*$", text):
        out.add(m.group(1))
    return out


def local_arms(win: str, name: str, lang: str) -> list[str] | None:
    """String literals of the statement that defines `name`; None when it also formats or calls."""
    m = None
    for m in re.finditer(r"(?:let\s+(?:mut\s+)?" + re.escape(name) + r"\b[^=;]*=|\b" + re.escape(name) + r"\s*:?=)(?!=)", win):
        pass
    if not m:
        return None
    rest = win[m.end():]
    depth = 0
    end = len(rest)
    for i, ch in enumerate(rest):
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        elif (ch == ";" or (ch == "\n" and lang in ("go", "python"))) and depth <= 0:
            end = i
            break
        if depth < 0:
            end = i
            break
    stmt = rest[:end]
    if re.search(r"format!|Sprintf|\.join\(|Join\(|\+|f\"|\.format\(|push", stmt):
        return None
    bare = re.sub(r"\.(?:to_string|to_owned|into|as_str|clone|as_ref)\(\)|\bString::from\(|\bSome\(|\bOk\(", "",
                  re.sub(STRLIT, '""', stmt, flags=re.S))
    if re.search(r"[\w$\])]\s*\(", bare):
        return None         # `timeExpr(query, "hour")`: the call's string arguments are not its values
    vals = [lit_value(x) for x in re.finditer(STRLIT, stmt, re.S)]
    if lang == "rust" and "match" in stmt:
        vals = [lit_value(x) for x in re.finditer(r"=>\s*" + STRLIT, stmt, re.S)] or vals
    return list(dict.fromkeys(vals)) or None


_EMPTY = r"(?:\"\"|''|``|null|undefined|None)"
EMPTY_ARM = re.compile(r"^(?P<c1>[^?]+?)\s*\?\s*(?P<a1>.+?)\s*:\s*" + _EMPTY + r"\s*$|^(?P<c2>[^?]+?)\s*\?\s*" + _EMPTY
                       + r"\s*:\s*(?P<a2>.+?)\s*$|^(?P<a3>.+?)\s+if\s+(?P<c3>.+?)\s+else\s+" + _EMPTY + r"\s*$", re.S)


def empty_arm(expr: str) -> tuple[str, str] | None:
    """(condition, other arm) of `c ? x : ""` / `c ? "" : x` / `x if c else ""`: the empty arm is a statement the site
    really sends (the clause is simply not there), so it is an exact variant, not a part left out."""
    m = EMPTY_ARM.match(expr.strip())
    if not m:
        return None
    for c, a in (("c1", "a1"), ("c2", "a2"), ("c3", "a3")):
        if m.group(c) is not None:
            return m.group(c).strip(), m.group(a).strip()
    return None


def def_stmt(win: str, name: str, lang: str) -> str | None:
    """The right-hand side of the last statement in `win` that assigns `name`."""
    m = None
    for m in re.finditer(r"(?:(?:let|const|var)\s+(?:mut\s+)?" + re.escape(name) + r"\b[^=;]*=|\b" + re.escape(name) + r"\s*:?=)(?![=>])", win):
        pass
    if not m:
        return None
    rest, depth = win[m.end():], 0
    for i, ch in enumerate(rest):
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
            if depth < 0:
                return rest[:i]
        elif (ch == ";" or (ch == "\n" and lang in ("go", "python"))) and depth <= 0:
            return rest[:i]
    return rest


def fn_returns(text: str, name: str, lang: str) -> list[str] | None:
    pat = {"rust": r"fn\s+%s\s*(?:<[^>]*>)?\s*\(([^)]*)\)[^{;]*\{", "go": r"func\s+(?:\([^)]*\)\s*)?%s\s*\(([^)]*)\)[^{]*\{",
           "python": r"def\s+%s\s*\(([^)]*)\)[^:]*:"}.get(lang)
    if not pat:
        return None
    m = re.search(pat % re.escape(name), text)
    if not m:
        return None
    body = text[m.end():]
    end = len(body)
    if lang == "python":
        mm = re.search(r"\n(?=\S)", body)
        end = mm.start() if mm else len(body)
    else:
        depth = 1
        for i, ch in enumerate(body):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
    body = body[:end]
    if re.search(r"format!|Sprintf|Fprintf|\.join\(|Join\(|push_str|WriteString|f\"|\.format\(", body):
        return None
    vals = [v for v in dict.fromkeys(lit_value(x) for x in re.finditer(STRLIT, body, re.S)) if v.strip()]
    return vals[:8] or None


def struct_groups(pkg: str, fields: list[str]) -> list[dict]:
    """Joint values: every {...} literal (no nested braces) that sets all `fields` to strings."""
    out: list[dict] = []
    for g in re.finditer(r"\{([^{}]{0,1500})\}", pkg):
        body = g.group(1)
        vals = {}
        for f in fields:
            m = re.search(r"\b" + re.escape(f) + r"\s*:\s*" + STRLIT, body)
            if not m:
                break
            vals[f] = lit_value(m)
        else:
            if vals not in out:
                out.append(vals)
    return out


def raw_role(left: str, right: str) -> str:
    """The prototype's fine role of a part from the SQL text around it."""
    l = left.rstrip()
    r = right.lstrip()
    lu = l.upper()
    if left.endswith("'") and right.startswith("'"):
        return "qvalue"
    if l.count("'") % 2 == 1 and "'" in right.split("\n")[0]:
        return "instring"
    if re.search(r"\bBETWEEN\s+(?:«[^»]*»|\S+)\s+AND\s*$", lu):
        return "value"          # the upper bound of BETWEEN, not a predicate after AND
    if re.search(r"(\bLIMIT|\bOFFSET|[=<>]|!=|\bLIKE|\bILIKE|\bIN\s*\(|\bANY\s*\(|\bINTERVAL|toInterval\w+\(|\bAT\s+TIME\s+ZONE|\bVALUES\s*\((?:[^()]|\([^()]*\))*|\bTOP|\bSET\s+\w+\s*=|\bTHEN|\bELSE|\bBETWEEN)\s*$", lu):
        return "value"
    if re.search(r"(\bFROM|\bJOIN|\bINTO|\bUPDATE|\bTABLE|\bEXISTS|\bONLY)\s*$", lu) or (
            re.search(r"\w\.$", l) and re.search(r"(\bFROM|\bJOIN|\bINTO|\bUPDATE|\bTABLE)\s+[\w\"`]+\.$", lu)):
        return "table"
    if re.search(r"(\bWHERE|\bAND|\bOR|\bON|\bHAVING|\bPREWHERE|\bNOT|\bWHEN)\s*\(?\s*$", lu):
        return "bool"
    if re.search(r"\bWITH\s*$", lu) or (re.search(r"\),\s*$", l) and re.match(r"\s*,?\s*(SELECT|\w+\s+AS\s*\()", right, re.I)):
        return "cte"
    if re.search(r"\bORDER\s+BY\s*$", lu):
        return "order"
    if re.search(r"(\bSELECT|\bDISTINCT|,|\bBY|\()\s*$", lu):
        return "expr"
    if re.search(r"\w\.$", l):
        return "colname"
    if r.startswith("."):
        return "alias"
    if re.match(r"\s*(AND|OR|ORDER|GROUP|LIMIT|\)|$|UNION|SETTINGS|FORMAT)", PH.sub(" ", right), re.I):
        return "tail"          # (a run-time part followed by more of them and then a clause end: a tail too)
    return "unknown"


def whole(text: str) -> bool:
    """A string that can stand for a whole part: balanced parentheses, not ending or starting in an operator."""
    t = text.strip()
    if not t or t.count("(") != t.count(")") or t.count("'") % 2:
        return False
    return not re.search(r"(=|<|>|\bAND|\bOR|\bNOT|\(|,|\bWHERE|\bON)\s*$", t, re.I) and not re.match(r"^\s*(\)|AND\b|OR\b|,)", t, re.I)


ROLE_OF = {"qvalue": "value", "instring": "value", "value": "value", "table": "table", "bool": "predicate", "cte": "cte",
           "order": "order", "expr": "list", "colname": "column", "alias": "column", "tail": "tail", "unknown": "unknown"}


def role(left: str, right: str) -> str:
    """The family data model's role of a part (model.ROLES)."""
    return ROLE_OF[raw_role(left, right)]


def _short(text: str, n: int = 60) -> str:
    """`text` with each run-time part's code text cut to `n` characters: context for role(), never statement text."""
    return PH.sub(lambda m: m.group(0) if len(m.group(1)) <= n else "«" + m.group(1)[:n] + "…»", text)


def fill(site: dict, src: Source, settings: dict | None = None) -> tuple[list[dict], list[str]]:
    """The static variants of one site: ([model.variant], reasons it could not be filled). Never both empty when the
    site has parts: either variants or at least one reason."""
    cfg = {**DEFAULTS, **(settings or {})}
    maxc = int(cfg["max_choices"])
    sql = site.get("sql") or ""
    lang = site.get("language") or ""
    holes = [(m.start(), m.end(), m.group(1)) for m in PH.finditer(sql)]
    if not holes:
        return [], []
    file = site.get("file") or ""
    text = src.text(file)
    pkg = src.package(file, lang)
    win = func_window(text, int(site.get("line") or 1), lang)
    bases: dict[str, set[str]] = collections.defaultdict(set)
    for _, _, e in holes:
        m = re.fullmatch(r"(?:&)?(\w+(?:\[[^\]]*\])?)\.(\w+)", e.strip())
        if m and m.group(1) != "self":
            bases[m.group(1)].add(m.group(2))
        m = re.fullmatch(r"self\.(\w+)\.(\w+)", e.strip())
        if m:
            bases["self." + m.group(1)].add(m.group(2))
    joint = {b: struct_groups(pkg, sorted(fs)) for b, fs in bases.items()}
    choices: list[tuple[str, object]] = []
    fails: list[str] = []
    approx: list[str] = []
    cut: list[str] = []         # optional arms whose text was cut: their variant is not built
    for (a, b, e) in holes:
        # the SQL around the part, a long neighbouring part shown by its start only: it must not hide the clause it sits in
        left, right = _short(sql[:a])[-200:], _short(sql[b:b + 4000])[:80]
        es = e.strip()
        ro = raw_role(left, right)
        if es.startswith("or:"):
            arm = es[3:].strip()
            if part_was_cut(arm):       # the arm's text was cut: only the statement without it is whole
                choices.append(("opt", [("", f"without {arm[:40]}")]))
                cut.append(f"the arm {arm[:60]}: not measured, SQL cut off")
                continue
            choices.append(("opt", [(" " + arm + " " if arm else "", f"with {arm[:40]}"), ("", f"without {arm[:40]}")]))
            continue
        if part_was_cut(es) and ro not in ("bool", "tail", "order"):    # left out below whatever its text: no cut text is used
            fails.append(f"{ROLE_OF[ro]}: not measured, SQL cut off: {es[:60]}")
            choices.append(("fail", [("NULL", "")]))
            continue
        lv = as_literal(es)
        if lv is not None and es.startswith("`") and "${" in es:
            lv = None           # a JS template with a value in it (`%${q}%`) is built at run time: a value, not a literal
        if lv is not None:
            choices.append(("lit", [(lv, "literal")]))
            continue
        name_only = re.fullmatch(r"[A-Za-z_$][\w$]*", es)
        ea = empty_arm(es) or (empty_arm(def_stmt(win, es, lang) or "") if name_only else None)
        if ea is not None and ro != "value":        # the clause is optional: the statement without it is sent (base), the arm when known
            cond, arm = ea
            opts = [("", f"without {arm[:40]} ({cond[:30]} false)")]
            av = as_literal(arm)
            if av is not None and "${" not in av and "{" not in av and whole(av):
                opts.append((" " + av + " ", f"with {av.strip()[:40]}"))
            choices.append(("opt", opts))
            continue
        if ro in ("qvalue", "instring"):
            choices.append(("bindq", [(BIND, "value")]))
            continue
        if ro != "table" and VALUE_CALL.match(es):       # `SqlString.escape(tz)`, `sql.string(x)`: a quoted literal
            choices.append(("bind", [(BIND, "value")]))
            continue
        cands = None
        mfield = re.fullmatch(r"(?:&)?((?:self\.)?\w+(?:\[[^\]]*\])?)\.(\w+)", es)
        mname = re.fullmatch(r"(?:&)?(?:self\.)?(\w+)(?:\.as_str\(\)|\.to_string\(\)|\.clone\(\))?", es)
        mcall = re.fullmatch(r"(?:&)?(?:self\.|Self::|\w+::)?(\w+)\((.*)\)", es, re.S)
        # a field's text found in the code stands for the part only where SQL text is expected: where a value stands,
        # text that is not a number would be written bare (`id = acct-1`), so the value is bound instead
        if mfield and joint.get(mfield.group(1)) and not (ro == "value" and not all(
                re.fullmatch(r"[\d.]+", str(g.get(mfield.group(2), ""))) for g in joint[mfield.group(1)])):
            choices.append(("joint", (mfield.group(1), mfield.group(2))))
            continue
        if mname:
            n = mname.group(1)
            c = consts(text, n) or consts(pkg, n)
            if not c and re.fullmatch(r"[A-Z][A-Z0-9_]+", n):
                c = src.repo_consts(n, lang)
            if len(c) == 1:
                cands = [(next(iter(c)), "constant")]
            else:
                la = local_arms(win, n, lang)
                if la:
                    cands = [(v, "arm") for v in la]
            if cands is None and mfield:
                vals: list[str] = []
                for m in re.finditer(r"\b" + re.escape(mfield.group(2)) + r"\s*:\s*" + STRLIT, pkg):
                    v = lit_value(m)
                    if v not in vals:
                        vals.append(v)
                if vals:
                    cands = [(v, "struct field") for v in vals]
        elif mcall:
            fr = fn_returns(text, mcall.group(1), lang) or fn_returns(pkg, mcall.group(1), lang)
            if fr:
                cands = [(v, "helper returns") for v in fr]
        if cands:      # a fragment of a clause (`tenant_id =`, `(`, `OR`) is not a value of the part
            cands = [c for c in cands if whole(c[0])] or None
        if cands and ro == "value" and not all(re.fullmatch(r"[\d.]+", c[0]) for c in cands):
            cands = None
        if cands:
            choices.append(("cand", cands[:maxc]))
            continue
        if ro == "value":
            choices.append(("bind", [(BIND, "value")]))
            continue
        if ro == "bool":
            choices.append(("omit", [("TRUE", "predicate left out")]))
            approx.append("predicate left out: " + es[:60])
            continue
        if ro == "tail":
            choices.append(("omit", [("", "tail left out")]))
            approx.append("tail left out: " + es[:60])
            continue
        if ro == "order":
            choices.append(("omit", [("1", "order left out")]))
            approx.append("order left out: " + es[:60])
            continue
        fails.append(f"{ROLE_OF[ro]} from {'a call' if mcall else 'a field' if mfield else 'a name' if mname else 'an expression'}: {es[:60]}")
        choices.append(("fail", [("NULL", "")]))
    if fails:
        return [], fails + cut

    def render(pick: dict, jpick: dict) -> tuple[str, list[str]]:
        out: list[str] = []
        last = 0
        cond: list[str] = []
        for i, ((a, b, e), (k, opts)) in enumerate(zip(holes, choices)):
            out.append(sql[last:a])
            last = b
            if k == "joint":
                base, f = opts
                v = joint[base][jpick.get(base, 0)][f]
                out.append(v)
                if len(joint[base]) > 1:
                    cond.append(f"{base}.{f} = {v}")
                continue
            t, note = opts[pick.get(i, 0)]
            if t == BIND:
                if k == "bindq" and out[-1].endswith("'") and sql[b:b + 1] == "'":
                    out[-1] = out[-1][:-1]
                    last = b + 1
                    t = "?"
                elif k == "bindq":
                    t = "x"
                else:
                    t = "?"
            out.append(t)
            if k in ("cand", "opt") and len(opts) > 1:
                cond.append(f"{e.strip()[:40]} = {t.strip()[:40]}" if k == "cand" else note)
        out.append(sql[last:])
        return "".join(out), list(dict.fromkeys(cond))

    rendered = [render({}, {})]
    for i, (k, opts) in enumerate(choices):
        if k in ("cand", "opt"):
            for j in range(1, len(opts)):
                rendered.append(render({i: j}, {}))
    for bname, groups in joint.items():
        for j in range(1, len(groups)):
            rendered.append(render({}, {bname: j}))
    basis = "part_left_out" if approx else "filled"
    out: list[dict] = []
    seen: set[str] = set()
    for text_, cond in rendered[: int(cfg["max_variants"])]:
        v = model.variant(text_, basis, condition=", ".join(cond) or "base choice", source="holes", notes=approx)
        if v["id"] in seen:
            continue
        seen.add(v["id"])
        out.append(v)
    return out, cut
