"""Paired evidence, UI workspaces and the application map."""
import subprocess

import pytest

from codecop import basereplay, cicmd
from codecop.archmap.cli import build_map
from codecop.kinds.ui import flow
from codecop.proofs import reproduced, github
from codecop.uirender import profile, stage


def measured(*before):
    return {"ok": True, "rows": [{"case": i, "expected": 0, "control": i == 0, "before": value}
                                 for i, value in enumerate(before)]}


@pytest.mark.parametrize("previous,origin", [
    ((0, 0, 0), "new"), ((0, 1, 2), "pre_existing"), ((0, 0, 2), "worse"),
    ((1, 1, 2), "unknown"), ((0, 3, 2), "unknown"), ((), "unknown"),
])
def test_paired(previous, origin):
    assert basereplay.classify(measured(0, 1, 2), measured(*previous)) == origin


def test_snapshot(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args], cwd=root).decode().strip()
    git("init", "-q")
    (root / "a").write_text("base")
    (root / "ln").symlink_to("a")
    git("add", ".")
    git("commit", "-qm", "base")
    (root / "a").write_text("head")
    assert basereplay.snapshot(root, git("rev-parse", "HEAD"), tmp_path / "snapshot")
    assert (tmp_path / "snapshot/a").read_text() == "base"
    assert not (tmp_path / "snapshot/ln").exists()


def test_report_labels_nonblocking():
    def issue(origin):
        return {"site": {"file": "a.py", "line": 2}, "kind": "transaction", "finding": origin, "id": origin,
                "title": origin, "severity": "high", "outcome": {"state": "blocked", "reason": "no_variant_proposed",
                "evidence": {"change_origin": origin, "reproduced": True}}}
    def compare(*rows):
        return cicmd.compare(list(rows), [], lines={"a.py": [(2, 2)]})
    disputed = issue("question")
    disputed["outcome"] = {"state": "not_judged", "reason": "transaction.test_pins_it", "evidence": {"check": "Check the assertion"}}
    result = compare(issue("pre_existing"), issue("unknown"), disputed)
    assert not cicmd.threshold([result], "any")
    body = cicmd.render([result], base_branch="main", bases={}, scope=None, agent={}, fail_on="any", reasons=[], project="repo")
    assert "Pre-existing findings" in body and "Origin unconfirmed" in body
    assert "Worth a look" in body and "Check the assertion" in body
    assert compare(issue("worse"))["worse"]
    assert compare(issue("new"))["new"]
    assert flow.SETTINGS["compare_base"]


def test_question_is_separate_from_repairs():
    rows = [{"question": True, "title": "Check formatting", "where": "a:1"},
            {"origin": "pre_existing", "title": "Spacing", "where": "b:2", "method": "Package test",
             "repair_verified": False, "reproduced": True}]
    assert "1 failure reproduced" in github.review_stats({"scan_results": rows}, {})
    assert "Pre-existing" in str(reproduced.lines(rows))
    assert "Worth a look" in str(reproduced.lines(rows))


@pytest.mark.parametrize("lock", ["bun.lock", "bun.lockb"])
def test_bun_workspace(tmp_path, lock):
    (tmp_path / "frontend").mkdir()
    manifests = [tmp_path / "package.json", tmp_path / "frontend/package.json", tmp_path / lock]
    for f in manifests:
        f.write_text("{}")
    assert stage.lockfile(tmp_path, "frontend") == (tmp_path.resolve(), "bun")
    def key():
        return stage.lock_key(tmp_path, "bun", {"image": "test"}, [p.relative_to(tmp_path) for p in manifests])
    first = key()
    manifests[1].write_text('{"dependencies":{}}')
    assert key() != first
    doc = profile._decode_profile({"harness": {"stubs": '{"a":"source"}'}, "targets": [{"props": '{"n":1}'}],
                                   "mocks": [{"json": '[1,2]'}]})
    assert doc["harness"]["stubs"]["a"] == "source"
    assert doc["targets"][0]["props"]["n"] == 1
    assert doc["mocks"][0]["json"] == [1, 2]


def test_mounted_handlers(tmp_path):
    for f, code in {
        "config.py": 'class Config:\n    PREFIX: str = "/v2"\nsettings = Config()',
        "api.py": '''from fastapi import APIRouter
from sqlmodel import SQLModel, Field
class Widget(SQLModel, table=True):
    id: int = Field(primary_key=True)
router = APIRouter(prefix="/items")
@router.post("/")
def create(session, data):
    item = Widget.model_validate(data)
    session.add(item)
    session.commit()
@router.put("/{id}")
def update(session, data, id):
    item = session.get(Widget, id)
    item.sqlmodel_update(data)
    session.add(item)
    session.commit()
@router.get("/{id}")
def read(session, id):
    item = session.get(Widget, id)
    session.add(item)
    session.commit()
    return item
@router.post("/abort")
def abort(session, data):
    item = Widget.model_validate(data)
    session.add(item)
    session.rollback()
    session.commit()
''',
        "main.py": '''from api import router
from config import settings
from web import bp as web_bp
app.include_router(
    router, prefix=settings.PREFIX
)
app.register_blueprint(web_bp, url_prefix="/web")
''',
        "web/__init__.py": 'from flask import Blueprint\nbp = Blueprint("web", __name__, url_prefix="/default")',
        "web/views.py": 'from web import bp\n@bp.route("/hello")\ndef hello(): return "hi"',
    }.items():
        p = tmp_path / f
        p.parent.mkdir(exist_ok=True)
        p.write_text(code)
    m = build_map(tmp_path)
    entries = {e["name"]: e["effects"] for e in m.things.values() if e["type"] == "entry"}
    assert "ANY /web/hello" in entries
    assert entries["POST /v2/items/"] and entries["PUT /v2/items/{id}"]
    assert not entries["GET /v2/items/{id}"]
    assert not entries["POST /v2/items/abort"]


def test_disputed_measurement_reaches_agent():
    from codecop import checks, generalprove
    m = measured(0, 1)
    m["verdict"] = {"trigger_cases": 1, "wrong_before": 1, "wrong_after": None, "control_cases": 1}
    f = generalprove.finding_of({"id": "x", "title": "Spacing", "function_at": "a.js:1"},
                                {"verdict": "owner_question", "owner": "test", "pinned_by_test": "test.js:1",
                                 "answer": {"route": "package"}, "measured": m})
    question, = checks.of_finding(f, {})
    assert "test.js:1" in question["question"] and "Input 1. Observed 1. The scenario assumed 0" in question["question"]
    assert not f["outcome"]["evidence"]["reproduced"]


def test_same_browser_probe_on_base(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from codecop import changed
    monkeypatch.setattr(changed, "ACTIVE", {"base": "a" * 40})
    monkeypatch.setattr(basereplay, "snapshot", lambda root, ref, dest: True)
    monkeypatch.setattr(flow, "_drop_volume", lambda root: None)
    def run(ctx, root, out, profile, job, product):
        assert root != ctx.root and [p["code"] for p in job] == ["observe()"]
        return {"p": {"ok": True, "result": {"passed": True}}}
    monkeypatch.setattr(flow, "run_probes", run)
    proved = {"p": {"state": "shown", "probe": {"code": "observe()", "target": "a"}}}
    flow.compare_base(SimpleNamespace(root=tmp_path, out_dir=tmp_path), [{"ref": "p", "element": {}}],
                      proved, {"targets": [{"id": "a"}]}, None, print)
    assert proved["p"]["on_base"] == "fine"
