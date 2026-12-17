"""One behavior pass per managed PR, shared by the initial and final descriptions."""
from __future__ import annotations

from ..agent import AgentError
from ..proofs import change as git, config_of, settings_of
from . import behavior, change, investigation_cli, progressive


def ensure_current(root, base, head, branch):
    """Follow the same scratch-file rules as proof collection after a long agent call."""
    from ..proofs.push import branch_of
    scratch = settings_of(config_of(root))["scratch_globs"]
    check = git.read(root, base, scratch=scratch)
    if check["commit"] != head or check["dirty"] or branch_of(root) != branch:
        raise ValueError("Checkout changed during PR review. Retry from a clean branch.")


def prepare(root, doc, reports, warnings):
    """Save first-hand reports at the actual merge base. Keep model proposals separate
    in storage so they never suppress a later correction or become proof."""
    ch = doc["change"]
    ui = doc.get("ui_changes") or {}
    if reports:
        try:
            behavior.submit_many(root, reports, base=ch["base"], by="agent:pr")
            doc["behavior"] = behavior.current(root, ch["base"], ch["commit"])
        except change.ChangeError as exc:
            raise ValueError(str(exc)) from exc

    receipt = {}
    if ui.get("elements"):
        try:
            result = investigation_cli.automatic(root, ch, ui, config_of(root))
        except (AgentError, OSError, ValueError, git.ChangeError, change.ChangeError):
            warnings.append("UI source review incomplete. Check local settings and retry the PR update.")
        else:
            receipt = {k: result[k] for k in ("calls", "cached", "cost_usd", "budget_usd", "billing",
                                              "elements", "covered_by_notes") if k in result}
            warnings.extend("UI source review · " + gap for gap in result["gaps"])
            labels = {row["id"]: row["label"] for row in ui["elements"]}
            receipt["proposals"] = 0
            for proposal in result["proposals"]:
                label = labels[proposal["element"]]
                try:
                    row = behavior._payload({"element": "Source review · " + label[:100],
                                             "after": proposal["claim"], "after_at": proposal["at"],
                                             "unresolved": proposal["unresolved"]})
                except ValueError:
                    warnings.append("An agent report was excluded from the review.")
                    continue
                doc.setdefault("behavior", []).append(row)
                receipt["proposals"] += 1

    if reports or receipt.get("proposals"):
        try:
            progressive.snapshot(root, doc)
        except (OSError, ValueError, git.ChangeError):
            warnings.append("Could not update local PR architecture history.")
    return receipt
