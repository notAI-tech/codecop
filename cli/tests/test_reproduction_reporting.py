"""A reproduced failure survives a missing, failed or rejected repair through report and publication."""

import json

import pytest

from codecop import cicmd, client, generalprove, hunt, reproduction, statedir, uirender
from codecop.kinds import pipeline
from codecop.kinds.transaction import Transaction
from codecop.proofs import github
from test_github_evidence import checkout  # noqa: F401


def browser_finding(out):
    lead = {"id": "G1", "title": "Retry loses selection", "act_at": "web/Panel.tsx:7", "pass": "general"}
    png = out / "test.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"screen")
    art = uirender.publish(out, uirender.artifact(out, png, "screenshot"), "general-G1", {"width": 360})
    rec = {"verdict": "reproduced", "answer": {"route": "browser"}, "browser": {"artifacts": [art], "before": "0 < 1"}}
    return {**generalprove.finding_of(lead, rec), "finding": "T-001"}


def test_browser_report_and_bundle(tmp_path):
    f = browser_finding(tmp_path)
    art = f["evidence"]["artifacts"][0]
    out = Transaction().report_html(None, [f])
    assert "1 failure reproduced · 0 repairs verified" in out and "no verified repair" in out
    assert "0 &lt; 1" in out and art["path"] in out and "Concurrency schedules" not in out
    assert art["sha256"] in client.artifacts_for_upload(tmp_path, [f], 4096)
    assert "Failure reproduced · no verified repair · Browser" in Transaction().handoff(f)
    art["path"] = "javascript:alert(1)"
    assert "javascript" not in Transaction().report_html(None, [f])


@pytest.mark.parametrize("state,verified", [("blocked", False), ("fixed", True), ("not_judged", False)])
def test_hunt_and_ci_use_final_review(tmp_path, state, verified):
    f = browser_finding(tmp_path)
    f.update(status="verified", general={"route": "package", "verdict": "proven"})
    f["outcome"].update(state="fixed", reason="verified")
    f["outcome"]["evidence"]["repair_verified"] = True
    pipeline.save(tmp_path, "transaction", {"findings": [f]})
    hunt.save(tmp_path, {"leads": [{"id": "G1", "pass": "general", "proof": {"reproduced": True, "repair_verified": True},
                                  "taken": {"kind": "transaction", "candidate": f["id"]}}]})
    f["outcome"].update(state=state, reason="verified" if verified else "review_fix_not_proven")
    f["outcome"]["evidence"]["was"] = {"state": "fixed"}
    (tmp_path / "findings.json").write_text(json.dumps({"findings": [f]}))
    uploaded = hunt.for_upload(tmp_path)["leads"][0]
    assert uploaded["proof"]["repair_verified"] is verified
    assert uploaded["proof"]["reproduced"] is (state != "not_judged")
    results = [cicmd.compare([f], [])]
    body = cicmd.render(results, base_branch="main", bases={}, scope=None, agent={}, fail_on="never", reasons=[], project="repo")
    assert cicmd.verified_fixes(results) == int(verified)
    if state == "not_judged":
        assert "Failure reproduced" not in body
    else:
        expected = "Failure reproduced · " + ("repair verified" if verified else "no verified repair")
        assert expected in body and expected in "\n".join(hunt.lines(hunt.view(tmp_path)))


def test_mr_scope_and_evidence_hash(checkout):
    root, document, *_ = checkout
    ch = document["change"]
    out = statedir.out_dir(root)
    out.mkdir(parents=True, exist_ok=True)
    f = browser_finding(out)
    old = {**f, "site": {"file": "web/Panel.tsx", "line": 1}}
    (out / "findings.json").write_text(json.dumps({"repo": {"commit": ch["commit"]}, "findings": [f, old]}))
    scope = out / "scope.json"
    scope.write_text(json.dumps({"scope": {"base": ch["base"], "head": ch["commit"]}}))
    doc, counts, files, labels = github.collect(root, None, False)
    assert len(doc["scan_results"]) == 1
    body = github._body("acme/shop", doc, counts, files, labels, ch["commit"])
    assert "1 failure reproduced · 0 repairs verified" in body and "web/Panel.tsx:7" in body
    assert "Retry loses selection" in body and "Failure reproduced in browser" in body
    assert any(n.endswith(".png") for n in files)
    art = next(reproduction.artifacts(f))
    (out / art["path"]).write_bytes(b"\x89PNG\r\n\x1a\n" + b"changed")
    assert not any(n.endswith(".png") for n in github.collect(root, None, False)[2])
    scope.write_text(json.dumps({"scope": {"base": "stale", "head": ch["commit"]}}))
    assert not github.collect(root, None, False)[0]["scan_results"]
