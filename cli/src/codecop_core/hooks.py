"""Stop reminders and direct GitHub CLI pull request routing."""
import json
import os
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import home, scope
from .contracts import Decision, digest
from .review import reports
from .notes import unchecked

_SHELLS = {"Bash", "shell", "shell_command", "exec_command"}
SAID = 8000  # characters kept of one message (a long paste is cut)


def _api(args):
    method = ""
    fields = False
    endpoint = ""
    it = iter(args)
    for arg in it:
        if arg in ("|", "||", "&&", ";"):
            break
        if arg in ("-X", "--method"):
            method = next(it, "")
        elif arg.startswith(("-X", "--method=")):
            method = arg.removeprefix("-X").removeprefix("--method=")
        elif arg in ("-f", "-F", "--field", "--raw-field", "--input"):
            fields = True
            next(it, None)
        elif arg.startswith(("-f", "-F", "--field=", "--raw-field=", "--input=")):
            fields = True
        elif arg in ("-H", "--header", "--jq", "-q"):
            next(it, None)
        elif not arg.startswith("-"):
            endpoint = arg.removeprefix("https://api.github.com/").strip("/")
    method = method.upper() or ("POST" if fields else "GET")
    path = r"repos/[^/]+/[^/]+/pulls"
    return ((method == "POST" and re.fullmatch(path, endpoint)) or
            (method == "PATCH" and re.fullmatch(path + r"/[0-9]+", endpoint)))


def _target(command, cwd):
    shell = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    shell.whitespace_split = True
    words = list(shell)
    if words[:1] == ["cd"] and words[2:3] == ["&&"]:
        if not words[1] or any(c in words[1] for c in "$*?`~"):
            return None
        cwd = cwd / words[1]
        words = words[3:]
    if words[:2] == ["git", "push"] and "&&" in words:
        words = words[words.index("&&") + 1:]
    if words[:1] in (["env"], ["command"]):
        words = words[1:]
    while words and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", words[0]):
        words = words[1:]
    if len(words) < 3 or Path(words[0]).name != "gh":
        return None
    if words[1] == "api" and "--help" not in words and "--hostname" not in words:
        return cwd.resolve() if _api(words[2:]) else None
    if words[1] != "pr" or words[2] not in ("create", "edit"):
        return None
    if any(a in ("--repo", "--head", "--hostname", "--help", "-h", "--dry-run")
           or a.startswith(("-R", "-H", "--repo=", "--head=", "--hostname=", "https://github.com/"))
           for a in words[3:]):
        return None
    return cwd.resolve()


def _guard(hook, root):
    if hook.get("tool_name") not in _SHELLS:
        return Decision(False)
    payload = hook.get("tool_input")
    if not isinstance(payload, dict):
        return Decision(False)
    command = payload.get("command", payload.get("cmd"))
    if not isinstance(command, str):
        return Decision(False)
    cwd = Path(hook.get("cwd", root)) / (payload.get("workdir") or "")
    try:
        target = _target(command, cwd)
    except ValueError:
        return Decision(False)
    if not target:
        return Decision(False)
    top = home.checkout(target)
    routing = scope._git(top, "config", "--local", "--bool", "--default", "true", "--get", "codecop.managePRs")
    if routing.strip() == b"false":
        return Decision(False)
    rt = home.open(top)
    branch = scope._git(top, "branch", "--show-current").decode().strip()
    run = rt.store.for_checkout(top, branch)
    if not run or not rt.store.handout(run.id, scope.fingerprint(top)):
        return Decision(True, "Before preview_pr and publish_pr, run CodeCop review on this change.")
    return Decision(True, f"Use preview_pr in {top} and reserve publish_pr for the approved preview. "
                    "Preserve the requested PR number, title, summary, base and draft choice.")


def record(hook, now=None):
    """Append the developer's message to this checkout's file in CodeCop's state folder. Not inside a subagent or a
    teammate, and not a background agent's report, which Claude Code sends as a prompt that begins <task-notification>.
    Other turns Claude Code starts itself (a scheduled task, another session's message) look like typed ones and are
    kept; the decisions brief says so. Nothing is kept while the project has the decisions look switched off."""
    text = hook.get("prompt")
    if (not isinstance(text, str) or not text.strip() or text.lstrip().startswith("<task-notification>")
            or hook.get("agent_id") or hook.get("parent_thread_id")):
        return
    root = home.checkout(hook.get("cwd") or ".")
    path = home.said_file(root)
    if path.resolve().is_relative_to(root.resolve()):
        return
    # The decisions look switched off for the project: nothing kept; a switch that cannot be read raises: nothing kept.
    # A repository without a CodeCop store has every check on, and the hook makes no store there.
    project = home.repository(root)
    state, dest = home.state_dir(), home.destination(project)
    if home.Store.path_for(state, project, dest).exists() and "decisions" in home.Store(state, project, dest).checks().off:
        return
    branch = scope._git(root, "branch", "--show-current").decode().strip()
    line = json.dumps({"at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "session": str(hook.get("session_id") or "")[:100], "branch": branch, "text": text[:SAID]},
                      ensure_ascii=False)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
        f.write(line + "\n")


def shown(hook):
    """One line for the developer's screen at the end of a turn, the newest state of the record: published, else the
    pull request text ready, else the round's problems and what is not tested. None when switched off, when nothing is
    recorded yet, or when it is the line last shown for this checkout."""
    root = home.checkout(hook.get("cwd") or ".")
    project = home.repository(root)
    state, dest = home.state_dir(), home.destination(project)
    if not home.Store.path_for(state, project, dest).exists():
        return None  # the hook makes no store
    store = home.Store(state, project, dest)
    off = store.checks().off
    run = "status_line" not in off and store.for_checkout(root, scope._git(root, "branch", "--show-current").decode().strip())
    rows = store.current_items(run.id) if run else []
    if not (review := next((i for i in rows if i.kind == "review"), None)):
        return None
    found = [i.data for i in rows if i.kind == "finding" and i.data.state in ("open", "fixed") and not i.data.existing]
    fixed, untested = sum(f.state == "fixed" for f in found), len(unchecked(reports(rows)))
    old = sum(i.kind == "finding" and i.data.state == "pre_existing" for i in rows)  # left as it was: never "open" or "fixed"
    counts = (f"{len(found)} problem{'s' * (len(found) != 1)} found, {fixed} fixed, {len(found) - fixed} open" if found
              else "no problems found") + f"; {old} already in the code" * bool(old) + f"; {untested} not tested" * bool(untested)
    preview, number = store.last_preview(run.id)
    from .publish import console_address, console_page
    page = console_page(dest)
    # The console holds this review only when connected and sharing testing: else the record is on this machine.
    where = page + f"/r/{run.lineage[:16]}" if page and store.sharing().testing else "codecop view"
    if number:
        line = f"pull request published: https://github.com/{preview.target.repo.removeprefix('github.com/')}/pull/{number} · full record: {where}"
        line += "".join(f" · share with your team: {url}" for url in [console_address(store)] if url)  # local only
    elif preview and review.id in preview.item_ids and not run.scope.dirty:  # previewed since the latest note, can be approved
        line = f"pull request text ready (round {review.data.round}): {counts} · full record: {where}"
    else:
        line = f"round {review.data.round} recorded: {counts}"
    info = store.handout(run.id) or {}
    if info.get("files", {}).get("declined") == "off" and not info.get("same"):
        line += f" · security look switched off for {info['client']}, which declined it twice (codecop checks --on security restores it)"
    line, last = "CodeCop · " + line, state / "shown" / (digest(str(root)) + ".txt")
    if last.is_file() and last.read_text() == line:
        return None
    last.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    last.write_text(line)
    return line


def front(hook):
    """search.frontload's answer to the developer's typed message in the main session, for the agent with one line for
    the developer: code or places the prompt points at, as search decides. Never the same twice in a session. None when
    switched off for the project, on nothing found, or on any failure."""
    text = hook.get("prompt")
    if (not isinstance(text, str) or not text.strip() or text.lstrip().startswith("<task-notification>")
            or any(hook.get(k) for k in ("agent_id", "agent_type", "parent_thread_id"))):  # main session only, as Stop
        return None
    from .search import code_tokens, frontload
    if not code_tokens(text):
        return None  # no name written as code: nothing more read, nothing built
    # Only quick reads before frontload, which never waits for a build: the checkout, the switch, this session's history.
    root = home.checkout(hook.get("cwd") or ".")
    project = home.repository(root)
    state, dest = home.state_dir(), home.destination(project)
    if home.Store.path_for(state, project, dest).exists() and "prompt_code" in home.Store(state, project, dest).checks().off:
        return None
    # What this session already showed; without a session id nothing is kept, so no two sessions share a history.
    session = str(hook.get("session_id") or "")
    path = state / "frontload" / (digest((str(root.resolve()), session)) + ".json") if session else None
    if path and path.resolve().is_relative_to(root.resolve()):
        return None  # never written inside the checkout
    seen = json.loads(path.read_text()) if path and path.is_file() else []
    found = frontload(root, text, seen=frozenset(seen), budget=3.0)
    if not found:
        return None
    context, line, keys = found
    if not seen:  # the first time in this session: how to turn it off, once
        line += " (off: `codecop checks --off prompt_code`)"
    if path:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{os.getpid()}")  # written beside it, then put in place whole
        part.write_text(json.dumps([*seen, *keys]))
        os.replace(part, path)
    return {"systemMessage": line, "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}


def gate(rt, hook: dict) -> Decision:
    if os.getenv("CODECOP_SECOND_LOOK") == "1":
        return Decision(False)
    event = hook.get("hook_event_name")
    if event == "PreToolUse":
        return _guard(hook, rt.root)
    if event != "Stop" or hook.get("stop_hook_active") or hook.get("agent_id") or hook.get("agent_type") or hook.get("parent_thread_id"):
        return Decision(False)
    store = rt.store
    branch = scope._git(rt.root, "branch", "--show-current").decode().strip()
    if not branch:
        return Decision(False)
    run = store.for_checkout(rt.root, branch)
    if not run or not store.handout(run.id, scope.fingerprint(rt.root)):
        return Decision(False)
    data = reports(store.current_items(run.id))
    off = store.handout(run.id).get("off", ())
    missing = [label for key, label in (("review", "review text"), ("second_look", "second look"))
               if not data.get(key) and key not in off and not data.get(key + "_unavailable")  # the note said why not
               and key not in (data.get("skipped") or {})]  # a later round's second look the author chose to skip
    if missing and store.hold(run.id):
        folder = Path(store.handout(run.id)["folder"])
        answers = [f for k, f in (("missing", "missing.md"), ("rules", "rules.json"), ("breaks", "breaks.md"), ("security", "security.md"),
                                  ("second_look", "second-look.md"), ("decisions", "decisions-look.md"))
                   if k not in off and k not in (data.get("skipped") or {})]  # a look the author chose not to start
        answers += ["screen-look.md"] * ((folder / "screens.md").is_file() and "screens" not in off)
        waiting = [name for name in answers if not (folder / name).is_file()] if (folder / "review.md").is_file() else []
        if waiting:
            return Decision(True, f"Fresh agents' answers not yet in {folder}: {', '.join(waiting)}. "
                            "If the fresh agents are running, wait for them to finish, then go on with step 3 of the hand-out; "
                            "if you have not started them, start them now, or name in note `skipped` each you chose not to start, with why.")
        return Decision(True, "Missing " + " and ".join(missing) + ". Call note with the reports or what blocked you.")
    return Decision(False)


def main(argv) -> int:
    event = {"stop": "Stop", "pr-guard": "PreToolUse", "record": "UserPromptSubmit"}.get(argv[0]) if argv else None
    if not event or os.getenv("CODECOP_SECOND_LOOK") == "1":
        return 0
    if event == "UserPromptSubmit":  # never a failure; a word only when the prompt names code the index knows
        try:
            hook = json.load(sys.stdin)
            if not isinstance(hook, dict) or hook.get("hook_event_name", event) != event:
                return 0
        except Exception:
            return 0
        # Nothing but the one JSON object reaches the client: while recording and searching, standard output (the
        # file descriptor, so a process started apart inherits it too) goes nowhere.
        sys.stdout.flush()
        kept, said = os.dup(1), None
        try:
            with open(os.devnull, "w") as nowhere:
                os.dup2(nowhere.fileno(), 1)
            try:
                record(hook)
            except Exception:
                pass
            try:
                said = front(hook)
            except Exception:
                pass
            sys.stdout.flush()
        finally:
            os.dup2(kept, 1)
            os.close(kept)
        if said:
            print(json.dumps(said))
        return 0
    try:
        hook = json.load(sys.stdin)
        if not isinstance(hook, dict) or hook.get("hook_event_name", event) != event:
            return 0
        hook["hook_event_name"] = event
        cwd = Path(hook.get("cwd", "."))
        if event == "PreToolUse":
            decision = _guard(hook, cwd)
        else:
            decision = gate(home.open(home.checkout(cwd)), hook)
        if decision.block:
            if event == "Stop" and "turn_id" in hook:
                # Codex continues with the reason as its next prompt.
                print(json.dumps({"decision": "block", "reason": decision.reason}))
            elif event == "Stop":
                # Claude Code's form for feedback that keeps the agent working without reporting an error.
                print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": decision.reason}}))
            else:
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": event, "permissionDecision": "deny",
                    "permissionDecisionReason": decision.reason}}))
        elif event == "Stop" and not any(hook.get(k) for k in ("agent_id", "agent_type", "parent_thread_id")):
            try:  # the main session's turn ends: one line for the developer's screen, never for the agent
                if line := shown(hook):
                    print(json.dumps({"systemMessage": line}))
            except Exception:
                pass
    except Exception:
        print("CodeCop hook failed. Allowing action.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
