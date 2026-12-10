"""Model calls in languages the llm kind does not read: counted, so a scan never says "0 findings" for code it did not look at.

A cheap pass over each unread language's files (not test files): an import of a model SDK, or a model API's host or
endpoint path in the text. Each file counts once, under the first library or endpoint it names. The languages a reader
covers are in READ: a new reader adds its language there and its files stop being counted here.
"""

from __future__ import annotations

import bisect
import os
import re
from pathlib import Path

# Languages a reader of this kind reads (extract.py: Python; node_extract.py: TypeScript and JavaScript; go_extract.py: Go;
# rust_extract.py: Rust; java_extract.py: Java and Kotlin).
READ = {"python", "typescript", "go", "rust", "java", "kotlin"}
# Source extensions of the languages a scan recognises (gaps.LANGS, discover.LANG_BY_EXT), by language.
EXTS = {"go": (".go",), "rust": (".rs",), "java": (".java",), "kotlin": (".kt", ".kts"), "ruby": (".rb",), "elixir": (".ex", ".exs"),
        "python": (".py",), "typescript": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")}
WORDS = {"go": "Go", "rust": "Rust", "java": "Java", "kotlin": "Kotlin", "ruby": "Ruby", "elixir": "Elixir"}
# A model API's endpoint in the text, in any language: a path only a model API has, or a shared-looking path (`/v1/messages`,
# `/v1/responses`, `/messages`) in a file that also names a model provider. A provider's host alone is not enough (its
# admin, billing and compliance APIs share it).
ENDPOINT = re.compile(r"/chat/completions\b|:(?:stream)?[gG]enerateContent\b|bedrock-runtime|/model/[^\s\"']*/(?:invoke|converse)\b")
SHARED_PATH = re.compile(r"/(?:v1/)?(?:messages|responses)[\"'`?]")
PROVIDER = re.compile(r"(?i)anthropic-version|api\.anthropic\.com|api\.openai\.com")
# A request body written as JSON in the code (`json!({...})`, a map literal): a message list and an output cap side by side.
BODY = (re.compile(r"[\"']messages[\"']\s*:"), re.compile(r"[\"'](?:max_tokens|max_completion_tokens|max_output_tokens)[\"']\s*:"))
# Model SDKs by language: (label, the import or use that names it).
SDKS = {
    "go": [("openai-go", r"github\.com/openai/openai-go"), ("go-openai", r"github\.com/sashabaranov/go-openai"),
           ("anthropic-sdk-go", r"github\.com/anthropics/anthropic-sdk-go"), ("go-anthropic", r"github\.com/liushuangls/go-anthropic"),
           ("google genai", r"google\.golang\.org/genai|github\.com/google/generative-ai-go"),
           ("langchaingo", r"github\.com/tmc/langchaingo/llms"), ("eino", r"github\.com/cloudwego/eino(?:-ext)?/components/model"),
           ("genkit", r"github\.com/firebase/genkit/go"), ("ollama", r"github\.com/ollama/ollama/api")],
    # a crate path, not the repository's own module of the same name (`crate::anthropic::`, `super::genai::`)
    "rust": [("async-openai", r"(?<!::)\basync_openai::"), ("openai-api-rs", r"(?<!::)\bopenai_api_rs::"),
             ("anthropic crate", r"(?<!::)\b(?:anthropic_sdk|async_anthropic|misanthropy|clust)::"),
             ("genai", r"(?<!::)\bgenai::(?:chat|Client)"), ("rig", r"(?<!::)\brig(?:_core)?::(?:providers|completion|agent)"),
             ("ollama-rs", r"(?<!::)\bollama_rs::"), ("langchain-rust", r"(?<!::)\blangchain_rust::")],
    "java": [("openai-java", r"^\s*import\s+com\.openai\."), ("anthropic-java", r"^\s*import\s+com\.anthropic\."),
             ("Spring AI", r"^\s*import\s+org\.springframework\.ai\.(?:chat|openai|anthropic|model)"),
             ("LangChain4j", r"^\s*import\s+dev\.langchain4j\.model"), ("openai-gpt3-java", r"^\s*import\s+com\.theokanning\.openai"),
             ("Google GenAI", r"^\s*import\s+com\.google\.(?:genai|cloud\.vertexai\.generativeai)"),
             ("Azure OpenAI", r"^\s*import\s+com\.azure\.ai\.openai"), ("simple-openai", r"^\s*import\s+io\.github\.sashirestela\.openai")],
    "ruby": [("ruby-openai", r"^\s*require\s+['\"]openai['\"]|\bOpenAI::Client\b"), ("anthropic gem", r"^\s*require\s+['\"]anthropic['\"]|\bAnthropic::Client\b"),
             ("RubyLLM", r"\bRubyLLM\b"), ("langchainrb", r"\bLangchain::LLM::"), ("gemini-ai", r"\bGemini\.new\b")],
    "elixir": [("openai_ex", r"\bOpenaiEx\b"), ("ex_openai", r"\bExOpenAI\b"), ("anthropix", r"\bAnthropix\b"),
               ("LangChain", r"\bLangChain\.ChatModels\b"), ("req_llm", r"\bReqLLM\b"), ("instructor", r"\bInstructor(?:Lite)?\.chat_completion\b")],
}
SDKS["kotlin"] = SDKS["java"] + [("openai-kotlin", r"^\s*import\s+com\.aallam\.openai")]
_SDK = {lang: [(label, re.compile(rx, re.M)) for label, rx in rows] for lang, rows in SDKS.items()}
SKIP_DIR = re.compile(r"(^|/)(vendor|third_party|node_modules|target|build|dist)/")
MAX_BYTES = 1_000_000


def lang_of(path: str) -> str:
    ext = os.path.splitext(path)[1]
    return next((lang for lang, exts in EXTS.items() if ext in exts), "")


def count(root: Path, files: list[str], read: set[str] | None = None) -> dict:
    """{language: {files, by_library: {label: files}, examples: [path, ...]}} for the languages not read that name a model SDK
    or a model API. `files`: the scan's files (relative paths); test files are left out."""
    from ...discover.base import is_test_path
    read = READ if read is None else read
    out: dict = {}
    for rel in files:
        lang = lang_of(rel)
        if not lang or lang in read or lang not in _SDK or is_test_path(rel) or SKIP_DIR.search(rel):
            continue
        try:
            p = root / rel
            if p.stat().st_size > MAX_BYTES:
                continue
            text = p.read_text(errors="replace")
        except OSError:
            continue
        label = next((lb for lb, rx in _SDK[lang] if rx.search(text)), "")
        if not label and (ENDPOINT.search(text) or SHARED_PATH.search(text) and PROVIDER.search(text)
                          or all(rx.search(text) for rx in BODY)):
            label = "HTTP"
        if not label:
            continue
        row = out.setdefault(lang, {"files": 0, "by_library": {}, "examples": []})
        row["files"] += 1
        row["by_library"][label] = row["by_library"].get(label, 0) + 1
        if len(row["examples"]) < 5:
            row["examples"].append(rel)
    return out


def line(found: dict) -> str:
    """One compact line: 'not read: Go 12 files use a model API (openai-go 10, HTTP 2), Rust 3 (async-openai 3)'."""
    if not found:
        return ""
    bits = []
    for i, (lang, row) in enumerate(sorted(found.items(), key=lambda kv: -kv[1]["files"])):
        libs = sorted(row["by_library"].items(), key=lambda kv: -kv[1])
        how = ", ".join(f"{lb} {n}" for lb, n in libs[:2]) + (", ..." if len(libs) > 2 else "")
        n = row["files"]
        bits.append(f"{WORDS.get(lang, lang)} {n}" + (f" {'files use' if n != 1 else 'file uses'} a model API" if i == 0 else "") + f" ({how})")
    return "not read: " + ", ".join(bits)


# Model calls in the languages that are read, made through a library the readers do not follow: an agent framework or a
# host's SDK runs the model request itself, from the code's agent or graph. By language: (label, the import that names
# the library, the call that runs it). A run call on a line where a reader found a request is not counted.
_PY_RUN = r"\.(?:a?invoke|a?stream(?:_events)?|a?batch)\s*\("
FRAMEWORKS = {
    "python": [
        ("LangGraph / deepagents", r"^\s*(?:from|import)\s+(?:langgraph|deepagents)\b", _PY_RUN + r"|\bcreate_deep_agent\s*\("),
        ("LangChain agents", r"^\s*from\s+langchain(?:_classic)?\.agents\b|\bAgentExecutor\b", _PY_RUN + r"|\.run\s*\("),
        ("OpenAI Agents SDK", r"^\s*from\s+agents(?:\.[\w.]+)?\s+import\b", r"\bRunner\.run(?:_sync|_streamed)?\s*\("),
        ("CrewAI", r"^\s*(?:from|import)\s+crewai\b", r"\.kickoff(?:_async|_for_each)?\s*\("),
        ("AutoGen", r"^\s*(?:from|import)\s+(?:autogen|autogen_agentchat|ag2)\b", r"\.(?:a_)?initiate_chat\s*\(|\.run(?:_stream)?\s*\(|\.generate_reply\s*\("),
        ("Pydantic AI", r"^\s*(?:from|import)\s+pydantic_ai\b", r"\.run(?:_sync|_stream)?\s*\("),
        ("smolagents", r"^\s*(?:from|import)\s+smolagents\b", r"\.run\s*\("),
        ("LlamaIndex", r"^\s*(?:from|import)\s+llama_index\b", r"\.(?:a?chat|a?complete|a?query|stream_chat|stream_complete|run)\s*\("),
        ("Google ADK", r"^\s*(?:from|import)\s+google\.adk\b", r"\.run(?:_async|_live)?\s*\("),
        ("Agno", r"^\s*(?:from|import)\s+(?:agno|phi)\.agent\b", r"\.a?(?:run|print_response)\s*\("),
        ("DSPy", r"^\s*(?:import|from)\s+dspy\b", r"\bdspy\.(?:Predict|ChainOfThought|ReAct|ProgramOfThought)\s*\("),
        ("Semantic Kernel", r"^\s*(?:from|import)\s+semantic_kernel\b", r"\.(?:invoke(?:_prompt|_stream)?|get_chat_message_contents?)\s*\("),
        ("Haystack", r"^\s*(?:from|import)\s+haystack\b", r"\.run\s*\("),
    ],
    "typescript": [
        ("Vercel AI SDK agents", r"\b(?:Experimental_Agent|ToolLoopAgent)\b", r"\.(?:generate|stream)\s*\("),
        ("OpenAI Agents SDK", r"from\s+['\"]@openai/agents(?:-\w+)?['\"]", r"(?<![\w.])run\s*\(|\bRunner\b[\w.]*\.run\s*\("),
        ("LangGraph", r"from\s+['\"]@langchain/langgraph", r"\.(?:invoke|stream|streamEvents|batch)\s*\("),
        ("LangChain agents", r"from\s+['\"](?:langchain/agents|@langchain/classic/agents)['\"]", r"\.(?:invoke|stream|call)\s*\("),
        ("Mastra", r"from\s+['\"]@mastra/core", r"\.(?:generate|stream)(?:VNext|Legacy)?\s*\("),
        ("pi agent", r"from\s+['\"](?:@[\w-]+/)?pi-(?:coding-agent|agent-core|agent)['\"]", r"\.(?:prompt|continue|steer)\s*\("),
        ("LlamaIndex.TS", r"from\s+['\"](?:llamaindex|@llamaindex/[\w-]+)['\"]", r"\.(?:chat|complete|query|run)\s*\("),
        # chat models of LangChain.js (no reader follows `new ChatOpenAI(..).invoke(..)` yet) and the AWS SDK's Bedrock Runtime
        ("LangChain.js chat model", r"from\s+['\"]@langchain/(?:openai|anthropic|google-genai|google-vertexai|groq|mistralai|ollama|aws|community)",
         r"\.(?:invoke|stream|batch)\s*\("),
        ("Bedrock Runtime (AWS SDK)", r"['\"]@aws-sdk/client-bedrock-runtime['\"]", r"\.send\s*\(\s*new\s+(?:InvokeModel|InvokeModelWithResponseStream|Converse|ConverseStream)Command\b"),
    ],
    "go": [
        ("langchaingo", r"github\.com/tmc/langchaingo/llms\b", r"\.GenerateContent\s*\(|\bllms\.GenerateFromSinglePrompt\s*\("),
        ("Bifrost", r"github\.com/maximhq/bifrost\b", r"\.(?:ChatCompletion|Responses|TextCompletion)(?:Stream)?Request\s*\("),
        ("Eino model", r"github\.com/cloudwego/eino(?:-ext)?/components/model", r"\.(?:Generate|Stream)\s*\(\s*ctx\b"),
        ("Eino flows", r"github\.com/cloudwego/eino/(?:flow|compose)", r"\.(?:Invoke|Stream|Generate)\s*\("),
        ("langchaingo chains/agents", r"github\.com/tmc/langchaingo/(?:chains|agents)", r"\bchains\.(?:Run|Call|Predict)\s*\(|\.Call\s*\("),
        ("Genkit", r"github\.com/firebase/genkit/go", r"\bgenkit\.Generate\w*\s*\(|\.Run\s*\("),
        ("Bedrock Runtime (AWS SDK)", r"aws-sdk-go-v2/service/bedrockruntime", r"\.(?:InvokeModel|InvokeModelWithResponseStream|Converse|ConverseStream)\s*\(\s*ctx\b"),
    ],
    "rust": [
        ("Bedrock Runtime (AWS SDK)", r"\baws_sdk_bedrockruntime\b", r"\.(?:invoke_model|invoke_model_with_response_stream|converse|converse_stream)\(\)"),
    ],
    "java": [
        # a ChatClient chain the reader could not tie to a client (one made by a factory or an accessor), import or not
        ("Spring AI ChatClient", r"^\s*import\s+org\.springframework\.ai\.chat\.client\b", r"\.prompt\s*\("),
        ("Spring AI ChatClient", r"\.prompt\s*\(", r"\.prompt\s*\([^;]{0,300}?\.(?:call|stream)\s*\(\s*\)"),
        ("LangChain4j agents", r"^\s*import\s+dev\.langchain4j\.agentic\b", r"\.(?:invoke|chat)\s*\("),
        ("Koog", r"^\s*import\s+ai\.koog\.", r"\.run\s*\("),
        ("Bedrock Runtime (AWS SDK)", r"^\s*import\s+software\.amazon\.awssdk\.services\.bedrockruntime\b",
         r"\.(?:invokeModel|invokeModelWithResponseStream|converse|converseStream)\s*\("),
        # a query transformer or a retrieval augmentor sends its own model request per query
        ("LangChain4j RAG", r"^\s*import\s+dev\.langchain4j\.rag\b", r"\bnew\s+(?:Expanding|Compressing)QueryTransformer\b|\b(?:Expanding|Compressing)QueryTransformer\.builder\s*\("),
    ],
}
# A POST in a file that names a model endpoint (ENDPOINT, a shared path beside a provider's name, Ollama's paths): a raw
# HTTP request to a model API. Counted when no reader found a request near it, under "HTTP to a model API".
HTTP_FILE = re.compile(r"/api/(?:generate|chat)[\"'`]|/v1/completions\b")
HTTP_POST = {
    "python": r"\brequests\.post\s*\(|\bhttpx\.(?:Async)?Client\b[^\n]*\.post\s*\(|\.(?:stream|request)\s*\(\s*[\"']POST[\"']|\baiohttp\b[^\n]*\.post\s*\(|\bsession\.post\s*\(|\bclient\.post\s*\(",
    "typescript": r"\bfetch\s*\([^;]{0,400}?method\s*:\s*[\"'`]POST|\baxios\.post\s*\(|\bgot\.post\s*\(|\bky\.post\s*\(",
    "go": r"\bhttp\.NewRequest(?:WithContext)?\s*\(\s*(?:\w+\s*,\s*)?(?:http\.MethodPost|\"POST\")|\.Post\s*\(",
    "rust": r"\.post\s*\(",
    "java": r"\.post\s*\(|\bpreparePost\s*\(|\.POST\s*\(|\.method\s*\(\s*\"POST\"",
}
HTTP_POST["kotlin"] = HTTP_POST["java"]
FRAMEWORKS["kotlin"] = FRAMEWORKS["java"]
# A model client the readers cannot place (a host's plugin SDK hands one in: `ctx.llm.generate(prompt)`), in any read language.
HOSTED = re.compile(r"(?<![\w.])((?:[A-Za-z_]\w*\.)*_?(?:llm|llms|model|ai|chat_model|language_model)\.(?:generate|chat|complete|completion|ask|predict|invoke))\s*\(")
_FW = {lang: [(lb, re.compile(i, re.M), re.compile(c)) for lb, i, c in rows] for lang, rows in FRAMEWORKS.items()}
_HTTP = {lang: re.compile(rx) for lang, rx in HTTP_POST.items()}
NEAR_SITE = 3       # lines: a run call this close to a request a reader found is that request


def reason_of(label: str) -> str:
    """Why a call was not followed, in one word: a library that sends the request itself, a raw HTTP request no reader
    tied, or a model client the readers cannot place."""
    return "unknown client" if label.startswith("unknown client") else "http" if label == "HTTP to a model API" else "framework"


def frameworks(root: Path, files: list[str], sites: list[dict], queue: list | None = None) -> dict:
    """{label: {calls, files, examples}} for model calls in read languages that go through a library the readers do not
    follow, and calls on a model client they cannot place (`host: ctx.llm.generate`). Test files are left out. `queue`:
    one entry per call is appended ({file, line, reason, library}), the list a later stage works through."""
    from ...discover.base import is_test_path
    at: dict = {}
    # a call of a function a reader found sending a request (the repository's own wrapper): that request is read
    wrappers = {s.get("function") for s in sites if s.get("api") != "prompt"} - {None, ""}
    for s in sites:
        if s.get("api") != "prompt":
            at.setdefault(s.get("file"), []).append((int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0)))
    out: dict = {}
    for rel in files:
        lang = lang_of(rel)
        if lang not in READ or is_test_path(rel) or SKIP_DIR.search(rel):
            continue
        try:
            p = root / rel
            if p.stat().st_size > MAX_BYTES:
                continue
            text = p.read_text(errors="replace")
        except OSError:
            continue
        rows = [(lb, c) for lb, i, c in _FW.get(lang, []) if i.search(text)]
        if lang in _HTTP and (ENDPOINT.search(text) or HTTP_FILE.search(text) or SHARED_PATH.search(text) and PROVIDER.search(text)):
            rows.append(("HTTP to a model API", _HTTP[lang]))
        if not rows and not HOSTED.search(text):
            continue
        spans = at.get(rel, [])
        starts = [i for i, ch in enumerate(text) if ch == "\n"]
        hits = [(h.start(), lb) for lb, c in rows for h in c.finditer(text)]
        hits += [(h.start(), "unknown client " + ".".join(h.group(1).split(".")[-3:])) for h in HOSTED.finditer(text)
                 if h.group(1).split(".")[-1] not in wrappers]
        seen = set()
        for pos, label in sorted(hits):
            n = bisect.bisect_left(starts, pos) + 1
            ln = text[(starts[n - 2] + 1 if n > 1 else 0):pos]
            if n in seen or any(a - NEAR_SITE <= n <= b + NEAR_SITE for a, b in spans) or re.match(r"\s*(#|//|\*|/\*)", ln):
                continue
            seen.add(n)
            row = out.setdefault(label, {"calls": 0, "files": set(), "examples": []})
            row["calls"] += 1
            row["files"].add(rel)
            if queue is not None:
                queue.append({"file": rel, "line": n, "reason": reason_of(label),
                              "library": label.split(" ", 2)[-1] if label.startswith("unknown client") else label})
            if len(row["examples"]) < 5:
                row["examples"].append(f"{rel}:{n}")
    return {lb: {**r, "files": len(r["files"])} for lb, r in out.items()}


def frameworks_line(found: dict) -> str:
    """'model calls not followed: LangGraph / deepagents 8 calls (2 files), client not placed: ctx.llm.generate 8 (2)'."""
    if not found:
        return ""
    rows = sorted(found.items(), key=lambda kv: -kv[1]["calls"])
    bits = [f"{lb} {r['calls']} {'calls' if i == 0 and r['calls'] != 1 else 'call' if i == 0 else ''}".rstrip() + f" ({r['files']} file{'s' if r['files'] != 1 else ''})"
            for i, (lb, r) in enumerate(rows[:4])]
    more = sum(r["calls"] for _, r in rows[4:])
    return "model calls not followed: " + ", ".join(bits) + (f", {more} more" if more else "")
