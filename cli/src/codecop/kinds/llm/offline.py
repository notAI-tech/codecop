"""Model calls nobody waits for (the llm kind's rules batch_api and handler_inline). Read from the source; nothing runs and
no model is called, so each finding is a flag.

  batch_api       a model call per item of a loop over independent items that no person waits on (a queue consumer, a
                  scheduled or background job, a workflow, a script or eval run over a dataset), to a provider with a batch
                  API (clients.BATCH, with source and date): the same requests at the provider's batch price. One finding
                  per loop; when the loop also runs its calls one at a time, one finding holds both fixes (the batch first
                  only when nobody clearly waits, else bounded concurrency first and the batch with the question below).
  handler_inline  a long model call (a large output limit, reasoning, a long timeout, or calls in a loop) that is not
                  streamed, made inline in a web request handler, while the repository already runs a queue or worker
                  system the call could move to, in the same app (the folder with the handler's package manifest; a Cargo
                  workspace is one app)

"Nobody waits" is read from the loop's function and its callers: a person waits on an HTTP route, a chat or bot handler, a
UI write, or a command whose loop is not over a dataset (timeouts.py's reading); nobody waits on a queue consumer, a task
or workflow, a schedule, a worker's folder, or a command-line run over a dataset. Where the code does not settle it (a
command run by hand, progress reported to a page, a path the trace does not reach), the finding asks. Every batch finding
asks how long the job may take (expect key `batch_hours`, one question per loop function, `0` = a person waits); the fix
is submit, poll, and at that deadline cancel, keep the results the provider keeps on cancel, and run the rest with bounded
concurrency. A request that goes through a gateway the code does not name asks whether it forwards batch endpoints
(expect key `batch_gateway`, 1 or 0).

A loop also reached from a request handler, or whose job sends its results to people (a notification, a mail), asks
rather than settling "nobody waits"; a loop over a handful of items (a literal list, the clusters of a grouping step) keeps
running them together as its first fix; a loop over incoming requests (stdin of an MCP or JSON-RPC server) and a live check
of models or keys get nothing. Callers in fixture and seed scripts do not count. An OpenAI client whose default base URL the
code writes goes to the provider that URL names (a localhost default is self-hosted).

Not suggested: a provider without a batch API or without a discount for the request type (DeepSeek's own API: its off-peak
price is named instead; Together chat; Fireworks while its batch API is paused; a self-hosted model; embeddings on Groq,
Together, xAI or Azure), Bedrock for a small fixed fan-out (100 records per job at least), a turn that reads an earlier
reply or a loop that stops at a result (batching.loop_reading), a call whose latency is the point (a timer around it, a
probe, a health check, a cache warmer, a replay or a benchmark), a loop that streams each result to a person.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import clients as CX, remedies as RM, timeouts as TO

RULES = ("batch_api", "handler_inline")
SETTINGS = {
    "batch_rules": True,
    # A job that must finish sooner than this many hours is not sent to a batch API (most take hours, some up to a day).
    "batch_min_hours": 1.0,
    # handler_inline: a non-streamed reply of at least this many tokens is long
    "inline_long_tokens": 2000,
    # handler_inline: a timeout of at least this many seconds set on the call says the authors expect a long call
    "inline_long_seconds": 30,
}
TAGS = {"batch_api": ("Per-item model calls nobody waits for", "cost"),
        "handler_inline": ("Long model call inline in a web handler", "speed")}
REASONS = {
    "llm.batch_api_flag_only": ("not_judged", "per-item model calls that nobody waits for, to a provider with a batch API "
                                              "(read from code, not run)"),
    "llm.handler_inline_flag_only": ("not_judged", "a long model call made inline in a web handler while the repository runs a "
                                                   "queue (read from code, not run)"),
}

# --- an eval run: read for the batch rule though the kind sets it aside ---------------------------------------------------
EVAL_DIR = re.compile(r"(?i)(^|/)evals?(/|$)|(^|/)evaluations?(/|$)")
NOT_EVAL = re.compile(r"(?i)(^|/)(tests?|__tests__|spec|e2e|fixtures?|mocks?|examples?|samples?|demos?|docs?|notebooks?|"
                      r"benchmarks?|bench|playground|node_modules|vendor|dist|build)(/|$)|\.(test|spec)\.[jt]sx?$|_test\.(go|py)$|"
                      r"(^|/)test_[^/]*\.py$")


def eval_run(file: str) -> bool:
    """An eval or judge run over a dataset (an evals folder, a file named for an eval): the kind sets it aside for the
    rules about a reply, but its per-item calls are a batch candidate. Not tests, examples, benchmarks or probes."""
    if NOT_EVAL.search(file):
        return False
    from . import eval_script
    from .batching import probe_script
    stem = {w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", re.sub(r"\.[^/.]+$", "", file.rsplit("/", 1)[-1]))}
    if stem & {"check", "probe", "smoke", "bench", "benchmark", "ping", "health", "debug", "try", "timing", "latency"}:
        return False
    return bool(EVAL_DIR.search(file)) or eval_script(file) or (probe_script(file) and bool(stem & {"eval", "evals", "evaluate", "evaluation", "judge"}))


# --- which provider gets the request ------------------------------------------------------------------------------------
# Strong hints: a host, a provider's SDK or package, its key's name. Checked in the request's text, its function, its file.
HINTS = [
    ("deepseek", re.compile(r"(?i)api\.deepseek\.com|\bDEEPSEEK_API|\bDeepSeek\w*Client\b|deepseek_base_url|DEEPSEEK_BASE")),
    ("together", re.compile(r"(?i)api\.together\.(?:xyz|ai)|\bTOGETHER_API|from\s+together\b|together-ai\b|\bTogether\(")),
    ("fireworks", re.compile(r"(?i)api\.fireworks\.ai|\bFIREWORKS_API")),
    ("groq", re.compile(r"(?i)api\.groq\.com|\bGROQ_API|from\s+groq\b|groq-sdk|\bGroq\(|ChatGroq")),
    ("xai", re.compile(r"(?i)api\.x\.ai|\bXAI_API|\bxai_sdk\b")),
    ("openrouter", re.compile(r"(?i)openrouter\.ai|\bOPENROUTER_")),
    ("siliconflow", re.compile(r"(?i)siliconflow")),
    ("mistral", re.compile(r"(?i)api\.mistral\.ai|from\s+mistralai|@mistralai/|\bMISTRAL_API|ChatMistralAI")),
    ("voyage", re.compile(r"(?i)\bvoyageai\b|api\.voyageai\.com")),
    ("cohere", re.compile(r"(?i)\bimport\s+cohere\b|cohere-ai|api\.cohere\.|\bCohereClient")),
    ("litellm", re.compile(r"(?i)\blitellm\b")),
    ("azure", re.compile(r"AzureOpenAI|azure_endpoint|\.openai\.azure\.com|AZURE_OPENAI|AzureChatOpenAI")),
    ("bedrock", re.compile(r"bedrock-runtime|bedrock_runtime|BedrockRuntime|\binvoke_model\b|\.converse\(|ChatBedrock|AnthropicBedrock|"
                           r"@ai-sdk/amazon-bedrock")),
    ("vertex", re.compile(r"vertexai\s*=\s*True|\bvertexai\b|aiplatform|VertexAI\b|AnthropicVertex|@google-cloud/vertexai|ChatVertexAI|"
                          r"aiplatform\.googleapis")),
    ("self_hosted", re.compile(r"(?i)(?:https?://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|host\.docker\.internal)[:/]|:11434\b|\bollama\b|"
                               r"\bvllm\b|lmstudio|llama[._-]?cpp|text-generation-inference|\bsglang\b")),
    ("gemini", re.compile(r"google\.genai|google-genai|@google/genai|generativelanguage\.googleapis|GoogleGenerativeAI|genai\.Client|"
                          r"ChatGoogleGenerativeAI|google\.generativeai|@ai-sdk/google\b")),
    ("anthropic", re.compile(r"api\.anthropic\.com|\bAnthropic\(|AsyncAnthropic|@anthropic-ai/sdk|ChatAnthropic|anthropic\.Anthropic|"
                             r"@ai-sdk/anthropic|anthropic-sdk-go|\bANTHROPIC_API_KEY")),
    ("openai", re.compile(r"api\.openai\.com|\bOpenAI\(|AsyncOpenAI|from\s+openai\b|['\"]openai['\"]|ChatOpenAI|OpenAIEmbeddings|"
                          r"openai-go|go-openai|@ai-sdk/openai|async-openai|\bOPENAI_API_KEY")),
]
# a base URL the code sets: a literal host it does not know is a gateway; a value from configuration may point anywhere
BASE_URL = re.compile(r"(?i)\b(?:base_?url|api_?base|baseURL|BaseURL|api_?url)\b\s*[:=]\s*(?:f?[\"'`]([^\"'`]+)[\"'`]|([\w.()\[\]\"' ,-]+))")
GATEWAY_WORD = re.compile(r"(?i)\bgateway\b|\bllm_?gateway|\bproxy_?url|\bmodel_?router\b|\bai_?gateway")
# open-weights model names: OpenAI does not serve them, so a configurable client sending them goes elsewhere
OPEN_WEIGHTS = re.compile(r"(?i)\b(?:deepseek[\w.-]*|qwen[\w.-]*|llama(?![_-]?(?:index|parse|cloud|hub))[\w.-]*|gemma[\w.-]*|mixtral[\w.-]*|phi-?\d[\w.-]*|"
                          r"glm-?\d[\w.-]*|kimi[\w.-]*)")
SITE_PROVIDER = {"anthropic": "anthropic", "google": "gemini", "gemini": "gemini", "aws-bedrock": "bedrock", "azure": "azure",
                 "vertex": "vertex", "voyage": "voyage", "cohere": "cohere", "mistral": "mistral", "openai": "openai", "ollama": "self_hosted"}
NAMES = {"openai": "OpenAI", "azure": "Azure OpenAI", "anthropic": "Anthropic", "gemini": "the Gemini API", "vertex": "Vertex AI",
         "bedrock": "Bedrock", "mistral": "Mistral", "groq": "Groq", "xai": "xAI", "voyage": "Voyage", "openrouter": "OpenRouter",
         "litellm": "the LiteLLM proxy", "cohere": "Cohere", "deepseek": "DeepSeek", "together": "Together", "fireworks": "Fireworks",
         "siliconflow": "SiliconFlow", "self_hosted": "a self-hosted model server"}


def _texts(s: dict, root) -> tuple[str, str, str]:
    """(the request's own text, its function's text, its file's text) of the send behind a site."""
    v = s.get("via") or {}
    f, ln = (v.get("file"), int(v.get("line") or 0)) if v.get("file") else (s.get("file"), int(s.get("line") or 0))
    ls = RM._lines(root, f) if root is not None and f else []
    if not ls or not ln:
        return str(s.get("code") or ""), "", ""
    lang = _lang(f, s)
    fn = TO._func(ls, ln - 1, lang)
    span = TO._span(ls, ln - 1, 25)
    return span, "\n".join(ls[fn[0]:fn[1] + 1]) if fn else span, "\n".join(ls[:3000])


def _lang(f: str, s: dict | None = None) -> str:
    from .batching import _lang as bl
    return bl({"file": f, "language": (s or {}).get("language")})


def _hits(text: str) -> list[str]:
    return [pid for pid, rx in HINTS if rx.search(text or "")]


# a default base URL written in the code: a constant, a field default, or the fallback of an environment lookup
DEFAULT_URL = re.compile(r"(?i)\b\w*(?:base_?url|api_?base|_url|url_|endpoint|host)\w*\b[^\n=]{0,60}?[:=]\s*[^\n]{0,100}?"
                         r"[\"'`](https?://[^\"'`\s]+)")
CONFIG_FILE = re.compile(r"(?i)(?:^|/)(?:settings|config|conf|configuration|constants|defaults|env)[\w-]*\.(?:py|ts|js|mjs|go|rs|java|kt|toml|ya?ml)$")
_CONFIG: dict = {}


def _url_providers(text: str) -> set:
    out = set()
    for line in (text or "").splitlines():
        if COMMENT_LINE.match(line):
            continue
        for m in DEFAULT_URL.finditer(line):
            got = [h for h in _hits(m.group(1)) if h != "litellm"]
            if len(got) == 1:
                out.add(got[0])
    return out


def default_provider(root, text: str, configured: bool) -> str:
    """The provider the code's default base URL names: in the request's file, else (when the base URL comes from
    configuration) in the repository's settings files. '' unless exactly one provider is named."""
    here = _url_providers(text)
    if len(here) == 1:
        return next(iter(here))
    if here or not configured or root is None:
        return ""
    key = str(root)
    if key not in _CONFIG:
        found: set = set()
        try:
            from ...discover import list_files
            files = [f for f in list_files(Path(root)) if CONFIG_FILE.search(f) and not f.rsplit("/", 1)[-1].startswith(".env")
                     and not TO.TESTISH.search(f)]
        except Exception:       # noqa: BLE001
            files = []
        for f in files[:200]:
            found |= _url_providers("\n".join(RM._lines(root, f)[:3000]))
        _CONFIG.clear()
        _CONFIG[key] = found
    got = _CONFIG[key]
    return next(iter(got)) if len(got) == 1 else ""


def provider_of(s: dict, root) -> dict:
    """{id, how, host}: the provider a request goes to (see _provider_of); an OpenAI client pointed at a base URL whose
    default the code writes (`DEFAULT_BASE_URL = "https://api.deepseek.com"`, `env("LLM_BASE_URL", default=...)`) goes to
    the provider that URL names (`how` is `default`)."""
    got = _provider_of(s, root)
    if got.get("id") != "openai":
        return got
    span, func, text = _texts(s, root)
    if re.search(r"api\.openai\.com", span + "\n" + func) or not (BASE_URL.search(text) or got.get("how") == "configurable"):
        return got
    d = default_provider(root, text, got.get("how") == "configurable")
    if d and d != "openai":
        return {"id": d, "how": "default", "host": got.get("host", "")}
    return got


def _provider_of(s: dict, root) -> dict:
    """{id, how, host}: the provider a request goes to, read from its text, its function and its file: `how` is `code` (a host,
    an SDK or a key's name says so), `configurable` (an OpenAI-compatible client whose base URL comes from configuration:
    the provider's own API unless configured otherwise), `gateway` (a host the code names that is no provider's) or `unknown`."""
    span, func, text = _texts(s, root)
    sp = SITE_PROVIDER.get(str(s.get("provider") or ""), "")
    prefer = sp or ("openai" if str(s.get("provider") or "").startswith("openai") or str(s.get("api") or "").startswith("openai") else "")
    for level in (span, func):
        got = [h for h in _hits(level) if h not in ("openai", "anthropic", "gemini")] or _hits(level)
        if got:
            pid = prefer if prefer in got and (len(got) > 1 or got[0] in ("openai", "anthropic", "gemini")) else got[0]
            if sp and pid == "openai" and sp != "openai":
                pid = sp
            return {"id": pid, "how": "code"}
    file_hits = _hits(text)
    special = [h for h in file_hits if h not in ("openai", "anthropic", "gemini", "self_hosted")]
    m = None
    for lvl in (span, func, text):
        m = BASE_URL.search(lvl)
        if m:
            break
    host = (m.group(1) or "").strip() if m else ""
    if sp in ("anthropic", "gemini", "bedrock", "azure", "vertex", "voyage", "cohere", "mistral"):
        over = [h for h in special if h in ("bedrock", "vertex")] if sp in ("anthropic", "gemini") else []
        return {"id": over[0] if len(over) == 1 else sp, "how": "code"}
    if len(set(special)) == 1:
        return {"id": special[0], "how": "code"}
    if host and re.match(r"https?://", host):
        known = _hits(host)
        if known:
            return {"id": known[0], "how": "code", "host": host[:80]}
        return {"id": "gateway", "how": "gateway", "host": re.sub(r"^https?://([^/]+).*$", r"\1", host)[:80]}
    if m and GATEWAY_WORD.search(m.group(0)):
        return {"id": "gateway", "how": "gateway", "host": m.group(0)[:80]}
    if "self_hosted" in file_hits and not special and "openai" not in file_hits[:1]:
        return {"id": "self_hosted", "how": "code"}
    if len(set(special)) > 1:
        return {"id": "unknown", "how": "unknown", "several": sorted(set(special))}
    if "anthropic" in file_hits and sp != "openai" and str(s.get("api")) == "anthropic":
        return {"id": "anthropic", "how": "code"}
    if "gemini" in file_hits and str(s.get("api")) == "gemini":
        return {"id": "gemini", "how": "code"}
    # an OpenAI-compatible client whose base URL comes from configuration: the model it names says more than the client
    named = OPEN_WEIGHTS.search(" ".join((str(s.get("model") or ""), span, func)))
    if (m or "openai" not in file_hits) and named:
        w = named.group(0).lower()
        return ({"id": "deepseek", "how": "code"} if w.startswith("deepseek") else
                {"id": "unknown", "how": "unknown", "open_weights": w})
    if m:
        return {"id": "openai", "how": "configurable", "host": m.group(0)[:80]}
    if "openai" in file_hits or str(s.get("api") or "").startswith("openai") or str(s.get("provider")) in ("openai-compatible", "openai_compatible"):
        return {"id": "openai", "how": "code" if "openai" in file_hits else "configurable"}
    return {"id": "unknown", "how": "unknown"}


def batch_fact(pid: str, embed: bool) -> dict:
    """The provider's batch facts for this request type: {ok: True|False|None, why, row}."""
    row = CX.BATCH.get(pid)
    if row is None:
        return {"ok": None, "why": f"{NAMES.get(pid, pid)}: whether it has a batch API is not known", "row": {}}
    if row.get("never"):
        return {"ok": False, "why": row["never"], "row": row}
    v = row.get("embed" if embed else "chat")
    if v is False:
        what = "embeddings" if embed else "chat requests"
        return {"ok": False, "why": f"{NAMES.get(pid, pid)}'s batch API does not take {what}", "row": row}
    if v is None:
        what = "embeddings" if embed else "chat requests"
        return {"ok": None, "why": f"{NAMES.get(pid, pid)}'s batch API for {what} is not confirmed in its docs", "row": row}
    return {"ok": True, "why": "", "row": row}


# --- who waits on the loop ------------------------------------------------------------------------------------------------
BACKGROUND = {
    "python": re.compile(r"^\s*@(?:\w+\.)*(?:task|shared_task|periodic_task|actor|job|cron|scheduled_job|defn|consumer|subscriber)\b|"
                         r"^\s*@workflow\.run\b|\bpull_subscribe\(|\bjs\.subscribe\(|\bnc\.subscribe\(|\.subscribe\(\s*subject|"
                         r"\bmsg\.ack\(|\bBlockingScheduler\b|\bAsyncIOScheduler\b|\bschedule\.every\(|\bRedisSettings\b|"
                         r"\bWorkerSettings\b|\bBackgroundScheduler\b|\.add_job\(|\bcelery\b|\bdramatiq\b|\bhuey\b|\brq\b.*\bQueue\b|"
                         r"\bactivity\.defn\b|\bworkflow\.defn\b|receive_message\(|\bKafkaConsumer\b|\bAIOKafkaConsumer\b", re.M),
    "typescript": re.compile(r"new\s+Worker\s*\(|\.process\(\s*['\"(a-z]|\bcron\.schedule\(|\bschedule\.scheduleJob\(|@Cron\(|@Process\(|"
                             r"@Processor\(|\bconsumer\.run\(|\beachMessage\b|inngest\.createFunction|\bschedules?\.task\(|"
                             r"\bReceiveMessageCommand\b|\bnew\s+CronJob\(|\bboss\.work\(|\.subscribe\(\s*['\"`][\w.>*-]+['\"`]"),
    "go": re.compile(r"\basynq\b|\briver\.Worker|\.QueueSubscribe\(|\.Subscribe\(\s*\"|jetstream\.|\bcron\.New\(|\.AddFunc\(|"
                     r"time\.NewTicker\(|\bworkflow\.Context\b|\bactivity\.|ReceiveMessage\(|\bkafka\.NewReader\(|sarama\."),
    "rust": re.compile(r"\binterval\(|tokio_cron|\blapin\b|\brdkafka\b|\bapalis\b|async_nats|\.subscribe\(|ReceiveMessage"),
    "java": re.compile(r"@KafkaListener|@RabbitListener|@JmsListener|@SqsListener|@Scheduled\b|@StreamListener|@EventListener|"
                       r"\bJobRunr\b|@Job\b|@Incoming\b"),
}
WORKER_PATH = re.compile(r"(?i)(^|/)[\w-]*(?:workers?|jobs?|tasks?|consumers?|crons?|schedul(?:e|es|er|ers|ed|ing)|pipelines?|etl|backfills?|"
                         r"ingest\w*|batch\w*|offline)(/|_[\w-]*\.\w+$|\.\w+$)")
PROGRESS = re.compile(r"(?i)progress_?(?:cb|callback|hook)?\s*\(|on_?progress\b|update_?progress|report_?progress|set_?progress|"
                      r"\.progress\s*=|progress\s*\+=|\bst\.progress\(")
STREAMS = re.compile(r"\byield\b|\bwebsocket\b|\bws\.send|\.emit\(|\bsse\b|EventSource|\bres\.write\(|\bresponse\.write\(|"
                     r"\bsocket\.send|send_json\(|\bst\.(?:write|markdown|chat_message|text)\(|controller\.enqueue\(|\bwriter\.write\(")
CONSUME_PY = re.compile(r"\bpull_subscribe\(|\bjs\.subscribe\(|\bnc\.subscribe\(|\bmsg\.ack\(|receive_message\(|KafkaConsumer\b")
# a job that reports to whoever started it: progress, heartbeats, status or server-sent events
WATCHED = re.compile(r"(?i)\bheartbeat\w*\(|\bprogress\w*\s*[(:=]|\bon_?progress\b|text/event-stream|\bsse\b|\bEventSource\b|"
                     r"\.emit\(\s*['\"`][\w:-]*(?:progress|status|update)|\bwebsocket\b|\bstatus\s*[:=]\s*['\"`](?:running|processing|in_progress)['\"`]")
LIVE_WORDS = re.compile(r"(?i)latency|\bttft\b|first[_ ]?token|time[_ ]?to[_ ]?first|perf_counter|performance\.now\(|\bhrtime\b|"
                        r"keep[_-]?warm|cache[_-]?warm|warm[_-]?(?:up|cache)|health_?check|healthz|heartbeat|\bprobe|\breplay|benchmark|"
                        r"\bcanary\b|\bsmoke\b")


def _loop_body(root, r: dict) -> tuple[list[str], int, int]:
    from .batching import body
    ls = RM._lines(root, r["file"]) if root is not None and r.get("file") else []
    a = int(r.get("line") or 0) - 1
    got = body(ls, a, _lang(r["file"])) if ls and a >= 0 else None
    return ls, a, (got[1] if got else min(a + 30, len(ls) - 1))


_SCHED: dict = {}
CRON_LINE = re.compile(r"^\s*(?:@(?:hourly|daily|weekly|monthly|yearly|reboot)|(?:[\d*/,\-]+\s+){4}[\d*/,\-A-Za-z]+)\s+(.+)$")


def _scheduled_commands(root) -> list[tuple[str, str]]:
    """(where, command text) of each command a schedule runs: a CI workflow with a cron trigger (GitHub Actions `schedule:`,
    GitLab schedules), a crontab file, a Kubernetes CronJob; a shell script it runs is read too (one level)."""
    key = str(root)
    if key in _SCHED:
        return _SCHED[key]
    base = Path(root)
    out: list[tuple[str, str]] = []
    try:
        wf = sorted((base / ".github" / "workflows").glob("*.y*ml"))
    except OSError:
        wf = []
    cands = [(p, "ci") for p in wf] + [(p, "ci") for p in (base / ".gitlab-ci.yml",) if p.is_file()]
    try:
        cands += [(p, "cron") for p in base.rglob("*") if p.is_file() and p.stat().st_size < 200_000 and
                  (re.match(r"(?i)crontab|.*\.cron$", p.name) or (p.parent.name.lower() in ("cron", "crontab", "cron.d"))) and
                  ".git" not in p.parts and "node_modules" not in p.parts]
        cands += [(p, "k8s") for p in base.rglob("*.y*ml") if p.is_file() and p.stat().st_size < 200_000 and ".git" not in p.parts
                  and "node_modules" not in p.parts and ".github" not in p.parts]
    except OSError:
        pass
    for p, how in cands[:400]:
        try:
            txt = p.read_text(errors="replace")
        except OSError:
            continue
        rel = str(p.relative_to(base))
        if how == "ci" and not re.search(r"(?m)^\s*(?:-\s*)?cron\s*:|\bschedule\b", txt):
            continue
        if how == "k8s" and not re.search(r"(?m)^kind:\s*CronJob\b", txt):
            continue
        if how == "cron":
            cmds = [m.group(1) for m in (CRON_LINE.match(x) for x in txt.splitlines() if not x.lstrip().startswith("#")) if m]
        else:
            cmds = [x for x in txt.splitlines() if not x.lstrip().startswith("#")]
        text = "\n".join(cmds)
        for sh in set(re.findall(r"(?:\bbash|\bsh|\./)\s*([\w./-]+\.sh)\b", text)):
            f = next((q for q in (base / sh, *base.rglob(Path(sh).name)) if q.is_file()), None)
            if f is not None:
                try:
                    text += "\n" + f.read_text(errors="replace")
                except OSError:
                    pass
        out.append((rel, text))
    _SCHED[key] = out
    return out


def _entry_names(root) -> dict:
    """{command name: module file} of the repository's console scripts (pyproject / setup.py entry points, package.json bin)."""
    base, out = Path(root), {}
    for f in ("pyproject.toml", "setup.cfg", "setup.py"):
        try:
            txt = (base / f).read_text(errors="replace")
        except OSError:
            continue
        for name, mod in re.findall(r"[\"']?([\w.-]+)[\"']?\s*=\s*[\"']?([\w.]+):\w+", txt):
            out[name] = mod.replace(".", "/") + ".py"
    try:
        import json as _json
        pkg = _json.loads((base / "package.json").read_text(errors="replace"))
        b = pkg.get("bin")
        if isinstance(b, dict):
            out.update({k: str(v).lstrip("./") for k, v in b.items()})
        for k, v in (pkg.get("scripts") or {}).items():
            out["npm:" + k] = str(v)
    except (OSError, ValueError):
        pass
    return out


def scheduled(root, files: set) -> str:
    """Where a schedule runs one of these files ('' when none does): a cron-triggered CI workflow, a crontab or a CronJob
    whose command names the file, its module (`python -m pkg.mod`), a console script or npm script that starts it."""
    if root is None or not files:
        return ""
    entries = None
    for where, text in _scheduled_commands(root):
        words = set(re.findall(r"[\w./:@-]+", text))
        if entries is None:
            entries = _entry_names(root)
        for name, target in entries.items():
            if name.startswith("npm:"):
                if re.search(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?" + re.escape(name[4:]) + r"\b", text):
                    text += "\n" + target
                    words |= set(re.findall(r"[\w./:@-]+", target))
            elif name in words:
                words.add(target)
        for f in files:
            stem = f.rsplit("/", 1)[-1]
            mod = re.sub(r"\.py$", "", f).replace("/", ".")
            pkg = f.rsplit("/", 1)[0] if "/" in f else ""
            plain = stem not in ("main.py", "app.py", "cli.py", "run.py", "__main__.py", "server.py", "index.js", "index.ts", "main.go",
                                 "main.ts", "main.js", "__init__.py", "main.rs", "lib.rs")
            if f in words or (plain and stem in words) or any(w.endswith("/" + f) or (plain and w.endswith("/" + stem)) or (f.endswith(w.lstrip("./")) and "/" in w)
                                                  for w in words if "." in w) or \
                    re.search(r"-m\s+" + re.escape(mod) + r"\b", text) or \
                    (pkg and re.search(r"-m\s+" + re.escape(pkg.replace("/", ".")) + r"(?:\s|$)", text)
                     and re.search(r"(?:^|/)(?:__main__|cli|main|run|app)\.py$", f)) or \
                    (pkg and re.search(r"\bgo\s+run\s+\.?/?" + re.escape(pkg) + r"\b", text)):
                return where
    return ""


def reach(rd, r: dict, sites: list[dict], root, st: dict) -> dict:
    """{who: person | offline | ask, how, why, at}: who waits on the loop's results, from its function and its callers
    (up to `wait_hops`), with the background entry points the trace found for its requests."""
    lang = _lang(r["file"])
    ls = RM._lines(root, r["file"])
    fn = TO._func(ls, int(r["line"]) - 1, lang) if ls else None
    app = desktop_app(root, r["file"])
    if app:
        return {"who": "person", "how": "desktop", "at": app, "why": f"a desktop app runs it ({app}): the person who started it waits"}
    if fn is None:
        if ANSWER_WORDS.search(r["file"].rsplit("/", 1)[-1]):
            return {"who": "person", "how": "named", "at": f"{r['file']}:{r['line']}", "why": "the file answers requests (search, rerank or chat)"}
        sched = scheduled(root, {r["file"]})
        if sched:
            return {"who": "offline", "how": "schedule", "at": sched, "why": f"a scheduled job runs it ({sched})"}
        if lang != "python" and not re.search(r"(?i)(?:^|/)(?:scripts?|bin|tools?|cli)/", r["file"]):
            # a loop in a module whose function the reader did not find: no caller is known, so nobody is asked
            return {"who": "ask", "how": "", "at": f"{r['file']}:{r['line']}", "why": "no caller that starts it was found"}
        return {"who": "ask", "how": "script", "why": "the loop is at a script's top level: whether anyone waits on it is not known",
                "at": f"{r['file']}:{r['line']}"}
    todo, seen, hops = [(r["file"], fn, 0, False)], set(), int(st.get("wait_hops") or 4)
    person = cli = bg = kicked = None
    handed_seen: set = set()
    while todo:
        g, f2, hop, handed = todo.pop(0)
        if not f2 or (g, f2[0]) in seen or (g, f2[0]) in handed_seen:
            continue
        (handed_seen if handed else seen).add((g, f2[0]))
        gl = RM._lines(root, g)
        above = "\n".join(gl[max(f2[0] - 6, 0):f2[0] + 1])
        body = "\n".join(gl[f2[0]:f2[1] + 1])
        bx = BACKGROUND.get(lang if lang in BACKGROUND else "java")
        if bg is None and (bx.search(above) or (bx.search(body) and (lang != "python" or CONSUME_PY.search(body)))):
            bg = {"how": "a worker, task, consumer or schedule", "at": f"{g}:{f2[0] + 1}", "function": f2[2]}
        how = TO._handler(gl, f2, lang, g) or ("http" if rd.routed_handler(gl, f2, lang) else "")
        if how and handed:
            # a request starts the work in a spawned task and returns: the person who asked may still expect it soon
            kicked = kicked or {"how": how, "at": f"{g}:{f2[0] + 1}", "function": f2[2]}
            continue
        if how and person is None:
            person = {"how": how, "at": f"{g}:{f2[0] + 1}", "function": f2[2]}
        if not how and cli is None and not handed and TO._cli(root, gl, f2, lang, g):
            cli = {"how": "cli", "at": f"{g}:{f2[0] + 1}", "function": f2[2], "dataset": TO._batch(gl, f2) or TO._batch(ls, fn)}
        if hop >= hops or len(f2[2]) < 3 or lang not in RM.HEADER:
            continue
        limit = int(st.get("wait_caller_limit") or 40) if len(f2[2]) >= 8 else int(st.get("shown_caller_limit") or 8)
        for h, k in RM._callers(root, rd.files(lang), f2[2], lang, limit):
            if TO.TESTISH.search(h) or FIXTURE.search(h):
                continue        # a test, fixture or seed script: not how the product runs the loop
            if lang == "rust" and not RM.rust_visible(root, g, f2[0], h):
                continue        # a same-named function this one's visibility does not reach
            hl = RM._lines(root, h)
            hf = TO._func(hl, k, lang)
            if RM.detached(hl, k, lang, hf):
                bg = bg or {"how": "a spawned task nobody awaits", "at": f"{h}:{k + 1}", "function": (hf or (0, 0, ""))[2]}
                todo.append((h, hf, hop + 1, True))     # read on: who starts the spawned task
                continue
            if hf is None and TO._cli_module(root, hl, k, lang, h) and cli is None and not handed:
                cli = {"how": "cli", "at": f"{h}:{k + 1}", "function": "", "dataset": TO._batch(ls, fn)}
            if hf is not None:
                ctx = "\n".join(hl[max(k - 2, 0):k + 1])
                # handed to a queue or a background task: whoever called this does not wait on it (a goroutine, a thread or a
                # pool future in the same request is still waited on, so those do not count)
                if re.search(r"\.add_task\(|\.delay\(|\.apply_async\(|\.enqueue\(|\.send_task\(|\.queue\.add\(|"
                             r"\bQueue\w*\.add\(|\.publish\(|\.send_message\(", ctx):
                    bg = bg or {"how": "a task handed to a queue or a background task", "at": f"{h}:{k + 1}", "function": hf[2]}
                    continue        # handed off: whoever called this does not wait on it
            todo.append((h, hf, hop + 1, handed))
    files_seen = {x[0] for x in seen} | {r["file"]}
    if person is None:
        po = [o for s in sites for o in (s.get("origins") or []) if isinstance(o, dict) and o.get("kind") == "http"
              and o.get("file") in files_seen]
        if po:
            person = {"how": "http", "at": f"{po[0].get('file')}:{po[0].get('line') or ''}", "function": po[0].get("name") or ""}
    bg_origin = sorted({str(o.get("kind") or "") for s in sites for o in (s.get("origins") or []) if isinstance(o, dict)
                        and o.get("file") in files_seen} & {"job", "consumer", "workflow", "activity"})
    path_bg = bool(WORKER_PATH.search(r["file"]))
    a = int(r["line"]) - 1
    fbody = "\n".join(ls[fn[0]:fn[1] + 1])
    # progress reported by the loop's function, or by the task it runs in (the same file records the task's progress or
    # passes the task's deadline down): someone watches the task and expects it within that deadline, not within a day
    code = re.sub(r"(?m)^\s*(?:#|//|\*).*$", "", "\n".join(ls))
    deadline = bool(re.search(r"(?i)\bdeadline\w*\b", "\n".join(ls[fn[0]:fn[0] + 8]) if fn else ""))
    progress = bool(PROGRESS.search(fbody) or PROGRESS.search(code) or deadline)
    if person and not (bg or bg_origin):
        return {"who": "person", "how": person["how"], "at": person["at"], "why": f"a {person['how']} handler waits ({person['at']})"}
    if person and WATCHED.search(re.sub(r"(?m)^\s*(?:#|//|\*).*$", "", "\n".join(ls))):
        # a request starts the job and the job reports how far it got (progress, heartbeat, status events): the person watches it
        return {"who": "person", "how": person["how"], "at": person["at"],
                "why": f"a {person['how']} handler ({person['at']}) starts it as a job whose progress a person watches"}
    if person:
        return {"who": "ask", "how": "mixed", "at": person["at"], "why": f"a {person['how']} handler ({person['at']}) and a background path "
                f"({(bg or {}).get('at') or ', '.join(bg_origin)}) both reach the loop"}
    if kicked:
        return {"who": "ask", "how": "mixed", "at": kicked["at"], "why": f"a {kicked['how']} handler ({kicked['at']}) starts it in a spawned "
                f"task ({(bg or {}).get('at')}), so the person who asked may expect it soon"}
    if bg or bg_origin or path_bg:
        why = (f"{bg['how']} ({bg['at']})" if bg else f"reached from a {' or '.join(bg_origin)}" if bg_origin else "in a worker or job folder")
        if progress and deadline and (PROGRESS.search(fbody) or PROGRESS.search(code)):
            # a task that reports its progress and runs under a deadline handed down to each call: someone watches it finish
            return {"who": "person", "how": "background", "at": (bg or {}).get("at", r["file"]),
                    "why": why + "; it reports progress and runs under a deadline, so someone watches it finish"}
        if progress:
            return {"who": "ask", "how": "background", "at": (bg or {}).get("at", r["file"]), "why": why + "; it reports progress, so someone may watch it"}
        tell = NOTIFY.search(re.sub(r"(?m)^\s*(?:#|//).*$", "", fbody))
        if tell:
            return {"who": "ask", "how": "background", "at": (bg or {}).get("at", r["file"]),
                    "why": why + f"; its results go out to people (`{tell.group(0)}`), who may expect them within minutes"}
        return {"who": "offline", "how": "background", "at": (bg or {}).get("at", r["file"]), "why": why}
    sched = scheduled(root, files_seen | ({str(cli["at"]).rsplit(":", 1)[0]} if cli else set()))
    if sched and not (person or kicked):
        return {"who": "offline", "how": "schedule", "at": sched, "why": f"a scheduled job runs it ({sched})"}
    if cli:
        if cli["dataset"] and not progress:
            return {"who": "offline", "how": "cli", "at": cli["at"], "why": f"a command run over a dataset ({cli['at']})"}
        return {"who": "ask", "how": "cli", "at": cli["at"], "why": f"a command run by hand ({cli['at']}): whether anyone waits on it is not known"}
    if eval_run(r["file"]):
        return {"who": "ask", "how": "eval", "at": r["file"], "why": "an eval run: whether anyone waits on it is not known"}
    if ANSWER_WORDS.search(fn[2]) or ANSWER_WORDS.search(r["file"].rsplit("/", 1)[-1]):
        # no caller found, and the function is named for answering a request (search, rerank, chat): a person waits
        return {"who": "person", "how": "named", "at": f"{r['file']}:{r['line']}", "why": f"`{fn[2]}` answers a request (search, rerank or chat)"}
    return {"who": "ask", "how": "", "at": f"{r['file']}:{r['line']}", "why": "no caller that starts it was found"}


# a test fixture or seed script calling the loop: how the repository fills its data, not how the product runs
FIXTURE = re.compile(r"(?i)(^|/)(?:fixtures?|seeds?|seeders?|seeding)(/|$)|(^|/)conftest\.py$|(^|/)[\w-]*(?:fixtures?|seed)[\w-]*\.\w+$")
# the job's results go to people as they come: a notification, a mail, a chat message
NOTIFY = re.compile(r"(?i)(?<!signal\.)\b\w*notif(?:y|ication)\w*|\bsend_?(?:e?mail|mail|sms|push)\w*|\bsendMail\w*|\bnodemailer\b|\bsmtplib\b|"
                    r"\bchat\.postMessage\b|\bsend_?telegram\w*|\bpush_?(?:notification|message)\w*")
ANSWER_WORDS = re.compile(r"(?i)(?:^|_|\b)(?:re_?rank\w*|rank|search\w*|retriev\w*|query|answer\w*|chat\w*|respond\w*|reply)(?:_|\b|$)|"
                          r"[a-z](?:Rerank|Search|Retriev|Answer|Chat|Respond)")


def _live(lines: list[str], call_line: int, lo: int, hi: int) -> str:
    """Why the call's own latency is the point ('' when not): a timer or latency word next to the call in the loop."""
    if not call_line:
        return ""
    near = "\n".join(lines[max(call_line - 5, lo):min(call_line + 4, hi + 1)])
    m = LIVE_WORDS.search(near)
    return f"its latency is measured (`{m.group(0)}`)" if m else ""


# --- candidates -----------------------------------------------------------------------------------------------------------

def _about(file: str, fn: str) -> list[str]:
    from ... import learnings as L
    chain = []
    for a in ([f"symbol:{file}#{fn.split('.')[-1]}"] if fn and L.NAME.match(fn.split(".")[-1]) else []) + [f"file:{file}", ""]:
        try:
            chain += [x for x in (L.parse_about([a]) if a else [""]) if x not in chain]
        except L.Refused:
            continue
    return chain


def _question(res, key: str, file: str, fn: str, at: str, why: str) -> tuple[dict, str, str]:
    """(resolved, question id, answer command) for `key` about the function; the resolved value when the user answered."""
    if res is None:
        return {}, "", ""
    chain = _about(file, fn)
    got = res.resolve(key, chain[:1] or [""])
    if got.get("source") == "note":
        return got, "", ""
    if chain[1:]:
        more = res.resolve(key, chain[1:], ask=False)
        if more.get("source") == "note":
            return more, "", ""
    qid = got.get("question") or ""
    q = res.questions.get(qid)
    if q is not None:
        q["at"], q["why_code"] = at, why
        from ... import expected
        return got, qid, expected.answer_command(q)
    return got, qid, ""


TEST_DIR = re.compile(r"(?i)(^|/)test[\w-]*/")
# a loop over incoming requests: each turn answers a client that waits
SERVE_LOOP = re.compile(r"(?i)\bstdin\b|\.incoming\(\)|\.accept\(\)|\bnext_request\b|\bread_message\b")
# a live check of models, keys, endpoints or connections: the call's own answer, now, is the point
PROBE = re.compile(r"(?i)(?<![a-z])(?:validat|verif|test|check|probe|ping)\w*?_?(?:one|models?|candidates?|keys?|credentials?|connections?|hosts?|"
                   r"endpoints?|providers?|access)(?![a-z])")
# a loop over the output of a grouping step (clusters, themes, buckets): a handful of items
FEW_OVER = re.compile(r"(?i)\bclusters?\b|\bcentroids?\b|\bthemes?\b|\bbuckets?\b|^range\(\s*(?:k|n_?clusters|num_?clusters|n_?groups)\s*\)$")


def small_fanout(r: dict, root) -> str:
    """Why the loop goes over a handful of items ('' when not): a literal list or count not nested in another loop, or the
    clusters or themes of a grouping step. A batch's hours of delay buy little there; running them together comes first."""
    from .worth import _nested
    over = str(r.get("over") or "").strip()
    if r.get("kind") == "fixed" and not _nested({"loop": {"file": r.get("file"), "line": r.get("line")}, "call": r.get("call") or {}}, root):
        return f"a small fixed fan-out (the loop goes over `{over[:40]}`, a literal list or count)"
    if FEW_OVER.search(over):
        return f"a small fan-out (the loop goes over `{over[:40]}`, the groups of a clustering or grouping step)"
    return ""


def batch(cands: list[dict], groups: list[dict], st: dict, root, res=None, sites: list[dict] | None = None) -> tuple[list[dict], dict]:
    """The loop candidates with the batch rule applied: each loop read by batching.candidates that nobody waits on and whose
    requests go to a provider with a batch API gets a batch_api finding, or (when its calls also run one at a time and the
    code does not settle who waits) the batch fix as the second option of its serial_calls finding. Every serial_calls
    and embed_one_by_one candidate records what the batch reading found (`info.batch`), so its fix offers a batch only
    where one applies."""
    cover = {"loops": 0, "flagged": 0, "offline": 0, "ask": 0, "person": 0, "depends": 0, "stops": 0, "live": 0, "streams": 0,
             "no_batch": {}, "gateway": 0, "deadline_short": 0, "set_aside": 0}
    if not st.get("batch_rules", True) or root is None:
        return cands, cover
    from .batching import _base, _cand, _lang as bl
    by_loop = {(c.get("file"), int(c.get("line") or 0)): c for c in cands if c.get("rule") in ("serial_calls", "embed_one_by_one")}
    rd = TO.Reader(root, {**TO.SETTINGS, **st})
    out = list(cands)
    seen, detail = set(), []
    batched: dict = {}
    for g in groups:
        r = g["reading"]
        lk = (r["file"], int(r["line"]))
        if lk in seen or not r.get("read") or TEST_DIR.search(r["file"]):
            continue
        seen.add(lk)
        cover["loops"] += 1
        c = by_loop.get(lk)
        bi = {"status": "", "why": ""}
        detail.append((f"{r['file']}:{r['line']}", bi))
        if c is not None:
            c.setdefault("info", {})["batch"] = bi
        if r.get("depends") or r.get("stops"):
            cover["depends" if r.get("depends") else "stops"] += 1
            bi.update(status="no", why=r.get("depends") or r.get("stops"))
            continue
        if r.get("kept"):
            # one at a time for a reason a batch does not change either (a local model, an order that matters, a queue)
            cover["kept"] = cover.get("kept", 0) + 1
            bi.update(status="no", why=r["kept"])
            continue
        top = "".join(x + "/" for x in r["file"].split("/")[:-1][:2])
        if top not in batched:
            batched[top] = already_batched(root, rd, top)
        if batched[top]:
            # the same part of the code already sends requests to a batch API: its authors chose where it applies
            cover["already"] = cover.get("already", 0) + 1
            bi.update(status="no", why=f"the code already sends batches ({batched[top]})")
            continue
        ls, a, end = _loop_body(root, r)
        fn = TO._func(ls, a, bl({"file": r["file"]})) if ls else None
        fname = fn[2] if fn else ""
        if LIVE_WORDS.search(fname) or LIVE_WORDS.search(r["file"].rsplit("/", 1)[-1]):
            cover["live"] += 1
            bi.update(status="no", why="the loop measures or keeps a live call warm")
            continue
        rows = [x for x in g["sends"] if not x.get("deliberate")]
        rows = [x for x in rows if not _live(ls, int((x.get("call") or {}).get("line") or 0) - 1, a, end)]
        if not rows:
            cover["live"] += 1
            bi.update(status="no", why="each call's latency is measured")
            continue
        loop_text = "\n".join(ls[a:end + 1])
        if ls and SERVE_LOOP.search(ls[a]):
            # a loop over incoming requests (stdin lines of a JSON-RPC or MCP server, accepted connections): a client waits
            cover["person"] += 1
            bi.update(status="no", why="the loop answers requests one at a time (a client waits on each reply)")
            continue
        probe = PROBE.search(fname) or PROBE.search(str((r.get("call") or {}).get("code") or ""))
        if probe:
            cover["live"] += 1
            bi.update(status="no", why=f"the loop checks models, keys or connections live (`{probe.group(0)}`)")
            continue
        who = reach(rd, r, [x["site"] for x in rows], root, st)
        if re.search(STREAMS, re.sub(r"(?m)#.*$|//.*$", "", loop_text)) and who["who"] != "offline":
            cover["streams"] += 1
            bi.update(status="no", why="the loop hands each result on as it comes")
            continue
        if who["who"] == "person":
            cover["person"] += 1
            bi.update(status="no", why=who["why"])
            continue
        if c is None and who["who"] == "ask" and not who.get("how"):
            # a loop no other rule flags, and no caller found: no question on a guess (counted, not suggested)
            cover["untraced"] = cover.get("untraced", 0) + 1
            bi.update(status="no", why=who["why"])
            continue
        # providers of the requests the loop reaches
        provs, no, gw = [], [], []
        for x in rows:
            p = provider_of(x["site"], root)
            embed = bool(x.get("embed"))
            if p["id"] == "gateway":
                gw.append({**p, "send": x["send"], "site": x["site"], "embed": embed})
                continue
            fact = batch_fact(p["id"], embed)
            if fact["ok"] is True:
                if fact["row"].get("min") and (r.get("kind") == "fixed"):
                    no.append({"id": p["id"], "why": f"{NAMES.get(p['id'])} batch jobs take at least {fact['row']['min']} records; the loop goes "
                                                       f"over a short fixed list"})
                    continue
                provs.append({"id": p["id"], "how": p["how"], "host": p.get("host", ""), "embed": embed,
                              **{k: fact["row"].get(k) for k in ("discount", "window", "min", "keeps", "partial", "api", "source")}})
            else:
                no.append({"id": p["id"], "why": fact["why"], **({"offpeak": True} if fact["row"].get("offpeak") else {})})
        uniq = {}
        for p in provs:
            uniq.setdefault((p["id"], p["embed"]), p)
        provs = list(uniq.values())
        gq = {}
        for x in gw:
            cover["gateway"] += 1
            v = x["site"].get("via") or {}
            sfile, sfn = (v.get("file"), v.get("function")) if v.get("file") else (x["site"].get("file"), x["site"].get("function"))
            got, qid, cmd = _question(res, "batch_gateway", str(sfile), str(sfn or ""), f"{x['send']['file']}:{x['send']['line']}",
                                      f"the requests go to {x.get('host') or 'a gateway'}, which the code does not name as a provider")
            if got.get("source") == "note":
                if int(got.get("typical") or 0) >= 1:
                    provs.append({"id": "gateway", "how": "answer", "host": x.get("host", ""), "embed": x["embed"], "discount": "the upstream provider's",
                                  "window": "the upstream provider's", "min": 0, "keeps": None, "partial": False,
                                  "api": "your gateway's batch endpoints (your answer: it forwards them)", "source": ""})
                else:
                    no.append({"id": "gateway", "why": f"your answer: the gateway ({x.get('host')}) does not forward batch endpoints"})
            elif qid:
                gq = {"question": qid, "command": cmd, "host": x.get("host", "")}
                provs.append({"id": "gateway", "how": "ask", "host": x.get("host", ""), "embed": x["embed"], "discount": "the upstream provider's",
                              "window": "the upstream provider's", "min": 0, "keeps": None, "partial": False,
                              "api": "the provider's batch endpoints, if the gateway forwards them", "source": ""})
        if not provs:
            for n in no:
                cover["no_batch"][n["id"]] = cover["no_batch"].get(n["id"], 0) + 1
            bi.update(status="no", why="; ".join(dict.fromkeys(n["why"] for n in no)) or "no provider with a batch API",
                      offpeak=any(n.get("offpeak") for n in no))
            continue
        # how long may it take: the user's answer, else the open question
        got, qid, cmd = _question(res, "batch_hours", r["file"], fname, f"{r['file']}:{r['line']}",
                                  ("nobody waits on it (" + who["why"] + ")" if who["who"] == "offline" else who["why"])
                                  + "; how long it may take is not in the code")
        hours = float(got["typical"]) if got.get("source") == "note" and got.get("typical") is not None else None
        if hours is not None and hours <= 0:
            cover["person"] += 1
            bi.update(status="no", why="your answer: a person waits for it")
            continue
        if hours is not None and hours < float(st.get("batch_min_hours") or 1.0):
            cover["deadline_short"] += 1
            bi.update(status="no", why=f"your answer: it must finish within {hours:g} h, shorter than batch APIs promise")
            continue
        few = small_fanout(r, root)
        if few and c is None:
            # a handful of items: the batch's hours of delay buy little; no finding of its own
            cover["few"] = cover.get("few", 0) + 1
            bi.update(status="no", why=few)
            continue
        who_final = "offline" if hours is not None else who["who"]
        cover[who_final] += 1
        bi.update(status=who_final, why=who["why"], how=who.get("how") or "", providers=provs, no=no, question=qid, command=cmd, hours=hours,
                  gateway=gq, serial=bool(c is not None and c.get("rule") == "serial_calls"), concurrent=r.get("concurrent") or "",
                  paced=r.get("paced") or "", kind=r.get("kind") or "", few=few)
        if c is not None and c.get("rule") == "serial_calls" and who_final == "offline" and not few:
            c["rule"] = "batch_api"
            c["id"] = c["id"].replace("-serial_calls-", "-batch_api-")
            c["info"]["question"] = qid
            cover["flagged"] += 1
        elif c is not None:
            c["info"]["question"] = qid      # serial_calls / embed_one_by_one: the batch is one of its options
            cover["flagged"] += 1
        else:
            nc = _cand("batch_api", {**g, "sends": rows}, rows, st, root)
            nc["info"].update(batch=bi, question=qid)
            out.append(nc)
            cover["flagged"] += 1
    # what was read per loop, for the detail on demand (a capped list)
    cover["detail"] = [{"loop": at, "status": x.get("status") or "", "why": str(x.get("why") or "")[:200]}
                       for at, x in detail[:int(st.get("batch_detail_max") or 200)]]
    return out, cover


BATCH_USE = re.compile(r"\.batches\.create\(|create_model_invocation_job\(|CreateModelInvocationJob\(|batch_jobs\.create\(|"
                       r"\.batches\.submit\(|[\"'`]/v1/batches[\"'`]\s*,\s*\{")


def already_batched(root, rd, under: str = "") -> str:
    """'file:line' of a request to a provider's batch API in the repository's own code under `under` ('' when none)."""
    for lang in ("python", "typescript", "go", "rust", "java"):
        try:
            files = rd.files(lang)
        except Exception:       # noqa: BLE001
            continue
        for f in files:
            if TO.TESTISH.search(f) or not f.startswith(under):
                continue
            for i, x in enumerate(RM._lines(root, f)[:6000]):
                if BATCH_USE.search(x) and not COMMENT_LINE.match(x):
                    return f"{f}:{i + 1}"
    return ""


def coverage_words(cover: dict) -> str:
    if not cover.get("loops"):
        return ""
    n = cover.get("offline", 0) + cover.get("ask", 0)
    parts = [f"Batch API: {cover['loops']} loops of model calls read, {n} suggested ({cover.get('offline', 0)} nobody waits on, "
             f"{cover.get('ask', 0)} with a question)"]
    why = [f"{cover[k]} {w}" for k, w in (("person", "a person waits"), ("depends", "read an earlier reply"), ("stops", "stop at a result"),
                                         ("live", "measure latency or keep a call live"), ("streams", "hand each result on"),
                                         ("deadline_short", "must finish within the hour"), ("few", "go over a handful of items"),
                                         ("already", "where the code already sends batches"),
                                         ("untraced", "with no caller found (only loops no other rule flags)")) if cover.get(k)]
    nob = cover.get("no_batch") or {}
    if nob:
        why.append(f"{sum(nob.values())} to providers without a usable batch API ({', '.join(f'{NAMES.get(k, k)} {v}' for k, v in sorted(nob.items()))})")
    if why:
        parts.append("not suggested: " + ", ".join(why))
    return "; ".join(parts)


# --- the finding ----------------------------------------------------------------------------------------------------------

def _keeps_words(p: dict) -> str:
    n = NAMES.get(p["id"], p["id"])
    if p["id"] == "gateway":
        return "whether a cancelled batch keeps its finished results depends on the provider behind the gateway"
    if p.get("keeps") is True:
        return f"{n} keeps the results that finished before a cancel"
    if p.get("keeps") is False:
        return f"a cancelled {n} batch returns no results (only OpenAI upstreams keep them): resend every item after a cancel"
    return f"{n}'s docs do not say that a cancelled batch keeps finished results: plan to resend every unfinished item"


def batch_option(c: dict, st: dict) -> dict | None:
    """The provider-aware batch option of a loop finding; None when no batch applies (or the off-peak option for DeepSeek)."""
    from .batching import _o
    info = c.get("info") or {}
    b = info.get("batch") or {}
    n = int(st.get("concurrency_limit") or 4)
    if b.get("status") == "no":
        if b.get("offpeak"):
            return _o("off_peak", "Run it in DeepSeek's off-peak hours", "DeepSeek has no batch API; its off-peak hours are billed at half "
                      "the peak price.", "The job moves to a time window; results come later.", "A job whose start time can move.",
                      "Schedule the run inside DeepSeek's off-peak window (see its pricing page).")
        return None
    provs = b.get("providers") or []
    if not provs:
        return None
    p = provs[0]
    names = ", ".join(dict.fromkeys(NAMES.get(x["id"], x["id"]) if x["id"] != "gateway" else f"your gateway ({x.get('host') or 'not named'})"
                                    for x in provs))
    disc = "; ".join(dict.fromkeys(f"{NAMES.get(x['id'], x['id'])}: {x.get('discount')}" for x in provs if x["id"] != "gateway" and x.get("discount")))
    hours = b.get("hours")
    dl = f"{hours:g} h (your answer)" if hours else "the deadline you set (open question " + (b.get("question") or "") + ")"
    keep = _keeps_words(p)
    partial = " Results can be read while it runs." if p.get("partial") else " Results arrive when the whole batch ends."
    minimum = f" {NAMES.get(p['id'])} takes at least {p['min']} records per job." if p.get("min") else ""
    words = (f"Build one request per item with its own id, submit them as one batch ({p.get('api')}), poll it, and read the results "
             f"by id. If it has not finished by {dl}, cancel it ({keep}) and run the rest {n} at a time (`concurrency_limit`).")
    why = (f"Nobody waits on each reply, so the same requests can run at the batch price ({disc or 'the provider’s batch price'}).")
    trade = (f"Results come back within {p.get('window') or 'hours'}, not seconds; the job splits into submit, poll and continue, "
             f"and a later step of the same run waits for the whole batch.{partial}{minimum}")
    fits = (f"An offline job whose results are read later; provider{'s' if len(provs) > 1 else ''}: {names}." +
            (f" Whether the gateway at {b['gateway'].get('host')} forwards /v1/batches is not known: answer {b['gateway']['question']} "
             f"({b['gateway'].get('command')})." if (b.get("gateway") or {}).get("question") else "") +
            (" The base URL comes from configuration: check it points at the provider." if p.get("how") == "configurable" else "") +
            ("" if hours else f" How long may it take: answer {b.get('question')}" + (f" ({b.get('command')})" if b.get("command") else "") + "."))
    before, after = _snippet(c, p)
    src = "; ".join(dict.fromkeys(x["source"] for x in provs if x.get("source")))
    return _o("provider_batch", f"Send the items to {NAMES.get(p['id'], 'the provider') if p['id'] != 'gateway' else 'the provider'}'s batch API"
              + (f" ({p.get('discount')})" if p.get("discount") and p["id"] != "gateway" else ""), why, trade, fits,
              words + (f" Provider facts checked {CX.BATCH_CHECKED}: {src}." if src else ""), before, after)


SNIP = {
    ("python", "anthropic"): ("for item in items:\n    results[item.id] = await client.messages.create(**params(item))",
                              "batch = await client.messages.batches.create(\n    requests=[{\"custom_id\": item.id, \"params\": params(item)} for item in items])\n"
                              "# poll client.messages.batches.retrieve(batch.id) until processing_status == \"ended\";\n"
                              "# past the deadline: client.messages.batches.cancel(batch.id), keep what ended, run the rest with a semaphore\n"
                              "async for row in await client.messages.batches.results(batch.id):\n    results[row.custom_id] = row.result"),
    ("python", "openai"): ("for item in items:\n    results[item.id] = client.chat.completions.create(**params(item))",
                           "lines = [json.dumps({\"custom_id\": item.id, \"method\": \"POST\", \"url\": \"/v1/chat/completions\", \"body\": params(item)})\n"
                           "         for item in items]\nf = client.files.create(file=(\"batch.jsonl\", \"\\n\".join(lines).encode()), purpose=\"batch\")\n"
                           "b = client.batches.create(input_file_id=f.id, endpoint=\"/v1/chat/completions\", completion_window=\"24h\")\n"
                           "# poll client.batches.retrieve(b.id); past the deadline: client.batches.cancel(b.id) (finished rows stay in\n"
                           "# the output file), then run the rest with bounded concurrency"),
    ("typescript", "anthropic"): ("for (const item of items) results[item.id] = await client.messages.create(params(item));",
                                  "const batch = await client.messages.batches.create({\n  requests: items.map((item) => ({ custom_id: item.id, params: params(item) })),\n});\n"
                                  "// poll client.messages.batches.retrieve(batch.id) until processing_status === 'ended';\n"
                                  "// past the deadline: client.messages.batches.cancel(batch.id), keep what ended, run the rest with p-limit\n"
                                  "for await (const row of await client.messages.batches.results(batch.id)) results[row.custom_id] = row.result;"),
    ("typescript", "openai"): ("for (const item of items) results[item.id] = await client.chat.completions.create(params(item));",
                               "const file = await client.files.create({ file: await toFile(Buffer.from(jsonl(items)), 'batch.jsonl'), purpose: 'batch' });\n"
                               "const b = await client.batches.create({ input_file_id: file.id, endpoint: '/v1/chat/completions', completion_window: '24h' });\n"
                               "// poll client.batches.retrieve(b.id); past the deadline: client.batches.cancel(b.id), keep the output file's rows,\n"
                               "// run the rest with p-limit"),
}


def _snippet(c: dict, p: dict) -> tuple[str, str]:
    from .batching import _lang as bl
    lang = bl(c)
    pid = "anthropic" if p["id"] == "anthropic" else "openai" if p["id"] in ("openai", "azure", "groq", "openrouter", "litellm", "xai") else ""
    return SNIP.get((lang, pid), ("", ""))


def finding(kind, c: dict, st: dict, root) -> dict:
    from .. import finding as mk, outcome
    from . import AREA, EVIDENCE
    from .batching import options as serial_options
    rule, info = c["rule"], c.get("info") or {}
    site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
    if rule == "handler_inline":
        return _inline_finding(kind, c, st, root)
    b = info.get("batch") or {}
    lp, call = info.get("loop") or {}, info.get("call") or {}
    reqs = info.get("requests") or []
    provs = b.get("providers") or []
    names = ", ".join(dict.fromkeys(NAMES.get(x["id"], x["id"]) if x["id"] != "gateway" else "a gateway" for x in provs))
    over = f" `{lp.get('over')}`" if lp.get("over") else " the loop"
    how = ("one at a time" if b.get("serial") else "already a few at a time" if b.get("concurrent") else "paced one at a time"
           if b.get("paced") else "per item")
    title = f"Per-item model calls nobody waits for: {names or 'the provider'}'s batch API" + (f" ({len(reqs)} requests reached from this loop)"
                                                                                               if len(reqs) > 1 else "")
    if b.get("status") == "ask":
        title = f"Per-item model calls, maybe for nobody waiting: {names or 'the provider'}'s batch API"
    summary = (f"{lp.get('function') or 'The loop'} sends a model request per item of{over} ({call.get('file')}:{call.get('line')}), {how}; "
               f"{'nobody waits on the replies' if b.get('status') == 'offline' else 'who waits is not settled by the code'}: {b.get('why')}. "
               f"Sent as one batch, the same requests cost less ({'; '.join(dict.fromkeys(str(x.get('discount')) for x in provs if x.get('discount')))}).")
    opts = []
    bo = batch_option(c, st)
    if bo:
        opts.append(bo)
    if b.get("serial"):
        rest = [o for o in serial_options({**c, "rule": "serial_calls", "info": {**info, "batch": {"status": "no"}}}, st) if o["id"] != "provider_batch"]
        if b.get("status") == "offline":
            opts += rest
        else:
            opts = rest[:1] + opts + rest[1:]
    elif b.get("status") == "ask" and b.get("how") == "mixed":
        opts.insert(0, _keep_option())     # a request handler also reaches the loop: the live calls stay first until answered
    else:
        opts.append(_keep_option())
    for o in opts:
        o["recommended"] = False
    if opts:
        opts[0]["recommended"] = True
    o = outcome(kind.name, "not_judged", f"llm.{rule}_flag_only", source="claimed",
                evidence={"loop": f"{lp.get('file')}:{lp.get('line')}", "call": f"{call.get('file')}:{call.get('line')}", "requests": len(reqs),
                          "who_waits": b.get("status"), "question": b.get("question") or ""},
                next_step=("send the requests to the provider's batch API" if b.get("status") == "offline" else
                           f"answer {b.get('question')} (how long may it take), then send the requests as a batch"))
    extra = {"llm": {"rule": rule, "api": c.get("api"), "how": c.get("how"), "provider": c.get("provider"), "model": c.get("model"),
                     "language": c.get("language"), **info},
             "rule": rule, "tags": {"area": AREA, "rule": TAGS[rule][0], "impact": TAGS[rule][1], "evidence": EVIDENCE}}
    sev = "low" if lp.get("kind") == "fixed" else "medium"
    return mk(kind.name, id=c["id"], title=title[:200], site=site, outcome=o, harm="cost", severity=sev, confidence="medium",
              summary=summary[:600], fix=RM.as_fix(opts), extra=extra)


def _keep_option() -> dict:
    from .batching import _o
    return _o("keep_live", "Keep the live calls", "Results arrive in seconds and each item can be acted on at once.",
              "The synchronous price.", "Something downstream needs the results within minutes.", "Leave the loop as it is.")


# --- handler_inline: a long call inline in a web handler, while the repository runs a queue ---------------------------------
QUEUE = [
    ("Celery", re.compile(r"^\s*(?:from|import)\s+celery\b|@(?:\w+\.)?(?:shared_)?task\b", re.M), (".py",)),
    ("RQ", re.compile(r"^\s*from\s+rq\b|^\s*import\s+rq\b", re.M), (".py",)),
    ("Dramatiq", re.compile(r"^\s*import\s+dramatiq\b|^\s*from\s+dramatiq\b", re.M), (".py",)),
    ("arq", re.compile(r"^\s*from\s+arq\b", re.M), (".py",)),
    ("Huey", re.compile(r"^\s*from\s+huey\b", re.M), (".py",)),
    ("NATS JetStream", re.compile(r"\bpull_subscribe\(|\.jetstream\(\)|jetstream\.New\(|\bJetStream\(|nats\.jetstream|js\.subscribe\(")
     , (".py", ".go", ".ts", ".js", ".rs")),
    ("Temporal", re.compile(r"^\s*from\s+temporalio\b|go\.temporal\.io/sdk|@temporalio/|io\.temporal\b|temporal_sdk_core|\btemporalio\b", re.M),
     (".py", ".go", ".ts", ".js", ".java", ".kt", ".rs")),
    ("BullMQ", re.compile(r"from\s+['\"]bullmq['\"]|require\(\s*['\"]bullmq['\"]|from\s+['\"]bull['\"]|from\s+['\"]bee-queue['\"]|"
                          r"from\s+['\"]pg-boss['\"]|from\s+['\"]graphile-worker['\"]|from\s+['\"]agenda['\"]"), (".ts", ".js", ".mjs", ".cjs")),
    ("SQS", re.compile(r"ReceiveMessageCommand|receive_message\(|sqs\.ReceiveMessage|ReceiveMessageRequest"), (".py", ".ts", ".js", ".go", ".java", ".kt")),
    ("Kafka", re.compile(r"@KafkaListener|KafkaConsumer\(|kafka\.NewReader\(|consumer\.run\(\s*\{|AIOKafkaConsumer"), (".py", ".ts", ".js", ".go", ".java", ".kt")),
    ("a job queue", re.compile(r"github\.com/hibiken/asynq|github\.com/riverqueue/river|github\.com/RichardKnop/machinery|"
                               r"faktory_worker|import\s+org\.jobrunr|@RabbitListener|import\s+faktory"),
     (".go", ".java", ".kt", ".py")),
    ("Inngest / Trigger.dev", re.compile(r"inngest\.createFunction\(|@trigger\.dev/sdk"), (".ts", ".js")),
]
# a handler that answers one message a person sent (chat, ask, reply): the reply is wanted now
CHAT_HANDLER = re.compile(r"(?i)chat|\bask|_ask|ask_|answer|reply|respond|conversation|message|complete|completion|query|search|assist")


HANDLER_FILE = re.compile(r"(?:^|/)(?:api|routes?|routers?|handlers?|controllers?|endpoints?|views)/|(?:^|/)route\.[jt]sx?$|"
                          r"(?:Controller|Resource)\.(?:java|kt)$|_(?:handler|routes?|views?)\.py$")


def _ident_of(x: str) -> str:
    return re.split(r"[.:]", x.strip())[-1] if x else ""


# a handler that already puts the work on a queue (on some path): the fix is in place
ENQUEUE = re.compile(r"\benqueue\w*\s*\(|\.add_task\(|\.delay\(|\.apply_async\(|\.send_task\(|\b\w*[qQ]ueue\w*\.(?:add|push|enqueue|send)\(|"
                     r"\.(?:add|addBulk)\(\s*['\"`][\w:-]+['\"`]\s*,|\binngest\.send\(|\btasks\.trigger\(|\bboss\.send\(")
# an in-repository job queue: a worker claims the next queued job (a jobs table, a queue module) ...
CLAIM = re.compile(r"(?i)\b(?:claim|dequeue|lease|reserve|acquire|fetch|pop|take|poll)_?(?:next_?)?(?:queued_?|pending_?)?(?:jobs?|tasks?)\w*\s*\(|"
                   r"\bdequeue\w*\s*\(|for\s+update\s+skip\s+locked|\bupdate\s+\w*(?:jobs?|tasks?|queue)\w*\s+set\s+status\b")
# ... kept in a store (SQL, an ORM, Redis, a document store), so the work runs after the request returns ...
STORED = re.compile(r"(?i)\bselect\b[^\n]*\bfrom\b|\binsert\s+into\b|\bupdate\s+\w+\s+set\b|\bprisma\.|\.query\(|\bredis\b|"
                    r"\.find(?:One|First|Many)\(|\bcollection\(|\bsqlite\b|\bpostgres\b|\bmongo\w*|\bdrizzle\b|\bknex\b|\bsession\.(?:add|commit)\(")
# ... in a loop that polls for it
POLL = re.compile(r"\bsetInterval\(|\bwhile\s*\(\s*true\s*\)|\bwhile\s+True\s*:|\bfor\s*\{|\bloop\s*\{|\bfor\s*\(\s*;\s*;\s*\)|"
                  r"\btime\.(?:sleep|NewTicker)\(|asyncio\.sleep\(|\bcron\.schedule\(|\bsetTimeout\(\s*\w*(?:tick|poll|loop)\w*")
STREAMED = re.compile(r"\bstream\s*[=:]\s*(?:True|true)\b|\.stream\(|streamText\(|streamObject\(|NewStreaming|StreamingResponse|"
                      r"EventSourceResponse|text/event-stream|stream_mode|\.astream\(|for await\b")


COMMENT_LINE = re.compile(r"\s*(?:#|//|\*|/\*|\"\"\"|''')")


MANIFESTS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile", "package.json", "go.mod", "Cargo.toml",
             "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile", "composer.json")
_ROOTS: dict = {}
HELPER_PATH = re.compile(r"(?:^|/)(?:ci|\.github|scripts?|helper_scripts|bench\w*|examples?|docs?)/")
LANG_EXTS = ((".py",), (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"), (".go",), (".rs",), (".java", ".kt", ".kts"))


DESKTOP_DEP = re.compile(r'"(?:electron|@tauri-apps/api|@tauri-apps/cli|@capacitor/core|react-native)"\s*:')


def desktop_app(root, f: str) -> str:
    """The manifest of the desktop or mobile app a file is part of ('' when none): an Electron, Tauri, Capacitor or React
    Native package. Its work runs on the user's machine while they wait; a script folder of the package does not count."""
    if re.search(r"(?i)(?:^|/)(?:scripts?|bin|tools?|evals?|bench\w*)/", f) or TO.TESTISH.search(f):
        return ""
    home = deployable(root, f)
    pj = Path(root) / home / "package.json"
    try:
        txt = pj.read_text(errors="replace") if pj.is_file() else ""
    except OSError:
        txt = ""
    return (f"{home}/package.json" if home else "package.json") if DESKTOP_DEP.search(txt) else ""


def deployable(root, f: str) -> str:
    """The folder of the app or service a file belongs to: the nearest folder above it with a package manifest; a Cargo
    workspace member belongs to its workspace (its crates are linked into one binary). '' is the repository's root."""
    parts = f.split("/")[:-1]
    for n in range(len(parts), 0, -1):
        d = "/".join(parts[:n])
        k = (str(root), d)
        if k not in _ROOTS:
            _ROOTS[k] = any((Path(root) / d / m).is_file() for m in MANIFESTS)
        if _ROOTS[k]:
            if (Path(root) / d / "Cargo.toml").is_file():
                for up in range(n - 1, -1, -1):
                    u = "/".join(parts[:up])
                    try:
                        if re.search(r"(?m)^\[workspace\]", (Path(root) / u / "Cargo.toml").read_text(errors="replace")):
                            return u
                    except OSError:
                        continue
            return d
    return ""


def queue_system(root, files: list[str], near: str | None = None) -> dict:
    """{name, file, line}: the queue or worker system the repository already runs; {} when none is seen. With `near` (a
    handler's file), only a queue in the same app or service and the same language counts: another app's queue in a
    monorepo, or a helper script's, is not one the handler can hand work to."""
    home = deployable(root, near) if near is not None else None
    if near:
        # in the handler's own language: a queue its code can hand work to, not a helper script's
        group = next((g for g in LANG_EXTS if near.endswith(g)), ())
        files = [f for f in files if f.endswith(group)] if group else files
    for name, rx, exts in QUEUE:
        for f in files:
            if not f.endswith(exts) or TO.TESTISH.search(f) or HELPER_PATH.search(f):
                continue        # a test, CI or helper script that uses the queue is not the app running it
            if home is not None and deployable(root, f) != home:
                continue
            ls = RM._lines(root, f)
            for i, x in enumerate(ls[:4000]):
                if rx.search(x) and not COMMENT_LINE.match(x):
                    return {"name": name, "file": f, "line": i + 1}
    for f in files:
        # the repository's own job queue: a worker that claims queued jobs (a jobs table, a queue module) in a polling loop
        if not f.endswith(tuple(e for g in LANG_EXTS for e in g)) or TO.TESTISH.search(f) or HELPER_PATH.search(f):
            continue
        if home is not None and deployable(root, f) != home:
            continue
        ls = RM._lines(root, f)
        code = [(i, x) for i, x in enumerate(ls[:4000]) if not COMMENT_LINE.match(x)]
        claim = next((i for i, x in code if CLAIM.search(x)), None)
        if claim is None or not any(POLL.search(x) for _, x in code):
            continue
        # the jobs are stored (a table, a key-value store), not an in-memory queue the request itself waits on
        fn = re.search(r"([A-Za-z_]\w*)\s*\(", CLAIM.search(ls[claim]).group(0))
        homes = [f] + ([g for g in files if g != f and fn and fn.group(1) in "\n".join(RM._lines(root, g)[:4000])
                        and re.search(r"(?:def|function|func|fn)\s+(?:\([^)]*\)\s*)?" + re.escape(fn.group(1)) + r"\b|"
                                      + re.escape(fn.group(1)) + r"\s*[=:]\s*(?:async\s*)?\(", "\n".join(RM._lines(root, g)[:4000]))][:3]
                       if fn else [])
        if any(STORED.search("\n".join(RM._lines(root, g)[:4000])) for g in homes):
            return {"name": f"{f.rsplit('/', 1)[-1].rsplit('.', 1)[0]} queue", "file": f, "line": claim + 1}
    return {}


def inline(sites: list[dict], st: dict, root) -> tuple[list[dict], dict]:
    """handler_inline candidates: one per send line reached inline from a web handler, when the repository runs a queue."""
    cover = {"queue": "", "handlers": 0, "flagged": 0, "streamed": 0, "short": 0, "handed_off": 0}
    if not st.get("batch_rules", True) or root is None:
        return [], cover
    try:
        from ...discover import list_files
        files = list_files(Path(root))
    except Exception:       # noqa: BLE001
        return [], cover
    q = queue_system(root, files)
    if not q:
        return [], cover
    cover["queue"] = q["name"]
    by_home: dict = {}
    from .batching import _base
    rd = TO.Reader(root, {**TO.SETTINGS, **st})
    out, seen = [], set()
    long_tok = int(st.get("inline_long_tokens") or 2000)
    long_s = float(st.get("inline_long_seconds") or 30)
    for s in sites:
        if s.get("api") == "prompt" or s.get("output"):
            continue
        v = s.get("via") or {}
        send = (v.get("file") or s.get("file"), int(v.get("line") or s.get("line") or 0))
        try:
            w = rd.waits(s)
        except Exception:       # noqa: BLE001
            w = {}
        if (w or {}).get("how") != "http":
            continue
        if PROBE.search(str(w.get("function") or "")) or PROBE.search(str(v.get("function") or s.get("function") or "")):
            cover["probe"] = cover.get("probe", 0) + 1      # a check the caller asked for and waits on by design
            continue
        if any(re.search(r"(?i)(?:^|/)(?:scripts?|bin|tools?|evals?|bench\w*)/", str(x or "")) for x in (send[0], w.get("file"))):
            continue        # a script of the repository: not a request a web handler serves
        key = (send, w.get("file"), w.get("line"))
        if key in seen:
            continue
        seen.add(key)
        cover["handlers"] += 1
        home = deployable(root, str(w.get("file") or ""))
        if home not in by_home:
            by_home[home] = queue_system(root, files, str(w.get("file") or ""))
        if not by_home[home]:
            cover["other_app"] = cover.get("other_app", 0) + 1     # the queue runs in another app of the repository
            continue
        hl = RM._lines(root, str(w.get("file") or "")) if w.get("file") else []
        hf = TO._func(hl, int(w.get("line") or 1) - 1, _lang(str(w.get("file") or ""))) if hl else None
        if hf and ENQUEUE.search("\n".join(x for x in hl[hf[0]:hf[1] + 1] if not COMMENT_LINE.match(x))):
            cover["handed_off"] += 1        # the handler already hands the work to the queue (on a setting or a path)
            continue
        try:
            cl = rd.client(s)
        except Exception:       # noqa: BLE001
            cl = {}
        span, func, _ = _texts(s, root)
        if s.get("stream") or cl.get("stream") or STREAMED.search(span):
            cover["streamed"] += 1
            continue
        why = []
        cap = s.get("cap")
        if isinstance(cap, int) and cap >= long_tok:
            why.append(f"an output limit of {cap:,} tokens")
        if s.get("thinking") or re.search(r"(?i)reasoning_?effort\s*[:=]\s*[\"'](?:medium|high)|thinking\s*[:=]\s*\{", span):
            why.append("reasoning on")
        t = cl.get("timeout")
        if cl.get("timeout_from") and not str(cl.get("timeout_from")).startswith("library") and isinstance(t, (int, float)) and t >= long_s:
            why.append(f"a {t:g} s timeout set on it")
        # a loop counts when it is on this handler's own path (not a loop of another caller of a shared wrapper)
        hfn = _ident_of(str(w.get("function") or ""))
        hl0 = RM._lines(root, str(w.get("file") or "")) if w.get("file") else []
        hf0 = TO._func(hl0, int(w.get("line") or 1) - 1, _lang(str(w.get("file") or ""))) if hl0 else None
        htext = "\n".join(hl0[hf0[0]:hf0[1] + 1]) if hf0 else ""

        def on_path(x: dict) -> bool:
            names = {_ident_of(str(y)) for y in x.get("path") or []}
            top = _ident_of(str((x.get("path") or [""])[-1]))
            return (x.get("file") == w.get("file") or bool(hfn and hfn in names)
                    or bool(top and len(top) > 3 and re.search(r"(?<![\w$])" + re.escape(top) + r"\s*\(", htext)))
        lcs = [x for x in s.get("loop_context") or [] if isinstance(x, dict) and x.get("kind") in ("per-item", "chunk") and on_path(x)]
        if not lcs or (lcs[0].get("file") != w.get("file") and HANDLER_FILE.search(str(lcs[0].get("file") or ""))):
            # the loop itself sits in another request handler's file (a route that loops over items): that handler waits on it
            other = [x for x in s.get("loop_context") or [] if isinstance(x, dict) and x.get("kind") in ("per-item", "chunk")
                     and x.get("file") != w.get("file") and HANDLER_FILE.search(str(x.get("file") or ""))]
            if other:
                lcs = other[:1]
                w = {**w, "file": other[0].get("file"), "line": other[0].get("line"),
                     "function": ((other[0].get("path") or [""])[-1] or w.get("function"))}
        if lcs:
            why.append(f"calls in a loop ({lcs[0].get('file')}:{lcs[0].get('line')})")
        elif why and CHAT_HANDLER.search(f"{w.get('function') or ''} {w.get('route') or ''}"):
            cover["chat"] = cover.get("chat", 0) + 1       # one answer a person asked for and reads now: a job does not help
            continue
        if not why:
            cover["short"] += 1
            continue
        cover["flagged"] += 1
        base = _base(s)
        out.append({**base, "id": f"{s['id']}-handler_inline-{abs(hash(key)) % 10**8}", "file": send[0], "line": send[1],
                    "symbol": v.get("function") or s.get("function") or "", "function": v.get("function") or s.get("function") or "",
                    "rule": "handler_inline", "info": {"handler": w, "queue": by_home[home], "long": why, "send": {"file": send[0], "line": send[1]},
                                                       "parsed": bool((s.get("usage") or {}).get("json") or s.get("structured"))}})
    return out, cover


def inline_words(cover: dict) -> str:
    if not cover.get("queue"):
        return "Inline calls in web handlers: no queue or worker system found, not read" if cover else ""
    why = [f"{cover[k]} {w}" for k, w in (("streamed", "streamed"), ("short", "short"), ("other_app", "in an app without a queue"), ("probe", "a check the caller waits on"))
           if cover.get(k)]
    return (f"Inline calls in web handlers ({cover['queue']} present): {cover.get('handlers', 0)} read, {cover.get('flagged', 0)} long"
            + (" (not flagged: " + ", ".join(why) + ")" if why else ""))


def _inline_finding(kind, c: dict, st: dict, root) -> dict:
    from .. import finding as mk, outcome
    from . import AREA, EVIDENCE
    from .batching import _o
    info = c.get("info") or {}
    h, q, snd = info.get("handler") or {}, info.get("queue") or {}, info.get("send") or {}
    long_ = ", ".join(info.get("long") or [])
    title = f"Long model call inline in a web handler, while the repository runs {q.get('name')}"
    summary = (f"Handler {h.get('function') or ''} ({h.get('file')}:{h.get('line')}) waits on a non-streamed model call "
               f"({snd.get('file')}:{snd.get('line')}; {long_}). The caller and a server worker are held for the whole reply, and a proxy "
               f"or client timeout can cut it. The repository already runs {q.get('name')} ({q.get('file')}:{q.get('line')}).")
    queue = _o("queue", f"Move the call to the {q.get('name')} workers", "The request returns at once (202 and a job id); the worker makes the "
               "call and stores the result; the client polls or is notified.", "A job table or status key, and a poll or a push to the "
               "client; the result is no longer in the response.", "The caller is a service or a page that can poll; the reply is parsed "
               "into data, not read as it is written.", f"Enqueue a job on the existing {q.get('name')} system, return its id, and serve the "
               "result from a status endpoint.")
    stream = _o("stream", "Stream the reply", "The first tokens reach the caller in about a second and no idle timeout cuts the reply.",
                "The caller must read a stream; a parsed (JSON) reply is usable only at the end.", "A person reads the text as it comes.",
                "Ask for a streamed reply and forward it (server-sent events or a chunked response).")
    opts = [queue, stream] if info.get("parsed") else [stream, queue]     # parsed data: no use reading it as it streams
    opts[0]["recommended"] = True
    o = outcome(kind.name, "not_judged", "llm.handler_inline_flag_only", source="claimed",
                evidence={"handler": f"{h.get('file')}:{h.get('line')}", "send": f"{snd.get('file')}:{snd.get('line')}", "queue": q.get("name")},
                next_step=f"move the call to the {q.get('name')} workers, or stream it")
    extra = {"llm": {"rule": "handler_inline", "api": c.get("api"), "how": c.get("how"), "provider": c.get("provider"), "model": c.get("model"),
                     "language": c.get("language"), **info},
             "rule": "handler_inline", "tags": {"area": AREA, "rule": TAGS["handler_inline"][0], "impact": TAGS["handler_inline"][1],
                                                "evidence": EVIDENCE}}
    return mk(kind.name, id=c["id"], title=title[:200], site={"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""},
              outcome=o, harm="speed", severity="medium", confidence="medium", summary=summary[:600], fix=RM.as_fix(opts), extra=extra)
