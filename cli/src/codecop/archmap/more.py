"""Entry points, stores and calls the inventory does not read, found by text over general idioms (parsed, no model).

- Routes: gorilla/mux-style registrations (`r.Methods("GET").Path("/x").Handler(...)`, `HandleFunc("/x", h)`), and the
  routes Spring Data REST serves for an exported repository interface (collection, item, `search/<method>`).
- Stores: Spring Data repository interfaces (`extends MongoRepository<Entity, ID>`: the entity's collection or table)
  and every call on a variable of that type; collection handles (`.C("x")`, `.Collection("x")`, `.collection("x")`)
  and the reads and writes on them; SQL text a database call sends when no statement was read there.
- Queues: messages sent through a messaging template (`convertAndSend`) and the queues a listener container or a
  listener annotation consumes; a queue is a store, its sends are writes and its consumers reads.
- HTTP calls: a client call whose options are an object (`request(options)` with `uri:`), a function that passes its
  parameter on to a client (a wrapper), a base URL kept in another module's object (`services.billingUrl`) or returned
  by a getter (`config.getBillingUri()`); a URL taken from a request field or a response link is kept as such.
- Hand-off fields: what a call sends (an object literal's keys, a class's fields) and what a handler accepts (the
  class of a request body, a decoded struct's JSON names) and uses (`x.getName()`, `req.body.id`).

Each is attributed to the entry points that reach it with the text call graph (reach.py).
"""

from __future__ import annotations

import os
import re
from collections import defaultdict

from ..discover import outbound
from .model import Map, at
from .reach import Def, Index, match_close

WRITE_PREFIX = ("save", "insert", "delete", "remove", "update", "upsert", "replace", "set", "add", "drop", "create",
                "bulk", "ensure", "findandmodify", "findoneandupdate", "findoneanddelete", "findoneandreplace")
READ_PREFIX = ("find", "get", "read", "query", "count", "exists", "stream", "search", "aggregate", "pipe", "distinct",
               "one", "all", "iter", "watch", "load", "list")
VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
REPO_BASE = re.compile(r"\binterface\s+(\w+)\s*(?:<[^>]*>)?\s+extends\s+(\w*(?:Repository|Repo))\s*<\s*([\w.]+)\s*,")
STR = r"""["']([^"'\n]+)["']"""


def _lit(text: str) -> str | None:
    m = re.fullmatch(r"""\s*["'`]([^"'`\n]*)["'`]\s*""", text or "")
    return m.group(1) if m else None


def _decap(name: str) -> str:
    return name[:1].lower() + name[1:]


def _plural(name: str) -> str:
    return name[:-1] + "ies" if name.endswith("y") and name[-2:-1] not in "aeiou" else name + ("es" if name.endswith("s") else "s")


class Repo:
    """What the readers found in one repository."""

    def __init__(self, root, files: list[str], inv: dict, settings: dict | None = None):
        self.root = root
        self.files = files
        self.inv = inv
        self.ix = Index(root, files, settings)
        self.routes: list[dict] = []
        self.ops: list[dict] = []
        self.publishes: list[dict] = []
        self.consumers: list[dict] = []
        self.http: list[dict] = []
        self.types: dict[str, dict] = {}         # class or struct name -> {fields, at} (the first; `ty` picks by import)
        self.all_types: dict[str, list[dict]] = {}
        self.repos: dict[str, dict] = {}         # repository interface -> {store, kind, at}
        self.build_text = " ".join((root / b).read_text(errors="replace") for b in ("pom.xml", "build.gradle", "build.gradle.kts")
                                   if (root / b).exists())
        self.consts: dict[str, set[str]] = defaultdict(set)
        for fo in self.ix.files.values():
            for m in re.finditer(r"""(?:^|[\s(])(?:(?:final|static|const|var|let|private|protected|public)\s+)*(?:String\s+)?(\w+)\s*(?::\s*\w+\s*)?:?=\s*["']([^"'\n]+)["']\s*[;,]?\s*$""", fo.code, re.M):
                self.consts[m.group(1)].add(m.group(2))
        self._types()
        self._spring_repos()
        self._collections()
        self._sql()
        self._queues()
        self._routes()
        self._http()

    # -- helpers -------------------------------------------------------------------------------------------------------
    def const(self, expr: str) -> str | None:
        """A string a name or literal stands for: a literal, or a constant with one value in the repository."""
        expr = (expr or "").strip()
        got = _lit(expr)
        if got is not None:
            return got
        name = expr.split(".")[-1]
        vals = self.consts.get(name) or set()
        return next(iter(vals)) if len(vals) == 1 else None

    def line(self, fo, pos: int) -> int:
        return fo.line_of(pos)

    def _types(self) -> None:
        """Fields of classes (Java) and structs (Go, with JSON names) the hand-offs send or read."""
        for fo in self.ix.files.values():
            if fo.lang == "java":
                for m in re.finditer(r"\bclass\s+(\w+)[^{;]*\{", fo.bare):
                    end = match_close(fo.bare, m.end() - 1, "{", "}")
                    body = fo.bare[m.end():end]
                    depth, flat = 0, []
                    for ch in body:      # the class's own level only: no method bodies, no nested classes
                        if ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1
                        elif depth == 0:
                            flat.append(ch)
                    fields = [f for f in re.findall(r"(?:^|;|\n)\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:(?:public|private|protected|final|transient)\s+)+[\w.<>\[\], ]+?\s+(\w+)\s*(?:=[^;]*)?;", "".join(flat))]
                    statics = set(re.findall(r"\bstatic\b[^;]*?\s(\w+)\s*(?:=[^;]*)?;", "".join(flat)))
                    fields = [f for f in fields if f not in statics]
                    if fields:
                        t = {"fields": fields, "at": at(fo.path, fo.line_of(m.start()))}
                        self.types.setdefault(m.group(1), t)
                        self.all_types.setdefault(m.group(1), []).append(t)
            elif fo.lang == "go":
                for m in re.finditer(r"\btype\s+(\w+)\s+struct\s*\{", fo.bare):
                    end = match_close(fo.bare, m.end() - 1, "{", "}")
                    fields, embeds = [], []
                    for row in fo.code[m.end():end].splitlines():
                        f = re.match(r"\s*([A-Z]\w*)\s+[^`\n]*?(?:`[^`]*json:\"([^\",]*)[^`]*`)?\s*$", row)
                        e = re.match(r"\s*\*?(?:\w+\.)?([A-Z]\w*)\s*(?:`[^`]*`)?\s*$", row)
                        if e and not f:
                            embeds.append(e.group(1))       # an embedded struct: its fields are this one's
                        elif f and f.group(2) != "-":
                            fields.append(f.group(2) or f.group(1))
                    if fields or embeds:
                        self.types.setdefault(m.group(1), {"fields": fields, "at": at(fo.path, fo.line_of(m.start())), "embeds": embeds})
        for t in self.types.values():
            for e in t.pop("embeds", None) or []:
                t["fields"] = (self.types.get(e) or {}).get("fields", []) + t["fields"]

    def defs_named(self, name: str) -> list[Def]:
        return [self.ix.defs[i] for i in self.ix.by_name.get(name, ())]

    # -- stores --------------------------------------------------------------------------------------------------------
    def _entity_store(self, entity: str, base: str) -> tuple[str, str, str]:
        """(store name, kind, at) of a repository's entity: @Document / @Table names, else the framework's default."""
        mongo = "mongo" in base.lower()
        for fo in self.ix.files.values():
            m = re.search(rf"\bclass\s+{re.escape(entity)}\b", fo.bare)
            if not m or fo.lang != "java":
                continue
            head = fo.code[max(0, m.start() - 600):m.start()]
            ann = re.findall(r"@(Document|Table|Entity)\s*(?:\(([^)]*)\))?", head)
            for kind, args in reversed(ann):
                v = re.search(r"""(?:collection|name|value)?\s*=?\s*["']([^"']+)["']""", args or "")
                if v:
                    return v.group(1), "collection" if kind == "Document" else "table", at(fo.path, fo.line_of(m.start()))
            if any(k == "Document" for k, _ in ann):
                mongo = True
            return (_decap(entity) if mongo else entity), "collection" if mongo else "table", at(fo.path, fo.line_of(m.start()))
        return (_decap(entity) if mongo else entity), "collection" if mongo else "table", ""

    def _spring_repos(self) -> None:
        for fo in self.ix.files.values():
            if fo.lang != "java":
                continue
            for m in REPO_BASE.finditer(fo.bare):
                name, base, entity = m.group(1), m.group(2), m.group(3).split(".")[-1]
                store, kind, defined = self._entity_store(entity, base)
                ann = re.search(r"@RepositoryRestResource\s*(?:\(([^)]*)\))?\s*$", fo.code[max(0, m.start() - 300):m.start()].rstrip() + "\n", re.M)
                self.repos[name] = {"store": store, "kind": kind, "at": at(fo.path, fo.line_of(m.start())), "defined": defined,
                                    "entity": entity}
                exported = "data-rest" in self.build_text and not (ann and re.search(r"exported\s*=\s*false", ann.group(1) or ""))
                if not exported:
                    continue
                p = re.search(r"""path\s*=\s*["']([^"']+)["']""", (ann.group(1) or "") if ann else "")
                base_path = "/" + (p.group(1).strip("/") if p else _plural(_decap(entity)))
                line = fo.line_of(m.start())
                rows = [("GET", base_path, "read"), ("POST", base_path, "insert"), ("GET", base_path + "/{id}", "read"),
                        ("PUT", base_path + "/{id}", "update"), ("PATCH", base_path + "/{id}", "update"),
                        ("DELETE", base_path + "/{id}", "delete")]
                for r in rows:
                    self.routes.append({"method": r[0], "path": r[1], "file": fo.path, "line": line, "served_by": "repository",
                                        "op": {"store": store, "kind": kind, "how": r[2]}, "body_type": entity if r[0] in ("POST", "PUT", "PATCH") else ""})
                end = match_close(fo.bare, fo.bare.find("{", m.end()), "{", "}")
                body = fo.bare[m.end():end]
                for q in re.finditer(r"(?:@RestResource\s*\(([^)]*)\)\s*)?[\w<>\[\], .]+\s+((?:find|count|exists|get|read|query|stream)\w*)\s*\(", body):
                    qp = re.search(r"""path\s*=\s*["']([^"']+)["']""", fo.code[m.end() + q.start():m.end() + q.end()])
                    self.routes.append({"method": "GET", "path": f"{base_path}/search/{qp.group(1) if qp else q.group(2)}", "file": fo.path,
                                        "line": fo.line_of(m.end() + q.start(2)), "served_by": "repository",
                                        "op": {"store": store, "kind": kind, "how": "read"}})
        if not self.repos:
            return
        for d in self.ix.defs:
            for recv, name, pos in self.ix.calls(d):
                if recv in ("", "?", "new") or recv.startswith(("new:", "key")):
                    continue
                t = self.ix.var_type(d, recv)
                if t not in self.repos:
                    continue
                r = self.repos[t]
                low = name.lower()
                how = "upsert" if low.startswith("save") else next((p for p in ("insert", "delete", "remove", "update") if low.startswith(p)), "")
                op = "write" if how or low.startswith(WRITE_PREFIX) else "read"
                fo = self.ix.files[d.file]
                self.ops.append({"store": r["store"], "kind": r["kind"], "op": op, "how": how or ("write" if op == "write" else "read"),
                                 "file": d.file, "line": fo.line_of(pos), "via": f"{t}.{name}", "defined": r["defined"]})

    def _collections(self) -> None:
        bind = re.compile(r"""(\w+)\s*:?=\s*[^\n;]*?\.(?:C|Collection|collection|getCollection)\(\s*["']([\w.\-]+)["']\s*\)""")
        direct = re.compile(r"""\.(?:C|Collection|collection|getCollection)\(\s*["']([\w.\-]+)["']\s*\)\s*\.\s*(\w+)\s*\(""")
        for fo in self.ix.files.values():
            if not re.search(r"\.(?:C|Collection|collection|getCollection)\(\s*[\"']", fo.code):
                continue
            for d in [self.ix.defs[i] for i in self.ix.by_file[fo.path] if self.ix.defs[i].name]:
                text = fo.code[d.start:d.end]
                binds = [(m.start(), m.group(1), m.group(2)) for m in bind.finditer(text)]
                for m in re.finditer(r"(?<![\w$])(\w+)\s*\.\s*(\w+)\s*\(", text):
                    var, meth = m.group(1), m.group(2)
                    live = [b for b in binds if b[1] == var and b[0] < m.start()]
                    if not live:
                        continue
                    self._coll_op(live[-1][2], meth, fo, d.start + m.start(2))
                for m in direct.finditer(text):
                    self._coll_op(m.group(1), m.group(2), fo, d.start + m.start(2))

    def _coll_op(self, coll: str, meth: str, fo, pos: int) -> None:
        low = meth.lower()
        if low.startswith(WRITE_PREFIX):
            op = "write"
        elif low.startswith(READ_PREFIX):
            op = "read"
        else:
            return
        how = next((p for p in ("upsert", "insert", "update", "remove", "delete", "replace", "ensure", "create") if low.startswith(p)), op)
        how = {"remove": "delete", "ensure": "index", "create": "index" if "index" in low else "insert"}.get(how, how)
        self.ops.append({"store": coll, "kind": "collection", "op": op, "how": how, "file": fo.path, "line": fo.line_of(pos), "via": meth})

    def _sql(self) -> None:
        """SQL text a database call sends, where no statement of the inventory was read in that function."""
        have = defaultdict(set)
        for s in self.inv.get("call_sites") or []:
            have[s["file"]].add(s["line"])
        call = re.compile(r"(?<![\w$])(\w*(?:db|DB|Db|tx|Tx|conn|Conn|pool|Pool|stmt|sel)\w*)\s*\.\s*(Select|Get|Query|QueryRow|QueryContext|QueryRowContext|Exec|ExecContext|Prepare|PrepareContext|NamedExec|NamedQuery|MustExec|query|execute|exec)\s*\(")
        for fo in self.ix.files.values():
            for d in [self.ix.defs[i] for i in self.ix.by_file[fo.path] if self.ix.defs[i].name]:
                if any(d.line <= n <= d.end_line for n in have.get(fo.path, ())):
                    continue
                body = fo.code[d.start:d.end]
                calls = list(call.finditer(fo.bare[d.start:d.end]))
                if not calls:
                    continue
                texts = re.findall(r'"((?:[^"\\\n]|\\.)*)"|`([^`]*)`', body)
                texts = [a or b for a, b in texts]
                for name in set(re.findall(r"\b([a-z]\w*Query|[a-z]\w*SQL|[a-z]\w*Sql)\b", body)):
                    texts += list(self.consts.get(name) or [])
                sql = " ".join(t for t in texts if re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|REPLACE)\b", t, re.I))
                if not sql:
                    continue
                write = bool(re.search(r"^\s*(INSERT|UPDATE|DELETE|REPLACE)\b", sql, re.I))
                tables = set(re.findall(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+[`\"]?([A-Za-z_][\w.]*)", sql, re.I))
                first = calls[0]
                line = fo.line_of(d.start + first.start(2))
                for t in sorted(tables):
                    self.ops.append({"store": t.split(".")[-1], "kind": "table", "op": "write" if write else "read",
                                     "how": "write" if write else "read", "file": fo.path, "line": line, "via": first.group(2),
                                     "sql": sql[:200]})

    # -- queues --------------------------------------------------------------------------------------------------------
    def _queues(self) -> None:
        for fo in self.ix.files.values():
            for m in re.finditer(r"\b(\w*(?:[rR]abbit|[aA]mqp|[jJ]ms|[mM]essaging)\w*)\s*\.\s*(convertAndSend|send)\s*\(", fo.bare):
                pe = match_close(fo.bare, m.end() - 1)
                args = outbound._args(fo.code, m.end())
                if not args:
                    continue
                topic_expr = args[1] if len(args) >= 3 else args[0]
                topic = self.const(topic_expr.replace("this.", ""))
                if not topic:
                    continue
                d = self.ix.def_at(fo.path, fo.line_of(m.start()), named=True)
                msg = args[-1].strip()
                self.publishes.append({"topic": topic, "file": fo.path, "line": fo.line_of(m.start()),
                                       "exchange": self.const(args[0]) if len(args) >= 3 else "",
                                       "sends": self.type_of(d, msg) if d else ""})
            for m in re.finditer(r"@(RabbitListener|KafkaListener|JmsListener|SqsListener)\s*\(([^)]*)\)", fo.code):
                names = re.findall(STR, m.group(2))
                d = self.ix.def_near(fo.path, fo.line_of(m.start()), span=6)
                for n in names:
                    self.consumers.append({"topic": n, "file": fo.path, "line": fo.line_of(m.start()),
                                           "handler": d, "reads": d.ptypes[0] if d and d.ptypes else ""})
            for m in re.finditer(r"\.\s*(?:setQueueNames|setQueues|addQueueNames)\s*\(([^)]*)\)", fo.code):
                topic = self.const(m.group(1).replace("this.", "").strip())
                if not topic:
                    continue
                handler, reads = None, ""
                ad = re.search(r"new\s+MessageListenerAdapter\s*\(\s*(\w+)(?:\s*,\s*" + STR + r")?", fo.code)
                if ad:
                    d0 = self.ix.def_at(fo.path, fo.line_of(ad.start()), named=True)
                    t = self.ix.var_type(d0, ad.group(1)) if d0 else ""
                    meth = ad.group(2) or "handleMessage"
                    hs = [x for x in self.defs_named(meth) if not t or x.owner.split(".")[-1] == t]
                    if hs:
                        handler = hs[0]
                        reads = handler.ptypes[0] if handler.ptypes else ""
                self.consumers.append({"topic": topic, "file": fo.path, "line": fo.line_of(m.start()), "handler": handler, "reads": reads})
            for m in re.finditer(r"""\.\s*(?:consume|Consume|subscribe|Subscribe)\s*\(\s*["']([\w.\-:]+)["']""", fo.code):
                if fo.lang == "java":
                    continue
                d = self.ix.def_at(fo.path, fo.line_of(m.start()), named=True)
                self.consumers.append({"topic": m.group(1), "file": fo.path, "line": fo.line_of(m.start()), "handler": d, "reads": ""})
            if fo.lang == "js":
                self._js_queues(fo)

    def _js_queues(self, fo) -> None:
        """Job queues and in-process events of TypeScript servers: a queue injected by name (`@InjectQueue(Q) q`) and
        its `q.add(...)` / `q.addBulk(...)`; `@Processor(Q)` classes and their `@Process(...)` handlers; events sent
        through an event emitter (`emitter.emit(E, payload)`) and their `@OnEvent(E)` handlers."""
        caches = {m.group(1): fo.line_of(m.start()) for m in re.finditer(
            r"@Inject\(\s*CACHE_MANAGER\s*\)\s*(?:(?:private|public|protected|readonly)\s+)*(\w+)", fo.code)}
        for m in re.finditer(r"(?<![\w$])(?:this\s*\.\s*)?(\w+)\s*\.\s*(get|mget|set|mset|del|mdel|clear|reset|wrap)\s*\(", fo.bare):
            if m.group(1) in caches:      # a cache manager (`@Inject(CACHE_MANAGER) cache`): one store, `cache`
                op = "read" if m.group(2) in ("get", "mget") else "write"
                self.ops.append({"store": "cache", "kind": "cache", "op": op, "how": {"del": "delete", "mdel": "delete", "clear": "delete", "reset": "delete"}.get(m.group(2), m.group(2)),
                                 "file": fo.path, "line": fo.line_of(m.start()), "via": m.group(2),
                                 "defined": at(fo.path, caches[m.group(1)])})
        fields = {}
        for m in re.finditer(r"@InjectQueue\(\s*([^()]+?)\s*\)\s*(?:(?:private|public|protected|readonly)\s+)*(\w+)", fo.code):
            q = self.const(m.group(1))
            if q:
                fields[m.group(2)] = q
        for m in re.finditer(r"(?<![\w$])(?:this\s*\.\s*)?(\w+)\s*\.\s*(add|addBulk)\s*\(", fo.bare):
            if m.group(1) in fields:
                self.publishes.append({"topic": fields[m.group(1)], "file": fo.path, "line": fo.line_of(m.start()),
                                       "exchange": "", "sends": ""})
        for m in re.finditer(r"\b(\w*[eE]mitter\w*|\w*[eE]vents?\w*)\s*\.\s*emit(?:Async)?\s*\(", fo.bare):
            args = outbound._args(fo.code, m.end())
            topic = self.event_name(args[0]) if args else None
            if topic:
                self.publishes.append({"topic": topic, "file": fo.path, "line": fo.line_of(m.start()), "exchange": "",
                                       "sends": (re.match(r"\s*new\s+([\w.]+)", args[1]) or ["", ""])[1].split(".")[-1] if len(args) > 1 else ""})
        for m in re.finditer(r"@Processor\(\s*([^()]*?)\s*\)\s*(?:export\s+)?class\s+\w+[^{]*\{", fo.code):
            q = self.const(m.group(1).split(",")[0]) or self.const(outbound._key(outbound._obj(m.group(1)), ["name"]) or "")
            end = match_close(fo.bare, m.end() - 1, "{", "}")
            if not q or end < 0:
                continue
            for p in re.finditer(r"@Process\(", fo.code[m.end():end]):
                line = fo.line_of(m.end() + p.start())
                self.consumers.append({"topic": q, "file": fo.path, "line": line, "handler": self.ix.def_near(fo.path, line, span=6),
                                       "reads": "", "attach": True})
        for m in re.finditer(r"@OnEvent\(\s*", fo.code):
            args = outbound._args(fo.code, m.end())
            topic = self.event_name(args[0]) if args else None
            if topic:
                line = fo.line_of(m.start())
                self.consumers.append({"topic": topic, "file": fo.path, "line": line, "handler": self.ix.def_near(fo.path, line, span=6),
                                       "reads": "", "attach": True})

    def event_name(self, expr: str) -> str | None:
        """An event or queue name: a literal, a constant, or a static method returning one (`E.getName()`)."""
        expr = (expr or "").strip()
        got = self.const(expr)
        if got:
            return got
        m = re.fullmatch(r"(\w+)\s*\.\s*(\w+)\s*\(\s*\)", expr)
        if m:
            for d in self.defs_named(m.group(2)):
                if d.owner.split(".")[-1] == m.group(1):
                    r = re.search(r"\breturn\s+([^;\n]+)", self.ix.files[d.file].code[d.start:d.end])
                    if r:
                        return self.const(r.group(1))
        return None

    def type_of(self, d: Def, expr: str) -> str:
        """The class of an expression: `new T(...)`, a variable or parameter of a declared type."""
        expr = expr.strip()
        m = re.match(r"new\s+([\w.]+)", expr)
        if m:
            return m.group(1).split(".")[-1]
        if re.fullmatch(r"[A-Za-z_]\w*", expr):
            return self.ix.var_type(d, expr)
        return ""

    # -- routes --------------------------------------------------------------------------------------------------------
    def _routes(self) -> None:
        have = {(e["file"], e["line"]) for e in self.inv.get("entry_points") or []}
        rxs = [
            re.compile(r"""\.Methods\(\s*["'](\w+)["'][^)]*\)\s*\.\s*(Path|PathPrefix)\(\s*["']([^"']*)["']\s*\)\s*\.\s*(Handler|HandlerFunc)\s*\("""),
            re.compile(r"""\.(Path|PathPrefix)\(\s*["']([^"']*)["']\s*\)\s*\.\s*Methods\(\s*["'](\w+)["'][^)]*\)\s*\.\s*(Handler|HandlerFunc)\s*\("""),
            re.compile(r"""\.(HandleFunc|Handle)\(\s*["']([^"']*)["']\s*,"""),
        ]
        for fo in self.ix.files.values():
            if fo.lang != "go" or ".Handle" not in fo.code:
                continue
            for k, rx in enumerate(rxs):
                for m in rx.finditer(fo.code):
                    line = fo.line_of(m.start())
                    if (fo.path, line) in have:
                        continue
                    if k == 0:
                        method, kind, path = m.group(1), m.group(2), m.group(3)
                    elif k == 1:
                        kind, path, method = m.group(1), m.group(2), m.group(3)
                    else:
                        kind, path = "Path", m.group(2)
                        tail = re.match(r"""[^\n]*?\)\s*\.\s*Methods\(\s*["'](\w+)""", fo.code[m.end():m.end() + 300])
                        method = tail.group(1) if tail else "ANY"
                        if any((r["file"], r["line"]) == (fo.path, line) for r in self.routes):
                            continue
                    open_ = m.end() - 1 if fo.code[m.end() - 1] == "(" else fo.code.find("(", m.start())
                    close = match_close(fo.bare, open_)
                    args = outbound._args(fo.code, open_ + 1)
                    if k == 2:
                        args = args[1:]
                    self.routes.append({"method": method.upper(), "path": path, "prefix": kind == "PathPrefix", "file": fo.path,
                                        "line": line, "span": (open_, close if close > 0 else open_), "args": args})
        self._resource_routes(have)

    def _resource_routes(self, have: set) -> None:
        """Falcon-style `app.add_route("/path", resource)`: the resource object's class answers with `on_get`,
        `on_post`.. (one route per method; ANY when the class is not found)."""
        from ..discover.base import is_test_path
        texts = {}
        for f in self.files:
            if f.endswith(".py") and not is_test_path(f):
                try:
                    t = (self.root / f).read_text(errors="replace")
                except OSError:
                    continue
                if "add_route" in t or "on_get" in t or "on_post" in t:
                    texts[f] = t
        regs = [(f, t, m) for f, t in texts.items() if "add_route" in t
                for m in re.finditer(r"""\.add_route\(\s*["'](/[^"'\n]*)["']\s*,\s*([A-Za-z_][\w.]*)\s*(?:\(\s*\))?\s*[,)]""", t)]
        if not regs:
            return
        methods: dict[str, list[str]] = {}
        for t in texts.values():
            for c in re.finditer(r"(?m)^class\s+(\w+)\b[^\n]*:\s*$", t):
                end = re.search(r"(?m)^\S", t[c.end():])
                body = t[c.end():c.end() + end.start()] if end else t[c.end():]
                got = re.findall(r"(?m)^\s+(?:async\s+)?def\s+on_(get|post|put|patch|delete)\s*\(", body)
                if got:
                    methods.setdefault(c.group(1), [x.upper() for x in got])
        for f, t, m in regs:
            line = t.count("\n", 0, m.start()) + 1
            if (f, line) in have:
                continue
            obj = m.group(2).split(".")[-1]
            cls = obj if obj in methods else next((a.group(1) for a in re.finditer(
                r"(?m)^\s*" + re.escape(obj) + r"\s*=\s*(?:[\w.]+\.)?(\w+)\s*\(", t[:m.start()])), "")
            for meth in methods.get(cls) or ["ANY"]:
                self.routes.append({"method": meth, "path": m.group(1), "prefix": False, "file": f, "line": line})

    # -- HTTP calls ----------------------------------------------------------------------------------------------------
    def _http(self) -> None:
        have = {(c["file"], c["line"]) for c in self.inv.get("outbound_calls") or []}
        wrappers: dict[str, dict] = {}
        raw: list[dict] = []
        for fo in self.ix.files.values():
            if fo.lang == "js":
                for m in re.finditer(r"(?<![\w.$])(request|axios|fetch|got|superagent)(?:\.(get|post|put|patch|delete))?\s*\(", fo.bare):
                    if fo.lang == "js" and m.group(1) == "request" and not re.search(r"""require\(\s*['"]request['"]|from\s+['"]request['"]""", fo.code):
                        continue
                    args = outbound._args(fo.code, m.end())
                    if not args:
                        continue
                    raw.append({"fo": fo, "pos": m.start(), "args": args, "method": (m.group(2) or "").upper(), "lib": m.group(1)})
            elif fo.lang == "java":
                for m in re.finditer(r"\bRequestEntity\s*\.\s*(get|post|put|patch|delete|method)\s*\(", fo.bare):
                    args = outbound._args(fo.code, m.end())
                    if args:
                        raw.append({"fo": fo, "pos": m.start(), "args": args[-1:] if m.group(1) == "method" else args[:1],
                                    "method": m.group(1).upper() if m.group(1) != "method" else "", "lib": "RequestEntity"})
            elif fo.lang == "go":       # http.NewRequest(method, url, body): read here only to find wrappers (a URL parameter)
                for m in re.finditer(r"\bhttp\s*\.\s*NewRequest(WithContext)?\s*\(", fo.bare):
                    args = outbound._args(fo.code, m.end())
                    k = 2 if m.group(1) else 1
                    if len(args) > k:
                        mm = re.fullmatch(r'''http\.Method(\w+)|"(\w+)"''', args[k - 1].strip())
                        raw.append({"fo": fo, "pos": m.start(), "args": [args[k]], "lib": "net/http", "go_wrapper_only": True,
                                    "method": ((mm.group(1) or mm.group(2)) if mm else "ANY").upper(), "method_expr": args[k - 1].strip()})
        for r in raw:
            fo, d = r["fo"], self.ix.def_at(r["fo"].path, r["fo"].line_of(r["pos"]))
            if d is None:
                continue
            call = self._read_call(fo, d, r["args"], r["method"], r["pos"])
            if call is None:
                continue
            named = self.ix.def_at(fo.path, fo.line_of(r["pos"]), named=True)
            param = call.get("param")
            if param is not None and named is not None and param in named.params:
                body_param = None
                if fo.lang == "java":       # RequestEntity.post(uri)....body(body): the body parameter
                    bm = re.search(r"\.body\(\s*(\w+)\s*\)", fo.code[r["pos"]:r["pos"] + 400])
                    if bm and bm.group(1) in named.params:
                        body_param = named.params.index(bm.group(1))
                mexpr = r.get("method_expr") or ""
                wrappers[named.name] = {"url": named.params.index(param), "method": call["method"], "def": named,
                                        "body": body_param,
                                        "method_param": named.params.index(mexpr) if mexpr in named.params else None}
                continue
            if r.get("go_wrapper_only"):
                continue        # a direct Go call is the inventory's (outbound rules)
            call["inventory"] = (fo.path, fo.line_of(r["pos"])) in have
            self.http.append(call)
        done: set[int] = set()
        for _ in range(4):      # calls to a function that passes its URL parameter on to a client; a wrapper of a wrapper
            todo = [(name, w) for name, w in wrappers.items() if w["def"].id not in done]
            if not todo:
                break
            for name, w in todo:
                done.add(w["def"].id)
                for d in self.ix.defs:
                    if d.id == w["def"].id:
                        continue
                    fo = self.ix.files[d.file]
                    for recv, cname, pos in self.ix.calls(d):
                        if cname != name or w["def"] not in self.ix.targets(d, recv, cname):
                            continue
                        if self.ix.def_at(d.file, fo.line_of(pos)) is not d:
                            continue
                        args = outbound._args(fo.code, fo.code.find("(", pos) + 1)
                        if len(args) <= w["url"]:
                            continue
                        method, mparam = w["method"], None
                        if w.get("method_param") is not None and len(args) > w["method_param"]:
                            method, mparam = _method_arg(args[w["method_param"]], w["method"])
                        call = self._url_call(fo, d, args[w["url"]], method, pos)
                        if call is None:
                            continue
                        named = self.ix.def_at(fo.path, fo.line_of(pos), named=True)
                        if call.get("param") is not None:       # this caller passes its own parameter on: a wrapper too
                            if named is not None and call["param"] in named.params and named.name not in wrappers:
                                wrappers[named.name] = {"url": named.params.index(call["param"]), "method": method, "def": named,
                                                        "body": None,
                                                        "method_param": named.params.index(mparam) if mparam in (named.params or []) else None}
                            continue
                        if w["body"] is not None and len(args) > w["body"]:
                            call["sends"] = self._sends(fo, d, args[w["body"]])
                        call["via"] = name
                        call["inventory"] = (fo.path, call["line"]) in have
                        self.http.append(call)

    def _read_call(self, fo, d: Def, args: list[str], method: str, pos: int) -> dict | None:
        first = args[0].strip()
        opts = None
        if first.startswith("{"):
            opts = first
        elif re.fullmatch(r"[A-Za-z_$][\w$]*", first):
            m = None
            for m in re.finditer(rf"(?<![\w$.]){re.escape(first)}\s*=\s*\{{", fo.code[:pos]):
                pass
            if m and m.start() >= self._outer(d).start:
                close = match_close(fo.bare, m.end() - 1, "{", "}")
                opts = fo.code[m.end() - 1:close + 1] if close > 0 else None
        if opts is not None:
            kv = outbound._args(opts, 1, "}")
            url = outbound._key(kv, ["uri", "url"])
            if url is None:
                return None
            meth = outbound._key(kv, ["method", "type"])
            got = self._url_call(fo, d, url, (_lit(meth or "") or method or "GET").upper(), pos)
            body = next((v for v in (outbound._key(kv, [k]) for k in ("body", "json", "data", "form"))
                         if v and v.strip() not in ("true", "false")), None)
            if got is not None and body and body.strip() not in ("true", "false"):
                got["sends"] = self._sends(fo, d, body)
            return got
        return self._url_call(fo, d, first, method or "GET", pos)

    def _outer(self, d: Def) -> Def:
        """The function a line's code runs in, closures included; a module wrapper (`(function () {...}())` holding
        most of the file) is not one."""
        ch = self.ix.chain(d.file, d.line)
        fo = self.ix.files[d.file]
        while len(ch) > 1 and not ch[-1].name and ch[-1].end - ch[-1].start > 0.8 * len(fo.bare):
            ch = ch[:-1]
        return ch[-1] if ch else d

    def _url_call(self, fo, d: Def, expr: str, method: str, pos: int) -> dict | None:
        """A call's URL: {method, host_hint, path} when it reads as one; or what it comes from: a parameter (a wrapper), a
        request field, the incoming request's own path (a proxy), a link in another call's response."""
        expr = expr.strip()
        line = fo.line_of(pos)
        base = {"method": method or "ANY", "file": fo.path, "line": line, "expr": expr[:120], "lang": fo.lang}
        outer = self._outer(d)
        if re.fullmatch(r"[A-Za-z_$][\w$]*", expr):
            named = self.ix.def_at(fo.path, line, named=True)
            if named and expr in named.params and not self._assigned(fo, outer, expr, pos)[0]:
                return {**base, "param": expr}
        tail = re.fullmatch(r"[\w$.]+\s*\+\s*([A-Za-z_$][\w$]*)", expr)       # `c.baseURL + path`: the path is the parameter
        if tail and fo.lang == "go":
            named = self.ix.def_at(fo.path, line, named=True)
            if named and tail.group(1) in named.params and not self._assigned(fo, outer, tail.group(1), pos)[0]:
                return {**base, "param": tail.group(1)}
        if fo.lang == "go":     # `u := c.base + path + "?q=" + x`: the one parameter after the base is the path
            named = self.ix.def_at(fo.path, line, named=True)
            val = self._assigned(fo, outer, expr, pos)[0] if re.fullmatch(r"[A-Za-z_]\w*", expr) else expr
            terms = outbound._split_plus(val or "")
            ps = [i for i, t in enumerate(terms) if named and t in named.params and not self._assigned(fo, outer, t, pos)[0]]
            if named and len(terms) > 2 and len(ps) == 1 and ps[0] == 1 and re.fullmatch(r"[\w.]+", terms[0]):
                return {**base, "param": terms[1]}
        url = self.resolve(fo, outer, expr, pos)
        if url is None:
            return None
        return {**base, **url}

    def _assigned(self, fo, d: Def, var: str, pos: int) -> tuple[str | None, int]:
        """The last value given to `var` before `pos` in the function, and where."""
        m = None
        for m in re.finditer(rf"(?<![\w$.]){re.escape(var)}\s*:?=(?!=)\s*([^;\n]+)", fo.code[d.start:pos]):     # Go `u := ...` too
            pass
        return (m.group(1).strip().rstrip(",;"), d.start + m.start()) if m else (None, pos)

    def resolve(self, fo, d: Def, expr: str, pos: int, depth: int = 0) -> dict | None:
        expr = expr.strip()
        if depth > 4 or not expr:
            return None
        if re.search(r"\breq(?:uest)?\.(?:url|originalUrl|path|baseUrl)\b", expr):
            pre = self.resolve(fo, d, re.split(r"\s*\+\s*(?=req)", expr)[0], pos, depth + 1) if "+" in expr else None
            return {"host_hint": (pre or {}).get("host_hint", ""), "path": (pre or {}).get("path", ""), "proxy": True}
        f = re.fullmatch(r"(?:req\.body|request\.body)\.(\w+)", expr) or re.fullmatch(r"(\w+)\.(\w+)", expr)
        if f and f.re.pattern.startswith("(?:req"):
            return {"from_field": f.group(1), "host_hint": "", "path": ""}
        if f:
            named = self.ix.def_at(fo.path, fo.line_of(pos), named=True)
            if named and f.group(1) in named.params:
                k = named.params.index(f.group(1))
                head = fo.code[max(0, named.start - 400):named.start]
                if re.search(rf"@RequestBody\s+[\w.<>]+\s+{re.escape(f.group(1))}\b", head) or named.ptypes[k] in self.types:
                    return {"from_field": f.group(2), "host_hint": "", "path": "", "body_type": named.ptypes[k]}
        g = re.fullmatch(r"([A-Za-z_]\w*)\.(get\w+)\(\s*\)", expr)          # a getter that builds the URL
        if g:
            for t in self.defs_named(g.group(2)):
                body = self.ix.files[t.file].code[t.start:t.end]
                r = re.search(r"\breturn\b([^;]+);", body)
                if not r:
                    continue
                lits = re.findall(r'"([^"]*)"', r.group(1))
                path = next((x for x in lits if x.startswith("/")), "")
                host = next((x for x in lits if re.fullmatch(r"[A-Za-z][\w\-]*", x)), "")
                if path:
                    return {"host_hint": host, "path": re.sub(r"\{[^{}]*\}", "{}", path), "getter": at(t.file, t.line)}
        if re.fullmatch(r"[A-Za-z_$][\w$]*", expr):
            val, where = self._assigned(fo, d, expr, pos)
            if val:
                link = self._link_source(fo, d, val, where)
                if link:
                    return link
                return self.resolve(fo, d, val, where, depth + 1)
        link = self._link_source(fo, d, expr, pos)
        if link:
            return link
        text = re.sub(r"\butil\.format\s*\(", "String.format(", expr)
        for m in list(re.finditer(r"(?<![\w$])([A-Za-z_$][\w$]*)\.([A-Za-z_$][\w$]*)(?![\w$(])", text)):
            v = self.prop(fo, m.group(1), m.group(2))
            if v:
                v = re.sub(r"\butil\.format\s*\(", "String.format(", v)
                text = text.replace(m.group(0), v if len(outbound._split_plus(v)) == 1 else "(" + v + ")", 1)
        terms = outbound._split_plus(_unparen(text))
        if len(terms) > 1 and any(t.startswith("(") for t in terms):     # a base URL that is itself a sum
            terms = [x for t in terms for x in outbound._split_plus(_unparen(t))]
        parts = []
        for t in terms:      # term by term: a format call followed by `+ "..."` is not one format call
            got = outbound._parts(_unparen(t), fo.code, pos)
            parts += got if got is not None else [("var", "")]
        if not parts:
            return None
        got = outbound._url(parts)
        if got is None:
            return None
        hint, path = got
        if not path or not re.search(r"/[^/{}]+", path):
            if not any(k == "lit" and v.strip() for k, v in parts) and not any(rx.search(expr) for rx in outbound.ENV[:-1]):
                return None     # a name nothing in the code gives a value: not a URL that can be read
            return {"host_hint": hint, "path": path, "no_constant_path": True}
        return {"host_hint": hint, "path": path}

    def _link_source(self, fo, d: Def, expr: str, pos: int) -> dict | None:
        """A URL read from a link in the body of another call's response (`body._links.x.href`): that call."""
        if not re.search(r"(?:_links|links)\s*\.\s*[\w\[\]0-9.]*\s*\.?\s*href\b|\.href\b", expr):
            return None
        line = fo.line_of(pos)
        before = [c for c in self.http if c["file"] == fo.path and c["line"] < line and d.start <= fo.pos_of(c["line"]) <= d.end]
        if before:      # the nearest call above: the value is read in its response callback
            c = max(before, key=lambda c: c["line"])
            return {"host_hint": c.get("host_hint", ""), "path": "", "from_response": f"{c['file']}:{c['line']}",
                    "from_response_path": c.get("path", "")}
        return {"host_hint": "", "path": "", "from_response": "?"}

    def prop(self, fo, obj: str, prop: str) -> str | None:
        """`obj.prop` where obj is a required module (or a name used as one): the expression its object gives `prop`."""
        files = []
        if obj in fo.modules:
            want = os.path.normpath(os.path.join(os.path.dirname(fo.path), fo.modules[obj]))
            files = [f for f in self.ix.files if os.path.splitext(f)[0] in (want, os.path.join(want, "index"))]
        else:
            return None
        for f in files:
            m = re.search(rf"(?m)^\s*{re.escape(prop)}\s*:\s*(.+?)\s*,?\s*$", self.ix.files[f].code)
            if m:
                return m.group(1).rstrip(",")
        return None

    def _sends(self, fo, d: Def, expr: str) -> dict:
        """Fields a call sends: an object literal's keys, a variable's object literal, a class's fields; or `passes`."""
        expr = expr.strip()
        if expr.startswith("{"):
            keys = [k.strip().strip("'\"") for k in re.findall(r"""(?:^|,)\s*['"]?([\w$]+)['"]?\s*:""", expr[1:-1])]
            where = fo.code.find(expr[:30], d.start)
            return {"fields": keys, "at": at(fo.path, fo.line_of(where if where >= 0 else d.start))}
        if re.fullmatch(r"(?:req|request)\.body", expr):
            return {"passes": "request body", "fields": []}
        if re.fullmatch(r"[A-Za-z_$][\w$]*", expr):
            outer = self._outer(d)
            m = None
            for m in re.finditer(rf"(?<![\w$.]){re.escape(expr)}\s*=\s*\{{", fo.code[outer.start:outer.end]):
                pass
            if m:
                start = outer.start + m.end() - 1
                close = match_close(fo.bare, start, "{", "}")
                kv = outbound._args(fo.code[start:close + 1], 1, "}")
                values = {}
                for a in kv:
                    k = re.match(r"""^['"]?([\w$]+)['"]?\s*:\s*(.+)$""", a, re.S)
                    if k:
                        values[k.group(1)] = k.group(2).strip()
                for a in re.finditer(rf"(?<![\w$]){re.escape(expr)}\s*\.\s*(\w+)\s*=(?!=)\s*([^;\n]+)", fo.code[outer.start:outer.end]):
                    values[a.group(1)] = a.group(2).strip()      # `order.address = ...` set later in the same function
                urls = {}
                for k, v in values.items():
                    if v in ("null", "undefined", "None"):
                        continue
                    got = self.resolve(fo, outer, v, outer.start + (m.start() if m else 0) + 1)
                    if got and (got.get("path") or got.get("host_hint") or got.get("from_response")):
                        urls[k] = {x: got[x] for x in ("host_hint", "path", "from_response") if got.get(x)}
                out = {"fields": list(values), "at": at(fo.path, fo.line_of(start))}
                if urls:
                    out["values"] = urls
                return out
            t = self.type_of(d, expr) or self.type_of(outer, expr)
            if t in self.types:
                ti = self.ty(t, fo.path)
                return {"fields": ti["fields"], "type": t, "at": ti["at"]}
        t = self.type_of(d, expr)
        if t in self.types:
            ti = self.ty(t, fo.path)
            return {"fields": ti["fields"], "type": t, "at": ti["at"]}
        return {"fields": [], "unknown": expr[:60]}

    def ty(self, name: str, file: str) -> dict:
        """The class or struct `name` as `file` sees it: the one it imports, else one in its directory, else the first."""
        cands = self.all_types.get(name) or [self.types[name]]
        if len(cands) > 1 and file in self.ix.files:
            code = self.ix.files[file].code
            imp = re.search(rf"^\s*import\s+([\w.]+)\.{re.escape(name)}\s*;", code, re.M)
            if imp:
                want = imp.group(1).replace(".", "/") + "/" + name
                got = [c for c in cands if c["at"].rpartition(":")[0].endswith(want + ".java")]
                if got:
                    return got[0]
            here = [c for c in cands if os.path.dirname(c["at"].rpartition(":")[0]) == os.path.dirname(file)]
            if here:
                return here[0]
        return cands[0]

    # -- what a handler reads ------------------------------------------------------------------------------------------
    def accepts(self, start: Def | None, route: dict | None = None) -> dict:
        """Fields an entry point's handler takes from the request body: the body's class or decoded struct (`accepts`)
        and the names its code reads (`uses`)."""
        out: dict = {}
        if route and route.get("body_type") in self.types:
            t = route["body_type"]
            return {"accepts": self.types[t]["fields"], "type": t, "at": self.types[t]["at"]}
        if route and route.get("args") and "(" in route["args"][0]:      # go-kit: NewServer(endpoint, decode, encode)
            inner = outbound._args(route["args"][0], route["args"][0].find("(") + 1) if "(" in route["args"][0] else []
            for dec in (a.strip() for a in inner if re.fullmatch(r"\s*[A-Za-z_]\w*\s*", a)):     # the request decoder
                for t in self.defs_named(dec):
                    body = self.ix.files[t.file].code[t.start:t.end]
                    m = re.search(r"(?:Decode|Unmarshal)\([^)]*?&(\w+)\)", body)
                    if m:
                        typ = self.ix.var_type(t, m.group(1))
                        if typ in self.types:
                            return {"accepts": self.types[typ]["fields"], "type": typ, "at": self.types[typ]["at"]}
            return out
        if start is None:
            return out
        fo = self.ix.files[start.file]
        head = fo.code[max(0, start.start - 600):start.start]
        m = re.search(r"@RequestBody\s+(?:final\s+)?([\w.]+)\s+(\w+)\s*[,)]", head)
        if m and m.group(1).split(".")[-1] in self.types:
            t = m.group(1).split(".")[-1]
            ti = self.ty(t, fo.path)
            out = {"accepts": ti["fields"], "type": t, "at": ti["at"]}
            uses = self._uses(fo, start, m.group(2), ti["fields"])
            if uses is not None:
                out["uses"] = uses
            return out
        if start.ptypes and start.ptypes[0] in self.types and start.name in ("handleMessage", "onMessage", "receive", "consume", "handle"):
            t = start.ptypes[0]
            ti = self.ty(t, fo.path)
            out = {"accepts": ti["fields"], "type": t, "at": ti["at"]}
            uses = self._uses(fo, start, start.params[0], ti["fields"])
            if uses is not None:
                out["uses"] = uses
            return out
        if fo.lang == "js":
            body = fo.code[start.start:start.end]
            keys = sorted(set(re.findall(r"\breq\.body\.(\w+)", body)))
            whole = re.search(r"\breq\.body\b(?!\.)", body)
            if keys or whole:
                out = {"uses": keys, "at": at(fo.path, start.line)}
                if whole:
                    out["passes"] = "request body"
        return out

    def _uses(self, fo, d: Def, var: str, fields: list[str]) -> list[str] | None:
        """Fields of `var` the handler reads (`var.x`, `var.getX()`); None when it passes the whole object on."""
        body = fo.code[d.start:d.end]
        got = set()
        for m in re.finditer(rf"\b{re.escape(var)}\s*\.\s*(\w+)(\s*\()?", body):
            n = m.group(1)
            if m.group(2) and re.match(r"(?:get|is)([A-Z]\w*)", n):
                n = _decap(re.match(r"(?:get|is)(\w+)", n).group(1))
            elif m.group(2):
                n = n if n in fields else ""
            if n in fields:
                got.add(n)
        passed = re.search(rf"[(,]\s*{re.escape(var)}\s*[,)]", body) or re.search(rf"(?:return|=)\s*{re.escape(var)}\s*;", body)
        if passed:
            return None
        return sorted(got)


def _method_arg(expr: str, default: str) -> tuple[str, str | None]:
    """(method, parameter name) of a wrapper's method argument: `http.MethodDelete`, `"GET"`, or a parameter passed on."""
    e = expr.strip()
    m = re.fullmatch(r'''http\.Method(\w+)|["'](\w+)["']''', e)
    if m:
        return (m.group(1) or m.group(2)).upper(), None
    return default, (e if re.fullmatch(r"[A-Za-z_]\w*", e) else None)


def _unparen(t: str) -> str:
    t = t.strip()
    while t.startswith("(") and t.endswith(")") and match_close(t, 0) == len(t) - 1:
        t = t[1:-1].strip()
    return t


# -- into the map ------------------------------------------------------------------------------------------------------

def queue_id(name: str) -> str:
    """A queue or topic is one store whichever repository names it: `store:queue/<name>`."""
    return f"store:queue/{name}"


def apply(m: Map, inv: dict, rp: Repo) -> dict:
    """Add the readers' entry points, stores and links to the map; attribute each read, write, send and call to the
    entry points whose handler reaches it. Returns counts."""
    from . import base
    ix = rp.ix
    counts: dict = defaultdict(int)
    starts: dict[str, list[Def]] = {}
    routes_of: dict[str, dict] = {}
    for e in inv.get("entry_points") or []:
        if e["kind"] in ("test", "main"):
            continue
        eid = base.entry_id(m, e)
        if eid not in m.things:
            continue
        sym = re.split(r"[.)]", e.get("symbol") or "")[-1].strip()
        d = ix.def_near(e["file"], e["line"], sym) if sym else ix.def_near(e["file"], e["line"], span=1)
        if d is None and sym:
            d = ix.def_near(e["file"], e["line"])
        if d is not None:
            starts.setdefault(eid, []).append(d)
    for k, r in enumerate(rp.routes):
        name = f"{r['method']} {r['path']}"
        eid = m.id("entry", name)
        if eid in m.things:
            continue        # a handler the code declares for the same route wins over the one a framework serves
        trig = {"route": name, "at": at(r["file"], r["line"])}
        if r.get("prefix"):
            trig["prefix"] = True
        if r.get("served_by"):
            trig["served_by"] = r["served_by"]
        m.add({"id": eid, "type": "entry", "kind": "endpoint", "name": name, "trigger": trig, "reads": [], "effects": [],
               "logic": [], "at": at(r["file"], r["line"]), "found": "parsed"})
        counts["routes"] += 1
        routes_of[eid] = r
        if r.get("op"):
            _store_link(m, eid, r["op"]["store"], r["op"]["kind"], "write" if r["op"]["how"] != "read" else "read",
                        r["op"]["how"], at(r["file"], r["line"]), [])
            counts["route_ops"] += 1
        elif r.get("span"):
            fo = ix.files[r["file"]]
            syn = Def(-10 - k, "", r["file"], r["span"][0], r["span"][1], r["line"], fo.line_of(r["span"][1]))
            starts.setdefault(eid, []).append(syn)
    for c in rp.consumers:
        if c.get("attach"):     # a handler the inventory already knows as an entry point reads the queue or event
            near = sorted((int(e["at"].rpartition(":")[2]), e["id"]) for e in m.of_type("entry")
                          if (e.get("at") or "").rpartition(":")[0] == c["file"] and e["at"].rpartition(":")[2].isdigit()
                          and c["line"] <= int(e["at"].rpartition(":")[2]) <= c["line"] + 12)
            known = [m.things[near[0][1]]] if near else []
            if known:
                for e in known:
                    _store_link(m, e["id"], c["topic"], "queue", "read", "consume", at(c["file"], c["line"]), [])
                    m.things[e["id"]].setdefault("trigger", {})["topic"] = c["topic"]
                counts["consumers_known"] += 1
                continue
        eid = m.id("entry", f"consumer:{c['topic']}")
        m.add({"id": eid, "type": "entry", "kind": "consumer", "name": c["topic"],
               "trigger": {"topic": c["topic"], "at": at(c["file"], c["line"])}, "reads": [], "effects": [], "logic": [],
               "at": at(c["file"], c["line"]), "found": "parsed",
               **({"handler": at(c["handler"].file, c["handler"].line)} if c.get("handler") else {})})
        _store_link(m, eid, c["topic"], "queue", "read", "consume", at(c["file"], c["line"]), [])
        if c.get("handler"):
            starts.setdefault(eid, []).append(c["handler"])
        counts["consumers"] += 1
    for eid, ds in starts.items():      # what each entry point's handler takes from the request
        got = rp.accepts(ds[0] if ds and ds[0].id >= 0 else None, routes_of.get(eid))
        if got:
            m.things[eid]["body"] = got
    for eid, r in routes_of.items():
        if r.get("body_type") and "body" not in m.things[eid]:
            got = rp.accepts(None, r)
            if got:
                m.things[eid]["body"] = got
    new_entries = set(routes_of) | {m.id("entry", f"consumer:{c['topic']}") for c in rp.consumers}
    orphans = [s for s in base.app_sites(inv) if s.get("tables") and not any(o.get("kind") != "test" for o in s.get("origins") or [])]
    if not (rp.ops or rp.publishes or rp.http or (orphans and new_entries & set(starts))):
        return dict(counts)
    walks = {eid: ix.walk(ds) for eid, ds in starts.items()}

    def reached(file: str, line: int) -> list[tuple[str, list[str]]]:
        out = []
        for eid, par in walks.items():
            did = ix.reached_by(par, file, line)
            if did is not None:
                out.append((eid, [_dname(d) for d in ix.path(par, did) if d.name]))
        return out

    # statements the inventory read but traced to no entry point: the entry points only these readers know (a route
    # registered through a framework the inventory does not read) that reach them
    for s in orphans:
        froms = [(eid, via) for eid, via in reached(s["file"], s["line"]) if eid in new_entries]
        if not froms:
            continue
        writes = {re.sub(r'["`\[\]]', "", w).split(".")[-1].lower() for w in s.get("writes") or []}
        for t in s["tables"]:
            if not re.fullmatch(r"[\w.\"`$]+", t):
                continue
            name = re.sub(r'["`\[\]]', "", t).split(".")[-1]
            for eid, via in froms:
                _store_link(m, eid, name, "table", "write" if name.lower() in writes else "read", s.get("statement") or "",
                            base.site_at(s), via)
        counts["inventory_sites"] += 1
    for op in rp.ops:
        where = at(op["file"], op["line"])
        for eid, via in reached(op["file"], op["line"]) or [(_unit_of(m, ix, op["file"], op["line"]), [])]:
            _store_link(m, eid, op["store"], op["kind"], op["op"], op["how"], where, via, op.get("defined"))
        counts["ops"] += 1
    for p in rp.publishes:
        where = at(p["file"], p["line"])
        for eid, via in reached(p["file"], p["line"]) or [(_unit_of(m, ix, p["file"], p["line"]), [])]:
            _store_link(m, eid, p["topic"], "queue", "write", "publish", where, via)
            if p.get("sends") in rp.types:
                t = rp.ty(p["sends"], p["file"])
                for l in m.links:
                    if l["from"] == eid and l["to"] == queue_id(p["topic"]) and l["at"] == where:
                        l["sends"] = {"fields": t["fields"], "type": p["sends"], "at": t["at"]}
        counts["publishes"] += 1
    for c in rp.http:
        where = at(c["file"], c["line"])
        host = c.get("host_hint") or ""
        if c.get("inventory"):       # the inventory read this call too: keep the reading that knows more
            if not (host or c.get("proxy") or c.get("from_field") or c.get("from_response") or c.get("sends")):
                continue
            m.links = [l for l in m.links if not (l["type"] == "calls" and l["at"] == where)]
            m._link_keys = {(l["type"], l["from"], l["to"], l.get("at")) for l in m.links}
        xid = m.id("external", (host or c.get("path") or c.get("from_field") or "?").strip("/") or "?")
        m.add({"id": xid, "type": "external", "name": host or c.get("path") or "", "seen_as": ["http"], "connected": False,
               "at": where, "found": "parsed"})
        call = {k: c[k] for k in ("method", "host_hint", "path", "proxy", "from_field", "from_response", "from_response_path",
                                  "no_constant_path", "via", "getter", "body_type") if c.get(k) not in (None, "")}
        for eid, via in reached(c["file"], c["line"]) or [(_unit_of(m, ix, c["file"], c["line"]), [])]:
            link = {"type": "calls", "from": eid, "to": xid, "op": f"{c['method']} {host}{c.get('path') or ''}".strip(),
                    "at": where, "found": "parsed", "call": call}
            if c.get("sends"):
                link["sends"] = c["sends"]
            if via[1:-1]:
                link["via"] = via[1:]
            m.link(link)
            th = m.things[eid]
            if th["type"] == "entry" and {"calls": xid} not in th["effects"]:
                th["effects"].append({"calls": xid})
        counts["http"] += 1
    return dict(counts)


def _dname(d: Def) -> str:
    return f"{d.owner}.{d.name}" if d.owner and "$anon" not in d.owner else d.name


def _unit_of(m: Map, ix: Index, file: str, line: int) -> str:
    d = ix.def_at(file, line, named=True)
    name = _dname(d) if d else "?"
    uid = m.id("unit", f"{file}#{name}")
    m.add({"id": uid, "type": "unit", "kind": "function", "name": name, "at": at(file, d.line if d else line), "found": "parsed"})
    return uid


def _store_link(m: Map, fid: str, store: str, kind: str, op: str, how: str, where: str, via: list[str],
                defined: str | None = None) -> None:
    from . import base
    sid = queue_id(store) if kind == "queue" else base.store_id(m, store)
    if sid not in m.things:
        m.add({"id": sid, "type": "store", "kind": kind, "name": store, "columns": [], "at": defined or "", "filled_by": [],
               "found": "parsed", **({} if defined or kind == "queue" else {"unknown": ["definition"]})})
    elif kind == "collection" and m.things[sid].get("kind") == "table" and not m.things[sid].get("columns"):
        m.things[sid]["kind"] = kind
    link = {"type": "writes" if op == "write" else "reads", "from": fid, "to": sid, "at": where, "found": "parsed"}
    if op == "write":
        link["how"] = how
    if via[1:-1]:
        link["via"] = via[1:]
    m.link(link)
    th = m.things[fid]
    if th["type"] == "entry":
        if op == "write":
            if {"writes": sid} not in th["effects"]:
                th["effects"].append({"writes": sid})
        elif sid not in th["reads"]:
            th["reads"].append(sid)
    if op == "write":
        fb = {"by": fid, "how_often": base.how_often(th if th["type"] == "entry" else None), "how": how, "at": where}
        if fb not in m.things[sid]["filled_by"]:
            m.things[sid]["filled_by"].append(fb)
