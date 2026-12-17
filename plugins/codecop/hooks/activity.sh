#!/bin/sh
# Never fetch a tool or send output to the agent.
PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin"
export PATH
managed="$HOME/.codecop/plugin/${CODECOP_PLUGIN_VERSION:+pins/$CODECOP_PLUGIN_VERSION/}current/bin/codecop-activity"
if command -v codecop-activity >/dev/null; then
  codecop-activity >/dev/null 2>&1 || :
elif [ -x "$managed" ]; then
  "$managed" >/dev/null 2>&1 || :
elif command -v uvx >/dev/null; then
  uvx --offline --from codecop codecop-activity >/dev/null 2>&1 || :
fi
exit 0
