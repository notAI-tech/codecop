"""Ranked remedies for a reply cut at its output limit (limit_cut / limit_fails / limit_default) and for reasoning that uses
up the limit (reasoning_cap), picked from what the site tells: what a cut reply does, the reply's kind (free text, JSON in
text, a schema or a tool call), the size the prompt asks for (room.py), the cap, the model's max output when the settings
know it, thinking, the provider and the language.

Each option is {id, title, why, tradeoffs, fits_when, words, before, after, recommended}. `before`/`after` is a short
snippet in the site's language and SDK, empty where no idiom is known (the option is then plain words, never guessed code).
An option that cannot work at the site is left out (continuing a cut tool call; a separate thinking budget where the API
has none). The finding's `fix` is the recommended option, with the whole list in `fix.options`.

Continuation is a user turn after the partial reply, never a prefilled last assistant turn: Claude 4.6 and later models
reject a request that ends with an assistant message (400 "does not support assistant message prefill"), and Anthropic's
own "ensuring complete responses" pattern appends the partial reply as an assistant turn and asks to continue in a user
turn. The same shape works on OpenAI's and Gemini's chat APIs.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import fixes as F

SETTINGS = {
    "continue_rounds": 3,
    # A free-text reply capped at most this, with no size in the prompt, is taken as short by design (a title, a commit
    # message): a larger cap is the first remedy there, continuing it the second.
    "long_text_cap_tokens": 1024,
    "continue_prompt": "Continue exactly where you stopped. Do not repeat anything.",
    # The largest output a model writes in one reply, first match wins (provider docs, checked 2026-12-09: Claude models
    # overview; OpenAI model pages). A model not listed: its max output is not known, and no number is said.
    "model_max_output": [[r"claude-(fable|mythos)-\d", 128000], [r"claude-(opus|sonnet|haiku)-([5-9]|\d\d)\b", 128000],
                         [r"claude-(opus|sonnet)-4-[6-9]\b", 128000], [r"claude-(opus|sonnet|haiku)-4-5\b", 64000],
                         [r"claude-sonnet-4\b", 64000], [r"claude-opus-4(-1)?\b", 32000],
                         [r"(^|/)gpt-4\.1(?!\d)", 32768], [r"(^|/)gpt-4o(-mini)?(?![\w.])", 16384]],
    # Models whose thinking takes a token budget of its own inside the limit (Anthropic's manual extended thinking,
    # accepted up to the 4.5 generation; deprecated on 4.6, refused from 4.7), and Gemini 2.5's thinking_budget.
    "thinking_budget_models": [r"claude-(opus|sonnet|haiku)-4-5\b|claude-(opus|sonnet)-4(-[01])?(-\d{8})?(?![-\w.])", r"gemini-2\.5"],
    # Models that take a JSON schema reply format, by API (provider docs, checked 2026-12-09: Anthropic's structured outputs
    # page lists Fable, Mythos (5, 5.1, 5.2, Preview), Opus 5.5 / 5 / 4.8 / 4.7 / 4.6 / 4.5, Sonnet 5.5 / 5 / 4.6, Haiku 5.5 / 4.5;
    # OpenAI's guide: gpt-4o-mini, gpt-4o-2024-08-06 and later, and the model pages of o1, o1-preview, o3, o3-mini, o4-mini,
    # gpt-4.1, gpt-5; Gemini's structured output page: 2.0 Flash (and Lite), 2.5 Flash-Lite, 3.x, 4.x). A model not
    # matched: not known, never said to lack it.
    "structured_output_models": [r"claude-(fable|mythos)\b|claude-(opus|sonnet|haiku)-([5-9]|\d\d)\b|claude-opus-4-[5-9]\b|"
                                 r"claude-sonnet-4-[6-9]\b|claude-haiku-4-5\b",
                                 r"(^|/)(gpt-(4o(?!-2024-05-13)|4\.1|[5-9]|\d\d)|o1(?!-mini)|o[3-9])",
                                 r"(^|/)gemini-(2\.0-flash|2\.5-flash-lite|[3-9]|\d\d)"],
    # Models known to lack it (JSON mode only, or nothing: OpenAI's guide names gpt-4-turbo and earlier; the gpt-4o
    # 2024-05-13 snapshot is before its cutoff; o1-mini's page lists no structured outputs; retired Claude models).
    "no_structured_output_models": [r"(^|/)gpt-(3\.5|4)(-turbo|-\d{4}|$)(?!o)|(^|/)gpt-4o-2024-05-13|(^|/)o1-mini",
                                    r"claude-(3|instant|2)|claude-(opus|sonnet)-4(-[01])?(-\d{8})?(?![-\w.])"],
    # Anthropic models that reject a forced tool_choice (any / tool) with a 400 whatever the thinking setting, as listed one
    # by one on Anthropic's define-tools and errors pages (checked 2026-12-09): a later model is not assumed.
    "no_forced_tool_models": [r"claude-(fable|mythos)-5-[12]\b", r"claude-(opus|sonnet)-5-5\b"],
    # Anthropic models that take manual extended thinking (thinking type enabled), with which a forced tool_choice is an
    # error (Anthropic's extended thinking page: Mythos Preview, Haiku 4.5, Opus 4.5, deprecated on Opus / Sonnet 4.6, not on
    # 4.7 and later; adaptive thinking takes a forced tool, which then skips thinking).
    "manual_thinking_models": [r"claude-mythos-preview|claude-(opus|sonnet|haiku)-4-5\b|claude-(opus|sonnet)-4-6\b|"
                               r"claude-(opus|sonnet)-4(-[01])?(-\d{8})?(?![-\w.])"],
    # A reply shown straight to a person: the functions that call the site's function, followed this many calls away
    # (by name), and a name called from more places than this links nothing.
    "shown_hops": 2,
    "shown_caller_limit": 8,
    "repair_prompt": "Your last reply was not valid JSON for the schema. Reply with only the JSON, no prose and no code fence.",
}
EFFORT_WORDS = {"openai_chat": "reasoning_effort", "openai_responses": "reasoning.effort",
                "anthropic": "output_config.effort (budget_tokens on models before the 4.6 generation)",
                "gemini": "thinking_level (thinking_budget on Gemini 2.5)", "gemini_model": "the thinking budget"}
TOOL_KEYS = {"tools", "tool_choice", "toolChoice", "functions"}
EFFORT_LINE = {("python", "openai_chat"): 'reasoning_effort="low",', ("typescript", "openai_chat"): 'reasoning_effort: "low",',
               ("python", "openai_responses"): 'reasoning={"effort": "low"},', ("typescript", "openai_responses"): 'reasoning: { effort: "low" },',
               ("python", "anthropic"): 'output_config={"effort": "low"},', ("typescript", "anthropic"): 'output_config: { effort: "low" },'}


def _match(table, model: str):
    for p, n in table or []:
        try:
            if re.search(p, model or "", re.I):
                return n
        except re.error:
            continue
    return None


def max_output(c: dict, st: dict) -> int | None:
    """The model's max output tokens when the settings know it (one model at the site), else None."""
    models = [m.strip() for m in str(c.get("model") or "").split(",") if m.strip()]
    got = {_match(st.get("model_max_output"), m) for m in models}
    return next(iter(got)) if len(got) == 1 and None not in got else None


def _round(x: float) -> int:
    step = 100 if x < 5000 else 500 if x < 20000 else 1000
    return int(-(-x // step) * step)


def _span(c: dict, root) -> str:
    f = c.get("file")
    if root is None or not f:
        return ""
    try:
        lines = (Path(root) / f).read_text(errors="replace").splitlines()
    except (OSError, ValueError):
        return ""
    lo = int(c.get("line") or 1)
    return "\n".join(lines[max(lo - 3, 0):min(int(c.get("end_line") or lo), lo + 80)])


# --- A reply shown straight to a person: the text reaches an HTTP response or a UI as is. Read from the source around
# the site (its function, and the functions that call it, by name, up to `shown_hops` away), language by language, by
# framework idiom: a route decorator or handler signature plus a response written after the call, or a UI write.
HEADER = {"python": re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\("),
          "typescript": re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)\s*[<(]|"
                                   r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)?|\w+)\s*(?:=>|$)|"
                                   r"^\s*(?:(?:public|private|protected|static|async|override)\s+)*"
                                   r"(?!(?:if|for|while|switch|catch|return|await|function)\b)(\w+)\s*\([^;]*\)\s*(?::\s*[^;{]+)?\{\s*$"),
          "go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)\s*[\[(]"),
          "rust": re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)")}
ROUTE_ABOVE = {"python": re.compile(r"^\s*@\w+(?:\.\w+)*\.(?:get|post|put|patch|delete|route|websocket|api_route)\s*\("),
               "rust": re.compile(r"^\s*#\[(?:get|post|put|patch|delete|route)\s*\(")}
HANDLER_SIG = {"typescript": re.compile(r"\bfunction\s+(?:GET|POST|PUT|PATCH)\b|\(\s*(?:req|request)\b[^)]*,\s*(?:res|reply|response)\b"
                                        r"|\b(?:req|request)\s*:\s*\w*Request\w*|\b(?:res|reply)\s*:\s*\w*(?:Response|Reply)\w*"),
               "go": re.compile(r"http\.ResponseWriter|\*gin\.Context|echo\.Context|\*fiber\.Ctx"),
               "rust": re.compile(r"\bJson\(\w+\)\s*:\s*Json<|\bState\(\w+\)\s*:|web::Json<|->\s*[^{]*\b(?:impl\s+IntoResponse|Json<|HttpResponse|Sse<)")}
RESPONSE = {"python": re.compile(r"\breturn\b\s*\S|StreamingResponse\(|EventSourceResponse\(|JSONResponse\(|jsonify\(|JsonResponse\(|HttpResponse\("),
            "typescript": re.compile(r"\bres(?:ponse)?\.(?:status\(\d+\)\.)?(?:json|send|write|end)\(|NextResponse\.json\(|new Response\(|"
                                     r"\bc\.(?:json|text)\(|\breply\.send\(|to\w*StreamResponse\(|\breturn\b\s*\S"),
            "go": re.compile(r"json\.NewEncoder\(w\)|\bw\.Write\(|\bc\.(?:JSON|String|Stream)\(|fmt\.Fprint\w*\(w,"),
            "rust": re.compile(r"\bOk\(|\bJson\(|HttpResponse::|\breturn\b")}
UI_WRITE = {"python": re.compile(r"\bst\.(?:write|markdown|chat_message|write_stream|text|code)\(|\bcl\.Message\(|\bgr\.\w+\(.*\bvalue\s*=")}
RETURNS = {"python": re.compile(r"\breturn\b\s*\S"), "typescript": re.compile(r"\breturn\b\s*\S"), "go": re.compile(r"\breturn\b\s*\S")}
# The text parsed after the call: what reaches the person is the parsed data, not the reply as is
PARSED = re.compile(r"\bjson\.loads?\(|JSON\.parse\(|json\.Unmarshal\(|serde_json::from_(?:str|slice|value)|\.model_validate_json\(|"
                    r"\byaml\.(?:safe_)?load\(")
EXTS = {"python": (".py",), "typescript": (".ts", ".tsx", ".js", ".mjs", ".jsx"), "go": (".go",), "rust": (".rs",)}
_TEXTS: dict = {}


def _lines(root, f: str) -> list[str]:
    k = (str(root), f)
    if k not in _TEXTS:
        try:
            _TEXTS[k] = (Path(root) / f).read_text(errors="replace").splitlines()
        except (OSError, ValueError):
            _TEXTS[k] = []
    return _TEXTS[k]


def _func_at(lines: list[str], at: int, lang: str, name: str = "") -> tuple[int, int, str] | None:
    """(header index, last index, name) of the function around line index `at`; the named one when `name` is given."""
    hd = HEADER.get(lang)
    if hd is None:
        return None
    for i in range(min(at, len(lines) - 1), max(at - 600, -1), -1):
        m = hd.match(lines[i])
        if not m:
            continue
        got = next((g for g in m.groups()[1 if lang == "python" else 0:] if g), "")
        if name and got != name:
            continue
        end = _func_end(lines, i, lang)
        if end >= at:
            return i, end, got
        if name:
            return None
    return None


def _func_end(lines: list[str], i: int, lang: str) -> int:
    if lang == "python":
        ind = len(lines[i]) - len(lines[i].lstrip())
        j, depth = i, 0      # the line that closes the signature (a long one ends with `) -> None:` at column 0)
        for k in range(i, min(i + 250, len(lines))):
            depth += lines[k].count("(") + lines[k].count("[") - lines[k].count(")") - lines[k].count("]")
            if depth <= 0 and re.search(r":\s*(#.*)?$", lines[k]):
                j = k
                break
        quote = ""      # inside a triple-quoted string (a prompt written at column 0): not the body's end
        for k in range(j + 1, len(lines)):
            x = lines[k]
            if not quote and x.strip() and not x.lstrip().startswith("#") and len(x) - len(x.lstrip()) <= ind:
                return k - 1
            for q in re.findall(r'"""|\'\'\'', x):
                quote = "" if quote == q else (quote or q)
        return len(lines) - 1
    depth, opened = 0, False
    for k in range(i, min(i + 3000, len(lines))):
        x = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`|//.*', "", lines[k])
        depth += x.count("{") - x.count("}")
        opened = opened or "{" in x
        if opened and depth <= 0:
            return k
        if not opened and x.rstrip().endswith(";"):
            return k
    return len(lines) - 1


def _handler(lines: list[str], fn: tuple[int, int, str], call: int, lang: str) -> str:
    """How the function hands what it got at index `call` to a person ('' when it does not): an HTTP response or a UI write."""
    i, end, _ = fn
    sig_end = next((k for k in range(i, min(i + 15, end + 1)) if "{" in lines[k] or lines[k].rstrip().endswith(":")), i)
    sig = "\n".join(lines[i:sig_end + 1])
    above = [x for x in lines[max(i - 30, 0):i]]
    after = "\n".join(lines[call:end + 1])
    ui = UI_WRITE.get(lang)
    if ui and ui.search(after):
        return "ui"
    route = ROUTE_ABOVE.get(lang)
    is_handler = bool(route and any(route.match(x) for x in above[-12:])) or bool(HANDLER_SIG.get(lang) and HANDLER_SIG[lang].search(sig))
    if is_handler and RESPONSE.get(lang) and RESPONSE[lang].search(after):
        return "http"
    return ""


def _returns(lines: list[str], fn: tuple[int, int, str], call: int, lang: str) -> bool:
    """The function hands a value back after the call: a return, or in Rust a signature with a result (a tail expression)."""
    if lang == "rust":
        return any("->" in lines[k] for k in range(fn[0], min(fn[0] + 15, fn[1] + 1)) if "{" not in lines[k] or "->" in lines[k].split("{")[0])
    return bool(RETURNS[lang].search("\n".join(lines[call:fn[1] + 1])))


def _callers(root, files: list[str], name: str, lang: str, limit: int) -> list[tuple[str, int]]:
    """(file, line index) of each call of `name` in the repository's files of this language; [] past `limit` (a name that
    common links nothing for sure)."""
    # a Rust turbofish (`name::<T>(`), and a TypeScript generic call (`name<{ a: string }>(`)
    gen = r"(?:::<[^>]*>)?" if lang not in ("typescript", "javascript") else r"(?:<[^()=;]*>)?"
    pat = re.compile(rf"(?<![\w$])(?:\.|::)?{re.escape(name)}\s*{gen}\(")
    defn = HEADER[lang]
    hits = []
    for f in files:
        for k, x in enumerate(_lines(root, f)):
            if pat.search(x) and not defn.match(x):
                hits.append((f, k))
                if len(hits) > limit:
                    return []
    return hits


_CRATES: dict = {}


def _crate(root, f: str) -> tuple[str, str, str]:
    """(crate folder, package name, Cargo.toml text) of a Rust file: the nearest folder above it with a Cargo.toml."""
    parts = f.split("/")[:-1]
    for n in range(len(parts), -1, -1):
        d = "/".join(parts[:n])
        k = (str(root), d)
        if k not in _CRATES:
            try:
                t = (Path(root) / d / "Cargo.toml").read_text(errors="replace")
            except (OSError, ValueError):
                t = None
            m = re.search(r"(?ms)^\[package\][^\[]*?^\s*name\s*=\s*\"([^\"]+)\"", t) if t else None
            _CRATES[k] = (d, m.group(1) if m else "", t) if t is not None else None
        if _CRATES[k] is not None:
            return _CRATES[k]
    return "", "", ""


def rust_visible(root, def_file: str, def_line: int, caller: str) -> bool:
    """A Rust function defined at `def_file` (header index `def_line`) can be called from `caller`, by its visibility: a
    private fn from its own file (and its child modules), `pub(super)` from its parent module's folder, `pub(crate)` from
    its crate, `pub` from its crate or a crate that depends on it. A same-named method elsewhere is a neighbour, not a
    caller. Unknown: visible."""
    ls = _lines(root, def_file)
    head = ls[def_line] if 0 <= def_line < len(ls) else ""
    m = re.match(r"\s*pub(?:\(([^)]*)\))?\s", head)
    here = def_file.rsplit("/", 1)[0] if "/" in def_file else ""
    stem = def_file.rsplit("/", 1)[-1][:-3]
    own_dir = here if stem in ("mod", "lib", "main") else (here + "/" + stem if here else stem)
    if not m:
        return caller == def_file or caller.startswith(own_dir + "/")
    scope = (m.group(1) or "").strip()
    if scope == "self":
        return caller == def_file or caller.startswith(own_dir + "/")
    if scope == "super":
        parent = here.rsplit("/", 1)[0] if stem in ("mod", "lib", "main") and "/" in here else here
        return caller == def_file or caller.startswith(parent + "/") or not parent
    d1, name, _ = _crate(root, def_file)
    d2, _, text2 = _crate(root, caller)
    if d1 == d2:
        return True
    if scope:       # pub(crate), pub(in path): this crate only
        return False
    if not name or not text2:
        return True
    return bool(re.search(r"(?m)^\s*" + re.escape(name) + r"\s*[=.]", text2)) or name.replace("-", "_") in "\n".join(_lines(root, caller))


# a task spawned and not awaited (Rust): the function that spawns it returns before the call ends
DETACHED = {"rust": re.compile(r"^\s*(?:tokio::(?:task::)?|std::thread::|thread::|task::|actix_rt::)?spawn(?:_local|_blocking)?\s*\("),
            # a Python task started and not kept (`asyncio.create_task(job())` as a statement): the handler returns at once
            "python": re.compile(r"^\s*(?:asyncio\.|[\w.]*loop\.)?(?:create_task|ensure_future)\s*\(")}


def detached(lines: list[str], k: int, lang: str, fn: tuple | None) -> bool:
    """The call at index k sits inside a spawned task whose handle is dropped (`tokio::spawn(async move { ... })` as a
    statement): its caller does not wait on it."""
    rx = DETACHED.get(lang)
    if rx is None or fn is None:
        return False
    for j in range(k, fn[0], -1):
        if not rx.match(lines[j]):
            continue
        if j == k:
            return True
        depth = 0
        for x in lines[j:k]:
            x = re.sub(r'"(?:\\.|[^"\\])*"|//.*', "", x)
            depth += x.count("{") + x.count("(") - x.count("}") - x.count(")")
        if depth > 0:
            return True
    return False


def shown_to_person(c: dict, st: dict, root) -> dict:
    """{'how': 'http'|'ui', 'file', 'line', 'function'} when the reply's text reaches an HTTP response or a UI from the site's
    function or a function that calls it (by name, up to `shown_hops` away); {} when not seen or not readable."""
    lang = F._lang(c)
    if root is None or lang not in HEADER:
        return {}
    spots = [(c.get("file"), int(c.get("line") or 0), str(c.get("function") or ""))]
    spots += [(r.get("file"), int(r.get("line") or 0), str(r.get("function") or "")) for r in c.get("callers") or [] if isinstance(r, dict)]
    files = None
    for f, line, fname in spots:
        if not f or not line:
            continue
        lines = _lines(root, f)
        name = re.split(r"::|\.", fname)[-1] if fname else ""
        fn = _func_at(lines, line - 1, lang, name) or _func_at(lines, line - 1, lang)
        todo, seen = [(f, fn, line - 1, 0)], set()
        while todo:
            f1, fn1, call, hop = todo.pop(0)
            if not fn1 or (f1, fn1[0]) in seen:
                continue
            seen.add((f1, fn1[0]))
            ls = _lines(root, f1)
            if PARSED.search("\n".join(ls[call:fn1[1] + 1])):
                continue        # the reply is parsed on its way: a person sees data, not the text
            how = _handler(ls, fn1, call, lang)
            if how:
                return {"how": how, "file": f1, "line": fn1[0] + 1, "function": fn1[2]}
            if hop >= int(st.get("shown_hops") or 0) or not _returns(ls, fn1, call, lang) or len(fn1[2]) < 3:
                continue
            if files is None:
                try:
                    from ...discover import list_files
                    files = [x for x in list_files(Path(root)) if x.endswith(EXTS[lang])]
                except Exception:       # noqa: BLE001 -- the repository's list is never worth a failed scan
                    files = []
            for f2, k in _callers(root, files, fn1[2], lang, int(st.get("shown_caller_limit") or 8)):
                ls2 = _lines(root, f2)
                todo.append((f2, _func_at(ls2, k, lang), k, hop + 1))
    return {}


def struct_branch(c: dict, root) -> str:
    """The structured-output text the request sets on one branch only (an if or a ternary around it), when the reader
    records none for the request: the reply is JSON on that path and free text on the other. '' when not seen."""
    if root is None or c.get("structured") or not c.get("file"):
        return ""
    from .jsontext import STRUCT_TEXT
    spots = [(c.get("file"), int(c.get("line") or 0), int(c.get("end_line") or c.get("line") or 0))]
    w = c.get("wrapper") or c.get("via") or {}
    if w.get("file") and w.get("line"):
        spots.append((w["file"], int(w["line"]), int(w["line"]) + 12))
    for f, lo, hi in spots:
        lines = _lines(root, f)
        if not lo:
            continue
        hi = min(hi, lo + 80)
        for k in range(max(lo - 26, 0), min(hi + 1, len(lines))):
            x = lines[k]
            m = STRUCT_TEXT.search(x)
            if not m or re.search(r"(?i)tool_?choice|function_?calling", m.group(0)) or x.lstrip().startswith(("#", "//")):
                continue
            near = "\n".join(lines[max(k - 2, 0):k + 1])
            if re.search(r"\bif\b|\?\s*[^.?\s]|&&|\bmatch\b|\bswitch\b|\belse\b", near):
                return m.group(0).strip()
    return ""


GO_SDK = [("openai-go", r"\.Chat\.Completions\.New\("), ("go-openai", r"\.CreateChatCompletion\("),
          ("anthropic-sdk-go", r"\.Messages\.New\("), ("genai", r"\.Models\.GenerateContent\(")]


def sdk_variant(c: dict, root) -> str:
    """Which SDK a Go or Rust site calls, read from its code (the call's text, else the lines around it): '' when not one
    whose idiom is known."""
    lang, text = F._lang(c), str(c.get("code") or "")
    if lang == "go":
        for name, pat in GO_SDK:
            if re.search(pat, text) or (not text and re.search(pat, _span(c, root))):
                return name
    if lang == "rust":
        if c.get("form") in ("builder", "builder_var") and re.search(r"CreateChatCompletionRequestArgs", text + "\n" + _span(c, root)):
            return "async-openai"
        if c.get("how") == "http" and c.get("form") == "json":
            return "json"
    return ""


# (variant, api) -> (the call and the text of one reply, the cut test, the two turns appended), for Go
GO_CONT = {
    ("openai-go", "openai_chat"): ("client openai.Client, params openai.ChatCompletionNewParams",
                                   "r, err := client.Chat.Completions.New(ctx, params)", "part := r.Choices[0].Message.Content",
                                   'r.Choices[0].FinishReason != "length"',
                                   "params.Messages = append(params.Messages, openai.AssistantMessage(part), openai.UserMessage(ask))"),
    ("go-openai", "openai_chat"): ("client *openai.Client, req openai.ChatCompletionRequest",
                                   "r, err := client.CreateChatCompletion(ctx, req)", "part := r.Choices[0].Message.Content",
                                   "r.Choices[0].FinishReason != openai.FinishReasonLength",
                                   "req.Messages = append(req.Messages,\n\t\t\topenai.ChatCompletionMessage{Role: openai.ChatMessageRoleAssistant, Content: part},\n"
                                   "\t\t\topenai.ChatCompletionMessage{Role: openai.ChatMessageRoleUser, Content: ask})"),
    ("anthropic-sdk-go", "anthropic"): ("client anthropic.Client, params anthropic.MessageNewParams",
                                        "r, err := client.Messages.New(ctx, params)",
                                        'part := ""\n\t\tfor _, b := range r.Content {\n\t\t\tif b.Type == "text" {\n\t\t\t\tpart += b.Text\n\t\t\t}\n\t\t}',
                                        'r.StopReason != "max_tokens"',
                                        "params.Messages = append(params.Messages,\n\t\t\tanthropic.NewAssistantMessage(anthropic.NewTextBlock(part)),\n"
                                        "\t\t\tanthropic.NewUserMessage(anthropic.NewTextBlock(ask)))"),
    ("genai", "gemini"): ("client *genai.Client, model string, contents []*genai.Content, config *genai.GenerateContentConfig",
                          "r, err := client.Models.GenerateContent(ctx, model, contents, config)", "part := r.Text()",
                          "len(r.Candidates) == 0 || r.Candidates[0].FinishReason != genai.FinishReasonMaxTokens",
                          "contents = append(contents, genai.NewContentFromText(part, genai.RoleModel), genai.NewContentFromText(ask, genai.RoleUser))"),
}
# api -> (the text of one reply, the cut test, the two turns), for a serde_json::Value body sent with reqwest
RUST_JSON_CONT = {
    "openai_chat": ('reply["choices"][0]["message"]["content"].as_str().unwrap_or_default().to_string()',
                    'reply["choices"][0]["finish_reason"] != "length"',
                    'json!({"role": "assistant", "content": part})', 'json!({"role": "user", "content": ASK})'),
    "anthropic": ('reply["content"].as_array().into_iter().flatten().filter_map(|b| b["text"].as_str()).collect::<String>()',
                  'reply["stop_reason"] != "max_tokens"',
                  'json!({"role": "assistant", "content": part})', 'json!({"role": "user", "content": ASK})'),
}


def _continue_go_rust(c: dict, st: dict, lang: str, api: str, root) -> str:
    n, ask = int(st["continue_rounds"]), str(st["continue_prompt"]).replace('"', "'")
    v = sdk_variant(c, root)
    if lang == "go" and (v, api) in GO_CONT:
        args, call, part, cut, turn = GO_CONT[(v, api)]
        return (f'const ask = "{ask}"\n\n'
                f"// completeText returns the whole reply: it asks again while the reply stops at the output limit.\n"
                f"func completeText(ctx context.Context, {args}, rounds int) (string, error) {{\n"
                f'\ttext := ""\n'
                f"\tfor i := 0; i < rounds; i++ {{\n"
                f"\t\t{call}\n"
                f"\t\tif err != nil {{\n\t\t\treturn \"\", err\n\t\t}}\n"
                f"\t\t{part}\n"
                f"\t\ttext += part\n"
                f"\t\tif {cut} {{\n\t\t\treturn text, nil\n\t\t}}\n"
                f'\t\tif part == "" {{\n\t\t\treturn "", errors.New("cut before any text: raise the output limit")\n\t\t}}\n'
                f"\t\t{turn}\n"
                f"\t}}\n"
                f'\treturn "", fmt.Errorf("reply still cut at its output limit after %d rounds", rounds)\n'
                f"}}")
    if lang == "rust" and v == "async-openai" and api == "openai_chat":
        return (f'const ASK: &str = "{ask}";\n\n'
                f"/// The whole reply: asks again while it stops at the output limit.\n"
                f"async fn complete_text(client: &Client<OpenAIConfig>, mut req: CreateChatCompletionRequest, rounds: usize)\n"
                f"    -> Result<String, Box<dyn std::error::Error>> {{\n"
                f"    let mut text = String::new();\n"
                f"    for _ in 0..rounds {{\n"
                f"        let r = client.chat().create(req.clone()).await?;\n"
                f"        let part = r.choices[0].message.content.clone().unwrap_or_default();\n"
                f"        text.push_str(&part);\n"
                f"        if r.choices[0].finish_reason != Some(FinishReason::Length) {{\n            return Ok(text);\n        }}\n"
                f'        if part.is_empty() {{\n            return Err("cut before any text: raise the output limit".into());\n        }}\n'
                f"        req.messages.push(ChatCompletionRequestAssistantMessageArgs::default().content(part).build()?.into());\n"
                f"        req.messages.push(ChatCompletionRequestUserMessageArgs::default().content(ASK).build()?.into());\n"
                f"    }}\n"
                f'    Err(format!("reply still cut at its output limit after {{rounds}} rounds").into())\n'
                f"}}")
    if lang == "rust" and v == "json" and api in RUST_JSON_CONT:
        part, cut, a, u = RUST_JSON_CONT[api]
        return (f'const ASK: &str = "{ask}";\n\n'
                f"/// The whole reply: asks again while it stops at the output limit. `send` is the request with its URL and\n"
                f"/// headers; `body` the JSON body with its messages.\n"
                f"async fn complete_text(send: &reqwest::RequestBuilder, mut body: serde_json::Value, rounds: usize)\n"
                f"    -> Result<String, Box<dyn std::error::Error>> {{\n"
                f"    let mut text = String::new();\n"
                f"    for _ in 0..rounds {{\n"
                f'        let req = send.try_clone().ok_or("request cannot be sent again")?;\n'
                f"        let reply: serde_json::Value = req.json(&body).send().await?.error_for_status()?.json().await?;\n"
                f"        let part = {part};\n"
                f"        text.push_str(&part);\n"
                f"        if {cut} {{\n            return Ok(text);\n        }}\n"
                f'        if part.is_empty() {{\n            return Err("cut before any text: raise the output limit".into());\n        }}\n'
                f'        let msgs = body["messages"].as_array_mut().ok_or("the body has no messages list")?;\n'
                f"        msgs.push({a});\n"
                f"        msgs.push({u});\n"
                f"    }}\n"
                f'    Err(format!("reply still cut at its output limit after {{rounds}} rounds").into())\n'
                f"}}")
    return ""


def _continue_code(c: dict, st: dict, lang: str, api: str, is_async: bool) -> str:
    """A helper that asks again while the reply stops at the limit, in the site's language for its SDK; '' when none is known."""
    n, ask = int(st["continue_rounds"]), str(st["continue_prompt"]).replace('"', "'")
    if lang == "python":
        aw, df = ("await ", "async def") if is_async else ("", "def")
        call, text, cut, turn = {
            "openai_chat": ("client.chat.completions.create(messages=messages, **kw)", "r.choices[0].message.content or \"\"",
                            'r.choices[0].finish_reason == "length"', '{"role": "assistant", "content": part}, {"role": "user", "content": ASK}'),
            "anthropic": ("client.messages.create(messages=messages, **kw)", '"".join(b.text for b in r.content if b.type == "text")',
                          'r.stop_reason == "max_tokens"', '{"role": "assistant", "content": part}, {"role": "user", "content": ASK}'),
            "openai_responses": ("client.responses.create(input=messages, **kw)", "r.output_text or \"\"",
                                 'r.status == "incomplete" and r.incomplete_details.reason == "max_output_tokens"',
                                 '{"role": "assistant", "content": part}, {"role": "user", "content": ASK}'),
            "gemini": ("client.models.generate_content(contents=messages, **kw)", "r.text or \"\"",
                       'r.candidates[0].finish_reason.name == "MAX_TOKENS"',
                       '{"role": "model", "parts": [{"text": part}]}, {"role": "user", "parts": [{"text": ASK}]}'),
        }.get(api, ("", "", "", ""))
        if not call:
            return ""
        return (f'ASK = "{ask}"\n\n'
                f"{df} complete_text(client, messages, rounds={n}, **kw):\n"
                f'    """The whole reply: asks again while it stops at the output limit."""\n'
                f'    text = ""\n'
                f"    for _ in range(rounds):\n"
                f"        r = {aw}{call}\n"
                f"        part = {text}\n"
                f"        text += part\n"
                f"        if not ({cut}):\n"
                f"            return text\n"
                f"        if not part:\n"
                f'            raise RuntimeError("cut before any text: raise the output limit")\n'
                f"        messages = [*messages, {turn}]\n"
                f'    raise RuntimeError(f"reply still cut at its output limit after {{rounds}} rounds")')
    if lang == "typescript":
        call, text, cut, turn, ty, cl, req = {
            "openai_chat": ("client.chat.completions.create({ ...req, messages })", 'r.choices[0].message.content ?? ""',
                            'r.choices[0].finish_reason === "length"', '{ role: "assistant", content: part }, { role: "user", content: ASK }',
                            "OpenAI.ChatCompletionMessageParam[]", "OpenAI", 'Omit<OpenAI.ChatCompletionCreateParamsNonStreaming, "messages">'),
            "openai_responses": ("client.responses.create({ ...req, input: messages })", "r.output_text",
                                 'r.status === "incomplete" && r.incomplete_details?.reason === "max_output_tokens"',
                                 '{ role: "assistant", content: part }, { role: "user", content: ASK }',
                                 "OpenAI.Responses.ResponseInput", "OpenAI", 'Omit<OpenAI.Responses.ResponseCreateParamsNonStreaming, "input">'),
            "anthropic": ("client.messages.create({ ...req, messages })",
                          'r.content.map((b) => (b.type === "text" ? b.text : "")).join("")',
                          'r.stop_reason === "max_tokens"', '{ role: "assistant", content: part }, { role: "user", content: ASK }',
                          "Anthropic.MessageParam[]", "Anthropic", 'Omit<Anthropic.MessageCreateParamsNonStreaming, "messages">'),
            "gemini": ("ai.models.generateContent({ ...req, contents: messages })", 'r.text ?? ""',
                       'r.candidates?.[0]?.finishReason === "MAX_TOKENS"',
                       '{ role: "model", parts: [{ text: part }] }, { role: "user", parts: [{ text: ASK }] }', "Content[]",
                       "GoogleGenAI", 'Omit<GenerateContentParameters, "contents">'),
        }.get(api, ("", "", "", "", "", "", ""))
        if not call:
            return ""
        client = "ai" if api == "gemini" else "client"
        return (f'const ASK = "{ask}";\n\n'
                f"// The whole reply: asks again while it stops at the output limit.\n"
                f"async function completeText({client}: {cl}, req: {req}, messages: {ty}, rounds = {n}): Promise<string> {{\n"
                f'  let text = "";\n'
                f"  for (let i = 0; i < rounds; i++) {{\n"
                f"    const r = await {call};\n"
                f"    const part = {text};\n"
                f"    text += part;\n"
                f"    if (!({cut})) return text;\n"
                f'    if (!part) throw new Error("cut before any text: raise the output limit");\n'
                f"    messages = [...messages, {turn}];\n"
                f"  }}\n"
                f'  throw new Error(`reply still cut at its output limit after ${{rounds}} rounds`);\n'
                f"}}")
    return ""


def _cap_edit(c: dict, root, new: int, lang: str) -> tuple[str, str]:
    """(the line that writes the cap, the same line with the new number); ('', '') when the wrapper's callers pass it or
    it is not found."""
    got = F._cap_line(c, root) if not c.get("callers") and isinstance(c.get("cap"), int) else None
    if not got or lang not in F.COMMENT:
        return "", ""
    n = str(c["cap"])
    pat = r"(?<![\w.])" + r"[_,']?".join([n[: len(n) % 3 or 3]] + [n[i:i + 3] for i in range(len(n) % 3 or 3, len(n), 3)]) + r"(?![\w.])"
    before = got[1].strip()
    return before, re.sub(pat, str(new), before, count=1)


def _then(edit: str, check: str, lang: str) -> str:
    """The cap's line changed, then the stop check after the call, said apart (one is in the request, one after it)."""
    if edit and check:
        return f"{edit}\n{F.COMMENT.get(lang, '//')} ...after the call:\n{check}"
    return edit or check


def _check(c: dict) -> str:
    return str(F.stop_check(c).get("after") or "")


def _opt(id_, title, why, tradeoffs, fits_when, words, before="", after="") -> dict:
    return {"id": id_, "title": title, "why": why, "tradeoffs": tradeoffs, "fits_when": fits_when, "words": words,
            "before": before, "after": after, "recommended": False}


def _facts(c: dict, st: dict, thinks: bool) -> dict:
    need = (c.get("need") or {}).get("tokens") if isinstance(c.get("need"), dict) else None
    need = need if isinstance(need, int) and need > 0 else None
    share = int(st.get("reasoning_cap_tokens") or 0) if thinks else 0
    mx = max_output(c, st)
    target = _round(need * float(st.get("room_factor") or 2.0) + share) if need else None
    if target and mx and target > mx:
        target = mx if need + share <= mx else None
    struct = set(c.get("structured") or [])
    api = str(c.get("api") or "")
    cached = bool(c.get("cache_control")) or api in ("openai_chat", "openai_responses") and (c.get("provider") or "") == "openai"
    return {"need": need, "share": share, "max": mx, "target": target, "over": bool(need and mx and need + share > mx),
            "tools": bool(struct & TOOL_KEYS), "schema": bool(struct - TOOL_KEYS) or (c.get("on_cut") == "parse"),
            "cached": cached, "cache_words": ("the request already marks its prefix with cache_control, so each round re-reads it at "
                                              "cache price" if c.get("cache_control") else
                                              "OpenAI caches a repeated prefix of 1,024+ tokens by itself" if cached else
                                              "cheap with prompt caching on the fixed prefix")}


def _raise_option(c, st, root, f, lang, json_reply) -> dict:
    key = c.get("cap_key") or "the output limit"
    mx_words = f" (the model's max output is {f['max']:,})" if f["max"] else ""
    if f["target"]:
        before, after = _cap_edit(c, root, f["target"], lang)
        check = _check(c)
        asks = f"the prompt asks for about {f['need']:,} tokens" + (f", plus at least {f['share']:,} of thinking" if f["share"] else "")
        o = _opt("raise_cap", f"Raise {key} to ~{f['target']:,}",
                 f"{asks}; {c.get('cap')} leaves no room for it" if isinstance(c.get("cap"), int) else asks,
                 "No extra calls; you pay only for tokens written. One-line change. Still cut if a reply outgrows the estimate: keep the stop check.",
                 "The estimate is close to real replies and fits the model's max output" + mx_words + ".",
                 f"Raise {key} from {c.get('cap') if c.get('cap') is not None else 'its value'} to about {f['target']:,} "
                 f"({asks}; {st.get('room_factor')}x room), and check why the reply stopped.",
                 before, _then(after, check, lang))
        return o
    cap = c.get("cap") if isinstance(c.get("cap"), int) else None
    small = cap is not None and not json_reply and cap <= int(st.get("long_text_cap_tokens") or 0)
    to = _round(cap * float(st.get("room_factor") or 2.0) + f["share"]) if small else None
    if to and f["max"]:
        to = min(to, f["max"])
    if to and to > cap:
        before, after = _cap_edit(c, root, to, lang)
        check = _check(c)
        return _opt("raise_cap", f"Raise {key} to ~{to:,}",
                    f"A {cap}-token cap reads as a short reply by design; the prompt states no size, so {st.get('room_factor')}x the cap"
                    + (f" plus {f['share']:,} for thinking" if f["share"] else "") + " is a guess",
                    "No extra calls; you pay only for tokens written. One-line change. Still cut if a reply outgrows it: keep the stop check.",
                    "Replies are meant to be short (a title, a message, a summary) and only a few run long.",
                    f"Raise {key} from {cap} to about {to:,} and check why the reply stopped.",
                    before, _then(after, check, lang))
    return _opt("raise_cap", f"Raise {key}" + (f" (the model allows {f['max']:,})" if f["max"] else ""),
                "The prompt states no size, so the reply's length is not known from the code" + ("" if not json_reply else
                "; a JSON reply cut anywhere fails"),
                "No extra calls; you pay only for tokens written. A guess: pick it from the longest real replies. Still cut above the model's max output.",
                "Real replies are known to stay below some size" + mx_words + ".",
                f"Raise {key} above the longest real replies" + mx_words + ", and check why the reply stopped.",
                "", _check(c))


def _effort_option(c, lang, api) -> dict:
    line = EFFORT_LINE.get((lang, api), "")
    if api == "openai_chat" and not re.match(r"(?i)(openai/)?(o\d|gpt-)", str(c.get("model") or "")):
        line = ""       # another model through an OpenAI-compatible API: its own effort option, if any
    return _opt("lower_effort", "Lower the reasoning effort",
                "Hidden reasoning is written from the same limit before the answer",
                "Less reasoning on hard inputs may lower answer quality; no extra calls, cheaper and faster. One line.",
                "The task is simple enough for less reasoning (classification, extraction, short rewrites).",
                f"Lower {EFFORT_WORDS.get(api, 'the reasoning effort')}, for example to low, so less of the limit goes to reasoning.",
                "", line)


def _shown_words(shown: dict) -> str:
    what = "returned in an HTTP response" if shown.get("how") == "http" else "written to the UI"
    return f"{what} by {shown.get('function') or 'a function'} at {shown.get('file')}:{shown.get('line')}"


SHOWN_LINE = {"python": "truncated = {cond}  # return it with the text: the client says the reply was cut and offers Continue",
              "typescript": "const truncated = {cond}; // return it with the text: the client says the reply was cut and offers Continue",
              "go": "truncated := {cond} // return it with the text: the client says the reply was cut and offers Continue",
              "rust": "let truncated = {cond}; // return it with the text: the client says the reply was cut and offers Continue"}


def _shown_option(c: dict, st: dict, shown: dict, lang: str) -> dict:
    """A reply that goes straight to a person: check why it stopped and show them it was cut, never continue it by itself."""
    cond, note = F.stop_cond(c)
    after = ((note + "\n") if note else "") + SHOWN_LINE[lang].format(cond=cond) if cond and lang in SHOWN_LINE else ""
    key = c.get("cap_key") or "the output limit"
    who = "" if isinstance(c.get("cap"), int) else f"; {key} is set outside this code (the request or settings), so the person may have chosen it"
    return _opt("show_cut", "Show the person that the reply was cut",
                f"The reply goes straight to a person ({_shown_words(shown)}){who}: they should see that it stopped at the limit, not a "
                "reply that looks complete",
                "No extra calls; one flag in the reply and a line in the UI. The person decides whether to continue.",
                "A chat, playground or any reply a person reads as is.",
                f"Check why the reply stopped; when it stopped at {key}, return the text with a flag (for example truncated: true), show "
                "'cut at the length limit' and offer Continue as an action the person takes.",
                "", after)


def limit_options(c: dict, st: dict, root=None, thinks: bool = False) -> list[dict]:
    """Ranked options for a limit_* finding; the first one marked `recommended`."""
    lang, api, how = F._lang(c), str(c.get("api") or ""), str(c.get("how") or "")
    rule = c.get("rule") or ""
    f = _facts(c, st, thinks)
    json_reply = rule in ("limit_fails", "limit_default")
    is_async = "await " in _span(c, root) or lang == "typescript"
    raise_o = _raise_option(c, st, root, f, lang, json_reply)
    cont_code = _continue_code(c, st, lang, api, is_async) if how in ("sdk", "") else ""
    if lang in ("go", "rust") and not cont_code:
        cont_code = _continue_go_rust(c, st, lang, api, root)
    n = int(st["continue_rounds"])
    cont = None
    if not f["tools"] and not (json_reply and f["schema"]):
        # a cut tool call cannot be continued (Anthropic: retry with a larger max_tokens); a schema-bound reply restarts its object
        cont = _opt("continue", "Continue the reply" + (", then parse" if json_reply else ""),
                    "On a stop at the limit, send the partial reply back as an assistant turn and ask to continue in a user turn; join the parts"
                    + ("; parse once the reply is whole" if json_reply else ""),
                    f"Up to {n} calls; each round re-sends the prompt ({f['cache_words']}). A helper the wrapper calls. "
                    + ("A JSON reply joined across rounds can still break at the seam: validate the parse. " if json_reply else "")
                    + "Works above the model's max output.",
                    "Long free text whose length is not known in advance (reports, articles, code)." if not json_reply else
                    "The JSON is too long for one reply and cannot be split.",
                    f"Wrap the call: while the reply stops at the output limit, append it as an assistant turn plus a user turn "
                    f"\"{st['continue_prompt']}\", call again (at most {n} rounds) and join the text"
                    + ("; parse the joined text and fail clearly on a parse error." if json_reply else "; never use a reply still cut after the last round.")
                    + " A user turn, not a prefilled assistant turn: Claude 4.6 and later reject prefill.", "", cont_code)
    shown = shown_to_person(c, st, root) if rule == "limit_cut" else {}
    branch = struct_branch(c, root)
    if cont and shown:
        cont = _opt("continue", "Offer Continue to the person",
                    "The person asks for the rest: the conversation is sent again with the partial reply as an assistant turn and a user turn",
                    "One call per click, only when the person wants the rest; what they see changes only when they ask.",
                    "After the cut is shown (option 1). Never an automatic loop here: the reply goes straight to a person"
                    + (f" ({_shown_words(shown)})" if shown else "") + ", and a loop silently changes what they see and spends calls "
                    "they did not ask for.",
                    f"On the person's Continue, send the conversation plus the partial reply as an assistant turn and a user turn "
                    f"\"{st['continue_prompt']}\", and append the new text. A user turn, not a prefilled assistant turn: Claude 4.6 and later reject prefill.")
    if cont and branch:
        cont["fits_when"] = (f"The free-text path only: the request sets {branch} on another path, where the reply is JSON and a cut "
                             f"one cannot be continued (it restarts its object): there, raise the limit or split. " + cont["fits_when"])
    out: list[dict] = []
    if shown:
        out = [_shown_option(c, st, shown, lang), raise_o] + ([cont] if cont else []) + [
            _opt("shorter", "Ask for shorter output", "A length the prompt states, with a cap above it, makes a cut rare",
                 "No extra calls, cheaper; the reply carries less. A prompt edit.", "The full length is not needed.",
                 "State the length in the prompt (for example 'at most 200 words') and keep the cap at about twice that.")]
    elif json_reply:
        split = _opt("split", "Split the work into smaller calls",
                     "Fewer items per call keep each reply well under the limit" + (f"; the estimate ({f['need']:,}) is above the model's max output ({f['max']:,})" if f["over"] else ""),
                     "More calls (run them in parallel); a larger code change: batch the input and merge the parts.",
                     "The reply is a list of items or covers parts of the input that can be asked for one batch at a time.",
                     "Send fewer items per call (batch the input, or ask for one section per call) and merge the parsed parts.")
        structured = None
        if not f["schema"] and not f["tools"]:
            structured = _opt("structured_output", "Ask for JSON through structured output",
                              "The provider then returns JSON in the schema's shape, never prose around it",
                              "Does not stop a cut: a reply cut at the limit still fails, so keep the stop check. A schema to write; not every model takes one.",
                              "Replies also fail because the model wraps the JSON in prose, not only at the limit.",
                              {"openai_chat": "Pass response_format {type: json_schema, json_schema: {...}} (OpenAI), or the gateway's equivalent",
                               "openai_responses": "Pass text.format {type: json_schema, ...}",
                               "anthropic": "Pass output_config.format with a JSON schema, or force a tool whose input_schema is the reply",
                               "gemini": "Set response_mime_type application/json with a response_schema"}.get(api, "Use the API's structured output (a JSON schema)")
                              + ", and still check why the reply stopped.")
        if f["over"]:
            out = [split, raise_o] + ([cont] if cont else [])
        else:
            out = [raise_o, split] + ([cont] if cont else [])
        if structured:
            out.append(structured)
    else:
        shorter = _opt("shorter", "Ask for shorter output",
                       "A length the prompt states, with a cap above it, makes a cut rare and visible",
                       "No extra calls, cheaper; the reply carries less. A prompt edit plus the stop check.",
                       "The full length is not needed (a summary, a message, a description).",
                       "State the length in the prompt (for example 'at most 200 words') and keep the cap at about twice that, then check why the reply stopped.")
        if (f["target"] and not f["over"]) or raise_o["title"].startswith(f"Raise {c.get('cap_key') or 'the output limit'} to ~"):
            out = [raise_o] + ([cont] if cont else []) + [shorter]
        elif cont and not branch:
            out = [cont, raise_o, shorter]
        elif cont:      # JSON on another path: continuing is never the first remedy
            out = [raise_o, cont, shorter]
        else:
            out = [raise_o, shorter]
    if thinks:
        out.insert(1, _effort_option(c, lang, api))
    out = [o for o in out if o][:4]
    out[0]["recommended"] = True
    return out


def reasoning_options(c: dict, st: dict, new: int, root=None) -> list[dict]:
    """Ranked options for reasoning_cap: raise the cap, lower the effort, give thinking a budget of its own where the API has one."""
    lang, api = F._lang(c), str(c.get("api") or "")
    first = F.raise_cap(c, new, root)
    key = c.get("cap_key") or "the output limit"
    mx = max_output(c, st)
    out = [_opt("raise_cap", f"Raise {key} to ~{new:,}", "Reasoning is written from the same limit before the answer",
                "No extra calls; you pay only for tokens written (reasoning included). One-line change.",
                "Most cases: the answer itself is short." + (f" The model's max output is {mx:,}." if mx else ""),
                first["words"], first["before"], first["after"].split("  " + F.COMMENT.get(lang, "#"))[0] if first["after"] else ""),
           _effort_option(c, lang, api)]
    if _match([[p, 1] for p in st.get("thinking_budget_models") or []], c.get("model") or ""):
        out.append(_opt("thinking_budget", "Give thinking a budget of its own",
                        "A fixed thinking budget leaves the rest of the limit for the answer",
                        "Less reasoning when the budget is small; the budget still counts toward the limit (it must stay below it).",
                        "The model takes a thinking budget (Anthropic's budget_tokens up to the 4.5 generation; Gemini 2.5's thinking_budget).",
                        "Set the thinking budget (budget_tokens / thinking_budget) well below the limit, so the answer keeps the rest."))
    out[0]["recommended"] = True
    return out


def _support(c: dict, st: dict, key: str) -> bool | None:
    """True when every model at the site is listed under `key`, False when one is known to lack it, None when not known."""
    models = [m.strip() for m in str(c.get("model") or "").split(",") if m.strip()]
    if not models:
        return None
    if any(_match([[p, 1] for p in st.get("no_" + key) or []], m) for m in models):
        return False
    return True if all(_match([[p, 1] for p in st.get(key) or []], m) for m in models) else None


STRUCT_WORDS = {"openai_chat": ("response_format with a JSON schema (type json_schema, strict)",
                                'response_format={"type": "json_schema", "json_schema": {"name": "reply", "schema": SCHEMA, "strict": True}},'),
                "openai_responses": ("text.format with a JSON schema (type json_schema, strict)",
                                     'text={"format": {"type": "json_schema", "name": "reply", "schema": SCHEMA, "strict": True}},'),
                "anthropic": ("output_config.format with a JSON schema",
                              'output_config={"format": {"type": "json_schema", "schema": SCHEMA}},'),
                "gemini": ("response_mime_type application/json with a response_schema",
                           'config={"response_mime_type": "application/json", "response_schema": SCHEMA},')}
TOOL_WORDS = {"openai_chat": 'tools=[{"type": "function", "function": {"name": "report", "parameters": SCHEMA, "strict": True}}], '
                             'tool_choice={"type": "function", "function": {"name": "report"}},',
              "anthropic": 'tools=[{"name": "report", "input_schema": SCHEMA, "strict": True}], tool_choice={"type": "tool", "name": "report"},',
              "gemini": 'config={"tools": [REPORT_TOOL], "tool_config": {"function_calling_config": {"mode": "ANY"}}},'}


# (language, variant, api) -> the structured-output setting in that SDK's or body's own form (Go and Rust)
STRUCT_LINE = {
    ("go", "openai-go", "openai_chat"): "params.ResponseFormat = openai.ChatCompletionNewParamsResponseFormatUnion{\n"
                                        "\tOfJSONSchema: &openai.ResponseFormatJSONSchemaParam{\n"
                                        "\t\tJSONSchema: openai.ResponseFormatJSONSchemaJSONSchemaParam{Name: \"reply\", Schema: schema, Strict: openai.Bool(true)},\n"
                                        "\t},\n}",
    ("go", "go-openai", "openai_chat"): "req.ResponseFormat = &openai.ChatCompletionResponseFormat{\n"
                                        "\tType:       openai.ChatCompletionResponseFormatTypeJSONSchema,\n"
                                        "\tJSONSchema: &openai.ChatCompletionResponseFormatJSONSchema{Name: \"reply\", Schema: schema, Strict: true},\n}",
    ("go", "genai", "gemini"): "config.ResponseMIMEType = \"application/json\"\nconfig.ResponseSchema = schema",
    ("rust", "async-openai", "openai_chat"): ".response_format(ResponseFormat::JsonSchema {\n"
                                             "    json_schema: ResponseFormatJsonSchema { name: \"reply\".into(), description: None, schema: Some(schema), strict: Some(true) },\n})",
    ("rust", "json", "openai_chat"): '"response_format": {"type": "json_schema", "json_schema": {"name": "reply", "schema": schema, "strict": true}},',
    ("rust", "json", "anthropic"): '"output_config": {"format": {"type": "json_schema", "schema": schema}},',
    ("rust", "json", "gemini"): '"generationConfig": {"responseMimeType": "application/json", "responseSchema": schema},',
}


def json_options(c: dict, st: dict, thinks: bool = False, question: str = "", root=None) -> list[dict]:
    """Ranked options for json_from_text: the API's structured output, one forced report tool, or the text parse kept with
    a schema check and one repair turn. Recommended by what the model at the site is known to take; a model the code does
    not name leaves the first-party structured output first only on a first-party provider, else the repair turn (it works
    with any model)."""
    lang, api = F._lang(c), str(c.get("api") or "")
    snip = lang == "python" and str(c.get("how") or "sdk") in ("sdk", "")
    sup = _support(c, st, "structured_output_models")
    model = str(c.get("model") or "")
    ask = f" (open question: {question})" if question else ""
    known = f"{model} takes it" if sup else f"{model} is not known to take it" if model and sup is None else \
        f"{model} does not take it" if sup is False else "the code does not name the model" + ask
    words, line = STRUCT_WORDS.get(api, ("the API's JSON schema reply format, where the model takes one", ""))
    struct = _opt("structured_output", "Ask for structured output",
                  f"The provider then returns JSON in the schema's shape, never prose or a fence around it; {known}",
                  "A schema to write; the parse can stay. A reply cut at its output limit still fails: check why it stopped.",
                  "The model takes a JSON schema reply format" + ("" if sup else f" ({known})") + ".",
                  f"Pass {words}, and parse the reply as is (no cutting out of fences).",
                  "", line if snip else STRUCT_LINE.get((lang, sdk_variant(c, root), api), "") if lang in ("go", "rust") else "")
    forced_out = bool(_match([[p, 1] for p in st.get("no_forced_tool_models") or []], model))
    # Anthropic: manual extended thinking and a forced tool are an error; a model that may take it (or one not named) is left out
    manual = api == "anthropic" and thinks and (not model or bool(_match([[p, 1] for p in st.get("manual_thinking_models") or []], model)))
    tool = None
    if api in TOOL_WORDS and not forced_out and not manual:
        tool = _opt("forced_tool", "Read the reply from one forced report tool",
                    "The reply's fields come back as the arguments of one tool the request forces, already parsed",
                    "Works on models without a JSON reply format that do call tools; one tool to define. "
                    + ("A forced tool_choice is an error with manual extended thinking (thinking type enabled); with adaptive thinking "
                       "the forced call skips thinking. Claude Opus 5.5, Sonnet 5.5, Fable and Mythos 5.1 and 5.2 reject a forced "
                       "tool_choice at all." if api == "anthropic" else ""),
                    "The model calls tools but has no JSON schema reply format.",
                    "Define one tool whose parameters are the reply's schema, force it with tool_choice, and read its arguments.",
                    "", TOOL_WORDS[api] if snip else "")
    rp = str(st.get("repair_prompt") or "").replace('"', "'")
    repair = _opt("validate_repair", "Keep the text parse; validate and retry once",
                  "Works with any model and gateway: a reply that fails the parse or the schema gets one repair turn",
                  "One extra call on a bad reply only; still fails after the retry, so fail with a clear error, never a fallback value.",
                  "The model takes no schema or tool (a local or gateway model), or the change must stay small.",
                  f"Parse, then validate against the schema; on an error, append the reply as an assistant turn and a user turn "
                  f"\"{rp}\", call once more, and fail clearly if it still does not parse.",
                  "", (f'try:\n    data = validate(json.loads(text))\nexcept ValueError:\n    messages += [{{"role": "assistant", "content": text}}, '
                       f'{{"role": "user", "content": "{rp}"}}]\n    data = validate(json.loads(call(messages)))   # raises: no fallback')
                  if snip and api != "gemini" else "")
    first_party = (c.get("provider") or "") in ("openai", "anthropic", "gemini", "google") or api in ("anthropic", "gemini")
    if sup:
        out = [struct, tool, repair]
    elif sup is False:
        out = [tool, repair, struct] if tool else [repair, struct]
    elif first_party:
        out = [struct, repair, tool]
    else:
        out = [repair, struct, tool]
    out = [o for o in out if o]
    out[0]["recommended"] = True
    return out


def as_fix(options: list[dict], change: str = "") -> dict:
    """The finding's `fix`: the recommended option's {change, before, after, words}, with every option in `options`."""
    rec = next((o for o in options if o.get("recommended")), options[0])
    return {"change": change or rec["id"], "before": rec["before"], "after": rec["after"],
            "words": f"{rec['title']}: {rec['words']}", "options": options}
