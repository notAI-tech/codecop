"""A model's reply parsed as JSON out of its text (the json_from_text rule, docs/kinds.md "the llm kind").

The readers (extract.py, node_extract.py, go_extract.py, rust_extract.py) find the parse after a request and hand its
argument here with the function's text before it. What is kept: where the parse is, whether the JSON is first cut out of
the text (fences, the first brace), and the argument as read. Tool-call arguments are not a reply's text; for a raw HTTP
request, the argument must read the reply out of the response body (`choices`, `content`, `candidates`...), not the body
itself. Text only: nothing here runs repository code.
"""

from __future__ import annotations

import re

# arguments of a tool or function call the model returned: parsed by design, not the reply's text
TOOL_ARGS = re.compile(r"(?i)\barguments\b|tool_?calls?|tool_?use|function_?call|\bfunctionCall\b|\.Input\b|\binput_json|\.args\b|"
                       r"\bToolCall|\btool_call_|\.Function\.")
# a reply's text taken out of a parsed response body (raw HTTP): the envelope itself is not the reply
REPLY_PATH = re.compile(r"(?i)choices|candidates|\bparts\b|\.message\b|\?\.message\b|\[\s*['\"]message['\"]\s*\]|output_text|outputText|content\s*\[|"
                        r"\[\s*['\"](content|text|response|output|completion|answer|generated_text)['\"]\s*\]|"
                        r"\.get\(\s*['\"](content|text|response|message|output)['\"]|\.response\b")
CUT_OUT = re.compile(r"(?i)extract|strip|fence|```|find\(|rfind|index\(|IndexByte|LastIndex|Index\(|indexOf|lastIndexOf|"
                     r"re\.(search|match|findall)|regexp|Regex|\.match\(|trim_start_matches|split\(\s*['\"]```|between")


SEND = re.compile(r"(?i)\b(\w*fetch\w*|post\w*|request|urlopen|send\w*|Do|invoke|create|stream)\s*\(|\.(post|request|create|generate\w*|send)\s*\(")


def assignments(before: str, names: set[str], hops: int = 2) -> str:
    """The right-hand sides that last set these names in `before` (any of the four languages' assignment forms), followed
    one more hop: `text = reply.choices[0].message.content` read for `json.loads(text)`."""
    out, seen = [], set()
    todo = list(names)
    for _ in range(hops):
        nxt = []
        for n in todo:
            if n in seen or not re.match(r"^[A-Za-z_]\w*$", n):
                continue
            seen.add(n)
            got = re.findall(rf"(?m)(?:\b(?:let|const|var|mut)\s+)?\b{re.escape(n)}\b(?:\s*,\s*\w+)*\s*(?::\s*[^=\n]{{1,60}})?\s*(?::=|=(?!=))\s*(.+)$", before)
            if got:
                rhs = got[-1][:300]
                if SEND.search(rhs):
                    continue        # the request itself: its own text is not what the parse reads
                out.append(rhs)
                nxt += re.findall(r"\b[A-Za-z_]\w*\b", rhs)[:6]
        todo = nxt
    return " <= ".join(out)


# not the reply's text: the request that was sent (a test reading its mock's calls), or one line of a stream ("data: {...}")
NOT_REPLY = re.compile(r"(?i)\.request\.(content|body)|\brequest(From|Body)\b|\.calls\s*\[|stream_chunks?|\[\s*6\s*:\s*\]|"
                       r"\.slice\(\s*6\s*\)|['\"]data:\s?['\"]")


# A raw HTTP response body read whole: io.ReadAll(resp.Body), await res.text(), resp.bytes().await, resp.read(), r.content
RAW_BODY = re.compile(r"ReadAll\(|\.Body\b|\.(?:bytes|text)\(\)\s*\.await\b|\bawait\s+\w+\.(text|json|arrayBuffer)\(\)|\.read\(\)|\b(resp|res|response|r)\.(content|text)\b(?!\s*\[)")


def _sent(before: str, arg: str) -> bool:
    """The argument is a name the request itself was assigned to (the whole response, handed to a JSON reader)."""
    if not re.fullmatch(r"[A-Za-z_]\w*", arg):
        return False
    return bool(SEND.search(_last_set(before, arg)))


def _last_set(before: str, name: str) -> str:
    got = re.findall(rf"(?m)(?:\b(?:let|const|var|mut)\s+)?\b{re.escape(name)}\b(?:\s*,\s*\w+)*\s*(?::\s*[^=\n]{{1,60}})?\s*(?::=|=(?!=))\s*(.+)$",
                     before[-6000:])
    return got[-1][:300] if got else ""


def info(file: str, line: int, arg: str, before: str, how: str = "", callee: str = "", target: str = "", text: bool = False) -> dict | None:
    """{file, line, arg, cut_out, reply_path} for a parse of a reply's text, or None when its argument is a tool call's
    arguments or, for a raw HTTP request (`how`), the response body itself. `reply_path`: the argument reads a reply's text
    out of a response body (the rule asks for it on raw HTTP requests when the reader did not know `how`)."""
    arg = (arg or "").strip()[:300]
    names = set(re.findall(r"\b[A-Za-z_]\w*\b", arg)[:6])
    seen = arg + " <= " + assignments(before[-6000:], names) if names else arg
    if TOOL_ARGS.search(seen) or NOT_REPLY.search(seen):
        return None
    if target and not re.search(rf"\b{re.escape(target)}\b", seen) and \
            any(n != target and SEND.search(_last_set(before, n)) for n in names):
        return None         # the reply of a later request, not this one's
    if not text and (how == "http" or RAW_BODY.search(seen) or _sent(before, arg)) and not REPLY_PATH.search(seen):
        return None         # the response body itself (its envelope), not the reply's text
    return {"file": file, "line": int(line), "arg": arg[:120], "cut_out": bool(CUT_OUT.search(callee + " " + seen)),
            "reply_path": bool(REPLY_PATH.search(seen)), **({"text_taken": True} if text else {})}


def is_json_call(callee: str) -> bool:
    """A JSON parser, or a helper of the repository named for getting JSON out of text (`parse_json`, `ExtractJSONObject`)."""
    c = callee.strip()
    if re.search(r"(^|\.)(json|orjson|ujson|json5|simplejson|json_repair|demjson3?)\.loads$|(^|\.)(model_validate_json|parse_raw|repair_json)$|"
                 r"^JSON5?\.parse$|(^|\.)Unmarshal$|serde_json::from_(str|slice)|json5::from_str|^jsonrepair$|^(loads)$", c):
        return True
    name = re.split(r"[.:]", c)[-1]
    return bool(re.search(r"(?i)(parse|extract|load|clean|strip|repair|decode|unmarshal|read|get|find|safe).*json|json.*(parse|extract|load|decode|from)", name))


# Request text that asks for structured output: a schema'd or JSON reply format, a forced tool call, an SDK helper that
# parses into a schema. Read from the request's own lines as a backstop to the readers' fields (nested config objects).
STRUCT_TEXT = re.compile(r"response_format|responseFormat|ResponseFormat|response_mime_type|responseMimeType|ResponseMIMEType|"
                         r"response_schema|responseSchema|ResponseSchema|response_json_schema|output_format|outputFormat|"
                         r"output_config\W[^\n]{0,80}format|OutputConfig\W[^\n]{0,80}Format|json_schema|json_object|JSONSchema|"
                         r"tool_choice|toolChoice|ToolChoice|FunctionCallingConfig|with_structured_output|generateObject|streamObject|"
                         r"zodResponseFormat|\.parse\(\s*$|text_format|['\"]?format['\"]?\s*[:=]\s*(['\"]json|\{)|Format:\s*\"json\"")


TOOL_CHOICE = re.compile(r"tool_?choice|toolChoice|ToolChoice")
_TC_VALUE = re.compile(r"(?:tool_?choice|toolChoice|ToolChoice)\W{0,3}?\s*(?::(?!:)|=(?!=))\s*(.*)")
_FORCED = re.compile(r"(?i)required|\bany\b|function|named|OfTool|['\"]tool['\"]|\bTool\{|forced")


def asks_structure(lines: list[str], i: int) -> bool:
    """Line `i` asks for structured output. A tool choice counts only when it forces a tool: `auto` / `none` do not, and
    neither does a name that only declares or forwards one (`tool_choice: Option<&Value>`, `tool_choice=tool_choice`,
    `if let Some(c) = tool_choice`): whether that forces a tool is the caller's value, read with the request."""
    line = lines[i]
    if STRUCT_TEXT.search(TOOL_CHOICE.sub("", line)):
        return True
    if not TOOL_CHOICE.search(line):
        return False
    for mm in _TC_VALUE.finditer(line):
        v = mm.group(1).strip()
        if re.fullmatch(r"[{(\[]?", v.rstrip(",;")):        # the value opens on the next lines
            v = v + " " + " ".join(x.strip() for x in lines[i + 1:i + 4])
        v = v.rstrip(",;){ ").strip()
        if not v or re.fullmatch(r"[\w.&*<>\[\]: ]+", v) and not _FORCED.search(v):
            continue        # a type, or a name handed on: not this line's choice
        if _FORCED.search(v):
            return True
        if re.search(r"(?i)auto|none", v):
            continue
        return True
    return False
