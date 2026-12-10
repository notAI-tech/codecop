"""Turn a data profile into ClickHouse INSERT statements.

The profile is declarative and editable: per table a row count, per column a
generator with its cardinality and distribution. Generation is set-based (one
INSERT ... SELECT FROM numbers() per batch), so millions of rows load in seconds.

Columns the profile does not mention are left out of the INSERT and take their
table default. Only columns that queries filter, join, group or sort on need a
realistic shape.

Generator kinds (the `kind` field of a column):
  unique       one distinct value per row                      prefix
  key          `distinct` values, uniform or skewed            distinct, distribution, prefix
  categorical  a fixed list of values with weights             values [{value, weight}]
  int / float  a numeric range                                 min, max, distribution
  timestamp    spread over the last `days_back` days           days_back, distribution (skewed = recent-heavy)
  text         text or a payload of a stated size and content   avg_len, or content + typical_bytes + large_bytes (sizes.py)
  constant     the same value in every row                     value
  expr         a raw ClickHouse expression (may use `number`)  sql
Every kind accepts:
  null_fraction  share of NULLs (Nullable columns only)
  pinned         [{value, share}] values that must exist with a given share of rows,
                 so that the parameter values a benchmark filters on match real rows

A table may also have `fixtures`: [{id, share, min_rows, values: [{column, value}]}]. All of a
fixture's values are set together on the same rows, so a query that filters on several
parameters at once finds rows. The same id covers the same row numbers in every table.
A fixture may also carry `size_factors`: [{column, factor}]: its rows hold values that many times
the column's usual size (the rows one tenant owns are often far heavier than the table's average).

Sizes and content (`realism`): with "sizes" a column's stated sizes are used; with "content" as well,
lengths follow a log-normal distribution and the text is built from a small vocabulary in the shape of
its content kind (JSON as JSON, messages as a JSON array of messages), so it compresses like real
payloads instead of not at all. Without either, a text column is `avg_len` random characters as before.
"""

from __future__ import annotations

import math
import re
import zlib

from . import sizes

INT_TYPE = re.compile(r"^(?:U?Int\d+|Decimal)")
STRINGY = re.compile(r"^(?:String|FixedString|Enum|UUID|IPv4|IPv6)")


REALISM = ("sizes", "content", "physical", "fit")       # what bench.run turns on by default; see bench.py
BLOCK_BYTES = 32_000_000                                # generated rows per block are chosen to stay near this
# Uncompressed bytes an INSERT squashes into one block before it writes a part (setting insert_block_bytes under [bench]).
# The server's defaults (1,048,449 rows or 256 MiB) are sized for narrow rows: a generating INSERT of a wide table (rows of
# several kB, over a hundred columns) held GBs at them, whatever max_block_size or max_threads said; at 64 MB a few hundred MB.
INSERT_BLOCK_BYTES = 64_000_000
WIDE_ROW = 500                                          # bytes a row from which blocks are sized by bytes, not the server's row counts


def block_settings(row_bytes: float, insert_block_bytes: int = INSERT_BLOCK_BYTES) -> dict:
    """Block sizes for an INSERT of rows of about `row_bytes` (uncompressed): rows per generated block (max_block_size)
    and bytes per inserted block (min_insert_block_size_bytes, with the row count switched off: 0), so that one INSERT
    holds about `insert_block_bytes` however wide a row is. {} for narrow rows: the server's defaults are right for them.

    The inserted block is bounded by bytes only. `row_bytes` is an upper estimate (the heaviest fixture's factor times
    the widest age's), and a row count derived from it made blocks of a few hundred real kilobytes once a fit had
    widened a fixture: 23,000 parts in one load table, and the server delaying every insert for too many parts."""
    if not row_bytes or row_bytes <= WIDE_ROW:
        return {}
    budget = max(int(insert_block_bytes or INSERT_BLOCK_BYTES), 1_000_000)
    return {"max_block_size": int(max(16, min(65536, min(BLOCK_BYTES, budget) // row_bytes))),
            "min_insert_block_size_rows": 0, "min_insert_block_size_bytes": budget}
FRAG = "codecop_frag"                                      # the vocabulary's name inside an INSERT
FRAG_LENS = "codecop_frag_len"                             # the lengths of its phrases (filler exactly as long as the text)
_WORDS = ("the of and to in is that for it as with was on be by this are or from at an have not which you but they all were one can there "
          "request response error message content result value status user tool call file path name type data text code function return "
          "query table index model token input output system assistant session agent server client search update create delete list item "
          "time config option default string number object array field key service account project document report summary analysis").split()
USER_AGENTS = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
               "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
               "python-requests/2.32.3", "node-fetch/3.3.2", "Go-http-client/2.0", "curl/8.7.1")


def fragments(count: int = 256, words: int = 4) -> list[str]:
    """A fixed vocabulary of short phrases. Deterministic: the same statement text on every run."""
    out, x = [], 12345
    for _ in range(count):
        parts = []
        for _ in range(words):
            x = (x * 1103515245 + 12345) % 2147483648
            parts.append(_WORDS[(x >> 8) % len(_WORDS)])
        out.append(" ".join(parts))
    return out


FRAGMENTS = fragments()
FRAG_LEN = sum(len(f) for f in FRAGMENTS) / len(FRAGMENTS)


# Text columns whose values the database or the code parses (`AT TIME ZONE tz`, a locale, a currency or country code):
# random text fails every statement that uses them. By column name, a few valid values each.
CONSTRAINED_TEXT = (
    (re.compile(r"(?:^|_)(?:time_?zone|tz)(?:_?(?:name|id))?$", re.I),
     ("UTC", "Europe/London", "America/New_York", "Europe/Berlin", "Asia/Tokyo", "America/Sao_Paulo", "Australia/Sydney"), None),
    (re.compile(r"(?:^|_)locale(?:_?code)?$", re.I), ("en-US", "en-GB", "de-DE", "fr-FR", "es-ES", "pt-BR", "ja-JP"),
     ("en", "de", "fr", "es", "pt", "ja")),
    (re.compile(r"(?:^|_)(?:lang|language)(?:_?code)?$", re.I), ("en", "de", "fr", "es", "pt", "ja"), None),
    (re.compile(r"(?:^|_)(?:currency|ccy)(?:_?code)?$", re.I), ("USD", "EUR", "GBP", "JPY", "BRL", "CAD", "AUD"), None),
    (re.compile(r"(?:^|_)country(?:_?(?:code|iso\d?))?$", re.I), ("US", "GB", "DE", "FR", "ES", "BR", "JP"),
     ("USA", "GBR", "DEU", "FRA", "ESP", "BRA", "JPN")),
)
TEXT_TYPE = re.compile(r"^(?:text|character varying|varchar|character|char|bpchar|citext|nvarchar|nchar|string|clob)\b"
                       r"|^(?:Nullable\()?(?:LowCardinality\()?(?:Nullable\()?String\b", re.I)


def constrained_values(name: str, declared: str) -> list[str] | None:
    """Valid values for a text column named like a time zone, locale, language, currency or country code; None otherwise.
    A declared length of exactly 3 takes the three-letter country codes, a length under 5 the language part of a locale."""
    if not TEXT_TYPE.match((declared or "").strip()):
        return None
    m = re.search(r"\((\d+)\)", declared or "")
    limit = int(m.group(1)) if m else None
    for rx, values, short in CONSTRAINED_TEXT:
        if rx.search(str(name or "").split(".")[-1]):
            if short and limit is not None and (limit < min(len(v) for v in values) or limit == len(short[0]) > len(values[0])):
                values = short
            fit = [v for v in values if limit is None or len(v) <= limit]
            return fit or None
    return None


def constrained(col: dict, declared: str) -> dict:
    """`col` as a categorical of valid values when it is free text in a constrained column (constrained_values)."""
    if col.get("kind") not in ("text", "key"):
        return col
    values = constrained_values(col.get("name", ""), declared)
    if not values:
        return col
    keep = {k: v for k, v in col.items() if k in ("name", "null_fraction", "pinned")}
    return {**keep, "kind": "categorical", "values": [{"value": v, "weight": 1} for v in values]}


class ProfileError(ValueError):
    pass


def base_type(ch_type: str) -> str:
    """Strip Nullable(...) and LowCardinality(...) wrappers."""
    t = ch_type.strip()
    while True:
        m = re.match(r"^(Nullable|LowCardinality)\((.*)\)$", t, re.S)
        if not m:
            return t
        t = m.group(2).strip()


def quote(value) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def ident(name: str) -> str:
    """A column or table name as ClickHouse reads a name, backquoted and escaped: a column called `hour`, `order`,
    `key`, `my col` or `a.b` (a Nested column) is then a name and never a word of the statement."""
    return "`" + str(name).replace("\\", "\\\\").replace("`", "\\`") + "`"


FIXED = re.compile(r"^FixedString\((\d+)\)$")
DECIMAL = re.compile(r"^Decimal(32|64|128|256)?\((\d+)(?:\s*,\s*(\d+))?\)$")
DECIMAL_PRECISION = {"32": 9, "64": 18, "128": 38, "256": 76}


def fixed_length(ch_type: str) -> int | None:
    """N of a FixedString(N) column (Nullable / LowCardinality aside), else None."""
    m = FIXED.match(base_type(ch_type or ""))
    return int(m.group(1)) if m else None


def decimal_bound(ch_type: str) -> float | None:
    """The largest absolute value a Decimal column holds (10^(P-S) less a step), else None."""
    m = DECIMAL.match(base_type(ch_type or ""))
    if not m:
        return None
    if m.group(1):          # Decimal32(S): the precision is the width's, the argument is the scale
        precision, scale = DECIMAL_PRECISION[m.group(1)], int(m.group(2))
    else:
        precision, scale = int(m.group(2)), int(m.group(3) or 0)
    return 10.0 ** max(precision - scale, 0) - 10.0 ** -scale if precision > scale else 0.0


def value_fits(value, ch_type: str) -> bool:
    """Whether a profile value (pinned, a fixture's, a categorical one) can be cast to the column's type. A value that
    can not (`abc` for an Int32, `true~g-001` for a Bool, an unparseable date) fails the whole load: its arm is left out
    and the rows take a generated value instead. Text, UUID (derived from any text, literal) and containers always fit."""
    if value is None:
        return True
    bt = base_type(ch_type or "")
    if bt.startswith(("Array(", "Map(", "Tuple(", "JSON", "Nested(")):
        return True             # value_expr reads the container's text, element by element
    text = str(value).strip()
    if re.match(r"^U?Int\d+$", bt):
        return bool(re.fullmatch(r"-?\d+(\.0*)?", text)) and not (bt.startswith("U") and text.startswith("-"))
    if bt.startswith(("Float", "Decimal")):
        if not re.fullmatch(r"-?\d+(\.\d+)?([eE][+-]?\d+)?", text):
            return False
        bound = decimal_bound(bt)
        return bound is None or abs(float(text)) <= bound
    if bt.startswith("Bool"):
        return text.lower() in ("true", "false", "0", "1")
    if bt.startswith("Date"):
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?|\d+", text))
    return _enum_ok(value, ch_type)


def literal(value, ch_type: str) -> str:
    bt = base_type(ch_type)
    if value is None:
        return "NULL"
    n = fixed_length(bt)
    if n is not None and len(str(value).encode()) > n:
        # FixedString(N) refuses a longer value ("String too long for type FixedString(N)"): its first N bytes
        value = str(value).encode()[:n].decode("utf-8", "ignore")
    if (INT_TYPE.match(bt) or bt.startswith(("Float", "Bool"))) and re.fullmatch(r"-?\d+(\.\d+)?|true|false", str(value), re.I):
        return str(value)
    if bt == "UUID" and not re.fullmatch(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}", str(value)):
        # a value a statement compares a uuid column with that is not a uuid ('global'): the same uuid for the same text,
        # instead of a load that fails on "Cannot parse uuid"
        return f"reinterpretAsUUID(MD5({quote(value)}))"
    return quote(value)


class _Seeds:
    """Each random call needs its own argument, or ClickHouse folds identical calls into one value."""

    def __init__(self, start: int):
        self.n = start

    def next(self) -> int:
        self.n += 1
        return self.n


def _index(spec: dict, seeds: _Seeds, distinct: int) -> str:
    """An integer in [0, distinct): uniform, or skewed so that low numbers are far more common."""
    distinct = max(int(distinct), 1)
    if spec.get("distribution", "uniform") == "skewed" and distinct > 1:
        return f"toUInt64(least(floor(exp({_u(seeds.next())} * {math.log(distinct):.6f})) - 1, {distinct - 1}))"
    return f"({_h(seeds.next())} % {distinct})"


def _h(seed: int) -> str:
    """A 64-bit integer that depends only on the row number and the seed: the same profile loads the same values on
    every run, and one table's rows can be looked up from another's (relations)."""
    return f"cityHash64(number, {seed})"


def _u(seed: int) -> str:
    """A float in [0, 1), from the row number and the seed."""
    return f"(({_h(seed)} % 1000000007) / 1000000007)"


def _from_index(idx: str, ch_type: str, prefix: str, content: str = "") -> str:
    """`content` shapes a string identifier that has no prefix of its own: a uuid is 36 characters, a hash 64.
    Both sides of a join get the same text as long as they state the same content."""
    bt = base_type(ch_type)
    if bt == "UUID":
        return f"toUUID(concat('00000000-0000-4000-8000-', leftPad(toString({idx}), 12, '0')))"
    if INT_TYPE.match(bt) or bt.startswith("Float"):
        return idx
    if content == "uuid":
        return f"concat('00000000-0000-4000-8000-', leftPad(toString({idx}), 12, '0'))"
    if content == "hash":
        return f"lower(hex(SHA256(toString({idx}))))"
    return f"concat({quote(prefix)}, toString({idx}))"


def _length(model: dict, seeds: _Seeds, scale: str = "") -> str:
    """A length in bytes per row: log-normal around the median, the tail cut at three standard deviations."""
    if model["sigma"] <= 0:
        base = f"{model['median']:.1f}"
    else:
        z = f"least(sqrt(-2 * log({_u(seeds.next())} + 1e-12)) * cos(6.283185307179586 * {_u(seeds.next())}), {sizes.Z_CAP})"
        base = f"{model['median']:.2f} * exp({model['sigma']:.4f} * {z})"
    if scale:
        base = f"({base}) * {scale}"
    return f"toUInt32(least(greatest(round({base}), 1), {sizes.MAX_VALUE_BYTES}))"


def _pick(h: str, shift: int) -> str:
    return f"{FRAG}[1 + bitShiftRight({h}, {shift}) % {len(FRAGMENTS)}]"


def _plen(h: str, shift: int) -> str:
    """The length of the phrase _pick(h, shift) picks (the vocabulary's lengths, FRAG_LENS)."""
    return f"{FRAG_LENS}[1 + bitShiftRight({h}, {shift}) % {len(FRAGMENTS)}]"


ROLES = ("user", "assistant", "tool", "system")
ROLE_OPEN, ROLE_CONTENT = '{"role":"', '","content":"'


def shaped_text(content: str, length: str, median: float, seed: int, filler: bool = False) -> tuple[str, bool]:
    """(expression, uses the vocabulary) for a value of about `length` bytes that looks and compresses like `content`.

    `filler`: a column no statement of the run reads (bench.ReadColumns): the value is one repeated character exactly as
    long as the text below would be for this row (the same draws; the lengths of the phrases it would pick are added up
    instead of the phrases being joined), so every row is as wide, byte for byte, and the granules are cut where they
    would be. It costs nothing to compress. The short kinds (ids, addresses, hex) are cheap and kept as they are."""
    # ClickHouse refuses repeat() past 1,000,000 times ("Too many times to repeat"): a row's filler is cut there
    fill = f"repeat({quote(FILLER_CHAR)}, least(toUInt64({{n}}), 1000000))"
    if content in sizes.INCOMPRESSIBLE:
        return (fill.format(n=length) if filler else f"randomPrintableASCII({length})"), False
    h = f"cityHash64(number, {seed})"
    if content == "uuid":
        return f"toString(reinterpretAsUUID(sipHash128(number, {seed})))", False
    if content == "ip":
        return f"IPv4NumToString(toUInt32({h} % 4294967295))", False
    if content == "email":
        return f"concat('user', toString({h} % 50000), '@', ['example.com', 'corp.example.org', 'mail.example.net'][1 + {h} % 3])", False
    if content == "user_agent":
        return f"[{', '.join(quote(u) for u in USER_AGENTS)}][1 + {h} % {len(USER_AGENTS)}]", False
    if content == "url":
        return (f"concat('https://', ['api', 'app', 'docs', 'cdn'][1 + {h} % 4], '.example.com/', replaceAll({_pick(h, 8)}, ' ', '/'), "
                f"'/', toString({h} % 100000))"), True
    if content == "path":
        return f"concat('/', replaceAll({_pick(h, 8)}, ' ', '/'), '/', toString({h} % 1000), '.json')", True
    if median < 24:
        return f"substring(lower(hex(sipHash128(number, {seed}))), 1, {length})", False
    if content in sizes.MESSAGES:
        unit = 4 * (FRAG_LEN + 1) + 8 + 40
        element = ("concat('{\"role\":\"', ['user', 'assistant', 'tool', 'system'][1 + x % 4], '\",\"content\":\"', "
                   f"{_pick('x', 2)}, ' ', {_pick('x', 10)}, ' ', {_pick('x', 18)}, ' ', {_pick('x', 26)}, ' ', "
                   "lower(hex(toUInt32(bitShiftRight(x, 32)))), '\"}')")
        joined, opening, closing = "','", "'['", "']'"
        size = (f"({len(ROLE_OPEN)} + [{', '.join(str(len(r)) for r in ROLES)}][1 + x % 4] + {len(ROLE_CONTENT)} + {_plen('x', 2)} + 1 + "
                f"{_plen('x', 10)} + 1 + {_plen('x', 18)} + 1 + {_plen('x', 26)} + 1 + length(lower(hex(toUInt32(bitShiftRight(x, 32))))) + 2)")
    elif content in sizes.JSONISH:
        unit = 3 * (FRAG_LEN + 1) + 8 + 7
        element = (f"concat('\"', {_pick('x', 0)}, '\":\"', {_pick('x', 8)}, ' ', {_pick('x', 16)}, ' ', "
                   "lower(hex(toUInt32(bitShiftRight(x, 32)))), '\"')")
        joined, opening, closing = "','", "'{'", "'}'"
        size = (f"(1 + {_plen('x', 0)} + 3 + {_plen('x', 8)} + 1 + {_plen('x', 16)} + 1 + "
                "length(lower(hex(toUInt32(bitShiftRight(x, 32))))) + 1)")
    else:
        unit = 2 * (FRAG_LEN + 1) + 7
        element = f"concat({_pick('x', 0)}, ' ', {_pick('x', 8)}, ' ', toString(bitShiftRight(x, 32) % 100000))"
        joined, opening, closing = "'. '", "''", "''"
        size = f"({_plen('x', 0)} + 1 + {_plen('x', 8)} + 1 + length(toString(bitShiftRight(x, 32) % 100000)))"
    count = f"toUInt32(greatest(round({length} / {unit:.1f}), 1))"
    if filler:
        # the text's exact length: its elements' lengths (the same hashes pick the same phrases), the joiners, the brackets
        n = (f"toUInt32(arraySum(arrayMap(x -> {size}, arrayMap(i -> cityHash64(number, {seed}, i), range({count})))) "
             f"+ ({count} - 1) * {len(joined) - 2} + {len(opening) - 2 + len(closing) - 2})")
        return fill.format(n=n), True
    body = f"arrayStringConcat(arrayMap(x -> {element}, arrayMap(i -> cityHash64(number, {seed}, i), range({count}))), {joined})"
    return (body if opening == "''" else f"concat({opening}, {body}, {closing})"), True


FILLER_CHAR = "x"


def text_expr(col: dict, ch_type: str, seeds: _Seeds, realism: tuple = REALISM, scale: str = "", filler: bool = False) -> tuple[str, bool]:
    """The value of a `text` column and whether it needs the vocabulary.

    `filler`: a column no statement of the run reads (bench.unread_columns). Its value has the length the profile gives
    it, row by row (the same length draw, the same seeds), made of one repeated character: the row is as wide as with
    real-looking text, so granules, parts and the bytes a statement reads are the same, and nothing is spent making and
    compressing text no statement looks at. The seeds are drawn exactly as for real text, so every other column of the
    row gets the value it would have had."""
    bt = base_type(ch_type)
    model = sizes.size_model(col) if "sizes" in realism else None
    if model is None or "content" not in realism:
        n = max(int(round(model["mean"])) if model else int(col.get("avg_len", 40)), 1)
        fn = f"repeat({quote(FILLER_CHAR)}, " if filler else "randomPrintableASCII("
        expr, vocab = (f"{fn}toUInt32(least(greatest(round({n} * {scale}), 1), 1000000)))" if scale else f"{fn}{min(n, 1000000)})"), False
    else:
        content = col.get("content") or "text"
        if bt.startswith(("JSON", "Map(")):
            content = "text"          # a JSON column gets one key, below: generated keys would become hundreds of paths
        expr, vocab = shaped_text(content, _length(model, seeds, scale), model["median"], seeds.next(), filler=filler)
    return expr, vocab      # column_expr turns it into an element of an Array, Map or JSON column (into_type)


TIME_SEED_BASE = 700_000
PERIOD_SECONDS = {"day": 86_400, "week": 7 * 86_400, "month": 30.44 * 86_400, "year": 365.25 * 86_400}


def seconds_back(col: dict, seeds: _Seeds) -> str:
    """How far before now a `timestamp` row lies, in seconds: spread over `days_back` (evenly, or recent-heavy when
    `skewed`), or, with `by_age` {unit, shares}, in the period k periods back with the share of rows the real table has
    there (shares[k], newest first) and evenly within it."""
    # `time_seed`: columns that hold the same moment (an event's time and the time it was indexed, filtered together by
    # one statement) share their draws, so a row's two times agree; drawn independently, a window on both meets almost nothing
    shared = TIME_SEED_BASE + zlib.crc32(str(col["time_seed"]).encode()) % 100_000 if col.get("time_seed") else None

    def draw(k: int) -> str:
        return _u(shared + k) if shared is not None else _u(seeds.next())

    by_age = col.get("by_age") or {}
    shares = [float(s) for s in by_age.get("shares") or []]
    if shares and sum(shares) > 0 and by_age.get("unit") in PERIOD_SECONDS:
        length = PERIOD_SECONDS[by_age["unit"]]
        total, acc, arms = sum(shares), 0.0, []
        pick = draw(0)
        for k, s in enumerate(shares[:-1]):
            acc += s / total
            if s > 0:
                arms.append(f"{pick} < {acc:.6f}, {k}")
        period = f"multiIf({', '.join(arms)}, {len(shares) - 1})" if arms else str(len(shares) - 1)
        return f"(({period}) + {draw(1)}) * {length:.0f}"
    seconds = max(int(float(col.get("days_back", 30)) * 86400), 1)
    u = draw(0)
    if col.get("distribution") == "skewed":
        u = f"pow({u}, 2)"
    return f"{u} * {seconds}"


def window_share(col: dict, hours: float) -> float | None:
    """The share of a `timestamp` column's generated rows that lie within the last `hours` before now (seconds_back), or
    None for a column generated otherwise (an `expr`: only the server knows)."""
    if col.get("kind") != "timestamp" or hours <= 0:
        return None
    by_age = col.get("by_age") or {}
    shares = [float(s) for s in by_age.get("shares") or []]
    if shares and sum(shares) > 0 and by_age.get("unit") in PERIOD_SECONDS:
        length, total, left, out = PERIOD_SECONDS[by_age["unit"]] / 3600, sum(shares), float(hours), 0.0
        for s in shares:
            out += s / total * min(left / length, 1.0)
            left -= length
            if left <= 0:
                break
        return min(out, 1.0)
    span = max(float(col.get("days_back", 30)) * 24, 1e-9)
    f = min(hours / span, 1.0)
    return min(f ** 0.5, 1.0) if col.get("distribution") == "skewed" else f


def column_expr(col: dict, ch_type: str, seeds: _Seeds, realism: tuple = REALISM, scale: str = "", used: list | None = None,
                filler: bool = False) -> str:
    """`scale`: an expression that multiplies a text column's length per row (a fixture's heavier rows).
    `used`: gets "vocabulary" appended when the expression reads the phrase vocabulary."""
    col = constrained(col, ch_type)
    kind = col.get("kind", "")
    bt = base_type(ch_type)
    name = col.get("name", "?")
    shape = col.get("content", "") if "content" in realism and "sizes" in realism and not col.get("prefix") else ""
    # the scalar is generated for the type of one element (an Array's item, a Map's value) and into_type wraps it: an
    # identifier `name_2` generated for a Map(String, UInt32) column was cast to UInt32 and failed the whole table
    et = element_type(ch_type)
    if re.match(r"\s*AggregateFunction\(", ch_type or ""):
        # an aggregate's state is binary: text cast to it fails the whole table ("Cannot read all data"). Its empty
        # state builds every row; the statements read the column through -Merge and still read every row.
        return f"CAST(defaultValueOfTypeName({quote(ch_type)}) AS {ch_type})"
    if kind == "unique":
        expr = _from_index("number", et, col.get("prefix") or f"{name}_", shape)
    elif kind == "key":
        if not col.get("distinct"):
            raise ProfileError(f"{name}: kind 'key' needs 'distinct'")
        expr = _from_index(_index(col, seeds, col["distinct"]), et, col.get("prefix") or f"{name}_", shape)
    elif kind == "categorical":
        values = col.get("values") or []
        if not values:
            raise ProfileError(f"{name}: kind 'categorical' needs 'values'")
        # a value the type can not hold would fail the whole load: the others are drawn; none left, the type's default
        values = [v for v in values if value_fits(v.get("value"), ch_type)] or [{"value": None, "weight": 1, "default": True}]
        total = sum(float(v.get("weight", 1)) for v in values) or 1.0
        r, acc, arms = _u(seeds.next()), 0.0, []
        for v in values[:-1]:
            acc += float(v.get("weight", 1)) / total
            arms.append(f"{r} < {acc:.6f}, {value_expr(v['value'], ch_type)}")
        last = f"defaultValueOfTypeName({quote(ch_type)})" if values[-1].get("default") else value_expr(values[-1]["value"], ch_type)
        expr = f"multiIf({', '.join(arms)}, {last})" if arms else last
    elif kind in ("int", "float"):
        lo, hi = float(col.get("min", 0)), float(col.get("max", 1000))
        span = max(hi - lo, 1.0)
        u = _u(seeds.next())
        if col.get("distribution") == "skewed":
            u = f"pow({u}, 4)"
        expr = f"({lo} + {u} * {span})"
        if kind == "int":
            expr = f"toInt64(floor({expr}))"
    elif kind == "timestamp":
        ts = f"(now() - toIntervalSecond(toUInt32(floor({seconds_back(col, seeds)}))))"
        epoch = col.get("epoch") or "s"
        bt = base_type(et)
        if bt.startswith("Float") or INT_TYPE.match(bt):
            # the column stores a time as a number since the epoch: seconds, or the unit the statements read it in
            expr = {"ms": f"toUnixTimestamp64Milli(toDateTime64({ts}, 3))", "us": f"toUnixTimestamp64Micro(toDateTime64({ts}, 6))",
                    "ns": f"toUnixTimestamp64Nano(toDateTime64({ts}, 9))"}.get(epoch, f"toUnixTimestamp({ts})")
        elif bt.startswith("Date") and not bt.startswith("DateTime"):
            expr = f"toDate({ts})"
        else:
            expr = ts
    elif kind == "text":
        expr, vocab = text_expr(col, ch_type, seeds, realism, scale, filler=filler)
        if vocab and used is not None:
            used.append("vocabulary")
    elif kind == "constant":
        expr = value_expr(col.get("value"), ch_type) if value_fits(col.get("value"), ch_type) else f"defaultValueOfTypeName({quote(ch_type)})"
    elif kind == "expr":
        if not col.get("sql"):
            raise ProfileError(f"{name}: kind 'expr' needs 'sql'")
        expr = f"({col['sql']})"
    else:
        raise ProfileError(f"{name}: unknown generator kind '{kind}'")
    labels = enum_labels(et)
    if labels and kind != "expr" and not (kind in ("constant", "categorical") and all(
            str(v) in labels for v in ([col.get("value")] if kind == "constant" else [x.get("value") for x in col.get("values") or []]))):
        # an Enum column takes only its labels: an identifier, a text or a value it does not list fails the whole load
        # ("Unknown element 'x' for enum"). The values are drawn from the declared labels, as many as `distinct` allows.
        spread = min(int(col.get("distinct") or len(labels)), len(labels)) if kind == "key" else len(labels)
        pick = _index(col, seeds, spread) if kind == "key" else f"({_h(seeds.next())} % {len(labels)})"
        expr = f"arrayElement([{', '.join(quote(x) for x in labels)}], toUInt64({pick}) + 1)"
        kind = "enum"
    if kind not in ("expr", "constant", "categorical", "int", "float", "enum") and base_type(et) in ("Bool", "Boolean"):
        # an identifier `name_2`, a text or a time cast to Bool fails the whole load ("Cannot parse boolean value")
        pick = _index(col, seeds, 2) if kind == "key" else f"({_h(seeds.next())} % 2)"
        expr = f"toBool(toUInt64({pick}) % 2)"
        kind = "bool"
    if kind not in ("expr", "constant", "categorical"):
        expr = into_type(expr, ch_type)          # a scalar for an Array, Map or JSON column becomes one element of it
    expr = fit_value(expr, ch_type, kind)

    pinned = [p for p in (col.get("pinned") or []) if float(p.get("share", 0)) > 0 and value_fits(p.get("value"), ch_type)]
    if pinned:
        r, acc, arms = _u(seeds.next()), 0.0, []
        for p in pinned:
            acc += float(p["share"])
            arms.append(f"{r} < {acc:.6f}, CAST({value_expr(p['value'], ch_type)} AS {ch_type})")
        expr = f"multiIf({', '.join(arms)}, CAST({expr} AS {ch_type}))"
    nulls = float(col.get("null_fraction") or 0)
    if nulls > 0 and ch_type.startswith(("Nullable", "LowCardinality(Nullable")):
        expr = f"if({_u(seeds.next())} < {nulls:.6f}, NULL, {expr})"
    return f"CAST({expr} AS {ch_type})"


def fit_value(expr: str, ch_type: str, kind: str = "") -> str:
    """A generated scalar kept inside what the column's type holds: a FixedString(N) gets its first N bytes (a uuid,
    an identifier `name_123` or profile-length text is longer than a two-letter code column), a Decimal(P, S) number is
    held within its precision ("Decimal math overflow" otherwise). Containers keep their own element rules."""
    bt = base_type(ch_type)
    n = fixed_length(bt)
    if n is not None:
        return f"substring(toString({expr}), 1, {n})"
    bound = decimal_bound(bt)
    if bound is not None and kind in ("int", "float", "unique", "key", "timestamp"):
        return f"least(greatest(toFloat64({expr}), {-bound!r}), {bound!r})"
    return expr


def _inner(ch_type: str) -> list[str]:
    """The type arguments of Array(T) or Map(K, V), split at the top-level commas."""
    body = ch_type[ch_type.index("(") + 1:ch_type.rindex(")")]
    parts, depth, cur = [], 0, ""
    for ch in body:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return parts + [cur.strip()]


def element_type(ch_type: str) -> str:
    """The type one generated scalar has inside a container column: an Array's item, a Map's value (nested containers
    to their innermost scalar), else the column's own type."""
    bt = base_type(ch_type)
    if bt.startswith("Array("):
        return element_type(_inner(bt)[0])
    if bt.startswith("Map("):
        return element_type(", ".join(_inner(bt)[1:]))
    return ch_type


def into_type(expr: str, ch_type: str) -> str:
    """A generated scalar as a value of a container column: one element of an Array, one entry of a Map, one string
    in a JSON object. CAST alone can not do it: `CAST('abc' AS Array(String))` is "Array does not start with '['"."""
    bt = base_type(ch_type)
    if bt.startswith("Array("):
        return f"[{into_type(expr, _inner(bt)[0])}]"
    if bt.startswith("Map("):
        key, value = _inner(bt)[0], ", ".join(_inner(bt)[1:])
        return f"map(CAST('v' AS {key}), CAST({into_type(expr, value)} AS {value}))"
    if bt.startswith("JSON"):
        return f"concat('{{\"v\":\"', replaceRegexpAll(toString({expr}), '[\"\\\\\\\\]', ' '), '\"}}')"
    return expr


def value_expr(value, ch_type: str) -> str:
    """A profile value (a categorical or pinned value, a constant, a fixture value) as an expression of the column's type.

    Profile values are text. For an Array or a Map column the text is read as the list or the object it spells
    (JSON, or the single-quoted form ClickHouse prints) and written as a literal: `CAST('{...}' AS Map(String, String))`
    is "Unsupported types to CAST AS Map". Text that spells neither becomes one element, or an empty Map."""
    bt = base_type(ch_type)
    if value is None or not bt.startswith(("Array(", "Map(")):
        return literal(value, ch_type)
    parsed = value if isinstance(value, (list, dict)) else _parse_container(str(value))
    if bt.startswith("Array("):
        inner = _inner(bt)[0]
        items = parsed if isinstance(parsed, list) else ([] if str(value).strip() in ("", "[]") else [value])
        return "[" + ", ".join(f"CAST({value_expr(x, inner)} AS {inner})" for x in items) + "]"
    key, val = _inner(bt)[0], ", ".join(_inner(bt)[1:])
    pairs = parsed.items() if isinstance(parsed, dict) else []
    args = ", ".join(f"CAST({quote(k)} AS {key}), CAST({value_expr(v, val)} AS {val})" for k, v in pairs)
    return f"CAST(map({args}) AS {bt})"


def _parse_container(text: str):
    import ast
    import json
    for read in (json.loads, ast.literal_eval):
        try:
            got = read(text)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            continue
        if isinstance(got, (list, dict)):
            return got
    return None


# Test data that can show pruning: at most this share of a table's rows carries the statements' fixtures (every fixture
# of a group together), so at least the rest lies outside every observed equality filter (`[bench] fixtures_max_share`).
# It was 0.9: forty statements on ten tables then left a tenant's rows nine tenths of every table.
FIXTURES_MAX_SHARE = 0.5
# a generated time column spans at least this many days (`[bench] time_span_min_days`), so a statement's time window
# (a day, a week, a month) holds part of the table and an index or a partition on the time can read less; 0 = as profiled
TIME_SPAN_MIN_DAYS = 120.0


def widen_times(profile: dict, min_days: float | None = None) -> tuple[dict, list[str]]:
    """The profile with every generated `timestamp` column (an even or skewed spread, not a real age layout `by_age`)
    spanning at least `min_days`: rows then lie before each statement's window as well as inside it. A copy; notes say
    what moved. The fixtures' shares (target_shares) are worked out after this, on the wider span."""
    days = TIME_SPAN_MIN_DAYS if min_days is None else float(min_days)
    if days <= 0:
        return profile, []
    import copy as _copy
    out, notes = _copy.deepcopy(profile), []
    for t in out.get("tables") or []:
        for c in t.get("columns") or []:
            if c.get("kind") != "timestamp" or (c.get("by_age") or {}).get("shares"):
                continue
            was = float(c.get("days_back", 30) or 30)
            if was < days:
                c["days_back"] = days
                notes.append(f"{t.get('name')}.{c.get('name')}: spread over {days:g} days (was {was:g}), so rows lie outside a statement's window")
    return out, notes


def place_fixtures(tables: list[dict], cap: float | None = None) -> dict[str, dict]:
    """Give every fixture id the same slice of row numbers in every table.

    Returns id -> {start, width, offset, min_rows}: rows whose hash falls in [start, start + share)
    carry the fixture, plus the `min_rows` rows from `offset`, so a combination exists even in a
    small table. Because the slice depends only on the row number, a fixture's rows in one table
    are the same row numbers as in another, and keys derived from `number` join."""
    width: dict[str, float] = {}
    least: dict[str, int] = {}
    top = min(max(float(FIXTURES_MAX_SHARE if cap is None else cap), 0.01), 0.99)
    for t in tables:
        for f in t.get("fixtures") or []:
            fid = str(f.get("id") or "")
            if not fid:
                continue
            width[fid] = max(width.get(fid, 0.0), min(max(float(f.get("share") or 0), 0.0), 0.5, top))
            least[fid] = max(least.get(fid, 0), min(max(int(f.get("min_rows") or 1), 1), 10_000))
    # Fixtures that share no table (directly or through another fixture) never meet on a row: each such group has the
    # row numbers to itself. One space for all of them made forty statements on ten tables share 0.9 of every table.
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for k, t in enumerate(tables):
        ids = [str(f.get("id") or "") for f in t.get("fixtures") or [] if f.get("id")]
        for fid in ids:
            find(fid)
        for fid in ids[1:]:
            parent[find(fid)] = find(ids[0])
    groups: dict[str, list[str]] = {}
    for fid in sorted(width):
        groups.setdefault(find(fid), []).append(fid)
    out = {}
    for members in groups.values():
        # The slices of a group may hold 0.9 of the rows together. When its fixtures want more (many statements on one
        # table, each with the rows of its tenant), the typical runs keep theirs first and the heavy runs (`~heavy`,
        # production's 99th percentile) share what is left: a heavy run that wants half the table must not shrink every
        # typical run's rows.
        heavy = {f for f in members if f.endswith("~heavy")}
        typical = sum(width[f] for f in members if f not in heavy)
        rest = sum(width[f] for f in members if f in heavy)
        if typical + rest <= top:
            scales = (1.0, 1.0)
        elif typical <= top:
            scales = (1.0, (top - typical) / rest if rest else 1.0)
        else:
            scales = (top / typical, 0.0)
        start, offset = 0.0, 0
        for fid in members:
            w = width[fid] * scales[fid in heavy]
            out[fid] = {"start": start, "width": w, "offset": offset, "min_rows": least[fid]}
            start += w
            offset += least[fid]
    return out


FIXTURE_SLOTS = 10_000_000


def _fixture_conditions(fixtures: list[dict], placed: dict[str, dict]) -> list[tuple[str, dict]]:
    """(condition, {column: value}) per fixture. The guaranteed rows are tested first, so they win over a hash slice."""
    sure, sliced = [], []
    for f in fixtures or []:
        slot = placed.get(str(f.get("id") or ""))
        values = {v["column"]: v["value"] for v in f.get("values") or [] if v.get("column")}
        if not slot or not values:
            continue
        sure.append((f"(number >= {slot['offset']} AND number < {slot['offset'] + slot['min_rows']})", values))
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        if b > a:
            sliced.append((f"(sipHash64(number) % {FIXTURE_SLOTS} >= {a} AND sipHash64(number) % {FIXTURE_SLOTS} < {b})", values))
    return sure + sliced


def _size_scale(name: str, fixtures: list[dict], placed: dict[str, dict]) -> str:
    """An expression that is a fixture's size factor for this column on that fixture's rows and 1 elsewhere, or ""."""
    arms = []
    for f in fixtures or []:
        factor = next((float(s.get("factor") or 0) for s in f.get("size_factors") or [] if s.get("column") == name), 0.0)
        slot = placed.get(str(f.get("id") or ""))
        if factor <= 0 or factor == 1 or not slot:
            continue
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        cond = f"(number >= {slot['offset']} AND number < {slot['offset'] + slot['min_rows']})"
        if b > a:
            cond = f"({cond} OR (sipHash64(number) % {FIXTURE_SLOTS} >= {a} AND sipHash64(number) % {FIXTURE_SLOTS} < {b}))"
        arms.append(f"{cond}, {factor:.4f}")
    return f"multiIf({', '.join(arms)}, 1)" if arms else ""


def age_scale(col: dict, types: dict[str, str], generated: set[str]) -> str:
    """An expression that is the column's size factor for the age of the row (sizes.py, `width_by_age`), or "".

    The age is read from the time column of the same generated row (its alias in the SELECT), in the partition's
    periods before now, so the rows of the newest partitions get the real width of the newest partitions."""
    factors = sizes.age_factors(col)
    by_age = col.get("width_by_age") or {}
    when = by_age.get("column")
    if not factors or when not in types or when not in generated:
        return ""
    moment = f"toDateTime({ident(when)})" if base_type(types[when]).startswith("Date") else f"toDateTime(toInt64({ident(when)}))"
    back = f"dateDiff('{by_age['unit']}', {moment}, now())"
    arms = [f"{back} <= {int(up_to)}, {factor:.4f}" for up_to, factor in factors[:-1] if up_to is not None]
    return f"multiIf({', '.join(arms)}, {factors[-1][1]:.4f})" if arms else ""


def _scale(col: dict, types: dict[str, str], generated: set[str], fixtures: list[dict], placed: dict[str, dict], realism: tuple) -> str:
    """Everything that multiplies a text column's size per row: a fixture's heavier rows, and the row's age."""
    parts = [_size_scale(col["name"], fixtures, placed), age_scale(col, types, generated) if "sizes" in realism else ""]
    parts = [p for p in parts if p]
    return " * ".join(f"({p})" for p in parts) if len(parts) > 1 else "".join(parts)


def enum_labels(ch_type: str) -> list[str]:
    """The labels of an Enum8 / Enum16 type (`Enum8('a' = 1, 'b' = 2)`), in declared order; [] for any other type."""
    m = re.match(r"\s*Enum(?:8|16)?\((.*)\)\s*$", base_type(ch_type or ""), re.S)
    if not m:
        return []
    return [x.replace("\\'", "'") for x in re.findall(r"'((?:[^'\\]|\\.)*)'\s*(?:=|,|$)", m.group(1))]


def _enum_ok(value, ch_type: str) -> bool:
    """False for a value an Enum column does not list (ClickHouse refuses the whole load for it): that fixture arm is
    left out and the table still builds."""
    m = re.search(r"\bEnum(?:8|16)?\((.*)\)", ch_type or "")
    if not m or value is None:
        return True
    labels = {x.replace("\\'", "'") for x in re.findall(r"'((?:[^'\\]|\\.)*)'\s*=", m.group(1))}
    return not labels or str(value) in labels or (isinstance(value, int) and not isinstance(value, bool))


def _with_fixtures(expr: str, name: str, ch_type: str, conditions: list[tuple[str, dict]]) -> str:
    arms = [f"{cond}, CAST({value_expr(values[name], ch_type)} AS {ch_type})" for cond, values in conditions
            if name in values and value_fits(values[name], ch_type)]
    return f"multiIf({', '.join(arms)}, {expr})" if arms else expr


def nested_groups(types: dict[str, str]) -> dict[str, list[str]]:
    """The Nested structures of a table: structure name -> its array columns, in table order.

    ClickHouse stores `n Nested(a T, b U)` as the columns `n.a Array(T)` and `n.b Array(U)`, and refuses a row whose
    arrays differ in length ("Elements 'n.a' and 'n.b' of Nested data structure 'n' (Array columns) have different array
    sizes"). Two or more Array columns that share the part of their name before the first dot are taken as one."""
    out: dict[str, list[str]] = {}
    for name, t in types.items():
        if "." in name and base_type(t).startswith("Array("):
            out.setdefault(name.split(".", 1)[0], []).append(name)
    return {k: v for k, v in out.items() if len(v) > 1}


def insert_statements(table: str, rows: int, columns: list[dict], types: dict[str, str], batches: int = 4,
                      max_batch: int = 5_000_000, fixtures: list[dict] | None = None,
                      placed: dict[str, dict] | None = None, realism: tuple = REALISM,
                      relations: list[dict] | None = None, insert_block_bytes: int = INSERT_BLOCK_BYTES,
                      filler: set[str] | None = None) -> list[str]:
    """INSERT statements that load `rows` rows in several batches, so the table has several parts.

    `relations`: this table's relations, resolved against the loaded parents (see _relation_layer).
    `insert_block_bytes`: what one inserted block may hold for wide rows (block_settings)."""
    known = [c for c in columns if c["name"] in types]
    if not known:
        raise ProfileError(f"{table}: none of the profiled columns exist in the table")
    conditions = _fixture_conditions(fixtures or [], placed or {})
    named = {c["name"] for c in known}
    extra = sorted({n for _, values in conditions for n in values if n in types and n not in named})
    profiled = named | set(extra)
    relations = [{**r, "always": r["column"] not in profiled} for r in relations or []
                 if r["column"] in types and all(c in types for c, _ in r.get("same") or [])]
    # a relation's columns are written even when nobody described them: they take the parent's values
    extra += sorted({n for r in relations for n in [r["column"]] + [c for c, _ in r.get("same") or []] if n not in profiled})
    # the arrays of one Nested structure must have one length per row: every member of a structure one of them is
    # written for is written, each resized to the length of the first one written (nested_groups)
    groups = nested_groups(types)
    written = [c["name"] for c in known] + extra
    leaders: dict[str, str] = {}
    for members in groups.values():
        present = [n for n in written if n in members]
        if not present:
            continue
        for n in members:
            if n != present[0]:
                leaders[n] = present[0]
        extra += [n for n in members if n not in written]
    batches = max(batches, math.ceil(rows / max_batch), 1)
    size = math.ceil(rows / batches)
    # Wide rows are generated in small blocks: a default block of 65,536 rows of 40 kB each is 2.6 GB in one allocation.
    row_bytes = sum((sizes.mean_bytes(c) or 0) for c in known if c.get("kind") == "text") if "sizes" in realism else 0
    heaviest = max((float(s.get("factor") or 1) for f in fixtures or [] for s in f.get("size_factors") or []), default=1.0)
    row_bytes *= max(heaviest, 1.0)
    # the time columns this INSERT writes: a text column whose size follows the row's age reads its age from one of them
    # (an `expr` column of a date type is a time too: the profile often writes the partition's time column as an expression)
    timed = {c["name"] for c in known if c.get("kind") == "timestamp" or (c.get("kind") == "expr" and base_type(types[c["name"]]).startswith("Date"))}
    if "sizes" in realism:
        row_bytes *= max((f for c in known if c.get("kind") == "text" for _, f in sizes.age_factors(c)), default=1.0)
    sized = block_settings(row_bytes, insert_block_bytes)
    block = (" SETTINGS " + ", ".join(f"{k} = {v}" for k, v in sized.items())) if sized else ""
    out, offset = [], 0
    while offset < rows:
        n = min(size, rows - offset)
        seeds = _Seeds(1000)          # the same seeds in every batch: a value depends on the row number, not on the batch
        used: list = []
        values = {c["name"]: _with_fixtures(column_expr(c, types[c["name"]], seeds, realism, _scale(c, types, timed, fixtures or [], placed or {}, realism), used,
                                                        filler=c["name"] in (filler or ())),
                                            c["name"], types[c["name"]], conditions) for c in known}
        # a fixture column the profile did not describe still has to be written
        values.update({x: _with_fixtures("defaultValueOfTypeName(" + quote(types[x]) + ")", x, types[x], conditions) for x in extra})
        for member, leader in leaders.items():
            # the alias of the structure's first array, read in the same SELECT: one length for every array of the row
            values[member] = f"CAST(arrayResize({values[member]}, length({ident(leader)})) AS {types[member]})"
        names = [c["name"] for c in known] + extra
        exprs = [f"{values[x]} AS {ident(x)}" for x in names]
        cols = ", ".join(ident(x) for x in names)
        vocabulary = (f"WITH [{', '.join(quote(f) for f in FRAGMENTS)}] AS {FRAG}, [{', '.join(str(len(f.encode())) for f in FRAGMENTS)}] "
                      f"AS {FRAG_LENS} ") if used else ""
        if not relations:
            out.append(f"INSERT INTO {ident(table)} ({cols}) {vocabulary}SELECT {', '.join(exprs)} FROM numbers({offset}, {n}){block}")
        else:
            rows_sql = f"{vocabulary}SELECT number, {', '.join(exprs)} FROM numbers({offset}, {n})"
            for i, rel in enumerate(relations):
                rows_sql = _relation_layer(rows_sql, names, types, rel, RELATION_SEED + i, i)
            out.append(f"INSERT INTO {ident(table)} ({cols}) SELECT {cols} FROM ({rows_sql}){block}")
        offset += n
    return out


RELATION_SEED = 9100


def key_cast(text: str, ch_type: str) -> str:
    """A parent's key (text, as the lookup tables hold it) as the child column's type. The parent's key column can have
    another type than the child's (an identifier `id_1` where the child holds a UUID, text where it holds a number): a
    plain CAST fails the whole load ("Cannot parse uuid"). A key that does not read as the child's type becomes the
    value derived from it (the same one for the same key), so the table builds; the relation check counts such rows."""
    bt = base_type(element_type(ch_type))
    if bt == "UUID":
        value = f"ifNull(toUUIDOrNull({text}), reinterpretAsUUID(MD5({text})))"
    elif re.match(r"^U?Int\d+$", bt):
        value = f"ifNull(toInt64OrNull({text}), toInt64(cityHash64({text}) % 32767))"
    elif bt.startswith(("Float", "Decimal")):
        value = f"ifNull(toFloat64OrNull({text}), toFloat64(cityHash64({text}) % 32767))"
    elif fixed_length(bt) is not None:
        value = f"substring({text}, 1, {fixed_length(bt)})"
    else:
        value = text
    return f"CAST({value} AS {ch_type})"


def as_text(expr: str) -> str:
    """Any scalar as a String key, NULL as '': what the relation lookup tables are keyed by."""
    return f"ifNull(CAST({expr} AS Nullable(String)), '')"


def _relation_layer(inner: str, names: list[str], types: dict[str, str], rel: dict, seed: int, n: int) -> str:
    """One relation applied to the rows of `inner` (relations.py says what is kept and what is chosen).

    `rel`: {column, group, same: [(child column, lookup column)], tables: {k, a, g, n}, total, skewed, always}. The four
    are Join-engine tables of the parent's keys as text: `k` key -> (one, x, d1..), `a` row number -> key,
    `g` (x, row number within x) -> key, `n` x -> how many keys. `x` is the first shared column."""
    fk, group, t = rel["column"], rel.get("group"), rel["tables"]
    qk, qx, qh = f"codecop_k{n}", f"codecop_x{n}", f"codecop_h{n}"

    def ordinal(count: str) -> str:
        if not rel.get("skewed"):
            return f"({qh} % {count})"
        u = f"(({qh} % 1000000007) / 1000000007)"
        # both arguments Float64: `count() AS n` of a Join table is UInt64, and `n - 1` is Int64, which least() refuses beside
        # a Float64 ("Illegal types Float64 and Int64 of arguments of function least" on a Join table)
        return f"toUInt64(greatest(least(floor(exp({u} * log(toFloat64({count})))) - 1, toFloat64({count}) - 1), 0))"

    known = f"joinGet('{t['k']}', 'one', {qk}) = 1"
    any_ = f"joinGet('{t['a']}', 'k', {ordinal(f'toUInt64({int(rel['total'])})')})"
    if group:
        count = f"joinGet('{t['n']}', 'n', {qx})"
        key = (f"multiIf({known} AND joinGet('{t['k']}', 'x', {qk}) = {qx}, {qk}, {count} > 0, "
               f"joinGet('{t['g']}', 'k', {qx}, {ordinal(f'greatest({count}, 1)')}), {known}, {qk}, {any_})")
    else:
        key = f"if({known}, {qk}, {any_})"
    chosen = f"codecop_c{n}"

    def kept(name: str, value: str) -> str:
        """NULL keys stay NULL and keep their own shared values, unless the key was never generated (`always`)."""
        typed = key_cast(value, types[name])
        return typed if rel.get("always") else f"if(isNull({ident(fk)}), {ident(name)}, {typed})"

    replaced = {fk: kept(fk, chosen)}
    for child, lookup in rel.get("same") or []:
        replaced[child] = kept(child, f"joinGet('{t['k']}', '{lookup}', {chosen})")
    select = ", ".join(f"{replaced[c]} AS {ident(c)}" if c in replaced else ident(c) for c in names)
    aliases = f"{as_text(ident(fk))} AS {qk}, cityHash64(number, {seed}) AS {qh}" + (f", {as_text(ident(group))} AS {qx}" if group else "")
    # three levels: the row with its lookup keys, the parent chosen for it, the columns that follow the parent.
    # The inner columns are renamed on the way out, so an alias never shadows the column it is computed from.
    renamed = ", ".join(f"{ident(c)} AS {ident(c)}" for c in names)
    return (f"SELECT number, {select} FROM (SELECT number, {renamed}, {key} AS {chosen} FROM "
            f"(SELECT number, {renamed}, {aliases} FROM ({inner})))")
