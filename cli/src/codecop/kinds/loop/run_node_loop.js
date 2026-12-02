// CodeCop's Node harness of the loop kind: one JSON request on stdin, one JSON line on stdout. It calls Node's own modules
// (or a provisioned bcrypt package) on generated, seeded inputs; nothing of the repository is loaded or run.
//
// Per size and mode, `handlers` concurrent handlers do the call: `before` on the event loop as written (the sync call),
// `async` with the same API's asynchronous form, `worker` in a worker_threads pool made once and warmed. A heartbeat task
// (a timer every heartbeat_ms: the trivial concurrent task) records its lateness; monitorEventLoopDelay records the loop's
// delay. Outputs are hashed outside the timing.
'use strict';
const crypto = require('crypto');
const zlib = require('zlib');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { Worker } = require('worker_threads');
const { monitorEventLoopDelay, performance } = require('perf_hooks');

const BCRYPT_ALPHABET = './ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';

function rng(seed) {
  let s = (seed >>> 0) || 1;
  return () => { s ^= s << 13; s >>>= 0; s ^= s >>> 17; s ^= s << 5; s >>>= 0; return s / 4294967296; };
}

function jsonText(size, r) {
  const words = 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu'.split(' ');
  const parts = [];
  let n = 2, i = 0;
  while (n < size) {
    const rec = { id: i, name: words[Math.floor(r() * words.length)] + '-' + i, value: Math.round(r() * 1e6) / 100,
      ok: r() > 0.5, tags: [words[i % words.length], words[(i * 7) % words.length]],
      text: Array.from({ length: 6 }, () => words[Math.floor(r() * words.length)]).join(' ') };
    const s = JSON.stringify(rec);
    parts.push(s);
    n += s.length + 1;
    i += 1;
  }
  return '[' + parts.join(',') + ']';
}

function randomBytes(size, r) {
  const b = Buffer.alloc(size);
  for (let i = 0; i < size; i++) b[i] = Math.floor(r() * 256);
  return b;
}

function bcryptSalt(rounds, r) {
  let s = '';
  for (let i = 0; i < 22; i++) s += BCRYPT_ALPHABET[Math.floor(r() * 64)];
  // the last character carries 2 bits only: keep it one that round-trips
  s = s.slice(0, 21) + '.';
  return `$2a$${String(rounds).padStart(2, '0')}$${s}`;
}

async function loadLib(name) {
  if (!name) return null;
  try { return require(name); } catch (e) {
    const m = await import(name);
    return m.default && Object.keys(m).length <= 2 ? { ...m.default, ...m } : m;
  }
}

// The call, its asynchronous form, and the worker's code for the same call. Inputs are made once per size.
function plan(req, lib, size) {
  const r = rng(req.seed || 1);
  const call = req.call;
  const tmp = req.tmp;
  const rounds = req.rounds;
  if (call === 'crypto.pbkdf2Sync') {
    const salt = randomBytes(16, r), it = rounds || 100000;
    return { input: 'correct horse battery staple', sync: (x) => crypto.pbkdf2Sync(x, salt, it, 64, 'sha512'),
      async: (x) => new Promise((res, rej) => crypto.pbkdf2(x, salt, it, 64, 'sha512', (e, k) => e ? rej(e) : res(k))),
      worker: `const crypto=require('crypto');const salt=Buffer.from('${salt.toString('hex')}','hex');f=(x)=>crypto.pbkdf2Sync(x,salt,${it},64,'sha512');`,
      size_label: `${it} iterations` };
  }
  if (call === 'crypto.scryptSync') {
    const salt = randomBytes(16, r), N = rounds || 16384;
    const opts = { N, maxmem: 256 * N * 8 * 2 };
    return { input: 'correct horse battery staple', sync: (x) => crypto.scryptSync(x, salt, 64, opts),
      async: (x) => new Promise((res, rej) => crypto.scrypt(x, salt, 64, opts, (e, k) => e ? rej(e) : res(k))),
      worker: `const crypto=require('crypto');const salt=Buffer.from('${salt.toString('hex')}','hex');f=(x)=>crypto.scryptSync(x,salt,64,${JSON.stringify(opts)});`,
      size_label: `N ${N}` };
  }
  if (call.endsWith('.hashSync') || call.endsWith('.compareSync')) {
    const salt = bcryptSalt(rounds || 10, r);
    const pw = 'correct horse battery staple';
    const mod = JSON.stringify(req.lib);
    const load = `let L;try{L=require(${mod})}catch(e){L=null};`;
    if (call.endsWith('.hashSync')) {
      return { input: pw, sync: (x) => lib.hashSync(x, salt), async: (x) => lib.hash(x, salt),
        worker: `${load}f=async(x)=>{if(!L){const m=await import(${mod});L=m.default&&!m.hashSync?m.default:m}return L.hashSync(x,${JSON.stringify(salt)})};`,
        size_label: `cost ${rounds || 10}` };
    }
    const stored = lib.hashSync(pw, salt);
    return { input: pw, sync: (x) => lib.compareSync(x, stored), async: (x) => lib.compare(x, stored),
      worker: `${load}f=async(x)=>{if(!L){const m=await import(${mod});L=m.default&&!m.compareSync?m.default:m}return L.compareSync(x,${JSON.stringify(stored)})};`,
      size_label: `cost ${rounds || 10}` };
  }
  if (call === 'JSON.parse') {
    return { input: jsonText(size, r), sync: (x) => JSON.parse(x), worker: `f=(x)=>JSON.parse(x);` };
  }
  if (call === 'JSON.stringify') {
    return { input: JSON.parse(jsonText(size, r)), sync: (x) => JSON.stringify(x), worker: `f=(x)=>JSON.stringify(x);` };
  }
  if (call === 'Buffer.from') {
    const b64 = randomBytes(Math.floor(size * 3 / 4), r).toString('base64');
    return { input: b64, sync: (x) => Buffer.from(x, 'base64'), worker: `f=(x)=>Buffer.from(x,'base64');` };
  }
  if (call.startsWith('zlib.')) {
    const fn = call.split('.')[1], base = fn.slice(0, -4);
    const inverse = { gunzipSync: 'gzipSync', inflateSync: 'deflateSync', inflateRawSync: 'deflateRawSync', unzipSync: 'gzipSync',
      brotliDecompressSync: 'brotliCompressSync' }[fn];
    let input = Buffer.from(jsonText(size, r));
    if (inverse) {
      // a compressed body of about `size` bytes: text grown until it compresses to that size
      let text = jsonText(size * 6, r);
      input = zlib[inverse](Buffer.from(text));
    }
    return { input, sync: (x) => zlib[fn](x),
      async: (x) => new Promise((res, rej) => zlib[base](x, (e, out) => e ? rej(e) : res(out))),
      worker: `const zlib=require('zlib');f=(x)=>zlib['${fn}'](Buffer.from(x));` };
  }
  if (call === 'fs.readFileSync') {
    const p = path.join(tmp, `read-${size}.bin`);
    fs.writeFileSync(p, randomBytes(size, r));
    fs.readFileSync(p);
    return { input: p, sync: (x) => fs.readFileSync(x), async: (x) => fs.promises.readFile(x),
      worker: `const fs=require('fs');f=(x)=>fs.readFileSync(x);` };
  }
  if (call === 'fs.writeFileSync') {
    const data = randomBytes(size, r);
    let k = 0;
    return { input: data, sync: (x) => { const p = path.join(tmp, `w-${k++ % 64}.bin`); fs.writeFileSync(p, x); return x; },
      async: async (x) => { const p = path.join(tmp, `w-${k++ % 64}.bin`); await fs.promises.writeFile(p, x); return x; },
      worker: `const fs=require('fs'),path=require('path');let k=0;f=(x)=>{const p=path.join(${JSON.stringify(tmp)},'wk-'+(k++%64)+'.bin');fs.writeFileSync(p,Buffer.from(x));return Buffer.from(x)};` };
  }
  throw new Error('unknown call ' + call);
}

function hashOf(v) {
  const h = crypto.createHash('sha256');
  if (Buffer.isBuffer(v) || v instanceof Uint8Array) h.update(Buffer.from(v));
  else if (typeof v === 'string') h.update(v);
  else h.update(JSON.stringify(v));
  return h.digest('hex').slice(0, 16);
}

class Pool {
  constructor(n, code) {
    this.ws = [];
    this.next = 0;
    this.id = 0;
    this.wait = new Map();
    const src = `const {parentPort}=require('worker_threads');let f;${code}
parentPort.on('message',async(m)=>{try{const v=await f(m.x);parentPort.postMessage({id:m.id,v})}catch(e){parentPort.postMessage({id:m.id,e:String(e)})}});`;
    for (let i = 0; i < n; i++) {
      const w = new Worker(src, { eval: true });
      w.on('message', (m) => { const p = this.wait.get(m.id); this.wait.delete(m.id); if (m.e) p.rej(new Error(m.e)); else p.res(m.v); });
      this.ws.push(w);
    }
  }
  run(x) {
    const id = ++this.id;
    const w = this.ws[this.next++ % this.ws.length];
    return new Promise((res, rej) => { this.wait.set(id, { res, rej }); w.postMessage({ id, x }); });
  }
  async warm(x) { await Promise.all(this.ws.map(() => this.run(x))); }
  close() { for (const w of this.ws) w.terminate(); }
}

function pct(xs, p) {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.floor(p / 100 * s.length))];
}

async function oneRun(mode, pl, pool, handlers, hb) {
  const late = [], stalls = [];
  let stop = false, expect = performance.now() + hb;
  const t0 = performance.now();
  const beat = () => {
    const now = performance.now();
    const l = Math.max(0, now - expect);
    late.push(l);
    if (l > hb) stalls.push([Math.round((expect - t0) * 10) / 10, Math.round(l * 10) / 10]);
    expect = now + hb;
    if (!stop) setTimeout(beat, hb);
  };
  setTimeout(beat, hb);
  const eld = monitorEventLoopDelay({ resolution: 1 });
  eld.enable();
  await new Promise((r) => setTimeout(r, hb * 2));
  const outs = new Array(handlers);
  const start = performance.now();
  const jobs = [];
  for (let i = 0; i < handlers; i++) {
    if (mode === 'before') jobs.push(new Promise((res, rej) => setImmediate(() => { try { outs[i] = pl.sync(pl.input); res(); } catch (e) { rej(e); } })));
    else if (mode === 'async') jobs.push(new Promise((res) => setImmediate(res)).then(() => pl.async(pl.input)).then((v) => { outs[i] = v; }));
    else jobs.push(new Promise((res) => setImmediate(res)).then(() => pool.run(pl.input)).then((v) => { outs[i] = v; }));
  }
  await Promise.all(jobs);
  const wall = performance.now() - start;
  await new Promise((r) => setTimeout(r, hb * 3));
  stop = true;
  eld.disable();
  const hs = [...new Set(outs.map(hashOf))].sort();
  stalls.sort((a, b) => b[1] - a[1]);
  return { stall_ms: Math.round(Math.max(0, ...late) * 100) / 100, p99_ms: Math.round(pct(late, 99) * 100) / 100,
    wall_ms: Math.round(wall * 100) / 100, hash: hs.join(','), stalls: stalls.slice(0, 32),
    eld_max_ms: Math.round(eld.max / 1e4) / 100, eld_p99_ms: Math.round(eld.percentile(99) / 1e4) / 100 };
}

async function codec(req) {
  const lib = await loadLib(req.lib);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'codecop-loop-'));
  req.tmp = tmp;
  const out = { cpus: os.cpus().length, sizes: [] };
  try {
    for (const size of req.sizes) {
      const pl = plan(req, lib, size);
      const handlers = (req.handlers_by_size || {})[String(size)] || req.handlers;
      let best = Infinity;
      for (let i = 0; i < 5; i++) {
        const t = performance.now();
        pl.sync(pl.input);
        best = Math.min(best, performance.now() - t);
      }
      const row = { size, call_ms: Math.round(best * 1000) / 1000, handlers, input_bytes: inputBytes(pl.input), label: pl.size_label || '', modes: {} };
      const modes = req.modes.filter((m) => m !== 'async' || pl.async);
      let pool = null;
      if (modes.includes('worker')) {
        pool = new Pool(req.workers || 4, pl.worker);
        await pool.warm(pl.input);
      }
      for (const m of modes) row.modes[m] = [];
      for (let k = 0; k < (req.runs || 3); k++) {
        for (const m of modes) row.modes[m].push(await oneRun(m, pl, pool, handlers, req.heartbeat_ms || 5));
      }
      if (pool) pool.close();
      out.sizes.push(row);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
  return out;
}

function inputBytes(x) {
  if (typeof x === 'string') return Buffer.byteLength(x);
  if (Buffer.isBuffer(x)) return x.length;
  try { return Buffer.byteLength(JSON.stringify(x)); } catch (e) { return 0; }
}

async function main() {
  let text = '';
  for await (const chunk of process.stdin) text += chunk;
  const req = JSON.parse(text);
  if (req.op === 'version') {
    const libs = {};
    if (req.lib) {
      for (const d of (process.env.NODE_PATH || '').split(path.delimiter).filter(Boolean)) {
        try { libs[req.lib] = JSON.parse(fs.readFileSync(path.join(d, req.lib, 'package.json'), 'utf8')).version; break; } catch (e) { libs[req.lib] = '?'; }
      }
    }
    return { node: process.versions.node, libs };
  }
  if (req.op === 'codec') return codec(req);
  throw new Error('unknown op');
}

main().then((r) => { process.stdout.write(JSON.stringify(r) + '\n'); process.exit(0); },
  (e) => { process.stdout.write(JSON.stringify({ error: String(e && e.message || e).slice(0, 300) }) + '\n'); process.exit(0); });
