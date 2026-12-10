"""What a server runs around and beyond a handler (parsed, no model).

- Guards and auth strategies: a NestJS handler or controller marked `@UseGuards(AuthGuard('jwt'), SomeGuard)` runs the
  strategy registered under that name (`class S extends PassportStrategy(Strategy, 'jwt')` -> `S.validate`) and each
  guard's `canActivate` before the handler, on every request; an `APP_GUARD` provider runs before every handler. The
  reads, writes and outside calls the map already has on the code they reach are added to each such handler, said as
  `on_every_request` with the guard's name.
- Outside HTTP calls through the project's own wrapper of `fetch` (a method that passes its URL parameter on to
  `fetch`, `globalThis.fetch` or `axios`): each call of the wrapper with a URL the code spells out is a call to an outside
  system, with its host and path as written and the line; nothing is said about what the system does.
"""

from __future__ import annotations

import re

from ..discover import outbound
from .model import Map, at
from .reach import Def, match_close

DECOR = re.compile(r"@UseGuards\s*\(")
STRATEGY = re.compile(r"\bclass\s+(\w+)\s+extends\s+PassportStrategy\s*\(\s*\w+\s*(?:,\s*['\"]([\w\-]+)['\"])?")
GLOBAL_GUARD = re.compile(r"provide\s*:\s*APP_GUARD\s*,\s*useClass\s*:\s*(\w+)|useClass\s*:\s*(\w+)\s*,\s*provide\s*:\s*APP_GUARD")
FETCH = re.compile(r"(?<![\w$.])(?:(?:globalThis|window|self)\s*\.\s*)?(fetch|axios|got)(?:\s*\.\s*(get|post|put|patch|delete))?\s*\(")


def _named(ix, cls: str, names: tuple[str, ...]) -> list[Def]:
    return [ix.defs[i] for n in names for i in ix.by_name.get(n, ()) if ix.defs[i].owner == cls]


def _start(ix, e: dict) -> Def | None:
    file, _, line = (e.get("handler") or e.get("at") or "").rpartition(":")
    line = line.split("-")[0]
    if not line.isdigit() or file not in ix.files:
        return None
    return ix.def_near(file, int(line))


def entry_walks(m: Map, ix) -> dict[str, dict]:
    out = {}
    for e in m.of_type("entry"):
        if e["kind"] in ("page", "layout"):
            continue
        d = _start(ix, e)
        if d is not None:
            out[e["id"]] = ix.walk([d])
    return out


def _guards_of(ix, e: dict, strategies: dict[str, str], everyone: list[str]) -> list[tuple[str, list[Def]]]:
    """(the guard as written, the methods it runs) for an endpoint: method and controller decorators, global guards."""
    file, _, line = (e.get("at") or "").rpartition(":")
    fo = ix.files.get(file)
    if fo is None or not line.split("-")[0].isdigit():
        return []
    pos = fo.pos_of(int(line.split("-")[0]))
    cls_m = None
    for cm in re.finditer(r"\bclass\s+(\w+)[^{]*\{", fo.bare):
        if cm.start() < pos:
            cls_m = cm
    lo = max(fo.bare.rfind("}", 0, pos), fo.bare.rfind(";", 0, pos), fo.bare.rfind("{", 0, pos))
    end = fo.bare.find("(", pos)
    texts = [fo.code[max(lo, 0):end if end > 0 else pos]]       # the decorators above the method
    if cls_m is not None:   # the controller's own decorators
        prev = max(fo.bare.rfind("}", 0, cls_m.start()), fo.bare.rfind(";", 0, cls_m.start()))
        texts.append(fo.code[max(prev, 0):cls_m.start()])
    out = []
    for text in texts:
        for um in DECOR.finditer(text):
            close = match_close(text, um.end() - 1)
            for g in outbound._args(text[um.end() - 1:close + 1] if close > 0 else "", 1):
                g = g.strip()
                am = re.fullmatch(r"AuthGuard\s*\(\s*['\"]([\w\-]+)['\"]\s*\)", g)
                if am and am.group(1) in strategies:
                    out.append((g, _named(ix, strategies[am.group(1)], ("validate",))))
                elif re.fullmatch(r"[A-Z]\w*", g):
                    out.append((g, _named(ix, g, ("canActivate",))))
    out += [(g, _named(ix, g, ("canActivate",))) for g in everyone]
    return [(g, ds) for g, ds in out if ds]


def guards(m: Map, ix, walks: dict[str, dict]) -> dict:
    """Add to every guarded endpoint the reads, writes and outside calls of its guards and auth strategy."""
    from . import base
    strategies, everyone = {}, []
    for fo in ix.files.values():
        if fo.lang != "js":
            continue
        for sm in STRATEGY.finditer(fo.code):
            if sm.group(2):
                strategies[sm.group(2)] = sm.group(1)
        for gm in GLOBAL_GUARD.finditer(fo.code):
            g = gm.group(1) or gm.group(2)
            if g not in everyone:
                everyone.append(g)
    counts = {"guarded_endpoints": 0, "guard_links": 0}
    if not strategies and not everyone and not any(DECOR.search(fo.bare) for fo in ix.files.values()):
        return counts
    sites: dict[int, list[tuple[dict, list[str]]]] = {}

    def site_links(d: Def) -> list[tuple[dict, list[str]]]:
        """The map's read, write and outside-call lines the guard method reaches, with the way there."""
        if d.id not in sites:
            par = ix.walk([d])
            got, seen = [], set()
            for l in m.links:
                if l["type"] not in ("reads", "writes", "calls") or not l["from"].startswith(("entry:", "unit:")):
                    continue
                if l["type"] == "calls" and m.things.get(l["to"], {}).get("type") != "external":
                    continue
                file, _, line = l["at"].rpartition(":")
                line = line.split("-")[0]
                key = (l["type"], l["to"], l["at"])
                if key in seen or not line.isdigit():
                    continue
                did = ix.reached_by(par, file, int(line))
                if did is None:
                    continue
                seen.add(key)
                got.append((l, [f"{x.owner}.{x.name}" if x.owner else x.name for x in ix.path(par, did) if x.name]))
            sites[d.id] = got
        return sites[d.id]

    for e in m.of_type("entry"):
        if e["kind"] != "endpoint":
            continue
        gs = _guards_of(ix, e, strategies, everyone)
        if not gs:
            continue
        counts["guarded_endpoints"] += 1
        for g, ds in gs:
            for d in ds:
                for l, via in site_links(d):
                    new = {k: v for k, v in l.items() if k in ("type", "to", "at", "how", "columns", "op", "call", "found")}
                    new.update({"from": e["id"], "via": via, "on_every_request": g})
                    before = len(m.links)
                    m.link(new)
                    if len(m.links) == before:
                        continue
                    counts["guard_links"] += 1
                    if l["type"] == "reads" and l["to"] not in e["reads"]:
                        e["reads"].append(l["to"])
                    elif l["type"] in ("writes", "calls"):
                        eff = {l["type"]: l["to"]}
                        if eff not in e["effects"]:
                            e["effects"].append(eff)
                        if l["type"] == "writes":
                            fb = {"by": e["id"], "how_often": base.how_often(e), "how": l.get("how") or "write", "at": l["at"]}
                            if fb not in m.things[l["to"]].setdefault("filled_by", []):
                                m.things[l["to"]]["filled_by"].append(fb)
    return counts


def outside(m: Map, rp, walks: dict[str, dict]) -> dict:
    """Outside HTTP calls made through a wrapper of fetch: the wrapper's callers that spell out the URL."""
    ix = rp.ix
    wrappers: dict[int, int] = {}        # def id -> index of the URL parameter
    for fo in ix.files.values():
        if fo.lang != "js" or not FETCH.search(fo.bare):
            continue
        for fm in FETCH.finditer(fo.bare):
            d = ix.def_at(fo.path, fo.line_of(fm.start()), named=True)
            if d is None or not d.params:
                continue
            args = outbound._args(fo.code, fm.end())
            if not args:
                continue
            expr = args[0]
            names = set(re.findall(r"[A-Za-z_$][\w$]*", expr))
            for v in list(names):       # one local step: `const x = this.route(input)`
                am = re.search(rf"\b(?:const|let|var)\s+{re.escape(v)}\s*=\s*([^;]+);", fo.code[d.start:fm.start()])
                if am:
                    names |= set(re.findall(r"[A-Za-z_$][\w$]*", am.group(1)))
            hit = [i for i, p in enumerate(d.params) if p in names]
            if hit:
                wrappers[d.id] = hit[0]
    counts = {"outside_calls": 0}
    if not wrappers:
        return counts
    by_name: dict[str, list[int]] = {}
    for did in wrappers:
        by_name.setdefault(ix.defs[did].name, []).append(did)
    for d in ix.defs:
        fo = ix.files[d.file]
        for recv, name, pos in ix.calls(d):
            if name not in by_name or ix.def_at(d.file, fo.line_of(pos)) is not d:
                continue
            ts = {t.id for t in ix.targets(d, recv, name)} & set(by_name[name])
            if not ts:
                continue
            w = ix.defs[next(iter(ts))]
            if w.id == d.id:
                continue
            args = outbound._args(fo.code, fo.code.find("(", pos) + 1)
            idx = wrappers[w.id]
            if len(args) <= idx:
                continue
            meth = re.search(r"""\bmethod\s*:\s*['"](\w+)['"]""", args[idx + 1]) if len(args) > idx + 1 else None
            call = rp._url_call(fo, d, args[idx], meth.group(1).upper() if meth else "GET", pos)
            if not call or call.get("param") or not (call.get("host_hint") or call.get("path")):
                continue
            host, path = call.get("host_hint") or "", call.get("path") or ""
            if not host:
                continue        # a path without a host: the project's own server, not an outside system
            where = at(d.file, fo.line_of(pos))
            name = host if "." in host else f"{{{host}}}{path}"     # a host the code holds in a variable: named by it
            xid = m.id("external", name)
            m.add({"id": xid, "type": "external", "name": name, "seen_as": ["http"], "connected": False, "at": where,
                   "found": "parsed"})
            link_call = {"method": call["method"], "host_hint": host, "path": path, "via": w.name}
            if call.get("no_constant_path"):
                link_call["no_constant_path"] = True
            froms = [(eid, [f"{x.owner}.{x.name}" if x.owner else x.name for x in ix.path(par, did) if x.name])
                     for eid, par in walks.items() for did in [ix.reached_by(par, d.file, fo.line_of(pos))] if did is not None]
            if not froms:
                from .more import _unit_of
                froms = [(_unit_of(m, ix, d.file, fo.line_of(pos)), [])]
            for eid, via in froms:
                link = {"type": "calls", "from": eid, "to": xid, "op": f"{call['method']} {host}{path}", "at": where,
                        "found": "parsed", "call": link_call}
                if via[1:]:
                    link["via"] = via[1:]
                m.link(link)
                th = m.things[eid]
                if th["type"] == "entry" and {"calls": xid} not in th["effects"]:
                    th["effects"].append({"calls": xid})
            counts["outside_calls"] += 1
    return counts


def apply(m: Map, rp) -> dict:
    walks = entry_walks(m, rp.ix)
    got = outside(m, rp, walks)
    got.update(guards(m, rp.ix, walks))
    return got
