"""Generated values stay inside their column's type, and one bad column no longer fails a whole table.

- a group's own value was made by suffixing every pinned text value (`true~g-001`), also the one bound for a boolean
- a two-letter FixedString code column got profile-length text ("String too long for type FixedString(2)")
- a pinned or fixture value the type can not hold (text for an integer, a number past numeric(p, s))
- a load that still fails names its column: that column is generated from its type alone and the table loaded again
"""

from codecop import loadfit


def test_a_failed_load_degrades_the_column_it_names():
    columns = [{"name": "active", "kind": "categorical", "values": [{"value": "true"}]},
               {"name": "name", "kind": "text", "avg_len": 10}]
    fixtures = [{"id": "Q-1", "values": [{"column": "active", "value": "true~g-002"}]}]
    types = {"active": "boolean", "name": "text"}
    err = 'ERROR:  invalid input syntax for type boolean: "true~g-002"\nLINE 1: ... THEN CAST(\'true~g-00...'
    assert loadfit.suspects(err, columns, fixtures, types) == ["active"]
    cols, fx, replaced = loadfit.degrade(columns, fixtures, ["active"], types)
    assert cols[0]["kind"] == "categorical" and [v["value"] for v in cols[0]["values"]] == ["false", "true"]
    assert fx == [] and replaced[0]["column"] == "active"


