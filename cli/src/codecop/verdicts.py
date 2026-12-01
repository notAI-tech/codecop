"""What the agent said, stored per statement, so a judged statement is never paid for twice.

A verdict is keyed by what the answer depends on: the kind of question, the statement's normalized SQL (its sql_hash),
the fingerprint of the definitions of the tables it reads (the real catalog's when there is a pull, else the
repository's own), the engine and version, and the prompt version (the template and the output schema the agent was
given). So adding one query re-pays for that one query, a later scan pays only for what changed, and a changed table
definition invalidates only the statements that read that table. Rejections are stored too, with their reason.

`agent_verdicts.json` in the out dir. Old out dirs kept their answers per batch of about 40 queries
(rank_batches/batch-*.json, keyed by the sorted ids of the whole batch); those are read once and migrated into
per-statement verdicts (`migrated_from`), never deleted. `--fresh` (everything) or `--fresh Q-014,app/api` (a finding or a
path) asks again and replaces the stored verdict.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

FILE = "agent_verdicts.json"


def _h(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:n]


def _short(name: str) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def table_fingerprints(inventory: dict | None, facts=None, engine: str = "") -> dict[str, str]:
    """table (short, lower-case name) -> fingerprint of its definition: the real catalog's when the pull has it, else every
    definition the repository's code holds for that name."""
    by: dict[str, list[str]] = {}
    for t in (inventory or {}).get("tables") or []:
        name = _short(t.get("name"))
        if not name or name.startswith("?"):
            continue
        text = json.dumps({k: t.get(k) for k in ("columns", "engine", "engine_args", "order_by", "partition_by", "primary_key", "indexes")},
                          sort_keys=True, default=str)
        by.setdefault(name, []).append(text)
    out = {n: _h("\n".join(sorted(v))) for n, v in by.items()}
    if facts is not None and engine:
        try:
            real = facts.tables(engine) or {}
        except Exception:
            real = {}
        for name in real:
            try:
                d = facts.definition(engine, name)
            except Exception:
                d = None
            if d and d.get("create_sql"):
                out[_short(name)] = "real:" + _h(d["create_sql"])
    return out


def tables_fp(tables: list[str], fps: dict[str, str]) -> str:
    return _h("|".join(f"{_short(t)}={fps.get(_short(t), 'unknown')}" for t in sorted(set(tables or []), key=_short)))


def key(kind: str, sql_hash: str, tables: list[str], fps: dict[str, str], engine: str, version: str, prompt_version: str,
        extra: str = "") -> str:
    return _h("\n".join([kind, sql_hash or "", tables_fp(tables, fps), engine or "", str(version or ""), prompt_version or "", extra]), 24)


def prompt_version(*parts: str) -> str:
    return _h("\n".join(parts), 12)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_FILE_LOCK = threading.RLock()      # one writer of a verdicts file at a time in this process (stores of one scan's steps)


def _stamp(out_dir: Path | None) -> tuple | None:
    """When the verdicts file last changed (None: no file)."""
    try:
        st = (Path(out_dir) / FILE).stat() if out_dir else None
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size) if st else None


class Store:
    """The verdicts of one out dir. Thread-safe; written after every put."""

    def __init__(self, out_dir: Path | None):
        self.out_dir = out_dir
        self.lock = threading.Lock()
        self.seen = _stamp(out_dir)         # taken before the read: a write after it is merged in on save
        data = None
        if out_dir and (out_dir / FILE).exists():
            try:
                data = json.loads((out_dir / FILE).read_text())
            except (OSError, ValueError):
                data = None
        self.data = data if isinstance(data, dict) and isinstance(data.get("verdicts"), dict) else \
            {"schema_version": 1, "verdicts": {}, "migrated_batches": []}
        self.data.setdefault("migrated_batches", [])
        self.hits = 0
        self.puts = 0
        self.mine: set[str] = set()         # keys this store put: a save keeps what another store of the out dir wrote since

    def get(self, k: str) -> dict | None:
        v = self.data["verdicts"].get(k)
        return v if isinstance(v, dict) else None

    def put(self, k: str, record: dict, save: bool = True) -> None:
        with self.lock:
            self.data["verdicts"][k] = {**record, "at": record.get("at") or now()}
            self.mine.add(k)
            self.puts += 1
        if save:
            self.save()

    def save(self) -> None:
        """Write the file. Steps of one scan run side by side, each with a store of its own over the same file: what another
        store wrote since this one read it is merged in first (this store's own puts win), so no answer is lost."""
        if not self.out_dir:
            return
        with _FILE_LOCK, self.lock:
            try:
                if _stamp(self.out_dir) != self.seen:
                    try:
                        disk = json.loads((self.out_dir / FILE).read_text())
                    except (OSError, ValueError):
                        disk = None
                    if isinstance(disk, dict) and isinstance(disk.get("verdicts"), dict):
                        own = {k: self.data["verdicts"][k] for k in self.mine if k in self.data["verdicts"]}
                        self.data["verdicts"] = {**self.data["verdicts"], **disk["verdicts"], **own}
                        done = list(self.data.get("migrated_batches") or [])
                        self.data["migrated_batches"] = done + [b for b in disk.get("migrated_batches") or [] if b not in done]
                self.out_dir.mkdir(parents=True, exist_ok=True)
                tmp = self.out_dir / f"{FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
                tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False))
                tmp.replace(self.out_dir / FILE)
                self.seen = _stamp(self.out_dir)
            except OSError:
                pass

    def count(self, kind: str | None = None) -> int:
        return sum(1 for v in self.data["verdicts"].values() if kind is None or v.get("kind") == kind)


def text_hash(text: str) -> str:
    """A statement's text with its whitespace normalized: the same statement written over other lines keeps its answer."""
    return _h(" ".join(str(text or "").split()))


class Answers:
    """The per-site answers of the paid steps after rank (loop members, scan groups, observed and scenario variants), in
    the same store as rank's verdicts. A key holds what the answer depends on: the kind of question, the statement's text,
    the definitions of the tables it reads, the engine and version and the prompt version. So a changed statement or a
    changed table definition is asked again, and nothing else is."""

    def __init__(self, out_dir: Path | None, inventory: dict | None = None, facts=None, engine: str = "", version: str = "",
                 store: "Store | None" = None):
        self.store = store or Store(out_dir)
        self.fps = table_fingerprints(inventory, facts, engine)
        self.engine, self.version = engine or "", str(version or "")
        self.hits = 0

    def key(self, kind: str, text: str, tables: list[str], prompt: str, extra: str = "") -> str:
        return key(kind, text_hash(text), list(tables or []), self.fps, self.engine, self.version, prompt, extra)

    def get(self, k: str, fresh=False, *, ref: str = "", label: str = "", file: str = "") -> dict | None:
        if wants_fresh(fresh, ref=ref, label=label, file=file):
            return None
        v = self.store.get(k)
        if v is not None:
            self.hits += 1
        return v

    def put(self, k: str, record: dict, save: bool = True) -> None:
        self.store.put(k, record, save=save)

    def save(self) -> None:
        self.store.save()


def wants_fresh(fresh, *, ref: str = "", label: str = "", file: str = "") -> bool:
    """Whether `--fresh` asks again about this item: True (everything), or a set of findings, ids and path prefixes."""
    if fresh is True:
        return True
    if not fresh:
        return False
    for t in fresh:
        t = str(t).strip()
        if not t:
            continue
        if t in (ref, label) or (file and (file == t or file.startswith(t.rstrip("/") + "/"))):
            return True
    return False


def parse_fresh(value) -> bool | set[str]:
    """`--fresh` with no value or `all`: True. A comma list: those findings, ids or paths. Nothing: False."""
    if value is None or value is False:
        return False
    if value is True:
        return True
    text = str(value).strip()
    if not text or text.lower() in ("all", "true", "yes", "1"):
        return True
    return {t.strip() for t in text.split(",") if t.strip()}
