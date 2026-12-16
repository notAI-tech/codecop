""""Not needed" items in a change's "Could be smaller" part: code the change adds that does nothing for it.

No rule raises one alone (measured: comment, wrapper and option finders without a model were 0-37% real). They come
from the read-only model pass CodeCop already makes for the change (proofs/refine.model_pass: the Filters and Case
pass; the same call, the same cap, one more part of its prompt and its answer; it never makes a call of its own).
Without that pass ([prove] agent_pick off, no coding agent, no model in a pull-request job, a change that opens neither
the Filters nor the Case gate) there are none. [prove] smaller_unneeded = false leaves the part out of the prompt.

  facts     what CodeCop reads by text before the call and hands the model, so it does not guess: each function the
            change adds (70% of its lines new) with its parameters and the call sites `git grep` finds with the
            arguments they pass; the added functions whose body only forwards to another call; the added comment lines.
  kinds     param        a parameter, option or flag the change adds that no caller passes, or that every caller
                         passes the same value
            wrapper      an added function that only forwards
            dead_branch  an added defensive branch the caller's guarantee makes unreachable (the guarantee cited)
            comments     added comments that restate the next line or narrate the change, and commented-out code: ONE
                         item for the change, with the line count
            extra_fetch  an added query or fetch for something the caller already holds (where it is held cited)
  verify    strict, mechanical, before anything is shown (`verify`): the cited line is a line the change added; a param
            is one of the cited added function's parameters and agrees with every call site CodeCop reads (any call
            site that passes it, one that cannot be read whole, a spread argument: dropped); the function is not
            public API (exported with no caller here), a framework hook, a trait or interface method, a test or
            fixture, and its name is not read in a config or registry or handed over as a value; a wrapper is one of the
            forwarders read; a comments item counts only added comment lines; a guarantee or a holder is a line that
            exists. What cannot be grounded is dropped (counted in `unread`).
  limits    at most MAX items a change, inside the part's own cap; never Required, never a row. Each reads like the
            other hints: path:line, what to do instead, about N lines. An item the agent declined (`prove {item, skip}`)
            does not come back for the same lines; an item whose cited line is gone counts as taken.
"""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

MAX = 3
KINDS = ("param", "wrapper", "dead_branch", "comments", "extra_fetch")
GATE_LINES = 3              # added lines in source files before the part is asked
NEW_SHARE = 0.7             # a function the change adds: this share of its lines added
FACT_FUNCTIONS = 14         # added functions handed over with their call sites
CALL_SITES = 6              # call sites shown per function (all are read for the check)
CALL_SITES_READ = 40        # more call sites than this: the function is too widely used to call an option unused
COMMENT_LINES = 60          # added comment lines handed over
FACT_SECONDS = 8            # reading call sites stops here (a large repository: the first functions keep theirs)
TEXT = 140                  # characters of a line handed over
INSTEAD = 160               # characters of what to do instead

CODE_EXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".swift",
            ".scala", ".vue", ".svelte", ".c", ".h", ".cc", ".cpp", ".hpp")
NOT_SOURCE = re.compile(r"(^|/)(node_modules|dist|build|vendor|\.venv|target|generated|__generated__|migrations?)(/|$)|\.min\.|"
                        r"[._-]gen\.\w+$|_pb2|\.pb\.go$|\.d\.ts$|"
                        r"\.(md|json|ya?ml|lock|svg|snap|toml|txt|csv|html|css|scss)$", re.I)
TESTP = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|test_utils|testdata|fixtures)(/|$)|(_test|\.test|\.spec|_spec)\.[a-z]+$|"
                   r"(^|/)test_[^/]*\.py$|conftest\.py$", re.I)
CONFIG_EXT = (".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf", ".xml", ".properties", ".env.example")
COMMENT = re.compile(r"^\s*(//(?!/\s*<reference|\s*(?:eslint|@ts-|prettier|go:|nolint|#region|#endregion))|/\*|\*(?:\s|$)|<!--)")
PY_COMMENT = re.compile(r"^\s*#(?![!\[])")
BARE = {"/**", "/*", "*/", "*", "//", "#", "<!--", "-->", "**/"}


def is_comment(path: str, text: str) -> bool:
    """A comment line with words in it (a Python `#` line; `//`, `/*`, ` * ` or `<!--` elsewhere), not a bare delimiter."""
    if text.strip() in BARE:
        return False
    return bool(PY_COMMENT.match(text) if path.endswith(".py") else COMMENT.match(text))
NOT_REMOVABLE = re.compile(r"noqa|type:\s*ignore|pragma|eslint|@ts-|istanbul|nolint|SPDX|license|copyright|TODO|FIXME|XXX|HACK|"
                           r"#\s*-\*-|^\s*#\s*(region|endregion)|go:generate|go:build|clippy|rustfmt|prettier-ignore", re.I)
BRANCH = re.compile(r"(?:^|[\s({;}])(?:if|elif|else|try|except|catch|unless|guard|case|default|match|when|finally|rescue|isinstance)\b|\?\?|\?\.|"
                    r"\|\||&&|\bor\b|\band\b|\bis None\b|\bis not None\b|==\s*(?:nil|null|None|undefined)|!=\s*(?:nil|null|None|undefined)|"
                    r"\.get\(|\bunwrap_or|\bok_or|\bdefault\b|\breturn\b|\braise\b|\bthrow\b|\berr\s*!=", re.I)
FETCH = re.compile(r"\b(?:fetch|axios|request|query|select|find\w*|get\w*|load\w*|read\w*|lookup|retrieve|objects|session|db|repo\w*|"
                   r"client|api|http|SELECT|exec\w*|first|one|scalar|filter|where)\b", re.I)
KEEP_NAMES = {"main", "default", "render", "new", "fmt", "from", "into", "handler", "setup", "teardown", "constructor", "run", "call",
              "handle", "middleware", "loader", "action", "meta", "GET", "POST", "PUT", "DELETE", "PATCH", "init", "__init__", "__call__",
              "dispatch", "process", "execute", "invoke", "apply", "visit", "serialize", "deserialize", "validate", "clean", "save",
              "get_queryset", "get_context_data", "form_valid", "perform_create", "perform_update", "to_representation", "ServeHTTP"}
HOOK_NAME = re.compile(r"^(visit_|handle_|do_|on_|use[A-Z]|test|setUp|tearDown|__\w+__$|get_\w+_display$|clean_|validate_)")
SELF = {"self", "cls", "&self", "&mut self", "mut self", "this"}

SECTION = """Part {n}: code this change adds that is not needed. This part is a short review of a shortlist, not a search: CodeCop read the shortlist below from the code by text (no model). Go through it item by item, then look for the two kinds no text test finds. Only lines this change ADDED count. The kinds:
- `param`: a parameter, option or flag the change adds that no caller passes, or that every caller passes the same value. The shortlist names the ones whose call sites agree; keep one when dropping it (and the code that reads it) is safe and simpler. Its name in "name".
- `wrapper`: a function the change adds that only forwards to another, so its callers could call the other directly. Keep one only when the name adds nothing a reader needs (not a public entry point, not a named mode that reads better at the call site). Its name in "name".
- `comments`: from the added comment lines below, the ones that restate the next line or narrate the change ("new", "now", "added", "changed to", "previously", a ticket's story), and code commented out. ONE item for all of them: every such line in "at", the first in "where". Not: a comment that says why, names a unit, a format, a magic value, a workaround or a reference; docstrings that are API docs or help text; licence headers; section banners; examples of syntax.
- `dead_branch`: a defensive branch the change adds (a check, a fallback, an except or catch, a default) that cannot run given what the caller or the type guarantees. Cite the line that guarantees it in "evidence".
- `extra_fetch`: a query, request or fetch the change adds for something the caller already holds. Cite where it is held in "evidence".
Rules for this part: at most {most} items, the surest and largest first. Each cites in "where" a path:line the change added, says in "instead" the simpler alternative in one plain sentence (at most 160 characters, e.g. "drop the parameter and its branch", "call `x` directly"), and in "lines" about how many lines would go. Keep only what a reviewer would ask to remove and what is safe to remove; when unsure, leave it out (an empty list is a normal answer). Not: duplication of existing code, unused functions (CodeCop finds those), style, naming, tests, performance.

The shortlist and what CodeCop read for this part (call sites are found by name and may include a different function of the same name):
{facts}"""
REPLY = ' "unneeded": [{{"kind": "param | wrapper | dead_branch | comments | extra_fetch", "where": "path:line", "name", "at": ["path:line"], "evidence": "path:line", "instead", "lines": 0}}] (at most {most}; an empty list is a normal answer).'

WHAT = {"comments": "{n} added comment line{s} restate the code, narrate the change or are commented-out code",
        "dead_branch": "this added branch cannot run: {ev} guarantees it",
        "extra_fetch": "this fetches what the caller already holds ({ev})",
        "wrapper": "the new `{name}` only forwards to `{target}`",
        "param_none": "no caller passes `{name}` to the new `{fn}` ({k} call site{s})",
        "param_same": "every caller passes `{name}` the same value (`{value}`) to the new `{fn}` ({k} call site{s})"}
DO = {"comments": "delete them", "dead_branch": "drop the branch", "extra_fetch": "use the object it already has",
      "wrapper": "call it directly", "param": "drop the parameter and what reads it"}


# ---- facts ----------------------------------------------------------------------------------------------------------

def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _read(root: Path, rel: str) -> list[str]:
    try:
        return (Path(root) / rel).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []


def _short(t: str, n: int = TEXT) -> str:
    t = " ".join(str(t or "").split())
    return t if len(t) <= n else t[:n - 1] + "…"


def added_lines(ch: dict, root: Path | None = None) -> dict[str, set[int]]:
    """{path: added line numbers} of the change's source files (not generated, bundled, data or docs)."""
    from ... import callgraph as CG
    out: dict[str, set[int]] = {}
    for f in ch.get("files") or []:
        p = f.get("path") or ""
        if f.get("status") == "deleted" or f.get("binary") or NOT_SOURCE.search(p) or not p.endswith(CODE_EXT):
            continue
        if root is not None and CG.set_aside_reason(Path(root), p, "\n".join(_read(Path(root), p)[:40])):
            continue
        s: set[int] = set()
        for a, b in f.get("lines") or []:
            s.update(range(int(a), int(b) + 1))
        if s:
            out[p] = s
    return out


def gate(root: Path, ch: dict, st: dict) -> dict:
    """{on, lines}: on when the part is wanted ([prove] smaller and smaller_unneeded) and the change adds GATE_LINES or
    more lines to source files."""
    if not st.get("smaller", True) or not st.get("smaller_unneeded", True):
        return {"on": False, "lines": 0}
    n = sum(len(s) for s in added_lines(ch, root).values())
    return {"on": n >= GATE_LINES, "lines": n}


def _header(lines: list[str], start: int, name: str) -> tuple[str, int]:
    """(the parameter list's text, the line it closes on) of the function declared at `start`: the first "(" after its
    name, to the matching ")"."""
    chunk = lines[start - 1:start + 24]
    text = "\n".join(chunk)
    m = re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])\s*(?:=\s*)?(?:async\s+)?(?:function\s*)?(?:<[^()]*?>)?\s*\(", text)
    if not m:
        return "", start
    depth, out = 1, []
    for j in range(m.end(), len(text)):
        c = text[j]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return " ".join("".join(out).split()), start + text[:j].count("\n")
        out.append(c)
    return "", start


def split_top(text: str) -> list[str]:
    """Comma-separated parts of an argument or parameter list at depth 0 (brackets, braces, strings kept whole)."""
    parts, cur, depth, angle, q = [], [], 0, 0, ""
    i = 0
    while i < len(text):
        c = text[i]
        if q:
            cur.append(c)
            if c == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
            elif c == q:
                q = ""
        elif c in "\"'`":
            q = c
            cur.append(c)
        elif c in "([{":
            depth += 1
            cur.append(c)
        elif c in ")]}":
            depth = max(depth - 1, 0)
            cur.append(c)
        elif c == "<" and i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_$") and i + 1 < len(text) and (text[i + 1].isalpha() or text[i + 1] in "'&[({_"):
            angle += 1      # a generic type's arguments (Map<K, V>), not a comparison
            cur.append(c)
        elif c == ">" and angle and text[i - 1] not in "=-":
            angle -= 1
            cur.append(c)
        elif c == "," and depth == 0 and angle == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


IDENT = re.compile(r"[A-Za-z_$][\w$]*")


def params_of(header: str, lang: str) -> list[dict]:
    """[{name, keyed (an object's key, not a position), pos}] of a parameter list; self, cls and Rust's self left out."""
    out = []
    pos = 0
    for raw in split_top(header):
        t = raw.strip()
        if not t or t in ("*", "/", "...") or t.replace(" ", "") in SELF or t.startswith(("self:", "&self", "&mut self", "mut self")):
            continue
        if t.startswith("{") and lang in ("typescript", "javascript"):     # an options object: its keys
            inner = t[1:t.rfind("}")] if "}" in t else t[1:]
            for k in split_top(inner):
                m = IDENT.match(k.strip().lstrip("."))
                if m:
                    out.append({"name": m.group(0), "keyed": True, "pos": pos})
            pos += 1
            continue
        t = re.sub(r"^(?:\*\*?|\.\.\.|&|mut\s+|ref\s+|(?:public|private|protected|readonly|override|final|const|var|val)\s+)+", "", t)
        if lang == "java" or lang == "kotlin":
            m = re.search(r"([A-Za-z_]\w*)\s*(?:=.*)?$", re.sub(r"@\w+(\([^)]*\))?\s*", "", t))
        else:
            m = IDENT.match(t)
        if m:
            out.append({"name": m.group(1) if m.re.groups else m.group(0), "keyed": False, "pos": pos,
                        "rest": raw.strip().startswith(("*", "..."))})
        pos += 1
    return out


def call_sites(root: Path, name: str, skip: tuple[str, int, int]) -> list[dict]:
    """Lines that call `name(` in the repository's tracked and untracked files, outside the function's own lines
    (`skip`: file, first, last): [{file, line, args (None: not read whole), text}]."""
    got = _git(root, "grep", "--untracked", "-I", "-n", "-E", r"(^|[^A-Za-z0-9_$])" + re.escape(name) + r"\s*(<[^()]*>)?\s*\(", "--", ".")
    out = []
    cache: dict[str, list[str]] = {}
    for ln in got.splitlines():
        try:
            path, num, text = ln.split(":", 2)
            n = int(num)
        except ValueError:
            continue
        if path == skip[0] and skip[1] <= n <= skip[2]:
            continue
        if NOT_SOURCE.search(path) or re.search(r"(^|[^\w])(def|fn|func|function|async function)\s+" + re.escape(name) + r"\b", text):
            continue
        if re.match(r"^\s*(#|//|\*|/\*)", text):
            continue
        lines = cache.setdefault(path, _read(root, path))
        out.append({"file": path, "line": n, "text": _short(text), "args": _args_at(lines, n, name)})
        if len(out) > CALL_SITES_READ:
            break
    return out


def _args_at(lines: list[str], n: int, name: str) -> str | None:
    """The argument text of the first call of `name` on line n (to its matching ")", up to 30 lines on), or None."""
    if not 0 < n <= len(lines):
        return None
    m = re.search(r"(^|[^A-Za-z0-9_$])" + re.escape(name) + r"\s*(<[^()]*>)?\s*\(", lines[n - 1])
    if not m:
        return None
    text = lines[n - 1][m.end():] + "\n" + "\n".join(lines[n:n + 30])
    depth, q, out = 1, "", []
    i = 0
    while i < len(text):
        c = text[i]
        if q:
            if c == "\\":
                out.append(text[i:i + 2])
                i += 2
                continue
            if c == q:
                q = ""
        elif c in "\"'`":
            q = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return "".join(out)
        out.append(c)
        i += 1
    return None


def _forwards(lines: list[str], fn, header_end: int) -> str:
    """The callee's name when the function's body only forwards (one statement that is a call, returned or awaited),
    else ""."""
    body = []
    in_doc = False
    for i in range(header_end, fn.end):
        t = lines[i].strip() if i < len(lines) else ""
        if t.startswith(('"""', "'''")):
            if not (len(t) > 3 and t.endswith(('"""', "'''"))):
                in_doc = not in_doc
            continue
        if in_doc or not t or (PY_COMMENT.match(t) if fn.file.endswith(".py") else COMMENT.match(t)) or t in ("{", "}", "};", "})", ");", ")", "end"):
            continue
        body.append(t)
    if not body and 0 < header_end <= len(lines) and "=>" in lines[header_end - 1]:
        body = [lines[header_end - 1].split("=>", 1)[1].strip()]       # an arrow function's expression body
    if not body or len(body) > 2:
        return ""
    joined = " ".join(body).lstrip("{").rstrip("}").strip().rstrip(";")
    m = re.match(r"^(?:return\s+|=>\s*)?(?:await\s+|yield\s+from\s+|\(?\s*)?((?:[\w$]+(?:\??\.|::))*([\w$]+))\s*(?:<[^()]*>)?\s*\((.*)\)\s*\??;?\)?$", joined, re.S)
    if not m or m.group(2) == fn.name or m.group(2) in ("super", "print", "console", "len", "str", "int"):
        return ""
    return m.group(1)


def _parse(root: Path, rels: list[str]):
    from .change import _parse as parse
    return parse(root, rels)


def facts(root: Path, ch: dict) -> dict:
    """What the model is handed for this part, read by text: {functions: [{id, file, start, end, name, lang, params,
    exported, calls: [{file, line, text, args}], forwards}], comments: [{file, line, text}], added: {path: [lines]}}."""
    from ... import callgraph as CG
    root = Path(root)
    added = added_lines(ch, root)
    out = {"functions": [], "comments": [], "added": {k: sorted(v) for k, v in added.items()}}
    if not added:
        return out
    texts = {f: _read(root, f) for f in added}
    for f, nums in sorted(added.items()):
        ls = texts[f]
        for n in sorted(nums):
            t = ls[n - 1] if 0 < n <= len(ls) else ""
            if is_comment(f, t) and not NOT_REMOVABLE.search(t) and len(t.strip()) > 2:
                out["comments"].append({"file": f, "line": n, "text": _short(t)})
    try:
        fns, fx = _parse(root, sorted(added))
    except Exception:       # noqa: BLE001 -- no functions read: comments only
        fns, fx = [], {"entries": set(), "framework": set(), "callers": {}}
    new = []
    for fn in fns:
        if fn.module or fn.inline or fn.file not in added:
            continue
        n = fn.end - fn.start + 1
        if sum(1 for i in range(fn.start, fn.end + 1) if i in added[fn.file]) >= NEW_SHARE * n:
            new.append(fn)
    new.sort(key=lambda fn: (bool(TESTP.search(fn.file)), -(fn.end - fn.start)))
    t0 = time.monotonic()
    for fn in new[:FACT_FUNCTIONS * 2]:
        if time.monotonic() - t0 > FACT_SECONDS:
            break
        ls = texts[fn.file]
        head = ls[fn.start - 1] if 0 < fn.start <= len(ls) else ""
        htext, hend = _header(ls, fn.start, fn.name)
        row = {"id": fn.id, "file": fn.file, "start": fn.start, "end": fn.end, "name": fn.name, "lang": fn.lang, "method": bool(fn.method),
               "params": params_of(htext, fn.lang), "header": _short(" ".join(x.strip() for x in ls[fn.start - 1:hend]), 200),
               "exported": CG._exported(fn, head), "test": bool(fn.test or TESTP.search(fn.file)),
               "hook": bool(fn.id in fx.get("entries", ()) or fn.id in fx.get("framework", ())),
               "forwards": _forwards(ls, fn, hend)}
        row["calls"] = call_sites(root, fn.name, (fn.file, fn.start, fn.end)) if len(fn.name) >= 3 else []
        out["functions"].append(row)
    out["functions"] = out["functions"][:FACT_FUNCTIONS] + [f for f in out["functions"][FACT_FUNCTIONS:] if f["forwards"]]
    out["params"] = []      # the parameters whose call sites agree: none passes it, or all pass the same value
    for f in out["functions"]:
        if f["test"] or not f["calls"] or time.monotonic() - t0 > 2 * FACT_SECONDS:
            continue
        for p in f["params"]:
            got, _why = _param_item(root, {"name": p["name"]}, (f["file"], f["start"]), out)
            if got is not None:
                out["params"].append({"file": f["file"], "line": f["start"], "name": p["name"], "what": got["what"]})
    out["comments"] = out["comments"][:COMMENT_LINES * 2]
    return out


def facts_text(fx: dict) -> str:
    """The facts as the prompt shows them."""
    out = []
    fns = [f for f in fx["functions"] if not f["test"]]
    if fns:
        out.append("Functions this change adds, with the call sites found (the arguments each passes):")
        for f in fns[:FACT_FUNCTIONS]:
            k = len(f["calls"])
            out.append(f"- {f['file']}:{f['start']}-{f['end']} `{f['header']}`"
                       + (" (exported)" if f["exported"] else "") + f" · {k if k <= CALL_SITES_READ else 'over ' + str(CALL_SITES_READ)} call site{'s' if k != 1 else ''}"
                       + (":" if k else ""))
            for c in f["calls"][:CALL_SITES]:
                out.append(f"    {c['file']}:{c['line']} `{c['text']}`")
    ps = fx.get("params") or []
    if ps:
        out.append("Shortlist: parameters the call sites agree on:")
        out += [f"- {p['file']}:{p['line']} `{p['name']}`: {p['what']}" for p in ps[:12]]
    fw = [f for f in fx["functions"] if f["forwards"] and not f["test"]]
    if fw:
        out.append("Shortlist: added functions whose body only forwards to one call:")
        out += [f"- {f['file']}:{f['start']} `{f['name']}` -> `{f['forwards']}`" for f in fw[:10]]
    cm = fx["comments"]
    if cm:
        out.append(f"Shortlist: comment lines this change adds ({len(cm)}" + (f", the first {COMMENT_LINES}" if len(cm) > COMMENT_LINES else "") + "):")
        out += [f"- {c['file']}:{c['line']} `{c['text']}`" for c in cm[:COMMENT_LINES]]
    return "\n".join(out) if out else "(no added function, forwarder or comment line was read)"


def section(n: int, fx: dict) -> str:
    return SECTION.format(n=n, most=MAX, facts=facts_text(fx))


def reply(on: bool) -> str:
    return REPLY.format(most=MAX) if on else ""


# ---- verify ---------------------------------------------------------------------------------------------------------

def _cite(text) -> tuple[str, int] | None:
    from ...proofs import rules
    got = rules.cites(" ".join(str(text or "").split()))
    if not got:
        return None
    path, lines = got[0]
    path = path.lstrip("./") if not path.startswith("../") else path
    nums = re.findall(r"\d+", lines)
    if not nums or ".." in Path(path).parts or Path(path).is_absolute():
        return None
    return path, int(nums[0])


def _exists(root: Path, ref) -> str:
    """'path:line' when it names a line of a repository file, else ''."""
    got = _cite(ref)
    if not got:
        return ""
    ls = _read(root, got[0])
    return f"{got[0]}:{got[1]}" if 0 < got[1] <= len(ls) else ""


def _clean(text, n: int) -> str:
    from ...proofs import refine as RF
    t = " ".join(str(text or "").split())
    if not t or not RF.reworded_ok(t):
        return ""
    if len(t) > n:
        cut = t[:n].rsplit(" ", 1)[0]
        t = cut.rstrip(",;:") + "…"
    if len(t) > 1 and t[0].isupper() and t[1].islower():
        t = t[0].lower() + t[1:]        # it follows "what: " in the hint's line
    return t.rstrip(".")


def _lines(raw, lo: int, hi: int, default: int) -> int:
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(v, hi))


def _guarded(root: Path, f: dict, ls: list[str]) -> str:
    """Why a function's options are not ours to call unused ('' when nothing guards it): public API, a framework hook,
    a trait or interface method, a test or fixture, a name read in a config or registry or handed over as a value."""
    if "_guard" not in f:       # once per function (each of its parameters asks)
        f["_guard"] = _guard(root, f, ls)
    return f["_guard"]


def _guard(root: Path, f: dict, ls: list[str]) -> str:
    from .finders import _rust_trait_method
    head = ls[f["start"] - 1] if 0 < f["start"] <= len(ls) else ""
    if f["test"]:
        return "a test or fixture"
    if f["hook"] or f["name"] in KEEP_NAMES or HOOK_NAME.match(f["name"]) or _decorated(ls, f["start"], head):
        return "a framework hook"
    if f["lang"] == "rust" and _rust_trait_method(ls, f["start"], head):
        return "a trait method"
    if f["method"] and _defined_elsewhere(root, f):
        return "an interface method (defined elsewhere too)"
    if f["exported"] and not f["calls"]:
        return "public API (exported, no caller here)"
    if len(f["calls"]) > CALL_SITES_READ:
        return "too many call sites to read"
    if _named_as_value(root, f):
        return "named in a config or registry, or handed over as a value"
    return ""


PLAIN_DECORATOR = re.compile(r"^@(classmethod|staticmethod|property|cached_property|functools\.\w+|wraps\b|lru_cache|cache\b|"
                             r"transaction\.atomic|staticmethod|typing\.final|final\b)")


def _decorated(ls: list[str], start: int, head: str) -> bool:
    """A decorator or attribute that registers the function with something (a route, a task, a fixture, a trait):
    the language's own (`@classmethod`, `@property`, `#[inline]`) do not count; `export default` does."""
    i = start - 2
    while i >= 0 and (ls[i].strip().startswith(("@", "#[", "///", "//", "#")) or not ls[i].strip()):
        t = ls[i].strip()
        if t.startswith("@") and not PLAIN_DECORATOR.match(t):
            return True
        if t.startswith("#[") and not t.startswith(("#[allow", "#[inline", "#[must_use", "#[doc", "#[cfg", "#[instrument", "#[tracing")):
            return True
        i -= 1
    return head.lstrip().startswith("@") and not PLAIN_DECORATOR.match(head.lstrip()) or bool(re.search(r"export\s+default|module\.exports", head))


def _defined_elsewhere(root: Path, f: dict) -> bool:
    got = _git(root, "grep", "--untracked", "-I", "-c", "-E",
               r"(def|fn|func|function)\s+(\([^)]*\)\s*)?" + re.escape(f["name"]) + r"\b|^\s*(async\s+)?(public\s+|private\s+|protected\s+|static\s+)*"
               + re.escape(f["name"]) + r"\s*\([^)]*\)\s*(:[^{]*)?\{", "--", ".")
    return sum(int(x.rsplit(":", 1)[-1]) for x in got.splitlines() if x.rsplit(":", 1)[-1].isdigit()) > 1


DISTINCT = re.compile(r"_|[a-z][A-Z]")      # snake_case or camelCase: a name, not a common word


def _named_as_value(root: Path, f: dict) -> bool:
    """The name appears where it is not called and not declared: a config or data file, or a source line that hands it
    over (a registry, a callback, a route table)."""
    if not DISTINCT.search(f["name"]):
        return False        # one plain word (`hints`, `run`): a local of the same name reads the same; the call sites decide
    got = _git(root, "grep", "--untracked", "-I", "-n", "-w", "-F", "-e", f["name"], "--", ".")
    for ln in got.splitlines():
        try:
            path, num, text = ln.split(":", 2)
        except ValueError:
            continue
        if path == f["file"] and f["start"] <= int(num or 0) <= f["end"]:
            continue
        if path.endswith(CONFIG_EXT) or path.endswith((".html", ".j2", ".jinja", ".vue", ".svelte")):
            return True
        if NOT_SOURCE.search(path) or re.match(r"^\s*(#|//|\*|/\*)", text):
            continue
        bare = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`[^`]*`", '""', text)     # string literals out: a key is not the function
        for m in re.finditer(r"(?<![\w$])" + re.escape(f["name"]) + r"(?![\w$])", bare):
            after, before = bare[m.end():].lstrip(), bare[:m.start()].rstrip()
            if before.endswith(".") and not f["method"]:
                continue        # an attribute of something else (`doc.hints`), not the function handed over
            if after.startswith(("[", ".")):
                continue        # a value of the same name indexed or read, not the function
            if after.startswith(("(", "<")) or re.search(r"(def|fn|func|function|class|import|from|use|export|const|let|var|type|interface)\s*$", before) \
                    or before.endswith(("def", "fn", "func", "function")) or re.match(r"^\s*(import|from|use|export\s*\{|\})", text):
                continue
            if before.endswith((".", "::", "->")) and after.startswith(("(", "<")):
                continue
            if after.startswith(("=", ":")) and not after.startswith(("==", "::")):
                continue        # a keyword argument or field of the same name
            if re.search(r"(^|[=(,\[{:]|=>|\breturn|\byield|\bawait)$", before) and (not after or after[0] in ",)]};"):
                return True     # handed over in code (a registry, a callback, a table); prose in a docstring is not
    return False


def _callers_unknown(root: Path, where: tuple[str, int], fx: dict) -> str:
    """Why the callers' guarantee cannot settle a branch in the function the change adds around `where` ('' when it
    can, or when the line is in a function the change only edited): a trait or interface method, a hook, public API."""
    f = next((x for x in fx["functions"] if x["file"] == where[0] and x["start"] <= where[1] <= x["end"]), None)
    return _guarded(root, f, _read(root, f["file"])) if f is not None else ""


def _param_item(root: Path, a: dict, where: tuple[str, int], fx: dict) -> tuple[dict | None, str]:
    name = str(a.get("name") or "").strip().strip("`").split("=")[0].split(":")[0].strip().lstrip("*.")
    f = next((x for x in fx["functions"] if x["file"] == where[0] and x["start"] <= where[1] <= x["end"]), None)
    if f is None:
        return None, "the cited line is not in a function the change adds"
    p = next((x for x in f["params"] if x["name"] == name), None)
    if p is None or p.get("rest"):
        return None, "not a parameter of that function"
    ls = _read(root, f["file"])
    why = _guarded(root, f, ls)
    if why:
        return None, why
    if not f["calls"]:
        return None, "no call site found (an unused function is another hint)"
    values = []
    for c in f["calls"]:
        args = c["args"]
        if args is None:
            return None, "a call site that could not be read whole"
        if re.search(r"(^|[,(\s])(\*\*?|\.\.\.)[\w$({\[]", args):
            return None, "a call site with a spread argument"
        parts = split_top(args.strip())
        kw = [x for x in parts if re.match(r"^\s*" + re.escape(name) + r"\s*[=:](?!=)", x)]
        if p["keyed"]:
            if p["pos"] >= len(parts):
                values.append(None)
                continue
            arg = parts[p["pos"]].strip()
            if not arg.startswith("{"):
                return None, "a call site passes an object CodeCop cannot read"
            inner = split_top(arg.strip("{} \n"))
            hit = [x for x in inner if re.match(r"^\s*" + re.escape(name) + r"\s*(:|,|$)", x) or x.strip() == name]
            values.append(hit[0].split(":", 1)[-1].strip() if hit else None)
            continue
        if kw:
            values.append(re.split(r"[=:]", kw[0], maxsplit=1)[1].strip())
        elif p["pos"] < len([x for x in parts if not re.match(r"^\s*[A-Za-z_]\w*\s*=(?!=)", x)]):
            values.append(parts[p["pos"]].strip())
        else:
            values.append(None)
    k = len(f["calls"])
    if all(v is None for v in values):
        what = WHAT["param_none"].format(name=name, fn=f["name"], k=k, s="s" if k != 1 else "")
    elif all(v is not None for v in values) and len(set(values)) == 1 and k >= 2 and len(values[0]) <= 40 and \
            re.match(r"""^(-?\d[\d._]*|True|False|true|false|None|null|nil|undefined|"[^"]*"|'[^']*'|[A-Z_][A-Z0-9_.]*)$""", values[0]):
        what = WHAT["param_same"].format(name=name, fn=f["name"], k=k, s="s" if k != 1 else "", value=values[0])
    else:
        return None, "a call site passes it"
    return {"name": name, "what": what, "fn": f}, ""


def verify(root: Path, ch: dict, raw, fx: dict) -> tuple[list[dict], dict]:
    """(hints, dropped: {reason: count}) from the pass's `unneeded` answer, read strictly (the module's doc)."""
    root = Path(root)
    added = {k: set(v) for k, v in (fx.get("added") or {}).items()}
    comment_at = {(c["file"], c["line"]) for c in fx.get("comments") or []}
    out, dropped, kinds_seen = [], {}, set()

    def drop(why: str):
        dropped[why] = dropped.get(why, 0) + 1
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            continue
        kind = str(a.get("kind") or "").strip().lower()
        where = _cite(a.get("where"))
        if kind not in KINDS:
            drop("not one of the kinds")
            continue
        if kind == "comments" and kind in kinds_seen:
            drop("comments are one item")
            continue
        if where is None or where[1] not in added.get(where[0], ()):
            drop("the cited line is not a line the change added")
            continue
        ls = _read(root, where[0])
        anchor = " ".join(ls[where[1] - 1].split()) if 0 < where[1] <= len(ls) else ""
        instead = _clean(a.get("instead"), INSTEAD)
        hint = {"kind": "unneeded", "sub": kind, "file": where[0], "line": where[1], "anchor": anchor, "name": "", "by": "model"}
        if kind == "comments":
            ats = [where] + [c for c in (_cite(x) for x in (a.get("at") or [] if isinstance(a.get("at"), list) else [])) if c]
            good = sorted({c for c in ats if c in comment_at})
            if not good:
                drop("not an added comment line")
                continue
            n = len(good)
            first = good[0]
            hint.update(file=first[0], line=first[1], anchor=" ".join(_read(root, first[0])[first[1] - 1].split()),
                        lines=n, at=[f"{p}:{x}" for p, x in good][:40],
                        what=WHAT["comments"].format(n=n, s="s" if n != 1 else ""), do=DO["comments"])
            if len({p for p, _x in good}) > 1:
                hint["what"] += f" ({len({p for p, _x in good})} files)"
        elif kind == "param":
            got, why = _param_item(root, a, where, fx)
            if got is None:
                drop(why)
                continue
            f = got["fn"]
            hint.update(name=got["name"], what=got["what"], do=instead or DO["param"],
                        lines=_lines(a.get("lines"), 1, max(2, (f["end"] - f["start"] + 1) // 2), 2))
        elif kind == "wrapper":
            f = next((x for x in fx["functions"] if x["file"] == where[0] and x["start"] <= where[1] <= x["end"] and x["forwards"]), None)
            if f is None:
                drop("not a function the change adds that only forwards")
                continue
            why = _guard(root, {**f, "calls": f["calls"] or [{}]}, _read(root, f["file"]))
            if why:
                drop(why)
                continue
            n = f["end"] - f["start"] + 1
            hint.update(line=f["start"], end=f["end"], name=f["name"], anchor=" ".join(_read(root, f["file"])[f["start"] - 1].split()),
                        what=WHAT["wrapper"].format(name=f["name"], target=f["forwards"]), do=instead or DO["wrapper"], lines=n)
        elif kind == "dead_branch":
            ev = _exists(root, a.get("evidence"))
            if not ev or ev == f"{where[0]}:{where[1]}":
                drop("no guarantee cited")
                continue
            near = [" ".join(ls[i - 1].split()) for i in (where[1] - 1, where[1], where[1] + 1) if i in added.get(where[0], ()) and 0 < i <= len(ls)]
            if not any(BRANCH.search(t) for t in near):
                drop("the cited line is not a branch")
                continue
            why = _callers_unknown(root, where, fx)
            if why:
                drop(why)
                continue
            hint.update(what=WHAT["dead_branch"].format(ev=ev), do=instead or DO["dead_branch"], lines=_lines(a.get("lines"), 1, 20, 3), evidence=ev)
        else:   # extra_fetch
            ev = _exists(root, a.get("evidence"))
            if not ev or ev == f"{where[0]}:{where[1]}":
                drop("no holder cited")
                continue
            if not FETCH.search(anchor):
                drop("the cited line is not a fetch")
                continue
            hint.update(what=WHAT["extra_fetch"].format(ev=ev), do=instead or DO["extra_fetch"], lines=_lines(a.get("lines"), 1, 12, 2), evidence=ev)
        hint["id"] = hint_id(hint)
        if any(h["id"] == hint["id"] or (h["file"], h["line"]) == (hint["file"], hint["line"]) for h in out):
            drop("the same place twice")
            continue
        kinds_seen.add(kind)
        out.append(hint)
        if len(out) >= MAX:
            break
    return out, dropped


def hint_id(h: dict) -> str:
    """A hint's id: its kind, file and what it is about (a name, or the cited line's text), never the line number, so a
    decline holds while lines above it move."""
    import hashlib
    key = "\x1f".join(str(x) for x in (h.get("kind"), h.get("sub") or "", h.get("file"), h.get("name") or h.get("anchor") or ""))
    return "cs_" + hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:10]


def still_there(root: Path, h: dict) -> dict | None:
    """The hint with its line found again (its line's text near where it was), or None when the code it cites is gone."""
    ls = _read(root, h["file"])
    anchor = h.get("anchor") or ""
    if not ls or not anchor:
        return None
    line = int(h.get("line") or 0)
    if 0 < line <= len(ls) and " ".join(ls[line - 1].split()) == anchor:
        return h
    hits = [i + 1 for i, t in enumerate(ls) if " ".join(t.split()) == anchor]
    if not hits:
        return None
    n = min(hits, key=lambda x: abs(x - line))
    d = n - line
    return {**h, "line": n, **({"end": h["end"] + d} if h.get("end") else {})}


# ---- the part as listed: the hints, what was declined, what was taken -------------------------------------------------

PART_MAX = 5        # the "Could be smaller" part's own cap (change.MAX)


def _book(root: Path, base: str) -> tuple[dict, dict]:
    """(the pick cache, its `smaller` book for this base: {seen: {id: {lines, kind}}, declined: {id: because}}). The book
    lives in the change's pick record (refine.CACHE), so it goes when the base moves, like the pick."""
    from ...proofs import refine as RF
    doc = RF._cache_load(root)
    p = doc.get("pick") if isinstance(doc.get("pick"), dict) and doc["pick"].get("base") == base else None
    book = (p or {}).get("smaller") if isinstance((p or {}).get("smaller"), dict) else {}
    return doc, {"seen": dict(book.get("seen") or {}), "declined": dict(book.get("declined") or {})}


def _save_book(root: Path, base: str, book: dict) -> None:
    from ...proofs import refine as RF
    doc = RF._cache_load(root)
    p = doc.get("pick") if isinstance(doc.get("pick"), dict) and doc["pick"].get("base") == base else RF._fresh_pick(base)
    p["smaller"] = book
    doc = {k: v for k, v in doc.items() if k not in ("entries", "latest")}
    doc["pick"] = p
    RF._cache_save(root, doc)


def finish(root: Path, base: str, sec: dict, model_items: list[dict] | None, remember: bool = True) -> dict:
    """The change's "Could be smaller" part as listed: the mechanical hints (`sec`, change.hints, uncapped) and the
    pass's items whose cited line is still there, each with its id; declined ones left out; at most MAX of the pass's,
    PART_MAX in all, the largest first; `lines` their sum. `count`: {shown, taken, lines_removed, declined} over every
    hint listed for this base, when one was taken (listed once, gone now); its words in `count_line`."""
    root = Path(root)
    mech = [{**h, "id": h.get("id") or hint_id(h)} for h in sec.get("hints") or []]
    model = [x for x in (still_there(root, h) for h in model_items or []) if x is not None]
    _doc, book = _book(root, base)
    declined = book["declined"]
    now = {h["id"] for h in mech + model}
    mech = [h for h in mech if h["id"] not in declined]
    model = [h for h in model if h["id"] not in declined][:MAX]
    every = sorted(mech + model, key=lambda h: -int(h.get("lines") or 0))
    seen_at, kept = set(), []
    for h in every:
        if (h["file"], h["line"]) in seen_at:
            continue
        seen_at.add((h["file"], h["line"]))
        kept.append(h)
    kept = kept[:PART_MAX]
    out = {k: v for k, v in sec.items() if k not in ("hints", "lines")}
    out.update(hints=kept, lines=sum(int(h.get("lines") or 0) for h in kept))
    if model_items:
        out["model_items"] = len(model)
    seen = book["seen"]
    changed = False
    for h in kept:
        if h["id"] not in seen:
            seen[h["id"]] = {"lines": int(h.get("lines") or 0), "kind": h.get("sub") or h.get("kind")}
            changed = True
    taken = [i for i in seen if i not in now and i not in declined]
    if taken:
        out["count"] = {"shown": len(seen), "taken": len(taken), "lines_removed": sum(int(seen[i].get("lines") or 0) for i in taken),
                        "declined": sum(1 for i in seen if i in declined)}
        out["count_line"] = count_line(out["count"])
    if changed and remember and base:
        _save_book(root, base, {"seen": seen, "declined": declined})
    return out


def count_line(c: dict | None) -> str:
    """"Could be smaller: 3 hints, 2 taken, about 31 lines removed" ('' until one was taken)."""
    c = c or {}
    if not c.get("taken"):
        return ""
    n, k, L = int(c.get("shown") or 0), int(c["taken"]), int(c.get("lines_removed") or 0)
    return (f"Could be smaller: {n} hint{'s' if n != 1 else ''}, {k} taken"
            + (f", about {L} line{'s' if L != 1 else ''} removed" if L else "")
            + (f", {c['declined']} declined" if c.get("declined") else ""))


def decline(root: Path, ref: str, because: str, base=None, head=None) -> dict:
    """The agent's skip of a hint (`prove {item: "cs_…", skip: "<why>"}`): kept in the change's pick record, so the hint
    does not come back for the same lines. Refused when the change does not list that hint or no reason is given."""
    from ...proofs import _list
    from ...proofs.run import ProveError
    why = " ".join(str(because or "").split())[:300]
    if not why:
        raise ProveError("a hint is declined with the reason: prove {item, skip: \"<why>\"}")
    doc = _list(Path(root), base, head)[0]
    sec = doc.get("smaller") or {}
    h = next((x for x in sec.get("hints") or [] if x.get("id") == ref or (len(ref) >= 6 and str(x.get("id") or "").startswith(ref))), None)
    if h is None:
        raise ProveError(f"no hint `{ref}` in this change's \"Could be smaller\" part"
                         + (": it lists " + ", ".join(x["id"] for x in sec.get("hints") or []) if sec.get("hints") else ""))
    base = doc["change"]["base"]
    _doc, book = _book(Path(root), base)
    book["declined"][h["id"]] = why
    book["seen"].setdefault(h["id"], {"lines": int(h.get("lines") or 0), "kind": h.get("sub") or h.get("kind")})
    _save_book(Path(root), base, book)
    item = {"id": h["id"], "kind": "smaller", "where": f"{h['file']}:{h['line']}", "what": f"{h['what']}: {h['do']}", "must_show": [],
            "words": "Declined", "proof": []}
    return {"item": item, "recorded": [], "cannot": [],
            "answer": f"Declined: {h['file']}:{h['line']}: {h['what']} ({why}). It does not come back for these lines."}
