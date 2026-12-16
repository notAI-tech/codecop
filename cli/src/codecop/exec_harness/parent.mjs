// The parent of the exec harness for Node: PID 1 of the exec container (CodeCop's code; nothing of the repository runs
// here). The same contract as parent.py.
//
// It is started from a copy of the node program the container's user can execute but not read, which makes the kernel
// mark the process non-dumpable (a child running as the same user cannot read its memory, environment or file
// descriptors). It reads and deletes the nonce file, starts child.mjs in its own process group with stdout and stderr on
// /dev/null, sends it the plan, reads its answer from a pipe (size-capped), kills the group, compares the outputs
// (equal.mjs) and prints the one result line: `@@CODECOP_RESULT@@ <nonce> <base64 of the result JSON>`. Only this line is
// read by CodeCop; the result is numbers, hashes and codes from fixed lists, checked again against a schema on the other side.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { compare } from './equal.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
// the exception names a result may carry; anything else is `other`
const EXC_ALLOW = new Set(['Error', 'TypeError', 'RangeError', 'SyntaxError', 'ReferenceError', 'EvalError', 'URIError',
  'AggregateError', 'AssertionError', 'ValidationError', 'ZodError', 'AbortError', 'TimeoutError']);
const CODES = new Set(['not_deterministic', 'inputs_not_generatable', 'target_not_reached', 'dependency_missing', 'import_failed', 'timeout',
  'out_of_memory', 'needs_network', 'other', 'no_answer']);

const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : null);
const hex = (x) => (typeof x === 'string' && /^[0-9a-f]{64}$/.test(x) ? x : null);

function runChild(plan, timeoutS, maxBytes) {
  return new Promise((resolve) => {
    const env = { PATH: '/usr/local/bin:/usr/bin:/bin', HOME: '/work/home', TMPDIR: '/work/tmp', LANG: 'C.UTF-8' };
    const node = process.argv[2] || process.execPath;
    const p = spawn(node, [path.join(HERE, 'child.mjs'), '3'], { stdio: ['pipe', 'ignore', 'ignore', 'pipe'], detached: true,
      env, cwd: '/work/run' });
    const chunks = [];
    let size = 0, timedOut = false, over = false, done = false;
    const kill = () => { try { process.kill(-p.pid, 'SIGKILL'); } catch (e) { /* gone */ } };
    const timer = setTimeout(() => { timedOut = true; kill(); }, timeoutS * 1000);
    p.stdio[3].on('data', (c) => {
      size += c.length;
      if (size > maxBytes) { over = true; kill(); } else chunks.push(c);
    });
    p.stdin.on('error', () => {});
    p.stdin.end(JSON.stringify(plan));
    const finish = (signal) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      kill();
      if (timedOut) return resolve({ error: 'timeout' });
      if (over) return resolve({ error: 'other', exc: 'too_large' });
      let ans = null;
      try { ans = JSON.parse(Buffer.concat(chunks).toString('utf8')); } catch (e) { ans = null; }
      if (!ans || typeof ans !== 'object' || Array.isArray(ans)) return resolve({ error: signal === 'SIGKILL' ? 'out_of_memory' : 'no_answer' });
      resolve(ans);
    };
    p.on('error', () => finish(''));
    p.on('close', (code, signal) => finish(signal));
  });
}

function auditOf(ans) {
  const a = ans && typeof ans.audit === 'object' && ans.audit ? ans.audit : {};
  const out = {};
  for (const k of ['network_calls', 'writes_outside', 'programs']) out[k] = Math.trunc(num(a[k]) || 0);
  return out;
}

// The loop answer as numbers only, and the same-output check across modes (every handler's output per size).
function summariseLoop(ans, eq) {
  const outs = ans.outs && typeof ans.outs === 'object' ? ans.outs : {};
  const sizes = [], checks = [];
  for (const row of ans.sizes || []) {
    const modes = {};
    for (const [m, runs] of Object.entries(row.modes || {})) {
      if (!['before', 'worker'].includes(m)) continue;
      modes[m] = runs.map((r) => ({ stall_ms: num(r.stall_ms), p99_ms: num(r.p99_ms), wall_ms: num(r.wall_ms), h: hex(r.h),
        stalls: (r.stalls || []).slice(0, 32).map(([a, b]) => [num(a), num(b)]) }));
      if (m !== 'before') checks.push(compare(outs[`${row.size}:before`] || [], outs[`${row.size}:${m}`] || [], eq));
    }
    sizes.push({ size: Math.trunc(num(row.size) || 0), call_ms: num(row.call_ms), handlers: Math.trunc(num(row.handlers) || 0), modes });
  }
  return [{ sizes, cpus: Math.trunc(num(ans.cpus) || 1) }, checks];
}

// The inputs on which the two versions differ (parent.py summarise_diff): counts, and the shortest few with a short text.
function summariseDiff(ans, eq, plan) {
  const inputs = plan.inputs || [];
  const keep = Math.max(1, Math.trunc(num(plan.examples) || 3));
  const cap = Math.trunc(num(plan.text_chars) || 160) + 2;
  let differed = 0, dropped = 0;
  const found = [];
  for (const row of ans.rows || []) {
    const i = Math.trunc(num(row.i) || 0);
    if (compare([row.old], [row.new], eq).held) continue;
    const both = Boolean(row.old_ok) && Boolean(row.new_ok);
    const guess = i < inputs.length ? Boolean(inputs[i].g) : true;
    if (!both && guess) { dropped += 1; continue; }
    differed += 1;
    found.push([!both, guess, JSON.stringify(inputs[i] ? inputs[i].a : null).length, i, row]);
  }
  const key = (f) => [Number(f[0]), Number(f[1]), f[2], f[3]];
  found.sort((x, y) => { const a = key(x), b = key(y); for (let k = 0; k < 4; k++) if (a[k] !== b[k]) return a[k] - b[k]; return 0; });
  const seen = new Set(), first = [], rest = [];
  for (const f of found) {
    const pair = JSON.stringify([f[4].old_text, f[4].new_text]);
    (seen.has(pair) ? rest : first).push(f);
    seen.add(pair);
  }
  const text = (row, side) => {
    const t = String(row[side + '_text'] || '');
    if (row[side + '_ok']) return t.slice(0, cap);
    return EXC_ALLOW.has(t) ? t : 'Exception';
  };
  const examples = first.concat(rest).slice(0, keep).map(([, , , i, row]) => ({ i, old_raised: !row.old_ok, new_raised: !row.new_ok,
    old: { text: text(row, 'old') }, new: { text: text(row, 'new') }, old_chars: Math.trunc(num(row.old_chars) || 0),
    new_chars: Math.trunc(num(row.new_chars) || 0) }));
  return { compared: Math.trunc(num(ans.compared) || 0), differed, dropped, errors_only: differed > 0 && found.every((x) => x[0]), examples };
}

function merge(checks) {
  if (!checks.length) return { held: null, mode: 'exact', compared: 0, differed: 0, max_diff: 0.0 };
  return { held: checks.every((c) => c.held), mode: checks.some((c) => c.mode === 'tolerance') ? 'tolerance' : 'exact',
    compared: checks.reduce((n, c) => n + c.compared, 0), differed: checks.reduce((n, c) => n + c.differed, 0),
    max_diff: Math.max(...checks.map((c) => Number(c.max_diff) || 0)) };
}

async function main() {
  const nonce = fs.readFileSync(path.join(HERE, '.nonce'), 'utf8').trim();
  fs.unlinkSync(path.join(HERE, '.nonce'));
  const plan = JSON.parse(fs.readFileSync(path.join(HERE, 'plan.json'), 'utf8'));
  for (const d of ['/work/run', '/work/home', '/work/tmp']) fs.mkdirSync(d, { recursive: true });
  const began = performance.now();
  const eq = { rtol: Number(plan.rtol) || 0.0, atol: Number(plan.atol) || 0.0, exact_only: Boolean(plan.exact_only) };
  const ans = await runChild(plan, Number(plan.timeout_s) || 300, Math.trunc(Number(plan.max_answer_bytes) || (64 << 20)));
  const result = { v: 1, nonce, op: ['loop_helper', 'diff_pair', 'builder_sql', 'probe'].includes(plan.op) ? plan.op : 'other', ok: false, code: '', exc: '',
    audit: auditOf(ans), seconds: Math.round(performance.now() - began) / 1000 };
  if (ans.error) {
    let code = CODES.has(ans.error) ? ans.error : 'other';
    const exc = typeof ans.exc === 'string' ? ans.exc : '';
    if (result.audit.network_calls && code === 'other') code = 'needs_network';
    result.code = code;
    result.exc = EXC_ALLOW.has(exc) ? exc : (exc ? 'other' : '');
  } else if (plan.op === 'loop_helper') {
    try {
      const [data, checks] = summariseLoop(ans, eq);
      Object.assign(result, { ok: true, data, same: merge(checks) });
    } catch (e) {       // an answer of the wrong shape
      result.code = 'other';
    }
  } else if (plan.op === 'diff_pair') {
    try {
      Object.assign(result, { ok: true, data: summariseDiff(ans, eq, plan) });
    } catch (e) {
      result.code = 'other';
    }
  } else if (plan.op === 'builder_sql') {
    try {
      const calls = (ans.calls || []).slice(0, 64).map((c) => ({ i: Math.trunc(num(c.i) || 0), exc: EXC_ALLOW.has(c.exc) ? c.exc : (c.exc ? 'other' : ''),
        stmts: (c.stmts || []).slice(0, 40).map((s) => ({ sql: String(s).slice(0, 20000) })) }));
      Object.assign(result, { ok: true, data: { calls } });
    } catch (e) {
      result.code = 'other';
    }
  } else {
    Object.assign(result, { ok: true, data: {} });
  }
  process.stdout.write(`\n@@CODECOP_RESULT@@ ${nonce} ${Buffer.from(JSON.stringify(result)).toString('base64')}\n`);
}

main().then(() => process.exit(0), () => process.exit(1));
