"""Code search: the search tool (kinds code, lines, outline, callers, impact) and the prompt hook's code.

lines and outline read the files as they are: a plain name matches as a whole word, anything else is a Python regex;
hits are grouped by file, then by the innermost function or class they sit in. code, callers, impact and the hook read
the stored index (index.py). Definitions and references come only from the tags.scm queries the grammar wheels ship:
a reference is a match by name, never resolved. A file with no grammar, or a grammar that does not load here, gives
plain path:line hits. Files are read as frozen.py reads them, in this checkout and its linked checkouts.
"""
import importlib
import math
import re
from pathlib import Path
from types import SimpleNamespace

from . import frozen, repos

LIMIT = 60
GRAMMARS = {  # suffix -> (grammar wheel, language function); each wheel ships queries/tags.scm (Kotlin's does not)
    ".py": ("python", "language"), ".js": ("javascript", "language"), ".jsx": ("javascript", "language"),
    ".mjs": ("javascript", "language"), ".cjs": ("javascript", "language"),
    ".ts": ("typescript", "language_typescript"), ".mts": ("typescript", "language_typescript"),
    ".tsx": ("typescript", "language_tsx"), ".go": ("go", "language"), ".php": ("php", "language_php"),
    ".java": ("java", "language"), ".rs": ("rust", "language"), ".rb": ("ruby", "language"),
    ".cs": ("c_sharp", "language"), ".c": ("c", "language"), ".h": ("cpp", "language"),  # C++ reads C headers too
    ".cc": ("cpp", "language"), ".cpp": ("cpp", "language"), ".hpp": ("cpp", "language"),
    ".scala": ("scala", "language"), ".swift": ("swift", "language"),
}
NOT_ENCLOSING = {"constant", "variable", "field", "property"}
_loaded = {}


def grammar(suffix):
    """(parser, query) for a file suffix, or None: no grammar for it, or the grammar does not load on this machine."""
    if suffix not in _loaded:
        _loaded[suffix] = None
        if suffix in GRAMMARS:
            try:
                from tree_sitter import Language, Parser, Query
                name, fn = GRAMMARS[suffix]
                wheel = importlib.import_module("tree_sitter_" + name)

                def tags(m):
                    return (Path(m.__file__).parent / "queries" / "tags.scm").read_text()
                # The TypeScript wheel's tags.scm adds to JavaScript's.
                src = tags(wheel) if name != "typescript" else tags(importlib.import_module("tree_sitter_javascript")) + tags(wheel)
                language = Language(getattr(wheel, fn)())
                _loaded[suffix] = (Parser(language), Query(language, src))
            except Exception:  # a search never fails because of a parser: plain text instead
                pass
    return _loaded[suffix]


def tags(text, suffix):
    """Definitions [(name, kind, start, end, name_line)] and references {(line, name)}, lines from 1; (None, None)
    without a grammar."""
    g = grammar(suffix)
    if g is None:
        return None, None
    try:
        from tree_sitter import QueryCursor
        matches = QueryCursor(g[1]).matches(g[0].parse(text.encode()).root_node)
    except Exception:
        return None, None
    defs, refs = [], set()
    for _, caps in matches:
        role = next((k for k in caps if k.startswith(("definition.", "reference."))), None)
        if role and caps.get("name"):
            name, node = caps["name"][0], caps[role][0]
            if role.startswith("definition."):
                up = name.parent or node
                defs.append((name.text.decode(), role[11:], node.start_point[0] + 1, node.end_point[0] + 1,
                             name.start_point[0] + 1, up.start_point[0] + 1, up.end_point[0] + 1))
            else:
                refs.add((name.start_point[0] + 1, name.text.decode()))
    names = {}  # a query may capture a whole class as each method's node (Swift): then the name's parent is the span
    for d in defs:
        names.setdefault((d[2], d[3]), set()).add(d[0])
    defs = [d[:2] + (d[5], d[6], d[4]) if len(names[(d[2], d[3])]) > 1 else d[:5] for d in defs]
    once = {(d[0], d[2], d[3]): d for d in reversed(defs)}  # one per name and span; the first kind wins
    return sorted(once.values(), key=lambda d: (d[2], -d[3])), refs


def split(text):
    """A text's lines as the parser numbers them: split on newline only (a form feed or other separator stays in its
    line), the carriage return of a Windows line end dropped."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [s[:-1] if s.endswith("\r") else s for s in lines]


def parts(name):
    """A name's words: getUserID -> get user id; snake_case and kebab too."""
    return [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]


def trees(rt):
    """(label, root) of this checkout and each linked checkout; a linked one's hits carry its folder name."""
    return [("", rt.root)] + [(Path(p).name + "/", Path(p)) for p in repos.linked(rt.store.project)[0]]


def texts(root, wanted=None):
    """(path, text) of a checkout's files as they are on disk, read and skipped as frozen.py does."""
    tree = SimpleNamespace(root=root)
    names = frozen.paths(tree, SimpleNamespace(mode="working", head=None))
    names = {p: None for p in names if wanted is None or p in wanted}
    for path, data in frozen.contents(tree, names, []):
        yield path, data.decode()


def enclosing(defs, line):
    inner = [d for d in defs if d[1] not in NOT_ENCLOSING and d[2] <= line <= d[3]]
    return min(inner, key=lambda d: d[3] - d[2]) if inner else None


def signature(lines, d):
    first = lines[d[4] - 1].strip()[:100]  # the line with the name, past any decorator
    return first if d[0] in first else f"{d[0]}: {first}"


def container(defs, d):
    outer = [o for o in defs if o is not d and o[1] not in NOT_ENCLOSING and o[2] <= d[2] and d[3] <= o[3]]
    return "  (in " + ".".join(o[0] for o in sorted(outer, key=lambda o: o[2])) + ")" if outer else ""


def plural(n, word):
    return f"{n:,} {word}{'s' * (n != 1)}"


def search(rt, pattern):
    try:
        rx = re.compile(r"\b%s\b" % pattern if re.fullmatch(r"\w+", pattern) else pattern)
        anywhere = re.compile(rx.pattern, re.M)  # the whole-file look sees each line's start (^def)
    except re.error as exc:
        return f"Not a Python regex ({exc}). A plain name matches as a whole word; escape ( [ . * + ? to match them."
    blocks, n_def, n_ref, n_text, searched = [], 0, 0, 0, 0
    for label, root in trees(rt):
        for rel, text in texts(root):
            searched += 1
            if not anywhere.search(text):
                continue
            lines = split(text)
            hit = [i for i, s in enumerate(lines, 1) if rx.search(s)]
            defs, refs = tags(text, Path(rel).suffix)
            groups, has_def = {}, False  # enclosing definition (or None) -> [(line, mark)]
            for i in hit:
                mark = ""
                if defs is not None and any(d[4] == i and rx.fullmatch(d[0]) for d in defs):
                    mark, has_def, n_def = "definition", True, n_def + 1
                elif defs is not None and any(rx.fullmatch(n) for ln, n in refs if ln == i):
                    mark, n_ref = "reference by name", n_ref + 1
                else:
                    n_text += 1
                groups.setdefault(enclosing(defs, i) if defs else None, []).append((i, mark))
            out = [(label + rel, 0)]
            for d, items in groups.items():
                pad = "  "
                if d is not None:  # the block's own first line, with where it sits
                    head = next((m for i, m in items if i == d[4]), None)
                    out.append((f"  {d[2]}-{d[3]} {signature(lines, d)}" + container(defs, d)
                                + (f"  [{head}]" if head else ""), int(head is not None)))
                    items, pad = [(i, m) for i, m in items if i != d[4]], "    "
                out += [(f"{pad}{i}: {cut(lines[i - 1].strip())}" + (f"  [{m}]" if m else ""), 1) for i, m in items]
            test = bool(TEST.search(rel))
            blocks.append(((not has_def, test, defs is None, label, rel), out))
    if not blocks:
        return (f"No match for {pattern!r} in {plural(searched, 'file')}. A plain name matches as a whole word; write"
                " \\w*NAME\\w* for part of a name (Python regex).")
    blocks.sort(key=lambda b: b[0])
    shown, used, n_shown, files_shown = [], 0, 0, 0
    for _, out in blocks:
        if used + len(out) > LIMIT:
            if used:
                break
            out = out[:LIMIT]
        shown += [t for t, _ in out]
        used, n_shown, files_shown = used + len(out), n_shown + sum(h for _, h in out), files_shown + 1
    rest = n_def + n_ref + n_text - n_shown
    return "\n".join(
        [f"search {pattern!r}: {plural(n_def, 'definition')}, {plural(n_ref, 'reference')} by name (not resolved), "
         f"{plural(n_text, 'other matching line')}, in {plural(len(blocks), 'file')}"] + shown
        + [f"{plural(rest, 'more matching line')}" + f" in {plural(len(blocks) - files_shown, 'more file')}" * (len(blocks) > files_shown)
           + ": narrow the pattern."] * bool(rest)
        + [f"{plural(n_shown, 'matching line')} shown from {plural(files_shown, 'file')}; {plural(searched, 'file')} searched."])


def cut(line):
    return line if len(line) <= 120 else line[:120] + " …(line cut)"


def outline(rt, wanted):
    start, wanted = 1, wanted.strip()
    if m := re.fullmatch(r"(.+):(\d+)", wanted):  # PATH:LINE continues from that line
        wanted, start = m[1], int(m[2])
    found = [(label, root, rel) for label, root in trees(rt) for rel in frozen.paths(
        SimpleNamespace(root=root), SimpleNamespace(mode="working", head=None))
        if label + rel == wanted or rel == wanted or (label + rel).endswith("/" + wanted)]
    if len(found) != 1:
        return (f"No file {wanted!r}. Give a path from the repository's top." if not found else
                "Several files match; give one:\n" + "\n".join(label + rel for label, _, rel in found[:LIMIT]))
    label, root, rel = found[0]
    text = next((t for _, t in texts(root, {rel})), None)
    if text is None:
        return f"{label}{rel}: not read (private, vendored, generated, binary or over the size limit)."
    lines = split(text)
    defs, _ = tags(text, Path(rel).suffix)
    if defs is None:
        return f"{label}{rel}: no grammar for this file type; {plural(len(lines), 'line')}. Use kind lines for its lines."
    defs = [d for d in defs if d[1] not in NOT_ENCLOSING]
    out, rows = [f"{label}{rel}"], [d for d in defs if d[2] >= start]
    for d in rows[:LIMIT]:
        depth = sum(1 for o in defs if o is not d and o[2] <= d[2] and d[3] <= o[3])
        sig = signature(lines, d)
        kind = "" if re.search(r"\b(%s|def|func|fn|namespace)\b" % re.escape(d[1]), sig) else d[1] + " "
        where = container(defs, d) if start > 1 and d is rows[0] else ""
        out.append(f"{'  ' * (depth + 1)}{d[2]}-{d[3]} {kind}{sig}{where}")
    if len(rows) > LIMIT:
        out.append(f"{plural(len(rows) - LIMIT, 'more definition')}: kind outline with {label}{rel}:{rows[LIMIT][2]} shows them.")
    return "\n".join(out + [f"{min(len(rows), LIMIT)} of {plural(len(defs), 'definition')} shown; the file holds "
                            f"{plural(len(lines), 'line')}."])


def find(rt, kind, query):
    """The search tool, kind one of surface.KINDS, over this checkout and its linked checkouts as their files are."""
    query = query.strip()
    if not query:
        return "Give query: names or plain words (code), a name or a regex (lines), a path (outline), a name (callers, impact)."
    if kind == "lines":
        return search(rt, query)
    if kind == "outline":
        return outline(rt, query)
    from .index import ready
    dbs = [(label, root, ready(root)) for label, root in trees(rt)]
    if kind in ("callers", "impact"):
        return callers(dbs, query, 2 if kind == "impact" else 1)
    return code(dbs, query)


def callers(dbs, name, hops):
    """Where a name is called, by name (never resolved), grouped under the function or class each call sits in; with
    two hops (impact), also where those functions and classes are called. The index holds the references the
    grammars' tags.scm name: calls, and in some languages classes and types. Capped; common names are not followed."""
    defined = exact(dbs, [name]).get(name, [])
    out = ([f"{name} is defined in {plural(len(defined), 'place')}; a use by name cannot tell which it reaches:"]
           + [pointer(f) for f in defined[:8]]) if len(defined) > 1 else []
    follow, shown, cap, limit = [name], {name}, 40, 500
    for hop in range(1, hops + 1):
        users, full = {}, []  # (label, path, enclosing name or None, its line) -> [lines]
        for label, root, db in dbs:
            for target in follow:
                rows = db.execute("select f.path, r.line, d.name, d.line from refs r join files f on f.id = r.file left join"
                                  f" defs d on d.id = r.def where r.name = ? order by f.path, r.line limit {limit}", (target,)).fetchall()
                full += [target] * (len(rows) == limit)
                for path, line, def_name, def_line in rows:
                    users.setdefault((label, path, def_name, def_line), []).append(line)
        if not users:
            out.append(f"No call of {', '.join(follow)} found by name. The index holds calls (and in some languages uses of"
                       " a class or type); kind lines finds other uses: an attribute read, a string, a decorator." if hop == 1 else "")
            break
        out.append(f"{'Called by' if hop == 1 else 'And those are called by'} ({plural(len(users), 'place')}, by name, not resolved;"
                   " other uses: kind lines):")
        out += [f"  Only the first {limit} uses of {t} are read." for t in dict.fromkeys(full)]
        for (label, path, def_name, def_line), lines in list(users.items())[:cap]:
            out.append(f"  {label}{path}:{def_line or lines[0]} " + (def_name or "(top level)")
                       + f"  line{'s' * (len(lines) > 1)} {', '.join(map(str, lines[:6]))}"
                       + f" and {len(lines) - 6} more" * (len(lines) > 6))
        if len(users) > cap:
            out.append(f"  … {len(users) - cap} more")
        if hop == hops:
            break
        nxt = {d for (_, _, d, _) in users if d and d not in shown}
        common = {d for d in nxt if len(exact(dbs, [d]).get(d, ())) > 2}
        follow, shown = sorted(nxt - common), shown | nxt
        if len(follow) > 20:
            out.append(f"  Only 20 of {len(follow)} names followed: " + ", ".join(follow[:20]))
            follow = follow[:20]
        if common:
            out.append("  Not followed, defined in more than two places: " + ", ".join(sorted(common)[:10]))
        if not follow:
            break
    return "\n".join(line for line in out if line)


# Code from the stored index, in blocks that say truthfully whether they are whole.
DATA_FILE = re.compile(r"\.(md|txt|rst|json|ya?ml|toml|lock|csv|log|ini|cfg|conf|env|xml|html?|png|jpe?g|gif|svg|pdf)$", re.I)
CHAIN = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+")
BODY = "('constant','variable','field','property')"  # kinds never shown as a block: only their line, as a place
TEST = re.compile(r"(^|/)(tests?|__tests__|spec)/|_test\.|\.test\.|\.spec\.|test_")
ROW = ("select d.id, f.path, d.name, d.kind, d.start, d.end, d.line, d.sig from defs d join files f"
       " on f.id = d.file")


def code_tokens(text, least=3):
    """Names written the way code writes them: camelCase, snake_case, name( or the last segment of a.b.c (never the
    segments before it); never plain words."""
    out = {m[0].rsplit(".", 1)[1] for m in CHAIN.finditer(text) if not DATA_FILE.search(m[0])}
    rest = CHAIN.sub(" ", text)
    out |= {w for w in re.findall(r"[A-Za-z_$][\w$]*", rest) if re.search(r"[a-z][A-Z]|[A-Za-z0-9]_[A-Za-z0-9]", w)}
    out |= set(re.findall(r"([A-Za-z_$][\w$]*)\(", rest))
    return sorted(w for w in out if len(w) >= least)


def exact(dbs, names, nocase=False):
    """Definitions named exactly so (or but for case), by name: {name: [(label, root, db, row)]}, functions and
    classes first, tests and methods after."""
    found = {}
    for label, root, db in dbs:
        for name in names:
            rows = db.execute(ROW + f" where d.name = ? {'collate nocase' * nocase}", (name,)).fetchall()
            found.setdefault(name, []).extend((label, root, db, r) for r in rows)
    return {n: sorted(rows, key=lambda f: (f[3][3] in BODY, bool(TEST.search(f[3][1])), f[3][3] == "method", f[3][1]))
            for n, rows in found.items() if rows}


def named_in(dbs, text, least=3):
    """The code-shaped names of the text that are definitions here, {name: rows}; for Class.method only the method
    inside that class when there is one."""
    named = exact(dbs, code_tokens(text, least))
    for owner, name in {tuple(m[0].split(".")[-2:]) for m in CHAIN.finditer(text) if not DATA_FILE.search(m[0])}:
        outer = exact(dbs, [owner]).get(owner, [])
        inside = [f for f in named.get(name, []) if any(o[0] == f[0] and o[3][1] == f[3][1] and o[3][4] <= f[3][4]
                                                         and f[3][5] <= o[3][5] for o in outer)]
        if inside:
            named[name] = inside
    return named


def key(f, kind=""):
    return f"{kind}{f[0]}{f[3][1]}:{f[3][2]}:{f[3][4]}"


def pointer(f):
    sig = f[3][7] if f[3][2] in f[3][7] else f"{f[3][2]}: {f[3][7]}"
    return f"  {f[0]}{f[3][1]}:{f[3][6]} {sig}"


def source(root, path):
    """A file's lines as they are now, or None: not a regular file in the checkout, or over the size limit."""
    from .scope import LIMIT
    full = Path(root) / path
    try:
        if full.is_symlink() or not full.is_file() or full.stat().st_size > LIMIT:
            return None
        return split(full.read_text(errors="replace"))
    except OSError:
        return None


def show(picked, lines_left, chars_left):
    """Definitions as blocks fitted to the limits before they are labelled: 'whole' (every line, none shortened) for
    each that fits, in order; then at most one 'part', with the lines shown and the lines left out, in what is left.
    Fewer whole definitions rather than several beginnings. A definition whose lines the file no longer has all of
    (changed since it was indexed) is left out. chars_left counts every character returned, headers included.
    Returns (lines, [(item, lines shown, whole)])."""
    out, used, done = [], 0, []
    texts = [(item, block) for item in picked if (text := source(item[1], item[3][1])) is not None
             for block in [text[item[3][4] - 1:item[3][5]]] if len(block) == item[3][5] - item[3][4] + 1]
    for item, block in texts:
        lines = block_lines(item, block, len(block))
        if len(block) <= lines_left - used and sum(len(s) + 1 for s in lines) <= chars_left:
            out, used, chars_left = out + lines, used + len(block), chars_left - sum(len(s) + 1 for s in lines)
            done.append((item, len(block), True))
    for item, block in texts:
        if any(item is d[0] for d in done):
            continue
        room = chars_left - len(block_lines(item, block, len(block) - 1)[0]) - 1  # the part's header, at its longest
        n, spent = 0, 0
        while n < len(block) - 1 and used + n < lines_left and spent + len(f"{0:>5}  {block[n]}") + 1 <= room:
            spent, n = spent + len(f"{0:>5}  {block[n]}") + 1, n + 1
        if n >= 3:
            out += block_lines(item, block, n)
            done.append((item, n, False))
        break
    return out, done


def block_lines(item, block, n):
    label, _, _, (_, path, name, kind, start, end, *_rest) = item
    head = (f"{label}{path}:{start}-{end} {kind} {name}, whole:" if n == len(block) else
            f"{label}{path}:{start}-{end} {kind} {name}, part: lines {start}-{start + n - 1} shown, lines {start + n}-{end}"
            " left out (read them from the file):")
    return [head] + [f"{i:>5}  {s}" for i, s in enumerate(block[:n], start)]


def ranked(db, words, limit=12):
    """Definitions whose name parts carry the question's words, best first: [(score, row)]. Each word counts by how
    rare it is among names (a word in every other name says little); words in the signature, doc lines or path only
    order ties. A definition must match two words that are not in every hundredth name, or one word of five letters
    or more that is rare or makes most of its name."""
    if not db.fts or not words:
        return []
    total = db.execute("select count(*) from defs").fetchone()[0] or 1
    df = {w: db.execute("select count(*) from words where words match ?", (f'parts : "{w}"',)).fetchone()[0] for w in words}
    df = {w: n for w, n in df.items() if n}
    if not df:
        return []
    rows = db.execute("select rowid, bm25(words, 10.0, 2.0, 1.0, 3.0) from words where words match ? order by 2 limit 300",
                      (" OR ".join(f'"{w}"' for w in df),)).fetchall()
    if not rows:
        return []
    ids = ",".join(str(r) for r, _ in rows)
    named = {}
    for w in df:
        for r, in db.execute(f"select rowid from words where words match ? and rowid in ({ids})", (f'parts : "{w}"',)):
            named.setdefault(r, set()).add(w)
    idf = {w: math.log(total / n) for w, n in df.items()}
    out = []
    for r, bm in rows:
        got = named.get(r, set())
        rare = [w for w in got if df[w] <= total / 100]  # a word in one name of a hundred or more does not make a match
        row = db.execute(ROW + " where d.id = ?", (r,)).fetchone()
        share = (len(got) / max(len(parts(row[2])), len(got), 1)) ** 0.5  # a long name matching two words says less
        if len(rare) >= 2 or any(len(w) >= 5 and (df[w] <= 20 or share >= 0.7) for w in got):
            test = bool(TEST.search(row[1]))
            out.append(((sum(idf[w] for w in got) * share - 0.01 * bm) * (0.5 if test else 1), row))
    return sorted(out, key=lambda x: -x[0])[:limit]


def code(dbs, query):
    """kind code: the definitions the query names exactly, whatever their length (Class.method narrowed; a plain word
    in a sentence only when it names one definition), then those whose name parts carry its rarer words; the best as
    blocks, the rest as places."""
    named = named_in(dbs, query, 1)
    plain = set(re.findall(r"[A-Za-z_$][\w$]*", CHAIN.sub(" ", query))) - set(named)
    alone = len(query.split()) == 1  # the query is the name: all its definitions; in a sentence, only a unique one
    named |= {n: rows for n, rows in exact(dbs, sorted(plain), True).items() if alone or len(rows) == 1}
    first = [f for rows in named.values() if len(rows) <= 2 for f in rows]
    places = [f for rows in named.values() if len(rows) > 2 for f in rows]
    words = sorted({w for t in re.findall(r"[A-Za-z][A-Za-z0-9_]+", query) for w in parts(t) if len(w) >= 3})
    scored = sorted(((s, (label, root, db, row)) for label, root, db in dbs for s, row in ranked(db, words)), key=lambda x: -x[0])
    seen, strong = {(f[0], f[3][0]) for f in first + places}, []
    for s, f in scored:  # close to the best match: a block; further down: a place
        if (f[0], f[3][0]) not in seen:
            seen.add((f[0], f[3][0]))
            (strong if s >= 0.6 * scored[0][0] else places).append(f)
    blocks = sorted((f for f in first + strong if f[3][3] not in BODY), key=lambda f: bool(TEST.search(f[3][1])))[:3]
    out, done = show(blocks, 150, 16000)
    rest = [f for f in first + strong + places if not any(f is d[0] for d in done)][:10]
    if not out and not rest:
        return (f"Nothing in the index matches {query!r} well." + " (This Python's SQLite has no FTS5: plain words are"
                " not ranked.)" * (not any(db.fts for _, _, db in dbs)) + " kind lines lists the lines that hold a name.")
    return "\n".join(out + (["Further places:"] + [pointer(f) for f in rest]) * bool(rest))


LIMIT_CHARS = 9000  # the most the prompt hook returns, every character counted
HEAD = "CodeCop: code this prompt names, from the checkout as it is now. A block marked whole is the file's current text."


def frontload(root, prompt, seen=frozenset(), budget=3.0):
    """What the prompt hook puts in front of the agent: (text, line for the developer, keys shown) or None.

    Only a name written as code writes names (camelCase, snake_case, name(, a.b.c by its last segment, Class.method)
    that is a definition here: its code in truthful blocks (at most 3 definitions, 80 lines, 9,000 characters), or,
    for a name with several definitions, at most three places outside tests. Never a key in seen. Never waits for an
    index: when there is none, or many files changed, the build starts apart and the answer is None. A prompt with no
    such name does nothing at all. None past the budget or on any failure."""
    import threading
    if not code_tokens(prompt or ""):
        return None
    result = []

    def work():
        named = named_in(indexes(root), prompt)
        bodies = [f for rows in named.values() if len(rows) <= 2 for f in rows if f[3][3] not in BODY and key(f) not in seen]
        bodies = [f for f in bodies if not any(  # QuerySet.bulk_create: the method, not the class around it
            o is not f and o[1] == f[1] and o[3][1] == f[3][1] and o[3][4] <= f[3][4] and f[3][5] <= o[3][5] for o in bodies)]
        head, tail = HEAD, "The search tool finds more."
        out, done = show(bodies[:3], 80, LIMIT_CHARS - len(head) - len(tail) - 2)
        room = LIMIT_CHARS - sum(len(s) + 1 for s in [head, *out, tail]) - len("Defined in several places:") - 1
        places = []
        for f in (f for rows in named.values() if 2 < len(rows) <= 20 for f in rows):
            if len(places) < 3 - len(done) and not TEST.search(f[3][1]) and key(f) not in seen and key(f, "p:") not in seen \
                    and len(pointer(f)) + 1 <= room:
                places.append(f)
                room -= len(pointer(f)) + 1
        if not done and not places:
            return
        keys = [key(f) for f, _, _ in done] + [key(f, "p:") for f in places]
        text = [head] * bool(done) + out + (["Defined in several places:"] + [pointer(f) for f in places]) * bool(places) + [tail]
        whole = [(f, n) for f, n, w in done if w]
        put = ([f"{plural(len(whole), 'definition')} ({plural(sum(n for _, n in whole), 'line')})"] * bool(whole)
               + [f"{plural(n, 'line')} of {f[3][2]}" for f, n, w in done if not w] + [plural(len(places), "place")] * bool(places))
        line = ("CodeCop · put " + " and ".join(put) + " in front of the agent: "
                + ", ".join([f"{f[0]}{f[3][1]}:{f[3][2]}" for f, _, _ in done] + [f"{f[0]}{f[3][1]}:{f[3][6]} {f[3][2]}" for f in places]))
        result.append(("\n".join(text), line, keys))

    def guarded():
        try:
            work()
        except Exception:  # the prompt is never broken by the search
            result.clear()
    thread = threading.Thread(target=guarded, daemon=True)
    thread.start()
    thread.join(budget)
    return result[0] if result and not thread.is_alive() else None


def indexes(root):
    """(label, root, db) of this checkout and its linked checkouts whose index is ready now, for the prompt hook."""
    from . import home
    from .index import quick
    roots = [("", Path(root))] + [(Path(p).name + "/", Path(p)) for p in repos.linked(home.repository(Path(root)))[0]]
    return [(label, r, db) for label, r in roots if (db := quick(r))]
