"""What a coding agent should check before fixing a model-call finding, and the named doubts that make one `medium`.

Every finding of the llm kind carries `check` (the rule's question: what to read in the code to tell a real finding from
a false positive) and `doubts` ([{class, why, check}], empty when none is known). worth.assess rates a finding that would
be high and has a doubt `medium`: shown, with "May be wrong because <why>. Check: <check>". A low signal wins over medium.
A strong doubt (`STRONG`: the finding more likely does not hold than holds) makes it `low` instead: listed with the lower
value ones, its doubt said, never dropped.

Rules add a doubt with `add_doubt(finding, cls, why, check)`. `produce` holds the few doubts read from data the finding
already holds; each is about an idiom, never a repository's names.
"""

from __future__ import annotations

# the rule's question, phrased so a coding agent can answer it by reading code
CHECKS = {
    "limit_fails": "Can a normal reply reach the output limit, and does any code on the reply's path check why the reply "
                   "stopped (a stop or finish reason) before parsing it?",
    "limit_default": "Can a normal reply reach the output limit, and does any code on the reply's path check why the reply "
                     "stopped before falling back to a default?",
    "limit_cut": "Can a normal reply reach the output limit, and is the reply used as complete without checking why it "
                 "stopped (a stop or finish reason)?",
    "reasoning_cap": "Does the model used at run time spend output tokens on reasoning by default, and is the output limit "
                     "small enough that reasoning can use it up?",
    "json_from_text": "Is the reply parsed as JSON from free text, with no schema, JSON mode or tool call that makes the "
                      "provider return valid JSON, and no repair or retry around the parse?",
    "cache_order": "Is the text placed before the fixed text really different from call to call, and is the fixed text long "
                   "enough for the provider to cache?",
    "cache_unused": "Is the same long prefix sent on repeated calls to a provider that caches only when asked, with no cache "
                    "option set where the request is built or by a wrapper?",
    "timeout_none": "Is a timeout set on the client where it is built, injected, or by a wrapper or framework default?",
    "timeout_waiting": "Does a person wait on this call, and is no shorter timeout or deadline set where the client is built, "
                       "by a wrapper, or by the caller?",
    "timeout_short": "Can a reply at the output limit take longer than the timeout set here, given the model's output speed "
                     "and whether the reply is streamed?",
    "retry_stacked": "Does each layer repeat the same failing call (not a fallback to another provider or item), and how "
                     "many attempts does each layer make?",
    "retry_unsafe": "Does the retry repeat the call with no wait between attempts, or on errors that cannot succeed (an "
                    "invalid request, a 4xx other than rate limits)?",
    "serial_calls": "Are the calls in the loop independent of each other (no result feeds the next), with no rate limit or "
                    "ordering that requires one at a time?",
    "sync_in_async": "Is the blocking client called directly inside async code, not run in a thread or executor, nor through "
                     "an async client?",
    "embed_one_by_one": "Are the texts embedded one per request in a loop, when the embeddings API takes a list?",
    "batch_api": "Does nobody wait for these per-item calls, so they can finish hours later through the provider's batch API?",
    "handler_inline": "Is the long model call made inside the web handler while the request waits, when the repository "
                      "already runs a queue or worker it could go to?",
}
DEFAULT_CHECK = "Does the code on this call's path really do what the finding says, with nothing elsewhere that handles it?"
LIMIT_RULES = ("limit_fails", "limit_default", "limit_cut")
# doubts that say the finding more likely does not hold: low, not medium (a short explicit list; every other class is weak)
#   loop_not_a_retry    the loop a retry_stacked finding counts as a retry has no stated attempt count: such loops go over
#                       providers or items far more often than they repeat one call
#   agent_likely_wrong  the judge (judge.py) read the code and says its own claim more likely does not hold
STRONG = {"loop_not_a_retry", "agent_likely_wrong"}


def strong(ds) -> dict | None:
    """The first strong doubt of a finding's doubts, or None."""
    return next((d for d in ds or [] if isinstance(d, dict) and d.get("class") in STRONG), None)


def check_of(rule: str) -> str:
    return CHECKS.get(rule, DEFAULT_CHECK)


def add_doubt(f: dict, cls: str, why: str, check: str) -> dict:
    """Add one named doubt to a finding (once per class); returns the finding."""
    ds = f.get("doubts") if isinstance(f.get("doubts"), list) else []
    if not any(isinstance(d, dict) and d.get("class") == cls for d in ds):
        ds.append({"class": str(cls)[:40], "why": str(why)[:300], "check": str(check)[:300]})
    f["doubts"] = ds
    return f


def attach(f: dict) -> dict:
    """`check` and `doubts` on one finding (idempotent): the rule's question, and the doubts its own data names."""
    lm = f.get("llm") if isinstance(f.get("llm"), dict) else {}
    rule = str(lm.get("rule") or f.get("rule") or "")
    f["check"] = check_of(rule)
    if not isinstance(f.get("doubts"), list):
        f["doubts"] = []
    try:
        produce(f, lm, rule)
    except Exception:       # noqa: BLE001 -- a doubt only ranks: an error leaves the finding as it was
        pass
    return f


def produce(f: dict, lm: dict, rule: str) -> None:
    """The doubts read from data the finding already holds."""
    if rule in LIMIT_RULES and lm.get("cap") is None and lm.get("cap_key"):
        # the cap is a variable, a parameter or configuration: its value, so whether a reply reaches it, was not read
        add_doubt(f, "cap_not_read", f"the output limit ({lm['cap_key']}) is set outside this code and its value was not read, "
                  "so whether a normal reply reaches it is not known",
                  "What value does the output limit take at run time (a parameter default, each caller, configuration), and "
                  "can a normal reply reach it?")
    if rule == "reasoning_cap" and not str(lm.get("model") or "").strip():
        add_doubt(f, "model_unknown", "the code does not name the model, so whether it reasons by default was not read",
                  "Which model does this call use at run time, and does it spend output tokens on reasoning by default?")
    if rule == "retry_stacked":
        loops = [c for c in lm.get("chain") or [] if isinstance(c, dict) and c.get("what") == "loop" and c.get("attempts") is None]
        if loops:
            c = loops[0]
            add_doubt(f, "loop_not_a_retry", f"the loop at {c.get('file')}:{c.get('line')} has no attempt count the code states: "
                      "it may go over providers or items rather than repeat one call",
                      f"Does the loop at {c.get('file')}:{c.get('line')} repeat the same failing call, or move on to another "
                      "provider or item, and how many times can it run?")
    if rule == "timeout_waiting":
        cl = lm.get("client") if isinstance(lm.get("client"), dict) else {}
        if cl.get("timeout_from") == "library default" or lm.get("explicit") is False:
            words = str(cl.get("words") or "the client library").split(" (")[0]
            t = cl.get("timeout")
            add_doubt(f, "library_default", f"a library default bounds the wait ({words}: "
                      + (f"{int(t)} s" if isinstance(t, (int, float)) else "its default timeout") + " per attempt), so a hang "
                      "ends in an error; whether that is too long depends on who waits and how often a call stalls",
                      "Who waits on this call, how often does it run, and is the library's default timeout longer than they "
                      "will wait?")
