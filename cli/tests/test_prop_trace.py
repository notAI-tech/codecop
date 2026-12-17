from codecop.proofs import change, elements


def test_generated_hook_through_a_parent_prop(tmp_path):
    def git(*args):
        return change.git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.org", *args)

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = change.sha_of(tmp_path, "HEAD")
    (tmp_path / "Chart.tsx").write_text("""export function Daily({ metrics }) {
  const days = metrics.daily;
  return <BarChart label="People" data={days.map(day => day.people)}/>;
}""")
    (tmp_path / "client.ts").write_text("""export const getGetStatsUrl = () => '/api/stats';
export const getStats = () => fetch(getGetStatsUrl());
export const getGetStatsQueryOptions = () => ({ queryFn: () => getStats() });
export function useGetStats<T>() {
  const queryOptions = getGetStatsQueryOptions();
  return useQuery(queryOptions);
}""")
    page = tmp_path / "Page.tsx"
    body = """import { Daily as Report } from './Chart';
import { useGetStats } from './client';
function Page() {
  const request = useGetStats();
  const response = request.data?.data;
  const metrics = team ? response?.selected : response?.organization;
  return <Report metrics={metrics} />;
}"""
    page.write_text(body)
    git("add", ".")
    git("commit", "-qm", "feature")
    revision = change.read(tmp_path, base, "HEAD")
    page.write_text(body.replace("response?.selected", "other?.selected"))
    row, = elements.inspect(tmp_path, revision)["elements"]
    path, = row["lineage"]
    assert path["route"] == "/api/stats"
    assert path["stop"] == "No handler resolved for this endpoint."
    assert [(s["file"], s["line"]) for s in path["steps"]] == [
        ("Chart.tsx", 2), ("Page.tsx", 7), ("Page.tsx", 6), ("Page.tsx", 5), ("Page.tsx", 4),
        ("client.ts", 5), ("client.ts", 3), ("client.ts", 2), ("client.ts", 1),
    ]
    assert path["steps"][2]["label"] == "response.selected or response.organization"
    for ambiguous in (page.read_text(), body.replace("metrics={metrics}", "metrics={metrics} {...rest}"),
                      body.replace("<Report metrics={metrics} />", "<><Report metrics={metrics}/><Report metrics={metrics}/></>")):
        page.write_text(ambiguous)
        row, = elements.inspect(tmp_path, change.read(tmp_path, base))["elements"]
        assert not row["routes"]


def test_partial_rust_response_traces_only_returned_call(tmp_path):
    from codecop.proofs import backend_trace

    change.git(tmp_path, "init", "-q")
    (tmp_path / "report.rs").write_text("pub async fn load() {}")
    file = tmp_path / "lib.rs"
    code = """async fn handler() {
    let data = report::load().await?;
    audit();
    let mut data = data;
    Ok(Json(data))
}
fn audit() {}"""
    file.write_text(code)
    rows = backend_trace.trace(tmp_path, "lib.rs", 1, ["people"])
    assert [(s["label"], s["line"]) for s in rows] == [("handler", 1), ("report::load", 2), ("load", 1)]
    assert rows[-1]["confidence"] == "inferred"
    file.write_text(code.replace("Ok(Json", "data = fallback; Ok(Json"))
    assert len(backend_trace.trace(tmp_path, "lib.rs", 1, ["people"])) == 1
