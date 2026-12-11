"""Talking to the CodeCop server: sign-in (OAuth device flow) and run upload.

The contract is the console's API. Nothing here is needed for local use: every
stage works offline and writes files; this module only sends them.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import stat
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, engines, formerly

DEFAULT_SERVER = "https://app.codecop.dev"
KEYRING_SERVICE = "codecop"
FORBIDDEN_KEYS = {"dsn", "password"}


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}" if message else code)
        self.status, self.code = status, code


# ---- local settings and token storage -----------------------------------

def config_dir() -> Path:
    return Path(os.environ.get("CODECOP_CONFIG_DIR") or Path.home() / ".config" / "codecop")


def load_settings() -> dict:
    path = formerly.config_file_to_read(config_dir(), "config.toml")
    return tomllib.loads(path.read_text()) if path.exists() else {}


def org_setting(settings: dict) -> str | None:
    """The organisation chosen at `codecop login`. A config.toml written before organisations says `team`:
    read for one release, and replaced by `org` the next time the file is saved."""
    return settings.get("org") or settings.get("team") or None


def save_settings(settings: dict) -> None:
    """A flat table of strings and string lists is all this file holds."""
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    lines = []
    for key, value in settings.items():
        if isinstance(value, list):
            lines.append(f"{key} = [{', '.join(json.dumps(v) for v in value)}]")
        else:
            lines.append(f"{key} = {json.dumps(value)}")
    (directory / "config.toml").write_text("\n".join(lines) + "\n")


def server_url(override: str | None = None) -> str:
    return (override or os.environ.get("CODECOP_SERVER") or load_settings().get("server") or DEFAULT_SERVER).rstrip("/")


def store_token(server: str, token: str) -> str:
    """Put the token in the OS keychain. Without a keychain, fall back to a file only the user can read."""
    try:
        import keyring
        keyring.set_password(KEYRING_SERVICE, server, token)
        return "the OS keychain"
    except Exception:   # no keyring backend (headless Linux, CI): any failure means "use the file"
        path = config_dir() / "credentials.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(path.read_text()) if path.exists() else {}
        data[server] = token
        path.write_text(json.dumps(data))
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        return str(path)


def load_token(server: str) -> str | None:
    if os.environ.get("CODECOP_TOKEN"):
        return os.environ["CODECOP_TOKEN"]    # CI: an organisation token from the environment
    try:
        import keyring
        token = keyring.get_password(KEYRING_SERVICE, server)
        if token:
            return token
        token = keyring.get_password(formerly.OLD_KEYRING_SERVICE, server)    # stored before the rename
        if token:
            return token
    except Exception:
        pass
    for path in (config_dir() / "credentials.json", formerly.old_credentials(config_dir())):
        if path is not None and path.exists():
            token = json.loads(path.read_text()).get(server)
            if token:
                return token
    return None


def forget_token(server: str) -> None:
    try:
        import keyring
        keyring.delete_password(KEYRING_SERVICE, server)
    except Exception:
        pass
    try:     # a token stored before the rename would otherwise still be found by load_token
        import keyring
        keyring.delete_password(formerly.OLD_KEYRING_SERVICE, server)
    except Exception:
        pass
    for path in (config_dir() / "credentials.json", formerly.old_credentials(config_dir())):
        if path is not None and path.exists():
            data = json.loads(path.read_text())
            if data.pop(server, None) is not None:
                path.write_text(json.dumps(data))


# ---- upload consent: asked once per repository and server, shared by `push` and `scan` ----

def consent_key(server: str, repo_name: str) -> str:
    return f"{server}|{repo_name}"


def has_consent(settings: dict, server: str, repo_name: str) -> bool:
    return consent_key(server, repo_name) in set(settings.get("upload_consent", []))


def record_consent(settings: dict, server: str, repo_name: str) -> None:
    settings["upload_consent"] = sorted(set(settings.get("upload_consent", [])) | {consent_key(server, repo_name)})
    save_settings(settings)


# ---- HTTP ---------------------------------------------------------------

class Client:
    def __init__(self, server: str, token: str | None = None):
        self.server, self.token = server.rstrip("/"), token

    def request(self, method: str, path: str, body=None, *, compress: bool = False, timeout: int = 120,
                data: bytes | None = None, headers: dict | None = None):
        """One request. `body` is sent as JSON; `data` is sent as it is (one part of an upload)."""
        headers = {"Accept": "application/json", "User-Agent": f"codecop/{__version__}", **(headers or {})}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            if compress:
                data = gzip.compress(data, compresslevel=6)
                headers["Content-Encoding"] = "gzip"
        elif data is not None:
            headers.setdefault("Content-Type", "application/octet-stream")
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.server + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
            except json.JSONDecodeError:
                raise ApiError(e.code, f"http_{e.code}", raw[:200]) from e
            # the CLI's endpoints answer {"error", "message"}; the management API answers a problem document
            raise ApiError(e.code, str(err.get("error") or err.get("code") or "error"),
                           str(err.get("message") or err.get("detail") or "")) from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (ConnectionError, TimeoutError)) and data is not None and len(data) > 65536:
                raise ApiError(0, "connection_lost", _lost(self.server, e.reason)) from e
            raise ApiError(0, "unreachable", f"Cannot reach {self.server}: {e.reason}") from e
        except (ConnectionError, TimeoutError) as e:
            raise ApiError(0, "connection_lost", _lost(self.server, e)) from e

    # device flow
    def device_start(self) -> dict:
        return self.request("POST", "/api/v1/device/code", {"client_name": f"CodeCop {__version__} on {platform.node()}"})

    def device_poll(self, start: dict, on_wait=None) -> dict:
        """Poll until the user approves in the browser, the code expires, or access is denied."""
        interval = max(int(start.get("interval", 5)), 1)
        deadline = time.monotonic() + int(start.get("expires_in", 600))
        while time.monotonic() < deadline:
            time.sleep(interval)
            try:
                return self.request("POST", "/api/v1/device/token", {"device_code": start["device_code"]})
            except ApiError as e:
                if e.code == "authorization_pending":
                    if on_wait:
                        on_wait()
                    continue
                if e.code == "slow_down":
                    interval += 5
                    continue
                raise
        raise ApiError(400, "expired_token", "The code expired before it was approved.")

    def me(self) -> dict:
        return self.request("GET", "/api/v1/me")

    def org_slug(self, org: str | None) -> str:
        if org:
            return org
        token_org = ((self.me() or {}).get("token") or {}).get("org")
        if not token_org:
            raise ApiError(400, "org_required", "Pass --org or log in with a default organisation.")
        return token_org

    def project_call(self, method: str, project: str, path: str = "", body=None, org: str | None = None, query: str = ""):
        """A multi-repository project route: /orgs/{org}/projects/{project}{path}."""
        from urllib.parse import quote
        url = f"/api/v1/orgs/{quote(self.org_slug(org))}/projects/{quote(project, safe='')}{path}{('?' + query) if query else ''}"
        return self.request(method, url, body)

    def project_schema(self, project: str, exclude_repo: str = "", names: list[str] | None = None, org: str | None = None) -> dict:
        from urllib.parse import urlencode
        q = {"exclude_repo": exclude_repo, **({"names": ",".join(names)} if names else {})}
        return self.project_call("GET", project, "/schema", org=org, query=urlencode(q))

    def create_run(self, bundle: dict, org: str | None, *, timeout: int = 120, heartbeat_s: int | None = None) -> dict:
        import os
        body = {"project": bundle.get("project") or os.environ.get("CODECOP_PROJECT") or bundle["repo"]["name"],
                "repo": bundle["repo"]["name"], "commit": bundle["repo"].get("commit", ""),
                "branch": bundle["repo"].get("branch", ""), "engine": bundle["engine"],
                "engine_version": bundle.get("engine_version", ""), "tool_version": bundle["tool_version"],
                "agent": (bundle.get("agent") or {}).get("runner", "")}
        if bundle.get("scan_id"):
            body["scan_id"] = bundle["scan_id"]             # the `codecop scan` this run is one engine of
        if heartbeat_s or bundle.get("heartbeat_s"):
            body["heartbeat_s"] = heartbeat_s or bundle["heartbeat_s"]     # a live run: how often the server will hear from us
        if org:
            body["org"] = org
        return self.request("POST", "/api/v1/runs", body, timeout=timeout)

    def send_events(self, run_id: str, events: list[dict], *, timeout: int = 120) -> None:
        self.request("POST", f"/api/v1/runs/{run_id}/events", {"events": events}, timeout=timeout)

    def heartbeat(self, run_id: str, every_s: int, *, timeout: int = 5) -> None:
        """An empty events post: the run is still being worked on (the console's API, "Heartbeat")."""
        self.request("POST", f"/api/v1/runs/{run_id}/events", {"events": [], "heartbeat_s": every_s}, timeout=timeout)

    def upload_bundle(self, run_id: str, bundle: dict, *, packed: "Packed | None" = None, on_progress=None) -> dict:
        """Send the bundle, compressed, in parts (the console's API, "Upload in parts").

        The size is announced first, so a bundle the server will not take is refused with the reason before any
        of it is sent. Each part is its own request and is tried again when the connection fails; a part the
        server already has (an earlier attempt) is not sent again. A server from before parts gets one request."""
        packed = packed or pack(bundle)
        try:
            upload = self.request("POST", f"/api/v1/runs/{run_id}/upload",
                                  {"sha256": packed.sha256, "bytes": len(packed.body), "raw_bytes": packed.raw_bytes,
                                   "heartbeat_s": UPLOAD_HEARTBEAT_S})
        except ApiError as e:
            # 405, or a 404 that is not "No such run.": a server from before parts. One request, already compressed.
            if not (e.status == 405 or (e.status == 404 and e.code != "not_found")):
                raise
            return self.request("PUT", f"/api/v1/runs/{run_id}/bundle", data=packed.body,
                                headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}, timeout=600)
        size, total, have = int(upload["part_bytes"]), int(upload["parts"]), set(upload.get("received") or [])
        base = f"/api/v1/runs/{run_id}/upload/{upload['upload_id']}"
        if on_progress:
            on_progress(len(have), total, len(have))
        for part in range(total):
            if part in have:
                continue
            self._send_part(f"{base}/parts/{part}", packed.body[part * size:(part + 1) * size])
            have.add(part)
            if on_progress:
                on_progress(len(have), total, 0)
        return self.request("POST", f"{base}/complete", {}, timeout=600)

    def _send_part(self, path: str, chunk: bytes) -> None:
        digest = hashlib.sha256(chunk).hexdigest()
        for attempt in range(PART_ATTEMPTS):
            try:
                self.request("PUT", path, data=chunk, headers={"X-Part-Sha256": digest}, timeout=PART_TIMEOUT_S)
                return
            except ApiError as e:
                # Worth another try: the network failed, the server was busy, or the part arrived damaged.
                again = e.status == 0 or e.status >= 500 or e.code == "invalid_part"
                if not again or attempt == PART_ATTEMPTS - 1:
                    raise
                time.sleep(min(2 ** attempt, 15))

    def upload_state(self, run_id: str) -> dict | None:
        """The upload in progress for a run: its parts and which arrived. None when there is none."""
        try:
            return self.request("GET", f"/api/v1/runs/{run_id}/upload")
        except ApiError as e:
            if e.status in (404, 405):
                return None
            raise

    def cancel_upload(self, run_id: str, reason: str) -> dict:
        """Drop the parts sent so far and end the run as abandoned, with the reason."""
        try:
            self.request("DELETE", f"/api/v1/runs/{run_id}/upload")
        except ApiError as e:
            if e.status not in (404, 405):
                raise
        return self.request("POST", f"/api/v1/runs/{run_id}/abandon", {"reason": reason})


def _lost(server: str, reason) -> str:
    return (f"The connection to {server} was lost while sending ({reason}), so the server's answer, if it had one, "
            f"did not arrive. Run `codecop push --resume` to send what is missing")


# ---- packing, and what a push that did not finish leaves behind ------------------------------

# The CLI's patience when sending. The part size is the server's to say; these can be set in the environment.
UPLOAD_HEARTBEAT_S = int(os.environ.get("CODECOP_UPLOAD_HEARTBEAT_S") or 30)   # the server hears from a push at least this often
PART_ATTEMPTS = max(1, int(os.environ.get("CODECOP_UPLOAD_PART_ATTEMPTS") or 5))
PART_TIMEOUT_S = int(os.environ.get("CODECOP_UPLOAD_PART_TIMEOUT_S") or 300)
UPLOAD_STATE_FILE = "upload.json"


class Packed:
    """A bundle ready to send: the compressed bytes, their SHA-256, and the size before compression."""

    def __init__(self, body: bytes, raw_bytes: int, seconds: float):
        self.body, self.raw_bytes, self.seconds = body, raw_bytes, seconds
        self.sha256 = hashlib.sha256(body).hexdigest()


def pack(bundle: dict) -> Packed:
    """Compress the bundle. The same bundle always packs to the same bytes (no timestamp in the gzip header), so an
    upload that was interrupted is continued by packing again."""
    started = time.monotonic()
    raw = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Packed(gzip.compress(raw, compresslevel=6, mtime=0), len(raw), time.monotonic() - started)


def load_upload_state(out_dir: Path) -> dict | None:
    """The push that did not finish: {"server", "project", "run_id", "url", "sha256"}; None when there is none."""
    path = out_dir / UPLOAD_STATE_FILE
    try:
        state = json.loads(path.read_text()) if path.exists() else None
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("run_id") else None


def save_upload_state(out_dir: Path, state: dict) -> None:
    (out_dir / UPLOAD_STATE_FILE).write_text(json.dumps(state, indent=1) + "\n")


def clear_upload_state(out_dir: Path) -> None:
    (out_dir / UPLOAD_STATE_FILE).unlink(missing_ok=True)


# ---- bundle -------------------------------------------------------------

PATTERN_KEYS = ("id", "fingerprint", "kind", "label", "member_count", "member_places", "entry_points", "confidence",
                "confidence_notes", "changes", "unknowns", "tables")
LOOP_KEYS = ("file", "line", "function", "ordinal", "kind", "kind_basis", "form", "hop", "collection", "verified", "over", "vars", "bound")
MEMBER_KEYS = ("site_id", "file", "line", "symbol", "tables", "role", "hop", "depends_on_loop_var", "verified", "path")
MEASURED_KEYS = ("match", "shapes", "executions", "executions_per_day", "read_bytes", "share_of_read_bytes", "rows_returned_per_run",
                 "bytes_read_per_run", "no_result_share", "aggregate", "window_hours", "basis", "driver_executions", "driver_rows_per_run",
                 "executions_per_driver_run", "expected_per_driver_run", "code_and_log", "runs_min", "runs_max", "shapes_located")


def _pick(d: dict | None, keys) -> dict | None:
    return None if not isinstance(d, dict) else {k: d[k] for k in keys if k in d}


def patterns_for_upload(data: dict, with_text: bool = True, databases: set[str] | None = None) -> dict:
    """patterns.json for the bundle, rebuilt field by field: ids, places, kinds, codes and counts. No SQL text (call sites
    are named by id), no database or host name (a measured-only pattern names tables without their database). The loop
    benchmark's `batch` (loopbench.for_upload) carries its batched statement as normalized text only (every value ?),
    and only with `with_text` ([push] observed_text)."""
    from .loopbench import for_upload as batch_for_upload
    out = []
    for p in data.get("patterns") or []:
        q = _pick(p, PATTERN_KEYS)
        q["loops"] = [_pick(lp, LOOP_KEYS) for lp in p.get("loops") or []]
        q["driver"] = _pick(p.get("driver"), ("site_ids", "via", "hops", "verified", "file", "line", "symbol", "tables"))
        q["members"] = [{**_pick(m, MEMBER_KEYS), **({"measured": _pick(m["measured"], MEASURED_KEYS)} if m.get("measured") else {})}
                        for m in p.get("members") or []]
        q["code"] = _pick(p.get("code"), ("evidence", "hop_min", "hop_max", "guessed_why"))
        q["measured"] = _pick(p.get("measured"), MEASURED_KEYS)
        batch = batch_for_upload(p.get("batch"), with_text=with_text, databases=databases)
        if batch:
            q["batch"] = batch
        out.append(q)
    acc = [{**_pick(a, ("engine", "window_hours", "shapes", "read_bytes_total", "read_bytes_in_shapes", "executions_total")),
            "by_kind": [_pick(r, ("kind", "shapes", "executions", "read_bytes", "share_of_read_bytes")) for r in a.get("by_kind") or []]}
           for a in data.get("accounting") or []]
    return {"schema_version": data.get("schema_version", 1), "generated_at": data.get("generated_at"), "settings": data.get("settings") or {},
            "window_hours": data.get("window_hours"), "summary": data.get("summary") or {}, "accounting": acc, "patterns": out,
            **({"batch_outcomes": data["batch_outcomes"]} if isinstance(data.get("batch_outcomes"), dict) else {})}


def _read(out_dir: Path, name: str) -> dict | None:
    path = out_dir / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def engine_dir_inventory(out_dir: Path) -> dict | None:
    """An engine's directory of a multi-engine scan (`<out>/<engine>/`, listed in `<out>/engines.json`) whose inventory.json
    link did not come along (a copied or unpacked out dir): the shared inventory at the out root. None otherwise."""
    parent = Path(out_dir).resolve().parent
    index = _read(parent, "engines")
    if not index or Path(out_dir).resolve().name not in {str(e.get("dir")) for e in index.get("engines") or []}:
        return None
    return _read(parent, "inventory")


def engine_dirs(out_dir: Path) -> list[Path]:
    """The engine directories of a multi-engine scan rooted at `out_dir` (engines.json) that reached their report
    (findings.json); [] when `out_dir` is not such a root."""
    index = _read(Path(out_dir), "engines")
    if not index or (Path(out_dir) / "rank.json").exists():
        return []
    return [Path(out_dir) / str(e["dir"]) for e in index.get("engines") or []
            if e.get("dir") and (Path(out_dir) / str(e["dir"]) / "findings.json").exists()]


# Under `database` (what came from a real database) these may not appear at all: where the server is, who signs in,
# which database, any definition, any query text. `normalized_text` is allowed only in `unmatched_queries`, which
# exists only when the user asked for it.
DATABASE_FORBIDDEN_KEYS = {"host", "hostname", "port", "user", "username", "database", "databases", "databases_described", "create_sql",
                           "create_table_query", "definition", "text", "query", "source", "hashes", "connection"}


SCENARIO_FORBIDDEN_KEYS = {"sql", "setup_sql", "text", "normalized_text", "baseline_sql", "original_sql", "params", "query", "clients",
                           "labels", "agents", "host", "database", "user"}


TABLE_SUGGESTION_SECTIONS = ("table_suggestions", "index_hygiene", "table_advice")
TABLE_SUGGESTION_FORBIDDEN_KEYS = {"sql", "setup_sql", "text", "normalized_text", "baseline_sql", "original_sql", "params", "run_sql", "run_params",
                                   "query", "create_sql", "definition", "statements", "measured_text", "parsed_text", "host", "database", "user",
                                   "values"}


RESOURCE_SOURCES = ("profile_events", "pg_stat_kcache", "query_log")


def _resource_source(path: str, key: str, value) -> bool:
    """A call site's CPU or memory figure says what counted it (facts.resources_measured): `source` there is one fixed
    word, never an env file's name, so it may stand in the database section."""
    return key == "source" and path.endswith((".cpu", ".memory")) and ".sites." in path and value in RESOURCE_SOURCES


def find_forbidden(value, path: str = "") -> list[str]:
    """Paths of keys that must never be uploaded (connection strings, passwords; and, in what came from a real
    database, anything that identifies the server or carries a definition or a query text)."""
    hits = []
    if isinstance(value, dict):
        for k, v in value.items():
            here = f"{path}.{k}" if path else k
            if (path.split(".")[0].split("[")[0] in ("scenarios", "table_suggestions")) and (k.lower() in SCENARIO_FORBIDDEN_KEYS or k == "rewrite_sql"):
                hits.append(here)       # the scenarios section carries codes and numbers: never SQL text or values
                continue
            if (path.split(".")[0].split("[")[0] in TABLE_SUGGESTION_SECTIONS or path.startswith(("findings.table_suggestions", "findings.advisor"))) \
                    and k.lower() in TABLE_SUGGESTION_FORBIDDEN_KEYS | {"rewrite_sql"} and not (k == "statements" and not isinstance(v, (list, dict))):
                hits.append(here)       # table suggestions carry the proposed DDL (literals as ?), codes and numbers: no statement text
                continue
            if k == "params":
                continue   # query parameter names and values: a parameter may legitimately be called `password`
            if k.lower() in FORBIDDEN_KEYS:
                hits.append(here)
            if (path == "database" or path.startswith("database.")) and not _resource_source(path, k, v) and (
                    k.lower() in DATABASE_FORBIDDEN_KEYS
                    or (k == "normalized_text" and ".unmatched_queries[" not in here and ".observed_queries[" not in here)):
                hits.append(here)
            hits.extend(find_forbidden(v, here))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            hits.extend(find_forbidden(v, f"{path}[{i}]"))
    return hits


STAGE_NAMES = ("discover", "rank", "profile", "bench", "report")
REAL_DEFINITION_PLACEHOLDER ="-- the real definition, read from the database catalog, is kept on the machine that ran the scan"


def _without_real_definitions(findings: dict) -> dict:
    """findings.json for upload: a table definition read from the real catalog keeps its name and size, not its text."""
    out = dict(findings)
    out["table_definitions"] = [
        {**d, "create_sql": REAL_DEFINITION_PLACEHOLDER} if d.get("source") == "real catalog" else d for d in findings.get("table_definitions") or []]
    return out


OBSERVED_TEXT_KEPT = "-- the statement production ran stays on the machine that ran the scan ([push] observed_text = false)"
PUSH_DEFAULTS = {"observed_text": True, "observed_text_max_chars": 20_000, "learnings": True, "artifacts": True,
                 "max_artifact_bytes": 20 * 1024 * 1024}


def push_settings(config: dict | None) -> dict:
    """The `[push]` table of codecop.toml: observed_text (upload the normalized text of the statements production ran, default
    true), observed_text_max_chars (each text is cut at this many characters in the upload, default 20000), learnings (upload
    the repository's learnings, .codecop-learnings/, default true), artifacts (upload the evidence files findings name, such
    as the frontend part's screenshots and probes, default true), max_artifact_bytes (a larger file stays local, default 20 MB)."""
    out = dict(PUSH_DEFAULTS)
    for key, default in PUSH_DEFAULTS.items():
        value = (config or {}).get(key)
        if value is None:
            continue
        if isinstance(default, bool) != isinstance(value, bool) or (not isinstance(default, bool) and (not isinstance(value, int) or value < 0)):
            raise ValueError(f"push.{key} must be {'true or false' if isinstance(default, bool) else 'a whole number of zero or more'}.")
        out[key] = value
    return out


def _without_observed_text(findings: dict) -> dict:
    """findings.json for an upload with [push] observed_text off: the statements production ran (an observed candidate's
    baseline and variants, the fragments as production filled them, the unlocated statements) keep their numbers and labels,
    not their text."""
    out = dict(findings)
    rows = []
    for f in findings.get("findings") or []:
        if f.get("sql_from") == "query_log":
            f = {**f, "baseline_sql": OBSERVED_TEXT_KEPT, "variants": [{**v, "sql": OBSERVED_TEXT_KEPT} for v in f.get("variants") or []],
                 "observed": {k: v for k, v in (f.get("observed") or {}).items() if k not in ("normalized_text", "fragments_text")}}
        rows.append(f)
    out["findings"] = rows
    if isinstance(out.get("observed"), dict) and isinstance(out["observed"].get("unlocated"), dict):
        u = out["observed"]["unlocated"]
        out["observed"] = {**out["observed"], "unlocated": {**u, "statements": [{k: v for k, v in s.items() if k != "normalized_text"}
                                                                                 for s in u.get("statements") or []]}}
    return out


BUDGET_KEYS = ("billing", "cost_basis", "budget_usd", "budget_basis", "spent_usd", "calls", "calls_failed", "stopped_by_budget",
               "spent_by_step", "planned", "judged_items", "reused_items", "verified_fixes", "cost_per_verified_fix_usd",
               "cost_per_verified_fix_basis", "cost_per_judged_item_usd", "reads_covered_by_verified_fixes", "not_asked", "no_agent", "ledger_total_usd",
               "verified_by_kind", "stopped_first", "usage_limits", "bump", "sessions")
LIMIT_KEYS = ("kind", "at", "resets_at", "limit_type")     # stopped_by_usage_limit: the event, never the CLI's message text
BUDGET_ITEM_KEYS = ("kind", "step", "ref", "label", "file", "line", "share", "path", "units", "est_low_usd", "est_high_usd", "why", "next_step")


def _agent_budget(out_dir: Path, findings: dict | None) -> dict | None:
    """bundle.agent.budget: the run budget's summary (findings.json `agent_budget`, else agent_plan.json `after`), labels
    and numbers only. None for a run from before the budget."""
    s = (findings or {}).get("agent_budget")
    if not isinstance(s, dict):
        plan = _read(out_dir, "agent_plan") or {}
        s = plan.get("after") if isinstance(plan, dict) else None
    if not isinstance(s, dict):
        return None
    out = {k: s[k] for k in BUDGET_KEYS if k in s and not (k in ("usage_limits", "stopped_first") and not s[k])}
    if isinstance(s.get("stopped_by_usage_limit"), dict):
        out["stopped_by_usage_limit"] = {k: s["stopped_by_usage_limit"][k] for k in LIMIT_KEYS if s["stopped_by_usage_limit"].get(k)}
    out["not_asked_items"] = [{k: i[k] for k in BUDGET_ITEM_KEYS if k in i} for i in (s.get("not_asked_items") or [])[:200]]
    return out


COVERAGE_UPLOAD_BYTES = 240_000      # under the server's limit for a coverage object (it drops a larger one whole)


def _with_repository(cov: dict | None, out_dir: Path) -> dict | None:
    """The coverage object with `repository`: the judged share of every query and write site of the whole repository
    (coverage.repository; for one engine of an `--engine auto` scan, the whole). Counts only: no site rows, no text."""
    if not isinstance(cov, dict):
        return cov
    from .coverage import from_out_dir
    try:
        repo_cov = from_out_dir(out_dir)
    except Exception:  # noqa: BLE001 - an upload never fails on its coverage count
        repo_cov = None
    if repo_cov:
        stored = (((_read(out_dir, "findings") or {}).get("coverage") or {}).get("repository") or {})
        repo_cov["previous_judged_share"] = stored.get("previous_judged_share")
        cov = {**cov, "repository": repo_cov}
        from .coverage_checked import fit
        cov = fit(cov, COVERAGE_UPLOAD_BYTES)
    return cov


ARTIFACT_TYPES = {"image/png", "image/jpeg", "image/webp", "application/json"}


def artifacts_for_upload(out_dir: Path, findings: list, max_bytes: int) -> dict:
    """The bundle's `artifacts`: each file a finding names in `evidence.artifacts` (inside the out dir, the SHA-256 it was
    recorded with, at most `max_bytes`), keyed by its SHA-256. A file left out keeps its entry on the finding with
    `uploaded: false`, so the console says it stayed local."""
    import base64
    import hashlib
    root = Path(out_dir).resolve()
    out: dict = {}
    for f in findings or []:
        for a in ((f.get("evidence") or {}).get("artifacts") or []) if isinstance(f, dict) and isinstance(f.get("evidence"), dict) else []:
            if not isinstance(a, dict) or not isinstance(a.get("sha256"), str) or not isinstance(a.get("path"), str):
                continue
            sha = a["sha256"].lower()
            if sha in out:
                continue
            p = (root / a["path"]).resolve()
            ctype = a.get("content_type") or ("application/json" if p.suffix == ".json" else "image/png")
            ok = p.is_relative_to(root) and p.is_file() and ctype in ARTIFACT_TYPES and p.stat().st_size <= max_bytes
            data = p.read_bytes() if ok else b""
            if not ok or hashlib.sha256(data).hexdigest() != sha:
                a["uploaded"] = False
                continue
            out[sha] = {"kind": a.get("kind") if a.get("kind") in ("screenshot", "probe") else "probe", "content_type": ctype,
                        "bytes": len(data), "data_b64": base64.b64encode(data).decode("ascii")}
    return out


def build_bundle(out_dir: Path, include_unmatched_queries: bool = False, observed_text: bool = True,
                 observed_text_max_chars: int = 20_000, learnings_root: Path | None = None, artifacts: bool = True,
                 max_artifact_bytes: int = PUSH_DEFAULTS["max_artifact_bytes"]) -> tuple[dict, list[dict]]:
    """The run bundle and the stage events, from the files a run left on disk.

    From a real database (`codecop db pull`) the bundle carries counts and sizes, the call-site tags, and (unless
    `observed_text` is off: `[push] observed_text`) the normalized text of the statements production ran: every literal
    already `?`, database prefixes removed. Definitions, literal values, partition ids, and the server's address,
    account and database names stay in the out dir. `include_unmatched_queries` adds the older `unmatched_queries` list."""
    inventory = _read(out_dir, "inventory") or engine_dir_inventory(out_dir)
    if inventory is None:
        raise FileNotFoundError(f"No inventory.json in {out_dir}. Run `codecop scan` first.")
    rank, profile, bench, findings = (_read(out_dir, n) for n in ("rank", "profile", "bench", "findings"))
    stages = [("discover", inventory, lambda d: f"{d['summary']['sites']:,} SQL sites in {d['summary']['files_scanned']:,} files"),
              ("rank", rank, lambda d: f"{len(d['candidates'])} candidates from {len(d['shortlist'])} shortlisted"),
              ("profile", profile, lambda d: f"{len(d['tables'])} tables profiled"),
              ("bench", bench, lambda d: f"{len(d['scales'])} scales on {engines.get(d.get('engine', 'clickhouse')).label} {d.get('server_version', '')}"),
              ("report", findings, lambda d: f"{len(d['findings'])} findings")]
    events, seq = [], 0
    last_done, first_missing = inventory, None
    for name, data, describe in stages:
        if data is None:
            first_missing = first_missing or name
            continue
        events.append({"seq": seq, "stage": name, "status": "finished", "at": data["generated_at"], "message": describe(data)})
        seq += 1
        last_done = data
    usage = {"input_tokens": 0, "output_tokens": 0}
    cost = 0.0
    for stage in (rank, profile):
        agent = (stage or {}).get("agent") or {}
        # rank keeps a ledger over every invocation: what the out dir cost, not only the batches of the last result
        cost += float(agent.get("cost_total_usd", agent.get("cost_usd")) or 0)
        for key in usage:
            usage[key] += int((agent.get("usage") or {}).get(key) or 0)
    # the other paid steps keep their own ledgers in their stage files: one total for what this out dir cost
    for name in ("observed", "scenarios", "loops", "groups"):
        doc = _read(out_dir, name) or {}
        cost += float(((doc.get("agent") or {}) if isinstance(doc, dict) else {}).get("cost_total_usd") or 0)
    agent_budget = _agent_budget(out_dir, findings)
    if agent_budget and isinstance(agent_budget.get("spent_usd"), (int, float)):
        # the stage files' ledgers above miss the hunts, proofs and reviews, and count other runs of the out dir: the
        # budget's spend (every session of this run, budget.whole_run) is the run's money
        cost = float(agent_budget["spent_usd"])
    # What kind of run the files are. An out dir with an inventory and nothing after it, where no stage is recorded as
    # having failed (`codecop discover`, `codecop scan --offline`), is an inventory: it completed, and the later stages were
    # not run. It is not a ClickHouse run that failed in rank, which is what it used to be sent as.
    failure = _read(out_dir, "failure") or {}
    inventory_only = rank is None and findings is None and not failure
    completed = findings is not None or inventory_only
    failed_stage = None if completed else (failure.get("stage") if failure.get("stage") in STAGE_NAMES else first_missing)
    stage_state = {}
    for name, data, _ in stages:
        stage_state[name] = "finished" if data is not None else "failed" if name == failed_stage else "not_run"
    by_engine = (inventory.get("summary") or {}).get("by_engine") or {}
    known = [e for e, n in sorted(by_engine.items(), key=lambda kv: (-int(kv[1] or 0), kv[0])) if e and e != "unknown" and n]
    from .coverage import from_stages
    from .realdb.facts import load as load_facts, upload_summary
    db_dir = out_dir if (out_dir / "db_catalog.json").exists() or (out_dir / "db_match.json").exists() else out_dir.parent
    facts = load_facts(db_dir) or None
    bundle = {
        "schema_version": 1,
        "tool_version": __version__,
        # `inventory`: discover only. `scan`: the pipeline was started (and finished, or stopped at `failed_stage`).
        "kind": "inventory" if inventory_only else "scan",
        "status": "completed" if completed else "failed",
        "failed_stage": failed_stage,
        "error": None if completed else (failure.get("error") or f"The run stopped before the {first_missing} stage."),
        # per stage: finished, failed, or not_run. A stage that was never started is not a failure.
        "stages": stage_state,
        "repo": {k: inventory["repo"].get(k, "") for k in ("name", "commit", "branch")},
        # the engine that was ranked and benchmarked; "" when no engine was (an inventory). `engines` is every engine
        # the repository's call sites use, most sites first.
        "engine": (rank or {}).get("engine") or failure.get("engine") or "",
        "engines": known,
        "engine_version": (findings or {}).get("engine_version") or (rank or {}).get("engine_version", ""),
        "engine_version_requested": (findings or {}).get("engine_version_requested") or (rank or {}).get("engine_version_requested", ""),
        "engine_version_note": (findings or {}).get("engine_version_note") or "",
        "started_at": inventory["generated_at"],
        "finished_at": last_done.get("generated_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "agent": {"runner": ((rank or {}).get("agent") or {}).get("runner", ""),
                  "model": ((rank or {}).get("agent") or {}).get("model", ""), "cost_usd": round(cost, 4), **usage,
                  # the run budget (budget.py): what was planned, spent and bought, and what was not asked yet
                  **({"budget": agent_budget} if agent_budget else {})},
        "inventory": {**inventory, "repo": {k: inventory["repo"].get(k, "") for k in ("name", "commit", "branch")}},
        # counted again from the stage files, so a run from before coverage existed still carries it
        "coverage": _with_repository(from_stages(inventory, rank, profile, bench, facts), out_dir),
        "findings": {**_without_real_definitions(findings if observed_text else _without_observed_text(findings)),
                     "repo": {k: (findings.get("repo") or {}).get(k, "") for k in ("name", "commit", "branch")}} if findings else None,
    }
    from . import crashlog      # a section that cannot be made is left out (an internal error in errors.log), never the bundle
    database = crashlog.guard("bundle: database", lambda: upload_summary(db_dir, include_unmatched_queries, observed_text,
                                                                          observed_text_max_chars), None, out_dir)
    if database:
        bundle["database"] = database
    patterns = _read(out_dir, "patterns") or (_read(out_dir.parent, "patterns") if not (out_dir / "inventory.json").exists() else None)
    if patterns and isinstance(patterns.get("patterns"), list):
        from .observed import _databases
        bundle["patterns"] = crashlog.guard("bundle: patterns", lambda: patterns_for_upload(
            patterns, with_text=observed_text, databases=_databases(facts.catalog) if facts else None), None, out_dir)
    scenarios = _read(out_dir, "scenarios") or (_read(out_dir.parent, "scenarios") if not (out_dir / "inventory.json").exists() else None)
    if scenarios:
        from .scenarios_view import for_upload as scenarios_for_upload
        rebuilt = crashlog.guard("bundle: scenarios", lambda: scenarios_for_upload(scenarios), None, out_dir)
        if rebuilt:
            bundle["scenarios"] = rebuilt
    groups = _read(out_dir, "groups") or (_read(out_dir.parent, "groups") if not (out_dir / "inventory.json").exists() else None)
    if groups and isinstance(groups.get("groups"), list):
        from .groupbench import for_upload as groups_for_upload
        from .observed import _databases
        bundle["groups"] = crashlog.guard("bundle: groups", lambda: groups_for_upload(
            groups, with_text=observed_text, databases=_databases(facts.catalog) if facts else None), None, out_dir)
    # statement families of run-time-built call sites (families/build.py), as written: the console's family panel
    families = _read(out_dir, "families") or (_read(out_dir.parent, "families") if not (out_dir / "inventory.json").exists() else None)
    if families and isinstance(families.get("families"), list):
        if not observed_text:      # statement text from the query log travels only when the user allows observed text
            for f in families["families"]:
                for v in f.get("variants") or []:
                    if v.get("basis") == "production":
                        v["sql"] = ""
        bundle["families"] = families
    from .generalhunt import for_upload as hunt_for_upload     # the hunt's leads (both passes) and what became of each
    leads = crashlog.guard("bundle: hunt", lambda: hunt_for_upload(out_dir), None, out_dir)
    if leads:
        bundle["hunt"] = leads
    # the access-path advisors, both engines, in the one shape (advisors.py; run_bundle.schema.json $defs.table_suggestion)
    from . import advisors
    stage = advisors.wrap(_read(out_dir, "advisor") or (_read(out_dir.parent, "advisor") if not (out_dir / "inventory.json").exists() else None))
    sh = None
    if stage and stage.get("engines"):
        from .observed import _databases
        sh = crashlog.guard("bundle: advisor", lambda: advisors.shared(stage, databases=_databases(facts.catalog) if facts else None), None, out_dir)
    if sh:
        bundle["table_suggestions"] = sh["table_suggestions"]
        if sh["index_hygiene"]:
            bundle["index_hygiene"] = sh["index_hygiene"]
        bundle["table_advice"] = advisors.table_advice(sh["advice"])
    if bundle.get("findings"):
        # findings.json carries the same suggestions; the bundle sends them once, at the top
        bundle["findings"] = {k: v for k, v in bundle["findings"].items() if k not in ("table_suggestions", "advisor", "agent_budget")}
        from .attribution import attach      # best effort: the coding agent that wrote the finding's line (attribution.py)
        bundle["findings"]["findings"] = crashlog.guard("bundle: attribution", lambda: attach(bundle["findings"].get("findings") or [], inventory),
                                                        bundle["findings"].get("findings") or [], out_dir)
    from .live import load_scan_id
    scan_id = load_scan_id(out_dir)
    if scan_id:
        bundle["scan_id"] = scan_id
    from .learnings import bundle_section
    notes = crashlog.guard("bundle: learnings", lambda: bundle_section(learnings_root, out_dir), None, out_dir)  # None: off or none
    if notes:
        bundle["learnings"] = notes
    from .expected import load_questions
    asked = crashlog.guard("bundle: questions", lambda: load_questions(out_dir), None, out_dir)  # sizes the loop and setup kinds assumed
    if asked:
        bundle["questions"] = {"schema_version": 1, "items": [{**{k: q.get(k) for k in ("id", "key", "about", "default", "findings", "why_code")},
                                                               # schema_source: the table names and their statement counts
                                                               **{k: q[k] for k in ("tables", "table_statements") if k in q}}
                                                             for q in asked][:200]}
    from . import checks
    asked = crashlog.guard("bundle: checks", lambda: checks.bundle_section(out_dir), None, out_dir)    # what the scan could not settle
    if asked:
        bundle["checks"] = asked
    from . import testdata
    if testdata.mode() == "local":
        # this machine's saved test data, as metadata (names, counts, sizes; never rows): the console lists it as laptop only
        saved = [{**testdata.public(r), "location": "laptop"} for r in testdata.records(out_dir)]
        if saved:
            bundle["test_data"] = saved
    for k in ("patterns", "groups"):
        if k in bundle and bundle[k] is None:
            del bundle[k]
    if artifacts and bundle.get("findings"):      # the evidence files findings name (the frontend part's screenshots, probes)
        files = crashlog.guard("bundle: artifacts", lambda: artifacts_for_upload(out_dir, bundle["findings"].get("findings") or [],
                                                                               max_artifact_bytes), None, out_dir)
        if files:
            bundle["artifacts"] = files
    if bundle.get("findings") and crashlog.lines(out_dir):
        bundle["findings"]["could_not_finish"] = crashlog.lines(out_dir)     # what was left out above is named too
    return bundle, events


def describe_upload(bundle: dict, packed: "Packed | None" = None) -> list[str]:
    """What a push would send, in plain words, for the consent prompt and --dry-run."""
    inv = bundle["inventory"]
    sites = inv["call_sites"]
    files = sorted({c["file"] for c in sites})
    lines = [
        f"Repository name, branch and commit: {bundle['repo']['name']} @ {bundle['repo'].get('branch') or '?'} {bundle['repo'].get('commit', '')[:10]}",
        f"{len(sites):,} call sites from {len(files):,} files: file path, line, function name and the SQL text of each",
        f"{len(inv.get('tables', []))} table definitions found in the repo (names, columns, engines, keys)",
    ]
    if bundle.get("findings"):
        f = bundle["findings"]
        lines.append(f"{len(f['findings'])} findings: the agent's explanation, the benchmarked SQL, setup statements, plans and measurements")
        lines.append(f"The data profile for {len(f.get('profile', []))} tables (estimated sizes and value distributions, no rows)")
    if bundle.get("artifacts"):
        n = sum(int(a.get("bytes") or 0) for a in bundle["artifacts"].values())
        lines.append(f"{len(bundle['artifacts'])} evidence file(s), {n:,} bytes: screenshots of the rendered interface and JSON probes "
                     "([push] artifacts = false keeps them local)")
    if bundle.get("test_data"):
        lines.append(f"Saved test data on this machine: {len(bundle['test_data'])} record(s) of generated data (table names, row "
                     "counts, sizes, when made; no rows)")
    db = bundle.get("database")
    if db:
        lines.append(f"From the real database: rows and bytes of {len(db.get('tables', []))} tables (names, no definitions)")
        for engine, w in (db.get("workload") or {}).items():
            texts = len(w.get("unmatched_queries") or [])
            observed = len(w.get("observed_queries") or [])
            lines.append(f"Measured {engine} load for {len(w.get('sites') or {})} call sites (executions, bytes read, timings) and match rates"
                         + (f"; the normalized text of {texts} real queries that match no call site (you asked for this)" if texts else ""))
            if observed:
                lines.append(f"The normalized text of {observed} {engine} statements production ran, as the server logged them: every "
                             "literal value already replaced by `?`, database prefixes removed ([push] observed_text = false keeps them here)")
            else:
                lines.append(f"The text of the {engine} statements production ran stays here ([push] observed_text is off)")
            if w.get("tags"):
                lines.append(f"Call-site tags of {len(w['tags'])} statements (only text matching codecop:<tag>) and the call sites they name")
            named = sum(1 for row in (w.get("sites") or {}).values() if row.get("columns_read") or row.get("projections_used"))
            if named:
                lines.append(f"The columns and projections {named} call sites read, as table.column and table.projection (no database name)")
        if any(t.get("inserts") for t in db.get("tables") or []):
            lines.append("Inserts per table (counts, rows and bytes written, time spent)")
        lines.append("Never sent from the real database: literal values, its address, account and database names, partition ids and when "
                     "they changed, runs per minute, table definitions, the application's own log_comment labels, client and driver names")
    batched = [p for p in (bundle.get("patterns") or {}).get("patterns") or [] if (p.get("batch") or {}).get("members")]
    if batched:
        lines.append(f"{len(batched)} loop patterns with a batched-statement benchmark: places, codes, item counts, statements and reads "
                     "before and after, per-item sameness counts, the batched statement as normalized text (every value ?); "
                     "no parameter or item values")
    if bundle.get("groups"):
        lines.append(f"{len(bundle['groups']['groups'])} scan groups: call-site ids and places, shared filters as normalized text (every value ?), "
                     "load, the combined statements' normalized text and the group benchmark's numbers; no parameter values")
    if bundle.get("learnings"):
        n = len(bundle["learnings"]["entries"])
        lines.append(f"{n} learning{'s' if n != 1 else ''} of .codecop-learnings/ (the notes' text, about, basis, source and the last "
                     "history lines; never rows or connection details): [push] learnings = false keeps them here")
    packed = packed or pack(bundle)
    lines.append(f"About {packed.raw_bytes / 1e6:.1f} MB, sent compressed as {len(packed.body) / 1e6:.1f} MB")
    lines.append("Not sent: source files, row data, connection strings, agent credentials. Your machine's absolute paths are removed.")
    return lines
