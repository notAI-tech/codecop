"""What was looked at, beside what was judged: entry points checked, server code read, and each pass's coverage.

`coverage.repository` counts the query and write sites discovery found; a repository whose ORM or language is not read
then shows a high share of almost nothing. This adds what that number cannot see (repository coverage `checked`):

  entry_points  every non-test entry point discovery knows: whether all, some or none of the statements it reaches were
                judged (`db`), and whether a hunt read its file (`read`). Fully checked = all its statements judged (or
                it reaches none) and a hunt read it.
  code          server source files (tracked, not test, not client or built code, not one-off scripts and migrations)
                and which of them any hunt read; files that use a database or HTTP library yet hold no call site;
                languages with no reader; libraries discovery does not read.
  passes        each pass (database hunt, general hunt, checklist, correctness, likely-issue reviews, proofs): covered of
                what it could cover, and why the rest was not, in a fixed vocabulary (REASONS).
  top           entry points split by how many of their statements were judged (all, some, none) and read by a hunt,
                with the strict "fully checked" count as a detail; statements judged by measurement, server files read;
                and what was not looked at, with the next step.

Text rules over the repository's files only; no repository code runs. Without the repository on this machine the code
measures are `counted: false` and say so. Settings: `[coverage]` (coverage.SETTINGS).
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

# server languages by extension; a language discovery has no reader for is named as such
SERVER_EXT = {".py": "python", ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".ts": "typescript",
              ".mts": "typescript", ".cts": "typescript", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
              ".rb": "ruby", ".ex": "elixir", ".exs": "elixir", ".php": "php", ".cs": "csharp", ".scala": "scala",
              ".clj": "clojure", ".erl": "erlang", ".hs": "haskell", ".fs": "fsharp", ".groovy": "groovy", ".pl": "perl",
              ".cr": "crystal", ".lua": "lua"}
UI_EXT = (".tsx", ".jsx", ".vue", ".svelte", ".astro")
JS_FAMILY = (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs") + UI_EXT     # judged by their package.json
MAX_READ = 400_000
HTTP_USE = {
    ".py": r"^\s*(?:import|from)\s+(?:requests|httpx|aiohttp|urllib3)\b",
    ".go": r"\bhttp\.(?:Get|Post|NewRequest(?:WithContext)?|DefaultClient)\b|&http\.Client\{|resty\.",
    ".ts": r"""from\s+['"](?:axios|got|node-fetch|undici|ky|superagent)['"]|require\(\s*['"](?:axios|got|node-fetch|undici)['"]|\bfetch\(\s*[`'"]https?:""",
    ".java": r"\bjava\.net\.http\b|\bRestTemplate\b|\bWebClient\b|\bokhttp3\b|\bFeignClient\b",
    ".rb": r"\bNet::HTTP\b|\bFaraday\b|\bHTTParty\b|\bRestClient\b",
    ".ex": r"\bHTTPoison\.|\bReq\.(?:get|post|request)|\bTesla\.|\bFinch\.",
    ".rs": r"\breqwest::|\bhyper::Client\b",
    ".php": r"\bGuzzleHttp\b|\bcurl_init\(",
    ".cs": r"\bHttpClient\b",
}
for _e, _s in ((".mts", ".ts"), (".cts", ".ts"), (".js", ".ts"), (".mjs", ".ts"), (".cjs", ".ts"), (".kt", ".java"), (".exs", ".ex")):
    HTTP_USE[_e] = HTTP_USE[_s]
HTTP_RX = {e: re.compile(r, re.M) for e, r in HTTP_USE.items()}
# a database library in a language discovery does not read
DB_OTHER = {".php": r"\bPDO\b|\bmysqli_|Illuminate\\Database|Doctrine\\(?:ORM|DBAL)|\bDB::(?:table|select)|extends\s+Model\b",
            ".cs": r"\bDbContext\b|\bSqlConnection\b|\bNpgsql\b|\bDapper\b|\bEntityFrameworkCore\b",
            ".scala": r"\bslick\.|\bdoobie\.|\bscalikejdbc\b|\bquill\b|java\.sql",
            ".clj": r"next\.jdbc|clojure\.java\.jdbc|honey\.sql|\bkorma\b", ".groovy": r"groovy\.sql|\bGORM\b|java\.sql",
            ".hs": r"Database\.PostgreSQL|Database\.Persist|\bHasql\b", ".erl": r"\bepgsql\b|\bmysql:query"}
DB_OTHER_RX = {e: re.compile(r) for e, r in DB_OTHER.items()}

# why something was not covered: one code, its words and the next step (the console and the API use the codes)
REASONS = {
    "not_run": ("The pass did not run", "run a paid scan (codecop scan with a budget)"),
    "budget": ("Not covered within the budget", "authorize a top-up (codecop scan --top-up --budget N); only what the budget left runs"),
    "not_reached": ("The pass did not reach it", "raise [hunt] passes or budget_usd"),
    "pass_limit": ("The reading passes' limit was reached, budget left", "raise [hunt] more_passes"),
    "no_payoff": ("Reading stopped: each kind's last passes found no lead rated worth doing", "raise [hunt] more_stop_after, or 0 to read while the budget lasts"),
    "other_pass": ("Read by another pass (every server file was read)", "none"),
    "read_once": ("Each reading pass ran once with budget left", "scan again: more reading passes run while the budget lasts"),
    "pr_scope": ("Outside the pull request's change", "scan the whole repository"),
    "area_scope": ("Another area's step", "codecop scan --area <its step>"),
    "no_proof_route": ("No proof route for this language or lead", "unsupported for now: reviewed as a likely issue instead"),
    "time": ("Time limit", "raise the time limit of the pass"),
    "rated_negligible": ("Rated negligible by the hunt", "codecop prove --lead <id>"),
    "bench_measures_it": ("A performance lead: the statement check measures it", "none"),
    "owner_question": ("A question for the owner", "answer it in the console"),
    "same_bug": ("The same bug as a measured lead", "none"),
    "no_answer": ("Asked, no usable answer (no agent, no money left, no line cited)", "scan again with a budget"),
    "reads_not_recorded": ("The pass did not record what it opened (cited files only)", "scan again with this CLI"),
    "not_judged": ("Statements reached but not judged", "see the statements panel's next steps"),
    "not_read": ("No hunt read its file", "raise [hunt] budget_usd or passes"),
    "no_site": ("Uses a database or HTTP library, no call site found", "a reader for its library or language"),
    "no_reader": ("Language with no reader", "unsupported language: ask for a reader"),
    "library_not_read": ("Library discovery does not read", "a reader for the library"),
    "not_measured": ("Statements not judged by measurement", "connect a database or raise the budget"),
    "no_entry_points": ("No entry point found (routes, jobs, consumers)", "an entry-point reader for its framework"),
    "other": ("Other", "see the pass's output"),
    "part_not_asked": ("Not asked for in this scan", "scan with that part too (codecop scan --parts database,code)"),
}
PASSES = (("hunt", "Database hunt", "files"), ("general", "General hunt", "files"), ("checklist", "Checklist pass", "files"),
          ("correctness", "Transactions and races", "write sites"), ("likely", "Likely-issue reviews", "leads"),
          ("proofs", "Proofs", "leads"), ("finders", "Questions at known risk places", "places"))


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _rel(root: Path | None, p: str) -> str:
    p = str(p or "").rpartition(":")[0] if re.search(r":\d+$", str(p or "")) else str(p or "")
    if root is not None and os.path.isabs(p):
        try:
            return Path(p).resolve().relative_to(Path(root).resolve()).as_posix()
        except (OSError, ValueError):
            return ""
    return p[2:] if p.startswith("./") else p


def reason(code: str) -> dict:
    label, step = REASONS.get(code, REASONS["other"])
    return {"code": code, "label": label, "next_step": step}


def classify(text: str) -> str:
    """A pass's own words for why a lead was left (prove.json `left`, likely.json `left`) as a REASONS code."""
    t = (text or "").lower()
    for code, words in (("pr_scope", ("outside the change", "out of scope")), ("same_bug", ("the same bug as",)),
                        ("owner_question", ("question for the owner", "owner_question")),
                        ("no_proof_route", ("no proof route", "not proved by a replica", "needs real")),
                        ("rated_negligible", ("negligible",)), ("bench_measures_it", ("bench measures it", "kind's rule", "kinds' rules")),
                        ("budget", ("budget", "max_items", "money", "spent", "not asked")), ("time", ("time limit", "timed out", "timeout")),
                        ("not_run", ("general prover's", "not run yet"))):
        if any(w in t for w in words):
            return code
    return "other"


# ---- what each hunt read ---------------------------------------------------------------------------------------------

def _lead_files(ld: dict, root: Path | None) -> set[str]:
    out = set()
    for k in ("read_at", "write_at", "act_at", "function_at", "entry_point"):
        if isinstance(ld.get(k), str) and ":" in ld[k]:
            out.add(_rel(root, ld[k]))
    for a in ld.get("more_at") or []:
        if isinstance(a, str) and ":" in a:
            out.add(_rel(root, a))
    return out - {""}


HUNT_FILES = ("hunt.json", "hunt_general.json", "hunt_checklist.json", "prove.json", "prove_general.json", "likely.json")


def hunts_dir(out_dir: Path) -> Path:
    """Where a scan's hunts ran: the out dir itself, else (a multi-engine scan) the engine directory that ran them (the
    engine-independent passes run once, in the first engine), seen from the top or from another engine's directory."""
    out_dir = Path(out_dir)
    if any((out_dir / f).exists() for f in HUNT_FILES[:3]):
        return out_dir
    cands = []
    try:
        if (out_dir / "inventory.json").is_symlink():
            cands = [d for d in sorted(out_dir.parent.iterdir()) if d.is_dir() and d.resolve() != out_dir.resolve()]
        else:
            cands = [d for d in sorted(out_dir.iterdir()) if d.is_dir() and (d / "inventory.json").exists()]
    except OSError:
        return out_dir
    for d in cands:
        if any((d / f).exists() for f in HUNT_FILES[:3]):
            return d
    return out_dir


def _rel_dir(base: Path, d: Path) -> str:
    try:
        return "" if Path(d).resolve() == Path(base).resolve() else os.path.relpath(Path(d).resolve(), Path(base).resolve())
    except (OSError, ValueError):
        return str(d)


def hunt_reads(out_dir: Path, root: Path | None) -> dict[str, dict]:
    """pass -> {ran, files (read or cited), recorded (what it opened was recorded), not_read (its own words), scope}."""
    from . import checklist, generalhunt, hunt
    out: dict[str, dict] = {}
    h = hunt.load(out_dir) or {}
    db_leads = [ld for ld in h.get("leads") or [] if ld.get("pass") != "general" and not str(ld.get("id", "")).startswith(("G", "K", "F"))]
    deps = h.get("deps") or {}
    ran = h.get("source") == "agent" or bool(h.get("passes"))
    files = {_rel(root, f) for f in deps.get("files") or []} | {f for ld in db_leads for f in _lead_files(ld, root)}
    out["hunt"] = {"ran": ran, "files": files - {""}, "recorded": bool(deps.get("reads_known")), "not_read": h.get("not_read") or ""}
    for key, doc in (("general", generalhunt.load(out_dir)), ("checklist", checklist.load(out_dir))):
        doc = doc or {}
        files = {_rel(root, f) for f in doc.get("read_files") or []} | {f for ld in doc.get("leads") or [] for f in _lead_files(ld, root)}
        out[key] = {"ran": bool(doc) and doc.get("source") not in ("file", "skipped") or bool(doc.get("leads")), "files": files - {""},
                    "recorded": "read_files" in doc, "not_read": doc.get("not_read") or "", "skipped": doc.get("skipped") or ""}
    from . import ledger    # what earlier scans read in files unchanged since (ledger.py): read, carried
    got = ledger.read_files(out_dir, root)
    if got:
        out["carried"] = {"ran": True, "files": got, "recorded": True, "not_read": "", "carried": True}
    return out


# ---- server files ------------------------------------------------------------------------------------------------------

def server_files(root: Path, inventory: dict) -> dict | None:
    """{files: {rel: {language, db, http}}, one_off, client, tests} over the repository's tracked source, or None."""
    from .discover import LANG_BY_EXT, list_files
    from .discover import probes
    from .discover.base import is_test_path
    from .gaps import catalogue, LANGS
    from .kinds import clientcode
    from .rank import ONE_OFF_PATH, RUNS_ONCE_PATH
    if root is None or not Path(root).is_dir():
        return None
    root = Path(root)
    try:
        listed = list_files(root)
    except Exception:  # noqa: BLE001
        return None
    from .file_roles import tests
    excluded = tests(inventory)
    site_files = {s.get("file") for s in inventory.get("call_sites") or [] if not s.get("is_test")}
    man = probes.manifests(root)
    libs = [p for p in probes.PROBES if not (probes.DEP.get(p["lib"]) and not re.search(probes.DEP[p["lib"]], man))]
    cat = [e for e in catalogue() if e.get("category") in ("orm", "query_builder", "driver") and e.get("_import") is not None
           and not e.get("handled")]
    files: dict[str, dict] = {}
    counted = Counter()
    for rel in listed:
        ext = os.path.splitext(rel)[1]
        if ext not in SERVER_EXT and not (ext in UI_EXT and rel in site_files):
            continue
        if rel.endswith(".d.ts"):
            continue
        if rel in excluded or is_test_path(rel) or probes.TEST.search(rel):
            counted["tests"] += 1
            continue
        if rel not in site_files:
            if RUNS_ONCE_PATH.search(rel) or ONE_OFF_PATH.search(rel):
                counted["one_off"] += 1
                continue
            if clientcode.FRONT_END_TREE.search(rel) or clientcode.reason(root, rel):
                counted["client"] += 1
                continue
        try:
            with open(root / rel, encoding="utf-8", errors="replace") as fh:
                text = fh.read(MAX_READ)
        except OSError:
            continue
        if rel not in site_files and (clientcode.browser_source(text) or ext in JS_FAMILY and clientcode.front_end_package(root, rel)
                                      and not clientcode.SERVER_SOURCE.search(text)):
            counted["client"] += 1
            continue
        db = ""
        for p in libs:      # the library's call shape, not its import alone (error mappers and type imports send nothing)
            if ext in p["ext"] and (p["need"] is None or p["need"].search(text)) and p["rx"].search(text):
                db = p["lib"]
                break
        if not db:
            for e in cat:
                if ext in LANGS.get(e["ecosystem"], ()) and e["_import"].search(text):
                    db = e["key"]
                    break
        if not db and ext in DB_OTHER_RX and DB_OTHER_RX[ext].search(text):
            db = SERVER_EXT[ext]
        http = bool(HTTP_RX.get(ext) and HTTP_RX[ext].search(text))
        lang = SERVER_EXT.get(ext) or "typescript"
        reader = (LANG_BY_EXT.get(ext) or ("typescript" if ext in (".js", ".mjs", ".cjs") else "")) != ""
        files[rel] = {"language": lang, "reader": reader, "db": db, "http": http}
    return {"files": files, **{k: counted.get(k, 0) for k in ("tests", "one_off", "client")}}


LANG_WORDS = {"php": "PHP", "csharp": "C#", "fsharp": "F#", "javascript": "JavaScript", "typescript": "TypeScript"}


def unread(root: Path | None, inventory: dict, sf: dict | None = None, scope_files: set[str] | None = None) -> dict | None:
    """The server files in a language with no reader (server_files: the same files and the same reader flag `codecop
    coverage` counts as "language with no reader"), against the source files the readers scanned: {languages [{language,
    files}], files, source_files_read, source_files, share, majority, in_change, line}. None when every server file has a
    reader or the repository is not on disk."""
    sf = sf if sf is not None else server_files(root, inventory) if root is not None else None
    if sf is None:
        return None
    s = inventory.get("summary") or {}
    no_reader = set(s.get("languages_without_extractor") or [])
    gone = {rel: f["language"] for rel, f in sf["files"].items() if not f["reader"] or f["language"] in no_reader}
    if not gone:
        return None
    by = Counter(gone.values())
    n, read = len(gone), int(s.get("source_files") or s.get("files_scanned") or 0)
    total = n + read
    langs = [{"language": k, "files": v} for k, v in by.most_common()]
    named = ", ".join(f"{v:,} {LANG_WORDS.get(k, k.capitalize())}" for k, v in by.most_common())
    out = {"languages": langs, "files": n, "source_files_read": read, "source_files": total, "share": round(n / total, 4) if total else 1.0,
           "majority": 2 * n > total,
           "in_change": sum(1 for rel in gone if rel in scope_files) if scope_files is not None else None,
           "line": f"Not read: {named} files (no reader for {'this language' if len(by) == 1 else 'these languages'}). "
                   f"This scan covers {read:,} of {total:,} source files."}
    return out


# ---- the parts ---------------------------------------------------------------------------------------------------------

def _entry_points(inventory: dict, rows: list[dict], read_any: set[str] | None, scope_files: set[str] | None, cap: int,
                  money: bool | str = False, db_asked: bool = True) -> dict:
    """`money`: the hunts followed a reading plan, or the plan left them out, so an entry point no hunt read was not
    reached for budget (huntplan). `db_asked` false (a `--parts code` scan): its statements are not asked for, so read
    alone checks it."""
    key = lambda o: (o.get("kind"), o.get("name"), o.get("file"), o.get("line"))  # noqa: E731
    listed = [e for e in inventory.get("entry_points") or [] if e.get("kind") != "test"]
    row_of = {r["id"]: r for r in rows if r.get("id")}
    reach: dict[tuple, set[str]] = {}
    seen_any: dict[tuple, set[str]] = {}
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("role") == "test" or not s.get("id"):
            continue
        for o in s.get("origins") or []:
            seen_any.setdefault(key(o), set()).add(s["id"])
            if s["id"] in row_of:
                reach.setdefault(key(o), set()).add(s["id"])
    out_rows = []
    counts = Counter()
    by_kind: dict[str, Counter] = {}
    for e in listed:
        k = key(e)
        ids = reach.get(k) or set()
        unseen = max(0, int(e.get("sites") or 0) - len(seen_any.get(k) or ()))
        judged = sum(1 for i in ids if row_of[i]["state"] != "not_judged")
        measured = sum(1 for i in ids if row_of[i]["measured"])
        if not ids and not unseen:
            db = "no_statements"
        elif judged == len(ids) and not unseen:
            db = "all"
        elif judged:
            db = "some"
        else:
            db = "none"
        # read: a hunt opened the code that sends its statements (a route table alone is not its handler), else its own file
        own = {row_of[i]["file"] for i in ids} or {e.get("file")}
        read = None if read_any is None else bool(own & read_any)
        checked = (db in ("all", "no_statements") or not db_asked) and read is True
        why = ""
        if not checked:
            if db in ("some", "none") and db_asked:
                why = Counter(row_of[i]["reason"] for i in ids if row_of[i]["state"] == "not_judged").most_common(1)
                why = why[0][0] if why else "not_judged"
            elif scope_files is not None and e.get("file") not in scope_files:
                why = "pr_scope"
            elif money:
                why = money if isinstance(money, str) else "budget"
            elif read_any is None:
                why = "not_run"
            else:
                why = "not_read"
        counts[db] += 1
        counts["why:" + why] += bool(why)
        counts["not_read_budget"] += money in (True, "budget") and read is not True and not (scope_files is not None and e.get("file") not in scope_files)
        counts["read"] += read is True
        counts["checked"] += checked
        bk = by_kind.setdefault(e.get("kind") or "other", Counter())
        bk["total"] += 1
        bk["checked"] += checked
        bk[db] += 1
        out_rows.append({"kind": e.get("kind") or "", "name": str(e.get("name") or "")[:160], "file": e.get("file") or "",
                         "line": e.get("line"), "statements": len(ids) + unseen, "judged": judged, "measured": measured,
                         "unseen": unseen, "db": db, "read": read, "checked": checked, "why": why})
    out_rows.sort(key=lambda r: (r["checked"], {"none": 0, "some": 1, "all": 2, "no_statements": 3}[r["db"]], -r["statements"], r["file"]))
    return {"total": len(listed), "checked": counts["checked"], "read": counts["read"], "hunt_ran": read_any is not None,
            **{f"db_{k}": counts[k] for k in ("all", "some", "none", "no_statements")},
            "by_kind": {k: dict(v) for k, v in sorted(by_kind.items(), key=lambda kv: -kv[1]["total"])},
            "by_why": {k[4:]: v for k, v in counts.items() if k.startswith("why:") and v}, "not_read_budget": counts["not_read_budget"],
            "rows": out_rows[:cap], "rows_cut": max(0, len(out_rows) - cap)}


def _code(inventory: dict, sf: dict | None, reads: dict[str, dict], scope_files: set[str] | None, cap: int) -> dict:
    s = inventory.get("summary") or {}
    unread_libs = [{"name": g.get("name") or "", "label": g.get("label") or "", "files": int(g.get("files") or 0), "sites": int(g.get("sites") or 0)}
                   for g in s.get("unread_libraries") or [] if g.get("category") in ("orm", "query_builder", "driver") and (g.get("files") or g.get("sites"))]
    probes_d = inventory.get("probes") if isinstance(inventory.get("probes"), dict) else {}
    missed_by_lib = {k: int(v.get("missed_new", v.get("missed", 0)) or 0) for k, v in (probes_d.get("by_library") or {}).items()}
    missed_by_lib = {k: v for k, v in missed_by_lib.items() if v}
    no_reader_langs = list(s.get("languages_without_extractor") or [])
    if sf is None:
        return {"counted": False, "server_files": 0, "read": 0, "unread_libraries": unread_libs, "missed_by_library": missed_by_lib,
                "languages": [{"language": x, "files": None, "reader": False} for x in no_reader_langs], "data_files_no_site": 0,
                "not_read": [], "no_site": []}
    files = sf["files"]
    read_any = set().union(*(r["files"] for r in reads.values())) if reads else set()
    site_files = {x.get("file") for x in inventory.get("call_sites") or []}
    outbound = {x.get("file") for x in inventory.get("outbound_calls") or []}
    langs: dict[str, dict] = {}
    for rel, f in files.items():
        lg = langs.setdefault(f["language"], {"language": f["language"], "files": 0, "read": 0, "reader": f["reader"], "with_sites": 0})
        lg["files"] += 1
        lg["read"] += rel in read_any
        lg["with_sites"] += rel in site_files
    for x in no_reader_langs:
        if x in langs:
            langs[x]["reader"] = False
    no_site = []
    for rel, f in files.items():
        lib = f["db"] if f["db"] and rel not in site_files else ""
        http = f["http"] and rel not in outbound and rel not in site_files
        if lib or http:
            no_site.append({"file": rel, "library": lib or "http client", "kind": "database" if lib else "http",
                            "language": f["language"], "reader": f["reader"], "read": rel in read_any})
    no_site.sort(key=lambda x: (x["kind"] != "database", x["read"], x["file"]))
    not_read = sorted((rel for rel in files if rel not in read_any), key=lambda r: (r not in site_files, r))
    scope = None
    if scope_files is not None:
        in_scope = [r for r in files if r in scope_files]
        scope = {"files": len(in_scope), "read": sum(1 for r in in_scope if r in read_any)}
    return {"counted": True, "server_files": len(files), "read": sum(1 for r in files if r in read_any),
            "with_sites": sum(1 for r in files if r in site_files), "set_apart": {k: sf[k] for k in ("tests", "one_off", "client")},
            "languages": sorted(langs.values(), key=lambda x: -x["files"]), "unread_libraries": unread_libs, "missed_by_library": missed_by_lib,
            "data_files_no_site": sum(1 for x in no_site if x["kind"] == "database"), "http_files_no_site": sum(1 for x in no_site if x["kind"] == "http"),
            "no_site": no_site[:cap], "not_read": [{"file": r, "with_sites": r in site_files} for r in not_read[:cap]],
            "not_read_cut": max(0, len(not_read) - cap), "scope": scope}


def _passes(out_dir: Path, inventory: dict, rows: list[dict], reads: dict[str, dict], sf: dict | None,
            scope_files: set[str] | None, money: dict | None = None) -> list[dict]:
    """`money`: pass -> True when it followed a reading plan (what it did not reach: budget) or the plan left it out."""
    money = money or {}
    from . import hunt, likely
    from .rank import site_role
    files = set((sf or {}).get("files") or {})
    out = []
    for key, label, unit in PASSES[:3]:
        r = reads.get(key) or {}
        if not r.get("ran"):
            code = r.get("skipped") if r.get("skipped") in REASONS else "budget" if money.get(key) else "not_run"
            out.append({"key": key, "label": label, "unit": unit, "ran": False, "covered": 0, "of": len(files) if sf else None,
                        "reasons": [{**reason(code), "count": len(files) if sf else None}]})
            continue
        got = len(r["files"] & files) if sf else len(r["files"])
        rest = len(files) - got if sf else None
        why = "pr_scope" if scope_files is not None else "other_pass" if _all_read(out_dir) else unread_why(out_dir, money) \
            if money.get(key) else "not_reached"
        reasons = [{**reason(why), "count": rest}] if rest else []
        if not r.get("recorded"):
            reasons.append({**reason("reads_not_recorded"), "count": None})
        out.append({"key": key, "label": label, "unit": unit, "ran": True, "covered": got, "of": len(files) if sf else None,
                    "own_words": str(r.get("not_read") or "")[:400], "reasons": reasons})
    # correctness: the write sites (not run-once code) whose file the database hunt read, or a transaction rule examined
    site_of = {s.get("id"): s for s in inventory.get("call_sites") or []}
    writes = [r for r in rows if r.get("kind") == "write" and site_role(site_of.get(r.get("id")) or {"file": r.get("file") or ""}) != "migration"]
    tx = _load(Path(out_dir) / "kinds" / "transaction.json") or {}
    tx_files = {c.get("file") for c in tx.get("candidates") or []} | {(f.get("site") or {}).get("file") for f in tx.get("findings") or []}
    db_read = (reads.get("hunt") or {}).get("files") or set()
    ran = bool((reads.get("hunt") or {}).get("ran")) or bool(tx)
    covered = sum(1 for w in writes if w.get("file") in db_read or w.get("file") in tx_files)
    rest = len(writes) - covered
    why = "not_run" if not ran else "pr_scope" if scope_files is not None else "not_reached"
    out.append({"key": "correctness", "label": "Transactions and races", "unit": "write sites", "ran": ran, "covered": covered,
                "of": len(writes), "reasons": [{**reason(why), "count": rest}] if rest else []})
    # leads: proofs attempted, and the likely-issue reviews of the leads no sandbox measured
    v = hunt.view(out_dir) or {}
    leads = [ld for ld in v.get("leads") or []]
    proved, left = 0, Counter()
    pg = _load(Path(out_dir) / "prove_general.json") or {}
    pg_tried = {str(x.get("lead")) for x in (pg.get("leads") or {}).values() if isinstance(x, dict)}
    pg_left = pg.get("left") or {}
    p_left = (_load(Path(out_dir) / "prove.json") or {}).get("left") or {}
    prove_ran = bool(pg) or (Path(out_dir) / "prove.json").exists()
    unmeasured = []
    for ld in leads:
        o = ld.get("outcome") or {}
        tried = o.get("state") not in (None, "not_judged") or bool(ld.get("proof")) or ld.get("id") in pg_tried
        if tried:
            proved += 1
            if o.get("state") in (None, "not_judged"):
                unmeasured.append(ld)
            continue
        unmeasured.append(ld)
        words = pg_left.get(ld.get("id")) or ld.get("not_proved") or p_left.get(ld.get("id")) or ""
        left[classify(words) if words else "not_run" if not prove_ran else classify(o.get("why") or "")] += 1
    oos = len((hunt.load(out_dir) or {}).get("out_of_scope") or [])
    if oos:
        left["pr_scope"] += oos
    out.append({"key": "proofs", "label": "Proofs", "unit": "leads", "ran": bool(leads), "covered": proved, "of": len(leads) + oos,
                "reasons": [{**reason(k), "count": n} for k, n in left.most_common()]})
    lk = likely.load(out_dir)
    lleft = (lk or {}).get("left") or {}
    reviewed, why_not = 0, Counter()
    for ld in unmeasured:
        verdict = (ld.get("likely") or {}).get("verdict")
        if verdict and verdict != "not_reviewed":
            reviewed += 1
        elif lk is None:
            why_not["not_run"] += 1
        else:
            why_not[classify(lleft[ld["id"]]) if lleft.get(ld.get("id")) else "no_answer" if verdict == "not_reviewed" else "budget"] += 1
    out.append({"key": "likely", "label": "Likely-issue reviews", "unit": "leads", "ran": lk is not None, "covered": reviewed,
                "of": len(unmeasured), "reasons": [{**reason(k), "count": n} for k, n in why_not.most_common()]})
    # the finders' questions (finders/ask.py): places asked of places listed, each place not asked with its reason
    try:
        from .finders import ask as finder_ask
        fc = finder_ask.summary(out_dir)
    except Exception:       # noqa: BLE001
        fc = None
    if fc:
        t = fc["total"]
        out.append({"key": "finders", "label": "Questions at known risk places", "unit": "places", "ran": bool(fc.get("ran")) or bool(t["asked"]),
                    "covered": t["asked"], "of": t["listed"], "raised": t["raised"],
                    "reasons": [{**reason(k), "count": n} for k, n in sorted((fc.get("not_asked_why") or {}).items(), key=lambda x: -x[1])]})
    order = [p[0] for p in PASSES]
    return sorted(out, key=lambda p: order.index(p["key"]))


def compute(inventory: dict, rows: list[dict], out_dir: Path, root: Path | None, settings: dict | None = None,
            judged: dict | None = None) -> dict:
    """The `checked` object of the repository coverage. `rows`: coverage.repository's site rows; `judged`: its counts."""
    from .coverage import SETTINGS
    st = {**SETTINGS, **(settings or {})}
    cap = int(st.get("list_rows") or 0) or 10**9
    if root is None:
        r = (inventory.get("repo") or {}).get("root") or ""
        root = Path(r) if r and Path(r).is_dir() else None
    scope_doc = _load(Path(out_dir) / "hunt_scope.json")
    scope_files = set((scope_doc or {}).get("places") or {}) if isinstance(scope_doc, dict) else None
    # a multi-engine scan: the hunts run in one engine's out dir; their reading is the repository's (hunts_dir)
    src = hunts_dir(out_dir)
    reads = hunt_reads(src, root)
    ran = {k: v for k, v in reads.items() if v["ran"]}
    read_any = set().union(*(v["files"] for v in ran.values())) if ran else None
    no_pass_now = not any(k != "carried" for k in ran)     # no pass of this scan ran (what is read is carried, ledger.py)
    sf = server_files(root, inventory) if root is not None else None
    money = _money(src, scope_files)
    from . import scanparts     # `--parts`: a part not asked for is not counted as uncovered
    shown = scanparts.shown(out_dir)
    ep = _entry_points(inventory, rows, read_any, scope_files, cap, money=_entry_money(money) and unread_why(src, money),
                       db_asked=shown is None or "database" in shown)
    code = _code(inventory, sf, ran, scope_files, cap)
    passes = _passes(src, inventory, rows, reads, sf, scope_files, money)
    j = judged or {}
    sites, measured = int(j.get("sites") or 0), int(j.get("judged_measured") or 0)
    gaps = []
    if not ep["total"] and code["server_files"]:
        gaps.append({"what": "entry_points", "count": code["server_files"], "unit": "server files with no entry point found", **reason("no_entry_points")})
    if ep["total"] - ep["checked"]:
        why = Counter(r["why"] for r in ep["rows"] if not r["checked"]).most_common(1)
        code_ = "not_run" if no_pass_now and not _entry_money(money) else why[0][0] if why else "not_judged"
        if code_ in REASONS:
            g = reason(code_)
        else:
            from . import coverage_reasons as R
            g = {"code": code_, "label": R.get(code_).label, "next_step": R.get(code_).next_step}
        gaps.append({"what": "entry_points", "count": ep["total"] - ep["checked"], "unit": "entry points not fully checked",
                     **g, "label": f"largest reason: {g['label']}"})
    if sites - measured:
        g = {"what": "statements", "count": sites - measured, "unit": "statements not judged by measurement", **reason("not_measured")}
        if j.get("top_reason"):
            from . import coverage_reasons as R
            top_r = R.get(j["top_reason"])
            g.update({"code": top_r.code, "label": f"largest reason: {top_r.label}", "next_step": top_r.next_step})
        gaps.append(g)
    if code["counted"] and code["server_files"] - code["read"]:
        gaps.append({"what": "code", "count": code["server_files"] - code["read"], "unit": "server files",
                     **reason("pr_scope" if scope_files is not None else unread_why(src, money) if _entry_money(money) else "not_run" if no_pass_now
                 else "not_reached")})
    if code.get("data_files_no_site"):
        gaps.append({"what": "data_files", "count": code["data_files_no_site"], "unit": "files using a database library, no call site", **reason("no_site")})
    nr = [x for x in code["languages"] if not x["reader"] and (x["files"] or x["files"] is None)]
    if nr:
        gaps.append({"what": "languages", "count": sum(x["files"] or 0 for x in nr), "unit": "files in " + ", ".join(x["language"] for x in nr),
                     **reason("no_reader")})
    libs = code["unread_libraries"]
    missed = sum(code["missed_by_library"].values())
    if libs or missed:
        names = [x["name"] for x in libs] + list(code["missed_by_library"])
        gaps.append({"what": "libraries", "count": sum(x["sites"] for x in libs) + missed, "unit": "call sites in " + ", ".join(names[:6]),
                     **reason("library_not_read")})
    top = {"entry_points": {"checked": ep["checked"], "total": ep["total"], "hunt_ran": ep["hunt_ran"], "read": ep["read"],
                            **{k: ep[f"db_{k}"] for k in ("all", "some", "none", "no_statements")}},
           "statements": {"measured": measured, "judged": int(j.get("judged") or 0), "total": sites},
           "code": {"read": code["read"], "total": code["server_files"], "counted": code["counted"]},
           "not_looked_at": gaps}
    out = {"schema_version": 1, "top": top, "entry_points": ep, "code": code, "passes": passes,
           # the out dir the hunts' reading came from (relative to this one: "" itself, "clickhouse" an engine's dir)
           "hunts_from": _rel_dir(out_dir, src),
           "scope": {"mode": "changed_since", "files": len(scope_files)} if scope_files is not None else None,
           "reasons": [{"code": k, "label": v[0], "next_step": v[1]} for k, v in REASONS.items()]}
    from . import census     # the independent list (census.py), when one was read: found / checked against it
    cdoc = census.load(src) or census.load(out_dir)
    if cdoc:
        out["census"] = census.compare(inventory, cdoc, {r["id"] for r in rows if r.get("id") and r.get("state") != "not_judged"},
                                       read_any, root=root)
        top["census"] = {k: out["census"][k] for k in ("files", "entry", "db")}
    scanparts.mark_coverage(out, out_dir)
    try:    # the coverage ledger (ledger.py): this scan recorded, and the figures over the scans of this repository
        from . import ledger
        ledger.record(src, root, rows, reads, inventory)
        out["ledger"] = ledger.summary(src, root, rows, reads, set(sf["files"]) if sf else None, None)
    except Exception:  # noqa: BLE001 - the coverage is counted without it
        out["ledger"] = None
    try:
        # the size plan (sizeplan.py): the steps, busiest area first, each with its estimate, state and figures
        from . import sizeplan
        full = sizeplan.build(out_dir, root, None, rows=rows)
        out["plan"] = sizeplan.for_bundle(full, sizeplan.settings_of(_config_of(root))["plan_areas_listed"])
        if full:
            sizeplan.write(out_dir, full)
    except Exception:  # noqa: BLE001 - the coverage is counted without it
        out["plan"] = None
    if out.get("ledger") and out.get("plan"):
        try:
            from . import ledger
            ledger.mark_areas(src, root, out["plan"])
        except Exception:  # noqa: BLE001 - the coverage is counted without it
            pass
    if out.get("ledger") and out.get("plan") and out["plan"].get("size") == "large":
        areas = [x for x in out["plan"].get("steps") or [] if x.get("key") != "wins"]
        out["ledger"]["areas"] = int(out["plan"].get("areas") or len(areas))
        out["ledger"]["areas_left"] = out["ledger"]["areas"] - sum(1 for x in areas if x.get("state") == "done")
    if out.get("ledger"):
        top["ledger"] = {k: out["ledger"][k] for k in ("statements", "code", "areas_left")}
    try:
        from . import topup
        out["budget"] = topup.parts(out_dir, root, out)
    except Exception:  # noqa: BLE001 - the coverage is counted without it
        out["budget"] = None
    return out


def _config_of(root: Path | None) -> dict:
    if root is None:
        return {}
    try:
        from .cli import load_config
        return load_config(Path(root)) or {}
    except Exception:  # noqa: BLE001
        return {}


def _money(out_dir: Path, scope_files: set[str] | None) -> dict:
    """pass -> whether what it did not read is for money: it followed a reading plan (huntplan; the rest is what its
    reading budget did not reach) or the run's plan left it out (agent_plan.json, `fits` false)."""
    if scope_files is not None:
        return {}
    out = {}
    for key, name in (("hunt", "hunt.json"), ("general", "hunt_general.json"), ("checklist", "hunt_checklist.json")):
        doc = _load(Path(out_dir) / name) or {}
        out[key] = "plan" if isinstance(doc.get("plan"), dict) and doc["plan"].get("listed") else ""
    plan = _load(Path(out_dir) / "agent_plan.json") or {}
    for it in plan.get("queue") or []:
        k, name = {"hunt": ("hunt", "hunt.json"), "hunt_general": ("general", "hunt_general.json"),
                   "hunt_checklist": ("checklist", "hunt_checklist.json")}.get(it.get("kind"), ("", ""))
        if k and it.get("fits") is False and (_load(Path(out_dir) / name) or {}).get("source") != "agent":
            out[k] = "left_out"
    return out


def unread_why(out_dir: Path, money: dict) -> str:
    """Why server files a pass could read stay unread: the reading passes after the planned ones stopped at their limit
    (`pass_limit`), for money (`budget`) or when they stopped paying off (`no_payoff`, readmore.py); with none, `budget` only when the budget was the limit (the plan
    left passes out, or the run stopped for budget), else `read_once` (each pass ran once with budget left)."""
    from . import readmore
    got = readmore.why_unread(out_dir)
    if got:
        return got
    plan = _load(Path(out_dir) / "agent_plan.json") or {}
    if plan.get("over_budget") or (plan.get("after") or {}).get("stopped_by_budget") or any(v == "left_out" for v in money.values()):
        return "budget"
    return "read_once" if plan else "budget"


def _all_read(out_dir: Path) -> bool:
    from . import readmore
    return str((readmore.load(out_dir) or {}).get("stopped") or "") == "all_read"


def _entry_money(money: dict) -> bool:
    """An entry point no hunt read was left for money: a pass followed the reading plan and did not reach it, or the plan
    left the database or general hunt out (the checklist alone left out does not say why the others did not read it)."""
    return any(v == "plan" for v in money.values()) or any(money.get(k) for k in ("hunt", "general"))


def fit(cov: dict, max_bytes: int) -> dict:
    """The coverage object with `checked`'s lists cut (counts kept, `rows_cut` / `not_read_cut` raised) until it is at
    most max_bytes as JSON: the server keeps a coverage object only under its size limit."""
    ch = (cov.get("repository") or {}).get("checked") if isinstance(cov.get("repository"), dict) else None
    while ch and len(json.dumps(cov, ensure_ascii=False)) > max_bytes:
        lists = [(ch["entry_points"], "rows", "rows_cut"), (ch["code"], "not_read", "not_read_cut"), (ch["code"], "no_site", "")]
        longest = max(lists, key=lambda t: len(t[0].get(t[1]) or []))
        rows = longest[0].get(longest[1]) or []
        if not rows:
            break
        keep = len(rows) // 2
        if longest[2]:
            longest[0][longest[2]] = int(longest[0].get(longest[2]) or 0) + len(rows) - keep
        longest[0][longest[1]] = rows[:keep]
    return cov


def split(e: dict) -> str:
    """The entry points as the top line shows them on every surface: how many of their statements were judged, and read."""
    rest = f" · reach no statement {e.get('no_statements', 0):,}" if e.get("no_statements") else ""
    return (f"all statements judged {e.get('all', 0):,} · some {e.get('some', 0):,} · none {e.get('none', 0):,}{rest} · "
            f"read by a hunt {e.get('read', 0):,} of {e.get('total', 0):,}")


def text_lines(ch: dict) -> list[str]:
    """`codecop coverage`: the top line and the passes."""
    t = ch["top"]
    e, s, c = t["entry_points"], t["statements"], t["code"]
    code = f"{c['read']:,} of {c['total']:,} server files read" if c["counted"] else "server files not counted (repository not on this machine; pass --repo)"
    e = {**{k: ch["entry_points"].get(f"db_{k}", 0) for k in ("all", "some", "none", "no_statements")},
         "read": ch["entry_points"].get("read", 0), **e}
    lines = [f"Entry points  {split(e)}",
             f"  {s['measured']:,} of {s['total']:,} statements judged by measurement · {code} · "
             f"{e['checked']:,} entry points fully checked (all judged and read)"]
    if ch.get("ledger"):
        from .ledger import line as ledger_line
        lines.append("  " + ledger_line(ch["ledger"]))
    if ch.get("census"):
        from .census import line as census_line
        lines.append("  " + census_line(ch["census"]))
    for g in t["not_looked_at"]:
        lines.append(f"  not looked at: {g['count']:,} {g['unit']} - {g['label'].lower()}; next: {g['next_step']}")
    from .sizeplan import coverage_lines
    from .topup import lines as budget_lines
    lines += coverage_lines(ch.get("plan"))
    lines += budget_lines(ch.get("budget"))
    lines.append("")
    lines.append(f"{'pass':<26}{'covered':>9}{'of':>9}  unit          why not")
    for p in ch["passes"]:
        of = f"{p['of']:,}" if p.get("of") is not None else "?"
        why = ", ".join(f"{r['label'].lower()}" + (f" {r['count']:,}" if r.get("count") else "") for r in p["reasons"][:3])
        lines.append(f"  {p['label']:<24}{p['covered']:>9,}{of:>9}  {p['unit']:<13} {why}")
    return lines
