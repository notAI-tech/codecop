"""The best fix of a model-call finding, written in the site's language for its API (the reader records `language`, `api`
and `how`): a short idiom, never the user's code guessed. Where no idiom is known for a (language, API, form), the fix is
plain words only (`words`), never code that may be wrong.

Each function returns {change, before, after, words}; `before`/`after` may be empty (words only).
"""

from __future__ import annotations

import re
from pathlib import Path

CUT = "cut at the output limit: retry with a larger limit, or return an error"
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# (language, api) -> the check of why the reply stopped, on an SDK reply object called {r}
SDK_STOP = {
    ("python", "openai_chat"): '{r}.choices[0].finish_reason == "length"',
    ("python", "openai_responses"): '{r}.status == "incomplete" and {r}.incomplete_details.reason == "max_output_tokens"',
    ("python", "anthropic"): '{r}.stop_reason == "max_tokens"',
    ("python", "gemini"): '{r}.candidates[0].finish_reason.name == "MAX_TOKENS"',
    ("python", "gemini_model"): '{r}.candidates[0].finish_reason.name == "MAX_TOKENS"',
    ("typescript", "openai_chat"): '{r}.choices[0].finish_reason === "length"',
    ("typescript", "openai_responses"): '{r}.status === "incomplete" && {r}.incomplete_details?.reason === "max_output_tokens"',
    ("typescript", "anthropic"): '{r}.stop_reason === "max_tokens"',
    ("typescript", "gemini"): '{r}.candidates?.[0]?.finishReason === "MAX_TOKENS"',
    ("go", "openai_chat"): '{r}.Choices[0].FinishReason == "length"',
    ("go", "openai_responses"): '{r}.Status == "incomplete"',
    ("go", "anthropic"): '{r}.StopReason == "max_tokens"',
    ("go", "gemini"): "len({r}.Candidates) > 0 && {r}.Candidates[0].FinishReason == genai.FinishReasonMaxTokens",
    ("rust", "openai_chat"): "{r}.choices[0].finish_reason == Some(FinishReason::Length)",     # async-openai
}
# api -> (the JSON field that says why the reply stopped, the value at the limit), for a raw HTTP reply
JSON_STOP = {"openai_chat": ("choices[0].finish_reason", "length"), "anthropic": ("stop_reason", "max_tokens"),
             "gemini": ("candidates[0].finishReason", "MAX_TOKENS"), "openai_responses": ("status", "incomplete")}
DEFAULT_NAME = {"python": "reply", "typescript": "reply", "go": "resp", "rust": "reply"}
JSON_NAME = {"python": "data", "typescript": "data", "go": "out", "rust": "reply"}


def _lang(c: dict) -> str:
    lang = str(c.get("language") or "")
    return "typescript" if lang in ("typescript", "javascript") else lang


def _name(c: dict, lang: str, http: bool) -> str:
    n = str(((c.get("usage") or {}).get("reply_name")) or "")
    if not http and IDENT.match(n) and not c.get("callers"):
        return n
    return (JSON_NAME if http else DEFAULT_NAME).get(lang, "reply")


def _block(lang: str, cond: str) -> str:
    if lang == "python":
        return f'if {cond}:\n    raise RuntimeError("reply cut at its output limit")  # or retry with a larger limit'
    if lang == "typescript":
        return f'if ({cond}) {{\n  throw new Error("reply cut at its output limit"); // or retry with a larger limit\n}}'
    if lang == "go":
        return f"if {cond} {{\n\t// {CUT}\n}}"
    return f"if {cond} {{\n    // {CUT}\n}}"


def _json_cond(lang: str, api: str, r: str) -> tuple[str, str]:
    """(the condition, a line saying what the reply struct needs) for a raw HTTP reply in this language."""
    path, val = JSON_STOP[api]
    keys = re.findall(r"[A-Za-z_]+|\[0\]", path)
    if lang == "python":
        sub = "".join("[0]" if k == "[0]" else f'["{k}"]' for k in keys)
        return f'{r}{sub} == "{val}"', f"# {r}: the reply's decoded JSON"
    if lang == "typescript":
        sub = "".join("?.[0]" if k == "[0]" else f"?.{k}" for k in keys)
        return f'{r}{sub} === "{val}"', f"// {r}: the reply's decoded JSON"
    field = keys[-1]
    if lang == "go":
        camel = "".join(p[:1].upper() + p[1:] for p in re.split(r"_", field))
        sub = "".join("[0]" if k == "[0]" else "." + "".join(p[:1].upper() + p[1:] for p in k.split("_")) for k in keys)
        return f'{r}{sub} == "{val}"', f'// the reply struct needs {camel} string `json:"{field}"`' + (" (per choice)" if "[0]" in keys else "")
    if lang == "rust":
        snake = re.sub(r"(?<!^)([A-Z])", r"_\1", field).lower()
        sub = "".join("[0]" if k == "[0]" else "." + re.sub(r"(?<!^)([A-Z])", r"_\1", k).lower() for k in keys)
        ren = f' with #[serde(rename = "{field}")]' if snake != field else ""
        return (f'{r}{sub}.as_deref() == Some("{val}")',
                f"// the reply struct needs {snake}: Option<String>{ren}" + (" (per choice)" if "[0]" in keys else "")
                + f'\n// on a serde_json::Value: {r}{"".join("[0]" if k == "[0]" else chr(91) + chr(34) + k + chr(34) + chr(93) for k in keys)} == "{val}"')
    return "", ""


def stop_check(c: dict) -> dict:
    """limit_*: read why the reply stopped, and act on a reply cut at the limit."""
    lang = _lang(c)
    words = ("Check why the reply stopped, after the call" + (" in the wrapper (one check covers every caller)" if c.get("callers") else "")
             + ": on a reply cut at the output limit, retry with a larger limit or fail with a clear error.")
    out = {"change": "check_stop", "before": "", "after": "", "words": words}
    cond, note = stop_cond(c)
    if cond:
        out["after"] = ((note + "\n") if note else "") + _block(lang, cond)
    return out


def stop_cond(c: dict) -> tuple[str, str]:
    """(the condition that the reply stopped at its output limit, a line saying what the reply needs); ('', '') where no
    idiom is known for the site's language, API and form."""
    lang, api, how = _lang(c), str(c.get("api") or ""), str(c.get("how") or "")
    cond, note = "", ""
    if how == "http" and api in JSON_STOP:
        cond, note = _json_cond(lang, api, _name(c, lang, True))
    elif lang == "python" and how == "langchain":
        r = _name(c, lang, False)
        cond = f'{r}.response_metadata.get("finish_reason") in ("length", "MAX_TOKENS") or {r}.response_metadata.get("stop_reason") == "max_tokens"'
    elif lang == "typescript" and how == "ai_sdk":
        cond = f'{_name(c, lang, False)}.finishReason === "length"'
    elif how in ("sdk", "") and (lang, api) in SDK_STOP and not (lang == "rust" and c.get("form") not in ("builder", "builder_var")):
        cond = SDK_STOP[(lang, api)].format(r=_name(c, lang, False))
    return cond, note


COMMENT = {"python": "#", "typescript": "//", "go": "//", "rust": "//"}
EFFORT = {"openai_chat": "reasoning_effort", "openai_responses": "reasoning.effort", "anthropic": "the thinking budget or effort",
          "gemini": "the thinking budget", "gemini_model": "the thinking budget"}


def _cap_line(c: dict, root) -> tuple[int, str] | None:
    """The source line inside the request (line..end_line) that writes the cap's number."""
    cap, f = c.get("cap"), c.get("file")
    if not isinstance(cap, int) or root is None or not f:
        return None
    try:
        lines = (Path(root) / f).read_text(errors="replace").splitlines()
    except (OSError, ValueError):
        return None
    lo = int(c.get("line") or 1)
    hi = min(int(c.get("end_line") or lo), lo + 80)
    n = str(cap)
    pat = re.compile(r"(?<![\w.])" + r"[_,']?".join([n[: len(n) % 3 or 3]] + [n[i:i + 3] for i in range(len(n) % 3 or 3, len(n), 3)])
                     + r"(?![\w.])")
    key = str(c.get("cap_key") or "").split(".")[-1].lower().replace("_", "")
    hits = [(i, x) for i, x in enumerate(lines[lo - 1:hi], lo) if pat.search(x)]
    keyed = [h for h in hits if key and key in h[1].lower().replace("_", "")]
    got = (keyed or hits[:1])
    return (got[0][0], got[0][1]) if got else None


def raise_cap(c: dict, new: int, root=None) -> dict:
    """reasoning_cap: raise the cap (the line that writes it, with the number changed), or lower the reasoning effort."""
    lang, api = _lang(c), str(c.get("api") or "")
    knob = EFFORT.get(api, "the reasoning effort")
    if api == "openai_chat" and not re.match(r"(?i)(openai/)?(o\d|gpt-)", str(c.get("model") or "")):
        knob = "the reasoning effort, where the provider takes one"     # another model through an OpenAI-compatible API
    words = (f"Raise {c.get('cap_key') or 'the output limit'} from {c.get('cap')} to about {new:,} so the reasoning leaves room for the "
             f"answer, or lower {knob}; then check why the reply stopped.")
    out = {"change": "raise_cap", "before": "", "after": "", "words": words}
    got = _cap_line(c, root) if not c.get("callers") else None
    if got and lang in COMMENT:
        _, text = got
        n = str(c["cap"])
        pat = r"(?<![\w.])" + r"[_,']?".join([n[: len(n) % 3 or 3]] + [n[i:i + 3] for i in range(len(n) % 3 or 3, len(n), 3)]) + r"(?![\w.])"
        before = text.strip()
        out["before"], out["after"] = before, re.sub(pat, str(new), before, count=1) + f"  {COMMENT[lang]} or lower {knob}"
    return out


def cache_control(c: dict) -> dict:
    """cache_unused: mark the fixed system prompt with Anthropic's cache_control, in the request's own form."""
    lang, api, how = _lang(c), str(c.get("api") or ""), str(c.get("how") or "")
    words = ("Mark the end of the fixed prefix (the system prompt's last text block) with cache_control {type: ephemeral}, so "
             "Anthropic reuses it on later calls" + ("; through an OpenAI-compatible gateway, on the system message's text part, "
                                                     "if the gateway passes it on" if api != "anthropic" else "") + ".")
    out = {"change": "cache_control", "before": "", "after": "", "words": words}
    if api != "anthropic":
        return out
    if lang == "python":
        out["before"], out["after"] = ("system=SYSTEM_PROMPT", 'system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]') \
            if how != "http" else ('"system": SYSTEM_PROMPT', '"system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]')
    elif lang == "typescript":
        out["before"], out["after"] = "system: SYSTEM_PROMPT", 'system: [{ type: "text", text: SYSTEM_PROMPT, cache_control: { type: "ephemeral" } }]'
    elif lang == "rust" and how == "http":
        out["before"], out["after"] = '"system": system_prompt,', '"system": [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],'
    return out


def fixed_first(c: dict, first: str, moved: int) -> dict:
    """cache_order: the fixed text first, the part that changes per call after it (or in the user message)."""
    return {"change": "fixed_text_first", "before": f"system: <{first}> + <{moved:,} tokens of fixed text>",
            "after": f"system: <fixed text> + <{first}>",
            "words": f"Put the fixed text first and `{first}`, which changes per call, after it (or send it in the user message), "
                     "so a provider's prefix cache can reuse the fixed text."}
