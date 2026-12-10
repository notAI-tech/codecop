"""Findings that depend on a model the code does not name (docs/kinds.md "the llm kind", "depends on the model").

Many repositories pick the model in configuration or a gateway, not in code. Two rules then cannot be judged from the
code alone: `reasoning_cap` (does the model think?) and `cache_unused` (is it Anthropic's?). The order of sources for a
request's model: the user's answer (an `expect` learning with key `model`, expected.py), the code, else unknown. When it
is unknown, a finding is still raised, marked as depending on the model and naming the open question that settles it,
but only when both hold:
  (i)  the repository supports a model where the issue applies: model names in its code or in example configuration
       files (named so: `*.example.yaml`, `config.sample.json`, ...; `.env*` files are never read), or for the cache rule
       `cache_control` written in the code;
  (ii) a sibling path of the same repository shows the authors handle it: another request path marks cache_control
       (a function whose body writes it, called from that path), or the code sets a reasoning effort or thinking option.
Without both, no finding. Text only: nothing here runs repository code.

A request sent through a library that picks the provider from the model it is handed at run time (the Vercel AI SDK, a
LangChain or LangChain4j chat model, LiteLLM) depends on the provider for `cache_unused`: when the repository can send to
Anthropic (a Claude model named, or an Anthropic provider package imported) and the request's fixed prefix reaches the
smallest minimum of the Claude models it names, a finding is raised as depending on the provider, with the same open
question ("which model?"); no sibling path is asked for, as the library hides the provider from every path alike.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text

SOURCE = re.compile(r"\.(py|ts|tsx|js|mjs|cjs|go|rs|java|kt)$")
TESTISH = re.compile(r"(?i)(^|/)(tests?|__tests__|spec|testdata|fixtures?|examples?|demos?|docs?|node_modules|vendor|dist|build|target)(/|$)|"
                     r"_test\.go$|\.(test|spec)\.[jt]sx?$|(^|/)test_[^/]*\.py$|_test\.py$")
EXAMPLE_CONFIG = re.compile(r"(?i)(^|/)(?!\.env)[^/]*([._-](example|sample|template|dist|defaults?)([._-][^/]*)?|^defaults?)\.(ya?ml|json|toml)$")
MODEL_ID = re.compile(r"(?i)(?<![\w.-])((?:[a-z0-9-]+/){0,2}(?:claude-[\w.:-]+|gpt-[\w.-]+|o[1-9](?:-(?:mini|pro|preview)[\w.-]*)?|"
                      r"gemini-[\w.-]+|kimi-[\w.-]+|deepseek-[\w.-]+|grok-[\w.-]+|qwen[\w.-]+|mistral-[\w.-]+|magistral-[\w.-]+))(?![\w.-])")
CACHE_MARK = re.compile(r"cache_control|CacheControl|cacheControl|cachePoint|cache_point")
# An Anthropic provider package or class (a repository that can send to Anthropic through a multi-provider library).
ANTHROPIC_PKG = re.compile(r"@ai-sdk/anthropic|\blangchain_anthropic\b|@langchain/anthropic|\bChatAnthropic\b|\bAnthropicChatModel\b|"
                           r"\bAnthropicStreamingChatModel\b|langchain4j\.model\.anthropic|\bcreateAnthropic\s*\(|[\"']anthropic/claude")
# A request sent through a library that picks the provider from the model handed to it at run time.
MULTI_PROVIDER_API = {"ai_sdk"}
MULTI_PROVIDER_HOW = {"langchain"}
MULTI_PROVIDER_TEXT = re.compile(r"\blitellm\b|\b(?:a?completion|acompletion)\s*\(\s*model\s*=|\b\w*[cC]hatModel\w*\s*(?:\(\s*\w*\s*\))?\.(?:chat|generate)\s*\(")
EFFORT = re.compile(r"(?i)reasoning_?effort|\bEffort\s*:|['\"]effort['\"]\s*:|\beffort\s*[:=]\s*['\"]|thinking_?budget|budget_?tokens|"
                    r"ThinkingConfig|thinking_?config|\bthinking\s*[:=]\s*\{|ReasoningEffort")
FN_DEF = re.compile(r"(?m)^[ \t]*(?:func\s+(?:\([^)]*\)\s*)?(?P<go>\w+)\s*[\[(]|(?:async\s+)?def\s+(?P<py>\w+)\s*\(|"
                    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<js>\w+)\s*[(<]|"
                    r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(?P<rs>\w+)\s*[(<]|"
                    r"(?:export\s+)?(?:const|let)\s+(?P<arrow>\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*(?::[^=]{0,80})?=>|"
                    r"(?:(?:public|private|protected|static|async|override)\s+)*(?P<meth>[A-Za-z_]\w*)\s*\([^)]*\)\s*(?::\s*[^{;]{1,80})?\{\s*$)")
NOT_NAMES = {"if", "for", "while", "switch", "catch", "return", "function", "constructor", "else", "match"}
MAX_FILES, MAX_BYTES = 6000, 400_000


class Evidence:
    """What the repository shows, read once per scan."""

    def __init__(self):
        self.config_models: list[str] = []        # model ids named in example configuration files
        self.code_models: list[str] = []          # model ids written in code
        self.cache_fns: set[str] = set()          # functions whose body writes cache_control
        self.effort = False                       # the code sets a reasoning effort or a thinking option somewhere
        self.anthropic_pkg = False                # an Anthropic provider package or class is used in the code
        self.funcs: dict[tuple[str, str], str] = {}     # (file, function name) -> body text
        self.by_name: dict[str, list[str]] = {}         # function name -> bodies

    def models(self) -> list[str]:
        """Model ids the repository names: example configuration first, then code."""
        return list(dict.fromkeys(self.config_models + self.code_models))

    def anthropic(self) -> bool:
        return bool(self.cache_fns) or any("claude" in m.lower() or "anthropic" in m.lower() for m in self.models())

    def body(self, file: str, name: str) -> str:
        return self.funcs.get((file, name.split(".")[-1]), "")

    def marks_cache(self, file: str, name: str) -> bool:
        """The path through this function marks cache_control: it writes it, calls a function that does, or calls one
        that calls one (two hops)."""
        text = self.body(file, name)
        if not text:
            return False
        if CACHE_MARK.search(text):
            return True
        called = _called(text)
        if called & self.cache_fns:
            return True
        for c in called:
            bodies = self.by_name.get(c, [])
            if len(bodies) == 1 and _called(bodies[0]) & self.cache_fns:
                return True         # one hop through a function no other function shares a name with
        return False


SDK_QUAL = re.compile(r"(?i)openai|anthropic|genai|gemini|ollama|bedrock|langchain|mistral|cohere|groq")


def _called(text: str) -> set[str]:
    """Names of the functions a body calls; a provider SDK's own function (`openai.SystemMessage(...)`) is not the
    repository's, though a function of the repository may share its name."""
    out = set()
    for q, name in re.findall(r"(?:\b([A-Za-z_]\w*)\s*\.\s*)?\b([A-Za-z_]\w*)\s*\(", text):
        if not (q and SDK_QUAL.search(q)):
            out.add(name)
    return out - NOT_NAMES


def _bodies(text: str):
    """(name, body) of each function, a body running to the next function's start (text only, rough on nesting)."""
    marks = [(m.start(), next(v for v in m.groupdict().values() if v)) for m in FN_DEF.finditer(text)]
    for i, (at, name) in enumerate(marks):
        if name in NOT_NAMES:
            continue
        end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        yield name, text[at:end][:60_000]


def evidence(root: Path, files: list[str]) -> Evidence:
    ev = Evidence()
    n = 0
    for rel in files:
        base = rel.rsplit("/", 1)[-1]
        if base.startswith(".env"):
            continue                     # never read: real environment files hold keys
        if EXAMPLE_CONFIG.search(rel):
            text = (read_text(Path(root) / rel) or "")[:MAX_BYTES]
            ev.config_models += [m for m in MODEL_ID.findall(text) if m not in ev.config_models][:40]
            continue
        if not SOURCE.search(rel) or TESTISH.search(rel) or n >= MAX_FILES:
            continue
        text = (read_text(Path(root) / rel) or "")[:MAX_BYTES]
        n += 1
        if not text:
            continue
        if not ev.effort and EFFORT.search(text):
            ev.effort = True
        if not ev.anthropic_pkg and ANTHROPIC_PKG.search(text):
            ev.anthropic_pkg = True
        if len(ev.code_models) < 40:
            ev.code_models += [m for m in MODEL_ID.findall(text) if m not in ev.code_models][:10]
        for name, body in _bodies(text):
            ev.funcs[(rel, name)] = body
            ev.by_name.setdefault(name, []).append(body)
            if CACHE_MARK.search(body):
                ev.cache_fns.add(name)
    ev.config_models = ev.config_models[:40]
    return ev


def candidates(s: dict, st: dict, ev: Evidence, thinks) -> list[tuple[str, dict]]:
    """(rule, info) a request with no model in the code would raise under a model the repository supports, and only when
    a sibling path shows the authors handle the issue. `thinks(model)`: whether that model thinks under this request."""
    if s.get("api") == "prompt" or s.get("model"):
        return []
    out = []
    cap = s.get("cap_low") if isinstance(s.get("cap_low"), int) else s.get("cap")     # a cap chosen per call: its smaller arm
    supported = [m for m in ev.models() if thinks(m)]
    if isinstance(cap, int) and int(st["short_cap_tokens"]) < cap <= int(st["reasoning_cap_tokens"]) and not s.get("thinking") \
            and not s.get("thinking_off") and supported and ev.effort \
            and not {"tool_choice", "toolChoice", "ToolChoice"} & set(s.get("structured") or []):    # a forced tool call: a probe or an extraction, thinking aside
        out.append(("reasoning_cap", {"by_default": True, "depends": "model", "supported": supported[:3],
                                      **({"cap_low": cap} if cap != s.get("cap") else {}),
                                      "sibling": "the code sets a reasoning effort or thinking option elsewhere"}))
    c = s.get("cache") or {}
    prefix = int(c.get("prefix_tokens") or 0)
    if (s.get("provider") or "") not in ("google", "anthropic") and not s.get("cache_control") and prefix >= int(st["min_cache_tokens"]) \
            and ev.anthropic() and ev.cache_fns and not ev.marks_cache(s.get("file") or "", s.get("function") or ""):
        named = [m for m in ev.models() if "claude" in m.lower()][:3]
        out.append(("cache_unused", {"after_tokens": prefix, "floor": int(st["min_cache_tokens"]), "depends": "model", "supported": named,
                                     "sibling": "another request path marks cache_control (" + ", ".join(sorted(ev.cache_fns)[:3]) + ")"}))
    elif not s.get("cache_control") and multi_provider(s) and (ev.anthropic_pkg or any("claude" in m.lower() for m in ev.models())):
        claude = [m for m in ev.models() if "claude" in m.lower()]
        floors = [next((int(n) for p, n in st.get("anthropic_min_cache_tokens") or [] if _ok(p) and re.search(p, m, re.I)), int(st["min_cache_tokens"]))
                  for m in claude]
        floor = min(floors) if floors else int(st["min_cache_tokens"])
        if prefix >= floor:
            low = [m for m, f in zip(claude, floors) if f == floor][:3]      # the models the floor is theirs
            out.append(("cache_unused", {"after_tokens": prefix, "floor": floor, "depends": "provider", "supported": low,
                                         "sibling": "the library picks the provider from the model it is handed at run time"}))
    return out


def multi_provider(s: dict) -> bool:
    """The request goes through a library that picks the provider from the model handed to it at run time."""
    return (s.get("provider") or "") not in ("google", "anthropic", "aws-bedrock") and (
        s.get("api") in MULTI_PROVIDER_API or s.get("how") in MULTI_PROVIDER_HOW or bool(MULTI_PROVIDER_TEXT.search(s.get("text") or "")))


def _ok(p: str) -> bool:
    try:
        re.compile(p)
        return True
    except re.error:
        return False
