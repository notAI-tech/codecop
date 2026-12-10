"""Message subjects (NATS and NATS JetStream) published and consumed, as queues (parsed, no model).

Publish: `.publish(subject, ..)` (also `publish_async`, Go `Publish` / `PublishMsg`, Rust `publish(..)`) whose subject is
a literal or a constant (discover/workflow_starts.resolve); a subject built at run time is counted, not kept.
Consume: `.subscribe(subject)` / `pull_subscribe` / `QueueSubscribe` / a consumer's `filter_subject`, and, in a file
that starts a consumer, the constants named `..SUBJECT..` it declares with one literal subject (`REQUEST_SUBJECT =
"x.req.y"`). A stream's own subject list (`subjects=[..]`) is a stream definition, not a consumer; but a JetStream
consumer created on a stream with no filter of its own (`stream.create_consumer(pull::Config {..})`,
`get_or_create_consumer`, Go `CreateConsumer`) reads that stream's subjects, read from the stream config in the same
file. Constants are also read from the files beside a sender or consumer (a crate's `constants.rs`). A consumer in a
smoke test, CI or helper script is marked `helper`: join.py does not count it when a real consumer exists. A wildcard consumer
(`x.req.*`, `x.>`) reads every published subject it matches. Each subject is one queue store (more.queue_id), so the
join across repositories pairs senders and consumers in any repository. The sender or consumer is the function the line
is in; entry points are not traced from it (the text call graph does not read Python or Rust).
Request/reply: `.request(subject, ..)` (Go `Request` / `RequestMsg` / `RequestWithContext`) is a publish that waits for an
answer (`how: request`); join.py links the requester to each consumer of that subject as a call (`how: request/reply`).
The answer goes to a reply inbox the client makes at run time (`msg.respond(..)`, `publish(msg.reply, ..)`, `_INBOX.*`):
counted as `reply`, never a queue of its own.
"""

from __future__ import annotations

import os
import re

from ..discover import workflow_starts as ws
from .base import Source
from .model import Map, at

EXT = {".py": "python", ".go": "go", ".rs": "rust", ".ts": "typescript", ".js": "typescript"}
PUB = re.compile(r"""\.\s*(?:publish|publish_async|Publish|PublishMsg|PublishAsync)\s*\(""")
SUB = re.compile(r"""\.\s*(?:subscribe|pull_subscribe|Subscribe|QueueSubscribe|PullSubscribe|ChanSubscribe)\s*\(|\bfilter_subject\s*[:=]\s*""")
REQ = re.compile(r"""\.\s*(?:request|request_with_headers|Request|RequestMsg|RequestWithContext|RequestMsgWithContext)\s*\(""")
REPLY = re.compile(r"(?i)\breply|_INBOX")
SUBJ_CONST = re.compile(r"""\b(?:const\s+|pub\s+const\s+)?([A-Z_]*SUBJECT[A-Z_]*)\s*(?::\s*&(?:'static\s+)?str\s*)?=\s*["']([\w.\-*>]+)["']""")
SUBJECT = re.compile(r"[\w\-]+(\.[\w\-*>]+)+")
CONSUMER = re.compile(r"""\.\s*(?:create_consumer|get_or_create_consumer|create_or_update_consumer|add_consumer|CreateConsumer|"""
                      r"""CreateOrUpdateConsumer|AddConsumer)\s*(?:::<[^>]*>)?\s*\(""")
STREAM_SUBJECTS = re.compile(r"""\b(?:subjects|Subjects)\s*[:=]\s*(?:vec!\s*|\[\]string\s*)?[\[{]([^\]}]*)[\]}]""")
FILTER = re.compile(r"""\b(?:filter_subjects?|FilterSubjects?)\b""")
HELPER = re.compile(r"(?:^|/)(?:ci|scripts?|helper_scripts|tools|tests?|smoke\w*|e2e|examples?|bench\w*|demo\w*)/|smoke|(?:^|/)test_|_test\.")


def _match(pattern: str, subject: str) -> bool:
    p, s = pattern.split("."), subject.split(".")
    for i, t in enumerate(p):
        if t == ">":
            return len(s) > i
        if i >= len(s) or (t != "*" and t != s[i]):
            return False
    return len(p) == len(s)


def apply(m: Map, src: Source) -> dict:
    from ..discover.outbound import _args
    from .more import _store_link, queue_id
    files = [f for f in src.code_files() if f[f.rfind("."):] in EXT]
    texts, named = {}, {}       # files that send or consume; files that name NATS (their constants: subjects)
    for f in files:
        t = "\n".join(src.lines(f))
        if "nats" in t.lower() or "jetstream" in t.lower():
            named[f] = t
            if ("publish" in t or "Publish" in t or "subscribe" in t or "Subscribe" in t or "filter_subject" in t
                    or REQ.search(t) or CONSUMER.search(t)):
                texts[f] = t
    if not texts:
        return {}
    beside = {os.path.dirname(f) for f in texts}        # constants of the files beside a sender or consumer
    for f in files:
        if f not in named and os.path.dirname(f) in beside:
            named[f] = "\n".join(src.lines(f))
    by_lang: dict[str, list[str]] = {}
    for f in named:
        by_lang.setdefault(EXT[f[f.rfind("."):]], []).append(f)
    index = ws.constants(src.root, by_lang, named)
    sends, takes = [], []           # (subject, file, line)
    counts = {"published": 0, "consumed": 0, "requested": 0, "runtime_subject": 0, "reply": 0}
    for f, t in texts.items():
        for how, rx in (("publish", PUB), ("request", REQ)):
            for c in rx.finditer(t):
                args = _args(t, c.end())
                v = ws.resolve(args[0], f, index) if args else None
                if v and SUBJECT.fullmatch(v) and not v.startswith("_INBOX"):
                    sends.append((v, f, t.count("\n", 0, c.start()) + 1, how))
                elif args and REPLY.search(args[0]):
                    counts["reply"] += 1       # the answer to a request: its inbox is made at run time
                elif how == "publish":
                    counts["runtime_subject"] += 1
        consumer = False
        for c in SUB.finditer(t):
            consumer = True
            expr = _args(t, c.end())[0] if c.group(0).endswith("(") and _args(t, c.end()) else \
                re.match(r"[^,\n)]+", t[c.end():]).group(0) if re.match(r"[^,\n)]+", t[c.end():]) else ""
            v = ws.resolve(expr, f, index) if expr else None
            if v and SUBJECT.fullmatch(v) and not v.startswith("_INBOX"):
                takes.append((v, f, t.count("\n", 0, c.start()) + 1))
        streams = [(s.start(), [v for v in (ws.resolve(re.sub(r"\.(?:to_string|into|to_owned)\(\)$", "", x.strip()), f, index)
                                            for x in s.group(1).split(",") if x.strip()) if v and SUBJECT.fullmatch(v)])
                   for s in STREAM_SUBJECTS.finditer(t)]
        streams = [s for s in streams if s[1]]
        for c in CONSUMER.finditer(t) if streams else ():
            args = _args(t, c.end())
            if FILTER.search(",".join(args)):
                continue        # its own filter: read by SUB
            consumer = True
            pos = c.start()
            near = min(streams, key=lambda s: abs(s[0] - pos))[1] if len(streams) > 1 else streams[0][1]
            for v in near:
                if not v.startswith("_INBOX"):
                    takes.append((v, f, t.count("\n", 0, pos) + 1))
        if consumer:
            for c in SUBJ_CONST.finditer(t):
                if "*" not in c.group(2) and ">" not in c.group(2):
                    takes.append((c.group(2), f, t.count("\n", 0, c.start()) + 1))
    published = {s for s, _, _, _ in sends}

    def unit(f: str, line: int) -> str:
        fn, first = src.enclosing(f, line)
        uid = m.id("unit", f"{f}#{fn or '?'}")
        m.add({"id": uid, "type": "unit", "kind": "function", "name": fn or "", "at": at(f, first or line), "found": "parsed"})
        return uid
    for s, f, line, how in dict.fromkeys(sends):
        _store_link(m, unit(f, line), s, "queue", "write", how, at(f, line), [])
        counts["requested" if how == "request" else "published"] += 1
    for s, f, line in dict.fromkeys(takes):
        for subj in ([p for p in published if _match(s, p)] or [s]) if ("*" in s or ">" in s) else [s]:
            _store_link(m, unit(f, line), subj, "queue", "read", "consume", at(f, line), [])
            counts["consumed"] += 1
            if HELPER.search(f):        # a smoke test or helper script: not the real consumer when there is one
                for l in m.links[-3:]:
                    if l["type"] == "reads" and l["at"] == at(f, line) and l["to"] == queue_id(subj):
                        l["helper"] = True
    return {k: v for k, v in counts.items() if v}


def link_requests(m: Map, s: dict, senders: list[dict], takers: list[dict]) -> int:
    """A request on a subject is a call to each consumer of the subject (the responder): one `calls` link each."""
    from .join import repo_of
    n = 0
    for a in senders:
        if a.get("how") != "request":
            continue
        for b in takers:
            if b["from"] == a["from"] or b["from"] not in m.things:
                continue
            link = {"type": "calls", "from": a["from"], "to": b["from"], "op": f"request {s['name']}", "at": a["at"],
                    "found": "parsed", "how": "request/reply", "match": f"request on subject {s['name']}, answered by its consumer"}
            if repo_of(a["from"]) != repo_of(b["from"]):
                link["across_repos"] = True
            m.link(link)
            n += 1
    return n
