"""A runtime choice or unconnected client must not turn into a concrete API route."""
from codecop.proofs import elements


def test_hook_literal_binding_and_client_prefix(tmp_path, monkeypatch):
    files = {
        "hooks/index.ts": "export * from './stats';",
        "hooks/stats.ts": """import { useClient } from './client';
export function useStats(id: string, kind: string) {
  const { get } = useClient();
  return useQuery({queryFn: () => get(kind === 'views'
    ? `/sites/${id}/views`
    : `/sites/${id}/events`, {})});
}""",
        "hooks/client.ts": """import { url } from './url';
export function useClient() {
  const full = (path) => {return url(path);};
  return {get: useCallback(async (path) => {return httpGet(full(path));}, [])};
}""",
        "hooks/url.ts": """export function url(path) {
  const prefix = configured ? override : joinPath(root, '/api');
  return joinPath(prefix, path);
}""",
    }
    page = """import {useStats} from './hooks';
function Board() {
  const {data} = useStats(site, KIND);
  return <Table title="Events" data={data}/>;
}"""
    monkeypatch.setattr(elements.change, "base_text", lambda root, ch, file: files.get(file["path"]))

    def extract(kind):
        paths = elements._paths(tmp_path, {}, True)
        (row, _), = elements._extract("Board.tsx", page.replace("KIND", kind), paths).values()
        return row["client"]

    views = extract("'views'")
    assert list(views) == ["/api/sites/[id]/views"]
    steps = next(iter(views.values()))
    assert [(s["file"], s["line"]) for s in steps] == [
        ("Board.tsx", 3), ("hooks/index.ts", 1), ("hooks/stats.ts", 2),
        ("hooks/stats.ts", 5), ("hooks/client.ts", 4), ("hooks/client.ts", 3), ("hooks/url.ts", 2)]
    assert steps[-1]["confidence"] == "inferred"
    assert steps[3]["_method"] == "GET"
    assert list(extract("'events'")) == ["/api/sites/[id]/events"]
    assert not extract("selected")
    assert not extract("...args")
    hook = files["hooks/stats.ts"]
    files["hooks/stats.ts"] = hook.replace("const { get }", "kind = selected; const { get }")
    assert not extract("'views'")
    files["hooks/stats.ts"] = hook
    files["hooks/client.ts"] = files["hooks/client.ts"].replace("full(path)", "full(other)")
    assert not extract("'views'")


def test_query_fetch_method_and_ambiguous_barrel(tmp_path, monkeypatch):
    files = {
        "index.ts": "export {useReport} from './a';",
        "a.ts": """export function useReport() {
            return useQuery({queryFn: () => fetch('/api/reports')});
        }""",
    }
    monkeypatch.setattr(elements.change, "base_text", lambda root, ch, file: files.get(file["path"]))

    def trace():
        return elements._paths(tmp_path, {}, True)("Page.tsx", "useReport", ("./index", "useReport"))

    assert list(trace()) == ["/api/reports"]
    files["index.ts"] = "export * from './a'; export * from './b';"
    files["b.ts"] = files["a.ts"].replace("reports", "other")
    assert not trace()
    files["index.ts"] = "export * from './a';"
    files["a.ts"] = files["a.ts"].replace("reports')", "reports', {method: 'POST'})")
    assert not trace()
