"""Checkout-only PR operations exposed through the local MCP server."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import onboarding, prprefs


def run(server, name: str, args: dict) -> tuple[str, dict]:
    root = server.root
    if not root:
        raise ValueError("Start codecop mcp in the checkout to manage pull requests.")
    if not isinstance(args, dict):
        raise ValueError("Expected an object of PR arguments.")
    repo = prprefs.checkout(Path(root))
    if name == "note":
        if set(args) != {"manage_prs"} or type(args["manage_prs"]) is not bool:
            raise ValueError("Use manage_prs alone with true or false after the developer chooses a machine default.")
        try:
            prprefs.set_preference(repo, args["manage_prs"], machine=True)
            return "Machine preference saved. " + prprefs.guidance(repo), args
        except sqlite3.Error as exc:
            raise ValueError("Cannot read or save the machine PR preference.") from exc

    # MCP clients need not validate the schema. Never let a malformed update
    # fall through to creation or treat a string like "false" as push consent.
    allowed = {"summary": str, "push": bool, "logs": bool, "recordings": bool, "behavior": list}
    if name == "create_pr":
        allowed.update(title=str, base=str, draft=bool)
        if any(not isinstance(args.get(k), str) or not args[k].strip() for k in ("title", "summary")):
            raise ValueError("create_pr requires a title and summary.")
    else:
        allowed.update(number=int)
        if type(args.get("number")) is not int or args["number"] < 1:
            raise ValueError("update_pr requires a positive PR number.")
    for key, value in args.items():
        if key not in allowed or type(value) is not allowed[key]:
            raise ValueError(f"Unsupported or invalid {name} argument: {key}.")
    # A disconnected team checkout must never fall back to public evidence
    # or reach a saved console behind the caller's back.
    try:
        info = onboarding.state(repo)
    except sqlite3.Error as exc:
        raise ValueError("Cannot verify the saved team before publishing.") from exc
    if info.get("team") and not info.get("local"):
        if server.remote is None or server.settings.get("remote") is False:
            raise ValueError("This checkout has a saved team but console access is disabled. Restart codecop mcp "
                             "with remote support, or intentionally switch to codecop init --local before publishing "
                             "evidence to GitHub. Repository readers can see local recordings.")
        from .onboard_sync import connected
        if not connected(repo, server.remote):
            raise ValueError("The active console or repository does not match the saved team. Check codecop login and init.")
    from .prcli import publish
    from .proofs.change import ChangeError
    try:
        result = publish(repo, **args)
    except ChangeError as exc:
        raise ValueError(str(exc)) from exc
    action = "Opened" if name == "create_pr" else "Updated"
    text = f"{action} PR #{result['number']} {result['url']}"
    from .proofs import advice
    for hint in advice.lines(result):
        text += "\n" + hint
    for gap in result.get("local_gaps", []):
        text += "\n" + gap
    for warning in result.get("warnings", []):
        text += f"\nWarning: {warning}"
    return text, {k: result[k] for k in ("number", "url", "repo", "head", "created", "warnings", "local_gaps", "investigation", "review_suggestions") if k in result}
