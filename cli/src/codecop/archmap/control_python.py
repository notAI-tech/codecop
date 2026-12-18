"""Extract Python environment reads without importing or evaluating repository code."""
import ast
import re


_READS = {"os.getenv", "os.environ.get"}
_WRAPPERS = {"env_flag", "_env_flag", "env_bool", "_env_bool", "bool_env", "_bool_env",
             "env_int", "_env_int", "int_env", "_int_env"}


def _name(node, imports):
    if isinstance(node, ast.Name):
        return imports.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return _name(node.value, imports) + "." + node.attr
    return ""


def _arg(call, position, name):
    if len(call.args) > position:
        return call.args[position]
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _number(node):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        if abs(node.value) < 10**9:
            return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _number(node.operand)
        return -value if value is not None else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        a, b = _number(node.left), _number(node.right)
        if a is not None and b is not None and abs(a * b) < 10**9:
            return a * b
    return None


def _default(key, node, opaque):
    if node is None or isinstance(node, ast.Constant) and node.value is None:
        return "unknown"
    if re.search(r"SECRET|TOKEN|PASS|CREDENTIAL|PRIVATE|KEY|PIN|AUTH|SALT|CERT|COOKIE", key, re.I):
        if isinstance(node, ast.Constant):
            return opaque(repr(node.value))
        return "custom"
    number = _number(node)
    if number is not None:
        return str(number)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, str, float)):
            value = str(node.value).lower()
            if value in ("true", "false", "on", "off"):
                return "on" if value in ("true", "on") else "off"
            if re.fullmatch(r"-?(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?", value):
                return value
        return opaque(repr(node.value))
    return "unknown"


def _helpers(tree, imports):
    """Recognize helpers forwarding (suffix, default) to getenv(prefix + suffix, default)."""
    helpers = {}
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or len(fn.args.args) != 2:
            continue
        key, default = (arg.arg for arg in fn.args.args)
        reads = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and _name(n.func, imports) in _READS]
        if len(reads) != 1:
            continue
        call = reads[0]
        expr = _arg(call, 0, "key")
        if (_name(_arg(call, 1, "default"), {}) == default and isinstance(expr, ast.BinOp)
                and isinstance(expr.op, ast.Add) and isinstance(expr.left, ast.Constant)
                and isinstance(expr.left.value, str) and _name(expr.right, {}) == key):
            helpers[fn.name] = expr.left.value
    return helpers


def extract(path: str, text: str, *, opaque=lambda value: "custom", strict=False) -> list[tuple[str, str, str, int]]:
    """Return literal controls and their declaration lines, ignoring environment writes."""
    try:
        tree = ast.parse(text, filename=path)
        return _extract(tree, opaque)
    except (SyntaxError, ValueError, RecursionError):
        if strict:
            raise ValueError("Could not parse Python controls") from None
        return []


def _extract(tree, opaque):
    imports, constants = {}, {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "os":
                    imports[alias.asname or alias.name] = "os"
        elif isinstance(stmt, ast.ImportFrom) and stmt.module == "os":
            for alias in stmt.names:
                imports[alias.asname or alias.name] = "os." + alias.name
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name) and target.id.isupper():
                constants[target.id] = stmt.value
    helpers = _helpers(tree, imports)
    result = []

    def add(expr, default, line, prefix="", required=False):
        key = constants.get(_name(expr, {}), expr)
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            return
        name = prefix + key.value
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
            value = "required" if required else _default(name, constants.get(_name(default, {}), default), opaque)
            result.append(("env", name, value, line))

    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            if _name(node.value, imports) == "os.environ":
                add(node.slice, None, node.lineno, required=True)
        if not isinstance(node, ast.Call):
            continue
        name = _name(node.func, imports)
        if name in _READS or name in _WRAPPERS or name in helpers:
            add(_arg(node, 0, "key"), _arg(node, 1, "default"), node.lineno, helpers.get(name, ""))
        elif (name == "_bool" and node.args
              and any(_name(e, imports) == "os.environ" for e in ast.walk(node.args[0]))):
            add(_arg(node, 1, "key"), _arg(node, 2, "default"), node.lineno)
    # A switch registry is only evidence when its lookup feeds an env reader.
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        lookups = {}
        for stmt in fn.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                lookups.pop(_name(stmt.targets[0], {}), None)
                call = stmt.value
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "get" and isinstance(stmt.targets[0], ast.Name)):
                    lookup = constants.get(_name(call.func.value, {}))
                    if isinstance(lookup, ast.Dict):
                        lookups[stmt.targets[0].id] = lookup
            elif isinstance(stmt, ast.Return) and lookups:
                for call in ast.walk(stmt):
                    if isinstance(call, ast.Call) and _name(call.func, imports) in _WRAPPERS:
                        lookup = lookups.get(_name(_arg(call, 0, "key"), {}))
                        if lookup:
                            for entry in lookup.values:
                                add(entry, _arg(call, 1, "default"), entry.lineno)
    return sorted(result, key=lambda row: row[-1])
