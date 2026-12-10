"""The setup kind (kinds/setup): discovery of schemas, templates and validators built per call and config files parsed per
call, the set-asides it shares with the calls kind, the stand-ins it replays (never the repository's text or file content),
the measured verdicts, and the kind end to end. Invented files; standard-library builds only (nothing is installed)."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from codecop import cli
from codecop.kinds.loop import measure as M
from codecop.kinds.setup import extract

APP = '''import functools
import json
import string
import tomllib
import jinja2
import jsonschema
from pydantic import TypeAdapter
from fastapi import FastAPI

app = FastAPI()
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}}
GREETING = "Hello ${name}, you have ${count} new ${what}"
SHARED = string.Template(GREETING)


class Order:
    id: int


@app.get("/a")
async def a(payload: dict):
    TypeAdapter(list[int]).validate_python(payload["ids"])
    TypeAdapter(Order)
    jsonschema.validate(payload, SCHEMA)
    jinja2.Template("<b>{{ x }}</b>")
    jinja2.Environment(loader=jinja2.FileSystemLoader("templates"))
    with open("config/app.json") as fh:
        cfg = json.load(fh)
    return string.Template(GREETING).substitute(name="x", count=1, what=cfg)


@app.get("/b")
async def b(fmt: str):
    return string.Template(fmt)


@functools.lru_cache
def cached():
    return jinja2.Template("<i>{{ y }}</i>")


class Renderer:
    def __init__(self):
        self.t = jinja2.Template("<u>{{ z }}</u>")
'''


def write(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def test_discovery_shapes_states_and_set_asides(tmp_path):
    root = write(tmp_path, {"app/main.py": APP, "app/config/app.json": json.dumps({"k": list(range(500))})})
    sites = extract.python_sites(root, ["app/main.py"])
    by = {(s["function"], s["what"], s["line"]): s for s in sites}
    ta = [s for s in sites if s["what"] == "pydantic.TypeAdapter"]
    assert {s["state"] for s in ta} == {"replay", "snippet"}, "builtins replay; the repository's class waits for a snippet"
    assert next(s for s in ta if s["state"] == "replay")["shape"]["type"] == ["list", "int"]
    js = next(s for s in sites if s["what"] == "jsonschema.validate")
    assert js["state"] == "replay" and js["shape"] == {"props": 2, "depth": 1}
    tpl = next(s for s in sites if s["what"] == "jinja2.Template" and s["function"] == "a")
    assert tpl["shape"] == {"chars": 14, "vars": 1, "blocks": 0}
    assert next(s for s in sites if s["what"] == "jinja2.Environment")["state"] == "snippet"
    f = next(s for s in sites if s["what"] == "file.json")
    assert f["shape"]["found"] and f["shape"]["bytes"] == (root / "app/config/app.json").stat().st_size
    assert next(s for s in sites if s["function"] == "b")["state"] == "varies"
    assert next(s for s in sites if s["function"] == "cached")["aside"] == "built in a cached function"
    assert next(s for s in sites if s["function"] == "__init__")["aside"]
    assert not any(s["line"] == 14 for s in sites), "module level: built once"
    assert by


def test_verdicts():
    st = M.settings_of({}, M.SETUP_SETTINGS)
    side = lambda ms, lo, hi: {"ms": ms, "spread": [lo, hi]}     # noqa: E731
    assert M.setup_verdict({"same": True, "per_call": side(3.0, 2.9, 3.1), "once": side(0.01, 0.01, 0.02)}, st) == "gain"
    assert M.setup_verdict({"same": True, "per_call": side(0.012, 0.01, 0.013), "once": side(0.011, 0.01, 0.012)}, st) == "shared"
    assert M.setup_verdict({"same": True, "per_call": side(0.10, 0.09, 0.11), "once": side(0.01, 0.01, 0.02)}, st) == "cheap"
    assert M.setup_verdict({"same": False, "per_call": side(3.0, 2.9, 3.1), "once": side(0.01, 0.01, 0.02)}, st) == "differs"
    assert M.setup_verdict({"same": True, "per_call": side(3.0, 0.5, 6.0), "once": side(1.0, 0.9, 1.1)}, st) == "no_gain"


def test_scan_only_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("CODECOP_CACHE_DIR", str(tmp_path / "cache"))
    app = """import json
import string
from fastapi import FastAPI

app = FastAPI()
GREETING = "Hello ${name}, you have ${count} new ${what}"


@app.get("/a")
async def a():
    with open("config/app.json") as fh:
        cfg = json.load(fh)
    return string.Template(GREETING).substitute(name="x", count=1, what=len(cfg))


@app.get("/b")
async def b(fmt: str):
    return string.Template(fmt)
"""
    root = write(tmp_path / "r", {"app/main.py": app, "app/config/app.json": json.dumps({"k": list(range(120000))}),
                                  "codecop.toml": "[kinds.setup]\ncalls = 30\nruns = 3\n"})
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    out = tmp_path / "out"
    got = CliRunner().invoke(cli.app, ["scan", str(root), "--out", str(out), "--no-upload", "--only", "setup", "--no-agent"], env={"COLUMNS": "200"})
    assert got.exit_code == 0, got.output
    found = [f for f in json.loads((out / "findings.json").read_text())["findings"] if f.get("kind") == "setup"]
    f = next(x for x in found if x["setup"]["what"] == "file.json")
    # measured, and with no agent to read the code behind it never called fixed (sceptic.py)
    assert f["finding"].startswith("SU-") and f["proof"]["level"] == "replay"
    assert (f["outcome"]["state"], f["outcome"]["reason"], f["outcome"]["evidence"]["was"]["state"]) == ("not_judged", "measured_not_reviewed", "fixed")
    assert f["proof"]["sized_by"]["source"] == "code" and f["proof"]["measures"][0]["name"] == "time_per_call"
    v = next(x for x in found if x["setup"]["what"] == "string.Template" and x["setup"]["function"] == "b")
    assert v["outcome"]["state"] == "not_judged" and v["outcome"]["reason"] == "setup.varies_per_call"     # a claim: never "no fix yet"
    t = next(x for x in found if x["setup"]["what"] == "string.Template" and x["setup"]["function"] == "a")
    assert t["outcome"]["state"] == "nothing_to_gain", "a string.Template is as cheap as one build: never a win"


NODE = '''import { z } from 'zod';
import Joi from 'joi';
import Ajv from 'ajv';
import Handlebars from 'handlebars';
import fs from 'fs';
import path from 'path';
import yaml from 'js-yaml';
import { SHARED_SCHEMA } from './schemas';

const ajv = new Ajv();
const USER = { type: 'object', properties: { id: { type: 'integer' }, name: { type: 'string' } } };
const moduleSchema = z.object({ id: z.string() });
const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });

export async function zodHandler(req, res) {
  const schema = z.object({ name: z.string(), tags: z.array(z.string()), meta: z.object({ a: z.number() }) }).strict();
  return res.json(schema.parse(req.body));
}
export async function zodInline(req, res) {
  return res.json(z.object({ id: z.string() }).parse(req.body));
}
export function zodVaries(max) {
  const s = z.object({ name: z.string().max(max) });
  return s.parse({});
}
export function joiHandler(req) {
  const s = Joi.object({ a: Joi.string(), b: Joi.number() });
  return s.validate(req.body);
}
export function ajvNew(req) {
  const local = new Ajv();
  return local.compile(USER)(req.body);
}
export function ajvInline(req) {
  return ajv.compile({ type: 'object', properties: { id: { type: 'integer' } } })(req.body);
}
export function ajvConst(req) {
  return ajv.compile(USER)(req.body);
}
export function ajvElsewhere(req) {
  return ajv.compile(SHARED_SCHEMA)(req.body);
}
export function price(req) {
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(req.amount);
}
export function priceLocale(locale, n) {
  return new Intl.NumberFormat(locale).format(n);
}
export function rows(items) {
  return items.map((x) => new Intl.DateTimeFormat('en-GB').format(x.at));
}
export function render(req) {
  return Handlebars.compile('<b>{{name}}</b> {{#each rows}}{{this}}{{/each}}')(req.body);
}
export function config(req) {
  const a = JSON.parse(fs.readFileSync(path.join(__dirname, 'config', 'app.json'), 'utf8'));
  const b = yaml.load(fs.readFileSync('settings.yaml', 'utf8'));
  return [a, b, JSON.parse(req.body)];
}
export function makeSchema() {
  return z.object({ id: z.string() });
}
class Svc {
  constructor() { this.fmt = new Intl.Collator('en'); }
}
'''
# function -> [(what, state, set aside?)] in line order; a function not listed has no site
NODE_TABLE = {
    "zodHandler": [("zod.object", "replay", False)], "zodInline": [("zod.object", "replay", False)], "zodVaries": [("zod.object", "varies", False)],
    "joiHandler": [("joi.object", "replay", False)], "ajvNew": [("ajv.compile", "replay", False)], "ajvInline": [("ajv.compile", "replay", False)],
    "ajvConst": [("ajv.compile", "replay", False)], "ajvElsewhere": [("ajv.compile", "snippet", False)],
    "price": [("intl.NumberFormat", "replay", False)], "priceLocale": [("intl.NumberFormat", "varies", False)],
    "rows": [("intl.DateTimeFormat", "replay", False)], "render": [("handlebars.compile", "replay", False)],
    "config": [("file.json", "replay", False), ("file.yaml", "replay", False)], "makeSchema": [("zod.object", "replay", True)],
    "constructor": [("intl.Collator", "replay", True)],
}


def test_node_discovery_table(tmp_path):
    """Node: what is a site, which shape is replayed, what varies per call, what is set aside; module level is never a site."""
    from codecop.kinds.setup import node_extract
    root = write(tmp_path, {"server/app.ts": NODE, "server/config/app.json": json.dumps({"k": list(range(300))})})
    sites = node_extract.ts_sites(root, ["server/app.ts"])
    got: dict = {}
    for s in sorted(sites, key=lambda s: s["line"]):
        got.setdefault(s["function"], []).append((s["what"], s["state"], bool(s["aside"])))
    assert got == NODE_TABLE
    by = {(s["function"], s["what"]): s for s in sites}
    assert by[("zodHandler", "zod.object")]["shape"] == {"props": 4, "depth": 2}
    assert by[("ajvNew", "ajv.compile")]["shape"]["new_instance"] and by[("ajvConst", "ajv.compile")]["shape"]["schema"] == "const"
    assert by[("ajvInline", "ajv.compile")]["shape"]["schema"] == "inline" and not by[("ajvInline", "ajv.compile")]["shape"]["new_instance"]
    assert by[("rows", "intl.DateTimeFormat")]["loop"] == "each"
    f = by[("config", "file.json")]["shape"]
    assert f["found"] and f["bytes"] == (root / "server/config/app.json").stat().st_size
