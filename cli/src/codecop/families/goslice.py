"""Pure slice of a Go builder, evaluated under the isolation contract (isolate.py): basis "builder evaluated".

For one Go package directory the slicer (goslice_tool/main.go, CodeCop's own code) parses the package, takes every
function that returns a string and whose whole closure uses only an allowlist of standard packages (no I/O, no network,
no database, no goroutines), writes them into a standalone program with a driver that calls each over its enumerable
arguments (bools, constants of a named type, nil and a zero struct), and the program prints one JSON line per call.

Two isolated runs per package, neither with the repository mounted:
  1. slice: input = the slicer's source and a copy of the package's non-test .go files (and the data files its
     go:embed lines name); output = the generated program.
  2. evaluate: input = the generated program only; output = the builder's statements.

The outputs are then mapped to the package's run-time-built call sites: the site's template matches an output (the
whole statement), or the site's function calls a builder whose output starts like the site's text, or the site's
call-expression parts are filled by outputs and the rest by the static rules.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import tarfile
from collections import defaultdict
from pathlib import Path

from ..realdb.match import shape
from . import holes, isolate, model

TOOL = Path(__file__).with_name("goslice_tool")
DATA_EXT = (".sql", ".tmpl", ".tpl", ".txt", ".json")
SQLY = re.compile(r"^\s*\(?\s*(SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b", re.I)
PH = re.compile(r"«([^»]*)»")
DEFAULTS = {"max_package_bytes": 4_000_000, "max_outputs_per_site": 32}


def package_files(root: Path, pkg: str, max_bytes: int) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    total = 0
    base = root / pkg
    for dirpath, _dirs, names in os.walk(base):
        rel_dir = os.path.relpath(dirpath, base)
        if rel_dir != "." and not any(n.endswith(DATA_EXT) for n in names):
            continue
        for n in sorted(names):
            rel = os.path.normpath(os.path.join(rel_dir, n))
            if isolate.ENV_FILE.search(rel) or n.endswith("_test.go"):
                continue
            if rel_dir == "." and n.endswith(".go") or n.endswith(DATA_EXT):
                p = Path(dirpath) / n
                try:
                    data = p.read_bytes()
                except OSError:
                    continue
                total += len(data)
                if total > max_bytes:
                    return out
                out[f"pkg/{rel}"] = data
        if rel_dir == ".":
            continue
    return out


def slice_and_run(root: Path, pkg: str, out_dir: Path | None, settings: dict | None = None) -> dict:
    """{pkg, report, outputs: [{fn, args, out, panic}], audits: [..], error?}"""
    cfg = {**DEFAULTS, **(settings or {})}
    image = (cfg.get("images") or isolate.DEFAULTS["images"])["go"]
    files = {f"tool/{n}": (TOOL / n).read_bytes() for n in ("main.go", "go.mod")}
    files.update(package_files(Path(root), pkg, int(cfg["max_package_bytes"])))
    res = {"pkg": pkg, "report": {}, "outputs": [], "audits": []}
    r1 = isolate.run(files, "cd /work/in/tool && go build -o /work/slicer . && /work/slicer /work/in/pkg /work/slice >/dev/null "
                            "&& cd /work/slice && tar -czf - . | base64", image=image, out_dir=out_dir, purpose="slice", ref=pkg,
                     settings=cfg.get("isolate"))
    res["audits"].append(r1["audit"])
    if not r1["accepted"] or r1["exit"] != 0:
        res["error"] = "slice step failed" if r1["accepted"] else "slice step refused by its audit"
        res["stderr"] = r1["stderr"][-600:]
        return res
    try:
        blob = base64.b64decode("".join(r1["stdout"].split()))
        slice_files: dict[str, bytes] = {}
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            for m in tar.getmembers():
                if m.isfile():
                    slice_files[os.path.normpath(m.name)] = tar.extractfile(m).read()
    except (ValueError, tarfile.TarError) as e:
        res["error"] = f"slice output unreadable: {e}"
        return res
    res["report"] = json.loads(slice_files.pop("report.json", b"{}") or b"{}")
    if not any(str(v).startswith("ok") for v in res["report"].values()):
        res["error"] = "no pure string builder in the package"
        return res
    r2 = isolate.run(slice_files, "go build -o /work/prog . && /work/prog", image=image, out_dir=out_dir, purpose="evaluate",
                     ref=pkg, settings=cfg.get("isolate"))
    res["audits"].append(r2["audit"])
    if not r2["accepted"]:
        res["error"] = "evaluate step refused by its audit"
        return res
    if r2["exit"] != 0 and not r2["stdout"].strip():
        res["error"] = "slice did not compile"
        res["stderr"] = r2["stderr"][-600:]
        return res
    for line in r2["stdout"].splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("fn"):
            res["outputs"].append(o)
    return res


def _seq(parts: list[str], sh: str) -> bool:
    if not sh.startswith(parts[0]) or not sh.endswith(parts[-1]):
        return False
    i = 0
    for p in parts:
        j = sh.find(p, i)
        if j < 0:
            return False
        i = j + len(p)
    return True


def usable(o: dict) -> bool:
    return not o.get("panic") and bool(SQLY.match(o.get("out") or "")) and "ZZARG" not in (o.get("out") or "")


def condition(o: dict) -> str:
    return f"{o['fn']}({', '.join(o.get('args') or [])})"


def map_site(site: dict, outs: dict[str, list[dict]], src: holes.Source) -> tuple[list[tuple[str, str]], str]:
    """Statements of one site from the package's builder outputs: ([(sql, condition)], how)."""
    sql = site.get("sql") or ""
    fam: list[tuple[str, str]] = []
    win = holes.func_window(src.text(site["file"]), int(site.get("line") or 1), "go")
    if sql.strip():
        parts = shape(sql).split("«»")
        fixed = sum(len(p) for p in parts)
        if len(parts) > 1 and fixed >= 40:
            for os_ in outs.values():
                for o in os_:
                    if usable(o):
                        so = shape(o["out"])
                        if fixed >= 0.5 * len(so) and _seq(parts, so):
                            fam.append((o["out"], condition(o)))
        if fam:
            return fam, "whole statement = builder output"
        pre = parts[0][:60]
        for fn, os_ in outs.items():
            if re.search(r"\b" + re.escape(fn) + r"\(", win):
                for o in os_:
                    if usable(o) and len(pre) >= 30 and shape(o["out"]).startswith(pre):
                        fam.append((o["out"], condition(o)))
        if fam:
            return fam, "the site's function calls a builder"
        calls = {}
        for m in PH.finditer(sql):
            mm = re.fullmatch(r"(?:\w+\.)?(\w+)\((.*)\)", m.group(1).strip(), re.S)
            if mm and mm.group(1) in outs:
                calls[m.group(1)] = [o for o in outs[mm.group(1)] if not o.get("panic") and "ZZARG" not in o["out"]]
        if calls and all(calls.values()):
            n = max(len(v) for v in calls.values())
            for i in range(n):
                filled = PH.sub(lambda m: calls[m.group(1)][i % len(calls[m.group(1)])]["out"] if m.group(1) in calls else m.group(0), sql)
                cond = ", ".join(condition(v[i % len(v)]) for v in calls.values())
                if "«" in filled:
                    vs, _ = holes.fill({**site, "sql": filled}, src)
                    fam += [(v["sql"], f"{cond}; {v['condition']}") for v in vs[:3] if v["basis"] == "filled"]
                else:
                    fam.append((filled, cond))
            if fam:
                return fam, "parts filled by builder outputs"
        return [], ""
    ex = (site.get("expr") or "") + win
    for fn, os_ in outs.items():
        if re.search(r"\b" + re.escape(fn) + r"\(", ex):
            fam += [(o["out"], condition(o)) for o in os_ if usable(o)]
    return fam, "the site's argument calls a builder" if fam else ""


def evaluate(out_dir: Path, root: Path, inventory: dict, sites: list[dict] | None = None, settings: dict | None = None,
             log=lambda m: None) -> dict:
    """Slice every package that holds a Go run-time-built site; record what each site got in families_evaluated.json."""
    from .build import EVALUATED, is_built, load
    cfg = {**DEFAULTS, **(settings or {})}
    sites = sites if sites is not None else [s for s in inventory.get("call_sites") or [] if s.get("language") == "go" and is_built(s)]
    by_pkg: dict[str, list[dict]] = defaultdict(list)
    for s in sites:
        by_pkg[os.path.dirname(s["file"])].append(s)
    src = holes.Source(root)
    doc = load(Path(out_dir) / EVALUATED, {}) or {}
    rows = {r["site_id"]: r for r in doc.get("sites") or []}
    packages = {p["pkg"]: p for p in doc.get("packages") or []}
    for pkg, ss in sorted(by_pkg.items(), key=lambda kv: -len(kv[1])):
        res = slice_and_run(Path(root), pkg, out_dir, cfg)
        outs: dict[str, list[dict]] = defaultdict(list)
        for o in res["outputs"]:
            outs[o["fn"]].append(o)
        packages[pkg] = {"pkg": pkg, "sites": len(ss), "error": res.get("error", ""), "pure": sum(1 for v in res["report"].values() if str(v).startswith("ok")),
                         "impure": sum(1 for v in res["report"].values() if str(v).startswith("impure")), "outputs": len(res["outputs"]),
                         "accepted": all(a["accepted"] for a in res["audits"])}
        log(f"{pkg}: {packages[pkg]}")
        for s in ss:
            row = rows.setdefault(s["id"], {"site_id": s["id"], "variants": [], "unbuilt": []})
            row["variants"] = [v for v in row["variants"] if v.get("source") != "goslice"]
            row["unbuilt"] = [u for u in row["unbuilt"] if u.get("source") != "goslice"]
            if res.get("error"):
                row["unbuilt"].append({"condition": "builder evaluation", "reason": "slice_not_evaluated", "detail": res["error"], "source": "goslice"})
                continue
            fam, how = map_site(s, outs, src)
            seen = set()
            for sql, cond in fam:
                vid = model.variant_id(sql)
                if vid in seen:
                    continue
                seen.add(vid)
                row["variants"].append({"sql": sql, "basis": "evaluated", "condition": cond, "source": "goslice", "how": how})
                if len(seen) >= int(cfg["max_outputs_per_site"]):
                    break
            if not fam:
                row["unbuilt"].append({"condition": "builder evaluation", "reason": "no_builder_output_matches", "source": "goslice"})
    doc = {"schema_version": 1, "sites": list(rows.values()), "packages": list(packages.values()),
           "drivers": doc.get("drivers") or []}
    (Path(out_dir) / EVALUATED).write_text(json.dumps(doc, indent=1))
    return doc
