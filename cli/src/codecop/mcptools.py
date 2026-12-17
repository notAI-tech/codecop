"""Tools listed by `codecop mcp` (mcpserver.py), including two checkout-only GitHub tools:

    what_to_prove, prove, check_query, request_review, context, inbox, answer, note, report, scan, create_pr, update_pr

Each maps onto what the CLI already has; nothing is reimplemented here.

    context        priorities, statement, table, findings, call_patterns, learnings (agentfacts.py, learnmcp.py)
    check_query    check_query, plan_query, result, sandbox (assist_mcp.py)
    inbox          checks, the open questions (checks.py, learnmcp.py), and the server's inbox when signed in
    answer         check_answer (checks.py)
    note           learn (learnmcp.py)
    scan           findings in state fixed, not_asked (agentfacts.py); never starts a local scan
    what_to_prove, prove    the proof list (prooflist.py)
    create_pr, update_pr    publish a PR or refresh the review from the local checkout (prcli.py)
    request_review, report  the server's, with the saved login

A tool with a local and a hosted form runs locally when this directory has a scan, and on the server with
`where: "hosted"`, with an argument only the server's form takes, or when there is no local scan. Every answer ends
with one line: how many items wait in the inbox.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import prooflist
from .mcpschema import TOOLS, props, remote_tool
from .proofs import rules

# What the older tools' answers call each other, said with the names listed (longest first).
RENAMED = (("Fetch one with result {id}.", "Read one with check_query {id}."), ("result {id", "check_query {id"),
           ("to fetch with `result`", "to read with `check_query` {id}"), ("call plan_query again", "call check_query again"),
           ("(`sandbox` up)", "(check_query {sandbox: up})"), ("with learn {", "with note {"), ("with `learn`", "with `note`"),
           ("Call `learnings` with no arguments", "Call `context` with no arguments"), ("`learnings` lists", "`context` lists"),
           ("`statement` with", "`context` {at} with"), ("(`statement`)", "(`context` {at})"), ("`not_asked` for", "`scan` for"))


def renamed(text: str) -> str:
    for old, new in RENAMED:
        text = text.replace(old, new)
    return text


# --- the inbox line ---------------------------------------------------------------------------------------------------

def waiting(server) -> str:
    """The last line of every local answer: the open checks of this directory's last scan. Never raises."""
    try:
        n = 0
        if server.stage is not None:
            from . import checks
            answers = checks.load_answers(server.stage.out)
            n = sum(1 for c in checks.load(server.stage.out) if checks.state_of(c, answers) == "open")
        return f"Inbox: {n} waiting. Read with `inbox`." if n else "Inbox: nothing waiting."
    except Exception:  # noqa: BLE001 - the count never fails a tool
        return ""


def _text(server, text: str, error: bool = False, data: Any = None) -> dict:
    tail = waiting(server)
    out = {"content": [{"type": "text", "text": renamed(text).rstrip() + ("\n" + tail if tail else "")}], "isError": error}
    if isinstance(data, dict):
        out["structuredContent"] = data
    return out


# --- routing -----------------------------------------------------------------------------------------------------------

QUERY_PREREQUISITE = ("Skip check_query until a local scan is available. Use what_to_prove and prove for changed queries "
                      "and run focused tests separately. Do not report a query measurement without running it.")
NO_SCAN = "No scan in this directory: a person runs `codecop scan` first."


def _why_not_hosted(server, name: str) -> str:
    if server.remote is None:
        return f"`{name}` runs on the CodeCop server, and the server's tools are off here (--no-remote or [mcp] remote = false)."
    state = server.remote.state()
    if state != "ok":
        state = server.remote.refresh()     # a login since the last look
    if state == "ok" and remote_tool(server, name):
        return ""
    if state == "ok":
        return f"The CodeCop server you are signed in to does not offer `{name}` yet."
    return server.remote.message or f"`{name}` runs on the CodeCop server: run `codecop login` first."


def _note_to_console(server, args: dict) -> str:
    """A note written here also goes to the console at once when connected: "" when not connected, else one line."""
    if server.root and server.settings.get("allow_team_sync", True):
        from . import onboard_sync, onboarding
        root = Path(server.root)
        if onboarding.state(root).get("sharing"):
            result = onboard_sync.sync(root, onboard_sync.knowledge_team(root, server.remote))
            return "\n" + (result or "Kept locally.")
    if server.remote is not None and server.root:
        from . import onboard_sync, onboarding
        root = Path(server.root)
        if onboarding.state(root).get("team"):
            result = onboard_sync.sync(root, onboard_sync.knowledge_team(root, server.remote))
            return "\n" + (result or "Kept locally. Check this project's team before sharing.")
    if server.remote is None or _why_not_hosted(server, "note"):
        return ""
    sent = server.remote.call("note", dict(args), server.client)
    first = next((c.get("text", "") for c in sent.get("content") or [] if isinstance(c, dict)), "").strip().splitlines()
    return ("\nAlso on the console." if not sent.get("isError") else
            f"\nKept on this machine only; the console said: {first[0] if first else 'no answer'}")


def _hosted(server, name: str, args: dict) -> dict:
    why = _why_not_hosted(server, name)
    if why:
        return _text(server, why, True)
    return server.remote.call(name, args, server.client)       # the server's answer ends with its own inbox line


def call(server, name: str, args: Any) -> dict:
    result = _dispatch(server, name, args)
    if getattr(server, "work_session", None) and not (isinstance(args, dict) and "work" in args):
        try:
            from . import workevents
            workevents.observe(server, name, result)
        except Exception:  # a recording failure cannot interrupt a review
            pass
    return result


def _dispatch(server, name: str, args: Any) -> dict:
    """Route checkout-only actions before considering the connected server."""
    if name == "note" and isinstance(args, dict) and "project" in args:
        from .projectcli import change_local
        spec = args["project"]
        if (set(args) != {"project"} or not isinstance(spec, dict) or spec.get("user_confirmed") is not True
                or set(spec) - {"action", "path", "merge", "user_confirmed"}):
            return _text(server, "Use project alone with an explicitly confirmed local change.", True)
        try:
            return _text(server, change_local(_root(server), spec.get("action"), spec.get("path"),
                                              merge=spec.get("merge") is True))
        except (ValueError, OSError, Unavailable) as exc:
            return _text(server, str(exc), True)
    if name in ("context", "note") and isinstance(args, dict) and "sync" in args:
        from . import client, teamsync
        import sqlite3
        try:
            if set(args) != {"sync"}:
                return _text(server, "Use sync alone on the local MCP server.", True)
            root = _root(server)
            if name == "context":
                text, data = teamsync.inspect_sync(root, args["sync"])
                return _text(server, text, data=data)
            if not server.settings.get("allow_team_sync", True):
                return _text(server, "Team sync is off for this MCP server.", True)
            return _text(server, teamsync.manage(root, args["sync"]))
        except (ValueError, Unavailable) as exc:
            return _text(server, str(exc), True)
        except (OSError, sqlite3.Error, client.ApiError, KeyError):
            return _text(server, "Teams sync unavailable. Check your login and project, then retry.", True)
    if name in ("create_pr", "update_pr") or (name == "note" and isinstance(args, dict) and "manage_prs" in args):
        from . import prmcp
        try:
            text, data = prmcp.run(server, name, args)
            return _text(server, text, data=data)
        except (ValueError, OSError) as exc:
            return _text(server, str(exc), True)
    result = _call(server, name, args)
    if name == "context" and server.root:
        try:
            from .prprefs import guidance
            first = result["content"][0]
            before, marker, after = first["text"].rpartition("\nInbox:")
            hint = guidance(Path(server.root))
            first["text"] = (before + "\n" + hint + marker + after) if marker else after + "\n" + hint
        except Exception:  # A missing preference must never suppress a context response.
            pass
    return result


def _call(server, name: str, args: Any) -> dict:
    args = dict(args) if isinstance(args, dict) else {}
    if name == "context" and server.root and args.get("where") != "hosted":
        from . import onboarding, statedir
        root = Path(server.root)
        try:
            if (server.remote is not None or (server.settings.get("allow_team_sync", True) and onboarding.state(root).get("sharing"))) and args.get("where") != "local" and "work" not in args:
                from . import onboard_sync
                from time import monotonic
                if monotonic() >= getattr(server, "knowledge_due", 0) or "knowledge" in args:
                    server.knowledge_due = monotonic() + 60
                    result = onboard_sync.sync(root, onboard_sync.knowledge_team(root, server.remote))
                    if result and server.stage:
                        server.stage._learnings = None
            if args.get("setup"):
                return _text(server, onboarding.context(root, explicit=True))
            if args.get("architecture"):
                from .archmap.mcp import answers_for
                from .archmap import progressive
                query = str(args["architecture"])
                history = progressive.context(root, query)
                try:
                    answers = answers_for(root, statedir.default_out(root))
                except FileNotFoundError:
                    return _text(server, history or "No matching local architecture yet. Use what_to_prove on a change to learn cited paths.")
                full = answers.overview() if query == "overview" else answers.find(query)
                return _text(server, "\n".join(filter(None, [history, full])))
            if "knowledge" in args:
                from . import learnmcp, agentfacts
                st = agentfacts.Stage(statedir.default_out(root), root)
                st.learn_root = root
                value = str(args["knowledge"])
                return _text(server, learnmcp.read(st, {"id" if value.startswith("L-") else "q": value}))
        except (OSError, ValueError) as exc:
            return _text(server, str(exc), True)
    where = args.pop("where", None)
    spec = TOOLS[name]
    only_hosted = sorted(set(args) - set(props(name)))
    if name in ("what_to_prove", "prove") and where != "hosted" and only_hosted and set(only_hosted) <= LABELS_ONLY:
        # the server's form names who answers; it does not pick a pushed change, so the row stays this checkout's
        for k in only_hosted:
            args.pop(k)
        only_hosted = []
    needs_scan = name not in ("what_to_prove", "prove")
    hosted = spec["hosted"] and (where == "hosted" or not spec["local"]
                                 or (where != "local" and (bool(only_hosted) or (needs_scan and server.stage is None))))
    if name == "what_to_prove" and args.get("pr_number") is not None and where != "local" and spec["hosted"]:
        hosted = True       # a pull request's list is the server's (prooflist.py refuses it here)
    if name == "answer" and not hosted and where != "local" and remote_tool(server, name) and not _local_check(server, args.get("id")):
        hosted = True
    if name in ("note", "context") and "work" in args:
        if where == "hosted" or len(args) != 1:
            return _text(server, "Use work alone on the local server.", True)
        from . import worklog
        import sqlite3
        try:
            text, data = worklog.handle(_root(server), server.client, name == "note", args["work"],
                                        remote=server.remote if where != "local" else None,
                                        allow_sync=where != "local" and server.settings.get("allow_team_sync", True))
            if name == "note":
                session = data["work"][0]
                server.work_session = (str(_root(server).resolve()), session["id"]) if session["status"] == "open" else None
        except (ValueError, Unavailable) as exc:
            return _text(server, str(exc), True)
        except (OSError, sqlite3.Error):
            return _text(server, "Work log unavailable. Check the local state directory and retry.", True)
        return _text(server, text, data=data)
    if name == "note" and "behavior" in args:
        if where == "hosted" or args.get("kind") != "logic" or set(args) != {"kind", "behavior"}:
            return _text(server, "Use local note with only kind=logic and behavior.", True)
        try:
            from .archmap import behavior, change as logic_change
            from .proofs import change as CH
            root = _root(server)
            base = logic_change.merge_base(root, CH.base_ref(root, None, _prove_base(root)), None)
            behavior.submit(root, args["behavior"], base=base, by=f"agent:{server.client}")
        except (ValueError, OSError, CH.ChangeError, logic_change.ChangeError, Unavailable) as exc:
            return _text(server, str(exc), True)
        return _text(server, "Saved agent-reported behavior for this change. Locations checked. This does not satisfy proof requirements.")
    if name == "note" and args.get("kind") == "logic":
        # the agent's optional statement of an entry point's logic change: kept beside this repository's state for the
        # change, compared by `codecop arch change`; never a learning, never sent to the console's notes
        try:
            from .archmap import change as logic_change
            root = _root(server)
            base = ""
            try:
                from .proofs import change as CH
                base = logic_change.merge_base(root, CH.base_ref(root, None, _prove_base(root)), None)
            except Exception:       # noqa: BLE001 -- no base to tie it to: kept for any base
                base = ""
            about = args.get("about")
            entry = (about[0] if isinstance(about, list) and about else about) or args.get("title") or ""
            row = logic_change.add_statement(root, str(entry).removeprefix("entry:"), str(args.get("text") or ""), base, f"agent:{server.client}")
        except Exception as e:      # noqa: BLE001 - a refusal is a result the agent can read
            return _text(server, f"CodeCop: {e}", True)
        return _text(server, f"Kept your statement of {row['entry'] or 'the change'} for this change. `codecop arch change` compares "
                             "it with the logic change CodeCop computes; it is optional.", False)
    if name == "note" and where == "local" and not only_hosted:
        from .localnotes import local_only
        flag = local_only.set(True)
        try:
            text, data = (note if server.stage else _note_here)(server, args)
            return _text(server, text, False, data)
        except (ValueError, OSError, Unavailable) as exc:
            return _text(server, str(exc), True)
        finally:
            local_only.reset(flag)
    here = server.stage is None and where != "hosted" and not only_hosted
    if here and server.remote is None and name in ("scan", "check_query", "answer"):
        return _text(server, NO_SCAN + (" " + QUERY_PREREQUISITE if name == "check_query" else ""), True)
    if here and name == "note":
        # no scan here: the note goes to CodeCop's own store for this repository (its state dir), never the code. Connected
        # or not: what_to_prove and prove read their expected values from there, and the push carries them to the console
        try:
            got = _note_here(server, args)
            text, data = got if isinstance(got, tuple) else (got, None)
        except Exception as e:  # noqa: BLE001 - a refusal is a result the agent can read
            return _text(server, f"CodeCop: {e}", True)
        text += _note_to_console(server, args)
        return _text(server, text, False, data)
    if here and name == "context":
        # no scan here: what this checkout holds (notes, history, the change's missing expected values, when to call
        # what_to_prove), then what the console holds when one is connected
        connected = where != "local" and not _why_not_hosted(server, name)
        try:
            text = _context_here(server, args, connected)
        except Exception as e:  # noqa: BLE001 - what could not be read is said, never a failed tool
            text = (f"No scan of this repository yet, and this checkout's notes could not be read ({type(e).__name__}). "
                    "what_to_prove and prove work without a scan.")
        if connected:
            got = server.remote.call(name, args, server.client)
            said = "\n".join(c.get("text", "") for c in got.get("content") or [] if isinstance(c, dict)).strip()
            said = "\n".join(ln for ln in said.splitlines() if not ln.startswith("Inbox: "))
            if said and not got.get("isError"):
                text += "\n\nOn the console:\n" + said
        return _text(server, text, False)
    if here and name == "inbox" and (where == "local" or _why_not_hosted(server, name)):
        # no scan here and no server to ask: a plain answer with what this checkout holds, not an error
        try:
            return _text(server, _inbox_here(server, args), False)
        except Exception as e:  # noqa: BLE001 - what could not be read is said, never a failed tool
            return _text(server, f"No scan of this repository yet, and this checkout's notes could not be read ({type(e).__name__}). "
                                 "what_to_prove and prove work without a scan.", False)
    if hosted:
        return _hosted(server, name, args)
    if only_hosted:
        return _text(server, f"Unknown argument(s): {', '.join(only_hosted)}. `{name}` takes: {', '.join(props(name))}.", True)
    if needs_scan and server.stage is None:
        return _text(server, NO_SCAN, True)
    missing = [k for k in spec.get("required") or [] if args.get(k) in (None, "")]
    if missing:
        return _text(server, f"Missing argument(s): {', '.join(missing)}.", True)
    try:
        sent_args = dict(args)
        got = LOCAL[name](server, args)
        text, data = got if isinstance(got, tuple) else (got, None)
        if name == "note" and where != "local":
            if args.get("line_sha"):        # a security exception: the cited line's hash goes with it (learnmcp.write_exception)
                sent_args["line_sha"] = args["line_sha"]
            text += _note_to_console(server, sent_args)     # with a scan too: on the console now, not at the next sync
        if name in ("prove", "what_to_prove") and getattr(server, "sync", None) is not None:
            server.sync.soon()          # connected to a console: the proof goes there by itself (proofs/sync.py)
            if server.sync.on:
                from .proofs.run import KEPT_HERE, SENT_BY_ITSELF
                text = text.replace(KEPT_HERE, SENT_BY_ITSELF)
                if isinstance(data, dict):
                    data = json.loads(json.dumps(data).replace(KEPT_HERE, SENT_BY_ITSELF))
            said = server.sync.note()
            text += ("\n" + said) if said else ""
            if said and isinstance(data, dict):     # clients that show the structured answer never see the text's lines
                data = {**data, "console": said}
        if name == "inbox" and where != "local":
            text += _hosted_inbox(server, args)
        return _text(server, text, False, data)
    except Unavailable as e:
        return _text(server, str(e), True)
    except Exception as e:  # noqa: BLE001 - a refusal is a result the agent can read, with the reason
        return _text(server, f"CodeCop: {e}", True)


class Unavailable(Exception):
    pass


def _local_check(server, ident) -> bool:
    if server.stage is None or not ident:
        return False
    from . import checks
    ident = str(ident)
    return any(ident in (c.get("label"), c.get("key"), c.get("id")) for c in checks.load(server.stage.out))


def _list(a: dict, key: str) -> list[str]:
    v = a.get(key) or []
    return [s.strip() for s in ([v] if isinstance(v, str) else v) if isinstance(s, str) and s.strip()]


def _clip(text: str, share: int) -> str:
    text = text.rstrip()
    return text if len(text) <= share else text[:share].rstrip() + f"\n[cut: {len(text) - share} more characters; ask for less at once]"


def _max_chars(server) -> int:
    return max(1000, int((server.settings or {}).get("max_chars") or 16000))


def _root(server) -> Path:
    root = server.root or (server.stage.repo if server.stage is not None else None)
    if root is None:
        raise Unavailable("Run `codecop mcp` from the repository (or pass its path): a change is read from its git checkout.")
    return Path(root)


def _row(it: dict) -> str:
    """One row as a line: id | where | what | the row's words (· Optional) | result | what the agent said."""
    says = "; ".join((f"{x['state']}: " if x.get("state") else "") + str(x.get("words") or "") + (f" [{x['flag']}]" if x.get("flag") else "")
                     for x in it.get("agent_says") or [])
    return " | ".join(str(x) for x in (it.get("id"), it.get("where"), it.get("what"),
                                       str(it.get("words")) + (f" · {rules.OPTIONAL}" if it.get("optional") else ""),
                                       it.get("result") or "", "must show: " + ", ".join(it.get("must_show") or []) if it.get("kind") != "check" else "",
                                       says, ("calls changed: " + ", ".join(it["calls"])) if it.get("calls") else "",
                                       (it.get("timings") or {}).get("line") or "",
                                       ("limit: " + it["limit"]) if it.get("limit") and not it.get("timings") else "",
                                       ("load: " + it["load"]) if it.get("load") else "",
                                       f"input: {it['input']}" if it.get("input") else "", f"does now: {it['does']}" if it.get("does") else "",
                                       f"why: {it['why']}" if it.get("why") else "", f"cost: {it['cost']}" if it.get("cost") else "",
                                       ("answer with: " + it["answer_with"]) if it.get("answer_with") and not it.get("answer") else "") if x)


def what_to_prove(server, a: dict):
    doc = prooflist.what_to_prove(_root(server), server.stage.out if server.stage else None,
                                  ref=str(a.get("ref") or ""), pr_number=a.get("pr_number"), all=a.get("all") is True)
    checks, q = doc["checks"], doc["questions"]
    smaller = _smaller_part(doc.get("could_be_smaller"), doc.get("could_be_smaller_count") or "")
    from .proofs import advice
    customer = advice.lines(doc, "customer_message")
    if customer:
        smaller = "\n".join(filter(None, [smaller, "Review customer-facing messages before publishing", *customer]))
    from . import history
    logic = doc.get("behavior_guidance") or _logic_hint(server)
    if server.stage is None and server.remote is None:
        logic = "\n".join(filter(None, [logic, QUERY_PREREQUISITE]))
    scenarios = history.regression_prompt(doc.get("regression_cases") or [])
    warning = ("The optional agent review failed. Check the configured agent with `codecop doctor` and review the diff manually."
               if doc.get("review_incomplete") else "")
    if not checks and not q["rows"]:
        ex = _expected_text(doc.get("expected"))
        return ((warning or (doc.get("said") or "Nothing to check in this change, which is fine.") + " Go on with your own review of the change.")
                + ("\nExpected values:\n" + ex if ex else "") + ("\n" + smaller if smaller else "") + ("\n" + logic if logic else "") + scenarios), doc
    conf = [it for it in checks + q["rows"] if it.get("confirmed")]
    out = ([f"Problems you confirmed and did not fix ({len(conf)}): fix each, or ask your user and record their approval to leave it.",
            *(f"- {it['id']} {it['where']}: {it['confirmed'].get('because') or it['what']}" for it in conf)] if conf else [])
    if warning:
        out.append(warning)
    c = doc["counts"]
    out.append(" · ".join(x for x in (c["line"], c["agent"]) if x) + ".")
    if checks:
        out += [f"Checks ({len(checks)}):", *(_row(it) for it in checks)]
    if q["rows"]:
        out += [f"Questions ({q['asked']} asked of {q['possible']} possible · {q['picked']}):", *(_row(it) for it in q["rows"])]
    if smaller:
        out.append(smaller)
    out += [f"{rules.OWN_WORDS}: {x.get('item')} ({x.get('where')}): {x.get('words')}" + (f" [{x['flag']}]" if x.get("flag") else "")
            for x in doc.get("own") or []]
    ex = _expected_text(doc.get("expected"))
    if ex:
        out.append("Expected values:\n" + ex)
    out.append(doc["coverage"])
    if logic:
        out.append(logic)
    if scenarios:
        out.append(scenarios.strip())
    if doc["also_worth_a_look"]:
        out += ["Also worth a look (not rows):", *(f"- {h}" for h in doc["also_worth_a_look"])]
    out.append(doc["how_to_answer"])
    return "\n".join(out), doc


def _prove_base(root) -> str:
    """`[prove] base` of codecop.toml ("" when not set or unreadable): the base what_to_prove reads the change against."""
    try:
        from .proofs import settings_of, config_of
        return str(settings_of(config_of(root)).get("base") or "")
    except Exception:       # noqa: BLE001 -- the default base, as before
        return ""


def _logic_hint(server) -> str:
    """At most one line pointing at the change's logic change (archmap/change.py) when the change is big enough to have
    one; "" otherwise, or when it cannot be read. No call graph and no model here: the line counts, the CLI describes."""
    try:
        from .archmap import change as logic_change
        from .proofs import change as CH
        root = _root(server)
        base = logic_change.merge_base(root, CH.base_ref(root, None, _prove_base(root)), None)
        n = logic_change.logic_lines(logic_change.diff(root, base, None))
        if n < logic_change.LOGIC_LINES:
            return ""
        last = logic_change.summary(json.loads((logic_change.local_dir(root) / "last.json").read_text())) \
            if (logic_change.local_dir(root) / "last.json").exists() else None
        if last and last["read"] and last["shown"] and last["entries"]:
            k = last["entries"]
            return f"Logic change: {k} entry point{'s' if k != 1 else ''} changed when last read; `codecop arch change` shows it."
        return f"Logic change: {n} changed lines of logic; `codecop arch change` shows what each entry point did before and does now."
    except Exception:       # noqa: BLE001 -- the list never fails over it
        return ""


def _smaller_part(hints, count: str = "") -> str:
    """The "Could be smaller" part after Checks and Questions: hints, no answer needed, never Required; how many were
    taken, once one was ("Could be smaller: 3 hints, 2 taken, about 31 lines removed")."""
    if not hints:
        return count + "." if count else ""
    from .kinds.smaller import change as smaller_change
    return "\n".join([f"Could be smaller ({len(hints)}; hints, no answer needed: remove or reuse and they are gone, or decline one "
                       "with the reason: prove {item, skip}):", *(f"- {h['id'] + ' ' if h.get('id') else ''}{smaller_change.line(h)}" for h in hints)]
                      + ([count + "."] if count else []))


def _expected_text(sec) -> str:
    from .proofs import expect
    return expect.text(sec or {})


def prove(server, a: dict):
    if a.get("answer") is not None and not isinstance(a.get("answer"), dict):
        raise ValueError("`answer` is a JSON object")
    row = prooflist.prove(_root(server), server.stage.out if server.stage else None, item=str(a["item"]),
                          state=str(a.get("state") or ""), file=str(a.get("file") or ""), skip=str(a.get("skip") or ""),
                          by=server.client, approved=str(a.get("approved") or ""), user_confirmed=a.get("user_confirmed") is True,
                          found=str(a.get("found") or ""), because=str(a.get("because") or ""),
                          answer=a.get("answer") if isinstance(a.get("answer"), dict) else None)
    said = (row.get("proof") or {}).get("answer") or ""
    text = _row(row) + ("\n" + str(said) if said else "")
    if server.remote is None and (a.get("file") or a.get("found") in ("fixed", "left")):
        text += ("\nWhen the developer requests a merge request, use create_pr to include local evidence "
                 "and recordings, or update_pr to refresh an existing one.")
    return text, row


# --- the older local tools, under the ten names -----------------------------------------------------------------------

def check_query(server, a: dict):
    from . import assist_mcp
    if a.get("sandbox"):
        return assist_mcp.call(server.assist, "sandbox", {"action": a["sandbox"]})
    if a.get("id") or a.get("cancel"):
        return assist_mcp.call(server.assist, "result", {k: a[k] for k in ("id", "wait_s", "cancel") if a.get(k) is not None})
    if a.get("sql") or a.get("at"):
        return assist_mcp.call(server.assist, "check_query", {k: a[k] for k in ("sql", "at", "candidates", "effort", "wait_s") if a.get(k) is not None})
    if a.get("intent") or a.get("spec") or a.get("candidates"):
        return assist_mcp.call(server.assist, "plan_query", {k: a[k] for k in ("intent", "spec", "candidates", "effort", "wait_s") if a.get(k) is not None})
    return assist_mcp.call(server.assist, "result", {})


def context(server, a: dict):
    from . import agentfacts, assist_mcp, checks, learnmcp
    st = server.stage
    files, tables, at = _list(a, "files"), _list(a, "tables"), str(a.get("at") or "")
    limit, every = int(a.get("limit") or 10), a.get("all") is True
    parts: list[tuple[str, str]] = []
    if not (files or tables or at):
        parts.append(("What to work on first", agentfacts.priorities(st, limit, "", every)))
        parts.append(("Findings of every kind", agentfacts.findings_list(st, "", "", limit, "", every)))
        parts.append(("Notes", learnmcp.read(st, {"limit": limit})))
    if at:
        parts.append((f"Statement {at}", agentfacts.statement(st, at)))
    if files:
        before = _went_wrong(learnmcp.store_of(st), files[:limit], server.root or getattr(st, "repo", None))
        if before:
            parts.append(("Keeps going wrong here", before))
        known = _known_here(server, files[:limit], st.out if st is not None else None)
        if known:
            parts.append(("Security exceptions here", known))
        keys = _keys_here(server, files[:limit])
        if keys:
            parts.append(("Cache keys here (where each one's lifetime is set)", keys))
    if files or tables:
        ex = _expected_part(server, files[:limit], tables[:limit])
        if ex:
            parts.append(("Expected", ex))
    for f in files[:limit]:
        parts.append((f"Notes about {f}", learnmcp.read(st, {"about": f, "limit": limit})))
        parts.append((f"Statements in {f}", agentfacts.statement(st, f)))
        parts.append((f"Loops in {f}", agentfacts.call_patterns(st, f)))
    for t in tables[:limit]:
        parts.append((f"Table {t}", assist_mcp.table_facts_text(server.assist, agentfacts.table(st, t), t)))
        parts.append((f"Notes about table {t}", learnmcp.read(st, {"about": f"table:{t}", "limit": limit})))
    share = max(600, _max_chars(server) // max(1, len(parts)))
    out = [f"# {title}\n{_clip(text, share)}" for title, text in parts]
    if files:
        answers = checks.load_answers(st.out)
        n = sum(1 for c in checks.for_files(checks.load(st.out), files) if checks.state_of(c, answers) == "open")
        out.append(f"Open checks on these files: {n}" + (" (read them with `inbox` {files})." if n else "."))
    cut = max(0, len(files) - limit) + max(0, len(tables) - limit)
    out.append(f"Looked at: {min(len(files), limit)} path(s), {min(len(tables), limit)} table(s) in this directory's last scan"
               + (f"; not looked at: {cut} more (pass fewer, or a larger `limit`)" if cut else "")
               + ". A file with nothing listed was not necessarily checked.")
    return "\n\n".join(out)


def _went_wrong(store, files: list, root) -> str:
    """For the files being edited: what the repository's fix history shows went wrong there before (history.py), the top
    few, and what a rule finds missing among them now. "" when nothing is known."""
    try:
        from . import history
        if store is None or not history.enabled(root):
            return ""
        return "\n".join(history.context_lines(store.entries(), [str(f) for f in files], root))
    except Exception:   # noqa: BLE001 - context never fails over a note
        return ""


def _known_here(server, files: list, out=None) -> str:
    """The security exceptions recorded for the folders being edited (exceptions.py): at most 3, confirmed first. ""
    when none, or when they cannot be read."""
    try:
        from . import exceptions
        root = server.root or (server.stage.repo if server.stage is not None else None)
        return "\n".join(exceptions.context_lines(root, [str(f) for f in files], out=out)) if root is not None else ""
    except Exception:   # noqa: BLE001 - context never fails over a note
        return ""


def _keys_here(server, files: list) -> str:
    """The key-lifetime table of the folders being edited (proofs/keylife.py): one line a key family. "" when none, or
    when it cannot be read."""
    try:
        from .proofs import keylife
        root = server.root or (server.stage.repo if server.stage is not None else None)
        return "\n".join(f"- {x}" for x in keylife.context_lines(root, [str(f) for f in files])) if root is not None else ""
    except Exception:   # noqa: BLE001 - context never fails over a table
        return ""


NO_SCAN_CONTEXT = ("No scan of this repository yet, and no CodeCop server is connected here, so there is no measured context to "
                   "read. A scan (a person runs `codecop scan`) would hold, for these files and tables: the statements with what the "
                   "sandbox measured, loops that query per item, open checks and real table sizes. You do not need it to go on: "
                   "what_to_prove and prove work without a scan.")
NO_SCAN_CONTEXT_CONNECTED = ("No scan of this repository yet, so there is no measured context here; what the console holds "
                             "for it follows at the end. You do not need a scan to go on: what_to_prove and prove work without one.")

# arguments of the server's what_to_prove / prove that only label the answer (who sent it): they pick no pushed change,
# so a call with only these runs on this checkout
LABELS_ONLY = frozenset({"agent_name"})


def _context_here(server, a: dict, connected: bool = False) -> str:
    """`context` with no scan (connected to a console or not): what this machine holds for the checkout (the notes `note` wrote, which live
    in CodeCop's state dir, with the checkout's committed notes read beside them; the sizes and proof settings stated in
    codecop.toml), said plainly. Only the files and tables that have notes are named; the fix history's learnings are
    said once, under "Keeps going wrong here"."""
    from . import learnings as L, statedir
    root = _root(server)
    files, tables, limit = _list(a, "files"), _list(a, "tables"), int(a.get("limit") or 10)
    out = [NO_SCAN_CONTEXT_CONNECTED if connected else NO_SCAN_CONTEXT]
    if not connected:
        out.append(QUERY_PREREQUISITE)
    st = L.Store(root, statedir.out_dir(root, migrate=False))
    live = [e for e in st.entries() if e["status"] != "retired" and (e.get("source") or {}).get("rule") != "history"]
    state = st.state()

    def said(about: str) -> str:
        got = sorted(L.select(live, about=about, root=st.root) if about else live, key=L._newest)
        return "\n\n".join(L.entry_text(e, state) for e in got[:limit])

    notes = []
    for f in files[:limit] or ([] if tables else [""]):
        text = said(f)
        if text:
            notes.append((f"Notes about {f}" if f else "Notes in this repository") + ":\n" + text)
    for t in tables[:limit]:
        text = said(f"table:{t}")
        if text:
            notes.append(f"Notes about table {t}:\n" + text)
    out += notes or ["No notes yet for these" + (" files or tables." if files or tables else " (none written yet).")]
    if files:
        before = _went_wrong(st, files[:limit], root)
        if before:
            out.append("Keeps going wrong here:\n" + before)
        known = _known_here(server, files[:limit])
        if known:
            out.append(known)
        keys = _keys_here(server, files[:limit])
        if keys:
            out.append("Cache keys here (where each one's lifetime is set):\n" + keys)
    ex = _expected_part(server, files[:limit], tables[:limit])
    if ex:
        out.append("Expected:\n" + ex)
    try:
        from . import statedsizes
        from .proofs import config_of, settings_of
        config = config_of(root)
        sizes = statedsizes.load(root, None, config)
        want = [t.split(".")[-1].lower() for t in tables] or sorted(sizes)[:limit]
        got = [f"{t}: {sizes[t][0]:,} rows ({sizes[t][1]})" for t in want if t in sizes]
        if got:
            out.append("Table sizes stated for this repository: " + "; ".join(got) + ".")
        req = settings_of(config).get("required") or []
        stated = "required" in ((config or {}).get("prove") or {})
        out.append("Required answers here: " + (", ".join(rules.REQUIRED_LABELS.get(k, k) for k in req) if req else "none")
                   + (" ([prove] required in codecop.toml)." if stated else " (CodeCop's default: no codecop.toml sets [prove] required)."))
    except Exception:   # noqa: BLE001 - settings that cannot be read are left out
        pass
    # agents called what_to_prove once, after everything was built: say when, where they read first
    out.append(NEXT_STEP)
    return _clip("\n\n".join(out), _max_chars(server))


NEXT_STEP = ("Next: call what_to_prove as soon as the first new query, endpoint, loop or screen exists, not at the end. CodeCop "
             "runs a new query at three sizes itself and names what to ask your user; a problem it finds is cheaper to fix before "
             "the rest is built on it.")


def _inbox_here(server, a: dict) -> str:
    return ("Inbox: nothing waiting (no scan of this repository yet, and not connected to a CodeCop server, so there are no "
            "checks or replies to read). what_to_prove and prove work without either.")


def inbox(server, a: dict):
    from . import checks, learnmcp
    st = server.stage
    out = ["# Checks", checks.listing(st.out, _list(a, "files") or None, "answer", a.get("limit") or 5, bool(a.get("all")))]
    qs = learnmcp.read(st, {"questions": True})
    if not qs.startswith("No "):
        out += ["", "# Questions", qs]
    return "\n".join(out)


def _hosted_inbox(server, a: dict) -> str:
    """The server's inbox under the local one, when signed in; one line saying why not otherwise."""
    if server.remote is None:
        return ""
    if _why_not_hosted(server, "inbox"):
        return "\n\nThe server's inbox (review results, replies to reports) was not read: " + _why_not_hosted(server, "inbox")
    res = server.remote.call("inbox", {k: a[k] for k in ("files", "limit") if a.get(k) is not None}, server.client)
    text = "\n".join(c.get("text", "") for c in res.get("content") or [] if isinstance(c, dict))
    return "\n\n# On the CodeCop server\n" + "\n".join(ln for ln in text.splitlines() if not ln.startswith("Inbox: "))


def answer(server, a: dict):
    from . import checks
    return checks.mcp_call(server.stage, "check_answer", a, server.client)


def note(server, a: dict):
    from . import learnmcp
    return learnmcp.write(server.stage, a, server.client)


def _note_here(server, a: dict):
    """`note` with no scan and no server: CodeCop's store in its state dir for this repository (outside the checkout)."""
    import types
    from . import learnings as L, learnmcp, statedir
    root = _root(server)
    return learnmcp.write(types.SimpleNamespace(learnings=L.Store(root, statedir.out_dir(root, migrate=False))), a, server.client)


# `context` reads a change's new reads (items.discover) only up to this many changed files
CONTEXT_READS_MAX = 300


def _expected_part(server, files: list, tables: list) -> str:
    """The Expected part of `context`: the expected values recorded for these files and tables, and what the change adds
    that has none (at most 3, each with what to ask your user). "" when there is nothing to say."""
    try:
        from .proofs import expect, change as CH, settings_of, config_of
        root = _root(server)
        entries = expect.entries_with_console(root, server.stage.out if server.stage is not None else None)
        try:
            config = config_of(root)
            st = settings_of(config)
            ch = CH.read(root, None, None, st["base"], scratch=st["scratch_globs"])
        except Exception:   # noqa: BLE001 - no change to read (not a git checkout): only what is recorded
            ch, config, st = None, {}, {}
        items, wide = None, ""
        if ch is not None and len(ch.get("files") or []) > CONTEXT_READS_MAX:
            # a change this wide is mostly a base that is not the one the agent branched from (a stale origin/main):
            # reading every file's reads took 20 minutes of a real run's first `context`; the regex part still runs
            wide = (f"The change against {ch.get('base_ref') or 'the base'} holds {len(ch['files']):,} changed files, so its new "
                    f"reads were not read here (over {CONTEXT_READS_MAX}). If you changed fewer, the base is not the one you "
                    "branched from: set `base` under [prove] in codecop.toml.")
        elif ch is not None and ch.get("files"):
            try:        # the change's new reads, with what grows (no questions, nothing recorded): a new query needs one too
                from .proofs import items as IT, limits as LM, reach
                with reach.graphs_scope():
                    found = IT.discover(root, ch, st, config)
                LM.specs(root, found, found["items"], st, config, entries)
                items = found["items"]
            except Exception:   # noqa: BLE001 - the tables, routes and jobs are still named
                items = None
        sec = expect.section(root, ch, entries, files or None, items, config)
        if ch is not None and ch.get("files") and not wide:
            sec = expect.with_runs(sec, expect.cached_runs(root, ch), entries)
        if tables:
            sec["recorded"] = list(dict.fromkeys(sec["recorded"] + expect.note_lines(expect.recorded(entries, None, tables))))
        return "\n".join(x for x in (expect.text(sec), wide) if x)
    except Exception:   # noqa: BLE001 - context never fails over expected values
        return ""


def scan(server, a: dict):
    from . import agentfacts
    from .kinds import smaller
    st, limit = server.stage, int(a.get("limit") or 15)
    return "\n\n".join([
        "# Proven by the last local scan\n" + _clip(agentfacts.findings_list(st, "", "fixed", limit, "", a.get("all") is True), _max_chars(server) // 2),
        "# Not asked or judged yet\n" + _clip(agentfacts.not_asked(st, limit), _max_chars(server) // 3),
        f"# {smaller.TITLE}\n" + _clip(smaller.agent_text(st.out if st is not None else None, limit), _max_chars(server) // 3),
        "A local scan is started by a person in a shell (`codecop scan`, with the budget they choose), never from here. "
        "The server's scan: scan {where: \"hosted\"}."])


LOCAL = {"what_to_prove": what_to_prove, "prove": prove, "check_query": check_query, "context": context, "inbox": inbox,
         "answer": answer, "note": note, "scan": scan}
