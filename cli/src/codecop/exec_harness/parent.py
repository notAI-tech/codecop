"""The parent of the exec harness: PID 1 of the exec container (CodeCop's code; nothing of the repository runs here).

It makes itself non-dumpable (a child running as the same user cannot read its memory, environment or file descriptors),
reads and deletes the nonce file, starts child.py in its own process group with stdout and stderr on /dev/null, sends it
the plan, reads its answer from a pipe (size-capped), kills the group, compares the outputs (equal.py) and prints the one
result line: `@@CODECOP_RESULT@@ <nonce> <base64 of the result JSON>`. Only this line is read by CodeCop; the result is
numbers, hashes and codes from fixed lists (for `diff_pair` also a short text of each output that differs), and is checked
again against a schema on the other side.
"""

import base64
import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from equal import compare  # noqa: E402

# the exception names a result may carry; anything else is `other`
EXC_ALLOW = {"ValueError", "TypeError", "KeyError", "IndexError", "AttributeError", "NameError", "ZeroDivisionError",
             "RecursionError", "UnicodeDecodeError", "UnicodeEncodeError", "ValidationError", "OSError", "PermissionError",
             "FileNotFoundError", "ConnectionError", "TimeoutError", "RuntimeError", "AssertionError", "NotImplementedError",
             "ImportError", "ModuleNotFoundError", "MemoryError", "SystemExit", "KeyboardInterrupt", "OverflowError",
             "LookupError", "StopIteration", "UndefinedError", "TemplateSyntaxError", "SchemaError", "PicklingError"}
CODES = {"not_deterministic", "inputs_not_generatable", "target_not_reached", "dependency_missing", "import_failed", "timeout", "out_of_memory",
         "needs_network", "other", "no_answer"}


def nondumpable():
    try:
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)      # PR_SET_DUMPABLE = 4
    except Exception:       # noqa: BLE001
        pass


def emit(nonce, result):
    blob = base64.b64encode(json.dumps(result, separators=(",", ":")).encode()).decode()
    sys.stdout.write(f"\n@@CODECOP_RESULT@@ {nonce} {blob}\n")
    sys.stdout.flush()


def run_child(plan, timeout_s, max_bytes):
    r, w = os.pipe()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/work/home", "TMPDIR": "/work/tmp", "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0"}
    if plan.get("op") == "review_test" and os.path.isdir("/fixture"):
        import glob
        env["PATH"] += ":/fixture/usr/bin:/fixture/bin"
        libs = ["/fixture/lib", "/fixture/usr/lib"]
        env["LD_LIBRARY_PATH"] = ":".join(libs + [d for lib in libs for d in glob.glob(lib + "/*-linux-gnu")])
        if os.path.isfile("/fixture/usr/bin/git"):
            env.update(GIT_EXEC_PATH="/fixture/usr/lib/git-core", GIT_TEMPLATE_DIR="/fixture/usr/share/git-core/templates")
    p = subprocess.Popen([sys.executable, "-s", os.path.join(HERE, "child.py"), str(w)], stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=[w], start_new_session=True,
                         env=env, cwd="/work/run")
    os.close(w)
    try:
        p.stdin.write(json.dumps(plan).encode())
        p.stdin.close()
    except OSError:
        pass
    buf, killed_by_us, over = bytearray(), False, False
    deadline = time.monotonic() + timeout_s
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            killed_by_us = True
            break
        ready, _, _ = select.select([r], [], [], min(left, 1.0))
        if ready:
            chunk = os.read(r, 1 << 20)
            if not chunk:
                break
            buf += chunk
            if len(buf) > max_bytes:
                over = True
                killed_by_us = True
                break
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    os.close(r)
    try:
        rc = p.wait(timeout=30)
    except subprocess.TimeoutExpired:
        rc = None
    if killed_by_us and not over:
        return {"error": "timeout"}
    if over:
        return {"error": "other", "exc": "too_large"}
    try:
        ans = json.loads(bytes(buf).decode("utf-8")) if buf else None
    except ValueError:
        ans = None
    if not isinstance(ans, dict):
        return {"error": "out_of_memory" if rc == -signal.SIGKILL else "no_answer"}
    return ans


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _h(x):
    return x if isinstance(x, str) and len(x) == 64 and all(c in "0123456789abcdef" for c in x) else None


def audit_of(ans):
    a = ans.get("audit") if isinstance(ans.get("audit"), dict) else {}
    return {k: int(_num(a.get(k)) or 0) for k in ("network_calls", "writes_outside", "programs")}


def summarise_loop(ans, eq):
    """The loop answer as numbers only, and the same-output check across modes (every handler's output per size)."""
    sizes = []
    outs = ans.get("outs") if isinstance(ans.get("outs"), dict) else {}
    checks = []
    for row in ans.get("sizes") or []:
        modes = {}
        for m, runs in (row.get("modes") or {}).items():
            if m not in ("before", "thread", "process"):
                continue
            modes[m] = [{k: _num(r.get(k)) for k in ("stall_ms", "p99_ms", "wall_ms")} | {"h": _h(r.get("h")),
                         "stalls": [[_num(a), _num(b)] for a, b in (r.get("stalls") or [])[:32]]} for r in runs]
            if m != "before":
                checks.append(compare(outs.get(f"{row.get('size')}:before") or [], outs.get(f"{row.get('size')}:{m}") or [], **eq))
        sizes.append({"size": int(_num(row.get("size")) or 0), "call_ms": _num(row.get("call_ms")),
                      "handlers": int(_num(row.get("handlers")) or 0), "modes": modes})
    return {"sizes": sizes, "cpus": int(_num(ans.get("cpus")) or 1)}, checks


def summarise_setup(ans, eq):
    sides = {}
    for s in ("per_call", "once"):
        v = (ans.get("sides") or {}).get(s) or {}
        sides[s] = {"ms": [_num(x) for x in (v.get("ms") or [])][:50], "peak_bytes": _num(v.get("peak_bytes"))}
    outs = ans.get("outs") or {}
    check = compare(outs.get("per_call") or [], outs.get("once") or [], **eq)
    return {"sides": sides, "calls": int(_num(ans.get("calls")) or 0), "runs": int(_num(ans.get("runs")) or 0),
            "ok_share": _num(ans.get("ok_share"))}, [check]


def summarise_diff(ans, eq, plan):
    """The inputs on which the two versions differ (the same-output rule, one input at a time): counts, and the shortest
    few with a short text of each output. An input marked a guess (a value of a type nothing declares) counts only when
    both versions returned."""
    inputs = plan.get("inputs") or []
    keep = max(1, int(_num(plan.get("examples")) or 3))
    cap = int(_num(plan.get("text_chars")) or 160) + 2
    differed = dropped = 0
    found = []
    for row in (ans.get("rows") or []):
        i = int(_num(row.get("i")) or 0)
        if compare([row.get("old")], [row.get("new")], **eq)["held"]:
            continue
        both = bool(row.get("old_ok")) and bool(row.get("new_ok"))
        guess = bool(inputs[i].get("g")) if i < len(inputs) else True
        if not both and guess:
            dropped += 1
            continue
        differed += 1
        found.append((not both, guess, len(json.dumps(inputs[i].get("a"))), i, row))
    found.sort(key=lambda x: x[:4])
    # the shortest first, and not three times the same pair of outputs when the differences are of several kinds
    seen, first, rest = set(), [], []
    for f in found:
        pair = (f[4].get("old_text"), f[4].get("new_text"))
        (rest if pair in seen else first).append(f)
        seen.add(pair)
    shown = (first + rest)[:keep]

    def text(row, side):
        t = str(row.get(side + "_text") or "")
        if row.get(side + "_ok"):
            return t[:cap]
        return t if t in EXC_ALLOW else "Exception"
    examples = [{"i": i, "old_raised": not row.get("old_ok"), "new_raised": not row.get("new_ok"),
                 "old": {"text": text(row, "old")}, "new": {"text": text(row, "new")},
                 "old_chars": int(_num(row.get("old_chars")) or 0), "new_chars": int(_num(row.get("new_chars")) or 0)}
                for _, _, _, i, row in shown]
    return {"compared": int(_num(ans.get("compared")) or 0), "differed": differed, "dropped": dropped,
            "errors_only": differed > 0 and all(x[0] for x in found), "examples": examples}


def merge(checks):
    if not checks:
        return {"held": None, "mode": "exact", "compared": 0, "differed": 0, "max_diff": 0.0}
    out = {"held": all(c["held"] for c in checks), "mode": "tolerance" if any(c["mode"] == "tolerance" for c in checks) else "exact",
           "compared": sum(c["compared"] for c in checks), "differed": sum(c["differed"] for c in checks),
           "max_diff": max(float(c.get("max_diff") or 0) for c in checks)}
    return out


def main():
    nondumpable()
    with open(os.path.join(HERE, ".nonce")) as fh:
        nonce = fh.read().strip()
    os.unlink(os.path.join(HERE, ".nonce"))
    with open(os.path.join(HERE, "plan.json")) as fh:
        plan = json.load(fh)
    for d in ("/work/run", "/work/home", "/work/tmp"):
        os.makedirs(d, exist_ok=True)
    began = time.monotonic()
    eq = {"rtol": float(plan.get("rtol") or 0.0), "atol": float(plan.get("atol") or 0.0), "exact_only": bool(plan.get("exact_only"))}
    ans = run_child(plan, float(plan.get("timeout_s") or 300), int(plan.get("max_answer_bytes") or 64 << 20))
    result = {"v": 1, "nonce": nonce, "op": plan.get("op") if plan.get("op") in ("loop_helper", "setup_build", "diff_pair", "probe", "sqlite_test", "review_test") else "other",
              "ok": False, "code": "", "exc": "", "audit": audit_of(ans), "seconds": round(time.monotonic() - began, 3)}
    if ans.get("error"):
        code = ans["error"] if ans["error"] in CODES else "other"
        exc = ans.get("exc") if isinstance(ans.get("exc"), str) else ""
        if exc in ("ConnectionError", "TimeoutError", "gaierror", "ConnectionRefusedError") or result["audit"]["network_calls"]:
            code = "needs_network" if code == "other" else code
        result.update(code=code, exc=exc if exc in EXC_ALLOW else ("other" if exc else ""))
    elif plan.get("op") in ("loop_helper", "setup_build"):
        try:
            data, checks = (summarise_loop if plan["op"] == "loop_helper" else summarise_setup)(ans, eq)
            result.update(ok=True, data=data, same=merge(checks))
        except Exception:       # noqa: BLE001 -- an answer of the wrong shape
            result.update(code="other")
    elif plan.get("op") == "review_test":
        # Test output, assertions and exception messages never leave the container.
        keys = ("passed", "assertion_failed", "reached")
        if all(type(ans.get(k)) is bool for k in keys) and not (ans["passed"] and ans["assertion_failed"]):
            result.update(ok=True, data={k: ans[k] for k in keys})
            count = min(511, len(plan.get("site", {}).get("watch", [])))
            for key in ("hits", "direct"):
                indices = ans.get(key)
                if (count and isinstance(indices, list) and len(indices) <= count
                        and all(type(i) is int and 0 <= i < count for i in indices)):
                    result["data"][key] = sorted(set(indices))
            for key in ("missing_git", "missing_tool", "collection_failed", "setup_failed", "skipped"):
                if ans.get(key) is True:
                    result["data"][key] = True
        else:
            result.update(code="other")
    elif plan.get("op") == "sqlite_test":
        # Keep paths, test output and bound values off the wire. Only return positions
        # in the requested inventory and parameterized statement templates.
        try:
            sites = plan["sites"]
            def positions(frames):
                lines = {(f["file"], f["line"]) for f in frames}
                return [i for i, s in enumerate(sites) if (s["file"], s["line"]) in lines or
                        (s.get("formatted_at") and (s["file"], s["formatted_at"]) in lines)]

            if ans.get("ok") is True:
                rows = []
                for row in ans["statements"][:128]:
                    frames = row["frames"]
                    direct = positions(frames)
                    if direct:
                        kinds = ["null", "int", "float", "str", "bytes"]
                        rows.append({"sql": row["sql"], "direct": direct,
                                     "types": [kinds.index(k) for k in row["types"][:128]]})
                result.update(ok=True, data={"rows": rows, "reached": positions(ans["reached"]),
                                            "schema": [{"sql": s} for s in ans["schema"][:64]]})
            else:
                result.update(code="other")
        except (KeyError, TypeError, ValueError):
            result.update(code="other")
    elif plan.get("op") == "diff_pair":
        try:
            result.update(ok=True, data=summarise_diff(ans, eq, plan))
        except Exception:       # noqa: BLE001
            result.update(code="other")
    else:
        result.update(ok=True, data={})
    emit(nonce, result)


if __name__ == "__main__":
    main()
