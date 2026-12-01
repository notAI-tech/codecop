"""CodeCop's call harness for CPython (run in a child: `python -I run_python.py`, one JSON request on stdin, one JSON line
out). It replays a call shape with the library as the repository names it, against CodeCop's stand-in server; nothing of
the repository is imported or run.

ops:
  version                          the interpreter and the libraries this interpreter has
  client  {lib, kwargs, verb, base, calls, mode: per_call|shared, cafile}
                                   `calls` calls, the client built on every call (as written) or once (the fix)
  block   {call, call_ms, handlers, heartbeat_ms, mode: before|after, base, sleep_s}
                                   `handlers` concurrent asyncio handlers doing the blocking call on the event loop
                                   (before) or off it (after); a heartbeat task measures how late the loop runs
  hang    {call, url, timeout_s}   one call against a listener that never answers; returns when the call returns
"""

import asyncio
import hashlib
import importlib
import json
import platform
import subprocess
import sys
import time

LIBS = ("requests", "httpx", "aiohttp", "redis", "urllib3", "boto3")


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def version():
    libs = {}
    for name in LIBS:
        try:
            m = importlib.import_module(name)
            libs[name] = str(getattr(m, "__version__", "") or "?")
        except Exception:       # noqa: BLE001
            pass
    out({"python": platform.python_version(), "implementation": platform.python_implementation(), "libs": libs})


# --- client per call ---------------------------------------------------------------------------------------------------

def _ssl_ctx(cafile):
    import ssl
    return ssl.create_default_context(cafile=cafile) if cafile else None


def client(req):
    lib, kw, verb, base, n, mode = req["lib"], dict(req.get("kwargs") or {}), req.get("verb") or "get", req["base"], int(req["calls"]), req["mode"]
    cafile = req.get("cafile") or ""
    h = hashlib.sha256()
    payload = {"q": 1} if verb in ("post", "put", "patch") else None
    t0 = time.perf_counter()
    per = []
    if lib in ("httpx.Client", "httpx.AsyncClient"):
        import httpx
        if cafile:
            kw["verify"] = _ssl_ctx(cafile)
        if lib == "httpx.Client":
            def one(c, i):
                r = c.request(verb.upper(), f"{base}/k{i}", json=payload)
                h.update(r.content)
            if mode == "per_call":
                for i in range(n):
                    t = time.perf_counter()
                    with httpx.Client(**kw) as c:
                        one(c, i)
                    per.append(time.perf_counter() - t)
            else:
                with httpx.Client(**kw) as c:
                    for i in range(n):
                        t = time.perf_counter()
                        one(c, i)
                        per.append(time.perf_counter() - t)
        else:
            async def run():
                async def one(c, i):
                    r = await c.request(verb.upper(), f"{base}/k{i}", json=payload)
                    h.update(r.content)
                if mode == "per_call":
                    for i in range(n):
                        t = time.perf_counter()
                        async with httpx.AsyncClient(**kw) as c:
                            await one(c, i)
                        per.append(time.perf_counter() - t)
                else:
                    async with httpx.AsyncClient(**kw) as c:
                        for i in range(n):
                            t = time.perf_counter()
                            await one(c, i)
                            per.append(time.perf_counter() - t)
            asyncio.run(run())
    elif lib == "aiohttp.ClientSession":
        import aiohttp

        async def run():
            ctx = _ssl_ctx(cafile)

            async def one(s, i):
                async with s.request(verb.upper(), f"{base}/k{i}", json=payload, ssl=ctx if ctx else None) as r:
                    h.update(await r.read())
            if mode == "per_call":
                for i in range(n):
                    t = time.perf_counter()
                    async with aiohttp.ClientSession(**kw) as s:
                        await one(s, i)
                    per.append(time.perf_counter() - t)
            else:
                async with aiohttp.ClientSession(**kw) as s:
                    for i in range(n):
                        t = time.perf_counter()
                        await one(s, i)
                        per.append(time.perf_counter() - t)
        asyncio.run(run())
    elif lib in ("requests.Session", "requests.module"):
        import requests
        verify = cafile or True
        if lib == "requests.module" and mode == "per_call":
            for i in range(n):
                t = time.perf_counter()
                r = requests.request(verb.upper(), f"{base}/k{i}", json=payload, verify=verify, timeout=30)
                h.update(r.content)
                per.append(time.perf_counter() - t)
        elif mode == "per_call":
            for i in range(n):
                t = time.perf_counter()
                with requests.Session() as s:
                    r = s.request(verb.upper(), f"{base}/k{i}", json=payload, verify=verify, timeout=30)
                    h.update(r.content)
                per.append(time.perf_counter() - t)
        else:
            with requests.Session() as s:
                for i in range(n):
                    t = time.perf_counter()
                    r = s.request(verb.upper(), f"{base}/k{i}", json=payload, verify=verify, timeout=30)
                    h.update(r.content)
                    per.append(time.perf_counter() - t)
    elif lib == "boto3.client":
        # an S3 client against CodeCop's stand-in (path-style, made-up credentials): one get_object per call
        import boto3
        from botocore.config import Config
        endpoint = base.split("/d/")[0]
        kw2 = dict(endpoint_url=endpoint, region_name="us-east-1", aws_access_key_id="codecop", aws_secret_access_key="codecop",
                   verify=cafile or None, config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}))

        def one(c, i):
            r = c.get_object(Bucket="codecop", Key=f"k{i}")
            h.update(r["Body"].read())
        if mode == "per_call":
            for i in range(n):
                t = time.perf_counter()
                one(boto3.client("s3", **kw2), i)
                per.append(time.perf_counter() - t)
        else:
            c = boto3.client("s3", **kw2)
            for i in range(n):
                t = time.perf_counter()
                one(c, i)
                per.append(time.perf_counter() - t)
    elif lib in ("redis.Redis", "redis.from_url"):
        import redis
        host, port = req["redis"]
        kw.pop("host", None)
        kw.pop("port", None)
        kw.pop("url", None)
        if mode == "per_call":
            for i in range(n):
                t = time.perf_counter()
                c = redis.Redis(host=host, port=port, **kw)
                v = c.get(f"k{i}")
                h.update(v or b"")
                c.close()
                per.append(time.perf_counter() - t)
        else:
            c = redis.Redis(host=host, port=port, **kw)
            for i in range(n):
                t = time.perf_counter()
                v = c.get(f"k{i}")
                h.update(v or b"")
                per.append(time.perf_counter() - t)
            c.close()
    else:
        out({"error": f"no replay for {lib}"})
        return
    total = time.perf_counter() - t0
    out({"ms_per_call": total * 1000 / n, "per_call_ms": [round(x * 1000, 3) for x in per], "hash": h.hexdigest()})


# --- blocking call in an async handler -----------------------------------------------------------------------------------

def _blocking(req):
    """The blocking call as a plain function, and its async counterpart for the fix when the library has one."""
    call, ms = req["call"], float(req["call_ms"])
    base = req.get("base") or ""
    if call == "time.sleep":
        s = float(req.get("sleep_s") or ms / 1000)
        return (lambda i: (time.sleep(s), i)[1]), (lambda i: _asleep(s, i))
    if call.startswith("requests."):
        import requests
        verb = call.split(".", 1)[1]
        verb = "get" if verb in ("request",) else verb
        return (lambda i: hashlib.sha256(requests.request(verb.upper(), f"{base}/h{i}", timeout=60).content).hexdigest()), None
    if call.startswith("httpx."):
        import httpx
        verb = call.split(".", 1)[1]
        verb = "get" if verb in ("request", "stream") else verb
        return (lambda i: hashlib.sha256(httpx.request(verb.upper(), f"{base}/h{i}", timeout=60).content).hexdigest()), None
    if call == "urllib.request.urlopen":
        import urllib.request
        return (lambda i: hashlib.sha256(urllib.request.urlopen(f"{base}/h{i}", timeout=60).read()).hexdigest()), None
    if call.startswith("subprocess.") or call in ("os.system",):
        # a stand-in child that takes call_ms: the repository's own command is never run
        code = f"import time; time.sleep({ms / 1000!r}); print('done')"

        def run(i):
            r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120)
            return r.stdout.strip() + str(i)
        return run, None
    raise ValueError(f"no replay for {call}")


async def _asleep(s, i):
    await asyncio.sleep(s)
    return i


def block(req):
    fn, afn = _blocking(req)
    C, beat_ms, mode = int(req["handlers"]), float(req["heartbeat_ms"]), req["mode"]
    use_async = bool(req.get("use_async")) and afn is not None

    async def main():
        late, stop = [], False
        spans = []
        t0 = time.perf_counter()

        async def beat():
            while not stop:
                t = time.perf_counter()
                await asyncio.sleep(beat_ms / 1000)
                e = time.perf_counter()
                late.append(((t - t0) * 1000, (e - t - beat_ms / 1000) * 1000))

        async def handler(i):
            s = time.perf_counter()
            if mode == "before":
                v = fn(i)
            elif use_async:
                v = await afn(i)
            else:
                v = await asyncio.to_thread(fn, i)
            spans.append([i, round((s - t0) * 1000, 2), round((time.perf_counter() - t0) * 1000, 2)])
            return v
        b = asyncio.create_task(beat())
        await asyncio.sleep(max(0.02, 4 * beat_ms / 1000))
        ts = time.perf_counter()
        outs = await asyncio.gather(*[handler(i) for i in range(C)])
        wall = (time.perf_counter() - ts) * 1000
        await asyncio.sleep(max(0.02, 4 * beat_ms / 1000))
        stop = True
        await b
        stalls = [x for x in late if x[1] > 2 * beat_ms]
        return {"wall_ms": wall, "stall_ms": max((x[1] for x in late), default=0.0), "beats": len(late),
                "stalls": [[round(a, 1), round(b_, 1)] for a, b_ in stalls[:64]], "spans": sorted(spans)[:64],
                "start_ms": round((ts - t0) * 1000, 2), "hash": hashlib.sha256(repr(outs).encode()).hexdigest()}
    out(asyncio.run(main()))


# --- no timeout ----------------------------------------------------------------------------------------------------------

def hang(req):
    call, url, timeout = req["call"], req["url"], req.get("timeout_s")
    t = time.perf_counter()
    err = ""
    try:
        if call.startswith("requests."):
            import requests
            verb = call.split(".", 1)[1]
            verb = "get" if verb in ("request", "session") else verb
            kw = {"timeout": timeout} if timeout else {}
            requests.request(verb.upper(), url, **kw)
        elif call == "urllib.request.urlopen":
            import urllib.request
            if timeout:
                urllib.request.urlopen(url, timeout=timeout).read()
            else:
                urllib.request.urlopen(url).read()
        elif call.startswith("httpx."):
            import httpx
            kw = {"timeout": timeout} if timeout else {}
            httpx.get(url, **kw)
        else:
            out({"error": f"no replay for {call}"})
            return
        err = "returned"
    except Exception as e:      # noqa: BLE001
        err = type(e).__name__
    out({"returned": True, "seconds": time.perf_counter() - t, "error": err})


def main():
    req = json.loads(sys.stdin.read() or "{}")
    op = req.get("op")
    if op == "version":
        version()
    elif op == "client":
        client(req)
    elif op == "block":
        block(req)
    elif op == "hang":
        hang(req)
    else:
        out({"error": f"unknown op {op}"})


if __name__ == "__main__":
    main()
