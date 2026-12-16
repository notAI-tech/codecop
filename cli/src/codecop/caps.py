"""Model caps for one change that follow its size, with one automatic top-up.

A cap in the settings is what a change of ordinary size may spend. A larger change gets more (`scaled`), and a call
that stops because its money ran out is asked once more with more (`topped`), so a large change reads "done" rather
than "not read". The setting stays the lever: every figure here is a multiple of it, and 0 still means no call."""
from __future__ import annotations

from typing import Callable

MOST = 4.0              # a cap grows to at most this many times its setting
UNIT_CHARS = 100_000    # the text of an ordinary change: a cap is its setting up to here, then grows in step
TOPUP = 1.0             # the top-up: the second try gets its cap again plus this share of it


def scaled(base: float, size: float, unit: float = UNIT_CHARS, most: float = MOST) -> float:
    """`base` for a change of at most `unit`, more in step with `size` past it, at most `most` times `base`."""
    base = max(float(base or 0.0), 0.0)
    if not base or unit <= 0:
        return base
    return round(base * min(max(float(size or 0) / unit, 1.0), most), 4)


def out_of_money(error: str) -> bool:
    """Whether a call's error says its cap was reached (the agent CLI's `error_max_budget_usd`, a run budget's refusal)."""
    e = str(error or "").lower()
    return "max_budget" in e or "budget reached" in e or "budget is spent" in e


def topped(call: Callable[[float], dict], cap: float) -> dict:
    """`call(cap)`; when it stopped for money, once more at (1 + TOPUP) times the cap. The costs of both tries are
    summed in `cost_usd`, and `topped_up` is the second try's cap."""
    got = call(cap)
    if "error" not in got or not out_of_money(got["error"]) or cap <= 0:
        return got
    more = round(cap * (1 + TOPUP), 4)
    again = call(more)
    again["cost_usd"] = round(float(again.get("cost_usd") or 0.0) + float(got.get("cost_usd") or 0.0), 4)
    again["seconds"] = round(float(again.get("seconds") or 0.0) + float(got.get("seconds") or 0.0), 1)
    again["topped_up"] = more
    return again
