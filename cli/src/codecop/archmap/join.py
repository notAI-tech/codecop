"""Several repositories in one map: each repository's map, merged, and the links across them (parsed first).

- HTTP: a call matched to a route of another repository. The templates follow the service map's rules (backend
  `servicelinks.py`: a parameter is `{}`; equal, or equal after a mount prefix). The host the call names (an env var
  name, a config key or a literal host) picks the repository when it shares a word with its name; a route registered
  as a prefix (`PathPrefix("/accounts")`) takes every path under it. A proxy (the incoming request's own path sent
  on) is linked to the routes under its prefix. A URL taken from a request field is the URL the caller put in that
  field. A call whose host names no connected repository is kept as "source not connected", never dropped.
  A front end's relative call (a page, or a front-end file, no host) is same-origin: it is linked to a route of its
  own repository when one fits; it goes to another repository only when the repository's dev or deploy proxy config
  sends its path there, or when no own route fits and exactly one other repository's does (then "path only").
- Queues: one store per queue or topic name (`store:queue/<name>`): its senders and its consumers, in any repository.
- Stores: a table or collection of the same name in two repositories is one store only when one repository defines
  it and the other only uses it, or their columns fit; otherwise it is listed as a question, not joined.
- Hand-offs: for each link across repositories, the fields the caller sends and the fields the other end accepts and
  uses; a field on one side only is a difference, said as such.
"""

from __future__ import annotations

import re
from collections import defaultdict

from .model import Map

CATCH_ALL = re.compile(r"\{\*|\{[^{}]*:path\}|\[\.\.\.|/:\w+\*$|/\*\w*$")     # `{*rest}`, `{p:path}`, `[...slug]`, `:p*`, `/*`
_PARAM = re.compile(r"^(?:\{.*\}|:.+|<.+>|\[.+\]|\*.*|…|\$.*)$")
AT_KEYS = {"at", "sql_at", "default_at", "schedule_at", "callback_at", "name_at", "handler", "getter", "from_response"}
HOST_STOP = {"url", "host", "uri", "addr", "address", "endpoint", "service", "svc", "api", "base", "http", "https", "port",
             "server", "domain", "localhost"}


def template(path: str) -> tuple[str, ...]:
    """Route or call path -> segments, each parameter `{}` (the service map's rule)."""
    segs = [s for s in (path or "").split("?")[0].strip().lower().split("/") if s]
    return tuple("{}" if _PARAM.match(s) else re.sub(r"\{[^{}]*\}|\$\{[^{}]*\}", "", s) or "{}" for s in segs)


def split_route(name: str) -> tuple[str, str]:
    method, _, path = (name or "").partition(" ")
    if not path.startswith("/"):
        return "ANY", name
    return method.upper(), path


def fit(call: tuple, route: tuple, prefix: bool = False) -> float:
    """0: no; 3: equal; 2: the route has a parameter where the call has a literal; 1: under a prefix route, or after a
    mount prefix; 0.5: the call has a run-time part where the route has a literal (it may be that literal, or not)."""
    def same(a, b):
        if len(a) != len(b) or not a:
            return 0
        if a == b:
            return 3
        if not all(x == y or y == "{}" or x == "{}" for x, y in zip(a, b)) or not any(x == y and x != "{}" for x, y in zip(a, b)):
            return 0
        return 0.5 if any(x == "{}" and y != "{}" for x, y in zip(a, b)) else 2
    got = same(call, route)
    if got >= 1:
        return got
    if prefix and len(call) >= len(route) and (not route or same(call[:len(route)], route) >= 1):
        return 1
    for long, short in ((call, route), (route, call)):
        if len(long) - 2 <= len(short) < len(long) and sum(1 for s in short if s != "{}") >= 2:
            if all(s != "{}" for s in long[:len(long) - len(short)]) and long[len(long) - len(short):] == short:
                return 1
    return got


def words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in HOST_STOP}


def repo_of(tid: str) -> str:
    return tid.split(":", 1)[-1].split("/", 1)[0] if ":" in tid else ""


# -- merge ---------------------------------------------------------------------------------------------------------------

def _prefix(x, repo: str):
    if isinstance(x, dict):
        return {k: (_prefix_at(v, repo) if k in AT_KEYS and isinstance(v, str) else
                    [(_prefix_at(a, repo) if isinstance(a, str) else a) for a in v] if k == "also_at" and isinstance(v, list) else
                    _prefix(v, repo)) for k, v in x.items()}
    if isinstance(x, list):
        return [_prefix(v, repo) for v in x]
    return x


def _prefix_at(v: str, repo: str) -> str:
    if not v or v.startswith(repo + ":") or not re.search(r":\d+(?:-\d+)?$", v):
        return v
    return f"{repo}:{v}"


def merge(maps: list[Map]) -> Map:
    """One map of several repositories: ids keep their repository; every `at` gets `repo:` in front."""
    if len(maps) == 1:
        return maps[0]
    out = Map(repo="+".join(m.repo for m in maps), commit="")
    out.product = {"repos": [{"repo": m.repo, "commit": m.commit, **{k: v for k, v in m.product.items()
                                                                     if v and k not in ("version", "ladder") and isinstance(v, dict)}} for m in maps],
                   "version": maps[0].product.get("version")}
    for m in maps:
        for t in m.things.values():
            t = _prefix(t, m.repo)
            have = out.things.get(t["id"])
            if have and t["type"] == "store":       # a queue named in two repositories: one store
                have["filled_by"] = (have.get("filled_by") or []) + [f for f in t.get("filled_by") or [] if f not in (have.get("filled_by") or [])]
                if not have.get("at") and t.get("at"):
                    have["at"] = t["at"]
                continue
            out.add(t)
        for l in m.links:
            out.link(_prefix(l, m.repo))
        out.records += [_prefix(r, m.repo) for r in m.records]
        out.not_read += [{**_prefix(n, m.repo), "repo": m.repo} for n in m.not_read]
        if m.product.get("ladder"):
            out.product.setdefault("ladder", {})[m.repo] = m.product["ladder"]
    return out


# -- links across repositories ------------------------------------------------------------------------------------------

class Routes:
    def __init__(self, m: Map):
        self.by_repo: dict[str, list[tuple[str, tuple, bool, dict]]] = defaultdict(list)
        for e in m.of_type("entry"):
            if e["kind"] not in ("endpoint",):
                continue
            meth, path = split_route(e["name"])
            if not path.startswith("/"):
                continue
            prefix = bool((e.get("trigger") or {}).get("prefix")) or path.endswith("*") or bool(CATCH_ALL.search(path))
            t = template(path.rstrip("*"))
            self.by_repo[repo_of(e["id"])].append((meth, t, prefix, e))

    def match(self, repo: str, method: str, path: str, hosted: bool = True) -> list[tuple[float, dict]]:
        """The best-fitting routes of a repository; a prefix route with no literal segment (`/`) only when the call's
        host names the repository."""
        ct = template(path)
        out = []
        for meth, t, prefix, e in self.by_repo.get(repo, ()):
            if method not in ("ANY", "") and meth not in ("ANY", method.upper()):
                continue
            if prefix and not hosted:
                continue        # a catch-all or prefix route takes any path: only a call whose host names its repository
            q = fit(ct, t, prefix)
            if q:
                out.append((q, e))
        if not out:
            return []
        best = max(q for q, _ in out)
        return [(q, e) for q, e in out if q == best]


FRONT_END = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".svelte", ".html", ".htm")


def _same_origin(m: Map, l: dict) -> bool:
    """A call with no host from a page or a front-end file: the browser sends it to whoever served the page."""
    if m.things.get(l["from"], {}).get("kind") == "page":
        return True
    f = l["at"].split(":", 1)[-1].rsplit(":", 1)[0].lower()
    return f.endswith(FRONT_END) and not re.search(r"(^|/)(server|backend)s?/", f)


def _proxy_rule(rules: list[dict], file: str, path: str) -> dict | None:
    """The dev or deploy proxy rule (spa.dev_proxies) that takes this call: the config nearest the calling file, the
    longest path prefix."""
    best = None
    for r in rules:
        d, pre = r.get("dir") or "", r["prefix"].rstrip("/")
        if d and not file.startswith(d + "/"):
            continue
        if pre and not (path == pre or path.startswith(pre + "/")):
            continue
        k = (len(d), len(pre))
        if best is None or k > best[0]:
            best = (k, r)
    return best[1] if best else None


def _host_repos(host: str, repos: list[str]) -> list[str]:
    w = words(host)
    if not w:
        return []
    return [r for r in repos if w & words(r) or host.lower() == r.lower()]


def join(m: Map) -> dict:
    """Links across the repositories of a merged map. Returns counts by kind; questions go to `m.product["questions"]`."""
    repos = [r["repo"] for r in m.product.get("repos") or [{"repo": m.repo}]]
    from . import viaqueue          # writes through a queue whose consumer routes on the message's table
    viaqueue.finish(m)
    routes = Routes(m)
    counts: dict[str, int] = defaultdict(int)
    questions: dict[str, dict] = {}
    new_links = []
    calls = [l for l in m.links if l["type"] == "calls" and (l.get("call") or {}).get("kind", "http") == "http" and l.get("call")]
    incoming: dict[str, list[dict]] = defaultdict(list)       # entry -> cross links into it (for request-field URLs)

    def emit(l: dict, e: dict, how: str, q: int, extra: dict | None = None):
        link = {"type": "calls", "from": l["from"], "to": e["id"], "op": e["name"], "at": l["at"], "found": "parsed",
                "across_repos": True, "match": how + ("" if q >= 2 else ", template fits after a prefix" if q == 1 else ""),
                **(extra or {})}
        if l.get("sends"):
            link["sends"] = l["sends"]
        new_links.append(link)
        incoming[e["id"]].append(link)
        l["_replaced"] = True
        counts["http"] += 1


    def home(l: dict, es: list[tuple[float, dict]], how: str):
        """A same-origin call served by its own repository's route: linked there, not across."""
        for q, e in es[:3]:
            new_links.append({"type": "calls", "from": l["from"], "to": e["id"], "op": e["name"], "at": l["at"], "found": "parsed",
                              "match": how + ("" if q >= 2 else ", template fits after a prefix"),
                              **({"sends": l["sends"]} if l.get("sends") else {})})
        l["_replaced"] = True
        counts["same_origin"] += 1

    proxies = {r["repo"]: (r.get("dev_proxy") or {}).get("rules") or [] for r in m.product.get("repos") or []}
    pending = []
    for l in calls:
        c = l["call"]
        me = repo_of(l["from"])
        others = [r for r in repos if r != me]
        host = c.get("host_hint") or ""
        hosted = _host_repos(host, others)
        via_proxy = ""
        if not host and c.get("path") and not c.get("proxy") and not c.get("no_constant_path") and _same_origin(m, l):
            # a relative call of a front end goes to whoever served the page: its own repository, unless the dev or
            # deploy proxy config sends the path to another repository
            rule = _proxy_rule(proxies.get(me) or [], l["at"].split(":", 1)[-1].rsplit(":", 1)[0], c["path"])
            target = _host_repos(rule["host"], others) if rule else []
            if rule and target:
                hosted, host = target, rule["host"]
                via_proxy = f"dev proxy {rule['at']} sends {rule['prefix']} to {target[0]}"
                if rule.get("strip"):
                    c = {**c, "path": "/" + c["path"][len(rule["prefix"]):].lstrip("/")}
            else:
                own = [(q, e) for q, e in routes.match(me, c.get("method") or "ANY", c["path"], False) if q >= 1]
                if own:
                    home(l, own, "same origin: a relative call of the front end, served by a route of its own repository"
                         + (f" (dev proxy {rule['at']})" if rule else ""))
                    continue
        if c.get("from_field") or c.get("from_response"):
            pending.append(l)
            continue
        if c.get("proxy"):
            targets = hosted
            src = m.things.get(l["from"], {})
            own = split_route(src.get("name", ""))[1] if src.get("kind") == "endpoint" else ""
            pre = template(own.rstrip("*"))
            deeper = own.endswith("/*")         # `/x/*` passes on only paths below /x
            got = 0
            for r in targets:
                for meth, t, prefix, e in routes.by_repo.get(r, ()):
                    if (c.get("method") in ("ANY", "", meth) or meth == "ANY") and t[:len(pre)] == pre and pre \
                            and (len(t) > len(pre) or not deeper):
                        emit(l, e, f"proxy to {r}: the request's own path", 3, {"proxy": True})
                        got += 1
            if not got:
                _unconnected(questions, l, host or "(request path)", repos)
            continue
        if not c.get("path") or c.get("no_constant_path"):
            if hosted:
                pending.append(l)
            else:
                _unconnected(questions, l, host or "(no constant path)", repos)
            continue
        cands = []
        for r in (hosted or ([] if host and not hosted and "." in host else others)):
            for q, e in routes.match(r, c.get("method") or "ANY", c["path"], bool(hosted)):
                if q >= 1 or hosted:
                    cands.append((q, r, e))
        if not cands:
            if not hosted and any(q >= 2 for q, _ in routes.match(me, c.get("method") or "ANY", c["path"], False)):
                counts["own_route"] += 1        # the calling repository serves the path itself (a script, its own client)
                continue
            if hosted or not host:
                counts["no_route"] += 1
            _unconnected(questions, l, host or c["path"], repos, route_missing=bool(hosted))
            continue
        best = max(q for q, _, _ in cands)
        if not hosted and max((q for q, _ in routes.match(me, c.get("method") or "ANY", c["path"], False)), default=0) >= best:
            counts["own_route"] += 1        # no host, and a route of the calling repository fits as well: not across
            continue
        top = [(q, r, e) for q, r, e in cands if q == best]
        if len({r for _, r, _ in top}) > 1:
            counts["ambiguous"] += 1
            continue
        for q, r, e in top[:3]:
            emit(l, e, via_proxy or (f"host {host} names {r}" if hosted else "path only: the only route that fits, no host names a repository"), q,
                 {"found": "parsed"} if hosted else {"found": "parsed", "confidence": "path only"})
    for l in pending:            # URLs a caller put in a request field, or links from another call's response
        c = l["call"]
        me = repo_of(l["from"])
        done = False
        if c.get("from_field"):
            for inc in incoming.get(l["from"], ()):
                v = ((inc.get("sends") or {}).get("values") or {}).get(c["from_field"])
                if not v:
                    continue
                target = v.get("path") and _host_repos(v.get("host_hint") or "", [r for r in repos if r != me])
                if target:
                    for q, e in routes.match(target[0], c.get("method") or "GET", v["path"]):
                        emit(l, e, f"URL from field {c['from_field']} sent at {inc['at']}", q)
                        done = True
                elif v.get("from_response_repo") or v.get("host_hint"):
                    r = (v.get("from_response_repo") or "") or next(iter(_host_repos(v.get("host_hint") or "", repos)), "")
                    if r:
                        _repo_only(m, new_links, l, r, f"URL from field {c['from_field']}, a link {r} returned (at {inc['at']})")
                        counts["http_repo_only"] += 1
                        done = True
        elif c.get("from_response"):
            r = next(iter(_host_repos(c.get("host_hint") or "", [x for x in repos if x != me])), "")
            if r:
                _repo_only(m, new_links, l, r, f"URL is a link in the response of the call at {c['from_response']}")
                counts["http_repo_only"] += 1
                done = True
        elif c.get("host_hint"):
            r = next(iter(_host_repos(c["host_hint"], [x for x in repos if x != me])), "")
            if r:
                _repo_only(m, new_links, l, r, f"host {c['host_hint']} names {r}; path known only at run time")
                counts["http_repo_only"] += 1
                done = True
        if not done:
            _unconnected(questions, l, c.get("host_hint") or c.get("from_field") or "(run-time URL)", repos)
    m.links = [l for l in m.links if not l.pop("_replaced", False)]     # a call matched across: its outside placeholder goes
    m._link_keys = {(l["type"], l["from"], l["to"], l.get("at")) for l in m.links}
    for l in new_links:
        m.link(l)
    tidy(m)
    # queues: senders and consumers of one queue, in different repositories
    from . import subjects
    for s in m.of_type("store"):
        if s["kind"] != "queue":
            continue
        senders = [l for l in m.links if l["to"] == s["id"] and l["type"] == "writes"]
        takers = _real(l for l in m.links if l["to"] == s["id"] and l["type"] == "reads")
        for a in senders:
            for b in takers:
                if repo_of(a["from"]) != repo_of(b["from"]):
                    counts["queue"] += 1
        rr = subjects.link_requests(m, s, senders, takers)     # a request is a call to its responder
        if rr:
            counts["request_reply"] += rr
        if senders and not takers:
            questions[f"queue:{s['name']}"] = {"ask": f"who consumes queue {s['name']}? no connected repository reads it",
                                               "at": senders[0]["at"], "calls": len(senders)}
        if takers and not senders:
            questions[f"queue:{s['name']}"] = {"ask": f"who sends to queue {s['name']}? no connected repository writes it",
                                               "at": takers[0]["at"], "calls": len(takers)}
    counts["shared_stores"] = _shared(m, questions)
    m.product["questions"] = sorted(questions.values(), key=lambda q: -q.get("calls", 1))
    counts["handoffs"] = handoffs(m)
    counts["unconnected"] = sum(1 for q in questions.values() if q.get("kind") == "unconnected")
    m.product["join"] = dict(counts)
    return dict(counts)


def tidy(m: Map) -> None:
    """Entry points' `calls` effects follow the links; an outside thing no link points at goes."""
    used = {l["to"] for l in m.links}
    for e in m.of_type("entry"):
        calls = list(dict.fromkeys(l["to"] for l in m.links if l["from"] == e["id"] and l["type"] == "calls"))
        e["effects"] = [x for x in e["effects"] if not x.get("calls")] + [{"calls": c} for c in calls]
    for tid in [t["id"] for t in m.of_type("external") if t["id"] not in used]:
        del m.things[tid]


def _repo_only(m: Map, out: list, l: dict, repo: str, because: str) -> None:
    xid = f"external:{repo}/(route known at run time)"
    m.add({"id": xid, "type": "external", "name": "(route known at run time)", "connected": True, "found": "parsed",
           "at": l["at"], "unknown": ["route"]})
    l["_replaced"] = True
    out.append({"type": "calls", "from": l["from"], "to": xid, "op": f"{l['call'].get('method', '')} {repo} ?", "at": l["at"],
                "found": "parsed", "across_repos": True, "match": because, "unknown": ["route"],
                **({"sends": l["sends"]} if l.get("sends") else {})})


def _unconnected(questions: dict, l: dict, host: str, repos: list[str], route_missing: bool = False) -> None:
    """A call whose other end is in no connected repository: a question, never a guess."""
    c = l.get("call") or {}
    named = bool(c.get("host_hint")) and not route_missing
    key = ("route:" if route_missing else "host:" if named else "where:") + (host if named or route_missing else l["at"])
    if route_missing:
        ask = f"{c.get('method', '')} {c.get('path', '')}: no route of {host} fits; is it served elsewhere?"
    elif named:
        ask = f"connect the repository that serves {host}? its calls end outside the connected code"
    else:
        what = (f"a URL from request field {c['from_field']}" if c.get("from_field") else
                "a link from another call's response" if c.get("from_response") else
                f"{c.get('method', '')} {c.get('path') or 'a URL'} with no host")
        ask = f"where does this call go? {what}"
    q = questions.setdefault(key, {"kind": "unconnected", "host": host if named else "", "calls": 0, "at": l["at"], "ask": ask})
    q["calls"] += 1
    l["not_connected"] = True


def _real(takers) -> list[dict]:
    """Consumers of a queue; a smoke test or helper script (`helper`, subjects.py) only when no real one exists."""
    takers = list(takers)
    return [l for l in takers if not l.get("helper")] or takers


def _shared(m: Map, questions: dict) -> int:
    """Tables and collections named in two repositories: one store when one repository defines it and the other only
    uses it, or their columns fit; otherwise a question."""
    by: dict[str, list[dict]] = defaultdict(list)
    for s in m.of_type("store"):
        if s["kind"] != "queue":
            by[s["name"].lower()].append(s)
    joined = 0
    for name, ss in by.items():
        if len({repo_of(s["id"]) for s in ss}) < 2:
            continue
        used = {repo_of(s["id"]) for s in ss for l in m.links if l["to"] == s["id"] and l["from"].startswith("entry:")}
        clash = _clash(ss)
        if clash:       # read as different engines (or schemas) in two repositories: two stores that share a name
            for s in ss:
                s["store_group"] = f"{name}@{','.join(sorted(s.get('engines') or [])) or '?'}"
                s["apart_because"] = clash
        if len(used) < 2:
            continue        # in one repository named only by code no entry point reaches (fixtures, scripts): not asked
        if clash:
            questions[f"store:{name}"] = {"kind": "same_name", "ask": f"{name}: {clash}; kept as separate stores. Same data?",
                                          "at": ss[0].get("at") or "", "calls": len(ss)}
            continue
        defined = [s for s in ss if s.get("at") and "definition" not in (s.get("unknown") or [])]
        cols = [set(s.get("columns") or []) for s in ss]
        fits = len(defined) == 1 or (all(cols) and len(set.intersection(*cols)) >= 0.5 * min(len(c) for c in cols))
        if fits:
            for s in ss:
                s["same_as"] = sorted(x["id"] for x in ss if x is not s)
                s["same_because"] = "defined in one repository, used by the other" if len(defined) == 1 else "columns fit"
            joined += 1
        else:
            questions[f"store:{name}"] = {"kind": "same_name", "ask": f"is {name} in {', '.join(sorted(repo_of(s['id']) for s in ss))} one store?",
                                          "at": ss[0].get("at") or "", "calls": len(ss)}
    return joined


def _clash(ss: list[dict]) -> str:
    """Why same-name stores of different repositories cannot be one: the engines their statements were read as differ,
    or the schemas (databases) their names are qualified with. "" when nothing known differs."""
    by_repo: dict[str, dict[str, set[str]]] = defaultdict(lambda: {"engines": set(), "schemas": set()})
    for s in ss:
        for k in ("engines", "schemas"):
            by_repo[repo_of(s["id"])][k] |= {x.lower() for x in s.get(k) or []}
    repos = sorted(by_repo)
    # engines only: a schema or database qualifier was too often an alias or a test fixture's to split on (kept on the store)
    for k, word in (("engines", "engine"),):
        for i, a in enumerate(repos):
            for b in repos[i + 1:]:
                x, y = by_repo[a][k], by_repo[b][k]
                if x and y and not x & y:
                    return f"{word} {'/'.join(sorted(x))} in {a}, {'/'.join(sorted(y))} in {b}"
    return ""


# -- hand-off records -------------------------------------------------------------------------------------------------------

def handoffs(m: Map) -> int:
    """One record per link across repositories: fields sent, fields the other end accepts and uses, the difference."""
    m.records = [r for r in m.records if r.get("form") != "handoff"]
    n = 0
    for l in m.links:
        if l["type"] != "calls" or not l.get("across_repos") or l["to"] not in m.things or m.things[l["to"]]["type"] != "entry" \
                or l.get("how") == "request/reply":      # its queue hand-off below says what goes across
            continue
        n += _handoff(m, "http", l["from"], l["to"], l["op"], l.get("sends"), m.things[l["to"]].get("body"), l["at"])
    for s in m.of_type("store"):
        if s["kind"] != "queue":
            continue
        takers = _real(x for x in m.links if x["to"] == s["id"] and x["type"] == "reads")
        for a in (x for x in m.links if x["to"] == s["id"] and x["type"] == "writes"):
            for b in takers:
                if repo_of(a["from"]) != repo_of(b["from"]):
                    n += _handoff(m, "queue", a["from"], b["from"], s["name"], a.get("sends"), m.things[b["from"]].get("body"), a["at"])
    return n


def _handoff(m: Map, kind: str, frm: str, to: str, op: str, sends: dict | None, body: dict | None, where: str) -> int:
    rec = {"form": "handoff", "id": f"handoff:{repo_of(frm)}>{repo_of(to)}/{op}", "kind": kind, "op": op, "from": frm,
           "to": to, "at": where, "found": "parsed"}
    sent = (sends or {}).get("fields")
    if sends:
        rec["sends"] = {k: v for k, v in sends.items() if k in ("fields", "type", "at", "passes", "unknown")}
    if body:
        rec["reads"] = {k: v for k, v in body.items() if k in ("accepts", "uses", "type", "at", "passes")}
    acc = (body or {}).get("accepts")
    uses = (body or {}).get("uses")
    if sent is not None and sends and not sends.get("passes") and not sends.get("unknown"):
        if acc is not None:
            rec["sent_not_accepted"] = [f for f in sent if f not in acc]
            rec["accepted_not_sent"] = [f for f in acc if f not in sent]
        if uses is not None:
            rec["sent_not_used"] = [f for f in sent if f not in uses]
            rec["used_not_sent"] = [f for f in uses if f not in sent]
    if not sends and not body and (kind == "queue" or op.split(" ")[0] in ("POST", "PUT", "PATCH")):
        rec["unknown"] = ["fields"]     # a body goes across, and neither end could be read
    m.records.append(rec)
    return 1


# -- who writes and reads, across repositories ------------------------------------------------------------------------------

def who_rows(m: Map, sid: str) -> dict:
    """Writers and readers of a store (entry points, and code no entry point runs, kept apart) and the derived facts,
    mechanical only."""
    ids = {sid} | set(m.things.get(sid, {}).get("same_as") or [])
    w = [l for l in m.links if l["to"] in ids and l["type"] == "writes"]
    r = [l for l in m.links if l["to"] in ids and l["type"] == "reads"]
    we = [l for l in w if l["from"].startswith("entry:")]
    re_ = [l for l in r if l["from"].startswith("entry:")]
    facts = []

    def n(k: int, word: str) -> str:
        return f"{k} {word}{'' if k == 1 else 's'}"
    if we:
        repos = {repo_of(l["from"]) for l in we}
        facts.append(f"written from {n(len({l['at'] for l in we}), 'place')} by {n(len({l['from'] for l in we}), 'entry point')} "
                     f"in {n(len(repos), 'repo')}")
    if re_ and not we:
        facts.append("read but never written by an entry point of the connected repos"
                     + (f" (written only by code no entry point runs: {w[0]['at']})" if w else ""))
    if we and not re_:
        facts.append("written but never read by an entry point of the connected repos")
    wr, rr = sorted({repo_of(l["from"]) for l in we}), sorted({repo_of(l["from"]) for l in re_})
    if we and re_ and wr != rr:
        facts.append(f"written in {', '.join(wr)}; read in {', '.join(rr)}")
    elif len(rr) > 1:
        facts.append(f"read in {n(len(rr), 'repo')}")
    return {"writers": w, "readers": r, "entry_writers": we, "entry_readers": re_, "facts": facts}


def callers_of(m: Map, eid: str) -> list[dict]:
    return [l for l in m.links if l["type"] == "calls" and l["to"] == eid]


# -- text: one cited line per fact -----------------------------------------------------------------------------------------

def _n(m: Map, tid: str) -> str:
    t = m.things.get(tid)
    name = (t or {}).get("name") or tid.split("/", 1)[-1]
    return f"{repo_of(tid)} {name}" if tid.startswith(("entry:", "unit:")) else name


def _row(*cols: str) -> str:
    return "  ".join(c for c in cols if c)


def _list(xs: list[str], most: int = 6) -> str:
    return ", ".join(xs[:most]) + (f" +{len(xs) - most}" if len(xs) > most else "")


def handoff_text(r: dict) -> str:
    bits = []
    s = r.get("sends") or {}
    if s.get("fields"):
        bits.append("sends " + ", ".join(s["fields"]))
    elif s.get("passes"):
        bits.append(f"passes its own {s['passes']} on")
    rd = r.get("reads") or {}
    if rd.get("uses") is not None and rd.get("uses") != rd.get("accepts"):
        bits.append("uses " + (", ".join(rd["uses"]) or "none"))
    elif rd.get("accepts"):
        bits.append("accepts " + ", ".join(rd["accepts"]))
    for k, say in (("sent_not_accepted", "sent, not accepted"), ("sent_not_used", "sent, never used"),
                   ("accepted_not_sent", "accepted, never sent"), ("used_not_sent", "used, never sent")):
        if r.get(k):
            bits.append(f"{say}: {', '.join(r[k])}")
    if r.get("unknown"):
        bits.append("fields not read by parsing")
    return "; ".join(bits)


def lines_across(m: Map, depth: str = "line") -> list[str]:
    """The links across repositories, the hand-offs and their differences, who writes and reads each store across
    repositories, and the open questions. One cited line per fact."""
    out = []
    across = [l for l in m.links if l.get("across_repos")]
    if across:
        out.append("## Across repositories")
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for l in across:
            groups[(l["from"], l["at"], bool(l.get("proxy")))].append(l)
        for (frm, where, proxy), ls in groups.items():
            to = _list([m.things[l["to"]]["name"] for l in ls])
            out.append(_row("proxy" if proxy else "request" if ls[0].get("how") == "request/reply" else "calls", f"{_n(m, frm)} > {repo_of(ls[0]['to'])} {to}",
                            "(path only: no host names the repo)" if ls[0].get("confidence") == "path only" else
                            "" if ls[0].get("found") == "parsed" and not ls[0].get("unknown") else "(route known at run time)", where))
            if depth != "line" and ls[0].get("match"):
                out.append(_row("   because", ls[0]["match"]))
        for s in m.of_type("store"):
            if s["kind"] != "queue":
                continue
            w = [l for l in m.links if l["to"] == s["id"] and l["type"] == "writes"]
            r = [l for l in m.links if l["to"] == s["id"] and l["type"] == "reads"]
            for a in w:
                for b in r:
                    if repo_of(a["from"]) != repo_of(b["from"]):
                        out.append(_row("queue", f"{_n(m, a['from'])} > {s['name']} > {_n(m, b['from'])}", a["at"], b["at"]))
    hs = [r for r in m.records if r.get("form") == "handoff" and (r.get("sends") or r.get("reads") or r.get("unknown"))]
    if hs:
        out.append("## Hand-offs")
        for r in hs:
            out.append(_row(f"{_n(m, r['from'])} > {_n(m, r['to'])}" if r["kind"] == "http" else f"{_n(m, r['from'])} > {r['op']} > {_n(m, r['to'])}",
                            handoff_text(r), r["at"]))
            if depth != "line":
                if (r.get("sends") or {}).get("at"):
                    out.append(_row("   sent", (r.get("sends") or {}).get("type") or "", r["sends"]["at"]))
                if (r.get("reads") or {}).get("at"):
                    out.append(_row("   read", (r.get("reads") or {}).get("type") or "", r["reads"]["at"]))
    if len(m.product.get("repos") or []) > 1 or any(s["kind"] == "queue" for s in m.of_type("store")):
        out.append("## Who writes and reads")
        for s in sorted(m.of_type("store"), key=lambda t: (repo_of(t["id"]), t["name"].lower())):
            got = who_rows(m, s["id"])
            if not got["entry_writers"] and not got["entry_readers"]:
                continue        # named only by fixtures or scripts: in the store list, not here
            where = s.get("at") or ""
            out.append(_row(f"{s['name']} ({s['kind']}{', ' + repo_of(s['id']) if s['kind'] != 'queue' else ''})",
                            f"writers {len({l['from'] for l in got['entry_writers']})}", f"readers {len({l['from'] for l in got['entry_readers']})}",
                            "; ".join(got["facts"]), where))
            if depth != "line":
                by: dict[tuple, list[str]] = defaultdict(list)
                for l in got["entry_writers"]:
                    by[("writes", l.get("how") or "", l["at"])].append(m.things[l["from"]]["name"])
                for l in got["entry_readers"]:
                    by[("reads", "", l["at"])].append(m.things[l["from"]]["name"])
                for (kind, how, where), names in by.items():
                    out.append(_row(f"   {kind}{' (' + how + ')' if how else ''}", f"{repo_of(next(l['from'] for l in got['writers'] + got['readers'] if l['at'] == where))}",
                                    _list(sorted(set(names)), 4), where))
    qs = m.product.get("questions") or []
    if qs:
        out.append("## Questions")
        for q in qs:
            out.append(_row(q["ask"], f"({q['calls']})" if q.get("calls", 1) > 1 else "", q.get("at") or ""))
    return out


def who_lines(m: Map, name: str, head: str) -> list[str] | None:
    """`who` across repositories: a store (table, collection, queue) or an entry point (who calls it). None: not found."""
    q = name.lower().strip()
    stores = [s for s in m.of_type("store") if s["name"].lower() == q] or [s for s in m.of_type("store") if q in s["name"].lower()]
    if stores:
        out = [head]
        seen: set[str] = set()
        for s in stores[:3]:
            if s["id"] in seen:
                continue
            seen |= {s["id"]} | set(s.get("same_as") or [])
            out += store_lines(m, s)
        return out
    ents = [e for e in m.of_type("entry") if e["name"].lower() == q or e["name"].lower().endswith(" " + q)] or \
        [e for e in m.of_type("entry") if e["kind"] == "endpoint" and q in e["name"].lower() and callers_of(m, e["id"])]
    if ents:
        out = [head]
        for e in ents[:3]:
            cs = callers_of(m, e["id"])
            out.append(_row(f"{repo_of(e['id'])} {e['name']}", f"called from {len(cs)} place{'' if len(cs) == 1 else 's'}" if cs
                            else no_caller_text(m, e), e["at"]))
            for l in cs[:8]:
                out.append(_row("  by", _n(m, l["from"]), l["at"], "(path only: no host names the repo)" if l.get("confidence") == "path only" else ""))
            hs = [r for r in m.records if r.get("form") == "handoff" and r.get("to") == e["id"] and handoff_text(r)]
            for r in hs[:3]:
                out.append(_row("  hand-off", handoff_text(r), r["at"]))
        return out
    return None


def no_caller_text(m: Map, e: dict) -> str:
    """No call matched to an entry point: what was searched, and how many calls could still reach it. Never a bare
    "none": a call whose address or path is known only at run time is not matched by parsing."""
    meth, path = split_route(e["name"])
    open_ = [l for l in m.links if l["type"] == "calls" and (l.get("not_connected") or (l.get("call") or {}).get("no_constant_path"))
             and (l.get("call") or {}).get("kind", "http") == "http" and (l.get("call") or {}).get("method", "ANY") in ("ANY", "", meth)]
    repos = len(m.product.get("repos") or [1])
    if not path.startswith("/"):
        return f"nothing in the {repos} connected repos was found starting it by name"
    return (f"no call in the {repos} connected repos was matched to {path} by its path; {len(open_)} {meth if meth != 'ANY' else ''} "
            f"calls have an address or path known only at run time and could reach it: search the callers' code for the path")


def store_lines(m: Map, s: dict, most_writes: int = 8) -> list[str]:
    """One store for an agent: every place that writes it first (entry points with when they run, and code no entry
    point is seen running, said as such), then its readers counted per repository with a few lines each, then same-name
    stores kept apart. Short enough to keep under a reply cap."""
    from .base import how_often
    got = who_rows(m, s["id"])
    repos = sorted({repo_of(x) for x in [s["id"]] + list(s.get("same_as") or [])})
    eng = "/".join(s.get("engines") or [])
    out = [_row(f"{s['name']} ({s['kind']}, {', '.join(repos)}{'; ' + eng if eng else ''})", s.get("at") or "definition not found")]
    by: dict[tuple, list[str]] = defaultdict(list)
    for l in got["writers"]:
        t = m.things.get(l["from"], {})
        if t.get("type") == "entry":
            by[(l.get("how") or "write", l["at"])].append(f"{repo_of(l['from'])} {t['name']} ({how_often(t)})")
        else:
            by[(l.get("how") or "write", l["at"])].append(f"{repo_of(l['from'])} {t.get('name') or '?'} (no entry point seen running it)")
    from .loose import NOT_A_FILL
    rows = sorted(by.items(), key=lambda kv: (kv[0][0].lower() in NOT_A_FILL, "no entry point" in kv[1][0], kv[0][1]))
    for (how, where), names in rows[:most_writes]:      # the line first: a cut answer keeps it
        names = sorted(set(names))
        out.append(_row(f"writes ({how})", where, f"{len(names)}: " + _list(names, 2) if len(names) > 1 else names[0]))
    if len(rows) > most_writes:
        out.append(f"+{len(rows) - most_writes} more writing places")
    if not got["writers"]:
        out.append("writes: none found in the connected repos")
    rd: dict[str, list[dict]] = defaultdict(list)
    for l in got["readers"]:
        rd[repo_of(l["from"])].append(l)
    for r, ls in sorted(rd.items(), key=lambda kv: -len(kv[1])):
        places = sorted({l["at"] for l in ls})
        ents = {l["from"] for l in ls if l["from"].startswith("entry:")}
        out.append(f"reads in {r}: {len(ents)} entry points at {len(places)} places, e.g. {_list(places, 2)}")
    for o in m.of_type("store"):
        if o["id"] != s["id"] and o["name"].lower() == s["name"].lower() and o.get("apart_because") and o["id"] not in (s.get("same_as") or []):
            out.append(_row(f"not the same store: {repo_of(o['id'])} {o['name']}", f"({o['apart_because']})", o.get("at") or ""))
    return out


def _wset(text: str) -> set[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    out = set()
    for w in re.split(r"[^A-Za-z0-9]+", text.lower()):
        if len(w) > 2 and w not in {"the", "and", "for", "get", "post", "put", "patch", "delete", "with", "from", "every"}:
            out.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def handoffs_about(m: Map, q: str, most: int = 4) -> list[str]:
    """Hand-offs across repositories that a description or name points at (a route, a message class, a field):
    both ends, what is sent and what is read, and where. For `find` and `before` on a map of several repositories."""
    words = _wset(q)
    if not words:
        return []
    scored = []
    for r in m.records:
        if r.get("form") != "handoff":
            continue
        s, rd = r.get("sends") or {}, r.get("reads") or {}
        hay = " ".join([m.things.get(r["from"], {}).get("name", ""), m.things.get(r["to"], {}).get("name", ""), r["op"],
                        s.get("type") or "", rd.get("type") or "", " ".join(s.get("fields") or []), " ".join(rd.get("accepts") or [])])
        k = len(words & _wset(hay))
        if k and (k >= 3 or 2 * k >= len(words)):      # most of the words, not one or two common ones among many
            scored.append((-k, r["at"], r))
    out = []
    for _, _, r in sorted(scored, key=lambda x: (x[0], x[1]))[:most]:
        out.append(_row(f"{_n(m, r['from'])} > {_n(m, r['to'])}" if r["kind"] == "http" else f"{_n(m, r['from'])} > {r['op']} > {_n(m, r['to'])}",
                        handoff_text(r) or "no body", r["at"]))
        ends = [x for x in ((r.get("sends") or {}).get("at"), (r.get("reads") or {}).get("at"), m.things.get(r["to"], {}).get("at")) if x]
        if ends:
            out.append("   change together: " + ", ".join(dict.fromkeys(ends)))
    return out


def audit_rows(m: Map, add) -> None:
    """Claims about links across repositories, hand-off fields and who writes and reads, for the blind audit."""
    for l in m.links:
        if l.get("across_repos"):
            add("across_call", f"{_n(m, l['from'])} calls {_n(m, l['to'])}" + (" (proxy: the request's own path)" if l.get("proxy") else "")
                + (" (path only: no host names the repository)" if l.get("confidence") == "path only" else ""),
                l["at"], l["from"])
    for s in m.of_type("store"):
        if s["kind"] == "queue":
            for l in m.links:
                if l["to"] == s["id"]:
                    add("queue", f"{_n(m, l['from'])} {'sends to' if l['type'] == 'writes' else 'consumes'} queue {s['name']}", l["at"], l["from"])
        got = who_rows(m, s["id"])
        for f in got["facts"]:
            add("store_fact", f"{s['name']} ({repo_of(s['id']) if s['kind'] != 'queue' else 'queue'}): {f}", s.get("at") or "", s["id"])
    for r in m.records:
        if r.get("form") == "handoff":
            text = handoff_text(r)
            if text:
                add("handoff", f"{_n(m, r['from'])} > {_n(m, r['to']) if r['kind'] == 'http' else r['op'] + ' > ' + _n(m, r['to'])}: {text}",
                    r["at"], r["from"])
