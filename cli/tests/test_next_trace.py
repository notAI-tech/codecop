import subprocess

import pytest

from codecop.proofs.next_trace import trace


URL = "/api/sites/[websiteId]/events"
FIELDS = ("rows[].total", "rows[].grandTotal")
HANDLER = """import { readValues } from '@/queries';
export async function GET() {
  const rows = await readValues();
  return json(rows);
}
"""
SERVICE = """export async function readValues(...args: any[]) {
  return runQuery({
    [PRISMA]: () => primary(...args),
    [CLICKHOUSE]: () => other(...args),
  });
}
async function primary() {
  if (array) {
    return rawQuery(`
        SELECT count(*) as "total",
          (sum( count(*) )
          OVER ())::bigint AS "grandTotal"
        FROM event_data
        where key = 'private' ${filter}
        group by value
        limit 100
    `);
  }
  return rawQuery(`SELECT count(*) as "total" FROM extra_data`);
}
async function other() {
  return rawQuery(`SELECT sum(count(*)) over (partition by user_id) as "grandTotal" FROM archive`);
}
"""


@pytest.fixture
def project(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    handler = tmp_path / f"src/app{URL}/route.ts"
    handler.parent.mkdir(parents=True)
    handler.write_text(HANDLER)
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions":{"paths":{"@/*":["./src/*"]}}}')
    queries = tmp_path / "src/queries"
    queries.mkdir()
    (queries / "index.ts").write_text("export * from './events';")
    (queries / "events.ts").write_text(SERVICE)
    return tmp_path


def test_route_barrel_dispatch_and_sql_alternatives(project):
    paths = trace(project, URL, FIELDS)
    assert [[s["label"] for s in path if s["kind"] == "table"] for path in paths] == [
        ["event_data"], ["extra_data"], ["archive"]]
    assert [(s["label"], s["line"]) for s in paths[0] if s["kind"] in ("query", "calculation", "clause")] == [
        ("SELECT · rawQuery", 10), ("total ← count(*)", 10),
        ("grandTotal ← sum(count(*)) over ()", 12), ("group by value", 15), ("limit 100", 16)]
    assert any(s["file"] == "src/queries/index.ts" for s in paths[0])
    assert not any(s["kind"] == "calculation" for s in paths[2])
    assert "private" not in str(paths) and "filter" not in str(paths)
    assert not any(s["kind"] == "calculation" for path in trace(project, URL, ["unknown"]) for s in path)


def test_ambiguous_export_and_unrelated_response(project):
    queries = project / "src/queries"
    (queries / "index.ts").write_text("export * from './events'; export * from './other';")
    (queries / "other.ts").write_text(SERVICE)
    assert [s["kind"] for s in trace(project, URL, FIELDS)[0]] == ["handler"]
    (queries / "index.ts").write_text("export * from './events';")
    (project / f"src/app{URL}/route.ts").write_text(HANDLER.replace("json(rows)", "json(other)"))
    assert [s["kind"] for s in trace(project, URL, FIELDS)[0]] == ["handler"]


@pytest.mark.parametrize("config", ["{", "null", '{"compilerOptions":null}', "{}"])
def test_malformed_or_unknown_alias(project, config):
    (project / "tsconfig.json").write_text(config)
    assert [s["kind"] for s in trace(project, URL, FIELDS)[0]] == ["handler"]


def test_ignored_symlink_and_ambiguous_route(project):
    handler = project / f"src/app{URL}/route.ts"
    (project / ".gitignore").write_text("route.ts")
    assert not trace(project, URL, FIELDS)
    (project / ".gitignore").unlink()
    handler.unlink()
    (project / "other.ts").write_text(HANDLER)
    handler.symlink_to(project / "other.ts")
    assert not trace(project, URL, FIELDS)
    handler.unlink()
    handler.write_text(HANDLER)
    second = project / f"app{URL}/route.ts"
    second.parent.mkdir(parents=True)
    second.write_text(HANDLER)
    assert not trace(project, URL, FIELDS)


def test_changed_sql_reaches_only_the_matching_widget_and_preserves_alternatives(project):
    from codecop.proofs import change, elements, github, source_trace
    from codecop import elementview, prcli

    (project / "stats.ts").write_text("""export function useStats(source: string) {
      return useQuery({queryFn: () => fetch(source === 'events'
        ? `/api/sites/${websiteId}/events`
        : `/api/sites/${websiteId}/sessions`)});
    }""")
    (project / "Board.tsx").write_text("""import { useStats } from './stats';
    function Board() {
      const {data} = useStats('events');
      return <Table title="Events" data={data}/>;
    }
    function Sessions() {
      const {data} = useStats('sessions');
      return <Table title="Sessions" data={data}/>;
    }""")
    change.git(project, "add", ".")
    change.git(project, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
    service = project / "src/queries/events.ts"
    service.write_text(SERVICE.replace("limit 100", "limit 50"))
    report = elements.inspect(project, change.read(project, "HEAD"))
    row, = report["elements"]
    assert row["status"] == "affected" and row["label"] == "Events"
    assert source_trace.sql_counts([row]) == (1, 1)
    assert len(row["lineage"]) == 3
    assert all(path["stop"] for path in row["lineage"])
    assert all("_method" not in s for path in row["lineage"] for s in path["steps"])
    assert [s["label"] for path in row["lineage"] for s in path["steps"] if s["changed"]] == ["limit 50"]
    assert "events.ts:10" in elementview._lineage(row)
    doc = {"change": {"commit": "c" * 40}, "ui_changes": report, "items": []}
    local = github._body("owner/repo", doc, {}, {}, {}, None)
    team = prcli._team_review(doc, {}, "https://example.org")
    assert "SQL traced for 1 element (1 partial)" in team and "SQL traced for 1 element (1 partial)" in local
    assert "event_data" in local and "event_data" not in team and "private" not in local
    # The tree differs from HEAD. Explicit revision analysis cannot cite its SQL.
    change.git(project, "add", ".")
    change.git(project, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "limit")
    service.write_text(SERVICE)
    skipped = elements.inspect(project, change.read(project, "HEAD~1", "HEAD"))
    assert not skipped["elements"] and skipped["skipped"]
