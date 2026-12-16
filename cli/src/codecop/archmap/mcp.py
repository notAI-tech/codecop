"""The agent side of the map: three answers, each at most about `answer_tokens` tokens, every line cited (no model, $0).

    find X     what computes, shows, writes or reads X
    who Y      who writes and reads store Y, and the values worked out from it
    before X   about to change X (a value, a function, a store, a column or field): what depends on it, and the other
               places that hold the same logic (the same filter, sum or formula), so they change together

`codecop arch find|who|before` and the same three as tools of a local MCP server (`codecop arch mcp`, stdio).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import IO

from .export import _short, by_value, clause_text, record_text
from .model import Map, settings_of

TOOLS = [
    {"name": "arch_find", "description": "What computes, shows, writes or reads X in this repository: each value with its "
     "formula in SQL words and its path:line, the entry points that show it, matching stores.",
     "inputSchema": {"type": "object", "properties": {"q": {"type": "string", "description": "words, a name or a field"},
                                                      "full": {"type": "boolean"}}, "required": ["q"]}},
    {"name": "arch_who", "description": "Who writes and who reads a store (table, view, collection, queue), in every "
     "connected repository, with entry point and path:line; or, given a route, who calls it and what the hand-off sends.",
     "inputSchema": {"type": "object", "properties": {"store": {"type": "string"}, "full": {"type": "boolean"}}, "required": ["store"]}},
    {"name": "arch_before", "description": "Before changing X (a value, function, store, column or field): what depends on "
     "it and every other place that holds the same logic or writes the same field, which must change together.",
     "inputSchema": {"type": "object", "properties": {"change": {"type": "string"}, "full": {"type": "boolean"}}, "required": ["change"]}},
    {"name": "arch_coverage", "description": "How much of each repository the map read: source files, entry points, calls "
     "out and SQL strings as read N of M (M counted apart from the readers), and what was not read, with path:line and why.",
     "inputSchema": {"type": "object", "properties": {"repo": {"type": "string", "description": "one repository; empty: all"}}}},
    {"name": "arch_definitions", "description": "The values a person has defined (how a value must be worked out), one "
     "line each, and whether the defined code changed since it was accepted.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "arch_conform", "description": "Every place that works out a defined value, in every connected repository: "
     "conforms, departs from the definition (only the difference, with path:line), or cannot tell.",
     "inputSchema": {"type": "object", "properties": {"value": {"type": "string", "description": "a definition's name or value id; empty: all"}}}},
    {"name": "arch_define", "description": "Propose a value's current record as its definition, on behalf of the user. It is "
     "stored as claimed until the user accepts it (`codecop learn accept ID`); only ask the user first.",
     "inputSchema": {"type": "object", "properties": {"value": {"type": "string", "description": "the value id"},
                                                      "name": {"type": "string", "description": "the name people use for it"}},
                     "required": ["value"]}},
]


STOP = {"the", "of", "a", "an", "to", "in", "for", "and", "or", "on", "by", "is", "are", "be", "it", "its", "with", "from",
        "add", "change", "make", "new", "now", "all", "every", "each", "where", "what", "how", "which", "that", "this",
        "get", "set", "field", "value", "number", "code", "page", "show", "shown", "computed", "compute", "place", "places"}


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def _words(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return [_stem(w) for w in re.split(r"[^A-Za-z0-9]+", text.lower()) if len(w) > 1 and w not in STOP]


def _cite(at: str) -> str:
    return at or "?"


class Answers:
    def __init__(self, m: Map, tokens: int = 150):
        # several repositories: twice the setting (one store's writers and readers span them)
        self.m, self.cap = m, int(tokens * 3.5 * (2 if len(m.product.get("repos") or []) > 1 else 1))
        self.recs = by_value(m)
        self.shown: dict[str, list[str]] = {}
        for e in m.of_type("entry"):
            for v in e.get("logic") or []:
                self.shown.setdefault(v, []).append(e["name"])
        self.uses_helper: dict[str, list[str]] = {}
        for r in m.records:
            for c in r.get("clauses") or []:
                if c["c"] == "helper":
                    self.uses_helper.setdefault(c.get("unit", ""), []).append(r["of"])

    def head(self) -> str:
        repos = self.m.product.get("repos") or []
        if len(repos) > 1:
            return f"map of {len(repos)} repos ({repos[0]['repo']}@{(repos[0].get('commit') or '')[:7]} +{len(repos) - 1})"
        return f"map of {self.m.repo}@{self.m.commit[:7]}"

    def fit(self, lines: list[str], full: bool) -> str:
        """At most about `answer_tokens` (3.5 characters a token): a line that does not fit is cut, the rest counted."""
        out, n = [], 0
        cap = self.cap * (12 if full else 1)      # full: longer, still capped (an agent cannot use 70k characters)
        for i, l in enumerate(lines):
            left = cap - n
            if len(l) > left:
                if left > 40:
                    cut = l[: left - 12].rsplit(",", 1)[0]
                    out.append(cut + f", +{l[len(cut):].count(',')} more")
                    i += 1
                if i < len(lines):
                    out.append(f"+{len(lines) - i} more lines" + ("" if full else " (full: true)"))
                break
            out.append(l)
            n += len(l) + 1
        return "\n".join(out)

    def vname(self, vid: str) -> str:
        return _short(self.m, vid)

    def vline(self, vid: str, width: int = 110) -> str:
        r = self.recs.get(vid)
        t = self.m.things.get(vid, {})
        if r:      # one line: a query read through a function is named, its clauses are one level down (`arch value`)
            r = {**r, "clauses": [{**c, "clauses": None} if c.get("as") else c for c in r.get("clauses") or []]}
        text = record_text(self.m, r, 40) if r else ""
        text = text if len(text) <= width else text[: width - 1] + "…"
        return f"{self.vname(vid)} = {text}  {_cite(t.get('at', ''))}"

    def keys(self, vid: str) -> dict[str, str]:
        """The value's logic as comparable keys: each filter, sum and formula with its names cut to the last part."""
        out = {}
        for c in (self.recs.get(vid) or {}).get("clauses") or []:
            if c["c"] not in ("where", "measure", "per", "when"):
                continue
            text = clause_text(self.m, c)
            norm = re.sub(r"\b[A-Za-z_$][\w$]*\.(?=[A-Za-z_$])", "", text)
            norm = re.sub(r"\s+", " ", norm).strip()
            if norm and len(norm) > 3:
                out[f"{c['c']}:{norm}"] = c.get("at", "")
        return out

    # -- find ----------------------------------------------------------------------------------------------------------
    def overview(self) -> str:
        grouped = self.m.product.get("areas") or {}
        lines = [self.head() + " · grouped by " + grouped.get("by", "folders")]
        for area in grouped.get("areas", []):
            if not area.get("tooling"):
                lines.append(f"{area['repo']} · {area['name']} · {len(area['entries'])} entry points")
        if len(lines) == 1:
            lines.append("No application areas found.")
        return self.fit(lines, True)

    def find(self, q: str, full: bool = False) -> str:
        words = set(_words(q))
        if not words:
            return "Give words, a name or a field."
        scored = []
        for t in self.m.of_type("value"):
            name_w = set(_words(t["name"]))
            r = self.recs.get(t["id"]) or {}
            body = set(_words(" ".join(clause_text(self.m, c) for c in r.get("clauses") or [] if c["c"] != "from")))
            s = 3 * len(words & name_w) + len(words & body)
            if s and (words & name_w or len(words & body) >= min(2, len(words))):      # one common word of many is not a match
                scored.append((s, t["id"]))
        scored.sort(key=lambda x: (-x[0], x[1]))
        lines = [self.head()]
        multi = len(self.m.product.get("repos") or []) > 1
        named = self.named_stores(q)
        if named and multi:          # a store the words name exactly: who writes it (and when), who reads it, first
            from .join import store_lines
            for s in named[:2]:
                lines += store_lines(self.m, s, 4)
        for fn in self.named_functions(q)[:2]:      # a function the words name: the entry points that run it, what it does
            lines += self.function_lines(fn, full)[1:6]
        paths ={re.sub(r"^/(?:api/)?(?:v\d+/)?", "/", "/" + p.strip("/")) for p in re.findall(r"(?:^|\s)/?((?:[\w:{}$-]+/)+[\w:{}$-]+)", q)}
        exact = {t.lower().strip(".,:;`'\"()") for t in q.split()}
        ents = sorted(((len(words & set(_words(e["name"]))) + (10 if e["name"].split(" ")[-1] in paths else 0)
                        + (10 if {e["name"].lower(), e["name"].split(" ")[-1].split(":")[-1].lower(),
                                  *[str(n).lower() for n in e.get("names") or []]} & exact else 0), e)
                       for e in self.m.of_type("entry")), key=lambda x: (-x[0], x[1]["name"]))
        ents = [(n, e) for n, e in ents if n >= max(1, min(2, len(words)))]
        best_v = max((len(words & set(_words(self.m.things[v]["name"]))) for _, v in scored), default=0)
        if ents and (ents[0][0] > best_v or ents[0][0] == best_v and len(words) > 1):       # the words name an entry point or a page: it first, with what it does
            for _, e in ents[: 6 if full else 3]:
                lines += self.entry_lines(e, full)
            ents = ents[(6 if full else 3):]
        for _, vid in scored[: 12 if full else 6]:
            lines.append(self.vline(vid))
            who = self.shown.get(vid)
            if who:
                lines.append("   shown by " + ", ".join(sorted(set(who))[:3]))
            if self.m.things[vid].get("shown_in"):
                lines.append("   shown in " + ", ".join(self.m.things[vid]["shown_in"][:4]))
        shown = {s["id"] for s in named}
        st = []
        for t in self.m.of_type("store"):       # stores most of whose name the words hold, best first
            nw = set(_words(t["name"]))
            k = len(words & nw)
            if t["id"] not in shown and k and (k == len(nw) or k >= 2):
                st.append((-k / len(nw), -k, t["name"], t))
        for *_, t in sorted(st, key=lambda x: x[:3])[: 8 if full else 4]:
            lines.append(f"store {t['name']} ({t['kind']}{', ' + t['id'].split(':', 1)[-1].split('/', 1)[0] if multi else ''})  {t.get('at') or '?'}")
        for _, e in ents[: 10 if full else 5]:
            lines.append(f"{e['kind']} {e['name']}  {e['at']}")
        if multi:       # hand-offs across repositories the words point at (most of the words, not one common one)
            from .join import handoffs_about
            lines += handoffs_about(self.m, q, 2)
        if len(lines) == 1:
            lines.append(self.nothing(q))
        return self.fit(lines, full)

    def store_change(self, x: str, named: list[dict]) -> list[str]:
        """About to change a store or a column of it: who writes it, then every line that names the column (statements
        that read or write it, values and filters that use it, stores that hold it), then who reads the store."""
        from .join import store_lines
        lines, later = [self.head()], []
        for s in named[:2]:
            for l in store_lines(self.m, s, 6):
                (later if l.startswith(("reads in", "not the same")) else lines).append(l)
        names = {s["name"].lower() for s in named}
        ids = {i for s in named for i in [s["id"]] + list(s.get("same_as") or [])}
        cols = {c.lower() for i in ids for c in (self.m.things.get(i) or {}).get("columns") or []}
        for tok in dict.fromkeys(t.strip(".,:;`'\"()") for t in x.split()):
            if tok.lower() in names or not (tok.lower() in cols or "_" in tok):
                continue
            at_col = sorted({l["at"] for l in self.m.links if l["to"] in ids and tok.lower() in {c.lower() for c in l.get("columns") or []}})
            if at_col:
                lines.append(f"{len(at_col)} statements name {tok}: " + ", ".join(at_col[:8]) + (f" +{len(at_col) - 8}" if len(at_col) > 8 else ""))
            ment = self.mentions(tok)
            if ment:
                lines.append(f"{len({v for v, _ in ment})} values or filters use {tok}; change together:")
                lines += self.places(ment)
            holders = [s for s in self.m.of_type("store") if tok.lower() in {c.lower() for c in s.get("columns") or []}]
            if holders:
                lines.append(f"{tok} is a column of " + ", ".join(
                    f"{s['name']} ({s['id'].split(':', 1)[-1].split('/', 1)[0]}) {s.get('at') or '?'}" for s in holders[:4]))
        return lines + later

    def nothing(self, q: str) -> str:
        """What was searched when nothing matched, and what the map cannot rule out: never a bare "none"."""
        m = self.m
        open_calls = sum(1 for l in m.links if l["type"] == "calls" and (l.get("not_connected") or (l.get("call") or {}).get("no_constant_path")))
        unrun = sum(1 for l in m.links if l["type"] == "writes" and l["from"].startswith("unit:"))
        return (f"Nothing in the map matches {q!r}: searched the names of {len(m.of_type('entry'))} entry points, "
                f"{len(m.of_type('store'))} stores, {len(m.of_type('value'))} values and the functions on traced paths. "
                f"Not ruled out: {open_calls} calls whose other end is not known and {unrun} writes in code no entry point "
                f"is seen running. Search the code for the name.")

    def named_stores(self, q: str) -> list[dict]:
        """Stores a word of the question names exactly (`order_items`), one per name (the joined one first)."""
        toks = {t.lower().strip(".,:;`'\"()") for t in re.split(r"\s+", q)}
        out, names = [], set()
        for s in sorted(self.m.of_type("store"), key=lambda s: (-len(s.get("same_as") or []), s["id"])):
            n = s["name"].lower()
            if n in toks and n not in names and len(n) > 3:
                out.append(s)
                names.add(n)
        return out

    def named_functions(self, q: str) -> list[str]:
        """Function names in the question that the map's traced paths run through (`refresh_totals`, `Billing.close_month`)."""
        toks = [t.strip(".,:;`'\"()") for t in re.split(r"\s+", q)]
        toks = [t for t in toks if re.fullmatch(r"[A-Za-z_][\w.]*", t) and (re.search(r"[a-z][A-Z]|_", t) or "." in t) and len(t) > 3]
        if not toks:
            return []
        if not hasattr(self, "_fn_names"):
            names: set[str] = set()
            for l in self.m.links:
                for n in list(l.get("via") or []) + [str(x).split("#")[-1] for x in l.get("through") or []]:
                    names.add(str(n).split(".")[-1])
            for t in self.m.of_type("unit"):
                names.add(t["name"].split(".")[-1])
            self._fn_names = names
        return [t for t in dict.fromkeys(toks) if t.split(".")[-1] in self._fn_names and not self.named_stores(t)]

    def function_lines(self, x: str, full: bool = False) -> list[str]:
        got = self.function(x, full, as_lines=True)
        return got or []

    def entry_lines(self, e: dict, full: bool = False) -> list[str]:
        """An entry point in a few lines: where, the routes a page calls, what a handler reads, writes and sends."""
        out = [f"{e['kind']} {e['name']}  {e['at']}"]
        calls = sorted({self.m.things[l["to"]]["name"] for l in self.m.links
                        if l["type"] == "calls" and l["from"] == e["id"] and l["to"] in self.m.things})
        if calls:
            n = 20 if full else 8
            out.append("   calls " + ", ".join(calls[:n]) + (f" +{len(calls) - n}" if len(calls) > n else ""))
        by = sorted({self.m.things[l["from"]]["name"] for l in self.m.links
                     if l["type"] == "calls" and l["to"] == e["id"] and l["from"] in self.m.things})
        if by:
            out.append("   called by " + ", ".join(by[:4]) + (f" +{len(by) - 4}" if len(by) > 4 else ""))
        w = sorted({self.m.things[x["writes"]]["name"] for x in e.get("effects") or [] if x.get("writes") in self.m.things})
        r = sorted({self.m.things[x]["name"] for x in e.get("reads") or [] if x in self.m.things})
        if w:
            out.append("   writes " + ", ".join(w))
        if r and e["kind"] != "page":
            out.append("   reads " + ", ".join(r[:10]) + (" …" if len(r) > 10 else ""))
        return out

    # -- who -----------------------------------------------------------------------------------------------------------
    def store(self, name: str) -> dict | None:
        q = name.lower().strip()
        st = self.m.of_type("store")
        return next((s for s in st if s["name"].lower() == q), None) or next((s for s in st if q in s["name"].lower()), None)

    def who(self, name: str, full: bool = False) -> str:
        if len(self.m.product.get("repos") or []) > 1 or not self.store(name):
            from .join import who_lines         # across repositories; or an entry point: who calls it
            got = who_lines(self.m, name, self.head())
            if got:
                return self.fit(got, full)
        s = self.store(name)
        if s is None:
            ws = set(_words(name))
            near = sorted((t["name"] for t in self.m.of_type("store") if ws & set(_words(t["name"]))),
                          key=lambda n: (-len(ws & set(_words(n))), n))[:5]
            return (f"No store named {name!r} among the map's {len(self.m.of_type('store'))} stores (tables, collections, queues)"
                    + (f"; names that share words: {', '.join(near)}" if near else "") + ". For a route, give `METHOD /path`.")
        lines = [self.head(), f"{s['name']} ({s['kind']})  {s.get('at') or 'definition not found'}"]
        writes: dict[str, list[str]] = {}       # one line per place that writes, with the entry points reaching it
        reads: list[str] = []
        for l in self.m.links:
            if l["to"] != s["id"]:
                continue
            if l["type"] == "writes":
                fn = (l.get("via") or [""])[-1] or _short(self.m, (l.get("through") or [l["from"]])[-1])
                key = f"{l['at']} {fn} ({l.get('how') or 'write'})"
                writes.setdefault(key, []).append(_short(self.m, l["from"]))
            elif l["type"] == "reads":
                reads.append(_short(self.m, l["from"]))
        for site, by in sorted(writes.items()):
            by = sorted(set(by))
            lines.append(f"writes  {site}  by {', '.join(by[:3])}" + (f" +{len(by) - 3}" if len(by) > 3 else ""))
        written = [r for r in self.m.records if r.get("writes") and r["writes"] in (s.get("columns") or [])]
        for r in written:
            lines.append(f"sets {r['writes']}  {self.vname(r['of'])}  {self.m.things[r['of']]['at']}")
        if reads:
            rs = sorted(set(reads))
            lines.append(f"read by {len(rs)}: " + ", ".join(rs[: 12 if full else 5]) + (" …" if len(rs) > 5 and not full else ""))
        vals = sorted({l["from"] for l in self.m.links if l["type"] == "computed_from" and l["to"] == s["id"]})
        if vals:
            lines.append(f"values from it ({len(vals)}): " + ", ".join(self.vname(v) for v in vals[: 12 if full else 6]))
        return self.fit(lines, full)

    # -- before --------------------------------------------------------------------------------------------------------
    def targets(self, x: str) -> list[str]:
        """Values X names: by value name, by function, or every value whose logic or written field holds the name."""
        q = x.strip()
        leaf = q.split(".")[-1].lower()
        exact = [t["id"] for t in self.m.of_type("value") if t["name"].lower() == q.lower() or t["name"].lower().endswith("." + leaf)
                 or t["id"].lower().endswith("#" + q.lower()) or t["id"].split("#")[-1].lower().split(".")[-2:-1] == [leaf]
                 or t["id"].split("#")[-1].lower().split("@")[0].split(".")[-1] == leaf]
        return list(dict.fromkeys(exact))

    def mentions(self, field: str) -> list[tuple[str, str]]:
        """(value, at) of every clause, sentence or written field that names `field`."""
        rx = re.compile(rf"(?<![\w$]){re.escape(field)}(?![\w$])", re.I)
        out = []
        for r in self.m.records:
            if r.get("writes", "").lower() == field.lower():
                out.append((r["of"], self.m.things.get(r["of"], {}).get("at", "")))
                continue
            if rx.search(r.get("formula") or "") or any(rx.search(i.get("from") or "") for i in r.get("inputs") or [] if isinstance(i, dict)):
                out.append((r["of"], r.get("at") or self.m.things.get(r["of"], {}).get("at", "")))
                continue
            for c in r.get("clauses") or []:
                text = " ".join(str(c.get(k) or "") for k in ("expr", "says", "on"))
                if rx.search(text):
                    out.append((r["of"], c.get("at", "")))
                    break
        # filters and conditions on the column that decide no value (a list, a statement's WHERE, a guard): filters.py
        units = {self.m.things.get(v, {}).get("unit") for v, _ in out}
        for l in self.m.links:
            if l["type"] == "filters" and l["from"] not in units and any(c.lower() == field.lower() for c in l.get("columns") or []):
                out.append((l["from"], l["at"]))
                units.add(l["from"])
        return out

    def places(self, items: list[tuple[str, str]], indent: str = "  ") -> list[str]:
        """`path: name:line, name:line` per file, each value once, in file order."""
        by: dict[str, dict[str, list[str]]] = {}
        for vid, where in items:
            where = where or self.m.things.get(vid, {}).get("at", "")
            f, _, line = where.rpartition(":")
            line = line.split("-")[0]
            name = self.vname(vid)
            names = by.setdefault(f, {}).setdefault(line, [])
            if name not in names:
                names.append(name)
        out = []
        for f, lines in by.items():
            parts = []
            for line, names in lines.items():
                # several values worked out on one line: the function's name once
                fn = names[0].split(".")[0] if len(names) > 1 and len({n.split(".")[0] for n in names}) == 1 else ", ".join(names)
                parts.append(f"{fn}:{line}")
            out.append(f"{indent}{f}: " + ", ".join(parts))
        return out

    def shown_line(self, vids: list[str]) -> str:
        es: dict[str, int] = {}
        for v in vids:
            for e in set(self.shown.get(v, [])):
                es[e] = es.get(e, 0) + 1
        return ("shown by " + ", ".join(f"{e} ({n})" if n > 1 else e for e, n in sorted(es.items(), key=lambda x: -x[1])[:4])) if es else ""

    def names_for(self, words: set[str]) -> list[str]:
        """Code names in the map (fields in clauses, written columns, value names) that words of a description name:
        best first (`refunds left out of totals` -> isRefund)."""
        seen: dict[str, int] = {}
        uses: dict[str, set] = {}
        for r in self.m.records:
            texts = [str(c.get(k) or "") for c in r.get("clauses") or [] for k in ("expr", "says")] + [r.get("writes") or ""] + \
                [r.get("formula") or ""]
            for t in texts:
                for n in re.findall(r"[A-Za-z_$][\w$]*", t):
                    if len(n) > 3:
                        s = len(words & set(_words(n)))
                        if s:
                            seen[n] = max(seen.get(n, 0), s * 10 - len(_words(n)))
                            uses.setdefault(n, set()).add(r["of"])
        named = getattr(self, "_asked", "")
        score = {n: v + (100 if re.search(rf"(?<![\w$]){re.escape(n)}(?![\w$])", named) else 0) + min(len(uses[n]), 9)
                 for n, v in seen.items()}
        return [n for n, _ in sorted(score.items(), key=lambda kv: -kv[1])]

    def function(self, x: str, full: bool = False, as_lines: bool = False):
        """A function the map's paths run through (a service method, a helper): the entry points that reach it, what
        it reads, writes, sends or calls on their behalf, and the pages that call those entry points."""
        leaf = re.split(r"[.#]", x.strip().rstrip("()"))[-1]
        if not re.fullmatch(r"[A-Za-z_$][\w$]*", leaf or ""):
            return [] if as_lines else ""

        def names(l: dict) -> list[str]:
            return [str(n) for n in l.get("via") or []] + [str(t).split("#")[-1] for t in l.get("through") or []] + \
                ([self.m.things[l["from"]]["name"]] if self.m.things.get(l["from"], {}).get("type") == "unit" else [])
        hit = [l for l in self.m.links if any(n == x.strip() or n.split(".")[-1] == leaf for n in names(l))]
        entries = {e["id"]: e for e in self.m.of_type("entry") if e["name"].split(".")[-1] == leaf}
        if not hit and not entries:
            return [] if as_lines else ""
        ran = {l["from"] for l in hit if l["from"].startswith("entry:")} | set(entries)
        lines = [self.head(), f"{x.strip()} runs for {len(ran)} entry points" if ran else
                 f"{x.strip()}: no entry point is seen running it (a script, a loop or a caller the call graph does not follow)"]
        sites: dict[str, set[str]] = {}
        for l in hit:
            t = self.m.things.get(l["to"], {})
            if l["type"] in ("reads", "writes") or t.get("type") == "external":
                verb = {"reads": "reads", "writes": "writes"}.get(l["type"], "calls")
                sites.setdefault(f"{verb} {t.get('name', l['to'])}  {l['at']}", set()).add(l["from"])
        rows = sorted(sites, key=lambda k: (not k.startswith("writes"), k))
        lines += [f"  {k}" for k in rows[: 20 if full else 6]] + ([f"  +{len(rows) - 6} more"] if len(rows) > 6 and not full else [])
        reach = sorted({_short(self.m, f) for f in ran}) or sorted({_short(self.m, l["from"]) for l in hit})
        lines.append(f"reached from: {', '.join(reach[: 20 if full else 8])}" + (f" +{len(reach) - 8}" if len(reach) > 8 and not full else ""))
        ids = {l["from"] for l in hit} | set(entries)
        pages = sorted({_short(self.m, l["from"]) for l in self.m.links if l["type"] == "calls" and l["to"] in ids})
        if pages:
            lines.append(f"called by pages: {', '.join(pages[: 12 if full else 6])}" + (" …" if len(pages) > 6 and not full else ""))
        return lines if as_lines else self.fit(lines, full)

    def before(self, x: str, full: bool = False) -> str:
        """`_before`, led by the definition of the value, function or column being changed and this place's state."""
        got = self._before(x, full)
        store = getattr(self, "store", None)
        if store is None or not x.strip():
            return got
        from . import define
        vids = self.targets(x) if " " not in x.strip() else []
        leaf = re.split(r"[.#]", x.strip().rstrip("()"))[-1]
        vids += [t["id"] for t in self.m.of_type("value") if leaf and str(t.get("unit") or "").split("#")[-1].split(".")[-1] == leaf]
        try:
            lead = define.lead_lines(self.m, store, list(dict.fromkeys(vids)), x)
        except Exception:       # noqa: BLE001 -- an unreadable store: the answer without it
            lead = []
        if not lead:
            return got
        first, _, rest = got.partition("\n")
        return "\n".join([first] + lead + ([rest] if rest else []))

    def _before(self, x: str, full: bool = False) -> str:
        multi = len(self.m.product.get("repos") or []) > 1
        if multi and not self.targets(x):
            named = self.named_stores(x)
            if named:       # a store (and maybe a column of it) the words name: who writes and reads it, what uses the column
                return self.fit(self.store_change(x, named), full)
            from .join import handoffs_about     # a route, message or field handed between repositories: both ends
            got = handoffs_about(self.m, x)
            if got:
                return self.fit([self.head()] + got, full)
        if " " not in x.strip() and not self.targets(x):
            got = self.function(x, full)
            if got:
                return got
        if " " in x.strip() or not self.targets(x) and not self.mentions(x.split(".")[-1]) and not self.store(x):
            # a description, not a name: answer for the code names it points at
            self._asked = x
            names = self.names_for(set(_words(x)))
            if names and " " not in x.strip() and not set(_words(names[0])) >= set(_words(x)):
                names = []          # one code name the map does not hold: no guess at another name
            code_like = bool(re.search(r"[a-z][A-Z]|_", names[0])) if names else False
            if names and " " in x.strip() and not (code_like and re.search(rf"(?<![\w$]){re.escape(names[0])}(?![\w$])", x)) \
                    and (len(set(_words(names[0])) & set(_words(x))) < 2 or not code_like):
                # a description whose best code name shares one plain word with it (`date`, `user`): too loose to
                # answer as that name; answer what the words name instead (entry points, pages, values)
                return self.find(x, full)
            if names and names[0] != x:
                out = [f"(read {x!r} as {names[0]}" + (f"; also try {', '.join(names[1:3])})" if len(names) > 1 else ")")]
                return "\n".join(out + [self.before(names[0], full)])
        lines = [self.head()]
        vals = self.targets(x)
        field = x.split(".")[-1]
        setters = [r["of"] for r in self.m.records if (r.get("writes") or "").lower() == field.lower()]
        sets = [l for l in self.m.links if l["type"] == "sets" and l.get("column", "").lower() == field.lower()]
        if (setters or sets) and (not vals or set(vals) <= set(setters)):
            # a stored field: every place that sets it, then what reads it
            lines.append(f"{field} is set in {len({l['at'] for l in sets}) or len(setters)} places; change together:")
            by: dict[str, list[str]] = {}
            for l in sets:
                f, _, line = l["at"].rpartition(":")
                by.setdefault(f, []).append(f"{_short(self.m, l['from']).split('.')[-1]}:{line}")
            lines += [f"  {f}: " + ", ".join(v) for f, v in by.items()] if by else self.places([(v, "") for v in setters])
            readers = [(v, a) for v, a in self.mentions(field) if v not in setters]
            if readers:
                lines.append(f"read by {len({v for v, _ in readers})}:")
                lines += self.places(readers)
            for s in self.m.of_type("store"):
                if field in (s.get("columns") or []):
                    lines.append(f"column of {s['name']}  {s.get('at') or '?'}")
            return self.fit(lines, full)
        if not vals:
            ment = self.mentions(field)
            s = self.store(x) if "." not in x else self.store(x.split(".")[0])
            if s is not None and "." not in x and not ment:
                return self.who(x, full)
            if not ment:
                return self.fit(lines + [f"Nothing in the map names {x!r}. Search the code for it."], full)
            lines.append(f"{len({v for v, _ in ment})} values use {field}; change together:")
            lines += self.places(ment)
            sl = self.shown_line([v for v, _ in ment])
            if sl:
                lines.append(sl)
            return self.fit(lines, full)
        for vid in vals[:3]:
            lines.append(self.vline(vid, 100))
            sl = self.shown_line([vid])
            if sl:
                lines.append("  " + sl)
            unit = self.m.things.get(vid, {}).get("unit", "")
            users = sorted(set(self.uses_helper.get(unit, [])) - {vid})
            if users:
                lines.append("  used by:")
                lines += self.places([(u, "") for u in users], "    ")
            mine = self.keys(vid)
            same: dict[str, list[str]] = {}
            for other in self.recs:
                if other == vid or other in vals:
                    continue
                for k in mine.keys() & self.keys(other).keys():
                    same.setdefault(k, []).append(other)
            filters = {o for k, os in same.items() if not k.startswith("measure:") for o in os}
            order = {"where": 0, "when": 1, "per": 2, "measure": 3}
            listed: set[str] = set()
            for k, others in sorted(same.items(), key=lambda kv: (order.get(kv[0].split(":")[0], 9), -len(kv[1]))):
                kind, text = k.split(":", 1)
                if kind == "measure":            # a shared sum alone is too common to mean the same rule
                    others = [o for o in others if o in filters and o not in listed]
                    if not others:
                        continue
                listed |= set(others)
                lines.append(f"  same {'filter' if kind == 'where' else kind} `{text[:50]}` in {len(others)} more:")
                lines += self.places([(o, self.keys(o).get(k, "")) for o in others], "    ")
            r = self.recs.get(vid) or {}
            if r.get("writes"):
                others = [o for o in self.mentions(r["writes"]) if o[0] != vid]
                if others:
                    lines.append(f"  also sets or uses {r['writes']}:")
                    lines += self.places(others, "    ")
        return self.fit(lines, full)


def answers_for(path: Path, out: Path | None, config: dict | None = None) -> Answers:
    target = (out or path.resolve() / ".codecop") / "archmap.json"
    if not target.exists():
        raise FileNotFoundError(f"No map at {target}: run `codecop arch build` first.")
    a = Answers(Map.load(target), int(settings_of(config)["answer_tokens"]))
    from .define import store_for
    a.store, a.root = store_for(path.resolve(), target.parent), path.resolve()      # the definitions (learnings store)
    return a


def call(a: Answers, name: str, args: dict) -> str:
    full = bool(args.get("full"))
    if name in ("arch_definitions", "arch_conform", "arch_define"):
        from . import define
        if name == "arch_definitions":
            return a.fit([a.head()] + define.definitions_lines(a.m, a.store), True)
        if name == "arch_conform":
            return a.fit([a.head()] + define.conform_lines(a.m, a.store, str(args.get("value") or ""), write=False), True)
        vid = str(args.get("value") or "")
        e, old = define.define(a.m, a.store, vid, name=str(args.get("name") or ""), basis="claimed", by="agent:mcp")
        return (f"{e['id']} stored as claimed: the user accepts it with `codecop learn accept {e['id']}`"
                + (f"; {', '.join(old)} stays the definition until then" if old else ""))
    if name == "arch_coverage":
        from . import coverage
        cov = a.m.product.get("coverage") if (a.m.product.get("coverage") or {}).get("version") else coverage.finish(a.m)
        repo = str(args.get("repo") or "")
        return a.fit([a.head()] + coverage.table(cov, repo) + coverage.detail(cov, repo), full)
    if name == "arch_find":
        return a.find(str(args.get("q") or ""), full)
    if name == "arch_who":
        return a.who(str(args.get("store") or ""), full)
    if name == "arch_before":
        return a.before(str(args.get("change") or ""), full)
    raise ValueError(f"Unknown tool: {name}")


def serve(a: Answers, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
    """A stdio MCP server with the three tools (the handshake as mcpserver.py serves it)."""
    from ..mcpserver import PROTOCOL_VERSIONS, _error, _result
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            stdout.write(json.dumps(_error(None, -32700, "Parse error")) + "\n")
            stdout.flush()
            continue
        if not isinstance(msg, dict) or "id" not in msg or msg.get("method") is None:
            continue
        method, mid = msg["method"], msg["id"]
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            resp = _result(mid, {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
                                 "capabilities": {"tools": {"listChanged": False}},
                                 "serverInfo": {"name": "codecop-arch", "version": "1"},
                                 "instructions": "The architecture map of this repository: how each value is worked out, "
                                 "who reads and writes each store, and the places that must change together. Every line "
                                 "ends in path:line. Call arch_before before changing a computation, a field or a store."})
        elif method == "ping":
            resp = _result(mid, {})
        elif method == "tools/list":
            resp = _result(mid, {"tools": [{**t, "annotations": {"readOnlyHint": True, "openWorldHint": False}} for t in TOOLS]})
        elif method == "tools/call":
            try:
                text = call(a, str(params.get("name")), params.get("arguments") or {})
                resp = _result(mid, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as e:  # noqa: BLE001 - a tool error is a result the agent can read
                resp = _result(mid, {"content": [{"type": "text", "text": f"CodeCop: {e}"}], "isError": True})
        elif method in ("resources/list", "prompts/list"):
            resp = _result(mid, {method.split("/")[0]: []})
        else:
            resp = _error(mid, -32601, f"Method not found: {method}")
        stdout.write(json.dumps(resp) + "\n")
        stdout.flush()
