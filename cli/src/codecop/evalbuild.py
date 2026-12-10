"""Builder evaluation: the statement a run-time-built call site sends, taken by running the code that builds it.

For a TypeScript / JavaScript call site of a query library whose text discover could only partly read (`«columns of row»`,
`«...input»`, filters added under conditions), the function around the call is lifted (lift_node: its declaration and what
it uses from the repository, nothing installed) and run in the exec container with no network, under stand-ins
(evalbuild_prelude.mjs) for the library: Drizzle's builder rebuilds the SQL it would send (as `.toSQL()` would), a Prisma
client records the call and its arguments (Prisma has no SQL without its engine: the recorded call, its keys now concrete,
is translated by discover's own Prisma rules against the repository's schema), zod schemas are read as data. The
function's inputs are samples built from its parameter types (a Drizzle row type, a zod schema, an interface or class,
primitives), in two modes: every optional field set (`full`) and only the required ones (`min`); the reads it awaits give
a sample row or nothing. Every statement keeps its evidence: the modes, the function and the call site it stands for.

Results: `families_evaluated.json` (basis "evaluated": the families' variants, baselined like any statement) and
`evaluated` on each call site of inventory.json (writes.plan benchmarks a write from it).

Settings under `[families]`: `evaluate_builders` (default true: it runs in the exec container, which a scan with a
sandbox has), `evaluate_builders_settings` (DEFAULTS). Python (SQLAlchemy `stmt.compile`) and Go builders are not run
here: the stock images hold no SQLAlchemy and a Go builder needs its module's packages (see the trail learning).
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .discover.base import read_text

PRELUDE = Path(__file__).with_name("evalbuild_prelude.mjs")
DEFAULTS = {
    "max_units": 200,           # lifted functions run per scan
    "parallel": 4,
    "max_lines": 2000,          # of one lifted unit (a service class with what it uses)
}
LIBS = {"drizzle": "drizzle", "prisma": "prisma"}
STAND_PACKAGES = {"drizzle": re.compile(r"^drizzle-orm(/|$)"), "zod": re.compile(r"^zod(/|$)")}
MODES = [{"args": "full", "rows": "some"}, {"args": "min", "rows": "some"}, {"args": "full", "rows": "none"}, {"args": "min", "rows": "none"}]
# a second run for a function whose sites MODES left without a statement: every id the code reads from a sample (a row's
# `id`, `ownerId`, `user_id`, the caller's `req.user.id`) is one value, so a check that the caller owns the row passes
# (MODES keep ids apart, so a "not yourself" check passes there)
SAME_IDS = [{"args": "full", "rows": "some", "ids": "same"}, {"args": "min", "rows": "some", "ids": "same"}]
CLIENT_TYPE = re.compile(r"\b(?:Db|DB|Database|Tx|Trx|Transaction\w*|Prisma\w*|\w*Client|Knex|Kysely\w*|Drizzle\w*|PgDatabase\w*|"
                         r"NodePgDatabase|PostgresJsDatabase|\w*Repository|\w*Service|\w*Store)\b")
CLIENT_NAME = re.compile(r"^(?:db|tx|trx|prisma|client|conn|database|executor|qb)$", re.I)
STMT = re.compile(r"^\s*(select|insert|update|delete|with)\b", re.I)


def settings_of(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (cfg or {}).items():
        if k in out and isinstance(v, type(out[k])) and not isinstance(v, bool):
            out[k] = v
    return out


def _lib(site: dict) -> str:
    return LIBS.get(str((site.get("orm") or {}).get("library") or ""), "")


def wanted(site: dict) -> bool:
    """A non-test TS/JS site of a library with stand-ins whose statement is not whole (or whose write text is not runnable)."""
    if site.get("is_test") or site.get("role") in ("test",) or not _lib(site) or not site.get("symbol"):
        return False
    if site.get("language") not in ("typescript", "javascript") or site.get("statement") not in ("select", "insert", "update", "delete"):
        return False
    sql = site.get("sql") or ""
    if "«" not in sql:
        return False
    from .writes import write_text
    return write_text(site, site.get("engine") or "postgres")[0] is None


# ---- the function's parameters and sample inputs -----------------------------------------------------------------------

class Types:
    """Type declarations (alias, interface, class, enum) and imports of the repository's files, read by the syntax tree."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.files: dict[str, tuple[dict, dict, bytes] | None] = {}
        from .lift_node import Lifter
        self._lf = Lifter(self.root)

    def file(self, rel: str):
        if rel not in self.files:
            self.files[rel] = None
            src = read_text(self.root / rel)
            if src is not None:
                from .kinds.regex.extract import parser
                tree = parser("tsx" if rel.endswith((".tsx", ".jsx")) else "ts").parse(src.encode())
                decls, imports = {}, {}
                for st in tree.root_node.named_children:
                    node = st.child_by_field_name("declaration") if st.type == "export_statement" else st
                    if st.type == "import_statement":
                        spec = _t(st.child_by_field_name("source")).strip("'\"`")
                        for c in _walk(st):
                            if c.type == "import_specifier":
                                nm, al = c.child_by_field_name("name"), c.child_by_field_name("alias")
                                imports[_t(al or nm)] = (spec, _t(nm))
                            elif c.type == "import_clause":
                                for x in c.named_children:
                                    if x.type == "identifier":
                                        imports[_t(x)] = (spec, "default")
                        continue
                    if node is None:
                        continue
                    if node.type in ("type_alias_declaration", "interface_declaration", "class_declaration", "abstract_class_declaration",
                                     "enum_declaration", "lexical_declaration", "function_declaration"):
                        nm = node.child_by_field_name("name")
                        if nm is not None:
                            decls.setdefault(_t(nm), node)
                        for d in node.named_children if node.type == "lexical_declaration" else []:
                            if d.type == "variable_declarator" and d.child_by_field_name("name") is not None:
                                decls.setdefault(_t(d.child_by_field_name("name")), d)
                self.files[rel] = (decls, imports, src.encode())
        return self.files[rel]

    def find(self, rel: str, name: str, depth: int = 0):
        """(file, node) of the declaration `name` has in `rel` (followed through imports), or None."""
        got = self.file(rel)
        if got is None or depth > 4:
            return None
        decls, imports, _ = got
        if name in decls:
            return rel, decls[name]
        if name in imports:
            spec, exported = imports[name]
            target = self._lf.repo_file(spec, rel)
            if target:
                return self.find(target, name if exported == "default" else exported, depth + 1)
        return None

    def where(self, rel: str, name: str) -> str | None:
        """The repository file a value name of `rel` is declared in (itself or through an import)."""
        got = self.find(rel, name)
        return got[0] if got else None


def _t(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def sample_expr(types: Types, rel: str, type_text: str, name: str, more: list, depth: int = 0) -> str:
    """JS code for a sample of a value of TypeScript type `type_text` (as written in `rel`): `__cc_m` picks the mode at run
    time (`full`: every optional field set; `min`: only the required ones). Names a sample needs at run time (a Drizzle
    table, a zod schema) are added to `more` to be lifted."""
    t = re.sub(r"\s+", " ", (type_text or "").strip()).lstrip(":").strip()
    if depth > 9:
        return "__cc.sample()"
    if not t or t in ("any", "unknown"):
        return "1" if re.search(r"(?:^|_)id$|Id$", name or "") else "__cc.sample()"
    m = re.fullmatch(r"(?:Readonly|Required|Partial|NonNullable|Awaited)<(.*)>", t)
    if m:
        return sample_expr(types, rel, m.group(1), name, more, depth + 1)
    m = re.fullmatch(r"(?:typeof\s+([\w$]+)\.\$infer(?:Insert|Select)|(?:InferInsertModel|InferSelectModel|InferModel)<\s*typeof\s+([\w$]+)\s*(?:,[^>]*)?>)", t)
    if m:
        tbl = m.group(1) or m.group(2)
        more.append((rel, tbl))
        return f"__cc.row({tbl}, __cc_m)"
    m = re.fullmatch(r"z\.(?:infer|input|output)<\s*typeof\s+([\w$]+)\s*>", t)
    if m:
        more.append((rel, m.group(1)))
        return f"__cc.zsample({m.group(1)}, __cc_m)"
    if "|" in t and len(_split_top(t, "|")) > 1:
        parts = [p.strip() for p in _split_top(t, "|") if p.strip() not in ("null", "undefined", "")]
        return sample_expr(types, rel, parts[0], name, more, depth + 1) if parts else "null"
    if t.endswith("[]"):
        return f"[{sample_expr(types, rel, t[:-2], name, more, depth + 1)}]"
    m = re.fullmatch(r"(?:Array|ReadonlyArray)<(.*)>", t)
    if m:
        return f"[{sample_expr(types, rel, m.group(1), name, more, depth + 1)}]"
    if re.fullmatch(r"'[^']*'|\"[^\"]*\"|-?\d+(?:\.\d+)?|true|false", t):
        return t
    if t == "string":
        return "1" if re.search(r"(?:^|_)id$|Id$", name or "") and False else "'x'"
    if t in ("number", "bigint"):
        return "1"
    if t == "boolean":
        return "true"
    if t == "Date":
        return "new Date(Date.UTC(2026, 0, 1))"
    if t.startswith("{"):
        return _object_expr(types, rel, _members_of_literal(t), more, depth)
    m = re.fullmatch(r"(Pick|Omit)<(.*)>", t)
    if m:
        args = _split_top(m.group(2), ",")
        keys = re.findall(r"['\"](\w+)['\"]", ",".join(args[1:]))
        base = sample_expr(types, rel, args[0], name, more, depth + 1)
        return f"__cc.pick({base}, {json.dumps(keys)}, {'true' if m.group(1) == 'Pick' else 'false'})"
    if "&" in t:
        parts = [p.strip() for p in _split_top(t, "&") if p.strip()]
        if len(parts) > 1:
            return "{" + ", ".join(f"...{sample_expr(types, rel, p, name, more, depth + 1)}" for p in parts) + "}"
    m = re.fullmatch(r"([\w$.]+)(?:<.*>)?", t)
    if m:
        got = types.find(rel, m.group(1).split(".")[-1])
        if got is not None:
            f2, node = got
            if node.type == "type_alias_declaration":
                return sample_expr(types, f2, _t(node.child_by_field_name("value")), name, more, depth + 1)
            if node.type == "enum_declaration":
                body = node.child_by_field_name("body")
                first = next((c for c in (body.named_children if body is not None else []) if c.type in ("enum_assignment", "property_identifier")), None)
                return f"{_t(node.child_by_field_name('name'))}.{_t(first.child_by_field_name('name') if first is not None and first.type == 'enum_assignment' else first)}" \
                    if first is not None else "'x'"
            base = _named_members(types, rel, m.group(1), more, depth)
            if base is not None:
                return _object_expr(types, base[0], base[1], more, depth)
    return "__cc.sample()"


def _split_top(t: str, sep: str) -> list[str]:
    out, cur, d = [], "", 0
    for ch in t:
        if ch in "<({[":
            d += 1
        elif ch in ">)}]":
            d -= 1
        if ch == sep and d == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def _members_of_literal(t: str) -> list[tuple[str, bool, str]]:
    inner = t.strip()[1:-1]
    out = []
    for part in _split_top(inner.replace(";", ","), ","):
        m = re.match(r"\s*(?:readonly\s+)?['\"]?([\w$]+)['\"]?\s*(\?)?\s*:\s*(.+)$", part, re.S)
        if m:
            out.append((m.group(1), bool(m.group(2)), m.group(3).strip()))
    return out


def _named_members(types: Types, rel: str, name: str, more: list, depth: int):
    got = types.find(rel, name.split(".")[-1])
    if got is None:
        return None
    f2, node = got
    if node.type == "type_alias_declaration":
        v = _t(node.child_by_field_name("value")).strip()
        return (f2, _members_of_literal(v)) if v.startswith("{") else None
    if node.type not in ("interface_declaration", "class_declaration", "abstract_class_declaration"):
        return None
    out = []
    body = node.child_by_field_name("body")
    for c in body.named_children if body is not None else []:
        if c.type in ("property_signature", "public_field_definition"):
            text = _t(c)
            if re.match(r"\s*(?:@\w+[^\n]*\n\s*)*(?:private|protected|static)\b", text):
                continue
            nm = c.child_by_field_name("name")
            ty = c.child_by_field_name("type")
            out.append((_t(nm), "?" in _t(c).split(":")[0], _t(ty).lstrip(":").strip() if ty is not None else ""))
    for h in _walk(node):
        if h.type in ("extends_clause", "extends_type_clause"):
            for x in h.named_children:
                if x.type in ("identifier", "type_identifier"):
                    base = _named_members(types, f2, _t(x), more, depth + 1)
                    if base:
                        out = base[1] + out
            break
    return f2, out


def _object_expr(types: Types, rel: str, members, more: list, depth: int) -> str:
    must, maybe = [], []
    for name, optional, ty in members:
        v = sample_expr(types, rel, ty, name, more, depth + 1)
        (maybe if optional else must).append(f"{json.dumps(name)}: {v}")
    opt = f", ...(__cc_m === 'min' ? {{}} : {{{', '.join(maybe)}}})" if maybe else ""
    return "{" + ", ".join(must) + opt + "}"


def unit_of(types: Types, rel: str, symbol: str):
    """(top name, member name or '', kind 'class'|'function', the member's parameters [(name, type)]) or None."""
    parts = [p for p in re.split(r"[.:#]+", symbol or "") if p]
    if not parts:
        return None
    top, member = parts[0], parts[1] if len(parts) > 1 else ""
    got = types.find(rel, top)
    if got is None or got[0] != rel:
        return None
    node = got[1]
    kind = "class" if node.type in ("class_declaration", "abstract_class_declaration") else "function"
    fn = None
    if not member:
        fn = node.child_by_field_name("value") if node.type == "variable_declarator" else node
    else:
        for c in _walk(node):
            if c.type == "method_definition" and _t(c.child_by_field_name("name")) == member:
                fn = c
                break
            if c.type == "pair" and _t(c.child_by_field_name("key")).strip("'\"") == member:
                v = c.child_by_field_name("value")
                if v is not None and v.type in ("arrow_function", "function_expression", "function"):
                    fn = v
                    break
    if fn is None:
        return None
    params = fn.child_by_field_name("parameters")
    if params is None and fn.child_by_field_name("parameter") is not None:
        p = fn.child_by_field_name("parameter")
        return top, member, kind, [(_t(p), "")]
    out = []
    for p in params.named_children if params is not None else []:
        if p.type not in ("required_parameter", "optional_parameter", "identifier"):
            continue
        pat = p.child_by_field_name("pattern") if p.type != "identifier" else p
        ty = p.child_by_field_name("type") if p.type != "identifier" else None
        out.append((_t(pat), _t(ty).lstrip(":").strip() if ty is not None else ""))
    return top, member, kind, out


def driver(types: Types, rel: str, unit, lib: str, more: list) -> str:
    top, member, kind, params = unit
    args = []
    for name, ty in params:
        if CLIENT_NAME.match(name.strip()) or (ty and CLIENT_TYPE.search(ty) and not re.search(r"\b(?:Input|Dto|DTO|Params|Query)\b", ty)):
            args.append("__cc.client()")
        elif name.startswith("{"):
            args.append("__cc.sample()")
        else:
            args.append(sample_expr(types, rel, ty, name, more))
    deps = f"...Array({top}.length).fill(0).map(() => __cc.client())"
    if kind == "class":
        call = f"new {top}({deps}).{member}" if member else None
    else:
        call = f"{top}({deps}).{member}" if member else top
    if call is None:
        return ""
    return (f"export async function codecop_build(mode) {{\n  __cc.setMode(mode, {json.dumps(lib)});\n  const __cc_m = mode.args;\n"
            f"  return await {call}({', '.join(args)});\n}}\n")


def _package_names(root: Path, files, packages: set[str]) -> dict[str, tuple[str, str]]:
    """local name -> (package, exported name) for every name the lifted files import from a third-party package."""
    from .lift_node import _Module, package_of
    out = {}
    for rel in files:
        try:
            m = _Module(root, rel)
        except Exception:   # noqa: BLE001
            continue
        for local, (spec, exported, _text) in m.imports.items():
            if package_of(spec) in packages:
                out.setdefault(local, (package_of(spec) if not spec.startswith("drizzle-orm") else "drizzle-orm", exported))
    return out


def _missing_imports(root: Path, rel: str, names: list[str], more: list, cfg: dict) -> list[str]:
    """Names imported through a relative path no file of the repository answers: a generated client (`../generated/prisma`)
    that is built at install time. They are stood in for like a package's names."""
    from .lift import Cannot
    from .lift_node import Lifter
    out: list[str] = []
    for _ in range(4):
        lf = Lifter(Path(root), max_lines=cfg["max_lines"], stand_ins=out)
        try:
            for n in names:
                lf.need(rel, n, 0)
            for f, n in more:
                lf.need(f, n, 0)
            return out
        except Cannot as c:
            if c.code != "unresolved" or not c.why.startswith("."):
                return out
            got = [local for m in lf.mods.values() for local, (spec, _e, _t) in m.imports.items() if spec == c.why and local not in out]
            if not got:
                return out
            out += got
        except (RecursionError, OSError, ValueError):
            return out
    return out


def stand_in_lines(names: dict[str, tuple[str, str]], lib: str = "") -> list[str]:
    out = []
    for local, (pkg, exported) in sorted(names.items()):
        if lib == "prisma" and (pkg.startswith("@prisma/") or pkg == "(generated)") and re.search(r"Client$", exported or local):
            # the library's own client class: a module-level `new PrismaClient()` (the usual singleton) is the recording
            # client, not an inert stand-in that swallows every call
            out.append(f"const {local} = __cc.client();")
        elif pkg.startswith("drizzle-orm") and exported not in ("default", "*"):
            out.append(f"const {local} = __cc.drizzle[{json.dumps(exported)}] || __cc.any({json.dumps(exported)});")
        elif STAND_PACKAGES["zod"].match(pkg) and exported in ("z", "default", "*"):
            out.append(f"const {local} = __cc.z;")
        else:
            out.append(f"const {local} = __cc.any({json.dumps(local)});")
    return out


def build_unit(root: Path, types: Types, rel: str, symbol: str, lib: str, cfg: dict) -> dict:
    """{snippet, typescript, unit, lines} or {cannot, why}."""
    from .lift_node import lift
    unit = unit_of(types, rel, symbol)
    if unit is None:
        return {"cannot": "no_function", "why": symbol}
    more: list = []
    drv = driver(types, rel, unit, lib, more)
    if not drv:
        return {"cannot": "no_function", "why": symbol}
    more = list(dict.fromkeys((f, n) for f, n in more if types.find(f, n) is not None))
    missing = _missing_imports(root, rel, [unit[0]], more, cfg)
    first = lift(root, rel, [unit[0]], max_lines=cfg["max_lines"], more=more, stand_ins=missing, io_in_functions=True)
    if "cannot" in first:
        return first
    pkgs = set(first["imports"])
    got = lift(root, rel, [unit[0]], max_lines=cfg["max_lines"], more=more, stand_ins=missing, stubbed=pkgs, io_in_functions=True) if pkgs else first
    if "cannot" in got:
        return got
    names = _package_names(root, got["spans"], pkgs)
    names.update({n: ("(generated)", n) for n in missing})
    defined = set(re.findall(r"^(?:export\s+)?(?:const|let|var|function|class|async function)\s+([\w$]+)", got["code"], re.M))
    lines = stand_in_lines({k: v for k, v in names.items() if k not in defined}, lib)
    code = re.sub(r"^export \{[^}]*\};\s*$", "", got["code"], flags=re.M)
    seen: set[str] = set()
    code = "\n".join(x for x in code.split("\n") if not (re.fullmatch(r"const [\w$]+ = [\w$]+;", x) and (x in seen or seen.add(x))))
    snippet = "\n".join([PRELUDE.read_text(), *lines, "", code, drv])
    return {"snippet": snippet, "typescript": got["typescript"], "unit": unit, "lines": len(snippet.splitlines()), "spans": got["spans"]}


# ---- what came back -------------------------------------------------------------------------------------------------------

def _kind(sql: str) -> str:
    m = STMT.match(sql or "")
    return m.group(1).lower() if m else ""


def _tables(sql: str) -> set[str]:
    """The target of a write; every table after FROM / JOIN of a read."""
    m = re.search(r"(?i)^\s*(?:insert\s+into|update|delete\s+from)\s+\"?([\w.]+)\"?", sql)
    if m:
        return {m.group(1).split(".")[-1].lower()}
    return {x.split(".")[-1].lower() for x in re.findall(r"(?i)\b(?:from|join)\s+\"?([\w.]+)\"?", sql)}


def numbered(sql: str) -> str:
    """«vN» value slots (a translated Prisma call) as $n, in order; the rest unchanged."""
    n = 0

    def one(_m):
        nonlocal n
        n += 1
        return f"${n}"
    return re.sub(r"«(?:v\d+|generated)»", one, sql)


def translate_prisma(root: Path, calls: list[str]) -> dict[str, str]:
    """`prisma:model.op(args)` -> the SQL discover's Prisma rules give it with the repository's schema ('' when none)."""
    if not calls:
        return {}
    from .discover import discover, list_files
    out: dict[str, str] = {}
    tmp = Path(tempfile.mkdtemp(prefix="codecop-evalbuild-"))
    try:
        for f in list_files(root):
            if f.endswith(".prisma"):
                (tmp / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / f, tmp / f)
        body = []
        for i, c in enumerate(calls):
            body.append(f"export async function cc{i}(tx: any) {{\n  return tx.{c[len('prisma:'):]};\n}}\n")
        (tmp / "src").mkdir(exist_ok=True)
        (tmp / "src" / "codecop_calls.ts").write_text("".join(body))
        inv = discover(tmp)
        by_line = {}
        for s in inv.get("call_sites") or []:
            if s.get("file") == "src/codecop_calls.ts" and s.get("sql"):
                by_line.setdefault(int(s.get("line") or 0), s["sql"])
        for i, c in enumerate(calls):
            sql = by_line.get(3 * i + 2, "")
            out[c] = numbered(sql) if sql and "«" not in numbered(sql) else ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def _similar(a: str, b: str) -> float:
    ta = set(re.findall(r"[a-z_]{3,}", re.sub(r"«[^»]*»", " ", a.lower())))
    tb = set(re.findall(r"[a-z_]{3,}", b.lower()))
    return len(ta & tb) / max(1, len(ta | tb))


def evaluate(out_dir: Path, root: Path, inventory: dict, settings: dict | None = None, log=lambda m: None) -> dict:
    """Run every wanted site's function once per mode; record what each site got. Returns the summary."""
    from .exec import Exec
    from .families.build import EVALUATED, load
    cfg = settings_of(settings)
    root, out_dir = Path(root), Path(out_dir)
    sites = [s for s in inventory.get("call_sites") or [] if wanted(s)]
    units: dict[tuple[str, str], list[dict]] = {}
    for s in sites:
        units.setdefault((s["file"], s["symbol"]), []).append(s)
    types = Types(root)
    ex = Exec.of(root, out_dir)
    summary = {"sites": len(sites), "units": len(units), "ran": 0, "cannot": {}, "sites_with_statement": 0, "statements": 0}

    def made(key):
        try:
            return build_unit(root, types, key[0], key[1], _lib(units[key][0]), cfg)
        except Exception as e:     # noqa: BLE001 - one odd function is counted, never fatal
            return {"cannot": "internal", "why": f"{type(e).__name__}: {e}"}

    def run(item, modes=MODES):
        key, u = item
        if "cannot" in u:
            return key, u, None
        res = ex.run(op="builder_sql", plan={"func": "codecop_build", "inputs": modes, "typescript": u["typescript"]},
                     snippet=u["snippet"], imports=[], proof_level="snippet", purpose="evalbuild", ref=f"{key[0]}#{key[1]}", lang="node")
        return key, u, res

    def statements(res, modes) -> list[tuple[str, dict]]:
        stmts = []
        for c in ((res.get("result") or {}).get("data") or {}).get("calls") or []:
            mode = modes[int(c.get("i") or 0)] if int(c.get("i") or 0) < len(modes) else {}
            for st in c.get("stmts") or []:
                if (st.get("sql") or "").startswith("~"):
                    summary["unknown_fields"] = summary.get("unknown_fields", 0) + 1
                    continue
                stmts.append((st.get("sql") or "", mode))
        return stmts

    def texts_of(stmts, translated) -> dict[str, list[dict]]:
        texts: dict[str, list[dict]] = {}
        for sql, mode in stmts:
            sql = translated.get(sql, "") if sql.startswith("prisma:") else sql
            if sql and _kind(sql):
                texts.setdefault(sql.strip(), []).append(mode)
        return texts

    def mine_of(s, texts, key):
        kind, table = s.get("statement"), str((s.get("orm") or {}).get("model_or_table") or (s.get("tables") or [""])[0]).lower()
        mine = [(t, ms) for t, ms in texts.items() if _kind(t) == kind and table.split(".")[-1].strip('"') in _tables(t)]
        peers = [p for p in units[key] if p.get("statement") == kind and p is not s and
                 str((p.get("orm") or {}).get("model_or_table") or "").lower() == table]
        if peers and mine:
            # two sites of one function send to the same table: each takes the statements closest to its own text
            mine = [(t, ms) for t, ms in mine if _similar(s.get("sql") or "", t) >= max(_similar(p.get("sql") or "", t) for p in peers)]
        return kind, table, mine

    def translate(stmts, translated) -> None:
        calls = [sql for sql, _ in stmts if sql.startswith("prisma:") and sql not in translated]
        if calls:
            translated.update(translate_prisma(root, list(dict.fromkeys(calls))))

    built = [(key, made(key)) for key in list(units)[: cfg["max_units"]]]     # the syntax-tree parser is not shared across threads
    with ThreadPoolExecutor(max_workers=max(1, cfg["parallel"])) as pool:
        results = list(pool.map(run, built))
    got: dict[tuple, list[tuple[str, dict]]] = {}
    for key, u, res in results:
        if res is None:
            summary["cannot"][u["cannot"]] = summary["cannot"].get(u["cannot"], 0) + 1
            summary.setdefault("examples", []).append(f"{key[0]}#{key[1]}: {u['cannot']} {u.get('why', '')}"[:160])
            continue
        if not res.get("ok"):
            code = f"{res.get('reason')}:{res.get('code')}"
            summary["cannot"][code] = summary["cannot"].get(code, 0) + 1
            summary.setdefault("examples", []).append(f"{key[0]}#{key[1]}: {code} {res.get('exc') or ''}"[:160])
            continue
        summary["ran"] += 1
        got[key] = statements(res, MODES)
    translated: dict[str, str] = {}
    translate([x for v in got.values() for x in v], translated)
    # a function with a site still without its statement: run again with one id for every sample id (SAME_IDS), its own
    # run, so code that loops until it finds another id cannot cost the first run's statements
    again = [(key, u) for key, u in built if key in got
             and any(not mine_of(s, texts_of(got[key], translated), key)[2] for s in units[key])]
    if again:
        with ThreadPoolExecutor(max_workers=max(1, cfg["parallel"])) as pool:
            for key, u, res in pool.map(lambda it: run(it, SAME_IDS), again):
                if res is not None and res.get("ok"):
                    got[key] += statements(res, SAME_IDS)
                    summary["same_ids_ran"] = summary.get("same_ids_ran", 0) + 1
        translate([x for key, _ in again for x in got[key]], translated)
    doc = load(out_dir / EVALUATED, {}) or {}
    rows = {r["site_id"]: r for r in doc.get("sites") or []}
    for key, stmts in got.items():
        texts = texts_of(stmts, translated)
        for s in units[key]:
            kind, table, mine = mine_of(s, texts, key)
            if not mine:
                summary.setdefault("no_match", []).append(f"{s['file']}:{s.get('line')} {kind} {table}: got " +
                                                          "; ".join(t[:90] for t in texts) if texts else f"{s['file']}:{s.get('line')}: nothing recorded")
                continue
            ev = [{"sql": t, "basis": "evaluated", "condition": "inputs " + " / ".join(sorted({f"{m.get('args')} args, {m.get('rows')} rows"
                                                                                               + (", one id" if m.get("ids") == "same" else "") for m in ms})),
                   "source": "evalbuild", "inputs": ms[:4], "citation": f"{s['file']}:{s.get('line')}", "function": f"{key[0]}#{key[1]}"}
                  for t, ms in sorted(mine, key=lambda x: (-len(x[1]), -len(x[0])))]
            s["evaluated"] = ev[:8]
            row = rows.setdefault(s["id"], {"site_id": s["id"], "variants": [], "unbuilt": []})
            have = {v["sql"] for v in row["variants"]}
            row["variants"] += [{k: v[k] for k in ("sql", "basis", "condition", "source")} for v in ev[:8] if v["sql"] not in have]
            summary["sites_with_statement"] += 1
            summary["statements"] += len(ev)
    doc["sites"] = list(rows.values())
    doc["evalbuild"] = summary
    (out_dir / EVALUATED).write_text(json.dumps(doc, indent=1))
    log(f"builder evaluation: {summary['sites']} sites in {summary['units']} functions, {summary['ran']} ran, "
        f"{summary['sites_with_statement']} sites got a statement; not run: {summary['cannot']}")
    return summary
