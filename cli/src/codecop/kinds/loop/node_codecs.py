"""The callee table of the loop kind for Node: synchronous calls that stop the one event loop of a Node process.

name -> {family: fixed (slow by design: the cost factor, not the input) | body (grows with what a request carries) |
file (grows with a file), size_key (the expect key it is sized by), lib (an npm package the harness needs, '' for Node's
own modules), fix: async (the same API's asynchronous form, run on libuv's thread pool or in chunks) | worker (a
worker_threads pool made once: the call has no asynchronous form)}.
"""

from __future__ import annotations

BCRYPT_MODULES = ("bcrypt-ts", "bcryptjs", "bcrypt")


def _row(family, fix, lib=""):
    return {"family": family, "size_key": {"body": "body_bytes", "file": "file_bytes"}.get(family, ""), "lib": lib, "fix": fix}


NODE_CODECS: dict[str, dict] = {
    # always slow: key derivation and password hashing
    "crypto.pbkdf2Sync": _row("fixed", "async"), "crypto.scryptSync": _row("fixed", "async"),
    **{f"{m}.{f}": _row("fixed", "async", lib=m) for m in BCRYPT_MODULES for f in ("hashSync", "compareSync")},
    # compression of a body
    **{f"zlib.{f}": _row("body", "async") for f in ("gzipSync", "gunzipSync", "deflateSync", "inflateSync", "deflateRawSync",
                                                    "inflateRawSync", "unzipSync", "brotliCompressSync", "brotliDecompressSync")},
    # parse and serialise, decode
    "JSON.parse": _row("body", "worker"), "JSON.stringify": _row("body", "worker"), "Buffer.from": _row("body", "worker"),
    # a file read or written in a handler
    "fs.readFileSync": _row("file", "async"), "fs.writeFileSync": _row("file", "async"),
}
# the native `bcrypt` package needs its install script (a compiled addon): CodeCop installs with scripts off, so it is not replayed
NOT_REPLAYED = {"bcrypt.hashSync", "bcrypt.compareSync"}
DEFAULT_COST = {"bcrypt-ts": 10, "bcryptjs": 10, "crypto.pbkdf2Sync": 100_000, "crypto.scryptSync": 16384}
FIX_WORDS = {
    "async": "await the asynchronous form ({async_form}): the work runs off the event loop",
    "worker": "run it in a worker_threads pool made once at start-up (e.g. piscina): {call} has no asynchronous form",
    "worker_after_async": "run it in a worker_threads pool made once at start-up (e.g. piscina): its asynchronous form "
                          "({async_form}) was measured and still stalls the loop (it runs in chunks on the same thread)",
}
ASYNC_FORM = {"crypto.pbkdf2Sync": "crypto.pbkdf2 / util.promisify", "crypto.scryptSync": "crypto.scrypt / util.promisify",
              "fs.readFileSync": "fs.promises.readFile", "fs.writeFileSync": "fs.promises.writeFile"}


def async_form(call: str) -> str:
    if call in ASYNC_FORM:
        return ASYNC_FORM[call]
    if call.startswith("zlib."):
        return f"zlib.{call.split('.')[1][:-4]} / util.promisify"
    if call.endswith(("hashSync", "compareSync")):
        return f"{call.split('.')[0]}.{call.split('.')[1][:-4]}"
    return ""
