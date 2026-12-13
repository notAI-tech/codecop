"""Facts read from one file, kept between scans so that a repeat scan, or the scan of a change, reads again only the files
that changed.

A discovery pass that reads one file at a time asks here first. An entry is found by:

  the pass's name, the file's path and its content (a hash of its bytes, the way git names a blob), and any other input
  the pass names for that file (a digest of what it read from other files);
  the stamp of this CodeCop: a hash of every source file of the installed package, the Python version and the parsers'
  versions, so a change of any code that could produce an entry makes every entry of the earlier code unreachable;
  the settings of the run (the discover and kinds tables of codecop.toml, the file size limit): another setting, another key.

What is kept is the pass's own output for that file, as JSON text. A value that does not come back from JSON exactly as
it went in (a tuple, a set, a number as a key) is not kept, so a warm run returns exactly what a cold run returns.

One store a repository: `filecache.json.gz` in its folder of CodeCop's state dir (statedir.py), or the path in
CODECOP_FILE_CACHE. CODECOP_FILE_CACHE=off (or 0, no, false) turns it off, as does `--no-cache` on discover and scan.
At most MAX_BYTES of entries (CODECOP_FILE_CACHE_MB): past it, the entries used longest ago go first; an entry no run
used for MAX_AGE_DAYS goes too (the contents a file had before it changed). Written whole to a
temporary file and moved into place, so two processes writing at once leave one of their stores, never a mixed one. A
store that cannot be read (truncated, not JSON, another stamp or format) is ignored and written again; it never stops a
scan. Nothing of the repository runs; the store holds what the scan's own output holds.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ENV = "CODECOP_FILE_CACHE"
ENV_MB = "CODECOP_FILE_CACHE_MB"
FILE = "filecache.json.gz"
FORMAT = 1
MAX_BYTES = 256 * 1024 * 1024
MAX_AGE_DAYS = 30           # an entry no run used for this long is dropped (a file's earlier contents, a removed file)
OFF = ("off", "0", "no", "false", "none")
MISS = object()
_PARSERS = ("tree-sitter", "tree-sitter-python", "tree-sitter-typescript", "tree-sitter-go", "tree-sitter-java",
            "tree-sitter-rust", "tree-sitter-ruby", "tree-sitter-elixir", "tree-sitter-kotlin")

_STAMP: str | None = None
_ACTIVE: "Store | None" = None
_OUTER: list = []           # the stores of runs this one is inside (a discover() of another repository within a run)


def stamp() -> str:
    """A hash of every file of the installed codecop package (code, rules, prompts), the Python version and the parsers'
    versions. Any change to the code that extracts an entry changes it: nothing has to remember to bump a number."""
    global _STAMP
    if _STAMP is None:
        _STAMP = _stamp_of(Path(__file__).resolve().parent)
    return _STAMP


def _stamp_of(pkg: Path) -> str:
    h = hashlib.sha256(f"format {FORMAT}\n{sys.version}\n".encode())
    try:
        from importlib import metadata
        for name in _PARSERS:
            try:
                h.update(f"{name} {metadata.version(name)}\n".encode())
            except metadata.PackageNotFoundError:
                h.update(f"{name} -\n".encode())
    except ImportError:     # pragma: no cover
        pass
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")):
                continue
            p = Path(dirpath) / name
            try:
                data = p.read_bytes()
            except OSError:
                continue
            h.update(f"{p.relative_to(pkg).as_posix()} {len(data)}\n".encode())
            h.update(data)
    return h.hexdigest()[:32]


def blob(data: bytes | str) -> str:
    """The file's name by content, as git names a blob (sha1 of `blob <size>\\0` and the bytes)."""
    if isinstance(data, str):
        data = data.encode("utf-8", "surrogatepass")
    h = hashlib.sha1(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def digest(value) -> str:
    """A short hash of any JSON-able value (settings, what a file read from other files)."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=repr).encode()).hexdigest()[:24]


def disabled() -> bool:
    return os.environ.get(ENV, "").strip().lower() in OFF


def path_for(root: Path) -> Path:
    env = os.environ.get(ENV, "").strip()
    if env and env.lower() not in OFF:
        p = Path(env).expanduser()
        return p / FILE if p.is_dir() or env.endswith("/") else p
    from . import statedir
    return statedir.file(Path(root), FILE)


class Store:
    """The entries of one repository's store, in memory for one run. `get` and `put` by pass and key; `save` at the end."""

    def __init__(self, path: Path, settings_digest: str):
        self.path, self.settings = Path(path), settings_digest
        self.now = int(time.time())
        self.entries: dict[str, list] = {}       # key -> [last used (epoch s), json text]
        self.loaded_bytes = 0
        self.hits = self.misses = self.puts = self.skipped = 0
        self.problem = ""
        self.dirty = False
        self._load()

    def _read(self) -> dict | None:
        try:
            raw = gzip.decompress(self.path.read_bytes())
            doc = json.loads(raw)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, EOFError, gzip.BadGzipFile) as e:
            self.problem = f"store not readable ({type(e).__name__}): starting a new one"
            return None
        if not isinstance(doc, dict) or doc.get("format") != FORMAT or doc.get("stamp") != stamp() \
                or not isinstance(doc.get("entries"), dict):
            return None
        return doc

    def _load(self) -> None:
        doc = self._read()
        if doc is None:
            return
        for k, v in doc["entries"].items():
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], int) and isinstance(v[1], str):
                self.entries[k] = v
                self.loaded_bytes += len(v[1])

    def key(self, name: str, rel: str, content: str, extra=None) -> str:
        """The entry's key: the pass, the run's settings, the file's path and content, and what else it depends on."""
        return hashlib.sha256(f"{name}\0{self.settings}\0{rel}\0{content}\0{digest(extra) if extra is not None else ''}"
                              .encode("utf-8", "surrogatepass")).hexdigest()[:40]

    def get(self, key: str):
        got = self.entries.get(key)
        if got is None:
            self.misses += 1
            return MISS
        try:
            value = json.loads(got[1])
        except ValueError:
            self.entries.pop(key, None)
            self.misses += 1
            return MISS
        if got[0] != self.now:
            got[0] = self.now
            self.dirty = True
        self.hits += 1
        return value

    def put(self, key: str, value):
        """Keep `value` and return what a later run's `get` would return: the value read back from its JSON text. A value
        JSON would change (a tuple, a set, a non-text key) is not kept and is returned as it was."""
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=True)
            back = json.loads(text)
        except (TypeError, ValueError, RecursionError):
            self.skipped += 1
            return value
        if not _same(back, value):
            self.skipped += 1
            return value
        self.entries[key] = [self.now, text]
        self.puts += 1
        self.dirty = True
        return back

    def save(self, max_bytes: int | None = None) -> None:
        """Merge with what another process wrote meanwhile, drop the entries used longest ago past the size cap, and
        replace the file in one move. Errors are swallowed: a store not written is a slower next scan, nothing more."""
        if not self.dirty:
            return
        cap = max_bytes if max_bytes is not None else _cap()
        try:
            other = self._read() or {}
            merged = dict(other.get("entries") or {}) if isinstance(other.get("entries"), dict) else {}
            for k, v in self.entries.items():
                old = merged.get(k)
                merged[k] = v if not (isinstance(old, list) and len(old) == 2 and isinstance(old[0], int) and old[0] > v[0]) else old
            oldest = self.now - MAX_AGE_DAYS * 86400
            merged = {k: v for k, v in merged.items() if isinstance(v, list) and len(v) == 2 and isinstance(v[0], int) and v[0] >= oldest}
            size = sum(len(v[1]) + len(k) + 16 for k, v in merged.items())
            if size > cap:
                keep: dict[str, list] = {}
                total = 0
                for k, v in sorted(merged.items(), key=lambda kv: -kv[1][0]):
                    n = len(v[1]) + len(k) + 16
                    if total + n > cap:
                        continue
                    keep[k] = v
                    total += n
                merged = keep
            doc = {"format": FORMAT, "stamp": stamp(), "saved_at": self.now, "entries": merged}
            data = gzip.compress(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"), 6)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, self.path)
            self.dirty = False
        except (OSError, ValueError, TypeError) as e:
            self.problem = f"store not written ({type(e).__name__}: {e})"
            try:
                tmp.unlink()        # type: ignore[possibly-undefined]
            except (OSError, NameError, UnboundLocalError):
                pass

    def summary(self) -> dict:
        return {"path": str(self.path), "entries": len(self.entries), "hits": self.hits, "misses": self.misses,
                "kept": self.puts, "not_kept": self.skipped, **({"problem": self.problem} if self.problem else {})}


def _cap() -> int:
    try:
        mb = float(os.environ.get(ENV_MB, "") or 0)
    except ValueError:
        mb = 0
    return int(mb * 1024 * 1024) if mb > 0 else MAX_BYTES


def _same(a, b) -> bool:
    """Equal and of the same JSON types all the way down (1 == 1.0 == True in Python; not in JSON)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and list(a) == list(b) and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and a != a:
        return b != b
    return a == b


# --- the run's store -----------------------------------------------------------------------------------------------------

def begin(root: Path, settings=None) -> "Store | None":
    """Open the repository's store for this run (None when turned off). `settings`: everything of the run's configuration
    a pass could read; part of every key."""
    global _ACTIVE
    _OUTER.append(_ACTIVE)
    _ACTIVE = None
    if disabled():
        return None
    try:
        _ACTIVE = Store(path_for(root), digest(settings))
    except Exception:       # noqa: BLE001 -- a store that cannot be opened is a run without one
        _ACTIVE = None
    return _ACTIVE


def active() -> "Store | None":
    return _ACTIVE


def finish() -> dict | None:
    """Save the run's store and close it; its counts for the inventory's summary (None when off)."""
    global _ACTIVE
    st, _ACTIVE = _ACTIVE, (_OUTER.pop() if _OUTER else None)
    if st is None:
        return None
    st.save()
    return st.summary()


_RECORDING: list[list] = []     # the probes of the entries being computed (innermost last)


def probe(name: str, fn, *args):
    """`fn(*args)`: a lookup of the file's pass in other files (a helper it calls, a constant it imports). Inside
    `cached`, the lookup and its answer are kept with the entry; before the entry is used again the same lookup is made
    and must give the same answer (the `probes` given to `cached` make it), else the entry is computed again. The
    answer must be JSON (it is compared as JSON)."""
    value = fn(*args)
    if _RECORDING:
        _RECORDING[-1].append([name, list(args), value])
    return value


def cached(name: str, rel: str, content: str, compute, extra=None, probes: dict | None = None):
    """`compute()` for `rel` whose text is `content`, or what it returned in an earlier run for the same inputs.
    Without a store (off, or not begun), `compute()` itself. `extra`: any other input of the result known before it is
    computed (JSON-able). `probes`: name -> function, for the lookups `compute` makes through `probe` (inputs known only
    while it runs): each recorded lookup is made again and must answer the same for the entry to be used."""
    st = _ACTIVE
    if st is None:
        return compute()
    key = st.key(name, rel, blob(content), extra)
    got = st.get(key)
    if got is not MISS:
        if not isinstance(got, dict) or "v" not in got or not isinstance(got.get("p"), list):
            got = MISS
        elif got["p"] and not _probes_hold(got["p"], probes or {}):
            st.hits -= 1
            st.misses += 1
            got = MISS
        else:
            if _RECORDING:      # an entry inside another's computation: the outer one depends on the same lookups
                _RECORDING[-1].extend(got["p"])
            return got["v"]
    _RECORDING.append([])
    try:
        value = compute()
    finally:
        seen = _RECORDING.pop()
        if _RECORDING:
            _RECORDING[-1].extend(seen)
    return st.put(key, {"v": value, "p": seen})["v"]


def _probes_hold(seen: list, probes: dict) -> bool:
    for item in seen:
        if not (isinstance(item, list) and len(item) == 3 and item[0] in probes and isinstance(item[1], list)):
            return False
        try:
            now = probes[item[0]](*item[1])
        except Exception:       # noqa: BLE001 -- a lookup that fails now is an answer that changed
            return False
        if json.dumps(now, sort_keys=True, default=repr) != json.dumps(item[2], sort_keys=True, default=repr):
            return False
    return True
