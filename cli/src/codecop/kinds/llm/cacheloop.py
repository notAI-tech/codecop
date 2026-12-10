"""A tool loop that resends its conversation: the request is sent once per round of a loop that appends the model's turn
and the tool results to the message list it sends (an agent's tool-use loop). Each round resends the system prompt, the
tools and every earlier round; on Anthropic none of it is cached unless a block carries cache_control (cache_unused).

Read from the code only: the loop comes from the shared loop analysis (`loop_context` on the site, the send's own function
or a caller up the call path) and the appends from that loop's own lines. Nothing is sized: the rounds' text is what the
model and the tools return.
"""

from __future__ import annotations

import re
from pathlib import Path

# A turn added to the conversation inside the loop: the assistant's reply or a tool's result, in each SDK's shape.
TURN = re.compile(r"""(?:push|append|add|extend|insert|addAll|add_message)\s*\([^;]{0,400}?(?:["']?role["']?\s*[:=]\s*["'](?:assistant|tool)["']|"""
                  r"""tool_result|tool_use_id|toolUseId|ToolResult|tool_call_id|FunctionResponse|functionResponse)|"""
                  r"""\.\s*(?:push|append|add|extend)\s*\(\s*(?:assistant|tool)\w*(?:Message|Msg|Turn|Result)s?\b""", re.S)
MAX_BODY_LINES = 400
MIN_ROUNDS = 3


def _body(lines: list[str], i: int, lang: str) -> str:
    """The loop's own lines from its header at index i: by indentation for Python, by braces otherwise."""
    if i >= len(lines):
        return ""
    if lang == "python":
        ind = len(lines[i]) - len(lines[i].lstrip())
        out = [lines[i]]
        for x in lines[i + 1:i + MAX_BODY_LINES]:
            if x.strip() and len(x) - len(x.lstrip()) <= ind:
                break
            out.append(x)
        return "\n".join(out)
    depth, started, out = 0, False, []
    for x in lines[i:i + MAX_BODY_LINES]:
        out.append(x)
        code = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|//.*", "", x)
        for ch in code:
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
        if started and depth <= 0:
            break
    return "\n".join(out)


def _rounds(lc: dict) -> int | None:
    """The loop's bound when the code writes one (a constant, a literal); None for one it does not (a `while`, a setting)."""
    for k in ("from", "bound"):
        v = str(lc.get(k) or "")
        if v.isdigit():
            return int(v)
    return None


def tool_loop(root, s: dict, texts: dict | None = None) -> dict | None:
    """{file, line, function, rounds} of the loop that resends this request with a growing conversation, or None."""
    texts = texts if texts is not None else {}
    for lc in s.get("loop_context") or []:
        if lc.get("kind") == "retry-poll" or not lc.get("file") or not lc.get("line"):
            continue
        n = _rounds(lc)
        if n is not None and n < MIN_ROUNDS:
            continue
        f = lc["file"]
        if f not in texts:      # the rules' cache of files as lines
            try:
                texts[f] = (Path(root) / f).read_text(errors="replace").splitlines()
            except OSError:
                texts[f] = []
        lines = texts[f]
        lang = "python" if f.endswith(".py") else "other"
        if TURN.search(_body(lines, int(lc["line"]) - 1, lang)):
            return {"file": f, "line": int(lc["line"]), "function": lc.get("function") or "", "rounds": n}
    return None
