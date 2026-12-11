"""The llm kind: how the code sends requests to language models (docs/kinds.md "the llm kind").

Discovery (extract.py, node_extract.py, go_extract.py, rust_extract.py, java_extract.py) finds every request the code sends (an SDK call, a POST to a model API's path, the
callers of a wrapper that is handed the prompt) and system prompts where the code writes them, and reads each request into
parts (prompt.py): text written in the code, values that change per call, and what the reader could not follow. Nothing of
the repository runs and no model is called.

Rules, slice 1 (every finding is a flag: nothing here is measured against a provider, so nothing is called a fix):
  cache_order          the fixed text of the head (tools, system prompt) comes after a part that changes per call: a provider's
                       prefix cache reuses nothing past that part. The tokens it could reuse once the changing parts move after
                       the fixed text are counted from the code's own text (tiktoken's o200k_base; estimated from characters without it).
  cache_unused         an Anthropic request whose fixed prefix reaches the provider's minimum and carries no `cache_control`:
                       Anthropic caches only when asked (OpenAI-compatible APIs and Gemini cache a long prefix by themselves).
  limit_*              the reply is capped (max_tokens and its kin) and nobody reads why it stopped (finish_reason /
                       stop_reason / finishReason). A cap is not a problem by itself: a warning only says what a reply cut at
                       the cap does next, read from the code after the call (the caller's, when a wrapper hands the reply on):
                         limit_fails    parsed with no handler, or a handler that raises: the request fails at the cap
                         limit_default  parsed in a try whose handler goes on with a default: a wrong result, no error
                         limit_cut      the text is stored, returned or shown as if complete (not for a cap at most
                                        `short_cap_tokens`: a title, a label)
                       Not flagged: the output is not used, or the code checks why it stopped.
  reasoning_cap        a reasoning model given a cap at most `reasoning_cap_tokens`: its hidden reasoning counts against the cap,
                       so the visible answer can come back empty or cut.
  json_from_text       the reply's text is parsed as JSON (possibly after cutting it out of fences or prose) and the request asks
                       for no structured output: any reply that is not exactly JSON fails the parse (setting `json_from_text`).
A model the code does not name (configuration or a gateway picks it) is read from the user's answer (an `expect` learning
with key `model`); without one, `reasoning_cap` and `cache_unused` are raised only as "depends on the model", with the
open question that settles it, and only under the strict conditions of depends.py.
Model calls one at a time in a loop, embeddings one text per request and a blocking model client in async code: batching.py
(the calls kind leaves those lines to this kind when both run). A client built per call is the calls kind's (section 9).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .. import Kind, clientcode, finding, handoff_text, measure as kmeasure, outcome, proof, register
from ..calls import rules as crules
from . import ask as AK, batching as BT, cacheloop as CL, depends as D, fixes as F, framed as FR, judge as JG, offline as OF, prompt as P, remedies as RM, room as R, timeouts as TO, verify as VF, worth as W

DEFAULTS = {"chars_per_token": 4.0, "wide_chars_per_token": 1.5, "min_cache_tokens": 1024, "min_gain_tokens": 1024,
            "reasoning_cap_tokens": 2048, "short_cap_tokens": 64, "max_sites": 50000, "max_callers": 50,
            "room_factor": 2.0, "string_field_tokens": 40, "json_from_text": True,
            # an output limit at least this large leaves room for any reply a request asks for in one call: no limit finding
            "ample_cap_tokens": 16000,
            # a cap at most this is a probe (a key or connectivity check): no output-limit finding
            "probe_cap_tokens": 16,
            # the reply to one image with a short instruction (a page transcribed, a picture described): about what a dense
            # page of text holds
            "one_image_reply_tokens": 1500,
            # a model that thinks spends up to this much of the limit on reasoning before the reply (Gemini's and Claude's
            # largest default budgets): a limit at least this plus `ample_cap_tokens` is ample for it too
            "thinking_reserve_tokens": 32768,
            # a JSON reply whose size the schema or the prompt's example gives, at most this many tokens, needs only
            # `small_reply_room_factor` times its estimate (a small verdict, label or score: the estimate is close)
            "small_reply_tokens": 500, "small_reply_room_factor": 1.25,
            # a plain JS file of at least this many lines beside the src/ tree a bundler config builds is that build's output
            "bundle_min_lines": 2000,
            # Models that think when the request sets no thinking option, and whose thinking counts toward the output limit (the
            # provider's docs: Claude's current models run adaptive thinking when `thinking` is omitted; Gemini's REASONING entry).
            # Anthropic's minimum cacheable prefix by model, first match wins; other models: `min_cache_tokens` (Anthropic's prompt
            # caching docs; Amazon Bedrock documents its own minimums).
            "anthropic_min_cache_tokens": [[r"claude-(fable|mythos)-\d", 512], [r"claude-opus-([5-9]|\d\d)\b", 512],
                                           [r"claude-sonnet-(5-[5-9]|[6-9]|\d\d)\b", 512], [r"claude-haiku-([5-9]|\d\d)\b", 512],
                                           [r"claude-opus-4-[56]\b|claude-haiku-4-5\b", 4096], [r"claude-opus-4-7\b|mythos-preview", 2048],
                                           [r"haiku", 2048]],
            # Kimi (platform.kimi.ai Chat API, checked 2026-12-09): k2.6 thinks unless `thinking` is "disabled", k2.7-code and
            # the K3 series always think, and reasoning counts toward max_tokens.
            "thinks_by_default": [r"claude-(fable|mythos)\b", r"claude-(opus|sonnet|haiku)-([5-9]|\d\d)\b", r"kimi-k(2\.[6-9]|[3-9])"],
            **RM.SETTINGS,      # the remedies' settings (continuation rounds and prompt, models' max output)
            **TO.SETTINGS,      # timeouts and retries (timeouts.py)
            **BT.SETTINGS,      # model calls in loops, sync clients in async code (batching.py)
            **OF.SETTINGS,      # batch APIs for calls nobody waits for, long calls inline in a handler (offline.py)
            **AK.SETTINGS,      # the agent stage's (ask.py)
            **W.SETTINGS,       # worth: which findings are listed first (worth.py)
            **VF.SETTINGS,      # the agent's check of the shown findings (verify.py)
            **JG.SETTINGS}      # the agent's judge of every call site (judge.py)
# The tags a finding of this kind carries (docs/kinds.md "the llm kind"): one per rule, its impact and the evidence.
AREA = "Model calls"
TAGS = {"limit_fails": ("Fails at output limit", "correctness"), "limit_default": ("Silently wrong at output limit", "correctness"),
        "limit_cut": ("Silently cut at output limit", "correctness"), "reasoning_cap": ("Reasoning uses up the limit", "correctness"),
        "cache_order": ("Prompt cache: fixed text after changing text", "cost"), "cache_unused": ("Prompt cache: not enabled", "cost"),
        "json_from_text": ("JSON parsed from free text", "correctness"), **TO.TAGS, **BT.TAGS, **OF.TAGS}
EVIDENCE = "read from code"
# Models that reason before they answer, by family and version (later versions of a reasoning family included).
REASONING = re.compile(r"(?i)(^|/)(o[1-9](-mini|-pro)?\b|o[1-9]-|gpt-([5-9]|\d\d)|gpt-oss|deepseek-(r\d|reasoner|v4)|qwq|magistral|"
                       r"grok-[3-9]-?mini|grok-([4-9]|\d\d)|gemini-(2\.5(?!-flash-lite)|[3-9]|\d\d)|.*-thinking\b|phi-\d+-reasoning|qwen(3|[4-9]))")


# Paths of code that shows how to call the program rather than how it runs (the calls kind's sample paths), and migrations.
SAMPLE_OR_MIGRATION = re.compile(crules.SAMPLE_PATH.pattern + r"|(^|/)(migrations?|alembic|seeds?|seeders?)(/|$)", re.I)


# Scripts that try the model out rather than run the product, outside test folders: a file named for an eval anywhere
# (`evalSafety.cjs`, `run_answer_eval.py`), and a script in a scripts/tools/bin folder named for an evaluation, or first for
# a test, smoke test, check, try-out, benchmark or demo (`scripts/memoryEvaluation.ts`, `scripts/testRouting.ts`).
EVAL_WORDS = {"eval", "evals", "smoketest", "smoketests"}
# words that make a scripts/tools/bin file a try-out wherever they stand in its name (`socks_proxy_smoke.py`, `ocr_benchmark.py`)
SCRIPT_ANY_WORDS = {"evaluation", "evaluations", "smoke", "benchmark", "benchmarks"}
SCRIPT_WORDS = {"test", "tests", "smoke", "try", "check", "probe", "bench", "benchmark", "demo", "sample", "playground", "debug", "compare"}
# A file named as an example (`example_02.py`, `examples.ts`), anywhere: a worked example, not the product.
EXAMPLE_FILE = re.compile(r"(?i)(^|/)examples?(?:[_-]?\d+)?\.[^/.]+$")
SCRIPT_DIR = re.compile(r"(^|/)(scripts?|tools?|bin|hack|dev)/", re.I)
# A route that tries the model out or checks a provider is up (`app/api/test-model/route.ts`, `routes/health/status.ts`):
# a probe, not product work.
PROBE_ROUTE = re.compile(r"(?i)(^|/)(api|routes?|app|pages|handlers?|endpoints?)/(?:[^/]+/)*?(test|test[-_][\w-]+|[\w-]+[-_]test|"
                         r"health(?:z|check)?|ping)(/|\.[cm]?[jt]sx?$|\.py$|\.go$)")


OWN_API = "a request to the app's own API (a relative URL, or a proxy of the route the file serves), not a model provider"
# The set-aside reasons the coverage line counts (what a person may take for product code), in short words.
ASIDE_WORDS = {"an eval, smoke-test or demo script": "eval or smoke-test scripts", "example, benchmark, eval or migration path": "examples and evals",
               "an embedding, image or speech request: no text reply to cut or parse": "embedding, image or speech requests",
               "test code": "tests", "test support code (fixtures, mocks, test harnesses)": "tests",
               OWN_API: "requests to the app's own API", "a test or health-check route": "test or health-check routes"}
# Any other reason a request is set aside, in the coverage line (built, static or ignored files: copies and generated code).
OTHER_ASIDE = "built, vendored or ignored files"


def eval_script(file: str) -> bool:
    stem = re.sub(r"\.[^/.]+$", "", file.rsplit("/", 1)[-1])
    words = [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", stem)]
    if EVAL_WORDS & set(words):
        return True
    # a folder of a scripts/tools tree named for an evaluation or a benchmark (`scripts/latency-benchmark/run.ts`)
    m = SCRIPT_DIR.search(file)
    if m:
        dirs = file[m.end():].split("/")[:-1]
        if any((EVAL_WORDS | SCRIPT_ANY_WORDS) & {w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", d)} for d in dirs):
            return True
    return bool(words) and bool(SCRIPT_DIR.search(file)) and (words[0] in SCRIPT_WORDS or bool(SCRIPT_ANY_WORDS & set(words)))


def set_aside(s: dict, root=None) -> str:
    """Why a model call is not judged ('' when it is). A request spends money and can be cut wherever it runs: on a
    server, in a worker, a command, a script or a browser page, so where the trace found it entered says nothing here
    (the calls kind's server-path set-asides do not apply). Set aside: tests and test support, sample code (examples,
    demos, docs, notebooks, benchmarks, evals), migrations and seeds, built, static or ignored files, and a system prompt
    kept at module level (its findings are the request's that sends it)."""
    file = str(s.get("file") or "")
    if s.get("is_test") or s.get("role") == "test":
        return "test code"
    if crules.TEST_DOUBLE.search(file) or re.search(r"(?i)(^|_)(mock|fake|stub)s?(_|$)|Mock|Fake|Stub", s.get("function") or ""):
        return "test support code (fixtures, mocks, test harnesses)"
    # a JVM package path is a namespace (`com/acme/samples/shop`), not a samples folder: only the folders
    # above the source root say where the code sits
    where = re.split(r"/src/\w+/(?:java|kotlin)/", "/" + file)[0] + "/" if re.search(r"\.(java|kt|kts)$", file) else file
    if s.get("output"):
        return "an embedding, image or speech request: no text reply to cut or parse"
    if s.get("own_api"):
        return OWN_API
    if s.get("role") == "migration" or SAMPLE_OR_MIGRATION.search(where) or EXAMPLE_FILE.search(file):
        return "example, benchmark, eval or migration path"
    if eval_script(file):
        return "an eval, smoke-test or demo script"
    if PROBE_ROUTE.search(file):
        return "a test or health-check route"
    why = clientcode.reason(root, file)
    if why and not why.startswith("client code"):               # a client app's model call costs the same
        return why
    if built_bundle(root, file):
        return "built or bundled output"
    if s.get("api") == "prompt" and not s.get("function") and (s.get("symbol") or "<module>") == "<module>":
        # a prompt kept at module level is sent by a request elsewhere: whether that request caches it is the request's
        return "a module-level prompt: judged with the request that sends it"
    return ""


# A committed build of the repository's own sources: a sourcemap comment at its end, or a plain JS file of
# `bundle_min_lines` lines or more outside the src/ tree that a bundler config in its folder (or the one above) builds (`electron/index.js` next to
# `electron/src/` and `electron.vite.config.ts`). Its requests are copies of the source's: set aside, counted as built output.
JS_OUT = re.compile(r"\.[cm]?js$")
SOURCE_MAP = re.compile(r"//[#@]\s*sourceMappingURL=")
BUNDLER_CONFIG = re.compile(r"^(?:[\w.-]*vite|webpack|rollup|esbuild|tsup|rspack|rolldown|parcel)\.config\.[cm]?[jt]s$|^\.parcelrc$")
_BUNDLE = {"min_lines": DEFAULTS["bundle_min_lines"]}
_BUNDLES: dict = {}


def built_bundle(root, file: str) -> bool:
    if root is None or not JS_OUT.search(file or "") or re.search(r"(^|/)src/", file):
        return False
    key = (str(root), file)
    if key not in _BUNDLES:
        _BUNDLES[key] = _bundle(Path(root), file)
    return _BUNDLES[key]


def _bundle(root: Path, file: str) -> bool:
    try:
        text = (root / file).read_text(errors="replace")
    except OSError:
        return False
    if SOURCE_MAP.search(text[-4096:]):
        return True
    if text.count("\n") < int(_BUNDLE["min_lines"]):
        return False
    d = (root / file).parent
    for _ in range(2):      # the file's folder or the one above it (`out/main/index.js` under the package)
        try:
            names = os.listdir(d)
        except OSError:
            names = []
        if "src" in names and any(BUNDLER_CONFIG.match(n) for n in names):
            return True
        if d == root:
            break
        d = d.parent
    return False


# A request whose reply is not text (an embedding, an image, speech): read in the request's own lines, or (for an output
# setting, which a chat request never carries) in the lines just before it, where its config is built.
MEDIA_SPAN = re.compile(r"/embeddings\b|\bembeddings?\.create\b|Embeddings?Request|CreateEmbedding|\bembed_?content\b|\bembedContent\b|"
                        r"/audio/speech\b|/images/(?:generations|edits)\b|\bimages\.(?:generate|edit)\b")
MEDIA_NEAR = re.compile(r"(?i)\bresponse_?modalities\b[\s\S]{0,80}?\b(?:image|audio)\b|\bspeech_?config\b|\bimage_?config\b|"
                        r"\bmodalities\b\s*[:=]\s*\[[^\]]*[\"'`]audio[\"'`]|/audio/speech\b|/images/(?:generations|edits)\b")
MEDIA_LINES_BEFORE = 40
EMBED_SPAN = re.compile(r"/embeddings\b|\bembeddings?\.create\b|Embeddings?Request|CreateEmbedding|\bembed_?content\b|\bembedContent\b")
# A raw HTTP send on a line (an embeddings call no reader followed is read as a raw request by the timeout rules)
RAW_SEND = re.compile(r"\bfetch\s*\(|\baxios(?:\.\w+)?\s*\(|\b(?:requests|httpx|session|client)\.(?:post|request)\s*\(|\bky\.post\s*\(|\bgot\.post\s*\(")
FN_START = re.compile(r"\s*(?:(?:pub(?:\([\w:]+\))?|export|default|async|static|public|private|protected|override|suspend)\s+)*"
                      r"(?:fn|def|func|function|fun)\b|.*=>\s*\{?\s*$")


def _mark_media(root: Path, sites: list[dict]) -> None:
    """Set `output` ('media') on requests that ask for an embedding, an image or speech, and on the callers that send
    through them (`via`): no text reply comes back to be cut or parsed, so the rules do not judge them."""
    texts: dict = {}
    marked, embeds = set(), set()
    for s in sites:
        if s.get("api") == "prompt" or s.get("via"):
            continue
        f = s.get("file") or ""
        if f not in texts:
            try:
                texts[f] = (root / f).read_text(errors="replace").split("\n")
            except OSError:
                texts[f] = []
        lines = texts[f]
        a, b = int(s.get("line") or 1), int(s.get("end_line") or s.get("line") or 1)
        span = "\n".join(lines[a - 1:b])
        start = max(a - 1 - MEDIA_LINES_BEFORE, 0)
        for i in range(a - 2, start - 1, -1):      # not past the start of the function the request is in
            if FN_START.match(lines[i]):
                start = i
                break
        near = "\n".join(lines[start:b])
        if MEDIA_SPAN.search(span) or MEDIA_NEAR.search(near):
            s["output"] = "media"
            marked.add((f, a))
            if EMBED_SPAN.search(span):
                s["embedding"] = True
                embeds.add((f, a))
    for s in sites:
        v = s.get("via") or {}
        if v and (v.get("file"), v.get("line")) in marked:
            s["output"] = "media"
            if (v.get("file"), v.get("line")) in embeds:
                s["embedding"] = True


# A URL written as a path on the page's own origin (`fetch("/api/chat")`, `` `${location.origin}/api/chat` ``), and the route a
# file serves (Next.js app and pages routers, SvelteKit, Remix-style `routes/`): a request to it is the app talking to its own
# backend, whatever the path looks like (`/api/chat` is also Ollama's)
RELATIVE_URL = re.compile(r"""(?:fetch|axios(?:\.\w+)?|\.(?:post|request))\s*\(\s*(?:[`'"]/(?!/)|`\$\{\s*(?:window\.)?location\.origin\s*\})""")
URL_PATH = re.compile(r"""[`'"](?:https?://[^/`'"]+|\$\{[^}]+\})?(/[\w./-]+)[`'"?]""")
ROUTE_FILE = re.compile(r"(?:^|/)(?:app|pages|routes)/(.+?)/(?:route|\+server|index)\.[jt]sx?$|(?:^|/)pages/(api/.+?)\.[jt]sx?$")


def _served(file: str) -> str:
    m = ROUTE_FILE.search(file)
    if not m:
        return ""
    path = m.group(1) or m.group(2)
    return "/" + "/".join(p for p in path.split("/") if not (p.startswith("(") and p.endswith(")")))


def _mark_own_api(root: Path, sites: list[dict]) -> None:
    """Set `own_api` on raw HTTP requests that go to the app's own API (a relative URL, or the path of the route the file
    itself serves: a proxy), and on the callers that send through them."""
    marked = set()
    for s in sites:
        if s.get("how") != "http" or s.get("via"):
            continue
        a, b = int(s.get("line") or 1), int(s.get("end_line") or s.get("line") or 1)
        lines = RM._lines(root, s.get("file") or "")
        text = "\n".join(lines[a - 1:b]) or str(s.get("code") or "")
        own = bool(RELATIVE_URL.search(text))
        served = _served(str(s.get("file") or ""))
        if not own and served:
            own = any(p.rstrip("/") == served.rstrip("/") for p in URL_PATH.findall(text))
        if own:
            s["own_api"] = True
            marked.add((s.get("file"), a))
    for s in sites:
        v = s.get("via") or {}
        if v and (v.get("file"), v.get("line")) in marked:
            s["own_api"] = True


def settings_of(st: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (st or {}).items():
        if k in out and isinstance(out[k], bool):
            if isinstance(v, bool):
                out[k] = v
        elif k in out and isinstance(out[k], list):
            if isinstance(v, list) and all(isinstance(x, str) for x in v) and all(isinstance(x, str) for x in out[k]):
                out[k] = v
            elif isinstance(v, list) and all(isinstance(x, (list, tuple)) and len(x) == 2 and isinstance(x[0], str)
                                             and isinstance(x[1], int) and not isinstance(x[1], bool) for x in v):
                out[k] = [list(x) for x in v]
        elif k in out and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = v
        elif k in out and isinstance(out[k], str) and isinstance(v, str) and v.strip():
            out[k] = v
    return out


@register
class Llm(Kind):
    name = "llm"
    label = "Model calls"
    one = "model call"
    prefix = "LM"
    unit = "model request"          # the count is the requests judged: prompts and set-aside requests are not counted in it
    items_per_call = 3              # agent questions (ask.py) per call; one question covers a wrapper or a function
    cost_per_item_usd = (0.04, 0.20)    # per question, before the ledger has calls of its own
    harm_is_bug = True
    rule_harm = {"limit_fails": ("fails when a reply reaches its output limit", "bug"),
                 "limit_default": ("a wrong result, no error, when a reply reaches its output limit", "bug"),
                 "limit_cut": ("a reply cut at its output limit used as complete", "bug"),
                 "reasoning_cap": ("an empty or cut answer: reasoning uses up the output limit", "bug"),
                 "json_from_text": ("fails or goes on with a default when a reply is not exactly JSON", "bug"), **TO.RULE_HARM}
    reasons = {
        "llm.cache_order_flag_only": ("not_judged", "the prompt's fixed text comes after a part that changes per call: no provider "
                                                    "cache reuses it (counted from the code's text; the answers after the move are not compared)"),
        "llm.cache_unused_flag_only": ("not_judged", "a long fixed prefix sent to Anthropic without cache_control (counted from the "
                                                     "code's text; the saving depends on how often it is sent)"),
        "llm.limit_fails_flag_only": ("not_judged", "a reply cut at its output limit fails to parse and the request fails (read from code)"),
        "llm.limit_default_flag_only": ("not_judged", "a reply cut at its output limit falls back to a default without an error (read from code)"),
        "llm.limit_cut_flag_only": ("not_judged", "a reply cut at its output limit is used as if complete (read from code)"),
        "llm.reasoning_cap_flag_only": ("not_judged", "a reasoning model's cap is small enough for its reasoning to use it up"),
        "llm.json_from_text_flag_only": ("not_judged", "the reply's text is parsed as JSON and the request asks for no structured output (read from code)"),
        "llm.depends_on_model": ("not_judged", "the model is not named in the code: the finding holds for some models the repository "
                                               "supports, and the open question settles it"),
        **TO.REASONS,
        **BT.REASONS,
        **OF.REASONS,
    }
    measures = {"cached_prefix_tokens": ("tokens a provider cache can reuse per call (est.)", "tokens"),
                "fixed_tokens": ("fixed text in the request (est.)", "tokens")}

    def discover(self, ctx):
        st = settings_of(ctx.settings)
        _BUNDLE["min_lines"] = int(st["bundle_min_lines"])
        from . import extract
        out = extract.sites(ctx.root, ctx.by_lang, log=ctx.say, max_callers=int(st["max_callers"]))
        ts = list((ctx.by_lang or {}).get("typescript") or []) + list((ctx.by_lang or {}).get("javascript") or [])
        if ts:
            try:
                from . import node_extract
                out += node_extract.ts_sites(Path(ctx.root), ts, max_callers=int(st["max_callers"]))
            except Exception as e:      # noqa: BLE001 -- one language must not lose the others
                ctx.say(f"llm: node extraction stopped ({type(e).__name__}: {e})")
        go = list((ctx.by_lang or {}).get("go") or [])
        if go:
            try:
                from . import go_extract
                out += go_extract.go_sites(Path(ctx.root), go, max_callers=int(st["max_callers"]))
            except Exception as e:      # noqa: BLE001 -- one language must not lose the others
                ctx.say(f"llm: go extraction stopped ({type(e).__name__}: {e})")
        rs = list((ctx.by_lang or {}).get("rust") or [])
        if rs:
            try:
                from . import rust_extract
                out += rust_extract.rust_sites(Path(ctx.root), rs, max_callers=int(st["max_callers"]))
            except Exception as e:      # noqa: BLE001 -- one language must not lose the others
                ctx.say(f"llm: rust extraction stopped ({type(e).__name__}: {e})")
        jvm = list((ctx.by_lang or {}).get("java") or []) + list((ctx.by_lang or {}).get("kotlin") or [])
        if jvm:
            try:
                from . import java_extract
                out += java_extract.java_sites(Path(ctx.root), jvm, max_callers=int(st["max_callers"]))
            except Exception as e:      # noqa: BLE001 -- one language must not lose the others
                ctx.say(f"llm: java/kotlin extraction stopped ({type(e).__name__}: {e})")
        try:
            from . import batching
            out += batching.embed_sites(Path(ctx.root), ctx.by_lang or {}, out)
        except Exception as e:      # noqa: BLE001 -- one reader must not lose the others
            ctx.say(f"llm: embeddings reading stopped ({type(e).__name__}: {e})")
        _mark_media(Path(ctx.root), out)
        _mark_own_api(Path(ctx.root), out)
        sends = {s["provider"] for s in out if s.get("api") != "prompt"}
        for s in out:
            msgs = s.pop("_msgs", None) or []
            s["cache"] = P.measure(msgs, float(st["chars_per_token"]), float(st["wide_chars_per_token"]))
            s["need"] = _need(s.pop("_schema", None), msgs, st)
            if s.get("api") == "prompt":
                s["provider"] = next(iter(sends)) if len(sends) == 1 else "unknown"
        return out[: int(st["max_sites"])]

    def rules(self, ctx, sites):
        st = settings_of(ctx.settings)
        _BUNDLE["min_lines"] = int(st["bundle_min_lines"])
        cands, aside, seen = [], {}, set()
        cover = {"requests": 0, "by_how": {}, "prompts_read": 0, "prompts_not_read": 0, "system_prompts": 0, "via_wrapper": 0,
                 "limits_with_room": 0, "model_unknown": 0, "model_from_answer": 0, "json_parsed": 0}
        ev, res, texts, aside_ids = _model_context(ctx), _resolver(ctx), {}, set()
        for s in sites:
            if s.get("api") == "prompt":
                cover["system_prompts"] += 1
            else:
                cover["requests"] += 1
                cover["by_how"][s.get("how") or "?"] = cover["by_how"].get(s.get("how") or "?", 0) + 1
                cover["via_wrapper"] += 1 if s.get("via") else 0
            why = set_aside(s, ctx.root)
            if why:
                aside[why] = aside.get(why, 0) + 1
                aside_ids.add(id(s))
                continue
            c = s.get("cache") or {}
            if s.get("api") != "prompt":
                cover["prompts_read" if c.get("fixed_chars") else "prompts_not_read"] += 1
                cover["json_parsed"] += 1 if (s.get("usage") or {}).get("json") else 0
                if not s.get("model"):
                    s = _answered(s, res)       # the user's answer to "which model?", when there is one
                    cover["model_from_answer" if s.get("model") else "model_unknown"] += 1
            if s.get("api") != "prompt":
                s = _read_more(ctx.root, s, texts, cover)       # thinking turned off (framed.py)
            struct = bool((s.get("usage") or {}).get("json")) and (_struct_in_code(ctx.root, s, texts)
                                                                   or bool(s.get("via")) and _hands_tools(ctx.root, s.get("file"), s.get("line"), texts)
                                                                   or _text_tool_calls(ctx.root, s, texts))
            if s.get("api") != "prompt" and s.get("cap_key") and not (s.get("usage") or {}).get("finish_checked"):
                stop = _stop_seen(ctx.root, s, texts) or ("all" if s.get("via") and FR.stop_in_wrapper(ctx.root, s, texts) else "")
                if stop:
                    s = {**s, "usage": {**(s.get("usage") or {}), **({"finish_checked": True} if stop == "all" else {"stop_tool_only": True})}}
            roomy = _roomy(s, st)
            if not roomy and s.get("api") != "prompt" and s.get("cap_key") and not isinstance(s.get("cap"), int) \
                    and any(True for rule, _ in _rules(s, st) if rule.startswith("limit_")):
                # the limit is set from a name (a setting, a field, a factory's model): its default, read through them
                got = FR.cap_default(ctx.root, s, texts)
                if got and _roomy({**s, "cap": got[0], "need": s.get("need") or _one_image(ctx.root, s, texts, st)}, st):
                    roomy = True
                    cover["limits_set_elsewhere_with_room"] = cover.get("limits_set_elsewhere_with_room", 0) + 1
            elif not roomy and isinstance(s.get("cap"), int) and not s.get("need") and _one_image(ctx.root, s, texts, st) \
                    and _roomy({**s, "need": _one_image(ctx.root, s, texts, st)}, st):
                roomy = True        # one image in, its text out: the reply is bounded by what one page or picture holds
            if not roomy and any(True for rule, _ in _rules(s, st) if rule.startswith("limit_")) and _cap_deliberate(ctx.root, s, texts):
                roomy = True        # the authors raised the limit on purpose and say so next to it
                cover["limits_raised_on_purpose"] = cover.get("limits_raised_on_purpose", 0) + 1
            elif roomy and any(True for rule, _ in _rules(s, st) if rule.startswith("limit_")):
                cover["limits_with_room"] += 1      # a cut would matter, but the limit leaves room for what is asked
            found = list(_rules(s, st, struct))
            if s.get("api") != "prompt" and s.get("provider") == "anthropic" and not s.get("cache_control") \
                    and not any(r.startswith("cache_") for r, _ in found):
                loop = CL.tool_loop(ctx.root, s, texts)      # a tool loop resending its growing conversation, nothing cached
                if loop is not None:
                    pre = int((s.get("cache") or {}).get("prefix_tokens") or 0)
                    found.append(("cache_unused", {"after_tokens": pre, "floor": int(st["min_cache_tokens"]), "loop": loop}))
            if ev is not None and not s.get("model") and s.get("api") != "prompt":
                have = {r for r, _ in found}
                for r, i in D.candidates(s, st, ev, lambda m: _thinks({**s, "model": m}, st)):
                    if r not in have:
                        q = _ask(res, s)
                        found.append((r, {**i, "question": q, "command": _command(res, q)}))
            for rule, info in found:
                if rule.startswith("limit_") and roomy:
                    continue
                if rule == "reasoning_cap" and not s.get("model") and FR.exhaustion_handled(ctx.root, s, texts):
                    cover["reasoning_exhaustion_handled"] = cover.get("reasoning_exhaustion_handled", 0) + 1
                    continue        # the model is not known and the wrapper catches a reply emptied or cut at the limit
                if rule == "json_from_text" and FR.stream_frames(ctx.root, (info.get("parse") or {}).get("file"),
                                                                 int((info.get("parse") or {}).get("line") or 0), texts, F._lang(s)):
                    continue        # one event frame of a streamed reply, JSON by the protocol
                # one line can be a call of two requests (an interface with two implementations, each its own send):
                # each request keeps its finding; _group merges them by the fix
                v = s.get("via") or {}
                key = (rule, s.get("file"), s.get("line"), v.get("file"), v.get("line"))
                if key in seen:
                    continue
                seen.add(key)
                cands.append({**{k: s.get(k) for k in ("id", "file", "line", "symbol", "function", "code", "api", "how", "provider", "model", "cap",
                                                      "cap_key", "structured", "stream", "thinking", "need", "usage", "parts", "cache", "via", "origins",
                                                      "role", "language", "end_line", "form", "thinking_off", "cache_control",
                                                      "model_from")},
                              "id": f"{s['id']}-{rule}", "rule": rule, "info": info, "ask": False,
                              **({"cap": info["cap_low"]} if info.get("cap_low") is not None else {})})
        far = _far_cands(sites, st, ctx.root, texts, aside_ids)
        near = {_cause(c) for c in cands if c["rule"] == "json_from_text"}
        cover["json_parsed_further"] = len({_cause(c) for c in far} - near)     # parses only the reply followed up found
        cands += far
        n_callers = len(cands)
        cands = _group(cands, ctx.root)
        # timeouts and retries: one finding per send line or per retry, never grouped with the limit rules (timeouts.py)
        try:
            # an embeddings request is set aside from the reply rules, not from these: a hung one stalls its caller the same
            embeds = [s if s.get("how") == "http" or not RAW_SEND.search(str(s.get("code") or "")) else {**s, "how": "http"}
                      for s in sites if id(s) in aside_ids and (s.get("embedding") or s.get("api") == "embeddings")
                      and not set_aside({**s, "output": None}, ctx.root)]
            tcands, cover["timeouts"] = TO.candidates([s for s in sites if s.get("api") != "prompt" and id(s) not in aside_ids] + embeds,
                                                      st, ctx.root)
            cands += tcands
        except Exception as e:      # noqa: BLE001 -- these rules must never lose the kind's other findings
            ctx.say(f"llm: timeouts and retries stopped ({type(e).__name__}: {e})")
        # model calls in loops, one text per embeddings request, sync clients in async code: one finding per loop or send
        try:
            groups: list = []
            bcands, cover["loops"] = BT.candidates(sites, st, ctx.root, groups)
            measured = _calls_measured(ctx)
            if measured:
                # the same loop or blocking call, measured by the calls kind on its stand-in: its finding, not this flag
                kept = [c for c in bcands if not (BT.lines_of(c) & measured)]
                cover["loops"]["measured_by_calls"] = len(bcands) - len(kept)
                cover["loops"]["flagged_loops"] = sum(1 for c in kept if c.get("rule") != "sync_in_async")
                bcands = kept
            try:
                # loops nobody waits on, to a provider with a batch API: one finding per loop with the loop rules (offline.py)
                bcands, cover["batch"] = OF.batch(bcands, groups, st, ctx.root, res)
            except Exception as e:      # noqa: BLE001 -- the batch reading must never lose the loop findings
                ctx.say(f"llm: batch rule stopped ({type(e).__name__}: {e})")
            cands += bcands
        except Exception as e:      # noqa: BLE001 -- these rules must never lose the kind's other findings
            ctx.say(f"llm: loop and async rules stopped ({type(e).__name__}: {e})")
        try:
            icands, cover["inline"] = OF.inline([s for s in sites if id(s) not in aside_ids], st, ctx.root)
            cands += icands
        except Exception as e:      # noqa: BLE001
            ctx.say(f"llm: inline handler rule stopped ({type(e).__name__}: {e})")
        if res is not None:
            for c in cands:
                if (c.get("info") or {}).get("question"):
                    res.depends({"question": c["info"]["question"]}, c["id"])
            try:
                res.save(self.name)
            except Exception:       # noqa: BLE001 -- a question is never worth a failed scan
                pass
        try:
            p = Path(ctx.out_dir) / "kinds" / "llm-rules.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"sites": len(sites), "coverage": cover, "candidates": len(cands), "set_aside": aside,
                                     "by_rule": _count(c["rule"] for c in cands), "caller_candidates": n_callers,
                                     "grouped_at_wrapper": sum(1 for c in cands if c.get("callers"))}, indent=1))
        except OSError:
            pass
        return unique_ids(cands) + AK.candidates(ctx, sites, st)     # the questions static code leaves to the agent (ask.py)

    def questions(self, ctx, cands):
        return AK.questions(ctx, cands)

    def ask(self, ctx, cands, runner):
        AK.ask(self, ctx, cands, runner)

    def verify(self, ctx, cands):
        static = [c for c in cands if c.get("rule") != AK.RULE]
        out = [_model_words(self._finding(ctx, c), c) for c in static]
        asks = [c for c in cands if c.get("rule") == AK.RULE]
        from .doubts import attach      # each finding's `check` and named `doubts`, from its own data (doubts.py)
        return [attach(f) for f in unique_ids(out + (AK.findings(self, ctx, asks, static, out) if asks else []))]

    def worth(self, ctx, findings):
        """Each finding's `worth` (worth.py), read once heat has its entry points: a lower-value finding stays a finding,
        listed after the others."""
        W.mark(findings, ctx.root, settings_of(ctx.settings))

    def recheck(self, ctx, findings, runner):
        """The agent's judge of every call site (judge.py), then its check of the shown findings the judge did not settle
        (verify.py), after worth: a refuted one is ranked low, an issue the judge adds is a finding."""
        JG.run(self, ctx, findings, runner)
        VF.run(self, ctx, findings, runner)

    def coverage(self, ctx, sites):
        """What was not looked at, as counts (unread.py): files in languages no reader of this kind reads that name a model
        SDK or a model API, and model calls in read languages made through an agent framework or a host's SDK the readers
        do not follow."""
        from ...discover import list_files
        from . import unread
        files = list_files(Path(ctx.root))
        found = unread.count(Path(ctx.root), files)
        queue: list = []
        fw = unread.frameworks(Path(ctx.root), files, sites or [], queue)
        aside: dict = {}
        for s in sites or []:
            if s.get("api") != "prompt":
                why = set_aside(s, ctx.root)
                if not why and not s.get("model") and D.multi_provider(s):
                    # found, but which provider gets it is chosen at run time: the provider-dependent rules stay open
                    queue.append({"file": s.get("file"), "line": s.get("line"), "reason": "provider chosen at run time",
                                  "library": s.get("api") if s.get("api") == "ai_sdk" else s.get("how") or "sdk"})
                if why:
                    w = ASIDE_WORDS.get(why, OTHER_ASIDE)
                    aside[w] = aside.get(w, 0) + 1
        n = sum(aside.values())
        # the count line says the requests judged; with these, every request found is counted once
        put = (f"set aside {n} request{'s' if n != 1 else ''} (" + ", ".join(f"{w} {k}" for w, k in sorted(aside.items(), key=lambda kv: -kv[1])) + ")"
               if aside else "")
        rt = sum(1 for q in queue if q["reason"] == "provider chosen at run time")
        rt = f"provider chosen at run time: {rt} request{'s' if rt != 1 else ''}" if rt else ""
        tl = _timeout_line(ctx)
        bl = _loops_line(ctx)
        ol = _batch_line(ctx)
        line = "; ".join(x for x in (unread.line(found), unread.frameworks_line(fw), rt, put, tl, bl, ol, AK.line(AK.summary(ctx.out_dir)), JG.line(JG.summary(ctx.out_dir)), VF.line(VF.summary(ctx.out_dir))) if x)
        return {"line": line, "not_read": found, "not_followed": fw, "not_followed_sites": queue, "set_aside": aside,
                "read": sorted(unread.READ), **({"timeouts": tl} if tl else {}), **({"loops": bl} if bl else {}),
                **({"batch": ol} if ol else {})} if line or queue else None

    def counted_sites(self, ctx, sites) -> int:
        """The model requests judged: not the prompts written apart from them, not the requests set aside (the coverage
        line counts those), so the count and the set-aside count add up to every request found."""
        return sum(1 for s in sites or [] if s.get("api") != "prompt" and not set_aside(s, ctx.root))

    def _finding(self, ctx, c) -> dict:
        st = settings_of(ctx.settings)
        rule, info, cache = c["rule"], c["info"], c.get("cache") or {}
        site = {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}
        where = f" (sent by {c['via']['function']} at {c['via']['file']}:{c['via']['line']})" if c.get("via") else ""
        reqs = info.get("requests") if rule != "json_from_text" else None
        if reqs and len(reqs) > 1:
            where = " (sends " + "; ".join(f"{r['function'] or 'a request'} at {r['file']}:{r['line']}" + (f", {r['model']}" if r.get("model") else "")
                                           + (f": a cut reply {DOES[r['rule']][0]}" if r.get("rule") in DOES and len({x.get('rule') for x in reqs}) > 1 else "")
                                           for r in reqs) + ")"
        many = _callers_words(c)
        if many:
            where = f" ({many} of this wrapper)"
        extra = {"llm": {"rule": rule, "api": c.get("api"), "how": c.get("how"), "provider": c.get("provider"), "model": c.get("model"),
                         "language": c.get("language"),
                         "cap": c.get("cap"), "cap_key": c.get("cap_key"), "structured": c.get("structured"), "parts": c.get("parts"),
                         "cache": {k: v for k, v in cache.items() if k != "messages"}, "via": c.get("via"), **info,
                         **({"callers": c["callers"], "callers_total": len(c["callers"]), "wrapper": c.get("wrapper")} if many else {})},
                 "rule": rule,
                 "tags": {"area": AREA, "rule": TAGS[rule][0], "impact": TAGS[rule][1], "evidence": EVIDENCE}}
        if rule in ("cache_order", "cache_unused"):
            before = cache.get("prefix_tokens") or 0
            after = info["after_tokens"]
            pr = proof(source="claimed", measures=[
                kmeasure("cached_prefix_tokens", "tokens", before, after, better="higher"),
                kmeasure("fixed_tokens", "tokens", cache.get("fixed_tokens"), cache.get("fixed_tokens"), verdict=False)],
                inputs={"family": "the request as the code writes it, read without running; " + _counted(cache.get("counter"), st)})
            if rule == "cache_order":
                first = cache.get("first") or {}
                title = f"Prompt cache: {before:,} of about {after:,} fixed tokens reusable; a part that changes per call comes first"
                summary = (f"The {first.get('role')} text starts with `{first.get('text')}` ({first.get('where')}), which changes per call; about "
                           f"{after - before:,} tokens of fixed text follow it{where}. Moved after the fixed text, a provider's prefix cache "
                           f"can reuse about {after:,} tokens per call.")
                fix = F.fixed_first(c, str(first.get("text") or ""), after - before)
            elif info.get("loop"):
                lp = info["loop"]
                rounds = f"up to {lp['rounds']} rounds" if lp.get("rounds") else "a round per tool call"
                title = f"Prompt cache unused: a tool loop resends its whole conversation to Anthropic each round ({rounds})"
                summary = (f"The loop in {lp.get('function') or 'the caller'} ({lp['file']}:{lp['line']}) adds the model's turn and the tool "
                           f"results to the messages and sends them again{where}: every round resends the system prompt, the tools and "
                           f"every earlier round, and no block carries cache_control, so Anthropic caches none of it. The size per round "
                           f"is what the model and the tools return (not read from the code); a prefix counts once it reaches the "
                           f"model's minimum (about {info.get('floor'):,} tokens or more).")
                fix = F.cache_control(c)
                fix["words"] += (" In a tool loop, also mark the last message of each round (or set top-level cache_control), so "
                                 "the conversation so far is read from the cache on the next round.")
            else:
                title = f"Prompt cache unused: about {before:,} fixed tokens sent to Anthropic without cache_control"
                summary = (f"About {before:,} tokens of fixed prefix{where}; Anthropic caches a prefix only when a block carries cache_control. "
                           f"Cached reads are billed at about a tenth of input price; a write costs more than an uncached read, so it pays "
                           f"once the same prefix is sent again within the cache's lifetime.")
                fix = F.cache_control(c)
            if many:
                title += f" ({many})"
            o = outcome(self.name, "not_judged", f"llm.{rule}_flag_only", source="claimed",
                        evidence={"prefix_tokens": before, "after_tokens": after, "first": (cache.get("first") or {}).get("where", "")},
                        next_step="move the parts that change per call after the fixed text" if rule == "cache_order" else "add cache_control")
            sev = "medium" if after - (before if rule == "cache_order" else 0) >= 4 * int(st["min_gain_tokens"]) else "low"
            if info.get("loop") and (info["loop"].get("rounds") or 0) >= 10:
                sev = "medium"
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, proof=pr, harm="cost", severity=sev, confidence="medium",
                           summary=summary, fix=fix, extra=extra)
        if rule.startswith("limit_"):
            cap = c.get("cap")
            if many and len(c.get("caps") or []) > 1:
                cap = f"{c['caps'][0]}..{c['caps'][-1]}"
            # a cap whose value the code does not write (config, an environment variable, a caller): said so, never "=?"
            at = f"{c.get('cap_key')}={cap}" if cap is not None else f"a {c.get('cap_key') or 'limit'} set outside the code"
            what = {"limit_fails": "fails to parse, and the request fails",
                    "limit_default": "fails to parse and the code goes on with its fallback: a wrong result and no error",
                    "limit_cut": "is used as if it were complete"}[rule]
            if info.get("on_cut") == "parse":
                what = "fails the SDK's schema parse, and the request fails"
            title = f"{TAGS[rule][0]}: a reply cut at {at} {what.split(',')[0]}"
            never = "checks why it stopped only when the reply is a tool call" if (c.get("usage") or {}).get("stop_tool_only") else "never reads why it stopped"
            summary = (f"{c.get('function') or 'The function'} caps the reply at {at} and {never}{where}. "
                       f"A reply that reaches the limit {what}. A limit is fine; the missing check of why the reply stopped is the issue.")
            if many:
                title += f" ({many})"
                n, _, does = many.partition(": ")
                summary = (f"{c.get('function') or 'The wrapper'} caps the reply at {at} and {never}. "
                           f"It has {n}{': at a cut reply ' + does if does else ''}. A limit is fine; one check of why the reply stopped, "
                           f"here, covers every caller.")
            o = outcome(self.name, "not_judged", f"llm.{rule}_flag_only", source="claimed",
                        evidence={"cap": c.get("cap"), "cap_key": c.get("cap_key"), "on_cut": info.get("on_cut") or ""},
                        next_step="check why the reply stopped (the API's finish or stop reason) and retry with a larger limit or fail with a clear error")
            fix = RM.as_fix(RM.limit_options({**c, "on_cut": info.get("on_cut") or ""}, st, ctx.root, _thinks(c, st)))
            return finding(self.name, id=c["id"], title=title, site=site, outcome=o, harm="correctness",
                           severity="low" if rule == "limit_cut" else "medium", confidence="medium", summary=summary, fix=fix, extra=extra)
        if rule == "json_from_text":
            return _json_finding(self, c, site, where, many, extra, st, ctx.root)
        if rule in TO.RULES:
            return TO.finding(self, c, st, ctx.root)
        if rule in BT.RULES:
            return BT.finding(self, c, st, ctx.root)
        if rule in OF.RULES:
            return OF.finding(self, c, st, ctx.root)
        # reasoning_cap
        title = f"Reasoning model {c.get('model')} capped at {c.get('cap')} tokens: its reasoning counts against the cap"
        summary = (f"{c.get('model')} spends hidden reasoning tokens out of {c.get('cap_key')}={c.get('cap')}{where}; on a harder input the "
                   f"visible answer comes back empty or cut.")
        if info.get("by_default"):
            summary += " The request sets no thinking option, and this model thinks by default."
        if many:
            title += f" ({many})"
        o = outcome(self.name, "not_judged", "llm.reasoning_cap_flag_only", source="claimed", evidence={"model": c.get("model"), "cap": c.get("cap")},
                    next_step="raise the cap (or lower the reasoning effort) and check why the reply stopped")
        return finding(self.name, id=c["id"], title=title, site=site, outcome=o, harm="correctness", severity="medium", confidence="medium",
                       summary=summary, fix=RM.as_fix(RM.reasoning_options(c, st, max(int(st["reasoning_cap_tokens"]) * 4, 8192), ctx.root)), extra=extra)

    report_has_heat = True      # the section's own table says how often each runs

    def handoff(self, f):
        """The generic hand-off, said as what it is: read from code, not tested (a flag, never "could not be judged"), the
        callers of a grouped finding listed, and what was not run in place of the measured-inputs line."""
        from . import view
        lines = handoff_text(f).split("\n")
        o = f.get("outcome") or {}
        lines = [view.state_line(f, (self.reasons.get(o.get("reason") or "") or ("", ""))[1]) if x.startswith("State: ") else x for x in lines]
        lines[-1] = view.NOT_RUN
        more = caller_lines(f)
        if more:
            lines[-1:-1] = [f"Callers ({(f.get('llm') or {}).get('callers_total') or len(more)}): the fix is in the wrapper, here", *more]
        lines[-1:-1] = view.agent_lines(f) + JG.lines(f) + VF.lines(f)
        return "\n".join(lines)

    def report_html(self, ctx, findings):
        from . import view
        return view.section(ctx.out_dir, findings, self.handoff)


def _timeout_line(ctx) -> str:
    """The timeouts and retries coverage line, from the rules pass's counts (kinds/llm-rules.json); '' before it ran."""
    try:
        got = json.loads((Path(ctx.out_dir) / "kinds" / "llm-rules.json").read_text())
        return TO.coverage_words((got.get("coverage") or {}).get("timeouts") or {})
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def _calls_measured(ctx) -> set:
    """Lines the calls kind measures in this scan (a loop or a blocking call it replays); empty when it did not run."""
    sites = (((ctx.inventory or {}).get("kinds") or {}).get("calls") or {}).get("sites") or []
    if not sites or ctx.root is None:
        return set()
    try:
        from ..calls import measured_lines, measure as CM
        return {(f, int(n)) for f, n in measured_lines(Path(ctx.root), sites, int(CM.settings_of(ctx.settings)["max_loop_hops"]))}
    except Exception:       # noqa: BLE001 -- the calls kind not loadable: the flag stays
        return set()


def _loops_line(ctx) -> str:
    """The loops and sync-in-async coverage line, from the rules pass's counts; '' before it ran."""
    try:
        got = json.loads((Path(ctx.out_dir) / "kinds" / "llm-rules.json").read_text())
        return BT.coverage_words((got.get("coverage") or {}).get("loops") or {})
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def _batch_line(ctx) -> str:
    """The batch API and inline-handler coverage line, from the rules pass's counts; '' before it ran."""
    try:
        got = (json.loads((Path(ctx.out_dir) / "kinds" / "llm-rules.json").read_text()).get("coverage") or {})
        return "; ".join(x for x in (OF.coverage_words(got.get("batch") or {}), OF.inline_words(got.get("inline") or {})) if x)
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def _json_finding(kind, c: dict, site: dict, where: str, many: str, extra: dict, st: dict, root=None) -> dict:
    """The json_from_text finding: where the reply's text is parsed, what a bad parse does, the structured-output fix."""
    info = c.get("info") or {}
    js = info.get("parse") or {}
    does = {"fails": "fails, and the request fails", "default": "fails and the code goes on with its fallback: a wrong result, no error"}.get(
        info.get("on_bad") or "", "fails")
    cut = " after cutting the JSON out of the text" if js.get("cut_out") else ""
    title = f"{TAGS['json_from_text'][0]}: no structured output asked; a reply that is not exactly JSON {does.split(',')[0]}"
    if many:
        title += f" ({many})"
    more = len(info.get("requests") or []) - 1
    if more > 0 and where.endswith(")"):
        where = where[:-1] + f", and {more} more request{'s' if more > 1 else ''})"
    summary = (f"{c.get('function') or 'The function'} parses the reply's text as JSON at {js.get('file')}:{js.get('line')}{cut}{where}, "
               f"and the request asks for no structured output. A reply with prose, a fence or a missing brace {does}.")
    if info.get("parses_in_callers"):
        n = len(c.get("callers") or [])
        summary = (f"{c.get('function') or 'The wrapper'} sends the request and asks for no structured output; {n} callers parse the "
                   f"reply's text as JSON (first at {js.get('file')}:{js.get('line')}). A reply with prose, a fence or a missing brace "
                   f"{does}. One change here, a structured reply format, covers every caller.")
    o = outcome(kind.name, "not_judged", "llm.json_from_text_flag_only", source="claimed",
                evidence={"parse": f"{js.get('file')}:{js.get('line')}", "on_bad": info.get("on_bad") or "", "cut_out": bool(js.get("cut_out"))},
                next_step="ask for structured output (a JSON schema reply format, or one forced tool whose arguments are read)")
    fix = RM.as_fix(RM.json_options(c, st, _thinks(c, st), info.get("question") or "", root))
    return finding(kind.name, id=c["id"], title=title, site=site, outcome=o, harm="correctness",
                   severity="low" if info.get("on_bad") == "default" else "medium", confidence="medium", summary=summary,
                   fix=fix, extra=extra)


def _model_words(f: dict, c: dict) -> dict:
    """A finding that depends on a model the code does not name says so, with the question that settles it; one judged on
    the model the user gave says where the model came from."""
    info = c.get("info") or {}
    if c.get("model_from") == "answer":
        f["summary"] = (f"Model from your answer: {c.get('model')}. " + f.get("summary", ""))[:300]
        (f.get("llm") or {})["model_from"] = "answer"
    if info.get("depends") not in ("model", "provider"):
        return f
    who = info["depends"]
    q = info.get("question") or ""
    sup = ", ".join((info.get("supported") or [])[:2])
    if c.get("rule") == "reasoning_cap":
        f["title"] = f"Depends on the model: a model that thinks would spend {c.get('cap_key')}={c.get('cap')} on reasoning"
        f["summary"] = (f"{c.get('function') or 'The function'} caps the reply at {c.get('cap_key')}={c.get('cap')} and sets no thinking option; "
                        f"the code does not name the model" + (f" (the repository names {sup})" if sup else "") +
                        f". A model that thinks by default can spend the cap on reasoning and answer empty.")
    elif who == "provider":
        f["title"] = ("Depends on the provider: " + f["title"])[:200]
        f["summary"] = (f"Depends on the provider: {info.get('sibling')}, and the repository can send to Anthropic"
                        + (f" ({sup})" if sup else "") + ". " + re.sub(r"^About ", "about ", f.get("summary", "")))
    else:
        f["title"] = ("Depends on the model: " + f["title"])[:200]
        f["summary"] = (f"Depends on the model: the code does not name it" + (f" (the repository names {sup})" if sup else "") +
                        f"; {info.get('sibling')}. " + re.sub(r"^About ", "about ", f.get("summary", "")))
    tail = f" Answer {q} to settle it." if q else ""
    body = f["summary"] if len(f["summary"]) + len(tail) <= 300 else f["summary"][:297 - len(tail)].rsplit(" ", 1)[0] + "..."
    f["summary"] = body + tail
    f["severity"] = "low"
    f["outcome"] = outcome("llm", "not_judged", "llm.depends_on_model", source="claimed",
                           evidence={"question": q, "supported": info.get("supported") or [], "sibling": info.get("sibling") or ""},
                           next_step=f"answer {q}: {info.get('command') or 'codecop learn expect --model <model id>'}")
    (f.get("llm") or {}).update({"depends": who, "question": q})
    f["fix"] = _open_question(f.get("fix") or {}, c.get("rule") or "", q, info.get("command") or "")
    return f


def _open_question(fix: dict, rule: str, q: str, command: str) -> dict:
    """A finding that depends on the model carries its open question in every fix option (so in the console's panel and
    the numbered hand-off); a single fix becomes one option for that."""
    if not q:
        return fix
    cond = {"reasoning_cap": "only if the model thinks", "cache_unused": "only if the model is Anthropic's"}.get(rule, "only on some models")
    first = re.split(r"[,:;(]| so ", str(fix.get("words") or fix.get("change") or "Fix"))[0].strip()
    opts = fix.get("options") or ([{"id": fix.get("change") or "fix", "title": first if len(first) <= 80 else first[:77].rsplit(" ", 1)[0] + "...",
                                    "why": "", "tradeoffs": "", "fits_when": "", "words": fix.get("words") or "",
                                    "before": fix.get("before") or "", "after": fix.get("after") or "", "recommended": True}]
                                  if fix.get("words") or fix.get("after") else [])
    for i, o in enumerate(opts):        # the whole question once, on the first option; the others name it
        o["fits_when"] = (f"Depends on the model, {cond}: answer {q}" + (f" ({command})" if command and not i else "") + ". "
                          + str(o.get("fits_when") or "")).strip()
    return {**fix, "options": opts} if opts else fix


# What a cut reply does at each caller, in a few words, worst first (the grouped finding takes the worst caller's rule).
DOES = {"limit_fails": ("fails", "fail"), "limit_default": ("goes on with a default", "go on with a default"),
        "limit_cut": ("uses it as complete", "use it as complete")}


def _cause(c: dict) -> tuple:
    """What causes a caller's issue, as values: callers of one wrapper whose causes are equal share the wrapper's fix.
    A missing check of why the reply stopped is the wrapper's whatever cap each caller passes (the wrapper holds the
    reply); a reasoning cap is the cap; a cache finding is the prompt's text."""
    if c["rule"].startswith("limit_"):
        return ("limit",)
    if c["rule"] == "reasoning_cap":
        return (c["rule"], c.get("cap_key"), c.get("cap"), (c.get("info") or {}).get("depends"))
    if c["rule"] == "json_from_text":       # the parse: in the wrapper, one fix for every caller; in a caller, that caller's
        js = (c.get("info") or {}).get("parse") or {}
        return (c["rule"], js.get("file"), js.get("line"))
    cache = c.get("cache") or {}
    return (c["rule"], cache.get("fixed_chars"), cache.get("prefix_tokens"), cache.get("after_tokens"),
            (cache.get("first") or {}).get("text"))


def _own_cap(c: dict, root, texts: dict) -> bool:
    """The caller's own call writes the cap (its number is in the call's text): raising it is the caller's fix."""
    if not isinstance(c.get("cap"), int) or root is None or not c.get("file"):
        return False
    f = c["file"]
    if f not in texts:
        try:
            texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
        except (OSError, ValueError):
            texts[f] = []
    lo = int(c.get("line") or 1)
    hi = min(int(c.get("end_line") or lo), lo + 80)
    n = str(c["cap"])
    pat = r"(?<![\w.])" + r"[_,']?".join([n[: len(n) % 3 or 3]] + [n[i:i + 3] for i in range(len(n) % 3 or 3, len(n), 3)]) + r"(?![\w.])"
    return any(re.search(pat, line) for line in texts[f][lo - 1:hi])


def _group(cands: list[dict], root=None) -> list[dict]:
    """_group_sends, then one json_from_text finding per parse line: a parse reached through several requests lists them
    (`requests`), and a parse found by following the reply further up (`far`) joins the finding already at that parse."""
    out = _group_sends([c for c in cands if not c.get("far")], root)
    at = {}
    for c in out:
        if c["rule"] == "json_from_text":
            at.setdefault(_cause(c), c)
    for c in cands:     # every request a parse reads, the near ones' and the far ones'
        if c["rule"] != "json_from_text" or _cause(c) not in at and not c.get("far"):
            continue
        lead = at.setdefault(_cause(c), c)
        if lead is c and c.get("far"):
            out.append(c)
        info = lead.setdefault("info", {})
        if lead.get("callers"):
            continue        # parsed in the wrapper: its callers are listed
        reqs = list(info.get("requests") or [])
        for r in (c.get("info") or {}).get("requests") or [{"file": (c.get("via") or c).get("file"), "line": (c.get("via") or c).get("line"),
                                                             "function": (c.get("via") or c).get("function") or ""}]:
            if r.get("file") and not any((x["file"], x["line"]) == (r["file"], r["line"]) for x in reqs):
                reqs.append(r)
        info["requests"] = reqs
    for lead in at.values():        # the finding's own request is one of those it lists
        info = lead.get("info") or {}
        own = lead.get("via") or lead
        if info.get("requests") and not lead.get("callers") and not lead.get("far") and own.get("file") and \
                not any((x.get("file"), x.get("line")) == (own.get("file"), own.get("line")) for x in info["requests"]):
            info["requests"].insert(0, {"file": own.get("file"), "line": own.get("line"), "function": own.get("function") or ""})
    return _merge_requests(_same_callers(_parses_at_send(out)))


def _sends(c: dict) -> tuple:
    """The send lines a json_from_text candidate's reply comes from (its requests, else its via): ((file, line), ...)."""
    rows = (c.get("info") or {}).get("requests") or ([c["via"]] if c.get("via") else [])
    return tuple(sorted({(str(r.get("file")), int(r.get("line") or 0)) for r in rows if isinstance(r, dict) and r.get("file")}))


def _parses_at_send(cands: list[dict]) -> list[dict]:
    """json_from_text parsed in several callers of one shared send (a wrapper that hands its reply back, each caller parsing
    it): the fix is the send's (ask for structured output there), so one finding at the send, listing each parse as a caller
    (`callers`: file, line, function, on_bad). A parse that is alone on its send keeps its own finding."""
    by: dict = {}
    for c in cands:
        if c["rule"] == "json_from_text" and not c.get("callers"):
            s = _sends(c)
            if s and any((c.get("file"), int(c.get("line") or 0)) != x for x in s):
                by.setdefault(s, []).append(c)
    out, done = [], set()
    for c in cands:
        s = _sends(c) if c["rule"] == "json_from_text" and not c.get("callers") else ()
        g = by.get(s) if s else None
        if not g or len(g) < 2:
            out.append(c)
            continue
        if s in done:
            continue
        done.add(s)
        reqs = [r for r in (g[0].get("info") or {}).get("requests") or [] if isinstance(r, dict)] or [g[0]["via"]]
        first = min(reqs, key=lambda r: (str(r.get("file")), int(r.get("line") or 0)))
        rows = sorted(({"file": x.get("file"), "line": x.get("line"), "function": x.get("function") or "", "rule": x["rule"],
                        "on_bad": (x.get("info") or {}).get("on_bad") or "", "cap": x.get("cap"), "model": x.get("model") or "",
                        "code": ""} for x in g), key=lambda r: (str(r["file"]), r["line"] or 0))
        bad = [x for x in g if (x.get("info") or {}).get("on_bad") != "default"]
        lead = bad[0] if bad else g[0]      # a parse that fails is the worse consequence: it leads
        out.append({**lead, "id": g[0]["id"], "file": first.get("file"), "line": first.get("line"), "end_line": first.get("line"),
                    "symbol": first.get("function") or "", "function": first.get("function") or "", "via": None,
                    "wrapper": {"file": first.get("file"), "line": first.get("line"), "function": first.get("function") or ""},
                    "callers": rows, "far": False, "origins": None, "code": "",
                    "info": {**(lead.get("info") or {}), "requests": reqs, "parses_in_callers": True}})
    return out


def _same_callers(cands: list[dict]) -> list[dict]:
    """A prompt-order finding grouped at two wrappers with the same callers and the same prompt (each caller sends the one
    prompt through both): the fix is where the callers build the prompt, so one finding listing both sends (`requests`)."""
    out, at = [], {}
    for c in cands:
        if c["rule"] != "cache_order" or not c.get("callers"):
            out.append(c)
            continue
        k = (_cause(c), tuple(sorted((str(r.get("file")), int(r.get("line") or 0)) for r in c["callers"])))
        lead = at.get(k)
        row = {"file": c.get("file"), "line": c.get("line"), "function": c.get("function") or ""}
        if lead is None:
            at[k] = c
            c["info"] = {**(c.get("info") or {}), "requests": [row]}
            out.append(c)
        else:
            lead["info"]["requests"].append(row)
    for c in at.values():
        if len(c["info"]["requests"]) == 1:
            c["info"] = {k: v for k, v in c["info"].items() if k != "requests"}
    return out


def unique_ids(items: list[dict]) -> list[dict]:
    """Every finding (or candidate) of the kind has its own id: a second one with an id already taken (two sends read from
    one site, two wrappers grouped from the same first caller) gets the id with its place added, stable across runs."""
    import hashlib
    seen: set = set()
    for c in items:
        i = str(c.get("id") or "")
        if i in seen:
            site = c.get("site") if isinstance(c.get("site"), dict) else c
            tail = hashlib.sha1(f"{site.get('file')}:{site.get('line')}:{c.get('rule')}".encode()).hexdigest()[:8]
            n, new = 0, f"{i}-{tail}"
            while new in seen:
                n += 1
                new = f"{i}-{tail}{n}"
            c["id"] = i = new
        seen.add(i)
    return items


def _merge_requests(cands: list[dict]) -> list[dict]:
    """One finding per issue at a caller line that calls two requests (an interface method with two implementations)
    and is not grouped at a wrapper: it lists each request (`requests`: file, line, function, provider, model, cap) with
    its own consequence (`rule`), and takes the worst rule (limit_fails, limit_default, limit_cut). Grouped findings
    and json_from_text (one per parse already) are left as they are."""
    out, at = [], {}
    for c in cands:
        if c["rule"] == "json_from_text" or c.get("callers"):
            out.append(c)
            continue
        k = ("limit" if c["rule"].startswith("limit_") else c["rule"], c.get("file"), c.get("line"))
        lead = at.get(k)
        row = {**{x: (c.get("via") or c).get(x) for x in ("file", "line", "function")}, "provider": c.get("provider") or "",
               "model": c.get("model") or "", "cap": c.get("cap"), "rule": c["rule"]}
        if lead is None:
            at[k] = c
            c["info"] = {**(c.get("info") or {}), "requests": [row]}
            out.append(c)
            continue
        if not any((r["file"], r["line"]) == (row["file"], row["line"]) for r in lead["info"]["requests"]):
            lead["info"]["requests"].append(row)
        if c["rule"] in DOES and lead["rule"] in DOES and list(DOES).index(c["rule"]) < list(DOES).index(lead["rule"]):
            i = out.index(lead)
            lead = at[k] = out[i] = {**c, "info": {**(c.get("info") or {}), "requests": lead["info"]["requests"]}}
    for c in out:       # a lone request: nothing to list
        if c["rule"] != "json_from_text" and len((c.get("info") or {}).get("requests") or []) == 1:
            c["info"] = {k: v for k, v in c["info"].items() if k != "requests"}
    return out


def _group_sends(cands: list[dict], root=None) -> list[dict]:
    """Callers of one wrapper with the same issue from the same cause are one finding at the wrapper's send line, listing
    its callers (`callers`: file, line, function, rule, cap, model, code), so one fix is one finding. The wrapper's own
    finding at that line (a reader that also reads the wrapper by itself) joins it. A caller whose call writes the cause
    itself (its own reasoning cap) or whose cause differs (another prompt) keeps its own finding, and so does a lone
    caller of a wrapper with no finding of its own. The grouped finding takes the first member's id and the worst rule of
    its members (limit_fails, limit_default, limit_cut)."""
    texts: dict = {}
    own = {id(c) for c in cands if c["rule"] == "reasoning_cap" and c.get("via") and _own_cap(c, root, texts)}

    def key(c):
        v = c.get("via") or {}
        at = (v.get("file"), v.get("line")) if v.get("file") and v.get("line") else (c.get("file"), c.get("line"))
        if c["rule"] == "json_from_text" and v and not _parse_in_wrapper(c):
            return None         # the caller parses: its own finding
        return None if id(c) in own or not at[0] else (*at, _cause(c))
    groups: dict = {}
    for c in cands:
        if key(c) is not None:
            groups.setdefault(key(c), []).append(c)
    out, done, seen = [], set(), set()
    for c in cands:
        k = key(c)
        g = groups.get(k) if k is not None else None
        by = [x for x in g or [] if x.get("via")]
        if not by or (len(g) < 2 and not (c["rule"] == "json_from_text" and c.get("via"))):
            if c["rule"] == "json_from_text":       # one parse reached through several paths or requests: one finding
                if _cause(c) in seen:
                    continue
                seen.add(_cause(c))
                js = (c.get("info") or {}).get("parse") or {}
                near = [x for x in cands if x["rule"] == "json_from_text" and _cause(x) == _cause(c) and x.get("file") == js.get("file")
                        and (x.get("line") or 0) <= (js.get("line") or 0)]
                c = max(near, key=lambda x: x.get("line") or 0) if near else c     # the request nearest above the parse
            out.append(c)
            continue
        if k in done:
            continue
        done.add(k)
        v = by[0]["via"]
        rule = min((x["rule"] for x in g), key=lambda r: list(DOES).index(r) if r in DOES else -1)
        lead = next(x for x in g if x["rule"] == rule)
        caps = sorted({x.get("cap") for x in g if isinstance(x.get("cap"), int)})
        rows = sorted(({"file": x.get("file"), "line": x.get("line"), "function": x.get("function") or "", "rule": x["rule"],
                        "cap": x.get("cap"), "model": x.get("model") or "", "code": str(x.get("code") or "")[:160]} for x in by),
                      key=lambda r: (str(r["file"]), r["line"] or 0))
        out.append({**lead, "id": g[0]["id"], "rule": rule, "file": v["file"], "line": v["line"], "symbol": v.get("function") or "",
                    "function": v.get("function") or "", "via": None, "wrapper": dict(v), "callers": rows,
                    "cap": caps[0] if len(caps) == 1 else lead.get("cap") if not caps else None, "caps": caps,
                    "model": ", ".join(sorted({x.get("model") or "" for x in g} - {""})) or lead.get("model"),
                    "origins": None, "code": ""})
    return out


def _far_cands(sites: list, st: dict, root, texts: dict, aside_ids: set) -> list[dict]:
    """json_from_text where a reply handed back through any number of functions is parsed (a reader's `far_json`, from
    replyflow): one candidate per parse line, at the parse, listing the requests it reads; none when a request it reads
    asks for structured output in its own lines or the call the parse reads does. A parse a reader found near its request
    too is one finding (_group)."""
    if not st.get("json_from_text", True):
        return []
    import hashlib
    by: dict = {}
    for s in sites:
        if s.get("api") == "prompt" or id(s) in aside_ids or not s.get("far_json"):
            continue
        if _asks_structure(s) or _struct_in_code(root, s, texts):
            continue
        for p in s["far_json"]:
            k = (p.get("file"), p.get("line"))
            if set_aside({"file": p.get("file"), "function": p.get("function")}, root) or _text_tool_calls(root, p, texts):
                continue
            if FR.stream_frames(root, p.get("file"), int(p.get("line") or 0), texts, F._lang({"file": p.get("file")})):
                continue        # one event frame of a streamed reply, JSON by the protocol
            src = p.get("src") or {}
            if src and (_struct_in_code(root, {"file": src.get("file"), "line": src.get("line"), "end_line": src.get("line")}, texts)
                        or _hands_tools(root, src.get("file"), src.get("line"), texts)):
                continue
            by.setdefault(k, []).append((s, p))
    out = []
    for (f, line), got in by.items():
        s, p = got[0]
        reqs = [{"file": x.get("file"), "line": x.get("line"), "function": x.get("function") or ""} for x, _ in got]
        js = {k: v for k, v in p.items() if k not in ("src", "on_bad", "function", "symbol")}
        cut = p.get("on_bad") or ""
        out.append({**{k: s.get(k) for k in ("api", "how", "provider", "model", "cap", "cap_key", "structured", "stream", "thinking", "need",
                                             "usage", "parts", "cache", "role", "language", "form", "thinking_off", "cache_control", "model_from")},
                    "id": f"{s['id']}-json_from_text-{hashlib.sha1(f'{f}:{line}'.encode()).hexdigest()[:8]}", "file": f, "line": line,
                    "end_line": line, "symbol": p.get("symbol") or "", "function": p.get("function") or "", "code": "",
                    "via": {"file": s.get("file"), "line": s.get("line"), "function": s.get("function") or ""}, "origins": None,
                    "rule": "json_from_text", "ask": False, "far": True,
                    "info": {"on_bad": cut if cut in ("fails", "default") else "", "parse": js, "requests": reqs}})
    return out


def _read_more(root, s: dict, texts: dict, cover: dict) -> dict:
    """The request with thinking turned off where the request its function builds says so (framed.py)."""
    if not s.get("thinking_off") and FR.thinking_off(root, s, texts):
        s = {**s, "thinking_off": True, "thinking": []}
    return s


def _parse_in_wrapper(c: dict) -> bool:
    """The reply's JSON parse is in the wrapper a caller goes through (its file, nearer the wrapper's send than the
    caller's call), not in the caller."""
    v, js = c.get("via") or {}, (c.get("info") or {}).get("parse") or {}
    if not v or js.get("file") != v.get("file"):
        return False
    return c.get("file") != v.get("file") or abs((js.get("line") or 0) - (v.get("line") or 0)) < abs((js.get("line") or 0) - (c.get("line") or 0))


def _callers_words(c: dict) -> str:
    """'4 callers: 3 fail, 1 goes on with a default' for a grouped finding; '' otherwise."""
    rows = c.get("callers") or []
    if not rows:
        return ""
    by = _count(r["rule"] for r in rows)
    if len(by) > 1 and all(r in DOES for r in by):
        return f"{len(rows)} caller{'s' if len(rows) > 1 else ''}: " + ", ".join(f"{n} {DOES[r][0 if n == 1 else 1]}" for r, n in sorted(by.items(), key=lambda x: list(DOES).index(x[0])))
    return f"{len(rows)} caller{'s' if len(rows) > 1 else ''}"


def caller_lines(f: dict, cap: int = 50) -> list[str]:
    """The callers a grouped finding lists, one line each ('app/a.py:12 summarize: fails'), at most `cap`, then '+N more'."""
    rows = [r for r in ((f.get("llm") or {}).get("callers") or []) if isinstance(r, dict)]
    out = [f"  - {r.get('file')}:{r.get('line')} {r.get('function') or ''}".rstrip()
           + (f": a cut reply {DOES[r['rule']][0]}" if r.get("rule") in DOES and len({x.get('rule') for x in rows}) > 1 else "")
           + (f" (cap {r['cap']})" if r.get("cap") is not None and len({x.get('cap') for x in rows}) > 1 else "")
           + (f" (model {r['model']})" if r.get("model") and len({x.get('model') for x in rows}) > 1 else "") for r in rows[:cap]]
    return out + ([f"  +{len(rows) - cap} more"] if len(rows) > cap else [])


def _counted(counter, st) -> str:
    if counter and counter != "chars":
        return (f"tokens counted with the {counter} tokenizer (exact for OpenAI models, close for Anthropic and Gemini, "
                f"which tokenize differently)")
    return (f"tokens estimated from characters, {st['chars_per_token']:g} per token ({st['wide_chars_per_token']:g} in scripts "
            f"such as CJK); tiktoken was not available")


def _need(schema, msgs, st) -> dict | None:
    """The output the request asks for, estimated from the code: {tokens, from}; None when open-ended or not read. With no
    schema: the larger of a size the prompt states and the JSON example it shows (None if that example is open-ended)."""
    text = "\n".join(P.text_of(m.parts) for m in msgs if m.role in ("system", "developer", "user"))
    sf, cpt = int(st["string_field_tokens"]), float(st["chars_per_token"])
    if schema is not None:
        got = R.schema_tokens(schema, sf, cpt, text=text)
        return {"tokens": got, "from": "schema"} if got is not None else None
    ex, seen = R.example_tokens(text, sf, cpt)
    if seen and ex is None:
        return None         # the prompt shows a reply with a list of no stated length
    said = R.prompt_tokens(text, R.example_keys(text) if ex is not None else None)     # a JSON reply: sizes stated for its fields
    if ex is not None and (said is None or ex >= said):
        return {"tokens": ex, "from": "prompt example"}
    return {"tokens": said, "from": "prompt"} if said is not None else None


# the reply's stop reason compared with the limit's value: `stop_reason != "max_tokens"`, `finish_reason === "length"`,
# `.as_deref() == Some("length")`, or a match/switch arm on it (`Some("max_tokens") =>`, `case "length":`)
STOP_CMP = re.compile(r"""(?:stop|finish|done)_?[Rr]eason\W{0,40}?(?:==|!=|===|!==|\bin\b|\bis\b)\s*(?:Some\()?[(\[{]?\s*["'](?:max_tokens|length|MAX_TOKENS|max_output_tokens)["']|"""
                      r"""["'](?:max_tokens|length|MAX_TOKENS|max_output_tokens)["']\s*(?:==|===|!=|!==)\s*[\w.\[\]"'?]*(?:stop|finish|done)_?[Rr]eason""")
STOP_ARM = re.compile(r"""^\s*(?:case\s+)?(?:Some\()?["'](?:max_tokens|length|MAX_TOKENS)["']\)?\s*(?:=>|:|\|)""")


def _stop_seen(root, s: dict, texts: dict) -> str:
    """"all" when the send's function, or a function of the same file it calls, compares the reply's stop reason with the
    limit's value on every path; "tool" when every such check is tied to a tool call (a cut text reply passes); "" else."""
    from . import timeouts as TO
    f, line = s.get("file"), int(s.get("line") or 0)
    if not f or root is None or not line:
        return ""
    key = ("stop_seen", f, line)
    if key in texts:
        return texts[key]
    ls = TO._lines(root, f)
    lang = F._lang(s)
    fn = TO._func(ls, line - 1, lang) if ls else None
    spans = [(fn[0], fn[1])] if fn else []
    if fn:
        body = "\n".join(ls[fn[0] + 1:fn[1] + 1])
        for name in dict.fromkeys(re.findall(r"(?<![\w$])(?:self\.|this\.)?(\w{4,})\s*(?:::<[^>]*>)?\(", body)):
            hd = re.compile(rf"^\s*(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?(?:fn|def|func|function)\s+{re.escape(name)}\b|"
                            rf"^\s*(?:(?:public|private|protected|static|async)\s+)*{re.escape(name)}\s*\([^;]*\)\s*(?::[^={{;]+)?\{{\s*$")
            for i, x in enumerate(ls):
                if hd.match(x) and not (fn[0] <= i <= fn[1]):
                    spans.append((i, TO.RM._func_end(ls, i, lang if lang in TO.RM.HEADER else "typescript")))
                    break
    hits = []
    for a, b in spans[:12]:
        for k in range(a, min(b, len(ls) - 1) + 1):
            x = ls[k]
            arm = STOP_ARM.match(x) and any(re.search(r"(?:stop|finish|done)_?[Rr]eason", y) and re.search(r"\b(?:match|switch)\b", y)
                                           for y in ls[max(k - 8, 0):k])
            if STOP_CMP.search(x) or arm:
                near = "\n".join(ls[max(k - 3, 0):k + 4])
                hits.append("tool" if re.search(r"(?i)tool", near) else "all")
    out = "all" if "all" in hits else "tool" if hits else ""
    texts[key] = out
    return out


# a leading part that is set once for a conversation or a session (the user's language, a stored system prompt or persona):
# the prefix is the same on every call of that conversation, so the cache works per conversation; not an order problem
SESSION_FIXED = re.compile(r"(?i)(?:^|[\W_])(?:target_?)?(?:language|lang|locale)(?:_?name|_?code)?\b|\.(?:system_?prompt|persona|instructions)\b|"
                           r"^(?:instructions|persona|system_?prompt)\w*$")
PER_CALL = re.compile(r"(?i)\b(?:message|messages|query|question|input|history|context|docs?|chunks?|text|content|prompt)\b(?!_)")


# an image part of a request (an image URL or data block, an image MIME type)
IMAGE_PART = re.compile(r"""(?i)["']?image_url["']?\s*:|["']type["']\s*:\s*["'](?:image|input_image)["']|mime_?type["']?\s*:\s*["']image/|"""
                        r"""data:image/|ImageBlock|ImageContent|inlineData[^\n]*image/|Media\.builder\(\)|types\.Part\.from_bytes\([^\n]*image/""")


def _one_image(root, s: dict, texts: dict, st: dict) -> dict | None:
    """The reply's size when the request carries one image and nothing per call but a short instruction (a page to
    transcribe, a picture to describe): bounded by what one page or picture holds, `one_image_reply_tokens`."""
    parts = [p for p in s.get("parts") or [] if isinstance(p, dict)]
    imgs = [p for p in parts if "image or file part" in str(p.get("text") or "")]
    if root is None or len(imgs) != 1 or any("built in a loop" in str(p.get("text") or "") for p in parts):
        return None
    where = str(imgs[0].get("where") or "")
    f, _, ln = where.rpartition(":")
    ls = FR._lines(root, f, texts) if f else []
    i = int(ln) - 1 if ln.isdigit() else -1
    if not (0 <= i < len(ls)) or not IMAGE_PART.search("\n".join(ls[max(i - 2, 0):i + 12])):
        return None
    return {"tokens": int(st.get("one_image_reply_tokens") or 1500), "from": "one image"}


def _session_fixed(first: dict) -> bool:
    t = str(first.get("text") or "")
    return bool(SESSION_FIXED.search(t)) and not PER_CALL.search(re.sub(r"\.(?:system_?prompt|persona|instructions)\b|"
                                                                        r"\b[A-Z_]{4,}\b", "", t))


def _roomy(s: dict, st: dict) -> bool:
    """The limit leaves `room_factor` times the reply's estimate. A request that thinks spends its thinking from the same
    limit first, at least `reasoning_cap_tokens` of it, so that share is not room for the reply (a smaller limit is the
    reasoning_cap rule's: one finding, not two)."""
    need = s.get("need") or {}
    # ample whatever the estimate, unless the request may think: a model read as thinking, or a Gemini model not read
    # (the current Gemini models think by default, from the same limit)
    may_think = _thinks(s, st) or (not s.get("model") and (s.get("provider") or "") == "google")
    if isinstance(s.get("cap"), int) and s["cap"] >= int(st["ample_cap_tokens"]) + (int(st.get("thinking_reserve_tokens") or 0) if may_think else 0):
        return True
    if not isinstance(s.get("cap"), int) or not need.get("tokens"):
        return False
    share = int(st["reasoning_cap_tokens"])
    room = s["cap"] - (share if s["cap"] > share and _thinks(s, st) else 0)
    factor = float(st["room_factor"])
    if need.get("from") in ("schema", "prompt example") and need["tokens"] <= int(st.get("small_reply_tokens") or 0):
        factor = float(st.get("small_reply_room_factor") or factor)     # a small JSON reply: its estimate is close
    return room >= factor * need["tokens"]


# A comment next to a limit, or next to the constant it is read from, saying the limit was set high on purpose
# ("raised: replies were truncated", "enough headroom").
DELIBERATE = re.compile(r"(?i)\bgenerous|\braised\b|\bbump(ed)?\b|\bincreased?\b|headroom|(large|big|high) enough|enough (room|tokens|space)|"
                        r"avoid(s|ing)? (the )?(truncat|cut)|caus(e|ed|es|ing)[^.\n]{0,60}truncat|room for|\bample\b")
COMMENT = re.compile(r"^\s*(//|#|\*|/\*|--)")
TYPE_WORDS = {"number", "string", "boolean", "Optional", "undefined", "request", "options", "config", "settings", "params"}


def _cap_deliberate(root, s: dict, texts: dict) -> bool:
    """The output limit was set high on purpose, and a comment says so: on the limit's own line or the comment just above
    it, or above the constant or field the limit is read from (one more hop through `= OTHER_NAME`). A limit below
    `reasoning_cap_tokens` is never taken as raised enough."""
    if root is None or not s.get("cap_key") or (isinstance(s.get("cap"), int) and s["cap"] < int(DEFAULTS["reasoning_cap_tokens"])):
        return False
    def lines(f):
        if f not in texts:
            try:
                texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
            except (OSError, ValueError):
                texts[f] = []
        return texts[f]
    def said(ls, i):
        """The line i and the comment block right above it say the limit is set high on purpose."""
        out = [ls[i]]
        j = i - 1
        while j >= 0 and i - j <= 8 and COMMENT.match(ls[j]):
            out.append(ls[j])
            j -= 1
        return bool(DELIBERATE.search("\n".join(out)))
    key = re.escape(str(s["cap_key"]).split(".")[-1])
    v = s.get("via") or {}
    files = list(dict.fromkeys(f for f in (s.get("file"), v.get("file")) if f))
    exprs = []
    for f in files:
        ls = lines(f)
        lo = int((v.get("line") if f == v.get("file") and f != s.get("file") else s.get("line")) or 1)
        for i in range(max(lo - 1, 0), min(lo + 40, len(ls))):
            m = re.search(rf"""["']?\b{key}\b["']?\s*[:=]\s*(.+)""", ls[i])
            if m:
                if said(ls, i):
                    return True
                exprs.append(m.group(1))
                break
    names = {n.split(".")[-1] for e in exprs for n in re.findall(r"[A-Za-z_][\w.]*", e)} - {"this", "self", "None", "null", "undefined"}
    names = {n for n in names if len(n) >= 6} - TYPE_WORDS
    if not names:
        return False
    near = []
    for f in files:
        d = str(Path(f).parent)
        try:
            near += [str((Path(d) / x.name)) if d != "." else x.name for x in sorted((Path(root) / d).iterdir())
                     if x.is_file() and re.search(r"\.(py|[cm]?[jt]sx?|go|rs|java|kt)$", x.name)][:60]
        except OSError:
            pass
    seen = set()
    for _ in range(3):      # the name, then the ones its declaration reads (`maxTokensDefault = DEFAULT_MAX_TOKENS`)
        nxt = set()
        for f in dict.fromkeys(files + near):
            ls = lines(f)
            for i, x in enumerate(ls):
                for n in names - seen:
                    m = re.search(rf"\b{re.escape(n)}\b\s*(?::\s*[\w.<>\[\] |]+)?\s*=(?!=)\s*(.+)", x) \
                        or re.search(rf"""^\s*["']?{re.escape(n)}["']?\s*:\s*(.+)""", x)
                    if m and not re.match(r"\s*(return|if|while|for)\b", x):
                        if said(ls, i):
                            return True
                        nxt |= {y.split(".")[-1] for y in re.findall(r"[A-Za-z_][\w.]*", m.group(1))}
        nxt = {y for y in nxt if len(y) >= 6} - TYPE_WORDS
        seen |= names
        names = nxt - seen
        if not names:
            break
    return False


def _rules(s: dict, st: dict, struct_text: bool = False):
    """The rules a site breaks: (rule, info) pairs. `struct_text`: the request's own lines ask for structured output (a
    backstop to the readers' fields)."""
    c = s.get("cache") or {}
    first = c.get("first") or {}
    provider = s.get("provider") or ""
    after, before = int(c.get("after_tokens") or 0), int(c.get("prefix_tokens") or 0)
    floor = int(st["min_cache_tokens"])
    if provider == "anthropic":
        floor = next((int(n) for p, n in st["anthropic_min_cache_tokens"] if _valid(p) and re.search(p, s.get("model") or "", re.I)), floor)
    if first.get("kind") == P.VAR and after >= floor and after - before >= int(st["min_gain_tokens"]) and not _session_fixed(first):
        yield "cache_order", {"after_tokens": after, "floor": floor}
    elif provider == "anthropic" and not s.get("cache_control") and before >= floor:
        yield "cache_unused", {"after_tokens": before, "floor": floor}
    elif first.get("kind") == P.VAR and int(c.get("tail_tokens") or 0) >= int(st["min_gain_tokens"]) and \
            before + int(c.get("tail_tokens") or 0) >= floor and not _session_fixed(first):
        # a template whose per-call values sit above its fixed instructions: moved after them, the instructions are reused
        yield "cache_order", {"after_tokens": before + int(c["tail_tokens"]), "floor": floor}
    u = s.get("usage") or {}
    probe = isinstance(s.get("cap"), int) and s["cap"] <= int(st.get("probe_cap_tokens") or 0)
    # a cap of a few tokens is a probe (a key or connectivity check, a one-word answer): nothing in it is cut that matters
    if s.get("api") != "prompt" and s.get("cap_key") and not u.get("finish_checked") and not u.get("returns_reply") and not probe:
        cut = u.get("on_cut") or ""
        if s.get("stream") and not u.get("json"):
            cut = ""        # a streamed reply's own parse reads frames; the person sees the text arrive (limit_cut is off too)
        if cut in ("fails", "parse"):
            yield "limit_fails", {"on_cut": cut}
        elif cut == "default":
            yield "limit_default", {"on_cut": cut}
        elif u.get("text_used") and not s.get("stream") and not (isinstance(s.get("cap"), int) and s["cap"] <= int(st["short_cap_tokens"])) \
                and not (set(s.get("structured") or []) & SCHEMA_BOUND and not _thinks(s, st)):
            # a schema-bound reply that is cut fails its parse, unless a reasoning model spends the cap before it answers
            yield "limit_cut", {"on_cut": ""}
    # a cap chosen per call (`isAudio ? 4000 : 300`): the smaller one is the one reasoning can use up
    low = s.get("cap_low") if isinstance(s.get("cap_low"), int) else s.get("cap")
    if s.get("api") != "prompt" and isinstance(low, int) and low <= int(st["reasoning_cap_tokens"]) and _thinks(s, st) and not probe:
        yield "reasoning_cap", {"by_default": not s.get("thinking"), **({"cap_low": low} if low != s.get("cap") else {})}
    js = u.get("json") or {}
    if st.get("json_from_text", True) and s.get("api") != "prompt" and js and not struct_text and not _asks_structure(s) \
            and (s.get("how") != "http" or js.get("reply_path") or js.get("text_taken")):
        cut = u.get("on_cut") or ""
        yield "json_from_text", {"on_bad": cut if cut in ("fails", "default") else "", "parse": js}


# What a request's fields say about the reply's shape: these ask for structured output. Tools offered alone do not (the
# model may still answer in text); a forced tool call does (tool_choice).
TOOLS_ONLY = {"tools", "functions", "function_declarations"}


# request fields that bind the reply to a schema or JSON mode (not `text` alone, which may set only verbosity, nor tools)
SCHEMA_BOUND = {"response_format", "text_format", "parse", "output", "schema", "response_schema", "responseSchema",
                "json_schema", "json_mode", "generationConfig.responseSchema", "format", "output_config"}


def _asks_structure(s: dict) -> bool:
    return bool(set(s.get("structured") or []) - TOOLS_ONLY) or (s.get("usage") or {}).get("on_cut") == "parse" or s.get("how") == "langchain" \
        and bool(s.get("structured"))


def _model_built_in(root, s: dict, texts: dict) -> bool:
    """The send's file builds its chat model in code (`OpenAiChatModel.builder()`): the framework's properties do not set it."""
    f = s.get("file")
    if f and f not in texts:
        try:
            texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
        except (OSError, ValueError):
            texts[f] = []
    return bool(f) and bool(re.search(r"\b\w*Chat(?:Language)?Model\.builder\(\)|\bnew\s+\w+ChatModel\(", "\n".join(texts.get(f) or [])))


def _struct_in_code(root, s: dict, texts: dict) -> bool:
    """The lines that build the request (the call and the 25 lines before it; the wrapper's too) ask for structured output."""
    from .jsontext import asks_structure
    from . import clients as CLI
    if root is not None and F._lang(s) in ("java", "kotlin") and CLI.json_mode_prop(root) and not _model_built_in(root, s, texts):
        return True     # the injected chat model is configured for JSON output (application.properties / .yml)
    spots = [(s.get("file"), s.get("line"), s.get("end_line"))]
    if s.get("via"):
        spots.append((s["via"].get("file"), s["via"].get("line"), int(s["via"].get("line") or 0) + 12))
    for f, lo, hi in spots:
        if not f or root is None or not lo:
            continue
        if f not in texts:
            try:
                texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
            except (OSError, ValueError):
                texts[f] = []
        lo = int(lo)
        hi = min(int(hi or lo), lo + 80)
        if any(asks_structure(texts[f], i) for i in range(max(lo - 26, 0), min(hi + 2, len(texts[f])))):
            return True
        # a config built by a function of the same file the call hands in (`config=self._config(...)`): its first lines
        for name in set(re.findall(r"=\s*(?:self\.|this\.)?([A-Za-z_]\w*)\s*\(", "\n".join(texts[f][lo - 1:hi + 1]))):
            at = next((i for i, x in enumerate(texts[f]) if re.match(rf"\s*(?:async\s+)?(?:def|function|fn|func)\s+{name}\b|\s*(?:private\s+|public\s+)?{name}\s*\(.*\)\s*[:{{]", x)), None)
            if at is not None and any(asks_structure(texts[f], i) for i in range(at, min(at + 40, len(texts[f])))):
                return True
    return False


def _text_tool_calls(root, s: dict, texts: dict) -> bool:
    """The parse reads tool calls a model wrote as text (`extractTextToolCalls(content)`): a fallback for models without
    native tool calls, not a reply that could ask for structured output. `s`: a site (its near parse) or a far parse."""
    js = s if "usage" not in s else (s.get("usage") or {}).get("json") or {}
    if root is None or not js.get("file") or not js.get("line"):
        return False
    f = js["file"]
    if f not in texts:
        try:
            texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
        except (OSError, ValueError):
            texts[f] = []
    ls = texts[f]
    return any(re.search(r"(?i)\w*tool_?calls?\w*\s*\(", x) for x in ls[max(int(js["line"]) - 2, 0):int(js["line"]) + 1])


def _hands_tools(root, f, line, texts: dict) -> bool:
    """A call of the repository's own wrapper hands it a tool (`callModel({..., tools: [REPORT_TOOL]})`) and parses what
    comes back: the wrapper returns the tool call's arguments, structured output, not free text."""
    if root is None or not f or not line:
        return False
    if f not in texts:
        try:
            texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
        except (OSError, ValueError):
            texts[f] = []
    for x in texts[f][max(int(line) - 1, 0):int(line) + 15]:
        if re.match(r"""\s*["']?(?:tools|tool|functions|toolChoice|tool_choice)["']?\s*[:=]\s*(?:\[\s*)?[A-Za-z_{"']""", x):
            return True
        if re.match(r"\s*\}?\s*\)\s*[;,]?\s*$", x):
            return False        # the call ends
    return False


def _model_context(ctx):
    """The repository's evidence for findings that depend on the model (depends.py); None when it cannot be read."""
    try:
        from ...discover import list_files
        return D.evidence(Path(ctx.root), list_files(Path(ctx.root)))
    except Exception:       # noqa: BLE001 -- evidence is never worth a failed scan
        return None


def _resolver(ctx):
    """expected.Resolver over the learnings store: the user's answers, and the scan's open questions."""
    try:
        from ... import expected
        from ...heat import config_of
        if ctx.root is None:
            return None
        return expected.Resolver(Path(ctx.root), Path(ctx.out_dir) if getattr(ctx, "out_dir", None) else None, config_of(ctx.root))
    except Exception:       # noqa: BLE001
        return None


def _abouts(s: dict) -> tuple[list[str], str]:
    """(the about chain an answer is looked up by, most specific first; the about a question is asked about): the
    function that sends the request (the wrapper, when a caller's request goes through one), never each caller."""
    from ... import learnings as L
    v = s.get("via") or {}
    sender = (v.get("file"), v.get("function")) if v.get("file") else (s.get("file"), s.get("function"))
    chain = []
    for f, fn in ((s.get("file"), s.get("function")), sender):
        if f and fn and L.NAME.match(str(fn).split(".")[-1]):
            chain.append(f"symbol:{f}#{str(fn).split('.')[-1]}")
    ask = chain[-1] if chain else ""
    chain += [f"file:{f}" for f in dict.fromkeys([s.get("file"), sender[0]]) if f]
    out = []
    for a in chain + [""]:
        try:
            ok = L.parse_about([a]) if a else [""]
        except L.Refused:
            continue
        out += [x for x in ok if x not in out]
    return out, (ask if ask in out else (f"file:{sender[0]}" if f"file:{sender[0]}" in out else ""))


def _answered(s: dict, res) -> dict:
    """The site with the model from the user's answer (source `note`), when there is one."""
    if res is None:
        return s
    chain, _ = _abouts(s)
    got = res.resolve("model", chain, ask=False)
    m = got.get("typical") if got.get("source") == "note" else None
    if not isinstance(m, str) or not m:
        return s
    out = {**s, "model": m, "model_from": "answer"}
    if "claude" in m.lower() or "anthropic" in m.lower():
        out["provider"] = "anthropic"
    return out


def _command(res, q: str) -> str:
    from ... import expected
    got = (res.questions.get(q) if res is not None else None) or {}
    return expected.answer_command(got) if got else ""


def _ask(res, s: dict) -> str:
    """The open question "which model does <sender> send to?" (one per sending function); '' without a resolver."""
    if res is None:
        return ""
    chain, about = _abouts(s)
    got = res.resolve("model", [about] if about else [""])
    q = res.questions.get(got.get("question") or "")
    if q is not None:
        v = s.get("via") or {}
        q["at"] = f"{v.get('file') or s.get('file')}:{v.get('line') or s.get('line')}"
        q["why_code"] = "the code does not name the model (configuration or a gateway picks it)"
    return got.get("question") or ""


def _thinks(s: dict, st: dict) -> bool:
    """The request reasons before it answers: a reasoning option set and not off, or, with none turned off, a reasoning model
    (Anthropic's only when the model thinks by default)."""
    if s.get("thinking"):
        return True
    model = s.get("model") or ""
    if s.get("thinking_off") or not model:
        return False
    if any(re.search(p, model, re.I) for p in st.get("thinks_by_default") or [] if _valid(p)):
        return True
    return bool(REASONING.search(model)) and (s.get("provider") or "") != "anthropic"


def _valid(p: str) -> bool:
    try:
        re.compile(p)
        return True
    except re.error:
        return False


def _count(xs) -> dict:
    out: dict = {}
    for x in xs:
        out[x] = out.get(x, 0) + 1
    return out
