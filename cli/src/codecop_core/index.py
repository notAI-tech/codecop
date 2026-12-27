"""The stored code index behind the search tool and the prompt hook: one SQLite file per checkout in CodeCop's state
folder, never inside it and never sent anywhere.

Per file, keyed by its content hash: the definitions the grammar wheels' own tags.scm find (name, kind, lines, the
line with the name, the first doc lines) and the references by name with the definition each sits in. Names are
matched by name, never resolved. FTS5, when this Python's SQLite has it, ranks a question in plain words over each
name's parts, its signature, its doc lines and its path. Refreshed on use: only files whose size or time changed are
read again, only files whose content changed are parsed again, and a deleted file leaves the index. The search tool
waits for the index; the prompt hook never does (quick).
"""
import fcntl
import hashlib
import multiprocessing
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from itertools import groupby
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from . import frozen, home, inventory, scope
from .contracts import Setting, Settings
from .scope import LIMIT
from .search import GRAMMARS, NOT_ENCLOSING, parts, split, tags

SCHEMA = """
create table if not exists files (id integer primary key, path text unique, stat text, hash text, lines integer);
create table if not exists defs (id integer primary key, file integer, name text, kind text, start integer,
                                 end integer, line integer, sig text, doc text);
create table if not exists refs (file integer, name text, line integer, def integer);
create index if not exists defs_name on defs(name);
create index if not exists defs_nocase on defs(name collate nocase);
create index if not exists defs_file on defs(file);
create index if not exists refs_name on refs(name);
create index if not exists refs_def on refs(def);
create index if not exists refs_file on refs(file);
create table if not exists settings (file integer, name text, line integer, fallback text, flag integer);
create index if not exists settings_file on settings(file);
create table if not exists meta (key text primary key, value text);
"""
FTS = "create virtual table if not exists words using fts5(parts, sig, doc, path, tokenize='porter unicode61')"
VERSION = "7"  # a change to what is stored empties older indexes
SMALL = 200  # files the prompt hook may parse itself; more, and it starts the build apart and gives nothing


def place(root):
    return home.state_dir() / "index" / (hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:24] + ".sqlite")


class Index(sqlite3.Connection):
    fts = False  # this Python's SQLite has FTS5


def connect(root, timeout=5.0):
    path = place(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=timeout, factory=Index)
    db.execute("pragma journal_mode=wal")
    db.executescript(SCHEMA)
    try:
        db.execute(FTS)
        db.fts = True
    except sqlite3.OperationalError:  # this Python's SQLite has no FTS5: plain name matching only
        db.fts = False
    db.rebuild = db.execute("select value from meta where key = 'version'").fetchone() != (VERSION,)
    if db.rebuild:
        with db:
            if "lines" not in {r[1] for r in db.execute("pragma table_info(files)")}:
                db.execute("alter table files add column lines integer")
            for table in ("files", "defs", "refs", "settings") + ("words",) * db.fts:
                db.execute(f"delete from {table}")
            db.execute("insert or replace into meta values ('version', ?)", (VERSION,))
    return db


SOURCE = GRAMMARS.keys() | {"." + ext for ext in inventory._RULES if ext != "*"} | {".sh"}


def settings(root, descriptions, *, wait=True):
    """One entry per exact name, in stable order even after parallel or incremental builds."""
    db = ready(root) if wait else quick(root)
    if db is None:
        return None
    with closing(db):
        rows = db.execute("""select name, path, line, fallback, flag from settings s join files f on f.id=s.file
                             order by name, path, line, fallback""")
        entries = []
        for name, group in groupby(rows, lambda r: r[0]):
            reads = list(group)
            entries.append(Setting(name, any(r[4] for r in reads), tuple(dict.fromkeys(r[1:4] for r in reads)),
                                   descriptions.get(name, "")))
        return Settings(tuple(entries))


def listing(root):
    """{path: stat} of the regular files the index reads, as frozen.py lists them in the working tree."""
    names = frozen.paths(SimpleNamespace(root=root), SimpleNamespace(mode="working", head=None))
    out = {}
    for rel in names:
        if Path(rel).suffix in SOURCE and not frozen.excluded(rel):
            try:
                s = os.lstat(Path(root) / rel)  # a link is never followed out of the checkout
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode) and s.st_size <= LIMIT:
                out[rel] = f"{s.st_mtime_ns}:{s.st_size}"
    return out


def stale(db, root):
    """(files to read again, paths gone, {path: stat}) against what is stored."""
    now, known = listing(root), dict(db.execute("select path, stat from files"))
    return [p for p, s in now.items() if known.get(p) != s], [p for p in known if p not in now], now


def doc(lines, d):
    """The first doc lines of a definition: a docstring under it, or the comment right above it; '' when none."""
    for s in lines[d[4]:d[4] + 3]:  # a Python docstring sits under the name's line
        s = s.strip()
        if s.startswith(('"""', "'''", 'r"""')):
            return s.strip("r\"' ")[:160]
        if s and not s.endswith((":", "(", ",")):
            break
    above, n = [], d[2] - 2
    while n >= 0 and len(above) < 4:
        s = lines[n].strip()
        if not s.startswith(("#", "//", "/*", "*", "--")) or s.startswith(("#[", "#include", "#define")):
            break
        if text := s.lstrip("#/*-! ").rstrip("*/ "):
            above.insert(0, text)
        n -= 1
    return " ".join(above[-2:])[:160]


def extract(job):
    """One file read and parsed: (path, stat, hash, lines, definitions, references, reads) or None when it cannot be read.
    definitions: (name, kind, start, end, line, signature, doc); references: (name, line, index of the innermost
    function or class they sit in, or None). With the stored hash unchanged: definitions None, nothing parsed."""
    root, rel, known, now = job
    try:
        data = (Path(root) / rel).read_bytes()
    except OSError:
        return None
    digest = hashlib.sha1(data).hexdigest()
    if digest == known or frozen.reason(data):  # unchanged, or large, binary or generated: listed, never parsed
        return rel, now, digest, None, None if digest == known else [], [], []
    text = data.decode(errors="replace")
    lines = split(text)
    reads = [] if inventory._IGNORE.search(rel) else [
        (name, n, default, flag) for n, line in enumerate(lines, 1)
        for name, default, flag in inventory.settings(line)]
    defs, refs = tags(text, Path(rel).suffix)
    if defs is None:
        return rel, now, digest, len(lines), [], [], reads
    rows = [(d[0], d[1], d[2], d[3], d[4], lines[d[4] - 1].strip()[:160] if d[4] <= len(lines) else d[0], doc(lines, d))
            for d in defs]
    inner = {}  # line -> the innermost block's index: outer blocks first, inner ones paint over them
    blocks = sorted(((i, d) for i, d in enumerate(defs) if d[1] not in NOT_ENCLOSING), key=lambda x: x[1][2] - x[1][3])
    for i, d in blocks:
        for line in range(d[2], d[3] + 1):
            inner[line] = i
    return rel, now, digest, len(lines), rows, [(name, line, inner.get(line)) for line, name in refs], reads


def store(db, got):
    rel, now, digest, lines, rows, refs, reads = got
    row = db.execute("select id from files where path = ?", (rel,)).fetchone()
    if rows is None:  # same content, new time
        db.execute("update files set stat = ? where id = ?", (now, row[0]))
        return
    if row:
        drop(db, row[0])
        db.execute("update files set stat = ?, hash = ?, lines = ? where id = ?", (now, digest, lines, row[0]))
        fid = row[0]
    else:
        fid = db.execute("insert into files (path, stat, hash, lines) values (?,?,?,?)", (rel, now, digest, lines)).lastrowid
    db.executemany("insert into settings values (?,?,?,?,?)", [(fid, *read) for read in reads])
    ids, path = [], re.sub(r"[/._-]", " ", rel)
    for name, kind, start, end, line, sig, text in rows:
        i = db.execute("insert into defs (file, name, kind, start, end, line, sig, doc) values (?,?,?,?,?,?,?,?)",
                       (fid, name, kind, start, end, line, sig, text)).lastrowid
        ids.append(i)
        words = parts(name)
        if db.fts:
            db.execute("insert into words (rowid, parts, sig, doc, path) values (?,?,?,?,?)", (i, " ".join(words), sig, text, path))
    db.executemany("insert into refs values (?,?,?,?)", [(fid, name, line, None if k is None else ids[k]) for name, line, k in refs])


def drop(db, fid):
    db.execute("delete from settings where file = ?", (fid,))
    if db.fts:
        db.execute("delete from words where rowid in (select id from defs where file = ?)", (fid,))
    db.execute("delete from defs where file = ?", (fid,))
    db.execute("delete from refs where file = ?", (fid,))


def refresh(db, root, todo=None, workers=1):
    """Bring the index up to the working tree, in one transaction."""
    todo, gone, now = todo or stale(db, root)
    known = dict(db.execute("select path, hash from files"))
    jobs = [(str(root), rel, known.get(rel), now[rel]) for rel in todo]
    with db:
        for rel in gone:
            if fid := db.execute("select id from files where path = ?", (rel,)).fetchone():
                drop(db, fid[0])
                db.execute("delete from files where id = ?", fid)
        if workers > 1 and len(jobs) > SMALL:
            with multiprocessing.get_context("fork").Pool(workers) as pool:
                for got in pool.imap_unordered(extract, jobs, chunksize=16):
                    if got:
                        store(db, got)
        else:
            for got in map(extract, jobs):
                if got:
                    store(db, got)


def ready(root):
    """The checkout's index brought up to date here, waiting for any build of it first (the search tool)."""
    place(root).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(place(root).with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        db = connect(root)
        refresh(db, root, workers=max(1, min(8, (os.cpu_count() or 2) - 1)))
        return db


def quick(root):
    """The prompt hook's index, never waited for: None when there is none yet, a build runs, or more than SMALL files
    changed (then the build starts apart for the next prompt); else brought up to date here and returned."""
    if not place(root).exists():
        start(root)
        return None
    with open(place(root).with_suffix(".lock"), "a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None  # a build runs
        db = connect(root, timeout=0)
        if not db.rebuild:  # a version change leaves a full build for the background worker
            todo = stale(db, root)
            if len(todo[0]) <= SMALL:
                refresh(db, root, todo)
                return db
        db.close()
    start(root)
    return None


def growth_and_copies(db, files, sizes, root, base):
    """Unusually long files that grew and names added here already defined elsewhere."""
    lengths = [(p, n) for p, n in db.execute("select path, lines from files where lines > 0 order by lines desc, path")
               if Path(p).suffix in GRAMMARS and not inventory._IGNORE.search(p)]
    usual = median(n for _, n in lengths) if lengths else 0
    existing = {f.path for f in files if not f.new}
    for rank, (path, now) in enumerate(lengths[:10], 1):
        added, removed = sizes.get(path) or (0, 0)
        before = now - added + removed
        if path in existing and 0 < before < now and now >= 2 * usual:
            yield dict(path=path, rank=rank, before=before, after=now)

    # Some grammars tag methods as functions. Exclude enclosed definitions on both sides.
    candidates = """select name, kind, line, file, start from defs where file = (select id from files where path = ?)
                    and kind in ('function','class','constant') order by line"""
    enclosed = "select 1 from defs where file = ? and start < ? and end >= ? limit 1"
    copies = """select f.path, min(d.line) from defs d join files f on f.id = d.file
                where d.name = ? and d.kind = ? and d.file != ? and not exists
                (select 1 from defs o where o.file = d.file and o.start < d.start and o.end >= d.line)
                group by f.path order by f.path"""
    seen = set()
    for f in files:
        path = f.path
        if inventory._IGNORE.search(path):
            continue
        prior = set() if f.new else None
        for name, kind, line, fid, start in db.execute(candidates, (path,)):
            if name == "main" or (name, kind) in seen or not any(a <= line <= b for a, b in f.ranges):
                continue
            if kind == "constant" and (name.upper() != name or name.startswith("__") and name.endswith("__")):
                continue
            if db.execute(enclosed, (fid, start, line)).fetchone():
                continue
            others = [(p, n) for p, n in db.execute(copies, (name, kind, fid)) if not inventory._IGNORE.search(p)]
            if 1 <= len(others) <= 2:
                if prior is None:
                    text = scope.read(root, path, base).decode(errors="replace")
                    prior = {d[0] for d in tags(text, Path(path).suffix)[0] or ()}
                if name in prior:
                    continue
                seen.add((name, kind))
                other, at = others[0]
                yield dict(path=path, line=line, name=name, other=other, at=at)


def start(root):
    """Start the build apart, unless one runs or one failed in the last ten minutes."""
    base = place(root)
    base.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    failed = base.with_suffix(".failed")
    if failed.exists() and time.time() - failed.stat().st_mtime < 600:
        return
    with open(base.with_suffix(".lock"), "a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
    subprocess.Popen([sys.executable, "-I", "-c", BUILD, str(Path(__file__).resolve().parent.parent), str(root)],
                     cwd=base.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


# The build apart: isolated (-I) and run from the state folder, so nothing in the checkout stands in for a module.
BUILD = "import sys; sys.path.insert(0, sys.argv[1]); from codecop_core.index import build; build(sys.argv[2])"


def build(root):
    """The build apart: it waits for any other build of this checkout, then parses what is still stale on up to eight
    cores. A failure is marked beside the index, so that the hook starts none for a while."""
    failed = place(root).with_suffix(".failed")
    with open(place(root).with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        try:
            refresh(connect(root, timeout=30), root, workers=max(1, min(8, (os.cpu_count() or 2) - 1)))
        except BaseException:
            failed.touch()
            raise
        failed.unlink(missing_ok=True)
