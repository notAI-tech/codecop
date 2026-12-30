"""Recognise literal GitHub PR writes without executing or expanding the shell input."""
import json
import re
import shlex
from pathlib import Path
from urllib.parse import urlsplit

SHELLS = {"Bash", "shell", "shell_command", "exec_command"}
GITHUB = re.compile(r"mcp__(?:[A-Za-z0-9_-]*github[A-Za-z0-9_-]*__|codex_apps__github_)(create_pull_request|update_pull_request|edit_pull_request)")


def _api(args, curl):
    method, endpoint, data = "", "", []
    fields = (("-d", "--data", "--data-raw", "--data-binary", "--json", "-F", "--form") if curl
              else ("-f", "-F", "--field", "--raw-field", "--input"))
    it = iter(args)
    for arg in it:
        if not curl and arg in ("--help", "-h"):
            return False
        if curl:
            arg = re.sub(r"^-[sSLkf]+(?=[XdFH])", "-", arg)
        if arg in ("-X", "--method", "--request"):
            method = next(it, "")
        elif arg.startswith(("-X", "--method=", "--request=")):
            method = arg.removeprefix("-X").removeprefix("--method=").removeprefix("--request=")
        elif arg in ("-H", "--header", "--jq", "-q", "--hostname", "-o", "--output", "-u", "--user"):
            next(it, None)
        elif arg in fields:
            data.append(next(it, ""))
        elif field := next((flag for flag in fields if arg.startswith(flag + "=" if flag.startswith("--") else flag)), None):
            data.append(arg[len(field):].removeprefix("="))
        elif curl and arg in ("-G", "--get", "-I", "--head"):
            return False
        elif not arg.startswith("-") or arg.startswith("--url="):
            endpoint = arg.removeprefix("--url=")
    if curl and not endpoint.startswith(("https://api.github.com/", "http://api.github.com/")):
        return False
    try:
        path = urlsplit(endpoint).path.strip("/")
    except ValueError:
        return False
    method = method.upper() or ("POST" if data else "GET")
    if path == "graphql":
        if method == "POST" and any(re.search(r"\b(?:create|update)PullRequest\s*\(", d) for d in data):
            return "write"
        return False
    pulls = r"repos/[^/]+/[^/]+/pulls"
    if method == "POST" and re.fullmatch(pulls, path):
        for field in data:
            if not curl and field == "draft=true":
                return "draft"
            if curl and field.lstrip().startswith("{"):
                try:
                    if json.loads(field).get("draft") is True:
                        return "draft"
                except ValueError:
                    pass
        return "write"
    if method == "PATCH" and re.fullmatch(pulls + r"/[0-9]+", path):
        return "write"


def _writes(argv):
    if argv[0] == "curl":
        return _api(argv[1:], True)
    if argv[0] != "gh":
        return False
    args = argv[1:]
    while args and args[0].startswith(("-R", "--repo", "--hostname")):
        args = args[2 if args[0] in ("-R", "--repo", "--hostname") else 1:]
    if args[:1] == ["api"]:
        return _api(args[1:], False)
    if args[:1] != ["pr"]:
        return False
    args = args[1:]
    while args and args[0].startswith(("-R", "--repo")):
        args = args[2 if args[0] in ("-R", "--repo") else 1:]
    if not args or args[0] not in ("create", "edit", "ready"):
        return False
    draft = undo = False
    it = iter(args[1:])
    for arg in it:
        if arg in ("--help", "-h", "--dry-run"):
            return False
        if arg in ("--draft", "-d", "--draft=true", "-d=true", "--draft=false", "-d=false"):
            draft = not arg.endswith("=false")
        if arg == "--undo":
            undo = True
        if arg in ("--body", "-b", "--title", "-t", "--body-file", "-F", "--head", "-H", "--base", "-B",
                   "--repo", "-R", "--label", "-l", "--assignee", "-a", "--reviewer", "-r", "--project", "-p",
                   "--milestone", "-m", "--template", "-T", "--recover"):
            next(it, None)
    if args[0] == "ready":
        return False if undo else "ready"
    return "draft" if args[0] == "create" and draft else "write"


def _word(node):
    raw = node.text.decode()
    try:
        parts = shlex.split(raw)
        return parts[0] if len(parts) == 1 else raw
    except ValueError:
        return raw


def _commands(node, cwd):
    # Only visit executable syntax. Separators in strings, comments and here-doc text are data.
    initial = cwd
    if node.type == "command":
        name = node.child_by_field_name("name")
        if name is None or (node.next_named_sibling and node.next_named_sibling.type == "ERROR"):
            return cwd
        args = [_word(name), *map(_word, node.children_by_field_name("argument"))]
        while args and (Path(args[0]).name in ("command", "env", "exec") or re.match(r"^[a-zA-Z_]\w*=", args[0])):
            args.pop(0)
            if args[:1] == ["--"]:
                args.pop(0)
        if args:
            args[0] = Path(args[0]).name
            if args[0] == "cd" and len(args) > 1 and not any(c in args[-1] for c in "$*?`"):
                directory = args[-1]
                if directory == "~" or directory.startswith("~/"):
                    directory = str(Path(directory).expanduser())
                cwd = cwd / directory
            elif args[0] in ("sh", "bash", "zsh") and len(args) >= 3 and re.fullmatch("-[a-z]*c", args[1]):
                yield from _shell(args[2], cwd)
            elif action := _writes(args):
                yield cwd, action
    for child in node.named_children:
        if child.named_child_count:
            cwd = yield from _commands(child, initial if node.type == "pipeline" else cwd)
    return initial if node.type in ("subshell", "command_substitution", "process_substitution", "pipeline") else cwd


def _shell(command, cwd):
    from tree_sitter import Language, Parser
    import tree_sitter_bash

    tree = Parser(Language(tree_sitter_bash.language())).parse(command.encode())
    yield from _commands(tree.root_node, cwd)


def targets(hook, root):
    tool, payload = hook.get("tool_name", ""), hook.get("tool_input")
    if not isinstance(payload, dict):
        return
    cwd = Path(hook.get("cwd") or root)
    if GITHUB.fullmatch(tool):
        if tool.endswith("_create_pull_request"):
            yield cwd, "draft" if payload.get("draft") is True else "write"
        elif "body" in payload or "title" in payload:
            yield cwd, "write"
    elif tool in SHELLS:
        command = payload.get("command", payload.get("cmd"))
        if isinstance(command, str):
            yield from _shell(command, cwd / (payload.get("workdir") or ""))
