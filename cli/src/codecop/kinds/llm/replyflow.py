"""A model's reply followed up through the functions that hand it back, to a fixed point (the json_from_text rule).

The readers follow a wrapper's callers a few hops to rebuild a request's prompt; a reply is often handed back much
further (a client's send, an agent loop, an agent's run, a one-shot helper, the product code that parses it). This pass
asks one question per function instead: does it return a value taken from a model's reply? A function does when a value
it returns comes from a request it sends, or from a call of a function that does; the answer is computed for the whole
repository until nothing changes, so depth is not bounded. Flow is restricted to what a function returns and what it
assigns from it (never a value handed in as an argument), so a parse found this way reads the reply.

Language-neutral: a reader hands in the functions that send a request and return its reply (seeds) and three callbacks
over its own syntax trees. Text only: nothing here runs repository code.
"""

from __future__ import annotations

from typing import Callable, Hashable, Iterable


def follow(seeds: dict[Hashable, set], callers: Callable[[Hashable], Iterable[tuple[Hashable, Hashable]]],
           returns: Callable[[Hashable, Hashable], bool], parses: Callable[[Hashable, Hashable], Iterable[dict]],
           max_fns: int = 20000) -> list[dict]:
    """The parses of a reply's value in functions that get it back from a call, each with the requests it reads.

    seeds:   function -> request ids it sends and returns the reply of.
    callers: function -> (calling function, call) for each call tied to it.
    returns: (function, call) -> the function returns a value taken from what that call returned.
    parses:  (function, call) -> parses of a value taken from what that call returned (dicts with file and line).
    Returns the parse dicts with `requests` (sorted ids); one dict per parse line, the requests of every call it reads."""
    reply: dict = {k: set(v) for k, v in seeds.items() if v}
    got: dict = {}          # function -> call -> request ids the call's value carries
    todo = list(reply)
    seen_fns = set(reply)
    while todo:
        f = todo.pop()
        for g, call in callers(f):
            calls = got.setdefault(g, {})
            have = calls.get(call, set())
            if reply[f] <= have:
                continue
            calls[call] = have | reply[f]
            if not returns(g, call):
                continue
            mine = reply.setdefault(g, set())
            if not calls[call] <= mine:
                mine |= calls[call]
                if g not in seen_fns and len(seen_fns) >= max_fns:
                    continue
                seen_fns.add(g)
                todo.append(g)
    out: dict = {}
    for g, calls in got.items():
        for call, rids in calls.items():
            for p in parses(g, call):
                k = (p.get("file"), p.get("line"))
                if k in out:
                    out[k]["requests"] = sorted(set(out[k]["requests"]) | rids)
                else:
                    out[k] = {**p, "requests": sorted(rids)}
    return list(out.values())
