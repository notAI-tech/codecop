"""idempotency: where a repeated or retried event or request is recognised, or should be.

Places: (1) an insert that ignores a conflict (ON CONFLICT DO NOTHING, INSERT IGNORE, skipDuplicates, get_or_create,
onConflictDoNothing, a conditional put): the key decides what counts as the same; the callers of such a function or
named query too (where the outcome is recorded is decided there); (2) a unique-violation caught as "already seen";
(3) a "seen before" check on an event, webhook, delivery or idempotency record; (4) a fingerprint or dedupe key being
built; (5) a POST route that creates money-like or scarce things (orders, payments, bookings, transfers, expenses...)
with no idempotency key read in its file.
"""

from __future__ import annotations

import re

from . import place
from .src import MIGRATION

IGNORE = re.compile(r"(?i)ON\s+CONFLICT[^;]*?DO\s+NOTHING|INSERT\s+(?:OR\s+)?IGNORE|skipDuplicates\s*:\s*true|\bget_or_create\(|"
                    r"aget_or_create\(|onConflictDoNothing\(|\.orIgnore\(|ignore_conflicts\s*=\s*True|FirstOrCreate\(|"
                    r"clause\.OnConflict\{[\s\S]{0,300}?DoNothing:\s*true|\.upsert\(\s*\{[\s\S]{0,400}?update\s*:\s*\{\s*\}|attribute_not_exists\(|\bSETNX\b|\.setnx\(|\bSetNX\(|NX\s*:\s*true|"
                    r"['\"]NX['\"]")
DUP_CATCH = re.compile(r"(?i)isUniqueViolation|UniqueViolation|IntegrityError|P2002|23505|ER_DUP_ENTRY|duplicate key|"
                       r"unique constraint|UniqueConstraint\w*Error|DuplicateKey\w*|ErrDuplicated\w*|SQLITE_CONSTRAINT_UNIQUE")
SEEN = re.compile(r"(?i)\b(?:idempot\w*|dedupe?\w*|processed_?events?|processedEvents?|webhook_?events?|webhookEvents?|"
                  r"stripe_?events?|event_?log|inbox\w*|already_?processed|alreadyProcessed|is_?duplicate|isDuplicate|"
                  r"delivery_?id|deliveryId|message_?id|messageId|event_?id|eventId)\b")
DB_ON_LINE = re.compile(r"(?i)\.(?:find\w*|get\w*|exists|count|filter|first|query\w*|select|where|insert\w*|create\w*|"
                        r"save|upsert|Exec\w*|QueryRow\w*|Scan|execute)\s*\(|\bSELECT\b|\bINSERT\b|\bEXISTS\b")
FINGER = re.compile(r"(?i)\b(?:fingerprint|dedupe?_?key|dedupKey|dedupeKey|idempotency_?key|idempotencyKey|unique_?hash|row_?hash|"
                    r"content_?hash)\b\s*:?=(?!=)")
MONEY_ROUTE = re.compile(r"(?i)(order|payment|pay\b|charge|booking|book\b|reservation|reserve|transfer|expense|invoice|checkout|"
                         r"credit|debit|withdraw|deposit|ticket|purchase|subscription|refund|top-?up|wallet|transaction|settle)")
KEY_READ = re.compile(r"(?i)idempot")


def _callers(ctx, name: str, skip_rel: str = "") -> list:
    if not name or len(name) < 4:
        return []
    idx = getattr(ctx, "_call_index", None)
    if idx is None:     # every `.name(` / ` name(` call in the server files, once per run
        idx = {}
        for cs in ctx.sources():
            for k, m in cs.finditer(re.compile(r"[.\s](\w{4,})\(")):
                idx.setdefault(m.group(1), []).append((cs, k))
        ctx._call_index = idx
    out = [(cs, k) for cs, k in idx.get(name, []) if cs.rel != skip_rel
           and not re.match(r"\s*(?:func|def|function|async\s+def)\b", cs.line(k))]
    return out[:4]


def find(ctx) -> list[dict]:
    out, seen = [], set()

    def add(s, n, facts):
        if (s.rel, n) not in seen:
            seen.add((s.rel, n))
            out.append(place("idempotency", s, n, facts))
    for s in ctx.sources():
        for n, m in s.finditer(IGNORE):
            ln = s.line(n)
            add(s, n, [f"insert that keeps the first row on a conflict: {ln.strip()[:160]}"])
            f = s.func_at(n)
            for cs, k in _callers(ctx, f["name"] if f else "", s.rel):
                add(cs, k, [f"calls {f['name']} ({s.rel}:{n}), an insert that keeps the first row on a conflict"])
        for n, m in s.finditer(DUP_CATCH):
            if re.search(r"(?i)\b(?:catch|except|if|return|errors\.(?:Is|As)|instanceof|case)\b|\?|=>", " ".join(s.lines[max(0, n - 2):n])):
                add(s, n, [f"a unique violation taken as 'already done': {s.line(n).strip()[:160]}"])
        for n, m in s.finditer(SEEN):
            win = " ".join(s.lines[max(0, n - 2):n + 2])
            if DB_ON_LINE.search(win) and not re.search(r"^\s*(?:import|from|type|interface|export\s+(?:type|interface))\b", s.line(n)):
                add(s, n, [f"repeat check on {m.group(0)}: {s.line(n).strip()[:160]}"])
                break       # one per file: the question reads the flow
        for n, m in s.finditer(FINGER):
            add(s, n, [f"dedupe key built: {s.line(n).strip()[:160]}"])
    # named queries (sqlc and friends) that keep the first row: their callers
    for rel in ctx.schema:
        if not rel.endswith(".sql") or MIGRATION.search(rel):
            continue
        text = ctx.text(rel)
        for m in re.finditer(r"--\s*name:\s*(\w+)[^\n]*\n(.*?)(?=--\s*name:|\Z)", text, re.S):
            if IGNORE.search(m.group(2)):
                for cs, k in _callers(ctx, m.group(1)):
                    add(cs, k, [f"calls query {m.group(1)} ({rel}), an insert that keeps the first row on a conflict"])
    for ep in (ctx.inventory or {}).get("entry_points") or []:
        name = str(ep.get("name") or "")
        if ep.get("kind") != "http" or not re.match(r"(?i)(POST|PUT)\s", name) or not MONEY_ROUTE.search(name):
            continue
        s = ctx.src(str(ep.get("file") or ""))
        if s is None or KEY_READ.search(s.text):
            continue
        add(s, int(ep.get("line") or 1), [f"route {name} creates or changes something money-like; no idempotency key read in its file"])
    return out
