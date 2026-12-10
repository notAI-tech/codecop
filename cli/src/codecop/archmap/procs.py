"""Process starts as entry points (parsed, no model).

A container or service start command runs code no route, command decorator or workflow registration reaches. Read:
a Dockerfile's last `ENTRYPOINT` / `CMD` (with `COPY` destinations and `go build -o` / `cargo build --bin` outputs to
find the file or binary they name), compose `entrypoint:` / `command:`, Kubernetes `command:` / `args:`, a Procfile,
`[project.scripts]` / `[tool.poetry.scripts]` and `package.json` `scripts.start`. A shell script they run is followed
(also `exec`, `( .. ) &` background loops, `sh -c ".."`): each line that starts `python x.py`, `python -m mod`,
`uvicorn mod:app` (gunicorn, hypercorn), `node x.js`, `go run ./x`, or a binary built from one of the repository's
cargo or Go main packages is a start. When the start sits under `if` / `case` arms of the script, the variable NAMES
tested there are kept as its condition (never a value; a local flag set from an environment variable names that
variable). Environment files are never read and `ENV` / `environment:` / `env:` values are never kept.

Each start points at a function of the inventory's call graph: a Python file's module code (its `__main__` guard runs
there) or the console script's function, a Rust or Go `main`. An entry point the inventory already has there (a
`__main__` script read as a command, a `main` read as start-up) becomes kind `process`, with the start lines as its
trigger; otherwise a `process` entry point is added to the graph so tie.py ties the code it reaches.
"""

from __future__ import annotations

import os
import re
import shlex

from . import base
from .model import Map, at

LAUNCH_WRAPPERS = {"exec", "tini", "dumb-init", "nohup", "env", "gosu", "su-exec", "nice", "stdbuf", "setsid", "chpst",
                   "time", "--", "uv", "poetry", "pipenv", "pdm", "hatch", "run", "doppler", "opentelemetry-instrument",
                   "ddtrace-run", "newrelic-admin", "run-program"}
WRAPPER_TAKES = {"gosu": 1, "su-exec": 1, "timeout": 1, "chpst": 0}
PY = re.compile(r"^python(?:\d(?:\.\d+)?)?$")
SERVERS = {"uvicorn", "gunicorn", "hypercorn", "daphne", "granian"}
NODE = {"node", "ts-node", "tsx", "bun", "nodemon"}
SHELLS = {"sh", "bash", "zsh", "dash", "ash"}
NOT_A_START = {"echo", "printf", "export", "set", "cd", "[", "[[", "test", "sleep", "mkdir", "chmod", "chown", "cp", "mv",
               "rm", "ln", "cat", "wait", "trap", "kill", "true", "false", ":", "exit", "return", "local", "read", "shift",
               "source", ".", "unset", "touch", "printenv", "if", "then", "else", "elif", "fi", "for", "while", "until",
               "do", "done", "case", "esac", "function", "curl", "wget", "pip", "apt-get", "npm", "yarn", "pnpm", "grep",
               "sed", "awk", "tee", "date", "id", "whoami", "ls", "find", "tar", "gzip", "openssl", "envsubst", "ulimit"}
SKIP_PARTS = {"envs", "data", "node_modules", "vendor", "target", "dist", "build", ".git"}
VAR = re.compile(r"\$\{?([A-Za-z_]\w*)")
YAML_KEY = re.compile(r"^(\s*(?:-\s+)?)(command|entrypoint|args)\s*:\s*(.*)$")


def _skip(path: str) -> bool:
    parts = path.split("/")
    base_ = parts[-1].lower()
    return bool(SKIP_PARTS & set(parts[:-1])) or base_.endswith((".pem", ".key", ".env")) or base_.startswith(".env") \
        or "secret" in base_ or "credential" in base_


def _join(*parts: str) -> str:
    """A repository-relative path ("" for the root); a leading `/` is dropped."""
    p = os.path.normpath(os.path.join(*[x for x in parts if x])) if any(parts) else ""
    return "" if p in (".", "/") else p.lstrip("/")


class Index:
    """The repository's files, binaries its builds name, and where a container path came from."""

    def __init__(self, src: base.Source):
        self.src = src
        self.files = [f for f in src.files if not _skip(f)]
        self.fileset = set(self.files)
        self.by_base: dict[str, list[str]] = {}
        self.dirs = {""}
        for f in self.files:
            self.by_base.setdefault(os.path.basename(f), []).append(f)
            d = os.path.dirname(f)
            while d and d not in self.dirs:
                self.dirs.add(d)
                d = os.path.dirname(d)
        self.bins: dict[str, list[str]] = {}         # binary name -> its main source file(s)
        self.copies: dict[str, list[tuple[str, str]]] = {}      # container path -> [(Dockerfile, source path)]
        self._cargo()
        self._go()

    def text(self, f: str) -> str:
        return "\n".join(self.src.lines(f))

    def _cargo(self) -> None:
        for f in self.files:
            if os.path.basename(f) != "Cargo.toml":
                continue
            d = os.path.dirname(f)
            sect, name, path = "", "", ""
            pkg = ""
            for line in self.src.lines(f) + ["[end]"]:
                s = line.strip()
                if s.startswith("["):
                    if sect == "[[bin]]" and name:
                        self._bin(name, _join(d, path) if path else _join(d, "src/bin", name + ".rs"))
                    sect, name, path = s, "", ""
                    continue
                kv = re.match(r"""(name|path)\s*=\s*["']([^"']+)["']""", s)
                if kv and sect in ("[package]", "[[bin]]"):
                    if kv.group(1) == "name":
                        name = kv.group(2)
                        if sect == "[package]":
                            pkg = name
                    else:
                        path = kv.group(2)
            if pkg and _join(d, "src/main.rs") in self.fileset:
                self._bin(pkg, _join(d, "src/main.rs"))

    def _go(self) -> None:
        mod = ""
        for f in self.files:
            if os.path.basename(f) == "go.mod":
                mm = re.search(r"(?m)^module\s+(\S+)", self.text(f))
                if mm:
                    mod = mm.group(1).rstrip("/").split("/")[-1]
        for f in self.files:
            if f.endswith(".go") and not f.endswith("_test.go"):
                t = self.text(f)
                if re.search(r"(?m)^package\s+main\b", t) and re.search(r"(?m)^func\s+main\s*\(", t):
                    d = os.path.dirname(f)
                    self._bin(os.path.basename(d) if d else mod, f)

    def _bin(self, name: str, main: str) -> None:
        if main in self.fileset and name:
            self.bins.setdefault(name, [])
            if main not in self.bins[name]:
                self.bins[name].append(main)

    def nearest(self, cands: list[str], near: str) -> str:
        """The candidate whose directory shares the longest prefix with `near`'s; "" on a tie."""
        if len(cands) == 1:
            return cands[0]
        here = os.path.dirname(near).split("/")

        def score(c: str) -> int:
            n = 0
            for a, b in zip(os.path.dirname(c).split("/"), here):
                if a != b:
                    break
                n += 1
            return n
        ranked = sorted(cands, key=lambda c: (-score(c), len(c)))
        return ranked[0] if score(ranked[0]) > (score(ranked[1]) if len(ranked) > 1 else -1) else ""

    def isdir(self, p: str) -> bool:
        return _join(p) in self.dirs

    def path(self, p: str, near: str, cwd: str = "", depth: int = 0, need: int = 1) -> str:
        """A path a start command names, as a repository file: relative to the starting file or its working
        directory, a Dockerfile `COPY` destination, else the nearest file with the longest matching tail."""
        p = re.sub(r"^\$\{?\w+\}?/", "", p.strip("'\""))
        if not p or "$" in p or p.startswith("-"):
            return ""
        d = os.path.dirname(near)
        cp = os.path.normpath(p if p.startswith("/") or not cwd else "/" + _join(cwd, p))
        if depth < 4 and cp.startswith("/"):        # a container path: where a COPY put it
            for key in sorted((k for k in self.copies if cp == k or cp.startswith(k.rstrip("/") + "/")), key=len, reverse=True):
                for df, srcp in sorted(self.copies[key], key=lambda c: c[0] != near):     # the starting file's own first
                    rest = cp[len(key):].lstrip("/")
                    f = self.path(_join(srcp, rest) if rest else srcp, df, "", depth + 1) if srcp != cp else ""
                    if f:
                        return f
        if not p.startswith("/"):
            for c in (_join(d, p), _join(p)):
                if c in self.fileset:
                    return c
        tail = [x for x in cp.split("/") if x not in ("", ".", "..")]
        for i in range(len(tail) - max(need, 1) + 1):     # `need`: the last parts that must match (a module's dotted path)
            t = "/".join(tail[i:])
            cands = [f for f in self.by_base.get(tail[-1], []) if f == t or f.endswith("/" + t)]
            if cands:
                return self.nearest(cands, near)
        return ""

    def module(self, mod: str, near: str) -> str:
        rel = mod.replace(".", "/")
        for c in (rel + ".py", rel + "/__main__.py", rel + "/__init__.py"):
            f = self.path(c, near, need=c.count("/") + 1)
            if f:
                return f
        return ""


def _tokens(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, comments=True)
    except ValueError:
        return cmd.split()


def _exec_form(v: str) -> list[str] | None:
    v = v.strip()
    if v.startswith("["):
        items = re.findall(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'', v)
        return [a or b for a, b in items]
    return None


class Reader:
    def __init__(self, src: base.Source):
        self.ix = Index(src)
        self.starts: list[dict] = []

    # -- configs ----------------------------------------------------------------------------------------------------
    def run(self) -> list[dict]:
        for f in self.ix.files:
            b = os.path.basename(f)
            low = b.lower()
            if (low == "dockerfile" or low.startswith("dockerfile.") or low.endswith(".dockerfile") or low.startswith("dockerfile_")) \
                    and not low.endswith((".dockerignore", ".md")):
                self.dockerfile(f)
        for f in self.ix.files:
            low = os.path.basename(f).lower()
            if low.endswith((".yml", ".yaml")):
                t = self.ix.text(f)
                if re.search(r"(?m)^\s*(services|containers|initContainers)\s*:", t):
                    self.yaml(f, t)
            elif low == "procfile":
                for i, line in enumerate(self.ix.src.lines(f), 1):
                    mm = re.match(r"^([\w.-]+)\s*:\s*(.+)$", line)
                    if mm:
                        self.command(_tokens(mm.group(2)), f, i, [], "", "")
            elif low == "pyproject.toml":
                self.pyproject(f)
            elif low == "package.json":
                self.package(f)
        return self.starts

    def dockerfile(self, f: str) -> None:
        lines = self.ix.src.lines(f)
        joined: list[tuple[int, str]] = []
        buf, first = "", 0
        for i, line in enumerate(lines, 1):
            s = line.rstrip()
            if not buf and (not s.strip() or s.lstrip().startswith("#")):
                continue
            if not buf:
                first = i
            if s.endswith("\\"):
                buf += s[:-1] + " "
                continue
            joined.append((first, buf + s))
            buf = ""
        entry = cmd = None
        cwd = ""
        for i, s in joined:
            mm = re.match(r"^\s*([A-Za-z]+)\s+(.*)$", s)
            if not mm:
                continue
            op, rest = mm.group(1).upper(), mm.group(2).strip()
            if op == "FROM":
                entry = cmd = None           # a later stage: its own start
                cwd = ""
            elif op == "WORKDIR":
                cwd = rest.strip("\"'") if rest.startswith("/") else _join(cwd, rest)
            elif op in ("COPY", "ADD"):
                other = "--from=" in rest        # a path of another stage: resolved through that stage's copies
                parts = [p for p in (_exec_form(rest) or _tokens(rest)) if not p.startswith("--")]
                if len(parts) >= 2:
                    dest = parts[-1]
                    dest_abs = "/" + _join(dest if dest.startswith("/") else _join(cwd, dest))
                    for srcp in parts[:-1]:
                        whole = other or self.ix.isdir(_join(os.path.dirname(f), srcp)) or self.ix.isdir(srcp)
                        key = dest_abs if whole or not (dest.endswith("/") or len(parts) > 2) else \
                            "/" + _join(dest_abs, os.path.basename(srcp))
                        self.ix.copies.setdefault(key, []).append((f, srcp))
            elif op == "RUN":
                for b in re.finditer(r"\bgo\s+build\b[^&;|]*?-o\s+(\S+)[^&;|]*?\s(\.|\.{0,2}/?[\w./-]+)\s*(?:$|&&|;|\|)", rest):
                    d = self.ix.path(b.group(2).rstrip("/") + "/main.go", f, cwd)
                    if d:
                        self.ix._bin(os.path.basename(b.group(1).strip("'\"")), d)
            elif op == "ENTRYPOINT":
                entry = (i, _exec_form(rest) if _exec_form(rest) is not None else ["sh", "-c", rest])
            elif op == "CMD":
                cmd = (i, _exec_form(rest) if _exec_form(rest) is not None else ["sh", "-c", rest])
        toks = (entry[1] if entry else []) + (cmd[1] if cmd else [])
        line = (cmd or entry)[0] if (cmd or entry) else 0
        if toks and line:
            self.command(toks, f, line, [], "", cwd)

    def yaml(self, f: str, t: str) -> None:
        """compose `entrypoint:` / `command:` and Kubernetes `command:` / `args:`: the keys of one service or container
        (same indent, no shallower line between) make one start."""
        lines = t.split("\n")
        groups: list[list] = []         # [indent, first line, {key: tokens}]
        i = 0
        while i < len(lines):
            line = lines[i]
            mm = YAML_KEY.match(line)
            if not mm:
                s = line.strip()
                if s and not s.startswith("#") and groups and groups[-1][0] >= 0 and len(line) - len(line.lstrip()) < groups[-1][0]:
                    groups.append([-1, 0, {}])      # left the service or container
                i += 1
                continue
            ind, key, val = mm.start(2), mm.group(2), mm.group(3).strip()
            first = i + 1
            i += 1
            if val and not val.startswith(("|", ">")):
                ef = _exec_form(val)
                toks = ef if ef is not None else _tokens(val) if key == "args" else ["sh", "-c", val.strip("'\"")]
            else:
                block = []
                while i < len(lines):
                    s, k = lines[i].strip(), len(lines[i]) - len(lines[i].lstrip())
                    if s and not (k > ind or (k == ind and s.startswith("- ") and not re.match(r"^-\s+[\w-]+\s*:", s))):
                        break
                    if s.startswith("- ") and not val:
                        block.append(s[2:].strip().strip("'\""))
                    elif s and val:
                        block.append(s)
                    i += 1
                toks = block if not val else ["sh", "-c", "\n".join(block)]
            if groups and groups[-1][0] == ind and key not in groups[-1][2]:
                groups[-1][2][key] = toks
            else:
                groups.append([ind, first, {key: toks}])
        for ind, line, keys in groups:
            if ind < 0 or not keys:
                continue
            toks = (keys.get("entrypoint") or []) + (keys.get("command") or []) + (keys.get("args") or [])
            if toks and not any("{{" in x for x in toks[:1]):
                self.command([x for x in toks if "{{" not in x], f, line, [], "", "")

    def pyproject(self, f: str) -> None:
        sect = ""
        for i, line in enumerate(self.ix.src.lines(f), 1):
            s = line.strip()
            if s.startswith("["):
                sect = s
                continue
            if sect in ("[project.scripts]", "[tool.poetry.scripts]", "[project.gui-scripts]"):
                mm = re.match(r"""^["']?([\w.-]+)["']?\s*=\s*["']([\w.]+)(?::([\w.]+))?["']""", s)
                if mm:
                    target = self.ix.module(mm.group(2), f)
                    if target:
                        self.add(f, i, [], "", "python", target, (mm.group(3) or "").split(".")[-1], mm.group(1))

    def package(self, f: str) -> None:
        lines = self.ix.src.lines(f)
        for i, line in enumerate(lines, 1):
            mm = re.match(r'^\s*"start"\s*:\s*"([^"]+)"', line)
            if mm and any('"scripts"' in x for x in lines[max(0, i - 30):i]):
                self.command(_tokens(mm.group(1)), f, i, [], "", "")

    # -- commands ---------------------------------------------------------------------------------------------------
    def command(self, toks: list[str], f: str, line: int, chain: list[dict], when: str, cwd: str, depth: int = 0) -> None:
        toks = list(toks)
        while toks:
            t0 = os.path.basename(toks[0])
            if re.fullmatch(r"[A-Za-z_]\w*=.*", toks[0]):
                toks.pop(0)
            elif t0 in LAUNCH_WRAPPERS or (toks[0].startswith("-") and t0 not in ("-c",)):
                toks.pop(0)
                for _ in range(WRAPPER_TAKES.get(t0, 0)):
                    if toks:
                        toks.pop(0)
            elif t0 == "timeout":
                toks = toks[1:]
                while toks and (toks[0].startswith("-") or re.fullmatch(r"[\d.]+[smhd]?", toks[0])):
                    toks.pop(0)
            else:
                break
        if not toks or depth > 4:
            return
        prog = os.path.basename(toks[0])
        args = toks[1:]
        here = {"at": at(f, line)}
        if prog in SHELLS:
            if "-c" in args:
                body = args[args.index("-c") + 1] if args.index("-c") + 1 < len(args) else ""
                self.script_text(body, f, line, chain, when, cwd, depth + 1, inline=True)
                return
            files = [a for a in args if not a.startswith("-")]
            if files:
                sf = self.ix.path(files[0], f, cwd)
                if sf:
                    self.script(sf, chain + [here], when, depth + 1, files[1:])
            return
        if PY.match(prog):
            if "-m" in args:
                k = args.index("-m")
                mod = args[k + 1] if k + 1 < len(args) else ""
                if mod in SERVERS:          # `python -m uvicorn app:app`
                    self.command([mod] + args[k + 2:], f, line, chain, when, cwd, depth)
                    return
                target = self.ix.module(mod, f) if mod else ""
                if target:
                    self.add(f, line, chain, when, "python", target, "", f"python -m {mod}")
                return
            if "-c" in args:
                code = args[args.index("-c") + 1] if args.index("-c") + 1 < len(args) else ""
                mm = re.search(r"""run_module\(\s*['"]([\w.]+)['"]""", code)
                target = self.ix.module(mm.group(1), f) if mm else ""
                if target:
                    self.add(f, line, chain, when, "python", target, "", f"python -m {mm.group(1)}")
                return
            files = [a for a in args if not a.startswith("-")]
            target = self.ix.path(files[0], f, cwd) if files else ""
            if target.endswith(".py"):
                self.add(f, line, chain, when, "python", target, "", f"python {os.path.basename(target)}")
            return
        if prog in SERVERS:
            app = next((a for a in args if re.fullmatch(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.()]*", a)), "")
            if app:
                mod, _, attr = app.partition(":")
                target = self.ix.module(mod, f)
                if target:
                    self.add(f, line, chain, when, "python", target, "", f"{prog} {app}")
            return
        if prog in NODE:
            files = [a for a in args if not a.startswith("-")]
            target = self.ix.path(files[0], f, cwd) if files else ""
            if target and target.endswith((".js", ".ts", ".mjs", ".cjs")):
                self.add(f, line, chain, when, "typescript", target, "", f"{prog} {os.path.basename(target)}")
            return
        if prog == "go" and args[:1] == ["run"]:
            pkg = next((a for a in args[1:] if not a.startswith("-")), "")
            target = self.ix.path(pkg, f, cwd) if pkg.endswith(".go") else self.ix.path(pkg.rstrip("/") + "/main.go", f, cwd)
            if target:
                self.add(f, line, chain, when, "go", target, "main", f"go run {pkg}")
            return
        if prog in NOT_A_START or toks[0].startswith("$"):
            return
        sf = self.ix.path(toks[0], f, cwd) if ("/" in toks[0] or "." in prog) else ""
        if sf and (sf.endswith((".sh", ".bash")) or self.ix.src.line(sf, 1).startswith("#!") and re.search(r"\b(?:ba|z|da)?sh\b", self.ix.src.line(sf, 1))):
            self.script(sf, chain + [here], when, depth + 1, args)
            return
        if sf.endswith(".py"):
            self.add(f, line, chain, when, "python", sf, "", f"python {os.path.basename(sf)}")
            return
        mains = self.ix.bins.get(prog) or self.ix.bins.get(prog.replace("-", "_")) or self.ix.bins.get(prog.replace("_", "-"))
        if mains:
            main = self.ix.nearest(mains, f) or (mains[0] if len(mains) == 1 else "")
            if main:
                self.add(f, line, chain, when, "rust" if main.endswith(".rs") else "go", main, "main", prog)

    def script(self, sf: str, chain: list[dict], when: str, depth: int, argv: list[str]) -> None:
        if any(c["at"].rpartition(":")[0] == sf for c in chain) or depth > 4:
            return
        self.script_text("\n".join(self.ix.src.lines(sf)), sf, 0, chain, when, "", depth, inline=False, argv=argv)

    def script_text(self, text: str, f: str, line0: int, chain: list[dict], when: str, cwd: str, depth: int, inline: bool,
                    argv: list[str] | None = None) -> None:
        """Each line of a shell script that starts something, with the variable names the `if` / `case` arms above it
        test (an `else` arm says `not`). `"$@"` / `"$1"` are the arguments the script was started with."""
        local: dict[str, str] = {}      # a flag set from an environment variable -> that variable
        arms: list[list] = []           # [kind, names, negated]
        case_var: list[str] = []
        raw = text.split("\n")
        i = 0
        while i < len(raw):
            n = i + 1
            s = raw[i]
            while s.rstrip().endswith("\\") and i + 1 < len(raw):
                i += 1
                s = s.rstrip()[:-1] + " " + raw[i]
            i += 1
            s = s.strip()
            if not s or s.startswith("#"):
                continue
            ln = line0 if inline else n
            mm = re.match(r"^(if|elif|while|until)\s+(.*?)(?:;\s*(?:then|do))?\s*$", s)
            if mm:
                names = [local.get(v, v) for v in VAR.findall(mm.group(2))]
                neg = bool(re.search(r"(?:^|\s)-z\s", mm.group(2)))
                if mm.group(1) == "elif" and arms:
                    arms[-1] = ["if", names, neg]
                elif mm.group(1) in ("if",):
                    arms.append(["if", names, neg, "-z" in mm.group(2) or "-n" in mm.group(2)])
                else:
                    arms.append(["loop", [], False])
                continue
            if s in ("else",) and arms:
                a = arms[-1]
                arms[-1] = ["if", a[1], not a[2], a[3] if len(a) > 3 else False]
                continue
            if re.match(r"^(fi|done)\b", s):
                if arms:
                    arms.pop()
                continue
            mm = re.match(r"^case\s+(.*?)\s+in\b", s)
            if mm:
                case_var.append(next(iter(local.get(v, v) for v in VAR.findall(mm.group(1))), ""))
                arms.append(["case", [], False])
                continue
            if s.startswith("esac"):
                if case_var:
                    case_var.pop()
                if arms:
                    arms.pop()
                continue
            mm = re.match(r"^([^()]*?)\)\s*(.*)$", s)
            if case_var and mm and not s.startswith(("(", "$(")) and arms and arms[-1][0] == "case":
                arms[-1] = ["case", [case_var[-1]] if case_var[-1] else [], mm.group(1).strip() in ("*",)]
                s = mm.group(2).rstrip(";").strip()
                if not s:
                    continue
            for asg in re.finditer(r"(?:^|;|\s)([A-Za-z_]\w*)=(\S*)", s):
                vs = VAR.findall(asg.group(2))
                if vs:
                    local[asg.group(1)] = local.get(vs[0], vs[0])
                elif case_var and case_var[-1]:
                    local[asg.group(1)] = case_var[-1]
            for part in re.split(r"\s*(?:&&|\|\||;|(?<![|])\|(?![|]))\s*", s):
                part = re.sub(r"[\s)&]+$", "", re.sub(r"^[\s(]+", "", part))
                if not part or part.startswith(("#", "}")) or re.fullmatch(r"[\w-]+\s*\(\)\s*\{?", part):
                    continue
                if part.startswith("cd "):
                    cwd = _join(cwd, part[3:].strip().strip("'\""))
                    continue
                toks = []
                for t in _tokens(part):
                    pos = re.fullmatch(r"\$\{?([@*]|[1-9])\}?", t)
                    if not pos:
                        toks.append(t)
                    elif pos.group(1) in "@*":
                        toks += argv or []
                    else:
                        toks += (argv or [])[int(pos.group(1)) - 1:int(pos.group(1))]
                if toks and not (len(toks) == 1 and re.fullmatch(r"[A-Za-z_]\w*=\S*", toks[0])):
                    self.command(toks, f, ln, chain, _when(arms, when), cwd, depth)

    # -- the start -------------------------------------------------------------------------------------------------
    def add(self, f: str, line: int, chain: list[dict], when: str, lang: str, target: str, fn: str, label: str) -> None:
        self.starts.append({"lang": lang, "file": target, "fn": fn, "label": label, "at": at(f, line),
                            "from": [c["at"] for c in chain], "when": when})


def _when(arms: list[list], outer: str) -> str:
    bits = [outer] if outer else []
    for a in arms:
        if a[0] == "loop" or not a[1]:
            continue
        names = ", ".join(dict.fromkeys(a[1]))
        if len(a) > 3 and a[3]:         # a -z / -n test: set or empty
            bits.append(f"{names} {'empty' if a[2] else 'set'}")
        else:
            bits.append(("not " if a[2] else "") + names)
    text = "; ".join(dict.fromkeys(bits))
    return text if len(text) <= 120 else text[:117] + "..."


def _fn_of(ix, lang: str, file: str, fn: str):
    fns = ix.by_file.get(file) or []
    if lang == "python" and not fn:
        return next((x for x in fns if x.module), None)
    named = [x for x in fns if x.name == (fn or "main") and not x.container and not x.test]
    return named[0] if named else None


def apply(m: Map, graph: dict | None, src: base.Source) -> dict:
    """Entry points of kind `process` for the starts read; before tie.py, so it ties the code they reach."""
    if not graph:
        return {}
    starts = Reader(src).run()
    if not starts:
        return {}
    ix = graph["ix"]
    entries = graph["entries"]
    by_fn: dict[int, list[dict]] = {}
    fns = {}
    for s in starts:
        fn = _fn_of(ix, s["lang"], s["file"], s["fn"])
        if fn is not None and not fn.test:
            by_fn.setdefault(fn.id, []).append(s)
            fns[fn.id] = fn
    counts = {"starts": len(starts), "processes": 0, "entries_made_process": 0, "entries_added": 0, "conditional": 0}
    renames: dict[str, str] = {}
    later: list[tuple] = []
    from ..discover import origins
    for fid, ss in by_fn.items():
        fn = fns[fid]
        ss = list({s["at"]: s for s in ss}.values())
        trig = {"at": ss[0]["at"], "command": ss[0]["label"],
                "starts": [{"at": s["at"], **({"from": [{"at": a} for a in s["from"]]} if s["from"] else {}),
                            **({"when": s["when"]} if s["when"] else {}), "command": s["label"]} for s in ss]}
        if all(s["when"] for s in ss):
            trig["when"] = ss[0]["when"]
            counts["conditional"] += 1
        # an entry whose target is the started function itself (a `__main__` guard targets the module code); a
        # framework's start-up hook in the same file is not the process
        hits = [e for e in entries if e.kind in ("main", "cli", "process") and any(t.id == fid for t in e.targets)]
        counts["processes"] += 1
        if hits:
            for e in hits:
                old = base.entry_id(m, _row(e))
                e.kind = "process"
                new = base.entry_id(m, _row(e))
                if old != new:
                    renames[old] = new
                    counts["entries_made_process"] += 1
                later.append((new, e, trig))
            continue
        name = ss[0]["label"] if ss[0]["label"].startswith(("python", "go run")) else f"{ss[0]['label']} ({fn.file})"
        if ss[0]["label"].startswith("python"):
            name = f"python {fn.file}"
        e = origins.Entry("process", name, fn.file, fn.start, targets=[fn])
        entries.append(e)
        later.append((base.entry_id(m, _row(e)), e, trig))
        counts["entries_added"] += 1
    if renames:
        _rename(m, renames)
    for eid, e, trig in later:
        _set(m, eid, e, trig, src)
    return {k: v for k, v in counts.items() if v}


def _row(e) -> dict:
    return {"kind": e.kind, "name": e.name, "file": e.file, "line": e.line,
            "symbol": e.targets[0].symbol if e.targets else ""}


def _set(m: Map, eid: str, e, trig: dict, src: base.Source) -> None:
    th = m.things.get(eid)
    if th is None:
        base.add_entries(m, {"entry_points": [_row(e)]}, src)
        th = m.things.get(eid)
        if th is None:
            return
    th["kind"] = "process"
    have = th.get("trigger") or {}
    th["trigger"] = {**{k: v for k, v in have.items() if k not in ("at", "command")}, **trig}


def _rename(m: Map, renames: dict[str, str]) -> None:
    """An entry point the inventory read as a command or start-up is a process: its id changes everywhere."""
    def walk(x):
        if isinstance(x, str):
            return renames.get(x, x)
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return x
    def named(x) -> bool:
        s = str(x)
        return any(r in s for r in renames)
    things = {}
    for t in m.things.values():
        t2 = walk(t) if named(t) else t
        if t2.get("id") in things:          # two names of one process: one thing
            for k, v in t2.items():
                things[t2["id"]].setdefault(k, v)
            continue
        things[t2["id"]] = t2
    m.things = things
    links, m.links, m._link_keys = m.links, [], set()
    for l in links:
        m.link(walk(l) if named(l) else l)
    m.records = [walk(r) if named(r) else r for r in m.records]
