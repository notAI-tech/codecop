#!/bin/sh
# Both clients supply CLAUDE_PLUGIN_ROOT. Leave unrelated calls out of the CLI
# entirely, and never download software or print the shell input on failure.
event=$(cat) || exit 0
case "$event" in *gh*pr*create*) ;; *) exit 0 ;; esac
PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin"
export PATH
managed="$HOME/.codecop/plugin/${CODECOP_PLUGIN_VERSION:+pins/$CODECOP_PLUGIN_VERSION/}current/bin/codecop"
if command -v codecop >/dev/null; then
  set -- codecop pr guard
elif [ -x "$managed" ]; then
  set -- "$managed" pr guard
elif command -v uvx >/dev/null; then
  set -- uvx --offline codecop pr guard
else
  exit 0
fi
answer=$(printf '%s' "$event" | "$@" 2>/dev/null) || exit 0
[ -z "$answer" ] || printf '%s\n' "$answer"
