"""Local receipts for completed installs in a particular container volume.

The volume name alone is not evidence that installation finished. A generation
label binds successful installs to a specific volume across pruning and recreation.
Hosted jobs retain their own cache policy and installer commands.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import uuid

from . import exec as X, statedir

_LABEL = "codecop.generation"


def create_args(rt: str, volume: str) -> list[str]:
    args = [rt, "volume", "create", "--label", "codecop=1", "--label", "codecop.role=sandbox"]
    if not X._hosted():
        args.extend(["--label", f"{_LABEL}={uuid.uuid4().hex}"])
    return [*args, volume]


def inspect(rt, volume, sh) -> tuple[bool, str]:
    info = sh([rt, "volume", "inspect", volume], 60)
    if info is None or info.returncode:
        return False, ""
    if X._hosted():
        return True, ""
    try:
        data = json.loads(info.stdout)[0]
        label = (data.get("Labels") or {}).get(_LABEL)
        if isinstance(label, str) and X.NONCE.fullmatch(label):
            return True, label
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        pass
    return True, ""


def receipt(volume: str) -> Path:
    return statedir.base() / "package-volumes" / hashlib.sha256(volume.encode()).hexdigest()


def ready(volume: str, generation: str) -> bool:
    try:
        return bool(generation) and receipt(volume).read_text() == generation
    except (OSError, ValueError):
        return False


def remember(volume: str, generation: str) -> None:
    if generation:
        try:
            path = receipt(volume)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(generation)
        except OSError:
            pass
