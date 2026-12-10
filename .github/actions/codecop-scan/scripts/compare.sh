#!/usr/bin/env bash
# Compare the pull request's scan with the base branch's latest run on the console.
# Writes <out>/comment.md and <out>/compare.json, the job summary, and the outputs new, worse, failed, exit-code.
# Exits 0 when the comparison was made, whatever it found: finish.sh applies the threshold after the comment is posted.
set -uo pipefail

output() { if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "$1=$2" >> "$GITHUB_OUTPUT"; fi; }

out="${CODECOP_CI_OUT:?}"
# questions on the change (a function that gives a different result than before): shown in the comment, never a failure
codecop ci questions "${CODECOP_CI_PATH:-.}" --out "$out" --changed-since "origin/${CODECOP_CI_BASE_BRANCH:-main}" > /dev/null 2>&1 || true
code=0
codecop ci compare "${CODECOP_CI_PATH:-.}" --out "$out" --base-branch "${CODECOP_CI_BASE_BRANCH:-main}" --fail-on "${CODECOP_CI_FAIL_ON:-never}" \
  --markdown "$out/comment.md" --json "$out/compare.json" --quiet || code=$?
output exit-code "$code"
if [ "$code" -ne 0 ] && [ "$code" -ne 3 ]; then
  echo "::error::codecop ci compare failed (exit $code)"
  exit "$code"
fi

read -r new worse failed < <(python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
print(d["new"], d["worse"], "true" if d["failed"] else "false")' "$out/compare.json")
output new "$new"
output worse "$worse"
output failed "$failed"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then cat "$out/comment.md" >> "$GITHUB_STEP_SUMMARY"; fi
echo "CodeCop: $new new, $worse worse (threshold crossed: $failed)"
