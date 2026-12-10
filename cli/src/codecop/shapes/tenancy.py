"""Tenancy: the column every statement on a table must filter by (an account: tenant, organization, workspace, household;
or the owner where each user's rows are their own), proposed from the code and confirmed by the repository's owner
through a check; after that, a statement that leaves it out, shown in the sandbox with two accounts.

Before an answer nothing here is a finding: one question per proposed column ("Must every read of these tables filter by
`org_id`?"), carrying the reads that do, the optional scopes seen inside an account, the paths proposed as reading
across accounts on purpose (jobs, scripts, migrations, admin routes, a staff or role branch, time or status sweeps), and
the statements that would break the rule. The answer is a `decision` learning whose value holds the rule
(learnings.tenancy_rules); a rejected column is never asked again.

After a confirmed rule, three forms, none on a set-aside path, none filtered through a parent row (a column naming a
table that itself carries the account column):
  lacks     a read, update or delete of a must-filter table without the column (a write by id counts only in a
            function that holds the account value: a read by id is usually followed by an ownership test)
  subset    a lookup by the other columns of a unique key that includes the column
  key       a unique key without the column, holding a value copied from a parent whose own key is per account (two
            accounts whose parents share a name share one row)
Measured on the sandbox's rows: the statement bound with the values a request of account A gives (another account's
row, or a shared name), rows of other accounts counted; then with the column added: 0, and account A's own lookups
return the same rows. Words: "another account's rows", never more.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import done, site_plan

NO_SANDBOX = False
TENANT = re.compile(r"^(tenant|org|organization|organisation|workspace|team|account|company|household|project|store|shop|"
                    r"school|clinic|business|guild|brand|merchant|restaurant|agency|firm|family|club|community|league)$")
OWNER = re.compile(r"^(user|owner|author|creator|created_by|member|customer|profile|employee|student|patient|player|"
                   r"client|subscriber|account_holder|app_user|appuser)$")
FK_SUFFIX = re.compile(r"_?(id|key|uuid|pk)$")
IDENTITY = re.compile(r"(token|hash|secret|credential|session_key|otp|nonce|external|provider|email|username|handle|slug|"
                      r"invite|magic|stripe|webhook|phone|sso|oidc|passkey|api_key|code|endpoint|avatar|filename|url|vin)", re.I)
SWEEP = re.compile(r"(_at|(created|updated|deleted|expire[sd]?|sent|seen|scheduled|started|finished)_?at|date|time|timestamp|status|"
                   r"state|enabled|active|^is_\w+|^is(active|deleted|archived|blocked|enabled|read|system|offboarded)|deleted\w*|"
                   r"expires?\w*|cutoff|type|kind)$")
ADMIN_PATH = re.compile(r"(^|/|[-_.])(admin|internal|ops|operator|superadmin|backoffice|staff|support)(/|$|[-_.])", re.I)
JOB_SYMBOL = re.compile(r"^(recover|resume|sweep|clean_?up|purge|expire|backfill|reconcile|retry|requeue|reap|prune|rotate|cron)|"
                        r"(_job|Job|_worker|Worker|_cron|Cron|_sweep|Sweep)$")
POLICY = re.compile(r"CREATE\s+POLICY\s+(?:\"[^\"]+\"|\S+)\s+ON\s+(?:\w+\.)?\"?(\w+)\"?(.*?);", re.I | re.S)
POLICY_TEMPLATE = re.compile(r"CREATE\s+POLICY\s+(?:\"[^\"]+\"|\S+)\s+ON\s+(\w*)(?:\{\w+\}|%s|\$\{\w+\})(.*?)(?:;|\"\"\"|'''|`)", re.I | re.S)
PUBLIC_ROUTE = re.compile(r"/(public|webhooks?|marketplace|embed|widget)(/|$)", re.I)
JOB_PATH = re.compile(r"(^|/|[-_.])(cron|jobs?|workers?|queues?|tasks?|scheduler|scripts?|seeds?|seeders?|management|commands|"
                      r"maintenance|migrat\w*|backfill)(/|$|[-_.])", re.I)
ROLE_CHECK = re.compile(r"is_staff|is_superuser|isSuperAdmin|isAdmin|is_admin|requireAdmin|require_admin|admin_required|"
                        r"staff_member_required|superuser_required|role\s*(?:===?|!==?|in)\s*\[?['\"](?:super_?)?admin|"
                        r"Role\.(?:SUPER_?)?ADMIN|hasRole\(\s*['\"](?:super_?)?admin", re.I)
REQUEST = re.compile(r"\breq\.|\brequest\.(?:GET|POST|data|query_params|args|form|json|body|params|query|path_params)\b|"
                     r"\.body\b|\.params\b|\.query\b|searchParams|formData|\bctx\.(?:params|request)|"
                     r"\bevent\.(?:body|pathParameters|queryStringParameters)")
SAYS_ACROSS = re.compile(r"(#|//|/?\*).*\b(platform[- ]wide|platform[- ]level|across (all )?(organi[sz]ations|tenants|accounts|"
                         r"workspaces|orgs)|cross[- ](tenant|org\w*|account|workspace)|spans? (all )?(organi[sz]ations|tenants|accounts|"
                         r"workspaces)|every (organi[sz]ation|tenant|account|workspace))", re.I)
ASIDE_ROLES = {"job": "jobs", "script": "scripts", "migration": "migrations", "tooling": "tooling", "test": "tests"}
SETTINGS = {"tenancy_min_reads": 3, "tenancy_min_share": 0.6, "tenancy_lookups": 50, "tenancy_role_lines": 8}


def _snake(name: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or "")).lower()


def _stem(col: str) -> str:
    return FK_SUFFIX.sub("", _snake(col)).strip("_")


def account_kind(col: str, ctype: str = "") -> str:
    """'tenant' | 'owner' | '' for a column: a reference (…_id, …Key, a foreign key or an ObjectId) named like an account."""
    snake = _snake(col)
    if not (FK_SUFFIX.search(snake) or re.search(r"foreign|objectid|uuid", ctype or "", re.I)):
        return ""
    stem = _stem(col)
    if TENANT.match(stem):
        return "tenant"
    if OWNER.match(stem):
        return "owner"
    return ""


def _table_word(table: str) -> str:
    w = re.split(r"[_.]", str(table or "").lower())[-1]
    return w[:-3] + "y" if w.endswith("ies") else w[:-1] if w.endswith("s") and not w.endswith("ss") else w


def _names(table: str, word: str) -> bool:
    """The table is the one a reference's word names: `invoice` -> invoices, `profile` -> billing_profile."""
    w = _table_word(table)
    return bool(word) and (w == word or (len(word) >= 4 and w.endswith(word)))


# --------------------------------------------------------------------------- reading statements

NAMEY = re.compile(r"(^|_)(name|title|label|nickname|display_name)$")


def _mongo_marks(site: dict) -> dict[str, str]:
    """field -> the run-time value text a MongoDB filter compares it with (top level)."""
    try:
        filt = _mongo_filter(json.loads(site.get("sql") or ""))
    except ValueError:
        return {}
    return {k.lower(): v for k, v in (filt.items() if isinstance(filt, dict) else []) if isinstance(v, str) and v.startswith("«")}


REF_VALUE = re.compile(r"(^|[._])(id|ids|pk|key|uuid)$|[a-z]Ids?$", re.I)


def _value_name(node, holes: list[str]) -> str:
    """The name a compared value is held under: a parameter's (`:user_id`), or the last part of a run-time value (`«user.id»`)."""
    from sqlglot import exp
    name = node.name if isinstance(node, (exp.Placeholder, exp.Parameter, exp.Column)) else ""
    m = re.fullmatch(r"__qp(\d+)__", name or "")
    if m:
        text = holes[int(m.group(1))] if int(m.group(1)) < len(holes) else ""
        name = re.sub(r"[^\w.]", "", text.strip("«»").split("(")[0])
    return _snake(name or "").split(".")[-1] if not re.fullmatch(r"\d+", name or "") else ""


def _hole_cols(node) -> list:
    from sqlglot import exp
    from ..sqlinfo import PARAM_NAME
    return [c for c in node.find_all(exp.Column) if PARAM_NAME.match(c.name or "")]


def sql_info(site: dict) -> dict | None:
    """What one SQL statement filters: {kind, main, tables, preds{table: {col: 'eq'|'opt'|'other'}}, inserts{col: value},
    holes}. None when it does not parse."""
    from sqlglot import exp
    from ..sqlinfo import COMPARISONS, EQUALITIES, PARAM_NAME, conjuncts, parse_tree
    tree, holes = parse_tree(site.get("sql") or "", site.get("engine") or "")
    if tree is None:
        return None
    root = tree.this if isinstance(tree, exp.With) else tree
    kind = {exp.Select: "select", exp.Update: "update", exp.Delete: "delete", exp.Insert: "insert"}.get(type(root))
    if kind is None:
        return None
    tables, alias = [], {}
    for t in tree.find_all(exp.Table):
        if t.name:
            tables.append(t.name.lower())
            if t.alias:
                alias[t.alias.lower()] = t.name.lower()
            alias.setdefault(t.name.lower(), t.name.lower())
    tables = [x for x in tables if alias.get(x) == x]       # a name that is another table's alias (FOR UPDATE OF x) is not one
    tables = list(dict.fromkeys(tables))
    target = root.this if kind in ("update", "delete", "insert") else (root.args.get("from") or root.args.get("from_"))
    target = target.this if isinstance(target, (exp.From, exp.Schema)) else target
    main = target.name.lower() if isinstance(target, exp.Table) else (tables[0] if tables else "")
    preds: dict[str, dict[str, str]] = {}

    def put(table, col, how):
        cur = preds.setdefault(table, {})
        if cur.get(col) != "eq":
            cur[col] = how if cur.get(col) in (None, "other") or how == "eq" else cur[col]

    opaque = False
    refs: dict[str, set] = {}
    vals: dict[str, dict[str, list]] = {}
    wheres = [s.args.get("where") for s in tree.find_all(exp.Select)] + [root.args.get("where")] if kind != "select" else \
        [s.args.get("where") for s in tree.find_all(exp.Select)]
    joins = [j.args.get("on") for s in tree.find_all(exp.Select) for j in s.args.get("joins") or []]
    for w in [x for x in wheres + joins if x is not None]:
        for term in conjuncts(w):
            if isinstance(term, exp.Column) and PARAM_NAME.match(term.name or ""):
                text = holes[int(re.sub(r"\D", "", term.name))] if re.sub(r"\D", "", term.name).isdigit() else ""
                m = re.match(r"«optional:\s*(?:([\w\"]+)\.)?\"?(\w+)\"?\s*(=|IN\b)", text, re.I)
                if m:
                    put(alias.get((m.group(1) or "").strip('"').lower(), main), m.group(2).lower(), "opt")
                else:
                    opaque = True       # a condition built elsewhere (a variable, a helper's spread): not read here
                continue
            node = term.this if isinstance(term, exp.Not) else term
            if isinstance(node, exp.Is) and isinstance(node.this, exp.Column):
                put(alias.get((node.this.table or "").lower(), main), node.this.name.lower(), "other")
                continue
            if not isinstance(node, COMPARISONS):
                if _hole_cols(node) or node.find(exp.Placeholder) or node.find(exp.Parameter):
                    opaque = True       # a value compared in a way not read here (`@>`, a function): what it keeps is not known
                continue
            cols = [c for c in node.find_all(exp.Column) if not PARAM_NAME.match(c.name or "")]
            if not cols:
                continue
            left, right = node.this, node.args.get("expression") or node.args.get("query")
            if isinstance(node, EQUALITIES) and isinstance(left, exp.Column) and (
                    isinstance(right, (exp.Subquery, exp.Select)) or (right is not None and right.find(exp.Select))
                    or (isinstance(node, exp.In) and not node.expressions and isinstance(node.args.get("field"), exp.Column))):
                # compared with what a subquery or a named set chose (`= (SELECT id FROM chosen)`, `IN chosen`)
                put(alias.get((left.table or "").lower(), main), left.name.lower(), "eq")
                continue
            if isinstance(node, exp.EQ) and len(cols) == 2 and all(isinstance(x, exp.Column) for x in (node.this, node.expression)):
                for c in cols:      # a join: both sides take the other's filter
                    put(alias.get((c.table or "").lower(), main), c.name.lower(), "join")
                continue
            c = cols[0]
            table = alias.get((c.table or "").lower(), main)
            eq = isinstance(node, EQUALITIES) and not isinstance(term, exp.Not) and len({x.name.lower() for x in cols}) == 1
            put(table, c.name.lower(), "eq" if eq else "other")
            for v in node.find_all(exp.Placeholder, exp.Parameter, exp.Column):
                if v is not c and (not isinstance(v, exp.Column) or PARAM_NAME.match(v.name or "")):
                    m = re.fullmatch(r"__qp(\d+)__", v.name or "")
                    vals.setdefault(table, {}).setdefault(c.name.lower(), []).append(
                        holes[int(m.group(1))] if m and int(m.group(1)) < len(holes) else str(v.name or ""))
            if eq and any(REF_VALUE.search(_value_name(v, holes)) for v in node.find_all(exp.Placeholder, exp.Parameter, exp.Column)
                          if v is not c):
                refs.setdefault(table, set()).add(c.name.lower())     # compared with an id the code holds (`= :user_id`)
    inserts = {}
    if kind == "insert":
        cols = [c.name.lower() for c in (root.this.expressions if isinstance(root.this, exp.Schema) else [])]
        vals = root.find(exp.Tuple)
        if vals is not None and cols and len(vals.expressions) == len(cols):
            from ..sqlinfo import restore
            for c, v in zip(cols, vals.expressions):
                inserts[c] = restore(v.sql(), holes)
    return {"kind": kind, "main": main, "tables": tables, "preds": preds, "inserts": inserts, "opaque": opaque, "refs": refs, "vals": vals,
            "limit": bool(root.args.get("limit")) if kind == "select" else False}


def _mongo_filter(cmd: dict) -> dict:
    if "find" in cmd:
        return cmd.get("filter") or {}
    if "findAndModify" in cmd:
        return cmd.get("query") or {}
    if "update" in cmd:
        return ((cmd.get("updates") or [{}])[0] or {}).get("q") or {}
    if "delete" in cmd:
        return ((cmd.get("deletes") or [{}])[0] or {}).get("q") or {}
    if "aggregate" in cmd:
        return next((s["$match"] for s in cmd.get("pipeline") or [] if isinstance(s, dict) and "$match" in s), {})
    return cmd.get("query") or {}


def mongo_info(site: dict) -> dict | None:
    try:
        cmd = json.loads(site.get("sql") or "")
    except ValueError:
        return None
    if not isinstance(cmd, dict):
        return None
    op = next((k for k in ("find", "findAndModify", "update", "delete", "aggregate", "count", "distinct", "insert") if k in cmd), "")
    if not op or not isinstance(cmd.get(op), str):
        return None
    kind = {"find": "select", "aggregate": "select", "count": "select", "distinct": "select", "insert": "insert"}.get(op, "update" if op != "delete" else "delete")
    coll = cmd[op].lower()
    preds: dict[str, str] = {}
    filt = _mongo_filter(cmd)
    # a filter held in a variable, spread from a helper, or absent from the command: what it filters is not read here
    opaque = not isinstance(filt, dict) or (op in ("find", "count", "distinct") and not any(k in cmd for k in ("filter", "query")))
    parts = [filt] + [x for x in filt.get("$and") or [] if isinstance(x, dict)] if isinstance(filt, dict) else []
    for part in list(parts):
        for key in ("$and", "$or"):
            arms = part.get(key)
            if key in part and (not isinstance(arms, list) or any(not isinstance(a, dict) for a in arms)):
                opaque = True       # a list or a predicate built by a helper
            elif key == "$or" and arms:
                # a key every arm compares: kept whichever arm matches (organizationId as a string or an ObjectId)
                common = set.intersection(*[{k for k in a if not k.startswith(("$", "«"))} for a in arms])
                parts.append({k: arms[0][k] for k in common})
    for part in parts:
        for k, v in part.items():
            if k == "«optional»" and isinstance(v, dict):
                for k2 in v:
                    if not k2.startswith("$"):
                        preds.setdefault(k2.lower(), "opt")
                continue
            if k.startswith("«..."):
                opaque = True
            if k.startswith(("$", "«")):
                continue
            plain = not isinstance(v, dict) or set(v) <= {"$eq", "$in"}
            preds[k.lower()] = "eq" if plain else preds.get(k.lower(), "other")
    inserts = {}
    if kind == "insert":
        doc = (cmd.get("documents") or [{}])[0]
        inserts = {k.lower(): json.dumps(v) if not isinstance(v, str) else v for k, v in (doc or {}).items()} if isinstance(doc, dict) else {}
    return {"kind": kind, "main": coll, "tables": [coll], "preds": {coll: preds}, "inserts": inserts, "limit": op == "findAndModify",
            "mongo": True, "opaque": opaque and kind != "insert"}


def info_of(site: dict) -> dict | None:
    if site.get("is_test") or site.get("role") == "test" or not site.get("sql"):
        return None
    try:
        got = mongo_info(site) if site.get("engine") == "mongodb" else sql_info(site)
    except Exception:       # noqa: BLE001 -- a statement this rule cannot read says nothing
        return None
    if got is not None:
        got["text"] = site.get("sql") or ""
    return got


# --------------------------------------------------------------------------- the proposal

class Repo:
    """The statements and tables of one inventory, read once."""

    def __init__(self, inventory: dict, root=None, cfg: dict | None = None, engine: str = ""):
        self.root = Path(root) if root else None
        self.cfg = {**SETTINGS, **{k: v for k, v in (cfg or {}).items() if k in SETTINGS}}
        self.tables = {str(t.get("name") or "").lower(): t for t in inventory.get("tables") or [] if t.get("name")}
        self.sites = []
        for s in inventory.get("call_sites") or []:
            if engine and s.get("engine") and s.get("engine") != engine:
                continue        # one engine's run asks about its own statements (a scan of two engines asks once each)
            i = info_of(s)
            if i and i["main"]:
                self.sites.append((s, i))
        self._lines: dict[str, list[str]] = {}
        self._policies: list | None = None

    def columns(self, table: str) -> dict[str, str]:
        t = self.tables.get(table) or {}
        return {str(c.get("name") or "").lower(): str(c.get("type") or "") for c in t.get("columns") or []}

    def spelled(self, table: str, col: str) -> str:
        t = self.tables.get(table) or {}
        return next((str(c["name"]) for c in t.get("columns") or [] if str(c.get("name") or "").lower() == col), col)

    def pk(self, table: str) -> set[str]:
        t = self.tables.get(table) or {}
        got = {str(c).lower() for ix in t.get("indexes") or [] if ix.get("primary") for c in ix.get("columns") or []}
        return got or {str(t.get("primary_key") or ("_id" if table in self.tables and "_id" in self.columns(table) else "id")).lower()}

    def unique_keys(self, table: str) -> list[list[str]]:
        t = self.tables.get(table) or {}
        return [[str(c).lower() for c in ix.get("columns") or []] for ix in t.get("indexes") or []
                if ix.get("unique") and not ix.get("primary") and not ix.get("partial") and len(ix.get("columns") or []) >= 2]

    def parent_of(self, col: str, account: str) -> str:
        """The table a reference column names (`query_id` -> the query table) when that table carries `account`."""
        stem = _stem(col)
        if not stem or stem == _stem(account) or not FK_SUFFIX.search(_snake(col)):
            return ""
        for name in self.tables:
            if _names(name, stem.split("_")[-1].split(".")[-1]) and account in self.columns(name):
                return name
        return ""

    def policy_tables(self, col: str) -> set[str]:
        """Tables whose row policy (in the repository's SQL) compares `col` with the session's account
        (`current_setting(...)`, `auth.uid()`): the database keeps every statement to one account."""
        if self._policies is None:
            self._policies = []
            if self.root:
                skip = {"node_modules", ".git", "dist", "build", ".venv", "venv", "vendor"}
                for p in self.root.rglob("*"):
                    if p.suffix not in (".sql", ".py", ".ts", ".js", ".rb", ".go") or skip & set(p.relative_to(self.root).parts):
                        continue
                    try:
                        text = p.read_text(errors="replace") if p.stat().st_size < 2_000_000 else ""
                    except OSError:
                        continue
                    if not re.search(r"CREATE\s+POLICY", text, re.I):
                        continue
                    self._policies += [(m.group(1).lower(), m.group(2).lower()) for m in POLICY.finditer(text)]
                    # a migration that writes one policy per table from a list (`ON {table}` in a loop over names): every
                    # quoted name of the file (after the template's prefix, `billing_{table}`) stands for a table it may name
                    # (a body built from a variable, `USING ({predicate})`: the file's text is what it can say)
                    for m in POLICY_TEMPLATE.finditer(text):
                        body = text if re.search(r"\{\w+\}|%s|\$\{", m.group(2)) else m.group(2)
                        self._policies += [((m.group(1) + n).lower(), body.lower()) for n in set(re.findall(r"[\"'](\w+)[\"']", text))]
        c = re.escape(col)
        # compared with the session's setting, or with a function of none (`app_current_workspace()`, `auth.uid()`)
        return {t for t, body in self._policies
                if re.search(rf"\b{c}\b\s*(=|in)\s*\(?\s*(select\s+)?(?:(?:nullif|coalesce|cast)\s*\(\s*)*(current_setting|(\w+\.)?\w+\(\s*\))|"
                             rf"(current_setting\([^)]*\)|(\w+\.)?\w+\(\s*\))(::\w+)?\s*=\s*\b{c}\b", body.replace('"', ""))}

    def is_parent_ref(self, col: str) -> bool:
        """The column names a table that itself belongs to an account (a profile table with its own user_id):
        a parent row, not the account. A tenant (an organization with an owner) is never one."""
        if account_kind(col, "foreign") != "owner":
            return False
        word = _stem(col).split("_")[-1]
        return any(_names(n, word) and any(account_kind(c, ty) for c, ty in self.columns(n).items() if c not in self.pk(n))
                   for n in self.tables)

    def scoped(self, info: dict, table: str, col: str, loose: bool = False) -> str:
        """'direct' | 'optional' | 'parent' | 'join' | '': how a statement keeps `table` to one account. `loose`: also a
        filter on any other reference column (a session, a driver, a sender), read as a parent row the code chose."""
        mine = info["preds"].get(table) or {}
        if mine.get(col) in ("eq", "join"):
            return "direct"
        if mine.get(col) == "opt" or re.search(rf"«[^»]*\b{re.escape(col)}\b[^»]*»", info.get("text") or "", re.I):
            return "optional"       # (a condition held in a run-time part: `${org ? 'AND x.org_id = ?' : ''}`)
        if any(self.parent_of(c, col) for c, how in mine.items() if how in ("eq", "join", "opt")):
            return "parent"
        if loose and any(how == "eq" and c not in self.pk(table) and (FK_SUFFIX.search(_snake(c).split(".")[-1]) or OWNER.match(_snake(c)))
                         for c, how in mine.items()):
            return "parent"
        if loose and set((info.get("refs") or {}).get(table) or ()) - self.pk(table):
            return "parent"
        if loose and col in mine:
            return "direct"         # compared some other way (IS NULL: rows no account holds yet)
        if loose and any(o != table and any(h == "eq" and FK_SUFFIX.search(_snake(c).split(".")[-1]) for c, h in ps.items())
                         for o, ps in info["preds"].items()):
            return "parent"         # joined to a row the code chose by its id (`JOIN links l ... WHERE l.event_id = ?`)
        for other, ps in info["preds"].items():
            if other != table and (ps.get(col) in ("eq", "opt") or any(self.parent_of(c, col) for c, h in ps.items() if h in ("eq", "opt"))):
                return "join"
        return ""

    def lines(self, file: str) -> list[str]:
        if file not in self._lines:
            try:
                p = (self.root / file).resolve() if self.root else None
                self._lines[file] = p.read_text(errors="replace").splitlines() if p and self.root.resolve() in p.parents else []
            except (OSError, ValueError):
                self._lines[file] = []
        return self._lines[file]

    def params(self, site: dict) -> set[str]:
        """The parameter names of the function a statement is in, read from its definition line above it."""
        name = re.escape(str(site.get("symbol") or "").split(".")[-1])
        src = self.lines(site.get("file") or "")
        n = int(site.get("line") or 0)
        for k in range(min(n, len(src)) - 1, max(-1, n - 400), -1):
            if name and re.search(rf"\b{name}\b\s*(=\s*(async\s*)?)?\(|\bdef\s+{name}\s*\(|function\s*\*?\s*{name}\s*\(", src[k]):
                head = " ".join(src[k:k + 6])
                head = head[head.find("(", head.find(name.replace("\\", "")) if name else 0) + 1:]
                depth, out = 1, ""
                for ch in head:
                    depth += {"(": 1, ")": -1}.get(ch, 0)
                    if depth == 0:
                        break
                    out += ch
                return {m for m in re.findall(r"(?:^|[,(])\s*\*{0,2}([A-Za-z_]\w*)", out)} - {"self", "cls", "async"}
        return set()

    def holds(self, site: dict, col: str) -> bool:
        """The function serves one account: another of its statements filters by the column, or writes it, from a value
        its caller passed in (`query.user` where `query` is a parameter), not from a row it read itself."""
        given = self.params(site)
        if not given:
            return False
        for s, i in self.sites:
            if s is site or s.get("file") != site.get("file") or s.get("symbol") != site.get("symbol"):
                continue
            vals = re.findall(rf"\b{re.escape(col)}\W{{0,3}}\s*(?:=|:)\s*\"?«([^»]*)»", s.get("sql") or "", re.I) + \
                ([i["inserts"][col]] if i["inserts"].get(col) else [])
            for v in vals:
                root = re.match(r"[«\s]*([A-Za-z_]\w*)", v)
                if root and root.group(1) in given:
                    return True
        return False

    def names_account(self, site: dict, col: str) -> bool:
        """The lines above the statement name an account value of the column's kind (`orgId` for organizationId)."""
        kind, stem = account_kind(col, "foreign"), _stem(col)
        n = int(site.get("line") or 0)
        text = "\n".join(self.lines(site.get("file") or "")[max(0, n - 40):n])
        for tok in set(re.findall(r"\b[A-Za-z_]\w*?(?:Id|_id|ID)\b", text)):
            s = _stem(tok).split("_")[-1]
            if account_kind(tok, "foreign") == kind and len(s) >= 3 and (stem.startswith(s) or s.startswith(stem)):
                return True
        return False

    def aside_reason(self, site: dict, info: dict, col: str) -> str:
        """Why this statement may read across accounts on purpose ('' when nothing says so). A function that holds the
        account value is not set aside for being a job, a script or a sweep: a job that writes the account on its rows
        serves that account. An admin path or a staff branch is set aside whatever it holds."""
        routes = [o for o in site.get("origins") or [] if o.get("kind") == "http"]
        if ADMIN_PATH.search(_snake(site.get("file") or "")) or (routes and all(ADMIN_PATH.search(_snake(str(o.get("name") or ""))) for o in routes)):
            return "admin or internal paths"
        if routes and all(PUBLIC_ROUTE.search(str(o.get("name") or "")) for o in routes):
            return "public pages and webhooks"
        src = self.lines(site.get("file") or "")
        n = int(site.get("line") or 0)
        if src and n and any(ROLE_CHECK.search(x) for x in src[max(0, n - int(self.cfg["tenancy_role_lines"])):n]):
            return "a staff or role branch"
        if src and n and any(SAYS_ACROSS.search(x) for x in src[max(0, n - 40):n]):
            return "a comment says it reads across accounts"
        role = site.get("role") or ""
        if role in ("script", "migration", "tooling", "test") or re.search(r"(^|/)(scripts?|seeds?|seeders?|migrat\w*|backfill\w*)/", site.get("file") or "", re.I):
            return ASIDE_ROLES.get(role) or "scripts"
        allp = set(info["preds"].get(info["main"]) or {})
        ps = allp - self.pk(info["main"])
        if ps and ps == allp and all(SWEEP.search(_snake(c)) for c in ps):
            return "time or status sweeps"      # (a statement by id with a status guard is not a sweep)
        if self.holds(site, col):
            return ""
        if role == "job" or JOB_PATH.search(site.get("file") or "") or \
                (not routes and JOB_SYMBOL.search(str(site.get("symbol") or "").split(".")[-1])):
            return "jobs"
        if routes == [] and (site.get("origins") or []) and all(o.get("kind") in ("job", "cli", "main") for o in site["origins"]):
            return "jobs"
        return ""

    def form_of(self, site: dict, info: dict, table: str, col: str) -> str:
        """'lacks' | 'subset' | 'by_id_read' | 'by_id_write' | 'identity' for a statement that keeps no account."""
        mine = {c for c, h in (info["preds"].get(table) or {}).items() if h == "eq"}
        if any(IDENTITY.search(_snake(c)) for c in mine):
            return "identity"
        if mine & self.pk(table):
            # a write by an id the request gives, in a function that holds the account: nothing tests the row first
            given = any(REQUEST.search(v) for v in re.findall(r"«([^»]*)»", site.get("sql") or ""))
            return "by_id_write" if info["kind"] in ("update", "delete") and given and (self.holds(site, col) or self.names_account(site, col)) else \
                "by_id_read" if info["kind"] == "select" else "by_id_other"
        if self.subset_key(table, col, mine):
            return "subset"
        # a statement bound with another account's values shows something only when a request can give them, or when
        # two accounts can hold the same value (a name): values the code computes (a link from a global id) prove nothing
        given = (info.get("vals") or {}).get(table) or {}
        if info.get("mongo"):
            given = {k: [v] for k, v in _mongo_marks(site).items() if k in mine}
        if not given or any(REQUEST.search(v) for vs in given.values() for v in vs) or any(NAMEY.search(_snake(c)) for c in given):
            return "lacks"
        return "computed"

    def subset_key(self, table: str, col: str, mine: set) -> list[str]:
        return next((k for k in self.unique_keys(table) if col in k and set(k) - {col} and set(k) - {col} <= mine), [])

    def key_sites(self, table: str, col: str) -> list[dict]:
        """Unique keys of `table` without `col` whose other column is copied from a parent kept unique per account: the
        get-or-create lookup on that key (or the insert) as the site."""
        out = []
        for key in self.unique_keys(table):
            if col in key:
                continue
            for s, i in self.sites:
                if i["kind"] != "insert" or i["main"] != table:
                    continue
                for k in key:
                    m = re.fullmatch(r"\s*«?\s*([A-Za-z_]\w*)\.(\w+)\s*»?\s*", i["inserts"].get(k) or "")
                    if not m:
                        continue
                    obj, attr = m.group(1).lower(), _snake(m.group(2))
                    parent = next((n for n in self.tables if _table_word(n) == _table_word(obj) and n != table), "")
                    # a value unique only per account in the parent (a name), not the parent's own id
                    if not parent or attr in self.pk(parent) or not any(col in pk and attr in pk for pk in self.unique_keys(parent)):
                        continue
                    look = next((x for x, xi in self.sites if xi["kind"] == "select" and xi["main"] == table and x.get("file") == s.get("file")
                                 and x.get("symbol") == s.get("symbol") and set(key) <= set((xi["preds"].get(table) or {}))), None)
                    out.append({"site": look or s, "key": key, "parent": parent, "copied": f"{k} from {obj}.{m.group(2)}"})
                    break
        return out


def propose(repo: Repo) -> list[dict]:
    """One proposal per account column: its tables, the share of their statements that keep to one account, the optional
    scopes, the set-aside statements and the ones that would break the rule."""
    by_table: dict[str, list] = {}
    for s, i in repo.sites:
        if i["kind"] not in ("select", "update", "delete") or s.get("role") in ("migration", "test") or i.get("opaque"):
            continue
        for t in i["tables"]:
            mine = {c for c, h in (i["preds"].get(t) or {}).items() if h == "eq"}
            if t in repo.tables and not (mine and mine <= repo.pk(t)):
                # a statement by id alone says nothing of the rule: it follows a read that chose the row
                by_table.setdefault(t, []).append((s, i))
    picks: dict[str, list] = {}
    for table, reads in by_table.items():
        if len(reads) < int(repo.cfg["tenancy_min_reads"]):
            continue
        cols = repo.columns(table) or {c: "" for _, i in reads for c in i["preds"].get(table) or {}}
        best = None
        for col, ctype in cols.items():
            kind = account_kind(col, ctype)
            if not kind or col in repo.pk(table) or _table_word(table) == _stem(col).split("_")[-1] or repo.is_parent_ref(col):
                continue
            if {f"{_stem(col)}_type", f"{_stem(col)}type"} & set(cols):
                continue        # a polymorphic reference (owner_id beside owner_type): a product or an organization, not an account
            n = sum(1 for _, i in reads if repo.scoped(i, table, col))
            share = n / len(reads)
            rank = (share, kind == "tenant", col)
            if share >= float(repo.cfg["tenancy_min_share"]) and (best is None or rank > best[0]):
                best = (rank, col, kind, n)
        if best:
            picks.setdefault(best[1], []).append({"table": table, "reads": len(reads), "with": best[3], "kind": best[2]})
    out = []
    for col, tabs in sorted(picks.items()):
        names = sorted(t["table"] for t in tabs)
        optional, aside, breaks, by_id, unread, kept_by_policy = set(), {}, [], 0, 0, 0
        policies = repo.policy_tables(col)
        for s, i in repo.sites:
            if i["main"] not in names or i["kind"] == "insert":
                continue
            for c in i["preds"].get(i["main"]) or {}:
                if c != col and account_kind(c, repo.columns(i["main"]).get(c, "")):
                    optional.add(c)
            if i.get("opaque"):
                unread += 1
                continue
            if repo.scoped(i, i["main"], col, loose=True):
                continue
            if i["main"] in policies:
                kept_by_policy += 1
                continue
            if any(x is not s and x.get("file") == s.get("file") and x.get("symbol") == s.get("symbol") and xi["main"] == i["main"]
                   and xi["kind"] == i["kind"] and (xi["preds"].get(i["main"]) or {}).get(col) == "eq" for x, xi in repo.sites):
                continue        # the other branch of `if account: filtered else: all`: an optional filter, as Django's

            why = repo.aside_reason(s, i, col)
            if why:
                aside.setdefault(why, []).append(_where(s))
                continue
            form = repo.form_of(s, i, i["main"], col)
            if form in ("by_id_read", "by_id_other", "computed"):
                by_id += 1
            elif form != "identity":
                mine = {c for c, h in (i["preds"].get(i["main"]) or {}).items() if h == "eq"}
                breaks.append({**_where(s), "form": form, "table": i["main"], "site_id": s.get("id"),
                               **({"key": repo.subset_key(i["main"], col, mine)} if form == "subset" else {})})
        for t in names:
            for k in repo.key_sites(t, col):
                s = k["site"]
                if not any(b.get("site_id") == s.get("id") and b["form"] == "key" for b in breaks):
                    breaks = [b for b in breaks if b.get("site_id") != s.get("id")]
                    breaks.append({**_where(s), "form": "key", "table": t, "site_id": s.get("id"), "key": k["key"], "parent": k["parent"],
                                   "copied": k["copied"]})
        if not breaks:
            continue        # no statement breaks it (or the database keeps every table to one account): no answer would change a result
        reads = sum(t["reads"] for t in tabs)
        out.append({"column": col, "kind": tabs[0]["kind"], "tables": names, "reads": reads, "with": sum(t["with"] for t in tabs),
                    "optional": sorted(optional), "aside": {k: sorted({_fn(w) for w in v}) for k, v in aside.items()},
                    "aside_count": sum(len(v) for v in aside.values()), "by_id_reads": by_id, "unread": unread, "by_policy": kept_by_policy,
                    "breaks": sorted(breaks, key=lambda b: (b["file"], b["line"]))})
    return out


def _where(s: dict) -> dict:
    return {"file": s.get("file") or "", "line": int(s.get("line") or 0), "symbol": s.get("symbol") or ""}


def _fn(w: dict) -> str:
    return f"{w['file']}#{w['symbol']}" if w.get("symbol") else w["file"]


# --------------------------------------------------------------------------- plans

def _rules(root) -> tuple[list[dict], set[str]]:
    """The owner's tenancy rules, and the check keys answered with a reason (a finding said to be intended)."""
    try:
        from .. import learnings as L
        st = L.reader(Path(root), None) if root else None
        entries = st.entries() if st is not None else []
        said = {str((e.get("source") or {}).get("check")) for e in entries
                if e.get("status") == "active" and e.get("kind") == "decision" and (e.get("source") or {}).get("check")}
        return L.tenancy_rules(entries), said
    except Exception:       # noqa: BLE001 -- a note is never worth a failed scan
        return [], set()


def question_words(p: dict) -> tuple[str, str, str]:
    """(the question, what it rests on, the answers' effect) of one proposal."""
    tabs = p["tables"]
    names = ", ".join(tabs[:4]) + (f" and {len(tabs) - 4} more" if len(tabs) > 4 else "")
    q = f"Must every read, update and delete of {names} filter by {p['column']}?"
    parts = [f"{p['with']} of {p['reads']} statements on {'these tables' if len(tabs) > 1 else 'this table'} do (directly, or through a "
             f"parent row that carries {p['column']})"]
    if p["optional"]:
        parts.append(f"optional scopes inside one account: {', '.join(p['optional'][:4])}")
    if p["aside_count"]:
        parts.append(f"{p['aside_count']} set aside as reading across accounts on purpose ("
                     + "; ".join(f"{k}: {len(v)} function{'s' if len(v) != 1 else ''}" for k, v in p["aside"].items()) + ")")
    if p["breaks"]:
        parts.append(f"{len(p['breaks'])} would break the rule: " + ", ".join(f"{b['file']}:{b['line']}" for b in p["breaks"][:5])
                     + (f" and {len(p['breaks']) - 5} more" if len(p["breaks"]) > 5 else ""))
    if p["by_id_reads"]:
        parts.append(f"{p['by_id_reads']} statements by id or by values the code computes are not counted (an ownership test "
                     f"usually follows; no request gives those values)")
    if p.get("by_policy"):
        parts.append(f"{p['by_policy']} leave it out on tables whose row policy compares {p['column']} with the session's account "
                     f"(the database keeps them to one account)")
    if p.get("unread"):
        parts.append(f"{p['unread']} build their filter elsewhere (a variable or a helper) and are not read")
    after = ("Yes: saved as the rule; the next scan runs each statement that breaks it with two accounts in the sandbox. "
             "No: these tables are not split by this column, never asked again. Edit the saved note to change the tables or the set-aside list.")
    return q, "; ".join(parts) + ".", after


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    repo = Repo(inventory, root, cfg, str((rank or {}).get("engine") or ""))
    if not repo.sites:
        return []
    rules, said = _rules(root)
    from ..checks import key_of
    out = []
    for p in propose(repo):
        rule = next((r for r in rules if r["column"] == p["column"] and set(r["tables"]) & set(p["tables"])), None)
        if rule is None:
            q, said, after = question_words(p)
            first = p["breaks"][0] if p["breaks"] else {"file": "", "line": 0, "symbol": ""}
            out.append({"rule": "tenancy", "skip": "tenancy_rule_proposed", "file": first["file"], "line": first["line"],
                        "symbol": first["symbol"], "column": p["column"], "tables": p["tables"],
                        "check": q, "why": said, "fix": after,
                        "proposal": {k: p[k] for k in ("column", "kind", "tables", "optional", "aside", "reads", "with")}
                        | {"breaks": [{k: b[k] for k in ("file", "line", "form")} for b in p["breaks"][:20]]}})
            continue
        if not rule["must"]:
            continue
        aside = set(rule.get("aside") or [])
        for b in p["breaks"]:
            if b["table"] not in rule["tables"] or _fn(b) in aside or b["file"] in aside:
                continue
            s = next((x for x, _ in repo.sites if x.get("id") == b["site_id"]), None)
            if s is None or key_of(f"{s.get('id')}:tenancy", "intended") in said:
                continue        # the owner said this one reads across accounts on purpose (its check, answered intended)
            i = info_of(s)
            out.append(site_plan(s, "tenancy", tables=[b["table"]], column=p["column"],
                                 tenancy={"form": b["form"], "table": b["table"], "column": repo.spelled(b["table"], p["column"]),
                                          "pk": sorted(repo.pk(b["table"])), "key": b.get("key"), "parent": b.get("parent"),
                                          "copied": b.get("copied"), "kind": i["kind"] if i else "", "sql": s.get("sql"),
                                          "columns": {c: repo.spelled(b["table"], c) for c in repo.columns(b["table"])}}))
    return out


# --------------------------------------------------------------------------- the sandbox

def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    eng = getattr(sb, "engine", "") or plan.get("engine")
    t = plan["tenancy"]
    try:
        if eng == "mongodb":
            return _run_mongo(sb, t, int(cfg.get("tenancy_lookups") or SETTINGS["tenancy_lookups"]))
        if eng in ("sqlite", "postgres"):
            return _run_sql(sb, t, eng, int(cfg.get("tenancy_lookups") or SETTINGS["tenancy_lookups"]))
    except _Skip as e:
        return {"skip": e.reason, "error": e.detail} if e.detail else {"skip": e.reason}
    return {"skip": "other_engine_run"}


class _Skip(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def _lit(v):
    from sqlglot import exp
    if v is None:
        return exp.Null()
    if isinstance(v, bool):
        return exp.Literal.number(int(v))
    if isinstance(v, (int, float)):
        return exp.Literal.number(v)
    return exp.Literal.string(str(v))


def _read_form(t: dict, eng: str):
    """The statement as a SELECT of the main table's key and account column, its WHERE (holes still in) kept; for a
    count or a write, the rows it would count or change."""
    from sqlglot import exp
    from ..sqlinfo import parse_tree
    tree, holes = parse_tree(t["sql"], eng)
    if tree is None:
        raise _Skip("statement_known_at_run_time", "the statement does not parse")
    root = tree.this if isinstance(tree, exp.With) else tree
    if isinstance(root, (exp.Update, exp.Delete)):
        target = root.this.copy() if isinstance(root.this, exp.Table) else exp.to_table(t["table"])
        sel = exp.select("*").from_(target)
        if root.args.get("where") is not None:
            sel.set("where", root.args["where"].copy())
        if isinstance(tree, exp.With):
            sel.set("with", tree.args.get("with"))
        root = sel
    elif not isinstance(root, exp.Select):
        raise _Skip("statement_known_at_run_time", "not a read, update or delete")
    else:
        root = root.copy()
    for k in ("group", "having", "order", "offset", "distinct"):
        root.set(k, None)
    alias = next((x.alias for x in root.find_all(exp.Table) if x.name.lower() == t["table"].lower() and x.alias), "") or t["table"]
    pk = t["columns"].get(t["pk"][0], t["pk"][0]) if t["pk"] else "rowid"
    root.set("expressions", [exp.alias_(exp.column(pk, table=alias, quoted=True), "codecop_id"),
                             exp.alias_(exp.column(t["column"], table=alias, quoted=True), "codecop_acct")])
    return root, holes, alias


def _bind(root, holes: list[str], row: dict, cols: dict, limit_value: int = 100):
    """A copy with every run-time part bound: a value compared with a column takes that column's value in `row` (a
    request that names that row, or shares its values); an optional clause is TRUE; a LIMIT takes `limit_value`."""
    from sqlglot import exp
    from ..sqlinfo import COMPARISONS, PARAM_NAME
    r = root.copy()
    for col in list(r.find_all(exp.Column, exp.Placeholder, exp.Parameter)):
        if isinstance(col, exp.Column) and not PARAM_NAME.match(col.name or ""):
            continue
        if isinstance(col.parent, (exp.Parameter, exp.Placeholder)):
            continue
        parent = col.parent
        while parent is not None and not isinstance(parent, COMPARISONS) and not isinstance(parent, (exp.Where, exp.And, exp.Or, exp.Limit)):
            parent = parent.parent
        if isinstance(parent, COMPARISONS):
            named = [c for c in parent.find_all(exp.Column) if not PARAM_NAME.match(c.name or "")]
            key = named[0].name.lower() if named else ""
            if key not in row:
                raise _Skip("statement_known_at_run_time", f"no value for {key or col.name}")
            col.replace(_lit(row[key]))
        elif isinstance(parent, exp.Limit):
            col.replace(exp.Literal.number(limit_value))
        else:
            col.replace(exp.true())
    return r


def _sql_rows(sb, eng: str, tree) -> list[dict]:
    return sb.rows(tree.sql(dialect=eng))


def _accounts(sb, eng: str, t: dict, n: int):
    q = '"' + t["column"].replace('"', '""') + '"'
    tab = sb._q(t["table"])
    top = sb.rows(f"SELECT {q} AS a, count(*) AS n FROM {tab} WHERE {q} IS NOT NULL GROUP BY {q} ORDER BY count(*) DESC, {q} LIMIT 2")
    if len(top) < 2:
        raise _Skip("tenancy_one_account")
    a, b = top[0]["a"], top[1]["a"]
    names = list(t["columns"].values())
    sel = ", ".join('"' + c.replace('"', '""') + '"' for c in names)
    pk = '"' + t["columns"].get(t["pk"][0], t["pk"][0]) + '"' if t["pk"] else "rowid"
    rows = lambda v: [{k.lower(): x for k, x in r.items()} for r in sb.rows(f"SELECT {sel} FROM {tab} WHERE {q} = {_lit(v).sql(dialect=eng)} ORDER BY {pk} LIMIT {n}")]
    return a, b, rows(a), rows(b)


def _with_account(tree, alias: str, col: str, value, eng: str):
    from sqlglot import exp
    cond = exp.EQ(this=exp.column(col, table=alias, quoted=True), expression=_lit(value))
    return tree.where(cond, copy=True) if tree.args.get("where") is not None else tree.copy().where(cond)


def _run_sql(sb, t: dict, eng: str, n: int) -> dict:
    root, holes, alias = _read_form(t, eng)
    a, b, rows_a, rows_b = _accounts(sb, eng, t, n)
    ids = lambda rs: sorted(str(r["codecop_id"]) for r in rs)
    own = lambda rs: [x for x in rs if str(x["codecop_acct"]) == str(a)]
    if t["form"] == "key":
        return _run_key(sb, t, eng, root, holes, alias, a, b, rows_a)
    named = rows_b
    setup, undo = None, None
    if t["form"] == "subset":
        # account B's rows given account A's values in the key's other columns (rolled back): two accounts share a name
        named, setup = rows_a, _share(sb, t, eng, rows_a, rows_b)
    other = other_after = looked = hit = 0
    same, compared = True, 0
    with _tx(sb, eng, setup) as run_q:
        bound_once = not any(True for _ in _value_holes(root))
        for r in (named[:1] if bound_once else named):
            got = run_q(_bind(root, holes, r, t["columns"]))
            mine = run_q(_bind(_with_account(root, alias, t["column"], a, eng), holes, r, t["columns"]))
            o = [x for x in got if str(x["codecop_acct"]) != str(a)]
            looked += 1
            hit += 1 if o else 0
            other += len(o)
            other_after += sum(1 for x in mine if str(x["codecop_acct"]) != str(a))
            if bound_once:
                compared, same = len(got), ids(mine) == ids(own(got))
    if not bound_once:
        # account A's own requests on the generated rows: exactly A's rows of what the statement returned
        for r in rows_a:
            got = _sql_rows(sb, eng, _bind(root, holes, r, t["columns"]))
            mine = _sql_rows(sb, eng, _bind(_with_account(root, alias, t["column"], a, eng), holes, r, t["columns"]))
            compared += 1
            same = same and ids(mine) == ids(own(got))
    return {"form": t["form"], "lookups": looked, "lookups_other": hit, "rows_other": other, "rows_other_after": other_after,
            "same_compared": compared, "same": same, "bound_once": bound_once, "a": str(a), "b": str(b), "engine": eng,
            "summary": _summary(t, looked, hit, other, other_after, bound_once)}

def _value_holes(root):
    from sqlglot import exp
    from ..sqlinfo import COMPARISONS, PARAM_NAME
    for col in root.find_all(exp.Column, exp.Placeholder, exp.Parameter):
        if (not isinstance(col, exp.Column) or PARAM_NAME.match(col.name or "")) and isinstance(col.find_ancestor(*COMPARISONS), COMPARISONS):
            yield col


class _tx:
    """A transaction rolled back at the end (SQLite: the sandbox's own connection), with `setup` run first; yields a
    function that runs a SELECT tree inside it. PostgreSQL runs each read in its own rolled-back session with `setup`."""

    def __init__(self, sb, eng: str, setup: list[str] | None):
        self.sb, self.eng, self.setup = sb, eng, setup or []

    def __enter__(self):
        if self.eng == "sqlite":
            self.sb.conn.execute("BEGIN")
            for s in self.setup:
                self.sb.conn.execute(s)
            return lambda tree: _sql_rows(self.sb, self.eng, tree)
        if not self.setup:
            return lambda tree: _sql_rows(self.sb, self.eng, tree)
        from .common import tx_run
        return lambda tree: tx_run(self.sb, "".join(s.rstrip(";") + ";\n" for s in self.setup), [("rows", tree.sql(dialect="postgres"))])[0] or []

    def __exit__(self, *exc):
        if self.eng == "sqlite":
            self.sb.conn.execute("ROLLBACK")
        return False


def _share(sb, t: dict, eng: str, rows_a: list[dict], rows_b: list[dict]) -> list[str]:
    key = t.get("key") or []
    cols = [c for c in key if c != t["column"].lower()]
    if not cols:
        raise _Skip("tenancy_no_shared_values")
    pk = t["columns"].get(t["pk"][0], t["pk"][0])
    out = []
    for ra, rb in zip(rows_a, rows_b):
        sets = ", ".join(f'"{t["columns"].get(c, c)}" = {_lit(ra.get(c)).sql(dialect=eng)}' for c in cols)
        out.append(f'UPDATE {sb._q(t["table"])} SET {sets} WHERE "{pk}" = {_lit(rb.get(t["pk"][0])).sql(dialect=eng)}')
    return out


def _run_key(sb, t: dict, eng: str, root, holes, alias, a, b, rows_a) -> dict:
    """Account B's get-or-create with account A's key values (their parents share a name): B's lookups find A's rows,
    B's inserts are refused by the key; with the column in the lookup and the key: none found, every insert kept."""
    tab, key = sb._q(t["table"]), [t["columns"].get(c, c) for c in t["key"]]
    col = t["column"]
    pkcols = {t["columns"].get(c, c).lower() for c in t["pk"]}
    names = [c for c in t["columns"].values() if c.lower() not in pkcols]
    sel = ", ".join(_lit(b).sql(dialect=eng) if c == col else f'"{c}"' for c in names)
    ins = lambda r: (f'INSERT INTO {tab} ({", ".join(chr(34) + c + chr(34) for c in names)}) SELECT {sel} FROM {tab} '
                     f'WHERE "{t["columns"].get(t["pk"][0], t["pk"][0])}" = {_lit(r.get(t["pk"][0])).sql(dialect=eng)}')
    q = lambda c: '"' + c + '"'
    lit = lambda v: _lit(v).sql(dialect=eng)
    found = found_after = 0
    same = True
    ids = lambda rs: sorted(str(r["codecop_id"]) for r in rs)
    pk = t["columns"].get(t["pk"][0], t["pk"][0])
    keyl = ", ".join(q(c) for c in key)
    # account A's rows whose key no other row repeats in the generated data (the sandbox may leave the key out)
    rows_a = [{k.lower(): x for k, x in r.items()} for r in sb.rows(
        f"SELECT {', '.join(q(c) for c in t['columns'].values())} FROM {tab} WHERE {q(col)} = {lit(a)} AND ({keyl}) IN "
        f"(SELECT {keyl} FROM {tab} GROUP BY {keyl} HAVING count(*) = 1) ORDER BY {q(pk)} LIMIT {len(rows_a)}")]
    if not rows_a:
        raise _Skip("tenancy_no_shared_values")
    for r in rows_a:
        # account B's lookup with A's key values (their parents share a name), and with the column added
        got = _sql_rows(sb, eng, _bind(root, holes, r, t["columns"]))
        found += 1 if any(str(x["codecop_acct"]) != str(b) for x in got) else 0
        fixed = _sql_rows(sb, eng, _bind(_with_account(root, alias, col, b, eng), holes, r, t["columns"]))
        found_after += 1 if any(str(x["codecop_acct"]) != str(b) for x in fixed) else 0
        # account A's own lookups: exactly its rows with the column added
        mine = _sql_rows(sb, eng, _bind(_with_account(root, alias, col, a, eng), holes, r, t["columns"]))
        same = same and ids([x for x in got if str(x["codecop_acct"]) == str(a)]) == ids(mine)
    idl = ", ".join(lit(r.get(t["pk"][0])) for r in rows_a)
    ins = (f"INSERT {'OR IGNORE ' if eng == 'sqlite' else ''}INTO {tab} ({', '.join(q(c) for c in names)}) SELECT {sel} FROM {tab} "
           f"WHERE {q(pk)} IN ({idl})" + (" ON CONFLICT DO NOTHING" if eng == "postgres" else ""))
    cnt = f"SELECT count(*) AS n FROM {tab} WHERE {q(col)} = {lit(b)} AND ({keyl}) IN (SELECT {keyl} FROM {tab} WHERE {q(pk)} IN ({idl}))"
    if eng == "sqlite":
        dedupe = f"DELETE FROM {tab} WHERE rowid NOT IN (SELECT min(rowid) FROM {tab} GROUP BY {keyl})"
        existing = _unique_index(sb.conn, t["table"], key)
        if existing and existing.startswith("sqlite_autoindex"):
            raise _Skip("sandbox_could_not_run", "the key is part of the table's definition and cannot be changed in place")
        drop = [f"DROP INDEX {q(existing)}"] if existing else []
    else:
        dedupe = (f"DELETE FROM {tab} x USING {tab} y WHERE x.ctid > y.ctid AND "
                  + " AND ".join(f"x.{q(c)} IS NOT DISTINCT FROM y.{q(c)}" for c in key))
        got = sb.rows(f"SELECT i.relname AS ix, c.conname AS con FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
                      f"LEFT JOIN pg_constraint c ON c.conindid = x.indexrelid WHERE x.indrelid = '{tab}'::regclass AND x.indisunique "
                      f"AND NOT x.indisprimary AND (SELECT array_agg(a.attname::text ORDER BY k.n) FROM unnest(x.indkey) WITH ORDINALITY "
                      f"k(attnum, n) JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.attnum) = "
                      f"ARRAY[{', '.join(lit(c) for c in key)}]::text[]")
        existing = got[0] if got else None
        drop = ([f"ALTER TABLE {tab} DROP CONSTRAINT {q(existing['con'])}"] if existing and existing.get("con") else
                [f"DROP INDEX {q(existing['ix'])}"] if existing else [])
    before = [dedupe] + ([] if existing else [f"CREATE UNIQUE INDEX codecop_tenancy_before ON {tab} ({keyl})"]) + [ins]
    after = [dedupe] + drop + [f"CREATE UNIQUE INDEX codecop_tenancy_after ON {tab} ({q(col)}, {keyl})"] + [ins]
    kept, kept_after = _count_in_tx(sb, eng, before, cnt), _count_in_tx(sb, eng, after, cnt)
    n = len(rows_a)
    return {"form": "key", "lookups": n, "lookups_other": found, "lookups_other_after": found_after, "rows_kept": kept,
            "rows_kept_after": kept_after, "rows_other": found, "rows_other_after": found_after, "same_compared": n, "same": same,
            "a": str(a), "b": str(b), "engine": eng,
            "summary": (f"a second account whose parent has the same name: {found} of {n} of its lookups found the first account's row "
                        f"and {n - kept} of {n} of its rows were refused by the key ({', '.join(t['key'])}); with {col} in the lookup and "
                        f"the key: {found_after} found, {kept_after} of {n} kept")}


def _count_in_tx(sb, eng: str, setup: list[str], sql: str) -> int:
    """`setup` then the count `sql`, in a transaction rolled back."""
    if eng == "sqlite":
        sb.conn.execute("BEGIN")
        try:
            for s in setup:
                sb.conn.execute(s)
            return int(next(iter(sb.rows(sql)[0].values())) or 0)
        finally:
            sb.conn.execute("ROLLBACK")
    from .common import tx_run
    got = tx_run(sb, "".join(s + ";\n" for s in setup), [("rows", sql)])[0] or [{}]
    return int(next(iter(got[0].values()), 0) or 0)


def _unique_index(conn, table: str, key: list[str]) -> str | None:
    want = [c.lower() for c in key]
    for row in conn.execute(f"PRAGMA index_list(\"{table}\")").fetchall():
        name, unique = row[1], row[2]
        if unique and [r[2].lower() for r in conn.execute(f"PRAGMA index_info(\"{name}\")").fetchall()] == want:
            return name
    return None


def _summary(t: dict, looked: int, hit: int, other: int, after: int, once: bool) -> str:
    col = t["column"]
    if once:
        return f"one account's request returned {other:,} rows of other accounts; with {col} added: {after:,}"
    if t["form"] == "subset":
        return (f"two accounts sharing the key's other values: {hit} of {looked} lookups returned another account's row; "
                f"with {col} added: {after}")
    return (f"a request naming another account's row: {hit} of {looked} {'writes' if t['form'] == 'by_id_write' else 'statements'} "
            f"reached that account's rows ({other:,} rows); with {col} added: {after}")


def _run_mongo(sb, t: dict, n: int) -> dict:
    cmd = json.loads(t["sql"])
    op = next(k for k in ("find", "findAndModify", "update", "delete", "aggregate", "count", "distinct") if k in cmd)
    coll = cmd[op]
    col = t["column"]
    filt = _mongo_filter(cmd)
    top = (sb.command({"aggregate": coll, "pipeline": [{"$match": {col: {"$ne": None}}}, {"$group": {"_id": "$" + col, "n": {"$sum": 1}}},
                                                       {"$sort": {"n": -1, "_id": 1}}, {"$limit": 2}], "cursor": {}}).get("cursor") or {}).get("firstBatch") or []
    if len(top) < 2:
        raise _Skip("tenancy_one_account")
    a, b = top[0]["_id"], top[1]["_id"]
    docs = lambda v: sb.rows(json.dumps({"find": coll, "filter": {col: v}, "sort": {"_id": 1}, "limit": n}))
    rows_a, rows_b = docs(a), docs(b)
    marks = {}
    for k, v in (filt or {}).items():
        m = re.fullmatch(r"«([^«»]*)»", v) if isinstance(v, str) else None
        if m:
            marks[m.group(1)] = k
    lim = 1 if op == "findAndModify" or cmd.get("limit") == 1 else 0
    read = lambda f: json.dumps({"find": coll, "filter": f, "projection": {"_id": 1, col: 1}, **({"limit": lim} if lim else {})})
    acct = lambda d: json.dumps(d.get(col), sort_keys=True)
    once = not marks
    hit = other = after = compared = 0
    same = True
    for d in (rows_b[:1] if once else rows_b):
        params = {name: d.get(k) for name, k in marks.items()}
        got = sb.rows(read(filt), params)
        mine = sb.rows(read({"$and": [filt, {col: a}]}), params)
        o = [x for x in got if acct(x) != json.dumps(a, sort_keys=True)]
        hit += 1 if o else 0
        other += len(o)
        after += sum(1 for x in mine if acct(x) != json.dumps(a, sort_keys=True))
    for d in rows_a:
        params = {name: d.get(k) for name, k in marks.items()}
        x1 = sorted(json.dumps(x.get("_id")) for x in sb.rows(read(filt), params) if acct(x) == json.dumps(a, sort_keys=True))
        x2 = sorted(json.dumps(x.get("_id")) for x in sb.rows(read({"$and": [filt, {col: a}]}), params))
        compared += 1
        same = same and x1 == x2
        if once:
            break
    looked = 1 if once else len(rows_b)
    return {"form": t["form"], "lookups": looked, "lookups_other": hit, "rows_other": other, "rows_other_after": after,
            "same_compared": compared, "same": same, "bound_once": once, "a": str(a), "b": str(b), "engine": "mongodb",
            "summary": _summary(t, looked, hit, other, after, once)}


def outcome(plan: dict, r: dict) -> dict:
    if r.get("rows_other") is None:
        return done("sandbox_could_not_run")
    ev = {k: r[k] for k in ("form", "lookups", "lookups_other", "rows_other", "rows_other_after", "rows_kept", "rows_kept_after",
                            "same_compared", "same") if k in r}
    ev["column"] = plan["tenancy"]["column"]
    if not r["rows_other"]:
        return done("tenancy_no_other_account", **ev)
    if r.get("rows_other_after") == 0 and r.get("same"):
        return done("tenancy_other_account_rows", **ev)
    return done("tenancy_fix_not_shown", **ev)
