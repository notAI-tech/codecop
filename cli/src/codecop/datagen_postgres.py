"""Turn a data profile into Postgres INSERT statements.

Same profile format as datagen.py (kinds, null_fraction, pinned, fixtures), a
different dialect. Generation is set-based: one

    INSERT INTO t (cols) SELECT ... FROM generate_series(a, b) AS number ON CONFLICT DO NOTHING

per batch. The row index is called `number`, as in ClickHouse, so an `expr`
column and a fixture mean the same thing on both engines.

Values are a pure function of the row number: every "random" draw is a hash of
`number` and a per-column seed, so two runs of the same profile load the same
data and two tables can derive a join key from `number`.

Differences from ClickHouse that the generator has to cover:
  - A NOT NULL column without a default has no implicit value. Columns the profile
    leaves out are filled with a neutral value of their type.
  - Primary keys and unique indexes reject duplicates. ON CONFLICT DO NOTHING drops
    the colliding rows instead of failing the load; the loaded row count is reported.
  - A generated column is never written. An identity column is written only when the
    profile describes it (OVERRIDING SYSTEM VALUE), so that a key derived from
    `number` means the same row in the parent and in the child; left out, it takes
    its sequence value, which starts at 1 and does not follow `number`.
"""

from __future__ import annotations

import math
import re

from . import sizes
from .datagen import FIXTURE_SLOTS, REALISM, ProfileError, constrained, constrained_values

PHRASE = "the request returned a result with status and content for the user "      # 64 characters that compress

INTEGER = re.compile(r"^(smallint|integer|bigint|int2|int4|int8|smallserial|serial|bigserial|oid)\b")
NUMERIC = re.compile(r"^(numeric|decimal|real|double precision|float4|float8|money)\b")
TIMESTAMP = re.compile(r"^timestamp")
TEXTUAL = re.compile(r"^(text|character varying|varchar|character|char|bpchar|citext|name)\b")


def base_type(pg_type: str) -> str:
    return pg_type.strip().lower()


def is_array(pg_type: str) -> bool:
    return pg_type.strip().endswith("[]")


def quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def qualified(name: str) -> str:
    return ".".join(ident(p) for p in name.split("."))


def literal(value, pg_type: str) -> str:
    bt = base_type(pg_type)
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        value = "true" if value else "false"
    if (INTEGER.match(bt) or NUMERIC.match(bt)) and re.fullmatch(r"-?\d+(\.\d+)?", str(value)):
        return str(value)
    if bt in ("boolean", "bool") and BOOL_WORD.match(str(value)):
        # the leading word decides: a value written with something after it (`true~g-001`) is still a boolean
        return "true" if BOOL_WORD.match(str(value)).group(1).lower() in ("true", "t", "yes", "on", "1") else "false"
    return quote(value)


NUMERIC_PS = re.compile(r"^(?:numeric|decimal)\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")
BOOL_WORD = re.compile(r"^\s*(true|false|t|f|yes|no|on|off|1|0)\b", re.I)


def numeric_bound(pg_type: str) -> float | None:
    """The largest absolute value a numeric(p, s) column holds (10^(p-s) less a step), else None."""
    m = NUMERIC_PS.match(base_type(pg_type))
    if not m:
        return None
    p, sc = int(m.group(1)), int(m.group(2) or 0)
    return 10.0 ** (p - sc) - 10.0 ** -sc if p > sc else 0.0


def value_fits(value, pg_type: str) -> bool:
    """Whether a profile value (pinned, a fixture's, a categorical one) can be cast to the column's type. One that can
    not (`abc` for an integer, an unparseable date, a number past numeric(p, s)) fails every row of the load: its arm is
    left out and the rows take a generated value. Text, uuid (derived from any text), json, arrays and enums (fit_enum)
    are decided elsewhere."""
    if value is None or str(value) == "NULL" or is_array(pg_type):
        return True
    bt = base_type(pg_type)
    text = str(value).strip()
    if bt in ("boolean", "bool"):
        return bool(BOOL_WORD.match(text))
    if INTEGER.match(bt):
        if not re.fullmatch(r"-?\d+(\.0*)?", text):
            return False
        lim = INT_RANGE.get(bt)
        return not lim or lim[0] <= float(text) <= lim[1]
    if NUMERIC.match(bt):
        if not re.fullmatch(r"-?\d+(\.\d+)?([eE][+-]?\d+)?|NaN|-?Infinity", text):
            return False
        bound = numeric_bound(bt)
        return bound is None or not re.match(r"-?\d", text) or abs(float(text)) <= bound
    if TIME_PG.match(bt) and not bt.startswith("time "):
        return bool(re.match(r"^(\d{4}-\d{2}-\d{2}|now\b|today\b|epoch\b|infinity\b|-infinity\b)", text, re.I))
    return True


class _Seeds:
    def __init__(self, start: int):
        self.n = start

    def next(self) -> int:
        self.n += 1
        return self.n


def _hash(seed: int) -> str:
    """A non-negative 62-bit integer that depends only on the row number and the seed."""
    return f"(hashint8extended(number, {seed}) & 4611686018427387903)"


def _uniform(seed: int) -> str:
    """A float in [0, 1)."""
    return f"(({_hash(seed)} % 1000000007)::float8 / 1000000007.0)"


def _index(spec: dict, seeds: _Seeds, distinct: int) -> str:
    """An integer in [0, distinct): uniform, or skewed so that low numbers are far more common."""
    distinct = max(int(distinct), 1)
    if spec.get("distribution", "uniform") == "skewed" and distinct > 1:
        return f"least(floor(exp({_uniform(seeds.next())} * {math.log(distinct):.6f}))::bigint - 1, {distinct - 1})"
    return f"({_hash(seeds.next())} % {distinct})"


def _from_index(idx: str, pg_type: str, prefix: str) -> str:
    bt = base_type(pg_type)
    if bt == "uuid":
        return f"('00000000-0000-4000-8000-' || lpad(({idx})::text, 12, '0'))::uuid"
    if INTEGER.match(bt) or NUMERIC.match(bt):
        return f"({idx})"
    return f"({quote(prefix)} || ({idx})::text)"


def _text(n: int, seed: int) -> str:
    """`n` characters that do not compress: base64 of a hash chain. Long values repeat after 64 blocks."""
    blocks = min(max(math.ceil(n / 88), 1), 64)
    one = "translate(encode(sha512((number::text || '/{s}/' || {i})::bytea), 'base64'), E'\\n', '')"
    parts = " || ".join(one.format(s=seed, i=i) for i in range(blocks))
    if n > blocks * 88:
        parts = f"repeat({parts}, {math.ceil(n / (blocks * 88))})"
    return f"substr({parts}, 1, {n})"


def _length(model: dict, seeds: _Seeds, scale: str = "") -> str:
    """A length in characters per row: log-normal around the median, the tail cut at three standard deviations."""
    if model["sigma"] <= 0:
        base = f"{model['median']:.1f}"
    else:
        z = (f"least(sqrt(-2 * ln({_uniform(seeds.next())} + 1e-12)) * cos(6.283185307179586 * {_uniform(seeds.next())}), {sizes.Z_CAP})")
        base = f"{model['median']:.2f} * exp({model['sigma']:.4f} * {z})"
    if scale:
        base = f"({base}) * {scale}"
    return f"least(greatest(round({base}), 1), {sizes.MAX_VALUE_BYTES})::int"


def _sized_text(length: str, median: float, seed: int, compressible: bool) -> str:
    """Text of `length` characters. Compressible text is two thirds a fixed phrase and one third a hash, so pglz (TOAST)
    shrinks it about threefold, as it does real JSON and prose; the other kind is a hash chain that does not compress.
    A value longer than the chain repeats it."""
    if compressible:
        one, unit = "md5(number::text || '/{s}/' || {i}) || " + quote(PHRASE), 96
    else:
        one, unit = "translate(encode(sha512((number::text || '/{s}/' || {i})::bytea), 'base64'), E'\\n', '')", 88
    blocks = min(max(math.ceil(median * 3 / unit), 1), 64)
    chain = " || ".join(one.format(s=seed, i=i) for i in range(blocks))
    return f"substr(repeat({chain}, greatest(ceil(({length}) / {blocks * unit}.0)::int, 1)), 1, {length})"


def cast(expr: str, pg_type: str) -> str:
    """CAST that also works where a plain cast from text would not: json wants a JSON value, an array wants an array."""
    bt = base_type(pg_type)
    if bt in ("json", "jsonb"):
        # an object, as application JSON nearly always is: a scalar refuses `doc - 'key'` and `doc ->> 'k'` finds nothing
        return f"CAST(jsonb_build_object('v', {expr}) AS {pg_type})"
    if is_array(pg_type):
        return f"CAST(ARRAY[{expr}] AS {pg_type})"
    if bt == "bytea":
        return f"convert_to(({expr})::text, 'UTF8')"
    return f"CAST({expr} AS {pg_type})"


def _literal_cast(value, pg_type: str) -> str:
    """A profile value as the column's type. A value that is already JSON or an array literal is cast as written."""
    bt = base_type(pg_type)
    text = str(value).strip() if value is not None else ""
    if value is None:
        return f"CAST(NULL AS {pg_type})"
    if bt == "uuid" and not re.fullmatch(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}", text):
        # a value that is not a UUID (`tenant-other`, a description made without the real type): the UUID derived from
        # it, as observed.fitting derives a parameter's, so a value and its fixture rows stay one
        import uuid as uuid_mod
        # 'qopt:': the seed from before the rename (formerly qopt), kept so the generated values stay the same
        return f"CAST({quote(str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, 'qopt:' + text)))} AS {pg_type})"
    if bt in ("json", "jsonb") and text[:1] in "{[\"":
        return f"CAST({quote(text)} AS {pg_type})"
    if is_array(pg_type) and text.startswith("{"):
        return f"CAST({quote(text)} AS {pg_type})"
    if bt in ("json", "jsonb") or is_array(pg_type) or bt == "bytea":
        return cast(quote(value), pg_type)
    return f"CAST({literal(value, pg_type)} AS {pg_type})"


def default_expr(pg_type: str) -> str:
    """A neutral value for a NOT NULL column the profile does not describe."""
    bt = base_type(pg_type)
    if is_array(pg_type):
        return f"CAST('{{}}' AS {pg_type})"
    if INTEGER.match(bt) or NUMERIC.match(bt):
        return f"CAST(0 AS {pg_type})"
    if bt == "boolean":
        return "false"
    if bt == "uuid":
        return "('00000000-0000-4000-8000-' || lpad(number::text, 12, '0'))::uuid"
    if TIMESTAMP.match(bt) or bt == "date":
        return f"CAST(now() AS {pg_type})"
    if bt.startswith("time"):
        return f"CAST('00:00' AS {pg_type})"
    if bt.startswith("interval"):
        return "interval '0'"
    if bt in ("json", "jsonb"):
        return f"CAST('{{}}' AS {pg_type})"
    if bt == "bytea":
        return "''::bytea"
    if bt in ("inet", "cidr"):
        return f"CAST('10.0.0.1' AS {pg_type})"
    if TEXTUAL.match(bt):
        return f"CAST('' AS {pg_type})"
    return f"CAST(NULL AS {pg_type})"       # an enum or extension type: nothing sensible to invent


TIME_PG = re.compile(r"^(timestamp|date|time)\b")


def fit_kind(kind: str, col: dict, bt: str) -> tuple[str, dict]:
    """The generator kind the real column type can hold. A description made without the real catalog (the agent's, or
    the catalog-only one, which reads ClickHouse type names) can give a uuid column text, a boolean a 0..1000 range or a
    timestamp a number: PostgreSQL then refuses every row ("invalid input syntax for type uuid"). The real type decides;
    the description's values (distinct counts, the share of nulls, pinned values) stay."""
    if is_array(bt):
        return kind, col
    if bt == "uuid" and kind in ("text", "int", "float", "timestamp"):
        return "unique", col
    if bt in ("boolean", "bool") and kind in ("int", "float", "text", "timestamp", "key", "unique"):
        return "categorical", {**col, "values": [{"value": "false", "weight": 1}, {"value": "true", "weight": 1}]}
    if TIME_PG.match(bt) and kind in ("text", "int", "float", "key", "unique"):
        return "timestamp", {**col, "days_back": col.get("days_back", 30)}
    if (INTEGER.match(bt) or NUMERIC.match(bt)) and kind == "text":
        return ("int" if INTEGER.match(bt) else "float"), {**col, "min": col.get("min", 0), "max": col.get("max", 1000)}
    return kind, col


def column_expr(col: dict, pg_type: str, seeds: _Seeds, nullable: bool = True, realism: tuple = REALISM, scale: str = "") -> str:
    col = constrained(col, pg_type)
    kind = col.get("kind", "")
    bt = base_type(pg_type)
    name = col.get("name", "?")
    typed = False                     # True when `expr` already has the column's type
    kind, col = fit_kind(kind, col, bt)
    if kind == "unique":
        expr = _from_index("number", pg_type, col.get("prefix") or f"{name}_")
    elif kind == "key":
        if not col.get("distinct"):
            raise ProfileError(f"{name}: kind 'key' needs 'distinct'")
        expr = _from_index(_index(col, seeds, col["distinct"]), pg_type, col.get("prefix") or f"{name}_")
    elif kind == "categorical":
        values = col.get("values") or []
        if not values:
            raise ProfileError(f"{name}: kind 'categorical' needs 'values'")
        # a value the type can not hold would fail every row: the others are drawn; none left, a neutral value of the type
        values = [v for v in values if value_fits(v.get("value"), pg_type)] or [{"value": None, "weight": 1}]
        total = sum(float(v.get("weight", 1)) for v in values) or 1.0
        u, acc, arms = _uniform(seeds.next()), 0.0, []
        for v in values[:-1]:
            acc += float(v.get("weight", 1)) / total
            arms.append(f"WHEN {u} < {acc:.6f} THEN {_literal_cast(v['value'], pg_type)}")
        last = _literal_cast(values[-1]["value"], pg_type)
        expr = f"(CASE {' '.join(arms)} ELSE {last} END)" if arms else last
        typed = True
    elif kind in ("int", "float"):
        lo, hi = float(col.get("min", 0)), float(col.get("max", 1000))
        span = max(hi - lo, 1.0)
        u = _uniform(seeds.next())
        if col.get("distribution") == "skewed":
            u = f"power({u}, 4)"
        expr = f"({lo} + {u} * {span})"
        if kind == "int":
            expr = f"floor({expr})::bigint"
    elif kind == "timestamp":
        seconds = max(int(float(col.get("days_back", 30)) * 86400), 1)
        drawn = seeds.next()            # drawn either way: the columns after it keep their values
        u = _uniform(int(col.get("_time_seed") or drawn))
        if col.get("distribution") == "skewed":
            u = f"power({u}, 2)"
        ts = f"(now() - make_interval(secs => floor({u} * {seconds})))"
        if col.get("_after_s"):
            # the end of an interval whose start is another column of the row (endTime after startTime): the start's
            # instant plus a short duration, not an independent instant up to days_back away
            ts = f"({ts} + make_interval(secs => floor({_uniform(drawn)} * {int(col['_after_s'])})))"
        if INTEGER.match(bt) or NUMERIC.match(bt):
            expr = f"floor(extract(epoch FROM {ts}))::bigint"          # the column stores epoch seconds
        else:
            expr = ts
    elif kind == "text":
        model = sizes.size_model(col) if "sizes" in realism else None
        if model is None:
            expr = _text(max(int(col.get("avg_len", 40)), 1), seeds.next())
        elif "content" not in realism:
            expr = _text(max(int(round(model["mean"])), 1), seeds.next())
        else:
            expr = _sized_text(_length(model, seeds, scale), model["median"], seeds.next(),
                               compressible=(col.get("content") or "text") not in sizes.INCOMPRESSIBLE)
        m = re.search(r"\((\d+)\)", bt) if TEXTUAL.match(bt) else None
        if m:
            expr = f"left({expr}, {m.group(1)})"
    elif kind == "constant":
        expr, typed = (_literal_cast(col.get("value"), pg_type) if value_fits(col.get("value"), pg_type) else default_expr(pg_type)), True
    elif kind == "expr":
        if not col.get("sql"):
            raise ProfileError(f"{name}: kind 'expr' needs 'sql'")
        expr = f"CAST(({col['sql']}) AS {pg_type})"
        typed = True
    else:
        raise ProfileError(f"{name}: unknown generator kind '{kind}'")
    bound = numeric_bound(pg_type)
    if bound is not None and kind in ("int", "float", "key", "unique", "timestamp"):
        # numeric(p, s) refuses a number past its precision ("numeric field overflow"): held at its edge
        expr = f"least(greatest(({expr})::numeric, {-bound!r}), {bound!r})"
    if not typed:
        expr = cast(expr, pg_type)

    pinned = [p for p in (col.get("pinned") or []) if float(p.get("share", 0)) > 0 and value_fits(p.get("value"), pg_type)]
    if pinned:
        u, acc, arms = _uniform(seeds.next()), 0.0, []
        for p in pinned:
            acc += float(p["share"])
            arms.append(f"WHEN {u} < {acc:.6f} THEN {_literal_cast(p['value'], pg_type)}")
        expr = f"(CASE {' '.join(arms)} ELSE {expr} END)"
    nulls = float(col.get("null_fraction") or 0)
    if nulls > 0 and nullable:
        expr = f"(CASE WHEN {_uniform(seeds.next())} < {nulls:.6f} THEN NULL ELSE {expr} END)"
    return expr


def _fixture_conditions(fixtures: list[dict], placed: dict[str, dict]) -> list[tuple[str, dict]]:
    """(condition, {column: value}) per fixture. The guaranteed rows are tested first, so they win over a hash slice."""
    sure, sliced = [], []
    slot_of = f"({_hash(7777)} % {FIXTURE_SLOTS})"
    for f in fixtures or []:
        slot = placed.get(str(f.get("id") or ""))
        values = {v["column"]: v["value"] for v in f.get("values") or [] if v.get("column")}
        if not slot or not values:
            continue
        # The slot reserves the largest min_rows any table asked for; this table fills only what it asked for itself.
        # A query that expects exactly one row per key (HAVING count(DISTINCT ...) = 1) would otherwise get twenty.
        own = min(max(int(f.get("min_rows") or 1), 1), slot["min_rows"])
        sure.append((f"(number >= {slot['offset']} AND number < {slot['offset'] + own})", values))
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        if b > a:
            sliced.append((f"({slot_of} >= {a} AND {slot_of} < {b})", values))
    return sure + sliced


def _size_scale(name: str, fixtures: list[dict], placed: dict[str, dict]) -> str:
    """A fixture's size factor for this column on that fixture's rows and 1 elsewhere, or ""."""
    arms = []
    slot_of = f"({_hash(7777)} % {FIXTURE_SLOTS})"
    for f in fixtures or []:
        factor = next((float(s.get("factor") or 0) for s in f.get("size_factors") or [] if s.get("column") == name), 0.0)
        slot = placed.get(str(f.get("id") or ""))
        if factor <= 0 or factor == 1 or not slot:
            continue
        own = min(max(int(f.get("min_rows") or 1), 1), slot["min_rows"])
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        cond = f"(number >= {slot['offset']} AND number < {slot['offset'] + own})"
        if b > a:
            cond = f"({cond} OR ({slot_of} >= {a} AND {slot_of} < {b}))"
        arms.append(f"WHEN {cond} THEN {factor:.4f}")
    return f"(CASE {' '.join(arms)} ELSE 1 END)" if arms else ""


def _with_fixtures(expr: str, name: str, pg_type: str, conditions: list[tuple[str, dict]]) -> str:
    arms = [f"WHEN {cond} THEN {_literal_cast(None if values[name] == 'NULL' else values[name], pg_type)}"
            for cond, values in conditions if name in values and value_fits(values[name], pg_type)]
    return f"(CASE {' '.join(arms)} ELSE {expr} END)" if arms else expr


UNIQUE_AS_IS = ("unique", "expr", "text", "timestamp", "float")     # kinds left alone on a column that is unique on its own
RELATION_SEED = 9100


def required_expr(pg_type: str, info: dict) -> str:
    """The value a NOT NULL column gets when its generator gives NULL: the column's own default when it has one
    (a constant default; a sequence or now() is as good), else a neutral value of its type, an enum's first label."""
    default = (info.get("default") or "").strip()
    if default and not re.search(r"\bnextval\s*\(", default, re.I):
        return f"CAST(({default}) AS {pg_type})"
    if info.get("enum"):
        return f"CAST({quote(info['enum'][0])} AS {pg_type})"
    return default_expr(pg_type)


def fit_enum(col: dict, labels: list[str], notes: list[str]) -> dict:
    """An enum column takes only its labels: a value outside them would fail the whole load. Such values are dropped
    from a categorical or pinned list; a constant becomes the first label."""
    allowed = set(labels)
    out = dict(col)
    dropped = []
    if out.get("kind") == "categorical":
        keep = [v for v in out.get("values") or [] if str(v.get("value")) in allowed]
        dropped += [str(v.get("value")) for v in out.get("values") or [] if str(v.get("value")) not in allowed]
        out["values"] = keep or [{"value": labels[0], "weight": 1}]
    elif out.get("kind") == "constant" and out.get("value") is not None and str(out["value"]) not in allowed:
        dropped.append(str(out["value"]))
        out["value"] = labels[0]
    elif out.get("kind") in ("key", "unique", "int", "float", "text", "timestamp"):
        dropped.append(f"kind {out['kind']}")
        out = {**out, "kind": "categorical", "values": [{"value": x, "weight": 1} for x in labels]}
    if out.get("pinned"):
        dropped += [str(p.get("value")) for p in out["pinned"] if str(p.get("value")) not in allowed]
        out["pinned"] = [p for p in out["pinned"] if str(p.get("value")) in allowed]
    if dropped:
        notes.append(f"{col['name']}: not a label of the enum type, left out of the generated values: {', '.join(dropped[:6])}")
    return out


def apply_domain(expr: str, pg_type: str, domain: dict, seed: int) -> str:
    """Keep a generated value inside what a simple CHECK allows (pg_ddl.check_domain): a value outside a list is
    replaced by one of the list, a number outside a range is moved to its edge, a text is cut to the length."""
    bt = base_type(pg_type)
    if domain.get("values"):
        values = [str(v) for v in domain["values"]]
        allowed = ", ".join(quote(v) for v in values)
        pick = f"(ARRAY[{allowed}])[1 + ({_hash(seed)} % {len(values)})::int]"
        return f"(CASE WHEN ({expr}) IS NULL OR ({expr})::text IN ({allowed}) THEN ({expr}) ELSE CAST({pick} AS {pg_type}) END)"
    if "max_length" in domain and TEXTUAL.match(bt):
        return f"CAST(left(({expr})::text, {int(domain['max_length'])}) AS {pg_type})"
    if ("min" in domain or "max" in domain) and (INTEGER.match(bt) or NUMERIC.match(bt)):
        step = 1 if INTEGER.match(bt) else 1e-6
        out = f"({expr})"
        if "min" in domain:
            lo = domain["min"] + (step if domain.get("min_open") else 0)
            out = f"greatest({out}, CAST({lo:g} AS {pg_type}))"
        if "max" in domain:
            hi = domain["max"] - (step if domain.get("max_open") else 0)
            out = f"least({out}, CAST({hi:g} AS {pg_type}))"
        return out
    return expr


UUID_RE = "^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$"


def key_cast(text: str, pg_type: str) -> str:
    """A parent's key (text, as the relation map holds it) as the child column's type. The parent's key column can have
    another type than the child's (an identifier `id_1` where the child holds a uuid, text where it holds an integer):
    a plain CAST fails every row ("invalid input syntax for type uuid"). A key that does not read as the child's type
    becomes the value derived from it (the same one for the same key), so the table builds; relation_check counts
    those rows as not matching their parent."""
    bt = base_type(pg_type)
    if bt == "uuid":
        return f"(CASE WHEN {text} ~ '{UUID_RE}' THEN CAST({text} AS uuid) ELSE CAST(md5({text}) AS uuid) END)"
    if INTEGER.match(bt):
        return (f"(CASE WHEN {text} ~ '^-?[0-9]{{1,9}}$' THEN CAST({text} AS {pg_type}) "
                f"ELSE CAST(hashtext({text}) & 32767 AS {pg_type}) END)")
    return f"CAST({text} AS {pg_type})"


def _relation_layer(inner: str, names: list[str], types: dict[str, str], rel: dict, seed: int) -> str:
    """One relation applied to the rows of `inner` (relations.py says what is kept and what is chosen).

    `rel`: {column, group, same: [(child column, map column)], map, counts, total, skewed, always}. `map` is the
    parent's keys as (rn, k, x, grn, d1..): `k` the key as text, `x` the group column (the first shared column),
    `rn` a row number over all keys and `grn` one within each `x`; `counts` is (x, n)."""
    g = lambda col: f"g.{ident(col)}"          # noqa: E731
    fk, group = rel["column"], rel.get("group")
    h = f"(hashint8extended(g.number, {seed}) & 4611686018427387903)"

    def ordinal(n: str) -> str:
        if not rel.get("skewed"):
            return f"({h} % {n})"
        u = f"(({h} % 1000000007)::float8 / 1000000007.0)"
        return f"least(floor(exp({u} * ln(greatest({n}, 1)::float8)))::bigint - 1, {n} - 1)"

    joins = [f"LEFT JOIN {rel['map']} p0 ON p0.k = ({g(fk)})::text"]
    agrees = "p0.k IS NOT NULL"
    if group:
        agrees += f" AND p0.x IS NOT DISTINCT FROM ({g(group)})::text"
        joins.append(f"LEFT JOIN {rel['counts']} pc ON pc.x = ({g(group)})::text")
        joins.append(f"LEFT JOIN {rel['map']} pg ON pg.x = ({g(group)})::text AND pg.grn = {ordinal('pc.n')}")
    joins.append(f"LEFT JOIN {rel['map']} pa ON pa.rn = {ordinal(str(int(rel['total'])))}")
    absent = "" if rel.get("always") else f"WHEN {g(fk)} IS NULL THEN {{own}} "

    def choose(own: str, kept: str, grouped: str, named: str, any_: str) -> str:
        arms = absent.format(own=own) + f"WHEN {agrees} THEN {kept} "
        if group:
            arms += f"WHEN pg.k IS NOT NULL THEN {grouped} WHEN p0.k IS NOT NULL THEN {named} "
        return f"(CASE {arms}ELSE {any_} END)"

    def typed(alias: str, column: str, name: str) -> str:
        return key_cast(f"{alias}.{column}", types[name])

    replaced = {fk: choose(g(fk), g(fk), typed("pg", "k", fk), g(fk), typed("pa", "k", fk))}
    for child, map_col in rel.get("same") or []:
        if child == group:
            replaced[child] = choose(g(child), g(child), g(child), typed("p0", "x", child), typed("pa", "x", child))
        else:
            replaced[child] = choose(g(child), typed("p0", map_col, child), typed("pg", map_col, child), typed("p0", map_col, child),
                                     typed("pa", map_col, child))
    select = ", ".join(f"{replaced[n]} AS {ident(n)}" if n in replaced else g(n) for n in names)
    return f"SELECT g.number, {select} FROM ({inner}) g {' '.join(joins)}"


END_WORD = re.compile(r"(?i)(end|finish|stop)")
INTERVAL_AFTER_S = 300          # the longest an interval's end is generated after its start
INT_RANGE = {"smallint": (-32768, 32767), "int2": (-32768, 32767), "integer": (-2147483648, 2147483647),
             "int": (-2147483648, 2147483647), "int4": (-2147483648, 2147483647)}


def paired_times(columns: list[dict], notes: list[str]) -> list[dict]:
    """Timestamp columns that are the two ends of one interval (startTime / endTime, started_at / ended_at,
    started_at / finished_at): the end is generated as the row's start plus at most INTERVAL_AFTER_S seconds. Drawn
    independently, the two were up to days_back apart, and `EXTRACT(EPOCH FROM (end - start)) * 1000)::integer`, a
    duration in ms the code computes, overflowed integer ("integer out of range", the whole baseline failed)."""
    times = {c["name"]: c for c in columns if c.get("kind") == "timestamp"}
    if len(times) < 2:
        return columns
    lower = {n.lower(): n for n in times}
    out, seed = [], 9700
    pairs = {}
    for name in times:
        for word in ("start", "begin"):
            start = lower.get(END_WORD.sub(word, name, count=1).lower())
            if start and start != name and END_WORD.search(name):
                pairs[name] = start
                break
    if not pairs:
        return columns
    seed_of = {}
    for end, start in pairs.items():
        seed_of.setdefault(start, seed + len(seed_of))
    for c in columns:
        if c["name"] in seed_of:
            c = {**c, "_time_seed": seed_of[c["name"]]}
        elif c["name"] in pairs:
            s = times[pairs[c["name"]]]
            c = {**c, "_time_seed": seed_of[pairs[c["name"]]], "_after_s": INTERVAL_AFTER_S,
                 "days_back": s.get("days_back", c.get("days_back")), "distribution": s.get("distribution")}
        out.append(c)
    notes.append("interval ends generated after their starts (at most "
                 f"{INTERVAL_AFTER_S}s): " + ", ".join(f"{e} after {s}" for e, s in sorted(pairs.items())))
    return out


def _fit_int_range(col: dict, pg_type: str, notes: list[str]) -> dict:
    """An int generator kept inside the column's integer type: a profile range past it fails every row."""
    lim = INT_RANGE.get(base_type(pg_type))
    if not lim or col.get("kind") != "int":
        return col
    lo, hi = float(col.get("min", 0)), float(col.get("max", 1000))
    if lo >= lim[0] and hi <= lim[1]:
        return col
    notes.append(f"{col['name']}: range {lo:g}..{hi:g} cut to what {base_type(pg_type)} holds")
    return {**col, "min": max(min(lo, lim[1]), lim[0]), "max": max(min(hi, lim[1]), lim[0])}


def insert_statements(table: str, rows: int, columns: list[dict], types: dict[str, str], batches: int = 4,
                      max_batch: int = 5_000_000, fixtures: list[dict] | None = None,
                      placed: dict[str, dict] | None = None, meta: dict[str, dict] | None = None, realism: tuple = REALISM,
                      relations: list[dict] | None = None, domains: dict[str, list[dict]] | None = None,
                      notes: list[str] | None = None) -> list[str]:
    """INSERT statements that load `rows` rows in several batches.

    `types` is column -> type as the server reports it. `meta` is column ->
    {notnull, has_default, default, identity, generated, unique_alone, enum}; without it every column is taken as
    nullable and unconstrained. What the table declares is respected:
      NOT NULL   a generator that gives NULL (a constant null, an expression, a fixture) falls back to the column's
                 default, else to a neutral value of its type
      unique     a column that is unique on its own gets one value per row whatever kind the profile gave it
      CHECK      `domains` (column -> what its simple CHECKs allow) keeps values inside a list, a range or a length
      enum       values that are not labels of the type are left out
    `relations`: this table's relations, resolved against the loaded parents (see _relation_layer).
    `notes` collects what was changed, in words."""
    meta = meta or {}
    notes = notes if notes is not None else []
    relations = relations or []
    profiled = {c["name"] for c in columns}
    writable = {n for n in types if not meta.get(n, {}).get("generated") and (not meta.get(n, {}).get("identity") or n in profiled)}
    known = []
    for c in columns:
        if c["name"] not in writable:
            continue
        info = meta.get(c["name"], {})
        if info.get("enum"):
            c = fit_enum(c, info["enum"], notes)
        if info.get("unique_alone") and c.get("kind") not in UNIQUE_AS_IS:
            notes.append(f"{c['name']}: unique on its own, so every row gets its own value (the profile said {c.get('kind')})")
            c = {k: v for k, v in c.items() if k not in ("distinct", "distribution", "values", "value", "min", "max")} | {"kind": "unique"}
        known.append(c)
    if not known:
        raise ProfileError(f"{table}: none of the profiled columns exist in the table (profiled: "
                           f"{', '.join(sorted(profiled)[:5]) or 'none'}; the table: {', '.join(list(types)[:5]) or 'no columns'})")
    known = paired_times(known, notes)
    known = [_fit_int_range(c, types.get(c["name"], ""), notes) for c in known]
    conditions = _fixture_conditions(fixtures or [], placed or {})

    def off_label(n: str, v) -> bool:
        labels = (meta.get(n) or {}).get("enum")
        return bool(labels) and v is not None and v != "NULL" and str(v) not in labels
    # a fixture's value on an enum column that is not one of its labels would fail the whole load: left out (the rows
    # take a generated label), and said
    off = sorted({f"{n}={v}" for _, values in conditions for n, v in values.items() if off_label(n, v)})
    if off:
        notes.append(f"fixture values that are not labels of their enum type, left out: {', '.join(off[:6])}")
        conditions = [(cond, {n: v for n, v in values.items() if not off_label(n, v)}) for cond, values in conditions]
        conditions = [(cond, values) for cond, values in conditions if values]
    named = {c["name"] for c in known}
    extra = sorted({n for _, values in conditions for n in values if n in writable and n not in named})
    # a relation's columns are written even when nobody described them: they take the parent's values
    related = [n for r in relations for n in [r["column"]] + [c for c, _ in r.get("same") or []]]
    extra += sorted({n for n in related if n in writable and n not in named and n not in extra})
    relations = [{**r, "always": r["column"] not in profiled and r["column"] not in
                  {n for _, values in conditions for n in values}} for r in relations
                 if r["column"] in writable and all(c in writable for c, _ in r.get("same") or [])]
    overriding = "OVERRIDING SYSTEM VALUE " if any(meta.get(n, {}).get("identity") for n in writable
                                                   if n in named or n in extra) else ""
    # NOT NULL columns with no default that nobody described: Postgres has no implicit value for them
    needed = sorted(n for n in writable if n not in named and n not in extra
                    and meta.get(n, {}).get("notnull") and not meta.get(n, {}).get("has_default"))
    domains = domains or {}

    def finish(expr: str, name: str, seeds: _Seeds) -> str:
        """The declared constraints, applied to whatever the generator and the fixtures gave."""
        for d in domains.get(name) or []:
            expr = apply_domain(expr, types[name], d, seeds.next())
        if meta.get(name, {}).get("notnull"):
            expr = f"COALESCE({expr}, {required_expr(types[name], meta[name])})"
        return expr

    batches = max(batches, math.ceil(rows / max_batch), 1)
    size = math.ceil(rows / batches)
    out, offset = [], 0
    while offset < rows:
        n = min(size, rows - offset)
        seeds = _Seeds(1000)          # the same seeds in every batch: a column's shape does not depend on the batch
        late = _Seeds(5000)           # constraints draw from their own range, so adding one does not move a column's values
        exprs = []
        for c in known:
            t = types[c["name"]]
            nullable = not meta.get(c["name"], {}).get("notnull")
            scale = _size_scale(c["name"], fixtures or [], placed or {})
            value = _with_fixtures(column_expr(c, t, seeds, nullable, realism, scale), c["name"], t, conditions)
            exprs.append(f"{finish(value, c['name'], late)} AS {ident(c['name'])}")
        for name in extra:
            info = meta.get(name, {})
            fallback = required_expr(types[name], info) if info.get("notnull") and not info.get("identity") else f"CAST(NULL AS {types[name]})"
            exprs.append(f"{_with_fixtures(fallback, name, types[name], conditions)} AS {ident(name)}")
        exprs += [f"{_literal_cast(constrained_values(name, types[name])[0], types[name]) if constrained_values(name, types[name]) and not meta.get(name, {}).get('enum') else required_expr(types[name], meta.get(name, {}))} AS {ident(name)}"
                  for name in needed]
        names = [c["name"] for c in known] + extra + needed
        cols = ", ".join(ident(x) for x in names)
        series = f"generate_series({offset}::bigint, {offset + n - 1}::bigint) AS number"
        if not relations:
            out.append(f"INSERT INTO {qualified(table)} ({cols}) {overriding}SELECT {', '.join(exprs)} FROM {series} ON CONFLICT DO NOTHING")
        else:
            # Only the columns a relation touches go through the joins, as narrow rows that are cheap to put back in
            # row-number order; every other column is computed from the row number afterwards. Joining and sorting whole
            # rows wrote each wide row to a sort file first.
            involved = {r["column"] for r in relations} | {c for r in relations for c, _ in r.get("same") or []}
            narrow = [x for x in names if x in involved]
            by_name = dict(zip(names, exprs))
            rows_sql = f"SELECT number, {', '.join(by_name[x] for x in narrow)} FROM {series}"
            for i, rel in enumerate(relations):
                rows_sql = _relation_layer(rows_sql, narrow, types, rel, RELATION_SEED + i)
            select = ", ".join(f"codecop_rows.{ident(x)}" if x in involved else by_name[x] for x in names)
            out.append(f"INSERT INTO {qualified(table)} ({cols}) {overriding}SELECT {select} FROM "
                       f"(SELECT * FROM ({rows_sql}) codecop_joined ORDER BY number) codecop_rows ON CONFLICT DO NOTHING")
        offset += n
    return out
