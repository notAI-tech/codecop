#!/bin/sh
# Never install from a hook or echo the event on failure.
allow() { echo "CodeCop hook unavailable. Allowing action." >&2; exit 0; }
kind=${1:-pr-guard}
if [ "$kind" = record ]; then
  # The developer's message, kept on this machine; then, only when it names code CodeCop knows, that code for the
  # agent. Never blocks, never fails the prompt.
  CODECOP_PLUGIN_UPDATE=0 sh "$(dirname "$0")/../bin/codecop" hook record 2>/dev/null || :
  exit 0
fi
event=$(cat) || allow
if [ "$kind" = pr-guard ]; then
  case "$event" in *gh*pr*create*|*gh*pr*edit*|*gh*api*) ;; *) exit 0 ;; esac
fi
# Always the plugin's own launcher, never another codecop on PATH. It never downloads unless asked to update.
answer=$(printf '%s' "$event" | CODECOP_PLUGIN_UPDATE=0 sh "$(dirname "$0")/../bin/codecop" hook "$kind" 2>/dev/null) || allow
[ -z "$answer" ] || printf '%s\n' "$answer"
