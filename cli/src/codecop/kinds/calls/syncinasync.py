"""A synchronous client call inside `async def` (scenario `blocking_in_async`), Python `ast`: the call waits on the network
on the event loop's own thread, so every other task of the loop waits with it.

  an LLM SDK's sync client   `OpenAI()` / `AzureOpenAI()` / `Anthropic()` (not the `Async*` class): `client.chat.completions.create(...)`
  a sync HTTP client         `requests.Session` / `httpx.Client` held on `self`, at module level or as a typed parameter
  a boto3 client             any method that calls the service (presigned URLs, paginators and waiters are local)

The client is read where it is built or typed (pyclients.py), also through a wrapper that is handed it
(`instructor.from_openai(OpenAI())`). Not a site: a call handed to a thread (`asyncio.to_thread(client.x, ...)` passes the
method, it does not call it), a call inside a lambda or a nested sync function (run elsewhere).

Replayed as the blocking HTTP call the client makes inside (`replay_as`): httpx for the SDKs, requests for boto3 (both end
in a blocking socket read); the call's own duration is a stated stand-in.
"""

from __future__ import annotations

import ast
import re

from .extract import HTTP_VERBS, _canon
from .inloop import SDK_METHODS
from .pyclients import Clients

SYNC_SDK = {"openai.OpenAI": "openai", "openai.AzureOpenAI": "openai", "anthropic.Anthropic": "anthropic"}
SYNC_HTTP = {"requests.Session": "requests", "requests.session": "requests", "httpx.Client": "httpx"}
BOTO = {"boto3.client": "boto3", "boto3.resource": "boto3"}
BOTO_LOCAL = {"generate_presigned_url", "generate_presigned_post", "get_paginator", "get_waiter", "can_paginate", "close"}
KNOWN = set(SYNC_SDK) | set(SYNC_HTTP) | set(BOTO)
TRIGGER = re.compile(r"\basync\s+def\b")
LIBS = re.compile(r"openai|anthropic|OpenAI|Anthropic|requests|httpx|boto3")


def hop_sites(root, by_lang: dict, log=None) -> list[dict]:
    """A sleep, a child process or a synchronous HTTP call that an async function reaches through synchronous functions
    of the repository (Python and Node; the rules are kinds/loop/blocking.py and node_blocking.py). Each site carries
    `reached`: the calls on the way, where the blocking call is, and the fix in the code's own idiom."""
    from ..loop import wide
    return wide.calls_sites(root, by_lang, log=log)


def good_practice(c: dict, info: dict) -> dict | None:
    """A blocking call in async code, written there or reached through a helper, is replayed at a stated duration (its
    own is the child process's, the upstream's or a computed sleep's): the loop is free in the fixed form with the same
    results, at a duration nobody stated. That is the right way to write it at any duration: "Good practice", never a
    proven fix and never a possible one (no size answer is needed). A literal duration (a `time.sleep(2)`, a literal
    iteration count) is known from the code and stays with the measured verdict."""
    if c.get("sleep_s") or c.get("iterations"):
        return None
    ms = info.get("call_ms")
    return {"verified": True, "assumed": True, "sized_by": "stated duration", **({"blocks_at": c["reached"].get("sink")} if c.get("reached") else {}),
            "good_practice": {"words": f"keeps the event loop free while the call runs (replayed at a stated {float(ms or 0):g} ms, "
                                       "same results); right at any duration"}}


def py_sync_sites(rel: str, src: str, tree, al) -> list[dict]:
    if not TRIGGER.search(src) or not LIBS.search(src):
        return []
    cl = Clients(tree, al, KNOWN, _canon)
    lines = src.splitlines()
    out: list[dict] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        fn, names = None, []
        for a in cl.chain(n):
            if fn is None and isinstance(a, ast.Lambda):
                break
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = fn or a
                names.append(a.name)
            elif isinstance(a, ast.ClassDef):
                names.append(a.name)
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        parts, head = [], n.func
        while isinstance(head, ast.Attribute):
            parts.append(head.attr)
            head = head.value
        parts.reverse()
        call, replay_as, verb = "", "", parts[-1]
        sdk = next((k for k in SDK_METHODS if tuple(parts[-len(k):]) == k), None)
        if sdk:
            recv = n.func
            for _ in sdk:
                recv = recv.value
            c = cl.resolve(recv, fn)
            if c in SYNC_SDK:
                call, replay_as, verb = f"{SYNC_SDK[c]}.{'.'.join(sdk)}", "httpx.post", "post"
        else:
            recv = n.func.value
            c = cl.resolve(recv, fn)
            local = isinstance(recv, ast.Name) and (recv.id in cl.locals_of(fn) or (recv.id in cl.module_names and c.startswith("requests")))
            if c in SYNC_HTTP and verb in HTTP_VERBS and not local:      # a local or module requests session: extract.py's
                call, replay_as = f"{SYNC_HTTP[c]}.{verb}", f"{SYNC_HTTP[c]}.{verb if verb != 'request' else 'get'}"
            elif c in BOTO and verb not in BOTO_LOCAL and not verb.startswith("_"):
                call, replay_as = f"boto3 client .{verb}", "requests.get"
        if not call:
            continue
        ln = n.lineno
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        out.append({"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                    "symbol": ".".join(reversed(names[:2])), "scenario": "blocking_in_async", "call": call, "text": f"blocking_in_async:{call}:{code}",
                    "code": code, "in_async": True, "function": fn.name, "in_function": True, "lib": replay_as.split(".")[0], "verb": verb,
                    "aside": "", "replay_as": replay_as})
    return out
