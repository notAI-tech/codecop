import json

import pytest

from codecop import bench
from codecop.engines.mongodb import MongoMeasurement, MongoSandbox


def m(docs, keys, h="x", rows=5):
    return MongoMeasurement(ok=True, read_rows=docs, keys_examined=keys, result_rows=rows, result_hash=h)


# documents and index keys examined together decide; the same documents by hash
@pytest.mark.parametrize("base, var, want", [
    (m(10_000, 0), m(20, 20), "win"),                    # a collection scan against an index that serves the filter
    (m(10_000, 10_000), m(50, 10_000), "win"),           # every key still walked, 50 documents fetched: the sum halves
    (m(10_000, 10_000), m(9_000, 9_000), "no_change"),   # 90% of the sum
    (m(10_000, 0), m(0, 20_000), "slower"),              # a covered scan that walks more keys than the scan read documents
    (m(10_000, 0), m(20, 20, h="y"), "rejected"),        # other documents
    (m(60, 60), m(1, 1), "no_change"),                   # the baseline already examines little
])
def test_examined_documents_and_keys_decide(base, var, want):
    assert bench.verdict(base, var, True, False, MongoSandbox.floor_bytes, MongoSandbox.floor_rows)[0] == want


DEF = {"name": "items", "create_sql": json.dumps({"create": "items", "fields": [
    {"name": "tenant", "type": "String"}, {"name": "at", "type": "Date"}, {"name": "tags[]", "type": "String"}],
    "indexes": [{"name": "tags_1", "columns": ["tags[]"]}]})}
PROFILE = [{"name": "tenant", "kind": "key", "distinct": 10, "prefix": "t"}, {"name": "at", "kind": "timestamp", "days_back": 30},
           {"name": "tags[]", "kind": "key", "distinct": 5, "prefix": "g"}]
INDEX = {"createIndexes": "items", "indexes": [{"key": {"tenant": 1, "at": -1}, "name": "codecop_t_at"}]}


# a command in the reader contract's form (keys sorted, run-time values as «name») -> what explain counts
@pytest.mark.sandbox
@pytest.mark.parametrize("cmd, scan, indexed", [
    ({"filter": {"tenant": "«t»"}, "find": "items", "limit": 5, "sort": {"at": -1}}, (2_000, 0), (5, 5)),
    ({"aggregate": "items", "cursor": {}, "pipeline": [{"$match": {"tenant": "t3"}}, {"$group": {"_id": None, "n": {"$sum": 1}}}]},
     (2_000, 0), None),
    ({"filter": {"tags": "g1"}, "find": "items", "projection": {"_id": 1}}, None, None),
])
def test_command_to_examined_counts_and_hash(cmd, scan, indexed):
    with MongoSandbox("8.0") as sb:
        sb.create_table(DEF)
        sb.load("items", sb.insert_statements("items", 2_000, PROFILE, sb.column_types("items")))
        sb.finish_table(DEF)
        before = sb.measure(json.dumps(cmd), None, 2)
        again = sb.measure(json.dumps(cmd), None, 2)
        assert before.ok and before.repeatable, before.error
        assert (before.read_rows, before.keys_examined, before.result_hash) == (again.read_rows, again.keys_examined, again.result_hash)
        if scan:
            assert (before.read_rows, before.keys_examined) == scan
        sb.apply_setup([json.dumps(INDEX)])
        after = sb.measure(json.dumps(cmd), None, 2)
        sb.undo_setup([])
        assert after.result_hash == before.result_hash
        if indexed:
            assert (after.read_rows, after.keys_examined) == indexed
