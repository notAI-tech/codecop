"""The lead prover: for a hunt lead no verifier measured, one read-only agent call writes a replica of the suspect code path
(schema slice, one request's program, the program with a fix, an end-state check; SQLite SQL, SQL for psql or mongosh JS, every
statement cited to the code), the sandbox measures it (kinds/transaction/replica.py: the transaction kind's PostgreSQL
sandbox, isolated SQLite container or the MongoDB engine sandbox as a one-node replica set, never the host, never repository code), automatic gates
compare it with the scan's inventory and the repository (replica_check.py), and a second, separate read-only agent
reviews whether the replica is faithful to the code (it never sees the measurement).

A lead is Proven (fixed, a Correctness bug; "Fails at scale" in size mode) only with all three: the measurement shows the
bug before the fix, gone after it, the end state equal to a serial run; the gates pass; the reviewer says FAITHFUL. A
measurement without the review is "Measured, not reviewed yet". A faithful reproduction can survive a rejected
repair. An uncertain reference result leaves a question for the owner. A failed gate or unfaithful original stays proposed. Tenancy, performance and time-limit leads are never
proved here (they stay proposed, not measured). No new label or state.

Settings: `[hunt]` prove, prove_matters (the hunt's ratings proved; others on demand), prove_tier, review_tier,
prove_budget_usd (every prover, repair and review call), max_prove_leads, prove_attempts, prove_call_usd, prove_parallel,
prove_sessions_max, prove_repeats, prove_max_attempts, prove_seconds, prove_tool_calls, review_tool_calls, reuse. Spending
goes through the run's budget and ledger (queue kind `prove`); a scan that asks nothing never proves. Records are kept in
`<out>/prove.json` by lead and prompt version, with a hash of everything they depend on (proofdeps.py): a later scan
reuses one while none of it changed, says so with the run it came from, and proves it again when anything did.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import budget

FILE = "prove.json"
PROMPT_VERSION = "prove-3"
REVIEW_VERSION = "replica-review-4"
KEY_VERSION = "prove-1"     # a lead's place in prove.json: a new prompt proves it again (extra_of) but keeps its place
MEASURE_VERSION = "oracle-on-seed"     # how the harness measures: a stored replica measured another way is measured again (free)
# leads a replica cannot settle: who may call is the owner's question (tenancy), performance is the bench's, and a time
# limit needs real round trips (DESIGN: stays proposed, not measured)
NOT_PROVED = {"tenancy": "tenancy: who may call is the owner's question (the tenancy rule asks it)",
              "perf": "performance: the bench measures it", "long_transaction": "a time limit needs real round trips; not proved by a replica"}
ORDER = {"check_then_insert": 0, "read_modify_write": 0, "next_number": 0, "act_without_claim": 0, "other": 1, "capped_read": 2, "id_list": 3}
VERDICTS = ("proven", "not_reproduced", "could_not_build", "set_aside", "not_reviewed", "fix_not_proven", "owner_question")
VERDICT_WORDS = {"proven": "proven", "not_reproduced": "not reproduced", "could_not_build": "could not build",
                 "set_aside": "set aside (gate or review)", "not_reviewed": "measured, not reviewed yet",
                 "fix_not_proven": "failure reproduced, repair not verified",
                 "owner_question": "expected behavior needs confirmation"}
INTENT = re.compile(r"(?:--|//)\s*intent:\s*(\S+)")
FILE_CAP = 12000

_F = {"type": "string"}
SCHEMA = {"type": "object", "properties": {
    "engine": {"type": "string", "enum": ["postgres", "mongodb", "sqlite"]}, "mode": {"type": "string", "enum": ["concurrent", "single", "size"]},
    "sessions": {"type": "integer"}, "gap_ms": {"type": "number"}, "isolation": {"type": "string"},
    "retry_states": {"type": "array", "items": {"type": "string"}}, "max_attempts": {"type": "integer"},
    "sizes": {"type": "array", "items": {"type": "integer"}}, "assumptions": {"type": "array", "items": {"type": "string"}},
    "files": {"type": "object", "properties": {k: _F for k in ("schema", "seed", "before", "after", "after_schema", "check", "oracle")}},
    "notes": {"type": "string"}, "fix": {"type": "string"}, "opinion": {"type": "string"}, "cannot_build": {"type": "string"},
    "likelihood": {"type": "string"}},
    "required": ["engine", "mode", "files", "notes"]}
REVIEW_PARTS = ("before_fidelity", "oracle_fidelity", "after_fidelity")
FIDELITY = ("FAITHFUL", "UNFAITHFUL", "UNSURE")
REVIEW_SCHEMA = {"type": "object", "properties": {
    **{key: {"type": "string", "enum": list(FIDELITY)} for key in ("verdict", *REVIEW_PARTS)},
    "differences": {"type": "array", "items": {"type": "object", "properties": {
        "what": {"type": "string"}, "at": {"type": "string", "description": "repository path:line that shows it"},
        "effect": {"type": "string", "enum": ["create", "hide", "none"]}}, "required": ["what", "effect"]}},
    "caveats": {"type": "array", "items": {"type": "string"}}}, "required": ["verdict", *REVIEW_PARTS]}

budget.register_queue_kind("prove", step="prove", label="replica of a lead, measured and reviewed", next_step="ask_agent_to_prove",
                           items_per_call=1, cost=(0.6, 1.2))


def now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(out_dir: Path) -> dict:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        doc = None
    return doc if isinstance(doc, dict) and isinstance(doc.get("leads"), dict) else {"schema_version": 1, "leads": {}}


def save(out_dir: Path, doc: dict) -> None:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def key_of(lead: dict, commit: str) -> str:
    """A lead's place in prove.json: its title and locations with the prompt version (commit "": a record reused by
    content, proofdeps.py; a commit: how records were kept before, found for that commit only)."""
    raw = json.dumps([lead.get(k) for k in ("title", "read_at", "write_at", "act_at", "entry_point")] + [commit, KEY_VERSION], default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def extra_of(settings: dict, kind_settings: dict | None) -> list:
    """What a proof's reuse depends on besides the code: the prompt versions and the settings the measurement ran under."""
    keep = ("prove_sessions_max", "prove_repeats", "prove_max_attempts", "prove_seconds", "review", "prove_serial_orders")
    return [PROMPT_VERSION, REVIEW_VERSION, {k: settings.get(k) for k in keep}, kind_settings or {}]


def where(out_dir: Path) -> tuple[Path | None, dict, str]:
    """(the repository root, the inventory, its commit) of an out dir."""
    try:
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        inv = {}
    repo = inv.get("repo") or {}
    return (Path(repo["root"]) if repo.get("root") else None), inv, str(repo.get("commit") or "")


def stored(doc: dict, ld: dict, commit: str, root: Path | None, inventory: dict, extra=None) -> dict | None:
    """A lead's stored record when it still holds for this code: nothing it depends on changed (proofdeps.unchanged;
    `extra` None: under the settings it ran with). A record with no replica yet (the prover was not asked), or one kept
    by commit before, is found for its commit only. A changed dependency never reuses a verdict."""
    from . import proofdeps
    rec = doc["leads"].get(key_of(ld, ""))
    if rec is not None:
        # A previous engine refusal must not hide a lead from the new proof queue.
        versions = (rec.get("deps") or {}).get("extra") or [doc.get("prompt_version")]
        if rec.get("verdict") == "could_not_build" and versions[0] != PROMPT_VERSION:
            return None
        if rec.get("answer") and rec.get("deps"):
            return rec if root is not None and proofdeps.unchanged(root, inventory, rec["deps"], extra) else None
        return rec if (rec.get("commit") or "") == commit else None
    return doc["leads"].get(key_of(ld, commit)) if commit else None


# --- which leads ---------------------------------------------------------------------------------------------------------

def matters_ok(ld: dict, settings: dict) -> bool:
    """Whether the hunt's rating of the lead is one `[hunt] prove_matters` sends to the prover (a lead with no rating
    counts as negligible)."""
    want = {x.strip() for x in str(settings.get("prove_matters") or "worth_doing").split(",")}
    return "all" in want or (ld.get("matters") or "negligible") in want


def pick(out_dir: Path, settings: dict, only: list[str] | None = None, also: list[str] | None = None) -> tuple[list[dict], dict[str, str]]:
    """The leads to prove, best first (asked by id, then worth doing, then confidence, then races before logic and capped
    reads), and the ones left with why: measured by a verifier, a vertical a replica cannot settle, a rating
    `[hunt] prove_matters` leaves out, or past max_prove_leads. `only`: these leads alone; `also`: these on top of the
    rated ones. A lead asked by id is proved whatever its rating."""
    from . import hunt
    v = hunt.view(out_dir)
    if not v:
        return [], {}
    from . import prowner
    left: dict[str, str] = {}
    out = []
    asked = set(only or []) | set(also or [])
    sc = prowner.scope(out_dir)
    for ld in v["leads"]:
        if only and ld["id"] not in only:
            continue
        o = ld.get("outcome") or {}
        taken = (ld.get("taken") or {}).get("from")
        if o.get("state") != "not_judged" and taken != "prover":
            left[ld["id"]] = "measured by a verifier"
            continue
        if ld.get("same_as"):       # the other pass's lead at the same sites: proved once, there (generalhunt.same_bug)
            left[ld["id"]] = f"the same bug as {ld['same_as']}: proved once, there"
            continue
        vert = ld.get("vertical") or ""
        if ld.get("pass") == "general":         # general code: a database replica cannot show it (generalprove.py)
            left[ld["id"]] = "general code: the general prover's (generalprove.py)"
            continue
        if vert in NOT_PROVED:
            left[ld["id"]] = NOT_PROVED[vert]
            continue
        if ld["id"] not in asked and (why := prowner.not_proved(sc, ld, settings)):
            left[ld["id"]] = why
            continue
        if ld["id"] not in asked and not matters_ok(ld, settings):
            left[ld["id"]] = (f"rated {ld.get('matters') or 'unrated'} by the hunt ([hunt] prove_matters = {settings.get('prove_matters')}); "
                              f"prove it on demand: codecop prove --lead {ld['id']}")
            continue
        out.append(ld)
    out.sort(key=lambda ld: (0 if ld["id"] in asked else 1, 0 if ld.get("matters") == "worth_doing" else 1,
                             {"high": 0, "medium": 1}.get(ld.get("confidence"), 2),
                             ORDER.get(ld.get("scenario") if ld.get("scenario") != "none" else ld.get("vertical"), 1)))
    from .sizeplan import keep_leads
    out, left = keep_leads(out_dir, out, left)      # a step of the size plan proves its own area's leads
    return capped(out, left, int(settings["max_prove_leads"]), settings.get("plan_cap"), "[hunt] max_prove_leads")


def capped(out: list[dict], left: dict, cap: int, plan_cap, setting: str) -> tuple[list[dict], dict]:
    """The first `cap` leads (`plan_cap`: the proofs the budget's plan kept money for, when fewer); the rest are left with
    the real reason (the more proofs of provemore.py are asked after the planned ones while the run has money)."""
    n = cap if plan_cap is None else min(cap, int(plan_cap))
    for i, ld in enumerate(out[n:], n):
        left[ld["id"]] = (f"past {setting}" if i >= cap else
                          f"past the {n} proof(s) the budget's plan kept money for; proved after them while the run's budget has room")
    return out[:n], left


ASKED_ENV = "CODECOP_PROVE_LEADS"


def asked(out_dir: Path, log=None) -> list[str]:
    """The leads a hosted scan was asked to prove on demand (the console's, API's or MCP's "prove this lead"): the
    CODECOP_PROVE_LEADS environment variable, a JSON list of {id, title} (or of ids). A lead whose title differs from
    this hunt's lead of that id is not this hunt's lead (the code changed since): it is left out, and said so."""
    import os
    raw = os.environ.get(ASKED_ENV, "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        items = [x.strip() for x in raw.split(",")]
    from . import hunt
    leads = {ld.get("id"): ld for ld in (hunt.load(out_dir) or {}).get("leads") or []}
    out = []
    for it in items if isinstance(items, list) else []:
        i, title = (it.get("id"), it.get("title")) if isinstance(it, dict) else (it, None)
        ld = leads.get(str(i or ""))
        if ld and (not title or str(title)[:200] == str(ld.get("title") or "")[:200]):
            out.append(ld["id"])
        elif log:
            log(f"prove: lead {str(i)[:12]} asked on demand is not in this hunt (the code changed since it was proposed): not proved")
    return out


def todo(out_dir: Path, settings: dict) -> list[dict]:
    """The leads of the stored hunt the prover would pay for: picked (pick) and with no reusable proof."""
    leads, _ = pick(out_dir, settings, also=asked(out_dir))
    root, inv, commit = where(out_dir)
    doc = load(out_dir)
    return [ld for ld in leads if not (r := stored(doc, ld, commit, root, inv) or {}).get("answer") or r.get("verdict") == "not_reviewed"]


def queue_items(out_dir: Path, settings: dict) -> list[dict]:
    """The prover's budget items, one per lead, planned (and kept, budget.keep_first) right after the hunt's: with a stored
    hunt that still holds, each lead with no reusable proof (none when every one has one); before the hunt answers,
    `[hunt] prove_plan_leads` leads it may rate worth doing (at most max_prove_leads)."""
    if not settings.get("on") or not settings.get("prove") or not int(settings["max_prove_leads"]):
        return []
    from . import hunt
    why = "a replica of the lead, measured in the sandbox and reviewed"
    if settings.get("reuse", True) and hunt.answered(out_dir, settings):
        return [budget.item("prove", ld["id"], label=f"proof of lead {ld['id']}: {str(ld.get('title') or '')[:80]}", path=True,
                            score=budget.lead_score(i, ld), why=why) for i, ld in enumerate(todo(out_dir, settings))]
    n = min(int(settings["prove_plan_leads"]), int(settings["max_prove_leads"]))
    return [budget.item("prove", f"lead-{i}", label="proof of a lead the hunt rates worth doing (known once it answers)", path=True,
                        score=budget.lead_score(i), why=why) for i in range(1, n + 1)]


def keep_after_hunt(run, out_dir: Path, settings: dict, planned: int) -> float:
    """Once the hunt answered (or was reused, or stopped): the money the run keeps for proofs becomes what the leads that
    need one cost (est.), at most the `planned` proofs the plan chose; the rest goes back to the scan. Returns it."""
    from . import hunt
    n = min(len(todo(out_dir, settings)), int(planned)) if hunt.load(out_dir) and settings.get("prove") else 0
    return budget.keep_leads(run, "prove", n)


# --- the calls -----------------------------------------------------------------------------------------------------------

class Purse:
    """What the prover may still spend ([hunt] prove_budget_usd), with each call's share held while it runs, so calls side
    by side never pass the cap together."""

    def __init__(self, cap: float, per_call: float, floor: float = 0.5):
        self.cap, self.per_call, self.floor = (float(cap) if cap else None), float(per_call) or None, floor
        self.spent = self.held = 0.0
        self.lock = threading.Lock()

    def take(self) -> float | None:
        """The most the next call may spend, held; 0.0 when nothing is left (the call is not made)."""
        with self.lock:
            room = None if self.cap is None else self.cap - self.spent - self.held
            got = min(x for x in (room, self.per_call) if x is not None) if (room is not None or self.per_call) else None
            if got is not None and got < self.floor:
                return 0.0
            self.held += got or 0.0
            return got

    def give(self, held: float | None, cost: float) -> None:
        with self.lock:
            self.held -= held or 0.0
            self.spent += float(cost or 0)


def _ask(runner, purse: Purse, prompt: str, schema: dict, root: Path, tier: str, step: str, rec: dict | None = None,
         items: int = 1, lead: dict | None = None) -> tuple[dict | None, float, str]:
    """One agent call within the purse: (output, cost, model); the files it opened are added to rec["reads"]. Not made
    when the purse is empty (AgentError). `items`: 1 on a lead's first call, 0 on its repair and review calls (the ledger
    learns the cost of a lead, budget.PER_LEAD). `lead`: the lead it proves; one the hunt rates worth doing may use the
    run's bump past its budget (budget.BUMP)."""
    from .agent import AgentError
    held = purse.take()
    if held == 0.0:
        raise AgentError("budget reached: [hunt] prove_budget_usd")
    budget.tell(runner, step, items, about=str((lead or {}).get("id") or ""), bump=(lead or {}).get("matters") == "worth_doing")
    cost = 0.0
    try:
        r = runner.run(prompt, schema, Path(root), model=tier or None, max_budget_usd=held)
        cost = float(getattr(r, "cost_usd", 0) or 0)
        if rec is not None:
            rec["reads"] = list(dict.fromkeys(list(rec.get("reads") or []) + list(getattr(r, "reads", None) or [])))[:400]
        return getattr(r, "output", None) or {}, cost, str(getattr(r, "model", "") or "")
    finally:
        purse.give(held, cost)


def _lead_json(ld: dict) -> str:
    keep = ("vertical", "scenario", "title", "why", "trigger", "proof_sketch", "read_at", "write_at", "act_at", "entry_point", "more_at",
            "tables", "columns", "status_field", "status_refused", "status_written", "library")
    return json.dumps({k: ld[k] for k in keep if ld.get(k) not in (None, "", [])}, indent=1, ensure_ascii=False)


def handlers(root: Path | None) -> str:
    """The global error handlers of the repository (errorhandlers.py), as the provers' and reviewers' prompts state them."""
    from . import errorhandlers
    return errorhandlers.facts(Path(root)) if root is not None else ""


def prove_prompt(ld: dict, settings: dict, repair: str = "", root: Path | None = None) -> str:
    from .rank import load_prompt
    return load_prompt("prove").replace("{tool_calls}", str(int(settings["prove_tool_calls"]))).replace("{lead}", _lead_json(ld)) \
        .replace("{repair}", repair).replace("{handlers}", handlers(root))


def _repair_text(answer: dict, problems: str) -> str:
    keep = {k: answer.get(k) for k in SCHEMA["properties"] if k not in ("notes", "opinion") and answer.get(k) not in (None, "", [])}
    return ("\n## Your previous replica did not pass\nThe sandbox or the checker said:\n```\n" + problems[:3000] + "\n```\nYour previous "
            "answer is below. Read the code again where the message points, fix the replica (stay faithful to the code: do not add or drop "
            "protections to make it run) and return the whole answer again.\n```json\n" + json.dumps(keep, ensure_ascii=False)[:24000] + "\n```\n")


def replica_text(answer: dict, spec: dict) -> str:
    """The replica as the reviewer reads it: the spec, then each file."""
    ext = "js" if spec["engine"] == "mongodb" else "sql"
    parts = ["spec:\n```json\n" + json.dumps({k: spec[k] for k in ("engine", "mode", "sessions", "gap_ms", "isolation", "retry_states",
                                                                     "max_attempts", "sizes", "assumptions")}, indent=1) + "\n```"]
    for k in ("schema", "seed", "before", "after", "after_schema", "check", "oracle"):
        text = ((answer.get("files") or {}).get(k) or "").strip()
        if text:
            parts.append(f"{k}.{ext}:\n```\n{text[:FILE_CAP]}\n```")
    if answer.get("notes"):
        parts.append("notes (the other agent's claims):\n```\n" + str(answer["notes"])[:3000] + "\n```")
    return "\n\n".join(parts)


def review_prompt(ld: dict, answer: dict, spec: dict, settings: dict, root: Path | None = None) -> str:
    from .rank import load_prompt
    return load_prompt("replica_review").replace("{tool_calls}", str(int(settings["review_tool_calls"]))).replace("{lead}", _lead_json(ld)) \
        .replace("{replica}", replica_text(answer, spec)).replace("{handlers}", handlers(root))


def intent_of(root: Path | None, files: dict) -> list[str]:
    """The oracle's `intent:` cites that are lines of the repository: where the code states the intended result."""
    from .heat import cited
    return [c for c in (cited(root, m) for m in INTENT.findall(files.get("oracle") or "")) if c]


def schedule_words(spec: dict, runs: dict, files: dict, likelihood: str = "") -> str:
    """The schedule a concurrent replica was measured with, in plain words (the finding's first assumption): sessions, the
    barrier start, the think time and whether it differs per session, the serial orders compared; then the prover's
    likelihood. Nothing about how often it happens in production is claimed."""
    sleeps = set(re.findall(r"(?:pg_sleep|sleep)\s*\(([^)]*)\)", files.get("before") or ""))
    o = runs.get("orders") or {}
    words = (f"Schedule: {spec.get('sessions')} sessions released together from a barrier; think time {spec.get('gap_ms'):g} ms where the "
             + ("replica marks it, scaled per step as the replica states" if len(sleeps) > 1 else "replica marks it, the same on every session")
             + (f"; compared with {o.get('compared')} of {o.get('total')} serial orders" + (" (a sample)" if o.get("sampled") else "")
                if o else "") + ". How often this happens in production is not measured.")
    return words + (f" {likelihood.strip()[:300]}" if likelihood and likelihood.strip() else "")


def replica_hash(answer: dict, spec: dict) -> str:
    raw = json.dumps([spec, answer.get("files"), REVIEW_VERSION], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def review_of(output: dict | None, root: Path) -> dict:
    """The reviewer's answer, checked: a verdict of the three; each difference's location kept only when it exists."""
    from .heat import cited
    o = output if isinstance(output, dict) else {}
    parts = {k: o[k] if o.get(k) in FIDELITY else "UNSURE" for k in ("verdict", *REVIEW_PARTS)}
    diffs = []
    for d in (o.get("differences") or [])[:12]:
        if isinstance(d, dict) and d.get("what"):
            diffs.append({"what": str(d["what"])[:400], "at": cited(root, d.get("at")) or "",
                          "effect": d.get("effect") if d.get("effect") in ("create", "hide", "none") else "none"})
    return {**parts, "differences": diffs, "caveats": [str(c)[:300] for c in (o.get("caveats") or [])[:4]]}


# --- one lead ------------------------------------------------------------------------------------------------------------

class Sandboxes:
    """The sandboxes the replicas run in, started on first use and stopped at the end; one replica measures at a time."""

    def __init__(self, kind_settings: dict, settings: dict, log, root: Path | None = None):
        self.root = root
        self.kind, self.settings, self.log = kind_settings or {}, settings, log
        self.pg = self.mongo = None
        self.lock = threading.Lock()
        self.why: dict[str, str] = {}

    def engine(self, spec: dict):
        from .kinds.transaction import replica
        name = spec["engine"]
        if name in self.why:
            raise replica.ReplicaError(self.why[name])
        try:
            if name == "mongodb" and self.mongo is None:
                from .engines.mongodb import MongoSandbox
                self.mongo = MongoSandbox(str(self.kind.get("mongo_version") or "8.0"), replset=True)
                self.mongo.start()
                self.log(f"prove: MongoDB sandbox {self.mongo.name} (one-node replica set)")
            elif name == "postgres" and self.pg is None:
                from .kinds.transaction.sandbox import PgSandbox
                need = int(self.settings["prove_sessions_max"]) * 2 + 10
                self.pg = PgSandbox({**self.kind, "max_connections": max(int(self.kind.get("max_connections") or 80), need)})
                self.pg.start()
                self.log(f"prove: PostgreSQL sandbox {self.pg.name}")
        except Exception as e:      # noqa: BLE001 -- no sandbox: every lead of that engine could not be measured
            self.why[name] = f"the {name} sandbox did not start: {str(e)[:200]}"
            if name == "mongodb":
                self.mongo = None
            else:
                self.pg = None
            raise replica.ReplicaError(self.why[name]) from e
        return replica.engine_for(spec, self.pg, self.mongo, root=self.root)

    def stop(self) -> None:
        for sb in (self.pg, self.mongo):
            if sb is not None:
                try:
                    sb.stop()
                except Exception:       # noqa: BLE001
                    pass


def files_of(answer: dict) -> dict:
    f = answer.get("files") if isinstance(answer.get("files"), dict) else {}
    return {k: str(f.get(k) or "") for k in ("schema", "seed", "before", "after", "after_schema", "check", "oracle")}


def prove_one(ld: dict, root: Path, inventory: dict, runner, purse: Purse, boxes: Sandboxes, settings: dict, rec: dict | None,
              review_runner=None, log=None) -> dict:
    """One lead: ask (or reuse) the replica, gate it, smoke it, repair once, measure it, review it when the bug shows.
    Returns the lead's record (prove.json): {answer, spec, gates, measured, review, verdict, why, cost_usd, model, ...}."""
    from . import replica_check
    from .agent import AgentError
    from .kinds.transaction import replica
    say = log or (lambda t: None)
    rec = dict(rec or {})
    rec.setdefault("cost_usd", 0.0)
    rec["lead"] = ld["id"]
    models = set(filter(None, (rec.get("model") or "").split(", ")))
    deadline_s = float(settings["prove_seconds"]) or None
    if not rec.get("answer"):
        repair, attempts = "", max(int(settings["prove_attempts"]), 1)
        for n in range(attempts):
            try:
                out, cost, model = _ask(runner, purse, prove_prompt(ld, settings, repair, root), SCHEMA, root, settings["prove_tier"], "prove", rec,
                                         items=0 if repair else 1, lead=ld)
            except AgentError as e:
                if n == 0:
                    rec.update(verdict="could_not_build", why=f"the prover was not asked or stopped: {str(e)[:200]}")
                    return rec
                say(f"prove {ld['id']}: the repair call was not made ({str(e)[:120]})")
                break
            rec["cost_usd"] = round(rec["cost_usd"] + cost, 4)
            models.add(model)
            rec["model"] = ", ".join(sorted(m for m in models if m))
            rec["calls"] = int(rec.get("calls") or 0) + 1
            if (out or {}).get("cannot_build"):
                rec.update(answer=out, verdict="could_not_build", why="the prover: " + str(out["cannot_build"])[:300])
                return rec
            spec = replica.spec_of(out, settings)
            files = files_of(out)
            js = spec["engine"] == "mongodb"
            gates = replica_check.check(root, files, js, inventory)
            try:
                with boxes.lock:
                    eng = boxes.engine(spec)
                    problems = replica.smoke(eng, spec, files)
            except replica.ReplicaError as e:
                rec.update(answer=out, spec=spec, gates=gates, verdict="could_not_build", why=str(e)[:300])
                return rec
            text = "\n".join(([problems] if problems else []) + gates["problems"])
            rec.update(answer=out, spec=spec, gates=gates, smoke=problems)
            if not text:
                break
            say(f"prove {ld['id']}: attempt {n + 1} did not pass ({text.splitlines()[0][:120]})")
            repair = _repair_text(out, text)
    if rec.get("verdict") == "could_not_build" and (rec.get("answer") or {}).get("cannot_build"):
        return rec
    if rec.get("smoke"):
        rec.update(verdict="could_not_build", why="the replica did not run: " + rec["smoke"][:300])
        return rec
    answer, spec = rec["answer"], rec.get("spec") or replica.spec_of(rec["answer"], settings)
    rec["spec"] = spec
    # checked again on a stored replica (read-only, no spend): a gate that was wrong before never keeps a lead set aside
    gates = replica_check.check(root, files_of(answer), spec["engine"] == "mongodb", inventory)
    rec["gates"] = gates
    if not gates["passed"]:
        rec.update(verdict="set_aside", why="a gate failed: " + "; ".join(gates["problems"])[:400])
        return rec
    if not rec.get("measured") or (spec.get("mode") != "concurrent" and rec["measured"].get("harness") != MEASURE_VERSION):
        try:
            with boxes.lock:
                eng = boxes.engine(spec)
                rec["measured"] = {**replica.measure(eng, spec, files_of(answer), time.monotonic() + deadline_s if deadline_s else None,
                                                     max_orders=int(settings.get("prove_serial_orders") or 24)), "harness": MEASURE_VERSION}
                sb = eng if spec["engine"] == "sqlite" else boxes.mongo if spec["engine"] == "mongodb" else boxes.pg
                rec["version"] = str(getattr(sb, "version", "") or "")
        except replica.ReplicaError as e:
            rec.update(verdict="could_not_build", why=str(e)[:300])
            return rec
    m = rec["measured"]["verdict"]
    if m.get("could_not_run"):
        rec.update(verdict="could_not_build", why="the replica stopped in the sandbox: " + m["could_not_run"][:300])
        return rec
    if not m.get("bug_shown"):
        rec.update(verdict="not_reproduced", why="the sandbox did not show the bug at the stated schedule")
        return rec
    h = replica_hash(answer, spec)
    if (rec.get("review") or {}).get("hash") != h:
        rec.pop("review", None)
        if settings.get("review", True) and review_runner is not None:
            try:
                out, cost, model = _ask(review_runner, purse, review_prompt(ld, answer, spec, settings, root), REVIEW_SCHEMA, root,
                                        settings["review_tier"], "prove", rec, items=0, lead=ld)
                rec["cost_usd"] = round(rec["cost_usd"] + cost, 4)
                rec["calls"] = int(rec.get("calls") or 0) + 1
                rec["review"] = {**review_of(out, root), "hash": h, "model": model, "cost_usd": round(cost, 4), "version": REVIEW_VERSION}
            except AgentError as e:
                say(f"prove {ld['id']}: the review was not asked ({str(e)[:120]})")
    rv = rec.get("review") or {}
    intent = spec.get("mode") == "concurrent" or bool(intent_of(root, files_of(answer)))
    verdict, why = reviewed_result(rv, m, intent)
    rec.update(verdict=verdict, why=why)
    rec.update(_proof_flags(rec))
    return rec


def reviewed_result(review: dict, measurement: dict, intent: bool) -> tuple[str, str]:
    """Only called after the gates passed and the measurement showed a mismatch.
    Legacy whole-program reviews remain valid. A partial new review cannot approve a repair.
    """
    if not review:
        return "not_reviewed", "measured, but the replica review did not run"
    overall = review.get("verdict")
    split = any(k in review for k in REVIEW_PARTS)
    before, oracle, after = (review.get(k) if split else overall for k in REVIEW_PARTS)
    if before != "FAITHFUL" or (overall != "FAITHFUL" and oracle == after == "FAITHFUL"):
        diffs = review.get("differences") or []
        first = next((d for d in diffs if d.get("effect") != "none"), (diffs or [{}])[0])
        return "set_aside", f"the review said {overall}" + (f": {first.get('what', '')[:240]}" if first else "")
    if oracle != "FAITHFUL" or not intent:
        return "owner_question", "Observed the original behavior. The expected result needs confirmation."
    if after != "FAITHFUL":
        return "fix_not_proven", "Failure reproduced. The independent review could not confirm the proposed repair."
    if measurement.get("proven"):
        return "proven", "Failure reproduced and repair verified against the reference result."
    return "fix_not_proven", "Failure reproduced. The proposed repair " + (
        "did not remove it." if not measurement.get("fixed") else "changed a control result.")


def _proof_flags(rec: dict) -> dict:
    review = rec.get("review") or {}
    accepted = (rec.get("verdict") in ("proven", "fix_not_proven", "owner_question")
                and review.get("before_fidelity", review.get("verdict")) == "FAITHFUL")
    return {"before_observed": accepted and bool((rec.get("measured") or {}).get("runs")),
            "reproduced": rec.get("verdict") in ("proven", "fix_not_proven"),
            "repair_verified": rec.get("verdict") == "proven"}


def _untrusted_repair(rec: dict) -> bool:
    return rec.get("verdict") == "fix_not_proven" and (rec.get("review") or {}).get("after_fidelity") in ("UNFAITHFUL", "UNSURE")


def _numbers(rec: dict) -> tuple[str, str]:
    """Never present a disputed expectation as the intended output, or a rejected repair as a gain."""
    from .kinds.transaction import replica
    measured = rec.get("measured") or {}
    if not measured.get("runs"):
        return "", ""
    before, after = replica.numbers(measured)
    if _untrusted_repair(rec):
        return before, "repair not verified"
    if rec.get("verdict") == "owner_question" and not rec.get("client_change"):
        rows = measured["runs"].get("sizes") or []
        if rows:
            row = next((r for r in rows if not r["before_ok"]), rows[0])
            before = row["before"]["state"]
        return before, "expected result needs confirmation"
    return before, after


# --- the finding ----------------------------------------------------------------------------------------------------------

def finding_of(ld: dict, rec: dict, sandbox_version: str = "") -> dict:
    """The lead's finding in the transaction kind (existing labels only):
      proven            fixed / verified: a Correctness bug (size mode: "Fails at scale", rule replica_size)
      fix_not_proven    blocked / fix_results_differ or no_gain_measured: Problem found, no fix yet
      not_reviewed      not_judged / measured_not_reviewed: Measured, not reviewed yet
      not_reproduced    nothing_to_gain / transaction.not_reproduced (the schedule and assumptions are stated)
      set_aside, could_not_build   not_judged / transaction.claimed: proposed, not measured, with the reason."""
    from .kinds import finding, measure, outcome, proof, sameness
    spec = rec.get("spec") or {}
    meas = rec.get("measured") or {}
    mv = meas.get("verdict") or {}
    verdict = rec.get("verdict") or "could_not_build"
    size = spec.get("mode") == "size"
    state, reason = {"proven": ("fixed", "verified"), "not_reviewed": ("not_judged", "measured_not_reviewed"),
                     "not_reproduced": ("nothing_to_gain", "transaction.not_reproduced"),
                     "owner_question": ("not_judged", "transaction.intent_not_stated"),
                     "fix_not_proven": ("blocked", "fix_results_differ" if mv.get("fixed") else "no_gain_measured")}.get(
        verdict, ("not_judged", "transaction.claimed"))
    rejected = _untrusted_repair(rec)
    uncertain = verdict == "owner_question" and not rec.get("client_change")
    if rejected:
        reason = "review_fix_not_proven"
    before, after = _numbers(rec)
    ev = {**_proof_flags(rec), "prover": VERDICT_WORDS.get(verdict, verdict), "why": str(rec.get("why") or "")[:400]}
    if verdict == "owner_question" and rec.get("client_change"):
        ev["check"] = (f"The fix needs the callers to send {rec['client_change']}, which no file of the repository sends: an API change, "
                       f"not a fix of this code. The sandbox gave {before[:120] or 'a result'}. Should the clients change?")
        ev["fix"] = str((rec.get("answer") or {}).get("fix") or "")[:300]
    elif verdict == "owner_question":
        ev["check"] = (f"Observed {before[:120] or 'a result'} for {str(ld.get('title') or '')[:140]}. "
                       "What result should the application produce?")
    if before:
        ev["before"], ev["after"] = before[:200], after[:200]
    if rec.get("review"):
        ev["review"] = rec["review"]["verdict"]
        ev.update({k: rec["review"][k] for k in REVIEW_PARTS if k in rec["review"]})
    if rec.get("reused"):
        r = rec["reused"]
        ev["reused"] = f"proved in run {r.get('run') or r.get('at')} at commit {str(r.get('commit') or '')[:12]}; nothing it depends on changed"
    if (rec.get("gates") or {}).get("problems"):
        ev["gates"] = rec["gates"]["problems"][:3]
    runs = meas.get("runs") or {}
    measures, schedule, same = [], {}, None
    if spec.get("mode") == "concurrent" and runs:
        reps = len(runs["concurrent_before"])
        # an end state some serial order gives is legal (replica.measure); a record measured before orders were compared
        # has the identity's alone
        legal = set((runs.get("orders") or {}).get("legal") or [runs["serial_before"]["state"]])
        bad_b = sum(r["state"] not in legal for r in runs["concurrent_before"])
        bad_a = sum(r["state"] not in legal for r in runs["concurrent_after"])
        measures = [measure("wrong_end_states", "runs", bad_b, bad_a, of=reps, runs=reps)]
        o = runs.get("orders") or {}
        schedule = {"sessions": spec["sessions"], "think_ms": spec["gap_ms"], "isolation": spec["isolation"], "runs": reps,
                    **({"serial_orders": f"{o.get('compared')} of {o.get('total')}" + (" (a sample)" if o.get("sampled") else "")} if o else {}),
                    "start": "barrier (all sessions arrive together)", "retries": f"{spec['max_attempts']} attempts on {', '.join(spec['retry_states']) or 'none'}",
                    "attempts_before": "; ".join(str(r["attempts"]) for r in runs["concurrent_before"]),
                    "outcomes_before": json.dumps(runs["concurrent_before"][0]["outcomes"])[:120],
                    "outcomes_after": json.dumps(runs["concurrent_after"][0]["outcomes"])[:120], "statements": "replica"}
        same = sameness("same_final_state", mv.get("same_serial") and mv.get("fixed"), compared=reps, differed=bad_a,
                        basis="the end state after the fix equals the program run one at a time")
    elif runs.get("sizes"):
        rows = runs["sizes"]
        measures = [measure("wrong_end_states", "runs", sum(not r["before_ok"] for r in rows), sum(not r["after_ok"] for r in rows), of=len(rows))]
        schedule = {"sizes": ", ".join(str(r["size"]) for r in rows if r["size"] is not None) or "one run", "statements": "replica",
                    "shown_at": ", ".join(str(s) for s in mv.get("shown_at") or [] if s is not None)}
        same = sameness("same_final_state", bool(mv.get("fixed")) and bool(mv.get("same_serial")), compared=len(rows),
                        differed=sum(not r["after_ok"] for r in rows), basis="the end state equals the intended result (oracle)")
    if rejected:
        measures = [{**m, "after": None, "ratio": None} for m in measures]
        same = None
    if uncertain:
        measures, same = [], None
    engine = spec.get("engine") or "postgres"
    runtime = {"engine": "postgresql" if engine == "postgres" else engine, "version": sandbox_version,
               "settings": {"postgres": {"fsync": "off", "synchronous_commit": "off"},
                            "sqlite": {"foreign_keys": "on", "journal_mode": "delete"}}.get(engine, {})}
    measured = bool(measures) or ev["before_observed"]
    p = proof(source="sandbox" if measured else "claimed", measures=measures, same=same, runtime=runtime if measured else None,
              schedule=schedule or None, inputs={"family": "a replica of the code path, written by an agent, every statement cited",
                                                 "typical": "seeded rows", "observed": "not measured in production"})
    at = ld.get("read_at") or ld.get("write_at") or ld.get("act_at") or ld.get("entry_point") or ":0"
    file, _, line = str(at).rpartition(":")
    assumptions = list(spec.get("assumptions") or [])[:8]
    likely = str((rec.get("answer") or {}).get("likelihood") or "")
    if spec.get("mode") == "concurrent":
        assumptions.insert(0, schedule_words(spec, runs, files_of(rec.get("answer") or {}), likely))
    elif likely.strip():
        assumptions.insert(0, likely.strip()[:300])
    assumptions += [c for c in (rec.get("review") or {}).get("caveats") or []][:4]
    ans = rec.get("answer") or {}
    replica_doc = {**_proof_flags(rec), "lead": ld["id"], "verdict": verdict, "mode": spec.get("mode"), "engine": spec.get("engine"),
                   "files": {k: v[:FILE_CAP] for k, v in files_of(ans).items() if v}, "notes": str(ans.get("notes") or "")[:3000],
                   "gates": {k: (rec.get("gates") or {}).get(k) for k in ("passed", "problems", "counts", "unique_added", "not_in_inventory")},
                   "review": {k: v for k, v in (rec.get("review") or {}).items() if k in ("verdict", "differences", "caveats", "model", *REVIEW_PARTS)},
                   "cost_usd": rec.get("cost_usd"), "model": rec.get("model")}
    fid = f"replica-{key_of(ld, '')[:10]}"
    o = outcome("transaction", state, reason, source="sandbox" if measured else "claimed", evidence=ev)
    return finding("transaction", id=fid, title=str(ld.get("title") or "")[:200], site={"file": file, "line": int(line or 0) if line.isdigit() else 0},
                   outcome=o, proof=p, harm="correctness", severity="high" if state == "fixed" else "medium" if state == "blocked" else "low",
                   confidence="medium", summary=str(ld.get("why") or "")[:300],
                   fix={"change": "replica_fix", "after": str(ans.get("fix") or "")[:400]} if ans.get("fix") and not (uncertain or rejected) else None,
                   extra={"scenario": "replica_size" if size else "replica", "engine": spec.get("engine") or "", "statements": "replica",
                          "source": "hunt", "hunt": ld["id"], "tables": [str(t) for t in ld.get("tables") or []][:6],
                          "assumptions": [str(a)[:200] for a in assumptions][:10], "replica": replica_doc})


# --- the stage ------------------------------------------------------------------------------------------------------------

def run(root: Path, out_dir: Path, runner, settings: dict, *, kind_settings: dict | None = None, only: list[str] | None = None,
        also: list[str] | None = None, fresh: bool = False, review_runner=None, log=None) -> dict:
    """Prove the picked leads (side by side up to prove_parallel; one measurement at a time), write prove.json, the
    findings into the transaction kind's stage file and each lead's `taken`/`proof` into hunt.json. A stored record is
    reused while nothing it depends on changed (`[hunt] reuse`, proofdeps.py). Returns prove.json."""
    from . import hunt, proofdeps
    say = log or (lambda t: None)
    root, out_dir = Path(root), Path(out_dir)
    commit = hunt.commit_of(out_dir)
    try:
        inventory = json.loads((out_dir / "inventory.json").read_text())
    except (OSError, ValueError):
        inventory = {}
    leads, left = pick(out_dir, settings, only, also)
    doc = load(out_dir)
    doc.update(schema_version=1, prompt_version=PROMPT_VERSION, review_version=REVIEW_VERSION, commit=commit)
    purse = Purse(float(settings["prove_budget_usd"]), float(settings["prove_call_usd"]))
    boxes = Sandboxes(kind_settings or {}, settings, say, root)
    lock = threading.Lock()
    extra = extra_of(settings, kind_settings)
    run_id = proofdeps.run_id_of(runner)
    reuse = settings.get("reuse", True) and not fresh

    def one(ld: dict) -> None:
        k = key_of(ld, "")
        with lock:
            prev = stored(doc, ld, commit, root, inventory, extra) if reuse else None
            old = doc["leads"].get(k)
        if prev is None and old and old.get("answer") and reuse:
            say(f"prove {ld['id']}: proved again, changed since run {old.get('run') or old.get('at')}: "
                + ", ".join(proofdeps.changed(root, inventory, old.get("deps"), extra)[:4])[:200])
        t0 = time.monotonic()
        try:
            rec = prove_one(ld, root, inventory, runner, purse, boxes, settings, prev, review_runner=review_runner or runner, log=say)
        except Exception as e:      # noqa: BLE001 -- one lead must not lose the others
            rec = {**(prev or {}), "lead": ld["id"], "verdict": "could_not_build", "why": f"internal error: {type(e).__name__}: {str(e)[:200]}"}
        if prev is not None and prev.get("answer") and int(rec.get("calls") or 0) == int(prev.get("calls") or 0) \
                and rec.get("measured") is prev.get("measured"):
            # reused as it was: it says so, with the run it came from; nothing it depends on changed, and the verdict
            # stays the one it was given (a reuse never upgrades it)
            rec.update(verdict=prev.get("verdict"), why=prev.get("why"),
                       reused={"run": prev.get("run") or "", "commit": prev.get("commit") or "", "at": prev.get("at") or ""})
        else:
            rec.pop("reused", None)
            rec.update(seconds=round(time.monotonic() - t0, 1), at=now(), run=run_id, commit=commit)
        rec.update(_proof_flags(rec))
        if rec.get("answer"):
            rec["deps"] = proofdeps.proof(root, inventory, ld, rec, extra)
        with lock:
            if commit:
                doc["leads"].pop(key_of(ld, commit), None)      # kept by commit before: now by content
            doc["leads"][k] = rec
            save(out_dir, doc)
        say(f"prove {ld['id']}: {VERDICT_WORDS.get(rec.get('verdict'), rec.get('verdict'))} ({str(rec.get('why') or '')[:140]}), "
            + (f"reused from run {rec['reused']['run'] or rec['reused']['at']}, nothing spent" if rec.get("reused") else
               f"est. ${float(rec.get('cost_usd') or 0):.2f}"))
    try:
        with ThreadPoolExecutor(max(int(settings["prove_parallel"]), 1)) as ex:
            list(ex.map(one, leads))
    finally:
        boxes.stop()
    doc["left"] = merged_left(doc.get("left"), left, leads, only)
    doc["cost_usd"] = round(purse.spent, 4)
    save(out_dir, doc)
    attach(out_dir, doc)
    return doc


def merged_left(old: dict | None, left: dict, ran: list[dict], only: list[str] | None) -> dict:
    """The leads left with why after a run: all of them on a full run; with `only`, the earlier ones kept except the
    leads this run proved."""
    if not only:
        return left
    ids = {ld["id"] for ld in ran}
    return {**{k: v for k, v in (old or {}).items() if k not in ids}, **left}


def client_change(rec: dict, root) -> dict:
    """A measured fix that needs the callers to send something new (clientchange.py) is a question for the owner, never a
    correctness win of this code: the record as the finding reads it (the stored one is left as it is)."""
    if rec.get("verdict") not in ("proven", "not_reviewed"):
        return rec
    from . import clientchange
    what = clientchange.needs((rec.get("answer") or {}).get("fix"), root)
    if not what:
        return rec
    return {**rec, "verdict": "owner_question", "client_change": what,
            "why": f"bug shown; the fix needs the callers to send {what}, which no file of the repository sends"}


def attach(out_dir: Path, doc: dict | None = None) -> int:
    """The stored proofs into the transaction kind's stage file (a finding per proved lead, replacing an earlier one) and
    into hunt.json (the lead's `taken` points at it; `proof` holds the replica's summary). Returns the findings written.
    Also run after the transaction kind's stage is rewritten (a scan's kinds lane), at no spend."""
    from . import hunt
    from .kinds import pipeline
    doc = doc or load(out_dir)
    h = hunt.load(out_dir)
    if not h or not (doc.get("leads") or doc.get("left")):
        return 0
    root, inv, commit = where(out_dir)
    stage = pipeline.load(out_dir, "transaction") or {"schema_version": 1, "kind": "transaction", "generated_at": now(), "sites": 0,
                                                       "candidates": [], "asked": 0, "findings": []}
    found = [f for f in stage.get("findings") or [] if f.get("scenario") not in ("replica", "replica_size")]
    n = 0
    for ld in h["leads"]:
        if ld.get("pass") == "general":
            continue        # the general prover's (generalprove.attach): its own reason why a lead was not proved
        ld.pop("not_proved", None)
        rec = stored(doc, ld, commit, root, inv) if not ld.get("same_as") else None      # a duplicate shows once, at its twin
        if (not rec or not rec.get("verdict")) and ld["id"] in (doc.get("left") or {}) and not ld.get("taken"):
            ld["not_proved"] = doc["left"][ld["id"]]
        if not rec or not rec.get("verdict"):
            if (ld.get("taken") or {}).get("from") == "prover":
                ld.pop("taken", None)       # its proof no longer holds for this code
                ld.pop("proof", None)
            continue
        rec = client_change(rec, root)
        f = finding_of(ld, rec, str(rec.get("version") or ""))
        found.append(f)
        n += 1
        ld["taken"] = {"kind": "transaction", "candidate": f["id"], "scenario": f["scenario"], "from": "prover"}
        ld.pop("not_taken", None)
        ev = f["outcome"].get("evidence") or {}
        ld["proof"] = {**_proof_flags(rec), "verdict": rec["verdict"], "words": VERDICT_WORDS.get(rec["verdict"], rec["verdict"]), "why": str(rec.get("why") or "")[:300],
                       "mode": (rec.get("spec") or {}).get("mode"), "engine": (rec.get("spec") or {}).get("engine"),
                       "review": (rec.get("review") or {}).get("verdict"), "before": ev.get("before", ""), "after": ev.get("after", ""),
                       "assumptions": f.get("assumptions") or [], "cost_usd": rec.get("cost_usd"), "finding": f["id"],
                       # proved in an earlier run, reused because nothing it depends on changed (that run, its commit)
                       **({"reused": rec["reused"]} if rec.get("reused") else {}),
                       # the replica as the console shows it on the lead (each file capped)
                       "files": {k: v[:6000] for k, v in files_of(rec.get("answer") or {}).items() if v}}
    # one bug, one row: a rule's candidate that took the same lead and never ran stands behind the replica's finding
    proved = {f.get("hunt") for f in found if f.get("scenario") in ("replica", "replica_size") and f.get("hunt")}
    found = [f for f in found if not (f.get("scenario") not in ("replica", "replica_size") and f.get("hunt") in proved
                                      and (f.get("outcome") or {}).get("state") == "not_judged")]
    stage["findings"] = found
    stage["summary"] = pipeline.summary(found, int(stage.get("sites") or 0))
    pipeline.save(out_dir, "transaction", stage)
    hunt.save(out_dir, h)
    return n


def replica_of(out_dir: Path, lead_id: str) -> dict | None:
    """One lead's replica (files, spec, gates, review, measurement) for `codecop prove --show H1` and MCP."""
    from . import hunt
    h = hunt.load(out_dir)
    doc = load(out_dir)
    root, inv, commit = where(out_dir)
    ld = next((x for x in (h or {}).get("leads") or [] if x.get("id") == lead_id), None)
    rec = stored(doc, ld, commit, root, inv) if ld else None
    return {"lead": ld, **rec} if rec else None


def lines(out_dir: Path) -> list[str]:
    """Each lead's proof as plain lines (CLI and MCP)."""
    doc = load(out_dir)
    from . import hunt
    h = hunt.load(out_dir)
    if not h:
        return ["No hunt in this out dir. A paid scan hunts once ([hunt] on), or run `codecop hunt`."]
    root, inv, commit = where(out_dir)
    out = [f"Lead prover (est. ${float(doc.get('cost_usd') or 0):.2f} last run): a lead is Proven only when the sandbox shows the bug and the "
           "fix, the checks against the inventory pass, and a separate review finds the replica faithful."]
    for ld in h["leads"]:
        if ld.get("same_as"):       # shown once, at its twin
            continue
        rec = stored(doc, ld, commit, root, inv)
        if rec:
            b, a = _numbers(rec)
            out.append(f"  {ld['id']:<4} {VERDICT_WORDS.get(rec.get('verdict'), rec.get('verdict'))}: {ld.get('title')}")
            if b:
                if rec.get("verdict") == "owner_question" or _untrusted_repair(rec):
                    out.append(f"       observed {b}")
                else:
                    out.append(f"       before {b}  ->  after {a}")
            r = rec.get("reused") or {}
            out.append(f"       {str(rec.get('why') or '')[:220]}  (review: {(rec.get('review') or {}).get('verdict') or 'none'}, "
                       f"est. ${float(rec.get('cost_usd') or 0):.2f}" + (f" when proved; reused from run {r.get('run') or r.get('at')} at commit "
                                                                        f"{str(r.get('commit') or '')[:12]}, nothing it depends on changed" if r else "") + ")")
        elif ld["id"] in (doc.get("left") or {}):
            out.append(f"  {ld['id']:<4} not proved: {doc['left'][ld['id']]}: {ld.get('title')}")
    return out
