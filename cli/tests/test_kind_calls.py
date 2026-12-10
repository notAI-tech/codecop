"""The calls kind (kinds/calls): discovery per language and the rules that set sites aside, the stand-in server (counts,
round trip, never-answers mode), the harnesses on each runtime against it, verdicts that hold on a deliberately busy
machine, and the kind end to end: `codecop scan --only calls` measures, sets aside, asks the agent once for what the code
cannot show (with a `path:line` it checks), keeps "could not be judged" when unanswered, and `codecop mcp` answers.
CPython is required; Node and Go are used when installed (else their part is skipped)."""

import json
import shutil
import socket
import time
import urllib.request
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codecop import agentfacts, cli, kinds
from codecop.agent import AgentResult
from codecop.kinds.calls import extract, rules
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


LOOPS = '''import httpx
from openai import AsyncOpenAI

oa = AsyncOpenAI()


async def reads(ids):
    async with httpx.AsyncClient() as c:
        return [(await c.get(f"/x/{i}")).json() for i in ids]


async def cursor_walk(n):
    cursor = None
    async with httpx.AsyncClient() as c:
        for _ in range(n):
            r = await c.get("/x", params={"c": cursor})
            cursor = r.json()["next"]


async def first_ok(urls):
    async with httpx.AsyncClient() as c:
        for u in urls:
            r = await c.get(u)
            if r.status_code == 200:
                return r


async def writes(items):
    async with httpx.AsyncClient() as c:
        for it in items:
            await c.post("/x", json=it)


async def embed(texts):
    return [(await oa.embeddings.create(input=t, model="m")).data[0].embedding for t in texts]


async def per_tenant(api_key):
    client = AsyncOpenAI(api_key=api_key)
    return await client.models.list()


def on_purpose():
    # a fresh client per request on purpose: each tenant has its own proxy, so the pool would leak between tenants
    c = httpx.Client()
    c.get("/")
'''


def test_calls_in_a_loop_are_measured_only_when_shown_independent_and_on_purpose_clients_are_kept(tmp_path):
    """Verdict rules: a loop whose calls are not shown independent is a flag (never measured into a win); a client per
    tenant is set aside; a comment saying 'on purpose' keeps the client per call."""
    root = write(tmp_path, {"app/svc.py": LOOPS})
    sites = extract.python_sites(root, ["app/svc.py"])
    loops = {s["function"]: s for s in sites if s["scenario"] == "calls_in_loop"}
    assert loops["reads"]["independent"] and not loops["reads"]["aside"]
    assert loops["embed"]["batch"] and loops["embed"]["independent"]
    for fn in ("cursor_walk", "first_ok", "writes"):
        assert not loops[fn]["independent"] and loops[fn]["dependent_why"], fn
    cl = {s["function"]: s for s in sites if s["scenario"] == "client_per_call"}
    assert cl["per_tenant"]["aside"].startswith("built per caller")
    assert "on purpose" in cl["on_purpose"]["on_purpose"] and not cl["on_purpose"]["aside"]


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
    assert rules.gate(base) == {"known": False, "per_item": False, "basis": "how often the function runs is not in the code: asked"}
    assert rules.gate({**base, "loop_summary": {"kind": "per-item", "file": "app/j.py", "line": 4, "hop": 2}})["known"]
    blk = {**base, "scenario": "blocking_in_async", "call": "time.sleep"}
    assert not rules.gate(blk)["known"] and rules.gate({**blk, "origins": [{"kind": "consumer", "name": "q"}]})["shared"]
    # boto3: S3 on the stand-in, another service by its build time in the exec container; a driver connect is not replayed
    assert rules.replayable({**base, "call": "boto3.client"}) is True and rules.replayable(base) is True
    assert rules.replayable({**base, "call": "psycopg2.connect"}) is False
    node = {**base, "runtime": "node", "scenario": "no_timeout", "call": "fetch", "file": "src/lib/apis/chats.ts"}
    assert rules.set_aside(node).startswith("not shown to run on a server"), "a front-end API client is not a server"
    assert rules.set_aside({**node, "origins": [{"kind": "http", "name": "GET /x"}]}) == ""
    assert rules.set_aside({**node, "file": "server/routes/chat.ts"}) == ""
    # a directory only named like tooling is not one-off for code a server entry reaches; migrations and examples stay
    route = [{"kind": "http", "name": "POST /x", "file": "app/r.py", "line": 9}]
    for path, aside in (("pkg/cli/ingest.py", False), ("tools/convert.py", False), ("scripts/render.py", False),
                        ("migrations/0003_fill.py", True), ("examples/tools/demo.py", True), ("benchmarks/run.py", True)):
        assert bool(rules.set_aside({**base, "file": path, "origins": route})) is aside, path
    assert rules.set_aside({**base, "file": "pkg/cli/ingest.py", "origins": [{**route[0], "file": "examples/server.py"}]}), "an example's route"
    # a tool-shaped directory inside a directory of request code is the server's own, traced or not; the other way round is tooling
    assert rules.set_aside({**base, "file": "app/routes/tools/resize.py", "role": "tooling"}) == ""
    assert rules.set_aside({**base, "file": "tools/routes/resize.py", "role": "tooling"}).startswith("not on a server or job path")
    assert rules.set_aside({**base, "file": "app/routes/migrations/0002.py", "role": "migration"}).startswith("not on a server or job path")
    # library code that only sample programs reach is not a script; a program of the repository's own still is one
    lib = {**base, "file": "pkg/batch.py", "role": "script", "role_basis": "entry_point"}
    assert rules.set_aside({**lib, "origins": [{"kind": "cli", "file": "examples/run.py"}]}) == ""
    assert rules.set_aside({**lib, "origins": [{"kind": "cli", "file": "pkg/__main__.py"}]}).startswith("reached only from a program's start")
    # a blocking call in async code, direct or through a helper, timed at a stated duration, is good practice; a literal sleep is its own
    from codecop.kinds.calls import syncinasync
    hop = {"reached": {"sink": "app/git.py:9"}}
    assert syncinasync.good_practice(hop, {"call_ms": 50})["assumed"] and syncinasync.good_practice({**hop, "sleep_s": 2.0}, {}) is None
    assert syncinasync.good_practice({}, {"call_ms": 50})["assumed"]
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


def _runtime_ok(name, lib=""):
    return Runtimes({**FAST, "provision": False}).available(name, lib)[0]


def _burn(stop):
    while not stop.is_set():
        sum(i * i for i in range(10000))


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
FAST_TOML = "[kinds.calls]\n" + "\n".join(f"{k} = {json.dumps(v) if not isinstance(v, bool) else str(v).lower()}" for k, v in FAST.items()) + "\n[review]\nenabled = false\n"     # these tests are about what the kind measures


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
    assert hang["outcome"]["reason"] == "calls.no_timeout_flag_only" and hang["harm"] == "correctness"       # a guard: a flag, never Fixed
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


def test_contract_reasons_and_doctor(monkeypatch):
    k = kinds.get("calls")
    assert k.prefix == "C" and k.sameness == "same_output" and "kind_calls" in __import__("codecop.budget", fromlist=["KINDS"]).KINDS
    assert kinds.outcome("calls", "nothing_to_gain", "calls.already_shared")["reason"] == "calls.already_shared"
    with pytest.raises(kinds.ContractError):
        kinds.outcome("calls", "fixed", "calls.already_shared")
    with pytest.raises(kinds.ContractError):
        kinds.outcome("calls", "not_judged", "runtime_not_available")
    assert kinds.harm_words("calls", "correctness") == "can hang: no timeout"
    assert kinds.harm_words("transaction", "correctness") != kinds.harm_words("calls", "correctness")
    assert "blocked" not in " ".join(w for _, w in k.reasons.values()).lower()
    got = CliRunner().invoke(cli.app, ["doctor"], env={"COLUMNS": "200"})
    assert "outbound calls runtime CPython" in got.output and "outbound calls runtime Node" in got.output
    assert "outbound calls runtime Go" in got.output
    assert "outbound calls runtime Rust (cargo, offline)" in got.output and "outbound calls runtime Java (JDK)" in got.output


def test_go_transport_from_a_dependency_or_the_caller_is_not_a_verified_hang(tmp_path):
    from codecop.kinds.calls import transport
    (tmp_path / "go.mod").write_text("module example.com/app\n")
    (tmp_path / "c.go").write_text('''package c

import (
\t"net/http"
\t"example.org/kit/httpclient"
)

func A() *http.Client {
\tu := httpclient.Pooled()
\treturn &http.Client{Transport: &auth{token: "x", underlying: u}}
}

func B(c *http.Client) *http.Client {
\treturn &http.Client{Transport: c.Transport}
}

func C() *http.Client {
\treturn &http.Client{Transport: &http.Transport{}}
}
''')
    assert transport.go_client_transport(tmp_path, "c.go", 10)[0] == "dependency"
    assert transport.go_client_transport(tmp_path, "c.go", 14)[0] == "parameter"
    assert transport.go_client_transport(tmp_path, "c.go", 18)[0] == ""


LOOP_NODE = '''import got from 'got';
import ky from 'ky';
import { request } from 'undici';
import superagent from 'superagent';
import axios, { AxiosInstance } from 'axios';
import Stripe from 'stripe';
import { S3Client, GetObjectCommand } from '@aws-sdk/client-s3';
import { PrismaClient } from '@prisma/client';
import { helper } from './helper';
const api = got.extend({ prefixUrl: 'https://up' });
const stripe = new Stripe(process.env.STRIPE_KEY, { apiVersion: '2024-01-01' });
const prisma = new PrismaClient();
export async function gotChain(ids) { for (const id of ids) { await got(`https://up/${id}`).json(); } }
export async function kyGet(ids) { for (const id of ids) { await ky.get(`https://up/${id}`); } }
export async function undiciRead(ids) { for (const id of ids) { await request(`https://up/${id}`); } }
export async function instance(ids) { for (const id of ids) { await api.get(`x/${id}`); } }
export async function writes(ids) { for (const id of ids) { await superagent.post('https://up').send({ id }); } }
export async function typed(http: AxiosInstance, ids) { for (const id of ids) { await http.get(`/x/${id}`); } }
export async function sdk(ids) { for (const id of ids) { await stripe.customers.retrieve(id); } }
export async function sdkLocal(keys) { const s3 = new S3Client({ region: 'x' }); for (const k of keys) { await s3.send(new GetObjectCommand({ Key: k })); } }
export async function db(ids) { for (const id of ids) { await prisma.user.findUnique({ where: { id } }); } }
export async function own(ids) { for (const id of ids) { await helper.get(id); } }
'''
LOOP_GO = '''package svc

import (
	"net/http"
	"time"

	"github.com/go-resty/resty/v2"
)

type S struct {
	hc    *http.Client
	rc    *resty.Client
	cache map[string]string
}

func (s *S) reads(urls []string) error {
	for _, u := range urls {
		resp, err := s.hc.Get(u)
		if err != nil {
			return err
		}
		resp.Body.Close()
	}
	return nil
}

func (s *S) doer(c Doer, urls []string) {
	for _, u := range urls {
		req, _ := http.NewRequest(http.MethodGet, u, nil)
		c.Do(req)
	}
}

func (s *S) restyRead(ids []string) {
	for _, id := range ids {
		s.rc.R().SetHeader("a", "b").Get("/x/" + id)
	}
}

func (s *S) restyWrite(ids []string) {
	for _, id := range ids {
		s.rc.R().SetBody(id).Post("/x")
	}
}

func (s *S) firstOK(urls []string) string {
	for _, u := range urls {
		if resp, err := http.Get(u); err == nil && resp.StatusCode == 200 {
			return u
		}
	}
	return ""
}

func (s *S) paced(urls []string) {
	for _, u := range urls {
		http.Get(u)
		time.Sleep(time.Second)
	}
}

func (s *S) poll(u string) {
	for {
		http.Get(u)
	}
}

func (s *S) already(urls []string) {
	for _, u := range urls {
		go func(u string) { http.Get(u) }(u)
	}
}

func (s *S) notHTTP(keys []string) {
	for _, k := range keys {
		_ = s.cache.Get(k)
	}
}
'''
LOOP_PY = '''import aiohttp
import httpx
from typing import Optional


class Svc:
    session: aiohttp.ClientSession

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def attr(self, ids):
        for i in ids:
            await self.client.get(f"/x/{i}")

    async def annotated(self, ids):
        for i in ids:
            await self.session.get(f"/x/{i}")


async def param(http: Optional["httpx.AsyncClient"], ids):
    return [await http.get(f"/x/{i}") for i in ids]


async def untyped(cache, ids):
    for i in ids:
        await cache.get(i)
'''
LOOP_HELPER_PY = '''import asyncio
import httpx

client = httpx.AsyncClient()


async def fetch_one(i):
    return await client.get(f"/x/{i}")


class Box:
    def append(self, i):
        return httpx.get(f"/x/{i}")


async def through_helper(ids):
    return [await fetch_one(i) for i in ids]


async def builtin_name(ids):
    out = []
    for i in ids:
        out.append(i)
    return out


async def gathered(ids):
    return await asyncio.gather(*[fetch_one(i) for i in ids])
'''
# function -> (call, verb, what it ends as: "measured" | "flagged" | "aside"); a function not listed must not be a site
LOOP_TABLE = [
    ("app/helpers.py", LOOP_HELPER_PY, {"through_helper": ("httpx.AsyncClient.get", "get", "measured")}),      # one call away
    ("server/loops.ts", LOOP_NODE, {"gotChain": ("got", "get", "measured"), "kyGet": ("ky.get", "get", "measured"),
                                    "undiciRead": ("undici.request", "get", "measured"), "instance": ("got instance", "get", "measured"),
                                    "writes": ("superagent.post", "post", "flagged"), "typed": ("axios instance", "get", "measured"),
                                    "sdk": ("stripe client", "sdk", "flagged"), "sdkLocal": ("S3Client client", "sdk", "flagged")}),
    ("svc/loops.go", LOOP_GO, {"reads": ("http.Client.Get", "get", "measured"), "doer": ("http.Client.Do", "get", "measured"),
                               "restyRead": ("resty.Get", "get", "measured"), "restyWrite": ("resty.Post", "post", "flagged"),
                               "firstOK": ("http.Get", "get", "flagged"), "paced": ("http.Get", "get", "flagged"),
                               "poll": ("http.Get", "get", "aside")}),
    ("app/loops.py", LOOP_PY, {"attr": ("httpx.AsyncClient.get", "get", "measured"), "annotated": ("aiohttp.ClientSession.get", "get", "measured"),
                               "param": ("httpx.AsyncClient.get", "get", "measured")}),
]


@pytest.mark.parametrize("rel,src,want", LOOP_TABLE, ids=[r[0] for r in LOOP_TABLE])
def test_calls_in_a_loop_through_the_client_object(tmp_path, rel, src, want):
    """Node (got, ky, undici, superagent, instances, SDK clients), Go (net/http, resty) and Python (typed clients): what is a
    site, what is measured, and what is only flagged (writes, SDK methods, loops that stop or pace: never a win)."""
    root = write(tmp_path, {rel: src})
    lang = {"ts": "typescript", "go": "go", "py": "python"}[rel.rsplit(".", 1)[1]]
    sites = [s for s in extract.EXTRACTORS[lang](root, [rel]) if s["scenario"] == "calls_in_loop"]
    got = {s["function"]: (s["call"], s["verb"], "aside" if s["aside"] else "measured" if s["independent"] and rules.replayable(s) else "flagged")
           for s in sites}
    assert got == want
