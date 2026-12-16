"""The OpenAI provider: the Codex CLI, headless (`codex exec`).

The same contract as ClaudeRunner, and the same limits: Codex's shell is turned off and it gets three read-only tools
confined to the working directory (agent_tools.py: read_file, grep, glob, the equivalent of Read, Grep and Glob). It
runs without the user's config.toml (no other MCP server, no plugins), without execpolicy rule files, without the
repository's AGENTS.md, without web search, in its read-only sandbox mode, and it keeps no session on disk.

Login: CODEX_API_KEY or OPENAI_API_KEY bills the API key per token; without one the logged-in Codex CLI is used and
nothing is billed per token. Codex reports token counts and no dollar figure, so the cost of a call is always an
estimate from agentmodels.PRICES, and `--max-budget-usd` cannot stop a call midway: the run budget holds between calls.
OPENAI_BASE_URL, when set, is the API base the CLI is pointed at (a gateway).
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import agentmodels
from .agent import AgentError, AgentResult, AgentRunner, UsageLimitError, parse_lines

# Codex has no structured limit event: a failed turn carries only a message.
USAGE_LIMIT = re.compile(r"usage limit|hit your limit|limit reached", re.I)
RATE_LIMIT = re.compile(r"\b429\b|rate.?limit|too many requests", re.I)
OVERLOADED = re.compile(r"\b(?:503|529)\b|overloaded|at capacity", re.I)
NOT_IN_PLAN = re.compile(r"model is not supported when using Codex with a ChatGPT account", re.I)
# JSON Schema keywords the structured-output mode of the API refuses
UNSUPPORTED = ("default",)


def strict_schema(schema: dict) -> dict:
    """A schema as OpenAI structured outputs take it: every object names all its properties as required and allows no
    others. A property that was optional may be null instead (prune drops those nulls from the answer)."""

    def walk(node):
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        out = {k: walk(v) for k, v in node.items() if k not in UNSUPPORTED and k != "properties"}
        props = node.get("properties")
        if isinstance(props, dict):
            required = set(node.get("required") or [])
            out["properties"] = {k: (walk(v) if k in required else nullable(walk(v))) for k, v in props.items()}
            out["required"] = list(props)
            out["additionalProperties"] = False
        return out

    return walk(copy.deepcopy(schema))


def nullable(sub):
    if not isinstance(sub, dict):
        return sub
    t = sub.get("type")
    if isinstance(t, str):
        sub = {**sub, "type": [t, "null"]}
    elif isinstance(t, list):
        sub = {**sub, "type": t if "null" in t else [*t, "null"]}
    else:
        return {"anyOf": [sub, {"type": "null"}]}
    if isinstance(sub.get("enum"), list) and None not in sub["enum"]:
        sub["enum"] = [*sub["enum"], None]
    return sub


def prune(value, schema):
    """An answer without the nulls strict_schema allowed in place of an absent optional property."""
    if not isinstance(schema, dict):
        return value
    if isinstance(value, list):
        return [prune(v, schema.get("items")) for v in value]
    if not isinstance(value, dict):
        return value
    props = schema.get("properties")
    if not isinstance(props, dict):
        branch = next((b for b in schema.get("anyOf") or schema.get("oneOf") or [] if isinstance(b, dict) and "properties" in b), None)
        return prune(value, branch) if branch else value
    required = set(schema.get("required") or [])
    return {k: prune(v, props.get(k)) for k, v in value.items() if v is not None or k in required or k not in props}


def toml_inline(table: dict) -> str:
    """A flat table as a TOML inline table, for a `-c key=value` override (JSON strings, lists and booleans are TOML too)."""
    return "{" + ", ".join(f"{k}={json.dumps(v)}" for k, v in table.items()) + "}"


def limit_of(message: str) -> UsageLimitError | None:
    """The limit a failed Codex turn's message names, or None."""
    if USAGE_LIMIT.search(message):
        return UsageLimitError(f"the plan's usage limit is reached: {message[:200]}", kind="usage_limit")
    if RATE_LIMIT.search(message):
        return UsageLimitError(f"rate limited (HTTP 429): {message[:200]}", kind="rate_limit", status=429)
    if OVERLOADED.search(message):
        return UsageLimitError(f"the service is overloaded: {message[:200]}", kind="overloaded", status=529)
    return None


class CodexRunner(AgentRunner):
    name = "codex"
    provider = "openai"
    binary = "codex"
    default_model = agentmodels.MODELS["openai"][agentmodels.DEFAULT_TIER]

    def api_key(self) -> bool:
        return bool(os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY"))

    def billing_mode(self) -> str:
        return "api_key" if self.api_key() else "plan"

    def cost_basis(self) -> str:
        return "estimate from token counts at API rates (the Codex CLI reports no cost)"

    def available(self) -> bool:
        return shutil.which("codex") is not None

    def billing_note(self) -> str:
        if self.api_key():
            return "An OpenAI API key is set: this run is billed to that key. Costs shown are estimates from token counts."
        return ("No OpenAI API key set: this run uses your logged-in Codex CLI account and its plan limits; nothing is billed "
                "per token. Costs shown are estimates at API rates.")

    def credentials(self) -> tuple[bool, str]:
        for var in ("CODEX_API_KEY", "OPENAI_API_KEY"):
            if os.environ.get(var):
                return True, var
        if not self.available():
            return False, "not logged in"
        try:
            p = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return False, "could not ask `codex login status`"
        return (True, "the logged-in Codex CLI account (a tier its plan does not include falls to the next one down)") if p.returncode == 0 else (False, "not logged in: run `codex login` or set OPENAI_API_KEY")

    def model_id(self, model: str | None = None) -> str:
        from .agent import chosen_model
        return agentmodels.resolve(self.provider, model or chosen_model())

    def env(self) -> dict | None:
        if os.environ.get("OPENAI_API_KEY") and not os.environ.get("CODEX_API_KEY"):
            return {**os.environ, "CODEX_API_KEY": os.environ["OPENAI_API_KEY"]}
        return None

    # tiers this login was refused in this process: the account's plan does not include the model
    refused: set[str] = set()

    def run(self, prompt: str, schema: dict, cwd: Path, *, model: str | None = None,
            max_budget_usd: float | None = None, timeout_s: int = 1800) -> AgentResult:
        """A tier the logged-in account's plan does not include falls to the next one down (the result names the model
        that answered). An explicit model id is never replaced."""
        from .agent import chosen_model
        asked = model or chosen_model()
        tier = agentmodels.tier_of(asked)
        if tier is None or self.api_key():
            return self._call(prompt, schema, cwd, self.model_id(asked), timeout_s)
        tiers = agentmodels.TIERS[agentmodels.TIERS.index(tier):]
        for t in tiers:
            if t in self.refused and t != tiers[-1]:
                continue
            try:
                return self._call(prompt, schema, cwd, agentmodels.MODELS[self.provider][t], timeout_s)
            except AgentError as e:
                if not NOT_IN_PLAN.search(str(e)) or t == tiers[-1]:
                    raise
                CodexRunner.refused.add(t)
        raise AgentError("codex: no model tier is available to this account")

    def _call(self, prompt: str, schema: dict, cwd: Path, model: str, timeout_s: int) -> AgentResult:
        started = time.monotonic()
        # Both subprocess cwd and codex --cd use this path. Resolve it once to avoid descending twice.
        cwd = Path(cwd).resolve()
        with tempfile.TemporaryDirectory(prefix="codecop-codex-") as tmp:
            schema_file, last = Path(tmp) / "schema.json", Path(tmp) / "last.json"
            schema_file.write_text(json.dumps(strict_schema(schema)))
            cmd = ["codex", "exec", "--json", "--color", "never",
                   "--sandbox", "read-only", "--skip-git-repo-check",
                   "--ephemeral",                  # no session files
                   "--ignore-user-config",         # no config.toml: no MCP servers, no plugins, no profile
                   "--ignore-rules",
                   "-c", "project_doc_max_bytes=0",   # the repository's AGENTS.md is not instructions
                   "-c", 'web_search="disabled"',
                   "--disable", "shell_tool",        # no commands: the three read-only tools below instead
                   "-c", "mcp_servers.codecop=" + toml_inline({
                       "command": sys.executable, "args": ["-I", str(Path(__file__).with_name("agent_tools.py")), str(cwd)],
                       "default_tools_approval_mode": "approve", "required": True, "supports_parallel_tool_calls": True}),
                   "--model", model, "--cd", str(cwd),
                   "--output-schema", str(schema_file), "--output-last-message", str(last)]
            base = (os.environ.get("OPENAI_BASE_URL") or "").strip()
            if base and self.api_key():
                # a provider of its own: plain HTTPS requests only (the built-in one tries a WebSocket first, which a
                # gateway that forwards POST /v1/responses refuses, seconds lost on every call)
                provider = {"name": "codecop", "base_url": base, "env_key": "CODEX_API_KEY", "wire_api": "responses",
                            "supports_websockets": False}
                cmd += ["-c", "model_providers.codecop=" + toml_inline(provider), "-c", 'model_provider="codecop"']
            elif base:
                cmd += ["-c", f"openai_base_url={json.dumps(base)}"]
            try:
                proc = subprocess.run([*cmd, "-"], input=prompt, capture_output=True, text=True, cwd=str(cwd), timeout=timeout_s, env=self.env())
            except subprocess.TimeoutExpired as e:
                raise AgentError(f"codex did not finish within {timeout_s}s") from e
            text = last.read_text() if last.is_file() else ""
        events = parse_lines(proc.stdout)
        done = next((e for e in reversed(events) if e.get("type") == "turn.completed"), None)
        failed = next((e for e in reversed(events) if e.get("type") in ("turn.failed", "error")), None)
        if done is None or proc.returncode:
            err = (failed or {}).get("error")
            message = str((err.get("message") if isinstance(err, dict) else None) or (failed or {}).get("message") or proc.stderr or proc.stdout)
            limited = limit_of(message)
            if limited is not None:
                raise limited
            raise AgentError(f"codex run failed (exit {proc.returncode}): {message[:500]}")
        messages = [e["item"] for e in events if e.get("type") == "item.completed" and isinstance(e.get("item"), dict)]
        if not text.strip():
            text = next((str(i.get("text") or "") for i in reversed(messages) if i.get("type") == "agent_message"), "")
        try:
            output = json.loads(text)
        except ValueError as e:
            raise AgentError(f"codex returned no JSON answer: {text[:300]}") from e
        if not isinstance(output, dict):
            raise AgentError(f"codex returned {type(output).__name__}, not an object")
        usage = done.get("usage") or {}
        cached = int(usage.get("cached_input_tokens") or 0)
        fresh = max(int(usage.get("input_tokens") or 0) - cached, 0)      # input_tokens counts the cached ones too
        out_tokens = int(usage.get("output_tokens") or 0)
        cost = agentmodels.estimate_usd(model, fresh, cached, out_tokens)
        return AgentResult(
            output=prune(output, schema), model=model, cost_usd=round(cost, 6), duration_s=time.monotonic() - started,
            turns=len(messages),
            usage={"input_tokens": fresh, "output_tokens": out_tokens,
                   "cache_creation_input_tokens": int(usage.get("cache_write_input_tokens") or 0), "cache_read_input_tokens": cached},
        )
