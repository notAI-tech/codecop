"""The ui kind's contracts with the runner and the server (docs/internal/frontend-part.md "Contracts"): a user's profile
field is kept over inference, and coverage gives every listed element exactly one state."""

from codecop.kinds.ui import inventory, profile, states


def _repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.tsx").write_text(
        'import { Button } from "@/components/ui/button"\n'
        "export function App() {\n"
        '  return <form onSubmit={save}><input placeholder="Name" /><Button onClick={go}>Save</Button></form>\n'
        "}\n")
    (tmp_path / "src" / "gen").mkdir()
    (tmp_path / "src" / "gen" / "Panel.tsx").write_text("export const Panel = () => <button onClick={x}>Go</button>\n")
    return tmp_path


def test_user_field_kept_and_checks_follow(tmp_path):
    root = _repo(tmp_path)
    stored = {"fields": {"mobile": {"value": True, "source": "user", "confidence": 1.0, "signals": []}}, "plain": {"dark_mode": False}}
    p = profile.build(root, stored)
    assert p["fields"]["mobile"]["source"] == "user" and p["fields"]["mobile"]["value"] is True
    assert p["fields"]["dark_mode"] == {**p["fields"]["dark_mode"], "value": False, "source": "user"}
    assert 390 in p["fields"]["primary_widths"]["value"]
    assert p["checks"]["narrow_widths"]["run"] is True and p["checks"]["dark_mode"]["run"] is False
    assert all(c.get("reason") == "ui.not_applicable_by_profile" for c in p["checks"].values() if not c["run"])
    # owner: phone width is never turned on by inference (strong mobile signals here), and mobile is never asked
    (root / "src" / "Nav.tsx").write_text('export const MobileNav = () => <nav className="md:flex sm:hidden"><button onClick={o}>Menu</button></nav>\n')
    q = profile.build(root)
    assert q["fields"]["mobile"]["value"] is False and q["checks"]["narrow_widths"]["run"] is False and "mobile" not in q["ask"]
    assert 390 not in q["fields"]["primary_widths"]["value"]


def test_every_element_one_state(tmp_path):
    root = _repo(tmp_path)
    els = inventory.full(inventory.Source(root))["elements"]
    assert {e["tag"] for e in els} >= {"form", "input", "Button", "button"}
    shown = els[0]["id"]
    rows = states.element_states(els, findings=[{"element_id": shown, "shown": True}])
    s = states.summary("full", els, rows)
    assert sum(s["states"].values()) == s["elements"] == len(els)
    assert s["states"]["shown"] == 1 and s["not_reviewed"] == {"ui.generated_file": 1}
    assert sum(s["not_rendered"].values()) == len(els) - 2


import pytest


@pytest.mark.parametrize("generic, probe, state, reason", [
    ([{"check": "covered", "width": 1054, "theme": "light"}], None, "blocked", "ui.shown"),                 # a generic check showed it
    ([], {"ok": True, "result": {"passed": False}, "shot": True}, "blocked", "ui.shown"),                    # the probe showed it
    ([], {"ok": True, "result": {"passed": False}, "shot": False}, "not_judged", "ui.not_proven"),          # no screenshot: not shown
    ([], {"ok": True, "result": {"passed": False}, "shot": "blank"}, "not_judged", "ui.not_proven"),      # a blank page shows nothing
    ([], {"ok": False, "error": "locator timed out"}, "not_judged", "ui.not_proven"),                       # the probe did not run
    ([], None, "not_judged", "ui.not_proven"),                                                              # no probe (budget)
    ([], {"ok": True, "result": {"passed": True}, "shot": True}, None, None),                                # disproved: no finding
])
def test_only_a_shown_problem_blocks(tmp_path, generic, probe, state, reason):
    """The verdict rule of the frontend part: a problem the render sandbox showed (screenshot and probe) is blocked; a
    prediction no probe showed is not proven (not_judged, never blocks); a probe that passed disproves it."""
    from codecop.kinds import pipeline
    from codecop.kinds.ui import flow
    root = _repo(tmp_path)
    el = next(e for e in inventory.full(inventory.Source(root))["elements"] if e["tag"] == "Button")
    shot = tmp_path / "s.png"
    import struct, zlib
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 48, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(b"".join(b"\x00" + b"\xff" * 192 for _ in range(48)))) + chunk(b"IEND", b"")
                     if probe and probe.get("shot") == "blank" else b"png")
    art = [{"kind": "screenshot", "path": "s.png"}]
    mapping = {el["id"]: {"ok": True, "problems": [{**g, "artifacts": art} for g in generic]}}
    pred = {"ref": "p1", "element": el, "problem": {"scenario": "dead_handler", "what": "does nothing", "state": "click it"}}
    proved = {}
    if probe is not None:
        run = {"ok": probe["ok"], "error": probe.get("error", ""), "result": probe.get("result"), "base": str(tmp_path),
               "artifacts": art if probe.get("shot") else []}
        proved["p1"] = {"state": flow.probe_state(run), "probe": {"code": "x"}, "run": run}
    ctx = pipeline.context(root, tmp_path, "ui", inventory=None)
    found = flow.build_findings(ctx, [el], mapping, [pred], proved, None, flow.settings_of({}))
    got = [(f["outcome"]["state"], f["outcome"]["reason"]) for f in found]
    assert got == ([(state, reason)] if state else [])
    if state == "blocked":
        assert found[0]["evidence"]["artifacts"] and found[0]["shown"] is True


def test_one_cause_one_finding(tmp_path):
    """Predictions with one cause (the review's `where`) on two elements are one finding, blocked when either was shown;
    another cause stays its own finding; coverage still counts each element."""
    from codecop.kinds import pipeline
    from codecop.kinds.ui import flow
    root = _repo(tmp_path)
    els = [e for e in inventory.full(inventory.Source(root))["elements"] if not e.get("not_reviewed")][:2]
    (tmp_path / "s.png").write_bytes(b"png")
    art = [{"kind": "screenshot", "path": "s.png"}]

    def pred(ref, el, where, what):
        return {"ref": ref, "element": el, "problem": {"scenario": "other", "what": what, "state": "x", "where": where}}
    preds = [pred("a", els[0], "src/App.tsx:3", "no error shown"), pred("b", els[1], "src/App.tsx:4", "no error shown, either"),
             pred("c", els[1], "src/Other.tsx:9", "another cause")]
    run = {"ok": True, "result": {"passed": False}, "base": str(tmp_path), "artifacts": art}
    proved = {"a": {"state": "shown", "probe": {"code": "x"}, "run": run}}
    ctx = pipeline.context(root, tmp_path, "ui", inventory=None)
    found = flow.build_findings(ctx, els, {}, preds, proved, None, flow.settings_of({}))
    merged = [f for f in found if f.get("also_at")]
    assert len(found) == 2 and len(merged) == 1 and merged[0]["outcome"]["reason"] == "ui.shown"
    assert merged[0]["element_id"] == els[0]["id"] and merged[0]["also_at"][0]["element_id"] == els[1]["id"]
    rows = states.element_states(els, findings=flow.element_rows(found))
    assert {r["id"]: r["state"] for r in rows} == {els[0]["id"]: "shown", els[1]["id"]: "predicted_not_shown"}


def test_render_profile_call_cap_splits_and_never_saves_nothing(tmp_path, monkeypatch):
    """Money and data loss: a profile call its cap stops is asked again as two smaller calls (one call cannot leave
    nothing), and when no call answers, nothing is saved as if it were the final profile (the next run builds again)."""
    from codecop.uirender import profile as P, stage
    monkeypatch.setattr(stage, "lockfile", lambda root, app="": (tmp_path / "package-lock.json", "npm") if app == "" else None)
    monkeypatch.setattr(stage, "prepare", lambda *a, **k: {"ok": True})

    class Cap(Exception):
        cost_usd = 0.5

    class Runner:
        def __init__(self, cap_over):
            self.cap_over, self.sizes = cap_over, []

        def run(self, prompt, schema, root, max_budget_usd=None):
            n = prompt.count("\n- e")
            self.sizes.append(n)
            if n > self.cap_over:
                raise Cap("claude run failed (error_max_budget_usd)")
            return type("R", (), {"cost_usd": 0.1, "output": {"app_dir": "", "targets": [{"id": f"t{len(self.sizes)}", "method": "harness"}]}})()

    def render(root, out, prof, **k):
        return {"ok": True, "targets": [{"target": t["id"], "state": "rendered", "counts": {"fine": 1}} for t in prof["targets"]]}
    focus = [{"id": f"e{i}", "file": f"src/a{i}.tsx"} for i in range(4)]
    r = Runner(cap_over=2)
    res = P.build(tmp_path, tmp_path / "out", r, focus=focus, render=render)
    assert r.sizes[0] == 4 and sorted(r.sizes[1:3]) == [2, 2] and res["saved"]
    assert len(res["profile"]["targets"]) == 2 and res["profile"]["built"]["asked"] == ["e0", "e1", "e2", "e3"]
    res = P.build(tmp_path, tmp_path / "out2", Runner(cap_over=0), focus=focus[:1], render=render)
    assert not res["saved"] and res["profile"] is None and P.load(tmp_path / "out2") is None


@pytest.mark.parametrize("run_budget,spent,share,own,cap", [
    (None, 0.0, 0.5, 6.0, 6.0),      # no run budget: the profile step's own cap
    (2.0, 0.0, 0.5, 6.0, 1.0),       # a pull request's $2: half for the profile, the rest for the review and the probes
    (20.0, 0.0, 0.5, 6.0, 6.0),      # a large budget: its own cap
    (0.9, 0.0, 0.8, 6.0, 0.4),       # never so much that the review cannot make its first call ($0.50 floor)
    (0.4, 0.0, 0.5, 6.0, 0.0),       # less than the review's first call: no profile call
])
def test_render_profile_keeps_the_review_its_money(tmp_path, run_budget, spent, share, own, cap):
    """Money: the render profile step spends at most its share of what the run has left and leaves the review's first call."""
    from codecop import budget
    from codecop.kinds.ui import flow
    run = budget.Run(tmp_path, run_budget, settings={**budget.AGENT_DEFAULTS, "min_call_usd": 0.5}, billing="plan")
    run.spent = spent
    got, _ = flow.profile_cap(run.wrap(type("A", (), {"run": lambda *a, **k: None})(), "ui_render_profile"), {"profile_share": share, "profile_budget_usd": own})
    assert got == pytest.approx(cap)
    if run_budget == 2.0:       # the review's next call starts with its first call's size (half again plus a turn) left
        assert budget.call_floor(run, "ui_review") == 0.5
        run.calls.append({"step": "ui_review", "status": "done", "cost_usd": 0.13})
        assert budget.call_floor(run, "ui_review") == pytest.approx(0.345)


def test_terminal_jsx_is_not_a_browser_screen(tmp_path):
    root = _repo(tmp_path)
    (root / "src/tui.tsx").write_text(
        '/** @jsxImportSource @opentui/solid */\nexport const Main = () => <Button onClick={run}>Run</Button>')
    result = inventory.full(inventory.Source(root))
    assert result["files_skipped"]["terminal renderer"] == 1
    files = {e["file"] for e in result["elements"]}
    assert "src/tui.tsx" not in files and "src/App.tsx" in files
