"""The per-file cache (filecache.py): a kept entry is used only for the same pass, settings, code, file content and
answers of the lookups it made in other files; a warm run returns exactly what a run without the cache returns; a store
that cannot be read is ignored; the size cap drops the entries used longest ago; two writers leave a whole store. Then
each cached discovery pass on invented repositories: cache off, cold, warm, and after a change to a file another file's
result depends on."""

import gzip
import json
import os
from pathlib import Path

import pytest

from codecop import filecache
from codecop.discover import LANG_BY_EXT
from codecop.discover.base import READ
from codecop.kinds import pipeline


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.delenv(filecache.ENV, raising=False)
    monkeypatch.delenv(filecache.ENV_MB, raising=False)
    yield
    filecache._ACTIVE = None
    filecache._OUTER.clear()
    filecache._RECORDING.clear()


def store_at(path: Path, settings="s") -> filecache.Store:
    return filecache.Store(path, settings)


# --- the store ------------------------------------------------------------------------------------------------------------

def test_put_get_round_trip_and_values_json_would_change_are_not_kept(tmp_path):
    st = store_at(tmp_path / "c.json.gz")
    k = st.key("p", "a.py", filecache.blob("x = 1\n"))
    assert st.get(k) is filecache.MISS
    v = [{"file": "a.py", "line": 1, "ok": True, "n": 1.5, "none": None}]
    assert st.put(k, v) == v and st.get(k) == v
    got = st.get(k)
    got[0]["line"] = 99
    assert st.get(k)[0]["line"] == 1, "each get is a fresh copy: a caller's change never reaches the store"
    for bad in ([("a", 1)], {1: "a"}, {"s": {1, 2}}, [1, True], {"a": 1.0}):
        k2 = st.key("p", "b.py", filecache.blob(repr(bad)))
        if bad == [1, True] or bad == {"a": 1.0}:
            assert st.put(k2, bad) == bad      # JSON keeps bool and float apart: kept
            continue
        assert st.put(k2, bad) is bad and st.get(k2) is filecache.MISS, f"not kept: {bad!r}"


def test_key_holds_pass_settings_path_content_and_extra(tmp_path):
    st = store_at(tmp_path / "c.json.gz")
    base = st.key("p", "a.py", "h1", {"x": 1})
    assert len({base, st.key("q", "a.py", "h1", {"x": 1}), st.key("p", "b.py", "h1", {"x": 1}), st.key("p", "a.py", "h2", {"x": 1}),
                st.key("p", "a.py", "h1", {"x": 2}), store_at(tmp_path / "d.json.gz", "other").key("p", "a.py", "h1", {"x": 1})}) == 6
    assert filecache.blob("hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a", "git's blob id of the same bytes"


def test_saved_store_loads_and_another_stamp_or_format_is_not_trusted(tmp_path, monkeypatch):
    p = tmp_path / "c.json.gz"
    st = store_at(p)
    k = st.key("p", "a.py", "h")
    st.put(k, {"v": 1})
    st.save()
    assert store_at(p).get(k) == {"v": 1}
    monkeypatch.setattr(filecache, "_STAMP", "another-version-of-the-code")
    assert store_at(p).get(k) is filecache.MISS, "entries of other code are never used"
    monkeypatch.setattr(filecache, "_STAMP", None)
    doc = json.loads(gzip.decompress(p.read_bytes()))
    doc["format"] = 999
    p.write_bytes(gzip.compress(json.dumps(doc).encode()))
    assert store_at(p).get(k) is filecache.MISS


@pytest.mark.parametrize("damage", [b"", b"not gzip at all", "truncated", "not json", "not an object"])
def test_a_damaged_store_is_ignored_and_written_again(tmp_path, damage):
    p = tmp_path / "c.json.gz"
    st = store_at(p)
    k = st.key("p", "a.py", "h")
    st.put(k, [1])
    st.save()
    whole = p.read_bytes()
    data = {"truncated": whole[: len(whole) // 2], "not json": gzip.compress(b"{nope"),
            "not an object": gzip.compress(b"[1, 2]")}.get(damage, damage)
    p.write_bytes(data)
    st2 = store_at(p)
    assert st2.get(k) is filecache.MISS
    st2.put(k, [2])
    st2.save()
    assert store_at(p).get(k) == [2]


def test_size_cap_drops_the_entries_used_longest_ago(tmp_path):
    p = tmp_path / "c.json.gz"
    st = store_at(p)
    keys = [st.key("p", f"f{i}.py", "h") for i in range(10)]
    for i, k in enumerate(keys):
        st.put(k, "x" * 1000)
        st.entries[k][0] = st.now - 100 + i     # f0 used longest ago, f9 last
    st.save(max_bytes=5 * 1100)
    kept = store_at(p)
    assert [k for k in keys if kept.get(k) is not filecache.MISS] == keys[-5:]


def test_entries_no_run_used_for_a_month_are_dropped(tmp_path):
    p = tmp_path / "c.json.gz"
    st = store_at(p)
    old, new = st.key("p", "a.py", "h1"), st.key("p", "a.py", "h2")
    st.put(old, [1])
    st.put(new, [2])
    st.entries[old][0] = st.now - (filecache.MAX_AGE_DAYS + 1) * 86400
    st.save()
    kept = store_at(p)
    assert kept.get(old) is filecache.MISS and kept.get(new) == [2]


def test_two_writers_merge_and_each_write_is_whole(tmp_path):
    p = tmp_path / "c.json.gz"
    a, b = store_at(p), store_at(p)
    ka, kb = a.key("p", "a.py", "h"), b.key("p", "b.py", "h")
    a.put(ka, ["a"])
    b.put(kb, ["b"])
    a.save()
    b.save()
    both = store_at(p)
    assert both.get(ka) == ["a"] and both.get(kb) == ["b"]
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")], "no temporary file left"


def test_off_switch_path_and_cached_without_a_store(tmp_path, monkeypatch):
    monkeypatch.setenv(filecache.ENV, "off")
    assert filecache.begin(tmp_path) is None and filecache.cached("p", "a.py", "x", lambda: [1]) == [1]
    monkeypatch.setenv(filecache.ENV, str(tmp_path / "here.json.gz"))
    st = filecache.begin(tmp_path)
    assert st is not None and st.path == tmp_path / "here.json.gz"
    calls = []
    assert filecache.cached("p", "a.py", "x", lambda: calls.append(1) or [1]) == [1]
    assert filecache.finish()["kept"] == 1
    filecache.begin(tmp_path)
    assert filecache.cached("p", "a.py", "x", lambda: calls.append(1) or [1]) == [1] and len(calls) == 1
    filecache.finish()
    monkeypatch.delenv(filecache.ENV)
    from codecop import statedir
    assert filecache.path_for(tmp_path) == statedir.file(tmp_path, filecache.FILE)


def test_a_run_inside_another_keeps_the_outer_store(tmp_path, monkeypatch):
    monkeypatch.setenv(filecache.ENV, str(tmp_path / "outer.json.gz"))
    outer = filecache.begin(tmp_path)
    monkeypatch.setenv(filecache.ENV, str(tmp_path / "inner.json.gz"))
    inner = filecache.begin(tmp_path / "other")
    assert filecache.active() is inner and inner is not outer
    filecache.finish()
    assert filecache.active() is outer, "the outer run goes on with its own store"
    filecache.cached("p", "a.py", "x", lambda: [1])
    assert filecache.finish()["kept"] == 1 and filecache.active() is None


def test_stamp_covers_every_file_of_the_package(tmp_path):
    pkg = tmp_path / "pkg"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "a.py").write_text("x = 1\n")
    (pkg / "sub" / "rules.json").write_text("{}")
    one = filecache._stamp_of(pkg)
    (pkg / "sub" / "rules.json").write_text('{"a": 1}')
    two = filecache._stamp_of(pkg)
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "a.cpython.pyc").write_bytes(b"\0")
    assert one != two and filecache._stamp_of(pkg) == two, "a data file counts, a compiled cache does not"


def test_probes_are_asked_again_before_an_entry_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv(filecache.ENV, str(tmp_path / "c.json.gz"))
    other = {"limit": 10}
    look = {"limit": lambda name: other[name]}
    runs = []

    def compute():
        runs.append(1)
        outer_value = filecache.cached("inner", "b.py", "B", lambda: [filecache.probe("limit", look["limit"], "limit")], probes=look)
        return {"limit": outer_value[0]}

    for expect, n in ((10, 1), (10, 1), (20, 2), (20, 2)):
        other["limit"] = expect
        filecache.begin(tmp_path)
        assert filecache.cached("outer", "a.py", "A", compute, probes=look) == {"limit": expect}
        filecache.finish()
        assert len(runs) == n
    filecache.begin(tmp_path)
    assert filecache.cached("outer", "a.py", "A", compute, probes={}) == {"limit": 20}, "a lookup it cannot ask: computed again"
    filecache.finish()
    assert len(runs) == 3


# --- the cached passes, end to end on invented repositories -----------------------------------------------------------------

def sites(root: Path, kinds: list[str], cache) -> tuple[dict, dict | None]:
    """The kinds' raw sites of `root`: cache 'off' or a store path."""
    os.environ[filecache.ENV] = "off" if cache == "off" else str(cache)
    try:
        READ.begin(None)
        by_lang: dict = {}
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            lang = LANG_BY_EXT.get(p.suffix)
            if p.is_file() and lang:
                by_lang.setdefault(lang, []).append(rel)
        filecache.begin(root, {"test": 1})
        raw = pipeline.raw_sites(root, by_lang, kinds, None)
        return json.loads(json.dumps(raw)), filecache.finish()
    finally:
        os.environ.pop(filecache.ENV, None)


def write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def same_off_cold_warm_changed(tmp_path, files, kinds, change, *, dependent: str, reused: bool = True):
    """Off, cold and warm agree; after `change` the warm run agrees with a run without the cache and the site of
    `dependent` (a file that did not change) moved with the file it reads from."""
    root = tmp_path / "repo"
    write(root, files)
    store = tmp_path / "c.json.gz"
    off, _ = sites(root, kinds, "off")
    cold, c1 = sites(root, kinds, store)
    warm, c2 = sites(root, kinds, store)
    assert off == cold == warm
    assert c1["hits"] == 0 and c1["kept"] > 0 and c2["misses"] == 0 and c2["hits"] == c1["kept"], (c1, c2)
    write(root, change)
    off2, _ = sites(root, kinds, "off")
    warm2, c3 = sites(root, kinds, store)
    assert warm2 == off2, "after a change the cache gives what a run without it gives"
    assert (c3["hits"] > 0) is reused, "files the change does not reach are reused (unless every key holds what changed)"
    dep = lambda raw: [s for k in kinds for s in raw[k] if s["file"] == dependent]
    assert dep(off2) != dep(off), "the dependent file's sites changed with the file it reads from (the test means something)"
    return off2


def test_regex_imported_pattern_change_reaches_the_file_that_uses_it(tmp_path):
    files = {"pkg/__init__.py": "",
             "pkg/pats.py": "import re\nWORD = re.compile(r'[a-z]+')\nUNUSED = re.compile(r'x+')\n",
             "pkg/use.py": "import re\nfrom pkg.pats import WORD\n\ndef find(s):\n    return WORD.findall(s)\n\n"
                           "def other(s):\n    return re.search(r'(a+)+b', s)\n",
             "web/a.ts": "export function t(s: string) { return /a+b/.test(s); }\n"}
    out = same_off_cold_warm_changed(tmp_path, files, ["regex"], {"pkg/pats.py": "import re\nWORD = re.compile(r'[0-9]+')\nUNUSED = re.compile(r'x+')\n"},
                                     dependent="pkg/use.py")
    assert any(s["file"] == "pkg/use.py" and s["pattern"] == "[0-9]+" for s in out["regex"])


def test_regex_a_second_definition_elsewhere_changes_the_import_reading(tmp_path):
    files = {"a.py": "import re\nP = re.compile(r'a+')\n",
             "b.py": "import re\nfrom a import P\n\ndef f(s):\n    return P.match(s)\n",
             "c.py": "x = 1\n"}
    # a second module-level P: the import is no longer the one definition, so b.py's site is read differently
    same_off_cold_warm_changed(tmp_path, files, ["regex"], {"c.py": "import re\nP = re.compile(r'c+')\n"}, dependent="b.py")


LOOP_MAIN = '''import json
from fastapi import FastAPI, Request
from app.helpers import parse
from app.limits import MAX_BODY_BYTES

app = FastAPI()


@app.post("/docs")
async def upload(request: Request):
    body = await request.body()
    return parse(body)


@app.post("/notes")
async def notes(request: Request):
    data = await request.body()
    if len(data) > MAX_BODY_BYTES:
        raise ValueError("too large")
    return json.loads(data)
'''


def test_loop_helper_in_another_file_is_looked_up_again(tmp_path):
    files = {"app/__init__.py": "", "app/main.py": LOOP_MAIN,
             "app/helpers.py": "import json\n\n\ndef parse(raw):\n    return json.loads(raw)\n",
             "app/limits.py": "MAX_BODY_BYTES = 4000\n", "app/other.py": "async def ping():\n    return 1\n"}
    same_off_cold_warm_changed(tmp_path, files, ["loop"],
                               {"app/helpers.py": "import base64\n\n\ndef parse(raw):\n    return base64.b64decode(raw)\n"},
                               dependent="app/main.py")


def test_loop_imported_limit_change_reaches_the_handler(tmp_path):
    files = {"app/__init__.py": "", "app/main.py": LOOP_MAIN,
             "app/helpers.py": "import json\n\n\ndef parse(raw):\n    return json.loads(raw)\n",
             "app/limits.py": "MAX_BODY_BYTES = 4000\n"}
    out = same_off_cold_warm_changed(tmp_path, files, ["loop"], {"app/limits.py": "MAX_BODY_BYTES = 9000\n"}, dependent="app/main.py")
    assert any(s.get("bound") == 9000 for s in out["loop"])


CALLS_A = '''import requests


def fetch_all(urls):
    out = []
    for u in urls:
        out.append(requests.get(u))
    return out


async def handler(url):
    return requests.get(url, timeout=5)
'''


def test_calls_repository_wide_timeout_setting_is_in_the_key(tmp_path):
    files = {"a.py": CALLS_A, "b.py": "import socket\n\nx = 1\n"}
    same_off_cold_warm_changed(tmp_path, files, ["calls"], {"b.py": "import socket\n\nsocket.setdefaulttimeout(10)\n"}, dependent="a.py")


HELPER = '''import requests


def load_page(url):
    return requests.get(url, timeout=5)
'''

LOOP_USE = '''import requests
from helpers import load_page


def all_pages(urls):
    out = []
    for u in urls:
        out.append(load_page(u))
    return out
'''


def test_calls_one_hop_helper_changed_in_another_file(tmp_path):
    files = {"helpers.py": HELPER, "use.py": LOOP_USE, "other.py": "import requests\n\n\ndef one():\n    return requests.get('x', timeout=1)\n"}
    # the helper no longer makes the call: the loop in use.py is no longer a site
    same_off_cold_warm_changed(tmp_path, files, ["calls"], {"helpers.py": "import requests\n\n\ndef load_page(url):\n    return url\n"},
                               dependent="use.py")


UNLISTED = '''from vectordb import Store


def search(q):
    store = Store(path="/var/data/index")
    return store.query(q)
'''


def test_calls_unlisted_package_becomes_the_repositorys_own(tmp_path):
    files = {"app/search.py": UNLISTED, "app/other.py": "from chroma import Client\n\n\ndef f():\n    return Client(host='db')\n"}
    # a folder named like the package appears: the class is the repository's own, no longer a third-party handle
    same_off_cold_warm_changed(tmp_path, files, ["calls"], {"vectordb/__init__.py": "class Store:\n    pass\n"}, dependent="app/search.py")


SETUP_APP = '''import json
from fastapi import FastAPI

app = FastAPI()


@app.get("/a")
async def a(payload: dict):
    with open("config/app.json") as fh:
        cfg = json.load(fh)
    return cfg
'''


def test_setup_size_of_a_parsed_file_is_looked_up_again(tmp_path):
    files = {"app/main.py": SETUP_APP, "app/config/app.json": json.dumps({"k": list(range(50))}), "app/other.py": "import jinja2\n\n\nasync def g():\n    return jinja2.Template('<b>{{ x }}</b>')\n"}
    out = same_off_cold_warm_changed(tmp_path, files, ["setup"], {"app/config/app.json": json.dumps({"k": list(range(5000))})},
                                     dependent="app/main.py")
    assert any((s.get("shape") or {}).get("bytes") == len(json.dumps({"k": list(range(5000))})) for s in out["setup"])


TX = '''from django.db import transaction


def move(a, b):
    with transaction.atomic():
        a.save()
        b.save()
'''


def test_transaction_shapes_off_cold_warm(tmp_path):
    root = tmp_path / "repo"
    write(root, {"app/tx.py": TX, "app/other.py": "def f():\n    return 1  # commit\n"})
    store = tmp_path / "c.json.gz"
    off, _ = sites(root, ["transaction"], "off")
    assert off["transaction"], "the test reads something"
    assert sites(root, ["transaction"], store)[0] == off == sites(root, ["transaction"], store)[0]
    write(root, {"app/tx.py": TX.replace("b.save()", "b.save()\n        a.refresh_from_db()")})
    warm, c = sites(root, ["transaction"], store)
    assert warm == sites(root, ["transaction"], "off")[0] and c["hits"] == 1


def test_resultset_off_cold_warm(tmp_path):
    root = tmp_path / "repo"
    q = "def rows(cur):\n    cur.execute('SELECT id FROM users')\n    return len(cur.fetchall())\n"
    write(root, {"a.py": q, "b.py": q.replace("users", "orders")})
    store = tmp_path / "c.json.gz"
    off, _ = sites(root, ["resultset"], "off")
    assert off["resultset"], "the test reads something"
    assert sites(root, ["resultset"], store)[0] == off
    warm, c = sites(root, ["resultset"], store)
    assert warm == off and c["misses"] == 0


def steady(inv: dict) -> dict:
    """The inventory without what a run's clock writes (its time, the seconds discovery and its trace took)."""
    inv.pop("generated_at", None)
    inv["summary"].pop("seconds", None)
    origins = inv["summary"].get("origins") or {}
    origins.pop("seconds", None)
    (origins.get("loops") or {}).pop("seconds", None)
    return inv


def test_whole_discover_same_inventory_off_cold_warm(tmp_path, monkeypatch):
    from codecop.discover import discover
    root = tmp_path / "repo"
    write(root, {"app/__init__.py": "", "app/main.py": LOOP_MAIN, "app/helpers.py": "import json\n\n\ndef parse(raw):\n    return json.loads(raw)\n",
                 "app/limits.py": "MAX_BODY_BYTES = 4000\n", "app/q.py": "import re\nP = re.compile(r'a+')\n\ndef q(db, s):\n"
                 "    db.execute('SELECT id FROM users WHERE name = %s', (s,))\n    return P.match(s)\n"})
    os.system(f"cd {root} && git init -q && git add -A && git -c user.name=t -c user.email=t@t commit -qm init")

    def run(cache):
        monkeypatch.setenv(filecache.ENV, cache)
        return steady(discover(root))
    off = run("off")
    assert run(str(tmp_path / "c.json.gz")) == off == run(str(tmp_path / "c.json.gz"))
    assert (tmp_path / "c.json.gz").exists()


def test_sql_constant_from_another_file_reaches_the_call_site(tmp_path, monkeypatch):
    """The Python SQL extractor: a query constant defined in one file and sent in another; the constant changes, the
    call site's statement changes with it, and everything else is read from the cache."""
    from codecop.discover import discover
    root = tmp_path / "repo"
    write(root, {"app/__init__.py": "", "app/queries.py": "USERS_BY_NAME = 'SELECT id FROM users WHERE name = %s'\n",
                 "app/db.py": "import psycopg\nfrom app.queries import USERS_BY_NAME\n\n\ndef find(conn, name):\n"
                              "    return conn.execute(USERS_BY_NAME, (name,))\n",
                 "app/other.py": "import psycopg\n\n\ndef count(conn):\n    return conn.execute('SELECT count(*) FROM orders')\n"})

    def run(cache):
        monkeypatch.setenv(filecache.ENV, cache)
        return steady(discover(root))
    store = str(tmp_path / "c.json.gz")
    off = run("off")
    assert run(store) == off == run(store)
    write(root, {"app/queries.py": "USERS_BY_NAME = 'SELECT id, email FROM users WHERE name = %s'\n"})
    off2 = run("off")
    assert run(store) == off2
    sql = lambda inv: sorted(str(s.get("sql") or "") for s in inv["call_sites"] if s["file"] == "app/db.py")
    assert sql(off2) != sql(off) and any("email" in q for q in sql(off2))


def test_the_kinds_selected_and_the_trace_settings_are_not_part_of_the_key(tmp_path, monkeypatch):
    """A scan passes its kind selection (--only/--skip) to discovery; `codecop discover` passes none: the same entries."""
    from codecop.discover import discover
    root = tmp_path / "repo"
    write(root, {"a.py": "import re\nP = re.compile(r'a+')\n\ndef f(s):\n    return P.match(s)\n"})
    monkeypatch.setenv(filecache.ENV, str(tmp_path / "c.json.gz"))
    hits = []
    real = filecache.finish
    monkeypatch.setattr(filecache, "finish", lambda: hits.append(real()) or hits[-1])
    discover(root, kinds=["regex"])
    discover(root, settings={"origins": {"max_depth": 3}, "outbound": {"max_calls": 10}})
    discover(root, kinds=["regex", "calls"], settings={"max_variants": 5})
    assert hits[0]["kept"] > 0 and hits[1]["hits"] == hits[0]["kept"], "another selection and trace settings: reused"
    assert hits[2]["hits"] == 0, "a setting the extractors read: computed again"
