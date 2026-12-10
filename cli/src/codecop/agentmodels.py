"""Which model an agent call runs: per provider, three tiers. The one table to edit when a provider ships a model.

A model argument (`--model`, CODECOP_MODEL, `[agent] model`) is a tier name (best, balanced, fast), a family name
(opus, sonnet, haiku: the same three tiers, so a step that asks for `sonnet` gets the balanced model of any provider),
or an explicit model id, passed on as given. Nothing given: the best tier.
"""

from __future__ import annotations

TIERS = ("best", "balanced", "fast")
DEFAULT_TIER = "best"

MODELS: dict[str, dict[str, str]] = {
    "anthropic": {"best": "claude-opus-5-5", "balanced": "claude-sonnet-5-5", "fast": "claude-haiku-5-5"},
    # Amazon Bedrock inference profiles; the `us.` geography here is replaced by the one of the AWS region (bedrock_id)
    "bedrock": {"best": "us.anthropic.claude-opus-5-5", "balanced": "us.anthropic.claude-sonnet-5-5",
                "fast": "us.anthropic.claude-haiku-5-5"},
    "openai": {"best": "gpt-6.2-astra", "balanced": "gpt-6.2-sol", "fast": "gpt-6-luna"},
}
FAMILY = {"opus": "best", "sonnet": "balanced", "haiku": "fast"}

# USD per million tokens (input, cached input, output), standard rates. An ESTIMATE, used only where the agent CLI
# reports token counts and no dollar figure (Codex). Claude Code reports its own figure.
PRICES: dict[str, tuple[float, float, float]] = {
    "gpt-6.2-astra": (8.00, 0.40, 40.00),
    "gpt-6.2-sol": (2.00, 0.10, 10.00),
    "gpt-6-luna": (0.10, 0.01, 0.50),
    "gpt-6.1-sol": (2.00, 0.10, 10.00),
    "gpt-6.1-terra": (1.00, 0.05, 5.00),
    "gpt-6-astra": (10.00, 1.00, 50.00),
}


def tier_of(model: str | None) -> str | None:
    """The tier a model argument names, or None for an explicit model id."""
    m = (model or "").strip().lower()
    if not m:
        return DEFAULT_TIER
    return m if m in TIERS else FAMILY.get(m)


def bedrock_id(model_id: str, region: str = "") -> str:
    """A `us.` inference profile of the table in the geography of an AWS region: us, eu, else global (every model of
    the table has those three). Any other id (an ARN, an id with another prefix) is returned as given."""
    if not model_id.startswith("us.anthropic."):
        return model_id
    r = (region or "").lower()
    if r.startswith("us-") and not r.startswith("us-gov-"):
        return model_id
    return ("eu." if r.startswith("eu-") else "global.") + model_id[len("us."):]


def resolve(provider: str, model: str | None = None, *, region: str = "") -> str:
    """The model id a call sends for a provider and a model argument."""
    table = MODELS[provider]
    tier = tier_of(model)
    mid = table[tier] if tier else str(model).strip()
    return bedrock_id(mid, region) if provider == "bedrock" and tier else mid


def estimate_usd(model: str, input_tokens: int, cached_input_tokens: int, output_tokens: int) -> float:
    """What the tokens cost at the table's rates. `input_tokens` here excludes the cached ones. A model the table does
    not price is counted at the dearest rates of the table, so a run budget still binds on it."""
    price = PRICES.get(model) or max(PRICES.values(), key=lambda p: p[2])
    return (input_tokens * price[0] + cached_input_tokens * price[1] + output_tokens * price[2]) / 1e6
