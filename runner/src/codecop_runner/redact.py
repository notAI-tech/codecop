"""Redaction of job logs, job events and the runner's own log.

Two layers: every secret value of the job document (and the forms it travels in: a Basic header's base64 and its
decoded user:password), and patterns for credentials the runner never saw (Anthropic, OpenAI and AWS keys, GitHub tokens, CodeCop
tokens, URL user info). Applied to every line before it leaves the runner, and to the runner's logger.
"""

from __future__ import annotations

import base64
import logging
import re

MASK = "[redacted]"

HEADER = re.compile(r"(?i)\b(authorization|x-api-key|proxy-authorization)\s*[:=]\s*(?:(?:basic|bearer|token)\s+)?[^\s,;\"']+")
PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}"),     # OpenAI keys
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                   # AWS access key ids
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b(?:codecop|qopt)_[a-z]{1,3}_[A-Za-z0-9_\-]{8,}"),
    HEADER,
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+@"),       # URL user:password@
    re.compile(r"(?<=://)[^/\s:@]{16,}@"),             # URL token@
]

MIN_SECRET_LEN = 6      # shorter values ("job", "1") would redact ordinary words


def _variants(value: str) -> set[str]:
    out = {value}
    text = value.strip()
    m = re.match(r"(?i)^(?:authorization:\s*)?(basic|bearer|token)\s+(\S+)$", text)
    if m:
        out.add(m.group(2))
        if m.group(1).lower() == "basic":
            try:
                decoded = base64.b64decode(m.group(2) + "==", validate=False).decode("utf-8", "replace")
            except ValueError:
                decoded = ""
            if decoded:
                out.add(decoded)
                out.update(p for p in decoded.split(":", 1) if p)
    for line in text.splitlines():       # a database env file: each KEY=value line's value
        if "=" in line:
            out.add(line.split("=", 1)[1].strip())
    return {v for v in out if len(v) >= MIN_SECRET_LEN}


def secret_values(secrets: dict | list | str | None) -> list[str]:
    """Every string in the job document's `secrets` section, plus its travel forms, longest first."""
    found: set[str] = set()

    def walk(node, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str) and key not in ("upstream", "source", "name", "expires_at", "tls", "provider", "region"):
            found.update(_variants(node))
    walk(secrets)
    return sorted(found, key=len, reverse=True)


class Redactor:
    def __init__(self, values: list[str] | None = None):
        self.values = sorted({v for v in (values or []) if v and len(v) >= MIN_SECRET_LEN}, key=len, reverse=True)

    def add(self, *values: str) -> None:
        self.values = sorted(set(self.values) | {v for v in values if v and len(v) >= MIN_SECRET_LEN}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        if not text:
            return text
        for v in self.values:
            if v in text:
                text = text.replace(v, MASK)
        for p in PATTERNS:
            text = p.sub(lambda m: (m.group(1) + ": " + MASK) if m.re is HEADER else MASK, text)
        return text


class RedactingFilter(logging.Filter):
    """The runner logger's filter: the same redaction as the job log."""

    def __init__(self, redactor: Redactor):
        super().__init__()
        self.redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:      # a bad format string: keep the record, drop the args
            msg = str(record.msg)
        record.msg, record.args = self.redactor(msg), ()
        return True


GLOBAL = Redactor()


def install(logger: logging.Logger | None = None) -> None:
    logger = logger or logging.getLogger("codecop_runner")
    if not any(isinstance(f, RedactingFilter) for f in logger.filters):
        logger.addFilter(RedactingFilter(GLOBAL))
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, RedactingFilter) for f in h.filters):
            h.addFilter(RedactingFilter(GLOBAL))
