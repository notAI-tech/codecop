"""The server side of `codecop mcp`: the server's MCP tools (POST /api/v1/mcp), reached under the same ten names
(mcptools.py) with the saved login (`codecop login`) or CODECOP_TOKEN. Only the tool arguments leave the laptop; nothing
from the out dir is sent. `--no-remote` or `[mcp] remote = false` turns this off (docs/mcp.md)."""

from __future__ import annotations

import json
import time
from urllib.parse import quote
from pathlib import Path

from . import client


# max_chars: the most one `context` answer holds.
# push: a change's proof goes to the console by itself while connected (proofs/sync.py).
# repo: the console repository this checkout is ("" = its origin's owner/name): the upload and the project use it.
DEFAULTS = {"remote": True, "remote_timeout_s": 60, "remote_list_timeout_s": 5, "remote_refresh_s": 300,
            "max_chars": 16000, "push": True, "repo": ""}


def settings_of(config: dict) -> dict:
    return {**DEFAULTS, **(config.get("mcp") or {})}


def project_of(out_dir: Path | None) -> str | None:
    if out_dir is None:
        return None
    try:
        return json.loads((out_dir / "inventory.json").read_text())["repo"]["name"] or None
    except Exception:  # noqa: BLE001 - no scan here: no default project
        return None


class Remote:
    def __init__(self, server: str | None, org: str | None, project: str | None, settings: dict,
                 repo_name: str | None = None):
        self.server = client.server_url(server)
        self.org = org or client.org_setting(client.load_settings())
        self.project = project
        self.repo_name = repo_name      # the scanned repository: resolved to its console project on first use
        self.project_note = ""
        self._takes_project = False
        self.settings = {**DEFAULTS, **(settings or {})}
        self._tools: list[dict] = []
        self._at = 0.0
        self._state = ""
        self._n = 0
        self.message = ""

    def _rpc(self, method: str, params: dict, timeout: float, agent: str = "") -> dict:
        token = client.load_token(self.server)
        if not token:
            raise client.ApiError(401, "unauthorized", "")
        self._n += 1
        headers = {"X-CodeCop-Agent": agent} if agent else None
        reply = client.Client(self.server, token).request(
            "POST", "/api/v1/mcp", {"jsonrpc": "2.0", "id": self._n, "method": method, "params": params},
            timeout=int(max(1, timeout)), headers=headers)
        if not isinstance(reply, dict):
            raise client.ApiError(502, "bad_reply", "The server's answer was not JSON-RPC.")
        if "error" in reply:
            raise client.ApiError(400, "rpc_error", str((reply["error"] or {}).get("message", "")))
        return reply.get("result") or {}

    def _why(self, e: client.ApiError) -> tuple[str, str]:
        if e.status == 401:
            return "signed_out", (f"Not signed in to {self.server}. Run `codecop login` (or set CODECOP_TOKEN), "
                                  "then call the tool again.")
        if e.code in ("unreachable", "connection_lost"):
            return "unreachable", f"Cannot reach {self.server}."
        if e.status in (404, 405):
            return "no_endpoint", "This server has no MCP endpoint yet."
        return "error", f"The CodeCop server answered: {e}"

    def refresh(self) -> str:
        if not self.settings.get("remote", True):
            self._state = "off"
            return self._state
        try:
            self._tools = list(self._rpc("tools/list", {}, self.settings["remote_list_timeout_s"]).get("tools") or [])
            self._state, self.message = "ok", ""
        except client.ApiError as e:
            self._tools = []
            self._state, self.message = self._why(e)
        self._at = time.monotonic()
        return self._state

    def state(self) -> str:
        if not self._state or time.monotonic() - self._at > float(self.settings["remote_refresh_s"]):
            self.refresh()
        return self._state

    def tools(self) -> list[dict]:
        return self._tools if self.state() == "ok" else []

    def owns(self, name: str) -> bool:
        # tools() loads the list when no tools/list came first (a client may call a console tool straight away)
        return any(t.get("name") == name for t in self.tools())

    def _resolve_project(self) -> None:
        name, self.repo_name = self.repo_name, None
        if not name or self.project:
            return
        try:
            api = client.Client(self.server, client.load_token(self.server))
            orgs = (api.request("GET", "/api/v1/orgs", timeout=int(self.settings["remote_list_timeout_s"])) or {}).get("data") or []
            org = self.org or (orgs[0]["slug"] if len(orgs) == 1 else None)
            if not org:
                return
            base = f"/api/v1/orgs/{quote(org)}"
            low = name.lower()
            try:
                repos = (api.request("GET", base + "/repos") or {}).get("data") or []
            except client.ApiError:
                repos = []
            for r in repos:     # as the server matches an upload's name: owner/name, name, or */name
                full = (r.get("full_name") or "").lower()
                if (low in ((r.get("name") or "").lower(), full) or full.endswith("/" + low)) and (r.get("project") or {}).get("slug"):
                    self.project = r["project"]["slug"]
                    return
            known = sorted(r.get("full_name") or r.get("name") or "" for r in repos)[:20]
            for p in (api.request("GET", base + "/projects") or {}).get("data") or []:
                if low in ((p.get("slug") or "").lower(), (p.get("name") or "").lower()):
                    self.project = p["slug"]
                    return
        except client.ApiError:
            return
        self.project_note = (f"No console project matches this repository ({name}), so no project was assumed"
                             + (f"; the console has: {', '.join(known)}" if known else "")
                             + ". Pass `project` (`inbox` lists them), or set `repo = \"<owner/name>\"` under [mcp] in codecop.toml "
                             "(or start `codecop mcp --repo <owner/name>`).")

    def _fill(self, name: str, args: dict) -> dict:
        tool = next((t for t in self._tools if t.get("name") == name), {})
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        args = dict(args or {})
        if "org" in props and not args.get("org") and self.org:
            args["org"] = self.org
        if "repo" in props and not args.get("repo") and str(self.settings.get("repo") or "").strip():
            args["repo"] = str(self.settings["repo"]).strip()       # [mcp] repo / --repo: the repository the server's form reads
        self._takes_project = "project" in props
        if "project" in props and not args.get("project"):
            self._resolve_project()
            if self.project:
                args["project"] = self.project
        return args

    def call(self, name: str, args: dict, agent: str) -> dict:
        try:
            filled = self._fill(name, args)
            result = self._rpc("tools/call", {"name": name, "arguments": filled}, self.settings["remote_timeout_s"], agent)
            if self.project_note and self._takes_project and not filled.get("project") and isinstance(result.get("content"), list):
                result["content"] = [*result["content"], {"type": "text", "text": self.project_note}]
            return result
        except client.ApiError as e:
            state, text = self._why(e)
            if state != "error":
                self._state, self.message = state, text
            return {"content": [{"type": "text", "text": text}], "isError": True}
