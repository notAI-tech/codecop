"""Source-only traces for ranked data and dynamic widget titles."""

import json

from codecop.proofs import elements


def test_ranked_widget_dynamic_labels_and_helper_math(tmp_path, monkeypatch):
    # Deliberately supply no literal display title and no resolvable route.
    page = """import { rank, remainder } from '@/math';
function Board({propertyName}) {
  const {t, labels} = useMessages();
  const {data} = useValuesQuery();
  const rows = data ?? [];
  const totals = rows.map(({value, total}) => ({value, total}));
  const grand = rows[0].grandTotal;
  const items = rank(totals, grand);
  const other = remainder(totals, grand);
  const series = {labels: [t(labels.other)], values: [items, other]};
  return <div>
    <ListTable title={propertyName} data={items}/>
    <PieChart chartData={series}/>
    <BarChart data={makeRows()}/>
  </div>
}"""
    helper = """export function rank(rows, grand) {
  const sum = grand && grand >= rowSum ? grand : rowSum;
  return rows.map(({total}) => ({percent: 100 * (total / sum)}));
}
export function remainder(rows, grand) {
  return grand - shown;
}
export function unused() {return secret - value;}
"""
    files = {"tsconfig.json": json.dumps({"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}),
             "src/math.ts": helper}
    monkeypatch.setattr(elements.change, "base_text", lambda root, ch, file: files.get(file["path"]))
    def extract():
        paths = elements._paths(tmp_path, {}, True)
        return [r for r, _ in elements._extract("src/Page.tsx", page, paths).values()]

    table, pie = extract()
    assert table["label"] == "Board / ListTable"
    assert pie["label"] == "Board / PieChart"
    for row in (table, pie):
        assert row["hook"] == "useValuesQuery" and not row["routes"]
        assert {"rows[].grandTotal", "rows[].value", "rows[].total"} <= set(row["fields"])
        assert not {"t", "labels"}.intersection(row["fields"])
        assert "secret" not in str(row)
        assert "grand" in row["steps"][0] and "src/math.ts:2" in row["steps"][0]
        assert "Percentage" in row["steps"][1] and "src/math.ts:3" in row["steps"][1]
    assert "Subtract" in pie["steps"][-1] and "src/math.ts:6" in pie["steps"][-1]
    assert "Subtract" not in str(table)
    # Never assume that @ points to src without an explicit binding.
    files["tsconfig.json"] = "{}"
    assert all(not r["steps"] for r in extract())
