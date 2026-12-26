"""Other checkouts of this project on this machine, as the developer or agent linked them. Paths never leave it."""
import os
import re
from pathlib import Path

from .contracts import digest
from .home import save_text, state_dir


def _file(repo):
    return state_dir() / f"{digest(repo)}.links"


def _root(path):
    try:
        return path.isprintable() and Path(path).is_absolute() and (Path(path) / ".git").exists()
    except OSError:  # no access to the folder, or a name too long
        return False


def linked(repo):
    """This repository's linked checkouts that exist, and the other lines, named as not found. A read fault: none."""
    try:
        lines = list(dict.fromkeys(_file(repo).read_text().splitlines()))
    except (OSError, ValueError):
        return [], []
    return [p for p in lines if _root(p)], [p for p in lines if p.strip() and p.isprintable() and not _root(p)]


def line(found):
    return ("Other repositories of this project are checked out at " + ", ".join(found) + ". Search them too for what"
            " consumes or must match this change; cite places there as folder name/relative path:line.") if found else ""


def ask(repo):
    """Once per repository: its links file existing, even empty, means the question was put or a link was made."""
    return not _file(repo).exists()


def asked(repo):
    try:
        open(_file(repo), "a").close()
    except OSError:
        pass


def link(repo, root, paths):
    """Append each other checkout's root to this repository's links: a line per path, and the folder names linked."""
    found, lines, names = linked(repo)[0], [], []
    for given in [paths] if isinstance(paths, str) else paths if isinstance(paths, list) and paths else [None]:
        if not isinstance(given, str) or not given.strip() or not given.isprintable():
            lines.append("Not linked, give a path or a list of paths without control characters.")
            continue
        path = str(Path(os.path.abspath(Path(root) / Path(given).expanduser())).resolve())
        why = "this checkout" if Path(path).is_relative_to(root) else "" if _root(path) else "not a Git checkout root"
        if why or path in found:
            lines.append(f"Not linked, {why}: {given}." if why else f"Already linked {path}.")
            continue
        try:
            with open(_file(repo), "a") as f:
                f.write(path + "\n")
        except OSError:
            lines.append("Not linked, local state not writable.")
            continue
        found.append(path)
        names.append(Path(path).name)
        lines.append(f"Linked {path}.")
    return lines, names


def unlink(repo, given):
    path = str(Path(given).expanduser().resolve())
    try:
        lines = _file(repo).read_text().splitlines()
    except (OSError, ValueError):
        lines = []
    if path not in lines:
        return "Not linked."
    save_text(_file(repo), "".join(p + "\n" for p in lines if p != path))
    return "Unlinked."


def shorten(root, folder, found):
    """This checkout and the review folder become relative paths, linked checkouts folder name/path, home ~/path."""
    roots = {str(Path.home()): "~/", str(Path.home().resolve()): "~/"}
    roots.update({p: Path(p).name + "/" for p in found})
    roots.update({form: "" for p in (root, folder) for form in (str(Path(p)), str(Path(p).resolve()))})
    roots.pop("/", None)
    # A root counts only between boundaries, so /app never touches src/app/page.tsx or a URL's path, while the root
    # in file:///app/a is still shortened. Alone, it is its name.
    pattern = re.compile(r"(?<![\w.~-])(?<![^/]/)(" + "|".join(map(re.escape, sorted(roots, key=len, reverse=True))) +
                         r")(/|(?![\w-]|\.\w))")
    return lambda text: pattern.sub(lambda m: roots[m[1]] if m[2] else roots[m[1]][:-1] or Path(m[1]).name, text)


def _files(value):
    parts = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
    return bool(parts) and all(isinstance(p, str) and Path(p.strip()).is_file() for p in parts)


def clean(value, short, reads=False):
    """Shorten every text. Only an existing file CodeCop is about to read as proof or screenshot keeps its path."""
    if isinstance(value, str):
        return short(value)
    if isinstance(value, list):
        return [clean(v, short, reads) for v in value]
    if isinstance(value, dict):
        return {(short(k) if isinstance(k, str) else k): v if reads and k in ("proof", "path") and _files(v)
                else clean(v, short) for k, v in value.items()}
    return value
