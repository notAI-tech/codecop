"""Package-only execution for compiled languages.

The fixed launch script builds offline, then runs the scenario twice in separate
processes. Only complete, bounded JSON observations can reach the reviewer.
"""
from __future__ import annotations

import base64
import json

IMAGES = {"rust": "rust:1-bookworm", "java": "maven:3.9-eclipse-temurin-21"}


def adapter(lang):
    if lang == "rust":
        from . import rustpackage
        return rustpackage
    if lang == "java":
        from . import javapackage
        return javapackage
    raise ValueError("Unknown compiled language")


def inputs(plan):
    return {f"cases/{i:05d}": json.dumps(row["a"][0], ensure_ascii=False, separators=(",", ":")) + "\n"
            for i, row in enumerate(plan["inputs"])}


# The parent holds the nonce outside the environment. The child shell receives
# only source and cases. A failed build or nonzero scenario exit is inconclusive.
def launch(lang):
    return r"""
set -eu
cc_nonce=$(cat /work/in/.nonce)
rm /work/in/.nonce
mkdir -p /work/home
exec 3>&1
{
""" + adapter(lang).START + r"""
} >/dev/null 2>/work/build.log 3>&-
for cc_input in /work/in/cases/*; do
    for cc_repeat in 1 2; do
        set +e
        (set -e; run_case) <"$cc_input" >/work/observation 2>/dev/null 3>&-
        cc_rc=$?
        set -e
        test "$cc_rc" != 45 || test ! -f /work/in/java-target || exit 45
        test "$cc_rc" = 0 || exit 43
        test "$(wc -c </work/observation)" -le 65536 || exit 44
        printf '@@CC_OBS@@ %s ' "$cc_nonce" >&3
        base64 </work/observation | tr -d '\n' >&3
        printf '\n' >&3
    done
done
"""


def read(output, nonce, plan, rc, limit, *, target=""):
    """Reject missing, invalid, oversized and inconsistent outputs as execution failures."""
    audit = {"network_calls": None, "writes_outside": None, "isolation": "container"}

    def failed(code, why):
        return {"ok": False, "code": code, "audit": audit, "build": {"text": why}}

    if rc:
        if rc == 43:
            return failed("other", "Scenario exited without a JSON observation")
        if rc == 45:
            return failed("other", f"Target class {target} was not loaded from the checkout. Call its API in every trigger and control.")
        if rc == 44:
            return failed("other", "Scenario output exceeds 64 KiB")
        return failed("import_failed", "Offline compilation failed. Check the module, dependencies and driver signature.")
    prefix = b"@@CC_OBS@@ " + nonce.encode() + b" "
    rows = [line[len(prefix):] for line in output.splitlines() if line.startswith(prefix)]
    count = len(plan["inputs"])
    if not count or len(rows) != count * 2 or sum(map(len, rows)) > limit * 4 // 3 + 8:
        return failed("other", "Incomplete package observations")
    examples = []
    try:
        for i in range(count):
            pair = [base64.b64decode(raw, validate=True) for raw in rows[i * 2:i * 2 + 2]]
            if pair[0] != pair[1]:
                return failed("not_deterministic", "Repeated calls returned different results")
            text = json.dumps(json.loads(pair[0].decode("utf-8")), allow_nan=False, ensure_ascii=False, separators=(",", ":"))
            text.encode("utf-8")
            examples.append({"i": i, "old_raised": False, "old": {"text": text[:plan["text_chars"] + 2]},
                             "old_chars": len(text)})
    except (ValueError, RecursionError, OverflowError):
        return failed("other", "Scenario must print a single JSON value")
    return {"ok": True, "audit": audit, "data": {"examples": examples, "compared": count, "differed": count}}
