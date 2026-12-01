// CodeCop's regex harness for Node (V8 irregexp). One JSON request on stdin, JSON lines on stdout (see run_python.py).
// Runs only the pattern and strings it is given; it loads nothing from the repository.
"use strict";
const { performance } = require("perf_hooks");

function emit(o) { process.stdout.write(JSON.stringify(o) + "\n"); }

function spans(m, limit) {
  if (!m) return null;
  const out = [m.index, m.index + m[0].length];
  for (let g = 1; g < Math.min(m.length, limit + 1); g++) out.push(m[g] === undefined ? null : [-1, m[g].length]);
  return out;
}

function make(pattern, flags, mode) {
  let f = (flags || "").replace(/[gy]/g, "");
  if (mode === "all" || mode === "count") f += "g";
  if (mode === "full") return new RegExp("^(?:" + pattern + ")$", f);
  if (mode === "match") return new RegExp("^(?:" + pattern + ")", f);
  return new RegExp(pattern, f);
}

let run = function (rx, mode, s, take, limit) {
  if (mode === "bool") { rx.lastIndex = 0; return rx.test(s); }
  if (mode === "all" || mode === "count") {
    rx.lastIndex = 0;
    const out = []; let n = 0;
    for (const m of s.matchAll(rx)) {
      n++;
      if (mode === "count") { if (take && n >= take) break; continue; }
      if (out.length < limit) out.push(spans(m, 20)); else break;
    }
    return mode === "count" ? n : out;
  }
  rx.lastIndex = 0;
  return spans(rx.exec(s), 20);
};

let buf = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (d) => { buf += d; });
process.stdin.on("end", () => {
  const req = JSON.parse(buf);
  if (req.op === "version") { emit({ engine: "node-v8", version: process.versions.node + " (V8 " + process.versions.v8 + ")" }); return; }
  const mode = req.mode || "search", take = req.take || null;
  let rx, compileMs;
  try {
    const t0 = performance.now();
    rx = make(req.pattern, req.flags, mode);
    compileMs = performance.now() - t0;
  } catch (e) { emit({ error: "compile", detail: String(e.message).slice(0, 200) }); return; }
  if (req.code) {
    // CodeCop's own helper (the restart skip), from the exact text the hand-off shows: a generator of the same matches
    let gen;
    try { gen = new Function(req.code + "\nreturn " + (req.entry || "fixed") + ";")(); }
    catch (e) { emit({ error: "code", detail: String(e.message).slice(0, 200) }); return; }
    run = (rx_, mode_, s, take_, limit) => {
      if (mode_ === "bool" || mode_ === "search") {
        const first = gen(s).next();
        const m = first.done ? null : first.value;
        return mode_ === "bool" ? m !== null : spans(m, 20);
      }
      const out = []; let n = 0;
      for (const m of gen(s)) {
        n++;
        if (mode_ === "count") { if (take_ && n >= take_) break; continue; }
        if (out.length < limit) out.push(spans(m, 20)); else break;
      }
      return mode_ === "count" ? n : out;
    };
  }
  if (req.op === "time") {
    const runs = req.runs || 3, budget = req.budget_ms || 1000;
    for (let i = 0; i < req.inputs.length; i++) {
      const s = req.inputs[i]; const ms = []; let stop = false, r = null;
      for (let k = 0; k < runs; k++) {
        const t = performance.now(); r = run(rx, mode, s, take, 50); const e = performance.now() - t;
        ms.push(e);
        if (e > budget) { stop = true; break; }
      }
      emit({ i, len: s.length, ms, n: typeof r === "number" || typeof r === "boolean" ? r : (Array.isArray(r) && mode === "all" ? r.length : (r ? 1 : 0)) });
      if (stop) { emit({ stopped: i }); return; }
    }
  } else if (req.op === "results") {
    emit({ results: req.inputs.map((s) => run(rx, mode, s, take, 50)) });
  } else if (req.op === "compile") {
    const n = req.n || 200, runs = req.runs || 5, s = (req.inputs || [""])[0];
    const both = [], only = [];
    for (let k = 0; k < runs; k++) {
      let t = performance.now();
      for (let j = 0; j < n; j++) run(make(req.pattern, req.flags, mode), mode, s, take, 50);
      both.push((performance.now() - t) / n);
      t = performance.now();
      for (let j = 0; j < n; j++) run(rx, mode, s, take, 50);
      only.push((performance.now() - t) / n);
    }
    emit({ compile_ms: compileMs, per_call_compiled_each_ms: both, per_call_precompiled_ms: only });
  }
});
