"""Whether a finding runs only on rare paths: startup, migrations, command-line programs, admin-only routes, scheduled
cleanup and data-erasure jobs (worth.py judges a verified saving there with `rare_path_saved_ms`).

A place the finding runs from is rare when its entry point's kind is one of `rare_path_kinds` (a program run by hand or at
start), or the entry point's name or the site's file path has a segment that starts with one of `rare_path_words`
(`/admin/...`, `migration_preflight`, `cleanupService`). The finding's own role from discover (`migration`, `script`,
`tooling`) counts too. A finding is on a rare path only when every entry point it has is rare; with no entry point, its
role or its file path decides. General words only, every one a `[blockers]` setting."""

from __future__ import annotations

import re

KINDS = ("cli", "main", "migration", "test", "script", "startup")
ROLES = ("migration", "script", "tooling", "test")
WORDS = ("admin", "migrat", "preflight", "startup", "bootstrap", "seed", "backfill", "cleanup", "purge", "erase", "gdpr",
         "data_subject", "datasubject", "retention", "maintenance", "housekeeping", "vacuum")


def _words_re(words) -> re.Pattern:
    alt = "|".join(re.escape(str(w).lower()) for w in words if str(w).strip())
    # a word at the start of a path segment, a name part or a camelCase part: `/admin/x`, `admin_x`, `adminOrg`,
    # `siteCleanupService`; never inside another word (`badminton`)
    return re.compile(rf"(?:^|[/\\._\-\s:]|(?<=[a-z])(?=[A-Z]))(?i:{alt})" if alt else r"(?!x)x")


def _rare_text(text: str, rx: re.Pattern) -> str:
    m = rx.search(text or "")
    return m.group(0).strip("/\\._-: ").lower() if m else ""


def of(f: dict, settings: dict | None = None) -> dict | None:
    """{"rare": True, "why": [{place, signal}], "words": "..."} when every place `f` runs from is a rare path; None otherwise."""
    cfg = settings or {}
    kinds = {str(k).lower() for k in cfg.get("rare_path_kinds", KINDS)}
    roles = {str(r).lower() for r in cfg.get("rare_path_roles", ROLES)}
    rx = _words_re(cfg.get("rare_path_words", WORDS))
    origin = f.get("origin") if isinstance(f.get("origin"), dict) else {}
    frequency = origin.get("frequency") if isinstance(origin.get("frequency"), dict) else {}
    eps = [e for e in origin.get("entry_points") or [] if isinstance(e, dict) and (e.get("name") or e.get("kind"))]
    why = []
    if eps:
        for e in eps:
            kind, name = str(e.get("kind") or "").lower(), str(e.get("name") or "")
            # A repeated interaction inside an application can run on
            # every input even though the CLI itself is launched manually.
            interactive = (kind == "cli" and origin.get("role") == "app"
                           and frequency.get("in_loop") is True
                           and re.search(r"(?i)(?:^|\s)(?:--)?(?:interactive|repl|tui)(?:\s|$)", name))
            if kind in kinds and not interactive:
                why.append({"place": f"{kind} {name}".strip(), "signal": f"{kind} entry point"})
                continue
            hit = _rare_text(name, rx) or _rare_text(str(e.get("file") or ""), rx)
            if not hit:
                return None
            why.append({"place": f"{kind} {name}".strip(), "signal": f"'{hit}' in its name or file"})
    else:
        role = str(origin.get("role") or "").lower()
        path = str((f.get("site") or {}).get("file") or "")
        hit = _rare_text(path, rx)
        if role in roles:
            why.append({"place": path, "signal": f"{role} code"})
        elif hit:
            why.append({"place": path, "signal": f"'{hit}' in its file path"})
        else:
            return None
    return {"rare": True, "why": why, "words": "runs only on rare paths: " + "; ".join(f"{w['place']} ({w['signal']})" for w in why[:3])}
