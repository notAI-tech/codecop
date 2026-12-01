"""Parts that hold time ranges, as real MergeTree parts do.

A real table is written over time. Every insert makes a small part of the rows that just arrived, and merges join
neighbouring parts into larger ones, so each part of a partition holds a contiguous range of time: one or a few large
merged parts for the older part of the partition, small recent parts at its head. A query with a time window then
selects only the parts whose range meets the window (min-max pruning on the partition key, and the primary key when
the time column is in it).

A generated table used to have parts that each held rows of every time of their partition, so a six-hour window
selected every part of the partition: eleven where production selects one or two, and the rows of all of them.

Here a table whose partition key (or, failing that, whose sorting key and the queries' filters) depends on a time
column gets parts that each cover one range of that column (engines/clickhouse.py, `_load_time_ranged`):

  how many parts    the real count of the partition of the same age, when the pull has parts per partition
                    (facts.part_layout); else the table's real average; else the stated default
  how large         the real rows of each part are not in the pull. The stated default shape: the oldest part is the
                    largest and each newer part covers `ratio` times the time of the one before it (a geometric
                    series), so ratio 0.5 gives one large merged part, a few medium ones and small recent ones; 1.0
                    gives equal parts. Setting `part_size_ratio` under [bench], default DEFAULT_RATIO; a profile table
                    may state its own (`part_shape: {ratio}`), and the fit changes it (fidelity.part_corrections).
  what range        the shares are of the time between the partition's earliest and latest generated row, so the
                    parts' ranges are contiguous and do not overlap; rows with no time (NULL) go to the oldest part.
  duplicate rows    on a deduplicating table (ReplacingMergeTree and the like) a newer version of a row is written
                    later than the row: the versions of a share of each part's rows are written with the next newer
                    part of the same partition, so that part's range reaches back over the older one's, as a late
                    re-ingested version does in production. The newest part's rows have no newer version yet, and a
                    partition of one part (fully merged) holds none.

The row values are the generator's own; only how they are cut into parts changes.
"""

from __future__ import annotations

import re

DEFAULT_RATIO = 0.5
MIN_RATIO, MAX_RATIO = 0.02, 1.0
TIME_TYPE = re.compile(r"^(?:Nullable\()?(?:LowCardinality\()?(Date|Date32|DateTime|DateTime64)\b")


def is_time(ch_type: str) -> bool:
    return bool(TIME_TYPE.match(ch_type.strip()))


def _names(expr: str) -> list[str]:
    """Identifiers of an expression, in order (backquotes removed)."""
    return [m.group(1) or m.group(2) for m in re.finditer(r"`([^`]+)`|\b([A-Za-z_]\w*)\b", expr or "")]


def time_column(partition_key: str, sorting_key: str, types: dict[str, str], filtered: set[str] | None = None) -> tuple[str, str] | None:
    """(column, basis): the time column the table's parts are cut by, or None.

    The first Date/DateTime column of the partition key (basis "partition key"): min-max pruning of parts reads it.
    Else the first one of the sorting key that a query filters on (basis "sorting key"): the primary key then prunes
    the parts whose granules all fall outside the window. A time column only the queries filter on does not decide
    which part a row is in, in production either, so it is not used."""
    for col in _names(partition_key):
        if col in types and is_time(types[col]):
            return col, "partition key"
    for col in _names(sorting_key):
        if col in types and is_time(types[col]) and (filtered is None or col in filtered):
            return col, "sorting key"
    return None


def clamp_ratio(ratio) -> float:
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        return DEFAULT_RATIO
    return min(max(r, MIN_RATIO), MAX_RATIO) if r == r else DEFAULT_RATIO


def shares(k: int, ratio: float) -> list[float]:
    """The share of the partition's time each of its k parts covers, oldest first: geometric with `ratio`."""
    k = max(int(k), 1)
    r = clamp_ratio(ratio)
    raw = [r ** j for j in range(k)]
    total = sum(raw)
    return [x / total for x in raw]


def boundaries(lo: int, hi: int, k: int, ratio: float) -> list[int]:
    """The k - 1 inner boundaries (same unit as lo and hi) between k parts covering [lo, hi], oldest first. A part is
    [b[j-1], b[j]); the first starts at minus infinity and the last ends at plus infinity. Boundaries that fall on
    the same value are merged, so a partition whose rows all share one time gets fewer parts."""
    out, acc = [], 0.0
    span = max(int(hi) - int(lo), 0)
    for s in shares(k, ratio)[:-1]:
        acc += s
        b = int(lo) + int(round(span * acc))
        if b > int(lo) and (not out or b > out[-1]) and b <= int(hi):
            out.append(b)
    return out


def step(ratio: float, too_many: bool) -> float:
    """The next ratio for the fit: towards even parts when the sandbox selects too many parts (a recent window then
    meets fewer small parts at the head), towards more skew when it selects too few."""
    r = clamp_ratio(ratio)
    return clamp_ratio(r ** 0.5 if too_many else r ** 2)
