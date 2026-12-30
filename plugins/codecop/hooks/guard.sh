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
if [ "$kind" = setup ]; then
  # A new session on a machine without the codecop program: the agent offers the setup. Nothing is downloaded here.
  code=0
  CODECOP_PLUGIN_UPDATE=0 sh "$(dirname "$0")/../bin/codecop" version </dev/null >/dev/null 2>&1 || code=$?
  if [ "$code" = 0 ]; then
    [ "$(git config --local --bool --get codecop.managePRs 2>/dev/null)" = false ] && exit 0
    cat <<'JSON'
{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"Open an early tracking draft only when requested and authorized. Even for drafts run CodeCop review, fix blockers, repeat review after fixes and record evidence with note. When asked to create or update a PR, use preview_pr then publish_pr without asking again. If asked to show it first, wait. Commit or push alone never requests publication. Update the same draft before marking it ready."}}
JSON
    exit 0
  fi
  [ "$code" = 127 ] || exit 0
  cat <<'JSON'
{"systemMessage":"CodeCop needs one download before it can check changes. Your agent will ask first.","hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"The CodeCop plugin is installed, but its program is not, so its tools and hooks do nothing yet. In your first reply, ask the developer once whether to set CodeCop up, and say that it downloads uv and CodeCop into ~/.codecop. Download nothing before they agree. If they agree, follow the setup step in the codecop skill. If they decline, go on without CodeCop and do not ask again in this session."}}
JSON
  exit 0
fi
event=$(cat) || allow
if [ "$kind" = pr-guard ]; then
  case "$event" in *gh*|*curl*|*pull_request*) ;; *) exit 0 ;; esac
fi
# Always the plugin's own launcher, never another codecop on PATH. It never downloads unless asked to update.
answer=$(printf '%s' "$event" | CODECOP_PLUGIN_UPDATE=0 sh "$(dirname "$0")/../bin/codecop" hook "$kind" 2>/dev/null) || allow
[ -z "$answer" ] || printf '%s\n' "$answer"
