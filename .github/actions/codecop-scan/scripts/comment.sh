#!/usr/bin/env bash
# Post <out>/comment.md on the pull request, or update the comment an earlier push posted.
# A token that may not comment (a fork, missing `pull-requests: write`) is a warning, not a failed job:
# the comparison is in the job summary either way.
set -uo pipefail

out="${CODECOP_CI_OUT:?}"
[ -f "$out/comment.md" ] || { echo "::warning::no comment to post: $out/comment.md is missing"; exit 0; }
if ! codecop ci comment --file "$out/comment.md"; then
  echo "::warning::the pull-request comment could not be posted (does the job have 'permissions: pull-requests: write'?). The comparison is in the job summary."
fi
exit 0
