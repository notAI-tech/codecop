"""One render job: the render profile's targets rendered in a container, the generic checks per element, the files written
in the out-dir layout of `uirender/__init__.py` (the frontend part's sandbox, step 2).

The container: no network, a read-only root, no capabilities, no new privileges, user 1000, a memory and pids cap, /tmp
on a tmpfs (HOME and the XDG dirs there: Chromium needs them), the cache volume with the staged repository, a hard
timeout inside (`timeout`, and the driver's own timer) and outside. One render at a time per process (renders in
parallel hung a 4 GB VM).
"""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import tarfile
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import exec as X
from . import CHECKS, FRONTEND_DIR, artifact, settings as settings_of
from . import stage

DRIVER = Path(__file__).parent / "driver.cjs"
_LOCK = threading.Lock()
SAFE_ID = re.compile(r"[^A-Za-z0-9_-]")


def _job_files(job: dict) -> dict:
    return {"job.json": json.dumps(job), "driver.cjs": DRIVER.read_text()}


def _pack(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def container_args(rt: str, st: dict, vol: str) -> list[str]:
    return ["--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "1000:1000", "--pids-limit", str(int(st["pids"])), "--cpus", str(st["cpus"]),
            "--memory", str(st["memory"]), "--memory-swap", str(st["memory"]),
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={st['tmp_size']},mode=1777",
            "-e", "HOME=/tmp", "-e", "XDG_CONFIG_HOME=/tmp/.config", "-e", "XDG_CACHE_HOME=/tmp/.cache",
            "-e", "NEXT_TELEMETRY_DISABLED=1",
            *(["--runtime", st["runtime"]] if st.get("runtime") else []),
            "-v", stage._vol_arg(rt, vol), *stage._labels("ui-render")]


def _read_output(logs: str, nonce: str) -> bytes | None:
    m = re.search(re.escape(nonce) + r"BEGIN\n(.*?)\n" + re.escape(nonce) + "END", logs, re.S)
    if not m:
        return None
    try:
        return base64.b64decode("".join(m.group(1).split()))
    except ValueError:
        return None


def run_job(prep: dict, job: dict, st: dict) -> tuple[dict | None, Path | None, str, int, bool]:
    """(the driver's result.json, a temp dir with its files, the container's last log lines, exit code, OOM-killed)."""
    rt = X.runtime()
    nonce = uuid.uuid4().hex
    job = {**job, "nonce": nonce, "settings": st, "root": prep["dir"], "app": prep["app"]}
    b64 = base64.b64encode(_pack(_job_files(job))).decode()
    chunks = [b64[i:i + stage.CHUNK] for i in range(0, len(b64), stage.CHUNK)] or [""]
    hard = int(st["timeout_s"]) + 30
    script = ("set -e; mkdir -p /tmp/in; printf '%s' " + " ".join(f'"$CODECOP_IN_{i}"' for i in range(len(chunks)))
              + " | base64 -d | tar -xz -C /tmp/in; " + " ".join(f"unset CODECOP_IN_{i};" for i in range(len(chunks)))
              + f" exec timeout -k 5 {hard} node /tmp/in/driver.cjs")
    args = container_args(rt, st, prep["volume"])
    for i, c in enumerate(chunks):
        args += ["-e", f"CODECOP_IN_{i}={c}"]
    args += [str(st["image"]), "sh", "-c", script]
    rc, out, oom = X._detached(rt, args, f"codecop-ui-render-{uuid.uuid4().hex[:10]}", hard + 90)
    text = out.decode("utf-8", "replace")
    blob = _read_output(text, nonce)
    tail = text.split(nonce + "BEGIN")[0][-4000:]
    if blob is None:
        return None, None, tail, rc, oom
    tmp = Path(tempfile.mkdtemp(prefix="codecop-ui-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            tf.extractall(tmp, filter="data")       # the container wrote it: no absolute path, no link out of tmp
        res = json.loads((tmp / "result.json").read_text())
    except (tarfile.TarError, OSError, ValueError):
        shutil.rmtree(tmp, ignore_errors=True)
        return None, None, tail, rc, oom
    return res, tmp, tail, rc, oom


def _match(elements: list[dict], wanted: list[dict]) -> dict[str, str]:
    """The caller's element id -> the rendered element's key: same tag or role, the caller's label in its name or text."""
    out = {}
    for w in wanted:
        label = (w.get("label") or "").strip().lower()
        tag, role = (w.get("tag") or "").lower(), (w.get("role") or "").lower()
        for e in elements:
            if (tag and tag not in (e["tag"], e.get("role"))) or (role and role != e.get("role")):
                continue
            hay = f"{e.get('name') or ''} {e.get('text') or ''}".lower()
            if not label or label in hay:
                out[w["id"]] = e["key"]
                break
    return out


def _element_state(e: dict) -> tuple[str, str]:
    if e["problems"]:
        return "problem", ""
    if not e.get("visible_in"):
        return "not_rendered", "hidden"
    return "fine", ""


def write_target(out_dir: Path, tmp: Path, tr: dict, wanted: list[dict], meta: dict) -> dict:
    """frontend/render/<target>/: the files, and result.json with per element its state, checks and artifacts."""
    tid = SAFE_ID.sub("_", str(tr.get("id")))
    dest = out_dir / FRONTEND_DIR / "render" / tid
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    src = tmp / tid
    if src.is_dir():
        for p in src.rglob("*"):
            if p.is_file() and p.suffix in (".png", ".json"):
                q = dest / p.relative_to(src)
                q.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, q)

    def art(rel: str, kind: str) -> dict | None:
        p = dest / rel if rel else None
        return artifact(out_dir, p, kind) if p and p.is_file() else None

    elements = []
    for e in (tr.get("elements") or {}).values():
        state, reason = _element_state(e)
        problems = []
        for p in e.get("problems") or []:
            arts = [a for a in (art(p.get("shot") or "", "screenshot"), art(p.get("probe") or "", "probe")) if a]
            problems.append({"check": p["check"], "how": p.get("how") or "", "width": p.get("width"), "theme": p.get("theme"),
                             "theme_seen": p.get("theme_seen") or p.get("theme"), "detail": p.get("detail") or {}, "artifacts": arts})
        elements.append({"key": e["key"], "tag": e["tag"], "role": e.get("role") or "", "name": e.get("name"), "owners": e.get("owners") or [],
                         "text": e.get("text") or "", "state": state, "reason": reason, "checks": e.get("checks") or {},
                         "handlers": e.get("handlers") or [], "problems": problems})
    rendered = tr.get("state") == "rendered"
    by_id = _match(elements, wanted) if wanted else {}
    asked = []
    for w in wanted:
        k = by_id.get(w["id"])
        e = next((x for x in elements if x["key"] == k), None)
        if not rendered:
            asked.append({"id": w["id"], "state": "not_rendered", "reason": tr.get("reason") or "page_failed"})
        elif e is None:
            asked.append({"id": w["id"], "state": "not_rendered", "reason": "element_not_found"})
        else:
            asked.append({"id": w["id"], "key": k, "state": e["state"], "reason": e["reason"]})
    variants = []
    for v in tr.get("variants") or []:
        variants.append({**{k: v.get(k) for k in ("width", "theme", "theme_seen", "loaded", "visible_keys", "elements", "status", "error", "steps")},
                         "console_errors": (v.get("console_errors") or [])[:20], "network_failures": len(v.get("network_failures") or []),
                         "unmatched_requests": (v.get("unmatched_requests") or [])[:20],
                         "page_shot": art(v.get("page_shot") or "", "screenshot")})
    probes = [{"id": p.get("id"), "ok": p.get("ok"), "error": p.get("error") or "", "result": p.get("result"),
               "width": p.get("width"), "theme": p.get("theme"), "theme_seen": p.get("theme_seen") or p.get("theme"),
               "artifacts": [a for a in [art(p.get("file") or "", "probe")] + [art(s, "screenshot") for s in p.get("shots") or []] if a]}
              for p in tr.get("probes") or []]
    counts = {s: sum(1 for e in elements if e["state"] == s) for s in ("fine", "problem", "not_rendered")}
    by_check = {c: sum(1 for e in elements for p in e["problems"] if p["check"] == c) for c in CHECKS}
    res = {"target": tr.get("id"), "method": tr.get("method"), "url": tr.get("url"), "state": tr.get("state") or "not_rendered",
           "reason": tr.get("reason") or "", "detail": (tr.get("detail") or "")[:3000], "widths": meta["widths"], "themes": meta["themes"],
           "checks_run": list(CHECKS), "counts": counts, "problems_by_check": by_check, "page_errors": tr.get("page_errors") or [],
           "variants": variants, "elements": elements, "asked": asked, "probes": probes,
           "components": dict(sorted((tr.get("components") or {}).items())[:3000])}
    (dest / "result.json").write_text(json.dumps(res, indent=1))
    return res


def _audit(out_dir: Path, rec: dict) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        with open(out_dir / X.AUDIT_FILE, "a") as fh:
            fh.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec}) + "\n")
    except OSError:
        pass


def render(root: Path, out_dir: Path, profile: dict, *, targets: list[str] | None = None, widths: list[int] | None = None,
           themes: list[str] | None = None, elements: list[dict] | None = None, probes: list[dict] | None = None,
           settings: dict | None = None, _prepared: dict | None = None) -> dict:
    """Render the profile's targets (all, or the ids given) and run the generic checks at the widths and themes given
    (the product profile's; the settings' defaults when none). elements: [{id, target, tag?, role?, label?}] the caller
    wants a state for (the inventory); probes: [{id, target, code, width?, theme?}] the agent's scripts.
    Returns {ok, reason, detail, targets: [result per target], setup: {...}, seconds}."""
    st = settings_of(settings)
    st["runtime"] = X.policy(Path(root))["settings"]["runtime"]
    out_dir = Path(out_dir)
    widths = [int(w) for w in (widths or st["widths"])]
    themes = [t for t in (themes or st["themes"]) if t in ("light", "dark")] or ["light"]
    chosen = [t for t in profile.get("targets") or [] if not targets or t.get("id") in targets]
    t0 = time.monotonic()
    if not chosen:      # nothing to render: no staging, no install
        summary = {"ok": True, "reason": "no_targets", "detail": "", "setup": {}, "targets": [], "widths": widths,
                   "themes": themes, "seconds": 0.0}
        p = out_dir / FRONTEND_DIR / "render.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(summary, indent=1))
        return summary
    with _LOCK:
        prep = _prepared or stage.prepare(Path(root), st, profile.get("app_dir") or "", audit=lambda r: _audit(out_dir, r))
        summary = {"ok": prep.get("ok", False), "reason": prep.get("reason", ""), "detail": (prep.get("detail") or "")[-3000:],
                   "setup": {k: prep.get(k) for k in ("volume", "key", "manager", "installed", "files", "bytes", "left_out", "seconds",
                                                    "local_packages", "local_not_used", "missing_packages", "npmrc", "package_sources")},
                   "targets": [], "widths": widths, "themes": themes}
        if prep.get("ok"):
            for method in ("harness", "dev_server"):
                group = [t for t in chosen if t.get("method") == method]
                if not group:
                    continue
                job = {"targets": group, "widths": widths, "themes": themes, "mocks": profile.get("mocks") or [],
                       "cookies": profile.get("cookies") or [], "local_storage": profile.get("local_storage") or {},
                       "theme_mode": profile.get("theme_mode") or "media", "theme_attr": profile.get("theme_attr") or "",
                       "harness": profile.get("harness") or {}, "dev": profile.get("dev_server") or {},
                       "probes": [p for p in probes or [] if p.get("target") in {t["id"] for t in group}]}
                t1 = time.monotonic()
                res, tmp, tail, rc, oom = run_job(prep, job, st)
                secs = round(time.monotonic() - t1, 1)
                _audit(out_dir, {"purpose": "ui-render", "method": method, "targets": [t["id"] for t in group], "exit": rc,
                                 "seconds": secs, "oom": oom, "network": "none", "image": st["image"], "user": "1000",
                                 "read_only_root": True, "mounts": [f"{prep['volume']}:/cache"]})
                if res is None:
                    reason = "out_of_memory" if oom else ("timeout" if rc in (124, 137) else "render_setup_failed")
                    # the kernel stopped it for memory: say so with the limit and the setting that raises it
                    why = f"out of memory at {st['memory']} ([kinds.ui.render] memory)\n" if oom else ""
                    if oom:
                        summary["memory"] = str(st["memory"])
                    for t in group:
                        summary["targets"].append({"target": t["id"], "method": method, "state": "not_rendered", "reason": reason,
                                                   "detail": why + tail[-3000:], "seconds": secs})
                    continue
                try:
                    setup = res.get("setup") or {}
                    for t in group:
                        tr = next((x for x in res.get("targets") or [] if x.get("id") == t["id"]), None)
                        if tr is None and setup.get("ok") and res.get("timed_out"):     # not started before the job's time ran out
                            tr = {"id": t["id"], "method": method, "state": "not_rendered", "reason": "timeout",
                                  "detail": f"the render job ran out of time ({st['timeout_s']} s) before this target"}
                        elif tr is None or not setup.get("ok"):
                            tr = {"id": t["id"], "method": method, "state": "not_rendered",
                                  "reason": setup.get("reason") or "render_setup_failed", "detail": setup.get("detail") or tail[-3000:]}
                        wanted = [e for e in elements or [] if e.get("target") == t["id"]]
                        r = write_target(out_dir, tmp, tr, wanted, {"widths": widths, "themes": themes})
                        unm = sorted({u for v in r.get("variants") or [] for u in v.get("unmatched_requests") or []})[:20]
                        # steps that did not run leave the page in another state than the target is for (its dialog
                        # never opened): said to the profile's repair, the page is still checked as it is
                        bad = [{"step": x.get("step"), "error": (x.get("error") or "")[:300]} for v in (r.get("variants") or [])[:1]
                               for x in v.get("steps") or [] if not x.get("ok")]
                        summary["targets"].append({k: r[k] for k in ("target", "method", "state", "reason", "detail", "counts", "problems_by_check", "page_errors")}
                                                  | ({"unmatched_requests": unm} if unm else {})
                                                  | ({"steps_failed": bad} if bad else {})
                                                  | {"seconds": secs, "timings": res.get("timings") or {}})
                    log = tmp / "log.txt"
                    if log.is_file():
                        (out_dir / FRONTEND_DIR / "render").mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(log, out_dir / FRONTEND_DIR / "render" / f"log-{method}.txt")
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
    summary["seconds"] = round(time.monotonic() - t0, 1)
    p = out_dir / FRONTEND_DIR / "render.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(summary, indent=1))
    return summary
