"""CodeCop's regex harness for CPython `re` (and the `regex` module when the interpreter has it). Reads one JSON request on
stdin, writes JSON lines on stdout, one per measured input, flushed at once: when the parent kills a run that does not
finish, the lines already written are kept. Runs only the pattern it is given on the strings it is given; it imports
nothing from the repository. Ops: version, time, results, compile (see harness.py)."""

import json
import sys
import time


def flags_of(mod, text):
    f = 0
    for ch in text or "":
        f |= {"i": mod.IGNORECASE, "m": mod.MULTILINE, "s": mod.DOTALL, "x": mod.VERBOSE, "a": mod.ASCII}.get(ch, 0)
    return f


def span_list(m, limit):
    if m is None:
        return None
    out = [m.start(), m.end()]
    for g in range(1, min(len(m.groups()), limit) + 1):
        out.append([m.start(g), m.end(g)] if m.start(g) >= 0 else None)
    return out


def run(rx, mode, s, take=None, limit=50):
    """The call the site makes, by mode, and a result to compare."""
    if mode == "match":
        return span_list(rx.match(s), 20)
    if mode == "full":
        return span_list(rx.fullmatch(s), 20)
    if mode == "search":
        return span_list(rx.search(s), 20)
    if mode == "bool":
        return rx.search(s) is not None
    if mode == "count":
        n = 0
        for _ in rx.finditer(s):
            n += 1
            if take and n >= take:
                break
        return n
    out = []
    for m in rx.finditer(s):
        if len(out) < limit:
            out.append(span_list(m, 20))
        else:
            break
    return out


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


SAFE_BUILTINS = ("abs", "all", "any", "bool", "callable", "dict", "enumerate", "filter", "frozenset", "int", "isinstance", "iter",
                 "len", "list", "map", "max", "min", "next", "range", "reversed", "set", "sorted", "str", "sum", "tuple", "zip",
                 "StopIteration", "ValueError", "IndexError", "KeyError", "Exception", "True", "False", "None", "callable")


class Fixed:
    """A fix written as a small function (a CodeCop helper or the agent's code): run from its source text with nothing but
    the regex module and plain builtins, never anything from the repository. `PAT` is the original compiled pattern."""

    def __init__(self, mod, code, entry, rx):
        import builtins
        allowed = {mod.__name__, "re"}

        def imp(name, *a, **k):
            if name not in allowed:
                raise ImportError(f"only {sorted(allowed)} may be imported")
            return __import__(name, *a, **k)
        b = {k: getattr(builtins, k) for k in SAFE_BUILTINS if hasattr(builtins, k)}
        b["__import__"] = imp
        ns = {"__builtins__": b, "PAT": rx, mod.__name__: mod, "__name__": "codecop_fix"}
        exec(compile(code, "<fix>", "exec"), ns)      # noqa: S102 -- CodeCop's helper or the agent's answer, sandboxed child
        self.fn = ns[entry]
        self.groups = rx.groups

    def norm(self, m, limit):
        if m is None:
            return None
        out = [m.start(), m.end()]
        for g in range(1, min(self.groups, limit) + 1):
            out.append([m.start(g), m.end(g)] if m.start(g) >= 0 else None)
        return out

    def run(self, mode, s, take=None, limit=50):
        r = self.fn(s)
        if mode in ("search", "match", "full", "bool"):
            if r is not None and not hasattr(r, "span"):
                r = next(iter(r), None)
            return (r is not None) if mode == "bool" else self.norm(r, 20)
        out, n = [], 0
        for m in r:
            n += 1
            if mode == "count":
                if take and n >= take:
                    break
                continue
            if len(out) < limit:
                out.append(self.norm(m, 20))
            else:
                break
        return n if mode == "count" else out


def fold(text):
    """Per-character fold that keeps every span: the four characters lower() does not bring to an ASCII letter first."""
    for a, b in (("İ", "i"), ("ı", "i"), ("ſ", "s"), ("K", "k")):
        if a in text:
            text = text.replace(a, b)
    return text.lower()


def table_runner(mod, req):
    """A table of patterns over one text, as the code runs it (`variant` plain), with each pattern run only when one of
    its required literals is in the text (prefilter), or on the text folded once without the case flag (fold)."""
    variant, mode = req.get("variant") or "plain", req.get("mode") or "search"
    pats = []
    for p in req["patterns"]:
        fl = p.get("flags") or ""
        if variant == "fold" and p.get("fold"):
            fl = fl.replace("i", "")
        pats.append((mod.compile(p["pattern"], flags_of(mod, fl)), p.get("literals"), bool(p.get("ci")), bool(p.get("fold"))))
    empty = {"search": None, "match": None, "full": None, "bool": False, "count": 0, "all": []}[mode]

    def go(s):
        out = []
        if variant == "prefilter":
            low = None
            for rx, lits, ci, _ in pats:
                if lits:
                    if ci:
                        if low is None:
                            low = fold(s)
                        hay = low
                    else:
                        hay = s
                    if not any(x in hay for x in lits):
                        out.append(empty)
                        continue
                out.append(run(rx, mode, s))
        elif variant == "fold":
            low = fold(s)
            for rx, _, _, f in pats:
                out.append(run(rx, mode, low if f else s))
        else:
            for rx, _, _, _ in pats:
                out.append(run(rx, mode, s))
        return out
    return go


def words_runner(mod, req):
    """One pattern per word in a loop (`variant` plain: re.sub(pre + w + post, repl, s) word by word, or a yes/no search
    per word) against one alternation of all the words, longest first, with a lookup for the replacement."""
    pre, post, F = req.get("pre") or "", req.get("post") or "", flags_of(mod, req.get("flags"))
    words = req["words"]          # [[word, replacement or None]]
    kind = req.get("kind") or "sub"
    ci = "i" in (req.get("flags") or "")
    if req.get("variant") == "alternation":
        order = sorted(words, key=lambda w: -len(w[0]))
        rx = mod.compile(pre + "(?:" + "|".join(w[0] for w in order) + ")" + post, F)
        table = {}
        for w, r in words:
            table.setdefault(w.lower() if ci else w, r)
        if kind == "bool":
            return lambda s: rx.search(s) is not None
        return lambda s: rx.sub(lambda m: table[m.group().lower() if ci else m.group()], s)
    if kind == "bool":
        return lambda s: any(mod.search(pre + w + post, s, F) for w, _ in words)

    def seq(s):
        for w, r in words:
            s = mod.sub(pre + w + post, r, s, flags=F)
        return s
    return seq


def keywords_runner(mod, req):
    """A case-insensitive alternation of plain keywords asked yes/no, against `any(k in folded)` on the text folded once."""
    if req.get("variant") == "fold":
        kws = [k.lower() for k in req["keywords"]]

        def folded(s):
            low = fold(s)
            return any(k in low for k in kws)
        return folded
    rx = mod.compile(req["pattern"], flags_of(mod, req.get("flags")))
    return lambda s: rx.search(s) is not None


def time_fn(fn, inputs, runs, budget):
    for i, s in enumerate(inputs):
        ms, stop = [], False
        for _ in range(runs):
            t = time.perf_counter()
            fn(s)
            e = (time.perf_counter() - t) * 1e3
            ms.append(e)
            if e > budget:
                stop = True
                break
        emit({"i": i, "len": len(s), "ms": ms})
        if stop:
            emit({"stopped": i})
            return


def main():
    req = json.loads(sys.stdin.read())
    mod = __import__(req.get("module") or "re")
    op = req["op"]
    if op == "version":
        emit({"engine": "python-" + mod.__name__, "version": sys.version.split()[0]})
        return
    if op in ("table", "words", "keywords"):
        try:
            fn = {"table": table_runner, "words": words_runner, "keywords": keywords_runner}[op](mod, req)
        except Exception as e:      # noqa: BLE001
            emit({"error": "compile", "detail": str(e)[:200]})
            return
        if req.get("results"):
            try:
                emit({"results": [fn(s) for s in req["inputs"]]})
            except Exception as e:      # noqa: BLE001
                emit({"error": "run", "detail": f"{type(e).__name__}: {e}"[:200]})
            return
        time_fn(fn, req["inputs"], int(req.get("runs") or 3), float(req.get("budget_ms") or 1000))
        return
    try:
        t0 = time.perf_counter()
        rx = mod.compile(req["pattern"], flags_of(mod, req.get("flags")))
        compile_ms = (time.perf_counter() - t0) * 1e3
    except Exception as e:      # noqa: BLE001
        emit({"error": "compile", "detail": str(e)[:200]})
        return
    mode, take = req.get("mode") or "search", req.get("take")
    if req.get("code"):
        try:
            fixed = Fixed(mod, req["code"], req.get("entry") or "fixed", rx)
        except Exception as e:      # noqa: BLE001
            emit({"error": "code", "detail": f"{type(e).__name__}: {e}"[:200]})
            return

        def run_fixed(rx_, mode_, s, take_=None, limit=50):
            try:
                return fixed.run(mode_, s, take_, limit)
            except Exception as e:      # noqa: BLE001 -- a fix that raises is a different result, not a crash
                return {"raised": type(e).__name__}
        globals()["run"] = run_fixed     # the fix's function replaces the pattern in the ops below
    if op == "time":
        runs, budget = int(req.get("runs") or 3), float(req.get("budget_ms") or 1000)
        for i, s in enumerate(req["inputs"]):
            ms, stop = [], False
            for _ in range(runs):
                t = time.perf_counter()
                r = run(rx, mode, s, take)
                e = (time.perf_counter() - t) * 1e3
                ms.append(e)
                if e > budget:
                    stop = True
                    break
            emit({"i": i, "len": len(s), "ms": ms, "n": r if isinstance(r, (int, bool)) else (len(r) if isinstance(r, list) and mode == "all" else int(r is not None))})
            if stop:
                emit({"stopped": i})
                return
    elif op == "results":
        out = []
        for s in req["inputs"]:
            out.append(run(rx, mode, s, take))
        emit({"results": out})
    elif op == "compile":
        n, runs = int(req.get("n") or 200), int(req.get("runs") or 5)
        s = req["inputs"][0] if req.get("inputs") else ""
        both, only = [], []
        F = flags_of(mod, req.get("flags"))
        for _ in range(runs):
            t = time.perf_counter()
            for _ in range(n):
                mod.purge()
                run(mod.compile(req["pattern"], F), mode, s, take)
            both.append((time.perf_counter() - t) * 1e3 / n)
            t = time.perf_counter()
            for _ in range(n):
                run(rx, mode, s, take)
            only.append((time.perf_counter() - t) * 1e3 / n)
        emit({"compile_ms": compile_ms, "per_call_compiled_each_ms": both, "per_call_precompiled_ms": only})


if __name__ == "__main__":
    main()
