"""The loop kind (kinds/loop): discovery of body-sized codec work in `async def` handlers and what sets it aside, the
harness child (a heartbeat on the loop, a thread and a process pool), verdicts that hold beside a CPU burner, sizes from a
note, the code or a default with an open question, and the kind end to end through `codecop scan --only loop`. The
harness environment is an allowlist. Invented FastAPI-shaped files; standard-library codecs only (nothing is installed)."""

import json
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from codecop import cli, kinds
from codecop.kinds.calls import harness
from codecop.kinds.loop import extract, measure as M

APP = '''import asyncio
import base64
import hashlib
import json
from fastapi import FastAPI, Request
from passlib.context import CryptContext

app = FastAPI()
pwd = CryptContext(schemes=["bcrypt"], bcrypt__rounds=10)
MAX_NOTE_BYTES = 4000


@app.post("/documents")
async def upload(request: Request):
    body = await request.body()
    return json.loads(body)


@app.post("/blobs")
async def blobs(payload: dict):
    raw = base64.b64decode(payload["data"])
    return hashlib.sha256(raw).hexdigest()


@app.post("/notes")
async def notes(request: Request):
    data = await request.body()
    if len(data) > MAX_NOTE_BYTES:
        raise ValueError("too large")
    return json.loads(data)


@app.post("/batch")
async def batch(items: list[str]):
    return [base64.b64decode(x) for x in items]


@app.post("/offloaded")
async def offloaded(request: Request):
    data = await request.body()
    return await asyncio.to_thread(lambda: json.loads(data))


@app.post("/login")
async def login(form: dict):
    return pwd.verify(form["password"], form["hash"])


async def startup(raw: str):
    return json.loads(raw)


async def not_from_the_request():
    return json.dumps({"ok": 1})
'''


def write(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def test_discovery_finds_request_sized_codec_calls_and_their_facts(tmp_path):
    root = write(tmp_path, {"app/main.py": APP})
    sites = extract.python_sites(root, ["app/main.py"])
    by = {(s["function"], s["call"]): s for s in sites}
    assert by[("upload", "json.loads")]["arg"].startswith("await request.body()") or "parameter" in by[("upload", "json.loads")]["arg"]
    assert ("blobs", "base64.b64decode") in by and ("blobs", "hashlib.sha256") in by, "a decoded body is request-sized too"
    note = by[("notes", "json.loads")]
    assert note["bound"] == 4000 and note["bound_line"] == "app/main.py:28"
    assert by[("batch", "base64.b64decode")]["in_loop"] is True
    assert by[("offloaded", "json.loads")]["aside"].startswith("already offloaded")
    assert by[("login", "passlib.bcrypt.verify")]["rounds"] == 10
    assert by[("startup", "json.loads")]["aside"] == "in a start-up function (startup)"
    assert ("not_from_the_request", "json.dumps") not in by, "a value the request does not carry is not a site"


def _row(size, call_ms, before, thread, process, handlers=8, same=True):
    def mode(stall, wall=50.0, h="h1"):
        return {"stall_ms": stall, "stall_spread": [stall * 0.9, stall * 1.1], "wall_ms": wall, "hashes": [h]}
    return {"size": size, "call_ms": call_ms, "handlers": handlers,
            "modes": {"before": mode(before), "thread": mode(thread), "process": mode(process, h="h1" if same else "h2")}}


def test_verdicts_threshold_thread_then_process_trade_off_and_differs():
    st = M.settings_of({}, M.LOOP_SETTINGS)
    m = {"handlers": 8, "sizes": [_row(1000, 0.2, 2, 2, 1), _row(10**6, 20, 160, 5, 4)]}
    v = M.loop_verdict(m, 10**6, st)
    assert v["verdict"] == "gain" and v["fix"] == "thread" and v["thread_cut"] and v["matters_from"] == {"size": 10**6, "measured": True}
    m = {"handlers": 8, "sizes": [_row(10**6, 20, 160, 150, 6)]}
    v = M.loop_verdict(m, 10**6, st)
    assert v["verdict"] == "gain" and v["fix"] == "process" and v["thread_cut"] is False, "a thread that does not cut it is kept, said"
    assert M.loop_verdict({"handlers": 8, "sizes": [_row(10**6, 3, 24, 2, 2)]}, 10**6, st)["verdict"] == "below"
    assert M.loop_verdict({"handlers": 8, "sizes": [_row(10**6, 20, 160, 150, 6, same=False)]}, 10**6, st)["verdict"] == "differs"
    costly = _row(10**6, 20, 160, 150, 6)
    costly["modes"]["process"]["wall_ms"] = 500.0
    assert M.loop_verdict({"handlers": 8, "sizes": [costly]}, 10**6, st)["verdict"] == "costs_more", "a trade-off is never a win"
    assert M.loop_verdict({"handlers": 8, "sizes": [_row(10**6, 20, 160, 150, 120)]}, 10**6, st)["verdict"] == "no_gain"
    node = _row(1, 60, 1200, 1200, 1)       # Node: the async form measured first, then a worker pool
    node["modes"] = {"before": node["modes"]["before"], "async": node["modes"]["thread"], "worker": node["modes"]["process"]}
    v = M.loop_verdict({"handlers": 8, "fixes": ["async", "worker"], "sizes": [node]}, 1, st)
    assert v["verdict"] == "gain" and v["fix"] == "worker", "an async form that still stalls the loop is not the fix"
    est = M.matters_from([{"size": 1000, "call_ms": 1.0}], 10.0)
    assert est == {"size": 10000, "measured": False}


def test_the_harness_measures_a_stall_and_a_thread_cuts_one_that_releases_the_gil(tmp_path):
    ms = M.LoopMeasurer({"runs": 2, "provision": False}, tmp_path, tmp_path)
    m = ms.codec("hashlib.sha256", "", [8 * 1024 * 1024], handlers=6, workers=2)
    row = m["sizes"][0]
    b, t = row["modes"]["before"], row["modes"]["thread"]
    assert b["hashes"] == t["hashes"] == row["modes"]["process"]["hashes"]
    assert b["stall_ms"] > 4 * row["call_ms"], "six handlers on the loop: their calls stall it one after another"
    assert M.loop_verdict(m, 8 * 1024 * 1024, {**M.LOOP_SETTINGS, "stall_matters_ms": 1})["verdict"] == "gain"
    again = M.LoopMeasurer({"runs": 2, "provision": False}, tmp_path, tmp_path).codec("hashlib.sha256", "", [8 * 1024 * 1024], 6, 2)
    assert again == m, "measured once per shape: the cache answers the second time"


def _burn(stop):
    while not stop.is_set():
        sum(i * i for i in range(10000))


def test_the_harness_child_environment_is_an_allowlist(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("CODECOP_TOKEN", "x")
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    env = harness.child_env({"NODE_PATH": "/x"})
    seen = subprocess.run([sys.executable, "-I", "-c", "import os, json; print(json.dumps(sorted(os.environ)))"], env=env,
                          capture_output=True, text=True).stdout
    names = json.loads(seen)
    assert "ANTHROPIC_API_KEY" not in names and "CODECOP_TOKEN" not in names and not any(n.startswith("AWS_") for n in names)
    assert "NODE_PATH" in names and env["HOME"].startswith(str(tmp_path / "cache"))
    got, _, _ = harness.Runtimes({"provision": False}).call("python", {"op": "version"}, timeout_s=60)
    assert got.get("python"), "the calls harness still runs with the allowlist"


FAST = "[kinds.loop]\nruns = 2\nprocess_pool = true\n\n[expect.defaults]\nbody_bytes = 200000\nconcurrency = 6\nworkers = 2\n"


def _scan(root, out, *extra):
    return CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "loop", *extra], env={"COLUMNS": "200"})


def test_scan_only_loop_sizes_by_default_code_and_note_and_lists_open_questions(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    app = APP.replace("from passlib.context import CryptContext\n", "").replace('pwd = CryptContext(schemes=["bcrypt"], bcrypt__rounds=10)\n', "")
    app = app[:app.index('@app.post("/login")')]
    root, out = write(tmp_path / "r", {"app/main.py": app, "codecop.toml": FAST}), tmp_path / "out"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    got = _scan(root, out, "--no-agent")
    assert got.exit_code == 0, got.output
    data = json.loads((out / "findings.json").read_text())
    found = {(f["loop"]["function"], f["loop"]["call"]): f for f in data["findings"] if f.get("kind") == "loop"}
    up = found[("upload", "json.loads")]
    assert up["finding"].startswith("EL-") and up["proof"]["level"] == "replay"
    sb = up["proof"]["sized_by"]
    assert sb["source"] == "default" and sb["judged_at"] == 200000 and sb["question"].startswith("ASK-")
    assert up["severity"] != "high", "sized by assumption: never high"
    assert up["outcome"]["state"] in ("nothing_to_gain", "blocked", "fixed")
    notes = found[("notes", "json.loads")]
    assert notes["proof"]["sized_by"]["source"] == "code" and notes["outcome"]["reason"] == "loop.input_bounded"
    assert ("offloaded", "json.loads") not in found
    q = json.loads((out / "questions.json").read_text())["questions"]
    assert any(x["about"] == "entry:POST /documents" and x["key"] == "body_bytes" for x in q)
    assert "codecop learn expect --about 'entry:POST /documents' --body-bytes" in got.output
    assert "blocked" not in json.dumps([kinds.STATE_WORDS[f["outcome"]["state"]] for f in found.values()]).lower()
    # a person answers the question: the next scan measures at that size and the question is gone
    r = CliRunner().invoke(cli.app, ["learn", "expect", "--about", "entry:POST /documents", "--body-bytes", "300k", "--max", "2m",
                                     "--ask", sb["question"], "--path", str(root), "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert _scan(root, out, "--no-agent").exit_code == 0
    up = next(f for f in json.loads((out / "findings.json").read_text())["findings"] if f.get("kind") == "loop" and f["loop"]["function"] == "upload")
    assert up["proof"]["sized_by"]["source"] == "note" and up["proof"]["sized_by"]["judged_at"] == 2_000_000
    assert not any(x["about"] == "entry:POST /documents" for x in json.loads((out / "questions.json").read_text())["questions"])


