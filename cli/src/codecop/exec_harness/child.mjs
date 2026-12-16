// The child of the exec harness for Node: the only process that runs repository code (a lifted snippet), inside the exec
// container. The same contract as child.py.
//
// Started by parent.mjs as `node child.mjs <fd>`, its stdout and stderr on /dev/null, the plan on stdin; it writes one JSON
// answer to the pipe <fd> and nothing else. The snippet arrives as source text (codecop_snippet.ts): TypeScript has its
// types removed by Node's own `module.stripTypeScriptTypes` (enums and namespaces are rewritten; decorators, JSX and
// anything else Node cannot strip end `import_failed`), then the result is imported as an ES module. Before that, counters
// are put on Node's network, program and file-write calls (counted, reported; the container's own limits enforce them) and
// the randomness a function can ask for (`crypto.randomBytes`, `randomFillSync`, `getRandomValues`, `randomUUID`,
// `randomInt`, `Math.random`) is seeded per call, so a function that salts or makes ids gives the same output for the same
// call in every mode.
//
// ops (CodeCop's templates):
//   loop_helper  the lifted sync helper called by `handlers` concurrent handlers on the event loop (before) and in a
//                worker_threads pool made once (worker: this same file is the worker), with a heartbeat timer measuring the
//                loop's lateness; one call alone timed apart
//   diff_pair    one function as it was (codecop_snippet_old) and as it is (codecop_snippet), each called twice on every
//                input of the plan, the clock frozen; the outputs that are not the same go back as records with a short
//                text of each (JSON)
import crypto from 'node:crypto';
import fs from 'node:fs';
import { createRequire, stripTypeScriptTypes, syncBuiltinESMExports } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { isMainThread, parentPort, Worker, workerData } from 'node:worker_threads';
import { exceptionRecord, record } from './equal.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);
const AUDIT = { network_calls: 0, writes_outside: 0, programs: 0 };
const WRITE_OK = ['/work/', '/dev/null', '/tmp/'];

class NotDeterministic extends Error {}
class InputsNotGeneratable extends Error {}

function rng(seed) {
  let s = (seed >>> 0) || 1;
  return () => { s ^= s << 13; s >>>= 0; s ^= s >>> 17; s ^= s << 5; s >>>= 0; return s / 4294967296; };
}

// --- randomness, seeded per call ---------------------------------------------------------------------------------------
let RNG = rng(20250101);
function seeded(i) { RNG = rng(1000003 * (Math.trunc(i) + 1) + 7); }
function fill(view) {
  const b = new Uint8Array(view.buffer || view, view.byteOffset || 0, view.byteLength);
  for (let i = 0; i < b.length; i++) b[i] = Math.floor(RNG() * 256);
  return view;
}

function seedRandomness() {
  const later = (cb, v) => { if (typeof cb === 'function') { setImmediate(() => cb(null, v)); return undefined; } return v; };
  crypto.randomBytes = (n, cb) => later(cb, fill(Buffer.alloc(Number(n))));
  crypto.pseudoRandomBytes = crypto.randomBytes;
  crypto.randomFillSync = (buf) => fill(buf);
  crypto.randomFill = (buf, ...rest) => later(rest[rest.length - 1], fill(buf));
  crypto.randomInt = (a, b, cb) => {
    const [lo, hi, done] = typeof b === 'number' ? [a, b, cb] : [0, a, b];
    return later(done, lo + Math.floor(RNG() * (hi - lo)));
  };
  const uuid = () => {
    const h = Buffer.from(fill(new Uint8Array(16)));
    h[6] = (h[6] & 0x0f) | 0x40;
    h[8] = (h[8] & 0x3f) | 0x80;
    const s = h.toString('hex');
    return `${s.slice(0, 8)}-${s.slice(8, 12)}-${s.slice(12, 16)}-${s.slice(16, 20)}-${s.slice(20)}`;
  };
  crypto.randomUUID = uuid;
  for (const [k, f] of [['getRandomValues', (a) => fill(a)], ['randomUUID', uuid]]) {
    for (const o of [globalThis.crypto, crypto.webcrypto]) {
      try { Object.defineProperty(o, k, { value: f, configurable: true, writable: true }); } catch (e) { /* kept */ }
    }
  }
  Math.random = () => RNG();
  syncBuiltinESMExports();
}

// --- counters: network calls, programs started, writes outside /work ----------------------------------------------------
function count(obj, names, key, when) {
  for (const n of names) {
    const orig = obj && obj[n];
    if (typeof orig !== 'function') continue;
    obj[n] = function (...a) {
      try { if (!when || when(a)) AUDIT[key] += 1; } catch (e) { /* counted or not, the call goes on */ }
      return orig.apply(this, a);
    };
  }
}

function installCounters() {
  const net = require('node:net'), dns = require('node:dns'), dgram = require('node:dgram'), cp = require('node:child_process');
  count(net.Socket.prototype, ['connect'], 'network_calls');
  count(dgram.Socket.prototype, ['send', 'connect', 'bind'], 'network_calls');
  count(dns, ['lookup', 'resolve', 'resolve4', 'resolve6'], 'network_calls');
  count(dns.promises, ['lookup', 'resolve', 'resolve4', 'resolve6'], 'network_calls');
  count(cp, ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork'], 'programs');
  const outside = (a) => {
    const p = a[0] instanceof URL ? fileURLToPath(a[0]) : Buffer.isBuffer(a[0]) ? a[0].toString() : a[0];
    return typeof p === 'string' && path.isAbsolute(p) && !WRITE_OK.some((w) => p.startsWith(w));
  };
  const writing = (a) => {
    const f = a[1] === undefined ? 'r' : a[1];
    const w = typeof f === 'number' ? (f & (fs.constants.O_WRONLY | fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_TRUNC | fs.constants.O_APPEND)) !== 0
      : /[wa+x]/.test(String(f));
    return w && outside(a);
  };
  const writes = ['writeFile', 'writeFileSync', 'appendFile', 'appendFileSync', 'createWriteStream', 'mkdir', 'mkdirSync', 'rm',
    'rmSync', 'unlink', 'unlinkSync', 'rename', 'renameSync', 'copyFile', 'copyFileSync', 'truncate', 'truncateSync'];
  count(fs, writes, 'writes_outside', outside);
  count(fs, ['open', 'openSync'], 'writes_outside', writing);
  count(fs.promises, writes.filter((n) => !n.endsWith('Sync')), 'writes_outside', outside);
  count(fs.promises, ['open'], 'writes_outside', writing);
  syncBuiltinESMExports();
}

// --- the snippet ---------------------------------------------------------------------------------------------------------
const SNIPPET = '/work/run/codecop_snippet.mjs';
const OLD = '/work/run/codecop_snippet_old.mjs';

function prepare(plan) {
  for (const [from, to] of [['codecop_snippet.ts', SNIPPET], ['codecop_snippet_old.ts', OLD]]) {
    if (!fs.existsSync(path.join(HERE, from))) continue;
    let code = fs.readFileSync(path.join(HERE, from), 'utf8');
    if (plan.typescript) code = stripTypeScriptTypes(code, { mode: 'transform' });
    fs.writeFileSync(to, code);
  }
}

// --- the clock, frozen (diff_pair): both versions read the same moment on every call -------------------------------------
const NOW = 1767225600000;      // 2026-01-01T00:00:00Z, as child.py
function freezeClock() {
  const Real = Date;
  class FrozenDate extends Real {
    constructor(...a) { if (a.length === 0) super(NOW); else super(...a); }
    static now() { return NOW; }
  }
  globalThis.Date = new Proxy(FrozenDate, { apply: () => new Real(NOW).toString() });
  try { Object.defineProperty(performance, 'now', { value: () => 1000, configurable: true, writable: true }); } catch (e) { /* kept */ }
}

async function load(file) {
  globalThis.require = globalThis.require || require;     // a lifted `require('node:...')` of a CommonJS file
  return import(pathToFileURL(file).href);
}

async function callSafe(fn, x, i) {
  seeded(i);
  try { return ['ok', await fn(x)]; } catch (e) { return ['exc', (e && e.name) || 'Error']; }
}
const rec = (r) => (r[0] === 'ok' ? record(r[1]) : exceptionRecord(r[1]));

// --- generated inputs (seeded) -------------------------------------------------------------------------------------------
function jsonText(size, r) {
  const words = 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu'.split(' ');
  const parts = [];
  let n = 2, i = 0;
  while (n < size) {
    const row = { id: i, name: words[Math.floor(r() * words.length)] + '-' + i, value: Math.round(r() * 1e6) / 100,
      ok: r() > 0.5, tags: [words[i % words.length], words[(i * 7) % words.length]],
      text: Array.from({ length: 6 }, () => words[Math.floor(r() * words.length)]).join(' ') };
    const s = JSON.stringify(row);
    parts.push(s);
    n += s.length + 1;
    i += 1;
  }
  return '[' + parts.join(',') + ']';
}

function makeInput(family, size, seed) {
  const r = rng(seed);
  if (family === 'password') return 'correct horse battery staple';
  if (family === 'json') return JSON.parse(jsonText(size, r));
  if (family === 'text') return jsonText(size, r);       // JSON text: text for a loop over characters and for a parser alike
  return fill(Buffer.alloc(size));
}

// --- loop_helper ---------------------------------------------------------------------------------------------------------
class Pool {
  constructor(n, data) {
    this.ws = [];
    this.next = 0;
    this.id = 0;
    this.wait = new Map();
    for (let i = 0; i < n; i++) {
      const w = new Worker(new URL(import.meta.url), { workerData: data, stdout: true, stderr: true });
      w.on('message', (m) => { const p = this.wait.get(m.id); this.wait.delete(m.id); p(m.rec); });
      w.on('error', () => { this.dead = true; for (const p of this.wait.values()) p(exceptionRecord('WorkerError')); this.wait.clear(); });
      this.ws.push(w);
    }
  }
  run(x, i) {
    if (this.dead) return Promise.resolve(exceptionRecord('WorkerError'));
    const id = ++this.id;
    const w = this.ws[this.next++ % this.ws.length];
    return new Promise((res) => { this.wait.set(id, res); w.postMessage({ id, x, i }); });
  }
  async warm(x) { await Promise.all(this.ws.map(() => this.run(x, 0))); }
  async close() { await Promise.all(this.ws.map((w) => w.terminate())); }
}

function pct(xs, p) {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.floor(p / 100 * s.length))];
}
const r2 = (x) => Math.round(x * 100) / 100;

async function scenario(fn, x, handlers, hb, mode, pool) {
  const late = [], stalls = [];
  let stop = false, expect = performance.now() + hb;
  const t0 = performance.now();
  const beat = () => {
    const now = performance.now();
    const l = Math.max(0, now - expect);
    late.push(l);
    if (l > 2 * hb) stalls.push([Math.round((expect - t0) * 10) / 10, Math.round(l * 10) / 10]);
    expect = now + hb;
    if (!stop) setTimeout(beat, hb);
  };
  setTimeout(beat, hb);
  await new Promise((r) => setTimeout(r, Math.max(20, hb * 4)));
  const outs = new Array(handlers);
  const start = performance.now();
  const jobs = [];
  for (let i = 0; i < handlers; i++) {
    const turn = new Promise((res) => setImmediate(res));
    jobs.push(mode === 'before' ? turn.then(() => callSafe(fn, x, i)).then((v) => { outs[i] = v; })
      : turn.then(() => pool.run(x, i)).then((v) => { outs[i] = v; }));
  }
  await Promise.all(jobs);
  const wall = performance.now() - start;
  await new Promise((r) => setTimeout(r, Math.max(20, hb * 4)));
  stop = true;
  const recs = mode === 'before' ? outs.map(rec) : outs;      // hashed outside the timing; a worker hashes its own
  return [{ stall_ms: r2(Math.max(0, ...late)), p99_ms: r2(pct(late, 99)), wall_ms: r2(wall), stalls: stalls.slice(0, 64) }, recs];
}

async function opLoopHelper(plan) {
  const mod = await load(SNIPPET);
  const fn = mod[plan.func];
  if (typeof fn !== 'function') throw new InputsNotGeneratable();
  let modes = (plan.modes || ['before', 'worker']).filter((m) => ['before', 'worker'].includes(m));
  const workers = Math.trunc(plan.workers || 4), runs = Math.trunc(plan.runs || 3), hb = Number(plan.heartbeat_ms) || 5;
  const res = { sizes: [], cpus: os.availableParallelism ? os.availableParallelism() : os.cpus().length, outs: {} };
  for (const size of plan.sizes) {
    seeded(0);
    const x = makeInput(plan.family, Math.trunc(size), Math.trunc(plan.seed || 1));
    const first = await callSafe(fn, x, 0), again = await callSafe(fn, x, 0);
    if (first[0] === 'exc') throw new InputsNotGeneratable();
    if (rec(first).h !== rec(again).h) throw new NotDeterministic();
    let pool = null;
    if (modes.includes('worker')) {
      pool = new Pool(workers, { file: SNIPPET, func: plan.func });
      await pool.warm(x);
    }
    let alone = Infinity;
    for (let k = 0; k < 5; k++) {
      seeded(0);
      const t = performance.now();
      await fn(x);
      alone = Math.min(alone, performance.now() - t);
    }
    const handlers = Math.trunc((plan.handlers_by_size || {})[String(size)] || plan.handlers);
    const row = { size: Math.trunc(size), call_ms: Math.round(alone * 10000) / 10000, handlers, modes: Object.fromEntries(modes.map((m) => [m, []])) };
    try {
      for (let k = 0; k < runs; k++) {
        for (const m of modes) {
          const [stats, recs] = await scenario(fn, x, handlers, hb, m, pool);
          const key = `${size}:${m}`;
          if (!res.outs[key]) res.outs[key] = recs;
          stats.h = crypto.createHash('sha256').update(recs.map((r) => r.h).join('')).digest('hex');
          row.modes[m].push(stats);
        }
      }
    } finally {
      if (pool) await pool.close();
    }
    res.sizes.push(row);
  }
  return res;
}

// --- diff_pair -------------------------------------------------------------------------------------------------------------
function outputText(v) {
  const seen = new WeakSet();
  const s = JSON.stringify(v, (k, x) => {
    if (typeof x === 'bigint') return x.toString();
    if (x instanceof Map) return Object.fromEntries(x);
    if (x instanceof Set) return [...x];
    if (x instanceof Error) return { error: x.name, message: String(x.message) };
    if (x && typeof x === 'object') { if (seen.has(x)) return '<cycle>'; seen.add(x); }
    return x;
  });
  return s === undefined ? 'null' : s;
}

function window(a, b, cap) {
  if (a.length <= cap && b.length <= cap) return [a, b];
  let i = 0;
  while (i < Math.min(a.length, b.length) && a[i] === b[i]) i++;
  const start = Math.max(0, Math.min(i - Math.floor(cap / 4), Math.max(a.length, b.length) - cap));
  return [a, b].map((t) => (start ? '…' : '') + t.slice(start, start + cap) + (t.length > start + cap ? '…' : ''));
}

// Take real V8 call counts after loading. Precise coverage resets on every
// read, so activity from one input cannot earn credit for the next.
async function targetProbe(plan) {
  const { Session } = await import('node:inspector/promises');
  const target = pathToFileURL(path.join(HERE, 'repo', plan.target)).href;
  const session = new Session();
  session.connect();
  await session.post('Profiler.enable');
  await session.post('Profiler.startPreciseCoverage', {callCount: true, detailed: false});
  return async () => {
    const { result } = await session.post('Profiler.takePreciseCoverage');
    return result.some(script => script.url === target && script.functions.some(fn => {
      const range = fn.ranges[0];
      return range.count > 0 && (plan.target_marker ? range.endOffset === plan.target_marker
        : (range.startOffset > 0 || fn.functionName));
    }));
  };
}

async function opDiffPair(plan) {
  const cap = Math.trunc(plan.text_chars || 160);
  const sides = [(await load(OLD))[plan.func], (await load(SNIPPET))[plan.func]];
  if (sides.some((f) => typeof f !== 'function')) throw new InputsNotGeneratable();
  const text = (r) => { if (r[0] !== 'ok') return r[1]; try { return outputText(r[1]); } catch (e) { return `<${typeof r[1]}>`; } };
  const probe = plan.package ? await targetProbe(plan) : null;
  const call = async (fn, args, i) => {
    seeded(i);
    try { return ['ok', await fn(...args)]; } catch (e) { return ['exc', (e && e.name) || 'Error']; }
  };
  const rows = [];
  let n = 0, returned = 0;
  for (let i = 0; i < plan.inputs.length; i++) {
    const outs = [];
    for (const fn of sides) for (let k = 0; k < 2; k++) {
      const check = probe && fn === sides[0];
      if (check) await probe();
      outs.push(await call(fn, structuredClone(plan.inputs[i].a), i));
      if (check && !await probe()) return { error: 'target_not_reached' };
    }
    const recs = outs.map(rec);
    if (recs[0].h !== recs[1].h || recs[2].h !== recs[3].h) throw new NotDeterministic();
    n += 1;
    returned += outs[0][0] === 'ok' || outs[2][0] === 'ok';
    if (recs[0].h !== recs[2].h) {
      const ta = text(outs[0]), tb = text(outs[2]);
      const [a, b] = window(ta, tb, cap);
      rows.push({ i, old: recs[0], new: recs[2], old_ok: outs[0][0] === 'ok', new_ok: outs[2][0] === 'ok', old_text: a, new_text: b,
        old_chars: ta.length, new_chars: tb.length });
    }
  }
  if (returned * 10 < n) throw new InputsNotGeneratable();
  return { compared: n, rows };
}

// builder_sql: the driver (codecop_build) called once per input (a mode for the stand-ins); the statements the stand-ins
// recorded during each call go back as text (evalbuild.py)
async function opBuilderSql(plan) {
  const fn = (await load(SNIPPET))[plan.func];
  if (typeof fn !== 'function') throw new InputsNotGeneratable();
  const calls = [];
  for (let i = 0; i < plan.inputs.length; i++) {
    globalThis.__codecop_sql = [];
    seeded(i);
    let exc = '';
    try {
      await Promise.race([fn(structuredClone(plan.inputs[i])), new Promise((_, no) => setTimeout(() => no(Object.assign(new Error('t'), { name: 'TimeoutError' })), 5000))]);
    } catch (e) { exc = (e && e.name) || 'Error'; }
    calls.push({ i, exc, stmts: globalThis.__codecop_sql.slice(0, Math.trunc(plan.max_statements || 40)).map(String) });
  }
  return { calls };
}

const OPS = { loop_helper: opLoopHelper, diff_pair: opDiffPair, builder_sql: opBuilderSql, probe: async () => { await load(SNIPPET); return { probe: 1 }; } };

async function main() {
  const fd = Number(process.argv[2]);
  let text = '';
  for await (const chunk of process.stdin) text += chunk;
  const plan = JSON.parse(text || '{}');
  let answer = {};
  let loaded = false;
  try {
    try {
      if (plan.package) {
        // A common ancestor of the driver and repository lets both ESM and CommonJS
        // use normal package resolution. Only the symlink lives on writable scratch.
        if (/^w-[a-f0-9]+$/.test(plan.node_deps)) {
          fs.symlinkSync('/deps/' + plan.node_deps + '/node_modules', '/work/node_modules', 'dir');
        }
        // The installer sees only manifests. Point local workspace imports to
        // source on scratch, and keep each member's private dependencies available.
        const repo = '/work/in/repo';
        if (fs.existsSync(repo + '/codecop-members.json')) {
          const members = JSON.parse(fs.readFileSync(repo + '/codecop-members.json', 'utf8'));
          const local = new Set();
          for (const member of members) {
            const { name } = JSON.parse(fs.readFileSync(repo + '/' + member + '/package.json', 'utf8'));
            if (!name || !/^(?:@[a-z0-9_-][a-z0-9_.-]*\/)?[a-z0-9_-][a-z0-9_.-]*$/i.test(name)) continue;
            const link = repo + '/node_modules/' + name;
            fs.mkdirSync(path.dirname(link), {recursive:true});
            fs.symlinkSync(repo + '/' + member, link, 'dir');
            local.add(name);
          }
          if (/^w-[a-f0-9]+$/.test(plan.node_deps)) {
            for (const member of members) {
              const deps = '/deps/' + plan.node_deps + '/' + member + '/node_modules';
              if (!fs.existsSync(deps)) continue;
              for (const entry of fs.readdirSync(deps)) {
                if (entry.startsWith('.')) continue;
                const names = entry.startsWith('@') ? fs.readdirSync(deps + '/' + entry).map(n => entry + '/' + n) : [entry];
                for (const name of names) {
                  if (local.has(name)) continue;
                  const link = repo + '/' + member + '/node_modules/' + name;
                  fs.mkdirSync(path.dirname(link), {recursive:true});
                  fs.symlinkSync(deps + '/' + name, link, 'dir');
                }
              }
            }
          }
        }
        const { registerHooks } = await import('node:module');
        const target = pathToFileURL(path.join(HERE, 'repo', plan.target)).href;
        const local = pathToFileURL(path.join(HERE, 'repo') + path.sep).href;
        registerHooks({
          resolve(specifier, context, nextResolve) {
            // NodeNext sources often spell imports with their emitted extension. Keep
            // real JS first. Only look for a sibling TS source in the staged package.
            try {
              return nextResolve(specifier, context);
            } catch (error) {
              const parent = context.parentURL || '';
              if (!['ERR_MODULE_NOT_FOUND', 'MODULE_NOT_FOUND'].includes(error.code)
                  || !parent.startsWith(local) || !/\.[cm]?ts$/.test(new URL(parent).pathname)
                  || !/^\.{1,2}\/.*\.[cm]?js$/.test(specifier)) throw error;
              const source = new URL(specifier.replace(/js$/, 'ts'), parent);
              if (!source.href.startsWith(local) || source.href.includes('/node_modules/')
                  || !fs.existsSync(source)) throw error;
              return nextResolve(specifier.replace(/js$/, 'ts'), context);
            }
          },
          load(url, context, nextLoad) {
            const result = nextLoad(url, context);
            if (url === target) loaded = true;
            return result;
          },
        });
      }
      prepare(plan);
      installCounters();
      seedRandomness();
      if (plan.op === 'diff_pair' || plan.op === 'builder_sql') freezeClock();
      await load(SNIPPET);        // the snippet's own module-level code runs here, after the counters
      if (fs.existsSync(OLD)) await load(OLD);
    } catch (e) {
      const missing = e && (e.code === 'ERR_MODULE_NOT_FOUND' || e.code === 'MODULE_NOT_FOUND');
      throw Object.assign(new Error('import'), { answer: { error: missing ? 'dependency_missing' : 'import_failed', exc: (e && e.name) || 'Error' } });
    }
    answer = await OPS[plan.op](plan);
    if (plan.package && !loaded) answer = { error: 'import_failed' };
  } catch (e) {
    if (e instanceof NotDeterministic) answer = { error: 'not_deterministic' };
    else if (e instanceof InputsNotGeneratable) answer = { error: 'inputs_not_generatable' };
    else if (e && e.answer) answer = e.answer;
    else if (e instanceof RangeError && /memory|allocation/i.test(String(e.message))) answer = { error: 'out_of_memory' };
    else answer = { error: 'other', exc: (e && e.name) || 'Error' };
  }
  answer.audit = { ...AUDIT };
  const out = Buffer.from(JSON.stringify(answer));
  for (let at = 0; at < out.length;) {
    try { at += fs.writeSync(fd, out, at); } catch (e) { if (e.code !== 'EAGAIN') break; }
  }
  process.exit(0);
}

async function worker() {
  seedRandomness();
  globalThis.require = require;
  const mod = await import(pathToFileURL(workerData.file).href);
  const fn = mod[workerData.func];
  parentPort.on('message', async (m) => {
    // a Buffer arrives as a plain Uint8Array: the helper gets a Buffer, as on the loop
    const x = m.x instanceof Uint8Array && !Buffer.isBuffer(m.x) ? Buffer.from(m.x.buffer, m.x.byteOffset, m.x.byteLength) : m.x;
    parentPort.postMessage({ id: m.id, rec: rec(await callSafe(fn, x, m.i)) });
  });
}

if (isMainThread) main(); else worker();
