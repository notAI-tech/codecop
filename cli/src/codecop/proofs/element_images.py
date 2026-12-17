"""Optional local label locations. Only coordinates and image digests leave the machine."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from . import store

_VISION = """
import Foundation
import Vision
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
try VNImageRequestHandler(url: URL(fileURLWithPath: CommandLine.arguments[1])).perform([req])
let rows: [[Any]] = (req.results ?? []).map { o in
  let b = o.boundingBox
  return [o.topCandidates(1).first?.string ?? "", b.minX, 1-b.maxY, b.width, b.height]
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: rows))
"""


def _recognize(path):
    if sys.platform != "darwin" or not Path("/usr/bin/swift").is_file():
        return []
    try:
        run = subprocess.run(["/usr/bin/swift", "-e", _VISION, str(path)], cwd="/", capture_output=True, timeout=45)
        return json.loads(run.stdout) if not run.returncode else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def _key(label):
    return "".join(c for c in label.casefold() if c.isalnum())


def match(rows, words):
    groups = defaultdict(list)
    for row in rows:
        if row["status"] != "removed" and _key(row["label"]):
            groups[_key(row["label"])].append(row)
    seen = defaultdict(list)
    for i, (word, x, y, w, h) in enumerate(words):
        key = _key(word)
        if i + 1 < len(words):
            other, left, top, width, height = words[i + 1]
            both = key + _key(other)
            if (both in groups and abs(y - top) < h / 2 and -0.005 <= left - x - w < 0.025):
                key, w, h = both, left + width - x, max(h, height)
        if key in groups:
            seen[key].append([round(n * 10000) for n in (x, y, w, h)])
    boxes = {}
    for label, matches in seen.items():
        # Only pair repeated labels when one component renders distinct widget kinds.
        group = groups[label]
        if len(group) > 1 and (len({r.get("component") for r in group}) > 1
                               or len({r.get("kind") for r in group}) != len(group)):
            continue
        if len(matches) == len(group):
            for row, box in zip(groups[label], sorted(matches, key=lambda b: (b[1], b[0]))):
                boxes[row["id"]] = box
    return boxes


def locate(root, report, items):
    for row in report["elements"]:
        row.pop("boxes", None)
    files = {}
    captions = {}
    report.pop("recordings", None)
    recognized = {}
    for item in items:
        if item.get("kind") != "screen":
            continue
        candidates = [r for r in report["elements"] if r["file"] == item["file"]]
        symbol = item.get("symbol", "")
        family = {symbol}
        for row in candidates:
            if row.get("component") == symbol and len(row.get("hosts", [])) == 1:
                family.update(row["hosts"])
        rows = [r for r in candidates if r.get("component", "") in family or r.get("hosts") == [symbol]]
        if not rows:
            continue
        for proof in item.get("proof", []):
            if proof["status"] not in ("claimed", "shown"):
                continue
            f = (proof.get("evidence") or {}).get("file") or {}
            sha = str(f.get("sha256", ""))
            ext = Path(str(f.get("stored", ""))).suffix.lower()
            if not re.fullmatch("[a-f0-9]{64}", sha) or ext not in (".png", ".jpg", ".jpeg"):
                continue
            path = store.folder(root) / "files" / (sha + ext)
            if sha not in recognized:
                try:
                    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 20_000_000:
                        continue
                    if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                        continue
                except OSError:
                    continue
                recognized[sha] = _recognize(path)
            boxes = match(rows, recognized[sha])
            if boxes:
                files[sha] = path
                captions[sha] = {k: str(proof.get(k) or "unknown") for k in ("state", "by", "status")}
                for row in rows:
                    if row["id"] in boxes:
                        row.setdefault("boxes", {})[sha] = boxes[row["id"]]
    if captions:
        report["recordings"] = captions
    return files
