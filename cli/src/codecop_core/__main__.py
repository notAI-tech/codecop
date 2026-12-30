"""Command-line entry point."""
import argparse
import json
import shlex
import shutil
import sys
from sqlite3 import Error as DatabaseError
from subprocess import CalledProcessError

from . import __version__, home, signin, surface
from .contracts import CHECKS, SHOWN, Checks


def _main(argv):
    if argv and argv[0] == "hook":
        from . import hooks
        return hooks.main(argv[1:])
    if argv and argv[0] == "sync":
        from . import sync
        return sync.main(argv[1:])
    parser = argparse.ArgumentParser(prog="codecop", description="Show review status for this checkout.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("version", help="Show the installed version")
    commands.add_parser("hook", help="Handle stop or pr-guard")
    commands.add_parser("sync", help="Connect, disconnect, share, status or now")
    commands.add_parser("view", help="Open this project's pages on this machine (nothing is sent anywhere)")
    mcp = commands.add_parser("mcp", help="Serve MCP over stdio")
    mcp.add_argument("--print-config", action="store_true", help="Print Claude Code and Cursor JSON plus Codex setup instructions")
    login = commands.add_parser("login", help="Sign in to the console")
    login.add_argument("--finish", action="store_true", help="Complete an approved sign-in")
    login.add_argument("--server")
    commands.add_parser("logout", help="Remove saved sign-in").add_argument("--server")
    commands.add_parser("whoami", help="Verify your console account and show this checkout's sync settings")
    commands.add_parser("link", help="Link another checkout of this project").add_argument("path")
    commands.add_parser("unlink", help="Unlink a checkout").add_argument("path")
    checks = commands.add_parser("checks", help="Show or switch off the kinds of check, and CodeCop's two lines, for this project")
    for switch in ("off", "on"):
        checks.add_argument("--" + switch, action="append", metavar="KIND", choices=[*CHECKS, *SHOWN], help=f"Switch a kind {switch}")
    skills = commands.add_parser("skill", help="Install or show agent instructions").add_subparsers(dest="action", required=True)
    install = skills.add_parser("install")
    install.add_argument("--project", action="store_true", help="Install into this project instead of your home")
    for cmd in (install, skills.add_parser("show")):
        cmd.add_argument("--agents-md", action="store_true", help="Include the marked AGENTS.md section")
    summaries = {"review": "List places and questions to check", "note": "Record answers and evidence",
                 "context": "Recall project lessons, facts, earlier work and known problems", "search": "Find code by name or plain words", "preview_pr": "Preview a pull request locally",
                 "publish_pr": "Publish a saved preview by ID"}
    for name, spec in surface.TOOLS.items():
        cmd = commands.add_parser(name.replace("_", "-"), help=summaries[name])
        schema = spec["inputSchema"]
        for key, prop in schema["properties"].items():
            options = {"required": key in schema["required"], "default": argparse.SUPPRESS}
            if key == "checkout":
                options.update(required=False, default=".")
            elif prop.get("type") == "boolean":
                options["action"] = "store_true"
            elif name == "note" and key in ("answers", "findings", "not_checked", "steps", "learnings", "facts", "changes", "screens", "link",
                                              "decisions", "assumptions", "connects", "descriptions", "skipped", "second_look_unavailable", "look_here", "demo"):
                options["type"] = lambda v: json.loads(v) if v.lstrip().startswith(("{", "[")) else v
            elif prop.get("type") == "integer":
                options["type"] = int
            help_text = prop.get("description")
            cmd.add_argument("--" + key.replace("_", "-"), help=help_text, **options)
    args = parser.parse_args(argv)
    if args.command is None:
        home.status(home.open(home.checkout()))
    elif args.command == "version":
        print(__version__)
    elif args.command == "view":
        from . import view
        return view.main(home.checkout())
    elif args.command == "mcp":
        if args.print_config:
            server = dict(type="stdio", command=shutil.which("codecop") or "codecop", args=["mcp"])
            print(json.dumps({"mcpServers": {"codecop": server}}, indent=2))
            command = shlex.quote(server["command"])
            print(f"Claude Code and Cursor use the JSON on stdout.\n"
                  f"claude mcp add codecop -- {command} mcp\n"
                  f"codex mcp add codecop -- {command} mcp", file=sys.stderr)
        else:
            surface.serve()
    elif args.command == "skill":
        from .install import skill
        skill(args)
    elif args.command == "whoami":
        return signin.whoami()
    elif args.command in ("login", "logout"):
        signin.account(args)
    elif args.command in ("link", "unlink"):
        return _link(args)
    elif args.command == "checks":
        rt = home.open(home.checkout())
        checks, labels = rt.store.checks(), {**CHECKS, **SHOWN}
        off = (set(checks.off) | set(args.off or ())) - set(args.on or ())
        if args.off or args.on:  # --on security also hands the look again to an agent that declined it
            checks = Checks(tuple(k for k in labels if k in off), () if "security" in (args.on or ()) else checks.agents)
            rt.store.save_checks(checks)
        if gone := [name for name, state in checks.declines().items() if state == "off"]:
            labels["security"] += f" (not handed to {', '.join(gone)}, which declined it twice; --on security restores it)"
        print(*(f"{k:12} {'off' if k in off else 'on ':3}  {label}" for k, label in labels.items()), sep="\n")
    else:
        args.checkout = str(home.checkout(args.checkout))
        from . import notes
        notes.CLIENT = "codecop cli " + __version__
        values = vars(args)
        text, failed = surface.call(values.pop("command").replace("-", "_"), values)
        print(text)
        return int(failed)
    return 0


def _link(args):
    from . import repos
    rt = home.open(home.checkout())
    if args.command == "unlink":
        print(message := repos.unlink(rt.store.project, args.path))
        return int(message != "Unlinked.")
    lines, names = repos.link(rt.store.project, rt.root, args.path)
    print(*lines, sep="\n")
    return int(lines[0].startswith("Not linked"))


def main(argv=None):
    try:
        return _main(sys.argv[1:] if argv is None else argv)
    except signin.ConsoleError as exc:
        print(exc, file=sys.stderr)
    except ValueError as exc:
        print(exc if str(exc).startswith("Not a Git checkout.") else "Check your CodeCop settings.", file=sys.stderr)
    except (OSError, DatabaseError, CalledProcessError, KeyError, TypeError, AttributeError):
        print("Check the checkout, console settings and local file permissions.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
