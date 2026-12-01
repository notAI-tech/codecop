"""The calls kind (kinds/calls): discovery per language and the rules that set sites aside, the stand-in server (counts,
round trip, never-answers mode), the harnesses on each runtime against it, verdicts that hold on a deliberately busy
machine, and the kind end to end: `codecop scan --only calls` measures, sets aside, asks the agent once for what the code
cannot show (with a `path:line` it checks), keeps "could not be judged" when unanswered, and `codecop mcp` answers.
CPython is required; Node and Go are used when installed (else their part is skipped)."""

import json
import multiprocessing
import os
import shutil
import socket
import time
import urllib.request
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import agentfacts, cli, kinds
from codecop.agent import AgentResult
from codecop.kinds.calls import extract, measure as M, rules
from codecop.kinds.calls.harness import Runtimes, pinned_versions
from codecop.kinds.calls.standin import StandIn

FAST = {"calls": 6, "runs": 3, "loopback_runs": 0, "rtt_ms": 20, "handlers": 8, "call_ms": 40, "block_runs": 2, "deadline_s": 3,
        "fix_timeout_s": 1, "provision": False}
HAS_GO, HAS_NODE = bool(shutil.which("go")), bool(shutil.which("node"))


def write(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def by(sites, scenario):
    return {(s["call"], s["line"]): s for s in sites if s["scenario"] == scenario}


# ---- discovery and rules --------------------------------------------------------------------------------------------------

PY = '''import time, subprocess, requests, httpx, asyncio
from aiohttp import ClientSession
from urllib.request import urlopen
_c = None
SESSION = requests.Session()

async def classify(text):
    async with httpx.AsyncClient(timeout=25.0) as client:
        return await client.post("https://x/classify", json={"t": text})

async def handler():
    subprocess.run(["git", "status"])
    time.sleep(0.2)
    time.sleep(0)
    await asyncio.to_thread(lambda: requests.get("https://x", timeout=3))
    requests.get("https://x")

def fetch_all(urls):
    return [requests.get(u, timeout=5) for u in urls]

def retry(url):
    for attempt in range(3):
        requests.get(url, timeout=1)
        time.sleep(1)

def get_client():
    global _c
    if _c is None:
        _c = httpx.Client()
    return _c

class Store:
    def __init__(self):
        self.http = httpx.Client()

def factory():
    return httpx.Client(), True

def cookies(c):
    with httpx.Client(cookies=c) as cl:
        return cl.get("https://x")

def no_timeout():
    SESSION.get("https://x")
    urlopen("https://x")
    urlopen("https://x", None, 5)
    requests.post("https://x", **{"timeout": 2})

async def session_per_request():
    async with ClientSession() as s:
        return await s.get("https://x")
'''


def test_python_discovery_finds_the_three_shapes_and_the_facts_that_set_them_aside(tmp_path):
    root = write(tmp_path, {"app/svc.py": PY})
    sites = extract.python_sites(root, ["app/svc.py"])
    cl = by(sites, "client_per_call")
    assert cl[("httpx.AsyncClient", 8)]["kwargs"] == {"timeout": 25.0} and not cl[("httpx.AsyncClient", 8)]["aside"]
    assert cl[("aiohttp.ClientSession", 50)]["aside"] == ""
    assert cl[("requests.get", 19)]["implicit"] and cl[("requests.get", 19)]["loop"] == "each"
    assert cl[("requests.get", 23)]["aside"] == "a retry, poll or pagination loop"
    assert cl[("httpx.Client", 29)]["aside"] in ("kept in a module global", "built once behind a guard")
    assert cl[("httpx.Client", 34)]["aside"].startswith("built in a start-up function")
    assert cl[("httpx.Client", 37)]["aside"].startswith("a factory")
    assert cl[("httpx.Client", 40)]["aside"] == "built with per-call cookies"
    bl = by(sites, "blocking_in_async")
    assert set(bl) == {("subprocess.run", 12), ("time.sleep", 13), ("time.sleep", 14), ("requests.get", 15), ("requests.get", 16)}
    assert bl[("time.sleep", 13)]["sleep_s"] == 0.2 and bl[("time.sleep", 14)]["aside"] == "sleep(0)"
    assert bl[("requests.get", 15)]["aside"] == "inside a lambda (run elsewhere)" and bl[("requests.get", 16)]["aside"] == ""
    nt = by(sites, "no_timeout")
    assert set(nt) == {("requests.get", 16), ("requests.get", 44), ("urllib.request.urlopen", 45), ("requests.post", 47)}
    assert nt[("requests.get", 44)]["via"] == "session"
    assert nt[("requests.post", 47)]["aside"].startswith("keyword arguments passed through")


def test_deliberate_and_cached_clients_are_set_aside(tmp_path):
    root = write(tmp_path, {"app/k.py": "import httpx\n_C = {}\nasync def jwks(t):\n    cached = _C.get(t)\n    if cached:\n        return cached\n"
                                        "    async with httpx.AsyncClient() as c:\n        return await c.get(t)\n",
                            "server/m.js": "const https = require('https');\nasync function check() {\n"
                                           "  const a = new https.Agent({ maxCachedSessions: 0 });\n}\n"})
    assert [s["aside"] for s in extract.python_sites(root, ["app/k.py"]) if s["scenario"] == "client_per_call"] == ["built only on a cache miss"]
    assert [s["aside"] for s in extract.ts_sites(root, ["server/m.js"])][0].startswith("built not to reuse connections")


def test_a_process_wide_socket_timeout_sets_every_python_no_timeout_aside(tmp_path):
    root = write(tmp_path, {"app/a.py": "import requests\ndef f():\n    return requests.get('https://x')\n",
                            "app/boot.py": "import socket\nsocket.setdefaulttimeout(10)\n"})
    sites = extract.python_sites(root, ["app/a.py", "app/boot.py"])
    assert [s["aside"] for s in sites if s["scenario"] == "no_timeout"] == ["a process-wide socket timeout is set at app/boot.py:2"]


TS = '''import https from 'https';
import { execSync } from 'child_process';
const crypto = require('crypto');
const shared = new https.Agent({ keepAlive: true });
let client;
export async function proxy(req, res) {
  const agent = new https.Agent({ keepAlive: true, maxSockets: 10 });
  const r = await fetch('https://up/data');
  const s = await fetch('https://up/data', { signal: AbortSignal.timeout(3000) });
  const o = await fetch('https://up/data', opts);
  const out = execSync('git status').toString();
  const key = crypto.pbkdf2Sync(req.body.pw, 'salt', 100000, 64, 'sha512');
  return res.json({ out, key });
}
export function setup() {
  if (!client) { client = new https.Agent(); }
}
function helper() { execSync('ls'); }
'''


def test_typescript_discovery(tmp_path):
    root = write(tmp_path, {"server/routes.ts": TS})
    sites = extract.ts_sites(root, ["server/routes.ts"])
    cl = by(sites, "client_per_call")
    assert set(cl) == {("https.Agent", 7), ("https.Agent", 16)}, "the module-level agent is built once: not a site"
    assert cl[("https.Agent", 7)]["aside"] == "" and cl[("https.Agent", 7)]["kwargs"] == {"keepAlive": True, "maxSockets": 10.0}
    assert cl[("https.Agent", 16)]["aside"]
    nt = by(sites, "no_timeout")
    assert set(nt) == {("fetch", 8), ("fetch", 10)} and nt[("fetch", 10)]["aside"] == "options built elsewhere"
    bl = by(sites, "blocking_in_async")
    assert set(bl) == {("execSync", 11), ("pbkdf2Sync", 12)}, "execSync in a sync helper is not in an async function"
    assert bl[("pbkdf2Sync", 12)]["iterations"] == 100000 and bl[("pbkdf2Sync", 12)]["keylen"] == 64


GO = '''package svc

import (
	"context"
	"net/http"
	"time"
)

var shared = &http.Client{Timeout: 5 * time.Second}

func fetch(url string) {
	c := &http.Client{Transport: &http.Transport{MaxIdleConns: 4}, Timeout: time.Second}
	c.Get(url)
	http.Get(url)
}

func NewClient() *http.Client {
	return &http.Client{Transport: &http.Transport{}}
}

func plain(url string) {
	c := &http.Client{}
	c.Get(url)
}
'''


def test_go_discovery(tmp_path):
    root = write(tmp_path, {"svc/a.go": GO, "svc/b.go": GO.replace('"context"\n', '"context"\n').replace("func plain", "func plain2")
                            + "\nfunc withCtx(ctx context.Context) { ctx, _ = context.WithTimeout(ctx, time.Second) }\n"})
    sites = extract.go_sites(root, ["svc/a.go"])
    cl = by(sites, "client_per_call")
    assert not cl[("http.Transport", 12)]["aside"] and cl[("http.Transport", 18)]["aside"].startswith("built in a constructor")
    nt = by(sites, "no_timeout")
    assert set(nt) == {("http.Get", 14), ("http.Client{}", 18), ("http.Client{}", 22)}, "clients with Timeout are not sites"
    b = by(extract.go_sites(root, ["svc/b.go"]), "no_timeout")
    assert b[("http.Client{}", 22)]["aside"].startswith("a request context may carry a deadline")


RS = '''use reqwest::Client;
use std::process::Command;
use std::sync::OnceLock;

static SHARED: OnceLock<Client> = OnceLock::new();

pub struct Api { http: Client }

impl Api {
    pub fn new() -> Self {
        Api { http: Client::builder().timeout(std::time::Duration::from_secs(5)).build().unwrap() }
    }
}

pub async fn fetch(url: &str) -> String {
    let c = Client::new();
    c.get(url).send().await.unwrap().text().await.unwrap()
}

pub async fn each(urls: Vec<String>) {
    for u in urls {
        let _ = reqwest::get(&u).await;
    }
}

pub async fn handler() {
    std::thread::sleep(std::time::Duration::from_millis(50));
    let _ = Command::new("git").arg("status").output();
    tokio::task::spawn_blocking(|| std::thread::sleep(std::time::Duration::from_millis(5)));
}

fn shared() -> &'static Client {
    SHARED.get_or_init(|| Client::new())
}

pub fn cache_conn(url: &str) {
    let client = redis::Client::open(url).unwrap();
}
'''


def test_rust_discovery(tmp_path):
    root = write(tmp_path, {"src/api.rs": RS})
    sites = extract.rust_sites(root, ["src/api.rs"])
    cl = by(sites, "client_per_call")
    assert cl[("reqwest::Client", 16)]["aside"] == "" and cl[("reqwest::Client", 11)]["aside"].startswith("built in a constructor")
    assert cl[("reqwest::get", 22)]["implicit"] and cl[("reqwest::get", 22)]["loop"] == "each"
    assert cl[("reqwest::Client", 33)]["aside"].startswith("built once"), "get_or_init builds it once"
    assert cl[("redis::Client", 37)]["aside"] == ""
    nt = by(sites, "no_timeout")
    assert ("reqwest::Client", 11) not in nt, "the builder sets a timeout"
    assert ("reqwest::Client", 16) in nt and ("reqwest::get", 22) in nt
    bl = by(sites, "blocking_in_async")
    assert bl[("std::thread::sleep", 27)]["aside"] == "" and bl[("std::process::Command.output", 28)]["aside"] == ""
    assert bl[("std::thread::sleep", 29)]["aside"] == "inside spawn_blocking or block_in_place"


JAVA = '''package app;
import java.net.http.*;
import java.net.*;
import java.util.concurrent.CompletableFuture;
import org.springframework.context.annotation.Bean;
import org.springframework.web.client.RestTemplate;

public class Svc {
    private final HttpClient shared = HttpClient.newHttpClient();

    @Bean
    public RestTemplate restTemplate() { return new RestTemplate(); }

    public String fetch(String u) throws Exception {
        HttpClient c = HttpClient.newHttpClient();
        HttpRequest r = HttpRequest.newBuilder(URI.create(u)).GET().build();
        return c.send(r, HttpResponse.BodyHandlers.ofString()).body();
    }

    public void legacy(String u) throws Exception {
        HttpURLConnection conn = (HttpURLConnection) new URL(u).openConnection();
        conn.getInputStream();
    }

    public void async() {
        CompletableFuture.supplyAsync(() -> { try { Thread.sleep(100); } catch (Exception e) {} return 1; });
        CompletableFuture.supplyAsync(() -> 1, pool);
    }
}
'''
KT = '''package app

class Svc {
    private val client by lazy { HttpClient.newHttpClient() }

    fun fetch(u: String): String {
        val c = HttpClient.newHttpClient()
        val r = HttpRequest.newBuilder(URI.create(u)).build()
        return c.send(r, HttpResponse.BodyHandlers.ofString()).body()
    }

    suspend fun slow() {
        Thread.sleep(100)
        withContext(Dispatchers.IO) { Thread.sleep(5) }
    }
}
'''


def test_java_and_kotlin_discovery(tmp_path):
    root = write(tmp_path, {"src/main/java/app/Svc.java": JAVA, "src/main/kotlin/app/Svc.kt": KT})
    sites = extract.java_sites(root, ["src/main/java/app/Svc.java"])
    cl = by(sites, "client_per_call")
    assert cl[("java.net.http.HttpClient", 15)]["aside"] == "" and cl[("java.net.http.HttpClient", 15)]["replay"]
    assert cl[("java.net.http.HttpClient", 9)]["aside"].startswith("built once"), "a field is built once per object"
    assert cl[("RestTemplate", 12)]["aside"].startswith("built once"), "a @Bean method runs once"
    nt = by(sites, "no_timeout")
    assert ("HttpRequest.newBuilder", 16) in nt and ("HttpURLConnection", 21) in nt and ("RestTemplate", 12) in nt
    bl = by(sites, "blocking_in_async")
    assert set(bl) == {("Thread.sleep", 26)} and bl[("Thread.sleep", 26)]["pool"] == "common"
    kt = extract.kotlin_sites(root, ["src/main/kotlin/app/Svc.kt"])
    kcl = by(kt, "client_per_call")
    assert kcl[("java.net.http.HttpClient", 7)]["aside"] == "" and ("java.net.http.HttpClient", 4) not in kcl
    assert ("HttpRequest.newBuilder", 8) in by(kt, "no_timeout")
    kb = by(kt, "blocking_in_async")
    assert kb[("suspend: Thread.sleep", 13)]["aside"] == "" and kb[("suspend: Thread.sleep", 14)]["aside"].startswith("inside withContext")
    assert rules.gate({**bl[("Thread.sleep", 26)], "origins": []})["shared"] is True, "the common pool is shared by construction"
    assert rules.replayable(kb[("suspend: Thread.sleep", 13)]) is False


def test_rules_set_aside_by_role_and_path_and_gate_by_what_the_code_shows():
    base = {"id": "x", "scenario": "client_per_call", "call": "httpx.AsyncClient", "runtime": "python", "function": "f", "in_function": True,
            "file": "app/a.py", "line": 3, "aside": ""}
    assert rules.set_aside({**base, "is_test": True}) == "test code"
    assert rules.set_aside({**base, "file": "scripts/backfill.py"}) == "script, migration, example or tool path"
    assert rules.set_aside({**base, "role": "migration"}).startswith("not on a server or job path")
    assert rules.set_aside({**base, "origins": [{"kind": "main"}]}).startswith("reached only from a program's start")
    assert rules.set_aside({**base, "scenario": "no_timeout", "in_function": False, "call": "requests.get"}) == "runs once at import"
    assert rules.set_aside({**base, "scenario": "no_timeout", "in_function": False, "call": "http.Client{}", "runtime": "go"}) == ""
    assert rules.gate({**base, "loop": "each"})["repeat"] is True
    http = {**base, "origins": [{"kind": "http", "name": "POST /x", "file": "app/r.py", "line": 9}]}
    assert rules.gate(http)["known"] and "POST /x" in rules.gate(http)["basis"]
    assert rules.gate(base) == {"known": False, "basis": "how often the function runs is not in the code: asked"}
    assert rules.gate({**base, "loop_summary": {"kind": "per-item", "file": "app/j.py", "line": 4, "hop": 2}})["known"]
    blk = {**base, "scenario": "blocking_in_async", "call": "time.sleep"}
    assert not rules.gate(blk)["known"] and rules.gate({**blk, "origins": [{"kind": "consumer", "name": "q"}]})["shared"]
    assert rules.replayable({**base, "call": "boto3.client"}) is False and rules.replayable(base) is True
    node = {**base, "runtime": "node", "scenario": "no_timeout", "call": "fetch", "file": "src/lib/apis/chats.ts"}
    assert rules.set_aside(node).startswith("not shown to run on a server"), "a front-end API client is not a server"
    assert rules.set_aside({**node, "origins": [{"kind": "http", "name": "GET /x"}]}) == ""
    assert rules.set_aside({**node, "file": "server/routes/chat.ts"}) == ""
    assert pinned_versions(Path("/nonexistent")) == {}


def test_pinned_library_versions_are_read_from_requirements_and_locks(tmp_path):
    write(tmp_path, {"requirements.txt": "httpx==0.27.2\nrequests>=2\n", "uv.lock": 'name = "aiohttp"\nversion = "3.9.5"\n'})
    assert pinned_versions(tmp_path) == {"httpx": "0.27.2", "aiohttp": "3.9.5"}


# ---- the stand-in and the harnesses ---------------------------------------------------------------------------------------

def test_standin_counts_connections_simulates_the_round_trip_and_never_answers():
    with StandIn(tls=False) as s:
        a = s.counts()
        t = time.perf_counter()
        body = urllib.request.urlopen(s.http(rtt_ms=60) + "/k1", timeout=5).read()
        took = time.perf_counter() - t
        d = s.delta(a, s.counts())
        assert d["connections"] == 1 and d["requests"] == 1 and json.loads(body)["path"].endswith("/k1")
        assert took >= 0.11, "a new connection pays the handshake's round trip and the request's"
        with pytest.raises((socket.timeout, TimeoutError, OSError)):
            urllib.request.urlopen(s.hang(), timeout=0.5).read()
        assert s.counts()["hang_connections"] == 1


def _settings(**kw):
    return {**FAST, **kw}


@pytest.mark.skipif(not HAS_GO, reason="Go is not installed")
def test_go_transport_per_call_opens_a_connection_per_call_and_one_client_opens_one():
    ms = M.Measurer(_settings(), None, None)
    try:
        m = ms.client({"runtime": "go", "shape": "transport_per_call", "call": "http.Transport", "kwargs": {}})
    finally:
        ms.close()
    r = m["rtt"]
    assert r["before"]["connections"] == FAST["calls"] and r["after"]["connections"] == 1 and r["same"] is True
    assert M.client_verdict(m, 1.3) == "gain" and r["before"]["ms"] > 1.3 * r["after"]["ms"]
    if m["tls"]:
        assert r["before"]["tls_handshakes"] == FAST["calls"] and r["after"]["tls_handshakes"] == 1


@pytest.mark.skipif(not HAS_NODE, reason="Node is not installed")
def test_node_agent_per_call_and_a_blocking_key_derivation():
    ms = M.Measurer(_settings(), None, None)
    try:
        m = ms.client({"runtime": "node", "shape": "agent", "call": "https.Agent", "kwargs": {"keepAlive": True}})
        b = ms.block({"runtime": "node", "call": "pbkdf2Sync", "iterations": 50000, "keylen": 64, "digest": "sha512"})
        h = ms.hang({"runtime": "node", "call": "fetch"})
    finally:
        ms.close()
    assert m["rtt"]["before"]["connections"] == FAST["calls"] and m["rtt"]["after"]["connections"] == 1
    assert M.block_verdict(b) == "gain" and b["same"] is True
    assert M.hang_verdict(h) == "gain" and h["before"]["returned"] == 0 and h["after"]["returned"] == 1


def _runtime_ok(name, lib=""):
    return Runtimes({**FAST, "provision": False}).available(name, lib)[0]


@pytest.mark.skipif(not shutil.which("cargo"), reason="cargo is not installed")
def test_rust_reqwest_per_call_tokio_blocking_and_no_timeout():
    if not _runtime_ok("rust"):
        pytest.skip("the Rust harness does not build offline here (crates not in the local cargo cache)")
    ms = M.Measurer(_settings(), None, None)
    try:
        m = ms.client({"runtime": "rust", "shape": "reqwest", "call": "reqwest::Client"})
        r = ms.client({"runtime": "rust", "shape": "redis", "call": "redis::Client"})
        b = ms.block({"runtime": "rust", "call": "std::thread::sleep"})
        h = ms.hang({"runtime": "rust", "call": "reqwest::get"})
    finally:
        ms.close()
    assert m["rtt"]["before"]["connections"] == FAST["calls"] and m["rtt"]["after"]["connections"] == 1 and M.client_verdict(m, 1.3) == "gain"
    assert r["rtt"]["before"]["connections"] == FAST["calls"] and r["rtt"]["after"]["connections"] == 1
    assert M.block_verdict(b) == "gain", "blocking tasks hold the tokio workers; spawn_blocking frees them"
    assert M.hang_verdict(h) == "gain" and h["after"]["error"] == "timeout"


@pytest.mark.skipif(not shutil.which("javac"), reason="a JDK is not installed")
def test_java_http_client_common_pool_and_no_timeout():
    ms = M.Measurer(_settings(), None, None)
    try:
        m = ms.client({"runtime": "java", "shape": "http_client", "call": "java.net.http.HttpClient"})
        b = ms.block({"runtime": "java", "call": "Thread.sleep"})
        h = ms.hang({"runtime": "java", "call": "HttpRequest.newBuilder"})
        u = ms.hang({"runtime": "java", "call": "HttpURLConnection"})
    finally:
        ms.close()
    assert m["rtt"]["before"]["connections"] == FAST["calls"] and m["rtt"]["after"]["connections"] == 1 and M.client_verdict(m, 1.3) == "gain"
    assert M.block_verdict(b) == "gain", "sleeping tasks starve the common pool; their own executor does not"
    assert M.hang_verdict(h) == "gain" and M.hang_verdict(u) == "gain"


def test_python_blocking_sleep_and_child_process_stall_the_loop_and_the_fix_does_not():
    ms = M.Measurer(_settings(), None, None)
    try:
        sleep = ms.block({"runtime": "python", "call": "time.sleep", "sleep_s": 0.04})
        child = ms.block({"runtime": "python", "call": "subprocess.run"})
    finally:
        ms.close()
    for m in (sleep, child):
        assert M.block_verdict(m) == "gain", m
        assert m["before"]["stall_ms"] >= (FAST["handlers"] - 1) * 40 * 0.8, "the calls ran one after another on the loop"
        assert m["same"] is True
    assert sleep["after"]["stall_ms"] < 40


def test_python_urlopen_without_a_timeout_is_still_waiting_at_the_deadline():
    ms = M.Measurer(_settings(), None, None)
    try:
        m = ms.hang({"runtime": "python", "call": "urllib.request.urlopen"})
    finally:
        ms.close()
    assert m["before"]["returned"] == 0 and m["before"]["seconds"] == pytest.approx(FAST["deadline_s"], abs=0.5)
    assert m["after"]["returned"] == 1 and m["after"]["seconds"] < FAST["fix_timeout_s"] + 1
    assert M.hang_verdict(m) == "gain"


def _burn(stop):
    while not stop.is_set():
        sum(i * i for i in range(10000))


def test_verdicts_hold_while_a_cpu_burner_runs():
    """The verdicts rest on counts and mechanisms (connections, stalls, the deadline), not on timings a busy machine moves."""
    stop = multiprocessing.Event()
    burners = [multiprocessing.Process(target=_burn, args=(stop,), daemon=True) for _ in range(os.cpu_count() or 4)]
    for p in burners:
        p.start()
    ms = M.Measurer(_settings(), None, None)
    try:
        time.sleep(0.3)
        assert M.block_verdict(ms.block({"runtime": "python", "call": "time.sleep", "sleep_s": 0.04})) == "gain"
        assert M.hang_verdict(ms.hang({"runtime": "python", "call": "urllib.request.urlopen"})) == "gain"
        if HAS_GO:
            m = ms.client({"runtime": "go", "shape": "transport_per_call", "call": "http.Transport", "kwargs": {}})
            assert M.client_verdict(m, 1.3) == "gain" and m["rtt"]["before"]["connections"] == FAST["calls"]
        if shutil.which("javac"):
            assert M.block_verdict(ms.block({"runtime": "java", "call": "Thread.sleep"})) == "gain"
            m = ms.client({"runtime": "java", "shape": "http_client", "call": "java.net.http.HttpClient"})
            assert M.client_verdict(m, 1.3) == "gain"
        if shutil.which("cargo") and _runtime_ok("rust"):
            assert M.block_verdict(ms.block({"runtime": "rust", "call": "std::thread::sleep"})) == "gain"
    finally:
        ms.close()
        stop.set()
        for p in burners:
            p.join(5)


def test_a_missing_runtime_is_could_not_be_judged_never_measured_elsewhere():
    r = Runtimes({"node": "/nonexistent/node", "go": "/nonexistent/go", "python": "/nonexistent/python"})
    assert r.available("node")[0] is False and r.available("go")[0] is False and r.available("python")[0] is False
    assert "not installed" in r.available("node")[1]


# ---- the kind end to end --------------------------------------------------------------------------------------------------

APP = '''import time
from urllib.request import urlopen
from fastapi import FastAPI

app = FastAPI()


@app.get("/slow")
async def slow():
    time.sleep(0.04)
    return {"ok": 1}


@app.get("/fetch")
def fetch():
    return urlopen("http://upstream.invalid/x").read()
'''
GOSVC = '''package main

import "net/http"

func helper(url string) error {
	c := &http.Client{Transport: &http.Transport{}}
	_, err := c.Get(url)
	return err
}

func main() {}
'''
FAST_TOML = "[kinds.calls]\n" + "\n".join(f"{k} = {json.dumps(v) if not isinstance(v, bool) else str(v).lower()}" for k, v in FAST.items()) + "\n"


def repo(root: Path) -> Path:
    files = {"app/main.py": APP, "codecop.toml": FAST_TOML, "tests/test_main.py": "import time\nasync def test_x():\n    time.sleep(1)\n",
             "scripts/once.py": "import requests\ndef main():\n    for u in []:\n        requests.get(u)\n"}
    if HAS_GO:
        files["svc/helper.go"] = GOSVC
    return write(root, files)


def _scan(root, out, *extra):
    return CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "calls", *extra], env={"COLUMNS": "200"})


class Agent:
    """A fake agent: answers every question with `answer` and cites `evidence`."""

    def __init__(self, answer, evidence):
        self.answer, self.evidence, self.prompts = answer, evidence, []

    def run(self, prompt, schema, cwd, **kw):
        self.prompts.append(prompt)
        ids = [ln.split()[2].rstrip(":") for ln in prompt.splitlines() if ln.startswith("- id ")]
        return AgentResult(output={"answers": [{"id": i, "answer": self.answer, "evidence": self.evidence, "why": "test"} for i in ids]},
                           cost_usd=0.01, duration_s=1.0)


def test_scan_only_calls_measures_sets_aside_and_hands_off(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = repo(tmp_path / "r"), tmp_path / "out"
    got = _scan(root, out, "--no-agent")
    assert got.exit_code == 0, got.output
    data = json.loads((out / "findings.json").read_text())
    found = {(f["calls"]["scenario"], f["site"]["file"]): f for f in data["findings"] if f.get("kind") == "calls"}
    slow = found[("blocking_in_async", "app/main.py")]
    assert slow["outcome"]["state"] == "fixed" and slow["finding"].startswith("C-") and slow["harm"] == "speed"
    assert slow["proof"]["measures"][0]["name"] == "loop_stall_ms" and slow["proof"]["sameness"]["held"] is True
    assert "GET /slow" in slow["calls"]["gate"]["basis"] and slow["fix"]["after"].startswith("await asyncio.sleep")
    hang = found[("no_timeout", "app/main.py")]
    assert hang["outcome"]["state"] == "fixed" and hang["harm"] == "correctness"
    assert hang["proof"]["measures"][0] == {**hang["proof"]["measures"][0], "name": "returned_by_deadline", "before": 0.0, "after": 1.0}
    rules_doc = json.loads((out / "kinds" / "calls-rules.json").read_text())
    assert any(k.endswith("test code") for k in rules_doc["set_aside"]) and any("script" in k for k in rules_doc["set_aside"])
    assert data["kinds"]["calls"]["label"] == "Outbound calls"
    if HAS_GO:
        helper = found[("client_per_call", "svc/helper.go")]
        assert helper["outcome"]["state"] == "not_judged" and helper["outcome"]["reason"] == "not_asked"
        assert helper["proof"]["measures"][0]["before"] == FAST["calls"], "measured before anyone is asked"
    words = [kinds.STATE_WORDS[f["outcome"]["state"]] for f in found.values()]
    assert "blocked" not in json.dumps(words).lower()
    assert "can hang: no timeout" in got.output
    st = agentfacts.Stage(out, root)
    one = agentfacts.call(st, "statement", {"at": "app/main.py:16"})
    assert "[calls]" in one and "Harm: can hang: no timeout" in one and "Fix:" in one and "timeout=" in one
    # a second scan measures nothing again
    cache = json.loads((out / "kinds" / "calls-measure.json").read_text())
    assert _scan(root, out, "--no-agent").exit_code == 0
    assert json.loads((out / "kinds" / "calls-measure.json").read_text()).keys() == cache.keys()


@pytest.mark.skipif(not HAS_GO, reason="the unknown-frequency site in the fixture is a Go transport")
def test_what_the_code_cannot_show_is_asked_once_with_a_citation_it_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    root, out = repo(tmp_path / "r"), tmp_path / "out"
    agent = Agent(True, "app/main.py:9")
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: agent)
    assert _scan(root, out, "--budget", "5").exit_code == 0
    # the calls kind's own question (heat.py may ask its one "how often" question after it: not counted here)
    mine = lambda: [p for p in agent.prompts if "how often a line runs" not in p]  # noqa: E731
    assert len(mine()) == 1 and "svc/helper.go" in mine()[0] and ".env" in mine()[0]
    f = next(f for f in json.loads((out / "findings.json").read_text())["findings"] if f["site"]["file"] == "svc/helper.go" and f["calls"]["scenario"] == "client_per_call")
    assert f["outcome"]["state"] == "fixed" and f["calls"]["gate"]["by"] == "agent" and f["calls"]["gate"]["evidence"] == "app/main.py:9"
    asked = len(agent.prompts)
    assert _scan(root, out, "--budget", "5").exit_code == 0 and len(agent.prompts) == asked, "kept per item: a re-run pays nothing"

    # an answer that cites a line that does not exist is not an answer
    out2 = tmp_path / "out2"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: Agent(True, "app/main.py:999"))
    assert _scan(root, out2, "--budget", "5").exit_code == 0
    f = next(f for f in json.loads((out2 / "findings.json").read_text())["findings"] if f["site"]["file"] == "svc/helper.go" and f["calls"]["scenario"] == "client_per_call")
    assert f["outcome"]["state"] == "not_judged" and f["outcome"]["reason"] == "agent_no_answer"

    # runs once, cited: nothing to gain
    out3 = tmp_path / "out3"
    monkeypatch.setattr(cli, "KIND_RUNNER", lambda name: Agent(False, "svc/helper.go:10"))
    assert _scan(root, out3, "--budget", "5").exit_code == 0
    f = next(f for f in json.loads((out3 / "findings.json").read_text())["findings"] if f["site"]["file"] == "svc/helper.go" and f["calls"]["scenario"] == "client_per_call")
    assert f["outcome"]["state"] == "nothing_to_gain" and f["outcome"]["reason"] == "calls.runs_once"


def test_contract_reasons_and_doctor(monkeypatch):
    k = kinds.get("calls")
    assert k.prefix == "C" and k.sameness == "same_output" and "kind_calls" in __import__("codecop.budget", fromlist=["KINDS"]).KINDS
    assert kinds.outcome("calls", "nothing_to_gain", "calls.already_shared")["reason"] == "calls.already_shared"
    with pytest.raises(kinds.ContractError):
        kinds.outcome("calls", "fixed", "calls.already_shared")
    with pytest.raises(kinds.ContractError):
        kinds.outcome("calls", "not_judged", "runtime_not_available")
    assert kinds.harm_words("calls", "correctness") == "can hang: no timeout"
    assert kinds.harm_words("transaction", "correctness") == "wrong results under concurrency"
    assert "blocked" not in " ".join(w for _, w in k.reasons.values()).lower()
    got = CliRunner().invoke(cli.app, ["doctor"], env={"COLUMNS": "200"})
    assert "outbound calls runtime CPython" in got.output and "outbound calls runtime Node" in got.output
    assert "outbound calls runtime Go" in got.output
    assert "outbound calls runtime Rust (cargo, offline)" in got.output and "outbound calls runtime Java (JDK)" in got.output
