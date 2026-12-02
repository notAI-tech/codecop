"""The same-output check of the exec harness (CodeCop's code, copied into every exec container input).

Each output is reduced to a record `{h, s, v}`: `h` the exact hash of the whole value, `s` the hash of its structure with
every float replaced by a marker, `v` the floats in order (capped). Two outputs are the same when `h` is equal (exact);
else, unless the plan says exact only, when `s` is equal and every float is within `rtol`/`atol` (tolerance: always
reported as tolerance, with the largest difference, never as exact). Exception types compare by name.
"""

import hashlib
import json
import math

MAX_FLOATS = 100_000


def _walk(v, floats, depth=0):
    """A JSON-able skeleton of v with floats taken out (in order)."""
    if depth > 60:
        return "<deep>"
    if isinstance(v, bool) or v is None or isinstance(v, int) or isinstance(v, str):
        return v
    if isinstance(v, float):
        floats.append(v)
        return "<f>"
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"<b>": hashlib.sha256(bytes(v)).hexdigest()}
    if isinstance(v, dict):
        return {"<d>": [[_walk(k, floats, depth + 1), _walk(x, floats, depth + 1)] for k, x in sorted(v.items(), key=lambda kv: repr(kv[0]))]}
    if isinstance(v, (list, tuple)):
        return [_walk(x, floats, depth + 1) for x in v]
    if isinstance(v, (set, frozenset)):
        return {"<s>": sorted((_walk(x, floats, depth + 1) for x in v), key=repr)}
    if hasattr(v, "model_dump"):
        try:
            return {"<m>": type(v).__name__, "v": _walk(v.model_dump(mode="python"), floats, depth + 1)}
        except Exception:       # noqa: BLE001
            pass
    if hasattr(v, "tolist"):     # numpy arrays and scalars
        try:
            return {"<a>": _walk(v.tolist(), floats, depth + 1)}
        except Exception:       # noqa: BLE001
            pass
    if hasattr(v, "__dict__") and not callable(v):
        return {"<o>": type(v).__name__, "v": _walk({k: x for k, x in vars(v).items() if not k.startswith("_")}, floats, depth + 1)}
    return {"<r>": type(v).__name__}


def record(v) -> dict:
    floats: list = []
    skel = json.dumps(_walk(v, floats), sort_keys=True, default=str)
    exact = hashlib.sha256((skel + "|" + ",".join(repr(f) for f in floats)).encode()).hexdigest()
    return {"h": exact, "s": hashlib.sha256(skel.encode()).hexdigest(), "v": floats[:MAX_FLOATS]}


def exception_record(name: str) -> dict:
    h = hashlib.sha256(("<exc>" + name).encode()).hexdigest()
    return {"h": h, "s": h, "v": []}


def compare(a: list, b: list, *, rtol: float, atol: float, exact_only: bool) -> dict:
    """{held, mode, compared, differed, max_diff}: a and b are lists of records, one per input, in order."""
    out = {"held": True, "mode": "exact", "compared": min(len(a), len(b)), "differed": 0, "max_diff": 0.0}
    if len(a) != len(b):
        out.update(held=False, differed=abs(len(a) - len(b)))
        return out
    for x, y in zip(a, b):
        if x["h"] == y["h"]:
            continue
        if exact_only or x["s"] != y["s"] or len(x["v"]) != len(y["v"]):
            out["differed"] += 1
            continue
        worst, ok = 0.0, True
        for p, q in zip(x["v"], y["v"]):
            if p == q or (math.isnan(p) and math.isnan(q)):
                continue
            if not (math.isfinite(p) and math.isfinite(q)):
                ok = False
                break
            d = abs(p - q)
            worst = max(worst, d)
            if d > atol + rtol * abs(q):
                ok = False
                break
        if ok:
            out["mode"] = "tolerance"
            out["max_diff"] = max(out["max_diff"], worst)
        else:
            out["differed"] += 1
    out["held"] = out["differed"] == 0
    return out
