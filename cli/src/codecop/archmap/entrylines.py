"""One line per entry point that does work: what it takes in, what it works out, where the result goes.

The middle level of the overview, under the areas (areas.py) and over the code. An entry point does work when the map
saw it read a store, write one, call out, publish, or hold a value it works out; the others (a health check, a redirect)
get no line and are counted. Each entry point is shown to the model with its own evidence only: its trigger, the stores it reads and
writes and its values (summarize._route_lines), the code on its own paths (summarize._code_lines) and the first lines of
its handler. A line is kept when it cites that evidence and no other entry point's, and each part is plain words.
Answers are stored per entry point and its evidence, so a batch that changes does not ask again.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path

from .. import budget, verdicts
from ..agent import AgentError
from .model import Map

STEP = "arch_entry_line"
VERSION = "1"
MODEL = "sonnet"
NOISE = re.compile(r"^(?:\"{3}|'{3}|except\b|catch\b|log(?:ger)?\.|console\.|print\(|raise\b|throw\b)")
SKIP_LINE = re.compile(r"^\s*(?:#|//|/\*|\*|@|\"\"\"|'''|$)")

PROMPT = """You describe what each entry point of a program does, for a reader who does not read code.
An entry point is where work starts: an HTTP route, a command, a scheduled job, a queue consumer, a startup step.
Below, each ENTRY comes with its own evidence only: its trigger, the stores it reads and writes (S), the values its code
works out (V, each a short record taken from the code), lines of code on its own paths (F) and the first lines of its
handler (H). Use ONLY what is given for that entry.

For each entry answer, in plain words (no function, file, table or column names as written in code, no brackets, no
underscores, no code; say "gateway request logs", not a name with underscores):
- `takes`: what comes in, at most 10 words (for example "a chat request with an API key").
- `works_out`: what it decides or calculates, at most 16 words (for example "whether the key is over its monthly budget,
  from spend so far").
- `goes`: where the result goes, at most 10 words (for example "returned to the caller; spend added to usage logs").
- `cites`: the ids the three parts rest on, of this entry only ("E2.S", "E2.V1", "E2.F1.L3", "E2.H4"); at least one.
- If the evidence does not show what the entry works out, do not guess from its name: give `works_out` = "" and `why` =
  a few plain words (for example "only the handler's first lines are given").
"""
SCHEMA = {"type": "object", "properties": {"entries": {"type": "array", "items": {"type": "object", "properties": {
    "entry": {"type": "string"}, "takes": {"type": "string"}, "works_out": {"type": "string"}, "goes": {"type": "string"},
    "why": {"type": "string"}, "cites": {"type": "array", "items": {"type": "string"}}},
    "required": ["entry", "takes", "works_out", "goes", "cites"]}}}, "required": ["entries"]}


def register() -> None:
    budget.register_queue_kind(STEP, step=STEP, label="what each entry point does, in plain words",
                               next_step="arch_build_agent", items_per_call=1, cost=(0.03, 0.12), small=True)


def works(t: dict) -> bool:
    """The map saw the entry point read, write, work something out, or call out or publish (an effect of any kind)."""
    return bool(t.get("reads") or t.get("logic") or any(x.get("writes") or x.get("calls") or x.get("publishes")
                                                          for x in t.get("effects") or []))


def _place(m: Map, roots: dict[str, Path], at: str) -> tuple[Path | None, str, int]:
    """(file, place without line, first line) of a thing's `at`, in a one- or many-repository map."""
    mm = re.fullmatch(r"(?:([^:]+):)?(.+?):(\d+)(?:-\d+)?", at or "")
    if not mm:
        return None, "", 0
    multi = len(m.product.get("repos") or []) > 1
    if multi and mm.group(1) in roots:
        repo, rel = mm.group(1), mm.group(2)
    elif len(roots) == 1:
        repo, rel = next(iter(roots)), (mm.group(2) if mm.group(1) is None or mm.group(1) in roots else f"{mm.group(1)}:{mm.group(2)}")
    else:
        return None, "", 0
    return Path(roots[repo]) / rel, at.rsplit(":", 1)[0], int(mm.group(3))


DEF = re.compile(r"^\s*(?:export\s+)?(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?(?:def|function\*?|fn|func(?:\s*\([^)]*\))?)\s+([A-Za-z_]\w*)"
                 r"|^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?(?:function\b|\(?[\w\s,{}:]*\)?\s*=>)")
DOC = ('"' * 3, "'" * 3)


def _read(f: Path, texts: dict) -> list[str]:
    if str(f) not in texts:
        try:
            texts[str(f)] = f.read_text(errors="replace").splitlines()
        except OSError:
            texts[str(f)] = []
    return texts[str(f)]


def _defs(m: Map, roots: dict[str, Path], texts: dict) -> dict[str, list[tuple[Path, int]]]:
    """function name -> (file, line index of its definition), over the files the map read code in."""
    out: dict[str, list[tuple[Path, int]]] = {}
    seen = set()
    for t in list(m.of_type("unit")) + list(m.of_type("entry")):
        f, _, _ = _place(m, roots, (t.get("trigger") or {}).get("at") or t.get("at") or "")
        if f is None or f in seen:
            continue
        seen.add(f)
        for i, x in enumerate(_read(f, texts)):
            d = DEF.match(x)
            if d:
                out.setdefault(d.group(1) or d.group(2), []).append((f, i))
    return out


def _handler_at(m: Map, t: dict, defs: dict, texts: dict, roots: dict[str, Path]) -> tuple[Path | None, int]:
    """Where the function that handles an entry point is defined: on its trigger line or just after it (a decorator,
    or the definition itself), else a function the trigger line names as an argument (a route table or a registration
    call): in the same file, then the same folder, then the one definition of that name."""
    f, _, line = _place(m, roots, (t.get("trigger") or {}).get("at") or t.get("at") or "")
    if f is None:
        return None, 0
    body = _read(f, texts)
    for i in range(line - 1, min(len(body), line + 4)):
        if DEF.match(body[i]):
            return f, i
        x = body[i].lstrip()
        if i > line - 1 and x and not x.startswith(("@", "#", "//", "*", "/*", ")")) and not body[i - 1].rstrip().endswith((",", "(")):
            break
    src = body[line - 1] if 0 < line <= len(body) else ""
    k = line
    while src.rstrip().endswith((",", "(")) and k < min(len(body), line + 3):     # a registration over several lines
        src += " " + body[k]
        k += 1
    src = re.sub(r"(?:[rbfu]{0,2})(\"[^\"]*\"|'[^']*'|`[^`]*`)", " ", src)     # names inside strings (a route) are not code
    words = [w for w in re.findall(r"([A-Za-z_]\w*)(?!\w|\s*\()", src) if len(w) > 3]   # arguments, not the call itself
    for w in reversed(words):           # the handler comes after the route: the last name wins
        got = defs.get(w) or []
        for pick in ([d for d in got if d[0] == f], [d for d in got if d[0].parent == f.parent], got if len(got) == 1 else []):
            if pick:
                return pick[0]
    return None, 0


def _handler(m: Map, f: Path, i: int, most: int, texts: dict, roots: dict[str, Path]) -> tuple[list[str], dict[str, str]]:
    """The lines of the handler's own body that hold a statement (no comments, decorators, docstrings or blanks), up to
    where its definition ends (the indent goes back, or the brace that opened it closes)."""
    body = _read(f, texts)
    rel = next((f"{n}:{f.relative_to(r)}" if len(m.product.get("repos") or []) > 1 else str(f.relative_to(r))
                for n, r in roots.items() if f.is_relative_to(r)), str(f))
    indent = len(body[i]) - len(body[i].lstrip())
    brace = "{" in body[i] and not body[i].rstrip().endswith(":")
    depth = body[i].count("{") - body[i].count("}")
    out, ats, doc = [], {}, False
    for j in range(i + 1, min(len(body), i + 1 + most * 6)):
        raw = body[j]
        x = raw.strip()
        if brace:
            if depth <= 0 and j > i + 1:
                break
            depth += raw.count("{") - raw.count("}")
        elif x and len(raw) - len(raw.lstrip()) <= indent and not x.startswith((")", "]", "}")):
            break
        if x.startswith(DOC):
            doc = (not doc) and not (len(x) >= 6 and x.endswith(x[:3]))
            continue
        if doc or SKIP_LINE.match(x) or len(x) < 4:
            continue
        out.append(x[:170])
        ats[f"H{len(out)}"] = f"{rel}:{j + 1}"
        if len(out) >= most:
            break
    return [f"    H{k}: {x}" for k, x in enumerate(out, 1)], ats


def run(m: Map, runner, answers: verdicts.Answers | None, log=print, roots: dict[str, Path] | None = None, cwd: Path | None = None,
        estimate: bool = False, settings: dict | None = None, only: str = "") -> dict:
    """A line on every entry point that does work, area by area (the areas of m.product['areas'], tooling left out)."""
    from .summarize import THIN, _code_lines, _fan, _route_lines, _unit_fan, is_plain
    s = settings or {}
    batch, n_vals = int(s.get("entry_batch", 12)), int(s.get("entry_values", 8))
    n_fun, n_lines, n_own = int(s.get("entry_functions", 4)), int(s.get("entry_lines", 8)), int(s.get("entry_handler_lines", 16))
    recs = {r["of"]: r for r in m.records if r.get("of")}
    fan, ufan = _fan(m), _unit_fan(m) if roots else {}
    texts: dict = {}
    most_fan = max(int(s.get("entry_shared_least", 10)), int(float(s.get("entry_shared", 0.03)) * sum(1 for t in m.of_type("entry") if works(t))))
    defs = _defs(m, roots, texts) if roots else {}
    repos = tuple(sorted({v.split(":", 1)[1].split("/", 1)[0] for v in recs if ":" in v}, key=len, reverse=True))
    stats = Counter(entries=0, idle=0, tooling=0, asked=0, reused=0, lines=0, no_line=0, rejected=0, calls=0)
    cost = 0.0

    def evidence(t: dict) -> tuple[list[str], dict[str, str]]:
        lines, at, _ = _route_lines(m, recs, t["id"], n_vals, fan=fan)
        lines[0] = lines[0].replace("  reads:", "  S reads:", 1)
        code, cat = _code_lines(m, roots, t["id"], ufan, n_fun, n_lines, texts, most_fan) if roots else ([], {})
        code = [x for x in code if not NOISE.match(x.split(": ", 1)[-1]) or " function " in x]
        hf, hi = _handler_at(m, t, defs, texts, roots) if roots else (None, 0)
        own, oat = _handler(m, hf, hi, n_own, texts, roots) if hf else ([], {})
        hname = DEF.match(_read(hf, texts)[hi]) if hf else None
        trig = t.get("trigger") or {}
        head = f"[{t.get('kind') or 'entry'}] {t.get('name') or ''}" + (f"; trigger {trig['route']}" if trig.get("route") else "")
        return ([head] + lines + (["  code on its own paths:"] + code if code else []) + ([f"  its handler, {hname.group(1) or hname.group(2)}:"] + own if own and hname else []),
                {"S": t.get("at") or "", **at, **cat, **oat})

    def key(ev: list[str]) -> str:
        return answers.key(STEP, hashlib.sha256("\n".join(ev).encode()).hexdigest(), [], VERSION, MODEL) if answers else ""

    def settle(t: dict, a: dict, ats: dict[str, str], k: int) -> str:
        takes, wo, goes = (re.sub(r"\s+", " ", str(a.get(x) or "")).strip().rstrip(".") for x in ("takes", "works_out", "goes"))
        cites = [str(c) for c in dict.fromkeys(a.get("cites") or [])]
        own = [c for c in cites if c.startswith(f"E{k}.") and c.split(".", 1)[1] in ats]
        if not wo:
            t["line"] = {"why": str(a.get("why") or "")[:90] if is_plain(str(a.get("why") or ""), repos, 20) else "no_line"}
            return "no_line"
        ok = (own and len(own) == len(cites) and all(is_plain(x, repos, n) for x, n in ((takes, 14), (wo, 22), (goes, 14)) if x)
              and not THIN.search(wo))
        if not ok:
            t["line"] = {"why": "rejected"}
            return "rejected"
        t["line"] = {"takes": takes, "works_out": wo, "goes": goes, "cites": [ats[c.split(".", 1)[1]] for c in own][:6],
                     "found": "read", "model": MODEL, "check": ["cited", "own", "plain"]}
        return "lines"

    todo: list[tuple[dict, list[tuple[dict, list[str], dict]]]] = []
    for a in (m.product.get("areas") or {}).get("areas") or []:
        if only and not re.search(only, a.get("name") or ""):
            continue
        ask = []
        for eid in a["entries"]:
            t = m.things.get(eid)
            if t is None:
                continue
            stats["entries"] += 1
            if a.get("tooling"):
                stats["tooling"] += 1
                continue
            if not works(t):
                stats["idle"] += 1
                continue
            ev, ats = evidence(t)
            got = answers.get(key(ev)) if answers else None
            if got is not None:
                stats["reused"] += 1
                stats[settle(t, (got.get("answer") or {}), ats, 1)] += 1
            else:
                ask.append((t, ev, ats))
        for i in range(0, len(ask), batch):
            todo.append((a, ask[i:i + batch]))
    low, high = budget.STEP_COST.get(STEP, (0.03, 0.12))
    if runner is not None or estimate:
        log(f"entry lines: {len(todo)} calls on {MODEL} for {sum(len(x) for _, x in todo)} entry points ({stats['reused']} stored), "
            f"estimate ${low * len(todo):.2f} to ${high * len(todo):.2f}")
    if estimate or runner is None:
        return dict(stats, cost_usd=0.0, todo_calls=len(todo), todo_entries=sum(len(x) for _, x in todo))
    for a, ask in todo:
        text = [PROMPT, f"AREA {a.get('name') or ''}" + (f": {a['says']}" if a.get("says") else ""), ""]
        for k, (t, ev, _) in enumerate(ask, 1):
            text += [f"E{k} {ev[0]}"] + [re.sub(r"^(\s*)(S|V\d+|F\d+(?:\.L\d+)?|H\d+)\b", rf"\1E{k}.\2", x) for x in ev[1:]] + [""]
        try:
            runner.tell(STEP, 1)
        except AttributeError:
            pass
        try:
            res = runner.run("\n".join(text), SCHEMA, cwd or Path("."), model=MODEL, max_budget_usd=1.0, timeout_s=600)
        except AgentError as e:
            log(f"entry lines: stopped at {a.get('name')}: {str(e)[:120]}")
            break
        stats["calls"] += 1
        cost += res.cost_usd
        by = {str(x.get("entry")): x for x in (res.output or {}).get("entries") or []}
        for k, (t, ev, ats) in enumerate(ask, 1):
            ans = by.get(f"E{k}")
            if ans is None:
                continue        # not answered: stays waiting, nothing stored
            # stored as entry 1, so a later batch that puts this entry point elsewhere reads it back the same way
            ans = dict(ans, cites=[re.sub(rf"^E{k}\.", "E1.", str(c)) if str(c).startswith(f"E{k}.") else "E0.x" for c in ans.get("cites") or []])
            if answers is not None:
                answers.put(key(ev), {"kind": STEP, "answer": ans, "model": MODEL, "at": verdicts.now()})
            stats[settle(t, ans, ats, 1)] += 1
            stats["asked"] += 1
        if answers is not None:
            answers.save()
    log(f"entry lines: {stats['entries']} entry points; {stats['tooling']} build, test and ship, {stats['idle']} seen doing no work; "
        f"{stats['lines']} lines, {stats['no_line']} without, {stats['rejected']} rejected; {stats['calls']} calls, "
        f"{stats['reused']} stored used, ${cost:.2f} (estimate)")
    return dict(stats, cost_usd=cost)
