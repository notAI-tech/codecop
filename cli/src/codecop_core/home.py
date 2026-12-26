"""One destination-bound runtime per checkout."""
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from .contracts import digest
from .scope import _git
from .store import Store


def state_dir() -> Path:
    if path := os.getenv("CODECOP_CORE_HOME"):
        return Path(path).expanduser()
    base = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    return Path(os.getenv("CODECOP_STATE_DIR") or base / "codecop").expanduser() / "core"


def repository(root: Path) -> str:
    try:
        remotes = _git(root, "remote").decode().splitlines()
        if not remotes:
            return str(root.resolve())
        remote = "origin" if "origin" in remotes else sorted(remotes)[0]
        address = _git(root, "remote", "get-url", remote).decode().strip()
    except subprocess.CalledProcessError:
        return str(root.resolve())
    if "://" not in address:
        address = re.sub(r"^([^/]+):", r"ssh://\1/", address)
    url = urlsplit(address)
    path = url.path.rstrip("/").removesuffix(".git")
    if not url.hostname:
        return str((root / url.path).resolve())
    host = url.hostname.lower()
    if host == "github.com":
        path = path.lower()
    if url.port and url.port != {"https": 443, "ssh": 22, "http": 80}.get(url.scheme):
        host += f":{url.port}"
    return host + "/" + path.lstrip("/")


def said_file(root) -> Path:
    """The developer's messages in this checkout as the plugin's prompt hook recorded them, one JSON line each. They
    stay on this machine: never synced, never proof, never in a pull request, never inside the checkout."""
    return state_dir() / "said" / (digest(str(Path(root).resolve())) + ".jsonl")


def _setting(project):
    return state_dir() / (digest(project) + ".destination")


def destination(project: str) -> str:
    try:
        return _setting(project).read_text().strip() or "local"
    except FileNotFoundError:
        return "local"


def save_destination(project: str, value: str):
    save_text(_setting(project), value)


def save_text(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(value)
    os.replace(f.name, path)


@dataclass(frozen=True)
class Runtime:
    root: Path
    store: Store
    blobs: Path
    by: str
    now: Callable[[], str]


def _now():
    return datetime.now(timezone.utc).isoformat()


def open(checkout, *, by="agent", now=None) -> Runtime:
    root = Path(checkout).resolve()
    project = repository(root)
    dest = destination(project)
    store = Store(state_dir(), project, dest)
    blobs = state_dir() / digest((project, dest)) / "blobs"
    blobs.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Runtime(root, store, blobs, by, now or _now)


def checkout(path="."):
    try:
        return Path(os.fsdecode(_git(path, "rev-parse", "--show-toplevel")).rstrip("\n"))
    except (OSError, subprocess.CalledProcessError):
        raise ValueError("Not a Git checkout. Run codecop inside a repository.") from None


def status(rt):
    from .scope import fingerprint

    store = rt.store
    branch = _git(rt.root, "branch", "--show-current").decode().strip()
    run = store.for_checkout(rt.root, branch)
    calls = store.monitoring(run.id) if run else []
    seconds = sum(c["seconds"] for c in calls)
    words = sum(c.get("words", 0) for c in calls)
    opened = next((c["open"] for c in reversed(calls) if "open" in c), "unknown")
    print(f"Calls {len(calls)} in {seconds:.2f} seconds · Words {words} · Open at preview {opened}")
    if not run or not store.handout(run.id):
        print("No review yet. Run codecop review after making a change.")
    elif not store.handout(run.id, fingerprint(rt.root)):
        print("Checkout changed. Run codecop review.")
    else:
        print("Follow the review hand-out.")
