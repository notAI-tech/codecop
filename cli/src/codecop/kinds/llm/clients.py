"""Model clients beyond the first ones timeouts.py was built with: their documented timeout and retry defaults, the option
names that change them, and the fix snippets in each client's own API. Data, merged into timeouts.CLIENTS, SET_TIMEOUT and
NO_SDK_RETRY.

Each default was read from the client's source or official docs on 2026-12-09 (trail learning "llm kind: more model
clients"). A client whose default could not be checked is marked `tknown=False` (timeout) or `retries=None`: it is
counted as "read, value unknown" and never flagged on that value. Frameworks that wrap a provider carry their own
defaults, which often differ from the SDK they wrap (LangChain's Gemini model asks for 6 attempts; LangChain.js turns the
SDK's retries off and retries 6 times itself; Spring AI 1.x retries 10 times around a client with no timeout).

Row keys (as timeouts.CLIENTS): call / imp / ctor / tkey / rkey / per_call / how / ctx, plus
  tscale    multiply a timeout read from `tkey` (seconds after timeouts.seconds: TS numbers are taken as ms) by this
  rattempts the number set with `rkey` counts attempts, not retries (retries = n - 1)
  tknown    False: the library default timeout is not known (version or engine dependent); counted, never flagged
  resolve   a function (root, files, f, text) -> {overrides} or None that reads what the source alone does not say (the
            framework's version, the provider behind it, a property file); None from it means the defaults are not known
"""

from __future__ import annotations

import re
from pathlib import Path


def _c(timeout, retries, words, **kw) -> dict:
    return {"timeout": timeout, "retries": retries, "words": words, **kw}


# --- build files and property files: what a JVM framework's defaults depend on ------------------------------------------

BUILD = re.compile(r"(?:^|/)(?:pom\.xml|build\.gradle(?:\.kts)?|libs\.versions\.toml|gradle\.properties)$")
PROPS = re.compile(r"(?:^|/)application[\w-]*\.(?:ya?ml|properties)$")
_cache: dict = {}


def _texts(root, rx) -> str:
    key = (str(root), rx.pattern)
    if key not in _cache:
        out = []
        try:
            from ...discover import list_files
            for rel in list_files(Path(root)):
                if rx.search(rel) and "/test/" not in rel:
                    try:
                        out.append((Path(root) / rel).read_text(errors="replace")[:200_000])
                    except OSError:
                        pass
        except Exception:       # noqa: BLE001 -- the build files are never worth a failed scan
            pass
        _cache[key] = "\n".join(out)
    return _cache[key]


def major(root, names: str) -> int | None:
    """The major version of a JVM library in the build files: `<spring-ai.version>1.0.0</...>`, `spring-ai-bom:1.1.2`,
    `langchain4j = "1.0.1"`, `langchain4jVersion=0.36.2`. None when not written there (a parent BOM, a variable elsewhere)."""
    txt = _texts(root, BUILD)
    m = re.search(rf"(?i)(?:{names})[\w.-]*(?:\.version|Version|_version)?\s*(?:>|=|:|\s)\s*[\"']?(\d+)\.\d+", txt)
    if not m:       # Maven: `<artifactId>spring-ai-bom</artifactId> <version>1.0.0</version>` in one dependency
        m = re.search(rf"(?i)<artifactId>\s*(?:{names})[\w.-]*\s*</artifactId>\s*(?:<(?!/dependency)[^>]+>[^<]*</[^>]+>\s*)??"
                      rf"<version>\s*(\d+)\.\d+", txt)
    return int(m.group(1)) if m else None


def prop(root, key: str) -> str | None:
    """A Spring / Quarkus property's value from application*.properties or .yml (`a.b.c=v`, or nested YAML keys)."""
    txt = _texts(root, PROPS)
    m = re.search(rf"^\s*{re.escape(key)}\s*[=:]\s*([^\s#]+)", txt, re.M)
    if m:
        return m.group(1)
    parts = key.split(".")      # YAML: the last key under its parents, read loosely (its indentation is not checked)
    m = re.search(r"^\s*" + r":\s*\n(?:[^\n]*\n)*?\s*".join(re.escape(p) for p in parts) + r"\s*:\s*([^\s#]+)", txt, re.M)
    return m.group(1) if m else None


# JSON mode set in the configuration a JVM framework builds its chat model from (Spring AI
# `spring.ai.openai.chat.options.response-format.type=JSON_OBJECT`, `spring.ai.ollama.chat.options.format=json`,
# quarkus-langchain4j / langchain4j starters `...chat-model.response-format=json_object`); YAML read loosely
JSON_MODE_PROP = re.compile(r"(?im)^\s*(?:spring\.ai\.[\w.-]*chat\.options|(?:quarkus\.)?langchain4j\.[\w.-]*chat-model)\."
                            r"(?:response-format(?:\.type)?|format)\s*[=:]\s*[\"']?json")
JSON_MODE_YAML = re.compile(r"(?im)^\s*(?:response-format|format)\s*:\s*(?:\n\s*type\s*:\s*)?[\"']?json")
JSON_MODE_YAML_ROOT = re.compile(r"(?m)^\s*(?:langchain4j|ai)\s*:\s*$")


def json_mode_prop(root) -> bool:
    """The framework's chat model is configured for JSON output in application*.properties / .yml."""
    txt = _texts(root, PROPS)
    return bool(JSON_MODE_PROP.search(txt) or JSON_MODE_YAML.search(txt) and JSON_MODE_YAML_ROOT.search(txt))


def _ctor_no_retry(text: str) -> bool:
    """The file builds a Spring AI OpenAI / Anthropic model with `new OpenAiEmbeddingModel(..)` (chat too) whose arguments
    name no RetryTemplate, and builds none with a builder."""
    if re.search(r"\b(?:OpenAi|Anthropic)(?:Chat|Embedding)Model\s*\.\s*builder\s*\(", text):
        return False
    for mm in re.finditer(r"\bnew\s+(?:OpenAi|Anthropic)(?:Chat|Embedding)Model\s*\(", text):
        depth, i = 1, mm.end()
        while i < len(text) and depth and i - mm.end() < 2000:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        if not re.search(r"(?i)retry", text[mm.end():i]):
            return True
    return False


def _spring_ai(root, files, f, text):
    """Spring AI: 1.x sends through RestClient (no timeout of its own; Spring Boot's client defaults decide) inside a
    RetryTemplate of 10 attempts (`spring.ai.retry.max-attempts`); 2.x wraps openai-java (60 s, 3 retries,
    `spring.ai.openai.timeout` / `max-retries`) or anthropic-sdk-java (60 s, 2). Other providers: not known."""
    build = _texts(root, BUILD)
    prov = next((p for p, rx in (("openai", r"spring-ai-(?:starter-model-)?openai|spring-ai-openai"),
                                  ("anthropic", r"spring-ai-(?:starter-model-)?anthropic|spring-ai-anthropic"))
                 if re.search(rx, build)), "")
    others = re.search(r"spring-ai-(?:starter-model-)?(?:ollama|mistral|azure|bedrock|vertex|google|deepseek|zhipu|minimax|moonshot)|"
                       r"spring-ai-alibaba|dashscope", build)
    v = major(root, r"spring-ai|springAi|spring\.ai")
    if not prov or others or v is None:
        return None
    if v >= 2:
        t, r = (60, 3) if prov == "openai" else (60, 2)
        pt, pr = prop(root, f"spring.ai.{prov}.timeout"), prop(root, f"spring.ai.{prov}.max-retries")
        out = {"timeout": t, "retries": r, "words": f"Spring AI 2.x over the {prov} Java SDK ({t} s, {r} retries by default)"}
        if pr and pr.isdigit():
            out.update(retries=int(pr), retries_from="spring.ai property")
        if pt:
            out.update(timeout_set=True, timeout_from=f"spring.ai.{prov}.timeout={pt}")
        return out
    pa = prop(root, "spring.ai.retry.max-attempts")
    if _ctor_no_retry(text):
        # a model the code builds with its constructor and no RetryTemplate (`new OpenAiEmbeddingModel(api)`) gets 1.x's
        # RetryUtils.DEFAULT_RETRY_TEMPLATE (10 attempts); the spring.ai.retry properties only configure the Boot-built beans
        return {"timeout": None, "tknown": False, "retries": 9, "retries_from": "library default (a model built with new and no RetryTemplate)",
                "words": "Spring AI 1.x (a model built with its constructor: RetryUtils.DEFAULT_RETRY_TEMPLATE, 10 attempts, "
                         "transient errors only: 5xx and I/O, not 4xx)"}
    n = int(pa) if pa and pa.isdigit() else 10
    return {"timeout": None, "tknown": False, "retries": n - 1,
            "words": f"Spring AI 1.x (RestClient with Spring Boot's client defaults; a RetryTemplate of {n} attempts, "
                     "transient errors only: 5xx and I/O, not 4xx)", **({"retries_from": "spring.ai.retry.max-attempts"} if pa else {})}


LC4J_MODELS = r"(?:OpenAi|Anthropic|GoogleAiGemini|Ollama)ChatModel"


def _lc4j(root, files, f, text):
    """langchain4j 1.x: OpenAi/Anthropic/GoogleAiGemini/Ollama ChatModel builders default to a 60 s read timeout (15 s
    connect) and 2 retries (408, 429, 5xx, I/O). Other providers, streaming models and 0.x: not known."""
    v = major(root, r"langchain4j")
    if v is not None and v < 1:
        return None
    found = set()
    for g in [f] + [x for x in files if x != f][:400]:
        try:
            t = text if g == f else (Path(root) / g).read_text(errors="replace")
        except OSError:
            continue
        found |= set(re.findall(r"\b(\w*ChatModel)\.builder\(\)", t))
        if found and g == f:
            break
    if not found or any(not re.fullmatch(LC4J_MODELS, x) for x in found):
        return None     # a provider or a streaming model whose defaults were not checked, or no builder in the code
    return {}


def _ktor(root, files, f, text):
    """Ktor: no request timeout of its own; the CIO engine ends a request after 15 s unless the HttpTimeout plugin is
    installed (then none unless set); the OkHttp engine keeps OkHttp's 10 s. No retries unless HttpRequestRetry is
    installed (3 then). Another or an unnamed engine: not known."""
    retry = 3 if re.search(r"install\(\s*HttpRequestRetry\b", text) else 0
    if re.search(r"install\(\s*HttpTimeout\b", text):
        return {"timeout": None, "retries": retry, "words": "Ktor with the HttpTimeout plugin (none unless requestTimeoutMillis is set)"}
    if re.search(r"HttpClient\(\s*CIO\b", text):
        return {"timeout": 15, "retries": retry, "words": "Ktor's CIO engine (requestTimeout 15 s by default)"}
    if re.search(r"HttpClient\(\s*OkHttp\b", text):
        return {"timeout": 10, "retries": retry, "words": "Ktor's OkHttp engine (OkHttp's 10 s read timeout)"}
    return None


def _quarkus(root, files, f, text):
    """quarkus-langchain4j 2.x: `quarkus.langchain4j.timeout` 10 s by default, max-retries 1 (one attempt). 1.x: not checked."""
    v = major(root, r"quarkus-langchain4j")
    if v is None or v < 2:
        return None
    t = prop(root, "quarkus.langchain4j.openai.timeout") or prop(root, "quarkus.langchain4j.timeout")
    return {"timeout_set": True, "timeout_from": f"quarkus.langchain4j timeout={t}"} if t else {}


def _langchaingo(root, files, f, text):
    """langchaingo's openai, anthropic and ollama models use http.DefaultClient (no timeout) and do not retry; googleai
    wraps generative-ai-go, whose defaults were not checked."""
    other = re.compile(r"langchaingo/llms/(?:googleai|vertex|bedrock|mistral|huggingface|cohere|watsonx|cloudflare|ernie|maritaca)")
    for g in files[:2000]:      # a provider picked at run time may be any the repository imports
        try:
            if other.search((Path(root) / g).read_text(errors="replace")):
                return None
        except OSError:
            continue
    return {}


def _llamaindex(cls_mod: str):
    """LlamaIndex's OpenAI-family classes (llama-index-llms-openai and the classes built on it, llama-index-embeddings-openai):
    their defaults apply only when the repository builds one of them (another provider's class has its own)."""
    rx = re.compile(rf"^\s*from\s+llama_index\.{cls_mod}\b", re.M)

    def read(root, files, f, text):
        for g in files[:3000]:
            try:
                if rx.search((Path(root) / g).read_text(errors="replace")):
                    return {}
            except OSError:
                continue
        return None
    return read


# --- the rows -----------------------------------------------------------------------------------------------------------

TO_PY = r"\b(?:timeout|request_timeout)\s*="
EXTRA = {
    "python": [
        ("langchain_google_genai", _c(None, 5, "LangChain ChatGoogleGenerativeAI (no timeout; max_retries 6 attempts, 5 retries)",
                                      call=None, how="langchain", ctor=r"\bChatGoogleGenerativeAI\(", tkey=TO_PY,
                                      rkey=r"\b(?:max_retries|retries)\s*=", rattempts=True)),
        ("langchain_groq", _c(None, 2, "LangChain ChatGroq (request_timeout None is passed to Groq: no timeout; 2 retries)",
                              call=None, how="langchain", ctor=r"\bChatGroq\(", tkey=TO_PY, rkey=r"\bmax_retries\s*=")),
        ("langchain_ollama", _c(None, 0, "LangChain ChatOllama (the ollama client: no timeout, no retries)",
                                call=None, how="langchain", ctor=r"\bChatOllama\(", tkey=r"\btimeout\b")),
        ("langchain_mistral", _c(120, 4, "LangChain ChatMistralAI (120 s; 5 attempts on connection errors and timeouts)",
                                 call=None, how="langchain", ctor=r"\bChatMistralAI\(", tkey=r"\btimeout\s*=", rkey=r"\bmax_retries\s*=",
                                 rattempts=True)),
        ("langchain_bedrock", _c(60, 2, "LangChain ChatBedrock / ChatBedrockConverse (botocore: 60 s read, 3 attempts)",
                                 call=None, how="langchain", ctor=r"\bChatBedrock(?:\w*)\(", tkey=r"\b(?:timeout|read_timeout)\s*=",
                                 rkey=r"\bmax_retries\s*=")),
        ("groq_py", _c(60, 2, "the Groq Python SDK (60 s read, 2 retries by default)",
                       call=r"\.chat\.completions\.(?:create|parse)\s*[(,]", imp=r"^\s*(?:from\s+groq\b|import\s+groq\b)",
                       ctor=r"\b(?:Async)?Groq\(", tkey=r"\btimeout\s*=", rkey=r"\bmax_retries\s*=")),
        ("mistral_py", _c(300, 0, "the Mistral Python SDK (300 s per chat call, no retries unless retry_config is set)",
                          call=r"\.chat\.(?:complete|stream)(?:_async)?\s*[(,]", imp=r"^\s*(?:from\s+mistralai\b|import\s+mistralai\b)",
                          ctor=r"\bMistral\(", tkey=r"\btimeout_ms\s*=", tscale=0.001)),
        ("cohere_py", _c(300, 2, "the Cohere Python SDK (300 s, 2 retries by default)",
                         call=r"\.chat(?:_stream)?\s*\(", imp=r"^\s*(?:from\s+cohere\b|import\s+cohere\b)", ctor=r"\bcohere\.(?:Async)?ClientV?2?\(|"
                         r"\b(?:Async)?ClientV2\(", tkey=r"\btimeout\s*=|[\"']timeout[\"']\s*:", rkey=r"\bmax_retries\s*=|[\"']max_retries[\"']\s*:")),
        ("ollama_py", _c(None, 0, "the ollama Python client (no timeout, no retries)",
                         call=r"\b(?:\w+\.)*(?:chat|generate)\s*\(", imp=r"^\s*(?:from\s+ollama\b|import\s+ollama\b)",
                         ctor=r"\bollama\.(?:Async)?Client\(|(?<![\w.])(?:Async)?Client\(", tkey=r"\btimeout\s*=")),
        ("together_py", _c(None, None, "the Together Python SDK (v2: 60 s and 2 retries; the legacy v1: 600 s and 5; the version is not read)",
                           call=r"\.chat\.completions\.create\s*[(,]", imp=r"^\s*(?:from\s+together\b|import\s+together\b)",
                           ctor=r"\b(?:Async)?Together\(", tkey=r"\btimeout\s*=", rkey=r"\bmax_retries\s*=", tknown=False)),
        # LlamaIndex: OpenAIEmbedding (60 s, max_retries 10) and the OpenAI LLM class with OpenAILike / OpenRouter (60 s, 3)
        ("llamaindex_openai_embed", _c(60, 10, "LlamaIndex OpenAIEmbedding (60 s; max_retries 10)", call=r"\.a?retrieve\(|_embedding\w*\(|\.a?run\(",
                                       how="llamaindex", imp=r"llama_index", ctor=r"\b(?:Azure)?OpenAIEmbedding\(", tkey=r"\btimeout\s*=",
                                       rkey=r"\bmax_retries\s*=", resolve=_llamaindex(r"embeddings\.(?:azure_)?openai"))),
        ("llamaindex_openai", _c(60, 3, "LlamaIndex OpenAI / OpenAILike / OpenRouter (60 s; max_retries 3)",
                                 call=r"\.a?(?:chat|complete|query|predict|stream_chat|stream_complete|astream_chat|structured_predict)\w*\(",
                                 how="llamaindex", imp=r"llama_index", ctor=r"\b(?:Azure)?(?:OpenAI|OpenAILike|OpenRouter)\(", tkey=r"\btimeout\s*=",
                                 rkey=r"\bmax_retries\s*=", resolve=_llamaindex(r"llms\.(?:openai|openai_like|openrouter|azure_openai)"))),
        ("agent_sdk_py", _c(600, 10, "the Claude Agent SDK (the Claude Code CLI: API_TIMEOUT_MS 600 s per attempt to the first "
                                     "byte, CLAUDE_CODE_MAX_RETRIES 10)",
                            call=None, how="agent_sdk", tkey=r"[\"']API_TIMEOUT_MS[\"']\s*:", tscale=0.001,
                            rkey=r"[\"']CLAUDE_CODE_MAX_RETRIES[\"']\s*:\s*[\"']?", per_call=True)),
    ],
    "typescript": [
        # LangChain.js: ChatOpenAI / ChatAnthropic build the provider SDK client with maxRetries 0 and no timeout of their
        # own (the SDK's 10 min stands), and retry through AsyncCaller (maxRetries 6). Models built in a factory too.
        ("langchain_openai_ts", _c(600, 6, "LangChain.js ChatOpenAI (the OpenAI SDK's 600 s; LangChain's own 6 retries)",
                                   call=None, how="langchain", ctor=r"\bnew\s+(?:Azure)?ChatOpenAI\(|\bnew\s+ChatDeepSeek\w*\(",
                                   tkey=r"\btimeout\s*:", rkey=r"\bmaxRetries\s*:")),
        ("langchain_anthropic_ts", _c(600, 6, "LangChain.js ChatAnthropic (the Anthropic SDK's 600 s; LangChain's own 6 retries)",
                                      call=None, how="langchain", ctor=r"\bnew\s+ChatAnthropic\(", tkey=r"\btimeout\s*:",
                                      rkey=r"\bmaxRetries\s*:")),
        ("genai_ts", _c(None, 0, "@google/genai (no timeout: Node's fetch limits are turned off; no retries unless retryOptions is set)",
                        call=r"\.models\.generateContent(?:Stream)?\(|\.sendMessage(?:Stream)?\(", imp=r"[\"']@google/genai[\"']",
                        ctor=r"\bnew\s+GoogleGenAI\(", tkey=r"\btimeout\s*:", rkey=r"\battempts\s*:", rattempts=True)),
        ("generative_ai_ts", _c(None, 0, "@google/generative-ai (no timeout unless requestOptions.timeout; no retries)",
                                call=r"\.generateContent(?:Stream)?\(|\.sendMessage(?:Stream)?\(", imp=r"[\"']@google/generative-ai[\"']",
                                tkey=r"\btimeout\s*:|\bsignal\b", per_call=True)),
        ("groq_ts", _c(60, 2, "groq-sdk (60 s, 2 retries by default)", call=r"\.chat\.completions\.create\(",
                       imp=r"[\"']groq-sdk[\"']", ctor=r"\bnew\s+Groq\(", tkey=r"\btimeout\s*:", rkey=r"\bmaxRetries\s*:")),
        ("together_ts", _c(60, 2, "together-ai (60 s, 2 retries by default)", call=r"\.chat\.completions\.create\(",
                           imp=r"[\"']together-ai[\"']", ctor=r"\bnew\s+Together\(", tkey=r"\btimeout\s*:", rkey=r"\bmaxRetries\s*:")),
        ("mistral_ts", _c(300, 0, "@mistralai/mistralai (300 s per chat call, no retries unless retryConfig is set)",
                          call=r"\.chat\.(?:complete|stream)\(", imp=r"[\"']@mistralai/mistralai[\"']", ctor=r"\bnew\s+Mistral\(",
                          tkey=r"\btimeoutMs\s*:")),
        ("cohere_ts", _c(300, 2, "cohere-ai (300 s, 2 retries by default)", call=r"\.chat(?:Stream)?\(", imp=r"[\"']cohere-ai[\"']",
                         ctor=r"\bnew\s+Cohere(?:Client)?V?2?\(", tkey=r"\btimeoutInSeconds\s*:", tscale=1000, rkey=r"\bmaxRetries\s*:")),
        ("ollama_ts", _c(300, 0, "ollama-js (Node's fetch: 300 s to headers and between chunks; no retries)", call=r"\.(?:chat|generate)\(",
                         imp=r"from\s+[\"']ollama(?:/browser)?[\"']|require\([\"']ollama[\"']\)", per_call=True)),
        ("agent_sdk_ts", _c(600, 10, "the Claude Agent SDK (the Claude Code CLI: API_TIMEOUT_MS 600 s per attempt to the first "
                                     "byte, CLAUDE_CODE_MAX_RETRIES 10)",
                            call=None, how="agent_sdk", tkey=r"\bAPI_TIMEOUT_MS\s*:", tscale=1,
                            rkey=r"\bCLAUDE_CODE_MAX_RETRIES\s*:\s*[\"'`]?", per_call=True)),
        # AWS SDK for JavaScript v3: standard retry mode, 3 attempts. The HTTP handler's request timeout depends on the
        # handler and the SDK version, so it is counted as not known.
        ("bedrock_ts", _c(None, 2, "@aws-sdk/client-bedrock-runtime (3 attempts in standard mode; the default timeout depends on the HTTP handler)",
                          call=r"\.send\(\s*new\s+(?:InvokeModelWithResponseStream|InvokeModel|ConverseStream|Converse)Command\(",
                          imp=r"[\"']@aws-sdk/client-bedrock-runtime[\"']", ctor=r"\bnew\s+BedrockRuntimeClient\(",
                          tkey=r"\brequestTimeout\s*:", rkey=r"\bmaxAttempts\s*:", rattempts=True, tknown=False)),
        ("ky", _c(10, 0, "ky (10 s per attempt; POST is not retried)", call=r"\bky(?:\.post|\.create\([^)]*\)\.post)?\(",
                  imp=r"from\s+[\"']ky[\"']", tkey=r"\btimeout\s*:", per_call=True)),
        ("got", _c(None, 0, "got (no timeout; POST is not retried)", call=r"\bgot(?:\.post)?\(", imp=r"from\s+[\"']got[\"']",
                   tkey=r"\btimeout\s*:", per_call=True)),
    ],
    "go": [
        ("genai_go", _c(None, 0, "google.golang.org/genai (an http.Client{} with no timeout; no retries unless RetryOptions)",
                        call=r"\.Models\.(?:GenerateContent(?:Stream)?|EmbedContent)\(|\bgenai\.EmbedContentConfig\{|\.SendMessage(?:Stream)?\(", imp=r"google\.golang\.org/genai",
                        ctor=r"\bgenai\.NewClient\(", tkey=r"\bTimeout\s*:", ctx=True)),
        ("langchaingo", _c(None, 0, "langchaingo (http.DefaultClient: no timeout; no retries)",
                           call=r"\.GenerateContent\(|\bllms\.GenerateFromSinglePrompt\(|\.Call\(", imp=r"github\.com/tmc/langchaingo/llms",
                           ctor=r"\bWithHTTPClient\(", tkey=r"WithHTTPClient\(", ctx=True, resolve=_langchaingo)),
        ("bifrost", _c(300, 0, "Bifrost (300 s request timeout, MaxRetries 0 by default)",
                       call=r"\.(?:ChatCompletion|Responses|TextCompletion)(?:Stream)?Request\(", imp=r"github\.com/maximhq/bifrost",
                       ctor=r"\bNetworkConfig\{", tkey=r"\bDefaultRequestTimeoutInSeconds\s*:", rkey=r"\bMaxRetries\s*:", ctx=True)),
        ("bedrock_go", _c(None, 2, "aws-sdk-go-v2 Bedrock Runtime (no overall or read timeout; 3 attempts in standard mode)",
                          call=r"\.(?:InvokeModel|InvokeModelWithResponseStream|Converse|ConverseStream)\(",
                          imp=r"aws-sdk-go-v2/service/bedrockruntime", ctor=r"\bbedrockruntime\.NewFromConfig\(",
                          tkey=r"\.WithTimeout\(|\bTimeout\s*:", rkey=r"RetryMaxAttempts\s*[:=(]\s*", rattempts=True, ctx=True)),
        # eino: the chat model's provider component and the HTTPClient it is given set the timeout and retries
        ("eino_go", _c(None, None, "CloudWeGo eino chat model (timeout and retries set by the provider component it wraps)",
                       call=r"\.(?:Generate|Stream|Run|Query)\(", imp=r"github\.com/cloudwego/eino\b", tknown=False, ctx=True)),
        ("resty", _c(None, 0, "resty (no timeout, no retries by default)", call=r"\.(?:Post|Execute)\(", imp=r"github\.com/go-resty/resty",
                     ctor=r"\bresty\.New\(\)", tkey=r"\.SetTimeout\(", rkey=r"\.SetRetryCount\(", ctx=True)),
    ],
    "rust": [
        ("ollama_rs", _c(None, 0, "ollama-rs (reqwest::Client::new(): no timeout; no retries)",
                         call=r"\.send_chat_messages\w*\(|\.generate\w*\(", imp=r"\bollama_rs::", ctor=r"\.reqwest_client\(",
                         tkey=r"\.timeout\(")),
        ("openai_api_rs", _c(None, 0, "openai-api-rs (no timeout unless with_timeout; no retries)",
                             call=r"\.chat_completion\w*\(", imp=r"\bopenai_api_rs::", ctor=r"OpenAIClient::builder\(\)",
                             tkey=r"\.with_timeout\(")),
        ("rig", _c(None, None, "rig (a reqwest client with no timeout)", call=r"\.(?:prompt(?:_typed)?|stream_prompt|chat|stream_chat|extract)\s*(?:::<[^>]*>)?\(|\.completion\(|\.send\(\)",
                   imp=r"\brig(?:_core)?::", tkey=r"\.timeout\(")),
        ("bedrock_rs", _c(None, 2, "aws-sdk-bedrockruntime (a 3.1 s connect timeout only; 3 attempts in standard mode)",
                          call=r"\.(?:invoke_model|invoke_model_with_response_stream|converse|converse_stream)\(\)",
                          imp=r"\baws_sdk_bedrockruntime\b", tkey=r"\.(?:operation_timeout|operation_attempt_timeout|read_timeout)\(",
                          rkey=r"\.with_max_attempts\(", rattempts=True)),
        ("ureq", _c(None, 0, "ureq (no read timeout by default; POST is not retried)", call=r"\.send_json\(|\.send_string\(|\.send\(",
                    imp=r"\bureq::", tkey=r"\.timeout(?:_global|_read|_recv_response|_per_call)?\(", per_call=True)),
    ],
    "java": [
        ("spring_ai", _c(None, None, "Spring AI", call=r"\.call\(|\.stream\(|\.content\(\)|\.entity\(|\.embed(?:All|ForResponse)?\(|"
                         r"[vV]ectorStore\w*(?:\(\))?\s*\.\s*(?:add|accept|similaritySearch)\(|\.(?:transform|expand)\(",
                         imp=r"org\.springframework\.ai\.",
                         tkey=None, resolve=_spring_ai)),
        ("quarkus_lc4j", _c(10, 0, "quarkus-langchain4j (10 s; max-retries 1: a single attempt)", call=None,
                            imp=r"io\.quarkiverse\.langchain4j|@RegisterAiService", tkey=None, resolve=_quarkus)),
        ("langchain4j", _c(60, 2, "langchain4j 1.x (60 s read and 15 s connect, 2 retries by default)",
                           call=None, imp=r"dev\.langchain4j",
                           ctor=LC4J_MODELS + r"\.builder\(\)", tkey=r"\.timeout\(", rkey=r"\.maxRetries\(", resolve=_lc4j)),
        ("anthropic_java", _c(600, 2, "anthropic-sdk-java (10 min, 2 retries by default)", call=r"\.messages\(\)\.create\(",
                              imp=r"import\s+com\.anthropic\.", tkey=r"\.timeout\(", rkey=r"\.maxRetries\(")),
        ("genai_java", _c(None, 4, "google java-genai (no timeout; 5 attempts on 408, 429, 5xx by default)",
                          call=r"\.models\.generateContent(?:Stream)?\(", imp=r"import\s+com\.google\.genai\.", tkey=r"\.timeout\(",
                          rkey=r"\.attempts\(", rattempts=True)),
        ("azure_openai_java", _c(60, 3, "azure-ai-openai (azure-core: 60 s response timeout, 3 retries)",
                                 call=r"\.getChatCompletions(?:Stream)?\(", imp=r"import\s+com\.azure\.ai\.openai\.",
                                 tkey=r"\.responseTimeout\(|\.setResponseTimeout\(", rkey=r"maxRetries|\.retryOptions\(")),
        ("bedrock_java", _c(30, 2, "AWS SDK for Java v2 Bedrock Runtime (30 s socket read, 3 attempts in standard mode)",
                            call=r"\.(?:invokeModel|invokeModelWithResponseStream|converse|converseStream)\(",
                            imp=r"software\.amazon\.awssdk\.services\.bedrockruntime", tkey=r"\.(?:apiCallTimeout|socketTimeout|readTimeout)\(",
                            rkey=r"\.numRetries\(|\.maxAttempts\(")),
        # JDK `URLConnection.setReadTimeout` javadoc (Java SE 21): "A timeout of zero is interpreted as an infinite timeout",
        # and zero is the default (connect too); no retries. readTimeout is in ms and bounds each read, not the whole reply.
        ("http_url_connection", _c(None, 0, "HttpURLConnection or HttpsURLConnection (connect and read timeouts 0 = none by default)",
                                   call=r"\.(?:outputStream|getOutputStream\(\))", imp=r"\bHttps?URLConnection\b",
                                   tkey=r"\.readTimeout\s*=|\.setReadTimeout\(", tscale=0.001)),
        ("ktor", _c(None, None, "Ktor client", call=r"\.(?:post|preparePost|request)\(", imp=r"\bio\.ktor\.client\b",
                    tkey=r"\brequestTimeoutMillis\s*=", per_call=True, resolve=_ktor)),
        ("rest_template", _c(None, 0, "Spring RestTemplate (SimpleClientHttpRequestFactory: no read timeout)",
                             call=r"\.(?:postForObject|postForEntity|exchange)\(", imp=r"\bRestTemplate\b",
                             ctor=r"\bnew\s+RestTemplate\(|RestTemplateBuilder", tkey=r"(?i)ReadTimeout\(")),
        ("webclient", _c(None, 0, "Spring WebClient on Reactor Netty (no response timeout by default)",
                         call=r"\.(?:post|retrieve|exchangeToMono|bodyToMono)\(", imp=r"\bWebClient\b",
                         tkey=r"\.responseTimeout\(|\.timeout\(\s*Duration")),
    ],
}

SET_TIMEOUT = {
    "langchain_google_genai": ("ChatGoogleGenerativeAI(model=...)", "ChatGoogleGenerativeAI(model=..., timeout=120)"),
    "langchain_groq": ("ChatGroq(model=...)", "ChatGroq(model=..., timeout=120)"),
    "langchain_ollama": ("ChatOllama(model=...)", "ChatOllama(model=..., client_kwargs={\"timeout\": 120})"),
    "langchain_mistral": ("ChatMistralAI(model=...)", "ChatMistralAI(model=..., timeout=120)"),
    "langchain_bedrock": ("ChatBedrockConverse(model=...)", "ChatBedrockConverse(model=..., config=Config(read_timeout=300, connect_timeout=10))"),
    "groq_py": ("client = Groq()", "client = Groq(timeout=httpx.Timeout(120.0, connect=10.0))"),
    "mistral_py": ("client = Mistral(api_key=key)", "client = Mistral(api_key=key, timeout_ms=120_000)"),
    "cohere_py": ("co = cohere.ClientV2()", "co = cohere.ClientV2(timeout=120)"),
    "ollama_py": ("client = ollama.Client()", "client = ollama.Client(timeout=120)"),
    "agent_sdk_py": ("ClaudeAgentOptions(...)", "ClaudeAgentOptions(..., env={\"API_TIMEOUT_MS\": \"120000\"})"),
    "langchain_openai_ts": ("new ChatOpenAI({ model })", "new ChatOpenAI({ model, timeout: 120_000 })"),
    "langchain_anthropic_ts": ("new ChatAnthropic({ model })", "new ChatAnthropic({ model, clientOptions: { timeout: 120_000 } })"),
    "genai_ts": ("new GoogleGenAI({ apiKey })", "new GoogleGenAI({ apiKey, httpOptions: { timeout: 120_000 } })"),
    "generative_ai_ts": ("genAI.getGenerativeModel({ model })", "genAI.getGenerativeModel({ model }, { timeout: 120_000 })"),
    "groq_ts": ("new Groq()", "new Groq({ timeout: 120_000 })"),
    "together_ts": ("new Together()", "new Together({ timeout: 120_000 })"),
    "mistral_ts": ("new Mistral({ apiKey })", "new Mistral({ apiKey, timeoutMs: 120_000 })"),
    "cohere_ts": ("new CohereClientV2({ token })", "new CohereClientV2({ token, timeoutInSeconds: 120 })"),
    "ollama_ts": ("new Ollama({ host })", "new Ollama({ host, fetch: (u, o) => fetch(u, { ...o, signal: AbortSignal.timeout(120_000) }) })"),
    "agent_sdk_ts": ("query({ prompt, options })", "query({ prompt, options: { ...options, env: { ...process.env, API_TIMEOUT_MS: '120000' } } })"),
    "got": ("got.post(url, { json: body })", "got.post(url, { json: body, timeout: { request: 120_000 } })"),
    "ky": ("ky.post(url, { json: body })", "ky.post(url, { json: body, timeout: 120_000 })"),
    "genai_go": ("genai.NewClient(ctx, &genai.ClientConfig{...})",
                 "timeout := 2 * time.Minute\ngenai.NewClient(ctx, &genai.ClientConfig{..., HTTPOptions: genai.HTTPOptions{Timeout: &timeout}})"),
    "langchaingo": ("openai.New()", "openai.New(openai.WithHTTPClient(&http.Client{Timeout: 2 * time.Minute}))"),
    "bifrost": ("NetworkConfig{}", "schemas.NetworkConfig{DefaultRequestTimeoutInSeconds: 120}"),
    "bedrock_go": ("bedrockruntime.NewFromConfig(cfg)",
                   "bedrockruntime.NewFromConfig(cfg, func(o *bedrockruntime.Options) {\n"
                   "    o.HTTPClient = awshttp.NewBuildableClient().WithTimeout(5 * time.Minute)\n})"),
    "resty": ("resty.New()", "resty.New().SetTimeout(2 * time.Minute)"),
    "ollama_rs": ("Ollama::default()", "Ollama::builder().reqwest_client(reqwest::Client::builder().timeout(Duration::from_secs(120)).build()?)"),
    "openai_api_rs": ("OpenAIClient::builder()", "OpenAIClient::builder().with_timeout(120)"),
    "bedrock_rs": ("aws_config::load_defaults(..)",
                   "aws_config::defaults(..).timeout_config(TimeoutConfig::builder().operation_attempt_timeout(Duration::from_secs(300)).build())"),
    "ureq": ("ureq::post(url)", "ureq::AgentBuilder::new().timeout_read(Duration::from_secs(120)).build().post(url)"),
    "langchain4j": ("OpenAiChatModel.builder()", "OpenAiChatModel.builder().timeout(Duration.ofSeconds(120))"),
    "anthropic_java": ("AnthropicOkHttpClient.fromEnv()", "AnthropicOkHttpClient.builder().fromEnv().timeout(Duration.ofMinutes(2)).build()"),
    "genai_java": ("Client.builder().build()", "Client.builder().httpOptions(HttpOptions.builder().timeout(120_000).build()).build()"),
    "bedrock_java": ("BedrockRuntimeClient.create()",
                     "BedrockRuntimeClient.builder().overrideConfiguration(c -> c.apiCallTimeout(Duration.ofMinutes(5))).build()"),
    "ktor": ("HttpClient(CIO)", "HttpClient(CIO) { install(HttpTimeout) { requestTimeoutMillis = 120_000 } }"),
    "rest_template": ("new RestTemplate()", "new RestTemplateBuilder().readTimeout(Duration.ofMinutes(2)).build()"),
    "webclient": ("WebClient.create()",
                  "WebClient.builder().clientConnector(new ReactorClientHttpConnector(HttpClient.create().responseTimeout(Duration.ofMinutes(2)))).build()"),
}
NO_SDK_RETRY = {
    "langchain_google_genai": ("ChatGoogleGenerativeAI(model=...)", "ChatGoogleGenerativeAI(model=..., max_retries=1)  # 1 attempt"),
    "langchain_groq": ("ChatGroq(model=...)", "ChatGroq(model=..., max_retries=0)"),
    "langchain_mistral": ("ChatMistralAI(model=...)", "ChatMistralAI(model=..., max_retries=1)  # 1 attempt"),
    "langchain_bedrock": ("ChatBedrockConverse(model=...)", "ChatBedrockConverse(model=..., max_retries=0)"),
    "groq_py": ("Groq()", "Groq(max_retries=0)  # the code's own retry is the one layer"),
    "cohere_py": ("cohere.ClientV2()", "cohere.ClientV2(max_retries=0)  # the code's own retry is the one layer"),
    "agent_sdk_py": ("ClaudeAgentOptions(...)", "ClaudeAgentOptions(..., env={\"CLAUDE_CODE_MAX_RETRIES\": \"0\"})"),
    "groq_ts": ("new Groq()", "new Groq({ maxRetries: 0 })"),
    "together_ts": ("new Together()", "new Together({ maxRetries: 0 })"),
    "cohere_ts": ("new CohereClientV2({ token })", "new CohereClientV2({ token, maxRetries: 0 })"),
    "agent_sdk_ts": ("query({ prompt, options })", "query({ prompt, options: { ...options, env: { ...process.env, CLAUDE_CODE_MAX_RETRIES: '0' } } })"),
    "bedrock_go": ("bedrockruntime.NewFromConfig(cfg)", "bedrockruntime.NewFromConfig(cfg, func(o *bedrockruntime.Options) { o.RetryMaxAttempts = 1 })"),
    "bedrock_rs": ("aws_config::load_defaults(..)", "aws_config::defaults(..).retry_config(RetryConfig::disabled())"),
    "langchain4j": ("OpenAiChatModel.builder()", "OpenAiChatModel.builder().maxRetries(0)"),
    "spring_ai": ("spring.ai.retry.max-attempts (default 10)", "spring.ai.retry.max-attempts=1"),
    "anthropic_java": ("AnthropicOkHttpClient.fromEnv()", "AnthropicOkHttpClient.builder().fromEnv().maxRetries(0).build()"),
    "genai_java": ("Client.builder().build()",
                   "Client.builder().httpOptions(HttpOptions.builder().retryOptions(HttpRetryOptions.builder().attempts(1).build()).build()).build()"),
    "bedrock_java": ("BedrockRuntimeClient.create()",
                     "BedrockRuntimeClient.builder().overrideConfiguration(c -> c.retryStrategy(AwsRetryStrategy.doNotRetry())).build()"),
}


# --- embeddings: does the endpoint take a list, and how many inputs per request ----------------------------------------
# For the llm kind's embed_one_by_one rule (batching.py). Checked against the providers' official docs on 2026-12-09:
#   OpenAI       `input` string or array, "maxItems: 2048"; 300,000 tokens summed per request (API reference, embeddings create)
#   Azure OpenAI "the maximum number of input items in the array per call to the embedding endpoint is 2,048" (models page,
#                updated 2026-11-24)
#   Cohere       Embed v2 `texts`: "Maximum number of texts per call is 96"; Cohere Embed v3 on Bedrock: 96 texts
#   Voyage       "The maximum length of the list is 1,000" (tokens per list 120K-1M by model; reference updated 2025-12-10)
#   Vertex AI    text embeddings: "limited to 250 input texts" per request, 20,000 tokens (not claimed for gemini-embedding-001,
#                whose REST section says one input per request)
#   Gemini API   batchEmbedContents and google-genai `embed_content(contents=[...])` take a list; no per-request count is
#                documented: the setting's value, never a claimed number
#   Mistral      `input` string or array; no documented count
#   Ollama       `/api/embed` takes `input` as a string or a list; `/api/embeddings` takes one `prompt` ("superseded by /api/embed")
#   Bedrock Titan Text Embeddings V2: one `inputText` per request: never flagged (nothing to batch)
#   Vercel AI SDK `embedMany` splits a list by the model's per-call limit itself; LangChain `embed_documents` and Spring AI
#   `EmbeddingModel.embed(List)` take a list.
# Rows: id -> (documented max inputs per request or None, words). None: the
# setting `embedding_max_inputs` (or its default) is said as a setting, never as the provider's number.
EMBED = {
    "openai": (2048, "OpenAI embeddings (input takes a list of up to 2,048 items, 300,000 tokens per request)"),
    "azure": (2048, "Azure OpenAI embeddings (up to 2,048 inputs per call)"),
    "cohere": (96, "Cohere embed (up to 96 texts per call)"),
    "voyage": (1000, "Voyage embeddings (up to 1,000 texts per list; a token cap per list by model)"),
    "vertex": (250, "Vertex AI text embeddings (up to 250 texts per request, 20,000 tokens)"),
    "gemini": (None, "Gemini embeddings (embed_content / batchEmbedContents take a list; no documented count)"),
    "mistral": (None, "Mistral embeddings (input takes a list; no documented count)"),
    "ollama": (None, "Ollama /api/embed (input takes a list)"),
    "langchain": (None, "LangChain embeddings (embed_documents takes a list and splits it by the class's chunk size)"),
    "spring_ai": (None, "Spring AI EmbeddingModel (embed(List<String>) takes a list)"),
    "vercel_ai": (None, "the Vercel AI SDK (embedMany takes a list and splits it by the model's per-call limit)"),
    "openai_compatible": (None, "an OpenAI-compatible embeddings endpoint (input takes a list; its per-request count is the server's)"),
}
# One input per request by the provider's own API: a loop of these is the only way, never flagged.
EMBED_SINGLE_ONLY = re.compile(r"amazon\.titan-embed|titan-embed-text|inputText")


# --- provider batch APIs: where per-item model calls nobody waits for can go at a discount ------------------------------
# For the llm kind's batch_api rule (offline.py). Read from the providers' official docs on 2026-12-09 (trail learning
# "llm kind: batch API and long inline calls"). Row keys:
#   chat / embed  True: the batch API takes this request type; False: it does not (or saves nothing); None: not confirmed
#   discount      the price cut as the provider states it ("" when none)
#   window        how long a batch may take
#   min           the fewest records one job takes (0: no minimum)
#   keeps         a cancelled batch keeps the results finished before the cancel: True documented, False lost, None not
#                 confirmed (the fix then says so instead of promising them)
#   partial       results can be read while the batch still runs
#   never         set when batch is never suggested (the reason, said in the finding)
#   api           the call that submits a batch, in the provider's own words
#   source        the page read
BATCH_CHECKED = "2026-12-09"
BATCH = {
    "openai": {"chat": True, "embed": True, "discount": "50%", "window": "24 h", "min": 0, "keeps": True, "partial": False,
               "api": "upload a JSONL file (files.create purpose=batch), then batches.create(endpoint=..., completion_window=\"24h\")",
               "source": "https://developers.openai.com/api/docs/guides/batch"},
    "azure": {"chat": True, "embed": None, "discount": "50% (Global or Data Zone Batch deployment)", "window": "24 h target", "min": 0,
              "keeps": True, "partial": False,
              "api": "a Global Batch deployment, then files.create(purpose=batch) and batches.create as on OpenAI",
              "source": "https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/batch"},
    "anthropic": {"chat": True, "embed": False, "discount": "50%", "window": "most under 1 h, at most 24 h", "min": 0, "keeps": True,
                  "partial": False, "api": "client.messages.batches.create(requests=[{custom_id, params}, ...]), then results()",
                  "source": "https://platform.claude.com/docs/en/build-with-claude/batch-processing"},
    "gemini": {"chat": True, "embed": True, "discount": "50%", "window": "24 h target (expires at 48 h, with no results)", "min": 0,
               "keeps": None, "partial": False, "api": "client.batches.create(model=..., src=[...] or an uploaded JSONL file)",
               "source": "https://ai.google.dev/gemini-api/docs/batch-mode"},
    "vertex": {"chat": True, "embed": True, "discount": "50%", "window": "up to 24 h once running", "min": 0, "keeps": True, "partial": False,
               "api": "a batch prediction job (client.batches.create with a Cloud Storage or BigQuery source)",
               "source": "https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/batch-prediction-gemini"},
    "bedrock": {"chat": True, "embed": True, "discount": "50% for select models", "window": "24 to 168 h (timeoutDurationInHours)",
                "min": 100, "keeps": None, "partial": False,
                "api": "create_model_invocation_job with JSONL records in S3 (Titan embeddings included; Cohere Embed is not)",
                "source": "https://docs.aws.amazon.com/bedrock/latest/userguide/batch-inference.html"},
    "mistral": {"chat": True, "embed": True, "discount": "50%", "window": "1 to 168 h (timeout_hours, default 24)", "min": 0, "keeps": None,
                "partial": False, "api": "client.batch.jobs.create(input_files=[...], endpoint=\"/v1/chat/completions\")",
                "source": "https://docs.mistral.ai/capabilities/batch/"},
    "groq": {"chat": True, "embed": False, "discount": "50%", "window": "24 h to 7 d", "min": 0, "keeps": None, "partial": False,
             "api": "files.create(purpose=batch), then batches.create (OpenAI-compatible)", "source": "https://console.groq.com/docs/batch"},
    "xai": {"chat": True, "embed": False, "discount": "20% on the listed models (none on others)", "window": "most within 24 h", "min": 0,
            "keeps": True, "partial": True, "api": "the batch API (/v1/batches), results readable while it runs",
            "source": "https://docs.x.ai/docs/guides/batch-api"},
    "voyage": {"chat": False, "embed": True, "discount": "33%", "window": "12 h", "min": 0, "keeps": True, "partial": False,
               "api": "files upload, then batches.create(endpoint=\"/v1/embeddings\")", "source": "https://docs.voyageai.com/docs/batch-inference"},
    "openrouter": {"chat": True, "embed": True, "discount": "typically 50%", "window": "24 h (some upstreams up to 96 h)", "min": 0,
                   "keeps": False, "partial": False,
                   "api": "its own /api/v1/batches (models with a batch variant only); a cancel keeps finished results only on OpenAI upstreams",
                   "source": "https://openrouter.ai/docs/guides/features/batch-api"},
    "litellm": {"chat": True, "embed": True, "discount": "the upstream provider's", "window": "the upstream provider's", "min": 0, "keeps": None,
                "partial": False, "api": "the proxy forwards /v1/files and /v1/batches to OpenAI, Azure, Vertex, Bedrock, Mistral, vLLM or xAI",
                "source": "https://docs.litellm.ai/docs/batches"},
    "cohere": {"chat": None, "embed": True, "discount": "", "window": "not documented", "min": 0, "keeps": None, "partial": False,
               "api": "the Embed Jobs API (a dataset of texts, embed v3 models)", "source": "https://docs.cohere.com/docs/embed-jobs-api"},
    "deepseek": {"chat": False, "embed": False, "never": "DeepSeek's own API has no batch endpoint; its off-peak hours are billed at half the peak price",
                 "offpeak": True, "source": "https://api-docs.deepseek.com/quick_start/pricing"},
    "together": {"chat": False, "embed": False, "never": "Together's batch API gives chat models no discount (only selected audio models)",
                 "source": "https://docs.together.ai/docs/batch-inference"},
    "fireworks": {"chat": False, "embed": False, "never": "Fireworks has paused its batch API", "source": "https://docs.fireworks.ai/guides/batch-inference"},
    "siliconflow": {"chat": None, "embed": False, "discount": "50%", "window": "24 to 336 h", "min": 0, "keeps": None, "partial": False,
                    "api": "/v1/batches, for DeepSeek-V3.1-Terminus, V3 and R1 only", "source": "https://docs.siliconflow.cn/cn/userguide/guides/batch"},
    "self_hosted": {"chat": False, "embed": False, "never": "a self-hosted or local model server (no hosted batch API)"},
}
