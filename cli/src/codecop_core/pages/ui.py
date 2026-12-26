"""Helpers every page shares: the time range, buckets over time, chart geometry, change against the period before,
links that keep the page's query, list filters and sorting. Formatting filters (ago, when, duration) are in web.py.

Pages compute numbers here and hand them to the macros in templates/_ui.html, which only draw them.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

RANGES = {"24h": ("Last 24 hours", timedelta(days=1)), "7d": ("Last 7 days", timedelta(days=7)),
          "30d": ("Last 30 days", timedelta(days=30)), "all": ("All time", None)}
DEFAULT_RANGE = "30d"


def parse_at(value) -> datetime:
    """A record's time (ISO text or datetime) as an aware UTC datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Period:
    """The chosen time range: [start, end), the same length before it for comparison, and the chart's buckets."""
    key: str
    label: str
    start: datetime | None  # None: all time
    end: datetime
    hourly: bool
    compare: bool = True  # False when the period before held too little to compare with (see `settle`)

    @property
    def before(self) -> tuple[datetime, datetime] | None:
        return (self.start - (self.end - self.start), self.start) if self.start and self.compare else None

    def holds(self, at) -> bool:
        moment = parse_at(at)
        return (self.start is None or moment >= self.start) and moment < self.end

    def held_before(self, at) -> bool:
        if not self.before:
            return False
        moment = parse_at(at)
        return self.before[0] <= moment < self.before[1]

    def phrase(self) -> str:
        """For sentences: "in the last 30 days", "so far"."""
        return "so far" if self.start is None else "in the " + self.label.lower()


def period(key: str, now: datetime | None = None) -> Period:
    """The range named in the URL (`?range=7d`), the default when absent or unknown."""
    key = key if key in RANGES else DEFAULT_RANGE
    label, span = RANGES[key]
    now = now or datetime.now(timezone.utc)
    if span is None:
        return Period(key, label, None, now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1), False)
    if key == "24h":
        end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return Period(key, label, end - span, end, True)
    end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return Period(key, label, end - span, end, False)


def buckets(p: Period, first=None) -> list[datetime]:
    """Bucket starts for a chart: hours for 24 hours, days otherwise; all time starts at the first record (weeks once
    that is more than 90 days)."""
    if p.hourly:
        return [p.start + timedelta(hours=h) for h in range(24)]
    start = p.start
    if start is None:
        first = min(parse_at(first), p.end - timedelta(days=7)) if first else p.end - timedelta(days=7)
        start = first.replace(hour=0, minute=0, second=0, microsecond=0)
        if (p.end - start).days > 90:
            start -= timedelta(days=start.weekday())
            return [start + timedelta(weeks=w) for w in range((p.end - start).days // 7 + 1)]
    return [start + timedelta(days=d) for d in range((p.end - start).days)]


def bucket_index(starts: list[datetime], at) -> int | None:
    """Which bucket a time falls in, or None outside them."""
    moment = parse_at(at)
    if not starts or moment < starts[0]:
        return None
    step = starts[1] - starts[0] if len(starts) > 1 else timedelta(days=1)
    index = int((moment - starts[0]) / step)
    return index if index < len(starts) else None


def tally(starts: list[datetime], entries) -> list[Counter]:
    """Sum (at, key, amount) entries into one Counter per bucket."""
    out = [Counter() for _ in starts]
    for at, key, amount in entries:
        index = bucket_index(starts, at)
        if index is not None:
            out[index][key] += amount
    return out


def bucket_label(start: datetime, hourly: bool) -> str:
    return start.strftime("%H:00") if hourly else f"{start.day} {start.strftime('%b')}"


def nice_max(value: float) -> int:
    """The axis top for a chart: the data's largest value rounded up to an even whole number on a step of a fifth of
    its order of magnitude (11 → 12, 37 → 38, 123 → 140), so bars use the height and the middle tick is whole."""
    if value <= 0:
        return 2
    magnitude = 10 ** (len(str(int(value))) - 1)
    step = max(2, magnitude // 5)
    return int(-(-value // step) * step)


def bar_chart(starts: list[datetime], counts: list[Counter], keys: list[str], labels: dict, hourly: bool,
              fmt=str) -> dict:
    """Stacked bars, one per bucket, in a 0..1000 × 0..200 box (the SVG stretches to its width). Each bar has its
    segments bottom up, a tip in words and the values for the table behind the chart."""
    totals = [sum(c[k] for k in keys) for c in counts]
    top = nice_max(max(totals, default=0))
    slot = 1000 / max(len(starts), 1)
    width = max(slot * (0.62 if len(starts) > 12 else 0.5), 2)
    bars = []
    for n, (start, c, total) in enumerate(zip(starts, counts, totals)):
        y, segs = 200.0, []
        for k in keys:
            if c[k]:
                h = c[k] / top * 200
                y -= h
                segs.append(dict(key=k, y=round(y, 2), h=round(h, 2), value=c[k]))
        label = bucket_label(start, hourly)
        tip = label + ": " + (", ".join(f"{fmt(c[k])} {labels[k].lower()}" for k in keys if c[k]) or "none")
        bars.append(dict(x=round(n * slot + (slot - width) / 2, 2), slot_x=round(n * slot, 2), w=round(width, 2),
                         slot_w=round(slot, 2), segs=segs, total=total, label=label, tip=tip,
                         nums=[c[k] for k in keys]))
    picks = sorted({0, len(starts) // 2, len(starts) - 1}) if starts else []
    half = top // 2
    return dict(bars=bars, series=keys, labels=labels, top=top, ticks=[fmt(top), fmt(half), fmt(0)],
                xlabels=[bars[i]["label"] for i in picks], empty=not any(totals), fmt=fmt)


def spark(values: list[float]) -> str:
    """Polyline points for a sparkline in a 0..100 × 0..30 box (flat at the bottom when all zero)."""
    if not values:
        return ""
    top = max(values) or 1
    step = 100 / max(len(values) - 1, 1)
    if sum(1 for v in values if v) == 1:  # a single point is a dot, never a line falling to zero on both sides
        i = next(n for n, v in enumerate(values) if v)
        return f"{i * step:.1f},2.0"
    return " ".join(f"{i * step:.1f},{28 - v / top * 26:.1f}" for i, v in enumerate(values))


def change(now: float, before: float | None, noun: str = "", fmt=str, good: str = "up") -> dict | None:
    """Against the period before: words and a tone ("good", "bad" or "flat"). None for all time, and None when the
    period before had none: nothing to compare with (a page says "first weeks of use" once when nothing came before).
    good is the direction that is good news: "up", "down" or "" (neither)."""
    if not before:
        return None
    delta = now - before
    if not delta:
        return dict(text="same as the period before", tone="flat")
    tone = "flat" if not good else "good" if (delta > 0) == (good == "up") else "bad"
    more = "more" if delta > 0 else "fewer" if noun else "less"
    return dict(text=f"{fmt(abs(delta))} {more} than the period before", tone=tone, delta=delta)


class Here:
    """The page's path and query, for links that change one thing and keep the rest (range, filters, sort)."""

    def __init__(self, path: str, params: dict[str, str]):
        self.path, self.params = path, {k: v for k, v in params.items() if v}

    def get(self, name: str, default: str = "") -> str:
        return self.params.get(name, default)

    def link(self, path: str | None = None, keep: tuple[str, ...] | None = None, **changes) -> str:
        """The URL with changes applied (None or "" removes a parameter). Another path keeps only `keep` (by default
        the range): a filter of one page means nothing on another."""
        base = dict(self.params) if path is None else {k: v for k, v in self.params.items() if k in (keep or ("range",))}
        if "all" not in changes:
            base.pop("all", None)  # "show all" holds for the list as it is, not after another change
        for key, value in changes.items():
            if value in (None, ""):
                base.pop(key, None)
            else:
                base[key] = str(value)
        if base.get("range") == DEFAULT_RANGE:
            base.pop("range")
        query = urlencode(base)
        return (path or self.path) + ("?" + query if query else "")

    def toggle(self, name: str, value: str) -> str:
        """A filter chip's link: on when off, off when on."""
        return self.link(**{name: None if self.get(name) == value else value})

    def hidden(self, *skip: str) -> list[tuple[str, str]]:
        """The parameters a GET form must carry along, except those it sets itself."""
        return [(k, v) for k, v in self.params.items() if k not in skip and k != "all"]


def here(request, allowed: tuple[str, ...]) -> Here:
    """The query parameters a page understands, trimmed; anything else is dropped."""
    params = {}
    for name in allowed + ("range", "all"):
        values = request.query.get(name)
        if values:
            params[name] = values[0].strip()[:200]
    return Here(request.path, params)


def sort_rows(rows: list, key: str, columns: dict, default: str) -> tuple[list, str]:
    """Sort by `?sort=name` or `?sort=-name` (descending) using columns {name: function}; unknown names fall back."""
    name = key.lstrip("-")
    if name not in columns:
        key, name = default, default.lstrip("-")
    return sorted(rows, key=columns[name], reverse=key.startswith("-")), key


MIN_BEFORE = 3  # reviews the period before must hold for any figure to be compared with it


def settle(p: Period, revs: list[dict]) -> Period:
    """The period, comparing with the one before only when that held at least MIN_BEFORE reviews (a review belongs to
    the period of its latest round). With fewer, every "than the period before" and "than when the period began"
    would be noise."""
    if not p.start:
        return p
    span = p.end - p.start
    held = sum(1 for r in revs if p.start - span <= parse_at(r["at"]) < p.start)
    return replace(p, compare=held >= MIN_BEFORE)


def duration(seconds) -> str:
    """A length of time in words that add up: exact seconds under three minutes ("1 min 39 s"), else minutes, else
    hours and minutes."""
    seconds = int(round(seconds or 0))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 180:
        return f"{seconds // 60} min {seconds % 60} s" if seconds % 60 else f"{seconds // 60} min"
    if seconds < 3600:
        return f"{round(seconds / 60)} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


def matches(text: str, query: str) -> bool:
    """A search box's test: every word of the query appears in the text, case ignored."""
    text = text.lower()
    return all(word in text for word in query.lower().split())
