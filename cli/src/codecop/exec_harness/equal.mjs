// The same-output check of the exec harness for Node (CodeCop's code; the rules of equal.py).
//
// Each output is reduced to a record {h, s, v}: `h` the exact hash of the whole value, `s` the hash of its structure with
// every non-integer number replaced by a marker, `v` those numbers in order (capped). Two outputs are the same when `h` is
// equal (exact); else, unless the plan says exact only, when `s` is equal and every number is within rtol/atol (tolerance:
// always reported as tolerance, never as exact). Exceptions compare by name.
import crypto from 'node:crypto';

const MAX_FLOATS = 100000;
const sha = (s) => crypto.createHash('sha256').update(s).digest('hex');

function walk(v, floats, depth) {
  if (depth > 60) return '<deep>';
  if (v === null || typeof v === 'boolean' || typeof v === 'string') return v;
  if (v === undefined) return { '<u>': 1 };
  if (typeof v === 'number') {
    if (Number.isInteger(v)) return v;
    floats.push(v);
    return '<f>';
  }
  if (typeof v === 'bigint') return { '<i>': v.toString() };
  if (typeof v === 'function' || typeof v === 'symbol') return { '<r>': typeof v };
  if (v instanceof ArrayBuffer || v instanceof SharedArrayBuffer) return { '<b>': sha(Buffer.from(v)) };
  if (ArrayBuffer.isView(v)) return { '<b>': sha(Buffer.from(v.buffer, v.byteOffset, v.byteLength)) };
  if (Array.isArray(v)) return v.map((x) => walk(x, floats, depth + 1));
  if (v instanceof Date) return { '<t>': Number.isNaN(v.getTime()) ? 'invalid' : v.toISOString() };
  if (v instanceof RegExp) return { '<x>': String(v) };
  if (v instanceof Map) return { '<d>': [...v.entries()].map(([k, x]) => [walk(k, floats, depth + 1), walk(x, floats, depth + 1)]) };
  if (v instanceof Set) return { '<s>': [...v].map((x) => walk(x, floats, depth + 1)) };
  if (v instanceof Error) return { '<e>': v.name, m: String(v.message) };
  const name = v.constructor && v.constructor !== Object ? v.constructor.name : '';
  const body = { '<d>': Object.keys(v).sort().map((k) => [k, walk(v[k], floats, depth + 1)]) };
  return name ? { '<o>': name, v: body } : body;
}

export function record(v) {
  const floats = [];
  const skel = JSON.stringify(walk(v, floats, 0));
  return { h: sha(skel + '|' + floats.map(String).join(',')), s: sha(skel), v: floats.slice(0, MAX_FLOATS) };
}

export function exceptionRecord(name) {
  const h = sha('<exc>' + name);
  return { h, s: h, v: [] };
}

// {held, mode, compared, differed, max_diff}: a and b are lists of records, one per input, in order.
export function compare(a, b, { rtol, atol, exact_only: exactOnly }) {
  const out = { held: true, mode: 'exact', compared: Math.min(a.length, b.length), differed: 0, max_diff: 0.0 };
  if (a.length !== b.length) {
    out.held = false;
    out.differed = Math.abs(a.length - b.length);
    return out;
  }
  for (let i = 0; i < a.length; i++) {
    const x = a[i], y = b[i];
    if (x.h === y.h) continue;
    if (exactOnly || x.s !== y.s || x.v.length !== y.v.length) { out.differed += 1; continue; }
    let worst = 0.0, ok = true;
    for (let k = 0; k < x.v.length; k++) {
      const p = x.v[k], q = y.v[k];
      if (p === q || (Number.isNaN(p) && Number.isNaN(q))) continue;
      if (!Number.isFinite(p) || !Number.isFinite(q)) { ok = false; break; }
      const d = Math.abs(p - q);
      worst = Math.max(worst, d);
      if (d > atol + rtol * Math.abs(q)) { ok = false; break; }
    }
    if (ok) { out.mode = 'tolerance'; out.max_diff = Math.max(out.max_diff, worst); } else out.differed += 1;
  }
  out.held = out.differed === 0;
  return out;
}
