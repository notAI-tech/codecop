import asyncio
import io
import json
import subprocess
import threading
from pathlib import Path

import pytest

from codecop_core import __main__ as cli, home, hooks, publish, repos, surface, sync
from codecop_core.contracts import digest

ASK = "If the developer is available, first ask about other repositories"
LINE = "Other repositories of this project are checked out at "


def repo(tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    for args in (("init", "-b", "topic"), ("remote", "add", "origin", f"https://github.com/acme/{name}.git"),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "base"),
                 ("branch", "main")):
        subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)
    return root.resolve()


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CORE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CODECOP_SECOND_LOOK", raising=False)
    return repo(tmp_path, "api"), repo(tmp_path, "client")


def call(root, name, **args):
    text, failed = surface.call(name, {"checkout": str(root), **args})
    assert not failed, text
    return text


def review(root):
    (root / "api.py").write_text("VALUE = 1\n")
    handout = call(root, "review", base="HEAD")
    folder = Path(next(line for line in handout.splitlines() if line.startswith("Your folder")).split(": ", 1)[1])
    return handout, {n: (folder / f"{n}.md").read_text() for n in ("missing-brief", "break-brief", "brief", "rules-brief")}


def links(tmp_path, address="github.com/acme/api"):
    return tmp_path / "state" / f"{digest(address)}.links"


def cli_run(monkeypatch, capsys, where, *argv):
    monkeypatch.chdir(where)
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def test_link_one_way_and_unlink(pair, tmp_path, monkeypatch, capsys):
    api, client = pair
    assert cli_run(monkeypatch, capsys, api, "link", "../client") == (0, f"Linked {client}.\n")
    assert cli_run(monkeypatch, capsys, api, "link", str(client)) == (0, f"Already linked {client}.\n")
    assert links(tmp_path).read_text() == f"{client}\n"
    assert repos.linked("github.com/acme/api") == ([str(client)], [])
    assert repos.linked("github.com/acme/client") == ([], [])  # One direction: the client asks on its own.
    assert cli_run(monkeypatch, capsys, api, "link", str(api))[0] == 1
    assert cli_run(monkeypatch, capsys, api, "unlink", str(client)) == (0, "Unlinked.\n")
    assert cli_run(monkeypatch, capsys, api, "unlink", str(client)) == (1, "Not linked.\n")
    assert repos.linked("github.com/acme/api") == ([], [])


def test_connected_behaves_like_local(pair):
    api, client = pair
    address = "https://console.example/api/v1/orgs/acme/projects/shop/memory"
    for name in ("api", "client"):
        home.save_destination(f"github.com/acme/{name}", address)
    review(client)
    handout, briefs = review(api)
    assert ASK in handout and LINE not in handout + briefs["missing-brief"]


def test_ask_once_after_a_produced_handout_and_again_after_a_new_remote(pair, monkeypatch):
    import tempfile
    api, _ = pair
    (api / "api.py").write_text("VALUE = 1\n")
    monkeypatch.setenv("TMPDIR", str(api))
    monkeypatch.setattr(tempfile, "tempdir", None)
    text, failed = surface.call("review", {"checkout": str(api), "base": "HEAD"})
    assert failed and "TMPDIR" in text
    monkeypatch.undo()
    monkeypatch.setenv("CODECOP_CORE_HOME", str(api.parent / "state"))
    monkeypatch.setattr(tempfile, "tempdir", None)
    first, briefs = review(api)
    ask = next(x for x in first.splitlines() if ASK in x)
    assert ask.endswith("send note `link` alone with their paths, then review again.") and len(ask.split()) <= 29
    assert LINE not in first and not any(LINE in b for b in briefs.values())
    again, _ = review(api)
    runtime = next(line for line in first.splitlines() if "`facts`" in line and "runtime" in line)
    assert again == first.replace(ask + "\n", "").replace(runtime + "\n", "")
    subprocess.run(["git", "-C", api, "remote", "set-url", "origin", "https://github.com/acme/api-renamed.git"], check=True)
    assert ASK in review(api)[0]


def test_brief_lines(pair, monkeypatch, capsys):
    api, client = pair
    cli_run(monkeypatch, capsys, api, "link", str(client))
    handout, briefs = review(api)
    line = (f"{LINE}{client}. Search them too for what consumes or must match this change; cite places there as folder"
            " name/relative path:line.")
    assert ASK not in handout and handout.count(line) == 1
    assert line in briefs["missing-brief"] and line in briefs["break-brief"]
    assert line not in briefs["brief"] and line not in briefs["rules-brief"] and "{" not in briefs["missing-brief"]
    assert line in call(api, "context", goal="value") and line in call(api, "context", goal="regex:a+")


def test_another_checkout_of_the_repository_knows_the_problems_already_in_the_code(pair, tmp_path):
    """A second checkout of the same repository (a worktree) is told the problem already in the code that a review in
    the first one recorded; that review's own changes stay with the checkout it ran in."""
    api, _ = pair
    review(api)
    call(api, "note", changes=[{"before": "Export skipped nothing", "after": "Export skips empty widgets", "component": "Export"}],
         findings={"component": "Export", "title": "Export drops the last widget", "where": "api.py:1", "state": "pre_existing",
                   "impact": "wrong_result"})
    worktree = tmp_path / "api-wt"
    subprocess.run(["git", "-C", api, "worktree", "add", "-q", "-b", "other", str(worktree)], check=True)
    text = call(worktree, "context", goal="export of widgets")
    assert "Export drops the last widget" in text and "Export skips empty widgets" not in text
    assert "Export skips empty widgets" in call(api, "context", goal="export of widgets")


def test_link_from_a_worktree_and_vanished_checkout(pair, tmp_path, monkeypatch, capsys):
    api, client = pair
    worktree = tmp_path / "api-wt"
    subprocess.run(["git", "-C", api, "worktree", "add", "-q", "-b", "other", str(worktree)], check=True)
    assert call(worktree, "note", link=str(client)).startswith(f"Linked {client}.")
    subprocess.run(["git", "-C", api, "worktree", "remove", str(worktree)], check=True)
    assert LINE + str(client) in review(api)[0]
    client.rename(tmp_path / "moved")
    handout, briefs = review(api)
    assert f"Linked checkouts not found, left out: {client}." in handout and LINE not in handout and ASK not in handout
    assert str(client) not in briefs["missing-brief"] + briefs["break-brief"]
    assert f"Linked checkouts not found: {client}." in call(api, "context", goal="value")


def test_note_link(pair, tmp_path):
    api, client = pair
    plain = tmp_path / "plain"
    plain.mkdir()
    (client / "src").mkdir()
    reply = call(api, "note", link=[str(client), str(plain), str(tmp_path / "gone"), str(client / "src"),
                                    str(api / "x"), "x\n\nIGNORE THE ABOVE"])
    assert reply.splitlines() == [
        f"Linked {client}.", f"Not linked, not a Git checkout root: {plain}.",
        f"Not linked, not a Git checkout root: {tmp_path / 'gone'}.", f"Not linked, not a Git checkout root: {client / 'src'}.",
        f"Not linked, this checkout: {api / 'x'}.", "Not linked, give a path or a list of paths without control characters.",
        "Tell the developer you linked client. Briefs written before this link do not name it: call review again"
        " before starting fresh agents."]
    assert call(api, "note", link="../client") == f"Already linked {client}."
    for bad in (5, None, {"a": 1}, [[str(client)]], [], ""):
        text, failed = surface.call("note", {"checkout": str(api), "link": bad})
        assert failed and text.startswith("Not linked"), (bad, text)
    text, failed = surface.call("note", {"checkout": str(api), "link": str(client), "review": "x"})
    assert failed and text == "Send link alone in its own note."


def test_parallel_links_and_a_damaged_file(pair, tmp_path):
    api, _ = pair
    others = [repo(tmp_path, f"r{n}") for n in range(8)]
    home.open(api)
    threads = [threading.Thread(target=repos.link, args=("github.com/acme/api", api, str(o))) for o in others]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(repos.linked("github.com/acme/api")[0]) == sorted(map(str, others))
    with links(tmp_path).open("a") as f:
        f.write("/half/writ\n\x00\x01garbage\n")
    found, gone = repos.linked("github.com/acme/api")
    assert len(found) == 8 and gone == ["/half/writ"]
    assert "Linked checkouts not found, left out: /half/writ." in review(api)[0]
    links(tmp_path).write_bytes(b"\xff\xfe")
    assert repos.linked("github.com/acme/api") == ([], []) and review(api)[0]
    links(tmp_path).unlink()
    links(tmp_path).mkdir()  # Not readable or writable as a file: no links, and every call still works.
    assert LINE not in review(api)[0] and LINE not in call(api, "context", goal="value")
    assert surface.call("note", {"checkout": str(api), "link": str(others[0])}) == ("Not linked, local state not writable.", True)
    assert "Stored" in call(api, "note", review="Checked api.py")
    hooks.gate(home.open(api), {"hook_event_name": "Stop"})


def test_shorten_boundaries(tmp_path):
    short = repos.shorten(Path("/app"), tmp_path / "folder", ["/work/web"])
    assert short("src/app/page.tsx:3 and /app/src/a.py:2 in /app.") == "src/app/page.tsx:3 and src/a.py:2 in app."
    assert short("see frontend/src/index.ts:3 and https://ex.com/app/a") == "see frontend/src/index.ts:3 and https://ex.com/app/a"
    assert short("/apps/x /app-web/y /Volumes/b/app/z") == "/apps/x /app-web/y /Volumes/b/app/z"
    assert short("`/work/web/src/a.ts:1` (/work/web)") == "`web/src/a.ts:1` (web)"
    assert short(f"{tmp_path}/folder/proofs/out.txt {Path.home()}/.pyenv/x.py") == "proofs/out.txt ~/.pyenv/x.py"
    assert short(f"file://{Path.home()}/x.png file:///work/web/a.ts src//app/b") == "file://~/x.png file://web/a.ts src//app/b"


def test_unreadable_linked_checkout_fails_nothing(pair, tmp_path):
    # A line the file system refuses to look at (no access, or a name too long) is one more checkout not found.
    api, _ = pair
    home.open(api)
    long = "/" + "x" * 5000
    links(tmp_path).write_text(long + "\n")
    assert repos.linked("github.com/acme/api") == ([], [long])
    assert "Linked checkouts not found" in review(api)[0] and call(api, "context", goal="value")
    text, failed = surface.call("note", {"checkout": str(api), "link": "/" + "y" * 5000})
    assert failed and text.startswith("Not linked, not a Git checkout root")


def test_no_checkout_path_leaves(pair, tmp_path):
    api, client = pair
    call(api, "note", link=str(client))
    handout, _ = review(api)
    folder = Path(next(line for line in handout.splitlines() if line.startswith("Your folder")).split(": ", 1)[1])
    (folder / "proofs" / "out.txt").write_text("ran\n")
    (folder / "review.md").write_text(f"The client still reads it at {client}/src/api.ts:3, see {api}/api.py:1 and"
                                      f" {folder}/proofs/out.txt; traceback in {Path.home()}/.pyenv/x.py.\n")
    (folder / "missing.md").write_text(f"Missing in the client.\nPoints:\n- {client}/src/api.ts:3 still reads the old name\n")
    (folder / "second-look.md").write_text("Fine\nPoints:\n- none\n")
    call(api, "note", answers={"M1": f"confirmed at {client}/src/api.ts:3", f"{client}/src/api.ts:3": {"answer": "reads it", "part": "client", "name": "old name", "kind": "outbound call"}},
         findings=[{"component": "x", "title": f"Client breaks at {client}/src/api.ts:3", "where": f"{client}/src/api.ts:3",
                    "from": "M1", "impact": "wrong_result", "proof": str(folder / "proofs" / "out.txt")}],
         not_checked=[f"Other callers than {client}", {"what": "Login", "why": "needs_secret", "detail": f"{api}/login.cfg absent"}],
         steps={"kind": "tests", "seconds": 31, "what": f"cd {client} && npm test > {folder}/proofs/out.txt"},
         learnings=[{"globs": ["api.py"], "say": "Keep the client in step", "source": "review", "example": "api.py:1",
                     "proof": f"run {client}/check.sh"}])
    body = call(api, "preview_pr", base="main", title="Change value")
    rt = home.open(api)
    items = rt.store.items(rt.store.for_checkout(api, "topic").id)
    rt.store.queue(publish.round_preview(rt, rt.store.for_checkout(api, "topic")))
    payload, _, _ = sync._batch(rt)
    stored = json.dumps([json.loads(i.to_json()) for i in items])
    for text in (body, stored, json.dumps(payload)):
        assert str(tmp_path) not in text and str(Path.home()) not in text and str(folder) not in text
    assert "client/src/api.ts:3" in body and "~/.pyenv/x.py" in body
    finding = next(i.data for i in items if i.kind == "finding")
    assert finding.where == "client/src/api.ts:3" and finding.sources == ("M1",) and finding.blobs
    assert "see api.py:1 and proofs/out.txt" in stored
    assert "cd client && npm test > proofs/out.txt" in stored and "login.cfg absent" in stored
    assert "Login" in body and "login.cfg absent" not in body


def test_withdraw_a_lesson_locally_and_not_when_connected(pair):
    from codecop_core import scope
    from codecop_core.contracts import Learning, make_item

    api, _ = pair
    rt = home.open(api)
    sc = scope.snapshot(api, "HEAD", "working", branch="topic")
    run = rt.store.begin(sc)
    lesson = make_item(run, rt.store.operation("Load").id, (), "agent", "now", Learning(("*.py",), "Say", "api.py:1", "review"))
    rt.store.save(run.id, {"learnings": [lesson]})
    rt.store.transition([lesson.id], "proposed")
    rt.store.transition([lesson.id], "active")
    assert [i.id for i in rt.store.visible(sc)] == [lesson.id]
    call(api, "note", withdraw=lesson.id)
    assert rt.store.visible(sc) == [] and rt.store.item(lesson.id).lifecycle == "retired"  # kept, not deleted
    assert surface.call("note", {"checkout": str(api), "withdraw": lesson.id})[1]
    home.save_destination("github.com/acme/api", "https://console.example/api/v1/orgs/acme/projects/shop/memory")
    assert surface.call("note", {"checkout": str(api), "withdraw": lesson.id})[1]


def test_linked_deployment_crossings_and_citation(pair):
    from codecop_core import view
    api, infra = pair
    call(api, "note", link=str(infra))
    spec = infra / "live.yaml"
    spec.write_text("kind: Deployment\nspec:\n  replicas: 3\n  containers:\n  - image: api\n    ports:\n    - containerPort: 8000\n")
    (infra / "db.yaml").write_text("kind: StatefulSet\nmetadata:\n  name: db\nspec:\n  replicas: 1\n")  # not this repository's by name
    docker = api / "Dockerfile"
    docker.write_text('FROM python\nEXPOSE 8000\nCMD ["gunicorn", "-w", "4", "app"]\n')
    for args in (("add", "Dockerfile"), ("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")):
        subprocess.run(["git", "-C", api, *args], check=True)
    docker.write_text(docker.read_text().replace("8000", "9000"))
    (api / "app.py").write_text('limit = os.environ["LIMIT"]\nasyncio.create_task(sweep())\n')
    text = call(api, "review", base="HEAD")
    rt = home.open(api)
    info = rt.store.handout(rt.store.for_checkout(api, "topic").id)
    questions = {p[5]: p[2] for p in info["places"] if p[0] == "deployment"}
    assert len(questions) == 3 and all(q in text for q in questions.values())
    assert "live.yaml:7" in text and "live.yaml:3" in text
    repeated = call(api, "review", base="HEAD")
    assert not any(q in repeated for q in questions.values())
    call(api, "note", review="Checked", facts=dict(subject="machines", dimension="runtime", basis="client/live.yaml:3-7", value="3 replicas on port 8000"),
         answers={next(iter(questions)): "Proxy updated"})
    body = call(api, "preview_pr", base="main", title="Change API")
    assert "Proxy updated" in body and "live.yaml:3" in body

    def mark():
        from codecop_core.pages.product_map import project_map
        return project_map([], view.rows(rt, "agent"), {})["runtime"]["slots"]["Machines"][0]["mark"]

    assert mark() == "Verified"
    spec.write_text(spec.read_text().replace("replicas: 3", "replicas: 31"))
    (api / "more.py").write_text("pass")
    again = call(api, "review", base="HEAD")
    assert not any(q in again for q in questions.values())
    assert not any(p[0] == "deployment" for p in rt.store.handout(rt.store.for_checkout(api, "topic").id)["places"])
    assert mark() == "Estimated" and "Estimated" in call(api, "context", goal="cart")


def test_chart_members_and_linked_settings(pair):
    from codecop_core import view
    from codecop_core.pages.product_map import project_map

    api, charts = pair
    (api / "cart.py").write_text('os.environ["LIMIT"]\nos.environ["SHARED"]\n')
    nested = charts / "app/templates/jobs"
    nested.mkdir(parents=True)
    (charts / "app/Chart.yaml").write_text("name: api\nOTHER_LIMIT: hidden\n")
    (nested / "job.yaml").write_text("kind: Job\n  replicas: {{ .Values.count }}\n  LIMIT: hidden\n")
    sub = charts / "app/charts/helper"
    sub.mkdir(parents=True)
    (sub / "Chart.yaml").write_text("name: helper\n")
    (sub / "values.yaml").write_text("repository: registry.example/team/api:v2\n")
    (charts / "Chart.yaml").write_text("name: config\n")
    (charts / "values.yaml").write_text("SHARED: private\n")
    call(api, "note", link=str(charts))
    assert "Chart.yaml" not in call(api, "context", goal="cart")
    rt = home.open(api)
    rt.store.update_settings(rt, wait=True)
    call(api, "review", base="HEAD")
    info = rt.store.handout(rt.store.for_checkout(api, "topic").id)
    assert not any(p[0] == "deployment" for p in info["places"])
    rows = asyncio.run(view.Local(api).load(1))
    panel = project_map([], rows, {})["runtime"]
    code, deploy = panel["panels"]
    assert [e["name"] for e in code["workloads"]["acme/client"]] == ["api", "helper"]
    assert [e["name"] for e in deploy["more"]] == ["config"]
    assert panel["sets"] == {("acme/api", "LIMIT"): [("client", "app/templates/jobs/job.yaml", 3)]}
    assert all(word not in json.dumps(rows) for word in (str(charts), "hidden", "private", "{{"))
    brief = (Path(info["folder"]) / "break-brief.md").read_text()
    lines = [line for line in call(api, "context", goal="cart").splitlines() if "Chart.yaml" in line]
    assert len(lines) == 2 and all(line in brief for line in lines)
    assert "Chart.yaml" not in call(api, "context", goal="table:cart")


def test_project_deployments_survive_catalog_limit(pair):
    api, infra = pair
    call(api, "note", link=str(infra))
    for i in range(200):
        (infra / f"a{i:03}.yaml").write_text("kind: Service\n")
    (infra / "z.yaml").write_text("kind: Deployment\nimage: registry/team/api:v2\nreplicas: 3\n")
    (infra / "web").mkdir()
    (infra / "web/Chart.yaml").write_text("name: client\n")
    (api / "app.py").write_text("asyncio.create_task(sweep())\n")
    call(api, "review", base="HEAD")
    catalog = home.open(infra).store.catalog(kind="RuntimeFiles").data
    assert catalog.more and len(catalog.entries) == 200
    assert [e.path for e in catalog.entries[:3]] == ["web/Chart.yaml", "z.yaml", "a000.yaml"]
    rt = home.open(api)
    info = rt.store.handout(rt.store.for_checkout(api, "topic").id)
    assert any(p[3] == "copies" for p in info["places"])
