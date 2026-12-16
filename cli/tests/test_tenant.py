"""Rows of one tenant only: scope facts (proofs/scope.py), the two-tenant run (twotenant.py), and settling what the run
cannot (tenant.py): the call path, CodeCop's own agent, a recorded exception; the row's words and the comment line."""

import subprocess
import types
from pathlib import Path

import pytest

from codecop import learnings as L, learnmcp, proofs, statedir
from codecop.proofs import rules, scope as SC, store, tenant as TN, twotenant as TT

SCHEMA = """CREATE TABLE tenants (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE projects (id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES tenants(id), name text NOT NULL);
CREATE TABLE tasks (id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES tenants(id), project_id uuid NOT NULL,
    title text NOT NULL, done boolean NOT NULL DEFAULT false);
"""
DB = '''import psycopg2

conn = psycopg2.connect("dbname=app")


def list_projects(tenant_id):
    cur = conn.cursor()
    cur.execute("SELECT id, name FROM projects WHERE tenant_id = %s ORDER BY name", (tenant_id,))
    return cur.fetchall()


def list_tasks(tenant_id):
    cur = conn.cursor()
    cur.execute("SELECT id, title, done FROM tasks WHERE tenant_id = %s ORDER BY title", (tenant_id,))
    return cur.fetchall()


def project_owned(tenant_id, project_id):
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM projects WHERE tenant_id = %s AND id = %s", (tenant_id, project_id))
    return cur.fetchone() is not None
'''
ROUTES = '''from flask import Flask, abort, g

from . import db

app = Flask(__name__)


def require_project_access(project_id):
    if not db.project_owned(g.tenant_id, project_id):
        abort(404)


@app.get("/projects")
def projects():
    return {"projects": db.list_projects(g.tenant_id)}
'''
DB_NEW = '''

def open_tasks(tenant_id):
    cur = conn.cursor()
    cur.execute("SELECT id, title FROM tasks WHERE tenant_id = %s AND done = false ORDER BY title", (tenant_id,))
    return cur.fetchall()


def project_tasks(project_id):
    cur = conn.cursor()
    cur.execute("SELECT id, title, done FROM tasks WHERE project_id = %s ORDER BY title", (project_id,))
    return cur.fetchall()


def get_task(task_id):
    cur = conn.cursor()
    cur.execute("SELECT id, title, done, project_id FROM tasks WHERE id = %s", (task_id,))
    return cur.fetchone()


def tasks_per_tenant():
    cur = conn.cursor()
    cur.execute("SELECT tenant_id, count(*) AS n FROM tasks GROUP BY tenant_id")
    return cur.fetchall()


def finished_tasks():
    cur = conn.cursor()
    cur.execute("SELECT id FROM tasks WHERE done = true")
    return cur.fetchall()
'''
ROUTES_NEW = '''

@app.get("/tasks/open")
def open_tasks():
    return {"tasks": db.open_tasks(g.tenant_id)}


@app.get("/projects/<project_id>/tasks")
def project_tasks(project_id):
    require_project_access(project_id)
    return {"tasks": db.project_tasks(project_id)}


@app.get("/tasks/<task_id>")
def task_detail(task_id):
    return {"task": db.get_task(task_id)}


@app.get("/admin/report")
def report():
    return {"rows": db.tasks_per_tenant()}
'''
JOBS = '''from . import db


def nightly_cleanup():
    return [r[0] for r in db.finished_tasks()]
'''


def _repo(tmp_path, monkeypatch, schema=SCHEMA, db=DB, routes=ROUTES, change=True, report=True) -> Path:
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],  # noqa: E731
                                    check=True, capture_output=True)
    files = {"schema.sql": schema, "requirements.txt": "flask==3.0.0\npsycopg2-binary==2.9.9\n", "app/__init__.py": "",
             "app/db.py": db, "app/routes.py": routes, **({"codecop.toml": "[prove]\ntenant_report = true\n"} if report else {})}
    for k, v in files.items():
        (repo / k).write_text(v)
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    if change:
        (repo / "app/db.py").write_text(db + DB_NEW)
        (repo / "app/routes.py").write_text(routes + ROUTES_NEW)
        (repo / "app/jobs.py").write_text(JOBS)
    return repo


def _fake_runs(monkeypatch, verdicts: dict):
    """The two-tenant run faked by the statement's function name (the real one is test_the_two_tenant_run_*)."""
    seen = []

    def many(reqs, log=lambda s: None):
        out = []
        for r in reqs:
            seen.append(r)
            sql = r["statement"]["sql"]
            v = next((v for k, v in verdicts.items() if k in sql), "only")
            out.append({"cannot": v[1:]} if v.startswith("!") else {"ok": {"verdict": v, "ids": ["id"], "seconds": 0.1, "tenant_value": v == "leak"}})
        return out
    monkeypatch.setattr(TT, "measure_many", many)
    return seen


VERDICTS = {"done = true": "leak_own", "done = false": "only", "project_id = ": "no_tenant", "WHERE id = ": "no_tenant", "GROUP BY tenant_id": "leak_own"}


def _line_of(root: Path, rel: str, text: str) -> int:
    return (root / rel).read_text().split("\n").index(text) + 1


def _rows(doc: dict) -> dict:
    return {it["symbol"]: it for it in doc["items"] if TN.STATE in (it.get("must_show") or [])}


def _state(it: dict) -> dict:
    return next(p for p in it["proof"] if p["state"] == TN.STATE)


# ---- piece 1: scope facts ---------------------------------------------------------------------------------------------

def test_the_miner_reads_scope_columns_parents_shared_tables_and_says_when_it_cannot_tell():
    tables = [{"name": "orders", "columns": [{"name": "id"}, {"name": "tenant_id"}, {"name": "total"}]},
              {"name": "order_items", "columns": [{"name": "id"}, {"name": "order_id"}, {"name": "sku"}]},
              {"name": "countries", "columns": [{"name": "code"}, {"name": "name"}]},
              {"name": "notes", "columns": [{"name": "id"}, {"name": "owner_id"}, {"name": "user_id"}]},
              {"name": "audit", "columns": [{"name": "id"}, {"name": "run_id"}]},
              {"name": "invoices", "columns": [{"name": "id"}, {"name": "tenant_id"}]}]
    sites = [{"sql": "SELECT * FROM orders WHERE tenant_id = %s", "tables": ["orders"]},
             {"sql": "SELECT * FROM orders o WHERE o.tenant_id = $1 AND o.id = $2", "tables": ["orders"]},
             {"sql": "SELECT * FROM orders WHERE id = ?", "tables": ["orders"]},
             {"sql": "UPDATE invoices SET paid = true WHERE tenant_id = :t AND id = :i", "tables": ["invoices"]},
             {"sql": "SELECT * FROM invoices WHERE tenant_id = «t»", "tables": ["invoices"]}]
    m = SC.mine(tables, sites)
    assert m["orders"]["column"] == "tenant_id" and m["orders"]["how"] == "direct" and "2 of 3" in m["orders"]["basis"]
    assert m["order_items"]["via"] == "order_id -> orders.tenant_id" and m["order_items"]["how"] == "parent"
    assert m["countries"].get("shared") is True
    assert m["notes"]["how"] == "unsure"            # an owner and a user column, no query compares either: a person says
    assert m["audit"]["how"] == "unsure"            # a key that leads to no known table
    assert SC.has_tenants(m)
    assert not SC.has_tenants(SC.mine([tables[2]], []))


def test_scope_values_are_checked_and_said_as_guess_or_a_persons():
    assert rules.clean_scope({"scope": {"table": "orders", "column": "tenant_id; drop"}}) is None
    assert rules.clean_scope({"scope": {"table": "x y", "column": "tenant_id"}}) is None
    v = rules.scope_value("orders", "tenant_id")
    assert v == {"scope": {"table": "orders", "column": "tenant_id", "source": "developer", "basis": "said by the agent"}}
    assert rules.scope_value("items", "order_id -> orders.tenant_id", "user")["scope"]["via"] == "order_id -> orders.tenant_id"
    assert rules.scope_value("countries", "shared")["scope"]["shared"] is True
    with pytest.raises(ValueError):
        rules.scope_value("orders", "tenant id please")
    assert "(guess" in rules.scope_words(v["scope"]) and "said by your user" in rules.scope_words(rules.scope_value("o", "t", "user")["scope"])
    assert "confirmed by ana" in rules.scope_words({**v["scope"], "confirmed_by": "ana"})


def test_facts_are_learnings_a_guess_never_replaces_a_persons_and_the_note_answers_the_ask(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch, change=False)
    mined = {"tasks": {"table": "tasks", "column": "tenant_id", "source": "code", "how": "direct", "basis": "2 of 2 queries on it compare it"}}
    assert SC.record(root, mined) == 1 and SC.record(root, mined) == 0
    got = SC.stored(root)["tasks"]
    assert got["column"] == "tenant_id" and rules.scope_guess(got)
    st = types.SimpleNamespace(learnings=L.Store(root, statedir.out_dir(root, migrate=False)))
    said, _ = learnmcp.write(st, {"kind": "expect", "item": "tasks", "item_kind": "table", "scope": "project_id -> projects.tenant_id",
                                  "source": "user"}, "test")
    assert said.startswith("Updated") and SC.stored(root)["tasks"]["via"] == "project_id -> projects.tenant_id"
    kept, _ = learnmcp.write(st, {"kind": "expect", "item": "tasks", "item_kind": "table", "scope": "tenant_id"}, "test")
    assert kept.startswith("Kept") and SC.stored(root)["tasks"].get("via")
    SC.record(root, {"tasks": {**mined["tasks"], "column": "owner_id"}})        # a later mining never touches a person's fact
    assert SC.stored(root)["tasks"].get("via") == "project_id -> projects.tenant_id"


def test_a_repository_without_tenants_gets_no_tenant_row(tmp_path, monkeypatch):
    schema = "CREATE TABLE tasks (id uuid PRIMARY KEY, title text NOT NULL, done boolean NOT NULL);\n"
    db = DB.replace("tenant_id = %s", "done = %s").replace("projects", "tasks")
    root = _repo(tmp_path, monkeypatch, schema=schema, db=db)
    seen = _fake_runs(monkeypatch, VERDICTS)
    doc = proofs.what_to_prove(root)
    assert not _rows(doc) and "tenant" not in doc and not seen
    assert not any("one tenant" in str(m) for m in doc["expected"]["missing"])


def test_a_table_nobody_can_place_becomes_one_missing_expected_value(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    (root / "schema.sql").write_text(SCHEMA + "CREATE TABLE labels (id uuid PRIMARY KEY, run_id uuid, name text);\n")
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "labels"], check=True)
    (root / "app/db.py").write_text(DB + DB_NEW + '''

def label_names(run_id):
    cur = conn.cursor()
    cur.execute("SELECT name FROM labels WHERE run_id = %s", (run_id,))
    return cur.fetchall()
''')
    _fake_runs(monkeypatch, VERDICTS)
    doc = proofs.what_to_prove(root)
    asks = [m for m in doc["expected"]["missing"] if m.get("scope")]
    assert len(asks) == 1 and "Which column limits rows of `labels` to one tenant? Or are its rows shared?" in asks[0]["line"]
    assert 'scope: "<column>"' in doc["expected"]["how"]
    st = types.SimpleNamespace(learnings=L.Store(root, statedir.out_dir(root, migrate=False)))
    learnmcp.write(st, {"kind": "expect", "item": "labels", "item_kind": "table", "scope": "shared", "source": "user"}, "test")
    doc = proofs.what_to_prove(root)
    assert not [m for m in doc["expected"]["missing"] if m.get("scope")]


# ---- piece 2: the two-tenant run --------------------------------------------------------------------------------------

def test_the_run_reads_what_the_statement_compares_and_pins():
    sql = "SELECT * FROM tasks t JOIN projects p ON p.id = t.project_id WHERE p.tenant_id = {t:uuid} AND t.id = {i:uuid} AND t.done = false"
    assert TT.compared(sql) == {"t": ("projects", "tenant_id"), "i": ("tasks", "id")}
    assert TT._pinned(sql)[("tasks", "done")] is False
    assert TT._pinned("SELECT * FROM m WHERE name LIKE 'A%'")[("m", "name")] == "Ax"
    defs = [{"name": "tasks", "create_sql": "CREATE TABLE tasks (\n  id uuid,\n  project_id uuid\n);"},
            {"name": "projects", "create_sql": "CREATE TABLE projects (\n  id uuid,\n  tenant_id uuid\n);"}]
    assert TT._order(defs, {"tasks": {"via": "project_id -> projects.tenant_id"}}) == ["projects", "tasks"]
    # keys are each tenant's own; other values the same for both (a statement with no tenant condition reads both)
    assert TT._value("uuid", None, "A", "tasks", "id", 0) != TT._value("uuid", None, "B", "tasks", "id", 0)
    assert TT._value("text", None, "A", "tasks", "title", 0) == TT._value("text", None, "B", "tasks", "title", 0)
    assert TT._tenant_value("uuid", "A") != TT._tenant_value("uuid", "B")
    assert "ARRAY['x']" in TT._render("SELECT 1 WHERE id = ANY({ids:Array(String)})", {"ids": "{x}"})
    with pytest.raises(TT.Cannot):
        TT.clean({"schema_version": 1, "engine": "clickhouse", "statement": {"sql": "x"}, "definitions": [], "scopes": {}})


def _req(sql: str, kind: str = "select") -> dict:
    return {"schema_version": 1, "engine": "postgres", "kind": kind, "statement": {"sql": sql, "params": {}},
            "definitions": [{"name": "projects", "create_sql": "CREATE TABLE projects (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, name text);"},
                            {"name": "tasks", "create_sql": "CREATE TABLE tasks (id uuid PRIMARY KEY, tenant_id uuid NOT NULL, "
                                                            "project_id uuid NOT NULL REFERENCES projects(id), title text, done boolean NOT NULL);"}],
            "scopes": {"projects": {"column": "tenant_id"}, "tasks": {"column": "tenant_id"}}}


@pytest.mark.sandbox
def test_the_two_tenant_run_shows_each_outcome_in_one_sandbox():
    got = [g.get("ok", g) for g in TT.measure_many([
        _req("SELECT id, title FROM tasks WHERE tenant_id = {t:uuid} AND done = false"),
        _req("SELECT tenant_id, count(*) FROM tasks GROUP BY tenant_id"),
        _req("SELECT t.title FROM tasks t JOIN projects p ON p.id = t.project_id WHERE p.id = {p:uuid} AND t.tenant_id = {t:uuid}"),
        _req("SELECT title FROM tasks WHERE project_id = {p:uuid}"),
        _req("DELETE FROM tasks WHERE id = {i:uuid}", "delete"),
        _req("UPDATE tasks SET done = true WHERE id = {i:uuid} AND tenant_id = {t:uuid}", "update"),
        _req("SELECT title FROM tasks t JOIN projects p ON p.id = t.project_id WHERE p.tenant_id = {t:uuid} AND t.project_id = {p:uuid}")])]
    assert [g["verdict"] for g in got] == ["only", "leak_own", "only", "no_tenant", "no_tenant", "only", "only"]
    assert got[3]["ids"] == ["project_id"] and got[0]["rows"]["tasks"] == [3, 3]


# ---- piece 3 and 4: settling what the run cannot, and the row ---------------------------------------------------------

def test_the_run_the_call_path_and_no_agent_each_settle_their_rows(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    _fake_runs(monkeypatch, VERDICTS)
    doc = proofs.what_to_prove(root)
    rows = _rows(doc)
    # finished_tasks reads every tenant's rows but only a job reaches it: nothing is said
    assert set(rows) == {"open_tasks", "project_tasks", "get_task", "tasks_per_tenant"}
    assert rows["get_task"]["must_show"] == [TN.STATE]          # a read by id gets a row of its own for this state only
    assert _state(rows["open_tasks"])["result"] == "Returns only the caller's rows (ran with two tenants' data)."
    p = _state(rows["project_tasks"])
    at = _line_of(root, "app/routes.py", "    require_project_access(project_id)")
    assert p["status"] == "shown" and p["result"] == f"Ownership is checked at app/routes.py:{at} before this call."
    assert p["evidence"]["lines"][0]["file"] == "app/routes.py"
    assert _state(rows["get_task"])["status"] == "not_checked" and rows["get_task"]["optional"]
    assert "no agent available to read the call path" in _state(rows["get_task"])["why"]
    bad = _state(rows["tasks_per_tenant"])
    assert bad["status"] == "not_shown" and rows["tasks_per_tenant"]["words"] == "Problem found"
    assert "nothing in the statement limits `tasks` to the caller" in bad["result"] and 'kind: "exception"' in bad["result"]
    assert doc["tenant"]["settled"] == {"run": 1, "path": 1, "agent": 0, "exception": 0, "no_request": 1} and doc["tenant"]["problems"] == 1
    # Optional: not in the Required defaults, offered in the setting
    assert "tenant" not in rules.REQUIRED_DEFAULT and rules.REQUIRED_LABELS["tenant"] == "Rows of one tenant only"
    assert TN.pr_line(doc["items"]) == "1 query can return another tenant's rows"
    # the list again: nothing runs twice
    seen = _fake_runs(monkeypatch, VERDICTS)
    proofs.what_to_prove(root)
    assert not seen


def test_a_recorded_exception_closes_the_row(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    _fake_runs(monkeypatch, VERDICTS)
    st = types.SimpleNamespace(learnings=L.Store(root, statedir.out_dir(root, migrate=False)))
    said, _ = learnmcp.write(st, {"kind": "exception", "topic": "tenant", "path": "app/db.py", "line": 44, "what": "nightly report",
                                  "why": "counts every tenant's tasks for the operators"}, "test")
    assert said.startswith("Saved")
    assert TN.exceptions_for(root, "app/db.py")[0]["confirmed"] is False
    doc = proofs.what_to_prove(root)
    p = _state(_rows(doc)["tasks_per_tenant"])
    assert p["status"] == "shown" and p["result"].startswith("Meant to read all tenants: nightly report (recorded by the agent, not yet confirmed)")
    assert TN.pr_line(doc["items"]) == ""


class FakeRunner:
    repo_only = False

    def __init__(self, answers=None, error=None, cost=0.12):
        self.answers, self.error, self.cost, self.prompts = answers, error, cost, []

    def available(self):
        return True

    def billing_mode(self):
        return "plan"

    def run(self, prompt, schema, cwd, *, model=None, max_budget_usd=None, timeout_s=1800):
        from codecop.agent import AgentError, AgentResult
        assert self.repo_only is True
        if "belongs to the caller's tenant" not in prompt:         # the pick's own pass (Filters, Case): nothing to ask
            return AgentResult(output={"asks": []}, cost_usd=0.0, duration_s=1.0, model="m")
        assert max_budget_usd <= 0.6
        self.prompts.append(prompt)
        if self.error:
            raise AgentError(self.error)
        return AgentResult(output={"answers": self.answers}, cost_usd=self.cost, duration_s=3.0, model="m")


def _with_agent(tmp_path, monkeypatch, answers, routes=ROUTES + ROUTES_NEW):
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "agent")
    root = _repo(tmp_path, monkeypatch)
    (root / "app/routes.py").write_text(routes)
    _fake_runs(monkeypatch, VERDICTS)
    runner = FakeRunner(answers)
    from codecop import agent
    monkeypatch.setattr(agent, "get_runner", lambda *a, **k: runner)
    return root, runner


CHECKED = ROUTES + ROUTES_NEW.replace('''def task_detail(task_id):
    return''', '''def task_detail(task_id):
    task = db.get_task(task_id)
    if task is None or not db.project_owned(g.tenant_id, task[3]):
        abort(404)
    return''')


def test_codecops_agent_cites_a_line_and_codecop_checks_it(tmp_path, monkeypatch):
    at = CHECKED.split("\n").index("    if task is None or not db.project_owned(g.tenant_id, task[3]):") + 1
    root, runner = _with_agent(tmp_path, monkeypatch, [{"id": "q1", "at": f"app/routes.py:{at}", "why": "the task's project is checked"}],
                               CHECKED)
    doc = proofs.what_to_prove(root)
    assert len(runner.prompts) == 1 and "`get_task`" in runner.prompts[0] and "tenant_id" in runner.prompts[0]
    p = _state(_rows(doc)["get_task"])
    assert p["status"] == "shown" and p["result"].startswith(f"Ownership is checked at app/routes.py:{at} (checked by CodeCop's agent).")
    assert doc["tenant"]["settled"]["agent"] == 1 and doc["tenant"]["cost_usd"] == 0.12
    from codecop.proofs import refine as RF
    assert RF._cache_load(root)["pick"]["spent"] == 0.12        # inside the pick's money


def test_a_citation_that_does_not_hold_and_no_citation_are_both_a_problem(tmp_path, monkeypatch):
    # app/db.py:6 exists but lies in list_projects, on no call path to get_task: not believed
    root, runner = _with_agent(tmp_path, monkeypatch, [{"id": "q1", "at": "app/db.py:6", "why": "checked"}])
    doc = proofs.what_to_prove(root)
    p = _state(_rows(doc)["get_task"])
    assert p["status"] == "not_shown" and doc["tenant"]["refused"][0]["at"] == "app/db.py:6"
    assert p["result"].startswith("`get_task` returns another tenant's `tasks` row when given its `id`, and nothing on the way to it checks "
                                  f"the row belongs to the caller (app/db.py:{_line_of(root, 'app/db.py', '    cur.execute(\"SELECT id, title, done, project_id FROM tasks WHERE id = %s\", (task_id,))')}). Add the tenant condition, or check ownership before this call.")
    root2, _ = _with_agent(tmp_path / "two", monkeypatch, [{"id": "q1", "at": None, "why": "nothing checks it"}])
    assert _state(_rows(proofs.what_to_prove(root2))["get_task"])["status"] == "not_shown"


def test_with_the_agent_check_off_the_row_is_not_checked(tmp_path, monkeypatch):
    root, runner = _with_agent(tmp_path, monkeypatch, [])
    (root / "codecop.toml").write_text("[prove]\ntenant_agent = false\ntenant_report = true\n")
    doc = proofs.what_to_prove(root)
    assert not runner.prompts and _state(_rows(doc)["get_task"])["status"] == "not_checked"


def test_the_filters_question_about_the_tenant_is_left_to_the_row():
    rows = [{"file": "app/db.py"}]
    checks = [{"check": "filter", "file": "app/db.py", "symbol": "tenant_id", "what": "Does the tenant filter reach the query?"},
              {"check": "filter", "file": "app/db.py", "symbol": "status", "what": "Does the status filter reach the query?"},
              {"check": "case", "file": "app/db.py", "what": "the tenant of a deleted row"}]
    assert [c.get("symbol") or c["check"] for c in TN.absorb_filters(checks, rows)] == ["status", "case"]


def test_a_fix_clears_the_problem(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    _fake_runs(monkeypatch, VERDICTS)
    assert _state(_rows(proofs.what_to_prove(root))["tasks_per_tenant"])["status"] == "not_shown"
    (root / "app/db.py").write_text((root / "app/db.py").read_text().replace("FROM tasks GROUP BY tenant_id",
                                                                             "FROM tasks WHERE tenant_id = %s GROUP BY tenant_id"))
    _fake_runs(monkeypatch, {"WHERE tenant_id": "only", **VERDICTS})
    doc = proofs.what_to_prove(root)
    assert _state(_rows(doc)["tasks_per_tenant"])["status"] == "shown" and TN.pr_line(doc["items"]) == ""


def test_a_call_most_request_handlers_of_a_folder_make_is_learned_as_the_ownership_check(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "api").mkdir()
    (tmp_path / "api/h.py").write_text("\n".join([
        "def load_space(req):", "    return db.space(req.tenant_id)", "",
        "def a(req):", "    s = load_space(req)", "    return s", "",
        "def b(req):", "    s = load_space(req)", "    return s", "",
        "def c(req):", "    s = load_space(req)", "    return jsonify(s)", ""]))
    fn = lambda i, name, a, b, calls=(): {"id": i, "file": 0, "name": name, "lines": [a, b], "flags": "", "callers": [], "calls": list(calls)}  # noqa: E731
    doc = {"files": ["api/h.py"], "functions": [fn(1, "load_space", 1, 2), fn(2, "a", 4, 6, [1]), fn(3, "b", 8, 10, [1]), fn(4, "c", 12, 14, [1])]}
    g = TN.Graph(doc, tmp_path)
    inv = {"entry_points": [{"kind": "http", "file": "api/h.py", "line": n, "symbol": s} for n, s in ((4, "a"), (8, "b"), (12, "c"))]}
    facts = {"spaces": {"column": "tenant_id"}}
    got = TN.learn_guards(g, inv, facts)
    assert [(x["name"], x["area"]) for x in got] == [("load_space", "api")] and "3 of 3 request handlers" in got[0]["basis"]
    assert TN.known_guards(tmp_path, g, inv, facts) == {"load_space"}
    assert TN.ties("    s = load_space(req)", set(), set(), {"load_space"}) == "calls an ownership check"
    stored = [e for e in L.Store(tmp_path, statedir.out_dir(tmp_path, migrate=False)).load() if rules.clean_guard(e.get("value"))]
    assert len(stored) == 1 and stored[0]["basis"] == "claimed"       # a guess a person confirms on the Knowledge page


def test_by_default_a_problem_is_said_quietly_and_never_on_the_pull_request(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch, report=False)
    _fake_runs(monkeypatch, VERDICTS)
    doc = proofs.what_to_prove(root)
    p = _state(_rows(doc)["tasks_per_tenant"])
    assert p["status"] == "not_checked" and "no ownership check found" in p["why"] and _rows(doc)["tasks_per_tenant"]["words"] != "Problem found"
    assert TN.pr_line(doc["items"]) == "" and doc["tenant"]["problems"] == 0 and doc["tenant"]["quiet_problems"] == 1
