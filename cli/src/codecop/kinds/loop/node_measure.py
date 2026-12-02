"""Measurements of the loop kind for Node in CodeCop's own child (run_node_loop.js), cached like the Python ones in
`<out>/kinds/loop-measure.json`. Node is the calls kind's (`[kinds.loop] node`, else `node` on PATH); a bcrypt package
(`bcryptjs`, `bcrypt-ts`) is installed once into CodeCop's cache with npm at the range the repository's package.json names,
scripts off (the calls kind's provisioning)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..calls.harness import Runtimes, Unavailable
from ..calls.measure import Cache
from .measure import LOOP_SETTINGS, MEASURE_VERSION, curve, settings_of
from .node_codecs import NODE_CODECS, NOT_REPLAYED

HERE = Path(__file__).parent


def package_range(root: Path | None, pkg: str) -> str:
    """The version range the repository's package.json files name for `pkg` (the first exact or caret/tilde range)."""
    if not root:
        return ""
    pats = ("package.json", "*/package.json", "*/*/package.json", "*/*/*/package.json")
    for p in [p for pat in pats for p in Path(root).glob(pat) if "node_modules" not in p.parts][:300]:
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        for sec in ("dependencies", "devDependencies"):
            v = (doc.get(sec) or {}).get(pkg) if isinstance(doc.get(sec), dict) else None
            if isinstance(v, str) and re.fullmatch(r"[\^~]?\d[\w.\-]*", v):
                return v
    return ""


class NodeLoopMeasurer:
    def __init__(self, settings: dict, root: Path | None, out_dir: Path | None):
        self.st = settings_of(settings, LOOP_SETTINGS)
        self.rt = Runtimes({"node": (settings or {}).get("node") or "", "provision": self.st.get("provision", True)}, root)
        self.root = root
        self.cache = Cache(Path(out_dir) / "kinds" / "loop-measure.json" if out_dir else None)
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
        self.rt._node = ([exe, str(HERE / "run_node_loop.js")], "")      # this kind's harness on the same Node
        try:
            got, _, killed = self.rt.call("node", req, lib="", timeout_s=timeout_s, env=self._env(lib))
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
            v = f"Node {got.get('node', '')}"
            if lib:
                v += f", {lib} {(got.get('libs') or {}).get(lib, '?')}"
            self._ver[lib] = v
        return self._ver[lib]

    def codec(self, call: str, sizes: list[int], handlers: int, workers: int, rounds: int | None) -> dict:
        if call in NOT_REPLAYED:
            raise Unavailable("the native bcrypt package needs its install script (a compiled addon); CodeCop installs with scripts off")
        row = NODE_CODECS[call]
        lib = row["lib"]
        st = self.st
        version = self.version(lib)
        modes = ["before", row["fix"]] + (["worker"] if row["fix"] == "async" and st["process_pool"] else [])
        sizes = sorted({max(1, min(int(s), int(st["max_size_bytes"]))) for s in sizes})
        key = Cache.key(MEASURE_VERSION, "node-codec", call, version, sizes, handlers, workers, rounds, modes,
                        {k: st[k] for k in ("runs", "heartbeat_ms", "max_inflight_bytes")})
        got = self.cache.get(key)
        if got:
            return got
        t = time.monotonic()
        by_size = {str(x): max(2, min(int(handlers), int(st["max_inflight_bytes"]) // max(x, 1))) for x in sizes}
        raw = self._call({"op": "codec", "call": call, "lib": lib, "sizes": sizes, "handlers": int(handlers), "handlers_by_size": by_size,
                          "heartbeat_ms": float(st["heartbeat_ms"]), "runs": int(st["runs"]), "modes": modes, "workers": int(workers),
                          "rounds": rounds, "seed": 1}, lib, float(st["child_timeout_s"]))
        res = {"call": call, "runtime": version, "handlers": int(handlers), "workers": int(workers), "rounds": rounds,
               "heartbeat_ms": float(st["heartbeat_ms"]), "runs": int(st["runs"]), "cpus": raw.get("cpus"),
               "seconds": round(time.monotonic() - t, 1), "fixes": modes[1:], "sizes": curve(raw.get("sizes") or [], int(handlers))}
        for r_raw, r in zip(raw.get("sizes") or [], res["sizes"]):
            r["label"] = r_raw.get("label") or ""
            for m, runs in (r_raw.get("modes") or {}).items():
                if m in r["modes"] and runs:
                    r["modes"][m]["eld_max_ms"] = sorted(x.get("eld_max_ms") or 0 for x in runs)[len(runs) // 2]
        self.cache.put(key, res)
        return res


__all__ = ["NodeLoopMeasurer", "package_range"]
