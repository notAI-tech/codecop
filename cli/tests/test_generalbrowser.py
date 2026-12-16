"""A lead found during code review must earn a browser-backed verdict."""
import json
import struct
import zlib
from types import SimpleNamespace

import pytest

from codecop import generalbrowser as browser, generalhunt, generalprove, uirender
from codecop.prover import Purse

LEAD = {"id": "G1", "function_at": "Pager.tsx:2", "title": "Go accepts a second page in All mode",
        "proof_route": "none", "pass": "general", "vertical": "logic", "matters": "worth_doing"}

PLAN = {"cannot": "", "app_dir": "", "method": "dev_server", "bin": "vite", "args": [], "path": "/",
        "component": "", "export": "", "props_json": "", "intent": "Pager.tsx:1", "control_steps": [],
        "trigger_steps": [{"action": "click", "selector": "button", "value": ""}],
        "selector": "output", "read": "text", "control": "1 of 1", "expected": "1 of 1", "predicted": "2 of 1"}


class Runner:
    def __init__(self, review="supported"):
        self.review = review

    def run(self, prompt, schema, *args, **kwargs):
        output = PLAN if schema is browser.SCHEMA else {"verdict": self.review, "intent": "Pager.tsx:1", "why": "one page"}
        return SimpleNamespace(output=output, model="test", cost_usd=0.125)


@pytest.fixture
def app(monkeypatch, tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "Pager.tsx").write_text("// All is one page\nexport const Pager = () => <output/>;")
    (root / "package.json").write_text("{}")
    (root / "package-lock.json").write_text("{}")
    monkeypatch.setenv("CODECOP_EXEC_LEVEL", "functions")
    monkeypatch.setenv("CODECOP_EXEC_INSTALL", "1")
    monkeypatch.delenv("CODECOP_CONFIG", raising=False)
    monkeypatch.setattr(browser.X, "runtime", lambda: "test")
    return root


def _png(blank):
    def chunk(tag, raw):
        return struct.pack(">I", len(raw)) + tag + raw + struct.pack(">I", zlib.crc32(tag + raw))
    row = b"\x00" + b"\xff" * 48 + (b"\xff" if blank else b"\x00") * 48
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * 16)) + chunk(b"IEND", b""))


def _render(monkeypatch, control="1 of 1", actual="2 of 1", stable=True, blank=False, missing=False, network=False):
    from codecop.uirender import run

    def render(root, base, profile, probes, **kwargs):
        assert profile["dev_server"]["bin"] == "vite" and "mocks" not in profile
        assert "await probe.shot()" in probes[0]["code"]
        assert kwargs["settings"]["max_clicks"] == 0
        dest = base / "ui/render/page"
        dest.mkdir(parents=True)
        result = dict(control=control, actual=actual, stable=stable)
        (dest / "probe.json").write_text(json.dumps({"result": result}))
        (dest / "shot.png").write_bytes(_png(blank))
        arts = [uirender.artifact(base, dest / "probe.json", "probe")]
        if not missing:
            arts.append(uirender.artifact(base, dest / "shot.png", "screenshot"))
        probe = dict(id="test", ok=True, artifacts=arts, width=1440, result=result)
        variants = [{"network_failures": 1, "unmatched_requests": ["GET /sidebar?user=example"]}] if network else []
        (dest / "result.json").write_text(json.dumps({"state": "rendered", "probes": [probe], "variants": variants}))
        return {"ok": True, "targets": [{"target": "page", "state": "rendered"}]}

    monkeypatch.setattr(run, "render", render)


def test_prove_code_lead_with_no_function_route(app, monkeypatch, tmp_path):
    _render(monkeypatch)
    runner = Runner()
    record = generalprove.prove_one(LEAD, app, tmp_path, runner, Purse(2, 1), generalhunt.SETTINGS, None, review_runner=runner)
    assert record["verdict"] == "reproduced"
    assert record["cost_usd"] == 0.25 and record["calls"] == 2
    finding = generalprove.finding_of(LEAD, record)
    assert finding["outcome"]["evidence"]["reproduced"]
    assert not finding["outcome"]["evidence"]["repair_verified"]
    assert finding["general"]["route"] == "browser"
    arts = finding["evidence"]["artifacts"]
    assert {a["kind"] for a in arts} == {"probe", "screenshot"}
    for a in arts:
        assert a["path"].startswith("ui/artifacts/")
        assert uirender.artifact(tmp_path, tmp_path / a["path"], a["kind"]) == a


@pytest.mark.parametrize("change,review,status", [
    ({"blank": True}, "supported", "unavailable"),
    ({"missing": True}, "supported", "unavailable"),
    ({"control": "Loading"}, "supported", "unavailable"),
    ({"actual": "Unexpected error"}, "supported", "unavailable"),
    ({"stable": False}, "supported", "unavailable"),
    ({"actual": "1 of 1"}, "supported", "not_reproduced"),
    ({}, None, "not_reviewed"),
    ({}, "reject", "set_aside"),
])
def test_review_gates(app, tmp_path, monkeypatch, change, review, status):
    _render(monkeypatch, **change)
    rec = browser.run(LEAD, app, tmp_path, Runner(), Purse(2, 1), generalhunt.SETTINGS, {},
                      review_runner=Runner(review) if review else None)
    assert rec["browser"]["status"] == status
    assert rec["calls"] == (2 if status == "set_aside" else 1)


@pytest.mark.parametrize("key,value", [("CODECOP_EXEC_LEVEL", "snippets"), ("CODECOP_EXEC_FORK", "1"),
                                       ("CODECOP_EXEC_PROVE", "1"), ("CODECOP_EXEC_INSTALL", "0")])
def test_no_call_when_policy_forbids_app(app, tmp_path, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    rec = browser.run(LEAD, app, tmp_path, Runner(), Purse(2, 1), generalhunt.SETTINGS, {})
    assert rec["browser"]["status"] == "unavailable" and not rec.get("calls")


def test_routing_and_profile(app):
    assert not browser.eligible({"title": "Wrong button", "function_at": "server.py:1"})
    assert browser.eligible({"title": "Wrong button", "function_at": "src/actions.js:1"})
    assert browser.eligible({"title": "Wrong result", "act_at": "Form.vue:4"})
    profile = browser._profile(app, {**PLAN, "method": "harness", "component": "Pager.tsx"})
    assert profile["harness"] == {"no_stubs": True}
    for change in ({"intent": "Pager.tsx:1234"}, {"app_dir": ".."}, {"trigger_steps": []},
                   {"trigger_steps": [{"action": "evaluate"}]}, {"predicted": "1 of 1"}):
        with pytest.raises(ValueError):
            browser._profile(app, {**PLAN, **change})


@pytest.mark.parametrize("independent,status", [(True, "reproduced"), (False, "set_aside"), (None, "set_aside")])
def test_requests_must_be_independently_ruled_out(app, tmp_path, monkeypatch, independent, status):
    class Reviewer(Runner):
        def run(self, prompt, schema, *args, **kwargs):
            assert "/sidebar" in prompt and "?user" not in prompt
            answer = super().run(prompt, schema)
            answer.output["independent_of_requests"] = independent
            return answer

    _render(monkeypatch, network=True)
    rec = browser.run(LEAD, app, tmp_path, Runner(), Purse(2, 1), generalhunt.SETTINGS, {}, review_runner=Reviewer())
    assert rec["browser"]["status"] == status
    assert "network" in rec["browser"]["why"]


@pytest.mark.parametrize("repair,status", [(True, "not_reviewed"), (False, "unavailable")])
def test_malformed_plan_gets_at_most_one_retry(app, tmp_path, monkeypatch, repair, status):
    class Planner(Runner):
        calls = 0

        def run(self, prompt, schema, *args, **kwargs):
            if self.calls:
                assert "intent must cite" in prompt
            self.calls += 1
            answer = super().run(prompt, schema)
            if self.calls == 1 or not repair:
                answer.output = {**PLAN, "intent": "missing:1"}
            return answer

    _render(monkeypatch)
    rec = browser.run(LEAD, app, tmp_path, Planner(), Purse(2, 1), generalhunt.SETTINGS, {})
    assert rec["calls"] == 2 and rec["cost_usd"] == 0.25
    assert rec["browser"]["status"] == status


def test_sandbox_staging_excludes_private_files_and_honors_runtime(app):
    from codecop.uirender.run import container_args
    for name in ("local.env", "cert.pem", "credentials.json"):
        (app / name).write_text("dummy")
    files, _, _ = browser.stage.files(app, uirender.settings())
    assert sorted(map(str, files)) == ["Pager.tsx", "package-lock.json", "package.json"]
    args = container_args("docker", {**uirender.settings(), "runtime": "runsc"}, "sandbox")
    assert args[args.index("--runtime") + 1] == "runsc"
