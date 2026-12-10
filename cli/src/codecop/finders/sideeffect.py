"""side_effect_tx: an outside call (HTTP, an SDK, mail, a queue, another service) made inside a database transaction or
before the save that records it, so a rollback strands what the outside world already did, or a retry does it twice.

Places: (1) every transaction block (the transaction kind's text reader, plus unit-of-work and transaction helpers that
take a closure, and Python session blocks that commit or lock) that makes an outside call on its own lines or one call
away in the same file, calls a function it was handed, or calls a handler looked up at run time; (2) an outside call that
creates, charges, sends or reserves, followed in the same function by a database write.
"""

from __future__ import annotations

import re

from . import place

# receivers whose methods reach another system (an SDK client, a gateway, a mailer, a queue), by name
OUTSIDE_RECV = re.compile(r"(?<![\w$])(?:[\w$]+\.)*([\w$]*(?:[Cc]lient|[Gg]ateway|[Pp]rovider|[Ss]dk|SDK|[Mm]ailer|[Ss]ender|"
                          r"[Nn]otifier|[Pp]ublisher|[Pp]roducer|[Bb]roker|[Kk]afka|[Ss]tripe|[Pp]aypal|[Tt]wilio|[Ss]endgrid|"
                          r"[Ff]irebase|[Kk]eycloak|[Ss]upertokens|[Aa]uth0|[Cc]ognito|[Ww]ebhook|[Hh]ttp|Api|API|[Ss]3|"
                          r"[Tt]ransporter|[Ss]mtp|[Ss]ms|[Pp]ush|[Ii]nventory|[Pp]ayment|[Bb]illing|[Ss]hipping|[Ss]ink|[Bb]us|"
                          r"[Ee]mitter))\s*\.\s*"
                          r"(?!(?:get|Get|load|Load|find|Find|list|List|read|Read|is|Is|has|Has|lookup|Lookup)\w*\s*\()([\w$]+)\s*\(")
SDK_CALL = re.compile(r"\b(?:stripe|supertokens|keycloak|firebase|admin\.auth\(\)|sendgrid|sgMail|twilio|nodemailer|boto3|s3|sqs|sns|"
                      r"axios|fetch|got|requests|httpx|aiohttp|http\.(?:Post|Get|NewRequest\w*)|resend|mailgun|mailer|send_mail|"
                      r"send_mass_mail|EmailMessage)\b\s*[.(]")
ACTS = re.compile(r"(?i)(create|charge|pay|capture|transfer|refund|payout|send|publish|emit|enqueue|reserve|book|delete|revoke|"
                  r"cancel|notify|post|put|invite|provision|grant|upload|mint|issue)")
DB_WRITE = re.compile(r"\.\s*(?:save|create|update|insert|upsert|delete|destroy|bulk_create|add|commit|flush|Save|Create|Update|"
                      r"Insert|Upsert|Delete|Exec|ExecContext|execute|executeQuery|query|Updates|persist|merge)\w*\s*\(|"
                      r"\b(?:INSERT\s+INTO|UPDATE\s+\w+\s+SET)\b", re.I)
FUNC_PARAM = {"go": re.compile(r"\b(\w+)\s+func\s*\("),
              "typescript": re.compile(r"\b(\w+)\s*\??:\s*\((?:[^()]|\([^()]*\))*\)\s*=>"),
              "python": re.compile(r"\b(\w+)\s*:\s*(?:Callable|Awaitable)\b")}
GENERIC_TX = re.compile(r"\b(\w*(?:[Aa]tomic\w*|[Tt]ransaction\w*|[Uu]nit[Oo]f[Ww]ork\w*|[Uu]ow\w*|InTx|WithTx|RunInTx|[Ww]ithTx\w*))\s*[.(]")
CLOSURE = re.compile(r"\bfunc\s*\(|=>\s*\{|\bfunction\s*\(|\{\s*\|")
PY_SESSION = re.compile(r"^(\s*)(?:async\s+)?with\s+[^\n]*(?:[Ss]ession|transaction|begin|atomic|connection|conn|\bdb)\w*\([^\n]*\)\s+as\s+\w+\s*:")
DYNAMIC = re.compile(r"^\s*(\w+)\s*:?=\s*[\w.]+(?:\.get\(|\[)")


def _outside(line: str) -> str:
    m = OUTSIDE_RECV.search(line)
    if m and not re.search(r"\b(?:db|tx|trx|repo|repository|prisma|session|em|manager|cache|redis|logger|log|ctx)\.", line[:m.start(2)][-30:]):
        return m.group(0).strip()[:80]
    m = SDK_CALL.search(line)
    return m.group(0).strip()[:80] if m else ""


def _extra_blocks(s) -> list[tuple[int, int, str]]:
    """Transaction blocks the transaction kind's reader does not know: a unit-of-work or transaction helper taking a
    closure (`atomically(ctx, uow, func(ctx) error {`, `runInTransaction(async (tx) => {`), and a Python session block
    that commits or locks rows."""
    out = []
    if s.lang == "python":
        for i, ln in enumerate(s.lines):
            m = PY_SESSION.match(ln)
            if not m:
                continue
            ind, j = len(m.group(1)), i + 1
            while j < len(s.lines) and (not s.lines[j].strip() or len(s.lines[j]) - len(s.lines[j].lstrip()) > ind):
                j += 1
            body = "\n".join(s.lines[i:j])
            if re.search(r"\.commit\(|with_for_update|select_for_update|\.begin\(", body):
                out.append((i + 1, j, "session block"))
        return out
    from ..kinds.transaction.shapes import match_brace, strip_strings
    lines = s.nocom.splitlines()
    for i, ln in enumerate(lines):
        m = GENERIC_TX.search(ln)
        if not m:
            continue
        if re.match(r"\s*(?:func|function|def|export\s+(?:async\s+)?function|async\s+function)\b", ln) and "func(" not in ln[m.end():]:
            continue
        for k in range(i, min(i + 6, len(lines))):
            c = CLOSURE.search(lines[k], m.end() if k == i else 0)
            if c:
                col = strip_strings(lines[k]).find("{", c.start())
                end = match_brace(lines, k, col) if col >= 0 else None
                if end is not None and end > i:
                    out.append((i + 1, end + 1, f"closure passed to {m.group(1)}"))
                break
    return out


def _hop(s, a: int, z: int) -> list[str]:
    """Outside calls one call away: a function of the same file called from lines a..z."""
    names = {f["name"]: f for f in s.funcs}
    facts = []
    for n in range(a, z + 1):
        for nm in set(re.findall(r"(?<![\w])(?:\w+\.)?(\w+)\s*\(", s.line(n))):
            f = names.get(nm)
            if not f or f["start"] <= a <= f["end"]:
                continue
            for k in range(f["start"], f["end"] + 1):
                o = _outside(s.line(k))
                if o:
                    facts.append(f"outside call via {nm}() at line {n}: {o} (line {k})")
                    break
    return facts


def find(ctx) -> list[dict]:
    from ..kinds.transaction import shapes
    out = []
    for s in ctx.sources(("python", "go", "typescript", "java", "kotlin", "rust")):
        lang = {"kotlin": "java"}.get(s.lang, s.lang)
        try:
            blocks = shapes.blocks(s.nocom, lang)
        except Exception:       # noqa: BLE001
            blocks = []
        known = [(b["line"], b["end_line"]) for b in blocks]
        for a, z, form in _extra_blocks(s):
            if not any(x[0] <= a <= x[1] for x in known):
                blocks.append({"line": a, "end_line": z, "form": form})
        covered = set()
        for b in blocks:
            if b.get("read_only"):
                continue
            facts, a, z = [], b["line"], b["end_line"]
            try:
                for c in shapes.block_calls(s.nocom, lang, b):
                    facts.append(f"{c['what']} call at line {c['line']}" + (f" via {c['via']}()" if c.get("via") else "") + f": {c['text']}")
            except Exception:       # noqa: BLE001
                pass
            for n in range(a + 1, z + 1):
                o = _outside(s.line(n))
                if o:
                    facts.append(f"outside call at line {n}: {o}")
            facts += _hop(s, a, z)
            for n in range(a + 1, z + 1):
                d = DYNAMIC.match(s.line(n))
                if d and any(re.search(rf"(?<![\w.]){re.escape(d.group(1))}\s*\(", s.line(k)) for k in range(n + 1, z + 1)):
                    facts.append(f"calls a function looked up at run time, {d.group(1)}(), from line {n}")
                    break
            f = s.func_at(a)
            rx = FUNC_PARAM.get(lang)
            if rx:
                head = s.span(f["start"], min(f["start"] + 6, f["end"])) if f else ""
                head += s.span(max(1, a - 15), a)
                for name in set(rx.findall(head)):
                    for n in range(a + 1, z + 1):
                        if re.search(rf"(?<![\w.]){re.escape(name)}\s*\(", s.line(n)):
                            facts.append(f"calls the function it was handed, {name}(), at line {n}")
                            break
            if facts:
                covered.update(range(a, z + 1))
                out.append(place("side_effect_tx", s, a, [f"transaction block lines {a}-{z} ({b['form']})"] + list(dict.fromkeys(facts))))
        for f in s.funcs:
            if f["end"] - f["start"] > 400:
                continue
            for n in range(f["start"] + 1, f["end"] + 1):
                if n in covered:
                    continue
                o = _outside(s.line(n))
                if not o or not ACTS.search(o):
                    continue
                after = [k for k in range(n + 1, f["end"] + 1) if DB_WRITE.search(s.line(k)) and not _outside(s.line(k))]
                if after:
                    out.append(place("side_effect_tx", s, n, [f"outside call {o} then a database write at line {after[0]}: "
                                                              f"{s.line(after[0]).strip()[:120]}"]))
                    break
    return out
