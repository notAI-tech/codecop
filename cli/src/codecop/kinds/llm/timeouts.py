"""Timeouts and retries on model calls (the llm kind's rules timeout_none, timeout_waiting, timeout_short, retry_stacked,
retry_unsafe). Read from the source around each request the readers found; nothing runs and no model is called.

For each request's send line: which client sends it (an SDK, a framework, a raw HTTP library), its timeout and its own
retries (the library's documented default unless the code sets them: the constructor, a per-request option, a context
deadline), and the code's own retries around it (a loop, a retry decorator or helper) in the sending function and in its
callers up to `retry_hops` away. A client this module has no documented defaults for is counted as not read, never guessed.

  timeout_none      the call has no effective timeout: a provider or a connection that stalls holds it for good
  timeout_waiting   one attempt's bound longer than `person_wait_seconds` (a library default, or a timeout the code
                    sets; the finding shows it times the attempts), on a path where a person waits (an HTTP handler, a
                    chat or bot handler, a UI, a desktop command, a command-line tool's command); a reply streamed under
                    a timeout the code chose is left out: they
                    wait that long before any error
  timeout_short     a timeout below the time a non-streamed reply at the call's output limit takes at
                    `output_tokens_per_second` (with no limit: `assumed_reply_tokens`): long replies always time out
  retry_stacked     the code's own retry wraps a client that already retries, or own retries nest: the attempts multiply
  retry_unsafe      the code's own retry has no backoff (or a fixed wait), or retries every error, 400s included

Library defaults, checked against the SDK sources and official docs on 2026-12-09 (trail learning "llm kind: timeouts
and retries"): OpenAI SDK Python/Node/Java 600 s and 2 retries; Anthropic SDK Python/TS 600 s and 2 retries, Go 10 min
(non-streaming Messages) and 2 retries; openai-go no timeout (context only) and 2 retries; go-openai `&http.Client{}`, no
timeout, no retries; google-genai Python no timeout, no retries; LangChain ChatOpenAI / ChatAnthropic pass timeout None
(no timeout) and keep the SDK's 2 retries; Vercel AI SDK 2 retries over fetch; botocore 60 s read, 2 retries; LiteLLM
completion 600 s; requests and urllib none; httpx 5 s of inactivity; aiohttp 300 s total; Node fetch (undici) 300 s to
headers and between chunks; axios none; Go net/http none; reqwest none (blocking: 30 s); java.net.http none; OkHttp 10 s.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import clients as CX, fixes as F, remedies as RM

SETTINGS = {
    "timeouts": True,
    # A generous speed (a fast model): a slower model needs longer, so fewer timeouts read as short.
    "output_tokens_per_second": 100,
    # The reply size assumed for a call with no output limit in the code, for timeout_short.
    "assumed_reply_tokens": 1024,
    # How long a person waits on a reply before a library default timeout is too long to leave as is.
    "person_wait_seconds": 120,
    # A command-line tool's entry point (click/typer, argparse `main`, a package.json bin, commander, cobra, clap, Java
    # main) counts as a person waiting at the terminal, unless the path loops over a dataset printing nothing per item.
    "cli_waits": True,
    # How many calls up the code's own retries are looked for (by name, as remedies.shown_to_person).
    "retry_hops": 3,
    # How many calls up a request handler, a chat handler or a UI is looked for (who waits on the call).
    "wait_hops": 4,
    # Callers followed per function name while looking for who waits: a longer name (8+ characters) links surely enough
    # to follow this many; shorter ones keep the kind's `shown_caller_limit`.
    "wait_caller_limit": 40,
    # How many calls up a Go request's context is followed to where it gets its deadline (or none).
    "deadline_hops": 8,
    # Lines below a raw HTTP request's body read for the call that sends it (within its function).
    "send_lines": 150,
}
ROUTE_TABLE_HINT = re.compile(r"\.add_(?:get|post|put|patch|delete|route|api_route)\(|\bRoute\(|\.add_url_rule\(|\bpath\(|\bre_path\(")
ROUTE_TABLE = re.compile(r"(?:\.add_(?:get|post|put|patch|delete|route|api_route)|\bRoute|\bpath|\bre_path)\(\s*[rf]?['\"][^'\"\n]*['\"]\s*,\s*"
                         r"(?:endpoint\s*=\s*)?([A-Za-z_][\w.]*)\s*[,)]|\.add_url_rule\([^)\n]*\bview_func\s*=\s*([A-Za-z_][\w.]*)")
TESTISH = re.compile(r"(^|/)(?:__tests?__|tests?|spec|e2e)/|\.(?:test|spec)\.[jt]sx?$|_test\.(?:go|py)$|(^|/)test_[^/]*\.py$")
RULES = ("timeout_none", "timeout_waiting", "timeout_short", "retry_stacked", "retry_unsafe")
TAGS = {"timeout_none": ("No timeout on a model call", "reliability"),
        "timeout_waiting": ("Default timeout where a person waits", "reliability"),
        "timeout_short": ("Timeout shorter than a long reply", "reliability"),
        "retry_stacked": ("Retries multiplied", "reliability"),
        "retry_unsafe": ("Retry without backoff or on every error", "reliability")}
RULE_HARM = {"timeout_none": ("can hang: a model call with no timeout", "hang"),
             "timeout_waiting": ("a person waits up to the library's default timeout", "hang"),
             "timeout_short": ("long replies time out", "bug"),
             "retry_stacked": ("attempts multiply: one failing call waits and is billed many times", "hang"),
             "retry_unsafe": ("retries that do not back off, or repeat errors that cannot succeed", "bug")}
REASONS = {
    "llm.timeout_none_flag_only": ("not_judged", "the model call has no effective timeout (read from code, not tested)"),
    "llm.timeout_waiting_flag_only": ("not_judged", "a long timeout (a library default, or set in code, times the attempts) where a person "
                                                    "waits (read from code, not tested)"),
    "llm.timeout_short_flag_only": ("not_judged", "the timeout is below what a long reply at the output limit takes (read from code, "
                                                  "not tested)"),
    "llm.retry_stacked_flag_only": ("not_judged", "the code's retry wraps a client that retries, or retries nest (read from code, not tested)"),
    "llm.retry_unsafe_flag_only": ("not_judged", "the code's retry has no backoff or retries every error (read from code, not tested)"),
}

NUM = r"\d[\d_]*(?:\.\d+)?"
# A deadline wrapped around the call (asyncio.wait_for / asyncio.timeout, a Promise.race with a timer, a Rust
# tokio::time::timeout, Kotlin withTimeout): group 1 is its value when written there
DEADLINE = re.compile(r"asyncio\.wait_for\([^\n]*?timeout\s*=\s*([\w.]+)|asyncio\.wait_for\([\s\S]{0,600}?\btimeout\s*=\s*([\w.]+)|asyncio\.timeout\(\s*([\w.]+)|\btokio::time::timeout\(\s*([^,]+),|"
                      r"\bwithTimeout(?:OrNull)?\(\s*([\w.]+)|Promise\.race\(\s*\[[^\]]*(?:timeout|setTimeout)()|"
                      r"asyncio\.wait_for\(\s*(?:await\s+)?[\w.]+\((?:[^()]|\([^()]*\))*\)\s*,\s*([\w.]+)\s*\)")
# Rust: tokio's timeout imported and called bare (`use tokio::time::timeout;` ... `timeout(Duration::..., call).await`)
RS_TIMEOUT_USE = re.compile(r"^\s*use\s+tokio::time::(?:timeout\s*;|\{[^}]*\btimeout\b[^}]*\}|self\s*;)|^\s*use\s+tokio::time\s*;", re.M)
RS_TIMEOUT_BARE = re.compile(r"(?<![\w.:])(?<!fn )(?:time::)?timeout\(\s*([^,]+),")


def _deadline(near: str, text: str, lang: str):
    """The deadline wrapped around the call in `near` (DEADLINE), or for Rust a bare `timeout(d, call)` when the file
    (`text`) imports tokio's; None when there is none."""
    m = DEADLINE.search(near)
    if m or lang != "rust" or not RS_TIMEOUT_USE.search(text):
        return m
    return RS_TIMEOUT_BARE.search(near)


# A Go http.Client (or its transport) with a timeout of its own
CLIENT_TIMEOUT = r"http\.Client\{[^}]*\bTimeout\s*:|\.Timeout\s*=\s*\S|ResponseHeaderTimeout\s*:"


def _c(timeout, retries, words, **kw) -> dict:
    return {"timeout": timeout, "retries": retries, "words": words, **kw}


# Clients by language: id -> how a send line is told (call regex on the call's lines, imp regex on the file), where the
# client is built (ctor), the documented defaults and the option names that override them. timeout None: no timeout;
# retries None: not known (never counted).
TO_KEY_PY = r"\b(?:timeout|request_timeout|default_request_timeout)\s*="
CLIENTS = {
    "python": [
        ("langchain_openai", _c(None, 2, "LangChain ChatOpenAI (timeout None is passed to the OpenAI client: no timeout; the SDK's 2 retries)",
                                call=None, how="langchain", ctor=r"\b(?:Azure)?ChatOpenAI\(", tkey=TO_KEY_PY, rkey=r"\bmax_retries\s*=")),
        ("langchain_anthropic", _c(None, 2, "LangChain ChatAnthropic (default_request_timeout None: no timeout; 2 retries)",
                                   call=None, how="langchain", ctor=r"\bChatAnthropic\(", tkey=TO_KEY_PY, rkey=r"\bmax_retries\s*=")),
        ("openai_py", _c(600, 2, "the OpenAI Python SDK (600 s, 2 retries by default)",
                         call=r"\.(?:chat\.completions|completions|responses|beta\.chat\.completions)\.(?:with_raw_response\.|with_streaming_response\.)?(?:create|parse|stream)\s*[(,]",
                         imp=r"^\s*(?:from\s+openai\b|import\s+[\w, ]*\bopenai\b)", ctor=r"\b(?:Async)?(?:Azure)?OpenAI\(",
                         tkey=r"\btimeout\s*=", rkey=r"\bmax_retries\s*=")),
        ("anthropic_py", _c(600, 2, "the Anthropic Python SDK (600 s, 2 retries by default)",
                            call=r"\.messages\.(?:with_raw_response\.|with_streaming_response\.)?(?:create|stream|parse)\s*[(,]", imp=r"^\s*(?:from\s+anthropic\b|import\s+anthropic\b)",
                            ctor=r"\b(?:Async)?Anthropic(?:Bedrock|Vertex)?\(", tkey=r"\btimeout\s*=", rkey=r"\bmax_retries\s*=")),
        ("genai_py", _c(None, 0, "google-genai (no timeout and no retries unless http_options sets them)",
                        call=r"\.models\.generate_content(?:_stream)?\(", imp=r"from\s+google\s+import\s+genai|import\s+google\.genai",
                        ctor=r"\bgenai\.Client\(", tkey=r"\btimeout\s*=|[\"']timeout[\"']\s*:", rkey=r"\bretry_options\b")),
        ("bedrock_py", _c(60, 2, "boto3 / botocore (60 s read timeout, 2 retries in standard mode)",
                          call=r"\.(?:invoke_model|invoke_model_with_response_stream|converse|converse_stream)\s*[(,]", imp=r"\bboto3\b",
                          ctor=r"\bboto3\.(?:client|Session\(\)\.client)\(\s*[\"']bedrock-runtime", tkey=r"\bread_timeout\s*=",
                          rkey=r"\bretries\s*=")),
        ("litellm", _c(600, None, "LiteLLM completion (600 s by default)", call=r"\blitellm\.a?completion\(|(?<![\w.])a?completion\(",
                       imp=r"\blitellm\b", tkey=r"\b(?:timeout|request_timeout)\s*=", rkey=r"\bnum_retries\s*=", per_call=True)),
        ("requests", _c(None, 0, "requests (no timeout unless one is passed)",
                        call=r"\brequests\.(?:post|request)\(|\b\w*sess\w*\.(?:post|request)\(", imp=r"^\s*import\s+[\w, ]*\brequests\b|^\s*from\s+requests\b",
                        tkey=r"\btimeout\s*=", per_call=True)),
        ("httpx", _c(5, 0, "httpx (5 s of network inactivity by default)",
                     call=r"\bhttpx\.(?:post|request|stream)\(|\.(?:post|request|stream)\(", imp=r"\bhttpx\b",
                     ctor=r"\bhttpx\.(?:Async)?Client\(|(?<![\w.])AsyncClient\(", tkey=r"\btimeout\s*=", per_call=True)),
        ("urllib", _c(None, 0, "urllib.request.urlopen (no timeout unless one is passed)", call=r"\burlopen\(", tkey=r"\btimeout\s*=",
                      per_call=True)),
        ("aiohttp", _c(300, 0, "aiohttp (300 s total by default)", call=r"\.(?:post|request)\(", imp=r"\baiohttp\b",
                       ctor=r"\baiohttp\.ClientSession\(|\bClientSession\(", tkey=r"\btimeout\s*=|ClientTimeout\(", per_call=True)),
    ],
    "typescript": [
        ("openai_ts", _c(600, 2, "the OpenAI Node SDK (600 s, 2 retries by default)",
                         call=r"\.(?:chat\.completions|completions|responses|beta\.chat\.completions)\.(?:create|parse|stream)\(",
                         imp=r"from\s+[\"']openai[\"']|require\([\"']openai[\"']\)", ctor=r"\bnew\s+(?:Azure)?OpenAI\(",
                         tkey=r"\btimeout\s*:", rkey=r"\bmaxRetries\s*:")),
        ("anthropic_ts", _c(600, 2, "the Anthropic TypeScript SDK (600 s, 2 retries by default)", call=r"\.messages\.(?:create|stream)\(",
                            imp=r"[\"']@anthropic-ai/sdk[\"']", ctor=r"\bnew\s+Anthropic\(", tkey=r"\btimeout\s*:", rkey=r"\bmaxRetries\s*:")),
        ("vercel_ai", _c(300, 2, "the Vercel AI SDK (2 retries; no timeout of its own, so Node's fetch: 300 s to headers)",
                         call=r"\b(?:generateText|streamText|generateObject|streamObject)\(", imp=r"from\s+[\"']ai[\"']",
                         tkey=r"\babortSignal\b\s*(?::|,|\}|\n)|\btimeout\s*:", rkey=r"\bmaxRetries\s*:", per_call=True)),
        ("axios", _c(None, 0, "axios (timeout 0: none)", call=r"\baxios(?:\.(?:post|request))?\(", tkey=r"\btimeout\s*:",
                     ctor=r"\baxios\.create\(", per_call=True, imp=r"from\s+[\"']axios[\"']|require\(\s*[\"']axios[\"']\s*\)")),
        ("fetch", _c(300, 0, "Node's fetch (undici: 300 s to headers and between chunks by default)", call=r"(?<![\w.])fetch\(",
                     tkey=r"\bsignal\b\s*(?::|,|\}|\n)", per_call=True)),
    ],
    "go": [
        ("go_openai", _c(None, 0, "go-openai (an http.Client{} with no timeout, no retries)",
                         call=r"\.CreateChatCompletion(?:Stream)?\(|\.CreateCompletion(?:Stream)?\(", imp=r"sashabaranov/go-openai",
                         ctor=r"\bHTTPClient\s*[:=]", tkey=r"\bTimeout\s*:", ctx=True)),
        ("openai_go", _c(None, 2, "openai-go (no timeout but the context's, 2 retries)",
                         call=r"\.Chat\.Completions\.New(?:Streaming)?\(|\.Responses\.New(?:Streaming)?\(", imp=r"github\.com/openai/openai-go",
                         ctor=r"\bopenai\.NewClient\(", tkey=r"WithRequestTimeout\(", rkey=r"WithMaxRetries\(", ctx=True)),
        ("anthropic_go", _c(600, 2, "anthropic-sdk-go (10 min for non-streaming Messages, 2 retries)",
                            call=r"\.Messages\.New(?:Streaming)?\(", imp=r"github\.com/anthropics/anthropic-sdk-go",
                            ctor=r"\banthropic\.NewClient\(", tkey=r"WithRequestTimeout\(", rkey=r"WithMaxRetries\(", ctx=True)),
        ("net_http", _c(None, 0, "net/http (http.Client{} and http.DefaultClient have no timeout)",
                        call=r"\.Do\(|\bhttp\.Post\(|\.Post\(", ctor=r"&?http\.Client\{", tkey=r"\bTimeout\s*:", ctx=True)),
    ],
    "rust": [
        ("async_openai", _c(None, None, "async-openai (its default reqwest::Client::new() has no timeout)",
                            call=r"\.create(?:_stream|_byot)?\(", imp=r"\basync_openai\b", ctor=r"\.with_http_client\(",
                            tkey=r"\.timeout\(")),
        ("reqwest_blocking", _c(30, 0, "reqwest::blocking (30 s by default)", call=r"\.send\(\)|\.post\(", imp=r"reqwest::blocking",
                                tkey=r"\.timeout\(")),
        ("reqwest", _c(None, 0, "reqwest (no timeout unless .timeout(...) is set)", call=r"\.send\(\)|\.post\(", imp=r"\breqwest\b",
                       ctor=r"\bClient::builder\(\)|\bClient::new\(\)", tkey=r"\.timeout\(", per_call=True)),
    ],
    "java": [
        ("openai_java", _c(600, 2, "openai-java (10 min, 2 retries by default)", call=r"\.completions\(\)\.create\(|\.responses\(\)\.create\(",
                           imp=r"import\s+com\.openai\.", tkey=r"\.timeout\(", rkey=r"\.maxRetries\(")),
        ("java_http", _c(None, 0, "java.net.http.HttpClient (a request with no .timeout(...) waits forever)", call=r"\.send(?:Async)?\(",
                         imp=r"java\.net\.http\.", tkey=r"\.timeout\(\s*(?:Duration|[A-Za-z_][\w.]*\s*\))", per_call=True)),
        ("okhttp", _c(10, 0, "OkHttp (10 s connect, read and write timeouts by default)", call=r"\.newCall\(", imp=r"\bokhttp3\b",
                      ctor=r"OkHttpClient\.Builder\(\)|new\s+OkHttpClient\(\)|OkHttpClient\(\)", tkey=r"\.(?:readTimeout|callTimeout)\(")),
    ],
}
# More clients (clients.py): an SDK or framework row goes after this table's SDK rows and before its raw HTTP ones.
RAW = {"requests", "httpx", "urllib", "aiohttp", "axios", "fetch", "net_http", "reqwest", "reqwest_blocking", "java_http", "okhttp"}
for _lang, _rows in CX.EXTRA.items():
    _at = next((i for i, (cid, _) in enumerate(CLIENTS[_lang]) if cid in RAW), len(CLIENTS[_lang]))
    CLIENTS[_lang][_at:_at] = _rows
CLIENTS["kotlin"] = CLIENTS["java"]
EXTS = {"python": (".py",), "typescript": (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx"), "go": (".go",), "rust": (".rs",),
        "java": (".java", ".kt", ".kts"), "kotlin": (".java", ".kt", ".kts")}
JAVA_HEADER = re.compile(r"^\s*(?:@\w+\s+)*(?:(?:public|private|protected|static|final|suspend|override|open|internal|synchronized|async)\s+)*"
                         r"(?:fun\s+(?:<[^>]*>\s*)?(\w+)\s*\(|[\w<>\[\], ?]+\s+(\w+)\s*\([^;]*$)")
# a Java/Kotlin SDK client built in code (openai-java, anthropic-java): its options carry the timeout
JAVA_SDK_BUILD = re.compile(r"\b(?:ClientOptions(?:\.Companion)?\.builder\(\)|(?:OpenAI|Anthropic)OkHttpClient(?:Async)?\.builder\(\))")
JAVA_ROUTE = re.compile(r"^\s*@(?:Get|Post|Put|Patch|Request)Mapping\b|^\s*@(?:GET|POST)\b")
# A person waits on the call: a handler of a chat or bot message, besides remedies' route decorators and handler signatures
BOT = {"python": re.compile(r"^\s*@\w+(?:\.\w+)*\.(?:message_handler|message|command|callback_query|event|on_message|on|handler)\b|"
                            r"\bdef\s+\w+\s*\(\s*update\b[^)]*\bcontext\b|\bdef\s+on_message\s*\("),
       "typescript": re.compile(r"\b(?:bot|client)\.(?:on|command|hears|action)\(")}
STREAM_HINT = re.compile(r"\bstream\s*[=:]\s*(?:True|true)\b|\.stream\(|streamText\(|streamObject\(|NewStreaming\(|Stream\(|"
                         r"\bstream=True|_stream\(")
WORKER_LOOP = re.compile(r"(?i)\bwhile\s*\(?\s*(?:not\s+|!\s*)?[\w.]*(?:stop|shutdown|closed|cancel|running|alive|exit)\w*(?:\.is_set\(\)|\(\))?\s*\)?\s*[:{]")
# "tries" as a word or a name's part (maxTries, MAX_TRIES), not inside another word (entries)
RETRY_WORD = re.compile(r"(?i:attempt|retr(?:y|ies)|try_?count|backoff)|(?<![A-Za-z])[Tt]ries\b|(?:Tries|TRIES)\b")
SLEEP = re.compile(r"(?i)\bawait\s+[\w.]*(?:sleep|delay|wait|backoff|pause)\w*\(|\bsleep\(|time\.Sleep\(|time\.After\(|setTimeout\(|tokio::time::sleep\(|thread::sleep\(|Thread\.sleep\(|delay\(|"
                   r"asyncio\.sleep\(|\bwait\(|TimeUnit\.\w+\.sleep\(|\bsleep\w*\(|\b\w*[Bb]ackoff\w*\(")
GROWS = re.compile(r"\*\*|<<|\bpow\b|Math\.pow|backoff|expo|jitter|random|\battempt\w*\s*\*|\*\s*\(?\s*\w*attempt|"
                   r"\bretr\w*\s*\*|\*\s*\(?\s*\w*retr|\bi\s*\*|\*\s*i\b|\bdelay\s*\*=|\bwait\s*\*=", re.I)
CHECKS_KIND = re.compile(r"status|\b429\b|\b5\d\d\b|RateLimit|rate_limit|Timeout|Connection|retryable|Retryable|retriable|Retriable|\bshould_retry\b|Overloaded|overloaded|"
                         r"isinstance\(|instanceof\b|errors\.(?:As|Is)\(|StatusCode|\.code\b|ErrorKind|is_timeout|is_connect|"
                         r"TooManyRequests|ServiceUnavailable|InternalServerError|[Tt]ransient|TRANSIENT|[Rr]etriable|RETRYABLE|RETRIABLE")
RETRY_DECOR = re.compile(r"^\s*@(?:[\w.]+\.)?(?:retry\w*|\w*_retry|on_exception|on_predicate)\b")
RETRY_CALL = re.compile(r"(?<![\w])(?:\w*[Rr]etry(?!Policy|Config|Options|After|able|Count|Delay)\w*|\w*_retry\w*|backoff\.\w+|"
                        r"exponentialBackoff)\s*(?:::<[^>]*>|\[[^\]]*\])?\(")
# A loop over providers, models or keys that sends the request to the next one when one fails: a failover chain, not a
# retry of the same request (not counted as a retry layer)
FALLBACK = re.compile(r"(?i)\b(?:for|while)\b.*\b\w*(?:model|chain|provider|fallback|candidate|rung|key|endpoint|route)s?\w*\b")


def _lines(root, f):
    return RM._lines(root, f) if root is not None and f else []


ARITH = re.compile(r"^[\d_.\s*+()]+$")


def _number(expr: str) -> float | None:
    """The value of a number written with `_`, `*` and `+` (`5 * 60_000`), else None."""
    e = expr.strip().rstrip(";,").replace("_", "")
    e = re.sub(r"(?<=\d)[LlFfDd]\b|\.0+\b(?!\d)", "", e)
    if not e or not ARITH.match(e) or "**" in e:
        return None
    try:
        v = eval(compile(e, "<n>", "eval"), {"__builtins__": {}}, {})       # noqa: S307 -- digits, * + ( ) only
    except Exception:       # noqa: BLE001
        return None
    return float(v) if isinstance(v, (int, float)) else None


def _resolve(ls: list[str], expr: str) -> tuple[str, float | None] | None:
    """What a timeout written as a name stands for, from the file's own text: ('num', value) for a constant or attribute
    assigned a number; ('none', None) for an attribute that is None unless configured (`self._t = t if t > 0 else None`
    where the parameter's default is 0 or None, `t or None`). None when not read."""
    e = expr.strip().rstrip(",;)").strip()
    m = re.match(r"^(?:self\.|this\.|cls\.)?([A-Za-z_]\w*)$", e)
    if not m:
        return None
    name = m.group(1)
    attr = e.startswith(("self.", "this.", "cls."))
    dfn = re.compile(rf"^\s*(?:(?:export\s+)?(?:const|let|var|static|final|private|public|protected|val)\s+)*"
                     rf"(?:(?:int|long|double|float|short|Integer|Long|Double|u\d+|i\d+|usize|f64)\s+)?(?:(?:self|this)\.)?{re.escape(name)}\b"
                     rf"\s*(?::[^=]+)?=(?!=)\s*(.+)$")
    for x in ls:
        d = dfn.match(x)
        if not d or (attr and not re.search(rf"(?:self|this)\.{re.escape(name)}\b", x) and "this." not in e and "self." not in e):
            continue
        rhs = d.group(1).strip().rstrip(";,")
        n = _number(rhs)
        if n is not None:
            return "num", n
        g = re.search(r"\bif\b.*\belse\s+None\b|\bor\s+None\b", rhs)
        p = re.match(r"(\w+)", rhs)
        if g and p:
            # the parameter it is read from has a default of 0 or None: no timeout unless one is configured
            if any(re.search(rf"\b{re.escape(p.group(1))}\s*(?::\s*[\w\[\] |.]+)?=\s*(?:0|None)\b", y) for y in ls if re.search(r"\bdef\s+\w+\s*\(|^\s+\w+\s*:", y)):
                return "none", None
        return None
    return None


def _span(lines: list[str], i: int, limit: int = 40) -> str:
    """The text of a call from line index i (the opening match) to its balanced closing bracket, at most `limit` lines."""
    depth, out = 0, []
    for k in range(i, min(i + limit, len(lines))):
        x = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', '""', lines[k])
        out.append(lines[k])
        depth += x.count("(") + x.count("{") - x.count(")") - x.count("}")
        if depth <= 0 and k > i or depth <= 0 and k == i and ("(" in x or "{" in x):
            # a builder chain goes on: `.timeout(..)` / `.build()` on the following lines
            if k + 1 < len(lines) and re.match(r"\s*\.\w", lines[k + 1]) and k + 1 < i + limit:
                continue
            break
    return "\n".join(out)


def _func(lines: list[str], idx: int, lang: str, name: str = "") -> tuple[int, int, str] | None:
    """(header index, last index, name) of the function around line index idx."""
    if lang in RM.HEADER:
        got = RM._func_at(lines, idx, lang, name) or (RM._func_at(lines, idx, lang) if name else None)
        if lang in ("typescript", "javascript"):
            extra = _ts_func(lines, idx)
            if extra and (not got or extra[0] > got[0]):
                return extra
        return got
    for i in range(min(idx, len(lines) - 1), max(idx - 400, -1), -1):
        m = JAVA_HEADER.match(lines[i])
        if not m or re.match(r"\s*(?:if|for|while|switch|catch|return|else|new)\b", lines[i]):
            continue
        end = RM._func_end(lines, i, "java")
        if end >= idx:
            return i, end, m.group(1) or m.group(2) or ""
    return None


# TypeScript functions the shared header misses: a generic method (`name<T>(...) {`) and a callback handed to a route or
# bot registration (`app.post("/x", async (req, res) => {`, `bot.on("message", async (ctx) => {`)
TS_GENERIC = re.compile(r"^\s*(?:(?:public|private|protected|static|async|override)\s+)*(?!(?:if|for|while|switch|catch|return)\b)"
                        r"(\w+)\s*<[^>()]*>\s*\([^;]*\)\s*(?::\s*[^;{]+)?\{\s*$")
# a function expression bound to a name (`export const getX = async function (`), which the shared header misses
# or a class field holding one (`public generate = async (`)
TS_FUNC_EXPR = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?function\b|"
                          r"^\s*(?:(?:public|private|protected|static|readonly)\s+)+(\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\(.*=>|\(\s*$)")
TS_CALLBACK = re.compile(r"\b\w+\.(get|post|put|patch|delete|all|route|on|command|hears|action|handle)\(\s*['\"`/].*?(?:=>|\bfunction\b)")
# the same registration written over a few lines (`router.post(` / `"/path",` / `asyncRoute(async (req, res) => {`)
TS_CALLBACK_OPEN = re.compile(r"\b\w+\.(get|post|put|patch|delete|all)\(\s*$")


# a desktop app's command: a callback registered on an Electron IPC channel (`ipcMain.handle('clip:translate', async (e, ...) =>`,
# or a local wrapper of it called the same way in a file that uses ipcMain); the renderer, so the person, awaits its result
IPC_REG = re.compile(r"(?:\bipcMain\.(?:handle|handleOnce|on|once)|(?<![\w.$])(?:handle|handleOnce|on|register\w*))\(\s*"
                     r"['\"`]([\w:\-./ ]+)['\"`]\s*,\s*(?:async\s*)?(?:\(|function\b|\w+\s*=>)")


def _ipc(lines: list[str], i: int) -> bool:
    return bool(IPC_REG.search(lines[i])) and ("ipcMain" in lines[i] or any("ipcMain" in x for x in lines))


def _ts_func(lines: list[str], idx: int) -> tuple[int, int, str] | None:
    for i in range(min(idx, len(lines) - 1), max(idx - 400, -1), -1):
        m = TS_GENERIC.match(lines[i]) or TS_FUNC_EXPR.match(lines[i]) or TS_CALLBACK.search(lines[i]) or \
            (IPC_REG.search(lines[i]) if _ipc(lines, i) else None)
        if not m and TS_CALLBACK_OPEN.search(lines[i]) and re.match(r"\s*['\"`]/[^'\"`]*['\"`]\s*,(?:.*?(?:=>|\bfunction\b))?",
                                                                     " ".join(lines[i + 1:i + 3])):
            m = TS_CALLBACK_OPEN.search(lines[i])
        if not m:
            continue
        end = RM._func_end(lines, i, "typescript")
        if end >= idx:
            return i, end, next((g for g in m.groups() if g), "")
    return None


def seconds(text: str, lang: str) -> tuple[bool, float | None]:
    """(set, seconds) of the timeout written in `text` (the option and its value): set=False for an explicit None."""
    t = text.replace("_", "")
    if re.match(r"\s*(?:None|null|nil|undefined)\b", t):
        return False, None
    m = re.search(r"read\s*=\s*(" + NUM + r")", t)
    if m:
        return True, float(m.group(1))
    m = re.search(r"Duration(?:::|\.)(?:from_|of)(secs|seconds|millis|minutes|mins|ms)\w*\(\s*(" + NUM + r")", t, re.I)
    if m:
        u = m.group(1).lower()
        return True, float(m.group(2)) * (60 if u.startswith("min") else 0.001 if u.startswith(("milli", "ms")) else 1)
    m = re.search(r"(" + NUM + r")\s*\*\s*time\.(Second|Minute|Millisecond)", t)
    if m:
        return True, float(m.group(1)) * {"Second": 1, "Minute": 60, "Millisecond": 0.001}[m.group(2)]
    m = re.search(r"time\.(Second|Minute)\s*\*\s*(" + NUM + r")", t)
    if m:
        return True, float(m.group(2)) * (60 if m.group(1) == "Minute" else 1)
    m = re.search(r"(" + NUM + r")\s*,\s*TimeUnit\.(SECONDS|MINUTES|MILLISECONDS)", t)
    if m:
        return True, float(m.group(1)) * {"SECONDS": 1, "MINUTES": 60, "MILLISECONDS": 0.001}[m.group(2)]
    m = re.match(r"\s*(" + NUM + r")\s*\*\s*1000\b", t)
    if m and lang == "typescript":
        return True, float(m.group(1))
    m = re.search(r"AbortSignal\.timeout\(\s*(" + NUM + r")", t)
    if m:
        return True, float(m.group(1)) / 1000
    m = re.match(r"\s*\(\s*(" + NUM + r")\s*,\s*(" + NUM + r")\s*\)", t)        # requests' (connect, read)
    if m:
        return True, float(m.group(2))
    m = re.match(r"\s*(?:httpx\.Timeout\(|aiohttp\.ClientTimeout\(|ClientTimeout\()?\s*(?:total\s*=\s*|timeout\s*=\s*)?(" + NUM + r")\b", t)
    if m:
        v = float(m.group(1))
        return True, v / 1000 if lang in ("typescript",) else v
    return True, None       # a name or an expression: set, the value not read


SIGNAL_KEY = re.compile(r"(?i)signal")
# a call of a repository function that hands out an HTTP client: `.client()`, `http::client()`, `local_client()`
CLIENT_FN = re.compile(r"(\.|(?<![\w:])(?:\w+::)+|(?<![\w.:]))(\w*[Cc]lient\w*)\s*\(\s*\)")
TIMER = re.compile(r"(?i)AbortSignal\.timeout\(|setTimeout\(|timeout|deadline")


def _signal_only(call: str, tk: str, fn_text: str) -> bool:
    """The option read as the timeout is an abort signal that carries no timer: the caller's cancel signal handed on
    (`signal: request.signal`, `signal` built from a controller nobody times out)."""
    m = re.search(tk, call)
    if not m or not SIGNAL_KEY.search(m.group(0)):
        return False
    expr = re.split(r"[,}\n]", call[m.end():], maxsplit=1)[0] if ":" in m.group(0) else ""
    if TIMER.search(expr) or "AbortSignal.timeout(" in fn_text or "setTimeout(" in fn_text and ".abort(" in fn_text:
        return False
    name = re.match(r"\s*([A-Za-z_$][\w$]*)\s*$", expr) if expr else None
    name = name.group(1) if name else ("" if expr else re.sub(r"(?i).*?\b(\w*signal)\b.*", r"\1", m.group(0).strip()))
    if name:
        # the name's own definition in the function (and the names it is built from, one level)
        dfn = [x for x in fn_text.split("\n") if re.search(rf"\b(?:const|let|var)\s+{re.escape(name)}\b|\b{re.escape(name)}\s*=(?!=)", x)]
        if any(TIMER.search(x) for x in dfn):
            return False
        refs = {w for x in dfn for w in re.findall(r"\b([a-z]\w*)\b", x.split("=", 1)[-1])}
        if any(TIMER.search(x) for x in fn_text.split("\n") for w in refs if re.search(rf"\b(?:const|let|var)\s+{re.escape(w)}\b", x)):
            return False
    return True


def _scaled(got: tuple, c: dict) -> tuple:
    """A timeout read from a client's option in its own unit (`timeout_ms`, `timeoutInSeconds`): to seconds."""
    hit, on, val = got
    return hit, on, (val * c["tscale"] if val is not None and c.get("tscale") else val)


def _retries(m, c: dict) -> int:
    """Retries from the number an option sets: some clients count attempts (the first request included)."""
    n = int(m.group(1))
    return max(n - 1, 0) if c.get("rattempts") else n


def _opt_value(span: str, key: str, lang: str) -> tuple[bool, bool, float | None]:
    """(found, set, seconds) of option `key` in a constructor's or a call's text."""
    m = re.search(key, span)
    if not m:
        return False, False, None
    after = span[m.end():]
    if key.endswith("(") or key.endswith(r"\(") or "Duration" in key:
        after = span[m.start():]
    if re.search(r"(?i)(?:ClientTimeout|abortSignal|signal)", m.group(0)):
        got = seconds(after, lang)
        return True, True, got[1]
    s, v = seconds(after, lang)
    return True, s, v


def _ctor_spans(root, files: list[str], f: str, ctor: str, lang: str) -> list[tuple[str, int, str]]:
    """(file, line, text) of each constructor call: the send's file first; the repository's when the file has none."""
    pat = re.compile(ctor)
    out = []
    for g in [f] + [x for x in files if x != f]:
        if g != f and TESTISH.search(g):
            continue        # a test's stand-in client says nothing about the product's
        ls = _lines(root, g)
        tests = _test_blocks(ls, lang) if any(pat.search(x) for x in ls) else []
        for i, x in enumerate(ls):
            if pat.search(x) and not re.match(r"\s*(?:#|//|import\b|from\b)", x) and not any(a <= i <= b for a, b in tests):
                out.append((g, i + 1, _spread(ls, _span(ls, i))))
        if out and g == f:
            return out
        if len(out) > 20:
            break
    return out


TEST_MARK = re.compile(r"^\s*#\[(?:cfg\(test\)|test|tokio::test)\b|^\s*@(?:Test|ParameterizedTest)\b|^\s*func\s+Test\w*\(")


def _test_blocks(ls: list[str], lang: str) -> list[tuple[int, int]]:
    """(first, last) line indexes of test code in a source file: a Rust `#[cfg(test)]` module or `#[test]` function, a
    JUnit `@Test` method, a Go `TestX` function. A client built there is a test's stand-in."""
    if lang not in ("rust", "java", "kotlin", "go"):
        return []
    out = []
    for i, x in enumerate(ls):
        if TEST_MARK.match(x):
            j = next((k for k in range(i, min(i + 6, len(ls))) if "{" in ls[k]), None)
            if j is not None:
                out.append((i, RM._func_end(ls, j, "go")))
    return out


def _spread(ls: list[str], span: str) -> str:
    """A constructor's text with the options it spreads from a dict or object the file writes (`OpenAI(**LIMITS)`,
    `new OpenAI({...LIMITS})`): `LIMITS = {"timeout": 300, "max_retries": 0}` is part of what the client is built with."""
    for m in re.finditer(r"(?:\*\*|\.\.\.)\s*([A-Za-z_]\w*)\b(?!\s*\()", span):
        dfn = re.compile(rf"^\s*(?:export\s+)?(?:(?:const|let|var)\s+)?{re.escape(m.group(1))}\s*(?::[^=]+)?=\s*(?:dict\()?\{{?")
        for i, x in enumerate(ls):
            if dfn.match(x):
                # `{"timeout": 300}` is read as the keyword it becomes when spread (`timeout=300`)
                span += "\n" + re.sub(r"[\"'](\w+)[\"']\s*:", r"\1=", _span(ls, i, 20)) if m.group(0).startswith("**") else "\n" + _span(ls, i, 20)
                break
    # an options object handed in by name or built by a helper of the file (`http_options=http_options`,
    # `http_options=http_options(NO_RETRY)`): its text is part of what the call is built with
    for m in re.finditer(r"\b(?:http_options|httpOptions|client_options|options|config)\s*[=:]\s*([A-Za-z_]\w*)\s*(\()?", span):
        name, call = m.group(1), bool(m.group(2))
        dfn = re.compile(rf"^\s*(?:async\s+)?def\s+{re.escape(name)}\s*\(|^\s*(?:export\s+)?function\s+{re.escape(name)}\s*\(" if call
                         else rf"^\s*(?:(?:const|let|var)\s+)?{re.escape(name)}\s*(?::[^=]+)?=\s*\S")
        for i, x in enumerate(ls):
            if dfn.match(x):
                span += "\n" + ("\n".join(ls[i:i + 12]) if call else _span(ls, i, 15))
                break
    return span


class Reader:
    """Reads each request's client, timeout and retries; one per scan (files and functions are read once)."""

    def __init__(self, root, st: dict):
        self.root, self.st = root, st
        self._files: dict = {}
        self._memo: dict = {}

    def files(self, lang: str) -> list[str]:
        if lang not in self._files:
            try:
                from ...discover import list_files
                from .depends import TESTISH as ASIDE
                # tests, examples and vendored copies are not callers of the product's requests: left out, they neither
                # pass for a caller nor fill a name's caller limit (a method named in ten tests linked nothing)
                self._files[lang] = [x for x in list_files(Path(self.root)) if x.endswith(EXTS.get(lang, ()))
                                     and not ASIDE.search(x) and not TESTISH.search(x) and not BUILT.search(x)]
            except Exception:       # noqa: BLE001 -- the repository's list is never worth a failed scan
                self._files[lang] = []
        return self._files[lang]

    def routed(self, lang: str) -> set:
        """Names of Python functions a route table registers as handlers in another file (aiohttp/blacksheep
        `router.add_post("/x", fn)`, Starlette `Route("/x", fn)`, FastAPI `add_api_route`, Flask `add_url_rule`,
        Django `path("x/", view)`): a handler with no decorator of its own."""
        if lang != "python":
            return set()
        if "_routed" not in self._files:
            names: set = set()
            for f in self.files("python")[:20000]:
                text = "\n".join(_lines(self.root, f))
                if not ROUTE_TABLE_HINT.search(text):
                    continue
                for m in ROUTE_TABLE.finditer(text):
                    if m.group(0).lstrip(".").startswith(("path", "re_path")) and not f.endswith("urls.py"):
                        continue        # Django's path() only in a urls module
                    names.add((m.group(1) or m.group(2)).rsplit(".", 1)[-1])
            self._files["_routed"] = names      # type: ignore[assignment]
        return self._files["_routed"]       # type: ignore[return-value]

    def routed_handler(self, ls: list[str], fn, lang: str) -> bool:
        """The function is registered in a route table elsewhere and takes the request (its signature names it)."""
        if lang != "python" or not fn or fn[2] not in self.routed(lang):
            return False
        return bool(re.search(r"\b(?:request|req)\b|Request\b", "\n".join(ls[fn[0]:min(fn[0] + 6, fn[1] + 1)]).split(":\n", 1)[0]))

    # --- the client ---------------------------------------------------------------------------------------------------
    def client(self, s: dict) -> dict:
        """{id, words, timeout, timeout_from, retries, retries_from, stream, file, line} of the request's send, or
        {not_read: why}."""
        lang = F._lang(s)
        v = s.get("via") or {}
        f, line = (v.get("file"), v.get("line")) if v.get("file") else (s.get("file"), s.get("line"))
        key = (f, line)
        if key in self._memo:
            return self._memo[key]
        got = self._client(s, lang, f, int(line or 0), bool(v.get("file")))
        self._memo[key] = got
        return got

    def _client(self, s, lang, f, line, far) -> dict:
        ls = _lines(self.root, f)
        if not ls or not line:
            return {"not_read": "source not readable"}
        end = line + 8 if far else max(int(s.get("end_line") or line), line)
        win = "\n".join(ls[max(line - 2, 0):min(end + 1, line + 40)])
        if s.get("how") == "http":      # a raw request: the body is often built first and sent further down the function
            fn = _func(ls, line - 1, lang)
            if fn and fn[1] > end:
                win = "\n".join(ls[max(line - 2, 0):min(fn[1] + 1, line + int(self.st.get("send_lines") or 150))])
        text = "\n".join(ls)
        table = CLIENTS.get(lang)
        if table is None:
            return {"not_read": f"no client table for {lang or 'this language'}"}
        if s.get("how") == "langchain":     # the chat model class built in the send's file first
            table = sorted(table, key=lambda e: not (e[1].get("how") == "langchain" and re.search(e[1]["ctor"], text)))
        for cid, c in table:
            if c.get("how") and s.get("how") != c["how"]:
                continue
            if c.get("call") and not re.search(c["call"], win):
                continue
            if c.get("imp") and not re.search(c["imp"], text, re.M):
                continue
            if cid == "reqwest_blocking" and not ("reqwest::blocking" in win or re.search(r"^\s*use\s+reqwest::blocking", text, re.M)
                                                  and "async fn" not in text):
                continue        # the blocking client is used here, not only somewhere in the file
            if c.get("how") == "langchain" and not _ctor_spans(self.root, self.files(lang), f, c["ctor"], lang):
                continue
            return self._defaults(s, lang, f, line, ls, win, cid, c)
        if s.get("how") != "http" and "_wide" not in s:
            # the client is handed in (a dependency, an interface the code declares): the one SDK client the repository
            # builds, when the send line's call is that SDK's and the file that builds it imports the SDK
            for cid, c in table:
                if c.get("how") or cid in RAW or not c.get("ctor") or not c.get("imp") or not (c.get("call") or lang in ("java", "kotlin")):
                    continue
                if c.get("call") and not re.search(c["call"], win) or re.search(c["imp"], text, re.M):
                    continue
                spans = _ctor_spans(self.root, self.files(lang), f, c["ctor"], lang)
                if spans and all(re.search(c["imp"], "\n".join(_lines(self.root, g)), re.M) for g, _, _ in spans):
                    return self._defaults(s, lang, f, line, ls, win, cid, c)
        if s.get("how") != "http" and not far and "_wide" not in s:
            # an SDK request built in one statement and sent further down its function (`let req = ...Args::default()
            # ...build()?; client.chat().create(req).await`): the function's text tells the client
            fn = _func(ls, line - 1, lang)
            if fn and fn[1] > end:
                got = self._client({**s, "_wide": True, "end_line": min(fn[1] + 1, line + int(self.st.get("send_lines") or 150))},
                                   lang, f, line, far)
                if not got.get("not_read"):
                    return got
        if s.get("how") == "http":
            # the request is built here and sent by a function of the same file that calls this one
            fn = _func(ls, line - 1, lang)
            if fn and len(fn[2]) >= 3 and lang in RM.HEADER and int(s.get("_hop") or 0) < 3:     # functions calling each other: a few hops
                for g, k in RM._callers(self.root, [f], fn[2], lang, 4):
                    if not (fn[0] <= k <= fn[1]):
                        got = self._client({**s, "end_line": None, "_hop": int(s.get("_hop") or 0) + 1}, lang, f, k + 1, False)
                        if not got.get("not_read"):
                            return got
            # sent from a helper elsewhere in the file: the one HTTP client the file itself builds
            fit = [(cid, c) for cid, c in table if not c.get("how") and c.get("ctor") and c.get("imp") and re.search(c["imp"], text, re.M)
                   and re.search(c["ctor"], text) and not re.search(r"openai|anthropic|genai|langchain", cid)]
            if len(fit) == 1:
                return self._defaults(s, lang, f, line, ls, win, *fit[0])
        if s.get("how") == "http" and lang in ("typescript", "javascript"):
            # a fetch the code wraps (`this.fetch = endpointFetch(base)`) with a timer signal on the request itself: that
            # timer bounds the call whatever the wrapper is (its retries are not known, never counted)
            m = re.search(r"\bsignal\s*:\s*AbortSignal\.timeout\(\s*([^()\n]*(?:\([^()]*\))?[^()\n]*)\)", win)
            if m:
                arg = re.split(r"\?\?|\|\|", m.group(1))[-1].replace("_", "").strip()
                val = float(arg) / 1000 if re.fullmatch(NUM, arg) else None
                return {"id": "fetch_like", "words": "a fetch the code wraps, with a timer signal on the request", "timeout": val,
                        "timeout_from": f"the call ({f}:{line})", "timeout_set": True, "retries": None, "retries_from": "not read",
                        "file": f, "line": line, "stream": bool(s.get("stream")) or bool(STREAM_HINT.search(win)), "has_timeout": True}
        return {"not_read": f"client not known ({s.get('how') or '?'} {s.get('api') or ''})".strip()}

    def _defaults(self, s, lang, f, line, ls, win, cid, c) -> dict:
        out = {"id": cid, "words": c["words"], "timeout": c["timeout"], "timeout_from": "library default", "retries": c["retries"],
               "retries_from": "library default", "file": f, "line": line,
               "stream": bool(s.get("stream")) or bool(STREAM_HINT.search(win))}
        if c.get("resolve"):        # what the source alone does not say: the framework's version, its provider, a property file
            got = c["resolve"](self.root, self.files(lang), f, "\n".join(ls))
            if got is None:
                built = self._java_built(lang) if lang in ("java", "kotlin") else None
                if built:
                    # the framework's defaults are not known, but the repository builds the SDK client it runs on, with a timeout
                    return {"id": cid, "words": c["words"], "timeout": built[0], "timeout_from": f"the client ({built[1]})",
                            "timeout_set": True, "has_timeout": True, "retries": None, "retries_from": "not read", "file": f,
                            "line": line, "stream": bool(s.get("stream")) or bool(STREAM_HINT.search(win))}
                return {"id": cid, "words": c["words"], "timeout": None, "retries": None, "file": f, "line": line, "stream": False,
                        "value_unknown": f"{c['words']}: defaults not known for this version or provider"}
            c = {**c, **{k: v for k, v in got.items() if k in ("timeout", "retries", "words", "tknown")}}
            out.update({k: v for k, v in got.items() if k not in ("tknown",)})
        if c.get("tknown") is False:
            out["timeout_unknown"] = True
        spans = []
        if c.get("ctor"):
            spans = _ctor_spans(self.root, self.files(lang), f, c["ctor"], lang)
        tk, rk = c.get("tkey"), c.get("rkey")
        if c.get("per_call") or not spans:
            call = win
            fn = _func(ls, line - 1, lang)
            if tk and fn and not re.search(tk, win):
                call = "\n".join(ls[fn[0]:line - 1]) + "\n" + win      # options built above the call in its function
            if tk:
                hit, on, val = _scaled(_opt_value(call, tk, lang), c)
                if hit and _signal_only(call, tk, "\n".join(ls[fn[0]:line]) if fn else call):
                    hit = False     # the caller's cancel signal, with no timer on it: nothing bounds the wait
                if hit:
                    hit, on, val = self._named(ls, call, tk, lang, c, (hit, on, val))
                    out.update(timeout=val if on else None, timeout_from=f"the call ({f}:{line})", timeout_set=on)
            if rk:
                r = self._retry_opt(call, rk, c, ls, lang)
                if r is not None:
                    out.update(retries=r, retries_from=f"the call ({f}:{line})")
        m = re.search(r"(\w+)\([^()]*?(?:\([^()]*\)[^()]*?)*,\s*&?(?:self\.)?(\w*(?:TIMEOUT|[Tt]imeout)\w*)\s*[,)]", win)
        if s.get("how") == "http" and m and not out.get("timeout_set"):
            # the request goes through a helper that is handed a timeout: the helper applies it to the request
            out.update(timeout=None, timeout_set=True, timeout_from=f"a timeout ({m.group(2)}) handed to {m.group(1)}() ({f}:{line})")
        if spans and "timeout_set" not in out:
            vals = []
            for g, n, sp in spans:
                hit, on, val = _scaled(_opt_value(sp, tk, lang), c) if tk else (False, False, None)
                vals.append(((hit, on, val), self._retry_opt(sp, rk, c, _lines(self.root, g), lang) if rk else None, f"{g}:{n}"))
            kinds = {(h, o, v) for (h, o, v), _, _ in vals}
            if len(kinds) > 1:
                out["several"] = len(vals)       # clients built differently: the first one in the send's file, or not read
                if vals[0][2].split(":")[0] != f:
                    return {"not_read": f"{len(vals)} {cid} clients built differently", "id": cid}
            fn = _func(ls, line - 1, lang)
            mine = [i for i, v in enumerate(vals) if fn and v[2].rsplit(":", 1)[0] == f and fn[0] < int(v[2].rsplit(":", 1)[1]) <= line]
            pick = mine[-1] if mine else 0      # a client built in the send's own function, nearest above it
            (hit, on, val), r, at = vals[pick]
            if mine:
                out.pop("several", None)
            if hit:
                g, n = at.rsplit(":", 1)
                hit, on, val = self._named(_lines(self.root, g), spans[pick][2], tk, lang, c, (hit, on, val))
                out.update(timeout=val if on else None, timeout_from=f"the client ({at})", timeout_set=on)
            if r is not None:
                out.update(retries=r, retries_from=f"the client ({at})")
            out["client_at"] = at
            # a per-request override on the call itself (`timeout=` on create, `{ timeout }` options, with_options)
            win = _spread(ls, win + "\n" + _span(ls, line - 1, 25)) if lang == "python" else win
            if tk and re.search(tk, win) and cid not in ("go_openai",):
                hit, on, val = self._named(ls, win, tk, lang, c, _scaled(_opt_value(win, tk, lang), c))
                out.update(timeout=val if on else None, timeout_from=f"the call ({f}:{line})", timeout_set=on)
            if rk and re.search(rk, win):
                r = self._retry_opt(win, rk, c, ls, lang)
                if r is not None:
                    out.update(retries=r, retries_from=f"the call ({f}:{line})")
        if cid == "async_openai" and spans and not out.get("timeout_set"):
            return {"not_read": "the HTTP client is handed in from elsewhere", "id": cid}
        if c.get("ctx") and out["timeout"] is None and not out.get("timeout_set"):
            fn = _func(ls, line - 1, lang)
            body = "\n".join(ls[fn[0]:fn[1] + 1]) if fn else win
            if re.search(r"context\.With(?:Timeout|Deadline)\(", body):
                out.update(timeout_set=True, timeout=None, timeout_from="a context deadline in the function")
        if cid in ("go_openai", "net_http", "genai_go") and not out.get("timeout_set"):
            for g in {f, str(out.get("client_at") or f).split(":")[0]}:
                if re.search(CLIENT_TIMEOUT, "\n".join(_lines(self.root, g))):
                    out.update(timeout_set=True, timeout=None, timeout_from=f"an http.Client with a Timeout in {g}")
            ctext = "\n".join(_lines(self.root, str(out.get("client_at") or f).split(":")[0]))
            m = re.search(r"HTTPClient\s*[:=]\s*(?:[\w.]+\.)?(\w+)\(", ctext)
            v = re.search(r"HTTPClient\s*:\s*([a-z_]\w*)\s*,", ctext)       # `HTTPClient: httpClient,` set from a function above
            if not m and v:
                m = re.search(rf"\b{v.group(1)}\s*:?=\s*(?:[\w.]+\.)?(\w+)\(", ctext)
            if m and not out.get("timeout_set"):      # the client comes from a function: its body says
                body = self._def_body(m.group(1), lang)
                if body is not None and re.search(CLIENT_TIMEOUT, body):
                    out.update(timeout_set=True, timeout=None, timeout_from=f"the http.Client {m.group(1)}() returns")
                elif body is None:
                    return {"not_read": "the HTTP client comes from a function not read", "id": cid}
            m = re.search(r"HTTPClient\s*[:=]\s*([A-Za-z_][\w.]*)\s*$", "\n".join(_lines(self.root, str(out.get("client_at") or f).split(":")[0])), re.M)
            if m and not out.get("timeout_set") and m.group(1) not in ("nil",):
                return {"not_read": "the HTTP client is handed in from elsewhere", "id": cid}
        if cid == "net_http" and "timeout_set" not in out and re.search(r"\bhttp\.(?:Post|Get)\(|DefaultClient", win):
            out["timeout_from"] = "http.DefaultClient (no timeout)"
        fn = _func(ls, line - 1, lang)
        near = "\n".join(ls[max(fn[0] if fn else line - 15, line - 30):min(line + 8, fn[1] + 1 if fn else line + 3, len(ls))])
        m = _deadline(near, "\n".join(ls), lang)
        if m and not out.get("timeout_set"):      # a deadline wrapped around the call: it bounds the wait whatever the client's
            val = next((g for g in m.groups() if g), "")
            got = seconds(val, "typescript" if lang == "kotlin" else lang) if val else (True, None)
            named = _resolve(ls, val) if val and got[1] is None else None
            out.update(timeout=named[1] if named and named[0] == "num" else got[1] if got[0] else None, timeout_set=True,
                       timeout_from=f"a deadline around the call ({f})")
        if not out.get("timeout_set") and fn and lang == "rust":
            # the send sits in a future bound to a name (`let io = async { ... }`) that a deadline wraps further down
            # (`tokio::time::timeout(limit, io)`): the deadline bounds the send, whatever the client's
            fut = [(k, m.group(1)) for k in range(fn[0], line) for m in [re.match(r"\s*let\s+(?:mut\s+)?(\w+)\s*=\s*async\b", ls[k])] if m]
            for k, name in reversed(fut):
                if RM._func_end(ls, k, "go") >= line - 1 and re.search(rf"\btimeout\(\s*[^,()]+(?:\([^()]*\))?\s*,\s*{re.escape(name)}\b",
                                                                     "\n".join(ls[k:fn[1] + 1])):
                    out.update(timeout=None, timeout_set=True, timeout_from=f"a deadline around the future that sends ({f})")
                    break
        if not out.get("timeout_set") and cid in ("reqwest",):
            got = self._client_helper(ls, fn, line, lang)
            if got:
                out.update(timeout=got[1], timeout_set=True, timeout_from=f"the client {got[0]}() returns")
        if not out.get("timeout_set") and fn and lang in RM.HEADER:
            got = self._caller_deadline(f, fn, lang) or _handed_deadline(ls, fn)
            if got:
                out.update(timeout=None, timeout_set=True, timeout_from=got)
        if out.get("timeout_set"):
            out.pop("timeout_unknown", None)
        out["has_timeout"] = out["timeout"] is not None or bool(out.get("timeout_set"))
        return out

    def _retry_opt(self, span: str, rk: str, c: dict, ls: list[str], lang: str) -> int | None:
        """Retries the client's option sets in `span`: a number, or a constant named in capitals (`maxRetries:
        MODEL_CALL_MAX_RETRIES`) assigned a number in the file or, one value everywhere, in another file of the language."""
        m = re.search(rk + r"\s*\(?\s*(\d+)", span)
        if m:
            return _retries(m, c)
        m = re.search(rk + r"\s*\(?\s*([A-Z][A-Z0-9_]{2,})\b(?!\s*[.(\[])", span)
        if not m:
            return None
        got = _resolve(ls, m.group(1))
        if not got or got[0] != "num":
            key = ("const", m.group(1), lang)
            if key not in self._memo:
                dfn = re.compile(rf"^\s*(?:export\s+)?(?:const|let|var|val|(?:(?:public|private|static|final)\s+)+\w+)\s+"
                                 rf"{re.escape(m.group(1))}\s*(?::\s*\w+)?\s*=\s*({NUM})\s*;?\s*(?://.*)?$")
                vals = {d.group(1) for g in self.files(lang) if not TESTISH.search(g) for x in _lines(self.root, g) for d in [dfn.match(x)] if d}
                self._memo[key] = _number(vals.pop()) if len(vals) == 1 else None
            got = ("num", self._memo[key]) if self._memo[key] is not None else None
        if not got or got[1] is None:
            return None
        n = int(got[1])
        return max(n - 1, 0) if c.get("rattempts") else n

    def _named(self, ls, span: str, tk, lang, c, got: tuple) -> tuple:
        """A timeout written as a name (`timeout=self._timeout`, `timeout: CHAT_TIMEOUT_MS`): its value from the file, or
        no timeout when the name is None unless configured."""
        hit, on, val = got
        if not (hit and on and val is None and tk):
            return got
        m = re.search(tk, span)
        expr = re.split(r"[,)}\n]", span[m.end():], maxsplit=1)[0] if m else ""
        # a signal from a timer helper given the value (`withTimeout(CHAT_TIMEOUT_MS, signal)`, `AbortSignal.timeout(MS)`)
        h = re.match(r"\s*[\w.]*(?:[Tt]imeout|[Dd]eadline)\w*\(\s*([\w.]+)\s*$", expr)
        expr = h.group(1) if h else expr
        r = _resolve(ls, expr)
        if r is None:
            return got
        if r[0] == "none":
            return True, False, None
        v = r[1] / 1000 if lang == "typescript" else r[1]
        return _scaled((True, True, v), c)

    def _java_built(self, lang: str) -> tuple | None:
        """(seconds, where) when every place the product code builds an OpenAI or Anthropic Java SDK client sets a read
        timeout whose value the file says (`Timeout.builder().read(Duration.ofMillis(readTimeout))`, the parameter passed
        as `DEFAULT_READ_TIMEOUT` by an overload); None otherwise."""
        key = ("java_built", lang)
        if key in self._files:
            return self._files[key]
        vals, where = [], ""
        for g in self.files(lang):
            ls = _lines(self.root, g)
            for k, x in enumerate(ls):
                if not JAVA_SDK_BUILD.search(x):
                    continue
                fn = _func(ls, k, lang)
                body = "\n".join(ls[fn[0]:fn[1] + 1]) if fn else ""
                m = re.search(r"\.(?:read|timeout)\(\s*Duration\.of(Millis|Seconds|Minutes)\(\s*([\w.]+)\s*\)", body)
                v = None
                if m:
                    raw = m.group(2)
                    n = _number(raw)
                    if n is None:
                        r = _resolve(ls, raw) or _resolve(ls, "DEFAULT_" + re.sub(r"(?<!^)(?=[A-Z])", "_", raw).upper())
                        n = r[1] if r and r[0] == "num" else None
                    if n is not None:
                        v = n * {"Millis": 0.001, "Seconds": 1, "Minutes": 60}[m.group(1)]
                if v is None:
                    self._files[key] = None
                    return None
                vals.append(v)
                where = where or f"{g}:{k + 1}"
        self._files[key] = (max(vals), where) if vals else None
        return self._files[key]

    def _client_helper(self, ls, fn, line: int, lang: str) -> tuple | None:
        """(name, seconds) when every HTTP client the send's function takes from a repository function comes from one whose
        body (or every client function it picks from) sets `.timeout(`: `local_client().post(url)`, `let http = ep.client();`."""
        if not fn:
            return None
        text = "\n".join(ls[fn[0] + 1:fn[1] + 1])
        calls = list(dict.fromkeys(CLIENT_FN.findall(text)))
        if not calls:
            return None
        vals = [v for c in calls for v in (self._timeout_body(c, lang, 0) or [False])]
        if any(v is False for v in vals):
            return None
        nums = [v for v in vals if isinstance(v, float)]
        return calls[0][1], (max(nums) if len(nums) == len(vals) else None)

    def _timeout_body(self, call: tuple, lang: str, depth: int) -> list:
        """For each definition of the client function a call names (a method for `x.client()`, a free function otherwise,
        in the module's file for `http::client()`): its timeout in seconds, True (set, value not read) or False (none); a
        function that only picks among client functions is read through them, one level."""
        lead, name = call
        module = lead.rstrip(":").split("::")[-1] if "::" in lead else ""
        hd = re.compile(rf"^\s*(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?fn\s+{re.escape(name)}\s*[(<]")
        out = []
        for g in self.files(lang):
            if module and module not in ("crate", "self", "super") and not re.search(rf"(^|/){re.escape(module)}(?:\.rs|/mod\.rs)$", g):
                continue
            gl = _lines(self.root, g)
            for i, x in enumerate(gl):
                if not hd.match(x) or (lead == ".") != bool(re.search(r"\bself\b", x)):
                    continue
                body = "\n".join(gl[i + 1:RM._func_end(gl, i, "go") + 1])
                m = re.search(r"\.timeout\(", body)
                if m:
                    ok, v = seconds(body[m.start():], lang)
                    out.append(float(v) if v is not None else True)
                    continue
                inner = [c for c in dict.fromkeys(CLIENT_FN.findall(body)) if c[1] != name]
                if depth < 1 and inner:
                    out += [v for c in inner for v in (self._timeout_body(c, lang, depth + 1) or [False])]
                else:
                    out.append(False)
        return out

    def _caller_deadline(self, f: str, fn, lang: str) -> str:
        """The function's every caller (one or more, up to `shown_caller_limit`) bounds the call with a deadline of its
        own: asyncio.wait_for / asyncio.timeout around it, a context with a timeout in the Go caller."""
        if lang == "go":
            got = self._go_deadline(f, fn)
            if got:
                return got
        if len(fn[2]) < 4:
            return ""
        calls = [(g, k) for g, k in RM._callers(self.root, self.files(lang), fn[2], lang, int(self.st.get("shown_caller_limit") or 8))
                 if not (g == f and fn[0] <= k <= fn[1])]
        if not calls:
            return ""
        for g, k in calls:
            gl = _lines(self.root, g)
            near = "\n".join(gl[max(k - 3, 0):k + 4])
            if _deadline(near, "\n".join(gl), lang):
                continue
            if lang == "go":
                up = _func(gl, k, lang)
                if up and re.search(r"context\.With(?:Timeout|Deadline)\(", "\n".join(gl[up[0]:k + 1])):
                    continue
            return ""
        return f"a deadline around every caller of {fn[2]}()"

    def _go_deadline(self, f: str, fn) -> str:
        """Where the Go request's context comes from, followed up the callers (`deadline_hops` away): set when every path that
        hands it on sets context.WithTimeout/WithDeadline (a runner that wraps each call in a deadline); '' when a path
        starts from context.Background()/TODO() or a request's own context, or a path is not read."""
        ls = _lines(self.root, f)
        body = "\n".join(ls[fn[0]:fn[1] + 1])
        m = re.search(r"NewRequestWithContext\(\s*(\w+)|\.\w+\(\s*(\w*[Cc]tx\w*)\s*,", body)
        if not m:
            return ""
        var = m.group(1) or m.group(2)
        idx = fn[0] + body[:m.start()].count("\n")
        got = self._go_walk(f, fn, idx, var, 0, set())
        if got and got <= {"bound"}:
            return f"a context deadline set on every path that calls {fn[2]}()"
        return ""

    def _go_walk(self, f: str, fn, idx: int, var: str, hop: int, seen: set) -> set:
        """Origins of context `var` used at line index idx of function fn: 'bound', 'none' or '?' (not read)."""
        o = _go_origin(_lines(self.root, f), fn, idx, var)
        if o != "param":
            return {o}
        if hop >= int(self.st.get("deadline_hops") or 8) or len(fn[2]) < 3:
            return {"?"}
        out: set = set()
        for g, k in _go_ctx_calls(self.root, self.files("go"), fn[2], int(self.st.get("wait_caller_limit") or 40)):
            if g == f and fn[0] <= k <= fn[1]:
                continue
            gl = _lines(self.root, g)
            up = _func(gl, k, "go")
            if not up:
                out.add("?")
                continue
            if up[2] == fn[2] or (g, up[0]) in seen:
                continue        # a layer of the same name (a retry or logging wrapper), or a path already read
            seen.add((g, up[0]))
            arg = re.search(rf"(?<![\w$]){re.escape(fn[2])}\s*\(\s*([^,)]+)", "\n".join(gl[k:k + 2]))
            a = arg.group(1).strip() if arg else ""
            if GO_NO_DEADLINE.match(a):
                out.add("none")
            elif re.fullmatch(r"\w+", a):
                out |= self._go_walk(g, up, k, a, hop + 1, seen)
            else:
                out.add("?")
        return out or {"?"}

    # --- the code's own retries -----------------------------------------------------------------------------------------
    def _def_body(self, name: str, lang: str) -> str | None:
        hd = re.compile(rf"^\s*(?:func\s+(?:\([^)]*\)\s*)?|def\s+|function\s+|(?:pub\s+)?fn\s+){re.escape(name)}\b")
        for g in self.files(lang):
            ls = _lines(self.root, g)
            for i, x in enumerate(ls):
                if hd.match(x):
                    return "\n".join(ls[i:RM._func_end(ls, i, "python" if lang == "python" else "go") + 1])
        return None

    def own_retry(self, f: str, idx: int, lang: str) -> dict | None:
        """The code's own retry around line index idx of file f: a retry decorator on its function, an enclosing loop that
        retries, or a retry helper the call is handed to. {file, line, what, attempts, backoff, catch} or None."""
        key = ("r", f, idx)
        if key in self._memo:
            return self._memo[key]
        ls = _lines(self.root, f)
        fn = _func(ls, idx, lang) if ls else None
        got = None
        if fn:
            got = self._loop(ls, fn, idx, lang, f) or self._helper(ls, fn, idx, lang, f) or self._decorator(ls, fn, lang, f)
        self._memo[key] = got
        return got

    def _decorator(self, ls, fn, lang, f):
        if lang != "python":
            return None
        i = fn[0]
        k = i - 1
        while k >= 0 and (ls[k].strip().startswith("@") or ls[k].strip().startswith(")") or ls[k].startswith((" ", "\t")) and not ls[k].strip().startswith("def")):
            if RETRY_DECOR.match(ls[k]):
                sp = _span(ls, k, 12)
                att = _num(re.search(r"stop_after_attempt\(\s*(\w+)", sp), ls) or _num(re.search(r"max_tries\s*=\s*(\w+)", sp), ls)
                tenacity = "tenacity" in "\n".join(ls[:60]) or re.search(r"stop_after|wait_\w+\(", sp)
                if re.search(r"wait_(?:exponential|random_exponential|random|incrementing)|backoff\.expo|expo\b", sp):
                    back = "growing"
                elif re.search(r"wait_fixed|backoff\.constant", sp):
                    back = "fixed"
                else:
                    back = "none" if tenacity or "on_exception" in sp else "unknown"
                if re.search(r"retry_if_exception_type\(|retry\s*=|giveup\s*=", sp) and not re.search(r"\(\s*Exception\s*\)", sp):
                    catch = "some"
                elif re.search(r"on_exception\(\s*[\w.]+\s*,\s*(?:Exception|BaseException)\b", sp) or tenacity:
                    catch = "all"
                else:
                    catch = "unknown"
                return {"file": f, "line": k + 1, "what": "decorator", "attempts": att, "backoff": back, "catch": catch,
                        "code": ls[k].strip()[:120]}
            k -= 1
        return None

    def _helper(self, ls, fn, idx, lang, f):
        lo = max(fn[0], idx - 15)
        for k in range(idx, lo - 1, -1):
            m = RETRY_CALL.search(ls[k])
            if not m or (k == fn[0]) or re.match(r"\s*(?:def|function|func|fn|async\s+def|export)\b", ls[k]):
                continue
            sp = _span(ls, k, idx - k + 30)
            if k != idx and sp.count("\n") < idx - k:
                continue        # the helper's call closes before the request: not around it
            name = re.split(r"[\[(<]", m.group(0))[0].strip().split(".")[-1]
            opts = sp + "\n" + "\n".join(ls[k:k + 3])
            att = _num(re.search(r"(?:retries|maxRetries|attempts|max_attempts|tries|maxAttempts)\s*[:=]\s*(\w+)", opts), ls)
            back = "growing" if re.search(r"(?i)factor|backoff|expo|minTimeout|jitter", opts) else "unknown"
            got = {"file": f, "line": k + 1, "what": f"helper {name}", "attempts": att, "backoff": back, "catch": "unknown",
                   "code": ls[k].strip()[:120], "helper": name}
            inner = self._helper_def(name, lang, 0)       # the repository's own helper: its loop says how it retries
            if inner and inner.get("no_retry"):
                continue
            if inner:
                got.update({x: inner[x] for x in ("backoff", "catch") if inner.get(x) != "unknown" or got[x] == "unknown"})
                got["attempts"] = got["attempts"] or inner.get("attempts")
                got["defined"] = f"{inner['file']}:{inner['line']}"
            return got
        return None

    def _helper_def(self, name: str, lang: str, depth: int) -> dict | None:
        """The retry loop inside a repository function named `name` (one more helper deep when it hands on to another)."""
        if depth > 1 or len(name) < 4:
            return None
        hd = re.compile(rf"^\s*(?:export\s+)?(?:pub\s+)?(?:async\s+)?(?:def|function|fn|func)\s+(?:\([^)]*\)\s*)?{re.escape(name)}\b|"
                        rf"^\s*(?:export\s+)?(?:const|let)\s+{re.escape(name)}\s*=")
        for g in self.files(lang):
            ls = _lines(self.root, g)
            for i, x in enumerate(ls):
                if not hd.match(x):
                    continue
                end = RM._func_end(ls, i, "python" if lang == "python" else "go")
                seen = any(RETRY_DECOR.match(y) for y in ls[max(0, i - 8):i])     # a retry decorator on it
                for k in range(i + 1, min(end + 1, i + 200)):
                    if re.match(r"\s*(?:for|while|loop)\b", ls[k]) and (RETRY_WORD.search("\n".join(ls[k:k + 2])) or SLEEP.search("\n".join(ls[k:end + 1]))):
                        got = self._loop(ls, (i, end, name), min(k + 1, end), lang, g, inside=True)
                        if got:
                            return got
                        seen = True
                    m = RETRY_CALL.search(ls[k])
                    if m:
                        n = re.split(r"[\[(<]", m.group(0))[0].strip().split(".")[-1]
                        if n != name:
                            got = self._helper_def(n, lang, depth + 1)
                            if got and not got.get("no_retry"):
                                return got
                        seen = True
                # the repository's own function with no retry loop and no retry call inside: named so, not a retry layer
                return None if seen else {"no_retry": True}
        return None

    def _loop(self, ls, fn, idx, lang, f, inside=False):
        ind = lambda x: len(x) - len(x.lstrip())   # noqa: E731
        for k in range(idx - 1, fn[0], -1):
            x = ls[k]
            if not re.match(r"\s*(?:for|while|loop)\b|.*\b(?:for|while)\s*\(", x):
                continue
            if lang == "python":
                if ind(x) >= ind(ls[idx]):
                    continue
                end = next((j - 1 for j in range(k + 1, fn[1] + 1) if ls[j].strip() and ind(ls[j]) <= ind(x)), fn[1])
            else:
                end = RM._func_end(ls, k, "go" if lang != "python" else lang)
            if end < idx and not inside:
                continue
            head = "\n".join(ls[k:k + 3])
            body = "\n".join(ls[k:end + 1])
            handles0 = bool(re.search(r"\b(?:except|catch|err\s*!=\s*nil|Err\()", body))
            if FALLBACK.search(x) and handles0 and not RETRY_WORD.search(x):
                # a failover chain (the next provider, model or key on failure) is not a retry of the same request: its
                # layers are different endpoints, not attempts that multiply. A loop over items that never stops at a
                # success is not a failover either. Either way, look further out.
                continue
            handles = bool(re.search(r"\b(?:except|catch|err\s*!=\s*nil|Err\()", body))
            counted = bool(re.search(r"range\(\s*\w+\s*\)|<=?\s*\w+\s*;", x))
            # a retry goes round again after a failure: a loop with no error handler re-asks for another reason (a
            # validation repair, a top-up) and is not a retry, whatever its counter is called
            tries = handles and (bool(RETRY_WORD.search(head)) and not _error_ends_loop(body) or _waits_after_error(body, counted))
            if WORKER_LOOP.search(x):
                continue        # a worker that runs until stopped (`while not self._stop.is_set()`), pausing after a failed pass
            if not tries or ITEM_LOOP.search(x) and not _attempt_var(x):
                continue        # not a retry: a loop over items goes on to the next one after a failure (a one-off
                                # re-run over the items that failed, `for page in retry_pages`, included)
            opened = "\n".join(ls[k + 1:idx])
            if lang == "rust":
                opened = re.sub(r"=>\s*\{", "", opened)      # a match arm, not a function
            if not inside and not NESTED_FN.search(opened) and _send_error_leaves(ls, idx, end, lang):
                continue        # the call's own error leaves the loop: it repeats for another reason (a tool loop's turns)
            if _adapts(body) or _reasks(body):
                continue        # re-sent only after changing the request (a refused parameter, a lower cap): not a retry
            att = _attempts(x, ls)
            sl = [m for m in SLEEP.finditer(body)]
            it = re.match(r"\s*(?:async\s+)?for\s+(\w+)\s+in\s+(?:[\w.]+\.)?(\w+)\s*\(", x)
            if lang == "python" and it and re.search(rf"^\s*(?:async\s+)?with\s+{re.escape(it.group(1))}\s*:", body, re.M):
                # tenacity's iterator (`for attempt in Retrying(...)` / a helper returning one): its policy says the wait
                pol = self._policy_text(it.group(2), x)
                back = "growing" if re.search(r"wait_(?:exponential|random_exponential|random|incrementing)|expo|jitter", pol) else \
                    "fixed" if re.search(r"wait_fixed", pol) else "unknown"
                catch = "some" if re.search(r"retry_if_exception_type\(|retry_if_not_exception|retry\s*=", pol) else "unknown"
                return {"file": f, "line": k + 1, "what": "tenacity attempts", "attempts": _num(re.search(r"stop_after_attempt\(\s*(\w+)", pol), ls),
                        "backoff": back, "catch": catch, "code": x.strip()[:120]}
            if not sl:
                back = "none"
            else:
                seg = "\n".join(body.splitlines()[max(0, body[:sl[0].start()].count("\n") - 3):body[:sl[0].start()].count("\n") + 2])
                arg = body[sl[0].end():sl[0].end() + 80].split(")")[0]
                if GROWS.search(seg) or GROWS.search(sl[0].group(0)):
                    back = "growing"
                elif re.match(r"\s*(?:" + NUM + r"|[A-Z][A-Z0-9_.]*)\s*(?:\*\s*(?:time\.\w+|1000|" + NUM + r"))?\s*$", arg) or "time.Duration(" in arg:
                    back = "fixed"
                else:
                    back = "unknown"
            catch = _catch(body, lang)
            return {"file": f, "line": k + 1, "what": "loop", "attempts": att, "backoff": back, "catch": catch, "code": x.strip()[:120]}
        return None

    def _policy_text(self, name: str, head: str) -> str:
        """The text of a tenacity policy: the loop head, the repository function `name` that builds it and the functions it
        calls with `**` (one level)."""
        out = head
        body = self._def_body(name, "python") if name not in ("Retrying", "AsyncRetrying") else None
        if body:
            out += "\n" + body
            for m in re.finditer(r"\*\*\s*(\w+)\(", body):
                b2 = self._def_body(m.group(1), "python")
                out += "\n" + (b2 or "")
        return out

    def chain(self, s: dict) -> list[dict]:
        """The code's own retries around the request, innermost first: around the send line, around the caller's line
        (a site reached through a wrapper), and around calls of the sending function up to `retry_hops` away."""
        lang = F._lang(s)
        v = s.get("via") or {}
        f, line = (v.get("file"), v.get("line")) if v.get("file") else (s.get("file"), s.get("line"))
        out = []
        r = self.own_retry(f, int(line or 1) - 1, lang)
        if r:
            out.append(r)
        if v.get("file"):
            r = self.own_retry(s.get("file"), int(s.get("line") or 1) - 1, lang)
            if r and r not in out:
                out.append(r)
        if lang not in RM.HEADER:
            return out
        if v.get("file"):
            f, line = s.get("file"), s.get("line")     # a site reached through a wrapper is one caller: its path goes up from there
        ls = _lines(self.root, f)
        fn = _func(ls, int(line or 1) - 1, lang)
        # retries multiply only along one call path: each caller extends its own path, and the path with the most retries
        # is the chain (a retry in one caller and another in a different caller are two paths, not one chain)
        todo, seen, hops = [(fn[2] if fn else "", 0, f, [])], set(), int(self.st.get("retry_hops") or 0)
        best: list = []
        while todo:
            name, hop, home, path = todo.pop(0)
            if not name or len(name) < 3 or name in seen or hop >= hops:
                continue
            seen.add(name)
            calls = RM._callers(self.root, self.files(lang), name, lang, int(self.st.get("shown_caller_limit") or 8))
            at_home = any(g == home for g, _ in calls)
            for g, k in calls:
                if g != home and _self_call(_lines(self.root, g), k, name) and (at_home or _own_method(_lines(self.root, g), name, lang)):
                    # `self.name(...)` from another file: a sibling class's method when that file defines its own `name`,
                    # or when the method's own file calls it (the class being followed is that one)
                    continue
                r = self.own_retry(g, k, lang)
                p2 = path
                if r and all((r["file"], r["line"]) != (x["file"], x["line"]) for x in out + path) and not self._same_layer(r, out + path):
                    p2 = path + [{**r, "around": f"{g}:{k + 1}", "hop": hop + 1}]
                if len(p2) > len(best):
                    best = p2
                gl = _lines(self.root, g)
                up = _func(gl, k, lang)
                if up:
                    todo.append((up[2], hop + 1, g, p2))
        return out + best

    def _same_layer(self, r: dict, out: list[dict]) -> bool:
        """A call of a retry helper whose own retry decorator is already in the chain: one layer, read twice."""
        if not r.get("helper"):
            return False
        if r.get("defined") in {f"{x.get('file')}:{x.get('line')}" for x in out}:
            return True         # the helper's own loop is already in the chain (the call of the function that holds it)
        for x in out:
            if x.get("what") == "decorator" and x.get("file"):
                ls = _lines(self.root, x["file"])
                if any(re.search(rf"\bdef\s+{re.escape(r['helper'])}\b", y) for y in ls[x["line"]:x["line"] + 15]):
                    return True
        return False

    # --- who waits ------------------------------------------------------------------------------------------------------
    def waits(self, s: dict) -> dict:
        """{how, file, line, function} when the send's function or a caller (up to `shown_hops` away) handles an HTTP request,
        a chat or bot message or writes a UI; {} when not seen."""
        lang = F._lang(s)
        v = s.get("via") or {}
        spots = [(s.get("file"), int(s.get("line") or 0))]
        if v.get("file"):
            spots.append((v.get("file"), int(v.get("line") or 0)))
        hops = int(self.st.get("wait_hops") or 4)
        for f, line in spots:
            ls = _lines(self.root, f)
            if not ls or not line:
                continue
            todo, seen = [(f, _func(ls, line - 1, lang), 0)], set()
            while todo:
                g, fn, hop = todo.pop(0)
                if not fn or (g, fn[0]) in seen:
                    continue
                seen.add((g, fn[0]))
                gl = _lines(self.root, g)
                how = _handler(gl, fn, lang, g) or ("http" if self.routed_handler(gl, fn, lang) else "")
                if how in ("", "chat") and self.st.get("cli_waits", True) and _cli(self.root, gl, fn, lang, g):
                    # a command-line tool: the person who ran it waits at the terminal for each reply, unless the path
                    # is a batch over a dataset that prints nothing per item (then it is not a wait on one reply)
                    if _batch(gl, fn) or _batch(ls, _func(ls, line - 1, lang)):
                        continue
                    how = "cli"
                if how:
                    return {"how": how, "file": g, "line": fn[0] + 1, "function": fn[2]}
                if hop >= hops or (lang not in RM.HEADER and lang not in ("java", "kotlin")) or len(fn[2]) < 3:
                    continue
                limit = int(self.st.get("wait_caller_limit") or 40) if len(fn[2]) >= 8 else int(self.st.get("shown_caller_limit") or 8)
                for h, k in _callers_of(self.root, self.files(lang), fn[2], lang, limit):
                    if TESTISH.search(h):
                        continue
                    if lang == "rust" and not RM.rust_visible(self.root, g, fn[0], h):
                        continue        # a same-named function this one's visibility does not reach: a neighbour
                    hl = _lines(self.root, h)
                    hf = _func(hl, k, lang)
                    if RM.detached(hl, k, lang, hf):
                        continue        # called from a spawned task nobody awaits: the handler does not wait on it
                    if hf is None and self.st.get("cli_waits", True) and _cli_module(self.root, hl, k, lang, h) \
                            and not _batch(ls, _func(ls, line - 1, lang)):
                        # called at module level of a command-line entry (`if __name__ == "__main__":`, a bin script)
                        return {"how": "cli", "file": h, "line": k + 1, "function": ""}
                    todo.append((h, hf, hop + 1))
        return {}


def _handed_deadline(ls: list[str], fn) -> str:
    """The send's function is handed, as a value, to a function of the same file that waits on what it yields under a
    deadline (`self._consume(iterator_factory=_factory)` whose loop is `await asyncio.wait_for(queue.get(), timeout=...)`):
    each chunk of the stream is bounded there."""
    if not fn or len(fn[2]) < 2:
        return ""
    use = re.compile(rf"(?:[(,]\s*|\w\s*=\s*){re.escape(fn[2])}\s*[,)]")
    for k, x in enumerate(ls):
        if fn[0] <= k <= fn[1] or not use.search(x):
            continue
        call = None
        for j in range(k, max(k - 6, -1), -1):      # the call it is an argument of, opened on this line or a few above
            call = re.findall(r"([A-Za-z_][\w]*)\s*\(", ls[j])
            if call:
                break
        for name in reversed(call or []):
            hd = re.compile(rf"^\s*(?:async\s+)?def\s+{re.escape(name)}\s*\(")
            i = next((i for i, y in enumerate(ls) if hd.match(y)), None)
            if i is not None and DEADLINE.search("\n".join(ls[i:RM._func_end(ls, i, "python") + 1])):
                return f"a deadline on each item in {name}(), which {fn[2]} is handed to"
    return ""


# a Go context with no deadline: a fresh one, or an incoming request's (a handler's context ends only when the client goes)
GO_NO_DEADLINE = re.compile(r"(?:context\.(?:Background|TODO)\(\)|[\w.]*\.Context\(\)|[\w.]*\.Request\.Context\(\))\s*$")
GO_DEADLINE = re.compile(r"context\.With(?:Timeout|Deadline)\(")


def _go_origin(ls: list[str], fn, idx: int, var: str) -> str:
    """Where context `var` used at line index idx of Go function fn comes from: 'bound' (a deadline set in the function
    before the use), 'none' (context.Background/TODO or a request's context), 'param' (the function's parameter, as is or
    wrapped by a helper that keeps its deadline: `ctx = telemetry.Start(ctx, ...)`), '?' (not read)."""
    if not fn:
        return "?"
    if GO_DEADLINE.search("\n".join(ls[fn[0]:idx + 1])):
        return "bound"
    for k in range(idx, fn[0], -1):
        m = re.match(rf"\s*(?:\w+\s*,\s*)*{re.escape(var)}\b(?:\s*,\s*\w+)*\s*:?=(?!=)\s*(.+)", ls[k])
        if not m:
            continue
        rhs = m.group(1).strip()
        if GO_NO_DEADLINE.match(rhs) or re.match(r"context\.(?:Background|TODO)\(\)", rhs):
            return "none"
        inner = re.search(r"\(\s*(\w+)\s*[,)]", rhs)
        if inner and inner.group(1) != var and re.search(r"(?i)ctx|context", inner.group(1)):
            var = inner.group(1)        # derived from another context: follow that one
            continue
        if inner and inner.group(1) == var:
            continue
        return "?"
    head = "\n".join(ls[fn[0]:min(fn[0] + 6, fn[1] + 1)]).split("{", 1)[0]
    return "param" if re.search(rf"\b{re.escape(var)}\s+context\.Context\b", head) else "?"


def _go_ctx_calls(root, files: list[str], name: str, limit: int) -> list[tuple[str, int]]:
    """(file, line index) of each Go call of `name` that hands on a context as its first argument; [] past `limit`."""
    pat = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(\s*(?:\w*[Cc]tx\w*|context\.\w+\(\)|[\w.]*\.Context\(\))\s*[,)]|"
                     rf"(?<![\w$]){re.escape(name)}\s*\(\s*$")
    hd = RM.HEADER["go"]
    hits = []
    for f in files:
        ls = _lines(root, f)
        for k, x in enumerate(ls):
            if pat.search(x) and not hd.match(x) and not re.match(r"\s*(?://|\w+\s*\([^)]*\)\s*\()", x):
                if x.rstrip().endswith("(") and not re.match(r"\s*(?:\w*[Cc]tx\w*|context\.)", ls[k + 1] if k + 1 < len(ls) else ""):
                    continue
                hits.append((f, k))
                if len(hits) > limit:
                    return []
    return hits


def _callers_of(root, files: list[str], name: str, lang: str, limit: int) -> list[tuple[str, int]]:
    """remedies' callers by name; for Java and Kotlin (no shared header) the calls `name(` outside a declaration line."""
    if lang in RM.HEADER:
        return RM._callers(root, files, name, lang, limit)
    pat = re.compile(rf"(?<![\w$])(?:\.|::)?{re.escape(name)}\s*\(")
    hits = []
    for f in files:
        for k, x in enumerate(_lines(root, f)):
            if pat.search(x) and not JAVA_HEADER.match(x) and not re.match(r"\s*(?://|\*|/\*)", x):
                hits.append((f, k))
                if len(hits) > limit:
                    return []
    return hits


def _self_call(ls: list[str], k: int, name: str) -> bool:
    return bool(re.search(rf"\b(?:self|this|cls)\s*\.\s*{re.escape(name)}\s*\(", ls[k] if 0 <= k < len(ls) else ""))


ABSTRACT_BODY = re.compile(r"(?:pass|\.\.\.|raise\s+NotImplementedError|throw\s+new\s+\w*Error)\b")


def _own_method(ls: list[str], name: str, lang: str) -> bool:
    """The file defines a concrete function `name`: not abstract (`@abstractmethod` above it, or a body of only `pass`, `...`,
    a docstring or `raise NotImplementedError`)."""
    hd = RM.HEADER.get(lang)
    if not hd:
        return False
    for i, x in enumerate(ls):
        m = hd.match(x)
        if not m or name not in m.groups():
            continue
        if any("abstract" in y for y in ls[max(i - 3, 0):i]):
            continue
        j = i
        while j < min(i + 10, len(ls) - 1) and not re.search(r"[:{]\s*(?:#.*)?$", ls[j]):
            j += 1      # a signature over several lines
        body = [y.strip() for y in ls[j + 1:j + 12] if y.strip() and not y.strip().startswith(("#", "//"))]
        body = [y for y in body if not y.startswith(('"', "'"))]
        if not body or ABSTRACT_BODY.match(body[0]):
            continue
        return True
    return False


def _handler(ls, fn, lang, file: str = "") -> str:
    i, end, name = fn
    if re.search(r"(^|/)route\.[jt]sx?$", file) and name in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return "http"       # a Next.js route handler
    if lang == "typescript" and _ipc(ls, i):
        return "desktop"
    above = ls[max(i - 12, 0):i]
    sig = "\n".join(ls[i:min(i + 6, end + 1)])
    route = RM.ROUTE_ABOVE.get(lang)
    if route and any(route.match(x) for x in above):
        return "http"
    if lang in ("java", "kotlin") and any(JAVA_ROUTE.match(x) for x in above):
        return "http"
    hs = RM.HANDLER_SIG.get(lang)
    if hs and hs.search(sig.split("{")[0] if lang != "python" else sig):
        return "http"
    bot = BOT.get(lang)
    if bot and (any(bot.search(x) for x in above[-4:]) or bot.search(ls[i])):
        return "chat"
    ui = RM.UI_WRITE.get(lang)
    if ui and ui.search("\n".join(ls[i:end + 1])):
        return "ui"
    return ""


# --- a command-line tool: the person who ran it waits at the terminal -------------------------------------------------
PY_CLI_LIB = re.compile(r"^\s*(?:import|from)\s+(?:click|typer|fire|cyclopts|rich_click|asyncclick)\b", re.M)
PY_CLI_DECOR = re.compile(r"^\s*@(?:click\.|typer\.|[\w.]+\.(?:command|group|callback)\b)")
PY_ARGS = re.compile(r"\bargparse\b|ArgumentParser\(|\bsys\.argv\b|__name__\s*==\s*['\"]__main__['\"]")
PY_MAIN_GUARD = re.compile(r"^if\s+__name__\s*==\s*['\"]__main__['\"]\s*:")
TS_CLI_LIB = re.compile(r"from\s+['\"](?:commander|yargs|cleye|meow|cac|citty|clipanion|@oclif/core|cmd-ts|sade)['\"]|"
                        r"require\(\s*['\"](?:commander|yargs|cleye|meow|cac|sade)['\"]\s*\)")
TS_ACTION = re.compile(r"\.action\(\s*(?:async\s*)?(?:\(|function\b|\w+\s*=>)")
GO_CLI = re.compile(r"\bcobra\.Command\b|\*cobra\.Command|\burfave/cli\b|\*cli\.Context\b|\bkingpin\.")
RS_CLI = re.compile(r"\bclap::|#\[derive\([^)]*\bParser\b|\bstructopt\b|\bargh::")
JAVA_MAIN = re.compile(r"\bstatic\s+(?:public\s+)?void\s+main\s*\(\s*(?:final\s+)?String|^\s*(?:suspend\s+)?fun\s+main\s*\(|"
                       r"@(?:CommandLine\.)?Command\b")
# a batch: a loop over a dataset or files of many items, with nothing printed per item
BATCH_LOOP = re.compile(r"^\s*(?:async\s+)?for\b.*(?:\bin\b|\bof\b|:=\s*range\b).*(?:load_dataset|read_csv|readlines|iterrows|itertuples|"
                        r"\bglob\b|listdir|scandir|os\.walk|rglob|\.jsonl|\.csv|dataset|\brows\b|\brecords\b|\bsamples\b|\bexamples\b|"
                        r"\bfiles\b|\bpaths\b|\bdocuments\b|\bdocs\b|\bbatch\w*\b|\bchunks\b|\bitems\b)", re.I)
PER_ITEM = re.compile(r"\bprint\(|console\.(?:log|info)\(|fmt\.Print|println!|print!|System\.out\.|\becho\b|"
                      r"\.write\(\s*['\"f]|rich\.|click\.echo|typer\.echo|stdout")


def _bin_sources(root) -> set:
    """The source paths (no extension) the package.json `bin` entries are built from: `./dist/cli.mjs` -> `cli` and
    `src/cli`; a package under packages/ keeps its folder."""
    import json
    out = set()
    pjs = ([Path(root) / "package.json"] + sorted(Path(root).glob("packages/*/package.json"))[:20]) if root is not None else []
    for pj in pjs:
        try:
            b = json.loads(pj.read_text()).get("bin")
        except (OSError, ValueError, AttributeError):
            continue
        base = pj.parent.relative_to(Path(root)).as_posix()
        base = "" if base == "." else base + "/"
        for v in ([b] if isinstance(b, str) else list(b.values()) if isinstance(b, dict) else []):
            if isinstance(v, str):
                x = re.sub(r"\.[cm]?[jt]sx?$", "", re.sub(r"^\./", "", v))
                x = re.sub(r"^(?:dist|out|build|lib|bin)/", "", x)
                out |= {base + x, base + "src/" + x}
    return out


_BIN: dict = {}
BUILT = re.compile(r"(^|/)(?:dist|out|build|bundle)/|\.min\.[cm]?js$|\.bundle\.[cm]?js$")


def _cli_file(root, ls: list[str], lang: str, file: str) -> bool:
    """The file is a command-line tool's entry: a node shebang, or the source a package.json `bin` entry is built from."""
    if lang not in ("typescript", "javascript") or BUILT.search(file):
        return False
    if ls and re.match(r"#!.*\bnode\b", ls[0]):
        return True
    key = str(root)
    if key not in _BIN:
        _BIN[key] = _bin_sources(root)
    return re.sub(r"\.[cm]?[jt]sx?$", "", file) in _BIN[key]


def _cli(root, ls: list[str], fn, lang: str, file: str) -> bool:
    """The function is a command-line entry point: a click/typer command, a `main` of a script that reads its arguments,
    a commander/yargs action or a function of a bin entry file, a cobra command, a clap/`main.rs` main, a Java/Kotlin main."""
    i, end, name = fn
    above = ls[max(i - 6, 0):i]
    head = "\n".join(ls[i:min(i + 4, end + 1)])
    text = "\n".join(ls)
    if lang == "python":
        if PY_CLI_LIB.search(text) and any(PY_CLI_DECOR.match(x) for x in above):
            return True
        return name == "main" and bool(PY_ARGS.search(text))
    if lang in ("typescript", "javascript"):
        return _cli_file(root, ls, lang, file) or bool(TS_CLI_LIB.search(text)) and any(TS_ACTION.search(x) for x in ls[max(i - 2, 0):i + 1])
    if lang == "go":
        body = "\n".join(ls[i:end + 1])
        return name == "main" and any(re.match(r"package\s+main\b", x) for x in ls[:40]) or bool(GO_CLI.search(head)) \
            or bool(re.search(r"\bRunE?\s*:\s*func\s*\(", body))
    if lang == "rust":
        return name == "main" and (bool(re.search(r"(^|/)src/(main\.rs|bin/)", file)) or bool(RS_CLI.search(text)))
    if lang in ("java", "kotlin"):
        return bool(JAVA_MAIN.search(head)) or any(re.search(r"@(?:CommandLine\.)?Command\b", x) for x in above)
    return False


def _cli_module(root, ls: list[str], k: int, lang: str, file: str) -> bool:
    """A call at module level of a command-line entry: under `if __name__ == "__main__":`, or in a bin entry file."""
    if lang == "python":
        for j in range(min(k, len(ls) - 1), -1, -1):
            if ls[j].strip() and not ls[j][:1].isspace():
                return bool(PY_MAIN_GUARD.match(ls[j]))
        return False
    return _cli_file(root, ls, lang, file)


def _batch(ls: list[str], fn) -> bool:
    """The function loops over a dataset or a set of files and prints nothing in the loop: a batch, nobody waits on one
    reply. Only a clear case counts (when unsure, a person waits)."""
    if not fn:
        return False
    i, end, _ = fn
    for j in range(i, min(end + 1, len(ls))):
        if not BATCH_LOOP.match(ls[j]):
            continue
        ind = len(ls[j]) - len(ls[j].lstrip())
        body = []
        for x in ls[j + 1:min(end + 1, j + 40)]:
            if x.strip() and len(x) - len(x.lstrip()) <= ind and not x.lstrip().startswith(("}", ")")):
                break
            body.append(x)
        if body and not PER_ITEM.search("\n".join(body)):
            return True
    return False


def _num(m, ls) -> int | None:
    if not m:
        return None
    v = m.group(1)
    if v.isdigit():
        return int(v)
    for x in ls:        # a name: its constant in the file (top level, or declared const / final / in capitals)
        k = re.search(rf"\b{re.escape(v)}\b\s*(?::\s*\w+\s*)?[:=]\s*(\d+)\b", x)
        if k and (not x[:1].isspace() or v.isupper() or re.match(r"\s*(?:const|final|static|private\s+static|val)\b", x)):
            return int(k.group(1))
    return None


def _attempts(header: str, ls) -> int | None:
    m = re.search(r"range\(\s*(?:\d+\s*,\s*)?(\w+)\s*(?:\+\s*1)?\s*\)", header)
    if m:
        n = _num(m, ls)
        return n + (1 if n is not None and "+ 1" in header or n is not None and "+1" in header else 0) if n is not None else None
    m = re.search(r"<=\s*(\w+)", header)
    if m:
        n = _num(m, ls)
        return n + 1 if n is not None else None
    m = re.search(r"<\s*(\w+)", header)
    if m:
        return _num(m, ls)
    m = re.search(r"(\w+)\s*-->?\s*0|(\w+)\s*>\s*0", header)
    if m:
        return _num(re.search(r"(\w+)", m.group(1) or m.group(2)), ls)
    return None


ADAPT = re.compile(r"(?i)\badapt\w*\(|refused\w*|rejected\w*\(|unsupported\w*\(|fallback_cap|ceiling|"
                   r"prompt_?too_?long|too_?long\w*\(|context_?(length|window)_?exceed|compact\w*\(")


def _adapts(body: str) -> bool:
    """The loop's error handler re-raises unless the error names a refused part of the request, which it then changes
    (drops a parameter, lowers a cap): the request goes again changed, once per refusal, not as a retry."""
    m = re.search(r"\b(?:except\b[^\n]*:|catch\s*(?:\([^)]*\))?\s*\{)", body)
    if not m:
        return False
    handler = "\n".join(x for x in body[m.end():].split("\n") if not re.match(r"\s*(?:except\b|\}?\s*catch\b)", x))
    handler = re.sub(r"(?m)^\s*(?:#|//).*$|[\"'][^\"'\n]*[\"']", "", handler)      # comments and messages say nothing
    return bool(ADAPT.search(handler)) and bool(re.search(r"\b(?:raise|throw)\b", handler))


REASK_ERRORS = re.compile(r"ValidationError|JSONDecodeError|ParseError|ZodError|SchemaError|DecodeError|OutputParserException")


def _reasks(body: str) -> bool:
    """Every error the loop goes round again on is a reply that failed to parse or validate: it asks again for a better
    reply (a re-ask), it does not retry a failed request. A handler that leaves the loop (raise / throw / return at its
    own level) sends no request again, whatever it catches."""
    ls = body.splitlines()
    heads = []
    exc = [len(x) - len(x.lstrip()) for x in ls if re.match(r"\s*except\b", x)]
    for i, x in enumerate(ls):
        if exc and re.match(r"\s*except\b", x) and len(x) - len(x.lstrip()) > min(exc):
            continue        # a handler nested in a handler (a parse tried inside the error path)
        m = re.search(r"\bexcept\s*\(?([^:)]*)\)?\s*(?:as\s+\w+)?\s*:", x)
        # a handler that raises or returns sends nothing again; one that breaks out does, only on a branch that continues
        if m and not _handler_leaves(ls, i) and (not _handler_breaks(ls, i) or _handler_continues(ls, i)):
            heads.append(m.group(1))
    return bool(heads) and all(h.strip() and all(REASK_ERRORS.search(t) for t in h.split(",") if t.strip()) for h in heads)


def _handler_block(ls: list[str], i: int) -> tuple[list[str], list[str]]:
    """(the lines of the error handler starting at line i, those at its own level)."""
    nxt = [y for y in ls[i + 1:i + 30] if y.strip() and not y.strip().startswith(("#", "//"))]
    if not nxt:
        return [], []
    ind = len(nxt[0]) - len(nxt[0].lstrip())
    block, level = [], []
    for y in nxt:
        if len(y) - len(y.lstrip()) < ind:
            break
        block.append(y)
        if len(y) - len(y.lstrip()) == ind:
            level.append(y)
    return block, level


def _handler_leaves(ls: list[str], i: int) -> bool:
    """The error handler starting at line i leaves the loop: a raise / throw / return at the handler's own level."""
    return any(re.match(r"\s*(?:raise|throw|return)\b", y) for y in _handler_block(ls, i)[1])


def _handler_breaks(ls: list[str], i: int) -> bool:
    return any(re.match(r"\s*break\b", y) for y in _handler_block(ls, i)[1])


def _handler_continues(ls: list[str], i: int) -> bool:
    """The error handler starting at line i goes round again on some branch (a `continue` in it)."""
    return any(re.search(r"\bcontinue\b", y) for y in _handler_block(ls, i)[0])


def _error_ends_loop(body: str) -> bool:
    """Every error handler in the loop leaves it (break / raise / throw / return at the handler's own level, not under an
    `if`): the loop repeats for another reason (a top-up or a quality pass), not on a failure."""
    ls = body.splitlines()
    ends = []
    for i, x in enumerate(ls):
        if not re.search(r"\b(?:except|catch)\b|(?<![\w.])(?:err|\w*Err)\s*!=\s*nil|Err\(", x):
            continue
        one = re.search(r"\bcatch\b[^{\n]*\{\s*([^}\n]*)\}", x)
        if one:         # `catch { break; }` written on one line
            ends.append(bool(re.match(r"\s*(?:break|raise|throw|return)\b", one.group(1))) and "continue" not in one.group(1))
            continue
        nxt = [y for y in ls[i + 1:i + 8] if y.strip() and not y.strip().startswith(("#", "//"))]
        if not nxt:
            continue
        ind = len(nxt[0]) - len(nxt[0].lstrip())
        level = [y for y in nxt if len(y) - len(y.lstrip()) == ind]
        ends.append(any(re.match(r"\s*(?:break|raise|throw|return)\b", y) for y in level)
                    and not any(re.search(r"\bcontinue\b", y) for y in level))
    return bool(ends) and all(ends)


# a loop over a collection's items (`for x in items`, Go `for _, x := range items`, `for (const x of items)`), not a count
ITEM_LOOP = re.compile(r"\bfor\s+\w+\s+in\s+(?!range\b|\d|0\s*\.\.)|\bfor\s+\w+\s*,\s*\w+\s*:?=\s*range\s+(?!\d)|"
                       r"\bfor\s*\(\s*(?:const|let|var)\s+[\w{}\[\], ]+\s+of\s+")


def _attempt_var(head: str) -> bool:
    """The loop's own variable counts attempts (`for attempt in attempts`), not items of a collection named for a retry."""
    m = re.match(r"\s*(?:async\s+)?for\s*\(?\s*(?:(?:const|let|var)\s+)?(\w+)", head)
    return bool(m and RETRY_WORD.search(m.group(1)))


# a function opened inside the loop before the call (a Go closure run in place, a JS callback, a Python def): its return
# leaves that function, not the loop
NESTED_FN = re.compile(r"\bfunc\s*\(|=>\s*\{|\bfunction\b|^\s*(?:async\s+)?def\s|\blambda\b|\|[\w\s,:&]*\|\s*\{", re.M)


def _send_error_leaves(ls: list[str], idx: int, end: int, lang: str) -> bool:
    """The error check right after the call at line index idx (Go `if err != nil`, Rust `Err(`; a Python except or JS catch
    closing the try that holds the call) leaves the loop and never goes round (return / raise / throw, no `continue`)."""
    ind = lambda x: len(x) - len(x.lstrip())   # noqa: E731
    check = r"Err\("
    if lang == "rust":
        # `call(...).await?`: the call's error is handed up with `?` and leaves the loop
        for j in range(idx, min(end, idx + 25) + 1):
            x = re.sub(r"//.*", "", ls[j]) if j < len(ls) else ""
            if re.search(r"(?:\)|\bawait)\s*\?", x):
                return True
            if re.search(r";\s*$|^\s*\}", x) and j > idx:
                break
    if lang == "go":
        # the error the call itself returns: the last name it assigns (`resp, err := c.Do(req)`); none, no check of it
        m = re.match(r"\s*(?:[\w.]+\s*,\s*)*(\w+)\s*:?=", ls[idx] if idx < len(ls) else "")
        if not m or not re.search(r"(?i)err", m.group(1)):
            return False
        check = rf"(?<![\w.]){re.escape(m.group(1))}\s*!=\s*nil"
    for j in range(idx + 1, min(end, idx + 40) + 1):
        x = ls[j] if j < len(ls) else ""
        if lang in ("go", "rust"):
            if j > idx + 12:
                return False
            if re.search(check, x):
                return _handler_leaves(ls, j) and not _handler_continues(ls, j)
        elif re.match(r"\s*(?:except\b|\}?\s*catch\b)", x) and ind(x) < ind(ls[idx]):
            # every handler of that try leaves: one that goes round (`except RateLimitError: raise` beside
            # `except Exception: retry`) makes the loop a retry
            hs = [k for k in range(j, min(end, j + 60) + 1) if k < len(ls) and ind(ls[k]) == ind(x)
                  and re.match(r"\s*(?:except\b|\}?\s*catch\b)", ls[k])]
            stop = next((k for k in range(j + 1, min(end, j + 60) + 1) if k < len(ls) and ls[k].strip()
                         and ind(ls[k]) <= ind(x) and not re.match(r"\s*(?:except\b|\}?\s*catch\b|else\b|finally\b|\})", ls[k])), None)
            hs = [k for k in hs if stop is None or k < stop]
            return all(_handler_leaves(ls, k) and not _handler_continues(ls, k) for k in hs)
    return False


def _waits_after_error(body: str, counted: bool) -> bool:
    """The loop goes round again after an error: a sleep (or, in a counted loop, a `continue`) within a few lines of an
    error handler. A loop that sleeps elsewhere paces its work; it does not retry."""
    ls = body.splitlines()
    for i, x in enumerate(ls):
        if re.search(r"\b(?:except|catch)\b|(?<![\w.])(?:err|\w*Err)\s*!=\s*nil|Err\(", x):
            near = "\n".join(ls[i:i + 8])
            if SLEEP.search(near) or counted and re.search(r"\bcontinue\b", near):
                return True
    return False


def _catch(body: str, lang: str) -> str:
    """'all' when the retried errors are not told apart (a bare or catch-all handler with no check of the error's kind or
    status), 'some' when they are, 'unknown' otherwise."""
    if lang == "python":
        m = re.search(r"\bexcept\s*(?:\(?\s*(?:Exception|BaseException)\b[^:]*)?:|\bexcept\s*:", body)
        if not m:
            return "some" if re.search(r"\bexcept\s+\w", body) else "unknown"
    elif lang in ("go",):
        m = re.search(r"if\s+err\s*!=\s*nil\s*\{|if\s+err\s*==\s*nil\s*\{", body)
        if m and "== nil" in m.group(0):
            return "some" if CHECKS_KIND.search(body) else "all"
    elif lang == "rust":
        if re.search(r"Err\(\s*\w+\s*\)\s+if\b", body) or CHECKS_KIND.search(body):
            return "some"       # a match guard or a check of the error's kind decides what is retried
        m = re.search(r"Err\(\s*\w*\s*\)\s*=>|\.is_err\(\)|if\s+let\s+Err", body)
    elif lang in ("java", "kotlin"):
        m = re.search(r"catch\s*\(\s*(?:final\s+)?(?:Exception|Throwable|RuntimeException)\b|catch\s*\(\s*\w+\s*:\s*(?:Exception|Throwable)\)", body)
        if not m:
            return "some" if "catch" in body else "unknown"
    else:
        m = re.search(r"\bcatch\s*(?:\(\s*\w*\s*(?::\s*\w+)?\s*\))?\s*\{", body)
    if not m:
        return "unknown"
    after = body[m.end():m.end() + 500]
    if lang != "python":
        block = after.split("}")[0]
        th, other = re.search(r"\bthrow\b", block), re.search(r"\b(?:continue|break|return)\b", block) or SLEEP.search(block)
        if th and (other is None or th.start() < other.start()):
            return "some"       # the catch-all re-throws: only the errors caught before it are retried
    return "some" if CHECKS_KIND.search(after.split("\n\n")[0] if lang == "python" else after) else "all"


def _need_seconds(s: dict, st: dict) -> tuple[float, int, bool]:
    cap = s.get("cap") if isinstance(s.get("cap"), int) else None
    toks = cap or int(st.get("assumed_reply_tokens") or 1024)
    return toks / max(float(st.get("output_tokens_per_second") or 100), 1.0), toks, cap is not None


def candidates(sites: list[dict], st: dict, root) -> tuple[list[dict], dict]:
    """(candidates, coverage) for the timeout and retry rules over the requests (prompt sites and set-aside sites left out
    by the caller). Timeouts: one finding per send line (its callers are read for who waits). Retries: one per innermost
    own retry, with the longest chain of retries any path shows."""
    cover = {"sends": 0, "client_read": 0, "not_read": {}, "timeout_in_code": 0, "timeout_default": 0, "no_timeout": 0,
             "own_retries": 0, "who_waits_unknown": 0, "value_unknown": {}}
    if not st.get("timeouts", True) or root is None:
        return [], cover
    rd, out = Reader(root, st), []
    by_send: dict = {}
    retries: dict = {}
    covered: dict = {}      # innermost retry -> every send it goes round
    for s in sites:
        if TESTISH.search(str(s.get("file") or "")):
            cover["not_read"]["a test file"] = cover["not_read"].get("a test file", 0) + 1
            cover["sends"] += 1
            continue
        try:
            cl = rd.client(s)
        except Exception as e:      # noqa: BLE001 -- one request must not lose the others
            cl = {"not_read": f"reading stopped ({type(e).__name__})"}
        send = (cl.get("file") or (s.get("via") or s).get("file"), cl.get("line") or (s.get("via") or s).get("line"))
        by_send.setdefault(send, (cl, []))[1].append(s)
        try:
            chain = rd.chain(s)
        except Exception:       # noqa: BLE001
            chain = []
        if chain:
            k = (chain[0]["file"], chain[0]["line"])
            covered.setdefault(k, {})[send] = s.get("function") or ""
            if k not in retries or len(chain) > len(retries[k][1]):
                retries[k] = (s, chain, cl, send)
    for send, (cl, group) in by_send.items():
        s = group[0]
        cover["sends"] += 1
        if cl.get("not_read"):
            cover["not_read"][cl["not_read"]] = cover["not_read"].get(cl["not_read"], 0) + 1
            continue
        if cl.get("value_unknown") or cl.get("timeout_unknown"):
            # the client is known; its default timeout is not (version, provider or engine): counted, never flagged
            w = cl["value_unknown"] if isinstance(cl.get("value_unknown"), str) else f"{cl.get('words', cl.get('id'))}: default timeout not known"
            cover["value_unknown"][w] = cover["value_unknown"].get(w, 0) + 1
            continue
        cover["client_read"] += 1
        cover["timeout_in_code" if str(cl.get("timeout_from", "")).startswith(("the ", "a context", "an http", "a timeout", "a deadline")) else
              "no_timeout" if not cl.get("has_timeout") else "timeout_default"] += 1
        base, here = _base(s, send)
        caps = [x.get("cap") for x in group if isinstance(x.get("cap"), int)]
        need, toks, from_cap = _need_seconds({"cap": max(caps) if caps else None}, st)
        t = cl.get("timeout")
        if not cl.get("has_timeout"):
            out.append({**base, **here, "id": f"{s['id']}-timeout_none", "rule": "timeout_none",
                        "info": {"client": cl, "waits": _waits(rd, group)}})
        elif t is not None and not cl["stream"] and t < need and \
                not all(x.get("embedding") or x.get("api") == "embeddings" for x in group):   # embeddings send no long reply
            out.append({**base, **here, "id": f"{s['id']}-timeout_short", "rule": "timeout_short",
                        "info": {"client": cl, "need_s": round(need), "tokens": toks, "from_cap": from_cap}})
        elif t is not None and t > float(st.get("person_wait_seconds") or 120):
            # a long bound on one attempt where a person waits: the library's default, or one the code sets (a short
            # default times the SDK's retries is how the library is meant to be used, not a wait to fix). A reply streamed
            # under a timeout the code chose was sized on purpose; a library default still leaves a stall before the first
            # token unbounded for the person watching.
            explicit = cl.get("timeout_from") != "library default"
            # skipped when the person can stop it (the run's abort signal handed to the call: a stop button), or, streamed,
            # when the timeout was chosen
            quiet = cl.get("stream") and (explicit or _cancellable(rd, send, page=True)) or _cancellable(rd, send)
            wait = {} if quiet else _waits(rd, group)
            if quiet:
                cover["streamed"] = cover.get("streamed", 0) + 1       # the person sees the reply arrive or can stop it
            elif wait:
                out.append({**base, **here, "id": f"{s['id']}-timeout_waiting", "rule": "timeout_waiting",
                            "info": {"client": cl, "waits": wait, "total_s": _total_wait(cl, rd, group),
                                     "explicit": cl.get("timeout_from") != "library default", **_bound_hints(rd, send, cl)}})
            else:
                cover["who_waits_unknown"] += 1
    for (f, line), (s, chain, cl, send) in retries.items():
        cover["own_retries"] += 1
        base, here = _base(s, send)
        inner = chain[0]
        at = {"file": f, "line": line, "symbol": here["symbol"], "function": here["function"]}
        reqs = [{"file": a, "line": b, "function": fn} for (a, b), fn in sorted((covered.get((f, line)) or {}).items(), key=lambda x: (str(x[0][0]), x[0][1] or 0))]
        many = {"requests": reqs} if len(reqs) > 1 else {}
        sdk = 0 if cl.get("not_read") else (cl.get("retries") or 0)
        if sdk > 0 or len(chain) > 1:
            p = _prod([x.get("attempts") for x in chain])
            out.append({**base, **at, "id": f"{s['id']}-retry_stacked", "rule": "retry_stacked",
                        "info": {"client": cl, "chain": chain, "attempts": (sdk + 1) * p if p else None, "client_attempts": sdk + 1,
                                 "send": f"{send[0]}:{send[1]}", **many}})
        bad = [] if inner.get("what") == "fallback loop" else [w for w, ok in (("no wait between attempts", inner["backoff"] == "none"),
                               ("a fixed wait between attempts", inner["backoff"] == "fixed"),
                               ("every error retried, 400s and invalid requests included", inner["catch"] == "all")) if ok]
        if bad:
            out.append({**base, **at, "id": f"{s['id']}-retry_unsafe", "rule": "retry_unsafe",
                        "info": {"client": cl, "chain": chain, "bad": bad, "send": f"{send[0]}:{send[1]}", **many}})
    return out, cover


def _total_wait(cl: dict, rd, group: list[dict]) -> float:
    """Seconds a person can wait before an error: the timeout per attempt times the client's attempts times the code's own
    retries around the call (when their counts are read)."""
    t = float(cl.get("timeout") or 0)
    n = (int(cl.get("retries") or 0) + 1)
    try:
        chain = rd.chain(group[0]) if group else []
    except Exception:       # noqa: BLE001
        chain = []
    p = _prod([x.get("attempts") for x in chain]) if chain else 1
    return t * n * (p or 1)


def _base(s: dict, send) -> tuple[dict, dict]:
    base = {k: s.get(k) for k in ("id", "symbol", "function", "api", "how", "provider", "model", "cap", "cap_key", "stream", "language",
                                  "role", "end_line", "code", "usage", "cache", "parts", "structured", "thinking", "form")}
    base.update(via=None, origins=None, ask=False)
    fn = (s.get("via") or {}).get("function") or s.get("function") or ""
    return base, {"file": send[0], "line": send[1], "symbol": fn, "function": fn}


def _cancellable(rd, send, page=False) -> bool:
    """The send's call (its line and the next 25) hands on an abort signal or a cancel token: a stop button can end it."""
    f, line = send
    ls = _lines(rd.root, f) if f else []
    win = "\n".join(ls[max(int(line or 1) - 1, 0):int(line or 1) + 25])
    # the caller's own signal handed on as is (`signal: params.signal`, `signal,`); one wrapped in a timer
    # (`signal: withTimeout(MS, signal)`) is the code's timeout, judged as such. The incoming HTTP request's own signal
    # (`abortSignal: request.signal`) fires only when the page goes away: the person still waits on a hung provider.
    # A streamed reply shows progress, so there leaving the page (`page`) counts as a way to stop it.
    req = "" if page else r"(?![\w.?]*\b(?:req|request|raw)\??\.signal\b)"
    return bool(re.search(r"(?:^|[{,(]\s*)(?:signal|abortSignal|cancellation_?[Tt]oken|cancel_?token|CancellationToken)\b"
                          r"(?:\s*[,}]|\s*$|\s*[:=]\s*" + req + r"[\w.?]+\s*(?:[,)}]|$))", win, re.M))


# a model server on the person's own machine (Ollama, LM Studio, llama.cpp, a localhost URL): slow by nature
LOCAL_MODEL = re.compile(r"(?i)ollama|lm_?studio|llama[._-]?cpp|localhost|127\.0\.0\.1|:11434|:1234\b|/api/(?:chat|generate)\b")


def _bound_hints(rd, send, cl: dict) -> dict:
    """What says the long wait is chosen (worth.py ranks such a finding low): a timeout the code sets for a model on the
    person's own machine (`local_model`: a local server's address or name in the function's code, not its comments)."""
    f, line = send
    ls = _lines(rd.root, f) if f else []
    fn = _func(ls, int(line or 1) - 1, "python" if str(f).endswith(".py") else "go" if str(f).endswith(".go") else "typescript") if ls else None
    a, b = (fn[0], fn[1]) if fn else (max(int(line or 1) - 30, 0), int(line or 1) + 10)
    code, doc = [], False
    for x in ls[a:b + 1]:
        t = x.strip()
        q = t.count('"""') + t.count("\'\'\'")
        if doc or q:
            doc = doc != (q % 2 == 1)
            continue
        if not t.startswith(("#", "//", "*", "/*")):
            code.append(x)
    if cl.get("timeout_from") != "library default" and LOCAL_MODEL.search("\n".join(code)):
        return {"local_model": True}
    return {}


def _waits(rd, group: list[dict]) -> dict:
    for x in group:
        w = rd.waits(x)
        if w:
            return w
    return {}


def _prod(xs) -> int | None:
    n = 1
    for x in xs:
        if not isinstance(x, int) or x <= 0:
            return None
        n *= x
    return n


def coverage_words(cover: dict) -> str:
    """One compact line: model calls whose timeout and retries were read, and those that were not, with why."""
    if not cover.get("sends"):
        return ""
    nr = cover.get("not_read") or {}
    why = "; ".join(f"{n} {w}" for w, n in sorted(nr.items(), key=lambda x: -x[1])[:3])
    vu = cover.get("value_unknown") or {}
    unk = "; ".join(f"{n} {w}" for w, n in sorted(vu.items(), key=lambda x: -x[1])[:2])
    return (f"Timeouts and retries: {cover['client_read']} of {cover['sends']} model-call send lines read "
            f"({cover['timeout_in_code']} timeout set in code, {cover['timeout_default']} library default, {cover['no_timeout']} none; "
            f"{cover['own_retries']} own retries found)"
            + (f"; client read, default timeout not known: {unk}" if unk else "") + (f"; not read: {why}" if why else "")
            + (f"; {cover['who_waits_unknown']} with a long default where it is not known whether a person waits" if cover.get("who_waits_unknown") else ""))


# --- the finding ------------------------------------------------------------------------------------------------------

def _fmt(sec) -> str:
    if sec is None:
        return "none"
    return f"{sec / 60:g} min" if sec >= 120 and sec % 60 == 0 else f"{sec:g} s"


def finding(kind, c: dict, st: dict, root) -> dict:
    from .. import finding as mk, outcome
    rule, info = c["rule"], c.get("info") or {}
    cl = info.get("client") or {}
    site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
    who = info.get("waits") or {}
    whow = {"http": "an HTTP handler", "chat": "a chat or bot handler", "ui": "a UI", "cli": "a command-line tool, at the terminal",
            "desktop": "a desktop app's command"}.get(who.get("how"), "")
    waits = f" A person waits on it: {whow} ({who.get('file')}:{who.get('line')} {who.get('function')})." if who else ""
    sev = "medium"
    if rule == "timeout_none":
        title = f"No timeout on a model call: {cl.get('words', '').split(' (')[0]} {'with the timeout set to None' if cl.get('timeout_from', '').startswith('the ') else 'sets none'}"
        summary = (f"{c.get('function') or 'The function'} sends the request through {cl.get('words')}; nothing bounds how long it "
                   f"waits ({cl.get('timeout_from')}). A provider or connection that stalls holds the call, and its worker, for good."
                   + waits)
        next_step = "set a timeout on the client (connect and read), or a deadline on the call"
    elif rule == "timeout_waiting":
        total = info.get("total_s")
        if info.get("explicit"):
            title = f"Timeout of {_fmt(cl.get('timeout'))} on a model call a person waits on"
            summary = (f"The request waits up to {_fmt(cl.get('timeout'))} per attempt ({cl.get('timeout_from')})"
                       + (f", about {_fmt(total)} with its attempts" if total and total > (cl.get("timeout") or 0) else "")
                       + " before any error, and the reply is not streamed." + waits)
        else:
            title = f"Default {_fmt(cl.get('timeout'))} timeout on a model call a person waits on"
            summary = (f"The request uses {cl.get('words')}; the code sets no timeout of its own, so the person waits up to "
                       f"{_fmt(cl.get('timeout'))} per attempt" + (f", {(cl.get('retries') or 0) + 1} attempts" if cl.get("retries") else "")
                       + f" before any error." + waits)
        sev = "low"
        next_step = f"set a timeout that matches how long the person will wait (`person_wait_seconds` {st.get('person_wait_seconds')})"
    elif rule == "timeout_short":
        title = f"Timeout {_fmt(cl.get('timeout'))} is below what a long reply takes (about {info['need_s']} s for {info['tokens']:,} tokens)"
        summary = (f"The request waits at most {_fmt(cl.get('timeout'))} ({cl.get('timeout_from')}) for a reply that is not streamed; "
                   f"{'its output limit' if info.get('from_cap') else 'an assumed reply'} of {info['tokens']:,} tokens takes about "
                   f"{info['need_s']} s at {st.get('output_tokens_per_second')} tokens/s, so long replies time out"
                   + (" and are retried, billed each time." if cl.get("retries") else "."))
        next_step = "raise the read timeout, or stream the reply so the timeout applies between chunks"
    elif rule == "retry_stacked":
        chain = info.get("chain") or []
        n = info.get("attempts")
        parts = [f"{x.get('attempts') or 'N'} ({x['what']} at {x['file']}:{x['line']})" for x in chain]
        if info.get("client_attempts", 1) > 1:
            parts.append(f"{info['client_attempts']} ({cl.get('words', '').split(' (')[0]}, {cl.get('retries_from')})")
        t = cl.get("timeout")
        worst = f"; worst case about {_fmt(n * t)} of waiting before the error, not counting sleeps" if n and t else ""
        title = (f"Retries multiplied: up to {n} attempts per model call" if n else
                 "Retries multiplied: " + " x ".join([f"{x['what'].split(' ')[0]} retries" for x in chain]
                                                     + ([f"the client's {info['client_attempts']} attempts"] if info.get("client_attempts", 1) > 1 else []))
                 + " per model call")
        summary = (f"Attempts multiply: {' x '.join(parts)}" + (f" = {n}" if n else "") + worst + ". A call that keeps failing waits "
                   f"and is billed that many times; a rate limit is made worse.")
        sev = "medium" if (n or 9) >= 9 else "low"
        next_step = "keep one retry layer: max_retries=0 on the client inside the code's own retry, or drop the code's retry"
    else:
        inner = (info.get("chain") or [{}])[0]
        bad = info.get("bad") or []
        title = f"Retry {' and '.join(b.split(',')[0] for b in bad)} around a model call"
        summary = (f"The {inner.get('what')} at {inner.get('file')}:{inner.get('line')} retries the request with "
                   + "; ".join(bad) + ". Retrying a 400 or an over-long context repeats a call that cannot succeed; retrying a 429 "
                   "with no backoff keeps the limit hit.")
        sev = "medium" if "every error retried, 400s and invalid requests included" in bad and inner.get("backoff") in ("none", "fixed") else "low"
        next_step = "retry only 429, 5xx, overloaded and timeouts, with jittered exponential backoff that honours retry-after"
    o = outcome(kind.name, "not_judged", f"llm.{rule}_flag_only", source="claimed",
                evidence={"client": cl.get("id"), "timeout": cl.get("timeout"), "timeout_from": cl.get("timeout_from") or "",
                          "retries": cl.get("retries"), "attempts": info.get("attempts")}, next_step=next_step)
    from . import AREA, EVIDENCE
    extra = {"llm": {"rule": rule, "api": c.get("api"), "how": c.get("how"), "provider": c.get("provider"), "model": c.get("model"),
                     "language": c.get("language"), "cap": c.get("cap"), "client": {k: v for k, v in cl.items() if k != "not_read"},
                     **{k: v for k, v in info.items() if k != "client"}},
             "rule": rule, "tags": {"area": AREA, "rule": TAGS[rule][0], "impact": TAGS[rule][1], "evidence": EVIDENCE}}
    fix = RM.as_fix(options(c, st))
    return mk(kind.name, id=c["id"], title=title, site=site, outcome=o, harm="correctness", severity=sev, confidence="medium",
              summary=summary, fix=fix, extra=extra)


# --- fix options ------------------------------------------------------------------------------------------------------

SET_TIMEOUT = {
    "openai_py": ("client = OpenAI()", "client = OpenAI(timeout=httpx.Timeout(120.0, connect=10.0))"),
    "anthropic_py": ("client = Anthropic()", "client = Anthropic(timeout=httpx.Timeout(120.0, connect=10.0))"),
    "langchain_openai": ("llm = ChatOpenAI(model=...)", "llm = ChatOpenAI(model=..., timeout=120)"),
    "langchain_anthropic": ("llm = ChatAnthropic(model=...)", "llm = ChatAnthropic(model=..., timeout=120)"),
    "genai_py": ("client = genai.Client()", "client = genai.Client(http_options=types.HttpOptions(timeout=120_000))  # milliseconds"),
    "bedrock_py": ('boto3.client("bedrock-runtime")',
                   'boto3.client("bedrock-runtime", config=Config(read_timeout=300, connect_timeout=10, retries={"max_attempts": 3, "mode": "standard"}))'),
    "requests": ("requests.post(url, json=body)", "requests.post(url, json=body, timeout=(10, 120))  # (connect, read)"),
    "httpx": ("httpx.post(url, json=body)", "httpx.post(url, json=body, timeout=httpx.Timeout(10.0, read=120.0))"),
    "urllib": ("urlopen(req)", "urlopen(req, timeout=120)"),
    "aiohttp": ("aiohttp.ClientSession()", "aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180, sock_read=120))"),
    "litellm": ("completion(model=..., messages=...)", "completion(model=..., messages=..., timeout=120)"),
    "openai_ts": ("new OpenAI()", "new OpenAI({ timeout: 120_000 })"),
    "anthropic_ts": ("new Anthropic()", "new Anthropic({ timeout: 120_000 })"),
    "vercel_ai": ("generateText({ model, prompt })", "generateText({ model, prompt, abortSignal: AbortSignal.timeout(120_000) })"),
    "axios": ("axios.post(url, body)", "axios.post(url, body, { timeout: 120_000 })"),
    "fetch": ("fetch(url, { method: 'POST', body })", "fetch(url, { method: 'POST', body, signal: AbortSignal.timeout(120_000) })"),
    "go_openai": ("client := openai.NewClient(key)",
                  "cfg := openai.DefaultConfig(key)\ncfg.HTTPClient = &http.Client{Timeout: 2 * time.Minute}\nclient := openai.NewClientWithConfig(cfg)"),
    "openai_go": ("client.Chat.Completions.New(ctx, params)",
                  "ctx, cancel := context.WithTimeout(ctx, 2*time.Minute)\ndefer cancel()\nclient.Chat.Completions.New(ctx, params)"),
    "anthropic_go": ("client.Messages.New(ctx, params)",
                     "client.Messages.New(ctx, params, option.WithRequestTimeout(2*time.Minute))"),
    "net_http": ("client := &http.Client{}", "client := &http.Client{Timeout: 2 * time.Minute}"),
    "reqwest": ("reqwest::Client::new()", "reqwest::Client::builder().connect_timeout(Duration::from_secs(10)).timeout(Duration::from_secs(120)).build()?"),
    "reqwest_blocking": ("reqwest::blocking::Client::new()", "reqwest::blocking::Client::builder().timeout(Duration::from_secs(300)).build()?"),
    "java_http": ("HttpRequest.newBuilder(uri)", "HttpRequest.newBuilder(uri).timeout(Duration.ofMinutes(2))"),
    "okhttp": ("new OkHttpClient()", "new OkHttpClient.Builder().readTimeout(Duration.ofMinutes(2)).callTimeout(Duration.ofMinutes(3)).build()"),
    "openai_java": ("OpenAIOkHttpClient.fromEnv()", "OpenAIOkHttpClient.builder().fromEnv().timeout(Duration.ofMinutes(2)).build()"),
}
NO_SDK_RETRY = {
    "openai_py": ("OpenAI()", "OpenAI(max_retries=0)  # the code's own retry is the one layer"),
    "anthropic_py": ("Anthropic()", "Anthropic(max_retries=0)  # the code's own retry is the one layer"),
    "langchain_openai": ("ChatOpenAI(model=...)", "ChatOpenAI(model=..., max_retries=0)"),
    "langchain_anthropic": ("ChatAnthropic(model=...)", "ChatAnthropic(model=..., max_retries=0)"),
    "openai_ts": ("new OpenAI()", "new OpenAI({ maxRetries: 0 })"),
    "anthropic_ts": ("new Anthropic()", "new Anthropic({ maxRetries: 0 })"),
    "vercel_ai": ("generateText({ model, prompt })", "generateText({ model, prompt, maxRetries: 0 })"),
    "openai_go": ("openai.NewClient()", "openai.NewClient(option.WithMaxRetries(0))"),
    "anthropic_go": ("anthropic.NewClient()", "anthropic.NewClient(option.WithMaxRetries(0))"),
    "bedrock_py": ('boto3.client("bedrock-runtime")', 'boto3.client("bedrock-runtime", config=Config(retries={"max_attempts": 1}))'),
    "openai_java": ("OpenAIOkHttpClient.fromEnv()", "OpenAIOkHttpClient.builder().fromEnv().maxRetries(0).build()"),
}
SET_TIMEOUT.update(CX.SET_TIMEOUT)
NO_SDK_RETRY.update(CX.NO_SDK_RETRY)
GOOD_RETRY = {
    "python": ("for attempt in range(3):\n    try:\n        return call()\n    except Exception:\n        time.sleep(1)",
               "@retry(retry=retry_if_exception_type((RateLimitError, APITimeoutError, APIConnectionError, InternalServerError)),\n"
               "       wait=wait_random_exponential(min=1, max=60), stop=stop_after_attempt(4))\ndef call(): ..."),
    "typescript": ("for (let i = 0; i < 3; i++) { try { return await call() } catch { await sleep(1000) } }",
                   "await pRetry(call, { retries: 3, factor: 2, randomize: true,\n"
                   "  shouldRetry: (e) => e.status === 429 || e.status >= 500 || e.name === 'AbortError' })"),
    "go": ("for i := 0; i < 3; i++ { if resp, err = call(ctx); err == nil { break }; time.Sleep(time.Second) }",
           "if !retryable(err) { return err } // 429, 5xx, overloaded, timeouts only\n"
           "time.Sleep(time.Duration(float64(base) * math.Pow(2, float64(i)) * (0.5 + rand.Float64())))"),
    "rust": ("", ""),
    "java": ("", ""),
}


def _o(id_, title, why, trade, fits, words, before="", after="") -> dict:
    return {"id": id_, "title": title, "why": why, "tradeoffs": trade, "fits_when": fits, "words": words, "before": before,
            "after": after, "recommended": False}


def options(c: dict, st: dict) -> list[dict]:
    """2-3 ranked fix options for one timeout or retry finding, with snippets for the client the request uses."""
    rule, info = c["rule"], c.get("info") or {}
    cl = info.get("client") or {}
    cid, lang = cl.get("id") or "", F._lang(c)
    before, after = SET_TIMEOUT.get(cid, ("", ""))
    stream = bool(cl.get("stream"))
    need = int(info.get("need_s") or 0)
    if rule in ("timeout_none", "timeout_waiting"):
        wait = int(st.get("person_wait_seconds") or 120)
        out = [_o("set_timeout", "Set a timeout on the client",
                  "A stalled provider or connection then ends in an error the code can handle, instead of a held worker.",
                  "Pick it above the longest reply you expect (output limit / output speed) or long answers fail; a timeout per "
                  "attempt multiplies with retries.", f"A person waits: about {wait} s." if info.get("waits") else "Always.",
                  "Set a connect timeout of a few seconds and a read timeout sized to the reply.", before, after),
               _o("stream", "Stream the reply and time out between chunks",
                  "With streaming the read timeout applies between chunks, so it can be short (30-60 s) without cutting long replies.",
                  "The code must assemble the chunks and handle an error mid-stream.", "Long replies, or a person watching the answer.",
                  "Ask for a streamed reply and keep a read (idle) timeout."),
               _o("deadline", "Give the call a deadline from its caller",
                  "A request handler's own deadline (context, AbortSignal) ends the model call when the person has gone.",
                  "Needs the deadline passed down to the call.", "The call runs inside a request with its own deadline.",
                  "Pass the handler's context / AbortSignal to the client call.")]
        if stream:
            out[1]["fits_when"] = "The call already streams: keep a read timeout between chunks."
        out[0]["recommended"] = True
        return out
    if rule == "timeout_short":
        out = [_o("stream", "Stream the reply",
                  "The read timeout then applies between chunks, so the current timeout stays a stall guard and long replies finish.",
                  "The code must assemble the chunks.", "Replies can be long.", "Ask for a streamed reply; keep the timeout as an idle timeout."),
               _o("raise_timeout", f"Raise the read timeout to at least {need * 2} s",
                  f"A reply at the output limit takes about {need} s at {st.get('output_tokens_per_second')} tokens/s.",
                  "A stalled call is noticed later.", "The reply cannot be streamed.", f"Set the read timeout to about {need * 2} s.",
                  before, after.replace("120", str(need * 2)).replace("120_000", f"{need * 2}_000") if after else ""),
               _o("lower_cap", "Lower the output limit",
                  "A smaller limit fits the timeout.", "Replies longer than the new limit are cut (check why the reply stopped).",
                  "The task never needs replies that long.", "Lower max_tokens to what the timeout allows.")]
        out[0]["recommended"] = True
        return out
    nb, na = NO_SDK_RETRY.get(cid, ("", ""))
    gb, ga = GOOD_RETRY.get(lang, ("", ""))
    if rule == "retry_stacked":
        out = [_o("one_layer_client_zero", "Keep the code's retry and turn the client's off",
                  "One layer decides how often a call is tried; attempts no longer multiply.",
                  "The code's retry must then handle what the client did: 429 with retry-after, 5xx, timeouts, connection errors.",
                  "The code's retry also does fallbacks or key rotation.", "Set the client's max retries to 0 where the code retries.", nb, na),
               _o("one_layer_drop_own", "Drop the code's retry and tune the client's",
                  "The SDK already retries 408/409/429/5xx and connection errors with backoff that honours retry-after.",
                  "No fallback to another model or key inside the retry.", "The code's retry only repeats the same call.",
                  "Remove the loop or decorator; set the client's max retries if 2 is not enough."),
               _o("budget", "Cap the whole call with one deadline",
                  "However many layers retry, the caller waits at most the deadline.", "Attempts still multiply up to the deadline.",
                  "Layers cannot be changed (a framework or a gateway retries).", "Wrap the call in one overall timeout.")]
        if not na:
            out[0]["fits_when"] = "The client's retry setting is not known here: find its max-retries option. " + out[0]["fits_when"]
        out[1 if cl.get("retries") and len(info.get("chain") or []) == 1 else 0]["recommended"] = True
        return out
    out = [_o("retry_retryable", "Retry only retryable errors, with jittered exponential backoff",
              "429, 5xx, overloaded and timeouts can succeed later; a 400, 401 or an over-long context cannot.",
              "A little more code; pick a maximum total wait.", "Always.",
              "Check the error's status or type before retrying; wait base x 2^attempt with jitter, and honour retry-after.", gb, ga),
           _o("sdk_retries", "Use the SDK's own retries instead",
              "OpenAI's and Anthropic's SDKs (and Vercel's) retry the retryable errors with backoff and retry-after already.",
              "No fallback to another model or key inside the retry.", "The request goes through such an SDK.",
              "Remove the loop and set the client's max retries."),
           _o("fail_fast", "Fail fast on client errors",
              "A 4xx reaches the caller at once, with the provider's message.", "Transient errors are not retried at all.",
              "The caller already retries, or the call is cheap to repeat by hand.", "Re-raise 4xx errors out of the loop.")]
    out[0]["recommended"] = True
    return out
