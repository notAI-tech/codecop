"""Running the developer's coding agent headless.

One interface, AgentRunner, so Claude and Codex are interchangeable and CI can
swap in an API key. CodeCop only starts the official binary as a subprocess. It
never reads, stores or forwards the agent's credentials.

The agent gets read-only tools. The repo's own settings, hooks and MCP servers
are not loaded, so scanning a repo cannot run that repo's hooks.

Three providers: `claude` (Anthropic: ANTHROPIC_API_KEY or the logged-in plan), `bedrock` (Claude Code in its Amazon
Bedrock mode, the AWS credentials of the environment) and `codex` (OpenAI: the Codex CLI, agent_codex.py). Which one a
step runs: `--agent`, else CODECOP_AGENT, else `[agent] provider` of codecop.toml, else Codex for an unconfigured Codex MCP client, otherwise Claude. Which model:
`--model`, else CODECOP_MODEL, else `[agent] model`, else the provider's best tier (agentmodels.py).
"""

from __future__ import annotations

from contextvars import ContextVar
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import agentmodels

READ_ONLY_TOOLS = ["Read", "Grep", "Glob"]


class AgentError(RuntimeError):
    pass


class UsageLimitError(AgentError):
    """The agent CLI said the account cannot run more now. `kind`: `usage_limit` (the plan's usage window is used up:
    `resets_at`, unix seconds, when the CLI gave it), `rate_limit` (too many requests a minute: HTTP 429) or `overloaded`
    (the service is busy: 529). Read from the CLI's structured output (its rate_limit_event, the result's
    api_error_status and api_error_type), the result text only when neither is there."""

    def __init__(self, message: str, *, kind: str = "usage_limit", resets_at: float | None = None, limit_type: str = "",
                 status: int | None = None):
        super().__init__(message)
        self.kind, self.resets_at, self.limit_type, self.status = kind, resets_at, limit_type, status


@dataclass
class AgentResult:
    output: dict                      # the structured output, validated against the schema by the agent CLI
    model: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    turns: int = 0
    usage: dict = field(default_factory=dict)
    limit: dict = field(default_factory=dict)       # the last rate_limit_event's info (status, resetsAt, rateLimitType, utilization)
    reads: list = field(default_factory=list)       # the files the agent opened with Read (as it named them); [] when not known


def reads_of(events: list[dict]) -> list[str]:
    """The file paths the agent's Read calls named, in order, once each (stream-json assistant messages)."""
    out: dict[str, None] = {}
    for ev in events:
        for b in ((ev.get("message") or {}).get("content") or []) if ev.get("type") == "assistant" else []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Read":
                p = (b.get("input") or {}).get("file_path")
                if isinstance(p, str) and p:
                    out[p] = None
    return list(out)


# The words the CLI's result text has used for a used-up plan window, when no structured field says it (older CLIs:
# "Claude AI usage limit reached|1735689600"; later "5-hour limit reached ∙ resets 3pm").
LIMIT_WORDS = re.compile(r"usage limit reached|limit reached\b.*\bresets|hit your (?:usage )?limit|out of (?:extra )?usage", re.I)


def limit_of(events: list[dict], result: dict | None, returncode: int = 0) -> UsageLimitError | None:
    """The limit the agent CLI's stream-json output says the call ran into, or None. `events`: every line it wrote."""
    info: dict = {}
    for ev in events:
        if ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
            info = ev["rate_limit_info"]
    r = result or {}
    status = r.get("api_error_status")
    etype = str(r.get("api_error_type") or "")
    text = str(r.get("result") or "")
    resets = info.get("resetsAt")
    try:
        resets = float(resets) if resets else None
    except (TypeError, ValueError):
        resets = None
    rejected = info.get("status") == "rejected" and info.get("overageStatus") not in ("allowed", "allowed_warning")
    if r.get("is_error") or result is None or returncode:
        if rejected:
            return UsageLimitError(f"the plan's usage limit ({info.get('rateLimitType') or 'window'}) is reached", kind="usage_limit",
                                   resets_at=resets, limit_type=str(info.get("rateLimitType") or ""), status=status)
        if status == 429 or etype == "rate_limit_error":
            return UsageLimitError(f"rate limited (HTTP 429): {text[:200]}", kind="rate_limit", resets_at=resets, status=status or 429,
                                   limit_type=str(info.get("rateLimitType") or ""))
        if status == 529 or etype == "overloaded_error":
            return UsageLimitError(f"the service is overloaded: {text[:200]}", kind="overloaded", status=status or 529)
        m = LIMIT_WORDS.search(text)
        if m:
            stamp = re.search(r"\|(\d{9,11})\b", text)
            return UsageLimitError(f"the plan's usage limit is reached: {text[:200]}", kind="usage_limit",
                                   resets_at=float(stamp.group(1)) if stamp else resets)
    return None


class AgentRunner:
    name = "base"
    repo_only = False       # True: the agent may read only inside the working directory (the question pick sets it)

    def available(self) -> bool:
        raise NotImplementedError

    def billing_note(self) -> str:
        """Which account a run will be billed to, shown before the run."""
        raise NotImplementedError

    def run(self, prompt: str, schema: dict, cwd: Path, *, model: str | None = None,
            max_budget_usd: float | None = None, timeout_s: int = 1800) -> AgentResult:
        raise NotImplementedError


def billing(runner) -> dict:
    """For a stage file: how the run was paid for, and what its cost figure is.

    The agent CLI reports a cost computed at API prices. On a plan login nothing is billed per token, so the
    figure is an estimate of what the same work would cost through the API, not a charge."""
    mode = getattr(runner, "billing_mode", lambda: "unknown")()
    basis = getattr(runner, "cost_basis", lambda: "")()
    return {"billing": mode, "cost_basis": basis or ("estimate at API rates" if mode != "api_key" else "billed to the API key, as reported by the agent CLI")}


class ClaudeRunner(AgentRunner):
    name = "claude"
    provider = "anthropic"
    binary = "claude"
    default_model = agentmodels.MODELS["anthropic"][agentmodels.DEFAULT_TIER]

    def model_id(self, model: str | None = None) -> str:
        """The model id a call sends: the call's own, else the chosen one (chosen_model), else the best tier."""
        return agentmodels.resolve(self.provider, model or chosen_model())

    def env(self) -> dict | None:
        """The environment of the agent CLI: None is this process's own."""
        return None

    def credentials(self) -> tuple[bool, str]:
        """(usable, what a run would use), for `codecop doctor`. Nothing secret is read or shown."""
        return True, "ANTHROPIC_API_KEY" if os.environ.get("ANTHROPIC_API_KEY") else "the logged-in Claude Code account"

    def billing_mode(self) -> str:
        """`api_key` when the run is billed per token to ANTHROPIC_API_KEY, `plan` when it uses the logged-in plan."""
        return "api_key" if os.environ.get("ANTHROPIC_API_KEY") else "plan"

    def available(self) -> bool:
        return shutil.which("claude") is not None

    def billing_note(self) -> str:
        if os.environ.get("ANTHROPIC_API_KEY"):
            return "ANTHROPIC_API_KEY is set: this run is billed to that API key, not to a Claude subscription."
        return "No ANTHROPIC_API_KEY set: this run uses your logged-in Claude Code account and its plan limits."

    def run(self, prompt: str, schema: dict, cwd: Path, *, model: str | None = None,
            max_budget_usd: float | None = None, timeout_s: int = 1800) -> AgentResult:
        model = self.model_id(model)
        cmd = [
            "claude", "-p",
            # every message, one JSON object a line: the last is the result; a rate_limit_event says the plan's window
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(schema),
            "--model", model,
            "--tools", ",".join(READ_ONLY_TOOLS),
            # repo_only: no --allowedTools, so Claude Code's own rule stands: reads inside the working directory need no
            # permission, a read outside it (a path, `..`, a symlink out) asks for one, and with no one to ask it is refused
            *([] if getattr(self, "repo_only", False) else ["--allowedTools", *READ_ONLY_TOOLS]),
            "--setting-sources", "",          # do not load user, project or local settings: no hooks, no plugins
            "--strict-mcp-config",            # no MCP servers
            "--no-session-persistence",
        ]
        if max_budget_usd:
            cmd += ["--max-budget-usd", str(max_budget_usd)]
        try:
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=str(cwd), timeout=timeout_s, env=self.env())
        except subprocess.TimeoutExpired as e:
            raise AgentError(f"claude did not finish within {timeout_s}s") from e
        events = parse_lines(proc.stdout)
        data = next((e for e in reversed(events) if e.get("type") == "result"), None)
        limited = limit_of(events, data, proc.returncode)
        if limited is not None:
            raise limited
        if data is None:
            raise AgentError(f"claude returned no JSON (exit {proc.returncode}): {(proc.stderr or proc.stdout)[:500]}")
        if data.get("is_error") or data.get("structured_output") is None:
            err = AgentError(f"claude run failed ({data.get('subtype')}): {str(data.get('result'))[:500]}")
            if data.get("total_cost_usd") is not None:
                err.cost_usd = float(data["total_cost_usd"])       # what it spent before it stopped (the ledger counts it)
            raise err
        usage = data.get("usage") or {}
        info = next((e["rate_limit_info"] for e in reversed(events) if e.get("type") == "rate_limit_event"
                     and isinstance(e.get("rate_limit_info"), dict)), {})
        return AgentResult(
            limit={k: info.get(k) for k in ("status", "resetsAt", "rateLimitType", "utilization", "surpassedThreshold") if info.get(k) is not None},
            output=data["structured_output"],
            model=next(iter(data.get("modelUsage") or {}), model),
            cost_usd=float(data.get("total_cost_usd") or 0.0),
            duration_s=float(data.get("duration_ms") or 0) / 1000,
            turns=int(data.get("num_turns") or 0),
            usage={k: usage.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")},
            reads=reads_of(events),
        )


class BedrockRunner(ClaudeRunner):
    """Claude Code in its Amazon Bedrock mode (CLAUDE_CODE_USE_BEDROCK): the AWS credentials and region of the
    environment, Bedrock inference profile ids. Behind a gateway that signs the requests the environment also sets
    ANTHROPIC_BEDROCK_BASE_URL and CLAUDE_CODE_SKIP_BEDROCK_AUTH, which Claude Code reads itself."""
    name = "bedrock"
    provider = "bedrock"
    default_model = agentmodels.MODELS["bedrock"][agentmodels.DEFAULT_TIER]

    def region(self) -> str:
        return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"

    def model_id(self, model: str | None = None) -> str:
        return agentmodels.resolve(self.provider, model or chosen_model(), region=self.region())

    def env(self) -> dict | None:
        return {**os.environ, "CLAUDE_CODE_USE_BEDROCK": "1"}

    def billing_mode(self) -> str:
        return "api_key"

    def billing_note(self) -> str:
        return f"Amazon Bedrock ({self.region()}): this run is billed per token to the AWS account of your AWS credentials."

    def cost_basis(self) -> str:
        return "billed to the AWS account; the figure is the agent CLI's estimate at Anthropic API rates"

    def credentials(self) -> tuple[bool, str]:
        if os.environ.get("CLAUDE_CODE_SKIP_BEDROCK_AUTH"):
            return True, "a gateway signs the requests (CLAUDE_CODE_SKIP_BEDROCK_AUTH)"
        for var in ("AWS_BEARER_TOKEN_BEDROCK", "AWS_ACCESS_KEY_ID", "AWS_PROFILE"):
            if os.environ.get(var):
                return True, f"{var}, region {self.region()}"
        if (Path.home() / ".aws").is_dir():
            return True, f"the default AWS profile, region {self.region()}"
        return False, "no AWS credentials found (AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, AWS_PROFILE or AWS_BEARER_TOKEN_BEDROCK)"


def parse_lines(stdout: str) -> list[dict]:
    """The agent CLI's stream-json output (one object a line), or its single json object (`--output-format json`)."""
    text = (stdout or "").strip()
    if not text:
        return []
    try:
        one = json.loads(text)
        if isinstance(one, dict):
            return [{"type": "result", **one} if "type" not in one else one]
        if isinstance(one, list):
            return [x for x in one if isinstance(x, dict)]
    except json.JSONDecodeError:
        pass
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


from .agent_codex import CodexRunner  # noqa: E402 - it subclasses AgentRunner, defined above

RUNNERS: dict[str, type[AgentRunner]] = {"claude": ClaudeRunner, "bedrock": BedrockRunner, "codex": CodexRunner}
# The option default of every `--agent` (rank, profile, observed/scenario variants, groups --agent-variants): not chosen.
# One value, so no step can default to a name the others do not know; agent_name says what runs then.
DEFAULT_AGENT = ""
FALLBACK_AGENT = "claude"
# Local MCP calls can default to the invoking agent without changing other sessions.
mcp_client = ContextVar("codecop_mcp_client", default="")
# Provider names, and names an earlier option default or a user's habit used, for one of RUNNERS.
ALIASES = {"claude-code": "claude", "claude_code": "claude", "anthropic": "claude", "openai": "codex", "auto": ""}
# `[agent] provider` and `[agent] model` of the repository's codecop.toml (configure), under the environment's.
CONFIG = {"provider": "", "model": ""}


def configure(cfg: dict | None) -> None:
    """Take the provider and model of a codecop.toml `[agent]` table as this process's defaults."""
    for key in CONFIG:
        value = (cfg or {}).get(key)
        CONFIG[key] = value.strip() if isinstance(value, str) else ""


def agent_name(name: str | None = None) -> str:
    """The runner a `--agent` value selects, an alias resolved. Not given: CODECOP_AGENT, then codecop.toml, then the MCP client or Claude."""
    for n in (name, os.environ.get("CODECOP_AGENT"), CONFIG["provider"]):
        n = (n or "").strip()
        n = ALIASES.get(n.lower(), n)
        if n:
            return n
    if mcp_client.get().lower() in {"codex", "codex-cli", "codex-mcp-client", "codex_cli_rs", "codex-tui", "codex_vscode"} and not chosen_model():
        return "codex"
    return FALLBACK_AGENT


def chosen_model() -> str | None:
    """The model of a call that names none: CODECOP_MODEL, then codecop.toml `[agent] model`, else None (the best tier)."""
    return (os.environ.get("CODECOP_MODEL") or "").strip() or CONFIG["model"] or None


def runner_class(name: str | None = None) -> type[AgentRunner]:
    name = agent_name(name)
    if name not in RUNNERS:
        raise AgentError(f"Unknown agent '{name}'. Available: {', '.join(RUNNERS)} (or a provider: anthropic, bedrock, openai)")
    return RUNNERS[name]


def get_runner(name: str | None = None) -> AgentRunner:
    """The one way every agent-calling step gets its runner (see agent_name)."""
    runner = runner_class(name)()
    if not runner.available():
        raise AgentError(f"The '{runner.name}' agent needs the `{runner.binary}` CLI, which is not installed or not on PATH.")
    return runner


def status(name: str | None = None) -> dict:
    """For `codecop doctor`: the provider and model a paid step would use now, and whether it can run."""
    runner = runner_class(name)()
    installed = runner.available()
    usable, how = runner.credentials()
    return {"agent": runner.name, "provider": runner.provider, "model": runner.model_id(), "binary": runner.binary,
            "installed": installed, "credentials": usable, "how": how, "ok": installed and usable, "billing": runner.billing_mode()}
