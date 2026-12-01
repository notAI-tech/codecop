#!/usr/bin/env bash
# Install the CodeCop CLI and the agent CLI, each only when it is not on PATH already.
set -euo pipefail

if ! command -v codecop >/dev/null 2>&1; then
  echo "Installing CodeCop: ${CODECOP_CI_INSTALL_CODECOP:-pipx install codecop}"
  bash -c "${CODECOP_CI_INSTALL_CODECOP:-pipx install codecop}"
fi
if ! command -v claude >/dev/null 2>&1; then
  echo "Installing the agent CLI: ${CODECOP_CI_INSTALL_AGENT:-npm install --global @anthropic-ai/claude-code}"
  bash -c "${CODECOP_CI_INSTALL_AGENT:-npm install --global @anthropic-ai/claude-code}"
fi
command -v codecop >/dev/null 2>&1 || { echo "::error::CodeCop is not on PATH after the install command"; exit 1; }
command -v claude >/dev/null 2>&1 || { echo "::error::claude is not on PATH after the install command"; exit 1; }
echo "CodeCop $(codecop version)"
