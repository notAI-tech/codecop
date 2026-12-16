"""A dashboard total belongs to its own definition, even on a compact line of tiles."""
from codecop.archmap import clientcalc, components, model


def _tiles(root, markup):
    (root / "Panel.tsx").write_text("""
import { interval } from './timing';
function Panel() {
    const rows = useRows();
    const totals = useTotals();
    const times = rows.map(interval);
    const mean = times.reduce((a, b) => a + b, 0) / times.length;
    return """ + markup + ";\n}\n")
    m = model.Map("test")
    page = m.add({"type": "entry", "id": "entry:test/home", "kind": "page", "at": "Panel.tsx:3"})
    for line, name in [(4, "rows"), (5, "totals")]:
        m.link({"type": "calls", "from": page["id"], "to": "entry:test/" + name, "at": f"Panel.tsx:{line}"})
    components.apply(m, {"test": root})
    clientcalc.apply(m, {"test": root})
    return {b["name"]: b for b in m.product["components"]["pages"][0]["blocks"] if b["name_from"] == "label"}


def test_aggregate_is_a_tile_and_uses_only_its_own_value(tmp_path):
    tiles = _tiles(tmp_path, """<MetricStrip items={[
        {label: 'Failed', value: totals.failed}, {label: 'Units', value: rows.reduce((n, item) => n + (item.units ?? 0), 0)},
        {label: 'Other', value: totals.all - totals.failed, caption: rows.length},
        {label: 'Row field', value: row.value},
        {label: 'Cell', value: row.items.reduce((v, item) => v + item.n, 0)},
        {label: 'Constant', value: DEFAULT_COUNT, caption: rows.length},
    ]} />""")
    assert set(tiles) == {"Units", "Failed", "Other"}
    assert tiles["Failed"]["routes"] == ["entry:test/totals"]
    assert not tiles["Failed"].get("client")
    assert tiles["Units"]["routes"] == ["entry:test/rows"]
    assert [x["kind"] for x in tiles["Units"]["client"]] == ["sum"]
    assert tiles["Other"]["routes"] == ["entry:test/totals"]
    assert [x["kind"] for x in tiles["Other"]["client"]] == ["difference"]


def test_trace_named_callback_for_durations(tmp_path):
    (tmp_path / "timing.ts").write_text("""export const interval = (task: Task) => {
        if (!task.endAt || !task.startAt) return null;
        return Math.max(0, (Date.parse(task.endAt) - Date.parse(task.startAt)) / 1000);
    };""")
    tiles = _tiles(tmp_path, '<MetricStrip items={[{label: "Average", value: mean}]} />')
    evidence = tiles["Average"]["client"]
    assert any(x["kind"] == "ratio" for x in evidence)
    assert any(x.get("via") == "interval" and x["at"] == "timing.ts:3" and "task.startAt" in x["expr"] for x in evidence)


def test_repos_with_same_paths_keep_their_own_data_sources(tmp_path):
    roots = {"first": tmp_path / "one", "second": tmp_path / "two"}
    m = model.Map("project")
    pages = []
    for repo, root in roots.items():
        root.mkdir()
        call = "useRows()" if repo == "first" else "getRows()"
        (root / "Panel.tsx").write_text(
            "function Panel() {\n  const x = " + call + ";\n  return <span>{x.n / x.total}</span>;\n}\n"
        )
        pages.append({"page": f"entry:{repo}/home", "repo": repo, "blocks": [{"file": "Panel.tsx", "lines": [3, 3]}]})
    m.product["components"] = {"pages": pages}
    clientcalc.apply(m, roots)
    assert pages[0]["blocks"][0]["client"][0]["kind"] == "ratio"
    assert not pages[1]["blocks"][0].get("client")


def test_default_collects_only_the_isolated_value(tmp_path):
    (tmp_path / "Stats.tsx").write_text("const total = data.count / data.days;")
    m = model.Map("test")
    blocks = [{"file": "Stats.tsx", "lines": [1, 1], "fields": ["data.count"], **extra}
              for extra in ({}, {"value_span": [14, 36]})]
    m.product["components"] = {"pages": [{"page": "home", "repo": "test", "blocks": blocks}]}
    assert model.settings_of({})["page_client_calc"] == "tiles"
    stats = clientcalc.apply(m, {"test": tmp_path}, tiles_only=True)
    assert stats["blocks"] == 1
    assert "client" not in blocks[0] and blocks[1]["client"][0]["kind"] == "ratio"
