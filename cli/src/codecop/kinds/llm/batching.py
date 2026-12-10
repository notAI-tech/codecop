"""Model calls in loops and blocking model clients in async code (the llm kind's rules serial_calls, sync_in_async,
embed_one_by_one). Read from the source; nothing runs and no model is called, so each finding is a flag.

  serial_calls      a model request awaited (or a blocking call made) once per item of a loop, one after another, where no
                    turn reads a value written from an earlier turn's reply: the calls can run a bounded number at a time
                    (`concurrency_limit`, a setting the person sizes to the provider's rate limit)
  sync_in_async     a blocking model client (a sync SDK client, requests, a sync httpx client, boto3, a sync LangChain call,
                    `reqwest::blocking`) called inside an async function, written there or reached through synchronous
                    functions of the repository, with no thread hop (`to_thread` / `run_in_executor`): every other task on
                    the loop waits while it runs
  embed_one_by_one  an embeddings request sends one text, once per item of a loop, to an API that takes a list: one
                    request per chunk of up to the provider's documented maximum (clients.EMBED) instead

The loop comes from the shared trace (`loop_context` on every site: the loops in the sending function and in callers
up to `serial_loop_hops` calls up, with their kind). `loop_reading` reads one loop around one call: where the loop's body
calls toward the request, whether that call is already concurrent, whether a turn depends on an earlier reply (a name
written from the reply, directly or through assignments and appends, that the loop's header, the code before the call or
the call's own arguments read in the next turn, and was not set afresh first), whether the loop stops at a result
(`break` / `return` outside an error path) or is paced on purpose (a sleep between turns). It is the one reader of "model
calls in a loop over independent items": a later rule (batch APIs) uses it as is.

Not flagged: a loop already concurrent (gather / create_task / a pool / Promise.all / errgroup / goroutines /
buffer_unordered / join_all / JoinSet / parallel streams / CompletableFuture), a turn that reads an earlier reply
(conversation turns, agent and refinement loops, chained steps, a running budget), a loop that stops at a result, a paced
loop, retry and poll loops, time windows, set-aside code (tests, examples, evals, scripts named for a check). The blocking
call reader covers Python (the event-loop kind's tie rules, blocking.Repo) and Rust (`async fn`, direct); JavaScript and
Go have no blocking model clients, and Java/Kotlin are counted as not read.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from . import clients as CX, remedies as RM, timeouts as TO

RULES = ("serial_calls", "sync_in_async", "embed_one_by_one")
SETTINGS = {
    "async_rules": True,
    # How many model calls the fix runs at once. Size it to the provider's rate limit: requests per minute x the seconds
    # one call takes / 60 is about what the account sustains; start lower when other code shares the key.
    "concurrency_limit": 4,
    # Callers up from the request in which a loop is looked for (the shared trace lists loops up to its own depth).
    "serial_loop_hops": 6,
    # Inputs per embeddings request in the fix, by provider id (clients.EMBED); a provider not listed takes the default.
    "embedding_max_inputs": [["openai", 2048], ["azure", 2048], ["cohere", 96], ["voyage", 1000], ["vertex", 250]],
    "embedding_default_inputs": 100,
    # Sync functions followed from an async function to a blocking model call (as the event-loop kind's blocking_max_depth).
    "sync_hops": 3,
}
TAGS = {"serial_calls": ("Model calls one at a time", "speed"),
        "sync_in_async": ("Sync model client in async code", "speed"),
        "embed_one_by_one": ("Embeddings one text per request", "speed")}
REASONS = {
    "llm.serial_calls_flag_only": ("not_judged", "model calls one after another over items that do not depend on each other "
                                                 "(read from code, not run)"),
    "llm.sync_in_async_flag_only": ("not_judged", "a blocking model client inside async code: the event loop waits on it "
                                                  "(read from code, not run)"),
    "llm.embed_one_by_one_flag_only": ("not_judged", "one embeddings request per text to an API that takes a list "
                                                     "(read from code, not run)"),
}

BRACE = ("typescript", "javascript", "go", "rust", "java", "kotlin")
ERR_NAMES = {"err", "e", "exc", "error", "ex", "_", "ok", "resp_err"}
# A loop kind the rules read: a loop over items, chunks, a literal count, or a counted loop over a number the code does not write
OK_KIND = {"per-item", "chunk", "fixed"}
SKIP_KIND = {"retry-poll", "time-window"}
EMBED_RX = re.compile(r"(?<![\w$])(?:self\.|this\.)?\w*[eE]mbedder\w*\.(?:create|embed\w*)\s*\(|/embeddings?\b|/api/embed\b|\bembeddings?\.create\b|\bembed_?content\b|\bembedContent\b|batchEmbedContents|"
                      r"\bembed_(?:query|documents)\b|\bembed(?:Query|Documents|Many)\b|\.embed\(|(?<![\w.])embed\(|"
                      r"Embeddings?Request|CreateEmbeddings?|get_(?:text|query)_embedding|\.embeddings\(")
SLEEP = TO.SLEEP
IMAGE_EMBED = re.compile(r"(?i)embed_?image|image_?embed|multimodal\w*embed|\bimage_?(?:url|uri|bytes|b64|base64)\b\s*[:=]|\btype\s*:\s*['\"]image|\binput\s*[:=]\s*\w*[iI]mage\w*\b")
# a call handed to another task, thread or worker (not awaited here): the turns overlap
SPAWN = {
    "python": re.compile(r"create_task\(|ensure_future\(|\.submit\(|start_soon\(|\bThread\(|apply_async\(|run_coroutine_threadsafe\(|"
                         r"\.spawn\(|\.delay\(|\btg\.create_task|nursery\."),
    "typescript": re.compile(r"\blimit\(|\bqueue\.add\(|\.push\(\s*\(?\s*async|setImmediate\("),
    "go": re.compile(r"\bgo\s+func\b|\bgo\s+[\w.]+\(|\.Go\(\s*func|\.Submit\(|\bsem\s*<-"),
    "rust": re.compile(r"tokio::spawn|task::spawn|\.spawn\(|rayon|par_iter"),
    "java": re.compile(r"supplyAsync|runAsync|\.submit\(|\.execute\(|\blaunch\s*[({]|\basync\s*[({]|Thread\.|ofVirtual|newVirtualThread"),
}
# the loop handed to a fan-out (around the loop's own lines)
FANOUT = re.compile(r"(?:\b|_)gather\(|as_completed\(|asyncio\.wait\(|Promise\.(?:all|allSettled|any)\b|join_all|try_join_all|buffer_unordered|"
                    r"buffered\(|FuturesUnordered|JoinSet|for_each_concurrent|invokeAll|CompletableFuture\.allOf|awaitAll\(|"
                    r"parallelStream|\.parallel\(\)|\bpLimit|p-limit|\bpMap\b|executor\.map\(|pool\.(?:map|imap|starmap)\(|"
                    r"\bThreadPoolExecutor\b|\bProcessPoolExecutor\b")
ERRWORDS = re.compile(r"\berr\b|\berror|\bexcept\b|\bcatch\b|is_err|Err\(|\bexc\b|\.ok\b|status|raise\b|throw\b|fail|invalid|"
                      r"\bNone\b|\bnil\b|\bnull\b|\bundefined\b|cancel|abort|signal|stop|budget|deadline|timeout|limit")
COMMENT_SINGLE = re.compile(r"(?i)one (?:input|text|item|string)s? (?:per|at a) (?:request|call|time)|single input|only (?:accepts|takes|supports) "
                            r"(?:one|a single)|(?:does ?n[o']t|not) support batch")
MUTATE = re.compile(r"([A-Za-z_$][\w.$]*)(?:\[[^\]\n]{1,40}\])?\s*\.\s*(?:append|push|extend|add|insert|put|update|addAll|push_str|unshift|concat|set|"
                    r"setdefault|appendleft|add_all|putAll|emplace)\s*\(")


# --- text helpers --------------------------------------------------------------------------------------------------------

def _lang(s: dict) -> str:
    lang = str(s.get("language") or "")
    if lang == "javascript":
        return "typescript"
    if lang == "kotlin":
        return "java"
    if not lang:
        f = str(s.get("file") or "")
        for k, ex in TO.EXTS.items():
            if f.endswith(ex):
                return k
    return lang


def _code(line: str, lang: str) -> str:
    """The line without its comment and with string contents emptied (names in them do not count as reads)."""
    x = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', '""', line)
    if lang == "python":
        return x.split("#", 1)[0]
    return re.sub(r"//.*", "", x)


def _ind(line: str) -> int:
    return len(line) - len(line.lstrip())


def body(lines: list[str], i: int, lang: str) -> tuple[int, int, bool] | None:
    """(last header index, last body index, is a statement loop) of the loop starting at line index i; a comprehension or
    a callback's loop is its whole expression."""
    if i >= len(lines):
        return None
    if lang == "python":
        head = lines[i].lstrip()
        if re.match(r"(?:async\s+)?(?:for|while)\b", head):
            hb = next((k for k in range(i, min(i + 8, len(lines))) if re.search(r":\s*$", _code(lines[k], lang).rstrip())), None)
            if hb is None:
                return None
            ind, end = _ind(lines[i]), hb
            for k in range(hb + 1, len(lines)):
                x = lines[k]
                if not x.strip() or x.lstrip().startswith("#"):
                    continue
                if _ind(x) <= ind:
                    break
                end = k
            return hb, end, True
        span = TO._span(lines, i, 40).split("\n")
        return i, i + len(span) - 1, False
    depth, opened, hb = 0, False, None
    stmt = bool(re.match(r"\s*(?:for|while|loop|do)\b", lines[i]))
    for k in range(i, min(i + 2000, len(lines))):
        x = _code(lines[k], lang)
        if not opened and "{" not in x and x.rstrip().endswith(";") and k > i:
            return k - 1 if k > i else i, k, stmt
        if "{" in x and not opened:
            opened, hb = True, k
        depth += x.count("{") - x.count("}")
        if opened and depth <= 0:
            return hb, k, stmt
    return None


def _ident(p: str) -> str:
    got = re.findall(r"[A-Za-z_$][\w$]*", str(p or ""))
    return got[-1] if got else ""


def _stmt(lines: list[str], ci: int, lang: str, limit: int = 12) -> str:
    """The statement that holds the call at ci: up to its end (a balanced span, then up to `;` in brace languages)."""
    txt = TO._span(lines, ci, limit)
    return txt


# --- the loop reading -----------------------------------------------------------------------------------------------------

def _names_lhs(line: str, lang: str) -> tuple[list[str], str]:
    """(names assigned on the line, the right-hand side) from a plain assignment, a declaration or `with ... as x`."""
    x = line
    if lang == "python":
        m = re.match(r"\s*(?:async\s+)?with\b.*\bas\s+([\w]+)", x)
        if m:
            return [m.group(1)], x
        m = re.match(r"\s*([\w.\[\]\"', ()*]+?)\s*(?::\s*[^=\n]+?)?\s*(?:[+\-*/|&]|//)?=(?!=)(.*)", x)
    elif lang == "typescript":
        m = re.match(r"\s*(?:(?:export\s+)?(?:const|let|var)\s+)?(\{[^}]*\}|\[[^\]]*\]|[\w$.\[\]]+)\s*(?::\s*[^=\n]+?)?\s*(?:[+\-*/|&?]{1,2})?=(?![=>])(.*)", x)
    elif lang == "go":
        m = re.match(r"\s*(?:var\s+)?\*?([\w, .\[\]]+?)\s*(?:[+\-*/|]?=|:=)(?!=)(.*)", x)
    elif lang == "rust":
        m = re.match(r"\s*let\s+(?:mut\s+)?(?:Ok|Some)?\(?([\w, ]+?)\)?\s*(?::\s*[^=\n]+?)?\s*=(?!=)(.*)", x) or \
            re.match(r"\s*([\w.\[\]]+)\s*(?:[+\-*/]?=)(?!=)(.*)", x)
    else:
        m = re.match(r"\s*(?:final\s+|val\s+|var\s+)?(?:[\w<>\[\],.? ]+\s+)?([\w.\[\]]+)\s*(?:[+\-*/]?=)(?!=)(.*)", x)
    if not m:
        return [], ""
    if re.search(r"[\w)\]]\s*\(", m.group(1)):
        return [], ""       # a keyword argument of a call, not an assignment
    lhs = re.sub(r"\[[^\]]*\]", "", m.group(1))
    names = [n for n in re.findall(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", lhs)
             if n not in ("const", "let", "var", "mut", "val", "final", "self", "this", "await") and n not in KEYWORDS]
    return names, m.group(2)


OUT_ARG = re.compile(r"&\s*([A-Za-z_]\w*)\b(?!\s*[.(\[])")
BARE_CALL = re.compile(r"^\s*(?:if\s+)?(?:\w+\s*:?=\s*)?(?:await\s+|try\s+)?([\w$]+(?:\.[\w$]+)*)\s*\(\s*([A-Za-z_$][\w$]*)\s*[,)]")
NOT_FILLED = {"ctx", "context", "c", "self", "this", "logger", "log", "cfg", "config", "settings_path", "path", "db", "conn", "session",
              "client", "api", "w", "r", "req", "res", "t", "s"}


def _filled(x: str, R: set, lang: str) -> list[str]:
    """Names a statement fills from a carried value without an assignment: an out-argument (`json.Unmarshal(raw, &result)`),
    or the first argument of a call that is also handed a carried value (`applyDeltas(next, result.Changes)`)."""
    if not _mentions(x, R) or REPORT_CALL.match(x):
        return []
    out = []
    lhs = [n for n in _names_lhs(x, lang)[0] if n.split(".")[-1] not in ERR_NAMES]
    if lang == "go" and not lhs:
        # `json.Unmarshal(raw, &result)`: a pointer handed to a call that returns nothing else fills it
        out += [n for n in OUT_ARG.findall(x) if n not in R]
    elif lang == "rust":
        out += [n for n in re.findall(r"&\s*mut\s+([A-Za-z_]\w*)\b(?!\s*[.(\[])", x) if n not in R]     # `&x` only lends it
    m = BARE_CALL.match(x)
    if m and m.group(1) not in KEYWORDS and m.group(2) not in R and m.group(2) not in NOT_FILLED and m.group(2) not in KEYWORDS and \
            not REPORT_CALL.match(m.group(1) + "(") and _mentions(x[m.end():], R) and not re.match(r"(?i)(?:fmt|strings|json|math|len|str|int|"
                                                                                                  r"float|print|console|Math|JSON|Object|Array)\b", m.group(1)):
        out.append(m.group(2))
    return [n for n in out if n.split(".")[-1] not in ERR_NAMES]


# a statement that only reports what the turns found so far (a log line, a progress or checkpoint callback)
REPORT_CALL = re.compile(r"^\s*(?:await\s+)?(?:[\w$]+\.)*(?:on_[a-z]\w*|on[A-Z]\w*|(?i:log|logger|print|printf|println|emit|notify|report|persist|save|"
                         r"dump|debug|info|warn|warning|trace|track|checkpoint|progress|update_?progress|set_?status)(?:[A-Z_]\w*)?|"
                         r"\w*_(?:checkpoint|progress|log)|\w*(?:Checkpoint|Progress))\s*\(")
# statement keywords a simple assignment pattern can take for a name (Go `if r := f(); ok {`, `switch x := v.(type)`)
KEYWORDS = {"if", "else", "for", "switch", "case", "select", "range", "return", "go", "defer", "func", "while", "elif", "not", "and",
            "or", "in", "is", "match", "loop", "do", "try", "catch", "throw", "new", "typeof", "yield"}


# a declaration with no value (`List<Double> v;`, `let v;`, `var v T`)
DECL = re.compile(r"\s*(?!(?:return|yield|await|throw|del|print|break|continue|go|defer|raise|else|try|do)\b)(?:(?:final|let|var|val)\s+)?(?:[\w<>\[\],.?]+\s+)?([A-Za-z_$][\w$]*)(?:\s*:\s*[\w<>\[\], .|?]+|\s+[\w.\[\]*]+)?\s*;?\s*$")


def _inside(lines: list[str], a: int, end: int, lang: str) -> set:
    """Line indexes in a..end that start inside an open bracket (a call's arguments, a literal): `k=v` there is no write."""
    out, depth = set(), 0
    opens, closes = ("([{", ")]}") if lang == "python" else ("([", ")]")
    for k in range(a, end + 1):
        if depth > 0:
            out.add(k)
        x = _code(lines[k], lang)
        depth = max(depth + sum(x.count(c) for c in opens) - sum(x.count(c) for c in closes), 0)
    return out


def _mentions(text: str, names: set) -> str:
    """The first of `names` (in sorted order, so the reading does not depend on set order) that the text reads. A name
    followed by `(` is a call of a function, not a read of the variable of the same name (`double score = score(x);`)."""
    for n in sorted(names):
        if re.search(r"(?:(?<=\.\.\.)|(?<![\w$.]))" + re.escape(n) + r"(?![\w$]|\s*\()", text):
            return n
    return ""


def _all_mentions(text: str, names: set) -> list[str]:
    return [n for n in sorted(names) if re.search(r"(?:(?<=\.\.\.)|(?<![\w$.]))" + re.escape(n) + r"(?![\w$]|\s*\()", text)]


def _depth_at(lines: list[str], hb: int, k: int, lang: str) -> int:
    if lang == "python":
        return _ind(lines[k])
    d = 0
    for j in range(hb, k):
        x = _code(lines[j], lang)
        d += x.count("{") - x.count("}")
    return d


FN_LIT = {"python": re.compile(r"^\s*(?:async\s+)?def\s+\w+|\blambda\b"),
          "brace": re.compile(r"=>\s*\{?\s*$|=>\s*\{|\bfunction\s*\*?\s*\w*\s*\(|\bfunc\s*\(|\|[^|]*\|\s*(?:async\s+)?(?:move\s+)?\{|->\s*\{|\basync\s+(?:move\s+)?\{")}


RUN_NOW = re.compile(r"(?i)retry|retries|backoff|timeout|wait_?for|span|trace|measure|timed|track|wrap|guard|withLock|transaction|"
                     r"tx\b|run_?sync|block_?on|spawn_blocking|to_thread|run_in_executor")


# the function falls back to one request per item after a request for all of them failed (said in a comment or a log line)
FALLBACK_SPLIT = re.compile(r"(?i)fall(?:ing|s)?\s*back\s+to\s+(?:\w+\s+){0,2}(?:each\b|individual\w*|per[- ]\w+|one by one|one at a time|"
                            r"single\w*)")
RETRY_PATH = re.compile(r"(?i)\bretry(?:ing)?\b.*\b(?:individual\w*|one by one|one at a time|singly|each|its items|the items)\b|\bfall(?:ing|s)? ?back\b|\bfailed\b.*\bindividual")


def _in_handler(lines: list[str], a: int, lang: str) -> bool:
    """The loop sits in an exception handler: a fallback that runs one at a time after a failure."""
    if lang != "python":
        k = max(a - 40, 0)
        return bool(re.search(r"\bcatch\s*\([^)]*\)\s*\{[^}]*$", "\n".join(_code(x, lang) for x in lines[k:a + 1]).split("}")[-1]))
    ind = _ind(lines[a])
    for k in range(a - 1, max(a - 200, -1), -1):
        x = lines[k]
        if x.strip() and not x.lstrip().startswith("#") and _ind(x) < ind:
            if re.match(r"\s*except\b", x):
                return True
            if re.match(r"\s*(?:async\s+)?def\b|\s*class\b", x):
                return False
            ind = _ind(x)
    return False


def _in_closure(lines: list[str], hb: int, ci: int, lang: str) -> str:
    """The call sits in a function written inside the loop's body and handed to another call (a pool, a scheduler, a
    callback): the loop does not run the call itself, one after another. '' when it does."""
    if lang == "python":
        ind = _ind(lines[ci])
        for k in range(ci - 1, hb, -1):
            x = _code(lines[k], lang)
            if x.strip() and _ind(lines[k]) < ind:
                if FN_LIT["python"].search(x):
                    return "the call is in a function defined in the loop and handed on"
                ind = _ind(lines[k])
        return "lambda" in _code(lines[ci], lang) and "the call is in a lambda handed on" or ""
    for k in range(hb + 1, ci):
        x = _code(lines[k], lang)
        if FN_LIT["brace"].search(x) and _depth_at(lines, hb, ci, lang) > _depth_at(lines, hb, k, lang):
            # still open at the call; invoked right away (an IIFE) is the loop's own call
            if re.search(r"^\s*\(\s*(?:async\s*)?\(", x):
                continue
            pos = FN_LIT["brace"].search(x).start()
            before = "\n".join(_code(y, lang) for y in lines[max(k - 3, hb):k]) + "\n" + x[:pos]
            names = re.findall(r"([\w.$]+)\s*\(", before)
            to = names[-1] if names else "another call"
            if RUN_NOW.search(to):
                continue        # a retry, timeout or tracing wrapper runs the function now and is awaited
            return f"the call is in a function written in the loop and handed to {to}"
    return ""


def _is_async_def(root, files: list[str], name: str) -> bool:
    for f in files:
        txt = "\n".join(RM._lines(root, f))
        if re.search(r"\basync\s+def\s+" + re.escape(name) + r"\b", txt):
            return True
    return False


# --- a loop that is one worker of several (a pool) --------------------------------------------------------------------------
FN_OPEN = re.compile(r"=>\s*\{\s*$|=>\s*\{|\bfunction\b\s*\*?\s*\w*\s*\([^)]*\)?|\bfunc\b|\|[^|]*\|\s*(?:async\s+)?(?:move\s+)?\{|"
                     r"\basync\s+(?:move\s+)?\{|^\s*(?:(?:public|private|protected|static|async|override)\s+)*\w+\s*\([^;]*\)\s*(?::\s*[^{;=]+)?\{\s*$")
NOT_FN = re.compile(r"^\s*(?:\}\s*)?(?:if|for|while|switch|catch|else|try|do|return|loop|match)\b")
# a worker started several times: a count, a range, a pool's size, or one start per item
MANY = re.compile(r"(?i)Array\.from\(|\blength\b|\brange\(|\bconcurren\w*|\bworkers?\b|\bpool\w*|\blimit\b|\bparallel\w*|"
                  r"\bn_?workers\b|\bmax_?\w*|\.map\(|\bfor\b")
START = re.compile(r"Promise\.(?:all|allSettled|race|any)\(|\bgather\(|asyncio\.wait\(|\bcreate_task\(|ensure_future\(|\bThread\(|"
                   r"\.submit\(|\bjoin_all\(|\bgo\s+\w+\(|\btokio::spawn\(|\.spawn\(|\bawaitAll\(|\.push\(")


def _enclosing(lines: list[str], a: int, lang: str) -> tuple[int, int, str] | None:
    """(opener index, last index, name or '') of the innermost function written around line index a (a closure counts)."""
    if lang == "python":
        ind = _ind(lines[a])
        for k in range(a - 1, max(a - 400, -1), -1):
            x = lines[k]
            if not x.strip() or x.lstrip().startswith("#") or _ind(x) >= ind:
                continue
            m = re.match(r"\s*(?:async\s+)?def\s+(\w+)", x)
            if m:
                end = k
                for j in range(k + 1, len(lines)):
                    if lines[j].strip() and not lines[j].lstrip().startswith("#") and _ind(lines[j]) <= _ind(x):
                        break
                    end = j
                return k, end, m.group(1)
            if re.match(r"\s*class\b", x):
                return None
            ind = _ind(x)
        return None
    depth = 0
    for k in range(a - 1, max(a - 400, -1), -1):
        x = _code(lines[k], lang)
        depth += x.count("{") - x.count("}")
        if depth <= 0 or "{" not in x:
            continue
        depth = 0       # line k opens a block around a: is it a function?
        if NOT_FN.match(x) or not FN_OPEN.search(x):
            continue
        d, end = 0, None
        for j in range(k, min(k + 3000, len(lines))):
            y = _code(lines[j], lang)
            d += y.count("{") - y.count("}")
            if d <= 0:
                end = j
                break
        if end is None or end < a:
            continue
        m = re.search(r"\bfunction\s*\*?\s*(\w+)|(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=|\bfunc\s+(?:\([^)]*\)\s*)?(\w+)|\bfn\s+(\w+)|"
                      r"^\s*(?:(?:public|private|protected|static|async|override)\s+)*(\w+)\s*\(", x)
        name = next((g for g in (m.groups() if m else ()) if g), "")
        return k, end, name if name not in KEYWORDS else ""
    return None


def _pool(lines: list[str], a: int, lang: str) -> str:
    """Why the loop at index a is one worker of several running at once ('' when not): the loop sits in a function written
    for it (a closure or a local worker) that the code around starts several times and waits on together, e.g.
    `workers.push((async () => { while (queue.length) { await call(queue.shift()) } })())` then `Promise.all(workers)`,
    `Promise.all(Array.from({ length: N }, worker))`, `gather(*(worker() for _ in range(n)))`, chunks handed to Promise.all."""
    fn = _enclosing(lines, a, lang)
    if not fn:
        return ""
    k, end, name = fn
    outer = _enclosing(lines, k, lang)
    lo, hi = (outer[0], outer[1]) if outer else (0, len(lines) - 1)
    near = "\n".join(_code(x, lang) for x in lines[max(k - 2, lo):k + 1])
    if START.search(near) and MANY.search(near) and not name:
        return "the loop runs inside a closure started once per worker or chunk (" + START.search(near).group(0).strip("( ") + ")"
    push = re.search(r"([\w$.]+)\.push\(\s*\(?\s*(?:async\b|\(\s*\)\s*=>|function\b)", near)
    around = [j for j in range(lo, hi + 1) if not (k <= j <= end)]
    for j in around:
        x = _code(lines[j], lang)
        if name and re.search(r"(?<![\w$.])" + re.escape(name) + r"(?![\w$])", x):
            ctx = "\n".join(_code(y, lang) for y in lines[max(j - 2, lo):min(j + 2, hi) + 1])
            if START.search(ctx) and MANY.search(ctx) and not re.search(r"\b(?:def|function|func|fn)\s+" + re.escape(name) + r"\b", x):
                return f"`{name}` runs as several workers at once (line {j + 1})"
        if push and re.search(r"(?:Promise\.(?:all|allSettled)|gather|awaitAll)\(\s*\.{0,3}\s*" + re.escape(push.group(1)) + r"\b", x):
            return f"the loop runs in workers started in a loop and awaited together (line {j + 1})"
    return ""


def _files(root, exts: tuple) -> list[str]:
    from ...discover import list_files
    key = (str(root), exts)
    if key not in _SRC_CACHE:
        try:
            _SRC_CACHE.clear()
            _SRC_CACHE[key] = [f for f in list_files(Path(root)) if f.endswith(exts)]
        except Exception:       # noqa: BLE001
            _SRC_CACHE[key] = []
    return _SRC_CACHE[key]


HANDED = r"(?:submit|map|imap\w*|starmap|map_async|apply_async|run_in_executor|to_thread|Thread|Process|create_task|ensure_future|spawn|" \
         r"start_soon|pMap|mapWithConcurrency|runWithConcurrency|forEachConcurrent)\s*\("


DETACH = {"typescript": re.compile(r"^\s*void\s+|^\s*(?!return\b|await\b|const\b|let\b|var\b)[\w$.]+\([^\n]*\)\s*\.(?:catch|then)\(|setImmediate\(|queueMicrotask\(|setTimeout\(\s*(?:async\s*)?\("),
          "python": re.compile(r"create_task\(|ensure_future\(|\bThread\(|\.submit\(|\.delay\(|\.apply_async\(|\.add_task\(|start_soon\("),
          "go": re.compile(r"^\s*go\s+"),
          "rust": re.compile(r"spawn\("),
          "java": re.compile(r"runAsync\(|supplyAsync\(|\.submit\(|\.execute\(|\blaunch\s*[({]")}


# an async loop over stored rows or files (a key scan, a cursor, a directory walk): the items are all there already
STORED_ITER = re.compile(r"(?i)\b(?:of|in)\s+[\w$.]*\b(?:scan\w*|cursor|iterRows|rows|readdir\w*|glob\w*|walk\w*|paginate\w*|list\w*Files|"
                         r"find(?:All|Many)?|query\w*)\s*\((?![^\n]*(?:stream|event|message|socket|subscribe))")


def _detached_hop(root, lc: dict, lang: str) -> str:
    """Why the loop does not wait on the request ('' when it does): a function between the loop and the request starts the
    next step without waiting for it (`void embedAsset(id)`, `asyncio.create_task(...)`, `go f()`): the loop's own work is
    something else (a row written), and the model calls it sets off run on their own."""
    path = [_ident(x) for x in (lc.get("path") or [])]
    rx = DETACH.get(lang if lang in DETACH else "java")
    hdr = RM.HEADER.get(lang)
    if len(path) < 3 or hdr is None:
        return ""
    files = _files(root, TO.EXTS.get(lang) or (".py",))
    for j in range(1, len(path) - 1):
        caller, callee = path[j], path[j - 1]
        if not caller or not callee or len(callee) < 4:
            continue
        found, detached = 0, 0
        for g in files:
            gl = RM._lines(root, g)
            for i, x in enumerate(gl):
                if caller not in x:
                    continue
                m = hdr.match(x)
                if not m or caller not in m.groups():
                    continue
                end = RM._func_end(gl, i, lang)
                for k in range(i + 1, min(end + 1, i + 600)):
                    y = _code(gl[k], lang)
                    if re.search(r"(?<![\w$])" + re.escape(callee) + r"\s*\(", y):
                        found += 1
                        detached += bool(rx.search(y))
        if found and found == detached:
            return f"`{caller}` starts `{callee}` without waiting for it (fire and forget)"
    return ""


def _outer_pool(root, f: str, fn: str, lang: str, hops: int = 3) -> str:
    """Why the function holding the loop already runs many at a time ('' when not): every place that calls it hands it to a
    thread or process pool, an executor, a task group or a fan-out (`pool.submit(fn, x)`, `executor.map(fn, items)`,
    `Thread(target=fn)`, `gather(*(fn(x) for x in xs))`, `Promise.all(xs.map(fn))`, `go fn(x)`), or is itself such a function
    (up to `hops` callers up). One plain call from elsewhere (a single big list) keeps the loop's turns serial there."""
    exts = TO.EXTS.get(lang) or (".py",)
    files = [g for g in _files(root, exts) if not TO.TESTISH.search(g)]
    files = [g for g in files if g == f] + [g for g in files if g != f]      # the loop's own file first
    memo: dict = {}

    def pooled(name: str, hop: int) -> str:
        if not name or len(name) < 3 or name in GENERIC_NAMES:
            return ""
        if name in memo:
            return memo[name]
        memo[name] = ""         # a cycle reads as not pooled
        value = re.compile(HANDED + r"[^\n]{0,80}?(?<![\w$.])" + re.escape(name) + r"\b(?!\s*[(<])|\btarget\s*=\s*(?:self\.)?" + re.escape(name) + r"\b")
        call = re.compile(r"(?<![\w$])" + re.escape(name) + r"\s*\(")
        first, direct, n_calls = "", [], 0
        for g in files:
            ls = RM._lines(root, g)
            for k, x in enumerate(ls):
                if name not in x:
                    continue
                cx = _code(x, lang)
                ctx = "\n".join(_code(y, lang) for y in ls[max(k - 3, 0):k + 1])
                many = re.search(r"\bfor\b|\.map\(|\bwhile\b|forEach|Array\.from|\brange\b", ctx)
                vm = value.search(cx)
                if vm and (many or re.match(r"(?:map|imap|starmap|map_async|pMap|mapWith)", vm.group(0))):
                    first = first or f"`{name}` is handed to a pool or fan-out ({g}:{k + 1})"
                    continue
                if not call.search(cx) or re.search(r"\b(?:def|function|fn|func)\s+" + re.escape(name) + r"\b", cx):
                    continue
                n_calls += 1
                if n_calls > 40:
                    break
                if many and (FANOUT.search(ctx) or (SPAWN.get(lang if lang in SPAWN else "java") or FANOUT).search(cx)):
                    if not re.search(r"\bawait\b[^\n]*" + re.escape(name), cx) or FANOUT.search(cx):
                        first = first or f"`{name}` runs as one of many at once ({g}:{k + 1})"
                        continue
                h = TO._func(ls, k, lang)
                direct.append(_ident(h[2]) if h and h[2] else "")
        if not first and not direct:
            return ""
        for caller in direct:
            # a plain call: still many at once only when that caller itself always runs many at once
            if hop + 1 >= hops or not caller or not pooled(caller, hop + 1):
                return ""
            first = first or memo.get(caller, "")
        memo[name] = first
        return first

    return pooled(_ident(fn), 0)


def loop_reading(s: dict, lc: dict, root) -> dict:
    """One loop around one model call, read from its text: {file, line, function, kind, over, call: {file, line, code},
    mode (async | sync), concurrent (why, '' when not), depends (why, '' when independent), stops (why), paced (why),
    read (False when the call toward the request was not found in the loop)}. The reusable reader of "model calls in a loop
    over independent items"."""
    lang = _lang({"file": lc.get("file"), "language": s.get("language")})
    f, line = lc.get("file") or "", int(lc.get("line") or 0)
    out = {"file": f, "line": line, "function": lc.get("function") or "", "kind": lc.get("kind") or "", "over": lc.get("over") or "",
           "hop": int(lc.get("hop") or 0), "form": lc.get("form") or "", "read": False, "concurrent": "", "depends": "", "stops": "",
           "paced": "", "mode": "", "call": {}}
    lines = RM._lines(root, f) if root is not None and f else []
    got = body(lines, line - 1, lang) if lines and line else None
    if not got:
        return out
    hb, end, stmt_loop = got
    a = line - 1
    # the line in the loop that calls toward the request
    if out["hop"] == 0:
        ci = int(s.get("line") or 0) - 1
        if not (a <= ci <= end):
            return out
    else:
        path = lc.get("path") or []
        name = _ident(path[-2]) if len(path) >= 2 else ""
        if not name:
            return out
        ci = next((k for k in range(a, end + 1) if re.search(r"(?<![\w$])" + re.escape(name) + r"\s*[(<!]", _code(lines[k], lang))), None)
        if ci is None:
            ci = next((k for k in range(a, end + 1) if re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", _code(lines[k], lang))), None)
        if ci is None:
            return out
    out["read"] = True
    stmt = _stmt(lines, ci, lang)
    out["call"] = {"file": f, "line": ci + 1, "code": lines[ci].strip()[:160]}
    if ONE_ITEM.match(_code(lines[a], lang)):
        out["stops"] = "the loop goes over one item written in its header"
        return out
    if STDIN_LOOP.search(_code(lines[a], lang)):
        out["stops"] = "the loop reads its input as it arrives (one request at a time from a client)"
        return out
    if lang in ("java", "kotlin"):
        late = _deferred(root, lines, a, ci, lc, lang)
        if late:
            out["stops"] = late
            return out
    first = _code(stmt.split("\n")[0], lang)
    whole = "\n".join(_code(x, lang) for x in stmt.split("\n"))
    awaited = bool(re.search(r"\bawait\b", first)) if lang in ("python", "typescript") else bool(re.search(r"\.await\b", whole)) if lang == "rust" else False
    # already concurrent: the loop handed to a fan-out, a spawn before the call, a callback loop in JS/TS, a call not awaited
    around = "\n".join(_code(x, lang) for x in lines[max(a - 3, 0):a + 1])
    after = "\n".join(_code(x, lang) for x in lines[end + 1:min(end + 4, len(lines))])
    pre = "\n".join(_code(x, lang) for x in lines[hb:ci + 1])
    sp = SPAWN.get(lang if lang in SPAWN else "java")
    gen = re.match(r"\s*for\b.*?\bin\s+([\w.]+)\s*\(", lines[a]) if lang == "python" else None
    if stmt_loop and ((re.match(r"\s*(?:async\s+for|for\s+await)\b", lines[a]) and not STORED_ITER.search(_code(lines[a], lang))) or (a <= ci <= hb and out["hop"] == 0)
                      or (gen and out["kind"] == "per-item" and _ident(gen.group(1)) in _generators(root)
                          and not re.search(r"(?i)chunk|batch|split|group|window|partition|page|slice|pairs|zip", gen.group(1)))):
        out["stops"] = "the loop reads a stream (items arrive one after another)"
        return out
    handed = _in_closure(lines, hb, ci, lang) if stmt_loop else ""
    if handed:
        out["concurrent"] = handed
    elif FANOUT.search(around) or (not stmt_loop and FANOUT.search(after)):
        out["concurrent"] = "the loop is handed to a fan-out (" + (FANOUT.search(around) or FANOUT.search(after)).group(0).strip("(") + ")"
    elif sp.search(pre):
        out["concurrent"] = "each turn hands the call to another task (" + sp.search(pre).group(0).strip("( ") + ")"
    elif lang == "typescript" and (not stmt_loop or not awaited):
        out["concurrent"] = "a callback per item (all start at once)" if not stmt_loop else "the call is not awaited in the loop (the promises run together)"
    elif lang == "python" and not stmt_loop and not awaited:
        m = re.match(r"\s*([\w.]+)\s*=", lines[a])
        fn = TO._func(lines, a, lang)
        rest = "\n".join(lines[a:(fn[1] + 1 if fn else min(a + 60, len(lines)))])
        if m and re.search(r"(?:gather|wait|as_completed|map)\(\s*\*?\s*" + re.escape(m.group(1)) + r"\b", rest) or \
                re.search(r"\bcreate_task\(|ensure_future\(", stmt):
            out["concurrent"] = "the coroutines are gathered"
        elif fn and re.match(r"\s*async\s+def\b", lines[fn[0]]):
            out["concurrent"] = "the coroutines are built in a list, not awaited one by one"
    elif lang == "python" and not awaited and out["hop"] > 0:
        callee = _ident((lc.get("path") or ["", ""])[-2])
        files = sorted({f, str((s.get("via") or {}).get("file") or ""), str(s.get("file") or "")} - {""})
        if callee and _is_async_def(root, files, callee):
            out["concurrent"] = "the coroutines are collected, not awaited one by one"
    elif lang == "rust" and not stmt_loop and FANOUT.search(after + around):
        out["concurrent"] = "the futures are polled together"
    if not out["concurrent"] and stmt_loop:
        out["concurrent"] = _pool(lines, a, lang)
    if not out["concurrent"] and out["hop"] >= 2 and root is not None:
        out["concurrent"] = _detached_hop(root, lc, lang)
    out["mode"] = "async" if awaited or lang == "typescript" else "sync"
    if lang == "rust" and not awaited and not stmt_loop:
        out["concurrent"] = out["concurrent"] or "futures built per item, polled elsewhere"
    if out["concurrent"] and stmt_loop and "collected" in out["concurrent"] and \
            re.search(r"\bawait\b[^\n]*(?:gather|wait|as_completed)\(", "\n".join(_code(x, lang) for x in lines[hb + 1:ci + 1])):
        out["concurrent"], out["mode"] = "", "async"      # each turn awaits its own gather: the turns still run one after another
    fn0 = TO._func(lines, a, lang)
    if fn0 and FALLBACK_SPLIT.search("\n".join(lines[fn0[0]:a + 1])):
        out["stops"] = "a fallback path: one request per item after the request for all of them failed"
        return out
    if out["concurrent"]:
        return out
    from .offline import PROBE
    callee = _ident(re.split(r"\(", _code(lines[ci], lang))[0]) or ""
    if re.match(r"(?i)_*(?:smoke|probe|health|ping|canary|selftest|self_test)", callee) or PROBE.search(callee) or \
            PROBE.search(out["function"] or "") or re.search(r"(?i)(?:^|/)(?:health\w*|probes?|smoke)(?:/|$)", f):
        out["stops"] = "a smoke or health check of models, keys or hosts: one at a time on purpose"
        return out
    if RETRY_PATH.search("\n".join(lines[max(a - 3, 0):a + 1])) or _in_handler(lines, a, lang):
        out["stops"] = "a retry or fallback path (one at a time after a failure)"
        return out
    if not stmt_loop and lang == "python":
        if not TO._func(lines, a, lang):
            out["read"] = False     # a module-level expression (a table built at import), not calls made per item
        return out          # a comprehension: one expression per item, nothing carried
    # a turn that reads an earlier turn's reply
    body_lines = list(range(hb + 1 if lang == "python" else hb, end + 1))
    lhs, _ = _names_lhs(_code(lines[ci], lang), lang)
    R = {n for n in lhs if n.split(".")[-1] not in ERR_NAMES}
    sl = stmt.split("\n")
    opener = next((j for j, y in enumerate(sl) if FN_LIT["brace"].search(_code(y, lang))), None) if lang != "python" else None
    for y in sl[opener + 1:] if opener is not None else []:
        # the reply handed to a callback written in the call (`func(chunk string) { full += chunk }`): what it fills
        yc = _code(y, lang)
        if re.match(r"\s*(?:(?:const|let|var)\s+|\w+\s*:=)", yc):
            continue
        R |= {n for n in _names_lhs(yc, lang)[0] if n.split(".")[-1] not in ERR_NAMES}
    m = MUTATE.search(first)
    if m and m.start() < first.find(_ident(stmt.split("(")[0]) or "(") + 1000:
        if m.group(1) not in ("self", "this"):
            R.add(m.group(1))
    loopvars = set(lc.get("vars") or [])
    inside = _inside(lines, a, end, lang)
    for _ in range(3):
        grew = False
        for k in body_lines:
            if k in inside:
                continue
            x = _code(lines[k], lang)
            names, rhs = _names_lhs(x, lang)
            if names and rhs and not _mentions(rhs, R) and x.count("(") > x.count(")"):
                rhs = "\n".join(_code(y, lang) for y in _stmt(lines, k, lang).split("\n"))     # the value written over several lines
            if names and rhs and _mentions(rhs, R):
                for n in names:
                    if n not in R and n.split(".")[-1] not in ERR_NAMES:
                        R.add(n)
                        grew = True
            for mm in MUTATE.finditer(x):
                tgt = mm.group(1)
                if tgt in ("self", "this") or tgt in R:
                    continue
                if _mentions(x[mm.end():], R):
                    R.add(tgt)
                    grew = True
            for tgt in _filled(x, R, lang):
                R.add(tgt)
                grew = True
        if not grew:
            break
    R -= loopvars
    if R:
        header = "\n".join(_code(x, lang) for x in lines[a:hb + 1])
        if lang == "python":
            header = re.sub(r"^\s*(?:async\s+)?for\s+.*?\s+in\b", "", header)
        hit = _mentions(header, R)
        if hit:
            out["depends"] = f"the loop goes over `{hit}`, which the turns write from the reply"
        else:
            for k in [j for j in body_lines if j <= ci]:
                x = _code(lines[k], lang)
                if k == ci:
                    names, rhs = _names_lhs(x, lang)
                    x = rhs if names else x
                    mm = MUTATE.match(x.strip())
                    x = x.strip()[mm.end():] if mm else x      # the reply stored into a list: a write, not a read
                    x = "\n".join([x] + [_code(y, lang) for y in stmt.split("\n")[1:]])
                else:
                    names, rhs = _names_lhs(x, lang)
                    if names and set(names) <= R and not _mentions(rhs, set(names)):
                        continue        # a plain write of the carried name: read in the check of fresh writes below
                    if not names and REPORT_CALL.match(x) and not MUTATE.search(x):
                        continue        # handed to a log, progress or checkpoint call: reported, not fed to the request
                    mm = MUTATE.match(x.strip()) if not names else None
                    if mm and mm.group(1) in R:
                        x = x.strip()[mm.end():]       # `found.append(item)`: a write into the carried list, not a read of it
                if DECL.match(x):
                    continue        # a declaration with no value: a fresh name each turn
                fresh = True
                for hit in _all_mentions(x, R):
                    fresh = False
                    for j in [jj for jj in body_lines if jj < k and jj not in inside]:
                        dm = DECL.match(_code(lines[j], lang))
                        if dm and dm.group(1) == hit:
                            fresh = True
                            break
                        nm, rh = _names_lhs(_code(lines[j], lang), lang)
                        if (hit in nm or hit.split(".")[0] in nm) and not _mentions(rh, R):
                            fresh = True        # set afresh in this turn before it is read: nothing carried over
                            break
                    if not fresh:
                        break
                if not fresh:
                    out["depends"] = f"the call reads `{hit}`, which an earlier turn wrote from its reply (line {k + 1})"
                    break
    if not out["depends"]:
        out["depends"] = _store_carry(lines, body_lines, lang, f)
    if not out["depends"] and out["hop"] > 0 and root is not None:
        out["depends"] = _shared_state(root, lines, a, ci, stmt, lang, loopvars | {n for k in body_lines if k < ci for n in _names_lhs(_code(lines[k], lang), lang)[0]})
    if out["depends"]:
        return out
    # stops at a result; paced on purpose
    base = _depth_at(lines, hb, body_lines[0] if body_lines else hb, lang) if lang == "python" else 1
    for k in range(ci + 1, end + 1):
        x = _code(lines[k], lang)
        one_line_if = re.match(r"if\b(.*)\)\s*(?:break|return)\b", x.strip())
        if one_line_if and not _mentions(one_line_if.group(1), R | {"result", "results", "res", "answer", "decision", "reply", "response"}):
            continue        # `if (start + n >= total) break;`: the end of the input, not a result of the call
        if re.search(r"(?:^|[;{}]\s*|:\s*|^if\b.*\)\s*)(?:break|return)\b", x.strip()) or re.match(r"\s*(?:break|return)\b", x):
            rp = re.search(r"\b(?:break|return)\b", x)
            if rp and lang != "python" and FN_LIT["brace"].search(x[:rp.start()]):
                continue        # a return inside a function written on the line (a sort comparator), not the loop's
            ctx = "\n".join(_code(y, lang) for y in lines[max(k - 3, ci + 1):k + 1])
            # a status check that throws on failure (`raise_for_status()`, `ensure_success()`) is the success path's, not an error branch
            if ERRWORDS.search(re.sub(r"\.\w*(?:raise_for_status|ensure_?success\w*|error_for_status)\(\)", "", ctx)):
                continue
            if lang == "python" and _ind(lines[k]) <= base and not re.search(r"\bif\b|\belif\b", ctx):
                out["stops"] = f"the loop leaves after the first call (line {k + 1})"
            else:
                out["stops"] = f"the loop stops at a result (line {k + 1})"
            break
    if out["stops"]:
        return out
    for k in body_lines:
        x = _code(lines[k], lang)
        if SLEEP.search(x) and not re.search(r"\bsleep\(\s*0\s*\)", x):
            d = _depth_at(lines, hb, k, lang)
            top = d == base if lang == "python" else d <= 1
            ctx = "\n".join(_code(y, lang) for y in lines[max(k - 3, hb):k])
            if top or not re.search(r"\bexcept\b|\bcatch\b|err\s*!=\s*nil|is_err|retry|attempt", ctx, re.I):
                out["paced"] = f"the loop waits between turns (line {k + 1}): paced on purpose"
                break
    if not out["paced"]:
        near = "\n".join(lines[max(a - 4, 0):a + 1])
        m = ON_PURPOSE.search(near) or ON_PURPOSE_DOC.search("\n".join(lines[max(a - 6, 0):a + 1]))
        if m:
            out["paced"] = f"a comment says the calls run one at a time on purpose (`{m.group(0).strip()[:60]}`)"
        elif root is not None:
            out["paced"] = _one_lane(root, s, lc, lines[hb:end + 1], lang)
    return out


# a loop over a literal list or tuple of one item (`for t in [topic]:`, `for (x of [a])`)
ONE_ITEM = re.compile(r"\s*(?:async\s+)?for\b[^\n]*?\b(?:in|of)\s+[\[(]\s*[^,\[\]()]+?\s*,?\s*[\])]\s*\)?\s*[:{]?\s*$")
# a loop over the process's input stream (a stdio protocol server, a REPL): each item arrives after the last reply
STDIN_LOOP = re.compile(r"\bfor\b[^\n]*\b(?:in|of)\s+(?:sys\.stdin|process\.stdin|stdin\.lines\(\)|io::stdin\(\)|\w*[Rr]eader\.lines\(\))|"
                        r"\bwhile\b[^\n]*(?:readline\(\)|read_line\(|input\(|scanner\.Scan\(\)|\.hasNextLine\(\))")
# a JVM lambda run where it is written (a stream step, a scope function), not one stored as a callback for later
JVM_INLINE = re.compile(r"\b(?:forEach\w*|map\w*|flatMap\w*|filter\w*|peek|reduce|collect|compute\w*|ifPresent\w*|orElseGet|"
                        r"let|run|also|apply|use|with|repeat|synchronized|removeIf|replaceAll|sortedBy|associate\w*|groupBy|"
                        r"onEach|mapNotNull|forEachIndexed|any|all|none|first\w*|sumOf|with\w*|runBlocking|coroutineScope|execute|"
                        r"inTransaction|doInTransaction|call|time|record)\s*[({]")


# a Java lambda's arrow (`(String input) ->`, `x ->`), and a switch or `when` arm (`case A ->`, `default ->`), which is not one
JVM_ARROW = re.compile(r"(?:\([^()]*\)|(?<![\w.])[a-z_]\w*)\s*->")
SWITCH_ARM = re.compile(r"\s*(?:case\b|default\b|is\s+\w|else\s*->|[\w.\"']+(?:\s*,\s*[\w.\"']+)*\s*->)")


def _in_jvm_lambda(ls: list[str], start: int, k: int, name: str) -> bool:
    """The call of `name` on line k sits in a lambda written between `start` and k that is stored or handed on as a
    callback (a tool callback builder, a listener): it runs when that callback is called, not here."""
    if not name:
        return False
    x = re.sub(r'"(?:\\.|[^"\\])*"|//.*', '""', ls[k])
    m = re.search(r"(?<![\w$])" + re.escape(name) + r"\s*\(", x)
    arrows = [a.start() for a in JVM_ARROW.finditer(x)] if not SWITCH_ARM.match(x) else []
    if m and any(a < m.start() for a in arrows):
        return not JVM_INLINE.search(x[:max(a for a in arrows if a < m.start())])
    opened = []         # open braces: whether each opens a stored lambda's body
    for j in range(start, k):
        y = re.sub(r'"(?:\\.|[^"\\])*"|//.*', '""', ls[j])
        for mm in re.finditer(r"[{}]", y):
            if mm.group(0) == "{":
                before = y[:mm.start()]
                lam = bool(re.search(r"(?:\([^()]*\)|\b[a-z_]\w*)\s*->\s*$", before)) and not SWITCH_ARM.match(y)
                opened.append(lam and not JVM_INLINE.search(before) and not any(JVM_INLINE.search(ls[i]) for i in range(max(j - 1, start), j)))
            elif opened:
                opened.pop()
    return any(opened)


def _deferred(root, lines: list[str], a: int, ci: int, lc: dict, lang: str) -> str:
    """Why the model call is not made per turn ('' when it is): the loop's call, or a call on the path between it and the
    request, sits in a lambda stored as a callback (Spring AI `FunctionToolCallback.builder(name, input -> ...)`): the
    loop registers callbacks; the model calls them later, one per tool call."""
    path = lc.get("path") or []
    name = _ident(path[-2]) if len(path) >= 2 else _ident(re.split(r"\(", _code(lines[ci], lang))[0])
    if _in_jvm_lambda(lines, a, ci, name):
        return "the loop registers a callback; the model call runs only when it is called"
    if root is None or len(path) < 3:
        return ""
    exts = (".java", ".kt")
    for i in range(len(path) - 2, 0, -1):
        caller, callee = path[i], _ident(path[i - 1])
        meth = _ident(caller)
        cls = caller.split(".")[0] if "." in caller else ""
        for g in _files(root, exts):
            ls = RM._lines(root, g)
            if cls and not any(re.search(rf"\b(?:class|object|interface)\s+{re.escape(cls)}\b", y) for y in ls[:400]):
                continue
            for d, y in enumerate(ls):
                if re.search(rf"\b{re.escape(meth)}\s*\([^;]*\)\s*(?:throws[^{{]*)?\{{?\s*$", y) and not re.search(r"[=.]\s*" + re.escape(meth) + r"\s*\(", y) \
                        and not re.match(r"\s*(?:return|if|while|for)\b", y):
                    end = RM._func_end(ls, d, "go")
                    ks = [k for k in range(d + 1, min(end, len(ls) - 1) + 1) if re.search(r"(?<![\w$])" + re.escape(callee) + r"\s*\(", ls[k])]
                    if ks and all(_in_jvm_lambda(ls, d + 1, k, callee) for k in ks):
                        return f"a callback registered in {meth}() makes the model call, only when it is called"
                    break
    return ""


# a comment above the loop that says why the calls run one at a time
ON_PURPOSE = re.compile(r"(?i)(?:#|//|/\*|\*).*(?:(?:on purpose|deliberately|intentionally|by design)[^\n]*(?:sequential|serial|one at a time|in order)|"
                        r"(?:sequential|serial|one at a time|in order)[^\n]*(?:on purpose|deliberately|intentionally|by design|to avoid|rate.?limit|"
                        r"single gpu|one gpu|vram|overload|throttl)|single[- ](?:gpu|lane|worker)|one (?:gpu|lane)\b|avoid (?:rate.?limit|overload|throttl))")
# a docstring or comment (no marker needed: the words are specific) saying the calls go one after another for a reason
ON_PURPOSE_DOC = re.compile(r"(?i)(?:one (?:request|call|item|question) after (?:another|the other)|sequentially|one at a time|in order)\b[^\n]*"
                            r"(?:(?:prompt|prefix) cache|cache can reuse|on purpose|deliberately|handles? one at a time)|"
                            r"\b(?:ollama|local (?:model|server|gpu))\b[^\n]*\bone at a time\b")
# a lock or a lane of one held around the call
# (a lock only declared, or taken around a shared variable, says nothing about the call: the call must run inside it)
LANE = re.compile(r"\.runExclusive\(|\bwithLock\(|\b(?:Semaphore|BoundedSemaphore)\(\s*1\s*\)|\bpLimit\(\s*1\s*\)|\bconcurrency\s*:\s*1\b|"
                  r"async\s+with\s+[\w.]*_?lock\b|\bwith\s+[\w.]*_?lock\s*:|\.lock\(\)\.await")
LANE_ONE = re.compile(r"\.runExclusive\(|\bwithLock\(|\b(?:Semaphore|BoundedSemaphore)\(\s*1\s*\)|\bpLimit\(\s*1\s*\)|\bconcurrency\s*:\s*1\b")
ACQUIRE = re.compile(r"\b(acquire\w*|\w*(?:Lane|Slot|Lock|Mutex)\w*)\s*\(")


def _one_lane(root, s: dict, lc: dict, loop_lines: list[str], lang: str) -> str:
    """Why the calls run through a single lane on purpose ('' when not): a lock, a mutex or a pool of one held in the loop
    or in a function between it and the request (a local GPU shared by every helper call), or an acquire whose own
    definition says it lets one call through at a time."""
    names = [_ident(x) for x in (lc.get("path") or [])[:-1] if _ident(x)] or [_ident(s.get("function") or "")]
    texts = ["\n".join(_code(x, lang) for x in loop_lines)]
    exts = TO.EXTS.get(lang) or (".py",)
    hdr = RM.HEADER.get(lang)
    files = _files(root, exts)
    if hdr is not None:
        for name in names[:6]:
            if not name or len(name) < 4:
                continue
            for g in files:
                gl = RM._lines(root, g)
                for i, x in enumerate(gl):
                    if name in x:
                        m = hdr.match(x)
                        if m and name in m.groups():
                            texts.append("\n".join(_code(y, lang) for y in gl[i:RM._func_end(gl, i, lang) + 1][:400]))
    for n, txt in enumerate(texts):
        m = (LANE if n == 0 else LANE_ONE).search(txt)
        if m:
            return f"the calls hold a lock or a lane of one (`{m.group(0).strip()}`): one at a time on purpose"
        for am in ACQUIRE.finditer(txt):
            an = am.group(1)
            if an in ("acquire",) or len(an) < 6:
                continue
            for g in files:
                gl = RM._lines(root, g)
                for i, x in enumerate(gl):
                    if an in x and hdr is not None and (hdr.match(x) and an in hdr.match(x).groups()):
                        above = "\n".join(gl[max(i - 4, 0):i])
                        if re.search(r"(?i)\b(?:one|single)\b[^\n]*\b(?:lane|slot|at a time|gpu|request)|\bserial|\bexclusive", above):
                            return f"`{an}` lets one call through at a time ({g}:{i + 1})"
    return ""


def _params(head: str, lang: str) -> list[str]:
    """Parameter names of a function header's text, in order."""
    m = re.search(r"\((.*)", head, re.S)
    if not m:
        return []
    depth, cur, parts = 0, "", []
    for ch in re.sub(r"=>", "  ", m.group(1)):
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            if depth == 0 and ch == ")":
                break
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    out = []
    for p in parts:
        p = re.sub(r"=.*", "", p).strip()
        if not p:
            continue
        if lang in ("python", "typescript", "rust"):
            name = re.split(r"[:?]", p)[0].strip().lstrip("*&").replace("mut ", "")
        elif lang == "go":
            name = p.split()[0] if p.split() else ""
        else:
            name = p.split()[-1] if p.split() else ""
        name = name.split(".")[-1].strip()
        if re.fullmatch(r"[A-Za-z_$][\w$]*", name):
            out.append(name)
    if lang == "python" and out and out[0] in ("self", "cls"):
        out = out[1:]
    return out


def _shared_state(root, lines: list[str], a: int, ci: int, stmt: str, lang: str, local: set) -> str:
    """Why the turns share state through the called function ('' when not): the loop hands it an object set before the
    loop (not the item), and the function both reads that object and writes into it (`state.Chapters[i].Summary = ...`),
    so the next turn's call reads what this one wrote. An object only written there (results collected) is not shared."""
    call = re.search(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*\(", re.sub(r"^\s*(?:if\s+)?(?:[\w, ]+:?=\s*)?(?:await\s+|try\s+)?(?:[\w$]+\.)*", "",
                                                                     _code(stmt.split("\n")[0], lang)))
    if not call or call.group(1) in KEYWORDS:
        return ""
    name = call.group(1)
    whole = " ".join(_code(x, lang) for x in stmt.split("\n"))
    at = whole.find(name + "(")
    if at < 0:
        return ""
    args = _params(whole[at + len(name):], "python")
    args = [x for x in (re.sub(r"^[&*]", "", y) for y in args)]
    exts = TO.EXTS.get(lang) or (".py",)
    hdr = RM.HEADER.get(lang)
    if hdr is None:
        return ""
    for g in _files(root, exts):
        gl = RM._lines(root, g)
        for i, x in enumerate(gl):
            if name not in x:
                continue
            m = hdr.match(x)
            if not m or name not in m.groups():
                continue
            end = RM._func_end(gl, i, lang)
            head = " ".join(gl[i:min(i + 8, end + 1)])
            params = _params(head, lang)
            hb = next((j for j in range(i, min(i + 30, end + 1)) if (re.search(r":\s*$", _code(gl[j], lang)) if lang == "python"
                                                                     else "{" in _code(gl[j], lang))), i)
            text = "\n".join(_code(y, lang) for y in gl[hb + 1:end + 1])
            for arg, prm in zip(args, params):
                if not re.fullmatch(r"[A-Za-z_$][\w$]*", arg or "") or arg in local or arg in NOT_FILLED or arg in ("None", "nil", "null", "true",
                                                                                                                        "false", "True", "False"):
                    continue
                if not prm or prm in ("ctx", "self", "cls"):
                    continue
                p = re.escape(prm)
                alias = re.findall(r"(?m)^\s*(?:(?:const|let|var)\s+)?([A-Za-z_]\w*)\s*:?=\s*&?" + p + r"(?:\.\w+|\[(?:[^\[\]\n]|\[[^\]\n]*\])*\])+\s*;?\s*$", text)
                wp = "(?:" + "|".join([p] + [re.escape(x) for x in alias]) + ")"
                writes = re.findall(r"(?<![\w$.])" + wp + r"(?:\.\w+|\[(?:[^\[\]\n]|\[[^\]\n]*\])*\])+\s*(?:[+\-]?=(?!=)|=\s*append\()|(?<![\w$.])\*" + p + r"\s*=(?!=)", text)
                reads = [r for r in re.finditer(r"(?<![\w$.])" + p + r"\b", text)
                         if not re.match(r"(?:\.\w+|\[(?:[^\[\]\n]|\[[^\]\n]*\])*\])*\s*(?:[+\-]?=(?!=)|\.\s*(?:append|push|extend|add|insert|"
                                         r"put|update|setdefault|appendleft|addAll|putAll|unshift|set)\s*\()", text[r.end():])]
                if writes and reads:
                    return f"`{name}` writes into `{arg}`, which the next turn's call reads ({g}:{i + 1})"
            return ""
    return ""


# --- a turn that reads what an earlier turn stored: rows created in the loop (or a function it calls) and listed again ----
# Conservative: a write is a create or insert of new rows, a read lists rows (not one row by its id, not a read chained into
# an update), and both name the same table, model or collection.
STORE_WRITE = [re.compile(r"\b([A-Z]\w*)\.objects\.(?:create|get_or_create|update_or_create|bulk_create)\("),      # Django
               re.compile(r"(?i)\binsert\s+(?:or\s+\w+\s+)?into\s+[\"`]?(\w+)"),                                      # SQL
               re.compile(r"\b(?:db|database|mongo\w*)\.(\w+)\.insert(?:_one|_many|One|Many)?\("),                    # MongoDB
               re.compile(r"\bprisma\.(\w+)\.(?:create|createMany|upsert)\(")]                                             # Prisma
STORE_READ = [re.compile(r"\b([A-Z]\w*)\.objects\.(?:all|values|values_list|filter|exclude|order_by)\("),
              re.compile(r"(?i)\bselect\b[^;]*?\bfrom\s+[\"`]?(\w+)"),
              re.compile(r"\b(?:db|database|mongo\w*)\.(\w+)\.(?:find|aggregate|distinct)\("),
              re.compile(r"\bprisma\.(\w+)\.(?:findMany|findFirst)\(")]
ONE_ROW = re.compile(r"\b(?:id|pk|_id|uuid)\s*[=:]|\.update\(|\.delete\(|(?i:\bwhere\s+\w*\.?id\s*=)")


def _store_carry(lines: list[str], body_lines: list[int], lang: str, file: str) -> str:
    """Why a turn depends on earlier turns through a store ('' when not seen): the loop's body, or a function of the same
    file it calls (three levels), creates rows of a table and lists rows of that same table."""
    hd = RM.HEADER.get(lang)
    bare = lambda k: re.sub(r"^\s*(?:#|//).*$", "", lines[k])      # noqa: E731 -- strings kept: SQL lives in them
    texts, seen = [(k, bare(k)) for k in body_lines], set()
    names = {m.group(1) for _, x in texts for m in re.finditer(r"(?:\bself\.|\bthis\.|(?<![\w.$]))([A-Za-z_]\w{2,})\s*\(", x)}
    if hd is not None:
        for _ in range(3):
            more = set()
            for i, x in enumerate(lines):
                m = hd.match(x)
                got = next((g for g in (m.groups()[1 if lang == "python" else 0:] if m else ()) if g), "")
                if not got or got not in names or got in seen:
                    continue
                seen.add(got)
                end = RM._func_end(lines, i, lang)
                for k in range(i, min(end + 1, i + 400)):
                    y = bare(k)
                    texts.append((k, y))
                    more |= {mm.group(1) for mm in re.finditer(r"(?:\bself\.|\bthis\.|(?<![\w.$]))([A-Za-z_]\w{2,})\s*\(", y)}
            names = more - seen
            if not names:
                break
    wrote, read = {}, {}
    for k, x in texts:
        for rx in STORE_WRITE:
            for m in rx.finditer(x):
                wrote.setdefault(m.group(1).lower(), k)
        if ONE_ROW.search(x):
            continue
        for rx in STORE_READ:
            for m in rx.finditer(x):
                read.setdefault(m.group(1).lower(), k)
    both = sorted(set(wrote) & set(read), key=lambda t: read[t])
    if not both:
        return ""
    t = both[0]
    return (f"each turn lists `{t}` (line {read[t] + 1}), where earlier turns add rows (line {wrote[t] + 1}): later items read "
            f"what earlier replies stored")


# --- embeddings: one text per request --------------------------------------------------------------------------------------

def _send_text(s: dict, root) -> tuple[str, str, int]:
    """(the request's own text, its file, its line) of the send behind a site (the wrapper's, for a caller)."""
    v = s.get("via") or {}
    f, ln = (v.get("file"), int(v.get("line") or 0)) if v.get("file") else (s.get("file"), int(s.get("line") or 0))
    lines = RM._lines(root, f) if root is not None and f else []
    if not lines or not ln:
        return str(s.get("code") or ""), str(f or ""), ln
    return TO._span(lines, ln - 1, 25), str(f), ln


def embed_provider(text: str, file_text: str) -> str:
    t = text + "\n" + file_text[:20000]
    if re.search(r"(?i)\bvoyage", t):
        return "voyage"
    if re.search(r"(?i)\bcohere\b|\bco\.embed\(", t):
        return "cohere"
    if re.search(r"AzureOpenAI|azure_endpoint|AzureOpenAIEmbeddings", t):
        return "azure"
    if re.search(r"(?i)vertexai|TextEmbeddingModel|aiplatform", t):
        return "vertex"
    if re.search(r"(?i)/api/embed|ollama", text):
        return "ollama"
    if re.search(r"embed_query|embed_documents|embedQuery|embedDocuments|(?<!Create)(?<!\.)Embeddings\(", text):
        return "langchain"
    if re.search(r"embed_?content|embedContent|batchEmbedContents|genai", text):
        return "gemini"
    if re.search(r"(?i)mistral", text):
        return "mistral"
    if re.search(r"EmbeddingModel|embeddingModel", t):
        return "spring_ai"
    if re.search(r"\bembedMany\b|(?<![\w.])embed\(\s*\{", text):
        return "vercel_ai"
    if re.search(r"embeddings\.create|from\s+openai|['\"]openai['\"]|github\.com/sashabaranov/go-openai|github\.com/openai/openai-go", t):
        return "openai"
    return "openai_compatible"


INPUT_ARG = re.compile(r"\b(input_data|input_texts|input|inputs|texts|contents|content|values|value|prompt|documents|text|inputText|Input)\s*[:=]\s*")
PLURAL = re.compile(r"(?i)(?:s|batch\w*|list|array|chunks?_\w*|_?items|\[\s*\w*\s*:\s*[\w\s+*]*\])$|\bbatch|\[\s*\w*\s*:|\bmap\(|\.slice\(|\.\.\.")


def _arg_value(text: str, start: int) -> str:
    depth, out = 0, []
    for ch in text[start:start + 300]:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif ch in ",\n" and depth == 0:
            break
        out.append(ch)
    return "".join(out).strip()


def single_input(text: str) -> str:
    """Why the embeddings request sends one text ('' when it sends a list or it cannot be told)."""
    if re.search(r"/api/embeddings\b", text):
        return "Ollama's /api/embeddings takes one prompt per request (/api/embed takes a list)"
    m = re.search(r"\b(embed_query|embedQuery|get_text_embedding|get_query_embedding)\s*\(", text)
    if m:
        return f"{m.group(1)} embeds one text per call"
    if re.search(r"(?<![\w.])embed\(\s*\{[^}]*\bvalue\s*:", text, re.S):
        return "embed({ value }) embeds one value per call (embedMany takes a list)"
    m = INPUT_ARG.search(text)
    if not m:
        m2 = re.search(r"\.embed\(\s*([^,()]+?(?:\(\))?)\s*\)", text)       # `embed(text)`, `embed(text.trim())`
        if m2 and not PLURAL.search(m2.group(1).strip()) and not re.search(r"(?i)list|List\.of|Arrays|\[", m2.group(1)):
            return f"embed({m2.group(1).strip()[:40]}) embeds one text per call"
        return ""
    v = _arg_value(text, m.end())
    if not v:
        return ""
    if re.match(r"\[\s*[^\[\],]+\s*\]$", v) and not re.match(r"\[\s*\.\.\.", v) and not re.search(r"\bfor\b|\.\.\.|\*", v):
        return f"{m.group(1)} is a list of one item ({v[:40]})"
    if re.match(r"\[\]\w+\{\s*[^{},.]+\s*\}$", v):
        return f"{m.group(1)} is a list of one item ({v[:40]})"     # Go: `Input: []string{text}`
    if re.match(r"(?:f|r|b)?[\"'`]", v):
        return f"{m.group(1)} is one string"
    name = re.sub(r"\s+", "", v)
    if PLURAL.search(name) or re.search(r"(?i)list|List\.of|Arrays|\bjoin\b", name):
        return ""
    if re.match(r"[A-Za-z_$][\w$.\[\]'\"]*$", name):
        return f"{m.group(1)}={name[:40]}, one text"
    return ""


# --- blocking model clients in async code -----------------------------------------------------------------------------------

# a client call that sends and waits: the SDK methods, LangChain's sync methods, requests / httpx / urllib, boto3
SYNC_SEND = re.compile(r"\.(?:completions|responses|messages|embeddings|images|audio\.\w+|models)\.(?:create|parse|stream|generate_content|"
                       r"embed_content|count_tokens)\s*\(|\.(?:invoke|stream|batch|predict|generate_content|embed_content|embed_query|"
                       r"embed_documents|get_text_embedding|get_query_embedding|retrieve|query|chat|generate|complete|converse|converse_stream|invoke_model|"
                       r"invoke_model_with_response_stream)\s*\(|\b(?:litellm\.)?(?:completion|embedding)\s*\(|"
                       r"\brequests\.(?:post|get|request)\s*\(|\burlopen\s*\(|\bhttpx\.(?:post|get|request)\s*\(|"
                       r"\b(?:client|session|http|_client|_http|sess)\.(?:post|request|send)\s*\(")


def _py_sync_sends(sites: list[dict], root, repo) -> dict:
    """(file, enclosing def line) -> send info, for Python sends that block: not awaited, in a sync def (or in an async def
    without an await, an async client aside)."""
    out = {}
    for s in sites:
        if _lang(s) != "python" or s.get("api") == "prompt":
            continue
        v = s.get("via") or {}
        f, ln = (v.get("file"), int(v.get("line") or 0)) if v.get("file") else (s.get("file"), int(s.get("line") or 0))
        mod = repo.mod(f) if f else None
        if mod is None or not ln:
            continue
        fn = None
        for n in ast.walk(mod.tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= ln <= (n.end_lineno or n.lineno):
                if fn is None or n.lineno > fn.lineno:
                    fn = n
        if fn is None:
            continue
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and n.lineno <= ln <= (n.end_lineno or n.lineno)]
        if not calls or any(isinstance(mod.parents.get(n), ast.Await) for n in calls):
            continue
        if any(isinstance(mod.parents.get(mod.parents.get(n)), (ast.AsyncWith, ast.AsyncFor)) or isinstance(mod.parents.get(n), ast.AsyncFor)
               for n in calls):
            continue        # `async with client.stream(...)`, `async for x in ...`: awaited by the statement
        code = mod.code(ln)
        if not SYNC_SEND.search(code + " " + mod.code(ln + 1)):
            continue        # the site marks a request built here (a body, a log, an endpoint), not a client's blocking call
        if re.search(r"\b(?:to_thread|run_in_executor|run_in_threadpool|run_sync|create_task|gather|ensure_future)\b", code):
            continue
        if isinstance(fn, ast.AsyncFunctionDef) and (re.search(r"\.aio\.|\bAsync\w*\(", code) or re.match(r"\s*(?:return|yield)\b", code)):
            continue
        if re.search(r"\b(?:ainvoke|astream|abatch|acreate|agenerate|acompletion|aembed\w*)\b", code):
            continue
        anames = set(re.findall(r"([\w.]+)\s*(?::\s*[\w.\[\]]+)?\s*=\s*Async\w*\(", mod.src))
        if any(re.search(r"(?<![\w.])" + re.escape(n) + r"\.", code) for n in anames):
            continue        # an async client's call: hands back a coroutine
        out[(f, fn.lineno)] = {"file": f, "line": ln, "function": fn.name, "async": isinstance(fn, ast.AsyncFunctionDef), "code": code.strip()[:160],
                               "site": s}
    return out


def _py_sync_in_async(sites: list[dict], root, st: dict, cover: dict) -> list[dict]:
    from ..loop import blocking as B
    from ...discover import list_files
    try:
        files = [f for f in list_files(Path(root)) if f.endswith(".py")]
    except Exception:       # noqa: BLE001
        return []
    repo = B.Repo(Path(root), files, int(st.get("sync_hops") or 3))
    sends = _py_sync_sends(sites, root, repo)
    cover["sync_sends"] = cover.get("sync_sends", 0) + len(sends)
    if not sends:
        return []
    memo: dict = {}

    def reach(m2, d2, depth):
        key = (m2.rel, d2.lineno, depth)
        if key in memo:
            return memo[key]
        memo[key] = None
        got = sends.get((m2.rel, d2.lineno))
        res = ({**got, "path": []} if got else None)
        if res is None and depth > 1:
            for n, exc in B._own(d2):
                if not isinstance(n, ast.Call) or exc or B._once(m2, n, d2):
                    continue
                for m3, d3, _ in repo.targets(m2, d2, n, False):
                    r = reach(m3, d3, depth - 1)
                    if r:
                        res = {**r, "path": [f"{m3.qual(d3)} ({m3.rel}:{d3.lineno})"] + r["path"]}
                        break
                if res:
                    break
        memo[key] = res
        return res

    from . import set_aside
    by_send: dict = {}
    depth = int(st.get("sync_hops") or 3)
    for rel in repo.files:
        mod = repo.mod(rel)
        if mod is None or "async def" not in mod.src:
            continue
        if set_aside({"file": rel}, root) or TO.TESTISH.search(rel):
            continue
        for fn in (n for n in ast.walk(mod.tree) if isinstance(n, ast.AsyncFunctionDef)):
            cover["async_functions"] = cover.get("async_functions", 0) + 1
            if B.STARTUP_NAMES.search(fn.name or "") or B.TEARDOWN.search(fn.name or ""):
                continue
            seen_lines = set()
            for n, exc in B._own(fn):
                if not isinstance(n, ast.Call) or exc or n.lineno in seen_lines or isinstance(mod.parents.get(n), ast.Await) or B._once(mod, n, fn):
                    continue
                hit = None
                direct = sends.get((rel, fn.lineno))
                if direct and direct["line"] == n.lineno:
                    hit = {**direct, "path": []}
                else:
                    for m2, d2, via in repo.targets(mod, fn, n, True):
                        r = reach(m2, d2, depth)
                        if r:
                            hit = {**r, "path": [f"{m2.qual(d2)} ({m2.rel}:{d2.lineno})"] + r["path"]}
                            break
                if not hit:
                    continue
                seen_lines.add(n.lineno)
                key = (hit["file"], hit["line"])
                row = {"file": rel, "line": n.lineno, "function": fn.name, "code": mod.code(n.lineno).strip()[:160], "path": hit["path"][:6]}
                by_send.setdefault(key, (hit, []))[1].append(row)
    out = []
    for (f, ln), (hit, rows) in by_send.items():
        rows.sort(key=lambda r: (r["file"], r["line"]))
        s = hit["site"]
        idiom = next((w for w in ("run_in_threadpool", "to_thread", "run_in_executor") if any(w in "\n".join(RM._lines(root, r["file"])) for r in rows)), "to_thread")
        out.append({"send": {"file": f, "line": ln, "function": hit["function"], "code": hit["code"]}, "rows": rows, "site": s,
                    "language": "python", "idiom": idiom})
    return out


def _rust_sync_in_async(sites: list[dict], root, cover: dict) -> list[dict]:
    out, seen = [], set()
    for s in sites:
        if _lang(s) != "rust" or s.get("api") == "prompt":
            continue
        v = s.get("via") or {}
        f, ln = (v.get("file"), int(v.get("line") or 0)) if v.get("file") else (s.get("file"), int(s.get("line") or 0))
        lines = RM._lines(root, f) if root is not None and f else []
        if not lines or (f, ln) in seen:
            continue
        seen.add((f, ln))
        txt = "\n".join(lines)
        if not re.search(r"reqwest::blocking|\bureq::", txt):
            continue
        fn = TO._func(lines, ln - 1, "rust")
        if not fn or not re.search(r"\basync\s+fn\b", "\n".join(lines[fn[0]:fn[0] + 3])):
            continue
        region = "\n".join(lines[fn[0]:ln])
        if "spawn_blocking" in region or "block_in_place" in region:
            continue
        if re.search(r"\.await\b", "\n".join(lines[ln - 1:min(ln + 8, fn[1] + 1)]).split(";")[0]):
            continue        # the send is awaited: the async client, whatever else the file uses blocking
        cover["sync_sends"] = cover.get("sync_sends", 0) + 1
        out.append({"send": {"file": f, "line": ln, "function": fn[2], "code": lines[ln - 1].strip()[:160]},
                    "rows": [{"file": f, "line": ln, "function": fn[2], "code": lines[ln - 1].strip()[:160], "path": []}],
                    "site": s, "language": "rust", "idiom": "spawn_blocking"})
    return out


# --- candidates -----------------------------------------------------------------------------------------------------------

GENERATED = re.compile(r"@__PURE__|__webpack_require__|__esModule|^//# sourceMappingURL=|Code generated .* DO NOT EDIT|@generated\b", re.M)


def _generated(root, f: str) -> bool:
    """A bundle or generated copy (esbuild, webpack, codegen): its loops are the source's, counted there."""
    ls = RM._lines(root, f) if root is not None and f else []
    head = "\n".join(ls[:40]) + "\n" + "\n".join(ls[-5:])
    bundled = sum(1 for x in ls if re.match(r"// (?:src|lib|app|node_modules)/\S+\.[cm]?[jt]sx?$", x)) >= 3
    return bool(ls) and (bool(GENERATED.search(head)) or bundled or any("@__PURE__" in x or "__webpack_require__" in x for x in ls)) or \
        (bool(ls) and sum(len(x) for x in ls) / max(len(ls), 1) > 400)


_SRC_CACHE: dict = {}
_GEN_CACHE: dict = {}


def _generators(root) -> set:
    """Names of the repository's Python generator functions (a def whose own body yields): a loop over one reads a stream."""
    key = str(root)
    if key in _GEN_CACHE:
        return _GEN_CACHE[key]
    from ...discover import list_files
    out = set()
    try:
        files = [f for f in list_files(Path(root)) if f.endswith(".py")]
    except Exception:       # noqa: BLE001
        files = []
    for f in files:
        ls = RM._lines(root, f)
        name, ind = None, 0
        for x in ls:
            m = re.match(r"(\s*)(?:async\s+)?def\s+(\w+)", x)
            if m:
                name, ind = m.group(2), len(m.group(1))
                continue
            if name and x.strip() and _ind(x) <= ind and not x.lstrip().startswith(("#", "@", ")")):
                name = None
            if name and re.search(r"\byield\b", x):
                out.add(name)
    _GEN_CACHE.clear()
    _GEN_CACHE[key] = out
    return out


def _calls_of(root, name: str, exts: tuple) -> list[tuple[str, int]]:
    """(file, line index) of every call of `name` in the repository's files with these extensions."""
    from ...discover import list_files
    key = (str(root), exts)
    if key not in _SRC_CACHE:
        try:
            _SRC_CACHE.clear()
            _SRC_CACHE[key] = [f for f in list_files(Path(root)) if f.endswith(exts)]
        except Exception:       # noqa: BLE001
            _SRC_CACHE[key] = []
    rx = re.compile(r"(?<![\w$])" + re.escape(name) + r"\s*\(")
    out = []
    for f in _SRC_CACHE[key]:
        ls = RM._lines(root, f)
        for i, x in enumerate(ls):
            if rx.search(x) and not re.search(r"\b(?:def|function|fn|func)\s+" + re.escape(name) + r"\b", x):
                out.append((f, i))
    return out


def factory_gap(root, s: dict, lc: dict, sf: str, sl: int) -> bool:
    """True when the trace reaches the request only through a factory that returns several functions (the request's
    function is written inside the next function on the path) and the caller after the factory never calls the request's
    function by name: the loop calls a sibling, not this request."""
    path = lc.get("path") or []
    if len(path) < 3 or not sf or not sl:
        return False
    n0, n1, n2 = _ident(path[0]), _ident(path[1]), _ident(path[2])
    lines = RM._lines(root, sf)
    lang = _lang({"file": sf, "language": s.get("language")})
    if not lines or not n0 or not n1:
        return False
    dx = re.compile(r"(?:\bdef|\bfunction\*?|\bfn|\bfunc)\s+" + re.escape(n1) + r"\b|(?:const|let|var)\s+" + re.escape(n1) + r"\s*=")
    outer = next((j for j in range(sl - 2, -1, -1) if dx.search(lines[j])), None)
    if outer is None:
        return False
    if lang == "python":
        ind = _ind(lines[outer])
        end = next((k - 1 for k in range(outer + 1, len(lines)) if lines[k].strip() and _ind(lines[k]) <= ind), len(lines) - 1)
    else:
        end = RM._func_end(lines, outer, lang)
    if not (outer < sl - 1 <= end):
        return False
    exts = TO.EXTS.get(lang) or (".py",)
    for f, i in _calls_of(root, n0, exts):
        ls = RM._lines(root, f)
        fn = TO._func(ls, i, _lang({"file": f}))
        if fn and fn[2] and _ident(fn[2]) == n2:
            return False
    return True


PROBE_WORDS = {"check", "checks", "probe", "probes", "capture", "captures", "smoke", "ping", "try", "debug", "compare", "bench",
               "benchmark", "demo", "sample", "playground", "test", "tests", "live", "measure", "timing", "audit", "evaluate",
               "evaluation", "eval", "evals"}


def probe_script(file: str) -> bool:
    """A developer's script that probes or captures a live API (`scripts/live_checks.py`, `scripts/capture/send.py`): calls
    one at a time are the point there (timing, captured order)."""
    stem = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", re.sub(r"\.[^/.]+$", "", file.rsplit("/", 1)[-1]))
    if stem and stem[0].lower() in {"check", "probe", "smoke", "try", "debug", "bench", "benchmark", "compare", "measure", "timing", "ping"}:
        return True     # named for a check wherever it sits (`check_models.py`)
    if {w.lower() for seg in file.split("/")[:-1] for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", seg)} & {"smoke", "probe", "probes", "canary"}:
        return True     # a smoke or probe suite's folder
    m = re.search(r"(?i)(?:^|/)(?:\w*_?scripts?|tools?|bin|hack|dev|ci)/(.+)$", file)
    if not m:
        return False
    words = {w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", re.sub(r"\.[^/.]+$", "", m.group(1)))}
    return bool(words & PROBE_WORDS)


GENERIC_NAMES = {"from_dict", "to_dict", "from_json", "to_json", "model_validate", "create", "run", "call", "invoke", "generate", "chat", "complete", "completion", "send", "get", "post", "process",
                 "handle", "execute", "ask", "query", "predict", "embed", "request", "fetch", "stream", "main", "__call__", "apply",
                 "parse", "build", "update", "save", "load", "start", "init", "__init__", "new", "do", "submit", "retry"}
LOOP_HEAD = {"python": re.compile(r"\s*for\s+(.+?)\s+in\s+(.+):\s*(?:#.*)?$"),
             "typescript": re.compile(r"\s*for\s*\(\s*(?:const|let|var)\s+(.+?)\s+(?:of|in)\s+(.+)\)\s*\{|\s*for\s*\(\s*(?:let|var)\s+(\w+)\s*=.*;.*<\s*(.+?);"),
             "go": re.compile(r"\s*for\s+(\w+(?:\s*,\s*\w+)?)\s*:?=\s*range\s+(.+?)\s*\{"),
             "java": re.compile(r"\s*for\s*\(\s*(?:final\s+)?[\w<>\[\], ?]+\s+(\w+)\s*:\s*(.+)\)\s*\{|\s*for\s*\(\s*(?:int|long|var)\s+(\w+)\s*=.*;.*<\s*(.+?);")}


def _opener(prefix: str) -> int:
    """Position of the last bracket still open at the end of prefix (-1 when none)."""
    stack = []
    for j, ch in enumerate(prefix):
        if ch in "([{":
            stack.append(j)
        elif ch in ")]}" and stack:
            stack.pop()
    return stack[-1] if stack else -1


def _distinct(name: str) -> bool:
    return len(name) >= 8 and name.lower() not in GENERIC_NAMES and not (name.startswith("_") and len(name) < 10)


def _linked(root, f: str, home: str, name: str) -> bool:
    """A call of `name` in file f can reach the function written in `home`: f is home, or f writes no function of that name
    itself (its own would be the one called)."""
    if not home or f == home:
        return True
    return not re.search(r"(?:\bdef|\bfunction|\bfn|\bfunc(?:\s*\([^)]*\))?)\s+" + re.escape(name) + r"\b|^\s*(?:(?:public|private|protected|static|async|override)\s+)*"
                         + re.escape(name) + r"\s*\([^)]*\)\s*(?::[^{]+)?\{", "\n".join(RM._lines(root, f)), re.M)


def name_loops(root, s: dict, name: str = "", path: list | None = None, depth: int = 2, from_file: str = "") -> list[dict]:
    """Loops that call the site's function by name through an object the trace could not resolve (a backend picked at run
    time, a client held in an attribute): `for posting in postings: backend.analyze(posting)`, and one function further up
    by plain name when that caller has no loop. Distinctive names only (not `create`, `run`, `chat`...)."""
    lang = _lang(s)
    first = not name
    name = name or _ident(s.get("function") or "")
    path = path or [s.get("function") or name]
    if lang not in LOOP_HEAD or not _distinct(name) or depth <= 0:
        return []
    exts = TO.EXTS.get(lang) or (".py",)
    out = []
    rx = re.compile(r"\.\s*" + re.escape(name) + r"\s*\(")
    home = str((s.get("via") or {}).get("file") or s.get("file") or "") if first else (from_file or "")
    from . import set_aside
    calls = [(f, i) for f, i in _calls_of(root, name, exts) if not TO.TESTISH.search(f) and not set_aside({"file": f}, root)]
    for f, i in calls[:200]:
        ls = RM._lines(root, f)
        if not _linked(root, f, home, name):
            continue        # the same name in a module this file does not use
        if first and not rx.search(_code(ls[i], lang)):
            continue        # a plain call is the trace's own (resolved or not a method): only the attribute calls it misses
        recv = re.search(r"([\w$]+)\s*\.\s*" + re.escape(name) + r"\s*\(", _code(ls[i], lang))
        owner = str(path[0]).split(".")[-2] if "." in str(path[0]) else ""
        if recv and recv.group(1)[:1].isupper() and recv.group(1) != owner:
            continue        # a class's own method of the same name (`Item.from_dict`)
        fn = TO._func(ls, i, lang)
        found = False
        comp = re.search(r"\bfor\s+([\w, ()]+?)\s+in\s+(.+?)[\])]", _code(ls[i], lang)) if lang == "python" else None
        if comp and _opener(_code(ls[i], lang)[:comp.start()]) < _code(ls[i], lang).find(name) < comp.start():
            out.append({"hop": 1, "file": f, "line": i + 1, "function": fn[2] if fn else "", "form": "comprehension",
                        "vars": [v for v in re.split(r"[,\s()]+", comp.group(1)) if v], "kind": "per-item",
                        "kind_basis": "a comprehension that calls the request's function by name", "over": comp.group(2)[:80],
                        "path": path + [fn[2] if fn else ""], "named": True})
            continue
        lo = fn[0] if fn else max(i - 200, 0)
        for k in range(i, lo - 1, -1):
            m = LOOP_HEAD[lang].match(_code(ls[k], lang)) if k < i or lang != "python" else None
            if not m:
                continue
            got = body(ls, k, lang)
            if not got or not (got[0] < i <= got[1]):
                continue
            vars_ = [v.strip() for v in re.split(r"[,\s()]+", m.group(1) or m.group(3) or "") if v.strip() and v.strip() not in ("_",)]
            out.append({"hop": 1, "file": f, "line": k + 1, "function": fn[2] if fn else "", "form": "for-each", "vars": vars_,
                        "kind": "per-item", "kind_basis": "a loop that calls the request's function by name", "over": (m.group(2) or m.group(4) or "").strip()[:80],
                        "path": path + [fn[2] if fn else ""], "named": True})
            found = True
            break
        if not found and fn and fn[2] and depth > 1 and not TO.TESTISH.search(f):
            out += [{**x, "hop": x["hop"] + 1} for x in name_loops(root, s, _ident(fn[2]), path + [fn[2]], depth - 1, f)]
    return out


def _prompt_callers(sites: list[dict]) -> dict:
    """{method name: prompt sites that call it} for the callers of a wrapper the discovery lists as prompt sites
    (`result = await self.llm.complete(` in an agent): their own loops are the wrapper's loops."""
    out: dict = {}
    for p in sites:
        if p.get("api") != "prompt" or not (p.get("loop_context") or []):
            continue
        m = re.search(r"\.\s*([A-Za-z_]\w*)\s*(?:<[^>()]*>)?\(\s*$|\.\s*([A-Za-z_]\w*)\s*(?:<[^>()]*>)?\(", str(p.get("code") or ""))
        if m:
            out.setdefault(m.group(1) or m.group(2), []).append(p)
    return out


_DEFS: dict = {}


def _sole_def(root, s: dict, name: str) -> bool:
    """The send's function is the repository's only written body of a method named `name` in its language (protocol and
    abstract stubs aside): a call of `.name(` through any object reaches it."""
    lang = _lang(s)
    key = (str(root), lang, name)
    if key not in _DEFS:
        exts = TO.EXTS.get(lang) or (".py",)
        hdr = RM.HEADER.get(lang)
        n = 0
        if hdr is not None:
            from ...discover import list_files
            try:
                files = [f for f in list_files(Path(root)) if f.endswith(exts) and not TO.TESTISH.search(f)]
            except Exception:       # noqa: BLE001
                files = []
            for f in files:
                ls = RM._lines(root, f)
                for i, x in enumerate(ls):
                    m = hdr.match(x) if name in x else None
                    if not m:
                        continue
                    stub = lang == "python" and (_abstract_py(ls, i) or any(
                        re.search(r":\s*(?:\.\.\.|pass)\s*(?:#.*)?$", y) for y in ls[i:i + 12][:next(
                            (j + 1 for j, y in enumerate(ls[i:i + 12]) if re.search(r":\s*(?:\.\.\.|pass)?\s*(?:#.*)?$", y)), 1)]))
                    if m and name in m.groups() and not stub and \
                            not re.search(r"\)\s*(?::[^;{]+)?;\s*$", x):
                        n += 1
        _DEFS[key] = n == 1
    return _DEFS[key]


def _layer_loops(root, s: dict, by_method: dict) -> list[dict]:
    """Loops around the callers of the send's function that the discovery lists as prompt sites (an agent or orchestrator
    calling the provider wrapper through an attribute the trace does not resolve), one hop further from the send."""
    name = _ident(s.get("function") or "")
    if not name or name not in by_method or root is None or not _sole_def(root, s, name):
        return []
    out = []
    for p in by_method[name]:
        if _lang(p) != _lang(s):
            continue
        for x in p.get("loop_context") or []:
            if not isinstance(x, dict):
                continue
            path = [s.get("function") or name] + list(x.get("path") or [p.get("function") or ""])
            out.append({**x, "hop": int(x.get("hop") or 0) + 1, "path": path, "layer": True})
    return out


RETRY_VAR = re.compile(r"(?i)^(?:attempts?|retry|retries|tries|try|n_?tries|n_?retries|_?attempt_?\w*)$|\bmax_?(?:attempts|retries|tries)\b|\bmaxAttempts\b|\bmaxRetries\b")


STEP_VAR = re.compile(r"(?i)^(?:steps?|turns?|rounds?|iters?|iterations?)$|\bmax_?(?:steps|turns|rounds|iterations|iters)\b|\bmax(?:Steps|Turns|Rounds|Iterations|Iters)\b")


LOOP_START = re.compile(r"^\s*(?:for|while|loop)\b|^\s*(?:async\s+for)\b")


def _nested(root, r: dict, lc: dict) -> bool:
    """The loop's call toward the request sits inside a retry or poll loop written in this loop's body."""
    f, a, ci = r["file"], int(r["line"]) - 1, int((r.get("call") or {}).get("line") or 0) - 1
    lines = RM._lines(root, f) if root is not None and f else []
    lang = _lang({"file": f})
    for k in range(a + 1, ci):
        x = _code(lines[k], lang)
        if LOOP_START.match(x):
            got = body(lines, k, lang)
            if got and got[0] < ci <= got[1]:
                retry = re.match(r"\s*(?:while|loop)\b", x) or RETRY_PATH.search("\n".join(lines[max(k - 3, 0):k + 1])) or \
                    any(RETRY_VAR.match(v) for v in re.findall(r"[A-Za-z_]\w*", x.split(" in ")[0] if " in " in x else x)[1:3])
                if retry:
                    return True     # a retry or poll inside the loop: the request belongs to it
    return False


ONE_LIST_ARG = re.compile(r"\(\s*\[\s*[\w$.\[\]'\"]+\s*\]\s*[,)]")


def _drain(root, lc: dict) -> dict:
    """A `while items:` loop that takes the next item off a local list (`x = items.pop(0)`, `items.shift()`) goes over
    items: read as one."""
    if lc.get("form") != "while" or (lc.get("kind") or "") in OK_KIND:
        return lc
    ls = RM._lines(root, lc.get("file")) if root is not None and lc.get("file") else []
    i = int(lc.get("line") or 0) - 1
    if not ls or i < 0 or i >= len(ls):
        return lc
    m = re.match(r"\s*while\s*\(?\s*([\w.]+)(?:\.length\s*>\s*0|\.length)?\s*\)?\s*[:{]", ls[i])
    if m and re.search(re.escape(m.group(1)) + r"\.(?:pop\(\s*0?\s*\)|shift\(\)|popleft\(\))", "\n".join(ls[i + 1:i + 4])):
        return {**lc, "kind": "per-item", "kind_basis": "drains a list item by item", "over": m.group(1)}
    return lc


def _kind_ok(lc: dict) -> bool | None:
    """True: a loop over items the rules read; None: a loop to look past (retry, poll, time window, a condition); False: stop."""
    k = lc.get("kind") or ""
    if any(RETRY_VAR.match(str(v)) for v in lc.get("vars") or []) or RETRY_VAR.search(str(lc.get("over") or "")):
        return None     # a retry loop by its names (`for attempt in range(max_attempts)`)
    if any(STEP_VAR.match(str(v)) for v in lc.get("vars") or []) or STEP_VAR.search(str(lc.get("over") or "")):
        return None     # an agent's steps or turns (`for step := range maxSteps`): each turn reads the last one's reply
    if k in OK_KIND:
        return True
    if k == "unknown" and "counts to a number" in str(lc.get("kind_basis") or ""):
        return True
    return None


def candidates(sites: list[dict], st: dict, root, groups: list | None = None) -> tuple[list[dict], dict]:
    """(candidates, coverage) for serial_calls, sync_in_async and embed_one_by_one over every request found (set-aside
    requests are checked here with the kind's own set_aside, embeddings included). `groups`, when given, receives every
    loop read ({reading, sends, embed, lc}) for the batch rule (offline.py); loops of an eval run over a dataset are read
    for that rule only (rows marked `eval_only`)."""
    from . import set_aside
    from .offline import eval_run
    cover = {"sends": 0, "in_loops": 0, "loops": 0, "concurrent": 0, "depends": 0, "stops": 0, "paced": 0, "not_read": 0,
             "flagged_loops": 0, "embed_single_only": 0, "async_functions": 0, "sync_sends": 0, "set_aside": 0}
    if not st.get("async_rules", True) or root is None:
        return [], cover
    hops = int(st.get("serial_loop_hops") or 4)
    readings: dict = {}
    loops: dict = {}
    by_method = _prompt_callers(sites)
    for s in sites:
        if s.get("api") == "prompt":
            continue
        cover["sends"] += 1
        eval_only = False
        if set_aside({**s, "output": None}, root) or TO.TESTISH.search(str(s.get("file") or "")):
            if groups is None or not eval_run(str(s.get("file") or "")):
                cover["set_aside"] += 1
                continue
            eval_only = True        # an eval run: read for the batch rule only
        txt, sf, sl = _send_text(s, root)
        embed = bool(EMBED_RX.search(txt))
        lcs = sorted([x for x in s.get("loop_context") or [] if isinstance(x, dict) and int(x.get("hop") or 0) <= hops],
                     key=lambda x: int(x.get("hop") or 0))
        lcs = [_drain(root, x) for x in lcs]
        if not any(_kind_ok(x) for x in lcs) or not _distinct(_ident(s.get("function") or "")):
            lcs += [x for x in _layer_loops(root, s, by_method) if int(x.get("hop") or 0) <= hops
                    and (x.get("file"), x.get("line")) not in {(y.get("file"), y.get("line")) for y in lcs}]
        if not any(_kind_ok(x) for x in lcs):
            lcs += name_loops(root, s)
        if lcs and not eval_only:
            cover["in_loops"] += 1
        passes = [lcs]
        if embed and single_input(txt) and any(_kind_ok(x) for x in lcs):
            # a request that embeds one text: also the loops that call its function by name (a callback per item in a
            # gather the trace did not follow), each read on its own
            seen_lk = {(x.get("file"), x.get("line")) for x in lcs}
            passes += [[x] for x in name_loops(root, s) if (x.get("file"), x.get("line")) not in seen_lk]
        for pass_lcs in passes:
            done: list = []     # the call chains a loop was read on: the loops further up them are not this request's
            for lc in pass_lcs:
                chain = tuple(lc.get("path") or ())
                further = False
                if done and (int(lc.get("hop") or 0) > 2 or any(chain[:len(d)] == d for d in done)):
                    if groups is None or any(chain[:len(d)] == d for d in done):
                        continue        # past the first loop read, only loops near the send on another caller's chain
                    further = True      # another caller's loop further up: read for the batch rule only
                ok = _kind_ok(lc)
                if ok is None:
                    continue
                lf = str(lc.get("file") or "")
                loop_aside = bool(set_aside({"file": lf, "function": lc.get("function")}, root) or TO.TESTISH.search(lf) or probe_script(lf))
                if loop_aside and (groups is None or not eval_run(lf)) or _generated(root, lf):
                    done.append(chain)
                    continue
                if int(lc.get("hop") or 0) >= 2 and factory_gap(root, s, lc, sf, sl):
                    done.append(chain)
                    continue
                path = tuple(lc.get("path") or ())
                rk = (lc.get("file"), lc.get("line"), int(s.get("line") or 0) if not path else path[-2:])
                if rk not in readings:
                    readings[rk] = loop_reading(s, lc, root)
                r = readings[rk]
                if not r["read"]:
                    cover["not_read"] += 1
                    done.append(chain)
                    continue
                if _nested(root, r, lc):
                    cover["not_read"] += 1      # the call sits in an inner loop this reading looked past (a retry, a poll)
                    done.append(chain)
                    continue
                lk = (r["file"], r["line"])
                g = loops.setdefault(lk, {"reading": r, "sends": [], "embed": [], "lc": lc})
                one = single_input(txt) if embed else ""
                if embed and not one and ONE_LIST_ARG.search(str((r.get("call") or {}).get("code") or "")):
                    one = "the loop passes a list of one text per call"
                if embed and EMBED_RX.search(txt) and CX.EMBED_SINGLE_ONLY.search(txt):
                    cover["embed_single_only"] += 1
                    one = ""
                if one and IMAGE_EMBED.search(txt + "\n" + str((r.get("call") or {}).get("code") or "")):
                    cover["embed_single_only"] += 1
                    one = ""        # an image embedding: multimodal endpoints take one image per request
                if one and re.search(r"(?i)embed_?query|retrieval_query|search_query|\bquery\b", txt) and \
                        any(re.search(r"(?i)retriev|search", str(n)) for n in [s.get("function"), *(lc.get("path") or [])][:-1]):
                    one = ""        # a search's query embedding: the loop runs one search per item (serial_calls), not one text per request
                near = "\n".join(RM._lines(root, sf)[max(sl - 5, 0):sl + 3]) if sf else ""
                near += "\n" + "\n".join(RM._lines(root, r["file"])[max(r["line"] - 4, 0):r["line"] + 1])
                deliberate = bool(embed and COMMENT_SINGLE.search(near))
                if deliberate:
                    one = ""        # one text per request on purpose, said in a comment: neither rule
                row = {"site": s, "send": {"file": sf, "line": sl}, "embed": embed, "one": one, "txt": txt, "deliberate": deliberate,
                       "call": r["call"], "eval_only": eval_only or loop_aside or further}
                g["sends"].append(row)
                done.append(chain)
                continue
    out = []
    if groups is not None:
        groups.extend(loops.values())
    for (f, line), g in loops.items():
        r = g["reading"]
        if all(x.get("eval_only") for x in g["sends"]):
            continue        # read for the batch rule only
        g = {**g, "sends": [x for x in g["sends"] if not x.get("eval_only")]}
        cover["loops"] += 1
        if all(x.get("deliberate") for x in g["sends"]):
            cover["stops"] += 1
            continue
        ones = [x for x in g["sends"] if x["embed"] and x["one"]]
        call_line = r["call"].get("line") or 0
        lines = RM._lines(root, f)
        guard = "\n".join(lines[max(call_line - 4, 0):call_line]) if call_line else ""
        in_fallback = bool(re.search(r"^\s*(?:except\b|catch\b|\}\s*catch\b)", guard, re.M))
        workers = bool(r["concurrent"]) and r["kind"] not in ("per-item", "chunk")     # a pool of workers, not a loop over texts
        pipeline = any(not x["embed"] for x in g["sends"])    # each item also goes through a model call: a pipeline per item
        if ones and not pipeline and not r["depends"] and not r["stops"] and not in_fallback and not workers:
            out.append(_cand("embed_one_by_one", g, ones, st, root))
            cover["flagged_loops"] += 1
            continue
        if not any(r[w] for w in ("concurrent", "depends", "stops", "paced")) and r.get("function"):
            r["concurrent"] = _outer_pool(root, f, str(r["function"]), _lang({"file": f}), int(st.get("pool_hops") or 3))
        for w in ("concurrent", "depends", "stops", "paced"):
            if r[w]:
                cover[w] += 1
                break
        else:
            kept = not_serial(root, g)
            if kept:
                r["kept"] = kept[1]     # the batch rule reads the same reading (offline.batch)
                cover[kept[0]] = cover.get(kept[0], 0) + 1
                continue
            members = [x for x in g["sends"]]
            out.append(_cand("serial_calls", g, members, st, root))
            cover["flagged_loops"] += 1
    sync = []
    try:
        if any(_lang(s) == "python" for s in sites):
            sync += _py_sync_in_async(sites, root, st, cover)
        if any(_lang(s) == "rust" for s in sites):
            sync += _rust_sync_in_async(sites, root, cover)
    except Exception:       # noqa: BLE001 -- a blocking-call reading must never lose the loop findings
        pass
    for x in sync:
        first = x["rows"][0]
        s = x["site"]
        out.append({**_base(s), "id": f"{s['id']}-sync_in_async-{abs(hash((x['send']['file'], x['send']['line']))) % 10**8}",
                    "file": first["file"], "line": first["line"], "symbol": first["function"], "function": first["function"],
                    "rule": "sync_in_async", "info": {"send": x["send"], "callers": x["rows"], "idiom": x["idiom"], "language": x["language"]}})
    return out, cover


# a model served on this machine: one GPU answers one call at a time, so calls sent at once only queue there
LOCAL_MODEL = re.compile(r"(?i)\bollama\b|:11434\b|[\"'`/]api/(?:chat|generate)\b|\blm[ _-]?studio\b|\bllama[._-]?cpp\b|\bllama-server\b|"
                         r"\bllama_cpp\b|\bcreate_chat_completion\(|\bmlx_lm\b|\bopenvino\b|\blocal (?:gpu|model)\b")
CLOUD_HOST = re.compile(r"(?i)api\.openai\.com|api\.anthropic\.com|generativelanguage\.googleapis|openrouter\.ai|api\.groq\.com|"
                        r"api\.deepseek\.com|api\.mistral\.ai|api\.together|fireworks\.ai|\bbedrock|azure\.com|aiplatform\.googleapis|"
                        r"\b(?:openai(?![\s_-]?compat)|grok|openrouter|gemini|anthropic|claude|groq|mistral|deepseek|together|fireworks)\b")
COMMENT_LINE = re.compile(r"^\s*(?:#|//|/?\*)|\s(?://|#)\s.*$")
# the loop plays or speaks each result as it comes: the order is the point
PLAYBACK = re.compile(r"(?i)(?<![a-z])(?:play(?:ing|back|er)?|speak(?:ing|er)?|enqueue_?audio|audio_?(?:ctx|context|queue|player|sink)|"
                      r"utterance)(?![a-z])")
# a branch for one item or with parallel turned off, beside the branch that fans out
PARALLEL_GUARD = re.compile(r"(?i)\bif\b.*(?:parallel|concurren|sequential|serial|\b(?:len|size|length|count)\b[^\n]*==\s*1\b|\.length\s*===?\s*1\b)")
FAN_ANY = re.compile(FANOUT.pattern + r"|\bgo\s+func\b|\bgo\s+[\w.]+\(|errgroup|\.Go\(\s*func|\bwg\.Add\(|tokio::spawn|\.spawn\(|"
                     r"supplyAsync|runAsync|\.submit\(|\bcreate_task\(")
# the loop takes its items off a channel or a queue as they arrive: a worker, not a list it could send at once
QUEUE_LOOP = re.compile(r"^\s*(?:for\s+(?:\w+|\([^)]*\))\s+in\s+&?(?:self\.)?\w*(?:rx|receiver|queue|jobs?_?rx)\b(?:\.iter\(\))?\s*\{?\s*$|"
                        r"while\s+let\s+(?:Some|Ok)\(.*\)\s*=\s*.*\.(?:recv|recv_async|next_message|receive)\(|"
                        r"for\s+\w+(?:\s*,\s*\w+)?\s*:?=\s*range\s+(?:\w+\.)?\w*(?:ch|chan|queue|jobs|tasks|work|in)\b\s*\{|"
                        r"(?:while|for)\b.*(?:\.get\(\)|\.take\(\)|\.poll\(|\.recv\(\)|\.receive\(|\.dequeue\(|\.consume\())")
# each turn saves what it did before the next starts (resumable progress)
CHECKPOINT = re.compile(r"(?i)\bmark\w*(?:success|done|processed|complete|finished)\w*\s*\(|\bcheckpoint\w*\s*\(|\bsave_?(?:progress|checkpoint|state)\w*\s*\(|"
                        r"\b(?:update|record|set)_?progress\w*\s*\(|\bcommit_?offset\w*\s*\(")


def not_serial(root, g: dict) -> tuple[str, str] | None:
    """(cover key, why) when a loop whose calls are independent should still run one at a time, else None: every request
    goes to a model served on the machine (a local GPU answers one call at a time), the loop plays its results in order,
    the loop is the one-at-a-time branch beside a branch that already runs the calls at once, or the loop is a worker
    taking items off a channel or a queue, or saves its progress each turn so a stopped run resumes where it left off."""
    r = g["reading"]
    f, line = r["file"], int(r["line"])
    lang = _lang({"file": f})
    lines = RM._lines(root, f)
    got = body(lines, line - 1, lang) if lines and line else None
    if not got:
        return None
    hb, end, _ = got
    loop_code = "\n".join(_code(x, lang) for x in lines[line - 1:end + 1])
    head = _code(lines[line - 1], lang)
    sends = g.get("sends") or []
    if sends and all(_local_send(root, x) for x in sends):
        return "local", "every call goes to a model served on this machine, which answers one call at a time"
    if PLAYBACK.search(loop_code):
        return "ordered", "the loop plays or speaks each result in order"
    above = "\n".join(_code(x, lang) for x in lines[max(line - 4, 0):line - 1])
    fn = _enclosing(lines, line - 1, lang)
    if fn and PARALLEL_GUARD.search(above + "\n" + head):
        rest = "\n".join(_code(x, lang) for j, x in enumerate(lines[fn[0]:fn[1] + 1], fn[0]) if not (line - 1 <= j <= end))
        if FAN_ANY.search(rest):
            return "parallel_path", "the code already runs these calls at once on its other branch; this one is for one item or with parallel turned off"
    call = str((r.get("call") or {}).get("code") or "")
    if SHARED_WRITE.search(call):
        return "shared_write", "each call writes into one shared index or store held by the object"
    handed = _hands_to_pool(lines, call, lang)
    if handed:
        return "handed", f"each turn hands the work to `{handed}`, which runs it apart from the loop"
    if QUEUE_LOOP.search(head):
        return "queue", "the loop is a worker taking items off a channel or a queue as they arrive"
    if CHECKPOINT.search(loop_code) and r.get("kind") == "chunk" and sends and all(x.get("embed") for x in sends):
        # embeddings already sent in batches, each stored and marked done before the next (a resumable ingest); a per-item
        # model call with a checkpoint each turn is still worth running at once (the checkpoint does not order the calls)
        return "checkpoint", "each batch of embeddings is stored and marked done before the next, so a stopped run resumes where it left off"
    return None


JVM_HEADER = re.compile(r"^\s*(?:(?:public|private|protected|static|final|synchronized|override|suspend|internal|open)\s+)*"
                        r"(?:fun\s+(\w+)|(?!(?:if|for|while|switch|catch|return|new|else)\b)[\w<>\[\],.? ]+\s+(\w+))\s*\([^;]*$")
SHARED_WRITE = re.compile(r"\b(?:self|this)\.[\w.]+\.(?:insert|add|upsert|index)\w*\(")


def _hands_to_pool(lines: list[str], call: str, lang: str) -> str:
    """The pool or task starter the function the loop calls (written in the same file) hands its work to, '' when not:
    `for t in claimable: trigger(t)` where trigger does `executor.execute(() -> process(t))`."""
    m = re.search(r"(?:^|[^\w.$])(?:(?:self|this)\.)?([A-Za-z_]\w{2,})\s*\(", call)
    hdr = RM.HEADER.get(lang) or JVM_HEADER if lang in ("java", "kotlin") else RM.HEADER.get(lang)
    sp = SPAWN.get(lang if lang in SPAWN else "java" if lang == "kotlin" else "typescript" if lang == "javascript" else "")
    if not m or hdr is None or sp is None:
        return ""
    name = m.group(1)
    for i, x in enumerate(lines):
        h = hdr.match(x)
        if h and name in h.groups():
            got = sp.search("\n".join(_code(y, lang) for y in lines[i:RM._func_end(lines, i, lang) + 1][:60]))
            return got.group(0).strip("( ") if got else ""
    return ""


def _local_send(root, x: dict) -> bool:
    """The request behind one send goes to a model served on the machine: its function (or its file name) names a local
    runtime (Ollama, LM Studio, llama.cpp) and no hosted provider."""
    s = x.get("site") or {}
    if str(s.get("provider") or "") in ("anthropic", "google", "gemini", "aws-bedrock", "azure", "openai"):
        return False
    f, ln = x["send"]["file"], int(x["send"]["line"] or 0)
    lines = RM._lines(root, f) if f else []
    if not lines or not ln:
        return False
    lang = _lang({"file": f})
    fn = _enclosing(lines, ln - 1, lang)
    lo, hi = (fn[0], fn[1]) if fn else (max(ln - 30, 0), min(ln + 10, len(lines) - 1))
    # the code only (a comment that compares with another provider says nothing about where this one sends)
    text = "\n".join(COMMENT_LINE.sub("", x) if not COMMENT_LINE.match(x) else "" for x in lines[max(lo - 3, 0):hi + 1])
    if CLOUD_HOST.search(text):
        return False
    return bool(LOCAL_MODEL.search(text) or LOCAL_MODEL.search(f.rsplit("/", 1)[-1]))


def _base(s: dict) -> dict:
    base = {k: s.get(k) for k in ("api", "how", "provider", "model", "cap", "cap_key", "stream", "language", "role", "usage", "cache",
                                  "parts", "structured", "thinking", "form")}
    base.update(via=None, origins=None, ask=False, end_line=None, code="")
    return base


def _cand(rule: str, g: dict, members: list[dict], st: dict, root) -> dict:
    r = g["reading"]
    s = members[0]["site"]
    reqs, seen = [], set()
    for x in members:
        k = (x["send"]["file"], x["send"]["line"])
        if k in seen:
            continue
        seen.add(k)
        reqs.append({"file": k[0], "line": k[1], "function": (x["site"].get("via") or {}).get("function") or x["site"].get("function") or "",
                     "provider": x["site"].get("provider") or "", **({"one": x["one"]} if x.get("one") else {})})
    info = {"loop": {k: r[k] for k in ("file", "line", "function", "kind", "over", "hop", "form", "mode")}, "call": r["call"],
            "requests": reqs}
    if rule == "embed_one_by_one":
        prov = embed_provider(members[0]["txt"], "\n".join(RM._lines(root, members[0]["send"]["file"])))
        lim = dict((str(a), int(b)) for a, b in (st.get("embedding_max_inputs") or []))
        info.update(provider_id=prov, one=members[0]["one"], max_inputs=lim.get(prov) or int(st.get("embedding_default_inputs") or 100),
                    max_documented=CX.EMBED.get(prov, (None, ""))[0], provider_words=CX.EMBED.get(prov, (None, ""))[1])
    return {**_base(s), "id": f"{s['id']}-{rule}-{abs(hash((r['file'], r['line']))) % 10**8}", "file": r["file"], "line": r["line"],
            "symbol": r["function"], "function": r["function"], "language": _lang({"file": r["file"], "language": s.get("language")}),
            "rule": rule, "info": info}


def claimed_lines(root, sites: list[dict], st: dict) -> set:
    """(file, line) pairs the llm kind reports with these rules: each loop's line and its call, each request's send line,
    each async caller of a blocking model call. Another kind's finding at one of them is the same issue."""
    try:
        cands, _ = candidates(sites, {**SETTINGS, **(st or {})}, root)
    except Exception:       # noqa: BLE001
        return set()
    out = set()
    for c in cands:
        out |= lines_of(c)
    return out


def lines_of(c: dict) -> set:
    """The (file, line) pairs one finding of these rules stands for: the loop, its call, the requests, the async callers."""
    info = c.get("info") or {}
    rows = [c, info.get("call") or {}, info.get("send") or {}, *(info.get("requests") or []), *(info.get("callers") or [])]
    return {(r.get("file"), int(r.get("line") or 0)) for r in rows if r.get("file")}


def coverage_words(cover: dict) -> str:
    if not cover.get("sends"):
        return ""
    parts = [f"Loops: {cover.get('in_loops', 0)} of {cover['sends']} model-call sites are in a loop; {cover.get('loops', 0)} loops read, "
             f"{cover.get('flagged_loops', 0)} flagged"]
    why = [f"{cover[k]} {w}" for k, w in (("concurrent", "already concurrent"), ("depends", "read an earlier reply"),
                                         ("stops", "stop at a result"), ("paced", "paced on purpose"),
                                         ("local", "call a model on this machine"), ("ordered", "play results in order"),
                                         ("parallel_path", "have a parallel path"), ("queue", "take items off a queue"),
                                         ("checkpoint", "save progress each turn"), ("shared_write", "write into one shared index"),
                                         ("handed", "hand each turn to a pool"),
                                         ("not_read", "call not found in the loop")) if cover.get(k)]
    if why:
        parts.append("not flagged: " + ", ".join(why))
    if cover.get("measured_by_calls"):
        parts.append(f"{cover['measured_by_calls']} left to the calls kind, which measures them")
    parts.append(f"sync clients in async code read for Python and Rust ({cover.get('sync_sends', 0)} blocking sends); Java/Kotlin not read")
    return "; ".join(parts)


# --- the finding -----------------------------------------------------------------------------------------------------------

LIMIT_WORDS = ("Set `concurrency_limit` from your provider's rate limit: about requests per minute x seconds per call / 60, "
               "lower when other code shares the key.")


def finding(kind, c: dict, st: dict, root) -> dict:
    from .. import finding as mk, outcome
    from . import AREA, EVIDENCE
    rule, info = c["rule"], c.get("info") or {}
    site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
    n = int(st.get("concurrency_limit") or 4)
    lp, call = info.get("loop") or {}, info.get("call") or {}
    reqs = info.get("requests") or []
    many = f" ({len(reqs)} requests reached from this loop)" if len(reqs) > 1 else ""
    over = f" `{lp.get('over')}`" if lp.get("over") else ""
    if rule == "serial_calls":
        how = "awaits" if lp.get("mode") == "async" else "calls"
        title = f"Model calls one at a time in a loop over independent items{many}"
        summary = (f"{lp.get('function') or 'The loop'} {how} the model call once per item of{over or ' the loop'} "
                   f"({call.get('file')}:{call.get('line')}), each after the last; no turn reads what an earlier reply wrote, so the "
                   f"calls can overlap. N items take about N x one call; {n} at a time, about N / {n} x.")
        sev = "low" if lp.get("kind") == "fixed" else "medium"
        next_step = f"run the calls with bounded concurrency ({n} at a time, the setting `concurrency_limit`)"
    elif rule == "embed_one_by_one":
        mx = info.get("max_inputs")
        doc = info.get("max_documented")
        title = "Embeddings sent one text per request in a loop: the API takes a list" + many
        summary = (f"{lp.get('function') or 'The loop'} sends one embeddings request per item of{over or ' the loop'} "
                   f"({call.get('file')}:{call.get('line')}; {info.get('one')}). {info.get('provider_words') or 'The endpoint takes a list'}: "
                   f"one request per {mx} texts" + (f" (the documented maximum)" if doc and doc == mx else " (setting `embedding_max_inputs`)")
                   + " sends the same vectors in far fewer requests.")
        sev = "medium"
        next_step = f"collect the texts and send them as one list per request, chunked at {mx}"
    else:
        snd = info.get("send") or {}
        rows = info.get("callers") or []
        first = rows[0] if rows else {}
        through = f" through {' -> '.join(p.split(' (')[0] for p in first.get('path') or [])}" if first.get("path") else ""
        title = f"Sync model call blocks the event loop: `{snd.get('code', '')[:60]}` in async {first.get('function')}"
        summary = (f"async {first.get('function')} ({first.get('file')}:{first.get('line')}) reaches the blocking model call at "
                   f"{snd.get('file')}:{snd.get('line')}{through} with no thread hop; every other task on the event loop waits until the "
                   f"model answers." + (f" {len(rows)} async callers." if len(rows) > 1 else ""))
        sev = "medium"
        next_step = "await the SDK's async client, or move the call to a thread (asyncio.to_thread)"
    o = outcome(kind.name, "not_judged", f"llm.{rule}_flag_only", source="claimed",
                evidence=({"loop": f"{lp.get('file')}:{lp.get('line')}", "call": f"{call.get('file')}:{call.get('line')}", "requests": len(reqs)}
                          if rule != "sync_in_async" else
                          {"send": f"{(info.get('send') or {}).get('file')}:{(info.get('send') or {}).get('line')}",
                           "async_callers": len(info.get("callers") or [])}), next_step=next_step)
    extra = {"llm": {"rule": rule, "api": c.get("api"), "how": c.get("how"), "provider": c.get("provider"), "model": c.get("model"),
                     "language": c.get("language"), **info},
             "rule": rule, "tags": {"area": AREA, "rule": TAGS[rule][0], "impact": TAGS[rule][1], "evidence": EVIDENCE}}
    return mk(kind.name, id=c["id"], title=title[:200], site=site, outcome=o, harm="speed", severity=sev, confidence="medium",
              summary=summary, fix=RM.as_fix(options(c, st)), extra=extra)


# --- fix options -----------------------------------------------------------------------------------------------------------

def _o(id_, title, why, trade, fits, words, before="", after="") -> dict:
    return {"id": id_, "title": title, "why": why, "tradeoffs": trade, "fits_when": fits, "words": words, "before": before,
            "after": after, "recommended": False}


BOUNDED = {
    ("python", "async"): ("for item in items:\n    results.append(await call(item))",
                          "sem = asyncio.Semaphore(LIMIT)  # concurrency_limit: sized to the provider's rate limit\n\n"
                          "async def one(item):\n    async with sem:\n        return await call(item)\n\n"
                          "results = await asyncio.gather(*(one(item) for item in items))  # in item order"),
    ("python", "sync"): ("for item in items:\n    results.append(call(item))",
                         "from concurrent.futures import ThreadPoolExecutor\n\n"
                         "with ThreadPoolExecutor(max_workers=LIMIT) as pool:  # concurrency_limit\n    results = list(pool.map(call, items))  # in item order"),
    ("typescript", "async"): ("for (const item of items) {\n  results.push(await call(item));\n}",
                              "import pLimit from 'p-limit';\nconst limit = pLimit(LIMIT); // concurrency_limit\n"
                              "const results = await Promise.all(items.map((item) => limit(() => call(item)))); // in item order"),
    ("go", "sync"): ("for i, item := range items {\n\tres[i], err = call(ctx, item)\n}",
                     "g, ctx := errgroup.WithContext(ctx)\ng.SetLimit(LIMIT) // concurrency_limit\nfor i, item := range items {\n"
                     "\ti, item := i, item\n\tg.Go(func() (err error) { res[i], err = call(ctx, item); return })\n}\nif err := g.Wait(); err != nil { return err }"),
    ("rust", "async"): ("for item in items {\n    out.push(call(item).await?);\n}",
                        "use futures::{stream, StreamExt, TryStreamExt};\nlet out: Vec<_> = stream::iter(items)\n    .map(|item| call(item))\n"
                        "    .buffered(LIMIT) // concurrency_limit; in item order (buffer_unordered when order does not matter)\n"
                        "    .try_collect().await?;"),
    ("java", "sync"): ("for (var item : items) results.add(call(item));",
                       "try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {\n  var sem = new Semaphore(LIMIT); // concurrency_limit\n"
                       "  var futures = items.stream().map(item -> pool.submit(() -> { sem.acquire(); try { return call(item); } finally { sem.release(); } })).toList();\n"
                       "  for (var f : futures) results.add(f.get()); // in item order\n}"),
}
ASYNC_CLIENT = [(r"\.invoke\(", "await llm.ainvoke(...)"), (r"embed_query\(", "await embeddings.aembed_query(...)"),
                (r"embed_documents\(", "await embeddings.aembed_documents(...)"), (r"\.models\.", "await client.aio.models.<same method>(...)"),
                (r"\brequests\.|httpx\.(?:post|get)", "async with httpx.AsyncClient() as http: r = await http.post(...)"),
                (r"invoke_model|converse", "aioboto3 / aiobotocore's async client, or a thread hop (boto3 has no async API)"),
                (r"\bcompletion\(", "await litellm.acompletion(...)"),
                (r"messages\.(?:create|stream)", "client = AsyncAnthropic(); await client.messages.create(...)"),
                (r"\.create\(|\.parse\(", "client = AsyncOpenAI(); await client.<same method>(...)")]


def options(c: dict, st: dict) -> list[dict]:
    rule, info = c["rule"], c.get("info") or {}
    lang = _lang(c)
    n = int(st.get("concurrency_limit") or 4)
    if rule == "serial_calls":
        mode = (info.get("loop") or {}).get("mode") or "async"
        key = (lang, mode) if (lang, mode) in BOUNDED else (lang, "async") if (lang, "async") in BOUNDED else (lang, "sync")
        b, a = BOUNDED.get(key, ("", ""))
        a = a.replace("LIMIT", str(n))
        out = [_o("bounded_concurrency", f"Run the calls {n} at a time",
                  "The items do not read each other's replies, so the loop's wall time drops to about items / limit calls.",
                  "Calls per minute rise to the limit: a rate limit (429) or a shared key's quota is hit sooner; errors arrive "
                  "together, so decide whether one failure stops the rest. " + LIMIT_WORDS,
                  "Always, with the limit sized to the provider's rate limit.", f"Bounded concurrency at `concurrency_limit` ({n}), results kept in item order.", b, a),
               _o("pack_items", "Send several items in one request",
                  "One request with a list of items and a structured reply per item cuts the number of calls and repeats the "
                  "fixed prompt once.", "A longer reply (check the output limit), one bad reply affects every item in it, and "
                  "the model may mix items up.", "Short items with short answers (labels, scores, titles).",
                  "Put a numbered list of items in one prompt and ask for one result per item, keyed by its number."),
               _o("provider_batch", "Use the provider's batch API when nobody waits",
                  "Batch APIs run the same requests asynchronously at a lower price.", "Results come back within hours, not "
                  "seconds; the run splits into submit, poll and continue.", "An offline job, script or backfill whose results "
                  "are read later.", "Submit the requests as one batch and read the results when it completes.")]
        if "batch" in info:     # read by offline.batch: the provider's own batch option, or none where it does not apply
            from .offline import batch_option
            bo = batch_option(c, st)
            out = out[:2] + ([bo] if bo else [])
        out[0]["recommended"] = True
        return out
    if rule == "embed_one_by_one":
        mx = info.get("max_inputs")
        one = str(info.get("one") or "")
        if lang == "python":
            b, a = ("for t in texts:\n    vecs.append(client.embeddings.create(model=M, input=t).data[0].embedding)",
                    f"for i in range(0, len(texts), {mx}):  # embedding_max_inputs\n    r = client.embeddings.create(model=M, input=texts[i:i + {mx}])\n"
                    "    vecs += [d.embedding for d in sorted(r.data, key=lambda d: d.index)]")
            if "embed_query" in one:
                b, a = "vecs = [emb.embed_query(t) for t in texts]", "vecs = emb.embed_documents(texts)  # one call per chunk_size texts"
            if "Ollama" in one:
                b, a = 'requests.post(f"{host}/api/embeddings", json={"model": M, "prompt": t})', 'requests.post(f"{host}/api/embed", json={"model": M, "input": texts})'
        elif lang == "typescript":
            b, a = ("for (const t of texts) vecs.push(await embed(t));",
                    f"for (let i = 0; i < texts.length; i += {mx}) {{ // embedding_max_inputs\n"
                    f"  const r = await client.embeddings.create({{ model: M, input: texts.slice(i, i + {mx}) }});\n  vecs.push(...r.data.map((d) => d.embedding));\n}}")
            if info.get("provider_id") == "gemini":
                a = f"const r = await ai.models.embedContent({{ model: M, contents: texts.slice(i, i + {mx}) }}); // r.embeddings, in order"
            if info.get("provider_id") == "vercel_ai":
                b, a = "for (const v of values) vecs.push((await embed({ model, value: v })).embedding);", "const { embeddings } = await embedMany({ model, values });"
        elif lang == "java":
            b, a = "for (var chunk : chunks) vecs.add(embeddingModel.embed(chunk));", "List<float[]> vecs = embeddingModel.embed(chunks); // one call for the list"
        elif lang == "rust":
            b, a = ('client.post(format!("{base}/api/embeddings")).json(&json!({"model": m, "prompt": text}))',
                    'client.post(format!("{base}/api/embed")).json(&json!({"model": m, "input": texts}))')
        else:
            b, a = "", ""
        doc = info.get("max_documented")
        out = [_o("send_list", f"Send a list per request, {mx} texts at a time",
                  "The endpoint takes a list: the same vectors come back in input order, in far fewer requests and round trips.",
                  "A failed request loses its whole chunk (retry the chunk); the per-request token cap of the provider still applies; "
                  "per-item timing or logging changes meaning.",
                  (f"{info.get('provider_words')}." if info.get("provider_words") else "") + ("" if doc else " The per-request count is a setting (`embedding_max_inputs`): check your provider's limit."),
                  f"Collect the texts, then send one embeddings request per {mx} texts and map the vectors back by index.", b, a),
               _o("framework_batch", "Use the library's batch method",
                  "embed_documents, embedMany, create_batch or embed(List) chunk the list themselves.", "Less control over chunk size and retries.",
                  "The code already goes through a framework.", "Call the list form of the same embedder."),
               _o("bounded_concurrency", f"Keep one text per request, {int(st.get('concurrency_limit') or 4)} at a time",
                  "When a request must carry one text (a provider or model that takes one input), overlapping them cuts the wait.",
                  "As many requests as before; the rate limit is hit sooner.", "The model takes one input per request.",
                  "Bounded concurrency at `concurrency_limit`.")]
        if "batch" in info:
            from .offline import batch_option
            bo = batch_option(c, st)
            out += [bo] if bo and bo["id"] == "provider_batch" else []
        out[0]["recommended"] = True
        return out
    snd = info.get("send") or {}
    code = str(snd.get("code") or "")
    if info.get("language") == "rust":
        out = [_o("async_client", "Use reqwest's async client", "An awaited request leaves the runtime's worker free while it waits.",
                  "The call chain must be async.", "The function is already async.", "Replace reqwest::blocking with reqwest::Client and .await the send.",
                  "reqwest::blocking::Client::new().post(url).send()", "reqwest::Client::new().post(url).send().await"),
               _o("spawn_blocking", "Move the call to tokio's blocking pool", "The worker thread stays free.", "A thread per call.",
                  "The blocking client must stay.", "Wrap the call in tokio::task::spawn_blocking(move || ...).await.")]
        out[0]["recommended"] = True
        return out
    after = next((a for rx, a in ASYNC_CLIENT if re.search(rx, code)), "await the SDK's async client")
    idiom = info.get("idiom") or "to_thread"
    hop = {"run_in_threadpool": "await run_in_threadpool(fn, *args)", "run_in_executor": "await loop.run_in_executor(None, functools.partial(fn, *args))"}.get(
        idiom, "await asyncio.to_thread(fn, *args)")
    first = (info.get("callers") or [{}])[0]
    out = [_o("async_client", "Use the SDK's async client and await it",
              "An awaited request lets the event loop serve other tasks while the model answers.",
              "The functions on the way become async (their other callers change too).", "The code path can be async end to end.",
              f"Build the async client once and await the call: {after}", code, after),
           _o("thread_hop", f"Move the call to a thread ({idiom})", "The loop stays free; the sync client is kept.",
              "One thread per call in flight (the default pool has a bounded size).", "The sync helper is shared with sync callers.",
              f"In async {first.get('function') or 'the caller'}, call the sync function through {hop}.",
              str(first.get("code") or ""), hop),
           _o("sync_route", "Make the handler a sync function",
              "A framework that runs sync handlers in a thread pool (FastAPI, Starlette) then keeps the loop free by itself.",
              "Only for a handler with no other awaits.", "The async function is a route handler that awaits nothing else.",
              "Declare the handler with def instead of async def.")]
    out[0]["recommended"] = True
    return out


# --- embeddings calls the request readers do not list ----------------------------------------------------------------------
# Embeddings are not text requests, so the readers find them only when they look like one (an SDK chain, a POST to a model
# API's path). These are the list-taking libraries' own calls, found by name so the loop rules can read them; every other rule
# sets them aside as embedding requests.
EMBED_CALLS = {
    "python": re.compile(r"\.(?:a?embed_query|a?embed_documents|get_text_embedding(?:_batch)?|get_query_embedding|embed_content)\s*\(|"
                         r"\.embeddings\.create\s*\(|"
                         # an embeddings SDK's own call on its client: ollama / cohere `client.embed(..)`, voyageai `multimodal_embed`
                         r"(?<![\w.])(?:self\.)?_?\w*(?:client|Client)\.(?:a?embed|multimodal_embed|contextualized_embed)\s*\(|"
                         r"\b(?:ollama|voyageai|cohere)\.(?:embed|multimodal_embed)\s*\("),
    "typescript": re.compile(r"\.(?:embedQuery|embedDocuments|embedContent)\s*\(|\.embeddings\.create\s*\(|(?<![\w.$])embed(?:Many)?\s*\(\s*\{"),
    "java": re.compile(r"\b\w*[eE]mbeddingModel\s*\.\s*(?:embed|embedAll|call)\s*\("),
    "go": re.compile(r"\.CreateEmbeddings?\s*\(|\.EmbedContent\s*\(|\.EmbedDocuments\s*\(|\.EmbedQuery\s*\(|\.BatchEmbedContents\s*\("),
    "rust": re.compile(r"\.embeddings\(\)\s*\.\s*create\s*\(|\.create_embeddings?\s*\("),
}
# the repository's own embedder interface (`embedder.create(input_data=[text])`): its implementations are the sends
EMBEDDER_IFACE = re.compile(r"(?<![\w$])(?:self\.|this\.)?\w*[eE]mbedder\w*\.(?:create|embed\w*)\s*\(")
# an HTTP POST to an embeddings path (an OpenAI-compatible server, Ollama), the URL on the call's line or the next five
EMBED_PATH = re.compile(r"/(?:v1/)?embeddings\b|/api/embed(?:dings)?\b")
ROUTE_DEF = re.compile(r"(?:\b(?:app|router|server|api|route|routes|r|e|g|mux|bp|blueprint)\.post\s*\(\s*[\"'`]/)|@\w+\.post\(")      # a route, not a request
EMBED_URL_NAME = re.compile(r"(?i)\(\s*[\w.]*embed\w*(?:url|endpoint|path|uri)\b")
HTTP_SEND = re.compile(r"\.[pP]ost\s*\(|\bfetch\w*\s*\(|\baxios(?:\.post)?\s*\(|\.request\s*\(\s*[\"']POST")
LOCAL_EMBED = re.compile(r"HuggingFace(?:Bge|Instruct)?Embeddings|SentenceTransformer|FastEmbed|LlamaCppEmbeddings|GPT4AllEmbeddings|"
                         r"TextEmbedding\(|InstructorEmbedding|FlagModel|transformers\.AutoModel|@xenova/transformers|@huggingface/transformers|"
                         r"AllMiniLmL6V2|OnnxEmbeddingModel|TransformersEmbeddingModel|onnxruntime|InferenceSession\.create|"
                         r"sentence-transformers/|sentence_transformers")
REMOTE_EMBED = re.compile(r"OpenAI|Cohere|Voyage|Bedrock|VertexAI|GoogleGenerativeAI|genai|Mistral|Jina|Together|Ollama|/embeddings|/api/embed")


def _own_names(root, files: list, lang: str) -> set:
    rx = {"python": re.compile(r"^\s*(?:async\s+)?def\s+(\w+)"),
          "typescript": re.compile(r"^\s*(?:(?:public|private|protected|static|async)\s+)*(\w+)\s*\([^)]*\)\s*(?::[^{]+)?\{|\bfunction\s+(\w+)|(\w+)\s*[:=]\s*(?:async\s*)?\("),
          "java": re.compile(r"^\s*(?:(?:public|private|protected|static|final|override|suspend)\s+)*(?:fun\s+(\w+)|[\w<>\[\], ?]+\s+(\w+)\s*\([^;]*\)\s*(?:throws [\w, .]+)?\{?\s*$)"),
          "go": re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)"), "rust": re.compile(r"^\s*(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?fn\s+(\w+)")}[lang]
    out: dict = {}
    for f in files:
        if TO.TESTISH.search(str(f)):
            continue        # a test's fake embedder defines the name too, but it is not what the product calls
        ls = RM._lines(root, f)
        local = bool(LOCAL_EMBED.search("\n".join(ls))) and not REMOTE_EMBED.search("\n".join(ls))
        for i, x in enumerate(ls):
            m = rx.match(x) if lang != "typescript" else rx.search(x)
            if m and not (lang == "python" and _abstract_py(ls, i)):     # a protocol's or an ABC's method defines nothing
                for g in m.groups():
                    if g:
                        out.setdefault(g, set()).add(local)
    return out


def _abstract_py(ls: list, i: int) -> bool:
    """The Python def at line index i declares a method without a body: `...`, `pass` or `raise NotImplementedError`
    after its docstring, or `@abstractmethod` above it."""
    if i > 0 and re.match(r"\s*@(?:abc\.)?abstractmethod\b", ls[i - 1]):
        return True
    end = next((j for j in range(i, min(i + 12, len(ls))) if re.search(r":\s*(?:#.*)?$", ls[j])), i)     # the header's last line
    body = [y.strip() for y in ls[end + 1:end + 40] if y.strip()]
    if body and re.match(r'[rbuRBU]?("""|\'\'\')', body[0]):
        q = re.match(r'[rbuRBU]?("""|\'\'\')', body[0]).group(1)
        close = 0 if body[0].count(q) >= 2 else next((j for j, y in enumerate(body[1:], 1) if q in y), len(body))
        body = body[close + 1:]
    return bool(body) and bool(re.match(r"(?:\.\.\.|pass\b|raise\s+NotImplementedError\b)", body[0]))


EMBED_EXTS = {"go": (".go",), "rust": (".rs",), "python": (".py",), "typescript": (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx"), "java": (".java", ".kt")}


def embed_sites(root, by_lang: dict, found: list[dict]) -> list[dict]:
    """Embeddings calls in Python, TypeScript/JavaScript and Java/Kotlin that no reader listed: one site per call line,
    `output` media (set aside by the other rules), `api` embeddings."""
    have = {(s.get("file"), int(s.get("line") or 0)) for s in found}
    out = []
    own: dict = {}      # method names the repository defines, per language -> {defined beside an in-process model}
    langs = {"python": by_lang.get("python") or [], "typescript": list(by_lang.get("typescript") or []) + list(by_lang.get("javascript") or []),
             "java": list(by_lang.get("java") or []) + list(by_lang.get("kotlin") or []), "go": by_lang.get("go") or [],
             "rust": by_lang.get("rust") or []}
    for lang, files in langs.items():
        rx = EMBED_CALLS[lang]
        for f in files:
            if not str(f).endswith(EMBED_EXTS[lang]):
                continue
            ls = RM._lines(root, f)
            if not ls or not any(rx.search(x) or EMBED_PATH.search(x) or EMBEDDER_IFACE.search(x) for x in ls):
                continue
            if LOCAL_EMBED.search("\n".join(ls)) and not REMOTE_EMBED.search("\n".join(ls)):
                continue        # an in-process model: no request, nothing to batch or overlap
            if lang not in own:
                own[lang] = _own_names(root, files, lang)
            for i, x in enumerate(ls):
                if re.match(r"\s*(?:\*|/\*|//|#)", x):
                    continue
                hit = rx.search(_code(x, lang)) or (HTTP_SEND.search(x) and not ROUTE_DEF.search(x)
                                                    and (EMBED_PATH.search("\n".join(ls[i:i + 6])) or EMBED_URL_NAME.search(x)))
                iface = bool(EMBEDDER_IFACE.search(_code(x, lang))) and lang in ("python", "typescript")
                hit = hit or iface
                if hit and (iface or rx.search(_code(x, lang))):
                    meth = re.search(r"\.(\w+)\s*\(", (rx.search(_code(x, lang)) or EMBEDDER_IFACE.search(_code(x, lang))).group(0))
                    fn0 = TO._func(ls, i, lang)
                    if meth and own[lang].get(meth.group(1)) == {True} and not (fn0 and _ident(fn0[2]) == meth.group(1)):
                        continue        # the repository's own wrapper of an in-process model: no request
                if not hit or (f, i + 1) in have or re.match(r"\s*(?:def|function|async\s+def|public|private|protected|fun)\b", x):
                    continue
                if lang == "java" and ".call(" in x and "Embedding" not in x:
                    continue
                fn = TO._func(ls, i, lang)
                out.append({"file": f, "line": i + 1, "end_line": i + 1, "language": "kotlin" if f.endswith(".kt") else
                            ("javascript" if f.endswith((".js", ".mjs", ".cjs", ".jsx")) and lang == "typescript" else lang),
                            "function": fn[2] if fn else "", "symbol": fn[2] if fn else "", "code": x.strip()[:200],
                            "text": x.strip()[:200], "api": "embeddings", "provider": embed_provider(x, "\n".join(ls[:60])),
                            "how": "sdk", "output": "media", "model": "", "cap": None, "parts": [], "usage": {}})
    return out
