"""Packages a public registry will not serve the render sandbox: a private registry's npm config (.npmrc), and what an
install that failed for want of one says.

The .npmrc is a secret. Locally it is read only from a path the person names outside the checkout (the environment
variable CODECOP_NPMRC_FILE, or `[kinds.ui.render] npmrc` in the file CODECOP_CONFIG names), at install time, never
~/.npmrc and never a path the repository's own codecop.toml names. Hosted, the CLI never holds it: the runner's Docker
filter adds it to the install container, and the CLI gets only what it covers (CODECOP_UI_NPMRC: hosts, scopes, the
default registry). Either way it reaches the install container only (exec.NODE_INSTALL_SCRIPT writes it to the
container's tmpfs home, removes it after the install and redacts its token values from the output): never the volume
the render containers read, a log, the out dir, the bundle or the verdict store.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.parse
from pathlib import Path

LINE = re.compile(r"^\s*([^#;\s=][^=]*?)\s*=\s*(.*?)\s*$")
SECRET_KEY = re.compile(r"(^|:)(_authToken|_auth|_password|password)$")
ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
PUBLIC = "registry.npmjs.org"


def _host(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url.strip()).netloc.rsplit("@", 1)[-1].lower()
    except ValueError:
        return ""


def parse(text: str) -> dict:
    """What a .npmrc covers, without any value of a credential: {registry (the default one, or ""), scopes {"@scope":
    registry}, hosts (every registry or credential host it names), auth_hosts (hosts it has a credential for),
    env (environment variables it reads, which the sandbox does not have)}."""
    registry, scopes, hosts, auth, env = "", {}, set(), set(), set()
    for line in str(text or "").splitlines():
        m = LINE.match(line)
        if not m:
            continue
        key, value = m.group(1).strip(), m.group(2).strip().strip('"').strip("'")
        env.update(ENV_REF.findall(value))
        if key == "registry":
            registry = value
            hosts.add(_host(value))
        elif key.startswith("@") and key.endswith(":registry"):
            scopes[key[: -len(":registry")]] = value
            hosts.add(_host(value))
        elif key.startswith("//") and SECRET_KEY.search(key):
            h = key[2:].split("/", 1)[0].lower()
            hosts.add(h)
            auth.add(h)
    hosts.discard("")
    return {"registry": registry, "scopes": dict(sorted(scopes.items())), "hosts": sorted(hosts), "auth_hosts": sorted(auth),
            "env": sorted(env)}


def secret_values(text: str) -> list[str]:
    """The credential values of a .npmrc (and the decoded user:password of `_auth` / `_password`), longest first: what
    is redacted from any text that leaves the install container."""
    out = set()
    for line in str(text or "").splitlines():
        m = LINE.match(line)
        if not m or not SECRET_KEY.search(m.group(1).strip()):
            continue
        v = m.group(2).strip().strip('"').strip("'")
        if len(v) > 3:
            out.add(v)
            try:
                d = base64.b64decode(v + "=" * (-len(v) % 4), validate=False).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                d = ""
            if re.fullmatch(r"[\x20-\x7e]{4,}", d or ""):
                out.add(d)
                out.update(p for p in d.split(":")[1:] if len(p) > 3)
    return sorted(out, key=len, reverse=True)


def redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        text = text.replace(s, "[redacted]")
    return text


def _from_config() -> str:
    extra = os.environ.get("CODECOP_CONFIG", "").strip()
    if not extra:
        return ""
    try:
        import tomllib
        doc = tomllib.loads(Path(extra).read_text())
    except (OSError, ValueError):
        return ""
    return str((((doc.get("kinds") or {}).get("ui") or {}).get("render") or {}).get("npmrc") or "")


def load(st: dict) -> dict:
    """The .npmrc for this install: {text (or ""), meta (parse()), source: local | hosted | "", problem (in words)}.
    Locally from CODECOP_NPMRC_FILE or the CODECOP_CONFIG file's `[kinds.ui.render] npmrc`; hosted, only the meta
    (CODECOP_UI_NPMRC): the runner's Docker filter adds the file to the install container."""
    path = os.environ.get("CODECOP_NPMRC_FILE", "").strip() or _from_config()
    if path:
        p = Path(path).expanduser()
        try:
            if p.stat().st_size > int(st.get("npmrc_max_kb") or 64) << 10:
                return {"text": "", "meta": {}, "source": "", "problem": f"the .npmrc is larger than {st.get('npmrc_max_kb')} KB: not used"}
            text = p.read_text("utf-8")
        except (OSError, UnicodeDecodeError):
            return {"text": "", "meta": {}, "source": "", "problem": "the .npmrc named for the install could not be read: not used"}
        return {"text": text, "meta": parse(text), "source": "local", "problem": ""}
    raw = os.environ.get("CODECOP_UI_NPMRC", "").strip()
    if raw:
        try:
            meta = json.loads(raw)
        except ValueError:
            meta = None
        if isinstance(meta, dict):
            return {"text": "", "meta": {k: meta.get(k) for k in ("registry", "scopes", "hosts", "auth_hosts", "env")},
                    "source": "hosted", "problem": ""}
    return {"text": "", "meta": {}, "source": "", "problem": ""}


def checkout_named(cfg_render: dict | None) -> str:
    """A `npmrc` the repository's own codecop.toml names is never read (the repository would choose which file of the
    person's machine goes to a registry): the words that say so, or ""."""
    if (cfg_render or {}).get("npmrc") and not _from_config() and not os.environ.get("CODECOP_NPMRC_FILE"):
        return "an npmrc named in the repository's codecop.toml is not read (name it in CODECOP_CONFIG or CODECOP_NPMRC_FILE)"
    return ""


# --- what a failed install says -----------------------------------------------------------------------------------------
URL = re.compile(r"https?://[^\s'\"<>]+")
STATUS = re.compile(r"\b(E?40[134])\b|Not Found|Unauthorized|Forbidden|Unable to authenticate", re.I)


def _name_of(url: str) -> str:
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path).strip("/")
    path = path.split("/-/", 1)[0].rstrip(":")
    parts = path.split("/")
    for i, part in enumerate(parts):        # a registry under a path (/repository/npm-private/@scope/name)
        if part.startswith("@") and i + 1 < len(parts):
            return f"{part}/{parts[i + 1]}"
    return parts[-1] if parts and re.fullmatch(r"[a-z0-9][\w.-]*", parts[-1] or "") else ""


def _status(line: str) -> int:
    m = re.search(r"\bE?(40[134])\b", line)
    if m:
        return int(m.group(1))
    low = line.lower()
    return 404 if "not found" in low else 401 if ("unauthorized" in low or "authenticate" in low) else 403 if "forbidden" in low else 0


def missing(detail: str, manager: str = "npm") -> list[dict]:
    """[{name, host, status}]: the packages a registry did not serve the install (npm, pnpm and yarn words), or one
    entry with no name when the output names a refused registry but no package."""
    out: dict[str, dict] = {}
    code = 0
    for line in str(detail or "").splitlines():
        if not STATUS.search(line):
            continue
        st = _status(line)
        code = code or st
        for url in URL.findall(line):
            url = url.rstrip(".,;:)")
            name = _name_of(url)
            if name and name not in out:
                out[name] = {"name": name, "host": _host(url), "status": st}
    if not out and code in (401, 403, 404):
        host = next((_host(u) for u in URL.findall(str(detail or ""))), "")
        return [{"name": "", "host": host, "status": code}]
    return list(out.values())[:20]


HOW = "supply it with `[kinds.ui.render] npmrc` or `package_sources` (hosted: repository settings, Frontend, Private packages)"


def words(miss: list[dict]) -> str:
    """`@acme/ui (registry.npmjs.org: 404)`, joined."""
    return ", ".join(f"{m.get('name')} ({m.get('host') or 'the registry'}: {m.get('status') or '?'})" if m.get("name")
                     else f"the registry {m.get('host') or ''} refused the install ({m.get('status') or '?'}: a missing or wrong token)".replace("  ", " ")
                     for m in miss)
