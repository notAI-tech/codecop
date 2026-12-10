"""business_date: the current time, or a time parsed from text, turned into a calendar date or a day's bounds, where the
zone matters (the server's zone or UTC against the business's zone; a provider's local time parsed as UTC; a date filter
built from 'YYYY-MM-DD'). One place per function.
"""

from __future__ import annotations

import re

from . import place

RX = {
    "python": re.compile(r"\bdate\.today\(\)|\b_?\w*today\w*\(\s*\)|\b(?:datetime\.)?(?:now|utcnow)\(\s*\)\s*\.\s*(?:date|strftime|replace)\(|"
                         r"\btimezone\.now\(\)\s*\.\s*(?:date|strftime|replace)\(|\blocaltime\(\)\.date\(|\bstrptime\([^)]*\)\s*(?!\.replace\(tzinfo)|"
                         r"\bdatetime\.combine\(|\bfromisoformat\(\s*\w*(?:date|day|from|to|start|end)\w*\s*\)"),
    "go": re.compile(r"\btime\.Now\(\)(?:\.UTC\(\))?\s*\.\s*(?:Format\(\s*\"2006-01-02|Truncate\(\s*24|Date\(\)|YearDay\(\)|Day\(\)|AddDate\()|"
                     r"\btime\.Parse\(|\btime\.Date\(\s*\w+\.Year\(\)|\.Format\(\s*\"2006-01-02\"\s*\)"),
    "typescript": re.compile(r"\.toISOString\(\)\s*\.\s*(?:slice|substring|substr|split)\(|\.setHours\(\s*0\s*,|\.setUTCHours\(\s*0|"
                             r"\bnew Date\(\s*(?:`[^`]*\$\{|\w*(?:[Dd]ate|[Dd]ay|from|to|start|end|From|To|Start|End)\w*\s*(?:\)|\+))|"
                             r"\bstartOfDay\(|\bendOfDay\(|\bdayjs\(\)\.(?:format|startOf)\(|\bmoment\(\)\.(?:format|startOf)\(|"
                             r"\.getDate\(\)\s*[+-]|\btoLocaleDateString\(|\bnew Date\(\)\.get(?:Date|Day|Month|FullYear)\(\)"),
    "java": re.compile(r"\bLocalDate\.now\(\s*\)|\bLocalDateTime\.now\(\s*\)|\bnew Date\(\)|ZoneId\.systemDefault\(\)"),
    "rust": re.compile(r"\bLocal::now\(\)|\bUtc::now\(\)\s*\.\s*(?:date|date_naive)\(|\bNaiveDate::parse_from_str\("),
    "elixir": re.compile(r"\bDate\.utc_today\(\)|\bDateTime\.to_date\(|\bNaiveDateTime\.local_now\("),
    "ruby": re.compile(r"\bDate\.today\b|\bTime\.now\b|\.to_date\b"),
}
RX["kotlin"] = RX["java"]


def find(ctx) -> list[dict]:
    out = []
    for s in ctx.sources():
        rx = RX.get(s.lang)
        if rx is None:
            continue
        done = set()
        for n, m in s.finditer(rx):
            f = s.func_at(n)
            key = f["start"] if f else n // 40
            if key in done:
                continue
            done.add(key)
            zone = re.search(r"(?i)\b(?:tz|zone|timezone|location|loc|In\(|ZoneInfo|pytz|utc)\b", " ".join(s.lines[max(0, n - 3):n + 2]))
            out.append(place("business_date", s, n, [f"date from a clock or text: {s.line(n).strip()[:150]}",
                                                     "a zone is named nearby" if zone else "no zone named nearby"]))
    return out
