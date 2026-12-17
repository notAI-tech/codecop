import hashlib
import json
import subprocess

from codecop import elementview, prcli
from codecop.proofs import change, element_images, elements, push


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.email=test@example.org", "-c", "user.name=Test", *args], check=True)


def setup_repo(root):
    git(root, "init", "-q")
    hooks = root / "hooks"
    hooks.mkdir()
    (hooks / "index.ts").write_text("""import { loadQueryOptions } from './api';
export const useData = query(loadQueryOptions);""")
    (hooks / "api.ts").write_text("""export const loadUrl = () => '/v1/stats';
export const otherUrl = () => '/unrelated';""")
    file = root / "Stats.tsx"
    file.write_text("""import { useData } from './hooks';
function Stats({ data }) {
  const samples = data.rows.map(row => row.duration);
  return <Metric label="Duration" value={samples.reduce((s, x) => s + x, 0) / samples.length}/>;
}
function Page() {
  const stats = useData({limit: 100});
  return <Query query={stats}>{data => <Stats data={data}/>}</Query>;
}""")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return file


def test_query_change_and_revision(tmp_path):
    file = setup_repo(tmp_path)
    base = change.sha_of(tmp_path, "HEAD")
    file.write_text("\n" + file.read_text())
    assert not elements.inspect(tmp_path, change.read(tmp_path, base))
    file.write_text(file.read_text().replace("100", "20"))
    report = elements.inspect(tmp_path, change.read(tmp_path, base))
    row, = report["elements"]
    assert row["routes"] == ["/v1/stats"]
    assert row["fields"] == ["rows[].duration"]
    assert row["status"] == "modified" and row["previous"]["options"] == ["limit=100"]
    assert row["options"] == ["limit=20"]
    assert row["steps"] == ["Sum of samples divided by samples.length"]
    git(tmp_path, "commit", "-qam", "change")
    file.write_text(file.read_text().replace("duration", "other"))
    assert elements.inspect(tmp_path, change.read(tmp_path, base, "HEAD")) == report
    new, = elements.inspect(tmp_path, change.read(tmp_path, base))["elements"]
    assert new["id"] == row["id"] and new["fields"] == ["rows[].other"]
    file.unlink()
    assert elements.inspect(tmp_path, change.read(tmp_path, base))["elements"][0]["status"] == "removed"


def test_added_widgets_and_offline_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    file = setup_repo(tmp_path)
    file.write_text("""function Page({data}) {
    const {rows, users} = data;
    return <div>
      <MetricStrip items={[{label:'Calls',value:rows.map(row => row.calls).length}]}/>
      <Panel title="Duration"><BarChart data={rows.map(row => row.seconds)}/></Panel>
      <Table title="Usage">{users.map(row => <td>{row.name}</td>)}</Table>
      <Metric label="Unsafe &lt; <script>" value={data.unknown} />
    </div>
    }""")
    folder = tmp_path / "viewer"
    folder.mkdir()
    assert "ui.html" in elementview.build(tmp_path, folder, {}, "HEAD")
    report = json.loads((folder / "ui.json").read_text())
    added = [r for r in report["elements"] if r["status"] == "added"]
    assert [r["kind"] for r in added] == ["metric", "chart", "table", "metric"]
    assert [r["fields"] for r in added] == [["rows[].calls"], ["rows[].seconds"], ["users[].name"], ["unknown"]]
    page = (folder / "ui.html").read_text()
    assert "Unresolved" in page and "Unsafe &amp;lt; &lt;script&gt;" in page
    assert "No screenshot labels" in page and report["dirty"]


def test_bindings_and_denominator():
    expr = "a.map(x => x.duration).length + b.map(x => x.cost).length"
    assert elements._trace(expr, {})[1] == ["a[].duration", "b[].cost"]
    for n in (0, 16384, 32768):
        code = "rows.reduce((s, x) => s + x, 0) /" + " " * n + "rows.lengthLimit"
        assert elements._trace(code, {})[2] == ["Reduce"]


def test_screenshot_association(tmp_path, monkeypatch):
    digest = hashlib.sha256(b"image").hexdigest()
    folder = tmp_path / "files"
    folder.mkdir()
    path = folder / (digest + ".png")
    path.write_bytes(b"image")
    rows = [dict(file="a.tsx", id=str(i), kind="chart" if i == 1 else "metric", status="added", label=l)
            for i, l in enumerate(["Calls", "Calls", "Last week"])]
    report = {"elements": rows}
    words = [["Calls", .2, .6, .1, .1], ["Calls", .3, .1, .1, .1],
             ["LAST", .3, .5, .05, .1], ["WEEK", .36, .5, .05, .1]]
    monkeypatch.setattr(element_images.store, "folder", lambda _: tmp_path)
    monkeypatch.setattr(element_images, "_recognize", lambda _: words)
    proof = {"status": "stale", "evidence": {"file": {"stored": "/other.png", "sha256": digest}}}
    items = [{"file": "a.tsx", "kind": "screen", "proof": [proof]}]
    assert element_images.locate(tmp_path, report, items) == {}
    assert not element_images.match(rows, words[:1])
    proof["status"] = "claimed"
    assert element_images.locate(tmp_path, report, items) == {digest: path}
    assert [r["boxes"][digest][1] for r in rows] == [1000, 6000, 5000]
    path.write_bytes(b"bad")
    assert not element_images.locate(tmp_path, report, items)


def test_payload_and_pr(tmp_path):
    file = setup_repo(tmp_path)
    file.write_text(file.read_text().replace("100", "30"))
    ch = change.read(tmp_path, "HEAD")
    report = elements.inspect(tmp_path, ch)
    doc = dict(items=[], ui_changes=report, change=ch, coverage={"files": {}, "notes": []})
    payload, _ = push.payload(doc, [], repo="r", branch="b", pr_number=None)
    assert payload["list"]["ui_changes"] == report
    assert "limit=30" in "\n".join(elements.summary(report))
    team = prcli._team_review(doc, {}, "https://example.org")
    assert "1 metric" in team and "limit=30" not in team


def test_review_question_requires_shared_query_and_limit():
    first = dict(kind="metric", status="added", file="page.tsx", component="Panel",
                 hook="useTraffic", options=["limit=25"], label="Visits", fields=["total"], steps=[])
    second = dict(first, label="Duration", fields=["visits[].elapsed"])
    assert "limited to 25" in elements.review_question([first, second])
    assert not elements.review_question([first, dict(second, hook="useOther")])
    assert not elements.review_question([first, dict(second, status="removed")])


def test_storefront_query_ownership_and_privacy(tmp_path):
    file = setup_repo(tmp_path)
    file.write_text("""function Storefront() {
      const sales = useSales({limit: 25});
      const traffic = useTraffic({limit: 5});
      const visits = traffic.data.visits;
      return <Wrapper query={sales}>
        <Metric label="Visits" value={visits}/>
        <Metric label="Fixed" value={123}/>
        <Metric label="Caption" value={'traffic.data.visits'}/>
        <Metric label="Combined" value={sales.data.orders + traffic.data.visits}/>
      </Wrapper>;
    }""")
    report = elements.inspect(tmp_path, change.read(tmp_path, "HEAD"))
    rows = {r["label"]: r for r in report["elements"]}
    assert rows["Visits"]["hook"] == "useTraffic"
    assert rows["Visits"]["options"] == ["limit=5"]
    assert rows["Visits"]["fields"] == ["visits"]
    assert not rows["Caption"]["fields"]
    for label in ("Fixed", "Caption", "Combined"):
        assert not rows[label]["hook"] and not rows[label]["options"]
    report["question"] = "Do private data fields match?"
    compact = " ".join(elements.summary(report, compact=True))
    assert "private" not in compact and "Visits" not in compact and "useTraffic" not in compact
    assert "private" in " ".join(elements.summary(report))


def test_ambiguous_duplicate_labels():
    rows = [dict(id=str(i), label="Sales", kind="metric", component="Page", status="added") for i in range(2)]
    words = [["Sales", .1, .2, .2, .1], ["Sales", .4, .5, .2, .1]]
    assert element_images.match(rows, words) == {}
    rows[1].update(component="Other", kind="chart")
    assert element_images.match(rows, words) == {}
    rows[1].update(component="Page")
    assert len(element_images.match(rows, words)) == 2


def test_ci_passes_aggregate_counts_to_comparison(tmp_path, monkeypatch):
    from codecop.proofs import ci

    monkeypatch.delenv("CODECOP_PROOF_PICK", raising=False)
    root = tmp_path / "shop"
    root.mkdir()
    file = setup_repo(root)
    base = change.sha_of(root, "HEAD")
    file.write_text(file.read_text().replace("100", "50"))
    git(root, "commit", "-qam", "smaller sample")
    result = ci.run(root, tmp_path / "out", base, "HEAD", run_missing=False)
    assert ci.gate(result["summary"], False)["ui_counts"] == {"metric": 1}
    assert result["list"]["ui_changes"]["elements"][0]["options"] == ["limit=50"]


def test_reverse_impact_and_exact_citations(tmp_path):
    file = setup_repo(tmp_path)
    api = tmp_path / "server.rs"
    api.write_text('''fn routes() { Router::new().route("/v1/stats", get(stats)) }
const TOTALS: &str = include_str!("sales.sql");
async fn stats() {
    let row = db.query(TOTALS);
    Reply { duration: row.duration_ms }
}
''')
    sql = tmp_path / "sales.sql"
    sql.write_text("SELECT\n    max(time) AS duration_ms,\n    sum(price) AS total\nFROM sales")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "server")
    sql.write_text(sql.read_text().replace("sum(price)", "min(price)"))
    assert not elements.inspect(tmp_path, change.read(tmp_path, "HEAD"))
    sql.write_text(sql.read_text().replace("max(time)", "avg(time)"))
    report = elements.inspect(tmp_path, change.read(tmp_path, "HEAD"))
    r, = report["elements"]
    assert r["status"] == "affected" and r["file"] == file.name
    path, = r["lineage"]
    assert not path["stop"]
    assert [s["kind"] for s in path["steps"] if s["changed"]] == ["column"]
    assert path["steps"][-1]["label"] == "sales"
    for s in path["steps"]:
        assert (tmp_path / s["file"]).read_text().splitlines()[s["line"] - 1].strip()
    file.write_text(file.read_text().replace("100", "12"))
    api.write_text(api.read_text().replace("/v1/stats", "/other"))
    r, = elements.inspect(tmp_path, change.read(tmp_path, "HEAD"))["elements"]
    assert r["status"] == "modified"
    assert "No handler" in r["lineage"][0]["stop"]
    assert not any(s["kind"] == "table" for s in r["lineage"][0]["steps"])
