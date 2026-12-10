"""Measurements of the setup kind for Node in CodeCop's own child (run_node_setup.js), cached like the Python ones in
`<out>/kinds/setup-measure.json`, and the words of a Node finding. Node is the calls kind's (`[kinds.setup] node`, else
`node` on PATH); a library (zod, joi, ajv, handlebars, ejs, js-yaml, yaml) is installed once into CodeCop's cache with npm
at the range the repository's package.json names, scripts off (the calls kind's provisioning). The result has the shape
of `loop.measure.SetupMeasurer.build`, so the verdict (`setup_verdict`) is the Python kind's."""

from __future__ import annotations

from pathlib import Path

from ..calls.harness import Runtimes, Unavailable
from ..calls.measure import Cache, med, spread
from ..loop.measure import MEASURE_VERSION, SETUP_SETTINGS, settings_of
from ..loop.node_measure import package_range

HERE = Path(__file__).parent
WORDS = {"zod.object": "a zod schema", "joi.object": "a Joi schema", "ajv.compile": "a JSON-schema validator (ajv.compile)",
         "handlebars.compile": "a Handlebars template", "ejs.compile": "an EJS template"}


def words(what: str) -> str:
    if what.startswith("intl."):
        return f"an Intl.{what[5:]}"
    return WORDS.get(what, "")


def stand_in(c: dict) -> str:
    w, sh = c["what"], c.get("shape") or {}
    if w.startswith("intl."):
        return f"the same Intl class ({'with' if sh.get('options') else 'without'} options, locale en-US); generated values"
    if w in ("zod.object", "joi.object"):
        return f"a generated schema with {sh.get('props')} properties, depth {sh.get('depth')}; generated values; yours is not run"
    if w == "ajv.compile":
        how = "a new Ajv per call" if sh.get("new_instance") else "a schema literal per call on a shared Ajv" if sh.get("schema") == "inline" \
            else "the same schema object on a shared Ajv"
        return f"a generated JSON schema with {sh.get('props')} properties, depth {sh.get('depth')}, compiled as written ({how}); generated instances"
    if w.endswith(".compile"):
        return f"a generated template of the same length ({sh.get('chars')} characters) and tag counts; yours is not run"
    return "a generated file of the same size and format (its content is never read)"


def fix_text(c: dict) -> str:
    w = c["what"]
    fn = c.get("function") or "the function"
    if w.startswith("file."):
        return ("// once: parse at start-up, or keep the parsed value and re-read only when fs.statSync(path).mtimeMs changes\n"
                "let cached, stamp;\nfunction loadConfig() { /* stat; parse only when the stamp changed */ }")
    return f"// once, at module level: build {words(w)} and reuse it\nconst BUILT = ...;  // the same expression\n// in {fn}: use BUILT"


class NodeSetupMeasurer:
    def __init__(self, settings: dict, root: Path | None, out_dir: Path | None):
        self.st = settings_of(settings, SETUP_SETTINGS)
        self.rt = Runtimes({"node": (settings or {}).get("node") or "", "provision": self.st.get("provision", True)}, root)
        self.root = root
        self.cache = Cache(Path(out_dir) / "kinds" / "setup-measure.json" if out_dir else None)
        self._ver: dict[str, str] = {}

    def _env(self, lib: str) -> dict:
        if not lib:
            return {}
        if lib not in self.rt.node_pins:
            rng = package_range(self.root, lib)
            if rng:
                self.rt.node_pins[lib] = rng
        d, _ = self.rt.node_package(lib)
        return {"NODE_PATH": d}

    def _call(self, req: dict, lib: str, timeout_s: float) -> dict:
        exe = self.rt.node()[0]
        env = self._env(lib)
        self.rt._node = ([exe, str(HERE / "run_node_setup.js")], "")      # this kind's harness on the same Node
        try:
            got, _, killed = self.rt.call("node", req, lib="", timeout_s=timeout_s, env=env)
        finally:
            self.rt._node = None
        if killed:
            raise RuntimeError("the harness child was stopped at its timeout")
        if not got or got.get("error"):
            raise RuntimeError(f"harness: {got.get('error') or 'no answer'}"[:160])
        return got

    def version(self, lib: str) -> str:
        if lib not in self._ver:
            got = self._call({"op": "version", "lib": lib}, lib, 60)
            self._ver[lib] = f"Node {got.get('node', '')}" + (f", {lib} {(got.get('libs') or {}).get(lib, '?')}" if lib else "")
        return self._ver[lib]

    def build(self, what: str, shape: dict, lib: str) -> dict:
        try:
            version = self.version(lib)
        except RuntimeError as e:
            raise Unavailable(str(e)) from e
        st = self.st
        key = Cache.key(MEASURE_VERSION, "node-setup", what, shape, version, int(st["calls"]), int(st["runs"]))
        got = self.cache.get(key)
        if got:
            return got
        raw = self._call({"op": "setup", "what": what, "shape": shape, "lib": lib, "calls": int(st["calls"]), "runs": int(st["runs"]),
                          "seed": 1}, lib, float(st["child_timeout_s"]))
        res = {"what": what, "runtime": version, "calls": raw.get("calls"), "runs": raw.get("runs"), "same": bool(raw.get("same")),
               "compared": raw.get("compared")}
        for side in ("per_call", "once"):
            v = raw.get(side) or {}
            res[side] = {"ms": med(v.get("ms") or []), "spread": spread(v.get("ms") or []), "peak_bytes": v.get("peak_bytes")}
        self.cache.put(key, res)
        return res


__all__ = ["NodeSetupMeasurer", "words", "stand_in", "fix_text"]
