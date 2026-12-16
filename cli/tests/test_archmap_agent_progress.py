from codecop.agent import AgentError
from codecop.archmap import cli, linkread, model


def test_calls_report_completed_and_missed_steps_without_prompt_data():
    calls = [
        {"step": "areas", "status": "done"},
        {"step": "arch_areas", "status": "failed", "error": "private"},
        {"step": "arch_page_line", "status": "done"},
        {"step": "arch_line_check", "status": "not_started", "reason": "budget"},
    ]
    assert cli._agent_calls(calls) == {
        "file classification": {"done": 1, "failed": 0, "not_started": 0},
        "areas": {"done": 0, "failed": 1, "not_started": 0},
        "pages": {"done": 1, "failed": 0, "not_started": 1},
    }


def test_link_budget_leaves_map_and_unresolved_route_intact(tmp_path):
    class Exhausted:
        def run(self, *args, **kwargs):
            raise AgentError("budget reached")

    link = {"across_repos": True, "unknown": ["route"], "to": "entry:api/example", "at": "web:call.py:1"}
    m = model.Map("project", links=[link.copy()])
    messages = []
    stats = linkread.run(m, {"web": tmp_path, "api": tmp_path}, Exhausted(), None, messages.append)
    assert stats["unreviewed"] == 1
    assert stats["asked"] == stats["kept"] == stats["unknown"] == 0
    assert m.links == [link]
    assert "budget reached" in messages[0]


def test_report_page_limit(monkeypatch):
    from codecop.archmap import summarize

    m = model.Map("app")
    blocks = [{"calc": True, "kind": "chart", "why": "not_asked"} for _ in range(19)]
    m.product["components"] = {"pages": [{"page": "overview", "blocks": blocks}]}
    monkeypatch.setattr(summarize, "blocks_apply", lambda m: None)
    stats = summarize.blocks_run(m, None, None, estimate=True)
    assert stats["pages"] == 1
    assert stats["deferred"] == 5


def test_missing_verdict_and_interrupted_page_count_as_unchecked(tmp_path):
    from types import SimpleNamespace

    from codecop.archmap import summarize

    class Partial:
        def run(self, prompt, *args, **kwargs):
            if "PAGE second" in prompt:
                raise AgentError("budget reached")
            return SimpleNamespace(cost_usd=0, output={"blocks": [
                {"block": "B1", "verdict": "supported"},
                {"block": "B2", "verdict": "cannot_tell"},
            ]})

    m = model.Map("app")
    m.product["components"] = {"pages": [
        {"page": name, "name": name, "repo": "app", "blocks": [
            {"calc": True, "lines": [1, 2], "file": "chart.js", "kind": "chart", "name": "Chart",
             "summary": {"found": "read", "says": "Counts purchases"}} for _ in range(3)
        ]} for name in ["first", "second"]
    ]}
    stats = summarize.blocks_check(m, Partial(), None, roots={"app": tmp_path})
    assert stats["kept"] == 1
    assert stats["unchecked"] == 5
    assert stats["calls"] == 1
