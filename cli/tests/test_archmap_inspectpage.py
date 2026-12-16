"""Single-file UI inspection, with no agent or source execution."""
from codecop.archmap.inspectpage import inspect_page


def test_local_formulas_are_isolated_from_other_components_and_callback_variables():
    source = """function Earlier() { const total = other; }
function Page() {
  const row = unrelated;
  const data = useData();
  const total = data.rows.reduce((n, row) => n + row.value, 0);
  return <MetricStrip items={[
    {label: '∑', value: total, detail: {items: [{label: 'Open', value: data.open}]}},
    {label: 'Rate',
     value: total ? `${Math.round(data.open / total * 100)}%` : '—',
     caption: 'Share open'},
  ]} />;
}
function Later() { const total = wrong; }
"""
    tiles = inspect_page(source)
    assert [(t["label"], t["line"], t["parent"]) for t in tiles] == [
        ("∑", 7, ""), ("Open", 7, "∑"), ("Rate", 9, "")]
    assert tiles[-1]["caption"] == "Share open"
    assert tiles[-1]["expression"] == "total ? `${Math.round(data.open / total * 100)}%` : '—'"
    assert tiles[-1]["dependencies"] == [
        {"name": "total", "expression": "data.rows.reduce((n, row) => n + row.value, 0)", "line": 5},
        {"name": "data", "expression": "useData()", "line": 4},
    ]
    assert [d["name"] for d in tiles[1]["dependencies"]] == ["data"]
    assert inspect_page(source, trace=False) == [dict(tile, dependencies=[]) for tile in tiles]
    assert inspect_page(source, trace_label="∑") == [*tiles[:2], dict(tiles[-1], dependencies=[])]


def test_outcome_filter_connects_to_rendered_list():
    source = """
function Page(){
  const team = query.get('team');
  const rows = fetchRows(team);
  const status = query.get('outcome') ?? 'all';
  const visible = rows.filter(row => status === 'all' || row.state === status);
  return <Table.Body>{visible.map(row => <Row />)}</Table.Body>
}
"""
    control, = inspect_page(source)
    assert (control["kind"], control["label"], control["line"]) == ("filter", "Outcome", 6)
    assert control["used_by"] == ["Table.Body"]
    assert [d["name"] for d in control["dependencies"]] == ["rows", "status", "team"]
    assert inspect_page(source, trace=False) == [dict(control, dependencies=[])]


def test_unrelated_options_computed_labels_and_hidden_lists_are_skipped():
    source = """
const visible = rows.filter(row => row.ok);
const opts = [{label: 'Unrelated', value: id}];
const App = () => <>
  <Select options={[{label:'Any', value: 0}]} />
  <Metrics items={[{label: row.name, value: row.x}]} />
</>;
"""
    assert inspect_page(source) == []
