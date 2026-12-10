"""What a ClickHouse sandbox server may hold, fixed before it starts, so the host does not kill it.

Without a cap the server sizes itself from the whole host: 0.9 of its memory as the server's limit (on some versions
the memory the host has free, which moves while other containers run) and caches of several GB each (marks, primary
index, uncompressed blocks). On a small shared host (a 4 GB VM running other sandboxes) the server then grows past what
the host has, and the kernel kills it in the middle of a load: the run sees a lost connection, not a refused query.

So the container gets a memory cap (`memory_share` of the host's memory, unless the run already gives one with
sandbox_memory or a per-engine share), the server's own limit is `server_memory_ratio` of that cap (it reads its
cgroup), and each cache is `cache_share` of it. The server then refuses a statement that needs too much (code 241,
which bench handles: smaller rows, a restart) well before the kernel steps in. Settings under the bench table:
clickhouse_memory_share (default 0.75; 0 or "none" for no cap), clickhouse_server_memory_ratio (default 0.8),
clickhouse_cache_share (default 0.05). Only the caches' sizes and the memory limit change: what a statement reads is the
same, so measured rows and bytes do not.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

SERVER: dict = {"memory_share": 0.75, "server_memory_ratio": 0.8, "cache_share": 0.05}
CONFIG_PATH = "/etc/clickhouse-server/config.d/codecop-memory.xml"
CACHES = ("mark_cache_size", "index_mark_cache_size", "primary_index_cache_size", "uncompressed_cache_size",
          "index_uncompressed_cache_size")
_HOST_MEMORY: dict = {}


def set_server(settings: dict | None) -> None:
    """The bench settings that size the next ClickHouse sandboxes (see the module docstring)."""
    s = settings or {}
    for key, name, lo, hi in (("clickhouse_memory_share", "memory_share", 0.0, 1.0),
                              ("clickhouse_server_memory_ratio", "server_memory_ratio", 0.1, 0.95),
                              ("clickhouse_cache_share", "cache_share", 0.0, 0.5)):
        got = s.get(key)
        if got is None:
            continue
        if str(got).strip().lower() in ("none", "off", ""):
            got = 0.0
        SERVER[name] = min(max(float(got), lo), hi)


def host_memory(runtime: str) -> int:
    """The memory of the host the containers run on (the VM on a laptop), in bytes; 0 when the runtime does not say."""
    if runtime in _HOST_MEMORY:
        return _HOST_MEMORY[runtime]
    got = 0
    for fmt in ("{{.Host.MemTotal}}", "{{.MemTotal}}"):      # podman, docker
        try:
            out = subprocess.run([runtime, "info", "--format", fmt], capture_output=True, text=True, timeout=60).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            break
        if out.isdigit() and int(out) > 0:
            got = int(out)
            break
    _HOST_MEMORY[runtime] = got
    return got


def _bytes(text: str) -> int:
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmgt]?)i?b?\s*", str(text or ""), re.I)
    if not m:
        return 0
    return int(float(m.group(1)) * {"": 1, "k": 2 ** 10, "m": 2 ** 20, "g": 2 ** 30, "t": 2 ** 40}[m.group(2).lower()])


def cap_args(cmd: list[str], runtime: str) -> tuple[list[str], int]:
    """(`--memory N` to add to the container's arguments, the cap in bytes). A cap the arguments already carry is kept
    and returned; no cap when the share is 0 or the host's memory is unknown."""
    if "--memory" in cmd:
        return [], _bytes(cmd[cmd.index("--memory") + 1])
    share = float(SERVER.get("memory_share") or 0)
    total = host_memory(runtime) if share > 0 else 0
    if not total:
        return [], 0
    cap = int(total * share)
    return ["--memory", str(cap)], cap


def config_xml(cap_bytes: int) -> str:
    """The server configuration for a sandbox capped at `cap_bytes` (0: the host's memory is unknown, only the ratio)."""
    lines = [f"  <max_server_memory_usage_to_ram_ratio>{float(SERVER['server_memory_ratio']):g}</max_server_memory_usage_to_ram_ratio>"]
    cache = int(cap_bytes * float(SERVER.get("cache_share") or 0))
    if cache > 0:
        lines += [f"  <{name}>{cache}</{name}>" for name in CACHES]
    return "<clickhouse>\n" + "\n".join(lines) + "\n</clickhouse>\n"


def install_config(runtime: str, container: str, cap_bytes: int) -> str:
    """Copy the configuration into a created (not yet started) container. Returns '' or why it could not."""
    fd, path = tempfile.mkstemp(suffix=".xml")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(config_xml(cap_bytes))
        os.chmod(path, 0o644)
        proc = subprocess.run([runtime, "cp", path, f"{container}:{CONFIG_PATH}"], capture_output=True, text=True, timeout=120)
        return "" if proc.returncode == 0 else (proc.stderr.strip()[:300] or f"exit {proc.returncode}")
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)[:300]
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
