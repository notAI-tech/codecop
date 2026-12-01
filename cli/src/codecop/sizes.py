"""How big a column's values are, and what they are made of.

A profile column may say, beside its generator kind:

  content         what the value is: one of CONTENT_KINDS (a uuid, an email, a JSON tool call, a model response, ...)
  typical_bytes   the size of an ordinary value (the median)
  large_bytes     the size of a large value (about the 99th percentile)
  mean_bytes      the mean size. Set from the real catalog when one was read; otherwise derived.
  compress_ratio  uncompressed / compressed, from the real catalog when one was read
  size_basis, size_confidence, size_evidence    where the sizes came from ("agent estimate", "real catalog",
                  "real catalog, per partition", "fitted to real workload")
  width_by_age    the mean size by the age of the row, from the real catalog's partitions (see below)

Sizes follow a log-normal distribution: most values near `typical_bytes`, a long tail up to `large_bytes` and a little
beyond. That is what payload columns look like in practice, and the tail is what makes a mean several times the median.
Both data generators (datagen.py, datagen_postgres.py) and the sandbox's disk estimate read the model from here.

Why it matters beyond bytes read: ClickHouse cuts a granule at 8,192 rows or 10 MB of uncompressed data, whichever
comes first. A table of 40 kB rows has granules of about 250 rows, so a key lookup reads hundreds of rows where the same
lookup on narrow generated rows reads 8,192 per granule.
"""

from __future__ import annotations

import math
from datetime import date

CONTENT_KINDS = ("id", "uuid", "hash", "email", "url", "name", "enum", "json", "tool_call", "llm_messages", "llm_response", "text",
                 "html", "code", "base64", "ciphertext", "user_agent", "ip", "path", "other")
JSONISH = ("json", "tool_call")
MESSAGES = ("llm_messages", "llm_response")
INCOMPRESSIBLE = ("base64", "ciphertext", "hash")
PAYLOADS = JSONISH + MESSAGES + ("text", "html", "code", "base64", "ciphertext")
# uncompressed / compressed, when nothing was measured: what such content does under LZ4 or ZSTD(1) in practice
DEFAULT_RATIO = {"json": 4.0, "tool_call": 4.0, "llm_messages": 3.5, "llm_response": 3.5, "text": 3.0, "html": 5.0, "code": 4.0,
                 "base64": 1.3, "ciphertext": 1.1, "hash": 1.5}
Z_CAP = 3.0                 # the tail is cut at three standard deviations, so one value can not be gigabytes
P99_Z = 2.326
MAX_SIGMA = 2.0
DEFAULT_SIGMA = 1.0         # a payload column with only a mean: a large value is about ten times an ordinary one
MAX_VALUE_BYTES = 8_000_000
SIZE_FIELDS = ("content", "typical_bytes", "large_bytes", "mean_bytes", "compress_ratio", "size_basis", "size_confidence", "size_evidence",
               "size_estimate", "width_by_age")


def _capped_mean_factor(sigma: float) -> float:
    """E[exp(sigma * min(Z, Z_CAP))] for a standard normal Z: the mean of the capped log-normal over its median."""
    if sigma <= 0:
        return 1.0
    steps, lo = 2000, -8.0
    width = (Z_CAP - lo) / steps
    total = 0.0
    for i in range(steps):
        z = lo + (i + 0.5) * width
        total += math.exp(sigma * z - z * z / 2) * width
    total /= math.sqrt(2 * math.pi)
    tail = 0.5 * math.erfc(Z_CAP / math.sqrt(2))
    return total + tail * math.exp(sigma * Z_CAP)


def size_model(col: dict) -> dict | None:
    """{median, sigma, mean} in bytes for a column that states a size, else None (the generator's own default applies).

    A real mean (`mean_bytes`) wins: the spread still comes from the agent's typical and large sizes when it gave both,
    and the median is moved so that the mean is the measured one."""
    typical, large, mean = (float(col.get(k) or 0) for k in ("typical_bytes", "large_bytes", "mean_bytes"))
    if typical <= 0 and mean <= 0:
        return None
    nulls = min(max(float(col.get("null_fraction") or 0), 0.0), 0.95)
    mean /= 1 - nulls           # a measured mean is over all rows; the rows that hold a value are that much larger
    if typical > 0 and large > typical:
        sigma = min(math.log(large / typical) / P99_Z, MAX_SIGMA)
    elif typical > 0 and mean <= 0:
        sigma = 0.0
    else:
        sigma = DEFAULT_SIGMA if col.get("content") in PAYLOADS or mean >= 200 else 0.3
    factor = _capped_mean_factor(sigma)
    if mean > 0:
        median = mean / factor
    else:
        median, mean = typical, typical * factor
    return {"median": max(median, 1.0), "sigma": sigma, "mean": max(mean, 1.0)}


def mean_bytes(col: dict) -> float | None:
    """The column's mean size over all rows, NULL rows included (what a catalog reports and what a disk estimate needs)."""
    m = size_model(col)
    if not m:
        return None
    return m["mean"] * (1 - min(max(float(col.get("null_fraction") or 0), 0.0), 0.95))


def compress_ratio(col: dict) -> float:
    if col.get("compress_ratio"):
        return max(float(col["compress_ratio"]), 1.0)
    return DEFAULT_RATIO.get(col.get("content") or "", 3.0 if col.get("content") else 1.2)


# ---- sizes that change with the age of a row --------------------------------
# A table average hides that recent rows are often heavier (or lighter) than old ones: payloads grow with a product.
# The real catalog gives each column's bytes per partition; when the partitions are periods of time, a column may say
#
#   width_by_age   {unit, column, bands: [{up_to, mean_bytes, rows, partitions}]}
#
# `unit` is the partition's period (day, week, month, year), `column` the time column the table is partitioned on, and
# a band holds the rows whose time is at most `up_to` periods before now (0 = the current period; null = everything
# older). The generator then writes each band's rows at that band's mean instead of the table's (datagen.age_scale).
AGE_UNITS = ("day", "week", "month", "year")
WIDTH_BANDS = 12            # bands a column may have (setting width_bands under [profile]); the oldest takes the rest
BAND_TOLERANCE = 1.25       # neighbouring partitions whose widths are within this factor share a band (width_band_tolerance)
BAND_MATTERS = 1.2          # a column gets bands only when one of them is this far from the column's mean
REAL_PARTITIONS = "real catalog, per partition"


def partition_day(partition_id: str) -> date | None:
    """The first day of the period a partition id names: 2026, 202611, 20261127. None for an id that is not a period of
    time (a hash, a tenant). A tuple's id (`202611-3`) is read by its first part."""
    head = str(partition_id or "").split("-")[0]
    if not head.isdigit() or len(head) not in (4, 6, 8):
        return None
    year, month, day = int(head[:4]), int(head[4:6] or 1), int(head[6:8] or 1)
    if not 1971 <= year <= 2100:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def partition_unit(partition_ids: list[str]) -> str | None:
    """The period the partitions of a table are: by the form of their ids, and for full dates by the gaps between them.
    None when any id is not a period of time."""
    heads = [str(p).split("-")[0] for p in partition_ids]
    if not heads or any(partition_day(h) is None for h in heads) or len({len(h) for h in heads}) != 1:
        return None
    if len(heads[0]) != 8:
        return "year" if len(heads[0]) == 4 else "month"
    days = sorted({partition_day(h) for h in heads})
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    if gaps and min(gaps) >= 28 and all(d.day == 1 for d in days):
        return "month"
    if gaps and min(gaps) >= 7 and all(g % 7 == 0 for g in gaps):
        return "week"
    return "day"


def periods_back(unit: str, newest: date, day: date) -> int:
    """How many periods `day` is before `newest` (0 = the same period)."""
    if unit == "year":
        n = newest.year - day.year
    elif unit == "month":
        n = (newest.year - day.year) * 12 + newest.month - day.month
    else:
        n = (newest - day).days // (7 if unit == "week" else 1)
    return max(n, 0)


def age_bands(points: list[tuple[int, int, int]], max_bands: int = WIDTH_BANDS, tolerance: float = BAND_TOLERANCE) -> list[dict]:
    """Bands of similar width, newest first, from (periods back, rows, uncompressed bytes) per partition.

    Neighbouring partitions join a band while their width stays within `tolerance` of the band's; the last allowed band
    takes everything older. Partitions that report no size are not in `points`: their rows fall in the band of their age."""
    bands: list[dict] = []
    for back, rows, size in sorted(p for p in points if p[1] > 0 and p[2] > 0):
        width = size / rows
        last = bands[-1] if bands else None
        if last is not None and (len(bands) >= max(max_bands, 1)
                                 or max(width, last["bytes"] / last["rows"]) <= tolerance * min(width, last["bytes"] / last["rows"])):
            last.update(up_to=back, rows=last["rows"] + rows, bytes=last["bytes"] + size, partitions=last["partitions"] + 1)
        else:
            bands.append({"up_to": back, "rows": rows, "bytes": size, "partitions": 1})
    out = [{"up_to": b["up_to"], "mean_bytes": round(b["bytes"] / b["rows"], 1), "rows": b["rows"], "partitions": b["partitions"]} for b in bands]
    if out:
        out[-1]["up_to"] = None
    return out


def bands_matter(bands: list[dict], mean: float) -> bool:
    """Whether writing these bands would differ from writing the column's mean everywhere."""
    return bool(mean) and len(bands) > 1 and any(
        max(b["mean_bytes"], mean) > BAND_MATTERS * min(b["mean_bytes"], mean) for b in bands)


def age_factors(col: dict) -> list[tuple[int | None, float]]:
    """(up_to, factor) per band: the band's mean over the column's mean. Empty when the column has no usable bands."""
    by_age = col.get("width_by_age") or {}
    mean = mean_bytes(col)
    bands = [b for b in by_age.get("bands") or [] if float(b.get("mean_bytes") or 0) > 0]
    if not mean or len(bands) < 2 or by_age.get("unit") not in AGE_UNITS or not by_age.get("column"):
        return []
    return [(b.get("up_to"), round(float(b["mean_bytes"]) / mean, 4)) for b in bands]


def scaled(col: dict, factor: float) -> dict:
    """The column with every stated size multiplied (rows that are heavier or lighter than the table's average)."""
    out = dict(col)
    for k in ("typical_bytes", "large_bytes", "mean_bytes", "avg_len"):
        if out.get(k):
            out[k] = max(int(round(float(out[k]) * factor)), 1)
    return out
