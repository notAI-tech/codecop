from __future__ import annotations

from codecop import caps


def test_cap_is_the_setting_for_an_ordinary_change_and_grows_with_size():
    assert caps.scaled(0.5, 20_000) == 0.5
    assert caps.scaled(0.5, 338_000) == 1.69
    assert caps.scaled(0.5, 5_000_000) == 2.0          # at most MOST times the setting
    assert caps.scaled(0, 5_000_000) == 0              # 0 still means no call
    assert caps.scaled(0.6, 10, unit=4) == 1.5


def test_a_call_out_of_money_is_asked_once_more_with_more():
    asked = []

    def call(usd):
        asked.append(usd)
        if len(asked) == 1:
            return {"error": "AgentError: claude run failed (error_max_budget_usd): stopped", "cost_usd": 0.5, "seconds": 3.0}
        return {"output": {"ok": 1}, "cost_usd": 0.7, "seconds": 4.0}
    got = caps.topped(call, 0.5)
    assert asked == [0.5, 1.0]
    assert got["output"] == {"ok": 1} and got["cost_usd"] == 1.2 and got["topped_up"] == 1.0


def test_no_second_try_for_another_error_or_a_second_shortfall():
    asked = []

    def timeout(usd):
        asked.append(usd)
        return {"error": "TimeoutError: 600 s", "cost_usd": 0.1, "seconds": 600.0}
    assert "topped_up" not in caps.topped(timeout, 0.5) and asked == [0.5]

    asked.clear()

    def short(usd):
        asked.append(usd)
        return {"error": "claude run failed (error_max_budget_usd)", "cost_usd": usd, "seconds": 1.0}
    got = caps.topped(short, 0.5)
    assert asked == [0.5, 1.0] and "error" in got and got["cost_usd"] == 1.5
