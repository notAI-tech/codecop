"""Questions on a change: "this function gives a different result for some inputs. Was that intended?"

For a pull request (`codecop ci questions`, before `codecop ci compare`, which shows what it stored): every Python
function whose body changed while its signature did not, and that lift.py can lift on both sides, is run as it was and as
it is in the exec container (exec.py: no network, nothing mounted) on inputs made by diffinputs.py, and the outputs are
compared with the same-output rule (exec_harness/equal.py).

The rules, all of them about what may be said:

  - a difference is a question on the pull request. It is never a finding, a failure or a fix, and it never touches
    `--fail-on`.
  - no difference found is never stated anywhere: the inputs are generated, and "the same on N inputs" was wrong too
    often to be worth a line. The function is simply not mentioned.
  - a version that does not give the same output twice for one input: nothing is said.
  - differences that are only an error on inputs of a type nothing declares: dropped.
  - a function the pull request names (title, description, a commit message, or `--intended NAME`) is not asked about:
    the author already said it changes.
  - asked only when the pull request says it does not change behaviour (NO_CHANGE_WORDS in its title, description or a
    commit message; `[ci] questions_when = "always"` asks on every one): a feature or a fix is meant to differ.
  - at most `[ci] questions_asked` (3) on one pull request, the shortest differing inputs first and a changed value
    before an error whose message changed; the rest are counted in one line and listed by `codecop ci questions`.

Out of this slice: methods, async functions and generators, functions whose signature changed or that moved, the
repository's own tests. Fork pull requests run nothing (the exec level is `replay` there).

`<out>/change_questions.json`: {schema_version, base, head, counts, questions: [...], functions: [...]}; `functions` is the
record of what was looked at (state per function), kept for the run and never shown as a result.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

FILE = "change_questions.json"
DEFAULTS = {"questions": True, "questions_max_functions": 300, "questions_max_inputs": 20000, "questions_examples": 3,
            "questions_text_chars": 160, "questions_max_shown": 10, "questions_packed_kb": 400,
            "questions_when": "no_change", "questions_words": [], "questions_asked": 3}
QUESTION = "This change gives a different result for some inputs. Was that intended?"
# What a pull request that is not meant to change behaviour says of itself. A word also matches with an ending
# (refactored, renames); `[ci] questions_words` adds more. `chore:` and `style:` count as a prefix of a line only.
NO_CHANGE_WORDS = ("refactor", "cleanup", "clean up", "clean-up", "rename", "renaming", "restructure", "restructuring", "simplify",
                   "simplified", "simplifies", "simplifying", "tidy", "tidied", "tidying", "no behaviour change", "no behavior change",
                   "no behavioural change", "no behavioral change", "no functional change")
NO_CHANGE_PREFIXES = ("chore", "style")


def settings_of(ci: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (ci or {}).items():
        if k == "questions_when":
            out[k] = "always" if str(v).strip().lower() == "always" else "no_change"
        elif k == "questions_words":
            out[k] = [str(w) for w in v if str(w).strip()] if isinstance(v, list) else []
        elif k in out and isinstance(v, type(out[k])) and (isinstance(v, bool) or v > 0):
            out[k] = v
    return out


# --- which functions changed -----------------------------------------------------------------------------------------------

def _functions(src: str) -> tuple[dict, dict]:
    """({name: node} of the top-level functions, {qualified name: node} of the methods) of one file's text."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return {}, {}
    top = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    methods = {f"{c.name}.{n.name}": n for c in tree.body if isinstance(c, ast.ClassDef) for n in c.body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return top, methods


def _body(f) -> str:
    body = f.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    return "\n".join(ast.dump(b) for b in body)


def _signature(f) -> str:
    return ast.dump(f.args) + "|" + (ast.dump(f.returns) if f.returns else "") + "|" + "|".join(ast.dump(d) for d in f.decorator_list)


def _not_in_slice(f) -> str:
    if isinstance(f, ast.AsyncFunctionDef):
        return "async"
    for n in ast.walk(f):
        if isinstance(n, (ast.Yield, ast.YieldFrom)):
            return "generator"
        if isinstance(n, (ast.Global, ast.Nonlocal)):
            return "global_state"
    if f.args.vararg or f.args.kwarg:
        return "variadic"
    return ""


def changed_functions(old_src: str | None, new_src: str) -> list[dict]:
    """[{name, line, why}] for one file: functions present on both sides with the same signature and another body. `why`
    is '' for a top-level function of this slice, else why it is not looked at."""
    if old_src is None:
        return []
    (old_top, old_m), (new_top, new_m) = _functions(old_src), _functions(new_src)
    out = []
    for name, f in new_top.items():
        o = old_top.get(name)
        if o is not None and type(o) is type(f) and _signature(o) == _signature(f) and _body(o) != _body(f):
            out.append({"name": name, "line": f.lineno, "why": _not_in_slice(f)})
    for name, f in new_m.items():
        o = old_m.get(name)
        if o is not None and type(o) is type(f) and _signature(o) == _signature(f) and _body(o) != _body(f):
            out.append({"name": name, "line": f.lineno, "why": "method"})
    return sorted(out, key=lambda x: x["line"])


# --- one function ------------------------------------------------------------------------------------------------------------

def show(value, cap: int) -> str:
    """A value as Python writes it, cut for a table cell; a long text says how long it is."""
    if isinstance(value, str) and len(value) > cap:
        same = len(set(value)) == 1
        head = repr(value[:1]) + f" * {len(value):,}" if same else repr(value[: max(cap // 2, 8)]) + f"… ({len(value):,} characters)"
        return head
    text = repr(value)
    if len(text) <= cap:
        return text
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k!r}: {show(v, max(cap // 2, 24))}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(show(v, max(cap // 2, 24)) for v in value) + "]"
    return text[:cap] + "…"


def _args_text(params: list[dict], args: list, cap: int) -> str:
    if len(params) == 1:
        return show(args[0], cap)
    return ", ".join(f"{p['name']}={show(a, cap)}" for p, a in zip(params, args))


def _packed(plan: dict) -> int:
    return len(gzip.compress(json.dumps(plan).encode(), compresslevel=6)) * 4 // 3


def check_function(ex, base_root: Path, head_root: Path, file: str, name: str, st: dict) -> dict:
    """{state: differs | no_difference_found | not_checked, code?, why?, inputs?, differed?, examples?, lifted?}."""
    from . import diffinputs
    from .lift import lift
    sides = {}
    for tag, root in (("old", base_root), ("new", head_root)):
        r = lift(root, file, [name], helper=name, max_lines=int(ex.st["lift_max_lines"]), max_depth=int(ex.st["lift_max_depth"]))
        if "cannot" in r:
            return {"state": "not_checked", "code": "cannot_lift", "why": f"{tag}: {r['cannot']} {r.get('why') or ''}".strip()[:100]}
        sides[tag] = r
    plan = diffinputs.plan(sides["old"]["code"], sides["new"]["code"], name,
                           {"max_inputs": st["questions_max_inputs"]})
    if plan.get("cannot"):
        return {"state": "not_checked", "code": plan["cannot"], "why": plan.get("why") or ""}
    plan.update(examples=int(st["questions_examples"]), text_chars=int(st["questions_text_chars"]))
    while len(plan["inputs"]) > 50 and _packed(plan) > int(st["questions_packed_kb"]) << 10:
        plan["inputs"] = plan["inputs"][: len(plan["inputs"]) * 3 // 4]
    lifted = {"old_lines": sides["old"]["lines"], "new_lines": sides["new"]["lines"],
              "files": sorted(set(sides["old"]["spans"]) | set(sides["new"]["spans"]))}
    r = ex.run(op="diff_pair", plan=plan, snippet=sides["new"]["code"], extra_files={"codecop_snippet_old.py": sides["old"]["code"]},
               imports=sorted(set(sides["old"]["imports"]) | set(sides["new"]["imports"])), proof_level="snippet",
               purpose="exec", ref=f"{file}:{name}", finding="question")
    if not r.get("ok"):
        return {"state": "not_checked", "code": r.get("code") or r.get("reason") or "other", "why": r.get("exc") or r.get("reason") or "",
                "lifted": lifted}
    data = (r.get("result") or {}).get("data") or {}
    n, differed = int(data.get("compared") or 0), int(data.get("differed") or 0)
    out = {"inputs": n, "differed": differed, "dropped": int(data.get("dropped") or 0), "lifted": lifted,
           "ran": {"sha256": (r.get("ran") or {}).get("sha256"), "old_sha256": hashlib.sha256(sides["old"]["code"].encode()).hexdigest(),
                   "image": (r.get("ran") or {}).get("image"), "libs": (r.get("ran") or {}).get("libs") or {}}}
    if not differed:
        return {"state": "no_difference_found", **out}
    cap = int(st["questions_text_chars"])
    examples = []
    for e in data.get("examples") or []:
        i = int(e.get("i") or 0)
        if not 0 <= i < len(plan["inputs"]):
            continue
        examples.append({"input": _args_text(plan["params"], plan["inputs"][i]["a"], cap),
                         "old": str((e.get("old") or {}).get("text") or ""), "new": str((e.get("new") or {}).get("text") or ""),
                         "old_raised": bool(e.get("old_raised")), "new_raised": bool(e.get("new_raised")),
                         "old_chars": int(e.get("old_chars") or 0), "new_chars": int(e.get("new_chars") or 0)})
    return {"state": "differs", "errors_only": bool(data.get("errors_only")), "examples": examples, **out}


# --- a change ------------------------------------------------------------------------------------------------------------------

def check_trees(base_root: Path, head_root: Path, files: list[str], out_dir: Path, settings: dict | None = None,
                progress=None) -> dict:
    """The questions of a change given as two trees and the files that differ. Runs only in the exec container."""
    from .discover.base import is_test_path, read_text
    from .exec import Exec
    st = settings_of(settings)
    work = Path(out_dir) / "questions"
    ex = Exec(Path(head_root), work)
    functions, questions = [], []
    todo = []
    for file in sorted(files):
        if not file.endswith(".py") or is_test_path(file):
            continue
        new_src = read_text(Path(head_root) / file)
        old_src = read_text(Path(base_root) / file) if (Path(base_root) / file).is_file() else None
        if new_src is None:
            continue
        for fn in changed_functions(old_src, new_src):
            todo.append((file, fn))
    for n, (file, fn) in enumerate(todo):
        rec = {"file": file, "function": fn["name"], "line": fn["line"]}
        if fn["why"]:
            rec.update(state="not_checked", code="not_in_slice", why=fn["why"])
        elif n >= int(st["questions_max_functions"]):
            rec.update(state="not_checked", code="over_limit", why="questions_max_functions")
        else:
            try:
                rec.update(check_function(ex, Path(base_root), Path(head_root), file, fn["name"], st))
            except Exception as e:      # noqa: BLE001 -- one function's trouble is not the pull request's
                rec.update(state="not_checked", code="other", why=type(e).__name__)
            if progress:
                progress(rec)
        functions.append(rec)
        if rec["state"] == "differs":
            qid = "q-" + hashlib.sha256(f"{file}:{fn['name']}".encode()).hexdigest()[:10]
            questions.append({"id": qid, "kind": "different_result", "question": QUESTION, "file": file, "line": fn["line"],
                              "function": fn["name"], "inputs": rec["inputs"], "differed": rec["differed"],
                              "errors_only": rec.get("errors_only", False), "examples": rec["examples"], "ran": rec.get("ran")})
    by = {}
    for r in functions:
        by[r["state"]] = by.get(r["state"], 0) + 1
    lifted = sum(1 for r in functions if r.get("lifted"))
    return {"schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "exec_level": ex.level,
            "counts": {"changed": len(functions), "lifted": lifted, "ran": sum(1 for r in functions if "inputs" in r),
                       "differs": by.get("differs", 0)},
            "questions": questions, "functions": functions}


def _export(root: Path, base: str, dest: Path) -> bool:
    """The Python files of the tree at `base` (as seen from root) into dest: data, read by the syntax tree only."""
    try:
        proc = subprocess.run(["git", "archive", "--format=tar", base, "--", "."], cwd=str(root), capture_output=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    try:
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
            for m in tf:
                if not m.isfile() or not m.name.endswith(".py") or m.name.startswith("/") or ".." in m.name.split("/"):
                    continue
                p = dest / m.name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(tf.extractfile(m).read())
    except (tarfile.TarError, OSError):
        return False
    return True


def run(root: Path, out_dir: Path, ref: str, settings: dict | None = None, progress=None) -> dict:
    """Check the change between the merge base with `ref` and the working tree; writes <out>/change_questions.json."""
    from . import changed
    root = Path(root).resolve()
    base, files = changed.changed_lines(root, ref)
    py = [f for f in files if f.endswith(".py")]
    head = ""
    try:
        head = changed._git(root, "rev-parse", "HEAD").strip()
    except changed.ChangedError:
        pass
    doc = None
    if py and settings_of(settings)["questions"]:
        with tempfile.TemporaryDirectory(prefix="codecop-base-") as tmp:
            if _export(root, base, Path(tmp)):
                doc = check_trees(Path(tmp), root, py, out_dir, settings, progress)
    if doc is None:
        doc = {"schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "counts": {"changed": 0, "lifted": 0, "ran": 0, "differs": 0}, "questions": [], "functions": []}
    doc.update(base=base, head=head, ref=ref)
    try:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    except OSError:
        pass
    return doc


def load(out_dir: Path, head: str = "") -> dict | None:
    """The questions a run stored, when they are about this head commit."""
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or (head and doc.get("head") and doc["head"] != head):
        return None
    return doc


# --- when to ask ---------------------------------------------------------------------------------------------------------------

def change_text(root: Path, base: str) -> str:
    """What the author wrote about the change: the commit messages since the base, and the pull request's title and
    description where the environment gives them (a GitHub Actions event file, CODECOP_PR_TITLE / CODECOP_PR_BODY)."""
    parts = [os.environ.get("CODECOP_PR_TITLE") or "", os.environ.get("CODECOP_PR_BODY") or ""]
    path = os.environ.get("GITHUB_EVENT_PATH")
    if path:
        try:
            pr = json.loads(Path(path).read_text()).get("pull_request") or {}
            parts += [str(pr.get("title") or ""), str(pr.get("body") or "")]
        except (OSError, ValueError, AttributeError):
            pass
    if base:
        try:
            from . import changed
            parts.append(changed._git(Path(root), "log", "--format=%B", f"{base}..HEAD"))
        except Exception:       # noqa: BLE001
            pass
    return "\n".join(p for p in parts if p)


def named(function: str, text: str) -> bool:
    name = function.rsplit(".", 1)[-1]
    return bool(name) and re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text or "") is not None


def says_no_change(text: str, more_words: list[str] | None = None) -> bool:
    """Whether what the author wrote says the change keeps behaviour."""
    text = re.sub(r"\[ \][^\n\[]*", "", text or "")      # an unticked box of a template ("- [ ] refactor") says nothing
    for w in (*NO_CHANGE_WORDS, *(more_words or [])):
        body = r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s-]+", w.strip()) if part)
        if body and re.search(r"(?<![A-Za-z0-9_])" + body + r"(?:s|d|ed|ing)?(?![A-Za-z0-9_])", text, re.I):
            return True
    return re.search(r"^\s*(?:" + "|".join(NO_CHANGE_PREFIXES) + r")(?:\([^)\n]*\))?!?:", text, re.I | re.M) is not None


def _first(q: dict) -> tuple:
    """Which questions are asked first: a value that changed, then a value against an error, then two errors; within
    that, the shortest differing input."""
    ex = [e for e in q.get("examples") or [] if isinstance(e, dict)]
    kind = min((int(bool(e.get("old_raised"))) + int(bool(e.get("new_raised"))) for e in ex), default=2)
    return kind, min((len(str(e.get("input") or "")) for e in ex), default=1 << 30)


def to_ask(doc: dict | None, text: str = "", intended: list[str] | None = None, settings: dict | None = None,
           listing: bool = False) -> tuple[list[dict], list[dict]]:
    """(the questions to ask, the ones not asked with why): a function the change names, or one marked intended, is not
    asked about; nothing is asked on a change that does not say it keeps behaviour; past `questions_asked` the rest are
    `more_than_asked`. `listing` (`codecop ci questions`): every difference, whatever the change says of itself."""
    st = settings_of(settings)
    ask, quiet = [], []
    marked = {str(x).strip() for x in intended or [] if str(x).strip()}
    for q in (doc or {}).get("questions") or []:
        fn = str(q.get("function") or "")
        if fn in marked or fn.rsplit(".", 1)[-1] in marked:
            quiet.append({"function": fn, "file": q.get("file"), "why": "intended"})
        elif named(fn, text):
            quiet.append({"function": fn, "file": q.get("file"), "why": "named_in_change"})
        else:
            ask.append(q)
    if listing:
        return ask, quiet
    if st["questions_when"] != "always" and not says_no_change(text, st["questions_words"]):
        return [], quiet + [{"function": q.get("function"), "file": q.get("file"), "why": "change_not_described_as_same_behaviour"}
                            for q in ask]
    ask = sorted(ask, key=_first)
    cap = int(st["questions_asked"])
    return ask[:cap], quiet + [{"function": q.get("function"), "file": q.get("file"), "why": "more_than_asked"} for q in ask[cap:]]


# --- the comment ---------------------------------------------------------------------------------------------------------------

def _code(text: str) -> str:
    t = str(text).replace("|", "¦").replace("\n", " ").replace("\r", " ")
    fence = "``" if "`" in t else "`"
    return f"{fence} {t} {fence}" if "`" in t else f"`{t}`"


def _cell(e: dict, side: str) -> str:
    text = e.get(side) or ""
    if e.get(side + "_raised"):
        return f"{_code(text)} was raised"
    more = int(e.get(side + "_chars") or 0)
    return _code(text) + (f" ({more:,} characters)" if more > len(text) + 2 else "")


def lines(questions: list[dict], max_shown: int = 10, more: int = 0) -> list[str]:
    """The comment's section. Empty when there is nothing to ask: no difference found is never a line."""
    if not questions:
        return []
    out = ["", f"#### Questions on this change · {len(questions)}", "", f"**{QUESTION}**"]
    for q in questions[:max_shown]:
        out += ["", f"`{q['function']}` in `{q['file']}:{q['line']}`", "",
                "| Input | Compared with the original | With this change |", "|---|---|---|"]
        for e in q.get("examples") or []:
            out.append(f"| {_code(e.get('input') or '')} | {_cell(e, 'old')} | {_cell(e, 'new')} |")
        n, d = int(q.get("inputs") or 0), int(q.get("differed") or 0)
        note = f"{d:,} of {n:,} generated inputs gave a different result; the shortest {'is' if len(q.get('examples') or []) == 1 else 'are'} above."
        if q.get("errors_only"):
            note += " One version raises an error where the other returns a value."
        out += ["", note]
    if len(questions) > max_shown:
        rest = questions[max_shown:]
        out += ["", f"and {len(rest)} more: " + ", ".join(f"`{q['function']}`" for q in rest[:20]) + ("…" if len(rest) > 20 else "") + "."]
    if more:
        out += ["", f"{more} more function{'s' if more != 1 else ''} differ{'' if more != 1 else 's'}: run `codecop ci questions` to see them."]
    out += ["", "CodeCop ran each function as it was before this pull request and as it is now, in an isolated container with no "
                "network. The inputs were made from the parameter types and from values written in the code: they are not real "
                "data, and this is not a full test. A question never fails the check. If a difference is what you meant, name "
                "the function in the pull request's title or description, or in a commit message, and CodeCop will not ask "
                "about it again."]
    return out


def public(q: dict) -> dict:
    """A question as `ci compare --json` and the job carry it."""
    return {k: q.get(k) for k in ("id", "kind", "question", "file", "line", "function", "inputs", "differed", "errors_only", "examples")}


def for_compare(root: Path, out_dir: Path, settings: dict | None, intended: list[str] | None = None, head: str = "") -> dict:
    """What `ci compare` shows: {ask: [...], quiet: [...]} from the questions `codecop ci questions` stored in the out
    dir for this head commit (compare runs nothing itself). Never raises: a comparison is not lost to a question."""
    try:
        if not settings_of(settings)["questions"]:
            return {"ask": [], "quiet": [], "more": 0}
        doc = load(out_dir, head)
        ask, quiet = to_ask(doc, change_text(root, (doc or {}).get("base") or ""), intended, settings)
        return {"ask": [public(q) for q in ask], "quiet": quiet, "more": sum(1 for q in quiet if q["why"] == "more_than_asked")}
    except Exception:       # noqa: BLE001
        return {"ask": [], "quiet": [], "more": 0}
