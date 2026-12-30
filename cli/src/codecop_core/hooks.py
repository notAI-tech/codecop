"""Stop reminders and direct GitHub pull request routing."""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import home, scope
from .contracts import Decision, digest
from .review import reports
from .notes import followup, required, unchecked

SAID = 8000  # characters kept of one message (a long paste is cut)


def _guard(hook, root):
    from .pr_guard import targets

    reminder = ""
    for target, action in targets(hook, Path(root)):
        try:
            top = home.checkout(target)
        except ValueError:
            # A directory made earlier in the same command may not exist yet.
            try:
                top = home.checkout(root)
            except ValueError:
                continue
        routing = scope._git(top, "config", "--local", "--bool", "--default", "true", "--get", "codecop.managePRs")
        if routing.strip() == b"false":
            continue
        if action == "draft":
            reminder = ("Keep this draft open for tracking. Before marking it ready, run CodeCop review, "
                        "collect independent review and evidence, fix blockers, explain skipped checks, "
                        "and repeat review after fixes. Record with note. Update this same draft using "
                        "preview_pr with number and draft=true, then publish_pr if the update was requested.")
            continue
        rt = home.open(top)
        branch = scope._git(top, "branch", "--show-current").decode().strip()
        run = rt.store.for_checkout(top, branch)
        current = run and rt.store.handout(run.id, scope.fingerprint(top))
        if action == "ready" and current and not required(current, rt.store.current_items(run.id)):
            continue
        first = "Finish CodeCop review" if current else "Run CodeCop review on this change"
        return Decision(True, f"{first} in {top}, resolve blockers and record evidence with note. "
                        "Use preview_pr, then publish_pr if asked to publish. If asked to show it first, wait. "
                        "Keep the intended repository, head, base and title. Use draft=true for drafts "
                        "and number for an existing PR. Run any preceding local work separately.")
    return Decision(False, reminder)


def _baseline(root, hook):
    session = hook.get("session_id")
    if session:
        return home.state_dir() / "turns" / digest((str(root.resolve()), session))


def _other_thread(info, hook):
    return (info.get("thread") and hook.get("session_id") and "turn_id" in hook
            and info["thread"] != digest(hook["session_id"]))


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
    # Independent of prompt retention. Keep only the latest checkout stamp for this session.
    if baseline := _baseline(root, hook):
        try:
            home.save_text(baseline, scope.fingerprint(root))
        except (OSError, subprocess.CalledProcessError):
            pass  # Prompt recording works even before the first commit.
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
    from .publish import console_page
    page = console_page(dest)
    # The console holds this review only when connected and sharing testing: else the record is on this machine.
    where = page + f"/r/{run.lineage[:16]}" if page and store.sharing().testing else "codecop view"
    if number:
        line = f"pull request published: https://github.com/{preview.target.repo.removeprefix('github.com/')}/pull/{number} · full record: {where}"
    elif preview and review.id in preview.item_ids and not run.scope.dirty:  # previewed since the latest note
        line = f"pull request text ready (round {review.data.round}): {counts} · full record: {where}"
    else:
        line = f"round {review.data.round} recorded: {counts}"
    info = store.handout(run.id) or {}
    if _other_thread(info, hook):
        return None
    if info and required(info, rows):
        line += " · review incomplete"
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
    if not run or not (info := store.handout(run.id)):
        return Decision(False)
    if _other_thread(info, hook):
        return Decision(False)
    # An edit or a commit after the review does not finish it: note still takes the answers for the reviewed version.
    moved = "" if store.handout(run.id, scope.fingerprint(rt.root)) else (
        " The code changed since that review: note still takes its answers. Call review again after it if the content changed.")
    rows = store.current_items(run.id)
    missing = required(info, rows)
    if (missing or moved) and store.hold(run.id, info.get("thread")):
        data = reports(rows)
        advice = ""
        if "second_look" not in info["off"] and not data.get("second_look"):
            advice = (" Report the failed attempt to the developer." if isinstance(data.get("second_look_unavailable"), dict)
                      else f" Start a fresh reviewer with {info['folder']}/brief.md and collect second-look.md.")
        folder = Path(info["folder"])
        if (folder / "screens.md").is_file() and "screens" not in info["off"] and not data.get("screen_look"):
            advice += " Collect screen-look.md from the screenshot reviewer."
        if missing:
            advice += " " + followup(rows)
            advice += " Call note with the reports. Wait for any reviewers still running."
        return Decision(True, ("Review incomplete. " + ". ".join(missing) + "." if missing else "") + advice + moved)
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
            root = home.checkout(cwd)
            baseline = _baseline(root, hook)
            if baseline and baseline.is_file() and baseline.read_text() == scope.fingerprint(root):
                return 0  # No worktree change this turn. Leave any other turn's reminder intact.
            decision = gate(home.open(root), hook)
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
        elif event == "PreToolUse" and decision.reason:
            # Leave the host's normal permission checks in place.
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": decision.reason}}))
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
