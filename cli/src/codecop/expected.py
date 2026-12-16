"""Expected values: the size a proof of the loop and setup kinds is measured at, where it came from, and the open
questions a scan lists when it had to assume one (docs/learnings.md "expected values", docs/kinds.md "sized by").

Order of sources, strongest first:
  1. a note: an active `expect` learning of basis user or production about the entry point, the symbol, the file or the
     repository, holding the key (`body_bytes: 200000, max: 10000000`). The finding reads "sized by your answer".
  2. the code: a limit a rule reads with its line (a length check before the call, a module constant named as a body,
     upload or text limit used in the same file, `client_max_body_size` in a proxy config of the repository). Saved by the
     capture rules as an `expect` of basis `code`.
  3. a stated default (`[expect.defaults]`): the finding is marked "sized by assumption", is never high severity, and an
     open question is listed (`<out>/questions.json`, printed at the end of the scan with the command that answers it).

A scan never waits for an answer. Nothing here runs repository code; the readers parse with `ast` and read text.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import pywalk

DEFAULTS = {"body_bytes": 1_000_000, "text_chars": 100_000, "file_bytes": 5_000_000, "items": 1_000, "rows": 100_000,
            "concurrency": 20, "workers": 4, "image_pixels": 12_000_000}
QUESTIONS_FILE = "questions.json"
EXPECTED_FILE = "expected.json"
KEY_WORDS = {"body_bytes": "How large are request bodies", "text_chars": "How long are the texts", "file_bytes": "How large are the files",
             "items": "How many items per call", "concurrency": "How many requests are in flight at once",
             "workers": "How many worker processes per host", "rows": "How many rows", "calls_per_day": "How often does it run",
             "load_ms": "How long does the model take to load", "image_pixels": "How many pixels do the images have",
             "model": "Which model does it send to", "batch_hours": "How many hours may it take to finish",
             "batch_gateway": "Does the gateway forward batch endpoints"}
OPTION = {k: "--" + k.replace("_", "-") for k in DEFAULTS} | {"calls_per_day": "--calls-per-day", "load_ms": "--load-ms", "model": "--model",
                                                              "batch_hours": "--batch-hours", "batch_gateway": "--batch-gateway"}
# module constants and settings named as a limit of a body, upload or text: name -> the key they size
LIMIT_NAME = re.compile(r"(?i)^(?:_?)(?=.*(?:max|limit|cap))(?=.*(?:body|upload|file|content|request|payload|text|input|document|"
                        r"attachment|message|chars|characters))[A-Z0-9_]+$")


def defaults_of(config: dict | None) -> dict:
    """[expect.defaults] of codecop.toml over DEFAULTS (a number >= 0; anything else keeps the default)."""
    table = ((config or {}).get("expect") or {}).get("defaults") or {}
    out = dict(DEFAULTS)
    for k, v in (table.items() if isinstance(table, dict) else []):
        if k in out and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = int(v)
    return out


def key_of_limit(name: str) -> str:
    n = name.upper()
    if re.search(r"TEXT|CHARS|CHARACTERS|MESSAGE", n):
        return "text_chars"
    if re.search(r"UPLOAD|FILE|ATTACHMENT|DOCUMENT", n):
        return "file_bytes"
    return "body_bytes"


def unit_of(name: str) -> int:
    """The unit a limit's name states (MAX_UPLOAD_SIZE_MB = 100 is 100 MB, not 100 bytes); 1 when it names none."""
    m = re.search(r"(?i)_(KB|KIB|MB|MIB|GB|GIB)$", name)
    return {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[m.group(1)[0].upper()] if m and key_of_limit(name) != "text_chars" else 1


def evaluate(node) -> int | None:
    """A whole number from a literal expression of numbers, + - * // ** and shifts (10 * 1024 * 1024); else None."""
    try:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return int(node.value)
        if isinstance(node, ast.BinOp):
            a, b = evaluate(node.left), evaluate(node.right)
            if a is None or b is None:
                return None
            ops = {ast.Mult: lambda x, y: x * y, ast.Add: lambda x, y: x + y, ast.Sub: lambda x, y: x - y,
                   ast.FloorDiv: lambda x, y: x // y if y else None, ast.Div: lambda x, y: x // y if y else None,
                   ast.Pow: lambda x, y: x ** y if y <= 64 else None, ast.LShift: lambda x, y: x << y if y <= 64 else None}
            f = ops.get(type(node.op))
            v = f(a, b) if f else None
            return int(v) if v is not None and 0 <= v < 10 ** 13 else None
    except (ValueError, OverflowError, TypeError):
        return None
    return None


def module_constants(tree) -> dict[str, tuple[int, int]]:
    """NAME -> (value, line) of module-level whole-number constants."""
    out = {}
    for st in getattr(tree, "body", []):
        if isinstance(st, (ast.Assign, ast.AnnAssign)):
            tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
            v = evaluate(st.value) if st.value is not None else None
            if v is None:
                continue
            for t in tgts:
                if isinstance(t, ast.Name):
                    out[t.id] = (v, st.lineno)
    return out


def file_limits(rel: str, tree, consts: dict) -> list[dict]:
    """Limits named as such and used in this file: [{key, value, ref}] (a module constant defined here or a class field)."""
    candidates = {k for k, (v, _) in consts.items() if LIMIT_NAME.match(k) and v > 0}
    used = set()
    if candidates:
        for n in ast.walk(tree):
            if isinstance(n, ast.Name):
                used.add(n.id)
            elif isinstance(n, ast.Attribute):
                used.add(n.attr)
    out = []
    for name, (v, line) in consts.items():
        if name in candidates and name in used:
            out.append({"key": key_of_limit(name), "value": v * unit_of(name), "ref": f"{rel}:{line}", "name": name})
    # a settings class field with a default: MAX_UPLOAD_SIZE: int = 10 * 1024 * 1024
    for cls in (n for n in pywalk.statements(tree) if isinstance(n, ast.ClassDef)):
        for st in cls.body:
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None and LIMIT_NAME.match(st.target.id):
                v = evaluate(st.value)
                if v and v > 0:
                    out.append({"key": key_of_limit(st.target.id), "value": v * unit_of(st.target.id), "ref": f"{rel}:{st.lineno}",
                                "name": st.target.id})
    return out


PROXY_LIMIT = re.compile(r"(?m)^\s*client_max_body_size\s+(\d+)([kKmMgG]?)\s*;")


def proxy_limits(root: Path, files: list[str]) -> list[dict]:
    """`client_max_body_size` in a proxy config file of the repository: [{key: body_bytes, value, ref}]."""
    out = []
    for rel in files:
        if not re.search(r"(?i)(nginx|\.conf$|\.conf\.template$)", rel) or re.search(r"(?i)(^|/)\.env", rel):
            continue
        try:
            text = (Path(root) / rel).read_text(errors="replace")[:400_000]
        except OSError:
            continue
        for m in PROXY_LIMIT.finditer(text):
            mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m.group(2).lower()]
            v = int(m.group(1)) * mult
            if v > 0:
                out.append({"key": "body_bytes", "value": v, "ref": f"{rel}:{text[:m.start()].count(chr(10)) + 1}", "name": "client_max_body_size"})
    return out


# --- resolving one size ------------------------------------------------------------------------------------------------

def question_id(key: str, about: str) -> str:
    return "ASK-" + hashlib.sha256(f"{key}\n{about}".encode()).hexdigest()[:4]


class Resolver:
    """One kind's sizes for a scan: notes from the learnings store, limits from the code, defaults; and the questions."""

    def __init__(self, root: Path | None, out_dir: Path | None, config: dict | None = None):
        self.root, self.out_dir = (Path(root) if root else None), (Path(out_dir) if out_dir else None)
        self.defaults = defaults_of(config)
        self.entries: list[dict] = []
        try:
            from . import learnings as L
            st = L.reader(self.root, self.out_dir) if self.root else None
            self.entries = st.entries() if st is not None else []
        except Exception:       # noqa: BLE001 -- a note is never worth a failed proof
            self.entries = []
        self.questions: dict[str, dict] = {}
        self.code_values: dict[tuple, dict] = {}

    def resolve(self, key: str, about_chain: list[str], code: list[dict] | None = None, ask: bool = True) -> dict:
        """{key, typical, max, source: note|code|default, ref, question}. `code`: limits read from the code for this site
        ([{key, value, ref}], strongest first: a check before the call, then the file's, then the repository's)."""
        from . import learnings as L
        chain = [a for a in about_chain if a is not None]
        e = L.expected(self.entries, key, chain) if self.entries else None
        if e is not None:
            v = e["value"]
            return {"key": key, "typical": v[key], "max": v.get("max", v[key]), "source": "note", "ref": e["id"],
                    "about": (e.get("about") or [""])[0]}
        hits = [c for c in code or [] if c.get("key") == key and c.get("value")]
        if hits:
            c = hits[0]
            d = self.defaults.get(key) or c["value"]
            self.code_values[(key, chain[0] if chain else "")] = c
            return {"key": key, "typical": min(d, c["value"]), "max": c["value"], "source": "code", "ref": c["ref"],
                    "about": chain[0] if chain else ""}
        d = self.defaults.get(key)
        about = chain[0] if chain else ""
        qid = question_id(key, about)
        if not ask:
            return {"key": key, "typical": d, "max": d, "source": "default", "ref": "", "question": "", "about": about}
        self.questions.setdefault(qid, {"id": qid, "key": key, "about": about, "default": d, "findings": [],
                                        "why_code": "no limit found in the code"})
        return {"key": key, "typical": d, "max": d, "source": "default", "ref": "", "question": qid, "about": about}

    def depends(self, resolved: dict, finding_id: str) -> None:
        q = self.questions.get(resolved.get("question") or "")
        if q is not None and finding_id and finding_id not in q["findings"]:
            q["findings"].append(finding_id)

    def save(self, kind: str) -> None:
        """Merge this kind's questions and code values into `<out>/questions.json` and `<out>/expected.json` (each kind
        replaces its own part; the top lists are the union)."""
        if self.out_dir is None:
            return
        for name, mine in ((QUESTIONS_FILE, [q for q in self.questions.values() if q["findings"]]),
                           (EXPECTED_FILE, [{"key": k, "about": a, **v} for (k, a), v in self.code_values.items()])):
            p = self.out_dir / name
            try:
                doc = json.loads(p.read_text()) if p.exists() else {}
            except (OSError, ValueError):
                doc = {}
            by_kind = dict(doc.get("by_kind") or {})
            by_kind[kind] = mine
            items: dict[str, dict] = {}
            for k in sorted(by_kind):
                for q in by_kind[k]:
                    ident = q.get("id") or f"{q.get('key')}|{q.get('about')}"
                    if ident in items and "findings" in q:
                        items[ident]["findings"] = sorted(set(items[ident]["findings"]) | set(q["findings"]))
                    else:
                        items.setdefault(ident, dict(q))
            out = {"schema_version": 1, "by_kind": by_kind, ("questions" if name == QUESTIONS_FILE else "limits"): list(items.values())}
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(out, indent=1))
            except OSError:
                pass


def sizes(resolved: dict, n: int = 4) -> list[int]:
    """Sizes for a curve: a small one, the typical, a point between and the largest (geometric between small and typical
    when the largest is the typical)."""
    t = max(int(resolved.get("typical") or 0), 1)
    m = max(int(resolved.get("max") or t), t)
    small = max(1, t // 100)
    if m > t * 1.5:
        pts = [small, t, int((t * m) ** 0.5), m]
    else:
        pts = [small, int(small * (t / small) ** (1 / 3)), int(small * (t / small) ** (2 / 3)), t]
    pts = sorted(set(pts))
    if len(pts) > max(n, 2):
        pts = [pts[0]] + pts[-(max(n, 2) - 1):]
    return pts


def load_questions(out_dir: Path) -> list[dict]:
    try:
        doc = json.loads((Path(out_dir) / QUESTIONS_FILE).read_text())
    except (OSError, ValueError):
        return []
    return [q for q in doc.get("questions") or [] if isinstance(q, dict) and q.get("id")]


def answer_command(q: dict) -> str:
    if q.get("key") == "schema_source":
        return f"codecop project answer {q['id']} --repo <name>   (or add repos = [\"../other\"] under [project] in codecop.toml)"
    about = q.get("about") or ""
    opt = OPTION.get(q.get("key") or "", "--" + str(q.get("key") or "").replace("_", "-"))
    target = f" --about '{about}'" if about else ""
    if q.get("key") == "model":
        return f"codecop learn expect{target} --model <model id> --ask {q['id']}"
    if q.get("key") == "batch_hours":
        return f"codecop learn expect{target} --batch-hours <hours, 0 if a person waits> --ask {q['id']}"
    if q.get("key") == "batch_gateway":
        return f"codecop learn expect{target} --batch-gateway <1 or 0> --ask {q['id']}"
    return f"codecop learn expect{target} {opt} <typical> --max <largest> --ask {q['id']}"


def question_text(q: dict) -> str:
    if q.get("key") == "schema_source":
        n = len(q.get("findings") or [])
        return (f"{n} statements use tables not defined in these repositories ({', '.join((q.get('tables') or [])[:5])}): "
                "which repository defines them, or connect a read-only database?")
    about = q.get("about") or "this repository"
    head = KEY_WORDS.get(q.get("key") or "", q.get("key") or "")
    where = about.split(":", 1)[-1] if ":" in about else about
    if q.get("key") == "model":
        at = f" ({q['at']})" if q.get("at") else ""
        return (f"Which model does {where}{at} send to? {(q.get('why_code') or 'the code does not name it').capitalize()}, so findings "
                f"that depend on it are marked so until answered.")
    if q.get("key") in ("batch_hours", "batch_gateway"):
        at = f" ({q['at']})" if q.get("at") else ""
        ask = (f"How many hours may {where}{at} take to finish (0 if a person waits for it)?" if q["key"] == "batch_hours" else
               f"Does the gateway that {where}{at} sends to forward provider batch endpoints (/v1/batches)? 1 or 0.")
        return f"{ask} {(q.get('why_code') or 'the code does not say').capitalize()}; until answered the batch API is suggested with this question."
    return f"{head} for {where}? {(q.get('why_code') or 'no limit found in the code').capitalize()}, so this scan used {_num(q.get('default'))}."


def _num(v: Any) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "?"
    for unit, size in (("M", 1_000_000), ("k", 1_000)):
        if x >= size:
            return f"{x / size:.3g}{unit}"
    return f"{x:,.0f}"


def print_questions(out_dir: Path, say) -> int:
    qs = load_questions(out_dir)
    if not qs:
        return 0
    say(f"Open questions ({len(qs)}): findings sized by assumption (or, for a model, marked as depending on it) until answered. "
        "A scan never waits for them.")
    for q in qs:
        say(f"  {q['id']} {question_text(q)} ({len(q.get('findings') or [])} finding{'s' if len(q.get('findings') or []) != 1 else ''})")
        say(f"      {answer_command(q)}")
    return len(qs)


# --- capture rules (learnings.capture): names and numbers only ---------------------------------------------------------

def capture_rules(out_dir: Path) -> tuple[list[dict], set[str]]:
    """(entries, rules that ran) from the loop and setup stage files: a ruled_out for a measured `already shared` and for a
    thread that did not cut the stall; a caveat on an entry point sized by assumption; an expect of basis code for a limit
    read from the code. Each {id, rule, kind, about, text, basis[, value, source_line]}."""
    from . import learnings as L
    out_dir = Path(out_dir)
    found: list[dict] = []
    ran: set[str] = set()
    for kind in ("loop", "setup", "calls"):
        try:
            doc = json.loads((out_dir / "kinds" / f"{kind}.json").read_text())
        except (OSError, ValueError):
            continue
        ran |= {"sized_by_assumption", "already_shared", "offload_thread_no_gain"} | ({"client_on_purpose"} if kind == "calls" else set())
        for f in doc.get("findings") or []:
            if not isinstance(f, dict):
                continue
            o, p = f.get("outcome") or {}, f.get("proof") or {}
            site = f.get("site") or {}
            path, fn = str(site.get("file") or ""), str((f.get(kind) or {}).get("function") or "")
            about_sym = f"symbol:{path}#{fn}" if path and fn and L.NAME.match(fn) else ""
            call = L.clean_name((f.get(kind) or {}).get("call") or "")
            if o.get("reason") == "calls.per_call_on_purpose" and about_sym and call and (o.get("evidence") or {}).get("by") == "code":
                # the code states it (a comment read by the rule); the note keeps the decision when the comment moves
                found.append(L._cap({"kind": "decision", "basis": "code", "title": f"Built per call on purpose: {call}"[:80],
                                     "text": f"Builds {call} on every call on purpose (a comment in the code says why); CodeCop does not "
                                             "call one shared client a fix here."}, "client_on_purpose", [about_sym]))
            if o.get("reason") == "setup.already_shared" and about_sym and call:
                found.append(L._cap({"kind": "ruled_out", "basis": "sandbox", "title": f"Already shared: {call}"[:80],
                                     "text": f"Already shared: {call} built on every call measured as cheap as one build "
                                             f"({_num((f.get('setup') or {}).get('calls'))} calls)."}, "already_shared", [about_sym]))
            lp = f.get("loop") or {}
            if lp.get("thread_cut") is False and lp.get("fix") == "process" and o.get("state") == "fixed" and about_sym and call:
                found.append(L._cap({"kind": "ruled_out", "basis": "sandbox", "title": f"A thread does not cut the stall of {call}"[:80],
                                     "text": f"A thread did not cut the event-loop stall of {call}; a process pool did."},
                                    "offload_thread_no_gain", [about_sym]))
            sb = p.get("sized_by") or {}
            if sb.get("source") == "default" and o.get("state") in ("fixed", "nothing_to_gain", "blocked"):
                about = str(sb.get("about") or "")
                try:
                    ab = L.parse_about([about]) if about else []
                except L.Refused:
                    ab = []
                if ab and sb.get("key") in L.VALUE_KEYS:
                    found.append(L._cap({"kind": "caveat", "basis": "sandbox", "weight": 1,
                                         "title": f"Sized by assumption: {L.VALUE_WORDS.get(sb['key'], sb['key'])}"[:80],
                                         "text": f"Sized by assumption: {L.VALUE_WORDS.get(sb['key'], sb['key'])} {_num(sb.get('judged_at'))} "
                                                 f"(a default); answer {sb.get('question') or 'the open question'} to measure at your size."},
                                        "sized_by_assumption", ab, ab + [sb["key"]]))
    try:
        lim = json.loads((out_dir / EXPECTED_FILE).read_text())
    except (OSError, ValueError):
        lim = None
    found = list({c["id"]: c for c in found}.values())       # one note per about and key, however many findings share it
    if isinstance(lim, dict):
        ran.add("expect_from_code")
        for c in lim.get("limits") or []:
            key, about, ref = c.get("key"), str(c.get("about") or ""), str(c.get("ref") or "")
            v = c.get("value")
            if key not in L.VALUE_KEYS or not isinstance(v, int) or not re.match(r"^[\w./-]+:\d+$", ref):
                continue
            try:
                ab = L.parse_about([about]) if about else []
            except L.Refused:
                continue
            if not ab:
                continue
            found.append(L._cap({"kind": "expect", "basis": "code", "value": {key: v, "max": v}, "source_line": ref,
                                 "text": f"{L.VALUE_WORDS.get(key, key).capitalize()} capped at {_num(v)} by the code ({ref})."},
                                "expect_from_code", ab, ab + [key]))
    return list({c["id"]: c for c in found}.values()), ran


def stale_by_code(entries: list[dict], out_dir: Path | None) -> list[tuple[str, str, str]]:
    """(id, why, code) for an active expect whose value is above a limit the code now shows for the same key and about."""
    if out_dir is None:
        return []
    try:
        lim = json.loads((Path(out_dir) / EXPECTED_FILE).read_text())
    except (OSError, ValueError):
        return []
    limits = {(c.get("key"), c.get("about")): c for c in lim.get("limits") or [] if isinstance(c, dict)}
    out = []
    for e in entries:
        if e.get("status") != "active" or e.get("kind") != "expect" or e.get("basis") == "code":
            continue
        v = e.get("value") or {}
        for about in e.get("about") or []:
            for key in v:
                c = limits.get((key, about))
                if c and isinstance(c.get("value"), (int, float)) and v[key] > c["value"]:
                    out.append((e["id"], f"the code caps {key} at {_num(c['value'])} ({c['ref']})", f"code_limit:{c['ref']}"))
    return out
