#!/usr/bin/env bash
# Run `codecop scan`: the whole repository (and upload), or, for a pull request, what the pull request changes.
#
# Reads CODECOP_CI_* (see action.yml), CODECOP_SERVER, CODECOP_TOKEN and ANTHROPIC_API_KEY from the environment.
# Never prints a secret: nothing here echoes the environment, and tracing (`set -x`) stays off.
# Writes `mode` (full | changed | skipped) and `out` to $GITHUB_OUTPUT.
set -euo pipefail

output() { if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "$1=$2" >> "$GITHUB_OUTPUT"; fi; }

path="${CODECOP_CI_PATH:-.}"
out="${CODECOP_CI_OUT:-${RUNNER_TEMP:-${TMPDIR:-/tmp}}/codecop-scan}"
mode="${CODECOP_CI_MODE:-auto}"
if [ "$mode" = "auto" ]; then
  if [ "${GITHUB_EVENT_NAME:-}" = "pull_request" ] || [ "${GITHUB_EVENT_NAME:-}" = "pull_request_target" ]; then mode=changed; else mode=full; fi
fi
case "$mode" in full|changed) ;; *) echo "::error::mode must be auto, full or changed"; exit 2 ;; esac
output out "$out"

# A pull request from a fork gets no secrets. Say so and stop quietly: there is nothing this job can honestly do.
if [ -z "${ANTHROPIC_API_KEY:-}" ] || [ -z "${CODECOP_TOKEN:-}" ]; then
  if [ "$mode" = "changed" ]; then
    echo "::notice::codecop scan skipped: the secrets are not available to this run (a pull request from a fork?)."
    output mode skipped
    exit 0
  fi
  echo "::error::codecop scan needs the inputs codecop-token and anthropic-api-key. The ranking agent cannot use a Claude plan login in CI: that login is interactive."
  exit 2
fi

# --yes: CI never asks. Over the budget the run spends the budget in value order, exits 0 and says what was not asked.
args=(scan "$path" --out "$out" --engine "${CODECOP_CI_ENGINE:-auto}" --yes)
[ -n "${CODECOP_CI_DEPTH:-}" ] && args+=(--depth "$CODECOP_CI_DEPTH")
[ -n "${CODECOP_CI_ENGINE_VERSION:-}" ] && args+=(--engine-version "$CODECOP_CI_ENGINE_VERSION")
# The budget: a pull-request scan has its own (pr-budget, default 5); a full scan the `budget` input, else codecop.toml / 50.
budget="${CODECOP_CI_BUDGET:-${CODECOP_CI_MAX_BUDGET_USD:-}}"
if [ "$mode" = "changed" ]; then budget="${CODECOP_CI_PR_BUDGET:-}"; fi
[ -n "$budget" ] && args+=(--budget "$budget")
[ -n "${CODECOP_CI_MAX_ROWS:-}" ] && args+=(--max-rows "$CODECOP_CI_MAX_ROWS")

if [ "$mode" = "changed" ]; then
  base="${CODECOP_CI_BASE_BRANCH:-}"
  [ -n "$base" ] || { echo "::error::no base branch: set the input base-branch"; exit 2; }
  ref="origin/$base"
  # The merge base must be in the clone. actions/checkout fetches one commit unless told `fetch-depth: 0`.
  if ! git -C "$path" rev-parse --verify --quiet "$ref^{commit}" >/dev/null; then
    git -C "$path" fetch --no-tags --quiet origin "+refs/heads/$base:refs/remotes/origin/$base" || true
  fi
  if ! git -C "$path" merge-base "$ref" HEAD >/dev/null 2>&1; then
    git -C "$path" fetch --no-tags --quiet --unshallow origin 2>/dev/null || true
  fi
  if ! git -C "$path" rev-parse --verify --quiet "$ref^{commit}" >/dev/null; then
    # No remote-tracking ref (a local clone, an unusual checkout): a local branch of that name will do.
    git -C "$path" rev-parse --verify --quiet "$base^{commit}" >/dev/null && ref="$base"
  fi
  args+=(--changed-since "$ref" --no-upload)
else
  if [ "${CODECOP_CI_UPLOAD:-true}" = "true" ]; then args+=(--upload); else args+=(--no-upload); fi
fi
# shellcheck disable=SC2206  # extra-args is split on spaces on purpose
[ -n "${CODECOP_CI_EXTRA_ARGS:-}" ] && args+=(${CODECOP_CI_EXTRA_ARGS})

echo "codecop ${args[*]}"
codecop "${args[@]}"
output mode "$mode"
