// CodeCop's call harness for Node (run in a child, one JSON request on stdin, one JSON line out). Only Node's own modules
// are used: the call shape is replayed against CodeCop's stand-in server; nothing of the repository is loaded or run.
//
// ops:
//   version
//   client {base, calls, mode: per_call|shared, cafile, verb}   a new http(s).Agent per call (as written) or one agent
//   block  {call, call_ms, handlers, heartbeat_ms, mode, iterations, keylen, digest}
//          `handlers` concurrent async handlers doing the blocking call on the event loop (before) or its async form (after)
//   hang   {call: fetch|http.request, url, timeout_ms}            one call against a listener that never answers
'use strict';
const http = require('http');
const https = require('https');
const crypto = require('crypto');
const cp = require('child_process');
const fs = require('fs');
const { promisify } = require('util');

function out(o) { process.stdout.write(JSON.stringify(o) + '\n'); }
function now() { return Number(process.hrtime.bigint()) / 1e6; }

function request(url, agent, ca, verb) {
  return new Promise((resolve, reject) => {
    const mod = url.startsWith('https') ? https : http;
    const body = verb === 'post' ? JSON.stringify({ q: 1 }) : null;
    const req = mod.request(url, { method: (verb || 'get').toUpperCase(), agent, ca, headers: body ? { 'content-type': 'application/json', 'content-length': Buffer.byteLength(body) } : {} }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve(Buffer.concat(chunks)));
    });
    req.on('error', reject);
    if (body) req.write(body);
    req.end();
  });
}

// axios (installed into CodeCop's cache, on NODE_PATH): axios.create() per call as written, one instance as the fix; the
// instance gets the options the call site passed as literals, never an agent of CodeCop's own
async function axiosClient(r) {
  const axios = require('axios');
  const ca = r.cafile ? fs.readFileSync(r.cafile) : undefined;
  const opts = Object.assign({}, r.agent_options || {});
  if (ca) opts.httpsAgent = undefined;
  if (ca) https.globalAgent.options.ca = ca;
  const h = crypto.createHash('sha256');
  const per = [];
  const t0 = now();
  const shared = r.mode === 'shared' ? axios.create(opts) : null;
  for (let i = 0; i < r.calls; i++) {
    const t = now();
    const c = shared || axios.create(opts);
    const res = await c.get(`${r.base}/k${i}`, { responseType: 'arraybuffer' });
    h.update(Buffer.from(res.data));
    per.push(now() - t);
  }
  out({ ms_per_call: (now() - t0) / r.calls, per_call_ms: per, hash: h.digest('hex') });
}

// ioredis (installed into CodeCop's cache): a new connection object per call as written, one as the fix
async function ioredisClient(r) {
  const Redis = require('ioredis');
  const [host, port] = r.redis;
  const h = crypto.createHash('sha256');
  const per = [];
  const t0 = now();
  const shared = r.mode === 'shared' ? new Redis({ host, port, enableReadyCheck: false, maxRetriesPerRequest: 1 }) : null;
  for (let i = 0; i < r.calls; i++) {
    const t = now();
    const c = shared || new Redis({ host, port, enableReadyCheck: false, maxRetriesPerRequest: 1 });
    const v = await c.get(`k${i}`);
    h.update(String(v));
    if (!shared) c.disconnect();
    per.push(now() - t);
  }
  if (shared) shared.disconnect();
  out({ ms_per_call: (now() - t0) / r.calls, per_call_ms: per, hash: h.digest('hex') });
}

async function client(r) {
  if (r.lib === 'axios') return axiosClient(r);
  if (r.lib === 'ioredis') return ioredisClient(r);
  const ca = r.cafile ? fs.readFileSync(r.cafile) : undefined;
  const tls = r.base.startsWith('https');
  const Agent = tls ? https.Agent : http.Agent;
  const opts = Object.assign({ keepAlive: true }, r.agent_options || {}, ca ? { ca } : {});
  const h = crypto.createHash('sha256');
  const per = [];
  const t0 = now();
  let shared = r.mode === 'shared' ? new Agent(opts) : null;
  for (let i = 0; i < r.calls; i++) {
    const t = now();
    const agent = shared || new Agent(opts);
    h.update(await request(`${r.base}/k${i}`, agent, ca, r.verb));
    if (!shared) agent.destroy();
    per.push(now() - t);
  }
  if (shared) shared.destroy();
  out({ ms_per_call: (now() - t0) / r.calls, per_call_ms: per.map((x) => Math.round(x * 1000) / 1000), hash: h.digest('hex') });
}

function blockingFns(r) {
  const ms = Number(r.call_ms);
  const code = `setTimeout(()=>process.stdout.write('done'), ${ms})`;
  const execFile = promisify(cp.execFile);
  if (['execSync', 'spawnSync', 'execFileSync'].includes(r.call)) {
    // a stand-in child that takes call_ms: the repository's own command is never run
    return [
      (i) => cp.execFileSync(process.execPath, ['-e', code]).toString() + i,
      async (i) => (await execFile(process.execPath, ['-e', code])).stdout + i,
    ];
  }
  if (r.call === 'pbkdf2Sync') {
    const it = Number(r.iterations || 100000), kl = Number(r.keylen || 64), dg = r.digest || 'sha512';
    const p = promisify(crypto.pbkdf2);
    return [(i) => crypto.pbkdf2Sync('pw' + i, 'salt', it, kl, dg).toString('hex'), async (i) => (await p('pw' + i, 'salt', it, kl, dg)).toString('hex')];
  }
  if (r.call === 'scryptSync') {
    const kl = Number(r.keylen || 64);
    const p = promisify(crypto.scrypt);
    return [(i) => crypto.scryptSync('pw' + i, 'salt', kl).toString('hex'), async (i) => (await p('pw' + i, 'salt', kl)).toString('hex')];
  }
  throw new Error('no replay for ' + r.call);
}

async function block(r) {
  const [syncFn, asyncFn] = blockingFns(r);
  const beat = Number(r.heartbeat_ms);
  const late = [];
  const spans = [];
  const t0 = now();
  let last = now();
  const timer = setInterval(() => { const t = now(); late.push([t - t0, t - last - beat]); last = t; }, beat);
  await new Promise((res) => setTimeout(res, Math.max(20, 4 * beat)));
  const ts = now();
  const handler = async (i) => {
    await null;
    const s = now();
    const v = r.mode === 'before' ? syncFn(i) : await asyncFn(i);
    spans.push([i, Math.round((s - t0) * 100) / 100, Math.round((now() - t0) * 100) / 100]);
    return v;
  };
  const outs = await Promise.all(Array.from({ length: r.handlers }, (_, i) => handler(i)));
  const wall = now() - ts;
  await new Promise((res) => setTimeout(res, Math.max(20, 4 * beat)));
  clearInterval(timer);
  const stall = late.reduce((m, x) => Math.max(m, x[1]), 0);
  out({ wall_ms: wall, stall_ms: stall, beats: late.length, start_ms: Math.round((ts - t0) * 100) / 100,
        stalls: late.filter((x) => x[1] > 2 * beat).slice(0, 64).map((x) => [Math.round((x[0] - x[1]) * 10) / 10, Math.round(x[1] * 10) / 10]),
        spans: spans.sort((a, b) => a[0] - b[0]).slice(0, 64),
        hash: crypto.createHash('sha256').update(JSON.stringify(outs)).digest('hex') });
}

async function hang(r) {
  const t = now();
  let err = 'returned';
  try {
    if (r.call === 'axios') {
      const axios = require('axios');
      await axios.get(r.url, r.timeout_ms ? { timeout: r.timeout_ms } : {});
    } else if (r.call === 'fetch') {
      const opts = r.timeout_ms ? { signal: AbortSignal.timeout(r.timeout_ms) } : {};
      const res = await fetch(r.url, opts);
      await res.text();
    } else {
      await new Promise((resolve, reject) => {
        const req = http.request(r.url, r.timeout_ms ? { timeout: r.timeout_ms } : {}, (res) => { res.resume(); res.on('end', resolve); });
        req.on('timeout', () => req.destroy(Object.assign(new Error('timeout'), { name: 'TimeoutError' })));
        req.on('error', reject);
        req.end();
      });
    }
  } catch (e) { err = (e && (e.name || e.code)) || 'Error'; }
  out({ returned: true, seconds: (now() - t) / 1000, error: err });
}

// outbound calls in a loop: `items` fetches one after another (as written) or at most `bound` in flight (the fix), results kept
// in item order and hashed; Node's own fetch (undici) against the stand-in
async function inloop(r) {
  const verb = (r.verb || 'get').toUpperCase();
  const results = new Array(r.items).fill(null);
  if (r.cafile) process.env.NODE_EXTRA_CA_CERTS = r.cafile;
  let now_ = 0, peak = 0;
  const one = async (i) => {
    now_++; peak = Math.max(peak, now_);
    const res = await fetch(`${r.base}/k${i}`, { method: verb, ...(verb === 'POST' ? { body: JSON.stringify({ q: i }), headers: { 'content-type': 'application/json' } } : {}) });
    results[i] = await res.text();
    now_--;
  };
  const t = now();
  if (r.mode === 'as_written') { for (let i = 0; i < r.items; i++) await one(i); }
  else {
    let next = 0;
    const worker = async () => { while (next < r.items) { const i = next++; await one(i); } };
    await Promise.all(Array.from({ length: Math.min(r.bound, r.items) }, worker));
  }
  const wall = now() - t;
  out({ wall_ms: wall, hash: crypto.createHash('sha256').update(JSON.stringify(results)).digest('hex'), answered: results.filter((x) => x !== null).length, peak_in_flight: peak });
}

let input = '';
process.stdin.on('data', (d) => { input += d; });
process.stdin.on('end', async () => {
  const r = JSON.parse(input || '{}');
  try {
    if (r.op === 'version') out({ node: process.versions.node, v8: process.versions.v8, undici: process.versions.undici || '' });
    else if (r.op === 'client') await client(r);
    else if (r.op === 'block') await block(r);
    else if (r.op === 'hang') await hang(r);
    else if (r.op === 'inloop') await inloop(r);
    else out({ error: 'unknown op ' + r.op });
  } catch (e) { out({ error: String(e && e.message || e) }); }
});
