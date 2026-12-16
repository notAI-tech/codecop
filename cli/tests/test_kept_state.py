"""What a change keeps: the event-loop question through an unchanged call (again._event_loop_through), State kept
(proofs/retention.py, expect.close_kept) and Key lifetimes (proofs/keylife.py). Small invented repositories; nothing of
them is run."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from codecop import proofs
from codecop.proofs import again as AG, change as CH, expect as EX, items as IT, keylife as K, refine as RF, rules


def repo(tmp: Path, base: dict, change: dict | None = None) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)

    def write(files):
        for p, t in files.items():
            f = tmp / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(t)

    def git(*a):
        subprocess.run(["git", "-C", str(tmp), *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    write(base)
    git("add", "-A")
    git("-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "base")
    write(change or {})
    return tmp


@pytest.fixture(autouse=True)
def _rules_only(monkeypatch, tmp_path):
    from codecop import proofs as P
    monkeypatch.setattr(P, "config_of", lambda root: ON)
    monkeypatch.setenv("CODECOP_PROVE_REFINE", "off")
    monkeypatch.setenv("CODECOP_STATE_DIR", str(tmp_path.parent / (tmp_path.name + "-state")))


ON = {"prove": {"retention": True, "key_life": True, "event_loop_through": True}}


def cands(root: Path) -> list[dict]:
    st = proofs.settings_of(ON)
    ch = CH.read(root, None, None, "", ())
    found = IT.discover(root, ch, st, {})
    return AG.candidates(root, ch, found, st, [])["candidates"]


# ---- (b) the event loop, through a call the change did not touch --------------------------------------------------------

STORE = ("import asyncio\nimport time\nimport uuid\n\n\nclass Store:\n    def __init__(self):\n        self._channels = {{}}\n"
         "        self._lock = asyncio.Lock()\n        self._ttl = 1800\n\n    def _prune(self):\n        cutoff = time.monotonic() - self._ttl\n"
         "        for sid, ch in list(self._channels.items()):\n            if ch < cutoff:\n                self._channels.pop(sid, None)\n\n"
         "    async def open_stream(self, kind):\n{extra}        async with self._lock:\n            self._prune()\n"
         "            sid = f'{{kind}}-{{uuid.uuid4()}}'\n            self._channels[sid] = time.monotonic()\n        return sid\n")


def test_an_unchanged_call_from_a_changed_async_function_into_a_whole_pass_is_raised_for_the_pick_only(tmp_path):
    root = repo(tmp_path, {"app/store.py": STORE.format(extra="")}, {"app/store.py": STORE.format(extra="        log = None\n")})
    got = [c for c in cands(root) if c.get("through")]
    assert [(c["check"], c["where"]) for c in got] == [("event_loop", "app/store.py:21")]
    assert got[0]["pick_only"] and "a line this change did not touch" in got[0]["ask"] and "while a lock is held" in got[0]["ask"]
    assert "every entry of `self._channels` (app/store.py:14)" in got[0]["ask"]
    # CodeCop's own order never asks it: only the pick may
    assert AG.pick_mechanical(got, 5, 0) == []
    doc = proofs.what_to_prove(root)
    assert not [it for it in doc["items"] if it.get("check") == "event_loop"]


@pytest.mark.parametrize("why,body", [
    ("a lookup, not a pass", STORE.replace("for sid, ch in list(self._channels.items()):\n            if ch < cutoff:",
                                           "for sid in [self._channels.get('x')]:\n            if sid:")),
    ("a fixed set nothing adds to", STORE.replace("            self._channels[sid] = time.monotonic()\n", "")),
    ("an object made per call (a graph)", STORE.replace("class Store:", "class Graph:")),
])
def test_not_raised_through(tmp_path, why, body):
    root = repo(tmp_path, {"app/store.py": body.format(extra="")}, {"app/store.py": body.format(extra="        log = None\n")})
    assert not [c for c in cands(root) if c.get("through")], why


# ---- (a) State kept ------------------------------------------------------------------------------------------------------

CLUSTER = ("class Cluster:\n    def __init__(self):\n        self._readers = {}\n        self._reader_ttl = {}\n\n"
           "    async def attach(self, binding, ttl):\n        key = 'n:' + binding\n        self._readers[key] = ttl\n"
           "        self._reader_ttl[key] = ttl\n        return key\n\n    def detach(self, key):\n        self._readers.pop(key, None)\n")


def test_a_dict_filled_per_call_and_never_emptied_is_asked_once(tmp_path):
    root = repo(tmp_path, {"app/__init__.py": ""}, {"app/cluster.py": CLUSTER})
    got = [c for c in cands(root) if c["check"] == "retention"]
    assert len(got) == 1 and got[0]["retain"]["coll"] == "self._reader_ttl" and got[0]["retain"]["removed"] == "never"
    assert "nothing removes it" in got[0]["ask"] and "How many are added per second" in got[0]["ask"]
    doc = proofs.what_to_prove(root)
    row = [it for it in doc["items"] if it.get("check") == "retention"]
    assert row and row[0]["change"] == "State kept" and list(row[0]["detail"]["form"]) == ["removed_by", "at", "most_held"]
    miss = [m["line"] for m in doc["expected"]["missing"]]
    assert any("how many entries are added to `self._reader_ttl` per second" in m for m in miss)


def test_kept_by_age_with_a_pass_on_every_call_reads_the_lifetime_from_the_code(tmp_path):
    root = repo(tmp_path, {"app/store.py": STORE.format(extra="")}, {"app/store.py": STORE.format(extra="        log = None\n")})
    got = [c for c in cands(root) if c["check"] == "retention"]
    assert len(got) == 1
    k = got[0]["retain"]
    assert (k["removed"], k["kept_s"], k["pass_fn"]) == ("age", 1800.0, "_prune") and k["pass_each"]
    assert "loses it only by age (kept 30 min, app/store.py:10)" in got[0]["ask"]


@pytest.mark.parametrize("why,text", [
    ("removed when its call ends", CLUSTER.replace("        self._readers.pop(key, None)\n", "        self._readers.pop(key, None)\n        self._reader_ttl.pop(key, None)\n")),
    ("capped by size", CLUSTER.replace("        self._readers.pop(key, None)\n", "        self._readers.pop(key, None)\n        if len(self._reader_ttl) > 100:\n"
                                       "            self._reader_ttl.clear()\n")),
    ("keyed by a kind, not a request", CLUSTER.replace("self._reader_ttl[key] = ttl", "self._reader_ttl[op] = ttl").replace("binding, ttl", "binding, ttl, op")),
])
def test_state_not_asked(tmp_path, why, text):
    root = repo(tmp_path, {"app/__init__.py": ""}, {"app/cluster.py": text})
    assert not [c for c in cands(root) if c["check"] == "retention"], why


def test_the_numbers_close_it_never_removed_grows_without_bound():
    row = {"kind": "check", "check": "retention", "detail": {"retain": {"name": "_reader_ttl", "coll": "self._reader_ttl", "cls": "Cluster",
                                                                         "file": "app/cluster.py", "line": 4, "removed": "never", "add_fn": "attach"}}}
    assert EX.kept_missing([row], [])
    note = {"id": "L-1", "status": "active", "kind": "expect", "basis": "", "value": rules.clean_expected(
        {"expected": {"item": "_reader_ttl", "kind": "cache", "where": "app/cluster.py#Cluster",
                      "lines": [rules.expected_line("added per second: 20", "user")]}})}
    EX.close_kept([row], [note])
    assert row["detail"]["closed"]["status"] == "not_shown"
    assert row["detail"]["closed"]["result"].startswith("Grows without bound: about 20 added a second") and "1,728,000 a day" in row["detail"]["closed"]["result"]
    assert EX.kept_missing([row], [note]) == []


def test_the_numbers_close_it_a_pass_timed_on_codecop_s_own_data():
    k = {"name": "_channels", "coll": "self._channels", "cls": "Store", "file": "app/store.py", "line": 8, "removed": "age", "add_fn": "open_stream",
         "kept_s": 1800.0, "kept_at": "app/store.py:11", "pass_at": "app/store.py:15", "pass_fn": "_prune", "pass_each": True}
    rate = {"id": "L-2", "status": "active", "kind": "expect", "basis": "", "value": rules.clean_expected(
        {"expected": {"item": "_channels", "kind": "cache", "where": "app/store.py#Store", "lines": [rules.expected_line("added per second: 100", "user")]}})}
    slow = {"kind": "check", "check": "retention", "detail": {"retain": dict(k)}}
    EX.close_kept([slow], [rate], timer=lambda n: 45.0)
    c = slow["detail"]["closed"]
    assert c["status"] == "not_shown" and c["result"].startswith("Holds up to 180,000 entries (100 a second × kept 30 min, read from the code at app/store.py:11)")
    assert "takes about 45 ms at that size" in c["result"]
    # 6 ms a pass, but once for each of 100 new entries a second: 600 ms of every second on the loop
    busy = {"kind": "check", "check": "retention", "detail": {"retain": dict(k)}}
    EX.close_kept([busy], [rate], timer=lambda n: 6.0)
    assert busy["detail"]["closed"]["status"] == "not_shown" and "100 times a second, about 600 ms of every second" in busy["detail"]["closed"]["result"]
    fast = {"kind": "check", "check": "retention", "detail": {"retain": dict(k)}}
    EX.close_kept([fast], [rate], timer=lambda n: 2.0)
    assert fast["detail"]["closed"]["status"] == "shown"


def test_one_pass_is_timed_on_a_dict_codecop_builds():
    from codecop.proofs import retention
    ms = retention.time_pass(20_000)
    assert ms is not None and 0 < ms < 2000


def test_the_retention_answer_is_one_of_the_choices():
    got = rules.answer_of("retention", {"removed_by": "by age", "at": "app/x.py:3", "most_held": "100/s x 1,800 s = 180,000"})
    assert got["removed_by"] == "by age"
    with pytest.raises(ValueError, match="removed_by"):
        rules.answer_of("retention", {"removed_by": "sometimes", "at": "app/x.py:3", "most_held": "not known"})


# ---- (c) Key lifetimes ---------------------------------------------------------------------------------------------------

LOG = ('import redis\n\nSCRIPT = """\nlocal holder = redis.call(\'GET\', KEYS[1])\nif holder and holder ~= ARGV[1] then\n    return false\nend\n'
       'redis.call(\'XADD\', KEYS[2], \'*\', \'m\', ARGV[2])\nredis.call(\'EXPIRE\', KEYS[2], ARGV[3])\n"""\n\n\nclass Log:\n'
       '    def __init__(self, r):\n        self.r = r\n        self._script = r.register_script(SCRIPT)\n\n'
       '    def _meta_key(self, sid):\n        return f"m:{sid}"\n\n    def _events_key(self, sid):\n        return f"e:{sid}"\n\n'
       '    def _lease_key(self, sid):\n        return f"lease:{sid}"\n\n'
       '    def open(self, sid):\n        meta = self._meta_key(sid)\n        self.r.hset(meta, mapping={"a": 1})\n        self.r.expire(meta, 1800)\n\n'
       '    def touch(self, sid):\n        self.r.expire(self._meta_key(sid), 1800)\n        self.r.expire(self._events_key(sid), 1800)\n\n'
       '    def append(self, sid, m):\n        key = self._events_key(sid)\n        self.r.xadd(key, {"m": m})\n        self.r.expire(key, 1800)\n\n'
       '    def claim(self, sid, token):\n        self.r.set(self._lease_key(sid), token, ex=300)\n\n'
       '    def write(self, sid, lease, m):\n        return self._script(keys=[lease.key, self._events_key(sid)], args=[lease.token, m, 1800])\n\n'
       '    def reset(self, sid):\n        self.r.set(self._events_key(sid), "x")\n')


def test_the_key_table_and_what_is_found():
    F = K.Families()
    F.read("app/log.py", LOG, changed=lambda p, n: True)
    by = {x["kind"]: x for x in K.findings(F)}
    assert by["pair"]["fam"] == "_events_key()" and by["pair"]["other"] == "_meta_key()" and by["pair"]["fn"] in ("append", "write")
    assert "which `touch` (app/log.py:33) renews along with it" in by["pair"]["words"]
    assert by["lease"]["fam"] == "_lease_key()" and "nothing renews it" in by["lease"]["words"]
    assert "lets a write through when the key is missing" in by["lease"]["words"]
    assert by["clears"]["at"] == "app/log.py:48"
    lines = K.table(F)
    ev = next(x for x in lines if x.startswith("`_events_key()`"))
    assert "xadd log.py:38" in ev and "EXPIRE in script SCRIPT" in ev and "a plain SET there clears the lifetime" in ev


@pytest.mark.parametrize("lang,path,text,want", [
    ("go", "x.go", 'import "github.com/redis/go-redis/v9"\nfunc Claim(ctx context.Context, id string) {\n\trdb.Set(ctx, "lock:"+id, 1, 30*time.Second)\n}\n'
                   'func Put(ctx context.Context, id string) {\n\trdb.Set(ctx, "sess:"+id, 1, 0)\n\trdb.Expire(ctx, "sess:"+id, time.Hour)\n}\n',
     {"lock:{}": ["set"], "sess:{}": ["clear", "set"]}),
    ("node", "x.ts", "import Redis from 'ioredis'\nasync function put(id) {\n  await redis.set(`sess:${id}`, 'v', 'EX', 60)\n  await redis.hset(`h:${id}`, 'a', 1)\n}\n",
     {"sess:{}": ["set"], "h:{}": ["write"]}),
    ("rust", "x.rs", 'use redis::AsyncCommands;\nasync fn put(c: &mut C, id: &str) {\n    c.set_ex(format!("k:{}", id), 1, 60).await;\n}\n',
     {"k:{}": ["set"]}),
])
def test_each_client_s_table(lang, path, text, want):
    F = K.Families()
    F.read(path, text, changed=lambda p, n: True)
    assert {f: [o["op"] for o in d["ops"]] for f, d in F.fam.items()} == want


def test_key_lifetimes_are_raised_for_the_pick_only_and_one_a_change(tmp_path):
    root = repo(tmp_path, {"app/__init__.py": ""}, {"app/log.py": LOG})
    got = [c for c in cands(root) if c["check"] == "key_life"]
    assert {c["keys"]["kind"] for c in got} >= {"pair", "lease"} and all(c["pick_only"] for c in got)
    assert AG.pick_mechanical(got, 5, 0) == []
    rows = [{"check": "key_life", "id": "a"}, {"check": "key_life", "id": "b"}, {"check": "event_loop", "id": "c"}]
    assert [r["id"] for r in RF.one_a_change([], rows)] == ["a", "c"]
    assert RF.one_a_change([{"check": "key_life"}], rows[1:2]) == []


def test_the_key_lifetime_answer():
    ok = rules.answer_of("key_life", {"renewed_at": "app/log.py:34", "result": "fixed", "why": "append renews both keys now"})
    assert ok["result"] == "fixed"
    with pytest.raises(ValueError, match="renewed_at"):
        rules.answer_of("key_life", {"renewed_at": "somewhere", "result": "fixed", "why": "x"})
    with pytest.raises(ValueError, match="why"):
        rules.answer_of("key_life", {"renewed_at": "nowhere", "result": "left", "why": "ok"})


def test_context_shows_the_key_table_for_the_folders_being_edited(tmp_path):
    root = repo(tmp_path, {"app/log.py": LOG})
    lines = K.context_lines(root, ["app/log.py"])
    assert any(x.startswith("`_meta_key()`") for x in lines)


def test_the_three_readers_are_quiet_by_default():
    st = proofs.settings_of({})
    assert (st["retention"], st["key_life"], st["event_loop_through"]) == (False, False, False)
