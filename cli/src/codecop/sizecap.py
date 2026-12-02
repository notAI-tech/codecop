"""Table sizes by bytes as well as rows.

A table's generated size is its real row count up to `max_rows`, times the scale (bench.sandbox_rows). A table of wide
rows can then be gigabytes at the largest scale: loading it, its indexes and its statistics took most of a bench. Here a
table's rows are also capped by a byte budget, using the profile's row width:

- `max_table_bytes`: one table at the largest scale of the bench;
- `max_scale_bytes`: every table of the largest scale together (the large tables shrink by one common factor, the small
  ones stay whole, as bench.share_disk does for the disk).

The cap is applied to the table's full size, so every scale keeps its fraction of it: a table at scale 0.1 is a tenth of
the same table at scale 1, capped or not, and the growth between the two scales stays visible. A capped table says so
(`byte_capped` on its bench entry, a note on every statement that reads it): a ratio taken there is a ratio at that size,
and a plan that only changes beyond it is not seen.

Settings, under the bench table of codecop.toml (0 turns a cap off).
"""

from __future__ import annotations

DEFAULTS = {
    "max_table_bytes": 1_000_000_000,       # one table at the bench's largest scale, estimated from the profile's row width
    "max_scale_bytes": 4_000_000_000,       # every table of the largest scale together
}
SMALL_SHARE = 0.05      # a table under this share of the scale budget is left whole when the large ones shrink


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        v = (config or {}).get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = int(v)
    return out


def caps(tables: dict[str, dict], max_rows: int, largest: float, row_bytes: dict[str, float], settings: dict | None = None) -> dict[str, dict]:
    """table -> {max_rows, uncapped_rows, row_bytes, budget_bytes, basis} for every table the byte budget caps.

    `tables`: name -> its profile entry ({rows, ...}). `largest`: the largest scale of the bench. `row_bytes`: name ->
    the estimated bytes of one row. `max_rows` in the result replaces the bench's max_rows for that table, so that
    sandbox_rows(real, max_rows, largest) is at most the budget's rows."""
    cfg = settings_of(settings)
    per_table, per_scale = int(cfg["max_table_bytes"]), int(cfg["max_scale_bytes"])
    largest = max(float(largest or 1.0), 1e-9)
    full: dict[str, int] = {}
    width: dict[str, float] = {}
    for name, t in tables.items():
        rows = min(max(int(t.get("rows") or 0), 1), int(max_rows))
        full[name] = rows
        width[name] = max(float(row_bytes.get(name) or 0), 1.0)
    out: dict[str, dict] = {}
    allowed = dict(full)                    # rows at scale 1, after the caps
    if per_table:
        for name, rows in full.items():
            most = int(per_table / (width[name] * largest))
            if rows > most:
                allowed[name] = max(most, 1)
                out[name] = {"basis": "max_table_bytes", "budget_bytes": per_table}
    if per_scale:
        needs = {n: allowed[n] * width[n] * largest for n in allowed}
        total = sum(needs.values())
        if total > per_scale:
            small = {n for n, v in needs.items() if v <= per_scale * SMALL_SHARE}
            large_total = total - sum(needs[n] for n in small)
            factor = max((per_scale - sum(needs[n] for n in small)) / large_total, 0.0) if large_total else 1.0
            for n in needs:
                if n in small or factor >= 1.0:
                    continue
                allowed[n] = max(int(allowed[n] * factor), 1)
                out[n] = {"basis": "max_scale_bytes" if n not in out else "max_table_bytes and max_scale_bytes",
                          "budget_bytes": per_scale}
    for n, rec in out.items():
        rec.update(max_rows=allowed[n], uncapped_rows=int(full[n] * largest), capped_rows=int(allowed[n] * largest),
                   row_bytes=int(width[n]))
    return out


def note(name: str, cap: dict) -> str:
    """The sentence a statement that reads a capped table carries beside its ratios."""
    return (f"{name}: generated at {cap['capped_rows']:,} rows instead of {cap['uncapped_rows']:,} at the largest scale (about "
            f"{cap['row_bytes']:,} bytes a row; byte budget {cap['budget_bytes'] / 1e6:,.0f} MB, setting {cap['basis'].split(' and ')[0]} "
            "in the bench table of codecop.toml): its read ratios are taken at that size, and a plan that changes only on a "
            "larger table is not seen")
