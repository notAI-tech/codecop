"""The proof rules every surface shares: the words people and agents read, how a row is counted, which rows can fail the
pull-request check, the answer forms, what the agent says, and the count lines. Standard library only.

ONE SOURCE: the CodeCop server keeps a byte-identical copy of this file (its image does not carry the CLI package), and
its tests fail while the two differ: edit it here and copy it over. The CLI's store.py adds what needs a checkout
(records on disk, cited lines read again); the server adds what only it knows (recordings it holds, lines a reader with
the code vouched for).

One list per change, in two parts: **Checks** (a screen, a query, a loop, a model call, other code: rows CodeCop can run
or the agent records) and **Questions** (rows of kind `check`, ids k_...: the pointed questions CodeCop asks again; the
console's subtitle "Check again"). Every count is of rows:

    N of M done (S skipped) · A approved · K open   (M = done + approved + open; Optional rows are not in M)
    X problems fixed · Y left                (what the agent said, rows)

A row's word (item_words): Shown, Claimed, Skipped (skipped with a reason: it counts as done, never as proven),
Blocker recorded (a Required answer skipped: open until a person approves it), Stale, No proof yet, Approved, Problem
found (CodeCop's own run shows a problem), Problem confirmed, not fixed (the agent confirmed one and left it). A measured trade-off reads
"Shown · <its cost>". A row that cannot fail the check (CodeCop cannot prove it today; a question that is not required
here) is tagged Optional while nothing is recorded for it.

Internally a row has a standing (proven, skipped, approved, not_needed, not_checked, no_proof, confirmed): the one table that
decides the gate (fails). It is never output: rows carry `counted` (done, approved, open, optional) and `fails`.
"""

from __future__ import annotations

import re

SCHEMA_VERSION = 1

# ---- records ------------------------------------------------------------------------------------------------------------

TYPES = ("proof", "blocker", "approval", "said")
BASES = ("shown", "claimed", "read")
BY = ("codecop", "agent", "person")
OUTCOMES = ("holds", "does_not_hold", "trade_off")
# What checking a row led to (`found`). A skip is not a finding: `prove {item, skip: "<reason>"}` records why the row is
# not done (a blocker record: it does not apply, or it could not be run). A skipped row counts as done and reads
# "Skipped: <reason>", never proven; a skipped Required answer (required_state) stays open until a person approves it.
FOUND = ("nothing", "fixed", "left")
FOUND_WORDS = {"nothing": "nothing found", "fixed": "fixed", "left": "left"}
# The evidence keys a proof record may carry besides `file` and `lines` (every surface keeps only these).
EV_KEYS = ("ask", "verdict", "seconds", "under", "compared", "comparison", "answer", "figures", "cross", "rerun", "limit", "sent", "run")


def clean_comparison(value) -> dict:
    """Base and head SELECT measurements. Do not transfer statement text, data or plans."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("rows_read_before", "rows_read_after", "rows_returned_before", "rows_returned_after"):
        n = value.get(key)
        if type(n) is int and 0 <= n < 2**64:
            result[key] = n
    if type(value.get("same_rows")) is bool:
        result["same_rows"] = value["same_rows"]
    return result


def comparison_fields(rec: dict) -> dict:
    """Only CodeCop's sandbox records can carry a query comparison."""
    if (rec.get("type") == "proof" and rec.get("kind") == "query" and rec.get("state") in ("same rows", "reads no more")
            and rec.get("by") == "codecop" and rec.get("basis") == "shown" and isinstance(rec.get("evidence"), dict)):
        if comparison := clean_comparison(rec["evidence"].get("comparison")):
            return {"comparison": comparison}
    return {}


# ---- statuses (per state, internal) and the words people read ------------------------------------------------------------

STATUSES = ("shown", "claimed", "trade_off", "missing", "stale", "blocked", "not_shown", "approved", "not_checked", "not_needed")
WORST_FIRST = ("not_shown", "blocked", "stale", "missing", "not_checked", "not_needed", "approved", "trade_off", "claimed", "shown")
NO_PROOF = "No proof yet"
WORDS = {"shown": "Shown", "claimed": "Claimed", "trade_off": "Shown", "missing": NO_PROOF, "stale": "Stale",
         "blocked": "Blocker recorded", "not_shown": "Problem found", "approved": "Approved", "not_checked": NO_PROOF,
         "not_needed": "Approved"}
SKIPPED = "Skipped"
NOT_MEASURED = "Not measured"      # a new query whose sizes were skipped: never reads as done or fine
SKIP_DONE = "The row reads Skipped with your reason and counts as done, never as proven."
SKIP_WAITS = ("This is a Required answer here, so the skip does not close it: the row reads Blocker recorded and stays open until a "
              "person approves it in the console, or you answer it.")
ROW_WORDS = ("Shown", "Claimed", SKIPPED, NOT_MEASURED, "Blocker recorded", "Stale", NO_PROOF, "Approved", "Problem found", "Problem confirmed, not fixed")
CONFIRMED = "Problem confirmed, not fixed"
OPTIONAL = "Optional"
# result text, never a row word
WEAK = "Measured: nothing better found"
GONE = "No longer raised: the code changed"
FIXED_UNCHANGED = "Says fixed, but the code did not change"
OWN_WORDS = "Found on its own"
NOT_FROM_CHANGE = "not from this change"
CODE_WHY = "CodeCop does not run a change's tests yet"
FIX_OR_ASK = ("You confirmed a problem. Fix it, or ask your user and record their approval to leave it (prove {item, approved: "
              "\"<their reason>\", user_confirmed: true}, only after they said yes). If it is in lines this change did not touch, say "
              "so: found left, because \"not from this change: <path:line> ...\".")
ASK_FIRST = ("an approval by an agent needs its user's word: ask your user whether this row is fine without proof, and record "
             "it with user_confirmed only when they said yes")
BASE_MOVED = "the base commit changed since the blocker was recorded"
# after a refused "not from this change": what to do next, so the answer is not dropped for `found: nothing`
NOT_FROM_NEXT = ("Next: answer the question as it is (found fixed when you fix it; found left only with your user's approval), or, "
                 "when the problem really is in lines this change did not touch, cite those lines: because \"not from this change: "
                 "<path:line> ...\". Do not answer found: nothing for a problem you found.")
NO_CODE_HERE = ("CodeCop's server holds no code, so it did not check the lines this answer cites; the pull-request check, which has "
                "the checkout, does.")
LINES_NOT_SEEN = ("the server holds no code and nobody with the checkout has confirmed the lines this proof cites at this commit: "
                  "send the list again from the checkout (codecop prove push), or wait for the pull-request check")


# internal: the one table that decides the gate (fails); outputs say `counted` instead
STANDINGS = ("proven", "skipped", "approved", "not_needed", "not_checked", "no_proof", "confirmed")
COUNTED = {"proven": "done", "skipped": "done", "approved": "approved", "not_needed": "approved", "not_checked": "optional", "no_proof": "open",
           "confirmed": "open"}

# ---- questions (rows of kind `check`) -----------------------------------------------------------------------------------

STATE = "answer"                    # the one state a question must show
CHECKS = ("event_loop", "pattern", "timeout", "per_item", "filter", "case", "long_run", "exception", "retention", "key_life")
CHECK_WORDS = {"event_loop": "Event loop", "pattern": "Pattern", "timeout": "Time limit", "per_item": "In a loop", "filter": "Filters",
               "case": "Case", "long_run": "Long run", "exception": "Security exception", "retention": "State kept",
               "key_life": "Key lifetimes"}
# kinds of which a change is asked at most one question (the pick chooses which)
ONE_A_CHANGE = ("key_life",)
# a Case question names an input the changed logic gets wrong; the same pass also asks what happens when a call fails
# midway (failure) and who may call it or whose data it reaches (access), labelled
CASE_KINDS = ("case", "failure", "access")
CASE_LABELS = {"case": "Case", "failure": "Case: a call that fails", "access": "Case: who may call it"}
SOURCE_RULE, SOURCE_AGENT = "From CodeCop's rules", "Reworded by your agent"
# who wrote a question's words when it was not a rule: your agent or (in a pull-request check) the model set up in
# CodeCop; "asked by": a question the read-only pass raised itself (Filters: no rule raises one)
SOURCE_MODEL, ASKED_AGENT, ASKED_MODEL = "Reworded by CodeCop's model", "Asked by your agent", "Asked by CodeCop's model"
NOT_RULE = (SOURCE_AGENT, SOURCE_MODEL, ASKED_AGENT, ASKED_MODEL)
# Required answers: which unanswered asks may fail the pull-request check (the hosted setting proof.required, locally
# [prove] required). A question not listed is asked and shown, and tagged Optional.
REQUIRED_KINDS = ("query_figures", "event_loop", "pattern", "timeout", "per_item", "filter", "case", "long_run", "tenant")
REQUIRED_LABELS = {"query_figures": "A new query's timings", "event_loop": "Event loop", "pattern": "Pattern",
                   "timeout": "Time limit", "per_item": "In a loop", "filter": "Filters", "case": "Case", "long_run": "Long run",
                   "tenant": "Rows of one tenant only"}
REQUIRED_DEFAULT = ("query_figures",)
NOT_REQUIRED = "not required here"
GONE_WHY = "no longer raised: the code changed; answer it (found fixed, when you fixed it)"
FIGURES_NOT_REQUIRED = "asked, not required here: a new query's timings ([prove] required, proof.required)"

YES_NO = ("yes", "no")
# the answer form of each question: field -> what it means (one line); every field is required
FORMS: dict = {
    "event_loop": {
        "largest_input": "the largest input this call gets, and where that limit is set (or 'not limited')",
        "time_at_that_size_ms": "milliseconds it takes at that size: measured, or estimated and how",
        "off_the_loop": "yes or no: the work runs off the event loop",
        "how": "how it runs off the loop (to_thread, spawn_blocking, a worker), or why it does not need to",
        "ran": "yes or no: you ran a timing or a test for this",
        "at": "file:line of what you ran, or of the code you read"},
    "pattern": {
        "must_match": "a text the pattern must match",
        "near_miss": "a text close to it that must not match",
        "repeat": "the part of near_miss you repeat to make it long (the exact text, for example `ab-`); near_miss must contain it",
        "timings": "the near miss timed with that part repeated, at two lengths, the second at least 4 times the first: "
                   "`<characters>: <ms>, <characters>: <ms>` (for example `1000: 0.4, 16000: 110`); or `not timed: <why>` with ran: no",
        "ran": "yes or no: you ran the pattern on both texts and timed the long near miss",
        "result": "what happened: both as expected and the time grows in step with the length, or what did not",
        "at": "file:line of the test you ran, or of the pattern"},
    "timeout": {
        "limit": "the time limit in seconds, or 'none'",
        "where_set": "file:line where the limit is set",
        "on_expiry": "what happens when it expires (an error shown, a retry, a fallback)",
        "ran": "yes or no: you ran it against a slow or silent server",
        "at": "file:line of what you ran, or of the code you read"},
    "per_item": {
        "items_at_most": "the most items this loop gets, and where that limit is set (or 'not limited')",
        "calls_per_item": "the queries or requests made for each item",
        "batched": "yes or no: one call serves all the items",
        "ran": "yes or no: you ran it with many items",
        "at": "file:line of what you ran, or of the code you read"},
    # a filter: a value a user or caller sets to narrow, order, page, search or scope what a list returns
    "filter": {
        "filter": "the filter this is about (the control, request key or option)",
        "compared_at": "file:line where its value is compared with the rows (the WHERE clause or predicate), or 'nowhere'",
        "compares": "the column or field that line compares the value with",
        "value": "the value you tried, or would try, that should narrow the rows",
        "rows_without": "rows returned without the filter (a number), or 'not run'",
        "rows_with": "rows returned with that value (a number), or 'not run'",
        "result": "as intended, fixed or left",
        "found": "one line: what you found (when the two counts are the same, why)"},
    # a case: an input or situation the changed logic may get wrong
    "case": {
        "input": "the input or situation the question names, as you checked it",
        "now": "what the code does with it now, with the file:line",
        "should": "what it should do",
        "result": "as intended, fixed or left",
        "why": "one line: why it is as intended, what you fixed, or why you leave it",
        "test": "the test you added or ran that shows it (its name or file), or 'none'"},
    # a long run: work that grows with its input under a fixed time limit, kept only when it finishes
    "long_run": {
        "keeps": "how the work is kept when the limit hits, one of: saves each item, resumes, stops before the limit, input capped, "
                 "limit above the worst case",
        "at": "file:line of the save, the resume point, the time check, the cap, or the limit",
        "worst_case": "the most items in one run times the longest an item takes (for example `4,000 x 2 s = 2.2 h`), or 'not known'"},
    # a security exception (a check turned off on a changed line): closed by a note of kind exception, or by the check
    # coming back; answered here only when it is not on purpose
    "exception": {
        "on_purpose": "yes or no: the check is off on purpose (yes: record it with note {kind: \"exception\", ...} instead)",
        "why": "one line: what you changed to turn the check back on",
        "at": "file:line of the check as it is now"},
    # state kept per request in memory: how its entries leave, and how many it holds
    "retention": {
        "removed_by": "how an entry leaves, one of: when done, by age, count cap, never",
        "at": "file:line of the removal or the cap, or of the code you read",
        "most_held": "added per second times how long each is kept (for example `100/s x 1,800 s = 180,000`), or 'not known'"},
    # cache keys that must live together, or a lease: where the lifetime is set again while the key is in use
    "key_life": {
        "renewed_at": "file:line where this key's lifetime is set again while it is in use, or 'nowhere'",
        "result": "as intended, fixed or left",
        "why": "one line: why the lifetimes are right, what you fixed, or why you leave it"},
}
# the choices of a State kept answer's `removed_by`
RETENTION_REMOVED = {"when done": "removed when its request, stream or session ends", "by age": "removed by age",
                     "count cap": "capped at a number of entries", "never": "never removed"}
# the choices of a Long run answer's `keeps`, and the words each one closes the question with
LONG_RUN_KEEPS = {"saves each item": "saves each item or batch as it goes", "resumes": "resumes from where it stopped",
                  "stops before the limit": "stops at a time budget under the limit and keeps what is done",
                  "input capped": "its input is capped so the worst case fits", "limit above the worst case": "the limit is above the worst case"}
FILTER_RESULTS = {"as intended": "nothing", "fixed": "fixed", "left": "left"}
# the forms that say what the answer led to in their own fields (`result` and a line of text): no outer `found`
RESULT_FORMS = {"filter": "found", "case": "why", "key_life": "why"}
CHECK_FORMS = {k: tuple(v) for k, v in FORMS.items()}
YES_NO_FIELDS = {"event_loop": ("off_the_loop", "ran"), "pattern": ("ran",), "timeout": ("ran",), "per_item": ("batched", "ran"), "filter": (),
                 "case": (), "long_run": (), "exception": ("on_purpose",), "retention": (), "key_life": ()}

# a query row's answer: the agent's measurement of a new or edited read at three sizes (its state `figures`; the form is
# LIMIT_FORM below, and CodeCop computes the limit from it)
FIGURES_STATE = "figures"
FIGURES_DATA = ("generated", "fixture", "copy")

# the labels people read for the form keys (JSON keeps the keys)
LABELS = {"largest_input": "Largest input", "time_at_that_size_ms": "Time at that size (ms)", "off_the_loop": "Off the loop?",
          "how": "How", "ran": "Ran it?", "at": "Where", "must_match": "Must match", "near_miss": "Near miss", "repeat": "Repeated part", "timings": "Time on a long near miss", "result": "Result",
          "limit": "Limit", "where_set": "Where it is set", "on_expiry": "When it runs out", "items_at_most": "Most items",
          "calls_per_item": "Calls per item", "batched": "Batched?", "rows_tested": "Rows tested", "data": "Data",
          "grows": "What grows", "statement": "Sent as", "sizes": "Sizes", "size": "Size", "result_bytes": "Result bytes", "temp_bytes": "Temp bytes",
          "runs": "Runs", "p50_ms": "Median (ms)", "p95_ms": "95th percentile (ms)", "rows_returned": "Rows returned",
          "plan": "Plan", "command": "Command", "filter": "Filter", "compared_at": "Compared at", "compares": "Compares", "value": "Value tried",
          "rows_without": "Rows without it", "rows_with": "Rows with it", "found": "What you found",
          "input": "The input", "now": "What happens now", "should": "What should happen", "why": "Why", "test": "Test",
          "keeps": "Kept at the limit by", "worst_case": "Worst case", "removed_by": "Removed by", "most_held": "Most held",
          "renewed_at": "Renewed at"}

# what the `prove` tool's fields mean, said the same way by the local and the hosted tool
FIELD_TEXT = {
    "item": "A row id from what_to_prove, or path:symbol for a problem you found on your own (with found).",
    "state": "One state of the row. Default: every state.",
    "found": "What checking it led to: nothing (no problem), fixed (a problem, fixed), left (a problem, not fixed: only with your "
             "user's approval, or because \"not from this change: path:line\").",
    "because": "One line: the problem you found. Required unless found is nothing.",
    "skip": "Why you are not doing this row (it does not apply, or you could not run it). The row reads Skipped and counts as done, "
            "never as proven; a Required answer skipped stays open until a person approves it.",
    "answer": "A question's answer: exactly the fields of its answer form. For a new or edited query row: the sizes you measured "
              "{grows, statement, command, sizes: [{size, rows, data, runs, p50_ms, p95_ms, rows_returned, result_bytes, temp_bytes, "
              "plan}]}; CodeCop computes the limit.",
    "approved": "Why the row is fine without proof. Needs user_confirmed.",
    "user_confirmed": "true only when you asked your user and they said yes.",
    "file": "Your own recording (a path). Kept as Claimed.",
}


def label(key: str) -> str:
    return LABELS.get(key, str(key).replace("_", " ").capitalize())


# ---- what an answer holds -----------------------------------------------------------------------------------------------

# a file:line reference inside an answer's text: path:42, path:40-48, path:42,57,90
CITE = re.compile(r"(?P<path>(?:[A-Za-z]:)?[\w./~@+-]*[\w~@+-]\.\w+|[\w./~@+-]*/[\w.@+-]+):(?P<lines>\d+(?:\s*-\s*\d+)?(?:\s*,\s*\d+(?:\s*-\s*\d+)?)*)")
SCRIPT = re.compile(r"(?:^|[\s(;,'\"`])(?P<path>(?:/|~/|\.{1,2}/)?(?:[\w.@+-]+/)*[\w@+-][\w.@+-]*\.(?:py|js|mjs|cjs|ts|tsx|jsx|sh|bash|rs|go|java|kt|rb|php|"
                    r"sql|c|cc|cpp|swift|txt|log|json|ipynb))(?![\w])")
CITE_EXAMPLE = "`src/app.py:42`, `src/app.py:40-48` or `src/app.py:42,57`"


def cites(text: str) -> list:
    """The file:line references in an answer's text, trailing punctuation dropped: [(path, lines)]."""
    return [(m.group("path"), re.sub(r"\s+", "", m.group("lines"))) for m in CITE.finditer(str(text or ""))]


def cite_problem(field: str, value: str, ran: str, in_repo=None) -> str:
    """'' when `at` / `where_set` holds what it must, else the refusal (the value echoed, a valid example). where_set: a
    file:line of the code (or 'none'). at: with ran = yes, what was run (a file:line, or a script's path, which may be
    outside the repository); with ran = no, the file:line of the code read. `in_repo(path)`: whether a cited path is a
    file of the repository (None: the server, which has no code, takes it as given)."""
    v = " ".join(str(value).split())
    if field == "where_set" and v.lower().startswith("none"):
        return ""
    got = cites(v)
    if field == "at" and ran == "yes":
        if got or SCRIPT.search(v):
            return ""
        want = "file:line of what you ran, or the path of the script you ran (it may be outside the repository)"
    else:
        if got and (in_repo is None or any(in_repo(p) for p, _l in got)):
            return ""
        want = ("file:line of the code in this repository" + (" where the limit is set, or 'none'" if field == "where_set" else " you read")
                + (" (the paths given are not files of this repository)" if got else ""))
    return f"`{field}` is {want}; got {v[:200]!r}; for example {CITE_EXAMPLE}"


TIMING = re.compile(r"(\d[\d,_]*)\s*(?:characters|chars|c)?\s*[:=@]\s*(\d+(?:\.\d+)?|\.\d+)\s*(?:ms)?", re.I)
TIMINGS_WANT = ("`timings` is the long near miss timed at two lengths, the second at least 4 times the first: `<characters>: <ms>, "
                "<characters>: <ms>` (for example `1000: 0.4, 16000: 110`)")


def timings_of(text) -> list:
    """[(characters, ms), (characters, ms)] from a Pattern answer's `timings`, smallest first ([] when it is not two)."""
    got = sorted((int(re.sub(r"[,_]", "", n)), float(ms)) for n, ms in TIMING.findall(str(text or "")))
    return [got[0], got[-1]] if len(got) >= 2 and got[0][0] > 0 else []


def pattern_problem(out: dict) -> str:
    """'' when a Pattern answer's long near miss reads (repeat is part of near_miss; two timings, or `not timed: why`
    with ran: no), else what to fix."""
    if str(out.get("repeat")) not in str(out.get("near_miss")):
        return f"`repeat` is a part of near_miss, written exactly as it is there; got {str(out.get('repeat'))[:80]!r}, which near_miss does not contain"
    t = str(out.get("timings") or "")
    if t.lower().startswith("not timed"):
        if out.get("ran") == "yes" or len(t[len("not timed"):].strip(" :-,")) < 3:
            return "`timings`: `not timed: <why>` goes with ran: no and a reason; you ran it, so give the two timings. " + TIMINGS_WANT
        return ""
    got = timings_of(t)
    if not got:
        return f"{TIMINGS_WANT}; got {t[:120]!r}"
    if got[1][0] * 100 < 4 * got[0][0] * 99:      # 7,001 and 28,001 (the end mark counted) is 4 times: a hundredth short is let through
        return f"{TIMINGS_WANT}; got lengths {got[0][0]:,} and {got[1][0]:,}: a pattern that rescans shows only when the length grows"
    return ""


# ---- a statement CodeCop could not read whole: the agent gives it as the app sends it ---------------------------------------

SENT_STATE = "statement as sent"        # the record of a statement the agent gave (evidence.sent: {sql} or {why}); not a must_show state
SENT_MAX = 20000
SENT_HOW = ("Get it the quickest way: a tiny unit test or a debug print that calls the code that builds it with typical "
            "arguments and prints the text it sends, or the app's query log; where nothing can run, put it together by "
            "reading, with ? (or the driver's own marker) where a value is bound.")


def sent_words(name: str, gap: str, how: str = "") -> str:
    """The ask on a query row whose statement CodeCop could not read whole: plain words, never a parser's message. `how`:
    the library's own way to print a statement, when CodeCop knows which library builds it."""
    return (f"CodeCop could not read the whole statement `{name}` sends ({gap}), so it cannot test it yet. Give it as the app "
            f"sends it: prove {{item, answer: {{sql: \"<the whole statement>\"}}}}. {('Here: ' + how + '. ') if how else ''}{SENT_HOW} CodeCop then reads it, names "
            "what grows and runs it at three sizes where it can. If it cannot be had at all, say so ({sql: \"\", why: \"<why>\"}) "
            "and measure the sizes anyway, naming what grows in `grows` (CodeCop computes the limit from your numbers); if "
            "nothing can run it, skip it with the reason: the row then reads Not measured, never done.")


def sent_call(item_id: str) -> str:
    import json
    return "prove " + json.dumps({"item": item_id, "answer": {"sql": "<the whole statement as the app sends it, ? where a value is bound>"}},
                                 ensure_ascii=False)


def sent_of(answer) -> dict | None:
    """A query row's statement as sent ({sql, how?} or {sql: "", why}), checked for shape; None when the answer is not of
    that shape (the sizes form). Raises ValueError with the words to fix it."""
    if not isinstance(answer, dict) or "sql" not in answer:
        return None
    extra = [k for k in answer if k not in ("sql", "why", "how")]
    if extra:
        raise ValueError(f"the statement as sent goes alone: {{sql, how}} (or {{sql: \"\", why}}); not with {', '.join(extra)}. "
                         "Give the sizes in a second call")
    sql = str(answer.get("sql") or "").strip()
    if not sql:
        why = " ".join(str(answer.get("why") or "").split())
        if len(why) < 8:
            raise ValueError("with no statement, say why it cannot be had in `why` (one line)")
        return {"sql": "", "why": why[:400]}
    if len(sql) > SENT_MAX:
        raise ValueError(f"the statement is longer than {SENT_MAX:,} characters: give one statement, as sent")
    return {"sql": sql, **({"how": " ".join(str(answer["how"]).split())[:300]} if answer.get("how") else {})}


def answer_call(item_id: str, kind: str, form: dict | None = None, spec: dict | None = None) -> str:
    """One prove call that answers a question (or a query row's limit), its form's fields as placeholders: the same
    line from the local and the hosted what_to_prove. `spec`: a query row's limit detail (its proposed sizes)."""
    import json
    if kind == "query" and (spec or {}).get("gap"):
        return sent_call(item_id)        # the statement first: CodeCop could not read it whole
    if kind == "query" and spec and not spec.get("nothing") and spec.get("grows"):
        return "prove " + json.dumps({"item": item_id})       # CodeCop runs the sizes itself first; the sizes form is its fallback
    if kind != "check":
        return limit_call(item_id, spec)
    ans = {k: "<" + str(v).split(":")[0].split(",")[0][:70] + ">" for k, v in (form or {}).items()}
    if "keeps" in ans:      # a Long run answer's choices, written out
        ans["keeps"] = "<" + " | ".join(LONG_RUN_KEEPS) + ">"
    if "removed_by" in ans:     # a State kept answer's choices
        ans["removed_by"] = "<" + " | ".join(RETENTION_REMOVED) + ">"
    if kind == "check" and "result" in (form or {}) and ("compared_at" in form or "now" in form or "renewed_at" in form):
        # a Filters or a Case answer says what it led to in its own fields
        return "prove " + json.dumps({"item": item_id, "answer": ans}, ensure_ascii=False)
    return "prove " + json.dumps({"item": item_id, "answer": ans, "found": "nothing | fixed | left",
                                  "because": "<one line: what you found>"}, ensure_ascii=False)


def _count(v):
    """A row count from an answer (a number, or a number written as text), else None ('not run')."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    m = re.fullmatch(r"\s*(\d[\d,_]*)(?:\s*rows?)?\s*", str(v))
    return float(re.sub(r"[,_]", "", m.group(1))) if m else None


def filter_problem(out: dict, in_repo=None, enters: str = "") -> str:
    """'' when a Filters answer holds what it must, else what to fix: compared_at is a file:line of the repository (not
    the line where the key is sent) or 'nowhere'; 'nowhere' only with result fixed or left; result is one of
    FILTER_RESULTS; when it was run, the two counts differ or `found` says why not."""
    res = " ".join(str(out.get("result") or "").lower().split())
    if res not in FILTER_RESULTS:
        return f"`result` is one of: {', '.join(FILTER_RESULTS)}; got {str(out.get('result'))[:80]!r}"
    at = " ".join(str(out.get("compared_at") or "").split())
    if at.lower().strip("'\"`. ") == "nowhere":
        if res == "as intended":
            return ("`compared_at` is 'nowhere' and `result` is 'as intended': a filter whose value is compared nowhere does not "
                    "narrow anything. Fix it (result: fixed) or say you leave it (result: left)")
    else:
        got = cites(at)
        if not got or (in_repo is not None and not any(in_repo(p) for p, _l in got)):
            return (f"`compared_at` is the file:line of this repository where the filter's value is compared with the rows, or "
                    f"'nowhere'; got {at[:160]!r}; for example {CITE_EXAMPLE}")
        sent = cites(enters)
        if sent and any((p, ln) == sent[0] for p, ln in got):
            return (f"`compared_at` is {at[:120]}: that is the line where the filter's value is sent or read from the request, not "
                    "where it is compared with the rows. Follow it to the WHERE clause or predicate, or answer 'nowhere'")
    a, b = _count(out.get("rows_without")), _count(out.get("rows_with"))
    if a is not None and b is not None and a == b and len(str(out.get("found") or "").split()) < 4:
        return (f"`rows_without` and `rows_with` are both {a:g}: a filter that works changes the count. Try a value that should "
                "narrow the rows, or say in `found` why the count does not change")
    return ""


def filter_found(answer, check: str = "filter") -> tuple:
    """(found, because) a Filters or a Case answer says in its own fields (`result`, and `found` or `why`): ('', '') when
    it does not read."""
    if not isinstance(answer, dict):
        return "", ""
    res = FILTER_RESULTS.get(" ".join(str(answer.get("result") or "").lower().split()), "")
    return res, " ".join(str(answer.get(RESULT_FORMS.get(check, "found")) or "").split())[:600] if res else ""


def case_problem(out: dict, in_repo=None) -> str:
    """'' when a Case answer holds what it must, else what to fix: `result` is one of FILTER_RESULTS; `now` cites a
    file:line of the repository; `as intended` and `left` say why in a few words."""
    res = " ".join(str(out.get("result") or "").lower().split())
    if res not in FILTER_RESULTS:
        return f"`result` is one of: {', '.join(FILTER_RESULTS)}; got {str(out.get('result'))[:80]!r}"
    got = cites(str(out.get("now") or ""))
    if not got or (in_repo is not None and not any(in_repo(p) for p, _l in got)):
        return f"`now` says what the code does with that input, with the file:line of this repository; got {str(out.get('now'))[:160]!r}; for example {CITE_EXAMPLE}"
    if res in ("as intended", "left") and len(str(out.get("why") or "").split()) < 4:
        return f"`why` is the reason it is {res}, in a few words (a bare word is not a reason); got {str(out.get('why'))[:80]!r}"
    return ""


def key_life_problem(out: dict, in_repo=None) -> str:
    """'' when a Key lifetimes answer holds what it must, else what to fix: `result` is one of FILTER_RESULTS; `renewed_at`
    cites a file:line of the repository or says 'nowhere' (then only with fixed or left, or a reason); `as intended` and
    `left` say why in a few words."""
    res = " ".join(str(out.get("result") or "").lower().split())
    if res not in FILTER_RESULTS:
        return f"`result` is one of: {', '.join(FILTER_RESULTS)}; got {str(out.get('result'))[:80]!r}"
    at = " ".join(str(out.get("renewed_at") or "").split())
    if at.lower().strip("'\"`. ") not in ("nowhere", "nothing", "none"):
        got = cites(at)
        if not got or (in_repo is not None and not any(in_repo(p) for p, _l in got)):
            return (f"`renewed_at` is the file:line of this repository where the key's lifetime is set again while it is in use, or "
                    f"'nowhere'; got {at[:160]!r}; for example {CITE_EXAMPLE}")
    if res in ("as intended", "left") and len(str(out.get("why") or "").split()) < 4:
        return f"`why` is the reason it is {res}, in a few words (a bare word is not a reason); got {str(out.get('why'))[:80]!r}"
    return ""


def answer_of(check: str, answer, in_repo=None, enters: str = "") -> dict:
    """A question's answer checked against its form. Raises ValueError naming the fields to fix. `enters`: for a Filters
    question, the file:line where the filter's value enters (never the line where it is compared)."""
    form = FORMS.get(check)
    if form is None:
        raise ValueError(f"no answer form for `{check}`")
    if not isinstance(answer, dict):
        raise ValueError(f"answer is an object with the fields: {', '.join(form)}")
    # `ran` and `at` beside a form that has no such fields (Filters, Case: the line is in their own fields) are let go
    answer = {k: v for k, v in answer.items() if k in form or k not in READ_KEYS}
    unknown = [k for k in answer if k not in form]
    if unknown:
        raise ValueError(f"not fields of this question's answer: {', '.join(unknown)}; its fields are: {', '.join(form)}")
    if check == "exception" and (answer.get("on_purpose") is True or str(answer.get("on_purpose") or "").strip().lower().startswith("yes")):
        raise ValueError(EXCEPTION_BY_NOTE)
    out: dict = {}
    missing = []
    for k in form:
        v = answer.get(k)
        if isinstance(v, bool):
            v = "yes" if v else "no"
        if isinstance(v, (int, float)):
            v = v if k.endswith("_ms") or k in ("limit", "items_at_most", "calls_per_item", "largest_input", "rows_without", "rows_with") else str(v)
        if v is None or (isinstance(v, str) and not v.strip()):
            missing.append(k)
            continue
        if not isinstance(v, (str, int, float)):
            raise ValueError(f"`{k}` is text or a number")
        if isinstance(v, str):
            v = " ".join(v.split())[:500]
        if k in YES_NO_FIELDS[check]:
            low = str(v).lower().split(":")[0].split()[0] if str(v).strip() else ""
            if low not in YES_NO:
                raise ValueError(f"`{k}` is yes or no")
            v = low
        out[k] = v
    if missing:
        raise ValueError(f"missing fields: {', '.join(missing)} (each one: {'; '.join(f'{k}: {form[k]}' for k in missing)})")
    for k in ("where_set", "at"):
        if k in out:
            why = cite_problem(k, str(out[k]), str(out.get("ran") or ""), in_repo)
            if why:
                raise ValueError(why)
    if check == "pattern":
        why = pattern_problem(out)
        if why:
            raise ValueError(why)
    if check == "filter":
        why = filter_problem(out, in_repo, enters)
        if why:
            raise ValueError(why)
        out["result"] = " ".join(str(out["result"]).lower().split())
    if check == "case":
        why = case_problem(out, in_repo)
        if why:
            raise ValueError(why)
        out["result"] = " ".join(str(out["result"]).lower().split())
    if check == "key_life":
        why = key_life_problem(out, in_repo)
        if why:
            raise ValueError(why)
        out["result"] = " ".join(str(out["result"]).lower().split())
    if check == "retention":
        k = " ".join(str(out["removed_by"]).lower().replace("_", " ").split()).strip(" .")
        got = next((c for c in RETENTION_REMOVED if k == c or k.startswith(c)), None)
        if got is None:
            raise ValueError(f"`removed_by` is one of: {', '.join(RETENTION_REMOVED)}; got {str(out['removed_by'])[:80]!r}")
        out["removed_by"] = got
    if check == "long_run":
        k = " ".join(str(out["keeps"]).lower().replace("_", " ").split()).strip(" .")
        got = next((c for c in LONG_RUN_KEEPS if k == c or k.startswith(c)), None)
        if got is None:
            raise ValueError(f"`keeps` is one of: {', '.join(LONG_RUN_KEEPS)}; got {str(out['keeps'])[:80]!r}. When it keeps "
                             "nothing at the limit, fix it first, or say so with found: left and why")
        out["keeps"] = got
    return out


READ_NOT_RUN = "Read, not run"
READ_KEYS = ("ran", "at", "how")


def read_not_run(answer) -> str:
    """A check row answered by reading the code, not by running it: {ran: "no", at: "<file:line you read>"} (and `how`,
    what you read there). Returns the skip reason it is recorded as ("Read, not run: <at> ..."), "" when the answer is not
    of that shape. Raises ValueError when it is, but `at` names no file:line."""
    if not isinstance(answer, dict) or "ran" not in answer or any(k not in READ_KEYS for k in answer):
        return ""
    ran = answer.get("ran")
    ran = "no" if ran is False else " ".join(str(ran or "").lower().split())[:3].strip(" :")
    if ran != "no":
        return ""
    at = " ".join(str(answer.get("at") or "").split())
    if not cites(at):
        raise ValueError(f"`at` is the file:line of the code you read; got {at[:200]!r}; for example {CITE_EXAMPLE}")
    how = " ".join(str(answer.get("how") or "").split())
    return f"{READ_NOT_RUN}: {at[:300]}" + (f" ({how[:400]})" if how else "")


def _num(v, k: str, integer: bool = False):
    if isinstance(v, str):          # "50" or "0.051": a number written as text is taken as the number
        try:
            v = float(v.replace(",", "").strip()) if v.strip() else v
        except ValueError:
            pass
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or (integer and int(v) != v):
        raise ValueError(f"`{k}` is a {'whole ' if integer else ''}number, 0 or more")
    return int(v) if integer else float(v)


def found_of(found, because) -> dict:
    """{found, because} checked, or {} when nothing was said. Raises ValueError with the words to fix it."""
    if found is None or found == "":
        if because and str(because).strip():
            raise ValueError("`because` goes with `found` (nothing, fixed or left)")
        return {}
    f = str(found).strip().lower().replace(" ", "_").replace("-", "_")
    why = " ".join(str(because or "").split())[:600]
    if f not in FOUND:
        raise ValueError(f"found is one of: {', '.join(FOUND)} (not worth doing: skip with the reason)")
    if f != "nothing" and not why:
        raise ValueError(f"found {f} needs `because`: one line on what it was")
    return {"found": f, "because": why} if why else {"found": f}


# ---- which rows may fail the check ----------------------------------------------------------------------------------------

def required_of(values) -> list:
    """The required list from a setting value, in REQUIRED_KINDS order."""
    want = {str(x).strip().lower() for x in (values or [])}
    return [k for k in REQUIRED_KINDS if k in want]


def apply_required(items: list, required) -> list:
    """Which asks may fail the check when unanswered: a question whose kind is listed, and a query row's `figures` state
    when `query_figures` is listed. The others are not checked (Optional). Each question gets `required`."""
    want = set(required_of(required))
    for it in items:
        if it.get("kind") == "check":
            on = str(it.get("check") or "") in want and not it.get("gone")     # an ask no longer raised is never required
            it["required"] = on
            nc = dict(it.get("not_checked") or {})
            for s in it.get("must_show") or []:
                if on:
                    nc.pop(s, None)
                else:
                    nc[s] = GONE_WHY if it.get("gone") else NOT_REQUIRED
            it["not_checked"] = nc
        elif it.get("kind") == "query" and FIGURES_STATE in (it.get("must_show") or []):
            nc = dict(it.get("not_checked") or {})
            if "query_figures" in want:
                if nc.get(FIGURES_STATE) == FIGURES_NOT_REQUIRED:
                    nc.pop(FIGURES_STATE)
            else:
                nc[FIGURES_STATE] = FIGURES_NOT_REQUIRED
            it["not_checked"] = nc
        if it.get("kind") == "query" and TENANT_STATE in (it.get("must_show") or []):
            nc = dict(it.get("not_checked") or {})
            if "tenant" in want:
                if nc.get(TENANT_STATE) == TENANT_NOT_REQUIRED:
                    nc.pop(TENANT_STATE)
            elif TENANT_STATE not in nc:
                nc[TENANT_STATE] = TENANT_NOT_REQUIRED
            it["not_checked"] = nc
    return items


def not_checked(item: dict) -> dict:
    """{state: why} for the states of a row CodeCop cannot prove today (the list says so per item; a list made before the
    field existed: every state of an `other code` row)."""
    nc = item.get("not_checked")
    if isinstance(nc, dict):
        return nc
    return {s: CODE_WHY for s in item.get("must_show") or []} if item.get("kind") == "code" else {}


def status_of(rec: dict) -> str:
    """What one record says about its state, before staleness."""
    if rec.get("type") == "approval":
        return "approved"
    if rec.get("type") == "blocker":
        res = rec.get("resolution")         # a person's answer, when the server sent it along (a pull-request job)
        action = res.get("action") if isinstance(res, dict) else rec.get("_resolution")
        return "not_needed" if action == "not_needed" else "blocked"
    if rec.get("outcome") == "does_not_hold":
        return "not_shown"
    if rec.get("outcome") == "trade_off":
        return "trade_off"
    return "claimed" if rec.get("basis") == "claimed" or rec.get("by") != "codecop" else "shown"


def cost_of(result: str) -> str:
    """The cost a trade-off names, from its result ("reads 40% less; inserts 1.3x slower" -> "inserts 1.3x slower")."""
    r = " ".join(str(result or "").split())
    cost = r.split("; ", 1)[1] if "; " in r else r.split(": ", 1)[-1]
    return (cost or "a measured cost")[:90]


def words_of(status: str, evidence: dict | None = None, kind: str = "", result: str = "") -> str:
    """The words a person and an agent see for one state."""
    if status == "trade_off":
        return f"Shown · {cost_of(result)}"
    return WORDS[status]


def done(status: str, require_shown: bool = False) -> bool:
    """Whether a state counts as done: Shown, a measured trade-off, or Claimed (unless only CodeCop's own proof counts)."""
    return status in ("shown", "trade_off") or (status == "claimed" and not require_shown)


def required_state(item: dict, state: str) -> bool:
    """Whether this state is a Required answer here: a question whose kind is in the required list, or a query row's
    timings while `query_figures` is. A skip of one stays open until a person approves it; any other skip counts as done."""
    if item.get("kind") == "check":
        return bool(item.get("required"))
    return item.get("kind") == "query" and state in (FIGURES_STATE, TENANT_STATE) and state not in not_checked(item)


def state_standing(status: str, state: str, item: dict, require_shown: bool = False) -> str:
    if done(status, require_shown):
        return "proven"
    if status == "blocked":
        return "no_proof" if required_state(item, state) else "skipped"
    if status in ("approved", "not_needed"):
        return status
    if status == "not_checked" or (status != "not_shown" and state in not_checked(item)):
        return "not_checked"
    return "no_proof"


def judged(item: dict) -> list:
    """The states a row is judged by: all of them, but a query's timings that are not required and not given are left
    out while the row has other states (they are asked, never held against the row)."""
    rows = item.get("proof") or []
    rest = [p for p in rows if not (p["state"] in (FIGURES_STATE, TENANT_STATE) and p["status"] == "not_checked")]
    return rest or rows


def base_standing(item: dict, require_shown: bool = False) -> str:
    """The row by its states alone: the worst of their standings (proven .. no_proof)."""
    got = {state_standing(p["status"], p["state"], item, require_shown) for p in judged(item)} or {"no_proof"}
    return next(s for s in reversed(STANDINGS[:6]) if s in got)


def standing(item: dict, require_shown: bool = False) -> str:
    """Internal: `confirmed` while the agent's confirmed problem stands (item.confirmed) and no approval covers the row;
    else by its states."""
    b = base_standing(item, require_shown)
    return "confirmed" if item.get("confirmed") and b not in ("approved", "not_needed") else b


def fails(item: dict, require_shown: bool = False) -> bool:
    """Whether the row fails the pull-request check (when proof is required): no proof, or a confirmed problem on a
    required question. A confirmed problem on any other row adds no failure."""
    b = base_standing(item, require_shown)
    return b == "no_proof" or (standing(item, require_shown) == "confirmed" and item.get("kind") == "check" and bool(item.get("required")))


def counted(item: dict, require_shown: bool = False) -> str:
    """done (proven, or skipped with a reason where no answer is required), approved, open (it waits: no proof, a
    Required answer skipped, or a problem confirmed and not fixed) or optional (cannot fail the check and nothing is
    recorded: not in "N of M")."""
    return COUNTED[standing(item, require_shown)]


# ---- what the agent says -------------------------------------------------------------------------------------------------

def asks(item: dict | None) -> bool:
    """Whether CodeCop asked for this row: every kind but other code, and other code only when it is listed for a reason
    (marked hot); other code listed by `--all` alone was not asked for."""
    return item is not None and (item.get("kind") != "code" or bool(item.get("why_listed")))


def flag_fingerprint(item: dict) -> str:
    """The fingerprint a `fixed` is compared with ("Says fixed, but the code did not change"); "" where the check cannot
    be made: an ask no longer raised (its code changed), a row marked no_flag, a data row."""
    return "" if item.get("gone") or item.get("no_flag") or (item.get("detail") or {}).get("data") else (item.get("fingerprint") or "")


def said_words(found: str, because: str = "") -> str:
    """"Agent says: fixed — the error branch kept the old rows"."""
    return "Agent says: " + FOUND_WORDS.get(found, found) + (f" — {because.rstrip('.')}" if because else "")


def said_of(rec: dict, item: dict | None) -> dict:
    """One record's `found` as a row shows it: {state, found, because, by, record, recorded, asked, words, flag?}."""
    state = rec.get("state") or None
    out = {"state": state, "found": rec["found"], "because": rec.get("because") or "", "by": rec.get("by"), "record": rec.get("id"),
           "recorded": rec.get("when"), "asked": asks(item) and (state is None or state in (item.get("must_show") or [])),
           "words": said_words(rec["found"], rec.get("because") or "")}
    asked_fp = (rec.get("at") or {}).get("asked")
    if rec["found"] == "fixed" and asked_fp and item is not None and asked_fp == flag_fingerprint(item):
        out["flag"] = FIXED_UNCHANGED
    return out


def left_accepted(rec: dict) -> bool:
    """A `left` that stands without the user: on an approval record, or with the reason class NOT_FROM_CHANGE."""
    return rec.get("type") == "approval" or " ".join(str(rec.get("because") or "").lower().split()).startswith(NOT_FROM_CHANGE)


def own_of(items: list, records: list, base: str | None = None) -> list:
    """What the agent said about items the list does not hold (`path:symbol`): found on its own, the newest per item and
    state; with the change's base known, only what was said against that base (or with no base said)."""
    ids = {it["id"] for it in items}
    last: dict = {}
    for r in records:
        rb = (r.get("at") or {}).get("base")
        if r.get("found") in FOUND and r.get("item") not in ids and not (base and rb and rb != base):
            last[(r["item"], r.get("state") or "")] = r
    return [{**said_of(r, None), "item": r["item"], "where": r.get("where") or "", "kind": r.get("kind") or "code"} for r in last.values()]


# ---- the rows from the records ---------------------------------------------------------------------------------------------

def _always_fresh(rec: dict, item: dict) -> tuple:
    return ((rec.get("at") or {}).get("fingerprint") == (item.get("fingerprint") or ""), "the item changed since it was recorded")


def closed_of(it: dict) -> dict | None:
    """{status: shown | not_shown, result} when CodeCop's own arithmetic answers the question (`closed` on the item, or in
    its detail): the numbers recorded for a Long run are under its limit (Shown) or over it (Problem found); a security
    exception recorded for the row's line (Claimed: by an agent; Approved: confirmed by a person). None else."""
    c = it.get("closed") if isinstance(it.get("closed"), dict) else (it.get("detail") or {}).get("closed") if isinstance(it.get("detail"), dict) else None
    if not isinstance(c, dict) or c.get("status") not in ("shown", "not_shown", "claimed", "approved") or it.get("kind") != "check":
        return None
    return {"status": c["status"], "result": " ".join(str(c.get("result") or "").split())[:400]}


def apply(items: list, records: list, require_shown: bool = False, *, base: str | None = None, fresh=None) -> list:
    """Each item's `proof` (one entry per must_show state), `status`, `done`, `said`, `confirmed`, `counted`, `optional`,
    `fails` and `words` from the records, oldest first. The newest record of an item and state stands; a blocker or an
    approval with no state covers every state that has no newer record. A proof of the same place (slot) under an item
    that is no longer listed makes the new item's states stale, not missing. A `said` record never stands for a state.
    A blocker made against another base than `base` (when both are known) is stale. `fresh(rec, item) -> (ok, why)`:
    whether a proof record still stands (the CLI reads the cited lines; the server checks what it holds)."""
    fresh = fresh or _always_fresh
    by_item: dict = {}
    by_slot: dict = {}
    for r in records:
        by_item.setdefault(r["item"], []).append(r)
        if r.get("slot"):
            by_slot.setdefault(r["slot"], []).append(r)
    ids = {it["id"] for it in items}
    for it in items:
        rows = []
        mine_all = by_item.get(it["id"]) or []
        mine = [r for r in mine_all if r.get("type") != "said"]
        said: dict = {}
        for r in mine_all:
            if r.get("found") in FOUND:
                said[r.get("state") or ""] = r
        it["said"] = [said_of(r, it) for r in said.values()]
        left = next((r for k, r in said.items() if r["found"] == "left" and (not k or k in it["must_show"]) and not left_accepted(r)
                     and (r.get("at") or {}).get("fingerprint") == (it.get("fingerprint") or "")), None)
        older = [r for r in by_slot.get(it.get("slot") or "", []) if r["item"] not in ids and r.get("type") == "proof"]
        for state in it["must_show"]:
            last = next((r for r in reversed(mine) if r.get("state") == state or (r.get("type") in ("blocker", "approval") and not r.get("state"))), None)
            row = {"state": state, "status": "missing"}
            own = closed_of(it)
            if last is None and own:
                # CodeCop's own arithmetic on recorded numbers (a Long run: items x time per item against the limit)
                row.update(status=own["status"], by="codecop", basis="read", result=own["result"], evidence={})
            elif last is None:
                was = next((r for r in reversed(older) if r.get("state") == state), None)
                if was is not None:
                    row.update(status="stale", why="the item changed since it was recorded", record=was["id"], recorded=was.get("when"))
            else:
                st = status_of(last)
                ok, why = (True, "") if last.get("type") in ("blocker", "approval") else fresh(last, it)
                if last.get("type") in ("blocker", "approval") and (last.get("at") or {}).get("fingerprint") != (it.get("fingerprint") or ""):
                    ok, why = False, ("the item changed since it was approved: approve it again, or prove it" if last["type"] == "approval"
                                      else "the item changed since the blocker was recorded")
                if ok and last.get("type") == "blocker" and base and (last.get("at") or {}).get("base") and last["at"]["base"] != base:
                    ok, why = False, BASE_MOVED
                row.update(status=st if ok else "stale", record=last["id"], by=last.get("by"), recorded=last.get("when"))
                if last.get("type") == "approval":
                    row.update(reason=last.get("reason") or "", user_confirmed=bool(last.get("user_confirmed")), basis=None)
                    if last.get("_by_label"):
                        row["by_label"] = last["_by_label"]
                elif last.get("type") == "blocker":
                    row["reason"] = last.get("reason") or ""
                    res = last.get("resolution") if isinstance(last.get("resolution"), dict) else None
                    if last.get("_resolution"):
                        row["resolution"] = {"action": last["_resolution"], "why": last.get("_resolved_why") or "",
                                             "by": last.get("_resolved_label") or "", "at": last.get("_resolved_at")}
                    elif res and res.get("action") == "not_needed":
                        row["resolution"] = {"action": "not_needed", "why": res.get("why") or "", "by": res.get("by") or "", "at": None}
                else:
                    row.update(basis=last.get("basis"), evidence=last.get("evidence") or {}, result=last.get("result") or "")
                    if (last.get("evidence") or {}).get("compared") == 0 and st == "shown" and not row["result"].startswith(WEAK):
                        row["result"] = WEAK + (f"; {row['result']}" if row["result"] else "")
                if last.get("_source"):
                    row["source"] = last["_source"]
                if not ok:
                    row["why"] = why
                if (last.get("at") or {}).get("commit"):
                    row["commit"] = last["at"]["commit"][:12]
            if row["status"] == "missing" and state in not_checked(it):
                row.update(status="not_checked", why=str(not_checked(it)[state] or ""))
            row["words"] = words_of(row["status"], row.get("evidence"), it.get("kind") or "", row.get("result") or "")
            if row["status"] == "blocked" and not required_state(it, state):
                row["words"] = SKIPPED          # skipped with a reason: it counts as done, never as proven
            rows.append(row)
        it["proof"] = rows
        it["status"] = next((s for s in WORST_FIRST if any(r["status"] == s for r in judged(it))), "missing")
        it["done"] = bool(rows) and all(done(r["status"], require_shown) for r in judged(it))
        it.pop("confirmed", None)
        if left is not None and base_standing(it, require_shown) not in ("approved", "not_needed"):
            # a problem the agent confirmed and left, on the code as it is now, with no approval and not outside the change
            it["confirmed"] = {"state": left.get("state") or None, "because": left.get("because") or "", "record": left.get("id"), "words": CONFIRMED}
            for p in rows:
                if p["status"] not in ("approved", "not_needed") and (left.get("state") or None) in (None, p["state"]):
                    p["words"] = CONFIRMED
        it["counted"] = counted(it, require_shown)          # people and agents read this, never the internal standing
        it.pop("skipped", None)
        if standing(it, require_shown) == "skipped":
            it["skipped"] = next((p.get("reason") or "" for p in rows if p["status"] == "blocked"), "") or "no reason given"
        it["optional"] = it["counted"] == "optional"
        it["fails"] = fails(it, require_shown)
        it["words"] = item_words(it)
        if it.get("kind") == "query":     # the agent's own timings, shown beside CodeCop's measurement: never proof
            fig = next((r for r in reversed(mine) if r.get("type") == "proof" and isinstance((r.get("evidence") or {}).get("figures"), dict)), None)
            if fig is not None and fresh(fig, it)[0]:
                run = (fig.get("evidence") or {}).get("run") if isinstance((fig.get("evidence") or {}).get("run"), dict) else {}
                it["figures"] = {"figures": fig["evidence"]["figures"], "cross": (fig.get("evidence") or {}).get("cross") or {}, "record": fig["id"],
                                 "by": fig.get("by") or "agent", **({"notes": list(run.get("notes") or [])[:4]} if run.get("notes") else {}),
                                 **({"limit": fig["evidence"]["limit"]} if isinstance(fig["evidence"].get("limit"), dict) else {})}
    return items


def item_words(it: dict) -> str:
    """A row in one of ROW_WORDS (a trade-off: "Shown · <its cost>")."""
    rows = it.get("proof") or []
    if it.get("confirmed"):
        return CONFIRMED
    if any(p["status"] == "not_shown" for p in rows):
        return WORDS["not_shown"]
    st = it.get("status") or "missing"
    if not_measured(it):
        return NOT_MEASURED
    if it.get("skipped"):
        return SKIPPED
    if st == "trade_off" or (st == "shown" and any(p["status"] == "trade_off" for p in rows)):
        return next(p["words"] for p in rows if p["status"] == "trade_off")
    return WORDS[st]


def not_measured(it: dict) -> str:
    """The reason a new query's sizes were skipped ("" when they were not): the row reads Not measured, required or not."""
    if it.get("kind") != "query":
        return ""
    p = next((p for p in it.get("proof") or [] if p.get("state") == FIGURES_STATE), None)
    return (p.get("reason") or "no reason given") if p is not None and p.get("status") == "blocked" else ""


def result_of(it: dict) -> str:
    """The row's result text in one line: the gone ask's words, the weak measurement's, a stale row's why."""
    rows = it.get("proof") or []
    if not_measured(it):
        return f"{NOT_MEASURED}: {not_measured(it)}"[:600]
    if it.get("gone") and it.get("status") in ("missing", "not_checked"):
        return GONE
    for p in rows:
        if p.get("result"):
            return p["result"]
    return next((p.get("why") or p.get("reason") or "" for p in rows if p.get("why") or p.get("reason")), "")


# ---- the counts -----------------------------------------------------------------------------------------------------------

def problem_of(it: dict) -> str:
    """What a row led to: fixed (the agent says fixed, and the code changed), left (the agent says left, or CodeCop's own
    run shows a problem), or ""."""
    says = it.get("said") or []
    if any(s["found"] == "fixed" and not s.get("flag") for s in says):
        return "fixed"
    if any(s["found"] == "left" for s in says) or it.get("confirmed") or any(p["status"] == "not_shown" for p in it.get("proof") or []):
        return "left"
    return ""


def answered(it: dict) -> bool:
    """Whether a row got any answer: a record that stands (proof, an answer, a skip, an approval) or the agent's word."""
    return bool(it.get("said")) or any(p["status"] not in ("missing", "not_checked", "stale") for p in it.get("proof") or [])


def agent_counts(items: list, own: list | None = None) -> dict:
    """What the agent said, in rows: {asked: rows CodeCop asked for, fixed / left: rows it says it fixed or left (asked
    and its own; a `fixed` whose code did not change is not fixed), fixed_asked, left_asked, fixed_own, left_own, nothing,
    own (says on what CodeCop did not ask), fixed_unchanged, said (every say)}."""
    asked = [it for it in items if asks(it)]
    says = [s for it in items for s in it.get("said") or []] + list(own or [])
    fixed_asked = sum(1 for it in asked if any(s["found"] == "fixed" and not s.get("flag") and s.get("asked") for s in it.get("said") or []))
    left_asked = sum(1 for it in asked if not any(s["found"] == "fixed" and not s.get("flag") and s.get("asked") for s in it.get("said") or [])
                     and any(s["found"] == "left" and s.get("asked") for s in it.get("said") or []))
    mine = {}
    for s in says:
        if not s.get("asked") and s["found"] in ("fixed", "left"):
            key = s.get("item") or s.get("record")
            if s["found"] == "fixed" and not s.get("flag"):
                mine[key] = "fixed"
            elif s["found"] == "left":
                mine.setdefault(key, "left")
    fixed_own = sum(1 for v in mine.values() if v == "fixed")
    left_own = sum(1 for v in mine.values() if v == "left")
    return {"asked": len(asked), "fixed": fixed_asked + fixed_own, "left": left_asked + left_own, "fixed_asked": fixed_asked,
            "left_asked": left_asked, "fixed_own": fixed_own, "left_own": left_own,
            "nothing": sum(1 for s in says if s["found"] == "nothing"), "own": sum(1 for s in says if not s.get("asked")),
            "fixed_unchanged": sum(1 for s in says if s.get("flag")), "said": len(says)}


def strip(items: list, own: list | None = None) -> dict:
    """The change at a glance, in rows: {asked, answered, skipped (answered by a skip that counts as done), problems,
    fixed, left, approved, approved_by: [names], own}.
    Problems found = the asked rows the agent says it fixed or left, and those CodeCop's own run shows a problem on."""
    asked = [it for it in items if asks(it)]
    fixed = sum(1 for it in asked if problem_of(it) == "fixed")
    left = sum(1 for it in asked if problem_of(it) == "left")
    names: list = []
    for it in asked:
        if it.get("counted") != "approved":
            continue
        for p in it.get("proof") or []:
            name = (p.get("by_label") or ((p.get("resolution") or {}).get("by") if p["status"] == "not_needed" else "")
                    or ("a person" if p.get("by") == "person" else "the agent's user" if p["status"] == "approved" else ""))
            if name and name not in names:
                names.append(str(name).removeprefix("agent:"))
    a = agent_counts(items, own)
    return {"asked": len(asked), "answered": sum(1 for it in asked if answered(it)), "skipped": sum(1 for it in asked if it.get("skipped")),
            "problems": fixed + left, "fixed": fixed, "left": left,
            "approved": sum(1 for it in asked if it.get("counted") == "approved"), "approved_by": names[:5],
            "own": a["fixed_own"] + a["left_own"]}


def counts(items: list, own: list | None = None) -> dict:
    """The numbers a person can check, all in rows: items (every row), of (rows counted: done + approved + open), done,
    approved, open, optional, skipped (done rows that are skips), confirmed, blocked (skips that wait for a person); by_status (states by status); agent (agent_counts); strip (the strip)."""
    states = [p for it in items for p in it.get("proof") or []]
    by = {k: sum(1 for it in items if it.get("counted") == k) for k in ("done", "approved", "open", "optional")}
    return {"items": len(items), "of": by["done"] + by["approved"] + by["open"], **by,
            "confirmed": sum(1 for it in items if it.get("confirmed")), "skipped": sum(1 for it in items if it.get("skipped")),
            "blocked": sum(1 for it in items if it.get("counted") == "open" and any(p["status"] == "blocked" for p in it.get("proof") or [])),
            "states": len(states), "by_status": {s: sum(1 for p in states if p["status"] == s) for s in STATUSES},
            "agent": agent_counts(items, own), "strip": strip(items, own)}


def review_outcomes(raw: dict, *, hosted=False, compared=0, tenant=0):
    """Render only known counts, never arbitrary strings from a CI artifact."""
    from collections import Counter
    counts = Counter({k: n for k, n in raw.items() if type(n) is int and n > 0})

    def _n(n, noun, plural=None):
        return f"{n:,} {noun if n == 1 else plural or noun + 's'}"

    alerts = []
    for category, noun in (("failed", "failed check"), ("reported_problem", "reported problem"),
                           ("blocked", "blocker"), ("trade_off", "trade-off"), ("stale", "stale result"),
                           ("skipped", "skipped check"), ("approved", "approval without proof")):
        if counts[category]:
            alerts.append(_n(counts[category], noun, "approvals without proof" if category == "approved" else None))
    evidence = []
    if counts["ran"] > compared:
        kind = "execution check" if hosted else "local execution check"
        evidence.append(_n(counts["ran"] - compared, kind) + " passed")
    if counts["inspected"]:
        scope = " of tenant isolation" if tenant == counts["inspected"] and not hosted else ""
        evidence.append(_n(counts["inspected"], "source inspection") + scope)
    if counts["claimed"]:
        evidence.append(_n(counts["claimed"], "unverified claim"))
    absent = counts["missing"] + counts["not_checked"]
    if absent:
        evidence.append(_n(absent, "expectation") + " without evidence")
    return alerts, evidence


def count_line(c: dict) -> str:
    """"5 of 7 done (2 skipped) · 1 approved · 1 open · 2 optional"."""
    parts = [f"{c.get('done', 0)} of {c.get('of', 0)} done" + (f" ({c['skipped']} skipped)" if c.get("skipped") else "")]
    if c.get("approved"):
        parts.append(f"{c['approved']} approved")
    parts.append(f"{c['open']} open" if c.get("open") else "nothing open")
    if c.get("optional"):
        parts.append(f"{c['optional']} optional")
    return " · ".join(parts)


def agent_line(c: dict) -> str:
    """"2 problems fixed · 1 left" from counts()["agent"] (or the dict itself); "" when the agent fixed and left nothing."""
    a = c.get("agent") if isinstance(c.get("agent"), dict) else c
    if not a:
        return ""
    parts = []
    if a.get("fixed") or a.get("left"):
        parts.append(f"{a.get('fixed', 0)} problem{'' if a.get('fixed') == 1 else 's'} fixed")
        parts.append(f"{a.get('left', 0)} left")
    if a.get("fixed_unchanged"):
        parts.append(f"{a['fixed_unchanged']} {FIXED_UNCHANGED[0].lower() + FIXED_UNCHANGED[1:]}")
    return " · ".join(parts)


def strip_line(s: dict) -> str:
    """"Asked 9 | Answered 7 | Skipped 2 | Problems found 3 | Fixed 2 · Left 1 | Approved without proof 1 (Ana)"."""
    if not s or not s.get("asked"):
        return ""
    parts = [f"Asked {s['asked']}", f"Answered {s.get('answered', 0)}"] + ([f"Skipped {s['skipped']}"] if s.get("skipped") else [])
    parts.append(f"Problems found {s.get('problems', 0)}")
    if s.get("problems"):
        parts.append(f"Fixed {s.get('fixed', 0)} · Left {s.get('left', 0)}")
    if s.get("approved"):
        parts.append(f"Approved without proof {s['approved']}" + (f" ({', '.join(s.get('approved_by') or [])})" if s.get("approved_by") else ""))
    return " | ".join(parts)


def strip_sentence(s: dict) -> str:
    """"3 of 9 questions and checks led to a real problem · the agent found 1 more on its own"."""
    if not s or not s.get("asked"):
        return ""
    out = f"{s.get('problems', 0)} of {s['asked']} questions and checks led to a real problem"
    if s.get("own"):
        out += f" · the agent found {s['own']} more on its own"
    return out


# ---- expected values ("Expected") ------------------------------------------------------------------------------------------
# A small record per thing that grows or is bounded: the item (a table, an API, a job, a query, a list, an input ...), where
# it is (file or file#symbol), and one or more lines "<what>: <number with unit>", each with its source and date:
#     assets per album: up to 100,000 (user, 2026-12-12)          how much: the count or size of what grows, per driver
#     export API: 5 calls at once (developer)                      how often / at once
#     export API: 2 s (code: api/export.py:40)                     must fit in: a time or size budget, read from code
# Stored as an ordinary `expect` note, value {"expected": {item, kind, where, lines}}. A line from an agent is a guess
# (source developer) until a person confirms it in the console or the user says it in the session (source user). A guess
# never removes a Required answer.

EXPECTED_DIMS = ("how_much", "how_often", "fits_in")
DIM_WORDS = {"how_much": "How much", "how_often": "How often / at once", "fits_in": "Must fit in"}
EXPECTED_SOURCES = ("code", "data", "developer", "user")
CONFIRMED_SOURCES = ("code", "data", "user")
ITEM_KINDS = ("table", "api", "job", "query", "list", "input", "queue", "model_call", "outbound", "cache", "other")
ITEM_WORDS = {"table": "table", "api": "API", "job": "job", "query": "query", "list": "list screen", "input": "input",
              "queue": "consumer", "model_call": "model call", "outbound": "outbound call", "cache": "cache or background refresh",
              "other": "item"}
GUESS = "guess"
EXPECTED_LINES_MAX = 8
EXPECTED_MISSING_MAX = 3            # at most this many missing expected values are named per change
MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}
TIME_UNITS = {"ms": 1.0, "msec": 1.0, "millisecond": 1.0, "milliseconds": 1.0, "s": 1000.0, "sec": 1000.0, "secs": 1000.0,
              "second": 1000.0, "seconds": 1000.0, "min": 60000.0, "mins": 60000.0, "minute": 60000.0, "minutes": 60000.0,
              "h": 3600000.0, "hr": 3600000.0, "hour": 3600000.0, "hours": 3600000.0}
SIZE_UNITS = {"b": 1.0, "byte": 1.0, "bytes": 1.0, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024.0,
              "mib": 1024.0 ** 2, "gib": 1024.0 ** 3}
RATE = re.compile(r"(?i)\b(?:at once|in parallel|concurrent(?:ly)?|in flight|simultaneous(?:ly)?|per (?:second|sec|minute|min|hour|day)|"
                  r"an? (?:second|minute|hour|day)|/\s*(?:s|sec|min|h|hour|day)\b|calls? a (?:second|minute|hour|day)|rps|qps)")
BUDGET_WORDS = re.compile(r"(?i)\b(?:budget|limit|timeout|time limit|must fit|fit in|at most|memory|heap|response time|latency|"
                          r"p95|p99|deadline|within)\b")
# a time that is how much data is read (a window, a range, what is kept), not how long something may take
SPAN_WORDS = re.compile(r"(?i)\b(?:time range|date range|range|window|period|span|retention|retained|kept|history|lookback|"
                        r"days? of|hours? of)\b")
NUMBER = re.compile(r"(?i)(?<![\w.])(\d[\d,_]*(?:\.\d+)?|\.\d+)\s*(k|thousand|mn|million|m|bn|billion|b)?(?![\w])")
SOURCE_TAIL = re.compile(r"\s*\(\s*(code|data|developer|user|agent|guess)\b\s*:?\s*([^)]*)\)\s*$", re.I)


def amount_of(text) -> dict | None:
    """The number and unit a line states: {n, unit, kind: count|time|size|rate, upto, each}. n is in ms for a time, in
    bytes for a size; `unit` keeps the words after the number ("assets", "calls at once"). None when no number."""
    t = " ".join(str(text or "").split())
    m = NUMBER.search(t)
    if not m:
        return None
    raw = m.group(1).replace(",", "").replace("_", "")
    try:
        n = float(raw)
    except ValueError:
        return None
    mult = (m.group(2) or "").lower()
    rest = t[m.end():].strip()
    # a range ("50-100 items", "50 to 100", "between 1,000 and 5,000"): the upper bound is what to size for
    hi = re.match(r"^(?:-|–|to|and)\s*", rest, re.I)
    if hi:
        m2 = NUMBER.match(rest[hi.end():])
        if m2:
            try:
                n2 = float(m2.group(1).replace(",", "").replace("_", "")) * MULT.get((m2.group(2) or mult).lower(), 1.0) / MULT.get(mult, 1.0)
            except ValueError:
                n2 = None
            if n2 is not None and n2 >= n:
                n, mult, rest = n2, (m2.group(2) or mult).lower(), rest[hi.end() + m2.end():].strip()
    head = rest.split(" ")[0].lower().rstrip(".,;") if rest else ""
    # "1 m" is a minute only with nothing else around; "1m rows" is a million
    if mult == "m" and (not rest) and re.search(r"(?i)\b(?:time|timeout|takes?|run|job)\b", t[:m.start()]):
        head, mult = "min", ""
    if mult == "b" and head in ("", "of") and not re.search(r"(?i)rows|items|records", rest):
        mult, head = "", "b"       # "5 b": bytes, said plainly as a unit
    n *= MULT.get(mult, 1.0)
    out = {"n": n, "unit": rest[:80], "kind": "count", "upto": bool(re.search(r"(?i)\b(?:up to|at most|max(?:imum)?|no more than|<=?)\s*$", t[:m.start()])),
           "each": bool(re.search(r"(?i)\beach\b|per (?:item|call|request|row|page)\b", rest))}
    if head in TIME_UNITS:
        out.update(n=n * TIME_UNITS[head], kind="time", unit=" ".join(rest.split(" ")[1:])[:80])
    elif head in SIZE_UNITS and not re.search(r"(?i)rows|items", rest):
        out.update(n=n * SIZE_UNITS[head], kind="size", unit=" ".join(rest.split(" ")[1:])[:80])
    elif RATE.search(rest):
        out["kind"] = "rate"
    out["n"] = round(out["n"], 3)
    return out


def _today() -> str:
    import datetime
    return datetime.date.today().isoformat()


def expected_line(raw, source: str = "developer", at: str = "", by: str = "") -> dict:
    """One expected line checked: {what, dim, n, unit, kind, source, at, each?, upto?, where?, by?}. `raw` is a string
    "<what>: <number with unit>", optionally ending "(user)", "(developer)" or "(code: path:line)", or an object {what,
    amount | n + unit, dim?, source?, where?}. Raises ValueError naming what to fix."""
    where = ""
    if isinstance(raw, dict):
        what = " ".join(str(raw.get("what") or "").split())
        amount = raw.get("amount")
        if amount is None and raw.get("n") is not None:
            amount = f"{raw.get('n')} {raw.get('unit') or ''}"
        amount = " ".join(str(amount or "").split())
        source = str(raw.get("source") or source)
        where = str(raw.get("where") or "")
        dim = str(raw.get("dim") or "")
    else:
        text = " ".join(str(raw or "").split())
        tail = SOURCE_TAIL.search(text)
        if tail:
            source = tail.group(1).lower()
            where = tail.group(2).strip()
            text = text[:tail.start()].strip()
        what, sep, amount = text.rpartition(":") if ":" in text else ("", "", text)
        if not sep:
            raise ValueError(f"an expected value is `<what>: <number with unit>`, for example `assets per album: up to 100,000`; got {text[:120]!r}")
        what, dim = what.strip(), ""
        if NUMBER.fullmatch(amount.strip().split(" ")[0] or "x") is None and re.match(r"^\d+$", what.split(" ")[-1] or ""):
            raise ValueError(f"put the number after the colon: `<what>: <number with unit>`; got {text[:120]!r}")
    if source in ("agent", GUESS):
        source = "developer"
    if source not in EXPECTED_SOURCES:
        raise ValueError(f"an expected value's source is one of {', '.join(EXPECTED_SOURCES)}; got {source!r}")
    if not what or len(what) > 80 or not re.search(r"[A-Za-z]", what):
        raise ValueError(f"name what the number is about in a few words before the colon (`assets per album`, `export API`); got {what[:100]!r}")
    a = amount_of(amount)
    if a is None:
        raise ValueError(f"`{what}`: give a number (exact, not a bucket like `hundreds`): `{what}: 100,000`; got {amount[:80]!r}")
    if a["n"] <= 0 or a["n"] >= 1e15:
        raise ValueError(f"`{what}`: the number is more than 0 and less than 10^15")
    if not dim:
        if a["kind"] == "rate":
            dim = "how_often"
        elif a["kind"] == "time" and SPAN_WORDS.search(what) and not BUDGET_WORDS.search(what):
            dim = "how_much"        # "time range: 30 days" is the data a read covers, never a budget
        elif a["kind"] == "time":
            dim = "fits_in"
        elif a["kind"] == "size" and BUDGET_WORDS.search(what + " " + amount):
            dim = "fits_in"
        else:
            dim = "how_much"
    if dim not in EXPECTED_DIMS:
        raise ValueError(f"`dim` is one of {', '.join(EXPECTED_DIMS)}")
    if source == "code" and not cites(where):
        raise ValueError(f"`{what}`: a value read from code names its line: `(code: path:line)`")
    out = {"what": what, "dim": dim, "n": a["n"], "unit": a["unit"], "kind": a["kind"], "source": source, "at": at or _today()}
    for k in ("each", "upto"):
        if a[k]:
            out[k] = True
    if where:
        out["where"] = where[:200]
    if by:
        out["by"] = str(by)[:80]
    return out


def clean_expected(value) -> dict | None:
    """An expect note's value {"expected": {item, kind, where, lines: [line]}}, every line checked again; None when it is
    not that shape or holds no line."""
    e = value.get("expected") if isinstance(value, dict) else None
    if not isinstance(e, dict):
        return None
    item = " ".join(str(e.get("item") or "").split())[:80]
    kind = e.get("kind") if e.get("kind") in ITEM_KINDS else "other"
    where = re.sub(r"[\x00-\x1f`<>]+", "", str(e.get("where") or "")).strip()[:300]
    lines = []
    for ln in (e.get("lines") if isinstance(e.get("lines"), list) else [])[:EXPECTED_LINES_MAX]:
        if not isinstance(ln, dict):
            continue
        try:
            got = expected_line({k: ln.get(k) for k in ("what", "n", "unit", "dim", "source", "where")}, at=str(ln.get("at") or "")[:10],
                                by=str(ln.get("by") or ""))
        except ValueError:
            continue
        for k in ("each", "upto"):
            if ln.get(k) is True:
                got[k] = True
            else:
                got.pop(k, None)
        got["kind"] = ln.get("kind") if ln.get("kind") in ("count", "time", "size", "rate") else got["kind"]
        if got["kind"] in ("time", "size"):
            got["n"] = float(ln.get("n")) if isinstance(ln.get("n"), (int, float)) and not isinstance(ln.get("n"), bool) else got["n"]
        if ln.get("confirmed_by"):
            got["confirmed_by"] = str(ln["confirmed_by"])[:80]
        lines.append(got)
    if not item or not lines:
        return None
    out = {"item": item, "kind": kind, "where": where, "lines": lines}
    pr = e.get("pr_number")
    if isinstance(pr, int) and not isinstance(pr, bool) and 0 < pr < 10 ** 9:
        out["pr_number"] = pr          # the pull request the values were recorded for (the console links it)
    return {"expected": out}


def num_words(n: float) -> str:
    """100000 -> "100,000"; 2.5 -> "2.5"; 1e6 -> "1,000,000"."""
    return f"{int(round(n)):,}" if abs(n - round(n)) < 1e-9 or n >= 100 else f"{n:,.2f}".rstrip("0").rstrip(".")


def ms_words(ms: float) -> str:
    """0.4 ms, 12 ms, 1.1 s, 2.5 min."""
    if ms < 1:
        return f"{ms:.2f} ms".replace(".00 ms", " ms")
    if ms < 1000:
        return f"{ms:.0f} ms" if ms >= 10 else f"{ms:.1f} ms".replace(".0 ms", " ms")
    if ms < 120000:
        return f"{ms / 1000:.1f} s".replace(".0 s", " s")
    if ms < 3600000:
        return f"{ms / 60000:.1f} min".replace(".0 min", " min")
    return f"{ms / 3600000:.1f} h".replace(".0 h", " h")


def bytes_words(b: float) -> str:
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if b >= size:
            return f"{b / size:.1f} {unit}".replace(".0 ", " ")
    return f"{int(b)} bytes"


def amount_words(line: dict) -> str:
    """The number of a line as people read it: "up to 100,000 assets", "5 calls at once", "2 s"."""
    n, unit = float(line.get("n") or 0), str(line.get("unit") or "")
    if line.get("kind") == "time":
        s = ms_words(n)
    elif line.get("kind") == "size":
        s = bytes_words(n)
    else:
        s = num_words(n)
    s = (s + " " + unit).strip()
    return ("up to " if line.get("upto") else "") + s


def source_words(line: dict, basis: str = "") -> str:
    """"user, 2026-12-12" / "guess, 2026-12-12" / "confirmed by ana, 2026-12-13" / "code: api/x.py:40"."""
    src = str(line.get("source") or "developer")
    if src == "code":
        return "code" + (f": {line['where']}" if line.get("where") else "")
    word = (f"confirmed by {line['confirmed_by']}" if line.get("confirmed_by") else GUESS) if src == "developer" else src
    return ", ".join(x for x in (word, str(line.get("at") or "")) if x)


def line_words(line: dict, basis: str = "") -> str:
    """"assets per album: up to 100,000 (user, 2026-12-12)"."""
    return f"{line.get('what')}: {amount_words(line)} ({source_words(line, basis)})"


def is_guess(line: dict, basis: str = "") -> bool:
    """A line nobody confirmed: an agent's own number (source developer) no person confirmed in the console."""
    return str(line.get("source") or "developer") not in CONFIRMED_SOURCES and not line.get("confirmed_by")


def confirm_lines(value: dict, who: str, at: str = "") -> dict:
    """A person confirms an expected note in the console: every guess on it reads "confirmed by <who>"."""
    e = dict((value or {}).get("expected") or {})
    e["lines"] = [{**ln, "confirmed_by": str(who)[:80]} if is_guess(ln) else ln for ln in e.get("lines") or []]
    return {"expected": e}


def expected_text(value: dict, basis: str = "") -> str:
    """One line for a note's text and the lists: "<item> (<where>): line; line"."""
    e = (value or {}).get("expected") or {}
    head = e.get("item") or "item"
    if e.get("where"):
        head += f" ({e['where']})"
    return head + ": " + "; ".join(line_words(ln, basis) for ln in e.get("lines") or [])


def merge_expected(old: dict | None, new: dict) -> tuple[dict, list[str]]:
    """New lines over an entry's value: a line of the same `what` is replaced, unless the old one is confirmed and the new
    one is a guess (kept, and said). Returns (value, what was kept)."""
    if not old:
        return new, []
    o, n = old["expected"], new["expected"]
    by_what = {ln["what"].lower(): ln for ln in o.get("lines") or []}
    kept = []
    for ln in n["lines"]:
        cur = by_what.get(ln["what"].lower())
        if cur is not None and not is_guess(cur) and is_guess(ln):
            kept.append(line_words(cur))
            continue
        by_what[ln["what"].lower()] = ln
    lines = list(by_what.values())[-EXPECTED_LINES_MAX:]
    return {"expected": {"item": o.get("item") or n["item"], "kind": n.get("kind") if n.get("kind") != "other" else o.get("kind", "other"),
                         "where": n.get("where") or o.get("where") or "", "lines": lines}}, kept


def missing_words(kind: str, name: str, where: str, ask: str, read: list | None = None) -> str:
    """The one line for a missing expected value: what to ask the user, and what CodeCop read in the code."""
    out = f"No expected value for the new {ITEM_WORDS.get(kind, 'item')} `{name}` ({where}). Ask your user: {ask}"
    if read:
        out += " Read from the code: " + "; ".join(read[:3]) + "."
    return out


ASKS = {"table": "how many rows will `{name}` hold at most, and per what (per user, per tenant, per album)?",
        "api": "how many items does one call of `{name}` handle at most, and how many calls come at once (or per second)?",
        "job": "how many items does one run of `{name}` handle at most, and how often does it run?",
        "queue": "how many messages does `{name}` take per second at the busiest, and how many at once?",
        "outbound": "how many calls does `{name}` make at the busiest (per request, or per second), and how long may one take?",
        "cache": "how many entries does `{name}` hold at most, how large is one, and how often is it refreshed?",
        "query": "how many {driver} at most?",
        "list": "how many rows can `{name}` show at most (per user or per tenant)?",
        "model_call": "how many items go into one `{name}` call at most, and how many calls run at once?",
        "input": "how large can `{name}` get at most?",
        "other": "how much does `{name}` hold at most, and how often is it used?"}


def ask_words(kind: str, name: str, driver: str = "") -> str:
    return ASKS.get(kind, ASKS["other"]).format(name=name, driver=driver or "rows")


# ---- limit vs load: a recorded load against a limit the code has, arithmetic only when both are known ---------------------

def load_line(load: dict, limit: dict) -> str:
    """One line pairing an expected load with a limit read from the code, e.g. "50 items × 250 ms each, 16 at once = 4
    rounds ≈ 1 s, against a 1 s time limit: no room left". `load`: {items, each_ms, at_once, what} from expected lines;
    `limit`: {time_ms, cap, what, where} from the code. "" unless both sides hold a number that can be set against each
    other."""
    items, each, at_once = load.get("items"), load.get("each_ms"), load.get("at_once")
    t, cap = limit.get("time_ms"), limit.get("cap")
    where = f" ({limit['where']})" if limit.get("where") else ""
    what = load.get("what") or "items"
    if items and each and t:
        k = max(int(at_once or 1), 1)
        rounds = -(-int(items) // k)
        total = rounds * float(each)
        head = f"{num_words(items)} {what} × {ms_words(each)} each" + (f", {k} at once" if at_once else ", one after another")
        verdict = "over it" if total > t else ("no room left" if total >= 0.8 * t else f"{t / total:.1f}× room" if total else "room")
        return f"{head} ≈ {ms_words(total)}, against a {ms_words(t)} time limit{where}: {verdict}"
    if items and cap:
        if cap < items:
            return f"{num_words(items)} {what} expected, the code caps it at {num_words(cap)}{where}: the rest is cut or paged"
        return f"{num_words(items)} {what} expected, within the code's cap of {num_words(cap)}{where}"
    return ""


def run_closed(load: dict, limit_s, where: str = "") -> dict | None:
    """A Long run question answered by CodeCop's own arithmetic, once both numbers are recorded (the most items in one run,
    the longest an item takes; at once when stated): {status: shown when the worst case fits under the limit, not_shown
    when it does not, result: the limit-vs-load line, over}. None while a number is missing."""
    items, each = load.get("items"), load.get("each_ms")
    if not items or not each or not limit_s:
        return None
    line = load_line(load, {"time_ms": float(limit_s) * 1000.0, "where": where})
    k = max(int(load.get("at_once") or 1), 1)
    over = -(-int(items) // k) * float(each) > float(limit_s) * 1000.0
    return {"status": "not_shown" if over else "shown", "result": line, "over": over}


PASS_MS_MAX = 20.0      # one pass over kept state on the event loop past this many ms holds up every other request
BUSY_MAX = 0.5          # passes that take this share of every second of the event loop (or more) leave too little for the rest


def kept_closed(rate_s, kept_s, never: bool = False, most=None, pass_words: str = "", pass_ms=None, kept_from: str = "",
                per_s=None) -> dict | None:
    """A State kept question answered by CodeCop's own arithmetic once its numbers are recorded: how many it holds (added
    per second x how long each is kept; `most`: a bound your user gave instead) and, when a request path goes through all
    of it, the time of one pass at that size (`pass_ms`, measured by CodeCop on its own data) and, when the pass runs on
    each add, `per_s` passes a second. {status: shown | not_shown, result, size}; None while a number is missing. Never
    removed with entries still added reads as grows without bound."""
    if most:
        return {"status": "shown", "result": f"Holds up to {num_words(most)} entries (your user's bound)", "size": float(most)}
    if not rate_s:
        return None
    if never:
        day = float(rate_s) * 86400
        return {"status": "not_shown", "size": None,
                "result": f"Grows without bound: about {num_words(rate_s)} added a second and nothing removes them, {num_words(day)} a day "
                          "until the process restarts"}
    if not kept_s:
        return None
    size = float(rate_s) * float(kept_s)
    line = (f"Holds up to {num_words(size)} entries ({num_words(rate_s)} a second × kept {ms_words(float(kept_s) * 1000)}"
            + (f", {kept_from}" if kept_from else "") + ")")
    if pass_ms is None:
        return {"status": "shown", "result": line, "size": size}
    busy = float(per_s) * float(pass_ms) / 1000.0 if per_s else 0.0
    over = float(pass_ms) >= PASS_MS_MAX or busy >= BUSY_MAX
    tail = f" {num_words(per_s)} times a second, about {ms_words(busy * 1000)} of every second" if per_s else ""
    return {"status": "not_shown" if over else "shown", "size": size,
            "result": f"{line}; {pass_words or 'a pass over all of it'} takes about {ms_words(float(pass_ms))} at that size (CodeCop's own data of "
                      f"that size), on the event loop{(',' + tail) if tail else ''}" + (": every other request waits behind it" if over else "")}


# ---- a new query's limit ("Holds up to") -------------------------------------------------------------------------------------
# A new or edited read: CodeCop names what grows (by reading how each table is reached), proposes three sizes with the
# largest at the expected value, and the agent measures them. CodeCop computes the limit, never the agent: on the
# median (p50), interpolated when a point is already over the budget, flat when the exponent between the last two points is
# under 0.3, else extrapolated from the largest point at least linearly; never across a plan change.

LIMIT_FORM = {
    "grows": "what grows, in a few words: CodeCop's reading (`as named`) or your correction (`names in the list`)",
    "statement": "prepared or literal: how the app sends it (prepared with bound parameters, or values written into the text)",
    "command": "the command or test you ran",
    "sizes": "the sizes you measured, smallest first (three; one is enough only at the expected size with 100× room): each "
             "{size, rows: {table: rows counted}, data: generated|fixture|copy, runs, p50_ms, p95_ms, rows_returned, "
             "result_bytes, temp_bytes (or null), plan: the plan's main step}"}
NOTHING_GROWS = ("Not recorded: nothing grows in this read ({why}), so no sizes are asked and its sizes state is not held "
                 "against the change. Nothing more to do on it unless you changed the query.")
SIZE_KEYS = ("size", "rows", "data", "runs", "p50_ms", "p95_ms", "rows_returned", "result_bytes", "temp_bytes", "plan",
             "read_rows", "read_bytes", "memory_bytes", "spilled", "cpu_ms", "best_ms")
SIZE_OPTIONAL = ("result_bytes", "temp_bytes", "read_rows", "read_bytes", "memory_bytes", "spilled", "cpu_ms", "best_ms")
# what a size read and used, as the engine counts it (CodeCop's own runs): the limit rests on these, time is secondary
SIZE_MEASURES = ("read_rows", "read_bytes", "memory_bytes", "spilled")
SIZE_TIMES = ("cpu_ms", "best_ms")       # the fastest run's CPU time and wall time: never the middle of noisy runs
TIME_FIRM = 2.0         # time alone finds a problem only past this many times its budget; within it, "close to its limit"
NOISY = 2.0             # p95 over p50 above this: measure that size again
FLAT_K = 0.3            # growth exponent between the last two points under this: flat
HEADROOM = 100.0        # one size is enough when it is this many times under the budget at the expected size
SPREAD = 10.0           # the largest size at least this many times the smallest
LIMIT_DEFAULTS = {"hot_ms": 100.0, "other_ms": 1000.0, "result_mb": 50.0, "hot_read_mb": 100.0, "other_read_mb": 1000.0, "memory_mb": 50.0}
# the memory budget of an engine when none is set ([prove] query_memory_mb, hosted proof.query_memory_mb): a ClickHouse
# GROUP BY holds its groups in memory and its memory tracker moves 10-30% between identical runs, so 50 MB decided most
# of its limits on the least steady measure
MEMORY_MB_BY_ENGINE = {"clickhouse": 2000.0}


def memory_budget(engine: str, set_mb=None) -> float:
    """The memory a new query may use, in MB: a value that is set wins on every engine, else the engine's default."""
    if isinstance(set_mb, (int, float)) and not isinstance(set_mb, bool) and set_mb > 0:
        return float(set_mb)
    return MEMORY_MB_BY_ENGINE.get(str(engine or "").lower(), LIMIT_DEFAULTS["memory_mb"])
LADDERS = {"list": (10, 100, 1000), "unique": (1000, 10000, 100000), "rows": (10000, 100000, 1000000)}
# the plan's shape compared between sizes: the join kind, the aggregate kind, and index vs full scan (gather, limits, sorts
# and materialize steps come and go without bending the curve)
PLAN_KINDS = (("hash join", "hash join"), ("nested loop", "nested loop"), ("merge join", "merge join"),
              ("hashaggregate", "hash aggregate"), ("hash aggregate", "hash aggregate"), ("groupaggregate", "group aggregate"),
              ("group aggregate", "group aggregate"), ("mixedaggregate", "hash aggregate"), ("external merge", "spills to disk"),
              ("index only scan", "index"), ("index scan", "index"), ("bitmap", "index"), ("index lookup", "index"),
              ("seq scan", "full scan"), ("full scan", "full scan"), ("table scan", "full scan"))
LIMIT_WORDS = {"holds": "holds", "problem": "Problem found", "unsure": "unsure", "open": "", "close": "close to its time limit"}


def nice_size(n: float) -> int:
    """A round size near n: 1, 2, 3, 5 times a power of ten."""
    if n <= 1:
        return 1
    import math
    p = 10 ** math.floor(math.log10(n))
    return int(min((1, 2, 3, 5, 10), key=lambda m: abs(m * p - n)) * p)


def two_figures(n: float) -> float:
    """n rounded to two significant figures (31.6 -> 32, 254,000 -> 250,000)."""
    import math
    if n <= 0:
        return 0
    p = 10 ** (math.floor(math.log10(n)) - 1)
    return round(n / p) * p if n >= 10 else round(n, 1)


def propose_sizes(expected: float | None, ladder: str = "rows") -> list:
    """Three sizes, the largest at the expected value (else the default ladder of the driver's kind)."""
    if expected and expected >= 3:
        top = int(round(expected))
        return sorted({max(1, nice_size(top / 100)), max(2, nice_size(top / 10)), top})[-3:] if top >= 100 else \
            sorted({1, max(2, top // 3), top})
    return list(LADDERS.get(ladder, LADDERS["rows"]))


def figures_of(figures, spec: dict | None = None, strict: bool = True) -> dict:
    """A query row's answer (the agent's measurement at three sizes, or one with 100× room), checked. Raises ValueError
    naming what to fix. `spec`: the row's limit detail (driver table, expected value, budget) for the checks that need it.
    `strict` False: only the shape (a record that arrives already computed, from the checkout or a job)."""
    spec = spec or {}
    if not isinstance(figures, dict):
        raise ValueError(f"a query's answer is an object with the fields: {', '.join(LIMIT_FORM)}")
    unknown = [k for k in figures if k not in LIMIT_FORM]
    if unknown:
        raise ValueError(f"not fields of a query's answer: {', '.join(unknown)}; its fields are: {', '.join(LIMIT_FORM)} "
                         f"(each size: {', '.join(SIZE_KEYS)})")
    missing = [k for k in LIMIT_FORM if figures.get(k) in (None, "", [], {})]
    if missing:
        raise ValueError(f"missing fields: {', '.join(missing)} (each one: {'; '.join(f'{k}: {LIMIT_FORM[k]}' for k in missing)})")
    st = " ".join(str(figures["statement"]).lower().split())
    st = "prepared" if st.startswith("prep") else "literal" if st.startswith("lit") else st
    if st not in ("prepared", "literal"):
        raise ValueError("`statement` is prepared (sent with bound parameters, as most drivers and ORMs do) or literal")
    sizes = figures["sizes"]
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= 6:
        raise ValueError("`sizes` is a list of the sizes you measured: three (or one at the expected size with 100× room), each an object")
    pts = []
    for i, p in enumerate(sizes):
        if not isinstance(p, dict):
            raise ValueError(f"sizes[{i}] is an object: {', '.join(SIZE_KEYS)}")
        bad = [k for k in p if k not in SIZE_KEYS]
        if bad:
            raise ValueError(f"sizes[{i}]: not fields of a size: {', '.join(bad)}; a size has: {', '.join(SIZE_KEYS)}")
        lack = [k for k in SIZE_KEYS if k not in SIZE_OPTIONAL and p.get(k) in (None, "", {})]
        if lack:
            raise ValueError(f"sizes[{i}]: missing {', '.join(lack)}")
        rows = p["rows"]
        if not isinstance(rows, dict) or not rows or len(rows) > 50:
            raise ValueError(f"sizes[{i}].rows is {{table: rows counted}} for the tables the query reads, counted after loading")
        q = {"size": _num(p["size"], f"sizes[{i}].size"),
             "rows": {" ".join(str(t).split())[:120]: _num(n, f"sizes[{i}].rows.{t}", True) for t, n in rows.items()}}
        if q["size"] <= 0:
            raise ValueError(f"sizes[{i}].size is more than 0")
        if p["data"] not in FIGURES_DATA:
            raise ValueError(f"sizes[{i}].data is one of: {', '.join(FIGURES_DATA)}")
        q["data"] = p["data"]
        q["runs"] = _num(p["runs"], f"sizes[{i}].runs", True)
        if q["runs"] < 3:
            raise ValueError(f"sizes[{i}].runs: run each size at least 3 times after one warm-up, so p50 and p95 mean something")
        q["p50_ms"], q["p95_ms"] = _num(p["p50_ms"], f"sizes[{i}].p50_ms"), _num(p["p95_ms"], f"sizes[{i}].p95_ms")
        if q["p95_ms"] < q["p50_ms"]:
            raise ValueError(f"sizes[{i}]: p95_ms is at least p50_ms")
        if strict and q["p50_ms"] > 0 and q["p95_ms"] > NOISY * q["p50_ms"] and q["p95_ms"] >= 5:
            raise ValueError(f"sizes[{i}] (size {num_words(q['size'])}) is noisy: its p95 is {q['p95_ms'] / q['p50_ms']:.1f}× its p50. "
                             "Run that size again (one warm-up, then the runs) and answer with the new numbers")
        q["rows_returned"] = _num(p["rows_returned"], f"sizes[{i}].rows_returned", True)
        for k in SIZE_OPTIONAL:
            v = p.get(k)
            if v in (None, "") or (isinstance(v, str) and v.strip().lower().startswith(("n/a", "not", "unknown", "null", "none"))):
                continue
            q[k] = _num(v, f"sizes[{i}].{k}", k not in SIZE_TIMES)
        plan = " ".join(str(p["plan"]).split())[:300]
        if plan.lower().startswith("not obtained") and len(plan[len("not obtained"):].strip(" :-,")) < 3:
            raise ValueError(f"sizes[{i}].plan is the plan's main step, or 'not obtained: <why>'")
        q["plan"] = plan
        table = str(spec.get("table") or "").lower()
        as_named = " ".join(str(figures.get("grows") or "").lower().split()) in ("as named", "as read", str(spec.get("grows") or "").lower())
        if strict and table and spec.get("counts") == "rows" and as_named:
            got = next((n for t, n in q["rows"].items() if t.split(".")[-1].strip('"`').lower() == table), None)
            if got is not None and got < 0.9 * q["size"]:
                raise ValueError(f"sizes[{i}]: {table} has {num_words(got)} rows counted, fewer than the size {num_words(q['size'])} you "
                                 f"measured it at; load the rows, count them (SELECT count(*)), run ANALYZE, then time it")
        pts.append(q)
    for i in range(1, len(pts)):
        if pts[i]["size"] <= pts[i - 1]["size"]:
            raise ValueError("`sizes` grow strictly, smallest first; got " + " / ".join(num_words(p["size"]) for p in pts))
    if not strict:
        pass
    elif len(pts) == 1:
        e = (spec.get("expected") or {})
        if not e.get("n") or e.get("guess"):
            raise ValueError("one size is enough only at an expected value someone confirmed; measure three sizes" +
                             (f": {' / '.join(num_words(s) for s in spec.get('sizes') or [])}" if spec.get("sizes") else ""))
        if pts[0]["size"] < 0.9 * float(e["n"]):
            raise ValueError(f"the one size is the expected value, {num_words(e['n'])}; got {num_words(pts[0]['size'])}")
        if pts[0]["p95_ms"] * HEADROOM > budget_of(spec):
            raise ValueError(f"one size is enough only {HEADROOM:g}× under the {ms_words(budget_of(spec))} budget; at "
                             f"{ms_words(pts[0]['p95_ms'])} measure three sizes" + (f": {' / '.join(num_words(s) for s in spec.get('sizes') or [])}" if spec.get("sizes") else ""))
    elif len(pts) < 3:
        raise ValueError("measure three sizes (one is enough only at the expected size with 100× room)")
    elif pts[-1]["size"] < SPREAD * pts[0]["size"]:
        raise ValueError(f"spread the sizes: the largest at least {SPREAD:g}× the smallest (got {num_words(pts[0]['size'])} to {num_words(pts[-1]['size'])})")
    return {"grows": " ".join(str(figures["grows"]).split())[:160], "statement": st, "command": " ".join(str(figures["command"]).split())[:400],
            "sizes": pts}


def budget_of(spec: dict | None) -> float:
    """The time budget of a row in ms: its own (spec.budget_ms), else the default for a path that is not hot."""
    return float((spec or {}).get("budget_ms") or LIMIT_DEFAULTS["other_ms"])


def plan_shape(plan: str) -> tuple:
    """The plan's shape (PLAN_KINDS) as a sorted tuple, compared between sizes; () when the text names none."""
    low = " ".join(str(plan or "").lower().split())
    if low.startswith("not obtained"):
        return ()
    got = set()
    for word, kind in PLAN_KINDS:
        if word in low:
            got.add(kind)
            low = low.replace(word, " ")
    return tuple(sorted(got))


def fit(points: list, budget: float, key: str = "p50_ms") -> dict:
    """The limit from measured points [{size, <key>, plan}] against `budget`: {limit (None: holds, flat), how, k,
    unsure?}. Interpolates in log-log when a point is already over the budget; flat when k between the last two points
    is under FLAT_K; else extrapolates from the largest point with k = max(k, 1). Never across a plan change: `unsure`."""
    import math
    pts = [p for p in points if p.get(key) is not None]
    if not pts:
        return {"limit": None, "how": "not measured"}
    y = lambda p: max(float(p[key]), 1e-3)      # noqa: E731
    shapes = []
    for p in pts:       # "same", "same as above": the size before's shape
        text = " ".join(str(p.get("plan") or "").lower().split())
        shapes.append(shapes[-1] if shapes and text.startswith(("same", "as above", "unchanged", "ditto")) else plan_shape(text))
    # a change is two named shapes where neither holds the other (a main step written more briefly is not a change)
    named = [s for s in shapes if s]
    changed = any(not (set(a) <= set(b) or set(b) <= set(a)) for a, b in zip(named, named[1:]))
    for a, b, sa, sb in zip(pts, pts[1:], shapes, shapes[1:]):
        if y(a) <= budget < y(b):
            k = math.log(y(b) / y(a)) / math.log(b["size"] / a["size"])
            lim = a["size"] * (budget / y(a)) ** (1 / k) if k > 0 else b["size"]
            out = {"limit": lim, "how": "crossed", "k": round(k, 2)}
            if sa and sb and not (set(sa) <= set(sb) or set(sb) <= set(sa)):
                out.update(limit=b["size"], how="crossed", unsure=f"the plan changes between {num_words(a['size'])} and {num_words(b['size'])}",
                           below=True)
            return out
    if y(pts[0]) > budget:
        return {"limit": pts[0]["size"], "how": "over at the smallest size", "below": True}
    if len(pts) < 2:
        return {"limit": None, "how": "one size", "k": None}
    a, b = pts[-2], pts[-1]
    k = math.log(y(b) / y(a)) / math.log(b["size"] / a["size"])
    if changed:
        return {"limit": None, "how": "unsure", "k": round(k, 2),
                "unsure": "the plan changes between sizes (" + " → ".join(" / ".join(s) for s in dict.fromkeys(shapes) if s) + ")"}
    if k < FLAT_K:
        return {"limit": None, "how": "flat", "k": round(k, 2)}
    k = max(k, 1.0)
    return {"limit": b["size"] * (budget / y(b)) ** (1 / k), "how": "extrapolated", "k": round(k, 2)}


def measured(pts: list) -> bool:
    """Whether every size carries what it read (CodeCop's own runs): then the limit rests on rows, bytes and memory."""
    return bool(pts) and all(p.get("read_bytes") is not None for p in pts)


def _at(pts: list, key: str, n: float, k: float | None) -> float | None:
    """`key` at size n: the measured value at a size run, between two sizes along their slope, past the largest along
    the growth exponent k (the shape of what it reads; 0 when flat)."""
    import math
    got = [p for p in pts if p.get(key) is not None]
    if not got:
        return None
    for p in got:
        if p["size"] == n:
            return float(p[key])
    for a, b in zip(got, got[1:]):
        if a["size"] < n < b["size"] and a[key] > 0 and b[key] > 0:
            kk = math.log(b[key] / a[key]) / math.log(b["size"] / a["size"])
            return float(a[key]) * (n / a["size"]) ** kk
    edge = got[-1] if n > got[-1]["size"] else got[0]
    return float(edge[key]) * (n / edge["size"]) ** max(float(k or 0), 0.0)


def _time_limit(pts: list, budget: float, key: str, k: float | None) -> float | None:
    """The size where `key` (a time) passes `budget`: between two sizes run, along their slope; past the largest, along
    the growth exponent of what the query reads (k; time grows as the reads do, its own slope between noisy runs says
    less); None when the reads are flat and no size ran over it."""
    import math
    y = lambda p: max(float(p[key]), 1e-3)      # noqa: E731
    for a, b in zip(pts, pts[1:]):
        if y(a) <= budget < y(b):
            kk = math.log(y(b) / y(a)) / math.log(b["size"] / a["size"])
            return a["size"] * (budget / y(a)) ** (1 / kk) if kk > 0 else b["size"]
    if y(pts[0]) > budget:
        return float(pts[0]["size"])
    if k is None or k < FLAT_K:
        return None
    return pts[-1]["size"] * (budget / y(pts[-1])) ** (1 / k)


def _slope(pts: list, key: str) -> float | None:
    """How `key` grows between the two largest sizes (log-log), or None."""
    import math
    got = [p for p in pts if p.get(key) is not None]
    if len(got) < 2:
        return None
    a, b = got[-2], got[-1]
    if a[key] <= 0 or b[key] <= 0:
        return 0.0 if b[key] <= a[key] else 1.0
    return round(math.log(b[key] / a[key]) / math.log(b["size"] / a["size"]), 2)


def _measure_limit(pts: list, budget: float, key: str) -> float | None:
    """The size where `key` (bytes read, memory) passes `budget`: between two sizes run, along their slope; past the
    largest, along the slope of the two largest; None when that slope is flat."""
    import math
    for a, b in zip(pts, pts[1:]):
        if a[key] <= budget < b[key]:
            if a[key] <= 0:
                return float(b["size"])
            kk = math.log(b[key] / a[key]) / math.log(b["size"] / a["size"])
            return a["size"] * (budget / a[key]) ** (1 / kk) if kk > 0 else float(b["size"])
    if pts[0][key] > budget:
        return float(pts[0]["size"])
    k = _slope(pts, key)
    if k is None or k < FLAT_K or pts[-1][key] <= 0:
        return None
    return pts[-1]["size"] * (budget / pts[-1][key]) ** (1 / k)


def time_key(pts: list) -> str:
    """The time a limit is read from: the fastest run's CPU time where the engine counts it, else its fastest wall time,
    else (an agent's answer) the middle run."""
    return next((k for k in SIZE_TIMES if pts and all(p.get(k) is not None for p in pts)), "p50_ms")


def _measured_limit(fig: dict, spec: dict) -> dict:
    """limit_of for a run that counted what each size read: the growth shape from rows and bytes read, the limit the
    smallest of where bytes read pass the read budget, where memory passes the memory budget and where time passes its
    budget; time alone is "close to the limit" up to TIME_FIRM times its budget and a problem only past that."""
    pts = fig.get("sizes") or []
    budget = budget_of(spec)
    read_mb = float(spec.get("read_mb") or LIMIT_DEFAULTS["other_read_mb"])
    mem_mb = float(spec.get("memory_mb") or LIMIT_DEFAULTS["memory_mb"])
    mb = float(spec.get("result_mb") or LIMIT_DEFAULTS["result_mb"])
    r = fit(pts, read_mb * 1e6, "read_bytes")          # for a plan change between sizes (unsure)
    ks = [x for x in (_slope(pts, "read_bytes"), _slope(pts, "read_rows")) if x is not None]
    k = max(ks) if ks else None          # the shape: what grows fastest of rows and bytes read, between the two largest sizes
    flat = k is not None and k < FLAT_K
    out = {"budget_ms": budget, "result_mb": mb, "read_mb": read_mb, "memory_mb": mem_mb, "k": k, "by": "read",
           "how": "flat" if flat else "measured", "limits": {}}
    limits = out["limits"]
    lr = _measure_limit(pts, read_mb * 1e6, "read_bytes")
    if lr is not None:
        limits["read"] = lr
    if all(p.get("memory_bytes") is not None for p in pts):
        lm = _measure_limit(pts, mem_mb * 1e6, "memory_bytes")
        if lm is not None:
            limits["memory"] = lm
        out["k_memory"] = _slope(pts, "memory_bytes")
    if len(pts) >= 2 and all(p.get("result_bytes") is not None for p in pts):
        s = fit([{"size": p["size"], "b": p["result_bytes"], "plan": p.get("plan") or ""} for p in pts], mb * 1e6, "b")
        if s.get("limit") is not None:
            limits["size"] = s["limit"]
    tk = time_key(pts)
    out["time_key"] = tk
    t1 = _time_limit(pts, budget, tk, None if flat else k)
    t2 = _time_limit(pts, budget * TIME_FIRM, tk, None if flat else k)
    if t1 is not None:
        limits["time"] = t1
    if r.get("unsure"):
        out["unsure"] = r["unsure"]
    firm = {w: v for w, v in limits.items() if w != "time"}
    pick = min(limits.items(), key=lambda kv: kv[1]) if limits else None
    out["limit"] = pick[1] if pick else None
    out["by"] = pick[0] if pick else "read"
    if pick and pick[1] <= pts[0]["size"]:
        out["below"] = True
    e = spec.get("expected") or {}
    en = float(e.get("n") or 0)
    if en:
        out["expected"] = en
        if e.get("id"):
            out["expected_id"] = str(e["id"])[:20]
    firm_limit = min(firm.values()) if firm else None
    if out.get("unsure") and not out.get("below"):
        out["verdict"] = "unsure"
    elif not en:
        out["verdict"] = "open" if out["limit"] is not None else "holds"
    elif firm_limit is not None and firm_limit < en:
        out["verdict"] = "problem"
    elif t1 is not None and t1 < en:
        out["verdict"] = "problem" if t2 is not None and t2 < en else "close"
    else:
        out["verdict"] = "holds"
    if en and out["limit"] is not None:
        out["x"] = out["limit"] / en
    at = en or pts[-1]["size"]
    out["at"] = at
    out["read_at"] = _at(pts, "read_bytes", at, 0 if flat else k)
    if all(p.get("memory_bytes") is not None for p in pts):
        out["memory_at"] = _at(pts, "memory_bytes", at, max(float(out.get("k_memory") or 0), 0) if not flat else 0)
    out["time_at"] = _at(pts, tk, at, 0 if flat else k)
    for key in ("limit", "read_at", "memory_at", "time_at"):
        if out.get(key) is not None:
            out[key] = float(round(out[key], 3))
    out["limits"] = {w: float(round(v, 3)) for w, v in limits.items()}
    return out


def limit_of(fig: dict, spec: dict | None = None) -> dict:
    """CodeCop's limit from a checked answer (figures_of) and the row's spec {budget_ms, result_mb, read_mb, memory_mb,
    expected: {n, words, guess}, unit, name}: {limit, by (time|size|read|memory), how, k, verdict (holds|problem|close|
    unsure|open), x (limit over expected), budget_ms, result_mb, size_limit?, unsure?, expected?}. When every size counted
    what it read (CodeCop's own runs) the limit rests on that (_measured_limit). Arithmetic only; the words are limit_words."""
    spec = spec or {}
    if measured(fig.get("sizes") or []):
        return _measured_limit(fig, spec)
    budget = budget_of(spec)
    mb = float(spec.get("result_mb") or LIMIT_DEFAULTS["result_mb"])
    pts = fig.get("sizes") or []
    t = fit(pts, budget, "p50_ms")
    out = {"budget_ms": budget, "result_mb": mb, "how": t["how"], "k": t.get("k"), "by": "time", "limit": t["limit"]}
    if t.get("unsure"):
        out["unsure"] = t["unsure"]
    if t.get("below"):
        out["below"] = True
    if len(pts) >= 2 and all(p.get("result_bytes") is not None for p in pts):
        s = fit([{"size": p["size"], "b": p["result_bytes"], "plan": ""} for p in pts], mb * 1e6, "b")
        if s["limit"] is not None:
            out["size_limit"] = s["limit"]
            if out["limit"] is None or s["limit"] < out["limit"]:
                out.update(limit=s["limit"], by="size")
                if s.get("below"):
                    out["below"] = True
    elif len(pts) == 1 and pts[0].get("result_bytes") is not None and pts[0]["result_bytes"] > mb * 1e6:
        out.update(limit=pts[0]["size"], by="size", below=True)
    e = spec.get("expected") or {}
    en = float(e.get("n") or 0)
    if en:
        out["expected"] = en
        if e.get("id"):
            out["expected_id"] = str(e["id"])[:20]       # the expected note it was set against (the console links the two)
    if out.get("unsure") and not out.get("below"):
        out["verdict"] = "unsure"
    elif out["limit"] is None:
        out["verdict"] = "holds" if pts else "open"
        if en and len(pts) == 1:
            out["x"] = HEADROOM
    elif en and out.get("below") and out.get("unsure") and en < out["limit"]:
        out["verdict"] = "unsure"       # over the budget at a size above the expected value, across a plan change: not known below it
    elif en:
        out["x"] = out["limit"] / en
        out["verdict"] = "problem" if out["limit"] < en else "holds"
    else:
        out["verdict"] = "open"
    if out["limit"] is not None:
        out["limit"] = float(round(out["limit"], 3))
    return out


def _trim(v: float) -> str:
    """A time for a curve: 0.10 / 1.1 / 10.6 s style, one unit for all points (chosen by the largest)."""
    return f"{v:.2f}" if v < 1 else f"{v:.1f}" if v < 100 else f"{v:,.0f}"


def curve_words(pts: list) -> str:
    """"3 / 30 / 300 → 0.10 / 1.1 / 10.6 s" (p50), the unit chosen by the largest time."""
    if not pts:
        return ""
    big = max(p["p50_ms"] for p in pts)
    div, unit = (1000.0, "s") if big >= 1000 else (1.0, "ms")
    return " / ".join(num_words(p["size"]) for p in pts) + " → " + " / ".join(_trim(p["p50_ms"] / div) for p in pts) + f" {unit}"


BY_WORDS = {"read": "what it reads passes {read}", "memory": "the memory it uses passes {memory}", "size": "the result passes {result}",
            "time": "its time passes its {time}"}


def _measures_words(lim: dict, unit: str) -> str:
    """"at 5,000,000 rows it reads 4.1 GB and uses 310 MB (budget 1 GB read, 2 GB memory); time 140 ms": what the query
    reads and uses at the expected size (else the largest run), against its budgets, then its time."""
    at = lim.get("at")
    parts = []
    if lim.get("read_at") is not None:
        parts.append(f"reads {bytes_words(lim['read_at'])}")
    if lim.get("memory_at") is not None:
        parts.append(f"uses {bytes_words(lim['memory_at'])}")
    budgets = [f"{bytes_words(lim['read_mb'] * 1e6)} read"] + ([f"{bytes_words(lim['memory_mb'] * 1e6)} memory"] if lim.get("memory_at") is not None else [])
    text = (f"at {num_words(at)} {unit} it " if at else "it ") + " and ".join(parts) + f" (budget {', '.join(budgets)})"
    if lim.get("time_at") is not None:
        cpu = " of CPU" if lim.get("time_key") == "cpu_ms" else ""
        text += f"; time {ms_words(lim['time_at'])}{cpu}"
        if lim.get("verdict") == "close":
            text += f", close to its {ms_words(lim['budget_ms'])} budget"
        elif lim.get("by") == "time" and lim.get("verdict") == "problem":
            text += f", over {TIME_FIRM:g}× its {ms_words(lim['budget_ms'])} budget"
    return text


def _measured_words(fig: dict, lim: dict, spec: dict, name: str, unit: str) -> str:
    pts = fig.get("sizes") or []
    measures = _measures_words(lim, unit)
    if lim.get("unsure") and not lim.get("below"):
        nxt = num_words(nice_size(pts[-1]["size"] * 3)) if pts else "a larger size"
        return f"`{name}`: limit unsure: {lim['unsure']}; {measures}. Measure a fourth size, {nxt}, and answer again"
    if lim.get("limit") is None:
        how = "reads the same as" if lim.get("how") == "flat" else "holds as"
        return f"`{name}`: {how} {unit} grow: {measures}"
    about = ("below " if lim.get("below") else "up to about ") + num_words(two_figures(lim["limit"]))
    why = BY_WORDS.get(lim.get("by") or "read", "").format(read=bytes_words(lim["read_mb"] * 1e6), memory=bytes_words(lim["memory_mb"] * 1e6),
                                                          result=f"{lim['result_mb']:g} MB", time=ms_words(lim["budget_ms"]) + " budget")
    return f"`{name}`: holds {about} {unit} ({why} there): {measures}"


def limit_words(fig: dict, lim: dict, spec: dict | None = None) -> str:
    """The row's result text, plain: "`q`: holds up to about 32 names per call (3 / 30 / 300 → 0.10 / 1.1 / 10.6 s).
    Expected: 300 names per call (user). Problem found." From CodeCop's own runs, what it reads and uses: "`q`: holds up
    to about 4,100,000 rows per tenant (what it reads passes 1 GB there): at 5,000,000 rows per tenant it reads 4.1 GB and
    uses 310 MB (budget 1 GB read, 50 MB memory); time 140 ms. Expected: ... Problem found." """
    spec = spec or {}
    name = spec.get("name") or "this query"
    grows = " ".join(str(fig.get("grows") or "").split())
    own = grows.split(" (")[0].split(";")[0][:60] if grows and grows.lower() not in ("as named", "as read") else ""
    unit = own or spec.get("unit") or "rows"       # the agent's correction of what grows names the sizes it measured
    pts = fig.get("sizes") or []
    curve = curve_words(pts)
    budget = f"{ms_words(lim['budget_ms'])} budget"
    if lim.get("read_mb") is not None:
        head = _measured_words(fig, lim, spec, name, unit)
    elif lim.get("unsure") and not lim.get("below"):
        nxt = num_words(nice_size(pts[-1]["size"] * 3)) if pts else "a larger size"
        head = f"`{name}`: limit unsure: {lim['unsure']} ({curve})" + ("" if "too little to tell" in str(lim["unsure"]) else
                                                                      f". Measure a fourth size, {nxt}, and answer again")
    elif lim["limit"] is None:
        if len(pts) == 1:
            head = (f"`{name}`: {ms_words(pts[0]['p95_ms'])} at the expected {num_words(pts[0]['size'])} {unit}, at least "
                    f"{HEADROOM:g}× under the {budget}: holds")
        else:
            head = f"`{name}`: flat as {unit} grow ({curve}), well under the {budget}"
    else:
        what = "the result passes " + f"{lim['result_mb']:g} MB" if lim["by"] == "size" else f"p50 passes the {budget}"
        about = ("below " if lim.get("below") else "up to about ") + num_words(two_figures(lim["limit"]))
        head = f"`{name}`: holds {about} {unit} ({curve}; {what} there)"
        if lim.get("unsure"):
            head += f"; {lim['unsure']}"
    e = spec.get("expected") or {}
    tail = ""
    if e.get("n"):
        words = str(e.get("words") or num_words(e["n"]))
        tail = f" Expected: {words}" + (" (a guess)" if e.get("guess") and "guess" not in words else "") + "."
        if lim["verdict"] == "problem":
            tail += " Problem found."
        elif lim["verdict"] == "close":
            tail += " Holds, close to its time limit."
        elif lim["verdict"] == "holds" and lim.get("x") and lim["limit"] is not None:
            x = lim["x"]
            tail += f" Holds to {x:,.0f}× the expected size." if x >= 10 else f" Holds to {x:.1f}× the expected size."
    elif lim["verdict"] != "unsure":
        tail = " Expected: not recorded, so no verdict: ask your user and record it with note."
    return (head + "." + tail).replace("..", ".")[:600]


def limit_outcome(lim: dict) -> str | None:
    """The record's outcome: does_not_hold when the limit is below the expected value, holds when it is above (or flat),
    None (no verdict) when unsure or nothing is expected."""
    return {"problem": "does_not_hold", "holds": "holds", "close": "holds"}.get(lim.get("verdict") or "")


def figures_words(fig: dict, cross: dict | None = None, lim: dict | None = None, spec: dict | None = None, by: str = "agent",
                  notes: list | None = None) -> str:
    """The agent's measurement in one line, with CodeCop's limit when it was computed: "Agent measured 3 sizes [claimed]:
    <limit words>"."""
    pts = fig.get("sizes") or []
    if lim is None:
        lim = limit_of(fig, spec)
    if by == "codecop":
        text = f"CodeCop ran {len(pts)} size{'s' if len(pts) != 1 else ''} in its sandbox [shown]: " + limit_words(fig, lim, spec)
        if notes:
            text += " (" + "; ".join(str(n) for n in notes[:3]) + ")"
        return text[:700]
    text = f"Agent measured {len(pts)} size{'s' if len(pts) != 1 else ''} [claimed]: " + limit_words(fig, lim, spec)
    if (cross or {}).get("codecop"):
        text += f" · CodeCop ran it again: {cross['codecop']} [sandbox]"
    for f in (cross or {}).get("flags") or []:
        text += f" · Flag: {f}"
    return text[:700]


def limit_call(item_id: str, spec: dict | None = None) -> str:
    """One prove call for a query row's limit, its sizes filled in from the proposal."""
    import json
    sizes = (spec or {}).get("sizes") or list(LADDERS["rows"])
    one = {"size": 0, "rows": {"<table>": 0}, "data": "generated", "runs": 5, "p50_ms": 0, "p95_ms": 0, "rows_returned": 0,
           "result_bytes": 0, "temp_bytes": 0, "plan": "<the plan's main step>"}
    ans = {"grows": "as named", "statement": "prepared | literal", "command": "<what you ran>",
           "sizes": [{**one, "size": s} for s in sizes]}
    return "prove " + json.dumps({"item": item_id, "answer": ans, "found": "nothing | fixed | left",
                                  "because": "<one line: what you found>"}, ensure_ascii=False)


SPEC_TEXT = ("name", "grows", "unit", "why", "budget_why", "table", "counts", "ask", "gap", "sent", "sent_how")
SPEC_FLAGS = ("nothing", "bytes", "read")


def clean_spec(spec) -> dict | None:
    """A row's limit detail as the server keeps it: words and numbers only (no statement text). None when not a dict."""
    if not isinstance(spec, dict):
        return None
    out: dict = {}
    for k in SPEC_TEXT:
        if isinstance(spec.get(k), str) and spec[k].strip():
            out[k] = " ".join(spec[k].split())[:400]
    for k in ("budget_ms", "result_mb", "read_mb", "memory_mb"):
        v = spec.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 1e9:
            out[k] = float(v)
    for k in SPEC_FLAGS:
        if isinstance(spec.get(k), bool):
            out[k] = spec[k]
    sizes = [float(x) for x in (spec.get("sizes") if isinstance(spec.get("sizes"), list) else [])[:6]
             if isinstance(x, (int, float)) and not isinstance(x, bool) and 0 < x < 1e15]
    if sizes:
        out["sizes"] = [int(x) if x == int(x) else x for x in sizes]
    others = [" ".join(str(x).split())[:120] for x in (spec.get("others") if isinstance(spec.get("others"), list) else [])[:6] if isinstance(x, str)]
    if others:
        out["others"] = others
    e = spec.get("expected")
    if isinstance(e, dict) and isinstance(e.get("n"), (int, float)) and not isinstance(e.get("n"), bool) and e["n"] > 0:
        out["expected"] = {"n": float(e["n"]), "words": " ".join(str(e.get("words") or "").split())[:200], "guess": e.get("guess") is True,
                           **({"id": str(e["id"])[:20]} if re.fullmatch(r"L-[0-9a-f]{8}|\d{1,12}", str(e.get("id") or "")) else {}),
                           **({"what": str(e["what"])[:80]} if e.get("what") else {})}
    return out


LIMIT_KEYS = ("budget_ms", "result_mb", "k", "limit", "size_limit", "expected", "x", "read_mb", "memory_mb", "at", "read_at", "memory_at",
              "time_at", "k_memory")


def clean_limit(lim) -> dict | None:
    """CodeCop's computed limit as a record carries it (limit_of's keys, numbers and its words)."""
    if not isinstance(lim, dict):
        return None
    out: dict = {}
    for k in LIMIT_KEYS:
        v = lim.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e18:
            out[k] = float(v)
    for k, allowed in (("how", None), ("by", ("time", "size", "read", "memory")), ("verdict", ("holds", "problem", "close", "unsure", "open")),
                       ("time_key", SIZE_TIMES + ("p50_ms",))):
        v = lim.get(k)
        if isinstance(v, str) and (allowed is None or v in allowed):
            out[k] = v[:60]
    if isinstance(lim.get("unsure"), str):
        out["unsure"] = lim["unsure"][:200]
    if re.fullmatch(r"L-[0-9a-f]{8}|\d{1,12}", str(lim.get("expected_id") or "")):
        out["expected_id"] = str(lim["expected_id"])
    if lim.get("below") is True:
        out["below"] = True
    if isinstance(lim.get("limits"), dict):
        out["limits"] = {w: float(v) for w, v in lim["limits"].items() if w in ("read", "memory", "size", "time")
                         and isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e18}
    if "limit" not in out:
        out["limit"] = None
    return out


def spec_words(spec: dict) -> str:
    """The row's ask in one line: what grows, the sizes with the largest at the expected value, the budget."""
    if not spec:
        return ""
    if spec.get("gap"):
        return sent_words(spec.get("name") or "this query", spec["gap"], spec.get("sent_how") or "")
    if spec.get("nothing"):
        return f"Nothing grows ({spec.get('why')}): no sizes asked."
    grows = spec.get("grows") or ""
    sizes = " / ".join(num_words(s) for s in spec.get("sizes") or [])
    e = spec.get("expected") or {}
    out = (f"Holds up to: grows with {grows}" + (f" ({spec['why']})" if spec.get("why") else "") if grows else
           "Holds up to: CodeCop could not tell what grows" + (f" ({spec['why']})" if spec.get("why") else "") + "; name it in `grows`") + f". Sizes {sizes}"
    out += (f" (the largest is the expected value: {e.get('words')}" + (", a guess" if e.get("guess") else "") + ")") if e else " (a default ladder: no expected value recorded)"
    if spec.get("others"):
        out += f"; keep {', '.join(spec['others'])} at the same rows for all sizes"
    out += f". Budget {ms_words(spec.get('budget_ms') or LIMIT_DEFAULTS['other_ms'])} ({spec.get('budget_why') or 'default'})"
    out += f", result {spec.get('result_mb', LIMIT_DEFAULTS['result_mb']):g} MB. First prove {{item}}: CodeCop runs these sizes itself in its sandbox where it can (Shown). Where it says it cannot, measure them yourself as the app sends the query (prepared, with bound values, when the app prepares it) and answer with the sizes form; CodeCop computes the limit. Answer the sizes of the query as written before you fix it, then again after the fix."
    if spec.get("ask"):
        out += f" No expected value: ask your user {spec['ask']}"
    return out


def limit_line(it: dict) -> str:
    """One line for a row's limit, for the console and the pull-request comment: the agent's sizes with CodeCop's limit
    when answered, else what is asked. "" for a row with no limit detail."""
    spec = it.get("limit") or (it.get("detail") or {}).get("limit") or {}
    f = it.get("figures") or {}
    if f.get("figures"):
        line = limit_words(f["figures"], f.get("limit") or limit_of(f["figures"], spec), spec)
        if f.get("by") == "codecop":
            line = "CodeCop ran it: " + line + (" (" + "; ".join(str(n) for n in (f.get("notes") or [])[:2]) + ")" if f.get("notes") else "")
        return line
    return ""


# ---- rows of one tenant only (the CLI's proofs/tenant.py) -------------------------------------------------------------------
# A new or changed query on a table whose rows belong to a tenant (an organisation, a workspace, an account, a user) gets
# the state TENANT_STATE. CodeCop settles it itself: a run with two tenants' rows, the call path read for an ownership
# check, its own agent's read of that path (a cited line, checked), or a recorded exception. Optional unless `tenant` is a
# Required answer. Which column limits a table's rows is a scope fact: an `expect` note whose value is
# {"scope": {table, column | via | shared, source, basis, confirmed_by?, at?}}.

TENANT_STATE = "rows of one tenant only"
TENANT_NOT_REQUIRED = "asked, not required here: rows of one tenant only ([prove] required, proof.required)"
SCOPE_SOURCES = ("code", "developer", "user")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,126}(\.[A-Za-z_][A-Za-z0-9_$]{0,126}){0,2}$")


def clean_scope(value) -> dict | None:
    """An expect note's scope fact {"scope": {table, column? | via? | shared?, source, basis?, confirmed_by?, at?}}: the
    column that limits the table's rows to one tenant, a way through a parent ("<column> -> <table>.<column>"), or shared
    (rows every tenant reads). None when it is not that shape."""
    s = value.get("scope") if isinstance(value, dict) else None
    if not isinstance(s, dict) or not isinstance(s.get("table"), str) or not _NAME.match(s["table"]):
        return None
    out: dict = {"table": s["table"].split(".")[-1]}
    via = re.fullmatch(r"\s*([A-Za-z_]\w{0,126})\s*->\s*([A-Za-z_]\w{0,126})\.([A-Za-z_]\w{0,126})\s*", str(s.get("via") or ""))
    if s.get("shared") is True:
        out["shared"] = True
    elif isinstance(s.get("column"), str) and _NAME.match(s["column"]) and "." not in s["column"]:
        out["column"] = s["column"]
    elif via:
        out["via"] = f"{via.group(1)} -> {via.group(2)}.{via.group(3)}"
    else:
        return None
    src = s.get("source") if s.get("source") in SCOPE_SOURCES else "developer"
    out["source"] = src
    for k, n in (("basis", 200), ("confirmed_by", 80), ("at", 10), ("guard", 120)):
        if isinstance(s.get(k), str) and s[k].strip():
            out[k] = " ".join(s[k].split())[:n]
    return {"scope": out}


SCOPE_ARG = re.compile(r"^\s*(?:(shared|global|none|not scoped)|([A-Za-z_]\w{0,126})\s*->\s*([A-Za-z_]\w{0,126})\.([A-Za-z_]\w{0,126})|"
                       r"([A-Za-z_]\w{0,126}))\s*$", re.I)
SCOPE_ARG_WORDS = 'scope is the column that limits the rows (`tenant_id`), "<column> -> <parent table>.<column>", or "shared"'


def scope_value(table: str, raw, source: str = "developer") -> dict:
    """A note's `scope` argument for `table` as a scope fact's value: a column, "<column> -> <table>.<column>", or "shared"
    (also "none", "not scoped"). Raises ValueError naming what to fix."""
    m = SCOPE_ARG.match(str(raw or ""))
    if not m:
        raise ValueError(SCOPE_ARG_WORDS)
    f: dict = {"table": str(table or "").strip().split(".")[-1], "source": "user" if source == "user" else "developer"}
    if m.group(1):
        f["shared"] = True
    elif m.group(2):
        f["via"] = f"{m.group(2)} -> {m.group(3)}.{m.group(4)}"
    else:
        f["column"] = m.group(5)
    f["basis"] = "said by the agent's user" if source == "user" else "said by the agent"
    v = clean_scope({"scope": f})
    if v is None:
        raise ValueError("name the table in `item` (letters, digits and _ only)")
    return v


def scope_guess(scope: dict) -> bool:
    """A scope fact nobody confirmed: mined from the code or said by an agent, not a person's."""
    return scope.get("source") != "user" and not scope.get("confirmed_by")


def scope_words(scope: dict) -> str:
    """"`orders`: rows limited by `tenant_id` (guess: 12 of 14 queries compare it)"."""
    t = scope.get("table") or "table"
    if scope.get("shared"):
        what = "rows shared by every tenant"
    elif scope.get("via"):
        col, _, par = str(scope["via"]).partition(" -> ")
        what = f"rows limited through `{col}` to `{par}`"
    else:
        what = f"rows limited by `{scope.get('column')}`"
    who = (f"confirmed by {scope['confirmed_by']}" if scope.get("confirmed_by") else "said by your user" if scope.get("source") == "user"
           else GUESS + (f": {scope['basis']}" if scope.get("basis") else ""))
    return f"`{t}`: {what} ({who})"


TENANT_WORDS = {
    "run": "Returns only the caller's rows (ran with two tenants' data).",
    "path": "Ownership is checked at {at} before this call.",
    "agent": "Ownership is checked at {at} (checked by CodeCop's agent).",
    "leak_own": "Returns another tenant's rows even with the caller's own values: nothing in the statement limits `{table}` to the caller.",
    "leak": ("`{name}` returns another tenant's `{table}` row when given its {column}, and nothing on the way to it checks the row "
             "belongs to the caller ({where}). Add the tenant condition, or check ownership before this call."),
    "no_agent": "Not checked: no agent available to read the call path.",
    "not_run": "Not run on this engine ({engine}).",
    "exception": "Meant to read all tenants: {why} ({who}).",
}


def clean_guard(value) -> dict | None:
    """An expect note's learned ownership check {"guard": {name, area, basis, source, confirmed_by?}}: a function (or a
    decorator) most request handlers of a folder call before they reach scoped queries. None when not that shape."""
    g = value.get("guard") if isinstance(value, dict) else None
    if not isinstance(g, dict) or not isinstance(g.get("name"), str) or not re.fullmatch(r"[A-Za-z_][\w.]{0,126}", g["name"]):
        return None
    out = {"name": g["name"], "area": re.sub(r"[^\w./-]+", "", str(g.get("area") or ""))[:200],
           "source": g.get("source") if g.get("source") in SCOPE_SOURCES else "code"}
    for k, n in (("basis", 200), ("confirmed_by", 80)):
        if isinstance(g.get(k), str) and g[k].strip():
            out[k] = " ".join(g[k].split())[:n]
    return {"guard": out}

# ---- security exceptions (a note of kind `exception`, docs/learnings.md) ---------------------------------------------------
# Something left insecure on purpose, written down where reviewers and the next agent see it: what, where (path, line), why,
# until when, and who accepted it. Recorded by an agent it reads "recorded by the agent, not yet confirmed" until a person
# confirms it on the console's Knowledge page. The secret's value is never stored.

EXCEPTION_TOPICS = ("auth", "verification", "secret", "origin", "tenant", "other")
EXCEPTION_TOPIC_WORDS = {"auth": "sign-in", "verification": "verification", "secret": "credential", "origin": "origin",
                         "tenant": "tenant scope", "other": "other"}
EXCEPTION_MAX = {"what": 200, "why": 300, "until": 120, "path": 300}
EXCEPTION_BY_NOTE = ("on purpose: record it as a security exception instead, and the question closes by itself: note {kind: "
                     "\"exception\", path, line, what, why, until, topic}. Never include the secret itself")
RECORDED_BY_AGENT = "recorded by the agent, not yet confirmed"
# what the value of a credential looks like in a note's words: refused, never stored (the setting's name is fine)
_SECRET_SHAPES = (
    (re.compile(r"-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)"), "a key or certificate"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bxox[abps]-[A-Za-z0-9-]{10,}|"
                r"\bAIza[0-9A-Za-z_-]{30,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "an API key or token"),
    (re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"), "a connection string with a password"),
    (re.compile(r"(?i)\b(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[_ -]?key|private[_ -]?key|credentials?|client[_ -]?secret)"
                r"[\w.-]*\s*(?:=|:|\bis\b|\bof\b|\bto\b)\s*(?:[\"'`][^\"'`\s]{3,}[\"'`]|(?=[^\s,.;)]*\d)[^\s\"'`,;)]{4,})"), "a credential's value"),
    (re.compile(r"(?i)\b(?:pass(?:word|wd|phrase)?|secret|token|key|credentials?)\b[^\"'`\n]{0,24}[\"'`][^\"'`\s]{4,}[\"'`]"), "a credential's value"),
    (re.compile(r"(?<![\w/.-])(?=[A-Za-z0-9+/_=-]{24,}(?![\w/.-]))(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[A-Za-z0-9+/_=-]{24,}"), "a long key-like value"),
)


def secret_in(text) -> str:
    """What in `text` looks like a credential's value ("" when nothing does): a key, a token, a connection string with a
    password, a quoted value next to a secret's name, a long key-like run of characters. A setting's or a variable's name
    (ADMIN_PASSWORD, verify_ssl) is fine."""
    t = str(text or "")
    for rx, why in _SECRET_SHAPES:
        if rx.search(t):
            return why
    return ""


def _one_line(v, most: int) -> str:
    return " ".join(str(v or "").split())[:most]


DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def until_date(until) -> str:
    """The date `until` names (YYYY-MM-DD), or "" when it is free text."""
    m = DATE.match(str(until or "").strip())
    if not m:
        return ""
    y, mo, d = (int(x) for x in m.groups())
    return f"{y:04d}-{mo:02d}-{d:02d}" if 1 <= mo <= 12 and 1 <= d <= 31 else ""


def exception_fields(raw: dict) -> dict:
    """The fields of a new exception from what was sent ({what, path, line, why, until?, topic?}), checked. Raises
    ValueError naming what to fix; a credential's value anywhere is refused, never stored."""
    if not isinstance(raw, dict):
        raise ValueError("an exception is {what, path, line, why, until, topic}")
    for k in ("what", "why", "until"):
        why = secret_in(raw.get(k))
        if why:
            raise ValueError(f"not saved: `{k}` holds what looks like {why}. Never write the secret itself: name the setting or "
                             "variable that holds it (for example ADMIN_PASSWORD), and nothing was stored")
    path, line = str(raw.get("path") or "").strip(), raw.get("line")
    m = re.match(r"^(.*?):(\d+)(?:-\d+)?$", path)
    if m and line in (None, ""):
        path, line = m.group(1), m.group(2)
    path = path.removeprefix("./")
    try:
        line = int(line)
    except (TypeError, ValueError):
        line = 0
    if not path or path.startswith("/") or ".." in path.split("/") or len(path) > EXCEPTION_MAX["path"]:
        raise ValueError("`path`: the file, relative to the repository")
    if line < 1:
        raise ValueError("`line`: the line number in that file where the check is off")
    what, why = _one_line(raw.get("what"), EXCEPTION_MAX["what"]), _one_line(raw.get("why"), EXCEPTION_MAX["why"])
    if not what:
        raise ValueError("`what`: one plain sentence, e.g. \"POST /internal/reindex has no sign-in check\"")
    if not why:
        raise ValueError("`why`: why it is on purpose, e.g. \"reachable only inside the VPN\"")
    topic = str(raw.get("topic") or "other").strip().lower()
    if topic not in EXCEPTION_TOPICS:
        raise ValueError(f"`topic`: one of {', '.join(EXCEPTION_TOPICS)}")
    return {"what": what, "path": path, "line": line, "why": why, "until": _one_line(raw.get("until"), EXCEPTION_MAX["until"]),
            "topic": topic, "accepted_by": ""}


def clean_exception(value) -> dict | None:
    """A stored exception note's value ({"exception": {...}}) as it may be kept, or None when it is not one."""
    ex = value.get("exception") if isinstance(value, dict) else None
    if not isinstance(ex, dict):
        return None
    try:
        out = exception_fields({k: ex.get(k) for k in ("what", "path", "line", "why", "until", "topic")})
    except ValueError:
        return None
    out["accepted_by"] = _one_line(ex.get("accepted_by"), 80)
    for k in ("confirmed_at", "dismissed_at"):
        if until_date(ex.get(k)):
            out[k] = until_date(ex.get(k))
    if ex.get("dismissed_by"):
        out["dismissed_by"] = _one_line(ex.get("dismissed_by"), 80)
    if isinstance(ex.get("line_sha"), str) and re.fullmatch(r"[0-9a-f]{16}", ex["line_sha"]):
        out["line_sha"] = ex["line_sha"]
    return {"exception": out}


def exception_text(ex: dict) -> str:
    """The note's text: what, where, why, until."""
    return (f"{ex['what']} ({ex['path']}:{ex['line']}), on purpose: {ex['why']}." + (f" Until: {ex['until']}." if ex.get("until") else ""))


def exception_title(ex: dict) -> str:
    return f"Security exception: {ex['what']}"[:80]


def exception_state(ex: dict, basis: str = "") -> str:
    """Who stands behind it, in words: "confirmed by asha, 2026-11-02", or "recorded by the agent, not yet confirmed"."""
    if ex.get("accepted_by"):
        return f"confirmed by {ex['accepted_by']}" + (f", {ex['confirmed_at']}" if ex.get("confirmed_at") else "")
    if basis == "user":
        return "recorded by a person"
    return RECORDED_BY_AGENT


def exception_confirmed(ex: dict, basis: str = "") -> bool:
    return bool(ex.get("accepted_by")) or basis == "user"


def past_its_date(ex: dict, today: str) -> bool:
    """Whether `until` is a date that has passed (`today`: YYYY-MM-DD). Free text never passes."""
    d = until_date(ex.get("until"))
    return bool(d) and d < today


def confirm_exception(value: dict, who: str, today: str) -> dict:
    """The value once a person confirmed it: accepted by them, today."""
    ex = dict((clean_exception(value) or {}).get("exception") or {})
    ex.update(accepted_by=_one_line(who, 80), confirmed_at=today)
    return {"exception": ex}


# the readers' questions on a change's own added lines (cli proofs/secreaders.py), per reader; {at}: `path:line`
EXCEPTION_ASKS = {
    "tls": "TLS certificate checks are off for this connection ({at}). On purpose? Record why with note {{kind: \"exception\", "
           "path, line, topic: \"verification\", what, why, until}}, or turn the check on.",
    "token": "Token signature or expiry checks are off here ({at}). On purpose? Record why with note {{kind: \"exception\", "
             "path, line, topic: \"verification\", what, why, until}}, or turn the check on.",
    "auth": "This route is reachable without signing in ({at}). On purpose? Record why with note {{kind: \"exception\", path, "
            "line, topic: \"auth\", what, why, until}}, or add the check.",
}
