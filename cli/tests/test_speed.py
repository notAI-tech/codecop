"""Bench speed: filler for the columns no statement reads, where the time went, the sandbox's caps.

The sandbox test starts a real ClickHouse container and is skipped when no container runtime is running.
"""

import re


from codecop import writecost
from codecop.engines.clickhouse import find_runtime

COLS = [{"name": "tenant", "kind": "key", "distinct": 50},
        {"name": "body", "kind": "text", "content": "json", "typical_bytes": 2000, "large_bytes": 20000},
        {"name": "note", "kind": "text", "content": "text", "typical_bytes": 600},
        {"name": "status", "kind": "categorical", "values": [{"value": "ok", "weight": 3}, {"value": "bad", "weight": 1}]},
        {"name": "label", "kind": "text", "content": "text", "typical_bytes": 900}]
TYPES = {"tenant": "String", "body": "String", "note": "String", "status": "String", "label": "String"}


def _items(sql: str) -> dict[str, str]:
    """column -> its expression in a generated INSERT (the SELECT list's `<expr> AS `col``)."""
    body = sql.split(" SELECT ", 1)[1].rsplit(" FROM numbers(", 1)[0]
    out, depth, start = {}, 0, 0
    for i, ch in enumerate(body):
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            item = body[start:i].strip()
            m = re.search(r" AS `?(\w+)`?$", item)
            out[m.group(1)] = item
            start = i + 1
    item = body[start:].strip()
    out[re.search(r" AS `?(\w+)`?$", item).group(1)] = item
    return out


def test_insert_side_reads_the_full_content_sample():
    seen = []

    class SB:
        engine = "clickhouse"
        full_width = {"t": "t__codecop_full"}

        def table_stats(self, name):
            seen.append(name)
            return {"rows": 0}

        def execute(self, sql, params=None, settings=None):
            return ""

    assert writecost.measure(SB(), "t", ["ALTER TABLE t ADD INDEX i a TYPE minmax"], {}) == {"measured": False, "reason": "table_empty"}
    assert seen == ["t__codecop_full"]


def _runtime_ok() -> bool:
    try:
        find_runtime()
        return True
    except Exception:       # noqa: BLE001
        return False


