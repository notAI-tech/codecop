"""The agent provider of a job: which gateway route carries its calls and what the job container is told.

The job document: `job.agent_provider` (anthropic, bedrock or openai; missing: anthropic), `job.agent_model` (a tier
name or a model id; empty: the provider's default) and `secrets.agent`: {source, provider, upstream, key} for anthropic
and openai, {source, provider: "bedrock", aws: {access_key_id, secret_access_key, region}} for bedrock.

The container gets placeholders only. The gateway adds the key (anthropic, openai) or signs the request (bedrock).
"""

from __future__ import annotations

import re

PROVIDERS = ("anthropic", "bedrock", "openai")
GATEWAY = "http://gateway:8080"
# what the agent CLI of each provider is named in the CodeCop CLI (CODECOP_AGENT)
AGENT = {"anthropic": "claude", "bedrock": "bedrock", "openai": "codex"}


def provider(job: dict) -> str:
    p = str(job.get("agent_provider") or "anthropic").strip().lower()
    return p if p in PROVIDERS else "anthropic"


def has_credentials(job: dict, agent: dict | None) -> bool:
    """Does `secrets.agent` hold what the job's provider needs?"""
    agent = agent or {}
    if provider(job) == "bedrock":
        aws = agent.get("aws") or {}
        # the region becomes part of the host the gateway signs for and calls
        return bool(aws.get("access_key_id") and aws.get("secret_access_key") and re.fullmatch(r"[a-z0-9-]+", str(aws.get("region") or "")))
    return bool(agent.get("key"))


def env(job: dict, agent: dict | None) -> dict[str, str]:
    """The agent variables of a job container: where the gateway is, a placeholder credential, the provider and model."""
    p = provider(job)
    out = {"CODECOP_AGENT": AGENT[p]}
    model = str(job.get("agent_model") or "").strip()
    if model:
        out["CODECOP_MODEL"] = model
    if p == "bedrock":
        region = str(((agent or {}).get("aws") or {}).get("region") or "")
        out.update({"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
                    "ANTHROPIC_BEDROCK_BASE_URL": f"{GATEWAY}/bedrock", "AWS_REGION": region})
    elif p == "openai":
        out.update({"OPENAI_BASE_URL": f"{GATEWAY}/openai/v1", "OPENAI_API_KEY": "job"})
    else:
        out.update({"ANTHROPIC_BASE_URL": f"{GATEWAY}/anthropic", "ANTHROPIC_API_KEY": "job"})
    return out


# variables a container that must not call the agent is not given (the prove phase)
PREFIXES = ("ANTHROPIC_", "OPENAI_", "CODEX_", "AWS_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_", "CODECOP_AGENT", "CODECOP_MODEL")
