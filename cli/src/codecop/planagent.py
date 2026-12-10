"""Plan repair, the agent's turn: a statement that does not plan and that no rule repairs (planrepair.py, plandemand.py)
is shown to the fast tier with the server's error, the definitions of the tables it reads and the code around its call
site (the function that builds it). The answer is one of:

  changes    typed repairs of the assembled schema or of a stand-in, the kinds the rules make (add_column,
             retype_column, replacing_engine, table_copy, stand_in), applied through the same Repairer: checked against
             the statements that planned before, built back when the statement does not then plan or fail otherwise;
  statement  for text the code completes at run time (a template's `{slot}`, a piece joined by the code): the statement
             with the gaps filled as the code fills them. The candidate is then "SQL written by the agent from code"
             (sql_from: agent) with the text as found kept (`sql_as_found`), never a claim about the code's own text.

Only in a paid scan (`cli.RUN`: never under --no-agent), through the run's budget as the `plan_repair` step (a small call:
its floor is its prior until two are measured, budget.PRIOR_FLOOR), at most `call_usd` a call and `calls` calls a gate
(`[baseline] plan_repair_agent`). Answers are cached by the statement's text and the error (the cache folder of the
user, like the census), so a later scan asks nothing twice. One question per statement.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .sqlcut import for_prompt

VERSION = 2             # the prompt's version: a new prompt asks again
STEP = "plan_repair"
SETTINGS = {
    "on": True,
    "model": "fast",
    "calls": 60,                # questions per gate (per engine)
    "call_usd": 0.06,           # the most one call may spend
    "timeout_s": 300,
    "code_lines": 160,          # lines of code around the call site shown
    "slot_lines": 160,          # lines shown of where the code fills the statement's template slots (other files too)
    "files_read": 4000,         # files of the call site's language searched for those slots
    "max_sql_chars": 60_000,    # a statement longer than this is cut in the prompt, and the prompt says so
    "max_definition_chars": 20_000,     # the same for each table definition shown
    "cache_dir": "",            # "" : $XDG_CACHE_HOME/codecop/plan_repair or ~/.cache/codecop/plan_repair
}
KINDS = ("add_column", "retype_column", "replacing_engine", "table_copy", "stand_in")

SCHEMA = {
    "type": "object",
    "properties": {
        "changes": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "table": {"type": "string"}, "column": {"type": "string"}, "type": {"type": "string"},
            "param": {"type": "string"}, "value": {"type": ["string", "number", "boolean", "null"]}},
            "required": ["kind"]}},
        "statement": {"type": "string"},
        "why": {"type": "string"},
    },
    "required": ["changes", "why"],
}

PROMPT = """A {engine} statement taken from an application's code does not plan (EXPLAIN) against a sandbox schema that \
was assembled from the code (its definitions may be partial or mistyped). Say what makes it plan. Use only the text below: \
do not open files and do not run tools.

Answer with ONE of:
- "changes": typed repairs of the sandbox schema or of a parameter's stand-in value, only of these kinds:
  add_column {{table, column, type}}: a column the statement reads that the table lacks;
  retype_column {{table, column, type}}: a column whose type does not fit how the code uses it;
  replacing_engine {{table}}: (ClickHouse) a table read with FINAL;
  table_copy {{table}}: the statement names the table in another database or schema (`db.table`): give that qualified name;
  stand_in {{param, type, value}}: a parameter `{{name:Type}}` given another type or stand-in value.
  Types in {engine}'s own spelling. Never change the statement for these.
- "statement": ONLY when the statement's text is incomplete because the code fills parts of it at run time (template \
slots such as `{{name}}` that are not typed parameters, pieces the code joins): the whole statement with those gaps filled \
exactly as the code below fills them (keep every typed parameter `{{name:Type}}` and everything else as it is). Leave \
"changes" empty then.
If neither applies (the statement needs a feature the server lacks, or the code does not show how a gap is filled), \
answer "changes": [] and no statement. "why": one sentence.

Server error:
{error}

Statement:
{sql}

Definitions of the tables it reads (as assembled):
{defs}

Code around the call site ({where}):
{code}

Where the code fills the statement's template slots (other places that name them):
{slots}
"""

DEF = re.compile(r"\b(?:fn|def|function|func)\s+(?:\([^)]*\)\s*)?(?:self\.)?\w+|^\s*(?:(?:public|private|protected|static|async|override)\s+)+[\w<>\[\]]+\s+\w+\s*\(")


def settings_of(cfg: dict | None) -> dict:
    return {**SETTINGS, **(((cfg or {}).get("plan_repair_agent")) or {})}


def cache_dir(st: dict) -> Path:
    d = str(st.get("cache_dir") or "")
    if d:
        return Path(d).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "codecop" / "plan_repair"


def _key(engine: str, sql: str, error: str, tier: str) -> str:
    from .plangate import _first_line
    return hashlib.sha256(f"{VERSION}\0{tier}\0{engine}\0{sql}\0{_first_line(error)}".encode()).hexdigest()


def code_around(root: Path | None, site: dict, lines: int) -> tuple[str, str]:
    """(where, the numbered lines of the function holding the call site, from its start to some lines past the site)."""
    f, ln = str(site.get("file") or ""), int(site.get("line") or 0)
    if not root or not f or not ln:
        return "", "(not available)"
    p = (Path(root) / f)
    try:
        if not p.resolve().is_relative_to(Path(root).resolve()):
            return f, "(not available)"
        text = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return f, "(not available)"
    start = ln - 1
    while start > 0 and ln - start < lines - 30 and not DEF.search(text[start]):
        start -= 1
    end = min(len(text), max(ln + 30, start + lines))
    end = min(end, start + lines)
    body = "\n".join(f"{i + 1:5} {text[i][:300]}" for i in range(max(start, 0), end))
    return f"{f}:{ln}" + (f" in {site['symbol']}" if site.get("symbol") else ""), body


SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", "target", ".venv", "venv", "__pycache__", ".codecop"}
SLOT = re.compile(r"(?<![\w$])\{([A-Za-z_]\w*)\}|\b([A-Z][A-Z0-9]*_[A-Z0-9_]{3,})\b")


def _files(root: Path, ext: str, limit: int) -> list[Path]:
    out = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.endswith(ext):
                out.append(Path(dirpath) / f)
                if len(out) >= limit:
                    return out
    return out


def slot_context(root: Path | None, site: dict, sql: str, lines: int, limit: int, texts: dict) -> str:
    """Where the code names the statement's template slots (`{name}`, an upper-case splice marker), in any file of the call
    site's language: the line and a few around it, and the definition of the value it is replaced with on that line."""
    f = str(site.get("file") or "")
    if not root or not f or "." not in f:
        return "(none)"
    from .plangate import _unquoted
    slots = list(dict.fromkeys(("{" + a + "}") if a else b for a, b in SLOT.findall(_unquoted(sql))))[:12]
    if not slots:
        return "(none)"
    ext = "." + f.rsplit(".", 1)[1]
    if "_files" not in texts:
        texts["_files"] = _files(root, ext, limit)
    def text_of(p: Path) -> list[str]:
        if p not in texts:
            try:
                texts[p] = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.stat().st_size < 400_000 else []
            except OSError:
                texts[p] = []
        return texts[p]
    out, used = [], 0
    for slot in slots:
        # `{name}` as text the code holds, or a marker by its quoted name
        pat = re.compile(re.escape(slot) if slot.startswith("{") else r"[\"'`]\{?" + re.escape(slot) + r"\}?[\"'`]")
        hits = 0
        for p in texts["_files"]:
            body = text_of(p)
            for i, line in enumerate(body):
                if not pat.search(line) or used >= lines:
                    continue
                rel = str(p.relative_to(root))
                a, b = max(i - 2, 0), min(i + 3, len(body))
                out.append(f"--- {rel}:{i + 1}\n" + "\n".join(f"{j + 1:5} {body[j][:240]}" for j in range(a, b)))
                used += b - a
                # the value it is replaced with: an identifier after the slot on that line, defined in the same file
                m = re.search(re.escape(slot.strip("{}")) + r"\}?[\"'`]\s*[,:=]\s*&?([A-Za-z_][\w.]*)", line)
                if m:
                    name = m.group(1).split(".")[-1]
                    defn = re.compile(rf"(?:\b(?:const|var|let|static|def|fn|func|pub)\b[^\n]*\b{re.escape(name)}\b\s*[(=:<]|^\s*{re.escape(name)}\s*(?::=|=))")
                    for q in [p] + [x for x in texts["_files"] if x != p]:     # its file first, then the others
                        qb = text_of(q)
                        k = next((k for k, dl in enumerate(qb) if defn.search(dl)), None)
                        if k is not None:
                            e = min(k + 14, len(qb))
                            out.append(f"--- {q.relative_to(root)}:{k + 1} ({name})\n" + "\n".join(f"{j + 1:5} {qb[j][:240]}" for j in range(k, e)))
                            used += e - k
                            break
                hits += 1
                if hits >= 3:
                    break
            if hits >= 3 or used >= lines:
                break
    return "\n".join(out) or "(none found)"


class Asker:
    """Repairer.fallback: one question per statement, through the run's budget, answers cached."""

    def __init__(self, runner, root: Path | None, settings: dict | None = None, log=lambda msg: None):
        self.runner, self.root, self.st, self.log = runner, Path(root) if root else None, {**SETTINGS, **(settings or {})}, log
        self.asked: set[str] = set()
        self.stats = {"calls": 0, "cached": 0, "failed": 0, "spent_usd": 0.0, "answered": 0, "helped": 0,
                      "changes": 0, "statements": 0, "declined": 0, "skipped_cap": 0, "stopped": ""}
        self.answers: list[dict] = []           # what was asked and answered, for a hand check
        self._texts: dict = {}                  # file texts read for slot context, kept for the gate

    def __call__(self, fixer, cand: dict, error: str) -> dict | None:
        fid = str(cand.get("finding") or id(cand))
        if not self.st["on"] or fid in self.asked or self.stats["stopped"]:
            return None
        self.asked.add(fid)
        ans = self._answer(fixer, cand, error)
        if not ans:
            return None
        return self._apply(fixer, cand, error, ans)

    def _answer(self, fixer, cand: dict, error: str) -> dict | None:
        sql = cand.get("baseline_sql") or ""
        tier = str(self.st["model"])
        cdir = cache_dir(self.st)
        key = _key(fixer.engine, sql, error, tier)
        if len(sql) > 12000:        # answers cached before the prompt showed more than 12,000 characters were given less
            key = _key(fixer.engine, sql, error, f"{tier}|sql<={int(self.st['max_sql_chars'])}")
        hit = cdir / f"{key}.json"
        if hit.is_file():
            try:
                self.stats["cached"] += 1
                return json.loads(hit.read_text())
            except (OSError, ValueError):
                pass
        if self.stats["calls"] + self.stats["failed"] >= int(self.st["calls"]):
            self.stats["skipped_cap"] += 1
            return None
        defs = []
        for t in dict.fromkeys(fixer.key(t) for t in cand.get("tables") or []):
            d = fixer.defs.get(t)
            if d is not None:
                defs.append(for_prompt(d.get("create_sql") or "", self.st["max_definition_chars"], "baseline.plan_repair_agent.max_definition_chars"))
        where, code = code_around(self.root, cand.get("site") or {}, int(self.st["code_lines"]))
        prompt = PROMPT.format(engine="ClickHouse" if fixer.engine == "clickhouse" else "PostgreSQL", error=str(error)[:1500],
                               sql=for_prompt(sql, self.st["max_sql_chars"], "baseline.plan_repair_agent.max_sql_chars"), defs="\n\n".join(defs) or "(none)", where=where or "unknown", code=code,
                               slots=slot_context(self.root, cand.get("site") or {}, sql, int(self.st["slot_lines"]),
                                                  int(self.st["files_read"]), self._texts))
        try:
            if hasattr(self.runner, "tell"):
                self.runner.tell(STEP, 1)
            res = self.runner.run(prompt, SCHEMA, self.root or Path("."), model=tier, timeout_s=int(self.st["timeout_s"]),
                                  max_budget_usd=float(self.st["call_usd"]))
        except Exception as e:      # noqa: BLE001 - a failed or refused call: the statement keeps its class
            self.stats["failed"] += 1
            self.stats["spent_usd"] += float(getattr(e, "cost_usd", 0.0) or 0.0)
            if "budget" in str(e).lower() or "limit" in type(e).__name__.lower():
                self.stats["stopped"] = "budget"
            self.log(f"plan repair: the agent's call failed ({type(e).__name__}: {str(e)[:160]})")
            return None
        self.stats["calls"] += 1
        self.stats["spent_usd"] += float(res.cost_usd or 0.0)
        out = res.output if isinstance(res.output, dict) else None
        if out is None:
            return None
        try:
            cdir.mkdir(parents=True, exist_ok=True)
            hit.write_text(json.dumps(out))
        except OSError:
            pass
        return out

    def _apply(self, fixer, cand: dict, error: str, ans: dict) -> dict | None:
        from .plandemand import _plans_or_moves
        self.stats["answered"] += 1
        record = {"finding": cand.get("finding"), "error": str(error)[:300], "why": str(ans.get("why") or "")[:300]}
        stmt = str(ans.get("statement") or "").strip()
        changes = [c for c in ans.get("changes") or [] if isinstance(c, dict) and c.get("kind") in KINDS]
        if not stmt and not changes:
            self.stats["declined"] += 1
            self.answers.append({**record, "result": "declined"})
            return None
        mark = fixer.mark()
        before = {k: (json.loads(json.dumps(cand[k])) if k in cand else None) for k in
                  ("baseline_sql", "params", "assumptions", "baseline_params", "tables", "sql_from")}
        done = []
        if stmt and stmt != cand.get("baseline_sql") and _completes(cand.get("baseline_sql") or "", stmt):
            cand.setdefault("sql_as_found", cand.get("baseline_sql"))
            cand["baseline_sql"], cand["sql_from"] = stmt, "agent"
            cand.setdefault("assumptions", []).append(
                "statement text completed by the agent where the code fills it at run time: assembled, not the code's own text")
            done.append({"kind": "complete_text", "detail": "the parts the code fills at run time written out by the agent"})
        else:
            for c in changes[:8]:
                rep = _one(fixer, cand, c)
                if rep:
                    done.append(rep)
        if done and _plans_or_moves(fixer, cand, error):
            self.stats["helped"] += 1
            self.stats["statements" if done[0]["kind"] == "complete_text" else "changes"] += 1
            self.answers.append({**record, "result": "applied", "done": [d.get("detail") for d in done],
                                 "statement": stmt[:3000] if done[0]["kind"] == "complete_text" else ""})
            return {"kind": "agent", "changes": done, "by": "agent",
                    "detail": "the agent's repair: " + "; ".join(d.get("detail") or d["kind"] for d in done)}
        fixer.restore(mark)
        for k, v in before.items():
            if v is None:
                cand.pop(k, None)
            else:
                cand[k] = v
        self.answers.append({**record, "result": "did_not_help" if done else "not_applicable",
                             "asked": changes[:8], "statement": stmt[:3000]})
        return None


def _completes(found: str, stmt: str) -> bool:
    """The agent's statement keeps every typed parameter of the text as found and fills at least one gap."""
    typed = set(re.findall(r"\{(\w+)\s*:\s*[^{}]+\}", found))
    if not typed <= set(re.findall(r"\{(\w+)\s*:\s*[^{}]+\}", stmt)):
        return False
    from .plangate import _unquoted
    binds = re.compile(r"(?<![\w?])\?(?![\w?])|\$\d+\b")
    if len(binds.findall(_unquoted(stmt))) > len(binds.findall(_unquoted(found))):
        return False            # a bind the found text did not have: nothing would give it a value
    return bool(re.search(r"(?<![\w$])\{[A-Za-z_]\w*\}|«|…|%\(|\$\{", found)) or len(stmt) >= len(found) * 0.6


def _one(fixer, cand: dict, c: dict) -> dict | None:
    kind = c.get("kind")
    table, column, typ = str(c.get("table") or ""), str(c.get("column") or ""), str(c.get("type") or "").strip()
    if kind == "add_column" and column and typ:
        b = fixer.key(table) if table else ""
        if b and b in fixer.defs:
            rep = fixer.add_column(cand, column, table=table)
            if rep and rep.get("type") != typ:
                fixer.undo(rep)
                rep = None
            if rep is None:
                from .definitions import _add_columns
                from .planrepair import _ident, columns_of
                d = fixer.defs[b]
                if column.lower() in columns_of(d):
                    return fixer.retype_column(d["name"], column, typ, "the agent read it so from the code")
                script = _add_columns(d.get("create_sql") or "", d["name"], [f"{_ident(column, fixer.engine)} {typ}"])
                if script != d.get("create_sql") and not fixer._rebuild(b, script):
                    fixer._note(b, f"column {column} added ({typ}, the agent read it so from the code)")
                    return {"kind": "add_column", "table": d["name"], "column": column, "type": typ,
                            "detail": f"{d['name']}.{column} {typ} added (the agent's reading of the code)"}
            return rep
        return None
    if kind == "retype_column" and table and column and typ:
        return fixer.retype_column(table, column, typ, "the agent read it so from the code")
    if kind == "replacing_engine":
        return fixer.replacing_engine(cand)
    if kind == "table_copy" and "." in table:
        return fixer.table_copy(cand, table)
    if kind == "stand_in" and c.get("param") in (cand.get("params") or {}):
        return fixer.stand_in(cand, str(c["param"]), typ or None, c.get("value"), "the agent read it so from the code")
    return None
