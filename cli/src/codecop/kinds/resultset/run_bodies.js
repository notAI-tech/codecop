// CodeCop's Node child for bodies held in memory (bodies.py): one JSON request on stdin, one JSON line on stdout, one mode
// of one size per process. A generated stream of `bytes` bytes is handed to a sink the way the code does (`whole`: every
// chunk kept, joined into one Buffer, then sent: what an in-memory upload storage or Buffer.concat does) or piped
// (`stream`). The peak is live memory (array buffers plus used heap, above the start) sampled after a forced collection:
// without the collection freed chunks are still counted and the piped form seems to grow with the size. The time is not
// reported: the collections make it meaningless. Nothing of the repository is loaded or run.
'use strict';
const { Readable, Writable } = require('stream');
const { pipeline } = require('stream/promises');
const crypto = require('crypto');
const v8 = require('v8');
const vm = require('vm');

v8.setFlagsFromString('--expose-gc');
const gc = vm.runInNewContext('gc');
const CHUNK = 64 * 1024;

function source(total) {
  let sent = 0;
  const seed = crypto.createHash('sha256').update('codecop').digest();
  return new Readable({
    highWaterMark: CHUNK,
    read() {
      if (sent >= total) return this.push(null);
      const n = Math.min(CHUNK, total - sent);
      const b = Buffer.alloc(n);
      for (let i = 0; i < n; i += 32) seed.copy(b, i, 0, Math.min(32, n - i));
      if (n >= 4) b.writeUInt32LE(Math.floor(sent / CHUNK), 0);
      sent += n;
      this.push(b);
    },
  });
}

async function main(req) {
  const total = Number(req.bytes);
  let peak = 0, samples = 0;
  gc();
  const base = process.memoryUsage();
  const sample = () => {
    if (samples++ % 8 === 0) gc();
    const m = process.memoryUsage();
    const live = (m.arrayBuffers - base.arrayBuffers) + (m.heapUsed - base.heapUsed);
    if (live > peak) peak = live;
  };
  const hash = crypto.createHash('sha256');
  let got = 0;
  const sink = new Writable({
    highWaterMark: CHUNK,
    write(c, _enc, cb) { hash.update(c); got += c.length; sample(); setImmediate(cb); },
  });
  if (req.mode === 'whole') {
    const chunks = [];
    for await (const c of source(total)) { chunks.push(c); if (chunks.length % 16 === 0) sample(); }
    const buf = Buffer.concat(chunks);
    samples = 0;
    sample();
    await pipeline(Readable.from([buf]), sink);
  } else {
    await pipeline(source(total), sink);
  }
  samples = 0;
  sample();
  return { mode: req.mode, bytes: total, peak_bytes: Math.max(0, Math.round(peak)), ms: null, out_bytes: got, hash: hash.digest('hex') };
}

let input = '';
process.stdin.on('data', (d) => { input += d; });
process.stdin.on('end', () => {
  main(JSON.parse(input || '{}')).then((r) => console.log(JSON.stringify(r)),
    (e) => console.log(JSON.stringify({ error: String((e && e.name) || 'Error') })));
});
