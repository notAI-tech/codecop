#!/usr/bin/env bash
# Fail the job when `fail-on` was crossed. Runs last, so the comment is posted first.
set -euo pipefail

if [ "${CODECOP_CI_COMPARE_EXIT:-0}" = "3" ]; then
  echo "::error::CodeCop: the pull request crosses --fail-on ${CODECOP_CI_FAIL_ON:-}. See the comment on the pull request or the job summary."
  exit 1
fi
echo "CodeCop: nothing over the threshold (--fail-on ${CODECOP_CI_FAIL_ON:-never})."
