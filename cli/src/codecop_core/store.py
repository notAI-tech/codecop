"""One SQLite ledger per project and destination. Local row order is append order."""
import json
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

from .contracts import Checks, Fact, Inventory, Item, Lifecycle, Operation, Preview, Run, Scope, Sharing, digest, make_item
from .scope import _git


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, lineage TEXT, body TEXT, inventory TEXT);
CREATE TABLE IF NOT EXISTS changes(
    lineage TEXT PRIMARY KEY, current_run TEXT);
CREATE TABLE IF NOT EXISTS active(run TEXT, field TEXT, item TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS rows(
    id TEXT PRIMARY KEY, run TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS received(origin TEXT, id TEXT, body TEXT, PRIMARY KEY(origin,id));
CREATE TABLE IF NOT EXISTS previews(id TEXT PRIMARY KEY, body TEXT, digest TEXT);
CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, body TEXT);
CREATE TABLE IF NOT EXISTS descriptions(name TEXT PRIMARY KEY, meaning TEXT);
CREATE TABLE IF NOT EXISTS catalog(id TEXT PRIMARY KEY, body TEXT, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS reviews(run TEXT PRIMARY KEY, body TEXT, stamp TEXT, held INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS monitoring(run TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS receipts(preview TEXT PRIMARY KEY, pr INTEGER, digest TEXT);
CREATE TABLE IF NOT EXISTS pulls(number INTEGER PRIMARY KEY, body TEXT);
CREATE TABLE IF NOT EXISTS team_words(kind TEXT PRIMARY KEY, body TEXT);
CREATE TABLE IF NOT EXISTS team_cursor(id INTEGER PRIMARY KEY, position INTEGER);
CREATE TABLE IF NOT EXISTS publication(item TEXT PRIMARY KEY, preview TEXT, pr INTEGER, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS heads(item TEXT PRIMARY KEY, head TEXT);
CREATE TABLE IF NOT EXISTS operations(
    destination TEXT, alias TEXT, body TEXT, PRIMARY KEY(destination, alias));
"""


class Store:
    def __init__(self, state: Path, project: str, destination: str = "local"):
        self.project = project
        self.destination = destination
        state = Path(state)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.path_for(state, project, destination)
        self.path.touch(mode=0o600, exist_ok=True)
        with self._db() as db:
            db.executescript(_SCHEMA)

    @staticmethod
    def path_for(state, project, destination="local"):
        return Path(state) / (digest((project, destination)) + ".sqlite3")

    def carry(self, path: Path):
        """Move a local-only store's history in when its repository connects, once. Record ids stay as they were; each
        round's findings, changes, review, screens and answers go at the next sync with their proof files, and pull request publications as they are."""
        db = sqlite3.connect(self.path, timeout=15)
        try:
            db.execute("ATTACH DATABASE ? AS old", (str(path),))
            with db:
                db.execute("BEGIN IMMEDIATE")
                for table in ("runs", "changes", "active", "rows", "previews", "reviews", "monitoring", "receipts",
                              "pulls", "publication", "heads", "descriptions", "catalog"):
                    db.execute(f"INSERT OR IGNORE INTO main.{table} SELECT * FROM old.{table}")
                # A carried round is the review going on here: its lineage already leaves the destination out.
                db.execute("UPDATE main.runs SET body=json_set(body, '$.scope.destination', ?)", (self.destination,))
                db.execute("INSERT OR IGNORE INTO main.settings SELECT * FROM old.settings WHERE id IN (2,3)")  # checks and runtime question
                db.execute("INSERT OR IGNORE INTO main.operations SELECT ?, alias, body FROM old.operations",
                           (self.destination,))
                db.execute("""INSERT OR IGNORE INTO main.publication(item, preview, pr) SELECT r.id, '', NULL
                    FROM old.rows r JOIN old.active a ON a.item=r.id
                    WHERE json_extract(r.body, '$.data.type') IN ('Change', 'Finding', 'Review')
                    OR json_extract(r.body, '$.data.field') IN ('screens', 'answers')""")
        finally:
            db.close()
        path.unlink()

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def _check(self, scope):
        if (scope.project, scope.destination) != (self.project, self.destination):
            raise ValueError("wrong project or destination")

    def _run(self, db, run_id):
        row = db.execute("SELECT body FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise KeyError(run_id)
        return Run.from_json(row[0])

    def run(self, run_id: str) -> Run:
        with self._db() as db:
            return self._run(db, run_id)

    def begin(self, scope: Scope, *, keep_current=False) -> Run:
        self._check(scope)
        if not scope.branch.strip() or scope.branch == "pinned":
            raise ValueError("branch key required")
        lineage = digest(scope.identity)
        run = Run(digest(scope), lineage, scope)
        with self._db(True) as db:
            db.execute("INSERT OR IGNORE INTO runs(id,lineage,body) VALUES(?,?,?)", (run.id, lineage, run.to_json()))
            if keep_current:  # leave the last hand-out available for its report
                return run
            db.execute("""INSERT INTO changes(lineage,current_run) VALUES(?,?)
                ON CONFLICT(lineage) DO UPDATE SET current_run=excluded.current_run""",
                       (lineage, run.id))
        return run

    def for_checkout(self, root, branch):
        return self.current(digest((self.project, self.project, str(root), branch)))

    def current(self, lineage: str) -> Run | None:
        with self._db() as db:
            row = db.execute("SELECT current_run FROM changes WHERE lineage=?", (lineage,)).fetchone()
            return self._run(db, row[0]) if row and row[0] else None

    def lineage(self, run_id: str) -> list[Run]:
        with self._db() as db:
            return [Run.from_json(body) for body, in db.execute(
                "SELECT body FROM runs WHERE lineage=? ORDER BY rowid",
                (self._run(db, run_id).lineage,))]

    def save_inventory(self, run_id: str, inventory: Inventory):
        with self._db(True) as db:
            self._run(db, run_id)
            db.execute("UPDATE runs SET inventory=? WHERE id=?", (inventory.to_json(), run_id))

    def inventory(self, run_id: str) -> Inventory | None:
        with self._db() as db:
            self._run(db, run_id)
            raw, = db.execute("SELECT inventory FROM runs WHERE id=?", (run_id,)).fetchone()
            return Inventory.from_json(raw) if raw else None

    def _rows(self, db, run):
        return [Item.from_json(body) for body, in db.execute("""
            SELECT r.body FROM rows r JOIN runs u ON u.id=r.run
            WHERE u.lineage=? ORDER BY r.rowid""", (run.lineage,))]

    def issue(self, run, info, stamp, *, ask_runtime=False):
        # Concurrent Codex threads can share a branch. Only the one that asked for this review gets held.
        thread = os.getenv("CODEX_THREAD_ID")
        info = dict(info, thread=digest(thread) if thread else None)
        with self._db(True) as db:
            db.execute("""INSERT INTO reviews(run,body,stamp) VALUES(?,?,?)
                ON CONFLICT(run) DO UPDATE SET body=excluded.body,stamp=excluded.stamp,
                held=CASE WHEN json_extract(body,'$.thread') IS json_extract(excluded.body,'$.thread')
                          THEN held ELSE 0 END""",
                       (run, json.dumps(info), stamp))
            # Remember both questions even when the agent leaves them unanswered.
            runtime = ask_runtime and db.execute("INSERT OR IGNORE INTO settings VALUES(3, ?)", (info["started"],)).rowcount
            missing = [name for name in info.get("settings", ())
                       if db.execute("INSERT OR IGNORE INTO descriptions VALUES(?, '')", (name,)).rowcount]
            return runtime, missing

    def handout(self, run, stamp=None):
        with self._db() as db:
            row = db.execute("SELECT body,stamp FROM reviews WHERE run=?", (run,)).fetchone()
            return json.loads(row[0]) if row and stamp in (None, row[1]) else None

    def hold(self, run, thread):
        with self._db(True) as db:
            return bool(db.execute("""UPDATE reviews SET held=1 WHERE run=? AND held=0
                AND json_extract(body,'$.thread') IS ?""", (run, thread)).rowcount)

    def current_items(self, run):
        with self._db() as db:
            return [Item.from_json(body) for body, in db.execute(
                "SELECT body FROM rows JOIN active ON id=item WHERE rows.run=? ORDER BY active.rowid", (run,))]

    def save(self, run_id, groups, stamps=None):
        with self._db(True) as db:
            self._run(db, run_id)
            if stamps:
                db.execute("UPDATE reviews SET body=json_set(body,'$.files',json(?)) WHERE run=?", (json.dumps(stamps), run_id))
            for field, items in groups.items():
                db.execute("DELETE FROM active WHERE run=? AND field=?", (run_id, field))
                for i in items:
                    if i.run_id != run_id:
                        raise ValueError("wrong snapshot")
                    db.execute("INSERT OR IGNORE INTO rows(id,run,body) VALUES(?,?,?)",
                               (i.id, run_id, i.to_json()))
                    db.execute("INSERT OR IGNORE INTO active VALUES(?,?,?)", (run_id, field, i.id))

    def items(self, run_id: str, *, kind=None, operation=None, lifecycle=None) -> list[Item]:
        with self._db() as db:
            return [i for i in self._rows(db, self._run(db, run_id))
                    if _matches(i, kind, operation, lifecycle)]

    def transition(self, item_ids, lifecycle: Lifecycle, *, draft_only=False):
        """Move learnings and facts forward; retired is a person withdrawing one, in force or not yet. Returns the count."""
        source = {"proposed": ("draft",), "active": ("proposed",), "withdrawn": ("proposed",),
                  "retired": ("draft", "proposed", "active")}[lifecycle]
        moved = 0
        with self._db(True) as db:
            for key in item_ids:
                row = db.execute("SELECT body FROM rows WHERE id=?", (key,)).fetchone()
                if not row:
                    continue  # Rendered reports live only in the preview.
                item = Item.from_json(row[0])
                if item.kind in ("learning", "fact") and item.lifecycle in source and (not draft_only or item.lifecycle == "draft"):
                    db.execute("UPDATE rows SET body=? WHERE id=?",
                               (replace(item, lifecycle=lifecycle).to_json(), key))
                    moved += 1
        return moved

    def visible(self, scope: Scope, *, kind=None, operation=None, lifecycle=None) -> list[Item]:
        self._check(scope)
        with self._db() as db:
            rows = db.execute("""SELECT r.body,json_extract(u.body,'$.scope.checkout'),u.lineage
                FROM rows r JOIN runs u ON u.id=r.run
                UNION ALL SELECT body,NULL,NULL FROM received""")
            active = {k for k, in db.execute('SELECT item FROM active')}
            # A proposed one applies on the branch it came from, or where the commit its pull request was published at
            # is (its own preview's head, or a teammate's as the console sent it).
            here = digest(scope.identity)
            heads = _heads(db)
            items = [i for body, checkout, lineage in rows if (i := Item.from_json(body))
                     and i.kind in ("learning", "fact") and (i.lifecycle == "active"
                     or (i.lifecycle == "proposed" and (lineage == here or _contains(scope, heads.get(i.id))))
                     or (i.lifecycle == "draft" and i.id in active and checkout == scope.checkout))]
            replaced = {i.corrects for i in items}
            return [i for i in items if i.id not in replaced and _matches(i, kind, operation, lifecycle)]

    def receive(self, items, origin: str, heads=None):
        if not origin.strip():
            raise ValueError("origin required")
        with self._db(True) as db:
            db.executemany("INSERT OR REPLACE INTO received VALUES(?,?,?)",
                           [(origin, i.id, replace(i, origin=origin).to_json()) for i in items])
            db.executemany("INSERT OR REPLACE INTO heads VALUES(?,?)",
                           [(i.id, heads[i.id]) for i in items if isinstance((heads or {}).get(i.id), str)])

    def descriptions(self):
        with self._db() as db:
            return dict(db.execute("SELECT name, meaning FROM descriptions"))

    def catalog(self, pending=False, kind="Settings"):
        with self._db() as db:
            row = db.execute("SELECT body FROM catalog WHERE json_extract(body,'$.data.type')=? AND (sent=0 OR ?)",
                             (kind, not pending)).fetchone()
            item = Item.from_json(row[0]) if row else None
            # Lists saved before the default guard need a fresh scan before display or sync.
            return item if item and item.data.scanned_on is not None else None

    def update_settings(self, rt, meanings=None, *, wait=False):
        """One current list per repository, including an empty replacement when the last read disappears."""
        from . import index
        if meanings:
            with self._db(True) as db:
                db.executemany("INSERT OR REPLACE INTO descriptions VALUES(?,?)", meanings.items())
        try:
            if data := index.settings(rt.root, self.descriptions(), wait=wait):
                self.save_catalog(rt, data)
        except Exception:  # an unavailable index must not hold up a note, sync or the pages
            return

    def save_catalog(self, rt, data):
        branch = _git(rt.root, "branch", "--show-current").decode().strip()
        data = replace(data, scanned_on=branch or "HEAD (detached)")
        with self._db(True) as db:
            old = db.execute("SELECT id, body FROM catalog WHERE json_extract(body,'$.data.type')=?",
                             (type(data).__name__,)).fetchone()
            if old:
                if Item.from_json(old[1]).data == data:
                    return
                db.execute("DELETE FROM catalog WHERE id=?", (old[0],))
            elif not (data.entries or getattr(data, "set_in", ()) or getattr(data, "checks", ())):
                return
            item = make_item(None, digest(self.project), (), rt.by, rt.now(), data)
            db.execute("INSERT INTO catalog(id,body) VALUES(?,?)", (item.id, item.to_json()))

    def sharing(self) -> Sharing:
        return self.sharing_at(self.path)

    @staticmethod
    def sharing_at(path: Path) -> Sharing:
        """Read sync preferences without opening a writable store or running migrations."""
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
            row = db.execute("SELECT body FROM settings WHERE id=1").fetchone()
            # A choice saved by an earlier version ("work") is dropped.
            return Sharing.from_json(json.dumps({k: v for k, v in json.loads(row[0]).items() if k != "work"})) if row else Sharing()

    def save_sharing(self, sharing: Sharing):
        with self._db(True) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(1,?)", (sharing.to_json(),))

    def checks(self) -> Checks:
        with self._db() as db:
            row = db.execute("SELECT body FROM settings WHERE id=2").fetchone()
            return Checks.from_json(row[0]) if row else Checks()

    def save_checks(self, checks: Checks):
        with self._db(True) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(2,?)", (checks.to_json(),))

    def save_preview(self, preview: Preview):
        # Besides its own records, a pull request may carry lessons recorded outside review after an earlier one (publish._render).
        later = {i.id for i in self.visible(self.run(preview.run_id).scope, kind="learning") if i.data.outside_review and i.lifecycle == "draft"}
        with self._db(True) as db:
            run = self._run(db, preview.run_id)
            if (preview.head, preview.base_sha) != (run.scope.head, run.scope.base_sha):
                raise ValueError("wrong pins")
            if set(preview.item_ids) - {i.id for i in self._rows(db, run)} - {i.id for i in preview.shared} - later:
                raise ValueError("unknown preview item")
            db.execute("INSERT INTO previews VALUES(?,?,?)",
                       (preview.id, preview.to_json(), preview.digest))

    def preview(self, preview_id: str) -> Preview:
        with self._db() as db:
            row = db.execute("SELECT body,digest FROM previews WHERE id=?", (preview_id,)).fetchone()
            if not row:
                raise KeyError(preview_id)
            preview = Preview.from_json(row[0])
            if preview.digest != row[1]:
                raise ValueError("preview changed")
            return preview

    def history(self, scope, number=None):
        with self._db() as db:
            operations = db.execute("SELECT DISTINCT body FROM operations")
            ops = {op.id: op for op in (Operation.from_json(body) for body, in operations)}
            inventories = [Inventory.from_json(raw) for raw, in db.execute(
                "SELECT inventory FROM runs WHERE inventory IS NOT NULL AND json_extract(body,'$.scope.checkout')=? ORDER BY rowid DESC", (scope.checkout,))]
            # A review's notes, changes and work stay with the checkout they ran in; a problem it recorded is about the
            # repository's code, so any checkout of the repository reads it.
            history = [Item.from_json(body) for body, in db.execute(
                """SELECT r.body FROM rows r JOIN runs u ON u.id=r.run WHERE r.id IN (SELECT item FROM active)
                   AND (json_extract(r.body,'$.data.type') IN ('Report','Change','Work','Finding')
                        AND json_extract(u.body,'$.scope.checkout')=?
                        OR json_extract(r.body,'$.data.type')='Finding' AND json_extract(u.body,'$.scope.repo')=?)
                   ORDER BY r.rowid DESC""", (scope.checkout, scope.repo))]
            received = [Item.from_json(body) for body, in db.execute(
                "SELECT body FROM received ORDER BY rowid DESC")]
            lineage = digest(scope.identity)
            own = {r for r, in db.execute("SELECT id FROM runs WHERE lineage=?", (lineage,))}
            linked = False
            if number is not None:
                row = db.execute("""SELECT runs.lineage FROM previews JOIN runs ON runs.id=json_extract(previews.body,'$.run_id')
                    LEFT JOIN receipts ON receipts.preview=previews.id
                    WHERE coalesce(receipts.pr,json_extract(previews.body,'$.target.number'))=?
                    ORDER BY receipts.rowid DESC, previews.rowid DESC LIMIT 1""",
                                 (number,)).fetchone()
                if row:
                    lineage, = row
                    linked = True
                elif scope.branch in (str(number), f"pr/{number}", f"pr-{number}"):
                    linked = True
            runs = {r for r, in db.execute("SELECT id FROM runs WHERE lineage=?", (lineage,))}
            # A problem a change left open belongs to that change until its pull request is merged (also by squash) or
            # the commit it was published at is in this checkout: the rule lessons follow.
            heads = _heads(db)
            merged = {key for key, in db.execute("""SELECT p.item FROM publication p JOIN pulls ON pulls.number=p.pr
                WHERE json_extract(pulls.body,'$.state')='merged'""")}
            history = [i for i in history if i.kind != "finding" or i.data.state != "open" or i.run_id in own | runs
                       or i.id in merged or _contains(scope, heads.get(i.id))]
        return ops, inventories, history, received, runs, linked


    @staticmethod
    def latest_facts(items):
        latest = {}
        for item in items:
            if isinstance(f := item.data, Fact):
                key = (f.subject.strip().casefold(), f.dimension.strip().casefold())
                if key not in latest or item.at >= latest[key].at:
                    latest[key] = item
        return list(latest.values())


    def operations(self):
        with self._db() as db:
            return {op.id: op.name for raw, in db.execute("SELECT DISTINCT body FROM operations")
                    if (op := Operation.from_json(raw))}

    def monitor(self, run_id, entry):
        with self._db(True) as db:
            db.execute("INSERT INTO monitoring VALUES(?,?)", (run_id, json.dumps(entry)))

    def monitoring(self, run_id=None):
        with self._db() as db:
            return [json.loads(body) for body, in db.execute(
                "SELECT body FROM monitoring WHERE ? IS NULL OR run=? ORDER BY rowid", (run_id, run_id))]

    def record_publication(self, preview, number):
        with self._db(True) as db:
            db.execute("INSERT OR REPLACE INTO receipts VALUES(?,?,?)", (preview.id, number, preview.digest))
            # A published fact keeps its acknowledgement even when the same pull request is updated.
            # Items from another pull request keep their original number.
            db.executemany("""INSERT INTO publication(item,preview,pr) VALUES(?,?,?) ON CONFLICT(item) DO UPDATE
                SET preview=excluded.preview, pr=excluded.pr, sent=0 WHERE pr IS NULL OR (pr=excluded.pr
                AND NOT EXISTS (SELECT 1 FROM rows WHERE id=item AND json_extract(body,'$.data.type')='Fact'))""",
                           [(key, preview.id, number) for key in preview.item_ids])
        self.transition(preview.item_ids, "proposed")

    def last_preview(self, run_id):
        """This round's latest pull request preview (not a connected round's own) and the number it was published as."""
        with self._db() as db:
            row = db.execute("""SELECT previews.body, receipts.pr FROM previews LEFT JOIN receipts ON receipts.preview=previews.id
                WHERE json_extract(previews.body, '$.run_id')=? AND json_extract(previews.body, '$.target.title')!=''
                ORDER BY previews.rowid DESC LIMIT 1""", (run_id,)).fetchone()
        return (Preview.from_json(row[0]), row[1]) if row else (None, None)

    def receipts(self, number):
        with self._db() as db:
            return list(db.execute("SELECT preview,digest FROM receipts WHERE pr=? ORDER BY rowid", (number,)))

    def queue(self, preview):
        """Send a round preview's items with no pull request yet; a later publication of the same items adds its number."""
        with self._db(True) as db:
            db.executemany("INSERT OR IGNORE INTO publication(item,preview,pr) VALUES(?,?,NULL)",
                           [(key, preview.id) for key in preview.item_ids])

    def rounds(self):
        """The steps and not-checked tags (JSON) of each lineage's latest Review, newest first."""
        with self._db() as db:
            return list(db.execute("""SELECT json_extract(body,'$.data.steps'), json_extract(body,'$.data.not_checked')
                FROM rows WHERE rowid IN (SELECT max(rowid) FROM rows WHERE json_extract(body,'$.data.type')='Review'
                GROUP BY json_extract(body,'$.data.lineage')) ORDER BY rowid DESC"""))

    def steps(self):
        """The steps (JSON) of every round's latest Review, newest first."""
        with self._db() as db:
            return [steps for steps, in db.execute("""SELECT json_extract(body,'$.data.steps') FROM rows JOIN active ON id=item
                WHERE json_extract(body,'$.data.type')='Review' ORDER BY rows.rowid DESC""")]

    def save_pull(self, number, **fields):
        """What GitHub said about a pull request the last time CodeCop read it."""
        with self._db(True) as db:
            db.execute("""INSERT INTO pulls VALUES(?, ?) ON CONFLICT(number)
                DO UPDATE SET body=json_patch(body, excluded.body)""", (number, json.dumps(fields)))

    def pulls(self):
        """Each pull request CodeCop published here, then those the console has as open: number, base, draft, opened,
        state, state_at, url ("" when not known)."""
        with self._db() as db:
            rows = db.execute("""SELECT receipts.pr, previews.body, pulls.body FROM receipts
                JOIN previews ON previews.id=receipts.preview LEFT JOIN pulls ON pulls.number=receipts.pr
                ORDER BY receipts.rowid""").fetchall()
            rows += db.execute("""SELECT number, NULL, body FROM pulls
                WHERE number NOT IN (SELECT pr FROM receipts WHERE pr IS NOT NULL) ORDER BY rowid""").fetchall()
        found = {}
        for number, preview, pull in rows:
            target = json.loads(preview)["target"] if preview else {"base": "", "draft": False}
            found[number] = {"number": number, "base": target["base"], "draft": target["draft"], "opened": "",
                             "state": "", "state_at": "", "url": ""} | json.loads(pull or "{}")
        return list(found.values())

    def save_team_words(self, words):
        """The console's needs and components for the whole project, most used first, as the last sync returned them."""
        with self._db(True) as db:
            meanings = words.get("descriptions")
            if isinstance(meanings, dict):
                db.executemany("""INSERT INTO descriptions VALUES(?,?)
                    ON CONFLICT(name) DO UPDATE SET meaning=excluded.meaning WHERE meaning=''""",
                               [(k, v) for k, v in meanings.items() if isinstance(v, str) and v.strip()])
            for kind in ("needs", "components"):
                if isinstance(words.get(kind), list):
                    db.execute("INSERT OR REPLACE INTO team_words VALUES(?, ?)",
                               (kind, json.dumps([w for w in words[kind] if isinstance(w, str)][:20])))

    def words(self):
        """The project's needs and components: the team's from the console first, then this store's latest, 20 of each."""
        with self._db() as db:
            team = dict(db.execute("SELECT kind, body FROM team_words"))
            needs = [n for n, in db.execute("""SELECT json_extract(j.value,'$.needs') n FROM rows, json_each(
                CASE WHEN json_extract(body,'$.data.type')='Review' THEN json_extract(body,'$.data.steps')
                     WHEN json_extract(body,'$.data.field')='not_checked' THEN json_extract(body,'$.data.text') ELSE '[]' END) j
                WHERE j.type='object' AND n<>'' GROUP BY n ORDER BY max(rows.rowid) DESC LIMIT 20""")]
            parts = [p for p, in db.execute("""SELECT json_extract(body,'$.data.component') p FROM rows
                WHERE p<>'' GROUP BY p ORDER BY max(rowid) DESC LIMIT 20""")]
        return [list(dict.fromkeys([*json.loads(team.get(kind, "[]")), *mine]))[:20]
                for kind, mine in (("needs", needs), ("components", parts))]

    def named(self, paths):
        """The part names earlier findings and rules gave to these files, latest first, at most ten."""
        with self._db() as db:
            rows = [Item.from_json(b).data for b, in db.execute(
                "SELECT body FROM rows WHERE json_extract(body,'$.data.component')<>'' ORDER BY rowid DESC")]
        return list(dict.fromkeys(d.component for d in rows if paths & {
            *(r.path for r in getattr(d, "after_refs", ())), getattr(d, "where", "").rsplit(":", 1)[0]}))[:10]

    def item(self, key):
        with self._db() as db:
            return Item.from_json(db.execute("SELECT body FROM rows WHERE id=?", (key,)).fetchone()[0])

    def publications(self, pending=False):
        with self._db() as db:
            return list(db.execute("SELECT item,preview,pr FROM publication WHERE sent=0 OR ?", (not pending,)))

    def cursor(self):
        with self._db() as db:
            return db.execute("SELECT coalesce(max(position),0) FROM team_cursor").fetchone()[0]

    def acknowledge(self, position, links):
        with self._db(True) as db:
            db.executemany("UPDATE catalog SET sent=1 WHERE id=?", [(k,) for k, pid in links if not pid])
            db.executemany("UPDATE publication SET sent=1 WHERE item=? AND preview=?", links)
            db.execute("INSERT INTO team_cursor VALUES(1,?) ON CONFLICT(id) DO UPDATE "
                       "SET position=max(position,excluded.position)", (position,))

    def operation_ids(self, names):
        with self._db(True) as db:
            return {name: self._operation(db, name, ()).id for name in dict.fromkeys(names)}

    def operation(self, name: str, aliases: tuple[str, ...] = ()) -> Operation:
        """Resolve aliases atomically. Never silently join two existing subjects."""
        with self._db(True) as db:
            return self._operation(db, name, aliases)

    def _operation(self, db, name, aliases):
        names = tuple(n.strip().casefold() for n in (name, *aliases))
        if not all(names):
            raise ValueError("empty operation")
        found = {Operation.from_json(row[0]) for n in names if (row := db.execute(
            "SELECT body FROM operations WHERE destination=? AND alias=?",
            (self.destination, n)).fetchone())}
        if len(found) > 1:
            raise ValueError("ambiguous operation")
        old = next(iter(found), Operation(names[0]))
        op = Operation(old.name, tuple(sorted(set(old.aliases + names) - {old.name})))
        db.executemany("INSERT OR REPLACE INTO operations VALUES(?,?,?)",
                       [(self.destination, n, op.to_json()) for n in (op.name, *op.aliases)])
        return op


def _heads(db):
    return dict(db.execute("""SELECT p.item, json_extract(v.body,'$.head') FROM publication p
        JOIN previews v ON v.id=p.preview WHERE p.pr IS NOT NULL UNION ALL SELECT item, head FROM heads"""))


def _contains(scope, head):
    """A proposed lesson applies where its work is: at the commit its pull request was published at, or after it."""
    if not head or not scope.head:
        return False
    if head == scope.head:
        return True
    try:
        _git(scope.checkout, "merge-base", "--is-ancestor", head, scope.head)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def _matches(item, kind, operation, lifecycle):
    return ((kind is None or item.kind == kind)
            and (operation is None or item.operation == operation)
            and (lifecycle is None or item.lifecycle == lifecycle))
