"""Bounded Python write evidence in the lost-update finder."""

import pytest

from codecop import finders


def _find(tmp_path, source):
    (tmp_path / "counters.py").write_text(source)
    doc = finders.run(tmp_path, only=["lost_update"], save=False)
    assert not doc["errors"]
    return [p["function"] for p in doc["places"]]


def test_update_uses_only_its_arguments(tmp_path):
    assert _find(tmp_path, """\
def atomic(key):
    item = Item.objects.get(pk=key)
    Item.objects.filter(pk=item.pk).update(
        count=F("count") + 1, label="item.name)"
    )
    item.refresh_from_db()
    return item.count

def stale(key):
    item = Item.objects.get(pk=key)
    Item.objects.filter(pk=item.pk).update(
        label=normalise(")"),
        count=item.count + 1,
    )
""") == ["stale"]


@pytest.mark.parametrize("write,expected", [
    ('item.save(update_fields=("count", "updated"))', ["change"]),
    ('item.save(update_fields=["updated"])', []),
    ('other.save(update_fields=["count"])', []),
    ('item.count = 0\n    item.save(update_fields=["count"])', []),
    ('item.count = F("count") + 1\n    item.save(update_fields=["count"])', []),
    ('log(item.count)', []),
])
def test_indirect_counter_needs_matching_write(tmp_path, write, expected):
    assert _find(tmp_path, f"""\
def change(key, batch):
    with queue_lock:
        queue.pop(key)
    item = Item.objects.get(pk=key)
    total = item.count + len(batch)
    item.updated = now()
    item.count = total
    {write}
""") == expected


def test_counter_guarded_or_local_reused(tmp_path):
    assert _find(tmp_path, """\
def locked(key):
    with queue_lock:
        item = Item.objects.get(pk=key)
        new = item.count - 1
        item.count = new
        item.save(update_fields=["count"])

def protected(key):
    item = Item.objects.select_for_update().get(pk=key)
    new = item.count + 1
    item.count = new
    item.save(update_fields=["count"])

def reassigned(key):
    item = Item.objects.get(pk=key)
    total = item.count - 1
    total = 5
    item.count = total
    item.save(update_fields=["count"])
""") == []


@pytest.mark.parametrize("load,guard,save,expected", [
    ("Item.objects.get(pk=key)", "", "entry.save()", ["edit"]),
    ("Item.objects.select_for_update().get(pk=key)", "", "entry.save()", []),
    ("Item.objects.get(pk=key)", "if entry.version != version: return", "entry.save()", []),
    ("Item.objects.get(pk=key)", "", "other.save()", []),
])
def test_version_increment_is_not_itself_a_guard(tmp_path, load, guard, save, expected):
    assert _find(tmp_path, f"""\
def edit(key, version_id):
    entry = {load}
    {guard}
    entry.version += 1
    {save}
    audit({{"version": entry.version}})
""") == expected
