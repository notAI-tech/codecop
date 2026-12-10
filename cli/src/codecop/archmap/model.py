"""The map file: things, links and records, with the repository's commit in the header.

Ids are `<type>:<repo>/<what it is>` (a route, a job, a table, `file#function`), never a line number. Every thing,
link and clause has one `at` (`path:line` or `path:line-line`); the commit is in the header. `found` is `parsed` here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

FORMAT = "codecop-archmap/1"

# settings of `[archmap]` in codecop.toml: generous defaults, no hard limits
DEFAULTS = {
    "max_origins": 500,        # entry points kept per statement (discover keeps 5 for findings)
    "follow_depth": 6,         # callers followed by text from a refresh or a write with a run-time target
    "clause_words": 12,
    "budget_usd": 10.0,        # `arch build --agent`: the most the in-code steps may cost per build (estimate)
    "steps_per_call": 30,      # in-code steps one model call answers
    "claims_per_call": 25,     # claims one second read checks
    "concurrency": 4,
    "answer_tokens": 150,      # an answer of the agent tools (`arch find`, `who`, `before`), about
    "page_check": True,        # each line of a block checked against the block's own code and the lines it cites (paid, one call a page)
    "page_trace": False,       # ask the model which call feeds a calculated block the reader could not trace (paid; off until it earns its cost)
    "flow_depth": 4,           # components a data call's result is followed into as a prop, from the file that makes the call
    "page_client_calc": False,    # read the arithmetic a block's own front-end code does on its data (clientcalc.py), show it to the line
                               # step as citable lines and count such a block as calculated (off until asked and scored with it)
    "page_field_values": False,   # show the line step the values behind the response fields a block reads, and hold its line to them
                               # (off until the lines are asked again with it: it changes what the step is shown)
    "page_values": 18,         # values of a route the page step is shown (those named like what the page's blocks show first)
    "page_functions": 8,       # functions on a route's own paths whose lines the page step is shown (statement pieces, arithmetic)
    "page_lines": 14,          # such lines per function
    "inline_max": 8,           # an inner value's record put in the outer one's helper clause when it has at most this many clauses
    "const_max_chars": 600,
    "coverage_items": 20,      # not-read items listed per coverage line (the count is always whole)
    "graphql_nested": True,    # link fields selected on a fragment's type to that type's resolver, besides each operation's root fields
    "spa_depth": 8,            # imports followed from a single-page app's page component to the client calls it makes    # a constant (table) of the code put in a record when its value is at most this long
}


def settings_of(config: dict | None) -> dict:
    return {**DEFAULTS, **((config or {}).get("archmap") or {})}


def at(file: str, line: int, end: int | None = None) -> str:
    return f"{file}:{line}" + (f"-{end}" if end and end != line else "")


def norm_name(name: str) -> str:
    return re.sub(r'["`\[\]]', "", name or "").split(".")[-1]


@dataclass
class Map:
    repo: str
    commit: str = ""
    things: dict[str, dict] = field(default_factory=dict)
    links: list[dict] = field(default_factory=list)
    records: list[dict] = field(default_factory=list)
    not_read: list[dict] = field(default_factory=list)
    product: dict = field(default_factory=dict)
    _link_keys: set = field(default_factory=set)

    def id(self, type_: str, what: str) -> str:
        return f"{type_}:{self.repo}/{what}"

    def add(self, thing: dict) -> dict:
        have = self.things.get(thing["id"])
        if have is None:
            self.things[thing["id"]] = thing
            return thing
        for k, v in thing.items():        # a second sighting adds what the first lacked
            if k not in have:
                have[k] = v
        return have

    def link(self, link: dict) -> None:
        key = (link["type"], link["from"], link["to"], link.get("at"))
        if key in self._link_keys:
            for l in self.links:
                if (l["type"], l["from"], l["to"], l.get("at")) == key and link.get("columns"):
                    l["columns"] = sorted(set(l.get("columns") or []) | set(link["columns"]))
            return
        self._link_keys.add(key)
        self.links.append(link)

    def of_type(self, type_: str) -> list[dict]:
        return [t for t in self.things.values() if t["type"] == type_]

    def to_dict(self) -> dict:
        return {"format": FORMAT, "repo": self.repo, "commit": self.commit, "product": self.product,
                "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "counts": self.counts(), "not_read": self.not_read,
                "things": list(self.things.values()), "links": self.links, "records": self.records}

    def counts(self) -> dict:
        rungs: dict[str, int] = {}
        for r in self.records:
            if r.get("of"):     # values only; a hand-off record has no rung
                rungs[str(r.get("rung", 1))] = rungs.get(str(r.get("rung", 1)), 0) + 1
        by: dict[str, int] = {}
        for t in self.things.values():
            by[t["type"]] = by.get(t["type"], 0) + 1
        return {**by, "links": len(self.links), "records": len(self.records), "records_by_rung": rungs}

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=1, ensure_ascii=False))

    @classmethod
    def load(cls, path: Path) -> "Map":
        d = json.loads(path.read_text())
        m = cls(repo=d["repo"], commit=d.get("commit", ""), links=d.get("links", []), records=d.get("records", []),
                not_read=d.get("not_read", []), product=d.get("product", {}))
        m.things = {t["id"]: t for t in d.get("things", [])}
        return m
